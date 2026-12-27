"""EastMoney ``datacenter-web`` direct JSON adapters & A-share margin/southbound/LPR compatibility helpers.

Inspired by ``rookie-ricardo/cn-market-data`` (MIT):
- Pure ``build*`` / ``parse*`` functions with injectable ``fetcher`` for offline unit tests.
- Strict finite-number validation (rejects ``NaN`` / ``Infinity``).
- Direct ``trust_env=False`` HTTP calls targeting ``datacenter-web.eastmoney.com`` (avoids
  ``push2`` IP throttling, ``www.szse.cn`` WinError 10054 resets, and multi-page tqdm stalls).
- Fixes the upstream SSE/SZSE margin unit mismatch in ``scripts/china_market_collector.py``:
  AkShare ``stock_margin_sse`` returns **元** while ``stock_margin_szse`` returns **亿元**,
  so summing them directly under-reported A-share margin balance by ~47% (~1 trillion CNY).
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.parse
from typing import Any, Callable

DEFAULT_EM_DATACENTER_BASE: str = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_TTL_SEC: float = 600.0
_SZSE_YI_UNIT_THRESHOLD: float = 1e7  # SZSE margin is ~1e4 亿元 (or ~1e12 元)
_SZSE_MONEY_COLS: tuple[str, ...] = ("融资买入额", "融资余额", "融券余额", "融资融券余额")
_BROWSER_UA: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_LOCK = threading.RLock()
_SSE_MARGIN_CACHE: dict[str, tuple[float, float]] = {}  # ymd -> (rzye_yuan, rqye_yuan)
_AGGREGATE_MARGIN_DATES: set[str] = set()  # ymd where SSE wrapper already returned all-market total
_MARGIN_TOTAL_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None
_UNIT_FIX_LOGGED: bool = False
_SZSE_NET_FAILED: bool = False


def reset_cn_datacenter_state() -> None:
    """Clear in-memory caches and SSE/SZSE margin coordination markers."""
    global _MARGIN_TOTAL_CACHE, _UNIT_FIX_LOGGED, _SZSE_NET_FAILED
    with _LOCK:
        _SSE_MARGIN_CACHE.clear()
        _AGGREGATE_MARGIN_DATES.clear()
        _MARGIN_TOTAL_CACHE = None
        _UNIT_FIX_LOGGED = False
        _SZSE_NET_FAILED = False


def _safe_print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip().replace(",", "")
    if not s or s.lower() in ("--", "none", "null", "nan", "inf", "-inf"):
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _norm_ymd(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "").strip()[:10] if ch.isdigit())
    return digits if len(digits) == 8 else ""


def _fmt_iso(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}" if len(ymd) == 8 else ""


def _base_url(cfg: dict[str, Any] | None = None) -> str:
    if cfg is not None and cfg.get("EP_EM_DATACENTER_BASE"):
        return str(cfg["EP_EM_DATACENTER_BASE"]).strip()
    return os.environ.get("EP_EM_DATACENTER_BASE", "").strip() or DEFAULT_EM_DATACENTER_BASE


def _default_fetch_json(url: str, timeout: float = 12.0) -> Any:
    import requests

    sess = requests.Session()
    sess.trust_env = False
    try:
        resp = sess.get(
            url,
            headers={
                "User-Agent": _BROWSER_UA,
                "Referer": "https://data.eastmoney.com/",
                "Accept": "application/json, text/plain, */*",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()
    finally:
        sess.close()


# ── Pure URL Builders ──────────────────────────────────────────────────────────


def build_datacenter_url(
    report_name: str,
    *,
    columns: str = "ALL",
    sort_column: str = "",
    sort_type: str = "-1",
    page_size: int = 30,
    page_number: int = 1,
    filter_expr: str = "",
    base_url: str = DEFAULT_EM_DATACENTER_BASE,
) -> str:
    """Build an EastMoney ``datacenter-web`` GET URL."""
    params: dict[str, str] = {
        "reportName": report_name,
        "columns": columns,
        "pageNumber": str(max(1, int(page_number))),
        "pageSize": str(max(1, int(page_size))),
        "source": "WEB",
        "client": "WEB",
    }
    if sort_column:
        params["sortColumns"] = sort_column
        params["sortTypes"] = sort_type
    if filter_expr:
        params["filter"] = filter_expr
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}{urllib.parse.urlencode(params)}"


# ── Pure Parsers ───────────────────────────────────────────────────────────────


def _extract_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    if not isinstance(result, dict):
        return []
    data = result.get("data")
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def parse_margin_lshj_rows(payload: Any) -> list[dict[str, Any]]:
    """Parse ``RPTA_RZRQ_LSHJ`` market-wide margin financing summary (units: CNY **元**)."""
    out: list[dict[str, Any]] = []
    for item in _extract_rows(payload):
        ymd = _norm_ymd(item.get("DIM_DATE"))
        rzye = _finite_float(item.get("RZYE"))
        rqye = _finite_float(item.get("RQYE"))
        if not ymd or rzye is None or rzye <= 0:
            continue
        rq = rqye if (rqye is not None and rqye >= 0) else 0.0
        out.append({
            "ymd": ymd,
            "date": _fmt_iso(ymd),
            "rzye": rzye,
            "rqye": rq,
            "rzrqye": rzye + rq,
            "report": "RPTA_RZRQ_LSHJ",
        })
    return sorted(out, key=lambda r: r["ymd"])


def parse_margin_dailytrade_rows(payload: Any) -> list[dict[str, Any]]:
    """Parse ``RPTA_WEB_MARGIN_DAILYTRADE`` (CSFC, source units **亿元** → converted to **元**)."""
    out: list[dict[str, Any]] = []
    for item in _extract_rows(payload):
        ymd = _norm_ymd(item.get("STATISTICS_DATE"))
        fin_yi = _finite_float(item.get("FIN_BALANCE"))
        loan_yi = _finite_float(item.get("LOAN_BALANCE"))
        if not ymd or fin_yi is None or fin_yi <= 0:
            continue
        rzye = fin_yi * 1e8
        rqye = (loan_yi * 1e8) if (loan_yi is not None and loan_yi >= 0) else 0.0
        out.append({
            "ymd": ymd,
            "date": _fmt_iso(ymd),
            "rzye": rzye,
            "rqye": rqye,
            "rzrqye": rzye + rqye,
            "report": "RPTA_WEB_MARGIN_DAILYTRADE",
        })
    return sorted(out, key=lambda r: r["ymd"])


def parse_southbound_hsgt_rows(payload: Any) -> list[dict[str, Any]]:
    """Parse ``RPT_MUTUAL_DEAL_HISTORY`` (``MUTUAL_TYPE="006"``); ``NET_DEAL_AMT`` is 百万港元 → 亿港元."""
    out: list[dict[str, Any]] = []
    for item in _extract_rows(payload):
        ymd = _norm_ymd(item.get("TRADE_DATE"))
        net_m = _finite_float(item.get("NET_DEAL_AMT"))
        if not ymd or net_m is None:
            continue
        buy_m = _finite_float(item.get("BUY_AMT"))
        sell_m = _finite_float(item.get("SELL_AMT"))
        out.append({
            "日期": _fmt_iso(ymd),
            "当日成交净买额": net_m / 100.0,
            "买入成交额": (buy_m / 100.0) if buy_m is not None else float("nan"),
            "卖出成交额": (sell_m / 100.0) if sell_m is not None else float("nan"),
        })
    return sorted(out, key=lambda r: r["日期"])


def parse_lpr_rate_rows(payload: Any) -> list[dict[str, Any]]:
    """Parse ``RPTA_WEB_RATE`` into upstream ``macro_china_lpr`` column layout."""
    out: list[dict[str, Any]] = []
    for item in _extract_rows(payload):
        ymd = _norm_ymd(item.get("TRADE_DATE"))
        lpr1 = _finite_float(item.get("LPR1Y"))
        lpr5 = _finite_float(item.get("LPR5Y"))
        if not ymd or (lpr1 is None and lpr5 is None):
            continue
        out.append({
            "TRADE_DATE": _fmt_iso(ymd),
            "LPR1Y": lpr1 if lpr1 is not None else float("nan"),
            "LPR5Y": lpr5 if lpr5 is not None else float("nan"),
            "RATE_1": _finite_float(item.get("RATE_1")),
            "RATE_2": _finite_float(item.get("RATE_2")),
        })
    return sorted(out, key=lambda r: r["TRADE_DATE"])


# ── Margin Unit Guard & Coordinated Fetchers ───────────────────────────────────


def normalize_szse_margin_df(df: Any) -> tuple[Any, bool]:
    """Convert ``ak.stock_margin_szse`` monetary columns from **亿元** to **元** when needed.

    Safe and idempotent: if ``融资余额`` sum is already ``>= 1e7`` (元), leaves ``df`` untouched.
    """
    if df is None or not hasattr(df, "columns") or len(df) == 0 or "融资余额" not in df.columns:
        return df, False
    import pandas as pd

    rz_series = pd.to_numeric(
        df["融资余额"].astype(str).str.replace(",", "", regex=False), errors="coerce"
    )
    rz_sum = float(rz_series.fillna(0.0).sum())
    if not (0.0 < rz_sum < _SZSE_YI_UNIT_THRESHOLD):
        return df, False
    out = df.copy()
    for col in _SZSE_MONEY_COLS:
        if col in out.columns:
            num = pd.to_numeric(
                out[col].astype(str).str.replace(",", "", regex=False), errors="coerce"
            )
            out[col] = num * 1e8
    return out, True


def fetch_market_margin_totals(
    *,
    page_size: int = 15,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return cached ``{YYYYMMDD: {ymd, date, rzye, rqye, rzrqye, report}}`` (units: CNY **元**)."""
    global _MARGIN_TOTAL_CACHE
    now = time.monotonic()
    with _LOCK:
        if fetcher is None and _MARGIN_TOTAL_CACHE and (now - _MARGIN_TOTAL_CACHE[0]) < _TTL_SEC:
            return dict(_MARGIN_TOTAL_CACHE[1])

    call = fetcher or _default_fetch_json
    base = _base_url(cfg)
    specs = (
        (
            "RPTA_RZRQ_LSHJ",
            "DIM_DATE,RZYE,RQYE,RZRQYE",
            "DIM_DATE",
            parse_margin_lshj_rows,
        ),
        (
            "RPTA_WEB_MARGIN_DAILYTRADE",
            "STATISTICS_DATE,FIN_BALANCE,LOAN_BALANCE,MARGIN_BALANCE",
            "STATISTICS_DATE",
            parse_margin_dailytrade_rows,
        ),
    )
    for report, cols, sort_col, parser in specs:
        try:
            url = build_datacenter_url(
                report, columns=cols, sort_column=sort_col, page_size=page_size, base_url=base
            )
            rows = parser(call(url))
            if rows:
                by_ymd = {r["ymd"]: r for r in rows}
                if fetcher is None:
                    with _LOCK:
                        _MARGIN_TOTAL_CACHE = (time.monotonic(), by_ymd)
                return dict(by_ymd)
        except Exception:
            continue
    return {}


