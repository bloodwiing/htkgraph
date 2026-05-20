from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Mapping

from .model import (
    Project,
    Node,
    SCRIPT_OUTPUT_FILE_NAME,
    Interpreter,
    NodeKind,
)
from .wsl_paths import to_wsl_path, substitute


def _cmd_echo_escape(line: str) -> str:
    out: list[str] = []

    for ch in line:
        if ch in "&|<>^":
            out.append("^" + ch)
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)

    return "".join(out)


def _annotated_prefix_lines_cmd(prefix_text: str) -> list[str]:
    prefix_text = (prefix_text or "").replace("\r\n", "\n").rstrip()

    if not prefix_text:
        return []

    out: list[str] = ["echo --- applying project prefix ---"]

    for raw in prefix_text.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue
        out.append(f"echo   {_cmd_echo_escape(line)}")
        out.append(line)

    out.append("echo --- prefix done ---")

    return out


def _annotated_prefix_lines_bash(prefix_text: str) -> list[str]:
    prefix_text = (prefix_text or "").replace("\r\n", "\n").rstrip()

    if not prefix_text:
        return []

    out: list[str] = ["printf '%s\\n' '--- applying project prefix ---'"]

    for raw in prefix_text.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue
        out.append(f"printf '%s\\n' {shlex.quote('  ' + line)}")
        out.append(line)

    out.append("printf '%s\\n' '--- prefix done ---'")

    return out


def _valid_path_appends(project: Project) -> list[str]:
    out: list[str] = []

    for entry in (getattr(project, "path_append", []) or []):
        t = (entry or "").strip()
        if not t:
            continue
        try:
            if Path(t).is_dir():
                out.append(t)
        except OSError:
            pass

    return out


def _windows_console_flags() -> int:
    if sys.platform.startswith("win"):
        return getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    return 0


def _temp_script(suffix: str, contents: str, *, newline: str | None = None) -> Path:
    fd, path = tempfile.mkstemp(prefix="htkgraph_env_", suffix=suffix)
    os.close(fd)

    with open(path, "w", encoding="utf-8", newline=newline or "") as f:
        f.write(contents)

    return Path(path)


def _resolved_file_ids(
    project: Project,
    node: Node,
    *,
    phase: str,
    windows: bool,
) -> dict[str, str]:
    def _conv(p: str | Path) -> str:
        return str(p) if windows else to_wsl_path(p)

    out: dict[str, str] = {}

    nd = project.node_dir(node).resolve()
    out["NODE_DIR"] = _conv(nd)
    out["NODE_NAME"] = node.name
    out["PROJECT_DIR"] = _conv(project.root.resolve())
    out["SHARED_DIR"] = _conv(project.shared_dir().resolve())

    for fid in project.file_ids.keys():
        try:
            resolved = project.resolve_id_in_dependencies(node, fid, phase=phase)
        except Exception:
            resolved = None
        if resolved is not None:
            out[fid] = _conv(resolved.resolve())

    return out


def _ordered_env_pairs(
    project: Project,
    node: Node | None,
    file_id_paths: Mapping[str, str],
) -> list[tuple[str, str]]:
    """
    builds the env layering for the spawned shell.
    later entries win, project < FileIDs < node env < script_vars
    """
    pairs: list[tuple[str, str]] = []

    for k, v in dict(getattr(project, "env_vars", {}) or {}).items():
        pairs.append((k, str(v)))

    if node is not None:
        for fid, path in file_id_paths.items():
            pairs.append((fid, str(path)))
        for k, v in dict(getattr(node, "env_vars", {}) or {}).items():
            pairs.append((k, str(v)))
        for k, v in dict(getattr(node, "script_vars", {}) or {}).items():
            pairs.append((k, str(v)))

    return pairs


# ---- preamble emitters ----

