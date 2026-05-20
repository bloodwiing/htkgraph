from __future__ import annotations

import dataclasses
import fnmatch
import hashlib
import json
import random
import re
import shutil
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path


_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _sanitize_segment(s: str) -> str:
    if not s:
        return "_"
    out = re.sub(r"[^A-Za-z0-9_]+", "_", s)
    return out or "_"


def node_path_for(label: str, name: str) -> str:
    return f"{label}.{name}" if label else name


def split_node_path(path: str) -> tuple[str, str]:
    if "." not in path:
        return "", path
    label, name = path.split(".", 1)
    return label, name


# ---- File ID rules ----

@dataclass
class FileIDRule:
    id: str
    pattern: str
    description: str = ""
    color: str = ""
    editor_allowed: bool = False

    def matches(self, filename: str) -> bool:
        return fnmatch.fnmatch(filename, self.pattern)


def _pattern_specificity(pattern: str) -> tuple[int, int]:
    wildcards = sum(1 for c in pattern if c in "*?[")
    return (wildcards, -len(pattern))


def _random_file_id_color() -> str:
    # lazy import to avoid circular: app.dialogs.color_picker_dialog imports from here
    from ..dialogs.color_picker_dialog import PASTELS
    return random.choice(PASTELS)


# ---- Command sets ----

class Interpreter:
    WSL_BASH    = "wsl-bash"
    WINDOWS_CMD = "windows-cmd"

    ALL: tuple[str, ...] = (WSL_BASH, WINDOWS_CMD)


@dataclass
class CommandSet:
    """
    shell command template with {ID} placeholders, nodes reference by id so renames stay safe
    """
    name: str
    body: str
    description: str = ""

    interpreter: str = Interpreter.WSL_BASH

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    # scheduler serialises sets sharing the same lock
    lock: str = ""

    use_global_prefix: bool = True
    use_global_suffix: bool = True

    def referenced_ids(self) -> list[str]:
        builtins = {"NODE_DIR", "NODE_NAME", "PROJECT_DIR", "SHARED_DIR"}
        found = re.findall(r"\{([A-Z_][A-Z0-9_]*)\}", self.body)

        seen: set[str] = set()
        result: list[str] = []
        for f in found:
            if f in builtins or f in seen:
                continue
            seen.add(f)
            result.append(f)
        return result

    def referenced_list_ids(self) -> list[str]:
        found = re.findall(r"\[([A-Z_][A-Z0-9_]*)\]", self.body)

        seen: set[str] = set()
        result: list[str] = []
        for f in found:
            if f not in seen:
                seen.add(f)
                result.append(f)
        return result

    def referenced_script_vars(self) -> list[str]:
        """
        per-node script vars as {@NAME}, the @ sigil keeps these out of shell expansion
        """
        found = re.findall(r"\{@([A-Za-z_][A-Za-z0-9_]*)\}", self.body)

        seen: set[str] = set()
        out: list[str] = []
        for f in found:
            if f not in seen:
                seen.add(f)
                out.append(f)
        return out


# ---- Nodes ----

class BuildState:
    NEW      = "new"
    QUEUED   = "queued"
    RUNNING  = "running"
    OK       = "ok"
    OK_STALE = "ok_stale"
    FAILED   = "failed"
    MANUAL   = "manual"

    RAN: frozenset[str] = frozenset({OK, OK_STALE, MANUAL})
    ACTIVE: frozenset[str] = frozenset({RUNNING, QUEUED})


class TestState:
    NONE    = "none"
    QUEUED  = "queued"
    RUNNING = "running"
    OK      = "ok"
    FAILED  = "failed"

    ACTIVE: frozenset[str] = frozenset({RUNNING, QUEUED})


def is_ran(node: Node) -> bool:
    return node.build_state in BuildState.RAN


def is_build_active(node: Node) -> bool:
    return node.build_state in BuildState.ACTIVE


def is_test_active(node: Node) -> bool:
    return node.test_state in TestState.ACTIVE


def is_active(node: Node) -> bool:
    return is_build_active(node) or is_test_active(node)


class NodeKind:
    BUILD        = "build"
    GROUP_OUTPUT = "group_output"
    SCRIPT       = "script"

    ALL: tuple[str, ...] = (BUILD, GROUP_OUTPUT, SCRIPT)


SCRIPT_OUTPUT_FILE_NAME = ".htkgraph_output.txt"


@dataclass
class Node:
    name: str

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    x: float = 0.0
    y: float = 0.0
    comment: str = ""

    command_set: str | None = None
    test_set: str | None = None

    build_state: str = BuildState.NEW
    test_state: str = TestState.NONE

    # not persisted, full transcript lives in .htkgraph_log.txt per node
    last_stdout: str = ""
    last_stderr: str = ""

    last_exit_code: int | None = None
    last_test_exit_code: int | None = None

    last_accuracy: float | None = None  # percent 0..100

    # seconds
    last_build_duration: float | None = None
    last_test_duration: float | None = None

    parent_ids: list[str] = field(default_factory=list)

    generated_files: list[str] = field(default_factory=list)

    # invisible to ID resolution
    test_generated_files: list[str] = field(default_factory=list)

    passthrough: bool = False

    label: str = ""

    kind: str = NodeKind.BUILD

    # {@NAME} substitution, doesn't leak into the shell unlike env_vars
    script_vars: dict[str, str] = field(default_factory=dict)
    env_vars: dict[str, str] = field(default_factory=dict)

    show_generated_preview: bool = False
    show_script_output: bool = True

    script: str = ""

    # "" -> Interpreter.WSL_BASH
    script_interpreter: str = ""

    use_global_prefix: bool = True
    use_global_suffix: bool = True

    script_lock: str = ""

    # also blocks descendants from running
    disabled: bool = False

    @property
    def path(self) -> str:
        return node_path_for(self.label, self.name)


# ---- comments / annotations ----

@dataclass
class Comment:
    """
    canvas annotation, w/h > 0 renders a rectangle, both 0 renders a plain text label
    """
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    text: str = ""
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    color: str = "#3a363f"


# ---- groups ----

@dataclass
class Group:
    """
    node group, empty display_name falls back to the registry key
    """
    color: str = ""
    description: str = ""
    display_name: str = ""


# ---- Project ----

PROJECT_FILE = "project.json"


_LABEL_PALETTE = [
    "#a16207", "#5b7d3a", "#8aa3b1", "#c19a6b", "#a04848",
    "#9a4f7e", "#7a8e6c", "#7a6c8e", "#8e7a6c", "#6c8e7a",
]


def _hash_label_color(label: str) -> str:
    h = int(hashlib.md5(label.encode("utf-8")).hexdigest()[:6], 16)
    return _LABEL_PALETTE[h % len(_LABEL_PALETTE)]


def _migrate_legacy_status(nd: dict) -> tuple[str, str]:
    """
    old single 'status' field -> (build_state, test_state) split
    """
    status = nd.get("status", BuildState.NEW)
    has_test_set = bool(nd.get("test_set"))
    has_acc = nd.get("last_accuracy") is not None

    if status == "new":
        return BuildState.NEW, TestState.NONE
    if status == "running":
        return BuildState.RUNNING, TestState.NONE
    if status == "queued":
        return BuildState.QUEUED, TestState.NONE
    if status == "failed":
        return BuildState.FAILED, TestState.NONE
    if status == "manual":
        return BuildState.MANUAL, TestState.NONE
    if status == "ok":
        return (
            BuildState.OK,
            TestState.OK if (has_test_set and has_acc) else TestState.NONE,
        )
    if status == "ok_stale":
        return (
            BuildState.OK_STALE,
            TestState.OK if (has_test_set and has_acc) else TestState.NONE,
        )
    if status == "testing":
        return BuildState.OK, TestState.RUNNING
    if status == "test_queued":
        return BuildState.OK, TestState.QUEUED
    if status == "test_failed":
        return BuildState.OK, TestState.FAILED

    return BuildState.NEW, TestState.NONE


