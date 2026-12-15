"""Multi-provider resilient A-share index daily OHLCV + turnover fallback router.

Provides unit-verified (``amount`` strictly in CNY yuan) failover across:
1. ``fuyao``: 同花顺扶摇金融数据 API (``fuyao.aicubes.cn``, 1-shot batch for 6 indices, rolling 5y)
2. ``ifind``: 同花顺 iFinD 官方 HTTP API (``quantapi.51ifind.com/api/v1/cmd_history_quotation``)
3. ``ths``:   同花顺免费公开行情日K (``d.10jqka.com.cn/v4/line/zs_{code}/01/{year}.js``)
4. ``tx``:    腾讯证券日K (``proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get``)
5. ``em``:    东方财富日K (AkShare ``index_zh_daily_em``) with push2 IP-throttle circuit breaker
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

DEFAULT_CN_INDEX_SOURCE_ORDER: str = "fuyao,ifind,ths,tx,em"
DEFAULT_THS_PUBLIC_LINE_BASE: str = "https://d.10jqka.com.cn/v4/line"
DEFAULT_THS_IFIND_BASE: str = "https://quantapi.51ifind.com/api/v1"
DEFAULT_TENCENT_CN_KLINE: str = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"

VALID_PROVIDERS: tuple[str, ...] = ("fuyao", "ifind", "ths", "tx", "em")
STANDARD_COLUMNS: list[str] = ["date", "open", "close", "high", "low", "volume", "amount"]

# Verified mapping from canonical EM symbol -> 同花顺 zs_ index code (adata index_code_rel_ths)
_THS_INDEX_CODE_MAP: dict[str, str] = {
    "sh000001": "1A0001",  # 上证指数
    "sz399001": "399001",  # 深证成指
    "sz399006": "399006",  # 创业板指
    "sh000300": "1B0300",  # 沪深300
    "sh000905": "1B0905",  # 中证500
    "sh000852": "1B0852",  # 中证1000
    "sh000016": "1B0016",  # 上证50
    "sh000688": "1B0688",  # 科创50
    "bj899050": "899050",  # 北证50
}

_EM_THROTTLE_MARKERS: tuple[str, ...] = (
    "push2",
    "限流",
    "东方财富",
    "remotedisconnected",
    "connectionreseterror",
    "connection aborted",
    "10054",
    "remote end closed",
)

_PROVIDER_LABELS: dict[str, str] = {
    "fuyao": "同花顺扶摇API",
    "ifind": "同花顺 iFinD API",
    "ths": "同花顺公开行情",
    "tx": "腾讯证券日K",
    "em": "东方财富(AkShare)",
}

_STATE_LOCK = threading.RLock()
_PROVIDER_DISABLED: dict[str, str] = {}
_INDEX_DF_CACHE: dict[tuple[str, str, str], tuple[float, Any]] = {}
_INDEX_CACHE_TTL_SEC: float = 600.0
_IFIND_TOKEN_CACHE: dict[str, tuple[str, float]] = {}  # refresh_token -> (access_token, expires_epoch)
_FUYAO_BATCH_DONE: set[tuple[str, str]] = set()  # (start_date, end_date) already prefetched in one batch

_BROWSER_UA: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _safe_print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def reset_cn_index_fallback_state() -> None:
    """Clear per-run circuit breakers, DF cache, Fuyao batch flag, and cached iFinD access tokens."""
    with _STATE_LOCK:
        _PROVIDER_DISABLED.clear()
        _INDEX_DF_CACHE.clear()
        _IFIND_TOKEN_CACHE.clear()
        _FUYAO_BATCH_DONE.clear()


def _cfg_value(key: str, default: str = "", cfg: dict[str, Any] | None = None) -> str:
    if cfg is not None and key in cfg:
        raw = cfg.get(key)
        val = "" if raw is None else str(raw).strip()
        return val if val else default
    env_val = os.environ.get(key, "").strip()
    return env_val if env_val else default


def parse_source_order(raw: str | None = None, cfg: dict[str, Any] | None = None) -> list[str]:
    """Parse comma-separated provider priority list, preserving valid unique entries."""
    val = raw if raw is not None else _cfg_value("CN_INDEX_SOURCE_ORDER", DEFAULT_CN_INDEX_SOURCE_ORDER, cfg)
    order: list[str] = []
    for part in str(val or "").replace(";", ",").split(","):
        p = part.strip().lower()
        if p in VALID_PROVIDERS and p not in order:
            order.append(p)
    return order or list(VALID_PROVIDERS)


def normalize_cn_symbol(symbol: str) -> str:
    """Normalize index symbols like ``000001.SH`` or ``SH000001`` to ``sh000001``."""
    s = str(symbol or "").strip()
    if not s:
        return ""
    low = s.lower()
    if "." in low:
        code, market = low.split(".", 1)
        if market in ("sh", "sz", "bj", "csi"):
            return f"{market}{code}"
    if low.startswith(("sh", "sz", "bj", "csi")):
        return low
    if low.startswith("399"):
        return f"sz{low}"
    if low.startswith(("899", "83", "87", "88", "92")):
        return f"bj{low}"
    return f"sh{low}"


def to_ths_index_code(symbol: str) -> str:
    """Map canonical symbol (e.g. ``sh000001``) to 同花顺 ``zs_`` code (e.g. ``1A0001``)."""
    norm = normalize_cn_symbol(symbol)
    if norm in _THS_INDEX_CODE_MAP:
        return _THS_INDEX_CODE_MAP[norm]
    for prefix in ("sh", "sz", "bj", "csi"):
        if norm.startswith(prefix):
            return norm[len(prefix):]
    return norm


def to_ifind_code(symbol: str) -> str:
    """Map canonical symbol (e.g. ``sh000001``) to 同花顺 iFinD code (e.g. ``000001.SH``)."""
    raw = str(symbol or "").strip().upper()
    if "." in raw:
        return raw
    norm = normalize_cn_symbol(symbol)
    if norm.startswith("sh"):
        return f"{norm[2:]}.SH"
    if norm.startswith("sz"):
        return f"{norm[2:]}.SZ"
    if norm.startswith("bj"):
        return f"{norm[2:]}.BJ"
    return f"{norm}.SH"


def _resolve_date_window(start_date: str = "", end_date: str = "") -> tuple[str, str]:
    """Return ``(start_yyyymmdd, end_yyyymmdd)`` honoring ``CN_INDEX_HISTORY_PERIOD`` (default 10y)."""
    today = datetime.now()
    end_clean = str(end_date or "").replace("-", "").strip()
    if len(end_clean) != 8 or not end_clean.isdigit():
        end_clean = today.strftime("%Y%m%d")

    start_clean = str(start_date or "").replace("-", "").strip()
    if len(start_clean) == 8 and start_clean.isdigit() and start_clean >= "20000101":
        return start_clean, end_clean

    period = os.environ.get("CN_INDEX_HISTORY_PERIOD", "10y").strip().lower()
    if period == "ytd":
        start_dt = datetime(today.year, 1, 1)
    elif period == "max":
        start_dt = today - timedelta(days=365 * 15)
    elif period.endswith("y") and period[:-1].isdigit():
        years = max(1, min(20, int(period[:-1])))
        start_dt = today - timedelta(days=365 * years + 15)
    elif period.endswith("mo") and period[:-2].isdigit():
        months = max(1, int(period[:-2]))
        start_dt = today - timedelta(days=31 * months + 10)
    elif period.endswith("d") and period[:-1].isdigit():
        days = max(5, int(period[:-1]))
        start_dt = today - timedelta(days=days + 10)
    else:
        start_dt = today - timedelta(days=365 * 10 + 15)
    return start_dt.strftime("%Y%m%d"), end_clean


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("--", "None", "null", "nan", "NaN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fmt_iso_date(raw: Any) -> str:
    s = str(raw or "").strip()[:10]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def _rows_to_dataframe(rows: list[dict[str, Any]]) -> Any:
    """Convert standardized bar dicts to a sorted, deduplicated ``pandas.DataFrame``."""
    import pandas as pd

    if not rows:
        return pd.DataFrame(columns=STANDARD_COLUMNS)
    df = pd.DataFrame(rows)
    for col in STANDARD_COLUMNS:
        if col not in df.columns:
            df[col] = 0.0 if col != "date" else ""
    df = df[STANDARD_COLUMNS].copy()
    df["date"] = df["date"].map(_fmt_iso_date)
    df = df[df["date"] != ""]
    for col in ("open", "close", "high", "low", "volume", "amount"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[df["close"].notna() & (df["close"] > 0)]
    df = df.drop_duplicates(subset=["date"], keep="last")
    df = df.sort_values("date", ascending=True).reset_index(drop=True)
    return df


def _validate_index_df(df: Any, *, require_amount: bool = False) -> bool:
    """Verify non-empty DataFrame with valid ``date``, ``close``, and (when needed) positive ``amount``."""
    if df is None or not hasattr(df, "columns") or len(df) == 0:
        return False
    cols = set(df.columns)
    if "date" not in cols or "close" not in cols:
        return False
    if require_amount:
        if "amount" not in cols:
            return False
        try:
            tail_amt = float(df["amount"].dropna().iloc[-1])
            if tail_amt <= 0:
                return False
        except Exception:
            return False
    return True


def _direct_requests_session() -> Any:
    import requests

    sess = requests.Session()
    sess.trust_env = False
    return sess


# ── Pure Parsers (offline unit-testable) ───────────────────────────────────────

def parse_ths_jsonp_rows(text: str) -> list[dict[str, Any]]:
    """Parse ``d.10jqka.com.cn`` JSONP K-line payload into standardized rows (``amount`` in CNY yuan).

    Expected JSONP format::
        quotebridge_v4_line_zs_1A0001_01_2026({"data":"20260105,3616.70,3634.02,3604.43,3629.10,56000000000,851880000000.00,...;..."})
    Fields: 0=YYYYMMDD, 1=open, 2=high, 3=low, 4=close, 5=volume(股), 6=amount(元).
    """
    if not text or "{" not in text or "}" not in text:
        return []
    start = text.find("{")
    end = text.rfind("}")
    if end <= start:
        return []
    payload = json.loads(text[start : end + 1])
    raw_data = payload.get("data")
    if not isinstance(raw_data, str) or not raw_data.strip():
        return []
    rows: list[dict[str, Any]] = []
    for rec in raw_data.split(";"):
        rec = rec.strip()
        if not rec:
            continue
        parts = rec.split(",")
        if len(parts) < 7:
            continue
        d_iso = _fmt_iso_date(parts[0])
        o_v = _to_float(parts[1])
        h_v = _to_float(parts[2])
        l_v = _to_float(parts[3])
        c_v = _to_float(parts[4])
        vol = _to_float(parts[5])
        amt = _to_float(parts[6])
        if not d_iso or c_v is None or c_v <= 0:
            continue
        rows.append({
            "date": d_iso,
            "open": o_v if o_v is not None else c_v,
            "close": c_v,
            "high": h_v if h_v is not None else c_v,
            "low": l_v if l_v is not None else c_v,
            "volume": vol if vol is not None else 0.0,
            "amount": amt if amt is not None else 0.0,
        })
    return rows


def parse_ifind_history_response(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse 同花顺 iFinD ``cmd_history_quotation`` JSON response into standardized rows (``amount`` in CNY yuan)."""
    if not isinstance(payload, dict):
        raise ValueError("iFinD 响应格式非法")
    err_code = payload.get("errorcode", 0)
    if str(err_code) == "-4001":
        return []
    if str(err_code) not in ("0", ""):
        raise RuntimeError(f"iFinD errorcode={err_code}: {payload.get('errmsg', '')}")
    tables = payload.get("tables") or []
    if not tables or not isinstance(tables[0], dict):
        return []
    t0 = tables[0]
    times = t0.get("time") or []
    table = t0.get("table") or {}
    opens = table.get("open") or []
    highs = table.get("high") or []
    lows = table.get("low") or []
    closes = table.get("close") or []
    volumes = table.get("volume") or []
    amounts = table.get("amount") or []

    rows: list[dict[str, Any]] = []
    for idx, dt_raw in enumerate(times):
        d_iso = _fmt_iso_date(dt_raw)
        c_v = _to_float(closes[idx]) if idx < len(closes) else None
        if not d_iso or c_v is None or c_v <= 0:
            continue
        o_v = _to_float(opens[idx]) if idx < len(opens) else None
        h_v = _to_float(highs[idx]) if idx < len(highs) else None
        l_v = _to_float(lows[idx]) if idx < len(lows) else None
        vol = _to_float(volumes[idx]) if idx < len(volumes) else None
        amt = _to_float(amounts[idx]) if idx < len(amounts) else None
        rows.append({
            "date": d_iso,
            "open": o_v if o_v is not None else c_v,
            "close": c_v,
            "high": h_v if h_v is not None else c_v,
            "low": l_v if l_v is not None else c_v,
            "volume": vol if vol is not None else 0.0,
            "amount": amt if amt is not None else 0.0,
        })
    return rows


