"""OBS-02 G4 — the meter registry (billing operators: read this).

Gap G4 (Metering Spec Part 2, section 5): "The meter registry. The
``customer_id`` to ``deployment_id`` to chain location mapping exists
nowhere yet. The meter needs it; billing needs the invoiced side of it
(Part 3)."

This module is that registry: a persistent JSON file holding

* deployments — one record per ``deployment_id`` (Part 1 identity):
  the owning ``customer_id``, every chain path registered under the
  identity, every Ed25519 verify-key fingerprint seen for it (first
  16 hex chars; key rotation appends a fingerprint, it never creates
  a new deployment), and the registration / deregistration times;
* invoiced lines — the Part 3 invoiced side: one line per deployment
  actually charged per month, with ``customer_id``, ``deployment_id``,
  ``amount_usd`` and the payment reference;
* signing exceptions — the persistent home for the G2
  :class:`sincor2.obs_skus.signing_policy.SigningException` records
  that allow metering an unsigned chain for one exact deployment and
  customer.

Duplicate identities are KEPT, never silently merged or rejected
(Part 1 / Part 3 DUPLICATE_IDENTITY): a second chain path under one
``deployment_id`` is stored alongside the first, and one fingerprint
may appear under two ``deployment_id`` values. Both shapes are
reported by :meth:`MeterRegistry.find_duplicate_identities` so
reconciliation can count the identity once and credit any double
charge. A chain path registered under two different deployments is
likewise kept; it stays visible in both deployment records.

Persistence: every mutation rewrites the whole registry JSON
atomically (temp file in the same directory, then ``os.replace``), so
a crash mid-write never leaves a torn registry. A missing file loads
as an empty registry. A corrupt file RAISES on load — billing data is
never silently discarded.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Union

from sincor2.obs_skus.signing_policy import SigningException

__all__ = ["MeterRegistry"]

_REGISTRY_VERSION = 1


def _coerce_signing_exception(
    exc: Union[SigningException, Dict[str, Any], Any],
) -> SigningException:
    """Accept a SigningException, an equivalent dict, or a duck-typed
    record; raise ValueError for anything that cannot form one."""
    if isinstance(exc, SigningException):
        return exc
    if isinstance(exc, dict):
        try:
            return SigningException(
                deployment_id=str(exc["deployment_id"]),
                customer_id=str(exc["customer_id"]),
                reason=str(exc["reason"]),
                approved_by=str(exc["approved_by"]),
                recorded_at_ms=int(exc["recorded_at_ms"]),
            )
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"invalid signing exception record: {exc!r}") from e
    try:
        return SigningException(
            deployment_id=str(exc.deployment_id),
            customer_id=str(exc.customer_id),
            reason=str(exc.reason),
            approved_by=str(exc.approved_by),
            recorded_at_ms=int(exc.recorded_at_ms),
        )
    except (AttributeError, TypeError, ValueError) as e:
        raise ValueError(f"invalid signing exception record: {exc!r}") from e


class MeterRegistry:
    """Persistent OBS-02 meter registry backed by one JSON file."""

    def __init__(self, path: Union[str, Path]) -> None:
        self._path = Path(path)
        self._deployments: Dict[str, Dict[str, Any]] = {}
        self._invoices: Dict[str, List[Dict[str, Any]]] = {}
        self._signing_exceptions: List[SigningException] = []
        self._load()

    # ---------------------------------------------------------- persistence

    def _load(self) -> None:
        if not self._path.exists():
            return
        raw = self._path.read_text(encoding="utf-8")
        # Corrupt JSON raises json.JSONDecodeError (a ValueError):
        # never silently discard billing data.
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(
                f"meter registry at {self._path} is not a JSON object"
            )
        deployments = data.get("deployments", {})
        invoices = data.get("invoices", {})
        exceptions = data.get("signing_exceptions", [])
        if not isinstance(deployments, dict) or not isinstance(invoices, dict) \
                or not isinstance(exceptions, list):
            raise ValueError(
                f"meter registry at {self._path} has an invalid structure"
            )
        for deployment_id, record in deployments.items():
            if not isinstance(record, dict):
                raise ValueError(
                    f"meter registry deployment {deployment_id!r} is not an object"
                )
            self._deployments[str(deployment_id)] = {
                "customer_id": record.get("customer_id"),
                "deployment_id": str(deployment_id),
                "chain_paths": list(record.get("chain_paths", [])),
                "verify_key_fps": list(record.get("verify_key_fps", [])),
                "registered_at_ms": record.get("registered_at_ms"),
                "deregistered_at_ms": record.get("deregistered_at_ms"),
            }
        for month, lines in invoices.items():
            if not isinstance(lines, list):
                raise ValueError(
                    f"meter registry invoices for {month!r} are not a list"
                )
            self._invoices[str(month)] = [dict(line) for line in lines]
        self._signing_exceptions = [
            _coerce_signing_exception(exc) for exc in exceptions
        ]

    def _save(self) -> None:
        data = {
            "version": _REGISTRY_VERSION,
            "deployments": self._deployments,
            "invoices": self._invoices,
            "signing_exceptions": [
                asdict(exc) for exc in self._signing_exceptions
            ],
        }
        text = json.dumps(data, indent=2, sort_keys=True)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._path.parent),
            prefix=self._path.name + ".",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ---------------------------------------------------------- deployments

    def register_deployment(
        self,
        customer_id: str,
        deployment_id: str,
        chain_path: str,
        verify_key_fp: Optional[str] = None,
        registered_at_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record the customer -> deployment -> chain mapping.

        Idempotent for the same ``deployment_id`` + ``chain_path``
        (a new ``verify_key_fp`` is appended to the fingerprint list).
        A DIFFERENT ``chain_path`` under the same ``deployment_id`` is
        kept as a second chain row — a duplicate-identity candidate
        for Part 3, never merged or rejected. Returns the record.
        """
        record = self._deployments.get(deployment_id)
        if record is None:
            record = {
                "customer_id": customer_id,
                "deployment_id": deployment_id,
                "chain_paths": [],
                "verify_key_fps": [],
                "registered_at_ms": registered_at_ms,
                "deregistered_at_ms": None,
            }
            self._deployments[deployment_id] = record
        else:
            if record.get("registered_at_ms") is None and registered_at_ms is not None:
                record["registered_at_ms"] = registered_at_ms
        if chain_path not in record["chain_paths"]:
            record["chain_paths"].append(chain_path)
        if verify_key_fp is not None and verify_key_fp not in record["verify_key_fps"]:
            record["verify_key_fps"].append(verify_key_fp)
        self._save()
        return copy.deepcopy(record)

    def record_key_rotation(self, deployment_id: str, new_verify_key_fp: str) -> Dict[str, Any]:
        """Append a rotated verify-key fingerprint to a deployment.

        Identity survives rotation (Part 1): the deployment record is
        unchanged apart from its fingerprint list. No-op if the
        fingerprint is already recorded. Raises KeyError for an
        unknown deployment.
        """
        record = self._deployments.get(deployment_id)
        if record is None:
            raise KeyError(f"unknown deployment_id: {deployment_id!r}")
        if new_verify_key_fp not in record["verify_key_fps"]:
            record["verify_key_fps"].append(new_verify_key_fp)
            self._save()
        return copy.deepcopy(record)

    def mark_deregistered(self, deployment_id: str, deregistered_at_ms: int) -> Dict[str, Any]:
        """Record the deregistration time for a deployment.

        Raises KeyError for an unknown deployment.
        """
        record = self._deployments.get(deployment_id)
        if record is None:
            raise KeyError(f"unknown deployment_id: {deployment_id!r}")
        record["deregistered_at_ms"] = deregistered_at_ms
        self._save()
        return copy.deepcopy(record)

    def get_deployment(self, deployment_id: str) -> Optional[Dict[str, Any]]:
        """The deployment record as a plain dict, or None if unknown."""
        record = self._deployments.get(deployment_id)
        return copy.deepcopy(record) if record is not None else None

    def deployments_for_customer(self, customer_id: str) -> List[Dict[str, Any]]:
        """All deployment records owned by one customer (plain dicts)."""
        return [
            copy.deepcopy(record)
            for record in self._deployments.values()
            if record["customer_id"] == customer_id
        ]

    def all_deployments(self) -> List[Dict[str, Any]]:
        """Every deployment record (plain dicts)."""
        return [copy.deepcopy(r) for r in self._deployments.values()]

    # --------------------------------------------------- duplicate identity

    def find_duplicate_identities(self) -> List[Dict[str, Any]]:
        """Part 1 / Part 3 DUPLICATE_IDENTITY candidates, counted once each.

        Returns one finding per deployment found on multiple chains
        (kind ``deployment_on_multiple_chains``) and one per verify-key
        fingerprint found under multiple deployments (kind
        ``fingerprint_on_multiple_deployments``). Empty when clean.
        Key rotation is NOT a finding: multiple fingerprints under one
        deployment are the normal rotation shape.
        """
        findings: List[Dict[str, Any]] = []
        for deployment_id in sorted(self._deployments):
            record = self._deployments[deployment_id]
            if len(record["chain_paths"]) > 1:
                findings.append({
                    "kind": "deployment_on_multiple_chains",
                    "deployment_id": deployment_id,
                    "deployment_ids": [deployment_id],
                    "chain_paths": list(record["chain_paths"]),
                    "fingerprints": list(record["verify_key_fps"]),
                })
        fp_to_deployments: Dict[str, List[str]] = {}
        for deployment_id in sorted(self._deployments):
            for fp in self._deployments[deployment_id]["verify_key_fps"]:
                fp_to_deployments.setdefault(fp, []).append(deployment_id)
        for fp in sorted(fp_to_deployments):
            deployment_ids = fp_to_deployments[fp]
            if len(deployment_ids) > 1:
                findings.append({
                    "kind": "fingerprint_on_multiple_deployments",
                    "fingerprint": fp,
                    "fingerprints": [fp],
                    "deployment_ids": deployment_ids,
                })
        return findings

    # -------------------------------------------------------------- invoiced

    def record_invoice_line(
        self,
        month: str,
        customer_id: str,
        deployment_id: str,
        amount_usd: Union[int, float],
        payment_ref: str,
    ) -> Dict[str, Any]:
        """Append one Part 3 invoiced line under ``month`` ("YYYY-MM").

        Lines are kept exactly as charged (duplicates included — the
        invoiced list is evidence); deduplication happens in
        :meth:`invoiced_deployment_ids`. Returns the stored line.
        """
        line = {
            "month": month,
            "customer_id": customer_id,
            "deployment_id": deployment_id,
            "amount_usd": amount_usd,
            "payment_ref": payment_ref,
        }
        self._invoices.setdefault(month, []).append(line)
        self._save()
        return dict(line)

    def invoice_lines(self, month: str) -> List[Dict[str, Any]]:
        """The invoiced lines recorded for ``month`` (plain dicts)."""
        return [dict(line) for line in self._invoices.get(month, [])]

    def invoiced_deployment_ids(self, month: str) -> Set[str]:
        """The deduplicated set of deployment_ids invoiced for ``month``."""
        return {line["deployment_id"] for line in self._invoices.get(month, [])}

    # ----------------------------------------------------- signing exceptions

    def add_signing_exception(
        self, exc: Union[SigningException, Dict[str, Any], Any]
    ) -> SigningException:
        """Persist a G2 signing exception (dataclass or equivalent dict)."""
        coerced = _coerce_signing_exception(exc)
        self._signing_exceptions.append(coerced)
        self._save()
        return coerced

    def signing_exceptions(self) -> List[SigningException]:
        """Every signing exception on record, as SigningException objects."""
        return list(self._signing_exceptions)

    def signing_exceptions_for(
        self, deployment_id: str, customer_id: str
    ) -> List[SigningException]:
        """Exceptions matching BOTH ``deployment_id`` and ``customer_id``."""
        return [
            exc
            for exc in self._signing_exceptions
            if exc.deployment_id == deployment_id and exc.customer_id == customer_id
        ]
