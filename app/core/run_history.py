from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .model import SCRIPT_OUTPUT_FILE_NAME

if TYPE_CHECKING:
    from .model import Project, Node


HISTORY_DIRNAME = ".htkgraph_history"
META_FILENAME = "meta.json"
FILES_SUBDIR = "files"
LOG_FILENAME = "log.txt"


@dataclass
class RunHistoryEntry:
    rev: str
    timestamp: float

    exit_code: int | None = None
    test_exit_code: int | None = None
    accuracy: float | None = None

    file_count: int = 0
    files: list[str] = field(default_factory=list)

    stdout_tail: str = ""
    stderr_tail: str = ""

    # older snapshots predate these fields and load as None - the time machine shows "-" in that case
    build_duration: float | None = None
    test_duration: float | None = None

    # legacy snapshots default to "build" so the kind always loads to something usable
    node_kind: str = "build"

    # first few lines of .htkgraph_output.txt captured at snapshot time, for script nodes
    script_output: str = ""

    @property
    def time_str(self) -> str:
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.timestamp))
        except (OverflowError, OSError, ValueError):
            return self.rev


def history_dir(project: Project, node: Node) -> Path:
    return project.node_dir(node) / HISTORY_DIRNAME


def _new_rev_name() -> str:
    # sortable timestamp + ms tiebreaker so two revs in the same second don't collide
    return time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"


def list_history(project: Project, node: Node) -> list[RunHistoryEntry]:
    base = history_dir(project, node)

    if not base.is_dir():
        return []

    out: list[RunHistoryEntry] = []
    for sub in base.iterdir():
        if not sub.is_dir():
            continue

        meta_path = sub / META_FILENAME
        if not meta_path.is_file():
            continue

        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue

        out.append(RunHistoryEntry(
            rev=sub.name,
            timestamp=float(data.get("timestamp", 0.0)),
            exit_code=data.get("exit_code"),
            test_exit_code=data.get("test_exit_code"),
            accuracy=data.get("accuracy"),
            file_count=int(data.get("file_count", 0)),
            node_kind=str(data.get("node_kind", "build") or "build"),
            script_output=str(data.get("script_output", "") or ""),
            files=list(data.get("files", []) or []),
            stdout_tail=str(data.get("stdout_tail", "") or ""),
            stderr_tail=str(data.get("stderr_tail", "") or ""),
            build_duration=data.get("build_duration"),
            test_duration=data.get("test_duration"),
        ))

    # newest first
    out.sort(key=lambda e: e.timestamp, reverse=True)

    return out


def snapshot_run(
    project: Project,
    node: Node,
    *,
    max_revs: int,
) -> RunHistoryEntry | None:
    """
    captures the node's generated files plus metadata into a fresh history rev.
    trims older revs so at most max_revs survive, and no-ops when max_revs <= 0
    """
    if max_revs <= 0:
        return None

    has_files = bool(node.generated_files)
    has_meta = (
        node.last_exit_code is not None
        or node.last_accuracy is not None
        or bool(node.last_stdout)
        or bool(node.last_stderr)
    )

    if not (has_files or has_meta):
        return None

    base = history_dir(project, node)
    base.mkdir(parents=True, exist_ok=True)

    rev = _new_rev_name()
    rev_dir = base / rev
    files_dir = rev_dir / FILES_SUBDIR
    files_dir.mkdir(parents=True, exist_ok=True)

    nd = project.node_dir(node)
    saved_files: list[str] = []

    for name in (node.generated_files or []):
        src = nd / name
        if not src.is_file():
            continue
        try:
            shutil.copy2(src, files_dir / name)
            saved_files.append(name)
        except OSError:
            # skip individual file failures rather than abort the snapshot
            continue

    # capture the per-run log too so revisions can be diffed log-vs-log
    log_src = nd / project.NODE_LOG_FILENAME
    if log_src.is_file():
        try:
            shutil.copy2(log_src, rev_dir / LOG_FILENAME)
        except OSError:
            pass

    # keep stdout/stderr tails small - a run can dump megabytes
    def _tail(s: str, limit: int = 8000) -> str:
        if not s:
            return ""
        return s if len(s) <= limit else s[-limit:]

    # capture the script-output preview so script revs survive a later overwrite of the live file
    script_output_text = ""
    if getattr(node, "kind", "build") == "script":
        try:
            out_path = nd / SCRIPT_OUTPUT_FILE_NAME
            if out_path.is_file():
                script_output_text = _tail(
                    out_path.read_text(encoding="utf-8", errors="replace"),
                    limit=4096,
                )
        except (OSError, ValueError):
            script_output_text = ""

    meta = {
        "timestamp": time.time(),
        "exit_code": node.last_exit_code,
        "test_exit_code": getattr(node, "last_test_exit_code", None),
        "accuracy": node.last_accuracy,
        "file_count": len(saved_files),
        "files": saved_files,
        "stdout_tail": _tail(node.last_stdout),
        "stderr_tail": _tail(node.last_stderr),
        "build_duration": getattr(node, "last_build_duration", None),
        "test_duration": getattr(node, "last_test_duration", None),
        "node_kind": getattr(node, "kind", "build"),
        "script_output": script_output_text,
    }

    try:
        (rev_dir / META_FILENAME).write_text(
            json.dumps(meta, indent=2), encoding="utf-8"
        )
    except OSError:
        # if metadata won't write the rev is useless, clean it up
        shutil.rmtree(rev_dir, ignore_errors=True)
        return None

    _trim(project, node, max_revs)

    return RunHistoryEntry(
        rev=rev,
        timestamp=meta["timestamp"],
        exit_code=meta["exit_code"],
        test_exit_code=meta["test_exit_code"],
        accuracy=meta["accuracy"],
        file_count=meta["file_count"],
        files=list(saved_files),
        stdout_tail=meta["stdout_tail"],
        stderr_tail=meta["stderr_tail"],
        build_duration=meta["build_duration"],
        test_duration=meta["test_duration"],
        node_kind=meta["node_kind"],
        script_output=meta["script_output"],
    )


