"""Architectural contract & unit tests for the refactored ia_desktop layered architecture."""
from __future__ import annotations

import ast
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import data_sources  # noqa: E402
import llm_providers  # noqa: E402
import updater  # noqa: E402
from ia_desktop.core import config as core_config  # noqa: E402
from ia_desktop.core import storage as core_storage  # noqa: E402
from ia_desktop.net import proxy as net_proxy  # noqa: E402
from ia_desktop.ui.tasks import TaskRegistry  # noqa: E402
from ia_desktop.update import manager as update_manager  # noqa: E402
from ia_desktop.update import version as update_version  # noqa: E402


class AtomicStorageTests(unittest.TestCase):
    def test_atomic_write_json_and_env_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            json_path = root / "nested" / "cfg.json"
            core_storage.atomic_write_json(json_path, {"中文": 123, "ok": True})
            self.assertEqual(core_storage.read_json_file(json_path), {"中文": 123, "ok": True})
            # Ensure no leftover .tmp files
            self.assertEqual([p.name for p in json_path.parent.iterdir()], ["cfg.json"])

            env_path = root / ".env"
            core_storage.write_env_file(env_path, {"A": "1", "EMPTY": "", "NUM": 30, "FLAG": True})
            parsed = core_storage.parse_env_file(env_path)
            self.assertEqual(parsed, {"A": "1", "NUM": "30"})

    def test_read_json_and_jsonl_from_roots_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            r1, r2 = Path(tmp) / "r1", Path(tmp) / "r2"
            core_storage.atomic_write_json(r1 / "a.json", {"src": "r1"})
            core_storage.atomic_write_json(r2 / "a.json", {"src": "r2"})
            core_storage.atomic_write_json(r2 / "b.json", {"src": "r2"})
            self.assertEqual(core_storage.read_json_from_roots("a.json", (r1, r2)), {"src": "r1"})
            self.assertEqual(core_storage.read_json_from_roots("b.json", (r1, r2)), {"src": "r2"})

            core_storage.atomic_write_text(r2 / "log.jsonl", '{"id":1}\n\n{"id":2}\n')
            self.assertEqual(core_storage.read_jsonl_from_roots("log.jsonl", (r1, r2)), [{"id": 1}, {"id": 2}])


