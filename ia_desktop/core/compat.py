"""Runtime compatibility patches for frozen Windows builds (pyarrow, fcntl, disk scripts, SSL/timeouts, proxy bypass, FRED zero-key, Tushare fast fallback, HiDPI, stdio, subprocess)."""
from __future__ import annotations

import ctypes
import errno
import importlib.abc
import importlib.util
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import types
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


def _build_windows_fcntl_module(msvcrt_mod: Any = None) -> types.ModuleType:
    """Construct a Windows-compatible ``fcntl`` shim backed by ``msvcrt.locking``."""
    mod = types.ModuleType("fcntl")
    lock_sh = 1
    lock_ex = 2
    lock_nb = 4
    lock_un = 8
    setattr(mod, "LOCK_SH", lock_sh)
    setattr(mod, "LOCK_EX", lock_ex)
    setattr(mod, "LOCK_NB", lock_nb)
    setattr(mod, "LOCK_UN", lock_un)
    guard = threading.RLock()

    def _resolve_msvcrt() -> Any:
        if msvcrt_mod is not None:
            return msvcrt_mod
        try:
            import msvcrt as _msvcrt  # type: ignore[import-not-found]
            return _msvcrt
        except Exception:
            return None

    def _flock(fd: Any, operation: int) -> None:
        fd_num = fd.fileno() if hasattr(fd, "fileno") else int(fd)
        ms = _resolve_msvcrt()
        if ms is None:
            return
        with guard:
            try:
                orig_pos: int | None = os.lseek(fd_num, 0, os.SEEK_CUR)
            except OSError:
                orig_pos = None
            try:
                try:
                    os.lseek(fd_num, 0, os.SEEK_SET)
                except OSError:
                    pass
                if operation & lock_un:
                    try:
                        ms.locking(fd_num, ms.LK_UNLCK, 1)
                    except OSError:
                        pass
                elif operation & lock_nb:
                    try:
                        ms.locking(fd_num, ms.LK_NBLCK, 1)
                    except OSError as exc:
                        raise BlockingIOError(errno.EAGAIN, str(exc)) from exc
                else:
                    deadline = time.monotonic() + 30.0
                    while True:
                        try:
                            ms.locking(fd_num, ms.LK_LOCK, 1)
                            break
                        except OSError as exc:
                            if getattr(exc, "errno", None) == errno.EDEADLK and time.monotonic() < deadline:
                                time.sleep(0.05)
                                continue
                            raise
            finally:
                if orig_pos is not None:
                    try:
                        os.lseek(fd_num, orig_pos, os.SEEK_SET)
                    except OSError:
                        pass

    def _lockf(fd: Any, cmd: int, length: int = 0, start: int = 0, whence: int = 0) -> None:
        del length, start, whence
        _flock(fd, cmd)

    setattr(mod, "flock", _flock)
    setattr(mod, "lockf", _lockf)
    setattr(mod, "_ia_windows_shim", True)
    return mod


def patch_fcntl_compat() -> None:
    """Provide a Windows ``fcntl`` shim when the Unix stdlib module is absent (needed by ``news_provenance.py``)."""
    if "fcntl" in sys.modules:
        return
    try:
        import fcntl as _fcntl  # noqa: F401
        return
    except ImportError:
        sys.modules["fcntl"] = _build_windows_fcntl_module()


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


def _rewrite_url_arg(url_or_req: Any) -> Any:
    try:
        from ia_desktop.sources.endpoints import rewrite_endpoint_url
    except Exception:
        return url_or_req
    if isinstance(url_or_req, str):
        return rewrite_endpoint_url(url_or_req)
    if isinstance(url_or_req, urllib.request.Request):
        orig = url_or_req.full_url
        rewritten = rewrite_endpoint_url(orig)
        if rewritten != orig:
            url_or_req.full_url = rewritten
    return url_or_req


FAST_EXCHANGE_TIMEOUT: float = 6.0


def _default_timeout_for_url(url_or_req: Any) -> float:
    raw = url_or_req.full_url if isinstance(url_or_req, urllib.request.Request) else str(url_or_req or "")
    low = raw.lower()
    if "szse.cn" in low or "sse.com.cn" in low:
        return FAST_EXCHANGE_TIMEOUT
    return DEFAULT_NETWORK_TIMEOUT


