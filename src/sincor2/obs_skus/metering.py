"""OBS-02 G5 — the production meter service (monthly run + invoice feed).

Gap G5 (OBS-02-METERING-SPEC.md Part 2, section 5): "A scheduled
monthly meter run and invoice feed. The prototype is a manual reference
implementation, not a service. Nothing today turns meter records into
a PayPal charge; per-deployment subscription quantity updates are
unbuilt."

Scope of this module — records only
-----------------------------------
This module is the monthly meter run and the invoice FEED. It reads
each registered deployment's audit chain(s), verifies them, derives
billability, appends one Part 2 section 3 meter record per deployment
per month to an append-only JSONL meter log, and appends one invoice
feed line per billable record. Feed lines carry
``status: "staged_for_review"`` and ``payment_reference: None``: they
are data staged for founder review. This module makes NO PayPal calls,
NO network calls, and NO charges; turning a feed line into an actual
charge or a per-deployment subscription quantity update remains
unbuilt and founder-gated.

Scheduling: the cron/systemd wiring that invokes this monthly is
ops-side and out of scope. The deliverable here is the runnable entry
point a scheduler can call::

    python -m sincor2.obs_skus.metering --registry PATH --month YYYY-MM \
        --meter-log PATH [--invoice-feed PATH]

Counting semantics
------------------
The billable derivation replicates the reference prototype
(``metering/obs02_meter.py``, ``meter_chain()``) EXACTLY — the
prototype is the reference implementation of Part 2 steps 2–5:

* REGISTERED = first ``deployment.registered`` entry; fallback when a
  chain has none: the first entry of the chain, flagged
  ``LEGACY_NO_REGISTRATION`` (and its timestamp is the provisional
  registration time).
* DEREGISTERED = first ``deployment.deregistered`` entry at or after
  the registration time.
* Trial grace: deregistered within 72 hours of registration
  (``dereg - registered <= 72h``, the prototype's comparison) AND every
  entry in the deployment's whole life is a lifecycle action
  (``deployment.registered`` / ``deployment.heartbeat`` /
  ``deployment.deregistered``) -> not billable for any month.
* Billable for month M iff registered_at < end of M, AND (no
  deregistration OR deregistration >= start of M), AND at least one
  entry inside M, AND not a trial.
* ``active_days`` = distinct UTC dates with an entry in M, computed as
  the prototype does (distinct ``timestamp_ms // 86400000`` values).

On top of the prototype, per Part 2 section 4 and the landed G1–G4
modules:

* Step 1 verification: every chain of the deployment must pass
  ``AuditTrail.verify_chain()``; any failure produces a
  ``CHAIN_UNVERIFIABLE`` hold (Part 3) and NO meter record.
* Identity binding (G1): the merged entries' ``deployment_id_of`` must
  agree with the registry identity. A different stamped id, or
  conflicting stamps (``ValueError``), produces an ``IDENTITY_MISMATCH``
  hold — a chain is never metered under an identity its entries do not
  carry. LEGACY FALLBACK (G1's documented convention): when entries
  carry no stamp at all (pre-G1 chains), identity rests on the meter
  registry — one chain file per deployment — and the deployment is
  metered under the registry identity.
* ``PRE_REGISTRATION_ACTIVITY`` flag (Part 2 step 2): any entry —
  other than the registered entry itself — timestamped before the
  registration time. Counted as activity, but reported.
* Signing gate (G2): ``metering_signing_gate`` over the merged entries
  with the registry exceptions for this deployment+customer. When the
  gate passes via a stated exception, the record carries
  ``UNSIGNED_CHAIN_EXCEPTION``. When the gate BLOCKS, the deployment
  still gets a NOT-billable record (never a silent skip) whose flags
  carry ``SIGNING_GATE_BLOCKED`` plus the gate's full reason string, so
  the operator sees exactly why on the record itself. Flag naming:
  ``SIGNING_GATE_BLOCKED`` is the stable machine flag; the following
  flag entry is the human reason verbatim from the gate decision.

Multi-chain deployments (duplicate identity, Part 1/Part 3): entries
from all of the deployment's chains are merged, sorted by
``(timestamp_ms, seq)``, and metered ONCE under the one identity.
``derived_from.archive_head_hash`` is the head hash of the chain that
contains the last in-month entry, as that chain verified at meter time
(``verify_chain()``'s ``head_hash`` for that chain); when the month has
no entries it is the head of the chain containing the last entry
overall, and ``None`` when the deployment has no entries at all.
``derived_from.entries_checked`` is the total number of entries
verified across all of the deployment's chains.
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sincor2.obs_skus.audit_trail import AuditTrail, deployment_id_of
from sincor2.obs_skus.meter_registry import MeterRegistry
from sincor2.obs_skus.signing_policy import metering_signing_gate

__all__ = [
    "PRICE_USD",
    "FLAG_SIGNING_GATE_BLOCKED",
    "month_bounds_ms",
    "meter_deployment",
    "run_monthly_meter",
    "reconcile",
    "main",
]

SKU = "OBS-02"
PRICE_USD = 199
TRIAL_GRACE_MS = 72 * 3600 * 1000
LIFECYCLE_ACTIONS = {
    "deployment.registered",
    "deployment.heartbeat",
    "deployment.deregistered",
}

#: Stable flag on a meter record whose deployment was not billable
#: because the G2 signing gate blocked it; the gate's verbatim reason
#: follows as the next flag entry (see the module docstring).
FLAG_SIGNING_GATE_BLOCKED = "SIGNING_GATE_BLOCKED"

FLAG_PRE_REGISTRATION_ACTIVITY = "PRE_REGISTRATION_ACTIVITY"


def month_bounds_ms(month: str) -> Tuple[int, int]:
    """[start, end) bounds of a ``YYYY-MM`` month in epoch ms (UTC).

    Identical to the prototype's ``month_bounds_ms``.
    """
    year, mon = (int(p) for p in month.split("-"))
    start = calendar.timegm((year, mon, 1, 0, 0, 0, 0, 0, 0)) * 1000
    if mon == 12:
        end = calendar.timegm((year + 1, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000
    else:
        end = calendar.timegm((year, mon + 1, 1, 0, 0, 0, 0, 0, 0)) * 1000
    return start, end


def _fingerprint(verify_key_hex: Optional[str]) -> Optional[str]:
    """Verify-key fingerprint: first 16 hex chars, None when unsigned
    (Part 1 identity table)."""
    return str(verify_key_hex)[:16] if verify_key_hex else None


# ---------------------------------------------------------------------------
# Billable derivation — the prototype's meter_chain() semantics, exactly
# ---------------------------------------------------------------------------


def _derive(entries: List[Dict[str, Any]], month: str) -> Dict[str, Any]:
    """Apply the Part 1 billable-month rule to one deployment's merged
    entries (already sorted by ``(timestamp_ms, seq)``).

    Mirrors the prototype's ``meter_chain()``: same registered /
    deregistered derivation, same trial-grace comparison (``<=`` 72h,
    lifecycle-only across the whole life), same billable conjunction,
    same active-days computation. Adds the Part 2 step 2
    ``PRE_REGISTRATION_ACTIVITY`` flag, which the prototype does not
    compute (the spec assigns it to the production meter).
    """
    start, end = month_bounds_ms(month)
    registered_entry = next(
        (e for e in entries if e["action"] == "deployment.registered"), None
    )
    flags: List[str] = []
    if registered_entry is None:
        registered_at = entries[0]["timestamp_ms"] if entries else None
        flags.append("LEGACY_NO_REGISTRATION")
    else:
        registered_at = registered_entry["timestamp_ms"]
        if any(
            e is not registered_entry and e["timestamp_ms"] < registered_at
            for e in entries
        ):
            flags.append(FLAG_PRE_REGISTRATION_ACTIVITY)
    dereg_entry = next(
        (
            e
            for e in entries
            if e["action"] == "deployment.deregistered"
            and registered_at is not None
            and e["timestamp_ms"] >= registered_at
        ),
        None,
    )
    deregistered_at = dereg_entry["timestamp_ms"] if dereg_entry else None
    in_month = [e for e in entries if start <= e["timestamp_ms"] < end]
    trial = (
        deregistered_at is not None
        and registered_at is not None
        and deregistered_at - registered_at <= TRIAL_GRACE_MS
        and all(e["action"] in LIFECYCLE_ACTIONS for e in entries)
    )
    billable = bool(
        registered_at is not None
        and registered_at < end
        and (deregistered_at is None or deregistered_at >= start)
        and in_month
        and not trial
    )
    return {
        "registered_at_ms": registered_at,
        "deregistered_at_ms": deregistered_at,
        "in_month": in_month,
        "trial": trial,
        "flags": flags,
        "billable": billable,
    }


# ---------------------------------------------------------------------------
# Per-deployment metering
# ---------------------------------------------------------------------------


def _hold(kind: str, customer_id: str, deployment_id: str, month: str,
          detail: str) -> Dict[str, Any]:
    return {
        "kind": kind,
        "customer_id": customer_id,
        "deployment_id": deployment_id,
        "month": month,
        "detail": detail,
    }


def meter_deployment(
    registry_record: Dict[str, Any],
    month: str,
    *,
    exceptions: Iterable[Any] = (),
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Meter one registry deployment for ``month``.

    Returns ``(record, None)`` with a Part 2 section 3 meter record
    (billable or not), or ``(None, hold)`` when the deployment must not
    be metered at all: ``CHAIN_UNVERIFIABLE`` when any of its chains
    fails verification, ``IDENTITY_MISMATCH`` when the entries' stamped
    identity disagrees with (or conflicts inside) the registry identity.

    The record's ``record_id`` is the base ``_01`` form with
    ``corrects: None``; :func:`run_monthly_meter` rewrites both when
    the append-only meter log already holds a record for this
    deployment+month (corrected re-run).
    """
    customer_id = registry_record["customer_id"]
    deployment_id = registry_record["deployment_id"]
    chain_paths = list(registry_record.get("chain_paths") or [])

    # Step 1: verify EVERY chain; merge entries with their source chain.
    merged: List[Tuple[Dict[str, Any], int]] = []
    chain_head_hashes: List[str] = []
    entries_checked = 0
    for chain_idx, chain_path in enumerate(chain_paths):
        trail = AuditTrail(Path(chain_path), enabled=True)
        report = trail.verify_chain()
        if not report.get("ok"):
            kinds = sorted({f.get("kind", "?") for f in report.get("failures", [])})
            return None, _hold(
                "CHAIN_UNVERIFIABLE", customer_id, deployment_id, month,
                f"chain {chain_path} failed verification "
                f"({', '.join(kinds) or 'unknown failure'}); "
                f"failures={report.get('failures', [])}",
            )
        chain_entries = trail.entries()
        entries_checked += len(chain_entries)
        chain_head_hashes.append(report["head_hash"])
        merged.extend((entry, chain_idx) for entry in chain_entries)
    merged.sort(key=lambda pair: (pair[0]["timestamp_ms"], pair[0]["seq"]))
    entries = [entry for entry, _idx in merged]

    # Identity binding (G1): never meter a chain under an identity its
    # entries do not carry. No stamp at all = pre-G1 legacy chain,
    # metered under the registry identity (documented fallback).
    try:
        stamped_id = deployment_id_of(entries)
    except ValueError as exc:
        return None, _hold(
            "IDENTITY_MISMATCH", customer_id, deployment_id, month,
            f"conflicting deployment_id stamps on the deployment's "
            f"chains: {exc}",
        )
    if stamped_id is not None and stamped_id != deployment_id:
        return None, _hold(
            "IDENTITY_MISMATCH", customer_id, deployment_id, month,
            f"chain entries are stamped with deployment_id "
            f"{stamped_id!r} but the registry record is for "
            f"{deployment_id!r}; refusing to meter under an identity "
            f"the entries do not carry",
        )

    derived = _derive(entries, month)
    in_month_pairs = [
        pair for pair in merged
        if month_bounds_ms(month)[0] <= pair[0]["timestamp_ms"] < month_bounds_ms(month)[1]
    ]
    in_month = derived["in_month"]

    flags: List[str] = list(derived["flags"])

    # Signing gate (G2) over the merged entries.
    gate = metering_signing_gate(entries, deployment_id, customer_id, exceptions)
    billable = derived["billable"]
    if gate.billable_ok:
        for flag in gate.flags:  # UNSIGNED_CHAIN_EXCEPTION when excepted
            if flag not in flags:
                flags.append(flag)
    else:
        billable = False
        flags.append(FLAG_SIGNING_GATE_BLOCKED)
        flags.append(gate.reason)

    # Part 2 section 3 record fields.
    if in_month:
        last_in_month, last_chain_idx = in_month_pairs[-1]
        verify_key_fp = _fingerprint(last_in_month.get("verify_key"))
        head_hash = last_in_month["entry_hash"]
        first_seq = in_month[0]["seq"]
        last_seq = in_month[-1]["seq"]
        archive_head_hash = chain_head_hashes[last_chain_idx]
    else:
        verify_key_fp = _fingerprint(entries[-1].get("verify_key")) if entries else None
        head_hash = None
        first_seq = None
        last_seq = None
        archive_head_hash = (
            chain_head_hashes[merged[-1][1]] if merged else None
        )

    record = {
        "record_id": f"mtr_{month}_{deployment_id}_01",
        "sku": SKU,
        "customer_id": customer_id,
        "deployment_id": deployment_id,
        "verify_key_fp": verify_key_fp,
        "month": month,
        "registered_at_ms": derived["registered_at_ms"],
        "deregistered_at_ms": derived["deregistered_at_ms"],
        "entry_count": len(in_month),
        "active_days": len({e["timestamp_ms"] // 86400000 for e in in_month}),
        "agent_ids_seen": len({e["agent_id"] for e in in_month}),
        "first_seq": first_seq,
        "last_seq": last_seq,
        "head_hash": head_hash,
        "chain_verified": True,
        "flags": flags,
        "billable": billable,
        "amount_usd": PRICE_USD if billable else 0,
        "derived_from": {
            "archive_head_hash": archive_head_hash,
            "entries_checked": entries_checked,
        },
        "corrects": None,
    }
    return record, None


# ---------------------------------------------------------------------------
# Monthly run + invoice feed
# ---------------------------------------------------------------------------


def _append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, sort_keys=True) + "\n")
        fh.flush()


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _next_correction(existing: List[Dict[str, Any]], deployment_id: str,
                     month: str) -> Tuple[Optional[str], int]:
    """(previous record_id, next suffix) for a corrected re-run."""
    previous_id: Optional[str] = None
    previous_suffix = 0
    for rec in existing:
        if rec.get("deployment_id") == deployment_id and rec.get("month") == month:
            rid = str(rec.get("record_id", ""))
            try:
                suffix = int(rid.rsplit("_", 1)[1])
            except (IndexError, ValueError):
                suffix = 1
            if suffix >= previous_suffix:
                previous_suffix = suffix
                previous_id = rid
    return previous_id, previous_suffix + 1