def parse_tencent_kline_payload(text: str, symbol: str) -> list[dict[str, Any]]:
    """Parse 腾讯证券 ``newfqkline/get`` JSONP payload into standardized rows.

    Matches AkShare ``index_zh_daily_tx`` field layout & units:
    - ``[0]=date, [1]=open, [2]=close, [3]=high, [4]=low, [5]=volume(手/股), [7]=turnover, [8]=amount(万元)``
    - ``volume`` converted to 股 (×100 except sh688/sh689)
    - ``amount`` converted from 万元 → **元** (×10000)
    """
    if not text or "={" not in text:
        return []
    eq_pos = text.find("={")
    payload = json.loads(text[eq_pos + 1 :])
    data_map = payload.get("data")
    if not isinstance(data_map, dict):
        return []
    norm = normalize_cn_symbol(symbol)
    sym_data = data_map.get(norm) or data_map.get(symbol)
    if not isinstance(sym_data, dict):
        return []
    raw_rows = sym_data.get("day") or sym_data.get("qfqday") or sym_data.get("hfqday") or []
    if not isinstance(raw_rows, list):
        return []

    vol_mult = 1.0 if norm.startswith(("sh688", "sh689")) else 100.0
    rows: list[dict[str, Any]] = []
    for item in raw_rows:
        if not isinstance(item, (list, tuple)) or len(item) < 9:
            continue
        d_iso = _fmt_iso_date(item[0])
        o_v = _to_float(item[1])
        c_v = _to_float(item[2])
        h_v = _to_float(item[3])
        l_v = _to_float(item[4])
        vol = _to_float(item[5])
        amt_wan = _to_float(item[8])
        if not d_iso or c_v is None or c_v <= 0:
            continue
        rows.append({
            "date": d_iso,
            "open": o_v if o_v is not None else c_v,
            "close": c_v,
            "high": h_v if h_v is not None else c_v,
            "low": l_v if l_v is not None else c_v,
            "volume": (vol * vol_mult) if vol is not None else 0.0,
            "amount": (amt_wan * 10000.0) if amt_wan is not None else 0.0,
        })
    return rows


