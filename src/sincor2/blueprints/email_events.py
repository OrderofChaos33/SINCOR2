"""Resend webhook receiver (send_guard input).

POST /webhooks/resend receives Resend's delivery events (email.bounced,
email.complained, email.delivered, ...) and feeds them into
sincor2.send_guard, which pauses sending when bounce/complaint rates
cross the thresholds and suppresses hard-bounced addresses.

Fail closed: without RESEND_WEBHOOK_SECRET the route refuses everything
(503). A bad or missing svix signature answers 401. Bodies over 64 KB
are rejected. Recording is idempotent enough for a retrying sender:
duplicate events only add rows to the health log.
"""

from __future__ import annotations

import json
import logging

from flask import Blueprint, jsonify, request

from sincor2 import send_guard

logger = logging.getLogger("sincor2.email_events")

email_events_bp = Blueprint("email_events", __name__)

_MAX_BODY = 64 * 1024


@email_events_bp.route("/webhooks/resend", methods=["POST"])
def resend_webhook():
    import os

    secret = (os.environ.get("RESEND_WEBHOOK_SECRET") or "").strip()
    if not secret:
        return jsonify({"error": "webhook not configured"}), 503
    body = request.get_data() or b""
    if len(body) > _MAX_BODY:
        return jsonify({"error": "too large"}), 413
    headers = {k.lower(): v for k, v in request.headers.items()}
    if not send_guard.verify_svix(headers, body, secret):
        logger.warning("[WEBHOOK] bad signature from %s", request.remote_addr)
        return jsonify({"error": "bad signature"}), 401
    try:
        event = json.loads(body.decode("utf-8"))
    except Exception:
        return jsonify({"error": "bad json"}), 400
    etype = event.get("type", "")
    kind = send_guard.RESEND_EVENT_MAP.get(etype)
    data = event.get("data") or {}
    to = data.get("to") or []
    email = to[0] if isinstance(to, list) and to else (to if isinstance(to, str) else "")
    if isinstance(email, dict):
        email = email.get("email", "")
    if kind:
        send_guard.record_event(kind, email, detail=data.get("bounce", {}).get("message", "")
                                if isinstance(data.get("bounce"), dict) else "")
        logger.info("[WEBHOOK] %s for %s", etype, email)
    return jsonify({"ok": True})
