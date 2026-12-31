"""Gate B compatibility: snapshot ``week_chg`` backfill, prior-value false-positive filter & surgical self-repair.

1. **Global asset change anchor backfill**: Upstream ``snapshot_builder.build_anchors`` looks up
   ``d.get('pct_change')`` instead of ``d.get('week')`` / ``'mtd'`` / ``'ytd'``, so ``anchors_YYYYMMDD.json``
   lacks ``global_market.data.<ASSET>.week_chg`` (causing ``WTI周涨跌`` / ``黄金周涨跌`` / ``BTC周涨跌`` to emit
   ``⚠️ 待复核``). ``enrich_global_change_anchors`` populates those missing change anchors on an in-memory
   shallow copy directly from the bound ``research_snapshot_*.json`` without touching ``anchors_YYYYMMDD.json``
   on disk (preserving ``verify_anchor_batch`` SHA-256 and deterministic reconstruction checks).
2. **Prior-context false-positive filter**: Reconciles Step 1 (``REPORT_CHECKS``) with Step 1.5
   (``check_indicators``) when a report cites an anchor's verified prior value in explicit prior context.
3. **Gate B surgical self-repair**: When an LLM-generated ``*_CANDIDATE.md`` fails Gate B on 1–4 localized
   issues (e.g. missing ``沪深两市`` turnover label or a single typo), requests minimal JSON ``find -> replace``
   patches against authoritative anchors, re-runs full Gate B validation, and keeps the patch only if FAIL
   errors strictly drop (or warnings drop with 0 FAIL errors); otherwise rolls back byte-for-byte.
"""
from __future__ import annotations

import functools
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Callable

from ia_desktop.core.paths import engine_root_dir

_STEP1_ERR_RE = re.compile(r"^(?:❌|🚨 (?:疑似指标混淆|严重错误)) (?P<name>[^:\[\]]+?): 报告=(?P<val>-?[0-9]+(?:\.[0-9]+)?)")
_ANCHOR_KEY_IN_WARN_RE = re.compile(r"\(([A-Za-z0-9_.\u4e00-\u9fff=]+)\)")
_QUOTED_SNIPPET_RE = re.compile(r'"([^"\n]{3,120})"')

_GLOBAL_OLD_ID: dict[str, str] = {
    "GOLD_F": "GOLD",
    "SILVER_F": "SILVER",
    "WTI_F": "WTI",
    "BRENT_F": "BRENT",
    "USDJPY": "JPY=X",
    "USDCNY": "CNY=X",
    "GBPUSD": "GBPUSD=X",
}

_REPAIRED_CANDIDATES: set[str] = set()


def reset_validator_compat_state() -> None:
    """Clear per-process repair guard set (for unit tests)."""
    _REPAIRED_CANDIDATES.clear()


def _find_bound_snapshot(anchors: dict[str, Any], report_path: Any = None) -> tuple[dict[str, Any] | None, str]:
    snap_name = ""
    for info in anchors.values():
        if isinstance(info, dict):
            sf = str(info.get("source_file") or "").strip()
            if sf.startswith("research_snapshot_") and sf.endswith(".json"):
                snap_name = os.path.basename(sf)
                break
    if not snap_name:
        return None, ""
    cand_dirs: list[Path] = []
    if report_path:
        try:
            rp = Path(str(report_path)).resolve()
            cand_dirs.extend([rp.parent / "data" / "daily", rp.parent.parent / "data" / "daily", rp.parent.parent.parent / "data" / "daily"])
        except Exception:
            pass
    try:
        cand_dirs.append(engine_root_dir() / "data" / "daily")
    except Exception:
        pass
    for d in cand_dirs:
        p = d / snap_name
        if p.is_file() and not p.is_symlink():
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    return doc, snap_name
            except Exception:
                continue
    return None, snap_name


