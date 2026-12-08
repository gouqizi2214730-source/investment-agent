from __future__ import annotations

import csv
import http.client
import io
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 1. Runtime Compatibility Guards (pyarrow stub & Windows SSL certificates)
# ---------------------------------------------------------------------------
def _ensure_pyarrow_compat() -> None:
    """Fix PyInstaller broken namespace stub: module 'pyarrow' has no attribute '__version__'."""
    try:
        pa = sys.modules.get("pyarrow")
        if pa is not None and not getattr(pa, "__version__", None):
            sys.modules["pyarrow"] = None
            return
        import pyarrow as _pa  # noqa: F401
        if not getattr(_pa, "__version__", None):
            sys.modules["pyarrow"] = None
    except Exception:
        sys.modules["pyarrow"] = None


_ensure_pyarrow_compat()


def _create_ssl_contexts() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Return (verified_or_certifi_ctx, unverified_fallback_ctx) for Windows SSL resilience."""
    unverified = ssl._create_unverified_context()
    try:
        import certifi
        verified = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        try:
            verified = ssl.create_default_context()
        except Exception:
            verified = unverified
    return verified, unverified


_SSL_VERIFIED_CTX, _SSL_UNVERIFIED_CTX = _create_ssl_contexts()


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _base_dir()
USER_DATA_DIR = Path.home() / ".investment_agent"
CONFIG_FILE = USER_DATA_DIR / "data_sources_config.json"
CB_CACHE_FILE = BASE_DIR / "data" / "central_banks_live.json"
USER_CB_CACHE_FILE = USER_DATA_DIR / "central_banks_live.json"

# 注意: 不得伪装为 Google 爬虫或浏览器 UA —— FRED / IMF 等站点前置的 Akamai / Cloudflare WAF
# 会对伪装 UA 直接 403、挂起或不回包断开连接。
# 同时 FRED (fredgraph.csv) 的 Akamai 边缘对非 curl/ 前缀 UA 会随机静默挂起超时 (见 scripts/japan_rate_collector.py)，
# 因此主 UA 采用 "curl/8.5.0 InvestmentAgent/2.0" (保留诚实身份)，Yahoo Finance 使用自识 UA 避免 429。
APP_UA = (
    "InvestmentAgent/2.0 (+https://github.com/gouqizi2214730-source/investment-agent) "
    f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}"
)
DEFAULT_UA = "curl/8.5.0 InvestmentAgent/2.0"
FALLBACK_UAS = (
    DEFAULT_UA,
    APP_UA,
    f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}",
)
# 国内常见本地代理客户端端口: HTTP/Mixed (Clash/Mihomo/v2rayN/Privoxy) 与 SOCKS5 (Clash/v2rayN/Shadowsocks)
COMMON_LOCAL_HTTP_PROXY_PORTS = (7890, 7897, 7899, 10809, 10811, 8889, 8118, 20171, 33210)
COMMON_LOCAL_SOCKS_PROXY_PORTS = (7891, 10808, 1080, 2080)
COMMON_LOCAL_PROXY_PORTS = COMMON_LOCAL_HTTP_PROXY_PORTS + COMMON_LOCAL_SOCKS_PROXY_PORTS

DEFAULT_SOURCE_CONFIG: dict[str, Any] = {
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

COLLECTOR_GROUPS: dict[str, dict[str, Any]] = {
    "all": {"label": "全部数据源 (五大央行全维度 + 全球/A股港股/美欧日宏观)"},
    "central_banks": {"label": "五大央行与国际组织实时全量数据 (HKMA/BOJ/Fed/ECB/BIS/IMF/Eurostat)"},
    "us_macro": {"label": "美国美联储与实体经济 (macro_collector + rate_expectations)"},
    "cn_hk": {"label": "中国A股/港股与香港金管局 (china_market_collector + HKMA)"},
    "jp_ea": {"label": "日本央行/财务省与欧洲央行/欧盟统计局 (japan + jp + ea)"},
    "global": {"label": "全球跨资产市场与 Shiller 估值 (global + shiller)"},
}

# 允许用户显式清空的配置项 (默认值为空串的代理 / 密钥 / 自定义端点)
_CLEARABLE_KEYS = frozenset(k for k, v in DEFAULT_SOURCE_CONFIG.items() if v == "")
_PROXY_KEYS = ("GLOBAL_PROXY", "YF_PROXY", "YAHOO_PROXY")

_CB_MEM_CACHE: dict[str, Any] | None = None
_CB_LOCK = threading.Lock()


def load_data_source_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_SOURCE_CONFIG)
    for env_path in (BASE_DIR / ".env", USER_DATA_DIR / ".env"):
        if env_path.is_file():
            try:
                for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k in cfg and v:
                        cfg[k] = v
            except Exception:
                pass
    explicitly_cleared: set[str] = set()
    if CONFIG_FILE.is_file():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if v not in (None, ""):
                        cfg[k] = v
                    elif k in _CLEARABLE_KEYS:
                        # 用户在界面中显式清空的代理/密钥: 以 data_sources_config.json 为准,
                        # 避免安装目录 .env (可能只读或残留旧值) 让已清空的失效代理"复活"
                        cfg[k] = ""
                        explicitly_cleared.add(k)
        except Exception:
            pass
    # Upgrade legacy broken default URLs
    if str(cfg.get("IMF_BASE_URL", "")).startswith("https://dataservices.imf.org"):
        cfg["IMF_BASE_URL"] = DEFAULT_SOURCE_CONFIG["IMF_BASE_URL"]
    if str(cfg.get("EUROSTAT_BASE_URL", "")).rstrip("/").endswith("/statistics/1.0/data"):
        cfg["EUROSTAT_BASE_URL"] = DEFAULT_SOURCE_CONFIG["EUROSTAT_BASE_URL"]
    if "api.e-stat.go.jp" in str(cfg.get("BOJ_ESTAT_ENDPOINT", "")):
        cfg["BOJ_ESTAT_ENDPOINT"] = DEFAULT_SOURCE_CONFIG["BOJ_ESTAT_ENDPOINT"]
    cfg["YF_PROXY"] = _derive_yf_proxy(cfg)
    for k, v in cfg.items():
        if isinstance(v, str) and v:
            os.environ[k] = v
        elif k in explicitly_cleared:
            # 已显式清空的代理/密钥同步从进程环境移除, 防止网络层继续使用失效配置
            os.environ.pop(k, None)
    return cfg


def _derive_yf_proxy(cfg: dict[str, Any]) -> str:
    """YF_PROXY 为派生值: Yahoo 专用代理 > 全局代理 > 旧版手工配置的 YF_PROXY。
    不再反向回填到界面可见的 YAHOO_PROXY, 避免用户清空全局代理后旧代理仍残留在 Yahoo 字段中。"""
    for k in ("YAHOO_PROXY", "GLOBAL_PROXY"):
        v = str(cfg.get(k) or "").strip()
        if v:
            return v
    return str(cfg.get("YF_PROXY") or "").strip()


def save_data_source_config(new_cfg: dict[str, Any]) -> dict[str, Any]:
    cfg = load_data_source_config()
    cfg.update(new_cfg)
    if ("YAHOO_PROXY" in new_cfg or "GLOBAL_PROXY" in new_cfg) and "YF_PROXY" not in new_cfg:
        cfg["YF_PROXY"] = ""
    cfg["YF_PROXY"] = _derive_yf_proxy(cfg)
    if cfg.get("CUSTOM_SOURCE_URL"):
        cfg["CUSTOM_DATA_ENDPOINT"] = cfg["CUSTOM_SOURCE_URL"]
    _reset_network_routes()
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    env_lines = [f"{k}={v}" for k, v in cfg.items() if isinstance(v, (str, int, float)) and str(v) != ""]
    for target in (USER_DATA_DIR / ".env", BASE_DIR / ".env"):
        try:
            target.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
        except Exception:
            pass
    for k, v in cfg.items():
        if isinstance(v, str):
            if v or k not in _PROXY_KEYS:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
    return cfg



def _endpoint(key: str) -> str:
    """读取用户在界面中配置的接口地址 (data_sources_config.json / .env → os.environ), 未配置则回退默认值。"""
    v = str(os.environ.get(key) or "").strip()
    if not v.lower().startswith(("http://", "https://")):
        v = str(DEFAULT_SOURCE_CONFIG.get(key) or "")
    return v.rstrip("/")


def _fred_csv_url(series_id: str, cosd: str) -> str:
    base = _endpoint("FED_ENDPOINT")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}id={urllib.parse.quote(series_id)}&cosd={cosd}"


# ---------------------------------------------------------------------------
# 1b. 网络线路层: 配置代理 / 系统代理 / SOCKS5 / 直连 / 本地代理端口 自动探测与按主机记忆
# ---------------------------------------------------------------------------
# 背景: 用户侧所有境外源统一报 "<urlopen error Remote end closed connection without response>"，
# 典型成因有四类:
#   (1) 伪装 Google 爬虫/浏览器 UA 被 FRED / IMF 前置 WAF 直接 403 或不回包断开;
#   (2) Windows 注册表系统代理配置了 SOCKS 端口 (如 v2rayN/Clash 的 socks=127.0.0.1:10808)，
#       Python urllib.request.getproxies_registry() 会将其改写为 socks4://，但 ProxyHandler 仍发
#       HTTP CONNECT，SOCKS 服务端立即断开导致 RemoteDisconnected;
#   (3) 系统代理 / HTTP(S)_PROXY 指向失效节点、或误写为 https://127.0.0.1:端口;
#   (4) 境外站点需要代理才能访问，而原先采集层未读取全局代理/本地代理端口，且并发过猛触发限流。
# 本层实现: 纯标准库 SOCKS5/SOCKS4a + HTTP 代理 + 直连多线路自动回退、按主机记忆线路与并发限流。
_ROUTE_LOCK = threading.Lock()
_HOST_LOCKS: dict[str, threading.Lock] = {}
_HOST_SEMAPHORES: dict[str, threading.Semaphore] = {}
_HOST_MAX_CONCURRENCY = 4
_HOST_ROUTE: dict[str, str] = {}
_HOST_FAIL: dict[str, tuple[float, str]] = {}
_HOST_FAIL_TTL = 20.0
_PREFERRED_ROUTE: str = ""
_LOCAL_PROXY_CACHE: tuple[float, list[str]] | None = None
_OPENER_CACHE: dict[tuple[Any, ...], urllib.request.OpenerDirector] = {}
_RETRY_UA_CODES = (403, 429, 503)


class _ConnError(Exception):
    """连接层失败 (未收到 HTTP 响应)，应重试或切换线路。"""


def _reset_network_routes() -> None:
    global _LOCAL_PROXY_CACHE, _PREFERRED_ROUTE
    with _ROUTE_LOCK:
        _HOST_ROUTE.clear()
        _HOST_FAIL.clear()
        _PREFERRED_ROUTE = ""
        _LOCAL_PROXY_CACHE = None


def _get_host_semaphore(host: str) -> threading.Semaphore:
    key = host.lower()
    with _ROUTE_LOCK:
        sem = _HOST_SEMAPHORES.get(key)
        if sem is None:
            sem = threading.Semaphore(_HOST_MAX_CONCURRENCY)
            _HOST_SEMAPHORES[key] = sem
        return sem


def _is_loopback_host(hostname: str | None) -> bool:
    return (hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _normalize_proxy(value: Any) -> str:
    p = str(value or "").strip()
    if not p:
        return ""
    if "://" not in p:
        p = "http://" + p
    p = p.rstrip("/")
    parsed = urllib.parse.urlsplit(p)
    # 本机代理客户端 (Clash/v2rayN/Privoxy) 本地监听为明文 HTTP CONNECT，而非 TLS-to-proxy
    if parsed.scheme.lower() == "https" and _is_loopback_host(parsed.hostname):
        p = "http://" + p[len("https://"):]
    return p


def _system_proxies() -> dict[str, str]:
    """读取 urllib 默认代理: HTTP(S)_PROXY/ALL_PROXY 环境变量，Windows 下还包括注册表系统代理。"""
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


def _detect_local_proxies() -> list[str]:
    """探测本机常见代理客户端端口 (仅 TCP 握手，不发包；区分 HTTP/Mixed 与 SOCKS5 端口)。"""
    global _LOCAL_PROXY_CACHE
    now = time.time()
    with _ROUTE_LOCK:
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
    with _ROUTE_LOCK:
        _LOCAL_PROXY_CACHE = (now, found)
    return found


def _candidate_routes(apply_preferred: bool = True) -> list[tuple[str, dict[str, str]]]:
    """按优先级返回 [(线路名, proxies_dict)]；{} 表示显式直连 (绕过系统代理)。"""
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
        if not p:
            return
        parsed = urllib.parse.urlsplit(p)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc
        if not netloc:
            return
        if scheme in ("socks", "socks4", "socks4a"):
            # Windows getproxies_registry() 会把 socks=127.0.0.1:端口 标成 socks4://，
            # 但现代代理客户端普遍跑 SOCKS5，因此先试 socks5h:// 再试 socks4a://
            s5 = f"socks5h://{netloc}"
            s4 = f"socks4a://{netloc}"
            _push(routes, f"{base_label}(SOCKS5) {s5}", {"http": s5, "https": s5})
            _push(routes, f"{base_label}(SOCKS4a) {s4}", {"http": s4, "https": s4})
        elif scheme in ("socks5", "socks5h"):
            s5 = f"socks5h://{netloc}"
            _push(routes, f"{base_label} {s5}", {"http": s5, "https": s5})
        else:
            _push(routes, f"{base_label} {p}", {"http": p, "https": p})
            if add_loopback_socks_alt and _is_loopback_host(parsed.hostname):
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

    # 4) 若上述本地 HTTP 代理端口实际为 SOCKS5 (常见于 Windows 未写 socks= 前缀)，先于直连尝试 SOCKS5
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


def _decode_body(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("shift_jis", errors="replace")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("SOCKS proxy closed connection without response")
        buf.extend(chunk)
    return bytes(buf)


def _socks5_connect(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    timeout: float,
    username: str | None = None,
    password: str | None = None,
) -> socket.socket:
    """纯标准库 RFC 1928 SOCKS5 连接 (ATYP=DOMAINNAME 远程解析，免 PySocks 依赖)。"""
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        methods = b"\x00\x02" if username is not None else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        ver, method = _recv_exact(sock, 2)
        if ver != 5 or method == 0xFF:
            raise ConnectionError(f"SOCKS5 handshake rejected (ver={ver}, method={method})")
        if method == 0x02:
            u = (username or "").encode("utf-8")
            p = (password or "").encode("utf-8")
            sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
            aver, astatus = _recv_exact(sock, 2)
            if aver != 1 or astatus != 0:
                raise ConnectionError("SOCKS5 authentication failed")
        host_bytes = target_host.encode("idna")
        if len(host_bytes) > 255:
            raise ConnectionError("Target host name too long for SOCKS5")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", target_port))
        rver, rep, _rsv, atyp = _recv_exact(sock, 4)
        if rver != 5 or rep != 0:
            raise ConnectionError(f"SOCKS5 connect failed (reply={rep})")
        if atyp == 1:
            _recv_exact(sock, 6)
        elif atyp == 3:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen + 2)
        elif atyp == 4:
            _recv_exact(sock, 18)
        else:
            raise ConnectionError(f"SOCKS5 unknown ATYP={atyp}")
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


def _socks4a_connect(
    proxy_host: str, proxy_port: int, target_host: str, target_port: int, timeout: float
) -> socket.socket:
    """纯标准库 SOCKS4a 连接 (远程域名解析)。"""
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        req = (
            b"\x04\x01"
            + struct.pack("!H", target_port)
            + b"\x00\x00\x00\x01\x00"
            + target_host.encode("idna")
            + b"\x00"
        )
        sock.sendall(req)
        resp = _recv_exact(sock, 8)
        if resp[1] != 0x5A:
            raise ConnectionError(f"SOCKS4a connect failed (code={resp[1]})")
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


def _fetch_via_socks(url: str, headers: dict[str, str], timeout: float, proxy_url: str) -> tuple[int, str]:
    """经由纯标准库 SOCKS5 / SOCKS4a 代理完成 HTTP(S) GET (含重定向与 SSL 回退)。"""
    pp = urllib.parse.urlsplit(proxy_url)
    proxy_host = pp.hostname
    proxy_port = pp.port or 1080
    if not proxy_host:
        raise _ConnError(f"Invalid SOCKS proxy URL: {proxy_url}")
    proxy_scheme = pp.scheme.lower()
    username = urllib.parse.unquote(pp.username) if pp.username is not None else None
    password = urllib.parse.unquote(pp.password) if pp.password is not None else None

    cur_url = url
    for _redirect in range(6):
        tp = urllib.parse.urlsplit(cur_url)
        target_scheme = tp.scheme.lower()
        target_host = tp.hostname
        if not target_host or target_scheme not in ("http", "https"):
            raise _ConnError(f"Unsupported URL for SOCKS proxy: {cur_url}")
        default_port = 443 if target_scheme == "https" else 80
        target_port = tp.port or default_port
        path = tp.path or "/"
        if tp.query:
            path = f"{path}?{tp.query}"
        host_hdr = target_host if target_port == default_port else f"{target_host}:{target_port}"
        req_hdrs = {k: v for k, v in headers.items() if k.lower() != "host"}
        req_hdrs["Host"] = host_hdr
        req_hdrs.setdefault("Connection", "close")

        status = 0
        reason = ""
        resp_headers: Any = None
        raw = b""
        last_exc: Exception | None = None
        for verified in (True, False):
            sock: socket.socket | None = None
            try:
                if proxy_scheme.startswith("socks4"):
                    sock = _socks4a_connect(proxy_host, proxy_port, target_host, target_port, timeout)
                else:
                    sock = _socks5_connect(
                        proxy_host, proxy_port, target_host, target_port, timeout, username, password
                    )
                if target_scheme == "https":
                    ctx = _SSL_VERIFIED_CTX if verified else _SSL_UNVERIFIED_CTX
                    sock = ctx.wrap_socket(sock, server_hostname=target_host)
                conn = http.client.HTTPConnection(target_host, target_port, timeout=timeout)
                conn.sock = sock
                try:
                    conn.request("GET", path, headers=req_hdrs)
                    resp = conn.getresponse()
                    status = resp.status
                    reason = resp.reason or ""
                    resp_headers = resp.headers
                    raw = resp.read()
                finally:
                    conn.close()
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                msg = str(exc)
                if target_scheme == "https" and verified and ("SSL" in msg or "CERTIFICATE" in msg or "certificate" in msg):
                    continue
                break
        if last_exc is not None:
            raise _ConnError(str(last_exc)) from last_exc
        if status in (301, 302, 303, 307, 308) and resp_headers is not None:
            loc = resp_headers.get("Location")
            if loc:
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
        if status >= 400:
            raise urllib.error.HTTPError(cur_url, status, reason, resp_headers, None)
        return status, _decode_body(raw)
    raise _ConnError("Too many redirects")


def _fetch_once(url: str, headers: dict[str, str], timeout: float, proxies: dict[str, str]) -> tuple[int, str]:
    """单次请求。返回 (status, body)；HTTP 错误抛 HTTPError；连接层错误抛 _ConnError。"""
    proxy_url = proxies.get("https") or proxies.get("http") or ""
    if proxy_url.lower().startswith("socks"):
        return _fetch_via_socks(url, headers, timeout, proxy_url)

    last_exc: Exception | None = None
    for verified in (True, False):
        try:
            req = urllib.request.Request(url, headers=headers)
            with _get_opener(proxies, verified).open(req, timeout=timeout) as resp:
                return resp.status, _decode_body(resp.read())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            if verified and ("SSL" in msg or "CERTIFICATE" in msg or "certificate" in msg):
                continue
            break
    raise _ConnError(str(last_exc) if last_exc else "Request failed")


def _try_route(
    url: str, base_headers: dict[str, str], timeout: float, proxies: dict[str, str], rotate_ua: bool
) -> tuple[str, int, str]:
    """在指定线路上请求，WAF 类 403/429/503 时轮换 UA。返回 (kind, status, body_or_err)，kind∈ok/http/conn。"""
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
        except _ConnError as exc:
            return "conn", 0, str(exc)
    return last


def _http_get_text(url: str, timeout: float = 15.0, headers: dict[str, str] | None = None) -> tuple[bool, int, str, int]:
    t0 = time.perf_counter()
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

    # 1) 已知可用线路: 并发受每主机信号量节流，单次偶发超时/断连先在本线路重试 1 次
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
        # 若没有其他备选线路，直接返回本次真实报错，不得把已验证可达的主机拉黑
        if not any(lbl != known for lbl, _ in routes):
            return False, 0, f"{known_err} [线路: {known}]", _elapsed()

    # 2) 线路探测 / 故障切换: 同主机仅单线程探测，其余线程等待后复用已发现线路
    with _ROUTE_LOCK:
        hlock = _HOST_LOCKS.setdefault(host, threading.Lock())
    with hlock:
        with _ROUTE_LOCK:
            fail = _HOST_FAIL.get(host)
            cur_known = _HOST_ROUTE.get(host)
        if fail and time.time() - fail[0] < _HOST_FAIL_TTL:
            return False, 0, fail[1], _elapsed()
        if cur_known and cur_known not in tried and cur_known in route_map:
            # 等待锁期间已有其他线程探出可用线路，释放锁后走常规路径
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

    # 等待锁期间已有其他线程探出可用线路
    kind, status, body = _call_route(route_map[chosen_after_wait], timeout)
    if kind == "conn":
        time.sleep(0.35)
        kind, status, body = _call_route(route_map[chosen_after_wait], timeout)
    if kind != "conn":
        return _finish(kind, status, body)
    return False, 0, f"{body} [线路: {chosen_after_wait}]", _elapsed()


def _probe_http(url: str, timeout: float = 12.0, headers: dict[str, str] | None = None) -> tuple[bool, int, str]:
    ok, code, text_or_err, ms = _http_get_text(url, timeout=timeout, headers=headers)
    if ok:
        return True, code, f"OK ({code}, {ms}ms)"
    return False, code, text_or_err


def _compact_errors(errors: list[str], limit: int = 4) -> str:
    """把 "序列ID: 错误" 列表按相同错误归并，避免几十条重复的 urlopen error 刷屏。"""
    groups: dict[str, list[str]] = {}
    for e in errors:
        name, sep, msg = str(e).partition(": ")
        if not sep:
            name, msg = "", str(e)
        groups.setdefault(msg, []).append(name)
    parts: list[str] = []
    for msg, names in groups.items():
        names = [n for n in names if n]
        if len(names) > limit:
            label = f"{', '.join(names[:limit])} 等 {len(names)} 项"
        else:
            label = ", ".join(names)
        parts.append(f"{label}: {msg}" if label else msg)
    return "; ".join(parts)


def route_for_host(host: str) -> str:
    with _ROUTE_LOCK:
        return _HOST_ROUTE.get(host.lower(), "")


def _active_proxy_for_subprocesses() -> tuple[str | None, bool]:
    """返回 (发现的可用代理URL或None, 是否需要绕过失效系统代理)。"""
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


def diagnose_network(timeout: float = 7.0) -> dict[str, Any]:
    """逐条线路探测境外数据源 (FRED 公开 CSV) 可达性，记忆全局优先线路并给出修复建议。"""
    global _PREFERRED_ROUTE
    load_data_source_config()
    probe_url = _fred_csv_url("DFF", datetime.now().replace(day=1).strftime("%Y-%m-%d"))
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
    parts = [f"{'✔' if k == 'ok' else '✖'} {lbl} ({ms}ms{'' if k == 'ok' else ', ' + info})" for lbl, k, ms, info in results]
    if good:
        best = good[0][0]
        host = "fred.stlouisfed.org"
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


def _parse_fred_csv(csv_text: str, max_points: int = 120) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for line in csv_text.splitlines()[1:]:
        parts = line.strip().split(",")
        if len(parts) >= 2 and parts[1] not in ("", "."):
            try:
                out.append((parts[0].strip(), float(parts[1].strip())))
            except ValueError:
                pass
    return out[-max_points:] if max_points else out


def _calc_delta(series: list[tuple[str, float]]) -> tuple[float | None, float | None]:
    if not series:
        return None, None
    latest = series[-1][1]
    prev = series[-2][1] if len(series) >= 2 else latest
    return latest, round(latest - prev, 4)


def _make_metric_entry(
    mid: str,
    region: str,
    bank: str,
    category: str,
    label: str,
    unit: str,
    pts: list[tuple[str, float]],
) -> dict[str, Any]:
    val, chg = _calc_delta(pts)
    return {
        "id": mid,
        "region": region,
        "bank": bank,
        "category": category,
        "name": label,
        "label": label,
        "unit": unit,
        "value": val,
        "change": chg,
        "date": pts[-1][0],
        "status": "PASS",
        "series": [float(v) for _, v in pts],
        "dates": [str(d) for d, _ in pts],
        "points": [{"date": str(d), "value": float(v)} for d, v in pts],
    }


def _fetch_fred_batch(
    series_defs: list[tuple[str, str, str, str, str]],
    region: str,
    bank_name: str,
    timeout: float = 14.0,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    def _one(defn: tuple[str, str, str, str, str]) -> tuple[str, dict[str, Any] | None, str | None]:
        fred_id, mid, label, cat, unit = defn
        url = _fred_csv_url(fred_id, "2021-01-01")
        ok, _, body, _ = _http_get_text(url, timeout=timeout)
        if not ok:
            return mid, None, f"{fred_id}: {body}"
        pts = _parse_fred_csv(body, max_points=60)
        if not pts:
            return mid, None, f"{fred_id}: empty"
        return mid, _make_metric_entry(mid, region, bank_name, cat, label, unit, pts), None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_one, d) for d in series_defs]
        for f in as_completed(futs):
            mid, item, err = f.result()
            if item is not None:
                metrics[mid] = item
            elif err:
                errors.append(err)
    return metrics, errors


# ---------------------------------------------------------------------------
# 2. Five Central Banks & Global Institutions Full-Dimension Collectors
# ---------------------------------------------------------------------------

def fetch_hkma_all(timeout: float = 16.0) -> dict[str, Any]:
    """HKMA 香港金管局全量数据: 港元利率、汇率、货币基础、银行同业流动性、外汇基金票据及债券、客户存款、按揭信贷"""
    t0 = time.perf_counter()
    base = _endpoint("HKMA_ENDPOINT")
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    hkma_tasks = [
        ("hibor", f"{base}/monthly-statistical-bulletin/er-ir/hk-interbank-ir-daily?segment=hibor.fixing&pagesize=35"),
        ("fx", f"{base}/monthly-statistical-bulletin/er-ir/er-eeri-daily?pagesize=35"),
        ("mb", f"{base}/daily-monetary-statistics/daily-figures-monetary-base?pagesize=35"),
        ("liq", f"{base}/daily-monetary-statistics/daily-figures-interbank-liquidity?pagesize=30"),
        ("dep", f"{base}/monthly-statistical-bulletin/banking/customer-deposits-by-type-hkd-fc?pagesize=24"),
        ("mtg", f"{base}/monthly-statistical-bulletin/banking/residential-mortgage-survey?pagesize=24"),
    ]
    fetched: dict[str, tuple[bool, str]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        fmap = {pool.submit(_http_get_text, u, timeout): k for k, u in hkma_tasks}
        for f in as_completed(fmap):
            k = fmap[f]
            ok, _, body, _ = f.result()
            fetched[k] = (ok, body)

    # (A) 港元同业拆息 HIBOR 定盘 (隔夜 / 1周 / 1个月 / 3个月 / 6个月 / 12个月)
    ok1, body1 = fetched.get("hibor", (False, ""))
    if ok1:
        try:
            records = json.loads(body1).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_day", "")))
            for field, mid, label in [
                ("ir_overnight", "HKMA_HIBOR_ON", "香港隔夜 HIBOR 定盘利率"),
                ("ir_1w", "HKMA_HIBOR_1W", "香港 1 周 HIBOR 定盘利率"),
                ("ir_1m", "HKMA_HIBOR_1M", "香港 1 个月 HIBOR 定盘利率"),
                ("ir_3m", "HKMA_HIBOR_3M", "香港 3 个月 HIBOR 定盘利率"),
                ("ir_6m", "HKMA_HIBOR_6M", "香港 6 个月 HIBOR 定盘利率"),
                ("ir_12m", "HKMA_HIBOR_12M", "香港 12 个月 HIBOR 定盘利率"),
            ]:
                pts = [(str(r["end_of_day"]), float(r[field])) for r in records if r.get("end_of_day") and r.get(field) is not None]
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "HK", "HKMA 香港金管局", "港元利率", label, "%", pts)
        except Exception as exc:
            errors.append(f"HIBOR parse: {exc}")
    else:
        errors.append(f"HIBOR HTTP: {body1}")

    # (B) 港元汇率 (USD/HKD, CNY/HKD) 与有效汇率指数 (EERI)
    ok2, body2 = fetched.get("fx", (False, ""))
    if ok2:
        try:
            records = json.loads(body2).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_day", "")))
            for field, mid, label, cat, unit in [
                ("usd", "HKMA_USDHKD", "美元兑港元汇率 (USD/HKD)", "港元汇率", "HKD"),
                ("cny", "HKMA_CNYHKD", "人民币兑港元汇率 (CNY/HKD)", "港元汇率", "HKD"),
                ("neeri_2020_trade_wgt", "HKMA_EERI", "香港港汇贸易加权名义有效汇率指数 (EERI)", "港元汇率", "指数"),
            ]:
                pts = [(str(r["end_of_day"]), float(r[field])) for r in records if r.get("end_of_day") and r.get(field) is not None]
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "HK", "HKMA 香港金管局", cat, label, unit, pts)
        except Exception as exc:
            errors.append(f"HKD FX parse: {exc}")
    else:
        errors.append(f"HKD FX HTTP: {body2}")

    # (C) 货币基础每日统计 (总结余、货币基础总额、未偿还外汇基金票据及债券、负债证明书)
    ok3, body3 = fetched.get("mb", (False, ""))
    if ok3:
        try:
            records = json.loads(body3).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_date", "")))
            for field, mid, label in [
                ("aggr_balance_bf_disc_win", "HKMA_AGGR_BAL", "香港银行体系总结余 (Aggregate Balance)"),
                ("mb_bf_disc_win_total", "HKMA_MONETARY_BASE", "香港港元货币基础总额 (Monetary Base)"),
                ("outstanding_efbn", "HKMA_EFBN_OUTSTANDING", "香港未偿还外汇基金票据及债券总额"),
                ("cert_of_indebt", "HKMA_CERT_INDEBT", "香港银行负债证明书总额"),
            ]:
                pts = [(str(r["end_of_date"]), float(r[field])) for r in records if r.get("end_of_date") and r.get(field) is not None]
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "HK", "HKMA 香港金管局", "银行流动性与货币基础", label, "百万港元", pts)
        except Exception as exc:
            errors.append(f"Monetary base parse: {exc}")
    else:
        errors.append(f"Monetary base HTTP: {body3}")

    # (D) 银行同业流动性每日指标 (贴现窗基本利率、日间总结余流动性峰值)
    ok4, body4 = fetched.get("liq", (False, ""))
    if ok4:
        try:
            records = json.loads(body4).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_date", "")))
            for field, mid, label, cat, unit in [
                ("disc_win_base_rate", "HKMA_BASE_RATE", "香港金管局贴现窗基本利率 (Base Rate)", "港元利率", "%"),
                ("intraday_movements_of_aggregate_balance_at_1600", "HKMA_INTRADAY_LIQ", "香港银行体系日间总结余头寸 (16:00)", "银行流动性与货币基础", "百万港元"),
            ]:
                pts = [(str(r["end_of_date"]), float(r[field])) for r in records if r.get("end_of_date") and r.get(field) is not None]
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "HK", "HKMA 香港金管局", cat, label, unit, pts)
        except Exception as exc:
            errors.append(f"Interbank liq parse: {exc}")
    else:
        errors.append(f"Interbank liq HTTP: {body4}")

    # (E) 银行体系客户存款统计 (总存款、港元存款、外币存款)
    ok5, body5 = fetched.get("dep", (False, ""))
    if ok5:
        try:
            records = json.loads(body5).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_month", "")))
            for field, mid, label in [
                ("all_ais_total", "HKMA_DEPOSITS_TOTAL", "香港认可机构客户存款总额"),
                ("all_ais_hkd", "HKMA_DEPOSITS_HKD", "香港认可机构港元客户存款总额"),
                ("all_ais_fc", "HKMA_DEPOSITS_FC", "香港认可机构外币客户存款总额"),
            ]:
                pts = [(str(r["end_of_month"]), float(r[field])) for r in records if r.get("end_of_month") and r.get(field) is not None]
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "HK", "HKMA 香港金管局", "银行存款与信贷", label, "百万港元", pts)
        except Exception as exc:
            errors.append(f"Deposits parse: {exc}")
    else:
        errors.append(f"Deposits HTTP: {body5}")

    # (F) 住宅按揭贷款每月统计 (未偿还按揭总额、新批出按揭额、按揭拖欠比率)
    ok6, body6 = fetched.get("mtg", (False, ""))
    if ok6:
        try:
            records = json.loads(body6).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_month", "")))
            for field, mid, label, unit in [
                ("outstanding_loans_amt", "HKMA_MORTGAGE_OUTSTANDING", "香港未偿还住宅按揭贷款总额", "百万港元"),
                ("new_loans_approved_amt", "HKMA_MORTGAGE_NEW_APPROVED", "香港当月新批出住宅按揭贷款额", "百万港元"),
                ("delinquency_ratio", "HKMA_MORTGAGE_DELINQUENCY", "香港住宅按揭贷款拖欠比率", "%"),
            ]:
                pts = []
                for r in records:
                    if r.get("end_of_month") and r.get(field) not in (None, "", "*"):
                        try:
                            pts.append((str(r["end_of_month"]), float(r[field])))
                        except ValueError:
                            pass
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "HK", "HKMA 香港金管局", "银行存款与信贷", label, unit, pts)
        except Exception as exc:
            errors.append(f"Mortgage parse: {exc}")
    else:
        errors.append(f"Mortgage HTTP: {body6}")

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "hkma", "name": "HKMA 香港金管局", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_boj_all(timeout: float = 14.0) -> dict[str, Any]:
    """BOJ 日本央行 & 日本财务省全量数据: 日元利率、JGB收益率曲线、货币基础、TANKAN短观、汇率、GDP、CPI通胀、就业、工业生产、出口"""
    t0 = time.perf_counter()
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    # (A) 日本财务省 MOF 实时国债收益率曲线 (JGB 2Y / 5Y / 10Y / 30Y)
    mof_url = _endpoint("BOJ_ESTAT_ENDPOINT")
    ok_mof, _, body_mof, _ = _http_get_text(mof_url, timeout=timeout)
    if ok_mof:
        try:
            header = None
            rows_by_tenor: dict[str, list[tuple[str, float]]] = {"2Y": [], "5Y": [], "10Y": [], "30Y": []}
            for line in body_mof.splitlines():
                cells = [c.strip() for c in line.split(",")]
                if not cells or not cells[0]:
                    continue
                if cells[0] == "Date":
                    header = cells
                    continue
                if header and len(cells) == len(header) and "/" in cells[0]:
                    try:
                        y, m, d = cells[0].split("/")
                        obs_d = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
                        col_map = dict(zip(header, cells))
                        for t_col in ("2Y", "5Y", "10Y", "30Y"):
                            raw_v = col_map.get(t_col, "")
                            if raw_v and raw_v != "-":
                                rows_by_tenor[t_col].append((obs_d, float(raw_v)))
                    except Exception:
                        pass
            for t_col, mid, label in [
                ("2Y", "BOJ_JGB_2Y", "日本 2 年期国债收益率 (JGB 2Y)"),
                ("5Y", "BOJ_JGB_5Y", "日本 5 年期国债收益率 (JGB 5Y)"),
                ("10Y", "BOJ_JGB_10Y", "日本 10 年期国债收益率 (JGB 10Y)"),
                ("30Y", "BOJ_JGB_30Y", "日本 30 年期国债收益率 (JGB 30Y)"),
            ]:
                pts = rows_by_tenor.get(t_col, [])
                if pts:
                    metrics[mid] = _make_metric_entry(mid, "JP", "BOJ 日本央行 / MOF", "日元利率与国债曲线", label, "%", pts)
        except Exception as exc:
            errors.append(f"MOF JGB parse: {exc}")

    # (B) BOJ & 日本宏观全维度序列 (并行拉取)
    series_defs = [
        ("IRSTCI01JPM156N", "BOJ_CALL_RATE", "日本央行无担保隔夜拆借利率 (TONA)", "日元利率与国债曲线", "%"),
        ("IRLTLT01JPM156N", "BOJ_JGB_10Y_LONG", "日本 10 年期国债长期基准收益率", "日元利率与国债曲线", "%"),
        ("JPNASSETS", "BOJ_TOTAL_ASSETS", "日本央行资产负债表总资产 / 货币基础", "货币基础与央行资产", "亿日元"),
        ("CSCICP03JPM665S", "BOJ_TANKAN_BCI", "日本企业景气信心指数 (TANKAN / BCI)", "TANKAN 企业短观", "指数"),
        ("DEXJPUS", "BOJ_USDJPY", "美元兑日元即期汇率 (USD/JPY)", "日元汇率", "JPY"),
        ("JPNRGDPEXP", "BOJ_REAL_GDP", "日本实际国内生产总值 (Real GDP)", "日本经济增长与通胀", "十亿日元"),
        ("JPNCPIALLMINMEI", "BOJ_CPI_INDEX", "日本全国消费者物价指数 (CPI)", "日本经济增长与通胀", "指数(2015=100)"),
        ("LRUN64TTJPM156S", "BOJ_UNEMPLOYMENT", "日本全国失业率", "日本就业与实体经济", "%"),
        ("JPNPROINDMISMEI", "BOJ_IND_PROD", "日本工业生产总指数", "日本就业与实体经济", "指数(2015=100)"),
        ("XTEXVA01JPM667S", "BOJ_EXPORTS", "日本商品出口总额", "日本就业与实体经济", "美元口径"),
    ]
    batch_m, batch_err = _fetch_fred_batch(series_defs, "JP", "BOJ 日本央行", timeout=timeout)
    if "BOJ_JGB_10Y" not in metrics and "BOJ_JGB_10Y_LONG" in batch_m:
        item = dict(batch_m["BOJ_JGB_10Y_LONG"], id="BOJ_JGB_10Y")
        metrics["BOJ_JGB_10Y"] = item
    metrics.update(batch_m)
    errors.extend(batch_err)

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "boj", "name": "BOJ 日本央行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_fed_all(timeout: float = 14.0) -> dict[str, Any]:
    """Federal Reserve 美联储全量数据: 利率与收益率曲线、货币供应量、H.4.1资产负债表、信用利差与金融条件、CPI/PCE通胀、GDP与非农就业、房地产"""
    t0 = time.perf_counter()
    series_defs = [
        # 1. 美元政策利率与美债收益率曲线
        ("DFF", "FED_EFFR", "美联储有效联邦基金利率 (EFFR)", "美元利率与美债曲线", "%"),
        ("SOFR", "FED_SOFR", "美国担保隔夜融资利率 (SOFR)", "美元利率与美债曲线", "%"),
        ("DGS2", "FED_UST_2Y", "美国 2 年期国债收益率 (UST 2Y)", "美元利率与美债曲线", "%"),
        ("DGS5", "FED_UST_5Y", "美国 5 年期国债收益率 (UST 5Y)", "美元利率与美债曲线", "%"),
        ("DGS10", "FED_UST_10Y", "美国 10 年期国债收益率 (UST 10Y)", "美元利率与美债曲线", "%"),
        ("DGS30", "FED_UST_30Y", "美国 30 年期国债收益率 (UST 30Y)", "美元利率与美债曲线", "%"),
        ("T10Y2Y", "FED_CURVE_10Y2Y", "美债 10Y-2Y 期限利差斜率", "美元利率与美债曲线", "百分点"),
        ("DFII10", "FED_TIPS_10Y", "美国 10 年期实际利率 (10Y TIPS)", "美元利率与美债曲线", "%"),
        ("T10YIE", "FED_BEI_10Y", "美国 10 年期盈亏平衡通胀率 (10Y BEI)", "美元利率与美债曲线", "%"),
        # 2. 货币供应量与美联储 H.4.1 资产负债表
        ("M2SL", "FED_M2_SL", "美国 M2 广义货币供应量", "货币供应与资产负债表", "十亿美元"),
        ("BOGMBASE", "FED_MONETARY_BASE", "美联储货币基础总额 (Monetary Base)", "货币供应与资产负债表", "百万美元"),
        ("WALCL", "FED_WALCL", "美联储总资产规模 (H.4.1 WALCL)", "货币供应与资产负债表", "百万美元"),
        ("RRPONTSYD", "FED_RRP", "美联储隔夜逆回购规模 (ON RRP)", "货币供应与资产负债表", "十亿美元"),
        ("WTREGEN", "FED_TGA", "美国财政部一般账户余额 (TGA)", "货币供应与资产负债表", "百万美元"),
        ("WRESBAL", "FED_RESERVES", "美国银行体系准备金余额", "货币供应与资产负债表", "百万美元"),
        # 3. 信用利差与金融条件
        ("BAMLH0A0HYM2", "FED_HY_OAS", "美国高收益债信用利差 (ICE BofA HY OAS)", "信用利差与金融条件", "%"),
        ("BAMLC0A0CM", "FED_IG_OAS", "美国投资级企业债利差 (ICE BofA IG OAS)", "信用利差与金融条件", "%"),
        ("NFCI", "FED_NFCI", "芝加哥联储国家金融条件指数 (NFCI)", "信用利差与金融条件", "指数"),
        ("VIXCLS", "FED_VIX", "CBOE 标普500波动率恐慌指数 (VIX)", "信用利差与金融条件", "指数"),
        ("DTWEXBGS", "FED_USD_BROAD", "美联储广义贸易加权美元指数", "信用利差与金融条件", "指数"),
        # 4. 通胀与物价
        ("CPIAUCSL", "FED_CPI", "美国消费者物价指数 (CPI)", "美国通胀与物价", "指数(1982-84=100)"),
        ("CPILFESL", "FED_CORE_CPI", "美国核心消费者物价指数 (Core CPI)", "美国通胀与物价", "指数(1982-84=100)"),
        ("PCEPI", "FED_PCE", "美国个人消费支出物价指数 (PCE)", "美国通胀与物价", "指数(2017=100)"),
        ("PCEPILFE", "FED_CORE_PCE", "美国核心 PCE 物价指数 (美联储首选通胀锚)", "美国通胀与物价", "指数(2017=100)"),
        # 5. 实体经济、就业与房地产
        ("GDPC1", "FED_REAL_GDP", "美国实际国内生产总值 (Real GDP, 年化)", "美国增长、就业与地产", "十亿美元"),
        ("UNRATE", "FED_UNRATE", "美国全国失业率 (U-3)", "美国增长、就业与地产", "%"),
        ("PAYEMS", "FED_NFP", "美国非农就业总人数 (NFP)", "美国增长、就业与地产", "千人"),
        ("ICSA", "FED_ICSA", "美国当周初请失业金人数 (Initial Claims)", "美国增长、就业与地产", "人"),
        ("INDPRO", "FED_INDPRO", "美国工业生产总指数", "美国增长、就业与地产", "指数(2017=100)"),
        ("RSAFS", "FED_RSAFS", "美国零售与食品服务销售额", "美国增长、就业与地产", "百万美元"),
        ("HOUST", "FED_HOUST", "美国新屋开工年化总数", "美国增长、就业与地产", "千套"),
        ("CSUSHPINSA", "FED_CASE_SHILLER", "标普 Case-Shiller 全美房价指数", "美国增长、就业与地产", "指数(2000=100)"),
    ]
    metrics, errors = _fetch_fred_batch(series_defs, "US", "Federal Reserve 美联储", timeout=timeout)
    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "fed", "name": "Federal Reserve 美国美联储", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_ecb_all(timeout: float = 14.0) -> dict[str, Any]:
    """European Central Bank 欧洲央行 & Eurostat 欧盟统计局全量数据: 欧元利率、M3货币供应、央行总资产、公债收益率、汇率、HICP通胀、GDP、失业率、工业生产"""
    t0 = time.perf_counter()
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    # (A) Eurostat 欧盟统计局官方 JSON-stat 2.0: 欧元区 HICP 年度同比通胀率 (%)
    eu_url = _endpoint("EUROSTAT_BASE_URL")
    if eu_url == DEFAULT_SOURCE_CONFIG["EUROSTAT_BASE_URL"]:
        eu_url = eu_url.replace("lastTimePeriod=12", "lastTimePeriod=24")
    ok_eu, _, body_eu, _ = _http_get_text(eu_url, timeout=timeout)
    if ok_eu:
        try:
            eu = json.loads(body_eu)
            time_idx = eu["dimension"]["time"]["category"]["index"]
            vals = eu["value"]
            pts = []
            for period, idx in sorted(time_idx.items(), key=lambda x: x[1]):
                v = vals.get(str(idx))
                if v is not None:
                    pts.append((period, float(v)))
            if pts:
                metrics["EUROSTAT_HICP_YOY"] = _make_metric_entry(
                    "EUROSTAT_HICP_YOY", "EA", "ECB 欧洲央行 / Eurostat",
                    "欧元区通胀与实体经济", "欧元区 HICP 调和CPI同比通胀率 (Eurostat)", "%", pts
                )
        except Exception as exc:
            errors.append(f"Eurostat HICP parse: {exc}")

    # (B) ECB Data Portal SDMX & 欧元区全维度序列 (并行拉取)
    series_defs = [
        ("ECBDFR", "ECB_DFR_RATE", "欧洲央行存款便利利率 (DFR)", "欧元利率与金融市场", "%"),
        ("ECBMRRFR", "ECB_MRO_RATE", "欧洲央行主要再融资利率 (MRO)", "欧元利率与金融市场", "%"),
        ("IRLTLT01EZM156N", "ECB_LONG_YIELD", "欧元区 10 年期公债基准收益率", "欧元利率与金融市场", "%"),
        ("DEXUSEU", "ECB_EURUSD", "欧元兑美元即期汇率 (EUR/USD)", "欧元利率与金融市场", "USD"),
        ("MABMM301EZM189S", "ECB_M3_SUPPLY", "欧元区 M3 广义货币供应量", "欧元货币统计与央行资产", "指数/十亿欧元"),
        ("ECBASSETSW", "ECB_TOTAL_ASSETS", "欧元体系合并资产负债表总资产", "欧元货币统计与央行资产", "百万欧元"),
        ("CP0000EZ19M086NEST", "ECB_HICP_INDEX", "欧元区调和消费者物价指数 (HICP 总指数)", "欧元区通胀与实体经济", "指数(2015=100)"),
        ("CLVMNACSCAB1GQEA19", "ECB_REAL_GDP", "欧元区实际国内生产总值 (Real GDP)", "欧元区通胀与实体经济", "百万欧元"),
        ("LRHUTTTTEZM156S", "ECB_UNRATE", "欧元区调和失业率", "欧元区通胀与实体经济", "%"),
        ("EA19PRINTO01GYSAM", "ECB_INDPRO", "欧元区工业生产指数同比增速", "欧元区通胀与实体经济", "%"),
    ]
    batch_m, batch_err = _fetch_fred_batch(series_defs, "EA", "ECB 欧洲央行", timeout=timeout)
    metrics.update(batch_m)
    errors.extend(batch_err)

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "ecb", "name": "European Central Bank 欧洲央行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_bis_all(timeout: float = 16.0) -> dict[str, Any]:
    """BIS 国际清算银行 + IMF + World Bank 全维度跨国对比数据:
    WS_CBPOL (全球央行政策利率), WS_EER (实际有效汇率 REER), WS_TC (私营部门总信贷/GDP),
    WS_SPP (实际住宅房地产价格指数), WS_DSR (私营部门偿债率 DSR), IMF/WB 全球 GDP 增速
    """
    t0 = time.perf_counter()
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    area_map = {
        "US": ("US", "美国 (USD)"),
        "XM": ("EA", "欧元区 (EUR)"),
        "JP": ("JP", "日本 (JPY)"),
        "CN": ("CN", "中国 (CNY)"),
        "HK": ("HK", "中国香港 (HKD)"),
    }

    def _parse_bis_csv(csv_body: str) -> dict[str, list[tuple[str, float]]]:
        reader = csv.DictReader(io.StringIO(csv_body))
        by_area: dict[str, list[tuple[str, float]]] = {}
        for row in reader:
            area = row.get("REF_AREA") or row.get("BORROWERS_CTY", "")
            tp = row.get("TIME_PERIOD", "")
            val = row.get("OBS_VALUE", "")
            if area in area_map and tp and val not in ("", None, "NaN"):
                try:
                    by_area.setdefault(area, []).append((tp, float(val)))
                except ValueError:
                    pass
        for pts in by_area.values():
            pts.sort(key=lambda x: x[0])
        return by_area

    _bis = _endpoint("BIS_ENDPOINT")
    bis_tasks = [
        ("cbpol", f"{_bis}/WS_CBPOL/M.US+XM+JP+CN+HK?format=csv&startPeriod=2022-01"),
        ("eer", f"{_bis}/WS_EER/M.R.B.US+XM+JP+CN+HK?format=csv&startPeriod=2022-01"),
        ("tc", f"{_bis}/WS_TC/Q.US+XM+JP+CN+HK.P.A.M.770.A?format=csv&startPeriod=2020-Q1"),
        ("spp", f"{_bis}/WS_SPP/Q.US+XM+JP+CN+HK.R.628?format=csv&startPeriod=2020-Q1"),
        ("dsr", f"{_bis}/WS_DSR/Q.US+JP+CN+HK.P?format=csv&startPeriod=2020-Q1"),
        ("imf", _endpoint("IMF_BASE_URL")),
    ]
    fetched: dict[str, tuple[bool, str]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        fmap = {pool.submit(_http_get_text, u, timeout): k for k, u in bis_tasks}
        for f in as_completed(fmap):
            k = fmap[f]
            ok, _, body, _ = f.result()
            fetched[k] = (ok, body)

    # (A) BIS WS_CBPOL: 全球央行政策利率
    ok_p, body_p = fetched.get("cbpol", (False, ""))
    if ok_p:
        for area_code, pts in _parse_bis_csv(body_p).items():
            reg_code, area_cn = area_map[area_code]
            mid = f"BIS_CBPOL_{area_code}"
            metrics[mid] = _make_metric_entry(
                mid, reg_code, "BIS 国际清算银行", "全球央行政策利率 (WS_CBPOL)",
                f"BIS {area_cn} 央行官方政策利率", "%", pts[-48:]
            )
    else:
        errors.append(f"BIS WS_CBPOL: {body_p}")

    # (B) BIS WS_EER: 实际有效汇率指数 (REER)
    ok_e, body_e = fetched.get("eer", (False, ""))
    if ok_e:
        for area_code, pts in _parse_bis_csv(body_e).items():
            reg_code, area_cn = area_map[area_code]
            mid = f"BIS_REER_{area_code}"
            metrics[mid] = _make_metric_entry(
                mid, reg_code, "BIS 国际清算银行", "实际有效汇率 (WS_EER)",
                f"BIS {area_cn} 实际有效汇率指数 (REER)", "指数(2020=100)", pts[-48:]
            )
    else:
        errors.append(f"BIS WS_EER: {body_e}")

    # (C) BIS WS_TC: 非金融私营部门总信贷占 GDP 比重 (% GDP)
    ok_tc, body_tc = fetched.get("tc", (False, ""))
    if ok_tc:
        for area_code, pts in _parse_bis_csv(body_tc).items():
            reg_code, area_cn = area_map[area_code]
            mid = f"BIS_CREDIT_GDP_{area_code}"
            metrics[mid] = _make_metric_entry(
                mid, reg_code, "BIS 国际清算银行", "宏观杠杆率与总信贷 (WS_TC)",
                f"BIS {area_cn} 私营部门信贷/GDP 比率", "% GDP", pts[-32:]
            )
    else:
        errors.append(f"BIS WS_TC: {body_tc}")

    # (D) BIS WS_SPP: 实际住宅房地产价格指数
    ok_spp, body_spp = fetched.get("spp", (False, ""))
    if ok_spp:
        for area_code, pts in _parse_bis_csv(body_spp).items():
            reg_code, area_cn = area_map[area_code]
            mid = f"BIS_PROP_{area_code}"
            metrics[mid] = _make_metric_entry(
                mid, reg_code, "BIS 国际清算银行", "全球房地产价格周期 (WS_SPP)",
                f"BIS {area_cn} 实际住宅房地产价格指数", "指数(2010=100)", pts[-32:]
            )
    else:
        errors.append(f"BIS WS_SPP: {body_spp}")

    # (E) BIS WS_DSR: 私营非金融部门偿债率
    ok_dsr, body_dsr = fetched.get("dsr", (False, ""))
    if ok_dsr:
        for area_code, pts in _parse_bis_csv(body_dsr).items():
            reg_code, area_cn = area_map[area_code]
            mid = f"BIS_DSR_{area_code}"
            metrics[mid] = _make_metric_entry(
                mid, reg_code, "BIS 国际清算银行", "私营部门偿债压力 (WS_DSR)",
                f"BIS {area_cn} 私营非金融部门偿债率 (DSR)", "%", pts[-32:]
            )
    else:
        errors.append(f"BIS WS_DSR: {body_dsr}")

    # (F) IMF WEO DataMapper: 全球主要经济体实际 GDP 增长率展望
    ok_imf, body_imf = fetched.get("imf", (False, ""))
    if ok_imf:
        try:
            imf_vals = json.loads(body_imf).get("values", {}).get("NGDP_RPCH", {})
            imf_map = {
                "USA": ("US", "美国"),
                "CHN": ("CN", "中国"),
                "JPN": ("JP", "日本"),
                "DEU": ("EA", "德国/欧元区核心"),
                "HKG": ("HK", "中国香港"),
            }
            for iso3, (reg_code, cname) in imf_map.items():
                c_dict = imf_vals.get(iso3, {})
                pts = sorted([(str(yr), round(float(v), 2)) for yr, v in c_dict.items() if str(yr) <= "2027" and v is not None])
                if pts:
                    mid = f"IMF_GDP_GROWTH_{reg_code}"
                    metrics[mid] = _make_metric_entry(
                        mid, reg_code, "IMF 国际货币基金组织", "IMF 全球经济增长展望 (WEO)",
                        f"IMF {cname} 实际 GDP 年度增长率", "%", pts[-15:]
                    )
        except Exception as exc:
            errors.append(f"IMF parse: {exc}")

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "bis", "name": "BIS 国际清算银行 / IMF", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def sync_central_banks_to_daily_channels(payload: dict[str, Any]) -> None:
    """将五大央行实时全维度数据同步至 data/daily/ 标准通道文件 (japan_)，供上游边际变化、对比、类比与快照构建直接消费"""
    try:
        daily_dir = BASE_DIR / "data" / "daily"
        daily_dir.mkdir(parents=True, exist_ok=True)
        today_ymd = datetime.now().strftime("%Y%m%d")
        now_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        raw_metrics = payload.get("metrics_by_id") or payload.get("metrics") or {}
        if isinstance(raw_metrics, list):
            metrics = {m.get("id"): m for m in raw_metrics if isinstance(m, dict)}
        else:
            metrics = raw_metrics

        japan_file = daily_dir / f"japan_{today_ymd}.json"
        if not japan_file.is_file():
            jgb2 = metrics.get("BOJ_JGB_2Y")
            jgb5 = metrics.get("BOJ_JGB_5Y")
            jgb10 = metrics.get("BOJ_JGB_10Y")
            boj_rate = metrics.get("BOJ_CALL_RATE")
            if jgb10 or boj_rate:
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
                japan_file.write_text(json.dumps(japan_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def fetch_all_central_banks(force: bool = False) -> dict[str, Any]:
    """并发拉取五大央行 + BIS/IMF/Eurostat 全量数据并缓存到本地磁盘"""
    global _CB_MEM_CACHE
    with _CB_LOCK:
        if not force and _CB_MEM_CACHE is not None:
            return _CB_MEM_CACHE
        if not force:
            for cpath in (CB_CACHE_FILE, USER_CB_CACHE_FILE):
                if cpath.is_file():
                    try:
                        cached = json.loads(cpath.read_text(encoding="utf-8"))
                        if isinstance(cached, dict) and len(cached.get("metrics") or []) >= 60:
                            _CB_MEM_CACHE = cached
                            return cached
                    except Exception:
                        pass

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
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    sync_central_banks_to_daily_channels(payload)
    return payload


def fetch_and_cache_central_banks() -> dict[str, Any]:
    """GUI 兼容入口: 强制拉取最新五大央行全维度数据并更新缓存"""
    return fetch_all_central_banks(force=True)


def load_cached_central_banks() -> dict[str, Any]:
    """GUI 兼容入口: 读取本地缓存的五大央行全维度数据，若无缓存则返回空字典并由后台异步刷新"""
    global _CB_MEM_CACHE
    with _CB_LOCK:
        if _CB_MEM_CACHE is not None:
            return _CB_MEM_CACHE
    for cpath in (CB_CACHE_FILE, USER_CB_CACHE_FILE):
        if cpath.is_file():
            try:
                cached = json.loads(cpath.read_text(encoding="utf-8"))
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
            except Exception:
                pass
    return {}


def build_central_bank_analysis_report(cb_data: dict[str, Any] | None = None) -> str:
    """生成五大央行及 BIS/IMF/Eurostat 全维度宏观、货币、通胀、就业、地产与金融稳定深度分析报告"""
    data = cb_data or fetch_all_central_banks(force=False)
    m_raw = data.get("metrics_by_id") or data.get("metrics") or {}
    if isinstance(m_raw, list):
        m = {x.get("id"): x for x in m_raw if isinstance(x, dict)}
    else:
        m = m_raw
    updated = data.get("updated_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def _v(mid: str, digits: int = 2) -> str:
        item = m.get(mid)
        if not item or item.get("value") is None:
            return "—"
        val = float(item["value"])
        chg = item.get("change")
        unit = item.get("unit", "")
        chg_s = f" ({chg:+.{digits}f})" if isinstance(chg, (int, float)) else ""
        return f"{val:,.{digits}f} {unit}{chg_s} [{item.get('date', '')}]"

    lines = [
        f"# 🏦 五大央行与国际组织全维度宏观投研报告 (HKMA · BOJ · Fed · ECB · BIS · IMF · Eurostat)",
        f"> 数据快照更新时间: **{updated}** | 实时覆盖指标总数: **{len(m)} 项** (政策利率 · 收益率曲线 · 央行资产负债表 · 货币供应 · 通胀 CPI/PCE/HICP · 实际 GDP · 就业 · 工业与零售 · 房地产与按揭 · 跨国信贷杠杆率与偿债率)",
        "",
        "## 一、 全球五大央行政策利率、收益率曲线与跨国利差定价",
        f"- **Federal Reserve (美联储)**: EFFR 有效联邦基金利率 = **{_v('FED_EFFR')}** | SOFR 隔夜融资利率 = **{_v('FED_SOFR')}** | 美债 2Y = **{_v('FED_UST_2Y')}** | 美债 10Y = **{_v('FED_UST_10Y')}** | 10Y-2Y 期限利差 = **{_v('FED_CURVE_10Y2Y')}** | 10Y TIPS 实际利率 = **{_v('FED_TIPS_10Y')}**",
        f"- **ECB (欧洲央行)**: DFR 存款便利利率 = **{_v('ECB_DFR_RATE')}** | MRO 主要再融资利率 = **{_v('ECB_MRO_RATE')}** | 欧元区 10Y 公债收益率 = **{_v('ECB_LONG_YIELD')}** | EUR/USD 汇率 = **{_v('ECB_EURUSD', 4)}**",
        f"- **BOJ (日本央行 & 财务省)**: TONA 无担保隔夜拆借利率 = **{_v('BOJ_CALL_RATE', 3)}** | JGB 2Y = **{_v('BOJ_JGB_2Y', 3)}** | JGB 10Y = **{_v('BOJ_JGB_10Y', 3)}** | JGB 30Y = **{_v('BOJ_JGB_30Y', 3)}** | USD/JPY 汇率 = **{_v('BOJ_USDJPY', 2)}**",
        f"- **HKMA (香港金管局)**: 贴现窗基本利率 = **{_v('HKMA_BASE_RATE')}** | 隔夜 HIBOR = **{_v('HKMA_HIBOR_ON')}** | 1M HIBOR = **{_v('HKMA_HIBOR_1M')}** | 3M HIBOR = **{_v('HKMA_HIBOR_3M')}** | USD/HKD 汇率 = **{_v('HKMA_USDHKD', 4)}** | CNY/HKD 汇率 = **{_v('HKMA_CNYHKD', 4)}**",
        f"- **BIS 全球政策利率对标 (WS_CBPOL)**: 美国 **{_v('BIS_CBPOL_US')}** | 欧元区 **{_v('BIS_CBPOL_XM')}** | 日本 **{_v('BIS_CBPOL_JP')}** | 中国 **{_v('BIS_CBPOL_CN')}** | 中国香港 **{_v('BIS_CBPOL_HK')}**",
        "",
        "## 二、 央行资产负债表、货币供应量与银行体系流动性条件",
        f"- **美联储 H.4.1 资产负债表与美元流动性**: 总资产 (WALCL) = **{_v('FED_WALCL', 0)}** | 隔夜逆回购 (ON RRP) = **{_v('FED_RRP', 2)}** | 财政部 TGA 账户 = **{_v('FED_TGA', 0)}** | 银行准备金 (WRESBAL) = **{_v('FED_RESERVES', 0)}** | 美国 M2 = **{_v('FED_M2_SL', 1)}**",
        f"- **欧洲央行欧元体系流动性**: 欧元体系合并总资产 = **{_v('ECB_TOTAL_ASSETS', 0)}** | 欧元区 M3 广义货币 = **{_v('ECB_M3_SUPPLY', 0)}**",
        f"- **日本央行资产负债表**: BOJ 总资产规模 = **{_v('BOJ_TOTAL_ASSETS', 0)}**",
        f"- **香港金管局总结余与银行存贷体系**: 银行体系总结余 = **{_v('HKMA_AGGR_BAL', 0)}** | 货币基础总额 = **{_v('HKMA_MONETARY_BASE', 0)}** | 外汇基金票据及债券 = **{_v('HKMA_EFBN_OUTSTANDING', 0)}** | 认可机构客户存款总额 = **{_v('HKMA_DEPOSITS_TOTAL', 0)}** (港元存款 **{_v('HKMA_DEPOSITS_HKD', 0)}** / 外币存款 **{_v('HKMA_DEPOSITS_FC', 0)}**)",
        "",
        "## 三、 全球通胀轨迹 (CPI / 核心 PCE / 欧元区 HICP) 与盈亏平衡通胀预期",
        f"- **美国通胀锚 (美联储双目标之一)**: 核心 PCE 物价指数 = **{_v('FED_CORE_PCE', 2)}** | 总 PCE = **{_v('FED_PCE', 2)}** | 美国 CPI = **{_v('FED_CPI', 2)}** | 核心 CPI = **{_v('FED_CORE_CPI', 2)}** | 10Y 盈亏平衡通胀预期 (BEI) = **{_v('FED_BEI_10Y', 2)}**",
        f"- **欧元区通胀 (ECB & Eurostat)**: 欧元区 HICP 同比通胀率 = **{_v('EUROSTAT_HICP_YOY', 2)}** | 欧元区 HICP 物价指数 = **{_v('ECB_HICP_INDEX', 2)}**",
        f"- **日本通胀 (BOJ)**: 日本全国 CPI 物价指数 = **{_v('BOJ_CPI_INDEX', 2)}**",
        "",
        "## 四、 实体经济增长 (GDP / 工业生产 / 零售 / TANKAN) 与劳动力市场",
        f"- **美国实体经济与就业**: 实际 GDP (年化) = **{_v('FED_REAL_GDP', 1)}** | 失业率 (U-3) = **{_v('FED_UNRATE', 2)}** | 非农就业人数 (NFP) = **{_v('FED_NFP', 0)}** | 当周初请失业金 (ICSA) = **{_v('FED_ICSA', 0)}** | 工业生产指数 = **{_v('FED_INDPRO', 2)}** | 零售销售额 = **{_v('FED_RSAFS', 0)}**",
        f"- **欧元区实体经济与就业**: 欧元区实际 GDP = **{_v('ECB_REAL_GDP', 0)}** | 欧元区失业率 = **{_v('ECB_UNRATE', 2)}** | 工业生产同比 = **{_v('ECB_INDPRO', 2)}**",
        f"- **日本实体经济与短观景气**: 日本实际 GDP = **{_v('BOJ_REAL_GDP', 1)}** | TANKAN 企业景气信心指数 = **{_v('BOJ_TANKAN_BCI', 2)}** | 日本失业率 = **{_v('BOJ_UNEMPLOYMENT', 2)}** | 日本工业生产指数 = **{_v('BOJ_IND_PROD', 2)}** | 日本商品出口 = **{_v('BOJ_EXPORTS', 0)}**",
        f"- **IMF 全球实际 GDP 增长率预测 (WEO)**: 美国 **{_v('IMF_GDP_GROWTH_US', 2)}** | 中国 **{_v('IMF_GDP_GROWTH_CN', 2)}** | 日本 **{_v('IMF_GDP_GROWTH_JP', 2)}** | 欧元区核心(德国) **{_v('IMF_GDP_GROWTH_EA', 2)}** | 中国香港 **{_v('IMF_GDP_GROWTH_HK', 2)}**",
        "",
        "## 五、 全球房地产周期、居民按揭、宏观杠杆率与金融稳定 (BIS · Fed · HKMA)",
        f"- **美国信用与地产**: 高收益债利差 (HY OAS) = **{_v('FED_HY_OAS', 2)}** | 投资级利差 (IG OAS) = **{_v('FED_IG_OAS', 2)}** | 芝加哥联储金融条件 (NFCI) = **{_v('FED_NFCI', 3)}** | VIX 指数 = **{_v('FED_VIX', 2)}** | Case-Shiller 房价指数 = **{_v('FED_CASE_SHILLER', 2)}** | 新屋开工 = **{_v('FED_HOUST', 0)}**",
        f"- **香港住宅按揭调查 (HKMA)**: 未偿还住宅按揭贷款总额 = **{_v('HKMA_MORTGAGE_OUTSTANDING', 0)}** | 当月新批出按揭额 = **{_v('HKMA_MORTGAGE_NEW_APPROVED', 0)}** | 按揭拖欠比率 = **{_v('HKMA_MORTGAGE_DELINQUENCY', 2)}**",
        f"- **BIS 实际住宅房地产价格指数 (WS_SPP)**: 美国 **{_v('BIS_PROP_US', 1)}** | 欧元区 **{_v('BIS_PROP_XM', 1)}** | 日本 **{_v('BIS_PROP_JP', 1)}** | 中国 **{_v('BIS_PROP_CN', 1)}** | 中国香港 **{_v('BIS_PROP_HK', 1)}**",
        f"- **BIS 非金融私营部门信贷/GDP 杠杆率 (WS_TC)**: 美国 **{_v('BIS_CREDIT_GDP_US', 1)}** | 欧元区 **{_v('BIS_CREDIT_GDP_XM', 1)}** | 日本 **{_v('BIS_CREDIT_GDP_JP', 1)}** | 中国 **{_v('BIS_CREDIT_GDP_CN', 1)}** | 中国香港 **{_v('BIS_CREDIT_GDP_HK', 1)}**",
        f"- **BIS 私营非金融部门偿债率 (WS_DSR)**: 美国 **{_v('BIS_DSR_US', 1)}** | 日本 **{_v('BIS_DSR_JP', 1)}** | 中国 **{_v('BIS_DSR_CN', 1)}** | 中国香港 **{_v('BIS_DSR_HK', 1)}**",
        f"- **BIS 实际有效汇率指数 (WS_EER REER)**: 美元 **{_v('BIS_REER_US', 2)}** | 欧元 **{_v('BIS_REER_XM', 2)}** | 日元 **{_v('BIS_REER_JP', 2)}** | 人民币 **{_v('BIS_REER_CN', 2)}** | 港元 **{_v('BIS_REER_HK', 2)}** (港汇 EERI = **{_v('HKMA_EERI', 2)}**)",
        "",
        "## 六、 跨国央行政策利差与套息交易传导实时诊断",
    ]
    effr = (m.get("FED_EFFR") or {}).get("value")
    hibor_on = (m.get("HKMA_HIBOR_ON") or {}).get("value")
    hibor_1m = (m.get("HKMA_HIBOR_1M") or {}).get("value")
    usdhkd = (m.get("HKMA_USDHKD") or {}).get("value")
    aggr_bal = (m.get("HKMA_AGGR_BAL") or {}).get("value")
    boj_rate = (m.get("BOJ_CALL_RATE") or {}).get("value")
    ecb_dfr = (m.get("ECB_DFR_RATE") or {}).get("value")
    ust10 = (m.get("FED_UST_10Y") or {}).get("value")
    jgb10 = (m.get("BOJ_JGB_10Y") or {}).get("value")

    if effr is not None and hibor_1m is not None:
        lines.append(f"- **美港短端政策利差 (Fed EFFR - 1M HIBOR)**: **{float(effr) - float(hibor_1m):+.2f} 个百分点** (EFFR={effr}%, 1M HIBOR={hibor_1m}%, 隔夜 HIBOR={hibor_on}%)")
    if usdhkd is not None and aggr_bal is not None:
        band_pos = round((float(usdhkd) - 7.75) / (7.85 - 7.75) * 100, 1)
        lines.append(f"- **港元联系汇率兑换保证区间位置 (7.75~7.85)**: 当前 USD/HKD=**{usdhkd}** (处于弱方兑换保证区间 **{band_pos}%** 分位)，香港银行体系总结余=**{aggr_bal:,.0f} 百万港元**")
    if effr is not None and boj_rate is not None:
        lines.append(f"- **美日政策利差 (Fed EFFR - BOJ Call Rate)**: **{float(effr) - float(boj_rate):+.2f} 个百分点** | **10Y 美日国债利差 (UST 10Y - JGB 10Y)**: **{(float(ust10) - float(jgb10)) if (ust10 is not None and jgb10 is not None) else 0:+.2f} 个百分点**")
    if effr is not None and ecb_dfr is not None:
        lines.append(f"- **美欧政策利差 (Fed EFFR - ECB DFR)**: **{float(effr) - float(ecb_dfr):+.2f} 个百分点**")
    return "\n".join(lines)


def build_live_transmission_chains(cb_data: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """构建全球金融传导地图 (Page 3) 的五大央行实时传导链监控表"""
    data = cb_data or load_cached_central_banks()
    m_raw = data.get("metrics_by_id") or data.get("metrics") or {}
    m = {x.get("id"): x for x in m_raw if isinstance(x, dict)} if isinstance(m_raw, list) else m_raw

    def _s(mid: str) -> str:
        it = m.get(mid)
        if not it or it.get("value") is None:
            return "—"
        return f"{it['value']}{it.get('unit', '')}"

    return [
        {
            "pair": "Fed EFFR -> 1M HIBOR -> USD/HKD -> HKMA 总结余 -> 香港按揭与存款",
            "channel": f"联系汇率套息传导 | EFFR={_s('FED_EFFR')} → 1M HIBOR={_s('HKMA_HIBOR_1M')} → USD/HKD={_s('HKMA_USDHKD')} → 总结余={_s('HKMA_AGGR_BAL')}",
            "r": "E1 制度锚定",
            "n": "实时",
            "window": "日频/月频",
            "qb_source": "Fed + HKMA 香港金管局",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "BOJ TONA & JGB 10Y -> 美日10Y利差 -> USD/JPY -> 日本出口与TANKAN短观",
            "channel": f"日元套息与YCC传导 | TONA={_s('BOJ_CALL_RATE')} / JGB10Y={_s('BOJ_JGB_10Y')} → USD/JPY={_s('BOJ_USDJPY')} → TANKAN={_s('BOJ_TANKAN_BCI')}",
            "r": "E1 强相关",
            "n": "实时",
            "window": "日频/季频",
            "qb_source": "BOJ 日本央行 + MOF + Fed",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "Fed WALCL & TGA & ON RRP -> 银行准备金 WRESBAL -> HY/IG OAS & NFCI",
            "channel": f"美元准备金与信用利差传导 | WALCL={_s('FED_WALCL')} / TGA={_s('FED_TGA')} → 准备金={_s('FED_RESERVES')} → HY OAS={_s('FED_HY_OAS')}",
            "r": "E1 流动性主锚",
            "n": "实时",
            "window": "周频/日频",
            "qb_source": "Federal Reserve H.4.1",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "美国核心 PCE / 欧元区 HICP -> 10Y TIPS 实际利率 & ECB DFR -> 房地产与工业产出",
            "channel": f"通胀—实际利率—实体传导 | 核心PCE={_s('FED_CORE_PCE')} / 欧元区HICP={_s('EUROSTAT_HICP_YOY')} → 10Y TIPS={_s('FED_TIPS_10Y')} / ECB DFR={_s('ECB_DFR_RATE')}",
            "r": "E1 宏观主线",
            "n": "实时",
            "window": "月频/日频",
            "qb_source": "Fed + ECB + Eurostat",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "BIS 全球政策利率 (WS_CBPOL) -> 私营部门偿债率 (WS_DSR) -> 实际住宅房价 (WS_SPP)",
            "channel": f"全球金融周期与债务传导 | 偿债率: 美={_s('BIS_DSR_US')}/中={_s('BIS_DSR_CN')}/港={_s('BIS_DSR_HK')} → 房价指数: 美={_s('BIS_PROP_US')}/港={_s('BIS_PROP_HK')}",
            "r": "E1 跨国周期",
            "n": "实时",
            "window": "季频",
            "qb_source": "BIS 国际清算银行 SDMX",
            "evidence_level": "E1 强实证支持",
        },
    ]


def run_macro_update_with_progress(group: str = "all", progress_cb: Any = None) -> str:
    """带进度条执行五大央行实时全量拉取 + 上游采集器增量更新 + 研究快照构建"""
    logs: list[str] = []

    def _emit(pct: int, msg: str) -> None:
        logs.append(f"[{pct}%] {msg}")
        if callable(progress_cb):
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    _emit(10, "正在并发拉取五大央行 (HKMA / BOJ / Fed / ECB / BIS / IMF / Eurostat) 全维度实时数据...")
    cb_payload = fetch_all_central_banks(force=True)
    m_cnt = len(cb_payload.get("metrics") or [])
    _emit(35, f"五大央行与国际组织数据同步完成，共获取 {m_cnt} 项实时指标并写入本地缓存。")

    if group == "central_banks":
        _emit(100, f"五大央行全维度数据更新完成 ({m_cnt} 项指标)。")
        return "\n".join(logs)

    script_map = {
        "all": [
            ("全球市场采集", "scripts/global_market_collector.py"),
            ("A股港股与国内宏观采集", "scripts/china_market_collector.py"),
            ("美国美联储宏观采集", "scripts/macro_collector.py"),
            ("利率预期与实体经济采集", "scripts/rate_expectations.py"),
            ("日本利率与国债收益率曲线采集", "scripts/japan_rate_collector.py"),
            ("日本市场采集", "scripts/jp_market_collector.py"),
            ("欧元区市场与欧洲央行采集", "scripts/ea_market_collector.py"),
        ],
        "us_macro": [
            ("美国美联储宏观采集", "scripts/macro_collector.py"),
            ("利率预期与实体经济采集", "scripts/rate_expectations.py"),
        ],
        "cn_hk": [
            ("A股港股与国内宏观采集", "scripts/china_market_collector.py"),
        ],
        "jp_ea": [
            ("日本利率与国债收益率曲线采集", "scripts/japan_rate_collector.py"),
            ("日本市场采集", "scripts/jp_market_collector.py"),
            ("欧元区市场与欧洲央行采集", "scripts/ea_market_collector.py"),
        ],
        "global": [
            ("全球市场采集", "scripts/global_market_collector.py"),
            ("Shiller 估值采集", "scripts/shiller_collector.py"),
        ],
    }
    selected = script_map.get(group, script_map["all"])
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    active_proxy, bypass_sys_proxy = _active_proxy_for_subprocesses()
    total_s = len(selected)
    for idx, (label, rel_script) in enumerate(selected, start=1):
        pct = 35 + int(idx * 50 / max(1, total_s))
        _emit(pct, f"正在执行 {label} ({rel_script})...")
        cmd = (
            [sys.executable, "--mode", "script", rel_script]
            if getattr(sys, "frozen", False)
            else [sys.executable, str(BASE_DIR / rel_script)]
        )
        child_env = os.environ.copy()
        if "china_market_collector" not in rel_script:
            if active_proxy and active_proxy.startswith("http"):
                child_env["HTTP_PROXY"] = active_proxy
                child_env["HTTPS_PROXY"] = active_proxy
                child_env["YF_PROXY"] = active_proxy
                child_env.pop("NO_PROXY", None)
                child_env.pop("no_proxy", None)
            elif bypass_sys_proxy:
                for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                    child_env.pop(k, None)
                child_env["NO_PROXY"] = "*"
                child_env["no_proxy"] = "*"
        try:
            p = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                creationflags=no_win,
            )
            status_tag = "成功" if p.returncode == 0 else f"返回码 {p.returncode}"
            logs.append(f"  ↳ {label}: {status_tag}")
        except Exception as exc:
            logs.append(f"  ↳ {label} 异常: {exc}")

    _emit(90, "正在构建/修订今日研究快照 (snapshot_builder.py)...")
    snap_cmd = (
        [sys.executable, "--mode", "script", "scripts/snapshot_builder.py", "--allow-revision", "--revision-reason", "desktop_incremental_update"]
        if getattr(sys, "frozen", False)
        else [sys.executable, str(BASE_DIR / "scripts/snapshot_builder.py"), "--allow-revision", "--revision-reason", "desktop_incremental_update"]
    )
    try:
        subprocess.run(
            snap_cmd,
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            creationflags=no_win,
        )
    except Exception:
        pass
    _emit(100, f"全量更新完成（五大央行 {m_cnt} 项指标 + 日度通道与研究快照已同步）。")
    return "\n".join(logs)


# ---------------------------------------------------------------------------
# 3. Data Source Registry & Individual / Batch Connectivity Tests
# ---------------------------------------------------------------------------

def list_data_sources() -> list[dict[str, Any]]:
    cfg = load_data_source_config()
    return [
        {"id": "hkma", "name": "HKMA 香港金管局 (港元利率/汇率/总结余/存款/按揭)", "configured": True, "base_url": cfg.get("HKMA_ENDPOINT")},
        {"id": "boj", "name": "BOJ 日本央行 (日元利率/JGB曲线/总资产/TANKAN/GDP/CPI)", "configured": True, "base_url": cfg.get("BOJ_ENDPOINT")},
        {"id": "boj_estat", "name": "日本财务省 MOF / 统计局 (JGB实时国债收益率曲线)", "configured": True, "base_url": cfg.get("BOJ_ESTAT_ENDPOINT")},
        {"id": "fed", "name": "Federal Reserve 美国美联储 (利率/M2/H.4.1/通胀/就业/GDP)", "configured": True, "base_url": cfg.get("FED_ENDPOINT")},
        {"id": "fred", "name": "FRED 宏观数据库 (支持免Key公开通道 + API Key双模式)", "configured": True, "base_url": cfg.get("FRED_BASE_URL")},
        {"id": "ecb", "name": "European Central Bank 欧洲央行 (欧元利率/M3/总资产/HICP/GDP)", "configured": True, "base_url": cfg.get("ECB_EUROSTAT_ENDPOINT")},
        {"id": "eurostat", "name": "Eurostat 欧盟统计局 (欧元区 HICP 通胀与宏观统计 JSON-stat)", "configured": True, "base_url": cfg.get("EUROSTAT_BASE_URL")},
        {"id": "bis", "name": "BIS 国际清算银行 (政策利率/REER/信贷杠杆率/房价指数/偿债率)", "configured": True, "base_url": cfg.get("BIS_ENDPOINT")},
        {"id": "imf", "name": "IMF 国际货币基金组织 (WEO DataMapper 全球宏观增长预测)", "configured": True, "base_url": cfg.get("IMF_BASE_URL")},
        {"id": "worldbank", "name": "World Bank 世界银行 (全球主要经济体宏观增长与结构指标)", "configured": True, "base_url": cfg.get("WORLDBANK_BASE_URL")},
        {"id": "akshare", "name": "AkShare (中国央行LPR/SHIBOR/社融/A股/港股免密钥通道)", "configured": str(cfg.get("AKSHARE_ENABLED", "true")).lower() == "true", "base_url": "akshare://cn-hk-macro"},
        {"id": "yfinance", "name": "Yahoo Finance (全球股指/大宗商品/跨市场汇率/美债期货)", "configured": str(cfg.get("YFINANCE_ENABLED", "true")).lower() == "true", "base_url": "https://query1.finance.yahoo.com"},
        {"id": "tushare", "name": "Tushare Pro (中国金融终端，未配Token时自动由AkShare承接)", "configured": bool(cfg.get("TUSHARE_TOKEN")), "base_url": "https://api.tushare.pro"},
        {"id": "finnhub", "name": "Finnhub Market API (可选美股与全球新闻增强)", "configured": bool(cfg.get("FINNHUB_API_KEY")), "base_url": "https://finnhub.io/api/v1"},
        {"id": "alphavantage", "name": "Alpha Vantage API (可选外汇与宏观高频增强)", "configured": bool(cfg.get("ALPHAVANTAGE_API_KEY")), "base_url": "https://www.alphavantage.co"},
    ]


def test_data_source(source_id: str) -> dict[str, Any]:
    cfg = load_data_source_config()

    if source_id in ("network", "proxy"):
        return diagnose_network()

    if source_id in ("hkma", "boj", "fed", "ecb", "bis"):
        fn_map = {
            "hkma": fetch_hkma_all,
            "boj": fetch_boj_all,
            "fed": fetch_fed_all,
            "ecb": fetch_ecb_all,
            "bis": fetch_bis_all,
        }
        res = fn_map[source_id](timeout=20.0 if source_id == "bis" else 16.0)
        m_list = list((res.get("metrics") or {}).values())
        errs = res.get("errors") or []
        sample = " | ".join(f"{x['label']}: {x['value']}{x['unit']} ({x['date']})" for x in m_list[:4])
        msg = f"OK (200, {res.get('latency_ms', 0)}ms) — 已成功拉取 {len(m_list)} 项指标 [{sample}]"
        if res.get("ok") and errs:
            msg += f" (另有 {len(errs)} 项拉取失败: {_compact_errors(errs)[:300]})"
        if not res.get("ok"):
            msg = _compact_errors(errs) or "连接失败"
            try:
                cached = load_cached_central_banks() or {}
                bank_cache = (cached.get("banks") or {}).get(source_id) or {}
                n_cached = len(bank_cache.get("metrics") or [])
                if n_cached:
                    msg += f" | 已回退本地缓存 {n_cached} 项指标 (缓存时间 {bank_cache.get('cached_at') or cached.get('updated_at', '未知')})"
            except Exception:
                pass
        return {"id": source_id, "ok": bool(res.get("ok")), "status": 200 if res.get("ok") else 500, "message": msg, "metrics": m_list}

    if source_id == "boj_estat":
        mof_url = _endpoint("BOJ_ESTAT_ENDPOINT")
        ok, code, body, ms = _http_get_text(mof_url, timeout=14.0)
        if ok and "Date" in body:
            return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 日本财务省 JGB 实时国债收益率曲线正常"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "eurostat":
        eu_url = _endpoint("EUROSTAT_BASE_URL")
        ok, code, body, ms = _http_get_text(eu_url, timeout=14.0)
        if ok:
            try:
                eu = json.loads(body)
                time_idx = eu["dimension"]["time"]["category"]["index"]
                vals = eu["value"]
                pts = [(p, float(vals[str(i)])) for p, i in sorted(time_idx.items(), key=lambda x: x[1]) if str(i) in vals]
                latest_s = f"{pts[-1][1]}% @ {pts[-1][0]}" if pts else "JSON-stat 2.0"
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 欧元区 HICP 同比通胀率 = {latest_s}"}
            except Exception:
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms)"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "imf":
        imf_url = _endpoint("IMF_BASE_URL")
        ok, code, body, ms = _http_get_text(imf_url, timeout=16.0)
        if ok:
            try:
                imf_vals = json.loads(body).get("values", {}).get("NGDP_RPCH", {})
                us_26 = imf_vals.get("USA", {}).get("2026", "—")
                cn_26 = imf_vals.get("CHN", {}).get("2026", "—")
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — IMF WEO 2026 GDP 增速预测: 美国 {us_26}% / 中国 {cn_26}%"}
            except Exception:
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms)"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "worldbank":
        wb_url = _endpoint("WORLDBANK_BASE_URL")
        ok, code, body, ms = _http_get_text(wb_url, timeout=16.0)
        if ok:
            return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 世界银行宏观 GDP 数据库连接正常"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "fred":
        key = cfg.get("FRED_API_KEY", "").strip()
        if key:
            url = f"{cfg.get('FRED_BASE_URL', 'https://api.stlouisfed.org/fred').rstrip('/')}/series?series_id=DGS10&api_key={urllib.parse.quote(key)}&file_type=json"
            ok, code, msg = _probe_http(url)
            if ok:
                return {"id": source_id, "ok": True, "status": code, "message": f"{msg} — FRED API Key 验证通过"}
        ok, code, body, ms = _http_get_text(_fred_csv_url("DFF", "2025-01-01"), timeout=14.0)
        if ok:
            pts = _parse_fred_csv(body, max_points=5)
            if pts:
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 美联储免密钥公开 CSV 通道已激活 (最新 EFFR={pts[-1][1]}% @ {pts[-1][0]})"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "akshare":
        _ensure_pyarrow_compat()
        try:
            import akshare as ak  # noqa: F401
            ver = getattr(ak, "__version__", "installed")
            return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200) — AkShare ({ver}) 模块与 pyarrow 兼容层就绪，中国央行/A股/港股免密钥采集可用"}
        except Exception as exc:
            return {"id": source_id, "ok": False, "status": 500, "message": f"akshare error: {exc}"}

    if source_id == "yfinance":
        url = "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?interval=1d&range=5d"
        ok, code, msg = _probe_http(url, headers={"User-Agent": APP_UA})
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    if source_id == "tushare":
        has_tok = bool(cfg.get("TUSHARE_TOKEN", "").strip())
        return {
            "id": source_id,
            "ok": True,
            "status": 200,
            "message": "Token configured (Tushare Pro 已就绪)" if has_tok else "OK (未配 Token 时自动由 AkShare 免费通道承接中国宏观与A股港股数据)",
        }

    if source_id == "finnhub":
        key = cfg.get("FINNHUB_API_KEY", "").strip()
        if not key:
            return {"id": source_id, "ok": True, "status": 200, "message": "OK (可选增强源，未配置 Key 时使用 Yahoo Finance / 美联储官方主源)"}
        url = f"https://finnhub.io/api/v1/quote?symbol=SPY&token={urllib.parse.quote(key)}"
        ok, code, msg = _probe_http(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    if source_id == "alphavantage":
        key = cfg.get("ALPHAVANTAGE_API_KEY", "").strip()
        if not key:
            return {"id": source_id, "ok": True, "status": 200, "message": "OK (可选增强源，未配置 Key 时使用五大央行与 Yahoo Finance 主源)"}
        url = f"https://www.alphavantage.co/query?function=GLOBAL_QUOTE&symbol=IBM&apikey={urllib.parse.quote(key)}"
        ok, code, msg = _probe_http(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    if source_id == "custom":
        url = (cfg.get("CUSTOM_DATA_ENDPOINT") or cfg.get("CUSTOM_SOURCE_URL") or "").strip()
        if not url:
            return {"id": source_id, "ok": True, "status": 200, "message": "未配置自定义扩展 URL (可选)"}
        ok, code, msg = _probe_http(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    return {"id": source_id, "ok": False, "message": f"Unknown data source: {source_id}"}


def test_all_data_sources() -> list[dict[str, Any]]:
    ids = [
        "hkma", "boj", "boj_estat", "fed", "fred", "ecb", "eurostat",
        "bis", "imf", "worldbank", "akshare", "tushare", "yfinance",
        "finnhub", "alphavantage",
    ]
    load_data_source_config()
    _reset_network_routes()
    # 先做一次线路诊断: 结果置顶展示，且探测到的可用线路会被后续各数据源复用
    try:
        net = diagnose_network()
    except Exception as exc:
        net = {"id": "network", "ok": False, "message": f"网络诊断异常: {exc}"}
    results_map: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        fut_map = {pool.submit(test_data_source, sid): sid for sid in ids}
        for fut in as_completed(fut_map):
            sid = fut_map[fut]
            try:
                results_map[sid] = fut.result()
            except Exception as exc:
                results_map[sid] = {"id": sid, "ok": False, "message": str(exc)}
    return [net] + [results_map[sid] for sid in ids if sid in results_map]


CENTRAL_BANK_INDICATOR_CATALOG: list[dict[str, str]] = [
    # HKMA 香港金管局 (14项)
    {"id": "HKMA_BASE_RATE", "name": "香港金管局贴现窗基本利率 (Base Rate)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-interbank-liquidity", "status": "active"},
    {"id": "HKMA_HIBOR_ON", "name": "香港隔夜 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_HIBOR_1M", "name": "香港 1 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_HIBOR_3M", "name": "香港 3 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_HIBOR_12M", "name": "香港 12 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_USDHKD", "name": "美元兑港元汇率 (USD/HKD)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/er-eeri-daily", "status": "active"},
    {"id": "HKMA_CNYHKD", "name": "人民币兑港元汇率 (CNY/HKD)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/er-eeri-daily", "status": "active"},
    {"id": "HKMA_EERI", "name": "香港港汇贸易加权名义有效汇率指数 (EERI)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/er-eeri-daily", "status": "active"},
    {"id": "HKMA_AGGR_BAL", "name": "香港银行体系总结余 (Aggregate Balance)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-monetary-base", "status": "active"},
    {"id": "HKMA_MONETARY_BASE", "name": "香港港元货币基础总额 (Monetary Base)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-monetary-base", "status": "active"},
    {"id": "HKMA_EFBN_OUTSTANDING", "name": "香港未偿还外汇基金票据及债券总额", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-monetary-base", "status": "active"},
    {"id": "HKMA_DEPOSITS_TOTAL", "name": "香港认可机构客户存款总额 (港元+外币)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "customer-deposits-by-type-hkd-fc", "status": "active"},
    {"id": "HKMA_MORTGAGE_OUTSTANDING", "name": "香港未偿还住宅按揭贷款总额", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "residential-mortgage-survey", "status": "active"},
    {"id": "HKMA_MORTGAGE_DELINQUENCY", "name": "香港住宅按揭贷款拖欠比率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "residential-mortgage-survey", "status": "active"},
    # BOJ 日本央行 & 财务省 (12项)
    {"id": "BOJ_CALL_RATE", "name": "日本央行无担保隔夜拆借利率 (TONA)", "region": "JP", "primary": "BOJ 日本央行 API", "fallback": "IRSTCI01JPM156N", "status": "active"},
    {"id": "BOJ_JGB_2Y", "name": "日本 2 年期国债收益率 (JGB 2Y)", "region": "JP", "primary": "BOJ / 日本财务省 MOF", "fallback": "jgbcme.csv (2Y)", "status": "active"},
    {"id": "BOJ_JGB_10Y", "name": "日本 10 年期国债收益率 (JGB 10Y)", "region": "JP", "primary": "BOJ / 日本财务省 MOF", "fallback": "jgbcme.csv (10Y)", "status": "active"},
    {"id": "BOJ_JGB_30Y", "name": "日本 30 年期国债收益率 (JGB 30Y)", "region": "JP", "primary": "BOJ / 日本财务省 MOF", "fallback": "jgbcme.csv (30Y)", "status": "active"},
    {"id": "BOJ_TOTAL_ASSETS", "name": "日本央行总资产 / 货币基础规模", "region": "JP", "primary": "BOJ 日本央行 API", "fallback": "JPNASSETS", "status": "active"},
    {"id": "BOJ_TANKAN_BCI", "name": "日本企业短观景气信心指数 (TANKAN/BCI)", "region": "JP", "primary": "BOJ 日本央行 / OECD", "fallback": "CSCICP03JPM665S", "status": "active"},
    {"id": "BOJ_USDJPY", "name": "美元兑日元即期汇率 (USD/JPY)", "region": "JP", "primary": "BOJ 日本央行", "fallback": "DEXJPUS", "status": "active"},
    {"id": "BOJ_REAL_GDP", "name": "日本实际国内生产总值 (Real GDP)", "region": "JP", "primary": "BOJ / 日本内阁府", "fallback": "JPNRGDPEXP", "status": "active"},
    {"id": "BOJ_CPI_INDEX", "name": "日本全国消费者物价指数 (CPI)", "region": "JP", "primary": "BOJ / 日本总务省统计局", "fallback": "JPNCPIALLMINMEI", "status": "active"},
    {"id": "BOJ_UNEMPLOYMENT", "name": "日本全国失业率", "region": "JP", "primary": "BOJ / 日本统计局", "fallback": "LRUN64TTJPM156S", "status": "active"},
    {"id": "BOJ_IND_PROD", "name": "日本工业生产总指数", "region": "JP", "primary": "BOJ / 经产省", "fallback": "JPNPROINDMISMEI", "status": "active"},
    {"id": "BOJ_EXPORTS", "name": "日本商品出口总额", "region": "JP", "primary": "BOJ / 财务省贸易统计", "fallback": "XTEXVA01JPM667S", "status": "active"},
    # Federal Reserve 美国美联储 (22项)
    {"id": "FED_EFFR", "name": "美联储有效联邦基金利率 (EFFR)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DFF", "status": "active"},
    {"id": "FED_SOFR", "name": "美国担保隔夜融资利率 (SOFR)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "SOFR", "status": "active"},
    {"id": "FED_UST_2Y", "name": "美国 2 年期国债收益率 (UST 2Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DGS2", "status": "active"},
    {"id": "FED_UST_10Y", "name": "美国 10 年期国债收益率 (UST 10Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DGS10", "status": "active"},
    {"id": "FED_UST_30Y", "name": "美国 30 年期国债收益率 (UST 30Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DGS30", "status": "active"},
    {"id": "FED_CURVE_10Y2Y", "name": "美债 10Y-2Y 收益率曲线斜率", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "T10Y2Y", "status": "active"},
    {"id": "FED_TIPS_10Y", "name": "美国 10 年期实际利率 (TIPS 10Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DFII10", "status": "active"},
    {"id": "FED_BEI_10Y", "name": "美国 10 年期盈亏平衡通胀率 (BEI 10Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "T10YIE", "status": "active"},
    {"id": "FED_M2_SL", "name": "美国 M2 广义货币供应量", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "M2SL", "status": "active"},
    {"id": "FED_WALCL", "name": "美联储资产负债表总资产 (H.4.1 WALCL)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "WALCL", "status": "active"},
    {"id": "FED_RRP", "name": "美联储隔夜逆回购规模 (ON RRP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "RRPONTSYD", "status": "active"},
    {"id": "FED_TGA", "name": "美国财政部一般账户余额 (TGA)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "WTREGEN", "status": "active"},
    {"id": "FED_RESERVES", "name": "美国银行体系准备金总额 (WRESBAL)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "WRESBAL", "status": "active"},
    {"id": "FED_HY_OAS", "name": "美国高收益债信用利差 (HY OAS)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "BAMLH0A0HYM2", "status": "active"},
    {"id": "FED_IG_OAS", "name": "美国投资级企业债信用利差 (IG OAS)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "BAMLC0A0CM", "status": "active"},
    {"id": "FED_NFCI", "name": "芝加哥联储国家金融条件指数 (NFCI)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "NFCI", "status": "active"},
    {"id": "FED_CORE_PCE", "name": "美国核心 PCE 物价指数 (美联储首选通胀锚)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "PCEPILFE", "status": "active"},
    {"id": "FED_CPI", "name": "美国全城市消费者物价指数 (CPI)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "CPIAUCSL", "status": "active"},
    {"id": "FED_REAL_GDP", "name": "美国实际国内生产总值 (Real GDP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "GDPC1", "status": "active"},
    {"id": "FED_UNRATE", "name": "美国全国失业率 (U-3)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "UNRATE", "status": "active"},
    {"id": "FED_NFP", "name": "美国非农就业总人数 (NFP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "PAYEMS", "status": "active"},
    {"id": "FED_CASE_SHILLER", "name": "标普 Case-Shiller 全美房价指数", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "CSUSHPINSA", "status": "active"},
    # ECB 欧洲央行 & Eurostat (11项)
    {"id": "ECB_DFR_RATE", "name": "欧洲央行存款便利利率 (DFR)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "ECBDFR", "status": "active"},
    {"id": "ECB_MRO_RATE", "name": "欧洲央行主要再融资利率 (MRO)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "ECBMRRFR", "status": "active"},
    {"id": "ECB_LONG_YIELD", "name": "欧元区 10 年期公债基准收益率", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "IRLTLT01EZM156N", "status": "active"},
    {"id": "ECB_EURUSD", "name": "欧元兑美元汇率 (EUR/USD)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "DEXUSEU", "status": "active"},
    {"id": "ECB_M3_SUPPLY", "name": "欧元区 M3 广义货币供应量", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "MABMM301EZM189S", "status": "active"},
    {"id": "ECB_TOTAL_ASSETS", "name": "欧元体系合并资产负债表总额", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "ECBASSETSW", "status": "active"},
    {"id": "EUROSTAT_HICP_YOY", "name": "欧元区 HICP 调和CPI同比通胀率", "region": "EA", "primary": "Eurostat 欧盟统计局 API", "fallback": "prc_hicp_manr", "status": "active"},
    {"id": "ECB_HICP_INDEX", "name": "欧元区 HICP 调和消费者物价总指数", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "CP0000EZ19M086NEST", "status": "active"},
    {"id": "ECB_REAL_GDP", "name": "欧元区实际国内生产总值 (Real GDP)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "CLVMNACSCAB1GQEA19", "status": "active"},
    {"id": "ECB_UNRATE", "name": "欧元区调和失业率", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "LRHUTTTTEZM156S", "status": "active"},
    {"id": "ECB_INDPRO", "name": "欧元区工业生产指数同比增速", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "EA19PRINTO01GYSAM", "status": "active"},
    # BIS 国际清算银行 & IMF (18项)
    {"id": "BIS_CBPOL_US", "name": "BIS 美国央行政策利率", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.US)", "status": "active"},
    {"id": "BIS_CBPOL_XM", "name": "BIS 欧元区央行政策利率", "region": "EA", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.XM)", "status": "active"},
    {"id": "BIS_CBPOL_JP", "name": "BIS 日本央行政策利率", "region": "JP", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.JP)", "status": "active"},
    {"id": "BIS_CBPOL_CN", "name": "BIS 中国央行政策利率", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.CN)", "status": "active"},
    {"id": "BIS_REER_US", "name": "BIS 美元实际有效汇率指数 (REER)", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.US)", "status": "active"},
    {"id": "BIS_REER_XM", "name": "BIS 欧元实际有效汇率指数 (REER)", "region": "EA", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.XM)", "status": "active"},
    {"id": "BIS_REER_JP", "name": "BIS 日元实际有效汇率指数 (REER)", "region": "JP", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.JP)", "status": "active"},
    {"id": "BIS_REER_CN", "name": "BIS 人民币实际有效汇率指数 (REER)", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.CN)", "status": "active"},
    {"id": "BIS_REER_HK", "name": "BIS 港元实际有效汇率指数 (REER)", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.HK)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_US", "name": "BIS 美国私营部门总信贷/GDP 比率", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.US.P)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_CN", "name": "BIS 中国私营部门总信贷/GDP 比率", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.CN.P)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_HK", "name": "BIS 中国香港私营部门总信贷/GDP 比率", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.HK.P)", "status": "active"},
    {"id": "BIS_PROP_US", "name": "BIS 美国实际住宅房地产价格指数", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_SPP (Q.US.R.628)", "status": "active"},
    {"id": "BIS_PROP_CN", "name": "BIS 中国实际住宅房地产价格指数", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_SPP (Q.CN.R.628)", "status": "active"},
    {"id": "BIS_PROP_HK", "name": "BIS 中国香港实际住宅房地产价格指数", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_SPP (Q.HK.R.628)", "status": "active"},
    {"id": "BIS_DSR_US", "name": "BIS 美国私营非金融部门偿债率 (DSR)", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_DSR (Q.US.P)", "status": "active"},
    {"id": "BIS_DSR_CN", "name": "BIS 中国私营非金融部门偿债率 (DSR)", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_DSR (Q.CN.P)", "status": "active"},
    {"id": "BIS_DSR_HK", "name": "BIS 中国香港私营非金融部门偿债率 (DSR)", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_DSR (Q.HK.P)", "status": "active"},
]


def load_metric_registry_summary() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = list(CENTRAL_BANK_INDICATOR_CATALOG)
    seen = {r["id"] for r in rows}
    reg_path = BASE_DIR / "config" / "metric_registry.json"
    if not reg_path.is_file() and getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        reg_path = Path(sys._MEIPASS) / "config" / "metric_registry.json"
    if not reg_path.is_file():
        return rows
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        metrics = data.get("metrics", data) if isinstance(data, dict) else data
        if isinstance(metrics, dict):
            for mid, info in metrics.items():
                if mid in seen or not isinstance(info, dict):
                    continue
                rows.append({
                    "id": mid,
                    "name": info.get("display_name") or info.get("name_cn") or info.get("label") or info.get("name") or mid,
                    "region": info.get("region") or info.get("economy") or "GLOBAL",
                    "primary": info.get("primary_source") or info.get("source") or "FRED/Yahoo",
                    "fallback": info.get("fallback_source") or info.get("frequency") or "Cache / Secondary API",
                    "status": info.get("status") or "active",
                })
        elif isinstance(metrics, list):
            for info in metrics:
                if not isinstance(info, dict):
                    continue
                mid = str(info.get("metric_id") or info.get("id") or "")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                rows.append({
                    "id": mid,
                    "name": info.get("display_name") or info.get("name_cn") or info.get("name") or mid,
                    "region": info.get("economy") or info.get("region") or "GLOBAL",
                    "primary": info.get("source") or info.get("primary_source") or "FRED/Yahoo",
                    "fallback": info.get("frequency") or info.get("fallback_source") or "daily",
                    "status": info.get("status") or "active",
                })
    except Exception:
        pass
    return rows


def get_registry_source_mapping() -> list[dict[str, Any]]:
    """GUI 兼容入口: 返回包含五大央行 77+ 核心指标与上游注册表的完整指标映射表"""
    return load_metric_registry_summary()


def run_macro_update(group: str = "all", progress_cb: Any = None) -> str:
    """兼容别名: 本地 API (POST /api/datasources {"action": "update"}) 等旧调用方使用。"""
    return run_macro_update_with_progress(group=group, progress_cb=progress_cb)
