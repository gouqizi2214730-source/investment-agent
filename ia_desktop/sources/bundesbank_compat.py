"""Runtime bridge for retired ``api.bundesbank.de`` BBK01 URLs to official Bundesbank SDMX 2.1 API.

Deutsche Bundesbank retired the legacy ``https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146``
endpoint (causing ``RemoteDisconnected`` and ~50s retry delays in ``scripts/ea_market_collector.py``)
and migrated time series to ``https://api.statistiken.bundesbank.de/rest/data/{FLOW}/{KEY}``.

Invariants:
- Only maps verified 1-to-1 official Bundesbank series keys (never substitutes another country or tenor).
- Preserves upstream ``_bbk_meta_ok`` residual-maturity verification by forwarding the authentic
  ``BBK_TITLE`` returned by Bundesbank's SDMX payload (never synthesizes fake metadata titles).
- Converts network timeouts on ``api.statistiken.bundesbank.de`` into fast ``HTTPError(503)`` so
  upstream ``_http_get`` degrades cleanly in <=8s instead of spinning 3x60s retries.
"""
from __future__ import annotations

import email.message
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
from typing import Callable

DEFAULT_BBK_SDMX_BASE: str = "https://api.statistiken.bundesbank.de/rest/data"
_SDMX_CSV_ACCEPT: str = "application/vnd.sdmx.data+csv;version=1.0.0"
_BBK_TIMEOUT_SEC: float = 8.0
_CACHE_TTL_SEC: float = 300.0

_LEGACY_BBK_URL_RE = re.compile(
    r"^https?://api\.bundesbank\.de/timeseries/rest/data/BBK01/([A-Za-z0-9_]+)(?:\?(.*))?$",
    re.IGNORECASE,
)

# Official Bundesbank BBK01 -> BBSIS SDMX 2.1 series keys:
# - WU3146: ungewogene Umlaufsrenditen / Börsennotierte Bundeswertpapiere / RLZ von über 9 bis 10 Jahren / Tageswerte
# - WU3141 (BUND_2Y): Umlaufsrenditen / Anleihen der öffentlichen Hand / RLZ von über 1 bis 2 Jahren / Tageswerte
#   (S1311.B.A604 UMR.RD starts at 3-5Y R0305; S13.B.A.R0102 is Bundesbank's official 1-2Y public-sector bond
#   yield whose authentic unmodified BBK_TITLE satisfies upstream _bbk_meta_ok(1, 2))
BBK01_TO_SDMX_SERIES: dict[str, tuple[str, str]] = {
    "WU3146": ("BBSIS", "D.I.UMU.RD.EUR.S1311.B.A604.R0910.R.A.A._Z._Z.A"),
    "WU3141": ("BBSIS", "D.I.UMR.RD.EUR.S13.B.A.R0102.R.A.A._Z._Z.A"),
}

_LOCK = threading.RLock()
_SERIES_CACHE: dict[str, tuple[float, bytes, bytes]] = {}  # code -> (ts, csv_bytes, meta_json_bytes)


def reset_bundesbank_compat_cache() -> None:
    """Clear in-memory Bundesbank SDMX response cache (intended for unit tests)."""
    with _LOCK:
        _SERIES_CACHE.clear()


class _BytesHTTPResponse(io.BytesIO):
    """Minimal ``urllib`` response wrapper around pre-converted SDMX CSV or metadata JSON bytes."""

    def __init__(self, payload: bytes, url: str, content_type: str = "text/csv; charset=utf-8") -> None:
        super().__init__(payload)
        self.url = url
        self.status = 200
        self.code = 200
        hdrs = email.message.Message()
        hdrs["Content-Type"] = content_type
        hdrs["Content-Length"] = str(len(payload))
        self.headers = hdrs

    def getcode(self) -> int:
        return self.status

    def geturl(self) -> str:
        return self.url

    def info(self) -> email.message.Message:
        return self.headers


def match_legacy_bundesbank_url(url: str) -> tuple[str, str] | None:
    """Return ``(series_code_upper, requested_format)`` for a legacy ``api.bundesbank.de`` BBK01 URL, or ``None``."""
    m = _LEGACY_BBK_URL_RE.match(str(url or "").strip())
    if not m:
        return None
    code = m.group(1).upper()
    qs = urllib.parse.parse_qs(m.group(2) or "")
    fmt = (qs.get("format", ["csv"])[0] or "csv").strip().lower()
    return code, fmt


def build_bundesbank_sdmx_url(
    flow: str,
    series_key: str,
    *,
    last_n: int = 60,
    base_url: str | None = None,
) -> str:
    """Construct an official Bundesbank SDMX 2.1 data URL."""
    root = (base_url or os.environ.get("EP_BUNDESBANK_SDMX_BASE", "") or DEFAULT_BBK_SDMX_BASE).rstrip("/")
    return f"{root}/{flow}/{series_key}?lastNObservations={max(5, int(last_n))}"


