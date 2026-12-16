"""Client and parsers for 同花顺金融数据 API (扶摇 Fuyao, ``https://fuyao.aicubes.cn``).

Follows the official ``llms-full.txt`` contract:
- Auth header: ``X-api-key: <FUYAO_API_KEY>`` (single key issued at ``/admin``).
- Envelope: ``{"code": 0, "message": "success", "request_id": "...", "data": {...}}``.
- Rate limit: HTTP 429 or ``code=4001`` (do NOT immediately retry).
- Timestamps: Unix milliseconds in ``Asia/Shanghai`` (UTC+8); index bars use local midnight.
- Units: ``volume`` in shares (股), ``turnover`` in CNY yuan (元).
- Index history window: rolling 5 calendar years from query date in ``Asia/Shanghai``;
  index endpoints do NOT accept an ``adjust`` parameter.
"""
from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_FUYAO_BASE: str = "https://fuyao.aicubes.cn"
SHANGHAI_TZ: timezone = timezone(timedelta(hours=8))
CORE_INDEX_SYMBOLS: tuple[str, ...] = (
    "sh000001",
    "sz399001",
    "sz399006",
    "sh000300",
    "sh000905",
    "sh000852",
)
MAX_BATCH_CODES: int = 10

_RATE_LIMIT_CODES: frozenset[str] = frozenset({"4001"})
_AUTH_FAIL_CODES: frozenset[str] = frozenset({"2001", "2003"})
_USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class FuyaoApiError(RuntimeError):
    """Typed error raised on non-zero Fuyao envelope code or HTTP 429 rate limit."""

    def __init__(self, message: str, *, code: str = "", http_status: int = 200) -> None:
        super().__init__(message)
        self.code = str(code)
        self.http_status = int(http_status)

    @property
    def is_rate_limit(self) -> bool:
        return self.http_status == 429 or self.code in _RATE_LIMIT_CODES

    @property
    def is_auth_error(self) -> bool:
        return self.http_status in (401, 403) or self.code in _AUTH_FAIL_CODES


def _cfg_value(key: str, default: str = "", cfg: dict[str, Any] | None = None) -> str:
    if cfg is not None and key in cfg:
        raw = cfg.get(key)
        val = "" if raw is None else str(raw).strip()
        return val if val else default
    env_val = os.environ.get(key, "").strip()
    return env_val if env_val else default


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s or s.lower() in ("--", "none", "null", "nan", "inf", "-inf"):
        return None
    try:
        out = float(s)
        return out if math.isfinite(out) else None
    except ValueError:
        return None


def _normalize_symbol(symbol: str) -> str:
    s = str(symbol or "").strip().lower()
    if not s:
        return ""
    if "." in s:
        code, market = s.split(".", 1)
        if market in ("sh", "sz", "bj", "ti", "csi"):
            return f"{market}{code}"
    if s.startswith(("sh", "sz", "bj", "ti", "csi")):
        return s
    if s.startswith("399"):
        return f"sz{s}"
    if s.startswith(("899", "83", "87", "88", "92")):
        return f"bj{s}"
    return f"sh{s}"


def _to_thscode(symbol: str) -> str:
    raw = str(symbol or "").strip().upper()
    if "." in raw:
        return raw
    norm = _normalize_symbol(symbol)
    for prefix, suffix in (("sh", "SH"), ("sz", "SZ"), ("bj", "BJ"), ("ti", "TI")):
        if norm.startswith(prefix):
            return f"{norm[len(prefix):]}.{suffix}"
    return f"{norm.upper()}.SH"


