"""Typed lazy service bridge and subprocess/data helpers for desktop UI (replaces dynamic globals() hacks)."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from ia_desktop.core.paths import BASE_DIR, ROOT_DIR
from ia_desktop.core.storage import read_json_from_roots, read_jsonl_from_roots

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MODULE_CACHE: dict[str, ModuleType | None] = {}


def _import_optional(name: str) -> ModuleType | None:
    if name not in _MODULE_CACHE:
        try:
            _MODULE_CACHE[name] = importlib.import_module(name)
        except Exception:
            _MODULE_CACHE[name] = None
    return _MODULE_CACHE[name]


def get_workbench_data() -> ModuleType | None:
    return _import_optional("workbench_data")


def get_data_sources() -> ModuleType | None:
    return _import_optional("data_sources")


def get_llm_providers() -> ModuleType | None:
    return _import_optional("llm_providers")


def get_updater() -> ModuleType | None:
    return _import_optional("updater")


def get_app_version() -> str:
    upd = get_updater()
    if upd and getattr(upd, "APP_VERSION", None):
        return str(upd.APP_VERSION)
    from ia_desktop.update.version import APP_VERSION

    return str(APP_VERSION)


def py_cmd(script_rel: str, *args: str) -> list[str]:
    """Build a subprocess command invoking an upstream script in source or frozen EXE mode."""
    if getattr(sys, "frozen", False):
        if Path(script_rel).name == "ia_cli.py":
            return [sys.executable, "--mode", "cli", *args]
        return [sys.executable, "--mode", "script", script_rel, *args]
    cand = ROOT_DIR / script_rel
    if not cand.exists():
        cand = BASE_DIR / script_rel
    return [sys.executable, str(cand), *args]


def run_subprocess(
    cmd: list[str],
    cwd: Path | str | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    """Run a child script silently (``CREATE_NO_WINDOW`` on Windows) with UTF-8 output decoding."""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        cmd,
        cwd=str(cwd or ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=NO_WINDOW,
        env=env,
    )


def read_json(rel_path: str, default: Any = None) -> Any:
    """Read a JSON artifact searching ``BASE_DIR`` then ``ROOT_DIR``."""
    return read_json_from_roots(rel_path, (BASE_DIR, ROOT_DIR), default=default)


def read_jsonl(rel_path: str) -> list[dict[str, Any]]:
    """Read a JSONL artifact searching ``BASE_DIR`` then ``ROOT_DIR``."""
    return read_jsonl_from_roots(rel_path, (BASE_DIR, ROOT_DIR))
