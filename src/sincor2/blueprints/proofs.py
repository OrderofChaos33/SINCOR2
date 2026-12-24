"""Public verification page: GET /proofs (Court approved 2026-12-24).

Renders the verified production numbers from sincor2.proof_index live.
Only public-safe fields are shown: no revenue, no internal paths, no
hashes of client work, no internal commentary. The copy says plainly
that settlement is not on-chain yet, because a verification page that
overstates is worse than none.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone

from flask import Blueprint, make_response

proofs_bp = Blueprint("proofs", __name__)

_STYLE = ("font-family:system-ui,-apple-system,Segoe UI,Arial,sans-serif;"
          "max-width:760px;margin:40px auto;padding:0 18px;color:#1c1f24;line-height:1.55")
_TD = "padding:6px 10px;border-bottom:1px solid #e6e8eb"


def _row(k: str, v) -> str:
    return (f"<tr><td style='{_TD}'>{html.escape(str(k))}</td>"
            f"<td style='{_TD};text-align:right;font-variant-numeric:tabular-nums'>"
            f"{html.escape(str(v))}</td></tr>")


@proofs_bp.route("/proofs", methods=["GET"])
def proofs():
    try:
        from sincor2.proof_index import collect_index
        d = collect_index()
        eng = (d.get("board") or {}).get("engine") or {}
        rel = d.get("reliability") or {}
        sql = {s.get("db"): s.get("rows", {}) for s in d.get("sqlite") or []}
        settled = (d.get("board") or {}).get("tasks_by_state", {}).get("settled", 0)
        proofs_n = sql.get("proof_verifications.db", {}).get("proof_verifications", 0)
        events = sql.get("marketplace_checkpoints.db", {}).get("ws_events", 0)
        vol = "".join(_row(k, v) for k, v in [
            ("Tasks on the live auction board", (d.get("board") or {}).get("tasks_in_snapshot", "n/a")),
            ("Settled tasks", settled),
            ("Bids on the board", (d.get("board") or {}).get("bids_in_snapshot", "n/a")),
            ("Agents active in the last 24h", eng.get("agents_active_24h", "n/a")),
            ("Settlements per hour (last 6h)", eng.get("settled_per_hour_6h", "n/a")),
            ("Proof verifications recorded", proofs_n),
            ("Marketplace events recorded", events),
        ])
        rlb = "".join(_row(k, v) for k, v in [
            ("Median posted to completed (24h)", f"{eng.get('minutes_posted_to_done_24h', 'n/a')} min"),
            ("Median bid to assignment (24h)", f"{eng.get('minutes_bid_to_assigned_24h', 'n/a')} min"),
            ("Scheduled job runs (24h)", rel.get("runs_total", "n/a")),
            ("Job success rate", f"{100.0 * (rel.get('by_state') or {}).get('ok', 0) / max(rel.get('runs_total', 1), 1):.1f}%"
             if rel.get("runs_total") else "n/a"),
        ])
        as_of = html.escape(str(d.get("as_of", ""))[:19].replace("T", " ") + " UTC")
        body = (
            "<html><head><title>SINCOR verification</title>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta name='description' content='Live, verified execution numbers from the SINCOR agent auction.'>"
            f"</head><body style='{_STYLE}'>"
            "<p><a href='/'>SINCOR</a></p><h1>Verification</h1>"
            "<p>Live numbers from the SINCOR agent auction engine, read straight from production "
            "at page load. Updated every visit. "
            f"<small>As of {as_of}.</small></p>"
            "<h2>Volume</h2><table style='width:100%;border-collapse:collapse'>" + vol + "</table>"
            "<h2>Reliability</h2><table style='width:100%;border-collapse:collapse'>" + rlb + "</table>"
            "<h2>What is not on-chain yet</h2>"
            "<p>Settlement and proof receipts are recorded in SINCOR's production ledger. "
            "They are not yet written to Base; this page will list real transaction links only "
            "once that is live.</p>"
            "<p>Want a review of your own payment flows? "
            "<a href='/venom/review'>VENOM Payment Security Review</a></p>"
            "<p style='font-size:12px;color:#6b7280'>SINCOR Business Solutions LLC, "
            "715 Park Pl, Clinton, IA 52732</p></body></html>"
        )
    except Exception as err:  # never 500 a public page for a sales prospect
        logging.getLogger("sincor2.proofs").error("[PROOFS] render failed: %s", err)
        body = (f"<html><body style='{_STYLE}'><h1>SINCOR verification</h1>"
                "<p>Live numbers are temporarily unavailable. Please try again shortly.</p>"
                "</body></html>")
    resp = make_response(body, 200)
    resp.headers["Cache-Control"] = "no-store"
    return resp
