from __future__ import annotations

import codecs
from pathlib import Path

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QSize

from ..core.model import Project, Interpreter
from ..widgets.code_editor import CompletingCodeEdit
from ..widgets.icons import app_icon as _icon
from .. import theme as _T


# tint colour role for both the tree subclass and the existing list rendering
_TINT_ROLE = Qt.UserRole + 1

# per-row roles for stashing a CommandSet id + kind on lock-list children
_SET_ID_ROLE   = Qt.UserRole + 3
_SET_KIND_ROLE = Qt.UserRole + 4


class _TintTreeWidget(QW.QTreeWidget):
    """
    QTreeWidget that fills the FULL row with a tint when an item carries a QColor on _TINT_ROLE.
    drawRow paints unclipped (QStyledItemDelegate is clipped to the cell rect, would leave a gap).
    hover/selected styling is inline rather than QSS so the expand-arrow gutter also picks up the band
    """

    def __init__(self, parent: QW.QWidget | None = None):
        super().__init__(parent)

        # disable global per-cell hover/selection bg, would conflict with the full-row tint we draw
        self.setStyleSheet(
            "QTreeWidget::item:hover { background: transparent; }"
            "QTreeWidget::item:selected { background: transparent; color: white; }"
            "QTreeWidget::item:selected:active { background: transparent; }"
        )

    def drawRow(
        self,
        painter: QG.QPainter,
        option: "QW.QStyleOptionViewItem",
        index: "QC.QModelIndex",
    ) -> None:
        idx0 = index.sibling(index.row(), 0)
        src = idx0 if idx0.parent() == index.parent() else index

        tint = src.data(_TINT_ROLE)
        if isinstance(tint, QG.QColor) and tint.isValid():
            painted = QG.QColor(tint)
            # lighten on hover/selected so the row reads as interactive without breaking the tint
            if option.state & QW.QStyle.State_Selected:
                painted.setAlpha(min(255, painted.alpha() + 80))
            elif option.state & QW.QStyle.State_MouseOver:
                painted.setAlpha(min(255, painted.alpha() + 40))
            painter.save()
            painter.fillRect(option.rect, painted)
            painter.restore()

        super().drawRow(painter, option, index)


class _TintRowDelegate(QW.QStyledItemDelegate):
    # back-compat alias - existing code reads TINT_ROLE off this class to stamp items
    TINT_ROLE = _TINT_ROLE


def _wrap_label(text: str) -> QW.QLabel:
    lab = QW.QLabel(text)
    lab.setWordWrap(True)
    lab.setMinimumWidth(0)
    return lab


def _swatch_icon(color_hex: str, size: int = 14) -> QG.QIcon:
    pm = QG.QPixmap(size, size)
    pm.fill(QG.QColor(color_hex))
    return QG.QIcon(pm)


def is_valid_path_append(p: str) -> bool:
    """
    true iff p points at a real directory the runner can pass to the spawned shell.
    module-level so the runner and the project-open warning popup can reuse the same check
    """
    if not p:
        return False
    try:
        return Path(p).is_dir()
    except OSError:
        return False


def count_broken_path_appends(project: Project) -> int:
    return sum(
        1 for p in (getattr(project, "path_append", []) or [])
        if not is_valid_path_append((p or "").strip())
    )


