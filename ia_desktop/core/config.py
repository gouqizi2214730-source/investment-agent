"""Unified data-source & runtime env configuration store with explicit-clear semantics and endpoint resolution."""
from __future__ import annotations

import os
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from ia_desktop.core import paths
from ia_desktop.core.storage import atomic_write_json, parse_env_file, read_json_file, write_env_file
from ia_desktop.sources.endpoints import ENDPOINT_DEFAULTS

BASE_DIR: Path = paths.BASE_DIR
ROOT_DIR: Path = paths.ROOT_DIR
USER_DATA_DIR: Path = paths.USER_DATA_DIR
CONFIG_FILE: Path = paths.DATA_SOURCES_CONFIG_FILE

DEFAULT_SOURCE_CONFIG: dict[str, Any] = {
    **ENDPOINT_DEFAULTS,
    "FRED_API_KEY": "",
    "FRED_BASE_URL": "https://api.stlouisfed.org/fred",
    "TUSHARE_TOKEN": "",
    "AKSHARE_ENABLED": "true",
    "YFINANCE_ENABLED": "true",
    "YF_PROXY": "",
    "YAHOO_PROXY": "",
    "GLOBAL_PROXY": "",
    "FINNHUB_API_KEY": "",
    "ALPHAVANTAGE_API_KEY": "",
    "HKMA_ENDPOINT": "https://api.hkma.gov.hk/public/market-data-and-statistics",
    "BOJ_ENDPOINT": "https://www.stat-search.boj.or.jp",
    "BOJ_ESTAT_ENDPOINT": "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
    "FED_ENDPOINT": "https://fred.stlouisfed.org/graph/fredgraph.csv",
    "ECB_EUROSTAT_ENDPOINT": "https://data-api.ecb.europa.eu/service/data",
    "EUROSTAT_BASE_URL": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_manr?geo=EA&coicop=CP00&lastTimePeriod=12",
    "BIS_ENDPOINT": "https://stats.bis.org/api/v1/data",
    "WORLDBANK_BASE_URL": "https://api.worldbank.org/v2/country/US;CN;JP/indicator/NY.GDP.MKTP.KD.ZG?format=json&per_page=15",
    "IMF_BASE_URL": "https://www.imf.org/external/datamapper/api/v1/NGDP_RPCH/USA/CHN/JPN/DEU/HKG",
    "CUSTOM_DATA_ENDPOINT": "",
    "CUSTOM_SOURCE_URL": "",
    "CUSTOM_DATA_API_KEY": "",
    "AUTO_REFRESH_MINUTES": 30,
}

# 允许用户显式清空的配置项 (默认值为空串的代理 / 密钥 / 自定义端点)
_CLEARABLE_KEYS: frozenset[str] = frozenset(k for k, v in DEFAULT_SOURCE_CONFIG.items() if v == "")
_PROXY_KEYS: tuple[str, ...] = ("GLOBAL_PROXY", "YF_PROXY", "YAHOO_PROXY")
_LLM_ENV_KEYS: tuple[str, ...] = ("MODEL_PROVIDER", "MODEL_BASE_URL", "MODEL_NAME", "MODEL_API_KEY", "MODEL_REASONING_EFFORT")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_KNOWN_DATA_SOURCE_HOSTS: frozenset[str] = frozenset(
    h
    for k, v in DEFAULT_SOURCE_CONFIG.items()
    if k not in _PROXY_KEYS
    and isinstance(v, str)
    and v.lower().startswith(("http://", "https://"))
    for h in ((urllib.parse.urlsplit(v).hostname or "").strip().lower(),)
    if h and h not in _LOOPBACK_HOSTS
)

_ON_CONFIG_SAVED_HOOKS: list[Callable[[], None]] = []


def is_misconfigured_proxy_url(raw: Any) -> bool:
    """Return True when a proxy field holds a known public data-source host (e.g. ``query1.finance.yahoo.com``)."""
    val = str(raw or "").strip()
    if not val:
        return False
    probe = val if "://" in val else f"http://{val}"
    try:
        parsed = urllib.parse.urlsplit(probe)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
    except ValueError:
        return False
    return bool(host and host in _KNOWN_DATA_SOURCE_HOSTS and port in (None, 80, 443))


def register_config_saved_hook(hook: Callable[[], None]) -> None:
    """Register a callback invoked after data-source config is saved (e.g. reset route caches)."""
    if hook not in _ON_CONFIG_SAVED_HOOKS:
        _ON_CONFIG_SAVED_HOOKS.append(hook)


