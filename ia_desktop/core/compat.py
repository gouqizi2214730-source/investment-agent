"""Runtime compatibility patches for frozen Windows builds (pyarrow, SSL/timeouts, proxy bypass, FRED zero-key, HiDPI, stdio, subprocess)."""
from __future__ import annotations

import ctypes
import os
import socket
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

from ia_desktop.core.paths import project_root_dir, user_data_dir

DEFAULT_NETWORK_TIMEOUT: float = 25.0


def patch_pyarrow_compat() -> None:
    """Prevent PyInstaller broken pyarrow namespace stub from raising AttributeError in pandas/akshare."""
    try:
        pa = sys.modules.get("pyarrow")
        if pa is not None and not getattr(pa, "__version__", None):
            sys.modules["pyarrow"] = None  # type: ignore[assignment]
            return
        import pyarrow as _pa  # noqa: F401
        if not getattr(_pa, "__version__", None):
            sys.modules["pyarrow"] = None  # type: ignore[assignment]
    except Exception:
        sys.modules["pyarrow"] = None  # type: ignore[assignment]


def create_ssl_contexts() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Return ``(verified_or_certifi_ctx, unverified_fallback_ctx)`` for Windows SSL resilience."""
    unverified = ssl._create_unverified_context()
    try:
        import certifi
        verified = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        try:
            verified = ssl.create_default_context()
        except Exception:
            verified = unverified
    return verified, unverified


def patch_proxy_bypass_compat() -> None:
    """Honor ``IA_BYPASS_SYSTEM_PROXY=1`` in child processes so Windows Registry dead proxies never hang urllib/feedparser/requests."""
    orig_getproxies = urllib.request.getproxies
    if getattr(orig_getproxies, "_ia_proxy_patched", False):
        return

    def _safe_getproxies() -> dict[str, str]:
        if os.environ.get("IA_BYPASS_SYSTEM_PROXY") == "1":
            return {}
        return orig_getproxies()

    setattr(_safe_getproxies, "_ia_proxy_patched", True)
    urllib.request.getproxies = _safe_getproxies  # type: ignore[assignment]
    try:
        import requests.utils as _req_utils

        _req_utils.getproxies = _safe_getproxies  # type: ignore[assignment]
    except Exception:
        pass


def patch_ssl_compat() -> None:
    """Ensure ``urllib.request.urlopen`` never hangs infinitely (e.g. ``feedparser.parse``) and falls back cleanly on missing CA certs."""
    if socket.getdefaulttimeout() is None:
        socket.setdefaulttimeout(DEFAULT_NETWORK_TIMEOUT)
    orig_urlopen = urllib.request.urlopen
    if getattr(orig_urlopen, "_ia_ssl_patched", False):
        return
    certifi_ctx, unverified_ctx = create_ssl_contexts()

    def _safe_urlopen(
        url: Any,
        data: Any = None,
        timeout: Any = ...,
        *,
        cafile: Any = None,
        capath: Any = None,
        cadefault: bool = False,
        context: Any = None,
    ) -> Any:
        kwargs: dict[str, Any] = {}
        # Prevent infinite hangs when callers like feedparser.parse(url) omit timeout
        if timeout is ... or timeout is None:
            kwargs["timeout"] = DEFAULT_NETWORK_TIMEOUT
        else:
            kwargs["timeout"] = timeout
        if context is not None:
            kwargs["context"] = context
        elif cafile is None and capath is None:
            kwargs["context"] = certifi_ctx
        try:
            return orig_urlopen(url, data=data, **kwargs)
        except Exception as exc:
            err_s = str(exc)
            if "SSL" in err_s or "CERTIFICATE" in err_s or "certificate" in err_s:
                kwargs["context"] = unverified_ctx
                return orig_urlopen(url, data=data, **kwargs)
            raise

    setattr(_safe_urlopen, "_ia_ssl_patched", True)
    urllib.request.urlopen = _safe_urlopen  # type: ignore[assignment]


def patch_fred_zero_key_fallback() -> None:
    """Allow upstream collectors to work with zero ``FRED_API_KEY`` via official ``fredgraph.csv``."""
    _, unverified_ctx = create_ssl_contexts()
    ua = "curl/8.5.0 InvestmentAgent/2.0"

    def _fetch_csv_rows(series_id: str, obs_start: str | None = None) -> list[tuple[str, float]]:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
        if obs_start:
            url += f"&cosd={obs_start}"
        try:
            from ia_desktop.net.transport import http_get_text

            ok, _code, body, _ms = http_get_text(url, timeout=20.0)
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

        orig_init = fredapi.Fred.__init__
        orig_get_series = fredapi.Fred.get_series

        if not getattr(orig_init, "_ia_patched", False):
            def _patched_init(self: Any, api_key: str | None = None, api_key_file: str | None = None) -> None:
                key = (api_key or os.environ.get("FRED_API_KEY") or "").strip()
                if key:
                    try:
                        orig_init(self, api_key=key, api_key_file=api_key_file)
                        return
                    except Exception:
                        pass
                self.api_key = ""

            def _patched_get_series(
                self: Any,
                series_id: str,
                observation_start: Any = None,
                observation_end: Any = None,
                **kwargs: Any,
            ) -> Any:
                obs_s = None
                if observation_start is not None:
                    obs_s = (
                        observation_start.strftime("%Y-%m-%d")
                        if hasattr(observation_start, "strftime")
                        else str(observation_start)[:10]
                    )
                if getattr(self, "api_key", ""):
                    try:
                        return orig_get_series(
                            self,
                            series_id,
                            observation_start=observation_start,
                            observation_end=observation_end,
                            **kwargs,
                        )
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

        orig_req_get = requests.get
        if not getattr(orig_req_get, "_ia_patched", False):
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
                            resp = orig_req_get(url, *args, **kwargs)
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
                return orig_req_get(url, *args, **kwargs)

            setattr(_patched_req_get, "_ia_patched", True)
            requests.get = _patched_req_get  # type: ignore[assignment]
    except Exception:
        pass


def redirect_stdio() -> None:
    """Force UTF-8 stdio and redirect null streams in windowed PyInstaller builds to ``app.log``."""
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
        log_dir = user_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(log_dir / "app.log", "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    except Exception:
        pass


def enable_windows_hidpi(app_user_model_id: str = "InvestmentAgent.MacroWorkbench.Desktop") -> None:
    """Enable per-monitor DPI awareness and taskbar AppUserModelID on Windows."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_user_model_id)  # type: ignore[attr-defined]
    except Exception:
        pass


