"""
streaming .htkproj.zip export / import - never materialises payloads in memory
"""
from __future__ import annotations

import dataclasses
import json
import re
import shutil
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .model import (
    Project,
    Node,
    Comment,
    CommandSet,
    FileIDRule,
    Group,
    PROJECT_FILE,
    split_node_path,
    node_path_for,
    _sanitize_segment,
    BuildState,
    Interpreter,
    NodeKind,
    TestState,
)
from . import run_history as _run_history


ARCHIVE_VERSION = 1
ARCHIVE_KIND = "htkgraph_project_export"
MANIFEST_NAME = "manifest.json"


class ProgressReporter:
    """
    two-bar progress hook - begin(total_stages), stage(label, total), tick(item)
    """

    def begin(self, total_stages: int) -> None:
        return None

    def stage(self, label: str, total_items: int = 0) -> None:
        return None

    def tick(self, item_name: str = "") -> None:
        return None

    def done(self) -> None:
        return None


_NULL_REPORTER = ProgressReporter()


def _count_files_in_dir(
    path: Path,
    skip_first_segment: set[str] | None = None,
    ignore_pred: Callable[[str], bool] | None = None,
) -> int:
    if not path.exists() or not path.is_dir():
        return 0

    skip = skip_first_segment or set()
    n = 0

    for p in path.rglob("*"):
        if not p.is_file():
            continue

        try:
            rel = p.relative_to(path)
        except ValueError:
            continue

        first = rel.parts[0] if rel.parts else ""
        if first in skip:
            continue
        if ignore_pred is not None and ignore_pred(p.name):
            continue

        n += 1

    return n


CATEGORY_FILE_IDS = "file_ids"
CATEGORY_GROUPS = "groups"
CATEGORY_GROUPS_UNUSED = "groups_unused"
CATEGORY_LOCKS = "locks"
CATEGORY_ENV_PATHS = "env_paths"
CATEGORY_SCRIPT_WRAP = "script_wrap"
CATEGORY_GLOBALS = "global_resources"
CATEGORY_SHARED = "shared_files"
CATEGORY_NODES = "nodes"
CATEGORY_BUILD_SETS = "build_sets"
CATEGORY_BUILD_SETS_UNUSED = "build_sets_unused"
CATEGORY_TEST_SETS = "test_sets"
CATEGORY_TEST_SETS_UNUSED = "test_sets_unused"
CATEGORY_TIME_MACHINE = "time_machine"
CATEGORY_NODE_RESULTS = "node_results"
CATEGORY_COMMENTS = "comments"
# legacy umbrella - new code uses the four sub-categories
CATEGORY_SETTINGS = "settings"

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_FILE_IDS: "File ID rules",
    CATEGORY_GROUPS: "Groups - required by selected nodes",
    CATEGORY_GROUPS_UNUSED: "Groups - include unused",
    CATEGORY_LOCKS: "Locks",
    CATEGORY_ENV_PATHS: "Env & Paths",
    CATEGORY_SCRIPT_WRAP: "Script prefix / suffix",
    CATEGORY_GLOBALS: "Global resources",
    CATEGORY_SHARED: "Shared files",
    CATEGORY_NODES: "Nodes (graph + manual files)",
    CATEGORY_BUILD_SETS: "Build sets - required by selected nodes",
    CATEGORY_BUILD_SETS_UNUSED: "Build sets - include unused",
    CATEGORY_TEST_SETS: "Test sets - required by selected nodes",
    CATEGORY_TEST_SETS_UNUSED: "Test sets - include unused",
    CATEGORY_TIME_MACHINE: "Time machine entries",
    CATEGORY_NODE_RESULTS: "Last output (run state + generated files)",
    CATEGORY_COMMENTS: "Comments (graph annotations)",
    CATEGORY_SETTINGS: "Project settings",
}

# groups have their own top-level section, don't gate the umbrella
SETTINGS_SUB_CATEGORIES = (
    CATEGORY_FILE_IDS, CATEGORY_LOCKS,
    CATEGORY_ENV_PATHS, CATEGORY_SCRIPT_WRAP,
)

ALL_CATEGORIES = (
    CATEGORY_FILE_IDS, CATEGORY_LOCKS,
    CATEGORY_ENV_PATHS, CATEGORY_SCRIPT_WRAP,
    CATEGORY_GLOBALS, CATEGORY_SHARED, CATEGORY_NODES,
    CATEGORY_NODE_RESULTS, CATEGORY_TIME_MACHINE,
    CATEGORY_COMMENTS,
    CATEGORY_BUILD_SETS, CATEGORY_BUILD_SETS_UNUSED,
    CATEGORY_TEST_SETS, CATEGORY_TEST_SETS_UNUSED,
    CATEGORY_GROUPS, CATEGORY_GROUPS_UNUSED,
)


def _normalize_categories(cats: Iterable[str]) -> set[str]:
    """
    expand legacy umbrella + auto-imply required deps
    """
    out = set(cats)

    if CATEGORY_SETTINGS in out:
        out.update(SETTINGS_SUB_CATEGORIES)
    if any(c in out for c in SETTINGS_SUB_CATEGORIES):
        out.add(CATEGORY_SETTINGS)

    if CATEGORY_NODES in out:
        out.add(CATEGORY_BUILD_SETS)
        out.add(CATEGORY_TEST_SETS)
        out.add(CATEGORY_GROUPS)
    if CATEGORY_BUILD_SETS_UNUSED in out:
        out.add(CATEGORY_BUILD_SETS)
    if CATEGORY_TEST_SETS_UNUSED in out:
        out.add(CATEGORY_TEST_SETS)
    if CATEGORY_GROUPS_UNUSED in out:
        out.add(CATEGORY_GROUPS)

    return out


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _dir_size_and_count(
    path: Path,
    ignore_pred: Callable[[str], bool] | None = None,
) -> tuple[int, int]:
    if not path.exists() or not path.is_dir():
        return 0, 0

    total = 0
    cnt = 0

    for p in path.rglob("*"):
        if not p.is_file():
            continue
        if ignore_pred is not None and ignore_pred(p.name):
            continue
        try:
            total += p.stat().st_size
        except OSError:
            continue
        cnt += 1

    return cnt, total


def _waypoint_endpoints_kept(key: str, kept_ids: set[str]) -> bool:
    """
    true when both endpoints of a 'parent->child' key are in the export
    """
    parent, sep, child = key.partition("->")
    if not sep:
        return False
    return parent in kept_ids and child in kept_ids


def _filtered_nodes(project: Project, node_filter: set[str] | None) -> list[Node]:
    if node_filter is None:
        return list(project.nodes.values())
    return [n for n in project.nodes.values() if n.id in node_filter]


def _filtered_comments(
    project: Project,
    comment_filter: set[str] | None,
) -> list[Comment]:
    if comment_filter is None:
        return list(project.comments)
    return [c for c in project.comments if c.id in comment_filter]


def _compute_export_stats(
    project: Project,
    cats: set[str],
    *,
    node_filter: set[str] | None = None,
    comment_filter: set[str] | None = None,
) -> dict[str, dict]:
    """
    per-category quick-info numbers for the manifest stats block
    """
    nodes_iter = _filtered_nodes(project, node_filter)
    comments_iter = _filtered_comments(project, comment_filter)

    stats: dict[str, dict] = {}

    if CATEGORY_FILE_IDS in cats:
        stats[CATEGORY_FILE_IDS] = {"count": len(project.file_ids)}

    if CATEGORY_GROUPS in cats:
        ref_groups = {
            n.label for n in nodes_iter
            if n.label and n.label in project.labels
        }
        total = len(project.labels)
        stats[CATEGORY_GROUPS] = {
            "count": total,
            "referenced": len(ref_groups),
            "unused": max(0, total - len(ref_groups)),
        }

    if CATEGORY_GROUPS_UNUSED in cats:
        ref_groups = {
            n.label for n in nodes_iter
            if n.label and n.label in project.labels
        }
        total = len(project.labels)
        stats[CATEGORY_GROUPS_UNUSED] = {
            "count": max(0, total - len(ref_groups)),
        }

    if CATEGORY_LOCKS in cats:
        stats[CATEGORY_LOCKS] = {"count": len(project.locks)}

    if CATEGORY_ENV_PATHS in cats:
        stats[CATEGORY_ENV_PATHS] = {
            "env_vars": len(project.env_vars),
            "path_append": len(project.path_append),
        }

    if CATEGORY_SCRIPT_WRAP in cats:
        # only count non-empty bodies - dict carries empty defaults per interpreter
        prefix_set = sum(1 for v in (project.script_prefix or {}).values() if v)
        suffix_set = sum(1 for v in (project.script_suffix or {}).values() if v)
        stats[CATEGORY_SCRIPT_WRAP] = {
            "script_prefix": prefix_set,
            "script_suffix": suffix_set,
        }

    if CATEGORY_GLOBALS in cats:
        cnt, size = _dir_size_and_count(
            project.global_dir(), ignore_pred=project.is_ignored,
        )
        stats[CATEGORY_GLOBALS] = {"files": cnt, "size_bytes": size}

    if CATEGORY_SHARED in cats:
        cnt, size = _dir_size_and_count(project.shared_dir())
        stats[CATEGORY_SHARED] = {"files": cnt, "size_bytes": size}

    if CATEGORY_NODES in cats:
        manual_files = 0
        manual_bytes = 0

        for n in nodes_iter:
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue
            d = project.node_dir(n)
            if not d.exists():
                continue

            generated = (
                set(n.generated_files or [])
                | set(n.test_generated_files or [])
            )

            for p in d.iterdir():
                if (
                    p.is_file()
                    and not project.is_ignored(p.name)
                    and p.name not in generated
                ):
                    manual_files += 1
                    try:
                        manual_bytes += p.stat().st_size
                    except OSError:
                        pass

        stats[CATEGORY_NODES] = {
            "count": len(nodes_iter),
            "manual_files": manual_files,
            "manual_files_bytes": manual_bytes,
        }

    if CATEGORY_BUILD_SETS in cats:
        ref = {n.command_set for n in nodes_iter if n.command_set}
        ref_in_pool = sum(1 for sid in project.command_sets if sid in ref)
        total = len(project.command_sets)
        stats[CATEGORY_BUILD_SETS] = {
            "count": total,
            "referenced": ref_in_pool,
            "unused": max(0, total - ref_in_pool),
        }

    if CATEGORY_BUILD_SETS_UNUSED in cats:
        ref = {n.command_set for n in nodes_iter if n.command_set}
        ref_in_pool = sum(1 for sid in project.command_sets if sid in ref)
        total = len(project.command_sets)
        stats[CATEGORY_BUILD_SETS_UNUSED] = {
            "count": max(0, total - ref_in_pool),
        }

    if CATEGORY_TEST_SETS in cats:
        ref = {n.test_set for n in nodes_iter if n.test_set}
        ref_in_pool = sum(1 for sid in project.test_sets if sid in ref)
        total = len(project.test_sets)
        stats[CATEGORY_TEST_SETS] = {
            "count": total,
            "referenced": ref_in_pool,
            "unused": max(0, total - ref_in_pool),
        }

    if CATEGORY_TEST_SETS_UNUSED in cats:
        ref = {n.test_set for n in nodes_iter if n.test_set}
        ref_in_pool = sum(1 for sid in project.test_sets if sid in ref)
        total = len(project.test_sets)
        stats[CATEGORY_TEST_SETS_UNUSED] = {
            "count": max(0, total - ref_in_pool),
        }

    if CATEGORY_TIME_MACHINE in cats:
        snapshots = 0
        files = 0
        size = 0

        for n in nodes_iter:
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue
            hist = _run_history.history_dir(project, n)
            if not hist.is_dir():
                continue
            for sub in hist.iterdir():
                if sub.is_dir():
                    snapshots += 1
            f, s = _dir_size_and_count(hist)
            files += f
            size += s

        stats[CATEGORY_TIME_MACHINE] = {
            "snapshots": snapshots,
            "files": files,
            "size_bytes": size,
        }

    if CATEGORY_NODE_RESULTS in cats:
        nodes_with_results = 0
        generated_files = 0
        generated_bytes = 0

        for n in nodes_iter:
            gen = (
                list(n.generated_files or [])
                + list(n.test_generated_files or [])
            )
            if (
                gen
                or n.last_exit_code is not None
                or n.last_accuracy is not None
            ):
                nodes_with_results += 1

            generated_files += len(gen)

            d = project.node_dir(n)
            if not d.exists():
                continue
            for nm in gen:
                p = d / nm
                if p.is_file():
                    try:
                        generated_bytes += p.stat().st_size
                    except OSError:
                        pass

        stats[CATEGORY_NODE_RESULTS] = {
            "nodes_with_results": nodes_with_results,
            "generated_files": generated_files,
            "generated_files_bytes": generated_bytes,
        }

    if CATEGORY_COMMENTS in cats:
        stats[CATEGORY_COMMENTS] = {"count": len(comments_iter)}

    return stats


