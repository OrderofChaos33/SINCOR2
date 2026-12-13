"""Read-only loader and validator for the defi task catalog.

The catalog directory holds one JSON file per product. Each file is either a
list of task objects or an object with a "tasks" list. A task object carries:
task_key, project_id, project_name, phase, title, description, skill, tags,
bounty_axm, effort, depends_on (list of task_keys), and optionally "accepts"
(a shell command string).

This module never writes to the catalog directory.
"""

from __future__ import annotations

import json
from pathlib import Path


class CatalogError(ValueError):
    """Raised when the catalog fails validation."""


class Catalog:
    """Validated, in-memory view of the task catalog."""

    def __init__(self, tasks):
        self._tasks = {}
        for task in tasks:
            key = task["task_key"]
            if key in self._tasks:
                raise CatalogError(f"duplicate task_key: {key}")
            self._tasks[key] = task
        for task in tasks:
            for dep in task.get("depends_on") or []:
                if dep not in self._tasks:
                    raise CatalogError(
                        f"task {task['task_key']} depends on unknown task_key: {dep}"
                    )
        self._depths = {}
        self._check_cycles()

    def _check_cycles(self):
        # Iterative DFS with colors; a gray revisit is a cycle.
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {key: WHITE for key in self._tasks}
        for root in self._tasks:
            if color[root] != WHITE:
                continue
            stack = [(root, iter(self._tasks[root].get("depends_on") or []))]
            color[root] = GRAY
            while stack:
                key, it = stack[-1]
                advanced = False
                for dep in it:
                    if color[dep] == GRAY:
                        raise CatalogError(
                            f"dependency cycle detected involving task: {dep}"
                        )
                    if color[dep] == WHITE:
                        color[dep] = GRAY
                        stack.append(
                            (dep, iter(self._tasks[dep].get("depends_on") or []))
                        )
                        advanced = True
                        break
                if not advanced:
                    color[key] = BLACK
                    stack.pop()

    def __len__(self):
        return len(self._tasks)

    def __contains__(self, task_key):
        return task_key in self._tasks

    def get(self, task_key):
        return self._tasks.get(task_key)

    def keys(self):
        return self._tasks.keys()

    def tasks(self):
        """All task dicts, in load order."""
        return list(self._tasks.values())

    def by_product(self):
        """Dict of project_id -> list of task dicts (load order)."""
        grouped = {}
        for task in self._tasks.values():
            grouped.setdefault(task["project_id"], []).append(task)
        return grouped

    def depth(self, task_key):
        """Longest dependency chain ending at task_key (0 = no deps)."""
        if task_key in self._depths:
            return self._depths[task_key]
        # Iterative post-order to avoid recursion limits on deep chains.
        stack = [task_key]
        while stack:
            key = stack[-1]
            if key in self._depths:
                stack.pop()
                continue
            deps = self._tasks[key].get("depends_on") or []
            pending = [d for d in deps if d not in self._depths]
            if pending:
                stack.extend(pending)
                continue
            self._depths[key] = 0 if not deps else 1 + max(self._depths[d] for d in deps)
            stack.pop()
        return self._depths[task_key]

    @property
    def total_bounty(self):
        return sum(task.get("bounty_axm", 0) for task in self._tasks.values())


def load_catalog(catalog_dir):
    """Load and validate every *.json file in catalog_dir."""
    catalog_dir = Path(catalog_dir)
    if not catalog_dir.is_dir():
        raise CatalogError(f"catalog directory not found: {catalog_dir}")
    tasks = []
    for path in sorted(catalog_dir.glob("*.json")):
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            file_tasks = data
        elif isinstance(data, dict) and isinstance(data.get("tasks"), list):
            file_tasks = data["tasks"]
        else:
            raise CatalogError(
                f"{path.name}: expected a list of tasks or an object with a 'tasks' list"
            )
        for task in file_tasks:
            if not isinstance(task, dict) or not task.get("task_key"):
                raise CatalogError(f"{path.name}: task without a task_key: {task!r}")
            tasks.append(task)
    return Catalog(tasks)
