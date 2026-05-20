from __future__ import annotations

import re
import shutil as _sh
import time as _time
import zipfile as _zf
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any, Callable

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QEvent, Signal
from PySide6.QtGui import QColor, QFont as _QF, QPalette

from ..core import run_history as _rh
from ..core import project_archive as _archive
from ..core.utils import format_size as _format_size
from ..core.model import (
    Project,
    Node,
    _NAME_RE,
    node_path_for as _path_for,
    split_node_path as _split_path,
    BuildState,
    Interpreter,
    NodeKind,
    TestState,
)
from ..core.project_archive import (
    ALL_CATEGORIES, CATEGORY_LABELS,
    CATEGORY_SETTINGS, CATEGORY_GLOBALS, CATEGORY_SHARED, CATEGORY_NODES,
    CATEGORY_FILE_IDS, CATEGORY_GROUPS, CATEGORY_GROUPS_UNUSED,
    CATEGORY_LOCKS, CATEGORY_ENV_PATHS,
    CATEGORY_SCRIPT_WRAP,
    CATEGORY_BUILD_SETS, CATEGORY_BUILD_SETS_UNUSED,
    CATEGORY_TEST_SETS, CATEGORY_TEST_SETS_UNUSED,
    CATEGORY_TIME_MACHINE, CATEGORY_NODE_RESULTS,
    CATEGORY_COMMENTS,
    SET_DECISION_REUSE, SET_DECISION_KEEP_SOURCE,
    SET_DECISION_KEEP_INCOMING, SET_DECISION_RENAME,
    FILE_ID_DECISION_REUSE, FILE_ID_DECISION_KEEP_SOURCE,
    FILE_ID_DECISION_KEEP_INCOMING, FILE_ID_DECISION_RENAME,
    LABEL_DECISION_REUSE, LABEL_DECISION_KEEP_SOURCE,
    LABEL_DECISION_KEEP_INCOMING, LABEL_DECISION_RENAME,
    LOCK_DECISION_REUSE, LOCK_DECISION_RENAME,
    NODE_DECISION_REUSE, NODE_DECISION_SEPARATE,
    RESOURCE_DECISION_MERGE, RESOURCE_DECISION_CANCEL,
    SCRIPT_WRAP_DECISION_KEEP, SCRIPT_WRAP_DECISION_OVERWRITE,
    BULK_DECISION_SKIP, BULK_DECISION_MERGE,
    FileIDConflict, LabelConflict, LockConflict,
    SetConflict, NodeConflict, ResourceOverlap,
    ScriptWrapConflict, BulkSettingsConflict,
    ConflictReport, ArchiveInfo, ApplyResult,
    _node_archive_dir,
)
from ..widgets.icons import app_icon as _icon
from ..widgets.inspector import (
    CollapsibleGroupBox,
    _StatusPill,
    _format_duration,
)
from ..widgets.code_editor import CompletingCodeEdit
from .new_node_dialog import _PreviewCanvas
from .. import theme as _T


ARCHIVE_FILTER = "HTK Graph project archives (*.htkproj.zip *.zip)"


# ---------------------------------------------------------------------------
# Progress dialog
# ---------------------------------------------------------------------------


class _ProgressDialog(QW.QDialog):
    """
    modal popup with overall + per-item progress bars
    """

    def __init__(self, title: str, parent: QW.QWidget | None = None) -> None:
        # no close button in chrome - dialog can't be torn down mid-operation
        super().__init__(
            parent,
            Qt.Dialog | Qt.WindowTitleHint | Qt.CustomizeWindowHint,
        )

        self.setWindowTitle(title)
        self.setWindowIcon(_icon("refresh"))
        self.setModal(True)
        self.setMinimumWidth(540)

        v = QW.QVBoxLayout(self)

        self._stage_label = QW.QLabel("Preparing...")
        self._stage_label.setStyleSheet("font-weight: bold;")

        v.addWidget(self._stage_label)

        self._overall_bar = QW.QProgressBar()
        self._overall_bar.setRange(0, 1)
        self._overall_bar.setValue(0)
        self._overall_bar.setFormat("Stage %v / %m")

        v.addWidget(self._overall_bar)
        v.addSpacing(6)

        self._item_label = QW.QLabel(" ")
        self._item_label.setStyleSheet("color: #a39d92;")
        # elide long paths so they don't widen the dialog
        self._item_label.setWordWrap(False)
        self._item_label.setTextInteractionFlags(Qt.NoTextInteraction)
        self._item_label.setMaximumWidth(520)

        v.addWidget(self._item_label)

        self._item_bar = QW.QProgressBar()
        self._item_bar.setRange(0, 1)
        self._item_bar.setValue(0)
        self._item_bar.setFormat("%v / %m")

        v.addWidget(self._item_bar)

        self._stage_index: int = 0
        self._stage_total: int = 0
        self._item_index: int = 0
        self._item_total: int = 0

    # block Esc/close while work is in flight - otherwise the C++ widget
    # gets collected mid-stream and the next tick() crashes
    def reject(self) -> None:
        return None

    def closeEvent(self, ev: QG.QCloseEvent) -> None:
        ev.ignore()

    def keyPressEvent(self, ev: QG.QKeyEvent) -> None:
        if ev.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            ev.ignore()
            return

        super().keyPressEvent(ev)

    # ProgressReporter (duck-typed) --------------------------------------

    def begin(self, total_stages: int) -> None:
        self._stage_total = max(1, int(total_stages))
        self._stage_index = 0

        self._overall_bar.setRange(0, self._stage_total)
        self._overall_bar.setValue(0)

        self._pump()

    def stage(self, label: str, total_items: int = 0) -> None:
        self._stage_index += 1
        self._overall_bar.setValue(self._stage_index)

        self._stage_label.setText(label)

        self._item_total = max(1, int(total_items))
        self._item_index = 0
        self._item_bar.setRange(0, self._item_total)
        self._item_bar.setValue(0)
        self._item_label.setText(" ")

        self._pump()

    def tick(self, item_name: str = "") -> None:
        self._item_index = min(self._item_index + 1, self._item_total)
        self._item_bar.setValue(self._item_index)

        if item_name:
            shown = item_name

            if len(shown) > 80:
                shown = "..." + shown[-79:]

            self._item_label.setText(shown)

        self._pump()

    def done(self) -> None:
        self._overall_bar.setValue(self._stage_total)
        self._item_bar.setValue(self._item_total)

        self._pump()

    # Internals ----------------------------------------------------------

    def _pump(self) -> None:
        # ExcludeUserInputEvents stops clicks/cancels from re-entering or deleting us;
        # paint + timer events still fire so the bars animate
        QW.QApplication.processEvents(QC.QEventLoop.ExcludeUserInputEvents)


def _run_with_progress(
    parent: QW.QWidget | None,
    title: str,
    operation: Callable[[_ProgressDialog], Any],
) -> Any:
    """
    show a progress dialog and run operation on the main thread with that dialog as its reporter
    """
    dlg = _ProgressDialog(title, parent)
    dlg.show()

    # force a paint pass so the bars draw before we dive in
    QW.QApplication.processEvents()

    try:
        return operation(dlg)
    finally:
        dlg.hide()
        # deleteLater so queued paint/close events finish before the C++ side dies
        dlg.deleteLater()


# ---------------------------------------------------------------------------
# Export dialog
# ---------------------------------------------------------------------------


class _CategoryPicker(QW.QWidget):

    def __init__(
        self,
        _title_unused: str,
        available: list[str],
        default_checked: set[str] | None = None,
        stats: dict[str, dict[str, Any]] | None = None,
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)

        self._boxes: dict[str, QW.QCheckBox] = {}
        self._sections: dict[str, CollapsibleGroupBox] = {}

        # per-cat info labels - the host dialog refreshes the
        # "required by selected nodes" counts when nodes toggles
        self._info_labels: dict[str, QW.QLabel] = {}
        self._stats: dict[str, dict[str, Any]] = dict(stats or {})

        default_checked = (
            default_checked
            if default_checked is not None
            else set(available)
        )
        stats = stats or {}
        available_set = set(available)

        # children only render when in ``available``
        layout_spec = self._picker_layout_spec()

        for entry in layout_spec:
            kind = entry[0]

            if kind == "leaf":
                _, cat = entry

                if cat not in available_set:
                    continue

                section = self._build_leaf_section(
                    cat, default_checked, stats,
                )
                v.addWidget(section)

            elif kind == "parent":
                _, title, icon, children = entry
                # Filter children to only those actually available.
                live_children = [c for c in children if c in available_set]

                if not live_children:
                    continue

                section = self._build_parent_section(
                    title, icon, live_children, default_checked, stats,
                )
                v.addWidget(section)

        # otherwise QVBoxLayout spreads collapsed sections across the full height
        v.addStretch(1)

    def _picker_layout_spec(self) -> list[tuple[Any, ...]]:
        return [
            (
                "parent",
                "Project Settings",
                "settings",
                [
                    CATEGORY_FILE_IDS,
                    CATEGORY_LOCKS,
                    CATEGORY_ENV_PATHS,
                    CATEGORY_SCRIPT_WRAP,
                ],
            ),
            ("leaf", CATEGORY_GLOBALS),
            ("leaf", CATEGORY_SHARED),
            (
                "parent",
                "Nodes",
                "node",
                [
                    CATEGORY_NODES,
                    CATEGORY_NODE_RESULTS,
                    CATEGORY_TIME_MACHINE,
                    CATEGORY_COMMENTS,
                ],
            ),
            (
                "parent",
                "Build sets",
                "build_sets",
                [
                    CATEGORY_BUILD_SETS,
                    CATEGORY_BUILD_SETS_UNUSED,
                ],
            ),
            (
                "parent",
                "Test sets",
                "test_sets",
                [
                    CATEGORY_TEST_SETS,
                    CATEGORY_TEST_SETS_UNUSED,
                ],
            ),
            (
                "parent",
                "Groups",
                "groups",
                [
                    CATEGORY_GROUPS,
                    CATEGORY_GROUPS_UNUSED,
                ],
            ),
        ]

    def _build_leaf_section(
        self,
        cat: str,
        default_checked: set[str],
        stats: dict[str, dict[str, Any]],
    ) -> CollapsibleGroupBox:
        section = _make_section(
            _PICKER_LABEL_FOR_CATEGORY.get(
                cat,
                CATEGORY_LABELS.get(cat, cat),
            ),
            icon=_PICKER_ICON_FOR_CATEGORY.get(cat),
            expanded=True,
        )

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(12, 10, 12, 10)
        body.setSpacing(6)

        cb_row = QW.QHBoxLayout()
        cb = QW.QCheckBox("Include")
        cb.setChecked(cat in default_checked)

        cb_row.addWidget(cb)
        cb_row.addStretch(1)

        body.addLayout(cb_row)

        info_lbl = QW.QLabel(_format_category_info(cat, stats.get(cat)))
        info_lbl.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; background: transparent;"
        )
        info_lbl.setWordWrap(True)

        body.addWidget(info_lbl)

        self._boxes[cat] = cb
        self._sections[cat] = section
        self._info_labels[cat] = info_lbl

        return section

    def _build_parent_section(
        self,
        title: str,
        icon: str,
        children: list[str],
        default_checked: set[str],
        stats: dict[str, dict[str, Any]],
    ) -> CollapsibleGroupBox:
        """
        parent section - its checkbox toggles all children together
        """
        section = _make_section(title, icon=icon, expanded=True)

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(12, 10, 12, 10)
        body.setSpacing(6)

        for cat in children:
            child_row = QW.QFrame()
            # transparent so the section's BG_PANEL shows through unchanged
            child_row.setStyleSheet("background: transparent;")

            cv = QW.QVBoxLayout(child_row)
            cv.setContentsMargins(8, 4, 0, 4)
            cv.setSpacing(2)

            cb = QW.QCheckBox(
                _PICKER_LABEL_FOR_CATEGORY.get(
                    cat, CATEGORY_LABELS.get(cat, cat),
                )
            )
            cb.setChecked(cat in default_checked)
            cv.addWidget(cb)

            info_lbl = QW.QLabel(_format_category_info(cat, stats.get(cat)))
            info_lbl.setStyleSheet(
                f"""color: {_T.FG_SECONDARY}; padding-left: 22px;background: transparent;"""
            )
            info_lbl.setWordWrap(True)
            cv.addWidget(info_lbl)

            body.addWidget(child_row)

            self._boxes[cat] = cb
            self._sections[cat] = section  # parent section
            self._info_labels[cat] = info_lbl

        return section

    def selected(self) -> set[str]:
        return {c for c, cb in self._boxes.items() if cb.isChecked()}

    def stats(self) -> dict[str, dict[str, Any]]:
        return dict(self._stats)

    def set_stats(self, stats: dict[str, dict[str, Any]]) -> None:
        self._stats = dict(stats or {})

        self._refresh_labels()

    def _refresh_labels(self) -> None:
        nodes_cb = self._boxes.get(CATEGORY_NODES)
        nodes_selected = bool(nodes_cb is None or nodes_cb.isChecked())
        nodes_aware = (
            CATEGORY_BUILD_SETS, CATEGORY_BUILD_SETS_UNUSED,
            CATEGORY_TEST_SETS, CATEGORY_TEST_SETS_UNUSED,
            CATEGORY_GROUPS, CATEGORY_GROUPS_UNUSED,
        )

        for cat, lbl in self._info_labels.items():
            if cat in nodes_aware:
                continue

            lbl.setText(_format_category_info(cat, self._stats.get(cat)))

        # nodes-aware rows have their own special logic
        self._refresh_set_info_labels(nodes_selected)

    def on_selection_changed(self, slot: Callable[[], None]) -> None:
        for cb in self._boxes.values():
            cb.toggled.connect(lambda _on, s=slot: s())

    def set_enabled_for(self, cat: str, enabled: bool) -> None:
        cb = self._boxes.get(cat)

        if cb is not None:
            cb.setEnabled(enabled)

    def install_required_set_lock(self) -> None:
        """
        keep "required by selected nodes" checkboxes permanently disabled but in sync with nodes
        """
        nodes_cb = self._boxes.get(CATEGORY_NODES)

        if nodes_cb is None:
            return

        # checked state still tracks nodes so export picks the right set
        required_cats = (
            CATEGORY_BUILD_SETS, CATEGORY_TEST_SETS, CATEGORY_GROUPS,
        )

        for required_cat in required_cats:
            cb = self._boxes.get(required_cat)

            if cb is not None:
                cb.setEnabled(False)

        def _on_nodes_toggled(checked: bool) -> None:
            for required_cat in required_cats:
                cb = self._boxes.get(required_cat)

                if cb is None:
                    continue

                cb.setChecked(checked)

            # last-output / time-machine ride on top of nodes - toggle together
            for sub_cat in (CATEGORY_TIME_MACHINE, CATEGORY_NODE_RESULTS):
                sub_cb = self._boxes.get(sub_cat)

                if sub_cb is not None:
                    sub_cb.setChecked(checked)
                    sub_cb.setEnabled(checked)

            self._refresh_set_info_labels(checked)

        nodes_cb.toggled.connect(_on_nodes_toggled)
        _on_nodes_toggled(nodes_cb.isChecked())

    def _refresh_set_info_labels(self, nodes_selected: bool) -> None:
        for cat in (
            CATEGORY_BUILD_SETS,
            CATEGORY_BUILD_SETS_UNUSED,
            CATEGORY_TEST_SETS,
            CATEGORY_TEST_SETS_UNUSED,
            CATEGORY_GROUPS,
            CATEGORY_GROUPS_UNUSED,
        ):
            lbl = self._info_labels.get(cat)

            if lbl is None:
                continue

            stat = self._stats.get(cat)

            # with nodes off, ALL entries are "unused" - synthesise from the parent count
            if cat == CATEGORY_BUILD_SETS_UNUSED and not nodes_selected:
                parent = self._stats.get(CATEGORY_BUILD_SETS) or {}
                stat = {"count": int(parent.get("count", 0) or 0)}

            elif cat == CATEGORY_TEST_SETS_UNUSED and not nodes_selected:
                parent = self._stats.get(CATEGORY_TEST_SETS) or {}
                stat = {"count": int(parent.get("count", 0) or 0)}

            elif cat == CATEGORY_GROUPS_UNUSED and not nodes_selected:
                parent = self._stats.get(CATEGORY_GROUPS) or {}
                stat = {"count": int(parent.get("count", 0) or 0)}

            lbl.setText(
                _format_category_info(
                    cat, stat, nodes_selected=nodes_selected,
                )
            )


# falls back to None when no icon matches the category
_PICKER_ICON_FOR_CATEGORY = {
    CATEGORY_FILE_IDS: "file_ids",
    CATEGORY_GROUPS: "groups",
    CATEGORY_LOCKS: "locks",
    CATEGORY_ENV_PATHS: "env",
    CATEGORY_SCRIPT_WRAP: "script",
    CATEGORY_NODE_RESULTS: "generated",
    CATEGORY_GLOBALS: "globals",
    CATEGORY_SHARED: "shared_folder",
    CATEGORY_NODES: "node",
    CATEGORY_BUILD_SETS: "build_sets",
    CATEGORY_TEST_SETS: "test_sets",
    CATEGORY_TIME_MACHINE: "time_machine",
    CATEGORY_COMMENTS: "comment",
}


# shorter labels for the picker tree - confirm summary still uses CATEGORY_LABELS
_PICKER_LABEL_FOR_CATEGORY = {
    CATEGORY_FILE_IDS: "File ID rules",
    CATEGORY_GROUPS: "Required by selected nodes (auto)",
    CATEGORY_GROUPS_UNUSED: "Include unused too",
    CATEGORY_LOCKS: "Locks",
    CATEGORY_ENV_PATHS: "Env & Paths",
    CATEGORY_SCRIPT_WRAP: "Script prefix / suffix",
    CATEGORY_NODES: "Graph & manual files",
    CATEGORY_NODE_RESULTS: "Last output",
    CATEGORY_TIME_MACHINE: "Time machine",
    CATEGORY_COMMENTS: "Comments",
    CATEGORY_BUILD_SETS: "Required by selected nodes (auto)",
    CATEGORY_BUILD_SETS_UNUSED: "Include unused too",
    CATEGORY_TEST_SETS: "Required by selected nodes (auto)",
    CATEGORY_TEST_SETS_UNUSED: "Include unused too",
}


def _format_category_info(
    cat: str,
    stat: dict[str, Any] | None,
    *,
    nodes_selected: bool = True,
) -> str:
    # None means "no stats block" (legacy archive); empty dict is valid (0 entries)
    if stat is None:
        return "Available in this archive."

    if cat == CATEGORY_FILE_IDS:
        return f"{stat.get('count', 0)} File ID rule(s)"

    if cat == CATEGORY_GROUPS:
        # required-by-nodes count - mirrors the build/test set phrasing
        ref = int(stat.get("referenced", 0) or 0) if nodes_selected else 0
        return (
            f"{ref} group(s) required by selected nodes"
            if ref else
            "No selected nodes use a group"
        )

    if cat == CATEGORY_GROUPS_UNUSED:
        # with nodes off, "unused" effectively covers the whole pool
        cnt = int(stat.get("count", 0) or 0)
        return f"{cnt} unused group(s) - none of the exported nodes use them"

    if cat == CATEGORY_LOCKS:
        return f"{stat.get('count', 0)} lock(s)"

    if cat == CATEGORY_ENV_PATHS:
        bits = []

        if stat.get("env_vars"):
            bits.append(f"{stat['env_vars']} env var(s)")

        if stat.get("path_append"):
            bits.append(f"{stat['path_append']} PATH entry(ies)")

        return ", ".join(bits) if bits else "No env / paths configured."

    if cat == CATEGORY_SCRIPT_WRAP:
        bits = []

        if stat.get("script_prefix"):
            bits.append(f"{stat['script_prefix']} prefix(es)")

        if stat.get("script_suffix"):
            bits.append(f"{stat['script_suffix']} suffix(es)")

        return ", ".join(bits) if bits else "No prefix / suffix configured."

    # legacy archives keyed everything as "settings"
    if cat == CATEGORY_SETTINGS:
        bits = []

        if stat.get("file_ids"):
            bits.append(f"{stat['file_ids']} File ID rule(s)")

        if stat.get("labels"):
            bits.append(f"{stat['labels']} group(s)")

        if stat.get("locks"):
            bits.append(f"{stat['locks']} lock(s)")

        if stat.get("env_vars"):
            bits.append(f"{stat['env_vars']} env var(s)")

        if stat.get("path_append"):
            bits.append(f"{stat['path_append']} PATH entry(ies)")

        return ", ".join(bits) if bits else "Project settings only."

    if cat in (CATEGORY_GLOBALS, CATEGORY_SHARED):
        files = stat.get("files", 0)
        size = int(stat.get("size_bytes", 0) or 0)

        if not files:
            return "No files."

        return f"{files} file(s) . {_format_size(size)}"

    if cat == CATEGORY_NODES:
        n = stat.get("count", 0)
        m = stat.get("manual_files", 0)
        return f"{n} node(s) . {m} manual file(s)"

    if cat == CATEGORY_BUILD_SETS:
        ref = int(stat.get("referenced", 0) or 0) if nodes_selected else 0
        kind = "build"
        return (
            f"{ref} {kind} set(s) required by selected nodes"
            if ref else
            "No selected nodes use a build set"
        )

    if cat == CATEGORY_TEST_SETS:
        ref = int(stat.get("referenced", 0) or 0) if nodes_selected else 0
        kind = "test"
        return (
            f"{ref} {kind} set(s) required by selected nodes"
            if ref else
            "No selected nodes use a test set"
        )

    if cat in (CATEGORY_BUILD_SETS_UNUSED, CATEGORY_TEST_SETS_UNUSED):
        # with nodes off, "unused" covers the full pool; with nodes on, only the unreferenced
        cnt = int(stat.get("count", 0) or 0)
        return f"{cnt} unused set(s) - none of the exported nodes use them"

    if cat == CATEGORY_TIME_MACHINE:
        snapshots = stat.get("snapshots", 0)
        files = stat.get("files", 0)
        size = int(stat.get("size_bytes", 0) or 0)

        if not snapshots:
            return "No history snapshots."

        return f"{snapshots} snapshot(s) . {files} file(s) . {_format_size(size)}"
    if cat == CATEGORY_NODE_RESULTS:
        n = stat.get("nodes_with_results", 0)
        f = stat.get("generated_files", 0)
        size = int(stat.get("generated_files_bytes", 0) or 0)

        if not n and not f:
            return "No run state to export."

        if size > 0:
            return (
                f"{n} node(s) with results . "
                f"{f} generated file(s) . {_format_size(size)}"
            )

        return f"{n} node(s) with results . {f} generated file(s)"

    if cat == CATEGORY_COMMENTS:
        cnt = stat.get("count", 0)
        return f"{cnt} comment(s)" if cnt else "No comments."

    return "Available in this archive."


