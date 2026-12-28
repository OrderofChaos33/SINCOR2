"""Regression tests for the partner program's DEFAULT OFAC screener.

The partner-split build (PR #903) wired ``partner_program._default_screener``
to import ``screen_legal_name`` / ``screen_wallet_address`` from
``sincor2.sanctions_screen`` — a module that does not define them (they
live in ``sincor2.defi.ofac_sdn``) — and to map the return value as if it
were the string "clear"/"flagged", when the oracle actually returns a
PluginResult. Every real partner OFAC check therefore errored to
"unknown" (recorded as pending, fail-closed but never able to pass or
flag). The injected fake screeners in test_partner_split.py could not
see this. These tests exercise the real default screener against the
real vendored SDN snapshot.
"""

import time

import sincor2.defi.ofac_sdn as ofac_sdn
from sincor2.partner_program import _default_screener, _ofac_result_to_screen

# A long-standing SDN entity and an SDN-listed ETH address, both present
# in the vendored snapshot (verified against the 12/18/2026 publication).
SDN_NAME = "AEROCARIBBEAN AIRLINES"
SDN_WALLET = "0x252a8bd2319d8a555b872990601221b3a2053bce"
CLEAN_WALLET = "0x0000000000000000000000000000000000000001"


def _fresh_oracle(monkeypatch):
    """Build the real oracle but pin its freshness clock to now, so the
    test verdicts reflect list content, not the snapshot's age on the
    day the suite happens to run (a stale list must STALE, by design)."""
    oracle = ofac_sdn.build_ofac_oracle()
    oracle.aml.list_updated_at = time.time()
    monkeypatch.setattr(ofac_sdn, "build_ofac_oracle", lambda: oracle)
    return oracle


def test_default_screener_clears_clean_name_and_wallet(monkeypatch):
    _fresh_oracle(monkeypatch)
    out = _default_screener("John Smith", CLEAN_WALLET)
    assert out["name"] == "clear"
    assert out["wallet"] == "clear"


def test_default_screener_flags_sdn_name(monkeypatch):
    _fresh_oracle(monkeypatch)
    out = _default_screener(SDN_NAME, "")
    assert out["name"] == "flagged"


def test_default_screener_flags_sdn_wallet(monkeypatch):
    _fresh_oracle(monkeypatch)
    out = _default_screener("John Smith", SDN_WALLET)
    assert out["wallet"] == "flagged"


def test_result_mapping_is_fail_closed():
    class FakeResult:
        def __init__(self, verdict):
            self.verdict = verdict

    from sincor2.defi.compliance_automation import Verdict

    assert _ofac_result_to_screen(FakeResult(Verdict.PASS)) == "clear"
    assert _ofac_result_to_screen(FakeResult(Verdict.FAIL)) == "flagged"
    assert _ofac_result_to_screen(FakeResult(Verdict.STALE)) == "unknown"
    assert _ofac_result_to_screen(FakeResult(Verdict.REFER)) == "unknown"
    assert _ofac_result_to_screen(object()) == "unknown"
    assert _ofac_result_to_screen(None) == "unknown"
