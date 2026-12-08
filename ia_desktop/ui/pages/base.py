"""Typed context contract passed from InvestmentAgentWindow to every page widget."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class AppContext:
    """Explicit callbacks & shared handles decoupling pages from the main window shell."""

    app_version: str
    signals: Any
    run_bg: Callable[[str, Callable[[], Any], Callable[[str, str | None], Any]], str]
    set_status: Callable[[str, str], None]
    refresh_macro: Callable[[], None]
    collect_llm_cfg: Callable[[], dict[str, Any]]
    toggle_auto_update_timer: Callable[[bool], None]
    notify_tray: Callable[[str, str, int], None]
