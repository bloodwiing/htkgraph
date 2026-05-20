from __future__ import annotations

import re

from PySide6 import QtGui as QG
from PySide6.QtCore import QRegularExpression

from .. import theme as _T


def _fmt(color: str, bold: bool = False, italic: bool = False) -> QG.QTextCharFormat:
    f = QG.QTextCharFormat()
    f.setForeground(QG.QColor(color))

    if bold:
        f.setFontWeight(QG.QFont.Bold)
    if italic:
        f.setFontItalic(True)

    return f


COLOR_COMMAND = "#f59e0b"
COLOR_FLAG    = "#7dd3fc"
COLOR_ID      = "#86efac"
COLOR_BUILTIN = "#a78bfa"
COLOR_NODEVAR = "#f0a8ff"
COLOR_OUTPUT  = "#22d3ee"
COLOR_STRING  = "#fbbf24"
COLOR_OPER    = "#f87171"
COLOR_VAR     = "#67e8f9"
COLOR_COMMENT = _T.FG_MUTED

BUILTIN_PLACEHOLDERS = {"NODE_DIR", "NODE_NAME", "PROJECT_DIR", "SHARED_DIR"}


class ShellHighlighter(QG.QSyntaxHighlighter):
    def __init__(self, document: QG.QTextDocument, known_commands: set[str]):
        super().__init__(document)

        self._known = {c.lower() for c in known_commands}
        self._disabled = False

        self._re_string_dq = QRegularExpression(r'"([^"\\]|\\.)*"')
        self._re_string_sq = QRegularExpression(r"'([^'\\]|\\.)*'")
        self._re_flag      = QRegularExpression(r"(?<![A-Za-z0-9_])-{1,2}[A-Za-z][A-Za-z0-9\-_]*")
        self._re_id        = QRegularExpression(r"\{([A-Z_][A-Z0-9_]*)(/[^}\s]+)?\}")
        self._re_nodevar   = QRegularExpression(r"\{@[A-Za-z_][A-Za-z0-9_]*\}")
        self._re_output    = QRegularExpression(r"\{o\}")
        self._re_var       = QRegularExpression(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")
        self._re_comment   = QRegularExpression(r"(^|\s)#[^\n]*")
        self._re_oper      = QRegularExpression(r"(\&\&|\|\||\&|\||;|\{|\}|\(|\)|\\)")
        self._re_redir     = QRegularExpression(r"(2>|>>|>&|<|>)")

    def set_known_commands(self, known_commands: set[str]) -> None:
        self._known = {c.lower() for c in known_commands}
        self.rehighlight()

    def set_disabled_mode(self, on: bool) -> None:
        if self._disabled == on:
            return

        self._disabled = on
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        if self._disabled:
            if text:
                self.setFormat(0, len(text), _fmt(COLOR_COMMENT, italic=True))
            return

        # frozen prefix/suffix bands set by CompletingCodeEdit get a single muted format
        if self.currentBlock().userState() == 1:
            if text:
                self.setFormat(0, len(text), _fmt(COLOR_COMMENT, italic=True))
            return

        # commands at command-position: start, or after & && || | ; { (
        sep_re = re.compile(r"(\&\&|\|\||;|\&|\||\{|\(|^)\s*([A-Za-z_][A-Za-z0-9_\-/.]*)")
        for m in sep_re.finditer(text):
            word = m.group(2)
            start = m.start(2)
            length = len(word)
            if word.lower() in self._known:
                self.setFormat(start, length, _fmt(COLOR_COMMAND, bold=True))

        self._apply(self._re_flag, text, _fmt(COLOR_FLAG))
        self._apply(self._re_var, text, _fmt(COLOR_VAR, italic=True))
        self._apply(self._re_oper, text, _fmt(COLOR_OPER, bold=True))
        self._apply(self._re_redir, text, _fmt(COLOR_OPER))

        # strings overwrite earlier formatting inside their range
        self._apply(self._re_string_dq, text, _fmt(COLOR_STRING))
        self._apply(self._re_string_sq, text, _fmt(COLOR_STRING))

        # {ID} - builtins purple, others green
        it = self._re_id.globalMatch(text)
        while it.hasNext():
            m = it.next()
            inner = m.captured(1)
            color = COLOR_BUILTIN if inner in BUILTIN_PLACEHOLDERS else COLOR_ID
            self.setFormat(m.capturedStart(0), m.capturedLength(0), _fmt(color, bold=True))

        self._apply(self._re_nodevar, text, _fmt(COLOR_NODEVAR, bold=True))
        self._apply(self._re_output, text, _fmt(COLOR_OUTPUT, bold=True))

        # comments last so they win
        self._apply(self._re_comment, text, _fmt(COLOR_COMMENT, italic=True))

    def _apply(
        self,
        regex: QRegularExpression,
        text: str,
        fmt: QG.QTextCharFormat,
    ) -> None:
        it = regex.globalMatch(text)
        while it.hasNext():
            m = it.next()
            self.setFormat(m.capturedStart(0), m.capturedLength(0), fmt)


# cmd is case-insensitive at lookup, so keywords are stored lowercased
CMD_KEYWORDS = {
    "set", "echo", "if", "else", "for", "in", "do", "goto", "call", "exit",
    "pause", "shift", "cd", "chdir", "md", "mkdir", "rd", "rmdir", "del",
    "erase", "copy", "xcopy", "robocopy", "move", "ren", "rename", "type",
    "cls", "dir", "find", "findstr", "where", "start", "title", "color",
    "endlocal", "setlocal", "errorlevel", "not", "exist", "defined",
    "pushd", "popd", "ver", "verify", "vol", "time", "date", "tree",
    "more", "sort", "fc", "comp", "attrib", "tasklist", "taskkill",
    "powershell", "cmd", "wsl",
}


class CmdHighlighter(QG.QSyntaxHighlighter):
    def __init__(self, document: QG.QTextDocument, known_commands: set[str]):
        super().__init__(document)

        self._known = {c.lower() for c in known_commands} | CMD_KEYWORDS
        self._disabled = False

        self._re_string_dq = QRegularExpression(r'"([^"\\]|\\.)*"')
        self._re_flag = QRegularExpression(
            r"(?<![A-Za-z0-9_])(/[A-Za-z][A-Za-z0-9:?_-]*"
            r"|-{1,2}[A-Za-z][A-Za-z0-9_-]*)"
        )
        self._re_id = QRegularExpression(r"\{([A-Z_][A-Z0-9_]*)(/[^}\s]+)?\}")
        self._re_nodevar = QRegularExpression(r"\{@[A-Za-z_][A-Za-z0-9_]*\}")
        self._re_output = QRegularExpression(r"\{o\}")
        self._re_var = QRegularExpression(
            r"%[~A-Za-z0-9_*][A-Za-z0-9_:~,.+\-*?]*%?"
            r"|%~?[A-Za-z]?[0-9]"
            r"|![A-Za-z_][A-Za-z0-9_]*!"
        )
        self._re_comment_rem = QRegularExpression(r"^\s*[Rr][Ee][Mm](\s.*)?$")
        self._re_comment_dc = QRegularExpression(r"^\s*::[^\n]*")
        self._re_label = QRegularExpression(r"^\s*:[A-Za-z_][A-Za-z0-9_]*")
        self._re_oper = QRegularExpression(r"(\&\&|\|\||\&|\||\^|\(|\))")
        self._re_redir = QRegularExpression(r"(2>&1|2>|>>|>|<)")

    def set_known_commands(self, known_commands: set[str]) -> None:
        self._known = {c.lower() for c in known_commands} | CMD_KEYWORDS
        self.rehighlight()

    def set_disabled_mode(self, on: bool) -> None:
        if self._disabled == on:
            return

        self._disabled = on
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        if self._disabled:
            if text:
                self.setFormat(0, len(text), _fmt(COLOR_COMMENT, italic=True))
            return

        if self.currentBlock().userState() == 1:
            if text:
                self.setFormat(0, len(text), _fmt(COLOR_COMMENT, italic=True))
            return

        # cmd's command-position separators: start, & && || | (
        sep_re = re.compile(r"(\&\&|\|\||\&|\||\(|^)\s*([A-Za-z_][A-Za-z0-9_\-/.]*)")
        for m in sep_re.finditer(text):
            word = m.group(2)
            start = m.start(2)
            length = len(word)
            if word.lower() in self._known:
                self.setFormat(start, length, _fmt(COLOR_COMMAND, bold=True))

        self._apply_qre(self._re_flag, text, _fmt(COLOR_FLAG))
        self._apply_qre(self._re_var, text, _fmt(COLOR_VAR, italic=True))
        self._apply_qre(self._re_oper, text, _fmt(COLOR_OPER, bold=True))
        self._apply_qre(self._re_redir, text, _fmt(COLOR_OPER))
        self._apply_qre(self._re_string_dq, text, _fmt(COLOR_STRING))

        it = self._re_id.globalMatch(text)
        while it.hasNext():
            m = it.next()
            inner = m.captured(1)
            color = COLOR_BUILTIN if inner in BUILTIN_PLACEHOLDERS else COLOR_ID
            self.setFormat(m.capturedStart(0), m.capturedLength(0), _fmt(color, bold=True))

        self._apply_qre(self._re_nodevar, text, _fmt(COLOR_NODEVAR, bold=True))
        self._apply_qre(self._re_output, text, _fmt(COLOR_OUTPUT, bold=True))

        # labels read as jump targets - green-ish, italic
        self._apply_qre(self._re_label, text, _fmt(COLOR_ID, italic=True))

        # REM / :: comments last so an inline > inside REM doesn't read as redir
        self._apply_qre(self._re_comment_rem, text, _fmt(COLOR_COMMENT, italic=True))
        self._apply_qre(self._re_comment_dc, text, _fmt(COLOR_COMMENT, italic=True))

    def _apply_qre(
        self,
        regex: QRegularExpression,
        text: str,
        fmt: QG.QTextCharFormat,
    ) -> None:
        it = regex.globalMatch(text)
        while it.hasNext():
            m = it.next()
            self.setFormat(m.capturedStart(0), m.capturedLength(0), fmt)