def parse_accuracy(text: str) -> float | None:
    """
    parse '0.875' / '87.5' / '87.5%' -> 87.5, None on failure
    """
    if text is None:
        return None

    s = text.strip()
    if not s:
        return None

    has_pct = s.endswith("%")
    if has_pct:
        s = s[:-1].strip()

    try:
        v = float(s)
    except ValueError:
        return None

    if has_pct:
        return v
    if 0.0 <= v <= 1.0:
        return v * 100.0
    return v


class Project:
    GLOBAL_DIR_NAME = "_global"
    SHARED_DIR_NAME = "_shared"

    DEFAULT_IGNORE_PATTERNS = [
        ".htkgraph_build.sh",
        ".htkgraph_build.bat",
        ".htkgraph_test.sh",
        ".htkgraph_test.bat",
        ".htkgraph_run.sh",
        ".htkgraph_run.bat",
        ".htkgraph_accuracy.txt",
        ".htkgraph_output.txt",
        ".htkgraph_history",
        ".htkgraph_log.txt",
        ".htkgraph_preview.png",
        ".htkgraph_lock.json",
    ]

    NODE_LOG_FILENAME = ".htkgraph_log.txt"

    # max size of in-memory Node.last_stdout/stderr, full transcript still flushes to the per-node log file
    LIVE_OUTPUT_TAIL_LIMIT = 64 * 1024

    DEFAULT_EDIT_HISTORY_DEPTH = 50
    DEFAULT_RUN_HISTORY_DEPTH  = 3
    MAX_EDIT_HISTORY_DEPTH     = 500
    MAX_RUN_HISTORY_DEPTH      = 50

    # filename a test set should write its accuracy to, single line "0.875" / "87.5" / "87.5%"
    ACCURACY_FILE_NAME = ".htkgraph_accuracy.txt"

    SCRIPT_OUTPUT_FILE_NAME = SCRIPT_OUTPUT_FILE_NAME

    def __init__(self, root: Path):
        self.root: Path = Path(root)

        self.nodes: dict[str, Node] = {}
        self.file_ids: dict[str, FileIDRule] = {}
        self.command_sets: dict[str, CommandSet] = {}
        self.test_sets: dict[str, CommandSet] = {}

        # extra paths in the global pool, <project>/_global is always implicit
        self.global_paths: list[str] = []

        # ---- project settings (persisted) ----

        self.ignore_patterns: list[str] = list(self.DEFAULT_IGNORE_PATTERNS)

        self.global_dir_override: str | None = None
        self.shared_dir_override: str | None = None

        self.env_vars: dict[str, str] = {}
        self.path_append: list[str] = []

        # per-interpreter prefix/suffix injected by the runner around the user body
        self.script_prefix: dict[str, str] = {
            Interpreter.WSL_BASH:    "",
            Interpreter.WINDOWS_CMD: "",
        }
        self.script_suffix: dict[str, str] = {
            Interpreter.WSL_BASH:    "",
            Interpreter.WINDOWS_CMD: "",
        }

        # None = auto-detect (BOM sniff, fall back to UTF-8). Otherwise named codec is forced.
        self.output_encoding: str | None = None

        self.edit_history_depth: int = self.DEFAULT_EDIT_HISTORY_DEPTH
        self.run_history_depth: int = self.DEFAULT_RUN_HISTORY_DEPTH

        self.labels: dict[str, Group] = {}

        self.parallel_build_limit: int = 1
        self.parallel_test_limit: int = 1

        self.locks: list[str] = []

        self.external_editor: str = ""

        # files at or below this many bytes get an inline preview, larger files prompt for external editor
        self.preview_size_limit: int = 256 * 1024

        # user-defined bend points along dependency arrows, keyed by f"{parent_id}->{child_id}"
        self.edge_waypoints: dict[str, list[list[float]]] = {}

        self.comments: list[Comment] = []

        # last canvas viewport state, view_zoom None means "do a fit-all on load"
        self.view_center_x: float = 0.0
        self.view_center_y: float = 0.0
        self.view_zoom: float | None = None

    # ---- persistence ----

    @classmethod
    def load(cls, root: Path) -> Project:
        p = cls(root)
        pf = p.root / PROJECT_FILE

        if pf.exists():
            data = json.loads(pf.read_text(encoding="utf-8"))

            # folder renames triggered by sanitising name/label, applied after load so collisions resolve safely
            folder_migrations: list[tuple[str, str, str, str]] = []

            node_field_names = {f.name for f in dataclasses.fields(Node)}

            for nd in data.get("nodes", []):
                # drop unknown keys (forward-compat) and transient stdout/stderr (older saves bloated to tens of MB)
                clean = {
                    k: v for k, v in nd.items()
                    if k in node_field_names and k not in cls._UNPERSISTED_NODE_FIELDS
                }

                if "build_state" not in clean and "status" in nd:
                    bs, ts = _migrate_legacy_status(nd)
                    clean["build_state"] = bs
                    clean["test_state"] = ts

                # reconcile persisted 'name' (full path) with 'label', trust label when they disagree
                raw_name = clean.get("name", "") or ""
                lbl = clean.get("label", "") or ""
                pref, rest = split_node_path(raw_name)

                if pref and pref == lbl:
                    bare = rest
                elif pref and not lbl:
                    bare = rest
                else:
                    bare = rest if pref else raw_name

                pre_sanitise_bare = bare
                bare = _sanitize_segment(bare)
                clean["name"] = bare

                pre_sanitise_lbl = lbl
                if lbl:
                    clean["label"] = _sanitize_segment(lbl)

                final_lbl = clean.get("label", "") or ""
                if (
                    pre_sanitise_bare != bare
                    or pre_sanitise_lbl != final_lbl
                ):
                    folder_migrations.append((
                        pre_sanitise_lbl,
                        pre_sanitise_bare,
                        final_lbl,
                        bare,
                    ))

                n = Node(**clean)

                # previous session ended mid-run, demote so we don't think work is still in flight
                if n.build_state in BuildState.ACTIVE:
                    n.build_state = BuildState.FAILED
                    n.test_state = TestState.NONE
                elif n.test_state in TestState.ACTIVE:
                            n.test_state = TestState.NONE

                if n.kind == NodeKind.GROUP_OUTPUT:
                    n.build_state = BuildState.MANUAL
                    n.test_state = TestState.NONE

                # forward-compat: scripts saved as MANUAL lift back to NEW so the scheduler picks them up
                if (
                    n.kind == NodeKind.SCRIPT
                    and n.build_state == BuildState.MANUAL
                ):
                    n.build_state = BuildState.NEW

                p.nodes[n.id] = n

            for fd in data.get("file_ids", []):
                r = FileIDRule(**fd)
                if not (getattr(r, "color", "") or "").strip():
                    r.color = _random_file_id_color()
                p.file_ids[r.id] = r

            cmd_fields = {f.name for f in dataclasses.fields(CommandSet)}

            # ---- command sets / test sets ----

            # old project.json files keyed sets by name, new storage keys by CommandSet.id
            cmd_name_to_id: dict[str, str] = {}
            for cd in data.get("command_sets", []):
                c = CommandSet(**{k: v for k, v in cd.items() if k in cmd_fields})
                if c.name not in cmd_name_to_id:
                    cmd_name_to_id[c.name] = c.id
                p.command_sets[c.id] = c

            test_name_to_id: dict[str, str] = {}
            for td in data.get("test_sets", []):
                t = CommandSet(**{k: v for k, v in td.items() if k in cmd_fields})
                if t.name not in test_name_to_id:
                    test_name_to_id[t.name] = t.id
                p.test_sets[t.id] = t

            # migrate legacy name-based node refs to id-based, drop refs whose set no longer exists
            cmd_known_ids = set(p.command_sets.keys())
            test_known_ids = set(p.test_sets.keys())
            for n in p.nodes.values():
                if n.command_set and n.command_set not in cmd_known_ids:
                    n.command_set = cmd_name_to_id.get(n.command_set)
                if n.test_set and n.test_set not in test_known_ids:
                    n.test_set = test_name_to_id.get(n.test_set)

            p.global_paths = list(data.get("global_paths", []))

            cmt_fields = {f.name for f in dataclasses.fields(Comment)}
            for cd in data.get("comments", []) or []:
                p.comments.append(Comment(**{
                    k: v for k, v in cd.items() if k in cmt_fields
                }))

            settings = data.get("settings", {}) or {}

            ip = settings.get("ignore_patterns")
            if ip is not None:
                p.ignore_patterns = list(ip)

                # forward-compat: add internal-runtime defaults missing from older saves
                _internal = {
                    ".htkgraph_build.sh", ".htkgraph_build.bat",
                    ".htkgraph_test.sh",  ".htkgraph_test.bat",
                    ".htkgraph_output.txt",
                    ".htkgraph_preview.png",
                }
                for pat in _internal:
                    if pat not in p.ignore_patterns:
                        p.ignore_patterns.append(pat)

            p.global_dir_override = settings.get("global_dir_override")
            p.shared_dir_override = settings.get("shared_dir_override")
            p.env_vars = dict(settings.get("env_vars", {}) or {})
            p.path_append = list(settings.get("path_append", []) or [])

            # forward-compat: initialise both interpreter keys for any saved data omitting them
            sp = dict(settings.get("script_prefix", {}) or {})
            ss = dict(settings.get("script_suffix", {}) or {})
            for interp in (Interpreter.WSL_BASH, Interpreter.WINDOWS_CMD):
                sp.setdefault(interp, "")
                ss.setdefault(interp, "")
            p.script_prefix = sp
            p.script_suffix = ss

            # accept legacy {prefix: "#hex"} alongside the current {prefix: {color, description, display_name}}
            raw_labels = settings.get("labels", {}) or {}
            p.labels = {}
            for key, val in raw_labels.items():
                if isinstance(val, str):
                    p.labels[key] = Group(color=val)
                elif isinstance(val, dict):
                    p.labels[key] = Group(
                        color=str(val.get("color") or ""),
                        description=str(val.get("description") or ""),
                        display_name=str(val.get("display_name") or ""),
                    )
                else:
                    p.labels[key] = Group(color=_hash_label_color(key))

            oe = settings.get("output_encoding")
            p.output_encoding = oe if isinstance(oe, str) and oe else None

            try:
                p.edit_history_depth = int(settings.get(
                    "edit_history_depth", cls.DEFAULT_EDIT_HISTORY_DEPTH
                ))
            except (TypeError, ValueError):
                p.edit_history_depth = cls.DEFAULT_EDIT_HISTORY_DEPTH

            try:
                p.run_history_depth = int(settings.get(
                    "run_history_depth", cls.DEFAULT_RUN_HISTORY_DEPTH
                ))
            except (TypeError, ValueError):
                p.run_history_depth = cls.DEFAULT_RUN_HISTORY_DEPTH

            # clamp to sane bounds, projects shared between machines may import surprising values
            p.edit_history_depth = max(1, min(p.edit_history_depth, cls.MAX_EDIT_HISTORY_DEPTH))
            p.run_history_depth = max(0, min(p.run_history_depth, cls.MAX_RUN_HISTORY_DEPTH))

            try:
                p.parallel_build_limit = max(1, int(settings.get("parallel_build_limit", 1)))
            except (TypeError, ValueError):
                p.parallel_build_limit = 1

            try:
                p.parallel_test_limit = max(1, int(settings.get("parallel_test_limit", 1)))
            except (TypeError, ValueError):
                p.parallel_test_limit = 1

            raw_locks = settings.get("locks") or []
            if isinstance(raw_locks, list):
                seen_locks: set[str] = set()
                for ln in raw_locks:
                    name = str(ln).strip()
                    if not name or name in seen_locks:
                        continue
                    seen_locks.add(name)
                    p.locks.append(name)

            # forward-compat: auto-register locks named on sets/scripts but missing from settings
            for cs in list(p.command_sets.values()) + list(p.test_sets.values()):
                lk = (getattr(cs, "lock", "") or "").strip()
                if lk and lk not in p.locks:
                    p.locks.append(lk)
            for n in p.nodes.values():
                lk = (getattr(n, "script_lock", "") or "").strip()
                if lk and lk not in p.locks:
                    p.locks.append(lk)

            ext = settings.get("external_editor")
            p.external_editor = ext if isinstance(ext, str) else ""

            try:
                p.preview_size_limit = max(0, int(
                    settings.get("preview_size_limit", 256 * 1024)
                ))
            except (TypeError, ValueError):
                p.preview_size_limit = 256 * 1024

            view = data.get("view") or {}
            try:
                p.view_center_x = float(view.get("center_x", 0.0))
                p.view_center_y = float(view.get("center_y", 0.0))
            except (TypeError, ValueError):
                p.view_center_x = 0.0
                p.view_center_y = 0.0

            raw_zoom = view.get("zoom")
            if raw_zoom is None:
                p.view_zoom = None
            else:
                try:
                    p.view_zoom = float(raw_zoom)
                except (TypeError, ValueError):
                    p.view_zoom = None

            wp_raw = data.get("edge_waypoints") or {}
            wp_clean: dict[str, list[list[float]]] = {}
            if isinstance(wp_raw, dict):
                for k, pts in wp_raw.items():
                    if not isinstance(pts, list):
                        continue
                    cleaned: list[list[float]] = []
                    for pt in pts:
                        if isinstance(pt, (list, tuple)) and len(pt) == 2:
                            try:
                                cleaned.append([float(pt[0]), float(pt[1])])
                            except (TypeError, ValueError):
                                pass
                    if cleaned:
                        wp_clean[str(k)] = cleaned
            p.edge_waypoints = wp_clean

            # forward-compat: auto-add labels present on a node but missing from the registry
            for n in p.nodes.values():
                if n.label and n.label not in p.labels:
                    p.labels[n.label] = Group(color=_hash_label_color(n.label))

            # apply folder migrations, skip when destination exists to avoid destructive merges
            for old_lbl, old_bare, new_lbl, new_bare in folder_migrations:
                old_dir = p.root / old_lbl / old_bare if old_lbl else p.root / old_bare
                new_dir = p.root / new_lbl / new_bare if new_lbl else p.root / new_bare

                if old_dir == new_dir:
                    continue
                if not old_dir.exists():
                    continue
                if new_dir.exists():
                    continue

                try:
                    new_dir.parent.mkdir(parents=True, exist_ok=True)
                    old_dir.rename(new_dir)
                except OSError:
                    pass

            # clean up now-empty legacy label dirs left behind by sanitisation renames
            for old_lbl, _ob, _nl, _nb in folder_migrations:
                if not old_lbl:
                    continue
                old_label_dir = p.root / old_lbl
                if (old_label_dir.exists() and old_label_dir.is_dir()
                        and not any(old_label_dir.iterdir())):
                    try:
                        old_label_dir.rmdir()
                    except OSError:
                        pass
        else:
            p._seed_defaults()
            p.save()

        p.global_dir().mkdir(parents=True, exist_ok=True)
        p.shared_dir().mkdir(parents=True, exist_ok=True)

        return p

    _UNPERSISTED_NODE_FIELDS = ("last_stdout", "last_stderr")

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

        node_dicts: list[dict] = []
        for n in self.nodes.values():
            d = asdict(n)
            for k in self._UNPERSISTED_NODE_FIELDS:
                d.pop(k, None)

                d["name"] = n.path
            node_dicts.append(d)

        data = {
            "nodes":          node_dicts,
            "file_ids":       [asdict(r) for r in self.file_ids.values()],
            "command_sets":   [asdict(c) for c in self.command_sets.values()],
            "test_sets":      [asdict(c) for c in self.test_sets.values()],
            "global_paths":   list(self.global_paths),
            "comments":       [asdict(c) for c in self.comments],
            "edge_waypoints": {
                k: [list(pt) for pt in pts]
                for k, pts in self.edge_waypoints.items() if pts
            },
            "settings": {
                "ignore_patterns":      list(self.ignore_patterns),
                "global_dir_override":  self.global_dir_override,
                "shared_dir_override":  self.shared_dir_override,
                "env_vars":             dict(self.env_vars),
                "path_append":          list(self.path_append),
                "script_prefix":        dict(self.script_prefix),
                "script_suffix":        dict(self.script_suffix),
                "labels": {
                    k: {
                        "color":        g.color or "",
                        "description":  g.description or "",
                        "display_name": g.display_name or "",
                    }
                    for k, g in self.labels.items()
                },
                "output_encoding":      self.output_encoding,
                "edit_history_depth":   int(self.edit_history_depth),
                "run_history_depth":    int(self.run_history_depth),
                "parallel_build_limit": int(self.parallel_build_limit),
                "parallel_test_limit":  int(self.parallel_test_limit),
                "locks":                list(self.locks),
                "external_editor":      self.external_editor or "",
                "preview_size_limit":   int(self.preview_size_limit),
            },
            "view": {
                "center_x": float(self.view_center_x),
                "center_y": float(self.view_center_y),
                "zoom":     None if self.view_zoom is None else float(self.view_zoom),
            },
        }

        pf = self.root / PROJECT_FILE
        pf.write_text(json.dumps(data, indent=2), encoding="utf-8")

    # ---- configured paths ----

    def _resolve_override(self, raw: str | None, default_name: str) -> Path:
        if not raw:
            return self.root / default_name

        p = Path(raw)
        return p if p.is_absolute() else (self.root / p)

    def global_dir(self) -> Path:
        return self._resolve_override(self.global_dir_override, self.GLOBAL_DIR_NAME)

    def is_ignored(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name, pat) for pat in self.ignore_patterns)

    def resolve_static_path(
        self,
        prefix_id: str,
        rel: str,
        node: Node | None = None,
    ) -> Path | None:
        """
        resolve {PREFIX/rel} to a Path, None when prefix unknown or NODE_DIR needs a missing node
        """
        if prefix_id == "PROJECT_DIR":
            base = self.root
        elif prefix_id == "SHARED_DIR":
            base = self.shared_dir()
        elif prefix_id == "NODE_DIR":
            if node is None:
                return None
            base = self.node_dir(node)
        else:
            return None

        return (base / rel).resolve(strict=False)

    def _seed_defaults(self) -> None:
        seeds = [
            FileIDRule("MACROS_FILE", "macros", "HTK macros file"),
            FileIDRule("HMMDEFS", "hmmdefs", "HMM definitions"),
            FileIDRule("HMMLIST", "*.hmmlist", "HMM list / monophone list"),
            FileIDRule("TIEDLIST", "tiedlist", "Tied list (triphones)"),
            FileIDRule("HED_SCRIPT", "*.hed", "HHEd edit script"),
            FileIDRule("LED_SCRIPT", "*.led", "HLEd edit script"),
            FileIDRule("MLF", "*.mlf", "Master label file"),
            FileIDRule("TRAIN_SCP", "train.scp", "Training file list"),
            FileIDRule("TEST_SCP", "test.scp", "Testing file list"),
            FileIDRule("CONFIG", "config", "HTK config file"),
            FileIDRule("DICT", "*.dict", "Pronunciation dictionary"),
            FileIDRule("RESULT_TXT", "result.txt", "Recognition result"),
            FileIDRule("TIME_TXT", "time.txt", "Timing log"),
        ]
        for s in seeds:
            if not (s.color or "").strip():
                s.color = _random_file_id_color()
            self.file_ids[s.id] = s

        cmd_reestimate = CommandSet(
            name="HERest reestimation",
            description="Run one pass of HERest using parent macros/hmmdefs.",
            body=(
                "set -e\n"
                "cd {NODE_DIR}\n"
                "{ time HERest -C {CONFIG} -I {MLF} -t 250.0 150.0 1000.0 \\\n"
                "    -S {TRAIN_SCP} -H {MACROS_FILE} -H {HMMDEFS} \\\n"
                "    -M {NODE_DIR} {HMMLIST} ; } 2> time.txt\n"
            ),
        )
        cmd_make_tri = CommandSet(
            name="Make triphones (HHEd)",
            description="Apply a .hed script to monophone HMMs to make triphones.",
            body=(
                "set -e\n"
                "cd {NODE_DIR}\n"
                "{ time HHEd -H {MACROS_FILE} -H {HMMDEFS} \\\n"
                "    -M {NODE_DIR} {HED_SCRIPT} {HMMLIST} ; } 2> time.txt\n"
            ),
        )
        cmd_recognize = CommandSet(
            name="HVite recognition",
            description="Run HVite using parent models, output result.txt.",
            body=(
                "set -e\n"
                "cd {NODE_DIR}\n"
                "{ time HVite -C {CONFIG} -H {MACROS_FILE} -H {HMMDEFS} \\\n"
                "    -S {TEST_SCP} -i recout.mlf -w wdnet \\\n"
                "    {DICT} {HMMLIST} ; } 2> time.txt\n"
                "HResults -I {MLF} {HMMLIST} recout.mlf > result.txt\n"
            ),
        )
        for c in (cmd_reestimate, cmd_make_tri, cmd_recognize):
            self.command_sets[c.id] = c

    # ---- node helpers ----

    RESERVED_LABELS = frozenset({
        "", "unlabeled",
        GLOBAL_DIR_NAME, SHARED_DIR_NAME,
    })

    @classmethod
    def validate_label(cls, label: str) -> None:
        if not label:
            raise ValueError("Label cannot be empty (use 'no label' instead).")
        if not _NAME_RE.fullmatch(label):
            raise ValueError("Group name may only contain letters, digits and underscores.")
        if label.lower() in {n.lower() for n in cls.RESERVED_LABELS}:
            raise ValueError(f"'{label}' is a reserved name and cannot be used as a label.")

    @classmethod
    def validate_name(cls, name: str) -> None:
        if not name:
            raise ValueError("Name cannot be empty.")
        if not _NAME_RE.fullmatch(name):
            raise ValueError("Name may only contain letters, digits and underscores.")

    def labels_in_use(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []

        for n in self.nodes.values():
            if n.label and n.label not in seen:
                seen.add(n.label)
                out.append(n.label)

        return sorted(out, key=str.lower)

    def label_color(self, label: str) -> str:
        g = self.labels.get(label)
        if g is not None and (g.color or "").strip():
            return g.color
        return _hash_label_color(label or "")

    def label_display_name(self, label: str) -> str:
        g = self.labels.get(label)
        if g is not None and (g.display_name or "").strip():
            return g.display_name
        return label or ""

    def label_description(self, label: str) -> str:
        g = self.labels.get(label)
        return (g.description if g is not None else "") or ""

    def runtime_build_set_for(self, node: Node) -> CommandSet | None:
        """
        build-phase CommandSet, script nodes get a synthetic ephemeral set from their inline script
        """
        if node.kind == NodeKind.SCRIPT:
            body = (node.script or "").strip()
            if not body:
                return None

            interp = node.script_interpreter or Interpreter.WSL_BASH

            # per-node id so concurrent script runs don't alias, script_lock forwards so scheduler gates it
            lock = (getattr(node, "script_lock", "") or "").strip()
            return CommandSet(
                name=f"(inline script - {node.name})",
                body=node.script,
                interpreter=interp,
                id=f"__script_{node.id}",
                lock=lock,
            )

        if not node.command_set:
            return None

        return self.command_sets.get(node.command_set)

    def add_label(
        self,
        name: str,
        color: str | None = None,
        *,
        description: str = "",
        display_name: str = "",
    ) -> None:
        self.validate_label(name)

        if name in self.labels:
            raise ValueError(f"Label '{name}' already exists.")

        for n in self.nodes.values():
            if not n.label and n.name == name:
                raise ValueError(
                    f"Cannot create label '{name}' - an unlabeled node already has that name."
                )

        self.labels[name] = Group(
            color=color or _hash_label_color(name),
            description=description or "",
            display_name=display_name or "",
        )

    def rename_label(self, old: str, new: str) -> None:
        if old == new:
            return

        if old not in self.labels:
            raise ValueError(f"Label '{old}' does not exist.")
        self.validate_label(new)
        if new in self.labels:
            raise ValueError(f"Label '{new}' already exists.")

        for n in self.nodes.values():
            if not n.label and n.name == new:
                raise ValueError(
                    f"Cannot rename to '{new}' - an unlabeled node already has that name."
                )

        busy: list[str] = []
        for n in self.nodes.values():
            if n.label != old:
                continue
            busy.extend(self._busy_label_blockers(n.id))

        if busy:
            seen: set[str] = set()
            uniq = [b for b in busy if not (b in seen or seen.add(b))]
            shown = ", ".join(uniq[:5])
            extra = f" (+{len(uniq) - 5} more)" if len(uniq) > 5 else ""
            raise ValueError(
                "Cannot rename group while a node in it (or downstream "
                f"of it) is running: {shown}{extra}."
            )

        info = self.labels.pop(old)
        self.labels[new] = info

        for n in list(self.nodes.values()):
            if n.label == old:
                self.set_node_label(n.id, new)

    def remove_label(self, name: str) -> list[str]:
        """
        drops a group, build members become ungrouped, group-output members are deleted.
        pre-flight raises if any build member has nowhere to land, returns the deleted group-output ids
        """
        if name not in self.labels:
            return []

        # ---- pre-flight ----

        used_pairs: set[tuple[str, str]] = set()
        for o in self.nodes.values():
            if o.label == name:
                continue
            used_pairs.add((o.label, o.name))

        unmoveable: list[str] = []
        for n in list(self.nodes.values()):
            if n.label != name or n.kind == NodeKind.GROUP_OUTPUT:
                continue

            picked: str | None = None
            for cand in self._candidate_names_for_regroup(n, ""):
                # an unlabeled name can't equal an existing group prefix (other than the one being deleted)
                clashes_with_label = any(
                    o.label and o.label == cand and o.label != name
                    for o in self.nodes.values()
                )
                if clashes_with_label:
                    continue
                if ("", cand) in used_pairs:
                    continue
                picked = cand
                break

            if picked is None:
                unmoveable.append(n.path)
            else:
                used_pairs.add(("", picked))

        if unmoveable:
            shown = ", ".join(unmoveable[:5])
            extra = f" (+{len(unmoveable) - 5} more)" if len(unmoveable) > 5 else ""
            raise ValueError(
                f"Cannot delete group '{name}' - these node(s) would "
                f"have nowhere to land in the ungrouped namespace "
                f"after every prefix-retry candidate is taken: "
                f"{shown}{extra}. Free up the colliding name(s) and try again."
            )

        # ---- apply ----

        deleted: list[str] = []
        for n in list(self.nodes.values()):
            if n.label != name:
                continue
            if n.kind == NodeKind.GROUP_OUTPUT:
                self.remove_node(n.id, delete_folder=False)
                deleted.append(n.id)
            else:
                self.set_node_label(n.id, "", auto_rename=True)

        del self.labels[name]
        return deleted

    def set_label_color(self, name: str, color: str) -> None:
        if name not in self.labels:
            raise ValueError(f"Label '{name}' does not exist.")
        self.labels[name].color = color

    def set_label_display_name(self, name: str, display_name: str) -> None:
        if name not in self.labels:
            raise ValueError(f"Label '{name}' does not exist.")
        self.labels[name].display_name = (display_name or "").strip()

    def set_label_description(self, name: str, description: str) -> None:
        if name not in self.labels:
            raise ValueError(f"Label '{name}' does not exist.")
        self.labels[name].description = description or ""

    def node_dir(self, node: Node) -> Path:
        # group-output nodes have no folder, fall back to the project root
        if node.kind == NodeKind.GROUP_OUTPUT:
            return self.root
        if node.label:
            return self.root / node.label / node.name
        return self.root / node.name

    def shared_dir(self) -> Path:
        return self._resolve_override(self.shared_dir_override, self.SHARED_DIR_NAME)

    def _check_name_collision(self, name: str, label: str, exclude_id: str = "") -> None:
        """
        rejects (label, name) clashes, same name in different groups is fine but unlabeled == group prefix is not
        """
        for o in self.nodes.values():
            if o.id == exclude_id:
                continue
            if o.label == label and o.name == name:
                pretty = node_path_for(label, name)
                raise ValueError(f"Node path '{pretty}' already exists.")

        if not label:
            for o in self.nodes.values():
                if o.id == exclude_id:
                    continue
                if o.label and o.label == name:
                    raise ValueError(
                        f"Cannot use '{name}' as a node name - it is already a label."
                    )
        else:
            for o in self.nodes.values():
                if o.id == exclude_id:
                    continue
                if not o.label and o.name == label:
                    raise ValueError(
                        f"Cannot use '{label}' as a label - an unlabeled node already has that name."
                    )

    def add_node(self, node: Node) -> None:
        if node.kind == NodeKind.GROUP_OUTPUT and not node.label:
            raise ValueError("Group resource nodes must belong to a group.")

        if node.label:
            self.validate_label(node.label)
        self.validate_name(node.name)
        self._check_name_collision(node.name, node.label, exclude_id=node.id)

        self.nodes[node.id] = node

        if node.kind != NodeKind.GROUP_OUTPUT:
            self.node_dir(node).mkdir(parents=True, exist_ok=True)

    def remove_node(self, node_id: str, delete_folder: bool = False) -> None:
        n = self.nodes.pop(node_id, None)
        if n is None:
            return

        for other in self.nodes.values():
            other.parent_ids = [p for p in other.parent_ids if p != node_id]

        stale = [
            k for k in self.edge_waypoints
            if k.startswith(f"{node_id}->") or k.endswith(f"->{node_id}")
        ]
        for k in stale:
            self.edge_waypoints.pop(k, None)

        if delete_folder and n.kind != NodeKind.GROUP_OUTPUT:
            d = self.node_dir(n)
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)

            if n.label:
                label_dir = self.root / n.label
                if (label_dir.exists() and label_dir.is_dir()
                        and not any(label_dir.iterdir())):
                    try:
                        label_dir.rmdir()
                    except OSError:
                        pass

    def rename_node(self, node_id: str, new_name: str) -> None:
        n = self.nodes[node_id]
        if n.name == new_name:
            return

        self.validate_name(new_name)
        self._check_name_collision(new_name, n.label, exclude_id=node_id)

        old_dir = self.node_dir(n)
        n.name = new_name
        new_dir = self.node_dir(n)
        new_dir.parent.mkdir(parents=True, exist_ok=True)

        if old_dir.exists() and not new_dir.exists():
            old_dir.rename(new_dir)
        else:
            new_dir.mkdir(parents=True, exist_ok=True)

    def _busy_label_blockers(self, node_id: str) -> list[str]:
        n = self.nodes.get(node_id)
        if n is None:
            return []

        out: list[str] = []
        if is_active(n):
            out.append(n.name)
        for d in self.descendants_of(node_id):
            if is_active(d):
                out.append(d.name)

        return out

    REGROUP_RENAME_RETRIES = 5

    def _candidate_names_for_regroup(self, node: Node, new_label: str) -> list[str]:
        """
        ordered fallback names when moving to new_label.
        had a group: bare, then old-prefix-prepended (foo_bar, foo_foo_bar, ...).
        no group: numeric suffixes (bar, bar_2, bar_3, ...)
        """
        out: list[str] = [node.name]
        old_label = node.label

        if old_label:
            cur = node.name
            for _ in range(self.REGROUP_RENAME_RETRIES):
                cur = f"{old_label}_{cur}"
                out.append(cur)
        else:
            for i in range(2, self.REGROUP_RENAME_RETRIES + 2):
                out.append(f"{node.name}_{i}")

        seen: set[str] = set()
        deduped: list[str] = []
        for c in out:
            if c not in seen:
                seen.add(c)
                deduped.append(c)

        return deduped[: self.REGROUP_RENAME_RETRIES + 1]

    def set_node_label(
        self,
        node_id: str,
        new_label: str,
        *,
        auto_rename: bool = False,
    ) -> str:
        """
        changes a node's group ("" clears it) and moves the folder.
        auto_rename picks the first free candidate from _candidate_names_for_regroup on collision.
        returns the final bare name
        """
        n = self.nodes[node_id]
        if n.label == new_label:
            return n.name

        if n.kind == NodeKind.GROUP_OUTPUT and not new_label:
            raise ValueError(
                "Group resource nodes must belong to a group. Delete the "
                "node or assign it a different group instead."
            )

        busy = self._busy_label_blockers(node_id)
        if busy:
            names = ", ".join(busy[:5])
            extra = f" (+{len(busy) - 5} more)" if len(busy) > 5 else ""
            raise ValueError(
                "Cannot change group while this node or one of its "
                f"descendants is running: {names}{extra}. Wait for "
                "them to finish (or cancel them) and try again."
            )

        if new_label:
            self.validate_label(new_label)

        if auto_rename:
            picked: str | None = None
            for cand in self._candidate_names_for_regroup(n, new_label):
                try:
                    self._check_name_collision(cand, new_label, exclude_id=node_id)
                except ValueError:
                    continue
                picked = cand
                break

            if picked is None:
                raise ValueError(
                    f"Cannot move '{n.name}' to "
                    f"'{new_label or '(ungrouped)'}' - every fallback "
                    f"name is already taken. Pick a different group "
                    f"or rename the node first."
                )
            target_name = picked
        else:
            self._check_name_collision(n.name, new_label, exclude_id=node_id)
            target_name = n.name

        old_dir = self.node_dir(n)
        old_label = n.label
        n.label = new_label
        n.name = target_name

        new_dir = self.node_dir(n)
        new_dir.parent.mkdir(parents=True, exist_ok=True)

        if old_dir.exists() and not new_dir.exists():
            old_dir.rename(new_dir)
        else:
            new_dir.mkdir(parents=True, exist_ok=True)

        if old_label:
            old_label_dir = self.root / old_label
            if (old_label_dir.exists() and old_label_dir.is_dir()
                    and not any(old_label_dir.iterdir())):
                try:
                    old_label_dir.rmdir()
                except OSError:
                    pass

        return target_name

    # ---- locks ----

    def add_lock(self, name: str) -> None:
        n = (name or "").strip()
        if not n:
            raise ValueError("Lock name cannot be empty.")
        if n in self.locks:
            raise ValueError(f"Lock '{n}' already exists.")
        self.locks.append(n)

    def remove_lock(self, name: str) -> None:
        if name not in self.locks:
            return

        self.locks.remove(name)

        for cs in list(self.command_sets.values()) + list(self.test_sets.values()):
            if getattr(cs, "lock", "") == name:
                cs.lock = ""

        for n in self.nodes.values():
            if getattr(n, "script_lock", "") == name:
                n.script_lock = ""

    def rename_lock(self, old: str, new: str) -> None:
        new = (new or "").strip()
        if not new:
            raise ValueError("Lock name cannot be empty.")
        if old not in self.locks:
            raise ValueError(f"Lock '{old}' does not exist.")
        if new == old:
            return
        if new in self.locks:
            raise ValueError(f"Lock '{new}' already exists.")

        self.locks[self.locks.index(old)] = new

        for cs in list(self.command_sets.values()) + list(self.test_sets.values()):
            if getattr(cs, "lock", "") == old:
                cs.lock = new

        for n in self.nodes.values():
            if getattr(n, "script_lock", "") == old:
                n.script_lock = new

    def lock_for_set(self, set_id: str | None) -> str:
        if not set_id:
            return ""

        cs = self.command_sets.get(set_id) or self.test_sets.get(set_id)
        if cs is None:
            return ""

        return (getattr(cs, "lock", "") or "").strip()

    # ---- file scanning ----

    def effective_build_generated_names(self, node: Node) -> set[str]:
        """
        build-generated filenames, including new files since the pre-snapshot during an in-flight build
        """
        out: set[str] = set(node.generated_files or [])

        if node.build_state == BuildState.RUNNING:
            pre = getattr(node, "runtime_pre_snapshot", None)
            if pre is not None:
                out |= self.snapshot_filenames(node) - pre

        return out

    def effective_test_generated_names(self, node: Node) -> set[str]:
        out: set[str] = set(node.test_generated_files or [])

        if node.test_state == TestState.RUNNING:
            pre = getattr(node, "runtime_pre_snapshot", None)
            if pre is not None:
                out |= self.snapshot_filenames(node) - pre

        return out

    def effective_generated_names(self, node: Node) -> set[str]:
        return (
            self.effective_build_generated_names(node)
            | self.effective_test_generated_names(node)
        )

    def list_files(
        self,
        node: Node,
        include_ignored: bool = False,
        exclude_generated: bool = False,
        exclude_build_generated: bool = False,
        exclude_test_generated: bool = False,
    ) -> list[Path]:
        if node.kind == NodeKind.GROUP_OUTPUT:
            return []

        d = self.node_dir(node)
        if not d.exists():
            return []

        files = [p for p in d.iterdir() if p.is_file()]
        if not include_ignored:
            files = [p for p in files if not self.is_ignored(p.name)]

        # exclude_generated is the legacy 'both' option, the more granular flags compose with it
        skip: set[str] = set()
        if exclude_generated:
            skip |= self.effective_generated_names(node)
        if exclude_build_generated:
            skip |= self.effective_build_generated_names(node)
        if exclude_test_generated:
            skip |= self.effective_test_generated_names(node)

        if skip:
            files = [p for p in files if p.name not in skip]

        return sorted(files)

    def list_generated_files(self, node: Node) -> list[Path]:
        d = self.node_dir(node)
        if not d.exists():
            return []

        out: list[Path] = []
        for name in self.effective_generated_names(node):
            p = d / name
            if p.is_file():
                out.append(p)

        return sorted(out)

    def list_build_generated_files(self, node: Node) -> list[Path]:
        d = self.node_dir(node)
        if not d.exists():
            return []
        
        return sorted(
            d / nm for nm in self.effective_build_generated_names(node)
            if (d / nm).is_file()
        )

    def list_test_generated_files(self, node: Node) -> list[Path]:
        d = self.node_dir(node)
        if not d.exists():
            return []
        
        return sorted(
            d / nm for nm in self.effective_test_generated_names(node)
            if (d / nm).is_file()
        )

    def snapshot_filenames(self, node: Node) -> set[str]:
        d = self.node_dir(node)
        if not d.exists():
            return set()
        
        return {
            p.name for p in d.iterdir()
            if p.is_file() and not self.is_ignored(p.name)
        }

    def reset_node(self, node_id: str) -> int:
        """
        deletes every file the node produced (build + test) and clears run state, manual files untouched
        """
        n = self.nodes.get(node_id)
        if n is None:
            return 0

        d = self.node_dir(n)
        removed = 0

        for name in list(n.generated_files) + list(n.test_generated_files or []):
            p = d / name
            try:
                if p.is_file():
                    p.unlink()
                    removed += 1
            except OSError:
                pass

        acc = d / self.ACCURACY_FILE_NAME
        if acc.is_file():
            try:
                acc.unlink()
            except OSError:
                pass

        n.generated_files = []
        n.test_generated_files = []
        n.last_stdout = ""
        n.last_stderr = ""
        n.last_exit_code = None
        n.last_test_exit_code = None
        n.last_accuracy = None
        n.last_build_duration = None
        n.last_test_duration = None

        # NEW for runnable kinds so 'Run unran parents' picks it up again, MANUAL otherwise
        if n.kind == NodeKind.SCRIPT:
            n.build_state = BuildState.NEW
        elif n.command_set:
            n.build_state = BuildState.NEW
        else:
            n.build_state = BuildState.MANUAL

        n.test_state = TestState.NONE
        return removed

    def reset_test_only(self, node_id: str) -> int:
        """
        clears test-generated files + test metadata so test can re-run without nuking build outputs
        """
        n = self.nodes.get(node_id)
        if n is None:
            return 0

        d = self.node_dir(n)
        removed = 0

        for name in list(n.test_generated_files or []):
            p = d / name
            try:
                if p.is_file():
                    p.unlink()
                    removed += 1
            except OSError:
                pass

        acc = d / self.ACCURACY_FILE_NAME
        if acc.is_file():
            try:
                acc.unlink()
                removed += 1
            except OSError:
                pass

        n.test_generated_files = []
        n.last_accuracy = None
        n.last_test_exit_code = None
        n.last_test_duration = None
        n.test_state = TestState.NONE

        return removed

    def _file_owned_by_rule(self, filename: str, rule: FileIDRule) -> bool:
        """
        specificity-aware rule.matches, loses to strictly more specific patterns but ties still match
        """
        if not rule.matches(filename):
            return False

        rule_spec = _pattern_specificity(rule.pattern)
        for other in self.file_ids.values():
            if other.id == rule.id:
                continue
            if not other.matches(filename):
                continue
            if _pattern_specificity(other.pattern) < rule_spec:
                return False

        return True

    def files_by_id(self, node: Node) -> dict[str, list[Path]]:
        """
        {file_id: [matching files]}, each file goes to at most one ID (the most specific pattern)
        """
        out: dict[str, list[Path]] = {}
        files = self.list_files(node)

        for rule in self.file_ids.values():
            matched = [p for p in files if self._file_owned_by_rule(p.name, rule)]
            if matched:
                out[rule.id] = matched

        return out

    def list_global_files(self) -> list[Path]:
        """
        project-global resources, <project>/_global plus self.global_paths (dirs recursed one level)
        """
        out: list[Path] = []
        seen: set[Path] = set()

        roots: list[Path] = [self.global_dir()]
        for raw in self.global_paths:
            p = Path(raw)
            if not p.is_absolute():
                p = (self.root / p).resolve()
            roots.append(p)

        for r in roots:
            if not r.exists():
                continue

            if r.is_file():
                if self.is_ignored(r.name):
                    continue
                
                rp = r.resolve()
                if rp not in seen:
                    seen.add(rp)
                    out.append(rp)

            elif r.is_dir():
                for child in sorted(r.iterdir()):
                    if child.is_file() and not self.is_ignored(child.name):
                        rp = child.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            out.append(rp)

        return out

    def resolve_id_in_dependencies(
        self,
        node: Node,
        file_id: str,
        *,
        phase: str = "build",
    ) -> Path | None:
        """
        first file matching file_id reachable from node.
        order: self -> parents (through passthrough/group) -> group pool -> globals.
        phase="test" lets build-generated files count as test input, "build" excludes all generated
        """
        rule = self.file_ids.get(file_id)
        if rule is None:
            return None

        if phase == "test":
            self_files = self.list_files(node, exclude_test_generated=True)
        else:
            self_files = self.list_files(node, exclude_generated=True)

        for p in self_files:
            if self._file_owned_by_rule(p.name, rule):
                return p

        visited: set[str] = {node.id}

        def walk(parent_ids: list[str]) -> Path | None:
            for pid in parent_ids:
                if pid in visited:
                    continue
                visited.add(pid)

                parent = self.nodes.get(pid)
                if parent is None:
                    continue

                for p in self.list_files(parent):
                    if self._file_owned_by_rule(p.name, rule):
                        return p

                if parent.passthrough or parent.kind == NodeKind.GROUP_OUTPUT:
                    found = walk(parent.parent_ids)
                    if found is not None:
                        return found

            return None

        found = walk(node.parent_ids)
        if found is not None:
            return found

        # group pool: nodes tagged with the same group share a virtual pool from group-output parents
        if node.label and node.kind != NodeKind.GROUP_OUTPUT:
            for g in self.nodes.values():
                if (
                    g.kind == NodeKind.GROUP_OUTPUT
                    and g.label == node.label
                    and g.id != node.id
                ):
                    found = walk(g.parent_ids)
                    if found is not None:
                        return found

        for p in self.list_global_files():
            if self._file_owned_by_rule(p.name, rule):
                return p

        return None

    def resolve_id_origin(
        self,
        node: Node,
        file_id: str,
        *,
        phase: str = "build",
    ) -> Node | None:
        """
        first non-passthrough ancestor supplying file_id, None for self / group / global / unknown
        """
        rule = self.file_ids.get(file_id)
        if rule is None:
            return None

        if phase == "test":
            self_files = self.list_files(node, exclude_test_generated=True)
        else:
            self_files = self.list_files(node, exclude_generated=True)

        if any(self._file_owned_by_rule(p.name, rule) for p in self_files):
            return None

        visited: set[str] = {node.id}

        def walk(parent_ids: list[str]) -> Node | None:
            for pid in parent_ids:
                if pid in visited:
                    continue
                visited.add(pid)

                parent = self.nodes.get(pid)
                if parent is None:
                    continue

                if any(self._file_owned_by_rule(p.name, rule)
                       for p in self.list_files(parent)):
                    return parent

                if parent.passthrough or parent.kind == NodeKind.GROUP_OUTPUT:
                    found = walk(parent.parent_ids)
                    if found is not None:
                        return found

            return None

        found = walk(node.parent_ids)
        if found is not None:
            return found

        if node.label and node.kind != NodeKind.GROUP_OUTPUT:
            for g in self.nodes.values():
                if (
                    g.kind == NodeKind.GROUP_OUTPUT
                    and g.label == node.label
                    and g.id != node.id
                ):
                    found = walk(g.parent_ids)
                    if found is not None:
                        return found

        return None

    def resolve_id_source(
        self,
        node: Node,
        file_id: str,
        *,
        phase: str = "build",
    ) -> str | None:
        """
        which layer supplies file_id: "self", "parent", "group", "global", or None
        """
        rule = self.file_ids.get(file_id)
        if rule is None:
            return None

        if phase == "test":
            self_files = self.list_files(node, exclude_test_generated=True)
        else:
            self_files = self.list_files(node, exclude_generated=True)

        if any(self._file_owned_by_rule(p.name, rule) for p in self_files):
            return "self"

        visited: set[str] = {node.id}

        def walk(parent_ids: list[str]) -> bool:
            for pid in parent_ids:
                if pid in visited:
                    continue
                visited.add(pid)

                parent = self.nodes.get(pid)
                if parent is None:
                    continue

                if any(self._file_owned_by_rule(p.name, rule)
                       for p in self.list_files(parent)):
                    return True

                if parent.passthrough or parent.kind == NodeKind.GROUP_OUTPUT:
                    if walk(parent.parent_ids):
                        return True

            return False

        if walk(node.parent_ids):
            return "parent"

        if node.label and node.kind != NodeKind.GROUP_OUTPUT:
            for g in self.nodes.values():
                if (
                    g.kind == NodeKind.GROUP_OUTPUT
                    and g.label == node.label
                    and g.id != node.id
                ):
                    # fresh visited set per group resource so parents of one don't shadow another's
                    if walk(g.parent_ids):
                        return "group"

        for p in self.list_global_files():
            if self._file_owned_by_rule(p.name, rule):
                return "global"

        return None

    def resolve_id_all(
        self,
        node: Node,
        file_id: str,
        *,
        phase: str = "build",
    ) -> list[Path]:
        """
        every match of file_id from the first source in the chain, backs [ID] -> space-separated paths
        """
        rule = self.file_ids.get(file_id)
        if rule is None:
            return []

        if phase == "test":
            self_files = self.list_files(node, exclude_test_generated=True)
        else:
            self_files = self.list_files(node, exclude_generated=True)

        matches = [p for p in self_files if self._file_owned_by_rule(p.name, rule)]
        if matches:
            return matches

        visited: set[str] = {node.id}

        def walk(parent_ids: list[str]) -> list[Path]:
            for pid in parent_ids:
                if pid in visited:
                    continue
                visited.add(pid)

                parent = self.nodes.get(pid)
                if parent is None:
                    continue

                files = self.list_files(parent)
                m = [p for p in files if self._file_owned_by_rule(p.name, rule)]
                if m:
                    return m

                if parent.passthrough or parent.kind == NodeKind.GROUP_OUTPUT:
                    got = walk(parent.parent_ids)
                    if got:
                        return got

            return []

        m = walk(node.parent_ids)
        if m:
            return m

        if node.label and node.kind != NodeKind.GROUP_OUTPUT:
            for g in self.nodes.values():
                if (
                    g.kind == NodeKind.GROUP_OUTPUT
                    and g.label == node.label
                    and g.id != node.id
                ):
                    m = walk(g.parent_ids)
                    if m:
                        return m

        return [
            p for p in self.list_global_files()
            if self._file_owned_by_rule(p.name, rule)
        ]

    # ---- run-state helpers ----

    @staticmethod
    def is_ran(node: Node) -> bool:
        return is_ran(node)

    def children_of(self, node_id: str) -> list[Node]:
        return [n for n in self.nodes.values() if node_id in n.parent_ids]

    def descendants_of(self, node_id: str) -> list[Node]:
        out: list[Node] = []
        seen: set[str] = {node_id}
        frontier = [c.id for c in self.children_of(node_id)]

        while frontier:
            nxt: list[str] = []
            for nid in frontier:
                if nid in seen:
                    continue
                seen.add(nid)
                n = self.nodes.get(nid)
                if n is None:
                    continue
                out.append(n)
                for c in self.children_of(nid):
                    if c.id not in seen:
                        nxt.append(c.id)
            frontier = nxt

        return out

    def parent_data_available(self, parent_node: Node) -> bool:
        """
        ran nodes contribute directly, passthrough/group nodes forward their own parents' data
        """
        seen: set[str] = set()

        def walk(n: Node) -> bool:
            if n.id in seen:
                return False
            seen.add(n.id)

            # ran exception: passthrough nodes with no script don't count as a data source on their own
            if is_ran(n) and not (n.passthrough and n.build_state == BuildState.MANUAL):
                return True

            parents_available: list[bool] = []
            if n.passthrough or n.kind == NodeKind.GROUP_OUTPUT:
                for pid in n.parent_ids:
                    p = self.nodes.get(pid)
                    if p is not None:
                        parents_available.append(walk(p))

            return all(parents_available)

        return walk(parent_node)

    def mark_descendants_stale(self, node_id: str) -> list[str]:
        """
        demotes OK descendants to OK_STALE (only OK is demoted), returns the ids that changed
        """
        changed: list[str] = []
        for d in self.descendants_of(node_id):
            if d.build_state == BuildState.OK:
                d.build_state = BuildState.OK_STALE
                changed.append(d.id)
        return changed

    def mark_self_and_descendants_stale(self, node_id: str) -> list[str]:
        changed = self.mark_descendants_stale(node_id)

        n = self.nodes.get(node_id)
        if n is not None and n.build_state == BuildState.OK:
            n.build_state = BuildState.OK_STALE
            changed.append(node_id)

        return changed

    # ---- edges ----

    def set_parents(self, node_id: str, parent_ids: list[str]) -> None:
        node = self.nodes[node_id]

        for pid in parent_ids:
            if self._would_create_cycle(node_id, pid):
                raise ValueError("Adding this dependency would create a cycle.")

        node.parent_ids = list(parent_ids)

    def _would_create_cycle(self, child_id: str, new_parent_id: str) -> bool:
        if child_id == new_parent_id:
            return True

        stack = [new_parent_id]
        seen: set[str] = set()

        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)

            if cur == child_id:
                return True

            n = self.nodes.get(cur)
            if n:
                stack.extend(n.parent_ids)

        return False
