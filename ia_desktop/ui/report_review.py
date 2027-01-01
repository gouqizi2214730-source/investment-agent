"""Rich Markdown rendering, Gate B anchor verification coloring, week-over-week diff & HTML/PDF export."""
from __future__ import annotations

import difflib
import html as _html
import re
from pathlib import Path
from typing import Any

from ia_desktop.core.paths import engine_root_dir, logs_dir

_GRADE_RE = re.compile(r"校验分级:\s*(PASS|DEGRADED|FAIL)\s*(?:\(([^)]*)\))?")
_VERIFIED_NUM_RE = re.compile(r"✅\s*(?:[^:\n]+:\s*报告=([0-9]+(?:\.[0-9]+)?)|\[[A-Z0-9_]+\]\s*报告值≈现值([0-9]+(?:\.[0-9]+)?))")
_ISSUE_LINE_RE = re.compile(r"^\s*(❌|🚨|⚠️)\s*(.+)$")
_QUOTED_TOK_RE = re.compile(r'"([^"\n]{2,80})"')
_REPORT_VAL_TOK_RE = re.compile(r"(?:报告=|报告值|引用)([0-9,]+(?:\.[0-9]+)?)")
_COMMENT_DATE_RE = re.compile(r"<!--\s*校验(\d{8}):\s*([A-Z]+)")

_COMPARE_METRICS: tuple[tuple[str, str], ...] = (
    ("SPX 标普500", r"(?:SPX|标普500)[^0-9\n]{0,20}?([0-9]{4}(?:\.[0-9]+)?)"),
    ("NDX 纳指100", r"(?:NDX|纳斯达克100|纳指100)[^0-9\n]{0,20}?([0-9]{4,5}(?:\.[0-9]+)?)"),
    ("WTI 原油", r"(?:WTI|美油)[^0-9%\n]{0,20}?([0-9]{2,3}\.[0-9]+)"),
    ("黄金 GOLD", r"(?:黄金|GOLD)[^0-9%\n]{0,20}?([1-9][0-9]{3}(?:\.[0-9]+)?)"),
    ("美元指数 DXY", r"(?:DXY|美元指数)[^0-9%\n]{0,20}?([89][0-9]\.[0-9]+|1[01][0-9]\.[0-9]+)"),
    ("VIX 波动率", r"VIX[^0-9\n]{0,18}?([1-8][0-9]\.[0-9]+)"),
    ("比特币 BTC", r"(?:BTC|比特币)[^0-9%\n]{0,20}?([1-9][0-9]{4}(?:\.[0-9]+)?)"),
    ("10Y 美债收益率", r"(?:10Y\s*(?:美债|UST)|UST_10Y|10年期美债)[^0-9\n]{0,18}?([0-9]\.[0-9]{2})\s*%"),
    ("10Y TIPS 实际利率", r"(?:TIPS_10Y|10Y\s*TIPS|10年期实际利率)[^0-9\n]{0,18}?(-?[0-9]\.[0-9]{2})\s*%"),
    ("HY OAS 高收益利差", r"(?:HY[_\s]?OAS|高收益债利差)[^0-9\n]{0,18}?([1-9]\.[0-9]{2})\s*%"),
    ("CCC OAS 利差", r"(?:CCC[_\s]?OAS|CCC利差)[^0-9\n]{0,18}?([0-9]{1,2}\.[0-9]{2})\s*%"),
    ("美国失业率", r"失业率[^0-9\n]{0,14}?([3-9]\.[0-9])\s*%"),
    ("密歇根消费者信心", r"(?:消费者信心|UMCSENT)[^0-9\n]{0,16}?([3-9][0-9]\.[0-9])"),
    ("上证指数", r"上证(?:指数|综指)?[^0-9%\n]{0,16}?([2-6][0-9]{3}\.[0-9]{2})"),
    ("恒生指数", r"恒生指数[^0-9%\n]{0,16}?([1-4][0-9]{4}\.[0-9]{2})"),
)


