from __future__ import annotations

import difflib

from PySide6 import QtGui as QG
from PySide6 import QtCore as QC
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal, QRectF, QPointF

from .. import theme as _T
from ..core.model import (
    Project,
    Node,
    BuildState,
    NodeKind,
    TestState,
)


# mirrored from theme/canvas so the find dialog doesn't need to import graph_canvas (avoids a circular pull)
_BUILD_COLORS = {
    BuildState.NEW:      _T.STATUS_NEW,
    BuildState.QUEUED:   _T.STATUS_QUEUED,
    BuildState.RUNNING:  _T.STATUS_RUNNING,
    BuildState.OK:       _T.STATUS_OK,
    BuildState.OK_STALE: _T.STATUS_OK_STALE,
    BuildState.FAILED:   _T.STATUS_FAILED,
    BuildState.MANUAL:   _T.STATUS_MANUAL,
}

_GROUP_CHAMFER = 12


def _name_score(query: str, name: str) -> float:
    """
    0..2 score for fuzzy name match.
    substring matches get a bias above 1.0 so they outrank pure-character fuzz
    """
    q = (query or "").strip().lower()
    n = (name or "").lower()

    if not q:
        return 0.0
    if q == n:
        return 2.0
    if n.startswith(q):
        return 1.5 + (1.0 - len(n) / max(len(n) + len(q), 1))
    if q in n:
        return 1.0 + (1.0 - len(n) / max(len(n) + len(q), 1))

    return difflib.SequenceMatcher(a=q, b=n, autojunk=False).ratio()


