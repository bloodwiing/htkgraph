from __future__ import annotations

import copy
import hashlib
from typing import Any, Callable

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt

from ..core.model import (
    Project,
    Node,
    CommandSet,
    BuildState,
    Interpreter,
    NodeKind,
    TestState,
)
from ..widgets.code_editor import CompletingCodeEdit, DIR_PLACEHOLDERS
from ..widgets.graph_canvas import _node_primary_color
from ..widgets.icons import app_icon as _icon


# built-ins that resolve to project/shared/node dirs rather than user-defined File IDs
_BUILTIN_PLACEHOLDERS = {"NODE_DIR", "NODE_NAME", "PROJECT_DIR", "SHARED_DIR"}

# matches CompletingCodeEdit's default, kept here so we can short-circuit the listdir walk
_MAX_PATH_AUTOCOMPLETE = 500


def _file_id_color_hex(project: Project, file_id: str) -> str:
    """
    stable hex colour for a File-ID badge.
    honours rule.color override when set, otherwise hashes the ID name for a consistent tint
    """
    rule = project.file_ids.get(file_id) if project is not None else None
    if rule is not None:
        override = (getattr(rule, "color", "") or "").strip()
        if override:
            c = QG.QColor(override)
            if c.isValid():
                return c.name()

    palette = (
        "#a3b18a", "#8aa3b1", "#c19a6b", "#9a4f7e", "#7a8e6c",
        "#7a6c8e", "#8e7a6c", "#6c8e7a", "#a16207", "#5b7d3a",
        "#a04848", "#9aa3a5",
    )
    h = int(hashlib.md5(file_id.encode("utf-8")).hexdigest()[:6], 16)
    return palette[h % len(palette)]


def _readable_text_color(bg_hex: str) -> str:
    c = QG.QColor(bg_hex)
    if not c.isValid():
        return "#ffffff"

    # rec.601 luma is good enough for foreground-contrast picking
    luma = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
    return "#111111" if luma > 160 else "#ffffff"


def _make_badge(
    text: str,
    bg_hex: str,
    *,
    italic: bool = False,
    darkened: bool = False,
    tooltip: str = "",
) -> QW.QLabel:
    """
    small round-end pill QLabel for the References / Used-by strip.
    italic + darkened together signal an invalid/unknown badge (stale File ID, disabled node)
    """
    if darkened:
        # knock saturation/lightness back by mixing 1:2 with #2a2a2a so the chip reads as deactivated
        base = QG.QColor(bg_hex)
        dark = QG.QColor("#2a2a2a")
        if base.isValid():
            mixed = QG.QColor(
                (base.red() + dark.red() * 2) // 3,
                (base.green() + dark.green() * 2) // 3,
                (base.blue() + dark.blue() * 2) // 3,
            )
            bg_hex = mixed.name()

    fg_hex = _readable_text_color(bg_hex)
    if darkened:
        fg_hex = "#a8a8a8"

    lbl = QW.QLabel(text)
    if tooltip:
        lbl.setToolTip(tooltip)

    style_parts = [
        f"background: {bg_hex}",
        f"color: {fg_hex}",
        "padding: 0px 7px",
        "min-height: 16px",
        "max-height: 16px",
        "border-radius: 8px",
        "font-weight: 600",
        "font-size: 10px",
    ]
    if italic:
        style_parts.append("font-style: italic")

    lbl.setStyleSheet("QLabel { " + "; ".join(style_parts) + "; }")
    lbl.setAlignment(Qt.AlignVCenter | Qt.AlignHCenter)

    return lbl


class _BadgeStrip(QW.QScrollArea):
    """
    horizontal-only scroll strip for coloured badges.
    used by References + Used-by rows, scrolls when the row exceeds available width
    """

    def __init__(self, placeholder: str = "(none)", parent: QW.QWidget | None = None):
        super().__init__(parent)

        BADGE_GAP     = 4
        ROW_PADDING_V = 2
        # sized to one small pill + a sliver of scrollbar slack so the row reads as a chip strip
        MIN_ROW_H = 22
        MAX_ROW_H = 24

        self.setFrameShape(QW.QFrame.NoFrame)

        # horizontal scroll only, badges sit on a single row
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setWidgetResizable(True)

        # transparent viewport so the badge row sits on whatever bg the surrounding dialog provides
        self.viewport().setStyleSheet("background: transparent;")

        self._inner = QW.QWidget()
        self._inner.setStyleSheet("background: transparent;")

        self._row = QW.QHBoxLayout(self._inner)
        self._row.setContentsMargins(0, ROW_PADDING_V, 0, ROW_PADDING_V)
        self._row.setSpacing(BADGE_GAP)
        self._row.addStretch(1)

        self.setWidget(self._inner)
        self._placeholder = placeholder

        # pin both edges so the strip can't pretend to be multi-line
        self.setMinimumHeight(MIN_ROW_H)
        self.setMaximumHeight(MAX_ROW_H)

    def clear(self) -> None:
        # drop every widget except the trailing stretch that keeps badges left-aligned
        while self._row.count() > 1:
            item = self._row.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()

    def set_badges(self, badges: list[QW.QWidget]) -> None:
        self.clear()

        if not badges:
            ph = QW.QLabel(self._placeholder)
            ph.setStyleSheet(
                "QLabel { color: #94a3b8; font-style: italic; font-size: 11px; }"
            )
            self._row.insertWidget(self._row.count() - 1, ph)
            return

        for w in badges:
            self._row.insertWidget(self._row.count() - 1, w)


