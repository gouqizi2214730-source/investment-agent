"""Embedded local HTTP gateway exposing OpenAI-compatible chat, datasource control, and update check APIs."""
from __future__ import annotations

import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ia_desktop.llm.client import chat_completion
from ia_desktop.llm.presets import PROVIDER_PRESETS, list_provider_presets, resolve_llm_config

_MAX_BODY_BYTES = 10 * 1024 * 1024


def make_api_handler(default_config: dict[str, Any] | None = None):
    """Build a ``BaseHTTPRequestHandler`` subclass serving local desktop HTTP APIs."""
    class LocalAPIHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                cfg = default_config or resolve_llm_config()
                self._send_json(200, {"status": "ok", "provider": cfg.get("provider"), "model": cfg.get("model")})
                return
            if path == "/api/providers":
                self._send_json(200, {"providers": list_provider_presets()})
                return
            if path == "/v1/models":
                cfg = default_config or resolve_llm_config()
                models = [
                    {"id": cfg.get("model") or p.default_model, "object": "model", "owned_by": p.key}
                    for p in PROVIDER_PRESETS.values()
                    if p.default_model
                ]
                self._send_json(200, {"object": "list", "data": models})
                return
            if path == "/api/update/check":
                try:
                    import updater

                    self._send_json(200, updater.check_for_updates())
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return
            if path == "/api/datasources":
                try:
                    import data_sources

                    self._send_json(
                        200,
                        {
                            "datasources": data_sources.list_data_sources(),
                            "registry_mapping": data_sources.get_registry_source_mapping(),
                        },
                    )
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return
            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path not in ("/v1/chat/completions", "/api/datasources"):
                self._send_json(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length < 0 or length > _MAX_BODY_BYTES:
                    self._send_json(413, {"error": f"Invalid Content-Length: {length}"})
                    return
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw_body.decode("utf-8"))
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Request body must be a JSON object"})
                    return
                if path == "/api/datasources":
                    import data_sources

                    action = str(body.get("action", "save")).strip().lower()
                    if action == "save":
                        cfg_data = body.get("config") if isinstance(body.get("config"), dict) else body
                        save_fn = getattr(data_sources, "save_data_source_config", None) or getattr(data_sources, "save_config", None)
                        saved = save_fn(cfg_data) if callable(save_fn) else {}
                        self._send_json(200, {"ok": True, "config": saved})
                    elif action == "test":
                        self._send_json(200, {"ok": True, "results": data_sources.test_all_data_sources()})
                    elif action == "update":
                        group = str(body.get("group") or "all")
                        update_fn = getattr(data_sources, "run_macro_update_with_progress", None) or data_sources.run_macro_update
                        self._send_json(200, {"ok": True, "result": update_fn(group=group)})
                    else:
                        self._send_json(400, {"error": f"Unknown action: {action}"})
                    return
                cfg = resolve_llm_config(
                    provider=body.get("provider"),
                    base_url=body.get("base_url"),
                    api_key=body.get("api_key"),
                    model=body.get("model"),
                )
                result = chat_completion(
                    messages=body.get("messages") or [],
                    config=cfg,
                    temperature=float(body.get("temperature", 0.2)),
                    max_tokens=int(body.get("max_tokens", 1024)),
                )
                self._send_json(
                    200,
                    {
                        "object": "chat.completion",
                        "model": result.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": result.get("content", "")},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return LocalAPIHandler


def start_local_api_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    config: dict[str, Any] | None = None,
) -> ThreadingHTTPServer:
    """Create a ``ThreadingHTTPServer`` serving the desktop local API."""
    handler = make_api_handler(default_config=config)
    return ThreadingHTTPServer((host, port), handler)
