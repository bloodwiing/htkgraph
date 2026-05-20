from __future__ import annotations

import os

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal, QPointF

from .. import theme as _T
from ..widgets.icons import app_icon as _icon


PASTELS = [
    # warm half (reds / oranges / yellows)
    "#e85d4d", "#f08a3c", "#f3b13a", "#e3c542", "#cdd148",
    # greens
    "#9ec84a", "#5fb84a", "#4ab373", "#3fb09b", "#3fa9c7",
    # cool half (blues / purples)
    "#4a8fd0", "#5a72d6", "#7c5fcf", "#9b54c7", "#c651b8",
    # pinks / magentas + accents
    "#dc4f8f", "#d05670", "#b85a9c", "#c08a4e", "#8f9aa3",
]


class _SwatchButton(QW.QPushButton):
    def __init__(self, color: str, parent: QW.QWidget | None = None):
        super().__init__(parent)

        MIN_SIZE = 26
        HEIGHT = 32

        self._color = color

        self.setCheckable(True)
        self.setMinimumWidth(MIN_SIZE)
        self.setFixedHeight(HEIGHT)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(color)
        self.setStyleSheet("border: 0; padding: 0; background: transparent;")

    def color(self) -> str:
        return self._color

    def paintEvent(self, _e):
        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        rect = self.rect().adjusted(2, 2, -2, -2)
        p.setBrush(QG.QBrush(QG.QColor(self._color)))

        if self.isChecked():
            p.setPen(QG.QPen(QG.QColor(_T.SEL_RING), 2.0))
        elif self.underMouse():
            p.setPen(QG.QPen(QG.QColor(_T.ACCENT_HOVER), 1.4))
        else:
            p.setPen(QG.QPen(QG.QColor(_T.BORDER), 1.0))

        p.drawRoundedRect(rect, 6, 6)


class _GradientSlider(QW.QWidget):
    """
    horizontal H/S/V channel strip the user clicks or drags to pick a value.
    emits valueChanged(int) on press and move, the value is in the channel's native range
    """

    valueChanged = Signal(int)

    HEIGHT = 32

    def __init__(self, channel: str, maximum: int, parent: QW.QWidget | None = None):
        super().__init__(parent)

        # 'h', 's', or 'v', drives both the gradient drawn and how anchor HSV feeds into S/V sweeps
        self._channel = channel
        self._max = maximum
        self._value = 0

        # anchor HSV so an S bar can show the sweep for the *current* H/V, not a generic one
        self._anchor_h = 0
        self._anchor_s = 255
        self._anchor_v = 255

        self.setMinimumHeight(self.HEIGHT)
        self.setMaximumHeight(self.HEIGHT)
        self.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)

    def set_value(self, v: int) -> None:
        v = max(0, min(int(v), self._max))

        if v == self._value:
            return

        self._value = v
        self.update()

    def value(self) -> int:
        return self._value

    def maximum(self) -> int:
        return self._max

    def set_anchor(self, h: int, s: int, v: int) -> None:
        if (h, s, v) == (self._anchor_h, self._anchor_s, self._anchor_v):
            return

        self._anchor_h = h
        self._anchor_s = s
        self._anchor_v = v
        self.update()

    # ---- painting ----

    def paintEvent(self, _e):
        p = QG.QPainter(self)
        p.setRenderHint(QG.QPainter.Antialiasing, True)

        rect = self.rect().adjusted(1, 3, -1, -3)
        grad = QG.QLinearGradient(rect.topLeft(), rect.topRight())

        if self._channel == "h":
            steps = 12
            for i in range(steps + 1):
                t = i / steps
                grad.setColorAt(t, QG.QColor.fromHsv(int(t * 359), 255, 255))
        elif self._channel == "s":
            grad.setColorAt(0.0, QG.QColor.fromHsv(
                max(0, self._anchor_h), 0, max(60, self._anchor_v)
            ))
            grad.setColorAt(1.0, QG.QColor.fromHsv(
                max(0, self._anchor_h), 255, max(60, self._anchor_v)
            ))
        else:
            grad.setColorAt(0.0, QG.QColor.fromHsv(
                max(0, self._anchor_h), self._anchor_s, 0
            ))
            grad.setColorAt(1.0, QG.QColor.fromHsv(
                max(0, self._anchor_h), self._anchor_s, 255
            ))

        p.setBrush(QG.QBrush(grad))
        p.setPen(QG.QPen(QG.QColor(_T.BORDER), 1.0))
        p.drawRoundedRect(rect, 4, 4)

        # value marker - vertical line with a dark outline for contrast
        if self._max > 0:
            t = self._value / self._max
        else:
            t = 0.0
        x = rect.left() + t * rect.width()

        p.setPen(QG.QPen(QG.QColor(0, 0, 0, 180), 2.4))
        p.drawLine(QPointF(x, rect.top() + 1), QPointF(x, rect.bottom() - 1))

        p.setPen(QG.QPen(QG.QColor("white"), 1.4))
        p.drawLine(QPointF(x, rect.top() + 1), QPointF(x, rect.bottom() - 1))

    # ---- input ----

    def _value_at_x(self, x: float) -> int:
        rect = self.rect().adjusted(1, 3, -1, -3)

        if rect.width() <= 0:
            return 0

        t = (x - rect.left()) / rect.width()
        t = max(0.0, min(1.0, t))

        return int(round(t * self._max))

    def mousePressEvent(self, event: QG.QMouseEvent):
        if event.button() == Qt.LeftButton:
            v = self._value_at_x(event.position().x())
            self.set_value(v)
            self.valueChanged.emit(v)
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QG.QMouseEvent):
        if event.buttons() & Qt.LeftButton:
            v = self._value_at_x(event.position().x())
            self.set_value(v)
            self.valueChanged.emit(v)
            event.accept()
            return

        super().mouseMoveEvent(event)


