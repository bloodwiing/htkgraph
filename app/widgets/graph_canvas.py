from __future__ import annotations

import math
import copy
import hashlib
import time
from pathlib import Path

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal

from ..core.model import (
    Project,
    Node,
    Comment,
    is_ran,
    is_active,
    BuildState,
    Interpreter,
    NodeKind,
    TestState,
)
from .. import theme as _T
from .icons import app_icon as _icon


def _group_swatch_icon(color_hex: str, size: int = 14):
    """
    Solid color rounded icon used to tag group entries in menus that don't use the QWidgetAction-tinted row
    """
    pm = QG.QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)
    p.setBrush(QG.QBrush(QG.QColor(color_hex)))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(1, 1, size - 2, size - 2, 3, 3)
    p.end()

    return QG.QIcon(pm)


def _make_group_menu_action(menu, color_hex: str, label: str,
                              checked: bool, on_click):
    """
    Build a QWidgetAction that paints a tinted row background for a group menu entry - ordinary QActions can't...
    """

    class _GroupRow(QW.QWidget):
        ROW_H = 34

        def __init__(self, color, text, ischecked, parent=None):
            super().__init__(parent)
            self._color = QG.QColor(color)
            self._text = text
            self._checked = bool(ischecked)
            self._hover = False
            self.setMouseTracking(True)
            self.setCursor(Qt.PointingHandCursor)
            self.setFixedHeight(self.ROW_H)
            self.setMinimumWidth(220)

        def enterEvent(self, e):
            self._hover = True
            self.update()
            super().enterEvent(e)

        def leaveEvent(self, e):
            self._hover = False
            self.update()
            super().leaveEvent(e)

        def mousePressEvent(self, e):
            if e.button() == Qt.LeftButton:
                # defer so the menu can close before the handler fires
                QC.QTimer.singleShot(0, on_click)

                # walk up the QMenu chain and close each
                w = self.parent()

                while w is not None:
                    if isinstance(w, QW.QMenu):
                        w.close()

                    w = w.parent() if w is not None else None

                e.accept()

                return

            super().mousePressEvent(e)

        def paintEvent(self, _e):
            p = QG.QPainter(self)
            p.setRenderHint(QG.QPainter.Antialiasing, True)
            rect = self.rect()
            tint = QG.QColor(self._color)
            tint.setAlpha(95 if self._hover else 65)
            p.setBrush(QG.QBrush(tint))
            p.setPen(Qt.NoPen)
            p.drawRect(rect)
            tx = rect.left() + 8

            if self._checked:
                p.setPen(QG.QPen(QG.QColor("white"), 2))
                # short up-stroke + longer down-stroke
                cx, cy = tx + 4, rect.center().y()
                p.drawLine(int(cx - 4), int(cy),
                           int(cx - 1), int(cy + 3))
                p.drawLine(int(cx - 1), int(cy + 3),
                           int(cx + 5), int(cy - 3))
            diamond_size = 12
            diamond_left = tx + 18
            cx = diamond_left + diamond_size / 2
            cy = rect.center().y()
            half = diamond_size / 2 - 1
            diamond = QG.QPolygonF([
                QC.QPointF(cx, cy - half),
                QC.QPointF(cx + half, cy),
                QC.QPointF(cx, cy + half),
                QC.QPointF(cx - half, cy),
            ])
            fill = QG.QColor(self._color).lighter(120)
            fill.setAlpha(230)
            p.setBrush(QG.QBrush(fill))
            p.setPen(QG.QPen(QG.QColor(self._color).lighter(150), 1.2))
            p.drawPolygon(diamond)
            p.setPen(QG.QPen(QG.QColor("white")))
            font = QG.QFont()
            font.setPointSize(9)
            font.setBold(self._checked)
            p.setFont(font)
            text_left = diamond_left + diamond_size + 8
            p.drawText(
                rect.adjusted(int(text_left - rect.left()), 0, -8, 0),
                Qt.AlignVCenter | Qt.AlignLeft, self._text,
            )

    action = QW.QWidgetAction(menu)
    action.setDefaultWidget(_GroupRow(color_hex, label, checked, menu))

    return action


NODE_W = 200
NODE_W_GROUP = 160   # group-resource nodes are narrower so they read as smaller, supporting elements
NODE_H = 78          # build-only nodes (no test pill row)
NODE_H_TALL = 94     # with a test pill stacked below the build pill
NODE_H_GROUP = 56    # group-resource nodes - compact hexagonal sink shape
NODE_RADIUS = 18
GROUP_NODE_CHAMFER = 14   # diagonal cut on group-resource node corners
LABEL_TAB_H = 18  # group tab above the node body

# render mode for the small leading dot inside each pill
INDICATOR_NONE = "none"      # no dot
INDICATOR_SOLID = "solid"    # static white dot - successful terminal states
INDICATOR_FAILED = "failed"  # faded dot - distinct from SOLID for fail states
INDICATOR_PULSE = "pulse"    # halo + core pulse - RUNNING / TESTING
INDICATOR_BLINK = "blink"    # opacity-only fade - QUEUED

BUILD_COLORS = {
    BuildState.NEW:      QG.QColor(_T.STATUS_NEW),
    BuildState.QUEUED:   QG.QColor(_T.STATUS_QUEUED),
    BuildState.RUNNING:  QG.QColor(_T.STATUS_RUNNING),
    BuildState.OK:       QG.QColor(_T.STATUS_OK),
    BuildState.OK_STALE: QG.QColor(_T.STATUS_OK_STALE),
    BuildState.FAILED:   QG.QColor(_T.STATUS_FAILED),
    BuildState.MANUAL:   QG.QColor(_T.STATUS_MANUAL),
}

TEST_COLORS = {
    # slate - test queued, visually distinct from build's olive
    TestState.QUEUED:  QG.QColor(_T.STATUS_TEST_QUEUED),
    # warm tone, slightly lighter than RUNNING - testing in flight
    TestState.RUNNING: QG.QColor("#c89030"),
    # same green as build OK - passing test extends the OK story
    TestState.OK:      QG.QColor(_T.STATUS_OK),
    # rust - built ok but the test reported a failure
    TestState.FAILED:  QG.QColor(_T.STATUS_TEST_FAILED),
}


_FONT_CACHE: dict = {}


def _font(point_size: int, *, bold: bool = False,
           mono: bool = False) -> QG.QFont:
    key = (int(point_size), bool(bold), bool(mono))
    f = _FONT_CACHE.get(key)

    if f is not None:
        return f

    f = QG.QFont()

    if mono:
        f.setFamilies(["Cascadia Mono", "Consolas", "monospace"])

    f.setPointSize(int(point_size))

    if bold:
        f.setBold(True)

    _FONT_CACHE[key] = f

    return f


def _node_primary_color(node: Node) -> QG.QColor:
    """
    Pick the colour for the node's status ribbon
    """
    if (node.kind == NodeKind.SCRIPT
            and not (getattr(node, "script", "") or "").strip()):
        return QG.QColor(_T.STATUS_FAILED)

    if node.build_state == BuildState.MANUAL:
        return BUILD_COLORS[BuildState.MANUAL]

    ts = node.test_state

    if ts not in (TestState.NONE, TestState.OK):
        return TEST_COLORS.get(ts, BUILD_COLORS[BuildState.NEW])

    return BUILD_COLORS.get(node.build_state, BUILD_COLORS[BuildState.NEW])

# label tab palette - earthy tones for the dark theme
_LABEL_PALETTE = [
    "#a16207", "#5b7d3a", "#8aa3b1", "#c19a6b", "#a04848",
    "#9a4f7e", "#7a8e6c", "#7a6c8e", "#8e7a6c", "#6c8e7a",
]


def _label_color(label: str) -> QG.QColor:
    h = int(hashlib.md5(label.encode("utf-8")).hexdigest()[:6], 16)

    return QG.QColor(_LABEL_PALETTE[h % len(_LABEL_PALETTE)])


def _format_elapsed(seconds: float) -> str:
    """
    Format an elapsed-seconds count for the running pill timer
    """
    s = max(0, int(seconds))

    if s < 3600:
        return f"{s // 60}:{s % 60:02d}"

    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _build_indicator_mode(state: str) -> str:
    if state == BuildState.RUNNING:
        return INDICATOR_PULSE

    if state == BuildState.QUEUED:
        return INDICATOR_BLINK

    if state == BuildState.FAILED:
        # faded dot - distinct from the SOLID glyph of a passing build
        return INDICATOR_FAILED

    if state in (BuildState.OK, BuildState.OK_STALE):
        return INDICATOR_SOLID

    # NEW, MANUAL have no live state, no dot
    return INDICATOR_NONE


def _test_indicator_mode(state: str) -> str:
    if state == TestState.RUNNING:
        return INDICATOR_PULSE

    if state == TestState.QUEUED:
        return INDICATOR_BLINK

    if state == TestState.FAILED:
        return INDICATOR_FAILED

    if state == TestState.OK:
        return INDICATOR_SOLID

    # TestState.NONE - pill shows ready / needs build, no dot
    return INDICATOR_NONE


def _has_animating_state(node: Node) -> bool:
    """
    True when the node has a state that needs a live ticker - running pulses or queued blinks
    """
    bs, ts = node.build_state, node.test_state

    if bs in (BuildState.RUNNING, BuildState.QUEUED):
        return True

    if ts in (TestState.RUNNING, TestState.QUEUED):
        return True

    return False


