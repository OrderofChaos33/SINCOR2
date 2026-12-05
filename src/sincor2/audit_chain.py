"""SAL-1 tamper-evident audit chain (Execution Standards W4, Pillar 2).

One append-only, hash-linked JSONL chain per writer surface, implementing
the format specified in ``~/workspace/org/execution-standards/
audit-log-chain.md``:

- ``record_hash`` = sha256 over the canonical JSON body (sorted keys, no
  whitespace, ASCII-escaped), the body *including* ``prev_hash`` — the
  construction already proven by ``sincor2.escalation`` — so editing any
  earlier entry invalidates every later hash.
- Genesis ``prev_hash`` is 64 zero hex chars.
- Optional Ed25519 signature over the ``record_hash`` bytes (sign-the-hash,
  the OBS-02 pattern); mixed signed/unsigned chains verify.
- Append protocol adopted from the repo's locked-append implementations
  (OBS-02 ``AuditTrail`` W-206, ``ConversionLedger`` W-202): instance
  RLock + exclusive ``flock`` on a sidecar lock file + head re-recovery
  from the file tail under the lock + refuse a torn tail + single-line
  write + flush + ``os.fsync``. Lock failure is fail-closed.
- Segments rotate at ``segment_max_entries`` or UTC day end; a closed
  segment gets a signed manifest beside it and the next segment opens
  with a ``segment.open`` entry linking to the previous head and the
  manifest hash, so deleting a whole segment surfaces as
  ``GENESIS_MISMATCH``.
- Legacy logs are sealed, never rewritten: :meth:`Sal1Chain.seal_legacy_log`
  records the file's sha256 + line count in a signed manifest and makes
  that manifest's hash the ``input_hash`` of the chain's genesis entry.

The verifier streams the chain and stops at the FIRST break: everything
before it verifies, everything after it is unverifiable. Break codes are
the closed enum from the spec (``SEQ_GAP``, ``SEQ_DUP``,
``HASH_MISMATCH``, ``LINK_MISMATCH``, ``BAD_SIGNATURE``,
``TRUNCATED_TAIL``, ``GENESIS_MISMATCH``, ``PARSE_ERROR``) — a break with
no code does not exist.

What never enters an entry (spec §7): secret values, raw PII or content,
raw inputs (hash + locator only), L4 material, model reasoning.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platform
    fcntl = None  # type: ignore[assignment]

FORMAT_VERSION = 1
GENESIS_PREV_HASH = "0" * 64
DEFAULT_SEGMENT_MAX_ENTRIES = 10_000

# Closed break taxonomy (spec §5.2).
SEQ_GAP = "SEQ_GAP"
SEQ_DUP = "SEQ_DUP"
HASH_MISMATCH = "HASH_MISMATCH"
LINK_MISMATCH = "LINK_MISMATCH"
BAD_SIGNATURE = "BAD_SIGNATURE"
TRUNCATED_TAIL = "TRUNCATED_TAIL"
GENESIS_MISMATCH = "GENESIS_MISMATCH"
PARSE_ERROR = "PARSE_ERROR"
BREAK_CODES = frozenset({
    SEQ_GAP, SEQ_DUP, HASH_MISMATCH, LINK_MISMATCH, BAD_SIGNATURE,
    TRUNCATED_TAIL, GENESIS_MISMATCH, PARSE_ERROR,
})


class Sal1Error(RuntimeError):
    """The chain could not be appended to or read (fail-closed)."""


class Sal1CorruptError(Sal1Error):
    """The on-disk chain is torn or corrupt; a writer must not guess."""


# ---------------------------------------------------------------------------
# Canonicalization + hashing (spec §2.1, byte-identical to escalation.py)
# ---------------------------------------------------------------------------

def canonical_bytes(body: Any) -> bytes:
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def compute_record_hash(entry_without_hash_and_sig: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(entry_without_hash_and_sig)).hexdigest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(dt: datetime) -> str:
    """RFC 3339 UTC with milliseconds, Z suffix (spec §3)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _utc_day(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).strftime("%Y%m%d")


