"""CRM batch: one-tap approval gate + builder-first personalized template."""
from sincor2 import comms_gating as cg
from sincor2.outreach_engine import OutreachEngine


def test_crm_gate_off_without_env(monkeypatch):
    monkeypatch.delenv("OUTREACH_ALLOW_DISCOVERED", raising=False)
    cg._CRM_APPROVAL_CACHE.update({"at": 0, "ok": False})
    assert cg._crm_batch_approved() is False


def test_crm_gate_requires_approval(monkeypatch):
    monkeypatch.setenv("OUTREACH_ALLOW_DISCOVERED", "true")

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass
        def fetchone(self): return ("pending",)

    class Conn:
        def cursor(self): return Cur()
        def close(self): pass

    import psycopg2
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **k: Conn())
    cg._CRM_APPROVAL_CACHE.update({"at": 0, "ok": False})
    assert cg._crm_batch_approved() is False


def test_crm_payload_is_personalized_and_compliant():
    e = OutreachEngine.__new__(OutreachEngine)
    e.from_name = "Court Jansma"
    e.from_email = "support@getsincor.com"
    p = e._build_crm_payload(
        {"email": "x@octroi.xyz", "org": "Octroi",
         "hook": "Octroi settles agent payments on Base \u2014 via x402; more text here that should be trimmed."},
        "https://getsincor.com/unsubscribe/t",
        "SINCOR Business Solutions LLC, 715 Park Pl, Clinton, IA 52732")
    t = p["text"]
    assert "Octroi" in t and "$497" in t and "715 Park Pl" in t
    assert "getsincor.com/unsubscribe/t" in t and "List-Unsubscribe" in p["headers"]
    assert "\u2014" not in t and "not just" not in t
    from sincor2.sales_reply_responder import humanizer_flags
    assert humanizer_flags(t) == []
