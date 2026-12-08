"""x402 threat-intel — paid resource for the trust-data API.

    GET /api/x402/intel?q=&limit=   $0.10 USDC on Base

Sells threat-intel items under a hard content rule: ONLY material
that is already public — public CVEs, publicly reported campaigns,
public protocol advisories. Undisclosed third-party findings,
un-disclosed PoCs and internal investigation material NEVER ship.

The items live in a packaged data snapshot
(``src/sincor2/data/x402_intel_items.json``) produced by
``scripts/export_x402_intel.py`` from the internal dev-watch log.
The log mixes public-source items with internal annotations that
cannot be scrubbed mechanically with confidence, so v1 ships a
hand-curated starter set (the snapshot's ``mode`` says so):
items 580-582 of 2026-12-06, all public-source. The snapshot
carries its own stats (total numbered items in the log, included,
excluded) and the serve path echoes the mode so a buyer can see
exactly what kind of feed this is.

Query: ``q`` (case-insensitive substring over title + summary) and
``limit`` (default 10, clamped 1..50; a non-numeric limit is a 400,
never charged). No query returns the latest items, newest first.
Zero matches -> 404, never charged. An empty/unreadable snapshot
-> 503, never charged.

Payment is NOT handled here: the route in
``sincor2.x402_trust_api`` wraps this serve function in the standard
facilitator flow (charge only when the answer is ready).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RESOURCE_ID = "threat-intel"

_SNAPSHOT_PATH = Path(__file__).parent / "data" / "x402_intel_items.json"

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


def load_intel_snapshot() -> Dict[str, Any]:
    """Load the packaged intel snapshot. The seam tests substitute."""
    return json.loads(_SNAPSHOT_PATH.read_text(encoding="utf-8"))


def serve_intel(
    payload: Optional[Dict[str, Any]],
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid threat-intel resource."""
    payload = payload or {}

    raw_limit = payload.get("limit")
    if raw_limit is None or raw_limit == "":
        limit = DEFAULT_LIMIT
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return 400, {
                "ok": False,
                "error": "invalid_limit",
                "detail": "limit must be an integer",
                "resource": RESOURCE_ID,
            }
    limit = max(1, min(MAX_LIMIT, limit))

    try:
        snapshot = load_intel_snapshot()
        items = snapshot["items"]
        if not isinstance(items, list):
            raise ValueError("snapshot items is not a list")
    except Exception:
        return 503, {
            "ok": False,
            "error": "intel_snapshot_unavailable",
            "detail": "the intel snapshot is missing or unreadable; "
                      "no items can be served and nothing is charged",
            "resource": RESOURCE_ID,
        }
    if not items:
        return 503, {
            "ok": False,
            "error": "intel_snapshot_empty",
            "detail": "the intel snapshot carries no items",
            "resource": RESOURCE_ID,
        }

    q = payload.get("q")
    q = q.strip().lower() if isinstance(q, str) else ""
    ordered = sorted(items, key=lambda it: it.get("id", 0),
                     reverse=True)
    if q:
        ordered = [
            it for it in ordered
            if q in str(it.get("title", "")).lower()
            or q in str(it.get("summary", "")).lower()
        ]
        if not ordered:
            return 404, {
                "ok": False,
                "error": "no_intel_matches",
                "detail": f"no intel items match {q!r}",
                "resource": RESOURCE_ID,
            }

    page = ordered[:limit]
    return 200, {
        "ok": True,
        "resource": RESOURCE_ID,
        "mode": snapshot.get("mode"),
        "count": len(page),
        "items": [
            {
                "id": it.get("id"),
                "title": it.get("title"),
                "severity": it.get("severity") or "unspecified",
                "summary": it.get("summary"),
                "hedge": it.get("hedge"),
                "source_date": it.get("source_date"),
                "sources": it.get("sources") or [],
            }
            for it in page
        ],
    }