def _emit_cmd_preamble(
    pairs: list[tuple[str, str]],
    path_append: list[str],
    *,
    extra_lines: list[str] | None = None,
) -> str:
    # utf-8 codepage so non-ASCII tool output decodes the same way the runner sees it
    lines = ["@echo off", "chcp 65001 >NUL"]

    if path_append:
        joined = ";".join(path_append)
        lines.append(f'SET "PATH=%PATH%;{joined}"')

    for k, v in pairs:
        lines.append(f'SET "{k}={v}"')

    if extra_lines:
        lines.extend(extra_lines)

    return "\r\n".join(lines) + "\r\n"


def _emit_bash_rc(
    pairs: list[tuple[str, str]],
    path_append: list[str],
    *,
    extra_lines: list[str] | None = None,
) -> str:
    # source user's regular .bashrc first so prompt/aliases survive, then layer ours on top
    lines: list[str] = [
        "# htkgraph interactive shell - generated, safe to delete.",
        "[ -f ~/.bashrc ] && . ~/.bashrc",
    ]

    if path_append:
        joined = ":".join(to_wsl_path(p) for p in path_append)
        lines.append(f'export PATH="$PATH:{joined}"')

    for k, v in pairs:
        lines.append(f"export {k}={shlex.quote(v)}")

    if extra_lines:
        lines.extend(extra_lines)

    return "\n".join(lines) + "\n"


# ---- spawners ----

def _spawn_cmd(bat_path: Path, *, working_dir: Path | None = None) -> None:
    argv = ["cmd.exe", "/K", str(bat_path)]

    subprocess.Popen(
        argv,
        cwd=str(working_dir) if working_dir else None,
        creationflags=_windows_console_flags(),
    )


def _spawn_wsl(rc_path: Path, *, working_dir: Path | None = None) -> None:
    rc_wsl = to_wsl_path(rc_path.resolve())

    # cwd hop uses ; (not &&) so a missing target doesn't short-circuit exec and close the console
    cwd_part = ""
    if working_dir is not None:
        cwd_wsl = to_wsl_path(working_dir.resolve())
        cwd_part = f"cd {shlex.quote(cwd_wsl)} 2>/dev/null; "

    cmd = f"{cwd_part}exec bash --rcfile {shlex.quote(rc_wsl)} -i"

    if sys.platform.startswith("win"):
        argv = ["wsl.exe", "bash", "-c", cmd]
    else:
        argv = ["bash", "-c", cmd]

    subprocess.Popen(argv, creationflags=_windows_console_flags())


# ---- public entry points ----

def _safe_existing_dir(p: Path) -> Path | None:
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    try:
        return p if p.is_dir() else None
    except OSError:
        return None


def launch_cmd_with_env(project: Project) -> str:
    pairs = _ordered_env_pairs(project, None, {})
    path_append = _valid_path_appends(project)

    bat = _temp_script(
        ".bat",
        _emit_cmd_preamble(pairs, path_append),
        newline="",
    )
    _spawn_cmd(bat, working_dir=_safe_existing_dir(project.root))

    return "Windows cmd - project environment"


def launch_wsl_with_env(project: Project) -> str:
    pairs = _ordered_env_pairs(project, None, {})
    path_append = _valid_path_appends(project)

    rc = _temp_script(
        ".sh",
        _emit_bash_rc(pairs, path_append),
        newline="\n",
    )
    _spawn_wsl(rc, working_dir=_safe_existing_dir(project.root))

    return "WSL bash - project environment"