class NodeItem(QW.QGraphicsItem):
    """
    Rounded rectangle node with status ribbon and labels
    """

    _LOD_DETAIL = 0.5
    _LOD_MINIMAL = 0.25

    def __init__(self, node: Node, canvas: "GraphCanvas"):
        super().__init__()
        self.node = node
        self.canvas = canvas
        self.setFlag(QW.QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QW.QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QW.QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self.setAcceptDrops(True)
        self.setCacheMode(QW.QGraphicsItem.DeviceCoordinateCache)
        self.setPos(node.x, node.y)
        self._hover = False
        self._drag_over = False
        # cache for generated-files preview lines
        self._preview_cache: list[tuple[str, str]] | None = None
        self._script_output_cache: list[str] | None = None
        # cached body silhouette + ribbon clip
        self._geom_cache: tuple[tuple, QG.QPainterPath, QG.QPainterPath] | None = None

    def _has_test_pill(self) -> bool:
        """
        Whether to reserve a second pill row below the build pill
        """
        if self.node.kind == NodeKind.GROUP_OUTPUT:
            return False

        return bool(self.node.test_set) or self.node.test_state != TestState.NONE

    def _effective_height(self) -> int:
        if self.node.kind == NodeKind.GROUP_OUTPUT:
            return NODE_H_GROUP

        return NODE_H_TALL if self._has_test_pill() else NODE_H

    def _effective_width(self) -> int:
        """
        Visual width of the node body
        """
        if self.node.kind == NodeKind.GROUP_OUTPUT:
            return NODE_W_GROUP

        return NODE_W

    def _group_body_path(self, rect: QC.QRectF) -> QG.QPainterPath:
        """
        Hexagonal "sink" silhouette for group-resource nodes
        """
        p = QG.QPainterPath()
        c = GROUP_NODE_CHAMFER
        x0, y0 = rect.left(), rect.top()
        x1, y1 = rect.right(), rect.bottom()
        cy = (y0 + y1) / 2
        p.moveTo(x0, cy)                # left point (apex)
        p.lineTo(x0 + c, y0)            # up to top-left chamfer
        p.lineTo(x1 - c, y0)            # across the top
        p.lineTo(x1, cy)                # right point (apex)
        p.lineTo(x1 - c, y1)            # down to bottom-right chamfer
        p.lineTo(x0 + c, y1)            # across the bottom
        p.closeSubpath()

        return p

    # script-output panel painted below script-kind nodes
    _SCRIPT_OUTPUT_LINE_H = 13
    _SCRIPT_OUTPUT_GAP = 4
    _SCRIPT_OUTPUT_PAD_X = 8
    _SCRIPT_OUTPUT_PAD_Y = 6
    _SCRIPT_OUTPUT_MAX_LINES = 4

    def _script_output_lines(self) -> list[str]:
        """
        Read the first few lines of the script node's output file (``Project.SCRIPT_OUTPUT_FILE_NAME``)
        """
        if self.node.kind != NodeKind.SCRIPT:
            return []

        if not getattr(self.node, "show_script_output", True):
            return []

        if self._script_output_cache is not None:
            return self._script_output_cache

        project = getattr(self.canvas, "project", None)

        if project is None:
            self._script_output_cache = []

            return self._script_output_cache

        try:
            path = (project.node_dir(self.node)
                    / Project.SCRIPT_OUTPUT_FILE_NAME)

            if not path.is_file():
                self._script_output_cache = []

                return self._script_output_cache

            text = path.read_text(encoding="utf-8", errors="replace")

        except OSError:
            self._script_output_cache = []

            return self._script_output_cache

        text = text.rstrip()

        if not text:
            self._script_output_cache = []

            return self._script_output_cache

        lines = text.splitlines()

        if len(lines) > self._SCRIPT_OUTPUT_MAX_LINES:
            extra = len(lines) - (self._SCRIPT_OUTPUT_MAX_LINES - 1)
            lines = (lines[: self._SCRIPT_OUTPUT_MAX_LINES - 1]
                      + [f"... (+{extra} more lines)"])

        self._script_output_cache = lines

        return lines

    def _script_output_height(self) -> float:
        lines = self._script_output_lines()

        if not lines:
            return 0.0

        return float(
            self._SCRIPT_OUTPUT_GAP
            + 2 * self._SCRIPT_OUTPUT_PAD_Y
            + len(lines) * self._SCRIPT_OUTPUT_LINE_H
        )

    # per-row space (scene units) for the generated-file preview below the body
    _PREVIEW_LINE_H = 13
    _PREVIEW_GAP = 4
    _PREVIEW_MAX_LINES = 8

    def _invalidate_preview_cache(self) -> None:
        """
        Drop the preview line cache
        """
        self._preview_cache = None
        self._script_output_cache = None

    def _generated_preview_lines(self) -> list[tuple[str, str]]:
        """
        Files the node OWNS, paired with an origin tag so the painter can color generated rows differently from...
        """
        if not getattr(self.node, "show_generated_preview", False):
            return []

        if self.node.kind == NodeKind.GROUP_OUTPUT:
            return []

        if self._preview_cache is not None:
            return self._preview_cache

        project = getattr(self.canvas, "project", None)

        if project is None:
            self._preview_cache = []

            return self._preview_cache

        generated_names: set[str] = set()
        provided_names: set[str] = set()

        try:
            generated_names |= set(
                project.effective_build_generated_names(self.node)
            )

        except Exception:
            generated_names |= set(self.node.generated_files or [])

        try:
            all_generated = (set(self.node.generated_files or [])
                              | set(self.node.test_generated_files or []))
            rules = list(project.file_ids.values())

            for f in project.list_files(self.node, exclude_generated=True):
                if f.name in all_generated:
                    continue

                if any(rule.matches(f.name) for rule in rules):
                    provided_names.add(f.name)

        except Exception:
            pass

        # generated wins if a name shows up in both - the build artefact is active
        provided_names -= generated_names

        # generated rows first (most often what the user wants to spot), then alphabetised provided
        ordered: list[tuple[str, str]] = (
            [(n, "generated") for n in sorted(generated_names)]
            + [(n, "provided") for n in sorted(provided_names)]
        )

        if not ordered:
            self._preview_cache = []

            return self._preview_cache

        if len(ordered) > self._PREVIEW_MAX_LINES:
            extra = len(ordered) - (self._PREVIEW_MAX_LINES - 1)
            ordered = (ordered[: self._PREVIEW_MAX_LINES - 1]
                        + [(f"... (+{extra} more)", "more")])

        self._preview_cache = ordered

        return ordered

    def _preview_height(self) -> float:
        lines = self._generated_preview_lines()

        if not lines:
            return 0.0

        return float(self._PREVIEW_GAP + len(lines) * self._PREVIEW_LINE_H)

    def boundingRect(self) -> QC.QRectF:
        # pad for the selection ring + extra room above for the label tab
        top = -3 - (LABEL_TAB_H + 4 if self.node.label else 0)
        h = self._effective_height()
        w = self._effective_width()
        height = h + 6 + (LABEL_TAB_H + 4 if self.node.label else 0)
        height += self._preview_height()
        height += self._script_output_height()

        return QC.QRectF(-3, top, w + 6, height)

    def body_scene_rect(self) -> QC.QRectF:
        """
        Scene-space rectangle covering ONLY the node's body, not the label tab
        """
        h = self._effective_height()
        w = self._effective_width()

        return self.mapToScene(QC.QRectF(0, 0, w, h)).boundingRect()

    def shape(self):
        h = self._effective_height()
        w = self._effective_width()

        if self.node.kind == NodeKind.GROUP_OUTPUT:
            return self._group_body_path(QC.QRectF(0, 0, w, h))

        if self.node.kind == NodeKind.SCRIPT:
            return self._script_body_path(QC.QRectF(0, 0, w, h))

        path = QG.QPainterPath()
        path.addRoundedRect(QC.QRectF(0, 0, w, h), NODE_RADIUS, NODE_RADIUS)

        return path

    def _script_body_path(self, rect: QC.QRectF) -> QG.QPainterPath:
        """
        Asymmetric silhouette for script nodes: top-left and bottom-right corners round at ``NODE_RADIUS``, top-right...
        """
        x0, y0 = rect.left(), rect.top()
        x1, y1 = rect.right(), rect.bottom()
        r = min(NODE_RADIUS * 1.5,
                rect.width() * 0.5, rect.height() * 0.5)
        p = QG.QPainterPath()

        # start at the bottom of the top-left rounded corner
        p.moveTo(x0, y0 + r)

        # TL corner - sweep -90deg starting at 180deg
        p.arcTo(QC.QRectF(x0, y0, 2 * r, 2 * r), 180.0, -90.0)

        # top edge to the square top-right corner
        p.lineTo(x1, y0)

        # right edge down to the start of the bottom-right rounded corner
        p.lineTo(x1, y1 - r)

        # BR corner - arc from (x1, y1-r) to (x1-r, y1)
        p.arcTo(QC.QRectF(x1 - 2 * r, y1 - 2 * r, 2 * r, 2 * r), 0.0, -90.0)

        # bottom edge back, then left edge up to start
        p.lineTo(x0, y1)
        p.lineTo(x0, y0 + r)
        p.closeSubpath()

        return p

    def _build_body_path(self, rect: QC.QRectF) -> QG.QPainterPath:
        """
        Standard rounded-rect body for build / script-via-fallback callers
        """
        if self.node.kind == NodeKind.SCRIPT:
            return self._script_body_path(rect)

        p = QG.QPainterPath()
        p.addRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)

        return p

    def _cached_geom(self) -> tuple[QG.QPainterPath, QG.QPainterPath]:
        """
        Return ``(body_path, ribbon_path)`` for the node's current size, building lazily and caching until the...
        """
        eff_w = self._effective_width()
        eff_h = self._effective_height()
        kind = self.node.kind
        key = (eff_w, eff_h, kind)

        if self._geom_cache is not None and self._geom_cache[0] == key:
            return self._geom_cache[1], self._geom_cache[2]

        body_rect = QC.QRectF(0, 0, eff_w, eff_h)

        if kind == NodeKind.GROUP_OUTPUT:
            body = self._group_body_path(body_rect)

        else:
            body = self._build_body_path(body_rect)

        clip = QG.QPainterPath()
        clip.addRect(QC.QRectF(0, 0, 8, eff_h))
        ribbon = body.intersected(clip)
        self._geom_cache = (key, body, ribbon)

        return body, ribbon

    def _invalidate_geom_cache(self) -> None:
        """
        Drop the cached body / ribbon paths
        """
        self._geom_cache = None

    def _paint_group_node(self, painter: QG.QPainter, body_rect: QC.QRectF,
                            tint: QG.QColor) -> None:
        """
        Custom render path for group-resource nodes
        """
        body_path, _ = self._cached_geom()

        cx = body_rect.left() + body_rect.width() * 0.18
        cy = body_rect.center().y()
        radius = body_rect.width() * 0.85
        rgrad = QG.QRadialGradient(QC.QPointF(cx, cy), radius)
        warm = _T._blend_colors(QG.QColor(tint), QG.QColor(_T.BG_PANEL), .58)
        cool = _T._blend_colors(QG.QColor(tint), QG.QColor(_T.BG_PANEL), .28)
        rgrad.setColorAt(0.0, warm)
        rgrad.setColorAt(0.6, cool)
        rgrad.setColorAt(1.0, cool)

        if self._hover:
            # hover lift - bumps the tint so the node lights up without changing shape
            warm2 = _T._blend_colors(QG.QColor(tint), QG.QColor(_T.BG_HOVER), .72)
            cool2 = _T._blend_colors(QG.QColor(tint), QG.QColor(_T.BG_HOVER), .38)
            rgrad.setColorAt(0.0, warm2)
            rgrad.setColorAt(0.6, cool2)
            rgrad.setColorAt(1.0, cool2)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QG.QBrush(rgrad))
        painter.drawPath(body_path)

        # diamond glyph on the left apex - the trademark "sink" indicator
        glyph_size = 18.0
        gx = body_rect.left() + glyph_size + 6
        gy = body_rect.center().y()
        diamond = QG.QPolygonF([
            QC.QPointF(gx, gy - glyph_size / 2),
            QC.QPointF(gx + glyph_size / 2, gy),
            QC.QPointF(gx, gy + glyph_size / 2),
            QC.QPointF(gx - glyph_size / 2, gy),
        ])
        painter.setPen(QG.QPen(QG.QColor(tint).lighter(140), 1.5))
        bright = QG.QColor(tint).lighter(120)
        bright.setAlpha(220)
        painter.setBrush(QG.QBrush(bright))
        painter.drawPolygon(diamond)

        text_left = gx + glyph_size / 2 + 12
        text_right = body_rect.right() - 18
        text_w = text_right - text_left
        title_h = 18.0
        sub_h = 14.0
        block_h = title_h + sub_h
        block_top = body_rect.center().y() - block_h / 2

        painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
        painter.setFont(_font(10, bold=True))
        title_rect = QC.QRectF(text_left, block_top, text_w, title_h)
        painter.drawText(
            title_rect, Qt.AlignLeft | Qt.AlignVCenter,
            self._elide(painter, self.node.name, text_w),
        )

        painter.setPen(QG.QPen(QG.QColor(_T.FG_SECONDARY)))
        painter.setFont(_font(8))
        sub_rect = QC.QRectF(text_left, block_top + title_h, text_w, sub_h)

        if self.node.label:
            project = getattr(self.canvas, "project", None)
            display = (project.label_display_name(self.node.label)
                        if project is not None else self.node.label)
            sub_text = f"o {display}"

        else:
            sub_text = "o group resource"

        painter.drawText(
            sub_rect, Qt.AlignLeft | Qt.AlignVCenter,
            self._elide(painter, sub_text, text_w),
        )


        if self._drag_over:
            overlay = QG.QColor(_T.ACCENT)
            overlay.setAlpha(36)
            painter.setBrush(QG.QBrush(overlay))
            painter.setPen(Qt.NoPen)
            painter.drawPath(body_path)

        # ring traces the hexagonal silhouette so the cue matches the body shape
        if self.isSelected() or self._drag_over:
            ring = QG.QColor(_T.SEL_RING) if self.isSelected() else QG.QColor(_T.ACCENT_HOVER)
            painter.setPen(QG.QPen(ring, 2.5))

        else:
            painter.setPen(QG.QPen(_T._blend_colors(QG.QColor(tint), QG.QColor(_T.BORDER), 0.5), 1.2))

        painter.setBrush(Qt.NoBrush)
        painter.drawPath(body_path)

    def paint(self, painter: QG.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QG.QPainter.Antialiasing, True)
        is_disabled = (self.node.kind != NodeKind.GROUP_OUTPUT
                        and bool(getattr(self.node, "disabled", False)))

        if is_disabled:
            painter.setOpacity(0.42)

        # per-paint level-of-detail
        try:
            lod = option.levelOfDetailFromTransform(painter.worldTransform())

        except Exception:
            lod = 1.0

        eff_h = self._effective_height()
        eff_w = self._effective_width()
        body_rect = QC.QRectF(0, 0, eff_w, eff_h)
        is_group = self.node.kind == NodeKind.GROUP_OUTPUT
        status_color = _node_primary_color(self.node)

        # ---- minimal-LOD fast path: silhouette + status + skeleton bars ----

        if lod < self._LOD_MINIMAL:
            # pick the kind-correct silhouette + tint
            body_path, _ = self._cached_geom()

            if is_group:
                project = getattr(self.canvas, "project", None)

                if project is not None and self.node.label:
                    skel_color = QG.QColor(project.label_color(self.node.label))

                else:
                    skel_color = QG.QColor(_T.STATUS_MANUAL)

            else:
                skel_color = status_color

            painter.setPen(Qt.NoPen)
            base = QG.QColor(_T.BG_HOVER if self._hover else _T.BG_PANEL)
            painter.setBrush(QG.QBrush(base))
            painter.drawPath(body_path)

            if is_group:
                tint_fill = QG.QColor(skel_color)
                tint_fill.setAlpha(70)
                painter.setBrush(QG.QBrush(tint_fill))
                painter.drawPath(body_path)

                # diamond glyph at the left apex - the "sink" indicator
                glyph_size = 14.0
                gx = body_rect.left() + glyph_size + 4
                gy = body_rect.center().y()
                diamond = QG.QPolygonF([
                    QC.QPointF(gx, gy - glyph_size / 2),
                    QC.QPointF(gx + glyph_size / 2, gy),
                    QC.QPointF(gx, gy + glyph_size / 2),
                    QC.QPointF(gx - glyph_size / 2, gy),
                ])
                bright = QG.QColor(skel_color).lighter(120)
                bright.setAlpha(220)
                painter.setBrush(QG.QBrush(bright))
                painter.setPen(QG.QPen(QG.QColor(skel_color).lighter(140), 1.0))
                painter.drawPolygon(diamond)
                painter.setPen(Qt.NoPen)
                inner_left = gx + glyph_size / 2 + 8
                text_w = body_rect.right() - inner_left - 6

                if text_w > 0:
                    skel = QG.QColor(_T.FG_MUTED)
                    skel.setAlpha(120)
                    painter.setBrush(QG.QBrush(skel))
                    painter.drawRoundedRect(
                        QC.QRectF(inner_left, gy - 6,
                                text_w * 0.7, 6),
                        3, 3,
                    )
                    sub_skel = QG.QColor(_T.FG_MUTED)
                    sub_skel.setAlpha(80)
                    painter.setBrush(QG.QBrush(sub_skel))
                    painter.drawRoundedRect(
                        QC.QRectF(inner_left, gy + 4,
                                text_w * 0.5, 5),
                        2.5, 2.5,
                    )

            else:
                if self.node.label:
                    project = getattr(self.canvas, "project", None)
                    label_hex = (project.label_color(self.node.label)
                                  if project is not None
                                  else _label_color(self.node.label).name())
                    tab_w = max(56.0, eff_w * 0.4)
                    tab_right = eff_w - NODE_RADIUS
                    tab_x = tab_right - tab_w
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QG.QBrush(QG.QColor(label_hex)))
                    painter.drawRect(
                        QC.QRectF(tab_x, -LABEL_TAB_H, tab_w, LABEL_TAB_H + 2),
                    )
                # status stripe so the build-state colour still pops at zoom-out
                painter.setBrush(QG.QBrush(skel_color))
                painter.drawRect(QC.QRectF(0, 0, 8, eff_h))
                skel = QG.QColor(_T.FG_MUTED)
                skel.setAlpha(110)
                painter.setBrush(QG.QBrush(skel))
                inner_left = 20
                text_w = eff_w - inner_left - 12
                painter.drawRoundedRect(
                    QC.QRectF(inner_left, 12, text_w * 0.7, 6), 3, 3,
                )
                sub_skel = QG.QColor(skel)
                sub_skel.setAlpha(70)
                painter.setBrush(QG.QBrush(sub_skel))
                painter.drawRoundedRect(
                    QC.QRectF(inner_left, 26, text_w * 0.45, 5), 2.5, 2.5,
                )
                pill_skel = QG.QColor(skel_color)
                pill_skel.setAlpha(220)
                painter.setBrush(QG.QBrush(pill_skel))
                painter.drawRoundedRect(
                    QC.QRectF(inner_left, eff_h - 18, text_w * 0.4, 10),
                    5, 5,
                )

                if self._has_test_pill():
                    test_skel = QG.QColor(_T.FG_SECONDARY)
                    test_skel.setAlpha(160)
                    painter.setBrush(QG.QBrush(test_skel))
                    painter.drawRoundedRect(
                        QC.QRectF(inner_left, eff_h - 32,
                                text_w * 0.32, 10),
                        5, 5,
                    )

            if self.isSelected() or self._drag_over:
                ring = QG.QColor(_T.SEL_RING) if self.isSelected() else QG.QColor(_T.ACCENT_HOVER)
                painter.setPen(QG.QPen(ring, 2.5))

            else:
                painter.setPen(QG.QPen(QG.QColor(_T.BORDER), 1))

            painter.setBrush(Qt.NoBrush)
            painter.drawPath(body_path)

            return

        if is_group:
            project = getattr(self.canvas, "project", None)

            if project is not None and self.node.label:
                status_color = QG.QColor(project.label_color(self.node.label))

            else:
                status_color = QG.QColor(_T.STATUS_MANUAL)

            self._paint_group_node(painter, body_rect, status_color)

            return

        # folder-style label tab: rounded top, flat bottom that sits flush with the body
        if self.node.label:
            painter.setFont(_font(8, bold=True))
            fm = painter.fontMetrics()
            project = getattr(self.canvas, "project", None)
            text = (project.label_display_name(self.node.label)
                     if project is not None else self.node.label)
            text_w = fm.horizontalAdvance(text) + 18
            max_tab_w = NODE_W - 2 * NODE_RADIUS
            tab_w = float(min(max(text_w, 56), max_tab_w))
            tab_right = NODE_W - NODE_RADIUS  # right edge sits on the straight section
            tab_x = tab_right - tab_w
            # tab bottom hides a few px into the body so the seam disappears
            overlap = 4.0
            tab_y = -LABEL_TAB_H
            r = 8.0  # corner radius for the tab top
            path = QG.QPainterPath()
            path.moveTo(tab_x, tab_y + LABEL_TAB_H + overlap)
            path.lineTo(tab_x, tab_y + r)
            path.quadTo(tab_x, tab_y, tab_x + r, tab_y)
            path.lineTo(tab_x + tab_w - r, tab_y)
            path.quadTo(tab_x + tab_w, tab_y, tab_x + tab_w, tab_y + r)
            path.lineTo(tab_x + tab_w, tab_y + LABEL_TAB_H + overlap)
            path.closeSubpath()

            color_hex = (project.label_color(self.node.label) if project is not None
                         else _label_color(self.node.label).name())
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(QG.QColor(color_hex)))
            painter.drawPath(path)

            painter.setPen(QG.QPen(QG.QColor("white")))
            text_rect = QC.QRectF(tab_x, tab_y, tab_w, LABEL_TAB_H)
            painter.drawText(
                text_rect, Qt.AlignCenter,
                fm.elidedText(text, Qt.ElideRight, int(tab_w) - 10)
            )

        base_color = QG.QColor(_T.BG_HOVER if self._hover else _T.BG_PANEL)
        gradient = QG.QLinearGradient(0, 0, NODE_W, 0)
        glow = QG.QColor(status_color)
        glow_alpha_start = 110 if not is_group else 80
        glow_alpha_mid = 30 if not is_group else 22
        c0 = QG.QColor(glow.red(), glow.green(), glow.blue(), glow_alpha_start)
        c_mid = QG.QColor(glow.red(), glow.green(), glow.blue(), glow_alpha_mid)
        gradient.setColorAt(0.0, c0)
        gradient.setColorAt(0.35, c_mid)
        gradient.setColorAt(1.0, QG.QColor(0, 0, 0, 0))
        body_path, ribbon = self._cached_geom()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QG.QBrush(base_color))
        painter.drawPath(body_path)
        painter.setBrush(QG.QBrush(gradient))
        painter.drawPath(body_path)

        # left status ribbon (rounded only on the left via clipping)
        ribbon_grad = QG.QLinearGradient(0, 0, 0, eff_h)
        bright = QG.QColor(status_color).lighter(135)
        dim = QG.QColor(status_color).darker(115)
        ribbon_grad.setColorAt(0.0, bright)
        ribbon_grad.setColorAt(0.5, QG.QColor(status_color))
        ribbon_grad.setColorAt(1.0, dim)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QG.QBrush(ribbon_grad))
        painter.drawPath(ribbon)

        is_script_node = self.node.kind == NodeKind.SCRIPT
        title_rect = QC.QRectF(20, 8, NODE_W - 28, 22)
        title_x = title_rect.left()
        title_w_remaining = title_rect.width()
        # reserve the baseline using the BOLD name font so the smaller prefix snaps onto it
        painter.setFont(_font(10, bold=True))
        name_fm = painter.fontMetrics()
        baseline_y = (title_rect.center().y()
                       + name_fm.ascent() / 2 - name_fm.descent() / 2)

        if self.node.label:
            prefix_text = f"{self.node.label}."
            painter.setFont(_font(8))
            painter.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
            pref_fm = painter.fontMetrics()
            pref_w = min(
                pref_fm.horizontalAdvance(prefix_text),
                int(title_w_remaining),
            )
            painter.drawText(
                QC.QPointF(title_x, baseline_y), prefix_text,
            )
            title_x += pref_w
            title_w_remaining = max(0.0, title_w_remaining - pref_w)

        painter.setFont(_font(10, bold=True))
        painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
        painter.drawText(
            QC.QPointF(title_x, baseline_y),
            self._elide(painter, self.node.name, title_w_remaining),
        )

        painter.setPen(QG.QPen(QG.QColor(_T.FG_SECONDARY)))
        sub_font = _font(8)
        painter.setFont(sub_font)
        sub_rect = QC.QRectF(20, 30, NODE_W - 28, 16)

        if is_script_node:
            interp = self.node.script_interpreter or Interpreter.WSL_BASH
            interp_label = (
                "bash" if interp == Interpreter.WSL_BASH
                else "cmd" if interp == Interpreter.WINDOWS_CMD
                else interp
            )
            body = (self.node.script or "")
            loc = sum(1 for ln in body.splitlines() if ln.strip())
            sub_text = f"> {interp_label}  .  {loc} LOC"

        elif is_group:
            sub_text = "o group resource"

        elif self.node.command_set:
            cs = self.canvas.project.command_sets.get(self.node.command_set)
            sub_text = cs.name if cs else "- missing build set -"

        else:
            sub_text = "- manual -"

        # reserve room on the right for the passthrough badge so the subtitle doesn't overlap
        is_passthrough = bool(getattr(self.node, "passthrough", False))
        badge_text = "-> passthrough" if is_passthrough else ""

        if badge_text:
            # recompute width with the badge font
            painter.setFont(_font(7, bold=True))
            badge_w = painter.fontMetrics().horizontalAdvance(badge_text) + 12
            painter.setFont(sub_font)
            sub_rect.setWidth(NODE_W - 28 - badge_w - 6)

        if sub_text:
            painter.drawText(sub_rect, Qt.AlignLeft | Qt.AlignVCenter,
                             self._elide(painter, sub_text, sub_rect.width()))

        if badge_text:
            painter.setFont(_font(7, bold=True))
            bw = painter.fontMetrics().horizontalAdvance(badge_text) + 12
            badge_rect = QC.QRectF(NODE_W - 8 - bw, 30, bw, 14)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(QG.QColor("#5b7d3a")))
            painter.drawRoundedRect(badge_rect, 7, 7)
            painter.setPen(QG.QPen(QG.QColor("white")))
            painter.drawText(badge_rect, Qt.AlignCenter, badge_text)

        # ---- stacked status pills (build nodes only) ----
        # test pill stacks on a new line so long "test running . pid X" lines don't overflow
        bs = self.node.build_state
        ts = self.node.test_state
        rpid = getattr(self.node, "runtime_pid", None)
        started_at = getattr(self.node, "runtime_started_at", None)
        now = time.monotonic()
        acc = getattr(self.node, "last_accuracy", None)

        # ---- build pill text ----

        build_pill_text = bs

        if bs == BuildState.RUNNING:
            if started_at is not None:
                build_pill_text += f" . {_format_elapsed(now - started_at)}"

            if rpid:
                build_pill_text += f" . pid {rpid}"

        if (bs == BuildState.FAILED
                and self.node.last_exit_code is not None):
            build_pill_text += f" . exit {self.node.last_exit_code}"

        # ---- test pill text: idle states surface "waiting on" so row height stays consistent ----

        show_test_pill = self._has_test_pill()
        test_pill_text: str | None = None
        test_pill_color: QG.QColor | None = None

        if show_test_pill:
            if ts == TestState.RUNNING:
                test_pill_text = "testing"

                if started_at is not None:
                    test_pill_text += f" . {_format_elapsed(now - started_at)}"

                if rpid:
                    test_pill_text += f" . pid {rpid}"

                test_pill_color = TEST_COLORS[ts]

            elif ts == TestState.QUEUED:
                test_pill_text = "test queued"
                test_pill_color = TEST_COLORS[ts]

            elif ts == TestState.OK:
                # accuracy carries the success story - "test 87.5%" not "test ok . 87.5%"
                test_pill_text = (f"test {acc:.1f}%" if acc is not None
                                   else "test ok")
                test_pill_color = TEST_COLORS[ts]

            elif ts == TestState.FAILED:
                test_pill_text = "test failed"
                test_exit = getattr(self.node, "last_test_exit_code", None)

                if test_exit is not None:
                    test_pill_text += f" . exit {test_exit}"

                if acc is not None:
                    test_pill_text += f" . {acc:.1f}%"

                test_pill_color = TEST_COLORS[ts]

            else:
                # TestState.NONE - surface the next-step hint so the pill stays informative
                if is_ran(self.node):
                    test_pill_text = "test ready"

                else:
                    test_pill_text = "untested"

                test_pill_color = QG.QColor(_T.STATUS_NEW)

        # 8pt font for the indicator + label row
        painter.setFont(_font(8))
        fm = painter.fontMetrics()
        pill_h = 16

        # smooth indicator pulse - sine fast enough to read as continuous breathe
        pulse_phase = (math.sin(now * 3.0) + 1.0) / 2.0  # 0..1


        if show_test_pill:
            test_pill_y = eff_h - pill_h - 8
            build_pill_y = test_pill_y - pill_h - 4

        else:
            build_pill_y = eff_h - pill_h - 8
            test_pill_y = build_pill_y  # unused

        empty_script = (is_script_node
                         and not (self.node.script or "").strip())

        if empty_script:
            empty_text = "empty"
            empty_w = fm.horizontalAdvance(empty_text) + 14 + 14
            build_rect = QC.QRectF(20, build_pill_y, empty_w, pill_h)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(QG.QColor(_T.STATUS_FAILED)))
            painter.drawRoundedRect(build_rect, pill_h / 2, pill_h / 2)
            painter.setPen(QG.QPen(QG.QColor("white")))
            painter.drawText(
                QC.QRectF(build_rect.x() + 14, build_rect.y(),
                        build_rect.width() - 14 * 2, build_rect.height()),
                Qt.AlignVCenter | Qt.AlignCenter, empty_text,
            )

        else:
            # build pill - dot eats 14 px of leading padding; width adds the slot to the text
            build_w = fm.horizontalAdvance(build_pill_text) + 14 + 14
            build_rect = QC.QRectF(20, build_pill_y, build_w, pill_h)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(BUILD_COLORS.get(bs, BUILD_COLORS[BuildState.NEW])))
            painter.drawRoundedRect(build_rect, pill_h / 2, pill_h / 2)
            self._draw_state_indicator(
                painter, build_rect, _build_indicator_mode(bs), pulse_phase,
            )
            painter.setPen(QG.QPen(QG.QColor("white")))
            text_rect = QC.QRectF(
                build_rect.x() + 16, build_rect.y(),
                build_rect.width() - 18, build_rect.height(),
            )
            painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft,
                              build_pill_text)

        # test pill (new line below build)
        if show_test_pill and test_pill_text is not None:
            test_w = fm.horizontalAdvance(test_pill_text) + 14 + 14
            test_rect = QC.QRectF(20, test_pill_y, test_w, pill_h)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(test_pill_color))
            painter.drawRoundedRect(test_rect, pill_h / 2, pill_h / 2)
            self._draw_state_indicator(
                painter, test_rect, _test_indicator_mode(ts), pulse_phase,
            )
            painter.setPen(QG.QPen(QG.QColor("white")))
            test_text_rect = QC.QRectF(
                test_rect.x() + 16, test_rect.y(),
                test_rect.width() - 18, test_rect.height(),
            )
            painter.drawText(test_text_rect, Qt.AlignVCenter | Qt.AlignLeft,
                             test_pill_text)


        if self._drag_over:
            overlay = QG.QColor(_T.ACCENT)
            overlay.setAlpha(36)
            painter.setBrush(QG.QBrush(overlay))
            painter.setPen(Qt.NoPen)
            painter.drawPath(body_path)


        if self.isSelected() or self._drag_over:
            ring_color = QG.QColor(_T.SEL_RING) if self.isSelected() else QG.QColor(_T.ACCENT_HOVER)
            painter.setPen(QG.QPen(ring_color, 2.5))

        else:
            painter.setPen(QG.QPen(QG.QColor(_T.BORDER), 1))

        painter.setBrush(Qt.NoBrush)
        painter.drawPath(body_path)


        if lod < self._LOD_DETAIL:
            return

        script_lines = self._script_output_lines()
        script_panel_h = 0.0

        if script_lines:
            panel_top = eff_h + self._SCRIPT_OUTPUT_GAP
            script_panel_h = (2 * self._SCRIPT_OUTPUT_PAD_Y
                               + len(script_lines) * self._SCRIPT_OUTPUT_LINE_H)
            panel_rect = QC.QRectF(0, panel_top, eff_w, script_panel_h)
            panel_path = QG.QPainterPath()
            panel_path.addRoundedRect(panel_rect,
                                        NODE_RADIUS * 0.6,
                                        NODE_RADIUS * 0.6)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(QG.QColor(_T.BG_INPUT)))
            painter.drawPath(panel_path)
            # soft border so the panel keeps its edge against busy backgrounds
            painter.setPen(QG.QPen(QG.QColor(_T.BORDER_SOFT), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(panel_path)
            painter.setFont(_font(8, mono=True))
            painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
            y = panel_top + self._SCRIPT_OUTPUT_PAD_Y

            for line in script_lines:
                line_rect = QC.QRectF(
                    self._SCRIPT_OUTPUT_PAD_X, y,
                    eff_w - 2 * self._SCRIPT_OUTPUT_PAD_X,
                    self._SCRIPT_OUTPUT_LINE_H,
                )
                painter.drawText(
                    line_rect, Qt.AlignLeft | Qt.AlignVCenter,
                    self._elide(painter, line, line_rect.width()),
                )
                y += self._SCRIPT_OUTPUT_LINE_H

        preview_lines = self._generated_preview_lines()

        if preview_lines:
            painter.setFont(_font(8, mono=True))
            origin_pens = {
                "generated": QG.QPen(QG.QColor(_T.SECONDARY)),
                "provided": QG.QPen(QG.QColor(_T.FG_SECONDARY)),
                "more": QG.QPen(QG.QColor(_T.FG_MUTED)),
            }
            preview_top = (eff_h
                            + (script_panel_h + self._SCRIPT_OUTPUT_GAP
                                if script_lines else 0.0)
                            + self._PREVIEW_GAP)
            y = preview_top

            for line, origin in preview_lines:
                line_rect = QC.QRectF(4, y, NODE_W - 8,
                                    self._PREVIEW_LINE_H)
                painter.setPen(
                    origin_pens.get(origin, origin_pens["provided"])
                )
                painter.drawText(
                    line_rect, Qt.AlignLeft | Qt.AlignVCenter,
                    self._elide(painter, line, line_rect.width()),
                )
                y += self._PREVIEW_LINE_H

    @staticmethod
    def _elide(painter: QG.QPainter, text: str, max_w: float) -> str:
        fm = painter.fontMetrics()

        if fm.horizontalAdvance(text) <= max_w:
            return text

        return fm.elidedText(text, Qt.ElideRight, int(max_w))

    @staticmethod
    def _draw_state_indicator(painter: QG.QPainter, pill_rect: QC.QRectF,
                                indicator: str, pulse: float) -> None:
        """
        Paint the small leading dot inside a pill for the given ``indicator`` mode. ``pulse`` in [0,1] is the shared...
        """
        if indicator == INDICATOR_NONE:
            return

        cx = pill_rect.x() + 9.0
        cy = pill_rect.center().y()

        if indicator == INDICATOR_PULSE:
            # halo + solid core - radius and alpha track the pulse so it reads as alive
            halo_r = 4.5 + 2.5 * pulse
            halo = QG.QColor("white")
            halo.setAlpha(int(60 + 90 * pulse))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(halo))
            painter.drawEllipse(QC.QPointF(cx, cy), halo_r, halo_r)
            painter.setBrush(QG.QBrush(QG.QColor("white")))
            painter.drawEllipse(QC.QPointF(cx, cy), 3.0, 3.0)

        elif indicator == INDICATOR_BLINK:
            # opacity-only fade, same size as the solid dot - queued reads as "alive but not active"
            core = QG.QColor("white")
            core.setAlpha(int(80 + 175 * pulse))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(core))
            painter.drawEllipse(QC.QPointF(cx, cy), 3.0, 3.0)

        elif indicator == INDICATOR_FAILED:
            core = QG.QColor("white")
            core.setAlpha(110)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(core))
            painter.drawEllipse(QC.QPointF(cx, cy), 3.0, 3.0)
        else:  # INDICATOR_SOLID
            painter.setPen(Qt.NoPen)
            painter.setBrush(QG.QBrush(QG.QColor("white")))
            painter.drawEllipse(QC.QPointF(cx, cy), 3.0, 3.0)

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)

    def itemChange(self, change, value):
        if change == QW.QGraphicsItem.ItemPositionChange:
            canvas = self.canvas

            if (canvas is not None
                    and getattr(canvas, "_dup_drag_pending", False)
                    and canvas._node_items.get(self.node.id) is self):
                return self.pos()

            new_pos: QC.QPointF = value
            self.node.x = new_pos.x()
            self.node.y = new_pos.y()
            self.canvas.update_edges_for(self.node.id)

        elif change == QW.QGraphicsItem.ItemSelectedChange:
            QC.QTimer.singleShot(0, self.update)

        return super().itemChange(change, value)

    def mouseDoubleClickEvent(self, event):
        event.accept()

    # --- drag & drop onto a node ---
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            self._drag_over = True
            self.update()
            event.acceptProposedAction()

        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._drag_over = False
        self.update()

    def dropEvent(self, event):
        self._drag_over = False
        self.update()
        urls = event.mimeData().urls()
        files = [u.toLocalFile() for u in urls if u.toLocalFile()]
        files = [f for f in files if Path(f).exists() and Path(f).is_file()]

        if files:
            self.canvas.files_dropped_on_node.emit(self.node.id, files)
            event.acceptProposedAction()

        else:
            event.ignore()


