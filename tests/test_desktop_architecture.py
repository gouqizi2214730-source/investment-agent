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

    def test_cancel_single_and_cancel_all_sets_events(self):
        reg = TaskRegistry()
        ev1 = threading.Event()
        ev2 = threading.Event()
        jid1 = reg.register("job_a", lambda o, e: None, cancel_event=ev1)
        jid2 = reg.register("job_b", lambda o, e: None, cancel_event=ev2)
        self.assertTrue(reg.cancel(jid1))
        self.assertTrue(ev1.is_set())
        self.assertFalse(ev2.is_set())
        self.assertFalse(reg.cancel("nonexistent#99"))
        cancelled = reg.cancel_all()
        self.assertEqual(cancelled, 2)
        self.assertTrue(ev2.is_set())
        reg.pop(jid1)
        reg.pop(jid2)


class StreamingProcessTests(unittest.TestCase):
    def test_streaming_lines_and_utf8_output(self):
        from ia_desktop.core.process import run_streaming_process

        seen: list[str] = []
        code = "import sys; print('line1-中文'); print('line2-✅', file=sys.stderr)"
        res = run_streaming_process(
            [sys.executable, "-c", code],
            timeout=15.0,
            on_line=seen.append,
        )
        self.assertEqual(res.returncode, 0)
        self.assertFalse(res.timed_out)
        self.assertFalse(res.cancelled)
        self.assertIn("line1-中文", seen)
        self.assertIn("line2-✅", seen)
        self.assertIn("line1-中文", res.output)

    def test_cooperative_cancellation_terminates_quickly(self):
        from ia_desktop.core.process import run_streaming_process

        ev = threading.Event()
        threading.Timer(0.25, ev.set).start()
        res = run_streaming_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=20.0,
            cancel_event=ev,
        )
        self.assertTrue(res.cancelled)
        self.assertFalse(res.timed_out)
        self.assertEqual(res.returncode, -1)
        self.assertLess(res.elapsed_sec, 6.0)

    def test_timeout_terminates_process_and_returns_124(self):
        from ia_desktop.core.process import run_streaming_process

        res = run_streaming_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=1.0,
        )
        self.assertTrue(res.timed_out)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.returncode, 124)
        self.assertLess(res.elapsed_sec, 6.0)

    def test_prepare_subprocess_env_domestic_vs_overseas(self):
        from ia_desktop.core.process import prepare_subprocess_env

        base = {"PATH": os.environ.get("PATH", ""), "HTTP_PROXY": "http://127.0.0.1:7890", "HTTPS_PROXY": "http://127.0.0.1:7890"}
        dom = prepare_subprocess_env(base_env=base, domestic_only=True)
        self.assertNotIn("HTTP_PROXY", dom)
        self.assertNotIn("HTTPS_PROXY", dom)
        self.assertEqual(dom.get("IA_BYPASS_SYSTEM_PROXY"), "1")
        self.assertEqual(dom.get("NO_PROXY"), "*")

        with mock.patch("ia_desktop.net.transport.active_proxy_for_subprocesses", return_value=("http://127.0.0.1:7897", False)):
            ov = prepare_subprocess_env(base_env={"PATH": ""}, domestic_only=False)
        self.assertEqual(ov.get("HTTP_PROXY"), "http://127.0.0.1:7897")
        self.assertEqual(ov.get("HTTPS_PROXY"), "http://127.0.0.1:7897")
        self.assertEqual(ov.get("YF_PROXY"), "http://127.0.0.1:7897")
        self.assertNotIn("IA_BYPASS_SYSTEM_PROXY", ov)

        with mock.patch("ia_desktop.net.transport.active_proxy_for_subprocesses", return_value=("", True)):
            byp = prepare_subprocess_env(base_env=base, domestic_only=False)
        self.assertNotIn("HTTP_PROXY", byp)
        self.assertEqual(byp.get("IA_BYPASS_SYSTEM_PROXY"), "1")
        self.assertEqual(byp.get("NO_PROXY"), "*")


class WeeklyPipelineOrchestratorTests(unittest.TestCase):
    def test_discover_weekly_steps_parses_real_upstream_run_weekly(self):
        from ia_desktop.sources.pipeline import discover_weekly_steps

        steps = discover_weekly_steps(ROOT)
        self.assertEqual(len(steps), 15)
        by_script = {s.script: s for s in steps}
        self.assertTrue(by_script["global_market_collector.py"].critical)
        self.assertFalse(by_script["news_collector.py"].critical)
        self.assertIn("snapshot_builder.py", by_script["macro_scorecard.py"].deps)
        self.assertIn("macro_collector.py", by_script["macro_scorecard.py"].deps)
        self.assertIn("data_assembler.py", by_script["data_validator.py"].deps)
        self.assertEqual(by_script["data_retention.py"].deps, ())
        self.assertGreaterEqual(by_script["china_market_collector.py"].timeout_sec, 900.0)
        for s_180 in ("japan_rate_collector.py", "jp_market_collector.py", "ea_market_collector.py", "shiller_collector.py"):
            self.assertEqual(by_script[s_180].timeout_sec, 180.0)

    def test_runner_reports_partial_failures_and_uses_900s_for_china_collector(self):
        from ia_desktop.core.process import ProcessResult
        from ia_desktop.sources import runner

        seen_timeouts: list[tuple[str, float]] = []
        progress_msgs: list[tuple[int, str]] = []
        streamed_lines: list[str] = []

        def _fake_run(cmd, **kwargs):
            joined = " ".join(str(x) for x in cmd)
            seen_timeouts.append((joined, float(kwargs.get("timeout", 0))))
            if "china_market_collector" in joined:
                return ProcessResult(returncode=124, output="", elapsed_sec=900.0, timed_out=True)
            if "snapshot_builder" in joined:
                return ProcessResult(returncode=1, output="boom", elapsed_sec=1.5)
            return ProcessResult(returncode=0, output="ok", elapsed_sec=2.0)

        with (
            mock.patch.object(runner.cfg_mod, "load_data_source_config", return_value={}),
            mock.patch.object(runner.transport, "route_for_host", return_value="direct"),
            mock.patch.object(runner, "fetch_all_central_banks", return_value={"metrics": [{"id": "FED"}]}),
            mock.patch.object(runner, "run_streaming_process", side_effect=_fake_run),
        ):
            out = runner.run_macro_update_with_progress(
                group="cn_hk",
                progress_cb=lambda p, m: progress_msgs.append((p, m)),
                on_line=streamed_lines.append,
            )

        china_to = [t for cmd, t in seen_timeouts if "china_market_collector" in cmd]
        self.assertEqual(china_to, [900.0])
        self.assertIn("异常项", progress_msgs[-1][1])
        self.assertIn("研究快照构建", progress_msgs[-1][1])
        self.assertTrue(any("超时" in ln for ln in streamed_lines))
        self.assertIn("异常项", out)

    def test_parallel_pipeline_runs_wave1_enforces_dag_skips_and_writes_ledger(self):
        from ia_desktop.sources import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            scripts_dir = tmp_root / "scripts"
            scripts_dir.mkdir(parents=True)
            # Copy real upstream run_weekly.py so AST discovery runs against real DAG
            (tmp_root / "run_weekly.py").write_text((ROOT / "run_weekly.py").read_text(encoding="utf-8"), encoding="utf-8")

            steps = pipeline.discover_weekly_steps(tmp_root)
            for s in steps:
                if s.script == "macro_collector.py":
                    body = "import sys; print('simulated failure'); sys.exit(1)\n"
                else:
                    body = f"print('ok:{s.script}')\n"
                (scripts_dir / s.script).write_text(body, encoding="utf-8")

            step_events: list[tuple[int, str]] = []
            with (
                mock.patch.object(pipeline, "load_data_source_config", return_value={}),
                mock.patch.object(pipeline.transport, "route_for_host", return_value="direct"),
                mock.patch.object(pipeline, "fetch_all_central_banks", return_value={"metrics": [{"id": "FED_EFFR"}]}),
                mock.patch("ia_desktop.net.transport.active_proxy_for_subprocesses", return_value=("", False)),
            ):
                summary = pipeline.run_weekly_pipeline(
                    mode="parallel",
                    root=tmp_root,
                    max_workers=4,
                    on_step_update=lambda idx, info: step_events.append((idx, str(info.get("status")))),
                )

            self.assertFalse(summary.ok)
            self.assertFalse(summary.cancelled)
            self.assertFalse(summary.allow_formal_report)
            by_script = {o.step.script: o for o in summary.outcomes}
            self.assertEqual(by_script["macro_collector.py"].status, "failed")
            self.assertTrue(by_script["global_market_collector.py"].ok)
            self.assertTrue(by_script["snapshot_builder.py"].ok)
            # Downstream formal steps depending on macro_collector.py MUST be skipped
            for dep_script in ("macro_scorecard.py", "correlation_calculator.py", "data_assembler.py", "data_validator.py"):
                self.assertEqual(by_script[dep_script].status, "skipped", f"{dep_script} should be skipped")
                self.assertTrue(by_script[dep_script].skipped)
            # Independent retention step still runs
            self.assertTrue(by_script["data_retention.py"].ok)
            # Ledger file written atomically
            self.assertTrue(summary.ledger_path and Path(summary.ledger_path).is_file())
            ledger = core_storage.read_json_file(Path(summary.ledger_path))
            self.assertFalse(ledger["allow_formal_report"])
            self.assertEqual(len(ledger["steps"]), 15)
            self.assertTrue(len(step_events) >= 15)

    def test_parallel_pipeline_respects_cancel_event(self):
        from ia_desktop.sources import pipeline

        ev = threading.Event()
        ev.set()
        with (
            mock.patch.object(pipeline, "load_data_source_config", return_value={}),
            mock.patch.object(pipeline.transport, "route_for_host", return_value="direct"),
            mock.patch.object(pipeline, "fetch_all_central_banks", return_value={"metrics": []}),
        ):
            summary = pipeline.run_weekly_pipeline(mode="parallel", root=ROOT, cancel_event=ev)
        self.assertTrue(summary.cancelled)
        self.assertFalse(summary.ok)


