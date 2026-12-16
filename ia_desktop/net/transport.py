"""Multi-route urllib HTTP GET transport with per-host route memory, semaphore throttling, UA rotation, and diagnostics."""
from __future__ import annotations

import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from ia_desktop.core.compat import create_ssl_contexts
from ia_desktop.core.config import (
    fred_csv_url,
    is_misconfigured_proxy_url,
    load_data_source_config,
    register_config_saved_hook,
)
from ia_desktop.net.proxy import (
    clear_local_proxy_cache,
    detect_local_proxies,
    is_loopback_host,
    normalize_proxy_url,
    system_proxies,
)
from ia_desktop.net.socks import TransportConnError, decode_response_body, fetch_via_socks

# 注意: 不得伪装为 Google 爬虫或浏览器 UA —— FRED / IMF 等站点前置的 Akamai / Cloudflare WAF
# 会对伪装 UA 直接 403、挂起或不回包断开连接。
# 同时 FRED (fredgraph.csv) 的 Akamai 边缘对非 curl/ 前缀 UA 会随机静默挂起超时,
# 因此主 UA 采用 "curl/8.5.0 InvestmentAgent/2.0" (保留诚实身份), Yahoo Finance 使用自识 UA 避免 429。
APP_UA: str = (
    "InvestmentAgent/2.0 (+https://github.com/gouqizi2214730-source/investment-agent) "
    f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}"
)
DEFAULT_UA: str = "curl/8.5.0 InvestmentAgent/2.0"
FALLBACK_UAS: tuple[str, ...] = (
    DEFAULT_UA,
    APP_UA,
    f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}",
)

_SSL_VERIFIED_CTX, _SSL_UNVERIFIED_CTX = create_ssl_contexts()

_ROUTE_LOCK = threading.Lock()
_HOST_LOCKS: dict[str, threading.Lock] = {}
_HOST_SEMAPHORES: dict[str, threading.Semaphore] = {}
_HOST_MAX_CONCURRENCY = 4
_HOST_ROUTE: dict[str, str] = {}
_HOST_FAIL: dict[str, tuple[float, str]] = {}
_HOST_FAIL_TTL = 20.0
_PREFERRED_ROUTE: str = ""
_OPENER_CACHE: dict[tuple[Any, ...], urllib.request.OpenerDirector] = {}
_RETRY_UA_CODES: tuple[int, ...] = (403, 429, 503)

# Compatibility hook aliases (may be monkeypatched via data_sources facade in unit tests)
_system_proxies = system_proxies
_detect_local_proxies = detect_local_proxies
_normalize_proxy = normalize_proxy_url
_ConnError = TransportConnError


def reset_network_routes() -> None:
    """Clear remembered per-host routes, failure cache, preferred route, and local proxy cache."""
    global _PREFERRED_ROUTE
    with _ROUTE_LOCK:
        _HOST_ROUTE.clear()
        _HOST_FAIL.clear()
        _PREFERRED_ROUTE = ""
    clear_local_proxy_cache()


register_config_saved_hook(reset_network_routes)


def _get_host_semaphore(host: str) -> threading.Semaphore:
    key = host.lower()
    with _ROUTE_LOCK:
        sem = _HOST_SEMAPHORES.get(key)
        if sem is None:
            sem = threading.Semaphore(_HOST_MAX_CONCURRENCY)
            _HOST_SEMAPHORES[key] = sem
        return sem


