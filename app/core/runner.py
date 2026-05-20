from __future__ import annotations

import codecs
import shlex
import subprocess
import sys
import threading
import traceback
from pathlib import Path

from .model import (
    Project,
    Node,
    CommandSet,
    SCRIPT_OUTPUT_FILE_NAME,
    Interpreter,
    NodeKind,
)

# to_wsl_path / substitute re-exported here for tests/test_smoke.py
from .wsl_paths import to_wsl_path, substitute, find_static_path_refs

try:
    from PySide6.QtCore import QObject, QThread, Signal, Qt
    _HAS_QT = True
except ImportError:
    _HAS_QT = False

    class QObject:  # type: ignore
        def __init__(self, *a, **k):
            pass

    class QThread:  # type: ignore
        pass

    class Signal:  # type: ignore
        def __init__(self, *a, **k):
            pass

        def connect(self, *a, **k):
            pass

        def emit(self, *a, **k):
            pass

    class Qt:  # type: ignore
        DirectConnection = 1
        QueuedConnection = 2


class CommandRunner(QObject):
    output = Signal(str)
    stdout_chunk = Signal(str)
    stderr_chunk = Signal(str)
    finished = Signal(int)
    error = Signal(str)

    # emitted once the subprocess has been spawned, with its OS PID
    pid_known = Signal(int)

    def __init__(
        self,
        project: Project,
        node: Node,
        command_set: CommandSet,
        parent: QObject | None = None,
        *,
        phase: str = "build",
    ):
        super().__init__(parent)

        self.project = project
        self.node = node
        self.command_set = command_set

        # 'build' or 'test' - controls which of the node's own files the ID resolver lets through
        self.phase = phase

        self._thread = None
        self._proc = None
        self._cancelled = False
        self._worker = None

    def _is_windows_cmd(self) -> bool:
        return getattr(self.command_set, "interpreter", Interpreter.WSL_BASH) == Interpreter.WINDOWS_CMD

    def _path_convert(self, p: str | Path) -> str:
        return str(p) if self._is_windows_cmd() else to_wsl_path(p)

    def build_mapping(
        self,
    ) -> tuple[dict[str, str], dict[str, list[str]], dict[str, str], list[str]]:
        node_dir = self.project.node_dir(self.node).resolve()
        project_dir = self.project.root.resolve()
        shared_dir = self.project.shared_dir().resolve()

        mapping: dict[str, str] = {
            "NODE_DIR":    self._path_convert(node_dir),
            "NODE_NAME":   self.node.name,
            "PROJECT_DIR": self._path_convert(project_dir),
            "SHARED_DIR":  self._path_convert(shared_dir),
        }

        missing: list[str] = []

        for fid in self.command_set.referenced_ids():
            resolved = self.project.resolve_id_in_dependencies(self.node, fid, phase=self.phase)
            if resolved is None:
                missing.append(fid)
            else:
                mapping[fid] = self._path_convert(resolved.resolve())

        list_mapping: dict[str, list[str]] = {}
        for fid in self.command_set.referenced_list_ids():
            resolved_all = self.project.resolve_id_all(self.node, fid, phase=self.phase)
            if not resolved_all:
                missing.append(fid)
                continue
            list_mapping[fid] = [self._path_convert(p.resolve()) for p in resolved_all]

        # per-node script vars: only names actually referenced by the script are looked up.
        # missing refs resolve to "" with a warning, not a fatal, so the user can leave stale rows
        node_vars = dict(getattr(self.node, "script_vars", {}) or {})
        var_mapping: dict[str, str] = {}
        self._undefined_vars: list[str] = []
        for vname in self.command_set.referenced_script_vars():
            if vname in node_vars:
                var_mapping[vname] = str(node_vars[vname])
            else:
                var_mapping[vname] = ""
                self._undefined_vars.append(vname)

        return mapping, list_mapping, var_mapping, missing

    def _wrap_with_globals(self, body: str) -> str:
        """
        sandwiches body with the project's prefix/suffix for the active interpreter.
        script nodes use their own use_global_prefix/suffix flags, build/test phases consult the CommandSet
        """
        interp = Interpreter.WINDOWS_CMD if self._is_windows_cmd() else Interpreter.WSL_BASH
        sep = "\r\n" if self._is_windows_cmd() else "\n"

        def _flag(getter: str) -> bool:
            # script nodes carry their own flags, others consult the active CommandSet
            if self.node.kind == NodeKind.SCRIPT and self.phase != "test":
                return bool(getattr(self.node, getter, True))
            return bool(getattr(self.command_set, getter, True))

        prefix = ""
        suffix = ""
        if _flag("use_global_prefix"):
            prefix = (self.project.script_prefix.get(interp, "") or "").rstrip()
        if _flag("use_global_suffix"):
            suffix = (self.project.script_suffix.get(interp, "") or "").rstrip()

        parts: list[str] = []
        if prefix:
            parts.append(prefix)
        parts.append(body)
        if suffix:
            parts.append(suffix)

        return sep.join(parts)

    def render(self) -> tuple[str, list[str]]:
        mapping, list_mapping, var_mapping, missing = self.build_mapping()
        if missing:
            return "", missing

        # resolve {o}: test gets the accuracy file, script nodes get .htkgraph_output.txt,
        # plain build nodes have no canonical output report so {o} surfaces as missing
        node_dir = self.project.node_dir(self.node).resolve()
        output_path: str | None = None
        if self.phase == "test":
            output_path = self._path_convert(node_dir / Project.ACCURACY_FILE_NAME)
        elif self.node.kind == NodeKind.SCRIPT:
            output_path = self._path_convert(node_dir / SCRIPT_OUTPUT_FILE_NAME)

        # apply prefix/suffix BEFORE substitution so global boilerplate can use placeholders too
        wrapped = self._wrap_with_globals(self.command_set.body)

        rendered, _ = substitute(
            wrapped,
            mapping,
            list_mapping=list_mapping,
            var_mapping=var_mapping,
            output_path=output_path,
            windows=self._is_windows_cmd(),
        )

        return rendered, []

    def start(self) -> None:
        if not _HAS_QT:
            raise RuntimeError("Qt not available; cannot start GUI runner.")

        try:
            rendered, missing = self.render()
        except Exception as e:
            self.error.emit(
                f"Failed to prepare run: {type(e).__name__}: {e}\n{traceback.format_exc()}"
            )
            self.finished.emit(-1)
            return

        # undefined script vars are non-fatal, they render as empty strings with a warning
        undefined = list(getattr(self, "_undefined_vars", []) or [])
        if undefined:
            self.output.emit(
                "[warning] script variable(s) used without a value - "
                "treating as empty string: "
                + ", ".join(f"{{@{v}}}" for v in undefined)
                + ". Add a value in the inspector's 'Script variables' table to override.\n"
            )

        if missing:
            # script vars default to empty so anything left in `missing` is a real File ID
            self.error.emit(
                "Cannot run: no file matches these IDs in the node or "
                "its dependencies: " + ", ".join(missing)
            )
            self.finished.emit(-1)
            return

        # check static {DIR/rel/path} refs - warn (don't fail) when the path doesn't exist yet
        try:
            warnings: list[str] = []
            for prefix_id, rel in find_static_path_refs(self.command_set.body):
                target = self.project.resolve_static_path(prefix_id, rel, self.node)
                if target is None:
                    warnings.append(f"  {{{prefix_id}/{rel}}}  (unknown placeholder)")
                elif not target.exists():
                    warnings.append(f"  {{{prefix_id}/{rel}}}  -> {target}  (missing)")
            if warnings:
                self.output.emit(
                    "[warning] static path references not found:\n"
                    + "\n".join(warnings) + "\n"
                )
        except Exception:
            # never let a validation glitch block the run
            pass

        try:
            nd = self.project.node_dir(self.node)
            nd.mkdir(parents=True, exist_ok=True)

            # skip PATH entries that don't point at a real folder - they stay in project storage but not on $PATH
            raw_path_append = list(getattr(self.project, "path_append", []) or [])
            path_append: list[str] = []
            skipped_paths: list[str] = []

            for entry in raw_path_append:
                t = (entry or "").strip()
                if not t:
                    continue
                try:
                    valid = Path(t).is_dir()
                except OSError:
                    valid = False
                if valid:
                    path_append.append(t)
                else:
                    skipped_paths.append(t)

            if skipped_paths:
                self.output.emit(
                    "[warning] skipping PATH entr"
                    + ("y" if len(skipped_paths) == 1 else "ies")
                    + " - folder missing: "
                    + ", ".join(skipped_paths) + "\n"
                )

            # per-node env_vars shadow project-wide, same key means node wins
            env_vars = dict(getattr(self.project, "env_vars", {}) or {})
            node_env = getattr(self.node, "env_vars", {}) or {}
            for k, v in node_env.items():
                env_vars[k] = v

            if self._is_windows_cmd():
                # chcp 65001 forces UTF-8 so we can decode the pipe as UTF-8 below
                preamble_lines: list[str] = ["chcp 65001 >NUL"]
                if path_append:
                    joined = ";".join(path_append)
                    preamble_lines.append(f'SET "PATH=%PATH%;{joined}"')
                for k, v in env_vars.items():
                    preamble_lines.append(f'SET "{k}={v}"')
                preamble = "\r\n".join(preamble_lines) + "\r\n"

                # force CRLF for bat reliability
                body = rendered.replace("\r\n", "\n").replace("\n", "\r\n")
                full_script = preamble + body

                # per-phase script names so build vs test don't clobber each other on disk
                script_name = ".htkgraph_test.bat" if self.phase == "test" else ".htkgraph_build.bat"
                script_path = nd / script_name
                script_path.write_text(full_script, encoding="utf-8", newline="")
                argv = ["cmd.exe", "/c", str(script_path.resolve())]
            else:
                preamble_lines: list[str] = []
                if path_append:
                    # PATH entries are stored as Windows folders, convert to /mnt/<drive>/... for bash
                    joined = ":".join(to_wsl_path(p) for p in path_append)
                    preamble_lines.append(f'export PATH="$PATH:{joined}"')
                for k, v in env_vars.items():
                    preamble_lines.append(f"export {k}={shlex.quote(v)}")
                preamble = "\n".join(preamble_lines) + "\n" if preamble_lines else ""
                full_script = preamble + rendered

                script_name = ".htkgraph_test.sh" if self.phase == "test" else ".htkgraph_build.sh"
                script_path = nd / script_name
                script_path.write_text(full_script, encoding="utf-8", newline="\n")
                wsl_script = to_wsl_path(script_path.resolve())

                if sys.platform.startswith("win"):
                    argv = ["wsl.exe", "bash", "-lc", f"bash {shlex.quote(wsl_script)}"]
                else:
                    argv = ["bash", "-lc", f"bash {shlex.quote(str(script_path))}"]
        except Exception as e:
            self.error.emit(
                f"Failed to prepare run: {type(e).__name__}: {e}\n{traceback.format_exc()}"
            )
            self.finished.emit(-1)
            return

        self.output.emit(f"$ {' '.join(argv)}\n")

        self._thread = QThread()
        worker = _RunWorker(argv)

        # project-level override: pin to this codec instead of auto-detecting
        worker.forced_encoding = getattr(self.project, "output_encoding", None) or None
        worker.moveToThread(self._thread)
        self._thread.started.connect(worker.run)

        # chunks are emitted from regular Python pump threads (not QThreads).
        # AutoConnection treats them as same-thread and falls back to DirectConnection - force DirectConnection so emits post as events to the GUI thread
        worker.stdout_chunk.connect(self.stdout_chunk.emit, Qt.DirectConnection)
        worker.stderr_chunk.connect(self.stderr_chunk.emit, Qt.DirectConnection)
        worker.output.connect(self.output.emit, Qt.DirectConnection)
        worker.pid_known.connect(self.pid_known.emit, Qt.DirectConnection)
        worker.finished.connect(self._on_finished, Qt.DirectConnection)
        worker.finished.connect(self._thread.quit, Qt.DirectConnection)
        worker.finished.connect(worker.deleteLater, Qt.DirectConnection)
        self._thread.finished.connect(self._thread.deleteLater)

        self._worker = worker
        self._thread.start()

    def _on_finished(self, code: int) -> None:
        # worker already clamped, this stays defensive in case a future caller emits a raw DWORD
        self.finished.emit(_clamp_int32(code))

    def cancel(self) -> None:
        self._cancelled = True
        if self._worker:
            self._worker.cancel()