class ColorPickerDialog(QW.QDialog):
    color_changed = Signal(QG.QColor)

    def __init__(self, initial: QG.QColor, parent: QW.QWidget | None = None, title: str = "Pick a color"):
        super().__init__(parent)

        self.setWindowTitle(title)
        self.setWindowIcon(_icon("comment"))
        self.setMinimumWidth(460)
        self.setSizeGripEnabled(False)

        self._color = QG.QColor(initial) if initial.isValid() else QG.QColor("#5b7d3a")
        self._chosen: QG.QColor | None = None

        outer = QW.QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        # ---- live preview ----

        self._preview = QW.QFrame()
        self._preview.setFixedHeight(48)
        self._preview.setFrameShape(QW.QFrame.NoFrame)
        self._preview.setSizePolicy(QW.QSizePolicy.Expanding, QW.QSizePolicy.Fixed)
        self._preview.setStyleSheet(
            f"background: {self._color.name()}; "
            f"border: 1px solid {_T.BORDER}; border-radius: 8px;"
        )
        outer.addWidget(self._preview)

        # ---- curated palette ----

        outer.addWidget(QW.QLabel("Palette"))

        grid = QW.QGridLayout()
        grid.setSpacing(6)
        grid.setContentsMargins(0, 0, 0, 0)

        self._swatches: list[_SwatchButton] = []
        per_row = 10

        for i, hex_str in enumerate(PASTELS):
            btn = _SwatchButton(hex_str)
            btn.clicked.connect(lambda _c=False, h=hex_str: self._on_swatch(h))
            grid.addWidget(btn, i // per_row, i % per_row)
            self._swatches.append(btn)

        for c in range(per_row):
            grid.setColumnStretch(c, 1)

        outer.addLayout(grid)

        # ---- custom HSV ----

        outer.addWidget(QW.QLabel("Custom"))

        custom_layout = QW.QVBoxLayout()
        custom_layout.setSpacing(8)
        custom_layout.setContentsMargins(0, 0, 0, 0)

        # baked SVG arrows - the CSS border-triangle trick fails inside QSpinBox::up-arrow on most Qt builds
        _RES = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "resources",
        ).replace("\\", "/")
        arrow_up = f"{_RES}/arrow_up.svg"
        arrow_dn = f"{_RES}/arrow_down.svg"

        spin_qss = f"""
            QSpinBox {{
                background: {_T.BG_INPUT};
                border: 1px solid {_T.BORDER_SOFT};
                border-radius: 4px;
                padding: 2px 22px 2px 6px;
                color: {_T.FG_PRIMARY};
            }}
            QSpinBox::up-button {{
                subcontrol-origin: border; subcontrol-position: top right;
                width: 18px; border-left: 1px solid {_T.BORDER_SOFT};
                border-bottom: 1px solid {_T.BORDER_SOFT};
                border-top-right-radius: 4px;
                background: {_T.BG_PANEL};
            }}
            QSpinBox::up-button:hover {{ background: {_T.BG_HOVER}; }}
            QSpinBox::up-arrow {{ image: url({arrow_up}); width: 8px; height: 8px; }}
            QSpinBox::down-button {{
                subcontrol-origin: border; subcontrol-position: bottom right;
                width: 18px; border-left: 1px solid {_T.BORDER_SOFT};
                border-bottom-right-radius: 4px;
                background: {_T.BG_PANEL};
            }}
            QSpinBox::down-button:hover {{ background: {_T.BG_HOVER}; }}
            QSpinBox::down-arrow {{ image: url({arrow_dn}); width: 8px; height: 8px; }}
        """

        def make_row(channel: str, label: str, maximum: int):
            row = QW.QHBoxLayout()
            row.setSpacing(8)

            lbl = QW.QLabel(label)
            lbl.setFixedWidth(22)
            lbl.setStyleSheet(
                f"font-weight: 700; color: {_T.FG_PRIMARY}; "
                f"background: transparent; border: 0;"
            )
            lbl.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
            row.addWidget(lbl)

            bar = _GradientSlider(channel, maximum)
            bar.valueChanged.connect(self._on_hsv_changed)
            row.addWidget(bar, 1)

            spin = QW.QSpinBox()
            spin.setRange(0, maximum)
            spin.setFixedWidth(80)
            spin.setFixedHeight(_GradientSlider.HEIGHT)
            spin.setStyleSheet(spin_qss)
            spin.valueChanged.connect(self._on_hsv_spin_changed)
            row.addWidget(spin)

            custom_layout.addLayout(row)
            return bar, spin

        self._h_bar, self._h_spin = make_row("h", "H", 359)
        self._s_bar, self._s_spin = make_row("s", "S", 255)
        self._v_bar, self._v_spin = make_row("v", "V", 255)

        # ---- hex input ----

        hex_row = QW.QHBoxLayout()
        hex_row.setSpacing(8)

        hl = QW.QLabel("Hex")
        hl.setFixedWidth(40)
        hl.setStyleSheet(
            f"font-weight: 700; color: {_T.FG_PRIMARY}; "
            f"background: transparent; border: 0;"
        )
        hl.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        hex_row.addWidget(hl)

        self._hex_edit = QW.QLineEdit()
        self._hex_edit.setPlaceholderText("#aabbcc")
        self._hex_edit.setMaxLength(9)
        self._hex_edit.textEdited.connect(self._on_hex_edited)
        hex_row.addWidget(self._hex_edit, 1)
        custom_layout.addLayout(hex_row)

        outer.addLayout(custom_layout)

        # ---- ok/cancel ----

        btns = QW.QHBoxLayout()
        btns.addStretch()

        b_cancel = QW.QPushButton("Cancel")
        b_cancel.clicked.connect(self.reject)
        _T.style_cancel_button(b_cancel)
        btns.addWidget(b_cancel)

        b_ok = QW.QPushButton("OK")
        b_ok.setDefault(True)
        b_ok.clicked.connect(self._on_ok)
        btns.addWidget(b_ok)
        outer.addLayout(btns)

        # lock vertical, horizontal resize is encouraged
        self.adjustSize()
        self.setFixedHeight(self.sizeHint().height())

        self._sync_from_color(self._color, source="init")

    # ---- value flow ----

    def _on_swatch(self, hex_str: str) -> None:
        c = QG.QColor(hex_str)
        self._sync_from_color(c, source="swatch")

    def _on_hsv_changed(self, _v: int = 0) -> None:
        if getattr(self, "_syncing", False):
            return

        c = QG.QColor.fromHsv(
            self._h_bar.value(),
            self._s_bar.value(),
            self._v_bar.value(),
        )
        self._sync_from_color(c, source="hsv")

    def _on_hsv_spin_changed(self, _v: int = 0) -> None:
        if getattr(self, "_syncing", False):
            return

        self._h_bar.set_value(self._h_spin.value())
        self._s_bar.set_value(self._s_spin.value())
        self._v_bar.set_value(self._v_spin.value())

        c = QG.QColor.fromHsv(
            self._h_bar.value(),
            self._s_bar.value(),
            self._v_bar.value(),
        )
        self._sync_from_color(c, source="hsv")

    def _on_hex_edited(self, text: str) -> None:
        if getattr(self, "_syncing", False):
            return

        t = text.strip()
        if not t.startswith("#"):
            t = "#" + t

        c = QG.QColor(t)
        if c.isValid():
            self._sync_from_color(c, source="hex")

    def _sync_from_color(self, c: QG.QColor, source: str) -> None:
        if not c.isValid():
            return

        self._color = c
        self._syncing = True

        try:
            h, s, v, _ = c.getHsv()

            # H = -1 for achromatic, coerce to 0 so the slider shows a real value
            if h < 0:
                h = 0

            if source != "hsv":
                self._h_bar.set_value(int(h))
                self._s_bar.set_value(int(s))
                self._v_bar.set_value(int(v))

            self._h_spin.setValue(int(h))
            self._s_spin.setValue(int(s))
            self._v_spin.setValue(int(v))

            self._s_bar.set_anchor(int(h), int(s), int(v))
            self._v_bar.set_anchor(int(h), int(s), int(v))

            if source != "hex":
                self._hex_edit.setText(c.name())

            self._preview.setStyleSheet(
                f"background: {c.name()}; "
                f"border: 1px solid {_T.BORDER}; border-radius: 8px;"
            )

            for sw in self._swatches:
                sw.setChecked(QG.QColor(sw.color()).name() == c.name())
        finally:
            self._syncing = False

        self.color_changed.emit(c)

    # ---- close ----

    def _on_ok(self) -> None:
        self._chosen = QG.QColor(self._color)
        self.accept()

    def selected_color(self) -> QG.QColor | None:
        return self._chosen

    @classmethod
    def get_color(
        cls,
        initial: QG.QColor,
        parent: QW.QWidget | None = None,
        title: str = "Pick a color",
    ) -> QG.QColor:
        """
        mirrors QColorDialog.getColor, returns an invalid QColor when the user cancels
        """
        dlg = cls(initial, parent, title=title)

        if dlg.exec() == cls.Accepted and dlg.selected_color() is not None:
            return dlg.selected_color()

        return QG.QColor()
