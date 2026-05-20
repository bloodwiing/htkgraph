from __future__ import annotations

import re

from difflib import SequenceMatcher

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QKeyEvent

from .. import theme as _T
from ..core.model import Project, CommandSet, Interpreter
from ..widgets.code_editor import CompletingCodeEdit
from ..widgets.icons import app_icon as _icon


NONE_SENTINEL = "__none__"
CREATE_SENTINEL_PREFIX = "__create__:"

# fuzzy score below which we treat the query as "no good match"
# and surface the Create suggestion at the bottom
_NO_MATCH_THRESHOLD = 0.55

_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_\- ]*$")


class QuickSetPickerDialog(QW.QDialog):

    def __init__(
        self,
        project: Project,
        *,
        kind: str,
        initial_id: str | None = None,
        selected_node_ids: list[str] | None = None,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self.project = project
        self.kind = kind
        self._selected_ids = list(selected_node_ids or [])
        self._created_id: str | None = None

        self.chosen_id: str | None = None
        self._rendering_preview = False
        self._suppress_current_changed = False

        is_test = kind == "test"
        sets_label = "test set" if is_test else "build set"
        n_sel = len(self._selected_ids)

        self.setWindowTitle(
            f"Pick {sets_label} for {n_sel} selected node(s)"
        )
        self.setWindowIcon(_icon("test_sets" if is_test else "build_sets"))
        self.resize(960, 560)

        # node -> set id, used for the per-set "(n) used" count
        attr = "test_set" if is_test else "command_set"
        self._set_use_counts: dict[str, int] = {}

        for nid in self._selected_ids:
            n = project.nodes.get(nid)

            if n is None:
                continue

            sid = getattr(n, attr, None) or ""

            if sid:
                self._set_use_counts[sid] = self._set_use_counts.get(sid, 0) + 1

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        split = QW.QSplitter(Qt.Horizontal)
        outer.addWidget(split, 1)

        # ---- left: search + list ----

        left = QW.QWidget()
        lv = QW.QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)

        self._edit = QW.QLineEdit()
        self._edit.setPlaceholderText(
            f"Type to search {sets_label}s, or +name to create…"
        )
        self._edit.textChanged.connect(self._refresh_list)
        self._edit.installEventFilter(self)
        lv.addWidget(self._edit)

        self._list = QW.QListWidget()
        self._list.itemActivated.connect(self._on_activate)
        self._list.itemDoubleClicked.connect(self._on_activate)
        self._list.currentItemChanged.connect(self._on_current_changed)
        lv.addWidget(self._list, 1)

        split.addWidget(left)

        # ---- right: preview ----

        right = QW.QWidget()
        rv = QW.QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(6)

        self._preview_title = QW.QLabel("")
        self._preview_title.setStyleSheet(
            f"color: {_T.FG_PRIMARY}; font-weight: 600; font-size: 13px;"
        )
        rv.addWidget(self._preview_title)

        self._preview_meta = QW.QLabel("")
        self._preview_meta.setWordWrap(True)
        self._preview_meta.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        rv.addWidget(self._preview_meta)

        self._preview_body = CompletingCodeEdit()
        self._preview_body.setReadOnly(True)
        self._preview_body.set_show_line_numbers(True)
        self._preview_body.set_interpreter(Interpreter.WSL_BASH)

        # the completer keeps subscribing to document mutations; under
        # rapid setPlainText churn from preview switching that's been
        # observed to crash inside Qt6Widgets, so detach it
        self._preview_body.set_known_ids([])
        self._preview_body._completer.setWidget(None)
        self._preview_body._completer.popup().hide()

        rv.addWidget(self._preview_body, 1)

        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([320, 640])

        # ---- bottom: action row ----

        actions = QW.QHBoxLayout()
        actions.setSpacing(6)

        b_cancel = QW.QPushButton("Cancel")
        b_cancel.clicked.connect(self.reject)
        _T.style_cancel_button(b_cancel)

        b_apply = QW.QPushButton("Apply")
        b_apply.setDefault(True)
        b_apply.clicked.connect(self._on_apply_clicked)

        actions.addStretch(1)
        actions.addWidget(b_cancel)
        actions.addWidget(b_apply)

        outer.addLayout(actions)

        self._refresh_list("")
        self._select_initial(initial_id)
        self._edit.setFocus()

    # ---- list / preview plumbing ----

    def _store(self) -> dict[str, CommandSet]:
        return (
            self.project.test_sets if self.kind == "test"
            else self.project.command_sets
        )

    def _format_label(self, name: str, set_id: str) -> str:
        n = self._set_use_counts.get(set_id, 0)
        return f"{name} ({n})"

    def _entries(self) -> list[tuple[str, str]]:
        """plain (label, value) pairs, no search-driven entries here."""
        out: list[tuple[str, str]] = [("(none)", NONE_SENTINEL)]

        for cs in sorted(self._store().values(), key=lambda c: c.name.lower()):
            out.append((self._format_label(cs.name, cs.id), cs.id))

        return out

    def _score(self, query: str, label: str) -> float:
        q = query.lower()
        s = label.lower()

        ratio = SequenceMatcher(None, q, s).ratio()
        bonus = 1.0 if q and q in s else 0.0
        prefix = 0.5 if q and s.startswith(q) else 0.0

        return ratio + bonus + prefix

    def _refresh_list(self, query: str = "") -> None:
        # rebuild atomically: each setCurrentRow + interim insertion would
        # otherwise fire currentItemChanged and rerun the preview pipeline
        # mid-rebuild, which has been observed to crash Qt under fast typing
        self._suppress_current_changed = True
        self._list.blockSignals(True)

        try:
            self._populate_list(query)

        finally:
            self._list.blockSignals(False)
            self._suppress_current_changed = False

        # single deferred preview update for the final current row
        QC.QTimer.singleShot(0, self._fire_current_preview)

    def _populate_list(self, query: str) -> None:
        self._list.clear()

        q = (query or "").strip()

        # explicit "+name" -> only show the Create suggestion, nothing else
        if q.startswith("+"):
            new_name = q[1:].strip()

            if new_name:
                it = self._make_create_item(new_name)
                self._list.addItem(it)

            else:
                placeholder = QW.QListWidgetItem("Type a name after '+'…")
                placeholder.setForeground(QG.QBrush(QG.QColor(_T.FG_MUTED)))
                placeholder.setFlags(Qt.NoItemFlags)
                self._list.addItem(placeholder)

            if self._list.count() > 0:
                self._list.setCurrentRow(0)

            return

        items = self._entries()

        if q:
            scored = [
                (self._score(q, label), label, value)
                for label, value in items
                if value != NONE_SENTINEL
            ]
            scored.sort(key=lambda t: -t[0])

            ranked = [(label, value) for _s, label, value in scored]
            top_score = scored[0][0] if scored else 0.0

            # keep (none) at the bottom while searching so it doesn't outrank matches
            ranked.append(("(none)", NONE_SENTINEL))

            no_good_match = top_score < _NO_MATCH_THRESHOLD
            taken_names = {cs.name.lower() for cs in self._store().values()}

            if no_good_match and q.lower() not in taken_names:
                ranked.insert(0, ("__create_suggest__", q))

        else:
            ranked = items

        for label, value in ranked:
            if label == "__create_suggest__":
                self._list.addItem(self._make_create_item(value))
                continue

            it = QW.QListWidgetItem(label)
            it.setData(Qt.UserRole, value)

            if value == NONE_SENTINEL:
                it.setForeground(QG.QBrush(QG.QColor(_T.FG_MUTED)))

            self._list.addItem(it)

        if self._list.count() > 0:
            self._list.setCurrentRow(0)

    def _make_create_item(self, new_name: str) -> QW.QListWidgetItem:
        sets_label = "test set" if self.kind == "test" else "build set"

        it = QW.QListWidgetItem(f"+ Create {sets_label} '{new_name}'")
        it.setData(Qt.UserRole, CREATE_SENTINEL_PREFIX + new_name)
        it.setForeground(QG.QBrush(QG.QColor(_T.ACCENT_HOVER)))

        return it

    def _select_initial(self, initial_id: str | None) -> None:
        target = initial_id or NONE_SENTINEL

        for i in range(self._list.count()):
            if self._list.item(i).data(Qt.UserRole) == target:
                self._list.setCurrentRow(i)
                return

    def _on_current_changed(
        self,
        cur: QW.QListWidgetItem | None,
        _prev: QW.QListWidgetItem | None,
    ) -> None:
        if self._suppress_current_changed:
            return

        self._fire_current_preview()

    def _fire_current_preview(self) -> None:
        if self._rendering_preview:
            return

        cur = self._list.currentItem()

        if cur is None:
            self._render_preview(None, create_name=None)
            return

        value = cur.data(Qt.UserRole)

        if value == NONE_SENTINEL:
            self._render_preview(None, create_name=None)
            return

        if isinstance(value, str) and value.startswith(CREATE_SENTINEL_PREFIX):
            self._render_preview(
                None,
                create_name=value[len(CREATE_SENTINEL_PREFIX):],
            )
            return

        cs = self._store().get(value)
        self._render_preview(cs, create_name=None)

    def _render_preview(
        self,
        cs: CommandSet | None,
        *,
        create_name: str | None,
    ) -> None:
        self._rendering_preview = True

        try:
            self._render_preview_inner(cs, create_name=create_name)

        finally:
            self._rendering_preview = False

    def _render_preview_inner(
        self,
        cs: CommandSet | None,
        *,
        create_name: str | None,
    ) -> None:
        if create_name is not None:
            sets_label = "test set" if self.kind == "test" else "build set"

            self._preview_title.setText(f"New {sets_label}: {create_name}")
            self._preview_meta.setText(
                "Pressing Apply creates this set (empty body) and opens "
                "the editor to fill it in."
            )
            self._preview_body.set_global_wrap("", "")
            self._preview_body.set_body_text("")

            return

        if cs is None:
            self._preview_title.setText("(no set selected)")
            self._preview_meta.setText(
                "Picking this clears the assignment on the selected nodes."
            )
            self._preview_body.set_global_wrap("", "")
            self._preview_body.set_body_text("")

            return

        self._preview_title.setText(cs.name or "(unnamed)")

        interp = cs.interpreter or Interpreter.WSL_BASH
        interp_label = (
            "WSL bash" if interp == Interpreter.WSL_BASH
            else "Windows cmd" if interp == Interpreter.WINDOWS_CMD
            else interp
        )

        meta_bits = [f"interpreter: {interp_label}"]

        if cs.lock:
            meta_bits.append(f"lock: {cs.lock}")

        if cs.description:
            meta_bits.append(cs.description.strip().replace("\n", " "))

        self._preview_meta.setText(" · ".join(meta_bits))

        prefix = (
            self.project.script_prefix.get(interp, "") or ""
            if cs.use_global_prefix else ""
        )
        suffix = (
            self.project.script_suffix.get(interp, "") or ""
            if cs.use_global_suffix else ""
        )

        self._preview_body.set_interpreter(interp)
        self._preview_body.set_global_wrap(prefix, suffix)
        self._preview_body.set_body_text(cs.body or "")

    # ---- actions ----

    def _on_activate(self, _item: QW.QListWidgetItem) -> None:
        self._on_apply_clicked()

    def _on_apply_clicked(self) -> None:
        item = self._list.currentItem()

        if item is None or not (item.flags() & Qt.ItemIsSelectable):
            self.reject()
            return

        value = item.data(Qt.UserRole)

        if isinstance(value, str) and value.startswith(CREATE_SENTINEL_PREFIX):
            new_name = value[len(CREATE_SENTINEL_PREFIX):].strip()

            if not self._create_set(new_name):
                return

            return

        self.chosen_id = "" if value == NONE_SENTINEL else value
        self.accept()

    def _create_set(self, name: str) -> bool:
        if not name:
            QW.QMessageBox.warning(self, "Empty name", "Pick a non-empty name.")
            return False

        if not _NAME_RE.match(name):
            QW.QMessageBox.warning(
                self,
                "Invalid name",
                "Use letters, digits, underscore, dash, or space; "
                "must start with an alphanumeric.",
            )
            return False

        sets_label = "test set" if self.kind == "test" else "build set"
        existing = {cs.name for cs in self._store().values()}

        if name in existing:
            QW.QMessageBox.warning(
                self,
                "Already exists",
                f"A {sets_label} named '{name}' already exists.",
            )
            return False

        cs = CommandSet(name=name, body="")
        self._store()[cs.id] = cs
        self._created_id = cs.id
        self.chosen_id = cs.id
        self.accept()

        return True

    def created_id(self) -> str | None:
        return self._created_id

    # ---- search box keyboard nav ----

    def eventFilter(self, obj: QC.QObject, event: QC.QEvent) -> bool:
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
                self._on_apply_clicked()
                return True

        return super().eventFilter(obj, event)
