"""Live-fire drill for the Layer 3 dispatcher, in test scope only.

Builds a simulated component in a scratch dir: a journal of processed
items and a derived state file that has diverged from it (the classic
wedged-pass fault — derived state no longer folds from its own log) with
a stale heartbeat. Layer 2 is recorded as having already burned its two
repair attempts, so the dispatcher's trigger (a) fires. The swarm:

- diagnoser: reads the journal and the state file, finds the divergence;
- fixer: one allowed action — state_repair — re-folds the derived state
  from the journal and clears the wedge;
- verifier: independently re-reads both files from disk and checks the
  invariant (processed == journal length, not wedged).

The closing receipt is appended to the healing log the caller names and
is marked "drill": true. Nothing outside the scratch dir and that log is
touched; no production component is involved.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from .dispatcher import Dispatcher
from .faults import fault_from_dict

DRILL_COMPONENT = "drill-stuck-component"
JOURNAL_ENTRIES = 7


def _write_component(component_dir, now):
    component_dir.mkdir(parents=True, exist_ok=True)
    journal = component_dir / "journal.jsonl"
    with open(journal, "w", encoding="utf-8") as fh:
        for i in range(JOURNAL_ENTRIES):
            fh.write(json.dumps({"seq": i, "item": f"drill-item-{i}"}) + "\n")
    state = {
        "processed": 2,  # diverged: the journal holds JOURNAL_ENTRIES
        "wedged": True,
        "heartbeat_ts": (now - timedelta(minutes=45)).isoformat(),
    }
    (component_dir / "state.json").write_text(json.dumps(state, indent=2))
    return component_dir


def _journal_count(component_dir):
    lines = (component_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    return len([line for line in lines if line.strip()])


def _state_bytes(component_dir):
    return (component_dir / "state.json").read_bytes()


def run_drill(base_dir, healing_log_path, verifier_key, now):
    """Run the drill; return the verifier-signed healing receipt."""
    base_dir = Path(base_dir)
    component_dir = _write_component(base_dir / "component", now)

    fault = fault_from_dict({
        "fault_id": "flt-drill-001",
        "component": DRILL_COMPONENT,
        "fault_class": "wedged_pass",
        "first_seen": (now - timedelta(minutes=45)).isoformat(),
        "last_seen": now.isoformat(),
        "cadence_window_s": 600,
        "layer2_attempts": 2,
        "healed": False,
        "has_repair_path": True,
        "path": "other",
        "evidence": "derived state diverged from journal after two "
                    "Layer 2 repair attempts",
        "source": "drill",
    })

    dispatcher = Dispatcher(base_dir / "dispatcher-state",
                            healing_log_path=healing_log_path,
                            verifier_key=verifier_key)
    created = dispatcher.evaluate([fault], now=now)
    if len(created) != 1:
        raise RuntimeError("drill fault did not escalate")
    esc = created[0]

    def diagnoser(ctx):
        state = json.loads((component_dir / "state.json").read_text())
        return {"diagnosis": "derived state diverged from journal",
                "processed": state["processed"],
                "journal_entries": _journal_count(component_dir),
                "wedged": state["wedged"]}

    def fixer(ctx, diagnosis):
        # Actions are data. The effect handler below is the component
        # adapter: the only channel through which an action takes effect.
        return [{"kind": "state_repair",
                 "description": "re-fold derived state from journal, clear wedge"}]

    def effect_handler(action):
        if action["kind"] == "state_repair":
            state = {
                "processed": _journal_count(component_dir),
                "wedged": False,
                "heartbeat_ts": now.isoformat(),
            }
            (component_dir / "state.json").write_text(json.dumps(state, indent=2))

    def verifier(ctx):
        # Independent: re-reads both files from disk, trusts nothing the
        # fixer reported.
        state = json.loads((component_dir / "state.json").read_text())
        expected = _journal_count(component_dir)
        ok = state["processed"] == expected and state["wedged"] is False
        return {"method": "re-read state.json and journal.jsonl from disk",
                "result": "pass" if ok else "fail",
                "details": f"processed={state['processed']} journal={expected} "
                           f"wedged={state['wedged']}"}

    receipt = dispatcher.run_swarm(
        esc.escalation_id, diagnoser=diagnoser, fixer=fixer, verifier=verifier,
        effect_handler=effect_handler,
        owners={"diagnoser": "drill-diagnoser", "fixer": "drill-fixer",
                "verifier": "drill-verifier"},
        state_probe=lambda: _state_bytes(component_dir),
        now=now + timedelta(minutes=5),
        receipt_extra={"drill": True},
    )
    return receipt