def parse_validation_log(log_text: str) -> dict[str, Any]:
    """Parse ``logs/validation_YYYYMMDD.log`` into structured Gate B badges and jump tokens."""
    grade = "UNKNOWN"
    reason = ""
    gm = _GRADE_RE.search(log_text or "")
    if gm:
        grade = gm.group(1)
        reason = (gm.group(2) or "").strip()

    verified_tokens: list[str] = []
    for vm in _VERIFIED_NUM_RE.finditer(log_text or ""):
        tok = (vm.group(1) or vm.group(2) or "").strip()
        if tok and len(tok) >= 2 and tok not in verified_tokens:
            verified_tokens.append(tok)

    issues: list[dict[str, str]] = []
    seen_txt: set[str] = set()
    in_summary = False
    for raw_ln in (log_text or "").splitlines():
        if "警告汇总" in raw_ln:
            in_summary = True
            continue
        m = _ISSUE_LINE_RE.match(raw_ln)
        if not m:
            continue
        icon, body = m.group(1), m.group(2).strip()
        # Prefer summary lines or unique body lines so issues are not listed twice
        if body in seen_txt and not in_summary:
            continue
        if body in seen_txt:
            continue
        seen_txt.add(body)
        sev = "fail" if icon in ("❌", "🚨") else "warn"
        jump_tok = ""
        qm = _QUOTED_TOK_RE.search(body)
        if qm:
            jump_tok = qm.group(1)
        else:
            rm = _REPORT_VAL_TOK_RE.search(body)
            if rm:
                jump_tok = rm.group(1)
            else:
                head = body.split(":", 1)[0].replace("待复核", "").strip()
                jump_tok = head.split()[0] if head else ""
        issues.append({"severity": sev, "icon": icon, "text": f"{icon} {body}", "token": jump_tok})

    return {
        "grade": grade,
        "reason": reason,
        "verified_tokens": verified_tokens,
        "issues": issues,
        "fail_count": sum(1 for x in issues if x["severity"] == "fail"),
        "warn_count": sum(1 for x in issues if x["severity"] == "warn"),
    }


