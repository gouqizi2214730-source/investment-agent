"""Page 5: Data Source Configuration Form, Registry Table, Single/Batch Tests & Incremental Update."""
from __future__ import annotations

import os
import threading
from datetime import datetime

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.ui.bridge import format_cli_output, get_data_sources, py_cmd, run_subprocess
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import make_table

SOURCE_FORM_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("GLOBAL_PROXY", "🌐 全局网络代理 (FRED/IMF/BIS/HKMA 等境外源，如 http://127.0.0.1:7890；留空自动探测系统代理/直连/本地端口)", "network"),
    ("HKMA_ENDPOINT", "🇭🇰 HKMA 香港金管局 (港元利率/汇率/总结余/存款/按揭)", "hkma"),
    ("BOJ_ENDPOINT", "🇯🇵 BOJ 日本央行 (日元利率/总资产/TANKAN/GDP/CPI/就业)", "boj"),
    ("BOJ_ESTAT_ENDPOINT", "🇯🇵 日本财务省 MOF / 统计局 (JGB 2Y/5Y/10Y/30Y 实时国债曲线)", "boj_estat"),
    ("FED_ENDPOINT", "🇺🇸 Federal Reserve 美国美联储 (利率/M2/H.4.1/通胀/GDP/非农/地产)", "fed"),
    ("ECB_EUROSTAT_ENDPOINT", "🇪🇺 European Central Bank 欧洲央行 (欧元利率/M3/总资产/GDP/就业)", "ecb"),
    ("EUROSTAT_BASE_URL", "🇪🇺 Eurostat 欧盟统计局 (欧元区 HICP 同比通胀率 JSON-stat)", "eurostat"),
    ("BIS_ENDPOINT", "🌐 BIS 国际清算银行 (政策利率/REER/信贷GDP/房价指数/偿债率)", "bis"),
    ("IMF_BASE_URL", "🌐 IMF 国际货币基金组织 (WEO DataMapper 全球 GDP 增速预测)", "imf"),
    ("WORLDBANK_BASE_URL", "🌐 World Bank 世界银行 (全球主要经济体宏观增长数据库)", "worldbank"),
    ("FRED_API_KEY", "FRED API Key (可选，留空自动启用美联储免密钥公开通道)", "fred"),
    ("TUSHARE_TOKEN", "Tushare Token (可选，留空自动由 AkShare 承接)", "tushare"),
    ("AKSHARE_ENABLED", "AkShare 开关 (true/false，中国央行/A股/港股/社融)", "akshare"),
    ("YAHOO_PROXY", "Yahoo Finance 本地代理 (如 127.0.0.1:7890)", "yfinance"),
    ("FINNHUB_API_KEY", "Finnhub API Key (可选)", "finnhub"),
    ("ALPHAVANTAGE_API_KEY", "AlphaVantage API Key (可选)", "alphavantage"),
    ("CUSTOM_SOURCE_URL", "自定义数据源 URL (可选)", "custom"),
)