class ExportProjectDialog(QW.QDialog):
    """
    pick categories + destination and write the archive
    """

    def __init__(
        self,
        project: Project,
        parent: QW.QWidget | None = None,
        *,
        selected_node_ids: list[str] | None = None,
        selected_comment_ids: list[str] | None = None,
    ) -> None:
        super().__init__(parent)

        self.project = project

        # non-empty selected_* means "Export selected" - filter to that subset
        self._selected_node_ids: list[str] = list(selected_node_ids or [])
        self._selected_comment_ids: list[str] = list(selected_comment_ids or [])
        self._subset_mode: bool = bool(
            self._selected_node_ids
            or self._selected_comment_ids
        )

        self.setWindowTitle(
            "Export selected" if self._subset_mode else "Export project"
        )
        self.setWindowIcon(_icon("outgoing_packed") if self._subset_mode else _icon("outgoing"))
        self.resize(560, 540)

        self._zip_path: Path | None = None

        v = QW.QVBoxLayout(self)

        # subset mode names the exact node/comment counts so the user can sanity-check
        if self._subset_mode:
            sn = len(self._selected_node_ids)
            sc = len(self._selected_comment_ids)

            bits = []

            if sn:
                bits.append(f"{sn} node{'s' if sn != 1 else ''}")

            if sc:
                bits.append(f"{sc} comment{'s' if sc != 1 else ''}")

            header_text = (
                "Bundling the " + " + ".join(bits) + " currently selected "
                """on the canvas into a single compressed archive (.htkproj.zip). Other nodes / comments are excluded - use File > Export project to bundle the whole project."""
            )

        else:
            header_text = (
                """Bundle the parts of this project that you want into a single compressed archive (.htkproj.zip). Files stream from disk - the archive is never loaded entirely into memory."""
            )

        v.addWidget(QW.QLabel(header_text))
        v.addSpacing(6)

        # honours the subset filter so the numbers reflect what's actually being packed
        nf, cf = self._current_filters()
        live_stats = _archive._compute_export_stats(
            self.project,
            set(ALL_CATEGORIES),
            node_filter=nf,
            comment_filter=cf,
        )

        # everything except the "include unused" opt-ins - required is auto-on with nodes
        default_checked = set(ALL_CATEGORIES) - {
            CATEGORY_BUILD_SETS_UNUSED,
            CATEGORY_TEST_SETS_UNUSED,
            CATEGORY_GROUPS_UNUSED,
        }

        self._picker = _CategoryPicker(
            "What to include",
            list(ALL_CATEGORIES),
            default_checked=default_checked,
            stats=live_stats,
        )
        self._picker.install_required_set_lock()

        # scrollable so 8 expanded sections don't overflow the dialog
        picker_scroll = QW.QScrollArea()
        picker_scroll.setWidgetResizable(True)
        picker_scroll.setFrameShape(QW.QFrame.NoFrame)
        picker_scroll.setWidget(self._picker)

        v.addWidget(picker_scroll, 1)

        # editable so paste/rename works without fighting the file dialog;
        # _zip_path mirrors the field via textChanged so submit sees the live value
        path_row = QW.QHBoxLayout()
        path_row.addWidget(QW.QLabel("Save to:"))

        self._path_edit = QW.QLineEdit()
        self._path_edit.setPlaceholderText(
            "/path/to/export.htkproj.zip"
        )
        self._path_edit.textChanged.connect(self._on_path_text_changed)

        path_row.addWidget(self._path_edit, 1)

        b_browse = QW.QPushButton("Choose...")
        b_browse.clicked.connect(self._on_browse)
        path_row.addWidget(b_browse)

        v.addLayout(path_row)

        # subset exports get a "-selection" suffix so they don't clobber a full archive nearby
        suffix = "-selection" if self._subset_mode else ""
        default_name = f"{self.project.root.name}{suffix}.htkproj.zip"

        self._zip_path = self.project.root.parent / default_name
        self._path_edit.setText(str(self._zip_path))

        # estimate is raw bytes - actual zip size is smaller after deflate
        footer = QW.QHBoxLayout()

        self._size_label = QW.QLabel("")
        self._size_label.setStyleSheet(f"color: {_T.FG_SECONDARY};")

        footer.addWidget(self._size_label)
        footer.addStretch(1)

        buttons = QW.QDialogButtonBox(QW.QDialogButtonBox.Ok | QW.QDialogButtonBox.Cancel)
        buttons.button(QW.QDialogButtonBox.Ok).setText("Export")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)

        footer.addWidget(buttons)
        v.addLayout(footer)

        self._picker.on_selection_changed(self._refresh_size_estimate)
        self._refresh_size_estimate()

    def _current_filters(self) -> tuple[set[str] | None, set[str] | None]:
        if not self._subset_mode:
            return None, None
        return (
            set(self._selected_node_ids),
            set(self._selected_comment_ids),
        )

    def _refresh_size_estimate(self) -> None:
        cats = self._picker.selected()
        stats = self._picker.stats()
        total = 0

        if CATEGORY_GLOBALS in cats:
            total += int(
                (stats.get(CATEGORY_GLOBALS) or {}).get("size_bytes", 0) or 0
            )

        if CATEGORY_SHARED in cats:
            total += int(
                (stats.get(CATEGORY_SHARED) or {}).get("size_bytes", 0) or 0
            )

        if CATEGORY_TIME_MACHINE in cats:
            total += int(
                (stats.get(CATEGORY_TIME_MACHINE) or {}).get("size_bytes", 0) or 0
            )

        if CATEGORY_NODES in cats:
            total += int(
                (stats.get(CATEGORY_NODES) or {}).get("manual_files_bytes", 0) or 0
            )

        if CATEGORY_NODE_RESULTS in cats:
            # generated files aren't counted under CATEGORY_NODES (manual only)
            total += int(
                (stats.get(CATEGORY_NODE_RESULTS) or {}).get("generated_files_bytes", 0) or 0
            )

        if total <= 0:
            self._size_label.setText("Estimated size: ~0 B")

        else:
            self._size_label.setText(
                f"Estimated size (uncompressed): ~{_format_size(total)}"
            )

    def _on_browse(self) -> None:
        start = (
            str(self._zip_path) if self._zip_path is not None
            else str(self.project.root.parent)
        )
        d, _ = QW.QFileDialog.getSaveFileName(
            self, "Save project archive", start, ARCHIVE_FILTER,
        )

        if not d:
            return

        if not d.endswith(".zip"):
            d += ".htkproj.zip"

        self._zip_path = Path(d)
        self._path_edit.setText(str(self._zip_path))

    def _on_path_text_changed(self, text: str) -> None:
        s = (text or "").strip()
        self._zip_path = Path(s) if s else None

    def _on_accept(self) -> None:
        cats = self._picker.selected()

        if not cats:
            QW.QMessageBox.warning(
                self, "Nothing selected",
                "Tick at least one category to export.",
            )
            return

        if self._zip_path is None:
            QW.QMessageBox.warning(
                self, "No destination",
                "Type or choose a destination .zip path before exporting.",
            )
            return

        # auto-suffix for bare filenames - same as the file-picker path
        if self._zip_path.suffix.lower() not in (".zip",):
            self._zip_path = self._zip_path.with_name(
                self._zip_path.name + ".htkproj.zip"
            )

            self._path_edit.blockSignals(True)

            try:
                self._path_edit.setText(str(self._zip_path))
            finally:
                self._path_edit.blockSignals(False)

        # otherwise a typo'd folder blows up deep in the streaming write
        try:
            self._zip_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            QW.QMessageBox.critical(
                self, "Invalid destination",
                f"Cannot create parent folder '{self._zip_path.parent}': {e}",
            )
            return

        # confirm overwrite - the export writes to .part and only replace()s on success
        if self._zip_path.exists():
            if QW.QMessageBox.question(
                self, "Overwrite?",
                f"'{self._zip_path.name}' already exists. Overwrite it?",
            ) != QW.QMessageBox.Yes:
                return

        # picker stays visible under the progress dialog - hiding it has caused
        # shiboken crashes on Windows mid-exec
        nf, cf = self._current_filters()
        try:
            _run_with_progress(
                self,
                "Exporting project",
                lambda rep: _archive.export_project(
                    self.project,
                    cats,
                    self._zip_path,
                    reporter=rep,
                    node_filter=nf,
                    comment_filter=cf,
                ),
            )
        except (OSError, ValueError) as e:
            QW.QMessageBox.critical(self, "Export failed", str(e))
            return

        self.accept()


def run_export(
    project: Project,
    parent: QW.QWidget | None = None,
    *,
    selected_node_ids: list[str] | None = None,
    selected_comment_ids: list[str] | None = None,
) -> Path | None:
    """
    open the export dialog; returns the written path or None if cancelled
    """
    dlg = ExportProjectDialog(
        project,
        parent,
        selected_node_ids=selected_node_ids,
        selected_comment_ids=selected_comment_ids,
    )

    if dlg.exec() == QW.QDialog.Accepted:
        return dlg._zip_path

    return None


# ---------------------------------------------------------------------------
# Import as new project
# ---------------------------------------------------------------------------


def run_import_new(parent: QW.QWidget | None = None) -> Path | None:
    """
    pick an archive + destination project folder, extract
    """
    src, _ = QW.QFileDialog.getOpenFileName(
        parent,
        "Import project from archive",
        "",
        ARCHIVE_FILTER,
    )

    if not src:
        return None

    src_path = Path(src)

    try:
        info = _archive.inspect_archive(src_path)
    except ValueError as e:
        QW.QMessageBox.critical(parent, "Invalid archive", str(e))
        return None

    # ShowDirsOnly because the native picker hides empty folders the user just made
    chosen = QW.QFileDialog.getExistingDirectory(
        parent,
        """Choose destination folder for the imported project (use 'New folder' to make a fresh one)""",
        "",
        QW.QFileDialog.ShowDirsOnly,
    )

    if not chosen:
        return None

    dest = Path(chosen)

    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        QW.QMessageBox.critical(parent, "Import failed", f"Cannot create '{dest}': {e}")
        return None

    if any(dest.iterdir()):
        # mirrors New Project's prompt - existing names overwrite, others stay
        prompt = (
            f"'{dest.name}' is not empty. Extract the archive into it anyway?"
            f"\n\nExisting files with the same names will be overwritten by "
            f"the incoming versions; everything else is left alone."
        )

        if QW.QMessageBox.question(
            parent,
            "Folder not empty",
            prompt,
        ) != QW.QMessageBox.Yes:
            return None

        # extract_to_new_project refuses non-empty dests - use lower-level extract
        try:
            _run_with_progress(
                parent,
                "Importing project",
                lambda rep: _extract_into_existing_dir(
                    src_path,
                    dest,
                    info,
                    reporter=rep,
                ),
            )
        except (OSError, ValueError) as e:
            QW.QMessageBox.critical(parent, "Import failed", str(e))
            return None

        return dest

    try:
        _run_with_progress(
            parent,
            "Importing project",
            lambda rep: _archive.extract_to_new_project(
                src_path,
                dest,
                reporter=rep,
            ),
        )

    except ValueError as e:
        QW.QMessageBox.critical(parent, "Import failed", str(e))
        return None

    except OSError as e:
        QW.QMessageBox.critical(parent, "Import failed", f"I/O error: {e}")
        return None

    return dest


def _extract_into_existing_dir(
    zip_path: Path,
    dest: Path,
    info: ArchiveInfo,
    reporter: Any | None = None,
) -> None:
    """
    extract_to_new_project but tolerates a non-empty destination
    """
    rep = reporter or _archive._NULL_REPORTER

    proj_json = dest / "project.json"

    if proj_json.exists():
        backup = dest / "project.json.bak"

        try:
            _sh.copy2(proj_json, backup)
        except OSError:
            pass

    with _zf.ZipFile(zip_path, "r") as zf:
        members = [
            m for m in zf.infolist()
            if not m.is_dir() and m.filename != _archive.MANIFEST_NAME
        ]
        node_files = [
            m for m in members
            if m.filename.startswith("nodes/") and "/files/" in m.filename
        ]
        node_history = [
            m for m in members
            if m.filename.startswith("nodes/") and "/history/" in m.filename
        ]
        global_members = [m for m in members if m.filename.startswith("global/")]
        shared_members = [m for m in members if m.filename.startswith("shared/")]

        stages: list[tuple[str, list]] = []

        if node_files:
            stages.append(("Extracting node files", node_files))

        if node_history:
            stages.append(("Extracting time machine", node_history))

        if global_members:
            stages.append(("Extracting global resources", global_members))

        if shared_members:
            stages.append(("Extracting shared files", shared_members))

        stages.append(("Writing project.json", []))

        rep.begin(len(stages))
        data = info.data

        for label, member_list in stages:
            rep.stage(label, len(member_list) or 1)

            if not member_list:
                rep.tick("project.json")
                continue

            for m in member_list:
                name = m.filename

                if name.startswith("nodes/"):
                    rest = name[len("nodes/"):]
                    node_id, _, sub = rest.partition("/")

                    if not sub:
                        continue

                    node_d = next(
                        (
                            nd for nd in data.get("nodes", [])
                            if nd.get("id") == node_id
                        ),
                        None,
                    )

                    if node_d is None:
                        continue

                    if node_d.get("kind") == "group_output":
                        continue

                    node_dir = _archive._node_dir_from_meta(dest, node_d)

                    if sub.startswith("files/"):
                        rel = sub[len("files/"):]

                        if rel:
                            rep.tick(f"{node_d.get('name', '')}/{rel}")
                            _archive._stream_extract(zf, m, node_dir / rel)

                    elif sub.startswith("history/"):
                        rel = sub[len("history/"):]

                        if rel:
                            rep.tick(f"{node_d.get('name', '')}/{rel}")
                            _archive._stream_extract(
                                zf, m, node_dir / _rh.HISTORY_DIRNAME / rel,
                            )

                elif name.startswith("global/"):
                    rel = name[len("global/"):]

                    if rel:
                        rep.tick(rel)
                        _archive._stream_extract(
                            zf, m, dest / Project.GLOBAL_DIR_NAME / rel,
                        )

                elif name.startswith("shared/"):
                    rel = name[len("shared/"):]

                    if rel:
                        rep.tick(rel)
                        _archive._stream_extract(
                            zf, m, dest / Project.SHARED_DIR_NAME / rel,
                        )

    _archive._write_fresh_project_json(dest, info, set(info.available))
    rep.done()


# ---------------------------------------------------------------------------
# Import into current project
# ---------------------------------------------------------------------------


class _ConflictPage(QW.QWidget):
    """
    base for one conflict page in the import dialog
    """

    validity_changed = Signal()

    def __init__(self, conflict: Any, parent: QW.QWidget | None = None) -> None:
        super().__init__(parent)

        self.conflict = conflict
        self.button_group = QW.QButtonGroup(self)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)

        self._build_ui(v)

    def _build_ui(self, v: QW.QVBoxLayout) -> None:
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def validation_error(self) -> str:
        """
        empty string means valid - Next can proceed
        """
        return ""


# ---- section helpers ----
# wraps the inspector's CollapsibleGroupBox


_AMBER_HEADER_OVERLAY = (
    f"""
    QToolButton {{
      border: 1px solid {_T.ACCENT};
      color: {_T.ACCENT_HOVER};
    }}
    QToolButton:checked {{
      border-bottom-left-radius: 0;
      border-bottom-right-radius: 0;
      color: {_T.ACCENT_HOVER};
    }}
    """
)


def _highlight_section_header(section: CollapsibleGroupBox) -> None:
    section._header.setStyleSheet(
        section._header.styleSheet() + _AMBER_HEADER_OVERLAY,
    )


def _set_section_undecided_tint(
    section: CollapsibleGroupBox,
    undecided: bool,
) -> None:
    if not hasattr(section, "_orig_header_style"):
        section._orig_header_style = section._header.styleSheet()

    base = section._orig_header_style

    if undecided:
        section._header.setStyleSheet(base + _AMBER_HEADER_OVERLAY)

    else:
        section._header.setStyleSheet(base)


def _set_section_card_color(section: CollapsibleGroupBox, bg: str) -> None:
    section._body.setStyleSheet(
        f"""
        #_collapsible_body {{
          background: {bg};
          border: 1px solid {_T.BORDER_SOFT};
          border-top: 0;
          border-bottom-left-radius: 8px;
          border-bottom-right-radius: 8px;
        }}
        """
    )

    section._header.setStyleSheet(
        f"""
        QToolButton {{
          text-align: left;
          padding: 6px 10px;
          background: {bg};
          border: 1px solid {_T.BORDER_SOFT};
          border-radius: 8px;
          color: {_T.FG_SECONDARY};
          font-weight: 600;
        }}
        QToolButton:hover {{
          background: {_T.BG_HOVER};
          color: {_T.FG_PRIMARY};
        }}
        QToolButton:checked {{
          border-bottom-left-radius: 0;
          border-bottom-right-radius: 0;
          color: {_T.FG_PRIMARY};
        }}
        """
    )

    # drop the cached pre-retint style so undecided-tint overlays on the new base
    if hasattr(section, "_orig_header_style"):
        del section._orig_header_style


def _pair_collapsibles(
    left: CollapsibleGroupBox,
    right: CollapsibleGroupBox,
) -> None:
    left._header.toggled.connect(right.setChecked)
    right._header.toggled.connect(left.setChecked)


def _make_section(
    title: str,
    *,
    icon: str | None = None,
    expanded: bool = True,
) -> CollapsibleGroupBox:
    box = CollapsibleGroupBox(title, icon=icon)
    box.setChecked(expanded)

    return box


# ---- side-pane helpers ----
# Current/Incoming layout is fixed: left = what's in the project, right = the archive

SIDE_ICON_CURRENT = "current"
SIDE_ICON_INCOMING = "incoming"


