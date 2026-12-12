"""Sales tax helper: configured rate, cent rounding, labels, checkout note."""
from __future__ import annotations

import pytest

from sincor2 import sales_tax


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("SINCOR_TAX_RATE", raising=False)
    monkeypatch.delenv("SINCOR_TAX_LABEL", raising=False)


def test_disabled_by_default():
    assert sales_tax.rate() == 0
    assert sales_tax.enabled() is False
    assert sales_tax.tax_cents(49700) == 0
    assert sales_tax.note() == ""


def test_seven_percent_on_the_pack_prices(monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_RATE", "0.07")
    assert sales_tax.enabled() is True
    assert sales_tax.tax_cents(49700) == 3479  # WebBuilder $497.00 -> $34.79
    assert sales_tax.tax_cents(99700) == 6979  # Professional $997.00 -> $69.79
    assert sales_tax.tax_cents(29700) == 2079  # Starter $297.00 -> $20.79


def test_rounding_is_half_up_to_the_cent(monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_RATE", "0.07")
    assert sales_tax.tax_cents(1) == 0      # $0.01 * 7% = $0.0007
    assert sales_tax.tax_cents(8) == 1      # $0.08 * 7% = $0.0056
    assert sales_tax.tax_cents(0) == 0
    assert sales_tax.tax_cents(-100) == 0


def test_invalid_rate_falls_back_to_zero(monkeypatch):
    for bad in ("nope", "-0.1", "1.5", ""):
        monkeypatch.setenv("SINCOR_TAX_RATE", bad)
        assert sales_tax.rate() == 0, bad
        assert sales_tax.enabled() is False


def test_labels_and_note(monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_RATE", "0.07")
    assert sales_tax.label() == "Iowa sales tax"
    assert sales_tax.percent_label() == "7%"
    note = sales_tax.note()
    assert "Iowa sales tax" in note
    assert "local option rate" in note
    assert "exemption certificate" in note

    monkeypatch.setenv("SINCOR_TAX_LABEL", "Iowa state and local tax")
    assert "Iowa state and local tax" in sales_tax.note()


def test_fractional_rate_label(monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_RATE", "0.0725")
    assert sales_tax.percent_label() == "7.25%"
