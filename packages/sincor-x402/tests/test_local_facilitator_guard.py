"""Base44 fix #10 — LocalFacilitator must never reach a serving path.

LocalFacilitator performs structural checks only: it does NOT verify
EIP-712 signatures or touch a chain. VerifiedEndpoint defaults to it
when no facilitator is passed, so construction now raises unless the
operator explicitly opts in with SINCOR_X402_LOCAL_FACILITATOR_DEV=1.
"""

import pytest

from sincor_x402 import LocalFacilitator, VerifiedEndpoint
from sincor_x402.facilitator import local_facilitator_dev_enabled

from x402pkg_helpers import good_work


def test_construction_refused_without_dev_flag(monkeypatch):
    monkeypatch.delenv("SINCOR_X402_LOCAL_FACILITATOR_DEV", raising=False)
    assert local_facilitator_dev_enabled() is False
    with pytest.raises(RuntimeError, match="REFERENCE"):
        LocalFacilitator()


def test_flag_must_be_exactly_1(monkeypatch):
    monkeypatch.setenv("SINCOR_X402_LOCAL_FACILITATOR_DEV", "true")
    with pytest.raises(RuntimeError):
        LocalFacilitator()


def test_construction_allowed_with_dev_flag(monkeypatch):
    monkeypatch.setenv("SINCOR_X402_LOCAL_FACILITATOR_DEV", "1")
    fac = LocalFacilitator()
    assert fac.calls == 0


def test_endpoint_default_facilitator_fails_closed(monkeypatch, requirement,
                                                   spec):
    """VerifiedEndpoint with no facilitator argument must not silently
    mount the reference facilitator on a serving path."""
    monkeypatch.delenv("SINCOR_X402_LOCAL_FACILITATOR_DEV", raising=False)
    with pytest.raises(RuntimeError, match="REFERENCE"):
        VerifiedEndpoint(good_work, requirement=requirement, spec=spec)


def test_endpoint_default_facilitator_ok_in_dev(monkeypatch, requirement,
                                                spec):
    monkeypatch.setenv("SINCOR_X402_LOCAL_FACILITATOR_DEV", "1")
    endpoint = VerifiedEndpoint(good_work, requirement=requirement, spec=spec)
    assert isinstance(endpoint.facilitator, LocalFacilitator)