class _StaticSection(QW.QFrame):
    """
    pill-on-top + body-below visual like CollapsibleGroupBox, but no toggle
    """

    def __init__(
        self,
        title: str,
        *,
        icon: str | None = None,
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QW.QToolButton()
        head.setEnabled(False)  # visual only
        head.setText(f"  {title}")

        if icon:
            head.setIcon(_icon(icon))
            head.setIconSize(QC.QSize(18, 18))

        head.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        head.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        head.setStyleSheet(
            f"""
            QToolButton {{
              text-align: left;
              padding: 6px 10px;
              background: {_T.BG_PANEL};
              border: 1px solid {_T.BORDER_SOFT};
              border-top-left-radius: 8px;
              border-top-right-radius: 8px;
              border-bottom-left-radius: 0;
              border-bottom-right-radius: 0;
              color: {_T.FG_PRIMARY};
              font-weight: 600;
            }}
            QToolButton:disabled {{
              color: {_T.FG_PRIMARY};
            }}
            """
        )

        outer.addWidget(head)

        self._body = QW.QFrame()
        self._body.setObjectName("_static_section_body")
        self._body.setStyleSheet(
            f"""
            #_static_section_body {{
              background: {_T.BG_PANEL};
              border: 1px solid {_T.BORDER_SOFT};
              border-top: 0;
              border-bottom-left-radius: 8px;
              border-bottom-right-radius: 8px;
            }}
            """
        )

        outer.addWidget(self._body, 1)

    def body(self) -> QW.QFrame:
        return self._body


class _SidePane(QW.QFrame):
    """
    Compact framed pane with an icon + side-name header at the top and arbitrary content below
    """

    def __init__(
        self,
        side_label: str,
        side_icon: str,
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self.setObjectName("_side_pane")
        # subtle pill outline - lighter than QGroupBox
        self.setStyleSheet(
            f"""
            #_side_pane {{
              background: {_T.BG_PANEL};
              border: 1px solid {_T.BORDER_SOFT};
              border-radius: 8px;
            }}
            """
        )

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(8)

        head = QW.QHBoxLayout()
        head.setSpacing(6)

        ico = QW.QLabel()
        # bigger than menu icons so the side identification reads at a glance
        pix = _icon(side_icon).pixmap(20, 20)

        if not pix.isNull():
            ico.setPixmap(pix)

        head.addWidget(ico)

        title = QW.QLabel(f"<b>{side_label}</b>")
        title.setTextFormat(Qt.RichText)

        head.addWidget(title)
        head.addStretch(1)

        v.addLayout(head)

        # subclasses call content_layout() and add their widgets
        self._content = QW.QWidget()
        self._content_layout = QW.QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(6)

        v.addWidget(self._content, 1)

    def content_layout(self) -> QW.QVBoxLayout:
        return self._content_layout


class _PaneGroup:
    """
    bundle _SidePane widgets so a single set_dim call fades all of them
    """

    def __init__(self, *panes: QW.QWidget) -> None:
        self._panes: tuple[QW.QWidget, ...] = panes

    def set_dim(self, dimmed: bool) -> None:
        for pane in self._panes:
            _set_pane_dim(pane, dimmed)


class _HScrollArea(QW.QScrollArea):
    """
    horizontal-only scroll area - height grows to fit content
    """

    def __init__(self, parent: QW.QWidget | None = None) -> None:
        super().__init__(parent)

        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setSizePolicy(QW.QSizePolicy.Preferred, QW.QSizePolicy.Fixed)
        self.setWidgetResizable(True)

    def _content_height(self) -> int:
        w = self.widget()

        if w is None:
            return super().sizeHint().height()

        # widget.sizeHint() is stale before first paint; layout hint is accurate
        lay = w.layout()

        if lay is not None:
            h = lay.minimumSize().height()

            if h <= 0:
                h = lay.sizeHint().height()

        else:
            h = w.sizeHint().height()

        # reserve hbar room so the layout doesn't shift when content first overflows
        hbar = self.horizontalScrollBar()

        if hbar is not None:
            h += hbar.sizeHint().height()

        return h + 2  # frame border fudge

    def sizeHint(self) -> QC.QSize:
        base = super().sizeHint()

        return QC.QSize(base.width(), self._content_height())

    def minimumSizeHint(self) -> QC.QSize:
        base = super().minimumSizeHint()

        return QC.QSize(base.width(), self._content_height())


def _make_column_header(side: str, side_icon: str) -> QW.QWidget:
    head = QW.QWidget()

    h = QW.QHBoxLayout(head)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(6)

    ico = QW.QLabel()
    pix = _icon(side_icon).pixmap(18, 18)

    if not pix.isNull():
        ico.setPixmap(pix)

    h.addWidget(ico)

    title = QW.QLabel(f"<b>{side}</b>")
    title.setTextFormat(Qt.RichText)

    h.addWidget(title)
    h.addStretch(1)

    return head


def _make_field_label(text: str) -> QW.QLabel:
    lbl = QW.QLabel(text)
    lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")
    lbl.setAlignment(Qt.AlignRight | Qt.AlignTop)

    return lbl


# same status colours the canvas pills use
_STATUS_COLOR_FOR_STATE = {
    "new": _T.STATUS_NEW,
    "queued": _T.STATUS_QUEUED,
    "running": _T.STATUS_RUNNING,
    "ok": _T.STATUS_OK,
    "ok_stale": _T.STATUS_OK_STALE,
    "failed": _T.STATUS_FAILED,
    "manual": _T.STATUS_MANUAL,
    "none": _T.STATUS_NEW,
    "test_queued": _T.STATUS_TEST_QUEUED,
    "test_failed": _T.STATUS_TEST_FAILED,
}


def _make_status_badge(state: str, *, kind: str = "build") -> QW.QWidget:
    state_norm = (state or "").strip().lower() or "-"

    if kind == "test":
        if state_norm == "queued":
            colour = _T.STATUS_TEST_QUEUED

        elif state_norm == "failed":
            colour = _T.STATUS_TEST_FAILED

        else:
            colour = _STATUS_COLOR_FOR_STATE.get(state_norm, _T.STATUS_NEW)

    else:
        colour = _STATUS_COLOR_FOR_STATE.get(state_norm, _T.STATUS_NEW)

    label = QW.QLabel(state_norm)
    label.setAlignment(Qt.AlignCenter)
    label.setStyleSheet(
        f"""
        background: {colour};
        color: {_T.FG_PRIMARY};
        border: 1px solid {_T.BORDER};
        border-radius: 8px;
        padding: 1px 10px;
        font-weight: 600;
        """
    )
    label.setMinimumWidth(64)
    label.setMaximumWidth(140)

    return label


def _comparison_row(left: QW.QWidget, right: QW.QWidget) -> QW.QHBoxLayout:
    row = QW.QHBoxLayout()
    row.setSpacing(10)
    row.addWidget(left, 1)
    row.addWidget(right, 1)

    return row


def _set_pane_dim(box: QW.QWidget, dimmed: bool) -> None:
    if dimmed:
        eff = QW.QGraphicsOpacityEffect(box)
        eff.setOpacity(0.40)
        box.setGraphicsEffect(eff)

    else:
        box.setGraphicsEffect(None)


def _file_id_color_chip(color: str) -> str:
    if not color:
        return ""

    return (
        f"<span style='display:inline-block; width:10px; height:10px; "
        f"background:{color}; border:1px solid #2c2930; "
        f"vertical-align:middle;'></span>"
    )


class _FileIDConflictPage(_ConflictPage):

    def __init__(
        self,
        project: Project,
        conflict: FileIDConflict,
        parent: QW.QWidget | None = None,
    ) -> None:
        self._project = project
        super().__init__(conflict, parent)

    def _build_ui(self, v: QW.QVBoxLayout) -> None:
        c: FileIDConflict = self.conflict

        title = QW.QLabel(
            f"<b>File ID conflict:</b> <code>{c.incoming_id}</code>"
        )
        title.setTextFormat(Qt.RichText)

        v.addWidget(title)

        # both panes always visible - compare patterns at a glance
        def _build_side(
            pane: _SidePane,
            pattern: str,
            descr: str,
            color: str,
            editor: bool,
        ) -> None:
            f = QW.QFormLayout()
            f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

            pat_lbl = QW.QLabel(f"<code>{pattern or '-'}</code>")
            pat_lbl.setTextFormat(Qt.RichText)

            f.addRow("Pattern:", pat_lbl)

            descr_lbl = QW.QLabel(descr or "-")
            descr_lbl.setWordWrap(True)

            f.addRow("Description:", descr_lbl)

            chip = _file_id_color_chip(color)
            color_lbl = QW.QLabel(f"{chip} <code>{color or '(auto)'}</code>")
            color_lbl.setTextFormat(Qt.RichText)

            f.addRow("Colour:", color_lbl)

            f.addRow("Writable:", QW.QLabel("yes" if editor else "no"))

            pane.content_layout().addLayout(f)
            pane.content_layout().addStretch(1)

        self._existing_pane = _SidePane("Current", SIDE_ICON_CURRENT)
        _build_side(
            self._existing_pane,
            c.existing_pattern,
            c.existing_description,
            c.existing_color,
            c.existing_editor_allowed,
        )

        self._incoming_pane = _SidePane("Incoming", SIDE_ICON_INCOMING)
        _build_side(
            self._incoming_pane,
            c.incoming_pattern,
            c.incoming_description,
            c.incoming_color,
            c.incoming_editor_allowed,
        )

        v.addLayout(
            _comparison_row(self._existing_pane, self._incoming_pane),
            1,
        )

        v.addWidget(_decision_separator())

        if c.fields_equal:
            note = QW.QLabel(
                """Pattern matches - incoming references will be folded into the existing rule automatically."""
            )
            note.setStyleSheet("color: #5b7d3a;")
            note.setWordWrap(True)

            v.addWidget(note)

            self._buttons = _DecisionButtonRow()
            self._buttons.add_button(
                0, "Merge (reuse existing)", "merge",
                sub_text="Identical patterns - silently fold incoming references.",
            )
            self._buttons.set_checked_id(0)

            v.addWidget(self._buttons)

            return

        self._buttons = _DecisionButtonRow()
        self._buttons.add_button(
            0,
            "Keep existing",
            "current",
            sub_text="Use the current project's pattern.",
        )
        self._buttons.add_button(
            1,
            "Keep incoming",
            "incoming",
            sub_text="Overwrite the current rule with the imported one.",
        )
        self._buttons.add_button(
            2,
            "Add as new",
            "add",
            has_rename=True,
            rename_label="New ID:",
            rename_default=f"{c.incoming_id}_IMPORTED",
        )

        v.addWidget(self._buttons)
        self._buttons.set_checked_id(0)

        self._buttons.decision_changed.connect(self._on_decision_changed)
        self._buttons.text_changed.connect(
            lambda: self.validity_changed.emit()
        )

        self._on_decision_changed()

    def _on_decision_changed(self) -> None:
        # dim the losing side; rename keeps both clear
        bid = self._buttons.checked_id()

        _set_pane_dim(self._existing_pane, bid == 1)
        _set_pane_dim(self._incoming_pane, bid == 0)

        self.validity_changed.emit()

    def commit(self) -> None:
        c: FileIDConflict = self.conflict

        if c.fields_equal:
            c.decision = FILE_ID_DECISION_REUSE
            return

        bid = self._buttons.checked_id()

        if bid == 0:
            c.decision = FILE_ID_DECISION_KEEP_SOURCE

        elif bid == 1:
            c.decision = FILE_ID_DECISION_KEEP_INCOMING

        elif bid == 2:
            c.decision = FILE_ID_DECISION_RENAME
            c.rename_to = self._buttons.text_for(2).strip()

        else:
            c.decision = FILE_ID_DECISION_KEEP_SOURCE

    def validation_error(self) -> str:
        c: FileIDConflict = self.conflict

        if c.fields_equal:
            return ""

        if self._buttons.checked_id() != 2:
            return ""

        new_name = self._buttons.text_for(2).strip()

        if not new_name:
            return "New ID cannot be empty."

        if new_name == c.incoming_id:
            return "New ID matches the conflicting rule - pick a different name."

        if new_name in self._project.file_ids:
            return f"'{new_name}' already exists in this project."

        # must look like {ID} placeholder - matches the editor's word-completer regex
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", new_name):
            return (
                "File IDs use upper-case letters, digits, and "
                "underscores; must start with a letter or '_'."
            )

        return ""


class _SettingsConflictsPage(QW.QWidget):
    """
    one combined page for File ID / Group / Lock / Script-wrap / Env / PATH conflicts
    """

    validity_changed = Signal()

    def __init__(
        self,
        project: Project,
        file_id_conflicts: list[FileIDConflict],
        label_conflicts: list[LabelConflict],
        lock_conflicts: list[LockConflict],
        script_wrap_conflicts: list[ScriptWrapConflict] | None = None,
        env_vars_conflict: BulkSettingsConflict | None = None,
        path_append_conflict: BulkSettingsConflict | None = None,
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self._project = project
        self._fid_conflicts = file_id_conflicts
        self._label_conflicts = label_conflicts
        self._lock_conflicts = lock_conflicts
        self._wrap_conflicts = list(script_wrap_conflicts or [])
        self._env_conflict = env_vars_conflict
        self._paths_conflict = path_append_conflict

        # (kind, conflict, button_row, section) - section is kept for header tint
        self._items: list[
            tuple[str, Any, _DecisionButtonRow, QW.QWidget]
        ] = []

        self._build_ui()

    def _build_ui(self) -> None:
        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        title = QW.QLabel("<b>Settings conflicts</b>")
        title.setTextFormat(Qt.RichText)

        outer.addWidget(title)
        outer.addWidget(
            QW.QLabel(
                """Project-wide settings that need a decision. Scroll, pick, and continue."""
            )
        )

        body = QW.QWidget()
        # darker bg so each BG_PANEL section reads as a card, not a continuous slab
        body.setObjectName("_settings_page_body")
        body.setStyleSheet(
            f"""
            #_settings_page_body {{
              background: {_T.BG_APP};
            }}
            """
        )

        bv = QW.QVBoxLayout(body)
        bv.setContentsMargins(8, 8, 8, 8)
        bv.setSpacing(14)

        # auto-reusable file IDs don't need a decision
        fid_conflicts = [c for c in self._fid_conflicts if not c.fields_equal]
        # every label conflict surfaces - the node-membership fold needs explicit OK
        label_conflicts = list(self._label_conflicts)
        # show all locks even when fields-equal so the user sees the silent fold
        lock_conflicts = list(self._lock_conflicts)

        nothing_to_resolve = not (
            fid_conflicts or label_conflicts or lock_conflicts
            or self._wrap_conflicts
            or self._env_conflict or self._paths_conflict
        )

        if nothing_to_resolve:
            none_lbl = QW.QLabel(
                """Nothing to resolve in this category - every File ID, group, lock, and project setting either auto-reuses or doesn't collide."""
            )
            none_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")
            none_lbl.setWordWrap(True)

            bv.addWidget(none_lbl)

        for c in fid_conflicts:
            bv.addWidget(self._build_fid_section(c))

        for c in label_conflicts:
            bv.addWidget(self._build_label_section(c))

        for c in lock_conflicts:
            bv.addWidget(self._build_lock_section(c))

        for c in self._wrap_conflicts:
            bv.addWidget(self._build_script_wrap_section(c))

        if self._env_conflict is not None:
            bv.addWidget(self._build_env_vars_section(self._env_conflict))

        if self._paths_conflict is not None:
            bv.addWidget(self._build_path_append_section(self._paths_conflict))

        bv.addStretch(1)

        scroll = QW.QScrollArea()
        # per-table hbars inside env/PATH sections - whole-page hbar stays off
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QW.QFrame.NoFrame)
        scroll.setWidget(body)

        outer.addWidget(scroll, 1)

        for kind, conflict, row, section in self._items:
            self._wire_row_section_tint(row, section)

    # ---- section / row helpers ----

    def _wire_row_section_tint(
        self,
        row: _DecisionButtonRow,
        section: CollapsibleGroupBox,
    ) -> None:
        """
        live amber tint on the section header while its decision is undecided
        """
        _set_section_card_color(section, _T.BG_CARD)

        def _refresh() -> None:
            _set_section_undecided_tint(
                section, row.checked_id() == -1,
            )

        row.decision_changed.connect(_refresh)
        _refresh()

    def page_status_text(self) -> str:
        """
        RichText fragment for the host dialog's decisions-remaining counter
        """
        total = len(self._items)

        if not total:
            return ""

        remaining = sum(
            1 for _k, _c, r, _s in self._items
            if r.checked_id() == -1
        )

        if remaining:
            return (
                f"""<span style='color:{_T.ACCENT};'><b>{remaining}</b> of <b>{total}</b> remaining</span>"""
            )

        return (
            f"""<span style='color:{_T.SECONDARY};'>All <b>{total}</b> picked</span>"""
        )

    def _make_pane_column(
        self,
        side: str,
        side_icon: str,
        fields: list[tuple[str, str | QW.QWidget]],
    ) -> QW.QWidget:
        col = QW.QWidget()
        col.setObjectName("_pane_column")
        col.setStyleSheet("#_pane_column { background: transparent; }")

        v = QW.QVBoxLayout(col)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        v.addWidget(_make_side_header(side, side_icon))

        form = QW.QFormLayout()
        form.setContentsMargins(2, 0, 2, 0)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(4)

        # transparent labels - the section body has BG_PANEL, nested cells shouldn't
        for name, value in fields:
            label = QW.QLabel(f"{name}:")
            label.setStyleSheet(
                f"color: {_T.FG_SECONDARY}; background: transparent;"
            )
            label.setAlignment(Qt.AlignRight | Qt.AlignTop)

            if isinstance(value, str):
                w = QW.QLabel(value)
                w.setTextFormat(Qt.RichText)
                w.setWordWrap(True)
                w.setStyleSheet(
                    f"color: {_T.FG_PRIMARY}; background: transparent;"
                )

            else:
                w = value
                # no own bg so it lays flat on the section panel
                if isinstance(w, QW.QLabel):
                    w.setStyleSheet(
                        (w.styleSheet() or "")
                        + " background: transparent;"
                    )

            form.addRow(label, w)

        v.addLayout(form)
        # push to the top so a shorter side doesn't float-centre against the row
        v.addStretch(1)

        return col

    def _build_fid_section(self, c: FileIDConflict) -> QW.QWidget:
        section = _make_section(
            f"File ID - {c.incoming_id}", icon="file_ids", expanded=True,
        )

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)

        # each side carries its own property names so it reads independently
        ex_col = self._make_pane_column(
            "Current",
            SIDE_ICON_CURRENT,
            [
                ("Pattern", f"<code>{c.existing_pattern or '-'}</code>"),
                ("Description", c.existing_description or "-"),
                (
                    "Colour",
                    f"{_file_id_color_chip(c.existing_color)} "
                    f"<code>{c.existing_color or '(auto)'}</code>",
                ),
                ("Writable", "yes" if c.existing_editor_allowed else "no"),
            ],
        )

        in_col = self._make_pane_column(
            "Incoming",
            SIDE_ICON_INCOMING,
            [
                ("Pattern", f"<code>{c.incoming_pattern or '-'}</code>"),
                ("Description", c.incoming_description or "-"),
                (
                    "Colour",
                    f"{_file_id_color_chip(c.incoming_color)} "
                    f"<code>{c.incoming_color or '(auto)'}</code>",
                ),
                ("Writable", "yes" if c.incoming_editor_allowed else "no"),
            ],
        )

        cols = QW.QHBoxLayout()
        cols.setSpacing(14)
        cols.addWidget(ex_col, 1)
        cols.addWidget(in_col, 1)

        body.addLayout(cols)
        body.addWidget(_slim_decision_separator())

        row = _DecisionButtonRow()
        row.add_button(
            0,
            "Keep existing",
            "current",
            sub_text="Use the current project's pattern.",
        )
        row.add_button(
            1,
            "Keep incoming",
            "incoming",
            sub_text="Overwrite the current rule with imported.",
        )
        row.add_button(
            2,
            "Add as new",
            "add",
            has_rename=True,
            rename_label="New ID:",
            rename_default=f"{c.incoming_id}_IMPORTED",
        )
        # no default - validation_error blocks Next until the user picks
        row.set_checked_id(-1)

        body.addWidget(row)

        row.decision_changed.connect(lambda: self.validity_changed.emit())
        row.text_changed.connect(lambda: self.validity_changed.emit())

        # dim the discarded side; -1 / Add-as-new keep both clear
        def _refresh_fade() -> None:
            bid = row.checked_id()
            _set_pane_dim(ex_col, bid == 1)
            _set_pane_dim(in_col, bid == 0)

        row.decision_changed.connect(_refresh_fade)
        _refresh_fade()

        self._items.append(("fid", c, row, section))

        return section

    def _build_label_section(self, c: LabelConflict) -> QW.QWidget:
        section = _make_section(
            f"Group - {c.incoming_name}", icon="groups", expanded=True,
        )

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)
        body.setAlignment(Qt.AlignmentFlag.AlignTop)

        intro = QW.QLabel(
            f"""Both projects have a group named <code>{c.incoming_name}</code>."""
        )
        intro.setTextFormat(Qt.RichText)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        intro.setWordWrap(True)

        body.addWidget(intro)
        body.addSpacing(8)

        # symmetric panes: colour / display name / description / node usage
        ex_col = self._make_pane_column(
            "Current",
            SIDE_ICON_CURRENT,
            [
                ("Color", self._format_label_color(c.existing_color)),
                (
                    "Display name",
                    self._format_label_display(
                        c.existing_display_name,
                        c.incoming_name,
                    ),
                ),
                (
                    "Description",
                    self._format_label_description(c.existing_description),
                ),
                (
                    "Nodes",
                    self._format_label_nodes(
                        c.existing_node_count,
                        c.existing_node_names,
                    ),
                ),
            ],
        )

        in_col = self._make_pane_column(
            "Incoming",
            SIDE_ICON_INCOMING,
            [
                ("Color", self._format_label_color(c.incoming_color)),
                (
                    "Display name",
                    self._format_label_display(
                        c.incoming_display_name,
                        c.incoming_name,
                    ),
                ),
                (
                    "Description",
                    self._format_label_description(c.incoming_description),
                ),
                (
                    "Nodes",
                    self._format_label_nodes(
                        c.incoming_node_count,
                        c.incoming_node_names,
                    ),
                ),
            ],
        )

        cols = QW.QHBoxLayout()
        cols.setSpacing(14)
        cols.addWidget(ex_col, 1)
        cols.addWidget(in_col, 1)

        body.addLayout(cols)
        body.addWidget(_slim_decision_separator())

        # 0/1 merge keeps that side's properties, 2 adds as new
        row = _DecisionButtonRow()
        row.add_button(
            0,
            "Merge as existing",
            "current",
            sub_text="Keep current properties; fold imported nodes in.",
        )
        row.add_button(
            1,
            "Merge as incoming",
            "incoming",
            sub_text="Use incoming properties; fold imported nodes in.",
        )
        row.add_button(
            2,
            "Add as new",
            "add",
            has_rename=True,
            rename_label="New name:",
            rename_default=f"{c.incoming_name}_imported",
        )
        row.set_checked_id(-1)

        body.addWidget(row)

        row.decision_changed.connect(lambda: self.validity_changed.emit())
        row.text_changed.connect(lambda: self.validity_changed.emit())

        # dim whichever side gets discarded
        def _refresh_fade() -> None:
            bid = row.checked_id()
            _set_pane_dim(in_col, bid == 0)
            _set_pane_dim(ex_col, bid == 1)

        row.decision_changed.connect(_refresh_fade)
        _refresh_fade()

        self._items.append(("label", c, row, section))

        return section

    @staticmethod
    def _format_label_color(color_hex: str) -> str:
        if not color_hex:
            return f"<span style='color:{_T.FG_MUTED};'>(auto)</span>"

        return (
            f"""{_file_id_color_chip(color_hex)} <code>{color_hex}</code>"""
        )

    @staticmethod
    def _format_label_display(display_name: str, prefix: str) -> str:
        if (display_name or "").strip():
            return f"<code>{display_name}</code>"

        return (
            f"""<span style='color:{_T.FG_MUTED};'>(blank - falls back to <code>{prefix}</code>)</span>"""
        )

    @staticmethod
    def _format_label_description(description: str) -> str:
        text = (description or "").strip()

        if not text:
            return f"<span style='color:{_T.FG_MUTED};'>(none)</span>"

        # escape so angle brackets in user text don't inject markup
        return escape(text).replace("\n", "<br>")

    @staticmethod
    def _format_label_nodes(count: int, preview_names: list[str]) -> str:
        if not count:
            return f"<span style='color:{_T.FG_MUTED};'>(none)</span>"

        names = list(preview_names or [])
        leftover = count - len(names)

        if leftover > 0:
            names_str = ", ".join(names) + f", + {leftover} more"

        else:
            names_str = ", ".join(names) if names else f"{count} node(s)"

        return (
            f"""<b>{count}</b> node(s)<br><span style='color:{_T.FG_SECONDARY};'>{names_str}</span>"""
        )

    def _build_env_paths_section(
        self,
        changes: list[_archive.EnvPathChange],
    ) -> QW.QWidget:
        section = _make_section(
            "Env & Paths - overwrites", icon="env", expanded=True,
        )

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)
        body.addWidget(
            QW.QLabel(
                """Importing the Env & Paths sub-category will overwrite these project settings:"""
            )
        )

        grid = QW.QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(4)

        grid.addWidget(_make_field_label(""), 0, 0)
        grid.addWidget(
            _make_column_header("Current", SIDE_ICON_CURRENT),
            0,
            1,
        )
        grid.addWidget(
            _make_column_header("Incoming", SIDE_ICON_INCOMING),
            0,
            2,
        )

        for i, c in enumerate(changes, start=1):
            grid.addWidget(_make_field_label(f"{c.key}:"), i, 0)

            ex_lbl = QW.QLabel(f"<code>{c.existing_value or '-'}</code>")
            ex_lbl.setTextFormat(Qt.RichText)
            ex_lbl.setWordWrap(True)

            in_lbl = QW.QLabel(f"<code>{c.incoming_value or '-'}</code>")
            in_lbl.setTextFormat(Qt.RichText)
            in_lbl.setWordWrap(True)

            grid.addWidget(ex_lbl, i, 1)
            grid.addWidget(in_lbl, i, 2)

        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)

        body.addLayout(grid)

        return section

    def _build_lock_section(self, c: LockConflict) -> QW.QWidget:
        section = _make_section(
            f"Lock - {c.incoming_name}", icon="locks", expanded=True,
        )

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)

        info = QW.QLabel(
            f"Lock <code>{c.incoming_name}</code> exists in both projects."
        )
        info.setTextFormat(Qt.RichText)
        info.setWordWrap(True)
        info.setStyleSheet(f"color: {_T.FG_SECONDARY};")

        body.addWidget(info)
        body.addSpacing(8)
        body.addWidget(_slim_decision_separator())

        row = _DecisionButtonRow()
        row.add_button(
            0,
            "Merge",
            "merge",
            sub_text="Reuse the existing lock - same name = same lock.",
        )
        row.add_button(
            1,
            "Add as new",
            "add",
            has_rename=True,
            rename_label="New name:",
            rename_default=f"{c.incoming_name} (imported)",
        )
        row.set_checked_id(-1)

        body.addWidget(row)

        row.decision_changed.connect(lambda: self.validity_changed.emit())
        row.text_changed.connect(lambda: self.validity_changed.emit())

        self._items.append(("lock", c, row, section))

        return section

    # ---- Script wrap section ------------------------------------------

    def _build_script_wrap_section(
        self,
        c: ScriptWrapConflict,
    ) -> QW.QWidget:
        """
        One collapsible per (kind, interpreter) script-wrap conflict
        """
        kind_label = "prefix" if c.kind == "prefix" else "suffix"
        title = f"Script {kind_label} - {c.interpreter}"
        section = _make_section(title, icon="script", expanded=True)

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)

        intro = QW.QLabel(
            f"""The script {kind_label} for <code>{c.interpreter}</code> differs between the current project and the import."""
        )
        intro.setTextFormat(Qt.RichText)
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")

        body.addWidget(intro)
        body.addSpacing(8)

        panel_color = QG.QColor(_T.BG_PANEL)

        def _make_column(
            side_label: str,
            side_icon: str,
            text: str,
        ) -> QW.QWidget:
            # transparent so the global QWidget rule doesn't paint BG_APP
            col = QW.QWidget()
            col.setObjectName("_wrap_column")
            col.setStyleSheet(
                "#_wrap_column { background: transparent; }"
            )

            v = QW.QVBoxLayout(col)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(4)

            wrap_cb = QW.QCheckBox("Wrap")
            v.addWidget(
                _make_side_header(
                    side_label,
                    side_icon,
                    trailing=wrap_cb,
                )
            )

            ed = CompletingCodeEdit()
            ed.set_known_ids(list(self._project.file_ids.keys()))
            ed.set_interpreter(c.interpreter)
            ed.set_body_text(text or "")
            ed.setReadOnly(True)

            # palette Base + viewport stylesheet to override the global
            # QPlainTextEdit BG_INPUT (chrome-only QSS doesn't reach the viewport)
            pal = ed.palette()
            pal.setColor(QG.QPalette.Base, panel_color)
            ed.setPalette(pal)
            ed.setStyleSheet(
                (ed.styleSheet() or "")
                + f"QPlainTextEdit, QTextEdit, "
                + f"QPlainTextEdit > QWidget, QTextEdit > QWidget {{ "
                + f"  background-color: {_T.BG_PANEL}; "
                + f"  border: 1px solid {_T.BORDER_SOFT}; "
                + f"}}"
            )
            ed.viewport().setStyleSheet(
                f"background: {_T.BG_PANEL};"
            )
            ed.setMinimumHeight(120)

            v.addWidget(ed, 1)

            wrap_cb.toggled.connect(ed.set_word_wrap)

            return col

        ex_col = _make_column("Current", SIDE_ICON_CURRENT, c.existing_body)
        in_col = _make_column("Incoming", SIDE_ICON_INCOMING, c.incoming_body)

        cols = QW.QHBoxLayout()
        cols.setSpacing(10)
        cols.addWidget(ex_col, 1)
        cols.addWidget(in_col, 1)

        body.addLayout(cols)
        body.addWidget(_slim_decision_separator())

        row = _DecisionButtonRow()
        row.add_button(
            0,
            "Keep existing",
            "current",
            sub_text="Use the current project's wrap.",
        )
        row.add_button(
            1,
            "Overwrite",
            "incoming",
            sub_text="Replace with the imported wrap.",
        )
        row.set_checked_id(-1)

        body.addWidget(row)

        # dim the losing column once a side is picked
        def _refresh_fade() -> None:
            bid = row.checked_id()
            _set_pane_dim(ex_col, bid == 1)
            _set_pane_dim(in_col, bid == 0)
            self.validity_changed.emit()

        row.decision_changed.connect(_refresh_fade)
        _refresh_fade()

        self._items.append(("script_wrap", c, row, section))

        return section

    # ---- Env / Paths / Scalars sections -------------------------------

    def _build_env_vars_section(
        self,
        c: BulkSettingsConflict,
    ) -> QW.QWidget:
        section = _make_section(
            "Environment variables", icon="env", expanded=True,
        )
        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)

        ex_dict: dict[str, str] = c.existing if isinstance(c.existing, dict) else {}
        in_dict: dict[str, str] = c.incoming if isinstance(c.incoming, dict) else {}
        merged = dict(ex_dict)

        for k, v in in_dict.items():
            if k not in merged:
                merged[k] = v

        body.addWidget(
            self._counts_label(
                len(ex_dict),
                len(in_dict),
                len(merged),
                "env vars",
            )
        )

        table, diff_widgets = self._build_dict_diff_table(ex_dict, in_dict)
        body.addWidget(table)

        if c.collisions:
            note = QW.QLabel(
                f"""
                <span style='color:{_T.ACCENT_HOVER};'>
                {len(c.collisions)} key(s) in both - merge unique keeps the current value.
                </span>
                """
            )
            note.setTextFormat(Qt.RichText)
            note.setWordWrap(True)

            body.addWidget(note)

        row = self._build_skip_merge_row(c, "merge", section)
        body.addWidget(row)

        # Skip dims the differing rows; merge-unique / unpicked stays full
        def _refresh_fade() -> None:
            dimmed = row.checked_id() == 0

            for w in diff_widgets:
                _set_pane_dim(w, dimmed)

        row.decision_changed.connect(_refresh_fade)
        _refresh_fade()

        return section

    def _build_path_append_section(
        self,
        c: BulkSettingsConflict,
    ) -> QW.QWidget:
        section = _make_section(
            "Append to PATH", icon="paths", expanded=True,
        )

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)

        ex_list: list[str] = c.existing if isinstance(c.existing, list) else []
        in_list: list[str] = c.incoming if isinstance(c.incoming, list) else []
        merged = list(ex_list)

        for p in in_list:
            if p not in merged:
                merged.append(p)

        body.addWidget(
            self._counts_label(
                len(ex_list),
                len(in_list),
                len(merged),
                "path entries",
            )
        )

        table, diff_widgets = self._build_list_diff_table(ex_list, in_list)

        body.addWidget(table)

        row = self._build_skip_merge_row(c, "merge", section)
        body.addWidget(row)

        # fade-on-skip, same as env vars
        def _refresh_fade() -> None:
            dimmed = row.checked_id() == 0

            for w in diff_widgets:
                _set_pane_dim(w, dimmed)

        row.decision_changed.connect(_refresh_fade)
        _refresh_fade()

        return section

    # ---- Reusable building blocks for env/paths -----------------------

    def _counts_label(
        self,
        n_current: int,
        n_incoming: int,
        n_combined: int,
        kind_label: str,
    ) -> QW.QLabel:
        lbl = QW.QLabel(
            f"""
            <span style='color:{_T.FG_SECONDARY};'>
            Current: <b>{n_current}</b> . Incoming: <b>{n_incoming}</b> .
            Combined (unique): <b>{n_combined}</b> {kind_label}
            </span>
            """
        )
        lbl.setTextFormat(Qt.RichText)

        return lbl

    # DIFF rows = accent tint, MATCH rows = transparent (show host BG_INPUT)
    _DIFF_ROW_STYLE = (
        f"""
        background: {_T.ACCENT_SOFT};
        color: {_T.FG_PRIMARY};
        padding: 3px 6px;
        """
    )
    _MATCH_ROW_STYLE = (
        f"""
        background: transparent;
        color: {_T.FG_SECONDARY};
        padding: 3px 6px;
        """
    )
    _HEADER_CELL_STYLE = (
        f"""
        color: {_T.FG_PRIMARY};
        font-weight: 600;
        padding: 4px 6px 4px 6px;
        border-bottom: 1px solid {_T.BORDER_SOFT};
        background: transparent;
        """
    )

    def _diff_table_host(self) -> tuple[QW.QScrollArea, QW.QWidget]:
        host = QW.QWidget()
        host.setObjectName("_diff_table_host")
        host.setStyleSheet(
            f"""
            #_diff_table_host {{
              background: {_T.BG_INPUT};
            }}
            """
        )

        scroll = _HScrollArea()
        scroll.setObjectName("_diff_table_scroll")
        # outer container draws the inset slab look
        scroll.setStyleSheet(
            f"""
            #_diff_table_scroll {{
              background: {_T.BG_INPUT};
              border: 1px solid {_T.BORDER_SOFT};
              border-radius: 6px;
            }}
            """
        )
        scroll.setFrameShape(QW.QFrame.NoFrame)
        scroll.setWidget(host)

        return scroll, host

    def _build_dict_diff_table(
        self,
        ex: dict[str, str],
        inc: dict[str, str],
    ) -> tuple[QW.QWidget, list[QW.QWidget]]:
        scroll, host = self._diff_table_host()

        grid = QW.QGridLayout(host)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(0)
        grid.setVerticalSpacing(0)

        grid.addWidget(self._make_diff_header_cell("Variable"), 0, 0)
        grid.addWidget(
            self._make_diff_header_cell(
                "Current",
                side_icon=SIDE_ICON_CURRENT,
            ),
            0,
            1,
        )
        grid.addWidget(
            self._make_diff_header_cell(
                "Incoming",
                side_icon=SIDE_ICON_INCOMING,
            ),
            0,
            2,
        )

        # collisions, then incoming-only, then current-only, then matching
        all_keys = set(ex.keys()) | set(inc.keys())

        def sort_key(k: str) -> tuple[int, str]:
            in_ex, in_in = k in ex, k in inc

            if in_ex and in_in:
                return (0 if ex[k] != inc[k] else 3, k)

            if in_in:
                return (1, k)

            return (2, k)

        diff_widgets: list[QW.QWidget] = []

        for i, k in enumerate(sorted(all_keys, key=sort_key), start=1):
            in_ex = k in ex
            in_in = k in inc
            differs = (in_ex and in_in and ex[k] != inc[k]) or (in_ex != in_in)

            ex_val = ex.get(k, None)
            in_val = inc.get(k, None)

            cells = [
                self._make_diff_cell(k, differs, code=False, wrap=False),
                self._make_diff_cell(
                    "-" if ex_val is None else str(ex_val),
                    differs,
                    code=True,
                    wrap=False,
                ),
                self._make_diff_cell(
                    "-" if in_val is None else str(in_val),
                    differs,
                    code=True,
                    wrap=False,
                ),
            ]

            for col, cell in enumerate(cells):
                grid.addWidget(cell, i, col)

            if differs:
                diff_widgets.extend(cells)

        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)

        # hard minHeight - QSizePolicy.Fixed isn't strict enough against
        # the outer page scroll's setWidgetResizable(True)
        scroll.setMinimumHeight(scroll._content_height())

        return scroll, diff_widgets

    def _build_list_diff_table(
        self,
        ex: list[str],
        inc: list[str],
    ) -> tuple[QW.QWidget, list[QW.QWidget]]:
        scroll, host = self._diff_table_host()

        grid = QW.QGridLayout(host)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(0)
        grid.setVerticalSpacing(0)

        grid.addWidget(self._make_diff_header_cell("Path"), 0, 0)
        grid.addWidget(
            self._make_diff_header_cell(
                "Current",
                side_icon=SIDE_ICON_CURRENT,
            ),
            0,
            1,
        )
        grid.addWidget(
            self._make_diff_header_cell(
                "Incoming",
                side_icon=SIDE_ICON_INCOMING,
            ),
            0,
            2,
        )

        ex_set = set(ex)
        inc_set = set(inc)
        all_paths = list(ex) + [p for p in inc if p not in ex_set]

        def sort_key(p: str) -> tuple[int, str]:
            in_ex, in_in = p in ex_set, p in inc_set

            if in_ex and in_in:
                return (2, p)

            if in_in:
                return (0, p)

            return (1, p)

        diff_widgets: list[QW.QWidget] = []

        for i, p in enumerate(sorted(all_paths, key=sort_key), start=1):
            in_ex = p in ex_set
            in_in = p in inc_set
            differs = in_ex != in_in

            cells = [
                self._make_diff_cell(p, differs, code=True, wrap=False),
                self._make_diff_cell(
                    "v" if in_ex else "-",
                    differs,
                    code=False,
                    center=True,
                    wrap=False,
                ),
                self._make_diff_cell(
                    "v" if in_in else "-",
                    differs,
                    code=False,
                    center=True,
                    wrap=False,
                ),
            ]

            for col, cell in enumerate(cells):
                grid.addWidget(cell, i, col)

            if differs:
                diff_widgets.extend(cells)

        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 0)
        grid.setColumnStretch(2, 0)

        # see _build_dict_diff_table for why minHeight is needed
        scroll.setMinimumHeight(scroll._content_height())

        return scroll, diff_widgets

    def _make_diff_header_cell(
        self,
        text: str,
        *,
        side_icon: str | None = None,
    ) -> QW.QWidget:
        cell = QW.QWidget()
        cell.setStyleSheet(self._HEADER_CELL_STYLE)

        h = QW.QHBoxLayout(cell)
        h.setContentsMargins(8, 4, 8, 4)
        h.setSpacing(6)

        if side_icon:
            ico = QW.QLabel()
            pix = _icon(side_icon).pixmap(16, 16)

            if not pix.isNull():
                ico.setPixmap(pix)

            ico.setStyleSheet("background: transparent;")
            h.addWidget(ico)

        lbl = QW.QLabel(text)
        lbl.setStyleSheet(
            f"""color: {_T.FG_PRIMARY}; font-weight: 600;background: transparent;"""
        )

        h.addWidget(lbl)
        h.addStretch(1)

        return cell

    def _make_diff_cell(
        self,
        text: str,
        differs: bool,
        *,
        code: bool = False,
        center: bool = False,
        wrap: bool = True,
    ) -> QW.QLabel:
        if code:
            lbl = QW.QLabel(f"<code>{text}</code>")
            lbl.setTextFormat(Qt.RichText)

        else:
            lbl = QW.QLabel(text)

        lbl.setWordWrap(wrap)

        if not wrap:
            # selectable + tooltip so clipped values are still copyable
            lbl.setToolTip(text)
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)

        lbl.setAlignment(
            (Qt.AlignHCenter if center else Qt.AlignLeft)
            | Qt.AlignTop
        )
        lbl.setStyleSheet(
            self._DIFF_ROW_STYLE if differs else self._MATCH_ROW_STYLE
        )

        return lbl

    def _build_skip_merge_row(
        self,
        c: BulkSettingsConflict,
        mode: str,
        section: QW.QWidget,
    ) -> _DecisionButtonRow:
        del mode  # reserved for future bulk-merge categories

        row = _DecisionButtonRow()
        row.add_button(
            0,
            "Skip",
            "skip",
            sub_text="Don't import this category.",
        )
        row.add_button(
            1,
            "Merge unique",
            "merge",
            sub_text="Add only entries not already present.",
        )
        row.set_checked_id(-1)

        row.decision_changed.connect(lambda: self.validity_changed.emit())

        self._items.append((c.kind, c, row, section))

        return row

    # ---- API the host dialog calls --------------------------------------

    def commit(self) -> None:
        for kind, conflict, row, _section in self._items:
            bid = row.checked_id()

            if kind == "fid":
                c: FileIDConflict = conflict

                if bid == 1:
                    c.decision = FILE_ID_DECISION_KEEP_INCOMING

                elif bid == 2:
                    c.decision = FILE_ID_DECISION_RENAME
                    c.rename_to = row.text_for(2).strip()

                else:
                    c.decision = FILE_ID_DECISION_KEEP_SOURCE

            elif kind == "label":
                c: LabelConflict = conflict

                if bid == 0:
                    c.decision = LABEL_DECISION_REUSE

                elif bid == 1:
                    c.decision = LABEL_DECISION_KEEP_INCOMING

                else:
                    c.decision = LABEL_DECISION_RENAME
                    c.rename_to = row.text_for(2).strip()

            elif kind == "lock":
                c: LockConflict = conflict

                if bid == 1:
                    c.decision = LOCK_DECISION_RENAME
                    c.rename_to = row.text_for(1).strip()

                else:
                    c.decision = LOCK_DECISION_REUSE

            elif kind == "script_wrap":
                c: ScriptWrapConflict = conflict
                c.decision = (
                    SCRIPT_WRAP_DECISION_OVERWRITE if bid == 1
                    else SCRIPT_WRAP_DECISION_KEEP
                )

            elif kind in ("env_vars", "path_append"):
                c: BulkSettingsConflict = conflict
                c.decision = (
                    BULK_DECISION_MERGE if bid == 1
                    else BULK_DECISION_SKIP
                )

    def validation_error(self) -> str:
        """
        aggregated check across every section on this page
        """
        for kind, conflict, row, _section in self._items:
            if row.checked_id() == -1:
                return self._unselected_error_for(kind, conflict)

        # every row picked - now check rename names
        for kind, conflict, row, _section in self._items:
            bid = row.checked_id()

            if kind == "fid" and bid == 2:
                err = self._validate_fid_rename(conflict, row.text_for(2))

                if err:
                    return err

            elif kind == "lock" and bid == 1:
                err = self._validate_lock_rename(conflict, row.text_for(1))

                if err:
                    return err

            elif kind == "label" and bid == 2:
                err = self._validate_label_rename(conflict, row.text_for(2))

                if err:
                    return err

        return ""

    @staticmethod
    def _unselected_error_for(kind: str, conflict: Any) -> str:
        if kind == "fid":
            return (
                f"File ID '{conflict.incoming_id}': "
                f"pick a decision to continue."
            )

        if kind == "label":
            return (
                f"Group '{conflict.incoming_name}': pick how to "
                f"reconcile (Merge as existing / Merge as "
                f"incoming / Add as new) to continue."
            )

        if kind == "lock":
            return (
                f"Lock '{conflict.incoming_name}': "
                f"pick a decision to continue."
            )

        if kind == "script_wrap":
            return (
                f"Script {conflict.kind} ({conflict.interpreter}): "
                f"pick Keep existing or Overwrite to continue."
            )

        if kind == "env_vars":
            return (
                "Environment variables: pick Skip or Merge "
                "unique to continue."
            )

        if kind == "path_append":
            return (
                "Append to PATH: pick Skip or Merge unique "
                "to continue."
            )

        return "Pick a decision to continue."

    def _validate_fid_rename(
        self,
        c: FileIDConflict,
        text: str,
    ) -> str:
        new_name = (text or "").strip()

        if not new_name:
            return f"File ID '{c.incoming_id}': new ID cannot be empty."

        if new_name == c.incoming_id:
            return (
                f"File ID '{c.incoming_id}': new ID must differ "
                f"from the conflicting one."
            )

        if new_name in self._project.file_ids:
            return (
                f"File ID '{c.incoming_id}': '{new_name}' "
                f"already exists in this project."
            )

        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", new_name):
            return (
                f"File ID '{c.incoming_id}': new ID must use upper-"
                f"case letters, digits, underscores; start with a "
                f"letter or '_'."
            )
        return ""

    def _validate_label_rename(
        self,
        c: LabelConflict,
        text: str,
    ) -> str:
        new_name = (text or "").strip()

        if not new_name:
            return f"Group '{c.incoming_name}': new name cannot be empty."

        if new_name == c.incoming_name:
            return (
                f"Group '{c.incoming_name}': new name must differ "
                f"from the conflicting one."
            )

        if new_name in self._project.labels:
            return (
                f"Group '{c.incoming_name}': '{new_name}' already "
                f"exists in this project."
            )

        # same alphabet the model enforces - surface inline before apply
        if not _NAME_RE.fullmatch(new_name):
            return (
                f"Group '{c.incoming_name}': new name may only "
                f"contain letters, digits and underscores."
            )

        return ""

    def _validate_lock_rename(
        self,
        c: LockConflict,
        text: str,
    ) -> str:
        new_name = (text or "").strip()

        if not new_name:
            return f"Lock '{c.incoming_name}': new name cannot be empty."

        if new_name == c.incoming_name:
            return (
                f"Lock '{c.incoming_name}': new name must differ "
                f"from the conflicting one."
            )

        if new_name in self._project.locks:
            return (
                f"Lock '{c.incoming_name}': '{new_name}' already "
                f"exists in this project."
            )

        return ""


