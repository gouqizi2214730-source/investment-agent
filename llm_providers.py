"""Compatibility facade for LLM providers & local API server (implementation lives in ``ia_desktop.llm``)."""
from __future__ import annotations

from ia_desktop.core.facade import install_facade
from ia_desktop.llm import client as _client
from ia_desktop.llm import presets as _presets
from ia_desktop.llm.client import (
    _http_request,
    _http_stream,
    _session_candidates,
    chat_completion,
    list_remote_models,
    stream_chat_completion,
    test_connection,
)
from ia_desktop.llm.presets import (
    DEFAULT_CONFIG_PATH,
    PROVIDER_ALIASES,
    PROVIDER_PRESETS,
    ProviderPreset,
    ensure_resolved as _ensure_resolved,
    get_config_path,
    list_provider_presets,
    load_llm_config,
    normalize_base_url,
    normalize_provider_key,
    resolve_llm_config,
    save_llm_config,
)
from ia_desktop.llm.server import (
    make_api_handler,
    start_local_api_server,
)
from ia_desktop.net.http_client import (
    extract_error_detail as _extract_error_detail,
    needs_https_retry as _needs_https_retry,
    raise_for_status_with_detail as _raise_for_status_with_detail,
)
from ia_desktop.net.proxy import (
    ca_bundle_verify as _ca_bundle_verify,
    global_proxy_setting as _global_proxy_setting,
    is_local_url,
    normalize_proxy_url as _normalize_proxy_url,
)

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "PROVIDER_ALIASES",
    "PROVIDER_PRESETS",
    "ProviderPreset",
    "chat_completion",
    "get_config_path",
    "is_local_url",
    "list_provider_presets",
    "list_remote_models",
    "load_llm_config",
    "make_api_handler",
    "normalize_base_url",
    "normalize_provider_key",
    "resolve_llm_config",
    "save_llm_config",
    "start_local_api_server",
    "stream_chat_completion",
    "test_connection",
]

install_facade(
    __name__,
    {
        "DEFAULT_CONFIG_PATH": _presets,
        "_http_request": _client,
        "_http_stream": _client,
        "chat_completion": _client,
        "list_remote_models": _client,
    },
)
