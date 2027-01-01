"""Page 5: Full Editable Data Endpoints Editor, Quick Config Form, Registry Table, Tests & Incremental Update."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.ui.bridge import (
    format_cli_output,
    get_data_sources,
    parse_endpoint_test_result,
    py_cmd,
    run_subprocess,
)
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import make_table

SOURCE_FORM_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("GLOBAL_PROXY", "🌐 全局网络代理 (FRED/IMF/BIS/HKMA 等境外源，如 http://127.0.0.1:7890；留空自动探测系统代理/直连/本地端口)", "network"),
    ("CN_INDEX_SOURCE_ORDER", "🇨🇳 A股指数与成交额容灾顺序 (fuyao=扶摇, ths=同花顺公开, tx=腾讯, em=东财, sina=新浪兜底)", "cn_index_order"),
    ("FUYAO_API_KEY", "🇨🇳 同花顺扶摇 API Key (推荐！1次批量拉齐6大A股指数，后台 fuyao.aicubes.cn/admin 签发)", "fuyao"),
    ("EP_FUYAO_BASE", "🇨🇳 同花顺扶摇 API 根地址 (默认 https://fuyao.aicubes.cn，支持自定义镜像)", "fuyao"),
    ("EP_THS_PUBLIC_LINE_BASE", "🇨🇳 同花顺公开行情日K接口 (免Token，自动绕开东财 push2 限流)", "ths_public"),
    ("EP_TENCENT_CN_KLINE", "🇨🇳 腾讯证券 A股指数日K接口 (免Token，自动切 web.ifzq 镜像)", "tencent_cn"),
    ("EP_SINA_CN_KLINE", "🇨🇳 新浪财经 A股日K兜底接口 (免Token·1次10年，不含成交额仅作备源)", "sina_cn"),
    ("EP_EM_DATACENTER_BASE", "🇨🇳 东财数据中心 JSON 接口 (两融容灾/口径修正，南向与LPR单页极速)", "em_datacenter"),
    ("TUSHARE_TOKEN", "🇨🇳 Tushare Token (可选；若为 1次/小时免费号且已配扶摇，建议点右侧 ✕ 清空跳过 61s 等待)", "tushare"),
    ("AKSHARE_ENABLED", "🇨🇳 AkShare 开关 (true/false，中国央行/A股/港股/社融)", "akshare"),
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
    ("YAHOO_PROXY", "Yahoo Finance 本地代理 (如 127.0.0.1:7890)", "yfinance"),
    ("FINNHUB_API_KEY", "Finnhub API Key (可选)", "finnhub"),
    ("ALPHAVANTAGE_API_KEY", "AlphaVantage API Key (可选)", "alphavantage"),
    ("CUSTOM_SOURCE_URL", "自定义数据源 URL (可选)", "custom"),
)

_KIND_BADGES: dict[str, str] = {
    "url": "HTTP URL",
    "akshare": "AkShare",
    "secret": "密钥/Token",
    "proxy": "网络代理",
    "switch": "开关/路由",
}


class SourcesPage(QWidget):
    """数据来源接口中心页面（支持全量接口逐项查看、编辑、恢复默认与单测）"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self.src_inputs: dict[str, QLineEdit] = {}
        self._inc_cancel: threading.Event | None = None
        self._endpoint_rows: list[dict[str, Any]] = []
        self._endpoint_values: dict[str, str] = {}
        self._endpoint_defaults: dict[str, str] = {}
        self._endpoint_status_text: dict[str, tuple[str, str]] = {}
        self._visible_endpoint_ids: list[str] = []
        self._updating_ep_table: bool = False
        self._updating_form_inputs: bool = False
        self._loaded: bool = False
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        title = QLabel("🔌 数据来源接口中心 (全量数据接口可编辑 · 同花顺扶摇/公开/腾讯/东财多源容灾)")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        btn_save = QPushButton("💾 保存全部接口配置")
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

        # ── Tab 1: 全量数据接口编辑器 (50 项逐项暴露与编辑) ──
        ep_tab = QWidget()
        ep_lay = QVBoxLayout(ep_tab)
        ep_lay.setContentsMargins(10, 10, 10, 10)
        ep_lay.setSpacing(8)

        ep_bar = QHBoxLayout()
        self.cmb_ep_group = QComboBox()
        self.cmb_ep_group.addItem("全部分组", "")
        self.cmb_ep_group.currentIndexChanged.connect(self._render_endpoint_table)
        self.ed_ep_search = QLineEdit()
        self.ed_ep_search.setPlaceholderText("🔍 按接口名 / URL / 扶摇 / 同花顺 / AkShare 函数名筛选...")
        self.ed_ep_search.textChanged.connect(self._render_endpoint_table)
        btn_ep_save = QPushButton("💾 保存修改")
        btn_ep_save.setObjectName("PrimaryBtn")
        btn_ep_save.clicked.connect(self.save_config)
        btn_ep_test = QPushButton("⚡ 测试选中接口")
        btn_ep_test.setObjectName("SuccessBtn")
        btn_ep_test.clicked.connect(self._test_selected_endpoint)
        btn_ep_clear_one = QPushButton("🗑 清空选中值")
        btn_ep_clear_one.clicked.connect(self._clear_selected_endpoint)
        btn_ep_reset_one = QPushButton("↩ 恢复选中默认")
        btn_ep_reset_one.clicked.connect(self._reset_selected_endpoint)
        btn_ep_reset_all = QPushButton("↩ 全部恢复默认")
        btn_ep_reset_all.clicked.connect(self._reset_all_endpoints)
        for w in (
            QLabel("分组:"),
            self.cmb_ep_group,
            self.ed_ep_search,
            btn_ep_save,
            btn_ep_test,
            btn_ep_clear_one,
            btn_ep_reset_one,
            btn_ep_reset_all,
        ):
            ep_bar.addWidget(w)
        ep_bar.setStretchFactor(self.ed_ep_search, 1)
        ep_lay.addLayout(ep_bar)

        ep_tip = QLabel(
            "💡 双击「当前接口地址 / 函数名 / 配置值」列即可直接编辑任意 HTTP URL、同花顺/腾讯容灾顺序、AkShare 函数名、代理或 Token；选中 Token/代理行可点「🗑 清空选中值」一键清空并持久化保存。"
        )
        ep_tip.setWordWrap(True)
        ep_tip.setStyleSheet("color: #94A3B8; font-size: 12px;")
        ep_lay.addWidget(ep_tip)

        self.tbl_endpoints = QTableWidget(0, 6)
        self.tbl_endpoints.setHorizontalHeaderLabels(
            ["分组", "接口名称", "类型", "当前接口地址 / 函数名 / 配置值（双击编辑）", "状态", "单测"]
        )
        self.tbl_endpoints.setAlternatingRowColors(True)
        self.tbl_endpoints.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_endpoints.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_endpoints.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.SelectedClicked
        )
        self.tbl_endpoints.verticalHeader().setVisible(False)
        self.tbl_endpoints.verticalHeader().setDefaultSectionSize(32)
        hdr_ep = self.tbl_endpoints.horizontalHeader()
        hdr_ep.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr_ep.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr_ep.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        hdr_ep.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr_ep.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        hdr_ep.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.tbl_endpoints.setColumnWidth(1, 240)
        self.tbl_endpoints.setColumnWidth(2, 96)
        self.tbl_endpoints.setColumnWidth(4, 88)
        self.tbl_endpoints.setColumnWidth(5, 76)
        self.tbl_endpoints.itemChanged.connect(self._on_endpoint_item_changed)
        ep_lay.addWidget(self.tbl_endpoints, 1)

        self.lbl_ep_status = QLabel("就绪：可双击任意接口值修改，修改后点击「保存修改」生效。")
        self.lbl_ep_status.setWordWrap(True)
        self.lbl_ep_status.setStyleSheet("color: #38BDF8; font-size: 12px; padding: 4px 2px;")
        ep_lay.addWidget(self.lbl_ep_status)

        self.src_tabs.addTab(ep_tab, "🔧 全部数据接口编辑器 (可编辑)")

        # ── Tab 2: 快捷表单配置（与全量编辑器双向同步） ──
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
            le.setClearButtonEnabled(True)
            if key == "FUYAO_API_KEY":
                le.setPlaceholderText("粘贴在 https://fuyao.aicubes.cn/admin 签发的 X-api-key（留空自动跳过）")
            if "KEY" in key or "TOKEN" in key:
                le.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
            le.textChanged.connect(lambda text, k=key: self._on_form_input_edited(k, text))
            self.src_inputs[key] = le
            btn_single = QPushButton("⚡ 测试此接口")
            btn_single.setFixedWidth(115)
            btn_single.clicked.connect(lambda _=False, tid=test_id, lbl=label: self._test_single_source(tid, lbl))
            row_l.addWidget(le, 1)
            row_l.addWidget(btn_single)
            form.addRow(label, row_w)
        form_scroll.setWidget(form_box)
        self.src_tabs.addTab(form_scroll, "🔑 快捷密钥与常用配置")

        # ── Tab 3: 110 项指标映射表 ──
        self.tbl_source_map = make_table(["指标 ID", "指标名称", "经济体", "主数据源", "备用数据源", "状态"])
        self.src_tabs.addTab(self.tbl_source_map, "📋 110 项指标数据源映射表")

        # ── Tab 4: 日志与输出 ──
        self.sources_log = QPlainTextEdit()
        self.sources_log.setReadOnly(True)
        self.src_tabs.addTab(self.sources_log, "📜 连通性测试 / 增量更新 / doctor 输出")
        lay.addWidget(self.src_tabs, 1)

    def _set_form_input_text(self, key: str, value: str) -> None:
        le = self.src_inputs.get(key)
        if le is None or le.text() == value:
            return
        self._updating_form_inputs = True
        try:
            le.setText(value)
        finally:
            self._updating_form_inputs = False

    def _on_form_input_edited(self, key: str, text: str) -> None:
        if self._updating_form_inputs:
            return
        val = text.strip()
        self._endpoint_values[key] = val
        self._endpoint_status_text.pop(key, None)
        if key in self._visible_endpoint_ids:
            row_idx = self._visible_endpoint_ids.index(key)
            self._updating_ep_table = True
            try:
                val_item = self.tbl_endpoints.item(row_idx, 3)
                if val_item is not None and val_item.text() != val:
                    val_item.setText(val)
                self._refresh_row_status_cell(row_idx, key)
            finally:
                self._updating_ep_table = False

    def _on_endpoint_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_ep_table or item.column() != 3:
            return
        ep_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not ep_id:
            return
        new_val = item.text().strip()
        self._endpoint_values[ep_id] = new_val
        self._endpoint_status_text.pop(ep_id, None)
        self._set_form_input_text(ep_id, new_val)
        self._updating_ep_table = True
        try:
            self._refresh_row_status_cell(item.row(), ep_id)
        finally:
            self._updating_ep_table = False
        self.lbl_ep_status.setText(f"✏️ 已修改 [{ep_id}]（尚未保存，请点击「保存修改」持久化生效）")
        self.lbl_ep_status.setStyleSheet("color: #F59E0B; font-size: 12px; padding: 4px 2px;")

    def _commit_pending_edits(self) -> None:
        """Flush any active QTableWidget inline cell editor and reconcile the active tab's live widgets."""
        viewport = self.tbl_endpoints.viewport()
        active_editor: QLineEdit | None = None
        if viewport is not None:
            for child in viewport.findChildren(QLineEdit):
                if child.isVisible():
                    active_editor = child
                    break
        if active_editor is not None:
            row_idx = self.tbl_endpoints.currentRow()
            if 0 <= row_idx < len(self._visible_endpoint_ids):
                ep_id = self._visible_endpoint_ids[row_idx]
                live_val = active_editor.text().strip()
                self._endpoint_values[ep_id] = live_val
                self._updating_ep_table = True
                try:
                    item = self.tbl_endpoints.item(row_idx, 3)
                    if item is not None:
                        item.setText(live_val)
                finally:
                    self._updating_ep_table = False
                self._set_form_input_text(ep_id, live_val)
            active_editor.clearFocus()
            self.tbl_endpoints.setCurrentCell(-1, -1)

        cur_tab = self.src_tabs.currentIndex()
        if cur_tab == 1:
            for k, le in self.src_inputs.items():
                live_val = le.text().strip()
                self._endpoint_values[k] = live_val
        elif cur_tab == 0:
            for row_idx, ep_id in enumerate(self._visible_endpoint_ids):
                item = self.tbl_endpoints.item(row_idx, 3)
                if item is not None:
                    live_val = item.text().strip()
                    self._endpoint_values[ep_id] = live_val
                    self._set_form_input_text(ep_id, live_val)

    def _refresh_row_status_cell(self, row_idx: int, ep_id: str) -> None:
        st_item = self.tbl_endpoints.item(row_idx, 4)
        if st_item is None:
            return
        if ep_id in self._endpoint_status_text:
            txt, color = self._endpoint_status_text[ep_id]
        else:
            cur = self._endpoint_values.get(ep_id, "")
            dflt = self._endpoint_defaults.get(ep_id, "")
            if cur != dflt:
                txt, color = "已自定义", "#F59E0B"
            else:
                txt, color = "默认", "#94A3B8"
        st_item.setText(txt)
        st_item.setForeground(QColor(color))

    def _render_endpoint_table(self) -> None:
        sel_group = str(self.cmb_ep_group.currentData() or "")
        kw = self.ed_ep_search.text().strip().lower()
        filtered: list[dict[str, Any]] = []
        for row in self._endpoint_rows:
            if sel_group and row.get("group") != sel_group:
                continue
            cur_val = self._endpoint_values.get(row["id"], row.get("value", ""))
            if kw:
                hay = " ".join([
                    str(row.get("id", "")),
                    str(row.get("group", "")),
                    str(row.get("name", "")),
                    str(cur_val),
                    str(row.get("upstream_target", "")),
                    str(row.get("used_by", "")),
                    str(row.get("note", "")),
                ]).lower()
                if kw not in hay:
                    continue
            filtered.append(row)

        self._updating_ep_table = True
        try:
            self.tbl_endpoints.setRowCount(len(filtered))
            self._visible_endpoint_ids = [r["id"] for r in filtered]
            ro_flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            ed_flags = ro_flags | Qt.ItemFlag.ItemIsEditable
            for r_idx, row in enumerate(filtered):
                ep_id = str(row["id"])
                cur_val = self._endpoint_values.get(ep_id, str(row.get("value", "")))
                tip = (
                    f"配置键: {ep_id}\n"
                    f"调用模块: {row.get('used_by', '')}\n"
                    f"默认接口: {row.get('default_value', '') or '(空)'}\n"
                    f"说明: {row.get('note', '')}"
                )
                c0 = QTableWidgetItem(str(row.get("group", "")))
                c0.setFlags(ro_flags)
                c0.setToolTip(tip)

                c1 = QTableWidgetItem(str(row.get("name", "")))
                c1.setFlags(ro_flags)
                c1.setToolTip(tip)

                kind = str(row.get("kind", "url"))
                c2 = QTableWidgetItem(_KIND_BADGES.get(kind, kind))
                c2.setFlags(ro_flags)
                c2.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                c2.setForeground(QColor("#38BDF8" if kind == "url" else ("#A78BFA" if kind == "akshare" else "#FBBF24")))
                c2.setToolTip(tip)

                c3 = QTableWidgetItem(cur_val)
                c3.setFlags(ed_flags)
                c3.setData(Qt.ItemDataRole.UserRole, ep_id)
                c3.setToolTip(f"双击编辑此接口\n{tip}")

                c4 = QTableWidgetItem("")
                c4.setFlags(ro_flags)
                c4.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                self.tbl_endpoints.setItem(r_idx, 0, c0)
                self.tbl_endpoints.setItem(r_idx, 1, c1)
                self.tbl_endpoints.setItem(r_idx, 2, c2)
                self.tbl_endpoints.setItem(r_idx, 3, c3)
                self.tbl_endpoints.setItem(r_idx, 4, c4)
                self._refresh_row_status_cell(r_idx, ep_id)

                ep_name = str(row.get("name", ep_id))
                btn_row = QPushButton("⚡ 测试")
                btn_row.setFixedHeight(24)
                btn_row.clicked.connect(
                    lambda _=False, eid=ep_id, ename=ep_name: self._test_endpoint_by_id(eid, ename)
                )
                self.tbl_endpoints.setCellWidget(r_idx, 5, btn_row)
        finally:
            self._updating_ep_table = False

        self.src_tabs.setTabText(0, f"🔧 全部数据接口编辑器 ({len(self._endpoint_rows)} 项可编辑)")

    def _selected_endpoint_id(self) -> tuple[str, str]:
        row = self.tbl_endpoints.currentRow()
        if 0 <= row < len(self._visible_endpoint_ids):
            ep_id = self._visible_endpoint_ids[row]
            name_item = self.tbl_endpoints.item(row, 1)
            return ep_id, (name_item.text() if name_item else ep_id)
        return "", ""

    def _test_selected_endpoint(self) -> None:
        ep_id, ep_name = self._selected_endpoint_id()
        if not ep_id:
            self.lbl_ep_status.setText("⚠️ 请先在表格中点击选中要测试的接口行。")
            self.lbl_ep_status.setStyleSheet("color: #F59E0B; font-size: 12px; padding: 4px 2px;")
            return
        self._test_endpoint_by_id(ep_id, ep_name)

    def _test_endpoint_by_id(self, ep_id: str, ep_name: str) -> None:
        self.save_config()
        val_snapshot = self._endpoint_values.get(ep_id, "")
        self.lbl_ep_status.setText(f"⏳ 正在测试 [{ep_name}] ({ep_id}) ...")
        self.lbl_ep_status.setStyleSheet("color: #38BDF8; font-size: 12px; padding: 4px 2px;")
        self.sources_log.appendPlainText(f"\n>>> 测试数据接口 [{ep_name}] ({ep_id}) = {val_snapshot or '(空)'}")
        data_sources = get_data_sources()

        def _job() -> str:
            if data_sources and hasattr(data_sources, "test_single_endpoint"):
                payload = data_sources.test_single_endpoint(ep_id, value_override=val_snapshot)
            else:
                payload = {"id": ep_id, "ok": False, "message": "test_single_endpoint 不可用"}
            return json.dumps(payload, ensure_ascii=False, default=str)

        def _done(res: str, err: str | None) -> None:
            ok, msg = parse_endpoint_test_result(res, err)
            icon = "✅" if ok else "❌"
            self._endpoint_status_text[ep_id] = (f"{icon} 正常" if ok else f"{icon} 异常", "#10B981" if ok else "#F87171")
            if ep_id in self._visible_endpoint_ids:
                self._updating_ep_table = True
                try:
                    self._refresh_row_status_cell(self._visible_endpoint_ids.index(ep_id), ep_id)
                finally:
                    self._updating_ep_table = False
            self.lbl_ep_status.setText(f"{icon} [{ep_name}] {msg}")
            self.lbl_ep_status.setStyleSheet(
                f"color: {'#10B981' if ok else '#F87171'}; font-size: 12px; padding: 4px 2px;"
            )
            self.sources_log.appendPlainText(f"{icon} [{ep_name}] {msg}")

        self.ctx.run_bg(f"测试接口 {ep_id}", _job, _done)

    def _clear_selected_endpoint(self) -> None:
        ep_id, ep_name = self._selected_endpoint_id()
        self._commit_pending_edits()
        if not ep_id:
            self.lbl_ep_status.setText("⚠️ 请先在表格中选中一行（如 Tushare Token / 代理）再点击清空。")
            self.lbl_ep_status.setStyleSheet("color: #F59E0B; font-size: 12px; padding: 4px 2px;")
            return
        dflt = self._endpoint_defaults.get(ep_id, "")
        if dflt != "":
            self.lbl_ep_status.setText(
                f"ℹ️ [{ep_name}] 为必填默认接口地址，清空后会自动恢复默认值；如需重置请点「↩ 恢复选中默认」。"
            )
            self.lbl_ep_status.setStyleSheet("color: #F59E0B; font-size: 12px; padding: 4px 2px;")
            return
        self._endpoint_values[ep_id] = ""
        self._endpoint_status_text.pop(ep_id, None)
        self._set_form_input_text(ep_id, "")
        self._render_endpoint_table()
        self.save_config()
        self.lbl_ep_status.setText(f"🗑 已彻底清空 [{ep_name}] ({ep_id}) 并持久化保存，不会再自动恢复。")
        self.lbl_ep_status.setStyleSheet("color: #10B981; font-size: 12px; padding: 4px 2px;")

    def _reset_selected_endpoint(self) -> None:
        ep_id, ep_name = self._selected_endpoint_id()
        self._commit_pending_edits()
        if not ep_id:
            self.lbl_ep_status.setText("⚠️ 请先选中一行再恢复默认。")
            return
        dflt = self._endpoint_defaults.get(ep_id, "")
        self._endpoint_values[ep_id] = dflt
        self._endpoint_status_text.pop(ep_id, None)
        self._set_form_input_text(ep_id, dflt)
        self._render_endpoint_table()
        self.save_config()
        self.lbl_ep_status.setText(f"↩ 已将 [{ep_name}] 恢复为默认值并保存: {dflt or '(空)'}")
        self.lbl_ep_status.setStyleSheet("color: #10B981; font-size: 12px; padding: 4px 2px;")

    def _reset_all_endpoints(self) -> None:
        self._commit_pending_edits()
        for row in self._endpoint_rows:
            ep_id = str(row["id"])
            # Preserve user API keys & proxies unless explicitly cleared; reset all URL & AkShare endpoints
            if row.get("kind") in ("url", "akshare", "switch"):
                dflt = self._endpoint_defaults.get(ep_id, "")
                self._endpoint_values[ep_id] = dflt
                self._endpoint_status_text.pop(ep_id, None)
                self._set_form_input_text(ep_id, dflt)
        self._render_endpoint_table()
        self.save_config()
        self.lbl_ep_status.setText("↩ 已将全部 HTTP URL / AkShare / 容灾路由恢复为最新内置默认值并保存（已保留个人 API Key 与代理设置）。")
        self.lbl_ep_status.setStyleSheet("color: #10B981; font-size: 12px; padding: 4px 2px;")

    def load_data(self) -> None:
        data_sources = get_data_sources()
        cfg: dict[str, Any] = {}
        if data_sources and hasattr(data_sources, "load_data_source_config"):
            try:
                cfg = data_sources.load_data_source_config() or {}
            except Exception:
                cfg = {}
        self._updating_form_inputs = True
        try:
            for k, le in self.src_inputs.items():
                # Respect explicitly cleared empty string ("") in cfg; never resurrect stale os.environ
                val = str(cfg[k]) if (k in cfg and cfg[k] is not None) else os.environ.get(k, "")
                le.setText(val)
        finally:
            self._updating_form_inputs = False

        if data_sources and hasattr(data_sources, "list_all_endpoints"):
            try:
                self._endpoint_rows = data_sources.list_all_endpoints(cfg) or []
            except Exception:
                self._endpoint_rows = []
            self._endpoint_values = {str(r["id"]): str(r.get("value", "")) for r in self._endpoint_rows}
            self._endpoint_defaults = {str(r["id"]): str(r.get("default_value", "")) for r in self._endpoint_rows}
            cur_grp = self.cmb_ep_group.currentData()
            self.cmb_ep_group.blockSignals(True)
            try:
                self.cmb_ep_group.clear()
                self.cmb_ep_group.addItem("全部分组", "")
                for grp in dict.fromkeys(str(r.get("group", "")) for r in self._endpoint_rows if r.get("group")):
                    self.cmb_ep_group.addItem(grp, grp)
                idx = self.cmb_ep_group.findData(cur_grp)
                if idx >= 0:
                    self.cmb_ep_group.setCurrentIndex(idx)
            finally:
                self.cmb_ep_group.blockSignals(False)
            self._render_endpoint_table()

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
        self._loaded = True

    def save_config(self) -> None:
        if not self._loaded:
            return
        self._commit_pending_edits()
        vals: dict[str, str] = dict(self._endpoint_values)
        for k, le in self.src_inputs.items():
            if k not in vals:
                vals[k] = le.text().strip()
        for k, v in vals.items():
            if v:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        data_sources = get_data_sources()
        if data_sources and hasattr(data_sources, "save_data_source_config"):
            try:
                saved = data_sources.save_data_source_config(vals)
                if isinstance(saved, dict):
                    for k in list(self._endpoint_values.keys()):
                        if k in saved and isinstance(saved[k], str):
                            self._endpoint_values[k] = saved[k]
                            self._set_form_input_text(k, saved[k])
            except Exception as exc:
                self.sources_log.appendPlainText(f"保存失败: {exc}")
                self.lbl_ep_status.setText(f"❌ 保存失败: {exc}")
                self.lbl_ep_status.setStyleSheet("color: #F87171; font-size: 12px; padding: 4px 2px;")
                return
        self._render_endpoint_table()
        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"[{ts}] 全量数据接口配置已持久化保存至 .env 与 data_sources_config.json（实时生效）。"
        self.sources_log.appendPlainText(msg)
        self.lbl_ep_status.setText(f"✅ {msg}")
        self.lbl_ep_status.setStyleSheet("color: #10B981; font-size: 12px; padding: 4px 2px;")

    def _launch_full_pipeline(self) -> None:
        if self._loaded:
            self.save_config()
        self.ctx.start_weekly_pipeline(mode="parallel")

    def _test_single_source(self, source_id: str, label: str) -> None:
        self.save_config()
        self.src_tabs.setCurrentWidget(self.sources_log)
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
        self.src_tabs.setCurrentWidget(self.sources_log)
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
        self.src_tabs.setCurrentWidget(self.sources_log)
        self.sources_log.setPlainText(f"正在后台运行 {name} ...")
        cancel_ev = self.ctx.new_cancel_event()

        def _job() -> str:
            is_china = any("china_market_collector" in str(a) for a in cmd)
            cmd_timeout = 900.0 if is_china else 180.0
            res = run_subprocess(cmd, timeout=cmd_timeout, domestic_only=is_china, cancel_event=cancel_ev)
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
        if self._loaded:
            self.save_config()
        group_key = self.cmb_src_group.currentData() or "all"
        self.src_tabs.setCurrentWidget(self.sources_log)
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
