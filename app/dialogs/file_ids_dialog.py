from __future__ import annotations

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QSize

from ..core.model import Project, FileIDRule, _random_file_id_color
from .color_picker_dialog import ColorPickerDialog
from ..widgets.icons import app_icon as _icon
from .. import theme as _T


def _color_swatch_pixmap(color_hex: str, size: int = 18) -> QG.QPixmap:
    pm = QG.QPixmap(size, size)
    pm.fill(Qt.transparent)

    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)

    if color_hex:
        p.setBrush(QG.QBrush(QG.QColor(color_hex)))
        p.setPen(QG.QPen(QG.QColor("#3a363f"), 1))
    else:
        # auto-color, dashed outline hints at the "no override" state
        p.setBrush(QG.QBrush(QG.QColor("#3a363f")))
        p.setPen(QG.QPen(QG.QColor("#5a525c"), 1, Qt.DashLine))

    p.drawRoundedRect(1, 1, size - 2, size - 2, 4, 4)
    p.end()

    return pm


class _ColorCellButton(QW.QToolButton):
    def __init__(self, color_hex: str = "", parent: QW.QWidget | None = None):
        super().__init__(parent)

        SIZE = 26

        self._color = color_hex or ""

        self.setFixedSize(SIZE, SIZE)
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet(
            "QToolButton { background: transparent; border: 0; padding: 0; }"
            "QToolButton:hover { background: #332f37; border-radius: 4px; }"
        )
        self.clicked.connect(self._on_click)
        self._refresh_icon()

    def color(self) -> str:
        return self._color

    def setColor(self, color_hex: str) -> None:
        self._color = color_hex or ""
        self._refresh_icon()

    def _refresh_icon(self):
        self.setIcon(QG.QIcon(_color_swatch_pixmap(self._color)))
        self.setIconSize(self.iconSize().expandedTo(self.iconSize().__class__(20, 20)))

        self.setToolTip(
            f"Color: {self._color}" if self._color
            else "Color: auto (click to override)"
        )

    def _on_click(self):
        self.setIconSize(QSize(20, 20))

        initial = QG.QColor(self._color) if self._color else QG.QColor("#5b7d3a")
        c = ColorPickerDialog.get_color(initial, self, title="File ID color")

        if c.isValid():
            self.setColor(c.name())


