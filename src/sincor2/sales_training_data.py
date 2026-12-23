"""Sales-closer training data: capture, label, export (2026-12-23).

Every real sales conversation is training data for the SINCOR sales
closer (fine-tuned open-weight model with scoped memory). This module
turns live threads into normalized, deduplicated, PII-redactable
examples stored in the CRM Postgres (``DATABASE_URL``) and exports them
as chat-format JSONL for fine-tuning.

Four memory tiers map onto the training example:

* **working**   — ``context.messages`` (the thread up to our reply) plus
                  ``context.deal_state`` (stage, objections, next step);
* **episodic**  — ``lead_email_sha256`` + ``outcome`` (the labeled result
                  of past deals; joined across examples at export time);
* **semantic**  — ``facts`` (verified product facts, from the versioned
                  catalog in :data:`FACT_CATALOG`); the model may only
                  state what is in this tier;
* **procedural**— ``rubric`` (labels: strength, weaknesses, objection
                  handling, CTA clarity, next best action).

Sources
-------
* :func:`capture_example` — programmatic capture (Resend drafts, manual
  sends, IMAP sync). Idempotent on ``example_sha256``.
* :func:`sync_zoho_imap` — read-only IMAP pull of the Zoho mailbox
  (``ZOHO_MAIL_USER`` / ``ZOHO_APP_PASSWORD``). Never marks messages
  read (BODY.PEEK) and never sends. Threads are keyed by the normalized
  subject (``Re:``/``Fwd:`` stripped) plus the other party's address.
* :func:`export_jsonl` — fine-tuning file: one chat example per our
  reply, with redacted context, the semantic facts and the rubric in
  the system prompt.

Privacy: :func:`redact` masks emails, phone numbers and wallet/tx
hashes. Raw text is stored once in Postgres (Court's own CRM); the
exported JSONL is redacted unless ``include_pii=True``.

Safety posture: SQL parameterized only; every Postgres failure is
logged and returned as ``None``/0 (capture must never break a send
path); ``SALES_TRAINING_DB_URL`` overrides ``DATABASE_URL``.
"""

from __future__ import annotations

import email as email_lib
import email.utils
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from email.header import decode_header, make_header
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger("sincor.sales_training")

TABLE = "sales_training_examples"

OUTCOMES = ("open", "replied", "engaged", "negotiating", "paid", "declined",
            "silent", "bounced")

# Verified product facts (semantic tier). Prices mirror the live checkout;
# update this catalog (bump FACT_CATALOG_VERSION) before any price change
# so training data never teaches a stale price.
FACT_CATALOG_VERSION = "2026-12-23"
FACT_CATALOG: Dict[str, Any] = {
    "offers": {
        "venom_review": {
            "price_usd": 497,
            "duration_hours": 72,
            "summary": "Focused review of one agent payment flow (payouts, "
                       "settlement, treasury or checkout): a working proof "
                       "for every finding, the written fix and a re-test.",
            "credit": "100% credited toward the VENOM Pilot within 30 days "
                      "of review delivery.",
            "page": "https://getsincor.com/venom/review",
            "checkout": "https://getsincor.com/checkout/rail-pack-venom_review",
        },
        "venom_pilot": {
            "price_usd": 3500,
            "duration_days": 14,
            "summary": "Deep security review of one bounded system, money "
                       "paths first. Every finding ships with a working "
                       "proof-of-concept, a full technical manual and the "
                       "fix; anything unproven is labelled a suspicion.",
            "credit": "100% credited toward the Flagship BITE within 30 "
                      "days of Pilot delivery.",
            "checkout": "https://getsincor.com/checkout/rail-pack-venom_pilot",
            "paypal": "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W",
        },
        "skill_packs": {
            "price_range_usd": [297, 497],
            "summary": "One-time B2B skill packs, template packs and "
                       "downloads for the SINCOR agent marketplace.",
        },
    },
    "payments": ["PayPal (card, Apple Pay, Venmo, balance)",
                 "USDC on Base"],
    "claims_policy": "State only facts from this catalog. Never invent "
                     "findings, discounts, customers or timelines.",
}

_DB_TIMEOUT_S = 10


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<![\w.])(\+?\d[\d\s().-]{7,}\d)(?![\w.])")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{40,64}\b")
_TX_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_SUBJECT_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd|aw)\s*:\s*)+", re.I)


def redact(text: str) -> str:
    """Mask emails, phone numbers and wallet/tx hashes."""
    out = _TX_RE.sub("[TX]", text or "")
    out = _HEX_RE.sub("[ADDR]", out)
    out = _EMAIL_RE.sub("[EMAIL]", out)
    out = _PHONE_RE.sub("[PHONE]", out)
    return out


