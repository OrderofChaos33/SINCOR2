"""Queue-driven execution for the SINCOR build.

The plan lives in ``liveness/defi_catalog`` (1,000 tasks, dependency-ordered).
Execution state lives in an append-only event ledger. A runner executes one
task per invocation and closes it only against an acceptance command or
attested evidence.

    python -m sincor2.swarm status
    python -m sincor2.swarm next
    python -m sincor2.swarm run
    python -m sincor2.swarm publish --limit 10          # dry run
    python -m sincor2.swarm publish --limit 10 --live   # opens auctions
"""
from .catalog import Catalog, Task, load_catalog, repo_root
from .ledger import EventLedger, FoldResult, TaskState
from .publisher import Publisher, compose_listing
from .runner import Locked, RunResult, SwarmRunner

__all__ = [
    "Catalog", "Task", "load_catalog", "repo_root",
    "EventLedger", "FoldResult", "TaskState",
    "Publisher", "compose_listing",
    "Locked", "RunResult", "SwarmRunner",
]
