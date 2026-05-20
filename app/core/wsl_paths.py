from __future__ import annotations

import re
from pathlib import Path


_ID_RE = re.compile(r"\{([A-Z_][A-Z0-9_]*)\}")
_PATH_RE = re.compile(r"\{([A-Z_][A-Z0-9_]*)/([^}\s]+)\}")
_LIST_ID_RE = re.compile(r"\[([A-Z_][A-Z0-9_]*)\]")
_VAR_RE = re.compile(r"\{@([A-Za-z_][A-Za-z0-9_]*)\}")
_OUTPUT_RE = re.compile(r"\{o\}")


def to_wsl_path(p: str | Path) -> str:
    s = str(p)

    if not s:
        return s
    if s.startswith("/"):
        return s

    m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/")
        return f"/mnt/{drive}/{rest}"

    return s.replace("\\", "/")


def find_static_path_refs(template: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in _PATH_RE.finditer(template)]


def find_list_ids(template: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []

    for m in _LIST_ID_RE.finditer(template):
        name = m.group(1)
        if name not in seen:
            seen.add(name)
            out.append(name)

    return out


def _shell_quote(value: str, *, windows: bool) -> str:
    if windows:
        return f'"{value}"'
    return "'" + value.replace("'", "'\\''") + "'"


def substitute(
    template: str,
    mapping: dict[str, str],
    *,
    list_mapping: dict[str, list[str]] | None = None,
    var_mapping: dict[str, str] | None = None,
    output_path: str | None = None,
    windows: bool = False,
) -> tuple[str, list[str]]:
    """
    expands {ID} {ID/rel/path} [ID] {@VAR} {o} placeholders with project values.
    returns (rendered, unknown_names), and windows flips [ID] quoting to cmd.exe rules
    """
    missing: list[str] = []
    list_mapping = list_mapping or {}
    var_mapping = var_mapping or {}

    def repl_path(m: re.Match[str]) -> str:
        key = m.group(1)
        rel = m.group(2)

        if key in mapping:
            base = mapping[key].rstrip("/")
            return f"{base}/{rel}"

        missing.append(key)
        return m.group(0)

    def repl_id(m: re.Match[str]) -> str:
        key = m.group(1)

        if key in mapping:
            return mapping[key]

        missing.append(key)
        return m.group(0)

    def repl_list(m: re.Match[str]) -> str:
        key = m.group(1)

        if key in list_mapping:
            paths = list_mapping[key] or []
            return " ".join(_shell_quote(p, windows=windows) for p in paths)

        missing.append(key)
        return m.group(0)

    def repl_var(m: re.Match[str]) -> str:
        key = m.group(1)

        if key in var_mapping:
            return str(var_mapping[key])

        missing.append(f"@{key}")
        return m.group(0)

    def repl_output(_m: re.Match[str]) -> str:
        if output_path is None:
            missing.append("o")
            return _m.group(0)
        return output_path

    # order matters: @var, path refs, list ids, plain ids, {o}
    rendered = _VAR_RE.sub(repl_var, template)
    rendered = _PATH_RE.sub(repl_path, rendered)
    rendered = _LIST_ID_RE.sub(repl_list, rendered)
    rendered = _ID_RE.sub(repl_id, rendered)
    rendered = _OUTPUT_RE.sub(repl_output, rendered)

    return rendered, missing
