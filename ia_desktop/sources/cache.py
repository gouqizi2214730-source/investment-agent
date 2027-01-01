"""Thread-safe in-memory & atomic disk cache for central bank data and daily channel sync."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ia_desktop.core import paths
from ia_desktop.core.storage import atomic_write_json, read_json_file
from ia_desktop.sources import central_banks

BASE_DIR: Path = paths.BASE_DIR
CB_CACHE_FILE: Path = paths.CB_CACHE_FILE
USER_CB_CACHE_FILE: Path = paths.USER_CB_CACHE_FILE

_CB_MEM_CACHE: dict[str, Any] | None = None
_CB_LOCK = threading.Lock()

# Hook references (synchronized via data_sources facade so tests patching fetch_*_all intercept seamlessly)
fetch_hkma_all = central_banks.fetch_hkma_all
fetch_boj_all = central_banks.fetch_boj_all
fetch_fed_all = central_banks.fetch_fed_all
fetch_ecb_all = central_banks.fetch_ecb_all
fetch_bis_all = central_banks.fetch_bis_all


def sync_central_banks_to_daily_channels(payload: dict[str, Any]) -> None:
    """Sync Japan JGB / BOJ policy rates into ``data/daily/japan_YYYYMMDD.json`` for upstream scripts."""
    try:
        target_dirs = [BASE_DIR / "data" / "daily"]
        if BASE_DIR == paths.BASE_DIR:
            eng_daily = paths.engine_data_daily_dir()
            if eng_daily not in target_dirs:
                target_dirs.insert(0, eng_daily)
        today_ymd = datetime.now().strftime("%Y%m%d")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw_metrics = payload.get("metrics_by_id") or payload.get("metrics") or {}
        if isinstance(raw_metrics, list):
            metrics = {m.get("id"): m for m in raw_metrics if isinstance(m, dict)}
        else:
            metrics = raw_metrics

        jgb2 = metrics.get("BOJ_JGB_2Y")
        jgb5 = metrics.get("BOJ_JGB_5Y")
        jgb10 = metrics.get("BOJ_JGB_10Y")
        boj_rate = metrics.get("BOJ_CALL_RATE")
        if not (jgb10 or boj_rate):
            return
        jp_data: dict[str, Any] = {}
        jp_obs: dict[str, str] = {}
        jp_series: dict[str, Any] = {}
        for key, m_item in [("JGB2Y", jgb2), ("JGB5Y", jgb5), ("JGB10Y", jgb10), ("JP_POLICY_RATE", boj_rate)]:
            if m_item and m_item.get("value") is not None:
                jp_data[key] = float(m_item["value"])
                jp_obs[key] = str(m_item.get("date", ""))
                s_dates = m_item.get("dates") or []
                s_vals = m_item.get("series") or []
                if s_dates and s_vals:
                    jp_series[key] = {"dates": s_dates, "values": s_vals}
        japan_doc = {
            "date": today_ymd,
            "_desktop_cb_seed": True,
            "data": jp_data,
            "observations": jp_obs,
            "series": jp_series,
            "fetched_at": now_iso,
            "alerts": [],
            "sources_status": {
                "MOF_JGBCME": {"status": "EXACT" if jgb10 else "READ_FAIL", "retrieved_at": now_iso},
                "FRED_POLICY": {"status": "EXACT" if boj_rate else "READ_FAIL", "retrieved_at": now_iso},
            },
        }
        for daily_dir in paths.unique_paths(*target_dirs):
            daily_dir.mkdir(parents=True, exist_ok=True)
            japan_file = daily_dir / f"japan_{today_ymd}.json"
            if not japan_file.is_file():
                atomic_write_json(japan_file, japan_doc)
    except Exception:
        pass


def load_cached_central_banks() -> dict[str, Any]:
    """Read cached central bank metrics from memory or disk (never triggers live network calls)."""
    global _CB_MEM_CACHE
    with _CB_LOCK:
        if _CB_MEM_CACHE is not None:
            return _CB_MEM_CACHE
    for cpath in (CB_CACHE_FILE, USER_CB_CACHE_FILE):
        cached = read_json_file(cpath, default=None)
        if isinstance(cached, dict) and cached.get("metrics"):
            m_raw = cached["metrics"]
            if isinstance(m_raw, dict):
                cached["metrics_by_id"] = m_raw
                cached["metrics"] = list(m_raw.values())
            elif isinstance(m_raw, list) and "metrics_by_id" not in cached:
                cached["metrics_by_id"] = {x.get("id"): x for x in m_raw if isinstance(x, dict)}
            with _CB_LOCK:
                _CB_MEM_CACHE = cached
            return cached
    return {}


def fetch_all_central_banks(force: bool = False) -> dict[str, Any]:
    """Fetch all 5 central banks concurrently, preserving previous cached values for any failed institution."""
    global _CB_MEM_CACHE
    with _CB_LOCK:
        if not force and _CB_MEM_CACHE is not None:
            return _CB_MEM_CACHE
        if not force:
            for cpath in (CB_CACHE_FILE, USER_CB_CACHE_FILE):
                cached = read_json_file(cpath, default=None)
                if isinstance(cached, dict) and len(cached.get("metrics") or []) >= 60:
                    _CB_MEM_CACHE = cached
                    return cached

    banks_out: dict[str, Any] = {}
    metrics_by_id: dict[str, dict[str, Any]] = {}
    tasks = {
        "hkma": fetch_hkma_all,
        "boj": fetch_boj_all,
        "fed": fetch_fed_all,
        "ecb": fetch_ecb_all,
        "bis": fetch_bis_all,
    }
    with ThreadPoolExecutor(max_workers=5) as pool:
        fut_map = {pool.submit(fn): bid for bid, fn in tasks.items()}
        for fut in as_completed(fut_map):
            bid = fut_map[fut]
            try:
                res = fut.result()
                m_dict = res.get("metrics") or {}
                m_list = list(m_dict.values()) if isinstance(m_dict, dict) else list(m_dict)
                banks_out[bid] = {**res, "metrics": m_list}
                for item in m_list:
                    if isinstance(item, dict) and item.get("id"):
                        metrics_by_id[item["id"]] = item
            except Exception as exc:
                banks_out[bid] = {"id": bid, "ok": False, "errors": [str(exc)], "metrics": []}

    # 实时拉取失败时不得用空结果覆盖已有的有效缓存: 失败机构/缺失指标沿用上次缓存并标记 stale
    try:
        previous = load_cached_central_banks() or {}
    except Exception:
        previous = {}
    prev_banks = previous.get("banks") or {}
    prev_updated = previous.get("updated_at", "")
    for bid in tasks:
        cur = banks_out.get(bid) or {"id": bid, "ok": False, "errors": [], "metrics": []}
        prev_bank = prev_banks.get(bid) or {}
        prev_metrics = [m for m in (prev_bank.get("metrics") or []) if isinstance(m, dict) and m.get("id")]
        if not cur.get("metrics") and prev_metrics:
            stale_list = [dict(m, stale=True, cached_at=m.get("cached_at") or prev_updated) for m in prev_metrics]
            banks_out[bid] = {**cur, "metrics": stale_list, "stale_from_cache": True, "cached_at": prev_updated}
    prev_by_id = previous.get("metrics_by_id") or {}
    for mid, item in prev_by_id.items():
        if mid not in metrics_by_id and isinstance(item, dict):
            metrics_by_id[mid] = dict(item, stale=True, cached_at=item.get("cached_at") or prev_updated)

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "banks": banks_out,
        "metrics": list(metrics_by_id.values()),
        "metrics_by_id": metrics_by_id,
    }
    with _CB_LOCK:
        _CB_MEM_CACHE = payload
    for target in (CB_CACHE_FILE, USER_CB_CACHE_FILE):
        try:
            atomic_write_json(target, payload)
        except Exception:
            pass
    sync_central_banks_to_daily_channels(payload)
    return payload


def fetch_and_cache_central_banks() -> dict[str, Any]:
    """Force-refresh all five central banks and update local disk caches."""
    return fetch_all_central_banks(force=True)
