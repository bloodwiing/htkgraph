from __future__ import annotations

import time

from PySide6 import QtGui as QG
from PySide6 import QtCore as QC
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal, QSize, QTimer

from .. import theme as _T
from ..core.model import (
    Project,
    BuildState,
    NodeKind,
    TestState,
)


# synthetic effective-state buckets - order drives the Status view's group order, errors first
EFF_BUILD_ERROR  = "build_error"
EFF_TEST_ERROR   = "test_error"
EFF_BUILDING     = "building"
EFF_TESTING      = "testing"
EFF_QUEUED_BUILD = "queued_build"
EFF_QUEUED_TEST  = "queued_test"
EFF_OK           = "ok"
EFF_STALE        = "stale"
EFF_NEW          = "new"
EFF_MANUAL       = "manual"

EFF_ORDER = [
    EFF_BUILD_ERROR,
    EFF_TEST_ERROR,
    EFF_BUILDING,
    EFF_TESTING,
    EFF_QUEUED_BUILD,
    EFF_QUEUED_TEST,
    EFF_OK,
    EFF_STALE,
    EFF_NEW,
    EFF_MANUAL,
]

EFF_LABELS = {
    EFF_BUILD_ERROR:  "Build error",
    EFF_TEST_ERROR:   "Test error",
    EFF_BUILDING:     "Building",
    EFF_TESTING:      "Testing",
    EFF_QUEUED_BUILD: "Queued (build)",
    EFF_QUEUED_TEST:  "Queued (test)",
    EFF_OK:           "OK",
    EFF_STALE:        "OK (stale)",
    EFF_NEW:          "New",
    EFF_MANUAL:       "Manual",
}

EFF_COLORS = {
    EFF_BUILD_ERROR:  _T.STATUS_FAILED,
    EFF_TEST_ERROR:   _T.STATUS_TEST_FAILED,
    EFF_BUILDING:     _T.STATUS_RUNNING,
    EFF_TESTING:      _T.STATUS_TESTING,
    EFF_QUEUED_BUILD: _T.STATUS_QUEUED,
    EFF_QUEUED_TEST:  _T.STATUS_TEST_QUEUED,
    EFF_OK:           _T.STATUS_OK,
    EFF_STALE:        _T.STATUS_OK_STALE,
    EFF_NEW:          _T.STATUS_NEW,
    EFF_MANUAL:       _T.STATUS_MANUAL,
}


def effective_state(build_state: str, test_state: str) -> str:
    """
    reduces (build, test) into the single bucket the Status view groups by.
    build errors trump test errors trump in-flight, OK_STALE stays separate from OK
    """
    if build_state == BuildState.FAILED:
        return EFF_BUILD_ERROR
    if test_state == TestState.FAILED:
        return EFF_TEST_ERROR
    if build_state == BuildState.RUNNING:
        return EFF_BUILDING
    if test_state == TestState.RUNNING:
        return EFF_TESTING
    if build_state == BuildState.QUEUED:
        return EFF_QUEUED_BUILD
    if test_state == TestState.QUEUED:
        return EFF_QUEUED_TEST
    if build_state == BuildState.OK_STALE:
        return EFF_STALE
    if build_state == BuildState.OK:
        return EFF_OK
    if build_state == BuildState.MANUAL:
        return EFF_MANUAL

    return EFF_NEW


_dot_cache: dict[tuple[str, int], QG.QIcon] = {}


def _circle_icon(color_hex: str, size: int = 12) -> QG.QIcon:
    key = (color_hex, size)
    cached = _dot_cache.get(key)
    if cached is not None:
        return cached

    pm = QG.QPixmap(size, size)
    pm.fill(Qt.transparent)

    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)
    p.setBrush(QG.QBrush(QG.QColor(color_hex)))
    p.setPen(QG.QPen(QG.QColor(0, 0, 0, 80), 1))
    p.drawEllipse(1, 1, size - 2, size - 2)
    p.end()

    icon = QG.QIcon(pm)
    _dot_cache[key] = icon

    return icon


NODE_ID_ROLE   = Qt.UserRole + 1
TIMESTAMP_ROLE = Qt.UserRole + 2
IS_GROUP_ROLE  = Qt.UserRole + 3

# marks a row as the "you've already seen everything below this" line - delegate paints it as a thin red rule
IS_UNREAD_DIVIDER_ROLE = Qt.UserRole + 4


_DIVIDER_LINE_COLOR = QG.QColor("#d65f5f")


class _DividerAwareDelegate(QW.QStyledItemDelegate):
    def paint(self, painter: QG.QPainter, option: "QW.QStyleOptionViewItem", index: "QC.QModelIndex"):
        if index.data(IS_UNREAD_DIVIDER_ROLE):
            painter.save()
            try:
                painter.setRenderHint(QG.QPainter.Antialiasing, False)
                painter.setPen(QG.QPen(_DIVIDER_LINE_COLOR, 1))

                r = option.rect
                y = r.center().y()
                painter.drawLine(r.left() + 4, y, r.right() - 4, y)
            finally:
                painter.restore()
            return

        super().paint(painter, option, index)


