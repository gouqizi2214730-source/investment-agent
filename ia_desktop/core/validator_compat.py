"""Gate B compatibility: reconcile upstream Step 1 (REPORT_CHECKS) with Step 1.5 prev-value semantics.

Upstream ``data_validator.validate_report`` Step 1 compares every level mention against the current
anchor only, so a correctly labelled prior value (e.g. ``失业率4.0%（前值4.1%）`` or
``失业率从4.1%降至4.0%``) is flagged ``❌`` even though Step 1.5 (``check_indicators``) already
confirms it as a valid prior-context citation. This post-filter drops such Step 1 errors only when:

* the reported value matches the anchor *prior* value within the indicator tolerance, and
* upstream's own ``_indicator_report_values`` marks that same value as being in prior/change context.

Real deviations and "prior value used as current value" are never exempted (Step 1.5 still flags those).
"""
from __future__ import annotations

import re
from typing import Any

_STEP1_ERR_RE = re.compile(r"^(?:❌|🚨 疑似指标混淆) (?P<name>[^:\[\]]+?): 报告=(?P<val>-?[0-9]+(?:\.[0-9]+)?)")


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


def apply_data_validator_compat(mod: Any) -> None:
    """Wrap ``data_validator.validate_report`` with the prior-context post-filter (idempotent)."""
    orig = getattr(mod, "validate_report", None)
    if not callable(orig) or getattr(orig, "_ia_prev_ctx_patched", False):
        return

    def _patched_validate_report(report_path: Any, anchors: Any, *args: Any, **kwargs: Any) -> Any:
        result = orig(report_path, anchors, *args, **kwargs)
        try:
            if not isinstance(result, list) or not result:
                return result
            with open(report_path, "r", encoding="utf-8") as fh:
                text = fh.read()
            return filter_prior_context_false_positives(mod, text, anchors or {}, result)
        except Exception:
            return result

    setattr(_patched_validate_report, "_ia_prev_ctx_patched", True)
    mod.validate_report = _patched_validate_report