class _MiniNodeCard(QW.QFrame):
    activated = Signal(str)

    def __init__(
        self,
        node: Node,
        project: Project | None = None,
        parent: QW.QWidget | None = None,
        *,
        double_click_activates: bool = False,
    ):
        super().__init__(parent)

        HEIGHT = 36

        self._node = node

        # project handle is optional so unit tests can construct without one, falls back to FG_MUTED
        self._project = project

        # find picker keeps single-click activation; group-members list uses double-click instead
        self._double_click_activates = bool(double_click_activates)

        self.setFixedHeight(HEIGHT)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)

        self._hover = False
        self._selected = False

    def node_id(self) -> str:
        return self._node.id

    def set_selected(self, on: bool) -> None:
        if on == self._selected:
            return

        self._selected = bool(on)
        self.update()

    # ---- input ----

    def enterEvent(self, e: QG.QEnterEvent):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e: "QC.QEvent"):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, event: QG.QMouseEvent) -> None:
        # single-click commits in find mode (skipped when double_click_activates is on)
        if event.button() == Qt.LeftButton and not self._double_click_activates:
            self.activated.emit(self._node.id)
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QG.QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self._double_click_activates:
            self.activated.emit(self._node.id)
            event.accept()
            return

        super().mouseDoubleClickEvent(event)

    # ---- paint ----

    def _body_path(self, rect: QRectF) -> QG.QPainterPath:
        CARD_RADIUS = 10

        kind = self._node.kind
        if kind == NodeKind.GROUP_OUTPUT:
            return self._group_body_path(rect)
        if kind == NodeKind.SCRIPT:
            return self._script_body_path(rect)

        p = QG.QPainterPath()
        p.addRoundedRect(rect, CARD_RADIUS, CARD_RADIUS)
        return p

    def _script_body_path(self, rect: QRectF) -> QG.QPainterPath:
        """
        top-left + bottom-right rounded, the other two corners square.
        same diagonal cue NodeItem._script_body_path uses
        """
        SCRIPT_RADIUS = 18

        x0, y0 = rect.left(), rect.top()
        x1, y1 = rect.right(), rect.bottom()
        r = min(SCRIPT_RADIUS, rect.width() / 2, rect.height() / 2)

        p = QG.QPainterPath()
        p.moveTo(x0, y0 + r)
        p.arcTo(QRectF(x0, y0, 2 * r, 2 * r), 180.0, -90.0)
        p.lineTo(x1, y0)
        p.lineTo(x1, y1 - r)
        p.arcTo(QRectF(x1 - 2 * r, y1 - 2 * r, 2 * r, 2 * r), 0.0, -90.0)
        p.lineTo(x0, y1)
        p.lineTo(x0, y0 + r)
        p.closeSubpath()

        return p

    def _group_body_path(self, rect: QRectF) -> QG.QPainterPath:
        x0, y0 = rect.left(), rect.top()
        x1, y1 = rect.right(), rect.bottom()
        c = min(_GROUP_CHAMFER, rect.width() / 4, rect.height() / 2)
        cy = (y0 + y1) / 2

        p = QG.QPainterPath()
        p.moveTo(x0, cy)
        p.lineTo(x0 + c, y0)
        p.lineTo(x1 - c, y0)
        p.lineTo(x1, cy)
        p.lineTo(x1 - c, y1)
        p.lineTo(x0 + c, y1)
        p.closeSubpath()

        return p

    def _ribbon_color(self) -> str:
        node = self._node

        if node.kind == NodeKind.GROUP_OUTPUT:
            return _T.STATUS_MANUAL

        if node.test_state in (TestState.RUNNING, TestState.QUEUED):
            return (_T.STATUS_RUNNING
                    if node.test_state == TestState.RUNNING
                    else _T.STATUS_TEST_QUEUED)

        if node.test_state == TestState.FAILED:
            return _T.STATUS_TEST_FAILED

        return _BUILD_COLORS.get(node.build_state, _T.STATUS_NEW)

    def _group_color(self) -> QG.QColor:
        if not self._node.label or self._project is None:
            return QG.QColor(_T.FG_MUTED)

        try:
            return QG.QColor(self._project.label_color(self._node.label))
        except Exception:
            return QG.QColor(_T.FG_MUTED)

    def _draw_group_diamond(
        self,
        painter: QG.QPainter,
        x: float,
        y: float,
        size: float,
    ) -> None:
        tint = self._group_color()

        d = QG.QPainterPath()
        d.moveTo(x, y - size / 2)
        d.lineTo(x + size / 2, y)
        d.lineTo(x, y + size / 2)
        d.lineTo(x - size / 2, y)
        d.closeSubpath()

        fill = QG.QColor(tint).lighter(120)
        fill.setAlpha(220)
        painter.setBrush(QG.QBrush(fill))
        painter.setPen(QG.QPen(QG.QColor(tint).lighter(140), 1.5))
        painter.drawPath(d)

    def _format_accuracy(self) -> str:
        acc = getattr(self._node, "last_accuracy", None)
        if acc is None:
            return ""

        try:
            val = float(acc)
        except (TypeError, ValueError):
            return ""

        # some test sets emit fractions (0..1), others raw percentages (0..100); sniff the range
        pct = val * 100.0 if abs(val) <= 1.0 else val
        return f"{pct:.1f}%"

    def paintEvent(self, _event):
        RIBBON_W           = 6
        LEFT_PAD           = 12
        GROUP_DIAMOND_SIZE = 14
        GROUP_NAME_GAP     = 14

        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        # disabled fade - single opacity drop so the whole card renders uniformly muted
        if bool(getattr(self._node, "disabled", False)):
            p.setOpacity(0.45)

        # inset 0.5 px so the 1 px stroke lands fully inside the widget rect
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)

        # ---- card background ----

        if self._selected:
            base_color = QG.QColor(_T.ACCENT_SOFT)
            border = QG.QColor(_T.ACCENT)
        elif self._hover:
            base_color = QG.QColor(_T.BG_HOVER)
            border = QG.QColor(_T.BORDER)
        else:
            base_color = QG.QColor(_T.BG_PANEL)
            border = QG.QColor(_T.BORDER_SOFT)

        body_path = self._body_path(r)
        is_group = self._node.kind == NodeKind.GROUP_OUTPUT

        # ---- body fill ----

        if is_group:
            # group: radial gradient blending the group tint into the panel - same recipe as NodeItem._paint_group_node
            tint = self._group_color()
            cx = r.left() + r.width() * 0.18
            cy = r.center().y()
            radius = r.width() * 0.85

            rgrad = QG.QRadialGradient(QPointF(cx, cy), radius)
            mix_with = QG.QColor(_T.BG_HOVER) if self._hover else QG.QColor(_T.BG_PANEL)
            warm = _T._blend_colors(QG.QColor(tint), mix_with, 0.6 if self._hover else 0.4)
            cool = _T._blend_colors(QG.QColor(tint), mix_with, 0.15 if self._hover else 0.1)
            rgrad.setColorAt(0.0, warm)
            rgrad.setColorAt(0.6, cool)
            rgrad.setColorAt(1.0, cool)

            p.setPen(Qt.NoPen)
            p.setBrush(QG.QBrush(rgrad))
            p.drawPath(body_path)
            status_color = QG.QColor(tint)
        else:
            # build/script: flat panel underlay + horizontal linear gradient fading the status colour
            p.setPen(Qt.NoPen)
            p.setBrush(QG.QBrush(base_color))
            p.drawPath(body_path)

            status_color = QG.QColor(self._ribbon_color())
            gradient = QG.QLinearGradient(r.left(), 0.0, r.right(), 0.0)
            c0    = QG.QColor(status_color.red(), status_color.green(), status_color.blue(), 110)
            c_mid = QG.QColor(status_color.red(), status_color.green(), status_color.blue(), 30)
            gradient.setColorAt(0.0, c0)
            gradient.setColorAt(0.35, c_mid)
            gradient.setColorAt(1.0, QG.QColor(0, 0, 0, 0))

            p.setBrush(QG.QBrush(gradient))
            p.drawPath(body_path)

        # border on top so the stroke isn't tinted by the gradient overlay
        p.setBrush(Qt.NoBrush)
        p.setPen(QG.QPen(border, 1))
        p.drawPath(body_path)

        # ---- left ribbon (build/script only) ----

        if not is_group:
            ribbon_rect = QRectF(r.left(), r.top() + 1, RIBBON_W, r.height() - 2)
            ribbon_path = QG.QPainterPath()
            ribbon_path.addRect(ribbon_rect)
            ribbon_path = ribbon_path.intersected(body_path)

            rgrad = QG.QLinearGradient(0, r.top(), 0, r.bottom())
            rgrad.setColorAt(0.0, QG.QColor(status_color).lighter(135))
            rgrad.setColorAt(1.0, QG.QColor(status_color).darker(115))
            p.setBrush(QG.QBrush(rgrad))
            p.setPen(Qt.NoPen)
            p.drawPath(ribbon_path)

        # ---- right-side: kind tag + accuracy chip ----

        tag_text = {
            NodeKind.BUILD: "Build",
            NodeKind.SCRIPT: "Script",
        }.get(self._node.kind, "")

        tag_font = QG.QFont()
        tag_font.setPointSize(8)
        tag_font.setBold(True)
        fm_tag = QG.QFontMetrics(tag_font)

        tag_w = fm_tag.horizontalAdvance(tag_text) if tag_text else 0
        tag_right_pad = 12 + (_GROUP_CHAMFER if is_group else 0)
        right_cursor = r.right() - tag_right_pad

        if tag_text:
            tag_x = right_cursor - tag_w
            p.setFont(tag_font)
            tag_color = QG.QColor(_T.FG_SECONDARY) if self._selected else QG.QColor(_T.FG_MUTED)
            p.setPen(QG.QPen(tag_color))
            tag_y = r.center().y() + fm_tag.height() / 2 - fm_tag.descent()
            p.drawText(int(tag_x), int(tag_y), tag_text)
            right_cursor = tag_x - 10

        if self._node.kind == NodeKind.BUILD:
            acc_text = self._format_accuracy()
            if acc_text:
                right_cursor = self._draw_accuracy_chip(
                    p,
                    right_cursor,
                    r.center().y(),
                    r.height(),
                    acc_text,
                    self._selected,
                )
                right_cursor -= 8

        # ---- group pill + name layout ----

        # group_prefix is the technical key, group_pill is the user-facing label inside the chip
        group_prefix = self._node.label or ""
        if group_prefix and self._project is not None:
            group_pill = self._project.label_display_name(group_prefix)
        else:
            group_pill = group_prefix

        name_font = QG.QFont()
        name_font.setPointSize(10)
        if self._selected:
            name_font.setBold(True)
        name_fm = QG.QFontMetrics(name_font)

        if is_group:
            text_left = r.left() + _GROUP_CHAMFER + LEFT_PAD + GROUP_NAME_GAP
        else:
            text_left = r.left() + RIBBON_W + LEFT_PAD

        # draw diamond first so its pen/brush changes don't bleed into the name
        if is_group:
            diamond_x = r.left() + _GROUP_CHAMFER + LEFT_PAD - 2
            diamond_y = r.center().y()
            self._draw_group_diamond(p, diamond_x, diamond_y, GROUP_DIAMOND_SIZE)

        # measure pill ahead of name draw so name reserves room, paint pill after to keep chip bg clean
        pill_geom: tuple[float, float] | None = None
        if group_pill and not is_group:
            pill_geom = self._measure_group_pill(group_pill, r.height())

        if pill_geom is not None:
            pill_w, pill_h = pill_geom
            available = max(0, int(right_cursor - text_left))
            name_avail = max(0, available - int(pill_w) - 10)
        else:
            name_avail = max(0, int(right_cursor - text_left))

        # ---- group prefix + name ----

        text_y = r.center().y() + name_fm.height() / 2 - name_fm.descent()
        cur_x = float(text_left)

        if group_prefix and not is_group:
            prefix_text = f"{group_prefix}."
            prefix_font = QG.QFont()
            prefix_font.setPointSize(8)
            p.setFont(prefix_font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))

            pref_fm = QG.QFontMetrics(prefix_font)
            pref_w = pref_fm.horizontalAdvance(prefix_text)

            if pref_w <= name_avail:
                p.drawText(int(cur_x), int(text_y), prefix_text)
                cur_x += pref_w
                name_avail = max(0, name_avail - pref_w)

        p.setFont(name_font)
        p.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
        name_elided = name_fm.elidedText(self._node.name, Qt.ElideMiddle, name_avail)
        name_w = name_fm.horizontalAdvance(name_elided)
        p.drawText(int(cur_x), int(text_y), name_elided)

        # ---- group pill right after the name ----

        if pill_geom is not None:
            pill_w, pill_h = pill_geom
            pill_left = cur_x + name_w + 8
            self._draw_group_pill_at(
                p,
                pill_left,
                r.center().y(),
                pill_w,
                pill_h,
                group_pill,
                self._selected,
            )

        p.end()

    # ---- group pill helpers ----

    def _measure_group_pill(self, label: str, height: float) -> tuple[float, float]:
        pill_font = QG.QFont()
        pill_font.setPointSize(8)
        pill_font.setBold(True)
        fm = QG.QFontMetrics(pill_font)

        text_w = fm.horizontalAdvance(label)
        pad_x = 8
        chip_w = text_w + 2 * pad_x
        chip_h = min(height - 10, 18)

        return chip_w, chip_h

    def _draw_group_pill_at(
        self,
        painter: QG.QPainter,
        x: float,
        y: float,
        chip_w: float,
        chip_h: float,
        label: str,
        selected: bool,
    ) -> None:
        tint = self._group_color()

        chip_top = y - chip_h / 2
        chip_rect = QRectF(x, chip_top, chip_w, chip_h)

        bg = QG.QColor(tint)
        bg.setAlpha(170 if selected else 130)
        painter.setBrush(QG.QBrush(bg))
        painter.setPen(QG.QPen(QG.QColor(tint).lighter(140), 1))
        painter.drawRoundedRect(chip_rect, chip_h / 2, chip_h / 2)

        pill_font = QG.QFont()
        pill_font.setPointSize(8)
        pill_font.setBold(True)
        painter.setFont(pill_font)
        fm = QG.QFontMetrics(pill_font)

        painter.setPen(QG.QPen(QG.QColor("#ffffff")))
        pad_x = 8
        text_y = chip_rect.center().y() + fm.height() / 2 - fm.descent()
        painter.drawText(int(x + pad_x), int(text_y), label)

    # ---- accuracy chip ----

    def _draw_accuracy_chip(
        self,
        painter: QG.QPainter,
        right_edge: float,
        y: float,
        card_h: float,
        text: str,
        selected: bool,
    ) -> float:
        ok_color = QG.QColor(_T.STATUS_OK)

        font = QG.QFont()
        font.setPointSize(8)
        font.setBold(True)
        painter.setFont(font)
        fm = QG.QFontMetrics(font)

        text_w = fm.horizontalAdvance(text)
        pad_x = 7
        chip_w = text_w + 2 * pad_x
        chip_h = min(card_h - 10, 18)
        chip_left = right_edge - chip_w
        chip_top = y - chip_h / 2
        rect = QRectF(chip_left, chip_top, chip_w, chip_h)

        bg = QG.QColor(ok_color)
        bg.setAlpha(180 if selected else 140)
        painter.setBrush(QG.QBrush(bg))
        painter.setPen(QG.QPen(QG.QColor(ok_color).lighter(140), 1))
        painter.drawRoundedRect(rect, chip_h / 2, chip_h / 2)

        painter.setPen(QG.QPen(QG.QColor("#ffffff")))
        text_y = rect.center().y() + fm.height() / 2 - fm.descent()
        painter.drawText(int(chip_left + pad_x), int(text_y), text)

        return chip_left


