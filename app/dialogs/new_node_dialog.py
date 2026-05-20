from __future__ import annotations

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QRectF, QSize, QPointF, Signal

from ..core.model import (
    Project,
    Node,
    _NAME_RE,
    node_path_for,
    BuildState,
    NodeKind,
)
from ..widgets.graph_canvas import NodeItem, LABEL_TAB_H
from ..widgets.icons import app_icon as _icon, group_diamond_icon
from .. import theme as _T


class _NameLineEdit(QW.QLineEdit):
    """
    QLineEdit that emits backspace_on_empty when Backspace is pressed against an empty value.
    used by NewNodeDialog so one backspace can clear an auto-applied group prefix
    """

    backspace_on_empty = Signal()

    def keyPressEvent(self, event: QG.QKeyEvent) -> None:
        if (event.key() == Qt.Key_Backspace
                and not self.text()
                and not event.modifiers()):
            self.backspace_on_empty.emit()
            event.accept()
            return

        super().keyPressEvent(event)


def _dot_grid_pixmap() -> QG.QPixmap:
    pm = QG.QPixmap(40, 40)
    pm.fill(QG.QColor(_T.BG_CANVAS))

    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QG.QBrush(QG.QColor(_T.BORDER_SOFT)))
    p.drawEllipse(QPointF(20, 20), 1.0, 1.0)
    p.end()

    return pm


class _PreviewCanvas(QW.QGraphicsView):
    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self._project = project

        self.setRenderHint(QG.QPainter.Antialiasing, True)
        self.setRenderHint(QG.QPainter.TextAntialiasing, True)
        self.setRenderHint(QG.QPainter.SmoothPixmapTransform, True)

        # static preview - no scroll, no drag, no interactivity
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setDragMode(QW.QGraphicsView.NoDrag)
        self.setInteractive(False)
        self.setFrameShape(QW.QFrame.NoFrame)
        self.setStyleSheet(f"QGraphicsView {{ border: 1px solid {_T.BORDER}; border-radius: 8px; }}")
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Expanding)
        self.setMinimumHeight(140)

        self._scene = QW.QGraphicsScene(self)
        self.setScene(self._scene)

        # same dot-grid backdrop the real canvas uses
        self._scene.setBackgroundBrush(QG.QBrush(_dot_grid_pixmap()))

        self._node = Node(name="", kind=NodeKind.BUILD)
        self._node_item = NodeItem(self._node, self)

        # NodeItem expects self.canvas.project, this view shims that
        self._node_item.setFlag(QW.QGraphicsItem.ItemIsMovable, False)
        self._node_item.setFlag(QW.QGraphicsItem.ItemIsSelectable, False)
        self._scene.addItem(self._node_item)

        self._refit()

    # shim - NodeItem.paint reaches for self.canvas.project
    @property
    def project(self):
        return self._project

    def set_node_state(
        self,
        *,
        name: str,
        kind: str,
        label: str,
        command_set_id: str = "",
        disabled: bool = False,
    ) -> None:
        self._node.name = name or "<untitled>"
        self._node.kind = kind
        self._node.label = label

        # group-output nodes never run, force MANUAL and ignore command_set/disabled
        if kind == NodeKind.GROUP_OUTPUT:
            self._node.command_set = None
            self._node.build_state = BuildState.MANUAL
            self._node.disabled = False
        else:
            self._node.command_set = command_set_id or None
            self._node.build_state = BuildState.NEW if command_set_id else BuildState.MANUAL
            self._node.disabled = bool(disabled)

        # bounding rect changes when the label tab appears/disappears
        self._node_item.prepareGeometryChange()
        self._node_item.update()
        self._refit()

    def _refit(self) -> None:
        """
        recentres and rescales so the node sits inside the viewport with comfortable padding.
        uses a manual visual rect because group nodes don't paint the label tab even when label is set
        """
        node = self._node

        bx, by = 0.0, 0.0
        bw = float(self._node_item._effective_width())
        bh = float(self._node_item._effective_height())

        # selection-ring slop on every side so the rounded outline isn't sliced by the view edge
        slop = 3.0
        top = by - slop
        height = bh + 2 * slop

        # build nodes WITH a label render a tab above the body, group nodes don't
        if node.kind != NodeKind.GROUP_OUTPUT and node.label:
            top -= LABEL_TAB_H + 4
            height += LABEL_TAB_H + 4

        visual_rect = QRectF(bx - slop, top, bw + 2 * slop, height)

        # generous scene padding so fitInView leaves visible margin
        pad = 24.0
        scene_rect = QRectF(
            visual_rect.left() - pad,
            visual_rect.top() - pad,
            visual_rect.width() + 2 * pad,
            visual_rect.height() + 2 * pad,
        )

        self._scene.setSceneRect(scene_rect)
        self.fitInView(scene_rect, Qt.KeepAspectRatio)

    def resizeEvent(self, event: QG.QResizeEvent):
        super().resizeEvent(event)
        self._refit()

    def sizeHint(self):
        return QSize(420, 180)