class FileIDsEditorWidget(QW.QWidget):
    COL_ID = 0
    COL_PATTERN = 1
    COL_DESCRIPTION = 2
    COL_COLOR = 3
    COL_EDITOR = 4

    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)

        self.table = QW.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["ID", "Glob pattern", "Description", "Color", "Writable"]
        )

        hdr_item = self.table.horizontalHeaderItem(self.COL_EDITOR)
        if hdr_item is not None:
            hdr_item.setToolTip(
                "When checked, files matching this rule open in the "
                "in-app code editor (line numbers, monospace, no "
                "syntax highlighting) and can be edited and saved "
                "without leaving the app. Unchecked rules use the "
                "read-only plain text view."
            )

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(self.COL_ID, QW.QHeaderView.Stretch)
        hdr.setSectionResizeMode(self.COL_PATTERN, QW.QHeaderView.Stretch)
        hdr.setSectionResizeMode(self.COL_DESCRIPTION, QW.QHeaderView.Stretch)
        hdr.setSectionResizeMode(self.COL_COLOR, QW.QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(self.COL_EDITOR, QW.QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QW.QTableWidget.SelectRows)
        v.addWidget(self.table)

        # Add/Delete live on the widget so a standalone embed keeps row controls,
        # FileIDsDialog re-parents them via detach_action_buttons
        self.b_add = QW.QPushButton("Add")
        self.b_add.clicked.connect(self._on_add)
        self.b_del = QW.QPushButton("Delete")
        self.b_del.clicked.connect(self._on_del)

        self._buttons_row = QW.QHBoxLayout()
        self._buttons_row.addWidget(self.b_add)
        self._buttons_row.addWidget(self.b_del)
        self._buttons_row.addStretch()
        v.addLayout(self._buttons_row)

        self.populate()

    def detach_action_buttons(self) -> tuple[QW.QPushButton, QW.QPushButton]:
        self._buttons_row.removeWidget(self.b_add)
        self._buttons_row.removeWidget(self.b_del)
        return self.b_add, self.b_del

    def populate(self) -> None:
        self.table.setRowCount(0)

        for rule in sorted(self.project.file_ids.values(), key=lambda r: r.id):
            self._append_row(
                rule.id,
                rule.pattern,
                rule.description,
                getattr(rule, "color", "") or "",
                bool(getattr(rule, "editor_allowed", False)),
            )

    def _append_row(
        self,
        id_: str,
        pat: str,
        desc: str,
        color: str = "",
        editor_allowed: bool = False,
    ):
        r = self.table.rowCount()
        self.table.insertRow(r)

        self.table.setItem(r, self.COL_ID, QW.QTableWidgetItem(id_))
        self.table.setItem(r, self.COL_PATTERN, QW.QTableWidgetItem(pat))
        self.table.setItem(r, self.COL_DESCRIPTION, QW.QTableWidgetItem(desc))

        btn = _ColorCellButton(color)
        wrap = QW.QWidget()
        lay = QW.QHBoxLayout(wrap)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addStretch()
        lay.addWidget(btn)
        lay.addStretch()
        self.table.setCellWidget(r, self.COL_COLOR, wrap)

        cb = QW.QCheckBox()
        cb.setChecked(bool(editor_allowed))
        cb.setToolTip(
            "Files matching this rule open in the writable in-app "
            "editor (line numbers, monospace, no syntax "
            "highlighting / autocomplete). Unchecked rules use the "
            "read-only plain text preview."
        )

        cb_wrap = QW.QWidget()
        cb_lay = QW.QHBoxLayout(cb_wrap)
        cb_lay.setContentsMargins(0, 0, 0, 0)
        cb_lay.addStretch()
        cb_lay.addWidget(cb)
        cb_lay.addStretch()
        self.table.setCellWidget(r, self.COL_EDITOR, cb_wrap)

    def _color_button_at(self, row: int) -> _ColorCellButton | None:
        wrap = self.table.cellWidget(row, self.COL_COLOR)

        if wrap is None:
            return None

        return wrap.findChild(_ColorCellButton)

    def _editor_checkbox_at(self, row: int) -> QW.QCheckBox | None:
        wrap = self.table.cellWidget(row, self.COL_EDITOR)

        if wrap is None:
            return None

        return wrap.findChild(QW.QCheckBox)

    def _on_add(self):
        name, ok = QW.QInputDialog.getText(
            self, "New ID", "ID name (UPPER_SNAKE_CASE):"
        )

        if not ok or not name.strip():
            return

        name = name.strip().upper().replace(" ", "_")

        # compare against in-table contents AND the project so an inline-typed dupe still trips
        existing_in_table = {
            (self.table.item(r, self.COL_ID).text()
             if self.table.item(r, self.COL_ID) else "").strip().upper()
            for r in range(self.table.rowCount())
        }
        if name in self.project.file_ids or name in existing_in_table:
            QW.QMessageBox.warning(self, "Exists", f"{name} already exists.")
            return

        self._append_row(name, "*.ext", "", _random_file_id_color(), editor_allowed=False)

    def _on_del(self):
        rows = sorted(
            {i.row() for i in self.table.selectedIndexes()},
            reverse=True,
        )

        for r in rows:
            self.table.removeRow(r)

    def collect_rules(self) -> dict[str, FileIDRule] | None:
        new_ids: dict[str, FileIDRule] = {}

        for r in range(self.table.rowCount()):
            id_ = (self.table.item(r, self.COL_ID).text()
                   if self.table.item(r, self.COL_ID) else "").strip()
            pat = (self.table.item(r, self.COL_PATTERN).text()
                   if self.table.item(r, self.COL_PATTERN) else "").strip()
            desc = (self.table.item(r, self.COL_DESCRIPTION).text()
                    if self.table.item(r, self.COL_DESCRIPTION) else "").strip()

            if not id_ or not pat:
                continue

            id_ = id_.upper().replace(" ", "_")
            if id_ in new_ids:
                QW.QMessageBox.warning(self, "Duplicate ID", f"{id_} appears twice.")
                return None

            color_btn = self._color_button_at(r)
            color = color_btn.color() if color_btn is not None else ""

            cb = self._editor_checkbox_at(r)
            editor_allowed = bool(cb.isChecked()) if cb is not None else False

            new_ids[id_] = FileIDRule(
                id_,
                pat,
                desc,
                color=color,
                editor_allowed=editor_allowed,
            )

        return new_ids

    def apply_to_project(self) -> bool:
        new_ids = self.collect_rules()

        if new_ids is None:
            return False

        self.project.file_ids = new_ids
        self.project.save()

        return True


class FileIDsDialog(QW.QDialog):
    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project

        self.setWindowTitle("File ID rules")
        self.setWindowIcon(_icon("file_ids"))
        self.resize(680, 420)

        v = QW.QVBoxLayout(self)
        self._editor = FileIDsEditorWidget(project, self)
        v.addWidget(self._editor)

        b_add, b_del = self._editor.detach_action_buttons()

        btns = QW.QHBoxLayout()
        btns.addWidget(b_add)
        btns.addWidget(b_del)
        btns.addStretch(1)

        b_save = QW.QPushButton("Save && close")
        b_save.clicked.connect(self._on_save)

        b_cancel = QW.QPushButton("Cancel")
        b_cancel.clicked.connect(self.reject)
        _T.style_cancel_button(b_cancel)

        btns.addWidget(b_save)
        btns.addWidget(b_cancel)
        v.addLayout(btns)

    def _on_save(self):
        if self._editor.apply_to_project():
            self.accept()