def _decision_separator() -> QW.QFrame:
    line = QW.QFrame()
    line.setFrameShape(QW.QFrame.HLine)
    line.setFrameShadow(QW.QFrame.Sunken)
    line.setStyleSheet("color: #2c2930;")

    return line


def _slim_decision_separator() -> QW.QFrame:
    line = QW.QFrame()
    line.setFrameShape(QW.QFrame.NoFrame)
    line.setFixedHeight(1)
    line.setStyleSheet(f"background: {_T.BORDER_SOFT};")

    return line


def _make_side_header(
    side: str,
    side_icon: str,
    *,
    trailing: QW.QWidget | None = None,
) -> QW.QWidget:
    head = QW.QWidget()
    head.setObjectName("_side_header")
    head.setStyleSheet("#_side_header { background: transparent; }")

    h = QW.QHBoxLayout(head)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(6)

    ico = QW.QLabel()
    pix = _icon(side_icon).pixmap(18, 18)

    if not pix.isNull():
        ico.setPixmap(pix)

    h.addWidget(ico)

    title = QW.QLabel(f"<b>{side}</b>")
    title.setTextFormat(Qt.RichText)

    h.addWidget(title)
    h.addStretch(1)

    if trailing is not None:
        h.addWidget(trailing)

    return head


# ---------------------------------------------------------------------------
# Decision button row
# Tiles replace the radio-button-stack on every conflict page. The rename
# variant inlines a line edit so clicking it selects that option.
# ---------------------------------------------------------------------------