class SourcesPage(QWidget):
    """数据来源接口中心页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self.src_inputs: dict[str, QLineEdit] = {}
        self._inc_cancel: threading.Event | None = None
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        title = QLabel("🔌 数据来源接口中心 (110 项指标数据源)")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        btn_save = QPushButton("保存接口配置")
        btn_save.setObjectName("PrimaryBtn")
        btn_save.clicked.connect(self.save_config)
        btn_diag = QPushButton("🔍 网络线路诊断")
        btn_diag.clicked.connect(lambda: self._test_single_source("network", "网络线路诊断"))
        btn_test = QPushButton("一键测试全部数据源")
        btn_test.clicked.connect(self.test_all_sources)
        btn_pipe = QPushButton("🚀 运行 15 步全量管线")
        btn_pipe.setObjectName("SuccessBtn")
        btn_pipe.clicked.connect(self._launch_full_pipeline)
        btn_doc = QPushButton("一键 doctor 诊断")
        btn_doc.clicked.connect(lambda: self._run_source_cmd("doctor", py_cmd("ia_cli.py", "doctor")))
        hdr.addWidget(title)
        hdr.addStretch()
        for b in (btn_save, btn_diag, btn_test, btn_pipe, btn_doc):
            hdr.addWidget(b)
        lay.addLayout(hdr)

        prog_row = QHBoxLayout()
        self.cmb_src_group = QComboBox()
        data_sources = get_data_sources()
        groups = getattr(data_sources, "COLLECTOR_GROUPS", {}) if data_sources else {"all": {"label": "全部数据源"}}
        items = groups.items() if isinstance(groups, dict) else [(g, g) for g in groups]
        for k, v in items:
            lbl = (v.get("label") or v.get("name") or k) if isinstance(v, dict) else k
            self.cmb_src_group.addItem(f"{lbl} ({k})", k)
        self.btn_inc = QPushButton("⚡ 增量更新 (带进度)")
        self.btn_inc.setObjectName("PrimaryBtn")
        self.btn_inc.clicked.connect(self.run_macro_update_with_progress)
        self.btn_inc_stop = QPushButton("⏹ 停止")
        self.btn_inc_stop.setObjectName("DangerBtn")
        self.btn_inc_stop.setEnabled(False)
        self.btn_inc_stop.clicked.connect(self._stop_incremental_update)
        self.src_progress = QProgressBar()
        self.src_progress.setRange(0, 100)
        self.lbl_src_prog = QLabel("就绪")
        for widget in (QLabel("采集分组:"), self.cmb_src_group, self.btn_inc, self.btn_inc_stop, self.src_progress, self.lbl_src_prog):
            prog_row.addWidget(widget)
        prog_row.setStretchFactor(self.src_progress, 1)
        lay.addLayout(prog_row)

        self.src_tabs = QTabWidget()
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_box = QWidget()
        form = QFormLayout(form_box)
        for key, label, test_id in SOURCE_FORM_FIELDS:
            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(8)
            le = QLineEdit()
            if "KEY" in key or "TOKEN" in key:
                le.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
            self.src_inputs[key] = le
            btn_single = QPushButton("⚡ 测试此接口")
            btn_single.setFixedWidth(115)
            btn_single.clicked.connect(lambda _=False, tid=test_id, lbl=label: self._test_single_source(tid, lbl))
            row_l.addWidget(le, 1)
            row_l.addWidget(btn_single)
            form.addRow(label, row_w)
        form_scroll.setWidget(form_box)
        self.src_tabs.addTab(form_scroll, "数据源配置表单")

        self.tbl_source_map = make_table(["指标 ID", "指标名称", "经济体", "主数据源", "备用数据源", "状态"])
        self.src_tabs.addTab(self.tbl_source_map, "110 项指标数据源映射表")

        self.sources_log = QPlainTextEdit()
        self.sources_log.setReadOnly(True)
        self.src_tabs.addTab(self.sources_log, "连通性测试 / 增量更新 / doctor 输出")
        lay.addWidget(self.src_tabs, 1)

    def load_data(self) -> None:
        data_sources = get_data_sources()
        cfg = {}
        if data_sources and hasattr(data_sources, "load_data_source_config"):
            try:
                cfg = data_sources.load_data_source_config() or {}
            except Exception:
                cfg = {}
        for k, le in self.src_inputs.items():
            le.setText(str(cfg.get(k) or os.environ.get(k, "")))

        mapping = []
        if data_sources and hasattr(data_sources, "get_registry_source_mapping"):
            try:
                mapping = data_sources.get_registry_source_mapping() or []
            except Exception:
                mapping = []
        self.tbl_source_map.setRowCount(len(mapping))
        for r, m in enumerate(mapping):
            vals = [
                m.get("id") or m.get("metric_id", ""),
                m.get("name", ""),
                m.get("region") or m.get("economy", ""),
                m.get("primary") or m.get("source", ""),
                m.get("fallback") or m.get("frequency", ""),
                m.get("status", "active"),
            ]
            for c, val in enumerate(vals):
                self.tbl_source_map.setItem(r, c, QTableWidgetItem(str(val)))

    def save_config(self) -> None:
        vals = {k: le.text().strip() for k, le in self.src_inputs.items()}
        for k, v in vals.items():
            if v:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        data_sources = get_data_sources()
        if data_sources and hasattr(data_sources, "save_data_source_config"):
            try:
                data_sources.save_data_source_config(vals)
            except Exception as exc:
                self.sources_log.appendPlainText(f"保存失败: {exc}")
                return
        self.sources_log.appendPlainText(
            f"[{datetime.now().strftime('%H:%M:%S')}] 数据源接口配置已持久化保存至 .env 与 data_sources_config.json。"
        )

    def _launch_full_pipeline(self) -> None:
        self.save_config()
        self.ctx.start_weekly_pipeline(mode="parallel")

    def _test_single_source(self, source_id: str, label: str) -> None:
        self.save_config()
        self.src_tabs.setCurrentIndex(2)
        self.sources_log.appendPlainText(f"\n>>> 正在单独测试 [{label}] ({source_id})...")
        data_sources = get_data_sources()

        def _job() -> str:
            if data_sources and hasattr(data_sources, "test_data_source"):
                res = data_sources.test_data_source(source_id)
                icon = "✅" if res.get("ok") else "❌"
                lines = [f"{icon} [{label}] 测试结果: {res.get('message', '')}"]
                for m in (res.get("metrics") or []):
                    lines.append(f"   • [{m.get('category', '')}] {m.get('name')} ({m.get('id')}): {m.get('value')} {m.get('unit')}  (日期: {m.get('date')})")
                return "\n".join(lines)
            return "test_data_source 不可用"

        def _done(out: str, err: str | None) -> None:
            self.sources_log.appendPlainText(err if err else out)
            if source_id in ("hkma", "boj", "fed", "ecb", "bis"):
                self.ctx.refresh_macro()

        self.ctx.run_bg(f"测试 {source_id}", _job, _done)

    def test_all_sources(self) -> None:
        self.save_config()
        self.src_tabs.setCurrentIndex(2)
        self.sources_log.setPlainText("正在探测网络线路并并发测试全部数据源连通性...")
        data_sources = get_data_sources()

        def _job() -> str:
            if data_sources and hasattr(data_sources, "test_all_data_sources"):
                results = data_sources.test_all_data_sources()
                lines = [f"=== 数据源连通性测试 ({datetime.now().strftime('%H:%M:%S')}) ==="]
                for item in results:
                    icon = "✅" if item.get("ok") else "⚠️"
                    lines.append(f"{icon} [{item.get('id')}] {item.get('message')}")
                return "\n".join(lines)
            res = run_subprocess(py_cmd("ia_cli.py", "doctor"), timeout=120.0)
            return format_cli_output(res.output)

        self.ctx.run_bg(
            "测试全部数据源",
            _job,
            lambda out, err: self.sources_log.setPlainText(err if err else (out or "测试完成")),
        )

    def _run_source_cmd(self, name: str, cmd: list[str]) -> None:
        self.src_tabs.setCurrentIndex(2)
        self.sources_log.setPlainText(f"正在后台运行 {name} ...")
        cancel_ev = self.ctx.new_cancel_event()

        def _job() -> str:
            cmd_timeout = 900.0 if any("china_market_collector" in str(a) for a in cmd) else 180.0
            res = run_subprocess(cmd, timeout=cmd_timeout, cancel_event=cancel_ev)
            formatted = format_cli_output(res.output)
            return f"[Exit Code: {res.returncode} | 耗时 {res.elapsed_sec:.1f}s]\n{formatted}".strip()

        self.ctx.run_bg(
            name,
            _job,
            lambda out, err: self.sources_log.setPlainText(err if err else (out or "执行完成")),
            cancel_event=cancel_ev,
        )

    def _stop_incremental_update(self) -> None:
        if self._inc_cancel is not None:
            self._inc_cancel.set()
            self.lbl_src_prog.setText("正在停止增量更新...")
            self.sources_log.appendPlainText("⏹️ 收到停止指令，正在终止采集子进程...")

    def run_macro_update_with_progress(self) -> None:
        if self._inc_cancel is not None:
            return
        group_key = self.cmb_src_group.currentData() or "all"
        self.src_tabs.setCurrentIndex(2)
        self.src_progress.setValue(0)
        self.lbl_src_prog.setText("正在准备增量更新...")
        self.sources_log.appendPlainText(f"\n>>> 开始增量更新 (分组: {group_key})...")
        data_sources = get_data_sources()
        cancel_ev = self.ctx.new_cancel_event()
        self._inc_cancel = cancel_ev
        self.btn_inc.setEnabled(False)
        self.btn_inc_stop.setEnabled(True)
        streamed = False

        def _job() -> str:
            nonlocal streamed
            if data_sources and hasattr(data_sources, "run_macro_update_with_progress"):
                def _cb(*args) -> None:
                    nonlocal streamed
                    streamed = True
                    if len(args) >= 2 and isinstance(args[0], (int, float)):
                        pct, msg = int(args[0]), str(args[1])
                    elif len(args) >= 3 and isinstance(args[0], (int, float)) and isinstance(args[1], (int, float)):
                        pct, msg = int(int(args[0]) * 100 / max(1, int(args[1]))), str(args[2])
                    else:
                        pct, msg = 50, " ".join(str(a) for a in args)
                    self.ctx.signals.progress_signal.emit(max(0, min(100, pct)), msg)

                res = data_sources.run_macro_update_with_progress(
                    group=group_key,
                    progress_cb=_cb,
                    on_line=lambda ln: self.ctx.signals.source_log_signal.emit(ln),
                    cancel_event=cancel_ev,
                )
                return str(res)
            return "data_sources.run_macro_update_with_progress 不可用"

        def _done(out: str, err: str | None) -> None:
            self._inc_cancel = None
            self.btn_inc.setEnabled(True)
            self.btn_inc_stop.setEnabled(False)
            if err:
                self.sources_log.appendPlainText(f"❌ 增量更新异常: {err}")
            elif out and not streamed:
                self.sources_log.appendPlainText(out)
            self.ctx.refresh_macro()

        self.ctx.run_bg("增量更新数据源", _job, _done, cancel_event=cancel_ev)

    def append_log(self, line: str) -> None:
        if line is not None:
            self.sources_log.appendPlainText(line)

    def on_progress(self, pct: int, msg: str) -> None:
        self.src_progress.setValue(max(0, min(100, int(pct))))
        self.lbl_src_prog.setText(msg)
        if msg:
            self.sources_log.appendPlainText(f"[{pct}%] {msg}")
