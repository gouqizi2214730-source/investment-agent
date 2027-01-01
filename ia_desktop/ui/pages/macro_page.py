"""Page 0: Global Macro Overview (real coverage matrix, KPI cards, filterable indicators, market trend chart & CN extended)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSplitter,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.core.paths import BASE_DIR, engine_root_dir
from ia_desktop.sources import cn_extended as cnext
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
        btn_pipe = QPushButton("🚀 运行 15 步管线")
        btn_pipe.setObjectName("SuccessBtn")
        btn_pipe.clicked.connect(lambda: self.ctx.start_weekly_pipeline(mode="parallel", generate_report=None))
        btn_resume = QPushButton("⚡ 补跑缺失步+周报")
        btn_resume.clicked.connect(
            lambda: self.ctx.start_weekly_pipeline(mode="parallel", generate_report=True, skip_fresh_today=True)
        )
        btn_ref = QPushButton("刷新宏观快照")
        btn_ref.setObjectName("PrimaryBtn")
        btn_ref.clicked.connect(self.load_data)
        hdr.addWidget(title)
        hdr.addStretch()
        hdr.addWidget(btn_pipe)
        hdr.addWidget(btn_resume)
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
        self.tbl_matrix = make_table(["经济体", "维度覆盖"])
        self.tbl_indicators = make_table(["经济体", "指标 ID", "名称", "最新值", "单位", "日期", "状态"])
        self.tbl_indicators.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_indicators.customContextMenuRequested.connect(self._on_indicator_context_menu)
        tabs.addTab(self.tbl_matrix, "经济体×维度覆盖矩阵")

        ind_w = QWidget()
        ind_lay = QVBoxLayout(ind_w)
        ind_lay.setContentsMargins(0, 6, 0, 0)
        ind_filter_bar = QHBoxLayout()
        self.ed_ind_filter = QLineEdit()
        self.ed_ind_filter.setPlaceholderText("🔍 按经济体 / 指标 ID / 名称 / 状态实时过滤（右键任意指标可一键追问）...")
        self.ed_ind_filter.textChanged.connect(self._filter_indicators_table)
        self.chk_ind_cb_only = QCheckBox("仅看五大央行实时指标")
        self.chk_ind_cb_only.toggled.connect(self._filter_indicators_table)
        self.chk_ind_bad_only = QCheckBox("仅看异常 / 缺失项")
        self.chk_ind_bad_only.toggled.connect(self._filter_indicators_table)
        b_inq_res = QPushButton("🔎 接地追问选中指标")
        b_inq_res.clicked.connect(lambda: self._trigger_selected_indicator_inquiry("research"))
        b_inq_his = QPushButton("📈 历史分位")
        b_inq_his.clicked.connect(lambda: self._trigger_selected_indicator_inquiry("history"))
        b_inq_ana = QPushButton("🕰️ 相似周期")
        b_inq_ana.clicked.connect(lambda: self._trigger_selected_indicator_inquiry("analog"))
        for w in (self.ed_ind_filter, self.chk_ind_cb_only, self.chk_ind_bad_only, b_inq_res, b_inq_his, b_inq_ana):
            ind_filter_bar.addWidget(w, 1 if w is self.ed_ind_filter else 0)
        ind_lay.addLayout(ind_filter_bar)
        ind_lay.addWidget(self.tbl_indicators, 1)
        tabs.addTab(ind_w, "美/中/欧/日/全球/港主要宏观指标")

        mkt_w = QWidget()
        mkt_lay = QVBoxLayout(mkt_w)
        self.tbl_market = make_table(["资产/指标", "最新", "1m 变化", "3m 变化", "1y 变化", "5y 变化"])
        self.tbl_market.cellClicked.connect(self._on_market_row_clicked)
        self.tbl_market.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_market.customContextMenuRequested.connect(self._on_market_context_menu)
        self.trend_chart = TrendChartWidget("市场趋势走势图 (点击上方资产行切换，右键资产可联动追问)")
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

        cn_w = QWidget()
        cn_lay = QVBoxLayout(cn_w)
        cn_top = QHBoxLayout()
        self.lbl_cn_ext_summary = QLabel("正在加载 A 股市场广度、行业资金、宽基 ETF、中债曲线与央行逆回购动态...")
        self.lbl_cn_ext_summary.setWordWrap(True)
        self.lbl_cn_ext_summary.setStyleSheet("color: #E2E8F0; font-size: 13px;")
        btn_ref_cn = QPushButton("🔄 实时刷新 A 股扩展指标")
        btn_ref_cn.setObjectName("PrimaryBtn")
        btn_ref_cn.clicked.connect(self._refresh_cn_extended_live)
        cn_top.addWidget(self.lbl_cn_ext_summary, 1)
        cn_top.addWidget(btn_ref_cn)
        cn_lay.addLayout(cn_top)
        cn_split = QSplitter(Qt.Orientation.Horizontal)
        self.tbl_cn_sectors = make_table(["行业板块", "涨跌幅", "主力净流(亿)", "净占比", "成交额(亿)"])
        self.tbl_cn_etfs = make_table(["代码", "宽基 ETF", "最新价", "涨跌幅", "估算份额(亿份)", "规模(亿)", "主力净流(亿)"])
        cn_split.addWidget(self.tbl_cn_sectors)
        cn_split.addWidget(self.tbl_cn_etfs)
        cn_split.setSizes([520, 580])
        cn_lay.addWidget(cn_split, 1)
        tabs.addTab(cn_w, "🇨🇳 A股广度・行业资金・ETF・中美利差")

        lay.addWidget(tabs, 1)

    def _populate_real_coverage_matrix(self, raw_snap: dict[str, Any] | None, reg: dict[str, Any], workbench_data: Any) -> None:
        if raw_snap and reg and workbench_data and hasattr(workbench_data, "economy_dimension_matrix"):
            try:
                mat = workbench_data.economy_dimension_matrix(raw_snap, reg)
                acs = mat.get("asset_classes") or []
                rows = mat.get("rows") or []
                headers = ["经济体"] + [str(a) for a in acs] + ["综合覆盖率"]
                self.tbl_matrix.setColumnCount(len(headers))
                self.tbl_matrix.setHorizontalHeaderLabels(headers)
                self.tbl_matrix.setRowCount(len(rows))
                for r, row in enumerate(rows):
                    present_sum, active_sum = 0, 0
                    vals = [str(row.get("经济体", ""))]
                    for ac in acs:
                        cell_s = str(row.get(ac, "—"))
                        vals.append(cell_s)
                        if "/" in cell_s:
                            p_s, a_s = cell_s.split("/", 1)
                            try:
                                present_sum += int(p_s)
                                active_sum += int(a_s)
                            except ValueError:
                                pass
                    pct_s = f"{present_sum}/{active_sum} ({present_sum * 100 // active_sum}%)" if active_sum else "—"
                    vals.append(pct_s)
                    for c, val in enumerate(vals):
                        self.tbl_matrix.setItem(r, c, QTableWidgetItem(val))
                return
            except Exception:
                pass
        # Honest empty state when no snapshot exists yet (never fake 100% checkmarks!)
        self.tbl_matrix.setColumnCount(2)
        self.tbl_matrix.setHorizontalHeaderLabels(["状态", "说明"])
        self.tbl_matrix.setRowCount(1)
        self.tbl_matrix.setItem(0, 0, QTableWidgetItem("尚无研究快照"))
        self.tbl_matrix.setItem(0, 1, QTableWidgetItem("点击右上角「🚀 运行 15 步采集管线」生成当日研究快照后，此处自动展示真实经济体×维度覆盖率。"))

    def load_data(self) -> None:
        workbench_data = get_workbench_data()
        data_sources = get_data_sources()
        eng_root = engine_root_dir()
        raw_snap = None
        reg: dict[str, Any] = {"metrics": [], "by_id": {}}
        snap: dict[str, Any] = {}
        if workbench_data and hasattr(workbench_data, "latest_snapshot"):
            try:
                raw_snap, _ = workbench_data.latest_snapshot(str(eng_root))
                if not raw_snap and BASE_DIR != eng_root:
                    raw_snap, _ = workbench_data.latest_snapshot(str(BASE_DIR))
                reg = workbench_data.load_registry(str(eng_root)) if hasattr(workbench_data, "load_registry") else reg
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
                        for r in workbench_data.market_window_rows(raw_snap, reg, root=str(eng_root))[:40]:
                            mid = r.get("ID", "")
                            series_vals, series_dates = [], []
                            if mid and hasattr(workbench_data, "metric_series"):
                                try:
                                    s_info = workbench_data.metric_series(mid, snapshot=raw_snap, root=str(eng_root)) or {}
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
                                "series": series_vals,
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
                        "is_cb": True,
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

        self.kpi_date.setText(str(snap.get("snapshot_date") or snap.get("date") or "未生成快照"))
        gate = snap.get("gate_a_status") or snap.get("gate_a") or ("仅央行缓存" if cb_metrics else "待采集")
        self.kpi_gate.setText(str(gate))
        gate_color = "#10B981" if "PASS" in str(gate).upper() else ("#F59E0B" if "DEGRADED" in str(gate).upper() or "缓存" in str(gate) else "#F43F5E")
        self.kpi_gate.setStyleSheet(f"color: {gate_color}; font-size: 20px; font-weight: bold; background: transparent;")

        indicators = snap.get("indicators") or []
        if isinstance(indicators, dict):
            indicators = [{"id": k, **v} if isinstance(v, dict) else {"id": k, "value": v} for k, v in indicators.items()]
        missing_cnt = sum(1 for x in indicators if x.get("status") in ("missing", "degraded", "error") or x.get("value") is None)
        self.kpi_total.setText(f"{len(indicators)} 项")
        self.kpi_missing.setText(f"{missing_cnt} 项")

        self._populate_real_coverage_matrix(raw_snap, reg, workbench_data)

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

        mkt_rows = snap.get("market_windows") or []
        self._mkt_cache = mkt_rows
        self.tbl_market.setRowCount(len(mkt_rows))
        for r, row in enumerate(mkt_rows):
            vals = [row.get("name", ""), row.get("latest", ""), row.get("1m", ""), row.get("3m", ""), row.get("1y", ""), row.get("5y", "")]
            for c, v in enumerate(vals):
                self.tbl_market.setItem(r, c, QTableWidgetItem(str(v)))
        if mkt_rows:
            self._on_market_row_clicked(0, 0)
        else:
            self.trend_chart.set_data("暂无市场走势数据（请先运行采集管线）", [], [])
        self.sec_combo.blockSignals(True)
        self.sec_combo.clear()
        self.sec_combo.addItem("无 (仅主轴)", "")
        for idx, m in enumerate(mkt_rows):
            self.sec_combo.addItem(str(m.get("name", f"指标{idx}")), idx)
        self.sec_combo.blockSignals(False)
        self._render_cn_extended(cnext.load_latest_cn_extended())

    def _render_cn_extended(self, doc: dict[str, Any] | None) -> None:
        if not isinstance(doc, dict) or not doc:
            self.lbl_cn_ext_summary.setText(
                "尚无 A 股扩展快照。点击右侧「🔄 实时刷新 A 股扩展指标」或运行第 2 步 A 股采集后，将在此展示全 A 涨跌广度、20 大行业主力净流、6 大宽基 ETF 份额规模、10Y 中债/中美利差及央行逆回购动态。"
            )
            self.tbl_cn_sectors.setRowCount(0)
            self.tbl_cn_etfs.setRowCount(0)
            return

        parts: list[str] = []
        br = doc.get("breadth") or {}
        if br:
            parts.append(
                f"📊 全A广度: 上涨 {br.get('total_advancers')} / 下跌 {br.get('total_decliners')} / 平 {br.get('total_unchanged')} "
                f"(上涨占比 {br.get('adv_pct')}%, 涨跌比 {br.get('adv_dec_ratio')})"
            )
        bs = doc.get("bond_spreads") or {}
        if bs:
            parts.append(
                f"🏦 中债/中美利差 ({bs.get('date')}): 10Y中债={bs.get('cn_10y')}% | 10Y美债={bs.get('us_10y')}% | "
                f"中美10Y利差={bs.get('cn_us_10y_spread_bp')}bp | 中债10Y-2Y={bs.get('cn_10y_2y_bp')}bp"
            )
        ef = doc.get("etf_flows") or {}
        if ef and ef.get("total_net_main_inflow_yi") is not None:
            parts.append(f"💰 6大宽基ETF合计主力净流: {ef.get('total_net_main_inflow_yi'):+.2f} 亿元 (总规模 {ef.get('total_market_cap_yi')} 亿)")
        elif ef and ef.get("total_market_cap_yi") is not None:
            parts.append(f"💰 6大宽基ETF总规模: {ef.get('total_market_cap_yi')} 亿元 ({ef.get('count')}只)")
        omo = (doc.get("pboc_omo") or {}).get("latest") or {}
        if omo:
            amt_s = f", 投放{omo['amount_yi']}亿" if omo.get("amount_yi") is not None else ""
            parts.append(f"🏛️ 央行最新逆回购 ({omo.get('date')}): {omo.get('tenor')} 利率 {omo.get('rate')}%{amt_s}")
        self.lbl_cn_ext_summary.setText("   |   ".join(parts) if parts else f"已更新时间: {doc.get('generated_at', '')}")

        sectors = ((doc.get("sector_flows") or {}).get("sectors")) or []
        self.tbl_cn_sectors.setRowCount(len(sectors))
        for r, s in enumerate(sectors):
            net_v = float(s.get("net_inflow_yi") or 0.0)
            pct_v = s.get("pct_chg")
            vals = [
                s.get("name", ""),
                f"{pct_v:+.2f}%" if isinstance(pct_v, (int, float)) else "—",
                f"{net_v:+.2f}",
                f"{s['net_ratio_pct']:+.2f}%" if isinstance(s.get("net_ratio_pct"), (int, float)) else "—",
                f"{s['turnover_yi']:.2f}" if isinstance(s.get("turnover_yi"), (int, float)) else "—",
            ]
            fg = QColor("#34D399") if net_v > 0 else (QColor("#FB7185") if net_v < 0 else QColor("#E2E8F0"))
            for c, txt in enumerate(vals):
                it = QTableWidgetItem(str(txt))
                if c in (1, 2, 3):
                    it.setForeground(fg)
                self.tbl_cn_sectors.setItem(r, c, it)

        etfs = ((doc.get("etf_flows") or {}).get("etfs")) or []
        self.tbl_cn_etfs.setRowCount(len(etfs))
        for r, e in enumerate(etfs):
            net_e = float(e.get("net_main_inflow_yi") or 0.0)
            pct_e = e.get("pct_chg")
            vals = [
                e.get("code", ""),
                e.get("name", ""),
                f"{e['price']:.3f}" if isinstance(e.get("price"), (int, float)) else "—",
                f"{pct_e:+.2f}%" if isinstance(pct_e, (int, float)) else "—",
                f"{e['est_shares_yi']:.2f}" if isinstance(e.get("est_shares_yi"), (int, float)) else "—",
                f"{e['market_cap_yi']:.2f}" if isinstance(e.get("market_cap_yi"), (int, float)) else "—",
                f"{net_e:+.2f}" if e.get("net_main_inflow_yi") is not None else "—",
            ]
            fg = QColor("#34D399") if net_e > 0 else (QColor("#FB7185") if net_e < 0 else QColor("#E2E8F0"))
            for c, txt in enumerate(vals):
                it = QTableWidgetItem(str(txt))
                if c in (3, 6):
                    it.setForeground(fg)
                self.tbl_cn_etfs.setItem(r, c, it)

    def _refresh_cn_extended_live(self) -> None:
        self.lbl_cn_ext_summary.setText("正在实时拉取东财全A涨跌广度、20大行业资金、6大宽基ETF、中债收益率及人民银行逆回购公告...")

        def _fetch_cn_ext() -> str:
            _path, doc = cnext.save_cn_extended_snapshot()
            return json.dumps(doc or {}, ensure_ascii=False)

        def _done_cn_ext(raw_doc: str, err: str | None) -> None:
            if err:
                self.lbl_cn_ext_summary.setText(f"拉取 A 股扩展指标失败: {err}")
                return
            doc: dict[str, Any] = {}
            if isinstance(raw_doc, dict):
                doc = raw_doc
            elif isinstance(raw_doc, str) and raw_doc.strip():
                try:
                    parsed = json.loads(raw_doc)
                    if isinstance(parsed, dict):
                        doc = parsed
                except Exception:
                    doc = cnext.load_latest_cn_extended()
            else:
                doc = cnext.load_latest_cn_extended()
            self._render_cn_extended(doc)

        self.ctx.run_bg("刷新A股扩展指标", _fetch_cn_ext, _done_cn_ext)

    def _selected_indicator_pair(self) -> tuple[str, str]:
        row = self.tbl_indicators.currentRow()
        if 0 <= row < self.tbl_indicators.rowCount():
            id_it = self.tbl_indicators.item(row, 1)
            nm_it = self.tbl_indicators.item(row, 2)
            return (id_it.text().strip() if id_it else ""), (nm_it.text().strip() if nm_it else "")
        return "UST_10Y", "10Y美债收益率"

    def _trigger_selected_indicator_inquiry(self, action: str) -> None:
        mid, name = self._selected_indicator_pair()
        if self.ctx.run_metric_inquiry is not None and mid:
            self.ctx.run_metric_inquiry(mid, name, action)

    def _show_inquiry_menu(self, global_pos: Any, mid: str, name: str) -> None:
        if not mid or self.ctx.run_metric_inquiry is None:
            return
        menu = QMenu(self)
        a_res = QAction(f"🔎 零网络接地追问: {name} ({mid})", self)
        a_res.triggered.connect(lambda: self.ctx.run_metric_inquiry(mid, name, "research"))
        a_his = QAction(f"📈 查看历史序列与分位数: {mid}", self)
        a_his.triggered.connect(lambda: self.ctx.run_metric_inquiry(mid, name, "history"))
        a_ana = QAction("🕰️ 历史相似宏观时期对照 (analog)", self)
        a_ana.triggered.connect(lambda: self.ctx.run_metric_inquiry(mid, name, "analog"))
        menu.addAction(a_res)
        menu.addAction(a_his)
        menu.addAction(a_ana)
        menu.exec(global_pos)

    def _on_indicator_context_menu(self, pos: Any) -> None:
        idx = self.tbl_indicators.indexAt(pos)
        if idx.isValid():
            self.tbl_indicators.selectRow(idx.row())
        mid, name = self._selected_indicator_pair()
        self._show_inquiry_menu(self.tbl_indicators.viewport().mapToGlobal(pos), mid, name)

    def _on_market_context_menu(self, pos: Any) -> None:
        idx = self.tbl_market.indexAt(pos)
        row = idx.row() if idx.isValid() else self.tbl_market.currentRow()
        if 0 <= row < self.tbl_market.rowCount():
            self.tbl_market.selectRow(row)
            nm_it = self.tbl_market.item(row, 0)
            label = nm_it.text().strip() if nm_it else ""
            m = re.search(r"\(([A-Za-z0-9_=^-]+)\)", label)
            mid = m.group(1) if m else label.split()[0]
            self._show_inquiry_menu(self.tbl_market.viewport().mapToGlobal(pos), mid, label)

    def _on_market_row_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._mkt_cache):
            item = self._mkt_cache[row]
            series = item.get("series") or []
            labels = item.get("dates") or [f"T-{len(series) - 1 - i}" for i in range(len(series))]
            self.trend_chart.set_data(f"{item.get('name', '资产')} 走势", labels, series)

    def _on_secondary_changed(self) -> None:
        idx = self.sec_combo.currentData()
        if idx == "" or idx is None or not (0 <= int(idx) < len(self._mkt_cache)):
            self.trend_chart.set_secondary_series([], [], "", "")
            return
        item = self._mkt_cache[int(idx)]
        series = item.get("series") or []
        labels = item.get("dates") or [f"T-{len(series) - 1 - i}" for i in range(len(series))]
        self.trend_chart.set_secondary_series(labels, series, str(item.get("name", "")), str(item.get("unit", "")))

    def _filter_indicators_table(self) -> None:
        kw = self.ed_ind_filter.text().strip().lower()
        bad_only = self.chk_ind_bad_only.isChecked()
        cb_only = self.chk_ind_cb_only.isChecked()
        cb_prefixes = ("hkma_", "boj_", "fed_", "ecb_", "eurostat_", "bis_", "imf_")
        for r in range(self.tbl_indicators.rowCount()):
            row_texts = [
                (self.tbl_indicators.item(r, c).text().lower() if self.tbl_indicators.item(r, c) else "")
                for c in range(self.tbl_indicators.columnCount())
            ]
            mid_txt = row_texts[1] if len(row_texts) > 1 else ""
            status_txt = row_texts[6] if len(row_texts) > 6 else ""
            val_txt = row_texts[3] if len(row_texts) > 3 else ""
            is_bad = status_txt in ("missing", "degraded", "error") or val_txt in ("missing", "none", "")
            is_cb = mid_txt.startswith(cb_prefixes)
            match_kw = not kw or any(kw in t for t in row_texts)
            match_bad = not bad_only or is_bad
            match_cb = not cb_only or is_cb
            self.tbl_indicators.setRowHidden(r, not (match_kw and match_bad and match_cb))
