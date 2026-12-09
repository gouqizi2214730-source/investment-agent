"""Dark terminal QSS stylesheet and desktop icon resolution/generation."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from ia_desktop.core.paths import asset_path, user_data_dir

DARK_QSS = """
QWidget {
    background-color: #0B0F19;
    color: #E2E8F0;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#Sidebar {
    background-color: #111827;
    border-right: 1px solid #334155;
}
QFrame#Card {
    background-color: #1E293B;
    border: 1px solid #334155;
    border-radius: 10px;
}
QListWidget#NavList {
    background-color: #111827;
    border: none;
    outline: none;
    padding: 6px;
}
QListWidget#NavList::item {
    color: #94A3B8;
    padding: 12px 14px;
    margin: 3px 4px;
    border-radius: 8px;
}
QListWidget#NavList::item:selected {
    background-color: #1E293B;
    color: #38BDF8;
    border-left: 3px solid #38BDF8;
    font-weight: bold;
}
QListWidget#NavList::item:hover:!selected {
    background-color: #1A2234;
    color: #E2E8F0;
}
QPushButton {
    background-color: #1E293B;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton:hover {
    border-color: #38BDF8;
    color: #38BDF8;
}
QPushButton:disabled {
    background-color: #111827;
    color: #475569;
    border-color: #1E293B;
}
QPushButton#PrimaryBtn {
    background-color: #0284C7;
    border-color: #38BDF8;
    color: #FFFFFF;
}
QPushButton#PrimaryBtn:hover {
    background-color: #0369A1;
}
QPushButton#SuccessBtn {
    background-color: #059669;
    border-color: #10B981;
    color: #FFFFFF;
}
QPushButton#SuccessBtn:hover {
    background-color: #047857;
}
QPushButton#DangerBtn {
    background-color: #B91C1C;
    border-color: #F87171;
    color: #FFFFFF;
}
QPushButton#DangerBtn:hover {
    background-color: #991B1B;
}
QProgressBar {
    background-color: #0F172A;
    border: 1px solid #334155;
    border-radius: 6px;
    text-align: center;
    color: #F8FAFC;
    min-height: 20px;
}
QProgressBar::chunk {
    background-color: #0284C7;
    border-radius: 5px;
}
QTabWidget::pane {
    border: 1px solid #334155;
    border-radius: 8px;
    background-color: #0F172A;
}
QTabBar::tab {
    background-color: #1E293B;
    color: #94A3B8;
    padding: 8px 16px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    border: 1px solid #334155;
}
QTabBar::tab:selected {
    background-color: #0F172A;
    color: #38BDF8;
    border-bottom-color: #0F172A;
    font-weight: bold;
}
QTableWidget {
    background-color: #0F172A;
    alternate-background-color: #141E33;
    gridline-color: #1E293B;
    border: 1px solid #334155;
    border-radius: 8px;
    selection-background-color: #1D4ED8;
}
QHeaderView::section {
    background-color: #1E293B;
    color: #38BDF8;
    padding: 6px 8px;
    border: none;
    border-bottom: 1px solid #334155;
    font-weight: bold;
}
QLineEdit, QComboBox, QTextEdit, QPlainTextEdit {
    background-color: #0F172A;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 10px;
}
QLineEdit:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus {
    border-color: #38BDF8;
}
QScrollBar:vertical {
    background: #0B0F19;
    width: 10px;
}
QScrollBar::handle:vertical {
    background: #334155;
    border-radius: 5px;
}
"""


def generate_icon(target_path: str) -> str:
    """Generate a fallback multi-size Windows ``.ico`` file if bundled icon is missing."""
    out = Path(target_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        from scripts.generate_icon import build_icon

        build_icon().save(str(out), format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
        return str(out)
    except Exception:
        pass
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (256, 256), (15, 23, 42, 255))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((16, 16, 240, 240), radius=48, fill=(30, 41, 59, 255), outline=(56, 189, 248, 255), width=8)
        d.line([(56, 176), (108, 128), (144, 152), (200, 80)], fill=(56, 189, 248, 255), width=14)
        img.save(str(out), format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    except Exception:
        pass
    return str(out)


def resolve_icon_path() -> str:
    """Locate ``icon.ico`` across executable, ``_MEIPASS``, and source directories."""
    bases = [
        os.path.dirname(sys.executable),
        getattr(sys, "_MEIPASS", ""),
        str(Path(__file__).resolve().parent.parent.parent),
    ]
    for base in bases:
        if not base:
            continue
        for rel in (
            "app_icon_v031.ico",
            "icon.ico",
            os.path.join("assets", "icon.ico"),
            os.path.join("_internal", "assets", "icon.ico"),
        ):
            candidate = os.path.join(base, rel)
            if os.path.isfile(candidate):
                return candidate
    fallback = str(user_data_dir() / "app_icon_v031.ico")
    return generate_icon(fallback)


def load_app_icon():
    """Return a ``QIcon`` loaded from the desktop assets directory."""
    from PySide6.QtGui import QIcon

    for name in ("icon.ico", "icon.png"):
        p = asset_path(name)
        if p.exists():
            return QIcon(str(p))
    return QIcon()
