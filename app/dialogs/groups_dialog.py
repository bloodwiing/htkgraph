from __future__ import annotations

from PySide6 import QtGui as QG
from PySide6 import QtCore as QC
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QSize, QTimer

from ..core.model import Project, _NAME_RE, NodeKind
from .color_picker_dialog import ColorPickerDialog
from .find_node_dialog import _MiniNodeCard
from ..widgets.icons import app_icon as _icon, group_diamond_pixmap
from .. import theme as _T


class _GroupListTintDelegate(QW.QStyledItemDelegate):
    """
    item delegate that keeps each row's group tint visible across selection states.
    suppresses Qt's accent-blue selection highlight that would otherwise overpaint the tint
    """

    def paint(self, painter: QG.QPainter, option: "QW.QStyleOptionViewItem", index: "QC.QModelIndex"):
        SELECTED_ALPHA = 170

        bg = index.data(Qt.BackgroundRole)
        tint: QG.QColor | None = None
        if isinstance(bg, QG.QBrush):
            c = bg.color()
            if c.isValid():
                tint = QG.QColor(c)

        # selection state read BEFORE we strip it from the option
        is_selected = bool(option.state & QW.QStyle.State_Selected)
        if tint is not None:
            painted = QG.QColor(tint)
            if is_selected:
                painted.setAlpha(SELECTED_ALPHA)
            painter.save()
            painter.fillRect(option.rect, painted)
            painter.restore()

        # strip selection flag so base delegate doesn't paint Qt's accent highlight on top
        opt = option
        opt.state &= ~QW.QStyle.State_Selected
        opt.backgroundBrush = QG.QBrush(Qt.NoBrush)
        super().paint(painter, opt, index)