def load_report_validation(report_path: Path, root: Path | None = None, md_text: str = "") -> dict[str, Any]:
    """Load and parse the matching ``validation_YYYYMMDD.log`` for ``report_path``."""
    base = root or engine_root_dir()
    m = re.search(r"(\d{8})", report_path.name)
    ymd = m.group(1) if m else ""
    if not ymd and md_text:
        cm = _COMMENT_DATE_RE.search(md_text)
        if cm:
            ymd = cm.group(1)
    candidates: list[Path] = []
    if ymd:
        candidates.append(logs_dir(base) / f"validation_{ymd}.log")
        candidates.append(report_path.parent.parent.parent / "logs" / f"validation_{ymd}.log")
    for lp in candidates:
        if lp.is_file():
            try:
                return parse_validation_log(lp.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    cm = _COMMENT_DATE_RE.search(md_text or "")
    if cm:
        return {
            "grade": cm.group(2),
            "reason": "来自报告尾部校验摘要（本地详细日志未找到）",
            "verified_tokens": [],
            "issues": [],
            "fail_count": 0,
            "warn_count": 0,
        }
    return {"grade": "UNKNOWN", "reason": "未找到对应校验日志", "verified_tokens": [], "issues": [], "fail_count": 0, "warn_count": 0}


def _format_inline_md(
    escaped: str,
    verified_set: set[str],
    warn_tokens: list[str],
    fail_tokens: list[str],
    *,
    for_print: bool,
) -> str:
    # Bold & inline code
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    code_bg = "#F1F5F9" if for_print else "#1E293B"
    code_fg = "#0F172A" if for_print else "#E2E8F0"
    s = re.sub(
        r"`([^`]+)`",
        lambda m: f"<code style='background:{code_bg};color:{code_fg};padding:1px 5px;border-radius:4px;'>{m.group(1)}</code>",
        s,
    )
    # Epistemic badges: 【事实】 / 【推断】 / 【假设】
    badge_map = {
        "【事实】": ("#065F46", "#D1FAE5") if for_print else ("#6EE7B7", "#064E3B"),
        "【推断】": ("#1E40AF", "#DBEAFE") if for_print else ("#93C5FD", "#1E3A8A"),
        "【假设】": ("#92400E", "#FEF3C7") if for_print else ("#FCD34D", "#78350F"),
    }
    for tag, (fg, bg) in badge_map.items():
        s = s.replace(
            tag,
            f"<span style='background:{bg};color:{fg};padding:1px 6px;border-radius:4px;font-weight:bold;font-size:90%;'>{tag}</span>",
        )

    # Highlight fail tokens, warn tokens, and verified anchors ONLY inside text nodes (never inside HTML tags/attrs)
    f_fg, f_bg = ("#991B1B", "#FEE2E2") if for_print else ("#FECDD3", "#881337")
    w_fg, w_bg = ("#92400E", "#FEF3C7") if for_print else ("#FDE68A", "#78350F")
    v_fg, v_bg = ("#065F46", "#D1FAE5") if for_print else ("#A7F3D0", "#064E3B")

    def _transform_text_nodes(html_str: str, fn: Any) -> str:
        parts = re.split(r"(<[^>]+>)", html_str)
        for idx in range(0, len(parts), 2):
            if parts[idx]:
                parts[idx] = fn(parts[idx])
        return "".join(parts)

    for tok in fail_tokens:
        et = _html.escape(tok)
        if len(et) >= 2:
            done_f = False

            def _rep_fail(seg: str, _et: str = et) -> str:
                nonlocal done_f
                if done_f or _et not in seg:
                    return seg
                done_f = True
                return seg.replace(
                    _et,
                    f"<span style='background:{f_bg};color:{f_fg};padding:1px 4px;border-radius:3px;font-weight:bold;' title='Gate B 偏差/错误'>{_et}</span>",
                    1,
                )

            s = _transform_text_nodes(s, _rep_fail)

    for tok in warn_tokens:
        et = _html.escape(tok)
        if len(et) >= 3:
            done_w = False

            def _rep_warn(seg: str, _et: str = et) -> str:
                nonlocal done_w
                if done_w or _et not in seg:
                    return seg
                done_w = True
                return seg.replace(
                    _et,
                    f"<span style='background:{w_bg};color:{w_fg};padding:1px 4px;border-radius:3px;' title='Gate B 待复核/口径提示'>{_et}</span>",
                    1,
                )

            s = _transform_text_nodes(s, _rep_warn)

    if verified_set:
        _num_re = re.compile(r"(?<![A-Za-z0-9_#-])(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)")

        def _hl_num(m: re.Match[str]) -> str:
            raw_n = m.group(0)
            clean_n = raw_n.replace(",", "")
            if clean_n in verified_set:
                return f"<span style='background:{v_bg};color:{v_fg};padding:0 4px;border-radius:3px;' title='Gate B 已核验锚点'>{raw_n}</span>"
            return raw_n

        s = _transform_text_nodes(s, lambda seg: _num_re.sub(_hl_num, seg))
    return s


def render_annotated_report_html(
    md_text: str,
    validation: dict[str, Any] | None = None,
    *,
    for_print: bool = False,
) -> str:
    """Render Markdown weekly report to styled HTML with Gate B verification badges and coloring."""
    val = validation or {}
    grade = str(val.get("grade") or "UNKNOWN")
    verified_set = set(val.get("verified_tokens") or [])
    issues = val.get("issues") or []
    fail_tokens = [str(x.get("token") or "") for x in issues if x.get("severity") == "fail" and x.get("token")]
    warn_tokens = [str(x.get("token") or "") for x in issues if x.get("severity") == "warn" and x.get("token")]

    bg_page = "#FFFFFF" if for_print else "#0B1120"
    fg_page = "#0F172A" if for_print else "#E2E8F0"
    fg_h = "#0F172A" if for_print else "#F8FAFC"
    border_c = "#CBD5E1" if for_print else "#334155"
    tbl_hdr = "#F1F5F9" if for_print else "#1E293B"
    bq_bg = "#F8FAFC" if for_print else "#111827"

    grade_styles = {
        "PASS": ("#065F46", "#D1FAE5", "✅ Gate B 核验通过 (PASS)") if for_print else ("#6EE7B7", "#064E3B", "✅ Gate B 核验通过 (PASS)"),
        "DEGRADED": ("#92400E", "#FEF3C7", "⚠️ Gate B 降级披露 (DEGRADED)") if for_print else ("#FCD34D", "#78350F", "⚠️ Gate B 降级披露 (DEGRADED)"),
        "FAIL": ("#991B1B", "#FEE2E2", "❌ Gate B 未通过 (FAIL)") if for_print else ("#FECDD3", "#881337", "❌ Gate B 未通过 (FAIL)"),
    }
    g_fg, g_bg, g_lbl = grade_styles.get(
        grade,
        ("#475569", "#F1F5F9", "ℹ️ 未附校验日志") if for_print else ("#94A3B8", "#1E293B", "ℹ️ 未附校验日志"),
    )

    clean_md = re.sub(r"<!--.*?-->", "", md_text or "", flags=re.S)
    lines = clean_md.splitlines()
    body_parts: list[str] = []

    banner_reason = _html.escape(str(val.get("reason") or ""))
    body_parts.append(
        f"<div style='background:{g_bg};color:{g_fg};padding:10px 14px;border-radius:8px;margin-bottom:16px;border:1px solid {border_c};'>"
        f"<strong>{g_lbl}</strong>"
        + (f" — {banner_reason}" if banner_reason else "")
        + f" &nbsp;|&nbsp; 已核验锚点: <b>{len(verified_set)}</b> &nbsp;|&nbsp; 待复核/提示: <b>{val.get('warn_count', 0)}</b>"
        + f" &nbsp;|&nbsp; 数值错误: <b>{val.get('fail_count', 0)}</b></div>"
    )

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        stripped = ln.strip()
        if not stripped:
            i += 1
            continue
        if stripped in ("---", "***", "___"):
            body_parts.append(f"<hr style='border:0;border-top:1px solid {border_c};margin:14px 0;'/>")
            i += 1
            continue
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            sizes = {1: "22px", 2: "18px", 3: "15px", 4: "13.5px"}
            htxt = _format_inline_md(_html.escape(hm.group(2)), verified_set, warn_tokens, fail_tokens, for_print=for_print)
            body_parts.append(
                f"<h{lvl} style='color:{fg_h};font-size:{sizes[lvl]};margin:16px 0 8px 0;border-bottom:{'1px solid ' + border_c if lvl <= 2 else 'none'};padding-bottom:4px;'>{htxt}</h{lvl}>"
            )
            i += 1
            continue
        # GFM table block
        if stripped.startswith("|") and stripped.endswith("|"):
            tbl_rows: list[list[str]] = []
            while i < n and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c or "---") for c in cells):
                    tbl_rows.append(cells)
                i += 1
            if tbl_rows:
                t_html = ["<table style='border-collapse:collapse;width:100%;margin:10px 0;font-size:13px;'>"]
                for r_idx, row in enumerate(tbl_rows):
                    tag = "th" if r_idx == 0 else "td"
                    bg = f"background:{tbl_hdr};" if r_idx == 0 else ""
                    t_html.append("<tr>" + "".join(
                        f"<{tag} style='{bg}border:1px solid {border_c};padding:6px 8px;text-align:left;'>"
                        f"{_format_inline_md(_html.escape(c), verified_set, warn_tokens, fail_tokens, for_print=for_print)}</{tag}>"
                        for c in row
                    ) + "</tr>")
                t_html.append("</table>")
                body_parts.append("".join(t_html))
            continue
        if stripped.startswith(">"):
            qtxt = _format_inline_md(_html.escape(stripped.lstrip(">").strip()), verified_set, warn_tokens, fail_tokens, for_print=for_print)
            body_parts.append(
                f"<blockquote style='margin:8px 0;padding:8px 12px;border-left:3px solid #38BDF8;background:{bq_bg};'>{qtxt}</blockquote>"
            )
            i += 1
            continue
        if re.match(r"^([-*•]|\d+\.)\s+", stripped):
            items_html: list[str] = []
            while i < n and re.match(r"^\s*([-*•]|\d+\.)\s+", lines[i]):
                item_body = re.sub(r"^\s*([-*•]|\d+\.)\s+", "", lines[i]).strip()
                items_html.append(
                    f"<li style='margin:4px 0;'>{_format_inline_md(_html.escape(item_body), verified_set, warn_tokens, fail_tokens, for_print=for_print)}</li>"
                )
                i += 1
            body_parts.append("<ul style='margin:6px 0 10px 18px;padding:0;'>" + "".join(items_html) + "</ul>")
            continue

        ptxt = _format_inline_md(_html.escape(stripped), verified_set, warn_tokens, fail_tokens, for_print=for_print)
        body_parts.append(f"<p style='margin:6px 0;line-height:1.7;'>{ptxt}</p>")
        i += 1

    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'><title>Investment Agent 周报审阅</title></head>"
        f"<body style='font-family:\"Microsoft YaHei\",system-ui,sans-serif;background:{bg_page};color:{fg_page};"
        f"padding:16px 22px;line-height:1.68;font-size:13.5px;'>"
        + "\n".join(body_parts)
        + "</body></html>"
    )


