"""Inbound sales reply responder: poll Zoho IMAP, answer in-thread in <5 min.

Scheduler job ``sales_reply_responder`` runs every 2 minutes. Each run:

1. Connects to Zoho IMAP (``ZOHO_MAIL_USER`` / ``ZOHO_APP_PASSWORD``).
2. Reads UNSEEN mail from the last 3 days, skips machine mail
   (bounces, auto-responders, no-reply senders) and the BIQ blocklist
   (Court: never email Blockchain IQ / Jeremy until he says so).
3. Records each inbound message with ``sales_training_data.capture_example``.
4. Drafts one short reply with an LLM that may state ONLY facts from
   ``sales_training_data.FACT_CATALOG``, then runs the humanizer gate
   (``scripts/humanize_check.py`` rules). A draft that fails the gate is
   regenerated once; a second failure is parked as ``needs_human`` and
   surfaced on the CEO dashboard instead of being sent.
5. Sends the reply threaded via Zoho SMTP (In-Reply-To / References) and
   captures the outbound example. Idempotent: one auto-reply per inbound
   Message-ID, recorded in Postgres ``sales_reply_log``.

When IMAP is disabled at Zoho, the run returns ``{"status": "no_imap"}``
and the scheduler leaves the idempotency key open so the next fire retries.
"""
from __future__ import annotations

import email
import email.policy
import importlib.util
import imaplib
import json
import logging
import os
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("sincor.reply_responder")

IMAP_HOST = os.environ.get("ZOHO_IMAP_HOST", "imap.zoho.com")
IMAP_PORT = int(os.environ.get("ZOHO_IMAP_PORT", "993"))
SMTP_HOST = os.environ.get("ZOHO_SMTP_HOST", "smtp.zoho.com")
SMTP_PORT = int(os.environ.get("ZOHO_SMTP_PORT", "465"))
ANTHROPIC_MODELS = ("claude-sonnet-4-5", "claude-3-7-sonnet-latest", "claude-3-5-sonnet-latest")
MAX_REPLIES_PER_RUN = int(os.environ.get("REPLY_MAX_PER_RUN", "8"))
MAX_BODY_CHARS = 4000
SCAN_SINCE_DAYS = 3

# Court (2026-12-23 15:08 CST): no email to Blockchain IQ / Jeremy at all
# until he says the partner page is delivered. If Jeremy writes, report it
# (sales_reply_log status=blocked) and do not reply.
BLOCKED_EMAILS = {"jeremy@blockchainiq.io", "jeremy@blockchain-iq.io", "jeremy@blockchainiq.co"}
BLOCKED_DOMAINS = ("blockchainiq.", "blockchain-iq.", "biq.io", "biq.co")
MACHINE_LOCALPARTS = ("no-reply", "noreply", "donotreply", "do-not-reply", "mailer-daemon",
                      "postmaster", "notifications", "bounce")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _db_url() -> str:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url.replace("postgresql+psycopg2://", "postgresql://")


def is_blocked(addr: str) -> bool:
    a = (addr or "").strip().lower()
    if a in BLOCKED_EMAILS:
        return True
    domain = a.rsplit("@", 1)[-1] if "@" in a else ""
    return any(("blockchainiq" in domain) or ("blockchain-iq" in domain) or ("biq." in domain)
               or domain.endswith(d) for d in BLOCKED_DOMAINS)


def is_machine(addr: str, headers: Dict[str, str]) -> bool:
    local = (addr or "").split("@")[0].lower()
    if any(local.startswith(m) for m in MACHINE_LOCALPARTS):
        return True
    if headers.get("auto-submitted", "").lower() not in ("", "no"):
        return True
    if headers.get("x-autoreply") or headers.get("x-autorespond"):
        return True
    subj = headers.get("subject", "").lower()
    return subj.startswith(("out of office", "automatic reply", "undeliverable", "delivery status"))


_HUMANIZER = None


