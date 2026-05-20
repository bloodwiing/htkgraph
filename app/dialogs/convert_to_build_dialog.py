from __future__ import annotations

import difflib
import re

from PySide6 import QtGui as QG
from PySide6 import QtCore as QC
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QSize, QRectF, QTimer, QEvent

from .. import theme as _T
from ..core.model import (
    Project,
    Node,
    CommandSet,
    Interpreter,
)
from ..widgets.icons import app_icon as _icon
from ..widgets.code_editor import CompletingCodeEdit


# regexes that strip env-exports / variable assignments before similarity scoring
_BASH_NOISE = re.compile(r"^\s*(?:export\s+\w+=.*|\w+=.*)\s*$", re.MULTILINE)
_CMD_NOISE  = re.compile(r"^\s*set\s+\w+=.*$", re.MULTILINE | re.IGNORECASE)


def _normalise(body: str, interpreter: str) -> str:
    if interpreter == Interpreter.WINDOWS_CMD:
        cleaned = _CMD_NOISE.sub("", body)
    else:
        cleaned = _BASH_NOISE.sub("", body)

    # collapse repeated blank lines created by the stripping
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _content_similarity(script: str, candidate: str, interpreter: str) -> float:
    """
    0..1 score for how textually similar two bodies are after _normalise.
    uses SequenceMatcher.ratio, env-export lines are ignored before scoring
    """
    a = _normalise(script, interpreter)
    b = _normalise(candidate, interpreter)

    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0

    return difflib.SequenceMatcher(a=a, b=b, autojunk=False).ratio()


def _name_similarity(query: str, name: str) -> float:
    q = (query or "").strip().lower()
    n = (name or "").lower()

    if not q:
        return 0.0
    if q in n:
        # strong bias for substring matches, the user clearly knows part of the name
        return 1.0 + (1.0 - len(n) / max(len(n) + 1, 1))

    return difflib.SequenceMatcher(a=q, b=n, autojunk=False).ratio()


_ROLE_MATCH        = Qt.UserRole + 11
_ROLE_LOCK_OK      = Qt.UserRole + 12
_ROLE_DISPLAY_NAME = Qt.UserRole + 13
_ROLE_LOCK_TEXT    = Qt.UserRole + 14


