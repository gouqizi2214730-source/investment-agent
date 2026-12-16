"""Page 1: 15-Step Weekly Pipeline Console, Report Generator, CLI Analytics & AI Streaming."""
from __future__ import annotations

import html as _html
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.sources.pipeline import (
    discover_weekly_steps,
    list_weekly_reports,
    run_report_generator,
    run_weekly_pipeline,
)
from ia_desktop.ui.bridge import (
    format_cli_output,
    get_data_sources,
    get_llm_providers,
    py_cmd,
    run_subprocess,
)
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import make_table

_STATUS_STYLE: dict[str, tuple[str, str, str]] = {
    "pending": ("⏳ 待执行", "#94A3B8", "#0F172A"),
    "running": ("🔵 运行中...", "#38BDF8", "#0C4A6E"),
    "ok": ("✅ 成功", "#34D399", "#064E3B"),
    "warn": ("⚠️ 非关键降级", "#FBBF24", "#451A03"),
    "timeout": ("⏰ 单步超时", "#FBBF24", "#451A03"),
    "failed": ("❌ 关键失败", "#FCA5A5", "#450A0A"),
    "skipped": ("⏭️ 依赖跳过", "#CBD5E1", "#1E293B"),
    "cancelled": ("⏹️ 已取消", "#FDBA74", "#431407"),
}


def format_central_bank_report(payload: dict[str, Any]) -> str:
    """Format a structured central-bank detail ledger appending cross-country spread diagnostics."""
    lines = [
        "======================================================================",
        "🏦 全球五大央行 (HKMA / BOJ / Fed / ECB / BIS) 利率、汇率与流动性实时专题报告",
        f"生成时间: {payload.get('updated_at') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "======================================================================",
    ]
    banks = payload.get("banks") or {}
    bank_order = [
        ("hkma", "🇭🇰 HKMA 香港金管局 — 港元利率 (HIBOR)、联系汇率 (USD/HKD)、银行体系总结余与货币基础"),
        ("boj", "🇯🇵 BOJ 日本央行 — 日元无担保隔夜利率、10Y JGB、央行总资产/货币基础、TANKAN 景气与日元汇率"),
        ("fed", "🇺🇸 Federal Reserve 美国美联储 — 美元利率 (EFFR/SOFR)、M2 货币供应量、H.4.1 资产负债表与 ON RRP"),
        ("ecb", "🇪🇺 European Central Bank 欧洲央行 — 欧元存款便利利率 (DFR)、欧元区 M3、欧元体系总资产与 EUR/USD"),
        ("bis", "🌐 BIS 国际清算银行 — 美/欧/日/中/港实际有效汇率指数 (REER) 与私营非金融部门信贷/GDP 比率"),
    ]
    by_id = {m.get("id"): m for m in (payload.get("metrics") or []) if isinstance(m, dict)}
    for bid, title in bank_order:
        b = banks.get(bid) or {}
        lines.append(f"\n### {title}")
        m_list = b.get("metrics") or []
        if not m_list:
            lines.append("  - [暂未拉取或网络超时]")
            continue
        for m in m_list:
            lines.append(f"  • {m.get('name')} ({m.get('id')}): {m.get('value')} {m.get('unit')}  [观测日: {m.get('date')}]")

    lines.append("\n### 📊 跨国央行政策利差与流动性传导衍生诊断")
    effr = (by_id.get("FED_EFFR") or {}).get("value")
    hibor_on = (by_id.get("HKMA_HIBOR_ON") or {}).get("value")
    hibor_1m = (by_id.get("HKMA_HIBOR_1M") or {}).get("value")
    usdhkd = (by_id.get("HKMA_USDHKD") or {}).get("value")
    aggr_bal = (by_id.get("HKMA_AGGR_BAL") or {}).get("value")
    boj_rate = (by_id.get("BOJ_CALL_RATE") or {}).get("value")
    ecb_dfr = (by_id.get("ECB_DFR_RATE") or {}).get("value")
    if effr is not None and hibor_1m is not None:
        spread_hk = round(float(effr) - float(hibor_1m), 2)
        lines.append(f"  • 美港利差 (Fed EFFR - 1M HIBOR): {spread_hk:+.2f} 个百分点 (EFFR={effr}%, 1M HIBOR={hibor_1m}%, 隔夜 HIBOR={hibor_on}%)")
    if usdhkd is not None and aggr_bal is not None:
        band_pos = round((float(usdhkd) - 7.75) / (7.85 - 7.75) * 100, 1)
        lines.append(f"  • 港元联系汇率区间位置 (7.75~7.85): 当前 USD/HKD={usdhkd} (处于弱方兑换保证区间 {band_pos}% 分位)，香港银行体系总结余={aggr_bal} 百万港元")
    if effr is not None and boj_rate is not None:
        lines.append(f"  • 美日政策利差 (Fed EFFR - BOJ Call Rate): {float(effr) - float(boj_rate):+.2f} 个百分点 (日元套息交易核心驱动锚)")
    if effr is not None and ecb_dfr is not None:
        lines.append(f"  • 美欧政策利差 (Fed EFFR - ECB DFR): {float(effr) - float(ecb_dfr):+.2f} 个百分点")
    return "\n".join(lines)


