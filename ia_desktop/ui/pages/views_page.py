"""Page 3: Institutional Views Matrix and Zero-AI Deterministic Verification."""
from __future__ import annotations

import json
from typing import Any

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

from ia_desktop.ui.bridge import format_cli_output, get_workbench_data, py_cmd, read_json, run_subprocess
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import make_table


class ViewsPage(QWidget):
    """机构观点与交叉验证页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._views_cache: list[dict[str, Any]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        title = QLabel("🏛️ 机构观点与交叉验证 (schema v1.1)")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        btn_verify = QPushButton("一键运行 view_verifier.py (验证当前选中观点)")
        btn_verify.setObjectName("SuccessBtn")
        btn_verify.clicked.connect(self._run_view_verifier)
        btn_ref = QPushButton("刷新观点矩阵")
        btn_ref.clicked.connect(self.load_data)
        hdr.addWidget(title)
        hdr.addStretch()
        hdr.addWidget(btn_verify)
        hdr.addWidget(btn_ref)
        lay.addLayout(hdr)

        self.tabs = QTabWidget()
        self.tbl_views_matrix = make_table(["机构", "主题/资产", "观点方向", "来源类型", "置信/可信度 (view_plausibility)", "更新时间"])
        self.tbl_views_matrix.cellClicked.connect(self._on_view_row_clicked)
        self.txt_view_detail = QPlainTextEdit()
        self.txt_view_detail.setReadOnly(True)
        self.tbl_verifier = make_table(["断言/观点", "验证指标", "实测数据", "确定性判定", "view_plausibility"])
        self.tabs.addTab(self.tbl_views_matrix, "schema v1.1 机构观点矩阵")
        self.tabs.addTab(self.txt_view_detail, "机构观点详情 (🏛️ 机构明示 vs 🤖 AI 推导)")
        self.tabs.addTab(self.tbl_verifier, "确定性验证证据表 (scripts/view_verifier.py)")
        lay.addWidget(self.tabs, 1)

    def load_data(self) -> None:
        workbench_data = get_workbench_data()
        rows: list[dict[str, Any]] = []
        if workbench_data and hasattr(workbench_data, "views_matrix"):
            try:
                vm = workbench_data.views_matrix() or {}
                for r in vm.get("rows") or []:
                    rows.append({
                        "view_id": r.get("view_id", ""),
                        "institution": r.get("机构", ""),
                        "topic": r.get("主题", ""),
                        "stance": r.get("标题", ""),
                        "source_type": "🏛️ 机构明示",
                        "view_plausibility": f"核心观点 {r.get('核心观点数', 0)} 条 ({r.get('期限', '')})",
                        "date": r.get("发布日", ""),
                        "raw": r,
                    })
            except Exception:
                pass
        if not rows:
            alloc = read_json("config/allocation_views.json") or {}
            src_map = alloc.get("views") or alloc if isinstance(alloc, dict) else {}
            for k, v in src_map.items():
                if isinstance(v, dict):
                    rows.append({
                        "view_id": str(k),
                        "institution": v.get("institution", "配置基准档案"),
                        "topic": v.get("asset_class", str(k)),
                        "stance": v.get("stance", v.get("direction", "neutral")),
                        "source_type": "🏛️ 机构明示",
                        "view_plausibility": str(v.get("confidence", v.get("status", "active"))),
                        "date": str(v.get("updated_at", v.get("as_of", ""))),
                        "raw": v,
                    })
        self._views_cache = rows
        self.tbl_views_matrix.setRowCount(len(rows))
        for r, v in enumerate(rows):
            vals = [v.get("institution", ""), v.get("topic", ""), v.get("stance", ""), v.get("source_type", "🏛️ 机构明示"), v.get("view_plausibility", ""), v.get("date", "")]
            for c, val in enumerate(vals):
                self.tbl_views_matrix.setItem(r, c, QTableWidgetItem(str(val)))

    def _on_view_row_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._views_cache):
            v = self._views_cache[row]
            self.txt_view_detail.setPlainText(json.dumps(v.get("raw") or v, ensure_ascii=False, indent=2))

    def _populate_verifier_table(self, raw_out: str) -> int:
        """Extract verifier claim rows from JSON stdout (if present) and populate ``tbl_verifier``."""
        start, end = raw_out.find("{"), raw_out.rfind("}")
        if start == -1 or end <= start:
            return 0
        try:
            doc = json.loads(raw_out[start : end + 1])
        except Exception:
            return 0
        claims = (
            doc.get("claims")
            or doc.get("results")
            or (doc.get("data") or {}).get("claims")
            or (doc.get("data") or {}).get("results")
            or []
        )
        if not isinstance(claims, list) or not claims:
            return 0
        self.tbl_verifier.setRowCount(len(claims))
        for r, c_item in enumerate(claims):
            if not isinstance(c_item, dict):
                continue
            vals = [
                c_item.get("claim") or c_item.get("statement") or c_item.get("text") or "",
                c_item.get("metric_id") or c_item.get("metric") or "",
                c_item.get("observed") or c_item.get("actual") or c_item.get("value") or "",
                c_item.get("verdict") or c_item.get("status") or "",
                c_item.get("plausibility") or c_item.get("view_plausibility") or "",
            ]
            for c, val in enumerate(vals):
                self.tbl_verifier.setItem(r, c, QTableWidgetItem(str(val)))
        return len(claims)

    def _run_view_verifier(self) -> None:
        # Capture currently selected view_id on the UI thread before spawning worker.
        vid = ""
        cur_row = self.tbl_views_matrix.currentRow()
        if self._views_cache:
            pick_idx = cur_row if 0 <= cur_row < len(self._views_cache) else 0
            cand = str(self._views_cache[pick_idx].get("view_id", ""))
            if cand.startswith("VIEW-"):
                vid = cand

        def _job() -> str:
            if vid:
                res = run_subprocess(py_cmd("scripts/view_verifier.py", vid, "--mode", "all"), timeout=180.0)
                return res.output
            res = run_subprocess(py_cmd("ia_cli.py", "views", "list"), timeout=120.0)
            return res.output

        def _done(out: str, err: str | None) -> None:
            if err:
                self.txt_view_detail.setPlainText(f"执行失败: {err}")
                self.tabs.setCurrentIndex(1)
                return
            n_rows = self._populate_verifier_table(out or "")
            self.txt_view_detail.setPlainText(
                format_cli_output(out) or "验证完成（本地无 VIEW-* 机构档案时请先导入机构观点 JSON）"
            )
            self.tabs.setCurrentIndex(2 if n_rows > 0 else 1)

        self.ctx.run_bg("view_verifier", _job, _done)