def humanizer_flags(text: str) -> List[str]:
    """Run Court's humanizer rules; returns flag descriptions."""
    global _HUMANIZER
    if _HUMANIZER is None:
        path = Path(__file__).resolve().parents[2] / "scripts" / "humanize_check.py"
        try:
            spec = importlib.util.spec_from_file_location("_humanize_check", path)
            mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            _HUMANIZER = mod
        except Exception as err:  # missing script must not disable replies
            logger.warning("[REPLY] humanizer unavailable: %s", err)
            _HUMANIZER = False
    if not _HUMANIZER:
        return []
    flags: List[str] = []
    for line in text.splitlines():
        for pattern, why in _HUMANIZER.RULES:
            if re.search(pattern, line, re.IGNORECASE):
                flags.append(f"{why}: {line.strip()[:80]}")
    return flags


def _plain_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(
                    part.get("Content-Disposition", "")):
                try:
                    return part.get_content()[:MAX_BODY_CHARS]
                except Exception:
                    continue
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    html = part.get_content()
                    return re.sub(r"<[^>]+>", " ", html)[:MAX_BODY_CHARS]
                except Exception:
                    continue
        return ""
    try:
        body = msg.get_content()
        if msg.get_content_type() == "text/html":
            body = re.sub(r"<[^>]+>", " ", body)
        return body[:MAX_BODY_CHARS]
    except Exception:
        payload = msg.get_payload(decode=True) or b""
        return payload.decode("utf-8", "replace")[:MAX_BODY_CHARS]


# ---------------------------------------------------------------------------
# Postgres log
# ---------------------------------------------------------------------------

