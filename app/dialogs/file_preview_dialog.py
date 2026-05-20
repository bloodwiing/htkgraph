from __future__ import annotations

import fnmatch
import os
import shlex
import shutil
import subprocess
from pathlib import Path

from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QFont, QDesktopServices, QPixmap

from .. import theme as _T
from ..core.model import Project
from ..core.utils import format_size as _format_size
from ..widgets.icons import app_icon as _icon
from ..widgets.code_editor import CompletingCodeEdit


_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"}

# extensions that force the external-editor fallback even when small (binary that text-renders as noise)
_ALWAYS_BINARY_EXTS = {
    ".zip", ".gz", ".tar", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib",
    ".pdf", ".docx", ".xlsx", ".pptx",
    ".mp3", ".mp4", ".wav", ".flac", ".ogg",
    ".bin", ".obj", ".pyc",
}


def _looks_binary(sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return True

    text_chars = bytes(range(0x20, 0x7f)) + b"\n\r\t\b\f"
    non_text = sum(1 for b in sample if b not in text_chars)

    return non_text / len(sample) > 0.30


def open_in_external_editor(path: Path, editor: str = "") -> str | None:
    """
    spawns the external editor on path, returns an error string or None on success.
    editor can be empty (OS default), a bare command (resolved via PATH), or a full command-line
    """
    spath = str(path.resolve())

    if not editor.strip():
        try:
            ok = QDesktopServices.openUrl(QUrl.fromLocalFile(spath))
            return None if ok else "OS could not open the file."
        except Exception as e:
            return str(e)

    try:
        parts = shlex.split(editor, posix=(os.name != "nt"))
    except ValueError as e:
        return f"Bad editor command: {e}"

    if not parts:
        return "Editor command is empty."

    exe = parts[0]
    if not Path(exe).exists():
        resolved = shutil.which(exe)
        if resolved:
            parts[0] = resolved

    try:
        subprocess.Popen(parts + [spath])
        return None
    except OSError as e:
        return str(e)


def _file_matches_editor_allowed_id(path: Path, project: Project | None) -> bool:
    if project is None:
        return False

    name = path.name

    for rule in getattr(project, "file_ids", {}).values():
        if not bool(getattr(rule, "editor_allowed", False)):
            continue
        pat = (getattr(rule, "pattern", "") or "").strip()
        if pat and fnmatch.fnmatch(name, pat):
            return True

    return False


class FilePreviewDialog(QW.QDialog):
    def __init__(
        self,
        path: Path,
        external_editor: str = "",
        parent: QW.QWidget | None = None,
        project: Project | None = None,
    ):
        super().__init__(parent)

        self.path = path
        self.external_editor = external_editor
        self.project = project

        # save-back plumbing for the editable code view, populated by _build_code_view
        self._code_widget: CompletingCodeEdit | None = None
        self._code_encoding: str = "utf-8"
        self._code_dirty: bool = False

        self.setWindowTitle(f"Preview - {path.name}")
        self.setWindowIcon(_icon("editor"))
        self.resize(720, 540)

        v = QW.QVBoxLayout(self)

        try:
            size = path.stat().st_size
        except OSError:
            size = 0

        info = QW.QLabel(
            f"<b>{path.name}</b>"
            f" <span style='color:#94a3b8;'>({_format_size(size)})</span>"
        )
        info.setTextFormat(Qt.RichText)
        v.addWidget(info)

        path_lbl = QW.QLabel(str(path))
        path_lbl.setStyleSheet("color: #6f6a64; font-size: 11px;")
        path_lbl.setWordWrap(True)
        v.addWidget(path_lbl)

        ext = path.suffix.lower()

        body_widget: QW.QWidget
        if ext in _IMAGE_EXTS and ext != ".svg":
            body_widget = self._build_image_view(path)
        elif ext == ".svg":
            body_widget = self._build_image_view(path) or self._build_text_view(path)
        elif _file_matches_editor_allowed_id(path, self.project):
            body_widget = self._build_code_view(path) or self._build_text_view(path)
            if self._code_widget is not None:
                self.setWindowTitle(f"Editor - {path.name}")
        else:
            body_widget = self._build_text_view(path)

        v.addWidget(body_widget, 1)

        # ---- bottom row ----

        bot = QW.QHBoxLayout()

        b_ext = QW.QPushButton("Open in external editor")
        b_ext.clicked.connect(self._open_external)

        if self._code_widget is not None:
            bot.addWidget(b_ext)
            bot.addStretch(1)

            self._b_save_close = QW.QPushButton("Save && close")
            self._b_save_close.setDefault(True)
            self._b_save_close.clicked.connect(self._on_save_and_close)
            bot.addWidget(self._b_save_close)

            b_cancel = QW.QPushButton("Cancel")
            b_cancel.clicked.connect(self._on_close_discard)
            _T.style_cancel_button(b_cancel)
            bot.addWidget(b_cancel)
        else:
            bot.addStretch()
            bot.addWidget(b_ext)

            b_close = QW.QPushButton("Close")
            b_close.setDefault(True)
            b_close.clicked.connect(self.accept)
            bot.addWidget(b_close)

        v.addLayout(bot)

    def _build_image_view(self, path: Path) -> QW.QWidget | None:
        pm = QPixmap(str(path))

        if pm.isNull():
            return None

        scroll = QW.QScrollArea()
        scroll.setWidgetResizable(True)

        lbl = QW.QLabel()
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setPixmap(pm)

        scroll.setWidget(lbl)
        return scroll

    def _build_code_view(self, path: Path) -> QW.QWidget | None:
        """
        editable view for files matching an editor_allowed File ID rule.
        returns None on binary content or read failure so the caller falls back to plain text
        """
        edit = CompletingCodeEdit()
        edit.setReadOnly(False)

        # strip every "smart editor" behaviour - file format is unknown, syntax/popups would be noise
        edit.set_known_ids([])
        edit.set_path_provider(None)

        # detach the shell highlighter so block formatting stays empty
        h = getattr(edit, "_highlighter", None)
        if h is not None:
            h.setDocument(None)
            edit._highlighter = None

        f = QFont()
        f.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        f.setPointSize(9)
        edit.setFont(f)
        edit.set_show_line_numbers(True)
        edit.set_word_wrap(False)

        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as e:
            edit.setPlainText(f"<could not read file: {e}>")
            edit.setReadOnly(True)
            return edit

        sample = raw[:4096]
        if _looks_binary(sample):
            # code view is for text artefacts - drop back so the plain-text widget renders the hex dump
            return None

        text: str | None = None
        chosen_enc = "utf-8"
        for enc in ("utf-8", "utf-8-sig", "utf-16", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                chosen_enc = enc
                break
            except UnicodeDecodeError:
                continue

        if text is None:
            text = raw.decode("latin-1", errors="replace")
            chosen_enc = "latin-1"

        try:
            edit.set_body_text(text)
        except Exception:
            edit.setPlainText(text)

        # utf-8-sig strips the BOM during read - pin the writer to plain utf-8 so save doesn't re-add one
        if chosen_enc == "utf-8-sig":
            self._code_encoding = "utf-8-sig"
        else:
            self._code_encoding = chosen_enc

        self._code_widget = edit
        edit.textChanged.connect(self._on_code_text_changed)

        return edit

    def _build_text_view(self, path: Path) -> QW.QWidget:
        edit = QW.QPlainTextEdit()
        edit.setReadOnly(True)

        f = QFont()
        f.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        f.setPointSize(9)
        edit.setFont(f)

        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as e:
            edit.setPlainText(f"<could not read file: {e}>")
            return edit

        sample = raw[:4096]
        if _looks_binary(sample):
            # hex-dump the first 8 KB so the user gets something useful even on binaries
            edit.setPlainText(self._hex_dump(raw[:8192]))
            if len(raw) > 8192:
                edit.appendPlainText(f"\n<truncated, {_format_size(len(raw) - 8192)} more>")
            return edit

        text: str | None = None
        for enc in ("utf-8", "utf-8-sig", "utf-16", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue

        if text is None:
            text = raw.decode("latin-1", errors="replace")

        edit.setPlainText(text)
        return edit

    @staticmethod
    def _hex_dump(buf: bytes) -> str:
        lines: list[str] = []

        for i in range(0, len(buf), 16):
            chunk = buf[i:i + 16]
            hex_part = " ".join(f"{b:02x}" for b in chunk)
            ascii_part = "".join(
                chr(b) if 0x20 <= b < 0x7f else "." for b in chunk
            )
            lines.append(f"{i:08x}  {hex_part:<48}  {ascii_part}")

        return "\n".join(lines)

    def _open_external(self) -> None:
        # flush any in-flight edit so the external editor doesn't open a stale snapshot
        if self._code_dirty:
            self._flush_code_save()

        err = open_in_external_editor(self.path, self.external_editor)
        if err:
            QW.QMessageBox.warning(self, "Could not open", err)

    # ---- in-app editing ----

    def _on_code_text_changed(self) -> None:
        if self._code_widget is None:
            return

        self._code_dirty = True

    def _flush_code_save(self) -> None:
        if self._code_widget is None or not self._code_dirty:
            return

        try:
            text = self._code_widget.toPlainText()
            self.path.write_text(text, encoding=self._code_encoding)
            self._code_dirty = False
        except (OSError, UnicodeEncodeError) as e:
            # leave the dirty flag on - a later flush may succeed once the user fixes the underlying issue
            try:
                parent = self.parent()
                sb = getattr(parent, "statusBar", None)
                if callable(sb):
                    sb().showMessage(f"Could not save '{self.path.name}': {e}", 6000)
            except Exception:
                pass

    def _on_save_and_close(self) -> None:
        self._flush_code_save()
        super().accept()

    def _on_close_discard(self) -> None:
        # writable mode: plain Close discards pending edits
        self._code_dirty = False
        super().reject()

    def closeEvent(self, event: QG.QCloseEvent) -> None:
        # window-frame close ([x]) and Escape - same discard rule as the explicit Close button
        if self._code_widget is not None:
            self._code_dirty = False
        super().closeEvent(event)

    def reject(self) -> None:
        if self._code_widget is not None:
            self._code_dirty = False
        super().reject()


def open_or_prompt(path: Path, project: Project, parent: QW.QWidget | None = None) -> None:
    """
    inspector double-click handler, previews inline when small enough or prompts external otherwise
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        QW.QMessageBox.warning(parent, "Cannot open", f"{path.name}: {e}")
        return

    limit = max(0, int(getattr(project, "preview_size_limit", 256 * 1024)))
    editor = getattr(project, "external_editor", "") or ""
    ext = path.suffix.lower()

    too_big = limit > 0 and size > limit
    binary_block = ext in _ALWAYS_BINARY_EXTS

    if too_big or binary_block:
        msg = (
            f"{path.name} is {_format_size(size)}"
            f" (preview limit is {_format_size(limit)})."
            if too_big else
            f"{path.name} is a binary format."
        )
        msg += "\n\nOpen in the external editor?"
        if editor:
            msg += f"\n\nEditor: {editor}"
        else:
            msg += "\n\nNo editor configured - the OS default will be used."

        title = "File too large to preview" if too_big else "Binary file"
        if QW.QMessageBox.question(parent, title, msg) != QW.QMessageBox.Yes:
            return

        err = open_in_external_editor(path, editor)
        if err:
            QW.QMessageBox.warning(parent, "Could not open", err)
        return

    dlg = FilePreviewDialog(
        path,
        external_editor=editor,
        parent=parent,
        project=project,
    )
    dlg.exec()