def restore_run(project: Project, node: Node, rev: str) -> RunHistoryEntry | None:
    base = history_dir(project, node)
    rev_dir = base / rev
    files_dir = rev_dir / FILES_SUBDIR
    meta_path = rev_dir / META_FILENAME

    if not (rev_dir.is_dir() and meta_path.is_file()):
        return None

    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    nd = project.node_dir(node)
    nd.mkdir(parents=True, exist_ok=True)

    # wipe current generated files (manual files stay - same contract as Project.reset_node)
    for name in list(node.generated_files or []):
        try:
            (nd / name).unlink(missing_ok=True)
        except OSError:
            pass

    saved_files: list[str] = list(data.get("files", []) or [])
    if files_dir.is_dir():
        for name in saved_files:
            src = files_dir / name
            if src.is_file():
                try:
                    shutil.copy2(src, nd / name)
                except OSError:
                    continue

    # restore log so the per-node Output tab matches the rev rolled back to
    log_src = rev_dir / LOG_FILENAME
    log_dst = nd / project.NODE_LOG_FILENAME
    if log_src.is_file():
        try:
            shutil.copy2(log_src, log_dst)
        except OSError:
            pass
    else:
        # no log saved, clear any stale current log so it doesn't misrepresent the restored state
        try:
            log_dst.unlink(missing_ok=True)
        except OSError:
            pass

    # script revs also captured the output file's contents - replay it onto disk
    if getattr(node, "kind", "build") == "script":
        out_dst = nd / SCRIPT_OUTPUT_FILE_NAME
        captured = data.get("script_output", "") or ""
        try:
            if captured:
                out_dst.write_text(captured, encoding="utf-8")
            else:
                out_dst.unlink(missing_ok=True)
        except OSError:
            pass

    # reapply metadata onto the node
    node.generated_files = list(saved_files)
    node.last_exit_code = data.get("exit_code")
    node.last_test_exit_code = data.get("test_exit_code")
    node.last_accuracy = data.get("accuracy")
    node.last_stdout = str(data.get("stdout_tail", "") or "")
    node.last_stderr = str(data.get("stderr_tail", "") or "")
    node.last_build_duration = data.get("build_duration")
    node.last_test_duration = data.get("test_duration")

    return RunHistoryEntry(
        rev=rev,
        timestamp=float(data.get("timestamp", 0.0)),
        exit_code=node.last_exit_code,
        test_exit_code=node.last_test_exit_code,
        accuracy=node.last_accuracy,
        file_count=len(saved_files),
        files=saved_files,
        stdout_tail=node.last_stdout,
        stderr_tail=node.last_stderr,
        build_duration=node.last_build_duration,
        test_duration=node.last_test_duration,
    )


def delete_rev(project: Project, node: Node, rev: str) -> bool:
    base = history_dir(project, node)
    rev_dir = base / rev

    if not rev_dir.is_dir():
        return False

    shutil.rmtree(rev_dir, ignore_errors=True)

    return not rev_dir.exists()


def _trim(project: Project, node: Node, max_revs: int) -> None:
    entries = list_history(project, node)

    if len(entries) <= max_revs:
        return

    for old in entries[max_revs:]:
        delete_rev(project, node, old.rev)
