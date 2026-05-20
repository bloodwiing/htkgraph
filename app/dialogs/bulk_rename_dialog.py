from __future__ import annotations

import re
from collections import Counter

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QRectF, QPointF

from .. import theme as _T
from ..core.model import (
    Project,
    Node,
    BuildState,
    NodeKind,
    TestState,
)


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


class _RenamePreviewCard(QW.QFrame):
    def __init__(
        self,
        node: Node,
        new_name: str,
        *,
        invalid_reason: str = "",
        unchanged: bool = False,
        project: Project | None = None,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        HEIGHT = 50

        self._node = node
        self._new_name = new_name
        self._invalid_reason = invalid_reason

        # rows whose regex didn't match get an "untouched" cue so they read as no-ops
        self._unchanged = unchanged
        self._project = project

        self.setFixedHeight(HEIGHT)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)

    def update_plan(
        self,
        new_name: str,
        invalid_reason: str = "",
        unchanged: bool = False,
    ) -> None:
        self._new_name = new_name
        self._invalid_reason = invalid_reason
        self._unchanged = unchanged
        self.update()

    # ---- shape helpers ----

    def _body_path(self, rect: QRectF) -> QG.QPainterPath:
        kind = self._node.kind

        if kind == NodeKind.GROUP_OUTPUT:
            return self._group_body_path(rect)
        if kind == NodeKind.SCRIPT:
            return self._script_body_path(rect)

        CARD_RADIUS = 10

        p = QG.QPainterPath()
        p.addRoundedRect(rect, CARD_RADIUS, CARD_RADIUS)
        return p

    def _script_body_path(self, rect: QRectF) -> QG.QPainterPath:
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
        n = self._node

        if n.kind == NodeKind.GROUP_OUTPUT:
            return _T.STATUS_MANUAL

        if n.test_state in (TestState.RUNNING, TestState.QUEUED):
            return (_T.STATUS_RUNNING
                    if n.test_state == TestState.RUNNING
                    else _T.STATUS_TEST_QUEUED)

        if n.test_state == TestState.FAILED:
            return _T.STATUS_TEST_FAILED

        return _BUILD_COLORS.get(n.build_state, _T.STATUS_NEW)

    def _group_color(self) -> QG.QColor:
        if not self._node.label or self._project is None:
            return QG.QColor(_T.FG_MUTED)

        try:
            return QG.QColor(self._project.label_color(self._node.label))
        except Exception:
            return QG.QColor(_T.FG_MUTED)

    # ---- paint ----

    def paintEvent(self, _e):
        RIBBON_W           = 6
        LEFT_PAD           = 12
        GROUP_DIAMOND_SIZE = 14
        GROUP_NAME_GAP     = 14

        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        # disabled fade - single opacity drop covers every layer so the row reads as uniformly muted
        if bool(getattr(self._node, "disabled", False)):
            p.setOpacity(0.5)

        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        is_group = self._node.kind == NodeKind.GROUP_OUTPUT

        # ---- border + base fill ----

        if self._invalid_reason:
            border = QG.QColor("#c25656")
        else:
            border = QG.QColor(_T.BORDER_SOFT)

        body_path = self._body_path(r)

        if is_group:
            tint = self._group_color()
            cx = r.left() + r.width() * 0.18
            cy = r.center().y()
            radius = r.width() * 0.85

            rgrad = QG.QRadialGradient(QPointF(cx, cy), radius)
            mix_with = QG.QColor(_T.BG_PANEL)
            warm = _T._blend_colors(QG.QColor(tint), mix_with, 0.4)
            cool = _T._blend_colors(QG.QColor(tint), mix_with, 0.1)
            rgrad.setColorAt(0.0, warm)
            rgrad.setColorAt(0.6, cool)
            rgrad.setColorAt(1.0, cool)

            p.setPen(Qt.NoPen)
            p.setBrush(QG.QBrush(rgrad))
            p.drawPath(body_path)
        else:
            p.setPen(Qt.NoPen)
            p.setBrush(QG.QBrush(QG.QColor(_T.BG_PANEL)))
            p.drawPath(body_path)

            sc = QG.QColor(self._ribbon_color())
            gradient = QG.QLinearGradient(r.left(), 0.0, r.right(), 0.0)
            c0    = QG.QColor(sc.red(), sc.green(), sc.blue(), 110)
            c_mid = QG.QColor(sc.red(), sc.green(), sc.blue(), 30)
            gradient.setColorAt(0.0, c0)
            gradient.setColorAt(0.35, c_mid)
            gradient.setColorAt(1.0, QG.QColor(0, 0, 0, 0))
            p.setBrush(QG.QBrush(gradient))
            p.drawPath(body_path)

        # translucent dark wash so unchanged rows recede but keep their per-kind silhouette
        if self._unchanged and not self._invalid_reason:
            wash = QG.QColor(_T.BG_APP)
            wash.setAlpha(140)
            p.setPen(Qt.NoPen)
            p.setBrush(QG.QBrush(wash))
            p.drawPath(body_path)

        p.setBrush(Qt.NoBrush)
        p.setPen(QG.QPen(border, 1.5 if self._invalid_reason else 1))
        p.drawPath(body_path)

        # ---- ribbon ----

        if not is_group:
            ribbon_rect = QRectF(
                r.left(),
                r.top() + 1,
                RIBBON_W,
                r.height() - 2,
            )
            rpath = QG.QPainterPath()
            rpath.addRect(ribbon_rect)
            rpath = rpath.intersected(body_path)

            sc = QG.QColor(self._ribbon_color())
            rgrad = QG.QLinearGradient(0, r.top(), 0, r.bottom())
            rgrad.setColorAt(0.0, QG.QColor(sc).lighter(135))
            rgrad.setColorAt(1.0, QG.QColor(sc).darker(115))

            p.setBrush(QG.QBrush(rgrad))
            p.setPen(Qt.NoPen)
            p.drawPath(rpath)
        else:
            tint = self._group_color()
            d = QG.QPainterPath()
            dx = r.left() + _GROUP_CHAMFER + LEFT_PAD - 2
            dy = r.center().y()
            size = GROUP_DIAMOND_SIZE
            d.moveTo(dx, dy - size / 2)
            d.lineTo(dx + size / 2, dy)
            d.lineTo(dx, dy + size / 2)
            d.lineTo(dx - size / 2, dy)
            d.closeSubpath()

            fill = QG.QColor(tint).lighter(120)
            fill.setAlpha(220)
            p.setBrush(QG.QBrush(fill))
            p.setPen(QG.QPen(QG.QColor(tint).lighter(140), 1.5))
            p.drawPath(d)

        # ---- text layout ----

        text_left = (
            r.left() + _GROUP_CHAMFER + LEFT_PAD + GROUP_NAME_GAP
            if is_group
            else r.left() + RIBBON_W + LEFT_PAD
        )

        new_font = QG.QFont()
        new_font.setPointSize(10)
        new_font.setBold(True)

        sub_font = QG.QFont()
        sub_font.setPointSize(8)

        new_fm = QG.QFontMetrics(new_font)
        sub_fm = QG.QFontMetrics(sub_font)

        # ---- kind tag (right anchor) ----

        tag_text = {
            NodeKind.BUILD: "Build",
            NodeKind.SCRIPT: "Script",
        }.get(self._node.kind, "")

        tag_font = QG.QFont()
        tag_font.setPointSize(8)
        tag_font.setBold(True)
        fm_tag = QG.QFontMetrics(tag_font)

        tag_w = fm_tag.horizontalAdvance(tag_text) if tag_text else 0
        right_pad = 12 + (_GROUP_CHAMFER if is_group else 0)
        right_anchor = r.right() - right_pad

        if tag_text:
            tag_x = right_anchor - tag_w
            p.setFont(tag_font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
            tag_y = r.center().y() + fm_tag.height() / 2 - fm_tag.descent()
            p.drawText(int(tag_x), int(tag_y), tag_text)
            right_anchor = tag_x - 10

        # ---- group pill ----

        # rendered to the left of the kind tag, skipped for ungrouped and group-output nodes
        if self._node.label and not is_group:
            pill_text = (
                self._project.label_display_name(self._node.label)
                if self._project is not None else self._node.label
            )

            pill_font = QG.QFont()
            pill_font.setPointSize(8)
            pill_font.setBold(True)
            p.setFont(pill_font)
            pill_fm = QG.QFontMetrics(pill_font)

            pill_text_w = pill_fm.horizontalAdvance(pill_text)
            pill_pad_x = 8
            pill_w = pill_text_w + 2 * pill_pad_x
            pill_h = max(16, pill_fm.height() + 4)
            pill_left = right_anchor - pill_w

            pill_rect = QRectF(
                pill_left,
                r.center().y() - pill_h / 2,
                pill_w,
                pill_h,
            )

            tint = self._group_color()
            bg = QG.QColor(tint)
            bg.setAlpha(170)
            p.setBrush(QG.QBrush(bg))
            p.setPen(QG.QPen(QG.QColor(tint).lighter(140), 1))
            p.drawRoundedRect(pill_rect, pill_h / 2, pill_h / 2)

            p.setPen(QG.QPen(QG.QColor("#ffffff")))
            p.drawText(pill_rect, Qt.AlignCenter, pill_text)
            right_anchor = pill_left - 8

        avail = max(0, int(right_anchor - text_left - 4))

        # ---- group prefix line ----

        # paints "label." in muted ahead of the bare name so the user sees the full incoming path
        prefix_text = f"{self._node.label}." if self._node.label else ""

        prefix_font = QG.QFont()
        prefix_font.setPointSize(8)
        prefix_fm = QG.QFontMetrics(prefix_font)

        name_x = float(text_left)
        if prefix_text:
            p.setFont(prefix_font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))

            pref_w = min(prefix_fm.horizontalAdvance(prefix_text), avail)
            new_y = r.center().y() - 2
            p.drawText(int(name_x), int(new_y), prefix_text)

            name_x += pref_w
            avail = max(0, int(right_anchor - name_x - 4))

        # ---- new name line ----

        p.setFont(new_font)
        if self._unchanged and not self._invalid_reason:
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
        else:
            p.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))

        new_display = self._new_name if self._new_name else "(empty)"
        new_elided = new_fm.elidedText(new_display, Qt.ElideMiddle, avail)
        new_y = r.center().y() - 2
        p.drawText(int(name_x), int(new_y), new_elided)

        # ---- sub line ----

        p.setFont(sub_font)
        if self._invalid_reason:
            p.setPen(QG.QPen(QG.QColor("#e08b8b")))
            sub_text = self._invalid_reason
        elif self._unchanged:
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
            sub_text = "(no change)"
        else:
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
            sub_text = f"<- {self._node.name}"

        sub_elided = sub_fm.elidedText(sub_text, Qt.ElideMiddle, avail)
        sub_y = r.center().y() + sub_fm.height() - 2
        p.drawText(int(text_left), int(sub_y), sub_elided)

        p.end()


