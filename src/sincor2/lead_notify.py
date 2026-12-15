"""Lead notifications and acknowledgements (Resend, fail-safe).

Every call returns a small dict and **never raises** into a request
handler: a mail outage must never lose the lead we just stored. Each
attempt is written to the ``email_outbox`` table for accounting, and the
per-day cap (``SINCOR_LEAD_EMAIL_DAILY_CAP``, default 80) stops the
site from burning the Resend quota on abuse.

What goes out
-------------
* ``notify_owner(lead)``  -> the sales inbox (``SINCOR_LEAD_NOTIFY_EMAIL``,
  default court@getsincor.com). This is the "you have a lead" alert.
* ``send_lead_ack(lead)`` -> the visitor's acknowledgement, which always
  carries the Pilot link and an unsubscribe link when one can be signed.
* ``send_referral_welcome(ref)`` -> the referrer's code and terms.

Every message carries the postal address from ``SINCOR_POSTAL_ADDRESS``
when configured (CAN-SPAM), and honours the suppression list in
``comms_compliance``. Unset ``RESEND_API_KEY`` means every send is
recorded as ``skipped`` and no network call is made — tests rely on it.
"""

from __future__ import annotations

import html
import logging
import os
from typing import Any, Dict, Optional
from urllib.parse import quote

from sincor2 import comms_compliance, revenue_pipeline

logger = logging.getLogger("sincor2.lead_notify")

PILOT_URL = "https://getsincor.com/store/venom-security-review"
REWARDS_URL = "https://getsincor.com/rewards"


def _base_url() -> str:
    return (os.environ.get("SINCOR_PUBLIC_BASE_URL") or "https://getsincor.com").rstrip("/")


def from_address() -> str:
    return os.environ.get("SINCOR_EMAIL") or "support@getsincor.com"


def owner_address() -> str:
    return os.environ.get("SINCOR_LEAD_NOTIFY_EMAIL") or "court@getsincor.com"


def daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("SINCOR_LEAD_EMAIL_DAILY_CAP", "80")))
    except ValueError:
        return 80


def _footer(email: str) -> tuple[str, str]:
    """(text, html) footer with postal address and unsubscribe link."""
    lines = ["", "—", "SINCOR Business Solutions LLC"]
    addr = comms_compliance.postal_address()
    if addr:
        lines.append(addr)
    unsub = comms_compliance.unsubscribe_url(email) if email else None
    text = "\n".join(lines)
    html_footer = "<br>—<br>SINCOR Business Solutions LLC"
    if addr:
        html_footer += "<br>" + html.escape(addr)
    if unsub:
        text += f"\nUnsubscribe: {unsub}"
        html_footer += f'<br><a href="{html.escape(unsub)}">Unsubscribe</a>'
    return text, html_footer


def send_email(to: str, subject: str, text: str, kind: str, *, reply_to: Optional[str] = None) -> Dict[str, str]:
    """Send one email. Never raises; always records an outbox row."""
    to = revenue_pipeline.normalize_email(to)
    try:
        if not revenue_pipeline.valid_email(to):
            revenue_pipeline.record_email(to, kind, "skipped", "invalid_email")
            return {"status": "skipped", "reason": "invalid_email"}
        if comms_compliance.is_suppressed(to):
            revenue_pipeline.record_email(to, kind, "skipped", "suppressed")
            return {"status": "skipped", "reason": "suppressed"}
        if revenue_pipeline.emails_sent_today() >= daily_cap():
            revenue_pipeline.record_email(to, kind, "skipped", "daily_cap")
            return {"status": "skipped", "reason": "daily_cap"}
        api_key = os.environ.get("RESEND_API_KEY", "").strip()
        if not api_key:
            revenue_pipeline.record_email(to, kind, "skipped", "no_api_key")
            return {"status": "skipped", "reason": "no_api_key"}
        foot_t, foot_h = _footer(to)
        html_body = (
            "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#222\">"
            + "".join(f"<p>{html.escape(p)}</p>" for p in text.split("\n\n") if p.strip())
            + "<p style=\"font-size:12px;color:#888\">" + foot_h + "</p></div>"
        )
        import resend  # lazy: keeps app import light when the SDK is absent

        resend.api_key = api_key
        params: Dict[str, Any] = {
            "from": f"SINCOR <{from_address()}>",
            "to": [to],
            "subject": subject,
            "text": text + foot_t,
            "html": html_body,
        }
        if reply_to:
            params["reply_to"] = reply_to
        resp = resend.Emails.send(params)
        rid = getattr(resp, "id", None) or (resp.get("id") if isinstance(resp, dict) else None)
        revenue_pipeline.record_email(to, kind, "sent", str(rid or "")[:120])
        return {"status": "sent", "id": str(rid or "")}
    except Exception as exc:  # never break a request over mail
        logger.warning("[LEAD-NOTIFY] send failed to %s: %s", to, exc)
        try:
            revenue_pipeline.record_email(to, kind, "failed", str(exc)[:200])
        except Exception:
            pass
        return {"status": "failed", "reason": "error"}


def notify_owner(lead: Dict[str, Any]) -> Dict[str, str]:
    kind = lead.get("kind", "lead")
    subject = f"[SINCOR lead] {kind.replace('_', ' ')} — {lead.get('email', '')}"
    lines = [
        f"New {kind.replace('_', ' ')} on getsincor.com.",
        f"Email: {lead.get('email', '')}",
        f"Name: {lead.get('name') or '(none)'}",
        f"Source: {lead.get('source') or '(unknown)'}",
    ]
    if lead.get("rating"):
        lines.append(f"Scan rating: {lead['rating']}")
    if lead.get("ref_code"):
        lines.append(f"Referral code: {lead['ref_code']}")
    if lead.get("detail"):
        lines.append("Message:\n" + str(lead["detail"])[:4000])
    lines.append(f"Admin view: {_base_url()}/api/revenue/leads (X-Admin-Key)")
    return send_email(
        owner_address(), subject, "\n\n".join(lines), f"owner_{kind}", reply_to=lead.get("email") or None
    )


