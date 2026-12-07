#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for data_sources.py network routing, SOCKS5 support, UA rotation,
non-poisoning retry behavior, error compaction, and cache-preserving fallback.

100% offline: uses local loopback HTTP/SOCKS5/broken-proxy servers and unittest mocks.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import data_sources as ds  # noqa: E402


class _MiniHTTPServer:
    """Minimal loopback HTTP server for offline tests."""

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_MiniHTTPServer":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _BrokenProxyServer:
    """Accepts TCP connections, reads request bytes, and immediately closes with no response
    — reproducing '<urlopen error Remote end closed connection without response>'."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self.hits = 0
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.hits += 1
            try:
                conn.settimeout(1.0)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
            finally:
                conn.close()

    def __enter__(self) -> "_BrokenProxyServer":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=1.0)


class _MiniSocks5Server:
    """Minimal loopback SOCKS5 (no-auth, DOMAINNAME + IPv4) server that forwards to target."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self.connected_targets: list[tuple[str, int]] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)

    @staticmethod
    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(3.0)
            hdr = self._recv_exact(client, 2)
            if hdr[0] != 5:
                # Non-SOCKS client (e.g. HTTP CONNECT sent to SOCKS port): close immediately!
                return
            self._recv_exact(client, hdr[1])
            client.sendall(b"\x05\x00")
            ver, cmd, _rsv, atyp = self._recv_exact(client, 4)
            if ver != 5 or cmd != 1:
                return
            if atyp == 1:
                host = socket.inet_ntoa(self._recv_exact(client, 4))
            elif atyp == 3:
                alen = self._recv_exact(client, 1)[0]
                host = self._recv_exact(client, alen).decode("ascii")
            else:
                return
            port = struct.unpack("!H", self._recv_exact(client, 2))[0]
            self.connected_targets.append((host, port))
            upstream = socket.create_connection((host, port), timeout=3.0)
            client.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", 0))

            def _pipe(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while True:
                        data = src.recv(4096)
                        if not data:
                            break
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
        except Exception:
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def __enter__(self) -> "_MiniSocks5Server":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=1.0)