class CommandSetsDialog(QW.QDialog):
    def __init__(
        self,
        project: Project,
        parent: QW.QWidget | None = None,
        kind: str = "command",
        select_id: str | None = None,
        select_name: str | None = None,
        history_pusher: Callable[[str, Callable[[], None], Callable[[], None]], None] | None = None,
    ):
        super().__init__(parent)

        self.project = project

        # 'command' (build set) or 'test'
        self._kind = kind

        # id (preferred) or name of the entry to highlight after populate
        self._select_id = select_id
        self._select_name = select_name

        # optional hook for pushing the dialog's net change onto MainWindow's edit history,
        # called as history_pusher(label, do_fn, undo_fn) from _on_save_close if anything changed
        self._history_pusher = history_pusher

        # backing dict keyed by CommandSet.id, nodes refer to sets by id so renames don't orphan them
        self._target: dict[str, CommandSet] = (
            project.test_sets if kind == "test" else project.command_sets
        )

        # snapshot the dict at open so Close can roll back any in-memory edits made via live write-through
        self._original_target: dict[str, CommandSet] = copy.deepcopy(self._target)

        # mirror the snapshot pattern for node state so delete-with-users can cascade reset + undo
        self._original_node_state: dict[str, dict[str, Any]] = self._snapshot_node_state()

        if kind == "test":
            self.setWindowTitle("Test sets")
            self.setWindowIcon(_icon("test_sets"))
        else:
            self.setWindowTitle("Build sets")
            self.setWindowIcon(_icon("build_sets"))
        self.resize(900, 620)

        v = QW.QVBoxLayout(self)
        split = QW.QSplitter(Qt.Horizontal)
        v.addWidget(split, 1)

        # ---- left: list ----

        left = QW.QWidget()
        ll = QW.QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)

        self.list = QW.QListWidget()
        self.list.currentItemChanged.connect(self._on_select)
        ll.addWidget(self.list)

        list_btns = QW.QHBoxLayout()

        b_new = QW.QPushButton("New")
        b_new.clicked.connect(self._on_new)

        b_dup = QW.QPushButton("Duplicate")
        b_dup.clicked.connect(self._on_dup)

        b_del = QW.QPushButton("Delete")
        b_del.clicked.connect(self._on_del)

        list_btns.addWidget(b_new)
        list_btns.addWidget(b_dup)
        list_btns.addWidget(b_del)
        ll.addLayout(list_btns)

        # second row for bulk actions, keeps the per-item row uncluttered
        bulk_btns = QW.QHBoxLayout()

        self._b_remove_orphans = QW.QPushButton("Remove orphan sets")
        self._b_remove_orphans.setToolTip(
            "Delete every set that no node references. Counts as a "
            "single edit-history entry - Ctrl+Z restores them all."
        )
        self._b_remove_orphans.clicked.connect(self._on_remove_orphans)

        bulk_btns.addWidget(self._b_remove_orphans)
        bulk_btns.addStretch(1)
        ll.addLayout(bulk_btns)
        split.addWidget(left)

        # ---- right: editor ----

        right = QW.QWidget()
        rl = QW.QVBoxLayout(right)

        meta = QW.QFormLayout()

        self.name_edit = QW.QLineEdit()
        self.name_edit.editingFinished.connect(self._save_current)
        meta.addRow("Name:", self.name_edit)

        self.desc_edit = QW.QLineEdit()
        self.desc_edit.editingFinished.connect(self._save_current)
        meta.addRow("Description:", self.desc_edit)

        self.interp_combo = QW.QComboBox()
        self.interp_combo.addItem("WSL bash (Linux paths)", Interpreter.WSL_BASH)
        self.interp_combo.addItem("Windows cmd (.bat)", Interpreter.WINDOWS_CMD)
        self.interp_combo.currentIndexChanged.connect(self._on_interp_changed)
        meta.addRow("Run with:", self.interp_combo)

        # exclusion-lock selector, locks are managed in Project Settings -> Locks
        self.lock_combo = QW.QComboBox()
        self.lock_combo.currentIndexChanged.connect(self._on_lock_changed)
        meta.addRow("Lock:", self.lock_combo)
        self._populate_lock_combo()
        rl.addLayout(meta)

        if self._kind == "test":
            info_text = (
                "Body - runs after the build set finishes. Write the "
                "accuracy to {o} as a single "
                "line: '0.875', '87.5', or '87.5%'. {ID} placeholders, "
                "{DIR/relative/path}, Ctrl+Space, Ctrl+/ all work as in "
                "build sets."
            )
        else:
            info_text = (
                "Body - use {ID} placeholders. Built-ins: {NODE_DIR}, "
                "{NODE_NAME}, {PROJECT_DIR}, {SHARED_DIR}. Use "
                "{DIR/relative/path} for static files. Ctrl+Space "
                "autocomplete | Ctrl+/ toggle comment."
            )
        body_info = QW.QLabel(info_text)
        body_info.setWordWrap(True)
        rl.addWidget(body_info)

        # ---- globals opt-in row ----

        globals_row = QW.QHBoxLayout()

        globals_lbl = QW.QLabel("Globals:")
        globals_lbl.setStyleSheet("color: #94a3b8;")
        globals_row.addWidget(globals_lbl)

        self.use_prefix_cb = QW.QCheckBox("Use global prefix")
        self.use_prefix_cb.setToolTip(
            "Prepend the project-wide prefix for this interpreter "
            "(Project Settings -> Scripts) when this set runs."
        )
        self.use_prefix_cb.toggled.connect(self._on_global_wrap_toggled)
        globals_row.addWidget(self.use_prefix_cb)

        self.use_suffix_cb = QW.QCheckBox("Use global suffix")
        self.use_suffix_cb.setToolTip(
            "Append the project-wide suffix for this interpreter."
        )
        self.use_suffix_cb.toggled.connect(self._on_global_wrap_toggled)
        globals_row.addWidget(self.use_suffix_cb)

        globals_row.addStretch()
        rl.addLayout(globals_row)

        # ---- view toggles ----

        view_row = QW.QHBoxLayout()

        view_lbl = QW.QLabel("View:")
        view_lbl.setStyleSheet("color: #94a3b8;")
        view_row.addWidget(view_lbl)

        self.wrap_cb = QW.QCheckBox("Word wrap")
        self.wrap_cb.toggled.connect(lambda on: self.body_edit.set_word_wrap(on))
        view_row.addWidget(self.wrap_cb)

        self.linenums_cb = QW.QCheckBox("Line numbers")
        self.linenums_cb.setChecked(True)
        self.linenums_cb.toggled.connect(lambda on: self.body_edit.set_show_line_numbers(on))
        view_row.addWidget(self.linenums_cb)

        view_row.addStretch()
        rl.addLayout(view_row)

        # ---- body editor ----

        self.body_edit = CompletingCodeEdit()
        self.body_edit.set_known_ids(list(self.project.file_ids.keys()))
        self.body_edit.set_path_provider(self._provide_paths)
        self.body_edit.set_max_path_completions(_MAX_PATH_AUTOCOMPLETE)
        self.body_edit.textChanged.connect(self._on_body_changed)
        rl.addWidget(self.body_edit, 1)

        # ---- references strip ----

        refs_row = QW.QHBoxLayout()
        refs_row.setContentsMargins(0, 0, 0, 0)
        refs_row.setSpacing(8)

        refs_lbl = QW.QLabel("References:")
        refs_lbl.setStyleSheet("color: #94a3b8;")
        refs_lbl.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        refs_row.addWidget(refs_lbl, 0)

        self.refs_strip = _BadgeStrip(placeholder="(none)")
        refs_row.addWidget(self.refs_strip, 1)
        rl.addLayout(refs_row)

        # ---- used-by strip ----

        users_row = QW.QHBoxLayout()
        users_row.setContentsMargins(0, 0, 0, 0)
        users_row.setSpacing(8)

        self.users_lbl = QW.QLabel("Used by:")
        self.users_lbl.setStyleSheet("color: #94a3b8;")
        self.users_lbl.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        users_row.addWidget(self.users_lbl, 0)

        self.users_strip = _BadgeStrip(placeholder="(none - orphan)")
        users_row.addWidget(self.users_strip, 1)
        rl.addLayout(users_row)

        split.addWidget(right)
        split.setSizes([260, 640])

        # ---- bottom buttons ----

        bottom = QW.QHBoxLayout()
        bottom.addStretch()

        b_save = QW.QPushButton("Save && close")
        b_save.clicked.connect(self._on_save_close)

        # Close discards pending edits (revert to opening snapshot), distinguishes from Save & Close
        b_cancel = QW.QPushButton("Close")
        b_cancel.clicked.connect(self._on_close_discard)

        bottom.addWidget(b_save)
        bottom.addWidget(b_cancel)
        v.addLayout(bottom)

        self._current: CommandSet | None = None
        self._populate()

    # ---- path autocompletion ----

    def _provide_paths(self, prefix_id: str, partial: str) -> list[str] | None:
        if prefix_id not in DIR_PLACEHOLDERS:
            return None

        # NODE_DIR depends on which node is running, can't enumerate from this dialog
        if prefix_id == "NODE_DIR":
            return None

        if prefix_id == "PROJECT_DIR":
            base = self.project.root
        elif prefix_id == "SHARED_DIR":
            base = self.project.shared_dir()
        else:
            return None

        if not base.exists() or not base.is_dir():
            return None

        glob_path = f"{partial}*"

        out: list[str] = []
        # +1 so CompletingCodeEdit can detect overflow
        cap = _MAX_PATH_AUTOCOMPLETE + 1

        try:
            base_resolved = base.resolve()
            for p in base.glob(glob_path):
                if not p.is_file() and not p.is_dir():
                    continue
                if self.project.is_ignored(p.name):
                    continue

                try:
                    rel = p.resolve().relative_to(base_resolved)
                except ValueError:
                    continue

                out.append(rel.as_posix())
                if len(out) >= cap:
                    break

        except OSError:
            return None

        return out

    def _populate(self) -> None:
        # block signals across clear+addItem: clear() destroys items, currentItemChanged fires with
        # prev pointing at already-freed C++ memory. Setting currentRow(0) afterwards replays one safe event.
        self._current = None
        self.list.blockSignals(True)

        try:
            self.list.clear()
            for c in sorted(self._target.values(), key=lambda c: c.name.lower()):
                n = len(self._users_of(c.id))

                # display "name    (N)" so users see usage at a glance
                text = f"{c.name}    ({n})"

                it = QW.QListWidgetItem(text)
                if n == 0:
                    # orphan rows fade so unused sets stand out as cleanup candidates
                    it.setForeground(QG.QBrush(QG.QColor("#6f6a64")))

                # stash the stable id so the editor finds/saves the right CommandSet across renames
                it.setData(Qt.UserRole, c.id)
                self.list.addItem(it)
        finally:
            self.list.blockSignals(False)

        if self.list.count() > 0:
            target_row = 0

            # honour the requested initial selection if it still exists
            if self._select_id:
                for i in range(self.list.count()):
                    if self.list.item(i).data(Qt.UserRole) == self._select_id:
                        target_row = i
                        break
                self._select_id = None
                self._select_name = None
                
            elif self._select_name:
                for i in range(self.list.count()):
                    if self.list.item(i).text() == self._select_name:
                        target_row = i
                        break
                self._select_name = None

            self.list.setCurrentRow(target_row)
        else:
            # editor has nothing to point at, clear and disable
            self._on_select(None, None)

        self._update_editor_enabled()

    def _update_editor_enabled(self) -> None:
        enabled = self._current is not None

        for w in (
            self.name_edit,
            self.desc_edit,
            self.interp_combo,
            self.lock_combo,
            self.wrap_cb,
            self.body_edit,
        ):
            w.setEnabled(enabled)

    def _on_select(
        self,
        cur: QW.QListWidgetItem | None,
        prev: QW.QListWidgetItem | None,
    ) -> None:
        # save previous, but only if the wrapper still points at a live Qt item
        if prev is not None:
            try:
                from shiboken6 import isValid as _shiboken_isvalid
            except ImportError:
                _shiboken_isvalid = None

            prev_alive = _shiboken_isvalid(prev) if _shiboken_isvalid is not None else True
            if prev_alive:
                try:
                    prev_id = prev.data(Qt.UserRole)
                except RuntimeError:
                    prev_id = None
                if prev_id is not None:
                    self._save_current_for(prev_id)

        if not cur:
            self._current = None
            self.name_edit.setText("")
            self.desc_edit.setText("")
            self.body_edit.setPlainText("")
            self._update_editor_enabled()
            return

        c = self._target.get(cur.data(Qt.UserRole))
        self._current = c

        self.name_edit.setText(c.name if c else "")
        self.desc_edit.setText(c.description if c else "")

        # ---- interpreter combo ----

        self.interp_combo.blockSignals(True)
        interp = getattr(c, "interpreter", Interpreter.WSL_BASH) if c else Interpreter.WSL_BASH
        idx = self.interp_combo.findData(interp)
        self.interp_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.interp_combo.blockSignals(False)

        # ---- lock combo ----

        self._populate_lock_combo()
        self.lock_combo.blockSignals(True)

        cur_lock = (getattr(c, "lock", "") or "") if c else ""
        idx = self.lock_combo.findData(cur_lock)
        if idx < 0:
            # lock referenced by the set is no longer registered, surface it as free-form
            self.lock_combo.addItem(f"{cur_lock} (missing)", cur_lock)
            idx = self.lock_combo.count() - 1
        self.lock_combo.setCurrentIndex(idx)
        self.lock_combo.blockSignals(False)

        # ---- global wrap toggles ----

        self.use_prefix_cb.blockSignals(True)
        self.use_suffix_cb.blockSignals(True)
        self.use_prefix_cb.setChecked(bool(getattr(c, "use_global_prefix", True)) if c else True)
        self.use_suffix_cb.setChecked(bool(getattr(c, "use_global_suffix", True)) if c else True)
        self.use_prefix_cb.blockSignals(False)
        self.use_suffix_cb.blockSignals(False)

        # ---- body editor (atomic switch) ----

        # block ALL body_edit signals across the full interpreter+wrap+body refresh.
        # without the wider block the highlighter swap inside set_interpreter could leak a textChanged
        # with self._current already pointing at the new set, writing A's body onto B.body
        new_prefix, new_suffix = self._global_wrap_for_active_set()

        self.body_edit.blockSignals(True)
        try:
            self.body_edit.set_interpreter(interp)
            self.body_edit.set_global_wrap(new_prefix, new_suffix)
            self.body_edit.set_body_text(c.body if c else "")
        finally:
            self.body_edit.blockSignals(False)

        self._update_refs()
        self._update_editor_enabled()

    def _save_current_for(self, set_id: str) -> None:
        c = self._target.get(set_id)
        if not c:
            return

        new_name = self.name_edit.text().strip()
        if not new_name:
            return

        if new_name != c.name and any(
            other.id != c.id and other.name == new_name
            for other in self._target.values()
        ):
            QW.QMessageBox.warning(self, "Name exists", f"'{new_name}' already exists.")
            self.name_edit.setText(c.name)
            return

        # rename is pure metadata - dict is keyed by id, nodes refer to id, no fixups needed
        if new_name != c.name:
            c.name = new_name
            n = len(self._users_of(set_id))
            label = f"{new_name}    ({n})" if n else f"{new_name}    (0 - orphan)"
            for i in range(self.list.count()):
                if self.list.item(i).data(Qt.UserRole) == set_id:
                    self.list.item(i).setText(label)
                    break

        c.description = self.desc_edit.text()

        # body_text returns ONLY the editable middle slice under wrap, collapses to toPlainText otherwise
        c.body = self.body_edit.body_text()

        idx = self.interp_combo.currentIndex()
        if idx >= 0:
            c.interpreter = self.interp_combo.itemData(idx)

        idx = self.lock_combo.currentIndex()
        if idx >= 0:
            c.lock = self.lock_combo.itemData(idx) or ""

        c.use_global_prefix = self.use_prefix_cb.isChecked()
        c.use_global_suffix = self.use_suffix_cb.isChecked()

    def _save_current(self) -> None:
        if self._current:
            self._save_current_for(self._current.id)

    def _on_body_changed(self) -> None:
        if self._current:
            # body_text ignores the frozen prefix/suffix under wrap, so saved body is just the editable region
            self._current.body = self.body_edit.body_text()
        self._update_refs()

    def _on_interp_changed(self, _idx: int) -> None:
        if not self._current:
            return

        idx = self.interp_combo.currentIndex()
        if idx >= 0:
            interp = self.interp_combo.itemData(idx)
            self._current.interpreter = interp
            self.body_edit.set_interpreter(interp)

            # interpreter switch may change project prefix/suffix bands
            self._refresh_editor_global_wrap()

    def _on_global_wrap_toggled(self, _on: bool) -> None:
        if not self._current:
            return

        self._current.use_global_prefix = self.use_prefix_cb.isChecked()
        self._current.use_global_suffix = self.use_suffix_cb.isChecked()
        self._refresh_editor_global_wrap()

    def _global_wrap_for_active_set(self) -> tuple[str, str]:
        c = self._current
        if c is None:
            return "", ""

        idx = self.interp_combo.currentIndex()
        interp = self.interp_combo.itemData(idx) if idx >= 0 else c.interpreter

        prefix = ""
        suffix = ""
        if self.use_prefix_cb.isChecked():
            prefix = self.project.script_prefix.get(interp, "") or ""
        if self.use_suffix_cb.isChecked():
            suffix = self.project.script_suffix.get(interp, "") or ""

        return prefix, suffix

    def _refresh_editor_global_wrap(self) -> None:
        if self._current is None:
            return

        prefix, suffix = self._global_wrap_for_active_set()

        # snapshot the editor body so we don't lose unsaved typing when the wrap rebuilds the document
        body = self.body_edit.body_text()

        self.body_edit.blockSignals(True)
        try:
            self.body_edit.set_global_wrap(prefix, suffix)
            # belt-and-braces in case the previous wrap was empty
            self.body_edit.set_body_text(body)
        finally:
            self.body_edit.blockSignals(False)

    def _populate_lock_combo(self) -> None:
        self.lock_combo.blockSignals(True)
        try:
            self.lock_combo.clear()
            self.lock_combo.addItem("(none)", "")
            for name in self.project.locks:
                self.lock_combo.addItem(name, name)
        finally:
            self.lock_combo.blockSignals(False)

    def _on_lock_changed(self, _idx: int) -> None:
        if not self._current:
            return

        idx = self.lock_combo.currentIndex()
        if idx < 0:
            return

        self._current.lock = self.lock_combo.itemData(idx) or ""

    def _update_refs(self) -> None:
        if not self._current:
            self.refs_strip.set_badges([])
            self.users_strip.set_badges([])
            self.users_lbl.setText("Used by:")
            return

        # ---- references (File IDs) ----

        # referenced_ids filters NODE_DIR / PROJECT_DIR / SHARED_DIR built-ins,
        # referenced_list_ids adds [ID] glob form. Dedupe while preserving order.
        seen: set[str] = set()
        ordered_ids: list[str] = []
        for src in (self._current.referenced_ids(), self._current.referenced_list_ids()):
            for fid in src:
                if fid in seen:
                    continue
                seen.add(fid)
                ordered_ids.append(fid)

        ref_badges = []
        for fid in ordered_ids:
            is_builtin = fid in _BUILTIN_PLACEHOLDERS
            is_known = fid in self.project.file_ids

            if is_builtin:
                # built-ins read as neutral infrastructure pills, no File-ID-palette tint
                badge = _make_badge(fid, "#3a3a3a", tooltip="Built-in placeholder")
            elif is_known:
                badge = _make_badge(
                    fid,
                    _file_id_color_hex(self.project, fid),
                    tooltip=f"File ID '{fid}'",
                )
            else:
                # invalid - referenced in body but project doesn't define it
                badge = _make_badge(
                    fid,
                    _file_id_color_hex(self.project, fid),
                    italic=True,
                    darkened=True,
                    tooltip=f"Unknown File ID '{fid}' - not registered in this project.",
                )

            ref_badges.append(badge)

        self.refs_strip.set_badges(ref_badges)

        # ---- used-by (consumer nodes) ----

        users = self._users_of(self._current.id)
        if not users:
            self.users_lbl.setText("Used by: (none - orphan)")
            self.users_strip.set_badges([])
            return

        self.users_lbl.setText(f"Used by ({len(users)}):")

        user_badges = []
        attr = "test_set" if self._kind == "test" else "command_set"

        # _users_of returns sorted paths, map back to node objects for the live graph colour
        path_to_node: dict[str, Node] = {}
        for n in self.project.nodes.values():
            if getattr(n, attr, None) == self._current.id:
                path_to_node.setdefault(n.path, n)

        for path in users:
            n = path_to_node.get(path)
            if n is None:
                # lost the node between _users_of and the rebuild
                badge = _make_badge(path, "#5a5a5a", italic=True, darkened=True)
            else:
                color = _node_primary_color(n).name()
                is_disabled = bool(getattr(n, "disabled", False))
                badge = _make_badge(
                    path,
                    color,
                    italic=is_disabled,
                    darkened=is_disabled,
                    tooltip=f"Used by '{path}'" + (" (disabled)" if is_disabled else ""),
                )

            user_badges.append(badge)

        self.users_strip.set_badges(user_badges)

    def _users_of(self, set_id: str) -> list[str]:
        attr = "test_set" if self._kind == "test" else "command_set"
        users = [
            n.path for n in self.project.nodes.values()
            if getattr(n, attr, None) == set_id
        ]
        return sorted(users, key=str.lower)

    def _refresh_list_counts(self) -> None:
        self.list.blockSignals(True)
        try:
            for i in range(self.list.count()):
                it = self.list.item(i)
                cs_id = it.data(Qt.UserRole)
                cs = self._target.get(cs_id)
                if cs is None:
                    continue

                n = len(self._users_of(cs_id))
                it.setText(f"{cs.name}    ({n})")

                if n == 0:
                    it.setForeground(QG.QBrush(QG.QColor("#6f6a64")))
                else:
                    # reset so a set that gained a user goes back to standard palette
                    it.setForeground(QG.QBrush())
        finally:
            self.list.blockSignals(False)

    def _existing_names(self) -> set[str]:
        return {c.name for c in self._target.values()}

    def _on_new(self) -> None:
        title = "New test set" if self._kind == "test" else "New build set"
        name, ok = QW.QInputDialog.getText(self, title, "Name:")

        if not ok or not name.strip():
            return

        name = name.strip()
        if name in self._existing_names():
            QW.QMessageBox.warning(self, "Exists", f"{name} already exists.")
            return

        cs = CommandSet(name=name, body="")
        self._target[cs.id] = cs
        self._select_id = cs.id
        self._populate()

    def _on_dup(self) -> None:
        cur = self.list.currentItem()
        if not cur:
            return

        c = self._target.get(cur.data(Qt.UserRole))
        if c is None:
            return

        existing = self._existing_names()
        base = c.name + " (copy)"
        name = base
        i = 2
        while name in existing:
            name = c.name + f" (copy {i})"
            i += 1

        cs = CommandSet(
            name=name,
            body=c.body,
            description=c.description,
            interpreter=getattr(c, "interpreter", Interpreter.WSL_BASH),
        )
        self._target[cs.id] = cs
        self._select_id = cs.id
        self._populate()

    def _on_del(self) -> None:
        cur = self.list.currentItem()
        if not cur:
            return

        cs_id = cur.data(Qt.UserRole)
        c = self._target.get(cs_id)
        if c is None:
            return

        kind_label = "test set" if self._kind == "test" else "build set"
        user_ids = self._user_ids(cs_id)

        if user_ids:
            # stronger second-stage warning: spell out the affected nodes will be RESET
            user_names = sorted(
                (self.project.nodes[nid].name for nid in user_ids if nid in self.project.nodes),
                key=str.lower,
            )
            shown = ", ".join(user_names[:6])
            if len(user_names) > 6:
                shown += f" (+{len(user_names) - 6} more)"
            phase = "test" if self._kind == "test" else "build"

            box = QW.QMessageBox(self)
            box.setIcon(QW.QMessageBox.Warning)
            box.setWindowTitle("Delete")
            box.setText(f"Delete '{c.name}'?")
            box.setInformativeText(
                f"<b>{len(user_ids)} node(s)</b> currently use this "
                f"{kind_label}: {shown}.<br><br>"
                f"Deleting will <b>reset those nodes</b>: their "
                f"{kind_label} reference will be cleared and their "
                f"{phase} state will go back to <i>new</i>. "
                f"Their files stay where they are - only the "
                f"{phase} status is reset."
            )
            box.setStandardButtons(QW.QMessageBox.Yes | QW.QMessageBox.Cancel)
            box.setDefaultButton(QW.QMessageBox.Cancel)

            if box.exec() != QW.QMessageBox.Yes:
                return

            self._cascade_clear_users(cs_id)
        else:
            if QW.QMessageBox.question(self, "Delete", f"Delete '{c.name}'?") != QW.QMessageBox.Yes:
                return

        del self._target[cs_id]
        self._populate()

    def _on_remove_orphans(self) -> None:
        orphans = [
            (sid, cs) for sid, cs in self._target.items()
            if not self._user_ids(sid)
        ]

        if not orphans:
            QW.QMessageBox.information(
                self,
                "No orphan sets",
                f"Every {'test' if self._kind == 'test' else 'build'} "
                "set is referenced by at least one node - nothing to remove.",
            )
            return

        names = sorted((cs.name for _, cs in orphans), key=str.lower)
        shown = ", ".join(names[:8])
        if len(names) > 8:
            shown += f" (+{len(names) - 8} more)"

        confirmed = QW.QMessageBox.question(
            self,
            "Remove orphan sets",
            f"Remove <b>{len(orphans)}</b> unused "
            f"{'test set' if self._kind == 'test' else 'build set'}"
            f"{'s' if len(orphans) != 1 else ''}?<br><br>"
            f"<i>{shown}</i><br><br>"
            "Counts as a single edit-history entry - Ctrl+Z will bring them all back.",
        )
        if confirmed != QW.QMessageBox.Yes:
            return

        for sid, _cs in orphans:
            self._target.pop(sid, None)

        self._populate()

    # ---- snapshot / cascade helpers ----

    def _snapshot_node_state(self) -> dict[str, dict[str, Any]]:
        snap: dict[str, dict[str, Any]] = {}
        for nid, n in self.project.nodes.items():
            snap[nid] = {
                "command_set": n.command_set,
                "test_set": n.test_set,
                "build_state": n.build_state,
                "test_state": n.test_state,
                "last_exit_code": n.last_exit_code,
                "last_test_exit_code": n.last_test_exit_code,
                "last_accuracy": n.last_accuracy,
            }
        return snap

    def _apply_node_state(self, snap: dict[str, dict[str, Any]]) -> None:
        for nid, fields in snap.items():
            n = self.project.nodes.get(nid)
            if n is None:
                continue
            for k, v in fields.items():
                setattr(n, k, v)

    def _user_ids(self, set_id: str) -> list[str]:
        attr = "test_set" if self._kind == "test" else "command_set"
        return [
            nid for nid, n in self.project.nodes.items()
            if getattr(n, attr, None) == set_id
        ]

    def _cascade_clear_users(self, set_id: str) -> None:
        """
        for every node referencing set_id: clear the reference and reset the phase state.
        build nodes go back to BuildState.NEW, test goes back to TestState.NONE, exit/accuracy scrubbed
        """
        for nid in self._user_ids(set_id):
            n = self.project.nodes.get(nid)
            if n is None:
                continue

            if self._kind == "test":
                n.test_set = None
                n.test_state = TestState.NONE
                n.last_test_exit_code = None
                n.last_accuracy = None
            else:
                n.command_set = None

                # group/script nodes don't carry build set refs in practice but be defensive
                if n.kind in (NodeKind.GROUP_OUTPUT,):
                    n.build_state = BuildState.MANUAL
                else:
                    n.build_state = BuildState.NEW
                n.last_exit_code = None

    def _on_save_close(self) -> None:
        self._save_current()

        # diff against the opening snapshot so the whole session lands as one edit-history entry
        before_sets = self._original_target
        after_sets = self._deep_copy_target()
        before_nodes = self._original_node_state
        after_nodes = self._snapshot_node_state()

        # nothing changed, save in case other parts mutated and bail without polluting history
        if before_sets == after_sets and before_nodes == after_nodes:
            self.project.save()
            self.accept()
            return

        if self._history_pusher is not None:
            label = self._diff_label(before_sets, after_sets, before_nodes, after_nodes)

            do_fn = lambda: self._apply_full_state(after_sets, after_nodes)
            undo_fn = lambda: self._apply_full_state(before_sets, before_nodes)

            # _apply_full_state was already executed in-memory by the live write-through.
            # the pusher just records the do/undo pair, does NOT re-apply do_fn
            self._history_pusher(label, do_fn, undo_fn)

        self.project.save()
        self.accept()

    def _on_close_discard(self) -> None:
        # X-button / Esc / Close all share the discard logic in reject()
        self.reject()

    def reject(self) -> None:
        self._target.clear()
        self._target.update(self._original_target)
        self._apply_node_state(self._original_node_state)
        super().reject()

    # ---- atomic state apply (for history undo/redo) ----

    def _deep_copy_target(self) -> dict[str, CommandSet]:
        return copy.deepcopy(self._target)

    def _apply_full_state(
        self,
        sets_snap: dict[str, CommandSet],
        nodes_snap: dict[str, dict[str, Any]],
    ) -> None:
        """
        replays a complete (sets, nodes) state pair, used as do AND undo payload.
        flipping the pair restores the opposite state atomically.
        MainWindow rebuilds UI that depends on the set list / node state afterwards
        """
        self._target.clear()
        # deep-copy so subsequent edits don't mutate the snapshot dict
        self._target.update(copy.deepcopy(sets_snap))
        self._apply_node_state(nodes_snap)
        self.project.save()

    def _diff_label(
        self,
        before_sets: dict[str, CommandSet],
        after_sets: dict[str, CommandSet],
        before_nodes: dict[str, dict[str, Any]],
        after_nodes: dict[str, dict[str, Any]],
    ) -> str:
        """
        short human-readable label for the history entry.
        names the most prominent change so Undo/Redo menus read clearly, falls back to a generic edit label
        """
        kind_word = "test set" if self._kind == "test" else "build set"

        added = [sid for sid in after_sets if sid not in before_sets]
        removed = [sid for sid in before_sets if sid not in after_sets]
        modified = [
            sid for sid in after_sets
            if sid in before_sets and after_sets[sid] != before_sets[sid]
        ]

        if removed and not added and not modified:
            if len(removed) == 1:
                name = before_sets[removed[0]].name
                return f"delete {kind_word} '{name}'"
            return f"remove {len(removed)} orphan {kind_word}s"

        if added and not removed and not modified:
            if len(added) == 1:
                name = after_sets[added[0]].name
                return f"add {kind_word} '{name}'"
            return f"add {len(added)} {kind_word}s"

        return f"edit {kind_word}s"
