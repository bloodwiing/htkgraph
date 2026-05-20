from __future__ import annotations

from typing import Callable, TYPE_CHECKING

from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, Signal, QStringListModel, QRect, QSize

from .shell_highlighter import ShellHighlighter, CmdHighlighter, CMD_KEYWORDS
from .. import theme as _T
from ..core.model import Interpreter

if TYPE_CHECKING:
    from ..core.model import Project, Node


HTK_COMMANDS = [
    "HCompV", "HCopy", "HDMan", "HERest", "HHEd", "HInit", "HLEd", "HLRescore",
    "HLStats", "HParse", "HRest", "HResults", "HSGen", "HSLab", "HSmooth",
    "HVite", "HBuild", "HQuant",
]

UNIX_COMMANDS = [
    "time", "echo", "cat", "cp", "mv", "rm", "mkdir", "ls", "cd", "pwd",
    "grep", "sed", "awk", "head", "tail", "sort", "uniq", "wc", "tee",
    "set", "export", "test", "if", "then", "else", "fi", "for", "do",
    "done", "while", "exit", "true", "false", "command",
]

COMMON_FLAGS = [
    "-A", "-B", "-C", "-D", "-H", "-I", "-M", "-S", "-T", "-V",
    "-c", "-i", "-l", "-m", "-n", "-o", "-p", "-r", "-s", "-t", "-w",
    "--help", "--version",
]

# cmd.exe-style slash flags
CMD_FLAGS = [
    "/A", "/B", "/C", "/D", "/E:ON", "/F", "/I", "/K", "/L", "/N", "/Q",
    "/R", "/S", "/T", "/U", "/V:ON", "/V:OFF", "/X", "/Y", "/?",
]

# directory placeholders that support {DIR/relative/path} autocompletion
DIR_PLACEHOLDERS = ("NODE_DIR", "PROJECT_DIR", "SHARED_DIR")


# (prefix_id, partial) -> POSIX-relative paths under that dir, or None to skip
PathProvider = Callable[[str, str], "list[str] | None"]


def make_dir_path_provider(
    project: Project,
    node: Node | None = None,
    *,
    max_completions: int = 50,
) -> PathProvider:
    """
    builds a path-completion callback for CompletingCodeEdit.set_path_provider.
    NODE_DIR resolves only when node is supplied (build/test set dialogs pass None on purpose)
    """
    def provider(prefix_id: str, partial: str) -> list[str] | None:
        if prefix_id not in DIR_PLACEHOLDERS:
            return None

        if prefix_id == "PROJECT_DIR":
            base = project.root
        elif prefix_id == "SHARED_DIR":
            base = project.shared_dir()
        elif prefix_id == "NODE_DIR":
            if node is None:
                return None
            base = project.node_dir(node)
        else:
            return None

        if not base.exists() or not base.is_dir():
            return None

        glob_path = f"{partial}*"
        out: list[str] = []
        cap = max_completions + 1

        try:
            base_resolved = base.resolve()
            for p in base.glob(glob_path):
                if not p.is_file() and not p.is_dir():
                    continue
                if project.is_ignored(p.name):
                    continue
                try:
                    rel = p.resolve().relative_to(base_resolved)
                except ValueError:
                    continue
                out.append(rel.as_posix())
                if len(out) >= cap:
                    break
        except OSError:
            return None

        return out

    return provider


def all_commands() -> set[str]:
    return set(HTK_COMMANDS) | set(UNIX_COMMANDS)


class LineNumberArea(QW.QWidget):
    def __init__(self, editor: CompletingCodeEdit):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self._editor.line_number_area_width(), 0)

    def paintEvent(self, event: QG.QPaintEvent) -> None:
        self._editor._paint_line_numbers(event)