def enrich_global_change_anchors(
    anchors: dict[str, Any] | None,
    report_path: Any = None,
    *,
    snapshot_doc: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Return ``(shallow_copied_anchors, added_count)`` with missing global ``.week_chg/.mtd_chg/.ytd_chg``."""
    if not isinstance(anchors, dict) or not anchors:
        return (dict(anchors) if isinstance(anchors, dict) else {}), 0
    snap = snapshot_doc
    snap_file = str((snapshot_doc or {}).get("snapshot_id") or "") + ".json" if snapshot_doc else ""
    if snap is None:
        snap, snap_file = _find_bound_snapshot(anchors, report_path)
    if not isinstance(snap, dict):
        return dict(anchors), 0

    as_of_raw = str(snap.get("target_date") or "")
    as_of = f"{as_of_raw[:4]}-{as_of_raw[4:6]}-{as_of_raw[6:8]}" if len(as_of_raw) == 8 and as_of_raw.isdigit() else ""
    out = dict(anchors)
    added = 0
    for fact in snap.get("facts") or []:
        if not isinstance(fact, dict):
            continue
        mid = str(fact.get("metric_id") or "").strip()
        if not mid:
            continue
        old = _GLOBAL_OLD_ID.get(mid, mid)
        base = f"global_market.data.{old}"
        src_obj = fact.get("source") or {}
        collector = src_obj.get("collector") if isinstance(src_obj, dict) else ""
        if collector != "global_market_collector" and f"{base}.close" not in out:
            continue
        derived = fact.get("derived") or {}
        if not isinstance(derived, dict):
            continue
        obs = str(fact.get("observation_date") or "")
        for fld, dkey in (("week_chg", "week"), ("mtd_chg", "mtd"), ("ytd_chg", "ytd")):
            akey = f"{base}.{fld}"
            if akey in out:
                continue
            d_sub = derived.get(dkey)
            val = d_sub.get("pct_change") if isinstance(d_sub, dict) else None
            if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
                continue
            rec: dict[str, Any] = {
                "value": float(val),
                "source_file": snap_file or f"{snap.get('snapshot_id', 'research_snapshot')}.json",
                "as_of": as_of or (out.get(f"{base}.close") or {}).get("as_of", ""),
                "tolerance_pct": 1.0,
                "metric_id": mid,
                "quality": fact.get("quality_status"),
                "fact_id": fact.get("fact_id"),
            }
            if obs:
                rec["obs_date"] = obs[:10]
            out[akey] = rec
            added += 1
    return out, added


def _prev_ctx_values(mod: Any, prose: str, spec: dict) -> list[float]:
    try:
        hits = mod._indicator_report_values(prose, spec)
    except Exception:
        return []
    return [float(v) for v, is_prev, _is_spec in hits if is_prev]


def filter_prior_context_false_positives(mod: Any, report_text: str, anchors: dict, warnings: list) -> list:
    """Return ``warnings`` without Step 1 errors that are verified prior-value citations."""
    checks = getattr(mod, "REPORT_CHECKS", None) or []
    specs = {str(s.get("id")): s for s in (getattr(mod, "INDICATOR_SPECS", None) or []) if isinstance(s, dict)}
    if not checks or not specs or not isinstance(warnings, list):
        return warnings
    name_to_canon: dict[str, str] = {}
    for row in checks:
        try:
            name_to_canon.setdefault(str(row[0]), str(row[5]))
        except Exception:
            continue
    prose = re.sub(r"<!--.*?-->", "", report_text or "", flags=re.DOTALL)
    budget: dict[str, list[float]] = {}
    kept: list = []
    for w in warnings:
        m = _STEP1_ERR_RE.match(str(w)) if isinstance(w, str) else None
        canon = name_to_canon.get(m.group("name").strip()) if m else None
        spec = specs.get(canon or "")
        if not m or spec is None:
            kept.append(w)
            continue
        prev_info = anchors.get(spec.get("prev")) if isinstance(anchors, dict) else None
        prev = prev_info.get("value") if isinstance(prev_info, dict) else None
        try:
            val = float(m.group("val"))
            prev_f = float(prev)
        except (TypeError, ValueError):
            kept.append(w)
            continue
        tol = max(float(spec.get("tol") or 0.0), 1e-9)
        if abs(val - prev_f) > tol:
            kept.append(w)
            continue
        pool = budget.setdefault(canon, _prev_ctx_values(mod, prose, spec))
        idx = next((i for i, v in enumerate(pool) if abs(v - val) <= tol), None)
        if idx is None:
            kept.append(w)
            continue
        pool.pop(idx)
        print(
            f"  ⬜ {m.group('name').strip()}: 前值语境引用[{val}](=锚点前值{prev_f},Step1.5已核验),"
            f"非现值断言,撤销Step1误报 [desktop-compat]",
            flush=True,
        )
    return kept


_STRUCTURAL_ERROR_MARKERS: tuple[str, ...] = (
    "报告结构严重残缺",
    "报告篇幅异常偏短",
    "报告尾部疑似异常截断",
)

_REQUIRED_REPORT_SECTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("一、全球宏观概览", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:一|1)[、.\s）)]\s*[^\n]*(?:宏观|经济体|概览)", re.M)),
    ("二、全球资产概览", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:二|2)[、.\s）)]\s*[^\n]*(?:资产|市场)", re.M)),
    ("三、本周重要变化", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:三|3)[、.\s）)]\s*[^\n]*(?:变化|变动)", re.M)),
    ("四、跨经济体/跨资产比较", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:四|4)[、.\s）)]\s*[^\n]*(?:跨经济体|跨资产|比较)", re.M)),
    ("五、研究性解释", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:五|5)[、.\s）)]\s*[^\n]*(?:解释|驱动)", re.M)),
    ("六、后续观察", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:六|6)[、.\s）)]\s*[^\n]*(?:后续|观察|跟踪)", re.M)),
    ("七、数据与来源说明", re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:七|7)[、.\s）)]\s*[^\n]*(?:数据|来源|说明)", re.M)),
)
_MID_TOKEN_TAIL_RE = re.compile(
    r"(?:[,，、:：；;+\-*/=<>（(\[「『“]|[A-Za-z\u4e00-\u9fff][0-9]+(?:\.[0-9]*)?)$"
)
_FORMAL_REPORT_NAME_RE = re.compile(r"^weekly_report_(\d{8})\.md$")


def is_fail_level_warning(w: Any) -> bool:
    s = str(w or "").lstrip()
    return s.startswith("❌") or s.startswith("🚨")


def _is_repairable_warning(w: Any) -> bool:
    s = str(w or "").lstrip()
    if any(mk in s for mk in _STRUCTURAL_ERROR_MARKERS):
        return False
    return is_fail_level_warning(s) or ("A股口径" in s)


def _strip_report_chrome(report_text: str) -> str:
    prose = re.sub(r"<!--.*?-->", "", report_text or "", flags=re.DOTALL)
    deg_idx = prose.find("> ⚠️ **数据质量降级披露(自动追加)**")
    if deg_idx >= 0:
        prose = prose[:deg_idx]
    return prose.strip()


def check_report_structural_completeness(report_text: str, *, min_chars: int = 1400) -> list[str]:
    """Return FAIL-level ``🚨`` errors when an LLM narrative weekly report is truncated or missing core sections."""
    raw = report_text or ""
    if "> 生成模式: data-only" in raw or "## 数据与来源说明(data-only)" in raw:
        return []
    prose = _strip_report_chrome(raw)
    errors: list[str] = []
    missing = [label for label, pat in _REQUIRED_REPORT_SECTIONS if not pat.search(prose)]
    if len(missing) >= 2 or "七、数据与来源说明" in missing:
        errors.append(
            f"🚨 报告结构严重残缺(疑似输出截断): 缺失核心章节[{', '.join(missing)}]，拒绝作为正式周报发布"
        )
    if len(prose) < min_chars:
        errors.append(
            f"🚨 报告篇幅异常偏短({len(prose)}字符 < {min_chars}字符完整度门限)，疑似输出截断，拒绝作为正式周报发布"
        )
    prose_lines = [ln.strip() for ln in prose.splitlines() if ln.strip() and ln.strip() != "---"]
    if prose_lines:
        last_ln = prose_lines[-1]
        if last_ln.startswith("#") or _MID_TOKEN_TAIL_RE.search(last_ln):
            tail_snip = last_ln[-36:]
            errors.append(
                f'🚨 报告尾部疑似异常截断(末行未完结: "{tail_snip}")，拒绝作为正式周报发布'
            )
    return errors


def quarantine_truncated_formal_reports(weekly_dir: Path | str) -> list[str]:
    """Isolate previously published truncated narrative reports (e.g. <2200-char half-drafts) so they never pollute ``load_previous_report``."""
    wdir = Path(weekly_dir)
    if not wdir.is_dir():
        return []
    actions: list[str] = []
    for p in sorted(wdir.iterdir()):
        if not p.is_file() or p.is_symlink():
            continue
        m = _FORMAL_REPORT_NAME_RE.match(p.name)
        if not m:
            continue
        ymd = m.group(1)
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        if "> 生成模式: data-only" in text or "## 数据与来源说明(data-only)" in text:
            continue
        prose = _strip_report_chrome(text)
        struct_errs = check_report_structural_completeness(text)
        if not struct_errs or len(prose) >= 2200:
            continue
        dst_md = wdir / f"weekly_report_{ymd}_UNVALIDATED.md"
        if dst_md.exists():
            dst_md = wdir / f"weekly_report_{ymd}_TRUNCATED_UNVALIDATED.md"
        status_p = wdir / f"report_status_{ymd}.json"
        dst_st = wdir / f"report_status_{ymd}_UNVALIDATED.json"
        try:
            os.replace(p, dst_md)
            if status_p.is_file():
                os.replace(status_p, dst_st)
            actions.append(
                f"已自动隔离历史截断残稿 {p.name} ({len(prose)} 字符 -> {dst_md.name})，避免污染「上期报告摘要」"
            )
        except OSError:
            continue
    return actions


def parse_surgical_patches(reply_text: str) -> list[tuple[str, str]]:
    """Extract ``[(find_str, replace_str)]`` from an LLM JSON response."""
    raw = (reply_text or "").strip()
    if not raw:
        return []
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", raw, flags=re.S)
    blob = fence.group(1) if fence else ""
    if not blob:
        l_idx, r_idx = raw.find("["), raw.rfind("]")
        if 0 <= l_idx < r_idx:
            blob = raw[l_idx : r_idx + 1]
    if not blob:
        return []
    try:
        arr = json.loads(blob)
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out: list[tuple[str, str]] = []
    for item in arr[:8]:
        if not isinstance(item, dict):
            continue
        f_s = str(item.get("find") or "")
        r_s = str(item.get("replace") or "")
        if len(f_s.strip()) >= 4 and len(r_s.strip()) >= 4 and f_s != r_s and "\n#" not in f_s:
            out.append((f_s, r_s))
    return out


def apply_surgical_patches(report_text: str, patches: list[tuple[str, str]]) -> tuple[str, int]:
    """Apply verified substring replacements without removing Markdown headings or truncating prose."""
    cur = report_text
    applied = 0
    for f_s, r_s in patches:
        if f_s.lstrip().startswith("#") and not r_s.lstrip().startswith("#"):
            continue
        if f_s in cur:
            cur = cur.replace(f_s, r_s, 1)
            applied += 1
    if applied == 0 or len(cur) < int(len(report_text) * 0.90):
        return report_text, 0
    return cur, applied


def _number_search_variants(num_tok: str) -> list[str]:
    """Generate formatting variants (e.g. ``3500.0`` -> ``3,500.00``, ``3,500``, ``3500``; ``5.2`` -> ``5.20``)."""
    out = [num_tok]
    try:
        val = float(num_tok)
    except ValueError:
        return out
    abs_v = abs(val)
    sign = "-" if num_tok.startswith("-") else ""
    if abs_v == int(abs_v):
        iv = int(abs_v)
        cands = [f"{sign}{iv}", f"{sign}{iv:,}", f"{sign}{iv}.0", f"{sign}{iv}.00", f"{sign}{iv:,}.0", f"{sign}{iv:,}.00"]
    else:
        cands = [
            f"{sign}{abs_v:.1f}",
            f"{sign}{abs_v:.2f}",
            f"{sign}{abs_v:,.1f}",
            f"{sign}{abs_v:,.2f}",
            f"{sign}{abs_v:g}",
        ]
    for c in cands:
        if c not in out:
            out.append(c)
    return out


_BRACKET_SPEC_ID_RE = re.compile(r"\[([A-Z0-9_]+)\]")
_WARN_NAME_ANCHOR_HINTS: dict[str, tuple[str, ...]] = {
    "黄金价格": ("global_market.data.GOLD.close",),
    "黄金周涨跌": ("global_market.data.GOLD.week_chg", "global_market.data.GOLD.close"),
    "WTI油价": ("global_market.data.WTI.close",),
    "WTI周涨跌": ("global_market.data.WTI.week_chg", "global_market.data.WTI.close"),
    "BTC": ("global_market.data.BTC.close",),
    "BTC周涨跌": ("global_market.data.BTC.week_chg", "global_market.data.BTC.close"),
    "SPX收盘": ("global_market.data.SPX.close",),
    "DXY": ("global_market.data.DXY.close",),
    "VIX": ("global_market.data.VIX.close",),
    "10Y收益率": ("macro.data.UST_10Y.value", "macro.data.UST_10Y.prev"),
    "30Y收益率": ("macro.data.UST_30Y.value", "macro.data.UST_30Y.prev"),
    "HY_OAS": ("macro.data.HY_OAS.value", "macro.data.HY_OAS.prev"),
    "CCC_OAS": ("macro.data.CCC_OAS.value", "macro.data.CCC_OAS.prev"),
}


def _collect_repair_context(
    mod: Any,
    report_text: str,
    anchors: dict[str, Any],
    warnings: list[str],
) -> tuple[list[str], list[str]]:
    lines = [ln.strip() for ln in (report_text or "").splitlines() if ln.strip() and not ln.lstrip().startswith("<!--")]
    snippets: list[str] = []
    anchor_facts: list[str] = []
    seen_ak: set[str] = set()
    specs_by_id = {
        str(s.get("id")): s
        for s in (getattr(mod, "INDICATOR_SPECS", None) or [])
        if isinstance(s, dict) and s.get("id")
    }

    def _add_anchor_key(ak: str, *, is_prev: bool = False) -> None:
        if not ak or ak not in anchors or ak in seen_ak:
            return
        seen_ak.add(ak)
        inf = anchors[ak]
        tag = " (前值)" if is_prev else f" (观测日: {inf.get('obs_date', '?')})"
        anchor_facts.append(f"- {ak}{tag} = {inf.get('value')}")

    for w in warnings:
        if not _is_repairable_warning(w):
            continue
        exact_quotes = [qm.group(1) for qm in _QUOTED_SNIPPET_RE.finditer(w)]
        raw_nums = [nm.group(0) for nm in re.finditer(r"-?[0-9]+(?:\.[0-9]+)?", w) if len(nm.group(0)) >= 2]
        primary_num_variants = _number_search_variants(raw_nums[0]) if raw_nums else []
        name_toks: list[str] = []
        name_m = re.match(r"^(?:❌|🚨[^:]*?|⚠️)\s*([^:\[\]]+)", w.strip())
        if name_m and name_m.group(1).strip():
            w_name = name_m.group(1).strip().split()[-1]
            name_toks.append(w_name)
            for base_lbl in ("黄金", "WTI", "油价", "BTC", "比特币", "SPX", "标普", "DXY", "美元", "VIX", "10Y", "30Y", "美债", "高收益", "HY", "CCC", "失业率", "信心", "上证"):
                if base_lbl in w_name and base_lbl not in name_toks:
                    name_toks.append(base_lbl)
            for hk in _WARN_NAME_ANCHOR_HINTS.get(w_name, ()):
                _add_anchor_key(hk, is_prev=hk.endswith((".prev", ".prev_value")))
        for bm in _BRACKET_SPEC_ID_RE.finditer(w):
            sid = bm.group(1)
            spec = specs_by_id.get(sid)
            if spec:
                _add_anchor_key(str(spec.get("cur") or ""))
                _add_anchor_key(str(spec.get("prev") or ""), is_prev=True)
                for base_lbl in ("10Y", "10年", "30Y", "30年", "TIPS", "实际利率", "HY", "高收益", "CCC", "失业率", "信心"):
                    if base_lbl in str(spec.get("alias") or "") and base_lbl not in name_toks:
                        name_toks.append(base_lbl)

        scored_lines: list[tuple[int, str]] = []
        for ln in lines:
            if ln in snippets:
                continue
            has_quote = any(q and q in ln for q in exact_quotes)
            has_num = any(nv in ln for nv in primary_num_variants)
            has_name = any(nt in ln for nt in name_toks)
            score = (4 if has_quote else 0) + (2 if has_num else 0) + (1 if has_name else 0)
            if score >= 2 or (score == 1 and not primary_num_variants and not exact_quotes):
                scored_lines.append((score, ln[:280]))
        scored_lines.sort(key=lambda pair: pair[0], reverse=True)
        for _sc, sln in scored_lines[:3]:
            if sln not in snippets:
                snippets.append(sln)
                if len(snippets) >= 14:
                    break

        for km in _ANCHOR_KEY_IN_WARN_RE.finditer(w):
            ak = km.group(1)
            _add_anchor_key(ak)
            for p_cand in (ak.replace(".value", ".prev_value"), ak.replace(".value", ".prev")):
                if p_cand != ak:
                    _add_anchor_key(p_cand, is_prev=True)
    if any("A股口径" in str(w) for w in warnings):
        for tk in ("china.turnover.total_amount_billion", "china.turnover.sh_amount_billion", "china.turnover.sz_amount_billion"):
            if tk in anchors and tk not in seen_ak:
                seen_ak.add(tk)
                anchor_facts.append(f"- {tk} = {anchors[tk].get('value')} 亿元 (沪深两市/沪市/深市)")
    return snippets[:14], anchor_facts[:20]


def _default_repair_llm_call(system_prompt: str, user_prompt: str) -> str:
    from ia_desktop.llm.client import chat_completion
    from ia_desktop.llm.presets import resolve_llm_config

    cfg = resolve_llm_config(reasoning_effort="none")
    if not cfg.get("complete"):
        return ""
    res = chat_completion(
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        config=cfg,
        temperature=0.0,
        max_tokens=1200,
        timeout=120,
    )
    return str(res.get("content") or "") if isinstance(res, dict) else str(res or "")


A_SHARE_SCOPE_VALID_LABELS: list[str] = [
    "全A", "全市场", "上证", "沪深", "两市", "沪深京", "主板",
    "沪市", "深市", "深证", "深成指", "北证", "北交所", "创业板", "科创",
    "中证", "港股", "恒生", "恒指", "南向", "北向", "港股通", "陆股通",
    "ETF", "板块", "行业", "主力", "个股", "美股",
]
A_SHARE_SCOPE_PATTERNS: list[str] = [
    r"([^\n。；;，,、]{0,24}(?:成交额|成交量|turnover)[^。\n|｜]{0,30}?(?:亿|billion))",
]

_BARE_YIELD_NEG_LB = (
    r"(?<!日本)(?<!日债)(?<!德国)(?<!德债)(?<!欧债)(?<!欧元)(?<!中国)(?<!中债)(?<!国开)(?<!英国)(?<!英债)(?<!法债)(?<!意债)(?<!实际)(?<!中美)(?<!美日)(?<!美德)(?<!美欧)"
    r"(?<!欧元区)(?<!JGB)(?<!CGB)(?<!ECB)(?<!BOJ)(?<!BEI)(?<!日本 )(?<!日债 )(?<!德国 )(?<!德债 )(?<!欧债 )(?<!中国 )(?<!中债 )(?<!英国 )(?<!英债 )(?<!实际 )"
    r"(?<!Bund)(?<!Gilt)(?<!TIPS)(?<!欧元区 )(?<!JGB )(?<!CGB )(?<!ECB )(?<!BOJ )(?<!BEI )"
    r"(?<!Bund )(?<!Gilt )(?<!TIPS )"
)
_STEP1_YIELD_BRIDGE = (
    r"(?:(?!(?:利差|息差|点差|价差|差值|spread|日债|日本|德债|德国|欧债|欧元区|中债|中国|英债|英国|实际|盈亏平衡))"
    r"[^0-9\n。；;、|｜]){0,24}?(?:[|｜][ \t*_`]{0,6})?"
)
_EXPLICIT_US_YIELD_RE = re.compile(r"UST|美债|美国", re.IGNORECASE)
_NON_US_CLAUSE_PREFIX_RE = re.compile(
    r"(?:日本|日债|JGB|BOJ|德国|德债|Bund|欧元区|欧债|欧元|ECB|中国|中债|CGB|国开|英国|英债|Gilt|法债|意债|"
    r"实际|TIPS|盈亏平衡|BEI|中美|美日|美德|美欧|日美|德美|欧日|利差|息差|点差|价差)",
    re.IGNORECASE,
)
_FOREIGN_ECONOMY_LINE_RE = re.compile(
    r"日本|日债|JGB|BOJ|德国|德债|Bund|欧元区|欧债|ECB|中国|中债|CGB|人民银行|英国|英债|Gilt|港股|香港",
    re.IGNORECASE,
)
_US_ECONOMY_LINE_RE = re.compile(r"美国|美债|UST|美联储|\bFed\b|\bUS\b", re.IGNORECASE)
_HEADING_LINE_RE = re.compile(r"^\s*(?:(#{1,6})\s+|\*\*[0-9一二三四五六七八]+[.、）)]\s*)(.+?)(?:\*\*)?\s*$")
_FOREIGN_HEADING_RE = re.compile(r"欧元区|欧债|德国|日本|中国|A股|港股|香港|英国")
_MULTI_OR_US_HEADING_RE = re.compile(
    r"美国|美债|全球|跨经济体|跨资产|四经济体|比较|对比|对照|利差|分化|概览|重要变化|研究性解释|后续观察|数据与来源"
)
_BASE_STOP2_TERMS = (
    r"BEI|CPI|PCE|TIPS|CCC|BB_OAS|B_OAS|IG_OAS|HY_IG_DIFF|OAS|UNRATE|UMCSENT|VIX|SPX|GOLD|GLD|WTI|USO|"
    r"JGB|BUND|Bund|CGB|Gilt|DXY|NDX|RUT|DAX|CAC|TLT|IEF|SHY|HYG|LQD|SOFR|DFF|WALCL|LPR|DR007|HICP|PMI|GDP|"
    r"非农|失业率|消费者信心|密歇根|初请|零售|JOLTS|时薪|职位空缺|黄金|白银|原油|油价|标普|美元指数|日经|恒生|恒指|上证|"
    r"深证|创业板|沪深|两融|南向|纳斯达克|道琼斯|"
    r"日债|日本|德债|德国|欧债|欧元区|欧元|法债|意债|中债|中国|国开|英债|英国|盈亏平衡|通胀预期|[0-9]+Y"
)
_CREDIT_SUBTIER_STOP = (
    r"(?<![A-Za-z])(?:AAA|AA|BBB|BB|IG)(?![A-Za-z])|"
    r"(?<![A-Za-z])B(?:\s*(?:级|评级|档|债|利差|OAS)|_[A-Z]+|(?=\s*[:：=/]?\s*[*_` ]*[0-9]))|"
    r"投资级|高评级"
)
_CURRENT_LEVEL_VERB_RE = re.compile(
    r"(?:收于|收盘|收报|现报|现价|最新(?:值|报)?|当前(?:值|为|报)?|目前(?:为|报)?|录得)\s*[*_` ]*\$?\s*$"
)
_EXTRA_PRE_THRESHOLD_RE = re.compile(
    r"上行至|下行至|跌至|涨至|走高至|走低至|冲高至|回撤至|下探|上探|上冲|冲击|试探|测试|考验|逼近|挑战|失守|守住|企稳于|"
    r"看向|迈向|一旦|倘若|如果|情景|触发位|观察位|监控位|关键位|压力位?|支撑位?|阻力位?|整数位|心理位|防线|上限|下限"
)
_POST_NUM_THRESHOLD_RE = re.compile(
    r"^\s*[*_` ]*[%％]?\s*[*_` ]*(?:美元(?:/盎司|/桶)?|USD|点|bp|bps|pp)?\s*[*_` ]*(?:的)?\s*"
    r"(?:整数|心理|关键|重要|核心|技术|下方|上方|短期|中期|下一)?\s*"
    r"(?:关口|支撑位?|阻力位?|压力位?|防线|阈值|红线|警戒线|警告线|恐慌线|目标位?|观察位|监控位|触发位|上限|下限|区间|一线|上方|下方|以上|以下|以内)"
)
_NON_WEEK_CHANGE_GUARD = r"日内|单日|当日|今日|昨日|日涨|日跌|日变|24h|24小时|高点|峰值|低点|累计|年内|月内|季度|本季"
_PATCHED_CHANGE_PATTERNS: dict[str, str] = {
    "WTI周涨跌": (
        rf"(?:WTI(?![A-Za-z0-9_])|(?<!布伦特)(?<!Brent)(?<!Brent )(?<!USO\()(?<!USO（)(?<!USO )油价(?!\s*ETF))"
        rf"(?:(?!(?:Brent|BRENT|布伦特|USO|ETF|天然气|黄金|GOLD|白银|DXY|美元|SPX|标普|NDX|纳指|纳斯达克|BTC|比特币|VIX|EEM|新兴市场|上证|恒生|美债|UST|TIPS|CPI|PCE|BEI|{_NON_WEEK_CHANGE_GUARD}))[^)\n。，；、%]){{0,40}}?"
        r"([+-]?[0-9]{1,3}\.[0-9]+)\s*%"
    ),
    "黄金周涨跌": (
        rf"(?:(?<!SPDR)(?<!SPDR )(?<!GLD\()(?<!GLD（)(?<!GLD )黄金(?!\s*(?:ETF|股|矿|板块|概念))|GOLD(?![A-Za-z0-9_]))"
        rf"(?:(?!(?:GLD|SLV|ETF|白银|SILVER|铂金|铜|WTI|Brent|布伦特|原油|油价|DXY|美元|欧元|日元|SPX|标普|NDX|纳指|纳斯达克|BTC|比特币|VIX|TLT|美债|UST|TIPS|实际利率|上证|恒生|{_NON_WEEK_CHANGE_GUARD}))[^)\n。，；、%]){{0,40}}?"
        r"([+-]?[0-9]{1,3}\.[0-9]+)\s*%"
    ),
    "BTC周涨跌": (
        rf"(?:BTC(?![A-Za-z0-9_])|比特币(?!\s*(?:ETF|股|矿|板块|概念)))"
        rf"(?:(?!(?:ETH|以太坊|SOL|Coinbase|COIN|MSTR|ETF|黄金|GOLD|白银|WTI|原油|油价|DXY|美元|SPX|标普|NDX|纳指|纳斯达克|VIX|美债|UST|上证|恒生|{_NON_WEEK_CHANGE_GUARD}))[^)\n。，；、%]){{0,40}}?"
        r"([+-]?[0-9]{1,3}\.[0-9]+)\s*%"
    ),
}


def _is_non_us_bare_yield_match(prose: str, match_start: int, matched_alias: str) -> bool:
    """Return True when a bare ``10Y/30Y`` match (without ``UST/美债/美国``) belongs to a non-US economy or spread."""
    if _EXPLICIT_US_YIELD_RE.search(matched_alias or ""):
        return False
    line_start = prose.rfind("\n", 0, match_start) + 1
    line_pre = prose[line_start:match_start]
    clause_pre = re.split(r"[。；;、，,|｜]", line_pre)[-1]
    if _NON_US_CLAUSE_PREFIX_RE.search(clause_pre):
        return True
    if _FOREIGN_ECONOMY_LINE_RE.search(line_pre) and not _US_ECONOMY_LINE_RE.search(line_pre):
        return True
    if not _US_ECONOMY_LINE_RE.search(line_pre):
        preceding = prose[max(0, line_start - 1800) : line_start].splitlines()
        for ln in reversed(preceding[-28:]):
            hm = _HEADING_LINE_RE.match(ln)
            if not hm:
                continue
            htext = hm.group(2).strip()
            if _FOREIGN_HEADING_RE.search(htext) and not _MULTI_OR_US_HEADING_RE.search(htext):
                return True
            break
    return False


def _extract_us_cell_from_multi_econ_table(prose: str, match_start: int, match_end: int) -> str | None:
    """For a generic ``| 10Y国债收益率 | ... |`` row in a multi-economy table, return only the US cell (or skip marker)."""
    line_start = prose.rfind("\n", 0, match_start) + 1
    line_end = prose.find("\n", match_end)
    if line_end < 0:
        line_end = len(prose)
    row_line = prose[line_start:line_end]
    if "|" not in row_line and "｜" not in row_line:
        return None
    if re.search(r"[0-9]", prose[line_start:match_start].replace("10", "").replace("30", "")):
        return None
    row_cells = [c.strip() for c in re.split(r"[|｜]", row_line.strip().strip("|｜"))]
    if len(row_cells) < 3:
        return None
    preceding = prose[max(0, line_start - 1200) : line_start].splitlines()
    header_cells: list[str] | None = None
    for ln in reversed(preceding[-12:]):
        s = ln.strip()
        if "|" not in s and "｜" not in s:
            if s:
                break
            continue
        cells = [c.strip() for c in re.split(r"[|｜]", s.strip("|｜"))]
        if all(not c or re.fullmatch(r"[:\-—\s]+", c) for c in cells):
            continue
        header_cells = cells
    if not header_cells or len(header_cells) != len(row_cells):
        return None
    has_foreign_col = any(_FOREIGN_ECONOMY_LINE_RE.search(c) for c in header_cells)
    if not has_foreign_col:
        return None
    for idx, hcol in enumerate(header_cells):
        if idx > 0 and _US_ECONOMY_LINE_RE.search(hcol) and idx < len(row_cells):
            return row_cells[idx]
    return "__SKIP_NON_US_TABLE__"


def _stop2_regex_for_spec(spec_id: str) -> re.Pattern[str]:
    terms = [_BASE_STOP2_TERMS]
    if spec_id not in ("HY_OAS", "CCC_OAS"):
        terms.append(r"利差|息差|点差|价差|差值|spread")
    if spec_id == "HY_OAS":
        terms = [_BASE_STOP2_TERMS.replace("|OAS|", "|"), _CREDIT_SUBTIER_STOP]
    elif spec_id == "CCC_OAS":
        terms = [_BASE_STOP2_TERMS.replace("|OAS|", "|"), r"(?<![A-Za-z])HY(?![A-Za-z])|高收益", _CREDIT_SUBTIER_STOP]
    elif spec_id == "UST_10Y":
        terms.append(r"实际利率|实际收益率|(?:[12357]|20|30)\s*年(?:期)?|10\s*年(?:期)?(?!美债|美国)")
    elif spec_id == "UST_30Y":
        terms.append(r"实际利率|实际收益率|抵押|按揭|房贷|mortgage|(?:[12357]|10|20)\s*年(?:期)?|30\s*年(?:期)?(?!美债|美国)")
    elif spec_id == "TIPS_10Y":
        terms = [
            _BASE_STOP2_TERMS.replace("TIPS|", ""),
            r"利差|息差|点差|价差|差值|spread|UST|名义利率|名义收益率|(?:[12357]|20|30)\s*年(?:期)?",
        ]
    elif spec_id == "TIPS_5Y":
        terms = [
            _BASE_STOP2_TERMS.replace("TIPS|", ""),
            r"利差|息差|点差|价差|差值|spread|UST|名义利率|名义收益率|(?:[1237]|10|20|30)\s*年(?:期)?",
        ]
    return re.compile("|".join(terms))


def _extract_indicator_values_compat(mod: Any, report_text: str, spec: dict[str, Any]) -> list[tuple[float, bool, bool]]:
    """Cross-economy, credit-subtier & table-boundary aware replacement for ``data_validator._indicator_report_values``."""
    prose = re.sub(r"<!--.*?-->", "", report_text or "", flags=re.DOTALL)
    spec_id = str(spec.get("id") or "")
    prev_re = getattr(mod, "_PREV_CONTEXT_RE", None) or re.compile(
        r"上周|前值|前期|上一?期|previous|prior|prev\b|较[^。；\n]{0,6}变动|变化|环比|同比|从"
    )
    spec_re = getattr(mod, "_SPEC_CONTEXT_RE", None) or re.compile(
        r"[≥≤<>]|若|假设|回落|突破|跌破|升破|回升|升至|高于|低于|超过|不及|收复|回到|触及|上方|下方|以内|以上|以下|目标|阈值|触发|站上|站稳|关口|恐慌线|警戒线|警告线|关注区间|红线|支撑|阻力|维持|概率|距离|破[0-9]"
    )
    stop2_re = _stop2_regex_for_spec(spec_id)
    hits: list[tuple[float, bool, bool]] = []

    for m in re.finditer(spec["alias"], prose):
        win: str | None = None
        from_table_cell = False
        if spec_id in ("UST_10Y", "UST_30Y"):
            if _is_non_us_bare_yield_match(prose, m.start(), m.group(0)):
                continue
            if not _EXPLICIT_US_YIELD_RE.search(m.group(0)):
                tbl_cell = _extract_us_cell_from_multi_econ_table(prose, m.start(), m.end())
                if tbl_cell == "__SKIP_NON_US_TABLE__":
                    continue
                if tbl_cell is not None:
                    win = tbl_cell
                    from_table_cell = True

        if win is None:
            win = prose[m.end() : m.end() + 40]
            if "|" in win or "｜" in win:
                parts = re.split(r"[|｜]", win)
                if re.search(r"[0-9]", parts[0]):
                    win = parts[0]
                else:
                    win = f"{parts[0]}|{parts[1]}"

        win_unclipped = win
        stop = re.search(r"[。；;\n、]", win)
        if stop:
            win = win[: stop.start()]
        stop2 = stop2_re.search(win)
        if stop2:
            win = win[: stop2.start()]

        pre_alias_clause = re.split(r"[。；;:：）)\n，,、|｜]", prose[max(0, m.start() - 12) : m.start()])[-1]
        saw_level_num = False
        for nm in re.finditer(r"[0-9]+\.[0-9]+", win):
            v = float(nm.group())
            if abs(v) >= 10000:
                continue
            local = win[max(0, nm.start() - 12) : nm.start()]
            is_prev = bool(prev_re.search(local))
            is_spec = bool(spec_re.search(local))
            if not is_spec and not _CURRENT_LEVEL_VERB_RE.search(local):
                if from_table_cell:
                    raw_tail = win_unclipped[nm.end() : nm.end() + 20]
                else:
                    raw_tail = prose[m.end() + nm.end() : m.end() + nm.end() + 22]
                after_clause = re.split(r"[。；;:：\n、，,|｜]", raw_tail)[0]
                if (
                    _EXTRA_PRE_THRESHOLD_RE.search(local)
                    or _POST_NUM_THRESHOLD_RE.search(after_clause)
                    or (
                        not saw_level_num
                        and not from_table_cell
                        and bool(re.search(r"若|假设|一旦|倘若|如果", pre_alias_clause))
                    )
                ):
                    is_spec = True
            prev_ch = win[nm.start() - 1] if nm.start() > 0 else ""
            before_sign = win[nm.start() - 2] if nm.start() > 1 else ""
            after_unit = win[nm.end() : nm.end() + 4]
            if prev_ch in ("+", "＋"):
                is_prev = True
            elif (
                prev_ch in ("-", "−")
                and not before_sign.isalnum()
                and (bool(re.match(r"\s*(?:pp|bp)\b", after_unit, re.IGNORECASE)) or saw_level_num)
            ):
                is_prev = True
            if not is_prev and not is_spec:
                saw_level_num = True
            hits.append((v, is_prev, is_spec))
    return hits


def _filter_non_us_step1_yield_false_positives(mod: Any, report_text: str, warnings: list[Any]) -> list[Any]:
    """Drop Step 1 ``10Y收益率/30Y收益率`` errors when every mismatching hit came from a non-US subsection/line."""
    if not warnings:
        return warnings
    checks = {
        str(row[0]): row[1]
        for row in (getattr(mod, "REPORT_CHECKS", None) or [])
        if isinstance(row, (list, tuple)) and len(row) >= 6 and row[0] in ("10Y收益率", "30Y收益率")
    }
    if not checks:
        return warnings
    prose = re.sub(r"<!--.*?-->", "", report_text or "", flags=re.DOTALL)
    kept: list[Any] = []
    for w in warnings:
        m = _STEP1_ERR_RE.match(str(w)) if isinstance(w, str) else None
        name = m.group("name").strip() if m else ""
        pat = checks.get(name)
        if not m or not pat:
            kept.append(w)
            continue
        try:
            bad_val = float(m.group("val"))
        except ValueError:
            kept.append(w)
            continue
        has_us_hit = False
        has_non_us_hit = False
        for hm in re.finditer(pat, prose, re.IGNORECASE):
            try:
                hv = float((hm.group(1) or "").replace(",", ""))
            except (ValueError, IndexError):
                continue
            if abs(hv - bad_val) > 1e-6:
                continue
            alias_head = re.match(r"(?:UST\s*(?:10|30)Y|(?:10|30)Y\s*(?:收益率|利率|国债))", hm.group(0), re.IGNORECASE)
            alias_txt = alias_head.group(0) if alias_head else hm.group(0)[:10]
            is_non_us = _is_non_us_bare_yield_match(prose, hm.start(), alias_txt)
            if not is_non_us and not _EXPLICIT_US_YIELD_RE.search(alias_txt):
                tbl_cell = _extract_us_cell_from_multi_econ_table(prose, hm.start(), hm.start() + len(alias_txt))
                if tbl_cell == "__SKIP_NON_US_TABLE__":
                    is_non_us = True
                elif tbl_cell is not None:
                    us_nums = [float(x) for x in re.findall(r"[0-9]+\.[0-9]+", tbl_cell)]
                    if not any(abs(un - bad_val) <= 1e-6 for un in us_nums):
                        is_non_us = True
            if is_non_us:
                has_non_us_hit = True
            else:
                has_us_hit = True
        if has_non_us_hit and not has_us_hit:
            print(f"  ⬜ {name}: 非美经济体小节/跨国表列裸{name[:3]}国债引用[{bad_val}%],非美债断言,撤销Step1误报 [desktop-compat]", flush=True)
            continue
        kept.append(w)
    return kept


def _filter_step1_threshold_context_false_positives(mod: Any, report_text: str, warnings: list[Any]) -> list[Any]:
    """Drop Step 1 level errors when every matching number is accompanied by unit-aware support/resistance/threshold context."""
    if not warnings:
        return warnings
    checks = {
        str(row[0]): row[1]
        for row in (getattr(mod, "REPORT_CHECKS", None) or [])
        if isinstance(row, (list, tuple)) and len(row) >= 6
    }
    if not checks:
        return warnings
    prose = re.sub(r"<!--.*?-->", "", report_text or "", flags=re.DOTALL)
    kept: list[Any] = []
    for w in warnings:
        m = _STEP1_ERR_RE.match(str(w)) if isinstance(w, str) else None
        name = m.group("name").strip() if m else ""
        pat = checks.get(name)
        if not m or not pat:
            kept.append(w)
            continue
        try:
            bad_val = float(m.group("val"))
        except ValueError:
            kept.append(w)
            continue
        has_plain_hit = False
        has_thresh_hit = False
        for hm in re.finditer(pat, prose, re.IGNORECASE):
            try:
                g_idx = 1 if hm.group(1) is not None else 2
                hv = float((hm.group(g_idx) or "").replace(",", ""))
                if g_idx == 2:
                    hv /= 100.0
            except (ValueError, IndexError):
                continue
            if abs(hv - bad_val) > 1e-6:
                continue
            val_s, val_e = hm.start(g_idx), hm.end(g_idx)
            pre_val = prose[max(hm.start(), val_s - 16) : val_s]
            clause_pre = re.split(r"[。；;:：）)\n，,、|｜]", prose[max(0, hm.start() - 12) : hm.start()])[-1]
            before_num_in_match = hm.group(0)[: max(0, val_s - hm.start())]
            after_clause = re.split(r"[。；;:：\n、，,|｜]", prose[val_e : val_e + 22])[0]
            is_thresh = (
                not _CURRENT_LEVEL_VERB_RE.search(pre_val)
                and (
                    bool(_EXTRA_PRE_THRESHOLD_RE.search(clause_pre + before_num_in_match))
                    or bool(_POST_NUM_THRESHOLD_RE.search(after_clause))
                )
            )
            if is_thresh:
                has_thresh_hit = True
            else:
                has_plain_hit = True
        if has_thresh_hit and not has_plain_hit:
            print(f"  ⬜ {name}: 阈值/支撑阻力语境[{bad_val}],非当期水平断言,撤销Step1误报 [desktop-compat]", flush=True)
            continue
        kept.append(w)
    return kept


def _post_filter_gate_b_warnings(mod: Any, report_text: str, anchors: dict[str, Any], warnings: list[Any]) -> list[Any]:
    if not warnings:
        return []
    out = filter_prior_context_false_positives(mod, report_text, anchors, warnings)
    out = _filter_non_us_step1_yield_false_positives(mod, report_text, out)
    out = _filter_step1_threshold_context_false_positives(mod, report_text, out)
    return out


def _deterministic_turnover_scope_repair(mod: Any, report_text: str, anchors: dict[str, Any]) -> tuple[str, int]:
    """Deterministically insert authoritative scope labels (``沪深两市``/``沪市``/``深市``/``全A``) on bare turnover mentions."""
    sanity = getattr(mod, "SANITY_CHECKS", None)
    rule = sanity.get("A股口径") if isinstance(sanity, dict) else None
    patterns = (rule or {}).get("patterns") or A_SHARE_SCOPE_PATTERNS
    valid_labels = (rule or {}).get("valid_labels") or A_SHARE_SCOPE_VALID_LABELS

    def _anchor_num(key: str) -> float | None:
        inf = anchors.get(key) if isinstance(anchors, dict) else None
        val = inf.get("value") if isinstance(inf, dict) else None
        try:
            fval = float(val)
            return fval if math.isfinite(fval) and fval > 0 else None
        except (TypeError, ValueError):
            return None

    tot_v = _anchor_num("china.turnover.total_amount_billion")
    sh_v = _anchor_num("china.turnover.sh_amount_billion")
    sz_v = _anchor_num("china.turnover.sz_amount_billion")
    has_two_mkt = tot_v is not None and ((sz_v is not None and sz_v > 0) or (sh_v is not None and tot_v > sh_v * 1.05))

    cur = report_text
    applied = 0
    for pat in patterns:
        replacements: list[tuple[int, int, str]] = []
        for m in re.finditer(pat, cur, re.IGNORECASE):
            mention = m.group(1) if m.lastindex else m.group(0)
            span_start = m.start(1) if m.lastindex else m.start(0)
            span_end = m.end(1) if m.lastindex else m.end(0)
            if any(lbl in mention for lbl in valid_labels):
                continue
            kw_m = re.search(r"(?:日均|日)?(?:成交额|成交量|turnover)", mention, re.IGNORECASE)
            if not kw_m:
                continue
            scaled_nums: list[tuple[float, float]] = []
            for nm in re.finditer(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*[*_` ]*(万亿)?", mention):
                try:
                    raw_n = float(nm.group(1).replace(",", ""))
                except ValueError:
                    continue
                is_wanyi = bool(nm.group(2))
                scaled_nums.append((raw_n * 10000.0 if is_wanyi else raw_n, 0.06 if is_wanyi else 0.015))
            is_framework_thresh = bool(
                re.search(
                    r"极度活跃|底部(?:确认|三?条件)|连续\s*[0-9]+\s*(?:日|个交易日)|[<>＞＜≥≤]\s*[*_` ]*[12](?:\.[05])?\s*万亿",
                    mention,
                )
            )
            chosen_label = ""
            if is_framework_thresh:
                chosen_label = "全A"
            elif has_two_mkt and tot_v is not None and any(abs(n - tot_v) / tot_v <= tol for n, tol in scaled_nums):
                chosen_label = "沪深两市"
            elif sh_v is not None and any(abs(n - sh_v) / sh_v <= tol for n, tol in scaled_nums):
                chosen_label = "沪市"
            elif sz_v is not None and any(abs(n - sz_v) / sz_v <= tol for n, tol in scaled_nums):
                chosen_label = "深市"
            elif "成交额合计" in mention and has_two_mkt:
                chosen_label = "沪深两市"
            if not chosen_label:
                continue
            patched_mention = mention[: kw_m.start()] + chosen_label + mention[kw_m.start() :]
            replacements.append((span_start, span_end, patched_mention))
        for s_idx, e_idx, rep_txt in reversed(replacements):
            cur = cur[:s_idx] + rep_txt + cur[e_idx:]
            applied += 1
    return cur, applied


def _echo_live_repair(msg: str, *, allow_real_stdout: bool) -> None:
    print(msg, flush=True)
    if allow_real_stdout:
        import sys

        real_out = getattr(sys, "__stdout__", None)
        if real_out is not None and real_out is not sys.stdout:
            try:
                real_out.write(msg + "\n")
                real_out.flush()
            except Exception:
                pass


def attempt_gate_b_self_repair(
    mod: Any,
    orig_validate_fn: Callable[..., list],
    report_path: Any,
    anchors: dict[str, Any],
    warnings: list[Any],
    *,
    val_args: tuple[Any, ...] = (),
    val_kwargs: dict[str, Any] | None = None,
    llm_call: Callable[[str, str], str] | None = None,
) -> list[Any]:
    """Run deterministic + 1-pass surgical repair on ``*_CANDIDATE.md`` when repairable Gate B errors/warnings exist."""
    p_str = str(report_path or "")
    v_kw = val_kwargs or {}
    if (
        not p_str.endswith("_CANDIDATE.md")
        or bool(v_kw.get("skip_forbidden"))
        or os.environ.get("IA_GATE_B_AUTO_REPAIR", "1").strip() == "0"
        or p_str in _REPAIRED_CANDIDATES
    ):
        return warnings
    if any(any(mk in str(w) for mk in _STRUCTURAL_ERROR_MARKERS) for w in warnings):
        return warnings
    repairable = [str(w) for w in warnings if _is_repairable_warning(w)]
    if not repairable:
        return warnings
    _REPAIRED_CANDIDATES.add(p_str)
    try:
        orig_text = Path(p_str).read_text(encoding="utf-8")
    except Exception:
        return warnings

    live_echo = llm_call is None
    cur_text = orig_text
    cur_warnings = list(warnings)
    old_fails = sum(1 for w in cur_warnings if is_fail_level_warning(w))

    # Fast 0ms deterministic scope-label repair runs unconditionally (no warning-count cap)
    if llm_call is None and any("A股口径" in w for w in repairable):
        det_text, det_applied = _deterministic_turnover_scope_repair(mod, cur_text, anchors)
        if det_applied > 0:
            try:
                Path(p_str).write_text(det_text, encoding="utf-8")
                det_raw = orig_validate_fn(report_path, anchors, *val_args, **v_kw)
                if isinstance(det_raw, list):
                    det_filtered = _post_filter_gate_b_warnings(mod, det_text, anchors, det_raw)
                    det_fails = sum(1 for w in det_filtered if is_fail_level_warning(w))
                    if det_fails <= old_fails and len(det_filtered) < len(cur_warnings):
                        _echo_live_repair(
                            f"  🔧 [gate-b-repair] 确定性口径锚点补全生效: 自动标注 {det_applied} 处 A股成交额口径，"
                            f"总告警 {len(cur_warnings)}->{len(det_filtered)} [desktop-compat]",
                            allow_real_stdout=live_echo,
                        )
                        cur_text = det_text
                        cur_warnings = det_filtered
                        old_fails = det_fails
                    else:
                        Path(p_str).write_text(cur_text, encoding="utf-8")
                else:
                    Path(p_str).write_text(cur_text, encoding="utf-8")
            except Exception:
                try:
                    Path(p_str).write_text(cur_text, encoding="utf-8")
                except Exception:
                    pass

    repairable = [str(w) for w in cur_warnings if _is_repairable_warning(w)]
    if not repairable or len(repairable) > 12:
        return cur_warnings

    snippets, anchor_facts = _collect_repair_context(mod, cur_text, anchors, repairable)
    if not snippets:
        return cur_warnings

    sys_p = (
        "你是宏观周报 Gate B 校验定点修补器。只做最小字面修正，严禁编造锚点之外的任何数字，"
        "严禁输出投资建议或价格预测。仅输出 JSON 数组：[{\"find\": \"原句精确片段\", \"replace\": \"修正后片段\"}]。"
    )
    usr_p = (
        "以下周报候选稿在 Gate B 核验中发现局部问题，请仅对问题句生成精确子串替换 JSON：\n\n"
        "【Gate B 告警】\n" + "\n".join(f"- {w}" for w in repairable) + "\n\n"
        "【权威当日锚点】\n" + ("\n".join(anchor_facts) if anchor_facts else "- 以告警提示的锚点现值为准") + "\n\n"
        "【定位到的原文行（find 必须是其中连续精确子串）】\n" + "\n".join(f"- {s}" for s in snippets) + "\n\n"
        "修补规则：\n"
        "1. 若陈述当期水平值或周涨跌幅有误/把前值当现值：直接改为权威锚点现值（如需保留前值须写成「现值（前值X）」）。\n"
        "2. 若在「后续观察」中引用监控触发阈值却被误判为当期值：须明确改写为「若突破/跌破 X 监控阈值（当前现值 Y）」，其中 Y 必须等于权威锚点现值。\n"
        "3. 若 A股口径告警：在成交额/成交量前明确补上「沪深两市」或「全A」。\n"
        "4. 只输出纯 JSON 数组，不要解释。"
    )
    if live_echo:
        _echo_live_repair(
            f"  🔧 [gate-b-repair] 检测到 {len(repairable)} 项局部可修补告警，正在执行 1 轮定点锚点修补...",
            allow_real_stdout=True,
        )
    try:
        reply = (llm_call or _default_repair_llm_call)(sys_p, usr_p)
    except Exception as exc:
        print(f"  ℹ️ [gate-b-repair] 定点修补调用跳过 ({type(exc).__name__})", flush=True)
        return cur_warnings

    patches = parse_surgical_patches(reply)
    patched_text, applied = apply_surgical_patches(cur_text, patches)
    if applied == 0:
        return cur_warnings

    try:
        Path(p_str).write_text(patched_text, encoding="utf-8")
        new_raw = orig_validate_fn(report_path, anchors, *val_args, **v_kw)
        if not isinstance(new_raw, list):
            Path(p_str).write_text(cur_text, encoding="utf-8")
            return cur_warnings
        new_filtered = _post_filter_gate_b_warnings(mod, patched_text, anchors, new_raw)
        new_fails = sum(1 for w in new_filtered if is_fail_level_warning(w))
        improved = (new_fails < old_fails) or (new_fails <= old_fails and len(new_filtered) < len(cur_warnings))
        if improved:
            _echo_live_repair(
                f"  🔧 [gate-b-repair] 局部定点自愈生效: 精确修补 {applied} 处，"
                f"FAIL级错误 {old_fails}->{new_fails}，总告警 {len(cur_warnings)}->{len(new_filtered)} [desktop-compat]",
                allow_real_stdout=live_echo,
            )
            return new_filtered
        Path(p_str).write_text(cur_text, encoding="utf-8")
    except Exception:
        try:
            Path(p_str).write_text(cur_text, encoding="utf-8")
        except Exception:
            pass
    return cur_warnings


def _patch_validator_rules_and_extractors(mod: Any) -> None:
    """Patch ``SANITY_CHECKS['A股口径']``, ``REPORT_CHECKS``, ``CHANGE_CHECKS``, and ``_indicator_report_values``."""
    sanity = getattr(mod, "SANITY_CHECKS", None)
    if isinstance(sanity, dict) and isinstance(sanity.get("A股口径"), dict):
        rule_copy = dict(sanity["A股口径"])
        rule_copy["patterns"] = list(A_SHARE_SCOPE_PATTERNS)
        existing_lbls = list(rule_copy.get("valid_labels") or [])
        rule_copy["valid_labels"] = list(dict.fromkeys(existing_lbls + A_SHARE_SCOPE_VALID_LABELS))
        sanity["A股口径"] = rule_copy

    checks = getattr(mod, "REPORT_CHECKS", None)
    if isinstance(checks, list):
        patched_checks = []
        for row in checks:
            if not (isinstance(row, tuple) and len(row) >= 6):
                patched_checks.append(row)
                continue
            cname = row[0]
            if cname in ("10Y收益率", "30Y收益率"):
                tenor = "10" if cname == "10Y收益率" else "30"
                new_pat = (
                    rf"(?:UST\s*{tenor}Y|{_BARE_YIELD_NEG_LB}{tenor}Y\s*(?:收益率|利率|国债))"
                    rf"{_STEP1_YIELD_BRIDGE}(?<![+＋\-−])([0-9]\.[0-9]{{2,3}})\s*%"
                )
                patched_checks.append((cname, new_pat, *row[2:]))
            elif cname == "黄金价格":
                new_pat = (
                    r"(?:(?<!SPDR)(?<!SPDR )(?<!GLD\()(?<!GLD（)(?<!GLD )黄金(?!\s*(?:ETF|股|矿|板块|概念))"
                    r"|GOLD(?![A-Za-z0-9_])|XAU(?![A-Za-z0-9_]))"
                    r"[^0-9%\n]{0,16}?(?:[+-]?[0-9]+(?:\.[0-9]+)?\s*%(?:[^0-9%\n]{0,8}?(?:至|收于|收盘|报|为|达)[ \t]?)?)?"
                    r"([0-9][0-9,]{2,8}(?:\.[0-9]+)?)(?![0-9]|,[0-9]|[-/]|[年月日天])(?!\s*%)"
                )
                patched_checks.append((cname, new_pat, *row[2:]))
            elif cname == "HY_OAS":
                new_pat = (
                    r"(?:HY\s*OAS|高收益(?:债)?利差)"
                    rf"(?:(?!(?:CCC|{_CREDIT_SUBTIER_STOP}))[^0-9\n。；;、|｜]){{0,24}}?(?:[|｜][ \t*_`]{{0,6}})?"
                    r"(?<![+＋\-−])([0-9]\.[0-9]{2,3})\s*%"
                )
                patched_checks.append((cname, new_pat, *row[2:]))
            else:
                patched_checks.append(row)
        mod.REPORT_CHECKS = patched_checks

    chg_checks = getattr(mod, "CHANGE_CHECKS", None)
    if isinstance(chg_checks, list):
        patched_chg = []
        for row in chg_checks:
            if isinstance(row, tuple) and len(row) >= 5 and row[0] in _PATCHED_CHANGE_PATTERNS:
                patched_chg.append((row[0], _PATCHED_CHANGE_PATTERNS[row[0]], *row[2:]))
            else:
                patched_chg.append(row)
        mod.CHANGE_CHECKS = patched_chg

    orig_ind_fn = getattr(mod, "_indicator_report_values", None)
    if callable(orig_ind_fn) and not getattr(orig_ind_fn, "_ia_cross_econ_patched", False):
        @functools.wraps(orig_ind_fn)
        def _wrapped_ind_vals(report_text: str, spec: dict[str, Any]) -> list[tuple[float, bool, bool]]:
            return _extract_indicator_values_compat(mod, report_text, spec)

        setattr(_wrapped_ind_vals, "_ia_cross_econ_patched", True)
        mod._indicator_report_values = _wrapped_ind_vals


def apply_data_validator_compat(mod: Any) -> None:
    """Wrap ``data_validator.validate_report`` with snapshot change backfill, cross-economy yield guard, structure guard & surgical self-repair."""
    orig = getattr(mod, "validate_report", None)
    if not callable(orig) or getattr(orig, "_ia_prev_ctx_patched", False):
        return
    _patch_validator_rules_and_extractors(mod)

    @functools.wraps(orig)
    def _patched_validate_report(report_path: Any, anchors: Any, *args: Any, **kwargs: Any) -> Any:
        check_structure_override = bool(kwargs.pop("check_structure", False))
        eff_anchors, added_chg = enrich_global_change_anchors(anchors if isinstance(anchors, dict) else None, report_path)
        if added_chg > 0:
            print(
                f"  🔗 [desktop-compat] 已从同日权威快照内存回填 {added_chg} 项全球资产涨跌幅锚点(WTI/GOLD/BTC等周变化可核验)",
                flush=True,
            )
        use_anchors = eff_anchors if isinstance(anchors, dict) else anchors
        result = orig(report_path, use_anchors, *args, **kwargs)
        try:
            if not isinstance(result, list):
                return result
            with open(report_path, "r", encoding="utf-8") as fh:
                text = fh.read()
            filtered = _post_filter_gate_b_warnings(mod, text, use_anchors or {}, result) if result else []
            bname = os.path.basename(str(report_path or ""))
            is_real_candidate = (
                not bool(kwargs.get("skip_forbidden"))
                and bname.startswith("weekly_report_")
                and bname.endswith("_CANDIDATE.md")
                and "<!-- 生成:" in text[:240]
            )
            if check_structure_override or is_real_candidate:
                struct_errs = check_report_structural_completeness(text)
                if struct_errs:
                    print("\n🧱 章节完整性与截断门禁(desktop-compat):", flush=True)
                    for se in struct_errs:
                        print(f"  {se}", flush=True)
                    filtered = struct_errs + list(filtered)
            if filtered and isinstance(use_anchors, dict):
                filtered = attempt_gate_b_self_repair(
                    mod,
                    orig,
                    report_path,
                    use_anchors,
                    filtered,
                    val_args=args,
                    val_kwargs=kwargs,
                )
            return filtered
        except Exception:
            return result

    setattr(_patched_validate_report, "_ia_prev_ctx_patched", True)
    mod.validate_report = _patched_validate_report