class StateEventsView(QW.QWidget):
    node_focus_requested = Signal(str)

    TIME_LOG_LIMIT = 5000

    def __init__(self, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self._project = None

        # chronological log: (event_index, timestamp, node_id, node_path, eff_state, label)
        self._events: list[tuple[int, float, str, str, str, str]] = []

        # snapshot of collapsed groups so a refresh doesn't fold open ones back closed
        self._collapsed_groups: set[str] = set()

        # _seen_floor: monotonic event-count at last UNFOCUS, -1 means never-left (no divider yet)
        self._total_event_count: int = 0
        self._seen_floor: int = -1
        self._unread_has_error: bool = False

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(2, 2, 2, 2)
        outer.setSpacing(4)

        # ---- splitter ----

        splitter = QW.QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(6)

        # ---- time pane ----

        time_wrap = QW.QFrame()
        tw = QW.QVBoxLayout(time_wrap)
        tw.setContentsMargins(0, 0, 0, 0)
        tw.setSpacing(2)

        time_header = QW.QLabel("Time")
        time_header.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; font-weight: bold; padding: 0 4px;"
        )
        tw.addWidget(time_header)

        self._time_tree = self._make_tree()
        tw.addWidget(self._time_tree, 1)
        splitter.addWidget(time_wrap)

        # ---- status pane ----

        status_wrap = QW.QFrame()
        sw = QW.QVBoxLayout(status_wrap)
        sw.setContentsMargins(0, 0, 0, 0)
        sw.setSpacing(2)

        status_header = QW.QLabel("Status")
        status_header.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; font-weight: bold; padding: 0 4px;"
        )
        sw.addWidget(status_header)

        self._status_tree = self._make_tree()
        sw.addWidget(self._status_tree, 1)
        splitter.addWidget(status_wrap)

        # 50/50 enforced on first show, subsequent shows respect user drags
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        self._splitter = splitter
        self._splitter_needs_initial_split = True
        outer.addWidget(splitter, 1)

    def showEvent(self, event: QG.QShowEvent) -> None:
        super().showEvent(event)

        if not getattr(self, "_splitter_needs_initial_split", False):
            return

        splitter = getattr(self, "_splitter", None)
        if splitter is None:
            return

        total = splitter.width()
        if total <= 0:
            # splitter hasn't been laid out yet, try on the next loop tick
            QTimer.singleShot(0, self._force_equal_split)
            return

        self._force_equal_split()

    def _force_equal_split(self) -> None:
        splitter = getattr(self, "_splitter", None)
        if splitter is None:
            return

        total = splitter.width()
        if total <= 0:
            return

        half = total // 2
        splitter.setSizes([half, total - half])
        self._splitter_needs_initial_split = False

    def _make_tree(self) -> QW.QTreeWidget:
        tree = QW.QTreeWidget()
        tree.setHeaderHidden(True)
        tree.setRootIsDecorated(True)
        tree.setIndentation(14)

        # uniform-row-heights would stretch the 4px divider rows up to event-row height
        tree.setUniformRowHeights(False)
        tree.setIconSize(QSize(12, 12))
        tree.setStyleSheet(
            f"QTreeWidget {{ background: {_T.BG_INPUT}; "
            f"border: 1px solid {_T.BORDER}; }}"
        )
        tree.setItemDelegate(_DividerAwareDelegate(tree))

        # single-click selects only, double-click and Enter focus the canvas node
        tree.itemDoubleClicked.connect(self._on_item_activated)
        tree.itemActivated.connect(self._on_item_activated)
        tree.itemExpanded.connect(self._on_group_expanded)
        tree.itemCollapsed.connect(self._on_group_collapsed)

        return tree

    # ---- public API ----

    def set_project(self, project: Project | None) -> None:
        self._project = project

        self._events.clear()
        self._collapsed_groups.clear()
        self._total_event_count = 0
        self._seen_floor = -1
        self._unread_has_error = False

        self._refresh()

    def record_event(
        self,
        node_id: str,
        old_build: str,
        old_test: str,
        new_build: str,
        new_test: str,
    ) -> None:
        if self._project is None:
            return

        node = self._project.nodes.get(node_id)
        if node is None:
            return

        eff = effective_state(new_build, new_test)

        # only the field that actually changed is shown, both lines when a queued->running resets test phase
        bits: list[str] = []
        if old_build != new_build:
            bits.append(f"build {old_build} -> {new_build}")
        if old_test != new_test:
            bits.append(f"test {old_test} -> {new_test}")
        if not bits:
            bits.append(f"build {new_build}, test {new_test}")
        label = "  |  ".join(bits)

        self._total_event_count += 1

        # snapshot node.path at event time so a later rename doesn't rewrite the historical row
        self._events.append((
            self._total_event_count,
            time.time(),
            node_id,
            node.path,
            eff,
            label,
        ))

        # trim from the front so the oldest rows go first
        if len(self._events) > self.TIME_LOG_LIMIT:
            del self._events[: len(self._events) - self.TIME_LOG_LIMIT]

        # errors are sticky within the unread window so the tab indicator stays red even after benign events
        if (self._seen_floor >= 0
                and self._total_event_count > self._seen_floor
                and eff in (EFF_BUILD_ERROR, EFF_TEST_ERROR)):
            self._unread_has_error = True

        self._refresh()

    def mark_left(self) -> None:
        # snap seen-floor forward when the user UNFOCUSES the tab, so the divider lines up next time they return
        self._seen_floor = self._total_event_count
        self._unread_has_error = False
        self._refresh()

    def unread_indicator(self) -> str:
        if self._seen_floor < 0:
            return "idle"
        if self._unread_has_error:
            return "error"
        if self._total_event_count > self._seen_floor:
            return "activity"
        return "idle"

    def refresh_status(self) -> None:
        if self._project is None:
            return

        self._status_tree.clear()
        self._render_status()

    def clear_timeline(self) -> None:
        self._events.clear()
        self._refresh()

    # ---- rendering ----

    def _refresh(self) -> None:
        self._time_tree.clear()
        self._status_tree.clear()

        if self._project is None:
            return

        self._render_time()
        self._render_status()

    def _render_time(self) -> None:
        # newest first, divider lands AFTER the oldest unread event (rendered last since we walk newest->oldest)
        seen_floor = self._seen_floor

        boundary_index: int | None = None
        if (seen_floor >= 0
                and self._total_event_count > seen_floor
                and self._events):
            boundary_index = seen_floor + 1

        for ev_idx, ts, node_id, name, eff, label in reversed(self._events):
            stamp = time.strftime("%H:%M:%S", time.localtime(ts))
            text = f"{stamp}   {name}   |   {label}"

            it = QW.QTreeWidgetItem([text])
            it.setIcon(0, _circle_icon(EFF_COLORS.get(eff, _T.FG_MUTED)))
            it.setData(0, NODE_ID_ROLE, node_id)
            it.setData(0, TIMESTAMP_ROLE, ts)
            self._time_tree.addTopLevelItem(it)

            if boundary_index is not None and ev_idx == boundary_index:
                self._time_tree.addTopLevelItem(self._make_unread_divider())
                boundary_index = None

    def _make_unread_divider(self) -> QW.QTreeWidgetItem:
        sep = QW.QTreeWidgetItem([""])
        sep.setData(0, IS_UNREAD_DIVIDER_ROLE, True)
        sep.setSizeHint(0, QSize(0, 4))

        # non-selectable / disabled so keyboard nav steps over it and stray clicks don't activate it
        sep.setFlags(Qt.NoItemFlags)

        return sep

    def _render_status(self) -> None:
        # group-output nodes have no meaningful build/test cycle, exclude them
        buckets: dict[str, list] = {k: [] for k in EFF_ORDER}

        for n in self._project.nodes.values():
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue
            eff = effective_state(n.build_state, n.test_state)
            buckets.setdefault(eff, []).append(n)

        for eff in EFF_ORDER:
            nodes = buckets.get(eff, [])
            if not nodes:
                continue

            label = EFF_LABELS.get(eff, eff)
            header = QW.QTreeWidgetItem([f"{label}  ({len(nodes)})"])
            header.setIcon(0, _circle_icon(EFF_COLORS.get(eff, _T.FG_MUTED)))
            header.setData(0, IS_GROUP_ROLE, eff)

            font = header.font(0)
            font.setBold(True)
            header.setFont(0, font)

            self._status_tree.addTopLevelItem(header)

            # sort by path so same-named nodes in different groups land next to their siblings
            for n in sorted(nodes, key=lambda x: x.path.lower()):
                child = QW.QTreeWidgetItem([n.path])
                child.setIcon(0, _circle_icon(EFF_COLORS.get(eff, _T.FG_MUTED)))
                child.setData(0, NODE_ID_ROLE, n.id)
                header.addChild(child)

            # restore prior collapse state, default to expanded so the user sees the graph at a glance
            if eff in self._collapsed_groups:
                header.setExpanded(False)
            else:
                header.setExpanded(True)

    # ---- event handlers ----

    def _on_item_activated(self, item: QW.QTreeWidgetItem, _column: int = 0) -> None:
        if item is None:
            return

        node_id = item.data(0, NODE_ID_ROLE)
        if not node_id:
            return

        self.node_focus_requested.emit(str(node_id))

    def _on_group_collapsed(self, item: QW.QTreeWidgetItem) -> None:
        eff = item.data(0, IS_GROUP_ROLE)
        if eff:
            self._collapsed_groups.add(str(eff))

    def _on_group_expanded(self, item: QW.QTreeWidgetItem) -> None:
        eff = item.data(0, IS_GROUP_ROLE)
        if eff:
            self._collapsed_groups.discard(str(eff))
