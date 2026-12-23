"""Slim main application shell composing the 7 modular desktop pages, TaskRunner, tray, and scheduler."""
from __future__ import annotations

import ctypes
import os
import sys
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.core.compat import enable_windows_hidpi
from ia_desktop.core.paths import asset_path
from ia_desktop.ui.bridge import get_app_version
from ia_desktop.ui.pages.analysis_page import AnalysisPage
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.pages.macro_page import MacroPage
from ia_desktop.ui.pages.qb_page import QbPage
from ia_desktop.ui.pages.settings_page import SettingsPage
from ia_desktop.ui.pages.sources_page import SourcesPage
from ia_desktop.ui.pages.transmission_page import TransmissionPage
from ia_desktop.ui.pages.views_page import ViewsPage
from ia_desktop.ui.tasks import build_qt_task_classes
from ia_desktop.ui.theme import DARK_QSS, load_app_icon, resolve_icon_path

WorkerSignals, TaskRunner = build_qt_task_classes()

NAV_ITEMS: tuple[str, ...] = (
    "🌍 全球宏观全景",
    "🚀 15步周报与投研分析",
    "🕸️ 全球金融传导地图",
    "🏛️ 机构观点与交叉验证",
    "📜 独立研究与专题档案",
    "🔌 数据来源接口中心",
    "🤖 模型 API 与版本更新",
)