# ---------------------------------------------------------------------------
# Ed25519 signing (optional; key from a file path named by the caller/env)
# ---------------------------------------------------------------------------

def _load_ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
        from cryptography.hazmat.primitives import serialization
    except ImportError as exc:  # pragma: no cover - env without cryptography
        raise Sal1Error(
            "the `cryptography` package is required for SAL-1 signing "
            "and is not importable in this environment"
        ) from exc
    return Ed25519PrivateKey, Ed25519PublicKey, serialization


class Ed25519Signer:
    """A SAL-1 signing identity. Key material never leaves this object."""

    def __init__(self, private_key: Any, signer_id: str = "") -> None:
        Ed25519PrivateKey, _, serialization = _load_ed25519()
        if not isinstance(private_key, Ed25519PrivateKey):
            raise TypeError("Ed25519Signer requires an Ed25519 private key")
        self._private_key = private_key
        self.signer_id = signer_id
        self._verify_key_hex = (
            private_key.public_key()
            .public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            .hex()
        )

    @property
    def verify_key_hex(self) -> str:
        return self._verify_key_hex

    @classmethod
    def generate(cls, signer_id: str = "") -> "Ed25519Signer":
        Ed25519PrivateKey, _, _ = _load_ed25519()
        return cls(Ed25519PrivateKey.generate(), signer_id)

    @classmethod
    def from_key_file(cls, path: str | Path, signer_id: str = "") -> "Ed25519Signer":
        _, _, serialization = _load_ed25519()
        pem = Path(path).read_bytes()
        private_key = serialization.load_pem_private_key(pem, password=None)
        return cls(private_key, signer_id)

    def sign_hash(self, record_hash_hex: str) -> str:
        """Sign the record_hash bytes directly (spec §2.1)."""
        return self._private_key.sign(bytes.fromhex(record_hash_hex)).hex()


def verify_hash_signature(
    verify_key_hex: str, record_hash_hex: str, sig_hex: str
) -> bool:
    """True iff ``sig_hex`` is a valid signature of the record hash bytes."""
    try:
        _, Ed25519PublicKey, _ = _load_ed25519()
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(verify_key_hex))
        public_key.verify(bytes.fromhex(sig_hex), bytes.fromhex(record_hash_hex))
        return True
    except Sal1Error:
        raise
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Chain writer
# ---------------------------------------------------------------------------

