"""Streaming, cancellable, proxy-aware subprocess executor with full process-tree cleanup."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ia_desktop.core.paths import engine_root_dir

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


@dataclass
class ProcessResult:
    """Result of a streaming subprocess execution."""

    returncode: int
    output: str
    elapsed_sec: float
    timed_out: bool = False
    cancelled: bool = False


def build_script_command(script_rel: str, *args: str, root: Path | None = None) -> list[str]:
    """Build a command invoking an upstream Python script in either source or frozen EXE mode."""
    if getattr(sys, "frozen", False):
        if Path(script_rel).name == "ia_cli.py":
            return [sys.executable, "--mode", "cli", *args]
        return [sys.executable, "--mode", "script", script_rel, *args]
    base = root or engine_root_dir()
    cand = base / script_rel
    if not cand.exists():
        cand = Path(script_rel)
    launcher_py = base / "launcher.py"
    if launcher_py.is_file():
        if Path(script_rel).name == "ia_cli.py":
            return [sys.executable, str(launcher_py), "--mode", "cli", *args]
        return [sys.executable, str(launcher_py), "--mode", "script", str(cand), *args]
    return [sys.executable, str(cand), *args]


def prepare_subprocess_env(
    *,
    base_env: dict[str, str] | None = None,
    domestic_only: bool = False,
) -> dict[str, str]:
    """Construct UTF-8, unbuffered child environment with verified working proxy or dead-proxy bypass."""
    from ia_desktop.net.transport import active_proxy_for_subprocesses

    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    if domestic_only:
        # Domestic Chinese data collectors (AkShare / EastMoney / Sina) should bypass overseas proxy
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env.pop(k, None)
        env["IA_BYPASS_SYSTEM_PROXY"] = "1"
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
        return env

    active_proxy, bypass_sys_proxy = active_proxy_for_subprocesses()
    if active_proxy and active_proxy.lower().startswith(("http://", "https://", "socks")):
        env["HTTP_PROXY"] = active_proxy
        env["HTTPS_PROXY"] = active_proxy
        env["YF_PROXY"] = active_proxy
        env.pop("IA_BYPASS_SYSTEM_PROXY", None)
        no_proxy_hosts = ["127.0.0.1", "localhost", "::1"]
        model_url = str(env.get("MODEL_BASE_URL") or "").strip()
        if model_url:
            try:
                import urllib.parse
                from ia_desktop.net.proxy import is_local_url

                if is_local_url(model_url):
                    mh = (urllib.parse.urlsplit(model_url).hostname or "").strip().lower()
                    if mh and mh not in no_proxy_hosts:
                        no_proxy_hosts.append(mh)
            except Exception:
                pass
        no_proxy_val = ",".join(no_proxy_hosts)
        env["NO_PROXY"] = no_proxy_val
        env["no_proxy"] = no_proxy_val
    elif bypass_sys_proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env.pop(k, None)
        env["IA_BYPASS_SYSTEM_PROXY"] = "1"
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    return env


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Force-terminate a subprocess and all of its child processes (zero Windows orphan EXEs)."""
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=8,
                check=False,
                creationflags=NO_WINDOW,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=2.0)
                return
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3.0)
    except Exception:
        pass


def run_streaming_process(
    cmd: list[str],
    *,
    cwd: Path | str | None = None,
    timeout: float = 300.0,
    env: dict[str, str] | None = None,
    domestic_only: bool = False,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ProcessResult:
    """Execute ``cmd`` with live line streaming, cooperative cancellation, timeout, and tree cleanup."""
    t0 = time.perf_counter()
    child_env = prepare_subprocess_env(base_env=env, domestic_only=domestic_only)
    popen_kwargs: dict[str, object] = {
        "cwd": str(cwd or engine_root_dir()),
        "env": child_env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[str] = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
    lines: list[str] = []

    def _reader() -> None:
        if proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                lines.append(line)
                if on_line is not None:
                    try:
                        on_line(line)
                    except Exception:
                        pass
        except Exception:
            pass

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    timed_out = False
    cancelled = False
    deadline = t0 + max(1.0, float(timeout))
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                terminate_process_tree(proc)
                break
            if time.perf_counter() > deadline:
                timed_out = True
                terminate_process_tree(proc)
                break
            time.sleep(0.12)
    finally:
        reader_thread.join(timeout=2.0)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass

    elapsed = round(time.perf_counter() - t0, 2)
    rc = proc.returncode if proc.returncode is not None else (-1 if cancelled else 124)
    if cancelled:
        rc = -1
    elif timed_out:
        rc = 124
    return ProcessResult(
        returncode=rc,
        output="\n".join(lines),
        elapsed_sec=elapsed,
        timed_out=timed_out,
        cancelled=cancelled,
    )
