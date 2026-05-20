from __future__ import annotations

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QRectF, QSize

from ..core.model import (
    Project,
    Node,
    BuildState,
    TestState,
)
from ..core import run_history
from ..core.run_history import RunHistoryEntry
from ..widgets.icons import app_icon as _icon
from ..widgets.inspector import _StatusPill, _format_duration
from .. import theme as _T


_ROW_H                = 56
_SCRIPT_OUT_LINES_MAX = 2
_SCRIPT_OUT_LINE_H    = 14
_SCRIPT_OUT_GAP       = 4
_ROW_PAD              = 1
_RIBBON_W             = 8


def _script_output_line_count(entry: RunHistoryEntry) -> int:
    if getattr(entry, "node_kind", "build") != "script":
        return 0

    raw = (getattr(entry, "script_output", "") or "").rstrip()
    if not raw:
        return 0

    lines = [ln for ln in raw.splitlines() if ln.strip()]
    return min(_SCRIPT_OUT_LINES_MAX, len(lines))


def _row_height_for(entry: RunHistoryEntry) -> int:
    n = _script_output_line_count(entry)

    if n <= 0:
        return _ROW_H

    return _ROW_H + _SCRIPT_OUT_GAP + n * _SCRIPT_OUT_LINE_H


def _build_color_for_exit(exit_code: int | None) -> tuple[str, str, str]:
    """
    maps a build's exit code to (state, color, pretty label).
    None means the build phase didn't run as a process (typically a manual node)
    """
    if exit_code is None:
        return BuildState.MANUAL, _T.STATUS_MANUAL, "Manual"
    if exit_code == 0:
        return BuildState.OK, _T.STATUS_OK, "Built OK"

    return BuildState.FAILED, _T.STATUS_FAILED, "Build failed"


def _test_color_for_exit(
    exit_code: int | None,
    accuracy: float | None,
) -> tuple[str, str, str]:
    """
    test-phase counterpart to _build_color_for_exit.
    None exit + non-None accuracy is treated as OK to keep legacy snapshots usable
    """
    if exit_code is not None:
        if exit_code == 0:
            return TestState.OK, _T.STATUS_OK, "Test passed"
        return TestState.FAILED, _T.STATUS_TEST_FAILED, "Test failed"

    if accuracy is not None:
        return TestState.OK, _T.STATUS_OK, "Test passed"

    return TestState.NONE, _T.STATUS_NEW, ""


