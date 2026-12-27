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

_STEP1_ERR_RE = re.compile(r"^(?:❌|🚨 疑似指标混淆) (?P<name>[^:\[\]]+?): 报告=(?P<val>-?[0-9]+(?:\.[0-9]+)?)")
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


def _collect_repair_context(report_text: str, anchors: dict[str, Any], warnings: list[str]) -> tuple[list[str], list[str]]:
    lines = [ln.strip() for ln in (report_text or "").splitlines() if ln.strip() and not ln.lstrip().startswith("<!--")]
    snippets: list[str] = []
    anchor_facts: list[str] = []
    seen_ak: set[str] = set()

    for w in warnings:
        if not _is_repairable_warning(w):
            continue
        tokens: list[str] = []
        for qm in _QUOTED_SNIPPET_RE.finditer(w):
            tokens.append(qm.group(1))
        for nm in re.finditer(r"-?[0-9]+(?:\.[0-9]+)?", w):
            if len(nm.group(0)) >= 2:
                tokens.append(nm.group(0))
        name_m = re.match(r"^(?:❌|🚨[^:]*?|⚠️)\s*([^:\[\]]+)", w.strip())
        if name_m:
            tokens.append(name_m.group(1).strip().split()[-1])
        for ln in lines:
            if any(tok and tok in ln for tok in tokens[:4]) and ln not in snippets:
                snippets.append(ln[:260])
                if len(snippets) >= 10:
                    break
        for km in _ANCHOR_KEY_IN_WARN_RE.finditer(w):
            ak = km.group(1)
            if ak in anchors and ak not in seen_ak:
                seen_ak.add(ak)
                inf = anchors[ak]
                anchor_facts.append(f"- {ak} = {inf.get('value')} (观测日: {inf.get('obs_date', '?')})")
                for p_cand in (ak.replace(".value", ".prev_value"), ak.replace(".value", ".prev")):
                    if p_cand != ak and p_cand in anchors and p_cand not in seen_ak:
                        seen_ak.add(p_cand)
                        anchor_facts.append(f"- {p_cand} (前值) = {anchors[p_cand].get('value')}")
    # Always attach turnover anchors if A股口径 warning appeared
    if any("A股口径" in str(w) for w in warnings):
        for tk in ("china.turnover.total_amount_billion", "china.turnover.sh_amount_billion", "china.turnover.sz_amount_billion"):
            if tk in anchors and tk not in seen_ak:
                seen_ak.add(tk)
                anchor_facts.append(f"- {tk} = {anchors[tk].get('value')} 亿元 (沪深两市/沪市/深市)")
    return snippets[:10], anchor_facts[:16]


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
    """Run 1-pass surgical repair on ``*_CANDIDATE.md`` when repairable Gate B errors/warnings exist."""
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
    if not repairable or len(repairable) > 6:
        return warnings
    _REPAIRED_CANDIDATES.add(p_str)
    try:
        orig_text = Path(p_str).read_text(encoding="utf-8")
    except Exception:
        return warnings

    snippets, anchor_facts = _collect_repair_context(orig_text, anchors, repairable)
    if not snippets:
        return warnings

    sys_p = (
        "你是宏观周报 Gate B 校验定点修补器。只做最小字面修正，严禁编造锚点之外的任何数字，"
        "严禁输出投资建议。仅输出 JSON 数组：[{\"find\": \"原句精确片段\", \"replace\": \"修正后片段\"}]。"
    )
    usr_p = (
        "以下周报候选稿在 Gate B 核验中发现局部问题，请仅对问题句生成精确子串替换 JSON：\n\n"
        "【Gate B 告警】\n" + "\n".join(f"- {w}" for w in repairable) + "\n\n"
        "【权威当日锚点】\n" + ("\n".join(anchor_facts) if anchor_facts else "- 以告警提示的锚点现值为准") + "\n\n"
        "【定位到的原文行（find 必须是其中连续精确子串）】\n" + "\n".join(f"- {s}" for s in snippets) + "\n\n"
        "修补规则：\n"
        "1. 若把前值当现值或数值偏差：改为锚点现值，如需保留前值须写成「现值（前值X）」。\n"
        "2. 若 A股口径告警：在成交额前明确补上「沪深两市成交额合计…」或「沪市成交额…、深市成交额…」。\n"
        "3. 只输出纯 JSON 数组，不要解释。"
    )
    try:
        reply = (llm_call or _default_repair_llm_call)(sys_p, usr_p)
    except Exception as exc:
        print(f"  ℹ️ [gate-b-repair] 定点修补调用跳过 ({type(exc).__name__})", flush=True)
        return warnings

    patches = parse_surgical_patches(reply)
    patched_text, applied = apply_surgical_patches(orig_text, patches)
    if applied == 0:
        return warnings

    old_fails = sum(1 for w in warnings if is_fail_level_warning(w))
    try:
        Path(p_str).write_text(patched_text, encoding="utf-8")
        new_raw = orig_validate_fn(report_path, anchors, *val_args, **v_kw)
        if not isinstance(new_raw, list):
            Path(p_str).write_text(orig_text, encoding="utf-8")
            return warnings
        new_filtered = filter_prior_context_false_positives(mod, patched_text, anchors, new_raw)
        new_fails = sum(1 for w in new_filtered if is_fail_level_warning(w))
        improved = (new_fails < old_fails) or (new_fails == 0 and len(new_filtered) < len(warnings))
        if improved:
            print(
                f"  🔧 [gate-b-repair] 局部定点自愈生效: 精确修补 {applied} 处，"
                f"FAIL级错误 {old_fails}->{new_fails}，总告警 {len(warnings)}->{len(new_filtered)} [desktop-compat]",
                flush=True,
            )
            return new_filtered
        Path(p_str).write_text(orig_text, encoding="utf-8")
    except Exception:
        try:
            Path(p_str).write_text(orig_text, encoding="utf-8")
        except Exception:
            pass
    return warnings


def apply_data_validator_compat(mod: Any) -> None:
    """Wrap ``data_validator.validate_report`` with snapshot change backfill, structure guard, prior filter & surgical self-repair."""
    orig = getattr(mod, "validate_report", None)
    if not callable(orig) or getattr(orig, "_ia_prev_ctx_patched", False):
        return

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
            filtered = filter_prior_context_false_positives(mod, text, use_anchors or {}, result) if result else []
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