def run_monthly_meter(
    registry: MeterRegistry,
    month: str,
    *,
    meter_log_path: Any,
    invoice_feed_path: Any = None,
) -> Dict[str, Any]:
    """Run the monthly meter over every deployment in ``registry``.

    Appends every meter record (billable or not) to the append-only
    JSONL meter log at ``meter_log_path``. On a re-run for the same
    deployment+month, the new record's ``corrects`` points at the
    previous record_id and its suffix increments (``_02``, ``_03``...).
    For each billable record, appends one invoice feed line to
    ``invoice_feed_path`` (when given) — a staged_for_review record,
    never a charge.

    Returns the summary dict: ``{month, records, holds, billable_count,
    invoice_total_usd, duplicate_identities}``.
    """
    meter_log = Path(meter_log_path)
    feed_path = Path(invoice_feed_path) if invoice_feed_path is not None else None
    existing = _load_jsonl(meter_log)

    records: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    billable_count = 0

    for deployment in registry.all_deployments():
        record, hold = meter_deployment(
            deployment,
            month,
            exceptions=registry.signing_exceptions_for(
                deployment["deployment_id"], deployment["customer_id"]
            ),
        )
        if hold is not None:
            holds.append(hold)
            continue
        assert record is not None
        previous_id, suffix = _next_correction(
            existing, record["deployment_id"], month
        )
        if previous_id is not None:
            record["record_id"] = (
                f"mtr_{month}_{record['deployment_id']}_{suffix:02d}"
            )
            record["corrects"] = previous_id
        _append_jsonl(meter_log, record)
        existing.append(record)
        records.append(record)

        if record["billable"]:
            billable_count += 1
            if feed_path is not None:
                _append_jsonl(feed_path, {
                    "month": month,
                    "customer_id": record["customer_id"],
                    "deployment_id": record["deployment_id"],
                    "meter_record_id": record["record_id"],
                    "quantity": 1,
                    "unit_amount_usd": PRICE_USD,
                    "amount_usd": PRICE_USD,
                    "currency": "USD",
                    "payment_reference": None,
                    "status": "staged_for_review",
                })

    return {
        "month": month,
        "records": records,
        "holds": holds,
        "billable_count": billable_count,
        "invoice_total_usd": PRICE_USD * billable_count,
        "duplicate_identities": registry.find_duplicate_identities(),
    }


