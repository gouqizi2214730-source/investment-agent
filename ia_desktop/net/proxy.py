"""Unified proxy normalization, local/LAN URL detection, CA bundle resolution, and local port probing."""
from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

# 国内常见本地代理客户端端口: HTTP/Mixed (Clash/Mihomo/v2rayN/Privoxy) 与 SOCKS5 (Clash/v2rayN/Shadowsocks)
COMMON_LOCAL_HTTP_PROXY_PORTS: tuple[int, ...] = (7890, 7897, 7899, 10809, 10811, 8889, 8118, 20171, 33210)
COMMON_LOCAL_SOCKS_PROXY_PORTS: tuple[int, ...] = (7891, 10808, 1080, 2080)
COMMON_LOCAL_PROXY_PORTS: tuple[int, ...] = COMMON_LOCAL_HTTP_PROXY_PORTS + COMMON_LOCAL_SOCKS_PROXY_PORTS

_PROXY_CACHE_LOCK = threading.Lock()
_LOCAL_PROXY_CACHE: tuple[float, list[str]] | None = None
_GLOBAL_PROXY_LOADED = False


def is_loopback_host(hostname: str | None) -> bool:
    """Return True if ``hostname`` refers to the local loopback interface."""
    return (hostname or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


def is_local_url(url: str) -> bool:
    """Return True if ``url`` targets loopback, private RFC1918 LAN, link-local, or ``.local`` host."""
    if not url:
        return False
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


def normalize_proxy_url(raw: Any, *, upgrade_socks5h: bool = False) -> str:
    """Normalize a proxy URL string.

    - Prepends ``http://`` if no scheme is given.
    - Converts loopback ``https://127.0.0.1:...`` to ``http://`` (local clients speak plain HTTP CONNECT).
    - Optionally upgrades ``socks5://`` to ``socks5h://`` for remote DNS resolution.
    """
    p = str(raw or "").strip()
    if not p:
        return ""
    if "://" not in p:
        p = "http://" + p
    p = p.rstrip("/")
    parsed = urllib.parse.urlsplit(p)
    scheme = parsed.scheme.lower()
    if scheme == "https" and is_loopback_host(parsed.hostname):
        p = "http://" + p[len("https://"):]
    elif upgrade_socks5h and scheme == "socks5":
        p = "socks5h://" + p[len("socks5://"):]
    return p


def ca_bundle_verify() -> str | bool:
    """Return custom CA bundle path when ``trust_env=False`` disables requests' env CA discovery."""
    for env_key in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        val = os.environ.get(env_key, "").strip()
        if val and os.path.exists(val):
            return val
    return True


def global_proxy_setting(*, reload_from_config: bool = False) -> str:
    """Read ``GLOBAL_PROXY`` from ``os.environ``, lazily hydrating from saved data-source config."""
    global _GLOBAL_PROXY_LOADED
    cur = os.environ.get("GLOBAL_PROXY", "").strip()
    if cur:
        return cur
    if reload_from_config or not _GLOBAL_PROXY_LOADED:
        _GLOBAL_PROXY_LOADED = True
        if "GLOBAL_PROXY" not in os.environ:
            try:
                from ia_desktop.core.config import load_data_source_config

                return str(load_data_source_config().get("GLOBAL_PROXY") or "").strip()
            except Exception:
                return ""
    return os.environ.get("GLOBAL_PROXY", "").strip()


def system_proxies() -> dict[str, str]:
    """Read OS/environment proxies via ``urllib.request.getproxies()`` (including Windows Registry)."""
    try:
        raw = urllib.request.getproxies()
    except Exception:
        return {}
    out: dict[str, str] = {}
    for k in ("http", "https", "socks", "all"):
        v = str(raw.get(k) or "").strip()
        if v:
            out[k] = v
    return out


def clear_local_proxy_cache() -> None:
    """Invalidate the cached local-proxy port probe result."""
    global _LOCAL_PROXY_CACHE
    with _PROXY_CACHE_LOCK:
        _LOCAL_PROXY_CACHE = None


def detect_local_proxies() -> list[str]:
    """Probe common localhost proxy ports via TCP connect (cached for 120s)."""
    global _LOCAL_PROXY_CACHE
    now = time.time()
    with _PROXY_CACHE_LOCK:
        if _LOCAL_PROXY_CACHE and now - _LOCAL_PROXY_CACHE[0] < 120:
            return list(_LOCAL_PROXY_CACHE[1])

    found: list[str] = []
    for port in COMMON_LOCAL_HTTP_PROXY_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                found.append(f"http://127.0.0.1:{port}")
        except OSError:
            continue
    for port in COMMON_LOCAL_SOCKS_PROXY_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                found.append(f"socks5h://127.0.0.1:{port}")
        except OSError:
            continue
    with _PROXY_CACHE_LOCK:
        _LOCAL_PROXY_CACHE = (now, found)
    return found


def requests_session_candidates(
    url: str,
    *,
    reload_global_proxy: bool = False,
) -> list[tuple[str, bool, dict[str, str] | None]]:
    """Return ordered ``[(label, trust_env, explicit_proxies)]`` routes for ``requests.Session``.

    - Local/LAN URLs always force direct connection (``trust_env=False``) to avoid Windows
      ``<local>`` proxy bypass gaps causing ``400 Invalid HTTP Request``.
    - Remote URLs try ``GLOBAL_PROXY`` (HTTP/HTTPS/SOCKS5h/SOCKS4a) → system proxy → direct.
    """
    if is_local_url(url):
        return [("本机直连", False, None)]
    candidates: list[tuple[str, bool, dict[str, str] | None]] = []
    gp = normalize_proxy_url(global_proxy_setting(reload_from_config=reload_global_proxy), upgrade_socks5h=True)
    if gp and gp.lower().startswith(("http://", "https://", "socks5h://", "socks4://", "socks4a://")):
        candidates.append(("全局代理", False, {"http": gp, "https": gp}))
    candidates.append(("系统代理", True, None))
    candidates.append(("直连", False, None))
    return candidates