class TestDataSourcesNetwork(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "GLOBAL_PROXY", "YF_PROXY", "YAHOO_PROXY",
                "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
            )
        }
        for k in self._saved_env:
            os.environ.pop(k, None)
        ds._reset_network_routes()

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        ds._reset_network_routes()

    def test_default_ua_is_not_fake_google_crawler(self) -> None:
        self.assertNotIn("Google-Agent", ds.DEFAULT_UA)
        self.assertNotIn("Googlebot", ds.DEFAULT_UA)
        self.assertIn("InvestmentAgent", ds.DEFAULT_UA)

    def test_normalize_proxy_fixes_loopback_https_scheme(self) -> None:
        self.assertEqual(ds._normalize_proxy("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(ds._normalize_proxy("https://127.0.0.1:7890/"), "http://127.0.0.1:7890")
        self.assertEqual(ds._normalize_proxy("https://localhost:7890"), "http://localhost:7890")
        self.assertEqual(ds._normalize_proxy("socks5://127.0.0.1:10808"), "socks5://127.0.0.1:10808")

    def test_broken_system_proxy_falls_back_to_direct(self) -> None:
        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"DATE,DFF\n2026-12-01,3.89\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniHTTPServer(_OkHandler) as srv, _BrokenProxyServer() as broken:
            with mock.patch.object(
                ds, "_system_proxies", return_value={"http": f"http://127.0.0.1:{broken.port}", "https": f"http://127.0.0.1:{broken.port}"}
            ), mock.patch.object(ds, "_detect_local_proxies", return_value=[]):
                ok, code, body, _ms = ds._http_get_text(f"http://127.0.0.1:{srv.port}/fred.csv", timeout=5.0)
                self.assertTrue(ok, msg=body)
                self.assertEqual(code, 200)
                self.assertIn("3.89", body)
                self.assertGreaterEqual(broken.hits, 1)
                self.assertEqual(ds.route_for_host("127.0.0.1"), "直连")

    def test_windows_socks4_registry_proxy_uses_pure_python_socks5(self) -> None:
        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b'{"ok": true, "via": "socks5"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniHTTPServer(_OkHandler) as srv, _MiniSocks5Server() as socks:
            # Simulate Python Windows getproxies_registry() rewriting socks= to socks4://
            with mock.patch.object(
                ds, "_system_proxies", return_value={"http": f"socks4://127.0.0.1:{socks.port}", "https": f"socks4://127.0.0.1:{socks.port}"}
            ), mock.patch.object(ds, "_detect_local_proxies", return_value=[]):
                ok, code, body, _ms = ds._http_get_text(f"http://127.0.0.1:{srv.port}/api", timeout=5.0)
                self.assertTrue(ok, msg=body)
                self.assertEqual(code, 200)
                self.assertIn("socks5", body)
                self.assertIn(("127.0.0.1", srv.port), socks.connected_targets)
                self.assertIn("SOCKS5", ds.route_for_host("127.0.0.1"))

    def test_loopback_http_proxy_actually_speaking_socks5_recovers(self) -> None:
        """If Windows ProxyServer=127.0.0.1:<socks_port> (no socks= prefix), urllib labels it http://
        and gets RemoteDisconnected on CONNECT; our fallback should retry the same port as SOCKS5."""

        class _OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"hello-socks-fallback"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniHTTPServer(_OkHandler) as srv, _MiniSocks5Server() as socks:
            os.environ["GLOBAL_PROXY"] = f"http://127.0.0.1:{socks.port}"
            with mock.patch.object(ds, "_system_proxies", return_value={}), mock.patch.object(
                ds, "_detect_local_proxies", return_value=[]
            ):
                ok, code, body, _ms = ds._http_get_text(f"http://127.0.0.1:{srv.port}/test", timeout=5.0)
                self.assertTrue(ok, msg=body)
                self.assertEqual(code, 200)
                self.assertEqual(body, "hello-socks-fallback")
                self.assertIn(("127.0.0.1", srv.port), socks.connected_targets)

    def test_ua_rotates_on_waf_403(self) -> None:
        seen_uas: list[str] = []

        class _WafHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                ua = self.headers.get("User-Agent", "")
                seen_uas.append(ua)
                if len(seen_uas) == 1:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = b"passed-on-second-ua"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniHTTPServer(_WafHandler) as srv:
            with mock.patch.object(ds, "_system_proxies", return_value={}), mock.patch.object(
                ds, "_detect_local_proxies", return_value=[]
            ):
                ok, code, body, _ms = ds._http_get_text(f"http://127.0.0.1:{srv.port}/waf", timeout=5.0)
                self.assertTrue(ok, msg=body)
                self.assertEqual(code, 200)
                self.assertEqual(body, "passed-on-second-ua")
                self.assertEqual(len(seen_uas), 2)
                self.assertNotEqual(seen_uas[0], seen_uas[1])

    def test_single_transient_error_on_proven_host_does_not_poison_cache(self) -> None:
        calls = 0

        def _fake_try(url: str, hdrs: dict, timeout: float, proxies: dict, rotate_ua: bool):
            nonlocal calls
            calls += 1
            # 1st call succeeds -> proves route
            if calls == 1:
                return "ok", 200, "first"
            # 2nd & 3rd calls (initial + 1 retry for second request) fail with timeout
            if calls in (2, 3):
                return "conn", 0, "timed out"
            # 4th call (next series on same host) must still attempt & succeed!
            return "ok", 200, "third"

        with mock.patch.object(ds, "_candidate_routes", return_value=[("直连", {})]), mock.patch.object(
            ds, "_try_route", side_effect=_fake_try
        ):
            ok1, _, b1, _ = ds._http_get_text("https://fred.stlouisfed.org/a", timeout=2.0)
            ok2, _, b2, _ = ds._http_get_text("https://fred.stlouisfed.org/b", timeout=2.0)
            ok3, _, b3, _ = ds._http_get_text("https://fred.stlouisfed.org/c", timeout=2.0)
            self.assertTrue(ok1)
            self.assertEqual(b1, "first")
            self.assertFalse(ok2)
            self.assertIn("timed out", b2)
            self.assertTrue(ok3, msg=f"Host should not have been poisoned; got: {b3}")
            self.assertEqual(b3, "third")

    def test_compact_errors_groups_duplicates(self) -> None:
        errs = [f"S{i}: <urlopen error Remote end closed connection without response>" for i in range(12)]
        out = ds._compact_errors(errs, limit=3)
        self.assertIn("S0, S1, S2 等 12 项", out)
        self.assertLess(len(out), 150)

    def test_fetch_all_central_banks_preserves_cache_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "cb.json"
            user_cache = Path(td) / "user_cb.json"
            seed = {
                "updated_at": "2026-12-06 10:00:00",
                "banks": {
                    "fed": {
                        "id": "fed",
                        "ok": True,
                        "metrics": [{"id": "FED_EFFR", "value": 3.89, "date": "2026-12-05"}],
                    }
                },
                "metrics": [{"id": "FED_EFFR", "value": 3.89, "date": "2026-12-05"}],
                "metrics_by_id": {"FED_EFFR": {"id": "FED_EFFR", "value": 3.89, "date": "2026-12-05"}},
            }
            cache_file.write_text(json.dumps(seed), encoding="utf-8")

            fail_res = lambda: {"id": "x", "ok": False, "metrics": {}, "errors": ["offline"]}  # noqa: E731
            with mock.patch.object(ds, "CB_CACHE_FILE", cache_file), mock.patch.object(
                ds, "USER_CB_CACHE_FILE", user_cache
            ), mock.patch.object(ds, "_CB_MEM_CACHE", None), mock.patch.object(
                ds, "fetch_hkma_all", side_effect=fail_res
            ), mock.patch.object(ds, "fetch_boj_all", side_effect=fail_res), mock.patch.object(
                ds, "fetch_fed_all", side_effect=fail_res
            ), mock.patch.object(ds, "fetch_ecb_all", side_effect=fail_res), mock.patch.object(
                ds, "fetch_bis_all", side_effect=fail_res
            ), mock.patch.object(ds, "sync_central_banks_to_daily_channels"):
                payload = ds.fetch_all_central_banks(force=True)
                self.assertIn("FED_EFFR", payload["metrics_by_id"])
                self.assertTrue(payload["metrics_by_id"]["FED_EFFR"].get("stale"))
                self.assertTrue(payload["banks"]["fed"].get("stale_from_cache"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
