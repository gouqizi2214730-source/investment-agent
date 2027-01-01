"""Atomic file persistence and safe JSON/JSONL/.env IO utilities."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to ``path`` using a same-directory temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> None:
    """Atomically serialize ``data`` as UTF-8 JSON to ``path``."""
    payload = json.dumps(data, ensure_ascii=False, indent=indent)
    atomic_write_text(path, payload, encoding="utf-8")


def read_json_file(path: Path, default: Any = None) -> Any:
    """Read and parse a JSON file, returning ``default`` (or ``{}``) on missing/corrupt file."""
    fallback = {} if default is None else default
    if not path.is_file():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def read_json_from_roots(rel_path: str, roots: tuple[Path, ...], default: Any = None) -> Any:
    """Search ``roots`` in order and return the first readable JSON file at ``rel_path``."""
    for base in roots:
        candidate = base / rel_path
        if candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                continue
    return {} if default is None else default


def read_jsonl_from_roots(rel_path: str, roots: tuple[Path, ...]) -> list[dict[str, Any]]:
    """Search ``roots`` in order and parse the first readable JSONL file at ``rel_path``."""
    for base in roots:
        candidate = base / rel_path
        if candidate.is_file():
            rows: list[dict[str, Any]] = []
            try:
                for raw_line in candidate.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if line:
                        rows.append(json.loads(line))
                return rows
            except Exception:
                continue
    return []


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv file into a ``{key: value}`` dictionary (ignoring comments and blank lines)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                out[k] = v
    except Exception:
        return out
    return out


def write_env_file(path: Path, values: dict[str, Any]) -> None:
    """Atomically write non-empty scalar values as ``KEY=VALUE`` lines to a dotenv file."""
    lines: list[str] = []
    for k, v in values.items():
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            cleaned = str(v).replace("\r", "").replace("\n", "").strip()
            if cleaned:
                lines.append(f"{k}={cleaned}")
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
