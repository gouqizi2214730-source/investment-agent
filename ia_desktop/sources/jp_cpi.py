"""Official Statistics Bureau of Japan (stat.go.jp) Tokyo Ku-area CPI YoY loader.

Fetches the public, zero-key 2025-base monthly Tokyo Ku-area CPI CSV published by the
Statistics Bureau, Ministry of Internal Affairs and Communications of Japan:
``https://www.stat.go.jp/data/cpi/2025/csv/tmi2025aa.csv``

Computes official All-Items YoY (``(I_t / I_{t-12} - 1) * 100``, rounded to 1 decimal place),
matching the published Tokyo headline CPI (``総合`` / code ``0001``) to the exact tenth of a
percentage point without ever substituting national CPI.
"""
from __future__ import annotations

import csv
import io
import math
from datetime import datetime, timezone
from typing import Any, Callable

DEFAULT_STAT_JP_TOKYO_CPI_CSV: str = "https://www.stat.go.jp/data/cpi/2025/csv/tmi2025aa.csv"


def _decode_stat_jp_csv(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    for enc in ("cp932", "utf-8-sig", "utf-8", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp932", errors="replace")


def parse_stat_jp_tokyo_cpi_yoy(raw: bytes | str) -> list[tuple[str, float]]:
    """Parse ``tmi2025aa.csv`` and return sorted ``[("YYYY-MM-01", yoy_pct), ...]`` for All Items (``0001``)."""
    text = _decode_stat_jp_csv(raw)
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 7:
        return []

    target_col = -1
    for header_row in rows[:6]:
        for idx, cell in enumerate(header_row):
            val = (cell or "").strip()
            if val == "0001":
                target_col = idx
                break
        if target_col >= 0:
            break
    if target_col < 0:
        for header_row in rows[:4]:
            for idx, cell in enumerate(header_row):
                val = (cell or "").strip()
                if val in ("総合", "All items"):
                    target_col = idx
                    break
            if target_col >= 0:
                break
    if target_col < 0:
        return []

    idx_by_ym: dict[str, float] = {}
    for row in rows[1:]:
        if len(row) <= target_col:
            continue
        ym = (row[0] or "").strip()
        if len(ym) != 6 or not ym.isdigit():
            continue
        yr, mo = int(ym[:4]), int(ym[4:])
        if not (2000 <= yr <= 2100 and 1 <= mo <= 12):
            continue
        raw_v = (row[target_col] or "").strip()
        if not raw_v or raw_v in ("-", "…", "...", "x", "NaN"):
            continue
        try:
            fv = float(raw_v)
        except ValueError:
            continue
        if not math.isfinite(fv) or fv <= 0.0:
            continue
        idx_by_ym[ym] = fv

    yoy_pts: list[tuple[str, float]] = []
    for ym in sorted(idx_by_ym):
        prev_ym = f"{int(ym[:4]) - 1:04d}{ym[4:]}"
        prev_v = idx_by_ym.get(prev_ym)
        if prev_v is None or prev_v <= 0.0:
            continue
        yoy = round((idx_by_ym[ym] / prev_v - 1.0) * 100.0, 1)
        if -5.0 <= yoy <= 25.0:
            yoy_pts.append((f"{ym[:4]}-{ym[4:]}-01", yoy))
    return yoy_pts


def _default_fetch_bytes(url: str, timeout: float = 12.0) -> bytes:
    import requests
    from ia_desktop.net.proxy import ca_bundle_verify, requests_session_candidates

    headers = {
        "User-Agent": "Mozilla/5.0 InvestmentAgent/2.0",
        "Accept": "text/csv,text/plain,*/*",
        "Connection": "close",
    }
    last_exc: Exception | None = None
    for _label, trust_env, proxies in requests_session_candidates(url, reload_global_proxy=True):
        sess = requests.Session()
        sess.trust_env = trust_env
        if not trust_env:
            sess.verify = ca_bundle_verify()
        try:
            resp = sess.get(url, headers=headers, proxies=proxies, timeout=timeout)
            resp.raise_for_status()
            return resp.content
        except Exception as exc:
            last_exc = exc
        finally:
            sess.close()
    raise RuntimeError(f"stat.go.jp Tokyo CPI fetch failed: {last_exc}")


def resolve_tokyo_cpi_url(override_url: str | None = None) -> str:
    if override_url and override_url.strip():
        return override_url.strip()
    try:
        from ia_desktop.sources.endpoints import get_endpoint

        ep = get_endpoint("EP_STAT_JP_TOKYO_CPI_CSV")
        if ep:
            return ep
    except Exception:
        pass
    return DEFAULT_STAT_JP_TOKYO_CPI_CSV


def fetch_tokyo_cpi_yoy(
    *,
    url: str | None = None,
    timeout: float = 12.0,
    bytes_fetcher: Callable[[str], bytes] | None = None,
) -> tuple[list[tuple[str, float]], str]:
    """Fetch and parse official Tokyo Ku-area All-Items CPI YoY from ``stat.go.jp``."""
    target = resolve_tokyo_cpi_url(url)
    raw = bytes_fetcher(target) if bytes_fetcher is not None else _default_fetch_bytes(target, timeout=timeout)
    return parse_stat_jp_tokyo_cpi_yoy(raw), target


def enrich_jp_market_payload(
    payload: dict[str, Any],
    *,
    yoy_pts: list[tuple[str, float]] | None = None,
    source_url: str = "",
    timeout: float = 12.0,
    bytes_fetcher: Callable[[str], bytes] | None = None,
) -> bool:
    """Populate ``payload['inflation']['JP_CPI_TOKYO_YOY']`` in-place matching upstream ``jp_YYYYMMDD.json`` schema."""
    if not isinstance(payload, dict):
        return False
    existing_inf = payload.get("inflation")
    if isinstance(existing_inf, dict) and existing_inf.get("JP_CPI_TOKYO_YOY"):
        return False

    pts = yoy_pts
    eff_url = source_url
    if pts is None:
        pts, eff_url = fetch_tokyo_cpi_yoy(url=source_url or None, timeout=timeout, bytes_fetcher=bytes_fetcher)
    if not pts:
        return False

    eff_url = eff_url or resolve_tokyo_cpi_url()
    obs_date, latest_val = pts[-1]
    prev_val = pts[-2][1] if len(pts) >= 2 else None
    change = round(latest_val - prev_val, 4) if prev_val is not None else None
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    infl = payload.get("inflation")
    if not isinstance(infl, dict):
        infl = {}
        payload["inflation"] = infl
    infl["JP_CPI_TOKYO_YOY"] = {
        "value": latest_val,
        "unit": "percent",
        "date": obs_date,
        "prev_value": prev_val,
        "change": change,
        "change_period": "MoM",
        "freq": "Monthly",
    }

    observations = payload.get("observations")
    if isinstance(observations, dict):
        observations["JP_CPI_TOKYO_YOY"] = obs_date

    sources_status = payload.get("sources_status")
    if isinstance(sources_status, dict):
        sources_status["JP_CPI_TOKYO"] = {"status": "EXACT", "retrieved_at": now_iso}

    sources = payload.get("sources")
    if isinstance(sources, dict):
        sources["JP_CPI_TOKYO"] = {
            "url": eff_url,
            "note": "日本总务省统计局官方2025基准东京都区部CPI(tmi2025aa.csv)综合指数同比(含生鲜食品)",
        }

    alerts = payload.get("alerts")
    if isinstance(alerts, list):
        payload["alerts"] = [a for a in alerts if "JP_CPI_TOKYO_YOY诚实缺席" not in str(a)]

    return True