def candidate_routes(apply_preferred: bool = True) -> list[tuple[str, dict[str, str]]]:
    """Return prioritized ``[(route_label, proxies_dict)]`` where ``{}`` forces direct connection."""
    routes: list[tuple[str, dict[str, str]]] = []
    deferred_socks_alts: list[tuple[str, dict[str, str]]] = []
    seen: set[tuple[tuple[str, str], ...]] = set()

    def _push(target: list[tuple[str, dict[str, str]]], label: str, proxies: dict[str, str]) -> None:
        key = tuple(sorted(proxies.items()))
        if key in seen:
            return
        seen.add(key)
        target.append((label, proxies))

    def _add_proxy(base_label: str, raw_url: str, add_loopback_socks_alt: bool = False) -> None:
        p = _normalize_proxy(raw_url)
        if not p or is_misconfigured_proxy_url(p):
            return
        parsed = urllib.parse.urlsplit(p)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc
        if not netloc:
            return
        if scheme in ("socks", "socks4", "socks4a"):
            # Windows getproxies_registry() 会把 socks=127.0.0.1:端口 标成 socks4://,
            # 但现代代理客户端普遍跑 SOCKS5, 因此先试 socks5h:// 再试 socks4a://
            s5 = f"socks5h://{netloc}"
            s4 = f"socks4a://{netloc}"
            _push(routes, f"{base_label}(SOCKS5) {s5}", {"http": s5, "https": s5})
            _push(routes, f"{base_label}(SOCKS4a) {s4}", {"http": s4, "https": s4})
        elif scheme in ("socks5", "socks5h"):
            s5 = f"socks5h://{netloc}"
            _push(routes, f"{base_label} {s5}", {"http": s5, "https": s5})
        else:
            _push(routes, f"{base_label} {p}", {"http": p, "https": p})
            if add_loopback_socks_alt and is_loopback_host(parsed.hostname):
                s5 = f"socks5h://{netloc}"
                deferred_socks_alts.append((f"{base_label}(SOCKS5回退) {s5}", {"http": s5, "https": s5}))

    # 1) 用户显式配置的全局代理
    global_proxy = os.environ.get("GLOBAL_PROXY", "")
    if global_proxy.strip():
        _add_proxy("全局代理", global_proxy, add_loopback_socks_alt=True)

    # 2) 系统代理 (环境变量 / Windows 注册表)
    sys_px = _system_proxies()
    primary_sys = sys_px.get("https") or sys_px.get("http") or ""
    if primary_sys:
        _add_proxy("系统代理", primary_sys, add_loopback_socks_alt=True)
    for extra_key in ("socks", "all"):
        if sys_px.get(extra_key):
            _add_proxy("系统代理", sys_px[extra_key], add_loopback_socks_alt=False)

    # 3) 用户在表单/环境变量中填写的 YF_PROXY / YAHOO_PROXY
    for k in ("YF_PROXY", "YAHOO_PROXY"):
        val = os.environ.get(k, "")
        if val.strip():
            _add_proxy("已配置代理", val, add_loopback_socks_alt=True)

    # 4) 若上述本地 HTTP 代理端口实际为 SOCKS5 (常见于 Windows 未写 socks= 前缀), 先于直连尝试 SOCKS5
    for label, px in deferred_socks_alts:
        _push(routes, label, px)

    # 5) 显式直连 (绕过失效系统代理)
    _push(routes, "直连", {})

    # 6) 自动探测到的本机代理端口
    for p in _detect_local_proxies():
        _add_proxy("本地代理", p, add_loopback_socks_alt=False)

    if apply_preferred:
        with _ROUTE_LOCK:
            pref = _PREFERRED_ROUTE
        if pref:
            for idx, (lbl, _) in enumerate(routes):
                if lbl == pref and idx > 0:
                    routes.insert(0, routes.pop(idx))
                    break
    return routes


_candidate_routes = candidate_routes


def _get_opener(proxies: dict[str, str], verified: bool) -> urllib.request.OpenerDirector:
    key = (tuple(sorted(proxies.items())), verified)
    with _ROUTE_LOCK:
        op = _OPENER_CACHE.get(key)
        if op is None:
            ctx = _SSL_VERIFIED_CTX if verified else _SSL_UNVERIFIED_CTX
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler(proxies),
                urllib.request.HTTPSHandler(context=ctx),
            )
            _OPENER_CACHE[key] = op
    return op


def _fetch_once(url: str, headers: dict[str, str], timeout: float, proxies: dict[str, str]) -> tuple[int, str]:
    proxy_url = proxies.get("https") or proxies.get("http") or ""
    if proxy_url.lower().startswith("socks"):
        return fetch_via_socks(
            url,
            headers,
            timeout,
            proxy_url,
            ssl_verified_ctx=_SSL_VERIFIED_CTX,
            ssl_unverified_ctx=_SSL_UNVERIFIED_CTX,
        )

    last_exc: Exception | None = None
    for verified in (True, False):
        try:
            req = urllib.request.Request(url, headers=headers)
            with _get_opener(proxies, verified).open(req, timeout=timeout) as resp:
                return resp.status, decode_response_body(resp.read())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            if verified and ("SSL" in msg or "CERTIFICATE" in msg or "certificate" in msg):
                continue
            break
    raise TransportConnError(str(last_exc) if last_exc else "Request failed")