class AnalysisPage(QWidget):
    """15 步周报管线监控、边际变化・对比・类比与 AI 深度解读工作台"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._active_cancel: threading.Event | None = None
        self._pipeline_running = False
        self._pipeline_t0 = 0.0
        self._report_paths: list[Path] = []
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)
        self._build_ui()
        self._init_steps_table()
        self.refresh_weekly_reports()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel("🚀 15 步周报管线・投研分析与 AI 解读")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        lay.addWidget(title)

        # Row 1: Primary 15-Step Pipeline & Weekly Report Controls
        pipe_bar = QHBoxLayout()
        self.cmb_pipe_mode = QComboBox()
        self.cmb_pipe_mode.addItem("⚡ 并行加速模式 (推荐, ~1-2分钟)", "parallel")
        self.cmb_pipe_mode.addItem("📋 原生串行模式 (run_weekly.py)", "native")
        self.chk_auto_report = QCheckBox("完成后自动生成周报初稿")
        self.chk_auto_report.setChecked(True)
        self.btn_run_pipeline = QPushButton("🚀 运行 15 步周报管线")
        self.btn_run_pipeline.setObjectName("SuccessBtn")
        self.btn_run_pipeline.clicked.connect(lambda: self.start_weekly_pipeline())
        self.btn_stop_pipeline = QPushButton("⏹ 停止运行")
        self.btn_stop_pipeline.setObjectName("DangerBtn")
        self.btn_stop_pipeline.setEnabled(False)
        self.btn_stop_pipeline.clicked.connect(self.stop_active_pipeline)
        self.btn_gen_report = QPushButton("📝 生成周报初稿")
        self.btn_gen_report.setObjectName("PrimaryBtn")
        self.btn_gen_report.clicked.connect(self._run_report_generator_only)
        btn_cb = QPushButton("🏦 五大央行分析")
        btn_cb.clicked.connect(self._run_central_bank_analysis)

        for w in (
            self.cmb_pipe_mode,
            self.chk_auto_report,
            self.btn_run_pipeline,
            self.btn_stop_pipeline,
            self.btn_gen_report,
            btn_cb,
        ):
            pipe_bar.addWidget(w)
        pipe_bar.addStretch()
        lay.addLayout(pipe_bar)

        # Row 2: Quick CLI Analytics & AI Commentary Controls
        cli_bar = QHBoxLayout()
        cmds = [
            ("边际变化 (changes)", py_cmd("ia_cli.py", "changes")),
            ("历史分位数 (history)", py_cmd("ia_cli.py", "history")),
            ("跨国横向对比 (compare)", py_cmd("ia_cli.py", "compare", "--economies", "US,CN,EA,JP,HK")),
            ("历史相似周期类比 (analog)", py_cmd("ia_cli.py", "analog")),
        ]
        for label, cmd in cmds:
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, lbl=label, c=cmd: self._run_cli_analysis(lbl, c))
            cli_bar.addWidget(b)
        btn_ai = QPushButton("🤖 AI 流式深度解读")
        btn_ai.setObjectName("PrimaryBtn")
        btn_ai.clicked.connect(self._run_ai_stream)
        btn_exp = QPushButton("📄 导出报告")
        btn_exp.clicked.connect(self._export_analysis_report)
        btn_copy = QPushButton("📋 复制文本")
        btn_copy.clicked.connect(self._copy_report)
        for b in (btn_ai, btn_exp, btn_copy):
            cli_bar.addWidget(b)
        cli_bar.addStretch()
        lay.addLayout(cli_bar)

        # Progress bar + live status + elapsed timer
        prog_row = QHBoxLayout()
        self.pipe_progress = QProgressBar()
        self.pipe_progress.setRange(0, 100)
        self.pipe_progress.setValue(0)
        self.lbl_pipe_status = QLabel("就绪（支持实时日志与单步超时保护，不再出现 300s 强制卡死）")
        self.lbl_pipe_status.setStyleSheet("color: #94A3B8;")
        self.lbl_pipe_elapsed = QLabel("00:00")
        self.lbl_pipe_elapsed.setStyleSheet("color: #38BDF8; font-weight: bold;")
        prog_row.addWidget(self.pipe_progress, 2)
        prog_row.addWidget(self.lbl_pipe_status, 3)
        prog_row.addWidget(self.lbl_pipe_elapsed)
        lay.addLayout(prog_row)

        # Main 3-Tab Workspace
        self.tabs = QTabWidget()

        # Tab 0: 15-Step Pipeline Live Monitor & Streaming Logs
        pipe_split = QSplitter(Qt.Orientation.Vertical)
        self.tbl_steps = make_table(["步骤", "级别", "状态", "耗时", "执行详情"])
        self.tbl_steps.setColumnWidth(0, 260)
        self.tbl_steps.setColumnWidth(1, 75)
        self.tbl_steps.setColumnWidth(2, 120)
        self.tbl_steps.setColumnWidth(3, 75)
        self.pipeline_log = QPlainTextEdit()
        self.pipeline_log.setReadOnly(True)
        self.pipeline_log.setPlaceholderText("运行 15 步周报管线或周报生成时，将在此实时逐行输出日志...")
        pipe_split.addWidget(self.tbl_steps)
        pipe_split.addWidget(self.pipeline_log)
        pipe_split.setSizes([310, 290])
        self.tabs.addTab(pipe_split, "📋 15 步管线实时监控与日志")

        # Tab 1: Research Analysis & AI Streaming Output
        self.analysis_out = QPlainTextEdit()
        self.analysis_out.setReadOnly(True)
        self.analysis_out.setPlaceholderText("点击上方「五大央行分析 / 边际变化 / 对比 / 类比 / AI 流式深度解读」查看结构化投研报告...")
        self.tabs.addTab(self.analysis_out, "📄 投研分析与 AI 深度解读")

        # Tab 2: Generated Weekly Reports Viewer (output/weekly/)
        rep_w = QWidget()
        rep_lay = QVBoxLayout(rep_w)
        rep_top = QHBoxLayout()
        rep_top.addWidget(QLabel("本地已生成周报列表 (output/weekly/):"))
        btn_ref_rep = QPushButton("刷新周报列表")
        btn_ref_rep.clicked.connect(self.refresh_weekly_reports)
        rep_top.addStretch()
        rep_top.addWidget(btn_ref_rep)
        rep_lay.addLayout(rep_top)
        rep_split = QSplitter(Qt.Orientation.Horizontal)
        self.lst_reports = QListWidget()
        self.lst_reports.currentRowChanged.connect(self._on_report_selected)
        self.txt_report_viewer = QPlainTextEdit()
        self.txt_report_viewer.setReadOnly(True)
        self.txt_report_viewer.setPlaceholderText("运行「生成周报初稿」后，可在此直接查阅历史与最新周报...")
        rep_split.addWidget(self.lst_reports)
        rep_split.addWidget(self.txt_report_viewer)
        rep_split.setSizes([280, 820])
        rep_lay.addWidget(rep_split, 1)
        self.tabs.addTab(rep_w, "📰 已生成周报档案")

        lay.addWidget(self.tabs, 1)

    def _init_steps_table(self) -> None:
        steps = discover_weekly_steps()
        self.tbl_steps.setRowCount(len(steps))
        for idx, s in enumerate(steps):
            self.tbl_steps.setItem(idx, 0, QTableWidgetItem(s.name))
            self.tbl_steps.setItem(idx, 1, QTableWidgetItem("关键" if s.critical else "非关键"))
            self._apply_step_status_cells(idx, "pending", 0.0, s.script)

    def _apply_step_status_cells(self, row: int, status: str, elapsed: float, detail: str) -> None:
        if row < 0 or row >= self.tbl_steps.rowCount():
            return
        badge, fg, bg = _STATUS_STYLE.get(status, ("⏳ 待执行", "#94A3B8", "#0F172A"))
        st_item = QTableWidgetItem(badge)
        st_item.setForeground(QColor(fg))
        st_item.setBackground(QColor(bg))
        self.tbl_steps.setItem(row, 2, st_item)
        self.tbl_steps.setItem(row, 3, QTableWidgetItem(f"{elapsed:.1f}s" if elapsed > 0 else "—"))
        self.tbl_steps.setItem(row, 4, QTableWidgetItem(str(detail or "")))

    def _tick_elapsed(self) -> None:
        if not self._pipeline_running:
            return
        secs = int(max(0.0, time.perf_counter() - self._pipeline_t0))
        self.lbl_pipe_elapsed.setText(f"{secs // 60:02d}:{secs % 60:02d}")

    def _set_running_ui(self, running: bool) -> None:
        self._pipeline_running = running
        self.btn_run_pipeline.setEnabled(not running)
        self.btn_gen_report.setEnabled(not running)
        self.btn_stop_pipeline.setEnabled(running)
        if running:
            self._pipeline_t0 = time.perf_counter()
            self.lbl_pipe_elapsed.setText("00:00")
            self._elapsed_timer.start()
        else:
            self._elapsed_timer.stop()

    def append_pipeline_log(self, line: str) -> None:
        if line is not None:
            self.pipeline_log.appendPlainText(line)

    def on_pipeline_step_update(self, idx: int, info: dict[str, Any]) -> None:
        if idx >= self.tbl_steps.rowCount():
            self.tbl_steps.setRowCount(idx + 1)
            self.tbl_steps.setItem(idx, 0, QTableWidgetItem(str(info.get("name", ""))))
            self.tbl_steps.setItem(idx, 1, QTableWidgetItem("关键" if info.get("critical") else "非关键"))
        self._apply_step_status_cells(
            idx,
            str(info.get("status", "pending")),
            float(info.get("elapsed_sec", 0.0)),
            str(info.get("detail", "")),
        )

    def on_pipeline_progress(self, pct: int, msg: str) -> None:
        self.pipe_progress.setValue(max(0, min(100, int(pct))))
        self.lbl_pipe_status.setText(msg)

    def start_weekly_pipeline(self, mode: str | None = None, generate_report: bool | None = None) -> None:
        if self._pipeline_running:
            QMessageBox.information(self, "管线运行中", "15 步周报管线正在运行中，如需中断请点击「⏹ 停止运行」。")
            return
        chosen_mode = mode or str(self.cmb_pipe_mode.currentData() or "parallel")
        gen_rep = self.chk_auto_report.isChecked() if generate_report is None else bool(generate_report)

        self.tabs.setCurrentIndex(0)
        self._init_steps_table()
        self.pipeline_log.clear()
        self.pipe_progress.setValue(0)
        self.lbl_pipe_status.setText("正在启动 15 步周报管线...")
        cancel_ev = self.ctx.new_cancel_event()
        self._active_cancel = cancel_ev
        self._set_running_ui(True)

        def _job() -> str:
            summary = run_weekly_pipeline(
                mode=chosen_mode,
                allow_revision=True,
                revision_reason="desktop_ui_run",
                generate_report=gen_rep,
                on_line=lambda line: self.ctx.signals.pipeline_log_signal.emit(line),
                on_progress=lambda p, m: self.ctx.signals.pipeline_progress_signal.emit(p, m),
                on_step_update=lambda i, d: self.ctx.signals.pipeline_step_signal.emit(i, d),
                cancel_event=cancel_ev,
            )
            return summary.latest_report_path

        def _done(latest_rep: str, err: str | None) -> None:
            self._set_running_ui(False)
            self._active_cancel = None
            if err:
                self.pipeline_log.appendPlainText(f"\n❌ 管线异常: {err}")
                self.lbl_pipe_status.setText(f"管线异常: {err[:120]}")
            self.ctx.refresh_macro()
            self.refresh_weekly_reports(select_path=latest_rep or None)

        self.ctx.run_bg("15步周报管线", _job, _done, cancel_event=cancel_ev)

    def stop_active_pipeline(self) -> None:
        if self._active_cancel is not None:
            self._active_cancel.set()
            self.lbl_pipe_status.setText("正在安全终止所有子进程...")
            self.pipeline_log.appendPlainText("\n⏹️ 收到停止指令，正在终止当前运行的子进程树...")
        self.ctx.cancel_all_tasks()

    def _run_report_generator_only(self) -> None:
        if self._pipeline_running:
            return
        self.tabs.setCurrentIndex(0)
        self.pipeline_log.appendPlainText("\n=== 📝 单独运行周报生成器 (scripts/report_generator.py) ===")
        cancel_ev = self.ctx.new_cancel_event()
        self._active_cancel = cancel_ev
        self._set_running_ui(True)

        def _job() -> str:
            res, latest = run_report_generator(
                on_line=lambda line: self.ctx.signals.pipeline_log_signal.emit(line),
                cancel_event=cancel_ev,
            )
            self.ctx.signals.pipeline_log_signal.emit(
                f"{'✅' if res.returncode == 0 else '⚠️'} 周报生成器结束 (exit={res.returncode}, 耗时 {res.elapsed_sec:.1f}s)"
            )
            return latest

        def _done(latest: str, err: str | None) -> None:
            self._set_running_ui(False)
            self._active_cancel = None
            if err:
                self.pipeline_log.appendPlainText(f"❌ 周报生成异常: {err}")
            self.refresh_weekly_reports(select_path=latest or None)
            if latest:
                self.tabs.setCurrentIndex(2)

        self.ctx.run_bg("生成周报初稿", _job, _done, cancel_event=cancel_ev)

    def refresh_weekly_reports(self, select_path: str | None = None) -> None:
        self._report_paths = list_weekly_reports()
        self.lst_reports.clear()
        selected_idx = 0 if self._report_paths else -1
        for i, p in enumerate(self._report_paths):
            mtime = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            self.lst_reports.addItem(QListWidgetItem(f"{p.name}  ({mtime})"))
            if select_path and str(p) == select_path:
                selected_idx = i
        if selected_idx >= 0:
            self.lst_reports.setCurrentRow(selected_idx)
        else:
            self.txt_report_viewer.setPlainText("尚未生成周报文件。运行「🚀 运行 15 步周报管线」或「📝 生成周报初稿」后将自动出现在此。")

    def _on_report_selected(self, row: int) -> None:
        if 0 <= row < len(self._report_paths):
            try:
                self.txt_report_viewer.setPlainText(self._report_paths[row].read_text(encoding="utf-8", errors="replace"))
            except Exception as exc:
                self.txt_report_viewer.setPlainText(f"读取周报失败: {exc}")

    def append_ai_chunk(self, chunk: str) -> None:
        if chunk:
            cur = self.analysis_out.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText(chunk)
            self.analysis_out.setTextCursor(cur)
            self.analysis_out.ensureCursorVisible()

    def _copy_report(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            if self.tabs.currentIndex() == 2:
                text = self.txt_report_viewer.toPlainText()
            elif self.tabs.currentIndex() == 0:
                text = self.pipeline_log.toPlainText()
            else:
                text = self.analysis_out.toPlainText()
            clipboard.setText(text)
        self.ctx.set_status("● 已复制当前标签页文本", "#10B981")

    def _run_central_bank_analysis(self) -> None:
        self.tabs.setCurrentIndex(1)
        self.analysis_out.setPlainText("正在实时拉取五大央行与国际组织 (HKMA / BOJ / Fed / ECB / BIS / IMF / Eurostat) 全维度宏观、利率、流动性、通胀、就业与地产数据...")
        data_sources = get_data_sources()

        def _job() -> str:
            if data_sources and hasattr(data_sources, "fetch_and_cache_central_banks"):
                payload = data_sources.fetch_and_cache_central_banks()
                if hasattr(data_sources, "build_central_bank_analysis_report"):
                    return data_sources.build_central_bank_analysis_report(payload) + "\n\n" + format_central_bank_report(payload)
                return format_central_bank_report(payload)
            return "data_sources.fetch_and_cache_central_banks 不可用"

        def _done(out: str, err: str | None) -> None:
            self.analysis_out.setPlainText(err if err else out)
            self.ctx.refresh_macro()

        self.ctx.run_bg("五大央行全维度分析", _job, _done)

    def _run_cli_analysis(self, label: str, cmd: list[str]) -> None:
        self.tabs.setCurrentIndex(1)
        self.analysis_out.setPlainText(f"正在后台执行: {label} ...\n命令: {' '.join(cmd)}")
        data_sources = get_data_sources()
        cancel_ev = self.ctx.new_cancel_event()

        def _job() -> str:
            res = run_subprocess(cmd, timeout=180.0, cancel_event=cancel_ev)
            formatted = format_cli_output(res.output)
            header = f"[Exit Code: {res.returncode} | 耗时 {res.elapsed_sec:.1f}s]"
            cli_out = f"{header}\n{formatted}".strip()
            if data_sources and hasattr(data_sources, "build_central_bank_analysis_report"):
                try:
                    cb_rep = data_sources.build_central_bank_analysis_report()
                    cli_out = f"{cli_out}\n\n{'=' * 72}\n{cb_rep}"
                except Exception:
                    pass
            return cli_out

        def _done(out: str, err: str | None) -> None:
            self.analysis_out.setPlainText(err if err else out)

        self.ctx.run_bg(label, _job, _done, cancel_event=cancel_ev)

    def _run_ai_stream(self) -> None:
        # Capture all Qt widget state on the UI thread BEFORE starting the worker thread!
        self.tabs.setCurrentIndex(1)
        base_text = self.analysis_out.toPlainText().strip()
        if not base_text and self._report_paths:
            try:
                base_text = self._report_paths[0].read_text(encoding="utf-8", errors="replace")[:5500]
            except Exception:
                pass
        ui_cfg = self.ctx.collect_llm_cfg()
        self.analysis_out.appendPlainText("\n\n=== 🤖 AI 流式深度解读 ===\n")

        data_sources = get_data_sources()
        llm_providers = get_llm_providers()
        cb_summary = ""
        if data_sources and hasattr(data_sources, "load_cached_central_banks"):
            cb_cache = data_sources.load_cached_central_banks()
            if cb_cache.get("metrics"):
                cb_summary = "\n\n【五大央行 (HKMA/BOJ/Fed/ECB/BIS) 实时数据底座】:\n" + "\n".join(
                    f"- [{m.get('bank')}] {m.get('name')}: {m.get('value')} {m.get('unit')} ({m.get('date')})"
                    for m in (cb_cache.get("metrics") or [])[:30]
                )
        prompt = (
            f"请基于以下宏观、五大央行流动性与市场分析报告进行深度解读，给出跨国利差、汇率传导、流动性拐点与大类资产配置建议：\n\n{base_text[:5500]}{cb_summary}"
            if (base_text or cb_summary)
            else "请结合最新全球五大央行 (HKMA/BOJ/Fed/ECB/BIS) 宏观与大类资产数据生成一份结构化投研深度解读报告。"
        )
        sys_prompt = "你是专业的全球宏观与多资产配置投研分析师，请使用结构化中文 Markdown 输出深度解读与配置建议。"

        def _job() -> str:
            if llm_providers and hasattr(llm_providers, "stream_chat_completion"):
                cfg = (
                    llm_providers.resolve_llm_config(
                        provider=ui_cfg.get("provider") or None,
                        base_url=ui_cfg.get("base_url") or None,
                        model=ui_cfg.get("model") or None,
                        api_key=ui_cfg.get("api_key") or None,
                        reasoning_effort=ui_cfg.get("reasoning_effort", "auto"),
                    )
                    if hasattr(llm_providers, "resolve_llm_config")
                    else ui_cfg
                )
                return str(
                    llm_providers.stream_chat_completion(
                        prompt=prompt,
                        system_prompt=sys_prompt,
                        config=cfg,
                        on_chunk=lambda c: self.ctx.signals.chunk_signal.emit(str(c)),
                        timeout=300,
                    )
                    or ""
                )
            return "llm_providers.stream_chat_completion 不可用"

        def _done(_out: str, err: str | None) -> None:
            if err:
                self.analysis_out.appendPlainText(f"\n[错误] {err}")

        self.ctx.run_bg("AI 流式深度解读", _job, _done)

    def _export_analysis_report(self) -> None:
        content = self.txt_report_viewer.toPlainText() if self.tabs.currentIndex() == 2 else self.analysis_out.toPlainText()
        if not content.strip():
            QMessageBox.information(self, "提示", "当前没有可导出的分析报告内容。")
            return
        path, sel = QFileDialog.getSaveFileName(
            self,
            "导出分析报告",
            f"investment_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md",
            "Markdown 文件 (*.md);;HTML 文件 (*.html);;所有文件 (*.*)",
        )
        if not path:
            return
        try:
            is_html = path.lower().endswith(".html") or ("HTML" in sel and not path.lower().endswith(".md"))
            if is_html:
                path = path if path.lower().endswith(".html") else f"{path}.html"
                out_text = (
                    "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
                    "<title>Investment Agent 分析报告</title>"
                    "<style>body{font-family:system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 20px;"
                    "background:#0f172a;color:#e2e8f0;line-height:1.7;}pre{white-space:pre-wrap;background:#1e293b;"
                    "padding:20px;border-radius:10px;}</style></head><body><h1>Investment Agent 分析报告</h1>"
                    f"<pre>{_html.escape(content)}</pre></body></html>"
                )
            else:
                path = path if path.lower().endswith(".md") else f"{path}.md"
                out_text = content
            Path(path).write_text(out_text, encoding="utf-8")
            QMessageBox.information(self, "导出成功", f"报告已成功导出至：\n{path}")
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", f"导出报告时出错：{exc}")