class EdgeItem(QW.QGraphicsPathItem):
    """
    Curved arrow rendering one parent->child dependency
    """

    SELECT_TOLERANCE = 8.0  # extra px on each side of the visible stroke
    WAYPOINT_RADIUS = 5.0   # visual radius of each grab dot
    WAYPOINT_HIT = 14.0     # larger square hit-region so the click target is generous

    _LOD_STRAIGHT = 0.25

    def __init__(self, src: NodeItem, dst: NodeItem):
        super().__init__()
        self.src = src
        self.dst = dst
        self.setZValue(-1)
        # dependency arrows are selectable so DEL can remove them
        self.setFlag(QW.QGraphicsItem.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        pen = QG.QPen(QG.QColor(_T.EDGE), 1.8)
        pen.setCapStyle(Qt.RoundCap)
        self.setPen(pen)
        self.setBrush(Qt.NoBrush)
        self._hover = False
        # cached on-screen positions for the user's persisted waypoints
        self._waypoints: list[QC.QPointF] = []
        # drag state for picking up a waypoint and moving it
        self._drag_wp_idx: int | None = None
        self._drag_wp_old: list | None = None
        self._data_available_cache: bool | None = None
        self.update_path()

    def waypoint_key(self) -> str:
        return f"{self.src.node.id}->{self.dst.node.id}"

    # outward unit vectors - bend the bezier perpendicular to the exit/entry side
    _SIDE_OUT_LEFT = QC.QPointF(-1.0, 0.0)
    _SIDE_OUT_RIGHT = QC.QPointF(1.0, 0.0)
    _SIDE_OUT_TOP = QC.QPointF(0.0, -1.0)
    _SIDE_OUT_BOTTOM = QC.QPointF(0.0, 1.0)

    @classmethod
    def _closest_side_anchor(cls, rect: QC.QRectF, target: QC.QPointF
                              ) -> tuple[QC.QPointF, QC.QPointF]:
        """
        Pick the midpoint of the rectangle's side that faces ``target`` and return it together with the outward-unit...
        """
        cx, cy = rect.center().x(), rect.center().y()
        dx = target.x() - cx
        dy = target.y() - cy

        # pick the dominant axis - ties (square gap) go horizontal
        if abs(dx) >= abs(dy):
            if dx >= 0:
                return QC.QPointF(rect.right(), cy), cls._SIDE_OUT_RIGHT

            return QC.QPointF(rect.left(), cy), cls._SIDE_OUT_LEFT

        if dy >= 0:
            return QC.QPointF(cx, rect.bottom()), cls._SIDE_OUT_BOTTOM

        return QC.QPointF(cx, rect.top()), cls._SIDE_OUT_TOP

    def is_data_available(self) -> bool:
        """
        Whether the source node currently has data (its own files or passthrough from its ancestors) the destination...
        """
        if self._data_available_cache is not None:
            return self._data_available_cache

        project = (self.src.canvas.project
                   if self.src.canvas is not None else None)

        if project is None:
            self._data_available_cache = False

            return False

        try:
            self._data_available_cache = project.parent_data_available(self.src.node)

        except Exception:
            self._data_available_cache = False

        return self._data_available_cache

    def invalidate_data_cache(self) -> None:
        """
        Drop the memoised availability so the next paint reads fresh
        """
        self._data_available_cache = None

    def update_path(self) -> None:
        sr = self.src.body_scene_rect()
        dr = self.dst.body_scene_rect()

        # pull from project each paint so reorder/undo events refresh
        wp_store = (
            self.src.canvas.project.edge_waypoints
            if self.src.canvas is not None else {}
        )
        raw = wp_store.get(self.waypoint_key(), [])
        self._waypoints = [QC.QPointF(float(p[0]), float(p[1])) for p in raw]

        first_target = self._waypoints[0] if self._waypoints else dr.center()
        last_target = self._waypoints[-1] if self._waypoints else sr.center()
        s, s_outward = self._closest_side_anchor(sr, first_target)
        d, d_outward = self._closest_side_anchor(dr, last_target)

        path = QG.QPainterPath(s)
        # ordered list of points the curve must pass through
        pts: list[QC.QPointF] = [s] + list(self._waypoints) + [d]

        for i in range(len(pts) - 1):
            a = pts[i]
            b = pts[i + 1]
            # scale control offset by segment length - enough bend without going wild
            dist = math.hypot(b.x() - a.x(), b.y() - a.y())
            offset = max(20.0, min(dist * 0.45, 140.0))

            if i == 0:
                ta_out = s_outward

            else:
                ta_out = self._chord_tangent(pts[i - 1], pts[i + 1])

            if i == len(pts) - 2:
                tb_in = QC.QPointF(-d_outward.x(), -d_outward.y())

            else:
                tb_in = self._chord_tangent(pts[i], pts[i + 2])
            c1 = QC.QPointF(a.x() + ta_out.x() * offset,
                          a.y() + ta_out.y() * offset)
            c2 = QC.QPointF(b.x() - tb_in.x() * offset,
                          b.y() - tb_in.y() * offset)
            path.cubicTo(c1, c2, b)

            if i == len(pts) - 2:
                # arrow head on the final segment, aligned with incoming direction
                ang = math.atan2(tb_in.y(), tb_in.x())
                ah = 9
                aw = 5
                p1 = QC.QPointF(b.x() - ah * math.cos(ang) + aw * math.sin(ang),
                             b.y() - ah * math.sin(ang) - aw * math.cos(ang))
                p2 = QC.QPointF(b.x() - ah * math.cos(ang) - aw * math.sin(ang),
                             b.y() - ah * math.sin(ang) + aw * math.cos(ang))
                path.moveTo(b)
                path.lineTo(p1)
                path.moveTo(b)
                path.lineTo(p2)

        self.setPath(path)

    @staticmethod
    def _chord_tangent(prev_pt: QC.QPointF, next_pt: QC.QPointF) -> QC.QPointF:
        """
        Unit tangent along the chord from ``prev_pt`` to ``next_pt``
        """
        dx = next_pt.x() - prev_pt.x()
        dy = next_pt.y() - prev_pt.y()
        length = math.hypot(dx, dy)

        if length < 1e-6:
            return QC.QPointF(1.0, 0.0)

        return QC.QPointF(dx / length, dy / length)

    def shape(self):
        stroker = QG.QPainterPathStroker()
        stroker.setWidth(self.SELECT_TOLERANCE * 2.0)
        outline = stroker.createStroke(self.path())

        if self._waypoints:
            for p in self._waypoints:
                outline.addRect(self._waypoint_hit_rect(p))

        return outline

    def _waypoint_hit_rect(self, scene_pt: QC.QPointF) -> QC.QRectF:
        h = self.WAYPOINT_HIT

        return QC.QRectF(scene_pt.x() - h / 2.0, scene_pt.y() - h / 2.0, h, h)

    def waypoint_at(self, scene_pt: QC.QPointF) -> int | None:
        """
        Index of the waypoint under ``scene_pt``, or None
        """
        for i, p in enumerate(self._waypoints):
            if self._waypoint_hit_rect(p).contains(scene_pt):
                return i

        return None

    def hoverEnterEvent(self, event):
        self._hover = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hover = False
        self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):
        # plain left-press only - modifiers fall through to selection
        if (event.button() == Qt.LeftButton
                and not (event.modifiers() & Qt.ShiftModifier)):
            idx = self.waypoint_at(event.scenePos())

            if idx is not None:
                self._drag_wp_idx = idx
                store = self.src.canvas.project.edge_waypoints
                self._drag_wp_old = [
                    list(p) for p in store.get(self.waypoint_key(), [])
                ]
                event.accept()

                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_wp_idx is not None:
            store = self.src.canvas.project.edge_waypoints
            current = list(store.get(self.waypoint_key(), []))

            if 0 <= self._drag_wp_idx < len(current):
                current[self._drag_wp_idx] = [
                    float(event.scenePos().x()),
                    float(event.scenePos().y()),
                ]
                store[self.waypoint_key()] = current
                self.prepareGeometryChange()
                self.update_path()
                self.update()

            event.accept()

            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if (self._drag_wp_idx is not None
                and event.button() == Qt.LeftButton):
            old = self._drag_wp_old or []
            store = self.src.canvas.project.edge_waypoints
            new_list = [list(p) for p in store.get(self.waypoint_key(), [])]
            self._drag_wp_idx = None
            self._drag_wp_old = None

            if new_list != old:
                self.src.canvas.project.save()
                self.src.canvas.waypoints_committed.emit(
                    self.waypoint_key(), old, new_list
                )

            event.accept()

            return

        super().mouseReleaseEvent(event)

    def paint(self, painter: QG.QPainter, option, widget=None) -> None:
        src_node = getattr(self.src, "node", None)

        if (src_node is not None
                and src_node.kind != NodeKind.GROUP_OUTPUT
                and bool(getattr(src_node, "disabled", False))):
            painter.setOpacity(0.42)
        # selection / hover override the default static stroke colour

        if self.isSelected():
            pen = QG.QPen(QG.QColor(_T.SEL_RING), 3.0)

        elif self._hover:
            pen = QG.QPen(QG.QColor(_T.ACCENT_HOVER), 2.4)

        else:
            color_hex = (_T.EDGE_AVAILABLE if self.is_data_available()
                         else _T.EDGE_UNAVAILABLE)
            pen = QG.QPen(QG.QColor(color_hex), 1.8)

        pen.setCapStyle(Qt.RoundCap)

        try:
            lod = option.levelOfDetailFromTransform(painter.worldTransform())

        except Exception:
            lod = 1.0

        if lod < self._LOD_STRAIGHT:
            painter.setRenderHint(QG.QPainter.Antialiasing, False)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            sr = self.src.body_scene_rect()
            dr = self.dst.body_scene_rect()
            # map scene-space rectangles back into our local coords
            s = self.mapFromScene(sr.center())
            d = self.mapFromScene(dr.center())
            painter.drawLine(s, d)

            return

        painter.setRenderHint(QG.QPainter.Antialiasing, True)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(self.path())

        # waypoint dots show only on hover/select so the canvas stays clean
        if self._waypoints and (self._hover or self.isSelected()):
            painter.setPen(QG.QPen(QG.QColor(_T.BG_PANEL), 1.0))
            painter.setBrush(QG.QBrush(QG.QColor(_T.ACCENT)))

            for p in self._waypoints:
                painter.drawEllipse(p, self.WAYPOINT_RADIUS,
                                     self.WAYPOINT_RADIUS)


class CommentItem(QW.QGraphicsItem):
    """
    Free-floating annotation: text label or rectangular zone
    """

    HANDLE = 12.0
    HIT_HANDLE = 26.0
    MIN_W = 90.0
    MIN_H = 50.0
    PADDING = 6.0

    # the nine anchor positions, addressed by compass-style codes
    _ANCHORS = ("nw", "n", "ne", "w", "e", "sw", "s", "se")

    def __init__(self, comment: Comment, canvas: "GraphCanvas"):
        super().__init__()
        self.comment = comment
        self.canvas = canvas
        self.setFlag(QW.QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QW.QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QW.QGraphicsItem.ItemSendsGeometryChanges, True)
        # hover events drive resize-cursor feedback over the 8 handles
        self.setAcceptHoverEvents(True)
        # sit below nodes so nodes stay on top of any zone background
        self.setZValue(-2)
        self.setCacheMode(QW.QGraphicsItem.DeviceCoordinateCache)
        self.setPos(comment.x, comment.y)
        self._resizing: bool = False
        # which anchor is being dragged ("se", "n", etc); None when not resizing
        self._resize_anchor: str | None = None
        self._press_scene_pos: QC.QPointF = QC.QPointF()
        self._press_x: float = 0.0
        self._press_y: float = 0.0
        self._press_w: float = 0.0
        self._press_h: float = 0.0

    def boundingRect(self) -> QC.QRectF:
        w, h = self._effective_size()
        pad = self.HIT_HANDLE / 2 + 2

        return QC.QRectF(-pad, -pad, w + pad * 2, h + pad * 2)

    def body_scene_rect(self) -> QC.QRectF:
        """
        Actually-painted rectangle in scene coordinates - used for rubber-band selection so the band only has to...
        """
        # zone - exact w / h the user dragged out, no hit padding
        if self.comment.w > 0 and self.comment.h > 0:
            return self.mapToScene(
                QC.QRectF(0, 0, float(self.comment.w),
                        float(self.comment.h))
            ).boundingRect()

        # label-only - measure with the same font + wrap width as paint()
        fm = QG.QFontMetricsF(_font(10))
        text = self.comment.text or "(comment)"
        text_rect = fm.boundingRect(QC.QRectF(0, 0, 280, 1000),
                                      Qt.TextWordWrap, text)
        visible = QC.QRectF(self.PADDING, self.PADDING,
                          text_rect.width(), text_rect.height())

        return self.mapToScene(visible).boundingRect()

    def shape(self) -> QG.QPainterPath:
        w, h = self._effective_size()
        path = QG.QPainterPath()
        # Critical: WindingFill, not the default OddEvenFill
        path.setFillRule(Qt.WindingFill)
        path.addRect(QC.QRectF(0, 0, w, h))

        if self.comment.w > 0 and self.comment.h > 0:
            for a in self._ANCHORS:
                path.addRect(self._hit_rect(a))

        return path

    def _effective_size(self) -> tuple[float, float]:
        """
        Visible size of the item, even for label-only comments (which still need a hit-region around their text)
        """
        if self.comment.w > 0 and self.comment.h > 0:
            return float(self.comment.w), float(self.comment.h)
        # label-only mode - measure text once per paint cycle is cheap
        fm = QG.QFontMetricsF(_font(10))
        text = self.comment.text or "(comment)"
        rect = fm.boundingRect(QC.QRectF(0, 0, 280, 1000),
                                Qt.TextWordWrap, text)

        return (max(60.0, rect.width() + self.PADDING * 2),
                max(20.0, rect.height() + self.PADDING * 2))

    # same threshold as nodes - whole canvas simplifies at the same zoom step
    _LOD_SKELETON = 0.25

    def paint(self, painter: QG.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QG.QPainter.Antialiasing, True)

        try:
            lod = option.levelOfDetailFromTransform(painter.worldTransform())

        except Exception:
            lod = 1.0

        w, h = self._effective_size()
        body = QC.QRectF(0, 0, w, h)
        is_zone = self.comment.w > 0 and self.comment.h > 0

        if is_zone:
            fill = QG.QColor(self.comment.color or "#3a363f")
            fill.setAlpha(60)
            painter.setBrush(QG.QBrush(fill))
            edge = QG.QColor(self.comment.color or "#3a363f")
            edge.setAlpha(160)
            painter.setPen(QG.QPen(edge, 1.5, Qt.DashLine))
            painter.drawRoundedRect(body, 8, 8)

        elif self._is_selected_or_hover():
            # subtle background only when interacting, so label-only is grabbable
            soft = QG.QColor(_T.BG_PANEL)
            soft.setAlpha(140)
            painter.setBrush(QG.QBrush(soft))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(body, 6, 6)

        # text - top-left for zones, centred-ish for labels
        text = self.comment.text or "(comment)"
        text_rect = QC.QRectF(self.PADDING, self.PADDING,
                           w - self.PADDING * 2, h - self.PADDING * 2)

        if lod < self._LOD_SKELETON:
            if not is_zone:
                skel = QG.QColor(_T.FG_MUTED)
                skel.setAlpha(90)
                painter.setBrush(QG.QBrush(skel))
                painter.setPen(Qt.NoPen)
                line_h = 14.0
                gap = 4.0
                max_lines = max(1, int(text_rect.height() // (line_h + gap)))
                source_lines = max(1, text.count("\n") + 1)
                shown = min(max_lines, source_lines * 3)
                widths = [1.0, 0.92, 0.8, 0.7, 0.62, 0.55, 0.5, 0.45]
                y = text_rect.top()

                for i in range(shown):
                    bar_w = text_rect.width() * widths[min(i, len(widths) - 1)]
                    painter.drawRoundedRect(
                        QC.QRectF(text_rect.left(), y, bar_w, line_h * 0.55),
                        3, 3,
                    )
                    y += line_h + gap

                    if y + line_h > text_rect.bottom():
                        break

        else:
            painter.setFont(_font(10))
            painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
            painter.drawText(
                text_rect, Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap,
                text,
            )

        # selection ring + resize handles (zones only)

        if self.isSelected():
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QG.QPen(QG.QColor(_T.SEL_RING), 1.5, Qt.DashLine))
            painter.drawRoundedRect(body, 8, 8)

            if is_zone:
                # 8 handles: corners + edge midpoints (centre is the body itself)
                painter.setBrush(QG.QBrush(QG.QColor(_T.ACCENT)))
                painter.setPen(QG.QPen(QG.QColor(_T.BG_PANEL), 1.0))

                for anchor in self._ANCHORS:
                    painter.drawEllipse(self._handle_rect(anchor))

    def _is_selected_or_hover(self) -> bool:
        return self.isSelected()

    def _anchor_pos(self, anchor: str) -> QC.QPointF:
        """
        Centre point (in item coords) of the named anchor.
        """
        w, h = self._effective_size()
        col = {"w": 0.0, "e": w, "n": 0.0, "s": h}
        # corner codes (2 letters) pick both axes, edge codes (1 letter) pick one

        if anchor == "n":
            return QC.QPointF(w / 2.0, 0.0)

        if anchor == "s":
            return QC.QPointF(w / 2.0, h)

        if anchor == "w":
            return QC.QPointF(0.0, h / 2.0)

        if anchor == "e":
            return QC.QPointF(w, h / 2.0)

        # corners
        x = col.get(anchor[1], w / 2.0)
        y = col.get(anchor[0], h / 2.0)

        return QC.QPointF(x, y)

    def _handle_rect(self, anchor: str) -> QC.QRectF:
        """
        Visual bounding box (in item coords) of the circular handle for ``anchor``
        """
        c = self._anchor_pos(anchor)
        r = self.HANDLE / 2.0

        return QC.QRectF(c.x() - r, c.y() - r, self.HANDLE, self.HANDLE)

    def _hit_rect(self, anchor: str) -> QC.QRectF:
        """
        Bigger square hit-test region around the visual handle so the user doesn't have to land a pixel-perfect click
        """
        c = self._anchor_pos(anchor)
        r = self.HIT_HANDLE / 2.0

        return QC.QRectF(c.x() - r, c.y() - r, self.HIT_HANDLE, self.HIT_HANDLE)

    def _hit_anchor(self, pos: QC.QPointF) -> str | None:
        """
        Which anchor (if any) sits under ``pos`` (item coordinates)? Corners take priority over edges when their...
        """
        # corners first so their hit rects don't get stolen by adjacent edge midpoints
        ordered = ("nw", "ne", "sw", "se", "n", "s", "w", "e")

        for a in ordered:
            if self._hit_rect(a).contains(pos):
                return a

        return None

    def mousePressEvent(self, event):
        # handles only exist on zones - label-only comments have none
        if (self.comment.w > 0 and self.comment.h > 0
                and event.button() == Qt.LeftButton
                and self.isSelected()):
            anchor = self._hit_anchor(event.pos())

            if anchor is not None:
                self._resizing = True
                self._resize_anchor = anchor
                # snapshot so each move recomputes from the original geometry
                self._press_scene_pos = event.scenePos()
                self._press_x = float(self.comment.x)
                self._press_y = float(self.comment.y)
                self._press_w = float(self.comment.w)
                self._press_h = float(self.comment.h)
                event.accept()

                return

        if (event.button() == Qt.LeftButton
                and not (event.modifiers() & (Qt.ControlModifier
                                                | Qt.ShiftModifier
                                                | Qt.AltModifier))
                and not self.isSelected()
                and not self.scene().selectedItems()):
            if self.canvas is not None:
                self.canvas._pending_comment_click = self

            event.ignore()

            return
        # drag-to-move only kicks in for already-selected comments

        if (event.button() == Qt.LeftButton
                and not self.isSelected()):
            self._suppress_move_until_release = True

        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if getattr(self, "_suppress_move_until_release", False):
            self._suppress_move_until_release = False

        if self._resizing:
            self._resizing = False
            self._resize_anchor = None
            self.canvas.comment_resized.emit(self.comment.id)
            event.accept()

            return

        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event):
        if self._resizing and self._resize_anchor:
            dx = event.scenePos().x() - self._press_scene_pos.x()
            dy = event.scenePos().y() - self._press_scene_pos.y()
            anchor = self._resize_anchor
            new_x = self._press_x
            new_y = self._press_y
            new_w = self._press_w
            new_h = self._press_h

            if "e" in anchor:
                new_w = max(self.MIN_W, self._press_w + dx)

            elif "w" in anchor:
                shift = min(dx, self._press_w - self.MIN_W)
                new_x = self._press_x + shift
                new_w = self._press_w - shift

            if "s" in anchor:
                new_h = max(self.MIN_H, self._press_h + dy)

            elif "n" in anchor:
                shift = min(dy, self._press_h - self.MIN_H)
                new_y = self._press_y + shift
                new_h = self._press_h - shift

            self.prepareGeometryChange()
            self.comment.w = float(new_w)
            self.comment.h = float(new_h)
            self.comment.x = float(new_x)
            self.comment.y = float(new_y)
            # move the item itself when the top/left edge was dragged
            self.setPos(new_x, new_y)
            self.update()
            event.accept()

            return

        super().mouseMoveEvent(event)

    def hoverMoveEvent(self, event):
        # live cursor feedback so the user knows which axis a handle will resize
        if (self.isSelected()
                and self.comment.w > 0 and self.comment.h > 0):
            anchor = self._hit_anchor(event.pos())

            if anchor:
                self.setCursor({
                    "n": Qt.SizeVerCursor,   "s":  Qt.SizeVerCursor,
                    "e": Qt.SizeHorCursor,   "w":  Qt.SizeHorCursor,
                    "nw": Qt.SizeFDiagCursor, "se": Qt.SizeFDiagCursor,
                    "ne": Qt.SizeBDiagCursor, "sw": Qt.SizeBDiagCursor,
                }[anchor])

            else:
                self.unsetCursor()

        else:
            self.unsetCursor()

        super().hoverMoveEvent(event)

    def itemChange(self, change, value):
        if change == QW.QGraphicsItem.ItemPositionChange:
            if getattr(self, "_suppress_move_until_release", False):
                return self.pos()

            self.comment.x = float(value.x())
            self.comment.y = float(value.y())

        return super().itemChange(change, value)

    def mouseDoubleClickEvent(self, event):
        self.canvas.start_edit_comment(self.comment.id)
        event.accept()