def try_route(
    url: str,
    base_headers: dict[str, str],
    timeout: float,
    proxies: dict[str, str],
    rotate_ua: bool,
) -> tuple[str, int, str]:
    """Attempt request on a single route, rotating UA on WAF-like 403/429/503 responses."""
    uas = FALLBACK_UAS if rotate_ua else (base_headers.get("User-Agent", DEFAULT_UA),)
    last: tuple[str, int, str] = ("conn", 0, "Request failed")
    for i, ua in enumerate(uas):
        hdrs = dict(base_headers, **{"User-Agent": ua})
        try:
            status, body = _fetch_once(url, hdrs, timeout, proxies)
            return "ok", status, body
        except urllib.error.HTTPError as exc:
            last = ("http", exc.code, f"HTTP {exc.code}: {exc.reason}")
            if exc.code not in _RETRY_UA_CODES:
                return last
            if exc.code == 429 and i + 1 < len(uas):
                time.sleep(0.5)
        except TransportConnError as exc:
            return "conn", 0, str(exc)
    return last


_try_route = try_route


def http_get_text(
    url: str,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
) -> tuple[bool, int, str, int]:
    """Fetch text over HTTP(S) with per-host route memory, semaphore limiting, and multi-route failover."""
    t0 = time.perf_counter()
    try:
        from ia_desktop.sources.endpoints import rewrite_endpoint_url

        url = rewrite_endpoint_url(url)
    except Exception:
        pass
    req_headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json, text/csv, text/plain, */*",
        "Connection": "close",
    }
    rotate_ua = not (headers and "User-Agent" in headers)
    if headers:
        req_headers.update(headers)
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    sem = _get_host_semaphore(host)

    def _elapsed() -> int:
        return int((time.perf_counter() - t0) * 1000)

    def _finish(kind: str, status: int, body: str) -> tuple[bool, int, str, int]:
        return kind == "ok", status, body, _elapsed()

    def _call_route(proxies: dict[str, str], req_timeout: float) -> tuple[str, int, str]:
        with sem:
            return _try_route(url, req_headers, req_timeout, proxies, rotate_ua)

    with _ROUTE_LOCK:
        fail = _HOST_FAIL.get(host)
        known = _HOST_ROUTE.get(host)
    if fail and time.time() - fail[0] < _HOST_FAIL_TTL:
        return False, 0, fail[1], _elapsed()

    routes = _candidate_routes()
    route_map = dict(routes)
    tried: set[str] = set()
    known_err = ""
    was_proven = False

    # 1) 已知可用线路: 并发受每主机信号量节流, 单次偶发超时/断连先在本线路重试 1 次
    if known and known in route_map:
        was_proven = True
        kind, status, body = _call_route(route_map[known], timeout)
        if kind == "conn":
            time.sleep(0.35)
            kind, status, body = _call_route(route_map[known], timeout)
        if kind != "conn":
            return _finish(kind, status, body)
        known_err = body
        tried.add(known)
        if not any(lbl != known for lbl, _ in routes):
            return False, 0, f"{known_err} [线路: {known}]", _elapsed()

    # 2) 线路探测 / 故障切换: 同主机仅单线程探测, 其余线程等待后复用已发现线路
    with _ROUTE_LOCK:
        hlock = _HOST_LOCKS.setdefault(host, threading.Lock())
    with hlock:
        with _ROUTE_LOCK:
            fail = _HOST_FAIL.get(host)
            cur_known = _HOST_ROUTE.get(host)
        if fail and time.time() - fail[0] < _HOST_FAIL_TTL:
            return False, 0, fail[1], _elapsed()
        if cur_known and cur_known not in tried and cur_known in route_map:
            chosen_after_wait = cur_known
        else:
            chosen_after_wait = ""

        if not chosen_after_wait:
            ordered = [lbl for lbl, _ in routes if lbl not in tried]
            attempts: list[str] = []
            last_err = known_err or "Request failed"
            single_route = len(routes) == 1
            for idx, label in enumerate(ordered):
                per_timeout = timeout if (single_route or idx == len(ordered) - 1) else min(timeout, 8.0)
                kind, status, body = _call_route(route_map[label], per_timeout)
                if kind == "conn" and single_route:
                    time.sleep(0.35)
                    kind, status, body = _call_route(route_map[label], per_timeout)
                if kind != "conn":
                    with _ROUTE_LOCK:
                        _HOST_ROUTE[host] = label
                        _HOST_FAIL.pop(host, None)
                    return _finish(kind, status, body)
                last_err = body
                attempts.append(label)
            tried_list = ([known] if known and known in tried else []) + attempts
            tried_desc = " → ".join(dict.fromkeys(tried_list))
            err = f"{last_err} [已尝试线路: {tried_desc or '无'}]"
            if not was_proven:
                with _ROUTE_LOCK:
                    _HOST_FAIL[host] = (time.time(), err)
            return False, 0, err, _elapsed()

    kind, status, body = _call_route(route_map[chosen_after_wait], timeout)
    if kind == "conn":
        time.sleep(0.35)
        kind, status, body = _call_route(route_map[chosen_after_wait], timeout)
    if kind != "conn":
        return _finish(kind, status, body)
    return False, 0, f"{body} [线路: {chosen_after_wait}]", _elapsed()


_http_get_text = http_get_text


def probe_http(url: str, timeout: float = 12.0, headers: dict[str, str] | None = None) -> tuple[bool, int, str]:
    """Quick connectivity probe returning ``(ok, status_code, formatted_message)``."""
    ok, code, text_or_err, ms = _http_get_text(url, timeout=timeout, headers=headers)
    if ok:
        return True, code, f"OK ({code}, {ms}ms)"
    return False, code, text_or_err


def route_for_host(host: str) -> str:
    """Return the remembered working route label for ``host`` (or empty string)."""
    with _ROUTE_LOCK:
        return _HOST_ROUTE.get(host.lower(), "")


def active_proxy_for_subprocesses() -> tuple[str | None, bool]:
    """Return ``(working_proxy_url_or_None, should_bypass_broken_system_proxy)`` for child scripts."""
    with _ROUTE_LOCK:
        pref = _PREFERRED_ROUTE or _HOST_ROUTE.get("fred.stlouisfed.org", "")
    if not pref:
        return None, False
    if pref == "直连":
        return None, bool(_system_proxies())
    parts = pref.split(" ", 1)
    if len(parts) == 2 and "://" in parts[1]:
        return parts[1].strip(), False
    return None, False


def diagnose_network(timeout: float = 12.0) -> dict[str, Any]:
    """Probe all candidate routes concurrently against FRED CSV, remember the best route, and report."""
    global _PREFERRED_ROUTE
    load_data_source_config()
    probe_url = fred_csv_url("DFF", datetime.now().replace(day=1).strftime("%Y-%m-%d"))
    routes = _candidate_routes(apply_preferred=False)
    hdrs = {"User-Agent": DEFAULT_UA, "Accept": "text/csv, */*", "Connection": "close"}

    def _probe(route: tuple[str, dict[str, str]]) -> tuple[str, str, int, str]:
        label, proxies = route
        t = time.perf_counter()
        kind, status, body = _try_route(probe_url, hdrs, timeout, proxies, True)
        return label, kind, int((time.perf_counter() - t) * 1000), (f"HTTP {status}" if kind != "conn" else body)

    results: list[tuple[str, str, int, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, len(routes))) as pool:
        for res in pool.map(_probe, routes):
            results.append(res)
    good = [r for r in results if r[1] == "ok"]
    parts = [
        f"{'✔' if k == 'ok' else '✖'} {lbl} ({ms}ms{'' if k == 'ok' else ', ' + info})"
        for lbl, k, ms, info in results
    ]
    if good:
        best = good[0][0]
        host = (urllib.parse.urlsplit(probe_url).hostname or "fred.stlouisfed.org").lower()
        with _ROUTE_LOCK:
            _PREFERRED_ROUTE = best
            _HOST_ROUTE[host] = best
            _HOST_FAIL.pop(host, None)
        msg = f"OK — 境外数据源可用线路: {best} | " + " ; ".join(parts)
        return {"id": "network", "ok": True, "status": 200, "message": msg, "routes": results}
    hint = (
        "所有线路均无法访问境外数据源。请确认代理客户端 (Clash/v2rayN 等) 已启动且节点可用，"
        "并在『全局网络代理』中填写其 HTTP 端口 (如 http://127.0.0.1:7890；SOCKS 端口请写 socks5://127.0.0.1:10808)，"
        "或关闭失效的系统代理后重试。"
    )
    return {"id": "network", "ok": False, "status": 0, "message": " ; ".join(parts) + " | " + hint, "routes": results}
