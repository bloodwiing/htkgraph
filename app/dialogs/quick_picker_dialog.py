from __future__ import annotations

from difflib import SequenceMatcher

from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QKeyEvent


class QuickPickerDialog(QW.QDialog):
    def __init__(
        self,
        items: list[tuple[str, object]],
        *,
        parent: QW.QWidget | None = None,
        title: str = "Pick",
        placeholder: str = "Type to search...",
        initial_value: object | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(360, 320)

        self._items = list(items)
        self._chosen: object | None = None

        v = QW.QVBoxLayout(self)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(8)

        self._edit = QW.QLineEdit()
        self._edit.setPlaceholderText(placeholder)
        self._edit.textChanged.connect(self._refresh_list)
        self._edit.installEventFilter(self)
        v.addWidget(self._edit)

        self._list = QW.QListWidget()
        self._list.itemActivated.connect(self._on_activate)
        self._list.itemDoubleClicked.connect(self._on_activate)
        v.addWidget(self._list, 1)

        self._refresh_list("")

        if initial_value is not None:
            for i in range(self._list.count()):
                if self._list.item(i).data(Qt.UserRole) == initial_value:
                    self._list.setCurrentRow(i)
                    break
        elif self._list.count() > 0:
            self._list.setCurrentRow(0)

        self._edit.setFocus()

    # ---- behaviour ----

    def _score(self, query: str, label: str) -> float:
        q = query.lower()
        s = label.lower()

        ratio = SequenceMatcher(None, q, s).ratio()
        bonus = 1.0 if q and q in s else 0.0
        prefix_bonus = 0.5 if q and s.startswith(q) else 0.0

        return ratio + bonus + prefix_bonus

    def _refresh_list(self, query: str) -> None:
        self._list.clear()

        q = (query or "").strip()

        if q:
            ranked = sorted(
                self._items,
                key=lambda lv: self._score(q, lv[0]),
                reverse=True,
            )
        else:
            ranked = sorted(self._items, key=lambda lv: lv[0].lower())

        for label, value in ranked:
            it = QW.QListWidgetItem(label)
            it.setData(Qt.UserRole, value)
            self._list.addItem(it)

        if self._list.count() > 0:
            self._list.setCurrentRow(0)

    def _on_activate(self, item: QW.QListWidgetItem) -> None:
        self._chosen = item.data(Qt.UserRole)
        self.accept()

    def eventFilter(self, obj: "QtCore.QObject", event: "QtCore.QEvent"):
        if obj is self._edit and event.type() == QEvent.KeyPress:
            assert isinstance(event, QKeyEvent)
            key = event.key()

            if key in (Qt.Key_Down, Qt.Key_Up):
                cur = self._list.currentRow()

                if key == Qt.Key_Down:
                    cur = min(self._list.count() - 1, cur + 1)
                else:
                    cur = max(0, cur - 1)

                self._list.setCurrentRow(cur)
                return True

            if key in (Qt.Key_Return, Qt.Key_Enter):
                item = self._list.currentItem()

                if item is not None:
                    self._on_activate(item)

                return True

        return super().eventFilter(obj, event)

    # ---- public API ----

    @classmethod
    def pick(
        cls,
        items: list[tuple[str, object]],
        *,
        parent: QW.QWidget | None = None,
        title: str = "Pick",
        placeholder: str = "Type to search...",
        initial_value: object | None = None,
    ) -> object | None:
        dlg = cls(
            items,
            parent=parent,
            title=title,
            placeholder=placeholder,
            initial_value=initial_value,
        )

        if dlg.exec() == cls.Accepted:
            return dlg._chosen

        return None
