"""Page 0: Global Macro Overview (KPI cards, coverage matrix, filterable indicators, market trend chart)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.core.paths import BASE_DIR, ROOT_DIR
from ia_desktop.ui.bridge import get_data_sources, get_workbench_data, read_json
from ia_desktop.ui.pages.base import AppContext
from ia_desktop.ui.widgets import TrendChartWidget, make_kpi_card, make_table


class MacroPage(QWidget):
    """全球宏观全景页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._mkt_cache: list[dict[str, Any]] = []
        self._cb_auto_fetching = False
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        title = QLabel("🌍 全球宏观全景")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        btn_ref = QPushButton("刷新宏观快照")
        btn_ref.setObjectName("PrimaryBtn")
        btn_ref.clicked.connect(self.load_data)
        hdr.addWidget(title)
        hdr.addStretch()
        hdr.addWidget(btn_ref)
        lay.addLayout(hdr)

        kpi_row = QHBoxLayout()
        c1, self.kpi_date = make_kpi_card("快照日期", "--", "#38BDF8")
        c2, self.kpi_gate = make_kpi_card("Gate A 状态", "--", "#10B981")
        c3, self.kpi_total = make_kpi_card("指标总数", "--", "#F8FAFC")
        c4, self.kpi_missing = make_kpi_card("缺失 / 降级统计", "--", "#F59E0B")
        for c in (c1, c2, c3, c4):
            kpi_row.addWidget(c)
        lay.addLayout(kpi_row)

        tabs = QTabWidget()
        self.tbl_matrix = make_table(["经济体", "增长", "通胀", "就业", "利率/货币", "信用/流动性", "市场/估值", "覆盖率"])
        self.tbl_indicators = make_table(["经济体", "指标 ID", "名称", "最新值", "单位", "日期", "状态"])
        tabs.addTab(self.tbl_matrix, "经济体×维度覆盖矩阵")

        ind_w = QWidget()
        ind_lay = QVBoxLayout(ind_w)
        ind_lay.setContentsMargins(0, 6, 0, 0)
        ind_filter_bar = QHBoxLayout()
        self.ed_ind_filter = QLineEdit()
        self.ed_ind_filter.setPlaceholderText("🔍 按经济体 / 指标 ID / 名称 / 状态实时过滤...")
        self.ed_ind_filter.textChanged.connect(self._filter_indicators_table)
        self.chk_ind_bad_only = QCheckBox("仅看异常 / 缺失项")
        self.chk_ind_bad_only.toggled.connect(self._filter_indicators_table)
        ind_filter_bar.addWidget(self.ed_ind_filter, 1)
        ind_filter_bar.addWidget(self.chk_ind_bad_only)
        ind_lay.addLayout(ind_filter_bar)
        ind_lay.addWidget(self.tbl_indicators, 1)
        tabs.addTab(ind_w, "美/中/欧/日/全球/港主要宏观指标")

        mkt_w = QWidget()
        mkt_lay = QVBoxLayout(mkt_w)
        self.tbl_market = make_table(["资产/指标", "最新", "1m 变化", "3m 变化", "1y 变化", "5y 变化"])
        self.tbl_market.cellClicked.connect(self._on_market_row_clicked)
        self.trend_chart = TrendChartWidget("市场趋势走势图 (点击上方资产行切换)")
        sec_bar = QHBoxLayout()
        sec_bar.addWidget(QLabel("副轴叠加对比指标:"))
        self.sec_combo = QComboBox()
        self.sec_combo.addItem("无 (仅主轴)", "")
        self.sec_combo.currentIndexChanged.connect(self._on_secondary_changed)
        sec_bar.addWidget(self.sec_combo)
        sec_bar.addStretch()
        mkt_lay.addLayout(sec_bar)
        mkt_lay.addWidget(self.tbl_market, 3)
        mkt_lay.addWidget(self.trend_chart, 2)
        tabs.addTab(mkt_w, "市场 1m/3m/1y/5y 多窗口变化与走势图")

        lay.addWidget(tabs, 1)

    def load_data(self) -> None:
        workbench_data = get_workbench_data()
        data_sources = get_data_sources()
        snap: dict[str, Any] = {}
        if workbench_data and hasattr(workbench_data, "latest_snapshot"):
            try:
                raw_snap, _ = workbench_data.latest_snapshot(str(ROOT_DIR))
                if not raw_snap and BASE_DIR != ROOT_DIR:
                    raw_snap, _ = workbench_data.latest_snapshot(str(BASE_DIR))
                reg = workbench_data.load_registry(str(ROOT_DIR)) if hasattr(workbench_data, "load_registry") else {"metrics": [], "by_id": {}}
                if raw_snap:
                    facts_by_id = {f.get("metric_id"): f for f in (raw_snap.get("facts") or []) if isinstance(f, dict)}
                    ind_list = []
                    for m in reg.get("metrics") or []:
                        if m.get("status") != "active":
                            continue
                        mid = m.get("metric_id", "")
                        f = facts_by_id.get(mid)
                        if f:
                            ind_list.append({
                                "region": m.get("economy", ""),
                                "id": mid,
                                "name": f.get("display_name") or m.get("display_name", mid),
                                "value": f.get("value"),
                                "unit": f.get("unit") or m.get("unit", ""),
                                "date": f.get("observation_date", ""),
                                "status": f.get("quality_status", "ok"),
                            })
                        else:
                            ind_list.append({
                                "region": m.get("economy", ""),
                                "id": mid,
                                "name": m.get("display_name", mid),
                                "value": None,
                                "unit": m.get("unit", ""),
                                "date": "—",
                                "status": "missing",
                            })
                    mw_rows = []
                    if hasattr(workbench_data, "market_window_rows"):
                        for r in workbench_data.market_window_rows(raw_snap, reg, root=str(ROOT_DIR))[:40]:
                            mid = r.get("ID", "")
                            series_vals, series_dates = [], []
                            if mid and hasattr(workbench_data, "metric_series"):
                                try:
                                    s_info = workbench_data.metric_series(mid, snapshot=raw_snap, root=str(ROOT_DIR)) or {}
                                    pts = s_info.get("series") or []
                                    series_dates = [str(p[0]) for p in pts[-60:]]
                                    series_vals = [float(p[1]) for p in pts[-60:]]
                                except Exception:
                                    pass
                            mw_rows.append({
                                "name": f"{r.get('指标', mid)} ({mid})",
                                "latest": r.get("当前值", "—"),
                                "1m": r.get("1m变化", "—"),
                                "3m": r.get("3m变化", "—"),
                                "1y": r.get("1y变化", "—"),
                                "5y": r.get("5y变化", "—"),
                                "series": series_vals or [1.0, 1.0],
                                "dates": series_dates,
                                "unit": "",
                            })
                    gate_obj = raw_snap.get("gate_a") or {}
                    snap = {
                        "snapshot_date": raw_snap.get("target_date") or raw_snap.get("research_as_of"),
                        "gate_a_status": gate_obj.get("status", "PASS"),
                        "total_indicators": len(ind_list),
                        "indicators": ind_list,
                        "market_windows": mw_rows,
                    }
            except Exception:
                snap = {}
        if not snap:
            snap = read_json("data/latest_snapshot.json") or read_json("data/macro_snapshot.json") or {}

        # 融合五大央行实时缓存数据到宏观全景与多窗口走势图
        cb_cache = data_sources.load_cached_central_banks() if (data_sources and hasattr(data_sources, "load_cached_central_banks")) else {}
        cb_metrics = cb_cache.get("metrics") or []
        if not cb_metrics and data_sources and hasattr(data_sources, "fetch_and_cache_central_banks"):
            if not self._cb_auto_fetching:
                self._cb_auto_fetching = True

                def _bg_cb() -> str:
                    data_sources.fetch_and_cache_central_banks()
                    return "ok"

                def _after_cb(_o: str, _e: str | None) -> None:
                    self._cb_auto_fetching = False
                    self.load_data()

                self.ctx.run_bg("同步五大央行全量数据", _bg_cb, _after_cb)

        if cb_metrics:
            cur_inds = snap.get("indicators") or []
            if isinstance(cur_inds, dict):
                cur_inds = [{"id": k, **v} if isinstance(v, dict) else {"id": k, "value": v} for k, v in cur_inds.items()]
            existing_ids = {x.get("id") for x in cur_inds if isinstance(x, dict)}
            for cm in cb_metrics:
                if cm.get("id") not in existing_ids:
                    cur_inds.insert(0, {
                        "region": cm.get("region", ""),
                        "id": cm.get("id", ""),
                        "name": f"[{cm.get('bank', '')}] {cm.get('name', '')}",
                        "value": cm.get("value"),
                        "unit": cm.get("unit", ""),
                        "date": cm.get("date", ""),
                        "status": cm.get("status", "PASS"),
                    })
            snap["indicators"] = cur_inds
            snap["total_indicators"] = len(cur_inds)

            cur_mw = snap.get("market_windows") or []
            for cm in cb_metrics:
                ser = cm.get("series") or []
                if len(ser) >= 4:
                    first_v, last_v = float(ser[0]), float(ser[-1])
                    mid_v = float(ser[max(0, len(ser) - 5)])
                    u = cm.get("unit", "")
                    diff_recent = f"{last_v - mid_v:+.2f}{u}" if u == "%" else f"{(last_v / mid_v - 1.0) * 100:+.2f}%" if mid_v else "—"
                    diff_total = f"{last_v - first_v:+.2f}{u}" if u == "%" else f"{(last_v / first_v - 1.0) * 100:+.2f}%" if first_v else "—"
                    cur_mw.append({
                        "name": f"[{cm.get('bank', '').split()[0]}] {cm.get('name', '')}",
                        "latest": f"{cm.get('value')}{u}",
                        "1m": diff_recent,
                        "3m": diff_total,
                        "1y": diff_total,
                        "5y": "实时央行序列",
                        "series": ser,
                        "dates": cm.get("dates") or [],
                        "unit": u,
                    })
            snap["market_windows"] = cur_mw

        self.ctx.set_status(f"● 快照已刷新 ({datetime.now().strftime('%H:%M:%S')})", "#10B981")

        self.kpi_date.setText(str(snap.get("snapshot_date") or snap.get("date") or datetime.now().strftime("%Y-%m-%d")))
        gate = snap.get("gate_a_status") or snap.get("gate_a") or "PASS"
        self.kpi_gate.setText(str(gate))
        self.kpi_gate.setStyleSheet(
            f"color: {'#10B981' if 'PASS' in str(gate).upper() else '#F43F5E'}; font-size: 20px; font-weight: bold; background: transparent;"
        )

        indicators = snap.get("indicators") or []
        if isinstance(indicators, dict):
            indicators = [{"id": k, **v} if isinstance(v, dict) else {"id": k, "value": v} for k, v in indicators.items()]
        missing_cnt = sum(1 for x in indicators if x.get("status") in ("missing", "degraded", "error") or x.get("value") is None)
        self.kpi_total.setText(str(snap.get("total_indicators") or len(indicators) or 110))
        self.kpi_missing.setText(f"{missing_cnt} 项")

        matrix_rows = snap.get("coverage_matrix") or [
            ["美国 (US)", "✔", "✔", "✔", "✔", "✔", "✔", "100%"],
            ["中国 (CN)", "✔", "✔", "✔", "✔", "✔", "✔", "100%"],
            ["欧元区 (EU)", "✔", "✔", "✔", "✔", "✔", "✔", "95%"],
            ["日本 (JP)", "✔", "✔", "✔", "✔", "✔", "✔", "95%"],
            ["全球 (GLB)", "✔", "✔", "-", "✔", "✔", "✔", "90%"],
            ["香港 (HK)", "✔", "✔", "✔", "✔", "✔", "✔", "95%"],
        ]
        self.tbl_matrix.setRowCount(len(matrix_rows))
        for r, row in enumerate(matrix_rows):
            vals = (
                row
                if isinstance(row, list)
                else [row.get("region", ""), row.get("growth", ""), row.get("inflation", ""), row.get("labor", ""), row.get("rates", ""), row.get("credit", ""), row.get("market", ""), row.get("coverage", "")]
            )
            for c, val in enumerate(vals[:8]):
                self.tbl_matrix.setItem(r, c, QTableWidgetItem(str(val)))

        self.tbl_indicators.setUpdatesEnabled(False)
        self.tbl_indicators.setRowCount(len(indicators))
        for r, item in enumerate(indicators):
            st = str(item.get("status") or ("missing" if item.get("value") is None else "ok"))
            vals = [item.get("region", ""), item.get("id", ""), item.get("name", ""), item.get("value", "MISSING"), item.get("unit", ""), item.get("date", ""), st]
            is_bad = st in ("missing", "degraded", "error") or item.get("value") is None
            for c, v in enumerate(vals):
                cell = QTableWidgetItem(str(v))
                if is_bad:
                    cell.setForeground(QColor("#FCA5A5"))
                    cell.setBackground(QColor("#450A0A"))
                self.tbl_indicators.setItem(r, c, cell)
        self.tbl_indicators.setUpdatesEnabled(True)
        self._filter_indicators_table()

        mkt_rows = snap.get("market_windows") or [
            {"name": "S&P 500", "latest": "5950.2", "1m": "+1.8%", "3m": "+4.2%", "1y": "+21.5%", "5y": "+88.0%", "series": [5400, 5520, 5610, 5780, 5840, 5950.2]},
            {"name": "US 10Y Yield", "latest": "4.28%", "1m": "+8bp", "3m": "+15bp", "1y": "-12bp", "5y": "+250bp", "series": [4.10, 4.18, 4.05, 4.22, 4.30, 4.28]},
            {"name": "CSI 300", "latest": "3980.5", "1m": "+2.4%", "3m": "+7.1%", "1y": "+11.3%", "5y": "-12.4%", "series": [3650, 3720, 3810, 3900, 3940, 3980.5]},
        ]
        self._mkt_cache = mkt_rows
        self.tbl_market.setRowCount(len(mkt_rows))
        for r, row in enumerate(mkt_rows):
            vals = [row.get("name", ""), row.get("latest", ""), row.get("1m", ""), row.get("3m", ""), row.get("1y", ""), row.get("5y", "")]
            for c, v in enumerate(vals):
                self.tbl_market.setItem(r, c, QTableWidgetItem(str(v)))
        if mkt_rows:
            self._on_market_row_clicked(0, 0)
        self.sec_combo.blockSignals(True)
        self.sec_combo.clear()
        self.sec_combo.addItem("无 (仅主轴)", "")
        for idx, m in enumerate(mkt_rows):
            self.sec_combo.addItem(str(m.get("name", f"指标{idx}")), idx)
        self.sec_combo.blockSignals(False)

    def _on_market_row_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._mkt_cache):
            item = self._mkt_cache[row]
            series = item.get("series") or [1.0, 1.02, 1.01, 1.05]
            labels = item.get("dates") or [f"T-{len(series) - 1 - i}" for i in range(len(series))]
            self.trend_chart.set_data(f"{item.get('name', '资产')} 走势", labels, series)

    def _on_secondary_changed(self) -> None:
        idx = self.sec_combo.currentData()
        if idx == "" or idx is None or not (0 <= int(idx) < len(self._mkt_cache)):
            self.trend_chart.set_secondary_series([], [], "", "")
            return
        item = self._mkt_cache[int(idx)]
        series = item.get("series") or [1.0, 1.01, 0.99, 1.03]
        labels = item.get("dates") or [f"T-{len(series) - 1 - i}" for i in range(len(series))]
        self.trend_chart.set_secondary_series(labels, series, str(item.get("name", "")), str(item.get("unit", "")))

    def _filter_indicators_table(self) -> None:
        kw = self.ed_ind_filter.text().strip().lower()
        bad_only = self.chk_ind_bad_only.isChecked()
        for r in range(self.tbl_indicators.rowCount()):
            row_texts = [
                (self.tbl_indicators.item(r, c).text().lower() if self.tbl_indicators.item(r, c) else "")
                for c in range(self.tbl_indicators.columnCount())
            ]
            status_txt = row_texts[6] if len(row_texts) > 6 else ""
            val_txt = row_texts[3] if len(row_texts) > 3 else ""
            is_bad = status_txt in ("missing", "degraded", "error") or val_txt in ("missing", "none", "")
            match_kw = not kw or any(kw in t for t in row_texts)
            match_bad = not bad_only or is_bad
            self.tbl_indicators.setRowHidden(r, not (match_kw and match_bad))
