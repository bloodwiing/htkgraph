from __future__ import annotations

import difflib

from PySide6 import QtGui as QG
from PySide6 import QtCore as QC
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal, QRectF

from ..core.model import Project, _NAME_RE
from .. import theme as _T
from ..widgets.icons import app_icon as _icon


_CARD_RADIUS    = 10
_LEFT_PAD       = 12
_DIAMOND_SIZE   = 12
_GLYPH_NAME_GAP = 14


def _fuzzy_score(query: str, candidate: str) -> float:
    """
    0..2 score, mirrors find_node_dialog._name_score so the picker behaves identically.
    substring beats prefix beats fuzzy fallback
    """
    q = (query or "").strip().lower()
    n = (candidate or "").lower()

    if not q:
        return 0.0
    if q == n:
        return 2.0
    if n.startswith(q):
        return 1.5 + (1.0 - len(n) / max(len(n) + len(q), 1))
    if q in n:
        return 1.0 + (1.0 - len(n) / max(len(n) + len(q), 1))

    return difflib.SequenceMatcher(a=q, b=n, autojunk=False).ratio()


class _GroupCard(QW.QFrame):
    activated = Signal(str)

    def __init__(
        self,
        prefix: str,
        color_hex: str,
        display_name: str,
        member_count: int,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        HEIGHT = 36

        self._prefix = prefix
        self._color = color_hex or _T.FG_MUTED
        self._display = display_name or prefix
        self._members = int(member_count)
        self._hover = False
        self._selected = False

        self.setFixedHeight(HEIGHT)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self.setMouseTracking(True)
        self.setAutoFillBackground(False)

    def prefix(self) -> str:
        return self._prefix

    def set_selected(self, on: bool) -> None:
        if on == self._selected:
            return

        self._selected = bool(on)
        self.update()

    def enterEvent(self, e: QG.QEnterEvent):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e: "QC.QEvent"):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, ev: QG.QMouseEvent):
        if ev.button() == Qt.LeftButton:
            self.activated.emit(self._prefix)
            ev.accept()
            return

        super().mousePressEvent(ev)

    def paintEvent(self, _e):
        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        body = QG.QPainterPath()
        body.addRoundedRect(r, _CARD_RADIUS, _CARD_RADIUS)

        group_color = QG.QColor(self._color)

        # body fill - selection/hover bumps alpha but keeps colour identity consistent across states
        if self._selected:
            fill = QG.QColor(group_color)
            fill.setAlpha(140)
            border = QG.QColor(_T.ACCENT)
        elif self._hover:
            fill = QG.QColor(group_color)
            fill.setAlpha(95)
            border = QG.QColor(group_color).lighter(140)
            border.setAlpha(180)
        else:
            fill = QG.QColor(group_color)
            fill.setAlpha(60)
            border = QG.QColor(_T.BORDER_SOFT)

        p.setPen(Qt.NoPen)
        p.setBrush(QG.QBrush(fill))
        p.drawPath(body)
        p.setBrush(Qt.NoBrush)
        p.setPen(QG.QPen(border, 1))
        p.drawPath(body)

        # ---- diamond glyph (left) ----

        diamond_size = _DIAMOND_SIZE
        diamond_x = r.left() + _LEFT_PAD + diamond_size / 2
        diamond_y = r.center().y()

        diamond = QG.QPainterPath()
        diamond.moveTo(diamond_x, diamond_y - diamond_size / 2)
        diamond.lineTo(diamond_x + diamond_size / 2, diamond_y)
        diamond.lineTo(diamond_x, diamond_y + diamond_size / 2)
        diamond.lineTo(diamond_x - diamond_size / 2, diamond_y)
        diamond.closeSubpath()

        diamond_fill = QG.QColor(group_color).lighter(120)
        diamond_fill.setAlpha(230)
        p.setBrush(QG.QBrush(diamond_fill))
        p.setPen(QG.QPen(QG.QColor(group_color).lighter(150), 1.2))
        p.drawPath(diamond)

        # ---- member count badge (right) ----

        members_text = f"{self._members}"

        badge_font = QG.QFont()
        badge_font.setPointSize(8)
        badge_font.setBold(True)
        p.setFont(badge_font)

        bfm = QG.QFontMetrics(badge_font)
        bw = bfm.horizontalAdvance(members_text) + 14
        bh = 18
        bx = r.right() - bw - 10
        by = r.center().y() - bh / 2
        badge_rect = QRectF(bx, by, bw, bh)

        bg = QG.QColor(_T.FG_MUTED)
        bg.setAlpha(60)
        p.setBrush(QG.QBrush(bg))
        p.setPen(QG.QPen(QG.QColor(_T.BORDER), 1))
        p.drawRoundedRect(badge_rect, bh / 2, bh / 2)

        p.setPen(QG.QPen(QG.QColor(_T.FG_SECONDARY)))
        p.drawText(badge_rect, Qt.AlignCenter, members_text)

        # ---- display name + prefix ----

        text_left = (r.left() + _LEFT_PAD + _DIAMOND_SIZE + _GLYPH_NAME_GAP)
        text_right = bx - 10
        text_w = max(0.0, text_right - text_left)

        name_font = QG.QFont()
        name_font.setPointSize(10)
        if self._selected:
            name_font.setBold(True)
        p.setFont(name_font)

        name_fm = QG.QFontMetrics(name_font)
        text_y = r.center().y() + name_fm.height() / 2 - name_fm.descent()

        if self._display != self._prefix:
            display_str = self._display
            paren_text = f"  ({self._prefix})"

            paren_font = QG.QFont()
            paren_font.setPointSize(8)
            paren_fm = QG.QFontMetrics(paren_font)
            paren_w = paren_fm.horizontalAdvance(paren_text)

            avail_for_display = max(0, int(text_w - paren_w))
            elided = name_fm.elidedText(display_str, Qt.ElideRight, avail_for_display)

            p.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
            p.drawText(int(text_left), int(text_y), elided)

            p.setFont(paren_font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
            p.drawText(
                int(text_left + name_fm.horizontalAdvance(elided)),
                int(text_y),
                paren_text,
            )
        else:
            elided = name_fm.elidedText(self._display, Qt.ElideRight, int(text_w))
            p.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
            p.drawText(int(text_left), int(text_y), elided)

        p.end()


class _NewGroupHintCard(_GroupCard):
    def __init__(self, prefix: str, parent: QW.QWidget | None = None):
        super().__init__(
            prefix,
            _T.FG_MUTED,
            f"Create new group '{prefix}'",
            0,
            parent,
        )

        self._display = f"Create new group '{prefix}'"
        # sentinel: don't paint badge
        self._members = -1

    def paintEvent(self, _e):
        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        body = QG.QPainterPath()
        body.addRoundedRect(r, _CARD_RADIUS, _CARD_RADIUS)

        if self._selected:
            fill = QG.QColor(_T.ACCENT_SOFT)
            border = QG.QColor(_T.ACCENT)
        elif self._hover:
            fill = QG.QColor(_T.BG_HOVER)
            border = QG.QColor(_T.FG_MUTED)
        else:
            fill = QG.QColor(_T.BG_PANEL)
            border = QG.QColor(_T.BORDER_SOFT)

        p.setPen(Qt.NoPen)
        p.setBrush(QG.QBrush(fill))
        p.drawPath(body)

        p.setBrush(Qt.NoBrush)

        # dashed border so the affordance reads as a stub/placeholder
        pen = QG.QPen(border, 1)
        pen.setDashPattern([4, 4])
        p.setPen(pen)
        p.drawPath(body)

        # ---- "+" glyph (left) ----

        # explicit baseline because Qt centres the bbox and "+" has tall ascent + no descent, that visually drifts low
        plus_font = QG.QFont()
        plus_font.setPointSize(14)
        plus_font.setBold(True)
        p.setFont(plus_font)
        p.setPen(QG.QPen(QG.QColor(_T.FG_SECONDARY)))

        plus_fm = QG.QFontMetrics(plus_font)
        plus_text = "+"
        plus_w = plus_fm.horizontalAdvance(plus_text)

        plus_x = r.left() + _LEFT_PAD + (_DIAMOND_SIZE - plus_w) / 2
        cap = plus_fm.capHeight() or plus_fm.ascent() * 0.7
        plus_y = r.center().y() + cap / 2
        p.drawText(int(plus_x), int(plus_y), plus_text)

        # ---- hint text ----

        text_left = r.left() + _LEFT_PAD + _DIAMOND_SIZE + _GLYPH_NAME_GAP

        font = QG.QFont()
        font.setPointSize(10)
        if self._selected:
            font.setBold(True)
        p.setFont(font)

        fm = QG.QFontMetrics(font)
        p.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
        text_y = r.center().y() + fm.height() / 2 - fm.descent()
        text_w = r.right() - text_left - 10

        p.drawText(
            int(text_left),
            int(text_y),
            fm.elidedText(self._display, Qt.ElideRight, int(text_w)),
        )

        p.end()


class GroupPickerDialog(QW.QDialog):
    MAX_RESULTS = 50

    picked_prefix = Signal(str)

    def __init__(
        self,
        project: Project,
        parent: QW.QWidget | None = None,
        *,
        initial: str = "",
        allow_empty: bool = True,
    ):
        super().__init__(parent)

        self.project = project
        self._allow_empty = bool(allow_empty)
        self._cards: list[_GroupCard] = []
        self._selected_idx: int = -1
        self._result: str | None = None

        self.setWindowTitle("Pick group")
        self.setWindowIcon(_icon("groups"))
        self.resize(440, 460)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(6)

        intro = QW.QLabel(
            "Pick an existing group, or type a new prefix to create one on accept."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        v.addWidget(intro)

        # ---- search bar ----

        self._search = QW.QLineEdit()
        self._search.setPlaceholderText("Type group prefix (letters, digits, underscores)...")
        self._search.setText(initial or "")
        self._search.textChanged.connect(self._on_search_changed)

        # forward arrows / Enter so navigation works without tab-cycling into the list
        self._search.installEventFilter(self)
        v.addWidget(self._search)

        self._status = QW.QLabel("")
        self._status.setStyleSheet(f"color: {_T.STATUS_FAILED};")
        self._status.setWordWrap(False)
        self._status.setVisible(False)
        v.addWidget(self._status)

        # ---- result list ----

        self._scroll = QW.QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QW.QFrame.NoFrame)
        self._scroll.setStyleSheet(
            "QScrollArea { "
            f"background: {_T.BG_INPUT}; "
            f"border: 1px solid {_T.BORDER_SOFT}; "
            "border-radius: 6px; "
            "} "
            "QScrollArea > QWidget > QWidget { background: transparent; }"
        )

        self._list_host = QW.QWidget()
        self._list_host.setStyleSheet("background: transparent;")

        self._list_layout = QW.QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(8, 8, 8, 8)
        self._list_layout.setSpacing(6)
        self._list_layout.addStretch(1)

        self._scroll.setWidget(self._list_host)
        v.addWidget(self._scroll, 1)

        # ---- buttons ----

        bb = QW.QDialogButtonBox(QW.QDialogButtonBox.Ok | QW.QDialogButtonBox.Cancel)

        self._ok_btn = bb.button(QW.QDialogButtonBox.Ok)
        self._ok_btn.setText("Pick")
        self._ok_btn.clicked.connect(self._commit_from_text)
        bb.rejected.connect(self.reject)
        _T.style_cancel_button(bb.button(QW.QDialogButtonBox.Cancel))
        v.addWidget(bb)

        self._populate(self._search.text())

    # ---- public API ----

    def result_prefix(self) -> str | None:
        """
        prefix the user picked, or None on cancel.
        empty string means the explicit "ungrouped" pick (only valid when allow_empty=True)
        """
        return self._result

    # ---- repopulate ----

    def _on_search_changed(self, _text: str) -> None:
        self._populate(self._search.text())

    def _populate(self, query: str) -> None:
        # clear cards but keep the trailing stretch
        while self._list_layout.count() > 1:
            it = self._list_layout.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()

        self._cards.clear()
        self._selected_idx = -1

        q = (query or "").strip()

        # validate typed prefix so the OK button + status hint can flag invalid input early
        invalid_prefix = bool(q) and not _NAME_RE.fullmatch(q)
        if invalid_prefix:
            self._status.setText(
                "Group prefix may only contain letters, digits, and underscores."
            )
            self._status.setVisible(True)
            self._ok_btn.setEnabled(False)
        else:
            self._status.setVisible(False)
            # OK enables for any valid (or empty when allowed) input, "type new prefix" is always a valid commit
            self._ok_btn.setEnabled(bool(q) or self._allow_empty)

        # ---- score existing groups ----

        prefixes = list(self.project.labels.keys())
        if q:
            scored = []
            for p in prefixes:
                display = self.project.label_display_name(p)
                # score against both the prefix AND display name so typing either lands the right card
                scored.append((max(_fuzzy_score(q, p), _fuzzy_score(q, display)), p))

            scored.sort(key=lambda t: (-t[0], t[1].lower()))
            scored = [t for t in scored if t[0] >= 0.2]
            ranked = [p for _s, p in scored[: self.MAX_RESULTS]]
        else:
            ranked = sorted(
                prefixes,
                key=lambda p: self.project.label_display_name(p).lower(),
            )[: self.MAX_RESULTS]

        # ---- create-new hint ----

        # before the trailing stretch
        insert_pos = 0

        if q and not invalid_prefix and q not in self.project.labels:
            hint = _NewGroupHintCard(q, parent=self._list_host)
            hint.activated.connect(self._on_card_activated)
            self._cards.append(hint)
            self._list_layout.insertWidget(insert_pos, hint)
            insert_pos += 1

        # ---- existing-group cards ----

        for prefix in ranked:
            color = self.project.label_color(prefix)
            display = self.project.label_display_name(prefix)
            members = sum(1 for n in self.project.nodes.values() if n.label == prefix)

            card = _GroupCard(prefix, color, display, members, parent=self._list_host)
            card.activated.connect(self._on_card_activated)
            self._cards.append(card)
            self._list_layout.insertWidget(insert_pos, card)
            insert_pos += 1

        if self._cards:
            self._set_selected_index(0)

    # ---- selection / commit ----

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

    def _on_card_activated(self, prefix: str) -> None:
        self._result = prefix
        self.picked_prefix.emit(prefix)
        self.accept()

    def _commit_from_text(self) -> None:
        """
        used by the OK button + Enter on the search bar.
        a highlighted card wins when present, otherwise the typed prefix commits verbatim
        """
        text = self._search.text().strip()

        # highlighted card wins because typing clears selection (it repopulates the list and resets idx to 0)
        if 0 <= self._selected_idx < len(self._cards):
            self._result = self._cards[self._selected_idx].prefix()
            self.picked_prefix.emit(self._result)
            self.accept()
            return

        if not text and not self._allow_empty:
            return

        # validate before commit, Enter-key path bypasses the disabled-button gate
        if text and not _NAME_RE.fullmatch(text):
            return

        self._result = text
        self.picked_prefix.emit(text)
        self.accept()

    # ---- key navigation ----

    def eventFilter(self, obj: "QC.QObject", event: "QC.QEvent"):
        if obj is self._search and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key_Down:
                self._set_selected_index(self._selected_idx + 1)
                return True
            if event.key() == Qt.Key_Up:
                self._set_selected_index(self._selected_idx - 1)
                return True
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self._commit_from_text()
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
            self._commit_from_text()
            return
        if event.key() == Qt.Key_Escape:
            self.reject()
            return

        super().keyPressEvent(event)
