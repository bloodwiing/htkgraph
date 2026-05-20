from __future__ import annotations

import hashlib
import re
import shutil

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt

from .. import theme as _T
from ..core import run_history
from ..core.model import (
    Project,
    NodeKind,
)
from ..core.utils import format_size as _format_size
from ..widgets.icons import app_icon as _icon
from ..widgets.inspector import CollapsibleGroupBox


# ---- size + path helpers ---------------------------------------------------


def _dir_size(path: Path) -> int:
    total = 0

    try:
        if not path.is_dir():
            return 0

        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size

            except OSError:
                continue

    except OSError:
        return total

    return total


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0

    except OSError:
        return 0


def _normalize_set_body(body: str) -> str:
    """
    canonical form for dup detection so trivial whitespace differences match.
    """
    if not body:
        return ""

    lines = [ln.rstrip() for ln in body.splitlines()]

    while lines and not lines[0]:
        lines.pop(0)

    while lines and not lines[-1]:
        lines.pop()

    return "\n".join(lines)


def _count_loc(body: str) -> int:
    if not body:
        return 0

    return sum(1 for ln in body.splitlines() if ln.strip())


def _safe_obj_id(text: str) -> str:
    # Qt QSS ID
    if not text:
        return "empty"

    return hashlib.md5(text.encode("utf-8")).hexdigest()[:12]


# ---- module constants ------------------------------------------------------


# runtime-injected placeholders, not user-defined File IDs
_ID_BUILTINS = frozenset({"NODE_DIR", "NODE_NAME", "PROJECT_DIR", "SHARED_DIR"})


# beyond this many files per folder we collapse to a "(N files)" summary row
_FILES_PER_DIR_LIMIT = 50


# distinct from accent amber so it doesn't read as a dangling-files marker
_FUTURE_SIZE_COLOR = "#7aa9c4"


_DOT_TRACK_LEN = 5


class _TreeKind:
    """
    classifier tag per tree entry; drives icon, Type label, and child classifier.
    """
    ROOT          = "root"
    SYSTEM_GLOBAL = "system_global"
    SYSTEM_SHARED = "system_shared"
    GROUP         = "group"
    NODE          = "node"
    NODE_TM       = "node_tm"
    NODE_TM_REV   = "node_tm_rev"
    NODE_INNER    = "node_inner"
    OUTPUT_FILE   = "output_file"
    PROJECT_FILE  = "project_file"
    INTERNAL      = "internal"
    DANGLING_DIR  = "dangling_dir"
    DANGLING_FILE = "dangling_file"
    REGULAR_DIR   = "regular_dir"
    REGULAR_FILE  = "regular_file"
    SUMMARY       = "summary"


_KIND_LABEL: dict[str, str] = {
    _TreeKind.ROOT:          "Project",
    _TreeKind.SYSTEM_GLOBAL: "Global",
    _TreeKind.SYSTEM_SHARED: "Shared",
    _TreeKind.GROUP:         "Group",
    _TreeKind.NODE:          "Node",
    _TreeKind.NODE_TM:       "Time machine",
    _TreeKind.NODE_TM_REV:   "Revision",
    _TreeKind.NODE_INNER:    "",
    _TreeKind.OUTPUT_FILE:   "Output",
    _TreeKind.PROJECT_FILE:  "Project file",
    _TreeKind.INTERNAL:      "Internal",
    _TreeKind.DANGLING_DIR:  "Dangling",
    _TreeKind.DANGLING_FILE: "Dangling",
    _TreeKind.REGULAR_DIR:   "",
    _TreeKind.REGULAR_FILE:  "",
    _TreeKind.SUMMARY:       "",
}


_KIND_ICON: dict[str, str] = {
    _TreeKind.ROOT:          "open_folder",
    _TreeKind.SYSTEM_GLOBAL: "globals",
    _TreeKind.SYSTEM_SHARED: "shared_folder",
    _TreeKind.GROUP:         "groups",
    _TreeKind.NODE:          "node",
    _TreeKind.NODE_TM:       "time_machine",
    _TreeKind.NODE_TM_REV:   "history",
    _TreeKind.NODE_INNER:    "open_folder",
    _TreeKind.OUTPUT_FILE:   "output",
    _TreeKind.PROJECT_FILE:  "settings",
    _TreeKind.INTERNAL:      "metadata",
    _TreeKind.DANGLING_DIR:  "remove",
    _TreeKind.DANGLING_FILE: "remove",
    _TreeKind.REGULAR_DIR:   "open_folder",
    _TreeKind.REGULAR_FILE:  "",
    _TreeKind.SUMMARY:       "",
}


# folder kinds that flip between open/closed icons; kind-specific icons stay put
_KIND_ICON_CLOSED: dict[str, str] = {
    _TreeKind.ROOT:        "closed_folder",
    _TreeKind.NODE_INNER:  "closed_folder",
    _TreeKind.REGULAR_DIR: "closed_folder",
}


# QTreeWidgetItem.data() roles; offset from Qt.UserRole to avoid colliding with built-ins
_KIND_ROLE         = Qt.UserRole
_SIZE_ROLE         = Qt.UserRole + 1
_FUTURE_DELTA_ROLE = Qt.UserRole + 2
_DOT_POS_ROLE      = Qt.UserRole + 3
_DOT_DIR_ROLE      = Qt.UserRole + 4
# -1 = listing not yet seen; N = N child dirs still pending; 0 = subtree fully walked
_PENDING_ROLE      = Qt.UserRole + 5
# distinguishes "row is queued red" from "ancestor whose future-size blue should revert"
_MARKED_ROLE       = Qt.UserRole + 6


# ---- per-row info structs --------------------------------------------------


@dataclass
class _DanglingRowInfo:
    rel_path: str
    is_dir: bool
    size: int
    file_count: int = 0


@dataclass
class _ScanContext:
    """
    tells the classifier which hierarchy level a dir's children sit at.
    """
    level: str  # 'root' / 'group' / 'node' / 'tm' / 'dangling' / 'generic'
    group_name: str = ""
    node_id: str = ""
    gen_set: set = field(default_factory=set)
    # _DanglingRowInfo when we're inside a dangling subtree, else None
    dangling_info: object = None


@dataclass
class _ScanTask:
    path: Path
    item: object  # QTreeWidgetItem we're filling
    context: _ScanContext


# ---- background filesystem walker ------------------------------------------


class _ScanWorker(QC.QObject):
    """
    walks the project tree off-thread, emitting one signal per directory.
    """

    directory_listed = QC.Signal(object)  # {"path": str, "dirs": [...], "files": [...]}
    scan_finished = QC.Signal()

    def __init__(self, root: Path):
        super().__init__()
        self._root = root
        self._cancelled = False

    @QC.Slot()
    def stop(self) -> None:
        self._cancelled = True

    @QC.Slot()
    def run(self) -> None:
        try:
            self._walk(self._root)

        finally:
            self.scan_finished.emit()

    def _walk(self, path: Path) -> None:
        if self._cancelled:
            return

        try:
            entries = list(path.iterdir())

        except OSError:
            self.directory_listed.emit(
                {
                    "path": str(path),
                    "dirs": [],
                    "files": [],
                }
            )
            return

        dirs: list[str] = []
        files: list[tuple[str, int]] = []

        for child in entries:
            if self._cancelled:
                return

            try:
                if child.is_dir():
                    dirs.append(str(child))
                else:
                    try:
                        sz = child.stat().st_size

                    except OSError:
                        sz = 0

                    files.append((str(child), sz))

            except OSError:
                continue

        dirs.sort(key=str.lower)
        files.sort(key=lambda t: t[0].lower())

        self.directory_listed.emit(
            {
                "path": str(path),
                "dirs": dirs,
                "files": files,
            }
        )

        # DFS so a parent's signal always lands before its descendants' -
        # main-thread handler relies on the parent tree item existing first
        for d in dirs:
            if self._cancelled:
                return

            self._walk(Path(d))


# ---- ID extraction + branch svg helpers ------------------------------------


def _extract_id_refs(text: str) -> set[str]:
    """
    {ID} and [ID] refs found in a body, minus builtins so unused reads as unused.
    """
    if not text:
        return set()

    found: set[str] = set()

    for m in re.finditer(r"\{([A-Z_][A-Z0-9_]*)\}", text):
        name = m.group(1)

        if name not in _ID_BUILTINS:
            found.add(name)

    for m in re.finditer(r"\[([A-Z_][A-Z0-9_]*)\]", text):
        found.add(m.group(1))

    return found


_RESOURCE_DIR = Path(__file__).resolve().parent.parent / "resources"


def _arrow_svg_path(name: str) -> str:
    return str(_RESOURCE_DIR / name).replace("\\", "/")


def _open_branch_svg() -> str:
    return _arrow_svg_path("arrow_down.svg")


def _closed_branch_svg() -> str:
    """
    synthesise a right-pointing arrow on demand; we only ship up + down.
    """
    out = _RESOURCE_DIR / "arrow_right_cleanup.svg"

    if not out.exists():
        try:
            out.write_text(
                '''\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" fill="#e8e4dc">
  <polygon points="2,1 8,5 2,9"/>
</svg>
''',
                encoding="utf-8",
            )

        except OSError:
            # read-only install - fall back to the up-arrow rather than
            # leaving the branch glyph blank
            return _arrow_svg_path("arrow_up.svg")

    return _arrow_svg_path("arrow_right_cleanup.svg")


def _annotations_overlap(a, b) -> bool:
    """
    heuristic dup check between two Comments: rect-intersection for boxes,
    origin distance for plain text.
    """
    a_box = a.w > 0 and a.h > 0
    b_box = b.w > 0 and b.h > 0

    if a_box and b_box:
        ax2 = a.x + a.w
        ay2 = a.y + a.h
        bx2 = b.x + b.w
        by2 = b.y + b.h

        if ax2 <= b.x or bx2 <= a.x or ay2 <= b.y or by2 <= a.y:
            return False

        ow = min(ax2, bx2) - max(a.x, b.x)
        oh = min(ay2, by2) - max(a.y, b.y)

        overlap = ow * oh
        smaller = max(min(a.w * a.h, b.w * b.h), 1.0)

        return overlap / smaller >= 0.30

    dx = a.x - b.x
    dy = a.y - b.y

    return (dx * dx + dy * dy) ** 0.5 < 40.0


def _color_dot_pixmap(color_hex: str, size: int = 12) -> QG.QPixmap:
    pm = QG.QPixmap(size, size)
    pm.fill(Qt.transparent)

    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)
    p.setBrush(QG.QBrush(QG.QColor(color_hex or "#888888")))
    p.setPen(QG.QPen(QG.QColor("#1a1a1a"), 1))
    p.drawEllipse(1, 1, size - 2, size - 2)
    p.end()

    return pm