class _RenameLineEdit(QW.QLineEdit):
    """
    QLineEdit that fires a callback on focus-in
    """

    def __init__(
        self,
        on_focus_in: Callable[[], None],
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self._on_focus_in = on_focus_in

    def focusInEvent(self, ev: QG.QFocusEvent) -> None:  # noqa: N802 (Qt naming)
        super().focusInEvent(ev)

        try:
            self._on_focus_in()
        except Exception:
            pass


class _DecisionButton(QW.QFrame):

    clicked = Signal()

    def __init__(
        self,
        label: str,
        icon_name: str,
        *,
        sub_text: str = "",
        has_rename: bool = False,
        rename_label: str = "New name:",
        rename_default: str = "",
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self._checked: bool = False
        self._has_rename: bool = has_rename
        self._edit: _RenameLineEdit | None = None

        self.setObjectName("_decision_btn")
        # frame stays out of tab order - the embedded edit takes focus
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(4)
        # top-align so mixed-height rows keep icons aligned across the row
        v.setAlignment(Qt.AlignTop)

        head = QW.QHBoxLayout()
        head.setSpacing(8)

        ico = QW.QLabel()
        pix = _icon(icon_name).pixmap(20, 20)

        if not pix.isNull():
            ico.setPixmap(pix)

        ico.setFixedWidth(20)

        head.addWidget(ico)

        self._label = QW.QLabel(label)
        self._label.setStyleSheet(
            f"font-weight: 600; color: {_T.FG_PRIMARY};"
        )
        self._label.setWordWrap(True)

        head.addWidget(self._label, 1)

        v.addLayout(head)

        if sub_text and not has_rename:
            sub = QW.QLabel(sub_text)
            sub.setStyleSheet(
                f"color: {_T.FG_MUTED}; padding-left: 28px;"
            )
            sub.setWordWrap(True)

            v.addWidget(sub)

        if has_rename:
            row = QW.QHBoxLayout()
            row.setContentsMargins(28, 0, 0, 0)
            row.setSpacing(6)

            cap = QW.QLabel(rename_label)
            cap.setStyleSheet(f"color: {_T.FG_SECONDARY};")

            row.addWidget(cap)

            self._edit = _RenameLineEdit(self._on_edit_focus_in)
            self._edit.setText(rename_default)
            self._edit.setEnabled(False)  # enables on selection

            row.addWidget(self._edit, 1)

            v.addLayout(row)

        self._apply_style()

    # -- styling --------------------------------------------------------

    def _apply_style(self) -> None:
        # 2px border in every state - toggling thickness nudged contents
        if self._checked:
            self.setStyleSheet(
                f"""
                #_decision_btn {{
                  background: {_T.ACCENT_SOFT};
                  border: 2px solid {_T.ACCENT};
                  border-radius: 8px;
                }}
                """
            )

        else:
            self.setStyleSheet(
                f"""
                #_decision_btn {{
                  background: {_T.BG_PANEL};
                  border: 2px solid {_T.BORDER_SOFT};
                  border-radius: 8px;
                }}
                #_decision_btn:hover {{
                  border: 2px solid {_T.FG_MUTED};
                }}
                """
            )

    # -- public API -----------------------------------------------------

    def setChecked(self, on: bool) -> None:  # noqa: N802 (Qt-style)
        if self._checked == on:
            return

        self._checked = bool(on)
        self._apply_style()

        if self._edit is not None:
            self._edit.setEnabled(self._checked)

    def isChecked(self) -> bool:  # noqa: N802 (Qt-style)
        return self._checked

    def text(self) -> str:
        return self._edit.text() if self._edit is not None else ""

    def setText(self, t: str) -> None:  # noqa: N802 (Qt-style)
        if self._edit is not None:
            self._edit.setText(t)

    def edit(self) -> QW.QLineEdit | None:
        return self._edit

    # -- internal -------------------------------------------------------

    def _on_edit_focus_in(self) -> None:
        # route focus-in to the row's selector
        if not self._checked:
            self.clicked.emit()

    # -- events ---------------------------------------------------------

    def mousePressEvent(self, ev: QG.QMouseEvent) -> None:  # noqa: N802
        # children get clicks first; anything reaching the frame counts as a tile click
        if ev.button() == Qt.LeftButton:
            self.clicked.emit()

        super().mousePressEvent(ev)


class _DecisionButtonRow(QW.QWidget):

    decision_changed = Signal()
    text_changed = Signal()

    def __init__(self, parent: QW.QWidget | None = None) -> None:
        super().__init__(parent)

        self._h = QW.QHBoxLayout(self)
        self._h.setContentsMargins(0, 0, 0, 0)
        self._h.setSpacing(8)

        self._buttons: dict[int, _DecisionButton] = {}
        self._order: list[int] = []
        self._checked_id: int = -1

    def add_button(
        self,
        btn_id: int,
        label: str,
        icon: str,
        *,
        sub_text: str = "",
        has_rename: bool = False,
        rename_label: str = "New name:",
        rename_default: str = "",
    ) -> _DecisionButton:
        btn = _DecisionButton(
            label,
            icon,
            sub_text=sub_text,
            has_rename=has_rename,
            rename_label=rename_label,
            rename_default=rename_default,
        )
        # default-arg capture - dodge Python's late-binding closure trap
        btn.clicked.connect(lambda _id=btn_id: self.set_checked_id(_id))

        edit = btn.edit()

        if edit is not None:
            edit.textChanged.connect(lambda _t: self.text_changed.emit())

        self._buttons[btn_id] = btn
        self._order.append(btn_id)

        self._h.addWidget(btn, 1)

        return btn

    def button(self, btn_id: int) -> _DecisionButton | None:
        return self._buttons.get(btn_id)

    def set_checked_id(self, btn_id: int) -> None:
        """
        pick one button by id - pass -1 to leave the row unselected
        """
        if btn_id == self._checked_id:
            return

        self._checked_id = btn_id

        for bid, b in self._buttons.items():
            b.setChecked(bid == btn_id)

        self.decision_changed.emit()

    def checked_id(self) -> int:
        return self._checked_id

    # compat with the old QButtonGroup.checkedId() API
    checkedId = checked_id  # noqa: N815 (Qt-style alias)

    def text_for(self, btn_id: int) -> str:
        b = self._buttons.get(btn_id)
        return b.text() if b is not None else ""

    def edit_for(self, btn_id: int) -> QW.QLineEdit | None:
        b = self._buttons.get(btn_id)
        return b.edit() if b is not None else None


class _SetConflictPage(_ConflictPage):
    """
    build/test set conflict page with side-by-side script comparison
    """

    def __init__(
        self,
        project: Project,
        conflict: SetConflict,
        kind: str,
        info: ArchiveInfo | None = None,
        parent: QW.QWidget | None = None,
    ) -> None:
        # stash before super().__init__ - _build_ui needs these
        self._project = project
        self._kind = kind  # "build" or "test"
        self._info = info

        super().__init__(conflict, parent)

    def _build_ui(self, v: QW.QVBoxLayout) -> None:
        c: SetConflict = self.conflict

        title = QW.QLabel(
            f"""<b>{self._kind.capitalize()} set conflict:</b> <code>{c.incoming_name}</code>"""
        )
        title.setTextFormat(Qt.RichText)

        v.addWidget(title)

        # paired collapsibles sync expand/collapse across sides
        self._meta_existing_box = _make_section(
            "Metadata . Current",
            icon=SIDE_ICON_CURRENT,
            expanded=True,
        )
        self._meta_incoming_box = _make_section(
            "Metadata . Incoming",
            icon=SIDE_ICON_INCOMING,
            expanded=True,
        )

        self._fill_set_metadata(self._meta_existing_box, side="existing")
        self._fill_set_metadata(self._meta_incoming_box, side="incoming")

        _pair_collapsibles(self._meta_existing_box, self._meta_incoming_box)

        # amber tint when any metadata field differs
        if self._set_metadata_differs(c):
            _highlight_section_header(self._meta_existing_box)
            _highlight_section_header(self._meta_incoming_box)

        meta_row = QW.QHBoxLayout()
        meta_row.setSpacing(10)
        meta_row.addWidget(self._meta_existing_box, 1)
        meta_row.addWidget(self._meta_incoming_box, 1)

        v.addLayout(meta_row)

        # _StaticSection keeps the editors always visible
        self._body_existing_box = _StaticSection(
            "Script body . Current",
            icon=SIDE_ICON_CURRENT,
        )
        self._body_incoming_box = _StaticSection(
            "Script body . Incoming",
            icon=SIDE_ICON_INCOMING,
        )

        self._existing_editor = self._fill_set_body(
            self._body_existing_box,
            side="existing",
        )
        self._incoming_editor = self._fill_set_body(
            self._body_incoming_box,
            side="incoming",
        )

        body_row = QW.QHBoxLayout()
        body_row.setSpacing(10)
        body_row.addWidget(self._body_existing_box, 1)
        body_row.addWidget(self._body_incoming_box, 1)

        v.addLayout(body_row, 1)

        self._existing_pane = _PaneGroup(
            self._meta_existing_box,
            self._body_existing_box,
        )
        self._incoming_pane = _PaneGroup(
            self._meta_incoming_box,
            self._body_incoming_box,
        )

        v.addWidget(_decision_separator())

        # bodies_equal -> only description differs, default Keep existing
        # otherwise -> default Add as new so both versions survive
        if c.bodies_equal:
            default_id = 0  # Keep existing
            explain_text = (
                """
                Script and metadata match - only the description differs.
                The default <b>keeps the current project's entry</b>; pick another
                option only if you want to import the description change.
                """
            )

        else:
            default_id = 2  # Add as new
            explain_text = (
                """
                Script or metadata differ. The default <b>adds the imported set
                as a new entry</b> so both versions stay around - pick Keep existing
                or Keep incoming to merge them instead.
                """
            )

        explain = QW.QLabel(explain_text)
        explain.setTextFormat(Qt.RichText)
        explain.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        explain.setWordWrap(True)

        v.addWidget(explain)

        self._buttons = _DecisionButtonRow()
        self._buttons.add_button(
            0,
            "Keep existing",
            "current",
            sub_text="Use the current project's script.",
        )
        self._buttons.add_button(
            1,
            "Keep incoming",
            "incoming",
            sub_text="Overwrite the current project's script.",
        )
        self._buttons.add_button(
            2,
            "Add as new",
            "add",
            has_rename=True,
            rename_label="New name:",
            rename_default=f"{c.incoming_name} (imported)",
        )
        self._buttons.set_checked_id(default_id)

        v.addWidget(self._buttons)

        self._buttons.decision_changed.connect(self._on_decision_changed)
        self._buttons.text_changed.connect(
            lambda: self.validity_changed.emit()
        )

        # live-sync incoming Name row with the rename edit
        self._buttons.text_changed.connect(self._refresh_incoming_name)
        self._buttons.decision_changed.connect(self._refresh_incoming_name)

        self._on_decision_changed()
        self._refresh_incoming_name()

    def _refresh_incoming_name(self) -> None:
        if not hasattr(self, "_incoming_name_label"):
            return

        c: SetConflict = self.conflict

        if self._buttons.checked_id() == 2:
            shown = self._buttons.text_for(2).strip() or c.incoming_name

        else:
            shown = c.incoming_name

        self._incoming_name_label.setText(f"<code>{shown}</code>")

    def _project_script_wrap_source(self) -> dict[str, dict[str, str]]:
        return {
            "prefix": dict(self._project.script_prefix or {}),
            "suffix": dict(self._project.script_suffix or {}),
        }

    def _archive_script_wrap_source(self) -> dict[str, dict[str, str]]:
        if self._info is None:
            return self._project_script_wrap_source()

        s = (self._info.data.get("settings") or {})

        return {
            "prefix": dict(s.get("script_prefix") or {}),
            "suffix": dict(s.get("script_suffix") or {}),
        }

    @staticmethod
    def _set_metadata_differs(c: SetConflict) -> bool:
        return (
            (c.existing_description or "") != (c.incoming_description or "")
            or (c.existing_interpreter or "") != (c.incoming_interpreter or "")
            or (c.existing_lock or "") != (c.incoming_lock or "")
            or bool(c.existing_use_global_prefix) != bool(c.incoming_use_global_prefix)
            or bool(c.existing_use_global_suffix) != bool(c.incoming_use_global_suffix)
        )

    def _fill_set_metadata(
        self,
        section: CollapsibleGroupBox,
        *,
        side: str,
    ) -> None:
        c: SetConflict = self.conflict
        if side == "existing":
            interp = c.existing_interpreter
            description = c.existing_description
            lock = c.existing_lock
            use_prefix = c.existing_use_global_prefix
            use_suffix = c.existing_use_global_suffix
        else:
            interp = c.incoming_interpreter
            description = c.incoming_description
            lock = c.incoming_lock
            use_prefix = c.incoming_use_global_prefix
            use_suffix = c.incoming_use_global_suffix

        # current = live project; incoming = archive (falls back to project)
        wrap_src = (
            self._project_script_wrap_source()
            if side == "existing"
            else self._archive_script_wrap_source()
        )
        proj_prefix = wrap_src.get("prefix", {}).get(interp, "")
        proj_suffix = wrap_src.get("suffix", {}).get(interp, "")

        f = QW.QFormLayout(section.body())
        f.setContentsMargins(10, 8, 10, 8)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)
        # transparent form host so the section's BG_PANEL shows through
        section.body().setStyleSheet(
            (section.body().styleSheet() or "")
            + " QFormLayout, QLabel { background: transparent; }"
        )

        def _code_lbl(text: str) -> QW.QLabel:
            lbl = QW.QLabel(f"<code>{text or '-'}</code>")
            lbl.setTextFormat(Qt.RichText)
            lbl.setWordWrap(True)

            return lbl

        name_lbl = _code_lbl(c.incoming_name)

        if side == "incoming":
            # tracked so the rename edit can keep it in sync
            self._incoming_name_label = name_lbl

        f.addRow("Name:", name_lbl)

        descr_lbl = QW.QLabel(description or "-")
        descr_lbl.setWordWrap(True)

        f.addRow("Description:", descr_lbl)
        f.addRow("Interpreter:", _code_lbl(interp))
        f.addRow("Lock:", _code_lbl(lock))
        f.addRow(
            "Uses prefix:",
            self._make_wrap_value(use_prefix, proj_prefix),
        )
        f.addRow(
            "Uses suffix:",
            self._make_wrap_value(use_suffix, proj_suffix),
        )

    def _fill_set_body(
        self,
        section: CollapsibleGroupBox,
        *,
        side: str,
    ) -> CompletingCodeEdit:
        c: SetConflict = self.conflict

        if side == "existing":
            interp = c.existing_interpreter
            body = c.existing_body
            uses_prefix = c.existing_use_global_prefix
            uses_suffix = c.existing_use_global_suffix
            wrap_src = self._project_script_wrap_source()  # current project

        else:
            interp = c.incoming_interpreter
            body = c.incoming_body
            uses_prefix = c.incoming_use_global_prefix
            uses_suffix = c.incoming_use_global_suffix
            wrap_src = self._archive_script_wrap_source()  # incoming archive

        prefix = wrap_src.get("prefix", {}).get(interp, "") if uses_prefix else ""
        suffix = wrap_src.get("suffix", {}).get(interp, "") if uses_suffix else ""

        v = QW.QVBoxLayout(section.body())
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(4)

        # wrap toggle pinned to the top-right above the editor
        bar = QW.QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addStretch(1)

        wrap_cb = QW.QCheckBox("Wrap")
        wrap_cb.setChecked(False)

        bar.addWidget(wrap_cb)

        v.addLayout(bar)

        ed = CompletingCodeEdit()
        ed.set_known_ids(list(self._project.file_ids.keys()))
        ed.set_interpreter(interp)
        # set_global_wrap before set_body_text - else the body re-composes after
        ed.set_global_wrap(prefix, suffix)
        ed.set_body_text(body)
        ed.setReadOnly(True)
        ed.setStyleSheet(ed.styleSheet() + "background: #1d1b20;")
        ed.setMinimumHeight(120)

        v.addWidget(ed, 1)

        wrap_cb.toggled.connect(ed.set_word_wrap)

        return ed

    def _make_wrap_value(self, on: bool, body: str) -> QW.QWidget:
        wrap = QW.QWidget()

        wv = QW.QVBoxLayout(wrap)
        wv.setContentsMargins(0, 0, 0, 0)
        wv.setSpacing(2)

        if on and body.strip():
            on_lbl = QW.QLabel("yes")
            on_lbl.setStyleSheet(f"color: {_T.SECONDARY};")

            wv.addWidget(on_lbl)

            preview = QW.QLabel(self._format_wrap_preview(body))
            preview.setTextFormat(Qt.PlainText)
            preview.setWordWrap(False)
            preview.setStyleSheet(
                f"""
                background: {_T.BG_INPUT};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 4px;
                padding: 4px 6px;
                color: {_T.FG_SECONDARY};
                font-family: 'Cascadia Mono', Consolas, monospace;
                font-size: 9pt;
                """
            )

            wv.addWidget(preview)

        elif on:
            # flag on but no wrap defined for this interpreter
            on_lbl = QW.QLabel("yes (project has no wrap defined)")
            on_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")

            wv.addWidget(on_lbl)

        else:
            off_lbl = QW.QLabel("no")
            off_lbl.setStyleSheet(f"color: {_T.FG_MUTED};")

            wv.addWidget(off_lbl)

        return wrap

    @staticmethod
    def _format_wrap_preview(body: str) -> str:
        """
        cap at 4 lines / ~280 chars to keep the pane compact
        """
        lines = body.splitlines()
        shown = lines[:4]

        if len(lines) > 4:
            shown.append("...")

        s = "\n".join(shown)

        if len(s) > 280:
            s = s[:277] + "..."

        return s

    def _on_decision_changed(self) -> None:
        # dim the losing side (both metadata + body fade as one)
        bid = self._buttons.checked_id()

        self._existing_pane.set_dim(bid == 1)
        self._incoming_pane.set_dim(bid == 0)

        self.validity_changed.emit()

    def commit(self) -> None:
        c: SetConflict = self.conflict
        bid = self._buttons.checked_id()

        if bid == 0:
            # bodies_equal -> silent auto-fold; else destructive fold (irreversible)
            c.decision = (
                SET_DECISION_REUSE if c.bodies_equal
                else SET_DECISION_KEEP_SOURCE
            )

        elif bid == 1:
            c.decision = SET_DECISION_KEEP_INCOMING

        elif bid == 2:
            c.decision = SET_DECISION_RENAME
            c.rename_to = self._buttons.text_for(2).strip()

        else:
            c.decision = SET_DECISION_KEEP_SOURCE

    def validation_error(self) -> str:
        if self._buttons.checked_id() != 2:
            return ""

        new_name = self._buttons.text_for(2).strip()

        if not new_name:
            return "New name cannot be empty."

        pool = (
            self._project.command_sets if self._kind == "build"
            else self._project.test_sets
        )

        if any(s.name == new_name for s in pool.values()):
            return f"'{new_name}' already exists as a {self._kind} set."

        return ""


class _ArchiveLabelsProjectShim:
    """
    Project proxy that overrides label_* with an archive overlay
    """

    def __init__(
        self,
        project: Project,
        overlay: dict[str, dict[str, str]],
    ) -> None:
        self._project = project
        # each entry: {color, description, display_name}
        self._overlay: dict[str, dict[str, str]] = dict(overlay or {})

    def __getattr__(self, item: str) -> Any:
        return getattr(self._project, item)

    def label_color(self, label: str) -> str:
        info = self._overlay.get(label)

        if info is not None:
            color = (info.get("color") or "").strip()

            if color:
                return color

        return self._project.label_color(label)

    def label_display_name(self, label: str) -> str:
        info = self._overlay.get(label)

        if info is not None:
            display = (info.get("display_name") or "").strip()

            if display:
                return display

            # fall back to prefix - don't leak the live registry's name
            return label or ""

        return self._project.label_display_name(label)

    def label_description(self, label: str) -> str:
        info = self._overlay.get(label)

        if info is not None:
            return info.get("description") or ""

        return self._project.label_description(label)


class _NodeConflictPage(_ConflictPage):

    def __init__(
        self,
        project: Project,
        conflict: NodeConflict,
        info: ArchiveInfo | None = None,
        parent: QW.QWidget | None = None,
    ) -> None:
        self._project = project
        # stash before super().__init__ - parentWidget() isn't reachable yet
        self._info = info

        super().__init__(conflict, parent)

    def _archive_labels_overlay(self) -> dict[str, dict[str, str]]:
        info = self._info

        if info is None or not getattr(info, "data", None):
            return {}

        data = info.data
        merged = dict((data.get("settings") or {}).get("labels") or {})
        merged.update(data.get("labels") or {})

        out: dict[str, dict[str, str]] = {}

        for key, raw in merged.items():
            if isinstance(raw, str):
                out[key] = {
                    "color": raw,
                    "description": "",
                    "display_name": "",
                }

            elif isinstance(raw, dict):
                out[key] = {
                    "color": str(raw.get("color") or ""),
                    "description": str(raw.get("description") or ""),
                    "display_name": str(raw.get("display_name") or ""),
                }

        return out

    def _build_ui(self, v: QW.QVBoxLayout) -> None:
        c: NodeConflict = self.conflict

        # title shows the full group path - bare names would conflate foo.bar / baz.bar
        in_path = _path_for(c.incoming_label, c.incoming_name)

        title = QW.QLabel(f"<b>Node conflict:</b> <code>{in_path}</code>")
        title.setTextFormat(Qt.RichText)

        v.addWidget(title)

        # ---- Preview row ------------------------------------------------
        existing_node = self._project.nodes.get(c.existing_id)

        self._existing_pane = _SidePane("Current", SIDE_ICON_CURRENT)
        self._incoming_pane = _SidePane("Incoming", SIDE_ICON_INCOMING)

        self._existing_canvas = _PreviewCanvas(self._project)

        if existing_node is not None:
            self._existing_canvas.set_node_state(
                name=existing_node.name,
                kind=existing_node.kind,
                label=existing_node.label,
                command_set_id=existing_node.command_set or "",
                disabled=bool(getattr(existing_node, "disabled", False)),
            )
            # override set_node_state's NEW/MANUAL default with the live status
            self._stamp_preview_status(self._existing_canvas, existing_node)

        self._existing_pane.content_layout().addWidget(self._existing_canvas)
        self._existing_canvas.setMinimumHeight(180)

        # shim the project so the incoming preview reads label metadata
        # from the archive (else it'd resolve against the live registry)
        incoming_project = _ArchiveLabelsProjectShim(
            self._project,
            self._archive_labels_overlay(),
        )

        self._incoming_canvas = _PreviewCanvas(incoming_project)
        self._incoming_canvas.set_node_state(
            name=c.incoming_name,
            kind=c.incoming_kind,
            label=c.incoming_label,
            command_set_id=c.incoming_command_set,
            disabled=bool(
                (c.incoming_node_dict or {}).get("disabled", False)
            ),
        )
        self._stamp_preview_status_from_dict(
            self._incoming_canvas, c.incoming_node_dict or {},
        )
        self._incoming_pane.content_layout().addWidget(self._incoming_canvas)
        self._incoming_canvas.setMinimumHeight(180)

        # host wrapper so the preview's right margin tracks the section scrollbar
        self._preview_host = QW.QWidget()
        preview_host_layout = QW.QVBoxLayout(self._preview_host)
        preview_host_layout.setContentsMargins(0, 0, 0, 0)
        preview_host_layout.addLayout(
            _comparison_row(
                self._existing_pane,
                self._incoming_pane,
            )
        )

        v.addWidget(self._preview_host)

        # ---- Section rows ----------------------------------------------
        # paired Current/Incoming collapsibles per topic, lock-step expand
        sections_host = QW.QWidget()

        sections_v = QW.QVBoxLayout(sections_host)
        sections_v.setContentsMargins(0, 0, 0, 0)
        sections_v.setSpacing(8)

        existing_data = self._collect_existing_node_view(existing_node)
        incoming_data = self._collect_incoming_node_view(c)

        self._existing_section_widgets: list[QW.QWidget] = []
        self._incoming_section_widgets: list[QW.QWidget] = []

        for spec in self._node_section_specs():
            row = self._build_node_section_row(
                spec, existing_data, incoming_data,
            )
            sections_v.addLayout(row)

        sections_v.addStretch(1)

        sections_scroll = QW.QScrollArea()
        sections_scroll.setWidgetResizable(True)
        sections_scroll.setFrameShape(QW.QFrame.NoFrame)
        sections_scroll.setWidget(sections_host)

        self._sections_scroll = sections_scroll

        v.addWidget(sections_scroll, 1)
        # mirror scrollbar visibility onto the preview row's right margin
        sb = sections_scroll.verticalScrollBar()
        sb.rangeChanged.connect(lambda *_: self._sync_preview_scrollbar_offset())
        # event filter catches the bar's first Show that rangeChanged misses
        sb.installEventFilter(self)

        v.addWidget(_decision_separator())

        # structural diff -> Add as new; run-state-only diff -> Merge
        structural = self._structural_diff(existing_data, incoming_data)

        if structural:
            default_id = 1  # Add as new
            explain_text = (
                """
                Structural fields differ (build set, test set, script, variables,
                self files, dependencies, group, or passthrough). The default
                <b>adds the imported node as a new entry</b> so both versions
                stick around - pick Merge to fold the imported references onto
                the current node instead.
                """
            )

        else:
            default_id = 0  # Merge
            explain_text = (
                """
                Only run-state / annotation fields differ (generated files,
                time-machine entries, comment, last build status). The default
                <b>merges the imported node onto the current one</b>, picking
                newer outputs and folding time-machine entries - pick Add as new
                if you'd rather keep both.
                """
            )

        explain = QW.QLabel(explain_text)
        explain.setTextFormat(Qt.RichText)
        explain.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        explain.setWordWrap(True)

        v.addWidget(explain)

        self._buttons = _DecisionButtonRow()
        self._buttons.add_button(
            0,
            "Merge (reuse existing)",
            "merge",
            sub_text=(
                "Folds time-machine entries, picks newer outputs, "
                "and redirects incoming references."
            ),
        )
        self._buttons.add_button(
            1,
            "Add as new",
            "add",
            has_rename=True,
            rename_label="New name:",
            # underscore-only alphabet - "(imported)" would fail the validator
            rename_default=f"{c.incoming_name}_imported",
        )
        self._buttons.set_checked_id(default_id)

        v.addWidget(self._buttons)

        self._buttons.decision_changed.connect(self._on_decision_changed)
        self._buttons.text_changed.connect(self._on_decision_changed)

        self._on_decision_changed()

    def _structural_diff(
        self,
        ex: dict[str, Any],
        inc: dict[str, Any],
    ) -> bool:
        """
        true when the two views differ in a way that makes Add-as-new the safe default
        """
        # treat "" / None as equivalent so blank-vs-missing doesn't count as a diff
        str_keys = (
            "label",
            "build_set_name",
            "test_set_name",
            "script_body",
            "script_interpreter",
        )

        if any((ex.get(k) or "") != (inc.get(k) or "") for k in str_keys):
            return True

        # passthrough has no default; the wrap toggles default to True when absent
        bool_keys: tuple[tuple[str, bool], ...] = (
            ("passthrough", False),
            ("use_global_prefix", True),
            ("use_global_suffix", True),
        )

        if any(
            bool(ex.get(k, default)) != bool(inc.get(k, default))
            for k, default in bool_keys
        ):
            return True

        # dicts compared key-by-key (order-insensitive)
        dict_keys = ("script_vars", "env_vars")

        if any(
            dict(ex.get(k) or {}) != dict(inc.get(k) or {})
            for k in dict_keys
        ):
            return True

        # lists compared set-style via sort - order shouldn't matter
        list_keys = ("self_files", "parents")

        if any(
            sorted(ex.get(k) or []) != sorted(inc.get(k) or [])
            for k in list_keys
        ):
            return True

        return False

    # ---- Section builders for the node comparison ---------------------

    def _topic_differs(
        self,
        section_id: str,
        left: dict[str, Any],
        right: dict[str, Any],
    ) -> bool:
        if section_id == "metadata":
            keys = ("name", "label", "comment", "passthrough")
            return any(left.get(k) != right.get(k) for k in keys)

        if section_id == "dependencies":
            return list(left.get("parents") or []) != list(right.get("parents") or [])

        if section_id == "self_files":
            return sorted(left.get("self_files") or []) != sorted(
                right.get("self_files") or []
            )

        if section_id == "generated":
            return sorted(left.get("generated") or []) != sorted(
                right.get("generated") or []
            )

        if section_id == "script_vars":
            return dict(left.get("script_vars") or {}) != dict(
                right.get("script_vars") or {}
            )

        if section_id == "env_vars":
            return dict(left.get("env_vars") or {}) != dict(
                right.get("env_vars") or {}
            )
        if section_id == "build_test":
            keys = (
                "build_set_name",
                "test_set_name",
                "build_state",
                "test_state",
                "last_exit_code",
                "last_accuracy",
            )
            return any(left.get(k) != right.get(k) for k in keys)
        if section_id == "script":
            keys = (
                "script_interpreter",
                "use_global_prefix",
                "use_global_suffix",
                "build_state",
                "last_exit_code",
                "script_body",
            )
            return any(left.get(k) != right.get(k) for k in keys)

        if section_id == "time_machine":
            return (
                left.get("history_snapshots") != right.get("history_snapshots")
                or abs(
                    (left.get("history_max_ts") or 0)
                    - (right.get("history_max_ts") or 0)
                ) > 0.01
            )

        return False

    def _node_section_specs(
        self,
    ) -> list[tuple[str, str, str, bool, Callable[[dict[str, Any]], QW.QWidget]]]:
        c: NodeConflict = self.conflict

        existing_node = self._project.nodes.get(c.existing_id)
        existing_kind = existing_node.kind if existing_node is not None else NodeKind.BUILD
        incoming_kind = c.incoming_kind
        kinds = {existing_kind, incoming_kind}

        # agreed kind -> tailored sections; mixed kinds -> full set
        agreed_kind = next(iter(kinds)) if len(kinds) == 1 else None

        # group resource nodes: only Metadata + Dependencies are meaningful
        if agreed_kind == NodeKind.GROUP_OUTPUT:
            return [
                (
                    "metadata",
                    "Metadata",
                    "metadata",
                    True,
                    self._render_metadata_block,
                ),
                (
                    "dependencies",
                    "Dependencies",
                    "dependencies",
                    False,
                    self._render_list_block_factory("parents"),
                ),
            ]

        # script nodes carry the body inline - swap Build/test for Script
        if agreed_kind == NodeKind.SCRIPT:
            return [
                (
                    "metadata",
                    "Metadata",
                    "metadata",
                    True,
                    self._render_metadata_block,
                ),
                (
                    "dependencies",
                    "Dependencies",
                    "dependencies",
                    False,
                    self._render_list_block_factory("parents"),
                ),
                (
                    "self_files",
                    "Self files",
                    "files",
                    False,
                    self._render_list_block_factory("self_files"),
                ),
                (
                    "generated",
                    "Generated files",
                    "generated",
                    False,
                    self._render_list_block_factory("generated"),
                ),
                (
                    "script",
                    "Script",
                    "script",
                    False,
                    self._render_script_block,
                ),
                (
                    "time_machine",
                    "Time machine",
                    "time_machine",
                    False,
                    self._render_time_machine_block,
                ),
            ]

        # default: build node, or mixed kinds
        return [
            (
                "metadata",
                "Metadata",
                "metadata",
                True,
                self._render_metadata_block,
            ),
            (
                "dependencies",
                "Dependencies",
                "dependencies",
                False,
                self._render_list_block_factory("parents"),
            ),
            (
                "self_files",
                "Self files",
                "files",
                False,
                self._render_list_block_factory("self_files"),
            ),
            (
                "generated",
                "Generated files",
                "generated",
                False,
                self._render_list_block_factory("generated"),
            ),
            (
                "script_vars",
                "Script variables",
                "vars",
                False,
                self._render_kv_block_factory("script_vars"),
            ),
            (
                "env_vars",
                "Environment variables",
                "env",
                False,
                self._render_kv_block_factory("env_vars"),
            ),
            (
                "build_test",
                "Build / test sets & status",
                "build_test",
                False,
                self._render_buildtest_block,
            ),
            (
                "time_machine",
                "Time machine",
                "time_machine",
                False,
                self._render_time_machine_block,
            ),
        ]

    def _build_node_section_row(
        self,
        spec: tuple[str, str, str, bool, Callable[[dict[str, Any]], QW.QWidget]],
        existing_data: dict[str, Any],
        incoming_data: dict[str, Any],
    ) -> QW.QHBoxLayout:
        section_id, title, icon_name, expanded, builder = spec

        # differing topics start expanded + amber so the user spots them
        differs = self._topic_differs(
            section_id,
            existing_data,
            incoming_data,
        )
        start_expanded = expanded or differs

        existing_box = _make_section(
            f"{title} . Current",
            icon=icon_name,
            expanded=start_expanded,
        )
        incoming_box = _make_section(
            f"{title} . Incoming",
            icon=icon_name,
            expanded=start_expanded,
        )

        if differs:
            _highlight_section_header(existing_box)
            _highlight_section_header(incoming_box)

        ev = QW.QVBoxLayout(existing_box.body())
        ev.setContentsMargins(10, 8, 10, 8)

        existing_widget = builder(existing_data)
        ev.addWidget(existing_widget)

        iv = QW.QVBoxLayout(incoming_box.body())
        iv.setContentsMargins(10, 8, 10, 8)

        incoming_widget = builder(incoming_data)
        iv.addWidget(incoming_widget)

        _pair_collapsibles(existing_box, incoming_box)

        # track boxes (not inner widgets) so fade dims the whole side
        self._existing_section_widgets.append(existing_box)
        self._incoming_section_widgets.append(incoming_box)

        row = QW.QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(existing_box, 1)
        row.addWidget(incoming_box, 1)

        return row

    # ---- Per-section builders -----------------------------------------

    def _render_metadata_block(self, data: dict[str, Any]) -> QW.QWidget:
        w = QW.QWidget()
        # transparent so the section's BG_PANEL shows through
        w.setStyleSheet("background: transparent;")

        f = QW.QFormLayout(w)
        f.setContentsMargins(0, 0, 0, 0)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)
        f.addRow(
            "Name:",
            QW.QLabel(f"<code>{data.get('name', '-')}</code>"),
        )
        f.addRow("Group:", QW.QLabel(data.get("label") or "-"))

        cmt_lbl = QW.QLabel(data.get("comment") or "-")
        cmt_lbl.setWordWrap(True)

        f.addRow("Comment:", cmt_lbl)
        f.addRow(
            "Passthrough:",
            QW.QLabel("yes" if data.get("passthrough") else "no"),
        )

        return w

    def _render_list_block_factory(
        self,
        key: str,
    ) -> Callable[[dict[str, Any]], QW.QWidget]:

        def _build(data: dict[str, Any]) -> QW.QWidget:
            return self._make_list_label(data.get(key) or [])

        return _build

    def _render_kv_block_factory(
        self,
        key: str,
    ) -> Callable[[dict[str, Any]], QW.QWidget]:

        def _build(data: dict[str, Any]) -> QW.QWidget:
            return self._make_kv_label(data.get(key) or {})

        return _build

    def _project_node_wrap_source(self) -> dict[str, dict[str, str]]:
        return {
            "prefix": dict(self._project.script_prefix or {}),
            "suffix": dict(self._project.script_suffix or {}),
        }

    def _archive_node_wrap_source(self) -> dict[str, dict[str, str]]:
        info = self._archive_info()

        if info is None or not getattr(info, "data", None):
            return self._project_node_wrap_source()

        s = (info.data.get("settings") or {})

        return {
            "prefix": dict(s.get("script_prefix") or {}),
            "suffix": dict(s.get("script_suffix") or {}),
        }

    def _make_readonly_editor_with_wrap_toggle(
        self,
        *,
        body: str,
        interpreter: str,
        prefix: str = "",
        suffix: str = "",
        min_height: int = 120,
    ) -> QW.QWidget:
        host = QW.QWidget()
        host.setStyleSheet("background: transparent;")

        v = QW.QVBoxLayout(host)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)

        # external Wrap toggle - calls into the editor's set_word_wrap
        bar = QW.QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addStretch(1)

        wrap_cb = QW.QCheckBox("Wrap")
        wrap_cb.setChecked(False)

        bar.addWidget(wrap_cb)

        v.addLayout(bar)

        ed = CompletingCodeEdit()
        ed.set_known_ids(list(self._project.file_ids.keys()))
        ed.set_interpreter(interpreter)
        ed.set_global_wrap(prefix, suffix)
        ed.set_body_text(body)
        ed.setReadOnly(True)
        ed.setStyleSheet(ed.styleSheet() + "background: #1d1b20;")
        ed.setMinimumHeight(min_height)

        v.addWidget(ed)

        wrap_cb.toggled.connect(ed.set_word_wrap)

        # stash the editor so callers can wire fade without unwrapping
        host._editor = ed

        return host

    def _render_script_block(self, data: dict[str, Any]) -> QW.QWidget:
        w = QW.QWidget()
        w.setStyleSheet("background: transparent;")

        outer = QW.QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        f = QW.QFormLayout()
        f.setContentsMargins(0, 0, 0, 0)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)

        interp = data.get("script_interpreter") or "(default)"
        f.addRow("Interpreter:", QW.QLabel(f"<code>{interp}</code>"))

        uses_prefix = bool(data.get("use_global_prefix"))
        uses_suffix = bool(data.get("use_global_suffix"))

        f.addRow("Uses prefix:", QW.QLabel("yes" if uses_prefix else "no"))
        f.addRow("Uses suffix:", QW.QLabel("yes" if uses_suffix else "no"))

        bs_state = str(data.get("build_state", "") or "-")
        f.addRow("Run status:", _make_status_badge(bs_state, kind="build"))

        if data.get("last_exit_code") is not None:
            f.addRow(
                "Last exit code:",
                QW.QLabel(str(data.get("last_exit_code"))),
            )

        outer.addLayout(f)

        # wrap source is per-side: Current = live project, Incoming = archive
        body = data.get("script_body") or ""
        interp_for_wrap = data.get("script_interpreter") or Interpreter.WSL_BASH

        wrap_src = (
            self._project_node_wrap_source()
            if data.get("_side") == "existing"
            else self._archive_node_wrap_source()
        )

        proj_prefix = wrap_src.get("prefix", {}).get(interp_for_wrap, "") if uses_prefix else ""
        proj_suffix = wrap_src.get("suffix", {}).get(interp_for_wrap, "") if uses_suffix else ""

        editor_widget = self._make_readonly_editor_with_wrap_toggle(
            body=body,
            interpreter=interp_for_wrap,
            prefix=proj_prefix,
            suffix=proj_suffix,
            min_height=120,
        )

        outer.addWidget(editor_widget)

        return w

    def _render_time_machine_block(self, data: dict[str, Any]) -> QW.QWidget:
        w = QW.QWidget()
        w.setStyleSheet("background: transparent;")

        f = QW.QFormLayout(w)
        f.setContentsMargins(0, 0, 0, 0)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)

        snaps = int(data.get("history_snapshots", 0) or 0)
        ts = float(data.get("history_max_ts", 0) or 0)

        f.addRow("Snapshots:", QW.QLabel(str(snaps)))

        if ts > 0:
            try:
                pretty = _time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    _time.localtime(ts),
                )
            except (OverflowError, OSError, ValueError):
                pretty = "-"

            f.addRow("Latest entry:", QW.QLabel(pretty))

        else:
            none_lbl = QW.QLabel("-")
            none_lbl.setStyleSheet(f"color: {_T.FG_MUTED};")
            f.addRow("Latest entry:", none_lbl)

        return w

    def _render_buildtest_block(self, data: dict[str, Any]) -> QW.QWidget:
        # matches the inspector Build & test panel, same _StatusPill
        w = QW.QWidget()
        w.setStyleSheet("background: transparent;")

        f = QW.QFormLayout(w)
        f.setContentsMargins(0, 0, 0, 0)
        f.setLabelAlignment(Qt.AlignRight | Qt.AlignTop)

        f.addRow("Build set:", QW.QLabel(data.get("build_set_name") or "-"))

        # build pill - colour + suffix mirror InspectorPanel._refresh_*
        bs = str(data.get("build_state", "") or "")

        b_color = {
            BuildState.NEW:      _T.STATUS_NEW,
            BuildState.QUEUED:   _T.STATUS_QUEUED,
            BuildState.RUNNING:  _T.STATUS_RUNNING,
            BuildState.OK:       _T.STATUS_OK,
            BuildState.OK_STALE: _T.STATUS_OK_STALE,
            BuildState.FAILED:   _T.STATUS_FAILED,
            BuildState.MANUAL:   _T.STATUS_MANUAL,
        }.get(bs, _T.STATUS_NEW)

        build_pretty = {
            BuildState.NEW:      "Not built",
            BuildState.QUEUED:   "Queued",
            BuildState.RUNNING:  "Running",
            BuildState.OK:       "Built OK",
            BuildState.OK_STALE: "Built (stale)",
            BuildState.FAILED:   "Build failed",
            BuildState.MANUAL:   "Manual",
        }.get(bs, bs or "-")

        build_extras: list[str] = []

        ec = data.get("last_exit_code")

        if ec is not None and bs == BuildState.FAILED:
            build_extras.append(f"exit code {ec}")

        elif ec is not None and bs == BuildState.OK and ec != 0:
            build_extras.append(f"exit code {ec}")

        d = data.get("last_build_duration")

        if d is not None and bs in (
            BuildState.OK,
            BuildState.OK_STALE,
            BuildState.FAILED,
        ):
            build_extras.append(_format_duration(d))

        b_pill = _StatusPill()

        b_pill.set_state(
            build_pretty,
            b_color,
            "  .  ".join(build_extras),
        )

        f.addRow("Build status:", b_pill)
        f.addRow("Test set:", QW.QLabel(data.get("test_set_name") or "-"))

        # test pill - phrasing matches the live inspector panel
        ts = str(data.get("test_state", "") or "")
        t_color = {
            TestState.QUEUED:  _T.STATUS_TEST_QUEUED,
            TestState.RUNNING: "#c89030",
            TestState.OK:      _T.STATUS_OK,
            TestState.FAILED:  _T.STATUS_TEST_FAILED,
        }.get(ts, _T.STATUS_NEW)

        if ts == TestState.NONE or not ts:
            test_pretty = "No test set" if not data.get("test_set_name") else "Ready"

        else:
            test_pretty = {
                TestState.QUEUED:  "Queued",
                TestState.RUNNING: "Running",
                TestState.OK:      "Test passed",
                TestState.FAILED:  "Test failed",
            }.get(ts, ts)

        test_extras: list[str] = []

        if data.get("last_accuracy") is not None:

            try:
                test_extras.append(
                    f"{float(data.get('last_accuracy')):.2f}%"
                )

            except (TypeError, ValueError):
                pass

        td = data.get("last_test_duration")

        if td is not None and ts in (TestState.OK, TestState.FAILED):
            test_extras.append(_format_duration(td))

        t_pill = _StatusPill()
        t_pill.set_state(
            test_pretty,
            t_color,
            "  .  ".join(test_extras),
        )

        f.addRow("Test status:", t_pill)

        return w

    # ---- Per-side data collection -------------------------------------

    def _collect_existing_node_view(self, node: Node | None) -> dict[str, Any]:
        if node is None:
            return {"name": "(missing)"}

        try:
            history = _rh.list_history(self._project, node)
        except Exception:
            history = []

        parents = []

        for pid in (node.parent_ids or []):
            p = self._project.nodes.get(pid)
            # full path so cross-group parents read unambiguously
            parents.append(p.path if p is not None else f"<missing {pid}>")

        try:
            self_files = [
                p.name for p in
                self._project.list_files(node, exclude_generated=True)
            ]
        except Exception:
            self_files = []

        gen = list(node.generated_files or []) + list(
            node.test_generated_files or []
        )

        bs_name = (
            self._project.command_sets[node.command_set].name
            if node.command_set
            and node.command_set in self._project.command_sets
            else ""
        )
        ts_name = (
            self._project.test_sets[node.test_set].name
            if node.test_set
            and node.test_set in self._project.test_sets
            else ""
        )

        return {
            "name": node.name,
            "label": node.label,
            "comment": node.comment,
            "passthrough": node.passthrough,
            "parents": parents,
            "self_files": self_files,
            "generated": sorted(gen),
            "script_vars": dict(node.script_vars or {}),
            "env_vars": dict(node.env_vars or {}),
            "build_set_name": bs_name,
            "test_set_name": ts_name,
            "build_state": node.build_state,
            "test_state": node.test_state,
            "last_exit_code": node.last_exit_code,
            "last_accuracy": node.last_accuracy,
            "last_build_duration": node.last_build_duration,
            "last_test_duration": node.last_test_duration,
            "history_snapshots": len(history),
            "history_max_ts": (history[0].timestamp if history else 0.0),
            # script-node fields - read by the Script section
            "script_interpreter": getattr(node, "script_interpreter", "") or "",
            "use_global_prefix": bool(getattr(node, "use_global_prefix", True)),
            "use_global_suffix": bool(getattr(node, "use_global_suffix", True)),
            "script_body": getattr(node, "script", "") or "",
            # side tag so builders can pick the right wrap source
            "_side": "existing",
        }

    def _collect_incoming_node_view(self, conflict: NodeConflict) -> dict[str, Any]:
        nd = conflict.incoming_node_dict or {}
        archive_nodes = (self._archive_info().data.get("nodes") or [])

        # strip the "group." prefix - label carries the group context separately
        def _bare(arc_nd: dict[str, Any]) -> str:
            raw = arc_nd.get("name") or ""
            lbl = arc_nd.get("label") or ""

            pref, rest = _split_path(raw)

            return rest if (pref and pref == lbl) else raw

        # full paths so the list compares directly against existing
        by_id_path = {
            n.get("id"): _path_for(n.get("label") or "", _bare(n))
            for n in archive_nodes
        }
        parents = [
            by_id_path.get(pid, f"<missing {pid}>")
            for pid in (nd.get("parent_ids") or [])
        ]

        all_files = _archive.list_archive_node_files(
            self._archive_info().zip_path, conflict.incoming_id,
        )

        gen_set = set(nd.get("generated_files") or [])
        gen_set |= set(nd.get("test_generated_files") or [])

        # match Project.list_files(exclude_generated=True) - drop ignore patterns
        # so runtime artefacts don't surface as "manual" files
        self_files = [
            n for n in all_files
            if n not in gen_set
            and not self._project.is_ignored(n)
        ]

        snaps = self._count_archive_history_snapshots(
            self._archive_info().zip_path,
            conflict.incoming_id,
        )

        cmd_by_id = {
            s.get("id"): s.get("name")
            for s in (self._archive_info().data.get("command_sets") or [])
        }
        test_by_id = {
            s.get("id"): s.get("name")
            for s in (self._archive_info().data.get("test_sets") or [])
        }

        return {
            # name is the bare segment - label carries the group
            "name": _bare(nd),
            "label": nd.get("label", ""),
            "comment": nd.get("comment", ""),
            "passthrough": bool(nd.get("passthrough")),
            "parents": parents,
            "self_files": self_files,
            "generated": sorted(gen_set),
            "script_vars": dict(nd.get("script_vars") or {}),
            "env_vars": dict(nd.get("env_vars") or {}),
            "build_set_name": cmd_by_id.get(nd.get("command_set")) or "",
            "test_set_name": test_by_id.get(nd.get("test_set")) or "",
            "build_state": nd.get("build_state", ""),
            "test_state": nd.get("test_state", ""),
            "last_exit_code": nd.get("last_exit_code"),
            "last_accuracy": nd.get("last_accuracy"),
            "last_build_duration": nd.get("last_build_duration"),
            "last_test_duration": nd.get("last_test_duration"),
            "history_snapshots": snaps,
            "history_max_ts": float(conflict.incoming_history_max_ts or 0),
            # script-node fields - see existing-side collector
            "script_interpreter": nd.get("script_interpreter", "") or "",
            "use_global_prefix": bool(nd.get("use_global_prefix", True)),
            "use_global_suffix": bool(nd.get("use_global_suffix", True)),
            "script_body": nd.get("script", "") or "",
            "_side": "incoming",
        }

    def _count_archive_history_snapshots(
        self,
        zip_path,
        node_id: str,
    ) -> int:
        prefix = f"{_node_archive_dir(node_id)}/history/"
        seen = set()

        try:
            with _zf.ZipFile(zip_path, "r") as zf:
                for m in zf.infolist():
                    if m.is_dir() or not m.filename.startswith(prefix):
                        continue

                    rest = m.filename[len(prefix):]

                    if not rest:
                        continue

                    rev = rest.split("/", 1)[0]

                    if rev:
                        seen.add(rev)

        except (OSError, _zf.BadZipFile):
            return 0

        return len(seen)

    def resizeEvent(self, event: QG.QResizeEvent) -> None:
        super().resizeEvent(event)
        # scrollbar may flip on resize - keep the offset in sync
        self._sync_preview_scrollbar_offset()

    def showEvent(self, event: QG.QShowEvent) -> None:
        super().showEvent(event)
        # initial sync once Qt has laid out the bar
        self._sync_preview_scrollbar_offset()

    def eventFilter(self, obj: QC.QObject, event: QC.QEvent) -> bool:
        # Show/Hide on the scroll bar is the most reliable visibility signal
        if (
            hasattr(self, "_sections_scroll")
            and obj is self._sections_scroll.verticalScrollBar()
            and event.type() in (
                QEvent.Show,
                QEvent.Hide,
                QEvent.Resize,
            )
        ):
            self._sync_preview_scrollbar_offset()

        return super().eventFilter(obj, event)

    def _sync_preview_scrollbar_offset(self) -> None:
        if not hasattr(self, "_preview_host") or not hasattr(self, "_sections_scroll"):
            return

        sb = self._sections_scroll.verticalScrollBar()

        if sb.isVisible():
            offset = sb.sizeHint().width()

        else:
            offset = 0

        m = self._preview_host.contentsMargins()

        if m.right() != offset:
            self._preview_host.setContentsMargins(
                m.left(), m.top(), offset, m.bottom(),
            )

    def _stamp_preview_status(self, canvas: _PreviewCanvas, node: Node) -> None:
        canvas._node.build_state = node.build_state
        canvas._node.test_state = node.test_state
        canvas._node.last_exit_code = node.last_exit_code
        canvas._node.last_accuracy = node.last_accuracy
        canvas._node.last_test_exit_code = node.last_test_exit_code
        canvas._node.last_build_duration = node.last_build_duration
        canvas._node.last_test_duration = node.last_test_duration

        canvas._node_item.update()

    def _stamp_preview_status_from_dict(
        self,
        canvas: _PreviewCanvas,
        nd: dict[str, Any],
    ) -> None:
        canvas._node.build_state = nd.get("build_state", "new") or "new"
        canvas._node.test_state = nd.get("test_state", "none") or "none"
        canvas._node.last_exit_code = nd.get("last_exit_code")
        canvas._node.last_accuracy = nd.get("last_accuracy")
        canvas._node.last_test_exit_code = nd.get("last_test_exit_code")
        canvas._node.last_build_duration = nd.get("last_build_duration")
        canvas._node.last_test_duration = nd.get("last_test_duration")

        canvas._node_item.update()

    def _archive_info(self) -> ArchiveInfo | Any:
        if self._info is not None:
            return self._info

        w: QW.QWidget | None = self

        while w is not None:
            info = getattr(w, "info", None)

            if info is not None:
                return info

            w = w.parentWidget()

        class _Stub:
            zip_path: Path = Path("")
            data: dict[str, Any] = {}

        return _Stub()

    def _make_list_label(self, items: list[str]) -> QW.QLabel:
        if not items:
            lbl = QW.QLabel("-")
            lbl.setStyleSheet(f"color: {_T.FG_MUTED};")
            return lbl

        lbl = QW.QLabel("\n".join(items))
        lbl.setTextFormat(Qt.PlainText)
        lbl.setWordWrap(True)

        return lbl

    def _make_kv_label(self, kv: dict[str, Any]) -> QW.QLabel:
        if not kv:
            lbl = QW.QLabel("-")
            lbl.setStyleSheet(f"color: {_T.FG_MUTED};")
            return lbl

        lines = [f"{k} = {v}" for k, v in sorted(kv.items())]

        lbl = QW.QLabel("\n".join(lines))
        lbl.setTextFormat(Qt.PlainText)
        lbl.setWordWrap(True)

        return lbl

    def _on_decision_changed(self) -> None:
        c: NodeConflict = self.conflict
        bid = self._buttons.checked_id()

        # bid 0 (Reuse) -> dim incoming; bid 1 (Add as new) -> both clear
        _set_pane_dim(self._incoming_pane, bid == 0)
        _set_pane_dim(self._existing_pane, False)

        # sections live outside the panes - fade them explicitly
        for w in self._incoming_section_widgets:
            _set_pane_dim(w, bid == 0)

        for w in self._existing_section_widgets:
            _set_pane_dim(w, False)

        # re-stamp after set_node_state so the archive status pill survives
        if bid == 1:
            shown_name = self._buttons.text_for(1).strip() or c.incoming_name

        else:
            shown_name = c.incoming_name

        self._incoming_canvas.set_node_state(
            name=shown_name,
            kind=c.incoming_kind,
            label=c.incoming_label,
            command_set_id=c.incoming_command_set,
        )
        self._stamp_preview_status_from_dict(
            self._incoming_canvas,
            c.incoming_node_dict or {},
        )

        self.validity_changed.emit()

    def commit(self) -> None:
        c: NodeConflict = self.conflict
        bid = self._buttons.checked_id()

        if bid == 1:
            c.decision = NODE_DECISION_SEPARATE
            c.rename_to = self._buttons.text_for(1).strip()

        else:
            c.decision = NODE_DECISION_REUSE

    def validation_error(self) -> str:
        c: NodeConflict = self.conflict

        if self._buttons.checked_id() != 1:
            return ""

        new_name = self._buttons.text_for(1).strip()

        if not new_name:
            return "New name cannot be empty."

        # match the model's alphabet up front
        try:
            self._project.validate_name(new_name)
        except ValueError as e:
            return str(e)

        # uniqueness is keyed by (label, name); rename inherits the incoming label
        for n in self._project.nodes.values():
            if n.label == c.incoming_label and n.name == new_name:
                pretty = _path_for(c.incoming_label, new_name)

                return (
                    f"A node at '{pretty}' already exists in "
                    f"this project."
                )

        return ""