class NewNodeDialog(QW.QDialog):
    def __init__(
        self,
        project: Project,
        parent: QW.QWidget | None = None,
        preselected_parent_ids: list[str] | None = None,
        kind: str = NodeKind.BUILD,
    ):
        super().__init__(parent)

        self.project = project
        self._kind = kind

        # cached but never shown, applied silently in _on_ok
        self._preselected_parent_ids = list(preselected_parent_ids or [])

        is_group = (kind == NodeKind.GROUP_OUTPUT)
        is_script = (kind == NodeKind.SCRIPT)

        if is_group:
            title = "New group resource node"
            window_icon_name = "new_group"
        elif is_script:
            title = "New script node"
            window_icon_name = "new_script"
        else:
            title = "New build node"
            window_icon_name = "new"

        self.setWindowTitle(title)
        self.setWindowIcon(_icon(window_icon_name))
        self.resize(520, 380)

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(10)

        # ---- form ----

        form = QW.QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.name_edit = _NameLineEdit()
        if is_group:
            self.name_edit.setPlaceholderText("e.g. mfcc_inputs (group resource)")
        elif is_script:
            self.name_edit.setPlaceholderText("e.g. summarize_results, plot_curve")
        else:
            self.name_edit.setPlaceholderText("e.g. mono_0, tri_reest_3, eval_run1")
        form.addRow("Name:", self.name_edit)

        # cached neutral stylesheet so the validation toggle can restore default border
        self._name_edit_default_qss = self.name_edit.styleSheet()

        # ---- group combo ----

        # for group-output nodes the group is required, the "(no group)" sentinel is hidden
        self.group_combo = QW.QComboBox()
        if not is_group:
            self.group_combo.addItem("(no group)", "")

        sorted_keys = sorted(
            self.project.labels.keys(),
            key=lambda k: self.project.label_display_name(k).lower(),
        )
        for g in sorted_keys:
            color = self.project.label_color(g)
            self.group_combo.addItem(
                group_diamond_icon(color),
                self.project.label_display_name(g),
                g,
            )

            # soft tint behind the row, same as inspector Group selector
            tint = QG.QColor(color)
            tint.setAlpha(60)
            row = self.group_combo.count() - 1
            self.group_combo.setItemData(row, QG.QBrush(tint), Qt.BackgroundRole)

        form.addRow("Group:" + (" *" if is_group else ""), self.group_combo)

        # ---- build-only fields ----

        # script nodes get their body from inspector, group nodes don't run, only plain builds get a set picker
        self.cmd_combo = None
        self.run_now = None
        if not is_group and not is_script:
            self.cmd_combo = QW.QComboBox()
            self.cmd_combo.addItem("(none - manual node)", "")
            
            for cs in sorted(self.project.command_sets.values(), key=lambda c: c.name.lower()):
                self.cmd_combo.addItem(cs.name, cs.id)
            form.addRow("Build set:", self.cmd_combo)

            self.run_now = QW.QCheckBox("Run immediately after creation")
            self.run_now.setChecked(True)
            form.addRow("", self.run_now)

        v.addLayout(form)

        # ---- kind-specific hint ----

        if is_group:
            hint = QW.QLabel(
                "Group resource nodes aggregate their parents' files "
                "and expose them to every node tagged with the same "
                "group. They have no build / test phase and never run."
            )
            hint.setWordWrap(True)
            hint.setStyleSheet(f"color: {_T.FG_MUTED};")
            v.addWidget(hint)

        elif is_script:
            hint = QW.QLabel(
                "Script nodes carry their command body inline. After "
                "creation, write the script in the inspector - no "
                "build set or env-vars to configure separately."
            )
            hint.setWordWrap(True)
            hint.setStyleSheet(f"color: {_T.FG_MUTED};")
            v.addWidget(hint)

        # ---- preview ----

        prev_label = QW.QLabel("Preview")
        prev_label.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; font-weight: 600; letter-spacing: 0.3px;"
        )
        v.addWidget(prev_label)

        self._preview = _PreviewCanvas(self.project, self)
        v.addWidget(self._preview, 1)

        self._refresh_preview()

        # ---- wire signals (after initial paint so the first refresh isn't double-fired) ----

        self.name_edit.textChanged.connect(self._on_name_text_changed)
        self.name_edit.backspace_on_empty.connect(self._on_name_backspace_empty)

        self.group_combo.currentIndexChanged.connect(self._refresh_preview)
        self.group_combo.currentIndexChanged.connect(lambda _i: self._refresh_validity())
        self.group_combo.currentIndexChanged.connect(lambda _i: self._refresh_group_combo_tint())

        self._refresh_group_combo_tint()

        if self.cmd_combo is not None:
            self.cmd_combo.currentIndexChanged.connect(self._refresh_preview)

        # ---- buttons row ----

        btns = QW.QHBoxLayout()

        self._status_label = QW.QLabel("")
        self._status_label.setWordWrap(False)
        self._status_label.setStyleSheet(f"color: {_T.STATUS_FAILED}; padding-right: 8px;")
        btns.addWidget(self._status_label, 1)

        ok = QW.QPushButton("Create")
        ok.clicked.connect(self._on_ok)
        ok.setDefault(True)
        self._ok_button = ok

        cancel = QW.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        _T.style_cancel_button(cancel)

        btns.addWidget(ok)
        btns.addWidget(cancel)
        v.addLayout(btns)

        self._refresh_validity()

    def _refresh_preview(self) -> None:
        kind = self._kind
        name = self.name_edit.text().strip()
        group = self.group_combo.currentData() or ""

        cmd_id = ""
        if self.cmd_combo is not None:
            cmd_id = self.cmd_combo.currentData() or ""

        self._preview.set_node_state(
            name=name,
            kind=kind,
            label=group,
            command_set_id=cmd_id,
        )

    # ---- input handlers ----

    def _on_name_text_changed(self, _text: str = "") -> None:
        """
        umbrella handler for name edits.
        auto-detects group.name prefixes, refreshes preview, runs live validity check
        """
        if getattr(self, "_text_changed_guard", False):
            return

        text = self.name_edit.text()

        if "." in text:
            prefix, _, rest = text.partition(".")

            if prefix and prefix in self.project.labels:
                idx = self.group_combo.findData(prefix)

                if idx >= 0:
                   
                    self._text_changed_guard = True
                    try:
                        self.group_combo.setCurrentIndex(idx)
                        self.name_edit.setText(rest)
                        self.name_edit.setCursorPosition(len(rest))
                    finally:
                        self._text_changed_guard = False

        self._refresh_preview()
        self._refresh_validity()

    def _on_name_backspace_empty(self) -> None:
        # no-op when the dialog is in group-resource mode (group is required there)
        if self._kind == NodeKind.GROUP_OUTPUT:
            return

        idx = self.group_combo.findData("")
        if idx >= 0 and self.group_combo.currentIndex() != idx:
            self.group_combo.setCurrentIndex(idx)

    def _refresh_validity(self) -> None:
        """
        re-derives the inline status hint + OK-enable state.
        empty name keeps OK disabled but doesn't paint an error, invalid alphabet or collision do
        """
        name = self.name_edit.text().strip()
        group = self.group_combo.currentData() or ""

        if not name:
            self._set_name_field_error("")
            self._ok_button.setEnabled(False)
            return

        if not _NAME_RE.fullmatch(name):
            self._set_name_field_error(
                "Name may only contain letters, digits, and underscores."
            )
            self._ok_button.setEnabled(False)
            return

        if self._kind == NodeKind.GROUP_OUTPUT and not group:
            self._set_name_field_error("Group resource nodes need a group.")
            self._ok_button.setEnabled(False)
            return

        # path-collision check, show the conflicting path so the user can tell what's taken
        for n in self.project.nodes.values():
            if n.label == group and n.name == name:
                self._set_name_field_error(
                    f"'{node_path_for(group, name)}' already exists."
                )
                self._ok_button.setEnabled(False)
                return

        self._set_name_field_error("")
        self._ok_button.setEnabled(True)

    def _set_name_field_error(self, message: str) -> None:
        self._status_label.setText(message)

        if message:
            self.name_edit.setStyleSheet(
                self._name_edit_default_qss
                + f"QLineEdit {{ border: 1px solid {_T.STATUS_FAILED}; }}"
            )
        else:
            self.name_edit.setStyleSheet(self._name_edit_default_qss)

    def _refresh_group_combo_tint(self) -> None:
        cur_label = self.group_combo.currentData()

        if cur_label and cur_label in self.project.labels:
            tint = QG.QColor(self.project.label_color(cur_label))
            tint.setAlpha(60)
            self.group_combo.setStyleSheet(
                f"QComboBox {{ background: rgba("
                f"{tint.red()}, {tint.green()}, {tint.blue()}, {tint.alpha()}); }}"
            )
        else:
            self.group_combo.setStyleSheet("")

    def _on_ok(self):
        name = self.name_edit.text().strip()

        if not name:
            QW.QMessageBox.warning(self, "Name required", "Give the node a name.")
            return

        # validate against the alphanumeric+underscore alphabet (period is the path separator)
        try:
            self.project.validate_name(name)
        except ValueError as e:
            QW.QMessageBox.warning(self, "Invalid name", str(e))
            return

        group = self.group_combo.currentData() or ""

        # uniqueness is within the destination group, not global, two same-named nodes can co-exist across groups
        if any(n.name == name and n.label == group for n in self.project.nodes.values()):
            QW.QMessageBox.warning(
                self,
                "Exists",
                f"Node '{node_path_for(group, name)}' already exists.",
            )
            return

        kind = self._kind

        if kind == NodeKind.GROUP_OUTPUT or kind == NodeKind.SCRIPT:
            # group nodes never carry a build set, script nodes get their body from inspector
            cmd = None
        else:
            cmd_id = self.cmd_combo.currentData() or ""
            cmd = cmd_id if cmd_id else None

        if kind == NodeKind.GROUP_OUTPUT and not group:
            QW.QMessageBox.warning(
                self,
                "Group required",
                "Group resource nodes must be assigned to a group. "
                "Create one in Project Settings -> Groups first.",
            )
            return

        parent_ids = [pid for pid in self._preselected_parent_ids if pid in self.project.nodes]

        # place to the right of parents' average position, otherwise origin
        if parent_ids:
            avg_x = sum(self.project.nodes[p].x for p in parent_ids) / len(parent_ids)
            avg_y = sum(self.project.nodes[p].y for p in parent_ids) / len(parent_ids)
            x, y = avg_x + 260, avg_y
        else:
            x, y = 0.0, 0.0

        # group-output and command-less builds sit at MANUAL, script starts at NEW so scheduler treats them as unran
        if kind == NodeKind.GROUP_OUTPUT:
            build_state = BuildState.MANUAL
        elif kind == NodeKind.SCRIPT:
            build_state = BuildState.NEW
        elif not cmd:
            build_state = BuildState.MANUAL
        else:
            build_state = BuildState.NEW

        node = Node(
            name=name,
            x=x,
            y=y,
            command_set=cmd,
            parent_ids=parent_ids,
            build_state=build_state,
            kind=kind,
            label=group,
        )

        self._created_node = node
        self._should_run = (
            kind != NodeKind.GROUP_OUTPUT
            and bool(cmd)
            and self.run_now is not None
            and self.run_now.isChecked()
        )
        self.accept()

    def created_node(self) -> Node:
        return self._created_node

    def should_run(self) -> bool:
        return self._should_run
