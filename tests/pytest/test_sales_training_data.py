"""Sales training data: redaction, capture idempotency, IMAP sync, export.

Postgres-backed tests run only when ``SINCOR_TEST_PG_URL`` is set. They
create an isolated schema per test (search_path) so the production
``sales_training_examples`` table is never touched.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

from sincor2 import sales_training_data as std


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


def test_redact_masks_emails_phones_and_hashes():
    text = ("ping aaron@topazdex.com or +1 (515) 555-0100 about "
            "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac and tx "
            "0x" + "ab" * 32)
    out = std.redact(text)
    assert "aaron@topazdex.com" not in out
    assert "555-0100" not in out
    assert "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac" not in out
    assert "[EMAIL]" in out and "[PHONE]" in out and "[ADDR]" in out
    assert "[TX]" in out


def test_redact_leaves_normal_numbers_and_prices():
    out = std.redact("The VENOM Pilot is $3,500 for 14 days in 2026.")
    assert out == "The VENOM Pilot is $3,500 for 14 days in 2026."


def test_thread_key_ignores_reply_prefixes_and_case():
    a = std.thread_key("Re: Fwd: Connecting, Binul — EdgeRail",
                       "BinulNethaka297@gmail.com")
    b = std.thread_key("connecting, binul — edgerail", "binulnethaka297@gmail.com")
    assert a == b
    assert std.thread_key("Other subject", "binulnethaka297@gmail.com") != a


def test_example_digest_is_stable_and_distinct():
    d1 = std.example_sha256("zoho_imap", "<m1>", "outbound", "hi")
    d2 = std.example_sha256("zoho_imap", "<m1>", "outbound", "hi")
    d3 = std.example_sha256("zoho_imap", "<m1>", "inbound", "hi")
    assert d1 == d2 and d1 != d3


def test_strip_quoted_removes_history():
    raw = ("Thanks — happy to look.\n\nCourt\n\n"
           "> earlier line\nOn Mon, Dec 21, 2026 someone wrote:\nold text")
    assert std._strip_quoted(raw) == "Thanks — happy to look.\n\nCourt"


def test_capture_disabled_without_db(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("SALES_TRAINING_DB_URL", raising=False)
    assert std.capture_example(source="t", direction="outbound",
                               message_id="1", body="x") is None
    assert std.enabled() is False


# ---------------------------------------------------------------------------
# Postgres-backed
# ---------------------------------------------------------------------------

PG = os.environ.get("SINCOR_TEST_PG_URL")
pg_only = pytest.mark.skipif(not PG, reason="SINCOR_TEST_PG_URL not set")


@pytest.fixture
def pg(monkeypatch):
    """Point the module at an isolated schema on the test database."""
    if not PG:
        pytest.skip("SINCOR_TEST_PG_URL not set")
    import psycopg2
    schema = "ttest_" + uuid.uuid4().hex[:12]

    def _connect(url=None):
        conn = psycopg2.connect(url or PG, connect_timeout=10)
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            cur.execute(f"SET search_path TO {schema}")
        conn.commit()
        return conn

    monkeypatch.setattr(std, "_connect", _connect)
    monkeypatch.setenv("SALES_TRAINING_DB_URL", PG)
    yield {"url": PG, "schema": schema}

    conn = psycopg2.connect(PG, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        conn.commit()
    finally:
        conn.close()


class _FakeIMAP:
    """Minimal imaplib stand-in: folder -> list of raw RFC822 bytes."""

    def __init__(self, folders):
        self.folders = folders
        self.selected = None
        self.used_peek = True

    def select(self, folder, readonly=False):
        assert readonly is True
        self.selected = folder if folder in self.folders else None
        return ("OK", [b"1"]) if self.selected else ("NO", [b""])

    def search(self, charset, criteria):
        assert "SINCE" in criteria
        n = len(self.folders[self.selected])
        return ("OK", [" ".join(str(i + 1) for i in range(n)).encode()])

    def fetch(self, mid, spec):
        assert "BODY.PEEK" in spec  # never marks mail read
        raw = self.folders[self.selected][int(mid) - 1]
        return ("OK", [(b"1 (BODY[] {%d}" % len(raw), raw)])

    def login(self, u, p):
        raise AssertionError("injected IMAP must not need login")

    def logout(self):
        pass


def _msg(frm, to, subject, body, mid, date="Tue, 22 Dec 2026 10:00:00 -0600"):
    return (f"From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\n"
            f"Date: {date}\r\nMessage-ID: {mid}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{body}\r\n").encode("utf-8")


@pg_only
def test_capture_is_idempotent_and_labels_thread(pg):
    kw = dict(source="resend_draft", direction="outbound",
              message_id="<d1@sincor>", body="Thanks for the reply. " * 5,
              lead_email="Ayoola@Gmail.com", org="Fusebox",
              subject="Re: Two slots open on the 21st",
              outcome="open")
    first = std.capture_example(**kw)
    assert isinstance(first, int)
    assert std.capture_example(**kw) is None  # duplicate digest
    assert std.capture_example(**{**kw, "direction": "bogus", "message_id": "x"}) is None

    key = std.thread_key(kw["subject"], kw["lead_email"])
    assert std.label_thread(key, "replied") == 1
    s = std.stats()
    assert s["examples"] == 1 and s["threads"] == 1
    assert s["by_outcome"] == {"replied": 1}

    import psycopg2
    conn = psycopg2.connect(pg["url"])
    try:
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {pg['schema']}")
            cur.execute(f"SELECT lead_email_sha256, lead_email FROM {std.TABLE}")
            sha, stored = cur.fetchone()
    finally:
        conn.close()
    assert stored == "ayoola@gmail.com"
    assert sha == std.email_sha256("ayoola@gmail.com")


@pg_only
def test_sync_zoho_imap_captures_both_directions(pg):
    me = "court@sincor.com"
    fake = _FakeIMAP({
        "INBOX": [_msg("Binul <binulnethaka297@gmail.com>", me,
                       "Re: Connecting, Binul — EdgeRail",
                       "Understood, but we are not ready this quarter.",
                       "<in-1@mail.gmail.com>")],
        "Sent": [_msg(f"Court <{me}>", "binulnethaka297@gmail.com",
                      "Connecting, Binul — EdgeRail",
                      "Binul, quick note on EdgeRail's agent payments. " * 2,
                      "<out-1@sincor.com>")],
    })
    counts = std.sync_zoho_imap(self_address=me, imap=fake, db_url=pg["url"])
    assert counts["captured"] == 2 and counts["folders"] == 2
    # Second sync: idempotent
    counts2 = std.sync_zoho_imap(self_address=me, imap=fake, db_url=pg["url"])
    assert counts2["captured"] == 0 and counts2["duplicate_or_failed"] == 2


@pg_only
def test_export_jsonl_chat_format_and_redaction(pg, tmp_path):
    me = "court@sincor.com"
    lead = "pascal@jarvis.network"
    fake = _FakeIMAP({
        "INBOX": [_msg(f"Pascal <{lead}>", me, "Re: Jarvis",
                       "Interesting. What does the Pilot cost?", "<i1>")],
        "Sent": [_msg(f"Court <{me}>", lead, "Re: Jarvis",
                      "Pascal, the VENOM Pilot is $3,500 for 14 days and "
                      "100% credited toward the Flagship.",
                      "<o1>")],
    })
    std.sync_zoho_imap(self_address=me, imap=fake, db_url=pg["url"])
    std.label_thread(std.thread_key("Re: Jarvis", lead), "replied")
    out = tmp_path / "train.jsonl"
    res = std.export_jsonl(str(out), db_url=pg["url"])
    assert res["written"] == 1
    rec = json.loads(out.read_text().splitlines()[0])
    assert [m["role"] for m in rec["messages"]] == ["system", "user",
                                                    "assistant"]
    assert "FACTS" in rec["messages"][0]["content"]
    assert rec["metadata"]["outcome"] == "replied"
    text = out.read_text()
    assert lead not in text  # redacted by default
    assert "pa***@jarvis.network" in text