def _extract_metric_map(md_text: str) -> dict[str, float]:
    prose = re.sub(r"<!--.*?-->", "", md_text or "", flags=re.S)
    out: dict[str, float] = {}
    for label, pat in _COMPARE_METRICS:
        m = re.search(pat, prose, flags=re.I)
        if m:
            try:
                out[label] = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return out


def build_week_comparison_html(
    cur_md: str,
    prev_md: str,
    *,
    cur_name: str = "本期周报",
    prev_name: str = "上期周报",
) -> str:
    """Build an HTML comparison between ``cur_md`` and ``prev_md`` (metric delta table + section diff)."""
    cur_vals = _extract_metric_map(cur_md)
    prev_vals = _extract_metric_map(prev_md)
    rows_html: list[str] = []
    for label, _pat in _COMPARE_METRICS:
        if label not in cur_vals and label not in prev_vals:
            continue
        pv = prev_vals.get(label)
        cv = cur_vals.get(label)
        delta_s = "—"
        d_color = "#94A3B8"
        if pv is not None and cv is not None:
            diff = cv - pv
            pct = (diff / abs(pv) * 100.0) if pv != 0 else 0.0
            delta_s = f"{diff:+.2f} ({pct:+.2f}%)"
            d_color = "#34D399" if diff > 0 else ("#FB7185" if diff < 0 else "#94A3B8")
        rows_html.append(
            "<tr>"
            f"<td style='border:1px solid #334155;padding:6px 8px;'>{_html.escape(label)}</td>"
            f"<td style='border:1px solid #334155;padding:6px 8px;'>{f'{pv:.2f}' if pv is not None else '—'}</td>"
            f"<td style='border:1px solid #334155;padding:6px 8px;font-weight:bold;'>{f'{cv:.2f}' if cv is not None else '—'}</td>"
            f"<td style='border:1px solid #334155;padding:6px 8px;color:{d_color};font-weight:bold;'>{delta_s}</td>"
            "</tr>"
        )

    cur_lines = [ln.strip() for ln in re.sub(r"<!--.*?-->", "", cur_md or "", flags=re.S).splitlines() if ln.strip()]
    prev_lines = [ln.strip() for ln in re.sub(r"<!--.*?-->", "", prev_md or "", flags=re.S).splitlines() if ln.strip()]
    diff_lines: list[str] = []
    for dl in list(difflib.unified_diff(prev_lines, cur_lines, fromfile=prev_name, tofile=cur_name, lineterm="", n=1))[:140]:
        esc = _html.escape(dl)
        if dl.startswith("+") and not dl.startswith("+++"):
            diff_lines.append(f"<div style='background:#064E3B;color:#A7F3D0;padding:2px 6px;'>{esc}</div>")
        elif dl.startswith("-") and not dl.startswith("---"):
            diff_lines.append(f"<div style='background:#4C0519;color:#FECDD3;padding:2px 6px;'>{esc}</div>")
        elif dl.startswith("@@"):
            diff_lines.append(f"<div style='color:#38BDF8;margin-top:6px;font-weight:bold;'>{esc}</div>")
        else:
            diff_lines.append(f"<div style='color:#94A3B8;padding:1px 6px;'>{esc}</div>")

    tbl_section = (
        "<table style='border-collapse:collapse;width:100%;margin:10px 0;font-size:13px;'>"
        "<tr style='background:#1E293B;'>"
        f"<th style='border:1px solid #334155;padding:6px 8px;text-align:left;'>核心指标</th>"
        f"<th style='border:1px solid #334155;padding:6px 8px;text-align:left;'>{_html.escape(prev_name)}</th>"
        f"<th style='border:1px solid #334155;padding:6px 8px;text-align:left;'>{_html.escape(cur_name)}</th>"
        "<th style='border:1px solid #334155;padding:6px 8px;text-align:left;'>跨期变化</th></tr>"
        + "".join(rows_html)
        + "</table>"
        if rows_html
        else "<p style='color:#94A3B8;'>未在两期报告中匹配到共同核心数值指标。</p>"
    )
    return (
        "<!DOCTYPE html><html lang='zh-CN'><body style='font-family:\"Microsoft YaHei\",system-ui,sans-serif;"
        "background:#0B1120;color:#E2E8F0;padding:16px 20px;line-height:1.6;font-size:13px;'>"
        f"<h2 style='color:#F8FAFC;margin-top:0;'>🔄 周报跨期对比：{_html.escape(cur_name)} vs {_html.escape(prev_name)}</h2>"
        "<h3 style='color:#38BDF8;'>一、核心锚点数值跨期变动</h3>"
        f"{tbl_section}"
        "<h3 style='color:#38BDF8;margin-top:18px;'>二、正文关键段落增删对照（绿=本期新增，红=上期原文）</h3>"
        "<div style='font-family:Consolas,monospace;font-size:12.5px;background:#0F172A;border:1px solid #334155;border-radius:8px;padding:10px;'>"
        + ("".join(diff_lines) if diff_lines else "<div>两份报告内容完全一致。</div>")
        + "</div></body></html>"
    )


def export_html_to_pdf(html_text: str, pdf_path: Path) -> None:
    """Render print-styled HTML directly to an A4 PDF file via built-in ``PySide6.QtGui.QPdfWriter``."""
    from PySide6.QtGui import QPageSize, QPdfWriter, QTextDocument

    writer = QPdfWriter(str(pdf_path))
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setResolution(300)
    doc = QTextDocument()
    doc.setHtml(html_text)
    doc.print_(writer)