def _clamp_int32(rc: int | None) -> int:
    """
    maps a process exit code into the signed-int32 range Qt's finished(int) accepts.
    Windows' GetExitCodeProcess returns DWORD (unsigned 32-bit), 0xFFFFFFFF becomes -1
    """
    if rc is None:
        return -1
    if rc > 0x7FFFFFFF:
        rc -= 0x100000000
    if rc < -0x80000000:
        rc = -0x80000000
    return int(rc)


class _AdaptiveDecoder:
    """
    per-stream decoder that switches encoding on the fly by scanning each chunk for BOMs.
    catches Windows pipelines that mix codecs (cmd emits UTF-8, then Praat emits UTF-16),
    with a fallback heuristic that flips UTF-8 -> UTF-16-LE when zero-byte parity screams unicode
    """

    _MIN_HEURISTIC_BYTES = 16

    # BOM markers, longest match preferred for the partial-tail logic
    _BOMS = (
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
        (b"\xef\xbb\xbf", "utf-8-sig"),
    )

    def __init__(self, forced_encoding: str | None = None) -> None:
        self._forced = forced_encoding

        start_enc = forced_encoding or "utf-8"
        self._encoding: str = start_enc
        self._decoder: codecs.IncrementalDecoder = (
            codecs.getincrementaldecoder(start_enc)("replace")
        )

        # bytes held back from the previous chunk because they might be a BOM start
        self._tail: bytes = b""

        # most recently announced encoding, so the caller can log transitions
        self._last_announced: str | None = None

    @property
    def encoding(self) -> str:
        return self._encoding

    def feed(self, data: bytes) -> str:
        if not data:
            return ""

        buf = self._tail + data
        self._tail = b""

        out: list[str] = []
        i = 0
        n = len(buf)

        while i < n:
            bom_len, bom_enc = self._bom_at(buf, i)
            if bom_len:
                if not self._forced:
                    # flush the old decoder's residual state, then switch
                    out.append(self._decoder.decode(b"", final=True))
                    self._switch(bom_enc)
                i += bom_len
                continue

            # bound the next decode segment by either the next BOM or end-of-buffer
            next_bom = self._find_next_bom(buf, i)
            seg_end = next_bom if next_bom != -1 else n

            # hold back possible partial-BOM tail at the buffer end so the next feed can match it
            if next_bom == -1:
                tail_keep = self._possible_partial_bom_len(buf)
                if tail_keep:
                    seg_end = max(i, n - tail_keep)
                    self._tail = buf[seg_end:]

            segment = buf[i:seg_end]
            if segment:
                # BOM-less heuristic switch: only at segment starts so mid-codepoint switch can't corrupt
                if (not self._forced
                        and self._encoding in ("utf-8", "utf-8-sig")
                        and len(segment) >= self._MIN_HEURISTIC_BYTES):
                    guessed = self._heuristic(segment)
                    if guessed != self._encoding and guessed.startswith("utf-16"):
                        out.append(self._decoder.decode(b"", final=True))
                        self._switch(guessed)

                out.append(self._decoder.decode(segment))

            i = seg_end if next_bom == -1 else next_bom

            # we're holding tail bytes, exit so they rejoin on the next feed
            if next_bom == -1 and self._tail:
                break

        return "".join(out)

    def flush(self) -> str:
        # treat held-back tail as final bytes through the current decoder rather than dropping them
        leftover = self._tail
        self._tail = b""
        return self._decoder.decode(leftover, final=True)

    def took_encoding_change(self) -> str | None:
        if self._last_announced != self._encoding:
            self._last_announced = self._encoding
            return self._encoding
        return None

    # ---- helpers ----

    def _switch(self, encoding: str) -> None:
        self._encoding = encoding
        self._decoder = codecs.getincrementaldecoder(encoding)("replace")

    @classmethod
    def _bom_at(cls, buf: bytes, i: int) -> tuple[int, str]:
        for marker, enc in cls._BOMS:
            if buf.startswith(marker, i):
                return len(marker), enc
        return 0, ""

    @classmethod
    def _find_next_bom(cls, buf: bytes, start: int) -> int:
        nearest = -1
        for marker, _ in cls._BOMS:
            p = buf.find(marker, start)
            if p != -1 and (nearest == -1 or p < nearest):
                nearest = p
        return nearest

    @staticmethod
    def _possible_partial_bom_len(buf: bytes) -> int:
        # 2-byte tail for the UTF-8 BOM prefix \xef\xbb
        if buf.endswith(b"\xef\xbb"):
            return 2
        if buf.endswith(b"\xff") or buf.endswith(b"\xfe") or buf.endswith(b"\xef"):
            return 1
        return 0

    @staticmethod
    def _heuristic(data: bytes) -> str:
        # UTF-16 Latin/Cyrillic/Baltic has the high byte in 0x00-0x07; counting low-bytes catches
        # cases that strict-zero would miss (e.g. Lithuanian high byte sits at 0x01)
        n_even = (len(data) + 1) // 2
        n_odd = len(data) // 2
        even_low = sum(1 for i in range(0, len(data), 2) if data[i] < 0x08)
        odd_low = sum(1 for i in range(1, len(data), 2) if data[i] < 0x08)

        if n_odd and odd_low / n_odd > 0.6 and even_low / max(n_even, 1) < 0.1:
            return "utf-16-le"
        if n_even and even_low / n_even > 0.6 and odd_low / max(n_odd, 1) < 0.1:
            return "utf-16-be"

        return "utf-8"