def parse_bundesbank_sdmx_csv(raw_text: str, *, legacy_code: str = "") -> tuple[bytes, bytes]:
    """Convert Bundesbank SDMX-CSV 1.0 (``;``-delimited) into ``(upstream_csv_bytes, meta_json_bytes)``.

    Raises ``ValueError`` if required SDMX columns or valid numeric observations are missing.
    """
    cleaned = (raw_text or "").lstrip("\ufeff")
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError("bundesbank sdmx-csv empty response")
    delim = ";" if ";" in lines[0] else ","
    header = [c.strip().strip('"') for c in lines[0].split(delim)]
    try:
        i_t = header.index("TIME_PERIOD")
        i_v = header.index("OBS_VALUE")
    except ValueError as exc:
        raise ValueError(f"bundesbank sdmx-csv missing TIME_PERIOD/OBS_VALUE: {header[:8]}") from exc

    i_id = header.index("BBK_ID") if "BBK_ID" in header else -1
    i_title = header.index("BBK_TITLE") if "BBK_TITLE" in header else -1
    i_unit = header.index("BBK_UNIT") if "BBK_UNIT" in header else -1

    rows: list[tuple[str, str]] = []
    bbk_id = ""
    bbk_title = ""
    bbk_unit = ""
    need_max = max(i_t, i_v)

    for ln in lines[1:]:
        cells = [c.strip().strip('"') for c in ln.split(delim)]
        if len(cells) <= need_max:
            continue
        if not bbk_id and 0 <= i_id < len(cells) and cells[i_id]:
            bbk_id = cells[i_id]
        if not bbk_title and 0 <= i_title < len(cells) and cells[i_title]:
            bbk_title = cells[i_title]
        if not bbk_unit and 0 <= i_unit < len(cells) and cells[i_unit]:
            bbk_unit = cells[i_unit]

        t_str = cells[i_t]
        v_raw = cells[i_v].replace(",", ".")
        if not t_str or not v_raw or v_raw in (".", "-", "NaN", "nan"):
            continue
        try:
            v_num = float(v_raw)
        except ValueError:
            continue
        if not math.isfinite(v_num):
            continue
        rows.append((t_str, f"{v_num}"))

    if not rows:
        raise ValueError("bundesbank sdmx-csv has no valid numeric observations")

    rows.sort(key=lambda item: item[0])
    csv_out = "TIME_PERIOD,OBS_VALUE\n" + "\n".join(f"{t},{v}" for t, v in rows) + "\n"
    meta_doc = {
        "legacy_code": legacy_code,
        "id": bbk_id,
        "title": bbk_title,
        "unit": bbk_unit,
        "bridge": "bundesbank_sdmx_2_1",
    }
    return csv_out.encode("utf-8"), json.dumps(meta_doc, ensure_ascii=False).encode("utf-8")


def _default_sdmx_text_fetcher(sdmx_url: str) -> str:
    import requests
    from ia_desktop.net.proxy import ca_bundle_verify, requests_session_candidates

    headers = {
        "User-Agent": "Mozilla/5.0 InvestmentAgent/2.0",
        "Accept": _SDMX_CSV_ACCEPT,
        "Connection": "close",
    }
    last_exc: Exception | None = None
    for _label, trust_env, proxies in requests_session_candidates(sdmx_url, reload_global_proxy=True):
        sess = requests.Session()
        sess.trust_env = trust_env
        if not trust_env:
            sess.verify = ca_bundle_verify()
        try:
            resp = sess.get(sdmx_url, headers=headers, proxies=proxies, timeout=_BBK_TIMEOUT_SEC)
            resp.raise_for_status()
            return resp.content.decode("utf-8", errors="replace")
        except Exception as exc:
            last_exc = exc
        finally:
            sess.close()
    raise RuntimeError(f"bundesbank sdmx fetch failed: {last_exc}")


def open_legacy_bundesbank_url(
    url: str,
    *,
    fetcher: Callable[[str], str] | None = None,
) -> _BytesHTTPResponse | None:
    """Handle a legacy ``api.bundesbank.de`` BBK01 URL via ``api.statistiken.bundesbank.de``.

    Returns ``None`` if ``url`` is not a legacy Bundesbank BBK01 endpoint; raises a fast
    ``urllib.error.HTTPError`` (preventing 3x60s upstream retry stalls) if unmapped or unreachable.
    """
    matched = match_legacy_bundesbank_url(url)
    if matched is None:
        return None
    code, fmt = matched
    spec = BBK01_TO_SDMX_SERIES.get(code)
    if spec is None:
        raise urllib.error.HTTPError(
            url, 404, f"Unmapped legacy Bundesbank BBK01 series: {code}", email.message.Message(), None
        )

    now = time.monotonic()
    cached: tuple[bytes, bytes] | None = None
    if fetcher is None:
        with _LOCK:
            hit = _SERIES_CACHE.get(code)
            if hit and (now - hit[0]) < _CACHE_TTL_SEC:
                cached = (hit[1], hit[2])

    if cached is None:
        flow, key = spec
        sdmx_url = build_bundesbank_sdmx_url(flow, key)
        try:
            raw_text = (fetcher or _default_sdmx_text_fetcher)(sdmx_url)
            csv_bytes, meta_bytes = parse_bundesbank_sdmx_csv(raw_text, legacy_code=code)
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            raise urllib.error.HTTPError(
                url,
                503,
                f"Bundesbank SDMX 2.1 bridge failed ({type(exc).__name__}: {str(exc)[:120]})",
                email.message.Message(),
                None,
            ) from exc
        if fetcher is None:
            with _LOCK:
                _SERIES_CACHE[code] = (time.monotonic(), csv_bytes, meta_bytes)
        cached = (csv_bytes, meta_bytes)

    if fmt == "json":
        return _BytesHTTPResponse(cached[1], url, content_type="application/json; charset=utf-8")
    return _BytesHTTPResponse(cached[0], url, content_type="text/csv; charset=utf-8")