def _ensure_log(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS sales_reply_log (
            message_id TEXT PRIMARY KEY,
            lead_email TEXT,
            subject TEXT,
            received_at TIMESTAMPTZ DEFAULT now(),
            replied_at TIMESTAMPTZ,
            status TEXT,
            detail TEXT)""")
    conn.commit()


def _seen(conn, message_id: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM sales_reply_log WHERE message_id=%s", (message_id,))
        return cur.fetchone() is not None


def _record(conn, message_id: str, lead_email: str, subject: str, status: str,
            detail: str = "") -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sales_reply_log(message_id, lead_email, subject, replied_at,"
            " status, detail) VALUES (%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (message_id) DO UPDATE SET status=EXCLUDED.status,"
            " detail=EXCLUDED.detail, replied_at=EXCLUDED.replied_at",
            (message_id, lead_email, subject[:200], None, status, detail[:1000]))
    conn.commit()
    # LOGBOOK / LESSONS tiers (sales_lessons): every inbound reply is logged;
    # clear positive/negative signals become reusable lessons. Never raises.
    try:
        from sincor2 import sales_lessons

        positive = None
        low = (detail or "").lower()
        if any(k in low for k in ("price", "how much", "send me", "link", "yes", "interested", "book", "pay")):
            positive = True
        elif any(k in low for k in ("not now", "not a fit", "unsubscribe", "stop", "no thanks")):
            positive = False
        sales_lessons.reply_outcome_lesson(lead_email, positive, f"{status}: {subject[:120]}")
    except Exception:
        pass


def _mark_lead_replied(conn, lead_email: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE leads SET stage='replied' WHERE lower(email)=lower(%s)"
                        " AND stage NOT IN ('negotiating','closed-won')", (lead_email,))
        conn.commit()
    except Exception:
        conn.rollback()


def _mark_lead_stage(conn, lead_email: str, stage: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE leads SET stage=%s, updated_at=now() WHERE lower(email)=lower(%s)"
                        " AND stage NOT IN ('negotiating','closed-won')", (stage, lead_email))
        conn.commit()
    except Exception:
        conn.rollback()


def _suppress_email(conn, lead_email: str, reason: str) -> None:
    """Hard suppression for opt-outs (also read by lead_capture)."""
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS email_suppressions ("
                        " email TEXT PRIMARY KEY, reason TEXT, at TIMESTAMPTZ DEFAULT now())")
            cur.execute("INSERT INTO email_suppressions(email,reason) VALUES(lower(%s),%s)"
                        " ON CONFLICT (email) DO NOTHING", (lead_email, reason[:200]))
        conn.commit()
    except Exception:
        conn.rollback()


def ensure_log_at_boot() -> bool:
    """Create sales_reply_log in Postgres even before IMAP is enabled.

    Follow-up suppression and the CEO app read this table; without it,
    follow-ups cannot see who already replied.
    """
    url = _db_url()
    if not url:
        return False
    try:
        import psycopg2

        conn = psycopg2.connect(url, connect_timeout=5)
        try:
            _ensure_log(conn)
        finally:
            conn.close()
        return True
    except Exception:
        logger.debug("[REPLY] boot log migration skipped", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# drafting
# ---------------------------------------------------------------------------

def _catalog_text() -> str:
    from sincor2.sales_training_data import FACT_CATALOG, FACT_CATALOG_VERSION

    return f"(catalog version {FACT_CATALOG_VERSION})\n" + json.dumps(FACT_CATALOG, indent=1)


SYSTEM_PROMPT = """You write replies in Court Jansma's voice for SINCOR Business Solutions.
Rules:
- Plain, direct, warm, short: 60-130 words. No greeting clichés ("I hope this finds you well").
- Never use em dashes, en dashes, or double hyphens. No "not just", "rather than", "instead of".
- State ONLY facts from the catalog below. Never invent findings, customers, discounts, certificates, results, or timelines.
- If the sender asks something the catalog cannot answer, say Court will answer that part personally.
- Answer their actual question first. Offer one concrete next step when it fits (the $497 VENOM Payment Security Review, the $3,500 Pilot, or a reply).
- Follow the playbook block in the user message exactly: match their energy and length, one question back unless it says otherwise, never argue with a no.
- Sign off as: Court
- Output only the email body, no subject line.
Catalog:
{catalog}"""


def draft_reply(sender_name: str, subject: str, body: str, history: str = "",
                playbook: str = "") -> Tuple[str, str]:
    """Return (draft_text, model). Raises on API failure."""
    import httpx

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("no_anthropic_key")
    user = (f"Sender: {sender_name}\nSubject: {subject}\n\nTheir message:\n{body[:MAX_BODY_CHARS]}"
            + (f"\n\nEarlier thread:\n{history[:2000]}" if history else ""))
    if playbook:
        user = "Playbook for this reply:\n" + playbook[:1500] + "\n\n" + user
    payload = {
        "model": ANTHROPIC_MODELS[0],
        "max_tokens": 600,
        "system": SYSTEM_PROMPT.format(catalog=_catalog_text()),
        "messages": [{"role": "user", "content": user}],
    }
    last_err: Optional[str] = None
    for model in ANTHROPIC_MODELS:
        payload["model"] = model
        try:
            r = httpx.post("https://api.anthropic.com/v1/messages", json=payload, timeout=45,
                           headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            if r.status_code == 404:  # model not available on this account
                last_err = "404 " + model
                continue
            r.raise_for_status()
            data = r.json()
            text = "".join(b.get("text", "") for b in data.get("content", [])).strip()
            if text:
                return text, model
        except httpx.HTTPError as err:
            last_err = str(err)[:200]
            break
    raise RuntimeError(f"anthropic failed: {last_err}")


_STOP = {"the", "and", "for", "you", "your", "that", "with", "this", "have", "are", "what",
         "would", "could", "about", "there", "from", "they", "them", "been", "were", "when",
         "hi", "hello", "thanks", "thank", "best", "regards", "sent", "just", "will", "can"}


def _content_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower())
            if len(w) >= 5 and w not in _STOP}


def reply_quality_flags(draft: str, their_body: str) -> List[str]:
    """Catches nonsensical or off-target drafts before they are sent.

    Court (2026-12-25): the responder sent a nonsensical reply to Jeremy.
    A draft must (1) answer what they wrote: share at least one content
    word with their message when they wrote a real sentence, (2) stay
    short, (3) avoid template artifacts, (4) not invent figures: every
    number in the draft must appear in the fact catalog, (5) not repeat
    itself, and (6) sign off as Court.
    """
    flags: List[str] = []
    d = (draft or "").strip()
    if not d:
        return ["empty draft"]
    words = d.split()
    if len(words) > 160:
        flags.append(f"too long ({len(words)} words)")
    if len(words) < 12:
        flags.append("too short to answer anything")
    if re.search(r"\{\{|\}\}|\[(name|company|your name)\]|undefined|None\b|<[a-z]+>", d):
        flags.append("template artifact")
    their = _content_words(their_body)
    if len(_content_words(their_body)) >= 3 and not (_content_words(d) & their):
        flags.append("does not reference anything they wrote")
    try:
        from sincor2.sales_training_data import FACT_CATALOG
        catalog = json.dumps(FACT_CATALOG)
    except Exception:
        catalog = ""
    for num in re.findall(r"\$?\d[\d,.]*%?", d):
        core = num.strip("$").rstrip("%").replace(",", "").rstrip(".")
        if core and core not in catalog.replace(",", "") and num not in catalog:
            # Calendar dates like "the 20th" are allowed; figures are not.
            if not re.match(r"^\d{1,2}(st|nd|rd|th)$", num):
                flags.append(f"figure not in catalog: {num}")
    sents = [s.strip().lower() for s in re.split(r"[.!?]\s", d) if len(s.strip()) > 20]
    if len(sents) != len(set(sents)):
        flags.append("repeats a sentence")
    if not re.search(r"\bCourt\s*$", d.strip().splitlines()[-1].strip()) and "Court" not in d[-80:]:
        flags.append("missing Court sign-off")
    return flags


def draft_cleanly(sender_name: str, subject: str, body: str,
                  playbook: str = "", knowledge: str = "") -> Tuple[str, str]:
    """Draft; regenerate once on humanizer or quality flags. Returns (text, model)."""

    def gate(t: str) -> List[str]:
        return humanizer_flags(t) + reply_quality_flags(t, body)

    # "What do I know about this?" (Heyyyyy 08:48): logbook + lead record + lessons
    # ride along as thread history so the reply uses what we already know.
    ctx = "\n\n".join(x for x in (knowledge, "Unknown lead: first contact, keep it short."
                                  if not knowledge else "") if x)
    text, model = draft_reply(sender_name, subject, body, history=ctx, playbook=playbook)
    flags = gate(text)
    if flags:
        logger.info("[REPLY] voice/quality flags, regenerating: %s", flags[:3])
        text, model = draft_reply(
            sender_name, subject, body,
            history=ctx + "\n\n" +
                    "Your previous draft was rejected by the voice and quality gate: "
                    + "; ".join(flags[:6]) + ". Answer their actual message directly, "
                    "reference what they wrote, stay short, and use no figures that are not in the catalog.",
            playbook=playbook)
        if gate(text):
            raise ValueError("voice/quality: " + "; ".join(gate(text)[:4]))
    return text, model


# ---------------------------------------------------------------------------
# sending
# ---------------------------------------------------------------------------

def _smtp_send(user: str, pw: str, to: str, subject: str, text: str,
               in_reply_to: str, references: str, from_name: str) -> str:
    from sincor2 import comms_compliance

    msg = EmailMessage()
    msg["From"] = f"{from_name} <{user}>"
    msg["To"] = to
    msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    msg_id = make_msgid(domain="getsincor.com")
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references + " " + in_reply_to).strip()
    addr = comms_compliance.postal_address()
    lines = [text.strip(), "", "Court Jansma", "SINCOR Business Solutions LLC",
             "court@getsincor.com · getsincor.com"]
    if addr:
        lines.append(addr)
    unsub = comms_compliance.unsubscribe_url(to)
    if unsub:
        lines += ["", f"If you'd rather not hear from me, reply STOP or use: {unsub}"]
    msg.set_content("\n".join(lines))
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=ctx) as smtp:
        smtp.login(user, pw)
        smtp.send_message(msg)
    return msg_id


# ---------------------------------------------------------------------------
# main cycle
# ---------------------------------------------------------------------------

def _imap_connect(user: str, pw: str) -> imaplib.IMAP4_SSL:
    m = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    m.login(user, pw)
    return m


def _heartbeat(status: str, detail: str = "") -> None:
    """Best-effort write of the poller's latest outcome for the CEO app."""
    try:
        import psycopg2

        conn = psycopg2.connect(_db_url(), connect_timeout=5)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS sales_reply_heartbeat ("
                    " job TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT,"
                    " at TIMESTAMPTZ NOT NULL DEFAULT now())")
                cur.execute(
                    "INSERT INTO sales_reply_heartbeat(job,status,detail,at)"
                    " VALUES('sales_reply_responder',%s,%s,now())"
                    " ON CONFLICT (job) DO UPDATE SET status=EXCLUDED.status,"
                    " detail=EXCLUDED.detail, at=now()",
                    (status, (detail or "")[:300]))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.debug("[REPLY] heartbeat write skipped", exc_info=True)


def poll_once(send: bool = True) -> Dict[str, Any]:
    """One responder cycle. Never raises. Writes a heartbeat each run."""
    out = _poll_once(send)
    _heartbeat(out.get("status") or "unknown", out.get("error") or "")
    return out


def _poll_once(send: bool = True) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "ok", "seen": 0, "replied": 0, "blocked": 0,
                           "machine": 0, "needs_human": 0, "dupes": 0, "error": None}
    user = os.environ.get("ZOHO_MAIL_USER", "").strip()
    pw = os.environ.get("ZOHO_APP_PASSWORD", "").strip()
    if not (user and pw):
        out["status"] = "no_zoho_creds"
        return out
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        out["status"] = "no_anthropic_key"
        return out
    try:
        imap = _imap_connect(user, pw)
    except imaplib.IMAP4.error as err:
        msg = str(err)
        out["status"] = "no_imap" if "enable imap" in msg.lower() else "imap_login_failed"
        out["error"] = msg[:200]
        return out
    except OSError as err:
        out["status"] = "imap_unreachable"
        out["error"] = str(err)[:200]
        return out

    import psycopg2
    from sincor2 import sales_training_data as std

    conn = None
    try:
        conn = psycopg2.connect(_db_url(), connect_timeout=10)
        _ensure_log(conn)
    except Exception as err:
        out["status"] = "no_postgres"
        out["error"] = str(err)[:200]
        try:
            imap.logout()
        except Exception:
            pass
        return out

    from_name = os.environ.get("REPLY_FROM_NAME", "Court Jansma")
    try:
        imap.select("INBOX", readonly=False)
        since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - SCAN_SINCE_DAYS * 86400))
        typ, data = imap.uid("search", None, "UNSEEN", "SINCE", since)
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        for uid in uids[-MAX_REPLIES_PER_RUN * 3:]:
            typ, raw = imap.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                continue
            msg = email.message_from_bytes(raw[0][1], policy=email.policy.default)
            out["seen"] += 1
            _, sender = parseaddr(msg.get("From", ""))
            sender = sender.lower()
            subject = str(msg.get("Subject", ""))
            message_id = str(msg.get("Message-ID", "")).strip() or f"noid-{uid.decode()}"
            refs = str(msg.get("References", ""))
            body = _plain_body(msg)
            headers = {k.lower(): str(v) for k, v in msg.items()}
            std.capture_example(source="zoho_imap", direction="inbound",
                                message_id=message_id, body=body, lead_email=sender,
                                subject=subject, message_at=msg.get("Date"),
                                outcome="open", db_url=_db_url())
            imap.uid("store", uid, "+FLAGS", "(\\Seen)")
            if _seen(conn, message_id):
                out["dupes"] += 1
                continue
            if is_blocked(sender):
                out["blocked"] += 1
                _record(conn, message_id, sender, subject, "blocked", "BIQ blocklist")
                continue
            if is_machine(sender, headers):
                out["machine"] += 1
                _record(conn, message_id, sender, subject, "machine")
                continue
            from sincor2 import sales_playbook

            intent = sales_playbook.classify(body, subject)
            out.setdefault("intents", {})[intent] = out.setdefault("intents", {}).get(intent, 0) + 1
            try:
                from sincor2 import sales_lessons

                sales_lessons.log_event(sender, "they_wrote", f"{intent}: {body[:200]}")
            except Exception:
                pass
            if intent == "unsubscribe":
                out["unsubscribed"] = out.get("unsubscribed", 0) + 1
                _record(conn, message_id, sender, subject, "unsubscribed", "opt-out honored, no reply")
                _suppress_email(conn, sender, "unsubscribe")
                _mark_lead_stage(conn, sender, "closed-declined")
                try:
                    from sincor2 import outreach_metrics

                    outreach_metrics.record("unsubscribe", lead_email=sender)
                except Exception:
                    pass
                logger.info("[REPLY] opt-out honored for %s", sender)
                continue
            if not sales_playbook.auto_reply_allowed(intent):
                out["needs_human"] += 1
                _record(conn, message_id, sender, subject, "needs_human", f"intent={intent}")
                continue
            name = parseaddr(msg.get("From", ""))[0] or sender
            try:
                knowledge = sales_playbook.before_you_reply(sender, subject, body)
                text, model = draft_cleanly(name, subject, body,
                                            playbook=sales_playbook.directive(intent),
                                            knowledge=knowledge)
            except ValueError as err:  # humanizer rejected twice
                out["needs_human"] += 1
                _record(conn, message_id, sender, subject, "needs_human", f"intent={intent} {err}")
                continue
            except Exception as err:
                out["error"] = str(err)[:200]
                _record(conn, message_id, sender, subject, "draft_failed", str(err))
                continue
            if not send:
                out["needs_human"] += 1
                _record(conn, message_id, sender, subject, "draft_only", text[:900])
                continue
            try:
                sent_id = _smtp_send(user, pw, sender, subject, text, message_id, refs, from_name)
            except Exception as err:
                out["error"] = f"smtp: {str(err)[:180]}"
                _record(conn, message_id, sender, subject, "smtp_failed", str(err))
                continue
            out["replied"] += 1
            _record(conn, message_id, sender, subject, "replied", f"intent={intent} {model}")
            _mark_lead_replied(conn, sender)
            try:
                from sincor2 import sales_lessons

                sales_lessons.log_event(sender, "we_replied", f"{intent}: {text[:200]}")
            except Exception:
                pass
            try:
                from sincor2 import outreach_metrics

                outreach_metrics.record("reply", lead_email=sender, detail=intent)
            except Exception:
                pass
            std.capture_example(source="zoho_smtp", direction="outbound",
                                message_id=sent_id, body=text, lead_email=sender,
                                subject=subject, outcome="open",
                                context={"in_reply_to": message_id, "model": model,
                                         "auto_responder": "sales_reply_responder"},
                                db_url=_db_url())
            logger.info("[REPLY] answered %s in thread %s (%s)", sender, message_id[:40], model)
            if out["replied"] >= MAX_REPLIES_PER_RUN:
                break
    except Exception as err:
        out["status"] = "cycle_error"
        out["error"] = str(err)[:200]
        logger.exception("[REPLY] cycle error")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
        conn.close()
    return out