class GraphCanvas(QW.QGraphicsView):
    # ---- selection / structure / drops ----

    node_double_clicked = Signal(str)                            # node_id
    selection_changed = Signal(object)                           # str | None (back-compat)
    selection_ids_changed = Signal(list)                         # list[str]
    structure_changed = Signal()
    files_dropped_on_node = Signal(str, list)                    # node_id, paths
    files_dropped_on_empty = Signal(list)                        # paths

    # ---- node lifecycle (dispatched to MainWindow) ----

    request_create_node_at = Signal(QC.QPointF, str)             # scene_pos, kind
    request_run_node = Signal(str)                               # node_id
    request_test_node = Signal(str)                              # node_id (test only)
    request_cancel_node = Signal(str)                            # node_id
    request_reset_node = Signal(str)                             # node_id
    request_time_machine = Signal(str)                           # node_id
    request_run_with_parents = Signal(str, bool)                 # node_id, force_all
    request_run_parents_only = Signal(str)                       # node_id (skip target)
    request_run_group_parents = Signal(str)                      # group_output node_id
    request_open_folder = Signal(str)                            # node_id
    request_add_files_to = Signal(str)                           # node_id
    request_delete_node = Signal(str)                            # node_id
    request_rename_node = Signal(str)                            # node_id (F2)

    # ---- paste ----

    request_paste_nodes = Signal(QC.QPointF)                     # scene_pos
    request_paste_as_group = Signal(QC.QPointF)                  # scene_pos

    # ---- multi-selection batch ----

    request_test_nodes = Signal(list)                            # [node_id]
    request_run_nodes = Signal(list)                             # [node_id]
    request_reset_nodes = Signal(list)                           # [node_id]
    request_delete_nodes = Signal(list)                          # [node_id]
    request_bulk_rename = Signal(list)                           # [node_id]

    # ---- build / test set ----

    request_edit_build_set = Signal(str)                         # node_id
    request_set_build_set = Signal(str, str)                     # node_id, set_name ("" = clear)
    request_new_build_set = Signal(str)                          # node_id
    request_edit_test_set = Signal(str)                          # node_id
    request_set_test_set = Signal(str, str)                      # node_id, set_name ("" = clear)
    request_new_test_set = Signal(str)                           # node_id
    request_pick_build_set = Signal(str)                         # node_id
    request_pick_test_set = Signal(str)                          # node_id
    request_edit_test_set_for = Signal(str)                      # node_id (Ctrl+T)

    # ---- group / label ----

    request_set_label = Signal(str, str)                         # node_id, label ("" = clear)
    request_new_label_for_nodes = Signal(list)                   # [node_id]

    # ---- dependencies ----

    request_add_dependency = Signal(str, str)                    # child_id, new_parent_id
    request_remove_dependency = Signal(str, str)                 # child_id, parent_id
    dependency_drawn = Signal(str, str)                          # child_id, parent_id (Shift+drag)
    dependencies_delete_requested = Signal(list)                 # [(child_id, parent_id)]

    # ---- script (script-kind nodes) ----

    request_popout_script = Signal(str)                          # node_id
    request_view_script_output = Signal(str)                     # node_id - .htkgraph_output.txt

    # ---- kind conversion ----

    request_convert_to_script = Signal(str)                      # node_id
    request_convert_to_build = Signal(str)                       # node_id

    # ---- toggles ----

    request_toggle_generated_preview = Signal(str)               # node_id
    request_toggle_script_output = Signal(str)                   # node_id (script only)
    request_toggle_disabled = Signal(str)                        # node_id
    request_set_disabled_many = Signal(list, bool)               # [node_id], disabled

    # ---- layout / undo-redo commits ----

    request_auto_layout = Signal()
    waypoints_committed = Signal(str, list, list)                # key, old, new
    node_position_committed = Signal(str, QC.QPointF, QC.QPointF)  # id, old, new
    batch_move_started = Signal(str)                             # group label
    batch_move_finished = Signal()
    request_duplicate_drag = Signal(list, float, float)          # ids, dx, dy

    # ---- comments ----

    request_create_comment_at = Signal(QC.QPointF, bool)         # scene_pos, as_zone
    request_create_comment_rect = Signal(QC.QRectF)
    comment_resized = Signal(str)                                # comment.id
    comment_edited = Signal(str)                                 # comment.id
    comment_text_committed = Signal(str, str, str)               # id, old, new
    comment_geometry_committed = Signal(str, QC.QRectF, QC.QRectF)  # id, old_rect, new_rect
    comment_position_committed = Signal(str, QC.QPointF, QC.QPointF)  # id, old, new
    comments_delete_requested = Signal(list)                     # [comment_id]
    comment_selection_changed = Signal(list)                     # [comment_id]

    # ---- state change feed (drives the Output panel timeline) ----

    node_state_changed = Signal(str, str, str, str, str)         # nid, old_b, old_t, new_b, new_t

    _MIN_SCENE_HALF = 5000.0
    _DUP_DRAG_THRESHOLD_PX = 4
    _SCENE_PADDING = 1500.0

    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)
        self.project = project
        self._scene = QW.QGraphicsScene(self)
        self._scene.setSceneRect(-self._MIN_SCENE_HALF, -self._MIN_SCENE_HALF,
                                  self._MIN_SCENE_HALF * 2,
                                  self._MIN_SCENE_HALF * 2)
        self.setScene(self._scene)

        self.setRenderHint(QG.QPainter.Antialiasing, True)
        self.setRenderHint(QG.QPainter.SmoothPixmapTransform, True)
        self.setOptimizationFlag(
            QW.QGraphicsView.DontAdjustForAntialiasing, True
        )
        self.setOptimizationFlag(
            QW.QGraphicsView.DontSavePainterState, True
        )
        self.setViewportUpdateMode(QW.QGraphicsView.SmartViewportUpdate)
        self.setDragMode(QW.QGraphicsView.RubberBandDrag)
        self.setRubberBandSelectionMode(Qt.ContainsItemBoundingRect)
        self.rubberBandChanged.connect(self._on_rubber_band_changed)
        self._rb_base_selection: set[str] = set()
        self._rb_base_comment_selection: set[str] = set()
        self._rb_active: bool = False
        # press position in viewport coords for whatever left-press is in flight
        self._rb_press_view_pos: QC.QPoint | None = None
        self._pending_comment_click: "CommentItem" | None = None
        self.setTransformationAnchor(QW.QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QW.QGraphicsView.AnchorUnderMouse)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFrameShape(QW.QFrame.NoFrame)
        self.setAcceptDrops(True)

        self._node_items: dict[str, NodeItem] = {}
        self._edge_items: list[EdgeItem] = []
        self._comment_items: dict[str, CommentItem] = {}
        self._group_overlay_arrows: list = []
        # pre-press snapshot for comments - mirrors _press_positions for nodes
        self._comment_press_positions: dict[str, QC.QPointF] = {}
        self._panning = False
        self._pan_start = QC.QPointF()
        self._pre_press_selected: list[str] = []
        # edge-draw mode (Shift+left-drag from a node)
        self._edge_draw_src: str | None = None      # node id
        self._edge_draw_preview: QW.QGraphicsPathItem | None = None
        # halo + endpoint highlights for the edge-draw preview
        self._edge_draw_preview_halo: QW.QGraphicsPathItem | None = None
        self._edge_draw_src_item: "NodeItem" | None = None
        self._edge_draw_target_item: "NodeItem" | None = None
        # comment-area-draw mode (Shift+left-drag in empty space)
        self._comment_draw_origin: QC.QPointF | None = None
        self._comment_draw_preview: QW.QGraphicsRectItem | None = None
        # snapshot at press, diff at release, emit commits for moved nodes
        self._press_positions: dict[str, QC.QPointF] = {}
        # duplicate-drag mode (Ctrl+Left+drag on a node)
        self._dup_drag_pending: bool = False
        self._dup_drag_active: bool = False
        self._dup_drag_press_scene: QC.QPointF | None = None
        self._dup_drag_node_ids: list[str] = []
        self._dup_ghost_items: list[tuple[QW.QGraphicsItem, QC.QPointF]] = []
        self._dup_press_positions: dict[str, QC.QPointF] = {}
        # knife-tool state
        self._knife_origin: QC.QPointF | None = None
        self._knife_mode: str | None = None        # "cut" | "midpoint"
        self._knife_preview: QW.QGraphicsPathItem | None = None
        self._knife_hit_edges: set["EdgeItem"] = set()

        self._scene.selectionChanged.connect(self._emit_selection)
        # mirrors MainWindow's _node_clipboard
        self._has_clipboard_content = False
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self._hud_cursor_scene: QC.QPointF | None = None
        self._hud_summary: str = ""
        # last (build_state, test_state) seen - diffed to drive node_state_changed
        self._tracked_states: dict[str, tuple[str, str]] = {}
        self._set_dot_grid()
        # drives the running-pill pulse + queued-pill blink + live elapsed timer
        self._anim_timer = QC.QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick_running_anim)
        self.rebuild()

    def _expand_scene_rect_to_content(self) -> None:
        """
        Grow the pannable scene rectangle to comfortably contain every node and comment plus a generous margin
        """
        scene_rect = self._scene.sceneRect()
        # compose a bounding box from every NodeItem and CommentItem
        bb = QC.QRectF()

        for it in list(self._node_items.values()):
            r = it.sceneBoundingRect()
            bb = r if bb.isNull() else bb.united(r)

        for it in list(self._comment_items.values()):
            r = it.sceneBoundingRect()
            bb = r if bb.isNull() else bb.united(r)

        if bb.isNull():
            target = QC.QRectF(
                -self._MIN_SCENE_HALF, -self._MIN_SCENE_HALF,
                self._MIN_SCENE_HALF * 2, self._MIN_SCENE_HALF * 2,
            )

        else:
            bb = bb.adjusted(-self._SCENE_PADDING, -self._SCENE_PADDING,
                              self._SCENE_PADDING, self._SCENE_PADDING)
            half = self._MIN_SCENE_HALF
            target = bb.united(QC.QRectF(-half, -half, half * 2, half * 2))

        # only apply when something actually changed
        if (abs(scene_rect.left() - target.left()) > 1
                or abs(scene_rect.top() - target.top()) > 1
                or abs(scene_rect.right() - target.right()) > 1
                or abs(scene_rect.bottom() - target.bottom()) > 1):
            self._scene.setSceneRect(target)

    def _set_dot_grid(self):
        pm = QG.QPixmap(40, 40)
        pm.fill(QG.QColor(_T.BG_CANVAS))
        p = QG.QPainter(pm)
        p.setRenderHint(QG.QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QG.QBrush(QG.QColor(_T.BORDER_SOFT)))
        p.drawEllipse(QC.QPointF(20, 20), 1.0, 1.0)
        p.end()
        self._scene.setBackgroundBrush(QG.QBrush(pm))

    def rebuild(self) -> None:
        # re-set dot grid because clear() can drop the brush
        self._scene.clear()
        self._set_dot_grid()
        self._node_items.clear()
        self._edge_items.clear()
        self._comment_items.clear()
        # scene.clear() destroyed the overlay items already - drop stale refs
        self._group_overlay_arrows.clear()
        # drop the state-tracking snapshot
        self._tracked_states.clear()

        for node in self.project.nodes.values():
            item = NodeItem(node, self)
            self._scene.addItem(item)
            self._node_items[node.id] = item
            self._tracked_states[node.id] = (
                node.build_state, node.test_state,
            )

        for node in self.project.nodes.values():
            for pid in node.parent_ids:
                if pid in self._node_items:
                    edge = EdgeItem(self._node_items[pid], self._node_items[node.id])
                    self._scene.addItem(edge)
                    self._edge_items.append(edge)

        for comment in getattr(self.project, "comments", []):
            it = CommentItem(comment, self)
            self._scene.addItem(it)
            self._comment_items[comment.id] = it

        self._sync_running_anim()
        self._apply_item_cache_modes()
        self._expand_scene_rect_to_content()

    def add_node_item(self, node: Node) -> None:
        item = NodeItem(node, self)
        self._scene.addItem(item)
        self._node_items[node.id] = item
        # seed the tracker so the first update_node_item doesn't fire a phantom transition
        self._tracked_states[node.id] = (
            node.build_state, node.test_state,
        )

        for pid in node.parent_ids:
            if pid in self._node_items:
                edge = EdgeItem(self._node_items[pid], item)
                self._scene.addItem(edge)
                self._edge_items.append(edge)
        # match the canvas's current zoom-cache strategy - see rebuild
        self._apply_item_cache_modes()
        self.structure_changed.emit()
        self._expand_scene_rect_to_content()

    def remove_node_item(self, node_id: str) -> None:
        keep = []

        for e in self._edge_items:
            if e.src.node.id == node_id or e.dst.node.id == node_id:
                self._scene.removeItem(e)

            else:
                keep.append(e)

        self._edge_items = keep
        item = self._node_items.pop(node_id, None)

        if item:
            self._scene.removeItem(item)

        self._tracked_states.pop(node_id, None)
        self.structure_changed.emit()

    def update_node_item(self, node_id: str) -> None:
        item = self._node_items.get(node_id)

        if item is not None:
            curr = (item.node.build_state, item.node.test_state)
            prev = self._tracked_states.get(node_id)

            if prev is None:
                self._tracked_states[node_id] = curr

            elif prev != curr:
                self._tracked_states[node_id] = curr
                self.node_state_changed.emit(
                    node_id, prev[0], prev[1], curr[0], curr[1],
                )

        if item:
            item._invalidate_preview_cache()
            item._invalidate_geom_cache()
            # boundingRect() depends on the label tab - invalidate spatial cache first
            item.prepareGeometryChange()
            item.update()

        for e in self._edge_items:
            if e.src.node.id == node_id or e.dst.node.id == node_id:
                e.invalidate_data_cache()
                e.update()

        self._sync_running_anim()

    def invalidate_preview_caches(self) -> None:
        """
        Drop preview file-list caches on every node item - called periodically from the main window's FS-watcher tick...
        """
        for item in self._node_items.values():
            # either cache being populated means we have something to invalidate
            if (item._preview_cache is None
                    and item._script_output_cache is None):
                continue

            item._invalidate_preview_cache()
            item.prepareGeometryChange()
            item.update()

    def _apply_item_cache_modes(self) -> None:
        """
        No-op kept around so the existing zoom-changed call sites don't have to drop their hooks
        """

        return

    def _animating_node_items(self) -> list["NodeItem"]:
        """
        Items whose pill needs to repaint each tick - RUNNING (pulse + timer) and QUEUED (opacity blink)
        """

        return [it for it in self._node_items.values()
                if _has_animating_state(it.node)]

    def _sync_running_anim(self) -> None:
        """
        Start the pulse+blink ticker iff any node is currently running or queued; stop it otherwise
        """
        animating = self._animating_node_items()

        if animating and not self._anim_timer.isActive():
            self._anim_timer.start()

        elif not animating and self._anim_timer.isActive():
            self._anim_timer.stop()

    def _tick_running_anim(self) -> None:
        for it in self._animating_node_items():
            it.update()

    def update_edges_for(self, node_id: str) -> None:
        for e in self._edge_items:
            if e.src.node.id == node_id or e.dst.node.id == node_id:
                e.update_path()

        if self._group_overlay_arrows:
            self._refresh_group_overlay_arrows()

    def _clear_group_overlay_arrows(self) -> None:
        for it in self._group_overlay_arrows:
            try:
                self._scene.removeItem(it)

            except Exception:
                pass

        self._group_overlay_arrows.clear()

    def _refresh_group_overlay_arrows(self) -> None:
        """
        Drop any existing overlay arrows, then redraw the set implied by the current selection
        """
        self._clear_group_overlay_arrows()

        if self.project is None:
            return

        selected_ids = {
            it.node.id for it in self._scene.selectedItems()
            if isinstance(it, NodeItem)
        }

        if not selected_ids:
            return
        # only groups carried by selected nodes need overlay arrows
        relevant_groups: set[str] = set()

        for nid in selected_ids:
            n = self.project.nodes.get(nid)

            if n is not None and n.label:
                relevant_groups.add(n.label)

        if not relevant_groups:
            return
        # bucket nodes by label so inner loops don't rescan the whole dict per group
        by_label_sources: dict[str, list] = {}
        by_label_targets: dict[str, list] = {}

        for n in self.project.nodes.values():
            if not n.label or n.label not in relevant_groups:
                continue

            if n.kind == NodeKind.GROUP_OUTPUT:
                by_label_sources.setdefault(n.label, []).append(n)

            else:
                by_label_targets.setdefault(n.label, []).append(n)

        for group in relevant_groups:
            sources = by_label_sources.get(group, [])
            targets = by_label_targets.get(group, [])

            if not sources or not targets:
                continue

            for src in sources:
                for tgt in targets:
                    if (src.id not in selected_ids
                            and tgt.id not in selected_ids):
                        continue

                    self._make_group_overlay_arrow(src.id, tgt.id, group)

    def _make_group_overlay_arrow(self, src_id: str, dst_id: str,
                                    group: str) -> None:
        """
        Build one dashed, group-tinted arrow from ``src_id`` to ``dst_id`` and add it to the scene
        """
        src_item = self._node_items.get(src_id)
        dst_item = self._node_items.get(dst_id)

        if src_item is None or dst_item is None:
            return

        src_rect = src_item.body_scene_rect()
        dst_rect = dst_item.body_scene_rect()
        src_anchor, s_out = EdgeItem._closest_side_anchor(
            src_rect, dst_rect.center(),
        )
        dst_anchor, d_out = EdgeItem._closest_side_anchor(
            dst_rect, src_rect.center(),
        )
        # LOD check - mirrors EdgeItem._LOD_STRAIGHT
        try:
            lod = self.transform().m11()

        except Exception:
            lod = 1.0

        use_straight = lod < EdgeItem._LOD_STRAIGHT

        path = QG.QPainterPath(src_anchor)

        if use_straight:
            path.lineTo(dst_anchor)
            # tangent for the arrowhead in the straight-line case is just the (dst - src) direction
            dx = dst_anchor.x() - src_anchor.x()
            dy = dst_anchor.y() - src_anchor.y()
            tlen = math.hypot(dx, dy) or 1.0
            tin_x, tin_y = dx / tlen, dy / tlen

        else:
            # capped distance-driven control offset - short don't loop, long don't blow out
            dist = math.hypot(
                dst_anchor.x() - src_anchor.x(),
                dst_anchor.y() - src_anchor.y(),
            )
            offset = max(20.0, min(dist * 0.45, 140.0))
            c1 = QC.QPointF(src_anchor.x() + s_out.x() * offset,
                          src_anchor.y() + s_out.y() * offset)
            c2 = QC.QPointF(dst_anchor.x() - (-d_out.x()) * offset,
                          dst_anchor.y() - (-d_out.y()) * offset)
            path.cubicTo(c1, c2, dst_anchor)
            tin_x, tin_y = -d_out.x(), -d_out.y()

        # tint from the group's label colour so each group's overlays visually echo their nodes
        tint = QG.QColor(self.project.label_color(group)).lighter(135)
        tint_soft = QG.QColor(tint)
        tint_soft.setAlpha(140)
        arrow = QW.QGraphicsPathItem(path)
        pen_w = 1.8 if not use_straight else 1.4
        pen = QG.QPen(tint_soft, pen_w, Qt.DashLine)
        pen.setCapStyle(Qt.RoundCap)
        arrow.setPen(pen)
        arrow.setBrush(Qt.NoBrush)
        # below regular edges (z = -1) so they don't shadow real arrows or steal hits
        arrow.setZValue(-2)
        arrow.setFlag(QW.QGraphicsItem.ItemIsSelectable, False)
        arrow.setFlag(QW.QGraphicsItem.ItemIsFocusable, False)
        arrow.setAcceptHoverEvents(False)
        arrow.setAcceptedMouseButtons(Qt.NoButton)
        self._scene.addItem(arrow)
        self._group_overlay_arrows.append(arrow)
        ux, uy = tin_x, tin_y
        px, py = -uy, ux
        head_len = 9.0
        head_w = 5.0
        base_x = dst_anchor.x() - ux * head_len
        base_y = dst_anchor.y() - uy * head_len
        head = QG.QPainterPath()
        head.moveTo(dst_anchor)
        head.lineTo(base_x + px * head_w, base_y + py * head_w)
        head.lineTo(base_x - px * head_w, base_y - py * head_w)
        head.closeSubpath()
        head_item = QW.QGraphicsPathItem(head)
        head_item.setBrush(QG.QBrush(tint_soft))
        head_item.setPen(QG.QPen(tint_soft, 1))
        head_item.setZValue(-2)
        head_item.setFlag(QW.QGraphicsItem.ItemIsSelectable, False)
        head_item.setAcceptHoverEvents(False)
        head_item.setAcceptedMouseButtons(Qt.NoButton)
        self._scene.addItem(head_item)
        self._group_overlay_arrows.append(head_item)

    def refresh_edges_for_node(self, node_id: str) -> None:
        keep = []

        for e in self._edge_items:
            if e.dst.node.id == node_id:
                self._scene.removeItem(e)

            else:
                keep.append(e)

        self._edge_items = keep
        node = self.project.nodes.get(node_id)

        if not node:
            return

        for pid in node.parent_ids:
            if pid in self._node_items and node_id in self._node_items:
                edge = EdgeItem(self._node_items[pid], self._node_items[node_id])
                self._scene.addItem(edge)
                self._edge_items.append(edge)

        self.structure_changed.emit()

    def _emit_selection(self) -> None:
        self._refresh_group_overlay_arrows()
        items = [it for it in self._scene.selectedItems() if isinstance(it, NodeItem)]
        ids = [it.node.id for it in items]
        self.selection_ids_changed.emit(ids)

        if ids:
            self.selection_changed.emit(ids[0])

        else:
            self.selection_changed.emit(None)
        cids = [it.comment.id for it in self._scene.selectedItems()
                if isinstance(it, CommentItem)]
        self.comment_selection_changed.emit(cids)

    def _on_rubber_band_changed(self, viewport_rect, from_scene_pt,
                                  to_scene_pt) -> None:
        """
        Apply our own enclose-the-visible-body selection rule
        """
        # empty viewportRect signals the band ended (mouse release)
        if viewport_rect.isNull() or viewport_rect.isEmpty():
            self._rb_active = False

            return

        self._rb_active = True
        tl_scene = self.mapToScene(viewport_rect.topLeft())
        br_scene = self.mapToScene(viewport_rect.bottomRight())
        band = QC.QRectF(tl_scene, br_scene).normalized()
        self._apply_rb_selection_for_band(band)

    def _apply_rb_selection_for_band(self, band: QC.QRectF) -> None:
        """
        Compute the canonical rubber-band selection for ``band`` - items whose visible body is FULLY inside - and...
        """
        # compute the items whose VISIBLE body is fully inside the band
        node_hits: set[str] = set()

        for nid, item in self._node_items.items():
            if band.contains(item.body_scene_rect()):
                node_hits.add(nid)

        comment_hits: set[str] = set()

        for cid, item in self._comment_items.items():
            if band.contains(item.body_scene_rect()):
                comment_hits.add(cid)
        # final selection = base (from Ctrl-extension) U band hits
        target_nodes = self._rb_base_selection | node_hits
        target_comments = self._rb_base_comment_selection | comment_hits
        self._scene.blockSignals(True)

        try:
            for nid, item in self._node_items.items():
                want = nid in target_nodes

                if item.isSelected() != want:
                    item.setSelected(want)

            for cid, item in self._comment_items.items():
                want = cid in target_comments

                if item.isSelected() != want:
                    item.setSelected(want)

        finally:
            self._scene.blockSignals(False)

        self._emit_selection()

    def select_node(self, node_id: str, *, center: bool = True) -> None:
        """
        Mark ``node_id`` as the canvas selection. ``center`` (the historical default) pans the viewport to the node;...
        """
        self._scene.clearSelection()
        item = self._node_items.get(node_id)

        if item:
            item.setSelected(True)

            if center:
                self.centerOn(item)

    def set_clipboard_has_content(self, has_content: bool) -> None:
        """
        Track whether the application's internal node clipboard has anything in it
        """
        self._has_clipboard_content = bool(has_content)

    def focus_node(self, node_id: str) -> None:
        """
        Quick-snap: select the node, center the view on it, and scale to a comfortable zoom level so the node is easy...
        """
        item = self._node_items.get(node_id)

        if item is None:
            return

        self._scene.clearSelection()
        item.setSelected(True)
        target_scale = 1.2
        cur_scale = self.transform().m11()

        if cur_scale < target_scale:
            factor = target_scale / cur_scale
            self.scale(factor, factor)
            self._apply_item_cache_modes()
        self.centerOn(item)

    def wheelEvent(self, event: QG.QWheelEvent) -> None:
        zooming_in = event.angleDelta().y() > 0
        factor = 1.15 if zooming_in else 1 / 1.15
        cur = self.transform().m11()
        new = cur * factor

        if zooming_in and new > 4.0:
            return

        if not zooming_in and new < 0.1:
            return
        was_straight = cur < EdgeItem._LOD_STRAIGHT
        self.scale(factor, factor)
        now_straight = new < EdgeItem._LOD_STRAIGHT

        if (was_straight != now_straight
                and self._group_overlay_arrows):
            self._refresh_group_overlay_arrows()
        self._apply_item_cache_modes()

    def mousePressEvent(self, event: QG.QMouseEvent) -> None:
        self.setFocus(Qt.MouseFocusReason)
        # capture the press view-position and the rubber-band base selection BEFORE super runs

        if event.button() == Qt.LeftButton:
            self._rb_press_view_pos = event.position().toPoint()
            extending = bool(event.modifiers()
                              & (Qt.ControlModifier | Qt.ShiftModifier))

            if extending:
                self._rb_base_selection = {
                    it.node.id for it in self._scene.selectedItems()
                    if isinstance(it, NodeItem)
                }
                self._rb_base_comment_selection = {
                    it.comment.id for it in self._scene.selectedItems()
                    if isinstance(it, CommentItem)
                }

            else:
                self._rb_base_selection = set()
                self._rb_base_comment_selection = set()

        if event.button() == Qt.MiddleButton or (
            event.button() == Qt.LeftButton and event.modifiers() & Qt.AltModifier
        ):
            self._panning = True
            self._pan_start = event.position()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()

            return

        if (event.button() == Qt.LeftButton
                and event.modifiers() & Qt.ControlModifier
                and not (event.modifiers() & Qt.AltModifier)):
            view_pt = event.position().toPoint()
            on_object = False

            for it in self.items(view_pt):
                if isinstance(it, (NodeItem, CommentItem, EdgeItem)):
                    on_object = True
                    break

            if not on_object:
                self._knife_origin = self.mapToScene(view_pt)
                self._knife_mode = (
                    "midpoint" if (event.modifiers() & Qt.ShiftModifier)
                    else "cut"
                )
                self._begin_knife_preview(self._knife_origin)
                self.setCursor(Qt.CrossCursor)
                event.accept()

                return
        # Shift+Left on a node starts an edge-draw

        if (event.button() == Qt.LeftButton
                and event.modifiers() & Qt.ShiftModifier):
            node_item = self._node_at(event.position().toPoint())

            if node_item is not None:
                blockers = self.project._busy_label_blockers(node_item.node.id)

                if blockers:
                    shown = ", ".join(blockers[:6])

                    if len(blockers) > 6:
                        shown += f" (+{len(blockers) - 6} more)"

                    try:
                        win = self.window()
                        sb = getattr(win, "statusBar", None)

                        if callable(sb):
                            sb().showMessage(
                                f"Cannot draw dependency while running: "
                                f"{shown}", 5000,
                            )

                    except Exception:
                        pass

                    event.accept()

                    return

                self._edge_draw_src = node_item.node.id
                self._begin_edge_preview(
                    node_item,
                    self.mapToScene(event.position().toPoint()),
                )
                self.setCursor(Qt.CrossCursor)
                event.accept()

                return
            scene_pt = self.mapToScene(event.position().toPoint())

            for it in self.items(event.position().toPoint()):
                if isinstance(it, (NodeItem, CommentItem, EdgeItem)):
                    break
            else:
                self._comment_draw_origin = scene_pt
                self._begin_comment_draw_preview(scene_pt)
                self.setCursor(Qt.CrossCursor)
                event.accept()

                return

        if (event.button() == Qt.LeftButton
                and event.modifiers() & Qt.ControlModifier
                and not (event.modifiers() & Qt.ShiftModifier)
                and not (event.modifiers() & Qt.AltModifier)):
            press_node = self._node_at(event.position().toPoint())

            if press_node is not None:
                if press_node.isSelected():
                    ids = [
                        it.node.id for it in self._scene.selectedItems()
                        if isinstance(it, NodeItem)
                    ]

                else:
                    ids = [press_node.node.id]

                self._dup_drag_pending = True
                self._dup_drag_active = False
                self._dup_drag_press_scene = self.mapToScene(
                    event.position().toPoint(),
                )
                self._dup_drag_node_ids = list(ids)
                self._dup_press_positions = {
                    nid: QC.QPointF(it.pos())
                    for nid, it in self._node_items.items()
                }

                for it in self._node_items.values():
                    if it.flags() & QW.QGraphicsItem.ItemIsMovable:
                        it.setFlag(QW.QGraphicsItem.ItemIsMovable, False)
                # fall through - super runs the Ctrl-click toggle
        self._pre_press_selected = [
            it.node.id for it in self._scene.selectedItems()
            if isinstance(it, NodeItem)
        ]
        # snapshot pre-drag positions so release can emit node_position_committed for undo
        self._press_positions = {
            nid: QC.QPointF(item.pos()) for nid, item in self._node_items.items()
        }
        self._comment_press_geom = {
            cid: QC.QRectF(item.comment.x, item.comment.y,
                         max(float(item.comment.w), 0.0),
                         max(float(item.comment.h), 0.0))
            for cid, item in self._comment_items.items()
        }
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QG.QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            target_ids = set(self._pre_press_selected)
            self._scene.blockSignals(True)

            try:
                for nid, item in self._node_items.items():
                    item.setSelected(nid in target_ids)

            finally:
                self._scene.blockSignals(False)

            self._emit_selection()
            pos = event.position().toPoint()
            scene_pt = self.mapToScene(pos)
            target_node: NodeItem | None = None
            target_comment: CommentItem | None = None
            target_edge: EdgeItem | None = None

            for it in self.items(pos):
                if target_node is None and isinstance(it, NodeItem):
                    target_node = it

                if target_comment is None and isinstance(it, CommentItem):
                    target_comment = it

                if target_edge is None and isinstance(it, EdgeItem):
                    target_edge = it

                if target_node and target_comment and target_edge:
                    break

            if target_node is not None:
                self.node_double_clicked.emit(target_node.node.id)
                event.accept()

                return

            if target_edge is not None:
                self._toggle_edge_waypoint(target_edge, scene_pt)
                event.accept()

                return

            if target_comment is not None:
                self.start_edit_comment(target_comment.comment.id)
                event.accept()

                return
            # empty canvas - spawn a comment in place
            self.request_create_comment_at.emit(scene_pt, False)
            event.accept()

            return

        super().mouseDoubleClickEvent(event)

    def _toggle_edge_waypoint(self, edge: "EdgeItem", scene_pt: QC.QPointF) -> None:
        """
        Add a waypoint at ``scene_pt`` (or remove the existing one under the cursor) and persist the change
        """
        key = edge.waypoint_key()
        store = self.project.edge_waypoints
        old_list = [list(p) for p in store.get(key, [])]
        existing_idx = edge.waypoint_at(scene_pt)

        if existing_idx is not None:
            current = [list(p) for p in old_list]

            if 0 <= existing_idx < len(current):
                current.pop(existing_idx)

            new_list = current

        else:
            current = [list(p) for p in old_list]
            insert_at = self._best_waypoint_insert_index(edge, scene_pt, current)
            current.insert(insert_at, [float(scene_pt.x()), float(scene_pt.y())])
            new_list = current

        if new_list == old_list:
            return

        self._apply_waypoints(key, new_list)
        self.waypoints_committed.emit(key, old_list, new_list)

    def _apply_waypoints(self, key: str, new_list: list) -> None:
        """
        Write ``new_list`` into the project's waypoint store and repaint the affected edge
        """
        store = self.project.edge_waypoints

        if new_list:
            store[key] = [list(p) for p in new_list]

        else:
            store.pop(key, None)

        self.project.save()
        # locate the edge by key so a redo after an edge rebuild still finds the right item
        for e in self._edge_items:
            if e.waypoint_key() == key:
                e.prepareGeometryChange()
                e.update_path()
                e.update()
                break

    @staticmethod
    def _best_waypoint_insert_index(edge: "EdgeItem", scene_pt: QC.QPointF,
                                      current: list) -> int:
        """
        Pick where to insert a new waypoint along the edge so the added point lands on the segment closest to...
        """
        sr = edge.src.body_scene_rect().center()
        dr = edge.dst.body_scene_rect().center()
        anchors = [sr] + [QC.QPointF(p[0], p[1]) for p in current] + [dr]
        best = 0
        best_dist = float("inf")

        for i in range(len(anchors) - 1):
            a, b = anchors[i], anchors[i + 1]
            # closest point on segment a->b to scene_pt - same as line-pick hit-test
            ax, ay = a.x(), a.y()
            bx, by = b.x(), b.y()
            seg_dx, seg_dy = bx - ax, by - ay
            seg_len2 = seg_dx * seg_dx + seg_dy * seg_dy

            if seg_len2 == 0:
                t = 0.0

            else:
                t = ((scene_pt.x() - ax) * seg_dx
                     + (scene_pt.y() - ay) * seg_dy) / seg_len2
                t = max(0.0, min(1.0, t))

            cx = ax + t * seg_dx
            cy = ay + t * seg_dy
            dx = scene_pt.x() - cx
            dy = scene_pt.y() - cy
            d = dx * dx + dy * dy

            if d < best_dist:
                best_dist = d
                best = i  # insert AFTER segment-start, i.e. at index i

        return best

    def mouseMoveEvent(self, event: QG.QMouseEvent) -> None:
        self._update_hud(event.position().toPoint())

        if self._panning:
            delta = event.position() - self._pan_start
            self._pan_start = event.position()
            self.horizontalScrollBar().setValue(
                self.horizontalScrollBar().value() - int(delta.x())
            )
            self.verticalScrollBar().setValue(
                self.verticalScrollBar().value() - int(delta.y())
            )
            event.accept()

            return

        if self._edge_draw_src is not None:
            self._update_edge_preview(self.mapToScene(event.position().toPoint()))
            event.accept()

            return

        if self._comment_draw_origin is not None:
            self._update_comment_draw_preview(
                self.mapToScene(event.position().toPoint())
            )
            event.accept()

            return

        if self._knife_origin is not None:
            self._update_knife_preview(
                self.mapToScene(event.position().toPoint())
            )
            event.accept()

            return

        if self._dup_drag_pending:
            scene_now = self.mapToScene(event.position().toPoint())
            press = self._dup_drag_press_scene

            if press is not None:
                # viewport-pixel delta so the threshold reads the same at any zoom
                v_press = self.mapFromScene(press)
                v_now = event.position().toPoint()
                vdx = abs(v_now.x() - v_press.x())
                vdy = abs(v_now.y() - v_press.y())

                if (not self._dup_drag_active
                        and (vdx > self._DUP_DRAG_THRESHOLD_PX
                              or vdy > self._DUP_DRAG_THRESHOLD_PX)):
                    self._dup_drag_active = True

                    for nid, pos in self._dup_press_positions.items():
                        item = self._node_items.get(nid)

                        if item is not None and item.pos() != pos:
                            item.setPos(pos)

                    self._spawn_dup_ghosts()

                if self._dup_drag_active:
                    dx = scene_now.x() - press.x()
                    dy = scene_now.y() - press.y()

                    for ghost, base_pos in self._dup_ghost_items:
                        ghost.setPos(base_pos.x() + dx,
                                      base_pos.y() + dy)

            event.accept()

            return

        super().mouseMoveEvent(event)

        if (self._rb_press_view_pos is not None
                and not self.rubberBandRect().isEmpty()):
            press_scene = self.mapToScene(self._rb_press_view_pos)
            cur_scene = self.mapToScene(event.position().toPoint())
            band = QC.QRectF(press_scene, cur_scene).normalized()
            self._apply_rb_selection_for_band(band)

    def leaveEvent(self, event) -> None:
        # cursor left the viewport - clear the HUD so a stale position doesn't linger
        self._hud_cursor_scene = None
        self._hud_summary = ""
        self.viewport().update()
        super().leaveEvent(event)

    def _update_hud(self, view_pos) -> None:
        """
        Recompute the overlay's cursor coordinate + hover summary from a viewport-space cursor position
        """
        scene_pt = self.mapToScene(view_pos)
        self._hud_cursor_scene = scene_pt
        self._hud_summary = self._compute_hover_summary(view_pos)
        self.viewport().update()

    def _compute_hover_summary(self, view_pos) -> str:
        """
        One-line description of whatever the cursor is over
        """
        node_item = None
        edge_item = None
        comment_item = None

        for it in self.items(view_pos):
            if node_item is None and isinstance(it, NodeItem):
                node_item = it

            elif edge_item is None and isinstance(it, EdgeItem):
                edge_item = it

            elif comment_item is None and isinstance(it, CommentItem):
                comment_item = it

            if node_item and edge_item and comment_item:
                break

        if node_item is not None:
            n = node_item.node
            kind_label = {
                NodeKind.BUILD: "Build",
                NodeKind.GROUP_OUTPUT: "Group",
                NodeKind.SCRIPT: "Script",
            }.get(n.kind, "Node")
            parts = [f"{kind_label}: {n.path}"]

            if n.kind != NodeKind.GROUP_OUTPUT:
                parts.append(f"build {n.build_state}")

                if n.test_state != TestState.NONE:
                    parts.append(f"test {n.test_state}")

            return "  *  ".join(parts)

        if edge_item is not None:
            src = edge_item.src.node
            dst = edge_item.dst.node

            return f"Dependency: {src.path} -> {dst.path}"

        if comment_item is not None:
            cmt = comment_item.comment
            txt = (cmt.text or "").strip()
            preview = txt.splitlines()[0] if txt else "(empty comment)"

            if len(preview) > 60:
                preview = preview[:57] + "..."
            # zones carry an explicit width / height; plain comments default both to zero
            is_zone = (float(getattr(cmt, "w", 0) or 0) > 0
                        and float(getattr(cmt, "h", 0) or 0) > 0)
            kind = "Zone" if is_zone else "Comment"

            return f"{kind}: {preview}"

        return ""

    def drawForeground(self, painter: QG.QPainter, rect: QC.QRectF) -> None:
        """
        Paint the bottom-left HUD overlay as two stacked chips - the cursor coordinates on the bottom, the hover...
        """
        super().drawForeground(painter, rect)
        cursor = self._hud_cursor_scene
        summary = (self._hud_summary or "").strip()

        if cursor is None and not summary:
            return

        painter.save()

        try:
            painter.resetTransform()
            painter.setRenderHint(QG.QPainter.Antialiasing, True)
            vp = self.viewport().rect()
            font = _font(9)
            painter.setFont(font)
            fm = painter.fontMetrics()
            pad_x, pad_y = 7, 4
            margin = 8
            gap = 5
            bg = QG.QColor(_T.BG_PANEL)
            bg.setAlpha(140)
            border = QG.QColor(_T.BORDER_SOFT)
            border.setAlpha(140)
            text_color = QG.QColor(_T.FG_SECONDARY)
            text_color.setAlpha(190)
            painter.setPen(QG.QPen(border, 1))
            painter.setBrush(QG.QBrush(bg))

            def _draw_chip(text: str, x: float, y: float) -> tuple[float, float]:
                w = fm.horizontalAdvance(text) + 2 * pad_x
                h = fm.height() + 2 * pad_y
                painter.setPen(QG.QPen(border, 1))
                painter.setBrush(QG.QBrush(bg))
                painter.drawRoundedRect(QC.QRectF(x, y, w, h), 4, 4)
                painter.setPen(QG.QPen(text_color))
                painter.drawText(int(x + pad_x),
                                  int(y + pad_y + fm.ascent()),
                                  text)

                return w, h

            cur_y = vp.bottom() - margin
            x0 = vp.left() + margin

            if cursor is not None:
                coord_text = f"x: {cursor.x():.0f}    y: {cursor.y():.0f}"
                _, h = _draw_chip(coord_text, x0, cur_y - (fm.height() + 2 * pad_y))
                cur_y -= h + gap

            if summary:
                _draw_chip(summary, x0, cur_y - (fm.height() + 2 * pad_y))

        finally:
            painter.restore()

    def mouseReleaseEvent(self, event: QG.QMouseEvent) -> None:
        if self._panning and event.button() in (Qt.MiddleButton, Qt.LeftButton):
            self._panning = False
            self.setCursor(Qt.ArrowCursor)
            event.accept()

            return
        # duplicate-drag terminator

        if (self._dup_drag_pending
                and event.button() == Qt.LeftButton):
            committed = self._dup_drag_active

            if committed:
                scene_now = self.mapToScene(event.position().toPoint())
                press = self._dup_drag_press_scene

                if (press is not None and self._dup_drag_node_ids):
                    dx = scene_now.x() - press.x()
                    dy = scene_now.y() - press.y()
                    self.request_duplicate_drag.emit(
                        list(self._dup_drag_node_ids),
                        float(dx), float(dy),
                    )

            self._clear_dup_ghosts()
            self._dup_drag_active = False
            self._dup_drag_press_scene = None
            self._dup_drag_node_ids = []
            self._dup_press_positions = {}
            snapshot = dict(self._dup_press_positions)
            self._dup_press_positions = {}

            def _finalize_dup_drag():
                self._dup_drag_pending = False

                for nid, pos in snapshot.items():
                    item = self._node_items.get(nid)

                    if item is not None and item.pos() != pos:
                        item.setPos(pos)

                for it in self._node_items.values():
                    it.setFlag(QW.QGraphicsItem.ItemIsMovable, True)
            QC.QTimer.singleShot(0, lambda: QC.QTimer.singleShot(
                0, _finalize_dup_drag,
            ))

            if committed:
                event.accept()

                return
            # no drag - let super() handle it so Qt's click/selection state stays consistent

        if self._edge_draw_src is not None and event.button() == Qt.LeftButton:
            target = self._node_at(event.position().toPoint())
            src_id = self._edge_draw_src
            self._end_edge_preview()
            self.setCursor(Qt.ArrowCursor)
            self._edge_draw_src = None

            if target is not None and target.node.id != src_id:
                # convention: drag parent -> child means "this depends on the source"
                self.dependency_drawn.emit(target.node.id, src_id)

            event.accept()

            return

        if (self._comment_draw_origin is not None
                and event.button() == Qt.LeftButton):
            origin = self._comment_draw_origin
            end = self.mapToScene(event.position().toPoint())
            self._end_comment_draw_preview()
            self.setCursor(Qt.ArrowCursor)
            self._comment_draw_origin = None
            rect = QC.QRectF(origin, end).normalized()

            if (rect.width() >= CommentItem.MIN_W
                    and rect.height() >= CommentItem.MIN_H):
                self.request_create_comment_rect.emit(rect)

            event.accept()

            return
        # capture rubber-band BEFORE super - Qt clears rubberBandRect() inside its own release
        rb_was_active = (event.button() == Qt.LeftButton
                          and not self.rubberBandRect().isEmpty())

        if (self._knife_origin is not None
                and event.button() == Qt.LeftButton):
            origin = self._knife_origin
            end = self.mapToScene(event.position().toPoint())
            mode = self._knife_mode
            self._end_knife_preview()
            self.setCursor(Qt.ArrowCursor)
            self._knife_origin = None
            self._knife_mode = None
            chord_len = math.hypot(end.x() - origin.x(),
                                    end.y() - origin.y())

            if chord_len >= 4.0:
                hits = self._knife_compute_intersections(origin, end)

                if mode == "cut" and hits:
                    safe_hits = []
                    blocked_names: list[str] = []

                    for edge, pt in hits:
                        child_id = edge.dst.node.id
                        blockers = self.project._busy_label_blockers(
                            child_id
                        )

                        if blockers:
                            blocked_names.append(edge.dst.node.name)
                            continue

                        safe_hits.append((edge, pt))

                    if blocked_names:
                        shown = ", ".join(blocked_names[:6])

                        if len(blocked_names) > 6:
                            shown += f" (+{len(blocked_names) - 6} more)"

                        try:
                            win = self.window()
                            sb = getattr(win, "statusBar", None)

                            if callable(sb):
                                sb().showMessage(
                                    f"Kept edges into running subtree(s): "
                                    f"{shown}", 5000,
                                )

                        except Exception:
                            pass

                    if safe_hits:
                        keys = [
                            (edge.dst.node.id, edge.src.node.id)
                            for edge, _pt in safe_hits
                        ]
                        self.dependencies_delete_requested.emit(keys)

                elif mode == "midpoint" and hits:
                    self._knife_apply_midpoints(hits)

            event.accept()

            return

        super().mouseReleaseEvent(event)

        if rb_was_active and self._rb_press_view_pos is not None:
            press_scene = self.mapToScene(self._rb_press_view_pos)
            release_scene = self.mapToScene(event.position().toPoint())
            band = QC.QRectF(press_scene, release_scene).normalized()
            self._apply_rb_selection_for_band(band)

        if (self._pending_comment_click is not None
                and event.button() == Qt.LeftButton):
            cmt_item = self._pending_comment_click
            self._pending_comment_click = None
            view_now = event.position().toPoint()
            view_press = self._rb_press_view_pos or view_now
            vdx = abs(view_now.x() - view_press.x())
            vdy = abs(view_now.y() - view_press.y())

            if (vdx <= self._DUP_DRAG_THRESHOLD_PX
                    and vdy <= self._DUP_DRAG_THRESHOLD_PX):
                try:
                    self._scene.clearSelection()
                    cmt_item.setSelected(True)

                except RuntimeError:
                    # comment item was deleted between press and release (unlikely but defensive)
                    pass
        # drop the press snapshot so stale values don't leak into the next release

        if event.button() == Qt.LeftButton:
            self._rb_press_view_pos = None
        moved_nodes: list = []

        if self._press_positions:
            for nid, old in self._press_positions.items():
                item = self._node_items.get(nid)

                if item is None:
                    continue

                new = QC.QPointF(item.pos())

                if (old - new).manhattanLength() > 0.5:
                    moved_nodes.append((nid, old, new))

            self._press_positions = {}

        moved_comments: list = []
        resized_comments: list = []

        if self._comment_press_geom:
            for cid, old_rect in self._comment_press_geom.items():
                item = self._comment_items.get(cid)

                if item is None:
                    continue

                cmt = item.comment
                new_rect = QC.QRectF(
                    float(cmt.x), float(cmt.y),
                    max(float(cmt.w), 0.0), max(float(cmt.h), 0.0),
                )

                if old_rect == new_rect:
                    continue

                size_changed = (
                    abs(old_rect.width() - new_rect.width()) > 0.5
                    or abs(old_rect.height() - new_rect.height()) > 0.5
                )

                if size_changed:
                    resized_comments.append((cid, old_rect, new_rect))

                else:
                    pos_delta = (old_rect.topLeft() - new_rect.topLeft())

                    if pos_delta.manhattanLength() > 0.5:
                        moved_comments.append((cid, old_rect.topLeft(),
                                                new_rect.topLeft()))

            self._comment_press_geom = {}

        total = (len(moved_nodes) + len(moved_comments)
                  + len(resized_comments))

        if total == 0:
            return

        grouping = total > 1

        if grouping:
            # label specific to what moved so the undo menu reads for mixed selections
            kinds: list[str] = []

            if moved_nodes:
                kinds.append(
                    f"{len(moved_nodes)} node{'s' if len(moved_nodes) != 1 else ''}"
                )

            cmt_count = len(moved_comments) + len(resized_comments)

            if cmt_count:
                kinds.append(
                    f"{cmt_count} comment{'s' if cmt_count != 1 else ''}"
                )

            self.batch_move_started.emit("move " + " + ".join(kinds))

        try:
            for nid, old, new in moved_nodes:
                self.node_position_committed.emit(nid, old, new)

            for cid, old, new in moved_comments:
                self.comment_position_committed.emit(cid, old, new)

            for cid, old_r, new_r in resized_comments:
                self.comment_geometry_committed.emit(cid, old_r, new_r)

        finally:
            if grouping:
                self.batch_move_finished.emit()
        # drag-finished - content may have spilled outside the current scene rect
        self._expand_scene_rect_to_content()

    def keyPressEvent(self, event: QG.QKeyEvent) -> None:
        # skip the F = fit-all shortcut when an inline comment editor is active
        if (event.key() == Qt.Key_F
                and getattr(self, "_comment_editor", None) is None):
            self.fit_all()
            event.accept()

            return

        if event.key() == Qt.Key_Escape and self._edge_draw_src is not None:
            self._end_edge_preview()
            self.setCursor(Qt.ArrowCursor)
            self._edge_draw_src = None
            event.accept()

            return

        if (event.key() == Qt.Key_Escape
                and self._comment_draw_origin is not None):
            self._end_comment_draw_preview()
            self.setCursor(Qt.ArrowCursor)
            self._comment_draw_origin = None
            event.accept()

            return

        if (event.key() == Qt.Key_Escape
                and self._knife_origin is not None):
            self._end_knife_preview()
            self.setCursor(Qt.ArrowCursor)
            self._knife_origin = None
            self._knife_mode = None
            event.accept()

            return
        # ---- selected-node shortcuts ----
        sel_node_ids = [it.node.id for it in self._scene.selectedItems()
                        if isinstance(it, NodeItem)]

        if sel_node_ids:
            # F2: rename
            if event.key() == Qt.Key_F2:
                if len(sel_node_ids) == 1:
                    self.request_rename_node.emit(sel_node_ids[0])

                else:
                    self.request_bulk_rename.emit(list(sel_node_ids))

                event.accept()

                return
            # enter / Return: open the node folder (or run, if asked)

            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                if len(sel_node_ids) == 1:
                    self.request_open_folder.emit(sel_node_ids[0])
                    event.accept()

                    return
            # Ctrl+R: reset selected - mirrors inspector button + right-click Reset

            if (event.key() == Qt.Key_R
                    and event.modifiers() & Qt.ControlModifier):
                self.request_reset_nodes.emit(list(sel_node_ids))
                event.accept()

                return
            # Ctrl+E: open the build set in the editor (single-node).

            if (event.key() == Qt.Key_E
                    and event.modifiers() & Qt.ControlModifier
                    and len(sel_node_ids) == 1):
                self.request_edit_build_set.emit(sel_node_ids[0])
                event.accept()

                return
            # Ctrl+T: open the test set in the editor (single-node).
            # script nodes don't carry a test_set - skip

            if (event.key() == Qt.Key_T
                    and event.modifiers() & Qt.ControlModifier
                    and len(sel_node_ids) == 1):
                sel_node = next(
                    (it.node for it in self._scene.selectedItems()
                     if isinstance(it, NodeItem)),
                    None,
                )

                if sel_node is not None and sel_node.kind != NodeKind.SCRIPT:
                    self.request_edit_test_set_for.emit(sel_node_ids[0])
                    event.accept()

                    return
            # F5 / Ctrl+Return: run the selected node(s)

            if (event.key() == Qt.Key_F5
                    or (event.key() in (Qt.Key_Return, Qt.Key_Enter)
                        and event.modifiers() & Qt.ControlModifier)):
                if len(sel_node_ids) == 1:
                    self.request_run_node.emit(sel_node_ids[0])

                else:
                    self.request_run_nodes.emit(list(sel_node_ids))

                event.accept()

                return

        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            sel_edges = [it for it in self._scene.selectedItems()
                         if isinstance(it, EdgeItem)]
            sel_comments = [it for it in self._scene.selectedItems()
                            if isinstance(it, CommentItem)]
            sel_nodes = [it for it in self._scene.selectedItems()
                         if isinstance(it, NodeItem)]

            if (sel_edges or sel_comments) and not sel_nodes:
                # handle edge/comment delete inline - no need for main window's delete
                if sel_edges:
                    pairs = [(e.dst.node.id, e.src.node.id) for e in sel_edges]
                    self.dependencies_delete_requested.emit(pairs)

                if sel_comments:
                    self.comments_delete_requested.emit(
                        [c.comment.id for c in sel_comments]
                    )

                event.accept()

                return

        super().keyPressEvent(event)

    # ---- comment helpers ----

    def add_comment_item(self, comment: Comment) -> None:
        it = CommentItem(comment, self)
        self._scene.addItem(it)
        self._comment_items[comment.id] = it
        self._expand_scene_rect_to_content()

    def remove_comment_item(self, comment_id: str) -> None:
        it = self._comment_items.pop(comment_id, None)

        if it is not None:
            self._scene.removeItem(it)

    def update_comment_item(self, comment_id: str) -> None:
        it = self._comment_items.get(comment_id)

        if it is not None:
            it.prepareGeometryChange()
            it.update()

    def start_edit_comment(self, comment_id: str) -> None:
        """
        Swap a comment item into inline-edit mode by dropping a QPlainTextEdit on top of it via QGraphicsProxyWidget
        """
        it = self._comment_items.get(comment_id)

        if it is None:
            return
        # tear down any existing editor first (don't stack proxies)
        existing = getattr(self, "_comment_editor", None)

        if existing is not None:
            self._end_edit_comment(commit=True)
        # snapshot pre-edit text so the commit can emit (old, new) for history
        original_text = it.comment.text
        editor = QW.QPlainTextEdit()
        editor.setPlainText(it.comment.text)
        editor.setStyleSheet(f"""
            background: {_T.BG_INPUT};
            color: {_T.FG_PRIMARY};
            border: 1px solid {_T.SEL_RING};
            border-radius: 4px;
        """)
        editor.setFrameShape(QW.QFrame.NoFrame)
        editor.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Expanding)
        proxy = QW.QGraphicsProxyWidget()
        proxy.setWidget(editor)
        # position the proxy at the comment's scene origin and size it to cover the same area
        w, h = it._effective_size()
        proxy.setPos(it.scenePos())
        proxy.resize(w, h)
        proxy.setZValue(20)  # above everything
        self._scene.addItem(proxy)
        editor.setFocus()
        editor.selectAll()
        # commit on focus-out or Esc / Ctrl+Enter
        editor.installEventFilter(self)
        self._comment_editor = (proxy, editor, comment_id, original_text)

    def _end_edit_comment(self, *, commit: bool) -> None:
        info = getattr(self, "_comment_editor", None)

        if info is None:
            return

        proxy, editor, cid, original_text = info
        self._comment_editor = None
        text = editor.toPlainText() if commit else None

        try:
            self._scene.removeItem(proxy)

        except Exception:
            pass

        if commit and text is not None:
            it = self._comment_items.get(cid)

            if it is not None:
                it.comment.text = text
                it.prepareGeometryChange()
                it.update()

            self.comment_edited.emit(cid)

            if text != original_text:
                self.comment_text_committed.emit(cid, original_text, text)

    def eventFilter(self, obj, event):
        # inline comment editor commit/cancel handling
        info = getattr(self, "_comment_editor", None)

        if info is not None:
            _proxy, editor, _cid, _orig = info

            if obj is editor:
                t = event.type()

                if t == QC.QEvent.KeyPress:
                    key = event.key()

                    if key == Qt.Key_Escape:
                        self._end_edit_comment(commit=False)

                        return True

                    if key in (Qt.Key_Return, Qt.Key_Enter) and (
                        event.modifiers() & Qt.ControlModifier
                    ):
                        self._end_edit_comment(commit=True)

                        return True

                elif t == QC.QEvent.FocusOut:
                    self._end_edit_comment(commit=True)

                    return False

        return super().eventFilter(obj, event)

    # ---- edge-draw helpers ----

    # ---- duplicate-drag ghost rendering ---------------------------------

    def _spawn_dup_ghosts(self) -> None:
        """
        Create faded silhouettes (clones of the source NodeItems) that follow the cursor while a Ctrl+drag is in...
        """
        self._clear_dup_ghosts()

        for nid in self._dup_drag_node_ids:
            src = self._node_items.get(nid)

            if src is None:
                continue
            ghost_node = copy.copy(src.node)
            ghost = NodeItem(ghost_node, self)
            # ghost is purely visual - exclude from selection/move/hover bookkeeping
            ghost.setFlag(QW.QGraphicsItem.ItemIsMovable, False)
            ghost.setFlag(QW.QGraphicsItem.ItemIsSelectable, False)
            ghost.setAcceptHoverEvents(False)
            ghost.setAcceptDrops(False)
            ghost.setOpacity(0.4)
            ghost.setZValue(src.zValue() + 1000)
            base = QC.QPointF(src.pos())
            ghost.setPos(base)
            self._scene.addItem(ghost)
            self._dup_ghost_items.append((ghost, base))

    def _clear_dup_ghosts(self) -> None:
        """
        Remove every ghost item from the scene and drop our references
        """
        for ghost, _base in self._dup_ghost_items:
            try:
                self._scene.removeItem(ghost)

            except RuntimeError:
                # ghost was already destroyed (rebuild raced us)
                pass

        self._dup_ghost_items = []

    def _node_at(self, view_pos) -> "NodeItem" | None:
        for it in self.items(view_pos):
            cur = it

            while cur is not None:
                if isinstance(cur, NodeItem):
                    return cur

                cur = cur.parentItem() if hasattr(cur, "parentItem") else None

        return None

    def _begin_edge_preview(self, src_item: "NodeItem",
                              end: QC.QPointF) -> None:
        """
        Start the Shift+drag edge-draw preview
        """
        src_item._drag_over = True
        src_item.update()
        self._edge_draw_src_item = src_item
        self._edge_draw_target_item: NodeItem | None = None

        path = QG.QPainterPath()
        # halo underneath - fatter, very translucent ACCENT_HOVER
        halo = QW.QGraphicsPathItem(path)
        halo_pen = QG.QPen(QG.QColor(_T.ACCENT_HOVER), 7.0)
        halo_pen.setCapStyle(Qt.RoundCap)
        halo_pen.setJoinStyle(Qt.RoundJoin)
        halo_color = QG.QColor(_T.ACCENT_HOVER)
        halo_color.setAlpha(70)
        halo_pen.setColor(halo_color)
        halo.setPen(halo_pen)
        halo.setBrush(Qt.NoBrush)
        halo.setZValue(2.0)
        self._scene.addItem(halo)

        # crisp arrow on top - STROKE ONLY
        arrow = QW.QGraphicsPathItem(path)
        arrow_pen = QG.QPen(QG.QColor(_T.ACCENT_HOVER), 2.4)
        arrow_pen.setCapStyle(Qt.RoundCap)
        arrow_pen.setJoinStyle(Qt.RoundJoin)
        arrow.setPen(arrow_pen)
        arrow.setBrush(Qt.NoBrush)
        arrow.setZValue(2.1)
        self._scene.addItem(arrow)

        self._edge_draw_preview = arrow
        self._edge_draw_preview_halo = halo
        self._edge_draw_start = end  # back-compat - refreshed below
        self._update_edge_preview(end)

    def _update_edge_preview(self, end: QC.QPointF) -> None:
        if self._edge_draw_preview is None:
            return

        src_item = getattr(self, "_edge_draw_src_item", None)

        if src_item is None:
            return
        # candidate target under cursor (different node - self-edges are nonsensical)
        view_pt = self.mapFromScene(end)
        new_target = self._node_at(view_pt)

        if new_target is src_item:
            new_target = None

        prev_target = getattr(self, "_edge_draw_target_item", None)

        if new_target is not prev_target:
            if prev_target is not None:
                prev_target._drag_over = False
                prev_target.update()

            if new_target is not None:
                new_target._drag_over = True
                new_target.update()

            self._edge_draw_target_item = new_target

        sr = src_item.body_scene_rect()

        if new_target is not None:
            dr = new_target.body_scene_rect()
            d_anchor, d_outward = EdgeItem._closest_side_anchor(
                dr, sr.center(),
            )
            s_anchor, s_outward = EdgeItem._closest_side_anchor(
                sr, dr.center(),
            )
            tip = d_anchor
            tip_in_dir = QC.QPointF(-d_outward.x(), -d_outward.y())

        else:
            s_anchor, s_outward = EdgeItem._closest_side_anchor(sr, end)
            tip = end
            chord_dx = end.x() - s_anchor.x()
            chord_dy = end.y() - s_anchor.y()
            chord_len = math.hypot(chord_dx, chord_dy)

            if chord_len < 1e-3:
                tip_in_dir = QC.QPointF(s_outward.x(), s_outward.y())

            else:
                tip_in_dir = QC.QPointF(chord_dx / chord_len,
                                      chord_dy / chord_len)

        dist = math.hypot(tip.x() - s_anchor.x(),
                           tip.y() - s_anchor.y())
        offset = max(20.0, min(dist * 0.45, 140.0))
        c1 = QC.QPointF(s_anchor.x() + s_outward.x() * offset,
                     s_anchor.y() + s_outward.y() * offset)
        c2 = QC.QPointF(tip.x() - tip_in_dir.x() * offset,
                     tip.y() - tip_in_dir.y() * offset)
        path = QG.QPainterPath(s_anchor)
        path.cubicTo(c1, c2, tip)
        # V-shaped arrow head - two open strokes from each wing back to the tip
        ang = math.atan2(tip_in_dir.y(), tip_in_dir.x())
        ah = 12.0
        aw = 7.0
        p1 = QC.QPointF(tip.x() - ah * math.cos(ang) + aw * math.sin(ang),
                     tip.y() - ah * math.sin(ang) - aw * math.cos(ang))
        p2 = QC.QPointF(tip.x() - ah * math.cos(ang) - aw * math.sin(ang),
                     tip.y() - ah * math.sin(ang) + aw * math.cos(ang))
        # explicit moveTo's so the V legs don't connect back to the cubic curve
        path.moveTo(tip)
        path.lineTo(p1)
        path.moveTo(tip)
        path.lineTo(p2)
        self._edge_draw_preview.setPath(path)
        halo = getattr(self, "_edge_draw_preview_halo", None)

        if halo is not None:
            halo.setPath(path)

    def _end_edge_preview(self) -> None:
        if self._edge_draw_preview is not None:
            self._scene.removeItem(self._edge_draw_preview)
            self._edge_draw_preview = None

        halo = getattr(self, "_edge_draw_preview_halo", None)

        if halo is not None:
            self._scene.removeItem(halo)
            self._edge_draw_preview_halo = None
        # drop the highlight on whichever endpoints we set it on
        for attr in ("_edge_draw_src_item", "_edge_draw_target_item"):
            it = getattr(self, attr, None)

            if it is not None:
                try:
                    it._drag_over = False
                    it.update()

                except RuntimeError:
                    pass

            setattr(self, attr, None)

    # ---- drag-create comment preview ----

    def _begin_comment_draw_preview(self, origin: QC.QPointF) -> None:
        rect = QC.QRectF(origin, origin)
        item = QW.QGraphicsRectItem(rect)
        pen = QG.QPen(QG.QColor(_T.ACCENT_HOVER), 1.5, Qt.DashLine)
        item.setPen(pen)
        fill = QG.QColor(_T.ACCENT_HOVER)
        fill.setAlpha(40)
        item.setBrush(QG.QBrush(fill))
        # above the dot grid, below comments and nodes
        item.setZValue(-1)
        self._scene.addItem(item)
        self._comment_draw_preview = item

    def _update_comment_draw_preview(self, end: QC.QPointF) -> None:
        if (self._comment_draw_preview is None
                or self._comment_draw_origin is None):
            return

        rect = QC.QRectF(self._comment_draw_origin, end).normalized()
        self._comment_draw_preview.setRect(rect)

    def _end_comment_draw_preview(self) -> None:
        if self._comment_draw_preview is not None:
            self._scene.removeItem(self._comment_draw_preview)
            self._comment_draw_preview = None

    # ---- knife / midpoint-add tool ----

    _KNIFE_CUT_COLOR = "#ff5a5a"
    _KNIFE_ADD_COLOR = _T.ACCENT

    def _begin_knife_preview(self, origin: QC.QPointF) -> None:
        """
        Spawn the line-preview path item that follows the cursor for the duration of the knife / midpoint-add gesture
        """
        path = QG.QPainterPath(origin)
        path.lineTo(origin)
        item = QW.QGraphicsPathItem(path)
        color = QG.QColor(self._KNIFE_ADD_COLOR if self._knife_mode == "midpoint"
                        else self._KNIFE_CUT_COLOR)
        pen = QG.QPen(color, 1.8, Qt.DashLine)
        pen.setCapStyle(Qt.RoundCap)
        item.setPen(pen)
        item.setBrush(Qt.NoBrush)
        # above the dot grid + comments, below the foreground HUD
        item.setZValue(2.5)
        self._scene.addItem(item)
        self._knife_preview = item
        self._knife_hit_edges = set()

    def _update_knife_preview(self, end: QC.QPointF) -> None:
        """
        Redraw the line for the current cursor position and refresh which EdgeItems would be affected on release
        """
        if self._knife_preview is None or self._knife_origin is None:
            return

        path = QG.QPainterPath(self._knife_origin)
        path.lineTo(end)
        self._knife_preview.setPath(path)
        new_hits = {edge for edge, _pt
                    in self._knife_compute_intersections(
                        self._knife_origin, end,
                    )}

        for edge in self._knife_hit_edges - new_hits:
            try:
                edge._hover = False
                edge.update()

            except RuntimeError:
                pass

        for edge in new_hits - self._knife_hit_edges:
            try:
                edge._hover = True
                edge.update()

            except RuntimeError:
                pass

        self._knife_hit_edges = new_hits

    def _end_knife_preview(self) -> None:
        if self._knife_preview is not None:
            self._scene.removeItem(self._knife_preview)
            self._knife_preview = None
        # drop the live highlight on whatever edges we lit up
        for edge in self._knife_hit_edges:
            try:
                edge._hover = False
                edge.update()

            except RuntimeError:
                pass

        self._knife_hit_edges = set()

    @staticmethod
    def _segment_intersect(p1: QC.QPointF, p2: QC.QPointF,
                            p3: QC.QPointF, p4: QC.QPointF) -> QC.QPointF | None:
        """
        Return the intersection of segments (p1, p2) and (p3, p4), or None if they don't cross
        """
        x1, y1 = p1.x(), p1.y()
        x2, y2 = p2.x(), p2.y()
        x3, y3 = p3.x(), p3.y()
        x4, y4 = p4.x(), p4.y()
        den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)

        if abs(den) < 1e-9:
            return None

        t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
        u = -((x1 - x2) * (y1 - y3) - (y1 - y2) * (x1 - x3)) / den

        if 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0:
            return QC.QPointF(x1 + t * (x2 - x1),
                            y1 + t * (y2 - y1))

        return None

    def _knife_compute_intersections(self, cut_a: QC.QPointF, cut_b: QC.QPointF
                                       ) -> list[tuple["EdgeItem", QC.QPointF]]:
        """
        Walk every edge's bezier path as a polyline (sampled every few percent) and return ``(edge,...
        """
        results: list[tuple[EdgeItem, QC.QPointF]] = []
        n_samples = 80

        for edge in self._edge_items:
            try:
                p = edge.path()

            except RuntimeError:
                continue

            if p.isEmpty():
                continue

            prev = p.pointAtPercent(0.0)
            ip: QC.QPointF | None = None

            for i in range(1, n_samples + 1):
                cur = p.pointAtPercent(i / n_samples)
                hit = self._segment_intersect(prev, cur, cut_a, cut_b)

                if hit is not None:
                    ip = hit
                    break

                prev = cur

            if ip is not None:
                results.append((edge, ip))

        return results

    def _knife_apply_midpoints(self, hits: list[tuple["EdgeItem", QC.QPointF]]
                                  ) -> None:
        """
        Drop a waypoint at each ``intersection_point`` along its respective edge
        """
        if not hits:
            return
        # bracket so undo collapses the multi-edge add into one entry

        if len(hits) > 1:
            self.batch_move_started.emit(
                f"add waypoint to {len(hits)} edges"
            )

        try:
            for edge, point in hits:
                key = edge.waypoint_key()
                store = self.project.edge_waypoints
                old_list = [list(p) for p in store.get(key, [])]
                current = [list(p) for p in old_list]
                insert_at = self._best_waypoint_insert_index(
                    edge, point, current,
                )
                current.insert(insert_at,
                                [float(point.x()), float(point.y())])
                self._apply_waypoints(key, current)
                self.waypoints_committed.emit(key, old_list, current)

        finally:
            if len(hits) > 1:
                self.batch_move_finished.emit()

    # ---- context menu ----

    def contextMenuEvent(self, event: QG.QContextMenuEvent) -> None:
        node_item = self._node_at(event.pos())
        scene_pos = self.mapToScene(event.pos())
        selected_ids = [
            it.node.id for it in self._scene.selectedItems()
            if isinstance(it, NodeItem)
        ]

        # edge under cursor - offer "remove dependency" without click+Delete first
        edge_item = None
        comment_item = None

        if node_item is None:
            for it in self.items(event.pos()):
                if isinstance(it, EdgeItem):
                    edge_item = it
                    break

                if isinstance(it, CommentItem) and comment_item is None:
                    comment_item = it

        menu = QW.QMenu(self)

        if node_item is None and edge_item is not None:
            a_rm = menu.addAction(_icon("delete"), "Remove this dependency")
            a_rm.triggered.connect(
                lambda _c=False, e=edge_item:
                    self.request_remove_dependency.emit(
                        e.dst.node.id, e.src.node.id
                    )
            )

        elif node_item is None and comment_item is not None:
            self._populate_comment_menu(menu, comment_item)

        elif node_item is None:
            self._populate_blank_menu(menu, scene_pos)

        elif (node_item.node.id in selected_ids
              and len(selected_ids) > 1):
            # right-clicked one of N selected - show batch menu over the selection
            self._populate_multi_menu(menu, selected_ids)

        else:
            self._populate_node_menu(menu, node_item.node)

        menu.exec(event.globalPos())

    def _populate_comment_menu(self, menu: QW.QMenu, comment_item: "CommentItem") -> None:
        """
        Right-click menu for free-floating comment nodes - currently just edit & delete
        """
        selected_comment_ids = [
            it.comment.id for it in self._scene.selectedItems()
            if isinstance(it, CommentItem)
        ]
        cid = comment_item.comment.id
        a_edit = menu.addAction(_icon("editor"), "Edit comment")
        a_edit.triggered.connect(
            lambda _c=False, i=cid: self.start_edit_comment(i)
        )
        menu.addSeparator()

        if cid in selected_comment_ids and len(selected_comment_ids) > 1:
            n = len(selected_comment_ids)
            a_del = menu.addAction(_icon("delete"), f"Delete {n} comments")
            ids_to_delete = list(selected_comment_ids)

        else:
            a_del = menu.addAction(_icon("delete"), "Delete comment")
            ids_to_delete = [cid]

        a_del.setShortcut("Del")
        a_del.triggered.connect(
            lambda _c=False, items=ids_to_delete:
                self.comments_delete_requested.emit(items)
        )

    def _populate_blank_menu(self, menu: QW.QMenu, scene_pos: QC.QPointF) -> None:
        a_new = menu.addAction(_icon("new"), "Add build node here...")
        a_new.triggered.connect(
            lambda _checked=False, p=scene_pos:
                self.request_create_node_at.emit(p, NodeKind.BUILD)
        )
        a_new_s = menu.addAction(
            _icon("new_script"), "Add script node here..."
        )
        a_new_s.triggered.connect(
            lambda _c=False, p=scene_pos:
                self.request_create_node_at.emit(p, NodeKind.SCRIPT)
        )
        a_new_g = menu.addAction(
            _icon("new_group"), "Add group resource node here..."
        )
        a_new_g.triggered.connect(
            lambda _c=False, p=scene_pos:
                self.request_create_node_at.emit(p, NodeKind.GROUP_OUTPUT)
        )
        a_paste = menu.addAction(_icon("paste"), "Paste node(s) here")
        a_paste.setShortcut("Ctrl+V")
        # greyed when clipboard empty - otherwise the action looks usable and no-ops
        a_paste.setEnabled(self._has_clipboard_content)
        a_paste.triggered.connect(
            lambda _c=False, p=scene_pos: self.request_paste_nodes.emit(p)
        )
        a_paste_as = menu.addAction(
            _icon("paste_group"), "Paste node(s) as group here",
        )
        a_paste_as.setShortcut("Ctrl+Shift+V")
        a_paste_as.setEnabled(self._has_clipboard_content)
        a_paste_as.triggered.connect(
            lambda _c=False, p=scene_pos:
                self.request_paste_as_group.emit(p)
        )
        menu.addSeparator()
        a_cmt = menu.addAction(_icon("comment_small"), "Add comment here")
        a_cmt.triggered.connect(
            lambda _c=False, p=scene_pos:
                self.request_create_comment_at.emit(p, False)
        )
        a_zone = menu.addAction(_icon("comment"), "Add comment zone here")
        a_zone.triggered.connect(
            lambda _c=False, p=scene_pos:
                self.request_create_comment_at.emit(p, True)
        )
        menu.addSeparator()
        a_fit = menu.addAction(_icon("fit"), "Fit graph")
        a_fit.triggered.connect(self.fit_all)
        a_layout = menu.addAction(_icon("layout"), "Auto-layout")
        a_layout.triggered.connect(
            lambda _c=False: self.request_auto_layout.emit()
        )

    def _populate_node_menu(self, menu: QW.QMenu, node: Node) -> None:
        nid = node.id
        is_group_resource = node.kind == NodeKind.GROUP_OUTPUT
        is_script_node = node.kind == NodeKind.SCRIPT
        active = is_active(node)
        has_test = bool(node.test_set and node.test_set in self.project.test_sets)
        ran = is_ran(node)
        # script nodes need a non-empty body; build nodes need a CommandSet

        if is_script_node:
            has_build = bool((node.script or "").strip())

        else:
            has_build = bool(node.command_set)
        self_disabled = (not is_group_resource
                          and bool(getattr(node, "disabled", False)))
        ancestor_disabled = False

        if not is_group_resource and not self_disabled:
            seen: set[str] = set()
            stack = list(getattr(node, "parent_ids", []) or [])

            while stack:
                pid = stack.pop()

                if pid in seen:
                    continue

                seen.add(pid)
                p = self.project.nodes.get(pid)

                if p is None:
                    continue

                if getattr(p, "disabled", False):
                    ancestor_disabled = True
                    break

                stack.extend(getattr(p, "parent_ids", []) or [])

        disabled_blocked = self_disabled or ancestor_disabled

        # group-resource nodes have no run state - they're a file-id sink for the group

        if not is_group_resource:
            a_run = menu.addAction(_icon("run"), "Run")
            a_run.setEnabled(not active and has_build and not disabled_blocked)

            if disabled_blocked:
                a_run.setToolTip(
                    "Disabled - enable this node (or its ancestor) to run."
                    if self_disabled else
                    "Blocked - a disabled ancestor stops this node from running."
                )

            a_run.triggered.connect(
                lambda _c=False, i=nid: self.request_run_node.emit(i)
            )

            if not is_script_node:
                a_test = menu.addAction(_icon("test"), "Run test only")
                a_test.setEnabled(
                    not active and ran and has_test and not disabled_blocked
                )
                a_test.triggered.connect(
                    lambda _c=False, i=nid: self.request_test_node.emit(i)
                )

        m_run = menu.addMenu(_icon("run_all"), "Run with parents...")

        if not is_group_resource:
            a_run_unran = m_run.addAction(
                _icon("run_unran"), "Run unran parents, then this"
            )
            a_run_unran.setEnabled(
                not active and has_build and not disabled_blocked
            )
            a_run_unran.triggered.connect(
                lambda _c=False, i=nid:
                    self.request_run_with_parents.emit(i, False)
            )
            a_run_all = m_run.addAction(
                _icon("run_all"), "Re-run all parents (force), then this"
            )
            a_run_all.setEnabled(
                not active and has_build and not disabled_blocked
            )
            a_run_all.triggered.connect(
                lambda _c=False, i=nid:
                    self.request_run_with_parents.emit(i, True)
            )
            m_run.addSeparator()

        a_parents_only = m_run.addAction(
            _icon("dependencies"), "Run all parents (not this node)"
        )
        a_parents_only.setEnabled(not active and not disabled_blocked)
        a_parents_only.triggered.connect(
            lambda _c=False, i=nid:
                self.request_run_parents_only.emit(i)
        )

        if is_group_resource and node.label:
            a_group_par = m_run.addAction(
                _icon("groups"),
                f"Run every group resource's parents (group '{node.label}')"
            )
            a_group_par.setEnabled(not active)
            a_group_par.triggered.connect(
                lambda _c=False, i=nid:
                    self.request_run_group_parents.emit(i)
            )

        # group resources never go active - no Cancel needed

        if not is_group_resource:
            a_cancel = menu.addAction(_icon("cancel"), "Cancel")
            a_cancel.setEnabled(active)
            a_cancel.triggered.connect(
                lambda _c=False, i=nid: self.request_cancel_node.emit(i)
            )
            a_reset = menu.addAction(_icon("reset"), "Reset (clear generated files)")
            a_reset.setEnabled(not active)
            a_reset.triggered.connect(
                lambda _c=False, i=nid: self.request_reset_node.emit(i)
            )
            label = "Enable" if self_disabled else "Disable"
            icon_name = "enable" if self_disabled else "disable"
            a_disable = menu.addAction(_icon(icon_name), label)
            a_disable.setEnabled(not active)

            if active:
                a_disable.setToolTip(
                    "Cancel the running node before changing its "
                    "enabled state."
                )

            a_disable.triggered.connect(
                lambda _c=False, i=nid:
                    self.request_toggle_disabled.emit(i)
            )


        if not is_group_resource:
            menu.addSeparator()

            if is_script_node:
                # script-only entry: pop the body out into a full editor window
                a_pop = menu.addAction(
                    _icon("popout"), "Edit script in larger editor..."
                )
                a_pop.setShortcut("Ctrl+E")
                a_pop.triggered.connect(
                    lambda _c=False, i=nid: self.request_popout_script.emit(i)
                )
                a_out = menu.addAction(
                    _icon("console"), "View script output..."
                )
                out_path = (self.project.node_dir(node)
                             / Project.SCRIPT_OUTPUT_FILE_NAME)
                has_output = False

                try:
                    has_output = (out_path.is_file()
                                   and out_path.stat().st_size > 0)

                except OSError:
                    has_output = False

                a_out.setEnabled(has_output)
                a_out.triggered.connect(
                    lambda _c=False, i=nid:
                        self.request_view_script_output.emit(i)
                )

            a_open = menu.addAction(_icon("open_folder"), "Open folder")
            a_open.triggered.connect(
                lambda _c=False, i=nid: self.request_open_folder.emit(i)
            )
            a_addf = menu.addAction(_icon("add_file"), "Add files...")
            a_addf.triggered.connect(
                lambda _c=False, i=nid: self.request_add_files_to.emit(i)
            )
            a_tm = menu.addAction(_icon("time_machine"), "Time machine...")
            a_tm.setEnabled(not active)
            a_tm.triggered.connect(
                lambda _c=False, i=nid: self.request_time_machine.emit(i)
            )
            # script-output toggle - only meaningful for script-kind nodes

            if is_script_node:
                currently_showing_out = bool(
                    getattr(node, "show_script_output", True)
                )
                a_script_out = menu.addAction(
                    _icon("no_console" if currently_showing_out else "console"),
                    "Hide script output"
                    if currently_showing_out else
                    "Show script output"
                )
                a_script_out.triggered.connect(
                    lambda _c=False, i=nid:
                        self.request_toggle_script_output.emit(i)
                )
            currently_showing = bool(
                getattr(node, "show_generated_preview", False)
            )
            a_preview = menu.addAction(
                _icon("no_file" if currently_showing else "generated"),
                "Hide output files preview"
                if currently_showing else
                "Show output files preview"
            )
            a_preview.triggered.connect(
                lambda _c=False, i=nid:
                    self.request_toggle_generated_preview.emit(i)
            )

            menu.addSeparator()

            # kind conversion - Build <-> Script

            if is_script_node:
                a_conv = menu.addAction(
                    _icon("node_dna"), "Convert to build node..."
                )
                a_conv.setEnabled(not active)
                a_conv.triggered.connect(
                    lambda _c=False, i=nid:
                        self.request_convert_to_build.emit(i)
                )

            else:
                a_conv = menu.addAction(
                    _icon("script_dna"), "Convert to script node..."
                )
                a_conv.setEnabled(not active)
                a_conv.triggered.connect(
                    lambda _c=False, i=nid:
                        self.request_convert_to_script.emit(i)
                )


            if not is_script_node:
                # build set submenu
                m_build = menu.addMenu(_icon("build_sets"), "Build set")
                a_edit = m_build.addAction(_icon("editor"), "Edit current build set...")
                a_edit.setEnabled(bool(node.command_set))
                a_edit.triggered.connect(
                    lambda _c=False, i=nid: self.request_edit_build_set.emit(i)
                )
                # search action - opens the fuzzy QuickPickerDialog
                a_search_cs = m_build.addAction(_icon("search"), "Search...")
                a_search_cs.triggered.connect(
                    lambda _c=False, i=nid: self.request_pick_build_set.emit(i)
                )
                m_build.addSeparator()
                sorted_cmds = sorted(self.project.command_sets.values(),
                                     key=lambda c: c.name.lower())
                a_clear_cs = m_build.addAction("(none)")
                a_clear_cs.setCheckable(True)
                a_clear_cs.setChecked(not node.command_set)
                a_clear_cs.triggered.connect(
                    lambda _c=False, i=nid: self.request_set_build_set.emit(i, "")
                )

                for cs in sorted_cmds:
                    a = m_build.addAction(cs.name)
                    a.setCheckable(True)
                    a.setChecked(cs.id == node.command_set)
                    a.triggered.connect(
                        lambda _c=False, i=nid, cid=cs.id: self.request_set_build_set.emit(i, cid)
                    )

                m_build.addSeparator()
                a_new_cs = m_build.addAction(_icon("add"), "Add new...")
                a_new_cs.triggered.connect(
                    lambda _c=False, i=nid: self.request_new_build_set.emit(i)
                )

                # test set submenu - same shape as build set
                m_test = menu.addMenu(_icon("test_sets"), "Test set")
                a_edit_t = m_test.addAction(_icon("editor"), "Edit current test set...")
                a_edit_t.setEnabled(bool(node.test_set))
                a_edit_t.triggered.connect(
                    lambda _c=False, i=nid: self.request_edit_test_set.emit(i)
                )
                a_search_ts = m_test.addAction(_icon("search"), "Search...")
                a_search_ts.triggered.connect(
                    lambda _c=False, i=nid: self.request_pick_test_set.emit(i)
                )
                m_test.addSeparator()
                sorted_tests = sorted(self.project.test_sets.values(),
                                      key=lambda c: c.name.lower())
                a_clear_ts = m_test.addAction("(none)")
                a_clear_ts.setCheckable(True)
                a_clear_ts.setChecked(not node.test_set)
                a_clear_ts.triggered.connect(
                    lambda _c=False, i=nid: self.request_set_test_set.emit(i, "")
                )

                for cs in sorted_tests:
                    a = m_test.addAction(cs.name)
                    a.setCheckable(True)
                    a.setChecked(cs.id == node.test_set)
                    a.triggered.connect(
                        lambda _c=False, i=nid, cid=cs.id: self.request_set_test_set.emit(i, cid)
                    )

                m_test.addSeparator()
                a_new_ts = m_test.addAction(_icon("add"), "Add new...")
                a_new_ts.triggered.connect(
                    lambda _c=False, i=nid: self.request_new_test_set.emit(i)
                )

        # group-resource nodes can't be ungrouped - they switch between existing groups
        m_label = menu.addMenu(_icon("groups"), "Group")

        if not is_group_resource:
            a_clear_lbl = m_label.addAction("(no group)")
            a_clear_lbl.setCheckable(True)
            a_clear_lbl.setChecked(not node.label)
            a_clear_lbl.triggered.connect(
                lambda _c=False, i=nid: self.request_set_label.emit(i, "")
            )

        if self.project.labels:
            if not is_group_resource:
                m_label.addSeparator()
            menu_entries = sorted(
                self.project.labels.keys(),
                key=lambda k: self.project.label_display_name(k).lower(),
            )

            for lbl in menu_entries:
                m_label.addAction(_make_group_menu_action(
                    m_label,
                    self.project.label_color(lbl),
                    self.project.label_display_name(lbl),
                    lbl == node.label,
                    (lambda i=nid, l=lbl:
                        self.request_set_label.emit(i, l)),
                ))
        m_label.addSeparator()
        a_new_lbl = m_label.addAction(_icon("add"), "Add new...")
        a_new_lbl.triggered.connect(
            lambda _c=False, i=nid:
                self.request_new_label_for_nodes.emit([i])
        )

        # dependencies submenu - add and remove parents
        m_dep = menu.addMenu(_icon("dependencies"), "Dependencies")
        m_add = m_dep.addMenu(_icon("add"), "Add parent")
        candidates = [
            # path so two same-named nodes across groups stay distinguishable in the menu
            (n.path, n.id)
            for n in self.project.nodes.values()
            if n.id != nid and n.id not in node.parent_ids
        ]
        candidates.sort(key=lambda t: t[0].lower())

        if not candidates:
            empty = m_add.addAction("(no candidates)")
            empty.setEnabled(False)

        else:
            for name, pid in candidates:
                a = m_add.addAction(name)
                a.triggered.connect(
                    lambda _c=False, child=nid, parent=pid:
                        self.request_add_dependency.emit(child, parent)
                )

        m_rm = m_dep.addMenu(_icon("remove"), "Remove parent")

        if not node.parent_ids:
            empty = m_rm.addAction("(no parents)")
            empty.setEnabled(False)

        else:
            for pid in node.parent_ids:
                p = self.project.nodes.get(pid)
                name = p.name if p else f"<missing {pid}>"
                a = m_rm.addAction(name)
                a.triggered.connect(
                    lambda _c=False, child=nid, parent=pid:
                        self.request_remove_dependency.emit(child, parent)
                )

        m_dep.addSeparator()
        hint = m_dep.addAction("Tip: Shift-drag from a node to another to draw")
        hint.setEnabled(False)

        menu.addSeparator()
        a_rename = menu.addAction(_icon("text_edit"), "Rename...")
        a_rename.setShortcut(QG.QKeySequence(Qt.Key_F2))
        a_rename.triggered.connect(
            lambda _c=False, i=nid: self.request_rename_node.emit(i)
        )
        a_del = menu.addAction(_icon("delete"), "Delete node...")
        a_del.triggered.connect(
            lambda _c=False, i=nid: self.request_delete_node.emit(i)
        )

    def _populate_multi_menu(self, menu: QW.QMenu, ids: list[str]) -> None:
        """
        Right-click menu for a multi-node selection
        """
        nodes = [self.project.nodes[i] for i in ids if i in self.project.nodes]

        if not nodes:
            return

        n_count = len(nodes)

        any_active = any(is_active(n) for n in nodes)
        any_runnable = any(
            n.command_set and not getattr(n, "disabled", False)
            for n in nodes
        )
        any_testable = any(
            (n.test_set and n.test_set in self.project.test_sets
             and is_ran(n)
             and not getattr(n, "disabled", False))
            for n in nodes
        )

        a_run = menu.addAction(_icon("run"), f"Run all ({n_count})")
        a_run.setEnabled(any_runnable and not any_active)
        a_run.triggered.connect(
            lambda _c=False, items=list(ids):
                self.request_run_nodes.emit(items)
        )
        a_test = menu.addAction(_icon("test"), f"Run test on all ({n_count})")
        a_test.setEnabled(any_testable and not any_active)
        a_test.triggered.connect(
            lambda _c=False, items=list(ids): self.request_test_nodes.emit(items)
        )
        a_cancel = menu.addAction(_icon("cancel"), f"Cancel all ({n_count})")
        a_cancel.setEnabled(any_active)
        a_cancel.triggered.connect(
            lambda _c=False, items=list(ids): [self.request_cancel_node.emit(i) for i in items]
        )
        a_reset = menu.addAction(_icon("reset"), f"Reset all ({n_count})...")
        a_reset.setEnabled(not any_active)
        a_reset.triggered.connect(
            lambda _c=False, items=list(ids): self.request_reset_nodes.emit(items)
        )
        # bulk enable/disable
        any_enabled = any(
            not getattr(n, "disabled", False)
            for n in nodes
            if n.kind != NodeKind.GROUP_OUTPUT
        )
        target_disabled = any_enabled  # if any is enabled, disable all
        label = (f"Disable all ({n_count})" if target_disabled
                  else f"Enable all ({n_count})")
        icon_name = "disable" if target_disabled else "enable"
        a_toggle_dis = menu.addAction(_icon(icon_name), label)
        a_toggle_dis.setEnabled(not any_active)
        a_toggle_dis.triggered.connect(
            lambda _c=False, items=list(ids), state=target_disabled:
                self.request_set_disabled_many.emit(items, state)
        )

        menu.addSeparator()

        any_preview = any(
            getattr(n, "show_generated_preview", False) for n in nodes
        )
        a_preview = menu.addAction(
            _icon("no_file" if any_preview else "generated"),
            f"Hide output previews ({n_count})" if any_preview
            else f"Show output previews ({n_count})"
        )
        a_preview.triggered.connect(
            lambda _c=False, items=list(ids):
                [self.request_toggle_generated_preview.emit(i) for i in items]
        )

        a_tm = menu.addAction(
            _icon("time_machine"), "Time machine... (single node only)"
        )
        a_tm.setEnabled(False)

        menu.addSeparator()

        def common(attr: str):
            vals = {getattr(n, attr) or "" for n in nodes}

            return next(iter(vals)) if len(vals) == 1 else None

        # build set (apply to all)
        m_build = menu.addMenu(_icon("build_sets"), "Build set (apply to all)")
        common_cs = common("command_set")
        a_clear = m_build.addAction("(none)")
        a_clear.setCheckable(True)
        a_clear.setChecked(common_cs == "")
        a_clear.triggered.connect(
            lambda _c=False, items=list(ids):
                [self.request_set_build_set.emit(i, "") for i in items]
        )

        for cs in sorted(self.project.command_sets.values(),
                         key=lambda c: c.name.lower()):
            a = m_build.addAction(cs.name)
            a.setCheckable(True)
            a.setChecked(common_cs == cs.id)
            a.triggered.connect(
                lambda _c=False, items=list(ids), cid=cs.id:
                    [self.request_set_build_set.emit(i, cid) for i in items]
            )

        # test set (apply to all)
        m_test = menu.addMenu(_icon("test_sets"), "Test set (apply to all)")
        common_ts = common("test_set")
        a_clear_t = m_test.addAction("(none)")
        a_clear_t.setCheckable(True)
        a_clear_t.setChecked(common_ts == "")
        a_clear_t.triggered.connect(
            lambda _c=False, items=list(ids):
                [self.request_set_test_set.emit(i, "") for i in items]
        )

        for cs in sorted(self.project.test_sets.values(),
                         key=lambda c: c.name.lower()):
            a = m_test.addAction(cs.name)
            a.setCheckable(True)
            a.setChecked(common_ts == cs.id)
            a.triggered.connect(
                lambda _c=False, items=list(ids), cid=cs.id:
                    [self.request_set_test_set.emit(i, cid) for i in items]
            )

        # group (apply to all)
        m_label = menu.addMenu(_icon("groups"), "Group (apply to all)")
        common_lbl = common("label")
        a_clear_l = m_label.addAction("(no group)")
        a_clear_l.setCheckable(True)
        a_clear_l.setChecked(common_lbl == "")
        a_clear_l.triggered.connect(
            lambda _c=False, items=list(ids):
                [self.request_set_label.emit(i, "") for i in items]
        )

        if self.project.labels:
            m_label.addSeparator()
            menu_entries = sorted(
                self.project.labels.keys(),
                key=lambda k: self.project.label_display_name(k).lower(),
            )

            for lbl in menu_entries:
                m_label.addAction(_make_group_menu_action(
                    m_label,
                    self.project.label_color(lbl),
                    self.project.label_display_name(lbl),
                    common_lbl == lbl,
                    (lambda items=list(ids), l=lbl:
                        [self.request_set_label.emit(i, l) for i in items]),
                ))
        m_label.addSeparator()
        a_new_lbl = m_label.addAction(_icon("add"), "Add new...")
        a_new_lbl.triggered.connect(
            lambda _c=False, items=list(ids):
                self.request_new_label_for_nodes.emit(items)
        )

        # only "add common parent" makes sense - per-node parent removal needs separate UI
        m_dep = menu.addMenu(_icon("dependencies"), "Dependencies")
        m_add = m_dep.addMenu(_icon("add"), "Add parent (to all)")
        selected_set = set(ids)
        candidates = [
            (n.path, n.id) for n in self.project.nodes.values()
            if n.id not in selected_set
        ]
        candidates.sort(key=lambda t: t[0].lower())

        if not candidates:
            empty = m_add.addAction("(no candidates)")
            empty.setEnabled(False)

        else:
            for name, pid in candidates:
                a = m_add.addAction(name)
                a.triggered.connect(
                    lambda _c=False, items=list(ids), parent=pid:
                        [self.request_add_dependency.emit(i, parent) for i in items]
                )

        menu.addSeparator()

        a_rename = menu.addAction(
            _icon("editor"), f"Bulk rename ({n_count})..."
        )
        a_rename.setEnabled(not any_active)
        a_rename.triggered.connect(
            lambda _c=False, items=list(ids):
                self.request_bulk_rename.emit(items)
        )

        a_del = menu.addAction(_icon("delete"), f"Delete all ({n_count})...")
        a_del.triggered.connect(
            lambda _c=False, items=list(ids): self.request_delete_nodes.emit(items)
        )

    # --- drag & drop on canvas (empty area) ---
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        # walk up to find a NodeItem ancestor
        node_item = None
        cur = item

        while cur is not None:
            if isinstance(cur, NodeItem):
                node_item = cur
                break

            cur = cur.parentItem() if hasattr(cur, "parentItem") else None

        if node_item is not None:
            super().dropEvent(event)

            return

        urls = event.mimeData().urls()
        files = [u.toLocalFile() for u in urls if u.toLocalFile()]
        files = [f for f in files if Path(f).exists() and Path(f).is_file()]

        if files:
            self.files_dropped_on_empty.emit(files)
            event.acceptProposedAction()

    def render_thumbnail(self, width: int, height: int,
                          *, from_viewport: bool = False) -> QG.QPixmap | None:
        """
        Off-screen render of the graph into a ``width x height`` QPixmap. ``from_viewport=True`` snapshots exactly...
        """
        # pick the source rectangle in scene coordinates
        rect: QC.QRectF

        if from_viewport:
            # the viewport in scene coordinates - the user's current pan / zoom window
            vp = self.viewport().rect()
            tl = self.mapToScene(vp.topLeft())
            br = self.mapToScene(vp.bottomRight())
            rect = QC.QRectF(tl, br).normalized()

        else:
            rect = QC.QRectF()

            for it in self._node_items.values():
                r = it.sceneBoundingRect()
                rect = r if rect.isNull() else rect.united(r)

            for it in self._comment_items.values():
                r = it.sceneBoundingRect()
                rect = r if rect.isNull() else rect.united(r)

            if rect.isNull() or rect.width() <= 0 or rect.height() <= 0:
                return None

            rect.adjust(-40, -40, 40, 40)

        if rect.width() <= 0 or rect.height() <= 0:
            return None
        # pad the source rect to match the target aspect ratio
        target_aspect = float(width) / float(height) if height else 1.0
        src_aspect = rect.width() / rect.height()

        if src_aspect < target_aspect:
            new_w = rect.height() * target_aspect
            cx = rect.center().x()
            rect.setLeft(cx - new_w / 2.0)
            rect.setRight(cx + new_w / 2.0)

        elif src_aspect > target_aspect:
            new_h = rect.width() / target_aspect
            cy = rect.center().y()
            rect.setTop(cy - new_h / 2.0)
            rect.setBottom(cy + new_h / 2.0)

        pm = QG.QPixmap(int(width), int(height))
        pm.fill(QG.QColor(_T.BG_CANVAS))
        painter = QG.QPainter(pm)

        try:
            painter.setRenderHint(QG.QPainter.Antialiasing, True)
            painter.setRenderHint(QG.QPainter.SmoothPixmapTransform, True)
            # render SCENE (not view) - captures full detail and skips HUD/selection ring
            target = QC.QRectF(0, 0, float(width), float(height))
            self._scene.render(painter, target, rect, Qt.IgnoreAspectRatio)

        finally:
            painter.end()

        return pm

    def capture_view_state(self) -> tuple[float, float, float]:
        """
        Snapshot the current viewport (scene-space center + zoom) so MainWindow can persist it to project.json
        """
        center = self.mapToScene(self.viewport().rect().center())

        return float(center.x()), float(center.y()), float(self.transform().m11())

    def apply_view_state(self, center_x: float, center_y: float,
                          zoom: float) -> None:
        """
        Restore a previously-captured viewport
        """
        z = max(0.1, min(4.0, float(zoom) if zoom > 0 else 1.0))
        cur = self.transform().m11()

        if cur != z and cur > 0:
            self.scale(z / cur, z / cur)

        self.centerOn(QC.QPointF(float(center_x), float(center_y)))
        self._apply_item_cache_modes()

    def fit_all(self) -> None:
        if not self._node_items:
            self.resetTransform()
            self.centerOn(0, 0)
            self._apply_item_cache_modes()

            return

        rect = QC.QRectF()

        for it in self._node_items.values():
            r = it.sceneBoundingRect()

            if rect.isNull():
                rect = r

            else:
                rect = rect.united(r)

        rect.adjust(-50, -50, 50, 50)
        self.fitInView(rect, Qt.KeepAspectRatio)
        self._apply_item_cache_modes()

    def auto_layout(self) -> None:
        depth: dict[str, int] = {}

        def compute_depth(nid: str, stack: set[str]) -> int:
            if nid in depth:
                return depth[nid]

            if nid in stack:
                return 0

            n = self.project.nodes.get(nid)

            if not n or not n.parent_ids:
                depth[nid] = 0

                return 0

            stack.add(nid)
            valid_parents = [p for p in n.parent_ids if p in self.project.nodes]
            d = 1 + max(compute_depth(p, stack) for p in valid_parents) if valid_parents else 0
            stack.discard(nid)
            depth[nid] = d

            return d

        for nid in self.project.nodes:
            compute_depth(nid, set())

        cols: dict[int, list[str]] = {}

        for nid, d in depth.items():
            cols.setdefault(d, []).append(nid)

        col_w = NODE_W + 80
        row_h = NODE_H + 40

        for d, nids in sorted(cols.items()):
            nids.sort(key=lambda i: self.project.nodes[i].name)

            for i, nid in enumerate(nids):
                node = self.project.nodes[nid]
                node.x = d * col_w
                node.y = i * row_h - (len(nids) - 1) * row_h / 2
                item = self._node_items.get(nid)

                if item:
                    item.setPos(node.x, node.y)

        for e in self._edge_items:
            e.update_path()

        self._expand_scene_rect_to_content()
        self.fit_all()
        self.structure_changed.emit()


