"""SAL-1 audit chain (Execution Standards W4): writer + verifier.

Covers the format contract from audit-log-chain.md: canonical sha256
hash linkage from the genesis constant, the locked append protocol
(torn tail refused), segment rotation with manifests and segment.open
linkage, legacy-log sealing by signed manifest (history is never
rewritten into chain entries), optional Ed25519 signatures with mixed
signed/unsigned chains, and the closed break taxonomy on replay.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from sincor2.audit_chain import (
    GENESIS_PREV_HASH,
    Ed25519Signer,
    Sal1Chain,
    Sal1CorruptError,
    canonical_bytes,
    compute_record_hash,
    verify_chain,
)

ACTOR = {"kind": "service", "id": "service:test", "job_id": None,
         "run_id": None, "parent": None}


def _chain(tmp_path: Path, **kw) -> Sal1Chain:
    kw.setdefault("writer_name", "test-writer")
    kw.setdefault("writer_version", "test-1")
    return Sal1Chain(tmp_path, "test-chain", **kw)


def _append(chain: Sal1Chain, event: str = "test.event", **over):
    kw = dict(event=event, actor=dict(ACTOR), model=None,
              input_hash=hashlib.sha256(event.encode()).hexdigest(),
              data_class="L1")
    kw.update(over)
    return chain.append(**kw)


def _segment_files(tmp_path: Path) -> list[Path]:
    return sorted(tmp_path.glob("test-chain-*.jsonl"))


def _read_entries(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


# -- basic chaining -------------------------------------------------------------

def test_append_and_verify_roundtrip(tmp_path):
    chain = _chain(tmp_path)
    e1 = _append(chain, "alpha")
    e2 = _append(chain, "beta")
    assert e1["seq"] == 1 and e2["seq"] == 2
    assert e1["prev_hash"] == GENESIS_PREV_HASH
    assert e2["prev_hash"] == e1["record_hash"]
    body = {k: v for k, v in e1.items() if k not in ("record_hash", "sig")}
    assert compute_record_hash(body) == e1["record_hash"]
    report = verify_chain(tmp_path, "test-chain")
    assert report.ok, report.breaks
    assert report.entries_checked == 2
    assert report.head_hash == e2["record_hash"]
    assert report.last_seq == 2


def test_writer_rejects_torn_tail(tmp_path):
    chain = _chain(tmp_path)
    _append(chain, "alpha")
    seg = _segment_files(tmp_path)[0]
    with seg.open("a") as fh:
        fh.write('{"v": 1, "chain": "test-chain", "seq": 2, "ts": "')  # torn
    with pytest.raises(Sal1CorruptError):
        _append(chain, "beta")


def test_verifier_reports_truncated_tail(tmp_path):
    chain = _chain(tmp_path)
    _append(chain, "alpha")
    _append(chain, "beta")
    seg = _segment_files(tmp_path)[0]
    raw = seg.read_bytes()
    seg.write_bytes(raw[: len(raw) - 10])  # cut mid-line, no newline
    report = verify_chain(tmp_path, "test-chain")
    assert not report.ok
    assert report.first_break.code == "TRUNCATED_TAIL"


def test_edited_entry_is_hash_mismatch(tmp_path):
    chain = _chain(tmp_path)
    _append(chain, "alpha")
    _append(chain, "beta")
    seg = _segment_files(tmp_path)[0]
    entries = _read_entries(seg)
    entries[0]["event"] = "forged.event"
    seg.write_text("".join(
        json.dumps(e, sort_keys=True, separators=(",", ":")) + "\n"
        for e in entries))
    report = verify_chain(tmp_path, "test-chain")
    assert not report.ok
    assert report.first_break.code == "HASH_MISMATCH"
    assert report.first_break.seq == 1


def test_deleted_entry_is_seq_gap(tmp_path):
    chain = _chain(tmp_path)
    for ev in ("a", "b", "c"):
        _append(chain, ev)
    seg = _segment_files(tmp_path)[0]
    entries = _read_entries(seg)
    del entries[1]
    seg.write_text("".join(
        json.dumps(e, sort_keys=True, separators=(",", ":")) + "\n"
        for e in entries))
    report = verify_chain(tmp_path, "test-chain")
    assert not report.ok
    assert report.first_break.code == "SEQ_GAP"


def test_replayed_entry_is_seq_dup(tmp_path):
    chain = _chain(tmp_path)
    _append(chain, "a")
    _append(chain, "b")
    seg = _segment_files(tmp_path)[0]
    lines = seg.read_text().splitlines()
    with seg.open("a") as fh:
        fh.write(lines[0] + "\n")  # replay seq 1 at the tail
    report = verify_chain(tmp_path, "test-chain")
    assert not report.ok
    assert report.first_break.code == "SEQ_DUP"


# -- signatures -------------------------------------------------------------------

def test_signed_chain_verifies_and_wrong_key_fails(tmp_path):
    signer = Ed25519Signer.generate("test-signer")
    chain = _chain(tmp_path, signer=signer)
    entry = _append(chain, "alpha")
    assert entry["sig"]
    ok = verify_chain(tmp_path, "test-chain",
                      verify_key=signer.verify_key_hex)
    assert ok.ok, ok.breaks
    other = Ed25519Signer.generate("other")
    bad = verify_chain(tmp_path, "test-chain",
                       verify_key=other.verify_key_hex)
    assert not bad.ok
    assert bad.first_break.code == "BAD_SIGNATURE"


def test_mixed_signed_unsigned_chain_verifies(tmp_path):
    signer = Ed25519Signer.generate("test-signer")
    signed = _chain(tmp_path, signer=signer)
    _append(signed, "signed-one")
    unsigned = _chain(tmp_path)  # second instance, no signer
    _append(unsigned, "unsigned-two")
    report = verify_chain(tmp_path, "test-chain",
                          verify_key=signer.verify_key_hex)
    assert report.ok, report.breaks
    assert report.entries_checked == 2


# -- segment rotation ---------------------------------------------------------------

def test_segment_rotation_links_and_verifies(tmp_path):
    chain = _chain(tmp_path, segment_max_entries=3)
    for i in range(5):
        _append(chain, f"ev-{i}")
    segments = _segment_files(tmp_path)
    assert len(segments) == 2
    manifests = sorted(tmp_path.glob("test-chain-*.manifest.json"))
    assert len(manifests) == 1  # only the closed segment has one
    second = _read_entries(segments[1])
    assert second[0]["event"] == "segment.open"
    first_entries = _read_entries(segments[0])
    assert second[0]["prev_hash"] == first_entries[-1]["record_hash"]
    assert second[0]["input_hash"] == hashlib.sha256(
        manifests[0].read_bytes()).hexdigest()
    report = verify_chain(tmp_path, "test-chain")
    assert report.ok, report.breaks
    assert report.entries_checked == 6  # 5 events + 1 segment.open entry
    assert report.segments_checked == 2


def test_dropped_segment_is_genesis_mismatch(tmp_path):
    chain = _chain(tmp_path, segment_max_entries=2)
    for i in range(5):
        _append(chain, f"ev-{i}")
    segments = _segment_files(tmp_path)
    assert len(segments) >= 3
    segments[1].unlink()  # drop the middle segment file entirely
    report = verify_chain(tmp_path, "test-chain")
    assert not report.ok
    assert report.first_break.code == "GENESIS_MISMATCH"


def test_tampered_manifest_is_genesis_mismatch(tmp_path):
    chain = _chain(tmp_path, segment_max_entries=2)
    for i in range(3):
        _append(chain, f"ev-{i}")
    manifest = sorted(tmp_path.glob("test-chain-*.manifest.json"))[0]
    body = json.loads(manifest.read_text())
    body["entry_count"] = 999
    manifest.write_bytes(canonical_bytes(body) + b"\n")
    report = verify_chain(tmp_path, "test-chain")
    assert not report.ok
    assert report.first_break.code == "GENESIS_MISMATCH"


# -- legacy sealing -------------------------------------------------------------------

def test_seal_legacy_log_creates_signed_genesis(tmp_path):
    legacy = tmp_path / "legacy.jsonl"
    legacy.write_text('{"ts": "2026-01-01", "event": "old_one"}\n'
                      '{"ts": "2026-01-02", "event": "old_two"}\n')
    before = legacy.read_bytes()
    signer = Ed25519Signer.generate("sealer")
    chain = _chain(tmp_path, signer=signer)
    mpath = chain.seal_legacy_log(legacy)
    assert mpath is not None and mpath.exists()
    manifest = json.loads(mpath.read_text())
    assert manifest["sha256"] == hashlib.sha256(before).hexdigest()
    assert manifest["line_count"] == 2
    assert manifest["sig"]  # signed manifest
    assert legacy.read_bytes() == before  # history never rewritten
    _append(chain, "new.event")
    entries = _read_entries(_segment_files(tmp_path)[0])
    assert entries[0]["event"] == "chain.genesis"
    assert entries[0]["input_hash"] == hashlib.sha256(
        mpath.read_bytes()).hexdigest()
    assert entries[0]["detail"]["sealed_line_count"] == 2
    report = verify_chain(tmp_path, "test-chain",
                          verify_key=signer.verify_key_hex)
    assert report.ok, report.breaks
    # Idempotent: sealing again changes nothing.
    assert chain.seal_legacy_log(legacy) == mpath
    assert len(_read_entries(_segment_files(tmp_path)[0])) == 2


def test_seal_missing_or_empty_legacy_is_noop(tmp_path):
    chain = _chain(tmp_path)
    assert chain.seal_legacy_log(tmp_path / "nope.jsonl") is None
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    assert chain.seal_legacy_log(empty) is None
    entry = _append(chain, "first")
    assert entry["seq"] == 1
    assert entry["prev_hash"] == GENESIS_PREV_HASH