def _node_archive_dir(node_id: str) -> str:
    """
    id (not name) keeps archive paths stable across renames
    """
    return f"nodes/{node_id}"


def list_archive_node_files(zip_path: Path, node_id: str) -> list[str]:
    """
    sorted filenames stored under nodes/<node_id>/files/
    """
    prefix = f"{_node_archive_dir(node_id)}/files/"
    out: list[str] = []

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for m in zf.infolist():
                if m.is_dir() or not m.filename.startswith(prefix):
                    continue
                name = m.filename[len(prefix):]
                if name and "/" not in name:
                    out.append(name)
    except (OSError, zipfile.BadZipFile):
        return []

    return sorted(out)


def _zip_walk_dir(
    zf: zipfile.ZipFile,
    src: Path,
    arc_root: str,
    *,
    skip_names: Iterable[str] | None = None,
    progress_cb: Callable[[str], None] | None = None,
    tick_cb: Callable[[str], None] | None = None,
) -> int:
    """
    add every file under src to the zip under arc_root, return count
    """
    if not src.exists() or not src.is_dir():
        return 0

    skip = set(skip_names or ())
    n = 0

    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(src).as_posix()
        except ValueError:
            continue

        first = rel.split("/", 1)[0]
        if first in skip:
            continue

        arc = f"{arc_root}/{rel}"
        if progress_cb is not None:
            progress_cb(arc)
        if tick_cb is not None:
            tick_cb(rel)
        zf.write(str(p), arc)
        n += 1

    return n


def export_project(
    project: Project,
    categories: Iterable[str],
    dest_zip: Path,
    progress_cb: Callable[[str], None] | None = None,
    reporter: ProgressReporter | None = None,
    *,
    node_filter: Iterable[str] | None = None,
    comment_filter: Iterable[str] | None = None,
) -> None:
    """
    write a project archive - streaming, never holds payloads in memory
    """
    cats = _normalize_categories(categories)
    dest_zip = Path(dest_zip)
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    rep = reporter or _NULL_REPORTER

    nf: set[str] | None = (
        None if node_filter is None
        else {str(x) for x in node_filter}
    )
    cf: set[str] | None = (
        None if comment_filter is None
        else {str(x) for x in comment_filter}
    )

    nodes_iter = _filtered_nodes(project, nf)
    nodes_iter_ids = {n.id for n in nodes_iter}
    comments_iter = _filtered_comments(project, cf)

    stats = _compute_export_stats(
        project, cats, node_filter=nf, comment_filter=cf,
    )

    # "categories" lists user-facing buckets only - umbrella is re-derived on read
    manifest = {
        "kind": ARCHIVE_KIND,
        "version": ARCHIVE_VERSION,
        "exported_at": time.time(),
        "exported_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "project_name": project.root.name,
        "categories": [c for c in ALL_CATEGORIES if c in cats],
        "stats": stats,
        "data": {},
    }
    data = manifest["data"]

    if CATEGORY_SETTINGS in cats:
        settings_dict: dict = {}
        if CATEGORY_ENV_PATHS in cats:
            # scalar prefs (parallel limits, depths, encoding, ...) stay
            # per-installation and are not exported
            settings_dict.update({
                "ignore_patterns": list(project.ignore_patterns),
                "env_vars": dict(project.env_vars),
                "path_append": list(project.path_append),
            })
        if CATEGORY_SCRIPT_WRAP in cats:
            settings_dict["script_prefix"] = dict(project.script_prefix)
            settings_dict["script_suffix"] = dict(project.script_suffix)
        if CATEGORY_LOCKS in cats:
            settings_dict["locks"] = list(project.locks)
        if settings_dict:
            data["settings"] = settings_dict
        if CATEGORY_FILE_IDS in cats:
            data["file_ids"] = [asdict(r) for r in project.file_ids.values()]

    if CATEGORY_BUILD_SETS in cats:
        if CATEGORY_BUILD_SETS_UNUSED in cats:
            cmd_sets = list(project.command_sets.values())
        else:
            required_ids = (
                {n.command_set for n in nodes_iter if n.command_set}
                if CATEGORY_NODES in cats else set()
            )
            cmd_sets = [
                c for c in project.command_sets.values()
                if c.id in required_ids
            ]
        data["command_sets"] = [asdict(c) for c in cmd_sets]

    if CATEGORY_TEST_SETS in cats:
        if CATEGORY_TEST_SETS_UNUSED in cats:
            test_sets = list(project.test_sets.values())
        else:
            required_ids = (
                {n.test_set for n in nodes_iter if n.test_set}
                if CATEGORY_NODES in cats else set()
            )
            test_sets = [
                c for c in project.test_sets.values()
                if c.id in required_ids
            ]
        data["test_sets"] = [asdict(c) for c in test_sets]

    if CATEGORY_GROUPS in cats:
        if CATEGORY_GROUPS_UNUSED in cats:
            keys_to_emit = set(project.labels.keys())
        else:
            keys_to_emit = (
                {
                    n.label for n in nodes_iter
                    if n.label and n.label in project.labels
                }
                if CATEGORY_NODES in cats else set()
            )
        data["labels"] = {
            k: {
                "color": g.color or "",
                "description": g.description or "",
                "display_name": g.display_name or "",
            }
            for k, g in project.labels.items()
            if k in keys_to_emit
        }

    if CATEGORY_NODES in cats:
        node_dicts: list[dict] = []
        for n in nodes_iter:
            d = asdict(n)
            for k in Project._UNPERSISTED_NODE_FIELDS:
                d.pop(k, None)

            # persist "name" as full path (group.name) - matches Project.save
            d["name"] = n.path

            # drop parent_ids pointing outside the exported subset
            if nf is not None:
                d["parent_ids"] = [
                    p for p in (n.parent_ids or [])
                    if p in nodes_iter_ids
                ]

            if CATEGORY_NODE_RESULTS not in cats:
                d["build_state"] = (
                    BuildState.NEW
                    if (n.kind == NodeKind.SCRIPT or n.command_set)
                    else BuildState.MANUAL
                )
                d["test_state"] = TestState.NONE
                d["last_exit_code"] = None
                d["last_test_exit_code"] = None
                d["last_accuracy"] = None
                d["last_build_duration"] = None
                d["last_test_duration"] = None
                d["generated_files"] = []
                d["test_generated_files"] = []

            node_dicts.append(d)

        data["nodes"] = node_dicts

        # waypoints survive only when both endpoints are exported
        data["edge_waypoints"] = {
            k: [list(pt) for pt in pts]
            for k, pts in project.edge_waypoints.items()
            if pts and _waypoint_endpoints_kept(k, nodes_iter_ids)
        }

        data["global_paths"] = list(project.global_paths)

    if CATEGORY_COMMENTS in cats:
        data["comments"] = [asdict(c) for c in comments_iter]

    # ---- pre-count items per stage ----

    stage_plans: list[tuple[str, int, str]] = []

    def _count_node_files() -> int:
        total = 0
        for n in nodes_iter:
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue
            d = project.node_dir(n)
            if not d.exists():
                continue

            generated = (
                set(n.generated_files or [])
                | set(n.test_generated_files or [])
            )

            for p in d.iterdir():
                if not p.is_file() or project.is_ignored(p.name):
                    continue
                if CATEGORY_NODE_RESULTS not in cats and p.name in generated:
                    continue
                total += 1

            if CATEGORY_NODE_RESULTS in cats:
                if (d / project.NODE_LOG_FILENAME).is_file():
                    total += 1
                if (d / project.ACCURACY_FILE_NAME).is_file():
                    total += 1
        return total

    if CATEGORY_NODES in cats:
        stage_plans.append(("Writing node files", _count_node_files(), "nodes"))

    if CATEGORY_TIME_MACHINE in cats:
        cnt = 0
        for n in nodes_iter:
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue
            cnt += _count_files_in_dir(_run_history.history_dir(project, n))
        stage_plans.append(("Writing time machine", cnt, "history"))

    if CATEGORY_GLOBALS in cats:
        stage_plans.append((
            "Writing global resources",
            _count_files_in_dir(project.global_dir()),
            "global",
        ))

    if CATEGORY_SHARED in cats:
        stage_plans.append((
            "Writing shared files",
            _count_files_in_dir(project.shared_dir()),
            "shared",
        ))

    stage_plans.append(("Writing manifest", 1, "manifest"))

    rep.begin(len(stage_plans))

    # ---- stream to the zip ----

    tmp = dest_zip.with_suffix(dest_zip.suffix + ".part")

    with zipfile.ZipFile(
        tmp, "w",
        compression=zipfile.ZIP_DEFLATED,
        allowZip64=True,
    ) as zf:
        for label, count, key in stage_plans:
            rep.stage(label, count)

            if key == "nodes":
                for n in nodes_iter:
                    if n.kind == NodeKind.GROUP_OUTPUT:
                        continue
                    node_dir = project.node_dir(n)
                    if not node_dir.exists():
                        continue

                    arc_root = f"{_node_archive_dir(n.id)}/files"
                    generated = (
                        set(n.generated_files or [])
                        | set(n.test_generated_files or [])
                    )

                    for p in sorted(node_dir.iterdir()):
                        if not p.is_file():
                            continue
                        if project.is_ignored(p.name):
                            continue
                        if (
                            CATEGORY_NODE_RESULTS not in cats
                            and p.name in generated
                        ):
                            continue
                        arc = f"{arc_root}/{p.name}"
                        if progress_cb is not None:
                            progress_cb(arc)
                        rep.tick(f"{n.name}/{p.name}")
                        zf.write(str(p), arc)

                    if CATEGORY_NODE_RESULTS in cats:
                        log_p = node_dir / project.NODE_LOG_FILENAME
                        if log_p.is_file():
                            arc = f"{arc_root}/{project.NODE_LOG_FILENAME}"
                            if progress_cb is not None:
                                progress_cb(arc)
                            rep.tick(f"{n.name}/{project.NODE_LOG_FILENAME}")
                            zf.write(str(log_p), arc)

                        acc_p = node_dir / project.ACCURACY_FILE_NAME
                        if acc_p.is_file():
                            arc = f"{arc_root}/{project.ACCURACY_FILE_NAME}"
                            if progress_cb is not None:
                                progress_cb(arc)
                            rep.tick(f"{n.name}/{project.ACCURACY_FILE_NAME}")
                            zf.write(str(acc_p), arc)

            elif key == "history":
                for n in nodes_iter:
                    if n.kind == NodeKind.GROUP_OUTPUT:
                        continue
                    hist = _run_history.history_dir(project, n)
                    if not hist.exists():
                        continue
                    arc_root = f"{_node_archive_dir(n.id)}/history"
                    _zip_walk_dir(
                        zf, hist, arc_root,
                        progress_cb=progress_cb,
                        tick_cb=lambda nm, _nn=n.name: rep.tick(f"{_nn}/{nm}"),
                    )

            elif key == "global":
                gd = project.global_dir()
                if gd.exists():
                    _zip_walk_dir(
                        zf, gd, "global",
                        progress_cb=progress_cb,
                        tick_cb=rep.tick,
                    )

            elif key == "shared":
                sd = project.shared_dir()
                if sd.exists():
                    _zip_walk_dir(
                        zf, sd, "shared",
                        progress_cb=progress_cb,
                        tick_cb=rep.tick,
                    )

            elif key == "manifest":
                rep.tick(MANIFEST_NAME)
                zf.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2))

    tmp.replace(dest_zip)
    rep.done()


# ---------------------------------------------------------------------------
# Inspect / extract
# ---------------------------------------------------------------------------


@dataclass
class ArchiveInfo:
    """
    read-side view of an opened archive - manifest + zip path
    """
    zip_path: Path
    manifest: dict
    available: list[str] = field(default_factory=list)

    @property
    def project_name(self) -> str:
        return str(self.manifest.get("project_name", ""))

    @property
    def version(self) -> int:
        try:
            return int(self.manifest.get("version", 0))
        except (TypeError, ValueError):
            return 0

    @property
    def kind(self) -> str:
        return str(self.manifest.get("kind", ""))

    @property
    def data(self) -> dict:
        return self.manifest.get("data", {}) or {}

    @property
    def stats(self) -> dict:
        return self.manifest.get("stats", {}) or {}