def _sort_indicator_pixmap(
    state: str,
    w: int = 9,
    h: int = 14,
) -> QG.QPixmap:
    """
    sort-direction badge: two stacked triangles. when state is 'asc' the
    top triangle is accent-coloured and the bottom one is dim; when 'desc'
    they swap; when 'none' both stay dim and the column reads as merely sortable
    """
    pm = QG.QPixmap(w, h)
    pm.fill(Qt.transparent)

    p = QG.QPainter(pm)
    p.setRenderHint(QG.QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)

    dim = QG.QColor(_T.FG_MUTED)
    hot = QG.QColor(_T.ACCENT_HOVER)

    mid = h // 2

    # top triangle, tip up
    p.setBrush(QG.QBrush(hot if state == "asc" else dim))
    p.drawPolygon(
        QG.QPolygon(
            [
                QC.QPoint(w // 2, 1),
                QC.QPoint(0, mid - 2),
                QC.QPoint(w - 1, mid - 2),
            ]
        )
    )

    # bottom triangle, tip down
    p.setBrush(QG.QBrush(hot if state == "desc" else dim))
    p.drawPolygon(
        QG.QPolygon(
            [
                QC.QPoint(0, mid + 1),
                QC.QPoint(w - 1, mid + 1),
                QC.QPoint(w // 2, h - 2),
            ]
        )
    )

    p.end()

    return pm


# ---- sortable-column header widget -----------------------------------------


class _SortColumnButton(QW.QFrame):
    """
    clickable column header for the Nodes section; dialog owns the sort state.
    """

    clicked = QC.Signal()

    def __init__(
        self,
        label_text: str,
        key: str,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._key = key
        self._label_text = label_text
        self._state: str = "none"
        self._active: bool = False

        self.setCursor(Qt.PointingHandCursor)
        self.setObjectName(f"_sort_col_btn_{key}")

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(6, 4, 8, 4)
        h.setSpacing(6)

        self._lbl = QW.QLabel(label_text)
        self._lbl.setStyleSheet("background: transparent;")
        h.addWidget(self._lbl)

        self._indicator = QW.QLabel()
        self._indicator.setFixedSize(9, 14)
        self._indicator.setStyleSheet("background: transparent;")
        h.addWidget(self._indicator)

        h.addStretch(1)

        self._apply_style()

    def key(self) -> str:
        return self._key

    def set_state(self, state: str) -> None:
        # 'none' / 'asc' / 'desc'
        self._state = state
        self._active = state in ("asc", "desc")
        self._apply_style()

    def _apply_style(self) -> None:
        self._indicator.setPixmap(_sort_indicator_pixmap(self._state))

        # objectName-scoped to keep the border off the inner QLabel
        if self._active:
            self.setStyleSheet(
                f"""
                #{self.objectName()} {{
                    background: {_T.ACCENT_SOFT};
                    border: 1px solid {_T.ACCENT};
                    border-radius: 4px;
                }}
                #{self.objectName()}:hover {{
                    background: {_T.BG_HOVER};
                }}
            """
            )
            self._lbl.setStyleSheet(
                f"background: transparent; color: {_T.ACCENT_HOVER}; font-weight: 600;"
            )
        else:
            self.setStyleSheet(
                f"""
                #{self.objectName()} {{
                    background: {_T.BG_PANEL};
                    border: 1px solid {_T.BORDER_SOFT};
                    border-radius: 4px;
                }}
                #{self.objectName()}:hover {{
                    background: {_T.BG_HOVER};
                    border-color: {_T.BORDER};
                }}
            """
            )
            self._lbl.setStyleSheet(
                f"background: transparent; color: {_T.FG_SECONDARY}; font-weight: 600;"
            )

    def mousePressEvent(self, e: QG.QMouseEvent) -> None:
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
            e.accept()
            return

        super().mousePressEvent(e)


# mirror of MainWindow.PLACEHOLDER_COMMENT_TEXT
_PLACEHOLDER_ANNO_TEXT = "Your comment here..."


# ---- drag-select infrastructure --------------------------------------------


class _DragState:
    """
    shared sweep state: first cb sets target_state, the rest follow until release.
    """
    def __init__(self) -> None:
        self.target_state: bool | None = None


class _DragCheckBox(QW.QCheckBox):
    """
    checkbox that opts into the drag-select sweep.

    we bypass QAbstractButton's default press/release cycle (which only commits
    when release lands inside the widget) and grabMouse so move events keep
    flowing while the cursor wanders across other rows.
    """

    def __init__(
        self,
        state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)
        self._state = state

    def mousePressEvent(self, e: QG.QMouseEvent) -> None:
        if e.button() == Qt.LeftButton and self.isEnabled():
            # tri-state click cycles Unchecked -> Checked and
            # Checked/Partial -> Unchecked, matching native widget feel
            if self.isTristate():
                cur = self.checkState()

                if cur == Qt.Unchecked:
                    new_state_q = Qt.Checked
                else:
                    new_state_q = Qt.Unchecked

                self.setCheckState(new_state_q)
                new_state = (new_state_q == Qt.Checked)
            else:
                new_state = not self.isChecked()
                self.setChecked(new_state)

            self._state.target_state = new_state
            self.grabMouse()
            e.accept()
            return

        super().mousePressEvent(e)

    def mouseMoveEvent(self, e: QG.QMouseEvent) -> None:
        target_state = self._state.target_state

        if target_state is None:
            super().mouseMoveEvent(e)
            return

        # PySide6 exposes .position(); older Qt builds use .pos()
        try:
            local = e.position().toPoint()

        except AttributeError:
            local = e.pos()

        gp = self.mapToGlobal(local)
        target = QW.QApplication.widgetAt(gp)

        if (
            isinstance(target, _DragCheckBox)
            and target is not self
            and target.isEnabled()
        ):
            if target.isChecked() != target_state:
                target.setChecked(target_state)

    def mouseReleaseEvent(self, e: QG.QMouseEvent) -> None:
        if self._state.target_state is not None and e.button() == Qt.LeftButton:
            self._state.target_state = None

            try:
                self.releaseMouse()

            except RuntimeError:
                # widget torn down mid-drag (dialog closing) - safe to swallow
                pass

            e.accept()
            return

        super().mouseReleaseEvent(e)


# ---- per-row info structs (left-pane sections) -----------------------------


@dataclass
class _NodeRowInfo:
    node_id: str
    label_prefix: str  # "" when ungrouped
    bare_name: str

    tm_count: int = 0
    tm_size: int = 0
    last_output_size: int = 0
    has_comment: bool = False


@dataclass
class _AnnoRowInfo:
    comment_id: str
    preview: str
    is_box: bool
    is_dirty: bool = False
    dirty_reason: str = ""


@dataclass
class _NodesScan:
    rows: list[_NodeRowInfo] = field(default_factory=list)
    annotations: list[_AnnoRowInfo] = field(default_factory=list)


@dataclass
class _SetRowInfo:
    set_id: str
    name: str
    description: str
    ref_count: int
    ref_node_paths: list[str] = field(default_factory=list)

    loc: int = 0
    is_empty: bool = False

    # winner of an identical-body merge group; this row folds into it on cleanup
    mergeable_into_id: str = ""
    mergeable_into_name: str = ""


@dataclass
class _GroupRowInfo:
    label: str
    display_name: str
    color: str
    description: str
    ref_count: int
    ref_node_paths: list[str] = field(default_factory=list)


@dataclass
class _LockRowInfo:
    name: str
    ref_count: int
    # pre-formatted users: "build set: ...", "script: ...", etc.
    ref_targets: list[str] = field(default_factory=list)


@dataclass
class _FileIDRowInfo:
    rule_id: str
    pattern: str
    description: str
    color: str
    ref_count: int
    ref_targets: list[str] = field(default_factory=list)

    # winner of a same-pattern merge group; cleanup rewrites {ID}/[ID] to it
    mergeable_into_id: str = ""


# ---- row widgets (left-pane sections) --------------------------------------


# shared column widths so the Nodes header lines up with every row
_TM_INFO_WIDTH = 133
_OUTPUT_INFO_WIDTH = 84
_CHECKBOX_WIDTH = 18
_GROUP_INDENT_PX = 22


class _NodeCleanupRow(QW.QFrame):
    """
    one row per project node with independent TM + last-output checkboxes.
    """

    toggled = QC.Signal()

    def __init__(
        self,
        info: _NodeRowInfo,
        *,
        group_color: str,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info
        self._base_left_margin = 8

        # objectName-scoped so the border doesn't cascade onto inner QLabels
        self.setObjectName(f"_node_row_{info.node_id}")

        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {_T.BORDER};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(self._base_left_margin, 6, 10, 6)
        h.setSpacing(8)

        if group_color:
            dot = QW.QLabel()
            dot.setPixmap(_color_dot_pixmap(group_color))
            dot.setFixedSize(14, 14)
            h.addWidget(dot)

        name_html = ""

        if info.label_prefix:
            name_html += f"<span style='color:{_T.FG_MUTED};'>{info.label_prefix}.</span>"

        name_html += (
            f"<span style='color:{_T.FG_PRIMARY};'>{info.bare_name}</span>"
        )

        name_lbl = QW.QLabel(name_html)
        name_lbl.setTextFormat(Qt.RichText)
        name_lbl.setStyleSheet("font-weight: 600;")
        h.addWidget(name_lbl)

        if info.has_comment:
            tag_lbl = QW.QLabel(" - commented")
            tag_lbl.setStyleSheet(f"color: {_T.FG_MUTED}; font-style: italic;")
            h.addWidget(tag_lbl)

        h.addStretch(1)

        # ---- TM column ----

        self.cb_tm = _DragCheckBox(drag_state)
        self.cb_tm.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb_tm.toggled.connect(lambda _c: self.toggled.emit())
        self.cb_tm.setEnabled(info.tm_count > 0)

        if info.tm_count > 0:
            tm_text = f"{info.tm_count} entries, {_format_size(info.tm_size)}"
            self.cb_tm.setToolTip("Delete this node's time machine entries")
        else:
            tm_text = "-"
            self.cb_tm.setToolTip("No time machine entries to clean up")

        tm_lbl = QW.QLabel(tm_text)
        color = _T.FG_SECONDARY if info.tm_count > 0 else _T.FG_MUTED
        tm_lbl.setStyleSheet(f"color: {color};")
        tm_lbl.setMinimumWidth(_TM_INFO_WIDTH)

        h.addWidget(self.cb_tm)
        h.addWidget(tm_lbl)

        # ---- Output column ----

        self.cb_output = _DragCheckBox(drag_state)
        self.cb_output.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb_output.toggled.connect(lambda _c: self.toggled.emit())
        self.cb_output.setEnabled(info.last_output_size > 0)

        if info.last_output_size > 0:
            out_text = _format_size(info.last_output_size)
            self.cb_output.setToolTip(
                "Delete this node's last build / test outputs and reset its state"
            )
        else:
            out_text = "-"
            self.cb_output.setToolTip("No last-output files to clean up")

        out_lbl = QW.QLabel(out_text)
        color = _T.FG_SECONDARY if info.last_output_size > 0 else _T.FG_MUTED
        out_lbl.setStyleSheet(f"color: {color};")
        out_lbl.setMinimumWidth(_OUTPUT_INFO_WIDTH)

        h.addWidget(self.cb_output)
        h.addWidget(out_lbl)

    def node_id(self) -> str:
        return self._info.node_id

    def tm_checked(self) -> bool:
        return self.cb_tm.isEnabled() and self.cb_tm.isChecked()

    def output_checked(self) -> bool:
        return self.cb_output.isEnabled() and self.cb_output.isChecked()

    def any_checked(self) -> bool:
        return self.tm_checked() or self.output_checked()

    def set_all_checked(self, on: bool) -> None:
        if self.cb_tm.isEnabled() and self.cb_tm.isChecked() != on:
            self.cb_tm.setChecked(on)

        if self.cb_output.isEnabled() and self.cb_output.isChecked() != on:
            self.cb_output.setChecked(on)

    def set_indent(self, indented: bool) -> None:
        layout = self.layout()
        m = layout.contentsMargins()
        left = self._base_left_margin + (_GROUP_INDENT_PX if indented else 0)
        layout.setContentsMargins(left, m.top(), m.right(), m.bottom())

    def info(self) -> _NodeRowInfo:
        return self._info


class _AnnoCleanupRow(QW.QFrame):
    """
    one row per canvas Comment annotation.
    """

    toggled = QC.Signal()

    def __init__(
        self,
        info: _AnnoRowInfo,
        *,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info

        # amber border (incl. :hover) to flag dirty rows
        border = _T.ACCENT if info.is_dirty else _T.BORDER_SOFT
        hover_border = _T.ACCENT_HOVER if info.is_dirty else _T.BORDER

        self.setObjectName(f"_anno_row_{info.comment_id}")

        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {border};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {hover_border};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(8, 6, 10, 6)
        h.setSpacing(10)

        self.cb = _DragCheckBox(drag_state)
        self.cb.toggled.connect(lambda _ck: self.toggled.emit())
        h.addWidget(self.cb)

        kind = "box note" if info.is_box else "text note"
        kind_lbl = QW.QLabel(kind)
        kind_lbl.setStyleSheet(f"color: {_T.FG_MUTED}; font-style: italic;")
        kind_lbl.setMinimumWidth(80)
        h.addWidget(kind_lbl)

        preview = QW.QLabel(info.preview or "(empty)")
        preview.setStyleSheet(f"color: {_T.FG_PRIMARY};")
        preview.setWordWrap(False)
        preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
        h.addWidget(preview, 1)

        if info.is_dirty:
            tag = QW.QLabel(info.dirty_reason or "dirty")
            tag.setStyleSheet(
                f"color: {_T.ACCENT_HOVER}; font-style: italic; padding-left: 6px;"
            )
            h.addWidget(tag)

    def comment_id(self) -> str:
        return self._info.comment_id

    def is_checked(self) -> bool:
        return self.cb.isChecked()

    def set_checked(self, on: bool) -> None:
        if self.cb.isChecked() != on:
            self.cb.setChecked(on)

    def info(self) -> _AnnoRowInfo:
        return self._info


class _SetCleanupRow(QW.QFrame):
    """
    one row per CommandSet / TestSet; mergeable rows wear the amber border.
    """

    toggled = QC.Signal()

    def __init__(
        self,
        info: _SetRowInfo,
        *,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info

        # amber border to flag mergeable rows
        border = _T.ACCENT if info.mergeable_into_id else _T.BORDER_SOFT
        hover_border = _T.ACCENT_HOVER if info.mergeable_into_id else _T.BORDER

        self.setObjectName(f"_set_row_{info.set_id}")
        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {border};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {hover_border};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(8, 6, 10, 6)
        h.setSpacing(8)

        self.cb = _DragCheckBox(drag_state)
        self.cb.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb.toggled.connect(lambda _c: self.toggled.emit())
        h.addWidget(self.cb)

        name_lbl = QW.QLabel(info.name or "(unnamed)")
        name_lbl.setStyleSheet(f"color: {_T.FG_PRIMARY}; font-weight: 600;")
        h.addWidget(name_lbl)

        # description slot doubles as the merge-target hint
        _DESC_MAX_W = 200

        if info.mergeable_into_name:
            target_name = info.mergeable_into_name

            if len(target_name) > 20:
                target_name = target_name[:18] + "..."

            merge_lbl = QW.QLabel(f'→ merges into "{target_name}"')
            merge_lbl.setStyleSheet(
                f"color: {_T.ACCENT_HOVER}; font-style: italic;"
            )
            merge_lbl.setMaximumWidth(_DESC_MAX_W)
            tooltip = (
                f'Merges into "{info.mergeable_into_name}"'
                + (f"\n\n{info.description}" if info.description else "")
            )
            merge_lbl.setToolTip(tooltip)
            h.addWidget(merge_lbl)
        elif info.description:
            desc = info.description.strip().replace("\n", " ")

            if len(desc) > 32:
                desc = desc[:30] + "..."

            desc_lbl = QW.QLabel(f"- {desc}")
            desc_lbl.setStyleSheet(f"color: {_T.FG_MUTED}; font-style: italic;")
            desc_lbl.setMaximumWidth(_DESC_MAX_W)
            desc_lbl.setToolTip(info.description)
            h.addWidget(desc_lbl)

        h.addStretch(1)

        # ---- middle tag: LOC or empty ----

        if info.is_empty:
            body_text = "empty"
            body_color = _T.FG_MUTED
            body_italic = True
        else:
            body_text = (
                f"{info.loc} LOC" if info.loc != 1 else "1 LOC"
            )
            body_color = _T.FG_SECONDARY
            body_italic = False

        body_lbl = QW.QLabel(body_text)
        italic_css = " font-style: italic;" if body_italic else ""
        body_lbl.setStyleSheet(f"color: {body_color};{italic_css}")
        body_lbl.setMinimumWidth(70)
        body_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(body_lbl)

        if info.ref_count > 0:
            tag_text = f"{info.ref_count} node uses" if info.ref_count == 1 \
                else f"{info.ref_count} nodes use"
            ref_lbl = QW.QLabel(tag_text)
            ref_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        else:
            ref_lbl = QW.QLabel("unused")
            ref_lbl.setStyleSheet(
                f"color: {_T.FG_MUTED}; font-style: italic;"
            )

        ref_lbl.setMinimumWidth(110)
        ref_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(ref_lbl)

    def set_id(self) -> str:
        return self._info.set_id

    def is_checked(self) -> bool:
        return self.cb.isChecked()

    def set_checked(self, on: bool) -> None:
        if self.cb.isChecked() != on:
            self.cb.setChecked(on)

    def info(self) -> _SetRowInfo:
        return self._info


class _GroupCleanupRow(QW.QFrame):
    """
    one row per group / label in the Groups section.
    """

    toggled = QC.Signal()

    def __init__(
        self,
        info: _GroupRowInfo,
        *,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info

        self.setObjectName(f"_group_clean_row_{info.label}")
        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {_T.BORDER};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(8, 6, 10, 6)
        h.setSpacing(8)

        self.cb = _DragCheckBox(drag_state)
        self.cb.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb.toggled.connect(lambda _c: self.toggled.emit())
        h.addWidget(self.cb)

        dot = QW.QLabel()
        dot.setPixmap(_color_dot_pixmap(info.color or "#888888"))
        dot.setFixedSize(14, 14)
        h.addWidget(dot)

        show_name = info.display_name or info.label

        if info.display_name and info.display_name != info.label:
            name_html = f"<span style='color:{_T.FG_PRIMARY}; font-weight:600;'>{show_name}</span><span style='color:{_T.FG_MUTED};'>  ({info.label})</span>"
        else:
            name_html = f"<span style='color:{_T.FG_PRIMARY}; font-weight:600;'>{show_name}</span>"

        name_lbl = QW.QLabel(name_html)
        name_lbl.setTextFormat(Qt.RichText)
        h.addWidget(name_lbl)

        if info.description:
            desc = info.description.strip().replace("\n", " ")

            if len(desc) > 32:
                desc = desc[:30] + "..."

            desc_lbl = QW.QLabel(f"- {desc}")
            desc_lbl.setStyleSheet(f"color: {_T.FG_MUTED}; font-style: italic;")
            desc_lbl.setMaximumWidth(200)
            desc_lbl.setToolTip(info.description)
            h.addWidget(desc_lbl)

        h.addStretch(1)

        if info.ref_count > 0:
            tag_text = (
                f"{info.ref_count} node"
                if info.ref_count == 1
                else f"{info.ref_count} nodes"
            )
            ref_lbl = QW.QLabel(tag_text)
            ref_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        else:
            ref_lbl = QW.QLabel("unused")
            ref_lbl.setStyleSheet(
                f"color: {_T.FG_MUTED}; font-style: italic;"
            )

        ref_lbl.setMinimumWidth(110)
        ref_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(ref_lbl)

    def label(self) -> str:
        return self._info.label

    def is_checked(self) -> bool:
        return self.cb.isChecked()

    def set_checked(self, on: bool) -> None:
        if self.cb.isChecked() != on:
            self.cb.setChecked(on)

    def info(self) -> _GroupRowInfo:
        return self._info


class _LockCleanupRow(QW.QFrame):
    """
    one row per project lock in the Locks section.
    """

    toggled = QC.Signal()

    def __init__(
        self,
        info: _LockRowInfo,
        *,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info

        self.setObjectName(f"_lock_clean_row_{_safe_obj_id(info.name)}")
        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {_T.BORDER};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(8, 6, 10, 6)
        h.setSpacing(8)

        self.cb = _DragCheckBox(drag_state)
        self.cb.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb.toggled.connect(lambda _c: self.toggled.emit())
        h.addWidget(self.cb)

        name_lbl = QW.QLabel(info.name)
        name_lbl.setStyleSheet(f"color: {_T.FG_PRIMARY}; font-weight: 600;")
        h.addWidget(name_lbl)

        h.addStretch(1)

        if info.ref_count > 0:
            tag_text = (
                f"{info.ref_count} use"
                if info.ref_count == 1
                else f"{info.ref_count} uses"
            )
            ref_lbl = QW.QLabel(tag_text)
            ref_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")

            if info.ref_targets:
                ref_lbl.setToolTip("\n".join(info.ref_targets))
        else:
            ref_lbl = QW.QLabel("unused")
            ref_lbl.setStyleSheet(
                f"color: {_T.FG_MUTED}; font-style: italic;"
            )

        ref_lbl.setMinimumWidth(110)
        ref_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(ref_lbl)

    def name(self) -> str:
        return self._info.name

    def is_checked(self) -> bool:
        return self.cb.isChecked()

    def set_checked(self, on: bool) -> None:
        if self.cb.isChecked() != on:
            self.cb.setChecked(on)

    def info(self) -> _LockRowInfo:
        return self._info


class _FileIDCleanupRow(QW.QFrame):
    """
    one row per File ID rule; same-pattern duplicates wear the amber outline.
    """

    toggled = QC.Signal()

    def __init__(
        self,
        info: _FileIDRowInfo,
        *,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info

        border = _T.ACCENT if info.mergeable_into_id else _T.BORDER_SOFT
        hover_border = _T.ACCENT_HOVER if info.mergeable_into_id else _T.BORDER

        self.setObjectName(f"_fid_clean_row_{_safe_obj_id(info.rule_id)}")
        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {border};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {hover_border};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(8, 6, 10, 6)
        h.setSpacing(8)

        self.cb = _DragCheckBox(drag_state)
        self.cb.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb.toggled.connect(lambda _c: self.toggled.emit())
        h.addWidget(self.cb)

        if info.color:
            dot = QW.QLabel()
            dot.setPixmap(_color_dot_pixmap(info.color))
            dot.setFixedSize(14, 14)
            h.addWidget(dot)

        id_lbl = QW.QLabel(info.rule_id)
        id_lbl.setStyleSheet(f"color: {_T.FG_PRIMARY}; font-weight: 600;")
        h.addWidget(id_lbl)

        if info.pattern:
            pat_lbl = QW.QLabel(info.pattern)
            pat_lbl.setStyleSheet(
                f"color: {_T.FG_SECONDARY}; font-family: 'Cascadia Mono', 'Consolas', monospace;"
            )
            pat_lbl.setMaximumWidth(160)
            h.addWidget(pat_lbl)

        # description slot doubles as the merge-target hint
        if info.mergeable_into_id:
            target = info.mergeable_into_id

            if len(target) > 20:
                target = target[:18] + "..."

            merge_lbl = QW.QLabel(f'→ merges into "{target}"')
            merge_lbl.setStyleSheet(
                f"color: {_T.ACCENT_HOVER}; font-style: italic;"
            )
            merge_lbl.setMaximumWidth(200)
            tooltip = f'Merges into "{info.mergeable_into_id}"'

            if info.description:
                tooltip += f"\n\n{info.description}"

            merge_lbl.setToolTip(tooltip)
            h.addWidget(merge_lbl)
        elif info.description:
            desc = info.description.strip().replace("\n", " ")

            if len(desc) > 28:
                desc = desc[:26] + "..."

            desc_lbl = QW.QLabel(f"- {desc}")
            desc_lbl.setStyleSheet(f"color: {_T.FG_MUTED}; font-style: italic;")
            desc_lbl.setMaximumWidth(180)
            desc_lbl.setToolTip(info.description)
            h.addWidget(desc_lbl)

        h.addStretch(1)

        if info.ref_count > 0:
            tag_text = (
                f"{info.ref_count} use"
                if info.ref_count == 1
                else f"{info.ref_count} uses"
            )
            ref_lbl = QW.QLabel(tag_text)
            ref_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")

            if info.ref_targets:
                ref_lbl.setToolTip("\n".join(info.ref_targets))
        else:
            ref_lbl = QW.QLabel("unused")
            ref_lbl.setStyleSheet(
                f"color: {_T.FG_MUTED}; font-style: italic;"
            )

        ref_lbl.setMinimumWidth(110)
        ref_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(ref_lbl)

    def rule_id(self) -> str:
        return self._info.rule_id

    def is_checked(self) -> bool:
        return self.cb.isChecked()

    def set_checked(self, on: bool) -> None:
        if self.cb.isChecked() != on:
            self.cb.setChecked(on)

    def info(self) -> _FileIDRowInfo:
        return self._info


class _DanglingCleanupRow(QW.QFrame):
    """
    flat QFrame styled as a tree row: cheaper than embedding a QTreeWidget.
    """

    toggled = QC.Signal()
    collapse_toggled = QC.Signal()

    def __init__(
        self,
        info: _DanglingRowInfo,
        *,
        drag_state: _DragState,
        depth: int = 0,
        has_children: bool = False,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._info = info
        self._depth = depth
        self._has_children = has_children
        self._collapsed = True

        self.setObjectName(f"_dangling_row_{_safe_obj_id(info.rel_path)}")
        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_CARD};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {_T.BORDER};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(8 + depth * 14, 6, 10, 6)
        h.setSpacing(6)

        # leaves get a spacer matching the chevron width to keep checkboxes aligned
        if has_children:
            self._chevron = QW.QToolButton()
            self._chevron.setArrowType(Qt.RightArrow)
            self._chevron.setAutoRaise(True)
            self._chevron.setCursor(Qt.PointingHandCursor)
            self._chevron.setFixedSize(16, 16)
            self._chevron.setStyleSheet(
                "QToolButton { background: transparent; border: 0; padding: 0; }"
            )
            self._chevron.clicked.connect(self._on_collapse_clicked)
            h.addWidget(self._chevron)
        else:
            self._chevron = None
            spacer = QW.QLabel()
            spacer.setFixedWidth(16)
            h.addWidget(spacer)

        self.cb = _DragCheckBox(drag_state)
        self.cb.setFixedWidth(_CHECKBOX_WIDTH)

        if has_children:
            self.cb.setTristate(True)

        self.cb.toggled.connect(lambda _c: self.toggled.emit())
        h.addWidget(self.cb)

        kind = "folder" if info.is_dir else "file"
        kind_lbl = QW.QLabel(kind)
        kind_lbl.setStyleSheet(f"color: {_T.FG_MUTED}; font-style: italic;")
        kind_lbl.setMinimumWidth(46)
        h.addWidget(kind_lbl)

        # root rows show the full rel-path; nested rows show only the basename
        display_path = info.rel_path

        if depth > 0:
            display_path = info.rel_path.rsplit("/", 1)[-1]

        path_lbl = QW.QLabel(display_path)
        path_lbl.setStyleSheet(
            f"color: {_T.FG_PRIMARY}; font-family: 'Cascadia Mono', 'Consolas', monospace;"
        )
        path_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        path_lbl.setToolTip(info.rel_path)
        h.addWidget(path_lbl)

        h.addStretch(1)

        if info.is_dir and info.file_count:
            count_text = (
                f"{info.file_count} file"
                if info.file_count == 1 else f"{info.file_count} files"
            )
            count_lbl = QW.QLabel(count_text)
            count_lbl.setStyleSheet(f"color: {_T.FG_MUTED};")
            count_lbl.setMinimumWidth(70)
            count_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            h.addWidget(count_lbl)

        size_lbl = QW.QLabel(_format_size(info.size))
        size_lbl.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        size_lbl.setMinimumWidth(70)
        size_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(size_lbl)

    def rel_path(self) -> str:
        return self._info.rel_path

    def is_checked(self) -> bool:
        """
        precise read; QCheckBox.isChecked() returns True for PartiallyChecked too.
        """
        return self.cb.checkState() == Qt.Checked

    def set_checked(self, on: bool) -> None:
        if self.cb.isChecked() != on:
            self.cb.setChecked(on)

    def is_collapsed(self) -> bool:
        return self._collapsed

    def info(self) -> _DanglingRowInfo:
        return self._info

    def _on_collapse_clicked(self) -> None:
        self._collapsed = not self._collapsed

        if self._chevron is not None:
            self._chevron.setArrowType(
                Qt.RightArrow if self._collapsed else Qt.DownArrow
            )

        self.collapse_toggled.emit()


class _GroupSummaryRow(QW.QFrame):
    """
    bucket header above a set of node rows; tri-state bulk toggles drive children.
    """

    expand_toggled = QC.Signal()

    def __init__(
        self,
        *,
        bucket_id: str,
        display_name: str,
        color: str,
        children: list[_NodeCleanupRow],
        expanded: bool,
        drag_state: _DragState,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._bucket_id = bucket_id
        self._children = list(children)
        self._expanded = bool(expanded)
        self._syncing = False

        self.setObjectName(f"_group_row_{_safe_obj_id(bucket_id)}")

        # BG_PANEL (quieter than BG_CARD child rows) so it reads as a header
        self.setStyleSheet(
            f"""
            #{self.objectName()} {{
                background: {_T.BG_PANEL};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            #{self.objectName()}:hover {{
                border-color: {_T.BORDER};
            }}
        """
        )

        h = QW.QHBoxLayout(self)
        h.setContentsMargins(6, 6, 10, 6)
        h.setSpacing(8)

        self._chevron = QW.QToolButton()
        self._chevron.setAutoRaise(True)
        self._chevron.setCursor(Qt.PointingHandCursor)
        self._chevron.setStyleSheet("QToolButton { padding: 0; border: 0; background: transparent; }")
        self._chevron.clicked.connect(self._toggle_expand)
        h.addWidget(self._chevron)

        if color:
            dot = QW.QLabel()
            dot.setPixmap(_color_dot_pixmap(color))
            dot.setFixedSize(14, 14)
            h.addWidget(dot)

        title = display_name or "Ungrouped"
        title_lbl = QW.QLabel(
            f"<span style='color:{_T.FG_PRIMARY}; font-weight:600;'>{title}</span><span style='color:{_T.FG_MUTED};'>  ({len(children)} nodes)</span>"
        )
        title_lbl.setTextFormat(Qt.RichText)
        h.addWidget(title_lbl)

        h.addStretch(1)

        # ---- bulk TM ----

        tm_total = sum(r.info().tm_size for r in children)
        tm_entries_total = sum(r.info().tm_count for r in children)
        any_tm = tm_entries_total > 0

        # wired to `toggled` (not `clicked`) so drag-select setChecked propagates;
        # _syncing breaks the child<->summary feedback loop
        self.cb_tm = _DragCheckBox(drag_state)
        self.cb_tm.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb_tm.setTristate(True)
        self.cb_tm.setEnabled(any_tm)
        self.cb_tm.setToolTip(
            "Bulk-toggle the TM checkbox on every node in this group"
            if any_tm else "No node in this group has time machine entries"
        )
        self.cb_tm.toggled.connect(self._on_tm_toggled)
        h.addWidget(self.cb_tm)

        tm_lbl = QW.QLabel(
            f"{tm_entries_total} entries, {_format_size(tm_total)}"
            if any_tm else "-"
        )
        tm_lbl.setStyleSheet(
            f"color: {_T.FG_SECONDARY if any_tm else _T.FG_MUTED};"
        )
        tm_lbl.setMinimumWidth(_TM_INFO_WIDTH)
        h.addWidget(tm_lbl)

        # ---- bulk Output ----

        out_total = sum(r.info().last_output_size for r in children)
        any_out = any(r.info().last_output_size > 0 for r in children)

        self.cb_output = _DragCheckBox(drag_state)
        self.cb_output.setFixedWidth(_CHECKBOX_WIDTH)
        self.cb_output.setTristate(True)
        self.cb_output.setEnabled(any_out)
        self.cb_output.setToolTip(
            "Bulk-toggle the Output checkbox on every node in this group"
            if any_out else "No node in this group has last-output data"
        )
        self.cb_output.toggled.connect(self._on_output_toggled)
        h.addWidget(self.cb_output)

        out_lbl = QW.QLabel(
            _format_size(out_total) if any_out else "-"
        )
        out_lbl.setStyleSheet(
            f"color: {_T.FG_SECONDARY if any_out else _T.FG_MUTED};"
        )
        out_lbl.setMinimumWidth(_OUTPUT_INFO_WIDTH)
        h.addWidget(out_lbl)

        for child in children:
            child.toggled.connect(self._refresh_state)

        self._apply_chevron()
        self._refresh_state()

    def is_expanded(self) -> bool:
        return self._expanded

    def children_rows(self) -> list[_NodeCleanupRow]:
        return list(self._children)

    def bucket_id(self) -> str:
        return self._bucket_id

    # ---- expand / collapse ----

    def _toggle_expand(self) -> None:
        self._expanded = not self._expanded
        self._apply_chevron()
        self.expand_toggled.emit()

    def _apply_chevron(self) -> None:
        if self._expanded:
            self._chevron.setArrowType(Qt.DownArrow)
        else:
            self._chevron.setArrowType(Qt.RightArrow)

    def mousePressEvent(self, e: QG.QMouseEvent) -> None:
        """
        clicking the label / dot / padding also toggles expand; checkboxes
        and chevron consume their own clicks first.
        """
        if e.button() == Qt.LeftButton:
            self._toggle_expand()
            e.accept()
            return

        super().mousePressEvent(e)

    # ---- bulk toggle plumbing ----

    def _on_tm_toggled(self, checked: bool) -> None:
        """
        _syncing breaks the child -> _refresh_state -> setChecked loop;
        toggled fires for both user clicks and drag-select setChecked.
        """
        if self._syncing:
            return

        self._syncing = True

        try:
            for child in self._children:
                if child.cb_tm.isEnabled() and child.cb_tm.isChecked() != checked:
                    child.cb_tm.setChecked(checked)

        finally:
            self._syncing = False

        self._refresh_state()

    def _on_output_toggled(self, checked: bool) -> None:
        if self._syncing:
            return

        self._syncing = True

        try:
            for child in self._children:
                if child.cb_output.isEnabled() and child.cb_output.isChecked() != checked:
                    child.cb_output.setChecked(checked)

        finally:
            self._syncing = False

        self._refresh_state()

    def _refresh_state(self) -> None:
        if self._syncing:
            return

        # disabled child boxes (nothing to clean) don't gate the summary state
        tm_eligible = [c for c in self._children if c.cb_tm.isEnabled()]
        tm_checked = [c for c in tm_eligible if c.cb_tm.isChecked()]

        if not tm_eligible or not tm_checked:
            tm_state = Qt.Unchecked
        elif len(tm_checked) == len(tm_eligible):
            tm_state = Qt.Checked
        else:
            tm_state = Qt.PartiallyChecked

        self._syncing = True

        try:
            self.cb_tm.setCheckState(tm_state)

        finally:
            self._syncing = False

        out_eligible = [c for c in self._children if c.cb_output.isEnabled()]
        out_checked = [c for c in out_eligible if c.cb_output.isChecked()]

        if not out_eligible or not out_checked:
            out_state = Qt.Unchecked
        elif len(out_checked) == len(out_eligible):
            out_state = Qt.Checked
        else:
            out_state = Qt.PartiallyChecked

        self._syncing = True

        try:
            self.cb_output.setCheckState(out_state)

        finally:
            self._syncing = False


# ---- generic quick-actions row ---------------------------------------------


def _quick_actions_row(
    parent: QW.QWidget,
    actions: list[tuple[str, Callable[[], None]]],
) -> QW.QWidget:
    w = QW.QWidget(parent)
    w.setStyleSheet("background: transparent;")

    h = QW.QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(6)

    for label, slot in actions:
        b = QW.QPushButton(label, w)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(slot)
        h.addWidget(b)

    h.addStretch(1)

    return w


# ==========================================================================
# Main dialog
# ==========================================================================


class CleanupDialog(QW.QDialog):
    """
    left pane: per-category selectable items; right pane: live project tree.
    """

    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project

        self.setWindowTitle("Cleanup & Purge")
        self.setWindowIcon(_icon("cleanup"))
        self.resize(1560, 900)

        # theme has no :indeterminate indicator; without this, tri-state boxes look Unchecked
        self.setStyleSheet(
            f"""
            QCheckBox::indicator:indeterminate {{
                background: {_T.ACCENT_SOFT};
                border: 1px solid {_T.ACCENT};
            }}
            QCheckBox::indicator:indeterminate:hover {{
                border-color: {_T.ACCENT_HOVER};
            }}
        """
        )

        # ---- state populated by _rescan ----

        self._nodes_scan: _NodesScan = _NodesScan()
        self._drag = _DragState()

        self._sort_key: str = "group"
        self._sort_asc: bool = True

        # bucket expansion survives filter/sort changes
        self._group_expanded: dict[str, bool] = {}

        self._node_rows: list[_NodeCleanupRow] = []
        self._anno_rows: list[_AnnoCleanupRow] = []
        self._group_rows: list[_GroupSummaryRow] = []
        self._build_set_rows: list[_SetCleanupRow] = []
        self._test_set_rows: list[_SetCleanupRow] = []
        self._group_clean_rows: list[_GroupCleanupRow] = []
        self._lock_rows: list[_LockCleanupRow] = []
        self._fid_rows: list[_FileIDCleanupRow] = []
        self._dangling_rows: list[_DanglingCleanupRow] = []

        # tree-pane linkage maps; _refresh_tree_opacity consults these
        self._tree_tm_items: dict[str, list["QW.QTreeWidgetItem"]] = {}
        self._tree_output_items: dict[str, list["QW.QTreeWidgetItem"]] = {}
        self._tree_dangling_items: dict[str, "QW.QTreeWidgetItem"] = {}

        self._dangling_scan: list[_DanglingRowInfo] = []

        # ---- background filesystem scan state ----

        # bumped each rescan so stale signals from the prior scan can no-op
        self._scan_token: int = 0
        self._scan_stats: dict[str, int] = {"dirs": 0, "files": 0}

        # id(item) since QTreeWidgetItem isn't a QObject
        self._animating_items: dict[int, "QW.QTreeWidgetItem"] = {}

        self._dot_timer = QC.QTimer(self)
        self._dot_timer.setInterval(90)
        self._dot_timer.timeout.connect(self._tick_animating_dots)

        self._scan_thread: QC.QThread | None = None
        self._scan_worker: _ScanWorker | None = None
        # guard so queued signals racing past worker-cancel don't touch dead widgets
        self._dialog_closed: bool = False

        self._path_to_item: dict[str, "QW.QTreeWidgetItem"] = {}
        self._path_to_ctx: dict[str, _ScanContext] = {}

        self._dangling_info_by_path: dict[str, _DanglingRowInfo] = {}

        # filled by _rebuild_dangling_section; O(1) parent<->child cascades
        self._dangling_children_index: dict[str, list[str]] = {}
        self._dangling_row_by_path: dict[str, _DanglingCleanupRow] = {}

        # re-entrancy guard for the parent <-> child checkbox propagation
        self._dangling_syncing: bool = False

        self._opacity_refresh_pending: bool = False

        # classifier lookup tables, refreshed at the start of each scan
        self._scan_group_names: set = set()
        self._scan_ungrouped_nodes: dict = {}
        self._scan_grouped_nodes: dict = {}

        # ---- layout ----

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        intro = QW.QLabel(
            "Review what to clean up across this project. Each section expands to a list of items - tick what you want gone, then press <b>Start</b>. Destructive actions are confirmed per section before anything touches disk."
        )
        intro.setTextFormat(Qt.RichText)
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        outer.addWidget(intro)

        splitter = QW.QSplitter(Qt.Horizontal)
        outer.addWidget(splitter, 1)

        splitter.addWidget(self._build_left_pane())
        splitter.addWidget(self._build_right_pane())
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([936, 624])

        outer.addLayout(self._build_bottom_row())

        self._rescan()

    # ---- Left-pane builders ------------------------------------------------

    def _build_left_pane(self) -> QW.QWidget:
        wrap = QW.QWidget()
        wl = QW.QVBoxLayout(wrap)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(0)

        self._scroll = QW.QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QW.QFrame.NoFrame)

        inner = QW.QWidget()
        inner.setStyleSheet(f"background: {_T.BG_APP};")
        self._scroll.setWidget(inner)

        self._sections_layout = QW.QVBoxLayout(inner)
        self._sections_layout.setContentsMargins(2, 2, 6, 2)
        self._sections_layout.setSpacing(10)

        # ---- Nodes section ----

        self._nodes_box = CollapsibleGroupBox("Nodes", icon="node")
        self._nodes_body = QW.QVBoxLayout(self._nodes_box.body())
        self._nodes_body.setContentsMargins(8, 8, 8, 8)
        self._nodes_body.setSpacing(8)

        self._nodes_quick = _quick_actions_row(
            self._nodes_box.body(),
            [
                ("Select all",         self._nodes_select_all),
                ("Select TM only",     self._nodes_select_tm_only),
                ("Select output only", self._nodes_select_output_only),
                ("Deselect all",       self._nodes_deselect_all),
            ],
        )
        self._nodes_body.addWidget(self._nodes_quick)

        self._nodes_body.addWidget(self._build_nodes_filter_row())

        self._nodes_rows_container = QW.QWidget(self._nodes_box.body())
        self._nodes_rows_container.setStyleSheet("background: transparent;")
        self._nodes_rows_layout = QW.QVBoxLayout(self._nodes_rows_container)
        self._nodes_rows_layout.setContentsMargins(0, 0, 0, 0)
        self._nodes_rows_layout.setSpacing(4)

        self._nodes_body.addWidget(self._nodes_rows_container)

        self._sections_layout.addWidget(self._nodes_box)

        # ---- Annotations section ----

        self._anno_box = CollapsibleGroupBox("Annotations", icon="comment")

        anno_body_layout = QW.QVBoxLayout(self._anno_box.body())
        anno_body_layout.setContentsMargins(8, 8, 8, 8)
        anno_body_layout.setSpacing(8)

        anno_body_layout.addWidget(
            _quick_actions_row(
                self._anno_box.body(),
                [
                    ("Select all",   self._annos_select_all),
                    ("Select dirty", self._annos_select_dirty),
                    ("Deselect all", self._annos_deselect_all),
                ],
            )
        )

        self._anno_rows_container = QW.QWidget(self._anno_box.body())
        self._anno_rows_container.setStyleSheet("background: transparent;")
        self._anno_rows_layout = QW.QVBoxLayout(self._anno_rows_container)
        self._anno_rows_layout.setContentsMargins(0, 0, 0, 0)
        self._anno_rows_layout.setSpacing(4)

        anno_body_layout.addWidget(self._anno_rows_container)

        self._sections_layout.addWidget(self._anno_box)

        # ---- Build sets section ----

        self._build_sets_box = CollapsibleGroupBox("Build sets", icon="build_sets")

        build_body = QW.QVBoxLayout(self._build_sets_box.body())
        build_body.setContentsMargins(8, 8, 8, 8)
        build_body.setSpacing(8)

        build_body.addWidget(
            _quick_actions_row(
                self._build_sets_box.body(),
                [
                    ("Select all",           self._build_sets_select_all),
                    ("Select all unused",    self._build_sets_select_unused),
                    ("Select all empty",     self._build_sets_select_empty),
                    ("Select all mergeable", self._build_sets_select_mergeable),
                    ("Deselect all",         self._build_sets_deselect_all),
                ],
            )
        )

        self._build_sets_container = QW.QWidget(self._build_sets_box.body())
        self._build_sets_container.setStyleSheet("background: transparent;")
        self._build_sets_layout = QW.QVBoxLayout(self._build_sets_container)
        self._build_sets_layout.setContentsMargins(0, 0, 0, 0)
        self._build_sets_layout.setSpacing(4)

        build_body.addWidget(self._build_sets_container)
        self._sections_layout.addWidget(self._build_sets_box)

        # ---- Test sets section ----

        self._test_sets_box = CollapsibleGroupBox("Test sets", icon="test_sets")

        test_body = QW.QVBoxLayout(self._test_sets_box.body())
        test_body.setContentsMargins(8, 8, 8, 8)
        test_body.setSpacing(8)

        test_body.addWidget(
            _quick_actions_row(
                self._test_sets_box.body(),
                [
                    ("Select all",           self._test_sets_select_all),
                    ("Select all unused",    self._test_sets_select_unused),
                    ("Select all empty",     self._test_sets_select_empty),
                    ("Select all mergeable", self._test_sets_select_mergeable),
                    ("Deselect all",         self._test_sets_deselect_all),
                ],
            )
        )

        self._test_sets_container = QW.QWidget(self._test_sets_box.body())
        self._test_sets_container.setStyleSheet("background: transparent;")
        self._test_sets_layout = QW.QVBoxLayout(self._test_sets_container)
        self._test_sets_layout.setContentsMargins(0, 0, 0, 0)
        self._test_sets_layout.setSpacing(4)

        test_body.addWidget(self._test_sets_container)
        self._sections_layout.addWidget(self._test_sets_box)

        # ---- Groups section ----

        self._groups_box = CollapsibleGroupBox("Groups", icon="groups")

        groups_body = QW.QVBoxLayout(self._groups_box.body())
        groups_body.setContentsMargins(8, 8, 8, 8)
        groups_body.setSpacing(8)

        groups_body.addWidget(
            _quick_actions_row(
                self._groups_box.body(),
                [
                    ("Select all",        self._groups_select_all),
                    ("Select all unused", self._groups_select_unused),
                    ("Deselect all",      self._groups_deselect_all),
                ],
            )
        )

        self._groups_container = QW.QWidget(self._groups_box.body())
        self._groups_container.setStyleSheet("background: transparent;")
        self._groups_layout = QW.QVBoxLayout(self._groups_container)
        self._groups_layout.setContentsMargins(0, 0, 0, 0)
        self._groups_layout.setSpacing(4)

        groups_body.addWidget(self._groups_container)
        self._sections_layout.addWidget(self._groups_box)

        # ---- Locks section ----

        self._locks_box = CollapsibleGroupBox("Locks", icon="locks")

        locks_body = QW.QVBoxLayout(self._locks_box.body())
        locks_body.setContentsMargins(8, 8, 8, 8)
        locks_body.setSpacing(8)

        locks_body.addWidget(
            _quick_actions_row(
                self._locks_box.body(),
                [
                    ("Select all",        self._locks_select_all),
                    ("Select all unused", self._locks_select_unused),
                    ("Deselect all",      self._locks_deselect_all),
                ],
            )
        )

        self._locks_container = QW.QWidget(self._locks_box.body())
        self._locks_container.setStyleSheet("background: transparent;")
        self._locks_layout = QW.QVBoxLayout(self._locks_container)
        self._locks_layout.setContentsMargins(0, 0, 0, 0)
        self._locks_layout.setSpacing(4)

        locks_body.addWidget(self._locks_container)
        self._sections_layout.addWidget(self._locks_box)

        # ---- File ID rules section ----

        self._fids_box = CollapsibleGroupBox("File ID rules", icon="file_ids")

        fids_body = QW.QVBoxLayout(self._fids_box.body())
        fids_body.setContentsMargins(8, 8, 8, 8)
        fids_body.setSpacing(8)

        fids_body.addWidget(
            _quick_actions_row(
                self._fids_box.body(),
                [
                    ("Select all",           self._fids_select_all),
                    ("Select all unused",    self._fids_select_unused),
                    ("Select all mergeable", self._fids_select_mergeable),
                    ("Deselect all",         self._fids_deselect_all),
                ],
            )
        )

        self._fids_container = QW.QWidget(self._fids_box.body())
        self._fids_container.setStyleSheet("background: transparent;")
        self._fids_layout = QW.QVBoxLayout(self._fids_container)
        self._fids_layout.setContentsMargins(0, 0, 0, 0)
        self._fids_layout.setSpacing(4)

        fids_body.addWidget(self._fids_container)
        self._sections_layout.addWidget(self._fids_box)

        # ---- Dangling files section ----

        self._dangling_box = CollapsibleGroupBox(
            "Remove dangling files", icon="delete"
        )

        dang_body = QW.QVBoxLayout(self._dangling_box.body())
        dang_body.setContentsMargins(8, 8, 8, 8)
        dang_body.setSpacing(8)

        dang_body.addWidget(
            _quick_actions_row(
                self._dangling_box.body(),
                [
                    ("Select all",           self._dangling_select_all),
                    ("Select empty folders", self._dangling_select_empty),
                    ("Deselect all",         self._dangling_deselect_all),
                ],
            )
        )

        self._dangling_container = QW.QWidget(self._dangling_box.body())
        self._dangling_container.setStyleSheet("background: transparent;")
        self._dangling_layout = QW.QVBoxLayout(self._dangling_container)
        self._dangling_layout.setContentsMargins(0, 0, 0, 0)
        self._dangling_layout.setSpacing(4)

        dang_body.addWidget(self._dangling_container)
        self._sections_layout.addWidget(self._dangling_box)

        self._sections_layout.addStretch(1)

        wl.addWidget(self._scroll, 1)

        return wrap

    def _build_nodes_filter_row(self) -> QW.QWidget:
        # TM/Output sort buttons sit in fixed-width cells aligned with the row columns
        tm_column_w = _CHECKBOX_WIDTH + 8 + _TM_INFO_WIDTH
        out_column_w = _CHECKBOX_WIDTH + 8 + _OUTPUT_INFO_WIDTH

        outer = QW.QWidget(self._nodes_box.body())
        outer.setStyleSheet("background: transparent;")

        hdr_h = QW.QHBoxLayout(outer)
        hdr_h.setContentsMargins(8, 0, 10, 0)
        hdr_h.setSpacing(8)

        self._sort_btn_group = self._make_sort_button("Group", "group")
        hdr_h.addWidget(self._sort_btn_group)

        hdr_h.addStretch(1)

        tm_cell = QW.QWidget()
        tm_cell.setFixedWidth(tm_column_w)
        tm_cell.setStyleSheet("background: transparent;")
        tm_cell_h = QW.QHBoxLayout(tm_cell)
        tm_cell_h.setContentsMargins(0, 0, 0, 0)
        tm_cell_h.setSpacing(0)

        self._sort_btn_tm = self._make_sort_button("TM", "tm")
        tm_cell_h.addWidget(self._sort_btn_tm)
        tm_cell_h.addStretch(1)

        hdr_h.addWidget(tm_cell)

        out_cell = QW.QWidget()
        out_cell.setFixedWidth(out_column_w)
        out_cell.setStyleSheet("background: transparent;")
        out_cell_h = QW.QHBoxLayout(out_cell)
        out_cell_h.setContentsMargins(0, 0, 0, 0)
        out_cell_h.setSpacing(0)

        self._sort_btn_out = self._make_sort_button("Output", "out")
        out_cell_h.addWidget(self._sort_btn_out)
        out_cell_h.addStretch(1)

        hdr_h.addWidget(out_cell)

        self._refresh_sort_buttons()

        return outer

    def _make_sort_button(self, label: str, key: str) -> _SortColumnButton:
        btn = _SortColumnButton(label, key)
        btn.clicked.connect(lambda k=key: self._on_sort_clicked(k))
        return btn

    def _on_sort_clicked(self, key: str) -> None:
        # repeat click flips direction; new column starts descending
        if self._sort_key == key:
            self._sort_asc = not self._sort_asc
        else:
            self._sort_key = key
            self._sort_asc = False

        self._refresh_sort_buttons()
        self._apply_filter_sort()

    def _refresh_sort_buttons(self) -> None:
        for btn in (
            self._sort_btn_group,
            self._sort_btn_tm,
            self._sort_btn_out,
        ):
            if btn.key() == self._sort_key:
                btn.set_state("asc" if self._sort_asc else "desc")
            else:
                btn.set_state("none")

    # ---- Right-pane (project folder tree) ----------------------------------

    def _build_right_pane(self) -> QW.QWidget:
        wrap = QW.QFrame()
        # objectName-scoped so the border doesn't cascade onto inner QLabels
        wrap.setObjectName("_cleanup_right_pane")
        wrap.setStyleSheet(
            f"""
            #_cleanup_right_pane {{
                background: {_T.BG_PANEL};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 8px;
            }}
        """
        )

        l = QW.QVBoxLayout(wrap)
        l.setContentsMargins(10, 10, 10, 10)
        l.setSpacing(6)

        title_row = QW.QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)

        title = QW.QLabel("Project folder")
        title.setStyleSheet(
            f"color: {_T.FG_PRIMARY}; font-weight: 600; font-size: 14px;"
        )
        title_row.addWidget(title)

        self._tree_loading_label = QW.QLabel("")
        self._tree_loading_label.setStyleSheet(
            f"color: {_T.ACCENT_HOVER}; font-style: italic;"
        )
        title_row.addWidget(self._tree_loading_label)

        title_row.addStretch(1)
        l.addLayout(title_row)

        hint = QW.QLabel(
            "Folders highlight when their content is queued for cleanup."
        )
        hint.setStyleSheet(f"color: {_T.FG_MUTED};")
        l.addWidget(hint)

        self._file_tree = QW.QTreeWidget()
        self._file_tree.setColumnCount(3)
        self._file_tree.setHeaderLabels(["Name", "Type", "Size"])
        self._file_tree.setRootIsDecorated(True)
        self._file_tree.setAlternatingRowColors(False)
        self._file_tree.setUniformRowHeights(True)
        self._file_tree.setIconSize(QC.QSize(16, 16))
        self._file_tree.setIndentation(20)

        hdr = self._file_tree.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QW.QHeaderView.Stretch)
        # fixed type+size widths so the name column doesn't jitter as items load
        hdr.setSectionResizeMode(1, QW.QHeaderView.Fixed)
        hdr.setSectionResizeMode(2, QW.QHeaderView.Fixed)
        self._file_tree.setColumnWidth(1, 110)
        self._file_tree.setColumnWidth(2, 160)

        self._file_tree.setStyleSheet(
            f"""
            QTreeWidget {{
                background: {_T.BG_INPUT};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 6px;
            }}
            QTreeWidget::item {{
                padding: 2px 0;
            }}
        """
        )

        self._file_tree.itemExpanded.connect(self._on_tree_item_expanded)
        self._file_tree.itemCollapsed.connect(self._on_tree_item_collapsed)

        l.addWidget(self._file_tree, 1)

        return wrap

    def _on_tree_item_expanded(self, item: "QW.QTreeWidgetItem") -> None:
        kind = item.data(0, _KIND_ROLE)

        if kind in _KIND_ICON_CLOSED:
            item.setIcon(0, _icon(_KIND_ICON.get(kind, "")))

    def _on_tree_item_collapsed(self, item: "QW.QTreeWidgetItem") -> None:
        kind = item.data(0, _KIND_ROLE)

        if kind in _KIND_ICON_CLOSED:
            item.setIcon(0, _icon(_KIND_ICON_CLOSED.get(kind, "")))

    # ---- Bottom row (estimate + actions) -----------------------------------

    def _build_bottom_row(self) -> QW.QHBoxLayout:
        h = QW.QHBoxLayout()
        h.setSpacing(8)

        self._estimate_label = QW.QLabel("Estimated cleanup: 0 B")
        self._estimate_label.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; padding: 0 8px;"
        )
        h.addWidget(self._estimate_label)

        h.addStretch(1)

        cancel = QW.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        _T.style_cancel_button(cancel)
        h.addWidget(cancel)

        self._start_btn = QW.QPushButton(_icon("cleanup"), "Start cleanup")
        self._start_btn.setDefault(True)
        self._start_btn.clicked.connect(self._on_start)
        h.addWidget(self._start_btn)

        return h

    # ---- scanning ----

    def _rescan(self) -> None:
        self._nodes_scan = self._scan_nodes()
        self._rebuild_nodes_section()
        self._rebuild_anno_section()
        self._rebuild_build_sets_section()
        self._rebuild_test_sets_section()
        self._rebuild_groups_section()
        self._rebuild_locks_section()
        self._rebuild_fids_section()

        # dangling rebuild depends on the file-tree walk having run first
        self._populate_file_tree()
        self._rebuild_dangling_section()

        self._refresh_estimate()
        self._refresh_tree_opacity()

    def _scan_nodes(self) -> _NodesScan:
        scan = _NodesScan()

        p = self.project

        nodes_sorted = sorted(
            p.nodes.values(),
            key=lambda n: ((n.label or "").lower(), (n.name or "").lower()),
        )

        for n in nodes_sorted:
            # group-output nodes have no folder, nothing to clean
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue

            tm_count = 0
            tm_size = 0
            last_output_size = 0

            hist = run_history.history_dir(p, n)

            if hist.is_dir():
                tm_size = _dir_size(hist)

                try:
                    tm_count = sum(
                        1 for sub in hist.iterdir()
                        if sub.is_dir() and (sub / "meta.json").is_file()
                    )

                except OSError:
                    tm_count = 0

            d = p.node_dir(n)

            for name in list(n.generated_files or []) + list(
                n.test_generated_files or []
            ):
                last_output_size += _file_size(d / name)

            scan.rows.append(
                _NodeRowInfo(
                    node_id=n.id,
                    label_prefix=n.label or "",
                    bare_name=n.name,
                    tm_count=tm_count,
                    tm_size=tm_size,
                    last_output_size=last_output_size,
                    has_comment=bool((n.comment or "").strip()),
                )
            )

        scan.annotations = self._scan_annotations()

        return scan

    def _scan_annotations(self) -> list[_AnnoRowInfo]:
        comments = list(self.project.comments)
        dirty_reasons: dict[str, str] = {}

        for c in comments:
            text = (c.text or "").strip()

            if text == "" or text == _PLACEHOLDER_ANNO_TEXT:
                dirty_reasons[c.id] = "placeholder"

        # geometric overlap with shorter text = likely stale dup; equal length is left for the user
        for i, a in enumerate(comments):
            for j in range(i + 1, len(comments)):
                b = comments[j]

                if not _annotations_overlap(a, b):
                    continue

                ta = (a.text or "").strip()
                tb = (b.text or "").strip()

                if len(ta) < len(tb):
                    dirty_reasons.setdefault(a.id, "duplicate")
                elif len(tb) < len(ta):
                    dirty_reasons.setdefault(b.id, "duplicate")

        out: list[_AnnoRowInfo] = []

        for c in comments:
            text = (c.text or "").strip().replace("\n", " ")

            if len(text) > 80:
                text = text[:77] + "..."

            out.append(
                _AnnoRowInfo(
                    comment_id=c.id,
                    preview=text,
                    is_box=(c.w > 0 and c.h > 0),
                    is_dirty=c.id in dirty_reasons,
                    dirty_reason=dirty_reasons.get(c.id, ""),
                )
            )

        return out

    # ---- nodes section rebuild ----

    def _rebuild_nodes_section(self) -> None:
        self._clear_nodes_layout()

        self._node_rows = []
        self._group_rows = []

        scan = self._nodes_scan

        if not scan.rows:
            empty = QW.QLabel("This project has no nodes.")
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._nodes_rows_layout.addWidget(empty)

            self._nodes_box.setTitle("Nodes (empty)")
            return

        # rows are built once; _apply_filter_sort re-orders without rebuilding
        for info in scan.rows:
            n = self.project.nodes.get(info.node_id)
            color = self.project.label_color(n.label) if n and n.label else ""

            row = _NodeCleanupRow(
                info,
                group_color=color,
                drag_state=self._drag,
                parent=self._nodes_rows_container,
            )
            row.toggled.connect(self._refresh_estimate)
            row.toggled.connect(self._refresh_tree_opacity)
            self._node_rows.append(row)

        self._apply_filter_sort()

    def _clear_nodes_layout(self) -> None:
        """
        destructive wipe before a full rebuild;
        _apply_filter_sort detaches without deleting, so it skips this.
        """
        for r in self._node_rows:
            r.setParent(None)
            r.deleteLater()

        for g in self._group_rows:
            g.setParent(None)
            g.deleteLater()

        while self._nodes_rows_layout.count():
            it = self._nodes_rows_layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _rebuild_anno_section(self) -> None:
        while self._anno_rows_layout.count():
            it = self._anno_rows_layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.deleteLater()

        self._anno_rows = []

        annos = self._nodes_scan.annotations

        if not annos:
            empty = QW.QLabel("This project has no canvas annotations.")
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._anno_rows_layout.addWidget(empty)

            self._anno_box.setTitle("Annotations (empty)")
            return

        for info in annos:
            row = _AnnoCleanupRow(
                info,
                drag_state=self._drag,
                parent=self._anno_rows_container,
            )
            row.toggled.connect(self._refresh_estimate)
            self._anno_rows_layout.addWidget(row)
            self._anno_rows.append(row)

        dirty_count = sum(1 for a in annos if a.is_dirty)

        if dirty_count:
            self._anno_box.setTitle(
                f"Annotations ({len(annos)} total, {dirty_count} dirty)"
            )
        else:
            self._anno_box.setTitle(f"Annotations ({len(annos)} total)")

    # ---- build / test sets scan + rebuild ----

    def _scan_sets(
        self,
        sets: dict,
        node_attr: str,
    ) -> list[_SetRowInfo]:
        """
        node_attr ('command_set' / 'test_set') is the Node field pointing at this set kind.
        """
        out: list[_SetRowInfo] = []

        # mergeable detection needs the full CommandSet, not the lossy row info
        original_by_id: dict[str, object] = {}

        for cs in sorted(sets.values(), key=lambda s: (s.name or "").lower()):
            ref_paths: list[str] = []

            for n in self.project.nodes.values():
                if getattr(n, node_attr, None) == cs.id:
                    ref_paths.append(n.path)

            body = cs.body or ""
            loc = _count_loc(body)

            info = _SetRowInfo(
                set_id=cs.id,
                name=cs.name or "",
                description=cs.description or "",
                ref_count=len(ref_paths),
                ref_node_paths=ref_paths,
                loc=loc,
                is_empty=(loc == 0),
            )

            out.append(info)
            original_by_id[cs.id] = cs

        # ---- mergeable detection ----
        # key on normalized body + interpreter; winner keeps the refs
        groups: dict[tuple, list[_SetRowInfo]] = {}

        for info in out:
            if info.is_empty:
                continue

            cs = original_by_id.get(info.set_id)

            if cs is None:
                continue

            key = (_normalize_set_body(cs.body), cs.interpreter)
            groups.setdefault(key, []).append(info)

        for group in groups.values():
            if len(group) < 2:
                continue

            # winner = highest ref count, ties broken by name asc
            sorted_group = sorted(
                group,
                key=lambda i: (-i.ref_count, (i.name or "").lower()),
            )
            winner = sorted_group[0]

            for info in group:
                if info.set_id == winner.set_id:
                    continue

                info.mergeable_into_id = winner.set_id
                info.mergeable_into_name = winner.name

        return out

    def _rebuild_build_sets_section(self) -> None:
        self._rebuild_sets_section(
            sets=self._scan_sets(self.project.command_sets, "command_set"),
            container=self._build_sets_container,
            layout=self._build_sets_layout,
            box=self._build_sets_box,
            row_list_attr="_build_set_rows",
            title="Build sets",
            empty_msg="This project has no build sets.",
        )

    def _rebuild_test_sets_section(self) -> None:
        self._rebuild_sets_section(
            sets=self._scan_sets(self.project.test_sets, "test_set"),
            container=self._test_sets_container,
            layout=self._test_sets_layout,
            box=self._test_sets_box,
            row_list_attr="_test_set_rows",
            title="Test sets",
            empty_msg="This project has no test sets.",
        )

    def _rebuild_sets_section(
        self,
        *,
        sets: list[_SetRowInfo],
        container: QW.QWidget,
        layout: QW.QVBoxLayout,
        box: "CollapsibleGroupBox",
        row_list_attr: str,
        title: str,
        empty_msg: str,
    ) -> None:
        while layout.count():
            it = layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.deleteLater()

        rows: list[_SetCleanupRow] = []

        if not sets:
            empty = QW.QLabel(empty_msg)
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            layout.addWidget(empty)
            box.setTitle(f"{title} (empty)")
            setattr(self, row_list_attr, rows)
            return

        for info in sets:
            row = _SetCleanupRow(
                info,
                drag_state=self._drag,
                parent=container,
            )
            row.toggled.connect(self._refresh_estimate)
            layout.addWidget(row)
            rows.append(row)

        setattr(self, row_list_attr, rows)

        used = sum(1 for s in sets if s.ref_count > 0)
        unused = len(sets) - used

        if unused:
            box.setTitle(f"{title} ({len(sets)} total, {unused} unused)")
        else:
            box.setTitle(f"{title} ({len(sets)} total)")

    # ---- build / test sets quick actions ----
    # select-by-criterion actions are additive: they only flip matching rows on

    def _build_sets_select_all(self) -> None:
        for r in self._build_set_rows:
            r.set_checked(True)

    def _build_sets_select_unused(self) -> None:
        for r in self._build_set_rows:
            if r.info().ref_count == 0:
                r.set_checked(True)

    def _build_sets_select_empty(self) -> None:
        for r in self._build_set_rows:
            if r.info().is_empty:
                r.set_checked(True)

    def _build_sets_select_mergeable(self) -> None:
        for r in self._build_set_rows:
            if r.info().mergeable_into_id:
                r.set_checked(True)

    def _build_sets_deselect_all(self) -> None:
        for r in self._build_set_rows:
            r.set_checked(False)

    def _test_sets_select_all(self) -> None:
        for r in self._test_set_rows:
            r.set_checked(True)

    def _test_sets_select_unused(self) -> None:
        for r in self._test_set_rows:
            if r.info().ref_count == 0:
                r.set_checked(True)

    def _test_sets_select_empty(self) -> None:
        for r in self._test_set_rows:
            if r.info().is_empty:
                r.set_checked(True)

    def _test_sets_select_mergeable(self) -> None:
        for r in self._test_set_rows:
            if r.info().mergeable_into_id:
                r.set_checked(True)

    def _test_sets_deselect_all(self) -> None:
        for r in self._test_set_rows:
            r.set_checked(False)

    # ---- groups / locks / file ids scan + rebuild ----

    def _scan_groups(self) -> list[_GroupRowInfo]:
        out: list[_GroupRowInfo] = []
        p = self.project

        labels_sorted = sorted(
            p.labels.keys(),
            key=lambda lbl: (p.label_display_name(lbl) or lbl).lower(),
        )

        for lbl in labels_sorted:
            grp = p.labels[lbl]
            ref_paths = [n.path for n in p.nodes.values() if n.label == lbl]

            out.append(
                _GroupRowInfo(
                    label=lbl,
                    display_name=p.label_display_name(lbl) or lbl,
                    color=p.label_color(lbl),
                    description=grp.description or "",
                    ref_count=len(ref_paths),
                    ref_node_paths=ref_paths,
                )
            )

        return out

    def _scan_locks(self) -> list[_LockRowInfo]:
        out: list[_LockRowInfo] = []
        p = self.project

        for name in sorted(p.locks, key=str.lower):
            users: list[str] = []

            for cs in p.command_sets.values():
                if (getattr(cs, "lock", "") or "").strip() == name:
                    users.append(f"build set: {cs.name}")

            for cs in p.test_sets.values():
                if (getattr(cs, "lock", "") or "").strip() == name:
                    users.append(f"test set: {cs.name}")

            for n in p.nodes.values():
                if (getattr(n, "script_lock", "") or "").strip() == name:
                    users.append(f"script: {n.path}")

            out.append(
                _LockRowInfo(
                    name=name,
                    ref_count=len(users),
                    ref_targets=users,
                )
            )

        return out

    def _scan_file_ids(self) -> list[_FileIDRowInfo]:
        out: list[_FileIDRowInfo] = []
        p = self.project

        # cache id refs per body once (avoids re-scanning per rule)
        body_refs: list[tuple[str, set[str]]] = []

        for cs in p.command_sets.values():
            body_refs.append((f"build set: {cs.name}", _extract_id_refs(cs.body)))

        for cs in p.test_sets.values():
            body_refs.append((f"test set: {cs.name}", _extract_id_refs(cs.body)))

        for n in p.nodes.values():
            if n.kind == NodeKind.SCRIPT and n.script:
                body_refs.append((f"script: {n.path}", _extract_id_refs(n.script)))

        rules_sorted = sorted(
            p.file_ids.values(),
            key=lambda r: (r.id or "").lower(),
        )

        for rule in rules_sorted:
            users = [target for (target, refs) in body_refs if rule.id in refs]

            out.append(
                _FileIDRowInfo(
                    rule_id=rule.id,
                    pattern=rule.pattern,
                    description=rule.description or "",
                    color=rule.color or "",
                    ref_count=len(users),
                    ref_targets=users,
                )
            )

        # ---- mergeable detection ----
        # same pattern == same matcher; description merge happens in _apply_fids_cleanup
        groups: dict[str, list[_FileIDRowInfo]] = {}

        for info in out:
            if not info.pattern:
                continue

            groups.setdefault(info.pattern, []).append(info)

        for group in groups.values():
            if len(group) < 2:
                continue

            sorted_group = sorted(
                group,
                key=lambda i: (-i.ref_count, (i.rule_id or "").lower()),
            )
            winner = sorted_group[0]

            for info in group:
                if info.rule_id == winner.rule_id:
                    continue

                info.mergeable_into_id = winner.rule_id

        return out

    def _rebuild_groups_section(self) -> None:
        while self._groups_layout.count():
            it = self._groups_layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.deleteLater()

        self._group_clean_rows = []

        groups = self._scan_groups()

        if not groups:
            empty = QW.QLabel("This project has no groups.")
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._groups_layout.addWidget(empty)
            self._groups_box.setTitle("Groups (empty)")
            return

        for info in groups:
            row = _GroupCleanupRow(
                info,
                drag_state=self._drag,
                parent=self._groups_container,
            )
            row.toggled.connect(self._refresh_estimate)
            self._groups_layout.addWidget(row)
            self._group_clean_rows.append(row)

        unused = sum(1 for g in groups if g.ref_count == 0)

        if unused:
            self._groups_box.setTitle(
                f"Groups ({len(groups)} total, {unused} unused)"
            )
        else:
            self._groups_box.setTitle(f"Groups ({len(groups)} total)")

    def _rebuild_locks_section(self) -> None:
        while self._locks_layout.count():
            it = self._locks_layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.deleteLater()

        self._lock_rows = []

        locks = self._scan_locks()

        if not locks:
            empty = QW.QLabel("This project has no locks.")
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._locks_layout.addWidget(empty)
            self._locks_box.setTitle("Locks (empty)")
            return

        for info in locks:
            row = _LockCleanupRow(
                info,
                drag_state=self._drag,
                parent=self._locks_container,
            )
            row.toggled.connect(self._refresh_estimate)
            self._locks_layout.addWidget(row)
            self._lock_rows.append(row)

        unused = sum(1 for l in locks if l.ref_count == 0)

        if unused:
            self._locks_box.setTitle(
                f"Locks ({len(locks)} total, {unused} unused)"
            )
        else:
            self._locks_box.setTitle(f"Locks ({len(locks)} total)")

    def _rebuild_fids_section(self) -> None:
        while self._fids_layout.count():
            it = self._fids_layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.deleteLater()

        self._fid_rows = []

        fids = self._scan_file_ids()

        if not fids:
            empty = QW.QLabel("This project has no File ID rules.")
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._fids_layout.addWidget(empty)
            self._fids_box.setTitle("File ID rules (empty)")
            return

        for info in fids:
            row = _FileIDCleanupRow(
                info,
                drag_state=self._drag,
                parent=self._fids_container,
            )
            row.toggled.connect(self._refresh_estimate)
            self._fids_layout.addWidget(row)
            self._fid_rows.append(row)

        unused = sum(1 for r in fids if r.ref_count == 0)

        if unused:
            self._fids_box.setTitle(
                f"File ID rules ({len(fids)} total, {unused} unused)"
            )
        else:
            self._fids_box.setTitle(f"File ID rules ({len(fids)} total)")

    # ---- groups / locks / file ids quick actions ----

    def _groups_select_all(self) -> None:
        for r in self._group_clean_rows:
            r.set_checked(True)

    def _groups_select_unused(self) -> None:
        for r in self._group_clean_rows:
            if r.info().ref_count == 0:
                r.set_checked(True)

    def _groups_deselect_all(self) -> None:
        for r in self._group_clean_rows:
            r.set_checked(False)

    def _locks_select_all(self) -> None:
        for r in self._lock_rows:
            r.set_checked(True)

    def _locks_select_unused(self) -> None:
        for r in self._lock_rows:
            if r.info().ref_count == 0:
                r.set_checked(True)

    def _locks_deselect_all(self) -> None:
        for r in self._lock_rows:
            r.set_checked(False)

    def _fids_select_all(self) -> None:
        for r in self._fid_rows:
            r.set_checked(True)

    def _fids_select_unused(self) -> None:
        for r in self._fid_rows:
            if r.info().ref_count == 0:
                r.set_checked(True)

    def _fids_select_mergeable(self) -> None:
        for r in self._fid_rows:
            if r.info().mergeable_into_id:
                r.set_checked(True)

    def _fids_deselect_all(self) -> None:
        for r in self._fid_rows:
            r.set_checked(False)

    def _apply_filter_sort(self) -> None:
        # detach (don't delete) so rows can be re-added in the new order
        for r in self._node_rows:
            r.setParent(self._nodes_rows_container)
            self._nodes_rows_layout.removeWidget(r)

        for g in self._group_rows:
            g.setParent(None)
            g.deleteLater()

        self._group_rows = []

        # leftover here = empty-state label from a prior pass
        while self._nodes_rows_layout.count():
            it = self._nodes_rows_layout.takeAt(0)
            w = it.widget()

            if w is not None and w not in self._node_rows:
                w.deleteLater()

        visible: list[_NodeCleanupRow] = []

        for r in self._node_rows:
            n = self.project.nodes.get(r.info().node_id)

            if n is None:
                r.setVisible(False)
                continue

            visible.append(r)

        if not visible:
            msg = QW.QLabel("This project has no eligible nodes.")
            msg.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._nodes_rows_layout.addWidget(msg)
        else:
            self._render_buckets(visible)

        total = len(self._node_rows)

        if len(visible) == total:
            self._nodes_box.setTitle(f"Nodes ({total} total)")
        else:
            self._nodes_box.setTitle(f"Nodes ({len(visible)}/{total} shown)")

    # ---- bucket-and-summary rendering --------------------------------------

    def _render_buckets(self, visible: list[_NodeCleanupRow]) -> None:
        if self._sort_key == "group":
            buckets = self._bucketize_by_group(visible)
        elif self._sort_key == "tm":
            buckets = self._bucketize_by_tm(visible)
        elif self._sort_key == "out":
            buckets = self._bucketize_by_output(visible)
        else:
            # single synthetic bucket so the render path stays uniform
            buckets = [
                {
                    "id": "all",
                    "display": "All",
                    "color": "",
                    "children": sorted(visible, key=lambda r: r.info().bare_name.lower()),
                }
            ]

        for b in buckets:
            children = b["children"]

            if not children:
                continue

            expanded = self._group_expanded.get(b["id"], False)

            summary = _GroupSummaryRow(
                bucket_id=b["id"],
                display_name=b["display"],
                color=b["color"],
                children=children,
                expanded=expanded,
                drag_state=self._drag,
                parent=self._nodes_rows_container,
            )
            summary.expand_toggled.connect(
                lambda _bid=b["id"]: self._on_bucket_expand_toggled(_bid)
            )
            self._group_rows.append(summary)
            self._nodes_rows_layout.addWidget(summary)

            if expanded:
                for r in children:
                    r.setVisible(True)
                    r.set_indent(True)
                    self._nodes_rows_layout.addWidget(r)
            else:
                for r in children:
                    r.setVisible(False)

    def _bucketize_by_group(
        self,
        visible: list[_NodeCleanupRow],
    ) -> list[dict]:
        buckets: dict[str, list[_NodeCleanupRow]] = {}

        for r in visible:
            buckets.setdefault(r.info().label_prefix, []).append(r)

        for rows in buckets.values():
            rows.sort(key=lambda r: r.info().bare_name.lower())

        keys = list(buckets.keys())
        keys.sort(key=str.lower, reverse=not self._sort_asc)
        # ungrouped pinned to the bottom regardless of direction
        keys = [k for k in keys if k != ""] + ([""] if "" in buckets else [])

        out: list[dict] = []

        for label in keys:
            display = (
                self.project.label_display_name(label) or label
                if label else "Ungrouped"
            )
            color = self.project.label_color(label) if label else ""

            out.append(
                {
                    "id":       f"group:{label}" if label else "group:_ungrouped",
                    "display":  display,
                    "color":    color,
                    "children": buckets[label],
                }
            )

        return out

    def _bucketize_by_tm(
        self,
        visible: list[_NodeCleanupRow],
    ) -> list[dict]:
        with_tm = [r for r in visible if r.info().tm_count > 0]
        without_tm = [r for r in visible if r.info().tm_count == 0]

        with_tm.sort(
            key=lambda r: r.info().tm_size,
            reverse=not self._sort_asc,
        )
        without_tm.sort(key=lambda r: r.info().bare_name.lower())

        return [
            {
                "id":       "tm:yes",
                "display":  "With time machine",
                "color":    "",
                "children": with_tm,
            },
            {
                "id":       "tm:no",
                "display":  "Without time machine",
                "color":    "",
                "children": without_tm,
            },
        ]

    def _bucketize_by_output(
        self,
        visible: list[_NodeCleanupRow],
    ) -> list[dict]:
        with_out = [r for r in visible if r.info().last_output_size > 0]
        without_out = [r for r in visible if r.info().last_output_size == 0]

        with_out.sort(
            key=lambda r: r.info().last_output_size,
            reverse=not self._sort_asc,
        )
        without_out.sort(key=lambda r: r.info().bare_name.lower())

        return [
            {
                "id":       "out:yes",
                "display":  "With output",
                "color":    "",
                "children": with_out,
            },
            {
                "id":       "out:no",
                "display":  "Without output",
                "color":    "",
                "children": without_out,
            },
        ]

    def _on_bucket_expand_toggled(self, bucket_id: str) -> None:
        # mirror the summary's local expand state into the dialog-level map
        for g in self._group_rows:
            if g.bucket_id() == bucket_id:
                self._group_expanded[bucket_id] = g.is_expanded()
                break

        self._apply_filter_sort()

    # ---- nodes quick actions ----

    def _nodes_select_all(self) -> None:
        # every row, regardless of visibility (collapsed buckets count)
        for r in self._node_rows:
            r.set_all_checked(True)

    def _nodes_select_tm_only(self) -> None:
        for r in self._node_rows:
            if r.cb_tm.isEnabled():
                r.cb_tm.setChecked(True)
            if r.cb_output.isEnabled():
                r.cb_output.setChecked(False)

    def _nodes_select_output_only(self) -> None:
        for r in self._node_rows:
            if r.cb_output.isEnabled():
                r.cb_output.setChecked(True)
            if r.cb_tm.isEnabled():
                r.cb_tm.setChecked(False)

    def _nodes_deselect_all(self) -> None:
        for r in self._node_rows:
            r.set_all_checked(False)

    # ---- annotations quick actions ----

    def _annos_select_all(self) -> None:
        for r in self._anno_rows:
            r.set_checked(True)

    def _annos_select_dirty(self) -> None:
        # additive; doesn't clear existing selections
        for r in self._anno_rows:
            if r.info().is_dirty:
                r.set_checked(True)

    def _annos_deselect_all(self) -> None:
        for r in self._anno_rows:
            r.set_checked(False)

    # ---- estimate ----

    def _refresh_estimate(self) -> None:
        """
        debounce: collapse rapid bursts (Select-all etc.) to one recompute per tick.
        """
        if getattr(self, "_estimate_refresh_pending", False):
            return

        self._estimate_refresh_pending = True
        QC.QTimer.singleShot(0, self._do_refresh_estimate)

    def _do_refresh_estimate(self) -> None:
        self._estimate_refresh_pending = False

        total = 0

        for r in self._node_rows:
            info = r.info()

            if r.tm_checked():
                total += info.tm_size

            if r.output_checked():
                total += info.last_output_size

        # only top-level checked rows: parent.size already includes descendants
        for r in self._dangling_rows:
            if self._is_top_level_checked_dangling(r):
                total += r.info().size

        self._estimate_label.setText(f"Estimated cleanup: {_format_size(total)}")

    def _is_top_level_checked_dangling(
        self,
        row: "_DanglingCleanupRow",
    ) -> bool:
        """
        true when row is checked and no ancestor in its dangling chain is.
        """
        if not row.is_checked():
            return False

        cur = self._dangling_parent_index.get(row.rel_path())

        while cur:
            ancestor = self._dangling_row_by_path.get(cur)

            if ancestor is not None and ancestor.is_checked():
                return False

            cur = self._dangling_parent_index.get(cur)

        return True

    # ---- start ----

    def _on_start(self) -> None:
        """
        confirm every section before applying anything; first cancel aborts
        the whole run so half-confirmed state can't reach disk.
        """
        any_did = False

        node_tm_rows = [r for r in self._node_rows if r.tm_checked()]
        node_out_rows = [r for r in self._node_rows if r.output_checked()]
        chosen_annos = [r for r in self._anno_rows if r.is_checked()]
        chosen_build = [r for r in self._build_set_rows if r.is_checked()]
        chosen_test = [r for r in self._test_set_rows if r.is_checked()]
        chosen_groups = [r for r in self._group_clean_rows if r.is_checked()]
        chosen_locks = [r for r in self._lock_rows if r.is_checked()]
        chosen_fids = [r for r in self._fid_rows if r.is_checked()]
        chosen_dangling = [r for r in self._dangling_rows if r.is_checked()]

        if node_tm_rows or node_out_rows:
            if not self._confirm_nodes(node_tm_rows, node_out_rows):
                return

        if chosen_annos:
            if not self._confirm_annotations(chosen_annos):
                return

        if chosen_build:
            if not self._confirm_sets("build set", chosen_build):
                return

        if chosen_test:
            if not self._confirm_sets("test set", chosen_test):
                return

        if chosen_groups:
            if not self._confirm_groups(chosen_groups):
                return

        if chosen_locks:
            if not self._confirm_locks(chosen_locks):
                return

        if chosen_fids:
            if not self._confirm_fids(chosen_fids):
                return

        if chosen_dangling:
            if not self._confirm_dangling(chosen_dangling):
                return

        if node_tm_rows or node_out_rows:
            self._apply_node_cleanup(node_tm_rows, node_out_rows)
            any_did = True

        if chosen_annos:
            self._apply_anno_cleanup(chosen_annos)
            any_did = True

        if chosen_build:
            self._apply_sets_cleanup(
                chosen_build,
                self.project.command_sets,
                "command_set",
            )
            any_did = True

        if chosen_test:
            self._apply_sets_cleanup(
                chosen_test,
                self.project.test_sets,
                "test_set",
            )
            any_did = True

        if chosen_groups:
            self._apply_groups_cleanup(chosen_groups)
            any_did = True

        if chosen_locks:
            self._apply_locks_cleanup(chosen_locks)
            any_did = True

        if chosen_fids:
            self._apply_fids_cleanup(chosen_fids)
            any_did = True

        if chosen_dangling:
            self._apply_dangling_cleanup(chosen_dangling)
            any_did = True

        if any_did:
            try:
                self.project.save()

            except OSError:
                pass

            QW.QMessageBox.information(
                self,
                "Cleanup complete",
                "Cleanup finished. The dialog has been rescanned.",
            )

            self._rescan()

        else:
            QW.QMessageBox.information(
                self,
                "Nothing to clean",
                "Nothing was selected, or selected items had no removable data.",
            )

    # ---- confirmations ----

    def _confirm_nodes(
        self,
        tm_rows: list[_NodeCleanupRow],
        out_rows: list[_NodeCleanupRow],
    ) -> bool:
        # a node may appear in both lists; dedupe for the name display
        affected_ids = {r.node_id() for r in tm_rows} | {r.node_id() for r in out_rows}
        names: list[str] = []

        for r in self._node_rows:
            if r.node_id() in affected_ids:
                i = r.info()
                names.append(
                    f"{i.label_prefix}.{i.bare_name}"
                    if i.label_prefix else i.bare_name
                )

        shown = ", ".join(names[:8])
        extra = f" (+{len(names) - 8} more)" if len(names) > 8 else ""

        total_tm = sum(r.info().tm_size for r in tm_rows)
        total_out = sum(r.info().last_output_size for r in out_rows)
        total = total_tm + total_out

        text = f"This will affect <b>{len(affected_ids)}</b> node(s): {shown}{extra}."
        info = f"""
Time machine deletions: {len(tm_rows)} node(s), {_format_size(total_tm)}
Last-output deletions:  {len(out_rows)} node(s), {_format_size(total_out)}
Total: {_format_size(total)}

Last-output cleanup also resets each affected node's build state.
This cannot be undone.
"""

        return _yes_no(
            self,
            "Confirm node cleanup",
            text,
            informative=info,
            destructive=True,
        )

    def _confirm_annotations(self, rows: list[_AnnoCleanupRow]) -> bool:
        previews = [
            (r.info().preview or "(empty)") for r in rows
        ]
        shown = ", ".join(f'"{p}"' for p in previews[:5])
        extra = f" (+{len(previews) - 5} more)" if len(previews) > 5 else ""

        dirty = sum(1 for r in rows if r.info().is_dirty)

        text = f"This will permanently remove <b>{len(rows)}</b> annotation(s): {shown}{extra}."
        info = f"""
Dirty selected: {dirty}
Other selected: {len(rows) - dirty}

Annotations live on the canvas only - they are not backed up.
"""

        return _yes_no(
            self,
            "Confirm annotation removal",
            text,
            informative=info,
            destructive=True,
        )

    # ---- apply ----

    def _apply_node_cleanup(
        self,
        tm_rows: list[_NodeCleanupRow],
        out_rows: list[_NodeCleanupRow],
    ) -> None:
        for r in tm_rows:
            n = self.project.nodes.get(r.node_id())

            if n is None:
                continue

            hist = run_history.history_dir(self.project, n)

            if hist.is_dir():
                shutil.rmtree(hist, ignore_errors=True)

        # reset_node keeps generated_files / last_* in sync with disk
        for r in out_rows:
            try:
                self.project.reset_node(r.node_id())

            except Exception:
                pass

    def _apply_anno_cleanup(self, rows: list[_AnnoCleanupRow]) -> None:
        kill = {r.comment_id() for r in rows}
        self.project.comments = [c for c in self.project.comments if c.id not in kill]

    # ---- build / test set confirm + apply ----

    def _confirm_sets(self, kind: str, rows: list[_SetCleanupRow]) -> bool:
        """
        skips the warning when every selected row is unused AND empty.
        """
        needs_warn = [
            r for r in rows
            if r.info().ref_count > 0 or not r.info().is_empty
        ]

        if not needs_warn:
            return True

        kill_ids = {r.set_id() for r in rows}

        # redirected nodes keep behavior; unset nodes drop back to no set
        redirect_node_paths: list[str] = []
        unset_node_paths: list[str] = []
        seen_paths: set[str] = set()

        merge_targets: dict[str, str] = {}  # target id -> name

        for r in rows:
            info = r.info()
            target_id = info.mergeable_into_id
            target_survives = bool(target_id) and target_id not in kill_ids

            for p in info.ref_node_paths:
                if p in seen_paths:
                    continue

                seen_paths.add(p)

                if target_survives:
                    redirect_node_paths.append(p)
                    merge_targets[target_id] = info.mergeable_into_name
                else:
                    unset_node_paths.append(p)

        all_affected = sorted(
            set(redirect_node_paths) | set(unset_node_paths),
            key=str.lower,
        )

        set_names = [r.info().name for r in rows]
        shown_sets = ", ".join(f'"{n}"' for n in set_names[:5])
        extra_sets = f" (+{len(set_names) - 5} more)" if len(set_names) > 5 else ""

        empty_count = sum(1 for r in rows if r.info().is_empty)
        loc_lost = sum(r.info().loc for r in rows if not r.info().is_empty)

        info_lines: list[str] = []

        if redirect_node_paths and merge_targets:
            targets_str = ", ".join(f'"{n}"' for n in sorted(merge_targets.values()))
            info_lines.append(
                f"Redirected to merge target(s) {targets_str}: {len(redirect_node_paths)} node(s)"
            )

        if unset_node_paths:
            info_lines.append(f"Left without a {kind}: {len(unset_node_paths)} node(s)")

        if loc_lost > 0:
            info_lines.append(f"Lines of code lost: {loc_lost}")

        if empty_count > 0:
            info_lines.append(f"Empty {kind}(s) removed: {empty_count}")

        if all_affected:
            shown_paths = ", ".join(all_affected[:8])
            extra_paths = (
                f" (+{len(all_affected) - 8} more)"
                if len(all_affected) > 8 else ""
            )
            info_lines.append(f"\nAffected nodes: {shown_paths}{extra_paths}")

        text = f"This will delete <b>{len(rows)}</b> {kind}(s) ({shown_sets}{extra_sets})."

        return _yes_no(
            self,
            f"Confirm {kind} cleanup",
            text,
            informative="\n".join(info_lines),
            destructive=True,
        )

    def _apply_sets_cleanup(
        self,
        rows: list[_SetCleanupRow],
        store: dict,
        node_attr: str,
    ) -> None:
        kill_ids = {r.set_id() for r in rows}

        # nodes pointing at a killed set with a surviving merge target fold in;
        # the rest get unset
        redirect: dict[str, str] = {}

        for r in rows:
            target_id = r.info().mergeable_into_id

            if (
                target_id
                and target_id not in kill_ids
                and target_id in store
            ):
                redirect[r.set_id()] = target_id

        for n in self.project.nodes.values():
            sid = getattr(n, node_attr, None)

            if sid in kill_ids:
                setattr(n, node_attr, redirect.get(sid))

        for sid in kill_ids:
            store.pop(sid, None)

    # ---- groups confirm + apply ----

    def _confirm_groups(self, rows: list[_GroupCleanupRow]) -> bool:
        """
        skips the warning when every selected group is empty.
        """
        with_nodes = [r for r in rows if r.info().ref_count > 0]

        if not with_nodes:
            return True

        affected_paths: list[str] = []
        seen: set[str] = set()

        for r in with_nodes:
            for p in r.info().ref_node_paths:
                if p not in seen:
                    seen.add(p)
                    affected_paths.append(p)

        affected_paths.sort(key=str.lower)
        shown_nodes = ", ".join(affected_paths[:8])
        extra_nodes = (
            f" (+{len(affected_paths) - 8} more)"
            if len(affected_paths) > 8 else ""
        )

        group_names = [r.info().display_name for r in with_nodes]
        shown_groups = ", ".join(f'"{n}"' for n in group_names[:5])
        extra_groups = f" (+{len(group_names) - 5} more)" if len(group_names) > 5 else ""

        empty_extra = len(rows) - len(with_nodes)
        empty_line = (
            f"\n{empty_extra} additional empty group(s) removed silently."
            if empty_extra else ""
        )

        text = f"This will delete <b>{len(rows)}</b> group(s) ({shown_groups}{extra_groups}) AND <b>{len(affected_paths)}</b> of their member node(s)."
        info = f"""
Nodes to be deleted: {shown_nodes}{extra_nodes}{empty_line}

Deleting a node removes its folder, time machine and last output from disk. This cannot be undone.
"""

        return _yes_no(
            self,
            "Confirm group cleanup",
            text,
            informative=info,
            destructive=True,
        )

    def _apply_groups_cleanup(self, rows: list[_GroupCleanupRow]) -> None:
        for r in rows:
            label = r.label()

            doomed_ids = [
                n.id for n in list(self.project.nodes.values())
                if n.label == label
            ]

            for nid in doomed_ids:
                try:
                    self.project.remove_node(nid, delete_folder=True)

                except Exception:
                    pass

            self.project.labels.pop(label, None)

    # ---- locks confirm + apply ----

    def _confirm_locks(self, rows: list[_LockCleanupRow]) -> bool:
        with_uses = [r for r in rows if r.info().ref_count > 0]

        if not with_uses:
            return True

        targets: list[str] = []
        seen: set[str] = set()

        for r in with_uses:
            for t in r.info().ref_targets:
                if t not in seen:
                    seen.add(t)
                    targets.append(t)

        targets.sort(key=str.lower)
        shown_targets = "\n  - " + "\n  - ".join(targets[:8]) if targets else ""
        extra_targets = (
            f"\n  - (+{len(targets) - 8} more)"
            if len(targets) > 8 else ""
        )

        lock_names = [r.info().name for r in with_uses]
        shown_locks = ", ".join(f'"{n}"' for n in lock_names[:5])
        extra_locks = f" (+{len(lock_names) - 5} more)" if len(lock_names) > 5 else ""

        unused_extra = len(rows) - len(with_uses)
        unused_line = (
            f"\n{unused_extra} additional unused lock(s) removed silently."
            if unused_extra else ""
        )

        text = f"This will delete <b>{len(rows)}</b> lock(s) ({shown_locks}{extra_locks}) and unset them from <b>{len(targets)}</b> reference(s)."
        info = f"""
Lock will be cleared from:{shown_targets}{extra_targets}{unused_line}

The sets / scripts continue to work; they just lose their scheduler serialisation guarantee.
"""

        return _yes_no(
            self,
            "Confirm lock cleanup",
            text,
            informative=info,
            destructive=True,
        )

    def _apply_locks_cleanup(self, rows: list[_LockCleanupRow]) -> None:
        for r in rows:
            try:
                self.project.remove_lock(r.name())

            except Exception:
                pass

    # ---- file ids confirm + apply ----

    def _confirm_fids(self, rows: list[_FileIDCleanupRow]) -> bool:
        """
        skips the warning when every selected rule is unused and non-mergeable.
        """
        needs_warn = [
            r for r in rows
            if r.info().ref_count > 0 or r.info().mergeable_into_id
        ]

        if not needs_warn:
            return True

        kill_ids = {r.rule_id() for r in rows}

        # rewritten refs still match; orphans become dead placeholders
        redirected: list[str] = []
        orphaned: list[str] = []
        seen: set[str] = set()
        merge_targets: set[str] = set()

        for r in rows:
            info = r.info()
            target_id = info.mergeable_into_id
            target_survives = bool(target_id) and target_id not in kill_ids

            for t in info.ref_targets:
                if t in seen:
                    continue

                seen.add(t)

                if target_survives:
                    redirected.append(t)
                    merge_targets.add(target_id)
                else:
                    orphaned.append(t)

        redirected.sort(key=str.lower)
        orphaned.sort(key=str.lower)

        id_names = [r.info().rule_id for r in rows]
        shown_ids = ", ".join(f'"{n}"' for n in id_names[:5])
        extra_ids = f" (+{len(id_names) - 5} more)" if len(id_names) > 5 else ""

        info_lines: list[str] = []

        if redirected and merge_targets:
            targets_str = ", ".join(f'"{n}"' for n in sorted(merge_targets))
            shown = "\n  - " + "\n  - ".join(redirected[:6])
            extra = (
                f"\n  - (+{len(redirected) - 6} more)"
                if len(redirected) > 6 else ""
            )
            info_lines.append(f"Rewritten to merge target(s) {targets_str}:{shown}{extra}")

        if orphaned:
            shown = "\n  - " + "\n  - ".join(orphaned[:6])
            extra = (
                f"\n  - (+{len(orphaned) - 6} more)"
                if len(orphaned) > 6 else ""
            )
            info_lines.append(f"Left with orphan placeholders:{shown}{extra}")

        unused_extra = len(rows) - len(needs_warn)

        if unused_extra:
            info_lines.append(
                f"\n{unused_extra} additional unused File ID(s) removed silently."
            )

        text = f"This will delete <b>{len(rows)}</b> File ID rule(s) ({shown_ids}{extra_ids})."

        return _yes_no(
            self,
            "Confirm File ID cleanup",
            text,
            informative="\n\n".join(info_lines),
            destructive=True,
        )

    def _apply_fids_cleanup(self, rows: list[_FileIDCleanupRow]) -> None:
        """
        mergeable rules rewrite their {LOSER}/[LOSER] placeholders to the winner
        across every body; non-mergeable rules just get dropped.
        """
        kill_ids = {r.rule_id() for r in rows}

        redirect: dict[str, str] = {}
        # winner inherits the longest description in the merged set
        longest_desc: dict[str, str] = {}

        for r in rows:
            target_id = r.info().mergeable_into_id

            if (
                target_id
                and target_id not in kill_ids
                and target_id in self.project.file_ids
            ):
                redirect[r.rule_id()] = target_id

                if target_id not in longest_desc:
                    winner_rule = self.project.file_ids[target_id]
                    longest_desc[target_id] = winner_rule.description or ""

                loser_desc = r.info().description or ""

                if len(loser_desc) > len(longest_desc[target_id]):
                    longest_desc[target_id] = loser_desc

        if redirect:
            def _rewrite(text: str) -> str:
                for old_id, new_id in redirect.items():
                    text = text.replace(
                        "{" + old_id + "}",
                        "{" + new_id + "}",
                    )
                    text = text.replace(
                        "[" + old_id + "]",
                        "[" + new_id + "]",
                    )

                return text

            for cs in self.project.command_sets.values():
                if cs.body:
                    cs.body = _rewrite(cs.body)

            for cs in self.project.test_sets.values():
                if cs.body:
                    cs.body = _rewrite(cs.body)

            for n in self.project.nodes.values():
                if n.kind == NodeKind.SCRIPT and n.script:
                    n.script = _rewrite(n.script)

        for winner_id, desc in longest_desc.items():
            winner = self.project.file_ids.get(winner_id)

            if winner is not None and len(desc) > len(winner.description or ""):
                winner.description = desc

        for rule_id in kill_ids:
            self.project.file_ids.pop(rule_id, None)

    # ---- dangling confirm + apply ----

    def _confirm_dangling(self, rows: list[_DanglingCleanupRow]) -> bool:
        # parent rmtree subsumes its descendants, so only top-level rows
        # contribute size; counts still tally every checked row
        top_level = [r for r in rows if self._is_top_level_checked_dangling(r)]

        total_size = sum(r.info().size for r in top_level)
        dir_count = sum(1 for r in rows if r.info().is_dir)
        file_count = len(rows) - dir_count

        paths = [r.info().rel_path for r in top_level]
        shown = "\n  - " + "\n  - ".join(paths[:10])
        extra = (
            f"\n  - (+{len(paths) - 10} more)"
            if len(paths) > 10 else ""
        )

        text = f"This will permanently delete <b>{len(rows)}</b> dangling item(s) totalling <b>{_format_size(total_size)}</b>."
        info = f"""
Files: {file_count}
Folders: {dir_count}
Total size: {_format_size(total_size)}

Paths to delete:{shown}{extra}

Folders are removed recursively. This cannot be undone.
"""

        return _yes_no(
            self,
            "Confirm dangling cleanup",
            text,
            informative=info,
            destructive=True,
        )

    def _apply_dangling_cleanup(self, rows: list[_DanglingCleanupRow]) -> None:
        # rmtree on a parent already covers its checked children
        top_level = [
            r for r in rows
            if self._is_top_level_checked_dangling(r)
        ]

        for r in top_level:
            info = r.info()
            target = self.project.root / info.rel_path

            try:
                if info.is_dir:
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)

            except OSError:
                continue

    # ---- file tree scan + populate ----------------------------------------

    def _populate_file_tree(self) -> None:
        """
        kicks off the threaded scan; tree items are materialised on the
        main thread as directory_listed signals arrive.
        """
        self._scan_token += 1

        self._cancel_running_scan(wait=True)

        self._file_tree.clear()
        self._tree_tm_items = {}
        self._tree_output_items = {}
        self._tree_dangling_items = {}
        self._dangling_scan = []
        self._dangling_info_by_path = {}
        self._path_to_item = {}
        self._path_to_ctx = {}
        self._scan_stats = {"dirs": 0, "files": 0}
        self._animating_items = {}

        self._dot_timer.start()

        p = self.project

        if not p.root.exists():
            self._tree_loading_label.setText("")
            return

        # cache classifier inputs once per scan
        self._scan_group_names = set(p.labels.keys())
        self._scan_ungrouped_nodes = {
            n.name: n
            for n in p.nodes.values()
            if not n.label and n.kind != NodeKind.GROUP_OUTPUT
        }
        self._scan_grouped_nodes = {
            (n.label, n.name): n
            for n in p.nodes.values()
            if n.label and n.kind != NodeKind.GROUP_OUTPUT
        }

        # root is added synchronously so the user sees something during the scan
        root_item = self._new_tree_item(p.root.name, _TreeKind.ROOT)
        self._init_dir_size(root_item)
        self._file_tree.addTopLevelItem(root_item)
        root_item.setExpanded(True)

        root_key = str(p.root)
        self._path_to_item[root_key] = root_item
        self._path_to_ctx[root_key] = _ScanContext(level="root")

        self._tree_loading_label.setText("Scanning project folder...")

        self._scan_thread = QC.QThread(self)
        self._scan_worker = _ScanWorker(p.root)
        self._scan_worker.moveToThread(self._scan_thread)

        self._scan_worker.directory_listed.connect(self._on_directory_listed)
        self._scan_worker.scan_finished.connect(self._on_scan_finished)
        self._scan_thread.started.connect(self._scan_worker.run)

        # tear both down once the scan reports finished
        self._scan_worker.scan_finished.connect(self._scan_thread.quit)
        self._scan_thread.finished.connect(self._scan_worker.deleteLater)
        self._scan_thread.finished.connect(self._scan_thread.deleteLater)

        self._scan_thread.start()

    def _cancel_running_scan(self, *, wait: bool) -> None:
        try:
            self._dot_timer.stop()

        except RuntimeError:
            pass

        self._animating_items = {}

        if self._scan_worker is not None:
            try:
                self._scan_worker.stop()

            except RuntimeError:
                # worker already deleted by Qt
                pass

        if self._scan_thread is not None:
            try:
                self._scan_thread.quit()

                if wait:
                    self._scan_thread.wait(2000)

            except RuntimeError:
                pass

        self._scan_thread = None
        self._scan_worker = None

    @QC.Slot(object)
    def _on_directory_listed(self, info) -> None:
        if self._dialog_closed:
            return

        path_str = info["path"]
        dirs = info["dirs"]
        files = info["files"]

        parent_item = self._path_to_item.get(path_str)
        ctx = self._path_to_ctx.get(path_str)

        if parent_item is None or ctx is None:
            # stale signal from a cancelled scan
            return

        self._scan_stats["dirs"] += 1
        self._scan_stats["files"] += len(files)

        # fold the file count into the dangling-row entry for this dir
        di = self._dangling_info_by_path.get(path_str)

        if di is not None:
            di.file_count = len(files)

        if len(files) > _FILES_PER_DIR_LIMIT:
            file_total = sum(sz for _, sz in files)
            self._add_summary_item(parent_item, len(files), file_total)
            self._propagate_size(parent_item, file_total)
        else:
            for fpath_str, sz in files:
                f_path = Path(fpath_str)
                kind, _extra = self._classify_for_context(
                    ctx, f_path, is_dir=False
                )
                file_item = self._add_file_item(parent_item, f_path, kind, sz)

                if kind == _TreeKind.OUTPUT_FILE and ctx.node_id:
                    self._tree_output_items.setdefault(
                        ctx.node_id, []
                    ).append(file_item)
                elif kind == _TreeKind.DANGLING_FILE:
                    rel = str(f_path.relative_to(self.project.root)).replace("\\", "/")
                    self._tree_dangling_items[rel] = file_item
                    self._dangling_scan.append(
                        _DanglingRowInfo(
                            rel_path=rel, is_dir=False, size=sz, file_count=1,
                        )
                    )

                self._propagate_size(parent_item, sz)

        # pre-register dirs so later directory_listed signals can find them
        for dpath_str in dirs:
            d_path = Path(dpath_str)
            kind, extra = self._classify_for_context(ctx, d_path, is_dir=True)
            dir_item = self._new_tree_item(d_path.name, kind)
            parent_item.addChild(dir_item)
            self._init_dir_size(dir_item)

            sub_ctx = self._make_sub_context(ctx, kind, extra)

            if kind == _TreeKind.NODE_TM and ctx.node_id:
                self._tree_tm_items.setdefault(
                    ctx.node_id, []
                ).append(dir_item)

            elif kind == _TreeKind.DANGLING_DIR:
                rel = str(d_path.relative_to(self.project.root)).replace("\\", "/")
                d_info = _DanglingRowInfo(
                    rel_path=rel, is_dir=True, size=0, file_count=0,
                )
                self._tree_dangling_items[rel] = dir_item
                self._dangling_scan.append(d_info)
                self._dangling_info_by_path[dpath_str] = d_info

            self._path_to_item[dpath_str] = dir_item
            self._path_to_ctx[dpath_str] = sub_ctx

        # leaf dir done immediately; _mark_dir_done propagates up
        parent_item.setData(0, _PENDING_ROLE, len(dirs))

        if not dirs:
            self._mark_dir_done(parent_item)

        self._tree_loading_label.setText(
            f"Scanning... {self._scan_stats['dirs']} folders, {self._scan_stats['files']} files"
        )

    @QC.Slot()
    def _on_scan_finished(self) -> None:
        if self._dialog_closed:
            return

        self._dot_timer.stop()
        self._animating_items = {}

        # belt-and-suspenders for any dir the done-cascade missed
        self._finalize_pending_dots(self._file_tree.invisibleRootItem())

        # dangling rows were created with size=0; fold in the accumulated totals
        for info in self._dangling_scan:
            item = self._tree_dangling_items.get(info.rel_path)

            if item is not None:
                info.size = item.data(0, _SIZE_ROLE) or info.size

        self._tree_loading_label.setText("")
        self._rebuild_dangling_section()
        self._refresh_tree_opacity()

        # deleteLater wiring lives in _populate_file_tree
        self._scan_thread = None
        self._scan_worker = None

    def closeEvent(self, e) -> None:
        # stop the worker so it doesn't keep walking after the UI is gone
        self._dialog_closed = True
        self._cancel_running_scan(wait=True)
        super().closeEvent(e)

    # ---- classifier ----

    def _classify_for_context(
        self,
        ctx: _ScanContext,
        child: Path,
        *,
        is_dir: bool,
    ) -> tuple[str, object]:
        """
        returns (kind, extra); extra carries level-specific data
        (group label / node ref / etc).
        """
        name = child.name

        if ctx.level == "root":
            if not is_dir:
                if name == "project.json":
                    return (_TreeKind.PROJECT_FILE, None)

                if self.project.is_ignored(name):
                    return (_TreeKind.INTERNAL, None)

                return (_TreeKind.DANGLING_FILE, None)

            if name == self.project.GLOBAL_DIR_NAME:
                return (_TreeKind.SYSTEM_GLOBAL, None)

            if name == self.project.SHARED_DIR_NAME:
                return (_TreeKind.SYSTEM_SHARED, None)

            if name in self._scan_group_names:
                return (_TreeKind.GROUP, name)

            if name in self._scan_ungrouped_nodes:
                return (_TreeKind.NODE, self._scan_ungrouped_nodes[name])

            return (_TreeKind.DANGLING_DIR, None)

        if ctx.level == "group":
            if not is_dir:
                if self.project.is_ignored(name):
                    return (_TreeKind.INTERNAL, None)

                return (_TreeKind.DANGLING_FILE, None)

            node = self._scan_grouped_nodes.get((ctx.group_name, name))

            if node is not None:
                return (_TreeKind.NODE, node)

            return (_TreeKind.DANGLING_DIR, None)

        if ctx.level == "node":
            if not is_dir:
                if name in ctx.gen_set:
                    return (_TreeKind.OUTPUT_FILE, None)

                if self.project.is_ignored(name):
                    return (_TreeKind.INTERNAL, None)

                return (_TreeKind.REGULAR_FILE, None)

            if name == run_history.HISTORY_DIRNAME:
                return (_TreeKind.NODE_TM, None)

            return (_TreeKind.NODE_INNER, None)

        if ctx.level == "tm":
            return (
                _TreeKind.NODE_TM_REV if is_dir else _TreeKind.REGULAR_FILE,
                None,
            )

        # everything inside a dangling subtree is itself dangling so the
        # section can render the full tree with each child selectable
        if ctx.level == "dangling":
            if is_dir:
                return (_TreeKind.DANGLING_DIR, None)

            return (_TreeKind.DANGLING_FILE, None)

        # generic descent for everything else
        if is_dir:
            return (_TreeKind.REGULAR_DIR, None)

        return (_TreeKind.REGULAR_FILE, None)

    def _make_sub_context(
        self,
        parent_ctx: _ScanContext,
        kind: str,
        extra: object,
    ) -> _ScanContext:
        if kind == _TreeKind.GROUP:
            return _ScanContext(level="group", group_name=str(extra))

        if kind == _TreeKind.NODE:
            node = extra
            gen_set = set(
                (getattr(node, "generated_files", None) or [])
                + (getattr(node, "test_generated_files", None) or [])
            )
            return _ScanContext(
                level="node",
                node_id=node.id,
                gen_set=gen_set,
            )

        if kind == _TreeKind.NODE_TM:
            return _ScanContext(level="tm", node_id=parent_ctx.node_id)

        if kind == _TreeKind.DANGLING_DIR:
            return _ScanContext(level="dangling")

        return _ScanContext(level="generic")

    # ---- size propagation + walking-dot animation ----

    def _init_dir_size(self, item: "QW.QTreeWidgetItem") -> None:
        item.setData(0, _SIZE_ROLE, 0)
        item.setData(0, _DOT_POS_ROLE, 0)
        item.setData(0, _DOT_DIR_ROLE, 1)
        item.setData(0, _PENDING_ROLE, -1)

        self._animating_items[id(item)] = item

        self._render_item_size_cell(item)
        item.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)

    def _render_item_size_cell(self, item: "QW.QTreeWidgetItem") -> None:
        size = item.data(0, _SIZE_ROLE) or 0
        pending = item.data(0, _PENDING_ROLE)

        if pending is None or pending == 0:
            item.setText(2, _format_size(size))
            return

        pos = item.data(0, _DOT_POS_ROLE) or 0
        track = ["."] * _DOT_TRACK_LEN
        track[pos] = "·"

        item.setText(2, f"{_format_size(size)}  {''.join(track)}")

    def _tick_animating_dots(self) -> None:
        if not self._animating_items:
            return

        dead: list[int] = []

        for key, item in list(self._animating_items.items()):
            try:
                self._advance_item_dot(item)

            except RuntimeError:
                # underlying C++ item already destroyed
                dead.append(key)

        for key in dead:
            self._animating_items.pop(key, None)

    def _advance_item_dot(self, item: "QW.QTreeWidgetItem") -> None:
        pos = item.data(0, _DOT_POS_ROLE)

        if pos is None:
            pos = 0

        direction = item.data(0, _DOT_DIR_ROLE)

        if direction is None:
            direction = 1

        pos += direction

        if pos >= _DOT_TRACK_LEN - 1:
            pos = _DOT_TRACK_LEN - 1
            direction = -1
        elif pos <= 0:
            pos = 0
            direction = 1

        item.setData(0, _DOT_POS_ROLE, pos)
        item.setData(0, _DOT_DIR_ROLE, direction)

        self._render_item_size_cell(item)

    def _propagate_size(
        self,
        item: "QW.QTreeWidgetItem",
        delta: int,
    ) -> None:
        if delta <= 0:
            return

        cur = item

        while cur is not None:
            prev = cur.data(0, _SIZE_ROLE) or 0
            new = prev + delta
            cur.setData(0, _SIZE_ROLE, new)
            self._render_item_size_cell(cur)
            cur = cur.parent()

    def _mark_dir_done(self, item: "QW.QTreeWidgetItem") -> None:
        """
        swap walking-dot for the real size and cascade the done flag up.
        """
        item.setData(0, _PENDING_ROLE, 0)
        self._animating_items.pop(id(item), None)

        self._render_item_size_cell(item)

        parent = item.parent()

        if parent is None:
            return

        cur = parent.data(0, _PENDING_ROLE)

        if cur is None or cur <= 0:
            return

        new = cur - 1
        parent.setData(0, _PENDING_ROLE, new)

        if new == 0:
            self._mark_dir_done(parent)

    def _finalize_pending_dots(self, root: "QW.QTreeWidgetItem") -> None:
        """
        post-scan sweep for any item the done-cascade missed (eg unreadable dir).
        """
        stack = [root.child(i) for i in range(root.childCount())]

        while stack:
            it = stack.pop()
            pending = it.data(0, _PENDING_ROLE)

            if pending is not None and pending != 0:
                it.setData(0, _PENDING_ROLE, 0)
                size = it.data(0, _SIZE_ROLE) or 0
                it.setText(2, _format_size(size))

            for i in range(it.childCount()):
                stack.append(it.child(i))

    # ---- item factory ----

    def _new_tree_item(
        self,
        name: str,
        kind: str,
    ) -> "QW.QTreeWidgetItem":
        item = QW.QTreeWidgetItem([name, _KIND_LABEL.get(kind, ""), ""])
        item.setData(0, _KIND_ROLE, kind)

        icon_name = (
            _KIND_ICON_CLOSED.get(kind)
            or _KIND_ICON.get(kind, "")
        )

        if icon_name:
            item.setIcon(0, _icon(icon_name))

        # dangling items default to amber so they stand out at a glance
        if kind in (_TreeKind.DANGLING_DIR, _TreeKind.DANGLING_FILE):
            for col in range(3):
                item.setForeground(col, QG.QBrush(QG.QColor(_T.ACCENT_HOVER)))
        elif kind == _TreeKind.INTERNAL:
            for col in range(3):
                item.setForeground(col, QG.QBrush(QG.QColor(_T.FG_MUTED)))

        return item

    def _add_file_item(
        self,
        parent_item: "QW.QTreeWidgetItem",
        path: Path,
        kind: str,
        size: int,
    ) -> "QW.QTreeWidgetItem":
        item = self._new_tree_item(path.name, kind)
        item.setData(0, _SIZE_ROLE, size)
        parent_item.addChild(item)
        item.setText(2, _format_size(size))
        item.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
        return item

    def _add_summary_item(
        self,
        parent_item: "QW.QTreeWidgetItem",
        file_count: int,
        total_size: int,
    ) -> None:
        text = f"({file_count} files)"
        item = QW.QTreeWidgetItem([text, "Summary", _format_size(total_size)])
        item.setForeground(0, QG.QBrush(QG.QColor(_T.FG_MUTED)))
        item.setForeground(1, QG.QBrush(QG.QColor(_T.FG_MUTED)))
        item.setForeground(2, QG.QBrush(QG.QColor(_T.FG_MUTED)))
        item.setData(0, _KIND_ROLE, _TreeKind.SUMMARY)
        item.setData(0, _SIZE_ROLE, total_size)
        parent_item.addChild(item)

    # ---- dangling section rebuild ----

    def _rebuild_dangling_section(self) -> None:
        while self._dangling_layout.count():
            it = self._dangling_layout.takeAt(0)
            w = it.widget()

            if w is not None:
                w.deleteLater()

        self._dangling_rows = []
        self._dangling_parent_index: dict[str, str] = {}
        self._dangling_children_index = {}
        self._dangling_row_by_path = {}

        # sort by path-segment tuple so children render directly under their parent;
        # plain string sort would interleave siblings whose names share a prefix
        items = sorted(
            self._dangling_scan,
            key=lambda d: tuple(p.lower() for p in d.rel_path.split("/")),
        )

        if not items:
            empty = QW.QLabel(
                "No dangling files or folders detected under the project root."
            )
            empty.setStyleSheet(f"color: {_T.FG_MUTED}; padding: 6px;")
            self._dangling_layout.addWidget(empty)
            self._dangling_box.setTitle("Remove dangling files (none)")
            return

        all_paths = {d.rel_path for d in items}

        # closest dangling ancestor in the rel-path chain
        for d in items:
            parts = d.rel_path.split("/")
            parent = ""

            for k in range(len(parts) - 1, 0, -1):
                candidate = "/".join(parts[:k])

                if candidate in all_paths:
                    parent = candidate
                    break

            if parent:
                self._dangling_parent_index[d.rel_path] = parent
                self._dangling_children_index.setdefault(parent, []).append(
                    d.rel_path
                )

        depth_by_path: dict[str, int] = {}

        for d in items:
            depth = 0
            cur = self._dangling_parent_index.get(d.rel_path)

            while cur:
                depth += 1
                cur = self._dangling_parent_index.get(cur)

            depth_by_path[d.rel_path] = depth

        has_children: dict[str, bool] = {d.rel_path: False for d in items}

        for child, parent in self._dangling_parent_index.items():
            has_children[parent] = True

        for info in items:
            row = _DanglingCleanupRow(
                info,
                drag_state=self._drag,
                depth=depth_by_path[info.rel_path],
                has_children=has_children[info.rel_path],
                parent=self._dangling_container,
            )
            row.toggled.connect(lambda r=row: self._on_dangling_row_toggled(r))
            row.collapse_toggled.connect(self._refresh_dangling_visibility)
            self._dangling_layout.addWidget(row)
            self._dangling_rows.append(row)
            self._dangling_row_by_path[info.rel_path] = row

        # only top-level entries: parent.size already includes nested children
        total_size = sum(
            d.size
            for d in items
            if d.rel_path not in self._dangling_parent_index
        )
        self._dangling_box.setTitle(
            f"Remove dangling files ({len(items)} item(s), {_format_size(total_size)})"
        )

        # rows default collapsed; hide descendants right after build
        self._refresh_dangling_visibility()

    def _refresh_dangling_visibility(self) -> None:
        collapsed = {
            r.rel_path() for r in self._dangling_rows if r.is_collapsed()
        }

        for r in self._dangling_rows:
            hidden = False
            cur = self._dangling_parent_index.get(r.rel_path())

            while cur:
                if cur in collapsed:
                    hidden = True
                    break

                cur = self._dangling_parent_index.get(cur)

            r.setVisible(not hidden)

    def _on_dangling_toggled(self) -> None:
        self._refresh_estimate()
        self._refresh_tree_opacity()

    def _on_dangling_row_toggled(self, row: _DanglingCleanupRow) -> None:
        """
        cascade the toggle down to descendants and re-derive each ancestor's
        tri-state so partly-selected parents read as PartiallyChecked.
        """
        if self._dangling_syncing:
            return

        self._dangling_syncing = True

        try:
            checked = row.is_checked()
            rel = row.rel_path()

            self._propagate_dangling_check(rel, checked)

            cur = self._dangling_parent_index.get(rel)

            while cur:
                ancestor = self._dangling_row_by_path.get(cur)

                if ancestor is not None:
                    self._sync_dangling_parent_state(ancestor)

                cur = self._dangling_parent_index.get(cur)

        finally:
            self._dangling_syncing = False

        self._on_dangling_toggled()

    def _propagate_dangling_check(
        self,
        parent_path: str,
        checked: bool,
    ) -> None:
        for child_path in self._dangling_children_index.get(parent_path, []):
            child_row = self._dangling_row_by_path.get(child_path)

            if child_row is None:
                continue

            if child_row.cb.isChecked() != checked:
                child_row.cb.setChecked(checked)

            self._propagate_dangling_check(child_path, checked)

    def _sync_all_dangling_parents(self, *, leaf_only: bool = False) -> None:
        """
        re-derive every parent's tri-state from its children, deepest-first.
        leaf_only caps parents at PartiallyChecked so leaf-only quick actions
        can't sneak a fully-selected parent that would rmtree the whole subtree.
        """
        parents = [r for r in self._dangling_rows if r._has_children]
        parents.sort(key=lambda r: r.rel_path().count("/"), reverse=True)

        for r in parents:
            self._sync_dangling_parent_state(r, leaf_only=leaf_only)

    def _sync_dangling_parent_state(
        self,
        parent_row: _DanglingCleanupRow,
        *,
        leaf_only: bool = False,
    ) -> None:
        states = []

        for cp in self._dangling_children_index.get(parent_row.rel_path(), []):
            cr = self._dangling_row_by_path.get(cp)

            if cr is None:
                continue

            states.append(cr.cb.checkState())

        if not states:
            return

        # don't demote a fully-checked parent the user set earlier
        if leaf_only and parent_row.cb.checkState() == Qt.Checked:
            return

        all_checked = all(s == Qt.Checked for s in states)
        none_checked = all(s == Qt.Unchecked for s in states)

        if all_checked:
            new_state = Qt.PartiallyChecked if leaf_only else Qt.Checked
        elif none_checked:
            new_state = Qt.Unchecked
        else:
            new_state = Qt.PartiallyChecked

        parent_row.cb.setCheckState(new_state)

    # ---- dangling quick actions ----

    def _dangling_select_all(self) -> None:
        # _syncing has to cover the parent sync too, or its setCheckState
        # signals cascade back down and clobber the children we just set
        self._dangling_syncing = True

        try:
            for r in self._dangling_rows:
                r.cb.setChecked(True)

            self._sync_all_dangling_parents()

        finally:
            self._dangling_syncing = False

        self._on_dangling_toggled()

    def _dangling_select_empty(self) -> None:
        # restrict to leaf empty folders, otherwise the sync could promote a
        # non-leaf parent to Checked and rmtree the whole subtree
        parents_with_children = set(self._dangling_children_index.keys())

        self._dangling_syncing = True

        try:
            for r in self._dangling_rows:
                info = r.info()
                is_leaf = info.rel_path not in parents_with_children

                if (
                    info.is_dir
                    and info.size == 0
                    and info.file_count == 0
                    and is_leaf
                ):
                    r.cb.setChecked(True)

            # must stay inside _syncing or the Partial cascade undoes the leaves
            self._sync_all_dangling_parents(leaf_only=True)

        finally:
            self._dangling_syncing = False

        self._on_dangling_toggled()

    def _dangling_deselect_all(self) -> None:
        self._dangling_syncing = True

        try:
            for r in self._dangling_rows:
                r.cb.setChecked(False)

            self._sync_all_dangling_parents()

        finally:
            self._dangling_syncing = False

        self._on_dangling_toggled()

    # ---- tree opacity sync ----

    def _refresh_tree_opacity(self) -> None:
        """
        debounce: collapse rapid bursts of cb toggles to one repaint per tick.
        """
        if self._opacity_refresh_pending:
            return

        self._opacity_refresh_pending = True
        QC.QTimer.singleShot(0, self._do_refresh_tree_opacity)

    def _do_refresh_tree_opacity(self) -> None:
        # queued rows go red+strikethrough; ancestors get a "current → future" readout
        self._opacity_refresh_pending = False

        self._reset_future_deltas(self._file_tree.invisibleRootItem())

        tm_checked: set[str] = set()

        for r in self._node_rows:
            if r.tm_checked():
                tm_checked.add(r.node_id())

        for node_id, items in self._tree_tm_items.items():
            on = node_id in tm_checked

            for it in items:
                self._mark_for_delete(it, on)

                if on:
                    self._propagate_future_delta(it, it.data(0, _SIZE_ROLE) or 0)

        out_checked: set[str] = set()

        for r in self._node_rows:
            if r.output_checked():
                out_checked.add(r.node_id())

        for node_id, items in self._tree_output_items.items():
            on = node_id in out_checked

            for it in items:
                self._mark_for_delete(it, on)

                if on:
                    self._propagate_future_delta(it, it.data(0, _SIZE_ROLE) or 0)

        # only top-level checked rows propagate; descendants are subsumed by the cascade
        dang_checked: set[str] = set()

        for r in self._dangling_rows:
            if r.is_checked():
                dang_checked.add(r.rel_path())

        for rel, item in self._tree_dangling_items.items():
            on = rel in dang_checked
            self._mark_for_delete(item, on, base_kind=_TreeKind.DANGLING_FILE)

            if not on:
                continue

            # skip if an ancestor is checked - its propagation already covers us
            cur = self._dangling_parent_index.get(rel)
            ancestor_checked = False

            while cur:
                if cur in dang_checked:
                    ancestor_checked = True
                    break

                cur = self._dangling_parent_index.get(cur)

            if not ancestor_checked:
                self._propagate_future_delta(item, item.data(0, _SIZE_ROLE) or 0)

        self._refresh_future_size_display(self._file_tree.invisibleRootItem())

    def _mark_for_delete(
        self,
        item: "QW.QTreeWidgetItem",
        on: bool,
        *,
        base_kind: str = "",
    ) -> None:
        if on:
            self._paint_branch_red(item)
        else:
            self._restore_branch_defaults(item)

    def _paint_branch_red(self, item: "QW.QTreeWidgetItem") -> None:
        red = QG.QBrush(QG.QColor(_T.STATUS_FAILED))
        strike = QG.QFont()
        strike.setStrikeOut(True)

        stack = [item]

        while stack:
            it = stack.pop()
            it.setData(0, _MARKED_ROLE, True)

            for col in range(3):
                it.setForeground(col, red)
                it.setFont(col, strike)

            for i in range(it.childCount()):
                stack.append(it.child(i))

    def _restore_branch_defaults(self, item: "QW.QTreeWidgetItem") -> None:
        plain = QG.QFont()
        plain.setStrikeOut(False)

        stack = [item]

        while stack:
            it = stack.pop()
            it.setData(0, _MARKED_ROLE, False)
            kind = it.data(0, _KIND_ROLE) or ""

            if kind in (_TreeKind.DANGLING_FILE, _TreeKind.DANGLING_DIR):
                brush = QG.QBrush(QG.QColor(_T.ACCENT_HOVER))
            elif kind == _TreeKind.INTERNAL or kind == _TreeKind.SUMMARY:
                brush = QG.QBrush(QG.QColor(_T.FG_MUTED))
            else:
                brush = QG.QBrush(QG.QColor(_T.FG_PRIMARY))

            for col in range(3):
                it.setForeground(col, brush)
                it.setFont(col, plain)

            for i in range(it.childCount()):
                stack.append(it.child(i))

    def _default_size_brush(self, item: "QW.QTreeWidgetItem") -> QG.QBrush:
        kind = item.data(0, _KIND_ROLE) or ""
        
        if kind in (_TreeKind.DANGLING_FILE, _TreeKind.DANGLING_DIR):
            return QG.QBrush(QG.QColor(_T.ACCENT_HOVER))
        
        if kind in (_TreeKind.INTERNAL, _TreeKind.SUMMARY):
            return QG.QBrush(QG.QColor(_T.FG_MUTED))
        
        return QG.QBrush(QG.QColor(_T.FG_PRIMARY))

    def _reset_future_deltas(self, root: "QW.QTreeWidgetItem") -> None:
        for i in range(root.childCount()):
            child = root.child(i)
            child.setData(0, _FUTURE_DELTA_ROLE, 0)
            self._reset_future_deltas(child)

    def _propagate_future_delta(
        self,
        item: "QW.QTreeWidgetItem",
        delta: int,
    ) -> None:
        """
        only ancestors accumulate; the item itself is already queued for delete
        and doesn't need a 'current → future' readout.
        """
        if delta <= 0:
            return

        parent = item.parent()

        while parent is not None:
            prev = parent.data(0, _FUTURE_DELTA_ROLE) or 0
            parent.setData(0, _FUTURE_DELTA_ROLE, prev + delta)
            parent = parent.parent()

    def _refresh_future_size_display(
        self,
        root: "QW.QTreeWidgetItem",
    ) -> None:
        for i in range(root.childCount()):
            child = root.child(i)
            delta = child.data(0, _FUTURE_DELTA_ROLE) or 0
            current = child.data(0, _SIZE_ROLE) or 0
            marked = bool(child.data(0, _MARKED_ROLE))

            if delta > 0:
                future = max(0, current - delta)
                child.setText(
                    2,
                    f"{_format_size(current)} → {_format_size(future)}",
                )

                if not marked:
                    # blue so it doesn't read as amber/dangling
                    child.setForeground(
                        2, QG.QBrush(QG.QColor(_FUTURE_SIZE_COLOR))
                    )
            else:
                child.setText(2, _format_size(current))

                if not marked:
                    # revert, otherwise stale blue lingers after deselection
                    child.setForeground(2, self._default_size_brush(child))

            self._refresh_future_size_display(child)


# ---- shared confirm popup --------------------------------------------------


def _yes_no(
    parent: QW.QWidget,
    title: str,
    text: str,
    *,
    informative: str = "",
    destructive: bool = False,
) -> bool:
    box = QW.QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    box.setTextFormat(Qt.RichText)

    if informative:
        # RichText collapses raw newlines to spaces; <br> keeps line breaks
        box.setInformativeText(informative.replace("\n", "<br>"))

    icon = _icon("delete")
    pix = icon.pixmap(48, 48)

    if not pix.isNull():
        box.setIconPixmap(pix)

    role = (
        QW.QMessageBox.DestructiveRole
        if destructive
        else QW.QMessageBox.AcceptRole
    )

    yes = box.addButton("Yes, clean up", role)
    cancel_btn = box.addButton("Cancel", QW.QMessageBox.RejectRole)
    _T.style_cancel_button(cancel_btn)

    box.setDefaultButton(cancel_btn)
    box.exec()

    return box.clickedButton() is yes
