"""Work catalog: the 1,000-task DeFi build breakdown, loaded and validated.

The catalog is the *plan* — it lives in ``liveness/defi_catalog/*.json`` and
is treated as read-only here. Execution state lives in the event ledger
(:mod:`sincor2.swarm.ledger`), never in this file. Keeping the two apart is
the whole point: a plan that records its own progress is a plan that lies.

Every task carries ``task_key``, ``project_id``, ``phase``, ``title``,
``description`` (deliverable + acceptance criteria in prose), ``bounty_axm``,
``effort`` and ``depends_on``. Nothing here invents work; if the catalog is
empty or malformed the loader says so rather than filling the gap.
"""
from __future__ import annotations

import glob
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

CATALOG_GLOB = "*.json"


def repo_root(start: Optional[Path] = None) -> Path:
    """Walk up from this module until a directory containing ``liveness``."""
    here = Path(start or __file__).resolve()
    for candidate in [here, *here.parents]:
        if (candidate / "liveness" / "defi_catalog").is_dir():
            return candidate
    raise RuntimeError("could not locate repository root (liveness/defi_catalog)")


@dataclass(frozen=True)
class Task:
    key: str
    project_id: str
    project_name: str
    phase: str
    title: str
    description: str
    bounty_axm: float
    effort: str
    depends_on: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    accepts: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "task_key": self.key,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "phase": self.phase,
            "title": self.title,
            "description": self.description,
            "bounty_axm": self.bounty_axm,
            "effort": self.effort,
            "depends_on": list(self.depends_on),
            "tags": list(self.tags),
            "accepts": self.accepts,
        }


@dataclass
class Catalog:
    tasks: Dict[str, Task] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)

    # -- lookups -------------------------------------------------------
    def __len__(self) -> int:
        return len(self.tasks)

    def __contains__(self, key: str) -> bool:
        return key in self.tasks

    def get(self, key: str) -> Task:
        return self.tasks[key]

    def by_project(self) -> Dict[str, List[Task]]:
        out: Dict[str, List[Task]] = {}
        for task in self.tasks.values():
            out.setdefault(task.project_id, []).append(task)
        for bucket in out.values():
            bucket.sort(key=lambda t: t.key)
        return out

    def total_bounty(self) -> float:
        return round(sum(t.bounty_axm for t in self.tasks.values()), 6)

    # -- graph ---------------------------------------------------------
    def eligible(self, closed: Iterable[str], in_flight: Iterable[str] = (),
                 blocked: Iterable[str] = ()) -> List[Task]:
        """Tasks whose dependencies are all closed and which are not already
        closed, blocked or in flight. Returned in catalog order (stable)."""
        closed_set, flight_set, blocked_set = set(closed), set(in_flight), set(blocked)
        out: List[Task] = []
        for task in self.tasks.values():
            if task.key in closed_set or task.key in blocked_set or task.key in flight_set:
                continue
            if all(dep in closed_set for dep in task.depends_on):
                out.append(task)
        return out

    def descendants(self, key: str) -> Set[str]:
        """Every task that transitively depends on ``key``."""
        children: Dict[str, Set[str]] = {}
        for task in self.tasks.values():
            for dep in task.depends_on:
                children.setdefault(dep, set()).add(task.key)
        seen: Set[str] = set()
        stack = list(children.get(key, ()))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(children.get(current, ()))
        return seen

    def validate(self) -> List[str]:
        """Structural problems: missing dependency refs, cycles, duplicates."""
        problems: List[str] = []
        for task in self.tasks.values():
            for dep in task.depends_on:
                if dep not in self.tasks:
                    problems.append(f"{task.key}: depends on unknown task {dep}")
        # iterative colouring DFS — the graph is 1,000 nodes deep in places
        WHITE, GRAY, BLACK = 0, 1, 2
        colour = {k: WHITE for k in self.tasks}
        for root in self.tasks:
            if colour[root] != WHITE:
                continue
            stack: List[tuple[str, int]] = [(root, 0)]
            colour[root] = GRAY
            path: List[str] = [root]
            while stack:
                node, idx = stack[-1]
                deps = [d for d in self.tasks[node].depends_on if d in self.tasks]
                if idx < len(deps):
                    stack[-1] = (node, idx + 1)
                    nxt = deps[idx]
                    if colour[nxt] == GRAY:
                        cycle = path[path.index(nxt):] + [nxt]
                        problems.append("cycle: " + " -> ".join(cycle))
                    elif colour[nxt] == WHITE:
                        colour[nxt] = GRAY
                        path.append(nxt)
                        stack.append((nxt, 0))
                else:
                    colour[node] = BLACK
                    stack.pop()
                    path.pop()
        return problems


def load_catalog(catalog_dir: Optional[Path] = None) -> Catalog:
    """Load every ``*.json`` task list in the catalog directory."""
    directory = Path(catalog_dir) if catalog_dir else repo_root() / "liveness" / "defi_catalog"
    catalog = Catalog()
    for path in sorted(glob.glob(str(Path(directory) / CATALOG_GLOB))):
        try:
            rows = json.loads(Path(path).read_text())
        except (OSError, json.JSONDecodeError) as err:
            catalog.problems.append(f"{os.path.basename(path)}: unreadable ({err})")
            continue
        if not isinstance(rows, list):
            catalog.problems.append(f"{os.path.basename(path)}: not a list of tasks")
            continue
        for row in rows:
            key = str(row.get("task_key") or "").strip()
            if not key:
                catalog.problems.append(f"{os.path.basename(path)}: task without task_key")
                continue
            if key in catalog.tasks:
                catalog.problems.append(f"{key}: duplicate task_key")
                continue
            catalog.tasks[key] = Task(
                key=key,
                project_id=str(row.get("project_id") or ""),
                project_name=str(row.get("project_name") or ""),
                phase=str(row.get("phase") or ""),
                title=str(row.get("title") or ""),
                description=str(row.get("description") or ""),
                bounty_axm=float(row.get("bounty_axm") or 0.0),
                effort=str(row.get("effort") or ""),
                depends_on=tuple(str(d) for d in (row.get("depends_on") or ())),
                tags=tuple(str(t) for t in (row.get("tags") or ())),
                accepts=(str(row["accepts"]) if row.get("accepts") else None),
            )
    catalog.problems.extend(catalog.validate())
    return catalog
