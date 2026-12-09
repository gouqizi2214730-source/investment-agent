"""Single source of truth for runtime directories, resource lookup, and config/cache paths."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def project_root_dir() -> Path:
    """Return engine/bundle root directory (``_MEIPASS`` / ``_internal`` when frozen, repo root otherwise).

    Matches ``env_config.PROJECT_ROOT`` and upstream ``scripts/snapshot_builder.py`` ``ROOT_DIR``.
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent.parent


def app_base_dir() -> Path:
    """Return executable/workspace directory (install dir when frozen, repo root otherwise)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def user_data_dir() -> Path:
    """Return primary user data directory (``~/.investment_agent``)."""
    return Path.home() / ".investment_agent"


def llm_config_path() -> Path:
    """Return LLM configuration JSON path (respects ``INVESTMENT_AGENT_LLM_CONFIG`` override)."""
    custom = os.environ.get("INVESTMENT_AGENT_LLM_CONFIG", "").strip()
    if custom:
        return Path(custom)
    return Path.home() / ".investment-agent" / "llm_config.json"


BASE_DIR: Path = app_base_dir()
ROOT_DIR: Path = project_root_dir()
USER_DATA_DIR: Path = user_data_dir()
DATA_SOURCES_CONFIG_FILE: Path = USER_DATA_DIR / "data_sources_config.json"
CB_CACHE_FILE: Path = BASE_DIR / "data" / "central_banks_live.json"
USER_CB_CACHE_FILE: Path = USER_DATA_DIR / "central_banks_live.json"
DEFAULT_LLM_CONFIG_PATH: Path = Path.home() / ".investment-agent" / "llm_config.json"


def engine_root_dir() -> Path:
    """Return the upstream engine root where ``run_weekly.py``, ``scripts/``, ``config/``, and ``data/`` live."""
    if (ROOT_DIR / "scripts").is_dir():
        return ROOT_DIR
    return BASE_DIR


def engine_data_daily_dir(base_dir: Path | None = None) -> Path:
    """Return the ``data/daily`` directory consumed by upstream ``snapshot_builder.py`` and ``workbench_data.py``."""
    return (base_dir or engine_root_dir()) / "data" / "daily"


def weekly_output_dir(base_dir: Path | None = None) -> Path:
    """Return the ``output/weekly`` directory where ``report_generator.py`` writes weekly reports."""
    return (base_dir or engine_root_dir()) / "output" / "weekly"


def logs_dir(base_dir: Path | None = None) -> Path:
    """Return the ``logs`` directory where ``pipeline_run_YYYYMMDD.json`` ledgers are stored."""
    return (base_dir or engine_root_dir()) / "logs"


def unique_paths(*candidates: Path) -> list[Path]:
    """Deduplicate paths preserving order (handles ``ROOT_DIR == BASE_DIR`` in non-frozen mode)."""
    seen: set[str] = set()
    out: list[Path] = []
    for p in candidates:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def asset_path(name: str) -> Path:
    """Locate a desktop UI asset file across frozen and source layouts."""
    for base in (ROOT_DIR / "assets", BASE_DIR / "assets", project_root_dir() / "assets"):
        candidate = base / name
        if candidate.exists():
            return candidate
    return ROOT_DIR / "assets" / name


def metric_registry_path(base_dir: Path | None = None) -> Path:
    """Locate ``config/metric_registry.json`` across workspace and frozen ``_MEIPASS``."""
    base = base_dir or engine_root_dir()
    reg = base / "config" / "metric_registry.json"
    if not reg.is_file() and getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        reg = Path(sys._MEIPASS) / "config" / "metric_registry.json"
    return reg