class _ResourceOverlapsPage(QW.QWidget):
    """
    one page with global + shared overlap decisions side-by-side
    """

    def __init__(
        self,
        global_overlap: ResourceOverlap | None,
        shared_overlap: ResourceOverlap | None,
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.global_overlap = global_overlap
        self.shared_overlap = shared_overlap
        self._global_row: _DecisionButtonRow | None = None
        self._shared_row: _DecisionButtonRow | None = None
        self._build()

    def _build(self) -> None:
        v = QW.QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)
        head = QW.QLabel("<b>Resource overlaps</b>")
        head.setTextFormat(Qt.RichText)
        v.addWidget(head)
        v.addWidget(
            QW.QLabel(
                """These on-disk files exist in both the archive and your current project. Decide whether to merge (incoming overwrites overlapping files) or cancel the import."""
            )
        )

        if self.global_overlap is not None:
            section, row = self._build_section(
                "Global resources",
                "globals",
                self.global_overlap,
            )
            v.addWidget(section)
            self._global_row = row

        if self.shared_overlap is not None:
            section, row = self._build_section(
                "Shared files",
                "shared_folder",
                self.shared_overlap,
            )
            v.addWidget(section)
            self._shared_row = row

        v.addStretch(1)

    def _build_section(
        self,
        title: str,
        icon: str,
        overlap: ResourceOverlap,
    ) -> tuple[QW.QWidget, _DecisionButtonRow]:
        section = _StaticSection(title, icon=icon)

        bv = QW.QVBoxLayout(section.body())
        bv.setContentsMargins(10, 14, 10, 10)
        bv.setSpacing(8)

        # diff = bytes would change; ident = silent no-op (muted)
        diff_count = len(overlap.overlapping)
        ident_count = overlap.identical_count

        head = QW.QLabel(
            f"""<span style='color:{_T.ACCENT};'>{diff_count} differing file(s) would be overwritten.</span>"""
            + (
                f" <span style='color:{_T.FG_SECONDARY};'>"
                f"""{ident_count} file(s) are byte-identical and won't change.</span>"""
                if ident_count else ""
            )
        )
        head.setTextFormat(Qt.RichText)
        head.setWordWrap(True)

        bv.addWidget(head)

        # capped + diffs only - a 5000-file overlap shouldn't render every entry
        files_box = QW.QTextEdit()
        files_box.setReadOnly(True)
        files_box.setPlainText(
            "\n".join(overlap.overlapping[:200])
            + ("\n..." if diff_count > 200 else "")
        )
        files_box.setMinimumHeight(120)

        # monospace for column-aligned paths
        _files_font = _QF()
        _files_font.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        _files_font.setPointSize(9)

        files_box.setFont(_files_font)

        bv.addWidget(files_box)

        row = _DecisionButtonRow()
        row.add_button(
            0,
            "Merge",
            "merge",
            sub_text="Incoming overwrites differing files.",
        )
        row.add_button(
            1,
            "Cancel",
            "cancel",
            sub_text="Abort the import entirely.",
        )
        row.set_checked_id(0)

        bv.addWidget(row)

        return section, row

    def commit(self) -> None:
        if self.global_overlap is not None and self._global_row is not None:
            self.global_overlap.decision = (
                RESOURCE_DECISION_CANCEL
                if self._global_row.checked_id() == 1
                else RESOURCE_DECISION_MERGE
            )

        if self.shared_overlap is not None and self._shared_row is not None:
            self.shared_overlap.decision = (
                RESOURCE_DECISION_CANCEL
                if self._shared_row.checked_id() == 1
                else RESOURCE_DECISION_MERGE
            )


