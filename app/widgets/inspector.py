from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal

from ..core.model import (
    Project,
    Node,
    Comment,
    is_ran,
    is_active,
    BuildState,
    Interpreter,
    NodeKind,
    TestState,
)
from ..core.utils import format_size as _format_size
from .. import theme as _T
from .icons import app_icon as _icon, group_diamond_icon


VARIES_TEXT = "<varies>"


def _safe_size(path: Path) -> str:
    try:
        return _format_size(path.stat().st_size)
    except OSError:
        return ""


def _format_duration(seconds: float) -> str:
    """
    short wall-clock duration: "Ns" < 60s | "M:SS" < 1h | "H:MM:SS" otherwise
    """
    s = max(0.0, float(seconds))

    if s < 60:
        return f"{s:.1f}s" if s < 10 else f"{int(s)}s"

    total = int(s)

    if total < 3600:
        return f"{total // 60}:{total % 60:02d}"

    return f"{total // 3600}:{(total % 3600) // 60:02d}:{total % 60:02d}"


# hashed-from-ID so the same File ID always picks up the same tint
_FILE_ID_PALETTE = (
    "#a3b18a", "#8aa3b1", "#c19a6b", "#9a4f7e", "#7a8e6c",
    "#7a6c8e", "#8e7a6c", "#6c8e7a", "#a16207", "#5b7d3a",
    "#a04848", "#9aa3a5",
)


def _file_id_color(
    file_id: str,
    project: Project | None = None,
) -> QG.QColor:
    if project is not None:
        rule = project.file_ids.get(file_id)

        if rule is not None:
            override = (getattr(rule, "color", "") or "").strip()

            if override:
                c = QG.QColor(override)

                if c.isValid():
                    return c

    h = int(hashlib.md5(file_id.encode("utf-8")).hexdigest()[:6], 16)

    return QG.QColor(_FILE_ID_PALETTE[h % len(_FILE_ID_PALETTE)])


class NoWheelComboBox(QW.QComboBox):
    """
    ignores wheel events so parent scroll doesn't drift the selection
    """

    def wheelEvent(self, event: QG.QWheelEvent) -> None:
        event.ignore()


class _DepRowWidget(QW.QWidget):
    """
    dependencies row: path on the left, colour-tinted group pill on the right
    """

    PILL_PAD_X = 8
    PILL_FONT_PT = 8

    def __init__(
        self,
        path: str,
        group_label: str,
        group_color: str,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        self._path = path
        self._group_label = group_label
        self._group_color = group_color

        self.setMinimumHeight(24)

    def paintEvent(self, event) -> None:
        painter = QG.QPainter(self)
        painter.setRenderHint(QG.QPainter.Antialiasing, True)
        painter.setRenderHint(QG.QPainter.TextAntialiasing, True)

        rect = self.rect().adjusted(8, 0, -8, 0)
        right_edge = rect.right()

        # pill first - leaves the path label what room it has
        if self._group_label:
            pill_font = QG.QFont()
            pill_font.setPointSize(self.PILL_FONT_PT)
            pill_font.setBold(True)
            painter.setFont(pill_font)

            fm = painter.fontMetrics()
            text_w = fm.horizontalAdvance(self._group_label)
            pill_w = text_w + 2 * self.PILL_PAD_X
            pill_h = max(16, fm.height() + 4)

            pill_rect = QC.QRectF(
                right_edge - pill_w,
                rect.center().y() - pill_h / 2,
                pill_w, pill_h,
            )

            tint = QG.QColor(self._group_color)
            tint.setAlpha(170)
            painter.setBrush(QG.QBrush(tint))
            painter.setPen(QG.QPen(QG.QColor(self._group_color).lighter(140), 1))
            painter.drawRoundedRect(pill_rect, pill_h / 2, pill_h / 2)

            painter.setPen(QG.QPen(QG.QColor("#ffffff")))
            painter.drawText(pill_rect, Qt.AlignCenter, self._group_label)

            right_edge = pill_rect.left() - 8

        path_font = QG.QFont()
        path_font.setPointSize(9)
        painter.setFont(path_font)
        painter.setPen(QG.QPen(QG.QColor(_T.FG_PRIMARY)))

        path_fm = painter.fontMetrics()
        path_avail = max(0, int(right_edge - rect.left()))
        path_text = path_fm.elidedText(self._path, Qt.ElideMiddle, path_avail)

        baseline_y = (
            rect.center().y() + path_fm.ascent() / 2 - path_fm.descent() / 2
        )

        painter.drawText(rect.left(), int(baseline_y), path_text)


class ReorderableListWidget(QW.QListWidget):
    """
    fires rows_reordered after internal-move drops - Qt's rowsMoved is unreliable
    """

    rows_reordered = Signal()

    def dropEvent(self, event):
        super().dropEvent(event)
        self.rows_reordered.emit()


def _make_icon_button(
    icon_name: str,
    tooltip: str,
    on_click=None,
    *,
    size: int = 36,
) -> QW.QToolButton:
    btn = QW.QToolButton()
    btn.setIcon(_icon(icon_name))
    btn.setIconSize(QC.QSize(size - 12, size - 12))
    btn.setToolTip(tooltip)
    btn.setAutoRaise(False)
    btn.setFixedSize(size, size)
    btn.setCursor(Qt.PointingHandCursor)

    btn.setStyleSheet(f"""
        QToolButton {{
            background: {_T.BG_PANEL};
            border: 1px solid {_T.BORDER};
            border-radius: 6px;
            padding: 0;
        }}
        QToolButton:hover {{
            background: {_T.BG_HOVER};
            border-color: {_T.ACCENT_HOVER};
        }}
        QToolButton:pressed {{
            background: {_T.ACCENT_SOFT};
            border-color: {_T.ACCENT};
        }}
        QToolButton:disabled {{
            background: {_T.BG_APP};
            border-color: {_T.BORDER_SOFT};
        }}
    """)

    if on_click is not None:
        btn.clicked.connect(on_click)

    return btn


class _StatusPill(QW.QWidget):
    """
    canvas-style build/test pill with optional muted suffix to the right
    """

    HEIGHT = 18

    def __init__(self, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self._label = ""
        self._color = QG.QColor(_T.STATUS_NEW)
        self._suffix = ""

        self.setMinimumHeight(self.HEIGHT + 4)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet("background: transparent; border: 0;")

    def set_state(
        self,
        label: str,
        color_hex: str,
        suffix: str = "",
    ) -> None:
        self._label = label or ""
        self._color = (
            QG.QColor(color_hex) if color_hex else QG.QColor(_T.STATUS_NEW)
        )
        self._suffix = suffix or ""

        self.update()

    def paintEvent(self, _e):
        if not self._label:
            return

        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        font = QG.QFont()
        font.setPointSize(8)
        font.setBold(True)
        p.setFont(font)

        fm = p.fontMetrics()

        # leading dot slot (14 px) + text + trailing padding (10 px)
        text_w = fm.horizontalAdvance(self._label)
        pill_w = text_w + 14 + 10
        pill_h = self.HEIGHT
        cy = self.height() / 2
        x = 0
        y = cy - pill_h / 2

        rect = QC.QRectF(x, y, pill_w, pill_h)
        p.setPen(Qt.NoPen)
        p.setBrush(QG.QBrush(self._color))
        p.drawRoundedRect(rect, pill_h / 2, pill_h / 2)

        p.setBrush(QG.QBrush(QG.QColor("white")))
        p.drawEllipse(QC.QPointF(x + 9.0, cy), 3.0, 3.0)

        p.setPen(QG.QPen(QG.QColor("white")))
        text_rect = QC.QRectF(x + 16, y, pill_w - 18, pill_h)
        p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, self._label)

        if self._suffix:
            sub_font = QG.QFont()
            sub_font.setPointSize(8)
            p.setFont(sub_font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_SECONDARY)))

            sf_rect = QC.QRectF(
                x + pill_w + 8, y,
                self.width() - (x + pill_w + 8), pill_h,
            )

            p.drawText(sf_rect, Qt.AlignVCenter | Qt.AlignLeft, self._suffix)


class _ColorSwatchButton(QW.QFrame):
    """
    clickable colour swatch - one widget covers swatch + picker trigger
    """

    clicked = Signal()

    def __init__(self, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self._color = QG.QColor("#3a363f")
        self._hover = False

        self.setMinimumSize(80, 56)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self.setMouseTracking(True)
        self.setToolTip("Click to pick a tint color")

        # transparent so the painted swatch is the only visible rect
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet("background: transparent; border: 0;")

    def setColor(self, color: QG.QColor) -> None:
        if not color.isValid():
            return

        self._color = QG.QColor(color)

        self.update()

    def color(self) -> QG.QColor:
        return QG.QColor(self._color)

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
            e.accept()
            return

        super().mousePressEvent(e)

    def paintEvent(self, _e):
        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        # inset by half-pen so the stroke isn't clipped at the bounds
        rect = QC.QRectF(self.rect()).adjusted(0.8, 0.8, -0.8, -0.8)
        p.setBrush(QG.QBrush(self._color))

        if self._hover:
            p.setPen(QG.QPen(QG.QColor(_T.ACCENT_HOVER), 1.6))
        else:
            p.setPen(QG.QPen(QG.QColor(_T.BORDER), 1.0))

        p.drawRoundedRect(rect, 6, 6)


class CollapsibleGroupBox(QW.QFrame):
    """
    rounded section container - put your layout on box.body(), not on box
    """

    toggled_collapsed = Signal(str, bool)

    def __init__(
        self,
        title: str,
        parent: QW.QWidget | None = None,
        *,
        icon: str | None = None,
    ):
        super().__init__(parent)

        self._title_text = title
        self._icon_name = icon
        self._expanded = True

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._header = QW.QToolButton()
        self._header.setCheckable(True)
        self._header.setChecked(True)

        if icon:
            self._header.setIcon(_icon(icon))
            self._header.setIconSize(QC.QSize(18, 18))

        self._header.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._header.setCursor(Qt.PointingHandCursor)
        self._header.setText(self._compose_title())
        self._header.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)

        # checked state squares off the bottom corners so header + body
        # read as one rounded rectangle when expanded
        self._header.setStyleSheet(f"""
            QToolButton {{
                text-align: left; padding: 6px 10px;
                background: {_T.BG_PANEL};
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
        """)

        self._header.toggled.connect(self._on_header_toggled)
        outer.addWidget(self._header)

        self._body = QW.QFrame()
        self._body.setObjectName("_collapsible_body")
        self._body.setStyleSheet(f"""
            #_collapsible_body {{
                background: {_T.BG_PANEL};
                border: 1px solid {_T.BORDER_SOFT};
                border-top: 0;
                border-bottom-left-radius: 8px;
                border-bottom-right-radius: 8px;
            }}
        """)

        outer.addWidget(self._body)

    def body(self) -> QW.QWidget:
        return self._body

    # ---- QGroupBox-compatible API ----

    def isChecked(self) -> bool:
        return self._expanded

    def setChecked(self, checked: bool) -> None:
        if bool(checked) == self._expanded:
            return

        self._header.setChecked(bool(checked))

    def setTitle(self, title: str) -> None:
        self._title_text = title
        self._header.setText(self._compose_title())

    def _compose_title(self) -> str:
        # leading padding when an icon is set - QToolButton doesn't expose
        # icon/text spacing
        if self._icon_name:
            return "  " + self._title_text

        return self._title_text

    def title(self) -> str:
        return self._title_text

    def _on_header_toggled(self, checked: bool) -> None:
        self._expanded = bool(checked)

        self._header.setText(self._compose_title())
        self._body.setVisible(self._expanded)
        self.toggled_collapsed.emit(self.objectName(), not self._expanded)


class FileDropTree(QW.QTreeWidget):
    """
    accepts OS file drops; double-click on parent/group FID rows emits
    fid_origin_focus_requested(fid) instead of toggling expand state
    """

    FID_META_ROLE = Qt.UserRole + 10

    files_dropped = Signal(list)
    fid_origin_focus_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            paths = [
                u.toLocalFile() for u in event.mimeData().urls()
                if u.toLocalFile()
            ]
            paths = [p for p in paths if Path(p).exists() and Path(p).is_file()]

            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return

        super().dropEvent(event)

    def mouseDoubleClickEvent(self, event):
        # parent/group FID rows -> jump to source rather than expand
        idx = self.indexAt(event.position().toPoint())
        item = self.itemFromIndex(idx) if idx.isValid() else None

        if item is not None and item.parent() is None:
            meta = item.data(0, self.FID_META_ROLE)

            if (
                isinstance(meta, tuple)
                and len(meta) == 2
                and meta[1] in ("parent", "group")
            ):
                self.fid_origin_focus_requested.emit(meta[0])
                event.accept()
                return

        super().mouseDoubleClickEvent(event)


