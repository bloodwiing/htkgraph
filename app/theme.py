from __future__ import annotations

import os

from PySide6 import QtWidgets as QW
from PySide6.QtGui import QColor


_THEME_DIR = os.path.dirname(os.path.abspath(__file__))
_CHECK_ICON = os.path.join(_THEME_DIR, "resources", "check.svg").replace("\\", "/")


# ---- surfaces ----
BG_APP    = "#1c1b1f"
BG_PANEL  = "#26242a"
BG_CARD   = "#212025"
BG_INPUT  = "#1f1d22"
BG_HOVER  = "#332f37"
BG_CANVAS = "#191619"

# ---- borders ----
BORDER      = "#3a363f"
BORDER_SOFT = "#2c2930"

# ---- text ----
FG_PRIMARY   = "#e8e4dc"
FG_SECONDARY = "#a39d92"
FG_MUTED     = "#6f6a64"

# ---- accent ----
ACCENT       = "#d97706"
ACCENT_HOVER = "#f59e0b"
ACCENT_SOFT  = "#3a2e1f"

SECONDARY = "#5b7d3a"

# ---- node statuses ----
STATUS_NEW         = "#3f3a44"
STATUS_RUNNING     = "#a16207"
STATUS_OK          = "#5b7d3a"
STATUS_OK_STALE    = "#3a5125"
STATUS_FAILED      = "#a04848"
STATUS_MANUAL      = "#5e5862"
STATUS_QUEUED      = "#6b6443"
STATUS_TESTING     = "#c89030"
STATUS_TEST_QUEUED = "#3d5a6b"
STATUS_TEST_FAILED = "#8a6232"

# ---- edges ----
EDGE             = "#5a525c"
EDGE_HIGHLIGHT   = "#d97706"
EDGE_AVAILABLE   = "#639741"
EDGE_UNAVAILABLE = "#646464"

SEL_RING = "#f59e0b"


def qcolor(hex_str: str) -> QColor:
    return QColor(hex_str)


def style_cancel_button(btn: QW.QAbstractButton | None) -> None:
    if btn is None:
        return

    btn.setStyleSheet(f"""
        QAbstractButton {{
            background-color: {STATUS_FAILED};
            color: white;
            border: 1px solid {STATUS_FAILED};
            padding: 6px 14px;
            border-radius: 6px;
        }}
        QAbstractButton:hover {{
            background-color: #b85555;
            border-color: #b85555;
        }}
        QAbstractButton:pressed {{
            background-color: #8a3939;
        }}
    """)


def style_danger_button(btn: QW.QAbstractButton | None) -> None:
    style_cancel_button(btn)


def _blend_colors(top_color: QColor, bottom_color: QColor, t: float) -> QColor:
    a = top_color
    b = bottom_color

    r  = int(b.red()   * (1 - t) + a.red()   * t)
    g  = int(b.green() * (1 - t) + a.green() * t)
    bl = int(b.blue()  * (1 - t) + a.blue()  * t)

    return QColor(r, g, bl)


def _blend_hex(top_hex: str, bottom_hex: str, t: float) -> str:
    res = _blend_colors(QColor(top_hex), QColor(bottom_hex), t)
    return f"#{res.red():02x}{res.green():02x}{res.blue():02x}"


def header_tint_qss(
    object_name: str,
    tint_hex: str | None,
    *,
    intensity: float = 0.55,
) -> str:
    """
    builds a sticky inspector-header stylesheet that fades a tint down into BG_APP.
    rule is scoped to #object_name so the gradient doesn't leak into every descendant label
    """
    if not tint_hex:
        return f"#{object_name} {{ background: {BG_APP}; border-bottom: 1px solid {BORDER_SOFT}; }}"

    top = _blend_hex(tint_hex, BG_APP, intensity)
    return f"""
        #{object_name} {{
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {top}, stop:1 {BG_APP});
            border-bottom: 1px solid {BORDER_SOFT};
        }}
    """