class ImportIntoCurrentDialog(QW.QDialog):
    """
    multi-step import dialog, one conflict per page
    """

    def __init__(
        self,
        project: Project,
        info: ArchiveInfo,
        parent: QW.QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self.project = project
        self.info = info

        self.setWindowTitle("Import into current project")
        self.setWindowIcon(_icon("incoming_boxed"))
        # modest minimum - script editors otherwise inflate it to ~700 wide
        self.setMinimumSize(560, 420)
        self.resize(900, 700)

        self.result_obj: ApplyResult | None = None

        self._cats: set[str] = set()
        self._report: ConflictReport | None = None
        self._conflict_pages: list[QW.QWidget] = []
        # tracked so we can disconnect cleanly between transitions
        self._ok_slot: Callable[..., Any] | None = None
        self._will_modify_flag: bool = False

        outer = QW.QVBoxLayout(self)

        head = QW.QLabel(
            f"""Importing from <b>{info.project_name or info.zip_path.name}</b> (version {info.version})"""
        )
        head.setTextFormat(Qt.RichText)

        outer.addWidget(head)

        # step indicator updates with each transition
        self._step_label = QW.QLabel("")
        self._step_label.setStyleSheet("color: #a39d92; padding: 2px 0 6px 0;")

        outer.addWidget(self._step_label)

        self._stack = QW.QStackedWidget()

        outer.addWidget(self._stack, 1)

        # validity warning + page-status label, side by side
        status_row = QW.QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(12)

        self._validity_warning = QW.QLabel("")
        self._validity_warning.setStyleSheet(
            "color: #c08a4e; padding: 4px 0;"
        )
        self._validity_warning.setWordWrap(True)
        self._validity_warning.setVisible(False)

        status_row.addWidget(self._validity_warning, 1)

        self._page_status_label = QW.QLabel("")
        self._page_status_label.setTextFormat(Qt.RichText)
        self._page_status_label.setStyleSheet("padding: 4px 0;")
        self._page_status_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        status_row.addWidget(self._page_status_label)

        outer.addLayout(status_row)

        # tracked so we disconnect cleanly when navigating
        self._validity_subject: _ConflictPage | None = None

        # footer: Cancel | (stretch) | Back | Next/Import
        footer = QW.QHBoxLayout()

        self._cancel_btn = QW.QPushButton("Cancel")
        self._cancel_btn.clicked.connect(self.reject)

        footer.addWidget(self._cancel_btn)
        footer.addStretch(1)

        self._back_btn = QW.QPushButton("Back")
        self._back_btn.clicked.connect(self._on_back)

        footer.addWidget(self._back_btn)

        self._next_btn = QW.QPushButton("Next")
        self._next_btn.setDefault(True)

        footer.addWidget(self._next_btn)

        outer.addLayout(footer)

        # picker now; conflict + confirm pages append once we have a report
        self._picker_page = self._build_picker_page()
        self._stack.addWidget(self._picker_page)

        self._confirm_page = self._build_confirm_page()

        self._show_picker()

    # ---- page builders -------------------------------------------------

    def _build_picker_page(self) -> QW.QWidget:
        page = QW.QWidget()

        v = QW.QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)

        # default: everything except the "include unused" toggles
        default_checked = set(self.info.available) - {
            CATEGORY_BUILD_SETS_UNUSED,
            CATEGORY_TEST_SETS_UNUSED,
            CATEGORY_GROUPS_UNUSED,
        }

        self._picker = _CategoryPicker(
            "Pick what to import",
            list(self.info.available),
            default_checked=default_checked,
            stats=self.info.stats,
        )
        self._picker.install_required_set_lock()

        scroll = QW.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QW.QFrame.NoFrame)
        scroll.setWidget(self._picker)

        v.addWidget(scroll, 1)

        nodes_box = self._picker._boxes.get(CATEGORY_NODES)

        if nodes_box is not None:
            nodes_box.toggled.connect(self._on_nodes_toggled)

        self._on_nodes_toggled(
            nodes_box.isChecked() if nodes_box is not None else True
        )

        return page

    def _build_confirm_page(self) -> QW.QWidget:
        page = QW.QWidget()

        v = QW.QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)

        head = QW.QLabel("<b>Review & confirm</b>")
        head.setTextFormat(Qt.RichText)

        v.addWidget(head)
        v.addWidget(
            QW.QLabel(
                """Each category lists what the import will do. Collapse the ones you don't need; click Import to apply."""
            )
        )

        # scrollable card stack, dark page background = cards pop
        scroll = QW.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QW.QFrame.NoFrame)

        self._confirm_body = QW.QWidget()
        self._confirm_body.setObjectName("_confirm_page_body")
        self._confirm_body.setStyleSheet(
            f"""
            #_confirm_page_body {{
              background: {_T.BG_APP};
            }}
            """
        )

        self._confirm_body_layout = QW.QVBoxLayout(self._confirm_body)
        self._confirm_body_layout.setContentsMargins(8, 8, 8, 8)
        self._confirm_body_layout.setSpacing(12)

        scroll.setWidget(self._confirm_body)

        v.addWidget(scroll, 1)

        self._confirm_warning = QW.QLabel("")
        self._confirm_warning.setTextFormat(Qt.RichText)
        self._confirm_warning.setWordWrap(True)

        v.addWidget(self._confirm_warning)

        return page

    def _on_nodes_toggled(self, checked: bool) -> None:
        for cat in (CATEGORY_TIME_MACHINE,):

            if cat in self._picker._boxes:
                self._picker.set_enabled_for(cat, checked)

                if not checked:
                    self._picker._boxes[cat].setChecked(False)

    # ---- navigation primitives ----------------------------------------

    def _connect_ok(self, slot: Callable[..., Any]) -> None:
        if self._ok_slot is not None:

            try:
                self._next_btn.clicked.disconnect(self._ok_slot)

            except (TypeError, RuntimeError):
                pass

        self._ok_slot = slot

        self._next_btn.clicked.connect(self._ok_slot)

    def _show_picker(self) -> None:
        self._stack.setCurrentWidget(self._picker_page)

        self._step_label.setText("Step 1 - Pick categories")

        self._next_btn.setText("Next")
        self._back_btn.setEnabled(False)

        self._connect_ok(self._on_next_from_picker)
        self._subscribe_validity(None)

    def _show_conflict_page(self, idx: int) -> None:
        page = self._conflict_pages[idx]

        self._stack.setCurrentWidget(page)

        total = len(self._conflict_pages)

        self._step_label.setText(
            f"Conflict {idx + 1} of {total} - {self._page_step_label(page)}"
        )

        is_last = idx == total - 1

        self._next_btn.setText("Review && confirm..." if is_last else "Next")
        self._back_btn.setEnabled(True)

        # Bind to a closure that knows the next-step target.
        self._connect_ok(lambda _checked=False, i=idx: self._advance_conflict(i))

        # both ducktype the validity API
        if isinstance(page, (_ConflictPage, _SettingsConflictsPage)):
            self._subscribe_validity(page)

        else:
            self._subscribe_validity(None)

    def _show_confirm(self) -> None:
        self._populate_confirm_page(self._report)
        self._stack.setCurrentWidget(self._confirm_page)

        total = len(self._conflict_pages)

        self._step_label.setText(
            f"Step {total + 2} - Review & confirm"
            if total else "Step 2 - Review & confirm"
        )

        # cancelled overlap turns confirm into a "review then close" screen
        if self._is_cancellation_pending(self._report):
            self._next_btn.setText("Close (import cancelled)")
            self._connect_ok(lambda _checked=False: self.reject())

        else:
            self._next_btn.setText(
                "Import (irreversible)" if self._will_modify_flag
                else "Import"
            )
            self._connect_ok(self._on_confirm)

        # back stays enabled - _on_back routes to the picker on zero conflicts
        self._back_btn.setEnabled(True)
        self._subscribe_validity(None)

    def _is_cancellation_pending(self, report: ConflictReport) -> bool:
        if (
            report.global_overlap is not None
            and report.global_overlap.decision == RESOURCE_DECISION_CANCEL
        ):
            return True

        if (
            report.shared_overlap is not None
            and report.shared_overlap.decision == RESOURCE_DECISION_CANCEL
        ):
            return True

        return False

    def _subscribe_validity(self, page: _ConflictPage | None) -> None:
        """
        wire the inline validity warning
        + next-button gate to one conflict page at a time
        """
        if self._validity_subject is not None:
            try:
                self._validity_subject.validity_changed.disconnect(
                    self._refresh_validity
                )
            except (TypeError, RuntimeError):
                pass

            self._validity_subject = None

        self._validity_subject = page

        if page is not None:
            page.validity_changed.connect(self._refresh_validity)

        self._refresh_validity()

    def _refresh_validity(self) -> None:
        page = self._validity_subject
        err = page.validation_error() if page is not None else ""

        if err:
            self._validity_warning.setText(err)
            self._validity_warning.setVisible(True)
            self._next_btn.setEnabled(False)

        else:
            self._validity_warning.clear()
            self._validity_warning.setVisible(False)
            self._next_btn.setEnabled(True)

        # pages with page_status_text() render it next to the validity warning
        status_text = ""

        if page is not None:
            getter = getattr(page, "page_status_text", None)

            if callable(getter):
                try:
                    status_text = getter() or ""
                except Exception:
                    status_text = ""

        self._page_status_label.setText(status_text)
        self._page_status_label.setVisible(bool(status_text))

    def _on_back(self) -> None:
        cur = self._stack.currentWidget()

        if cur is self._confirm_page:
            # last conflict page if any, otherwise the picker
            if self._conflict_pages:
                self._show_conflict_page(len(self._conflict_pages) - 1)

            else:
                self._show_picker()

            return

        if cur in self._conflict_pages:
            i = self._conflict_pages.index(cur)

            if i > 0:
                self._show_conflict_page(i - 1)

            else:
                self._show_picker()

    def _page_step_label(self, page: QW.QWidget) -> str:
        if isinstance(page, _SettingsConflictsPage):
            return "Project settings"

        if isinstance(page, _SetConflictPage):
            kind = page._kind.capitalize()
            return f"{kind} set '{page.conflict.incoming_name}'"

        if isinstance(page, _NodeConflictPage):
            return f"Node '{page.conflict.incoming_name}'"

        if isinstance(page, _ResourceOverlapsPage):
            return "Resource overlaps"

        return "Conflict"

    # ---- transitions ---------------------------------------------------

    def _on_next_from_picker(self) -> None:
        cats = self._picker.selected()

        if not cats:
            QW.QMessageBox.warning(
                self,
                "Nothing selected",
                "Tick at least one category to import.",
            )

            return

        # cache hit: same picks since last scan - skip rebuild
        if (
            self._cats == cats and self._report is not None
            and self._stack.indexOf(self._confirm_page) != -1
        ):
            if self._conflict_pages:
                self._show_conflict_page(0)

            else:
                self._show_confirm()

            return

        # scan + page rebuild share one progress popup
        def _scan_and_build(rep: _ProgressDialog) -> ConflictReport:
            report = _archive.compute_conflicts(
                self.project,
                self.info,
                cats,
                reporter=rep,
            )

            self._rebuild_conflict_pages(report, reporter=rep)

            return report

        try:
            report = _run_with_progress(
                self,
                "Scanning for conflicts",
                _scan_and_build,
            )

        except Exception as e:
            QW.QMessageBox.critical(self, "Scan failed", str(e))

            return

        self._cats = cats
        self._report = report

        if self._conflict_pages:
            self._show_conflict_page(0)

        else:
            self._show_confirm()

    def _rebuild_conflict_pages(
        self,
        report: ConflictReport,
        reporter: Any | None = None,
    ) -> None:
        for page in self._conflict_pages:
            self._stack.removeWidget(page)
            page.deleteLater()

        self._conflict_pages = []

        # confirm page goes last - pop it so indices stay clean
        if self._stack.indexOf(self._confirm_page) != -1:
            self._stack.removeWidget(self._confirm_page)

        # set_fully_equal skips silently-reused sets; description-only diffs still need a page
        bs_pages = sum(
            1 for c in report.build_set_conflicts
            if not _archive.set_fully_equal(c)
        )

        ts_pages = sum(
            1 for c in report.test_set_conflicts
            if not _archive.set_fully_equal(c)
        )

        nd_pages = len(report.node_conflicts)

        settings_page = 1 if report.settings_user_decisions() else 0

        res_page_count = (
            1 if report.global_overlap is not None
            or report.shared_overlap is not None
            else 0
        )

        total = max(
            1,
            settings_page + bs_pages + ts_pages + nd_pages + res_page_count,
        )

        if reporter is not None:
            reporter.stage("Building conflict pages", total)

        def _tick(label: str) -> None:
            if reporter is not None:
                reporter.tick(label)

        # order: Settings -> build sets -> test sets -> nodes -> resource overlaps
        if report.settings_user_decisions():
            _tick("settings")

            page = _SettingsConflictsPage(
                self.project,
                report.file_id_conflicts,
                report.label_conflicts,
                report.lock_conflicts,
                script_wrap_conflicts=report.script_wrap_conflicts,
                env_vars_conflict=report.env_vars_conflict,
                path_append_conflict=report.path_append_conflict,
            )

            self._conflict_pages.append(page)
            self._stack.addWidget(page)

        for c in report.build_set_conflicts:

            if _archive.set_fully_equal(c):
                continue

            _tick(f"build set: {c.incoming_name}")

            page = _SetConflictPage(self.project, c, "build", info=self.info)

            self._conflict_pages.append(page)
            self._stack.addWidget(page)

        for c in report.test_set_conflicts:

            if _archive.set_fully_equal(c):
                continue

            _tick(f"test set: {c.incoming_name}")

            page = _SetConflictPage(self.project, c, "test", info=self.info)

            self._conflict_pages.append(page)
            self._stack.addWidget(page)

        for c in report.node_conflicts:
            _tick(f"node: {c.incoming_name}")

            page = _NodeConflictPage(self.project, c, info=self.info)

            self._conflict_pages.append(page)
            self._stack.addWidget(page)

        if (
            report.global_overlap is not None
            or report.shared_overlap is not None
        ):
            _tick("resource overlaps")

            res_page = _ResourceOverlapsPage(
                report.global_overlap,
                report.shared_overlap,
            )

            self._conflict_pages.append(res_page)
            self._stack.addWidget(res_page)

        self._stack.addWidget(self._confirm_page)

    def _advance_conflict(self, current_idx: int) -> None:
        # resource Cancel is honored later on confirm - user can still go Back
        page = self._conflict_pages[current_idx]
        page.commit()

        if current_idx + 1 < len(self._conflict_pages):
            self._show_conflict_page(current_idx + 1)

        else:
            self._show_confirm()

    # ---- confirm page --------------------------------------------------

    def _populate_confirm_page(self, report: ConflictReport) -> None:
        self._will_modify_flag = self._will_modify(report)

        # tear down previous sections - cats/decisions may have changed
        while self._confirm_body_layout.count() > 0:
            item = self._confirm_body_layout.takeAt(0)

            if item is None:
                break

            w = item.widget()

            if w is not None:
                w.deleteLater()

        # builders return None when there's nothing to show; order mirrors the picker
        section_builders = (
            self._build_confirm_categories_section,
            self._build_confirm_fid_section,
            self._build_confirm_label_section,
            self._build_confirm_lock_section,
            lambda r: self._build_confirm_set_section(r, "build"),
            lambda r: self._build_confirm_set_section(r, "test"),
            self._build_confirm_node_section,
            self._build_confirm_script_wrap_section,
            self._build_confirm_env_paths_section,
            self._build_confirm_comments_section,
            lambda r: self._build_confirm_resource_section(r, "global"),
            lambda r: self._build_confirm_resource_section(r, "shared"),
        )

        added = 0

        for builder in section_builders:
            section = builder(report)

            if section is not None:
                self._confirm_body_layout.addWidget(section)
                added += 1

        if not added:
            none_lbl = QW.QLabel(
                """Nothing to import. Use Back to widen the selection or Cancel to dismiss the dialog."""
            )
            none_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")
            none_lbl.setWordWrap(True)

            self._confirm_body_layout.addWidget(none_lbl)

        self._confirm_body_layout.addStretch(1)

        # banner: Cancellation pending / Irreversible / Additive
        if self._is_cancellation_pending(report):
            self._confirm_warning.setText(
                """
                <b style='color:#c08a4e;'>Import will be cancelled.</b><br>
                You picked Cancel on one of the resource overlap categories.
                Review your decisions above, then click <b>Close</b> below to
                dismiss the dialog without applying anything. Use Back to revisit
                the resource overlap page if you'd like to change your mind.
                """
            )

        elif self._will_modify_flag:
            self._confirm_warning.setText(
                """
                <b style='color:#c08a4e;'>Action is irreversible.</b><br>
                Some entities will be merged or overwritten. We strongly recommend
                backing up the project folder first. On confirm, the undo history
                will be cleared.
                """
            )

        else:
            self._confirm_warning.setText(
                """<span style='color:#5b7d3a;'>This import is purely additive and can be undone (Edit > Undo).</span>"""
            )

    # ---- Confirm-page section builders --------------------------------

    def _confirm_section(
        self,
        title: str,
        icon: str,
        *,
        summary: str = "",
        groups: list[tuple[str, list[str], str | None]] | None = None,
        expanded: bool = True,
    ) -> QW.QWidget | None:
        groups = groups or []

        has_any = bool(summary) or any(items for _, items, _ in groups)

        if not has_any:
            return None

        full_title = (f"{title} - {summary}" if summary else title)

        section = _make_section(full_title, icon=icon, expanded=expanded)
        _set_section_card_color(section, _T.BG_CARD)

        body = QW.QVBoxLayout(section.body())
        body.setContentsMargins(10, 8, 10, 8)
        body.setSpacing(6)

        for label, items, style in groups:

            if not items:
                continue

            if label:
                head = QW.QLabel(f"<b>{label}</b>")
                head.setTextFormat(Qt.RichText)
                head.setStyleSheet(
                    (style or f"color: {_T.FG_PRIMARY};")
                    + " background: transparent;"
                )

                body.addWidget(head)

            for item in items:
                lbl = QW.QLabel(f"  * {item}")
                lbl.setTextFormat(Qt.RichText)
                lbl.setWordWrap(True)
                lbl.setStyleSheet(
                    f"""color: {_T.FG_SECONDARY}; background: transparent; padding-left: 6px;"""
                )

                body.addWidget(lbl)

        return section

    def _build_confirm_categories_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        cats = self._cats
        items = [
            CATEGORY_LABELS.get(c, c) for c in ALL_CATEGORIES
            if c in cats
        ]

        return self._confirm_section(
            "Selected categories",
            "settings",
            summary=f"{len(items)} ticked",
            groups=[("", items, None)],
            expanded=False,
        )

    def _build_confirm_fid_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        # bucket each id into added / merged / overwritten / renamed
        added: list[str] = []
        merged: list[str] = []
        overwritten: list[str] = []
        renamed: list[str] = []

        conflicts_by_id = {c.incoming_id: c for c in report.file_id_conflicts}

        for fd in (self.info.data.get("file_ids") or []):
            fid = fd.get("id") or ""

            if not fid:
                continue

            c = conflicts_by_id.get(fid)

            if c is None:
                added.append(f"<code>{fid}</code>")
                continue

            if c.fields_equal:
                merged.append(f"<code>{fid}</code> (identical, auto-folded)")
                continue

            if c.decision == FILE_ID_DECISION_KEEP_SOURCE:
                merged.append(
                    f"<code>{fid}</code> (kept current's pattern)"
                )

            elif c.decision == FILE_ID_DECISION_KEEP_INCOMING:
                overwritten.append(
                    f"<code>{fid}</code> (overwrite current's pattern)"
                )

            elif c.decision == FILE_ID_DECISION_RENAME:
                renamed.append(
                    f"""<code>{fid}</code> -> <code>{c.rename_to or '(auto)'}</code>"""
                )

        summary_parts = []

        if added: summary_parts.append(f"{len(added)} added")
        if merged: summary_parts.append(f"{len(merged)} merged")
        if overwritten: summary_parts.append(f"{len(overwritten)} overwritten")
        if renamed: summary_parts.append(f"{len(renamed)} renamed")

        return self._confirm_section(
            "File ID rules",
            "file_ids",
            summary=", ".join(summary_parts),
            groups=[
                ("Will add", added, f"color: {_T.SECONDARY};"),
                ("Will merge", merged, f"color: {_T.FG_PRIMARY};"),
                ("Will overwrite", overwritten, f"color: {_T.ACCENT_HOVER};"),
                (
                    "Will add as new (rename)",
                    renamed,
                    f"color: {_T.FG_PRIMARY};",
                ),
            ],
        )

    def _build_confirm_label_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        # groups come from settings.labels in the manifest
        added: list[str] = []
        merged_existing: list[str] = []
        merged_incoming: list[str] = []
        renamed: list[str] = []

        conflicts_by_name = {
            c.incoming_name: c
            for c in report.label_conflicts
        }

        in_labels = dict(
            (self.info.data.get("settings") or {}).get("labels", {}) or {}
        )
        in_labels.update(self.info.data.get("labels", {}) or {})

        for name in in_labels.keys():
            c = conflicts_by_name.get(name)

            if c is None:
                added.append(f"<code>{name}</code>")

            elif c.decision in (
                LABEL_DECISION_REUSE,
                LABEL_DECISION_KEEP_SOURCE,
            ):
                merged_existing.append(
                    f"""<code>{name}</code> (keep current properties; fold imported nodes in)"""
                )

            elif c.decision == LABEL_DECISION_KEEP_INCOMING:
                merged_incoming.append(
                    f"""<code>{name}</code> (overwrite with incoming properties; fold imported nodes in)"""
                )

            else:  # LABEL_DECISION_RENAME - Add as new
                renamed.append(
                    f"""<code>{name}</code> -> (added under a new prefix on import)"""
                )

        summary_parts = []

        if added: summary_parts.append(f"{len(added)} added")

        merged_total = len(merged_existing) + len(merged_incoming)

        if merged_total: summary_parts.append(f"{merged_total} merged")
        if renamed: summary_parts.append(f"{len(renamed)} added as new")

        return self._confirm_section(
            "Groups",
            "groups",
            summary=", ".join(summary_parts),
            groups=[
                ("Will add", added, f"color: {_T.SECONDARY};"),
                (
                    "Will merge - keep current properties",
                    merged_existing,
                    f"color: {_T.FG_PRIMARY};",
                ),
                (
                    "Will merge - overwrite with incoming properties",
                    merged_incoming,
                    f"color: {_T.FG_PRIMARY};",
                ),
                (
                    "Will add as new (renamed)",
                    renamed,
                    f"color: {_T.FG_SECONDARY};",
                ),
            ],
        )

    def _build_confirm_lock_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        added: list[str] = []
        merged: list[str] = []
        renamed: list[str] = []

        conflicts_by_name = {
            c.incoming_name: c
            for c in report.lock_conflicts
        }

        in_locks = list(
            (self.info.data.get("settings") or {}).get("locks", []) or []
        )

        for ln in in_locks:
            c = conflicts_by_name.get(ln)

            if c is None:
                added.append(f"<code>{ln}</code>")

            elif c.decision == LOCK_DECISION_RENAME:
                new_name = c.rename_to or f"{ln} (imported)"

                renamed.append(
                    f"<code>{ln}</code> -> <code>{new_name}</code>"
                )

            else:
                merged.append(f"<code>{ln}</code> (silent merge)")

        summary_parts = []

        if added: summary_parts.append(f"{len(added)} added")
        if merged: summary_parts.append(f"{len(merged)} merged")
        if renamed: summary_parts.append(f"{len(renamed)} renamed")

        return self._confirm_section(
            "Locks",
            "locks",
            summary=", ".join(summary_parts),
            groups=[
                ("Will add", added, f"color: {_T.SECONDARY};"),
                ("Will merge", merged, f"color: {_T.FG_PRIMARY};"),
                ("Will rename", renamed, f"color: {_T.FG_SECONDARY};"),
            ],
        )

    def _build_confirm_set_section(
        self,
        report: ConflictReport,
        kind: str,
    ) -> QW.QWidget | None:
        """
        kind is "build" or "test"
        """
        if kind == "build":
            data_key = "command_sets"
            conflicts = report.build_set_conflicts
            title = "Build sets"
            icon = "build_sets"

        else:
            data_key = "test_sets"
            conflicts = report.test_set_conflicts
            title = "Test sets"
            icon = "test_sets"

        added: list[str] = []
        merged: list[str] = []
        overwritten: list[str] = []
        renamed: list[str] = []

        conflicts_by_name = {c.incoming_name: c for c in conflicts}

        for sd in (self.info.data.get(data_key) or []):
            name = sd.get("name") or ""

            if not name:
                continue

            c = conflicts_by_name.get(name)

            if c is None:
                added.append(f"<code>{name}</code>")
                continue

            if _archive.set_fully_equal(c):
                merged.append(
                    f"<code>{name}</code> (identical, auto-folded)"
                )
                continue

            if c.decision in (SET_DECISION_KEEP_SOURCE, SET_DECISION_REUSE):
                merged.append(
                    f"""<code>{name}</code> ({'auto-fold' if c.bodies_equal else 'fold onto current'})"""
                )

            elif c.decision == SET_DECISION_KEEP_INCOMING:
                overwritten.append(
                    f"<code>{name}</code> (overwrite current's script)"
                )

            elif c.decision == SET_DECISION_RENAME:
                renamed.append(
                    f"""<code>{name}</code> -> <code>{c.rename_to or '(auto)'}</code>"""
                )

        summary_parts = []

        if added: summary_parts.append(f"{len(added)} added")
        if merged: summary_parts.append(f"{len(merged)} merged")
        if overwritten: summary_parts.append(f"{len(overwritten)} overwritten")
        if renamed: summary_parts.append(f"{len(renamed)} renamed")

        return self._confirm_section(
            title,
            icon,
            summary=", ".join(summary_parts),
            groups=[
                ("Will add", added, f"color: {_T.SECONDARY};"),
                ("Will merge", merged, f"color: {_T.FG_PRIMARY};"),
                ("Will overwrite", overwritten, f"color: {_T.ACCENT_HOVER};"),
                (
                    "Will add as new (rename)",
                    renamed,
                    f"color: {_T.FG_PRIMARY};",
                ),
            ],
        )

    def _build_confirm_node_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        added: list[str] = []
        merged: list[str] = []
        separated: list[str] = []

        conflicts_by_name = {
            c.incoming_name: c
            for c in report.node_conflicts
        }

        for nd in (self.info.data.get("nodes") or []):
            name = nd.get("name") or ""

            if not name:
                continue

            c = conflicts_by_name.get(name)

            if c is None:
                added.append(f"<code>{name}</code>")
                continue

            if c.decision == NODE_DECISION_REUSE:
                merged.append(
                    f"<code>{name}</code> (fold incoming onto current)"
                )

            else:  # NODE_DECISION_SEPARATE
                separated.append(
                    f"""<code>{name}</code> -> <code>{c.rename_to or '(auto)'}</code>"""
                )

        summary_parts = []

        if added: summary_parts.append(f"{len(added)} added")
        if merged: summary_parts.append(f"{len(merged)} merged")
        if separated: summary_parts.append(f"{len(separated)} added as new")

        return self._confirm_section(
            "Nodes",
            "node",
            summary=", ".join(summary_parts),
            groups=[
                ("Will add", added, f"color: {_T.SECONDARY};"),
                (
                    "Will merge onto existing",
                    merged,
                    f"color: {_T.ACCENT_HOVER};",
                ),
                (
                    "Will add as new (rename)",
                    separated,
                    f"color: {_T.FG_PRIMARY};",
                ),
            ],
        )

    def _build_confirm_script_wrap_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        kept: list[str] = []
        overwritten: list[str] = []
        
        for c in report.script_wrap_conflicts:
            label = f"<code>{c.kind}/{c.interpreter}</code>"

            if c.decision == SCRIPT_WRAP_DECISION_OVERWRITE:
                overwritten.append(label)

            else:
                kept.append(label)

        summary_parts = []

        if kept: summary_parts.append(f"{len(kept)} kept")
        if overwritten: summary_parts.append(f"{len(overwritten)} overwritten")

        return self._confirm_section(
            "Script prefix / suffix",
            "script",
            summary=", ".join(summary_parts),
            groups=[
                ("Will keep current", kept, f"color: {_T.FG_PRIMARY};"),
                (
                    "Will overwrite",
                    overwritten,
                    f"color: {_T.ACCENT_HOVER};",
                ),
            ],
        )

    def _build_confirm_env_paths_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        # env_vars + path_append share the Skip / Merge-unique pattern
        groups = []
        summary_parts = []

        env = report.env_vars_conflict

        if env is not None:
            verb = (
                "Will merge unique"
                if env.decision == BULK_DECISION_MERGE
                else "Will skip"
            )

            new_keys = [
                f"<code>{k}</code>={env.incoming.get(k)}"
                for k in env.new_entries
            ]

            kept_keys = [
                f"<code>{k}</code> (kept current)"
                for k in env.collisions
            ]

            if env.decision == BULK_DECISION_MERGE:
                groups.append(
                    (
                        f"Env vars - {verb}",
                        new_keys,
                        f"color: {_T.SECONDARY};",
                    )
                )
                groups.append(
                    (
                        f"Env vars - kept current value",
                        kept_keys,
                        f"color: {_T.FG_SECONDARY};",
                    ),
                )

                if new_keys:
                    summary_parts.append(
                        f"env vars: {len(new_keys)} added"
                    )

            else:
                groups.append(
                    (
                        f"Env vars - skipped",
                        new_keys + kept_keys,
                        f"color: {_T.FG_MUTED};",
                    ),
                )
                summary_parts.append("env vars: skip")

        paths = report.path_append_conflict

        if paths is not None:
            verb = (
                "Will merge unique"
                if paths.decision == BULK_DECISION_MERGE
                else "Will skip"
            )

            new_entries = [f"<code>{p}</code>" for p in paths.new_entries]

            if paths.decision == BULK_DECISION_MERGE:
                groups.append(
                    (
                        f"PATH entries - {verb}",
                        new_entries,
                        f"color: {_T.SECONDARY};",
                    ),
                )

                if new_entries: summary_parts.append(
                    f"PATH: {len(new_entries)} added"
                )

            else:
                groups.append(
                    (
                        f"PATH entries - skipped",
                        new_entries,
                        f"color: {_T.FG_MUTED};",
                    ),
                )
                summary_parts.append("PATH: skip")

        return self._confirm_section(
            "Env & Paths",
            "env",
            summary=", ".join(summary_parts),
            groups=groups,
        )

    def _build_confirm_comments_section(
        self,
        report: ConflictReport,
    ) -> QW.QWidget | None:
        if CATEGORY_COMMENTS not in self._cats:
            return None

        incoming = list(self.info.data.get("comments") or [])

        total = len(incoming)

        if not total:
            return None

        merged = report.comments_to_merge_count

        new_count = total - merged

        # preview a handful of texts
        preview_lines = []

        for cd in incoming[:6]:
            text = (cd.get("text", "") or "").strip()

            if not text:
                text = "(empty)"

            if len(text) > 60:
                text = text[:57] + "..."

            preview_lines.append(f"<code>{text}</code>")

        if total > 6:
            preview_lines.append(f"...and {total - 6} more")

        summary_parts = []

        if new_count: summary_parts.append(f"{new_count} added")
        if merged: summary_parts.append(f"{merged} merged")

        return self._confirm_section(
            "Comments",
            "comment",
            summary=", ".join(summary_parts),
            groups=[
                ("Preview", preview_lines, f"color: {_T.FG_PRIMARY};"),
            ],
        )

    def _build_confirm_resource_section(
        self,
        report: ConflictReport,
        kind: str,
    ) -> QW.QWidget | None:
        if kind == "global":
            cat = CATEGORY_GLOBALS
            overlap = report.global_overlap
            title = "Global resources"
            icon = "globals"
            archive_prefix = "global/"

        else:
            cat = CATEGORY_SHARED
            overlap = report.shared_overlap
            title = "Shared files"
            icon = "shared_folder"
            archive_prefix = "shared/"

        if cat not in self._cats:
            return None

        stat = self.info.stats.get(cat) or {}

        total_files = int(stat.get("files", 0) or 0)
        total_bytes = int(stat.get("size_bytes", 0) or 0)

        if not total_files:
            return None

        # peek at the archive's central directory for a snippet
        snippet = _archive._peek_archive_members(
            self.info.zip_path,
            archive_prefix,
            limit=6,
        )

        diff_overwrite = (
            len(overlap.overlapping)
            if (
                overlap is not None
                and overlap.decision == RESOURCE_DECISION_MERGE
            )
            else 0
        )

        identical = (
            overlap.identical_count
            if overlap is not None else 0
        )

        # approximate - the precise count lands on apply
        net_add = max(0, total_files - diff_overwrite - identical)

        summary_parts = [
            f"{total_files} file(s), {_format_size(total_bytes)}",
        ]

        if net_add: summary_parts.append(f"{net_add} new")

        if diff_overwrite:
            summary_parts.append(f"{diff_overwrite} overwritten")

        if identical:
            summary_parts.append(f"{identical} identical (no-op)")

        preview = [f"<code>{n}</code>" for n in snippet]

        if total_files > len(snippet):
            preview.append(f"...and {total_files - len(snippet)} more")

        return self._confirm_section(
            title,
            icon,
            summary=" . ".join(summary_parts),
            groups=[
                ("Preview", preview, f"color: {_T.FG_PRIMARY};"),
            ],
        )

    def _will_modify(self, report: ConflictReport) -> bool:
        # set/file_id conflicts can rewrite refs - those count as modifications
        for c in report.build_set_conflicts + report.test_set_conflicts:

            if _archive.set_fully_equal(c):
                continue

            if c.decision == SET_DECISION_KEEP_INCOMING:
                return True

            if (
                not c.bodies_equal
                and c.decision in (
                    SET_DECISION_KEEP_SOURCE,
                    SET_DECISION_REUSE,
                )
            ):
                # folds incoming refs onto existing -> not undoable
                return True

        for c in report.file_id_conflicts:

            if c.fields_equal:
                continue

            if c.decision in (
                FILE_ID_DECISION_KEEP_INCOMING,
                FILE_ID_DECISION_KEEP_SOURCE,
                FILE_ID_DECISION_REUSE,
            ):
                return True

        # group merges fold imported nodes onto an existing group - the
        # label-membership change is the destructive bit; only RENAME stays additive
        for c in report.label_conflicts:

            if c.decision in (
                LABEL_DECISION_REUSE,
                LABEL_DECISION_KEEP_SOURCE,
                LABEL_DECISION_KEEP_INCOMING,
            ):
                return True

        # locks have no body - merge is additive
        for c in report.node_conflicts:

            if c.decision == NODE_DECISION_REUSE:
                return True

        if (
            report.global_overlap is not None
            and report.global_overlap.decision == RESOURCE_DECISION_MERGE
            and report.global_overlap.overlapping
        ):
            return True

        if (
            report.shared_overlap is not None
            and report.shared_overlap.decision == RESOURCE_DECISION_MERGE
            and report.shared_overlap.overlapping
        ):
            return True

        # script wrap overwrites are non-undoable value replacements
        for c in report.script_wrap_conflicts:

            if c.decision == SCRIPT_WRAP_DECISION_OVERWRITE:
                return True

        # mirror apply_import's forced-irreversibility rule so the
        # banner warns before "Undo history cleared" surprises the user
        cats = self._cats

        if CATEGORY_GLOBALS in cats and self.info.data.get("global_paths"):
            pass

        gstat = self.info.stats.get(CATEGORY_GLOBALS) or {}
        sstat = self.info.stats.get(CATEGORY_SHARED) or {}

        if CATEGORY_GLOBALS in cats and gstat.get("files", 0):
            return True

        if CATEGORY_SHARED in cats and sstat.get("files", 0):
            return True

        # node_results / time_machine: irreversible only when merging
        # onto an existing node (new nodes are additive)
        any_node_merged = any(
            c.decision == NODE_DECISION_REUSE
            for c in report.node_conflicts
        )

        if CATEGORY_NODE_RESULTS in cats and any_node_merged:
            return True

        if CATEGORY_TIME_MACHINE in cats and any_node_merged:
            return True

        return False

    def _summarize_pending(self, report: ConflictReport) -> str:
        cats = self._cats
        lines: list[str] = []

        lines.append("Selected categories:")

        for c in ALL_CATEGORIES:
            if c in cats:
                lines.append(f"  * {CATEGORY_LABELS.get(c, c)}")

        lines.append("")

        if report.auto_reused_file_ids:
            lines.append(
                f"""File ID rules auto-reused (patterns identical): {', '.join(report.auto_reused_file_ids)}"""
            )

        if report.auto_reused_labels:
            lines.append(
                f"""Groups auto-reused: {', '.join(report.auto_reused_labels)}"""
            )

        if report.auto_reused_locks:
            lines.append(
                f"""Locks auto-reused: {', '.join(report.auto_reused_locks)}"""
            )

        if report.auto_reused_build_sets:
            lines.append(
                f"""Build sets auto-reused (scripts identical): {', '.join(report.auto_reused_build_sets)}"""
            )

        if report.auto_reused_test_sets:
            lines.append(
                f"""Test sets auto-reused (scripts identical): {', '.join(report.auto_reused_test_sets)}"""
            )

        fid_decisions = [c for c in report.file_id_conflicts if not c.fields_equal]

        if fid_decisions:
            lines.append("File ID conflicts:")

            for c in fid_decisions:
                lines.append(
                    f"  * {c.incoming_id} -> {c.decision}"
                    + (
                        f" '{c.rename_to}'"
                        if c.decision == FILE_ID_DECISION_RENAME else ""
                    )
                )

        # label log line uses the three button labels
        if report.label_conflicts:
            lines.append("Group conflicts:")

            for c in report.label_conflicts:
                if c.decision in (
                    LABEL_DECISION_REUSE,
                    LABEL_DECISION_KEEP_SOURCE,
                ):
                    label = "merge as existing"

                elif c.decision == LABEL_DECISION_KEEP_INCOMING:
                    label = "merge as incoming"

                elif c.decision == LABEL_DECISION_RENAME:
                    label = "add as new"

                else:
                    label = c.decision

                lines.append(f"  * {c.incoming_name} -> {label}")

        if report.lock_conflicts:
            lines.append("Lock conflicts:")

            for c in report.lock_conflicts:
                lines.append(
                    f"  * {c.incoming_name} -> {c.decision}"
                    + (
                        f" '{c.rename_to}'"
                        if c.decision == LOCK_DECISION_RENAME else ""
                    )
                )

        bs_decisions = [
            c for c in report.build_set_conflicts
            if not _archive.set_fully_equal(c)
        ]

        if bs_decisions:
            lines.append("Build set conflicts:")

            for c in bs_decisions:
                lines.append(
                    f"  * {c.incoming_name} -> {c.decision}"
                    + (
                        f" '{c.rename_to}'"
                        if c.decision == SET_DECISION_RENAME else ""
                    )
                )

        ts_decisions = [
            c for c in report.test_set_conflicts
            if not _archive.set_fully_equal(c)
        ]

        if ts_decisions:
            lines.append("Test set conflicts:")

            for c in ts_decisions:
                lines.append(
                    f"  * {c.incoming_name} -> {c.decision}"
                    + (
                        f" '{c.rename_to}'"
                        if c.decision == SET_DECISION_RENAME else ""
                    )
                )

        if report.node_conflicts:
            lines.append("Node conflicts:")

            for c in report.node_conflicts:
                lines.append(
                    f"  * {c.incoming_name} -> {c.decision}"
                    + (
                        f" '{c.rename_to}'"
                        if c.decision == NODE_DECISION_SEPARATE else ""
                    )
                )

        if report.global_overlap and report.global_overlap.overlapping:
            n = len(report.global_overlap.overlapping)
            decision = report.global_overlap.decision

            lines.append(
                f"""Global resources: {n} overlapping file(s) -> {decision}"""
            )

        if report.shared_overlap and report.shared_overlap.overlapping:
            n = len(report.shared_overlap.overlapping)
            decision = report.shared_overlap.decision

            lines.append(
                f"""Shared files: {n} overlapping file(s) -> {decision}"""
            )

        if report.script_wrap_conflicts:
            lines.append("Script wrap conflicts:")

            for c in report.script_wrap_conflicts:
                lines.append(f"  * {c.kind}/{c.interpreter} -> {c.decision}")

        if report.env_vars_conflict is not None:
            ev = report.env_vars_conflict
            lines.append(
                f"""Env vars: {ev.decision} ({len(ev.new_entries)} new, {len(ev.collisions)} collision(s))"""
            )

        if report.path_append_conflict is not None:
            pa = report.path_append_conflict
            lines.append(
                f"""PATH entries: {pa.decision} ({len(pa.new_entries)} new)"""
            )

        # comment dedup preview - apply_import re-runs the check
        if report.comments_to_merge_count:
            lines.append(
                f"""Comments: {report.comments_to_merge_count} will be merged with existing similar-position notes"""
            )

        if not lines or lines == ["Selected categories:"]:
            lines.append("Nothing to do.")

        return "\n".join(lines)

    def _on_confirm(self) -> None:
        try:
            res = _run_with_progress(
                self,
                "Importing project",
                lambda rep: _archive.apply_import(
                    self.project,
                    self.info,
                    self._cats,
                    self._report,
                    reporter=rep,
                ),
            )
        except Exception as e:
            QW.QMessageBox.critical(self, "Import failed", str(e))
            return

        self.result_obj = res

        self.accept()


@dataclass
class ImportSession:
    """
    return value of run_import_into_current - result + inputs for replay
    """
    result: ApplyResult
    info: ArchiveInfo
    cats: set[str]
    report: ConflictReport


def run_import_into_current(
    project: Project,
    parent: QW.QWidget | None = None,
) -> ImportSession | None:
    """
    pick an archive, walk the dialog, return an ImportSession or None
    """
    src, _ = QW.QFileDialog.getOpenFileName(
        parent,
        "Import into current project",
        "",
        ARCHIVE_FILTER,
    )

    if not src:
        return None

    src_path = Path(src)

    try:
        info = _archive.inspect_archive(src_path)
    except ValueError as e:
        QW.QMessageBox.critical(parent, "Invalid archive", str(e))
        return None

    dlg = ImportIntoCurrentDialog(project, info, parent)

    if dlg.exec() != QW.QDialog.Accepted:
        return None

    res = dlg.result_obj

    if res is None:
        return None

    return ImportSession(
        result=res,
        info=info,
        cats=set(dlg._cats),
        report=dlg._report,
    )