class _RevisionCard(QW.QWidget):
    def __init__(self, entry: RunHistoryEntry, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self._entry = entry
        self._selected = False

        self.setMinimumHeight(_row_height_for(entry))
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)

    def update_entry(self, entry: RunHistoryEntry) -> None:
        self._entry = entry
        self.update()

    def set_selected(self, selected: bool) -> None:
        if self._selected == selected:
            return

        self._selected = selected
        self.update()

    def paintEvent(self, _e):
        e = self._entry
        is_script = (getattr(e, "node_kind", "build") == "script")

        bs, b_color_hex, b_pretty = _build_color_for_exit(e.exit_code)

        if is_script:
            # script revs never carry a test phase, ribbon takes its cue from build alone
            ts, t_color_hex, t_pretty = TestState.NONE, _T.STATUS_NEW, ""

            if bs == BuildState.OK:
                b_pretty = "Ran OK"
            elif bs == BuildState.FAILED:
                b_pretty = "Run failed"
        else:
            ts, t_color_hex, t_pretty = _test_color_for_exit(e.test_exit_code, e.accuracy)

        # loudest colour drives the ribbon, same priority order as graph_canvas._node_primary_color
        if ts in (TestState.FAILED,) and bs == BuildState.OK:
            ribbon_hex = t_color_hex
        else:
            ribbon_hex = b_color_hex

        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        rect = self.rect().adjusted(_ROW_PAD, _ROW_PAD, -_ROW_PAD, -_ROW_PAD)
        radius = 8.0

        # ---- body: BG_PANEL base + horizontal glow gradient picking up the ribbon colour ----

        ribbon = QG.QColor(ribbon_hex)
        glow_strong = QG.QColor(ribbon.red(), ribbon.green(), ribbon.blue(), 100)
        glow_mid    = QG.QColor(ribbon.red(), ribbon.green(), ribbon.blue(), 28)

        body_grad = QG.QLinearGradient(rect.left(), 0, rect.right(), 0)
        body_grad.setColorAt(0.0, glow_strong)
        body_grad.setColorAt(0.45, glow_mid)
        body_grad.setColorAt(1.0, QG.QColor(0, 0, 0, 0))

        p.setPen(Qt.NoPen)
        p.setBrush(QG.QBrush(QG.QColor(_T.BG_PANEL)))
        p.drawRoundedRect(rect, radius, radius)
        p.setBrush(QG.QBrush(body_grad))
        p.drawRoundedRect(rect, radius, radius)

        # ---- left status ribbon (clipped to share body's rounded left edge) ----

        ribbon_full = QG.QPainterPath()
        ribbon_full.addRoundedRect(rect, radius, radius)

        clip = QG.QPainterPath()
        clip.addRect(QRectF(rect.left(), rect.top(), _RIBBON_W, rect.height()))
        ribbon_path = ribbon_full.intersected(clip)

        ribbon_grad = QG.QLinearGradient(0, rect.top(), 0, rect.bottom())
        ribbon_grad.setColorAt(0.0, ribbon.lighter(135))
        ribbon_grad.setColorAt(0.5, ribbon)
        ribbon_grad.setColorAt(1.0, ribbon.darker(115))

        p.setBrush(QG.QBrush(ribbon_grad))
        p.drawPath(ribbon_path)

        # ---- selection/hover ring (hugs card silhouette, QListWidget chrome stripped) ----

        if self._selected:
            p.setPen(QG.QPen(QG.QColor(_T.SEL_RING), 2))
        else:
            p.setPen(QG.QPen(QG.QColor(_T.BORDER_SOFT), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, radius, radius)

        # ---- title (timestamp) ----

        title_font = QG.QFont()
        title_font.setBold(True)
        title_font.setPointSize(10)
        p.setFont(title_font)
        p.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))

        title_rect = QRectF(
            rect.left() + _RIBBON_W + 8,
            rect.top() + 4,
            rect.width() - _RIBBON_W - 12,
            20,
        )
        p.drawText(title_rect, Qt.AlignVCenter | Qt.AlignLeft, e.time_str)

        # ---- subtitle (pretty status + extras) ----

        sub_bits: list[str] = []
        sub_bits.append(b_pretty)

        if e.exit_code is not None and e.exit_code != 0:
            sub_bits.append(f"exit {e.exit_code}")
        if e.build_duration is not None:
            sub_bits.append(_format_duration(e.build_duration))

        if t_pretty:
            sub_bits.append(t_pretty)
            if e.accuracy is not None:
                sub_bits.append(f"{e.accuracy:.2f}%")
            if e.test_duration is not None:
                sub_bits.append(_format_duration(e.test_duration))

        sub_bits.append(f"{e.file_count} file(s)")

        sub_font = QG.QFont()
        sub_font.setPointSize(8)
        p.setFont(sub_font)
        p.setPen(QG.QPen(QG.QColor(_T.FG_SECONDARY)))

        sub_rect = QRectF(
            rect.left() + _RIBBON_W + 8,
            rect.top() + 24,
            rect.width() - _RIBBON_W - 12,
            18,
        )
        p.drawText(sub_rect, Qt.AlignVCenter | Qt.AlignLeft, "  |  ".join(sub_bits))

        # ---- script output tail (script revs only) ----

        n_show = _script_output_line_count(e)
        if n_show > 0:
            non_empty = [ln for ln in e.script_output.rstrip().splitlines() if ln.strip()]
            shown = non_empty[:n_show]
            if len(non_empty) > n_show:
                shown[-1] = shown[-1] + "  ..."

            tail_font = QG.QFont()
            tail_font.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
            tail_font.setPointSize(8)
            p.setFont(tail_font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))

            # anchored under the subtitle row plus the gap baked into _row_height_for
            tail_top  = rect.top() + 42 + _SCRIPT_OUT_GAP
            tail_left = rect.left() + _RIBBON_W + 8
            tail_w    = rect.width() - _RIBBON_W - 12

            for i, line in enumerate(shown):
                p.drawText(
                    QRectF(tail_left, tail_top + i * _SCRIPT_OUT_LINE_H, tail_w, _SCRIPT_OUT_LINE_H),
                    Qt.AlignVCenter | Qt.AlignLeft,
                    p.fontMetrics().elidedText(line, Qt.ElideRight, int(tail_w)),
                )

        p.end()