def app_qss() -> str:
    return f"""
QMainWindow, QWidget {{
    background-color: {BG_APP};
    color: {FG_PRIMARY};
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}}
QLabel {{
    background-color: transparent;
}}
QGroupBox {{
    background-color: {BG_PANEL};
    border: 1px solid {BORDER_SOFT};
    border-radius: 8px;
    margin-top: 14px;
    padding: 10px 8px 8px 8px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: {FG_SECONDARY};
    font-weight: 600;
    letter-spacing: 0.3px;
}}
QPushButton {{
    background-color: {BG_PANEL};
    color: {FG_PRIMARY};
    border: 1px solid {BORDER};
    padding: 6px 14px;
    border-radius: 6px;
}}
QPushButton:hover {{
    background-color: {BG_HOVER};
    border-color: {ACCENT};
}}
QPushButton:pressed {{
    background-color: {ACCENT_SOFT};
}}
QPushButton:disabled {{
    color: {FG_MUTED};
    border-color: {BORDER_SOFT};
}}
QMessageBox QPushButton[text="Cancel"],
QMessageBox QPushButton[text="&Cancel"],
QMessageBox QPushButton[text="No"],
QMessageBox QPushButton[text="&No"] {{
    background-color: {STATUS_FAILED};
    color: white;
    border: 1px solid {STATUS_FAILED};
}}
QMessageBox QPushButton[text="Cancel"]:hover,
QMessageBox QPushButton[text="&Cancel"]:hover,
QMessageBox QPushButton[text="No"]:hover,
QMessageBox QPushButton[text="&No"]:hover {{
    background-color: #b85555;
    border-color: #b85555;
}}
QPushButton:default {{
    border-color: {ACCENT};
}}
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QListWidget, QTreeWidget, QTableWidget {{
    background-color: {BG_INPUT};
    color: {FG_PRIMARY};
    border: 1px solid {BORDER};
    border-radius: 6px;
    padding: 4px 6px;
    selection-background-color: {ACCENT};
    selection-color: white;
}}
/* the global QWidget rule above forces Segoe UI onto every child, re-anchor multi-line surfaces to mono here */
QPlainTextEdit, QTextEdit {{
    font-family: "Cascadia Mono", "Consolas", "JetBrains Mono", monospace;
}}
QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover,
QComboBox:hover, QListWidget:hover, QTreeWidget:hover, QTableWidget:hover {{
    border-color: {FG_MUTED};
}}
QPlainTextEdit, QTextEdit {{
    padding: 6px;
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus {{
    border-color: {ACCENT};
}}
QLineEdit:disabled, QPlainTextEdit:disabled, QTextEdit:disabled,
QComboBox:disabled, QListWidget:disabled, QTreeWidget:disabled,
QTableWidget:disabled {{
    background-color: {BG_APP};
    color: {FG_MUTED};
    border-color: {BORDER_SOFT};
    selection-background-color: {BG_PANEL};
    selection-color: {FG_MUTED};
}}
QComboBox:disabled::drop-down {{
    background-color: transparent;
}}
QLabel:disabled {{
    color: {FG_MUTED};
}}
QCheckBox:disabled {{
    color: {FG_MUTED};
}}
QCheckBox::indicator:disabled {{
    background: {BG_APP};
    border-color: {BORDER_SOFT};
}}
/* checked+disabled needs two pseudo-states to beat plain :checked, mid-amber reads as "checked but locked" */
QCheckBox::indicator:checked:disabled {{
    background: #8a5a23;
    border: 1px solid #5a3a14;
    image: url({_CHECK_ICON});
}}
QComboBox::drop-down {{
    border: 0;
    width: 18px;
}}
QHeaderView::section {{
    background-color: {BG_PANEL};
    color: {FG_SECONDARY};
    border: 0;
    border-bottom: 1px solid {BORDER_SOFT};
    padding: 6px 8px;
    font-weight: 600;
}}
QTreeWidget::item, QListWidget::item, QTableWidget::item {{
    padding: 3px 2px;
    border: 0;
}}
QTreeWidget::item:hover, QListWidget::item:hover {{
    background: {BG_HOVER};
}}
QTreeWidget::item:selected, QListWidget::item:selected, QTableWidget::item:selected {{
    background: {ACCENT_SOFT};
    color: {FG_PRIMARY};
}}
QSplitter::handle {{
    background-color: {BG_APP};
}}
QSplitter::handle:horizontal {{
    width: 4px;
}}
QSplitter::handle:vertical {{
    height: 4px;
}}
QMenuBar {{
    background-color: {BG_APP};
    color: {FG_PRIMARY};
    padding: 2px;
    border-bottom: 1px solid {BORDER_SOFT};
}}
QMenuBar::item {{
    background: transparent;
    padding: 6px 10px;
    border-radius: 4px;
}}
QMenuBar::item:selected {{
    background-color: {BG_PANEL};
}}
QMenu {{
    background-color: {BG_PANEL};
    color: {FG_PRIMARY};
    border: 1px solid {BORDER};
    border-radius: 6px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 28px 6px 28px;
    border-radius: 4px;
    min-width: 240px;
}}
QMenu::item:!selected {{
    background: transparent;
}}
QMenu::icon {{
    left: 6px;
    width: 16px;
    height: 16px;
    padding-right: 6px;
}}
QMenu::item:selected {{
    background-color: {BG_HOVER};
}}
QMenu::item:disabled {{
    color: {FG_MUTED};
    background-color: transparent;
}}
QMenu::separator {{
    height: 1px;
    background: {BORDER_SOFT};
    margin: 4px 8px;
}}
QToolBar {{
    background-color: {BG_APP};
    border: 0;
    border-bottom: 1px solid {BORDER_SOFT};
    spacing: 4px;
    padding: 4px;
}}
QToolButton {{
    background: transparent;
    color: {FG_PRIMARY};
    padding: 6px 10px;
    border-radius: 5px;
}}
QToolButton:hover {{
    background-color: {BG_PANEL};
}}
QToolButton:pressed {{
    background-color: {ACCENT_SOFT};
}}
QToolButton:disabled {{
    color: {FG_MUTED};
    background: transparent;
}}
/* bleach the SVG itself, otherwise it ignores the foreground change and reads as enabled */
QToolBar QToolButton:!enabled {{
    color: {BORDER};
}}
QStatusBar {{
    background-color: {BG_APP};
    color: {FG_SECONDARY};
    border-top: 1px solid {BORDER_SOFT};
}}
QTabBar::tab {{
    background: {BG_APP};
    padding: 6px 14px;
    color: {FG_SECONDARY};
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}}
QTabBar::tab:selected {{
    background: {BG_PANEL};
    color: {FG_PRIMARY};
}}
QScrollBar:vertical, QScrollBar:horizontal {{
    background: transparent;
    border: 0;
    margin: 0;
}}
QScrollBar:vertical {{ width: 10px; }}
QScrollBar:horizontal {{ height: 10px; }}
QScrollBar::handle {{
    background: {BORDER};
    border-radius: 5px;
    min-height: 20px;
    min-width: 20px;
}}
QScrollBar::handle:hover {{
    background: {ACCENT};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    background: none;
    border: 0;
    height: 0;
    width: 0;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: none;
}}
QToolTip {{
    background-color: {BG_PANEL};
    color: {FG_PRIMARY};
    border: 1px solid {BORDER};
    padding: 4px 8px;
    border-radius: 4px;
    /* global QWidget rule sets font-size in PIXELS, leaving inherited tooltip with pointSize() == -1 - pin one here */
    font-size: 10pt;
}}
QCheckBox {{
    spacing: 6px;
    background-color: transparent;
}}
QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {BORDER};
    border-radius: 3px;
    background: {BG_INPUT};
}}
QCheckBox::indicator:hover {{
    border-color: {ACCENT};
}}
QCheckBox::indicator:checked {{
    background: {ACCENT};
    border-color: {ACCENT};
    image: url({_CHECK_ICON});
}}
QRadioButton {{
    spacing: 6px;
    background-color: transparent;
}}
QRadioButton::indicator {{
    width: 16px;
    height: 16px;
    border: 1px solid {BORDER};
    border-radius: 8px;
    background: {BG_INPUT};
}}
QRadioButton::indicator:hover {{
    border-color: {ACCENT};
}}
QRadioButton::indicator:checked {{
    border-color: {ACCENT};
    background: qradialgradient(
        cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
        stop:0 {ACCENT}, stop:0.45 {ACCENT},
        stop:0.55 {BG_INPUT}, stop:1 {BG_INPUT}
    );
}}
QRadioButton::indicator:disabled {{
    border-color: {BORDER_SOFT};
    background: {BG_PANEL};
}}
QRadioButton:disabled {{
    color: {FG_MUTED};
}}
QPushButton:checked {{
    background-color: {ACCENT_SOFT};
    border-color: {ACCENT};
    color: {ACCENT_HOVER};
}}
"""