class FindNodeDialog(QW.QDialog):
    node_chosen = Signal(str)

    MAX_RESULTS = 50

    # (kind, label, shortcut letter) - used by the Ctrl+digit / Ctrl+letter kind-filter shortcuts
    _FILTER_KINDS = [
        (NodeKind.BUILD, "Build", "B"),
        (NodeKind.SCRIPT, "Script", "S"),
        (NodeKind.GROUP_OUTPUT, "Group", "G"),
    ]

    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project

        self._cards: list[_MiniNodeCard] = []
        self._selected_idx: int = -1

        # None means "show every node", firing the same shortcut twice clears it (toggle-back)
        self._kind_filter: str | None = None

        self._filter_actions: dict[str, tuple[QG.QAction, ...]] = {}

        self.setWindowTitle("Find node")
        self.resize(500, 540)
        self.setSizeGripEnabled(False)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(6)

        self._search = QW.QLineEdit()
        self._search.setPlaceholderText("Type a node name...")
        self._search.textChanged.connect(self._on_search_changed)

        # forward arrows/Enter from the search box into our navigation
        self._search.installEventFilter(self)
        v.addWidget(self._search)

        # no visible chip row, the filter shortcut surfaces via the search-bar placeholder instead
        self._install_filter_shortcuts()

        # ---- scrollable card list ----

        self._scroll = QW.QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QW.QFrame.NoFrame)
        self._scroll.setStyleSheet("background: transparent;")

        self._list_host = QW.QWidget()
        self._list_host.setStyleSheet("background: transparent;")

        self._list_layout = QW.QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(4)
        self._list_layout.addStretch(1)

        self._scroll.setWidget(self._list_host)
        v.addWidget(self._scroll, 1)

        # ---- footer hint ----

        hint = QW.QLabel(
            "Up/Down navigate | Enter to open | Esc to close | "
            "Ctrl+1/2/3 or Ctrl+B/S/G to filter by kind"
        )
        hint.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 2px 4px;")
        hint.setWordWrap(True)
        v.addWidget(hint)

        # initial population, empty query ranks alphabetically
        self._populate("")

    # ---- kind filter ----

    def _install_filter_shortcuts(self) -> None:
        # WidgetWithChildrenShortcut so the bindings only fire while the dialog has focus
        for idx, (kind, _text, letter) in enumerate(self._FILTER_KINDS, start=1):
            actions: list[QG.QAction] = []
            for binding in (f"Ctrl+{idx}", f"Ctrl+{letter}"):
                a = QG.QAction(self)
                a.setShortcut(QG.QKeySequence(binding))
                a.setShortcutContext(Qt.WidgetWithChildrenShortcut)
                a.triggered.connect(lambda _c=False, k=kind: self._set_kind_filter(k))
                self.addAction(a)
                actions.append(a)
            self._filter_actions[kind] = tuple(actions)

    def _set_kind_filter(self, kind: str) -> None:
        # toggle-back: firing the same shortcut twice clears the filter
        if self._kind_filter == kind:
            self._kind_filter = None
        else:
            self._kind_filter = kind

        if self._kind_filter is None:
            self._search.setPlaceholderText("Type a node name...")
        else:
            label = next(
                (t for k, t, _l in self._FILTER_KINDS if k == self._kind_filter),
                self._kind_filter,
            )
            self._search.setPlaceholderText(f"Type a node name...  (filtering: {label})")

        # re-rank against the current search query, the filter narrows the pool but doesn't change ranking
        self._populate(self._search.text())

    # ---- query / populate ----

    def _on_search_changed(self, text: str) -> None:
        self._populate(text)

    def _populate(self, query: str) -> None:
        # clear cards but keep the trailing stretch item
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()

        self._cards.clear()

        # reset BEFORE repopulating, otherwise _set_selected_index(0) early-returns when prev idx was 0
        self._selected_idx = -1

        q = (query or "").strip()
        nodes = list(self.project.nodes.values())

        # apply kind filter BEFORE scoring so hidden kinds don't surface in the ranking
        if self._kind_filter is not None:
            nodes = [n for n in nodes if n.kind == self._kind_filter]

        if q:
            # score against name AND full path so the user can search either by typing bar or foo.bar
            scored = [
                (max(_name_score(q, n.name), _name_score(q, n.path)), n)
                for n in nodes
            ]
            scored.sort(key=lambda t: (-t[0], t[1].path.lower()))
            scored = [t for t in scored if t[0] >= 0.2]
            
        else:
            scored = [
                (0.0, n) for n in sorted(nodes, key=lambda x: x.path.lower())
            ]

        for _score, n in scored[: self.MAX_RESULTS]:
            card = _MiniNodeCard(n, project=self.project, parent=self._list_host)
            card.activated.connect(self._on_card_activated)
            self._cards.append(card)
            self._list_layout.insertWidget(self._list_layout.count() - 1, card)

        if self._cards:
            self._set_selected_index(0)
        else:
            self._selected_idx = -1

    # ---- navigation ----

    def _set_selected_index(self, idx: int) -> None:
        if not self._cards:
            self._selected_idx = -1
            return

        idx = max(0, min(idx, len(self._cards) - 1))
        if idx == self._selected_idx:
            return

        if 0 <= self._selected_idx < len(self._cards):
            self._cards[self._selected_idx].set_selected(False)

        self._selected_idx = idx
        self._cards[idx].set_selected(True)
        self._scroll.ensureWidgetVisible(self._cards[idx])

    def _on_card_activated(self, node_id: str) -> None:
        self.node_chosen.emit(node_id)
        self.accept()

    # ---- key handling ----

    def eventFilter(self, obj: "QC.QObject", event: "QC.QEvent"):
        if obj is self._search and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key_Down:
                self._set_selected_index(self._selected_idx + 1)
                return True
            
            if event.key() == Qt.Key_Up:
                self._set_selected_index(self._selected_idx - 1)
                return True
            
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                if 0 <= self._selected_idx < len(self._cards):
                    self._on_card_activated(self._cards[self._selected_idx].node_id())
                return True
            
            if event.key() == Qt.Key_Escape:
                self.reject()
                return True

        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QG.QKeyEvent) -> None:
        if event.key() == Qt.Key_Down:
            self._set_selected_index(self._selected_idx + 1)
            return
        
        if event.key() == Qt.Key_Up:
            self._set_selected_index(self._selected_idx - 1)
            return
        
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if 0 <= self._selected_idx < len(self._cards):
                self._on_card_activated(self._cards[self._selected_idx].node_id())
            return

        super().keyPressEvent(event)
