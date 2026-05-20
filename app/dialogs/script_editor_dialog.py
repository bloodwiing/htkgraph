from __future__ import annotations

from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QTimer
from PySide6 import QtGui as QG

from ..core.model import (
    Project,
    Node,
    BuildState,
    Interpreter,
)
from ..widgets.code_editor import CompletingCodeEdit, make_dir_path_provider
from ..widgets.icons import app_icon as _icon
from .. import theme as _T


class ScriptEditorDialog(QW.QDialog):
    def __init__(self, project: Project, node: Node, parent: QW.QWidget | None = None):
        super().__init__(parent)
        self.project = project
        self.node = node

        self.setWindowTitle(f"Script - {node.name}")
        self.setWindowIcon(_icon("script"))
        self.resize(900, 640)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(10)

        # ---- header form ----

        header = QW.QFormLayout()
        header.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        node_lbl = QW.QLabel(node.name)
        node_lbl.setStyleSheet(f"color: {_T.FG_PRIMARY}; font-weight: 600;")
        header.addRow("Node:", node_lbl)

        self._interp = QW.QComboBox()
        self._interp.addItem("WSL bash", Interpreter.WSL_BASH)
        self._interp.addItem("Windows cmd", Interpreter.WINDOWS_CMD)

        idx = self._interp.findData(node.script_interpreter or Interpreter.WSL_BASH)
        self._interp.setCurrentIndex(idx if idx >= 0 else 0)
        self._interp.currentIndexChanged.connect(self._on_interp_changed)
        header.addRow("Interpreter:", self._interp)

        self._lock_combo = QW.QComboBox()
        self._lock_combo.setToolTip(
            "Serialise this script against any other set / script "
            "carrying the same lock - only one holder runs at a "
            "time. Manage lock names in Project Settings -> Locks."
        )
        self._lock_combo.addItem("(no lock)", "")
        for lk in self.project.locks:
            self._lock_combo.addItem(lk, lk)

        current_lock = (getattr(node, "script_lock", "") or "")
        lock_idx = self._lock_combo.findData(current_lock)
        if lock_idx < 0 and current_lock:
            # stale ref, surface it anyway so the user can see what the node holds
            self._lock_combo.addItem(current_lock, current_lock)
            lock_idx = self._lock_combo.findData(current_lock)

        self._lock_combo.setCurrentIndex(max(0, lock_idx))
        self._lock_combo.currentIndexChanged.connect(self._on_lock_changed)
        header.addRow("Lock:", self._lock_combo)

        # ---- globals opt-in row ----

        wrap_row = QW.QHBoxLayout()
        wrap_row.setContentsMargins(0, 0, 0, 0)

        self._use_prefix_cb = QW.QCheckBox("Use global prefix")
        self._use_prefix_cb.setToolTip(
            "Prepend the project-wide script prefix for this node's "
            "interpreter (Project Settings -> Scripts) when running."
        )
        self._use_prefix_cb.setChecked(bool(getattr(node, "use_global_prefix", True)))
        self._use_prefix_cb.toggled.connect(self._on_use_global_changed)

        self._use_suffix_cb = QW.QCheckBox("Use global suffix")
        self._use_suffix_cb.setToolTip(
            "Append the project-wide script suffix for this node's "
            "interpreter when running."
        )
        self._use_suffix_cb.setChecked(bool(getattr(node, "use_global_suffix", True)))
        self._use_suffix_cb.toggled.connect(self._on_use_global_changed)

        wrap_row.addWidget(self._use_prefix_cb)
        wrap_row.addWidget(self._use_suffix_cb)
        wrap_row.addStretch()
        header.addRow("Globals:", wrap_row)

        # ---- view toggles ----

        view_row = QW.QHBoxLayout()

        self._wrap_cb = QW.QCheckBox("Word wrap")
        self._wrap_cb.toggled.connect(lambda on: self._editor.set_word_wrap(on))
        view_row.addWidget(self._wrap_cb)

        self._linenums_cb = QW.QCheckBox("Line numbers")
        self._linenums_cb.setChecked(True)
        self._linenums_cb.toggled.connect(lambda on: self._editor.set_show_line_numbers(on))
        view_row.addWidget(self._linenums_cb)

        view_row.addStretch()
        header.addRow("View:", view_row)

        v.addLayout(header)

        # ---- editor ----

        self._editor = CompletingCodeEdit()
        self._editor.set_known_ids(list(self.project.file_ids.keys()))
        self._editor.set_path_provider(make_dir_path_provider(self.project, node))

        f = QG.QFont()
        f.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        f.setPointSize(11)
        self._editor.setFont(f)

        # interpreter must be set before body/wrap so highlighter rules are right on first paint
        self._editor.set_interpreter(node.script_interpreter or Interpreter.WSL_BASH)
        self._apply_global_wrap()
        self._editor.set_body_text(node.script or "")
        self._editor.textChanged.connect(self._on_text_changed)
        v.addWidget(self._editor, 1)

        # ---- footer ----

        hint = QW.QLabel(
            "Placeholders: {NODE_DIR}, {NODE_NAME}, {PROJECT_DIR}, "
            "{SHARED_DIR}, {o}, {ID}, {ID/relative/path}, [ID]"
        )
        hint.setStyleSheet(f"color: {_T.FG_MUTED}; font-size: 11px;")
        hint.setWordWrap(True)
        v.addWidget(hint)

        btns = QW.QHBoxLayout()
        btns.addStretch()

        b_close = QW.QPushButton("Close")
        b_close.clicked.connect(self.accept)
        b_close.setDefault(True)
        btns.addWidget(b_close)
        v.addLayout(btns)

        # snapshot the body so closing without real edits doesn't push a no-op undo entry
        self._open_snapshot: str = node.script or ""

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._flush)

    # ---- helpers ----

    def _on_text_changed(self) -> None:
        new_text = self._editor.body_text()

        if self.node.script == new_text:
            return

        self.node.script = new_text

        # editing the script body invalidates a previous OK build, same as editing a build set
        if self.node.build_state == BuildState.OK:
            try:
                self.project.mark_self_and_descendants_stale(self.node.id)
            except Exception:
                pass

        self._save_timer.start(500)

    def _on_lock_changed(self) -> None:
        new_value = self._lock_combo.currentData() or ""

        if (getattr(self.node, "script_lock", "") or "") == new_value:
            return

        self.node.script_lock = new_value
        self.project.save()

    def _on_interp_changed(self) -> None:
        new_value = self._interp.currentData() or Interpreter.WSL_BASH

        if self.node.script_interpreter == new_value:
            return

        self.node.script_interpreter = new_value
        self.project.save()
        self._editor.set_interpreter(new_value)

        # interpreter switch may change prefix/suffix bands
        self._apply_global_wrap()

    def _on_use_global_changed(self, _on: bool) -> None:
        self.node.use_global_prefix = self._use_prefix_cb.isChecked()
        self.node.use_global_suffix = self._use_suffix_cb.isChecked()
        self.project.save()

        self._apply_global_wrap()

    def _apply_global_wrap(self) -> None:
        interp = (self.node.script_interpreter or Interpreter.WSL_BASH)

        prefix = ""
        suffix = ""
        if getattr(self.node, "use_global_prefix", True):
            prefix = (self.project.script_prefix.get(interp, "") or "")
        if getattr(self.node, "use_global_suffix", True):
            suffix = (self.project.script_suffix.get(interp, "") or "")

        self._editor.set_global_wrap(prefix, suffix)

    def _flush(self) -> None:
        self.project.save()

    def closeEvent(self, e: QG.QCloseEvent):
        # flush any pending typed edit so a change <500 ms before close still hits disk
        self._save_timer.stop()
        self._flush()
        super().closeEvent(e)

    def accept(self):
        self._save_timer.stop()
        self._flush()
        super().accept()

    def script_changed(self) -> bool:
        return (self.node.script or "") != self._open_snapshot

    def open_snapshot(self) -> str:
        return self._open_snapshot