class MiniMap(QW.QGraphicsView):
    """
    Bottom-right overlay showing the whole graph at a glance
    """

    PADDING = 60.0
    ZOOM_STEP = 0.15

    def __init__(self, canvas: GraphCanvas, parent: QW.QWidget | None = None):
        super().__init__(parent)
        self._canvas = canvas
        self.setScene(canvas.scene())
        self.setRenderHint(QG.QPainter.Antialiasing, True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setInteractive(False)
        self.setFrameShape(QW.QFrame.Box)
        self.setStyleSheet(f"""
            background: {_T.BG_PANEL};
            border: 1px solid {_T.BORDER};
            border-radius: 6px;
        """)
        self.setFixedSize(220, 160)
        self._zoom = 0.0  # 0 = full content, 1 = canvas viewport size
        self._timer = QC.QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(250)

    # --------------------------------------------------------- geometry

    def _content_rect(self) -> QC.QRectF:
        rect = QC.QRectF()

        for it in self.scene().items():
            if isinstance(it, NodeItem):
                r = it.sceneBoundingRect()
                rect = r if rect.isNull() else rect.united(r)

        if rect.isNull():
            return QC.QRectF(-200, -200, 400, 400)

        rect.adjust(-self.PADDING, -self.PADDING,
                     self.PADDING, self.PADDING)

        return rect

    def _canvas_view_rect(self) -> QC.QRectF:
        return self._canvas.mapToScene(
            self._canvas.viewport().rect()
        ).boundingRect()

    def _target_rect(self) -> QC.QRectF:
        """
        The scene rectangle the minimap should frame, given the current zoom level and canvas viewport position
        """
        content = self._content_rect()
        view = self._canvas_view_rect()
        z = max(0.0, min(1.0, self._zoom))
        w = (1.0 - z) * content.width() + z * view.width()
        h = (1.0 - z) * content.height() + z * view.height()
        cx = (1.0 - z) * content.center().x() + z * view.center().x()
        cy = (1.0 - z) * content.center().y() + z * view.center().y()
        target = QC.QRectF(cx - w / 2, cy - h / 2, w, h)
        # clamp to content so panning hits the wall instead of marching off into empty scene space

        if target.width() < content.width():
            if target.left() < content.left():
                target.moveLeft(content.left())

            if target.right() > content.right():
                target.moveRight(content.right())

        if target.height() < content.height():
            if target.top() < content.top():
                target.moveTop(content.top())

            if target.bottom() > content.bottom():
                target.moveBottom(content.bottom())

        return target

    def _refresh(self) -> None:
        items = [it for it in self.scene().items() if isinstance(it, NodeItem)]

        if not items:
            return

        self.fitInView(self._target_rect(), Qt.KeepAspectRatio)

    def drawForeground(self, painter: QG.QPainter, rect: QC.QRectF) -> None:
        view_rect_scene = self._canvas_view_rect()
        painter.setPen(QG.QPen(QG.QColor(_T.ACCENT), 0))
        c = QG.QColor(_T.ACCENT)
        c.setAlpha(40)
        painter.setBrush(QG.QBrush(c))
        painter.drawRect(view_rect_scene)

    # ------------------------------------------------------------- input

    def wheelEvent(self, event) -> None:
        # mouse wheel zooms the minimap independently of the main canvas
        delta = event.angleDelta().y()

        if delta == 0:
            return

        step = self.ZOOM_STEP if delta > 0 else -self.ZOOM_STEP
        self._zoom = max(0.0, min(1.0, self._zoom + step))
        self._refresh()
        event.accept()

    def mousePressEvent(self, event: QG.QMouseEvent) -> None:
        scene_pt = self.mapToScene(event.position().toPoint())
        self._canvas.centerOn(scene_pt)
        event.accept()

    def mouseMoveEvent(self, event: QG.QMouseEvent) -> None:
        if event.buttons() & Qt.LeftButton:
            scene_pt = self.mapToScene(event.position().toPoint())
            self._canvas.centerOn(scene_pt)
            event.accept()
