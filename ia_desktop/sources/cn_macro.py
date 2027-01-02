"""China macro & multi-index valuation fallbacks when Tushare is unavailable, plus PBOC OMO & extended A-share hook.

* ``cn_cpi`` / ``cn_ppi``: served from EastMoney ``datacenter-web`` ``RPT_ECONOMY_CPI`` / ``RPT_ECONOMY_PPI``
  (NBS YoY figures) with saved ``macro.<key>.source`` relabelled to ``em_datacenter``.
* ``index_dailybasic`` for ``000300.SH`` / ``000905.SH`` / ``000852.SH``: served from Danjuan public index
  valuation endpoint (``pe_ttm``, ``pb``, ``pe_percentile``, ``pb_percentile``) with ``via='danjuan_index_eva'``
  and unsupported fields (``turnover_rate``, ``total_mv``) stripped rather than zero-filled. ``000001.SH`` is
  intentionally left to upstream's Legu ``stock_market_pe_lg('上证')`` fallback to preserve ``SH_PE`` identity.
* ``_omo_rows_default``: wired to official PBOC Open Market Operation announcements (``pbc.gov.cn``). 7-day
  reverse repo operations within the 10-day freshness window populate ``CN_OMO_7D`` (``source='pboc_omo'``);
  overnight reverse repo operations are logged truthfully without impersonating ``CN_OMO_7D`` and persisted in
  ``data/daily/cn_extended_YYYYMMDD.json``.
"""
from __future__ import annotations

import html as _html
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ia_desktop.sources import cn_datacenter as cndc
from ia_desktop.sources import cn_extended as cnext

# api_name -> (EM report, EM column, upstream column, upstream macro key)
CN_MONTHLY_SPECS: dict[str, tuple[str, str, str, str]] = {
    "cn_cpi": ("RPT_ECONOMY_CPI", "NATIONAL_SAME", "nt_yoy", "cpi_yoy"),
    "cn_ppi": ("RPT_ECONOMY_PPI", "BASE_SAME", "ppi_yoy", "ppi_yoy"),
}
# ts_code -> Danjuan index_code (000001.SH deliberately excluded so SH_PE uses Legu主板口径)
DJ_VALUATION_INDEX_MAP: dict[str, str] = {
    "000300.SH": "SH000300",
    "000905.SH": "SH000905",
    "000852.SH": "SH000852",
}
DEFAULT_DJ_VALUATION_URL = "https://danjuanfunds.com/djapi/index_eva/dj"
DEFAULT_PBOC_STAT_INDEX = "http://www.pbc.gov.cn/diaochatongjisi/116219/index.html"
EM_SOURCE_LABEL = "em_datacenter"
DJ_SOURCE_LABEL = "danjuan_index_eva"
PBOC_SF_SOURCE_LABEL = "pboc_official"

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_RELABEL_KEYS: dict[str, str] = {}
_RELABEL_VALUATION: dict[str, dict[str, Any]] = {}
_DJ_CACHE: dict[str, dict[str, Any]] | None = None
_OMO_OPS_CACHE: list[dict[str, Any]] | None = None
_PBOC_SF_ACTIVE: bool = False


def reset_cn_macro_state() -> None:
    """Clear per-process caches and relabel registries (for unit tests)."""
    global _DJ_CACHE, _OMO_OPS_CACHE, _PBOC_SF_ACTIVE
    _RELABEL_KEYS.clear()
    _RELABEL_VALUATION.clear()
    _DJ_CACHE = None
    _OMO_OPS_CACHE = None
    _PBOC_SF_ACTIVE = False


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


