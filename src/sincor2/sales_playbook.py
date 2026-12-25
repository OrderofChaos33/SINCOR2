"""Inbound reply playbook: classify the prospect's message, then answer it
the way a strong human salesperson would.

Every inbound reply is triaged into one intent. The intent decides the
strategy handed to the drafting model and the hard rules applied after
drafting (some intents never get an auto-reply, some never pitch).
Principles, in order:

1. Answer what they asked, first sentence.
2. Match their energy: short reply to a short message.
3. One question back, always, so the conversation keeps moving (unless
   they said no).
4. Never argue with a "no". Thank them, leave the door open, stop.
5. Pricing questions get the price and the link, no call needed.
6. "What is this?" gets two sentences and the one line that matters.
7. Anything about scope, contracts, refunds, legal or custom work goes
   to Court personally.
8. Opt-outs are honored silently and immediately.

Used by ``sales_reply_responder.poll_once``. Never raises.
"""
from __future__ import annotations

import re
import time
from typing import Dict, List, Tuple

REVIEW_URL = "https://getsincor.com/venom/review"
PILOT_URL = "https://getsincor.com/venom/pilot"

# (intent, regex, weight)
_RULES: List[Tuple[str, re.Pattern, int]] = [
    ("unsubscribe", re.compile(r"\b(unsubscribe|opt[\s-]?out|remove me|take me off|stop emailing|"
                               r"delete my (info|data)|no more emails)\b", re.I), 10),
    ("not_interested", re.compile(r"\b(not interested|no thanks|no thank you|nope|pass|"
                                  r"we're good|not for us|please don't|don't contact)\b", re.I), 9),
    ("already_covered", re.compile(r"\b(we (already )?(have|work with|use)|in house|internal team|"
                                   r"soc ?2|audit(ed)? last year)\b", re.I), 5),
    ("pricing", re.compile(r"\b(price|pricing|cost|how much|rates?|budget|quote|fee|fees)\b", re.I), 7),
    # Heyyyy method (06:41): money decisions are a human yes, always.
    ("refund_or_legal", re.compile(r"\b(refund|invoice|contract|msa|nda|terms|liabilit|"
                                   r"legal|lawsuit|gdpr|dpa|po\b|purchase order)\b", re.I), 8),
    ("book_call", re.compile(r"\b(call|meeting|book|calendar|schedule|zoom|demo|talk)\b", re.I), 6),
    ("refer_other", re.compile(r"\b(wrong person|talk to|reach out to|cc'?ing|not my area|"
                               r"our (cto|ciso|head|vp|founder))\b", re.I), 6),
    ("timing_later", re.compile(r"\b(later|next quarter|after (the )?(holidays|launch|raise)|"
                                r"circle back|not right now|q[1-4])\b", re.I), 6),
    ("what_is_this", re.compile(r"\b(who (is|are) (you|this)|what (is|are) (this|you|sincor)|"
                                r"what do you do|how did you get|where did you get)\b", re.I), 7),
    ("skeptic", re.compile(r"\b(scam|spam|another|generic|copy.?paste|bots?|automated|"
                           r"proof|evidence|case stud|results|clients?)\b", re.I), 4),
    ("security_detail", re.compile(r"\b(scope|findings|methodology|what (do|does) (you|it) (find|cover)|"
                                   r"report|deliverable|fix|remediat)\b", re.I), 5),
    ("interested", re.compile(r"\b(interested|yes|sure|sounds good|send (it|more|details|info)|"
                              r"happy to|let's|ok(ay)?|what's next|how do we start)\b", re.I), 6),
]

