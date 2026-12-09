"""Page 2: Global Financial Transmission Map (Evidence E1 / E2 / E3 + Live Central-Bank Chains)."""
from __future__ import annotations

import json

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.core.paths import engine_root_dir
from ia_desktop.ui.bridge import get_data_sources, get_workbench_data, read_json
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import make_kpi_card, make_table


class TransmissionPage(QWidget):
    """全球金融传导地图页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        hdr = QHBoxLayout()
        title = QLabel("🕸️ 全球金融传导地图 (Evidence E1 / E2 / E3)")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        btn = QPushButton("刷新传导地图")
        btn.setObjectName("PrimaryBtn")
        btn.clicked.connect(self.load_data)
        hdr.addWidget(title)
        hdr.addStretch()
        hdr.addWidget(btn)
        lay.addLayout(hdr)

        ev_row = QHBoxLayout()
        e1_card, self.lbl_e1 = make_kpi_card("E1 强实证支持", "0 条", "#10B981")
        e2_card, self.lbl_e2 = make_kpi_card("E2 中等/条件传导", "0 条", "#38BDF8")
        e3_card, self.lbl_e3 = make_kpi_card("E3 弱/待验证/不支持", "0 条", "#F43F5E")
        for c in (e1_card, e2_card, e3_card):
            ev_row.addWidget(c)
        lay.addLayout(ev_row)

        tabs = QTabWidget()
        self.tbl_strong_edges = make_table(["from -> to", "渠道", "r 值", "n", "window", "qb_source", "验证徽章"])
        self.tbl_zero_edges = make_table(["from -> to", "渠道", "r 值", "n", "结论标签"])
        self.txt_trans_summary = QPlainTextEdit()
        self.txt_trans_summary.setReadOnly(True)
        tabs.addTab(self.tbl_strong_edges, "强传导边")
        tabs.addTab(self.tbl_zero_edges, "近零渠道（不支持）")
        tabs.addTab(self.txt_trans_summary, "结构摘要与机制发现")
        lay.addWidget(tabs, 1)

    def load_data(self) -> None:
        workbench_data = get_workbench_data()
        data = None
        if workbench_data and hasattr(workbench_data, "transmission_edges"):
            try:
                data = workbench_data.transmission_edges(str(engine_root_dir()))
            except Exception:
                data = None
        if not isinstance(data, dict):
            data = read_json("config/transmission_edges.json") or read_json("data/transmission_map.json") or {}

        all_edges = data.get("edges") or data.get("strong_edges") or []
        data_sources = get_data_sources()
        live_chains = []
        if data_sources and hasattr(data_sources, "build_live_transmission_chains"):
            try:
                live_chains = data_sources.build_live_transmission_chains() or []
            except Exception:
                live_chains = []

        strong = live_chains + [
            e for e in all_edges if e.get("category") != "near_zero" and not str(e.get("evidence_level", "")).startswith("E3")
        ]
        zero = (data.get("near_zero_channels") or data.get("unsupported_edges") or []) + [
            e for e in all_edges if e.get("category") == "near_zero" or str(e.get("evidence_level", "")).startswith("E3")
        ]
        e1_cnt = sum(1 for e in strong if str(e.get("evidence_level", e.get("evidence", ""))).startswith("E1"))
        e2_cnt = sum(1 for e in strong if str(e.get("evidence_level", e.get("evidence", ""))).startswith("E2"))
        self.lbl_e1.setText(f"{e1_cnt} 条")
        self.lbl_e2.setText(f"{e2_cnt} 条")
        self.lbl_e3.setText(f"{len(zero)} 条")

        self.tbl_strong_edges.setRowCount(len(strong))
        for r, e in enumerate(strong):
            pair = e.get("pair") or f"{e.get('from', '')} -> {e.get('to', '')}"
            ch = e.get("channel_label") or e.get("channel") or e.get("note", "")
            ev = e.get("evidence_level") or e.get("badge") or e.get("evidence", "E1")
            vals = [pair, ch, e.get("r", ""), e.get("n", ""), e.get("window", ""), e.get("qb_source", ""), ev]
            for c, v in enumerate(vals):
                self.tbl_strong_edges.setItem(r, c, QTableWidgetItem(str(v)))

        self.tbl_zero_edges.setRowCount(len(zero))
        for r, e in enumerate(zero):
            pair = e.get("pair") or f"{e.get('from', '')} -> {e.get('to', '')}"
            ch = e.get("channel_label") or e.get("channel") or e.get("note", "")
            vals = [pair, ch, e.get("r", ""), e.get("n", ""), e.get("evidence_level") or "E3 / 近零不支持"]
            for c, v in enumerate(vals):
                cell = QTableWidgetItem(str(v))
                if c == 4:
                    cell.setForeground(QColor("#FCA5A5"))
                    cell.setBackground(QColor("#7F1D1D"))
                self.tbl_zero_edges.setItem(r, c, cell)

        summary_obj = {
            "structural_summary": data.get("structural_summary"),
            "mechanism_findings": data.get("mechanism_findings"),
            "evidence_grading": data.get("evidence_grading"),
            "archive_check": data.get("archive_check"),
        }
        self.txt_trans_summary.setPlainText(json.dumps(summary_obj, ensure_ascii=False, indent=2))
