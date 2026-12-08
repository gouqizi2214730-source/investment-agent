#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Investment Agent 全球宏观投研工作台 — compatibility entrypoint delegating to ``ia_desktop.ui``."""
from __future__ import annotations

import sys

from ia_desktop.ui.bridge import get_app_version
from ia_desktop.ui.main_window import InvestmentAgentWindow, WorkerSignals, launch_gui, main
from ia_desktop.ui.theme import DARK_QSS, generate_icon, load_app_icon as _load_app_icon, resolve_icon_path as _resolve_icon_path
from ia_desktop.ui.widgets import TrendChartWidget, make_kpi_card as _make_kpi_card, make_table as _make_table

APP_VERSION = get_app_version()

__all__ = [
    "APP_VERSION",
    "DARK_QSS",
    "InvestmentAgentWindow",
    "TrendChartWidget",
    "WorkerSignals",
    "generate_icon",
    "launch_gui",
    "main",
]

if __name__ == "__main__":
    sys.exit(main())