class InspectorPanel(QW.QWidget):
    """
    edits and views one or more nodes at a time
    """

    request_run = Signal(str)
    request_test = Signal(str)
    request_cancel = Signal(str)
    request_delete = Signal(str)

    # main window listens so it can demote node + descendants to OK_STALE
    self_files_changed = Signal(str)

    request_focus_node = Signal(str)

    # also pops the inline script editor for script-kind nodes
    request_edit_build_set = Signal(str)

    request_time_machine = Signal(str)
    node_modified = Signal(str)
    parents_modified = Signal(str)
    comment_modified = Signal(str)
    comment_deleted = Signal(str)

    # payload: {"kind": "comment_text" | "comment_color",
    #           "comment_id": str, "label": str, "old": Any, "new": Any}
    comment_edit_committed = Signal(dict)

    # payload: {"kind": "name" | "comment" | "passthrough" | "command_set"
    #                 | "test_set" | "label" | "parent_ids",
    #           "node_id": str, "label": str, "old": Any, "new": Any}
    edit_committed = Signal(dict)

    # MainWindow folds everything between begin/end into one history entry
    begin_edit_group = Signal(str)
    end_edit_group = Signal()

    # (node_ids, target_disabled_state) - cascades down on disable, up on enable
    disabled_toggle_requested = Signal(list, bool)

    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project
        self._current_ids: list[str] = []

        # remembered expansion state of the Files & ID matches tree, keyed by
        # node id then top-level item label; survives node/FS-watcher refresh
        self._files_expansion: dict[str, dict[str, bool]] = {}

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        # page 0 = placeholder, page 1 = node editor, page 2 = comment editor
        self._stack = QW.QStackedWidget()
        outer.addWidget(self._stack)

        # ---- placeholder page ----

        placeholder = QW.QWidget()
        ph_layout = QW.QVBoxLayout(placeholder)
        ph_layout.setAlignment(Qt.AlignCenter)

        ph_label = QW.QLabel(
            "No node selected\n\nClick a node in the canvas to view\n"
            "and edit its properties."
        )
        ph_label.setAlignment(Qt.AlignCenter)
        ph_label.setStyleSheet("color: #6f6a64; font-size: 13px;")
        ph_layout.addWidget(ph_label)

        self._stack.addWidget(placeholder)

        # ---- editor page: sticky header / scroll / sticky action bar ----

        editor_page = QW.QWidget()
        editor_layout = QW.QVBoxLayout(editor_page)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(0)

        # ---- sticky header (outside the scroll area) ----

        # objectName is REQUIRED - header_tint_qss scopes by #name to keep the
        # gradient from bleeding into child labels
        self._header_wrap = QW.QWidget()
        self._header_wrap.setObjectName("inspector_header_wrap")
        self._header_wrap.setStyleSheet(
            _T.header_tint_qss("inspector_header_wrap", None)
        )

        # lazily installed when the active node is disabled
        self._header_opacity_effect = None

        header_wrap = self._header_wrap
        header_root = QW.QVBoxLayout(header_wrap)
        header_root.setContentsMargins(8, 8, 8, 10)
        header_root.setSpacing(2)

        header_row = QW.QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        self._header_icon = QW.QLabel()
        self._header_icon.setFixedSize(28, 28)
        self._header_icon.setScaledContents(True)
        header_row.addWidget(self._header_icon)

        self._header = QW.QLabel("")
        self._header.setStyleSheet(
            "font-size: 17px; font-weight: bold; color: #e2e8f0;"
        )
        header_row.addWidget(self._header, 1)
        header_root.addLayout(header_row)

        self._status_label = QW.QLabel("")
        self._status_label.setStyleSheet("color: #94a3b8;")
        self._status_label.setWordWrap(True)
        header_root.addWidget(self._status_label)

        editor_layout.addWidget(header_wrap)

        # ---- scrollable section list ----

        scroll = QW.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QW.QFrame.NoFrame)
        editor_layout.addWidget(scroll, 1)

        _content = QW.QWidget()
        scroll.setWidget(_content)

        root = QW.QVBoxLayout(_content)
        root.setContentsMargins(8, 8, 8, 8)

        # ---- name / comment ----

        meta_box = CollapsibleGroupBox("Metadata", icon="metadata")
        meta_box.setObjectName("inspector_section_metadata")
        meta_form = QW.QFormLayout(meta_box.body())

        # name row: non-editable group prefix + editable bare name
        name_row = QW.QWidget()
        name_row.setStyleSheet("background: transparent;")
        name_layout = QW.QHBoxLayout(name_row)
        name_layout.setContentsMargins(0, 0, 0, 0)
        name_layout.setSpacing(0)

        self._name_prefix_label = QW.QLabel("")
        self._name_prefix_label.setVisible(False)
        name_layout.addWidget(self._name_prefix_label)

        self._name_edit = QW.QLineEdit()
        self._name_edit.editingFinished.connect(self._on_name_changed)
        name_layout.addWidget(self._name_edit, 1)

        meta_form.addRow("Name:", name_row)

        # entries come from the project registry (Project Settings -> Groups)
        self._label_combo = NoWheelComboBox()
        self._label_combo.setEditable(False)
        self._label_combo.activated.connect(lambda _i: self._on_label_changed())
        meta_form.addRow("Group:", self._label_combo)

        self._comment_edit = QW.QPlainTextEdit()
        self._comment_edit.setMaximumHeight(70)
        self._comment_edit.textChanged.connect(self._on_comment_changed)
        meta_form.addRow("Comment:", self._comment_edit)

        self._passthrough_cb = QW.QCheckBox(
            "Pass-through (expose parents' files to children)"
        )
        self._passthrough_cb.setToolTip(
            "When enabled, downstream nodes can resolve File IDs through "
            "this node's parents as if they were this node's outputs - "
            "unless this node has a local file matching the ID."
        )
        self._passthrough_cb.toggled.connect(self._on_passthrough_changed)

        # implicit-on for group-output nodes; row hidden in that case
        self._passthrough_label = QW.QLabel("Behavior:")
        meta_form.addRow(self._passthrough_label, self._passthrough_cb)

        self._disabled_cb = QW.QCheckBox("Disabled (skip on Run / Test / queue)")
        self._disabled_cb.setToolTip(
            "When enabled, this node refuses to start a build or test. "
            "Any descendant whose dependency chain crosses this node is "
            "skipped too so a chain Run / Run-with-parents doesn't silently stall."
        )
        self._disabled_cb.toggled.connect(self._on_disabled_changed)
        self._disabled_label = QW.QLabel("")
        meta_form.addRow(self._disabled_label, self._disabled_cb)

        root.addWidget(meta_box)

        # ---- dependencies ----

        self._deps_box = CollapsibleGroupBox(
            "Dependencies (parents)", icon="dependencies",
        )
        self._deps_box.setObjectName("inspector_section_deps")
        deps_layout = QW.QVBoxLayout(self._deps_box.body())

        self._deps_list = ReorderableListWidget()
        self._deps_list.setSelectionMode(QW.QListWidget.SingleSelection)
        self._deps_list.setDragDropMode(QW.QAbstractItemView.InternalMove)
        self._deps_list.setDefaultDropAction(Qt.MoveAction)
        self._deps_list.rows_reordered.connect(self._on_deps_rows_moved)
        self._deps_list.itemDoubleClicked.connect(
            self._on_dep_item_double_clicked
        )

        # blockSignals on the view doesn't block model rowsMoved during rebuild
        self._deps_rebuilding = False

        self._deps_list.setMinimumHeight(120)
        self._deps_list.setMaximumHeight(180)
        deps_layout.addWidget(self._deps_list)

        deps_btns = QW.QHBoxLayout()
        b_add = _make_icon_button("add", "Add parent...", self._on_add_parent)
        b_rm = _make_icon_button(
            "remove", "Remove selected parent", self._on_remove_parent,
        )
        b_up = _make_icon_button(
            "arrow_up",
            "Move selected parent up. Order matters: when several parents "
            "expose a file with the same ID, the first match wins.",
            lambda: self._on_move_parent(-1),
        )
        b_down = _make_icon_button(
            "arrow_down", "Move selected parent down",
            lambda: self._on_move_parent(+1),
        )
        deps_btns.addWidget(b_add)
        deps_btns.addWidget(b_rm)
        deps_btns.addWidget(b_up)
        deps_btns.addWidget(b_down)
        deps_btns.addStretch()
        deps_layout.addLayout(deps_btns)

        root.addWidget(self._deps_box)

        # ---- files & ID matches ----

        self._files_box = CollapsibleGroupBox(
            "Source files (from parents and project)", icon="files",
        )
        self._files_box.setObjectName("inspector_section_files")
        files_layout = QW.QVBoxLayout(self._files_box.body())

        filter_row = QW.QHBoxLayout()

        self._filter_matched_cb = QW.QCheckBox("Matched only")
        self._filter_matched_cb.setToolTip(
            "When checked, hides IDs that have no associated files"
        )
        self._filter_matched_cb.setChecked(True)
        self._filter_matched_cb.toggled.connect(self._refresh_files)
        filter_row.addWidget(self._filter_matched_cb)

        self._show_ignored_cb = QW.QCheckBox("Show ignored files")
        self._show_ignored_cb.setToolTip(
            "Reveal files that match the project's ignore patterns "
            "(.htkgraph_run.sh, .htkgraph_log.txt, etc.) - read-only "
            "view, they're still skipped during ID resolution."
        )
        self._show_ignored_cb.toggled.connect(self._refresh_files)
        filter_row.addWidget(self._show_ignored_cb)
        filter_row.addStretch()

        files_layout.addLayout(filter_row)

        self._files_tree = FileDropTree()
        self._files_tree.setHeaderLabels(["Name / ID", "Info", "Size"])
        self._files_tree.setRootIsDecorated(True)
        self._files_tree.setColumnWidth(0, 220)
        self._files_tree.setColumnWidth(1, 110)
        self._files_tree.setMinimumHeight(200)
        self._files_tree.files_dropped.connect(self._on_files_dropped)
        self._files_tree.itemDoubleClicked.connect(
            self._on_file_tree_double_clicked
        )
        self._files_tree.fid_origin_focus_requested.connect(
            self._on_fid_origin_focus_requested
        )
        files_layout.addWidget(self._files_tree)

        hint = QW.QLabel("Tip: drag files here from your file manager.")
        hint.setStyleSheet("color: #6f6a64; font-size: 11px;")
        files_layout.addWidget(hint)

        files_btns = QW.QHBoxLayout()
        b_add_files = _make_icon_button(
            "add_file", "Add files...", self._on_add_files,
        )
        b_new_for_id = _make_icon_button(
            "add", "Create empty file for ID...", self._on_create_empty_for_id,
        )
        b_open_folder = _make_icon_button(
            "open_folder", "Open node folder", self._on_open_folder,
        )
        b_del_file = _make_icon_button(
            "delete", "Delete selected file", self._on_delete_file,
        )
        b_refresh = _make_icon_button("refresh", "Refresh", self.refresh)
        files_btns.addWidget(b_add_files)
        files_btns.addWidget(b_new_for_id)
        files_btns.addWidget(b_open_folder)
        files_btns.addWidget(b_del_file)
        files_btns.addWidget(b_refresh)
        files_btns.addStretch()
        files_layout.addLayout(files_btns)

        root.addWidget(self._files_box)

        # ---- generated files ----

        self._gen_box = CollapsibleGroupBox(
            "Generated files (from last run)", icon="generated",
        )
        self._gen_box.setObjectName("inspector_section_generated")
        gen_layout = QW.QVBoxLayout(self._gen_box.body())

        self._gen_tree = QW.QTreeWidget()
        self._gen_tree.setHeaderLabels(["Name / ID", "Info", "Size"])
        self._gen_tree.setRootIsDecorated(True)
        self._gen_tree.setColumnWidth(0, 220)
        self._gen_tree.setColumnWidth(1, 110)
        self._gen_tree.setMinimumHeight(160)
        self._gen_tree.itemDoubleClicked.connect(
            self._on_file_tree_double_clicked
        )
        gen_layout.addWidget(self._gen_tree)

        gen_hint = QW.QLabel(
            "These were created by this node's last run. They aren't matched "
            "as inputs for this node, but child nodes can use them."
        )
        gen_hint.setStyleSheet("color: #6f6a64; font-size: 11px;")
        gen_hint.setWordWrap(True)
        gen_layout.addWidget(gen_hint)

        root.addWidget(self._gen_box)

        # ---- per-node script variables ({@VAR}, never enter the shell env) ----

        self._vars_box = CollapsibleGroupBox(
            "Script variables  {@NAME}", icon="vars",
        )
        self._vars_box.setObjectName("inspector_section_vars")
        vbox_layout = QW.QVBoxLayout(self._vars_box.body())

        self._vars_hint = QW.QLabel(
            "Reference these inside the build/test script as {@NAME}. "
            "Names auto-detected from the active script are shown first."
        )
        self._vars_hint.setStyleSheet("color: #6f6a64; font-size: 11px;")
        self._vars_hint.setWordWrap(True)
        vbox_layout.addWidget(self._vars_hint)

        self._vars_table = QW.QTableWidget(0, 3)
        self._vars_table.setHorizontalHeaderLabels(["Name", "Value", "Used"])
        self._vars_table.horizontalHeader().setSectionResizeMode(
            0, QW.QHeaderView.ResizeToContents,
        )
        self._vars_table.horizontalHeader().setSectionResizeMode(
            1, QW.QHeaderView.Stretch,
        )
        self._vars_table.horizontalHeader().setSectionResizeMode(
            2, QW.QHeaderView.ResizeToContents,
        )
        self._vars_table.verticalHeader().setVisible(False)
        self._vars_table.setMinimumHeight(110)
        self._vars_table.itemChanged.connect(self._on_script_vars_edited)
        vbox_layout.addWidget(self._vars_table)

        vrow = QW.QHBoxLayout()
        b_add_var = _make_icon_button(
            "add", "Add row", self._on_add_script_var_row,
        )
        b_rm_var = _make_icon_button(
            "remove", "Remove selected rows", self._on_remove_script_var_rows,
        )
        b_detect_var = _make_icon_button(
            "detect",
            "Scan the active build/test set for {@NAME} references and "
            "add missing rows.",
            self._on_detect_script_vars,
        )
        vrow.addWidget(b_add_var)
        vrow.addWidget(b_rm_var)
        vrow.addWidget(b_detect_var)
        vrow.addStretch()
        vbox_layout.addLayout(vrow)

        root.addWidget(self._vars_box)

        # ---- per-node environment variables ----
        # same name as project-wide env -> node wins

        self._env_box = CollapsibleGroupBox(
            "Environment variables (per node)", icon="env",
        )
        self._env_box.setObjectName("inspector_section_env")
        ebox_layout = QW.QVBoxLayout(self._env_box.body())

        env_hint = QW.QLabel(
            "Exported into the run shell before the script body. "
            "Override matching project-wide entries; keep blank for none."
        )
        env_hint.setStyleSheet("color: #6f6a64; font-size: 11px;")
        env_hint.setWordWrap(True)
        ebox_layout.addWidget(env_hint)

        self._env_table = QW.QTableWidget(0, 2)
        self._env_table.setHorizontalHeaderLabels(["Name", "Value"])
        self._env_table.horizontalHeader().setSectionResizeMode(
            0, QW.QHeaderView.ResizeToContents,
        )
        self._env_table.horizontalHeader().setSectionResizeMode(
            1, QW.QHeaderView.Stretch,
        )
        self._env_table.verticalHeader().setVisible(False)
        self._env_table.setMinimumHeight(90)
        self._env_table.itemChanged.connect(self._on_env_vars_edited)
        ebox_layout.addWidget(self._env_table)

        erow = QW.QHBoxLayout()
        b_add_env = _make_icon_button(
            "add", "Add row", self._on_add_env_var_row,
        )
        b_rm_env = _make_icon_button(
            "remove", "Remove selected rows", self._on_remove_env_var_rows,
        )
        erow.addWidget(b_add_env)
        erow.addWidget(b_rm_env)
        erow.addStretch()
        ebox_layout.addLayout(erow)

        root.addWidget(self._env_box)

        # gates change signals while we rebuild both tables from the model
        self._vars_loading: bool = False

        # ---- inline script (script-kind nodes only) ----
        # build / group nodes show Build & Test below; script nodes show this

        from .code_editor import CompletingCodeEdit

        self._script_box = CollapsibleGroupBox("Script", icon="script")
        self._script_box.setObjectName("inspector_section_script")
        script_form = QW.QFormLayout(self._script_box.body())

        self._script_interp = NoWheelComboBox()
        self._script_interp.setFocusPolicy(Qt.StrongFocus)
        self._script_interp.addItem("WSL bash", Interpreter.WSL_BASH)
        self._script_interp.addItem("Windows cmd", Interpreter.WINDOWS_CMD)
        self._script_interp.currentIndexChanged.connect(
            self._on_script_interp_changed
        )
        script_form.addRow("Interpreter:", self._script_interp)

        wrap_row = QW.QHBoxLayout()
        wrap_row.setContentsMargins(0, 0, 0, 0)

        self._script_use_prefix_cb = QW.QCheckBox("Use global prefix")
        self._script_use_prefix_cb.setToolTip(
            "Prepend the project-wide script prefix for this node's "
            "interpreter (Project Settings -> Scripts) when running."
        )
        self._script_use_prefix_cb.toggled.connect(
            self._on_script_use_global_changed
        )

        self._script_use_suffix_cb = QW.QCheckBox("Use global suffix")
        self._script_use_suffix_cb.setToolTip(
            "Append the project-wide script suffix for this node's "
            "interpreter when running."
        )
        self._script_use_suffix_cb.toggled.connect(
            self._on_script_use_global_changed
        )

        wrap_row.addWidget(self._script_use_prefix_cb)
        wrap_row.addWidget(self._script_use_suffix_cb)
        wrap_row.addStretch()
        script_form.addRow("Globals:", wrap_row)

        self._script_lock_combo = NoWheelComboBox()
        self._script_lock_combo.setFocusPolicy(Qt.StrongFocus)
        self._script_lock_combo.setToolTip(
            "Serialise this script with any other set / script carrying the "
            "same lock - only one holder runs at a time. Manage lock names "
            "in Project Settings -> Locks."
        )
        self._script_lock_combo.currentIndexChanged.connect(
            self._on_script_lock_changed
        )
        script_form.addRow("Lock:", self._script_lock_combo)

        self._script_edit = CompletingCodeEdit()
        self._script_edit.setMinimumHeight(160)
        self._script_edit.setPlaceholderText(
            "# Inline script body. {NODE_DIR}, {NODE_NAME}, "
            "{PROJECT_DIR}, {SHARED_DIR}, {o} are available."
        )
        self._script_edit.textChanged.connect(self._on_script_changed)
        script_form.addRow("Body:", self._script_edit)

        popout_row = QW.QHBoxLayout()

        self._script_wrap_cb = QW.QCheckBox("Word wrap")
        self._script_wrap_cb.toggled.connect(
            lambda on: self._script_edit.set_word_wrap(on)
        )
        popout_row.addWidget(self._script_wrap_cb)

        self._script_linenums_cb = QW.QCheckBox("Line numbers")
        self._script_linenums_cb.setChecked(True)
        self._script_linenums_cb.toggled.connect(
            lambda on: self._script_edit.set_show_line_numbers(on)
        )
        popout_row.addWidget(self._script_linenums_cb)
        popout_row.addStretch()

        self._script_popout_btn = _make_icon_button(
            "popout",
            "Open script in a larger editor window (Ctrl+E)",
            self._on_script_popout,
        )
        popout_row.addWidget(self._script_popout_btn)
        script_form.addRow("", popout_row)

        self._script_status_label = _StatusPill()
        script_form.addRow("Status:", self._script_status_label)

        # build/test pills are hidden for script nodes; the user still wants
        # stdout/stderr inline -> dedicated tail (stderr first, then stdout)
        self._script_output_tail = QW.QPlainTextEdit()
        self._script_output_tail.setReadOnly(True)
        self._script_output_tail.setMinimumHeight(90)
        self._script_output_tail.setMaximumHeight(140)

        s_tail_font = QG.QFont()
        s_tail_font.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        s_tail_font.setPointSize(9)
        self._script_output_tail.setFont(s_tail_font)
        self._script_output_tail.setPlaceholderText("(no output yet)")
        script_form.addRow("Output tail:", self._script_output_tail)

        root.addWidget(self._script_box)

        # ---- build + test set + run / reset ----

        self._cmd_box = CollapsibleGroupBox("Build && test", icon="build_test")
        self._cmd_box.setObjectName("inspector_section_buildtest")
        cmd_box = self._cmd_box
        cmd_form = QW.QFormLayout(cmd_box.body())

        self._cmd_combo = NoWheelComboBox()
        self._cmd_combo.setFocusPolicy(Qt.StrongFocus)
        self._cmd_combo.currentIndexChanged.connect(self._on_cmd_changed)
        cmd_form.addRow("Build set:", self._cmd_combo)

        self._build_status_label = _StatusPill()
        cmd_form.addRow("Build status:", self._build_status_label)

        self._test_combo = NoWheelComboBox()
        self._test_combo.setFocusPolicy(Qt.StrongFocus)
        self._test_combo.currentIndexChanged.connect(self._on_test_changed)
        cmd_form.addRow("Test set:", self._test_combo)

        self._test_status_label = _StatusPill()
        cmd_form.addRow("Test status:", self._test_status_label)

        # shared tail across both phases
        self._output_tail = QW.QPlainTextEdit()
        self._output_tail.setReadOnly(True)
        self._output_tail.setMinimumHeight(90)
        self._output_tail.setMaximumHeight(140)

        tail_font = QG.QFont()
        tail_font.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        tail_font.setPointSize(9)
        self._output_tail.setFont(tail_font)
        self._output_tail.setPlaceholderText("(no output yet)")
        cmd_form.addRow("Output tail:", self._output_tail)

        self._open_full_output_btn = _make_icon_button(
            "output",
            "Open the full transcript of the last run in the file preview dialog.",
            self._on_open_full_output,
        )
        cmd_form.addRow(self._open_full_output_btn)

        root.addWidget(cmd_box)
        root.addStretch()

        # ---- sticky action bar (outside the scroll area) ----

        self._run_btn = _make_icon_button(
            "run", "Run this node", self._on_run,
        )
        self._test_btn = _make_icon_button(
            "test",
            "Run only the test phase. Available when the node has been "
            "successfully built (or is manual) and has a test set.",
            self._on_test,
        )
        self._cancel_btn = _make_icon_button(
            "cancel", "Cancel run/test", self._on_cancel,
        )
        self._cancel_btn.setEnabled(False)

        self._reset_btn = _make_icon_button(
            "reset",
            "Delete files this node generated and clear its run state.",
            self._on_reset,
        )
        self._time_btn = _make_icon_button(
            "time_machine",
            "Restore this node's generated files and run metadata from a past run.",
            self._on_time_machine,
        )

        # script nodes only - reads .htkgraph_output.txt via FilePreviewDialog
        self._output_btn = _make_icon_button(
            "output",
            "Open the script's output file in the preview dialog.",
            self._on_open_script_output,
        )
        self._output_btn.setEnabled(False)

        self._delete_btn = _make_icon_button(
            "delete", "Delete this node...", self._on_delete_node,
        )

        self._action_bar = QW.QWidget()
        self._action_bar.setStyleSheet(
            f"""
            background: {_T.BG_APP};
            border-top: 1px solid {_T.BORDER_SOFT};
            """
        )

        action_row = QW.QHBoxLayout(self._action_bar)
        action_row.setContentsMargins(8, 6, 8, 6)
        action_row.addWidget(self._run_btn)
        action_row.addWidget(self._test_btn)
        action_row.addWidget(self._output_btn)
        action_row.addWidget(self._cancel_btn)
        action_row.addWidget(self._reset_btn)
        action_row.addWidget(self._time_btn)
        action_row.addStretch()

        action_row.addWidget(self._delete_btn)
        editor_layout.addWidget(self._action_bar)

        self._stack.addWidget(editor_page)

        # ---- comment editor page ----
        # same three-section layout as the node editor: sticky header /
        # scroll / sticky action bar

        comment_page = QW.QWidget()
        cp_layout = QW.QVBoxLayout(comment_page)
        cp_layout.setContentsMargins(0, 0, 0, 0)
        cp_layout.setSpacing(0)

        self._cmt_header_wrap = QW.QWidget()
        self._cmt_header_wrap.setObjectName("inspector_cmt_header_wrap")
        self._cmt_header_wrap.setStyleSheet(
            _T.header_tint_qss("inspector_cmt_header_wrap", None)
        )

        cmt_header_wrap = self._cmt_header_wrap
        cmt_header_root = QW.QVBoxLayout(cmt_header_wrap)
        cmt_header_root.setContentsMargins(8, 8, 8, 6)

        cmt_header_row = QW.QHBoxLayout()
        cmt_header_row.setContentsMargins(0, 0, 0, 0)
        cmt_header_row.setSpacing(10)

        self._cmt_header_icon = QW.QLabel()
        self._cmt_header_icon.setFixedSize(28, 28)
        self._cmt_header_icon.setScaledContents(True)
        # set_comment swaps the icon to "comment" for zone comments
        self._cmt_header_icon.setPixmap(_icon("comment_small").pixmap(28, 28))
        cmt_header_row.addWidget(self._cmt_header_icon)

        self._cmt_header = QW.QLabel("Comment")
        self._cmt_header.setStyleSheet(
            "font-size: 17px; font-weight: bold; color: #e2e8f0;"
        )
        cmt_header_row.addWidget(self._cmt_header, 1)
        cmt_header_root.addLayout(cmt_header_row)

        cp_layout.addWidget(cmt_header_wrap)

        cmt_scroll = QW.QScrollArea()
        cmt_scroll.setWidgetResizable(True)
        cmt_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        cmt_scroll.setFrameShape(QW.QFrame.NoFrame)
        cp_layout.addWidget(cmt_scroll, 1)

        cmt_content = QW.QWidget()
        cmt_scroll.setWidget(cmt_content)
        cmt_root = QW.QVBoxLayout(cmt_content)
        cmt_root.setContentsMargins(8, 8, 8, 8)

        cmt_box = CollapsibleGroupBox("Text", icon="text_edit")
        cmt_lay = QW.QVBoxLayout(cmt_box.body())

        self._cmt_text = QW.QPlainTextEdit()
        self._cmt_text.setMinimumHeight(120)
        self._cmt_text.textChanged.connect(self._on_cmt_text_changed)
        cmt_lay.addWidget(self._cmt_text)

        cmt_root.addWidget(cmt_box)

        # set_comment hides this box for non-zone comments
        self._cmt_tint_box = CollapsibleGroupBox("Zone tint", icon="palette")
        tint_lay = QW.QVBoxLayout(self._cmt_tint_box.body())

        self._cmt_tint_swatch = _ColorSwatchButton()
        self._cmt_tint_swatch.clicked.connect(self._on_cmt_pick_color)
        tint_lay.addWidget(self._cmt_tint_swatch)

        tint_btn_row = QW.QHBoxLayout()
        b_reset = _make_icon_button(
            "reset", "Reset tint to the default color", self._on_cmt_reset_color,
        )
        tint_btn_row.addWidget(b_reset)
        tint_btn_row.addStretch()
        tint_lay.addLayout(tint_btn_row)

        cmt_root.addWidget(self._cmt_tint_box)
        cmt_root.addStretch()

        cmt_action_bar = QW.QWidget()
        cmt_action_bar.setStyleSheet(
            f"""
            background: {_T.BG_APP};
            border-top: 1px solid {_T.BORDER_SOFT};
            """
        )

        cp_btns = QW.QHBoxLayout(cmt_action_bar)
        cp_btns.setContentsMargins(8, 6, 8, 6)
        cp_btns.addStretch()

        b_del = _make_icon_button(
            "delete", "Delete comment", self._on_cmt_delete,
        )
        cp_btns.addWidget(b_del)

        cp_layout.addWidget(cmt_action_bar)
        self._stack.addWidget(comment_page)

        self._current_comment_id: str | None = None

        self.setLayout(outer)

        # collapse rarely-touched tables to claim back vertical room
        self._vars_box.setChecked(False)
        self._env_box.setChecked(False)

        # ApplicationShortcut so Ctrl+E fires even when focus is on the
        # canvas or a console pane; handler bails when no script node is selected
        self._popout_shortcut = QG.QShortcut(
            QG.QKeySequence("Ctrl+E"), self, self._on_script_popout,
        )
        self._popout_shortcut.setContext(Qt.ApplicationShortcut)

        self.refresh_command_sets()
        self.set_nodes([])

    # ---- public API ----

    def set_node(self, node_id: str | None) -> None:
        if node_id is None:
            self.set_nodes([])
        else:
            self.set_nodes([node_id])

    def set_comment(self, comment_id: str | None) -> None:
        """
        show the comment-editor page; pass None to drop back to node editor
        """
        # flush the pending text edit on the OLD comment before switching
        self._flush_pending_comment_text_edit()

        if not comment_id:
            self._current_comment_id = None
            self.set_nodes(list(self._current_ids))
            return

        cmt = self._find_comment(comment_id)

        if cmt is None:
            self._current_comment_id = None
            self.set_nodes(list(self._current_ids))
            return

        self._current_comment_id = comment_id

        # snapshot for the (old, new) pair the debounced commit emits
        self._cmt_text_snapshot: str = cmt.text

        # page 2 = comment editor
        self._stack.setCurrentIndex(2)

        is_zone = cmt.w > 0 and cmt.h > 0

        self._cmt_header.setText("Zone comment" if is_zone else "Comment")
        self._cmt_header_icon.setPixmap(
            _icon("comment" if is_zone else "comment_small").pixmap(28, 28)
        )
        self._cmt_tint_box.setVisible(is_zone)

        self._cmt_text.blockSignals(True)
        self._cmt_text.setPlainText(cmt.text)
        self._cmt_text.blockSignals(False)

        self._update_cmt_swatch(cmt.color)

        self._cmt_header_wrap.setStyleSheet(
            _T.header_tint_qss("inspector_cmt_header_wrap", cmt.color)
        )

    def _find_comment(self, comment_id: str) -> Comment | None:
        for c in self.project.comments:
            if c.id == comment_id:
                return c

        return None

    def _update_cmt_swatch(self, color_hex: str) -> None:
        self._cmt_tint_swatch.setColor(QG.QColor(color_hex))
        self._cmt_header_wrap.setStyleSheet(
            _T.header_tint_qss("inspector_cmt_header_wrap", color_hex)
        )

    def _on_cmt_text_changed(self) -> None:
        cmt = (
            self._find_comment(self._current_comment_id)
            if self._current_comment_id else None
        )

        if cmt is None:
            return

        cmt.text = self._cmt_text.toPlainText()

        # debounced save - one flush per typing burst, both for disk + history
        if not hasattr(self, "_cmt_save_timer"):
            self._cmt_save_timer = QC.QTimer(self)
            self._cmt_save_timer.setSingleShot(True)
            self._cmt_save_timer.timeout.connect(
                self._flush_pending_comment_text_edit
            )

        self._cmt_save_timer.start(500)
        self.comment_modified.emit(cmt.id)

    def _flush_pending_comment_text_edit(self) -> None:
        """
        save + push one history entry covering the burst since last flush
        """
        if not getattr(self, "_current_comment_id", None):
            return

        cmt = self._find_comment(self._current_comment_id)

        if cmt is None:
            return

        old = getattr(self, "_cmt_text_snapshot", cmt.text)
        new = cmt.text
        self.project.save()

        if old != new:
            self.comment_edit_committed.emit({
                "kind": "comment_text",
                "comment_id": cmt.id,
                "label": "edit comment",
                "old": old, "new": new,
            })
            self._cmt_text_snapshot = new

    def _on_cmt_pick_color(self) -> None:
        cmt = (
            self._find_comment(self._current_comment_id)
            if self._current_comment_id else None
        )

        if cmt is None:
            return

        cur = QG.QColor(cmt.color or "#3a363f")

        from ..dialogs.color_picker_dialog import ColorPickerDialog

        color = ColorPickerDialog.get_color(cur, self, title="Pick comment tint")

        if not color.isValid():
            return

        old = cmt.color
        cmt.color = color.name()

        self._update_cmt_swatch(cmt.color)
        self.project.save()
        self.comment_modified.emit(cmt.id)

        if old != cmt.color:
            self.comment_edit_committed.emit({
                "kind": "comment_color",
                "comment_id": cmt.id,
                "label": "change comment tint",
                "old": old, "new": cmt.color,
            })

    def _on_cmt_reset_color(self) -> None:
        cmt = (
            self._find_comment(self._current_comment_id)
            if self._current_comment_id else None
        )

        if cmt is None:
            return

        old = cmt.color
        cmt.color = "#3a363f"

        self._update_cmt_swatch(cmt.color)
        self.project.save()
        self.comment_modified.emit(cmt.id)

        if old != cmt.color:
            self.comment_edit_committed.emit({
                "kind": "comment_color",
                "comment_id": cmt.id,
                "label": "reset comment tint",
                "old": old, "new": cmt.color,
            })

    def _on_cmt_delete(self) -> None:
        if not self._current_comment_id:
            return

        cid = self._current_comment_id

        if QW.QMessageBox.question(
            self, "Delete comment", "Delete this comment?",
        ) != QW.QMessageBox.Yes:
            return

        self.comment_deleted.emit(cid)
        self._current_comment_id = None
        self.set_nodes(list(self._current_ids))

    def set_nodes(self, node_ids: list[str]) -> None:
        valid_ids = [i for i in node_ids if i in self.project.nodes]

        # flush pending script edit BEFORE re-pointing the selection cursor
        # - otherwise the debounced commit lands under the wrong node id
        if (
            hasattr(self, "_script_save_timer")
            and self._script_save_timer.isActive()
        ):
            self._script_save_timer.stop()
            self._flush_pending_script_edit()

        self._current_ids = valid_ids
        self._current_comment_id = None

        if not valid_ids:
            self._stack.setCurrentIndex(0)
            return

        self._stack.setCurrentIndex(1)

        nodes = [self.project.nodes[i] for i in valid_ids]
        multi = len(nodes) > 1

        # ---- header / status ----

        if multi:
            self._header_icon.setPixmap(_icon("node").pixmap(28, 28))
            self._header.setText(f"{len(nodes)} nodes selected")

            names = ", ".join(n.name for n in nodes[:4])

            if len(nodes) > 4:
                names += f", ... (+{len(nodes) - 4})"

            self._status_label.setText(names)
            self._header_wrap.setStyleSheet(
                _T.header_tint_qss("inspector_header_wrap", None)
            )
            self._apply_header_disabled_fade(False)
        else:
            n = nodes[0]

            if n.kind == NodeKind.GROUP_OUTPUT:
                icon_name = "new_group"
            elif n.kind == NodeKind.SCRIPT:
                icon_name = "script"
            else:
                icon_name = "node"

            self._header_icon.setPixmap(_icon(icon_name).pixmap(28, 28))

            # rich-text header so the group prefix is muted in front of the name
            self._header.setTextFormat(Qt.RichText)

            if n.label:
                self._header.setText(
                    f"<span style='font-size:13px;color:{_T.FG_MUTED};'>{n.label}.</span>{n.name}"
                )
            else:
                self._header.setText(n.name)

            self._status_label.setText(self._status_text(n))
            self._header_wrap.setStyleSheet(
                _T.header_tint_qss(
                    "inspector_header_wrap", self._node_tint_hex(n),
                )
            )
            self._apply_header_disabled_fade(bool(getattr(n, "disabled", False)))

        # ---- name (single only) ----

        self._name_edit.blockSignals(True)

        if multi:
            self._name_prefix_label.setVisible(False)
            self._name_prefix_label.setText("")
            self._name_edit.setText("")
            self._name_edit.setPlaceholderText(VARIES_TEXT)
            self._name_edit.setEnabled(False)
        else:
            n = nodes[0]

            if n.label:
                self._name_prefix_label.setText(f"{n.label}.")
                self._name_prefix_label.setVisible(True)

                self._name_prefix_label.setStyleSheet(f"""
                    QLabel {{
                        font-weight: 600;
                        color: {_T.FG_MUTED};
                        padding-right: 4px;
                    }}
                """)
            else:
                self._name_prefix_label.setText("")
                self._name_prefix_label.setVisible(False)

            self._name_edit.setPlaceholderText("")
            self._name_edit.setText(n.name)
            self._name_edit.setEnabled(True)

        self._name_edit.blockSignals(False)

        # ---- group ("" = no group) ----

        # group-output nodes can't be ungrouped
        all_group_output = (
            len(nodes) > 0
            and all(n.kind == NodeKind.GROUP_OUTPUT for n in nodes)
        )

        self._label_combo.blockSignals(True)
        self._label_combo.clear()

        if not all_group_output:
            self._label_combo.addItem("(no group)", "")

        sorted_keys = sorted(
            self.project.labels.keys(),
            key=lambda k: self.project.label_display_name(k).lower(),
        )

        for lbl in sorted_keys:
            color_hex = self.project.label_color(lbl)
            self._label_combo.addItem(
                group_diamond_icon(color_hex),
                self.project.label_display_name(lbl),
                lbl,
            )
            tint = QG.QColor(color_hex)
            tint.setAlpha(60)
            row = self._label_combo.count() - 1
            self._label_combo.setItemData(row, QG.QBrush(tint), Qt.BackgroundRole)

        labels = {n.label for n in nodes}

        if len(labels) == 1:
            cur = next(iter(labels))
            idx = self._label_combo.findData(cur)

            if idx < 0:
                # defensive: node carries a label not in the registry
                self._label_combo.addItem(f"{cur} (unregistered)", cur)
                idx = self._label_combo.count() - 1

            self._label_combo.setCurrentIndex(idx)
        else:
            self._label_combo.insertItem(0, VARIES_TEXT, None)
            self._label_combo.setCurrentIndex(0)

        self._label_combo.blockSignals(False)

        # tint the combo body to match the selected group
        cur_label = self._label_combo.currentData()

        if cur_label and cur_label in self.project.labels:
            tint = QG.QColor(self.project.label_color(cur_label))
            tint.setAlpha(60)
            r, g, b, a = (
                tint.red(), tint.green(), tint.blue(), tint.alpha()
            )
            self._label_combo.setStyleSheet(f"""
                QComboBox {{
                    background: rgba({r}, {g}, {b}, {a});
                }}
            """)
        else:
            self._label_combo.setStyleSheet("")

        # changing group relocates the folder - block while busy
        label_busy = any(self.project._busy_label_blockers(n.id) for n in nodes)
        self._label_combo.setEnabled(not label_busy)
        self._label_combo.setToolTip(
            "Cannot change group while this node or a descendant is running."
            if label_busy else ""
        )

        # ---- comment (shared edit) ----
        comments = {n.comment for n in nodes}
        self._comment_edit.blockSignals(True)
        if len(comments) == 1:
            self._comment_edit.setPlainText(next(iter(comments)))
            self._comment_edit.setPlaceholderText("")
        else:
            self._comment_edit.setPlainText("")
            self._comment_edit.setPlaceholderText(VARIES_TEXT)
        self._comment_edit.setEnabled(True)
        self._comment_edit.blockSignals(False)

        # ---- passthrough (shared edit; tristate when values differ) ----
        passthroughs = {bool(getattr(n, "passthrough", False)) for n in nodes}
        self._passthrough_cb.blockSignals(True)
        if len(passthroughs) == 1:
            self._passthrough_cb.setTristate(False)
            self._passthrough_cb.setChecked(next(iter(passthroughs)))
        else:
            self._passthrough_cb.setTristate(True)
            self._passthrough_cb.setCheckState(Qt.PartiallyChecked)
        self._passthrough_cb.blockSignals(False)

        # ---- disabled (shared edit; tristate when values differ) ----
        # group-output nodes have no execution phase - drop them out of the vote

        disabled_votes = {
            bool(getattr(n, "disabled", False))
            for n in nodes if n.kind != NodeKind.GROUP_OUTPUT
        }

        self._disabled_cb.blockSignals(True)

        if len(disabled_votes) == 1:
            self._disabled_cb.setTristate(False)
            self._disabled_cb.setChecked(next(iter(disabled_votes)))
        elif not disabled_votes:
            self._disabled_cb.setTristate(False)
            self._disabled_cb.setChecked(False)
        else:
            self._disabled_cb.setTristate(True)
            self._disabled_cb.setCheckState(Qt.PartiallyChecked)

        # toggling mid-run would race with the scheduler
        any_running = any(
            n.kind != NodeKind.GROUP_OUTPUT
            and n.build_state in BuildState.ACTIVE
            for n in nodes
        )

        self._disabled_cb.setEnabled(not any_running)
        self._disabled_cb.setToolTip(
            "Cancel running nodes before changing their enabled state."
            if any_running else
            "When checked, this node refuses to run / test / queue, "
            "and any descendant whose chain crosses it is skipped."
        )
        self._disabled_cb.blockSignals(False)

        # ---- command set ----

        cmd_sets = {n.command_set or "" for n in nodes}
        self._cmd_combo.blockSignals(True)
        self._sync_varies_combo_entry(self._cmd_combo, show=len(cmd_sets) > 1)

        if len(cmd_sets) == 1:
            cur = next(iter(cmd_sets))
            idx = self._cmd_combo.findData(cur) if cur else 0

            if idx < 0:
                idx = 0

            self._cmd_combo.setCurrentIndex(idx)
        else:
            idx = self._cmd_combo.findText(VARIES_TEXT)

            if idx >= 0:
                self._cmd_combo.setCurrentIndex(idx)

        self._cmd_combo.setEnabled(True)
        self._cmd_combo.blockSignals(False)

        # ---- test set ----

        test_sets = {n.test_set or "" for n in nodes}
        self._test_combo.blockSignals(True)
        self._sync_varies_combo_entry(self._test_combo, show=len(test_sets) > 1)

        if len(test_sets) == 1:
            cur = next(iter(test_sets))
            idx = self._test_combo.findData(cur) if cur else 0

            if idx < 0:
                idx = 0

            self._test_combo.setCurrentIndex(idx)
        else:
            idx = self._test_combo.findText(VARIES_TEXT)

            if idx >= 0:
                self._test_combo.setCurrentIndex(idx)

        self._test_combo.setEnabled(True)
        self._test_combo.blockSignals(False)

        # ---- run / cancel ----
        any_active = any(is_active(n) for n in nodes)

        # run is always armable - gating is per-node inside _run_node
        self._run_btn.setEnabled(True)

        any_testable = any(
            (
                n.test_set
                and n.test_set in self.project.test_sets
                and is_ran(n)
            )
            for n in nodes
        )
        self._test_btn.setEnabled(any_testable and not any_active)

        # cancel covers running/testing AND queued (== remove from plan)
        self._cancel_btn.setEnabled(any_active)

        # group-output nodes only need Delete
        all_group = all(n.kind == NodeKind.GROUP_OUTPUT for n in nodes)

        # script-only selection has no test phase
        all_script = all(n.kind == NodeKind.SCRIPT for n in nodes)

        for w in (
            self._run_btn, self._cancel_btn,
            self._reset_btn, self._time_btn,
        ):
            w.setVisible(not all_group)

        self._test_btn.setVisible(not all_group and not all_script)

        # output button: single-script selection only
        single = (len(nodes) == 1)
        self._output_btn.setVisible(single and all_script)

        if single and all_script:
            self._refresh_output_btn_enabled(nodes[0])

        self._delete_btn.setVisible(True)
        self._delete_btn.setEnabled(True)

        # time machine / reset are single-select only
        self._time_btn.setEnabled(single and not all_group and not any_active)

        # ---- per-node sections (single-select only) ----

        if multi:
            self._set_multi_message(
                self._deps_list,
                f"({len(nodes)} nodes selected - open one to edit)",
            )
            self._set_multi_tree_message(
                self._files_tree, "(multiple nodes selected)",
            )
            self._set_multi_tree_message(
                self._gen_tree, "(multiple nodes selected)",
            )

            self._deps_box.setEnabled(False)
            self._files_box.setEnabled(False)
            self._gen_box.setEnabled(False)

            self._vars_box.setVisible(False)
            self._env_box.setVisible(False)
            self._script_box.setVisible(False)

            self._reset_btn.setEnabled(True)
            self._refresh_run_status(None)
        else:
            self._deps_box.setEnabled(True)
            self._files_box.setEnabled(True)
            self._gen_box.setEnabled(True)

            n = nodes[0]
            is_group = (n.kind == NodeKind.GROUP_OUTPUT)
            is_script = (n.kind == NodeKind.SCRIPT)
            is_runnable = not is_group

            self._files_box.setVisible(is_runnable)
            self._gen_box.setVisible(is_runnable)
            self._cmd_box.setVisible(is_runnable and not is_script)
            self._script_box.setVisible(is_script)
            self._vars_box.setVisible(is_runnable and not is_script)
            self._env_box.setVisible(is_runnable and not is_script)

            self._refresh_deps()

            if is_runnable:
                self._refresh_files()
                self._refresh_generated()

                if not is_script:
                    self._refresh_variables()

            if is_script:
                self._refresh_script_section(n)

            self._reset_btn.setEnabled(
                is_runnable
                and (
                    bool(n.generated_files)
                    or n.last_exit_code is not None
                    or n.last_accuracy is not None
                )
            )

            self._passthrough_cb.setVisible(not is_group)
            self._passthrough_label.setVisible(not is_group)
            self._disabled_cb.setVisible(not is_group)
            self._disabled_label.setVisible(not is_group)

            if is_group:
                self._refresh_run_status(None)
            else:
                self._refresh_run_status(n)

    def refresh(self) -> None:
        if self._current_ids:
            self.set_nodes(list(self._current_ids))

    # ----------------------------------------------------------------------
    # Build & Test status panel
    # ----------------------------------------------------------------------

    @staticmethod
    def _state_pill(text: str, color_hex: str) -> str:
        """
        inline-styled HTML pill - self-contained, no stylesheet rule needed
        """
        style = (
            f"background:{color_hex};color:white;"
            f"padding:2px 8px;border-radius:8px;font-weight:600;"
        )
        return f"<span style='{style}'>{text}</span>"

    def _refresh_script_section(self, node: Node) -> None:
        """
        push the node's inline script + interpreter into the Script section
        + drive its local status pill (main Build & Test pills are hidden
        for script nodes)
        """
        # detach editor binding so any stray textChanged during the swap
        # doesn't write transient state onto the new node
        self._script_editor_bound_nid = None

        self._script_edit.set_known_ids(list(self.project.file_ids.keys()))

        from .code_editor import make_dir_path_provider

        self._script_edit.set_path_provider(
            make_dir_path_provider(self.project, node)
        )

        # sync interpreter BEFORE the editor body so highlighter + wrap pick
        # the right interpreter on the first paint
        interp = node.script_interpreter or Interpreter.WSL_BASH

        self._script_interp.blockSignals(True)
        try:
            idx = self._script_interp.findData(interp)
            self._script_interp.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._script_interp.blockSignals(False)

        self._script_edit.set_interpreter(interp)

        prefix = ""
        suffix = ""

        if getattr(node, "use_global_prefix", True):
            prefix = (self.project.script_prefix.get(interp, "") or "")

        if getattr(node, "use_global_suffix", True):
            suffix = (self.project.script_suffix.get(interp, "") or "")

        # block signals so populating doesn't re-fire the debounced save
        self._script_edit.blockSignals(True)
        try:
            self._script_edit.set_global_wrap(prefix, suffix)
            self._script_edit.set_body_text(node.script or "")
        finally:
            self._script_edit.blockSignals(False)

        if hasattr(self, "_script_use_prefix_cb"):
            self._script_use_prefix_cb.blockSignals(True)
            self._script_use_suffix_cb.blockSignals(True)
            self._script_use_prefix_cb.setChecked(
                bool(getattr(node, "use_global_prefix", True))
            )
            self._script_use_suffix_cb.setChecked(
                bool(getattr(node, "use_global_suffix", True))
            )
            self._script_use_prefix_cb.blockSignals(False)
            self._script_use_suffix_cb.blockSignals(False)

        if hasattr(self, "_script_lock_combo"):
            self._script_lock_combo.blockSignals(True)
            try:
                self._script_lock_combo.clear()
                self._script_lock_combo.addItem("(no lock)", "")

                for lk in self.project.locks:
                    self._script_lock_combo.addItem(lk, lk)

                current = (getattr(node, "script_lock", "") or "")
                idx = self._script_lock_combo.findData(current)

                if idx < 0:
                    # node references a lock not yet in the live registry
                    self._script_lock_combo.addItem(current, current)
                    idx = self._script_lock_combo.findData(current)

                self._script_lock_combo.setCurrentIndex(max(0, idx))
            finally:
                self._script_lock_combo.blockSignals(False)

        # script nodes share the BUILD_STATE_* lifecycle (no test phase)
        bs = node.build_state

        color = {
            BuildState.NEW: _T.STATUS_NEW,
            BuildState.QUEUED: _T.STATUS_QUEUED,
            BuildState.RUNNING: _T.STATUS_RUNNING,
            BuildState.OK: _T.STATUS_OK,
            BuildState.OK_STALE: _T.STATUS_OK_STALE,
            BuildState.FAILED: _T.STATUS_FAILED,
            BuildState.MANUAL: _T.STATUS_MANUAL,
        }.get(bs, _T.STATUS_NEW)

        pretty = {
            BuildState.NEW: "Not run",
            BuildState.QUEUED: "Queued",
            BuildState.RUNNING: "Running",
            BuildState.OK: "Ran OK",
            BuildState.OK_STALE: "Ran (stale - parent changed)",
            BuildState.FAILED: "Failed",
            BuildState.MANUAL: "Manual",
        }.get(bs, bs)

        extras: list[str] = []

        if bs == BuildState.FAILED and node.last_exit_code is not None:
            extras.append(f"exit code {node.last_exit_code}")

        if bs == BuildState.RUNNING:
            started = getattr(node, "runtime_started_at", None)

            if started is not None:
                import time as _t
                extras.append(
                    _format_duration(max(0.0, _t.monotonic() - float(started)))
                )
        elif (
            bs in (BuildState.OK, BuildState.OK_STALE, BuildState.FAILED)
            and node.last_build_duration is not None
        ):
            extras.append(_format_duration(node.last_build_duration))

        self._script_status_label.set_state(pretty, color, "  .  ".join(extras))

        # tail: stderr first so error context surfaces; cap at last ~10 lines
        tail_chunks: list[str] = []

        if node.last_stderr:
            tail_chunks.append(node.last_stderr)
        if node.last_stdout:
            tail_chunks.append(node.last_stdout)

        full_tail = "".join(tail_chunks).strip()

        if full_tail:
            tail_text = "\n".join(full_tail.splitlines()[-10:])
        else:
            tail_text = ""

        self._script_output_tail.setPlainText(tail_text)

        # bind the editor to this node - user edits now land here
        self._script_editor_bound_nid = node.id

    def _refresh_run_status(self, node: Node | None) -> None:
        """
        update the build/test pills, tail, and full-output button enabled state
        """
        if node is None:
            self._build_status_label.set_state("", _T.STATUS_NEW, "")
            self._test_status_label.set_state("", _T.STATUS_NEW, "")
            self._output_tail.setPlainText("")
            self._open_full_output_btn.setEnabled(False)
            return

        # ---- build pill ----

        bs = node.build_state

        b_color = {
            BuildState.NEW: _T.STATUS_NEW,
            BuildState.QUEUED: _T.STATUS_QUEUED,
            BuildState.RUNNING: _T.STATUS_RUNNING,
            BuildState.OK: _T.STATUS_OK,
            BuildState.OK_STALE: _T.STATUS_OK_STALE,
            BuildState.FAILED: _T.STATUS_FAILED,
            BuildState.MANUAL: _T.STATUS_MANUAL,
        }.get(bs, _T.STATUS_NEW)

        build_pretty = {
            BuildState.NEW: "Not built",
            BuildState.QUEUED: "Queued",
            BuildState.RUNNING: "Running",
            BuildState.OK: "Built OK",
            BuildState.OK_STALE: "Built (stale - parent changed)",
            BuildState.FAILED: "Build failed",
            BuildState.MANUAL: "Manual (no build set)",
        }.get(bs, bs)

        build_extras: list[str] = []

        if bs == BuildState.FAILED and node.last_exit_code is not None:
            build_extras.append(f"exit code {node.last_exit_code}")
        elif (
            bs == BuildState.OK
            and node.last_exit_code is not None
            and node.last_exit_code != 0
        ):
            # defensive - shouldn't normally happen but surface it
            build_extras.append(f"exit code {node.last_exit_code}")

        rpid = getattr(node, "runtime_pid", None)

        if rpid and bs == BuildState.RUNNING:
            build_extras.append(f"pid {rpid}")

        # live elapsed for in-flight, persisted duration for finished
        if bs == BuildState.RUNNING:
            started = getattr(node, "runtime_started_at", None)

            if started is not None:
                import time as _t
                build_extras.append(
                    _format_duration(max(0.0, _t.monotonic() - float(started)))
                )
        elif bs in (BuildState.OK, BuildState.OK_STALE, BuildState.FAILED):
            d = node.last_build_duration

            if d is not None:
                build_extras.append(_format_duration(d))

        suffix = "  .  ".join(build_extras) if build_extras else ""
        self._build_status_label.set_state(build_pretty, b_color, suffix)
        self._build_status_label.setToolTip(f"build_state = {bs}")

        # ---- test pill ----

        ts = node.test_state

        t_color = {
            TestState.QUEUED: _T.STATUS_TEST_QUEUED,
            TestState.RUNNING: "#c89030",
            TestState.OK: _T.STATUS_OK,
            TestState.FAILED: _T.STATUS_TEST_FAILED,
        }.get(ts, _T.STATUS_NEW)

        if ts == TestState.NONE:
            if not node.test_set:
                test_pretty = "No test set"
            elif bs in (BuildState.OK, BuildState.OK_STALE, BuildState.MANUAL):
                test_pretty = "Ready"
            else:
                test_pretty = "Not yet tested"
        else:
            test_pretty = {
                TestState.QUEUED: "Queued",
                TestState.RUNNING: "Running",
                TestState.OK: "Test passed",
                TestState.FAILED: "Test failed",
            }.get(ts, ts)

        test_extras: list[str] = []

        if node.last_accuracy is not None:
            test_extras.append(f"{node.last_accuracy:.2f}%")

        if ts == TestState.FAILED and node.last_test_exit_code is not None:
            test_extras.append(f"exit code {node.last_test_exit_code}")

        if ts == TestState.RUNNING:
            started = getattr(node, "runtime_started_at", None)

            if started is not None:
                import time as _t
                test_extras.append(
                    _format_duration(max(0.0, _t.monotonic() - float(started)))
                )
        elif ts in (TestState.OK, TestState.FAILED):
            d = node.last_test_duration

            if d is not None:
                test_extras.append(_format_duration(d))

        suffix = "  .  ".join(test_extras) if test_extras else ""
        self._test_status_label.set_state(test_pretty, t_color, suffix)
        self._test_status_label.setToolTip(f"test_state = {ts}")

        # ---- output tail ----
        # stderr first so error context surfaces; cap at last ~10 lines

        tail_chunks: list[str] = []

        if node.last_stderr:
            tail_chunks.append(node.last_stderr)
        if node.last_stdout:
            tail_chunks.append(node.last_stdout)

        full_tail = "".join(tail_chunks).strip()

        if full_tail:
            tail_text = "\n".join(full_tail.splitlines()[-10:])
        else:
            tail_text = ""

        self._output_tail.setPlainText(tail_text)
        self._output_tail.moveCursor(QG.QTextCursor.MoveOperation.End)

        # ---- "open full output" enabled iff a log or live buffer exists ----

        log_exists = False
        try:
            log_path = self.project.node_dir(node) / Project.NODE_LOG_FILENAME
            log_exists = log_path.is_file()
        except Exception:
            log_exists = False

        has_live = bool(node.last_stdout or node.last_stderr)
        self._open_full_output_btn.setEnabled(log_exists or has_live)

    def _script_output_path(self, node: Node) -> Path | None:
        if node.kind != NodeKind.SCRIPT:
            return None

        try:
            return self.project.node_dir(node) / Project.SCRIPT_OUTPUT_FILE_NAME
        except Exception:
            return None

    def _refresh_output_btn_enabled(self, node: Node) -> None:
        path = self._script_output_path(node)
        enabled = False

        if path is not None and path.is_file():
            try:
                enabled = path.stat().st_size > 0
            except OSError:
                enabled = False

        self._output_btn.setEnabled(enabled)

    def _on_open_script_output(self) -> None:
        if not self._current_ids or len(self._current_ids) != 1:
            return

        node = self.project.nodes.get(self._current_ids[0])

        if node is None:
            return

        path = self._script_output_path(node)

        if path is None or not path.is_file():
            QW.QMessageBox.information(
                self, "No output",
                "This script hasn't written an output file yet.",
            )
            return

        from ..dialogs.file_preview_dialog import FilePreviewDialog

        external = getattr(self.project, "external_editor", "") or ""
        dlg = FilePreviewDialog(path, external_editor=external, parent=self)
        dlg.exec()

    def _on_open_full_output(self) -> None:
        """
        open the saved log, or fall back to a temp file holding the live buffer
        """
        if not self._current_ids or len(self._current_ids) != 1:
            return

        node = self.project.nodes.get(self._current_ids[0])

        if node is None:
            return

        from ..dialogs.file_preview_dialog import FilePreviewDialog

        try:
            saved = self.project.node_dir(node) / Project.NODE_LOG_FILENAME
        except Exception:
            saved = None

        log_path: Path | None = None

        if saved and saved.is_file():
            log_path = saved
        else:
            text = (node.last_stderr or "") + (node.last_stdout or "")

            if not text.strip():
                QW.QMessageBox.information(
                    self, "No output",
                    "This node hasn't produced any output yet.",
                )
                return

            import tempfile

            tmp = Path(tempfile.gettempdir()) / f"htkgraph_live_{node.id}.log"

            try:
                tmp.write_text(text, encoding="utf-8")
            except OSError as e:
                QW.QMessageBox.warning(self, "Cannot show output", str(e))
                return

            log_path = tmp

        external = getattr(self.project, "external_editor", "") or ""
        dlg = FilePreviewDialog(log_path, external_editor=external, parent=self)
        dlg.exec()

    def refresh_files_only(self) -> None:
        """
        FS-watcher refresh: only files / generated / deps. Doesn't touch
        editable metadata fields - they'd get clobbered mid-typing.
        """
        if not self._current_ids:
            return

        if len(self._current_ids) != 1:
            return

        node = self._single_node()

        if node is None:
            return

        self._status_label.setText(self._status_text(node))

        self._header_wrap.setStyleSheet(
            _T.header_tint_qss(
                "inspector_header_wrap", self._node_tint_hex(node),
            )
        )
        self._apply_header_disabled_fade(bool(getattr(node, "disabled", False)))

        if node.kind == NodeKind.GROUP_OUTPUT:
            self._refresh_run_status(None)
        else:
            self._refresh_run_status(node)

        self._refresh_deps()
        self._refresh_files()
        self._refresh_generated()

        if node.kind == NodeKind.SCRIPT:
            self._refresh_output_btn_enabled(node)

    def refresh_command_sets(self) -> None:
        # combos store name as label + CommandSet.id as data so renames
        # don't orphan nodes
        cur_cmd_id = self._cmd_combo.currentData()
        self._cmd_combo.blockSignals(True)
        self._cmd_combo.clear()
        self._cmd_combo.addItem("(none)", "")

        for cs in sorted(
            self.project.command_sets.values(), key=lambda c: c.name.lower(),
        ):
            self._cmd_combo.addItem(cs.name, cs.id)

        i = self._cmd_combo.findData(cur_cmd_id) if cur_cmd_id else 0
        self._cmd_combo.setCurrentIndex(i if i >= 0 else 0)
        self._cmd_combo.blockSignals(False)

        cur_test_id = self._test_combo.currentData()
        self._test_combo.blockSignals(True)
        self._test_combo.clear()
        self._test_combo.addItem("(none)", "")

        for cs in sorted(
            self.project.test_sets.values(), key=lambda c: c.name.lower(),
        ):
            self._test_combo.addItem(cs.name, cs.id)

        i = self._test_combo.findData(cur_test_id) if cur_test_id else 0
        self._test_combo.setCurrentIndex(i if i >= 0 else 0)
        self._test_combo.blockSignals(False)

    def set_running(self, node_id: str, running: bool) -> None:
        if node_id not in self._current_ids:
            return

        # running / testing / queued all count as active
        any_active = any(
            is_active(self.project.nodes[i])
            for i in self._current_ids
            if i in self.project.nodes
        )

        self._run_btn.setEnabled(not (len(self._current_ids) == 1 and running))
        self._cancel_btn.setEnabled(any_active or running)

        if len(self._current_ids) == 1:
            n = self.project.nodes.get(self._current_ids[0])

            if n:
                self._status_label.setText(self._status_text(n))
                self._header_wrap.setStyleSheet(
                    _T.header_tint_qss(
                        "inspector_header_wrap", self._node_tint_hex(n),
                    )
                )
                self._apply_header_disabled_fade(
                    bool(getattr(n, "disabled", False))
                )

    # ---- helpers ----

    def _apply_header_disabled_fade(self, disabled: bool) -> None:
        """
        toggle QGraphicsOpacityEffect on the header to mirror the node's
        disabled state - reuses the normal status tint path
        """
        if disabled:
            eff = self._header_opacity_effect

            if eff is None:
                eff = QW.QGraphicsOpacityEffect(self._header_wrap)
                self._header_opacity_effect = eff
                self._header_wrap.setGraphicsEffect(eff)

            eff.setOpacity(0.5)
            eff.setEnabled(True)
        else:
            eff = self._header_opacity_effect

            if eff is not None:
                eff.setEnabled(False)

    def _node_tint_hex(self, node: Node) -> str | None:
        """
        hex tint for the sticky header - mirrors graph_canvas._node_primary_color
        """
        if node.kind == NodeKind.GROUP_OUTPUT:
            if node.label:
                return self.project.label_color(node.label)

            return _T.STATUS_MANUAL

        if node.build_state == BuildState.MANUAL:
            return _T.STATUS_MANUAL

        ts = node.test_state

        if ts not in (TestState.NONE, TestState.OK):
            return {
                TestState.QUEUED: _T.STATUS_TEST_QUEUED,
                TestState.RUNNING: "#c89030",
                TestState.FAILED: _T.STATUS_TEST_FAILED,
            }.get(ts, _T.STATUS_NEW)

        return {
            BuildState.NEW: _T.STATUS_NEW,
            BuildState.QUEUED: _T.STATUS_QUEUED,
            BuildState.RUNNING: _T.STATUS_RUNNING,
            BuildState.OK: _T.STATUS_OK,
            BuildState.OK_STALE: _T.STATUS_OK_STALE,
            BuildState.FAILED: _T.STATUS_FAILED,
        }.get(node.build_state, _T.STATUS_NEW)

    def _set_multi_message(
        self,
        list_widget: QW.QListWidget,
        msg: str,
    ) -> None:
        list_widget.clear()

        it = QW.QListWidgetItem(msg)
        it.setForeground(QG.QColor(_T.FG_MUTED))
        it.setFlags(Qt.NoItemFlags)
        list_widget.addItem(it)

    def _set_multi_tree_message(self, tree: QW.QTreeWidget, msg: str) -> None:
        tree.clear()

        it = QW.QTreeWidgetItem([msg, ""])
        it.setForeground(0, QG.QColor(_T.FG_MUTED))
        tree.addTopLevelItem(it)

    def _sync_varies_combo_entry(self, combo, show: bool) -> None:
        idx = combo.findText(VARIES_TEXT)

        if show and idx < 0:
            combo.insertItem(0, VARIES_TEXT)
        elif not show and idx >= 0:
            combo.removeItem(idx)

    # ---- status text ----

    def _status_text(self, node: Node) -> str:
        bits = [f"id={node.id}", f"build={node.build_state}"]

        if bool(getattr(node, "disabled", False)):
            bits.append("disabled")

        if node.test_state != TestState.NONE:
            bits.append(f"test={node.test_state}")

        if node.last_exit_code is not None:
            bits.append(f"build_exit={node.last_exit_code}")

        if getattr(node, "last_test_exit_code", None) is not None:
            bits.append(f"test_exit={node.last_test_exit_code}")

        rpid = getattr(node, "runtime_pid", None)

        if rpid and (
            node.build_state in BuildState.ACTIVE
            or node.test_state in TestState.ACTIVE
        ):
            bits.append(f"pid={rpid}")

        if node.last_accuracy is not None:
            bits.append(f"accuracy={node.last_accuracy:.2f}%")

        if node.command_set:
            cs = self.project.command_sets.get(node.command_set)
            bits.append(f"cmd={cs.name if cs else node.command_set}")

        if node.test_set:
            ts = self.project.test_sets.get(node.test_set)
            bits.append(f"test_set={ts.name if ts else node.test_set}")

        return "  .  ".join(bits)

    def _refresh_generated(self) -> None:
        # snapshot expansion across refreshes
        prev_node_id = getattr(self, "_last_gen_node_id", None)

        if prev_node_id and self._gen_tree.topLevelItemCount() > 0:
            snap: dict[str, bool] = {}

            for i in range(self._gen_tree.topLevelItemCount()):
                top_it = self._gen_tree.topLevelItem(i)
                snap[top_it.text(0)] = top_it.isExpanded()

            if not hasattr(self, "_gen_expansion"):
                self._gen_expansion = {}

            self._gen_expansion[prev_node_id] = snap

        node = self._single_node()
        self._gen_tree.clear()

        if not node:
            self._last_gen_node_id = None
            return

        # build = visible to test phase; test = invisible to ID resolution
        build_files = self.project.list_build_generated_files(node)
        test_files = self.project.list_test_generated_files(node)

        saved_expansion: dict[str, bool] = (
            getattr(self, "_gen_expansion", {}).get(node.id, {})
            if hasattr(self, "_gen_expansion") else {}
        )

        match_color = QG.QColor("#a3b18a")
        test_color = QG.QColor("#c89030")

        def add_bucket(
            label: str,
            files: list,
            info: str,
            color: QG.QColor,
        ) -> None:
            if not files:
                return

            grouped: dict[str, list[Path]] = {}
            unmatched: list[Path] = []

            for f in files:
                matched_fid: str | None = None

                for fid in sorted(self.project.file_ids.keys()):
                    if self.project.file_ids[fid].matches(f.name):
                        matched_fid = fid
                        break

                if matched_fid:
                    grouped.setdefault(matched_fid, []).append(f)
                else:
                    unmatched.append(f)

            header = QW.QTreeWidgetItem(
                [f"-- {label} ({len(files)}) --", "", ""],
            )
            header.setForeground(0, color)
            header.setFlags(Qt.ItemIsEnabled)
            self._gen_tree.addTopLevelItem(header)
            header.setExpanded(saved_expansion.get(header.text(0), True))

            for fid in sorted(grouped.keys()):
                rule = self.project.file_ids[fid]
                fid_color = _file_id_color(fid, self.project)

                top = QW.QTreeWidgetItem(
                    [f"{fid}  ({rule.pattern})", info, ""],
                )
                top.setForeground(0, fid_color)
                top.setForeground(1, color)

                for fpath in grouped[fid]:
                    child = QW.QTreeWidgetItem(
                        [
                            f"{fpath.name}  [{fid}]",
                            "from this run",
                            _safe_size(fpath),
                        ],
                    )
                    child.setForeground(0, fid_color)
                    child.setData(0, Qt.UserRole, str(fpath))
                    top.addChild(child)

                self._gen_tree.addTopLevelItem(top)
                top.setExpanded(saved_expansion.get(top.text(0), True))

            if unmatched:
                top = QW.QTreeWidgetItem(
                    ["(unmatched files)", f"{len(unmatched)} files", ""],
                )
                top.setForeground(0, QG.QColor(_T.FG_MUTED))

                for fpath in unmatched:
                    child = QW.QTreeWidgetItem(
                        [fpath.name, "", _safe_size(fpath)],
                    )
                    child.setData(0, Qt.UserRole, str(fpath))
                    top.addChild(child)

                self._gen_tree.addTopLevelItem(top)
                top.setExpanded(saved_expansion.get(top.text(0), True))

        add_bucket(
            "Build-generated", build_files,
            "build output (visible to test phase)", match_color,
        )
        add_bucket(
            "Test-generated", test_files,
            "test output (always invisible to ID resolution)", test_color,
        )

        if self._gen_tree.topLevelItemCount() == 0:
            it = QW.QTreeWidgetItem(
                ["(none yet - run the node to populate)", "", ""],
            )
            it.setForeground(0, QG.QColor(_T.FG_MUTED))
            it.setFlags(Qt.NoItemFlags)
            self._gen_tree.addTopLevelItem(it)

        self._last_gen_node_id = node.id

    def _single_node(self) -> Node | None:
        if len(self._current_ids) != 1:
            return None

        return self.project.nodes.get(self._current_ids[0])

    # ---- per-node variables (script + env) ----

    def _referenced_script_vars_for_node(self, node: Node) -> set[str]:
        """
        names referenced via {@NAME} in the node's active build/test sets
        """
        names: set[str] = set()

        for set_name, registry in (
            (node.command_set, self.project.command_sets),
            (node.test_set, self.project.test_sets),
        ):
            if not set_name:
                continue

            cs = registry.get(set_name)

            if cs is None:
                continue

            try:
                names.update(cs.referenced_script_vars())
            except Exception:
                pass

        return names

    def _refresh_variables(self) -> None:
        node = self._single_node()

        if node is None:
            return

        self._vars_loading = True
        try:
            referenced = self._referenced_script_vars_for_node(node)
            stored = dict(getattr(node, "script_vars", {}) or {})

            # auto-create empty entries for referenced names so a run
            # doesn't fail with "missing variable" before the user types
            auto_added = False

            for name in referenced:
                if name not in stored:
                    stored[name] = ""
                    auto_added = True

            if auto_added:
                node.script_vars = dict(stored)

                # quiet save - no history entry, change is derived
                try:
                    self.project.save()
                except OSError:
                    pass

            # referenced first, then user-defined extras
            ordered_names: list[str] = []

            for n in sorted(referenced):
                ordered_names.append(n)

            for n in sorted(stored.keys()):
                if n not in referenced:
                    ordered_names.append(n)

            self._vars_table.setRowCount(0)

            for name in ordered_names:
                row = self._vars_table.rowCount()
                self._vars_table.insertRow(row)
                self._vars_table.setItem(row, 0, QW.QTableWidgetItem(name))
                self._vars_table.setItem(
                    row, 1, QW.QTableWidgetItem(stored.get(name, "")),
                )

                used_item = QW.QTableWidgetItem(
                    "o" if name in referenced else ""
                )
                used_item.setTextAlignment(Qt.AlignCenter)
                used_item.setFlags(Qt.ItemIsEnabled)
                used_item.setForeground(
                    QG.QColor("#3aaa55") if name in referenced
                    else QG.QColor("#6f6a64")
                )
                used_item.setToolTip(
                    "Referenced by the active build/test set."
                    if name in referenced
                    else "Defined here but no {@...} reference is active."
                )
                self._vars_table.setItem(row, 2, used_item)

            env = dict(getattr(node, "env_vars", {}) or {})
            self._env_table.setRowCount(0)

            for name in sorted(env.keys()):
                row = self._env_table.rowCount()
                self._env_table.insertRow(row)
                self._env_table.setItem(row, 0, QW.QTableWidgetItem(name))
                self._env_table.setItem(row, 1, QW.QTableWidgetItem(env[name]))
        finally:
            self._vars_loading = False

    def _read_two_col_table(
        self,
        table: QW.QTableWidget,
    ) -> tuple[dict[str, str], list[str]]:
        """
        return (mapping, duplicates) - duplicates keep the LAST value
        """
        out: dict[str, str] = {}
        dups: list[str] = []
        seen: set[str] = set()

        for r in range(table.rowCount()):
            name_it = table.item(r, 0)
            val_it = table.item(r, 1)
            name = (name_it.text().strip() if name_it else "")
            value = (val_it.text() if val_it else "")

            if not name:
                continue

            if name in seen:
                dups.append(name)

            seen.add(name)
            out[name] = value

        return out, dups

    def _on_script_vars_edited(self, _item) -> None:
        if self._vars_loading:
            return

        node = self._single_node()

        if node is None:
            return

        mapping, _dups = self._read_two_col_table(self._vars_table)

        if dict(getattr(node, "script_vars", {}) or {}) == mapping:
            return

        old = dict(getattr(node, "script_vars", {}) or {})
        node.script_vars = mapping

        self.project.save()
        self.edit_committed.emit({
            "kind": "script_vars", "node_id": node.id,
            "label": "edit script variables",
            "old": old, "new": dict(mapping),
        })
        self.node_modified.emit(node.id)

    def _on_env_vars_edited(self, _item) -> None:
        if self._vars_loading:
            return

        node = self._single_node()

        if node is None:
            return

        mapping, _dups = self._read_two_col_table(self._env_table)

        if dict(getattr(node, "env_vars", {}) or {}) == mapping:
            return

        old = dict(getattr(node, "env_vars", {}) or {})
        node.env_vars = mapping

        self.project.save()
        self.edit_committed.emit({
            "kind": "env_vars", "node_id": node.id,
            "label": "edit env vars",
            "old": old, "new": dict(mapping),
        })
        self.node_modified.emit(node.id)

    def _on_add_script_var_row(self) -> None:
        if self._single_node() is None:
            return

        row = self._vars_table.rowCount()
        self._vars_loading = True
        try:
            self._vars_table.insertRow(row)
            self._vars_table.setItem(row, 0, QW.QTableWidgetItem(""))
            self._vars_table.setItem(row, 1, QW.QTableWidgetItem(""))
            used_it = QW.QTableWidgetItem("")
            used_it.setFlags(Qt.ItemIsEnabled)
            self._vars_table.setItem(row, 2, used_it)
        finally:
            self._vars_loading = False

        self._vars_table.setCurrentCell(row, 0)
        self._vars_table.editItem(self._vars_table.item(row, 0))

    def _on_remove_script_var_rows(self) -> None:
        node = self._single_node()

        if node is None:
            return

        rows = sorted(
            {i.row() for i in self._vars_table.selectedItems()},
            reverse=True,
        )

        if not rows:
            return

        self._vars_loading = True
        try:
            for r in rows:
                self._vars_table.removeRow(r)
        finally:
            self._vars_loading = False

        self._on_script_vars_edited(None)

    def _on_detect_script_vars(self) -> None:
        """
        scan the active build/test set for {@NAME} and add a row per missing name
        """
        node = self._single_node()

        if node is None:
            return

        referenced = self._referenced_script_vars_for_node(node)

        if not referenced:
            QW.QMessageBox.information(
                self,
                "Detect script variables",
                "The active build/test set does not reference any "
                "{@NAME} placeholders.",
            )
            return

        existing: set[str] = set()

        for r in range(self._vars_table.rowCount()):
            it = self._vars_table.item(r, 0)

            if it and it.text().strip():
                existing.add(it.text().strip())

        new_names = sorted(referenced - existing)

        if not new_names:
            QW.QMessageBox.information(
                self,
                "Detect script variables",
                "All referenced variables already have rows.",
            )
            return

        self._vars_loading = True
        try:
            for name in new_names:
                row = self._vars_table.rowCount()
                self._vars_table.insertRow(row)
                self._vars_table.setItem(row, 0, QW.QTableWidgetItem(name))
                self._vars_table.setItem(row, 1, QW.QTableWidgetItem(""))
                used_it = QW.QTableWidgetItem("o")
                used_it.setFlags(Qt.ItemIsEnabled)
                used_it.setForeground(QG.QColor("#3aaa55"))
                self._vars_table.setItem(row, 2, used_it)
        finally:
            self._vars_loading = False

        self._on_script_vars_edited(None)

    def _on_add_env_var_row(self) -> None:
        if self._single_node() is None:
            return

        row = self._env_table.rowCount()
        self._vars_loading = True
        try:
            self._env_table.insertRow(row)
            self._env_table.setItem(row, 0, QW.QTableWidgetItem(""))
            self._env_table.setItem(row, 1, QW.QTableWidgetItem(""))
        finally:
            self._vars_loading = False

        self._env_table.setCurrentCell(row, 0)
        self._env_table.editItem(self._env_table.item(row, 0))

    def _on_remove_env_var_rows(self) -> None:
        node = self._single_node()

        if node is None:
            return

        rows = sorted(
            {i.row() for i in self._env_table.selectedItems()},
            reverse=True,
        )

        if not rows:
            return

        self._vars_loading = True
        try:
            for r in rows:
                self._env_table.removeRow(r)
        finally:
            self._vars_loading = False

        self._on_env_vars_edited(None)

    # ---- dependencies ----

    def _refresh_deps(self) -> None:
        node = self._single_node()

        if not node:
            self._deps_rebuilding = True
            try:
                self._deps_list.clear()
            finally:
                self._deps_rebuilding = False
            return

        # no-op fast path - FS watcher fires this every couple of seconds
        existing = [
            self._deps_list.item(i).data(Qt.UserRole)
            for i in range(self._deps_list.count())
        ]

        if existing == list(node.parent_ids):
            return

        cur = self._deps_list.currentItem()
        prev_pid = cur.data(Qt.UserRole) if cur is not None else None

        self._deps_rebuilding = True
        try:
            self._deps_list.clear()

            for pid in node.parent_ids:
                p = self.project.nodes.get(pid)

                if p is None:
                    path_text = f"<missing {pid}>"
                    grp_label = ""
                    grp_color = ""
                else:
                    path_text = p.path
                    grp_label = (
                        self.project.label_display_name(p.label) if p.label else ""
                    )
                    grp_color = (
                        self.project.label_color(p.label) if p.label else ""
                    )

                # text is empty - the row is painted by _DepRowWidget
                it = QW.QListWidgetItem("")
                it.setData(Qt.UserRole, pid)
                it.setSizeHint(QC.QSize(0, 28))
                it.setToolTip(path_text)
                self._deps_list.addItem(it)

                row_widget = _DepRowWidget(
                    path_text, grp_label, grp_color, self._deps_list,
                )
                self._deps_list.setItemWidget(it, row_widget)

            if prev_pid is not None:
                for i in range(self._deps_list.count()):
                    if self._deps_list.item(i).data(Qt.UserRole) == prev_pid:
                        self._deps_list.setCurrentRow(i)
                        break
        finally:
            self._deps_rebuilding = False

    def _on_dep_item_double_clicked(self, item) -> None:
        if item is None or self.project is None:
            return

        pid = item.data(Qt.UserRole)

        if not pid or pid not in self.project.nodes:
            return

        self.request_focus_node.emit(pid)

    def _on_deps_rows_moved(self) -> None:
        """
        User finished a drag-reorder of the parents list. Read the
        item order back and apply it to the node, exactly the same way
        the up/down buttons do.
        """
        if self._deps_rebuilding:
            return
        node = self._single_node()
        if node is None:
            return
        new_order = [self._deps_list.item(i).data(Qt.UserRole)
                     for i in range(self._deps_list.count())]
        if list(node.parent_ids) == new_order:
            return
        old_order = list(node.parent_ids)
        node.parent_ids = list(new_order)
        self.project.save()
        self.parents_modified.emit(node.id)
        self.edit_committed.emit({
            "kind": "reorder_parents", "node_id": node.id,
            "label": "reorder parents",
            "old": old_order, "new": list(new_order),
        })

    def _on_add_parent(self) -> None:
        node = self._single_node()

        if not node:
            return

        # cycle-creating picks are rejected at apply time with a clear error
        candidates = []

        for nid, n in self.project.nodes.items():
            if nid == node.id or nid in node.parent_ids:
                continue
            candidates.append((n.name, nid))

        if not candidates:
            QW.QMessageBox.information(
                self, "Add parent", "No other nodes available.",
            )
            return

        candidates.sort()

        name, ok = QW.QInputDialog.getItem(
            self, "Add parent", "Parent node:",
            [n for n, _ in candidates], 0, False,
        )

        if not ok or not name:
            return

        nid = next(i for n, i in candidates if n == name)

        if self.project._would_create_cycle(node.id, nid):
            QW.QMessageBox.warning(
                self,
                "Cannot add parent",
                f"Adding '{name}' as a parent of '{node.name}' would create "
                f"a circular dependency.",
            )
            return

        node.parent_ids.append(nid)

        self.project.save()
        self._refresh_deps()
        self.parents_modified.emit(node.id)
        self.edit_committed.emit({
            "kind": "add_parent", "node_id": node.id,
            "label": "add dependency",
            "parent_id": nid,
        })

    def _on_remove_parent(self) -> None:
        node = self._single_node()

        if not node or not node.parent_ids:
            return

        # prefer the highlighted entry; fall back to a popup chooser
        cur = self._deps_list.currentItem()

        if cur is not None:
            removed_pid = cur.data(Qt.UserRole)
        else:
            names = []

            for pid in node.parent_ids:
                p = self.project.nodes.get(pid)
                names.append(p.name if p else pid)

            name, ok = QW.QInputDialog.getItem(
                self, "Remove parent", "Parent to remove:", names, 0, False,
            )

            if not ok:
                return

            removed_pid = node.parent_ids[names.index(name)]

        if removed_pid not in node.parent_ids:
            return

        node.parent_ids = [p for p in node.parent_ids if p != removed_pid]

        self.project.save()
        self._refresh_deps()
        self.parents_modified.emit(node.id)
        self.edit_committed.emit({
            "kind": "remove_parent", "node_id": node.id,
            "label": "remove dependency",
            "parent_id": removed_pid,
        })

    def _on_move_parent(self, delta: int) -> None:
        """
        move highlighted parent up/down - parent order picks the
        ID-resolution winner (left-to-right, first match)
        """
        node = self._single_node()

        if not node or not node.parent_ids:
            return

        cur = self._deps_list.currentItem()

        if cur is None:
            return

        pid = cur.data(Qt.UserRole)

        try:
            idx = node.parent_ids.index(pid)
        except ValueError:
            return

        new_idx = idx + delta

        if new_idx < 0 or new_idx >= len(node.parent_ids):
            return

        old_order = list(node.parent_ids)
        node.parent_ids[idx], node.parent_ids[new_idx] = (
            node.parent_ids[new_idx], node.parent_ids[idx],
        )
        new_order = list(node.parent_ids)

        self.project.save()
        self._refresh_deps()

        # re-select the moved parent so follow-up presses keep moving it
        for i in range(self._deps_list.count()):
            if self._deps_list.item(i).data(Qt.UserRole) == pid:
                self._deps_list.setCurrentRow(i)
                break

        self.parents_modified.emit(node.id)
        self.edit_committed.emit({
            "kind": "reorder_parents", "node_id": node.id,
            "label": "reorder parents",
            "old": old_order, "new": new_order,
        })

    # ---- files ----

    def _refresh_files(self) -> None:
        # snapshot selection + scroll so the FS-watcher tick doesn't wipe them
        prev_selected_path: str | None = None
        cur = self._files_tree.currentItem()

        if cur is not None:
            prev_selected_path = cur.data(0, Qt.UserRole)

        prev_scroll = self._files_tree.verticalScrollBar().value()

        node = self._single_node()

        # quiet-tick fast path: same signature means nothing visible changed
        signature = self._files_tree_signature(node) if node else None
        last_sig = getattr(self, "_files_tree_last_signature", None)
        last_node = getattr(self, "_last_files_node_id", None)
        same_node = (node is not None and last_node == node.id)

        if (
            node is not None
            and same_node
            and signature == last_sig
            and self._files_tree.topLevelItemCount() > 0
        ):
            return

        # snapshot the previous node's expansion before clearing
        prev_node_id = last_node

        if prev_node_id and self._files_tree.topLevelItemCount() > 0:
            snap: dict[str, bool] = {}

            for i in range(self._files_tree.topLevelItemCount()):
                top_it = self._files_tree.topLevelItem(i)
                snap[top_it.text(0)] = top_it.isExpanded()

            self._files_expansion[prev_node_id] = snap

        self._files_tree.clear()

        if not node:
            self._last_files_node_id = None
            self._files_tree_last_signature = None
            return

        self._files_tree_last_signature = signature

        # generated files go in their own section below
        files = self.project.list_files(node, exclude_generated=True)
        saved_expansion = self._files_expansion.get(node.id, {})

        for fid in sorted(self.project.file_ids.keys()):
            rule = self.project.file_ids[fid]
            local_matches = [f for f in files if rule.matches(f.name)]
            resolved = self.project.resolve_id_in_dependencies(node, fid)

            if local_matches:
                source = "self"
                color = QG.QColor("#a3b18a")
            elif resolved is not None:
                # ask the model which layer supplied the match - distinguishes
                # group-resource from parent-direct
                src = self.project.resolve_id_source(node, fid)

                if src == "global":
                    source = "global"
                    color = QG.QColor("#c19a6b")
                elif src == "group":
                    source = "group"
                    color = QG.QColor("#9a4f7e")
                else:
                    source = "parent"
                    color = QG.QColor("#8aa3b1")
            else:
                source = "missing"
                color = QG.QColor(_T.FG_MUTED)

            if source == "missing" and self._filter_matched_cb.isChecked():
                continue

            top = QW.QTreeWidgetItem([f"{fid}  ({rule.pattern})", source, ""])
            top.setForeground(0, color)
            top.setForeground(1, color)
            top.setData(0, FileDropTree.FID_META_ROLE, (fid, source))

            if local_matches:
                for fpath in local_matches:
                    child = QW.QTreeWidgetItem(
                        [fpath.name, "in this node", _safe_size(fpath)],
                    )
                    child.setData(0, Qt.UserRole, str(fpath))
                    top.addChild(child)
            elif resolved is not None:
                # for parent/group-supplied files surface the source node
                # name instead of the on-disk path
                if source in ("parent", "group"):
                    origin = self.project.resolve_id_origin(node, fid)
                    info = (
                        origin.name if origin is not None
                        else ("a group node" if source == "group" else "a parent")
                    )
                    display_name = resolved.name
                else:
                    info = str(resolved)
                    display_name = resolved.name

                child = QW.QTreeWidgetItem(
                    [display_name, info, _safe_size(resolved)],
                )
                child.setData(0, Qt.UserRole, str(resolved))

                if source in ("parent", "group"):
                    via = "group" if source == "group" else "parent"
                    child.setToolTip(
                        0, f"{resolved.name} (from {info} via {via})",
                    )

                top.addChild(child)

            self._files_tree.addTopLevelItem(top)
            key = top.text(0)

            if key in saved_expansion:
                top.setExpanded(saved_expansion[key])
            else:
                top.setExpanded(bool(local_matches))

        # unmatched files in the node folder
        unmatched: list[Path] = []

        for f in files:
            if not any(
                r.matches(f.name) for r in self.project.file_ids.values()
            ):
                unmatched.append(f)

        if unmatched:
            top = QW.QTreeWidgetItem(
                ["(unmatched files)", f"{len(unmatched)} files", ""],
            )
            top.setForeground(0, QG.QColor(_T.FG_MUTED))

            for fpath in unmatched:
                child = QW.QTreeWidgetItem(
                    [fpath.name, "", _safe_size(fpath)],
                )
                child.setData(0, Qt.UserRole, str(fpath))
                top.addChild(child)

            self._files_tree.addTopLevelItem(top)
            key = top.text(0)

            if key in saved_expansion:
                top.setExpanded(saved_expansion[key])
            else:
                top.setExpanded(True)

        # ignored-files bucket - separate so it's clear they don't resolve
        if self._show_ignored_cb.isChecked():
            ignored = self._list_ignored_files(node)

            if ignored:
                top = QW.QTreeWidgetItem(
                    ["(ignored files)", f"{len(ignored)} files", ""],
                )
                top.setForeground(0, QG.QColor(_T.FG_MUTED))

                for fpath in ignored:
                    child = QW.QTreeWidgetItem(
                        [fpath.name, "ignored by project rule", _safe_size(fpath)],
                    )
                    child.setData(0, Qt.UserRole, str(fpath))
                    child.setForeground(0, QG.QColor(_T.FG_MUTED))
                    top.addChild(child)

                self._files_tree.addTopLevelItem(top)
                key = top.text(0)

                if key in saved_expansion:
                    top.setExpanded(saved_expansion[key])
                else:
                    top.setExpanded(True)

        self._last_files_node_id = node.id

        if prev_selected_path:
            self._reselect_tree_path(prev_selected_path)

        # restore scroll AFTER setCurrentItem (Qt auto-scrolls on selection)
        self._files_tree.verticalScrollBar().setValue(prev_scroll)

    def _files_tree_signature(self, node: Node):
        """
        compact tuple covering everything that affects the files tree's
        content for ``node`` - lets _refresh_files short-circuit on quiet ticks
        """
        try:
            files = self.project.list_files(node, exclude_generated=True)
        except Exception:
            files = []

        try:
            file_sig = tuple(sorted(
                (p.name, p.stat().st_size, int(p.stat().st_mtime))
                for p in files if p.is_file()
            ))
        except OSError:
            file_sig = tuple(sorted((p.name, 0, 0) for p in files))

        rules_sig = tuple(sorted(
            (r.id, r.pattern) for r in self.project.file_ids.values()
        ))

        toggles = (
            bool(self._filter_matched_cb.isChecked()),
            bool(self._show_ignored_cb.isChecked()),
        )

        gen_sig = (
            tuple(node.generated_files or ()),
            tuple(node.test_generated_files or ()),
        )

        return (rules_sig, file_sig, gen_sig, toggles)

    def _list_ignored_files(self, node: Node) -> list[Path]:
        d = self.project.node_dir(node)

        if not d.exists():
            return []

        out: list[Path] = []

        for p in d.iterdir():
            if not p.is_file():
                continue
            if self.project.is_ignored(p.name):
                out.append(p)

        return sorted(out)

    def _reselect_tree_path(self, path: str) -> None:
        for i in range(self._files_tree.topLevelItemCount()):
            top = self._files_tree.topLevelItem(i)

            if top.data(0, Qt.UserRole) == path:
                self._files_tree.setCurrentItem(top)
                return

            for j in range(top.childCount()):
                child = top.child(j)

                if child.data(0, Qt.UserRole) == path:
                    self._files_tree.setCurrentItem(child)
                    return

    def _on_add_files(self) -> None:
        node = self._single_node()

        if not node:
            return

        paths, _ = QW.QFileDialog.getOpenFileNames(self, "Add files to node")

        if not paths:
            return

        self._copy_files_to_current_node(paths)

    def _on_create_empty_for_id(self) -> None:
        """
        spawn a blank file - name must match a Writable File ID rule
        """
        node = self._single_node()

        if not node:
            return

        name, ok = QW.QInputDialog.getText(
            self,
            "Create empty file for ID",
            "File name (must match a Writable File ID pattern):",
        )

        if not ok:
            return

        name = (name or "").strip()

        if not name:
            return

        if "/" in name or "\\" in name:
            QW.QMessageBox.warning(
                self, "Invalid filename",
                "File names can't include path separators. The file will be "
                "created directly inside this node's folder.",
            )
            return

        matched_rule = None

        for rule in self.project.file_ids.values():
            try:
                if rule.matches(name):
                    matched_rule = rule
                    break
            except Exception:
                continue

        if matched_rule is None:
            QW.QMessageBox.warning(
                self, "No matching File ID",
                f"'{name}' doesn't match any registered File ID pattern. "
                f"Add a rule for it in the File IDs editor first, mark it "
                f"Writable, then try again.",
            )
            return

        if not bool(getattr(matched_rule, "editor_allowed", False)):
            QW.QMessageBox.warning(
                self,
                "Not a Writable File ID",
                f"'{name}' matches File ID <b>{matched_rule.id}</b>, but "
                f"that rule isn't marked Writable. Enable the Writable "
                f"column for it in the File IDs editor first.",
            )
            return

        dest_dir = self.project.node_dir(node)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name

        if dest.exists():
            QW.QMessageBox.warning(
                self, "Already exists",
                f"'{name}' already exists in this node's folder.",
            )
            return

        try:
            dest.touch()
        except OSError as e:
            QW.QMessageBox.warning(self, "Could not create", str(e))
            return

        self._refresh_files()
        self.self_files_changed.emit(node.id)

    def _on_files_dropped(self, paths: list) -> None:
        if len(self._current_ids) != 1:
            QW.QMessageBox.information(
                self,
                "No single node selected",
                "Select exactly one node first, then drop files into it.",
            )
            return

        self._copy_files_to_current_node(paths)

    def _copy_files_to_current_node(self, paths: list) -> None:
        node = self._single_node()

        if not node:
            return

        dest = self.project.node_dir(node)
        dest.mkdir(parents=True, exist_ok=True)

        errors = []
        for p in paths:
            src = Path(p)

            try:
                shutil.copy2(src, dest / src.name)
            except Exception as e:
                errors.append(f"{src.name}: {e}")

        if errors:
            QW.QMessageBox.warning(self, "Some files failed", "\n".join(errors))

        self._refresh_files()
        self.self_files_changed.emit(node.id)

    def _on_open_folder(self) -> None:
        node = self._single_node()

        if not node:
            return

        d = self.project.node_dir(node)
        d.mkdir(parents=True, exist_ok=True)
        QG.QDesktopServices.openUrl(QC.QUrl.fromLocalFile(str(d.resolve())))

    def _on_delete_file(self) -> None:
        item = self._files_tree.currentItem()

        if not item or not item.data(0, Qt.UserRole):
            return

        path = Path(item.data(0, Qt.UserRole))

        if QW.QMessageBox.question(
            self, "Delete file", f"Delete {path.name}?",
        ) != QW.QMessageBox.Yes:
            return

        try:
            path.unlink()
        except Exception as e:
            QW.QMessageBox.warning(self, "Delete failed", str(e))

        self._refresh_files()
        node = self._single_node()

        if node is not None:
            self.self_files_changed.emit(node.id)

    def _on_fid_origin_focus_requested(self, fid: str) -> None:
        """
        parent/group FID row was double-clicked - resolve the origin
        node and ask the main window to centre the canvas on it
        """
        node = self._single_node()

        if node is None or self.project is None:
            return

        try:
            origin = self.project.resolve_id_origin(node, fid)
        except Exception:
            origin = None

        if origin is None:
            return

        self.request_focus_node.emit(origin.id)

    def _on_file_tree_double_clicked(
        self,
        item: QW.QTreeWidgetItem,
        _column: int,
    ) -> None:
        if item is None:
            return

        path_data = item.data(0, Qt.UserRole)

        if not path_data:
            return

        path = Path(path_data)

        if not path.exists() or not path.is_file():
            QW.QMessageBox.information(
                self, "File missing",
                f"{path.name} no longer exists on disk.",
            )
            return

        from ..dialogs.file_preview_dialog import open_or_prompt
        open_or_prompt(path, self.project, parent=self)

    # ---- meta edits ----

    def _on_name_changed(self) -> None:
        node = self._single_node()

        if not node:
            return

        new_name = self._name_edit.text().strip()

        if not new_name:
            return

        if node.name == new_name:
            return

        old_name = node.name

        try:
            self.project.rename_node(node.id, new_name)
        except Exception as e:
            QW.QMessageBox.warning(self, "Rename failed", str(e))
            self._name_edit.setText(node.name)
            return

        self.project.save()

        # re-render the header with the same prefix-aware formatting
        self._header.setTextFormat(Qt.RichText)

        if node.label:
            self._header.setText(
                f"<span style='font-size:13px;color:{_T.FG_MUTED};'>{node.label}.</span>{node.name}"
            )
        else:
            self._header.setText(node.name)

        self.node_modified.emit(node.id)
        self.edit_committed.emit({
            "kind": "name", "node_id": node.id,
            "label": "rename node",
            "old": old_name, "new": new_name,
        })

    def _on_comment_changed(self) -> None:
        if not self._current_ids:
            return

        text = self._comment_edit.toPlainText()

        for nid in self._current_ids:
            n = self.project.nodes.get(nid)

            if n is not None:
                n.comment = text

        if not hasattr(self, "_save_timer"):
            self._save_timer = QC.QTimer(self)
            self._save_timer.setSingleShot(True)
            self._save_timer.timeout.connect(self.project.save)

        self._save_timer.start(500)

    def _on_label_changed(self) -> None:
        if not self._current_ids:
            return

        idx = self._label_combo.currentIndex()

        if idx < 0:
            return

        data = self._label_combo.itemData(idx)

        # None is the (varies) sentinel - leave existing labels alone
        if data is None:
            return

        new_label: str = data

        targets = [
            self.project.nodes[i] for i in self._current_ids
            if i in self.project.nodes
        ]

        if not targets:
            return

        if all(n.label == new_label for n in targets):
            return

        # snapshot (label, name) per-node so the undo can restore both halves
        # when auto_rename fires
        pre_state = {n.id: (n.label, n.name) for n in targets}

        for n in targets:
            if n.label == new_label:
                continue

            try:
                self.project.set_node_label(n.id, new_label, auto_rename=True)
            except (ValueError, OSError) as e:
                QW.QMessageBox.warning(self, "Cannot apply label", str(e))
                self.refresh()
                return

        self.project.save()

        # one undo entry for the whole batch
        changing = [
            (nid, old_lbl, old_name)
            for nid, (old_lbl, old_name) in pre_state.items()
            if old_lbl != new_label
        ]
        group_label = (
            f"change group on {len(changing)} nodes"
            if len(changing) > 1 else "change group"
        )

        self.begin_edit_group.emit(group_label)
        try:
            for nid, old_lbl, old_name in changing:
                cur = self.project.nodes.get(nid)
                new_name = cur.name if cur is not None else old_name
                self.edit_committed.emit({
                    "kind": "label", "node_id": nid,
                    "label": "change group",
                    "old": old_lbl, "new": new_label,
                    "old_name": old_name, "new_name": new_name,
                })
        finally:
            self.end_edit_group.emit()

        for nid in list(self._current_ids):
            self.node_modified.emit(nid)

        self.refresh()

    def _all_labels_match(self) -> bool:
        if not self._current_ids:
            return True

        labels = {
            self.project.nodes[i].label
            for i in self._current_ids if i in self.project.nodes
        }

        return len(labels) == 1

    def _on_passthrough_changed(self, checked: bool) -> None:
        if not self._current_ids:
            return

        # ignore intermediate Qt.PartiallyChecked from tristate clicks
        if self._passthrough_cb.checkState() == Qt.PartiallyChecked:
            return

        self._passthrough_cb.setTristate(False)

        changes: list = []

        for nid in self._current_ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            old = bool(n.passthrough)
            new = bool(checked)

            if old == new:
                continue

            n.passthrough = new
            changes.append((nid, old, new))

        if not changes:
            return

        group_label = (
            f"toggle passthrough on {len(changes)} nodes"
            if len(changes) > 1 else "passthrough toggle"
        )

        self.begin_edit_group.emit(group_label)
        try:
            for nid, old, new in changes:
                self.edit_committed.emit({
                    "kind": "passthrough", "node_id": nid,
                    "label": "passthrough toggle",
                    "old": old, "new": new,
                })
        finally:
            self.end_edit_group.emit()

        self.project.save()

        for nid in list(self._current_ids):
            self.node_modified.emit(nid)

    def _on_disabled_changed(self, checked: bool) -> None:
        """
        delegates the flip to MainWindow so the cascade rule (down on
        disable, up on enable) lives in one place
        """
        if not self._current_ids:
            return

        if self._disabled_cb.checkState() == Qt.PartiallyChecked:
            return

        self._disabled_cb.setTristate(False)

        eligible_ids = [
            nid for nid in self._current_ids
            if (
                nid in self.project.nodes
                and self.project.nodes[nid].kind != NodeKind.GROUP_OUTPUT
            )
        ]

        if not eligible_ids:
            return

        self.disabled_toggle_requested.emit(eligible_ids, bool(checked))

    def _on_cmd_changed(self) -> None:
        if not self._current_ids:
            return

        if self._cmd_combo.currentText() == VARIES_TEXT:
            return

        cs_id = self._cmd_combo.currentData() or ""
        new_value = cs_id if cs_id else None

        self._sync_varies_combo_entry(self._cmd_combo, show=False)

        changes = []

        for nid in self._current_ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            old = n.command_set

            if old == new_value:
                continue

            n.command_set = new_value
            changes.append((nid, old))

        if changes:
            grp = (
                f"change build set on {len(changes)} nodes"
                if len(changes) > 1 else "change build set"
            )

            self.begin_edit_group.emit(grp)
            try:
                for nid, old in changes:
                    self.edit_committed.emit({
                        "kind": "command_set", "node_id": nid,
                        "label": "change build set",
                        "old": old, "new": new_value,
                    })
            finally:
                self.end_edit_group.emit()

        self.project.save()

        for nid in list(self._current_ids):
            self.node_modified.emit(nid)

    def _on_script_popout(self) -> None:
        """
        Ctrl+E / pop-out: opens ScriptEditorDialog for script nodes,
        delegates to MainWindow's build-set editor for build nodes
        """
        if not self._current_ids or len(self._current_ids) != 1:
            return

        nid = self._current_ids[0]
        n = self.project.nodes.get(nid)

        if n is None:
            return

        if n.kind == NodeKind.BUILD:
            if not n.command_set:
                self._cmd_combo.setFocus()
                return

            self.request_edit_build_set.emit(nid)
            return

        if n.kind != NodeKind.SCRIPT:
            return

        # flush half-typed body so the dialog opens with the canonical state
        self._flush_pending_script_edit()

        from ..dialogs.script_editor_dialog import ScriptEditorDialog

        dlg = ScriptEditorDialog(self.project, n, self)
        old = n.script or ""
        dlg.exec()
        new = n.script or ""

        if old != new:
            # "kind" MUST match the Node attribute - MainWindow's generic
            # setattr-undo path keys off it
            self.edit_committed.emit({
                "kind": "script", "node_id": nid,
                "label": "edit script (pop-out)",
                "old": old, "new": new,
            })

        self._refresh_script_section(n)
        self.node_modified.emit(nid)

    def _on_script_changed(self) -> None:
        """
        inline script body edited - debounced into one undo entry per burst
        """
        # route to the node the editor is BOUND to, not _current_ids[0] -
        # the difference matters when textChanged fires after a selection
        # switch but before _refresh_script_section rebinds
        nid = getattr(self, "_script_editor_bound_nid", None)

        if not nid or len(self._current_ids) != 1:
            return

        if nid != self._current_ids[0]:
            return

        n = self.project.nodes.get(nid)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        # body_text returns ONLY the editable middle when wrap is active
        new_text = self._script_edit.body_text()

        if n.script == new_text:
            return

        old = n.script
        n.script = new_text

        # script body IS the build recipe - editing it invalidates last-OK
        if n.build_state == BuildState.OK:
            self.self_files_changed.emit(nid)

        if not hasattr(self, "_script_save_timer"):
            self._script_save_timer = QC.QTimer(self)
            self._script_save_timer.setSingleShot(True)
            self._script_save_timer.timeout.connect(
                self._flush_pending_script_edit
            )

        if not hasattr(self, "_script_old_snapshot"):
            self._script_old_snapshot = old

        self._script_save_timer.start(500)
        self.node_modified.emit(nid)

    def _flush_pending_script_edit(self) -> None:
        if not self._current_ids or len(self._current_ids) != 1:
            return

        nid = self._current_ids[0]
        n = self.project.nodes.get(nid)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        old = getattr(self, "_script_old_snapshot", n.script)
        new = n.script

        if old != new:
            # "script" (NOT "script_body") - kind must match the Node attr
            self.edit_committed.emit({
                "kind": "script", "node_id": nid,
                "label": "edit script", "old": old, "new": new,
            })

        self.project.save()

        if hasattr(self, "_script_old_snapshot"):
            del self._script_old_snapshot

    def _on_script_use_global_changed(self, _on: bool) -> None:
        if not self._current_ids or len(self._current_ids) != 1:
            return

        nid = self._current_ids[0]
        n = self.project.nodes.get(nid)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        n.use_global_prefix = self._script_use_prefix_cb.isChecked()
        n.use_global_suffix = self._script_use_suffix_cb.isChecked()

        self.project.save()
        self._refresh_script_section(n)

    def _on_script_lock_changed(self) -> None:
        if not self._current_ids or len(self._current_ids) != 1:
            return

        nid = self._current_ids[0]
        n = self.project.nodes.get(nid)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        new_value = self._script_lock_combo.currentData() or ""
        old = getattr(n, "script_lock", "") or ""

        if old == new_value:
            return

        n.script_lock = new_value

        self.edit_committed.emit({
            "kind": "script_lock", "node_id": nid,
            "label": "change script lock",
            "old": old, "new": new_value,
        })
        self.project.save()
        self.node_modified.emit(nid)

    def _on_script_interp_changed(self) -> None:
        if not self._current_ids or len(self._current_ids) != 1:
            return

        nid = self._current_ids[0]
        n = self.project.nodes.get(nid)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        new_value = self._script_interp.currentData() or Interpreter.WSL_BASH

        if n.script_interpreter == new_value:
            return

        old = n.script_interpreter
        n.script_interpreter = new_value

        self.edit_committed.emit({
            "kind": "script_interpreter", "node_id": nid,
            "label": "change script interpreter",
            "old": old, "new": new_value,
        })
        self.project.save()

        # interpreter swap changes which prefix/suffix is in scope
        self._refresh_script_section(n)
        self.node_modified.emit(nid)

    def _on_test_changed(self) -> None:
        if not self._current_ids:
            return

        if self._test_combo.currentText() == VARIES_TEXT:
            return

        cs_id = self._test_combo.currentData() or ""
        new_value = cs_id if cs_id else None

        self._sync_varies_combo_entry(self._test_combo, show=False)

        changes = []

        for nid in self._current_ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            old = n.test_set

            if old == new_value:
                continue

            n.test_set = new_value
            changes.append((nid, old))

        if changes:
            grp = (
                f"change test set on {len(changes)} nodes"
                if len(changes) > 1 else "change test set"
            )

            self.begin_edit_group.emit(grp)
            try:
                for nid, old in changes:
                    self.edit_committed.emit({
                        "kind": "test_set", "node_id": nid,
                        "label": "change test set",
                        "old": old, "new": new_value,
                    })
            finally:
                self.end_edit_group.emit()

        self.project.save()

        for nid in list(self._current_ids):
            self.node_modified.emit(nid)

    # ---- run controls ----

    def _on_run(self) -> None:
        for nid in list(self._current_ids):
            self.request_run.emit(nid)

    def _on_test(self) -> None:
        for nid in list(self._current_ids):
            self.request_test.emit(nid)

    def _on_cancel(self) -> None:
        for nid in list(self._current_ids):
            n = self.project.nodes.get(nid)

            if n and is_active(n):
                self.request_cancel.emit(nid)

    def _on_time_machine(self) -> None:
        node = self._single_node()

        if node is None:
            return

        self.request_time_machine.emit(node.id)

    def _on_delete_node(self) -> None:
        if not self._current_ids:
            return

        self.request_delete.emit(self._current_ids[0])

    def _on_reset(self) -> None:
        if not self._current_ids:
            return

        names = [
            self.project.nodes[i].name
            for i in self._current_ids if i in self.project.nodes
        ]
        target = "this node" if len(names) == 1 else f"{len(names)} nodes"
        msg = (
            f"Reset {target}?\n\n"
            f"Generated files will be deleted from disk and run state "
            f"(status, accuracy, exit code) will be cleared."
        )

        if QW.QMessageBox.question(self, "Reset", msg) != QW.QMessageBox.Yes:
            return

        for nid in list(self._current_ids):
            try:
                self.project.reset_node(nid)
            except Exception as e:
                QW.QMessageBox.warning(
                    self, "Reset failed",
                    f"{self.project.nodes[nid].name}: {e}",
                )

        self.project.save()

        for nid in list(self._current_ids):
            self.node_modified.emit(nid)

        self.refresh()
