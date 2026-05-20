from __future__ import annotations

from collections import deque
from typing import Callable


class Command:
    label: str = "edit"

    def do_apply(self) -> None:
        raise NotImplementedError

    def undo_apply(self) -> None:
        raise NotImplementedError


class FuncCommand(Command):
    def __init__(
        self,
        label: str,
        do_fn: Callable[[], None],
        undo_fn: Callable[[], None],
    ):
        self.label = label
        self._do = do_fn
        self._undo = undo_fn

    def do_apply(self) -> None:
        self._do()

    def undo_apply(self) -> None:
        self._undo()


class GroupCommand(Command):
    """
    composite of child commands applied/undone atomically.
    undo runs the children in reverse order
    """

    def __init__(self, label: str):
        self.label = label
        self.children: list[Command] = []

    def add(self, cmd: Command) -> None:
        self.children.append(cmd)

    def is_empty(self) -> bool:
        return not self.children

    def do_apply(self) -> None:
        for c in self.children:
            c.do_apply()

    def undo_apply(self) -> None:
        for c in reversed(self.children):
            c.undo_apply()


class History:
    """
    bounded undo/redo stacks with a change-notify hook.
    begin_group/end_group folds multiple edits into a single composite entry
    """

    def __init__(
        self,
        max_depth: int = 50,
        on_change: Callable[[], None] | None = None,
    ):
        self._max_depth = max(1, int(max_depth))

        self._undo: deque[Command] = deque(maxlen=self._max_depth)
        self._redo: deque[Command] = deque(maxlen=self._max_depth)

        self._on_change = on_change

        # >0 means we're inside an undo/redo and should ignore push_done
        self._suspended = 0
        self._groups: list[GroupCommand] = []

    # ---- configuration ----

    def set_max_depth(self, n: int) -> None:
        n = max(1, int(n))

        if n == self._max_depth:
            return

        self._max_depth = n

        # deque doesn't support live resize
        self._undo = deque(list(self._undo)[-n:], maxlen=n)
        self._redo = deque(list(self._redo)[-n:], maxlen=n)

        self._notify()

    def max_depth(self) -> int:
        return self._max_depth

    # ---- query ----

    def can_undo(self) -> bool:
        return bool(self._undo)

    def can_redo(self) -> bool:
        return bool(self._redo)

    def next_undo_label(self) -> str:
        return self._undo[-1].label if self._undo else ""

    def next_redo_label(self) -> str:
        return self._redo[-1].label if self._redo else ""

    # ---- mutation ----

    def push_done(self, cmd: Command) -> None:
        if self._suspended:
            return

        if self._groups:
            self._groups[-1].add(cmd)
            return

        self._undo.append(cmd)
        self._redo.clear()

        self._notify()

    def begin_group(self, label: str) -> None:
        self._groups.append(GroupCommand(label))

    def end_group(self) -> None:
        if not self._groups:
            return

        grp = self._groups.pop()
        if grp.is_empty():
            return

        if self._groups:
            self._groups[-1].add(grp)
            return

        self._undo.append(grp)
        self._redo.clear()

        self._notify()

    def undo(self) -> Command | None:
        if not self._undo:
            return None

        cmd = self._undo.pop()

        self._suspended += 1
        try:
            cmd.undo_apply()
        finally:
            self._suspended -= 1

        self._redo.append(cmd)
        self._notify()

        return cmd

    def redo(self) -> Command | None:
        if not self._redo:
            return None

        cmd = self._redo.pop()

        self._suspended += 1
        try:
            cmd.do_apply()
        finally:
            self._suspended -= 1

        self._undo.append(cmd)
        self._notify()

        return cmd

    def clear(self) -> None:
        if not self._undo and not self._redo:
            return

        self._undo.clear()
        self._redo.clear()

        self._notify()

    def is_suspended(self) -> bool:
        return self._suspended > 0

    # ---- internals ----

    def _notify(self) -> None:
        if self._on_change is None:
            return

        try:
            self._on_change()
        except Exception:
            pass