class Sal1Chain:
    """Append-only SAL-1 writer for one chain in one directory."""

    def __init__(
        self,
        directory: str | Path,
        chain: str,
        *,
        signer: Optional[Ed25519Signer] = None,
        writer_name: str = "sal1-writer",
        writer_version: str = "unknown",
        segment_max_entries: int = DEFAULT_SEGMENT_MAX_ENTRIES,
    ) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.chain = chain
        self._signer = signer
        self._writer = {"name": writer_name, "version": writer_version}
        self._segment_max_entries = int(segment_max_entries)
        self._instance_lock = threading.RLock()
        self._lock_state = threading.local()

    @property
    def directory(self) -> Path:
        return self._dir

    # -- file layout --------------------------------------------------------

    def _segment_files(self) -> List[Path]:
        return sorted(self._dir.glob(f"{self.chain}-*.jsonl"))

    def _manifest_path(self, segment: Path) -> Path:
        return segment.with_name(segment.name[: -len(".jsonl")] + ".manifest.json")

    def _genesis_manifest_path(self) -> Path:
        return self._dir / f"{self.chain}-genesis-manifest.json"

    def _new_segment_path(self, day: str, existing: List[Path]) -> Path:
        nnn = 1
        for seg in existing:
            parts = seg.name[: -len(".jsonl")].rsplit("-", 2)
            if len(parts) == 3 and parts[1] == day:
                try:
                    nnn = max(nnn, int(parts[2]) + 1)
                except ValueError:
                    continue
        return self._dir / f"{self.chain}-{day}-{nnn:03d}.jsonl"

    # -- locking (spec §4: RLock + flock, fail closed) ----------------------

    def _locked(self):
        return _ChainLock(self)

    # -- tail reading ---------------------------------------------------------

    @staticmethod
    def _read_entries(path: Path) -> List[Dict[str, Any]]:
        """Parse a whole segment; raise Sal1CorruptError on a torn tail."""
        raw = path.read_bytes()
        if not raw:
            return []
        if not raw.endswith(b"\n"):
            raise Sal1CorruptError(
                f"{path.name}: final line is not newline-terminated (torn tail)"
            )
        entries = []
        for i, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise Sal1CorruptError(
                    f"{path.name} line {i}: unparseable entry ({exc})"
                ) from exc
        return entries

    # -- manifests ------------------------------------------------------------

    def _write_segment_manifest(self, segment: Path, entries: List[Dict[str, Any]]) -> Path:
        mpath = self._manifest_path(segment)
        if mpath.exists():
            return mpath
        body: Dict[str, Any] = {
            "chain": self.chain,
            "segment": segment.name,
            "first_seq": entries[0]["seq"] if entries else None,
            "last_seq": entries[-1]["seq"] if entries else None,
            "entry_count": len(entries),
            "head_record_hash": entries[-1]["record_hash"] if entries else None,
            "genesis_prev_hash": entries[0]["prev_hash"] if entries else None,
            "writer_versions": sorted({e["writer"]["version"] for e in entries}),
            "verify_key": self._signer.verify_key_hex if self._signer else None,
            "segment_sha256": sha256_hex(segment.read_bytes()),
        }
        manifest: Dict[str, Any] = dict(body)
        if self._signer is not None:
            manifest["sig"] = self._signer.sign_hash(
                sha256_hex(canonical_bytes(body))
            )
        mpath.write_bytes(canonical_bytes(manifest) + b"\n")
        return mpath

    # -- sealing a legacy log (spec §8.0) --------------------------------------

    def seal_legacy_log(self, legacy_path: str | Path) -> Optional[Path]:
        """Seal a pre-chain log file and open the chain with a genesis entry.

        Idempotent: returns the existing genesis manifest if the chain has
        already started, and ``None`` (no genesis entry) when the legacy
        file is missing or empty — there is nothing to seal. The legacy
        file itself is never modified or rewritten.
        """
        legacy = Path(legacy_path)
        with self._locked():
            if self._segment_files():
                gmp = self._genesis_manifest_path()
                return gmp if gmp.exists() else None
            if not legacy.exists() or legacy.stat().st_size == 0:
                return None
            data = legacy.read_bytes()
            line_count = sum(1 for ln in data.splitlines() if ln.strip())
            body: Dict[str, Any] = {
                "chain": self.chain,
                "kind": "legacy_seal",
                "sealed_file": str(legacy),
                "sha256": sha256_hex(data),
                "line_count": line_count,
                "sealed_at": _ts(_utc_now()),
                "verify_key": self._signer.verify_key_hex if self._signer else None,
            }
            manifest: Dict[str, Any] = dict(body)
            if self._signer is not None:
                manifest["sig"] = self._signer.sign_hash(
                    sha256_hex(canonical_bytes(body))
                )
            gmp = self._genesis_manifest_path()
            gmp.write_bytes(canonical_bytes(manifest) + b"\n")
            self._append_locked(
                event="chain.genesis",
                actor={"kind": "service", "id": f"service:{self.chain}",
                       "job_id": None, "run_id": None, "parent": None},
                model=None,
                input_hash=sha256_hex(gmp.read_bytes()),
                input_ref=str(legacy),
                calls=[],
                decision=None,
                approval_ref=None,
                effects=[],
                data_class="L3",
                detail={
                    "sealed_file": str(legacy),
                    "sealed_sha256": body["sha256"],
                    "sealed_line_count": line_count,
                },
            )
            return gmp

    # -- append (spec §4) -------------------------------------------------------

    def append(
        self,
        *,
        event: str,
        actor: Dict[str, Any],
        model: Optional[Dict[str, Any]],
        input_hash: str,
        input_ref: Optional[str] = None,
        calls: Optional[List[Dict[str, Any]]] = None,
        decision: Optional[Dict[str, Any]] = None,
        approval_ref: Optional[str] = None,
        effects: Optional[List[Dict[str, Any]]] = None,
        data_class: str = "L1",
        detail: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Append one entry; return it (its ``record_hash`` is the receipt)."""
        with self._locked():
            return self._append_locked(
                event=event, actor=actor, model=model, input_hash=input_hash,
                input_ref=input_ref, calls=calls or [], decision=decision,
                approval_ref=approval_ref, effects=effects or [],
                data_class=data_class, detail=detail,
            )

    def _append_locked(self, **kwargs: Any) -> Dict[str, Any]:
        segments = self._segment_files()
        today = _utc_day()
        created = False
        if not segments:
            segment = self._new_segment_path(today, segments)
            segment.touch()
            created = True
            segments = [segment]
            entries: List[Dict[str, Any]] = []
        else:
            segment = segments[-1]
            entries = self._read_entries(segment)
            seg_day = segment.name[: -len(".jsonl")].rsplit("-", 2)[1]
            if entries and (
                seg_day != today or len(entries) >= self._segment_max_entries
            ):
                # Close the current segment and open the next one. The
                # segment.open entry links to the previous head and to the
                # manifest hash, so a dropped segment is GENESIS_MISMATCH.
                manifest_path = self._write_segment_manifest(segment, entries)
                prev_head = entries[-1]["record_hash"]
                segment = self._new_segment_path(today, segments)
                segment.touch()
                created = True
                open_entry = self._build_entry(
                    seq=entries[-1]["seq"] + 1,
                    prev_hash=prev_head,
                    event="segment.open",
                    actor={"kind": "service", "id": f"service:{self.chain}",
                           "job_id": None, "run_id": None, "parent": None},
                    model=None,
                    input_hash=sha256_hex(manifest_path.read_bytes()),
                    input_ref=manifest_path.name,
                    calls=[], decision=None, approval_ref=None, effects=[],
                    data_class="L1", detail=None,
                )
                self._write_line(segment, open_entry, created_file=True)
                entries = [open_entry]
        if entries:
            seq = entries[-1]["seq"] + 1
            prev_hash = entries[-1]["record_hash"]
        else:
            seq = 1
            prev_hash = GENESIS_PREV_HASH
        entry = self._build_entry(
            seq=seq, prev_hash=prev_hash, **kwargs
        )
        self._write_line(segment, entry, created_file=created and seq == 1)
        return entry

    def _build_entry(self, *, seq: int, prev_hash: str, event: str,
                     actor: Dict[str, Any], model: Optional[Dict[str, Any]],
                     input_hash: str, input_ref: Optional[str],
                     calls: List[Dict[str, Any]],
                     decision: Optional[Dict[str, Any]],
                     approval_ref: Optional[str],
                     effects: List[Dict[str, Any]], data_class: str,
                     detail: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "v": FORMAT_VERSION,
            "chain": self.chain,
            "seq": seq,
            "ts": _ts(_utc_now()),
            "actor": actor,
            "model": model,
            "writer": dict(self._writer),
            "event": event,
            "input_hash": input_hash,
            "input_ref": input_ref,
            "calls": calls,
            "decision": decision,
            "approval_ref": approval_ref,
            "effects": effects,
            "data_class": data_class,
            "prev_hash": prev_hash,
        }
        if detail is not None:
            entry["detail"] = detail
        entry["record_hash"] = compute_record_hash(entry)
        entry["sig"] = (
            self._signer.sign_hash(entry["record_hash"]) if self._signer else None
        )
        return entry

    @staticmethod
    def _write_line(segment: Path, entry: Dict[str, Any],
                    created_file: bool = False) -> None:
        line = canonical_bytes(entry) + b"\n"
        with segment.open("ab") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        if created_file:
            dir_fd = os.open(str(segment.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


class _ChainLock:
    """Instance RLock + sidecar flock; re-entrant per thread (spec §4)."""

    def __init__(self, chain: Sal1Chain) -> None:
        self._chain = chain

    def __enter__(self) -> None:
        chain = self._chain
        chain._instance_lock.acquire()
        depth = getattr(chain._lock_state, "depth", 0)
        if depth > 0:
            chain._lock_state.depth = depth + 1
            return
        if fcntl is None:
            chain._instance_lock.release()
            raise Sal1Error(
                "fcntl unavailable: cannot lock the SAL-1 chain (fail-closed)"
            )
        lock_path = chain._dir / f"{chain.chain}.lock"
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as exc:
            chain._instance_lock.release()
            raise Sal1Error(f"cannot open chain lock file {lock_path}: {exc}") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            os.close(fd)
            chain._instance_lock.release()
            raise Sal1Error(f"cannot flock chain lock file {lock_path}: {exc}") from exc
        chain._lock_state.depth = 1
        chain._lock_state.fd = fd

    def __exit__(self, *exc_info: Any) -> bool:
        chain = self._chain
        depth = getattr(chain._lock_state, "depth", 0)
        if depth <= 1:
            fd = getattr(chain._lock_state, "fd", None)
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            chain._lock_state.depth = 0
            chain._lock_state.fd = None
        else:
            chain._lock_state.depth = depth - 1
        chain._instance_lock.release()
        return False


# ---------------------------------------------------------------------------
# Verification and replay (spec §5)
# ---------------------------------------------------------------------------

@dataclass
class ChainBreak:
    chain: str
    segment: str
    line: int
    seq: Optional[int]
    code: str
    expected: Optional[str] = None
    actual: Optional[str] = None
    message: str = ""


@dataclass
class VerifyReport:
    chain: str
    ok: bool
    entries_checked: int = 0
    segments_checked: int = 0
    head_hash: Optional[str] = None
    last_seq: Optional[int] = None
    breaks: List[ChainBreak] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def first_break(self) -> Optional[ChainBreak]:
        return self.breaks[0] if self.breaks else None


def _manifest_body(manifest: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in manifest.items() if k != "sig"}


def verify_chain(
    directory: str | Path,
    chain: str,
    *,
    verify_key: Optional[str] = None,
) -> VerifyReport:
    """Stream-verify a SAL-1 chain; stop at the first break (spec §5.1).

    ``verify_key`` (hex Ed25519 public key) overrides the keys pinned in
    segment/genesis manifests. Signatures that cannot be checked because
    no key is available are reported as warnings, never silently passed
    as verified.
    """
    report = VerifyReport(chain=chain, ok=True)
    base = Path(directory)
    segments = sorted(base.glob(f"{chain}-*.jsonl"))
    if not segments:
        report.warnings.append("chain has no segments")
        return report

    # Key sources, lowest precedence last: explicit arg wins.
    genesis_key: Optional[str] = None
    gmp = base / f"{chain}-genesis-manifest.json"
    if gmp.exists():
        try:
            genesis_manifest = json.loads(gmp.read_bytes().decode("utf-8"))
            genesis_key = genesis_manifest.get("verify_key")
            sig = genesis_manifest.get("sig")
            if sig and (verify_key or genesis_key):
                key = verify_key or genesis_key
                body_hash = sha256_hex(canonical_bytes(_manifest_body(genesis_manifest)))
                if not verify_hash_signature(key, body_hash, sig):
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=gmp.name, line=0, seq=None,
                        code=BAD_SIGNATURE,
                        message="genesis manifest signature does not verify",
                    ))
                    return report
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            report.ok = False
            report.breaks.append(ChainBreak(
                chain=chain, segment=gmp.name, line=0, seq=None,
                code=PARSE_ERROR, message=f"genesis manifest unparseable: {exc}",
            ))
            return report

    prev_entry: Optional[Dict[str, Any]] = None
    prev_segment_entries: List[Dict[str, Any]] = []
    prev_ts: Optional[str] = None

    for seg_index, segment in enumerate(segments):
        raw = segment.read_bytes()
        torn = bool(raw) and not raw.endswith(b"\n")
        lines = raw.decode("utf-8", errors="replace").splitlines() if raw else []
        seg_entries: List[Dict[str, Any]] = []
        manifest_path = segment.with_name(
            segment.name[: -len(".jsonl")] + ".manifest.json"
        )
        manifest: Optional[Dict[str, Any]] = None
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_bytes().decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                manifest = None

        for line_no, line in enumerate(lines, start=1):
            is_last_line = seg_index == len(segments) - 1 and line_no == len(lines)
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                report.ok = False
                code = TRUNCATED_TAIL if (is_last_line and torn) else PARSE_ERROR
                report.breaks.append(ChainBreak(
                    chain=chain, segment=segment.name, line=line_no, seq=None,
                    code=code, message=f"unparseable entry: {exc}",
                ))
                return report
            if is_last_line and torn:
                report.ok = False
                report.breaks.append(ChainBreak(
                    chain=chain, segment=segment.name, line=line_no,
                    seq=entry.get("seq"), code=TRUNCATED_TAIL,
                    message="final line is not newline-terminated",
                ))
                return report

            seq = entry.get("seq")
            # -- structural checks -------------------------------------
            if entry.get("v") != FORMAT_VERSION:
                report.ok = False
                report.breaks.append(ChainBreak(
                    chain=chain, segment=segment.name, line=line_no, seq=seq,
                    code=PARSE_ERROR,
                    message=f"unknown format version {entry.get('v')!r}",
                ))
                return report
            if entry.get("chain") != chain:
                report.ok = False
                report.breaks.append(ChainBreak(
                    chain=chain, segment=segment.name, line=line_no, seq=seq,
                    code=PARSE_ERROR,
                    message=f"entry chain {entry.get('chain')!r} != {chain!r}",
                ))
                return report
            # -- segment-open linkage (spec §6.1) -------------------------
            # Checked BEFORE sequence continuity on a segment's first
            # line, so a dropped or substituted segment reports as
            # GENESIS_MISMATCH rather than a downstream SEQ_GAP.
            genesis_checked = False
            if line_no == 1 and seg_index > 0:
                prev_manifest_path = segments[seg_index - 1].with_name(
                    segments[seg_index - 1].name[: -len(".jsonl")]
                    + ".manifest.json"
                )
                prev_head = prev_segment_entries[-1]["record_hash"]
                problem: Optional[str] = None
                if entry.get("event") != "segment.open":
                    problem = "segment does not open with a segment.open entry"
                elif entry.get("prev_hash") != prev_head:
                    problem = "segment.open prev_hash != previous segment head"
                elif not prev_manifest_path.exists():
                    problem = "previous segment has no manifest"
                elif entry.get("input_hash") != sha256_hex(
                    prev_manifest_path.read_bytes()
                ):
                    problem = "segment.open input_hash != previous manifest hash"
                if problem:
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=segment.name, line=line_no,
                        seq=seq, code=GENESIS_MISMATCH, message=problem,
                    ))
                    return report
                genesis_checked = True
            # -- sequence continuity ------------------------------------
            if prev_entry is None:
                if seq != 1:
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=segment.name, line=line_no,
                        seq=seq, code=SEQ_GAP, expected="1",
                        actual=str(seq),
                        message="chain does not start at seq 1",
                    ))
                    return report
            else:
                expected_seq = prev_entry["seq"] + 1
                if seq is None or seq > expected_seq:
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=segment.name, line=line_no,
                        seq=seq, code=SEQ_GAP, expected=str(expected_seq),
                        actual=str(seq), message="sequence gap",
                    ))
                    return report
                if seq < expected_seq:
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=segment.name, line=line_no,
                        seq=seq, code=SEQ_DUP, expected=str(expected_seq),
                        actual=str(seq), message="sequence repeats or regresses",
                    ))
                    return report
            # -- hash linkage --------------------------------------------
            if genesis_checked:
                pass  # prev_hash already bound to the previous head above
            elif line_no == 1 and seg_index == 0:
                if entry.get("prev_hash") != GENESIS_PREV_HASH:
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=segment.name, line=line_no,
                        seq=seq, code=GENESIS_MISMATCH,
                        expected=GENESIS_PREV_HASH,
                        actual=str(entry.get("prev_hash")),
                        message="first entry does not carry the genesis prev_hash",
                    ))
                    return report
            else:
                if entry.get("prev_hash") != prev_entry["record_hash"]:
                    report.ok = False
                    report.breaks.append(ChainBreak(
                        chain=chain, segment=segment.name, line=line_no,
                        seq=seq, code=LINK_MISMATCH,
                        expected=prev_entry["record_hash"],
                        actual=str(entry.get("prev_hash")),
                        message="prev_hash does not match previous record_hash",
                    ))
                    return report
            # -- record hash ----------------------------------------------
            body = {k: v for k, v in entry.items()
                    if k not in ("record_hash", "sig")}
            recomputed = compute_record_hash(body)
            if recomputed != entry.get("record_hash"):
                report.ok = False
                report.breaks.append(ChainBreak(
                    chain=chain, segment=segment.name, line=line_no, seq=seq,
                    code=HASH_MISMATCH, expected=recomputed,
                    actual=str(entry.get("record_hash")),
                    message="stored record_hash does not match recomputed hash",
                ))
                return report
            # -- signature --------------------------------------------------
            sig = entry.get("sig")
            key = verify_key
            if key is None and manifest is not None:
                key = manifest.get("verify_key")
            if key is None:
                key = genesis_key
            if sig:
                if key:
                    if not verify_hash_signature(key, entry["record_hash"], sig):
                        report.ok = False
                        report.breaks.append(ChainBreak(
                            chain=chain, segment=segment.name, line=line_no,
                            seq=seq, code=BAD_SIGNATURE,
                            message="signature does not verify against the pinned key",
                        ))
                        return report
                else:
                    report.warnings.append(
                        f"seq {seq}: signature present but no verify key available"
                    )
            elif manifest is not None and manifest.get("verify_key"):
                report.warnings.append(
                    f"seq {seq}: unsigned entry in a segment whose manifest "
                    "declares a signer"
                )
            # -- soft checks --------------------------------------------------
            ts = entry.get("ts")
            if prev_ts is not None and isinstance(ts, str) and ts < prev_ts:
                report.warnings.append(
                    f"seq {seq}: timestamp regresses ({prev_ts} -> {ts}); "
                    "seq remains the ordering truth"
                )
            if isinstance(ts, str):
                prev_ts = ts
            prev_entry = entry
            seg_entries.append(entry)
            report.entries_checked += 1
            report.head_hash = entry["record_hash"]
            report.last_seq = seq

        # -- segment manifest cross-check (spec §6.1) ----------------------
        if manifest is not None and seg_entries:
            problems = []
            if manifest.get("segment_sha256") != sha256_hex(raw):
                problems.append("segment_sha256 does not match the segment file")
            if manifest.get("entry_count") != len(seg_entries):
                problems.append("entry_count does not match the segment")
            if manifest.get("head_record_hash") != seg_entries[-1]["record_hash"]:
                problems.append("head_record_hash does not match the segment head")
            if manifest.get("first_seq") != seg_entries[0]["seq"]:
                problems.append("first_seq does not match the segment")
            if manifest.get("last_seq") != seg_entries[-1]["seq"]:
                problems.append("last_seq does not match the segment")
            msig = manifest.get("sig")
            mkey = verify_key or manifest.get("verify_key") or genesis_key
            if msig and mkey:
                body_hash = sha256_hex(canonical_bytes(_manifest_body(manifest)))
                if not verify_hash_signature(mkey, body_hash, msig):
                    problems.append("manifest signature does not verify")
            if problems:
                report.ok = False
                report.breaks.append(ChainBreak(
                    chain=chain, segment=segment.name, line=len(lines),
                    seq=seg_entries[-1]["seq"], code=GENESIS_MISMATCH,
                    message="; ".join(problems),
                ))
                return report
        prev_segment_entries = seg_entries
        report.segments_checked += 1

    return report