# ---------------------------------------------------------------------------
# Part 3 reconciliation — the prototype's run() comparison
# ---------------------------------------------------------------------------


def reconcile(
    month: str,
    meter_records: Iterable[Dict[str, Any]],
    invoice_lines: Iterable[Dict[str, Any]],
    duplicate_findings: Iterable[Any] = (),
) -> Dict[str, Any]:
    """Compare metered billable deployments against invoiced lines for
    ``month`` (Part 3 procedure), replicating the prototype's ``run()``
    outputs: the discrepancy classes UNBILLED_ACTIVE / BILLED_INACTIVE /
    DUPLICATE_IDENTITY / AMOUNT_MISMATCH, ``correct_total_usd``,
    ``invoiced_total_usd``, and ``net_adjustment_usd`` =
    $199 x (|UNBILLED_ACTIVE| - |BILLED_INACTIVE|).

    ``duplicate_findings`` accepts the MeterRegistry finding dicts
    (each carrying ``deployment_ids`` and/or ``deployment_id``) or plain
    deployment_id strings.
    """
    billable_set = {
        rec["deployment_id"]
        for rec in meter_records
        if rec.get("billable") and rec.get("month", month) == month
    }
    invoiced_by_dep: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    invoiced_total = 0
    for line in invoice_lines:
        if line.get("month", month) != month:
            continue
        invoiced_by_dep[line["deployment_id"]].append(line)
        invoiced_total += line["amount_usd"]
    invoiced_set = set(invoiced_by_dep)

    duplicates = set()
    for finding in duplicate_findings or ():
        if isinstance(finding, str):
            duplicates.add(finding)
        elif isinstance(finding, dict):
            for dep in finding.get("deployment_ids") or []:
                duplicates.add(dep)
            if finding.get("deployment_id"):
                duplicates.add(finding["deployment_id"])

    discrepancies = {
        "UNBILLED_ACTIVE": sorted(billable_set - invoiced_set),
        "BILLED_INACTIVE": sorted(invoiced_set - billable_set),
        "DUPLICATE_IDENTITY": sorted(duplicates),
        "AMOUNT_MISMATCH": sorted(
            dep
            for dep, lines in invoiced_by_dep.items()
            if sum(l["amount_usd"] for l in lines) != PRICE_USD
        ),
    }
    return {
        "month": month,
        "billable_deployment_ids": sorted(billable_set),
        "billable_count": len(billable_set),
        "correct_total_usd": PRICE_USD * len(billable_set),
        "invoiced_total_usd": invoiced_total,
        "discrepancies": discrepancies,
        "net_adjustment_usd": (
            PRICE_USD * len(discrepancies["UNBILLED_ACTIVE"])
            - PRICE_USD * len(discrepancies["BILLED_INACTIVE"])
        ),
    }


# ---------------------------------------------------------------------------
# CLI entry point (the scheduler's deliverable; wiring itself is ops-side)
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    """Run one monthly meter pass and print the summary as JSON."""
    parser = argparse.ArgumentParser(
        prog="sincor2.obs_skus.metering",
        description=(
            "OBS-02 monthly meter run: meter records + staged invoice "
            "feed records. No charges are made."
        ),
    )
    parser.add_argument("--registry", required=True,
                        help="path to the meter registry JSON file")
    parser.add_argument("--month", required=True, help="billing month, YYYY-MM")
    parser.add_argument("--meter-log", required=True,
                        help="path to the append-only meter record log (JSONL)")
    parser.add_argument("--invoice-feed", default=None,
                        help="optional path to the invoice feed file (JSONL)")
    args = parser.parse_args(argv)

    registry = MeterRegistry(args.registry)
    summary = run_monthly_meter(
        registry,
        args.month,
        meter_log_path=args.meter_log,
        invoice_feed_path=args.invoice_feed,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