class _CandidateDelegate(QW.QStyledItemDelegate):
    """
    per-row painter for the candidate list.
    paints a darkened "unmatched" wash on the right proportional to 1 - match,
    plus a left-edge warning stripe when the candidate's lock disagrees with the script's
    """

    def paint(self, painter: QG.QPainter, option: "QW.QStyleOptionViewItem", index: "QC.QModelIndex") -> None:
        painter.save()
        try:
            painter.setRenderHint(QG.QPainter.Antialiasing, False)

            r = QRectF(option.rect)
            selected = bool(option.state & QW.QStyle.State_Selected)

            # ---- base fill ----

            if selected:
                base = QG.QColor(_T.ACCENT_SOFT)
            elif option.state & QW.QStyle.State_MouseOver:
                base = QG.QColor(_T.BG_HOVER)
            else:
                base = QG.QColor(_T.BG_INPUT)
            painter.fillRect(r, base)

            # ---- match-bar overlay ----

            try:
                match = float(index.data(_ROLE_MATCH) or 0.0)
            except (TypeError, ValueError):
                match = 0.0
            match = max(0.0, min(match, 1.0))

            if match < 1.0:
                shaded_w = r.width() * (1.0 - match)
                if shaded_w >= 1.0:
                    overlay = QG.QColor(0, 0, 0, 75)
                    shaded = QRectF(r.right() - shaded_w, r.top(), shaded_w, r.height())
                    painter.fillRect(shaded, overlay)

            # ---- lock-mismatch stripe ----

            lock_ok = bool(index.data(_ROLE_LOCK_OK))
            if not lock_ok and index.data(_ROLE_LOCK_TEXT):
                stripe_w = 3.0
                stripe = QRectF(r.left(), r.top(), stripe_w, r.height())
                painter.fillRect(stripe, QG.QColor("#c89030"))

            # ---- text ----

            painter.setRenderHint(QG.QPainter.Antialiasing, True)

            font = QG.QFont()
            font.setPointSize(9)
            if selected:
                font.setBold(True)
            painter.setFont(font)
            fm = painter.fontMetrics()

            text_left = r.left() + 8
            text_right = r.right() - 8

            name = str(
                index.data(_ROLE_DISPLAY_NAME)
                or index.data(Qt.DisplayRole)
                or ""
            )
            lock_hint = str(index.data(_ROLE_LOCK_TEXT) or "")

            if lock_hint:
                hint_w = fm.horizontalAdvance(lock_hint)
                name_avail = max(0, int(text_right - text_left - hint_w - 12))

                painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
                painter.drawText(
                    QRectF(text_left, r.top(), name_avail, r.height()),
                    Qt.AlignVCenter | Qt.AlignLeft,
                    fm.elidedText(name, Qt.ElideMiddle, name_avail),
                )

                painter.setPen(QG.QPen(QG.QColor("#c89030")))
                painter.drawText(
                    QRectF(text_right - hint_w, r.top(), hint_w, r.height()),
                    Qt.AlignVCenter | Qt.AlignLeft,
                    lock_hint,
                )
            else:
                # int() floors so 99.6% reads as 99% - exact 100 takes a brighter green tint
                pct_int = int(match * 100)
                percent = f"{pct_int}% match"
                is_exact = pct_int >= 100

                # measure with the SAME font we'll paint with, bold glyphs are wider
                pct_font = QG.QFont(font)
                if is_exact:
                    pct_font.setBold(True)
                pct_fm = QG.QFontMetrics(pct_font)
                pct_w = pct_fm.horizontalAdvance(percent)
                name_avail = max(0, int(text_right - text_left - pct_w - 12))

                painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))
                painter.drawText(
                    QRectF(text_left, r.top(), name_avail, r.height()),
                    Qt.AlignVCenter | Qt.AlignLeft,
                    fm.elidedText(name, Qt.ElideMiddle, name_avail),
                )

                pct_color = QG.QColor("#6fc36f") if is_exact else QG.QColor(_T.FG_MUTED)
                painter.setPen(QG.QPen(pct_color))
                if is_exact:
                    painter.setFont(pct_font)
                painter.drawText(
                    QRectF(text_right - pct_w, r.top(), pct_w, r.height()),
                    Qt.AlignVCenter | Qt.AlignLeft,
                    percent,
                )
        finally:
            painter.restore()

    def sizeHint(self, option: "QW.QStyleOptionViewItem", index: "QC.QModelIndex") -> QSize:
        ROW_H = 40
        return QSize(0, ROW_H)