class RuntimeCompatAndBridgeTests(unittest.TestCase):
    def test_proxy_bypass_compat_clears_urllib_and_requests_proxies(self):
        import urllib.request
        import requests.utils
        from ia_desktop.core import compat

        compat.patch_proxy_bypass_compat()
        with mock.patch.dict(os.environ, {"IA_BYPASS_SYSTEM_PROXY": "1", "HTTP_PROXY": "http://127.0.0.1:9999"}, clear=False):
            self.assertEqual(urllib.request.getproxies(), {})
            self.assertEqual(requests.utils.getproxies(), {})

    def test_default_network_timeout_prevents_infinite_hangs(self):
        import socket
        import requests
        from ia_desktop.core import compat

        compat.patch_ssl_compat()
        self.assertIsNotNone(socket.getdefaulttimeout())
        self.assertEqual(compat.DEFAULT_NETWORK_TIMEOUT, 25.0)
        self.assertTrue(getattr(requests.Session.request, "_ia_timeout_patched", False))

    def test_disk_scripts_finder_resolves_modules_and_packages_to_scripts_dir(self):
        from ia_desktop.core.compat import _DiskScriptsFinder

        finder = _DiskScriptsFinder(ROOT / "scripts")
        spec_mod = finder.find_spec("fact_engine")
        self.assertIsNotNone(spec_mod)
        assert spec_mod is not None and spec_mod.origin is not None
        self.assertEqual(Path(spec_mod.origin).resolve(), (ROOT / "scripts" / "fact_engine.py").resolve())

        spec_pkg = finder.find_spec("research_contract")
        self.assertIsNotNone(spec_pkg)
        assert spec_pkg is not None and spec_pkg.origin is not None
        self.assertEqual(Path(spec_pkg.origin).resolve(), (ROOT / "scripts" / "research_contract" / "__init__.py").resolve())

        spec_sub = finder.find_spec("research_contract.scorecard_spec")
        self.assertIsNotNone(spec_sub)
        assert spec_sub is not None and spec_sub.origin is not None
        self.assertEqual(Path(spec_sub.origin).resolve(), (ROOT / "scripts" / "research_contract" / "scorecard_spec.py").resolve())
        self.assertIsNone(finder.find_spec("json"))

    def test_windows_fcntl_shim_locks_and_unlocks_via_msvcrt(self):
        from ia_desktop.core.compat import _build_windows_fcntl_module

        calls: list[tuple[int, int, int]] = []

        class _FakeMsvcrt:
            LK_UNLCK = 0
            LK_LOCK = 1
            LK_NBLCK = 2

            @staticmethod
            def locking(fd: int, mode: int, nbytes: int) -> None:
                calls.append((fd, mode, nbytes))

        fake_fcntl = _build_windows_fcntl_module(_FakeMsvcrt)
        with tempfile.NamedTemporaryFile(mode="w+") as tf:
            fake_fcntl.flock(tf.fileno(), fake_fcntl.LOCK_EX)
            fake_fcntl.flock(tf.fileno(), fake_fcntl.LOCK_EX | fake_fcntl.LOCK_NB)
            fake_fcntl.flock(tf.fileno(), fake_fcntl.LOCK_UN)
            fd_num = tf.fileno()
        self.assertEqual(
            calls,
            [
                (fd_num, _FakeMsvcrt.LK_LOCK, 1),
                (fd_num, _FakeMsvcrt.LK_NBLCK, 1),
                (fd_num, _FakeMsvcrt.LK_UNLCK, 1),
            ],
        )

    def test_tushare_no_token_sleep_bypass_only_skips_index_daily_without_token(self):
        import time as _time
        from ia_desktop.core import compat

        compat.patch_tushare_no_token_sleep_bypass()
        ns: dict[str, object] = {"time": _time}
        src = "def _index_daily():\n    time.sleep(61.0)\n"
        exec(compile(src, "/tmp/scripts/china_market_collector.py", "exec"), ns)
        fn = ns["_index_daily"]
        assert callable(fn)

        with mock.patch.object(compat, "_has_tushare_credentials", return_value=False):
            t0 = _time.monotonic()
            fn()
            self.assertLess(_time.monotonic() - t0, 2.0)

        # Normal tiny sleep outside _index_daily still works normally
        t1 = _time.monotonic()
        _time.sleep(0.02)
        self.assertGreaterEqual(_time.monotonic() - t1, 0.01)

    def test_editable_endpoint_catalog_url_rewrite_and_akshare_120_compat(self):
        import types
        from ia_desktop.core import compat
        from ia_desktop.sources import endpoints

        self.assertGreaterEqual(len(endpoints.ENDPOINT_CATALOG), 40)
        self.assertEqual(len(endpoints.ENDPOINT_CATALOG), len(endpoints.ENDPOINT_BY_ID))
        self.assertTrue(hasattr(data_sources, "list_all_endpoints"))
        self.assertTrue(hasattr(data_sources, "test_single_endpoint"))

        # URL override rewriting (exact & prefix)
        custom_cfg = {
            "EP_BBK_BUND_10Y": "https://mirror.example/bbk/WU3146.csv",
            "EP_YAHOO_BASE": "https://yahoo-mirror.example",
        }
        self.assertEqual(
            endpoints.rewrite_endpoint_url(
                "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146?format=csv",
                cfg=custom_cfg,
            ),
            "https://mirror.example/bbk/WU3146.csv",
        )
        self.assertEqual(
            endpoints.rewrite_endpoint_url(
                "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=5d",
                cfg=custom_cfg,
            ),
            "https://yahoo-mirror.example/v8/finance/chart/%5EGSPC?range=5d",
        )

        # AkShare 1.20.x rename routing + LPR Chinese->English column bridge + user override
        class _FakeDF(dict):
            @property
            def columns(self):
                return list(self.keys())

        fake_ak = types.ModuleType("akshare")
        setattr(fake_ak, "index_zh_daily_em", lambda symbol="": f"em:{symbol}")
        setattr(fake_ak, "index_zh_daily_tx", lambda symbol="": f"tx:{symbol}")
        setattr(fake_ak, "index_hk_daily_em", lambda symbol="": f"hk_em:{symbol}")
        setattr(fake_ak, "index_hk_daily_sina", lambda symbol="": f"hk_sina:{symbol}")
        setattr(
            fake_ak,
            "interest_rate_lpr_em",
            lambda: _FakeDF({"日期": ["2026-11-20"], "1年期LPR": [3.0], "5年期以上LPR": [3.5]}),
        )

        saved_orig = dict(compat._AKSHARE_ORIGINALS)
        compat._AKSHARE_ORIGINALS.clear()
        from ia_desktop.sources import cn_datacenter, cn_index_fallback
        cn_index_fallback.reset_cn_index_fallback_state()
        cn_datacenter.reset_cn_datacenter_state()
        try:
            compat.apply_akshare_compat(fake_ak, cfg={"CN_INDEX_SOURCE_ORDER": "em"})
            self.assertEqual(fake_ak.stock_zh_index_daily_em(symbol="sh000001"), "em:sh000001")
            self.assertEqual(fake_ak.stock_hk_index_daily_em(symbol="HSAHP"), "hk_em:HSAHP")
            self.assertEqual(fake_ak.stock_hk_index_daily_sina(symbol="HSAHP"), "hk_sina:HSAHP")
            self.assertTrue(callable(getattr(fake_ak, "stock_margin_sse", None)))
            self.assertTrue(callable(getattr(fake_ak, "stock_margin_szse", None)))
            self.assertTrue(callable(getattr(fake_ak, "stock_hsgt_hist_em", None)))
            with mock.patch.object(cn_datacenter, "fetch_lpr_fast_df", side_effect=OSError("offline test")):
                lpr_df = fake_ak.macro_china_lpr()
            self.assertEqual(lpr_df["TRADE_DATE"], ["2026-11-20"])
            self.assertEqual(lpr_df["LPR1Y"], [3.0])
            self.assertEqual(lpr_df["LPR5Y"], [3.5])

            # User edits AK_INDEX_DAILY_EM in GUI to index_zh_daily_tx
            cn_index_fallback.reset_cn_index_fallback_state()
            compat.apply_akshare_compat(fake_ak, cfg={"AK_INDEX_DAILY_EM": "index_zh_daily_tx"})
            self.assertEqual(fake_ak.stock_zh_index_daily_em(symbol="sh000001"), "tx:sh000001")
        finally:
            cn_index_fallback.reset_cn_index_fallback_state()
            cn_datacenter.reset_cn_datacenter_state()
            compat._AKSHARE_ORIGINALS.clear()
            compat._AKSHARE_ORIGINALS.update(saved_orig)

    def test_tushare_invalid_token_trips_circuit_breaker_and_skips_61s_sleeps(self):
        import time as _time
        import types
        from ia_desktop.core import compat

        compat.reset_tushare_circuit_breaker()
        compat.patch_tushare_no_token_sleep_bypass()

        class _FakeClient:
            def __init__(self):
                self.calls = 0

            def query(self, api_name, fields="", **kwargs):
                self.calls += 1
                raise Exception("您的token不对，请确认。")

        fake_client = _FakeClient()
        fake_ts = types.ModuleType("tushare")
        setattr(fake_ts, "pro_api", lambda token="": fake_client)
        compat.apply_tushare_compat(fake_ts)

        try:
            pro = fake_ts.pro_api("bad-token")
            with self.assertRaises(Exception):
                pro.query("index_daily", ts_code="000001.SH")
            self.assertEqual(fake_client.calls, 1)
            self.assertTrue(compat._TUSHARE_AUTH_FAILED)

            # Second call fails fast without hitting upstream again
            with self.assertRaises(RuntimeError):
                pro.query("index_daily", ts_code="399001.SZ")
            self.assertEqual(fake_client.calls, 1)

            # And _index_daily 61s sleep is immediately skipped even when TUSHARE_TOKEN is non-empty!
            ns: dict[str, object] = {"time": _time}
            exec(compile("def _index_daily():\n    time.sleep(61.0)\n", "/tmp/scripts/china_market_collector.py", "exec"), ns)
            with mock.patch.object(compat, "_has_tushare_credentials", return_value=True):
                t0 = _time.monotonic()
                ns["_index_daily"]()  # type: ignore[operator]
                self.assertLess(_time.monotonic() - t0, 2.0)
        finally:
            compat.reset_tushare_circuit_breaker()

    def test_tushare_hourly_rate_limit_trips_circuit_breaker_and_skips_61s_sleeps(self):
        import time as _time
        import types
        from ia_desktop.core import compat

        compat.reset_tushare_circuit_breaker()
        compat.patch_tushare_no_token_sleep_bypass()

        class _HourlyLimitedClient:
            def __init__(self):
                self.calls = 0

            def query(self, api_name, fields="", **kwargs):
                self.calls += 1
                raise Exception("抱歉，您访问接口(index_daily)频率超限(1次/小时)，具体频次详情：https://tushare.pro/document/1?doc_id=108。")

        fake_client = _HourlyLimitedClient()
        fake_ts = types.ModuleType("tushare")
        setattr(fake_ts, "pro_api", lambda token="": fake_client)
        compat.apply_tushare_compat(fake_ts)

        try:
            pro = fake_ts.pro_api("free-tier-token")
            with self.assertRaises(Exception):
                pro.query("index_daily", ts_code="399001.SZ")
            self.assertEqual(fake_client.calls, 1)
            self.assertTrue(compat._TUSHARE_INDEX_DAILY_DISABLED)

            # Subsequent index_daily calls fail fast without touching Tushare
            with self.assertRaises(RuntimeError):
                pro.query("index_daily", ts_code="399006.SZ")
            self.assertEqual(fake_client.calls, 1)

            # And _index_daily 61s sleep is skipped immediately
            ns: dict[str, object] = {"time": _time}
            exec(compile("def _index_daily():\n    time.sleep(61.0)\n", "/tmp/scripts/china_market_collector.py", "exec"), ns)
            with mock.patch.object(compat, "_has_tushare_credentials", return_value=True):
                t0 = _time.monotonic()
                ns["_index_daily"]()  # type: ignore[operator]
                self.assertLess(_time.monotonic() - t0, 2.0)
        finally:
            compat.reset_tushare_circuit_breaker()

    def test_clearing_tushare_token_persists_empty_and_blocks_tk_csv_resurrection(self):
        import types
        from ia_desktop.core import compat

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orig_base, orig_root, orig_user, orig_cfg = (
                core_config.BASE_DIR,
                core_config.ROOT_DIR,
                core_config.USER_DATA_DIR,
                core_config.CONFIG_FILE,
            )
            saved_tok = os.environ.get("TUSHARE_TOKEN")
            compat.reset_tushare_circuit_breaker()
            try:
                core_config.BASE_DIR = root / "base"
                core_config.ROOT_DIR = root / "base"
                core_config.USER_DATA_DIR = root / "user"
                core_config.CONFIG_FILE = core_config.USER_DATA_DIR / "data_sources_config.json"

                core_config.save_data_source_config({"TUSHARE_TOKEN": "tok-old-123"})
                self.assertEqual(core_config.load_data_source_config()["TUSHARE_TOKEN"], "tok-old-123")
                self.assertEqual(os.environ.get("TUSHARE_TOKEN"), "tok-old-123")

                # Clear TUSHARE_TOKEN and save
                saved = core_config.save_data_source_config({"TUSHARE_TOKEN": ""})
                self.assertEqual(saved["TUSHARE_TOKEN"], "")
                self.assertNotIn("TUSHARE_TOKEN", os.environ)
                self.assertEqual(core_config.load_data_source_config()["TUSHARE_TOKEN"], "")
                self.assertNotIn("TUSHARE_TOKEN", core_storage.parse_env_file(core_config.USER_DATA_DIR / ".env"))
                self.assertTrue(compat._tushare_explicitly_cleared())

                # Even if a stale ~/tk.csv exists, explicitly cleared TUSHARE_TOKEN must NOT resurrect it
                fake_home = root / "home"
                fake_home.mkdir()
                (fake_home / "tk.csv").write_text("stale-tk-token", encoding="utf-8")
                with mock.patch.object(Path, "home", return_value=fake_home):
                    self.assertFalse(compat._has_tushare_credentials())

                orig_called = []
                fake_ts = types.ModuleType("tushare")
                setattr(fake_ts, "pro_api", lambda token="": orig_called.append(token))
                compat.apply_tushare_compat(fake_ts)
                pro = fake_ts.pro_api("")
                self.assertEqual(orig_called, [])
                with self.assertRaises(RuntimeError):
                    pro.index_daily(ts_code="000001.SH")
            finally:
                compat.reset_tushare_circuit_breaker()
                core_config.BASE_DIR, core_config.ROOT_DIR, core_config.USER_DATA_DIR, core_config.CONFIG_FILE = (
                    orig_base,
                    orig_root,
                    orig_user,
                    orig_cfg,
                )
                if saved_tok is None:
                    os.environ.pop("TUSHARE_TOKEN", None)
                else:
                    os.environ["TUSHARE_TOKEN"] = saved_tok

    def test_cn_index_fallback_ths_tencent_parsers_and_em_failover(self):
        import pandas as pd
        from ia_desktop.sources import cn_index_fallback as cif

        # 1. Symbol mapping & provider list (iFinD removed; Fuyao/THS public/Tencent/EM remain)
        self.assertEqual(cif.normalize_cn_symbol("000001.SH"), "sh000001")
        self.assertEqual(cif.to_ths_index_code("sh000001"), "1A0001")
        self.assertEqual(cif.to_ths_index_code("sz399001"), "399001")
        self.assertEqual(cif.to_ths_index_code("sh000300"), "1B0300")
        self.assertEqual(cif.DEFAULT_CN_INDEX_SOURCE_ORDER, "fuyao,ths,tx,em,sina")
        self.assertNotIn("ifind", cif.VALID_PROVIDERS)
        self.assertIn("sina", cif.VALID_PROVIDERS)
        self.assertEqual(cif.parse_source_order("ifind,tx,ths"), ["tx", "ths"])
        self.assertIsNone(cif._to_float("inf"))
        self.assertIsNone(cif._to_float(float("nan")))

        # 2. 同花顺公开行情 JSONP parser (amount in CNY yuan)
        ths_jsonp = (
            'quotebridge_v4_line_zs_1A0001_01_2026({"data":'
            '"20261209,3610.0,3655.0,3605.0,3640.5,51000000000,780000000000.00,1.1,,,0;'
            '20261210,3641.0,3660.0,3635.0,3652.71,56000000000,851880000000.00,1.2,,,0"})'
        )
        ths_rows = cif.parse_ths_jsonp_rows(ths_jsonp)
        self.assertEqual(len(ths_rows), 2)
        self.assertEqual(ths_rows[-1]["date"], "2026-12-10")
        self.assertAlmostEqual(ths_rows[-1]["close"], 3652.71)
        self.assertAlmostEqual(ths_rows[-1]["amount"], 851880000000.0)  # 8518.8 亿元 = 8.5188e11 元

        # 3. 腾讯证券 JSONP + pure JSON + 6-col parser (amount in 万元 -> ×10000 -> 元)
        tx_jsonp = (
            'kline_dayqfq={"code":0,"data":{"sz399001":{"day":['
            '["2026-12-10","11200.0","11250.5","11300.0","11150.0","600000000",{},"1.5","92000000.0"]'
            ']}}}'
        )
        tx_rows = cif.parse_tencent_kline_payload(tx_jsonp, "sz399001")
        self.assertEqual(len(tx_rows), 1)
        self.assertEqual(tx_rows[0]["date"], "2026-12-10")
        self.assertAlmostEqual(tx_rows[0]["close"], 11250.5)
        self.assertAlmostEqual(tx_rows[0]["amount"], 920000000000.0)  # 9200亿元 in 元
        self.assertAlmostEqual(tx_rows[0]["volume"], 60000000000.0)   # 手 -> 股

        tx_pure_json = '{"code":0,"data":{"sh000001":{"day":[["2026-12-15","3615.5","3627.56","3642.4","3615.5","442483357"]]}}}'
        tx6 = cif.parse_tencent_kline_payload(tx_pure_json, "sh000001")
        self.assertEqual(len(tx6), 1)
        self.assertEqual(tx6[0]["amount"], 0.0)

        # 3b. 新浪财经 K线 parser & strict skip for sh000001/sz399001 (require_amount=True)
        sina_rows = cif.parse_sina_kline_rows('[{"day":"2026-12-15","open":"2307.7","high":"2339.4","low":"2289.0","close":"2329.16","volume":"13808364244"}]')
        self.assertEqual(len(sina_rows), 1)
        self.assertAlmostEqual(sina_rows[0]["close"], 2329.16)
        self.assertEqual(sina_rows[0]["amount"], 0.0)

        # 4. Router failover: EM push2 throttle trips circuit breaker once, switches to THS, and caches repeat queries
        cif.reset_cn_index_fallback_state()
        em_calls: list[str] = []
        ths_calls: list[str] = []

        def _broken_em(symbol=""):
            em_calls.append(symbol)
            raise ConnectionError("东方财富 push2 行情服务器断开了连接，当前 IP 被临时限流")

        def _mock_ths(symbol, **kw):
            ths_calls.append(symbol)
            return pd.DataFrame([{
                "date": "2026-12-10",
                "open": 3641.0,
                "close": 3652.71,
                "high": 3660.0,
                "low": 3635.0,
                "volume": 56000000000.0,
                "amount": 851880000000.0,
            }])

        try:
            with mock.patch.object(cif, "fetch_from_ths_public", side_effect=_mock_ths):
                df1 = cif.fetch_cn_index_daily("sh000001", em_fn=_broken_em, cfg={"CN_INDEX_SOURCE_ORDER": "em,ths,tx"})
                self.assertEqual(len(df1), 1)
                self.assertEqual(em_calls, ["sh000001"])
                self.assertEqual(ths_calls, ["sh000001"])

                # Repeat call for sh000001 (e.g. fetch_turnover) hits cache with 0 extra network calls
                df1_again = cif.fetch_cn_index_daily("sh000001", em_fn=_broken_em, cfg={"CN_INDEX_SOURCE_ORDER": "em,ths,tx"})
                self.assertEqual(len(df1_again), 1)
                self.assertEqual(ths_calls, ["sh000001"])

                # Next symbol sz399001 skips circuit-broken EM directly and goes straight to THS
                df2 = cif.fetch_cn_index_daily("sz399001", em_fn=_broken_em, cfg={"CN_INDEX_SOURCE_ORDER": "em,ths,tx"})
                self.assertEqual(len(df2), 1)
                self.assertEqual(em_calls, ["sh000001"])  # EM was NOT hammered again!
                self.assertEqual(ths_calls, ["sh000001", "sz399001"])

            # Sina is skipped (0 calls) for sh000001, but allowed for sz399006
            cif.reset_cn_index_fallback_state()
            sina_calls: list[str] = []
            def _mock_sina(symbol, **kw):
                sina_calls.append(symbol)
                return pd.DataFrame([{"date": "2026-12-15", "open": 2307.7, "close": 2329.16, "high": 2339.4, "low": 2289.0, "volume": 1e10, "amount": 0.0}])
            with mock.patch.object(cif, "fetch_from_sina_cn", side_effect=_mock_sina):
                with self.assertRaises(RuntimeError):
                    cif.fetch_cn_index_daily("sh000001", cfg={"CN_INDEX_SOURCE_ORDER": "sina"})
                self.assertEqual(sina_calls, [])
                df_cyb = cif.fetch_cn_index_daily("sz399006", cfg={"CN_INDEX_SOURCE_ORDER": "sina"})
                self.assertAlmostEqual(float(df_cyb["close"].iloc[-1]), 2329.16)
                self.assertEqual(sina_calls, ["sz399006"])

            # Tencent dual-host mirror failover: proxy.finance.qq.com fails -> web.ifzq.gtimg.cn pure JSON (no _var)
            tx_reqs: list[tuple[str, dict]] = []

            class _FakeResp:
                text = '{"code":0,"data":{"sz399001":{"day":[["2026-12-15","11200.0","11250.5","11300.0","11150.0","600000000",{},"1.5","92000000.0"]]}}}'

                def raise_for_status(self):
                    return None

            class _FakeSess:
                def get(self, url, params=None, headers=None, timeout=None):
                    tx_reqs.append((url, dict(params or {})))
                    if "proxy.finance.qq.com" in url:
                        raise ConnectionError("primary reset")
                    return _FakeResp()

                def close(self):
                    return None

            with mock.patch.object(cif, "_direct_requests_session", return_value=_FakeSess()):
                df_tx_m = cif.fetch_from_tencent_cn("sz399001", start_date="20260101", end_date="20261215", max_chunks=1)
            self.assertEqual(len(tx_reqs), 2)
            self.assertIn("proxy.finance.qq.com", tx_reqs[0][0])
            self.assertIn("_var", tx_reqs[0][1])
            self.assertIn("web.ifzq.gtimg.cn", tx_reqs[1][0])
            self.assertNotIn("_var", tx_reqs[1][1])
            self.assertAlmostEqual(float(df_tx_m["amount"].iloc[-1]), 920000000000.0)

            # 5. cn_datacenter: SZSE margin unit fix (亿元->元), 10054 fallback, SSE-down aggregate (no double count), southbound & LPR fast paths
            from ia_desktop.sources import cn_datacenter as cndc
            cndc.reset_cn_datacenter_state()
            try:
                sz_yi = pd.DataFrame([{"融资余额": 10588.0, "融券余额": 120.5, "融券余量": 5000000.0}])
                sz_yuan, scaled = cndc.normalize_szse_margin_df(sz_yi)
                self.assertTrue(scaled)
                self.assertAlmostEqual(float(sz_yuan["融资余额"].iloc[0]), 1.0588e12)
                self.assertAlmostEqual(float(sz_yuan["融券余额"].iloc[0]), 1.205e10)
                self.assertAlmostEqual(float(sz_yuan["融券余量"].iloc[0]), 5000000.0)  # share count untouched
                _, scaled2 = cndc.normalize_szse_margin_df(sz_yuan)
                self.assertFalse(scaled2)  # idempotent

                lshj_payload = {"result": {"data": [{"DIM_DATE": "2026-12-15 00:00:00", "RZYE": 2201263855682, "RQYE": 29805059200}]}}
                w_sse = cndc.wrap_margin_sse(lambda **kw: pd.DataFrame([{"信用交易日期": "20261215", "融资余额": 1.17e12, "融券余量金额": 1.5e10}]), fetcher=lambda u: lshj_payload)
                w_szse = cndc.wrap_margin_szse(lambda **kw: (_ for _ in ()).throw(ConnectionResetError(10054, "reset")), fetcher=lambda u: lshj_payload)
                sse_df = w_sse(start_date="20261201", end_date="20261216")
                szse_df = w_szse(date="20261215")
                tot_rz = float(sse_df["融资余额"].iloc[-1]) + float(szse_df["融资余额"].sum())
                tot_rq = float(sse_df["融券余量金额"].iloc[-1]) + float(szse_df["融券余额"].sum())
                self.assertAlmostEqual(tot_rz, 2201263855682.0)
                self.assertAlmostEqual(tot_rq, 29805059200.0)

                # Both exchanges down -> SSE returns aggregate, SZSE returns 0 (no double counting)
                cndc.reset_cn_datacenter_state()
                w_sse_down = cndc.wrap_margin_sse(lambda **kw: (_ for _ in ()).throw(OSError("blocked")), fetcher=lambda u: lshj_payload)
                w_szse_down = cndc.wrap_margin_szse(lambda **kw: (_ for _ in ()).throw(AssertionError("should not call SZSE")), fetcher=lambda u: lshj_payload)
                s_agg = w_sse_down()
                z_zero = w_szse_down(date="20261215")
                self.assertAlmostEqual(float(s_agg["融资余额"].iloc[-1]) + float(z_zero["融资余额"].sum()), 2201263855682.0)

                sb_df = cndc.fetch_southbound_fast_df(fetcher=lambda u: {"result": {"data": [{"TRADE_DATE": "2026-12-15 00:00:00", "NET_DEAL_AMT": 10277.2}]}})
                self.assertAlmostEqual(float(sb_df["当日成交净买额"].iloc[-1]) * 100.0, 10277.2)
                lpr_df = cndc.fetch_lpr_fast_df(fetcher=lambda u: {"result": {"data": [{"TRADE_DATE": "2026-11-20 00:00:00", "LPR1Y": 3, "LPR5Y": 3.5}]}})
                self.assertEqual((lpr_df["TRADE_DATE"].iloc[-1], float(lpr_df["LPR1Y"].iloc[-1])), ("2026-11-20", 3.0))
            finally:
                cndc.reset_cn_datacenter_state()
        finally:
            cif.reset_cn_index_fallback_state()

    def test_cn_datacenter_and_sina_pure_parsers_offline(self):
        from ia_desktop.sources import cn_datacenter as cndc
        from ia_desktop.sources import cn_index_fallback as cif
        from ia_desktop.sources import fuyao

        # Strict finite-number guards reject booleans, NaN, and Infinity
        for bad in (None, True, False, "", "--", "nan", "inf", "-inf", float("nan"), float("inf")):
            self.assertIsNone(cndc._finite_float(bad))
            self.assertIsNone(cif._to_float(bad))
            self.assertIsNone(fuyao._to_float(bad))

        # URL builders
        dc_url = cndc.build_datacenter_url("RPT_MUTUAL_DEAL_HISTORY", filter_expr='(MUTUAL_TYPE="006")', sort_column="TRADE_DATE", page_size=30)
        self.assertIn("reportName=RPT_MUTUAL_DEAL_HISTORY", dc_url)
        self.assertIn("pageSize=30", dc_url)
        sina_url = cif.build_sina_kline_url("399006.SZ", count=9999)
        self.assertIn("symbol=sz399006", sina_url)
        self.assertIn("datalen=2500", sina_url)

        # Pure parsers & RPTA_RZRQ_LSHJ -> RPTA_WEB_MARGIN_DAILYTRADE (CSFC 亿元 -> 元) failover
        daily_payload = {"result": {"data": [
            {"STATISTICS_DATE": "2026-12-15 00:00:00", "FIN_BALANCE": 22012.51, "LOAN_BALANCE": 298.14},
            {"STATISTICS_DATE": "2026-12-14 00:00:00", "FIN_BALANCE": "nan", "LOAN_BALANCE": 1.0},
        ]}}
        daily_rows = cndc.parse_margin_dailytrade_rows(daily_payload)
        self.assertEqual(len(daily_rows), 1)
        self.assertAlmostEqual(daily_rows[0]["rzye"], 22012.51e8)
        self.assertAlmostEqual(daily_rows[0]["rqye"], 298.14e8)

        seen_reports: list[str] = []

        def _csfc_fallback(url: str):
            seen_reports.append(url)
            if "RPTA_RZRQ_LSHJ" in url:
                raise ConnectionError("primary down")
            return daily_payload

        totals = cndc.fetch_market_margin_totals(fetcher=_csfc_fallback)
        self.assertEqual(len(seen_reports), 2)
        self.assertEqual(totals["20261215"]["report"], "RPTA_WEB_MARGIN_DAILYTRADE")
        self.assertAlmostEqual(totals["20261215"]["rzrqye"], 22310.65e8)

        # Wrapper fallbacks & non-southbound pass-through (zero pandas required)
        w_sb = cndc.wrap_southbound_em(lambda symbol="": f"orig:{symbol}", fetcher=lambda u: (_ for _ in ()).throw(AssertionError("unexpected fetch")))
        self.assertEqual(w_sb(symbol="北向资金"), "orig:北向资金")
        with mock.patch.object(cndc, "fetch_southbound_fast_df", side_effect=OSError("down")):
            self.assertEqual(w_sb(symbol="南向资金"), "orig:南向资金")
        w_lpr = cndc.wrap_lpr_em(lambda: "orig:lpr")
        with mock.patch.object(cndc, "fetch_lpr_fast_df", side_effect=OSError("down")):
            self.assertEqual(w_lpr(), "orig:lpr")

        # Pure-JSON Tencent 11-col & 6-col, Sina rows, Asia/Shanghai TZ window, and proxy guard
        tx11 = cif.parse_tencent_kline_payload('{"code":0,"data":{"sh000001":{"day":[["2026-12-15","3615","3627","3642","3615","100",{},"1.0","85000"]]}}}', "sh000001")
        self.assertAlmostEqual(tx11[0]["amount"], 850000000.0)
        self.assertEqual(cif.parse_sina_kline_rows('[{"day":"2026-12-15","close":"2329.16","volume":"100"},{"day":"2026-12-16","close":"nan"}]')[0]["amount"], 0.0)
        s_ymd, e_ymd = cif._resolve_date_window()
        self.assertEqual((len(s_ymd), len(e_ymd)), (8, 8))
        self.assertEqual(cif.SHANGHAI_TZ.utcoffset(None).total_seconds(), 8 * 3600)
        self.assertEqual(len(cndc.parse_lpr_rate_rows({"result": {"data": [{"TRADE_DATE": "2026-11-20", "LPR1Y": 3, "LPR5Y": 3.5}, {"TRADE_DATE": "2026-10-20"}]}})), 1)
        self.assertTrue(core_config.is_misconfigured_proxy_url("https://money.finance.sina.com.cn"))
        self.assertTrue(core_config.is_misconfigured_proxy_url("https://datacenter-web.eastmoney.com"))

    def test_sources_page_token_clearing_and_ths_endpoints_exposed(self):
        import ast
        from ia_desktop.sources import endpoints, tester
        from ia_desktop.ui.bridge import parse_endpoint_test_result

        self.assertGreaterEqual(len(endpoints.ENDPOINT_CATALOG), 52)
        for key in (
            "CN_INDEX_SOURCE_ORDER",
            "EP_FUYAO_BASE",
            "FUYAO_API_KEY",
            "EP_THS_PUBLIC_LINE_BASE",
            "EP_TENCENT_CN_KLINE",
            "EP_SINA_CN_KLINE",
            "EP_EM_DATACENTER_BASE",
        ):
            self.assertIn(key, endpoints.ENDPOINT_BY_ID)
        for removed_key in ("EP_THS_IFIND_BASE", "THS_IFIND_REFRESH_TOKEN", "THS_IFIND_ACCESS_TOKEN"):
            self.assertNotIn(removed_key, endpoints.ENDPOINT_BY_ID)
        self.assertNotIn("ths_ifind", tester.ALL_TEST_SOURCE_IDS)
        self.assertIn("sina_cn", tester.ALL_TEST_SOURCE_IDS)
        self.assertIn("em_datacenter", tester.ALL_TEST_SOURCE_IDS)
        for clear_key in ("TUSHARE_TOKEN", "FUYAO_API_KEY"):
            self.assertIn(clear_key, core_config._CLEARABLE_KEYS)

        # Tab 1 single-endpoint test crosses TaskRunner's Signal(str, str) boundary via JSON
        ok_flag, ok_msg = parse_endpoint_test_result('{"id":"AK_INDEX_DAILY_EM","ok":true,"status":200,"message":"OK — parsed"}', None)
        self.assertTrue(ok_flag)
        self.assertEqual(ok_msg, "OK — parsed")
        fail_flag, fail_msg = parse_endpoint_test_result('{"ok":false,"message":"401 invalid"}', None)
        self.assertFalse(fail_flag)
        self.assertEqual(fail_msg, "401 invalid")
        err_flag, err_msg = parse_endpoint_test_result("", "timeout")
        self.assertFalse(err_flag)
        self.assertEqual(err_msg, "timeout")
        raw_flag, raw_msg = parse_endpoint_test_result("not-json", None)
        self.assertFalse(raw_flag)
        self.assertEqual(raw_msg, "not-json")

        src = (ROOT / "ia_desktop/ui/pages/sources_page.py").read_text(encoding="utf-8")
        self.assertIn("def _commit_pending_edits", src)
        self.assertIn("def _clear_selected_endpoint", src)
        self.assertIn("setClearButtonEnabled(True)", src)
        self.assertIn("le.textChanged.connect", src)
        self.assertIn("FUYAO_API_KEY", src)
        self.assertIn("parse_endpoint_test_result", src)
        self.assertNotIn("ifind", src.lower())
        self.assertNotIn('cfg.get(k) or os.environ.get(k, "")', src)

        # Guard against future run_bg _job() returning a raw dict across Signal(str, str)
        for page_path in sorted((ROOT / "ia_desktop/ui/pages").glob("*.py")):
            tree = ast.parse(page_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "_job" and node.returns is not None:
                    ret_src = ast.unparse(node.returns)
                    self.assertNotIn("dict", ret_src, f"{page_path.name}:{node.lineno} _job returns {ret_src}; must serialize to str")

    def test_fuyao_api_parsers_5y_clamp_batch_prefetch_and_config_upgrade(self):
        from datetime import datetime
        from ia_desktop.sources import cn_index_fallback as cif
        from ia_desktop.sources import fuyao

        # 1. Rolling 5-year window clamp (Asia/Shanghai) + leap-year Feb 29 handling
        ref_sh = datetime(2026, 12, 15, 18, 0, 0, tzinfo=fuyao.SHANGHAI_TZ)
        s_ms, e_ms, s_iso, e_iso, clamped = fuyao.clamp_fuyao_index_window("20161210", "20261215", now_sh=ref_sh, safety_days=2)
        self.assertTrue(clamped)
        self.assertEqual(s_iso, "2021-12-17")
        self.assertEqual(e_iso, "2026-12-15")
        self.assertLess(s_ms, e_ms)

        # Within 5-year window stays untouched
        _, _, s_ok, _, clamped_ok = fuyao.clamp_fuyao_index_window("20250101", "20251231", now_sh=ref_sh, safety_days=2)
        self.assertFalse(clamped_ok)
        self.assertEqual(s_ok, "2025-01-01")

        # Leap-year Feb 29 clamps safely to Mar 1 (+ safety_days) without ValueError
        leap_sh = datetime(2028, 2, 29, 10, 0, 0, tzinfo=fuyao.SHANGHAI_TZ)
        _, _, s_leap, _, clamped_leap = fuyao.clamp_fuyao_index_window("20200101", "20280229", now_sh=leap_sh, safety_days=2)
        self.assertTrue(clamped_leap)
        self.assertEqual(s_leap, "2023-03-03")

        # 2. Batch response parser: date_ms MUST decode in Asia/Shanghai (1716134400000 -> 2024-05-20, NOT 2024-05-19 UTC)
        payload = {
            "code": 0,
            "message": "success",
            "request_id": "req-1",
            "data": {
                "interval": "1d",
                "adjust": None,
                "item": [
                    {
                        "thscode": "000001.SH",
                        "timestamp": 1716134400000,
                        "item": [{
                            "date_ms": 1716134400000,
                            "open_price": 3108.22,
                            "high_price": 3125.74,
                            "low_price": 3101.15,
                            "close_price": 3120.68,
                            "volume": 281000000,
                            "turnover": 360000000000,
                        }],
                    },
                    {"thscode": "000852.SH", "timestamp": None, "item": []},
                ],
            },
        }
        parsed = fuyao.parse_fuyao_index_batch_response(payload)
        self.assertEqual(parsed["sh000001"][0]["date"], "2024-05-20")
        self.assertAlmostEqual(parsed["sh000001"][0]["close"], 3120.68)
        self.assertAlmostEqual(parsed["sh000001"][0]["amount"], 360000000000.0)
        self.assertEqual(parsed["sh000852"], [])

        # Typed errors: HTTP 429 / code=4001 (rate limit) and code=2001/2003 (auth)
        with self.assertRaises(fuyao.FuyaoApiError) as cm_429:
            fuyao.parse_fuyao_index_batch_response({}, http_status=429)
        self.assertTrue(cm_429.exception.is_rate_limit)
        with self.assertRaises(fuyao.FuyaoApiError) as cm_4001:
            fuyao.parse_fuyao_index_batch_response({"code": 4001, "message": "too fast"})
        self.assertTrue(cm_4001.exception.is_rate_limit)
        with self.assertRaises(fuyao.FuyaoApiError) as cm_2001:
            fuyao.parse_fuyao_index_batch_response({"code": 2001, "message": "invalid key"})
        self.assertTrue(cm_2001.exception.is_auth_error)

        # 3. 1-shot 6-index batch prefetch: 1 HTTP call serves sh000001 + sz399001 + repeat sh000001;
        #    missing sh000852 falls through to ths without firing a 2nd Fuyao batch call
        import pandas as pd

        cif.reset_cn_index_fallback_state()
        batch_calls: list[tuple[str, ...]] = []
        ths_calls: list[str] = []

        def _fake_batch(symbols, **kw):
            batch_calls.append(tuple(symbols))
            return (
                {
                    "sh000001": [{"date": "2026-12-10", "open": 3640.0, "close": 3652.71, "high": 3660.0, "low": 3630.0, "volume": 5e10, "amount": 8.5e11}],
                    "sz399001": [{"date": "2026-12-10", "open": 11200.0, "close": 11250.5, "high": 11300.0, "low": 11150.0, "volume": 6e10, "amount": 9.2e11}],
                    "sh000852": [],
                },
                "2021-12-17",
                True,
            )

        def _fake_ths(symbol, **kw):
            ths_calls.append(symbol)
            return pd.DataFrame([{"date": "2026-12-10", "open": 6100.0, "close": 6120.0, "high": 6150.0, "low": 6080.0, "volume": 2e10, "amount": 3.0e11}])

        cfg = {"FUYAO_API_KEY": "fy-test-key", "CN_INDEX_SOURCE_ORDER": "fuyao,ths,tx,em"}
        try:
            with mock.patch.object(fuyao, "fetch_fuyao_index_batch_rows", side_effect=_fake_batch), \
                 mock.patch.object(cif, "fetch_from_ths_public", side_effect=_fake_ths):
                d_sh = cif.fetch_cn_index_daily("sh000001", cfg=cfg)
                d_sz = cif.fetch_cn_index_daily("sz399001", cfg=cfg)
                d_sh2 = cif.fetch_cn_index_daily("sh000001", cfg=cfg)
                d_1000 = cif.fetch_cn_index_daily("sh000852", cfg=cfg)
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual(len(batch_calls[0]), 6)
            self.assertAlmostEqual(float(d_sh["close"].iloc[-1]), 3652.71)
            self.assertAlmostEqual(float(d_sz["close"].iloc[-1]), 11250.5)
            self.assertEqual(len(d_sh2), 1)
            self.assertEqual(ths_calls, ["sh000852"])
            self.assertAlmostEqual(float(d_1000["close"].iloc[-1]), 6120.0)

            # 4. Rate-limit error trips circuit breaker immediately and falls through to ths
            cif.reset_cn_index_fallback_state()
            rl_calls = 0

            def _rate_limited(*a, **kw):
                nonlocal rl_calls
                rl_calls += 1
                raise fuyao.FuyaoApiError("limit", code="4001", http_status=429)

            ths_calls.clear()
            with mock.patch.object(fuyao, "fetch_fuyao_index_batch_rows", side_effect=_rate_limited), \
                 mock.patch.object(cif, "fetch_from_ths_public", side_effect=_fake_ths):
                cif.fetch_cn_index_daily("sh000001", cfg=cfg)
                cif.fetch_cn_index_daily("sz399001", cfg=cfg)
            self.assertEqual(rl_calls, 1)
            self.assertEqual(ths_calls, ["sh000001", "sz399001"])
        finally:
            cif.reset_cn_index_fallback_state()

        # 5. Legacy CN_INDEX_SOURCE_ORDER defaults/ifind entries migrate cleanly; removed iFinD keys dropped; empty FUYAO_API_KEY persists
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ob, or_, ou, oc = core_config.BASE_DIR, core_config.ROOT_DIR, core_config.USER_DATA_DIR, core_config.CONFIG_FILE
            saved_key = os.environ.get("FUYAO_API_KEY")
            saved_ord = os.environ.get("CN_INDEX_SOURCE_ORDER")
            try:
                core_config.BASE_DIR = core_config.ROOT_DIR = root / "b"
                core_config.USER_DATA_DIR = root / "u"
                core_config.CONFIG_FILE = core_config.USER_DATA_DIR / "data_sources_config.json"
                os.environ["THS_IFIND_REFRESH_TOKEN"] = "stale-tok"
                core_storage.atomic_write_json(
                    core_config.CONFIG_FILE,
                    {
                        "CN_INDEX_SOURCE_ORDER": "ifind,ths,tx,em",
                        "EP_THS_IFIND_BASE": "https://quantapi.51ifind.com/api/v1",
                        "THS_IFIND_REFRESH_TOKEN": "stale-tok",
                    },
                )
                loaded_102 = core_config.load_data_source_config()
                self.assertEqual(loaded_102["CN_INDEX_SOURCE_ORDER"], "fuyao,ths,tx,em,sina")
                self.assertNotIn("EP_THS_IFIND_BASE", loaded_102)
                self.assertNotIn("THS_IFIND_REFRESH_TOKEN", loaded_102)
                self.assertNotIn("THS_IFIND_REFRESH_TOKEN", os.environ)

                core_storage.atomic_write_json(core_config.CONFIG_FILE, {"CN_INDEX_SOURCE_ORDER": "fuyao,ifind,ths,tx,em"})
                self.assertEqual(core_config.load_data_source_config()["CN_INDEX_SOURCE_ORDER"], "fuyao,ths,tx,em,sina")

                core_storage.atomic_write_json(core_config.CONFIG_FILE, {"CN_INDEX_SOURCE_ORDER": "fuyao,ths,tx,em"})
                self.assertEqual(core_config.load_data_source_config()["CN_INDEX_SOURCE_ORDER"], "fuyao,ths,tx,em,sina")

                core_storage.atomic_write_json(core_config.CONFIG_FILE, {"CN_INDEX_SOURCE_ORDER": "ifind,tx,ths,fuyao,em"})
                self.assertEqual(core_config.load_data_source_config()["CN_INDEX_SOURCE_ORDER"], "tx,ths,fuyao,em")

                core_storage.atomic_write_json(core_config.CONFIG_FILE, {"CN_INDEX_SOURCE_ORDER": "ifind"})
                self.assertEqual(core_config.load_data_source_config()["CN_INDEX_SOURCE_ORDER"], "fuyao,ths,tx,em,sina")

                core_config.save_data_source_config({"CN_INDEX_SOURCE_ORDER": "tx,ths,em", "FUYAO_API_KEY": "fy-123"})
                self.assertEqual(core_config.load_data_source_config()["CN_INDEX_SOURCE_ORDER"], "tx,ths,em")
                self.assertEqual(core_config.load_data_source_config()["FUYAO_API_KEY"], "fy-123")

                core_config.save_data_source_config({"FUYAO_API_KEY": ""})
                self.assertEqual(core_config.load_data_source_config()["FUYAO_API_KEY"], "")
                self.assertNotIn("FUYAO_API_KEY", os.environ)
            finally:
                core_config.BASE_DIR, core_config.ROOT_DIR, core_config.USER_DATA_DIR, core_config.CONFIG_FILE = ob, or_, ou, oc
                for k, v in (("FUYAO_API_KEY", saved_key), ("CN_INDEX_SOURCE_ORDER", saved_ord)):
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_llm_context_guard_parsers_tiered_compaction_and_openai_compat(self):
        import inspect
        import types
        from ia_desktop.core import compat
        from ia_desktop.llm import context_guard as cg
        from ia_desktop.sources.pipeline import run_report_generator

        # 0. Report generator subprocess timeout matches upstream _call_model (900s)
        self.assertGreaterEqual(inspect.signature(run_report_generator).parameters["timeout"].default, 900.0)

        # 1. Context-overflow error parser across llama.cpp / OpenAI / vLLM / LM Studio / Anthropic / generic
        info_llama = cg.parse_context_overflow(
            'Engine protocol predict request returned 400: {"error":{"code":400,'
            '"message":"request (31061 tokens) exceeds the available context size (8192 tokens), try increasing it",'
            '"type":"exceed_context_size_error"}}',
            400,
        )
        self.assertIsNotNone(info_llama)
        self.assertEqual((info_llama.prompt_tokens, info_llama.context_limit), (31061, 8192))

        info_oai = cg.parse_context_overflow(
            "This model's maximum context length is 49152 tokens. However, you requested 63061 tokens "
            "(31061 in the messages, 32000 in the completion).",
            400,
        )
        self.assertEqual((info_oai.prompt_tokens, info_oai.completion_tokens, info_oai.context_limit), (31061, 32000, 49152))

        info_vllm = cg.parse_context_overflow(
            "max_tokens is too large: 32000. This model's maximum context length is 49152 tokens "
            "and your request has 31061 input tokens",
            400,
        )
        self.assertEqual((info_vllm.prompt_tokens, info_vllm.completion_tokens, info_vllm.context_limit), (31061, 32000, 49152))

        info_sum = cg.parse_context_overflow("input length and max_tokens exceed context limit: 5000 + 32000 > 8192", 400)
        self.assertEqual((info_sum.prompt_tokens, info_sum.completion_tokens, info_sum.context_limit), (5000, 32000, 8192))

        info_anth = cg.parse_context_overflow("prompt is too long: 31061 tokens > 8192 maximum", 400)
        self.assertEqual((info_anth.prompt_tokens, info_anth.context_limit), (31061, 8192))

        info_gen = cg.parse_context_overflow('{"error":{"code":"context_length_exceeded"}}', 400)
        self.assertIsNotNone(info_gen)
        self.assertIsNone(info_gen.context_limit)
        self.assertIsNone(cg.parse_context_overflow("request (31061 tokens) exceeds the available context size (8192 tokens)", 500))
        self.assertEqual(cg.parse_max_output_limit("max_tokens must be at most 8192", 400), 8192)
        self.assertEqual(cg.detect_unsupported_params("Unsupported parameter: reasoning_effort", 400), {"reasoning_effort"})
        self.assertEqual(cg.detect_unsupported_params("maximum context length is 8192 tokens; max_tokens", 400), set())

        # 2. Budget computation: 48K clamps max_tokens with zero prompt loss; 8K targets ~5408 prompt tokens
        t_chars_48, c_max_48, _ = cg.compute_prompt_budget(50000, info_oai, 32000)
        self.assertEqual(t_chars_48, 50000)
        self.assertEqual(c_max_48, 49152 - 31061 - 1024)

        t_chars_8, c_max_8, t_tok_8 = cg.compute_prompt_budget(50000, info_llama, 32000)
        self.assertLess(t_chars_8, 9500)
        self.assertGreater(t_chars_8, 7000)
        self.assertEqual(t_tok_8 + c_max_8 + int(8192 * 0.06), 8192)

        # 3. Tiered compaction on realistic weekly report prompt with nested sub-headings
        long_urls = "\n".join(
            f"- [art_{i:04d}] Reuters(finnhub/general) | Headline {i} | "
            f"https://finnhub.io/api/news?id={'x' * 200}{i} | 发布:2026-12-15T00:00:00Z | 完整性:VERIFIED"
            for i in range(40)
        )
        news_items = "\n".join(f"- [art_{i:04d}] 市场新闻条目 {i} 详细内容" * 3 for i in range(40))
        anchors_lines = "\n".join(
            ["- global_market.SPX.close: 7258.07", "- china.SHCOMP.close: 3652.71"]
            + [f"- macro.IND_{i:03d}.value: {100.0 + i:.2f}" for i in range(180)]
        )
        global_tbl = "\n".join(
            ["| 资产 | 收盘 | 周涨跌 | 观测日 | 口径 |", "| --- | --- | --- | --- | --- |"]
            + [f"| ASSET_{i:02d} | {100 + i:.2f} | +0.50% | 2026-12-15 | 收盘价 |" for i in range(34)]
        )
        macro_tbl = "\n".join(
            ["| 指标 | 最新值 | 观测日 | 频率 |", "| --- | --- | --- | --- |"]
            + [f"| MACRO_{i:02d} | {3.5 + i * 0.01:.2f} | 2026-11-01 | monthly |" for i in range(35)]
        )
        user_prompt = (
            "请基于以下数据生成周报。\n\n"
            "## 分析框架\n" + ("框架细节说明。" * 120) + "\n\n"
            "## 上期报告摘要（供对比参考）\n" + ("上期回顾行内容。\n" * 60) + "\n"
            "## 用户技术面观察\n用户未提供技术面笔记，请标注[待用户补充]\n\n"
            f"## 本周重要新闻\n{news_items}\n\n#### 来源索引(确定性代码构造)\n{long_urls}\n\n"
            "## 本周市场数据\n"
            f"## 数据锚点清单\n### ⚠️ 易混淆指标\n- 30Y UST≠抵押贷款\n{anchors_lines}\n\n---\n\n"
            "# 投资数据包 20261215\n> 解释说明行\n\n"
            "## 数据源状态\n- Gate A: PASS\n\n"
            f"## 全球市场\n{global_tbl}\n\n"
            f"## 宏观指标(月频)\n{macro_tbl}\n\n"
            "## 经济体观察\n| 经济体 | 增长 | 通胀 | 制度 | 数据状态 |\n|---|---|---|---|---|\n| 美国(US) | +2 | +1 | 过热 | 已确认 |\n\n"
            "## 联邦基金期货(合约)\n| 合约 | 价格 | 隐含 |\n|---|---|---|\n| ZQ=F | 95.67 | 4.33% |\n\n"
            "## 对账与跨指标核验\n- [warn] sample reconciliation detail\n\n"
            "## 跨资产相关性(研究上下文,文件日期滞后0天)\n"
            + ("| SPX | 1.00 | -0.20 |\n" * 40)
            + "\n## 口径披露\n相关性嵌套口径\n\n## 数据缺口\n无\n\n## 解读边界\n相关性嵌套边界\n\n"
            "## 宏观体制评分卡(本期20261215;模型观点,非客观事实)\n"
            "## 增长维度\n" + ("| G | 1.0 | 2026-12 | +1 | >0 |\n" * 10)
            + "\n**增长总分: +2**\n\n## 体制判断(二维映射输出)\n**过热** — 增长与通胀均偏高\n"
            "\n## 敏感性分析\n" + ("反事实敏感性明细行\n" * 20)
            + "\n## 新闻摘要(研究上下文,文件滞后0天)\n## 本周新闻摘要（确定性标题）\n"
            + news_items + "\n\n"
            "## 输出要求\n"
            + ("请严格按照以下结构输出详细说明段落。\n" * 40)
            + "### 一、本周全球宏观概览\n### 二、全球资产概览\n### 七、数据与来源说明\n"
        )
        orig_msgs = [
            {"role": "system", "content": "你是全球宏观研究助手。" * 40},
            {"role": "user", "content": user_prompt},
        ]
        orig_len = cg.count_messages_chars(orig_msgs)
        self.assertGreater(orig_len, 25000)

        # Under budget -> unchanged
        c0 = cg.compact_messages_to_budget(orig_msgs, orig_len + 1000)
        self.assertFalse(c0.changed)
        self.assertEqual(c0.tier, 0)

        # Tier 1 budget -> drops duplicate news + long URLs, keeps correlation
        c1 = cg.compact_messages_to_budget(orig_msgs, orig_len - 8000)
        self.assertTrue(c1.changed)
        self.assertEqual(c1.tier, 1)
        u1 = c1.messages[1]["content"]
        self.assertNotIn("## 本周新闻摘要（确定性标题）", u1)
        self.assertIn("## 跨资产相关性", u1)

        # Tier 2 budget -> removes correlation AND its nested ## 口径披露 / ## 解读边界 without leaving orphans
        c2 = cg.compact_messages_to_budget(orig_msgs, 15000)
        self.assertTrue(c2.changed)
        u2 = c2.messages[1]["content"]
        self.assertNotIn("相关性嵌套口径", u2)
        self.assertNotIn("相关性嵌套边界", u2)
        self.assertIn("## 经济体观察", u2)
        self.assertIn("7258.07", u2)

        # Tier 3 budget (8K) -> fits target, preserves anchors/exact decimals/status/7 headings, no duplicate footer on re-run
        c3 = cg.compact_messages_to_budget(orig_msgs, 8700)
        self.assertTrue(c3.changed)
        self.assertEqual(c3.tier, 3)
        self.assertLessEqual(c3.after_chars, 8800)
        u3 = c3.messages[1]["content"]
        self.assertIn("7258.07", u3)
        self.assertIn("3652.71", u3)
        self.assertIn("## 数据源状态", u3)
        self.assertIn("## 经济体观察", u3)
        self.assertIn("### 七、数据与来源说明", u3)
        self.assertEqual(cg.count_messages_chars(orig_msgs), orig_len)  # caller messages never mutated

        c3b = cg.compact_messages_to_budget(c3.messages, 5500)
        self.assertEqual(c3b.messages[1]["content"].count("[上下文自适应提示]"), 1)

        # 4. Generic prompt (AI streaming interpretation) preserves head & tail on line boundaries
        gen_msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "HEADER_LINE\n" + ("middle line 123.45\n" * 400) + "TAIL_LINE\n"},
        ]
        cg_res = cg.compact_messages_to_budget(gen_msgs, 600)
        self.assertTrue(cg_res.changed)
        self.assertIn("HEADER_LINE", cg_res.messages[1]["content"])
        self.assertIn("TAIL_LINE", cg_res.messages[1]["content"])
        self.assertLessEqual(cg_res.after_chars, 620)

        # 5. apply_openai_compat hook: strips unsupported param + converges on 8K + fast-fails on 1024
        class _FakeBadRequest(Exception):
            status_code = 400

        seen_calls: list[dict] = []

        class _FakeCompletions:
            def create(self, **kwargs):
                seen_calls.append({"chars": cg.count_messages_chars(kwargs["messages"]), "max_tokens": kwargs.get("max_tokens"), "extra": kwargs.get("extra_body")})
                if kwargs.get("extra_body") and "reasoning_effort" in kwargs["extra_body"]:
                    raise _FakeBadRequest("Unsupported parameter: reasoning_effort")
                chars = cg.count_messages_chars(kwargs["messages"])
                # Simulate tokenizer shift: higher density after URLs are removed
                est_tok = int(chars / 0.85)
                if est_tok + (kwargs.get("max_tokens") or 0) > 8192 and est_tok > 5600:
                    raise _FakeBadRequest(f"request ({est_tok} tokens) exceeds the available context size (8192 tokens)")
                return "OK_STREAM"

        fake_openai = types.ModuleType("openai")
        fake_openai.resources = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(Completions=_FakeCompletions)))
        compat.apply_openai_compat(fake_openai)
        compat.apply_openai_compat(fake_openai)  # idempotent

        out = _FakeCompletions().create(
            model="local-8k",
            messages=orig_msgs,
            max_tokens=32000,
            extra_body={"reasoning_effort": "low"},
            stream=True,
        )
        self.assertEqual(out, "OK_STREAM")
        self.assertIsNone(seen_calls[-1]["extra"])
        self.assertLessEqual(seen_calls[-1]["max_tokens"], 2500)
        self.assertGreaterEqual(len(seen_calls), 3)

        # Unrecoverable tiny window (1024): RuntimeError subclass normally, SystemExit(1) for report_generator.py CLI
        def _tiny_ctx(**kwargs):
            raise _FakeBadRequest("request (3000 tokens) exceeds the available context size (1024 tokens)")

        with self.assertRaises(cg.UnrecoverableContextError):
            cg.run_openai_create_with_guard(_tiny_ctx, (), {"messages": orig_msgs, "max_tokens": 2000}, log_fn=lambda _: None)

        with mock.patch.object(sys, "argv", ["D:\\InvestmentAgent\\_internal\\scripts\\report_generator.py"]), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("IA_CONTEXT_GUARD_NO_EXIT", None)
            with self.assertRaises(SystemExit) as cm_exit:
                cg.run_openai_create_with_guard(_tiny_ctx, (), {"messages": orig_msgs, "max_tokens": 2000}, log_fn=lambda _: None)
            self.assertEqual(cm_exit.exception.code, 1)

        # 6. HTTP 200 SSE-deferred APIError (no 'Error code: 400 -' prefix, raised on stream iteration)
        self.assertIsNone(cg.parse_context_overflow("request (36096 tokens) exceeds the available context size (16384 tokens)", 200))
        self.assertIsNotNone(cg.parse_context_overflow("request (36096 tokens) exceeds the available context size (16384 tokens)", 200, allow_ok_status=True))

        closed_streams: list[int] = []
        stream_attempt = 0

        class _FakeSSEApiError(Exception):
            """Mimics openai._streaming.Stream raising APIError with no status_code prefix."""

        class _FakeSSEStream:
            def __init__(self, sid: int, chars: int) -> None:
                self.sid = sid
                self.chars = chars
                self._step = 0

            def __iter__(self):
                return self

            def __next__(self):
                self._step += 1
                if self.chars > 18000:
                    if self._step == 1:
                        return {"choices": [{"delta": {"role": "assistant"}}]}
                    raise _FakeSSEApiError(
                        'Engine protocol predict request returned 400: {"error":{"code":400,'
                        '"message":"request (36096 tokens) exceeds the available context size (16384 tokens), try increasing it",'
                        '"type":"exceed_context_size_error"}}'
                    )
                if self._step == 1:
                    return {"choices": [{"delta": {"role": "assistant"}}]}
                if self._step == 2:
                    return {"choices": [{"delta": {"content": "Part1-"}}]}
                if self._step == 3:
                    return {"choices": [{"delta": {"content": "Part2"}}]}
                raise StopIteration

            def close(self) -> None:
                closed_streams.append(self.sid)

        def _sse_create(**kwargs):
            nonlocal stream_attempt
            stream_attempt += 1
            return _FakeSSEStream(stream_attempt, cg.count_messages_chars(kwargs["messages"]))

        guarded = cg.run_openai_create_with_guard(
            _sse_create, (), {"messages": orig_msgs, "max_tokens": 32000, "stream": True}, log_fn=lambda _: None
        )
        events = list(guarded)
        guarded.close()
        self.assertEqual(stream_attempt, 2)
        self.assertIn(1, closed_streams)  # failed stream closed before retry
        self.assertEqual("".join(e["choices"][0]["delta"].get("content", "") for e in events), "Part1-Part2")

        # 7. yfinance trailing Close=NaN placeholder stripper (pure-Python fake DataFrame)
        class _FakeSeries:
            def __init__(self, vals):
                self._vals = list(vals)
                self.iloc = self
            def __getitem__(self, idx):
                return self._vals[idx]

        class _FakeDF:
            def __init__(self, closes):
                self.columns = ["Open", "Close"]
                self._closes = list(closes)
                self.iloc = self
            def __len__(self):
                return len(self._closes)
            def __getitem__(self, key):
                if key == "Close":
                    return _FakeSeries(self._closes)
                return _FakeDF(self._closes[key])
            def copy(self):
                return _FakeDF(self._closes)

        class _FakeTicker:
            def __init__(self, ticker):
                self.ticker = ticker
            def history(self, **kw):
                return _FakeDF([127.53, 123.62, float("nan"), None] if self.ticker == "NVDA" else [float("nan")])

        fake_yf = types.ModuleType("yfinance")
        fake_yf.Ticker = _FakeTicker
        compat.apply_yfinance_compat(fake_yf)
        trimmed = _FakeTicker("NVDA").history(period="10y")
        self.assertEqual(trimmed._closes, [127.53, 123.62])
        all_nan = _FakeTicker("BAD").history(period="10y")
        self.assertEqual(len(all_nan), 1)

        # 8. Fuyao default batch timeout raised to 30s and transient failure logs fallback warning
        from ia_desktop.sources import cn_index_fallback as cif, fuyao
        self.assertGreaterEqual(inspect.signature(fuyao.fetch_fuyao_index_batch_rows).parameters["timeout"].default, 30.0)
        cif.reset_cn_index_fallback_state()
        logged_lines: list[str] = []
        try:
            with mock.patch.object(cif, "_fetch_from_fuyao", side_effect=TimeoutError("read timed out")), \
                 mock.patch.object(cif, "fetch_from_ths_public", return_value=None), \
                 mock.patch.object(cif, "_safe_print", side_effect=logged_lines.append):
                with self.assertRaises(RuntimeError):
                    cif.fetch_cn_index_daily("sh000001", cfg={"FUYAO_API_KEY": "k", "CN_INDEX_SOURCE_ORDER": "fuyao,ths"})
            self.assertTrue(any("TimeoutError" in ln and "切往备选源" in ln for ln in logged_lines), logged_lines)
        finally:
            cif.reset_cn_index_fallback_state()

        # 9. Reasoning effort adaptation: canonical none/medium wire mapping, 400 value negotiation, local tight-window low->none, and stream exhaustion retry
        from ia_desktop.llm import presets as llm_presets
        self.assertEqual(llm_presets.normalize_reasoning_effort("auto"), "")
        self.assertEqual(llm_presets.normalize_reasoning_effort("OFF"), "off")
        self.assertEqual(llm_presets.normalize_reasoning_effort("none"), "none")
        self.assertEqual(llm_presets.normalize_reasoning_effort("bogus"), "")
        self.assertEqual(cg.to_openai_wire_reasoning_effort("off"), "none")
        self.assertEqual(cg.to_openai_wire_reasoning_effort("on"), "medium")
        self.assertEqual(cg.to_openai_wire_reasoning_effort("low"), "low")
        self.assertEqual(cg.to_openai_wire_reasoning_effort(""), "")
        lms_err = "Invalid 'reasoning_effort' value: 'off'. Supported values: none, minimal, low, medium, high, xhigh."
        self.assertEqual(cg.parse_supported_reasoning_efforts(lms_err), ["none", "minimal", "low", "medium", "high", "xhigh"])
        self.assertEqual(cg.next_reasoning_effort_fallback("off", lms_err), "none")
        self.assertEqual(cg.next_reasoning_effort_fallback("on", lms_err), "medium")
        self.assertEqual(cg.next_reasoning_effort_fallback("none", "Invalid 'reasoning_effort' value: 'none'. Supported values: on, off."), "off")
        self.assertIsNone(cg.next_reasoning_effort_fallback("none", "Unsupported parameter: reasoning_effort"))
        self.assertIsNone(cg.next_reasoning_effort_fallback("none", "Supported values are: 'low', 'medium', 'high'."))
        self.assertIsNone(cg.next_reasoning_effort_fallback("none", "Invalid value for reasoning_effort", {"none", "off"}))

        cg.reset_reasoning_guard_state()
        try:
            # 9a. Proactive low->none when local endpoint compacts into tight output budget (<=4096)
            local_efforts: list[str] = []
            local_client_res = types.SimpleNamespace(_client=types.SimpleNamespace(base_url="http://127.0.0.1:1234/v1"))

            def _local_16k_create(_self, **kwargs):
                local_efforts.append((kwargs.get("extra_body") or {}).get("reasoning_effort", ""))
                if len(local_efforts) == 1:
                    raise _FakeSSEApiError("request (35931 tokens) exceeds the available context size (16384 tokens)")
                return "LOCAL_OK"

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                os.environ.pop("MODEL_PROVIDER", None)
                os.environ.pop("MODEL_BASE_URL", None)
                r_loc = cg.run_openai_create_with_guard(
                    _local_16k_create,
                    (local_client_res,),
                    {"model": "qwen-hermes", "messages": orig_msgs, "max_tokens": 32000, "extra_body": {"reasoning_effort": "low"}, "stream": True},
                    log_fn=lambda _: None,
                )
            self.assertEqual(r_loc, "LOCAL_OK")
            self.assertEqual(local_efforts, ["none", "none"])

            # 9b. Reactive reasoning-only exhausted stream (including trailing usage chunk) switches next call to 'none'
            seen_efforts: list[str] = []

            class _ReasoningOnlyStream:
                def __iter__(self):
                    return iter([
                        {"choices": [{"delta": {"role": "assistant", "content": "\n"}}]},
                        {"choices": [{"delta": {"reasoning_content": "thinking..."}}]},
                        {"choices": [{"delta": {}, "finish_reason": "length"}]},
                        {"choices": [], "usage": {"completion_tokens": 4096}},
                    ])

            def _react_create(**kwargs):
                seen_efforts.append((kwargs.get("extra_body") or {}).get("reasoning_effort", ""))
                return _ReasoningOnlyStream() if len(seen_efforts) == 1 else "OK2"

            with mock.patch.dict(os.environ, {"MODEL_BASE_URL": "https://api.example.com/v1"}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                os.environ.pop("MODEL_PROVIDER", None)
                s1 = cg.run_openai_create_with_guard(
                    _react_create, (), {"model": "m-think", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "low"}, "stream": True}, log_fn=lambda _: None
                )
                list(s1)  # drains to EOF -> marks m-think exhausted
                s2 = cg.run_openai_create_with_guard(
                    _react_create, (), {"model": "m-think", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "low"}, "stream": True}, log_fn=lambda _: None
                )
            self.assertEqual(s2, "OK2")
            self.assertEqual(seen_efforts, ["low", "none"])

            # 9c. content_filter does NOT trigger reasoning-exhaustion flip
            cf_efforts: list[str] = []
            def _cf_create(**kwargs):
                cf_efforts.append((kwargs.get("extra_body") or {}).get("reasoning_effort", ""))
                return iter([{"choices": [{"delta": {"reasoning_content": "x"}, "finish_reason": "content_filter"}]}])
            with mock.patch.dict(os.environ, {"MODEL_BASE_URL": "https://api.example.com/v1"}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                list(cg.run_openai_create_with_guard(_cf_create, (), {"model": "m-cf", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "low"}, "stream": True}, log_fn=lambda _: None))
                list(cg.run_openai_create_with_guard(_cf_create, (), {"model": "m-cf", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "low"}, "stream": True}, log_fn=lambda _: None))
            self.assertEqual(cf_efforts, ["low", "low"])

            # 9d. Explicit MODEL_REASONING_EFFORT=off normalizes to canonical wire value 'none' (and 'on' -> 'medium')
            explicit_efforts: list[str] = []
            with mock.patch.dict(os.environ, {"MODEL_REASONING_EFFORT": "off"}, clear=False):
                cg.run_openai_create_with_guard(
                    lambda **kw: explicit_efforts.append((kw.get("extra_body") or {}).get("reasoning_effort", "")) or "OK",
                    (), {"model": "m-exp", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "low"}}, log_fn=lambda _: None,
                )
            self.assertEqual(explicit_efforts, ["none"])

            # 9e. Invalid-value 400 negotiates 'off' -> 'none' (LM Studio) and 'none' -> 'off' (binary server) without stripping
            neg_lms: list[str | None] = []
            def _lms_400_create(**kwargs):
                eff = (kwargs.get("extra_body") or {}).get("reasoning_effort")
                neg_lms.append(eff)
                if eff == "off":
                    raise _FakeBadRequest(lms_err)
                return "LMS_OK"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                self.assertEqual(cg.run_openai_create_with_guard(_lms_400_create, (), {"model": "m-lms", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "off"}}, log_fn=lambda _: None), "LMS_OK")
            self.assertEqual(neg_lms, ["off", "none"])

            neg_bin: list[str | None] = []
            def _bin_400_create(**kwargs):
                eff = (kwargs.get("extra_body") or {}).get("reasoning_effort")
                neg_bin.append(eff)
                if eff == "none":
                    raise _FakeBadRequest("Invalid 'reasoning_effort' value: 'none'. Supported values: on, off.")
                return "BIN_OK"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                self.assertEqual(cg.run_openai_create_with_guard(_bin_400_create, (), {"model": "m-bin", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "none"}}, log_fn=lambda _: None), "BIN_OK")
            self.assertEqual(neg_bin, ["none", "off"])

            # 9f. Local stream still exhausted with reasoning_effort='none' adds chat_template_kwargs on next call (and strips if 400)
            tpl_seen: list[dict] = []
            def _tpl_create(**kwargs):
                eb = dict(kwargs.get("extra_body") or {})
                tpl_seen.append(eb)
                if len(tpl_seen) == 1:
                    return _ReasoningOnlyStream()
                if "chat_template_kwargs" in eb:
                    raise _FakeBadRequest("Unsupported parameter: chat_template_kwargs")
                return "TPL_STRIPPED_OK"
            with mock.patch.dict(os.environ, {"MODEL_BASE_URL": "http://127.0.0.1:1234/v1"}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                list(cg.run_openai_create_with_guard(_tpl_create, (), {"model": "m-tpl", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "none"}, "stream": True}, log_fn=lambda _: None))
                r_tpl = cg.run_openai_create_with_guard(_tpl_create, (), {"model": "m-tpl", "messages": [{"role": "user", "content": "hi"}], "extra_body": {"reasoning_effort": "none"}, "stream": True}, log_fn=lambda _: None)
            self.assertEqual(r_tpl, "TPL_STRIPPED_OK")
            self.assertEqual(tpl_seen[1].get("chat_template_kwargs"), {"enable_thinking": False})
            self.assertNotIn("chat_template_kwargs", tpl_seen[2])
        finally:
            cg.reset_reasoning_guard_state()

        # 10. Misconfigured data-source URL in proxy field is auto-cleared; timeouts & NO_PROXY for local LLM
        from ia_desktop.core import config as core_cfg, process as core_proc
        from ia_desktop.net import transport as net_transport
        self.assertTrue(core_cfg.is_misconfigured_proxy_url("https://query1.finance.yahoo.com"))
        self.assertTrue(core_cfg.is_misconfigured_proxy_url("fred.stlouisfed.org"))
        self.assertFalse(core_cfg.is_misconfigured_proxy_url("http://127.0.0.1:7890"))
        self.assertFalse(core_cfg.is_misconfigured_proxy_url("http://proxy.example.com:8080"))
        self.assertGreaterEqual(inspect.signature(run_report_generator).parameters["timeout"].default, 1800.0)
        self.assertGreaterEqual(inspect.signature(net_transport.diagnose_network).parameters["timeout"].default, 12.0)
        with mock.patch.dict(os.environ, {"YF_PROXY": "https://query1.finance.yahoo.com", "YAHOO_PROXY": "https://query1.finance.yahoo.com"}, clear=False), \
             mock.patch.object(net_transport, "_system_proxies", return_value={}), \
             mock.patch.object(net_transport, "_detect_local_proxies", return_value=[]):
            routes = net_transport.candidate_routes(apply_preferred=False)
            self.assertTrue(all("query1.finance.yahoo.com" not in lbl for lbl, _ in routes), routes)
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            with mock.patch.object(core_cfg, "BASE_DIR", tp), \
                 mock.patch.object(core_cfg, "USER_DATA_DIR", tp / "u"), \
                 mock.patch.object(core_cfg, "CONFIG_FILE", tp / "u" / "ds.json"), \
                 mock.patch.dict(os.environ, {"YAHOO_PROXY": "https://query1.finance.yahoo.com", "YF_PROXY": "https://query1.finance.yahoo.com"}, clear=False):
                core_storage.atomic_write_json(tp / "u" / "ds.json", {"YAHOO_PROXY": "https://query1.finance.yahoo.com"})
                loaded = core_cfg.load_data_source_config()
                self.assertEqual(loaded["YAHOO_PROXY"], "")
                self.assertEqual(loaded["YF_PROXY"], "")
                self.assertNotIn("YAHOO_PROXY", os.environ)
                self.assertNotIn("YF_PROXY", os.environ)
        with mock.patch("ia_desktop.net.transport.active_proxy_for_subprocesses", return_value=("http://127.0.0.1:7890", False)):
            env_lan = core_proc.prepare_subprocess_env(base_env={"MODEL_BASE_URL": "http://192.168.1.50:1234/v1"}, domestic_only=False)
        self.assertIn("127.0.0.1", env_lan.get("NO_PROXY", ""))
        self.assertIn("192.168.1.50", env_lan.get("NO_PROXY", ""))

    def test_release_workflow_collects_py_mini_racer_for_legu_valuation(self):
        wf = (ROOT / ".github/workflows/release-exe.yml").read_text(encoding="utf-8")
        self.assertIn("--collect-all py_mini_racer", wf)

    def test_gate_b_prior_context_filter_cn_cpi_fallback_timeouts_and_reserve(self):
        import re as _re
        import types

        from ia_desktop.core import validator_compat as vc
        from ia_desktop.llm import context_guard as cg
        from ia_desktop.sources import cn_macro
        from ia_desktop.sources.pipeline import DEFAULT_WEEKLY_STEPS

        prev_re = _re.compile(r"上周|前值|前期|从")

        def _ind_values(text, spec):
            out = []
            for m in _re.finditer(spec["alias"], text):
                win = text[m.end():m.end() + 40]
                for nm in _re.finditer(r"[0-9]+\.[0-9]+", win):
                    out.append((float(nm.group()), bool(prev_re.search(win[max(0, nm.start() - 12):nm.start()])), False))
            return out

        fake = types.SimpleNamespace(
            REPORT_CHECKS=[("失业率", r"失业率", r"UNRATE", 0, True, "UNRATE")],
            INDICATOR_SPECS=[{"id": "UNRATE", "alias": "失业率", "cur": "u.value", "prev": "u.prev_value", "tol": 0.05}],
            _indicator_report_values=_ind_values,
        )
        anchors = {"u.value": {"value": 4.0}, "u.prev_value": {"value": 4.1}}
        err41 = "❌ 失业率: 报告=4.1, 锚点=4.0(u.value) (偏差2.50% > 容差0%)"
        err43 = "❌ 失业率: 报告=4.3, 锚点=4.0(u.value) (偏差7.50% > 容差0%)"
        prev_cur = "🚨 前值当现值 [UNRATE]: 报告引用4.1%为上周前值4.1"
        with mock.patch("builtins.print"):
            self.assertEqual(vc.filter_prior_context_false_positives(fake, "失业率从4.1%降至4.0%。", anchors, [err41]), [])
            kept = vc.filter_prior_context_false_positives(fake, "失业率4.1%。", anchors, [err41, prev_cur])
            self.assertEqual(kept, [err41, prev_cur])
            self.assertEqual(vc.filter_prior_context_false_positives(fake, "失业率从4.3%。", anchors, [err43]), [err43])

        payload = {"result": {"data": [
            {"REPORT_DATE": "2026-11-01 00:00:00", "NATIONAL_SAME": 0.6},
            {"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7},
            {"REPORT_DATE": "bad", "NATIONAL_SAME": 1.0},
            {"REPORT_DATE": "2026-09-01 00:00:00", "NATIONAL_SAME": None},
        ]}}
        self.assertEqual(cn_macro.parse_cn_monthly_rows(payload, "NATIONAL_SAME", "nt_yoy"),
                         [{"month": "202610", "nt_yoy": 0.7}, {"month": "202611", "nt_yoy": 0.6}])
        self.assertIsNone(cn_macro.tushare_monthly_fallback("index_daily"))
        with mock.patch.dict(cn_macro._RELABEL_KEYS, {"cpi_yoy": "RPT_ECONOMY_CPI"}, clear=True):
            data = {"macro": {"cpi_yoy": {"value": 0.6, "source": "tushare_pro"}, "ppi_yoy": {"value": 5.3, "source": "tushare_pro"}}}
            self.assertEqual(cn_macro.relabel_macro_sources(data), ["cpi_yoy"])
            self.assertEqual(data["macro"]["cpi_yoy"]["source"], "em_datacenter")
            self.assertEqual(data["macro"]["ppi_yoy"]["source"], "tushare_pro")

        timeouts = {s.script: s.timeout_sec for s in DEFAULT_WEEKLY_STEPS}
        for script in ("japan_rate_collector.py", "jp_market_collector.py", "ea_market_collector.py", "shiller_collector.py"):
            self.assertGreaterEqual(timeouts[script], 180.0)
        self.assertEqual(cg.compute_output_reserve(16384), 5120)
        self.assertEqual(cg._TIGHT_LOCAL_MAX_TOKENS, 5120)
        self.assertIn("前值", cg._COMPACT_OUTPUT_REQUIREMENTS)
        self.assertIn("沪深两市", cg._COMPACT_OUTPUT_REQUIREMENTS)

    def test_snapshot_week_chg_backfill_and_gate_b_surgical_self_repair(self):
        import types
        from ia_desktop.core import validator_compat as vc

        vc.reset_validator_compat_state()
        snap_doc = {
            "snapshot_id": "research_snapshot_20261223",
            "target_date": "20261223",
            "facts": [
                {
                    "metric_id": "WTI_F",
                    "value": 78.74,
                    "observation_date": "2026-12-22",
                    "quality_status": "PASS",
                    "fact_id": "WTI_F@2026-12-22",
                    "source": {"collector": "global_market_collector"},
                    "derived": {"week": {"pct_change": 2.58}, "ytd": {"pct_change": 11.4}},
                },
                {
                    "metric_id": "GOLD_F",
                    "value": 3693.7,
                    "observation_date": "2026-12-22",
                    "quality_status": "PASS",
                    "fact_id": "GOLD_F@2026-12-22",
                    "source": {"collector": "global_market_collector"},
                    "derived": {"week": {"pct_change": 0.56}},
                },
                {
                    "metric_id": "BTC",
                    "value": 44234.39,
                    "observation_date": "2026-12-22",
                    "quality_status": "PASS",
                    "fact_id": "BTC@2026-12-22",
                    "source": {"collector": "global_market_collector"},
                    "derived": {"week": {"pct_change": -1.24}},
                },
            ],
        }
        orig_anchors = {
            "global_market.data.WTI.close": {"value": 78.74, "source_file": "research_snapshot_20261223.json"},
            "china.turnover.total_amount_billion": {"value": 14017.39, "obs_date": "2026-12-22"},
        }
        enriched, added = vc.enrich_global_change_anchors(orig_anchors, snapshot_doc=snap_doc)
        self.assertGreaterEqual(added, 4)
        self.assertNotIn("global_market.data.WTI.week_chg", orig_anchors)  # immutable original
        self.assertEqual(enriched["global_market.data.WTI.week_chg"]["value"], 2.58)
        self.assertEqual(enriched["global_market.data.GOLD.week_chg"]["value"], 0.56)
        self.assertEqual(enriched["global_market.data.BTC.week_chg"]["value"], -1.24)

        with tempfile.TemporaryDirectory() as tmp:
            cand = Path(tmp) / "weekly_report_20261223_CANDIDATE.md"
            body0 = "# 周报\n\n### 一、概览\n" + ("本周市场平稳。" * 40) + "\nA股成交额合计约 14,017.39 亿。\n"
            cand.write_text(body0, encoding="utf-8")

            def _orig_val(rp_path, _anc, *_a, **_kw):
                txt = Path(rp_path).read_text(encoding="utf-8")
                if "沪深两市成交额" not in txt:
                    return ['⚠️ A股口径: "成交额合计约 14,017.39 亿" — A股成交额必须标注口径']
                return []

            fake_mod = types.SimpleNamespace(REPORT_CHECKS=[], INDICATOR_SPECS=[])
            with mock.patch("builtins.print"):
                out_w = vc.attempt_gate_b_self_repair(
                    fake_mod,
                    _orig_val,
                    str(cand),
                    enriched,
                    ['⚠️ A股口径: "成交额合计约 14,017.39 亿" — A股成交额必须标注口径'],
                    llm_call=lambda _s, _u: '```json\n[{"find": "A股成交额合计约 14,017.39 亿", "replace": "A股沪深两市成交额合计约 14,017.39 亿"}]\n```',
                )
            self.assertEqual(out_w, [])
            self.assertIn("A股沪深两市成交额合计约 14,017.39 亿", cand.read_text(encoding="utf-8"))

    def test_cn_valuation_pboc_omo_and_extended_ashare_parsers_offline(self):
        from ia_desktop.sources import cn_extended as cnext
        from ia_desktop.sources import cn_macro

        cn_macro.reset_cn_macro_state()
        dj_payload = {"data": {"items": [
            {"index_code": "SH000300", "pe": 13.1291, "pb": 1.3626, "pe_percentile": 0.412, "pb_percentile": 0.255, "ts": 1797955200000},
            {"index_code": "SH000905", "pe": 25.4181, "pb": 1.8721, "pe_percentile": 0.51, "pb_percentile": 0.33, "ts": 1797955200000},
            {"index_code": "SZ399393", "pe": 0, "pb": 0.73, "ts": 1797955200000},
        ]}}
        parsed_dj = cn_macro.parse_dj_valuation_items(dj_payload, max_ymd="20261231")
        self.assertEqual(parsed_dj["SH000300"]["pe_ttm"], 13.13)
        self.assertEqual(parsed_dj["SH000300"]["pb"], 1.36)
        self.assertNotIn("SZ399393", parsed_dj)
        self.assertNotIn("000001.SH", cn_macro.DJ_VALUATION_INDEX_MAP)

        df300 = cn_macro.fetch_index_valuation_df("000300.SH", fetcher=lambda _u: dj_payload)
        self.assertEqual(len(df300), 1)
        all_data = {"valuation": {"000300.SH": {"name": "沪深300", "date": "20261223", "pe_ttm": 13.13, "pb": 1.36, "turnover_rate": 0.0, "total_mv": 0.0}}}
        self.assertEqual(cn_macro.relabel_valuation_sources(all_data), ["000300.SH"])
        self.assertEqual(all_data["valuation"]["000300.SH"]["via"], "danjuan_index_eva")
        self.assertNotIn("turnover_rate", all_data["valuation"]["000300.SH"])

        omo_on_html = "<html><body>2026年12月23日中国人民银行以固定利率、数量招标方式开展了1170亿元隔夜逆回购操作。期限 操作利率 投标量 中标量 隔夜 1.25% 1170亿元 1170亿元</body></html>"
        omo_7d_html = "<html><body>2026年12月20日中国人民银行开展了800亿元7天期逆回购操作。期限 操作利率 投标量 中标量 7天 1.50% 800亿元 800亿元</body></html>"
        ops_on = cnext.parse_pboc_omo_article(omo_on_html)
        ops_7d = cnext.parse_pboc_omo_article(omo_7d_html)
        self.assertEqual(ops_on[0]["tenor"], "ON")
        self.assertEqual(ops_on[0]["rate"], 1.25)
        self.assertIsNone(ops_on[0]["canonical_7d_line"])
        self.assertEqual(cn_macro.select_fresh_7d_omo_lines(ops_on, today_iso="2026-12-23"), [])
        self.assertEqual(len(cn_macro.select_fresh_7d_omo_lines(ops_7d, today_iso="2026-12-23")), 1)
        self.assertEqual(cn_macro.select_fresh_7d_omo_lines(ops_7d, today_iso="2027-01-15"), [])  # >10d stale blocked

        br = cnext.parse_market_breadth({"data": {"diff": [
            {"f12": "000001", "f14": "上证指数", "f2": 3578.63, "f3": -0.68, "f6": 5.915e11, "f104": 374, "f105": 1956, "f106": 23},
            {"f12": "399001", "f14": "深证成指", "f2": 10437.29, "f3": -1.73, "f6": 7.194e11, "f104": 340, "f105": 2566, "f106": 33},
        ]}})
        self.assertIsNotNone(br)
        self.assertEqual(br["total_advancers"], 714)
        self.assertEqual(br["total_decliners"], 4522)

        sec = cnext.parse_sector_flows({"data": {"diff": [
            {"f12": "BK0474", "f14": "保险Ⅱ", "f3": 1.12, "f6": 5.3e9, "f62": 2.2e8, "f184": 4.12},
            {"f12": "BK0473", "f14": "证券Ⅱ", "f3": -1.06, "f6": 1.22e10, "f62": -1.15e9, "f184": -9.41},
        ]}})
        self.assertEqual(sec["top_inflows"][0]["name"], "保险Ⅱ")
        self.assertEqual(sec["top_outflows"][0]["name"], "证券Ⅱ")

        etf = cnext.parse_etf_flows({"data": {"diff": [
            {"f12": "510300", "f14": "沪深300ETF", "f2": 4.0, "f3": -0.72, "f6": 5.8e9, "f20": 2.68e11, "f62": -3.8e8},
        ]}})
        self.assertEqual(etf["etfs"][0]["est_shares_yi"], 670.0)

        sp = cnext.parse_treasury_spreads({"result": {"data": [
            {"SOLAR_DATE": "2026-12-23 00:00:00", "EMM00588704": 1.1054, "EMM00166466": 1.5211, "EMG00001306": 4.86, "EMG00001310": 5.03},
        ]}})
        self.assertEqual(sp["cn_10y"], 1.5211)
        self.assertEqual(sp["cn_us_10y_spread_bp"], -350.9)

    def test_local_context_probe_two_stage_incremental_review_and_webhook_offline(self):
        import types
        from datetime import datetime
        from ia_desktop.llm import context_guard as cg
        from ia_desktop.llm import local_probe as lp
        from ia_desktop.notify import webhook as wh
        from ia_desktop.sources.pipeline import is_collector_fresh_today
        from ia_desktop.ui import report_review as rr

        lp.reset_local_probe_cache()
        # Unloaded model with max_context_length=131072 MUST NOT masquerade as active loaded context
        lms_unloaded = {"data": [{"id": "qwen-hermes", "state": "not-loaded", "max_context_length": 131072}]}
        self.assertIsNone(lp.parse_local_model_context_payload(lms_unloaded, "qwen-hermes"))
        lms_loaded = {"data": [{"id": "qwen-hermes", "state": "loaded", "loaded_context_length": 16384, "max_context_length": 131072}]}
        self.assertEqual(lp.parse_local_model_context_payload(lms_loaded, "qwen-hermes"), 16384)
        self.assertEqual(lp.parse_local_model_context_payload({"default_generation_settings": {"n_ctx": 24576}}), 24576)

        # Proactive probe compacts & flips low->none BEFORE request #1 + two-stage Stage 1 outline
        big_weekly_msgs = [
            {"role": "system", "content": "# 系统提示词：全球宏观与金融市场观察报告\n严谨研究。"},
            {"role": "user", "content": (
                "请基于以下数据和分析框架，生成本周（20261221-20261227）的全球宏观与金融市场观察报告。\n"
                "## 本周市场数据\n- UST_10Y: 4.84%\n- CCC_OAS: 13.70%\n- WTI: 78.74\n"
                + ("- 次要填充序列: " + "x" * 160 + "\n") * 220
                + "## 输出要求\n### 一、本周全球宏观概览\n"
            )},
        ]
        calls_seen: list[dict] = []
        local_client = types.SimpleNamespace(_client=types.SimpleNamespace(base_url="http://127.0.0.1:1234/v1"))

        def _fake_create(_self, **kw):
            calls_seen.append(kw)
            if not kw.get("stream"):
                return {"choices": [{"message": {"content": "【提纲】美债10Y=4.84%，CCC_OAS=13.70%，WTI=78.74，四经济体与缺口已核对。" * 3}}]}
            return iter([{"choices": [{"delta": {"content": "正式七节周报正文"}}]}])

        with (
            mock.patch.object(lp, "probe_local_context_length", return_value=16384),
            mock.patch.dict(os.environ, {"IA_SMALL_WINDOW_TWO_STAGE": "1"}, clear=False),
        ):
            os.environ.pop("MODEL_REASONING_EFFORT", None)
            stream_res = cg.run_openai_create_with_guard(
                _fake_create,
                (local_client,),
                {"model": "qwen-hermes", "messages": big_weekly_msgs, "max_tokens": 32000, "extra_body": {"reasoning_effort": "low"}, "stream": True},
                log_fn=lambda _: None,
            )
            self.assertIn("正式七节周报正文", lp.extract_completion_text(stream_res))
        self.assertEqual(len(calls_seen), 2)  # Stage 1 outline + Stage 2 stream (zero 400 retry!)
        self.assertFalse(calls_seen[0]["stream"])
        self.assertEqual(calls_seen[1]["max_tokens"], 5120)
        self.assertEqual(calls_seen[1]["extra_body"]["reasoning_effort"], "none")
        self.assertIn("第一阶段核验提纲", calls_seen[1]["messages"][-1]["content"])
        self.assertIn("核心必核锚点速查", calls_seen[1]["messages"][-1]["content"])

        # Same-day collector freshness check
        with tempfile.TemporaryDirectory() as tmp:
            root_p = Path(tmp)
            (root_p / "data" / "daily").mkdir(parents=True)
            (root_p / "data" / "daily" / "global_20261223.json").write_text(
                '{"data":{"SPX":{"close":6974.08,"week_chg":0.52}},"generated":"2026-12-23"}', encoding="utf-8"
            )
            self.assertEqual(is_collector_fresh_today(root_p, "global_market_collector.py", "20261223"), (True, "global_20261223.json"))
            self.assertEqual(is_collector_fresh_today(root_p, "jp_market_collector.py", "20261223"), (False, ""))

        # Report review Gate B log parser, HTML badges & week-over-week comparison
        val_info = rr.parse_validation_log(
            "校验分级: DEGRADED (存在待复核项)\n"
            "  ✅ SPX收盘: 报告=6974.08 ≈ 锚点6974.08\n"
            '  ⚠️ A股口径: "成交额合计约 14,017.39 亿" — 须标口径\n'
        )
        self.assertEqual(val_info["grade"], "DEGRADED")
        self.assertIn("6974.08", val_info["verified_tokens"])
        self.assertEqual(val_info["issues"][0]["token"], "成交额合计约 14,017.39 亿")
        html_out = rr.render_annotated_report_html("# 周报\n【事实】SPX 6974.08，成交额合计约 14,017.39 亿。", val_info)
        self.assertIn("Gate B 已核验锚点", html_out)
        self.assertIn("Gate B 待复核/口径提示", html_out)
        cmp_html = rr.build_week_comparison_html("SPX 6974.08，VIX 23.77。", "SPX 6900.00，VIX 20.10。")
        self.assertIn("+74.08", cmp_html)

        # Threshold alerts, webhook payloads & schedule deduplication
        alerts = wh.evaluate_threshold_alerts(metrics_override={"CCC_OAS": (13.70, "2026-12-22"), "HY_OAS": (3.91, "2026-12-22"), "CURVE_2S10S": (-0.12, "2026-12-22")})
        self.assertEqual(len(alerts), 3)
        u_fs, p_fs = wh.build_webhook_request("feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/abc123456", "告警", "内容")
        self.assertEqual(p_fs["msg_type"], "interactive")
        u_tg, p_tg = wh.build_webhook_request("telegram", "123456:ABCDEF", "告警", "内容", telegram_chat_id="-10099")
        self.assertIn("api.telegram.org", u_tg)
        self.assertEqual(p_tg["chat_id"], "-10099")
        scfg = {"schedule_enabled": True, "schedule_weekday": 2, "schedule_time": "08:30"}  # Wednesday=2
        fire1, fk = wh.should_fire_schedule(scfg, datetime(2026, 12, 23, 8, 31), "")
        self.assertTrue(fire1)
        fire2, _ = wh.should_fire_schedule(scfg, datetime(2026, 12, 23, 8, 32), fk)
        self.assertFalse(fire2)

    def test_format_cli_output_formats_ia_cli_envelope_and_preserves_plain_text(self):
        from ia_desktop.ui.bridge import format_cli_output

        raw_envelope = (
            '{"capability":"doctor","ok":true,"warnings":["no FRED key"],'
            '"snapshot":{"target_date":"2026-12-09","gate_a":"PASS"},"data":{"checks":3}}'
        )
        formatted = format_cli_output(raw_envelope)
        self.assertIn("[doctor]", formatted)
        self.assertIn("成功", formatted)
        self.assertIn("no FRED key", formatted)
        self.assertIn("Gate A: PASS", formatted)
        self.assertEqual(format_cli_output("plain log line"), "plain log line")

    def test_sync_llm_env_vars_writes_model_keys_for_report_generator(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "llm_config.json"
            with (
                mock.patch.object(llm_providers, "DEFAULT_CONFIG_PATH", cfg_file),
                mock.patch.object(data_sources, "BASE_DIR", tmp_path),
                mock.patch.object(data_sources, "USER_DATA_DIR", tmp_path / "user"),
                mock.patch.object(data_sources, "CONFIG_FILE", tmp_path / "user" / "ds.json"),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                saved_path = llm_providers.save_llm_config({
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com/v1",
                    "model": "deepseek-chat",
                    "api_key": "sk-test-sync",
                })
                self.assertEqual(saved_path, cfg_file)
                self.assertEqual(core_storage.read_json_file(cfg_file)["model"], "deepseek-chat")
                self.assertEqual(os.environ.get("MODEL_PROVIDER"), "deepseek")
                self.assertEqual(os.environ.get("MODEL_NAME"), "deepseek-chat")
                self.assertEqual(os.environ.get("MODEL_API_KEY"), "sk-test-sync")
                env_parsed = core_storage.parse_env_file(tmp_path / ".env")
                self.assertEqual(env_parsed.get("MODEL_NAME"), "deepseek-chat")
                llm_providers.save_llm_config({
                    "provider": "lmstudio",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "model": "qwen-hermes",
                    "reasoning_effort": "off",
                })
                self.assertEqual(os.environ.get("MODEL_REASONING_EFFORT"), "off")
                self.assertEqual(core_storage.parse_env_file(tmp_path / ".env").get("MODEL_REASONING_EFFORT"), "off")
                self.assertEqual(llm_providers.resolve_llm_config()["reasoning_effort"], "off")
                self.assertEqual(llm_providers.resolve_llm_config(reasoning_effort="auto")["reasoning_effort"], "")
                llm_providers.save_llm_config({
                    "provider": "lmstudio",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "model": "qwen-hermes",
                    "reasoning_effort": "auto",
                })
                self.assertNotIn("MODEL_REASONING_EFFORT", os.environ)
                self.assertNotIn("MODEL_REASONING_EFFORT", core_storage.parse_env_file(tmp_path / ".env"))

    def test_32k_reasoning_length_continuation_gate_b_truncation_bundesbank_and_etf_fallback(self):
        import inspect
        import types
        import urllib.error
        import pandas as pd
        from ia_desktop.core import validator_compat as vc
        from ia_desktop.llm import context_guard as cg
        from ia_desktop.llm import local_probe as lp
        from ia_desktop.sources import bundesbank_compat as bbk
        from ia_desktop.sources import cn_datacenter as cndc
        from ia_desktop.sources import cn_extended as cnext
        from ia_desktop.sources.pipeline import CollectorLogSanitizer

        # 1. 32K local context window disables reasoning_effort='low' -> 'none' even when max_tokens=7208 (>5120),
        #    AND seamlessly continues a finish_reason='length' truncated stream until Section 七 completes.
        cg.reset_reasoning_guard_state()
        weekly_msgs = [
            {"role": "system", "content": "# 系统提示词：全球宏观与金融市场观察报告"},
            {
                "role": "user",
                "content": (
                    "请基于以下数据和分析框架，生成本周（20261221-20261227）的全球宏观与金融市场观察报告。\n"
                    "## 本周市场数据\n- SPX: 7430.93\n- BUND_10Y: 3.24%\n"
                    + ("- 锚点行: " + "y" * 160 + "\n") * 260
                    + "## 输出要求\n### 一、本周全球宏观概览\n"
                ),
            },
        ]
        seen_32k: list[dict] = []
        local_client = types.SimpleNamespace(_client=types.SimpleNamespace(base_url="http://127.0.0.1:1234/v1"))

        def _fake_32k_create(_self, **kw):
            seen_32k.append(kw)
            if len(seen_32k) == 1:
                return iter([
                    {"choices": [{"delta": {"content": "### 一、本周全球宏观概览\nA股创业板指2"}}]},
                    {"choices": [{"delta": {}, "finish_reason": "length"}]},
                ])
            return iter([
                {
                    "choices": [{
                        "delta": {
                            "content": "189.33点。\n### 二、全球资产概览\n表\n### 三、本周重要变化\n变\n"
                            "### 四、跨经济体/跨资产比较\n比\n### 五、研究性解释\n【事实】SPX 7430.93。\n"
                            "### 六、后续观察\n观\n### 七、数据与来源说明\n数据缺口: 无。"
                        }
                    }]
                },
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ])

        with mock.patch.object(lp, "probe_local_context_length", return_value=32768):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MODEL_REASONING_EFFORT", None)
                s_32k = cg.run_openai_create_with_guard(
                    _fake_32k_create,
                    (local_client,),
                    {"model": "qwen3.6-hermes", "messages": weekly_msgs, "max_tokens": 32000, "extra_body": {"reasoning_effort": "low"}, "stream": True},
                    log_fn=lambda _: None,
                )
                stitched = lp.extract_completion_text(s_32k)
        self.assertEqual(len(seen_32k), 2)
        self.assertEqual(seen_32k[0]["max_tokens"], 7208)
        self.assertEqual(seen_32k[0]["extra_body"]["reasoning_effort"], "none")
        self.assertEqual(seen_32k[1]["extra_body"]["reasoning_effort"], "none")
        self.assertIn("A股创业板指2189.33点。", stitched)
        self.assertIn("### 七、数据与来源说明", stitched)

        # 2. Gate B structural completeness & tail-truncation guard + quarantine of 993-char half-reports
        trunc_md = (
            "<!-- 生成: 2026-12-25 20:15:48 | qwen3.6-hermes | investment-agent -->\n\n"
            "# 全球宏观与金融市场观察报告\n\n### 一、本周全球宏观概览（四经济体）\n\n"
            "#### 1. 美国\nSPX 收于 7430.93，VIX 为 14.82。数据缺口: 无\n\n"
            "#### 2. 中国\n上证指数报 3557.74 点，创业板指2"
        )
        t_errs = vc.check_report_structural_completeness(trunc_md)
        self.assertGreaterEqual(len(t_errs), 2)
        self.assertTrue(all(e.startswith("🚨") for e in t_errs))
        self.assertTrue(any("报告结构严重残缺" in e for e in t_errs))
        self.assertTrue(any("创业板指2" in e for e in t_errs))

        full_md = (
            "<!-- 生成: 2026-12-25 20:15:48 | qwen3.6-hermes | investment-agent -->\n\n"
            "### 一、本周全球宏观概览（四经济体）\n" + ("美国、中国、欧元区、日本关键宏观变量平稳。数据缺口: 无。\n" * 16)
            + "### 二、全球资产概览\n" + ("| SPX | 7430.93 | +1.20% | 风险偏好回暖 |\n" * 8)
            + "### 三、本周重要变化\n" + ("数据已证实的变化：美债收益率小幅上行。\n" * 8)
            + "### 四、跨经济体/跨资产比较\n" + ("中美10Y利差维持倒挂，观测日2026-12-24，研究假设。\n" * 8)
            + "### 五、研究性解释\n" + ("【事实】SPX 7430.93。【推断】流动性平稳。【假设】尚待下月验证。\n" * 8)
            + "### 六、后续观察\n" + ("继续跟踪 HY_OAS 4.00% 阈值（当前 3.55%）。\n" * 6)
            + "### 七、数据与来源说明\n研究时点：2026-12-25 20:15。数据缺口: 无。\n"
        )
        self.assertEqual(vc.check_report_structural_completeness(full_md), [])
        self.assertEqual(vc.check_report_structural_completeness("> 生成模式: data-only\n短文本"), [])

        with tempfile.TemporaryDirectory() as tmp:
            wdir = Path(tmp)
            cand_p = wdir / "weekly_report_20261225_CANDIDATE.md"
            cand_p.write_text(trunc_md, encoding="utf-8")
            fake_dv = types.SimpleNamespace(
                validate_report=lambda report_path, anchors, skip_forbidden=False: [],
                REPORT_CHECKS=[],
                INDICATOR_SPECS=[],
            )
            vc.apply_data_validator_compat(fake_dv)
            self.assertIn("skip_forbidden", inspect.signature(fake_dv.validate_report).parameters)
            with mock.patch("builtins.print"):
                gate_warns = fake_dv.validate_report(str(cand_p), {})
            self.assertTrue(any(w.startswith("🚨") and "报告结构严重残缺" in w for w in gate_warns))

            # Quarantine isolates 993-char published fragment while keeping valid 7-section report untouched
            bad_pub = wdir / "weekly_report_20261225.md"
            bad_st = wdir / "report_status_20261225.json"
            good_pub = wdir / "weekly_report_20261218.md"
            bad_pub.write_text(trunc_md, encoding="utf-8")
            bad_st.write_text('{"published": true, "final_quality": "PASS"}', encoding="utf-8")
            good_pub.write_text(full_md, encoding="utf-8")
            q_acts = vc.quarantine_truncated_formal_reports(wdir)
            self.assertEqual(len(q_acts), 1)
            self.assertFalse(bad_pub.exists())
            self.assertFalse(bad_st.exists())
            self.assertTrue((wdir / "weekly_report_20261225_UNVALIDATED.md").is_file())
            self.assertTrue(good_pub.is_file())

        # 3. Tencent SQT ETF fallback when EastMoney push2 returns 502 + SZSE margin circuit breaker
        sqt_sample = (
            'v_sh510300="1~沪深300ETF华泰柏瑞~510300~3.978~4.006~4.001~9410786~0~0~'
            + "~".join(["0"] * 23)
            + "~-0.70~0~0~0~0~374361~0~0~0~0~0~0~0~2710.88~"
            + "~".join(["0"] * 26)
            + '~68146687700~0";\n'
        )
        sqt_etf = cnext.parse_tencent_etf_quotes(sqt_sample)
        self.assertIsNotNone(sqt_etf)
        self.assertEqual(sqt_etf["source"], "tencent_sqt_etf")
        self.assertEqual(sqt_etf["etfs"][0]["code"], "510300")
        self.assertEqual(sqt_etf["etfs"][0]["market_cap_yi"], 2710.88)
        self.assertEqual(sqt_etf["etfs"][0]["est_shares_yi"], 681.47)
        self.assertEqual(sqt_etf["etfs"][0]["turnover_yi"], 37.44)
        self.assertIsNone(sqt_etf["etfs"][0]["net_main_inflow_yi"])

        sqt_breadth_sample = (
            'v_s_sh000001="1~上证指数~000001~3557.74~-25.98~-0.72~386261986~55638630~~623336.80~ZS~";\n'
            'v_s_sz399001="51~深证成指~399001~10310.05~-168.01~-1.60~516677661~67011091~~346980.26~ZS~";\n'
            'v_bkqtRank_A_sh="Rank_A_sh~Rank_A_sh~374~38~1907~2319~95.9~-0.9~-0.9~4213126191~55630355";\n'
            'v_bkqtRank_A_sz="Rank_A_sz~Rank_A_sz~339~24~2543~2906~49.7~-1.1~-2.2~516506799~67006838";\n'
        )
        snap_fb = cnext.collect_cn_extended_snapshot(
            json_fetcher=lambda u: (_ for _ in ()).throw(RuntimeError("502 Bad Gateway")) if ("510300" in u or "000001" in u) else {},
            text_fetcher=lambda u: sqt_breadth_sample if "bkqtRank" in u else (sqt_sample if "qt.gtimg.cn" in u else ""),
            cached_omo_ops=[],
        )
        self.assertIsNotNone(snap_fb["etf_flows"])
        self.assertEqual(snap_fb["etf_flows"]["source"], "tencent_sqt_etf")
        self.assertIsNotNone(snap_fb["breadth"])
        self.assertEqual(snap_fb["breadth"]["source"], "tencent_sqt_breadth")
        self.assertEqual(snap_fb["breadth"]["total_advancers"], 713)
        self.assertEqual(snap_fb["breadth"]["total_decliners"], 4450)

        cndc.reset_cn_datacenter_state()
        try:
            sz_calls = 0

            def _dead_szse(**_kw):
                nonlocal sz_calls
                sz_calls += 1
                raise ConnectionResetError(10054, "reset")

            lshj = {"result": {"data": [
                {"DIM_DATE": "2026-12-23 00:00:00", "RZYE": 2.18e12, "RQYE": 2.8e10},
                {"DIM_DATE": "2026-12-24 00:00:00", "RZYE": 2.19e12, "RQYE": 2.9e10},
            ]}}
            w_sse = cndc.wrap_margin_sse(
                lambda **_kw: pd.DataFrame([
                    {"信用交易日期": "20261223", "融资余额": 1.15e12, "融券余量金额": 1.4e10},
                    {"信用交易日期": "20261224", "融资余额": 1.16e12, "融券余量金额": 1.5e10},
                ]),
                fetcher=lambda _u: lshj,
            )
            w_sz = cndc.wrap_margin_szse(_dead_szse, fetcher=lambda _u: lshj)
            w_sse()
            with mock.patch("builtins.print"):
                w_sz(date="20261224")
                w_sz(date="20261223")
            self.assertEqual(sz_calls, 1)  # circuit breaker tripped on first failure!
        finally:
            cndc.reset_cn_datacenter_state()

        # 4. Bundesbank SDMX 2.1 runtime bridge for retired api.bundesbank.de BBK01 endpoints
        bbk.reset_bundesbank_compat_cache()
        sdmx_wu3146 = (
            "\ufeffDATAFLOW;TIME_PERIOD;OBS_VALUE;BBK_ID;BBK_UNIT;BBK_TITLE\n"
            "BBK:BBSIS(1.0);2026-12-20;.;BBSIS.D.I.UMU.R0910;Prozent;"
            "ungewogene Umlaufsrenditen / Börsennotierte Bundeswertpapiere / RLZ von über 9 bis 10 Jahren / Tageswerte\n"
            "BBK:BBSIS(1.0);2026-12-22;3.22;BBSIS.D.I.UMU.R0910;Prozent;"
            "ungewogene Umlaufsrenditen / Börsennotierte Bundeswertpapiere / RLZ von über 9 bis 10 Jahren / Tageswerte\n"
            "BBK:BBSIS(1.0);2026-12-23;3.24;BBSIS.D.I.UMU.R0910;Prozent;"
            "ungewogene Umlaufsrenditen / Börsennotierte Bundeswertpapiere / RLZ von über 9 bis 10 Jahren / Tageswerte\n"
        )
        sdmx_wu3141 = (
            "DATAFLOW;TIME_PERIOD;OBS_VALUE;BBK_ID;BBK_UNIT;BBK_TITLE\n"
            "BBK:BBSIS(1.0);2026-12-23;3.05;BBSIS.D.I.UMR.R0305;Prozent;"
            "Umlaufsrenditen / Börsennotierte Bundeswertpapiere / RLZ von über 3 bis 5 Jahren / Tageswerte\n"
        )
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import ea_market_collector as eamc

        r_csv = bbk.open_legacy_bundesbank_url(
            "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146?format=csv",
            fetcher=lambda _u: sdmx_wu3146,
        )
        r_meta = bbk.open_legacy_bundesbank_url(
            "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146?format=json",
            fetcher=lambda _u: sdmx_wu3146,
        )
        r_41_csv = bbk.open_legacy_bundesbank_url(
            "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=csv",
            fetcher=lambda _u: sdmx_wu3141,
        )
        r_41_meta = bbk.open_legacy_bundesbank_url(
            "https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=json",
            fetcher=lambda _u: sdmx_wu3141,
        )
        rows_10y, alerts_10y = eamc.parse_sdmx_csv(r_csv.read())
        self.assertEqual(alerts_10y, [])
        self.assertEqual(rows_10y[-1], ("2026-12-23", 3.24))
        self.assertTrue(eamc._bbk_meta_ok(r_meta.read().decode("utf-8"), 9, 10))
        self.assertFalse(eamc._bbk_meta_ok(r_41_meta.read().decode("utf-8"), 1, 2))
        ea_payload, ea_n = eamc.build_payload(
            ecb_dfr_raw=b"TIME_PERIOD,OBS_VALUE\n2026-12-23,3.00\n",
            ecb_mro_raw=b"TIME_PERIOD,OBS_VALUE\n2026-12-23,3.15\n",
            ecb_hicp_raw=b"TIME_PERIOD,OBS_VALUE\n2026-11,2.2\n",
            bbk10_raw=bbk.open_legacy_bundesbank_url(eamc.BBK_10Y_URL, fetcher=lambda _u: sdmx_wu3146).read(),
            bbk2_raw=r_41_csv.read(),
            bbk10_meta_raw=bbk.open_legacy_bundesbank_url("https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146?format=json", fetcher=lambda _u: sdmx_wu3146).read(),
            bbk2_meta_raw=bbk.open_legacy_bundesbank_url("https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=json", fetcher=lambda _u: sdmx_wu3141).read(),
        )
        self.assertEqual(ea_n, 4)
        self.assertEqual(ea_payload["bund"]["BUND_10Y"]["value"], 3.24)
        self.assertNotIn("BUND_2Y", ea_payload["bund"])
        with self.assertRaises(urllib.error.HTTPError) as ctx503:
            bbk.open_legacy_bundesbank_url(
                eamc.BBK_10Y_URL,
                fetcher=lambda _u: (_ for _ in ()).throw(TimeoutError("network down")),
            )
        self.assertEqual(ctx503.exception.code, 503)

        # 5. CollectorLogSanitizer collapses 14 Tushare-unconfigured ❌ lines into 1 calm ℹ️ line
        san = CollectorLogSanitizer(direct_route_ok=True)
        raw_lines = [
            "  ❌ 上证指数(000001.SH): Tushare未配置（跳过 index_daily，直转免费多源通道）",
            "  ❌ 深证成指(399001.SZ): Tushare未配置（跳过 index_daily，直转免费多源通道）",
            "  ❌ 融资融券(margin)@20261225: RuntimeError: Tushare未配置（跳过 margin，直转免费多源通道）",
            " 33%|███▎      | 1/3 [00:03<00:07,  3.61s/it]",
            "⚠️ 本地代理不在线,尝试直连(Yahoo可能429限流)",
            "  ✅ 上证指数: 3557.74 (周-1.84%)",
        ]
        cleaned_lines = [x for x in (san.filter_line(ln) for ln in raw_lines) if x is not None]
        self.assertEqual(len(cleaned_lines), 3)
        self.assertIn("ℹ️ 未配置 Tushare", cleaned_lines[0])
        self.assertIn("ℹ️ 当前使用直连线路", cleaned_lines[1])
        self.assertIn("✅ 上证指数", cleaned_lines[2])

    def test_gate_b_cross_economy_ust10y_and_ashare_turnover_scope_guards(self):
        from ia_desktop.core import validator_compat as vc

        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import data_validator as dv

        vc.reset_validator_compat_state()
        vc.apply_data_validator_compat(dv)

        anchors = {
            "macro.data.UST_10Y.value": {"value": 5.02, "obs_date": "2026-12-28", "fact_id": "UST_10Y@2026-12-28"},
            "macro.data.UST_10Y.prev": {"value": 4.98, "obs_date": "2026-12-24"},
            "macro.data.TIPS_10Y.value": {"value": 2.86, "obs_date": "2026-12-28"},
            "macro.data.TIPS_10Y.prev": {"value": 2.86, "obs_date": "2026-12-24"},
            "china.turnover.total_amount_billion": {"value": 11346.11, "obs_date": "2026-12-28"},
            "china.turnover.sh_amount_billion": {"value": 5205.28, "obs_date": "2026-12-28"},
            "china.turnover.sz_amount_billion": {"value": 6140.83, "obs_date": "2026-12-28"},
        }

        cross_econ_report = (
            "<!-- 生成: 2026-12-28 20:05:00 | qwen3.6-hermes | investment-agent -->\n\n"
            "### 一、本周全球宏观概览（四经济体）\n"
            "#### 1. 美国\n"
            "10年期美债收益率报 **5.02%**（前值 4.98%，周 +0.04pp），10年期实际利率 **2.86%**。\n"
            "#### 2. 中国\n"
            "沪深两市成交额合计 **11,346.11** 亿（其中沪市成交额 **5,205.28** 亿，深市成交额 **6,140.83** 亿）。\n"
            "#### 3. 欧元区\n"
            "ECB 存款便利利率维持 3.00%，10Y国债收益率报 **2.77%**。\n"
            "#### 4. 日本\n"
            "BOJ 政策利率 0.50%，10Y国债收益率报 **2.25%**。\n\n"
            + ("数据完整，无异常漂移。\n" * 30)
            + "### 二、全球资产概览\n"
            "| 指标 | 最新值 | 周变动 | 跨国利差备注 |\n"
            "|---|---|---|---|\n"
            "| 10年期美债收益率 | **5.02%** | +0.04% | 美日利差 2.77% / 美德利差 2.25% |\n\n"
            "### 三、本周重要变化\n"
            + ("数据已证实的变化：长端利率温和抬升。\n" * 10)
            + "### 四、跨经济体/跨资产比较\n"
            "| 指标 | 日本 | 欧元区 | 美国 |\n"
            "|---|---|---|---|\n"
            "| 10Y国债收益率 | **2.25%** | **2.77%** | **5.02%** |\n\n"
            "10年期美债收益率报 **5.02%**，高于德国10Y国债收益率 **2.77%**、日本10Y国债收益率 **2.25%**；"
            "10年期美债与10年期日债利差达 **2.77%**（美债 5.02% vs 日债 2.25%），中债10Y国债收益率为 **1.71%**。\n"
            "### 五、研究性解释\n"
            + ("【事实】10年期美债 5.02%。【推断】主权利差维持高位。【假设】待下月通胀验证。\n" * 8)
            + "### 六、后续观察\n"
            "- **A股流动性触发器**：全A成交额连续5日 > **1万亿**。\n"
            "- **沪深两市**：成交额合计 **11,346.11** 亿。\n"
            "### 七、数据与来源说明\n"
            "研究时点：2026-12-28 20:05。数据缺口: 无。\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ok_cand = tdir / "weekly_report_20261228_CANDIDATE.md"
            ok_cand.write_text(cross_econ_report, encoding="utf-8")
            with mock.patch("builtins.print"):
                w_ok = dv.validate_report(str(ok_cand), anchors)
            self.assertEqual(w_ok, [], f"Expected 0 Gate B warnings on valid 4-economy report, got: {w_ok}")

            # True-positive check 1: Genuine wrong US 10Y yield (both spaced and zero-space) MUST still fail Gate B
            bad_ust = tdir / "weekly_report_20261228_bad_ust.md"
            bad_ust.write_text("#### 1. 美国\n10年期美债收益率4.50%，10Y收益率4.50%。\n", encoding="utf-8")
            with mock.patch("builtins.print"):
                w_bad_ust = dv.validate_report(str(bad_ust), anchors)
            self.assertTrue(any("UST_10Y" in w and "4.5" in w for w in w_bad_ust), w_bad_ust)
            self.assertTrue(any("10Y收益率" in w and "4.5" in w for w in w_bad_ust), w_bad_ust)

            # True-positive check 2: Bare unlabeled A-share turnover on non-candidate report MUST warn
            bare_non_cand = tdir / "weekly_report_20261228.md"
            bare_non_cand.write_text(
                "今日A股成交额合计 **11,346.11** 亿，底部观察指标为成交额连续5日 > **1万亿**。\n",
                encoding="utf-8",
            )
            with mock.patch("builtins.print"):
                w_bare = dv.validate_report(str(bare_non_cand), anchors)
            self.assertEqual(len([w for w in w_bare if "A股口径" in w]), 2, w_bare)

            # Deterministic 0ms candidate auto-repair fixes bare A-share turnover labels with 0 LLM calls
            bare_cand = cross_econ_report.replace(
                "沪深两市成交额合计 **11,346.11** 亿",
                "A股成交额合计 **11,346.11** 亿",
            ).replace(
                "全A成交额连续5日 > **1万亿**",
                "成交额连续5日 > **1万亿**",
            ).replace(
                "- **沪深两市**：成交额合计 **11,346.11** 亿。\n",
                "",
            )
            cand_fix_p = tdir / "weekly_report_20261229_CANDIDATE.md"
            cand_fix_p.write_text(bare_cand, encoding="utf-8")
            with (
                mock.patch("builtins.print"),
                mock.patch.object(vc, "_default_repair_llm_call", side_effect=AssertionError("LLM must not be called")),
            ):
                w_repaired = dv.validate_report(str(cand_fix_p), anchors)
            self.assertEqual(w_repaired, [], f"Deterministic repair should leave 0 warnings, got: {w_repaired}")
            repaired_txt = cand_fix_p.read_text(encoding="utf-8")
            self.assertIn("A股沪深两市成交额合计 **11,346.11** 亿", repaired_txt)
            self.assertIn("全A成交额连续5日 > **1万亿**", repaired_txt)

    def test_zq_futures_5d_compat_ecb_hicp_4d0_pboc_sf_flow_and_macro_page_auto_report(self):
        import types
        import pandas as pd
        from ia_desktop.core import compat as core_compat
        from ia_desktop.sources import cn_macro, endpoints

        # 1. apply_yfinance_compat promotes ZQ=F / ZQ*.CBT period='5d' directly to '1mo' + tail(5) (0 failed 5d calls)
        seen_periods: list[tuple[str, str]] = []

        class _FakeTicker:
            def __init__(self, ticker: str) -> None:
                self.ticker = ticker

            def history(self, *args, **kwargs):
                p = kwargs.get("period") if "period" in kwargs else (args[0] if args else "")
                seen_periods.append((self.ticker, str(p)))
                if p == "5d":
                    return pd.DataFrame()
                dates = pd.date_range("2026-12-20", periods=8, freq="D")
                closes = [95.60, 95.61, 95.62, 95.63, 95.64, 95.65, 95.65, float("nan")]
                return pd.DataFrame({"Close": closes}, index=dates)

        fake_yf = types.SimpleNamespace(Ticker=_FakeTicker)
        core_compat.apply_yfinance_compat(fake_yf)
        with mock.patch("builtins.print"):
            df_zq = fake_yf.Ticker("ZQ=F").history(period="5d")
            df_cbt = fake_yf.Ticker("ZQF27.CBT").history(period="5d")
        self.assertEqual(seen_periods, [("ZQ=F", "1mo"), ("ZQF27.CBT", "1mo")])
        self.assertEqual(len(df_zq), 5)
        self.assertAlmostEqual(float(df_zq["Close"].iloc[-1]), 95.65)
        self.assertEqual(len(df_cbt), 5)

        # 2. Retired ECB ICP/M.U2.N.000000.4.ANR rewrites to active HICP/M.U2.N.000000.4D0.ANR (even with stale saved cfg)
        old_ecb = "https://data-api.ecb.europa.eu/service/data/ICP/M.U2.N.000000.4.ANR?format=csvdata"
        new_ecb = "https://data-api.ecb.europa.eu/service/data/HICP/M.U2.N.000000.4D0.ANR?format=csvdata"
        self.assertEqual(endpoints.rewrite_endpoint_url(old_ecb, cfg={}), new_ecb)
        self.assertEqual(endpoints.rewrite_endpoint_url(old_ecb, cfg={"EP_ECB_HICP_URL": old_ecb}), new_ecb)
        self.assertEqual(
            endpoints.rewrite_endpoint_url(old_ecb, cfg={"EP_ECB_HICP_URL": "https://mirror.example/hicp.csv"}),
            "https://mirror.example/hicp.csv",
        )

        # 3. Official PBOC Social Financing Flow HTML parser extracts Flow (亿元) and strictly rejects Stock (存量)
        cn_macro.reset_cn_macro_state()
        idx_html = (
            '<a href="/diaochatongjisi/116219/116319/5570903/index.html">2025年统计数据</a>'
            '<a href="/diaochatongjisi/116219/116319/2026ntjsj/index.html">2026年统计数据</a>'
        )
        ann_html = '<a href="/diaochatongjisi/116219/116319/2026ntjsj/shrzgm/index.html">社会融资规模</a>'
        sub_html = (
            '<tr><td>社会融资规模增量统计表 Aggregate Financing to the Real Economy (Flow)</td>'
            '<td><a href="/diaochatongjisi/attachDir/2026/12/flow.htm">htm</a></td></tr>'
            '<tr><td>社会融资规模存量统计表 Aggregate Financing to the Real Economy (Stock)</td>'
            '<td><a href="/diaochatongjisi/attachDir/2026/12/stock.htm">htm</a></td></tr>'
        )
        flow_htm = (
            "<table><tr><td>社会融资规模增量统计表</td></tr>"
            "<tr><td>单位：亿元人民币</td></tr>"
            "<tr><td>2026.10</td><td>11487</td><td>-5846</td></tr>"
            "<tr><td>2026.11</td><td>15998</td><td>713</td></tr>"
            "<tr><td>2026.12</td><td>&nbsp;</td></tr></table>"
        )
        stock_htm = (
            "<table><tr><td>社会融资规模存量统计表</td></tr>"
            "<tr><td>单位：万亿元人民币</td></tr>"
            "<tr><td>2026.11</td><td>470.67</td></tr></table>"
        )
        self.assertEqual(cn_macro.parse_pboc_shrzgm_htm_table(stock_htm), [])
        pages = {
            cn_macro.DEFAULT_PBOC_STAT_INDEX: idx_html,
            "http://www.pbc.gov.cn/diaochatongjisi/116219/116319/2026ntjsj/index.html": ann_html,
            "http://www.pbc.gov.cn/diaochatongjisi/116219/116319/2026ntjsj/shrzgm/index.html": sub_html,
            "http://www.pbc.gov.cn/diaochatongjisi/attachDir/2026/12/flow.htm": flow_htm,
        }
        sf_rows = cn_macro.fetch_pboc_shrzgm_rows(text_fetcher=lambda u: pages[u])
        self.assertEqual(
            sf_rows,
            [
                {"date": "202610", "tiosfs": 11487.0, "rmblaon": -5846.0},
                {"date": "202611", "tiosfs": 15998.0, "rmblaon": 713.0},
            ],
        )

        # 4. MacroPage primary pipeline button honors AnalysisPage auto-report checkbox (generate_report=None)
        macro_page_src = (ROOT / "ia_desktop/ui/pages/macro_page.py").read_text(encoding="utf-8")
        self.assertIn("generate_report=None", macro_page_src)
        self.assertNotIn("generate_report=False", macro_page_src)

    def test_gate_b_credit_subtiers_gold_etf_dxy_bleed_thresholds_and_wanyi_turnover_repair(self):
        from ia_desktop.core import validator_compat as vc

        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import data_validator as dv

        vc.reset_validator_compat_state()
        vc.apply_data_validator_compat(dv)

        anchors = {
            "global_market.data.GOLD.close": {"value": 3572.0, "obs_date": "2026-12-31", "fact_id": "GOLD_F@2026-12-31"},
            "global_market.data.GOLD.week_chg": {"value": -2.05, "obs_date": "2026-12-31"},
            "global_market.data.DXY.close": {"value": 107.19, "obs_date": "2026-12-31"},
            "macro.data.UST_10Y.value": {"value": 5.07, "obs_date": "2026-12-30", "fact_id": "UST_10Y@2026-12-30"},
            "macro.data.UST_10Y.prev": {"value": 5.04, "obs_date": "2026-12-29"},
            "macro.data.HY_OAS.value": {"value": 3.51, "obs_date": "2026-12-30", "fact_id": "HY_OAS@2026-12-30"},
            "macro.data.HY_OAS.prev": {"value": 3.53, "obs_date": "2026-12-29"},
            "china.turnover.total_amount_billion": {"value": 13093.82, "obs_date": "2026-12-31"},
            "china.turnover.sh_amount_billion": {"value": 6041.22, "obs_date": "2026-12-31"},
            "china.turnover.sz_amount_billion": {"value": 7052.60, "obs_date": "2026-12-31"},
        }

        report_20261231 = (
            "<!-- 生成: 2026-12-31 15:59:00 | qwen3.6-hermes | investment-agent -->\n\n"
            "### 一、本周全球宏观概览（四经济体）\n"
            "#### 1. 美国\n"
            "10年期美债收益率升至 **5.07%**（前值 5.04%）。信用端高收益债利差（HY OAS）报 **3.51%**"
            "（其中 BB级 **2.04%**，B级 **3.91%**，IG **0.96%**），HY OAS 3.51%（BB: 2.04% / B: 3.91%）。\n"
            "#### 2. 中国\n"
            "A股放量反弹，成交额放大至1.3万亿，但成交量未达“极度活跃”标准（>2万亿）。\n"
            "#### 3. 欧元区\nECB 维持政策利率不变。\n"
            "#### 4. 日本\nBOJ 维持政策利率不变。\n\n"
            + ("四经济体关键数据均经快照核验。\n" * 30)
            + "### 二、全球资产概览\n"
            "| 资产 | 收盘 | 周涨跌幅 | 关键信号 |\n"
            "|---|---|---|---|\n"
            "| COMEX黄金期货(主力连续) | 3,572.00 | -2.05% | 强美元压制黄金 |\n"
            "| 美元指数 (DXY) | 107.19 | +1.06% | 偏强 |\n"
            "| SPDR黄金ETF | 322.23 | -3.07% | 代理 |\n\n"
            "### 三、本周重要变化\n"
            "黄金本周回落 **-2.05%** 至 **3,572.00** 美元；黄金ETF（GLD）周跌 **-3.07%**；"
            "黄金受美元走强（+1.06%）压制，黄金日内反弹 +1.06%。\n"
            + ("宏观与市场边际变化清晰。\n" * 10)
            + "### 四、跨经济体/跨资产比较\n"
            + ("美日利差与强美元形成共振，观测日 2026-12-30，研究假设。\n" * 8)
            + "### 五、研究性解释\n"
            + ("【事实】10年期美债 5.07%。【推断】实际利率推升美元。【假设】待非农验证。\n" * 8)
            + "### 六、后续观察\n"
            "- **美债长端**：10年期美债收益率现报 **5.07%**，上方关注 **5.20%** 压力位；若 10年期美债收益率进一步上行至 **5.2%** 将压制估值。\n"
            "- **贵金属防线**：关注黄金 **3,500.00** 美元/盎司整数关口，若黄金考验 **3,500** 美元支撑需跟踪实际利率。\n"
            "### 七、数据与来源说明\n"
            "研究时点：2026-12-31 15:59。数据缺口: 无。\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cand_p = tdir / "weekly_report_20261231_CANDIDATE.md"
            cand_p.write_text(report_20261231, encoding="utf-8")
            with (
                mock.patch("builtins.print"),
                mock.patch.object(vc, "_default_repair_llm_call", side_effect=AssertionError("LLM must not be called")),
            ):
                w_out = dv.validate_report(str(cand_p), anchors)
            self.assertEqual(w_out, [], f"Expected all 8 2026-12-31 false positives/turnover labels resolved, got: {w_out}")
            fixed_md = cand_p.read_text(encoding="utf-8")
            self.assertIn("沪深两市成交额放大至1.3万亿", fixed_md)
            self.assertIn("但全A成交量未达“极度活跃”标准（>2万亿）", fixed_md)

            # True-positive checks: genuine wrong GOLD close, GOLD week_chg, UST_10Y level, and HY_OAS level MUST fail
            bad_p = tdir / "weekly_report_20261231_bad.md"
            bad_p.write_text(
                "黄金收于 **3,500.00** 美元/盎司，黄金本周下跌 **-3.07%**。"
                "10年期美债收益率报 **5.20%**，HY OAS 报 **3.91%**。\n",
                encoding="utf-8",
            )
            with mock.patch("builtins.print"):
                w_bad = dv.validate_report(str(bad_p), anchors)
            self.assertTrue(any("黄金价格" in w and "3500.0" in w for w in w_bad), w_bad)
            self.assertTrue(any("黄金周涨跌" in w and "-3.07" in w for w in w_bad), w_bad)
            self.assertTrue(any("UST_10Y" in w and "5.2" in w for w in w_bad), w_bad)
            self.assertTrue(any("HY_OAS" in w and "3.91" in w for w in w_bad), w_bad)

            # And _collect_repair_context + attempt_gate_b_self_repair repairs mixed Step 1 ("3,500.00") + Step 1.5 ("[UST_10Y] 5.20%")
            snips, afacts = vc._collect_repair_context(dv, bad_p.read_text(encoding="utf-8"), anchors, w_bad)
            self.assertTrue(any("3,500.00" in s for s in snips), snips)
            self.assertTrue(any("macro.data.UST_10Y.value" in a for a in afacts), afacts)

            cand_repair_p = tdir / "weekly_report_20261230_CANDIDATE.md"
            cand_repair_p.write_text(
                report_20261231.replace(
                    "黄金本周回落 **-2.05%** 至 **3,572.00** 美元",
                    "黄金本周回落 **-2.05%** 至 **3,500.00** 美元",
                ).replace(
                    "10年期美债收益率升至 **5.07%**（前值 5.04%）",
                    "10年期美债收益率报 **5.20%**（前值 5.04%）",
                ),
                encoding="utf-8",
            )
            fake_json_patch = (
                '[{"find": "至 **3,500.00** 美元", "replace": "至 **3,572.00** 美元"},'
                ' {"find": "10年期美债收益率报 **5.20%**", "replace": "10年期美债收益率报 **5.07%**"}]'
            )
            with (
                mock.patch("builtins.print"),
                mock.patch.object(vc, "_default_repair_llm_call", return_value=fake_json_patch) as m_llm,
            ):
                w_after_repair = dv.validate_report(str(cand_repair_p), anchors)
            self.assertEqual(m_llm.call_count, 1)
            self.assertEqual(w_after_repair, [], w_after_repair)


class ArchitectureInvariantsTests(unittest.TestCase):
    def test_all_desktop_modules_parse_cleanly_and_have_no_dynamic_globals_hack(self):
        py_files = sorted((ROOT / "ia_desktop").rglob("*.py")) + [
            ROOT / "data_sources.py",
            ROOT / "llm_providers.py",
            ROOT / "updater.py",
            ROOT / "gui_app.py",
            ROOT / "launcher.py",
        ]
        self.assertGreaterEqual(len(py_files), 27)
        for path in py_files:
            src = path.read_text(encoding="utf-8")
            ast.parse(src, filename=str(path))
            self.assertNotIn("globals()[", src, f"Dynamic globals() hack forbidden in {path}")

    def test_no_stale_completed_process_stdout_or_stderr_in_ui(self):
        for path in sorted((ROOT / "ia_desktop" / "ui").rglob("*.py")):
            src = path.read_text(encoding="utf-8")
            self.assertNotIn(".stdout", src, f"Use ProcessResult.output instead of .stdout in {path}")
            self.assertNotIn(".stderr", src, f"Use ProcessResult.output instead of .stderr in {path}")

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
            ("launcher.py", 180),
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