class CompletingCodeEdit(QW.QPlainTextEdit):
    def __init__(self, parent: QW.QWidget | None = None):
        super().__init__(parent)

        # ---- font + tab settings ----

        f = QG.QFont()
        f.setFamilies(["Cascadia Mono", "Consolas", "JetBrains Mono", "Courier New"])
        f.setStyleHint(QG.QFont.Monospace)
        f.setPointSize(10)
        self.setFont(f)

        # QSS font-family on QWidget overrides setFont(), force it via stylesheet
        self.setStyleSheet(
            "font-family: 'Cascadia Mono', Consolas, 'JetBrains Mono', 'Courier New';"
            "font-size: 10pt;"
        )

        self.setTabChangesFocus(False)
        self.setLineWrapMode(QW.QPlainTextEdit.NoWrap)

        fm = QG.QFontMetrics(f)
        self.setTabStopDistance(4 * fm.horizontalAdvance(" "))

        # ---- highlighter ----

        # interpreter controls which highlighter is active and which prefix Ctrl+/ inserts
        self._interpreter = Interpreter.WSL_BASH
        self._highlighter = ShellHighlighter(self.document(), all_commands())

        # ---- completer ----

        self._completer = QW.QCompleter([], self)
        self._completer.setWidget(self)
        self._completer.setCaseSensitivity(Qt.CaseSensitive)
        self._completer.setCompletionMode(QW.QCompleter.PopupCompletion)
        self._completer.activated.connect(self._insert_completion)

        popup: QW.QAbstractItemView = self._completer.popup()
        popup.setStyleSheet(
            f"background-color: {_T.BG_PANEL};"
            f"color: {_T.FG_PRIMARY};"
            f"border: 1px solid {_T.BORDER};"
            f"selection-background-color: {_T.ACCENT};"
            f"selection-color: white;"
            f"padding: 2px;"
        )

        # IMPORTANT: parent the models to the editor, NOT the completer.
        # QCompleter.setModel() auto-deletes any previous model parented to it.
        self._word_model = QStringListModel([], self)
        self._path_model = QStringListModel([], self)
        self._completer.setModel(self._word_model)

        self._known_ids: list[str] = []
        self._refresh_word_list()

        # path-completion provider (set by host dialog when project is known)
        self._path_provider: PathProvider | None = None

        # skip path autocomplete when the dir has more than this many entries
        self._max_path_completions: int = 500

        # document slice covered by the active path completion, -1 means no active path completion
        self._path_replace_start: int = -1
        self._path_replace_end: int = -1

        # ---- frozen prefix / suffix wrap ----

        # when set, the document carries <prefix>\n<body>\n<suffix>
        # body region is editable, frozen regions are rendered faded and guarded against edits
        self._prefix_text: str = ""
        self._suffix_text: str = ""

        # character offsets bounding the editable body region
        self._body_start: int = 0
        self._body_end: int = 0

        # cached frozen-band overlays consumed by _highlight_current_line
        self._frozen_overlay_sels: list[QW.QTextEdit.ExtraSelection] = []

        # textChanged updates these so guards work even after raw setPlainText / programmatic edits
        self.textChanged.connect(self._recompute_body_bounds)

        # ---- line-number gutter ----

        self._show_line_numbers: bool = True

        # read-only previews opt out so the band doesn't paint over their permanent overlays
        self._show_active_row: bool = True

        self._line_number_area = LineNumberArea(self)
        self.blockCountChanged.connect(self._update_line_number_width)
        self.updateRequest.connect(self._update_line_number_area)

        # frozen-region clamp runs BEFORE the active-row highlight so the latter sees post-clamp position
        self.cursorPositionChanged.connect(self._guard_cursor_in_body)
        self.selectionChanged.connect(self._guard_cursor_in_body)
        self.cursorPositionChanged.connect(self._highlight_current_line)

        # textChanged covers cases where typing reflows the active line without moving the cursor
        self.textChanged.connect(self._highlight_current_line)

        self._update_line_number_width(0)
        self._highlight_current_line()

    # ---- public API ----

    def set_known_ids(self, ids: list[str]) -> None:
        self._known_ids = list(ids)
        self._refresh_word_list()

    def set_path_provider(self, provider: PathProvider | None) -> None:
        self._path_provider = provider

    def set_max_path_completions(self, n: int) -> None:
        self._max_path_completions = max(0, int(n))

    # ---- frozen prefix / suffix ----

    def set_global_wrap(self, prefix: str, suffix: str) -> None:
        """
        wraps the document with faded uneditable prefix/suffix bands.
        callers must use body_text / set_body_text after enabling, raw toPlainText returns the full doc
        """
        # capture body BEFORE updating prefix/suffix, otherwise switching to no-wrap mid-flight
        # makes has_global_wrap() flip and body_text() returns prefix+body+suffix concatenated
        body = self.body_text()
        self._prefix_text = prefix or ""
        self._suffix_text = suffix or ""
        self._apply_global_wrap(body)

    def has_global_wrap(self) -> bool:
        return bool(self._prefix_text or self._suffix_text)

    def body_text(self) -> str:
        if not self.has_global_wrap():
            return self.toPlainText()

        full = self.toPlainText()
        # guard against pathological state (e.g. external edit truncated below the suffix start)
        s = max(0, min(self._body_start, len(full)))
        e = max(s, min(self._body_end, len(full)))
        return full[s:e]

    def set_body_text(self, body: str) -> None:
        if not self.has_global_wrap():
            self.setPlainText(body or "")
            return

        self._apply_global_wrap(body or "")

    def _apply_global_wrap(self, body: str) -> None:
        prefix = self._prefix_text
        suffix = self._suffix_text

        parts: list[str] = []
        prefix_len = 0
        if prefix:
            parts.append(prefix)
            # +1 for the separating newline
            prefix_len = len(prefix) + 1

        body_str = body or ""
        parts.append(body_str)

        suffix_str = suffix if suffix else ""
        if suffix_str:
            full = "\n".join(parts) + "\n" + suffix_str
        else:
            full = "\n".join(parts)

        # pre-compute body bounds so the textChanged signal handler sees consistent values
        self._body_start = prefix_len
        self._body_end = prefix_len + len(body_str)

        # preserve the outer caller's blocked-signals state.
        # blockSignals(False) unconditionally would clobber an outer blockSignals(True) and let
        # stray textChanged signals leak out mid-rebuild (which caused script-body cross-contamination
        # on node switches when _refresh_script_section blocked signals around wrap+body refresh)
        prev_blocked = self.signalsBlocked()
        self.blockSignals(True)
        try:
            self.setPlainText(full)
        finally:
            self.blockSignals(prev_blocked)

        # mark frozen vs body blocks so the highlighter and cursor guards can tell them apart cheaply
        self._mark_frozen_blocks()

        # re-highlight: setPlainText already ran the highlighter but every userState was zero at that point
        if self._highlighter is not None:
            self._highlighter.rehighlight()

        self._update_frozen_overlays()

    def _mark_frozen_blocks(self) -> None:
        if not self.has_global_wrap():
            doc = self.document()
            block = doc.firstBlock()
            while block.isValid():
                block.setUserState(0)
                block = block.next()
            return

        prefix_lines = self._prefix_text.count("\n") + 1 if self._prefix_text else 0
        body_text = self.body_text()
        body_lines = body_text.count("\n") + 1

        doc = self.document()
        block = doc.firstBlock()
        idx = 0

        while block.isValid():
            if idx < prefix_lines:
                block.setUserState(1)
            elif idx < prefix_lines + body_lines:
                block.setUserState(0)
            else:
                block.setUserState(1)
            block = block.next()
            idx += 1

    def _update_frozen_overlays(self) -> None:
        sels: list[QW.QTextEdit.ExtraSelection] = []

        if self.has_global_wrap():
            faded_fmt = QG.QTextCharFormat()
            faded_fmt.setForeground(QG.QColor(_T.FG_MUTED))
            faded_fmt.setFontItalic(True)
            # subtle background tint so the frozen band is visible even without the italic muted text
            faded_fmt.setBackground(QG.QColor(_T.BG_APP))

            full_len = len(self.toPlainText())

            if self._body_start > 0:
                sel = QW.QTextEdit.ExtraSelection()
                cur = QG.QTextCursor(self.document())
                cur.setPosition(0)
                cur.setPosition(max(0, self._body_start - 1), QG.QTextCursor.KeepAnchor)
                sel.cursor = cur
                sel.format = faded_fmt
                sels.append(sel)

            if self._body_end < full_len:
                sel = QW.QTextEdit.ExtraSelection()
                cur = QG.QTextCursor(self.document())
                cur.setPosition(min(full_len, self._body_end + 1))
                cur.setPosition(full_len, QG.QTextCursor.KeepAnchor)
                sel.cursor = cur
                sel.format = faded_fmt
                sels.append(sel)

        # _highlight_current_line is the canonical source of truth for extra selections
        self._frozen_overlay_sels = sels
        self._highlight_current_line()

    def _recompute_body_bounds(self) -> None:
        if not self.has_global_wrap():
            self._body_start = 0
            self._body_end = len(self.toPlainText())
            return

        full = self.toPlainText()
        prefix = self._prefix_text
        suffix = self._suffix_text

        # refuse to update when prefix/suffix don't sit at offset 0 / end-of-doc, the next
        # legitimate _apply_global_wrap will heal things
        if prefix and not full.startswith(prefix + "\n"):
            return
        if suffix and not full.endswith("\n" + suffix):
            return

        self._body_start = (len(prefix) + 1) if prefix else 0
        self._body_end = (len(full) - len(suffix) - 1) if suffix else len(full)

    def _is_pos_frozen(self, pos: int) -> bool:
        if not self.has_global_wrap():
            return False
        return pos < self._body_start or pos > self._body_end

    def _selection_intersects_frozen(self) -> bool:
        if not self.has_global_wrap():
            return False

        cur = self.textCursor()
        if not cur.hasSelection():
            return self._is_pos_frozen(cur.position())

        s, e = cur.selectionStart(), cur.selectionEnd()
        return s < self._body_start or e > self._body_end

    def _clamp_cursor_into_body(self) -> None:
        cur = self.textCursor()
        pos = cur.position()
        clamped = max(self._body_start, min(pos, self._body_end))

        cur.clearSelection()
        cur.setPosition(clamped)
        self.setTextCursor(cur)

    def _guard_cursor_in_body(self) -> None:
        """
        slot connected to cursorPositionChanged / selectionChanged.
        snaps caret out of frozen bands silently so the rule is self-evident in the UI
        """
        if not self.has_global_wrap():
            return
        if getattr(self, "_clamping_cursor", False):
            return

        # Qt sometimes fires cursorPositionChanged BEFORE textChanged on inserts at body-end,
        # without this refresh the cached _body_end lags by 1 and the clamp bumps the caret backward
        self._recompute_body_bounds()

        cur = self.textCursor()
        pos = cur.position()
        anchor = cur.anchor()

        new_pos = max(self._body_start, min(pos, self._body_end))
        new_anchor = max(self._body_start, min(anchor, self._body_end))

        if new_pos == pos and new_anchor == anchor:
            return

        self._clamping_cursor = True
        try:
            new_cur = QG.QTextCursor(self.document())
            # preserve selection direction (anchor first, position second) so an active drag
            # snap-clips without flipping endpoints
            new_cur.setPosition(new_anchor)
            if new_pos != new_anchor:
                new_cur.setPosition(new_pos, QG.QTextCursor.KeepAnchor)
            self.setTextCursor(new_cur)
        finally:
            self._clamping_cursor = False

    def set_word_wrap(self, wrap: bool) -> None:
        self.setLineWrapMode(
            QW.QPlainTextEdit.WidgetWidth if wrap else QW.QPlainTextEdit.NoWrap
        )

    def set_show_line_numbers(self, show: bool) -> None:
        self._show_line_numbers = bool(show)

        # isVisibleTo(parent) returns False during construction, setVisible works fine and Qt picks it up at first show
        self._line_number_area.setVisible(self._show_line_numbers)

        if self._show_line_numbers:
            self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)
        else:
            self.setViewportMargins(0, 0, 0, 0)

        # repaint so any cached gutter remnants clear out
        self.viewport().update()

    def setEnabled(self, enabled: bool) -> None:
        super().setEnabled(enabled)

        # the highlighter writes per-token colours that override QSS, so ask it to flip into disabled mode
        if hasattr(self, "_highlighter"):
            try:
                self._highlighter.set_disabled_mode(not enabled)
            except AttributeError:
                pass

        gutter = getattr(self, "_line_number_area", None)
        if gutter is not None:
            gutter.update()

    def set_interpreter(self, interpreter: str) -> None:
        if interpreter == self._interpreter:
            return

        self._interpreter = interpreter

        # drop the old highlighter (its Qt parent is the document, leaving it attached double-formats blocks)
        try:
            self._highlighter.setDocument(None)
        except Exception:
            pass

        if interpreter == Interpreter.WINDOWS_CMD:
            self._highlighter = CmdHighlighter(self.document(), all_commands())
        else:
            self._highlighter = ShellHighlighter(self.document(), all_commands())

        self._refresh_word_list()
        self._highlighter.rehighlight()

    def _comment_prefix(self) -> str:
        if self._interpreter == Interpreter.WINDOWS_CMD:
            # REM works everywhere in cmd, including inside parenthesised blocks where :: would break the parser
            return "REM "
        return "# "

    # ---- internals: word model ----

    def _refresh_word_list(self) -> None:
        words: list[str] = []
        words.extend(sorted(all_commands()))

        if self._interpreter == Interpreter.WINDOWS_CMD:
            # include cmd built-ins (uppercased as users type them) and slash-flag examples
            words.extend(sorted(k.upper() for k in CMD_KEYWORDS))
            words.extend(sorted(CMD_FLAGS))
        else:
            words.extend(sorted(COMMON_FLAGS))

        for i in self._known_ids:
            words.append("{" + i + "}")
            words.append(i)

        for b in DIR_PLACEHOLDERS + ("NODE_NAME",):
            words.append("{" + b + "}")

        # {o} is the per-phase output report path
        words.append("{o}")

        # dedupe preserving order
        seen: set[str] = set()
        deduped: list[str] = []
        for w in words:
            if w not in seen:
                seen.add(w)
                deduped.append(w)

        self._word_model.setStringList(deduped)

    # ---- completion mechanics ----

    def _text_under_cursor(self) -> str:
        cursor = self.textCursor()
        pos = cursor.position()
        text = self.toPlainText()

        i = pos
        boundary = set(" \t\n\r\"';|&()<>")
        while i > 0 and text[i - 1] not in boundary:
            i -= 1

        return text[i:pos]

    # path-literal chars excluding { } and / \ (those are explicit separators)
    _PATH_NAME_CHARS = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789.-"
    )

    def _detect_path_completion(self) -> tuple[str, str] | None:
        """
        detects whether the caret sits inside a {DIR/...} path literal.
        handles {NAME/path, {NAME\\path, {NAME}/path, {NAME}\\path, {NAME/p1}/p2 and mixed variants.
        } is treated as a separator only when followed by / or \\, otherwise it closes the literal
        """
        # drop the previous range first so a stale completion can't leak if we early-return
        self._path_replace_start = -1
        self._path_replace_end = -1

        cursor = self.textCursor()
        pos = cursor.position()
        text = self.toPlainText()
        boundary = set(" \t\n\r\"';|&()<>")
        path_sep = ("/", "\\")
        name_chars = self._PATH_NAME_CHARS

        # ---- 1. walk back to find the opening { ----

        i = pos
        while i > 0:
            ch = text[i - 1]
            if ch == "{":
                break

            if ch in boundary or ch == "{":
                return None
            
            if ch == "}":
                # text[i] is char to the right of this }, bail if literal terminator
                if i >= len(text) or text[i] not in path_sep:
                    return None
                
                i -= 1
                continue

            if ch in path_sep:
                i -= 1
                continue

            if ch not in name_chars:
                return None
            
            i -= 1

        if i <= 0 or text[i - 1] != "{":
            return None
        
        literal_start = i - 1

        # ---- 2. parse placeholder name ----

        name_end = i
        while name_end < len(text) and text[name_end] in name_chars:
            name_end += 1

        prefix_id = text[i:name_end]
        if prefix_id not in DIR_PLACEHOLDERS:
            return None
        if name_end >= len(text):
            return None

        # next char must be a separator (inside-braces) or }/ }\ (outside-braces continuation)
        sep_ch = text[name_end]
        if sep_ch in path_sep:
            pass
        elif sep_ch == "}":
            if name_end + 1 >= len(text) or text[name_end + 1] not in path_sep:
                return None
        else:
            return None

        # ---- 3. walk forward to find the literal's end ----

        end = pos
        while end < len(text):
            ch = text[end]
            if ch in boundary or ch == "{":
                break

            if ch == "}":
                end += 1
                if end < len(text) and text[end] in path_sep:
                    # path continuation
                    continue
                break

            if ch in path_sep or ch in name_chars:
                end += 1
                continue
            
            break

        # ---- 4. extract partial from placeholder-end up to cursor ----

        cursor_rel = pos - i
        raw = text[name_end:i + cursor_rel]
        cleaned = raw.replace("\\", "/").replace("}", "")
        partial = cleaned.lstrip("/")

        self._path_replace_start = literal_start
        self._path_replace_end = end
        return prefix_id, partial

    def _insert_completion(self, completion: str) -> None:
        # path-completion mode: replace the full slice computed by _detect_path_completion
        # so all four supported forms collapse to one canonical {NAME/path} literal
        if (self._path_replace_start >= 0
                and self._path_replace_end >= self._path_replace_start):
            cursor = self.textCursor()
            cursor.beginEditBlock()
            try:
                cursor.setPosition(self._path_replace_start)
                cursor.setPosition(self._path_replace_end, QG.QTextCursor.KeepAnchor)
                cursor.insertText(completion)
            finally:
                cursor.endEditBlock()
            self._path_replace_start = -1
            self._path_replace_end = -1
            return

        # word-completion fallback - delete the typed prefix and insert the suggestion
        prefix = self._completer.completionPrefix()
        if not prefix:
            self.insertPlainText(completion)
            return

        cursor = self.textCursor()
        for _ in range(len(prefix)):
            cursor.deletePreviousChar()
        cursor.insertText(completion)

    def _show_path_popup(self, prefix_id: str, partial: str) -> bool:
        if self._path_provider is None:
            return False

        try:
            candidates = self._path_provider(prefix_id, partial)
        except Exception:
            candidates = None

        if candidates is None:
            return False

        if not candidates:
            # provider knew the placeholder but the dir has nothing to suggest, hide so word mode doesn't pop up
            return False

        if len(candidates) > self._max_path_completions:
            return False

        completions = [f"{{{prefix_id}/{c}}}" for c in sorted(set(candidates))]

        # set model FIRST, then string list, then prefix - different order leaves the proxy stale
        if self._completer.model() is not self._path_model:
            self._completer.setModel(self._path_model)
        self._path_model.setStringList(completions)
        self._completer.setCompletionPrefix(f"{{{prefix_id}/{partial}")

        proxy = self._completer.completionModel()
        if proxy.rowCount() > 0:
            self._completer.popup().setCurrentIndex(proxy.index(0, 0))

        rect = self.cursorRect()
        rect.setWidth(
            self._completer.popup().sizeHintForColumn(0)
            + self._completer.popup().verticalScrollBar().sizeHint().width()
            + 20
        )
        self._completer.complete(rect)

        return True

    def _show_word_popup(self, prefix: str) -> None:
        # clear any path-completion range so picking a word suggestion doesn't trigger range-replace
        self._path_replace_start = -1
        self._path_replace_end = -1

        if self._completer.model() is not self._word_model:
            self._completer.setModel(self._word_model)

        if prefix != self._completer.completionPrefix():
            self._completer.setCompletionPrefix(prefix)
            self._completer.popup().setCurrentIndex(
                self._completer.completionModel().index(0, 0)
            )

        rect = self.cursorRect()
        rect.setWidth(
            self._completer.popup().sizeHintForColumn(0)
            + self._completer.popup().verticalScrollBar().sizeHint().width()
            + 20
        )
        self._completer.complete(rect)

    # ---- key handling ----

    def keyPressEvent(self, event: QG.QKeyEvent) -> None:
        # read-only viewers should never pop the completer
        if self.isReadOnly():
            if self._completer.popup().isVisible():
                self._completer.popup().hide()
            super().keyPressEvent(event)
            return

        # frozen-region guard: block edits into prefix/suffix bands when global wrap is active
        if self.has_global_wrap():
            nav_keys = {
                Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down,
                Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown,
                Qt.Key_Escape,
            }
            is_nav = event.key() in nav_keys
            is_select_only = event.modifiers() & Qt.ShiftModifier and is_nav
            is_copy = (
                event.matches(QG.QKeySequence.Copy)
                or event.matches(QG.QKeySequence.SelectAll)
            )

            if (not is_nav and not is_select_only and not is_copy
                    and self._selection_intersects_frozen()):
                # clamp into body so the next keystroke lands in editable territory
                self._clamp_cursor_into_body()
                event.accept()
                return

            # backspace at body-start would chew into the prefix's trailing newline,
            # delete at body-end would chew into the suffix's leading newline. Selection check above
            # doesn't catch these because the cursor sits AT the boundary but the edit crosses it
            cur = self.textCursor()
            if (event.key() == Qt.Key_Backspace
                    and not cur.hasSelection()
                    and cur.position() <= self._body_start):
                event.accept()
                return
            if (event.key() == Qt.Key_Delete
                    and not cur.hasSelection()
                    and cur.position() >= self._body_end):
                event.accept()
                return

        # ---- selection-wrap shortcut ----

        if self._maybe_wrap_selection(event):
            event.accept()
            return

        # ---- completer popup handles nav keys ----

        if self._completer.popup().isVisible():
            if event.key() in (Qt.Key_Enter, Qt.Key_Return, Qt.Key_Tab, Qt.Key_Escape, Qt.Key_Backtab):
                event.ignore()
                return

        # ---- Ctrl+/ toggles comments ----

        if event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_Slash:
            self._toggle_comment()
            event.accept()
            return

        # ---- manual completer trigger: Ctrl+Space ----

        is_shortcut = event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_Space

        # ---- Tab inserts 4 spaces ----

        if event.key() == Qt.Key_Tab and not is_shortcut:
            self.insertPlainText("    ")
            return

        if not is_shortcut:
            super().keyPressEvent(event)

        # ---- decide completion mode ----

        # path mode wins inside a {DIR/...} literal
        path_ctx = self._detect_path_completion()
        if path_ctx is not None:
            if self._show_path_popup(*path_ctx):
                return
            # path mode applies but no provider / too many files - suppress popup, don't fall through to word mode
            self._completer.popup().hide()
            return

        # word mode
        prefix = self._text_under_cursor()
        if not is_shortcut and (len(prefix) < 2 and not prefix.startswith("{")):
            self._completer.popup().hide()
            return
        if not prefix:
            self._completer.popup().hide()
            return

        self._show_word_popup(prefix)

    # ---- selection-wrap ----

    # typed char -> (opener, closer). symmetric wrappers use the same char on both sides
    _WRAP_PAIRS = {
        "'": ("'", "'"),
        '"': ('"', '"'),
        "{": ("{", "}"),
        "(": ("(", ")"),
        "[": ("[", "]"),
        "*": ("*", "*"),
        "&": ("&", "&"),
        "%": ("%", "%"),
        "$": ("$", "$"),
        "@": ("@", "@"),
        "!": ("!", "!"),
        "_": ("_", "_"),
    }

    def _maybe_wrap_selection(self, event: QG.QKeyEvent) -> bool:
        """
        wraps the selection with the matching pair when the user types one of _WRAP_PAIRS' keys.
        keeps the inner text selected so chained wraps work, and registers as a single undo step
        """
        text = event.text()
        if not text:
            return False

        pair = self._WRAP_PAIRS.get(text)
        if pair is None:
            return False

        # Ctrl/Alt combinations stay user-bound shortcuts, shift on its own is fine
        mods = event.modifiers()
        if mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            return False

        cur = self.textCursor()
        if not cur.hasSelection():
            return False

        # frozen-region guard: never wrap across the body boundary
        if self.has_global_wrap() and self._selection_intersects_frozen():
            return False

        opener, closer = pair
        start = cur.selectionStart()
        end = cur.selectionEnd()

        body = cur.selectedText()
        # selectedText returns line breaks as U+2029, translate back so the rewrite round-trips
        body = body.replace("\u2029", "\n").replace("\u2028", "\n")

        new_text = f"{opener}{body}{closer}"
        cur.beginEditBlock()
        try:
            cur.insertText(new_text)
        finally:
            cur.endEditBlock()

        # re-select the inner text so chained wraps work
        new_cur = QG.QTextCursor(self.document())
        new_cur.setPosition(start + len(opener))
        new_cur.setPosition(start + len(opener) + len(body), QG.QTextCursor.KeepAnchor)
        self.setTextCursor(new_cur)

        return True

    # ---- comment toggle ----

    def _toggle_comment(self) -> None:
        prefix = self._comment_prefix()
        marker = prefix.rstrip()

        # cmd's REM is case-insensitive
        is_cmd = self._interpreter == Interpreter.WINDOWS_CMD

        def is_commented(stripped: str) -> bool:
            if is_cmd:
                low = stripped.lower()
                return low.startswith("rem ") or low == "rem" or stripped.startswith("::")
            return stripped.startswith(marker)

        def strip_comment(stripped: str) -> str:
            if is_cmd:
                low = stripped.lower()
                if stripped.startswith("::"):
                    rest = stripped[2:]
                elif low.startswith("rem "):
                    rest = stripped[4:]
                elif low == "rem":
                    rest = ""
                else:
                    return stripped
                if rest.startswith(" "):
                    rest = rest[1:]
                return rest

            if stripped.startswith(marker):
                rest = stripped[len(marker):]
                if rest.startswith(" "):
                    rest = rest[1:]
                return rest
            return stripped

        cursor = self.textCursor()
        cursor.beginEditBlock()
        try:
            start = cursor.selectionStart()
            end = cursor.selectionEnd()

            cursor.setPosition(start)
            cursor.movePosition(QG.QTextCursor.StartOfLine)
            line_start_pos = cursor.position()

            cursor.setPosition(end)
            if cursor.atBlockStart() and end > start:
                cursor.movePosition(QG.QTextCursor.PreviousCharacter)
            cursor.movePosition(QG.QTextCursor.EndOfLine)
            line_end_pos = cursor.position()

            cursor.setPosition(line_start_pos)
            cursor.setPosition(line_end_pos, QG.QTextCursor.KeepAnchor)

            block_text = cursor.selectedText()
            lines = block_text.splitlines()

            non_empty = [ln for ln in lines if ln.strip()]
            should_comment = (
                not non_empty
                or any(not is_commented(ln.lstrip()) for ln in non_empty)
            )

            new_lines: list[str] = []
            for ln in lines:
                if should_comment:
                    if ln.strip():
                        idx = len(ln) - len(ln.lstrip())
                        new_lines.append(ln[:idx] + prefix + ln[idx:])
                    else:
                        new_lines.append(ln)
                else:
                    stripped = ln.lstrip()
                    indent_len = len(ln) - len(stripped)
                    new_lines.append(ln[:indent_len] + strip_comment(stripped))

            new_text = "\n".join(new_lines)
            cursor.insertText(new_text)
        finally:
            cursor.endEditBlock()

    # ---- line-number gutter ----

    def line_number_area_width(self) -> int:
        digits = max(2, len(str(max(1, self.blockCount()))))
        return 8 + self.fontMetrics().horizontalAdvance("9") * digits + 8

    def _update_line_number_width(self, _: int = 0) -> None:
        if not getattr(self, "_show_line_numbers", True):
            self.setViewportMargins(0, 0, 0, 0)
            return

        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def _update_line_number_area(self, rect: QRect, dy: int) -> None:
        if not getattr(self, "_show_line_numbers", True):
            return

        if dy:
            self._line_number_area.scroll(0, dy)
        else:
            self._line_number_area.update(
                0,
                rect.y(),
                self._line_number_area.width(),
                rect.height(),
            )

        if rect.contains(self.viewport().rect()):
            self._update_line_number_width()

    def resizeEvent(self, event: QG.QResizeEvent) -> None:
        super().resizeEvent(event)

        cr = self.contentsRect()
        if getattr(self, "_show_line_numbers", True):
            self._line_number_area.setGeometry(
                QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height())
            )
        else:
            # collapse to zero size so it can't intercept paints or mouse events while hidden
            self._line_number_area.setGeometry(QRect(cr.left(), cr.top(), 0, 0))

        # wrap layout depends on viewport width, rebuild the active-row highlight after resize
        self._highlight_current_line()

    def paintEvent(self, event: QG.QPaintEvent) -> None:
        super().paintEvent(event)

        # divider lines between frozen prefix/body and body/suffix.
        # drawn AFTER the standard paint so they sit on top of the text bg but under the caret
        if not self.has_global_wrap():
            return

        painter = QG.QPainter(self.viewport())
        try:
            pen = QG.QPen(QG.QColor(_T.BORDER_SOFT))
            pen.setWidth(1)
            painter.setPen(pen)

            doc = self.document()
            view_w = self.viewport().width()
            offset = self.contentOffset()

            # top divider at the bottom of the last frozen-prefix block
            if self._prefix_text:
                prefix_lines = self._prefix_text.count("\n")
                last_prefix = doc.findBlockByNumber(prefix_lines)
                if last_prefix.isValid():
                    rect = self.blockBoundingGeometry(last_prefix).translated(offset)
                    y = int(rect.bottom())
                    painter.drawLine(0, y, view_w, y)

            # bottom divider at the top of the first suffix block
            if self._suffix_text:
                prefix_lines = self._prefix_text.count("\n") + 1 if self._prefix_text else 0
                body_lines = self.body_text().count("\n") + 1
                first_suffix = doc.findBlockByNumber(prefix_lines + body_lines)
                if first_suffix.isValid():
                    rect = self.blockBoundingGeometry(first_suffix).translated(offset)
                    y = int(rect.top())
                    painter.drawLine(0, y, view_w, y)
        finally:
            painter.end()

    def _paint_line_numbers(self, event: QG.QPaintEvent) -> None:
        painter = QG.QPainter(self._line_number_area)

        # slightly dimmer bg when disabled so the gutter follows the "inert" cue
        bg = QG.QColor(_T.BG_APP if not self.isEnabled() else _T.BG_PANEL)
        painter.fillRect(event.rect(), bg)
        painter.setFont(self.font())

        block = self.firstVisibleBlock()
        block_number = block.blockNumber()

        offset = self.contentOffset()
        top = self.blockBoundingGeometry(block).translated(offset).top()
        bottom = top + self.blockBoundingRect(block).height()

        line_h = self.fontMetrics().height()
        cur_block = self.textCursor().blockNumber()

        muted = QG.QColor(_T.FG_MUTED)
        # no active-line highlight when disabled, calling attention to an unactionable cursor is misleading
        active = QG.QColor(_T.BORDER) if not self.isEnabled() else QG.QColor(_T.ACCENT_HOVER)
        if not self.isEnabled():
            muted = QG.QColor(_T.BORDER)

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                is_cur = block_number == cur_block
                painter.setPen(active if is_cur else muted)
                painter.drawText(
                    0,
                    int(top),
                    self._line_number_area.width() - 6,
                    line_h,
                    Qt.AlignRight,
                    str(block_number + 1),
                )

            block = block.next()
            top = bottom
            bottom = top + self.blockBoundingRect(block).height()
            block_number += 1

    # ---- current-line highlight ----

    def _highlight_current_line(self) -> None:
        """
        highlights every visual wrap-row of the cursor's block.
        Qt's FullWidthSelection only covers the caret's row, so wrapped lines need one selection per row
        """
        extras: list[QW.QTextEdit.ExtraSelection] = []

        # layer 1: frozen overlay so the active-row darken still wins on the body row the caret is on
        extras.extend(getattr(self, "_frozen_overlay_sels", []) or [])

        block = self.textCursor().block()

        # suppress active-row band for read-only previews or when caret is parked in a frozen region
        active_in_body = (
            getattr(self, "_show_active_row", True)
            and (
                not self.has_global_wrap()
                or not self._is_pos_frozen(self.textCursor().position())
            )
        )

        if block.isValid() and active_in_body:
            layout = block.layout()
            block_pos = block.position()
            line_count = layout.lineCount() if layout is not None else 0

            for i in range(line_count):
                line = layout.lineAt(i)
                cur = QG.QTextCursor(self.document())
                cur.setPosition(block_pos + line.textStart())

                extra = QW.QTextEdit.ExtraSelection()
                # slightly darker than input bg so it reads as active row without competing with selection/syntax
                extra.format.setBackground(QG.QColor("#181619"))
                extra.format.setProperty(QG.QTextFormat.FullWidthSelection, True)
                extra.cursor = cur
                extras.append(extra)

            if line_count == 0:
                # layout not yet built (very early init), fall back to the cursor's own position
                cur = self.textCursor()
                cur.clearSelection()
                extra = QW.QTextEdit.ExtraSelection()
                extra.format.setBackground(QG.QColor("#181619"))
                extra.format.setProperty(QG.QTextFormat.FullWidthSelection, True)
                extra.cursor = cur
                extras.append(extra)

        self.setExtraSelections(extras)

        # repaint gutter so active line-number colour follows the cursor
        self._line_number_area.update()