def _render_prefix(
    raw: str,
    project: Project,
    node: Node,
    *,
    file_id_paths: Mapping[str, str],
    phase: str,
    windows: bool,
) -> str:
    """
    substitutes {ID} {ID/rel/path} [ID] {@VAR} {o} inside the project-wide prefix.
    mirrors CommandRunner.render but only for the prefix, missing IDs survive as-is
    """
    def _conv(p: str | Path) -> str:
        return str(p) if windows else to_wsl_path(p)

    list_mapping: dict[str, list[str]] = {}
    for fid in project.file_ids.keys():
        try:
            resolved_all = project.resolve_id_all(node, fid, phase=phase)
        except Exception:
            resolved_all = None
        if resolved_all:
            list_mapping[fid] = [_conv(p.resolve()) for p in resolved_all]

    var_mapping: dict[str, str] = {
        k: str(v) for k, v in (getattr(node, "script_vars", {}) or {}).items()
    }

    # {o} only resolves for test phases or script nodes, otherwise survive untouched
    output_path: str | None = None
    nd = project.node_dir(node).resolve()
    if phase == "test":
        output_path = _conv(nd / project.ACCURACY_FILE_NAME)
    elif node.kind == NodeKind.SCRIPT:
        output_path = _conv(nd / SCRIPT_OUTPUT_FILE_NAME)

    rendered, _missing = substitute(
        raw,
        dict(file_id_paths),
        list_mapping=list_mapping,
        var_mapping=var_mapping,
        output_path=output_path,
        windows=windows,
    )

    return rendered


def launch_node_shell(project: Project, node: Node, *, phase: str) -> str:
    """
    spawns an interactive shell pre-loaded with the runner's PATH, env layers and project prefix.
    raises ValueError when the node has no runnable set for the requested phase
    """
    if phase not in ("build", "test"):
        raise ValueError(f"phase must be 'build' or 'test', got {phase!r}")

    interpreter: str
    use_global_prefix: bool

    if phase == "test":
        if node.kind == NodeKind.SCRIPT or not node.test_set:
            raise ValueError("Selected node has no test set to launch a shell for.")

        ts = project.test_sets.get(node.test_set)
        if ts is None:
            raise ValueError("The node's test set could not be resolved.")

        interpreter = ts.interpreter or Interpreter.WSL_BASH
        use_global_prefix = bool(getattr(ts, "use_global_prefix", True))
    else:
        cs = project.runtime_build_set_for(node)
        if cs is None:
            raise ValueError(
                "Selected node has nothing to launch (empty script or no build set)."
            )

        interpreter = cs.interpreter or Interpreter.WSL_BASH

        # script-node prefix flag lives on the node itself, build nodes consult the command set
        if node.kind == NodeKind.SCRIPT:
            use_global_prefix = bool(getattr(node, "use_global_prefix", True))
        else:
            use_global_prefix = bool(getattr(cs, "use_global_prefix", True))

    windows = (interpreter == Interpreter.WINDOWS_CMD)
    file_id_paths = _resolved_file_ids(project, node, phase=phase, windows=windows)
    pairs = _ordered_env_pairs(project, node, file_id_paths)
    path_append = _valid_path_appends(project)

    prefix_text = ""
    if use_global_prefix:
        raw_prefix = (project.script_prefix.get(interpreter, "") or "").rstrip()
        if raw_prefix:
            # substitute placeholders before exec so cd {NODE_DIR} doesn't land literally in the rcfile
            prefix_text = _render_prefix(
                raw_prefix,
                project,
                node,
                file_id_paths=file_id_paths,
                phase=phase,
                windows=windows,
            )

    # cmd's CreateProcess raises on a missing cwd, wsl silently closes its console - fall back to project root
    nd_resolved = project.node_dir(node).resolve()
    spawn_cwd = _safe_existing_dir(nd_resolved) or _safe_existing_dir(project.root.resolve())

    if windows:
        extra: list[str] | None = None
        if prefix_text:
            extra = _annotated_prefix_lines_cmd(prefix_text)

        bat = _temp_script(
            ".bat",
            _emit_cmd_preamble(pairs, path_append, extra_lines=extra),
            newline="",
        )
        _spawn_cmd(bat, working_dir=spawn_cwd)
        label_interp = "Windows cmd"
    else:
        extra2: list[str] | None = None
        if prefix_text:
            extra2 = _annotated_prefix_lines_bash(prefix_text)

        rc = _temp_script(
            ".sh",
            _emit_bash_rc(pairs, path_append, extra_lines=extra2),
            newline="\n",
        )
        _spawn_wsl(rc, working_dir=spawn_cwd)
        label_interp = "WSL bash"

    return f"{label_interp} - {node.name} ({phase})"