class BulkRenameDialog(QW.QDialog):
    def __init__(self, project: Project, node_ids: list[str], parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project
        self._node_ids = [nid for nid in node_ids if nid in project.nodes]
        self._cards: dict[str, _RenamePreviewCard] = {}

        # resolved (nid, new_name) plan after OK, MainWindow iterates this on apply
        self._plan: list[tuple[str, str]] = []

        self.setWindowTitle("Bulk rename nodes")
        self.resize(640, 540)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(8)

        intro = QW.QLabel(
            f"Apply a regex find/replace to <b>{len(self._node_ids)} "
            f"node{'s' if len(self._node_ids) != 1 else ''}</b>. "
            "Use Python regex syntax in the Find field; the Replace "
            "field supports backreferences like <i>\\1</i> or "
            "<i>\\g&lt;name&gt;</i>."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        v.addWidget(intro)

        # ---- find / replace inputs ----

        form = QW.QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)

        self._find_edit = QW.QLineEdit()
        self._find_edit.setPlaceholderText("Regex pattern...")
        self._find_edit.textChanged.connect(self._refresh_plan)
        form.addRow("Find:", self._find_edit)

        self._replace_edit = QW.QLineEdit()
        self._replace_edit.setPlaceholderText("Replacement (use \\1 for groups)...")
        self._replace_edit.textChanged.connect(self._refresh_plan)
        form.addRow("Replace:", self._replace_edit)

        v.addLayout(form)

        # status line surfaces regex compile errors or invalid-row counts
        self._status = QW.QLabel("")
        self._status.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        self._status.setWordWrap(True)
        v.addWidget(self._status)

        # ---- preview list ----

        self._scroll = QW.QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QW.QFrame.NoFrame)
        self._scroll.setStyleSheet("background: transparent;")

        self._list_host = QW.QWidget()
        self._list_host.setStyleSheet("background: transparent;")

        self._list_layout = QW.QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(6)

        for nid in self._node_ids:
            node = project.nodes[nid]
            card = _RenamePreviewCard(node, node.name, project=project)
            self._cards[nid] = card
            self._list_layout.addWidget(card)

        self._list_layout.addStretch(1)
        self._scroll.setWidget(self._list_host)
        v.addWidget(self._scroll, 1)

        # ---- buttons ----

        self._btns = QW.QDialogButtonBox(
            QW.QDialogButtonBox.Ok | QW.QDialogButtonBox.Cancel,
        )
        self._btns.button(QW.QDialogButtonBox.Ok).setText("Rename")
        self._btns.accepted.connect(self._on_accept)
        self._btns.rejected.connect(self.reject)
        _T.style_cancel_button(self._btns.button(QW.QDialogButtonBox.Cancel))
        v.addWidget(self._btns)

        self._refresh_plan()

    # ---- public API ----

    def plan(self) -> list[tuple[str, str]]:
        return list(self._plan)

    # ---- compute ----

    def _refresh_plan(self) -> None:
        find = self._find_edit.text()
        replace = self._replace_edit.text()

        pattern: re.Pattern | None = None
        compile_error: str | None = None
        if find:
            try:
                pattern = re.compile(find)
            except re.error as e:
                compile_error = f"Regex error: {e.msg}"

        # ---- first pass: compute proposed names + per-card validity ----

        proposed: list[tuple[str, str, str]] = []

        for nid in self._node_ids:
            node = self.project.nodes[nid]

            if compile_error:
                proposed.append((nid, node.name, ""))
                continue
            if pattern is None:
                proposed.append((nid, node.name, ""))
                continue

            try:
                new_name = pattern.sub(replace, node.name)
            except re.error as e:
                proposed.append((nid, node.name, f"Replace error: {e.msg}"))
                continue

            new_name = new_name.strip()
            reason = ""

            if not new_name:
                reason = "Name cannot be empty"
            else:
                # match the model's alphabet so the user sees the rejection in the preview row
                try:
                    self.project.validate_name(new_name)
                except ValueError as e:
                    reason = str(e)

            proposed.append((nid, new_name, reason))

        # ---- second pass: collision detection on (label, name) pairs ----

        outside_ids = set(self.project.nodes.keys()) - set(self._node_ids)
        outside_pairs = {
            (self.project.nodes[i].label, self.project.nodes[i].name)
            for i in outside_ids
        }

        proposed_pairs = Counter(
            (self.project.nodes[nid].label, new_name)
            for nid, new_name, reason in proposed
            if new_name and not reason
        )

        # ---- final validity + plan assembly ----

        invalid_count = 0
        self._plan = []

        for nid, new_name, base_reason in proposed:
            reason = base_reason
            label = self.project.nodes[nid].label

            if not reason:
                if (label, new_name) in outside_pairs:
                    reason = "Some nodes will clash paths"
                elif proposed_pairs.get((label, new_name), 0) > 1:
                    reason = "Some nodes will clash paths"

            original_name = self.project.nodes[nid].name
            unchanged = (not reason and new_name == original_name)

            card = self._cards[nid]
            card.update_plan(new_name, reason, unchanged=unchanged)

            if reason:
                invalid_count += 1
            elif not unchanged:
                self._plan.append((nid, new_name))

        # ---- status line ----

        if compile_error:
            self._status.setText(f"<span style='color:#e08b8b;'>{compile_error}</span>")
            ok_enabled = False
        elif invalid_count:
            self._status.setText(
                f"<span style='color:#e08b8b;'>{invalid_count} invalid row(s) - fix or rephrase before applying.</span>"
            )
            ok_enabled = False
        elif not self._plan:
            self._status.setText("No names will change.")
            ok_enabled = False
        else:
            self._status.setText(f"Will rename <b>{len(self._plan)}</b> node(s).")
            ok_enabled = True

        self._btns.button(QW.QDialogButtonBox.Ok).setEnabled(ok_enabled)

    def _on_accept(self) -> None:
        self.accept()