# ── Provider Fetchers ──────────────────────────────────────────────────────────

def _build_ths_cookie_header() -> str:
    """Generate 同花顺 ``v=<hexin-v>`` cookie using AkShare's bundled ``ths.js`` + ``py_mini_racer`` when available."""
    try:
        from akshare.datasets import get_ths_js  # type: ignore
        from py_mini_racer import MiniRacer  # type: ignore

        js_path = get_ths_js("ths.js")
        js_src = js_path.read_text(encoding="utf-8")
        ctx = MiniRacer()
        ctx.eval(js_src)
        v_code = ctx.call("v")
        if v_code:
            return f"v={v_code}"
    except Exception:
        pass
    return ""


def _get_ifind_access_token(
    base_url: str,
    refresh_token: str,
    access_token: str,
    *,
    force_refresh: bool = False,
) -> str:
    """Resolve an active 同花顺 iFinD ``access_token`` (direct token or refreshed via ``refresh_token``)."""
    if access_token and not force_refresh:
        return access_token
    if not refresh_token:
        return ""
    now = time.time()
    if not force_refresh:
        with _STATE_LOCK:
            cached = _IFIND_TOKEN_CACHE.get(refresh_token)
            if cached and cached[1] > now + 3600:
                return cached[0]

    url = f"{base_url.rstrip('/')}/get_access_token"
    sess = _direct_requests_session()
    try:
        # Vendor quirk verified against live quantapi.51ifind.com: header is ContentType (no hyphen)
        resp = sess.post(
            url,
            headers={
                "ContentType": "application/json",
                "refresh_token": refresh_token,
                "User-Agent": _BROWSER_UA,
            },
            json={},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
    finally:
        sess.close()

    if str(data.get("errorcode", -1)) != "0":
        raise RuntimeError(
            f"iFinD get_access_token 失败 (code={data.get('errorcode')}): {data.get('errmsg', '')}"
        )
    inner = data.get("data") or {}
    tok = str(inner.get("access_token") or "").strip()
    if not tok:
        raise RuntimeError("iFinD get_access_token 返回空 access_token")
    exp_ts = now + 6 * 86400
    exp_str = str(inner.get("expired_time") or "").strip()
    if exp_str:
        try:
            exp_ts = datetime.strptime(exp_str[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            pass
    with _STATE_LOCK:
        _IFIND_TOKEN_CACHE[refresh_token] = (tok, exp_ts)
    return tok


def fetch_from_ths_ifind(
    symbol: str,
    *,
    start_date: str = "",
    end_date: str = "",
    cfg: dict[str, Any] | None = None,
) -> Any:
    """Fetch A-share index daily OHLCV + amount (CNY yuan) via 同花顺 iFinD HTTP API."""
    refresh_tok = _cfg_value("THS_IFIND_REFRESH_TOKEN", "", cfg)
    access_tok = _cfg_value("THS_IFIND_ACCESS_TOKEN", "", cfg)
    if not refresh_tok and not access_tok:
        return None
    base_url = _cfg_value("EP_THS_IFIND_BASE", DEFAULT_THS_IFIND_BASE, cfg).rstrip("/")
    start_ymd, end_ymd = _resolve_date_window(start_date, end_date)
    start_iso = _fmt_iso_date(start_ymd)
    end_iso = _fmt_iso_date(end_ymd)
    ifind_code = to_ifind_code(symbol)

    tok = _get_ifind_access_token(base_url, refresh_tok, access_tok)
    url = f"{base_url}/cmd_history_quotation"
    body = {
        "codes": ifind_code,
        "indicators": "open,high,low,close,volume,amount",
        "startdate": start_iso,
        "enddate": end_iso,
        "functionpara": {"Fill": "Original"},
    }
    sess = _direct_requests_session()
    try:
        resp = sess.post(
            url,
            headers={
                "Content-Type": "application/json",
                "access_token": tok,
                "User-Agent": _BROWSER_UA,
            },
            json=body,
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
        # Retry once with a fresh access_token when token expired (-1302/-1301) and refresh_token exists
        if str(data.get("errorcode", 0)) in ("-1301", "-1302") and refresh_tok:
            tok = _get_ifind_access_token(base_url, refresh_tok, "", force_refresh=True)
            resp = sess.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "access_token": tok,
                    "User-Agent": _BROWSER_UA,
                },
                json=body,
                timeout=20.0,
            )
            resp.raise_for_status()
            data = resp.json()
    finally:
        sess.close()

    rows = parse_ifind_history_response(data)
    return _rows_to_dataframe(rows)


def fetch_from_ths_public(
    symbol: str,
    *,
    start_date: str = "",
    end_date: str = "",
    cfg: dict[str, Any] | None = None,
    max_years: int | None = None,
) -> Any:
    """Fetch A-share index daily OHLCV + amount (CNY yuan) via 同花顺公开行情 ``d.10jqka.com.cn``."""
    base_url = _cfg_value("EP_THS_PUBLIC_LINE_BASE", DEFAULT_THS_PUBLIC_LINE_BASE, cfg).rstrip("/")
    ths_code = to_ths_index_code(symbol)
    start_ymd, end_ymd = _resolve_date_window(start_date, end_date)
    start_year = int(start_ymd[:4])
    end_year = int(end_ymd[:4])
    years = list(range(end_year, start_year - 1, -1))
    if max_years is not None and max_years > 0:
        years = years[:max_years]

    cookie = _build_ths_cookie_header()
    headers: dict[str, str] = {
        "User-Agent": _BROWSER_UA,
        "Referer": "https://q.10jqka.com.cn/",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if cookie:
        headers["Cookie"] = cookie

    candidate_bases = [base_url]
    if base_url.endswith("/v4/line"):
        candidate_bases.append(base_url[:-8] + "/v6/line")

    all_rows: list[dict[str, Any]] = []
    active_base = candidate_bases[0]
    sess = _direct_requests_session()
    try:
        for idx, yr in enumerate(years):
            resp_text = ""
            status_code = 0
            bases_to_try = candidate_bases if idx == 0 else [active_base]
            for b_url in bases_to_try:
                url = f"{b_url}/zs_{ths_code}/01/{yr}.js"
                resp = sess.get(url, headers=headers, timeout=15.0)
                status_code = resp.status_code
                if status_code == 403 or "Nginx forbidden" in resp.text:
                    raise RuntimeError(f"同花顺公开行情返回 403/Nginx forbidden ({url})")
                if status_code == 200 and "{" in resp.text:
                    resp_text = resp.text
                    active_base = b_url
                    break
            if status_code == 404:
                if all_rows:
                    # Reached before the index's earliest available year
                    break
                if idx >= 1:
                    raise RuntimeError(f"同花顺公开行情未找到指数代码 zs_{ths_code} ({yr}.js 404)")
                # Current year file may not exist on Jan 1-3 before first trading day; check prior year
                continue
            if not resp_text:
                if not all_rows and idx >= 1:
                    raise RuntimeError(f"同花顺公开行情 {yr}.js 返回空内容 (HTTP {status_code})")
                continue
            yr_rows = parse_ths_jsonp_rows(resp_text)
            if not yr_rows and not all_rows and idx >= 1:
                raise RuntimeError(f"同花顺公开行情 {yr}.js 解析为空 (zs_{ths_code})")
            all_rows.extend(yr_rows)
            if idx + 1 < len(years):
                time.sleep(0.12)
    finally:
        sess.close()

    df = _rows_to_dataframe(all_rows)
    if len(df) > 0:
        start_iso = _fmt_iso_date(start_ymd)
        end_iso = _fmt_iso_date(end_ymd)
        df = df[(df["date"] >= start_iso) & (df["date"] <= end_iso)].reset_index(drop=True)
    return df


def fetch_from_tencent_cn(
    symbol: str,
    *,
    start_date: str = "",
    end_date: str = "",
    cfg: dict[str, Any] | None = None,
    max_chunks: int | None = None,
) -> Any:
    """Fetch A-share index daily OHLCV + amount (CNY yuan) via 腾讯证券 ``newfqkline/get`` (2-year chunks)."""
    base_url = _cfg_value("EP_TENCENT_CN_KLINE", DEFAULT_TENCENT_CN_KLINE, cfg)
    norm = normalize_cn_symbol(symbol)
    start_ymd, end_ymd = _resolve_date_window(start_date, end_date)
    start_year = int(start_ymd[:4])
    end_year = int(end_ymd[:4])

    # Build descending 2-year windows (<= 640 trading days per request) so latest year fails fast
    chunks: list[tuple[int, int]] = []
    y_hi = end_year
    while y_hi >= start_year:
        y_lo = max(start_year, y_hi - 1)
        chunks.append((y_lo, y_hi))
        y_hi = y_lo - 1
    if max_chunks is not None and max_chunks > 0:
        chunks = chunks[:max_chunks]

    headers = {
        "User-Agent": _BROWSER_UA,
        "Referer": "https://gu.qq.com/",
        "Accept": "*/*",
    }
    all_rows: list[dict[str, Any]] = []
    sess = _direct_requests_session()
    try:
        for idx, (y_lo, y_hi) in enumerate(chunks):
            params = {
                "_var": "kline_dayqfq",
                "param": f"{norm},day,{y_lo}-01-01,{y_hi}-12-31,640,qfq",
                "r": "0.8205512681390605",
            }
            resp = sess.get(base_url, params=params, headers=headers, timeout=15.0)
            resp.raise_for_status()
            chunk_rows = parse_tencent_kline_payload(resp.text, norm)
            if idx == 0 and not chunk_rows:
                raise RuntimeError(f"腾讯证券未返回 {norm} ({y_lo}-{y_hi}) 有效日K与成交额")
            all_rows.extend(chunk_rows)
            if not chunk_rows:
                break
    finally:
        sess.close()

    df = _rows_to_dataframe(all_rows)
    if len(df) > 0:
        start_iso = _fmt_iso_date(start_ymd)
        end_iso = _fmt_iso_date(end_ymd)
        df = df[(df["date"] >= start_iso) & (df["date"] <= end_iso)].reset_index(drop=True)
    return df


def _is_em_throttle_error(err_msg: str) -> bool:
    low = err_msg.lower()
    return any(m in err_msg or m in low for m in _EM_THROTTLE_MARKERS)


# ── Unified Failover Router ────────────────────────────────────────────────────

def _fetch_from_fuyao(
    norm: str,
    *,
    start_date: str = "",
    end_date: str = "",
    cfg: dict[str, Any] | None = None,
) -> tuple[Any, bool]:
    """Fetch via 同花顺扶摇 API using a 1-shot 6-index batch prefetch for core A-share indices.

    Returns ``(df_or_none, already_queried_and_missing)``.
    """
    from ia_desktop.sources.fuyao import CORE_INDEX_SYMBOLS, DEFAULT_FUYAO_BASE, fetch_fuyao_index_batch_rows

    api_key = _cfg_value("FUYAO_API_KEY", "", cfg)
    if not api_key:
        return None, False
    base_url = _cfg_value("EP_FUYAO_BASE", DEFAULT_FUYAO_BASE, cfg).rstrip("/")
    win_key = (str(start_date or ""), str(end_date or ""))
    is_core = norm in CORE_INDEX_SYMBOLS

    if is_core:
        with _STATE_LOCK:
            if win_key in _FUYAO_BATCH_DONE:
                return None, True

    start_ymd, end_ymd = _resolve_date_window(start_date, end_date)
    targets: tuple[str, ...] | list[str] = CORE_INDEX_SYMBOLS if is_core else [norm]
    rows_map, eff_start, clamped = fetch_fuyao_index_batch_rows(
        targets,
        start_ymd=start_ymd,
        end_ymd=end_ymd,
        api_key=api_key,
        base_url=base_url,
    )

    valid_dfs: dict[str, Any] = {}
    cached_syms: list[str] = []
    ts_now = time.monotonic()
    for sym in targets:
        sym_rows = rows_map.get(sym) or []
        if not sym_rows:
            continue
        sym_df = _rows_to_dataframe(sym_rows)
        if _validate_index_df(sym_df, require_amount=(sym in ("sh000001", "sz399001"))):
            valid_dfs[sym] = sym_df
            cached_syms.append(sym)
            with _STATE_LOCK:
                _INDEX_DF_CACHE[(sym, win_key[0], win_key[1])] = (ts_now, sym_df)

    if is_core:
        with _STATE_LOCK:
            _FUYAO_BATCH_DONE.add(win_key)
        if clamped and cached_syms:
            _safe_print(
                f"  [cn-index-router] 同花顺扶摇 API 指数源端窗口上限为近5年，已自动截断起点至 {eff_start}"
            )
        if cached_syms:
            _safe_print(
                f"  [cn-index-router] 同花顺扶摇 API 1次批量拉取成功: "
                f"{len(cached_syms)}/{len(CORE_INDEX_SYMBOLS)} 只指数 ({', '.join(cached_syms)})"
            )
    elif clamped and norm in valid_dfs:
        _safe_print(f"  [cn-index-router] 同花顺扶摇 API 指数源端窗口上限为近5年，已自动截断起点至 {eff_start}")

    return valid_dfs.get(norm), False


def fetch_cn_index_daily(
    symbol: str,
    *,
    start_date: str = "",
    end_date: str = "",
    em_fn: Callable[..., Any] | None = None,
    cfg: dict[str, Any] | None = None,
    **extra_kwargs: Any,
) -> Any:
    """Fetch A-share index daily DataFrame via configured failover chain with cache & circuit breakers."""
    from ia_desktop.sources.fuyao import FuyaoApiError

    norm = normalize_cn_symbol(symbol)
    cache_key = (norm, str(start_date or ""), str(end_date or ""))
    now = time.monotonic()
    with _STATE_LOCK:
        cached = _INDEX_DF_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _INDEX_CACHE_TTL_SEC:
            df_cached = cached[1]
            return df_cached.copy() if hasattr(df_cached, "copy") else df_cached

    order = parse_source_order(cfg=cfg)
    require_amt = norm in ("sh000001", "sz399001")
    errors: list[str] = []

    for provider in order:
        with _STATE_LOCK:
            disabled_reason = _PROVIDER_DISABLED.get(provider)
        if disabled_reason:
            errors.append(f"{provider}(已熔断: {disabled_reason})")
            continue

        try:
            df = None
            if provider == "fuyao":
                if not _cfg_value("FUYAO_API_KEY", "", cfg):
                    continue
                df, batch_missed = _fetch_from_fuyao(norm, start_date=start_date, end_date=end_date, cfg=cfg)
                if batch_missed:
                    errors.append(f"fuyao: 批量结果未含 {norm} 或缺少成交额")
                    continue
            elif provider == "ifind":
                if not _cfg_value("THS_IFIND_REFRESH_TOKEN", "", cfg) and not _cfg_value("THS_IFIND_ACCESS_TOKEN", "", cfg):
                    continue
                df = fetch_from_ths_ifind(norm, start_date=start_date, end_date=end_date, cfg=cfg)
            elif provider == "ths":
                df = fetch_from_ths_public(norm, start_date=start_date, end_date=end_date, cfg=cfg)
            elif provider == "tx":
                df = fetch_from_tencent_cn(norm, start_date=start_date, end_date=end_date, cfg=cfg)
            elif provider == "em":
                if not callable(em_fn):
                    continue
                call_kw: dict[str, Any] = {"symbol": symbol}
                if start_date:
                    call_kw["start_date"] = start_date
                if end_date:
                    call_kw["end_date"] = end_date
                call_kw.update(extra_kwargs)
                df = em_fn(**call_kw)
            else:
                continue

            is_valid = _validate_index_df(df, require_amount=require_amt)
            if not is_valid and provider == "em" and df is not None and not hasattr(df, "columns"):
                is_valid = True

            if is_valid:
                with _STATE_LOCK:
                    _INDEX_DF_CACHE[cache_key] = (time.monotonic(), df)
                if provider not in ("em", "fuyao") and hasattr(df, "columns") and len(df) > 0:
                    last_d = str(df["date"].iloc[-1])[:10]
                    _safe_print(
                        f"  [cn-index-router] {norm} 已通过 {_PROVIDER_LABELS.get(provider, provider)}({provider}) 获取"
                        f" ({len(df)}行, 最新 {last_d})"
                    )
                return df.copy() if hasattr(df, "copy") else df
            errors.append(f"{provider}: 返回空或缺少成交额")
        except Exception as exc:
            err_s = str(exc)
            errors.append(f"{provider}: {err_s[:140]}")
            if provider == "fuyao" and isinstance(exc, FuyaoApiError):
                if exc.is_rate_limit:
                    with _STATE_LOCK:
                        _PROVIDER_DISABLED["fuyao"] = "429/4001频率超限"
                    _safe_print("  [cn-index-router] 同花顺扶摇 API 触发限流(429/4001)，已熔断避免重试并切往备选源")
                elif exc.is_auth_error:
                    with _STATE_LOCK:
                        _PROVIDER_DISABLED["fuyao"] = f"鉴权失败({exc.code})"
                    _safe_print(f"  [cn-index-router] 同花顺扶摇 API Key 无效/无权限(code={exc.code})，已熔断并切往备选源")
            elif provider == "em" and _is_em_throttle_error(err_s):
                with _STATE_LOCK:
                    _PROVIDER_DISABLED["em"] = "push2限流/断连"
                _safe_print("  [cn-index-router] 东财 push2 触发限流/断连，已熔断东财通道并切往备选源")
            elif provider == "ths" and ("403" in err_s or "Nginx forbidden" in err_s):
                with _STATE_LOCK:
                    _PROVIDER_DISABLED["ths"] = "403/IP限制"
                _safe_print("  [cn-index-router] 同花顺公开行情返回 403/IP限制，已熔断并切往下一备选源")
            elif provider == "ifind" and any(k in err_s for k in ("get_access_token", "-1301", "-1302", "-4210")):
                with _STATE_LOCK:
                    _PROVIDER_DISABLED["ifind"] = err_s[:60]
                _safe_print(f"  [cn-index-router] 同花顺 iFinD 异常({err_s[:60]})，自动回落至免费多源通道")

    raise RuntimeError(f"A股指数 {norm} 全部备选源均失败: {' | '.join(errors) or '无可用数据源'}")


# ── GUI Live Connectivity Testers ──────────────────────────────────────────────

def test_ths_ifind(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify 同花顺 iFinD HTTP API token exchange and live ``000001.SH`` query."""
    refresh_tok = _cfg_value("THS_IFIND_REFRESH_TOKEN", "", cfg)
    access_tok = _cfg_value("THS_IFIND_ACCESS_TOKEN", "", cfg)
    if not refresh_tok and not access_tok:
        return {
            "id": "ths_ifind",
            "ok": True,
            "status": 200,
            "message": "OK (可选付费/试用终端；未配 Token 时自动由同花顺免费公开行情 + 腾讯证券承接)",
        }
    t0 = time.monotonic()
    try:
        end_d = datetime.now().strftime("%Y%m%d")
        start_d = (datetime.now() - timedelta(days=15)).strftime("%Y%m%d")
        df = fetch_from_ths_ifind("sh000001", start_date=start_d, end_date=end_d, cfg=cfg)
        ms = int((time.monotonic() - t0) * 1000)
        if _validate_index_df(df, require_amount=True):
            last = df.iloc[-1]
            amt_bn = float(last["amount"]) / 1e8
            return {
                "id": "ths_ifind",
                "ok": True,
                "status": 200,
                "message": (
                    f"OK (200, {ms}ms) — 同花顺 iFinD HTTP API 连通正常 "
                    f"(上证 {float(last['close']):.2f} / 成交额 {amt_bn:.1f}亿 @ {last['date']})"
                ),
            }
        return {"id": "ths_ifind", "ok": False, "status": 500, "message": "同花顺 iFinD 返回空数据或缺少成交额字段"}
    except Exception as exc:
        return {"id": "ths_ifind", "ok": False, "status": 401, "message": f"同花顺 iFinD 测试失败: {exc}"}


def test_ths_public(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify 同花顺免费公开行情 ``d.10jqka.com.cn`` returns live ``zs_1A0001`` close + amount."""
    t0 = time.monotonic()
    try:
        df = fetch_from_ths_public("sh000001", max_years=1, cfg=cfg)
        ms = int((time.monotonic() - t0) * 1000)
        if _validate_index_df(df, require_amount=True):
            last = df.iloc[-1]
            amt_bn = float(last["amount"]) / 1e8
            return {
                "id": "ths_public",
                "ok": True,
                "status": 200,
                "message": (
                    f"OK (200, {ms}ms) — 同花顺公开行情可用 "
                    f"(上证 {float(last['close']):.2f} / 成交额 {amt_bn:.1f}亿 @ {last['date']})"
                ),
            }
        return {"id": "ths_public", "ok": False, "status": 500, "message": "同花顺公开行情返回空或缺少成交额"}
    except Exception as exc:
        return {"id": "ths_public", "ok": False, "status": 500, "message": f"同花顺公开行情测试失败: {exc}"}


def test_tencent_cn_index(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify 腾讯证券 ``newfqkline/get`` returns live ``sh000001`` close + amount."""
    t0 = time.monotonic()
    try:
        df = fetch_from_tencent_cn("sh000001", max_chunks=1, cfg=cfg)
        ms = int((time.monotonic() - t0) * 1000)
        if _validate_index_df(df, require_amount=True):
            last = df.iloc[-1]
            amt_bn = float(last["amount"]) / 1e8
            return {
                "id": "tencent_cn",
                "ok": True,
                "status": 200,
                "message": (
                    f"OK (200, {ms}ms) — 腾讯证券 A股日K可用 "
                    f"(上证 {float(last['close']):.2f} / 成交额 {amt_bn:.1f}亿 @ {last['date']})"
                ),
            }
        return {"id": "tencent_cn", "ok": False, "status": 500, "message": "腾讯证券返回空或缺少成交额"}
    except Exception as exc:
        return {"id": "tencent_cn", "ok": False, "status": 500, "message": f"腾讯证券测试失败: {exc}"}