def send_lead_ack(lead: Dict[str, Any]) -> Dict[str, str]:
    kind = lead.get("kind", "")
    first = (lead.get("name") or "").split(" ")[0][:40]
    hello = f"Hi {first}," if first else "Hi,"
    if kind == "scan_result":
        rating = lead.get("rating") or "?"
        subject = f"Your VENOM scan result ({rating}) — next step"
        lines = [
            hello,
            f"Thanks for running the free VENOM scan. Your secrets-exposure rating was {rating}. "
            "The free scan is one instrument pointed at one class of problem; the VENOM Pilot is the "
            "thorough deep scan of an agreed scope, with the complete technical manual, a working "
            "proof-of-concept for every finding, and the fix included.",
            f"Pilot: {PILOT_URL}  ($3,500 one-time, fully credited toward the Flagship within 30 days of Pilot delivery)",
            "Reply to this email with the scope you have in mind and we will reply within one business day.",
        ]
    elif kind == "referral_join":
        subject = "Your SINCOR referral code"
        lines = [
            hello,
            "Here is your referral code. Share it, and when a referred company books a first engagement "
            "the program credit is recorded against it. Credit is store credit toward a future SINCOR "
            "engagement — not cash and not an investment, and no income is guaranteed.",
            f"Program terms and leaderboard: {REWARDS_URL}",
        ]
    else:
        subject = "We got your message — SINCOR Business Solutions"
        lines = [
            hello,
            "Thank you for contacting SINCOR. A person reads every message and replies within one business day.",
            "If you want a head start: the free VENOM scan rates the secrets exposure of code and config "
            f"you upload, in about a minute — {_base_url()}/scan",
            f"VENOM Pilot (deep scan, full manual, fix included): {PILOT_URL}",
        ]
    text = "\n\n".join(lines)
    return send_email(lead.get("email", ""), subject, text, f"ack_{kind}")


def send_referral_welcome(ref: Dict[str, Any]) -> Dict[str, str]:
    code = ref.get("code", "")
    pol = revenue_pipeline.reward_policy()
    text = "\n\n".join(
        [
            "Welcome to the SINCOR referral program.",
            f"Your code: {code}",
            f"Referral link: {_base_url()}/r/{code}",
            f"Terms (summary): {pol['direct_pct']}% of a referred company's first paid engagement "
            f"(capped at ${pol['direct_cap_cents'] // 100:,}), paid as store credit toward a future "
            f"SINCOR engagement, only on engagements of at least ${pol['min_engagement_cents'] // 100:,}. "
            "One level up earns a smaller second-degree credit. No cash payouts, no guaranteed income, "
            "not an investment. Rewards are approved by SINCOR after the engagement is paid.",
            f"Program page: {REWARDS_URL}",
        ]
    )
    return send_email(ref.get("owner_email", ""), f"Your SINCOR referral code: {code}", text, "referral_welcome")


def send_flagship_offer(email: str, pilot_ref: str, delivered_iso: str, deadline_iso: str) -> Dict[str, str]:
    """Pilot -> Flagship upgrade offer to a delivered Pilot customer.

    Never raises: the caller (CLI) records whatever this returns. Suppression
    and the daily cap are enforced by ``send_email``.
    """
    ref = (pilot_ref or "").strip()[:60]
    link = (
        f"{_base_url()}/venom/flagship?ref={quote(ref)}&e={quote(email)}"
    )
    credit = revenue_pipeline.pilot_credit_cents()
    balance = revenue_pipeline.credit_balance_cents()
    text = "\n\n".join(
        [
            "Thank you for running the VENOM Pilot.",
            (
                f"Your Pilot fee of ${credit // 100:,} is credited toward the VENOM Flagship BITE "
                f"(${revenue_pipeline.FLAGSHIP_CENTS // 100:,}), so the balance after the credit is "
                f"${balance // 100:,}. The credit is applied in writing on the Flagship scope."
            ),
            (
                f"The credit applies if you move to the Flagship by {deadline_iso}, which is 30 days "
                f"from Pilot delivery ({delivered_iso}). Reference for your file: {ref or 'n/a'}."
            ),
            "What the Flagship adds beyond the Pilot: multi-contract protocol surfaces, "
            "economic-attack simulation, differential fuzzing, forensic drain-scenario replays, "
            "the 5-day Flagship clock, and twelve months of nested defensive swarm coverage.",
            f"Claim or ask a question here: {link}",
            "Reply to this email with any questions. A person answers within one business day.",
        ]
    )
    return send_email(email, "Your VENOM Pilot credit toward the Flagship", text, "flagship_offer")


def process_lead(lead_id: int) -> Dict[str, str]:
    """Notify the owner and acknowledge the visitor for one stored lead."""
    lead = revenue_pipeline.get_lead(lead_id)
    if not lead:
        return {"status": "missing"}
    n = notify_owner(lead)
    revenue_pipeline.mark_lead(lead_id, notified=(n.get("status") == "sent"))
    a = send_lead_ack(lead)
    revenue_pipeline.mark_lead(lead_id, ack_sent=(a.get("status") == "sent"))
    return {"owner": n.get("status", ""), "ack": a.get("status", "")}
