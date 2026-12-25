"""Lead capture: filters, scoring, enrichment parsing."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from sincor2 import lead_capture as lc  # noqa: E402


def test_valid_candidate_rejects_junk():
    for bad in ("noreply@x.com", "privacy@firm.com", "abuse@isp.net", "a@example.com",
                "x@blockchainiq.co", "a@b.png", "..a@x.io", "", "no-at-sign"):
        assert not lc.valid_candidate(bad), bad
    assert lc.valid_candidate("hello@dallasmedspa.com")


def test_pick_best_prefers_corporate_and_sales():
    assert lc.pick_best(["john@gmail.com", "info@clinic.com", "legal@clinic.com"]) == "info@clinic.com"
    assert lc.pick_best(["john@gmail.com"]) == "john@gmail.com"
    assert lc.pick_best(["noreply@x.com"]) is None


def test_emails_from_html_decodes_obfuscation():
    html = '<a href="mailto:sales&#64;acme-spa.com">Email</a> contact@acme-spa.com %40 ignored'
    got = lc.emails_from_html(html)
    assert "sales@acme-spa.com" in got


def test_detect_payment_stack():
    html = '<script src="https://js.stripe.com/v3"></script><a href="https://www.paypal.com/pay">Pay</a>'
    assert lc.detect_payment_stack(html) == ["Stripe", "PayPal"]


def test_score_rewards_payment_stack_and_corporate_inbox():
    low = lc.score_lead(email="joe@gmail.com")
    high = lc.score_lead(email="info@dallasmedspa.com", title="Dallas Med Spa | Botox",
                         payments=["stripe", "square"], website=True, contact_page=True,
                         vertical="medspa")
    assert high > low and high >= 80


def test_hook_mentions_payment_stack():
    h = lc.hook_for(title="Lumen Spa", payments=["Square"], vertical="medspa", website=True)
    assert "Square" in h and "\u2014" not in h


def test_title_and_desc():
    html = "<html><head><title> Lumen Spa &amp; Aesthetics </title>" \
           '<meta name="description" content="Book now in Plano."></head></html>'
    assert lc.page_title(html) == "Lumen Spa & Aesthetics"
    assert lc.page_desc(html) == "Book now in Plano."


def test_enrich_url_parses_contact_page(monkeypatch):
    class R:
        def __init__(self, url, status, text):
            self.url, self.status_code, self.text = url, status, text
            self.headers = {"content-type": "text/html"}

    pages = {
        "https://lumen.example.net": "<title>Lumen Spa</title><img src='https://www.paypalobjects.com/x.svg'>",
        "https://lumen.example.net/contact": "mailto:hello@lumen-spa.com",
    }

    class C:
        def get(self, url, **k):
            if url in pages:
                return R(url, 200, pages[url])
            return R(url, 404, "")

    en = lc.enrich_url(C(), "https://lumen.example.net")
    assert en["ok"] and en["contact_page"]
    assert en["emails"] == ["hello@lumen-spa.com"]
    assert "PayPal" in en["payments"]


def test_suppress_ok_biq_and_plain_emails():
    # Regression 2026-12-25: any((bool)) raised "'bool' object is not iterable",
    # which blocked every lead insert (10 HN leads captured, 0 stored).
    sup = lc._Suppress.__new__(lc._Suppress)
    sup.blocked, sup.approved = {"opt@out.co"}, set()
    assert sup.ok("info@dallasmedspa.com") is True
    assert sup.ok("opt@out.co") is False
    assert sup.ok("jeremy@blockchainiq.co") is False
    assert sup.ok("x@biq.co") is False


def test_fetch_osm_keeps_website_only_and_dedupes(monkeypatch):
    class R:
        status_code = 200
        text = '{"elements": []}'

        def json(self):
            return {"elements": [
                {"tags": {"name": "Lumen Spa", "website": "https://www.lumenspa.com"}},
                {"tags": {"name": "Lumen dup", "website": "https://lumenspa.com/x"}},
                {"tags": {"name": "Empty"}},
                {"tags": {"name": "Bright Dental", "contact:email": "info@brightdental.com"}},
            ]}

    class C:
        def post(self, url, **k):
            return R()

    got = lc.fetch_osm(C(), "medspa", "Dallas, TX", (32.62, -96.99, 33.02, -96.55))
    assert [g["org"] for g in got] == ["Lumen Spa", "Bright Dental"]
    assert got[0]["email"] is None and got[1]["email"] == "info@brightdental.com"


def test_osm_verticals_match_websites_too():
    for v in lc.OSM_VERTICALS.values():
        assert '["website"](bbox)' in v


def test_junk_inbox_locals_rejected():
    for bad in ("press@chain.link", "dpo@iomed.health", "billing@x.io", "newsletter@x.io"):
        assert not lc.valid_candidate(bad), bad


def test_hn_seed_skipped_without_icp_signal(monkeypatch):
    pages = {"https://smoothies.example.net": "<title>Organic Smoothies</title>hello@organic-smoothies.com",
             "https://payflow.example.net": "<title>PayFlow payments for SaaS</title>hello@payflow.com"}
    monkeypatch.setattr(lc, "enrich_url", lambda client, url: {
        "emails": lc.emails_from_html(pages.get(url, "")),
        "title": lc.page_title(pages.get(url, "")), "desc": "", "payments": [], "ok": url in pages,
        "contact_page": False})
    seeds = [{"source": "hn", "source_url": "https://smoothies.example.net", "org": "S", "vertical": "tech-hiring"},
             {"source": "hn", "source_url": "https://payflow.example.net", "org": "P", "vertical": "tech-hiring"}]
    got = lc.capture_from_urls(None, seeds)
    assert [g["email"] for g in got] == ["hello@payflow.com"]


def test_capture_cycle_rotates_cities_across_runs(monkeypatch):
    calls, stored = [], []

    class C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **k):
            raise RuntimeError("offline")

    monkeypatch.setattr(lc.httpx, "Client", lambda **k: C())
    monkeypatch.setattr(lc, "fetch_hn_posts", lambda client: [])
    monkeypatch.setattr(lc, "fetch_osm", lambda c, v, city, bb, limit=60: calls.append(f"{v}@{city}") or [])
    monkeypatch.setattr(lc, "store_leads", lambda leads: stored.append(len(leads)) or {"inserted": 0})

    from sincor2 import outreach_metrics as om

    seen = {"v": 2}
    monkeypatch.setattr(om, "_query_rows", lambda sql, params=(): [(seen["v"],)])
    monkeypatch.setattr(om, "record", lambda *a, **k: seen.update(v=k.get("meta", {}).get("next_rotate", 0)) or True)
    lc.capture_cycle()
    assert calls[0] == "medspa@Austin, TX" and len(calls) == 6  # combos[2..]