class TimeMachineDialog(QW.QDialog):
    def __init__(self, project: Project, node: Node, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project
        self.node = node

        self.setWindowTitle(f"Time machine - {node.name}")
        self.setWindowIcon(_icon("time_machine"))
        self.resize(900, 560)

        self._restored_rev: str | None = None

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(10)

        info = QW.QLabel(
            "Pick a past run to restore. The node's generated files and "
            "run metadata (exit code, accuracy, console tails) will be "
            "replaced with the selected revision. Manual files are "
            "untouched."
        )
        info.setWordWrap(True)
        info.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        v.addWidget(info)

        split = QW.QSplitter(Qt.Horizontal)
        v.addWidget(split, 1)

        # ---- left: list of revs ----

        left = QW.QWidget()
        ll = QW.QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)

        self.list = QW.QListWidget()
        self.list.setSelectionMode(QW.QListWidget.SingleSelection)
        self.list.setUniformItemSizes(False)
        self.list.setSpacing(0)

        # strip default row chrome, card paints its own selection ring so it hugs the rounded silhouette
        self.list.setStyleSheet(f"""
            QListWidget {{
                background: {_T.BG_APP};
                border: 1px solid {_T.BORDER};
                border-radius: 6px;
                padding: 2px;
            }}
            QListWidget::item {{
                background: transparent;
                border: 0;
                padding: 0;
            }}
            QListWidget::item:selected {{ background: transparent; }}
            QListWidget::item:hover    {{ background: transparent; }}
        """)
        self.list.currentItemChanged.connect(self._on_select)
        ll.addWidget(self.list, 1)
        split.addWidget(left)

        # ---- right: preview pane ----

        right = QW.QWidget()
        rl = QW.QVBoxLayout(right)
        rl.setContentsMargins(8, 0, 0, 0)
        rl.setSpacing(8)

        self._header = QW.QLabel("")
        self._header.setStyleSheet(
            f"color: {_T.FG_PRIMARY}; font-size: 14px; font-weight: 600;"
        )
        rl.addWidget(self._header)

        self._sub = QW.QLabel("")
        self._sub.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        rl.addWidget(self._sub)

        # ---- status pills ----

        pills_form = QW.QFormLayout()
        pills_form.setContentsMargins(0, 4, 0, 4)
        pills_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._build_pill = _StatusPill()

        # stashed so script revs can repurpose it as "Run status"
        self._build_pill_label = QW.QLabel("Build status:")
        pills_form.addRow(self._build_pill_label, self._build_pill)

        self._test_pill = _StatusPill()
        self._test_pill_label = QW.QLabel("Test status:")
        pills_form.addRow(self._test_pill_label, self._test_pill)
        rl.addLayout(pills_form)

        # ---- stdout / stderr / script output tails ----

        f = QG.QFont()
        f.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        f.setPointSize(9)

        rl.addWidget(QW.QLabel("stdout (tail):"))
        self.stdout_view = QW.QPlainTextEdit()
        self.stdout_view.setReadOnly(True)
        self.stdout_view.setFont(f)
        rl.addWidget(self.stdout_view, 1)

        rl.addWidget(QW.QLabel("stderr (tail):"))
        self.stderr_view = QW.QPlainTextEdit()
        self.stderr_view.setReadOnly(True)
        self.stderr_view.setFont(f)
        rl.addWidget(self.stderr_view, 1)

        # script-output preview, only visible for script revs
        self._script_output_label = QW.QLabel("Script output (tail):")
        rl.addWidget(self._script_output_label)
        self._script_output_view = QW.QPlainTextEdit()
        self._script_output_view.setReadOnly(True)
        self._script_output_view.setFont(f)
        rl.addWidget(self._script_output_view, 1)

        # ---- files list ----

        rl.addWidget(QW.QLabel("Files:"))
        self._files_label = QW.QLabel("")
        self._files_label.setWordWrap(True)
        self._files_label.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        self._files_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        rl.addWidget(self._files_label)

        split.addWidget(right)
        split.setSizes([320, 560])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)

        # ---- bottom buttons ----

        bottom = QW.QHBoxLayout()

        self._restore_btn = QW.QPushButton(_icon("time_machine"), "Restore selected revision")
        self._restore_btn.clicked.connect(self._on_restore)
        self._restore_btn.setEnabled(False)

        self._delete_btn = QW.QPushButton(_icon("delete"), "Delete revision")
        self._delete_btn.clicked.connect(self._on_delete)
        self._delete_btn.setEnabled(False)

        bottom.addWidget(self._restore_btn)
        bottom.addWidget(self._delete_btn)
        bottom.addStretch()

        b_close = QW.QPushButton("Close")
        b_close.clicked.connect(self.reject)
        bottom.addWidget(b_close)
        v.addLayout(bottom)

        self._refresh()

    def restored_rev(self) -> str | None:
        return self._restored_rev

    # ---- helpers ----

    def _refresh(self) -> None:
        self.list.clear()

        entries = run_history.list_history(self.project, self.node)

        if not entries:
            it = QW.QListWidgetItem("(no history yet - runs will appear here)")
            it.setFlags(Qt.NoItemFlags)
            it.setForeground(QG.QColor(_T.FG_MUTED))
            self.list.addItem(it)

            self._restore_btn.setEnabled(False)
            self._delete_btn.setEnabled(False)
            self._set_preview(None)
            return

        for e in entries:
            it = QW.QListWidgetItem()
            it.setData(Qt.UserRole, e.rev)
            it.setSizeHint(QSize(0, _row_height_for(e) + _ROW_PAD))
            self.list.addItem(it)

            card = _RevisionCard(e)
            self.list.setItemWidget(it, card)

        self.list.setCurrentRow(0)

    def _on_select(self, cur: QW.QListWidgetItem | None, _prev: QW.QListWidgetItem | None) -> None:
        # repaint every card so the selection ring follows the user's pick
        for i in range(self.list.count()):
            it = self.list.item(i)
            w = self.list.itemWidget(it)
            if isinstance(w, _RevisionCard):
                w.set_selected(it is cur)

        if cur is None or not cur.flags() & Qt.ItemIsSelectable:
            self._restore_btn.setEnabled(False)
            self._delete_btn.setEnabled(False)
            self._set_preview(None)
            return

        rev = cur.data(Qt.UserRole)

        for e in run_history.list_history(self.project, self.node):
            if e.rev == rev:
                self._set_preview(e)
                self._restore_btn.setEnabled(True)
                self._delete_btn.setEnabled(True)
                return

        self._set_preview(None)

    def _set_preview(self, entry: RunHistoryEntry | None) -> None:
        if entry is None:
            self._header.setText("")
            self._sub.setText("Select a revision on the left to preview it.")
            self._build_pill.set_state("", _T.STATUS_NEW, "")
            self._test_pill.set_state("", _T.STATUS_NEW, "")
            self.stdout_view.setPlainText("")
            self.stderr_view.setPlainText("")
            self._files_label.setText("(none)")
            self._script_output_view.setPlainText("")
            self._script_output_label.setVisible(False)
            self._script_output_view.setVisible(False)
            self._test_pill_label.setVisible(True)
            self._test_pill.setVisible(True)
            return

        self._header.setText(entry.time_str)
        self._sub.setText(f"{entry.file_count} file(s) captured  |  rev = {entry.rev}")

        is_script = (getattr(entry, "node_kind", "build") == "script")

        # ---- build pill ----

        bs, b_color, b_pretty = _build_color_for_exit(entry.exit_code)

        if is_script:
            if bs == BuildState.OK:
                b_pretty = "Ran OK"
            elif bs == BuildState.FAILED:
                b_pretty = "Run failed"
            self._build_pill_label.setText("Run status:")
        else:
            self._build_pill_label.setText("Build status:")

        b_extras: list[str] = []
        if entry.exit_code is not None and entry.exit_code != 0:
            b_extras.append(f"exit code {entry.exit_code}")
        if entry.build_duration is not None:
            b_extras.append(_format_duration(entry.build_duration))

        self._build_pill.set_state(b_pretty, b_color, "  |  ".join(b_extras))

        # ---- test pill ----

        if is_script:
            self._test_pill_label.setVisible(False)
            self._test_pill.setVisible(False)
        else:
            self._test_pill_label.setVisible(True)
            self._test_pill.setVisible(True)

            ts, t_color, t_pretty = _test_color_for_exit(entry.test_exit_code, entry.accuracy)

            if not t_pretty:
                self._test_pill.set_state("(no test phase)", _T.STATUS_NEW, "")
            else:
                t_extras: list[str] = []
                if entry.accuracy is not None:
                    t_extras.append(f"{entry.accuracy:.2f}%")
                if entry.test_exit_code is not None and entry.test_exit_code != 0:
                    t_extras.append(f"exit code {entry.test_exit_code}")
                if entry.test_duration is not None:
                    t_extras.append(_format_duration(entry.test_duration))

                self._test_pill.set_state(t_pretty, t_color, "  |  ".join(t_extras))

        # ---- script output preview ----

        captured = getattr(entry, "script_output", "") or ""
        show_script_out = is_script and bool(captured.strip())

        self._script_output_label.setVisible(show_script_out)
        self._script_output_view.setVisible(show_script_out)

        if show_script_out:
            self._script_output_view.setPlainText(captured)
        else:
            self._script_output_view.setPlainText("")

        self.stdout_view.setPlainText(entry.stdout_tail or "")
        self.stderr_view.setPlainText(entry.stderr_tail or "")
        self._files_label.setText(", ".join(entry.files) if entry.files else "(none)")

    def _selected_rev(self) -> str | None:
        it = self.list.currentItem()

        if it is None or not (it.flags() & Qt.ItemIsSelectable):
            return None

        return it.data(Qt.UserRole)

    # ---- actions ----

    def _on_restore(self) -> None:
        rev = self._selected_rev()
        if not rev:
            return

        confirmed = QW.QMessageBox.question(
            self,
            "Restore revision",
            "Restore this revision?\n\n"
            "Current generated files will be replaced with the snapshot, "
            "and run metadata (exit code, accuracy, console tails) will "
            "be reapplied. Manual files are kept.",
        )
        if confirmed != QW.QMessageBox.Yes:
            return

        entry = run_history.restore_run(self.project, self.node, rev)
        if entry is None:
            QW.QMessageBox.warning(
                self,
                "Restore failed",
                "Couldn't read this revision. It may have been corrupted or removed.",
            )
            return

        self._restored_rev = rev
        self.accept()

    def _on_delete(self) -> None:
        rev = self._selected_rev()
        if not rev:
            return

        confirmed = QW.QMessageBox.question(
            self, "Delete revision", "Delete this revision permanently?"
        )
        if confirmed != QW.QMessageBox.Yes:
            return

        run_history.delete_rev(self.project, self.node, rev)
        self._refresh()
