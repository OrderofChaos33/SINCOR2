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
