"""Page 4: Independent Research Questions & Append-Only QB Archive."""
from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.ui.bridge import get_workbench_data, read_json, read_jsonl
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import make_table


class QbPage(QWidget):
    """独立研究与专题档案 (QB 链) 页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._qb_cache: list[dict[str, Any]] = []
        self._filtered_qb: list[dict[str, Any]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        hdr = QHBoxLayout()
        title = QLabel("📜 独立研究与专题档案 (QB 链 & Agent Native)")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        btn = QPushButton("刷新 QB 链档案")
        btn.setObjectName("PrimaryBtn")
        btn.clicked.connect(self.load_data)
        hdr.addWidget(title)
        hdr.addStretch()
        hdr.addWidget(btn)
        lay.addLayout(hdr)

        tabs = QTabWidget()
        self.txt_research_map = QPlainTextEdit()
        self.txt_research_map.setReadOnly(True)
        tabs.addTab(self.txt_research_map, "分层研究问题与 research_map")

        qb_container = QWidget()
        qb_lay = QVBoxLayout(qb_container)
        qb_lay.setContentsMargins(6, 6, 6, 6)
        qb_lay.setSpacing(8)
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("关键词检索:"))
        self.ed_qb_filter = QLineEdit()
        self.ed_qb_filter.setPlaceholderText("按 QB ID、日期、问题标题或研究正文过滤...")
        self.ed_qb_filter.textChanged.connect(self._render_qb_table)
        self.lbl_qb_count = QLabel("0 条记录")
        self.lbl_qb_count.setStyleSheet("color: #94A3B8;")
        search_row.addWidget(self.ed_qb_filter, 1)
        search_row.addWidget(self.lbl_qb_count)
        qb_lay.addLayout(search_row)

        qb_split = QSplitter(Qt.Orientation.Horizontal)
        self.tbl_qb = make_table(["QB ID", "日期", "专题/标题", "状态/结论"])
        self.tbl_qb.cellClicked.connect(self._on_qb_selected)
        self.txt_qb_reader = QPlainTextEdit()
        self.txt_qb_reader.setReadOnly(True)
        qb_split.addWidget(self.tbl_qb)
        qb_split.addWidget(self.txt_qb_reader)
        qb_split.setSizes([520, 620])
        qb_lay.addWidget(qb_split, 1)
        tabs.addTab(qb_container, "本地 append-only QB 链档案")

        self.txt_agent_native = QPlainTextEdit()
        self.txt_agent_native.setReadOnly(True)
        tabs.addTab(self.txt_agent_native, "Agent Native 专题研究")
        lay.addWidget(tabs, 1)

    def load_data(self) -> None:
        workbench_data = get_workbench_data()
        rmap = {}
        if workbench_data and hasattr(workbench_data, "research_questions"):
            try:
                rmap = workbench_data.research_questions() or {}
            except Exception:
                rmap = {}
        if not rmap:
            rmap = read_json("config/research_questions.json") or read_json("data/research_map.json")
        self.txt_research_map.setPlainText(json.dumps(rmap, ensure_ascii=False, indent=2) if rmap else "暂无研究十问配置数据")

        qb_rows: list[dict[str, Any]] = []
        if workbench_data and hasattr(workbench_data, "research_archive_rows"):
            try:
                for row in workbench_data.research_archive_rows(limit=200) or []:
                    qb_rows.append({
                        "id": row.get("query_id", ""),
                        "date": row.get("创建时间", ""),
                        "title": row.get("问题", ""),
                        "status": row.get("关联前档", "已归档"),
                        "content": row.get("研究正文", ""),
                        "raw": row,
                    })
            except Exception:
                pass
        if not qb_rows:
            qb_rows = read_jsonl("data/qb_chain.jsonl") or read_jsonl("data/qb_archive.jsonl")
        self._qb_cache = qb_rows
        self._render_qb_table()
        an = read_json("config/thesis.json") or read_json("data/agent_native_research.json")
        self.txt_agent_native.setPlainText(json.dumps(an, ensure_ascii=False, indent=2) if an else "暂无专题研究记录")

    def _render_qb_table(self) -> None:
        kw = self.ed_qb_filter.text().strip().lower()
        filtered: list[dict[str, Any]] = []
        for idx, item in enumerate(self._qb_cache):
            hay = " ".join(
                str(item.get(k, "") or "")
                for k in ("id", "date", "title", "question", "status", "verdict", "content", "report")
            ).lower()
            if not kw or kw in hay or kw in f"qb-{idx + 1}":
                filtered.append(item)
        self._filtered_qb = filtered
        self.lbl_qb_count.setText(f"{len(filtered)} / {len(self._qb_cache)} 条记录")
        self.tbl_qb.setRowCount(len(filtered))
        for r, item in enumerate(filtered):
            vals = [
                item.get("id", f"QB-{r + 1}"),
                item.get("date", ""),
                item.get("title", item.get("question", "")),
                item.get("status", item.get("verdict", "")),
            ]
            for c, val in enumerate(vals):
                self.tbl_qb.setItem(r, c, QTableWidgetItem(str(val)))

    def _on_qb_selected(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._filtered_qb):
            item = self._filtered_qb[row]
            body = item.get("content") or item.get("report") or json.dumps(item, ensure_ascii=False, indent=2)
            self.txt_qb_reader.setPlainText(str(body))
