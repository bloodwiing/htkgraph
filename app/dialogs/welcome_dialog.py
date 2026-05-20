from __future__ import annotations

from pathlib import Path

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QSize, Signal

from .. import theme as _T
from ..core import project_lock
from ..widgets.icons import app_icon as _icon


PREVIEW_FILE_NAME = ".htkgraph_preview.png"

_THUMB_W = 200
_THUMB_H = 120


class _ProjectCard(QW.QFrame):
    clicked = Signal(str)

    def __init__(
        self,
        path: str,
        *,
        active: bool = False,
        parent: QW.QWidget | None = None,
    ):
        super().__init__(parent)

        CARD_W = 220
        CARD_H = 200

        self._path = path
        self._active = active

        self.setFixedSize(CARD_W, CARD_H)
        self.setCursor(Qt.PointingHandCursor)

        if active:
            self.setStyleSheet(f"""
                _ProjectCard {{
                    background: {_T.BG_PANEL};
                    border: 2px solid {_T.ACCENT};
                    border-radius: 8px;
                }}
                _ProjectCard:hover {{
                    border: 2px solid {_T.ACCENT_HOVER};
                    background: {_T.BG_HOVER};
                }}
            """)
        else:
            self.setStyleSheet(f"""
                _ProjectCard {{
                    background: {_T.BG_PANEL};
                    border: 1px solid {_T.BORDER_SOFT};
                    border-radius: 8px;
                }}
                _ProjectCard:hover {{
                    border: 1px solid {_T.ACCENT};
                    background: {_T.BG_HOVER};
                }}
            """)

        layout = QW.QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self._thumb = QW.QLabel()
        self._thumb.setFixedSize(_THUMB_W, _THUMB_H)
        self._thumb.setAlignment(Qt.AlignCenter)
        self._thumb.setStyleSheet(
            f"background: {_T.BG_CANVAS}; border: 1px solid {_T.BORDER_SOFT}; border-radius: 4px;"
        )
        self._load_thumbnail()
        layout.addWidget(self._thumb, 0, Qt.AlignHCenter)

        name = Path(path).name or path

        name_font = QG.QFont()
        name_font.setBold(True)

        name_label = QW.QLabel(name)
        name_label.setFont(name_font)

        if active:
            name_label.setStyleSheet(
                f"color: {_T.ACCENT_HOVER}; background: transparent;"
            )

        else:
            name_label.setStyleSheet(
                f"color: {_T.FG_PRIMARY}; background: transparent;"
            )

        fm = QG.QFontMetrics(name_font)
        name_label.setText(fm.elidedText(name, Qt.ElideMiddle, _THUMB_W))
        layout.addWidget(name_label)

        if active:
            badge = QW.QLabel("● open in another instance")
            badge.setStyleSheet(
                f"color: {_T.ACCENT_HOVER}; background: transparent; font-size: 8pt;"
            )
            layout.addWidget(badge)

        path_label = QW.QLabel(path)
        path_label.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; background: transparent; font-size: 9pt;"
        )
        path_label.setTextInteractionFlags(Qt.NoTextInteraction)

        pfm = QG.QFontMetrics(path_label.font())
        path_label.setText(pfm.elidedText(path, Qt.ElideMiddle, _THUMB_W))
        path_label.setToolTip(path)
        layout.addWidget(path_label)

        layout.addStretch(1)

    def path(self) -> str:
        return self._path

    def _load_thumbnail(self) -> None:
        preview = Path(self._path) / PREVIEW_FILE_NAME

        pm: QG.QPixmap | None = None
        if preview.is_file():
            loaded = QG.QPixmap(str(preview))
            if not loaded.isNull():
                pm = loaded.scaled(
                    _THUMB_W,
                    _THUMB_H,
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )

        if pm is None:
            pm = self._make_placeholder()

        self._thumb.setPixmap(pm)

    def _make_placeholder(self) -> QG.QPixmap:
        pm = QG.QPixmap(_THUMB_W, _THUMB_H)
        pm.fill(QG.QColor(_T.BG_CANVAS))

        p = QG.QPainter(pm)
        try:
            p.setRenderHint(QG.QPainter.Antialiasing, True)

            # subtle dotted backdrop hinting at the canvas grid
            p.setPen(QG.QPen(QG.QColor(_T.BG_HOVER), 1))
            for x in range(8, _THUMB_W, 16):
                for y in range(8, _THUMB_H, 16):
                    p.drawPoint(x, y)

            initial = (Path(self._path).name or "?")[:1].upper()

            font = QG.QFont()
            font.setPointSize(48)
            font.setBold(True)

            p.setFont(font)
            p.setPen(QG.QPen(QG.QColor(_T.FG_MUTED)))
            p.drawText(pm.rect(), Qt.AlignCenter, initial)
        finally:
            p.end()

        return pm

    def mousePressEvent(self, event: QG.QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self._path)
            event.accept()
            return

        super().mousePressEvent(event)