class _RunWorker(QObject):
    output = Signal(str)
    stdout_chunk = Signal(str)
    stderr_chunk = Signal(str)
    finished = Signal(int)
    pid_known = Signal(int)

    def __init__(self, argv: list[str]):
        super().__init__()

        self.argv = argv
        self._proc = None
        self._cancelled = False

        # set True once run() is past wait()/join, pump threads check it before emitting so they don't
        # touch this QObject after deleteLater(). plain bool is fine, GIL gives atomic reads/writes
        self._stopping = False

    def run(self) -> None:
        try:
            # binary pipes, we decode ourselves via _AdaptiveDecoder (text-mode garbles UTF-16 tools)
            self._proc = subprocess.Popen(
                self.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                    if sys.platform.startswith("win") and hasattr(subprocess, "CREATE_NO_WINDOW")
                    else 0
                ),
            )
        except (FileNotFoundError, OSError) as e:
            self.output.emit(f"[error] {type(e).__name__}: {e}\n")
            self.finished.emit(-1)
            return
        except Exception as e:
            self.output.emit(
                f"[error] {type(e).__name__}: {e}\n{traceback.format_exc()}"
            )
            self.finished.emit(-1)
            return

        # surface OS PID so the canvas can show "pid=NNN" on the running node
        try:
            self.pid_known.emit(self._proc.pid)
        except Exception:
            pass

        forced = getattr(self, "forced_encoding", None) or None

        def safe_emit(sig: Signal, payload: object) -> bool:
            """
            emits payload on sig, swallowing the RuntimeError shiboken raises when the QObject is gone.
            returns False when the signal source is dead so the caller can stop pumping
            """
            if self._stopping:
                return False
            try:
                sig.emit(payload)
                return True
            except RuntimeError:
                # "Signal source has been deleted" - worker outlived its parent (GUI closed mid-drain)
                return False

        def pump(stream: object, sig_chunk: Signal, label: str):
            decoder = _AdaptiveDecoder(forced_encoding=forced)
            try:
                while not self._stopping:
                    # read1 returns whatever bytes are buffered without waiting for a full request
                    chunk = (
                        stream.read1(4096)
                        if hasattr(stream, "read1")
                        else stream.read(4096)
                    )

                    if not chunk:
                        tail = decoder.flush()
                        if tail and not safe_emit(sig_chunk, tail):
                            break
                        if tail:
                            safe_emit(self.output, tail)
                        break

                    text = decoder.feed(chunk)
                    new_enc = decoder.took_encoding_change()
                    if new_enc and new_enc != "utf-8":
                        safe_emit(self.output, f"[encoding] {label}: {new_enc}\n")
                    if text:
                        if not safe_emit(sig_chunk, text):
                            break
                        safe_emit(self.output, text)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        try:
            t_out = threading.Thread(
                target=pump,
                args=(self._proc.stdout, self.stdout_chunk, "stdout"),
                daemon=True,
            )
            t_err = threading.Thread(
                target=pump,
                args=(self._proc.stderr, self.stderr_chunk, "stderr"),
                daemon=True,
            )
            t_out.start()
            t_err.start()

            rc = self._proc.wait()

            # generous join, must not proceed to finished.emit while pumps still touch our signals
            t_out.join(timeout=30)
            t_err.join(timeout=30)

            # best-effort fallback in case the join timed out, pumps check this between reads
            self._stopping = True
            self.finished.emit(_clamp_int32(rc))
            
        except Exception as e:
            self._stopping = True
            self.output.emit(
                f"[error] {type(e).__name__}: {e}\n{traceback.format_exc()}"
            )
            self.finished.emit(-1)

    def cancel(self) -> None:
        self._cancelled = True

        if self._proc and self._proc.poll() is None:
            # on Windows, terminate() kills only cmd.exe and leaves its children running.
            # taskkill /F /T kills the whole tree so cancel feels immediate. WSL bash's children
            # are inside the distro, not in the Win32 tree, so terminate() suffices there
            try:
                if sys.platform.startswith("win"):
                    pid = self._proc.pid
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=(
                                subprocess.CREATE_NO_WINDOW
                                if hasattr(subprocess, "CREATE_NO_WINDOW")
                                else 0
                            ),
                            timeout=5,
                        )
                    except (FileNotFoundError, subprocess.TimeoutExpired):
                        self._proc.terminate()
                else:
                    self._proc.terminate()
            except Exception:
                pass
