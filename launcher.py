from __future__ import annotations

import argparse
import ctypes
import os
import runpy
import ssl
import subprocess
import sys
import threading
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _patch_pyarrow_compat() -> None:
    """Prevent PyInstaller broken pyarrow namespace stub from raising AttributeError in pandas/akshare."""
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


def _patch_ssl_compat() -> None:
    """Ensure urllib.request.urlopen on Windows falls back cleanly on missing European/gov intermediate CA certs."""
    _orig_urlopen = urllib.request.urlopen
    if getattr(_orig_urlopen, "_ia_ssl_patched", False):
        return
    unverified_ctx = ssl._create_unverified_context()
    certifi_ctx = None
    try:
        import certifi
        certifi_ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        certifi_ctx = None

    def _safe_urlopen(url: Any, data: Any = None, timeout: Any = ..., *, cafile: Any = None, capath: Any = None, cadefault: bool = False, context: Any = None) -> Any:
        kwargs: dict[str, Any] = {}
        if timeout is not ...:
            kwargs["timeout"] = timeout
        if context is not None:
            kwargs["context"] = context
        elif certifi_ctx is not None and cafile is None and capath is None:
            kwargs["context"] = certifi_ctx
        try:
            return _orig_urlopen(url, data=data, **kwargs)
        except Exception as exc:
            err_s = str(exc)
            if "SSL" in err_s or "CERTIFICATE" in err_s or "certificate" in err_s:
                kwargs["context"] = unverified_ctx
                return _orig_urlopen(url, data=data, **kwargs)
            raise

    setattr(_safe_urlopen, "_ia_ssl_patched", True)
    urllib.request.urlopen = _safe_urlopen  # type: ignore[assignment]


def _patch_fred_zero_key_fallback() -> None:
    """Allow macro_collector.py and rate_expectations.py to work with zero FRED_API_KEY via official fredgraph.csv."""
    unverified_ctx = ssl._create_unverified_context()
    ua = "curl/8.5.0 InvestmentAgent/2.0"

    def _fetch_csv_rows(series_id: str, obs_start: str | None = None) -> list[tuple[str, float]]:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
        if obs_start:
            url += f"&cosd={obs_start}"
        text = ""
        try:
            import data_sources as _ds  # type: ignore

            ok, _code, body, _ms = _ds._http_get_text(url, timeout=20.0)
            if ok:
                text = body
            else:
                raise RuntimeError(body)
        except ImportError:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Connection": "close"})
            with urllib.request.urlopen(req, timeout=20, context=unverified_ctx) as resp:
                text = resp.read().decode("utf-8", errors="replace")
        rows: list[tuple[str, float]] = []
        for line in text.splitlines()[1:]:
            parts = line.strip().split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                try:
                    rows.append((parts[0].strip(), float(parts[1].strip())))
                except ValueError:
                    pass
        return rows

    try:
        import fredapi
        import pandas as pd

        _orig_init = fredapi.Fred.__init__
        _orig_get_series = fredapi.Fred.get_series

        if not getattr(_orig_init, "_ia_patched", False):
            def _patched_init(self: Any, api_key: str | None = None, api_key_file: str | None = None) -> None:
                key = (api_key or os.environ.get("FRED_API_KEY") or "").strip()
                if key:
                    try:
                        _orig_init(self, api_key=key, api_key_file=api_key_file)
                        return
                    except Exception:
                        pass
                self.api_key = ""

            def _patched_get_series(self: Any, series_id: str, observation_start: Any = None, observation_end: Any = None, **kwargs: Any) -> Any:
                obs_s = None
                if observation_start is not None:
                    obs_s = observation_start.strftime("%Y-%m-%d") if hasattr(observation_start, "strftime") else str(observation_start)[:10]
                if getattr(self, "api_key", ""):
                    try:
                        return _orig_get_series(self, series_id, observation_start=observation_start, observation_end=observation_end, **kwargs)
                    except Exception:
                        pass
                rows = _fetch_csv_rows(series_id, obs_s)
                dates = [pd.Timestamp(d) for d, _ in rows]
                vals = [v for _, v in rows]
                return pd.Series(vals, index=pd.DatetimeIndex(dates), name=series_id, dtype="float64")

            setattr(_patched_init, "_ia_patched", True)
            fredapi.Fred.__init__ = _patched_init
            fredapi.Fred.get_series = _patched_get_series
    except Exception:
        pass

    try:
        import requests
        _orig_req_get = requests.get
        if not getattr(_orig_req_get, "_ia_patched", False):
            class _FakeFredResp:
                status_code = 200
                def __init__(self, payload: dict[str, Any]) -> None:
                    self._payload = payload
                def json(self) -> dict[str, Any]:
                    return self._payload

            def _patched_req_get(url: str, *args: Any, **kwargs: Any) -> Any:
                if isinstance(url, str) and "api.stlouisfed.org/fred/series/observations" in url:
                    params = kwargs.get("params") or {}
                    api_key = str(params.get("api_key") or "").strip()
                    series_id = str(params.get("series_id") or "").strip()
                    if api_key:
                        try:
                            resp = _orig_req_get(url, *args, **kwargs)
                            if resp.status_code == 200:
                                return resp
                        except Exception:
                            pass
                    if series_id:
                        rows = _fetch_csv_rows(series_id, "2023-01-01")
                        if str(params.get("sort_order", "")).lower() == "desc":
                            rows = list(reversed(rows))
                        limit = int(params.get("limit") or 10)
                        obs = [{"date": d, "value": str(v)} for d, v in rows[:limit]]
                        return _FakeFredResp({"observations": obs})
                return _orig_req_get(url, *args, **kwargs)

            setattr(_patched_req_get, "_ia_patched", True)
            requests.get = _patched_req_get  # type: ignore[assignment]
    except Exception:
        pass


