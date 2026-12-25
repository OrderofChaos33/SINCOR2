"""CEO app: live action items derived from real state."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from sincor2 import ceo_dashboard as cd  # noqa: E402


def _base(**over):
    out = {
        "checks": {
            "zoho_app_password_len": 16, "resend_webhook_configured": True,
            "outreach_mailboxes": 8, "reply_log_table": True,
        },
        "replies": {"enabled": True, "heartbeat": {"status": "ok", "age_min": 1.0}},
        "revenue": {"all_time_usd": 497.0, "pending_paypal_orders": 0},
        "pipeline": {"conversations": []},
        "treasury": {"usdc": 25.0, "eth": 0.001},
        "engine": {"fresh_minutes": 0.5},
    }
    out.update(over)
    return out


def test_healthy_system_has_no_actions():
    assert cd.live_actions(_base()) == []


def test_short_zoho_password_and_imap_flagged_first():
    st = _base()
    st["checks"]["zoho_app_password_len"] = 9
    st["replies"]["heartbeat"] = {"status": "no_imap", "age_min": 2.0}
    keys = [a["key"] for a in cd.live_actions(st)]
    assert keys[:2] == ["live_first_sale", "live_zoho_app_password"] or \
        set(keys[:2]) == {"live_zoho_app_password", "live_enable_imap"}
    assert "live_enable_imap" in keys
    assert all(a["priority"] >= 1 for a in cd.live_actions(st))


def test_first_sale_action_names_warm_threads():
    st = _base()
    st["revenue"]["all_time_usd"] = 0
    st["pipeline"]["conversations"] = [
        {"org": "Fusebox", "outcome": "replied"},
        {"org": "EdgeRail", "outcome": "declined"},
    ]
    acts = {a["key"]: a for a in cd.live_actions(st)}
    assert "Fusebox" in acts["live_first_sale"]["detail"]
    assert "EdgeRail" not in acts["live_first_sale"]["detail"]
    assert acts["live_first_sale"]["link"].startswith("https://getsincor.com/")


def test_each_action_has_link_or_is_internal():
    st = _base()
    st["checks"].update({"resend_webhook_configured": False, "outreach_mailboxes": 1,
                         "reply_log_table": False})
    st["engine"]["fresh_minutes"] = 120
    st["treasury"] = {"usdc": 0, "eth": 0, "address": cd.TREASURY}
    for a in cd.live_actions(st):
        assert a["link"].startswith("https://") or a["link"] == ""
        assert a["title"] and a["detail"]


def test_stale_engine_flagged():
    st = _base()
    st["engine"]["fresh_minutes"] = cd.STALE_SNAPSHOT_MIN + 1
    assert [a["key"] for a in cd.live_actions(st)] == ["live_engine_stale"]
