"""Approval items for the sales packet publish gate and the IMAP reply responder."""
from sincor2.ceo_dashboard import DEFAULT_APPROVALS


def _keys():
    return {a["key"] for a in DEFAULT_APPROVALS}


def test_sales_packet_publish_gate_exists():
    assert "publish_sales_packet" in _keys()


def test_reply_responder_imap_item_exists():
    assert "reply_responder_imap" in _keys()


def test_outreach_scale_items_exist():
    assert {"outreach_secondary_domains", "resend_webhook_secret"} <= _keys()


def test_approval_items_have_title_and_detail():
    for a in DEFAULT_APPROVALS:
        assert a["title"].strip() and a["detail"].strip()
