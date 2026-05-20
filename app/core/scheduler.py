from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model import Project, Node


@dataclass
class RunPlan:
    planned: set[str] = field(default_factory=set)
    finished: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    inflight: set[str] = field(default_factory=set)

    parallelism: int | None = None

    def is_done(self) -> bool:
        return self.planned.issubset(self.finished)

    def remaining(self) -> set[str]:
        return self.planned - self.finished - self.inflight

    def mark_inflight(self, node_id: str) -> None:
        self.inflight.add(node_id)

    def mark_finished(self, node_id: str, success: bool) -> None:
        self.inflight.discard(node_id)
        self.finished.add(node_id)

        if not success:
            self.failed.add(node_id)

    def cancel_remaining(self) -> set[str]:
        cancelled = self.remaining()
        self.finished.update(cancelled)

        return cancelled


def get_ready_nodes(project: Project, plan: RunPlan) -> list[str]:
    out: list[str] = []
    pending = plan.remaining()

    if not pending:
        return out

    for nid in pending:
        node = project.nodes.get(nid)
        if node is None:
            continue

        parents = get_physical_ancestor_ids(project, nid)
        in_plan_parents = [p for p in parents if p in plan.planned]

        if all(p in plan.finished for p in in_plan_parents):
            out.append(nid)

    return out


def _node_produces_files(node: Node) -> bool:
    kind = getattr(node, "kind", "build")

    if kind == "script":
        return bool((getattr(node, "script", "") or "").strip())

    return node.command_set is not None


def get_physical_ancestor_ids(project: Project, node_id: str) -> list[str]:
    node = project.nodes.get(node_id)

    if not node:
        return []

    out: list[str] = node.parent_ids.copy()

    for pid in node.parent_ids:
        parent = project.nodes.get(pid)
        if parent is None:
            continue
        if _node_produces_files(parent):
            continue

        grand_parents = get_physical_ancestor_ids(project, pid)
        out.extend(grand_parents)

    return out


def collect_unran_ancestors(
    project: Project,
    node_id: str,
    *,
    force_all: bool = False,
    exclude_target: bool = False,
) -> list[str]:
    """
    topological order of ancestor ids that still need to run before node_id.
    force_all re-adds already-finished ancestors, exclude_target drops node_id from the result
    """
    from .model import is_ran

    seen: set[str] = set()
    order: list[str] = []

    def visit(nid: str) -> None:
        if nid in seen:
            return

        seen.add(nid)

        node = project.nodes.get(nid)
        if node is None:
            return

        for pid in node.parent_ids:
            visit(pid)

        if not _node_produces_files(node):
            return
        if exclude_target and nid == node_id:
            return

        if force_all or nid == node_id or not is_ran(node):
            order.append(nid)

    visit(node_id)

    return order
