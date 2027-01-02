"""Offline unit tests for desktop runtime audit fixes (updater, LLM API/streaming, config/endpoints, GUI, workflow)."""
from __future__ import annotations

import ast
import http.server
import json
import os
import sys
import tempfile
import threading
import types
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


class FullCodebaseAuditRegressionTests(unittest.TestCase):
    def test_report_review_highlighting_never_corrupts_html_tags(self):
        from ia_desktop.ui.report_review import render_annotated_report_html

        md = "# 测试周报\n\n核心指标 SPX 报 4，3 年均值 90，通胀 2.77%。\n"
        val = {
            "grade": "WARN",
            "verified_tokens": ["4", "3", "90", "2.77"],
            "warn_tokens": ["3"],
            "fail_tokens": ["4"],
            "issues": [],
        }
        html_out = render_annotated_report_html(md, val, for_print=False)
        # CSS attributes inside <span style=...> must remain intact and never contain nested <span
        self.assertNotIn("padding:1px <span", html_out)
        self.assertNotIn("padding:0 <span", html_out)
        self.assertNotIn("border-radius:<span", html_out)
        self.assertNotIn("font-size:<span", html_out)
        self.assertIn(">2.77</span>", html_out)
        self.assertIn("#064E3B", html_out)

    def test_pipeline_four_pack_checks_weekly_dir_and_rejects_cb_seed_freshness(self):
        from ia_desktop.sources.pipeline import is_collector_fresh_today, is_research_four_pack_ready

        ymd = "20270101"
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            daily = base / "data" / "daily"
            weekly = base / "data" / "weekly"
            daily.mkdir(parents=True)
            weekly.mkdir(parents=True)

            # Seeded japan_YYYYMMDD.json must NOT count as fresh collector output
            seed_jp = daily / f"japan_{ymd}.json"
            seed_jp.write_text(
                json.dumps({"_desktop_cb_seed": True, "data": {"JGB_10Y": {"value": 2.77, "history": [2.7, 2.75, 2.77]}}}),
                encoding="utf-8",
            )
            fresh, _ = is_collector_fresh_today(base, "japan_rate_collector.py", ymd=ymd)
            self.assertFalse(fresh)

            # Real collector output (>= 64 bytes, no seed flag) counts as fresh
            seed_jp.write_text(
                json.dumps({"data": {"JGB_10Y": {"value": 2.77, "history": [2.65, 2.70, 2.75, 2.77], "source": "mof"}}}),
                encoding="utf-8",
            )
            fresh2, fname = is_collector_fresh_today(base, "japan_rate_collector.py", ymd=ymd)
            self.assertTrue(fresh2)
            self.assertEqual(fname, f"japan_{ymd}.json")

            # Four-pack with data_pack in data/weekly/ (real upstream output dir) must be recognized
            payload = json.dumps({"ok": True, "padding": "x" * 64})
            (daily / f"anchors_{ymd}.json").write_text(payload, encoding="utf-8")
            (daily / f"anchors_{ymd}.meta.json").write_text(payload, encoding="utf-8")
            (daily / f"scorecard_{ymd}.json").write_text(payload, encoding="utf-8")
            (daily / f"research_snapshot_{ymd}.json").write_text(payload, encoding="utf-8")
            (weekly / f"data_pack_{ymd}.md").write_text("# Weekly Data Pack\n" + "a" * 64, encoding="utf-8")

            fake_rp = types.SimpleNamespace(
                select_snapshot=lambda _y, _d: ({"snapshot_id": "snap1"}, str(daily / f"research_snapshot_{ymd}.json")),
                gate_status=lambda _s: ("PASS", "ok"),
                verify_anchor_batch=lambda *_a, **_k: (True, "ok"),
            )
            with mock.patch.dict(sys.modules, {"research_provenance": fake_rp}):
                self.assertTrue(is_research_four_pack_ready(base, ymd))

    def test_config_hooks_run_after_save_and_env_file_strips_newlines(self):
        from ia_desktop.core import config as cfg_mod
        from ia_desktop.core.storage import write_env_file

        seen_in_hook: dict[str, str] = {}

        def _hook() -> None:
            seen_in_hook["env"] = os.environ.get("FRED_API_KEY", "")
            seen_in_hook["file"] = cfg_mod.load_data_source_config().get("FRED_API_KEY", "")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            orig_base, orig_user, orig_cfg = cfg_mod.BASE_DIR, cfg_mod.USER_DATA_DIR, cfg_mod.CONFIG_FILE
            orig_hooks = list(cfg_mod._ON_CONFIG_SAVED_HOOKS)
            orig_fred = os.environ.get("FRED_API_KEY")
            try:
                cfg_mod.BASE_DIR = root / "b"
                cfg_mod.USER_DATA_DIR = root / "u"
                cfg_mod.CONFIG_FILE = cfg_mod.USER_DATA_DIR / "data_sources_config.json"
                cfg_mod._ON_CONFIG_SAVED_HOOKS[:] = [_hook]

                cfg_mod.save_data_source_config({"FRED_API_KEY": "fresh_key_123"})
                self.assertEqual(seen_in_hook.get("env"), "fresh_key_123")
                self.assertEqual(seen_in_hook.get("file"), "fresh_key_123")

                env_path = root / ".env"
                write_env_file(env_path, {"SAFE_KEY": "val1\nINJECTED=evil\r\n"})
                lines = [ln for ln in env_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("SAFE_KEY="))
                self.assertNotIn("\n", lines[0])
            finally:
                cfg_mod.BASE_DIR, cfg_mod.USER_DATA_DIR, cfg_mod.CONFIG_FILE = orig_base, orig_user, orig_cfg
                cfg_mod._ON_CONFIG_SAVED_HOOKS[:] = orig_hooks
                if orig_fred is None:
                    os.environ.pop("FRED_API_KEY", None)
                else:
                    os.environ["FRED_API_KEY"] = orig_fred

    def test_unedited_technical_notes_template_detection(self):
        from ia_desktop.core.compat import _is_unedited_technical_notes_template

        tpl_path = ROOT / "config" / "technical_notes.md"
        if tpl_path.is_file():
            self.assertTrue(_is_unedited_technical_notes_template(tpl_path.read_text(encoding="utf-8")))
        real_notes = "# 技术面笔记\n## 美股\n### SPX\n- 当前位置：7265 附近，站稳 50 日均线。\n"
        self.assertFalse(_is_unedited_technical_notes_template(real_notes))

    def test_llm_stream_strips_split_think_tags_and_chat_completion_strips_think(self):
        from ia_desktop.llm import client as llm_client

        class _FakeStreamResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}
            encoding = "ISO-8859-1"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_lines(self, decode_unicode=True):
                chunks = [
                    "<thi",
                    "nk>internal English thought</th",
                    "ink>\n\n核心结论：维持中性。",
                ]
                for c in chunks:
                    yield f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}"
                yield "data: [DONE]"

        cfg = {
            "provider": "lmstudio",
            "base_url": "http://127.0.0.1:1234/v1",
            "model": "qwen-test",
            "api_key": "lm-studio",
            "api_style": "openai",
            "is_local": True,
            "complete": True,
            "missing": [],
            "reasoning_effort": "none",
        }
        emitted: list[str] = []
        with mock.patch.object(llm_client, "_http_stream", return_value=_FakeStreamResp()):
            out = llm_client.stream_chat_completion("hello", config=cfg, on_chunk=emitted.append)

        self.assertEqual(out, "核心结论：维持中性。")
        self.assertEqual("".join(emitted), "核心结论：维持中性。")
        self.assertEqual(llm_client._strip_think_tags("<think>abc</think>\n真实回答"), "真实回答")

    def test_webhook_detects_telegram_and_feishu_json_errors(self):
        from ia_desktop.notify.webhook import send_webhook_notification

        res_tg = send_webhook_notification(
            "标题",
            "正文",
            cfg={"webhook_url": "https://api.telegram.org/botXXX/sendMessage", "channel": "telegram", "telegram_chat_id": "123"},
            poster=lambda _u, _p: (200, '{"ok": false, "description": "chat not found"}'),
        )
        self.assertFalse(res_tg["ok"])
        self.assertIn("chat not found", res_tg["message"])

        res_fs = send_webhook_notification(
            "标题",
            "正文",
            cfg={"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc", "channel": "feishu"},
            poster=lambda _u, _p: (200, '{"code" : 19001, "msg": "sign mismatch"}'),
        )
        self.assertFalse(res_fs["ok"])

        res_ok = send_webhook_notification(
            "标题",
            "正文",
            cfg={"webhook_url": "https://api.telegram.org/botXXX/sendMessage", "channel": "telegram", "telegram_chat_id": "123"},
            poster=lambda _u, _p: (200, '{"ok": true, "result": {}}'),
        )
        self.assertTrue(res_ok["ok"])

    def test_central_bank_analysis_missing_metrics_render_em_dash(self):
        from ia_desktop.sources.analysis import build_central_bank_analysis_report
        from ia_desktop.ui.pages.analysis_page import format_central_bank_report

        payload = {
            "updated_at": "2027-01-01 09:00:00",
            "banks": {},
            "metrics": [
                {"id": "FED_EFFR", "value": 3.88, "unit": "%", "date": "2026-12-31"},
                {"id": "HKMA_HIBOR_1M", "value": 3.50, "unit": "%", "date": "2026-12-31"},
                {"id": "BOJ_CALL_RATE", "value": 1.23, "unit": "%", "date": "2026-12-31"},
            ],
            "metrics_by_id": {
                "FED_EFFR": {"id": "FED_EFFR", "value": 3.88, "unit": "%", "date": "2026-12-31"},
                "HKMA_HIBOR_1M": {"id": "HKMA_HIBOR_1M", "value": 3.50, "unit": "%", "date": "2026-12-31"},
                "BOJ_CALL_RATE": {"id": "BOJ_CALL_RATE", "value": 1.23, "unit": "%", "date": "2026-12-31"},
            },
        }
        rep = build_central_bank_analysis_report(payload)
        self.assertNotIn("None%", rep)
        self.assertNotIn("+0.00 个百分点", rep)
        self.assertIn("10Y 美日国债利差 (UST 10Y - JGB 10Y)**: **—**", rep)
        ledger = format_central_bank_report(payload)
        self.assertNotIn("None%", ledger)
        self.assertIn("隔夜 HIBOR=—", ledger)

    def test_ecb_hicp_upgrades_stale_eurostat_and_hkma_tolerates_malformed_cells(self):
        from ia_desktop.sources import central_banks as cb_mod

        stale_eurostat = json.dumps({
            "dimension": {"time": {"category": {"index": {"2025-11": 0, "2025-12": 1}}}},
            "value": {"0": 2.1, "1": 2.0},
        })
        fresh_ecb_csv = (
            "KEY,FREQ,TIME_PERIOD,OBS_VALUE\n"
            "ICP.M.U2.N.000000.4.ANR,M,2026-10,3.5\n"
            "ICP.M.U2.N.000000.4.ANR,M,2026-11,3.7\n"
        )

        def _fake_ecb_get(url: str, timeout: float = 16.0):
            if "eurostat" in url:
                return True, 200, stale_eurostat, 5
            if "data-api.ecb.europa.eu" in url or "HICP" in url:
                return True, 200, fresh_ecb_csv, 5
            return False, 404, "", 5

        with mock.patch.object(cb_mod.transport, "_http_get_text", side_effect=_fake_ecb_get), mock.patch.object(
            cb_mod, "fetch_fred_batch", return_value=({}, [])
        ):
            res_ecb = cb_mod.fetch_ecb_all(timeout=5.0)
        hicp = res_ecb["metrics"].get("EUROSTAT_HICP_YOY")
        self.assertIsNotNone(hicp)
        self.assertEqual(hicp["date"], "2026-11")
        self.assertAlmostEqual(hicp["value"], 3.7, places=2)

        hkma_body = json.dumps({
            "result": {
                "records": [
                    {"end_of_day": "2026-12-30", "ir_overnight": "*", "ir_1m": "3.45"},
                    {"end_of_day": "2026-12-31", "ir_overnight": "4.20", "ir_1m": "3.60"},
                ]
            }
        })
        with mock.patch.object(cb_mod.transport, "_http_get_text", return_value=(True, 200, hkma_body, 5)):
            res_hk = cb_mod.fetch_hkma_all(timeout=5.0)
        self.assertIn("HKMA_HIBOR_ON", res_hk["metrics"])
        self.assertAlmostEqual(res_hk["metrics"]["HKMA_HIBOR_ON"]["value"], 4.20, places=2)

    def test_trend_chart_filters_non_finite_values(self):
        from ia_desktop.ui.widgets import _clean_series

        lbls, vals = _clean_series(
            ["d1", "d2", "d3", "d4", "d5"],
            [1.0, float("nan"), 2.5, float("inf"), 3.0],
        )
        self.assertEqual(vals, [1.0, 2.5, 3.0])
        self.assertEqual(lbls, ["d1", "d3", "d5"])

    def test_bund_2y_maps_to_official_bundesbank_r0102_and_passes_upstream_meta_check(self):
        from ia_desktop.sources import bundesbank_compat as bbk

        self.assertEqual(
            bbk.BBK01_TO_SDMX_SERIES["WU3141"],
            ("BBSIS", "D.I.UMR.RD.EUR.S13.B.A.R0102.R.A.A._Z._Z.A"),
        )
        sdmx_r0102 = (
            "DATAFLOW;TIME_PERIOD;OBS_VALUE;BBK_ID;BBK_UNIT;BBK_TITLE\n"
            "BBK:BBSIS(1.0);2026-12-28;3.10;BBSIS.D.I.UMR.RD.EUR.S13.B.A.R0102.R.A.A._Z._Z.A;Prozent;"
            "Umlaufsrenditen inländischer Inhaberschuldverschreibungen / Anleihen der öffentlichen Hand / RLZ von über 1 bis 2 Jahren / Tageswerte\n"
            "BBK:BBSIS(1.0);2026-12-29;3.14;BBSIS.D.I.UMR.RD.EUR.S13.B.A.R0102.R.A.A._Z._Z.A;Prozent;"
            "Umlaufsrenditen inländischer Inhaberschuldverschreibungen / Anleihen der öffentlichen Hand / RLZ von über 1 bis 2 Jahren / Tageswerte\n"
        )
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import ea_market_collector as eamc
        import fact_engine as fe

        bbk.reset_bundesbank_compat_cache()
        csv_raw = bbk.open_legacy_bundesbank_url(
            "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=csv",
            fetcher=lambda _u: sdmx_r0102,
        ).read()
        meta_raw = bbk.open_legacy_bundesbank_url(
            "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=json",
            fetcher=lambda _u: sdmx_r0102,
        ).read()
        self.assertTrue(eamc._bbk_meta_ok(meta_raw.decode("utf-8"), 1, 2))
        ea_payload, _ = eamc.build_payload(
            ecb_dfr_raw=b"TIME_PERIOD,OBS_VALUE\n2026-12-23,2.75\n",
            ecb_mro_raw=b"TIME_PERIOD,OBS_VALUE\n2026-12-23,2.90\n",
            ecb_hicp_raw=b"TIME_PERIOD,OBS_VALUE\n2026-12,3.7\n",
            bbk10_raw=b"TIME_PERIOD,OBS_VALUE\n2026-12-30,3.30\n",
            bbk2_raw=csv_raw,
            bbk10_meta_raw=b'{"title": "RLZ von ueber 9 bis 10 Jahren"}',
            bbk2_meta_raw=meta_raw,
        )
        self.assertIn("BUND_2Y", ea_payload["bund"])
        self.assertAlmostEqual(ea_payload["bund"]["BUND_2Y"]["value"], 3.14, places=2)
        self.assertEqual(ea_payload["sources_status"]["BBK_WU3141"]["status"], "EXACT")
        facts, _ = fe.normalize_ea(ea_payload, "2027-01-02T09:00:00+08:00", "ea_20270102.json")
        by_id = {f["metric_id"]: f for f in facts}
        self.assertEqual(by_id["BUND_2Y"]["quality_status"], "PASS")

    def test_stat_jp_tokyo_cpi_csv_parser_and_jp_payload_enrichment(self):
        from ia_desktop.sources import jp_cpi

        sample_csv = (
            "類・品目,総合,食料\n"
            "Group/Item,All items,Food\n"
            "類・品目符号(Group/Item code),0001,0002\n"
            "含類総連番(Serial number),001,002\n"
            "ウエイト(Weight),312191413,83735050\n"
            "ウエイト１万分比(Weight per 10000),10000,2682\n"
            "202511,101.000,100.000\n"
            "202512,100.820,100.000\n"
            "202611,103.845,104.901\n"
            "202612,103.924,104.892\n"
        ).encode("cp932")
        pts = jp_cpi.parse_stat_jp_tokyo_cpi_yoy(sample_csv)
        self.assertEqual(pts, [("2026-11-01", 2.8), ("2026-12-01", 3.1)])

        payload = {
            "date": "20270102",
            "fetched_at": "2027-01-02T04:00:00Z",
            "sources_status": {"JP_CPI_TOKYO": {"status": "MISSING", "retrieved_at": None}},
            "observations": {},
            "sources": {"JP_CPI_TOKYO": {"url": None, "note": "诚实缺席"}},
            "alerts": ["JP_CPI_TOKYO_YOY诚实缺席:东京CPI口径唯stat.go.jp发布", "other_alert"],
        }
        changed = jp_cpi.enrich_jp_market_payload(
            payload,
            bytes_fetcher=lambda _u: sample_csv,
        )
        self.assertTrue(changed)
        self.assertEqual(payload["inflation"]["JP_CPI_TOKYO_YOY"]["value"], 3.1)
        self.assertEqual(payload["inflation"]["JP_CPI_TOKYO_YOY"]["prev_value"], 2.8)
        self.assertEqual(payload["inflation"]["JP_CPI_TOKYO_YOY"]["date"], "2026-12-01")
        self.assertEqual(payload["observations"]["JP_CPI_TOKYO_YOY"], "2026-12-01")
        self.assertEqual(payload["sources_status"]["JP_CPI_TOKYO"]["status"], "EXACT")
        self.assertEqual(payload["alerts"], ["other_alert"])

        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import fact_engine as fe

        jp_facts, _ = fe.normalize_jp(payload, "2027-01-02T09:00:00+08:00", "jp_20270102.json")
        by_id = {f["metric_id"]: f for f in jp_facts}
        self.assertIn("JP_CPI_TOKYO_YOY", by_id)
        self.assertIn(by_id["JP_CPI_TOKYO_YOY"]["quality_status"], ("PASS", "WARN"))

    def test_pboc_omo_loader_scans_eight_notices_and_preserves_tenor_discipline(self):
        from ia_desktop.sources import cn_macro

        seen_max: list[int] = []

        def _fake_fetch(*, max_articles: int = 3):
            seen_max.append(max_articles)
            return [{"date": "2026-12-31", "tenor": "ON", "rate": 1.25, "amount_yi": 9935.0, "canonical_7d_line": None}]

        with mock.patch.object(cn_macro.cnext, "fetch_pboc_omo_operations", side_effect=_fake_fetch), mock.patch.object(
            cn_macro.cndc, "_safe_print"
        ):
            res = cn_macro._pboc_omo_rows_loader()
        self.assertEqual(seen_max, [8])
        self.assertIsNone(res)  # Must NEVER impersonate overnight ON rate as 7D OMO

    def test_ths_public_new_year_404_falls_back_to_prior_year(self):
        from ia_desktop.sources import cn_index_fallback as cif

        seen_urls: list[str] = []

        class _FakeResp:
            def __init__(self, code: int, text: str) -> None:
                self.status_code = code
                self.text = text

        class _FakeSess:
            def get(self, url: str, **_kwargs):
                seen_urls.append(url)
                if "/2027.js" in url:
                    return _FakeResp(404, "")
                if "/2026.js" in url:
                    return _FakeResp(
                        200,
                        'quotebridge_v4_line_zs_1A0001_01_2026({"data":"20261231,3600.0,3620.0,3590.0,3610.97,500000000,604120000000.0,"})',
                    )
                return _FakeResp(404, "")

            def close(self) -> None:
                pass

        with mock.patch.object(cif, "_direct_requests_session", return_value=_FakeSess()), mock.patch.object(
            cif, "_resolve_date_window", return_value=("20170102", "20270102")
        ), mock.patch.object(cif, "_build_ths_cookie_header", return_value=""):
            res = cif.test_ths_public()
        self.assertTrue(res["ok"], res)
        self.assertIn("3610.97", res["message"])
        self.assertTrue(any("/2026.js" in u for u in seen_urls))
        self.assertFalse(any("/2025.js" in u for u in seen_urls))


if __name__ == "__main__":
    unittest.main()

