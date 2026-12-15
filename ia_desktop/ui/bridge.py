"""Typed lazy service bridge, proxy-aware subprocess helpers, and CLI envelope formatter for desktop UI."""
from __future__ import annotations

import importlib
import json
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from ia_desktop.core.paths import BASE_DIR, ROOT_DIR, engine_root_dir
from ia_desktop.core.process import (
    ProcessResult,
    build_script_command,
    run_streaming_process,
)
from ia_desktop.core.storage import read_json_from_roots, read_jsonl_from_roots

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
    return build_script_command(script_rel, *args, root=engine_root_dir())


def run_subprocess(
    cmd: list[str],
    cwd: Path | str | None = None,
    timeout: float = 300.0,
    *,
    domestic_only: bool = False,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ProcessResult:
    """Run a child script silently with proxy env injection, live streaming, and process-tree cleanup."""
    return run_streaming_process(
        cmd,
        cwd=cwd or engine_root_dir(),
        timeout=timeout,
        domestic_only=domestic_only,
        on_line=on_line,
        cancel_event=cancel_event,
    )


def format_cli_output(raw_text: str) -> str:
    """Pretty-format ``ia_cli.py`` JSON envelope output into readable text while keeping all details."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return text
    try:
        obj = json.loads(text[start : end + 1])
    except Exception:
        return text
    if not isinstance(obj, dict) or "capability" not in obj:
        return text

    prefix = text[:start].strip()
    lines: list[str] = []
    if prefix:
        lines.append(prefix)
    cap = obj.get("capability", "")
    ok = obj.get("ok", False)
    lines.append(f"{'✅' if ok else '⚠️'} [{cap}] 执行状态: {'成功' if ok else '未就绪/失败'}")
    if obj.get("error"):
        err = obj["error"]
        if isinstance(err, dict):
            lines.append(f"❌ 错误: {err.get('message') or err.get('code') or err}")
            if err.get("hint"):
                lines.append(f"💡 建议: {err['hint']}")
        else:
            lines.append(f"❌ 错误: {err}")
    warnings = obj.get("warnings") or []
    if warnings:
        lines.append("⚠️ 提示/降级:")
        for w in warnings[:10]:
            lines.append(f"  - {w}")
    snap = obj.get("snapshot")
    if isinstance(snap, dict) and snap:
        lines.append(
            f"📅 快照: {snap.get('target_date') or snap.get('snapshot_id', '—')} | Gate A: {snap.get('gate_a', '—')}"
        )
    lines.append("")
    lines.append(json.dumps(obj.get("data", obj), ensure_ascii=False, indent=2))
    return "\n".join(lines)


def parse_endpoint_test_result(res: Any, err: str | None) -> tuple[bool, str]:
    """Decode a ``TaskRunner`` (``Signal(str, str)``) payload returned by ``test_single_endpoint``."""
    if err:
        return False, str(err)
    parsed: Any = res
    if isinstance(res, str):
        try:
            parsed = json.loads(res)
        except Exception:
            parsed = res
    if isinstance(parsed, dict):
        ok = bool(parsed.get("ok"))
        return ok, str(parsed.get("message") or ("OK" if ok else "失败"))
    return False, str(res)


def read_json(rel_path: str, default: Any = None) -> Any:
    """Read a JSON artifact searching ``engine_root_dir()``, ``BASE_DIR``, and ``ROOT_DIR``."""
    return read_json_from_roots(rel_path, (engine_root_dir(), BASE_DIR, ROOT_DIR), default=default)


def read_jsonl(rel_path: str) -> list[dict[str, Any]]:
    """Read a JSONL artifact searching ``engine_root_dir()``, ``BASE_DIR``, and ``ROOT_DIR``."""
    return read_jsonl_from_roots(rel_path, (engine_root_dir(), BASE_DIR, ROOT_DIR))
