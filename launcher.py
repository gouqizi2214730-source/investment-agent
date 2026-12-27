"""Investment Agent desktop launcher entrypoint (GUI, local API server, CLI, script runner, self-test)."""
from __future__ import annotations

import argparse
import runpy
import sys
import threading
import traceback
from pathlib import Path

from ia_desktop.core.compat import install_runtime_patches
from ia_desktop.core.paths import app_base_dir

BASE_DIR = install_runtime_patches()


def _start_api(port: int) -> None:
    try:
        from ia_desktop.llm.server import start_local_api_server

        server = start_local_api_server(host="127.0.0.1", port=port)
        server.serve_forever()
    except Exception as exc:
        print(f"[local_api] stopped on port {port}: {exc}", file=sys.stderr)


def _run_script(script_rel: str, script_args: list[str]) -> int:
    p_in = Path(script_rel)
    exe_base = app_base_dir()
    candidates = [p_in] if p_in.is_absolute() else []
    candidates.extend([
        BASE_DIR / script_rel,
        BASE_DIR / "scripts" / p_in.name,
        exe_base / script_rel,
        exe_base / "scripts" / p_in.name,
        Path.cwd() / script_rel,
        Path.cwd() / "scripts" / p_in.name,
    ])
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        print(f"Script not found: {script_rel}", file=sys.stderr)
        return 2
    sys.argv = [str(target)] + script_args
    try:
        runpy.run_path(str(target), run_name="__main__")
        return 0
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1


def _run_self_test() -> int:
    try:
        import importlib
        import PySide6.QtGui
        import PySide6.QtWidgets
        import data_sources
        import llm_providers
        import updater

        for mod_name in (
            "PySide6.QtCore",
            "env_config",
            "gui_app",
            "workbench_data",
            "ia_desktop.core.config",
            "ia_desktop.core.process",
            "ia_desktop.core.storage",
            "ia_desktop.llm.client",
            "ia_desktop.llm.server",
            "ia_desktop.net.http_client",
            "ia_desktop.net.transport",
            "ia_desktop.sources.central_banks", "ia_desktop.sources.bundesbank_compat",
            "ia_desktop.sources.pipeline",
            "ia_desktop.ui.main_window",
            "ia_desktop.update.manager",
            "yfinance",
            "akshare",
            "tushare",
            "fredapi",
            "finnhub",
            "feedparser",
            "xlrd",
            "bs4",
            "lxml",
            "pandas",
            "numpy",
            "requests",
            "socks",
            "tabulate",
        ):
            importlib.import_module(mod_name)

        assert hasattr(llm_providers, "start_local_api_server")
        assert hasattr(updater, "check_for_updates") and hasattr(updater, "perform_upgrade")
        exe_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
        ico_candidates = [
            exe_dir / "app_icon_v031.ico",
            exe_dir / "icon.ico",
            exe_dir / "assets" / "icon.ico",
            exe_dir / "_internal" / "assets" / "icon.ico",
        ]
        ico_path = next((p for p in ico_candidates if p.is_file()), None)
        assert ico_path is not None, f"Missing icon.ico in {[str(p) for p in ico_candidates]}"
        app = PySide6.QtWidgets.QApplication.instance() or PySide6.QtWidgets.QApplication([])
        assert app is not None
        assert not PySide6.QtGui.QIcon(str(ico_path)).isNull(), f"QIcon is null for {ico_path}"
        import akshare as _ak, fcntl, tempfile, yfinance as _yf
        from openai.resources.chat.completions import Completions as _OaiComp
        import fact_engine, news_provenance, research_contract.scorecard_spec  # noqa: F401
        from py_mini_racer import MiniRacer
        assert Path(fact_engine.REGISTRY_PATH).is_file(), f"Missing registry: {fact_engine.REGISTRY_PATH}"
        assert len(fact_engine.load_registry().get("by_id", {})) > 50, "metric_registry failed to load"
        assert callable(getattr(_ak, "stock_zh_index_daily_em", None)) and callable(getattr(_ak, "macro_china_lpr", None)), "akshare compat missing"
        assert getattr(_OaiComp.create, "_ia_ctx_patched", False) and getattr(_yf.Ticker.history, "_ia_yf_patched", False), "openai/yfinance compat missing"
        assert MiniRacer().eval("1+1") == 2, "py_mini_racer mini_racer.dll failed"
        with tempfile.NamedTemporaryFile(mode="w+", delete=True) as tf:
            fcntl.flock(tf.fileno(), fcntl.LOCK_EX)
            fcntl.flock(tf.fileno(), fcntl.LOCK_UN)
        sources = data_sources.list_data_sources()
        ak_test = data_sources.test_data_source("akshare")
        assert ak_test.get("ok"), f"akshare self-test failed: {ak_test}"
        print("SELF_TEST_UTF8_EMOJI_OK 📊 🕐 ✅")
        print(f"SELF_TEST_OK version={updater.APP_VERSION} sources={len(sources)}")
        return 0
    except Exception:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        for target in (Path.cwd() / "self_test_error.log", BASE_DIR / "self_test_error.log"):
            try:
                target.write_text(tb, encoding="utf-8")
                break
            except Exception:
                pass
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Investment Agent Desktop Launcher")
    parser.add_argument(
        "--mode",
        choices=["gui", "api", "self-test", "cli", "script"],
        default="gui",
    )
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-browser", action="store_true")
    args, unknown = parser.parse_known_args()

    if args.mode == "self-test":
        return _run_self_test()
    if args.mode == "cli":
        return _run_script("ia_cli.py", unknown)
    if args.mode == "script":
        if not unknown:
            print("Missing script path for --mode script", file=sys.stderr)
            return 2
        return _run_script(unknown[0], unknown[1:])
    if args.mode == "api":
        _start_api(args.port)
        return 0

    threading.Thread(target=_start_api, args=(args.port,), daemon=True).start()

    import gui_app

    gui_app.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
