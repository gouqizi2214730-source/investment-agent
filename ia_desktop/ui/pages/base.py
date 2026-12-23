"""Typed context contract passed from InvestmentAgentWindow to every page widget."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class AppContext:
    """Explicit callbacks & shared handles decoupling pages from the main window shell."""

    app_version: str
    signals: Any
    run_bg: Callable[..., str]
    cancel_all_tasks: Callable[[], int]
    set_status: Callable[[str, str], None]
    navigate_to: Callable[[int], None]
    refresh_macro: Callable[[], None]
    start_weekly_pipeline: Callable[..., None]
    collect_llm_cfg: Callable[[], dict[str, Any]]
    toggle_auto_update_timer: Callable[[bool], None]
    notify_tray: Callable[[str, str, int], None]
    run_metric_inquiry: Callable[..., None] | None = None

    def new_cancel_event(self) -> threading.Event:
        return threading.Event()
