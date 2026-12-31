"""Offline unit tests for desktop runtime audit fixes (updater, LLM API/streaming, config/endpoints, GUI, workflow)."""
from __future__ import annotations

import ast
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import data_sources  # noqa: E402
import llm_providers  # noqa: E402
import updater  # noqa: E402


class _MockGitHubServer:
    """Minimal local HTTP server mocking GitHub Releases + binary asset download."""

    def __init__(self, release_tag: str = "v0.31.99", asset_bytes: bytes = b"MZ-FAKE-SETUP-EXE"):
        self.release_tag = release_tag
        self.asset_bytes = asset_bytes
        self.reported_size: int | None = None
        self.server: http.server.ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.endswith("/releases/latest"):
                    payload = {
                        "tag_name": parent.release_tag,
                        "prerelease": False,
                        "draft": False,
                        "html_url": f"{parent.base_url}/releases/{parent.release_tag}",
                        "body": "Test release notes",
                        "assets": [
                            {
                                "name": "InvestmentAgent-Setup-win64.exe",
                                "size": parent.reported_size if parent.reported_size is not None else len(parent.asset_bytes),
                                "browser_download_url": f"{parent.base_url}/download/setup.exe",
                            }
                        ],
                    }
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif "/releases?" in self.path:
                    body = b"[]"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif "/branches/" in self.path:
                    body = json.dumps({"commit": {"sha": "abcdef1234567890"}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/download/setup.exe":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(parent.asset_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.asset_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class UpdaterAuditTests(unittest.TestCase):
    def test_update_available_field_and_broken_proxy_fallback(self):
        with _MockGitHubServer("v0.31.99") as srv:
            env_patch = {
                "GLOBAL_PROXY": "http://127.0.0.1:1",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "socks4://127.0.0.1:1",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False), \
                 mock.patch.object(updater, "APP_VERSION", "0.31.88"), \
                 mock.patch.object(updater, "_gh_api", side_effect=lambda p: f"{srv.base_url}/{p.lstrip('/')}"):
                info = updater.check_for_updates(timeout=5)
            self.assertTrue(info["has_update"])
            self.assertTrue(info["update_available"])
            self.assertEqual(info["latest_version"], "v0.31.99")
            self.assertEqual(info["error"], "")

    def test_network_error_is_surfaced_not_silently_up_to_date(self):
        with mock.patch.object(updater, "_http_get", side_effect=requests.exceptions.ConnectionError("proxy dead")):
            info = updater.check_for_updates(timeout=2)
        self.assertFalse(info["has_update"])
        self.assertFalse(info["update_available"])
        self.assertEqual(info["latest_version"], "")
        self.assertIn("proxy dead", info["error"])

    def test_perform_upgrade_size_check_and_stream_install(self):
        with _MockGitHubServer("v0.31.99", asset_bytes=b"1234567890") as srv, \
             tempfile.TemporaryDirectory() as tmpdir:
            srv.reported_size = 999  # force mismatch
            with mock.patch.object(updater, "APP_VERSION", "0.31.88"), \
                 mock.patch.object(updater, "_gh_api", side_effect=lambda p: f"{srv.base_url}/{p.lstrip('/')}"), \
                 mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(tempfile, "gettempdir", return_value=tmpdir):
                res = updater.perform_upgrade(apply=True)
            self.assertEqual(res["status"], "download_incomplete")
            self.assertFalse((Path(tmpdir) / "InvestmentAgent-Setup-win64.exe.part").exists())

            srv.reported_size = 10  # exact match
            with mock.patch.object(updater, "APP_VERSION", "0.31.88"), \
                 mock.patch.object(updater, "_gh_api", side_effect=lambda p: f"{srv.base_url}/{p.lstrip('/')}"), \
                 mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(tempfile, "gettempdir", return_value=tmpdir), \
                 mock.patch.object(updater.subprocess, "Popen") as popen_mock:
                res_ok = updater.perform_upgrade(apply=True)
            self.assertEqual(res_ok["status"], "silent_installer_started")
            self.assertTrue((Path(tmpdir) / "InvestmentAgent-Setup-win64.exe").is_file())
            popen_mock.assert_called_once()


class LlmProviderAuditTests(unittest.TestCase):
    def test_local_api_datasources_update_action_succeeds(self):
        server = llm_providers.start_local_api_server(host="127.0.0.1", port=0)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.object(data_sources, "run_macro_update_with_progress", return_value="updated-ok") as upd_mock:
                sess = requests.Session()
                sess.trust_env = False
                resp = sess.post(
                    f"http://127.0.0.1:{port}/api/datasources",
                    json={"action": "update", "group": "central_banks"},
                    timeout=5,
                )
                sess.close()
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["result"], "updated-ok")
            upd_mock.assert_called_once_with(group="central_banks")
            # Compatibility alias also works
            with mock.patch.object(data_sources, "run_macro_update_with_progress", return_value="alias-ok"):
                self.assertEqual(data_sources.run_macro_update("all"), "alias-ok")
        finally:
            server.shutdown()
            server.server_close()

    def test_socks5_global_proxy_candidate_for_remote_llm(self):
        with mock.patch.dict(os.environ, {"GLOBAL_PROXY": "socks5://127.0.0.1:10808"}, clear=False):
            cands = llm_providers._session_candidates("https://api.openai.com/v1/chat/completions")
        self.assertEqual(cands[0], (False, {"http": "socks5h://127.0.0.1:10808", "https": "socks5h://127.0.0.1:10808"}))
        # Local URLs still ignore GLOBAL_PROXY
        with mock.patch.dict(os.environ, {"GLOBAL_PROXY": "socks5://127.0.0.1:10808"}, clear=False):
            local_cands = llm_providers._session_candidates("http://127.0.0.1:8765/v1/chat/completions")
        self.assertEqual(local_cands, [(False, None)])

    def test_stream_mid_disconnect_does_not_duplicate_via_fallback(self):
        class BrokenStreamResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            def iter_lines(self, decode_unicode=True):
                yield 'data: {"choices":[{"delta":{"content":"Hello "}}]}'
                yield 'data: {"choices":[{"delta":{"content":"world"}}]}'
                raise requests.exceptions.ChunkedEncodingError("connection reset")

            def close(self):
                pass

        from contextlib import contextmanager

        @contextmanager
        def fake_stream(*args, **kwargs):
            yield BrokenStreamResp()

        cfg = {
            "provider": "custom",
            "base_url": "http://127.0.0.1:8765/v1",
            "api_key": "local",
            "model": "test-model",
            "api_style": "openai",
            "is_local": True,
            "complete": True,
            "missing": [],
        }
        emitted: list[str] = []
        with mock.patch.object(llm_providers, "_http_stream", side_effect=fake_stream), \
             mock.patch.object(llm_providers, "chat_completion") as cc_mock:
            out = llm_providers.stream_chat_completion("hi", config=cfg, on_chunk=emitted.append)
        cc_mock.assert_not_called()
        self.assertTrue(out.startswith("Hello world"))
        self.assertIn("流式输出中断", out)

    def test_stream_reasoning_only_does_not_re_request(self):
        class ReasoningStreamResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            def iter_lines(self, decode_unicode=True):
                yield 'data: {"choices":[{"delta":{"reasoning_content":"Step 1: "}}]}'
                yield 'data: {"choices":[{"delta":{"reasoning_content":"Done."}}]}'
                yield "data: [DONE]"

            def close(self):
                pass

        from contextlib import contextmanager

        @contextmanager
        def fake_stream(*args, **kwargs):
            yield ReasoningStreamResp()

        cfg = {
            "provider": "custom",
            "base_url": "http://127.0.0.1:8765/v1",
            "api_key": "local",
            "model": "deepseek-r1",
            "api_style": "openai",
            "is_local": True,
            "complete": True,
            "missing": [],
        }
        emitted: list[str] = []
        with mock.patch.object(llm_providers, "_http_stream", side_effect=fake_stream), \
             mock.patch.object(llm_providers, "chat_completion") as cc_mock:
            out = llm_providers.stream_chat_completion("hi", config=cfg, on_chunk=emitted.append)
        cc_mock.assert_not_called()
        self.assertEqual(out, "Step 1: Done.")
        self.assertTrue("".join(emitted).endswith("Step 1: Done."))
        self.assertIn("思考过程", "".join(emitted))

    def _local_cfg(self) -> dict:
        return {
            "provider": "custom",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "local",
            "model": "qwen3",
            "api_style": "openai",
            "is_local": True,
            "complete": True,
            "missing": [],
        }

    def test_stream_sse_without_charset_decodes_utf8_chinese(self):
        import requests as _rq
        from contextlib import contextmanager

        body = (
            'data: {"choices":[{"delta":{"content":"## 核心结论"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"：美元走强"}}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")

        def make_resp():
            r = _rq.models.Response()
            r.status_code = 200
            r.headers["content-type"] = "text/event-stream"
            import io
            r.raw = io.BytesIO(body)
            return r

        @contextmanager
        def fake_stream(*args, **kwargs):
            yield make_resp()

        emitted: list[str] = []
        with mock.patch.object(llm_providers, "_http_stream", side_effect=fake_stream):
            out = llm_providers.stream_chat_completion("hi", config=self._local_cfg(), on_chunk=emitted.append)
        self.assertEqual(out, "## 核心结论：美元走强")
        from ia_desktop.llm.client import repair_utf8_mojibake

        mojibake = "核心结论".encode("utf-8").decode("latin-1")
        self.assertEqual(repair_utf8_mojibake(mojibake), "核心结论")
        self.assertEqual(repair_utf8_mojibake("Café 普通文本"), "Café 普通文本")

    def test_stream_strips_think_tags_and_retries_without_thinking_on_length(self):
        from contextlib import contextmanager

        payloads: list[dict] = []

        class Resp:
            status_code = 200
            headers = {"content-type": "text/event-stream; charset=utf-8"}

            def __init__(self, lines):
                self._lines = lines

            def iter_lines(self, decode_unicode=True):
                yield from self._lines

            def close(self):
                pass

        first = [
            'data: {"choices":[{"delta":{"content":"<think>Here\'s a thinking process"}}]}',
            'data: {"choices":[{"delta":{"content":"..."},"finish_reason":"length"}]}',
            "data: [DONE]",
        ]
        second = [
            'data: {"choices":[{"delta":{"content":"<think></think>\\n\\n## 核心结论"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]

        @contextmanager
        def fake_stream(*args, **kwargs):
            payloads.append(dict(kwargs.get("json_body") or {}))
            yield Resp(first if len(payloads) == 1 else second)

        emitted: list[str] = []
        cfg = dict(self._local_cfg(), reasoning_effort="medium")
        with mock.patch.object(llm_providers, "_http_stream", side_effect=fake_stream):
            out = llm_providers.stream_chat_completion("hi", config=cfg, on_chunk=emitted.append)
        self.assertEqual(out, "## 核心结论")
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[1].get("reasoning_effort"), "none")
        self.assertEqual(payloads[1].get("chat_template_kwargs"), {"enable_thinking": False})
        self.assertNotIn("thinking process", "".join(emitted))

    def test_stream_prefer_no_thinking_for_local_auto_effort(self):
        from contextlib import contextmanager

        payloads: list[dict] = []

        class Resp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            def iter_lines(self, decode_unicode=True):
                yield 'data: {"choices":[{"delta":{"content":"OK"}}]}'
                yield "data: [DONE]"

            def close(self):
                pass

        @contextmanager
        def fake_stream(*args, **kwargs):
            payloads.append(dict(kwargs.get("json_body") or {}))
            yield Resp()

        with mock.patch.object(llm_providers, "_http_stream", side_effect=fake_stream):
            out = llm_providers.stream_chat_completion("hi", config=self._local_cfg(), prefer_no_thinking=True)
        self.assertEqual(out, "OK")
        self.assertEqual(payloads[0].get("reasoning_effort"), "none")
        self.assertEqual(payloads[0].get("chat_template_kwargs"), {"enable_thinking": False})


class DataSourcesConfigAndEndpointsTests(unittest.TestCase):
    def test_clearing_global_proxy_clears_derived_yf_proxy_even_with_readonly_base_env(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base = root / "install_dir"
            user = root / "user_dir"
            base.mkdir()
            orig_base, orig_user, orig_cfg = data_sources.BASE_DIR, data_sources.USER_DATA_DIR, data_sources.CONFIG_FILE
            saved_env = {k: os.environ.get(k) for k in ("GLOBAL_PROXY", "YF_PROXY", "YAHOO_PROXY")}
            try:
                data_sources.BASE_DIR = base
                data_sources.USER_DATA_DIR = user
                data_sources.CONFIG_FILE = user / "data_sources_config.json"
                for k in ("GLOBAL_PROXY", "YF_PROXY", "YAHOO_PROXY"):
                    os.environ.pop(k, None)

                # Step 1: set GLOBAL_PROXY only
                data_sources.save_data_source_config({"GLOBAL_PROXY": "http://127.0.0.1:7890", "YAHOO_PROXY": ""})
                loaded = data_sources.load_data_source_config()
                self.assertEqual(loaded["GLOBAL_PROXY"], "http://127.0.0.1:7890")
                self.assertEqual(loaded["YF_PROXY"], "http://127.0.0.1:7890")
                self.assertEqual(loaded["YAHOO_PROXY"], "")  # Must NOT pollute GUI-visible YAHOO_PROXY

                # Simulate read-only Program Files .env holding old proxy
                (base / ".env").chmod(0o444)
                base.chmod(0o555)

                # Step 2: user clears GLOBAL_PROXY in GUI and saves
                data_sources.save_data_source_config({"GLOBAL_PROXY": "", "YAHOO_PROXY": ""})
                self.assertNotIn("GLOBAL_PROXY", os.environ)
                self.assertNotIn("YF_PROXY", os.environ)
                self.assertNotIn("YAHOO_PROXY", os.environ)

                # Step 3: reload after restart must keep all proxies empty despite stale base/.env
                reloaded = data_sources.load_data_source_config()
                self.assertEqual(reloaded["GLOBAL_PROXY"], "")
                self.assertEqual(reloaded["YF_PROXY"], "")
                self.assertEqual(reloaded["YAHOO_PROXY"], "")
                self.assertNotIn("GLOBAL_PROXY", os.environ)
            finally:
                base.chmod(0o755)
                if (base / ".env").exists():
                    (base / ".env").chmod(0o644)
                data_sources.BASE_DIR, data_sources.USER_DATA_DIR, data_sources.CONFIG_FILE = orig_base, orig_user, orig_cfg
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_load_config_does_not_wipe_external_env_when_no_config_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            orig_base, orig_user, orig_cfg = data_sources.BASE_DIR, data_sources.USER_DATA_DIR, data_sources.CONFIG_FILE
            try:
                data_sources.BASE_DIR = root / "b"
                data_sources.USER_DATA_DIR = root / "u"
                data_sources.CONFIG_FILE = data_sources.USER_DATA_DIR / "data_sources_config.json"
                with mock.patch.dict(os.environ, {"GLOBAL_PROXY": "http://127.0.0.1:7890"}, clear=False):
                    data_sources.load_data_source_config()
                    self.assertEqual(os.environ.get("GLOBAL_PROXY"), "http://127.0.0.1:7890")
            finally:
                data_sources.BASE_DIR, data_sources.USER_DATA_DIR, data_sources.CONFIG_FILE = orig_base, orig_user, orig_cfg

    def test_custom_endpoints_are_respected_in_test_data_source(self):
        captured: list[str] = []

        def fake_get(url: str, timeout: float = 14.0, headers=None):
            captured.append(url)
            if "mof" in url:
                return True, 200, "Date,1Y,2Y,10Y\n2026/1/1,0.5,0.8,1.5\n", 5
            return True, 200, "{}", 5

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            orig_base, orig_user, orig_cfg = data_sources.BASE_DIR, data_sources.USER_DATA_DIR, data_sources.CONFIG_FILE
            try:
                data_sources.BASE_DIR = root / "b"
                data_sources.USER_DATA_DIR = root / "u"
                data_sources.CONFIG_FILE = data_sources.USER_DATA_DIR / "data_sources_config.json"
                data_sources.save_data_source_config({
                    "BOJ_ESTAT_ENDPOINT": "https://mirror.example/mof.csv",
                    "EUROSTAT_BASE_URL": "https://mirror.example/eurostat",
                    "IMF_BASE_URL": "https://mirror.example/imf",
                    "WORLDBANK_BASE_URL": "https://mirror.example/wb",
                    "FED_ENDPOINT": "https://mirror.example/fred.csv",
                })
                with mock.patch.object(data_sources, "_http_get_text", side_effect=fake_get):
                    for sid in ("boj_estat", "eurostat", "imf", "worldbank", "fred"):
                        data_sources.test_data_source(sid)
            finally:
                data_sources.BASE_DIR, data_sources.USER_DATA_DIR, data_sources.CONFIG_FILE = orig_base, orig_user, orig_cfg

        self.assertIn("https://mirror.example/mof.csv", captured)
        self.assertIn("https://mirror.example/eurostat", captured)
        self.assertIn("https://mirror.example/imf", captured)
        self.assertIn("https://mirror.example/wb", captured)
        self.assertTrue(any(u.startswith("https://mirror.example/fred.csv?id=DFF") for u in captured))


class GuiAndWorkflowStaticAuditTests(unittest.TestCase):
    def test_gui_app_syntax_and_fix_markers(self):
        for rel in (
            "gui_app.py",
            "ia_desktop/ui/tasks.py",
            "ia_desktop/ui/main_window.py",
            "ia_desktop/ui/pages/settings_page.py",
        ):
            ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        tasks_src = (ROOT / "ia_desktop/ui/tasks.py").read_text(encoding="utf-8")
        settings_src = (ROOT / "ia_desktop/ui/pages/settings_page.py").read_text(encoding="utf-8")
        self.assertIn('job_id = f"{label}#{self._seq}"', tasks_src)
        self.assertIn('info.get("update_available") or info.get("has_update")', settings_src)
        self.assertIn("检查更新失败（网络或代理异常，并非已是最新版本）", settings_src)

    def test_release_workflow_protects_custom_tests_and_bundles_pysocks(self):
        wf = (ROOT / ".github/workflows/release-exe.yml").read_text(encoding="utf-8")
        for fname in (
            ".env.example",
            "tests/test_data_sources_network.py",
            "tests/test_llm_providers_proxy.py",
            "tests/test_desktop_audit_fixes.py",
            "tests/test_desktop_architecture.py",
        ):
            self.assertGreaterEqual(wf.count(fname), 2, f"{fname} must be in both backup and restore loops")
        self.assertIn("cp -r ia_desktop /tmp/custom_backup/ia_desktop", wf)
        self.assertIn("cp -r /tmp/custom_backup/ia_desktop ia_desktop", wf)
        self.assertIn("--collect-submodules ia_desktop", wf)
        self.assertIn("PySocks", wf)
        self.assertIn("--hidden-import socks", wf)
        self.assertIn("if: steps.changes.outputs.skip != 'true'", wf)


if __name__ == "__main__":
    unittest.main()
