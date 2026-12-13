"""SINCOR swarm execution layer: the work queue over the defi catalog.

The catalog (liveness/defi_catalog/*.json) is the read-only plan. State is a
pure fold over an append-only event log (state/swarm/events.jsonl). The runner
is stateless: one task per invocation.

Standard library only. Nothing in this package imports the Flask app or
touches wallets, keys, treasury, the pool, or any money path.
"""

from .catalog import Catalog, CatalogError, load_catalog
from .state import TaskState, fold, is_startable, startable_keys
from .runner import Refusal, Runner, RunResult

__all__ = [
    "Catalog",
    "CatalogError",
    "load_catalog",
    "TaskState",
    "fold",
    "is_startable",
    "startable_keys",
    "Refusal",
    "Runner",
    "RunResult",
]
