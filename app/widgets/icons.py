from __future__ import annotations

from pathlib import Path

from PySide6 import QtGui as QG
from PySide6.QtCore import Qt, QSize, QPointF


_ICON_DIR = Path(__file__).resolve().parent.parent / "resources"


def group_diamond_pixmap(color_hex: str, size: int = 14) -> QG.QPixmap:
    pm = QG.QPixmap(size, size)
    pm.fill(Qt.transparent)

    color = QG.QColor(color_hex or "#888888")

    cx = size / 2
    cy = size / 2
    half = size / 2 - 1.5

    points = [
        QPointF(cx, cy - half),
        QPointF(cx + half, cy),
        QPointF(cx, cy + half),
        QPointF(cx - half, cy),
    ]
    diamond = QG.QPolygonF(points)

    fill = QG.QColor(color).lighter(120)
    fill.setAlpha(230)

    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)
    p.setBrush(QG.QBrush(fill))
    p.setPen(QG.QPen(QG.QColor(color).lighter(150), 1.2))

    p.drawPolygon(diamond)
    p.end()

    return pm


def group_diamond_icon(color_hex: str, size: int = 14) -> QG.QIcon:
    return QG.QIcon(group_diamond_pixmap(color_hex, size))


def app_icon(name: str) -> QG.QIcon:
    p = _ICON_DIR / f"icon_{name}.svg"

    if not p.exists():
        return QG.QIcon()

    icon = QG.QIcon(str(p))

    for size in (16, 20, 24, 32, 48):
        base = icon.pixmap(QSize(size, size))
        if base.isNull():
            continue

        dim = QG.QPixmap(base.size())
        dim.fill(Qt.transparent)

        painter = QG.QPainter(dim)
        painter.setOpacity(0.32)
        painter.drawPixmap(0, 0, base)
        painter.end()

        icon.addPixmap(dim, QG.QIcon.Disabled, QG.QIcon.Off)
        icon.addPixmap(dim, QG.QIcon.Disabled, QG.QIcon.On)

    return icon