def setup_import_paths() -> Path:
    """Ensure root and ``scripts/`` directories are on ``sys.path`` and ``PYTHONPATH``."""
    base = project_root_dir()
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


def patch_frozen_subprocess() -> None:
    """Rewrite ``[sys.executable, 'script.py', ...]`` calls inside PyInstaller builds to ``--mode`` flags."""
    if not getattr(sys, "frozen", False):
        return
    orig_run = subprocess.run
    if getattr(orig_run, "_ia_frozen_patched", False):
        return
    orig_popen_init = subprocess.Popen.__init__
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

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

    def _apply_defaults(kwargs: dict[str, Any]) -> None:
        if sys.platform == "win32":
            kwargs.setdefault("creationflags", no_win)
        if kwargs.get("text") or kwargs.get("universal_newlines"):
            kwargs.setdefault("encoding", "utf-8")
            kwargs.setdefault("errors", "replace")
        env = dict(kwargs.get("env") or os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs["env"] = env

    def _patched_run(*popenargs: Any, **kwargs: Any) -> Any:
        if popenargs:
            popenargs = (_rewrite_args(popenargs[0]), *popenargs[1:])
        elif "args" in kwargs:
            kwargs["args"] = _rewrite_args(kwargs["args"])
        _apply_defaults(kwargs)
        return orig_run(*popenargs, **kwargs)

    def _patched_popen_init(self: Any, args: Any, *popenargs: Any, **kwargs: Any) -> None:
        args = _rewrite_args(args)
        _apply_defaults(kwargs)
        orig_popen_init(self, args, *popenargs, **kwargs)

    setattr(_patched_run, "_ia_frozen_patched", True)
    subprocess.run = _patched_run  # type: ignore[assignment]
    subprocess.Popen.__init__ = _patched_popen_init  # type: ignore[method-assign]


def hydrate_saved_env_defaults() -> None:
    """Populate saved desktop data-source & LLM env vars into ``os.environ`` without overwriting caller env."""
    bypass = os.environ.get("IA_BYPASS_SYSTEM_PROXY") == "1"
    try:
        from ia_desktop.core.config import load_data_source_config

        load_data_source_config()
    except Exception:
        pass
    if bypass:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "YF_PROXY"):
            os.environ.pop(k, None)
    try:
        from ia_desktop.llm.presets import load_llm_config

        saved_llm = load_llm_config()
        if saved_llm:
            for env_k, cfg_k in (
                ("MODEL_PROVIDER", "provider"),
                ("MODEL_BASE_URL", "base_url"),
                ("MODEL_NAME", "model"),
                ("MODEL_API_KEY", "api_key"),
            ):
                val = str(saved_llm.get(cfg_k) or "").strip()
                if val and not os.environ.get(env_k):
                    os.environ[env_k] = val
    except Exception:
        pass


def install_runtime_patches() -> Path:
    """Install all desktop runtime compatibility guards and return the resolved base directory."""
    patch_pyarrow_compat()
    patch_proxy_bypass_compat()
    patch_ssl_compat()
    patch_fred_zero_key_fallback()
    redirect_stdio()
    enable_windows_hidpi()
    base = setup_import_paths()
    patch_frozen_subprocess()
    hydrate_saved_env_defaults()
    return base