class _ColorSwatchButton(QW.QToolButton):
    def __init__(self, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self._color = "#666666"

        self.setFixedSize(72, 26)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Click to change the group colour")
        self.setStyleSheet(f"""
            QToolButton {{
                border: 1px solid {_T.BORDER};
                border-radius: 6px;
            }}
            QToolButton:hover {{
                border-color: {_T.ACCENT_HOVER};
            }}
        """)

    def color(self) -> str:
        return self._color

    def set_color(self, color_hex: str) -> None:
        self._color = color_hex or "#666666"
        self.update()

    def paintEvent(self, e: QG.QPaintEvent):
        super().paintEvent(e)

        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        rect = self.rect().adjusted(2, 2, -2, -2)
        p.setBrush(QG.QBrush(QG.QColor(self._color)))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(rect, 4, 4)
        p.end()


class GroupsDialog(QW.QDialog):
    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project

        self.setWindowTitle("Groups")
        self.setWindowIcon(_icon("groups"))
        self.resize(880, 560)

        # currently-selected prefix key, None means no selection (empty project or post-delete state)
        self._current_key: str | None = None

        # guard re-entrancy while populating the form during selection change / property edit
        self._loading = False

        # debounce so the description field doesn't fire a save on every keystroke
        self._desc_save_timer = QTimer(self)
        self._desc_save_timer.setSingleShot(True)
        self._desc_save_timer.setInterval(400)
        self._desc_save_timer.timeout.connect(self._commit_description)

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        intro = QW.QLabel(
            "Groups bundle nodes visually and on disk. The <b>node "
            "prefix</b> is the leading segment of every member's path "
            "(<code>prefix.name</code>) and the on-disk folder name. "
            "The <b>display name</b> is the user-facing label used in "
            "the canvas tab, the inspector group selector, and this "
            "list - leave it blank to fall back to the prefix."
        )
        intro.setTextFormat(Qt.RichText)
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        outer.addWidget(intro)

        splitter = QW.QSplitter(Qt.Horizontal)
        outer.addWidget(splitter, 1)

        splitter.addWidget(self._build_list_pane())
        splitter.addWidget(self._build_editor_pane())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([260, 600])

        # ---- bottom action row ----

        bottom = QW.QHBoxLayout()
        bottom.setSpacing(8)

        self._add_button = QW.QPushButton("Add group...")
        self._add_button.clicked.connect(self._on_add)

        self._delete_button = QW.QPushButton("Delete")
        self._delete_button.clicked.connect(self._on_delete)

        bottom.addWidget(self._add_button)
        bottom.addWidget(self._delete_button)
        bottom.addStretch(1)

        close_btn = QW.QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        close_btn.setDefault(True)
        bottom.addWidget(close_btn)
        outer.addLayout(bottom)

        self._refresh_list()

        # auto-select the first group so the editor is populated on first open
        if self._list.count() > 0:
            self._list.setCurrentRow(0)

        self._refresh_action_buttons()

    # ---- left pane: list ----

    def _build_list_pane(self) -> QW.QWidget:
        w = QW.QWidget()
        l = QW.QVBoxLayout(w)
        l.setContentsMargins(0, 0, 4, 0)
        l.setSpacing(0)

        self._list = QW.QListWidget()
        self._list.setSelectionMode(QW.QAbstractItemView.SingleSelection)
        self._list.setIconSize(QSize(16, 16))

        # custom delegate keeps the group tint visible across selection states
        self._list.setItemDelegate(_GroupListTintDelegate(self._list))

        # disable global QSS selection bg so it doesn't fight the delegate
        self._list.setStyleSheet(
            "QListWidget::item:selected { background: transparent; }"
            "QListWidget::item:hover { background: transparent; }"
        )
        self._list.currentItemChanged.connect(self._on_selection_changed)
        l.addWidget(self._list, 1)

        return w

    def _refresh_list(self, *, select_after_prev: str | None = None) -> None:
        """
        rebuilds the left list from project.labels while preserving the current selection.
        select_after_prev lets the caller pre-target a prefix (used by delete to land on the next row)
        """
        prev = self._current_key if select_after_prev is None else select_after_prev

        self._list.blockSignals(True)
        self._list.clear()

        for key in sorted(self.project.labels.keys(), key=str.lower):
            display = self.project.label_display_name(key)

            # show display name first, surface the technical prefix in a muted suffix when it differs
            if display != key:
                text = f"{display}   ({key})"
            else:
                text = display

            it = QW.QListWidgetItem(text)
            color_hex = self.project.label_color(key)
            it.setIcon(QG.QIcon(group_diamond_pixmap(color_hex, 16)))
            it.setData(Qt.UserRole, key)

            # soft tint behind the row, low alpha so the row stays readable
            tint = QG.QColor(color_hex)
            tint.setAlpha(60)
            it.setBackground(QG.QBrush(tint))

            members = sum(1 for n in self.project.nodes.values() if n.label == key)
            it.setToolTip(f"{members} node(s) in this group")

            self._list.addItem(it)
            if key == prev:
                self._list.setCurrentItem(it)

        self._list.blockSignals(False)

        # if the targeted key is gone, pick the row that naturally followed it in the new sort order
        if (prev is not None
                and self._list.currentItem() is None
                and self._list.count() > 0):
            keys = [self._list.item(i).data(Qt.UserRole) for i in range(self._list.count())]
            target_idx = 0
            for i, k in enumerate(keys):
                if (k or "").lower() >= (prev or "").lower():
                    target_idx = i
                    break
            else:
                target_idx = self._list.count() - 1
            self._list.setCurrentRow(target_idx)
        elif self._list.count() == 0:
            self._current_key = None
            self._load_editor(None)

        self._refresh_action_buttons()

    # ---- right pane: editor ----

    def _build_editor_pane(self) -> QW.QWidget:
        host = QW.QWidget()
        v = QW.QVBoxLayout(host)
        v.setContentsMargins(8, 0, 0, 0)
        v.setSpacing(8)

        self._editor_stack = QW.QStackedWidget()
        v.addWidget(self._editor_stack, 1)

        # page 0 is the empty/hint state, page 1 is the real editor
        self._empty_label = QW.QLabel("")
        self._empty_label.setAlignment(Qt.AlignCenter)
        self._empty_label.setStyleSheet(f"color: {_T.FG_MUTED};")
        self._empty_label.setWordWrap(True)
        self._editor_stack.addWidget(self._empty_label)

        # ---- real editor ----

        editor = QW.QWidget()
        ev = QW.QVBoxLayout(editor)
        ev.setContentsMargins(0, 0, 0, 0)
        ev.setSpacing(10)

        form_box = QW.QFrame()
        form_box.setFrameShape(QW.QFrame.NoFrame)
        form = QW.QFormLayout(form_box)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)

        self._color_swatch = _ColorSwatchButton()
        self._color_swatch.clicked.connect(self._on_color_clicked)
        form.addRow("Color:", self._color_swatch)

        self._prefix_edit = QW.QLineEdit()
        self._prefix_edit.setPlaceholderText("e.g. mono, tri, eval")
        self._prefix_edit.editingFinished.connect(self._on_prefix_changed)
        form.addRow("Node prefix:", self._prefix_edit)

        self._display_edit = QW.QLineEdit()
        self._display_edit.editingFinished.connect(self._on_display_changed)
        form.addRow("Display name:", self._display_edit)

        self._description_edit = QW.QPlainTextEdit()
        self._description_edit.setPlaceholderText("Free text describing what this group is for...")
        self._description_edit.setMaximumHeight(110)
        self._description_edit.textChanged.connect(lambda: self._desc_save_timer.start())
        form.addRow("Description:", self._description_edit)
        ev.addWidget(form_box)

        # ---- members section ----

        self._members_header = QW.QLabel("Members")
        self._members_header.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; font-weight: 600; letter-spacing: 0.3px;"
        )
        ev.addWidget(self._members_header)

        self._members_scroll = QW.QScrollArea()
        self._members_scroll.setWidgetResizable(True)
        self._members_scroll.setFrameShape(QW.QFrame.NoFrame)

        # recessed surface reaches the scroll-bar gutter so the darker tone covers the whole pane
        self._members_scroll.setStyleSheet(f"""
            QScrollArea {{
                background: {_T.BG_INPUT};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            QScrollArea > QWidget > QWidget {{ background: transparent; }}
        """)

        self._members_host = QW.QWidget()
        self._members_host.setStyleSheet("background: transparent;")

        self._members_layout = QW.QVBoxLayout(self._members_host)
        self._members_layout.setContentsMargins(8, 8, 8, 8)
        self._members_layout.setSpacing(6)
        self._members_layout.addStretch(1)

        self._members_scroll.setWidget(self._members_host)
        ev.addWidget(self._members_scroll, 1)

        self._editor_stack.addWidget(editor)
        self._editor_stack.setCurrentIndex(0)

        return host

    # ---- selection / load / save ----

    def _on_selection_changed(self, cur: QW.QListWidgetItem | None, _prev: QW.QListWidgetItem | None) -> None:
        # commit pending description edit before switching away
        if self._desc_save_timer.isActive():
            self._desc_save_timer.stop()
            self._commit_description()

        if cur is None:
            self._current_key = None
            self._load_editor(None)
            self._refresh_action_buttons()
            return

        key = cur.data(Qt.UserRole)
        self._current_key = str(key) if key else None
        self._load_editor(self._current_key)
        self._refresh_action_buttons()

    def _load_editor(self, key: str | None) -> None:
        if key is None or key not in self.project.labels:
            if not self.project.labels:
                self._empty_label.setText(
                    'No groups yet.\n\nCreate one with the '
                    '"Add group..." button below to start tagging nodes.'
                )
            else:
                self._empty_label.setText(
                    "No group selected.\n\nClick a group on the left to edit its properties."
                )
            self._editor_stack.setCurrentIndex(0)
            return

        self._editor_stack.setCurrentIndex(1)

        self._loading = True
        try:
            g = self.project.labels[key]
            self._color_swatch.set_color(self.project.label_color(key))
            self._prefix_edit.setText(key)

            # placeholder mirrors the prefix so a blank display name reads as "would show <prefix>"
            self._display_edit.setPlaceholderText(key)
            self._display_edit.setText(g.display_name or "")
            self._description_edit.setPlainText(g.description or "")
        finally:
            self._loading = False

        self._refresh_members(key)

    def _refresh_action_buttons(self) -> None:
        has_selection = self._current_key is not None
        if hasattr(self, "_delete_button"):
            self._delete_button.setEnabled(has_selection)

    def _refresh_members(self, key: str) -> None:
        # clear existing cards but keep the trailing stretch
        while self._members_layout.count() > 1:
            it = self._members_layout.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()

        members = [n for n in self.project.nodes.values() if n.label == key]
        members.sort(key=lambda n: n.name.lower())

        count = len(members)
        self._members_header.setText(f"Members  ({count} node{'s' if count != 1 else ''})")

        for n in members:
            card = _MiniNodeCard(
                n,
                project=self.project,
                parent=self._members_host,
                double_click_activates=True,
            )
            card.activated.connect(self._on_member_activated)
            self._members_layout.insertWidget(self._members_layout.count() - 1, card)

    # ---- commit handlers ----

    def _on_color_clicked(self) -> None:
        if not self._current_key:
            return

        cur = QG.QColor(self.project.label_color(self._current_key))
        color = ColorPickerDialog.get_color(
            cur,
            self,
            title=f"Color for '{self._current_key}'",
        )

        if not color.isValid():
            return

        try:
            self.project.set_label_color(self._current_key, color.name())
        except ValueError as e:
            QW.QMessageBox.warning(self, "Cannot change color", str(e))
            return

        self.project.save()
        self._color_swatch.set_color(color.name())
        self._refresh_list()

    def _on_prefix_changed(self) -> None:
        if self._loading or not self._current_key:
            return

        new_prefix = self._prefix_edit.text().strip()
        if not new_prefix or new_prefix == self._current_key:
            self._prefix_edit.setText(self._current_key)
            return

        # validate up-front so the error reads as alphanumeric+underscore rather than a generic message
        if not _NAME_RE.fullmatch(new_prefix):
            QW.QMessageBox.warning(
                self,
                "Invalid prefix",
                "Group prefix may only contain letters, digits and underscores.",
            )
            self._prefix_edit.setText(self._current_key)
            return

        try:
            self.project.rename_label(self._current_key, new_prefix)
        except (ValueError, OSError) as e:
            QW.QMessageBox.warning(self, "Cannot rename group", str(e))
            self._prefix_edit.setText(self._current_key)
            return

        self.project.save()
        self._current_key = new_prefix

        # display-name placeholder follows the prefix
        self._display_edit.setPlaceholderText(new_prefix)
        self._refresh_list()

    def _on_display_changed(self) -> None:
        if self._loading or not self._current_key:
            return

        new_display = self._display_edit.text().strip()
        try:
            self.project.set_label_display_name(self._current_key, new_display)
        except ValueError as e:
            QW.QMessageBox.warning(self, "Cannot update display name", str(e))
            return

        self.project.save()
        self._refresh_list()

    def _commit_description(self) -> None:
        if self._loading or not self._current_key:
            return
        if self._current_key not in self.project.labels:
            return

        text = self._description_edit.toPlainText()
        try:
            self.project.set_label_description(self._current_key, text)
        except ValueError:
            return

        self.project.save()

    # ---- list-level actions ----

    def _on_add(self) -> None:
        name, ok = QW.QInputDialog.getText(
            self,
            "Add group",
            "Node prefix (letters, digits, underscores):",
        )
        if not ok or not name.strip():
            return

        try:
            self.project.add_label(name.strip())
        except ValueError as e:
            QW.QMessageBox.warning(self, "Cannot add group", str(e))
            return

        # pick a colour right away so the new group has identity straight away
        color = ColorPickerDialog.get_color(
            QG.QColor(self.project.label_color(name.strip())),
            self,
            title=f"Color for '{name.strip()}'",
        )
        if color.isValid():
            self.project.set_label_color(name.strip(), color.name())

        self.project.save()

        new_key = name.strip()
        self._current_key = new_key
        self._refresh_list()

        for i in range(self._list.count()):
            it = self._list.item(i)
            if it.data(Qt.UserRole) == new_key:
                self._list.setCurrentItem(it)
                break

    def _on_delete(self) -> None:
        if not self._current_key:
            return

        name = self._current_key
        users = [n for n in self.project.nodes.values() if n.label == name]
        build_users = [n for n in users if n.kind != NodeKind.GROUP_OUTPUT]
        group_users = [n for n in users if n.kind == NodeKind.GROUP_OUTPUT]

        msg = f"Delete group '{name}'?"
        bits = []
        if build_users:
            bits.append(
                f"{len(build_users)} build node(s) will become ungrouped "
                f"(their folders will move back to the project root)."
            )
        if group_users:
            bits.append(
                f"{len(group_users)} group resource node(s) will be "
                f"deleted - group resource nodes can't exist without a group."
            )
        if bits:
            msg += "\n\n" + "\n\n".join(bits)

        if QW.QMessageBox.question(self, "Delete group", msg) != QW.QMessageBox.Yes:
            return

        try:
            self.project.remove_label(name)
        except (ValueError, OSError) as e:
            QW.QMessageBox.warning(self, "Cannot delete", str(e))
            return

        self.project.save()

        # pass deleted prefix as "next-pick anchor" so the new selection lands on the natural neighbour
        self._current_key = None
        self._refresh_list(select_after_prev=name)

    # ---- members navigation ----

    def _on_member_activated(self, node_id: str) -> None:
        """
        focus the activated node on the canvas and close the dialog so the user lands there.
        focus is deferred via singleShot to let the post-dialog canvas.rebuild() finish first
        """
        main = self._resolve_main_window()
        if main is None:
            return

        canvas = getattr(main, "canvas", None)
        if canvas is not None and hasattr(canvas, "focus_node"):
            QTimer.singleShot(0, lambda nid=node_id: canvas.focus_node(nid))

        self.reject()

    def _resolve_main_window(self):
        # self.window() on a top-level QDialog returns the dialog itself, so walk the explicit parent chain
        w = self.parent()
        while w is not None:
            if w.parent() is None:
                return w
            w = w.parent()
        return None