def clamp_fuyao_index_window(
    start_ymd: str,
    end_ymd: str,
    *,
    now_sh: datetime | None = None,
    safety_days: int = 2,
) -> tuple[int, int, str, str, bool]:
    """Clamp ``[start_ymd, end_ymd]`` into Fuyao's rolling 5-calendar-year index window (``Asia/Shanghai``).

    Returns ``(start_ms, end_ms, start_iso, end_iso, was_clamped)``.
    """
    if now_sh is None:
        ref = datetime.now(SHANGHAI_TZ)
    elif now_sh.tzinfo is None:
        ref = now_sh.replace(tzinfo=SHANGHAI_TZ)
    else:
        ref = now_sh.astimezone(SHANGHAI_TZ)

    try:
        min_dt = ref.replace(year=ref.year - 5, hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        # Feb 29 -> Mar 1 five years earlier so we stay strictly inside rolling 5-year bound
        min_dt = ref.replace(year=ref.year - 5, month=3, day=1, hour=0, minute=0, second=0, microsecond=0)
    safe_min = min_dt + timedelta(days=max(0, safety_days))

    end_clean = str(end_ymd or "").replace("-", "").strip()
    if len(end_clean) == 8 and end_clean.isdigit():
        end_dt = datetime(int(end_clean[:4]), int(end_clean[4:6]), int(end_clean[6:8]), 23, 59, 59, tzinfo=SHANGHAI_TZ)
        if end_dt.date() >= ref.date():
            end_dt = ref
    else:
        end_dt = ref

    start_clean = str(start_ymd or "").replace("-", "").strip()
    if len(start_clean) == 8 and start_clean.isdigit():
        start_dt = datetime(int(start_clean[:4]), int(start_clean[4:6]), int(start_clean[6:8]), 0, 0, 0, tzinfo=SHANGHAI_TZ)
    else:
        start_dt = safe_min

    clamped = False
    if start_dt < safe_min:
        start_dt = safe_min
        clamped = True
    if end_dt < start_dt:
        end_dt = start_dt

    start_ms = max(0, int(start_dt.timestamp() * 1000))
    end_ms = max(start_ms, int(end_dt.timestamp() * 1000))
    return start_ms, end_ms, start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"), clamped


def parse_fuyao_index_batch_response(
    payload: Any,
    *,
    http_status: int = 200,
) -> dict[str, list[dict[str, Any]]]:
    """Parse ``GET /api/a-share-index/prices/historical-batch`` into ``{norm_symbol: [bar_dict, ...]}``.

    Converts ``date_ms`` in ``Asia/Shanghai`` (UTC+8) and maps ``turnover`` directly to ``amount`` (CNY yuan).
    """
    if http_status == 429:
        raise FuyaoApiError("同花顺扶摇 API 触发限流 (HTTP 429)", code="4001", http_status=429)
    if not isinstance(payload, dict):
        raise FuyaoApiError(f"同花顺扶摇 API 返回非 JSON 对象 (HTTP {http_status})", code="5003", http_status=http_status)

    code = str(payload.get("code", -1))
    msg = str(payload.get("message") or "").strip()
    req_id = str(payload.get("request_id") or "").strip()
    if code != "0":
        suffix = f" [request_id={req_id}]" if req_id else ""
        raise FuyaoApiError(
            f"同花顺扶摇 API 错误 (code={code}): {msg or 'unknown'}{suffix}",
            code=code,
            http_status=http_status,
        )

    data = payload.get("data")
    groups = data.get("item") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return {}

    out: dict[str, list[dict[str, Any]]] = {}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        norm = _normalize_symbol(str(grp.get("thscode") or ""))
        if not norm:
            continue
        raw_bars = grp.get("item") or []
        rows: list[dict[str, Any]] = []
        if isinstance(raw_bars, list):
            for bar in raw_bars:
                if not isinstance(bar, dict):
                    continue
                ms_raw = bar.get("date_ms")
                c_v = _to_float(bar.get("close_price"))
                if ms_raw is None or c_v is None or c_v <= 0:
                    continue
                try:
                    d_iso = datetime.fromtimestamp(float(ms_raw) / 1000.0, SHANGHAI_TZ).strftime("%Y-%m-%d")
                except (ValueError, OSError, OverflowError):
                    continue
                o_v = _to_float(bar.get("open_price"))
                h_v = _to_float(bar.get("high_price"))
                l_v = _to_float(bar.get("low_price"))
                vol = _to_float(bar.get("volume"))
                amt = _to_float(bar.get("turnover"))
                rows.append({
                    "date": d_iso,
                    "open": o_v if o_v is not None else c_v,
                    "close": c_v,
                    "high": h_v if h_v is not None else c_v,
                    "low": l_v if l_v is not None else c_v,
                    "volume": vol if vol is not None else 0.0,
                    "amount": amt if amt is not None else 0.0,
                })
        out[norm] = rows
    return out


def fetch_fuyao_index_batch_rows(
    symbols: list[str] | tuple[str, ...],
    *,
    start_ymd: str,
    end_ymd: str,
    api_key: str,
    base_url: str = DEFAULT_FUYAO_BASE,
    timeout: float = 30.0,
) -> tuple[dict[str, list[dict[str, Any]]], str, bool]:
    """Fetch up to 10 A-share indices in one ``historical-batch`` HTTP GET call.

    Returns ``(rows_by_norm_symbol, effective_start_iso, was_clamped_to_5y)``.
    """
    import requests

    thscodes = list(dict.fromkeys(_to_thscode(s) for s in symbols if str(s or "").strip()))[:MAX_BATCH_CODES]
    if not thscodes:
        return {}, "", False

    url = f"{base_url.rstrip('/')}/api/a-share-index/prices/historical-batch"
    headers = {
        "X-api-key": api_key,
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }

    def _do_request(safety_days: int) -> tuple[dict[str, list[dict[str, Any]]], str, bool]:
        start_ms, end_ms, start_iso, _end_iso, clamped = clamp_fuyao_index_window(
            start_ymd, end_ymd, safety_days=safety_days
        )
        # Index endpoint rejects undeclared query params (e.g. adjust) with code=1002
        params = {
            "thscodes": ",".join(thscodes),
            "interval": "1d",
            "start": str(start_ms),
            "end": str(end_ms),
        }
        sess = requests.Session()
        sess.trust_env = False
        try:
            resp = sess.get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code == 429:
                raise FuyaoApiError("同花顺扶摇 API 触发限流 (HTTP 429)", code="4001", http_status=429)
            resp.raise_for_status()
            payload = resp.json()
            status = resp.status_code
        finally:
            sess.close()
        return parse_fuyao_index_batch_response(payload, http_status=status), start_iso, clamped

    try:
        return _do_request(safety_days=2)
    except FuyaoApiError as exc:
        # Handle modest client PC clock skew behind Beijing time once if clamped hit code=1003
        if exc.code == "1003":
            return _do_request(safety_days=14)
        raise


def test_fuyao(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify 同花顺扶摇 API connectivity with a 2-index batch query (``000001.SH,399001.SZ``)."""
    api_key = _cfg_value("FUYAO_API_KEY", "", cfg)
    if not api_key:
        return {
            "id": "fuyao",
            "ok": True,
            "status": 200,
            "message": "OK (可选官方通道；在 https://fuyao.aicubes.cn/admin 签发 API Key 填入后，1 次批量请求即可拉齐 6 大 A 股指数与成交额)",
        }
    base_url = _cfg_value("EP_FUYAO_BASE", DEFAULT_FUYAO_BASE, cfg).rstrip("/")
    now_sh = datetime.now(SHANGHAI_TZ)
    end_ymd = now_sh.strftime("%Y%m%d")
    start_ymd = (now_sh - timedelta(days=20)).strftime("%Y%m%d")
    t0 = time.monotonic()
    try:
        rows_map, _start_iso, _clamped = fetch_fuyao_index_batch_rows(
            ("sh000001", "sz399001"),
            start_ymd=start_ymd,
            end_ymd=end_ymd,
            api_key=api_key,
            base_url=base_url,
            timeout=15.0,
        )
        ms = int((time.monotonic() - t0) * 1000)
        sh_rows = sorted(rows_map.get("sh000001") or [], key=lambda r: r["date"])
        sz_rows = sorted(rows_map.get("sz399001") or [], key=lambda r: r["date"])
        if sh_rows and sz_rows and sh_rows[-1]["amount"] > 0 and sz_rows[-1]["amount"] > 0:
            sh_last, sz_last = sh_rows[-1], sz_rows[-1]
            sh_bn = sh_last["amount"] / 1e8
            sz_bn = sz_last["amount"] / 1e8
            return {
                "id": "fuyao",
                "ok": True,
                "status": 200,
                "message": (
                    f"OK (200, {ms}ms) — 同花顺扶摇 API 批量连通正常 "
                    f"(上证 {sh_last['close']:.2f} / 深成 {sz_last['close']:.2f} / "
                    f"成交额 {sh_bn + sz_bn:.1f}亿 [沪{sh_bn:.1f}+深{sz_bn:.1f}] @ {sh_last['date']})"
                ),
            }
        return {"id": "fuyao", "ok": False, "status": 500, "message": "同花顺扶摇 API 返回空数据或缺少成交额字段"}
    except FuyaoApiError as exc:
        if exc.is_auth_error:
            return {
                "id": "fuyao",
                "ok": False,
                "status": 401,
                "message": f"{exc}（请检查或在 https://fuyao.aicubes.cn/admin 重新签发 API Key）",
            }
        if exc.is_rate_limit:
            return {
                "id": "fuyao",
                "ok": False,
                "status": 429,
                "message": f"{exc}（请稍后重试，避免短时间连续并发请求）",
            }
        return {"id": "fuyao", "ok": False, "status": 500, "message": str(exc)}
    except Exception as exc:
        return {"id": "fuyao", "ok": False, "status": 500, "message": f"同花顺扶摇 API 测试失败: {exc}"}
