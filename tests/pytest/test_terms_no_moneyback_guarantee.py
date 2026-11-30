"""Terms refund regression tests (compliance HIGH-2, founder decision 2026-11-07).

The 30-day money-back guarantee was STRUCK per the founder's 2026-11-07
decision (site-liabilities directive 2026-11-03: money-back guarantees
are removed outright). These tests pin that removal permanently.

The refund section itself was rewritten on 2026-11-30 under the
founder's Terms & Privacy rewrite brief (effective November 29, 2026):
the old §6 structure (Renewals / One-Time Reports / How to Request a
Refund, "Subscription payments are non-refundable.") is superseded by
the brief's storefront policy — undelivered products refundable on a
request within 14 days, delivered digital products refundable at
SINCOR's reasonable discretion. The legitimate refund mechanics
(how-to-request, processing window, on-chain refund mechanics) are
kept and pinned below.
"""
from __future__ import annotations

import os
import re

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def read(rel):
    with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def refund_section(terms):
    """Return the §8 Refunds section of the rewritten Terms."""
    start = terms.index("<h2>8. Refunds</h2>")
    end = terms.index("<h2>9.", start)
    return terms[start:end]


class TestNoMoneyBackGuarantee:
    def test_moneyback_guarantee_absent(self):
        terms = read("templates/terms.html")
        assert "Money-Back Guarantee" not in terms
        assert "money-back guarantee" not in terms.lower()

    def test_guarantee_sentence_absent(self):
        terms = read("templates/terms.html")
        assert "not satisfied with SINCOR within the first 30 days" not in terms
        assert "This guarantee applies once per customer" not in terms

    def test_renewals_no_longer_references_guarantee_period(self):
        terms = read("templates/terms.html")
        assert "After the initial 30-day period" not in terms


class TestStorefrontRefundPolicy:
    """The 2026-11-30 rewrite's refund policy (founder's brief)."""

    def test_undelivered_products_refundable_within_14_days(self):
        section = refund_section(read("templates/terms.html"))
        assert "Undelivered products" in section
        assert "within 14 days of purchase" in section
        assert "court@getsincor.com" in section

    def test_delivered_products_discretionary(self):
        section = refund_section(read("templates/terms.html"))
        assert "Delivered digital products are refundable at SINCOR's reasonable discretion." in section

    def test_no_blanket_guarantee_language(self):
        # The discretionary policy must not harden into a guarantee:
        # no unconditional refund promise for delivered products.
        section = refund_section(read("templates/terms.html"))
        assert "entitled to a full refund" not in section

    def test_legitimate_refund_mechanics_kept(self):
        terms = read("templates/terms.html")
        # How-to-request + processing window stay.
        assert "We process eligible refunds within 5" in terms
        # On-chain refund mechanics stay.
        assert "On-chain payments are refunded on-chain to the wallet that paid" in terms