def _derive_yf_proxy(cfg: dict[str, Any]) -> str:
    """YF_PROXY 为派生值: Yahoo 专用代理 > 全局代理 > 旧版手工配置的 YF_PROXY。
    不再反向回填到界面可见的 YAHOO_PROXY, 避免用户清空全局代理后旧代理仍残留在 Yahoo 字段中。"""
    for k in ("YAHOO_PROXY", "GLOBAL_PROXY"):
        v = str(cfg.get(k) or "").strip()
        if v:
            return v
    return str(cfg.get("YF_PROXY") or "").strip()


def _env_read_paths() -> list[Path]:
    # In PyInstaller 6 (--onedir), ROOT_DIR (_internal) may differ from BASE_DIR (exe dir).
    # Only include ROOT_DIR/.env when BASE_DIR hasn't been monkeypatched by unit tests.
    candidates = [BASE_DIR / ".env", USER_DATA_DIR / ".env"]
    if BASE_DIR == paths.BASE_DIR and ROOT_DIR != BASE_DIR:
        candidates.insert(0, ROOT_DIR / ".env")
    return paths.unique_paths(*candidates)


def _env_write_paths() -> list[Path]:
    candidates = [USER_DATA_DIR / ".env", BASE_DIR / ".env"]
    if BASE_DIR == paths.BASE_DIR and ROOT_DIR != BASE_DIR:
        candidates.append(ROOT_DIR / ".env")
    return paths.unique_paths(*candidates)


def load_data_source_config() -> dict[str, Any]:
    """Load merged data-source configuration from ``.env`` and ``data_sources_config.json``."""
    cfg = dict(DEFAULT_SOURCE_CONFIG)
    for env_path in _env_read_paths():
        for k, v in parse_env_file(env_path).items():
            if k in cfg and v:
                cfg[k] = v

    explicitly_cleared: set[str] = set()
    saved = read_json_file(CONFIG_FILE, default=None)
    if isinstance(saved, dict):
        for k, v in saved.items():
            if v not in (None, ""):
                cfg[k] = v
            elif k in _CLEARABLE_KEYS:
                cfg[k] = ""
                explicitly_cleared.add(k)

    # Upgrade legacy broken default URLs
    if str(cfg.get("IMF_BASE_URL", "")).startswith("https://dataservices.imf.org"):
        cfg["IMF_BASE_URL"] = DEFAULT_SOURCE_CONFIG["IMF_BASE_URL"]
    if str(cfg.get("EUROSTAT_BASE_URL", "")).rstrip("/").endswith("/statistics/1.0/data"):
        cfg["EUROSTAT_BASE_URL"] = DEFAULT_SOURCE_CONFIG["EUROSTAT_BASE_URL"]
    if "api.e-stat.go.jp" in str(cfg.get("BOJ_ESTAT_ENDPOINT", "")):
        cfg["BOJ_ESTAT_ENDPOINT"] = DEFAULT_SOURCE_CONFIG["BOJ_ESTAT_ENDPOINT"]
    for removed_key in ("EP_THS_IFIND_BASE", "THS_IFIND_REFRESH_TOKEN", "THS_IFIND_ACCESS_TOKEN"):
        cfg.pop(removed_key, None)
        os.environ.pop(removed_key, None)
    for pk in _PROXY_KEYS:
        if is_misconfigured_proxy_url(cfg.get(pk)) or is_misconfigured_proxy_url(os.environ.get(pk)):
            if is_misconfigured_proxy_url(cfg.get(pk)):
                cfg[pk] = ""
            explicitly_cleared.add(pk)

    raw_order = str(cfg.get("CN_INDEX_SOURCE_ORDER", "")).strip()
    order_parts = [p.strip().lower() for p in raw_order.replace(";", ",").split(",") if p.strip()]
    if order_parts in (
        ["ifind", "ths", "tx", "em"],
        ["fuyao", "ifind", "ths", "tx", "em"],
        ["fuyao", "ths", "tx", "em"],
    ):
        cfg["CN_INDEX_SOURCE_ORDER"] = DEFAULT_SOURCE_CONFIG["CN_INDEX_SOURCE_ORDER"]
    elif "ifind" in order_parts:
        cleaned_parts = [p for p in order_parts if p != "ifind"]
        cfg["CN_INDEX_SOURCE_ORDER"] = ",".join(cleaned_parts) if cleaned_parts else DEFAULT_SOURCE_CONFIG["CN_INDEX_SOURCE_ORDER"]

    cfg["YF_PROXY"] = _derive_yf_proxy(cfg)
    for k, v in cfg.items():
        if isinstance(v, str) and v:
            os.environ[k] = v
        elif k in explicitly_cleared:
            os.environ.pop(k, None)
    return cfg