def patch_ssl_compat() -> None:
    """Ensure ``urllib.request.urlopen`` and ``requests.Session.request`` honor endpoint overrides, timeouts, and CA fallbacks."""
    if socket.getdefaulttimeout() is None:
        socket.setdefaulttimeout(DEFAULT_NETWORK_TIMEOUT)
    orig_urlopen = urllib.request.urlopen
    if not getattr(orig_urlopen, "_ia_ssl_patched", False):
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
            raw_url = url.full_url if isinstance(url, urllib.request.Request) else (url if isinstance(url, str) else "")
            if raw_url and "api.bundesbank.de/timeseries/rest/data/bbk01/" in raw_url.lower():
                from ia_desktop.sources.bundesbank_compat import open_legacy_bundesbank_url

                bbk_resp = open_legacy_bundesbank_url(raw_url)
                if bbk_resp is not None:
                    return bbk_resp
            url = _rewrite_url_arg(url)
            kwargs: dict[str, Any] = {}
            # Prevent infinite hangs when callers like feedparser.parse(url) omit timeout
            if timeout is ... or timeout is None:
                kwargs["timeout"] = _default_timeout_for_url(url)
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

    try:
        import requests

        orig_sess_req = requests.Session.request
        if not getattr(orig_sess_req, "_ia_timeout_patched", False):
            def _safe_session_request(self: Any, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
                url = _rewrite_url_arg(url)
                # urllib3 resets socket timeout to None when callers like akshare omit timeout
                if len(args) < 7 and kwargs.get("timeout") is None:
                    kwargs["timeout"] = _default_timeout_for_url(url)
                return orig_sess_req(self, method, url, *args, **kwargs)

            setattr(_safe_session_request, "_ia_timeout_patched", True)
            requests.Session.request = _safe_session_request  # type: ignore[method-assign]
    except Exception:
        pass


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
    """Force line-buffered UTF-8 stdio and redirect null streams in windowed PyInstaller builds to ``app.log``."""
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
            except Exception:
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


class _DiskScriptsFinder(importlib.abc.MetaPathFinder):
    """Load on-disk ``scripts/`` modules/packages ahead of PyInstaller's PYZ frozen copies.

    PyInstaller freezes modules transitively imported from ``scripts/`` with
    ``__file__ = <_MEIPASS>/<mod>.pyc``, causing ``dirname(dirname(__file__))``
    in upstream scripts (e.g. ``fact_engine.py``) to escape ``_internal`` to the
    install root and fail to find ``config/metric_registry.json``.
    """

    def __init__(self, scripts_dir: Path) -> None:
        self.scripts_dir = scripts_dir.resolve()

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        del path, target
        if not fullname or not self.scripts_dir.is_dir():
            return None
        parts = fullname.split(".")
        rel = Path(*parts)
        pkg_init = self.scripts_dir / rel / "__init__.py"
        if pkg_init.is_file():
            return importlib.util.spec_from_file_location(
                fullname,
                str(pkg_init),
                submodule_search_locations=[str(pkg_init.parent)],
            )
        mod_py = self.scripts_dir / rel.with_suffix(".py")
        if mod_py.is_file():
            return importlib.util.spec_from_file_location(fullname, str(mod_py))
        return None


def patch_frozen_scripts_loader(base: Path | None = None, *, force: bool = False) -> bool:
    """Install ``_DiskScriptsFinder`` before ``PyiFrozenImporter`` in frozen builds so ``scripts/`` keep true disk paths."""
    if not force and not getattr(sys, "frozen", False):
        return False
    roots: list[Path] = [base or project_root_dir()]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    installed = False
    for r in roots:
        sdir = (r / "scripts").resolve()
        if not sdir.is_dir():
            continue
        if any(isinstance(f, _DiskScriptsFinder) and f.scripts_dir == sdir for f in sys.meta_path):
            continue
        sys.meta_path.insert(0, _DiskScriptsFinder(sdir))
        installed = True
    return installed


_TUSHARE_AUTH_FAILED: bool = False
_TUSHARE_INDEX_DAILY_DISABLED: bool = False
_TUSHARE_AUTH_FAIL_MARKERS: tuple[str, ...] = (
    "您的token",
    "token不对",
    "token无效",
    "请设置tushare",
    "invalid token",
)
_TUSHARE_PERM_FAIL_MARKERS: tuple[str, ...] = (
    "每天最多访问",
    "没有接口访问权限",
    "频率超限",
    "次/小时",
    "每小时",
    "次/天",
    "每天最多",
)
_AKSHARE_ORIGINALS: dict[str, Any] = {}
_LPR_COLUMN_ALIASES: dict[str, str] = {
    "日期": "TRADE_DATE",
    "1年期LPR": "LPR1Y",
    "5年期以上LPR": "LPR5Y",
    "短期贷款利率": "RATE_1",
    "中长期贷款利率": "RATE_2",
}


def reset_tushare_circuit_breaker() -> None:
    """Reset in-process Tushare circuit breaker state (called after saving updated config)."""
    global _TUSHARE_AUTH_FAILED, _TUSHARE_INDEX_DAILY_DISABLED
    _TUSHARE_AUTH_FAILED = False
    _TUSHARE_INDEX_DAILY_DISABLED = False


def _tushare_explicitly_cleared() -> bool:
    """Return True when the user explicitly saved an empty ``TUSHARE_TOKEN`` in desktop config."""
    if os.environ.get("TUSHARE_TOKEN", "").strip():
        return False
    try:
        from ia_desktop.core import config as cfg_mod
        from ia_desktop.core.storage import read_json_file

        saved = read_json_file(cfg_mod.CONFIG_FILE, default=None)
        if isinstance(saved, dict) and "TUSHARE_TOKEN" in saved:
            return not str(saved.get("TUSHARE_TOKEN") or "").strip()
    except Exception:
        pass
    return False


def _has_tushare_credentials() -> bool:
    """Return True when a Tushare Pro token is configured in env or standard user credential files."""
    if os.environ.get("TUSHARE_TOKEN", "").strip():
        return True
    if _tushare_explicitly_cleared():
        return False
    try:
        home = Path.home()
        if (home / "tk.csv").is_file() or (home / ".tushare.yaml").is_file():
            return True
    except Exception:
        pass
    return False


def _should_skip_tushare_sleep() -> bool:
    return _TUSHARE_AUTH_FAILED or _TUSHARE_INDEX_DAILY_DISABLED or not _has_tushare_credentials()


def patch_tushare_no_token_sleep_bypass() -> None:
    """Skip pointless 61s Tushare ``_index_daily`` rate-limit sleeps when no valid token or quota exists."""
    orig_sleep = time.sleep
    if getattr(orig_sleep, "_ia_tushare_sleep_patched", False):
        return
    announced = False

    def _smart_sleep(secs: float) -> None:
        nonlocal announced
        if secs >= 10.0 and _should_skip_tushare_sleep():
            should_skip = False
            try:
                caller = sys._getframe(1)
                fn = caller.f_code.co_name
                fname = caller.f_code.co_filename or ""
                should_skip = fn == "_index_daily" and "china_market_collector" in fname
            except Exception:
                should_skip = False
            if should_skip:
                if not announced:
                    announced = True
                    reason_cn = (
                        "Tushare Token 无效或配额/频率已达上限"
                        if (_TUSHARE_AUTH_FAILED or _TUSHARE_INDEX_DAILY_DISABLED)
                        else "未配置 TUSHARE_TOKEN"
                    )
                    try:
                        print(
                            f"  [fast-fallback] {reason_cn}，自动跳过后续 61s Tushare 限流空等，直转同花顺/腾讯/东财多源容灾备源",
                            flush=True,
                        )
                    except Exception:
                        try:
                            print("  [fast-fallback] Tushare unavailable, skipping 61s Tushare sleep", flush=True)
                        except Exception:
                            pass
                return
        orig_sleep(secs)

    setattr(_smart_sleep, "_ia_tushare_sleep_patched", True)
    time.sleep = _smart_sleep


def _wrap_lpr_df_compat(fn: Any) -> Any:
    def _lpr_compat(*args: Any, **kwargs: Any) -> Any:
        df = fn(*args, **kwargs)
        if df is not None and hasattr(df, "columns"):
            try:
                cols = set(df.columns)
                for new_col, old_col in _LPR_COLUMN_ALIASES.items():
                    if new_col in cols and old_col not in cols:
                        df[old_col] = df[new_col]
            except Exception:
                pass
        return df

    setattr(_lpr_compat, "_ia_ak_wrapped", True)
    return _lpr_compat


def _wrap_cn_index_daily_router(em_fn: Any, *, target_name: str, cfg: dict[str, Any] | None = None) -> Any:
    """Route ``ak.stock_zh_index_daily_em`` through multi-provider 同花顺/腾讯/东财容灾路由."""

    def _routed_index_daily(*args: Any, **kwargs: Any) -> Any:
        symbol = str(kwargs.get("symbol") if "symbol" in kwargs else (args[0] if args else "")).strip()
        start_date = str(kwargs.get("start_date") if "start_date" in kwargs else (args[1] if len(args) > 1 else ""))
        end_date = str(kwargs.get("end_date") if "end_date" in kwargs else (args[2] if len(args) > 2 else ""))

        # If user explicitly edited AK_INDEX_DAILY_EM to a custom AkShare function, honor it first
        if target_name != "index_zh_daily_em" and callable(em_fn):
            try:
                res = em_fn(*args, **kwargs)
                if res is not None and (not hasattr(res, "__len__") or len(res) > 0):
                    return res
            except Exception:
                pass

        from ia_desktop.sources.cn_index_fallback import fetch_cn_index_daily

        extra = {k: v for k, v in kwargs.items() if k not in ("symbol", "start_date", "end_date")}
        return fetch_cn_index_daily(
            symbol=symbol,
            start_date=start_date,
            end_date=end_date,
            em_fn=em_fn,
            cfg=cfg,
            **extra,
        )

    setattr(_routed_index_daily, "_ia_ak_wrapped", True)
    return _routed_index_daily


def apply_akshare_compat(ak_mod: Any, cfg: dict[str, Any] | None = None) -> None:
    """Bind AkShare 1.20.x renamed functions, user-editable API overrides, and multi-source A-share failover onto ``akshare``."""
    from ia_desktop.sources.endpoints import get_akshare_function_map

    fn_map = get_akshare_function_map(cfg)
    mod_dict = getattr(ak_mod, "__dict__", {})
    for name in set(fn_map.keys()) | set(fn_map.values()):
        if name not in _AKSHARE_ORIGINALS and name in mod_dict:
            obj = mod_dict[name]
            if callable(obj) and not getattr(obj, "_ia_ak_wrapped", False):
                _AKSHARE_ORIGINALS[name] = obj

    for upstream_name, target_name in fn_map.items():
        target_fn = _AKSHARE_ORIGINALS.get(target_name)
        if target_fn is None:
            try:
                cand = getattr(ak_mod, target_name)
                if callable(cand) and not getattr(cand, "_ia_ak_wrapped", False):
                    _AKSHARE_ORIGINALS[target_name] = cand
                    target_fn = cand
            except Exception:
                target_fn = None
        if upstream_name == "stock_zh_index_daily_em":
            setattr(
                ak_mod,
                upstream_name,
                _wrap_cn_index_daily_router(target_fn, target_name=target_name, cfg=cfg),
            )
            continue
        if upstream_name in ("stock_margin_sse", "stock_margin_szse", "stock_hsgt_hist_em", "macro_china_lpr"):
            from ia_desktop.sources import cn_datacenter as cndc

            if upstream_name == "stock_margin_sse":
                setattr(ak_mod, upstream_name, cndc.wrap_margin_sse(target_fn, is_default=(target_name == "stock_margin_sse"), cfg=cfg))
                continue
            if upstream_name == "stock_margin_szse":
                setattr(ak_mod, upstream_name, cndc.wrap_margin_szse(target_fn, is_default=(target_name == "stock_margin_szse"), cfg=cfg))
                continue
            if upstream_name == "stock_hsgt_hist_em":
                setattr(ak_mod, upstream_name, cndc.wrap_southbound_em(target_fn, is_default=(target_name == "stock_hsgt_hist_em"), cfg=cfg))
                continue
            lpr_fallback = _wrap_lpr_df_compat(target_fn) if callable(target_fn) else None
            setattr(ak_mod, upstream_name, cndc.wrap_lpr_em(lpr_fallback, is_default=(target_name in ("interest_rate_lpr_em", "macro_china_lpr")), cfg=cfg))
            continue
        if target_fn is None:
            continue
        if upstream_name != target_name or upstream_name not in mod_dict:
            setattr(ak_mod, upstream_name, target_fn)
    try:
        from ia_desktop.sources.cn_macro import install_china_collector_hooks

        install_china_collector_hooks()
    except Exception:
        pass


def _reset_main_tushare_sleep_gate() -> None:
    """Prevent ``china_market_collector._index_daily`` from printing 61s wait lines when Tushare is disabled."""
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and hasattr(main_mod, "_index_daily_last_ts"):
        try:
            setattr(main_mod, "_index_daily_last_ts", 0.0)
        except Exception:
            pass


def _tushare_monthly_fallback(api_name: str, **kwargs: Any) -> Any:
    """EM ``datacenter-web`` CPI/PPI YoY & Danjuan index valuation fallback when Tushare is unavailable."""
    try:
        from ia_desktop.sources.cn_macro import tushare_monthly_fallback

        return tushare_monthly_fallback(api_name, **kwargs)
    except Exception:
        return None


class _DisabledTushareClient:
    """Fast-fail stub client used when the user explicitly cleared ``TUSHARE_TOKEN`` (blocks stale ``~/tk.csv``)."""

    def query(self, api_name: str, fields: str = "", **kwargs: Any) -> Any:
        del fields
        _reset_main_tushare_sleep_gate()
        fb = _tushare_monthly_fallback(api_name, **kwargs)
        if fb is not None:
            return fb
        raise RuntimeError(f"Tushare未配置（跳过 {api_name}，直转免费多源通道）")

    def __getattr__(self, api_name: str) -> Any:
        if api_name.startswith("_"):
            raise AttributeError(api_name)
        return lambda **kwargs: self.query(api_name, **kwargs)


def apply_tushare_compat(ts_mod: Any) -> None:
    """Wrap ``tushare.pro_api`` to trip the fast circuit breaker on permanent auth/token/hourly-or-daily-quota errors."""
    orig_pro_api = getattr(ts_mod, "pro_api", None)
    if not callable(orig_pro_api) or getattr(orig_pro_api, "_ia_ts_patched", False):
        return

    def _wrap_client(client: Any) -> Any:
        orig_query = getattr(client, "query", None)
        if not callable(orig_query) or getattr(orig_query, "_ia_ts_query_patched", False):
            return client

        def _guarded_query(api_name: str, fields: str = "", **kwargs: Any) -> Any:
            global _TUSHARE_AUTH_FAILED, _TUSHARE_INDEX_DAILY_DISABLED
            if _TUSHARE_AUTH_FAILED:
                _reset_main_tushare_sleep_gate()
                fb = _tushare_monthly_fallback(api_name, **kwargs)
                if fb is not None:
                    return fb
                raise RuntimeError("Tushare token 无效或已清空（已熔断，跳过重复请求直转同花顺/腾讯/东财源）")
            if _TUSHARE_INDEX_DAILY_DISABLED and api_name == "index_daily":
                _reset_main_tushare_sleep_gate()
                raise RuntimeError("Tushare index_daily 配额/频率已达上限（已熔断，直转同花顺/腾讯/东财源）")
            try:
                return orig_query(api_name, fields, **kwargs)
            except Exception as exc:
                msg = str(exc)
                low = msg.lower()
                if any(m in msg or m in low for m in _TUSHARE_AUTH_FAIL_MARKERS):
                    _TUSHARE_AUTH_FAILED = True
                    _reset_main_tushare_sleep_gate()
                elif api_name == "index_daily" and any(m in msg for m in _TUSHARE_PERM_FAIL_MARKERS):
                    _TUSHARE_INDEX_DAILY_DISABLED = True
                    _reset_main_tushare_sleep_gate()
                fb = _tushare_monthly_fallback(api_name, **kwargs) if _TUSHARE_AUTH_FAILED else None
                if fb is not None:
                    return fb
                raise

        setattr(_guarded_query, "_ia_ts_query_patched", True)
        try:
            client.query = _guarded_query
        except Exception:
            pass
        return client

    def _patched_pro_api(*args: Any, **kwargs: Any) -> Any:
        global _TUSHARE_AUTH_FAILED
        tok_arg = str((args[0] if args else kwargs.get("token", "")) or "").strip()
        if not tok_arg and _tushare_explicitly_cleared():
            _TUSHARE_AUTH_FAILED = True
            return _DisabledTushareClient()
        try:
            return _wrap_client(orig_pro_api(*args, **kwargs))
        except Exception as exc:
            msg = str(exc)
            if any(m in msg or m in msg.lower() for m in _TUSHARE_AUTH_FAIL_MARKERS):
                _TUSHARE_AUTH_FAILED = True
            raise

    setattr(_patched_pro_api, "_ia_ts_patched", True)
    ts_mod.pro_api = _patched_pro_api


class _LazyModulePatchFinder(importlib.abc.MetaPathFinder):
    """Apply post-import runtime compatibility hooks lazily when target third-party modules are imported."""

    def __init__(self, hooks: dict[str, Any]) -> None:
        self._hooks = hooks
        self._in_progress: set[str] = set()

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        del path, target
        if fullname not in self._hooks or fullname in self._in_progress:
            return None
        self._in_progress.add(fullname)
        try:
            spec = importlib.util.find_spec(fullname)
        finally:
            self._in_progress.discard(fullname)
        if spec is None or spec.loader is None:
            return None
        orig_loader = spec.loader
        hook = self._hooks[fullname]

        class _ProxyLoader:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def create_module(self, s: Any) -> Any:
                return self._inner.create_module(s) if hasattr(self._inner, "create_module") else None

            def exec_module(self, module: Any) -> None:
                self._inner.exec_module(module)
                try:
                    hook(module)
                except Exception:
                    pass

            def __getattr__(self, item: str) -> Any:
                return getattr(self._inner, item)

        spec.loader = _ProxyLoader(orig_loader)  # type: ignore[assignment]
        return spec


def apply_openai_compat(openai_mod: Any) -> None:
    """Wrap ``openai`` SDK ``Completions.create`` with adaptive context-window & param guard."""
    if openai_mod is None:
        return
    comp_cls = getattr(openai_mod, "Completions", None)
    if comp_cls is None:
        res_mod = getattr(openai_mod, "resources", None)
        chat_mod = getattr(res_mod, "chat", None)
        comp_mod = getattr(chat_mod, "completions", None)
        comp_cls = getattr(comp_mod, "Completions", None)
    if comp_cls is None:
        try:
            from openai.resources.chat.completions import Completions as _Completions  # type: ignore

            comp_cls = _Completions
        except Exception:
            return
    orig_create = getattr(comp_cls, "create", None)
    if not callable(orig_create) or getattr(orig_create, "_ia_ctx_patched", False):
        return

    def _patched_create(self: Any, *args: Any, **kwargs: Any) -> Any:
        from ia_desktop.llm.context_guard import run_openai_create_with_guard

        return run_openai_create_with_guard(orig_create, (self, *args), kwargs)

    setattr(_patched_create, "_ia_ctx_patched", True)
    try:
        comp_cls.create = _patched_create
    except Exception:
        pass


def _is_missing_price(val: Any) -> bool:
    if val is None:
        return True
    try:
        import pandas as pd  # type: ignore

        return bool(pd.isna(val))
    except Exception:
        pass
    try:
        return bool(val != val)
    except Exception:
        return False


def apply_yfinance_compat(yf_mod: Any) -> None:
    """Fix Yahoo Finance ``period='5d'`` empty futures bug (``ZQ=F``/``.CBT``) and strip trailing ``Close=NaN`` bars."""
    if yf_mod is None:
        return
    ticker_cls = getattr(yf_mod, "Ticker", None)
    orig_history = getattr(ticker_cls, "history", None) if ticker_cls is not None else None
    if not callable(orig_history) or getattr(orig_history, "_ia_yf_patched", False):
        return

    def _with_1mo_period(call_args: tuple[Any, ...], call_kwargs: dict[str, Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if "period" in call_kwargs or not call_args:
            return call_args, {**call_kwargs, "period": "1mo"}
        return ("1mo", *call_args[1:]), dict(call_kwargs)

    def _patched_history(self: Any, *args: Any, **kwargs: Any) -> Any:
        sym = str(getattr(self, "ticker", "") or "").strip()
        sym_up = sym.upper()
        req_period = kwargs.get("period") if "period" in kwargs else (args[0] if args else None)
        has_explicit_dates = kwargs.get("start") is not None or kwargs.get("end") is not None or len(args) >= 3
        slice_tail = 0
        call_args, call_kwargs = args, kwargs
        if not has_explicit_dates and req_period == "5d" and (sym_up.endswith("=F") or sym_up.endswith(".CBT")):
            call_args, call_kwargs = _with_1mo_period(args, kwargs)
            slice_tail = 5

        df = orig_history(self, *call_args, **call_kwargs)
        if (
            not slice_tail
            and not has_explicit_dates
            and req_period == "5d"
            and (df is None or (hasattr(df, "__len__") and len(df) == 0))
        ):
            r_args, r_kwargs = _with_1mo_period(args, kwargs)
            df = orig_history(self, *r_args, **r_kwargs)
            slice_tail = 5

        try:
            if df is not None and hasattr(df, "columns") and "Close" in df.columns and len(df) > 1:
                close_col = df["Close"]
                if _is_missing_price(close_col.iloc[-1]):
                    n = len(df)
                    trim_end = n - 1
                    while trim_end > 0 and _is_missing_price(close_col.iloc[trim_end - 1]):
                        trim_end -= 1
                    if 0 < trim_end < n:
                        df = df.iloc[:trim_end].copy()
                        if sym:
                            print(
                                f"  [yf-compat] {sym}: 剔除末尾 {n - trim_end} 根 Close=NaN 占位空行（保留最近有效收盘）",
                                flush=True,
                            )
            if slice_tail and df is not None and hasattr(df, "iloc") and len(df) > slice_tail:
                df = df.iloc[-slice_tail:].copy()
        except Exception:
            pass
        return df

    setattr(_patched_history, "_ia_yf_patched", True)
    try:
        ticker_cls.history = _patched_history
    except Exception:
        pass


def _apply_data_validator_compat(mod: Any) -> None:
    from ia_desktop.core.validator_compat import apply_data_validator_compat

    apply_data_validator_compat(mod)


def _is_unedited_technical_notes_template(content: str) -> bool:
    """Return True when ``technical_notes.md`` is still the unedited upstream template with stale 2026-03 SPX=6540 sample."""
    text = content or ""
    if not text.strip():
        return True
    unfilled = text.count("[你填写]") + text.count("[你的判断]")
    if unfilled >= 15 and ("最后更新：2026-03-27" in text or "6540 附近" in text):
        return True
    return False


def _apply_report_generator_tech_notes_compat(main_mod: Any) -> None:
    orig_load = getattr(main_mod, "load_technical_notes", None)
    if not callable(orig_load) or getattr(orig_load, "_ia_tech_notes_patched", False):
        return

    def _patched_load_technical_notes() -> str:
        from ia_desktop.core.paths import USER_DATA_DIR

        user_notes = USER_DATA_DIR / "technical_notes.md"
        if user_notes.is_file():
            try:
                content = user_notes.read_text(encoding="utf-8", errors="replace")
                if content.strip() and not _is_unedited_technical_notes_template(content):
                    if len(content) > 2000:
                        content = content[:2000] + "\n... [技术面笔记已截断]"
                    print(f"✅ 已加载用户技术面笔记(升级不覆盖): {user_notes} ({len(content)} 字符)", flush=True)
                    return content
            except OSError:
                pass

        cfg_dir = getattr(main_mod, "CONFIG_DIR", None)
        if cfg_dir:
            tpl_path = Path(str(cfg_dir)) / "technical_notes.md"
            if tpl_path.is_file():
                try:
                    raw = tpl_path.read_text(encoding="utf-8", errors="replace")
                    if _is_unedited_technical_notes_template(raw):
                        print(
                            "ℹ️ [tech-notes] 检测到默认技术面模板尚未填写（含 2026-03 过时标普示例 6540），"
                            f"已自动跳过以免污染当期周报（如需补充技术面，可新建 {user_notes}，升级不覆盖）",
                            flush=True,
                        )
                        return ""
                except OSError:
                    pass
        return orig_load()

    setattr(_patched_load_technical_notes, "_ia_tech_notes_patched", True)
    try:
        main_mod.load_technical_notes = _patched_load_technical_notes
    except Exception:
        pass


def _apply_research_provenance_compat(rp_mod: Any) -> None:
    orig_write_meta = getattr(rp_mod, "write_meta", None)
    if callable(orig_write_meta) and not getattr(orig_write_meta, "_ia_dv_main_patched", False):
        def _patched_write_meta(*args: Any, **kwargs: Any) -> Any:
            res = orig_write_meta(*args, **kwargs)
            main_mod = sys.modules.get("__main__")
            if main_mod is not None and "data_validator" in str(getattr(main_mod, "__file__", "")):
                try:
                    _apply_data_validator_compat(main_mod)
                except Exception:
                    pass
            return res

        setattr(_patched_write_meta, "_ia_dv_main_patched", True)
        try:
            rp_mod.write_meta = _patched_write_meta
        except Exception:
            pass

    orig_select_snap = getattr(rp_mod, "select_snapshot", None)
    if callable(orig_select_snap) and not getattr(orig_select_snap, "_ia_rg_notes_patched", False):
        def _patched_select_snapshot(*args: Any, **kwargs: Any) -> Any:
            main_mod = sys.modules.get("__main__")
            if main_mod is not None and "report_generator" in str(getattr(main_mod, "__file__", "")):
                try:
                    _apply_report_generator_tech_notes_compat(main_mod)
                except Exception:
                    pass
            return orig_select_snap(*args, **kwargs)

        setattr(_patched_select_snapshot, "_ia_rg_notes_patched", True)
        try:
            rp_mod.select_snapshot = _patched_select_snapshot
        except Exception:
            pass


def _apply_jp_market_collector_compat(main_mod: Any) -> None:
    """Wrap ``jp_market_collector.save_daily`` to enrich ``JP_CPI_TOKYO_YOY`` from official ``stat.go.jp`` CSV."""
    orig_save = getattr(main_mod, "save_daily", None)
    if not callable(orig_save) or getattr(orig_save, "_ia_jp_cpi_patched", False):
        return

    def _patched_save_daily(data_dir: Any, payload: Any) -> Any:
        try:
            from ia_desktop.sources.jp_cpi import enrich_jp_market_payload

            if isinstance(payload, dict) and enrich_jp_market_payload(payload):
                item = (payload.get("inflation") or {}).get("JP_CPI_TOKYO_YOY") or {}
                prev_s = f", 前月 {item['prev_value']}%" if item.get("prev_value") is not None else ""
                print(
                    f"[jp_market_collector] ✅ [stat.go.jp] 已补齐东京都区部CPI同比 "
                    f"JP_CPI_TOKYO_YOY={item.get('value')}% (观测期 {item.get('date')}{prev_s})",
                    flush=True,
                )
        except Exception as exc:
            print(
                f"[jp_market_collector] ℹ️ [stat.go.jp] 东京CPI官方CSV拉取失败({type(exc).__name__})，维持如实缺席",
                flush=True,
            )
        return orig_save(data_dir, payload)

    setattr(_patched_save_daily, "_ia_jp_cpi_patched", True)
    try:
        main_mod.save_daily = _patched_save_daily
    except Exception:
        pass


def _apply_japan_rate_collector_compat(jrc_mod: Any) -> None:
    """When ``jp_market_collector`` imports ``japan_rate_collector``, wire its ``save_daily`` Tokyo CPI enrichment."""
    orig_http_get = getattr(jrc_mod, "_http_get", None)
    if callable(orig_http_get) and not getattr(orig_http_get, "_ia_jp_main_hooked", False):
        def _hooked_http_get(*args: Any, **kwargs: Any) -> Any:
            main_mod = sys.modules.get("__main__")
            if main_mod is not None and "jp_market_collector" in str(getattr(main_mod, "__file__", "")):
                try:
                    _apply_jp_market_collector_compat(main_mod)
                except Exception:
                    pass
            return orig_http_get(*args, **kwargs)

        setattr(_hooked_http_get, "_ia_jp_main_hooked", True)
        try:
            jrc_mod._http_get = _hooked_http_get
        except Exception:
            pass


def patch_akshare_and_tushare_compat() -> None:
    """Install lazy post-import hooks for ``akshare``, ``tushare``, ``openai``, ``yfinance``, ``data_validator``, and JP/RG compat."""
    hooks = {
        "akshare": apply_akshare_compat,
        "tushare": apply_tushare_compat,
        "openai": apply_openai_compat,
        "openai.resources.chat.completions.completions": apply_openai_compat,
        "yfinance": apply_yfinance_compat,
        "data_validator": _apply_data_validator_compat,
        "research_provenance": _apply_research_provenance_compat,
        "japan_rate_collector": _apply_japan_rate_collector_compat,
    }
    for mod_name, hook in hooks.items():
        if mod_name in sys.modules:
            try:
                hook(sys.modules[mod_name])
            except Exception:
                pass
    if not any(isinstance(f, _LazyModulePatchFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _LazyModulePatchFinder(hooks))
    try:
        from ia_desktop.core.config import register_config_saved_hook

        def _on_cfg_saved() -> None:
            reset_tushare_circuit_breaker()
            try:
                from ia_desktop.sources.cn_index_fallback import reset_cn_index_fallback_state

                reset_cn_index_fallback_state()
            except Exception:
                pass
            try:
                from ia_desktop.sources.cn_datacenter import reset_cn_datacenter_state

                reset_cn_datacenter_state()
            except Exception:
                pass
            if "akshare" in sys.modules:
                try:
                    apply_akshare_compat(sys.modules["akshare"])
                except Exception:
                    pass

        register_config_saved_hook(_on_cfg_saved)
    except Exception:
        pass


def patch_frozen_subprocess() -> None:
    """Rewrite ``[sys.executable, 'script.py', ...]`` calls inside PyInstaller builds to ``--mode`` flags and rewrite custom curl URLs."""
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
            if os.path.basename(first).lower() in ("curl", "curl.exe"):
                try:
                    from ia_desktop.sources.endpoints import rewrite_endpoint_url

                    return [
                        rewrite_endpoint_url(a) if isinstance(a, str) and a.startswith(("http://", "https://")) else a
                        for a in cmd_args
                    ]
                except Exception:
                    pass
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
                ("MODEL_REASONING_EFFORT", "reasoning_effort"),
            ):
                val = str(saved_llm.get(cfg_k) or "").strip()
                if val and not os.environ.get(env_k):
                    os.environ[env_k] = val
    except Exception:
        pass


def install_runtime_patches() -> Path:
    """Install all desktop runtime compatibility guards and return the resolved base directory."""
    patch_pyarrow_compat()
    patch_fcntl_compat()
    patch_proxy_bypass_compat()
    patch_ssl_compat()
    patch_fred_zero_key_fallback()
    patch_tushare_no_token_sleep_bypass()
    redirect_stdio()
    enable_windows_hidpi()
    base = setup_import_paths()
    patch_frozen_scripts_loader(base)
    patch_akshare_and_tushare_compat()
    patch_frozen_subprocess()
    hydrate_saved_env_defaults()
    return base
