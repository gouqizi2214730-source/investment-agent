"""Pure-stdlib RFC 1928 SOCKS5 & SOCKS4a client with HTTP/HTTPS tunneling and redirect support."""
from __future__ import annotations

import http.client
import socket
import ssl
import struct
import urllib.error
import urllib.parse
from typing import Any


class TransportConnError(Exception):
    """Connection-layer failure (no HTTP response received); eligible for retry or route switch."""


def decode_response_body(raw: bytes) -> str:
    """Decode HTTP payload bytes as UTF-8 with Shift-JIS fallback (for Japanese MOF CSV)."""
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


def socks5_connect(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    timeout: float,
    username: str | None = None,
    password: str | None = None,
) -> socket.socket:
    """Pure-stdlib RFC 1928 SOCKS5 connect with remote DNS resolution (ATYP=DOMAINNAME)."""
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


def socks4a_connect(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    timeout: float,
) -> socket.socket:
    """Pure-stdlib SOCKS4a connect with remote DNS resolution."""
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


def fetch_via_socks(
    url: str,
    headers: dict[str, str],
    timeout: float,
    proxy_url: str,
    *,
    ssl_verified_ctx: ssl.SSLContext,
    ssl_unverified_ctx: ssl.SSLContext,
) -> tuple[int, str]:
    """Perform HTTP(S) GET via SOCKS5 / SOCKS4a proxy with redirect & TLS fallback handling."""
    pp = urllib.parse.urlsplit(proxy_url)
    proxy_host = pp.hostname
    proxy_port = pp.port or 1080
    if not proxy_host:
        raise TransportConnError(f"Invalid SOCKS proxy URL: {proxy_url}")
    proxy_scheme = pp.scheme.lower()
    username = urllib.parse.unquote(pp.username) if pp.username is not None else None
    password = urllib.parse.unquote(pp.password) if pp.password is not None else None

    cur_url = url
    for _redirect in range(6):
        tp = urllib.parse.urlsplit(cur_url)
        target_scheme = tp.scheme.lower()
        target_host = tp.hostname
        if not target_host or target_scheme not in ("http", "https"):
            raise TransportConnError(f"Unsupported URL for SOCKS proxy: {cur_url}")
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
                    sock = socks4a_connect(proxy_host, proxy_port, target_host, target_port, timeout)
                else:
                    sock = socks5_connect(
                        proxy_host, proxy_port, target_host, target_port, timeout, username, password
                    )
                if target_scheme == "https":
                    ctx = ssl_verified_ctx if verified else ssl_unverified_ctx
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
            raise TransportConnError(str(last_exc)) from last_exc
        if status in (301, 302, 303, 307, 308) and resp_headers is not None:
            loc = resp_headers.get("Location")
            if loc:
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
        if status >= 400:
            raise urllib.error.HTTPError(cur_url, status, reason, resp_headers, None)
        return status, decode_response_body(raw)
    raise TransportConnError("Too many redirects")