class ConvertToBuildDialog(QW.QDialog):
    def __init__(
        self,
        project: Project,
        node: Node,
        candidates: list[CommandSet],
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self.project = project
        self.node = node

        # caller pre-filtered to matching interpreter, store for the diff pane labels
        self._interpreter = node.script_interpreter or Interpreter.WSL_BASH

        # pre-compute content scores so search-bar churn doesn't re-walk every body
        self._candidates = list(candidates)
        self._content_scores: dict[str, float] = {
            cs.id: _content_similarity(node.script or "", cs.body or "", self._interpreter)
            for cs in self._candidates
        }
        self._chosen_id: str | None = None

        self.setWindowTitle("Convert script node to build node")
        self.setWindowIcon(_icon("node_dna"))
        self.resize(960, 620)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(8)

        intro = QW.QLabel(
            "Pick the build set that should replace this node's "
            "current script. The list below is ranked by content "
            "similarity until you type a search query - then it "
            "re-ranks by name (the displayed % match still reflects "
            "content similarity). The right pane shows a diff between "
            "the selected build set and your script. "
            "<i>Env-var / variable lines are ignored during ranking.</i>"
        )
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        v.addWidget(intro)

        splitter = QW.QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(6)

        # ---- left pane ----

        left_wrap = QW.QFrame()
        lw = QW.QVBoxLayout(left_wrap)
        lw.setContentsMargins(0, 0, 0, 0)
        lw.setSpacing(6)

        self._search = QW.QLineEdit()
        self._search.setPlaceholderText("Search by name...")
        self._search.textChanged.connect(self._on_search_changed)
        lw.addWidget(self._search)

        self._list = QW.QListWidget()
        self._list.setStyleSheet(
            f"QListWidget {{ background: {_T.BG_INPUT}; border: 1px solid {_T.BORDER}; }}"
        )
        self._candidate_delegate = _CandidateDelegate(self._list)
        self._list.setItemDelegate(self._candidate_delegate)

        # uniform row heights so the delegate's sizeHint applies consistently
        self._list.setUniformItemSizes(True)
        self._list.setMouseTracking(True)
        self._list.currentItemChanged.connect(self._on_selection_changed)

        # double-click commits the selection - natural for picking from a list
        self._list.itemDoubleClicked.connect(lambda _i: self.accept())
        lw.addWidget(self._list, 1)

        # escape hatch: spawn a fresh build set seeded with the node's current script body
        b_new = QW.QPushButton(_icon("add"), "  Create new build set...")
        b_new.setIconSize(QSize(16, 16))
        b_new.setMinimumHeight(28)
        b_new.setToolTip(
            "None of the candidates fit? Create a new build set "
            "from this node's current script body."
        )
        b_new.clicked.connect(self._on_create_new_build_set)
        lw.addWidget(b_new)
        splitter.addWidget(left_wrap)

        # ---- right pane (diff view) ----

        right_wrap = QW.QFrame()
        rw = QW.QVBoxLayout(right_wrap)
        rw.setContentsMargins(0, 0, 0, 0)
        rw.setSpacing(6)

        preview_lbl = QW.QLabel(
            "<b>Preview</b>: green rows = added by the chosen build "
            "set, red rows = present in your script but missing here. "
            "<i>Diff markers (+/-) are decoration only.</i>"
        )
        # wrap, otherwise rich-text labels refuse to shrink past their single-line width and anchor the splitter
        preview_lbl.setWordWrap(True)
        rw.addWidget(preview_lbl)

        # ---- wrap toggle ----

        ctrl_row = QW.QHBoxLayout()
        ctrl_row.setContentsMargins(0, 0, 0, 0)
        ctrl_row.setSpacing(8)
        ctrl_row.addStretch(1)

        self._wrap_cb = QW.QCheckBox("Word wrap")
        self._wrap_cb.setChecked(True)
        self._wrap_cb.toggled.connect(self._on_wrap_toggled)
        ctrl_row.addWidget(self._wrap_cb)
        rw.addLayout(ctrl_row)

        # ---- diff editor ----

        self._diff_editor = CompletingCodeEdit()
        self._diff_editor.setStyleSheet(f"""
            QPlainTextEdit {{
                background: {_T.BG_CANVAS};
                border: 1px solid {_T.BORDER_SOFT};
                font-family: 'Cascadia Mono', Consolas, 'JetBrains Mono', 'Courier New';
                font-size: 10pt;
            }}
        """)
        self._diff_editor.setReadOnly(True)

        # hide the line-number gutter so it doesn't compete with the diff cues
        self._diff_editor.set_show_line_numbers(False)

        # respect the checkbox at construction time, wrap helps when long pipes scroll horizontally
        self._diff_editor.set_word_wrap(self._wrap_cb.isChecked())

        self._diff_editor.set_path_provider(None)

        # suppress the active-row highlight, otherwise it would paint over the first line's diff tint
        self._diff_editor._show_active_row = False

        # captured by _render_diff, consumed by _refresh_diff_overlays so layout shifts can rebuild
        self._diff_block_tags: dict[int, str] = {}

        # documentSizeChanged fires when the doc's overall size shifts, but per-block line counts are lazy.
        # defer via singleShot so the event loop settles per-block layouts before we read them
        self._diff_refresh_pending = False
        self._diff_editor.document().documentLayout().documentSizeChanged.connect(
            self._schedule_diff_refresh
        )

        # viewport resize covers the case where Qt routes wrap-mode changes through resize rather than docSize
        self._diff_editor.viewport().installEventFilter(self)
        rw.addWidget(self._diff_editor, 1)
        splitter.addWidget(right_wrap)

        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        v.addWidget(splitter, 1)

        # ---- buttons ----

        btns = QW.QDialogButtonBox(QW.QDialogButtonBox.Ok | QW.QDialogButtonBox.Cancel)
        btns.button(QW.QDialogButtonBox.Ok).setText("Convert")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        _T.style_cancel_button(btns.button(QW.QDialogButtonBox.Cancel))
        v.addWidget(btns)
        self._btns = btns

        # pre-laid splitter ratio for first show, user can drag from there
        splitter.setSizes([320, 600])
        self._rebuild_list("")

        if self._list.count() > 0:
            self._list.setCurrentRow(0)
        else:
            self._btns.button(QW.QDialogButtonBox.Ok).setEnabled(False)

    # ---- public ----

    def chosen_command_set_id(self) -> str | None:
        return self._chosen_id

    # ---- list management ----

    def _on_search_changed(self, text: str) -> None:
        self._rebuild_list(text)
        if self._list.count() > 0:
            self._list.setCurrentRow(0)

    def _on_create_new_build_set(self) -> None:
        """
        spawns a fresh CommandSet seeded with the node's current body and accepts the dialog.
        skips the diff workflow since the user's intent is "make a new set matching what I have"
        """
        name, ok = QW.QInputDialog.getText(
            self,
            "New build set",
            "Name for the new build set:",
        )
        if not ok:
            return

        name = (name or "").strip()
        if not name:
            return

        existing = {cs.name for cs in self.project.command_sets.values()}
        if name in existing:
            QW.QMessageBox.warning(
                self,
                "Already exists",
                f"A build set named '{name}' already exists.",
            )
            return

        # carry the script node's lock onto the new set so the serialisation guarantee survives the conversion
        cs = CommandSet(
            name=name,
            body=self.node.script or "",
            interpreter=self._interpreter,
            lock=(getattr(self.node, "script_lock", "") or ""),
        )
        self.project.command_sets[cs.id] = cs

        # save now so the new set survives even if the user closes before triggering another save
        self.project.save()

        self._chosen_id = cs.id
        self.accept()

    def _on_wrap_toggled(self, on: bool) -> None:
        self._diff_editor.set_word_wrap(bool(on))
        self._schedule_diff_refresh()

    def _rebuild_list(self, query: str) -> None:
        """
        re-ranks and repopulates the candidate list.
        empty query sorts by content similarity, otherwise by name match.
        lock-matching candidates win over equally-scored mismatches, name is the stable tail
        """
        q = (query or "").strip()
        script_lock = (getattr(self.node, "script_lock", "") or "").strip()

        def _lock_match(cs: CommandSet) -> bool:
            return (getattr(cs, "lock", "") or "").strip() == script_lock

        # sort_score drives ordering, match_score is what the row's "XX% match" label reads
        # (match_score always tracks content similarity regardless of sort mode)
        scored: list[tuple[float, float, bool, CommandSet]] = []
        for cs in self._candidates:
            content_score = self._content_scores.get(cs.id, 0.0)
            sort_score = _name_similarity(q, cs.name) if q else content_score
            scored.append((sort_score, content_score, _lock_match(cs), cs))

        # negate score for highest-first, 0 if lock-match else 1, then case-folded name
        scored.sort(key=lambda t: (-t[0], 0 if t[2] else 1, t[3].name.lower()))

        self._list.clear()
        for _sort_score, match_score, lock_ok, cs in scored:
            existing_lock = (getattr(cs, "lock", "") or "").strip()
            lock_text = ""
            if not lock_ok:
                lock_text = f"lock: {existing_lock or 'none'} != {script_lock or 'none'}"

            it = QW.QListWidgetItem(cs.name)
            it.setData(Qt.UserRole, cs.id)
            it.setData(_ROLE_MATCH, float(match_score))
            it.setData(_ROLE_DISPLAY_NAME, cs.name)
            it.setData(_ROLE_LOCK_OK, lock_ok)
            it.setData(_ROLE_LOCK_TEXT, lock_text)

            # tooltip floors the percentage same as the row label, so 99.6% reads as 99%
            tip_lines = [f"{cs.name} - {int(match_score * 100)}% match"]
            if lock_text:
                tip_lines.append(f"Lock mismatch - {lock_text}")
            it.setToolTip("\n".join(tip_lines))
            self._list.addItem(it)

    # ---- diff rendering ----

    def _on_selection_changed(
        self,
        current: QW.QListWidgetItem | None,
        _previous,
    ) -> None:
        if current is None:
            self._chosen_id = None
            self._diff_editor.setPlainText("")
            self._diff_editor.setExtraSelections([])
            self._btns.button(QW.QDialogButtonBox.Ok).setEnabled(False)
            return

        cs_id = current.data(Qt.UserRole)
        self._chosen_id = cs_id
        self._btns.button(QW.QDialogButtonBox.Ok).setEnabled(bool(cs_id))

        cs = next((c for c in self._candidates if c.id == cs_id), None)
        if cs is None:
            self._diff_editor.setPlainText("")
            self._diff_editor.setExtraSelections([])
            return

        # sync interpreter so the highlighter colours the preview correctly
        try:
            self._diff_editor.set_interpreter(cs.interpreter or Interpreter.WSL_BASH)
        except Exception:
            pass

        self._render_diff(self.node.script or "", cs.body or "")

    def _render_diff(self, script: str, candidate: str) -> None:
        editor = self._diff_editor
        a_lines = (script or "").splitlines()
        b_lines = (candidate or "").splitlines()

        # pre-compute which lines change so we can build display text and selection ranges in one pass
        sm = difflib.SequenceMatcher(a=a_lines, b=b_lines, autojunk=False)

        display_lines: list[str] = []
        line_tags: list[str] = []

        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                for line in b_lines[j1:j2]:
                    display_lines.append(line)
                    line_tags.append("same")

            elif tag == "replace":
                # show removed first then added so the change reads visually local
                for line in a_lines[i1:i2]:
                    display_lines.append("- " + line)
                    line_tags.append("removed")

                for line in b_lines[j1:j2]:
                    display_lines.append("+ " + line)
                    line_tags.append("added")

            elif tag == "delete":
                for line in a_lines[i1:i2]:
                    display_lines.append("- " + line)
                    line_tags.append("removed")
                    
            elif tag == "insert":
                for line in b_lines[j1:j2]:
                    display_lines.append("+ " + line)
                    line_tags.append("added")

        text = "\n".join(display_lines)
        editor.setPlainText(text)

        # capture per-block intent, the overlay refresh consumes this every time the layout shifts
        self._diff_block_tags = {
            idx: tag for idx, tag in enumerate(line_tags) if tag != "same"
        }

        # empty diff means the bodies are identical, render verbatim with no overlay
        if not self._diff_block_tags:
            editor.setPlainText(candidate or "")
            editor._frozen_overlay_sels = []
            editor.setExtraSelections([])
            return

        self._refresh_diff_overlays()

        # reset scroll so each new selection lands at the top of the preview
        cur = editor.textCursor()
        cur.movePosition(QG.QTextCursor.Start)
        editor.setTextCursor(cur)

    def _schedule_diff_refresh(self) -> None:
        if self._diff_refresh_pending:
            return

        self._diff_refresh_pending = True
        QTimer.singleShot(0, self._do_deferred_diff_refresh)

    def _do_deferred_diff_refresh(self) -> None:
        self._diff_refresh_pending = False
        self._refresh_diff_overlays()

    def eventFilter(self, obj: "QC.QObject", event: "QC.QEvent"):
        if obj is self._diff_editor.viewport() and event.type() == QEvent.Type.Resize:
            self._schedule_diff_refresh()
        return super().eventFilter(obj, event)

    def _refresh_diff_overlays(self) -> None:
        """
        rebuilds the per-wrap-row ExtraSelections from _diff_block_tags so backgrounds cover every visual row.
        overlays land on the editor's _frozen_overlay_sels channel so they survive cursor moves
        """
        editor = self._diff_editor

        if not self._diff_block_tags:
            editor._frozen_overlay_sels = []
            try:
                editor._highlight_current_line()
            except Exception:
                editor.setExtraSelections([])
            return

        red_bg = QG.QColor("#4a1f1f")
        green_bg = QG.QColor("#1f4a22")
        sels: list[QW.QTextEdit.ExtraSelection] = []
        doc = editor.document()

        for idx, tag in self._diff_block_tags.items():
            block = doc.findBlockByNumber(idx)
            if not block.isValid():
                continue

            bg = red_bg if tag == "removed" else green_bg

            # FullWidthSelection only paints the visual row containing the cursor anchor.
            # for word-wrapped blocks we emit one ExtraSelection per row, anchored at the row's text start
            layout = block.layout()
            block_pos = block.position()
            line_count = layout.lineCount() if layout is not None else 0

            if line_count <= 1:
                sel = QW.QTextEdit.ExtraSelection()
                fmt = QG.QTextCharFormat()
                fmt.setBackground(bg)
                fmt.setProperty(QG.QTextFormat.FullWidthSelection, True)
                sel.format = fmt
                sel.cursor = QG.QTextCursor(block)
                sels.append(sel)
            else:
                for i in range(line_count):
                    line = layout.lineAt(i)
                    cur = QG.QTextCursor(editor.document())
                    cur.setPosition(block_pos + line.textStart())

                    sel = QW.QTextEdit.ExtraSelection()
                    fmt = QG.QTextCharFormat()
                    fmt.setBackground(bg)
                    fmt.setProperty(QG.QTextFormat.FullWidthSelection, True)
                    sel.format = fmt
                    sel.cursor = cur
                    sels.append(sel)

        editor._frozen_overlay_sels = sels
        try:
            editor._highlight_current_line()
        except Exception:
            editor.setExtraSelections(sels)