def normalize_email(addr: str) -> str:
    return (addr or "").strip().strip("<>").lower()


def email_sha256(addr: str) -> str:
    return hashlib.sha256(normalize_email(addr).encode("utf-8")).hexdigest()


def thread_key(subject: str, counterpart: str) -> str:
    """Stable thread identity: normalized subject + counterpart address."""
    s = _SUBJECT_PREFIX_RE.sub("", subject or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return hashlib.sha256(
        f"{s}\x00{normalize_email(counterpart)}".encode("utf-8")).hexdigest()


def example_sha256(source: str, message_id: str, direction: str,
                   body: str) -> str:
    return hashlib.sha256(
        f"{source}\x00{message_id}\x00{direction}\x00{body}".encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------


def _db_url() -> str:
    url = (os.environ.get("SALES_TRAINING_DB_URL")
           or os.environ.get("DATABASE_URL") or "").strip()
    return url.replace("postgresql+psycopg2://", "postgresql://").replace(
        "postgres+psycopg2://", "postgresql://")


def enabled() -> bool:
    raw = (os.environ.get("SALES_TRAINING_CAPTURE") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off") and bool(_db_url())


def _connect(url: Optional[str] = None):
    import psycopg2  # lazy: only needed when capture is enabled
    return psycopg2.connect(url or _db_url(), connect_timeout=_DB_TIMEOUT_S)


def _ensure_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE} ("
            " id bigserial PRIMARY KEY,"
            " example_sha256 text NOT NULL UNIQUE,"
            " source text NOT NULL,"
            " direction text NOT NULL,"
            " message_id text NOT NULL DEFAULT '',"
            " message_at timestamptz,"
            " lead_email text NOT NULL DEFAULT '',"
            " lead_email_sha256 text NOT NULL DEFAULT '',"
            " org text NOT NULL DEFAULT '',"
            " subject text NOT NULL DEFAULT '',"
            " thread_key text NOT NULL DEFAULT '',"
            " body text NOT NULL DEFAULT '',"
            " context jsonb NOT NULL DEFAULT '{}'::jsonb,"
            " outcome text NOT NULL DEFAULT 'open',"
            " rubric jsonb,"
            " facts_version text NOT NULL DEFAULT '',"
            " created_at timestamptz NOT NULL DEFAULT now())")
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS {TABLE}_thread_idx"
            f" ON {TABLE} (thread_key, message_at)")
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS {TABLE}_lead_idx"
            f" ON {TABLE} (lead_email_sha256)")
    conn.commit()


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        d = email.utils.parsedate_to_datetime(str(value))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def capture_example(*, source: str, direction: str, message_id: str,
                    body: str, lead_email: str = "", org: str = "",
                    subject: str = "", message_at: Any = None,
                    context: Optional[Dict[str, Any]] = None,
                    outcome: str = "open",
                    rubric: Optional[Dict[str, Any]] = None,
                    db_url: Optional[str] = None) -> Optional[int]:
    """Insert one example; returns the row id or None on duplicate/failure.

    Never raises: capture sits on send/receive paths.
    """
    if direction not in ("outbound", "inbound"):
        logger.warning("[TRAIN] ignoring unknown direction %r", direction)
        return None
    if outcome not in OUTCOMES:
        outcome = "open"
    url = db_url or _db_url()
    if not url:
        return None
    digest = example_sha256(source, message_id, direction, body or "")
    conn = None
    try:
        conn = _connect(url)
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {TABLE} (example_sha256, source, direction,"
                " message_id, message_at, lead_email, lead_email_sha256, org,"
                " subject, thread_key, body, context, outcome, rubric,"
                " facts_version)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,"
                "%s::jsonb,%s)"
                " ON CONFLICT (example_sha256) DO NOTHING RETURNING id",
                (digest, source, direction, message_id or "",
                 _parse_ts(message_at), normalize_email(lead_email),
                 email_sha256(lead_email) if lead_email else "", org or "",
                 subject or "", thread_key(subject, lead_email),
                 body or "", json.dumps(context or {}, sort_keys=True,
                                       default=str),
                 outcome,
                 json.dumps(rubric, sort_keys=True) if rubric else None,
                 FACT_CATALOG_VERSION))
            row = cur.fetchone()
        conn.commit()
        return int(row[0]) if row else None
    except Exception as err:  # noqa: BLE001 - never fatal by contract
        logger.warning("[TRAIN] capture failed (%s): %s", source, err)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def label_thread(thread_key_value: str, outcome: str,
                 db_url: Optional[str] = None) -> int:
    """Set the outcome label for every example in a thread. Returns rows."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    url = db_url or _db_url()
    if not url:
        return 0
    conn = None
    try:
        conn = _connect(url)
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(f"UPDATE {TABLE} SET outcome = %s WHERE thread_key = %s",
                        (outcome, thread_key_value))
            n = cur.rowcount
        conn.commit()
        return int(n)
    finally:
        if conn is not None:
            conn.close()


def stats(db_url: Optional[str] = None) -> Dict[str, Any]:
    url = db_url or _db_url()
    if not url:
        return {"enabled": False}
    conn = None
    try:
        conn = _connect(url)
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {TABLE}")
            total = int(cur.fetchone()[0])
            cur.execute(f"SELECT outcome, count(*) FROM {TABLE}"
                        " GROUP BY outcome")
            by_outcome = dict(cur.fetchall())
            cur.execute(f"SELECT count(DISTINCT thread_key) FROM {TABLE}")
            threads = int(cur.fetchone()[0])
            cur.execute(f"SELECT count(*) FROM {TABLE} WHERE rubric IS NOT NULL")
            labeled = int(cur.fetchone()[0])
        return {"enabled": True, "examples": total, "threads": threads,
                "rubric_labeled": labeled, "by_outcome": by_outcome}
    finally:
        if conn is not None:
            conn.close()


# ---------------------------------------------------------------------------
# Zoho IMAP sync (read-only)
# ---------------------------------------------------------------------------

_ZOHO_FOLDERS = ("INBOX", "Sent", "Sent Items", "\"Sent Items\"", "\"Sent\"")


def _decode(raw: Any) -> str:
    try:
        return str(make_header(decode_header(raw or "")))
    except Exception:
        return str(raw or "")


def _plain_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and \
                    "attachment" not in (part.get("Content-Disposition") or ""):
                try:
                    return part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    continue
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    html = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    continue
                return re.sub(r"<[^>]+>", " ", html)
        return ""
    try:
        return msg.get_payload(decode=True).decode(
            msg.get_content_charset() or "utf-8", "replace")
    except Exception:
        return str(msg.get_payload() or "")


def _strip_quoted(text: str) -> str:
    """Drop quoted history (lines starting '>' and 'On ... wrote:' blocks)."""
    lines: List[str] = []
    for line in (text or "").splitlines():
        if line.lstrip().startswith(">"):
            continue
        if re.match(r"^\s*(On|From:|-----Original Message)", line) and lines:
            break
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


def sync_zoho_imap(*, self_address: Optional[str] = None,
                   since_days: int = 30, max_per_folder: int = 500,
                   imap=None, db_url: Optional[str] = None) -> Dict[str, int]:
    """Pull recent mail over IMAP and capture each message as an example.

    ``imap`` may be injected (tests): any object with ``login``, ``select``,
    ``search``, ``fetch``, ``logout`` compatible with ``imaplib.IMAP4_SSL``.
    Returns counts. Never raises on per-message errors; raises only when
    the connection itself fails (the caller logs it).
    """
    user = (self_address or os.environ.get("ZOHO_MAIL_USER") or "").strip()
    pw = (os.environ.get("ZOHO_APP_PASSWORD") or "").strip()
    counts = {"seen": 0, "captured": 0, "duplicate_or_failed": 0,
              "folders": 0}
    if imap is None:
        import imaplib
        imap = imaplib.IMAP4_SSL("imap.zoho.com", 993)
        imap.login(user, pw)
    try:
        from datetime import timedelta
        since = (datetime.now(timezone.utc) - timedelta(days=since_days)) \
            .strftime("%d-%b-%Y")
        for folder in _ZOHO_FOLDERS:
            try:
                typ, _ = imap.select(folder, readonly=True)
                if typ != "OK":
                    continue
            except Exception:
                continue
            counts["folders"] += 1
            try:
                typ, data = imap.search(None, f'(SINCE {since})')
            except Exception:
                continue
            ids = (data[0] or b"").split() if data and data[0] else []
            for mid in ids[-max_per_folder:]:
                try:
                    typ, parts = imap.fetch(mid, "(BODY.PEEK[])")
                    if typ != "OK" or not parts:
                        continue
                    raw = parts[0][1]
                    msg = email_lib.message_from_bytes(raw)
                except Exception as err:
                    logger.debug("[TRAIN] fetch %s failed: %s", mid, err)
                    continue
                counts["seen"] += 1
                sender = normalize_email(email_lib.utils.parseaddr(
                    msg.get("From", ""))[1])
                is_out = bool(user) and sender == normalize_email(user)
                other = sender
                if is_out:
                    to_list = email_lib.utils.getaddresses([msg.get("To", "")])
                    other = normalize_email(to_list[0][1]) if to_list else ""
                body = _strip_quoted(_plain_body(msg))
                if not body:
                    continue
                row_id = capture_example(
                    source="zoho_imap",
                    direction="outbound" if is_out else "inbound",
                    message_id=(msg.get("Message-ID") or "").strip(),
                    body=body,
                    lead_email=other,
                    subject=_decode(msg.get("Subject", "")),
                    message_at=msg.get("Date"),
                    context={"folder": folder},
                    outcome="open",
                    db_url=db_url)
                if row_id is None:
                    counts["duplicate_or_failed"] += 1
                else:
                    counts["captured"] += 1
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return counts


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are SINCOR's sales closer. Write the next email in the thread.\n"
    "Rules: state ONLY facts from the FACTS section; never invent findings,"
    " discounts, customers or timelines. One clear call to action. Short,"
    " specific, no hype. If the prospect declined, respect it and keep the"
    " door open without pressure.\n\nFACTS (v{facts_version}):\n{facts}"
)


def _facts_text() -> str:
    return json.dumps(FACT_CATALOG, indent=1, sort_keys=True)


def _threads(db_url: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    url = db_url or _db_url()
    conn = _connect(url)
    try:
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, direction, lead_email, org, subject, body,"
                f" context, outcome, rubric, message_at FROM {TABLE}"
                " ORDER BY thread_key, message_at NULLS FIRST, id")
            cols = [c.name for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()
    # recompute thread key in Python so a lead-email change never splits
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        key = thread_key(r.get("subject") or "", r.get("lead_email") or "")
        out.setdefault(key, []).append(r)
    return out


def _render_thread(msgs: List[Dict[str, Any]], upto: int,
                   include_pii: bool) -> str:
    lines = []
    for m in msgs[:upto + 1]:
        who = "US" if m["direction"] == "outbound" else "PROSPECT"
        body = m["body"] if include_pii else redact(m["body"])
        lead = normalize_email(m.get("lead_email") or "")
        if not include_pii and "@" in lead:
            local, domain = lead.split("@", 1)
            lead = f"{local[:2]}***@{domain}"
        lines.append(
            f"--- {who} ({m['direction']}) prospect={lead}\n{body.strip()}")
    return "\n\n".join(lines)


def export_jsonl(out_path: str, *, include_pii: bool = False,
                 min_reply_chars: int = 40,
                 db_url: Optional[str] = None) -> Dict[str, int]:
    """Write chat-format fine-tuning examples: one per outbound reply.

    Skipped: replies shorter than ``min_reply_chars`` (footers, oks).
    """
    threads = _threads(db_url)
    written = 0
    skipped = 0
    facts = _facts_text()
    with open(out_path, "w", encoding="utf-8") as fh:
        for key, msgs in threads.items():
            for i, m in enumerate(msgs):
                if m["direction"] != "outbound":
                    continue
                if len((m["body"] or "").strip()) < min_reply_chars:
                    skipped += 1
                    continue
                if i == 0:
                    skipped += 1  # no prospect context: cold open, keep out
                    continue
                system = SYSTEM_PROMPT.format(
                    facts_version=FACT_CATALOG_VERSION, facts=facts)
                if m.get("rubric"):
                    system += "\n\nCOACHING RUBRIC: " + json.dumps(
                        m["rubric"], sort_keys=True)
                rec = {
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": _render_thread(
                            msgs, i - 1, include_pii)},
                        {"role": "assistant",
                         "content": m["body"] if include_pii
                         else redact(m["body"])},
                    ],
                    "metadata": {
                        "thread_key": key,
                        "org": m.get("org") or "",
                        "outcome": m.get("outcome") or "open",
                        "facts_version": FACT_CATALOG_VERSION,
                    },
                }
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                written += 1
    return {"written": written, "skipped": skipped, "threads": len(threads)}


# ---------------------------------------------------------------------------
# CLI: python -m sincor2.sales_training_data <sync|stats|export> ...
# ---------------------------------------------------------------------------


def _main(argv: Optional[Iterable[str]] = None) -> int:
    import argparse
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="sales_training_data")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="read-only Zoho IMAP pull")
    s.add_argument("--since-days", type=int, default=30)
    sub.add_parser("stats")
    e = sub.add_parser("export", help="write fine-tuning JSONL")
    e.add_argument("out")
    e.add_argument("--include-pii", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "sync":
        print(sync_zoho_imap(since_days=args.since_days))
    elif args.cmd == "stats":
        print(json.dumps(stats(), indent=1, default=str))
    elif args.cmd == "export":
        print(export_jsonl(args.out, include_pii=args.include_pii))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