class ProjectSettingsDialog(QW.QDialog):
    # tab labels used as identifiers for initial_tab, kept in sync with addTab() calls below
    TAB_RUN_ENV = "Run environment"

    def __init__(
        self,
        project: Project,
        parent: QW.QWidget | None = None,
        *,
        initial_tab: str | None = None,
    ):
        super().__init__(parent)

        self.project = project

        self.setWindowTitle("Project settings")
        self.setWindowIcon(_icon("settings"))
        self.resize(720, 580)

        # drop the implicit minimum size so word-wrapped labels can shrink horizontally
        self.setMinimumSize(420, 360)

        v = QW.QVBoxLayout(self)

        tabs = QW.QTabWidget()
        v.addWidget(tabs, 1)

        tabs.addTab(self._build_files_tab(),       _icon("files"),       "Files")
        tabs.addTab(self._build_paths_tab(),       _icon("paths"),       "Paths")
        tabs.addTab(self._build_env_tab(),         _icon("env"),         "Run environment")
        tabs.addTab(self._build_scripts_tab(),     _icon("script"),      "Scripts")
        tabs.addTab(self._build_concurrency_tab(), _icon("concurrency"), "Concurrency")
        tabs.addTab(self._build_locks_tab(),       _icon("locks"),       "Locks")
        tabs.addTab(self._build_history_tab(),     _icon("history"),     "History")
        tabs.addTab(self._build_editor_tab(),      _icon("editor"),      "Editor")

        if initial_tab:
            for i in range(tabs.count()):
                if tabs.tabText(i) == initial_tab:
                    tabs.setCurrentIndex(i)
                    break

        # ---- bottom buttons ----

        bottom = QW.QHBoxLayout()
        bottom.addStretch()

        b_save = QW.QPushButton("Save && close")
        b_save.setDefault(True)
        b_save.clicked.connect(self._on_save)

        b_cancel = QW.QPushButton("Cancel")
        b_cancel.clicked.connect(self.reject)
        _T.style_cancel_button(b_cancel)

        bottom.addWidget(b_save)
        bottom.addWidget(b_cancel)
        v.addLayout(bottom)

        self._refresh()

    # ---- tab builders ----

    def _build_files_tab(self) -> QW.QWidget:
        w = QW.QWidget()
        l = QW.QVBoxLayout(w)

        l.addWidget(_wrap_label(
            "Glob patterns of files to ignore in the per-node Files & ID "
            "matches view, and skip during File ID resolution.\n"
            "Examples:  .htkgraph_run.sh   *.bak   .DS_Store"
        ))

        self._ignore_list = QW.QListWidget()
        self._ignore_list.setSelectionMode(QW.QAbstractItemView.ExtendedSelection)
        l.addWidget(self._ignore_list, 1)

        row = QW.QHBoxLayout()

        b_add = QW.QPushButton("Add pattern...")
        b_add.clicked.connect(self._on_add_pattern)

        b_rm = QW.QPushButton("Remove selected")
        b_rm.clicked.connect(self._on_remove_patterns)

        b_reset = QW.QPushButton("Reset to defaults")
        b_reset.clicked.connect(self._on_reset_patterns)

        row.addWidget(b_add)
        row.addWidget(b_rm)
        row.addWidget(b_reset)
        row.addStretch()
        l.addLayout(row)

        return w

    def _build_locks_tab(self) -> QW.QWidget:
        LIST_ROW_H = 30
        self._LIST_ROW_H = LIST_ROW_H

        w = QW.QWidget()
        l = QW.QVBoxLayout(w)

        info = QW.QLabel(
            "Exclusion locks gate which Build / Test sets can run at the "
            "same time. Each set can declare a lock by name (in the "
            "Build sets / Test sets editor); while a node holding lock "
            "L is running, no other node whose set declares lock L can "
            "start. Builds and tests share the same lock pool - useful "
            "for serialising sets that share a tool that can't be "
            "multithreaded."
        )
        info.setWordWrap(True)
        info.setMinimumWidth(0)
        l.addWidget(info)

        # expandable tree: top-level rows = locks, child rows = sets using each lock with kind suffix
        self._locks_list = QW.QTreeWidget()
        self._locks_list.setHeaderHidden(True)
        self._locks_list.setRootIsDecorated(True)
        self._locks_list.setSelectionMode(QW.QAbstractItemView.SingleSelection)

        # top-level: rename. child rows: open the right editor focused on that set
        self._locks_list.itemDoubleClicked.connect(self._on_locks_list_double_clicked)
        l.addWidget(self._locks_list, 1)

        row = QW.QHBoxLayout()

        b_add = QW.QPushButton("Add lock...")
        b_add.clicked.connect(self._on_add_lock)

        b_rename = QW.QPushButton("Rename...")
        b_rename.clicked.connect(self._on_rename_lock)

        b_rm = QW.QPushButton("Delete")
        b_rm.clicked.connect(self._on_delete_lock)

        row.addWidget(b_add)
        row.addWidget(b_rename)
        row.addWidget(b_rm)
        row.addStretch()
        l.addLayout(row)

        return w

    def _refresh_locks_list(self) -> None:
        cur = self._locks_list.currentItem()
        prev = cur.data(0, Qt.UserRole) if cur is not None else None

        prev_expanded: set[str] = set()
        for i in range(self._locks_list.topLevelItemCount()):
            top = self._locks_list.topLevelItem(i)
            if top.isExpanded():
                key = top.data(0, Qt.UserRole)
                if key:
                    prev_expanded.add(key)

        self._locks_list.clear()

        # build name -> list of (set_id, label, kind) so child rows can route to the right tab
        usage: dict[str, list[tuple[str, str, str]]] = {}
        for cs in self.project.command_sets.values():
            lk = (getattr(cs, "lock", "") or "").strip()
            if lk:
                usage.setdefault(lk, []).append((cs.id, cs.name, "command"))
        for cs in self.project.test_sets.values():
            lk = (getattr(cs, "lock", "") or "").strip()
            if lk:
                usage.setdefault(lk, []).append((cs.id, cs.name, "test"))

        for name in self.project.locks:
            users = sorted(usage.get(name, []), key=lambda t: (t[2], t[1].lower()))
            count = len(users)
            text = f"{name}    ({count} set{'s' if count != 1 else ''})"

            it = QW.QTreeWidgetItem([text])
            it.setData(0, Qt.UserRole, name)
            it.setSizeHint(0, QSize(0, self._LIST_ROW_H))

            for set_id, set_name, kind in users:
                kind_label = "build set" if kind == "command" else "test set"
                child = QW.QTreeWidgetItem([f"{set_name} ({kind_label})"])
                child.setSizeHint(0, QSize(0, self._LIST_ROW_H))

                # stash id + kind so double-click routes into the right CommandSetsDialog tab
                child.setData(0, _SET_ID_ROLE, set_id)
                child.setData(0, _SET_KIND_ROLE, kind)
                it.addChild(child)

            self._locks_list.addTopLevelItem(it)

            if name in prev_expanded:
                it.setExpanded(True)
            if name == prev:
                self._locks_list.setCurrentItem(it)

    def _selected_lock(self) -> str | None:
        it = self._locks_list.currentItem()
        if it is None:
            return None

        while it.parent() is not None:
            it = it.parent()

        return it.data(0, Qt.UserRole)

    def _on_add_lock(self) -> None:
        name, ok = QW.QInputDialog.getText(self, "Add lock", "Lock name:")

        if not ok or not name.strip():
            return

        try:
            self.project.add_lock(name.strip())
        except ValueError as e:
            QW.QMessageBox.warning(self, "Cannot add lock", str(e))
            return

        self._refresh_locks_list()

    def _on_rename_lock(self) -> None:
        old = self._selected_lock()
        if not old:
            return

        new, ok = QW.QInputDialog.getText(self, "Rename lock", "New name:", text=old)
        if not ok:
            return

        new = new.strip()
        if not new or new == old:
            return

        try:
            self.project.rename_lock(old, new)
        except ValueError as e:
            QW.QMessageBox.warning(self, "Cannot rename", str(e))
            return

        self._refresh_locks_list()

    def _on_delete_lock(self) -> None:
        name = self._selected_lock()
        if not name:
            return

        users = sum(
            1 for cs in (list(self.project.command_sets.values())
                         + list(self.project.test_sets.values()))
            if (getattr(cs, "lock", "") or "") == name
        )

        msg = f"Delete lock '{name}'?"
        if users:
            msg += (
                f"\n\n{users} build / test set(s) reference this lock - "
                "they will be cleared (no lock)."
            )

        if QW.QMessageBox.question(self, "Delete lock", msg) != QW.QMessageBox.Yes:
            return

        self.project.remove_lock(name)
        self._refresh_locks_list()

    def _build_concurrency_tab(self) -> QW.QWidget:
        w = QW.QWidget()
        l = QW.QVBoxLayout(w)

        bbox = QW.QGroupBox("Parallel build limit")
        blay = QW.QFormLayout(bbox)
        blay.addRow(_wrap_label(
            "Maximum number of build processes that may run at the same "
            "time. Single-node Run, Run-with-parents and multi-select Run "
            "all share this cap. 1 reproduces the old single-process behaviour."
        ))
        self._build_limit_spin = QW.QSpinBox()
        self._build_limit_spin.setRange(1, 64)
        blay.addRow("Builds in parallel:", self._build_limit_spin)
        l.addWidget(bbox)

        tbox = QW.QGroupBox("Parallel test limit")
        tlay = QW.QFormLayout(tbox)
        tlay.addRow(_wrap_label(
            "Maximum number of test phases that can run at the same time. "
            "Tests are typically heavy, so the default is 1."
        ))
        self._test_limit_spin = QW.QSpinBox()
        self._test_limit_spin.setRange(1, 64)
        tlay.addRow("Tests in parallel:", self._test_limit_spin)
        l.addWidget(tbox)

        l.addStretch(1)
        return w

    def _build_paths_tab(self) -> QW.QWidget:
        w = QW.QWidget()
        form = QW.QFormLayout(w)

        # ---- global dir ----

        gbox = QW.QGroupBox("Global resources directory")
        glay = QW.QVBoxLayout(gbox)
        glay.addWidget(_wrap_label(
            "Folder treated as the project's _global pool. Leave blank to "
            "use the default <project>/_global. Absolute or project-relative."
        ))

        grow = QW.QHBoxLayout()

        self._global_edit = QW.QLineEdit()
        self._global_edit.setPlaceholderText(f"(default: {self.project.GLOBAL_DIR_NAME})")

        b_pick_g = QW.QPushButton("Browse...")
        b_pick_g.clicked.connect(lambda: self._pick_dir_into(self._global_edit))

        b_clear_g = QW.QPushButton("Use default")
        b_clear_g.clicked.connect(lambda: self._global_edit.clear())

        grow.addWidget(self._global_edit, 1)
        grow.addWidget(b_pick_g)
        grow.addWidget(b_clear_g)
        glay.addLayout(grow)
        form.addRow(gbox)

        # ---- shared dir ----

        sbox = QW.QGroupBox("Shared scratch directory")
        slay = QW.QVBoxLayout(sbox)
        slay.addWidget(_wrap_label(
            "Folder exposed to scripts as {SHARED_DIR}. Leave blank for "
            "the default <project>/_shared. Absolute or project-relative."
        ))

        srow = QW.QHBoxLayout()

        self._shared_edit = QW.QLineEdit()
        self._shared_edit.setPlaceholderText(f"(default: {self.project.SHARED_DIR_NAME})")

        b_pick_s = QW.QPushButton("Browse...")
        b_pick_s.clicked.connect(lambda: self._pick_dir_into(self._shared_edit))

        b_clear_s = QW.QPushButton("Use default")
        b_clear_s.clicked.connect(lambda: self._shared_edit.clear())

        srow.addWidget(self._shared_edit, 1)
        srow.addWidget(b_pick_s)
        srow.addWidget(b_clear_s)
        slay.addLayout(srow)
        form.addRow(sbox)

        return w

    def _build_env_tab(self) -> QW.QWidget:
        # curated list covers auto + BOM-bearing UTF variants + the codepages most likely on Windows/Lithuanian
        OUTPUT_ENCODING_CHOICES = [
            ("(auto-detect)", ""),
            ("UTF-8", "utf-8"),
            ("UTF-8 with BOM", "utf-8-sig"),
            ("UTF-16 LE", "utf-16-le"),
            ("UTF-16 BE", "utf-16-be"),
            ("UTF-16 (BOM-driven)", "utf-16"),
            ("Windows-1252 (Western)", "cp1252"),
            ("Windows-1257 (Baltic)", "cp1257"),
            ("CP437 (OEM US)", "cp437"),
            ("CP850 (OEM Western)", "cp850"),
            ("Latin-1", "latin-1"),
        ]

        w = QW.QWidget()
        l = QW.QVBoxLayout(w)

        # ---- output encoding override ----

        ebox_enc = QW.QGroupBox("Console output encoding")
        elay_enc = QW.QVBoxLayout(ebox_enc)

        elab_enc = QW.QLabel(
            "How stdout/stderr from running nodes is decoded. Auto-detect "
            "handles BOM-bearing UTF-8/UTF-16 and most plain UTF-8. Force "
            "an encoding if a tool emits BOM-less UTF-16 (e.g. some "
            "versions of Praat) or a non-Unicode codepage."
        )
        elab_enc.setWordWrap(True)
        elay_enc.addWidget(elab_enc)

        self._encoding_combo = QW.QComboBox()
        self._encoding_combo.setEditable(True)
        for label, value in OUTPUT_ENCODING_CHOICES:
            self._encoding_combo.addItem(label, value)
        elay_enc.addWidget(self._encoding_combo)
        l.addWidget(ebox_enc)

        # ---- PATH appends ----

        pbox = QW.QGroupBox("Append to PATH (one entry per line)")
        play = QW.QVBoxLayout(pbox)
        play.addWidget(_wrap_label(
            "Each entry is a Windows folder appended to PATH before the "
            "script runs. WSL bash scripts get the converted "
            "/mnt/<drive>/... form automatically; Windows cmd scripts use "
            "the path as-is. Entries that no longer point at a real "
            "folder are kept here for safekeeping but skipped at run "
            "time - they're flagged amber with a warning icon and can "
            "be repointed via Fix selected path."
        ))

        self._path_list = QW.QListWidget()
        self._path_list.setSelectionMode(QW.QAbstractItemView.ExtendedSelection)

        # selection drives the Fix button's enabled state, only invalid rows can be repointed
        self._path_list.itemSelectionChanged.connect(self._refresh_fix_path_button)
        play.addWidget(self._path_list, 1)

        prow = QW.QHBoxLayout()

        b_add_p = QW.QPushButton("Add...")
        b_add_p.clicked.connect(self._on_add_path)

        b_rm_p = QW.QPushButton("Remove selected")
        b_rm_p.clicked.connect(self._on_remove_paths)

        self._b_fix_p = QW.QPushButton("Fix selected path...")
        self._b_fix_p.setToolTip(
            "Pick a replacement folder for any selected entry that "
            "no longer points at a valid Windows directory."
        )
        self._b_fix_p.clicked.connect(self._on_fix_paths)
        self._b_fix_p.setEnabled(False)

        prow.addWidget(b_add_p)
        prow.addWidget(b_rm_p)
        prow.addWidget(self._b_fix_p)
        prow.addStretch()
        play.addLayout(prow)
        l.addWidget(pbox, 1)

        # ---- env vars ----

        ebox = QW.QGroupBox("Environment variables")
        elay = QW.QVBoxLayout(ebox)
        elay.addWidget(_wrap_label(
            "Exported in the WSL shell before the script body runs."
        ))

        self._env_table = QW.QTableWidget(0, 2)
        self._env_table.setHorizontalHeaderLabels(["Name", "Value"])
        self._env_table.horizontalHeader().setSectionResizeMode(0, QW.QHeaderView.ResizeToContents)
        self._env_table.horizontalHeader().setSectionResizeMode(1, QW.QHeaderView.Stretch)
        self._env_table.verticalHeader().setVisible(False)
        elay.addWidget(self._env_table, 1)

        erow = QW.QHBoxLayout()

        b_add_e = QW.QPushButton("Add row")
        b_add_e.clicked.connect(self._on_add_env_row)

        b_rm_e = QW.QPushButton("Remove selected")
        b_rm_e.clicked.connect(self._on_remove_env_rows)

        erow.addWidget(b_add_e)
        erow.addWidget(b_rm_e)
        erow.addStretch()
        elay.addLayout(erow)
        l.addWidget(ebox, 1)

        return w

    def _build_scripts_tab(self) -> QW.QWidget:
        """
        project-wide script prefix/suffix per interpreter.
        sets and script nodes opt in/out individually, empty fields here mean "no global wrap"
        """
        w = QW.QWidget()
        outer = QW.QVBoxLayout(w)
        outer.addWidget(_wrap_label(
            "Project-wide preamble and trailer applied to every "
            "command set / script (per interpreter). Sets and "
            "script nodes can opt out individually. Useful for "
            "boilerplate like 'set -euo pipefail' that you'd "
            "otherwise repeat at the top of every script."
        ))

        def _make_code_edit(interpreter: str, placeholder: str) -> CompletingCodeEdit:
            ed = CompletingCodeEdit()
            ed.set_interpreter(interpreter)
            ed.set_known_ids(list(self.project.file_ids.keys()))
            ed.setPlaceholderText(placeholder)
            ed.setMaximumHeight(140)
            return ed

        # ---- bash group ----

        bbox = QW.QGroupBox("WSL bash")
        bform = QW.QFormLayout(bbox)

        self._bash_prefix = _make_code_edit(Interpreter.WSL_BASH, "# e.g. set -euo pipefail")
        bform.addRow("Prefix:", self._bash_prefix)

        self._bash_suffix = _make_code_edit(Interpreter.WSL_BASH, '# e.g. echo "done at $(date)"')
        bform.addRow("Suffix:", self._bash_suffix)
        outer.addWidget(bbox)

        # ---- cmd group ----

        cbox = QW.QGroupBox("Windows cmd")
        cform = QW.QFormLayout(cbox)

        self._cmd_prefix = _make_code_edit(
            Interpreter.WINDOWS_CMD, "@echo off\nsetlocal enableextensions"
        )
        cform.addRow("Prefix:", self._cmd_prefix)

        self._cmd_suffix = _make_code_edit(Interpreter.WINDOWS_CMD, "endlocal")
        cform.addRow("Suffix:", self._cmd_suffix)
        outer.addWidget(cbox)

        outer.addStretch()
        return w

    def _build_editor_tab(self) -> QW.QWidget:
        w = QW.QWidget()
        l = QW.QVBoxLayout(w)

        # ---- external editor ----

        ebox = QW.QGroupBox("External editor")
        elay = QW.QVBoxLayout(ebox)
        elay.addWidget(_wrap_label(
            "Command launched when a file is too large to preview inline, "
            "or when you click 'Open in external editor' from a preview.\n"
            "Examples:  notepad   code   \"C:/Program Files/Notepad++/notepad++.exe\"\n"
            "Leave blank to use the OS default association."
        ))

        row = QW.QHBoxLayout()

        self._editor_edit = QW.QLineEdit()
        self._editor_edit.setPlaceholderText("(blank - use OS default; e.g. notepad / code)")

        b_pick = QW.QPushButton("Browse...")
        b_pick.clicked.connect(self._pick_editor)

        b_clear = QW.QPushButton("Use default")
        b_clear.clicked.connect(lambda: self._editor_edit.clear())

        row.addWidget(self._editor_edit, 1)
        row.addWidget(b_pick)
        row.addWidget(b_clear)
        elay.addLayout(row)
        l.addWidget(ebox)

        # ---- preview size limit ----

        sbox = QW.QGroupBox("Inline preview size limit")
        slay = QW.QFormLayout(sbox)
        slay.addRow(_wrap_label(
            "Files at or below this many KB get an inline preview when "
            "double-clicked in the Files / Generated panes. Larger files "
            "prompt to open in the external editor."
        ))

        self._preview_limit_spin = QW.QSpinBox()
        # 0 to 1 GB
        self._preview_limit_spin.setRange(0, 1024 * 1024)
        self._preview_limit_spin.setSingleStep(64)
        self._preview_limit_spin.setSuffix(" KB")
        slay.addRow("Preview limit:", self._preview_limit_spin)
        l.addWidget(sbox)

        l.addStretch(1)
        return w

    def _pick_editor(self) -> None:
        f, _ = QW.QFileDialog.getOpenFileName(
            self,
            "Choose external editor",
            "",
            "Executables (*.exe);;All files (*.*)",
        )

        if f:
            # quote paths with spaces so they round-trip through shlex
            self._editor_edit.setText(f'"{f}"' if " " in f else f)

    def _build_history_tab(self) -> QW.QWidget:
        w = QW.QWidget()
        l = QW.QVBoxLayout(w)

        gbox = QW.QGroupBox("Graph edit history (Undo / Redo depth)")
        glay = QW.QFormLayout(gbox)
        glay.addRow(_wrap_label(
            "How many graph-edit operations the Undo stack remembers. "
            "Older edits drop off the end. Restored time-machine "
            "revisions clear this stack."
        ))
        self._edit_depth_spin = QW.QSpinBox()
        self._edit_depth_spin.setRange(1, Project.MAX_EDIT_HISTORY_DEPTH)
        self._edit_depth_spin.setSingleStep(5)
        glay.addRow("Edit history depth:", self._edit_depth_spin)
        l.addWidget(gbox)

        rbox = QW.QGroupBox("Run history (Time machine revisions per node)")
        rlay = QW.QFormLayout(rbox)
        rlay.addRow(_wrap_label(
            "Successful and failed runs are snapshotted under each node's "
            "folder so you can roll back if a later result is worse. Set "
            "to 0 to disable."
        ))
        self._run_depth_spin = QW.QSpinBox()
        self._run_depth_spin.setRange(0, Project.MAX_RUN_HISTORY_DEPTH)
        rlay.addRow("Run history depth:", self._run_depth_spin)
        l.addWidget(rbox)

        l.addStretch(1)
        return w

    # ---- refresh ----

    def _refresh(self) -> None:
        # ---- files tab ----
        self._ignore_list.clear()
        for pat in self.project.ignore_patterns:
            self._ignore_list.addItem(pat)

        # ---- locks tab ----
        self._refresh_locks_list()

        # ---- paths tab ----
        self._global_edit.setText(self.project.global_dir_override or "")
        self._shared_edit.setText(self.project.shared_dir_override or "")

        # ---- env tab paths ----

        # keep every saved entry visible: valid rows render normally, invalid ones get an amber tint + warning
        self._path_list.clear()
        for p in self.project.path_append:
            t = (p or "").strip()
            if not t:
                continue
            self._path_list.addItem(self._make_path_item(t))
        self._refresh_fix_path_button()

        # ---- env tab vars ----
        self._env_table.setRowCount(0)
        for k, v in self.project.env_vars.items():
            self._add_env_row(k, v)

        # ---- output encoding ----
        cur = self.project.output_encoding or ""
        idx = self._encoding_combo.findData(cur)
        if idx >= 0:
            self._encoding_combo.setCurrentIndex(idx)
        else:
            # user typed a custom codec earlier, show it as the edit text
            self._encoding_combo.setEditText(cur)

        # ---- scripts tab ----
        self._bash_prefix.setPlainText(
            self.project.script_prefix.get(Interpreter.WSL_BASH, "") or ""
        )
        self._bash_suffix.setPlainText(
            self.project.script_suffix.get(Interpreter.WSL_BASH, "") or ""
        )
        self._cmd_prefix.setPlainText(
            self.project.script_prefix.get(Interpreter.WINDOWS_CMD, "") or ""
        )
        self._cmd_suffix.setPlainText(
            self.project.script_suffix.get(Interpreter.WINDOWS_CMD, "") or ""
        )

        # ---- history tab ----
        self._edit_depth_spin.setValue(int(self.project.edit_history_depth))
        self._run_depth_spin.setValue(int(self.project.run_history_depth))

        # ---- concurrency tab ----
        self._build_limit_spin.setValue(int(self.project.parallel_build_limit))
        self._test_limit_spin.setValue(int(self.project.parallel_test_limit))

        # ---- editor tab ----
        self._editor_edit.setText(self.project.external_editor or "")
        # stored as bytes, show in KB to match the spinbox
        self._preview_limit_spin.setValue(max(0, int(self.project.preview_size_limit) // 1024))

    def _resolve_main_window(self) -> QW.QWidget | None:
        # self.window() on a top-level QDialog returns the dialog itself, walk explicit parent chain
        w = self.parent()
        while w is not None:
            if w.parent() is None:
                return w
            w = w.parent()
        return None

    def _on_locks_list_double_clicked(self, item: QW.QTreeWidgetItem, _col: int = 0) -> None:
        if item is None:
            return

        set_id = item.data(0, _SET_ID_ROLE)
        kind = item.data(0, _SET_KIND_ROLE)

        if not set_id:
            self._on_rename_lock()
            return

        # close first so the editor isn't stacked under the settings dialog
        main = self._resolve_main_window()
        self.reject()

        try:
            from .command_sets_dialog import CommandSetsDialog
            dlg = CommandSetsDialog(
                self.project,
                main,
                kind=kind or "command",
                select_id=set_id,
            )
            dlg.exec()
        except Exception:
            pass

    # ---- helpers ----

    def _pick_dir_into(self, line_edit: QW.QLineEdit) -> None:
        d = QW.QFileDialog.getExistingDirectory(
            self,
            "Choose folder",
            line_edit.text() or str(self.project.root),
        )
        if not d:
            return

        try:
            rel = Path(d).resolve().relative_to(self.project.root.resolve())
            line_edit.setText(str(rel))
        except ValueError:
            line_edit.setText(d)

    def _add_env_row(self, name: str = "", value: str = "") -> None:
        row = self._env_table.rowCount()
        self._env_table.insertRow(row)
        self._env_table.setItem(row, 0, QW.QTableWidgetItem(name))
        self._env_table.setItem(row, 1, QW.QTableWidgetItem(value))

    # ---- ignore patterns ----

    def _on_add_pattern(self) -> None:
        text, ok = QW.QInputDialog.getText(
            self,
            "Add ignore pattern",
            "Glob pattern (e.g. *.tmp):",
        )
        if ok and text.strip():
            self._ignore_list.addItem(text.strip())

    def _on_remove_patterns(self) -> None:
        for it in self._ignore_list.selectedItems():
            self._ignore_list.takeItem(self._ignore_list.row(it))

    def _on_reset_patterns(self) -> None:
        self._ignore_list.clear()
        for pat in Project.DEFAULT_IGNORE_PATTERNS:
            self._ignore_list.addItem(pat)

    # ---- PATH list helpers ----

    def _make_path_item(self, text: str) -> QW.QListWidgetItem:
        item = QW.QListWidgetItem(text)
        valid = is_valid_path_append(text)
        item.setData(Qt.UserRole, bool(valid))

        if not valid:
            warn_color = QG.QColor(_T.ACCENT_HOVER)
            item.setForeground(warn_color)

            # standard OS warning glyph, recognisable across platforms, falls back to no icon gracefully
            style = self.style()
            icon = style.standardIcon(QW.QStyle.SP_MessageBoxWarning)
            if not icon.isNull():
                item.setIcon(icon)

            item.setToolTip(
                f"This folder is missing or unreadable:\n{text}\n\n"
                f"It's kept here so you don't lose the entry, but the "
                f"runner skips it. Use Fix selected path... to repoint."
            )
        else:
            item.setToolTip(text)

        return item

    def _path_item_is_invalid(self, item: QW.QListWidgetItem) -> bool:
        cached = item.data(Qt.UserRole)
        if isinstance(cached, bool):
            return not cached
        return not is_valid_path_append(item.text().strip())

    def _refresh_fix_path_button(self) -> None:
        if not hasattr(self, "_b_fix_p"):
            return

        any_broken = any(
            self._path_item_is_invalid(it)
            for it in self._path_list.selectedItems()
        )
        self._b_fix_p.setEnabled(any_broken)

    def _on_fix_paths(self) -> None:
        rows = [
            it for it in self._path_list.selectedItems()
            if self._path_item_is_invalid(it)
        ]
        if not rows:
            return

        for item in rows:
            old_text = item.text()
            chosen = QW.QFileDialog.getExistingDirectory(
                self,
                f"Fix PATH entry - pick replacement for {old_text}",
                "",
                QW.QFileDialog.DontResolveSymlinks,
            )
            if not chosen:
                # user cancelled this row, move on to the next invalid one
                continue

            norm = str(Path(chosen))
            if not Path(norm).is_dir():
                QW.QMessageBox.warning(
                    self,
                    "Invalid path",
                    f"'{norm}' is not a valid Windows folder.",
                )
                continue

            # refuse to introduce a duplicate of an existing valid entry
            if any(
                self._path_list.item(i).text() == norm
                for i in range(self._path_list.count())
                if self._path_list.item(i) is not item
            ):
                QW.QMessageBox.information(
                    self,
                    "Already on PATH",
                    f"'{norm}' is already in the list.",
                )
                continue

            # reuse _make_path_item by replacing the row in place
            row = self._path_list.row(item)
            self._path_list.takeItem(row)
            self._path_list.insertItem(row, self._make_path_item(norm))

        self._refresh_fix_path_button()

    def _on_add_path(self) -> None:
        # drop ShowDirsOnly so files render alongside folders for context
        chosen = QW.QFileDialog.getExistingDirectory(
            self,
            "Append to PATH - pick folder",
            "",
            QW.QFileDialog.DontResolveSymlinks,
        )
        if not chosen:
            return

        # QFileDialog returns forward slashes on Windows, normalise to backslashes for consistency
        norm = str(Path(chosen))
        if not Path(norm).is_dir():
            QW.QMessageBox.warning(
                self,
                "Invalid path",
                f"'{norm}' is not a valid Windows folder.",
            )
            return

        for i in range(self._path_list.count()):
            if self._path_list.item(i).text() == norm:
                return

        self._path_list.addItem(self._make_path_item(norm))

    def _on_remove_paths(self) -> None:
        for it in self._path_list.selectedItems():
            self._path_list.takeItem(self._path_list.row(it))

    def _on_add_env_row(self) -> None:
        self._add_env_row("", "")
        self._env_table.setCurrentCell(self._env_table.rowCount() - 1, 0)
        self._env_table.editItem(self._env_table.item(self._env_table.rowCount() - 1, 0))

    def _on_remove_env_rows(self) -> None:
        rows = sorted(
            {i.row() for i in self._env_table.selectedItems()},
            reverse=True,
        )
        for r in rows:
            self._env_table.removeRow(r)

    # ---- save ----

    def _on_save(self) -> None:
        # ---- ignore patterns ----
        patterns: list[str] = []
        for i in range(self._ignore_list.count()):
            t = self._ignore_list.item(i).text().strip()
            if t:
                patterns.append(t)
        self.project.ignore_patterns = patterns

        # ---- path overrides ----
        g = self._global_edit.text().strip()
        s = self._shared_edit.text().strip()
        self.project.global_dir_override = g or None
        self.project.shared_dir_override = s or None

        # ---- PATH appends ----
        appends: list[str] = []
        for i in range(self._path_list.count()):
            t = self._path_list.item(i).text().strip()
            if t:
                appends.append(t)
        self.project.path_append = appends

        # ---- env vars ----
        env: dict[str, str] = {}
        seen: set[str] = set()
        for r in range(self._env_table.rowCount()):
            name_it = self._env_table.item(r, 0)
            val_it = self._env_table.item(r, 1)
            if name_it is None:
                continue
            name = name_it.text().strip()
            if not name:
                continue
            if name in seen:
                QW.QMessageBox.warning(
                    self,
                    "Duplicate variable",
                    f"Environment variable '{name}' is defined twice.",
                )
                return
            seen.add(name)
            env[name] = val_it.text() if val_it else ""
        self.project.env_vars = env

        # ---- output encoding ----

        # accept either a list-item's data or whatever the user typed, validate early so bad codecs fail fast
        idx = self._encoding_combo.currentIndex()
        if (idx >= 0
                and self._encoding_combo.itemText(idx) == self._encoding_combo.currentText()):
            enc = self._encoding_combo.itemData(idx) or ""
        else:
            enc = self._encoding_combo.currentText().strip()

        if enc:
            try:
                codecs.lookup(enc)
            except LookupError:
                QW.QMessageBox.warning(
                    self,
                    "Unknown encoding",
                    f"'{enc}' is not a recognised codec. Use a Python codec "
                    f"name like 'utf-16-le' or 'cp1257'.",
                )
                return
        self.project.output_encoding = enc or None

        # ---- script prefix / suffix per interpreter ----

        self.project.script_prefix[Interpreter.WSL_BASH] = self._bash_prefix.toPlainText() or ""
        self.project.script_suffix[Interpreter.WSL_BASH] = self._bash_suffix.toPlainText() or ""
        self.project.script_prefix[Interpreter.WINDOWS_CMD] = self._cmd_prefix.toPlainText() or ""
        self.project.script_suffix[Interpreter.WINDOWS_CMD] = self._cmd_suffix.toPlainText() or ""

        # ---- history depths ----
        self.project.edit_history_depth = int(self._edit_depth_spin.value())
        self.project.run_history_depth = int(self._run_depth_spin.value())

        # ---- concurrency limits ----
        self.project.parallel_build_limit = max(1, int(self._build_limit_spin.value()))
        self.project.parallel_test_limit = max(1, int(self._test_limit_spin.value()))

        # ---- editor settings ----
        self.project.external_editor = self._editor_edit.text().strip()
        self.project.preview_size_limit = max(0, int(self._preview_limit_spin.value()) * 1024)

        # make sure the configured global/shared dirs exist
        try:
            self.project.global_dir().mkdir(parents=True, exist_ok=True)
            self.project.shared_dir().mkdir(parents=True, exist_ok=True)
        except OSError as e:
            QW.QMessageBox.warning(self, "Directory error", str(e))
            return

        self.project.save()
        self.accept()