class InvestmentAgentWindow(QMainWindow):
    """全球宏观投研工作台主窗口 (薄壳编排器)"""

    def __init__(self) -> None:
        super().__init__()
        self.app_version = get_app_version()
        self.setWindowTitle(f"Investment Agent v{self.app_version} — 全球宏观投研工作台")
        self.setWindowIcon(load_app_icon())
        self.resize(1440, 900)

        self.signals = WorkerSignals()
        self.status_badge = QLabel("● 就绪")
        self.status_badge.setStyleSheet("color: #10B981; font-size: 12px; padding: 6px; background: transparent;")
        self.btn_global_stop = QPushButton("⏹ 停止运行中任务")
        self.btn_global_stop.setObjectName("DangerBtn")
        self.btn_global_stop.setVisible(False)
        self.task_runner = TaskRunner(
            self.signals,
            self._set_status,
            on_active_changed=self._on_active_tasks_changed,
        )
        self.btn_global_stop.clicked.connect(self._cancel_all_tasks)
        self._loaded_tabs: set[int] = set()
        self.tray_icon: QSystemTrayIcon | None = None
        self._force_quit = False

        ctx = AppContext(
            app_version=self.app_version,
            signals=self.signals,
            run_bg=self.task_runner.submit,
            cancel_all_tasks=self._cancel_all_tasks,
            set_status=self._set_status,
            navigate_to=self._navigate_to,
            refresh_macro=lambda: self.macro_page.load_data(),
            start_weekly_pipeline=self._start_weekly_pipeline,
            collect_llm_cfg=lambda: self.settings_page.collect_llm_cfg(),
            toggle_auto_update_timer=self._toggle_auto_update_timer,
            notify_tray=self._notify_tray,
            run_metric_inquiry=self._run_metric_inquiry,
        )
        self._last_sched_fire_key = ""

        central = QWidget()
        self.setCentralWidget(central)
        root_lay = QHBoxLayout(central)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        root_lay.addWidget(self._build_sidebar())

        self.stack = QStackedWidget()
        root_lay.addWidget(self.stack, 1)

        self.macro_page = MacroPage(ctx)
        self.analysis_page = AnalysisPage(ctx)
        self.transmission_page = TransmissionPage(ctx)
        self.views_page = ViewsPage(ctx)
        self.qb_page = QbPage(ctx)
        self.sources_page = SourcesPage(ctx)
        self.settings_page = SettingsPage(ctx)

        for page in (
            self.macro_page,
            self.analysis_page,
            self.transmission_page,
            self.views_page,
            self.qb_page,
            self.sources_page,
            self.settings_page,
        ):
            self.stack.addWidget(page)

        self.signals.chunk_signal.connect(self.analysis_page.append_ai_chunk)
        self.signals.progress_signal.connect(self.sources_page.on_progress)
        self.signals.source_log_signal.connect(self.sources_page.append_log)
        self.signals.update_signal.connect(self.settings_page.on_startup_update_checked)
        self.signals.pipeline_log_signal.connect(self.analysis_page.append_pipeline_log)
        self.signals.pipeline_step_signal.connect(self.analysis_page.on_pipeline_step_update)
        self.signals.pipeline_progress_signal.connect(self.analysis_page.on_pipeline_progress)

        self.nav_list.currentRowChanged.connect(self._on_tab_changed)
        QTimer.singleShot(120, self._initial_load)
        QTimer.singleShot(5000, self.settings_page.check_updates_silently)
        self._init_tray_and_scheduler()

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(250)
        sb_lay = QVBoxLayout(sidebar)
        sb_lay.setContentsMargins(12, 16, 12, 12)
        sb_lay.setSpacing(10)

        logo_row = QHBoxLayout()
        logo_lbl = QLabel()
        png_p = asset_path("icon.png")
        if png_p.exists():
            pix = QPixmap(str(png_p)).scaled(
                36, 36, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            logo_lbl.setPixmap(pix)
        logo_lbl.setStyleSheet("background: transparent;")
        title_box = QVBoxLayout()
        t_lbl = QLabel("Investment Agent")
        t_lbl.setStyleSheet("color: #F8FAFC; font-size: 15px; font-weight: bold; background: transparent;")
        v_lbl = QLabel(f"v{self.app_version} • Qt6 Terminal")
        v_lbl.setStyleSheet("color: #10B981; font-size: 11px; background: transparent;")
        title_box.addWidget(t_lbl)
        title_box.addWidget(v_lbl)
        logo_row.addWidget(logo_lbl)
        logo_row.addLayout(title_box)
        sb_lay.addLayout(logo_row)

        self.nav_list = QListWidget()
        self.nav_list.setObjectName("NavList")
        for item in NAV_ITEMS:
            self.nav_list.addItem(QListWidgetItem(item))
        self.nav_list.setCurrentRow(0)
        sb_lay.addWidget(self.nav_list, 1)
        sb_lay.addWidget(self.btn_global_stop)
        sb_lay.addWidget(self.status_badge)
        return sidebar

    def _on_active_tasks_changed(self, count: int) -> None:
        self.btn_global_stop.setVisible(count > 0)
        if count > 0:
            self.btn_global_stop.setText(f"⏹ 停止运行中任务 ({count})")

    def _cancel_all_tasks(self) -> int:
        return self.task_runner.cancel_all()

    def _navigate_to(self, idx: int) -> None:
        if 0 <= idx < self.nav_list.count():
            self.nav_list.setCurrentRow(idx)

    def _start_weekly_pipeline(
        self,
        mode: str | None = None,
        generate_report: bool | None = None,
        skip_fresh_today: bool | None = None,
    ) -> None:
        self._navigate_to(1)
        self.analysis_page.start_weekly_pipeline(
            mode=mode,
            generate_report=generate_report,
            skip_fresh_today=skip_fresh_today,
        )

    def _run_metric_inquiry(self, metric_id: str, metric_name: str = "", action: str = "research") -> None:
        self._navigate_to(1)
        self.analysis_page.run_metric_inquiry(metric_id, metric_name=metric_name, action=action)

    def _set_status(self, text: str, color: str = "#10B981") -> None:
        self.status_badge.setText(text)
        self.status_badge.setStyleSheet(f"color: {color}; font-size: 12px; padding: 6px; background: transparent;")

    def _notify_tray(self, title: str, message: str, duration_ms: int = 3000) -> None:
        if self.tray_icon is not None:
            self.tray_icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, duration_ms)

    def _on_tab_changed(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        if idx not in self._loaded_tabs:
            self._loaded_tabs.add(idx)
            loaders = {
                0: self.macro_page.load_data,
                1: self.analysis_page.refresh_weekly_reports,
                2: self.transmission_page.load_data,
                3: self.views_page.load_data,
                4: self.qb_page.load_data,
                5: self.sources_page.load_data,
                6: self.settings_page.refresh_local_api_status,
            }
            fn = loaders.get(idx)
            if fn is not None:
                QTimer.singleShot(20, fn)

    def _initial_load(self) -> None:
        self._loaded_tabs.add(0)
        self.macro_page.load_data()
        self.settings_page.refresh_local_api_status()

    def _init_tray_and_scheduler(self) -> None:
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon = QSystemTrayIcon(self)
            icon = self.windowIcon()
            if icon.isNull():
                icon = self.style().standardIcon(self.style().StandardPixmap.SP_ComputerIcon)
            self.tray_icon.setIcon(icon)
            self.tray_icon.setToolTip(f"Investment Agent v{self.app_version}")
            tray_menu = QMenu(self)
            act_show = QAction("显示主窗口", self)
            act_show.triggered.connect(self._show_from_tray)
            act_pipe = QAction("🚀 运行 15 步周报管线", self)
            act_pipe.triggered.connect(lambda: (self._show_from_tray(), self._start_weekly_pipeline(mode="parallel")))
            act_resume = QAction("⚡ 补跑缺失步并生成周报", self)
            act_resume.triggered.connect(
                lambda: (self._show_from_tray(), self._start_weekly_pipeline(mode="parallel", generate_report=True, skip_fresh_today=True))
            )
            act_update = QAction("🔄 立即增量更新数据", self)
            act_update.triggered.connect(self.sources_page.run_macro_update_with_progress)
            act_quit = QAction("退出程序", self)
            act_quit.triggered.connect(self._quit_from_tray)
            tray_menu.addAction(act_show)
            tray_menu.addAction(act_pipe)
            tray_menu.addAction(act_resume)
            tray_menu.addAction(act_update)
            tray_menu.addSeparator()
            tray_menu.addAction(act_quit)
            self.tray_icon.setContextMenu(tray_menu)
            self.tray_icon.activated.connect(
                lambda r: self._show_from_tray() if r == QSystemTrayIcon.ActivationReason.DoubleClick else None
            )
            self.tray_icon.show()

        self.update_timer = QTimer(self)
        self.update_timer.setInterval(30 * 60 * 1000)
        self.update_timer.timeout.connect(self.sources_page.run_macro_update_with_progress)
        if self.settings_page.chk_auto_update.isChecked():
            self.update_timer.start()

        self.schedule_timer = QTimer(self)
        self.schedule_timer.setInterval(45 * 1000)
        self.schedule_timer.timeout.connect(self._check_scheduled_pipeline)
        self.schedule_timer.start()

    def _check_scheduled_pipeline(self) -> None:
        from datetime import datetime
        from ia_desktop.notify.webhook import load_notify_config, should_fire_schedule

        try:
            ncfg = load_notify_config()
            fire, fkey = should_fire_schedule(ncfg, datetime.now(), self._last_sched_fire_key)
            if fire:
                self._last_sched_fire_key = fkey
                self._notify_tray("Investment Agent 定时跑批", "已到达设定时间，正在后台启动 15 步研究管线与周报生成...", 4000)
                self.analysis_page.start_weekly_pipeline(mode="parallel", generate_report=True, skip_fresh_today=False)
        except Exception:
            pass

    def _toggle_auto_update_timer(self, enabled: bool) -> None:
        if hasattr(self, "update_timer"):
            if enabled:
                self.update_timer.start()
            else:
                self.update_timer.stop()

    def _show_from_tray(self) -> None:
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def _quit_from_tray(self) -> None:
        self._force_quit = True
        self._cancel_all_tasks()
        if self.tray_icon is not None:
            self.tray_icon.hide()
        QApplication.quit()

    def closeEvent(self, event: Any) -> None:
        if (
            not self._force_quit
            and self.settings_page.chk_min_to_tray.isChecked()
            and self.tray_icon is not None
        ):
            event.ignore()
            self.hide()
            self._notify_tray("Investment Agent", "程序已最小化到系统托盘，双击图标可恢复窗口。", 2500)
            return
        self._cancel_all_tasks()
        super().closeEvent(event)


def main() -> int:
    enable_windows_hidpi("InvestmentAgent.MacroWorkbench.0.31")
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:
        pass
    app = QApplication.instance() or QApplication(sys.argv)
    app_ver = get_app_version()
    app.setApplicationName("InvestmentAgent")
    app.setApplicationVersion(app_ver)
    ico_path = resolve_icon_path()
    app.setWindowIcon(QIcon(ico_path))
    app.setStyleSheet(DARK_QSS)
    win = InvestmentAgentWindow()
    win.setWindowIcon(QIcon(ico_path))
    win.show()
    if sys.platform == "win32" and ico_path and os.path.isfile(str(ico_path)):
        try:
            hicon_big = ctypes.windll.user32.LoadImageW(0, str(ico_path), 1, 256, 256, 0x00000010)  # type: ignore[attr-defined]
            hicon_small = ctypes.windll.user32.LoadImageW(0, str(ico_path), 1, 32, 32, 0x00000010)  # type: ignore[attr-defined]
            if hicon_big:
                ctypes.windll.user32.SendMessageW(int(win.winId()), 0x0080, 1, hicon_big)  # type: ignore[attr-defined]
            if hicon_small:
                ctypes.windll.user32.SendMessageW(int(win.winId()), 0x0080, 0, hicon_small)  # type: ignore[attr-defined]
        except Exception:
            pass
    return app.exec()


def launch_gui() -> int:
    return main()