_patch_pyarrow_compat()
_patch_ssl_compat()
_patch_fred_zero_key_fallback()


def _redirect_stdio() -> None:
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = Path.home() / ".investment_agent"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(log_dir / "app.log", "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    except Exception:
        pass


def _enable_windows_hidpi() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "InvestmentAgent.MacroWorkbench.Desktop"
        )
    except Exception:
        pass


_redirect_stdio()
_enable_windows_hidpi()


def _base_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def _setup_paths() -> Path:
    base = _base_dir()
    candidates = [str(base), str(base / "scripts")]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.extend([str(meipass), str(Path(meipass) / "scripts")])
    for p in candidates:
        if p and p not in sys.path:
            sys.path.insert(0, p)
    existing = os.environ.get("PYTHONPATH", "")
    parts = [p for p in candidates if p] + ([existing] if existing else [])
    os.environ["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(parts))
    return base


BASE_DIR = _setup_paths()


def _start_api(port: int) -> None:
    try:
        import llm_providers
        server = llm_providers.start_local_api_server(host="127.0.0.1", port=port)
        server.serve_forever()
    except Exception as exc:
        print(f"[local_api] stopped on port {port}: {exc}", file=sys.stderr)


def _patch_frozen_subprocess() -> None:
    if not getattr(sys, "frozen", False):
        return
    _orig_run = subprocess.run
    _orig_popen = subprocess.Popen
    _no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

    def _rewrite_args(cmd_args: Any) -> Any:
        if isinstance(cmd_args, (list, tuple)) and len(cmd_args) >= 2:
            first = str(cmd_args[0])
            second = str(cmd_args[1])
            if (
                os.path.normcase(os.path.abspath(first)) == os.path.normcase(os.path.abspath(sys.executable))
                and not second.startswith("-")
                and second.endswith(".py")
            ):
                if os.path.basename(second) == "ia_cli.py":
                    return [sys.executable, "--mode", "cli", *[str(x) for x in cmd_args[2:]]]
                return [sys.executable, "--mode", "script", second, *[str(x) for x in cmd_args[2:]]]
        return cmd_args

    def _patched_run(*popenargs: Any, **kwargs: Any):
        if popenargs:
            popenargs = (_rewrite_args(popenargs[0]), *popenargs[1:])
        elif "args" in kwargs:
            kwargs["args"] = _rewrite_args(kwargs["args"])
        if sys.platform == "win32":
            kwargs.setdefault("creationflags", _no_win)
        if kwargs.get("text") or kwargs.get("universal_newlines"):
            kwargs.setdefault("encoding", "utf-8")
            kwargs.setdefault("errors", "replace")
        env = dict(kwargs.get("env") or os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs["env"] = env
        return _orig_run(*popenargs, **kwargs)

    def _patched_popen(*popenargs: Any, **kwargs: Any):
        if popenargs:
            popenargs = (_rewrite_args(popenargs[0]), *popenargs[1:])
        elif "args" in kwargs:
            kwargs["args"] = _rewrite_args(kwargs["args"])
        if sys.platform == "win32":
            kwargs.setdefault("creationflags", _no_win)
        if kwargs.get("text") or kwargs.get("universal_newlines"):
            kwargs.setdefault("encoding", "utf-8")
            kwargs.setdefault("errors", "replace")
        env = dict(kwargs.get("env") or os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs["env"] = env
        return _orig_popen(*popenargs, **kwargs)

    subprocess.run = _patched_run
    _orig_popen_init = subprocess.Popen.__init__

    def _patched_popen_init(self, args: Any, *popenargs: Any, **kwargs: Any) -> None:
        args = _rewrite_args(args)
        if sys.platform == "win32":
            kwargs.setdefault("creationflags", _no_win)
        if kwargs.get("text") or kwargs.get("universal_newlines"):
            kwargs.setdefault("encoding", "utf-8")
            kwargs.setdefault("errors", "replace")
        env = dict(kwargs.get("env") or os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs["env"] = env
        _orig_popen_init(self, args, *popenargs, **kwargs)

    subprocess.Popen.__init__ = _patched_popen_init


_patch_frozen_subprocess()


def _run_script(script_rel: str, script_args: list[str]) -> int:
    p_in = Path(script_rel)
    candidates = [p_in] if p_in.is_absolute() else []
    candidates.extend([
        BASE_DIR / script_rel,
        BASE_DIR / "scripts" / p_in.name,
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
        import PySide6.QtCore  # noqa: F401
        import PySide6.QtGui  # noqa: F401
        import PySide6.QtWidgets  # noqa: F401
        import data_sources
        import env_config  # noqa: F401
        import gui_app  # noqa: F401
        import llm_providers
        import updater
        import workbench_data  # noqa: F401
        for _dep in ("yfinance", "akshare", "tushare", "fredapi", "finnhub", "feedparser", "xlrd", "bs4", "lxml", "pandas", "numpy", "requests", "tabulate"):
            __import__(_dep)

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
        _app = PySide6.QtWidgets.QApplication.instance() or PySide6.QtWidgets.QApplication([])
        assert not PySide6.QtGui.QIcon(str(ico_path)).isNull(), f"QIcon is null for {ico_path}"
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
