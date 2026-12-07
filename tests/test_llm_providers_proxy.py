#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for llm_providers.py proxy bypass, error diagnostics,
and OpenAI-compatible parameter fallback."""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import unittest
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import llm_providers as lp  # noqa: E402


class _MiniServer:
    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_MiniServer":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class TestLLMProvidersProxy(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy", "GLOBAL_PROXY",
            )
        }
        for k in self._saved_env:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_is_local_url_covers_loopback_and_lan(self) -> None:
        for u in (
            "http://127.0.0.1:8765/v1",
            "http://localhost:11434/v1",
            "http://[::1]:8000/v1",
            "http://192.168.1.50:8765/v1",
            "http://10.0.0.5:8080/v1",
            "http://macmini.local:1234/v1",
        ):
            self.assertTrue(lp.is_local_url(u), msg=u)
        self.assertFalse(lp.is_local_url("https://api.openai.com/v1"))
        self.assertFalse(lp.is_local_url("https://api.deepseek.com/v1"))

    def test_local_endpoint_bypasses_system_proxy_returning_400_invalid_http_request(self) -> None:
        proxy_hits = 0

        class _RejectingProxy(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                nonlocal proxy_hits
                proxy_hits += 1
                self.send_response(400, "Invalid HTTP Request")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        class _LocalLLM(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                resp = {
                    "model": req_body.get("model", "local-model"),
                    "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniServer(_RejectingProxy) as proxy_srv, _MiniServer(_LocalLLM) as llm_srv:
            os.environ["HTTP_PROXY"] = f"http://127.0.0.1:{proxy_srv.port}"
            os.environ["HTTPS_PROXY"] = f"http://127.0.0.1:{proxy_srv.port}"

            # 1) Reproduce original failure with plain requests.post
            r_raw = requests.post(
                f"http://127.0.0.1:{llm_srv.port}/v1/chat/completions",
                json={"model": "local-model", "messages": [{"role": "user", "content": "hi"}]},
                timeout=5,
            )
            self.assertEqual(r_raw.status_code, 400)
            self.assertEqual(r_raw.reason, "Invalid HTTP Request")
            self.assertEqual(proxy_hits, 1)

            # 2) Fixed llm_providers bypasses proxy completely for 127.0.0.1
            res = lp.test_connection({
                "provider": "custom",
                "base_url": f"http://127.0.0.1:{llm_srv.port}/v1",
                "model": "local-model",
                "api_key": "",
            })
            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["reply"], "OK")
            self.assertEqual(proxy_hits, 1)  # proxy was NOT touched again

    def test_chat_completion_retries_minimal_payload_on_400_param_error(self) -> None:
        seen_payloads: list[dict] = []

        class _StrictGateway(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen_payloads.append(body)
                if "max_tokens" in body or "temperature" in body:
                    err = json.dumps({"error": {"message": "Unsupported parameter: max_tokens"}}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                raw = json.dumps({
                    "model": body["model"],
                    "choices": [{"message": {"role": "assistant", "content": "OK-minimal"}}],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniServer(_StrictGateway) as srv:
            res = lp.test_connection({
                "provider": "custom",
                "base_url": f"http://127.0.0.1:{srv.port}/v1",
                "model": "reasoning-1",
            })
            self.assertTrue(res["ok"], msg=res)
            self.assertEqual(res["reply"], "OK-minimal")
            self.assertEqual(len(seen_payloads), 2)
            self.assertNotIn("max_tokens", seen_payloads[1])

    def test_error_includes_server_body_and_available_models(self) -> None:
        class _WrongModelServer(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                raw = json.dumps({"data": [{"id": "gpt-4.1"}, {"id": "claude-sonnet-4"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                err = json.dumps({"error": {"message": "model 'local-model' not found"}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniServer(_WrongModelServer) as srv:
            res = lp.test_connection({
                "provider": "custom",
                "base_url": f"http://127.0.0.1:{srv.port}/v1",
                "model": "local-model",
            })
            self.assertFalse(res["ok"])
            self.assertIn("model 'local-model' not found", res["error"])
            self.assertIn("gpt-4.1", res["error"])

    def test_stream_chat_completion_bypasses_proxy_for_local(self) -> None:
        class _StreamServer(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                sse = (
                    'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
                    'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
                    'data: [DONE]\n\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

            def log_message(self, *args: object) -> None:
                pass

        with _MiniServer(_StreamServer) as srv:
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"  # unreachable proxy
            chunks: list[str] = []
            text = lp.stream_chat_completion(
                "hi",
                config={"provider": "custom", "base_url": f"http://127.0.0.1:{srv.port}/v1", "model": "m"},
                on_chunk=chunks.append,
                timeout=5,
            )
            self.assertEqual(text, "Hello")
            self.assertEqual(chunks, ["Hel", "lo"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