# What the drafter must do for each intent, and hard constraints.
PLAYBOOK: Dict[str, Dict[str, str]] = {
    "unsubscribe": {
        "auto_reply": False,
        "strategy": "Opt-out. No reply. Add the address to the suppression list.",
    },
    "not_interested": {
        "auto_reply": True,
        "strategy": "Thank them in one or two sentences, no pitch, no link, no follow-up. "
                    "Leave one open door ('if payment security ever comes up, I'm one email away'). "
                    "No question back.",
    },
    "already_covered": {
        "auto_reply": True,
        "strategy": "Acknowledge what they have. Ask one specific question: when was that review "
                    "done and did it include agent or API payment flows. No pitch unless they ask.",
    },
    "pricing": {
        "auto_reply": True,
        "strategy": "Give the exact price and what it covers in one or two sentences, then the link. "
                    "No call needed. Ask if they want the scope for their specific flow.",
    },
    "refund_or_legal": {
        "auto_reply": False,
        "strategy": "Refunds, contracts and legal terms are Court's call personally; never answer them. "
                    "Park for Court and he replies the same day.",
    },
    "book_call": {
        "auto_reply": True,
        "strategy": "Offer the no-call path first (the review link), then say Court can do a short "
                    "call if they prefer. Ask for two time windows. Do not invent a booking link.",
    },
    "refer_other": {
        "auto_reply": True,
        "strategy": "Thank them, ask who the right person is and whether a short forward from them "
                    "would work better than a cold note from Court.",
    },
    "timing_later": {
        "auto_reply": True,
        "strategy": "Agree on the timing, no pressure. Ask one question about what would make it "
                    "worth it when they're ready, and say Court will check back then.",
    },
    "what_is_this": {
        "auto_reply": True,
        "strategy": "Two sentences on who Court is and why he wrote, plus the one line that matters: "
                    "VENOM review of their payment flow for $497. One question about their flow.",
    },
    "skeptic": {
        "auto_reply": True,
        "strategy": "No defensiveness. Say plainly that it's a personal note from Court, then give "
                    "one verifiable fact (the public proofs page https://getsincor.com/proofs or "
                    "the review link). Ask what would make it worth five minutes.",
    },
    "security_detail": {
        "auto_reply": True,
        "strategy": "Explain the review in concrete terms: one payment flow, 4 hours, every finding "
                    "with a working proof and a written fix. Ask which flow they'd want covered.",
    },
    "interested": {
        "auto_reply": True,
        "strategy": "Great, move to the next step now: the review link and one question that "
                    "scopes it (which payment flow). Short.",
    },
    "question": {
        "auto_reply": True,
        "strategy": "Answer their actual question first, in one or two sentences, from the catalog "
                    "only. Then one short question back.",
    },
}


def classify(body: str, subject: str = "") -> str:
    """Return the playbook intent for one inbound message."""
    text = f"{subject}\n{body or ''}"
    best, best_score = "question", 0
    for intent, rx, weight in _RULES:
        hits = len(rx.findall(text))
        if not hits:
            continue
        score = weight + min(3, hits - 1)
        if intent == "interested" and re.search(r"\bnot\b|\bno\b", text, re.I):
            score -= 4
        if score > best_score:
            best, best_score = intent, score
    return best


def directive(intent: str) -> str:
    """The strategy block handed to the drafting model."""
    pb = PLAYBOOK.get(intent) or PLAYBOOK["question"]
    return ("Playbook intent: " + intent + ".\n" + pb["strategy"] +
            "\nKeep it to the length their message calls for; one question back unless the "
            "strategy says otherwise. Price facts: $497 VENOM Payment Security Review (4 hours, "
            f"one payment flow) {REVIEW_URL}; $3,500 VENOM Pilot (14 days, one bounded system) {PILOT_URL}.")


def auto_reply_allowed(intent: str) -> bool:
    pb = PLAYBOOK.get(intent)
    return bool(pb and pb.get("auto_reply", True))


#: Intents that count as a positive signal for the reply-rate scoreboard.
POSITIVE_INTENTS = frozenset({"interested", "pricing", "book_call", "security_detail",
                              "refer_other"})


def _ago(ts) -> str:
    try:
        hrs = max(0.0, (time.time() - float(ts)) / 3600)
        return f"{hrs:.1f}h ago" if hrs < 48 else f"{hrs / 24:.0f}d ago"
    except Exception:
        return "?"


def before_you_reply(sender_email: str, subject: str, body: str) -> str:
    """'What do I know about this?' (Heyyyyy 08:48): thread history,
    what we already sent, and the lessons tier, as prompt context.
    Never raises; returns "" when nothing is known."""
    parts: List[str] = []
    try:
        from sincor2 import sales_lessons

        tl = list(reversed(sales_lessons.timeline(sender_email, limit=8)))
        if tl:
            parts.append("What we already know about this lead (logbook, newest last):")
            parts += [f"- {_ago(t.get('ts'))}: {t.get('kind')} {str(t.get('detail', ''))[:120]}"
                      for t in tl]
    except Exception:
        pass
    try:
        import psycopg2
        import os

        url = (os.environ.get("DATABASE_URL") or "").strip().replace(
            "postgresql+psycopg2://", "postgresql://")
        if url:
            conn = psycopg2.connect(url, connect_timeout=5)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT name, org, hook, stage, source, bank FROM leads"
                                " WHERE lower(email)=lower(%s) LIMIT 1", (sender_email,))
                    row = cur.fetchone()
                if row:
                    name, org, hook, stage, source, bank = row
                    parts.append(f"Lead record: name={name or '?'}, org={org or '?'}, "
                                 f"stage={stage}, source={source or 'import'}, score={bank}, "
                                 f"what they do: {hook or '?'}")
            finally:
                conn.close()
    except Exception:
        pass
    try:
        from sincor2 import sales_lessons

        lessons = sales_lessons.lessons_for("outreach", limit=4)
        if lessons:
            parts.append("Lessons from past replies (why, not just what):")
            parts += [f"- {l[:160]}" for l in lessons]
    except Exception:
        pass
    return "\n".join(parts)