class UnifiedProxyLayerTests(unittest.TestCase):
    def test_normalize_proxy_and_local_detection(self):
        self.assertEqual(net_proxy.normalize_proxy_url("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(net_proxy.normalize_proxy_url("https://localhost:7890/"), "http://localhost:7890")
        self.assertEqual(net_proxy.normalize_proxy_url("socks5://127.0.0.1:10808", upgrade_socks5h=True), "socks5h://127.0.0.1:10808")
        self.assertEqual(net_proxy.normalize_proxy_url("https://proxy.corp.example:8443"), "https://proxy.corp.example:8443")

        self.assertTrue(net_proxy.is_local_url("http://127.0.0.1:8765/v1"))
        self.assertTrue(net_proxy.is_local_url("http://192.168.1.50:11434/v1"))
        self.assertTrue(net_proxy.is_local_url("http://mac-studio.local:8000/v1"))
        self.assertFalse(net_proxy.is_local_url("https://api.github.com"))

    def test_unified_requests_candidates_shared_by_llm_and_updater(self):
        with mock.patch.dict(os.environ, {"GLOBAL_PROXY": "socks5://127.0.0.1:10808"}, clear=False):
            remote = net_proxy.requests_session_candidates("https://api.github.com/repos/x/y")
            local = net_proxy.requests_session_candidates("http://127.0.0.1:8765/v1/chat/completions")
        self.assertEqual(remote[0], ("全局代理", False, {"http": "socks5h://127.0.0.1:10808", "https": "socks5h://127.0.0.1:10808"}))
        self.assertEqual(remote[1], ("系统代理", True, None))
        self.assertEqual(remote[2], ("直连", False, None))
        self.assertEqual(local, [("本机直连", False, None)])


class FacadeSynchronizationTests(unittest.TestCase):
    def test_updater_version_facade_syncs_and_restores(self):
        orig = updater.APP_VERSION
        with mock.patch.object(updater, "APP_VERSION", "9.9.9"):
            self.assertEqual(update_version.APP_VERSION, "9.9.9")
            self.assertEqual(update_manager.APP_VERSION, "9.9.9")
        self.assertEqual(update_version.APP_VERSION, orig)
        self.assertEqual(update_manager.APP_VERSION, orig)

    def test_data_sources_config_path_facade_syncs_and_restores(self):
        orig = data_sources.CONFIG_FILE
        fake = Path("/tmp/fake_ia_cfg.json")
        with mock.patch.object(data_sources, "CONFIG_FILE", fake):
            self.assertEqual(core_config.CONFIG_FILE, fake)
        self.assertEqual(core_config.CONFIG_FILE, orig)


class TaskRegistryConcurrencyTests(unittest.TestCase):
    def test_rapid_duplicate_labels_get_distinct_job_ids_and_accurate_active_count(self):
        reg = TaskRegistry()
        ids: list[str] = []
        lock = threading.Lock()

        def _register_many():
            for _ in range(10):
                jid = reg.register("test_llm", lambda out, err: None)
                with lock:
                    ids.append(jid)

        threads = [threading.Thread(target=_register_many) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(ids), 50)
        self.assertEqual(len(set(ids)), 50)
        self.assertEqual(reg.active_count, 50)

        for jid in ids[:-1]:
            self.assertIsNotNone(reg.pop(jid))
        self.assertEqual(reg.active_count, 1)
        self.assertEqual(reg.active_labels, ["test_llm"])
        self.assertIsNotNone(reg.pop(ids[-1]))
        self.assertEqual(reg.active_count, 0)


class ArchitectureInvariantsTests(unittest.TestCase):
    def test_all_desktop_modules_parse_cleanly_and_have_no_dynamic_globals_hack(self):
        py_files = sorted((ROOT / "ia_desktop").rglob("*.py")) + [
            ROOT / "data_sources.py",
            ROOT / "llm_providers.py",
            ROOT / "updater.py",
            ROOT / "gui_app.py",
            ROOT / "launcher.py",
        ]
        self.assertGreaterEqual(len(py_files), 25)
        for path in py_files:
            src = path.read_text(encoding="utf-8")
            ast.parse(src, filename=str(path))
            self.assertNotIn("globals()[", src, f"Dynamic globals() hack forbidden in {path}")

    def test_no_duplicated_ca_bundle_or_proxy_candidate_helpers_outside_net_proxy(self):
        for rel in (
            "ia_desktop/llm/client.py",
            "ia_desktop/llm/presets.py",
            "ia_desktop/update/manager.py",
            "ia_desktop/update/version.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("def _ca_bundle_verify", src, f"{rel} should reuse ia_desktop.net.proxy.ca_bundle_verify")
            self.assertNotIn("def _proxy_candidates", src, f"{rel} should reuse ia_desktop.net.proxy.requests_session_candidates")

    def test_ui_worker_threads_capture_qt_widget_state_before_spawning(self):
        analysis_src = (ROOT / "ia_desktop/ui/pages/analysis_page.py").read_text(encoding="utf-8")
        self.assertLess(
            analysis_src.index("ui_cfg = self.ctx.collect_llm_cfg()"),
            analysis_src.index("def _job() -> str:\n            if llm_providers"),
            "AnalysisPage must capture LLM UI config on UI thread before spawning background thread",
        )
        views_src = (ROOT / "ia_desktop/ui/pages/views_page.py").read_text(encoding="utf-8")
        self.assertLess(
            views_src.index("if self._views_cache:"),
            views_src.index("def _job() -> str:\n            if vid:"),
            "ViewsPage must capture view_id on UI thread before spawning background thread",
        )

    def test_root_facades_stay_slim(self):
        for fname, max_lines in (
            ("data_sources.py", 220),
            ("llm_providers.py", 120),
            ("updater.py", 80),
            ("gui_app.py", 60),
            ("launcher.py", 160),
        ):
            line_count = len((ROOT / fname).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, max_lines, f"{fname} grew to {line_count} lines (max {max_lines})")

    def test_all_public_apis_exported_on_facades(self):
        for name in (
            "load_data_source_config", "save_data_source_config", "diagnose_network",
            "fetch_all_central_banks", "fetch_and_cache_central_banks", "load_cached_central_banks",
            "build_central_bank_analysis_report", "build_live_transmission_chains",
            "run_macro_update_with_progress", "run_macro_update",
            "list_data_sources", "test_data_source", "test_all_data_sources",
            "load_metric_registry_summary", "get_registry_source_mapping",
        ):
            self.assertTrue(hasattr(data_sources, name), f"data_sources missing {name}")
        for name in (
            "PROVIDER_PRESETS", "normalize_provider_key", "normalize_base_url",
            "load_llm_config", "save_llm_config", "resolve_llm_config",
            "is_local_url", "chat_completion", "stream_chat_completion",
            "list_remote_models", "test_connection", "make_api_handler", "start_local_api_server",
        ):
            self.assertTrue(hasattr(llm_providers, name), f"llm_providers missing {name}")
        for name in ("APP_VERSION", "parse_version", "is_newer_version", "check_for_updates", "perform_upgrade"):
            self.assertTrue(hasattr(updater, name), f"updater missing {name}")


if __name__ == "__main__":
    unittest.main()
