"""Compatibility facade for desktop data sources (implementation lives in ``ia_desktop``)."""
from __future__ import annotations

from ia_desktop.core import compat as _compat
from ia_desktop.core import config as _config
from ia_desktop.core.config import (
    BASE_DIR,
    CONFIG_FILE,
    DEFAULT_SOURCE_CONFIG,
    USER_DATA_DIR,
    _derive_yf_proxy,
    fred_csv_url as _fred_csv_url,
    get_endpoint as _endpoint,
    load_data_source_config,
    save_data_source_config,
)
from ia_desktop.core.facade import install_facade
from ia_desktop.net import transport as _transport
from ia_desktop.net.proxy import (
    COMMON_LOCAL_HTTP_PROXY_PORTS,
    COMMON_LOCAL_PROXY_PORTS,
    COMMON_LOCAL_SOCKS_PROXY_PORTS,
    is_loopback_host as _is_loopback_host,
    normalize_proxy_url as _normalize_proxy,
)
from ia_desktop.net.socks import (
    TransportConnError as _ConnError,
    decode_response_body as _decode_body,
    fetch_via_socks as _fetch_via_socks,
    socks4a_connect as _socks4a_connect,
    socks5_connect as _socks5_connect,
)
from ia_desktop.net.transport import (
    APP_UA,
    DEFAULT_UA,
    FALLBACK_UAS,
    _HOST_FAIL,
    _HOST_FAIL_TTL,
    _HOST_LOCKS,
    _HOST_MAX_CONCURRENCY,
    _HOST_ROUTE,
    _HOST_SEMAPHORES,
    _OPENER_CACHE,
    _PREFERRED_ROUTE,
    _RETRY_UA_CODES,
    _ROUTE_LOCK,
    _SSL_UNVERIFIED_CTX,
    _SSL_VERIFIED_CTX,
    _candidate_routes,
    _detect_local_proxies,
    _fetch_once,
    _get_host_semaphore,
    _get_opener,
    _http_get_text,
    _system_proxies,
    _try_route,
    active_proxy_for_subprocesses as _active_proxy_for_subprocesses,
    diagnose_network,
    probe_http as _probe_http,
    reset_network_routes as _reset_network_routes,
    route_for_host,
)
from ia_desktop.sources import cache as _cache
from ia_desktop.sources import central_banks as _central_banks
from ia_desktop.sources import runner as _runner
from ia_desktop.sources.analysis import (
    build_central_bank_analysis_report,
    build_live_transmission_chains,
)
from ia_desktop.sources.cache import (
    CB_CACHE_FILE,
    USER_CB_CACHE_FILE,
    _CB_LOCK,
    _CB_MEM_CACHE,
    fetch_all_central_banks,
    fetch_and_cache_central_banks,
    load_cached_central_banks,
    sync_central_banks_to_daily_channels,
)
from ia_desktop.sources.central_banks import (
    fetch_bis_all,
    fetch_boj_all,
    fetch_ecb_all,
    fetch_fed_all,
    fetch_hkma_all,
)
from ia_desktop.sources.parsers import (
    calc_delta as _calc_delta,
    compact_errors as _compact_errors,
    fetch_fred_batch as _fetch_fred_batch,
    make_metric_entry as _make_metric_entry,
    parse_fred_csv as _parse_fred_csv,
)
from ia_desktop.sources.registry import (
    CENTRAL_BANK_INDICATOR_CATALOG,
    COLLECTOR_GROUPS,
    get_registry_source_mapping,
    list_data_sources,
    load_metric_registry_summary,
)
from ia_desktop.sources.runner import (
    run_macro_update,
    run_macro_update_with_progress,
)
from ia_desktop.sources.endpoints import (
    ENDPOINT_CATALOG,
    ENDPOINT_GROUPS,
    list_all_endpoints,
    test_single_endpoint,
)
from ia_desktop.sources.tester import (
    test_all_data_sources,
    test_data_source,
)

_ensure_pyarrow_compat = _compat.patch_pyarrow_compat
_ensure_pyarrow_compat()

__all__ = [
    "APP_UA",
    "BASE_DIR",
    "CB_CACHE_FILE",
    "CENTRAL_BANK_INDICATOR_CATALOG",
    "COLLECTOR_GROUPS",
    "COMMON_LOCAL_HTTP_PROXY_PORTS",
    "COMMON_LOCAL_PROXY_PORTS",
    "COMMON_LOCAL_SOCKS_PROXY_PORTS",
    "CONFIG_FILE",
    "DEFAULT_SOURCE_CONFIG",
    "DEFAULT_UA",
    "ENDPOINT_CATALOG",
    "ENDPOINT_GROUPS",
    "FALLBACK_UAS",
    "USER_CB_CACHE_FILE",
    "USER_DATA_DIR",
    "build_central_bank_analysis_report",
    "build_live_transmission_chains",
    "diagnose_network",
    "fetch_all_central_banks",
    "fetch_and_cache_central_banks",
    "fetch_bis_all",
    "fetch_boj_all",
    "fetch_ecb_all",
    "fetch_fed_all",
    "fetch_hkma_all",
    "get_registry_source_mapping",
    "list_all_endpoints",
    "list_data_sources",
    "load_cached_central_banks",
    "load_data_source_config",
    "load_metric_registry_summary",
    "route_for_host",
    "run_macro_update",
    "run_macro_update_with_progress",
    "save_data_source_config",
    "sync_central_banks_to_daily_channels",
    "test_all_data_sources",
    "test_data_source",
    "test_single_endpoint",
]

install_facade(
    __name__,
    {
        "BASE_DIR": (_config, _cache),
        "USER_DATA_DIR": _config,
        "CONFIG_FILE": _config,
        "CB_CACHE_FILE": _cache,
        "USER_CB_CACHE_FILE": _cache,
        "_CB_MEM_CACHE": _cache,
        "_PREFERRED_ROUTE": _transport,
        "_HOST_ROUTE": _transport,
        "_HOST_FAIL": _transport,
        "_system_proxies": _transport,
        "_detect_local_proxies": _transport,
        "_normalize_proxy": _transport,
        "_candidate_routes": _transport,
        "_try_route": _transport,
        "_http_get_text": _transport,
        "diagnose_network": _transport,
        "fetch_hkma_all": (_cache, _central_banks),
        "fetch_boj_all": (_cache, _central_banks),
        "fetch_fed_all": (_cache, _central_banks),
        "fetch_ecb_all": (_cache, _central_banks),
        "fetch_bis_all": (_cache, _central_banks),
        "sync_central_banks_to_daily_channels": _cache,
        "load_cached_central_banks": _cache,
        "run_macro_update_with_progress": _runner,
    },
)