def _merge_llm_env_for_dotenv(cfg: dict[str, Any]) -> dict[str, Any]:
    merged = dict(cfg)
    for k in _LLM_ENV_KEYS:
        val = os.environ.get(k, "").strip()
        if val:
            merged[k] = val
    return merged


def save_data_source_config(new_cfg: dict[str, Any]) -> dict[str, Any]:
    """Persist data-source configuration atomically to JSON and ``.env`` and sync ``os.environ``."""
    cfg = load_data_source_config()
    for k, v in new_cfg.items():
        if isinstance(v, str):
            cleaned = v.strip()
            if not cleaned and k in DEFAULT_SOURCE_CONFIG and k not in _CLEARABLE_KEYS:
                cfg[k] = DEFAULT_SOURCE_CONFIG[k]
            else:
                cfg[k] = cleaned
        else:
            cfg[k] = v
    if ("YAHOO_PROXY" in new_cfg or "GLOBAL_PROXY" in new_cfg) and "YF_PROXY" not in new_cfg:
        cfg["YF_PROXY"] = ""
    for pk in _PROXY_KEYS:
        if is_misconfigured_proxy_url(cfg.get(pk)):
            cfg[pk] = ""
    cfg["YF_PROXY"] = _derive_yf_proxy(cfg)
    if cfg.get("CUSTOM_SOURCE_URL"):
        cfg["CUSTOM_DATA_ENDPOINT"] = cfg["CUSTOM_SOURCE_URL"]
    elif "CUSTOM_SOURCE_URL" in new_cfg and "CUSTOM_DATA_ENDPOINT" not in new_cfg:
        cfg["CUSTOM_DATA_ENDPOINT"] = ""

    for hook in _ON_CONFIG_SAVED_HOOKS:
        try:
            hook()
        except Exception:
            pass

    atomic_write_json(CONFIG_FILE, cfg)
    dotenv_payload = _merge_llm_env_for_dotenv(cfg)
    for target in _env_write_paths():
        try:
            write_env_file(target, dotenv_payload)
        except Exception:
            pass

    for k, v in cfg.items():
        if isinstance(v, str):
            if v:
                os.environ[k] = v
            elif k in _CLEARABLE_KEYS or k in _PROXY_KEYS:
                os.environ.pop(k, None)
    return cfg


def sync_llm_env_vars(cfg: dict[str, Any]) -> None:
    """Export GUI-configured LLM credentials into ``os.environ`` & ``.env`` for upstream scripts (``report_generator.py``)."""
    mapping = {
        "MODEL_PROVIDER": str(cfg.get("provider") or "").strip(),
        "MODEL_BASE_URL": str(cfg.get("base_url") or "").strip(),
        "MODEL_NAME": str(cfg.get("model") or "").strip(),
        "MODEL_API_KEY": str(cfg.get("api_key") or "").strip(),
        "MODEL_REASONING_EFFORT": str(cfg.get("reasoning_effort") or "").strip(),
    }
    for k, v in mapping.items():
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)
    try:
        ds_cfg = load_data_source_config()
        dotenv_payload = _merge_llm_env_for_dotenv(ds_cfg)
        for target in _env_write_paths():
            try:
                write_env_file(target, dotenv_payload)
            except Exception:
                pass
    except Exception:
        pass


def get_endpoint(key: str) -> str:
    """Read a configured HTTP(S) endpoint from ``os.environ`` with safe fallback to defaults."""
    v = str(os.environ.get(key) or "").strip()
    if not v.lower().startswith(("http://", "https://")):
        v = str(DEFAULT_SOURCE_CONFIG.get(key) or "")
    return v.rstrip("/")


def fred_csv_url(series_id: str, cosd: str) -> str:
    """Build a FRED public CSV endpoint URL respecting custom ``FED_ENDPOINT``."""
    base = get_endpoint("FED_ENDPOINT")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}id={urllib.parse.quote(series_id)}&cosd={cosd}"