def fetch_southbound_fast_df(
    *,
    page_size: int = 30,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Fetch latest southbound HK-Connect net-buy rows in 1 page (亿港元, matching ``stock_hsgt_hist_em``)."""
    import pandas as pd

    call = fetcher or _default_fetch_json
    url = build_datacenter_url(
        "RPT_MUTUAL_DEAL_HISTORY",
        columns="MUTUAL_TYPE,TRADE_DATE,NET_DEAL_AMT,BUY_AMT,SELL_AMT",
        sort_column="TRADE_DATE",
        filter_expr='(MUTUAL_TYPE="006")',
        page_size=page_size,
        base_url=_base_url(cfg),
    )
    rows = parse_southbound_hsgt_rows(call(url))
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def fetch_lpr_fast_df(
    *,
    page_size: int = 20,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Fetch latest LPR rows in 1 page (matching ``macro_china_lpr`` columns)."""
    import pandas as pd

    call = fetcher or _default_fetch_json
    url = build_datacenter_url(
        "RPTA_WEB_RATE",
        columns="TRADE_DATE,LPR1Y,LPR5Y,RATE_1,RATE_2",
        sort_column="TRADE_DATE",
        page_size=page_size,
        base_url=_base_url(cfg),
    )
    rows = parse_lpr_rate_rows(call(url))
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def wrap_margin_sse(
    orig_fn: Any,
    *,
    is_default: bool = True,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Wrap ``ak.stock_margin_sse`` to record SSE totals and fall back to ``datacenter-web`` if blocked."""

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        err: Exception | None = None
        df = None
        if callable(orig_fn):
            try:
                df = orig_fn(*args, **kwargs)
            except Exception as exc:
                err = exc
        if df is not None and hasattr(df, "columns") and len(df) > 0 and "信用交易日期" in df.columns:
            with _LOCK:
                for _, row in df.iterrows():
                    ymd = _norm_ymd(row.get("信用交易日期"))
                    rz = _finite_float(row.get("融资余额"))
                    rq = _finite_float(row.get("融券余量金额")) or 0.0
                    if ymd and rz is not None and rz > 0:
                        _SSE_MARGIN_CACHE[ymd] = (rz, rq)
                        _AGGREGATE_MARGIN_DATES.discard(ymd)
            return df

        if is_default:
            totals = fetch_market_margin_totals(cfg=cfg, fetcher=fetcher)
            if totals:
                import pandas as pd

                ordered = [totals[k] for k in sorted(totals.keys())]
                with _LOCK:
                    for r in ordered:
                        _AGGREGATE_MARGIN_DATES.add(r["ymd"])
                        _SSE_MARGIN_CACHE.pop(r["ymd"], None)
                latest = ordered[-1]
                reason = type(err).__name__ if err is not None else "返回空"
                _safe_print(
                    f"  [cn-margin-compat] 上交所两融直连不可用({reason})，已改用东财 datacenter-web "
                    f"全市场汇总({latest['report']}, 含沪深京, 最新 {latest['date']} ≈ {latest['rzrqye'] / 1e8:.2f}亿)"
                )
                return pd.DataFrame([
                    {
                        "信用交易日期": r["ymd"],
                        "融资余额": r["rzye"],
                        "融券余量金额": r["rqye"],
                    }
                    for r in ordered
                ])

        if err is not None:
            raise err
        return df

    setattr(_wrapped, "_ia_ak_wrapped", True)
    return _wrapped


def wrap_margin_szse(
    orig_fn: Any,
    *,
    is_default: bool = True,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Wrap ``ak.stock_margin_szse`` to fix 亿元→元 unit mismatch and fall back to ``datacenter-web``."""

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        global _UNIT_FIX_LOGGED, _SZSE_NET_FAILED
        raw_date = kwargs.get("date") if "date" in kwargs else (args[0] if args else "")
        ymd = _norm_ymd(raw_date)
        with _LOCK:
            is_agg = bool(ymd and ymd in _AGGREGATE_MARGIN_DATES)
            skip_direct = bool(is_default and _SZSE_NET_FAILED)
        if is_agg:
            import pandas as pd

            # SSE wrapper already returned all-market total for this date; return 0 to avoid double-counting.
            return pd.DataFrame([{"融资余额": 0.0, "融券余额": 0.0}])

        err: Exception | None = None
        df = None
        if callable(orig_fn) and not skip_direct:
            try:
                df = orig_fn(*args, **kwargs)
            except Exception as exc:
                err = exc
                if isinstance(exc, OSError):
                    with _LOCK:
                        _SZSE_NET_FAILED = True
        elif skip_direct:
            err = ConnectionError("SZSE direct endpoint circuit open")

        if df is not None and hasattr(df, "columns") and len(df) > 0:
            fixed_df, scaled = normalize_szse_margin_df(df)
            if scaled:
                with _LOCK:
                    should_log = not _UNIT_FIX_LOGGED
                    _UNIT_FIX_LOGGED = True
                if should_log:
                    _safe_print("  [cn-margin-compat] 检测到深交所两融余额为亿元口径，已自动换算为元(×1e8)以匹配上交所口径")
            return fixed_df

        if is_default and ymd:
            totals = fetch_market_margin_totals(cfg=cfg, fetcher=fetcher)
            tot = totals.get(ymd)
            with _LOCK:
                sse_pair = _SSE_MARGIN_CACHE.get(ymd)
            if tot and sse_pair and tot["rzye"] >= sse_pair[0]:
                import pandas as pd

                sz_rzye = tot["rzye"] - sse_pair[0]
                sz_rqye = max(0.0, tot["rqye"] - sse_pair[1])
                reason = type(err).__name__ if err is not None else "返回空"
                _safe_print(
                    f"  [cn-margin-compat] 深交所两融直连失败({reason})，已用东财 datacenter-web "
                    f"全市场汇总补齐差额({tot['report']}, 含沪深京, @{ymd})"
                )
                return pd.DataFrame([{"融资余额": sz_rzye, "融券余额": sz_rqye}])

        if err is not None:
            raise err
        return df

    setattr(_wrapped, "_ia_ak_wrapped", True)
    return _wrapped


def wrap_southbound_em(
    orig_fn: Any,
    *,
    is_default: bool = True,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Wrap ``ak.stock_hsgt_hist_em`` with 1-page southbound fast path (avoids multi-page stall)."""

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        sym = kwargs.get("symbol") if "symbol" in kwargs else (args[0] if args else "")
        extra_keys = set(kwargs.keys()) - {"symbol"}
        if is_default and str(sym).strip() == "南向资金" and not extra_keys and len(args) <= 1:
            try:
                fast_df = fetch_southbound_fast_df(cfg=cfg, fetcher=fetcher)
                if fast_df is not None and len(fast_df) > 0:
                    return fast_df
            except Exception:
                pass
        if callable(orig_fn):
            return orig_fn(*args, **kwargs)
        raise RuntimeError("stock_hsgt_hist_em 不可用且 datacenter-web 快捷通道失败")

    setattr(_wrapped, "_ia_ak_wrapped", True)
    return _wrapped


def wrap_lpr_em(
    fallback_fn: Any,
    *,
    is_default: bool = True,
    cfg: dict[str, Any] | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> Any:
    """Wrap ``ak.macro_china_lpr`` with 1-page ``RPTA_WEB_RATE`` fast path (avoids 4-page download)."""

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        if is_default and not args and not kwargs:
            try:
                fast_df = fetch_lpr_fast_df(cfg=cfg, fetcher=fetcher)
                if fast_df is not None and len(fast_df) > 0:
                    return fast_df
            except Exception:
                pass
        if callable(fallback_fn):
            return fallback_fn(*args, **kwargs)
        raise RuntimeError("macro_china_lpr 不可用且 datacenter-web 快捷通道失败")

    setattr(_wrapped, "_ia_ak_wrapped", True)
    return _wrapped


def test_em_datacenter(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify EastMoney ``datacenter-web`` returns fresh market-wide margin financing balance."""
    t0 = time.monotonic()
    try:
        url = build_datacenter_url(
            "RPTA_RZRQ_LSHJ",
            columns="DIM_DATE,RZYE,RQYE,RZRQYE",
            sort_column="DIM_DATE",
            page_size=2,
            base_url=_base_url(cfg),
        )
        rows = parse_margin_lshj_rows(_default_fetch_json(url, timeout=12.0))
        ms = int((time.monotonic() - t0) * 1000)
        if rows:
            last = rows[-1]
            return {
                "id": "em_datacenter",
                "ok": True,
                "status": 200,
                "message": (
                    f"OK (200, {ms}ms) — 东财数据中心可用 "
                    f"(两融余额 {last['rzrqye'] / 1e8:.2f}亿 @ {last['date']})"
                ),
            }
        return {"id": "em_datacenter", "ok": False, "status": 500, "message": "东财数据中心 RPTA_RZRQ_LSHJ 返回为空"}
    except Exception as exc:
        return {"id": "em_datacenter", "ok": False, "status": 500, "message": f"东财数据中心测试失败: {exc}"}
