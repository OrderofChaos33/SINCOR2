"""Memory ledger: append-only records, hash chain, supersede, conflicts, freeze."""
from __future__ import annotations

import json

import pytest

from sincor2.memory_ledger import (
    LedgerCorrupt,
    LedgerFrozen,
    MemoryLedger,
    main,
)


@pytest.fixture
def ledger(tmp_path):
    return MemoryLedger(tmp_path / "memory" / "ledger.jsonl")


def test_append_chains_and_verifies(ledger):
    first = ledger.append(subject="treasury", predicate="usdc_balance", value="0", source="chain:probe")
    second = ledger.append(subject="site", predicate="status", value="live", source="http:probe")

    assert first["seq"] == 1 and first["prev_hash"] is None
    assert second["seq"] == 2 and second["prev_hash"] == first["hash"]

    ok, errors = ledger.verify()
    assert ok is True
    assert errors == []


def test_tampering_breaks_verification(ledger):
    ledger.append(subject="site", predicate="status", value="live", source="http:probe")
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[0])
    record["value"] = "down"
    ledger.path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    ok, errors = ledger.verify()
    assert ok is False
    assert "hash does not match" in errors[0]


def test_supersede_keeps_history_and_flips_active(ledger):
    old = ledger.append(subject="paypal", predicate="mode", value="stub", source="repo:scan")
    new = ledger.append(
        subject="paypal",
        predicate="mode",
        value="orders_v2",
        source="pr:820",
        kind="correction",
        supersedes=old["id"],
    )

    active = ledger.active(subject="paypal", predicate="mode")
    assert [row["id"] for row in active] == [new["id"]]
    assert [row["id"] for row in ledger.history("paypal", "mode")] == [old["id"], new["id"]]
    assert ledger.get(old["id"])["value"] == "stub"  # the old claim is still readable


def test_conflicting_claims_are_reported_not_rewritten(ledger):
    ledger.append(subject="stripe", predicate="mounted", value=False, source="live:probe")
    ledger.append(subject="stripe", predicate="mounted", value=True, source="repo:branch")

    conflicts = ledger.conflicts()
    assert len(conflicts) == 1
    assert conflicts[0]["subject"] == "stripe"
    assert len(conflicts[0]["claims"]) == 2

    # Two sources that agree are not a conflict.
    ledger.append(subject="treasury", predicate="usdc", value="0", source="probe:a")
    ledger.append(subject="treasury", predicate="usdc", value="0", source="probe:b")
    assert all(c["subject"] != "treasury" for c in ledger.conflicts())


def test_freeze_blocks_writes_until_unfrozen(ledger):
    ledger.freeze("audit in progress")
    with pytest.raises(LedgerFrozen):
        ledger.append(subject="site", predicate="status", value="live", source="probe")

    ledger.unfreeze()
    record = ledger.append(subject="site", predicate="status", value="live", source="probe")
    assert record["seq"] == 1


def test_supersedes_must_match_an_existing_claim(ledger):
    with pytest.raises(ValueError):
        ledger.append(
            subject="site",
            predicate="status",
            value="live",
            source="probe",
            supersedes="ml_missing",
        )

    old = ledger.append(subject="site", predicate="status", value="live", source="probe")
    with pytest.raises(ValueError):
        ledger.append(
            subject="other",
            predicate="status",
            value="live",
            source="probe",
            supersedes=old["id"],
        )


def test_corrupt_line_is_reported(ledger):
    ledger.append(subject="site", predicate="status", value="live", source="probe")
    with ledger.path.open("a", encoding="utf-8") as handle:
        handle.write("{not json}\n")
    with pytest.raises(LedgerCorrupt):
        ledger.records()


def test_cli_append_verify_conflicts(tmp_path, capsys):
    path = str(tmp_path / "ledger.jsonl")
    assert main(["--path", path, "append", "--subject", "site", "--predicate", "status",
                 "--value", '"live"', "--source", "probe"]) == 0
    capsys.readouterr()  # drop the appended record's JSON
    assert main(["--path", path, "verify"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["records"] == 1

    assert main(["--path", path, "append", "--subject", "site", "--predicate", "status",
                 "--value", '"down"', "--source", "probe2"]) == 0
    capsys.readouterr()
    assert main(["--path", path, "conflicts"]) == 0
    conflicts = json.loads(capsys.readouterr().out)
    assert len(conflicts) == 1


def test_cli_refuses_when_frozen(tmp_path):
    path = str(tmp_path / "ledger.jsonl")
    ledger = MemoryLedger(path)
    ledger.freeze("freeze test")
    assert main(["--path", path, "append", "--subject", "site", "--predicate", "status",
                 "--value", '"live"', "--source", "probe"]) == 2
    assert ledger.records() == []