def parse_dj_valuation_items(payload: Any, max_ymd: str = "") -> dict[str, dict[str, Any]]:
    """Parse Danjuan ``/djapi/index_eva/dj`` payload keyed by ``index_code`` (e.g. ``SH000300``)."""
    import json as _json

    if isinstance(payload, str):
        payload = _json.loads(payload)
    items = (((payload or {}).get("data") or {}).get("items")) if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {}
    now_sh = datetime.now(_SHANGHAI_TZ)
    cap_ymd = max_ymd or now_sh.strftime("%Y%m%d")
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("index_code") or "").strip().upper()
        pe = cndc._finite_float(it.get("pe"))
        pb = cndc._finite_float(it.get("pb"))
        if not code or pe is None or pb is None or pe <= 0 or pb <= 0:
            continue
        ymd = ""
        ts_ms = cndc._finite_float(it.get("ts"))
        if ts_ms is not None and ts_ms > 946684800000:
            ymd = datetime.fromtimestamp(ts_ms / 1000.0, tz=_SHANGHAI_TZ).strftime("%Y%m%d")
        if not ymd:
            mmdd = str(it.get("date") or "").strip()
            if len(mmdd) == 5 and mmdd[2] == "-" and mmdd[:2].isdigit() and mmdd[3:].isdigit():
                cand = f"{now_sh.year}{mmdd[:2]}{mmdd[3:]}"
                ymd = cand if cand <= cap_ymd else f"{now_sh.year - 1}{mmdd[:2]}{mmdd[3:]}"
        if not ymd or (cap_ymd and ymd > cap_ymd):
            continue
        pe_pct = cndc._finite_float(it.get("pe_percentile"))
        pb_pct = cndc._finite_float(it.get("pb_percentile"))
        out[code] = {
            "trade_date": ymd,
            "pe_ttm": round(pe, 2),
            "pb": round(pb, 2),
            "pe_percentile": round(pe_pct * 100.0, 1) if pe_pct is not None else None,
            "pb_percentile": round(pb_pct * 100.0, 1) if pb_pct is not None else None,
        }
    return out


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