def inspect_archive(zip_path: Path) -> ArchiveInfo:
    """
    parse the manifest only - raises ValueError if not a recognised archive
    """
    zip_path = Path(zip_path)
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"'{zip_path.name}' is not a zip archive.")

    with zipfile.ZipFile(zip_path, "r") as zf:
        try:
            raw = zf.read(MANIFEST_NAME)
        except KeyError as e:
            raise ValueError(
                "Archive is missing manifest.json - "
                "not an htkgraph project export."
            ) from e

    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ValueError(f"Archive manifest could not be parsed: {e}") from e

    if manifest.get("kind") != ARCHIVE_KIND:
        raise ValueError(
            f"Archive is not an htkgraph project export "
            f"(kind={manifest.get('kind')!r})."
        )

    raw_available = list(manifest.get("categories") or [])

    # legacy "settings" -> the four sub-cats + groups
    expanded: list[str] = []
    for c in raw_available:
        if c == CATEGORY_SETTINGS:
            for sub in SETTINGS_SUB_CATEGORIES:
                if sub not in expanded:
                    expanded.append(sub)
            if CATEGORY_GROUPS not in expanded:
                expanded.append(CATEGORY_GROUPS)
        elif c not in expanded:
            expanded.append(c)

    # legacy archives bundled comments under nodes
    data_in = manifest.get("data") or {}
    if data_in.get("comments") and CATEGORY_COMMENTS not in expanded:
        expanded.append(CATEGORY_COMMENTS)

    if data_in.get("labels") and CATEGORY_GROUPS not in expanded:
        expanded.append(CATEGORY_GROUPS)
    if (
        (data_in.get("settings") or {}).get("labels")
        and CATEGORY_GROUPS not in expanded
    ):
        expanded.append(CATEGORY_GROUPS)

    return ArchiveInfo(zip_path=zip_path, manifest=manifest, available=expanded)