class WelcomeDialog(QW.QDialog):
    ACTION_NEW    = "new"
    ACTION_OPEN   = "open"
    ACTION_RECENT = "recent"
    ACTION_IMPORT = "import"

    def __init__(self, recent_projects: list[str], parent: QW.QWidget | None = None):
        super().__init__(parent)

        GRID_COLUMNS = 3

        self.setWindowTitle("HTK Graph")
        self.setWindowIcon(_icon("dependencies"))
        self.setModal(True)
        self.resize(820, 580)

        self._chosen_path: Path | None = None
        self._chosen_action: str | None = None

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(14)

        # ---- title ----

        title = QW.QLabel("HTK Graph")

        title_font = QG.QFont()
        title_font.setPointSize(20)
        title_font.setBold(True)

        title.setFont(title_font)
        title.setStyleSheet(f"color: {_T.FG_PRIMARY};")
        outer.addWidget(title)

        subtitle = QW.QLabel("Pick a recent project, browse for one, or create something new.")
        subtitle.setStyleSheet(f"color: {_T.FG_SECONDARY};")
        outer.addWidget(subtitle)

        # ---- action row ----

        actions = QW.QHBoxLayout()
        actions.setSpacing(8)

        b_new = QW.QPushButton(_icon("new_project"), "  New project...")
        b_new.setIconSize(QSize(20, 20))
        b_new.setMinimumHeight(36)
        b_new.clicked.connect(self._on_new_clicked)
        actions.addWidget(b_new)

        b_open = QW.QPushButton(_icon("open_project"), "  Open project from disk...")
        b_open.setIconSize(QSize(20, 20))
        b_open.setMinimumHeight(36)
        b_open.clicked.connect(self._on_open_disk_clicked)
        actions.addWidget(b_open)

        b_import = QW.QPushButton(_icon("incoming"), "  Import project...")
        b_import.setIconSize(QSize(20, 20))
        b_import.setMinimumHeight(36)
        b_import.clicked.connect(self._on_import_clicked)
        actions.addWidget(b_import)

        actions.addStretch(1)

        b_quit = QW.QPushButton("Quit")
        b_quit.setMinimumHeight(36)
        b_quit.clicked.connect(self.reject)
        _T.style_cancel_button(b_quit)
        actions.addWidget(b_quit)

        outer.addLayout(actions)

        # ---- recent projects ----

        recent_header = QW.QLabel("Recent projects")

        rh_font = QG.QFont()
        rh_font.setBold(True)

        recent_header.setFont(rh_font)
        recent_header.setStyleSheet(f"color: {_T.FG_PRIMARY};")
        outer.addWidget(recent_header)

        if not recent_projects:
            empty = QW.QLabel("(no recent projects yet - open one above)")
            empty.setStyleSheet(f"color: {_T.FG_MUTED};")
            empty.setAlignment(Qt.AlignCenter)
            empty.setMinimumHeight(120)
            outer.addWidget(empty, 1)
            return

        scroll = QW.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QW.QFrame.NoFrame)
        scroll.setStyleSheet("background: transparent;")

        grid_host = QW.QWidget()
        grid_host.setStyleSheet("background: transparent;")

        grid = QW.QGridLayout(grid_host)
        grid.setContentsMargins(2, 2, 2, 2)
        grid.setSpacing(12)
        grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)

        for i, p in enumerate(recent_projects):
            state = project_lock.read_lock(Path(p))
            card = _ProjectCard(
                p,
                active=state.is_active,
                parent=grid_host,
            )
            card.clicked.connect(self._on_card_clicked)
            row, col = divmod(i, GRID_COLUMNS)
            grid.addWidget(card, row, col)

        grid.setColumnStretch(GRID_COLUMNS, 1)
        scroll.setWidget(grid_host)
        outer.addWidget(scroll, 1)

    # ---- selection ----

    def selected_path(self) -> Path | None:
        return self._chosen_path

    def chosen_action(self) -> str | None:
        return self._chosen_action

    # ---- handlers ----

    def _on_card_clicked(self, path: str) -> None:
        if not path:
            return

        self._commit(Path(path), self.ACTION_RECENT)

    def _on_open_disk_clicked(self) -> None:
        d = QW.QFileDialog.getExistingDirectory(self, "Choose project folder")

        if not d:
            return

        self._commit(Path(d), self.ACTION_OPEN)

    def _on_new_clicked(self) -> None:
        d = QW.QFileDialog.getExistingDirectory(self, "Choose empty project folder")

        if not d:
            return

        path = Path(d)
        if any(path.iterdir()):
            confirmed = QW.QMessageBox.question(
                self,
                "Folder not empty",
                "This folder is not empty. Use it as a project anyway?\n\n"
                "(A project.json will be created here; existing files are left alone.)",
            )
            if confirmed != QW.QMessageBox.Yes:
                return

        self._commit(path, self.ACTION_NEW)

    def _on_import_clicked(self) -> None:
        self._commit(None, self.ACTION_IMPORT)

    def _commit(self, path: Path | None, action: str) -> None:
        self._chosen_path = path
        self._chosen_action = action
        self.accept()