def fetch_index_valuation_df(
    ts_code: str,
    *,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Return 1-row valuation frame for ``000300.SH`` / ``000905.SH`` / ``000852.SH`` or ``None``."""
    global _DJ_CACHE
    dj_code = DJ_VALUATION_INDEX_MAP.get(str(ts_code or "").strip().upper())
    if not dj_code:
        return None
    import pandas as pd

    if fetcher is not None:
        table = parse_dj_valuation_items(fetcher(DEFAULT_DJ_VALUATION_URL))
    else:
        if _DJ_CACHE is None:
            _DJ_CACHE = parse_dj_valuation_items(cndc._default_fetch_json(DEFAULT_DJ_VALUATION_URL, timeout=10.0))
        table = _DJ_CACHE
    row = table.get(dj_code)
    if not row:
        return None
    _RELABEL_VALUATION[ts_code] = dict(row)
    return pd.DataFrame([{
        "trade_date": row["trade_date"],
        "pe_ttm": row["pe_ttm"],
        "pb": row["pb"],
        "turnover_rate": 0.0,
        "total_mv": 0.0,
    }])


def relabel_macro_sources(all_data: Any) -> list[str]:
    """Rewrite ``macro.<key>.source`` for keys served by EM or official PBOC fallbacks."""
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
    if _PBOC_SF_ACTIVE:
        sf_item = macro.get("sf_flow")
        if isinstance(sf_item, dict) and sf_item.get("source") == "mofcom_direct":
            sf_item["source"] = PBOC_SF_SOURCE_LABEL
            sf_item["source_note"] = "中国人民银行调查统计司《社会融资规模增量统计表》(亿元)"
            changed.append("sf_flow")
    return changed


def _resolve_pboc_url(href: str) -> str:
    h = (href or "").strip()
    if h.startswith(("http://", "https://")):
        return h
    return f"{cnext.DEFAULT_PBOC_ORIGIN}/{h.lstrip('/')}"


def parse_pboc_annual_stat_links(index_html: str) -> list[tuple[str, str]]:
    """Return ``[(year, url_or_path)]`` sorted newest-first from PBOC ``diaochatongjisi`` index HTML."""
    found: dict[str, str] = {}
    for m in re.finditer(
        r'href="([^"]*/diaochatongjisi/116219/116319/[^"]+)"[^>]*>\s*(20\d{2})\s*年统计数据\s*<',
        index_html or "",
    ):
        yr, path = m.group(2), m.group(1).strip()
        found.setdefault(yr, path)
    return [(yr, found[yr]) for yr in sorted(found, reverse=True)]


def parse_pboc_shrzgm_subpage_link(annual_html: str) -> str:
    """Extract the ``shrzgm/index.html`` link from a PBOC annual statistics page."""
    m = re.search(r'href="([^"]+/shrzgm/index\.html)"', annual_html or "", re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m2 = re.search(r'href="([^"]+)"[^>]*>[^<]*社会融资规模', annual_html or "")
    return m2.group(1).strip() if m2 else ""


def parse_pboc_shrzgm_flow_htm_link(sub_html: str) -> str:
    """Extract the ``.htm`` table link for Social Financing **Flow (增量)** — never Stock (存量)."""
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", sub_html or "", flags=re.S | re.I):
        if ("增量" in tr or "(Flow)" in tr) and "存量" not in tr and "(Stock)" not in tr:
            hm = re.search(r'href="([^"]+\.htm)"', tr, flags=re.I)
            if hm:
                return hm.group(1).strip()
    return ""


def parse_pboc_shrzgm_htm_table(table_html: str) -> list[dict[str, Any]]:
    """Parse PBOC ``社会融资规模增量统计表`` HTML into ``[{"date": "YYYYMM", "tiosfs": float}]`` (亿元)."""
    txt = _html.unescape(table_html or "")
    if ("社会融资规模增量" not in txt and "Aggregate Financing to the Real Economy (Flow)" not in txt) or "社会融资规模存量统计表" in txt:
        return []
    if "亿元" not in txt and "100 million Yuan" not in txt:
        return []
    by_ym: dict[str, dict[str, Any]] = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", txt, flags=re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", td)).strip()
            for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)
        ]
        cells = [c for c in cells if c]
        if len(cells) < 2:
            continue
        dm = re.fullmatch(r"(20\d{2})\s*[.\-/年]\s*(\d{1,2})\s*月?", cells[0])
        if not dm:
            continue
        yr, mo = dm.group(1), int(dm.group(2))
        if not 1 <= mo <= 12:
            continue
        flow_v = cndc._finite_float(cells[1].replace(",", ""))
        if flow_v is None:
            continue
        ym = f"{yr}{mo:02d}"
        rec: dict[str, Any] = {"date": ym, "tiosfs": round(flow_v, 2)}
        if len(cells) >= 3:
            loan_v = cndc._finite_float(cells[2].replace(",", ""))
            if loan_v is not None:
                rec["rmblaon"] = round(loan_v, 2)
        by_ym[ym] = rec
    return [by_ym[k] for k in sorted(by_ym)]


def fetch_pboc_shrzgm_rows(*, text_fetcher: Callable[[str], str] | None = None) -> list[dict[str, Any]]:
    """Fetch official PBOC monthly Social Financing Flow rows (in 亿元) across latest annual tables."""
    fetch = text_fetcher or (lambda u: cnext._default_fetch_text(u, referer=DEFAULT_PBOC_STAT_INDEX, timeout=10.0))
    idx_html = fetch(DEFAULT_PBOC_STAT_INDEX)
    annual_links = parse_pboc_annual_stat_links(idx_html)
    merged: dict[str, dict[str, Any]] = {}
    for _yr, annual_href in annual_links[:2]:
        try:
            annual_url = _resolve_pboc_url(annual_href)
            sub_href = parse_pboc_shrzgm_subpage_link(fetch(annual_url))
            if not sub_href:
                continue
            sub_url = _resolve_pboc_url(sub_href)
            htm_href = parse_pboc_shrzgm_flow_htm_link(fetch(sub_url))
            if not htm_href:
                continue
            rows = parse_pboc_shrzgm_htm_table(fetch(_resolve_pboc_url(htm_href)))
            for r in rows:
                merged[r["date"]] = r
            if len(merged) >= 6:
                break
        except Exception:
            continue
    return [merged[k] for k in sorted(merged)]


def relabel_valuation_sources(all_data: Any) -> list[str]:
    """Rewrite ``valuation.<ts_code>`` served by Danjuan so provenance is honest and fake zeros are stripped."""
    changed: list[str] = []
    val_sec = all_data.get("valuation") if isinstance(all_data, dict) else None
    if not isinstance(val_sec, dict):
        return changed
    for ts_code, meta in _RELABEL_VALUATION.items():
        item = val_sec.get(ts_code)
        if not isinstance(item, dict):
            continue
        item.pop("turnover_rate", None)
        item.pop("total_mv", None)
        item["via"] = DJ_SOURCE_LABEL
        if meta.get("pe_percentile") is not None:
            item["pe_percentile"] = meta["pe_percentile"]
        if meta.get("pb_percentile") is not None:
            item["pb_percentile"] = meta["pb_percentile"]
        changed.append(ts_code)
    return changed


def select_fresh_7d_omo_lines(
    ops: list[dict[str, Any]],
    *,
    today_iso: str = "",
    max_lag_days: int = 10,
) -> list[str]:
    """Return canonical 7D OMO lines within ``max_lag_days`` of ``today_iso`` (prevents stale Gate A failure)."""
    ref_d = (
        datetime.strptime(today_iso, "%Y-%m-%d").date()
        if today_iso
        else datetime.now(_SHANGHAI_TZ).date()
    )
    lines: list[str] = []
    for op in ops:
        if op.get("tenor") != "7D" or not op.get("canonical_7d_line"):
            continue
        try:
            op_d = datetime.strptime(str(op["date"]), "%Y-%m-%d").date()
        except ValueError:
            continue
        if 0 <= (ref_d - op_d).days <= max_lag_days:
            lines.append(str(op["canonical_7d_line"]))
    return lines


def _pboc_omo_rows_loader() -> list[str] | None:
    """Replacement for upstream ``_omo_rows_default`` reading official PBOC OMO notices."""
    global _OMO_OPS_CACHE
    try:
        ops = cnext.fetch_pboc_omo_operations(max_articles=8)
        _OMO_OPS_CACHE = ops
    except Exception as exc:
        cndc._safe_print(f"  [pboc-omo] 央行公开市场公告拉取异常 ({type(exc).__name__})，CN_OMO_7D 如实缺席")
        return None
    lines_7d = select_fresh_7d_omo_lines(ops)
    if lines_7d:
        cndc._safe_print(f"  [pboc-omo] 已从人民银行公开市场业务交易公告解析 {len(lines_7d)} 条近10日7天期逆回购记录")
        return lines_7d
    on_ops = [o for o in ops if o.get("tenor") == "ON"]
    if on_ops:
        last_on = on_ops[-1]
        amt_s = f", 投放{last_on['amount_yi']}亿元" if last_on.get("amount_yi") is not None else ""
        cndc._safe_print(
            f"  ℹ️ [pboc-omo] 已核查近8篇人行公告: 央行日常操作已切换为隔夜逆回购 {last_on['rate']}%"
            f" ({last_on['date']}{amt_s})，近10日无7天期操作；CN_OMO_7D 严守期限口径如实留空（隔夜利率已同步至A股扩展面板）"
        )
    else:
        cndc._safe_print("  ℹ️ [pboc-omo] 近期人民银行公开市场公告无7天期逆回购记录，CN_OMO_7D 如实缺席")
    return None


def _install_save_relabel() -> None:
    main_mod = sys.modules.get("__main__")
    if main_mod is None:
        return
    # Install PBOC OMO loader on china_market_collector.__main__ if present
    orig_omo = getattr(main_mod, "_omo_rows_default", None)
    if callable(orig_omo) and not getattr(orig_omo, "_ia_pboc_omo_wired", False):
        setattr(_pboc_omo_rows_loader, "_ia_pboc_omo_wired", True)
        try:
            setattr(main_mod, "_omo_rows_default", _pboc_omo_rows_loader)
        except Exception:
            pass

    # Install PBOC official Social Financing Flow loader ahead of MOFCOM's frozen 2026-04 mirror
    orig_shrzgm = getattr(main_mod, "_shrzgm_rows", None)
    if callable(orig_shrzgm) and not getattr(orig_shrzgm, "_ia_pboc_sf_wired", False):
        def _pboc_first_shrzgm_rows() -> Any:
            global _PBOC_SF_ACTIVE
            try:
                pboc_rows = fetch_pboc_shrzgm_rows()
                if pboc_rows:
                    _PBOC_SF_ACTIVE = True
                    last_r = pboc_rows[-1]
                    ym = f"{last_r['date'][:4]}-{last_r['date'][4:6]}"
                    cndc._safe_print(
                        f"  [cn-macro-compat] sf_flow 已直连人民银行调查统计司《社会融资规模增量统计表》"
                        f"（最新 {ym}={last_r['tiosfs']} 亿元，替代停更的商务部镜像）"
                    )
                    return pboc_rows
            except Exception:
                pass
            return orig_shrzgm()

        setattr(_pboc_first_shrzgm_rows, "_ia_pboc_sf_wired", True)
        try:
            setattr(main_mod, "_shrzgm_rows", _pboc_first_shrzgm_rows)
        except Exception:
            pass

    orig = getattr(main_mod, "save_data", None)
    if not callable(orig) or getattr(orig, "_ia_cn_macro_relabel", False):
        return

    def _save_data(all_data: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            macro_sec = all_data.get("macro") if isinstance(all_data, dict) else {}
            for key in relabel_macro_sources(all_data):
                src_lbl = (macro_sec.get(key) or {}).get("source", EM_SOURCE_LABEL) if isinstance(macro_sec, dict) else EM_SOURCE_LABEL
                print(f"  [cn-macro-compat] {key}: 来源标注已更正为 {src_lbl}", flush=True)
            val_changed = relabel_valuation_sources(all_data)
            if val_changed:
                print(
                    f"  [cn-val-compat] 分指数估值({', '.join(val_changed)}): 来源已标注为 {DJ_SOURCE_LABEL}（未提供字段不填0）",
                    flush=True,
                )
        except Exception:
            pass
        res = orig(all_data, *args, **kwargs)
        try:
            data_dir = getattr(main_mod, "DATA_DIR", None)
            root = Path(str(data_dir)).parent if data_dir else None
            ext_path, ext_doc = cnext.save_cn_extended_snapshot(root=root, cached_omo_ops=_OMO_OPS_CACHE)
            ok_dims = [k for k in ("breadth", "sector_flows", "etf_flows", "bond_spreads", "pboc_omo") if ext_doc.get(k)]
            if ok_dims:
                print(
                    f"  📈 [cn-extended] 已同步A股扩展底座({', '.join(ok_dims)}) -> {ext_path.name}",
                    flush=True,
                )
        except Exception:
            pass
        return res

    setattr(_save_data, "_ia_cn_macro_relabel", True)
    try:
        setattr(main_mod, "save_data", _save_data)
    except Exception:
        pass


def install_china_collector_hooks() -> None:
    """Install PBOC OMO + save_data hooks whenever ``china_market_collector.py`` is active as ``__main__``."""
    _install_save_relabel()


def tushare_monthly_fallback(api_name: str, **kwargs: Any) -> Any:
    """Serve ``cn_cpi`` / ``cn_ppi`` / ``index_dailybasic`` when Tushare is unavailable; ``None`` otherwise."""
    _install_save_relabel()
    if api_name == "index_dailybasic":
        ts_code = str(kwargs.get("ts_code") or "").strip().upper()
        if ts_code not in DJ_VALUATION_INDEX_MAP:
            return None
        try:
            df = fetch_index_valuation_df(ts_code)
        except Exception as exc:
            cndc._safe_print(f"  [cn-val-compat] {ts_code}: 分指数估值备源失败 {type(exc).__name__}（如实缺席）")
            return None
        if df is not None and len(df) > 0:
            r0 = df.iloc[-1]
            cndc._safe_print(
                f"  [cn-val-compat] Tushare 不可用，{ts_code} 估值改用蛋卷/中证公开估值"
                f"（PE={r0['pe_ttm']}, PB={r0['pb']}, 日期={r0['trade_date']}，来源标注 {DJ_SOURCE_LABEL}）"
            )
        return df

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
    last = df.iloc[-1]
    cndc._safe_print(
        f"  [cn-macro-compat] Tushare 不可用，{api_name} 改用东财 datacenter-web {spec[0]}.{spec[1]}"
        f"（最新 {last['month']}={last[spec[2]]}，国家统计局口径，来源将标注 {EM_SOURCE_LABEL}）"
    )
    return df
