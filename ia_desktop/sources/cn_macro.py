"""China monthly macro (CPI/PPI YoY) fallback via EastMoney ``datacenter-web`` when Tushare is unavailable.

Upstream ``china_market_collector.fetch_macro`` reads ``cn_cpi.nt_yoy`` / ``cn_ppi.ppi_yoy`` from Tushare Pro
only. When the user cleared ``TUSHARE_TOKEN`` (or the token is invalid) these keys were honestly absent.
This module serves the same NBS-published YoY figures from EastMoney ``RPT_ECONOMY_CPI``
(``NATIONAL_SAME`` = 全国同比) and ``RPT_ECONOMY_PPI`` (``BASE_SAME`` = 同比) in the upstream frame layout
(``month='YYYYMM'``) and relabels the saved ``macro.<key>.source`` from ``tushare_pro`` to
``em_datacenter`` so provenance stays truthful. Values are never synthesized; on any failure the
caller's original Tushare error is preserved (key stays absent).
"""
from __future__ import annotations

import sys
from typing import Any, Callable

from ia_desktop.sources import cn_datacenter as cndc

# api_name -> (EM report, EM column, upstream column, upstream macro key)
CN_MONTHLY_SPECS: dict[str, tuple[str, str, str, str]] = {
    "cn_cpi": ("RPT_ECONOMY_CPI", "NATIONAL_SAME", "nt_yoy", "cpi_yoy"),
    "cn_ppi": ("RPT_ECONOMY_PPI", "BASE_SAME", "ppi_yoy", "ppi_yoy"),
}
EM_SOURCE_LABEL = "em_datacenter"
_RELABEL_KEYS: dict[str, str] = {}


def parse_cn_monthly_rows(payload: Any, src_col: str, out_col: str) -> list[dict[str, Any]]:
    """Parse EM monthly macro rows into ``[{"month": "YYYYMM", out_col: float}]`` sorted ascending."""
    out: dict[str, float] = {}
    for item in cndc._extract_rows(payload):
        ymd = cndc._norm_ymd(item.get("REPORT_DATE"))
        val = cndc._finite_float(item.get(src_col))
        if len(ymd) != 8 or val is None or not 1 <= int(ymd[4:6]) <= 12:
            continue
        out.setdefault(ymd[:6], val)
    return [{"month": m, out_col: out[m]} for m in sorted(out)]


def _no_cache_frame(rows: list[dict[str, Any]]) -> Any:
    """Frame whose ``astype`` raises so upstream's Tushare monthly cache is not written with EM rows."""
    import pandas as pd

    class _EmMonthlyFrame(pd.DataFrame):
        def astype(self, *args: Any, **kwargs: Any) -> Any:  # noqa: D401 - cache guard
            raise RuntimeError("em_datacenter fallback frame is not cached as tushare_pro")

    return _EmMonthlyFrame(rows)


def fetch_cn_monthly_df(
    api_name: str,
    *,
    page_size: int = 24,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Return upstream-layout frame for ``cn_cpi`` / ``cn_ppi`` or ``None`` when unavailable."""
    spec = CN_MONTHLY_SPECS.get(api_name)
    if spec is None:
        return None
    report, src_col, out_col, _key = spec
    url = cndc.build_datacenter_url(
        report,
        columns=f"REPORT_DATE,TIME,{src_col}",
        sort_column="REPORT_DATE",
        page_size=page_size,
        base_url=cndc._base_url(cfg),
    )
    rows = parse_cn_monthly_rows((fetcher or cndc._default_fetch_json)(url), src_col, out_col)
    return _no_cache_frame(rows) if rows else None


def relabel_macro_sources(all_data: Any) -> list[str]:
    """Rewrite ``macro.<key>.source`` for keys served by the EM fallback (only if still ``tushare_pro``)."""
    changed: list[str] = []
    macro = all_data.get("macro") if isinstance(all_data, dict) else None
    if not isinstance(macro, dict):
        return changed
    for key, report in _RELABEL_KEYS.items():
        item = macro.get(key)
        if isinstance(item, dict) and item.get("source") == "tushare_pro":
            item["source"] = EM_SOURCE_LABEL
            item["source_note"] = f"东财 datacenter-web {report}（国家统计局发布口径；Tushare 不可用时的桌面端回退）"
            changed.append(key)
    return changed


def _install_save_relabel() -> None:
    main_mod = sys.modules.get("__main__")
    orig = getattr(main_mod, "save_data", None)
    if not callable(orig) or getattr(orig, "_ia_cn_macro_relabel", False):
        return

    def _save_data(all_data: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            for key in relabel_macro_sources(all_data):
                print(f"  [cn-macro-compat] {key}: 来源标注已更正为 {EM_SOURCE_LABEL}", flush=True)
        except Exception:
            pass
        return orig(all_data, *args, **kwargs)

    setattr(_save_data, "_ia_cn_macro_relabel", True)
    try:
        setattr(main_mod, "save_data", _save_data)
    except Exception:
        pass


def tushare_monthly_fallback(api_name: str) -> Any:
    """Serve ``cn_cpi`` / ``cn_ppi`` from EM when Tushare is unavailable; ``None`` if not applicable/failed."""
    spec = CN_MONTHLY_SPECS.get(api_name)
    if spec is None:
        return None
    try:
        df = fetch_cn_monthly_df(api_name)
    except Exception as exc:
        cndc._safe_print(f"  [cn-macro-compat] {api_name}: 东财 {spec[0]} 回退失败 {type(exc).__name__}（该项如实缺席）")
        return None
    if df is None:
        return None
    _RELABEL_KEYS[spec[3]] = spec[0]
    _install_save_relabel()
    last = df.iloc[-1]
    cndc._safe_print(
        f"  [cn-macro-compat] Tushare 不可用，{api_name} 改用东财 datacenter-web {spec[0]}.{spec[1]}"
        f"（最新 {last['month']}={last[spec[2]]}，国家统计局口径，来源将标注 {EM_SOURCE_LABEL}）"
    )
    return df
