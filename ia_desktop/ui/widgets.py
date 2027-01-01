"""Reusable PySide6 desktop widgets: dual-axis TrendChartWidget, KPI card, and styled table."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHeaderView,
    QLabel,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)


def _clean_series(labels: list, values: list) -> tuple[list[str], list[float]]:
    clean_l: list[str] = []
    clean_v: list[float] = []
    lbls = list(labels or [])
    for idx, v in enumerate(values or []):
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fv):
            continue
        clean_v.append(fv)
        clean_l.append(str(lbls[idx]) if idx < len(lbls) else "")
    return clean_l, clean_v


class TrendChartWidget(QWidget):
    """QPainter 抗锯齿矢量折线走势图控件 (支持主/副双轴与悬停十字准线)"""

    def __init__(self, title: str = "市场趋势走势图", parent: QWidget | None = None):
        super().__init__(parent)
        self.title = title
        self.series: list[float] = []
        self.labels: list[str] = []
        self.setMinimumHeight(210)
        self.setMouseTracking(True)
        self._hover_idx = -1
        self.sec_series: list[float] = []
        self.sec_labels: list[str] = []
        self.sec_label = ""
        self.sec_unit = ""

    def set_data(self, title: str, labels: list, values: list) -> None:
        self.title = title
        self.labels, self.series = _clean_series(labels, values)
        self._hover_idx = -1
        self.update()

    def set_secondary_series(self, dates, values, label: str = "", unit: str = "") -> None:
        self.sec_labels, self.sec_series = _clean_series(dates, values)
        self.sec_label = label or ""
        self.sec_unit = unit or ""
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if len(self.series) >= 2:
            w = self.width()
            pad_l = 50
            pad_r = 56 if len(self.sec_series) >= 2 else 20
            cw = max(10, w - pad_l - pad_r)
            x = event.position().x()
            ratio = max(0.0, min(1.0, (x - pad_l) / cw))
            idx = round(ratio * (len(self.series) - 1))
            if idx != self._hover_idx:
                self._hover_idx = idx
                self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, QColor("#0F172A"))
        painter.setPen(QPen(QColor("#334155"), 1))
        painter.drawRoundedRect(1, 1, w - 2, h - 2, 8, 8)
        painter.setPen(QColor("#38BDF8"))
        painter.setFont(QFont("Microsoft YaHei UI", 10, QFont.Weight.Bold))
        painter.drawText(14, 24, self.title)
        if len(self.series) < 2:
            painter.setPen(QColor("#64748B"))
            painter.drawText(14, h // 2, "暂无足够时间序列数据（点击或选择指标加载）")
            return
        pad_l, pad_r, pad_t, pad_b = 50, (56 if len(self.sec_series) >= 2 else 20), 38, 28
        pw, ph = max(10, w - pad_l - pad_r), max(10, h - pad_t - pad_b)
        mn, mx = min(self.series), max(self.series)
        span = (mx - mn) or 1.0
        for i in range(4):
            gy = pad_t + ph * i / 3.0
            painter.setPen(QPen(QColor("#1E293B"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(pad_l, int(gy), w - pad_r, int(gy))
            val = mx - span * i / 3.0
            painter.setPen(QColor("#64748B"))
            painter.setFont(QFont("Microsoft YaHei UI", 8))
            painter.drawText(6, int(gy) + 4, f"{val:.2f}")
        pts = []
        n = len(self.series)
        for i, v in enumerate(self.series):
            px = pad_l + (pw * i / max(1, n - 1))
            py = pad_t + ph * (1.0 - (v - mn) / span)
            pts.append(QPointF(px, py))
        painter.setPen(QPen(QColor("#38BDF8"), 2.2))
        for i in range(len(pts) - 1):
            painter.drawLine(pts[i], pts[i + 1])
        painter.setBrush(QBrush(QColor("#10B981")))
        painter.setPen(QPen(QColor("#0F172A"), 1.5))
        for p in pts:
            painter.drawEllipse(p, 3.5, 3.5)
        if self.labels:
            painter.setPen(QColor("#94A3B8"))
            painter.setFont(QFont("Microsoft YaHei UI", 8))
            painter.drawText(pad_l, h - 8, str(self.labels[0]))
            painter.drawText(w - pad_r - 60, h - 8, str(self.labels[-1]))
        if len(self.sec_series) >= 2:
            smn, smx = min(self.sec_series), max(self.sec_series)
            sspan = (smx - smn) or 1.0
            painter.setPen(QColor("#10B981"))
            painter.setFont(QFont("Microsoft YaHei UI", 8))
            for i in range(4):
                gy = pad_t + ph * i / 3.0
                sval = smx - sspan * i / 3.0
                painter.drawText(w - pad_r + 6, int(gy) + 4, f"{sval:.2f}")
            spts = []
            sn = len(self.sec_series)
            for i, sv in enumerate(self.sec_series):
                px = pad_l + (pw * i / max(1, sn - 1))
                py = pad_t + ph * (1.0 - (sv - smn) / sspan)
                spts.append(QPointF(px, py))
            painter.setPen(QPen(QColor("#10B981"), 2.0, Qt.PenStyle.DashDotLine))
            for i in range(len(spts) - 1):
                painter.drawLine(spts[i], spts[i + 1])
            if self.sec_label:
                painter.setPen(QColor("#10B981"))
                painter.drawText(w - pad_r - 140, 24, f"副轴: {self.sec_label}")
        if 0 <= self._hover_idx < len(pts):
            hp = pts[self._hover_idx]
            painter.setPen(QPen(QColor("#94A3B8"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(hp.x()), pad_t, int(hp.x()), h - pad_b)
            painter.drawLine(pad_l, int(hp.y()), w - pad_r, int(hp.y()))
            dt = str(self.labels[self._hover_idx]) if self._hover_idx < len(self.labels) else ""
            tip = f"{dt} | 主: {self.series[self._hover_idx]:.2f}"
            if len(self.sec_series) >= 2:
                sec_idx = round(self._hover_idx * (len(self.sec_series) - 1) / max(1, len(self.series) - 1))
                sec_idx = max(0, min(len(self.sec_series) - 1, sec_idx))
                tip += f" | 副: {self.sec_series[sec_idx]:.2f}{self.sec_unit}"
            tip_font = QFont("Microsoft YaHei UI", 8)
            painter.setFont(tip_font)
            box_w = max(140, painter.fontMetrics().horizontalAdvance(tip) + 14)
            bx = min(max(pad_l, int(hp.x()) + 8), max(pad_l, w - box_w - 6))
            by = max(pad_t, int(hp.y()) - 26)
            painter.setBrush(QBrush(QColor("#0F172A")))
            painter.setPen(QPen(QColor("#38BDF8"), 1))
            painter.drawRoundedRect(bx, by, box_w, 22, 4, 4)
            painter.setPen(QColor("#F8FAFC"))
            painter.drawText(bx + 6, by + 15, tip)


def make_kpi_card(title: str, value: str, accent: str = "#38BDF8") -> tuple[QFrame, QLabel]:
    card = QFrame()
    card.setObjectName("Card")
    lay = QVBoxLayout(card)
    lay.setContentsMargins(16, 12, 16, 12)
    lbl_t = QLabel(title)
    lbl_t.setStyleSheet("color: #94A3B8; font-size: 12px; background: transparent;")
    lbl_v = QLabel(value)
    lbl_v.setStyleSheet(f"color: {accent}; font-size: 20px; font-weight: bold; background: transparent;")
    lay.addWidget(lbl_t)
    lay.addWidget(lbl_v)
    return card, lbl_v


def make_table(headers: list[str]) -> QTableWidget:
    tbl = QTableWidget(0, len(headers))
    tbl.setHorizontalHeaderLabels(headers)
    tbl.setAlternatingRowColors(True)
    tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    tbl.verticalHeader().setVisible(False)
    tbl.horizontalHeader().setStretchLastSection(True)
    tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    return tbl