def _stream_extract(
    zf: zipfile.ZipFile,
    member: zipfile.ZipInfo,
    dest: Path,
) -> None:
    """
    64 KiB-chunked copy so multi-GB members don't balloon the heap
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(member, "r") as src, dest.open("wb") as out:
        shutil.copyfileobj(src, out, length=64 * 1024)


def extract_to_new_project(
    zip_path: Path,
    dest_root: Path,
    progress_cb: Callable[[str], None] | None = None,
    reporter: ProgressReporter | None = None,
) -> Path:
    """
    inflate into dest_root + write a fresh project.json. raises if dest non-empty
    """
    info = inspect_archive(zip_path)
    dest_root = Path(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    if any(dest_root.iterdir()):
        raise ValueError(
            f"Destination '{dest_root}' is not empty. Pick an empty folder."
        )

    data = info.data
    cats = set(info.available)
    rep = reporter or _NULL_REPORTER

    with zipfile.ZipFile(zip_path, "r") as zf:
        members = [
            m for m in zf.infolist()
            if not m.is_dir() and m.filename != MANIFEST_NAME
        ]
        node_files = [
            m for m in members
            if m.filename.startswith("nodes/") and "/files/" in m.filename
        ]
        node_history = [
            m for m in members
            if m.filename.startswith("nodes/") and "/history/" in m.filename
        ]
        global_members = [m for m in members if m.filename.startswith("global/")]
        shared_members = [m for m in members if m.filename.startswith("shared/")]

        stage_plans: list[tuple[str, list[zipfile.ZipInfo]]] = []
        if node_files:
            stage_plans.append(("Extracting node files", node_files))
        if node_history:
            stage_plans.append(("Extracting time machine", node_history))
        if global_members:
            stage_plans.append(("Extracting global resources", global_members))
        if shared_members:
            stage_plans.append(("Extracting shared files", shared_members))
        stage_plans.append(("Writing project.json", []))

        rep.begin(len(stage_plans))

        for label, member_list in stage_plans:
            rep.stage(label, len(member_list) or 1)

            if not member_list:
                rep.tick("project.json")
                continue

            for m in member_list:
                name = m.filename
                if progress_cb is not None:
                    progress_cb(name)

                if name.startswith("nodes/"):
                    rest = name[len("nodes/"):]
                    node_id, _, sub = rest.partition("/")

                    if not sub:
                        continue
                    node_d = next(
                        (
                            nd for nd in data.get("nodes", [])
                            if nd.get("id") == node_id
                        ),
                        None,
                    )

                    if node_d is None:
                        continue
                    node_kind = node_d.get("kind", NodeKind.BUILD)
                    if node_kind == NodeKind.GROUP_OUTPUT:
                        continue
                    node_dir = _node_dir_from_meta(dest_root, node_d)

                    if sub.startswith("files/"):
                        rel = sub[len("files/"):]
                        if not rel:
                            continue
                        rep.tick(f"{node_d.get('name', '')}/{rel}")
                        _stream_extract(zf, m, node_dir / rel)

                    elif sub.startswith("history/"):
                        rel = sub[len("history/"):]
                        if not rel:
                            continue
                        rep.tick(f"{node_d.get('name', '')}/{rel}")
                        _stream_extract(
                            zf, m,
                            node_dir / _run_history.HISTORY_DIRNAME / rel,
                        )

                elif name.startswith("global/"):
                    rel = name[len("global/"):]
                    if rel:
                        rep.tick(rel)
                        _stream_extract(
                            zf, m,
                            dest_root / Project.GLOBAL_DIR_NAME / rel,
                        )

                elif name.startswith("shared/"):
                    rel = name[len("shared/"):]
                    if rel:
                        rep.tick(rel)
                        _stream_extract(
                            zf, m,
                            dest_root / Project.SHARED_DIR_NAME / rel,
                        )

    _write_fresh_project_json(dest_root, info, cats)
    rep.done()
    return dest_root


def _node_dir_from_meta(project_root: Path, node_meta: dict) -> Path:
    """
    Project.node_dir but for an off-disk node dict
    """
    label = node_meta.get("label") or ""
    raw = node_meta.get("name") or ""
    pref, rest = split_node_path(raw)
    name = rest if (pref and pref == label) else raw

    if label:
        return project_root / label / name
    
    return project_root / name


def _write_fresh_project_json(
    dest_root: Path,
    info: ArchiveInfo,
    cats: set[str],
) -> None:
    """
    seed project.json from the categories the archive actually carries
    """
    data = info.data

    node_dicts = (
        list(data.get("nodes", []) or [])
        if CATEGORY_NODES in cats else []
    )
    file_id_dicts = (
        list(data.get("file_ids", []) or [])
        if CATEGORY_SETTINGS in cats else []
    )
    cmd_dicts = (
        list(data.get("command_sets", []) or [])
        if CATEGORY_BUILD_SETS in cats else []
    )
    test_dicts = (
        list(data.get("test_sets", []) or [])
        if CATEGORY_TEST_SETS in cats else []
    )

    settings_in = data.get("settings") or {}
    if CATEGORY_SETTINGS in cats:
        labels_in = dict(settings_in.get("labels", {}) or {})
        locks_in = list(settings_in.get("locks", []) or [])
    else:
        labels_in = {}
        locks_in = []

    # labels referenced by exported nodes always come along
    if CATEGORY_NODES in cats:
        for k, v in (data.get("labels", {}) or {}).items():
            labels_in.setdefault(k, v)

    proj_obj = {
        "nodes": node_dicts,
        "file_ids": file_id_dicts,
        "command_sets": cmd_dicts,
        "test_sets": test_dicts,
        "global_paths": (
            list(data.get("global_paths", []) or [])
            if CATEGORY_NODES in cats else []
        ),
        "comments": (
            list(data.get("comments", []) or [])
            if CATEGORY_COMMENTS in cats else []
        ),
        "edge_waypoints": (
            dict(data.get("edge_waypoints", {}) or {})
            if CATEGORY_NODES in cats else {}
        ),
        "settings": {
            # scalar per-installation preferences are intentionally NOT
            # carried in the archive; Project.load uses its own defaults
            "ignore_patterns": list(settings_in.get(
                "ignore_patterns", list(Project.DEFAULT_IGNORE_PATTERNS),
            )),
            "env_vars": dict(settings_in.get("env_vars", {}) or {}),
            "path_append": list(settings_in.get("path_append", []) or []),
            "script_prefix": dict(settings_in.get("script_prefix", {}) or {
                Interpreter.WSL_BASH: "", Interpreter.WINDOWS_CMD: "",
            }),
            "script_suffix": dict(settings_in.get("script_suffix", {}) or {
                Interpreter.WSL_BASH: "", Interpreter.WINDOWS_CMD: "",
            }),
            "labels": labels_in,
            "locks": locks_in,
        },
    }

    (dest_root / PROJECT_FILE).write_text(
        json.dumps(proj_obj, indent=2), encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Conflict scan + apply (import into existing project)
# ---------------------------------------------------------------------------


SET_DECISION_REUSE = "reuse"
SET_DECISION_KEEP_SOURCE = "keep_source"
SET_DECISION_KEEP_INCOMING = "keep_incoming"
SET_DECISION_RENAME = "rename"

FILE_ID_DECISION_REUSE = "reuse"
FILE_ID_DECISION_KEEP_SOURCE = "keep_source"
FILE_ID_DECISION_KEEP_INCOMING = "keep_incoming"
FILE_ID_DECISION_RENAME = "rename"

LABEL_DECISION_REUSE = "reuse"
LABEL_DECISION_KEEP_SOURCE = "keep_source"
LABEL_DECISION_KEEP_INCOMING = "keep_incoming"
LABEL_DECISION_RENAME = "rename"

LOCK_DECISION_REUSE = "reuse"
LOCK_DECISION_RENAME = "rename"

NODE_DECISION_REUSE = "reuse"
NODE_DECISION_SEPARATE = "separate"

RESOURCE_DECISION_MERGE = "merge"
RESOURCE_DECISION_CANCEL = "cancel"

SCRIPT_WRAP_DECISION_KEEP = "keep"
SCRIPT_WRAP_DECISION_OVERWRITE = "overwrite"

BULK_DECISION_SKIP = "skip"
BULK_DECISION_MERGE = "merge_unique"
BULK_DECISION_OVERWRITE = "overwrite"


@dataclass
class SetConflict:
    """
    incoming command/test set vs an existing one with the same name
    """
    incoming_id: str
    incoming_name: str
    existing_id: str
    bodies_equal: bool
    incoming_summary: str
    existing_summary: str
    incoming_body: str = ""
    incoming_interpreter: str = Interpreter.WSL_BASH
    existing_body: str = ""
    existing_interpreter: str = Interpreter.WSL_BASH
    incoming_description: str = ""
    existing_description: str = ""
    incoming_lock: str = ""
    existing_lock: str = ""
    incoming_use_global_prefix: bool = True
    incoming_use_global_suffix: bool = True
    existing_use_global_prefix: bool = True
    existing_use_global_suffix: bool = True
    decision: str = SET_DECISION_REUSE
    rename_to: str = ""


@dataclass
class FileIDConflict:
    """
    incoming File ID rule vs an existing one (same id, fields differ)
    """
    incoming_id: str
    incoming_pattern: str
    incoming_description: str
    incoming_color: str
    incoming_editor_allowed: bool
    existing_id: str
    existing_pattern: str
    existing_description: str
    existing_color: str
    existing_editor_allowed: bool
    fields_equal: bool
    decision: str = FILE_ID_DECISION_REUSE
    rename_to: str = ""


@dataclass
class LabelConflict:
    """
    incoming group vs an existing one - always a user decision (membership-bearing)
    """
    incoming_name: str
    incoming_color: str
    existing_color: str
    incoming_display_name: str = ""
    existing_display_name: str = ""
    incoming_description: str = ""
    existing_description: str = ""
    fields_equal: bool = False
    existing_node_names: list[str] = field(default_factory=list)
    incoming_node_names: list[str] = field(default_factory=list)
    existing_node_count: int = 0
    incoming_node_count: int = 0
    decision: str = LABEL_DECISION_REUSE
    rename_to: str = ""


@dataclass
class LockConflict:
    """
    incoming lock vs existing - choices: silent reuse or rename
    """
    incoming_name: str
    decision: str = LOCK_DECISION_REUSE
    rename_to: str = ""


@dataclass
class EnvPathChange:
    """
    one env/PATH setting whose value differs - legacy summary record
    """
    key: str
    existing_value: str
    incoming_value: str


@dataclass
class ScriptWrapConflict:
    """
    one prefix/suffix body that differs, surfaced per-interpreter
    """
    kind: str  # "prefix" | "suffix"
    interpreter: str
    existing_body: str
    incoming_body: str
    decision: str = SCRIPT_WRAP_DECISION_KEEP


@dataclass
class BulkSettingsConflict:
    """
    bulk-merge ask for env_vars (dict) or path_append (list)
    """
    kind: str   # "env_vars" | "path_append"
    existing: dict | list
    incoming: dict | list
    new_entries: list = field(default_factory=list)
    collisions: list = field(default_factory=list)
    decision: str = BULK_DECISION_MERGE


@dataclass
class NodeConflict:
    """
    incoming node vs an existing one (matched by full path)
    """
    incoming_id: str
    incoming_name: str
    incoming_label: str
    existing_id: str
    incoming_history_max_ts: float
    existing_history_max_ts: float
    incoming_kind: str = NodeKind.BUILD
    incoming_command_set: str = ""
    incoming_node_dict: dict = field(default_factory=dict)
    decision: str = NODE_DECISION_SEPARATE
    rename_to: str = ""


@dataclass
class ResourceOverlap:
    """
    same-name files on both sides - overlapping = differing bytes only
    """
    overlapping: list[str]
    identical_count: int = 0
    decision: str = RESOURCE_DECISION_MERGE


@dataclass
class ConflictReport:
    """
    every collision the user must resolve before apply_import runs
    """
    file_id_conflicts: list[FileIDConflict] = field(default_factory=list)
    label_conflicts: list[LabelConflict] = field(default_factory=list)
    lock_conflicts: list[LockConflict] = field(default_factory=list)
    env_path_changes: list[EnvPathChange] = field(default_factory=list)
    script_wrap_conflicts: list[ScriptWrapConflict] = field(default_factory=list)
    env_vars_conflict: BulkSettingsConflict | None = None
    path_append_conflict: BulkSettingsConflict | None = None
    build_set_conflicts: list[SetConflict] = field(default_factory=list)
    test_set_conflicts: list[SetConflict] = field(default_factory=list)
    node_conflicts: list[NodeConflict] = field(default_factory=list)
    global_overlap: ResourceOverlap | None = None
    shared_overlap: ResourceOverlap | None = None
    settings_will_modify: list[str] = field(default_factory=list)
    file_ids_will_modify: list[str] = field(default_factory=list)
    auto_reused_file_ids: list[str] = field(default_factory=list)
    auto_reused_labels: list[str] = field(default_factory=list)
    auto_reused_locks: list[str] = field(default_factory=list)
    auto_reused_build_sets: list[str] = field(default_factory=list)
    auto_reused_test_sets: list[str] = field(default_factory=list)
    comments_to_merge_count: int = 0

    def has_any_conflict(self) -> bool:
        return bool(
            self.file_id_conflicts or self.label_conflicts
            or self.lock_conflicts or self.build_set_conflicts
            or self.test_set_conflicts or self.node_conflicts
            or self.global_overlap or self.shared_overlap
            or self.script_wrap_conflicts
            or self.env_vars_conflict or self.path_append_conflict
        )

    def has_user_decisions(self) -> bool:
        """
        true when at least one conflict needs a human pick
        """
        return bool(
            [c for c in self.file_id_conflicts if not c.fields_equal]
            or self.label_conflicts
            or self.lock_conflicts
            or [c for c in self.build_set_conflicts if not set_fully_equal(c)]
            or [c for c in self.test_set_conflicts if not set_fully_equal(c)]
            or self.node_conflicts
            or self.global_overlap
            or self.shared_overlap
            or self.script_wrap_conflicts
            or self.env_vars_conflict or self.path_append_conflict
        )

    def settings_user_decisions(self) -> bool:
        """
        true when the combined settings page must be shown
        """
        return bool(
            [c for c in self.file_id_conflicts if not c.fields_equal]
            or self.label_conflicts
            or self.lock_conflicts
            or self.script_wrap_conflicts
            or self.env_vars_conflict or self.path_append_conflict
        )


def _set_signature(d: dict) -> tuple:
    """
    equality key: body + interpreter + lock + prefix/suffix flags
    """
    return (
        (d.get("body") or "").rstrip(),
        d.get("interpreter") or Interpreter.WSL_BASH,
        (d.get("lock") or "").strip(),
        bool(d.get("use_global_prefix", True)),
        bool(d.get("use_global_suffix", True)),
    )


def set_fully_equal(c: SetConflict) -> bool:
    """
    body + metadata + description all match
    """
    return c.bodies_equal and (
        (c.existing_description or "") == (c.incoming_description or "")
    )


def _set_summary(d: dict) -> str:
    body = (d.get("body") or "").splitlines()
    first = body[0] if body else ""
    return f"{d.get('interpreter', '')}: {first[:80]}"


def _collect_archive_history_ts(zip_path: Path, node_id: str) -> float:
    """
    max history-snapshot timestamp - picks the freshness winner on merge
    """
    prefix = f"{_node_archive_dir(node_id)}/history/"
    max_ts = 0.0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for m in zf.infolist():
                if m.is_dir() or not m.filename.startswith(prefix):
                    continue
                if not m.filename.endswith(_run_history.META_FILENAME):
                    continue
                try:
                    raw = zf.read(m)
                    meta = json.loads(raw.decode("utf-8"))
                    ts = float(meta.get("timestamp") or 0.0)
                    if ts > max_ts:
                        max_ts = ts
                except (KeyError, ValueError, UnicodeDecodeError, OSError):
                    continue
    except (OSError, zipfile.BadZipFile):
        return 0.0

    return max_ts


def _collect_local_history_ts(project: Project, node: Node) -> float:
    entries = _run_history.list_history(project, node)
    return entries[0].timestamp if entries else 0.0


def _count_archive_members(zip_path: Path, archive_prefix: str) -> int:
    """
    pre-budget for the per-file progress ticker
    """
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            return sum(
                1 for m in zf.infolist()
                if not m.is_dir()
                and m.filename.startswith(archive_prefix)
                and m.filename[len(archive_prefix):]
            )
    except (OSError, zipfile.BadZipFile):
        return 0


def _peek_archive_members(
    zip_path: Path,
    archive_prefix: str,
    limit: int = 6,
) -> list[str]:
    """
    central-directory only - no payload decompression
    """
    out: list[str] = []

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for m in zf.infolist():
                if m.is_dir() or not m.filename.startswith(archive_prefix):
                    continue
                rel = m.filename[len(archive_prefix):]
                if not rel:
                    continue
                out.append(rel)
                if len(out) >= limit:
                    break
    except (OSError, zipfile.BadZipFile):
        return []

    return out


def _resource_overlap(
    project_root: Path,
    archive_prefix: str,
    zip_path: Path,
    tick_cb: Callable[[str], None] | None = None,
) -> ResourceOverlap | None:
    """
    filenames present BOTH in the archive (under archive_prefix) AND on
    disk under project_root. returns None when nothing overlaps.

    files where archive bytes match disk bytes fold into identical_count
    rather than overlapping - those are "free" overlaps a merge would
    silently re-write to the same bytes.
    """
    overlapping: list[str] = []
    identical_count = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = [
                m for m in zf.infolist()
                if not m.is_dir()
                and m.filename.startswith(archive_prefix)
            ]
            if not members:
                return None

            if not project_root.exists():
                # tick through so the progress denominator matches
                if tick_cb is not None:
                    for m in members:
                        rel = m.filename[len(archive_prefix):]
                        if rel:
                            tick_cb(rel)
                return None

            for m in members:
                rel = m.filename[len(archive_prefix):]
                if not rel:
                    continue
                if tick_cb is not None:
                    tick_cb(rel)

                disk = project_root / rel
                if not disk.exists():
                    continue
                if not disk.is_file():
                    overlapping.append(rel)
                    continue

                # cheap size reject; stream bytes only when sizes match
                if m.file_size != disk.stat().st_size:
                    overlapping.append(rel)
                    continue
                if _streams_equal(zf.open(m, "r"), disk):
                    identical_count += 1
                else:
                    overlapping.append(rel)

    except (OSError, zipfile.BadZipFile):
        return None

    if not overlapping:
        return None

    return ResourceOverlap(
        overlapping=overlapping,
        identical_count=identical_count,
    )


def _streams_equal(
    zip_stream,
    disk_path: Path,
    chunk: int = 64 * 1024,
) -> bool:
    """
    chunked byte-equality - zip stream vs file on disk
    """
    try:
        with zip_stream as zs, disk_path.open("rb") as df:
            while True:
                a = zs.read(chunk)
                b = df.read(chunk)

                if a != b:
                    return False
                if not a:
                    return True
                
    except OSError:
        return False


# real counts live in *_node_count fields
_LABEL_NODE_PREVIEW_CAP = 12


def compute_conflicts(
    project: Project,
    info: ArchiveInfo,
    cats: Iterable[str],
    reporter: ProgressReporter | None = None,
) -> ConflictReport:
    """
    scan info vs project, report every collision blocking apply
    """
    cats = _normalize_categories(cats)
    rep = ConflictReport()
    data = info.data
    pr = reporter or _NULL_REPORTER

    stages: list[tuple[str, int]] = []
    incoming_nodes = (
        list(data.get("nodes", []) or [])
        if CATEGORY_NODES in cats else []
    )
    incoming_cmd_sets = (
        list(data.get("command_sets", []) or [])
        if CATEGORY_BUILD_SETS in cats else []
    )
    incoming_test_sets = (
        list(data.get("test_sets", []) or [])
        if CATEGORY_TEST_SETS in cats else []
    )
    incoming_file_ids = (
        list(data.get("file_ids", []) or [])
        if CATEGORY_SETTINGS in cats else []
    )

    if incoming_cmd_sets:
        stages.append(("Scanning build sets", len(incoming_cmd_sets)))
    if incoming_test_sets:
        stages.append(("Scanning test sets", len(incoming_test_sets)))
    if CATEGORY_SETTINGS in cats:
        stages.append(("Scanning settings", max(1, len(incoming_file_ids))))
    if incoming_nodes:
        stages.append(("Scanning nodes", len(incoming_nodes)))

    globals_member_count = (
        _count_archive_members(info.zip_path, "global/")
        if CATEGORY_GLOBALS in cats else 0
    )
    shared_member_count = (
        _count_archive_members(info.zip_path, "shared/")
        if CATEGORY_SHARED in cats else 0
    )
    if CATEGORY_GLOBALS in cats:
        stages.append(("Scanning global resources", max(1, globals_member_count)))
    if CATEGORY_SHARED in cats:
        stages.append(("Scanning shared files", max(1, shared_member_count)))
    if not stages:
        stages.append(("Scanning archive", 1))
    pr.begin(len(stages))

    _stage_iter = iter(stages)

    def _next_stage() -> None:
        try:
            label, total = next(_stage_iter)
        except StopIteration:
            return
        pr.stage(label, total)

    if CATEGORY_BUILD_SETS in cats and incoming_cmd_sets:
        _next_stage()

    if CATEGORY_BUILD_SETS in cats:
        existing_by_name = {c.name: c for c in project.command_sets.values()}
        for in_set in (data.get("command_sets", []) or []):
            pr.tick(in_set.get("name", ""))
            name = in_set.get("name") or ""
            ex = existing_by_name.get(name)
            if ex is None:
                continue
            equal = _set_signature(in_set) == _set_signature(asdict(ex))
            conflict = SetConflict(
                incoming_id=in_set.get("id") or "",
                incoming_name=name,
                existing_id=ex.id,
                bodies_equal=equal,
                incoming_summary=_set_summary(in_set),
                existing_summary=_set_summary(asdict(ex)),
                incoming_body=in_set.get("body", "") or "",
                incoming_interpreter=(
                    in_set.get("interpreter") or Interpreter.WSL_BASH
                ),
                existing_body=ex.body or "",
                existing_interpreter=ex.interpreter or Interpreter.WSL_BASH,
                incoming_description=in_set.get("description", "") or "",
                existing_description=ex.description or "",
                incoming_lock=in_set.get("lock", "") or "",
                existing_lock=ex.lock or "",
                incoming_use_global_prefix=bool(
                    in_set.get("use_global_prefix", True)
                ),
                incoming_use_global_suffix=bool(
                    in_set.get("use_global_suffix", True)
                ),
                existing_use_global_prefix=bool(getattr(
                    ex, "use_global_prefix", True
                )),
                existing_use_global_suffix=bool(getattr(
                    ex, "use_global_suffix", True
                )),
                decision=SET_DECISION_REUSE,
            )
            if set_fully_equal(conflict):
                rep.auto_reused_build_sets.append(name)
            rep.build_set_conflicts.append(conflict)

    if CATEGORY_TEST_SETS in cats and incoming_test_sets:
        _next_stage()
    if CATEGORY_TEST_SETS in cats:
        existing_by_name = {c.name: c for c in project.test_sets.values()}
        for in_set in (data.get("test_sets", []) or []):
            pr.tick(in_set.get("name", ""))
            name = in_set.get("name") or ""
            ex = existing_by_name.get(name)

            if ex is None:
                continue

            equal = _set_signature(in_set) == _set_signature(asdict(ex))
            conflict = SetConflict(
                incoming_id=in_set.get("id") or "",
                incoming_name=name,
                existing_id=ex.id,
                bodies_equal=equal,
                incoming_summary=_set_summary(in_set),
                existing_summary=_set_summary(asdict(ex)),
                incoming_body=in_set.get("body", "") or "",
                incoming_interpreter=(
                    in_set.get("interpreter") or Interpreter.WSL_BASH
                ),
                existing_body=ex.body or "",
                existing_interpreter=ex.interpreter or Interpreter.WSL_BASH,
                incoming_description=in_set.get("description", "") or "",
                existing_description=ex.description or "",
                incoming_lock=in_set.get("lock", "") or "",
                existing_lock=ex.lock or "",
                incoming_use_global_prefix=bool(
                    in_set.get("use_global_prefix", True)
                ),
                incoming_use_global_suffix=bool(
                    in_set.get("use_global_suffix", True)
                ),
                existing_use_global_prefix=bool(getattr(
                    ex, "use_global_prefix", True
                )),
                existing_use_global_suffix=bool(getattr(
                    ex, "use_global_suffix", True
                )),
                decision=SET_DECISION_REUSE,
            )

            if set_fully_equal(conflict):
                rep.auto_reused_test_sets.append(name)
            rep.test_set_conflicts.append(conflict)

    # File IDs collide on id; equality compares the glob pattern only
    if CATEGORY_SETTINGS in cats:
        _next_stage()
    if CATEGORY_FILE_IDS in cats:
        for fd in (data.get("file_ids") or []):
            pr.tick(fd.get("id", ""))

            fid = fd.get("id") or ""

            if not fid:
                continue

            ex = project.file_ids.get(fid)

            if ex is None:
                continue

            in_pattern = fd.get("pattern", "") or ""
            in_editor = bool(fd.get("editor_allowed", False))

            same = (
                ex.pattern == in_pattern
                and bool(ex.editor_allowed) == in_editor
            )
            conflict = FileIDConflict(
                incoming_id=fid,
                incoming_pattern=in_pattern,
                incoming_description=fd.get("description", "") or "",
                incoming_color=fd.get("color", "") or "",
                incoming_editor_allowed=in_editor,
                existing_id=fid,
                existing_pattern=ex.pattern or "",
                existing_description=ex.description or "",
                existing_color=ex.color or "",
                existing_editor_allowed=bool(ex.editor_allowed),
                fields_equal=same,
                decision=FILE_ID_DECISION_REUSE,
            )

            if same:
                rep.auto_reused_file_ids.append(fid)
            else:
                rep.file_ids_will_modify.append(fid)

            rep.file_id_conflicts.append(conflict)

    if CATEGORY_GROUPS in cats:
        # same-name groups always surface a decision - membership-bearing

        existing_nodes_by_label: dict[str, list[str]] = {}
        for n in project.nodes.values():
            if n.label:
                existing_nodes_by_label.setdefault(n.label, []).append(n.name)

        # strip "group." prefix off persisted names for preview display
        incoming_nodes_list = data.get("nodes", []) or []
        incoming_nodes_by_label: dict[str, list[str]] = {}

        for nd in incoming_nodes_list:
            lbl = (nd.get("label") or "")
            raw_nm = (nd.get("name") or "")
            pref, rest = split_node_path(raw_nm)
            nm = rest if (pref and pref == lbl) else raw_nm
            if lbl and nm:
                incoming_nodes_by_label.setdefault(lbl, []).append(nm)

        # legacy {name: "#hex"} and current {name: {...}} both supported
        def _arc_color(val) -> str:
            if isinstance(val, str):
                return val or ""
            
            if isinstance(val, dict):
                return str(val.get("color") or "")
            
            return ""

        def _arc_display(val) -> str:
            if isinstance(val, dict):
                return str(val.get("display_name") or "")
            return ""

        def _arc_description(val) -> str:
            if isinstance(val, dict):
                return str(val.get("description") or "")
            return ""

        in_labels = dict((data.get("settings") or {}).get("labels", {}) or {})
        in_labels.update(data.get("labels", {}) or {})

        for name, raw_val in in_labels.items():
            if name not in project.labels:
                continue
            in_color = _arc_color(raw_val)
            ex_color = project.label_color(name)
            in_display = _arc_display(raw_val)
            ex_display = project.labels[name].display_name or ""
            in_description = _arc_description(raw_val)
            ex_description = project.labels[name].description or ""

            same_all = (
                ex_color == (in_color or "")
                and ex_display == in_display
                and ex_description == in_description
            )

            ex_nodes = existing_nodes_by_label.get(name, [])
            in_nodes = incoming_nodes_by_label.get(name, [])

            rep.label_conflicts.append(LabelConflict(
                incoming_name=name,
                incoming_color=in_color or "",
                existing_color=ex_color,
                incoming_display_name=in_display,
                existing_display_name=ex_display,
                incoming_description=in_description,
                existing_description=ex_description,
                fields_equal=same_all,
                existing_node_names=sorted(ex_nodes)[:_LABEL_NODE_PREVIEW_CAP],
                incoming_node_names=sorted(in_nodes)[:_LABEL_NODE_PREVIEW_CAP],
                existing_node_count=len(ex_nodes),
                incoming_node_count=len(in_nodes),
                decision=LABEL_DECISION_REUSE,
            ))

    if CATEGORY_LOCKS in cats:
        # locks are pure name tags - same name = functionally identical,
        # so default is silent reuse. user can still rename to keep the
        # imported sets' lock distinct.
        in_locks = list((data.get("settings") or {}).get("locks", []) or [])

        for s in (data.get("command_sets", []) or []):
            lk = (s.get("lock") or "").strip()
            if lk and lk not in in_locks:
                in_locks.append(lk)

        for s in (data.get("test_sets", []) or []):
            lk = (s.get("lock") or "").strip()
            if lk and lk not in in_locks:
                in_locks.append(lk)

        for ln in in_locks:
            if ln in project.locks:
                rep.lock_conflicts.append(LockConflict(
                    incoming_name=ln,
                    decision=LOCK_DECISION_REUSE,
                ))
                rep.auto_reused_locks.append(ln)

    # keyed by full path - two nodes can share a bare name in different groups
    if CATEGORY_NODES in cats and incoming_nodes:
        _next_stage()

    if CATEGORY_NODES in cats:
        existing_by_path = {n.path: n for n in project.nodes.values()}
        for in_node in (data.get("nodes", []) or []):
            pr.tick(in_node.get("name", ""))
            raw_nm = in_node.get("name") or ""
            lbl = in_node.get("label") or ""

            pref, rest = split_node_path(raw_nm)
            bare = rest if (pref and pref == lbl) else raw_nm
            in_path = node_path_for(lbl, bare)

            ex = existing_by_path.get(in_path)

            if ex is None:
                continue

            inc_ts = (
                _collect_archive_history_ts(info.zip_path, in_node.get("id") or "")
                if CATEGORY_TIME_MACHINE in cats else 0.0
            )
            ex_ts = _collect_local_history_ts(project, ex)

            rep.node_conflicts.append(NodeConflict(
                incoming_id=in_node.get("id") or "",
                incoming_name=bare,
                incoming_label=lbl,
                existing_id=ex.id,
                incoming_history_max_ts=inc_ts,
                existing_history_max_ts=ex_ts,
                incoming_kind=in_node.get("kind") or NodeKind.BUILD,
                incoming_command_set=in_node.get("command_set") or "",
                incoming_node_dict=dict(in_node),
            ))

    # split global/shared overlap into two stages for per-file progress
    if CATEGORY_GLOBALS in cats:
        _next_stage()
        rep.global_overlap = _resource_overlap(
            project.global_dir(), "global/", info.zip_path,
            tick_cb=pr.tick,
        )

    if CATEGORY_SHARED in cats:
        _next_stage()
        rep.shared_overlap = _resource_overlap(
            project.shared_dir(), "shared/", info.zip_path,
            tick_cb=pr.tick,
        )

    # preview comment dedup so the confirm page can show "N will merge"
    if CATEGORY_COMMENTS in cats:
        existing_preview = list(project.comments)
        for cd in (data.get("comments") or []):
            text = (cd.get("text", "") or "")
            try:
                x = float(cd.get("x", 0.0) or 0.0)
                y = float(cd.get("y", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if _comment_dedup_match(existing_preview, text, x, y):
                rep.comments_to_merge_count += 1
            else:
                existing_preview.append(
                    Comment(id="preview", text=text, x=x, y=y),
                )

    # scalar prefs are per-installation - never scanned or applied
    in_settings = data.get("settings") or {}

    if CATEGORY_ENV_PATHS in cats:
        # only fire when new keys or value collisions exist
        cur_env = dict(getattr(project, "env_vars", {}) or {})
        in_env = dict(in_settings.get("env_vars") or {})

        new_env_keys = [k for k in in_env if k not in cur_env]
        env_collisions = [
            k for k in in_env
            if k in cur_env and cur_env[k] != in_env[k]
        ]

        if in_env and (new_env_keys or env_collisions):
            rep.env_vars_conflict = BulkSettingsConflict(
                kind="env_vars",
                existing=cur_env,
                incoming=in_env,
                new_entries=new_env_keys,
                collisions=env_collisions,
                decision=BULK_DECISION_MERGE,
            )
            for k in env_collisions:
                rep.settings_will_modify.append(f"env_vars.{k}")

        # union-merge - fire only when at least one new entry
        cur_paths = list(getattr(project, "path_append", []) or [])
        in_paths = list(in_settings.get("path_append") or [])
        new_paths = [p for p in in_paths if p not in cur_paths]

        if in_paths and new_paths:
            rep.path_append_conflict = BulkSettingsConflict(
                kind="path_append",
                existing=cur_paths,
                incoming=in_paths,
                new_entries=new_paths,
                collisions=[],
                decision=BULK_DECISION_MERGE,
            )

    if CATEGORY_SCRIPT_WRAP in cats:
        # existing-empty bodies are silent overwrites (incoming wins)
        for k in ("script_prefix", "script_suffix"):
            cur_d = dict(getattr(project, k, {}) or {})
            in_d = dict(in_settings.get(k) or {})
            kind = "prefix" if k == "script_prefix" else "suffix"

            for interp, in_body in in_d.items():
                cur_body = cur_d.get(interp, "")

                if (in_body or "") == (cur_body or ""):
                    continue
                if not (cur_body or "").strip():
                    continue

                rep.script_wrap_conflicts.append(ScriptWrapConflict(
                    kind=kind,
                    interpreter=interp,
                    existing_body=cur_body or "",
                    incoming_body=in_body or "",
                    decision=SCRIPT_WRAP_DECISION_KEEP,
                ))

                rep.settings_will_modify.append(f"{k}.{interp}")

    pr.done()
    return rep


def _make_unique_set_name(project: Project, base: str, kind: str) -> str:
    pool: dict[str, CommandSet] = (
        project.command_sets if kind == "command" else project.test_sets
    )

    existing = {c.name for c in pool.values()}
    name = f"{base} (imported)"
    n = 2

    while name in existing:
        name = f"{base} (imported {n})"
        n += 1

    return name


def _arc_to_group(val) -> Group:
    """
    coerce any archive shape (legacy hex string or dict) into a Group
    """
    if isinstance(val, Group):
        return Group(
            color=val.color,
            description=val.description,
            display_name=val.display_name,
        )
    if isinstance(val, str):
        return Group(color=val)
    if isinstance(val, dict):
        return Group(
            color=str(val.get("color") or ""),
            description=str(val.get("description") or ""),
            display_name=str(val.get("display_name") or ""),
        )
    
    return Group()


def _make_unique_node_name(project: Project, base: str, label: str = "") -> str:
    """
    fresh bare name that doesn't collide on any (label, name) pair
    """
    existing = {(n.label, n.name) for n in project.nodes.values()}
    name = f"{base}_imported"
    n = 2

    while (label, name) in existing:
        name = f"{base}_imported_{n}"
        n += 1

    return name


# per-axis radius for the comment dedup check
_COMMENT_DEDUP_RADIUS = 50.0


def _comment_dedup_match(
    existing: list[Comment],
    text: str,
    x: float,
    y: float,
) -> bool:
    """
    true when a same-text comment sits within _COMMENT_DEDUP_RADIUS px
    """
    norm_text = (text or "").strip()
    for c in existing:

        if (c.text or "").strip() != norm_text:
            continue

        if (
            abs(float(c.x or 0.0) - x) <= _COMMENT_DEDUP_RADIUS
            and abs(float(c.y or 0.0) - y) <= _COMMENT_DEDUP_RADIUS
        ):
            return True
        
    return False


def _make_unique_file_id_name(project: Project, base: str) -> str:
    """
    _IMPORTED suffix stays in the upper-case File ID namespace
    """
    existing = set(project.file_ids.keys())
    cand = f"{base}_IMPORTED"
    n = 2

    while cand in existing:
        cand = f"{base}_IMPORTED_{n}"
        n += 1

    return cand


def _rewrite_set_body_for_file_id_remap(
    body: str,
    remap: dict[str, str],
) -> str:
    """
    rewrite {OLD}/[OLD] placeholders to track renamed file IDs
    """
    if not remap:
        return body
    
    out = body

    for old, new in remap.items():
        if not old or old == new:
            continue

        # match OLD only at exact identifier boundaries
        out = re.sub(
            rf"\{{{re.escape(old)}(?=[}}/])",
            "{" + new, out,
        )

        out = re.sub(
            rf"\[{re.escape(old)}\]",
            f"[{new}]", out,
        )

    return out


# step sizes for the "keep separate" placement spiral (node items are ~220x120 px)
_PLACEMENT_STEP_X = 240.0
_PLACEMENT_STEP_Y = 140.0
_PLACEMENT_MAX_RINGS = 8


def _find_free_position_near(
    project: Project,
    anchor_x: float,
    anchor_y: float,
    exclude_id: str = "",
) -> tuple[float, float]:
    """
    spiral outward from the anchor to find a free cell; fall back to (+x, +y)
    """
    occupied: list[tuple[float, float]] = [
        (n.x, n.y) for n in project.nodes.values() if n.id != exclude_id
    ]

    def _is_free(x: float, y: float) -> bool:
        # in-same-cell = closer than 80% of a step on each axis
        for ox, oy in occupied:
            if (
                abs(ox - x) < _PLACEMENT_STEP_X * 0.8
                and abs(oy - y) < _PLACEMENT_STEP_Y * 0.8
            ):
                return False
        return True

    # try diagonal-down-right first - natural "imported sibling" spot
    candidates: list[tuple[float, float]] = [
        (anchor_x + _PLACEMENT_STEP_X, anchor_y + _PLACEMENT_STEP_Y),
    ]

    for ring in range(1, _PLACEMENT_MAX_RINGS + 1):
        for dx in range(-ring, ring + 1):
            for dy in range(-ring, ring + 1):
                if abs(dx) != ring and abs(dy) != ring:
                    continue

                cx = anchor_x + dx * _PLACEMENT_STEP_X
                cy = anchor_y + dy * _PLACEMENT_STEP_Y

                if (dx, dy) == (1, 1):
                    continue

                candidates.append((cx, cy))

    for x, y in candidates:
        if _is_free(x, y):
            return x, y

    return (anchor_x + _PLACEMENT_STEP_X, anchor_y + _PLACEMENT_STEP_Y)


@dataclass
class ApplyResult:
    """
    apply_import outcome - added_* lists feed rollback; modifications blocks undo
    """
    added_node_ids: list[str] = field(default_factory=list)
    added_command_set_ids: list[str] = field(default_factory=list)
    added_test_set_ids: list[str] = field(default_factory=list)
    added_file_ids: list[str] = field(default_factory=list)
    added_label_names: list[str] = field(default_factory=list)
    added_lock_names: list[str] = field(default_factory=list)
    added_global_files: list[Path] = field(default_factory=list)
    added_shared_files: list[Path] = field(default_factory=list)
    added_comment_ids: list[str] = field(default_factory=list)
    merged_comment_count: int = 0
    added_env_var_keys: list[str] = field(default_factory=list)
    added_path_append_entries: list[str] = field(default_factory=list)
    added_script_wrap_keys: list[tuple[str, str]] = field(default_factory=list)
    added_ignore_patterns: list[str] = field(default_factory=list)
    added_global_paths: list[str] = field(default_factory=list)
    modifications: list[str] = field(default_factory=list)
    summary_lines: list[str] = field(default_factory=list)

    @property
    def is_irreversible(self) -> bool:
        return bool(self.modifications)


def apply_import(
    project: Project,
    info: ArchiveInfo,
    cats: Iterable[str],
    report: ConflictReport,
    progress_cb: Callable[[str], None] | None = None,
    reporter: ProgressReporter | None = None,
) -> ApplyResult:
    """
    apply info to project honoring the choices captured in report.
    caller is expected to invoke project.save() after.
    """
    cats = _normalize_categories(cats)
    data = info.data
    res = ApplyResult()
    rep = reporter or _NULL_REPORTER

    # incoming-file-id -> live-file-id, consulted by the set apply blocks
    # so a renamed File ID propagates into the script bodies that
    # reference it. identity entries populated unconditionally.
    file_id_remap: dict[str, str] = {}
    label_remap: dict[str, str] = {}
    lock_remap: dict[str, str] = {}

    in_nodes_list = (
        list(data.get("nodes", []) or [])
        if CATEGORY_NODES in cats else []
    )

    # when build_sets is selected without "unused", narrow the incoming
    # set list to what imported nodes actually need
    raw_cmd = (
        list(data.get("command_sets", []) or [])
        if CATEGORY_BUILD_SETS in cats else []
    )
    raw_test = (
        list(data.get("test_sets", []) or [])
        if CATEGORY_TEST_SETS in cats else []
    )

    if (
        CATEGORY_BUILD_SETS in cats
        and CATEGORY_BUILD_SETS_UNUSED not in cats
        and CATEGORY_NODES in cats
    ):
        used_cmd_ids = {
            n.get("command_set") for n in (data.get("nodes", []) or [])
            if n.get("command_set")
        }
        in_cmd_list = [c for c in raw_cmd if c.get("id") in used_cmd_ids]
    else:
        in_cmd_list = raw_cmd

    if (
        CATEGORY_TEST_SETS in cats
        and CATEGORY_TEST_SETS_UNUSED not in cats
        and CATEGORY_NODES in cats
    ):
        used_test_ids = {
            n.get("test_set") for n in (data.get("nodes", []) or [])
            if n.get("test_set")
        }
        in_test_list = [c for c in raw_test if c.get("id") in used_test_ids]
    else:
        in_test_list = raw_test

    def _zip_count(prefix: str) -> int:
        cnt = 0
        try:
            with zipfile.ZipFile(info.zip_path, "r") as zfc:
                for m in zfc.infolist():
                    if not m.is_dir() and m.filename.startswith(prefix):
                        cnt += 1
        except (OSError, zipfile.BadZipFile):
            return 0
        return cnt

    stage_specs: list[tuple[str, int]] = []
    if CATEGORY_SETTINGS in cats:
        stage_specs.append(("Applying settings", 1))
    if in_cmd_list:
        stage_specs.append(("Applying build sets", len(in_cmd_list)))
    if in_test_list:
        stage_specs.append(("Applying test sets", len(in_test_list)))
    if in_nodes_list:
        stage_specs.append(("Applying nodes", len(in_nodes_list)))
    if CATEGORY_GLOBALS in cats:
        gn = _zip_count("global/")
        if gn:
            stage_specs.append(("Applying global resources", gn))
    if CATEGORY_SHARED in cats:
        sn = _zip_count("shared/")
        if sn:
            stage_specs.append(("Applying shared files", sn))
    if not stage_specs:
        stage_specs.append(("Nothing to do", 1))
    rep.begin(len(stage_specs))

    _stage_iter = iter(stage_specs)

    def _next_stage() -> None:
        try:
            label, total = next(_stage_iter)
        except StopIteration:
            return
        rep.stage(label, total)

    if CATEGORY_SETTINGS in cats:
        _next_stage()
        rep.tick("settings + file_ids")

    # ---- settings (split by sub-category) ----

    if CATEGORY_SETTINGS in cats:
        s = data.get("settings") or {}

        if CATEGORY_ENV_PATHS in cats:
            # ignore_patterns: union (additive)
            for p in (s.get("ignore_patterns") or []):
                if p not in project.ignore_patterns:
                    project.ignore_patterns.append(p)
                    res.added_ignore_patterns.append(p)

            # path_append: skip vs union-merge per the bulk decision
            paths_decision = (
                report.path_append_conflict.decision
                if report.path_append_conflict is not None
                else BULK_DECISION_MERGE
            )
            if paths_decision != BULK_DECISION_SKIP:
                for p in (s.get("path_append") or []):
                    if p not in project.path_append:
                        project.path_append.append(p)
                        res.added_path_append_entries.append(p)

            # env_vars: existing wins on collision
            env_decision = (
                report.env_vars_conflict.decision
                if report.env_vars_conflict is not None
                else BULK_DECISION_MERGE
            )
            if env_decision != BULK_DECISION_SKIP:
                for k, v in (s.get("env_vars") or {}).items():
                    if k in project.env_vars:
                        if project.env_vars[k] != v:
                            res.modifications.append(
                                f"env_vars.{k} (kept current)"
                            )
                    else:
                        project.env_vars[k] = v
                        res.added_env_var_keys.append(k)

        if CATEGORY_SCRIPT_WRAP in cats:
            wrap_decisions: dict[tuple[str, str], str] = {
                (c.kind, c.interpreter): c.decision
                for c in report.script_wrap_conflicts
            }
            for attr in ("script_prefix", "script_suffix"):
                kind_token = "prefix" if attr == "script_prefix" else "suffix"
                for k, v in (s.get(attr) or {}).items():
                    cur_d: dict[str, str] = getattr(project, attr)

                    if k in cur_d and cur_d[k]:
                        if cur_d[k] != v:
                            decision = wrap_decisions.get(
                                (kind_token, k), SCRIPT_WRAP_DECISION_KEEP,
                            )

                            if decision == SCRIPT_WRAP_DECISION_OVERWRITE:
                                cur_d[k] = v
                                res.modifications.append(f"{attr}.{k}")
                    else:
                        had_key = k in cur_d
                        cur_d[k] = v

                        if not had_key:
                            res.added_script_wrap_keys.append((attr, k))

        # locks - default silent reuse
        lock_decisions = {c.incoming_name: c for c in report.lock_conflicts}
        for ln in ((s.get("locks") or []) if CATEGORY_LOCKS in cats else []):
            if not ln:
                continue

            if ln not in project.locks:
                project.locks.append(ln)
                res.added_lock_names.append(ln)
                continue

            conflict = lock_decisions.get(ln)

            if conflict is None:
                lock_remap[ln] = ln
                continue

            decision = conflict.decision
            if decision == LOCK_DECISION_RENAME:
                new_name = (
                    conflict.rename_to.strip() or f"{ln} (imported)"
                )

                while new_name in project.locks:
                    new_name = f"{new_name}_2"

                project.locks.append(new_name)
                res.added_lock_names.append(new_name)
                lock_remap[ln] = new_name
            else:
                lock_remap[ln] = ln

        # file_ids - remap drives {ID}/[ID] rewrite in incoming bodies
        file_id_decisions = {
            c.incoming_id: c for c in report.file_id_conflicts
        }
        for fd in (
            (data.get("file_ids") or []) if CATEGORY_FILE_IDS in cats else []
        ):
            fid = fd.get("id")
            if not fid:
                continue

            ex = project.file_ids.get(fid)
            if ex is None:
                project.file_ids[fid] = FileIDRule(
                    id=fid,
                    pattern=fd.get("pattern", ""),
                    description=fd.get("description", ""),
                    color=fd.get("color", ""),
                    editor_allowed=bool(fd.get("editor_allowed", False)),
                )

                res.added_file_ids.append(fid)
                continue

            conflict = file_id_decisions.get(fid)
            if conflict is None or conflict.fields_equal:
                if conflict is not None:
                    file_id_remap[fid] = fid
                continue

            decision = conflict.decision

            if decision in (FILE_ID_DECISION_REUSE, FILE_ID_DECISION_KEEP_SOURCE):
                file_id_remap[fid] = fid
                res.modifications.append(f"file_id.{fid}")

            elif decision == FILE_ID_DECISION_KEEP_INCOMING:
                ex.pattern = fd.get("pattern", ex.pattern)
                ex.description = fd.get("description", ex.description)
                ex.color = fd.get("color", ex.color)
                ex.editor_allowed = bool(
                    fd.get("editor_allowed", ex.editor_allowed)
                )
                file_id_remap[fid] = fid
                res.modifications.append(f"file_id.{fid}")

            elif decision == FILE_ID_DECISION_RENAME:
                new_name = (
                    conflict.rename_to.strip()
                    or _make_unique_file_id_name(project, fid)
                )

                if new_name in project.file_ids:
                    new_name = _make_unique_file_id_name(project, fid)

                project.file_ids[new_name] = FileIDRule(
                    id=new_name,
                    pattern=fd.get("pattern", ""),
                    description=fd.get("description", ""),
                    color=fd.get("color", ""),
                    editor_allowed=bool(fd.get("editor_allowed", False)),
                )

                res.added_file_ids.append(new_name)
                file_id_remap[fid] = new_name

    # ---- groups (union new + legacy locations) ----
    if CATEGORY_GROUPS in cats:
        s_for_labels = data.get("settings") or {}
        in_labels = dict((s_for_labels.get("labels") or {}))
        in_labels.update(data.get("labels") or {})
        label_decisions = {c.incoming_name: c for c in report.label_conflicts}

        for k, v in in_labels.items():
            if k not in project.labels:
                project.labels[k] = _arc_to_group(v)
                res.added_label_names.append(k)
                continue

            conflict = label_decisions.get(k)

            if conflict is None:
                continue

            decision = conflict.decision

            if decision in (LABEL_DECISION_REUSE, LABEL_DECISION_KEEP_SOURCE):
                label_remap[k] = k
                res.modifications.append(f"labels.{k}")

            elif decision == LABEL_DECISION_KEEP_INCOMING:
                project.labels[k] = _arc_to_group(v)
                label_remap[k] = k
                res.modifications.append(f"labels.{k}")

            elif decision == LABEL_DECISION_RENAME:
                new_name = conflict.rename_to.strip() or f"{k}_imported"

                while new_name in project.labels:
                    new_name = f"{new_name}_2"

                grp = _arc_to_group(v)
                try:
                    project.add_label(
                        new_name, grp.color or None,
                        description=grp.description,
                        display_name=grp.display_name,
                    )
                except Exception:
                    project.labels[new_name] = grp

                res.added_label_names.append(new_name)
                label_remap[k] = new_name

    # safety net: backfill groups imported nodes reference even when groups unticked
    if CATEGORY_NODES in cats:
        s_for_labels = data.get("settings") or {}
        in_labels_safety = dict((s_for_labels.get("labels") or {}))
        in_labels_safety.update(data.get("labels") or {})

        for k, v in in_labels_safety.items():
            if k not in project.labels:
                project.labels[k] = _arc_to_group(v)
                res.added_label_names.append(k)

    # ---- build / test sets ----

    cmd_id_remap: dict[str, str] = {}
    test_id_remap: dict[str, str] = {}

    def _apply_set_decisions(
        in_list: list[dict],
        live_pool: dict[str, CommandSet],
        conflicts: list[SetConflict],
        kind: str,
        remap: dict[str, str],
        added_ids: list[str],
    ) -> None:
        by_in_id = {c.incoming_id: c for c in conflicts}
        for sd in in_list:
            in_id = sd.get("id") or ""

            if not in_id:
                continue

            inc_body = _rewrite_set_body_for_file_id_remap(
                sd.get("body", ""), file_id_remap,
            )
            inc_lock = lock_remap.get(
                sd.get("lock", "") or "",
                sd.get("lock", "") or "",
            )

            conflict = by_in_id.get(in_id)
            if conflict is None:
                live_id = (
                    in_id if in_id not in live_pool
                    else uuid.uuid4().hex[:8]
                )

                cs = CommandSet(
                    name=sd.get("name", ""),
                    body=inc_body,
                    description=sd.get("description", ""),
                    interpreter=sd.get("interpreter", Interpreter.WSL_BASH),
                    id=live_id,
                    lock=inc_lock,
                    use_global_prefix=bool(sd.get("use_global_prefix", True)),
                    use_global_suffix=bool(sd.get("use_global_suffix", True)),
                )

                live_pool[live_id] = cs
                remap[in_id] = live_id
                added_ids.append(live_id)
                continue

            decision = conflict.decision
            if conflict.bodies_equal and decision == SET_DECISION_REUSE:
                remap[in_id] = conflict.existing_id
                continue

            if decision in (SET_DECISION_REUSE, SET_DECISION_KEEP_SOURCE):
                remap[in_id] = conflict.existing_id
                if not conflict.bodies_equal:
                    res.modifications.append(
                        f"{kind}_set.{conflict.incoming_name}"
                    )
            elif decision == SET_DECISION_KEEP_INCOMING:
                ex = live_pool.get(conflict.existing_id)
                if ex is not None:
                    ex.body = inc_body
                    ex.description = sd.get("description", ex.description)
                    ex.interpreter = sd.get("interpreter", ex.interpreter)
                    ex.lock = inc_lock
                    ex.use_global_prefix = bool(sd.get(
                        "use_global_prefix", ex.use_global_prefix,
                    ))
                    ex.use_global_suffix = bool(sd.get(
                        "use_global_suffix", ex.use_global_suffix,
                    ))

                remap[in_id] = conflict.existing_id
                res.modifications.append(f"{kind}_set.{conflict.incoming_name}")

            elif decision == SET_DECISION_RENAME:
                new_name = (
                    conflict.rename_to.strip()
                    or _make_unique_set_name(project, conflict.incoming_name, kind)
                )
                live_id = uuid.uuid4().hex[:8]

                cs = CommandSet(
                    name=new_name,
                    body=inc_body,
                    description=sd.get("description", ""),
                    interpreter=sd.get("interpreter", Interpreter.WSL_BASH),
                    id=live_id,
                    lock=inc_lock,
                    use_global_prefix=bool(sd.get("use_global_prefix", True)),
                    use_global_suffix=bool(sd.get("use_global_suffix", True)),
                )
                
                live_pool[live_id] = cs
                remap[in_id] = live_id
                added_ids.append(live_id)

            else:
                remap[in_id] = conflict.existing_id

    if CATEGORY_BUILD_SETS in cats and in_cmd_list:
        _next_stage()
    if CATEGORY_BUILD_SETS in cats:
        for sd in in_cmd_list:
            rep.tick(sd.get("name", ""))
        _apply_set_decisions(
            in_cmd_list,
            project.command_sets,
            report.build_set_conflicts,
            "build", cmd_id_remap, res.added_command_set_ids,
        )

    if CATEGORY_TEST_SETS in cats and in_test_list:
        _next_stage()
    if CATEGORY_TEST_SETS in cats:
        for sd in in_test_list:
            rep.tick(sd.get("name", ""))
        _apply_set_decisions(
            in_test_list,
            project.test_sets,
            report.test_set_conflicts,
            "test", test_id_remap, res.added_test_set_ids,
        )

    # auto-register locks referenced by sets (mirrors Project.load)
    for cs in list(project.command_sets.values()) + list(project.test_sets.values()):
        lk = (getattr(cs, "lock", "") or "").strip()
        if lk and lk not in project.locks:
            project.locks.append(lk)
            res.added_lock_names.append(lk)

    # ---- nodes ----

    node_id_remap: dict[str, str] = {}

    if CATEGORY_NODES in cats:
        # pass 1: resolve remap targets
        in_nodes = list(data.get("nodes", []) or [])
        existing_node_by_id = dict(project.nodes)

        for nd in in_nodes:
            in_id = nd.get("id") or ""
            conflict = next(
                (c for c in report.node_conflicts if c.incoming_id == in_id),
                None,
            )

            if conflict is None:
                live_id = (
                    in_id if in_id and in_id not in existing_node_by_id
                    else uuid.uuid4().hex[:8]
                )
                node_id_remap[in_id] = live_id

            elif conflict.decision == NODE_DECISION_REUSE:
                node_id_remap[in_id] = conflict.existing_id
                res.modifications.append(f"node.{conflict.incoming_name}")

            else:
                live_id = uuid.uuid4().hex[:8]
                node_id_remap[in_id] = live_id

        # pass 2: add / merge nodes
        if in_nodes:
            _next_stage()

        for nd in in_nodes:
            rep.tick(nd.get("name", ""))
            in_id = nd.get("id") or ""
            live_id = node_id_remap.get(in_id, in_id)
            conflict = next(
                (c for c in report.node_conflicts if c.incoming_id == in_id),
                None,
            )

            if conflict is not None and conflict.decision == NODE_DECISION_REUSE:
                _merge_into_existing_node(
                    project, info, nd, conflict,
                    cmd_id_remap, test_id_remap, node_id_remap,
                    cats, res, progress_cb,
                )
                continue

            # strip the "group." prefix off the persisted full path
            raw_in_name = nd.get("name") or ""
            in_lbl_raw = nd.get("label") or ""
            pref, rest = split_node_path(raw_in_name)
            new_name = _sanitize_segment(
                rest if (pref and pref == in_lbl_raw) else raw_in_name
            )

            known = {f.name for f in dataclasses.fields(Node)}
            clean = {k: v for k, v in nd.items() if k in known}
            clean["id"] = live_id

            inc_label = clean.get("label") or ""
            if inc_label and inc_label in label_remap:
                clean["label"] = label_remap[inc_label]

            if conflict is not None and conflict.decision == NODE_DECISION_SEPARATE:
                requested = conflict.rename_to.strip()
                if requested:
                    new_name = _sanitize_segment(requested)
                else:
                    new_name = _make_unique_node_name(
                        project, new_name,
                        label=clean.get("label") or "",
                    )

            clean["name"] = new_name

            # re-anchor "Keep separate" nodes near the existing one
            if (
                conflict is not None
                and conflict.decision == NODE_DECISION_SEPARATE
            ):
                ex_node = project.nodes.get(conflict.existing_id)
                if ex_node is not None:
                    nx, ny = _find_free_position_near(
                        project, ex_node.x, ex_node.y,
                        exclude_id=ex_node.id,
                    )
                    clean["x"] = nx
                    clean["y"] = ny

            # remap parent ids; drop unmapped
            new_parents = []
            for pid in clean.get("parent_ids", []) or []:
                mapped = node_id_remap.get(pid)
                if mapped:
                    new_parents.append(mapped)

            clean["parent_ids"] = new_parents

            cs_in = clean.get("command_set")
            if cs_in:
                clean["command_set"] = cmd_id_remap.get(cs_in, cs_in)

                if clean["command_set"] not in project.command_sets:
                    clean["command_set"] = None

            ts_in = clean.get("test_set")
            if ts_in:
                clean["test_set"] = test_id_remap.get(ts_in, ts_in)

                if clean["test_set"] not in project.test_sets:
                    clean["test_set"] = None

            if CATEGORY_NODE_RESULTS not in cats:
                clean["last_exit_code"] = None
                clean["last_test_exit_code"] = None
                clean["last_accuracy"] = None
                clean["last_build_duration"] = None
                clean["last_test_duration"] = None
                clean["generated_files"] = []
                clean["test_generated_files"] = []

                if (
                    clean.get("kind") == NodeKind.BUILD
                    and not clean.get("command_set")
                ):
                    clean["build_state"] = BuildState.MANUAL
                else:
                    clean["build_state"] = BuildState.NEW

                clean["test_state"] = TestState.NONE

            try:
                node = Node(**clean)
            except TypeError:
                continue
            try:
                project.add_node(node)
            except ValueError:
                continue

            res.added_node_ids.append(node.id)
            _import_node_files(
                project, info, in_id, node, cats, res, progress_cb,
            )

        # waypoints - remap and merge
        for k, pts in (data.get("edge_waypoints") or {}).items():
            try:
                src_id, _, dst_id = k.partition("->")
            except ValueError:
                continue

            src_live = node_id_remap.get(src_id, src_id)
            dst_live = node_id_remap.get(dst_id, dst_id)

            if src_live in project.nodes and dst_live in project.nodes:
                project.edge_waypoints[f"{src_live}->{dst_live}"] = [
                    list(pt) for pt in pts
                ]

        # global_paths ride with the nodes category
        for p in (data.get("global_paths") or []):
            if p not in project.global_paths:
                project.global_paths.append(p)
                res.added_global_paths.append(p)

    # comments - same-text + near-position folds onto existing
    if CATEGORY_COMMENTS in cats:
        existing = list(project.comments)
        for cd in (data.get("comments") or []):
            known = {f.name for f in dataclasses.fields(Comment)}

            clean = {k: v for k, v in cd.items() if k in known}
            clean.pop("id", None)

            text = clean.get("text", "") or ""

            x = float(clean.get("x", 0.0) or 0.0)
            y = float(clean.get("y", 0.0) or 0.0)

            if _comment_dedup_match(existing, text, x, y):
                res.merged_comment_count += 1
                continue
            try:
                new_comment = Comment(**clean)
            except TypeError:
                continue

            project.comments.append(new_comment)
            res.added_comment_ids.append(new_comment.id)
            # dedup subsequent incoming comments against this one too
            existing.append(new_comment)

    # ---- globals / shared files (raw file copy) ----

    if CATEGORY_GLOBALS in cats:
        if (
            report.global_overlap is not None
            and report.global_overlap.decision == RESOURCE_DECISION_MERGE
            and report.global_overlap.overlapping
        ):
            res.modifications.append(
                f"global({len(report.global_overlap.overlapping)} overwrites)"
            )
        if _zip_count("global/"):
            _next_stage()

        added = _copy_archive_subtree(
            info.zip_path, "global/", project.global_dir(),
            allow_overwrite=(
                report.global_overlap is None
                or report.global_overlap.decision == RESOURCE_DECISION_MERGE
            ),
            progress_cb=progress_cb,
            tick_cb=rep.tick,
        )
        res.added_global_files.extend(added)

    if CATEGORY_SHARED in cats:
        if (
            report.shared_overlap is not None
            and report.shared_overlap.decision == RESOURCE_DECISION_MERGE
            and report.shared_overlap.overlapping
        ):
            res.modifications.append(
                f"shared({len(report.shared_overlap.overlapping)} overwrites)"
            )

        if _zip_count("shared/"):
            _next_stage()

        added = _copy_archive_subtree(
            info.zip_path, "shared/", project.shared_dir(),
            allow_overwrite=(
                report.shared_overlap is None
                or report.shared_overlap.decision == RESOURCE_DECISION_MERGE
            ),
            progress_cb=progress_cb,
            tick_cb=rep.tick,
        )
        res.added_shared_files.extend(added)

    # force clean redo over fragile undo for these destructive cats
    if CATEGORY_GLOBALS in cats and res.added_global_files:
        res.modifications.append(
            f"global resources ({len(res.added_global_files)} file(s) imported)"
        )
    if CATEGORY_SHARED in cats and res.added_shared_files:
        res.modifications.append(
            f"shared files ({len(res.added_shared_files)} file(s) imported)"
        )

    # merging results/history onto an existing node can't cleanly undo
    any_node_merged = any(
        c.decision == NODE_DECISION_REUSE for c in report.node_conflicts
    )
    if CATEGORY_NODE_RESULTS in cats and any_node_merged:
        res.modifications.append("last outputs (merged onto existing node(s))")
    if CATEGORY_TIME_MACHINE in cats and any_node_merged:
        res.modifications.append(
            "time machine (snapshots merged onto existing node(s))"
        )

    res.summary_lines = _build_summary_lines(res, report, cats)
    rep.done()
    return res


def _import_node_files(
    project: Project,
    info: ArchiveInfo,
    incoming_id: str,
    node: Node,
    cats: set[str],
    res: ApplyResult,
    progress_cb: Callable[[str], None] | None,
) -> None:
    """
    copy files/ and optional history/ onto a freshly-added node folder
    """
    if node.kind == NodeKind.GROUP_OUTPUT:
        return

    node_dir = project.node_dir(node)
    node_dir.mkdir(parents=True, exist_ok=True)

    files_prefix = f"{_node_archive_dir(incoming_id)}/files/"
    hist_prefix = f"{_node_archive_dir(incoming_id)}/history/"

    with zipfile.ZipFile(info.zip_path, "r") as zf:
        for m in zf.infolist():
            if m.is_dir():
                continue
            name = m.filename

            if name.startswith(files_prefix):
                rel = name[len(files_prefix):]
                if not rel:
                    continue
                if progress_cb is not None:
                    progress_cb(name)
                _stream_extract(zf, m, node_dir / rel)

            elif (
                name.startswith(hist_prefix)
                and CATEGORY_TIME_MACHINE in cats
            ):
                rel = name[len(hist_prefix):]
                if not rel:
                    continue
                if progress_cb is not None:
                    progress_cb(name)
                _stream_extract(
                    zf, m,
                    node_dir / _run_history.HISTORY_DIRNAME / rel,
                )

    # trim to run_history_depth
    try:
        _run_history._trim(project, node, int(project.run_history_depth))
    except (OSError, AttributeError):
        pass


def _merge_into_existing_node(
    project: Project,
    info: ArchiveInfo,
    incoming_dict: dict,
    conflict: NodeConflict,
    cmd_id_remap: dict[str, str],
    test_id_remap: dict[str, str],
    node_id_remap: dict[str, str],
    cats: set[str],
    res: ApplyResult,
    progress_cb: Callable[[str], None] | None,
) -> None:
    """
    fold incoming node into existing - results replaced when incoming is fresher
    """
    existing = project.nodes.get(conflict.existing_id)
    if existing is None:
        return

    if (
        CATEGORY_TIME_MACHINE in cats
        and conflict.incoming_history_max_ts > 0
    ):
        _merge_time_machine(
            project, info, conflict.incoming_id, existing, progress_cb,
        )

    if (
        CATEGORY_NODE_RESULTS in cats
        and conflict.incoming_history_max_ts > conflict.existing_history_max_ts
    ):
        _replace_node_results(
            project, info, conflict.incoming_id,
            existing, incoming_dict, progress_cb,
        )
        in_cmd = incoming_dict.get("command_set")
        if in_cmd:
            mapped = cmd_id_remap.get(in_cmd, in_cmd)
            if mapped in project.command_sets:
                existing.command_set = mapped

        in_test = incoming_dict.get("test_set")
        if in_test:
            mapped = test_id_remap.get(in_test, in_test)
            if mapped in project.test_sets:
                existing.test_set = mapped

    # union incoming parent edges onto existing
    seen_parents = set(existing.parent_ids)
    for pid in incoming_dict.get("parent_ids") or []:
        mapped = node_id_remap.get(pid)

        if mapped and mapped != existing.id and mapped not in seen_parents:
            try:
                project.set_parents(
                    existing.id, list(existing.parent_ids) + [mapped],
                )
                seen_parents.add(mapped)
            except ValueError:
                continue


def _merge_time_machine(
    project: Project,
    info: ArchiveInfo,
    incoming_id: str,
    existing: Node,
    progress_cb: Callable[[str], None] | None,
) -> None:
    """
    stream archive history into existing node's history dir, then trim
    """
    hist_prefix = f"{_node_archive_dir(incoming_id)}/history/"
    target_hist = _run_history.history_dir(project, existing)
    target_hist.mkdir(parents=True, exist_ok=True)

    existing_revs = (
        {p.name for p in target_hist.iterdir() if p.is_dir()}
        if target_hist.is_dir() else set()
    )

    with zipfile.ZipFile(info.zip_path, "r") as zf:
        archive_revs: set[str] = set()
        for m in zf.infolist():
            if m.is_dir():
                continue

            if not m.filename.startswith(hist_prefix):
                continue

            rest = m.filename[len(hist_prefix):]

            if "/" not in rest:
                continue

            rev = rest.split("/", 1)[0]
            archive_revs.add(rev)

        rev_remap: dict[str, str] = {}
        for rev in archive_revs:
            if rev in existing_revs:
                n = 2
                cand = f"{rev}_imp{n}"
                while cand in existing_revs:
                    n += 1
                    cand = f"{rev}_imp{n}"

                rev_remap[rev] = cand
                existing_revs.add(cand)

            else:
                existing_revs.add(rev)

        for m in zf.infolist():
            if m.is_dir():
                continue
            if not m.filename.startswith(hist_prefix):
                continue

            rel = m.filename[len(hist_prefix):]

            if not rel:
                continue

            rev, _, sub = rel.partition("/")
            new_rev = rev_remap.get(rev, rev)
            if progress_cb is not None:
                progress_cb(m.filename)
            _stream_extract(zf, m, target_hist / new_rev / sub)

    try:
        _run_history._trim(project, existing, int(project.run_history_depth))
    except (OSError, AttributeError):
        pass


def _replace_node_results(
    project: Project,
    info: ArchiveInfo,
    incoming_id: str,
    existing: Node,
    incoming_dict: dict,
    progress_cb: Callable[[str], None] | None,
) -> None:
    """
    wipe existing generated files + run state, repopulate from incoming
    """
    node_dir = project.node_dir(existing)

    for nm in (
        (existing.generated_files or [])
        + (existing.test_generated_files or [])
    ):
        try:
            (node_dir / nm).unlink(missing_ok=True)
        except OSError:
            pass

    files_prefix = f"{_node_archive_dir(incoming_id)}/files/"
    with zipfile.ZipFile(info.zip_path, "r") as zf:
        for m in zf.infolist():
            if m.is_dir() or not m.filename.startswith(files_prefix):
                continue

            rel = m.filename[len(files_prefix):]

            if not rel:
                continue

            if progress_cb is not None:
                progress_cb(m.filename)
            _stream_extract(zf, m, node_dir / rel)

    existing.generated_files = list(incoming_dict.get("generated_files") or [])
    existing.test_generated_files = list(
        incoming_dict.get("test_generated_files") or []
    )
    existing.last_exit_code = incoming_dict.get("last_exit_code")
    existing.last_test_exit_code = incoming_dict.get("last_test_exit_code")
    existing.last_accuracy = incoming_dict.get("last_accuracy")
    existing.last_build_duration = incoming_dict.get("last_build_duration")
    existing.last_test_duration = incoming_dict.get("last_test_duration")
    existing.build_state = incoming_dict.get("build_state") or BuildState.NEW
    existing.test_state = incoming_dict.get("test_state") or TestState.NONE


def _copy_archive_subtree(
    zip_path: Path,
    prefix: str,
    dest_root: Path,
    *,
    allow_overwrite: bool,
    progress_cb: Callable[[str], None] | None = None,
    tick_cb: Callable[[str], None] | None = None,
) -> list[Path]:
    """
    stream prefix members into dest_root; return newly-added paths only
    """
    added: list[Path] = []
    dest_root.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        for m in zf.infolist():
            if m.is_dir() or not m.filename.startswith(prefix):
                continue

            rel = m.filename[len(prefix):]

            if not rel:
                continue

            target = dest_root / rel
            if target.exists() and not allow_overwrite:
                continue

            existed_before = target.exists()
            if progress_cb is not None:
                progress_cb(m.filename)
            if tick_cb is not None:
                tick_cb(rel)
            _stream_extract(zf, m, target)

            if not existed_before:
                added.append(target)

    return added


def _build_summary_lines(
    res: ApplyResult,
    report: ConflictReport,
    cats: set[str],
) -> list[str]:
    """
    bullet list for the final confirmation page
    """
    out: list[str] = []

    if res.added_node_ids:
        out.append(f"Will add {len(res.added_node_ids)} node(s)")
    reused = sum(
        1 for c in report.node_conflicts
        if c.decision == NODE_DECISION_REUSE
    )
    if reused:
        out.append(f"Will merge {reused} node(s) into existing ones")

    if res.added_command_set_ids:
        out.append(f"Will add {len(res.added_command_set_ids)} build set(s)")
    bs_overwrite = sum(
        1 for c in report.build_set_conflicts
        if c.decision == SET_DECISION_KEEP_INCOMING
    )
    if bs_overwrite:
        out.append(f"Will overwrite {bs_overwrite} existing build set(s)")

    if res.added_test_set_ids:
        out.append(f"Will add {len(res.added_test_set_ids)} test set(s)")
    ts_overwrite = sum(
        1 for c in report.test_set_conflicts
        if c.decision == SET_DECISION_KEEP_INCOMING
    )
    if ts_overwrite:
        out.append(f"Will overwrite {ts_overwrite} existing test set(s)")

    if res.added_global_files:
        out.append(f"Will add {len(res.added_global_files)} global file(s)")
    if (
        report.global_overlap
        and report.global_overlap.decision == RESOURCE_DECISION_MERGE
        and report.global_overlap.overlapping
    ):
        out.append(
            f"Will overwrite {len(report.global_overlap.overlapping)} "
            f"existing global file(s)"
        )

    if res.added_shared_files:
        out.append(f"Will add {len(res.added_shared_files)} shared file(s)")
    if (
        report.shared_overlap
        and report.shared_overlap.decision == RESOURCE_DECISION_MERGE
        and report.shared_overlap.overlapping
    ):
        out.append(
            f"Will overwrite {len(report.shared_overlap.overlapping)} "
            f"existing shared file(s)"
        )

    if res.added_file_ids:
        out.append(f"Will add {len(res.added_file_ids)} File ID rule(s)")
    if res.added_label_names:
        out.append(f"Will add {len(res.added_label_names)} group(s)")
    if res.added_lock_names:
        out.append(f"Will add {len(res.added_lock_names)} lock(s)")

    if not out:
        out.append("Nothing to import.")
    return out


def rollback_apply(project: Project, res: ApplyResult) -> None:
    """
    undo a clean import - caller must check not res.is_irreversible first
    """
    # nodes first (folders + edges)
    for nid in list(res.added_node_ids):
        if nid in project.nodes:
            try:
                project.remove_node(nid, delete_folder=True)
            except (OSError, ValueError):
                project.nodes.pop(nid, None)

    for sid in res.added_command_set_ids:
        project.command_sets.pop(sid, None)

    for sid in res.added_test_set_ids:
        project.test_sets.pop(sid, None)

    for fid in res.added_file_ids:
        project.file_ids.pop(fid, None)

    for ln in res.added_label_names:
        project.labels.pop(ln, None)

    for lk in res.added_lock_names:
        if lk in project.locks:
            try:
                project.locks.remove(lk)
            except ValueError:
                pass

    added_cids = set(res.added_comment_ids)
    if added_cids:
        project.comments[:] = [
            c for c in project.comments if c.id not in added_cids
        ]

    for k in res.added_env_var_keys:
        project.env_vars.pop(k, None)

    for p in res.added_path_append_entries:
        try:
            project.path_append.remove(p)
        except ValueError:
            pass

    for p in res.added_ignore_patterns:
        try:
            project.ignore_patterns.remove(p)
        except ValueError:
            pass

    for p in res.added_global_paths:
        try:
            project.global_paths.remove(p)
        except ValueError:
            pass

    # only freshly-added wrap keys reach here - overwrites blocked upstream
    for attr, interp in res.added_script_wrap_keys:
        d = getattr(project, attr, None)
        if isinstance(d, dict):
            d.pop(interp, None)

    for p in res.added_global_files:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass
        
    for p in res.added_shared_files:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass
