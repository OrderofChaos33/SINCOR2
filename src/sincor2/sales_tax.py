"""Sales tax for checkout — one configured rate, no hardcoded percentages.

Iowa treats SINCOR as an in-state seller: the $100,000 remote-seller threshold
does not apply, so tax applies from the first taxable sale. Iowa taxes
software as a service and specified digital products, but a commercial
enterprise can claim an exemption under Iowa Code section 423.3(104) with a
valid certificate. That makes the checkout rule simple:

- Taxable buyers pay the configured rate, shown as its own line before pay.
- Exempt business buyers pay no tax once their certificate is on file.

Configuration (Railway):
  SINCOR_TAX_RATE    decimal rate, e.g. "0.07" for 7% (default "0")
  SINCOR_TAX_LABEL   human label, e.g. "Iowa sales tax"

The rate is a stopgap until a tax engine (Stripe Tax, TaxJar, Avalara) is
connected: it applies one flat rate to every order. Set it to the combined
state and local rate for the business location, and revisit before selling
into states where SINCOR crosses economic nexus.
"""
from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

DEFAULT_LABEL = "Iowa sales tax"


def rate() -> Decimal:
    """Configured rate as a Decimal between 0 and 1; invalid values mean 0."""
    raw = (os.environ.get("SINCOR_TAX_RATE") or "0").strip() or "0"
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return Decimal("0")
    if value < 0 or value > 1:
        return Decimal("0")
    return value


def enabled() -> bool:
    return rate() > 0


def label() -> str:
    return (os.environ.get("SINCOR_TAX_LABEL") or DEFAULT_LABEL).strip() or DEFAULT_LABEL


def percent_label() -> str:
    """'7%' for 0.07; trims trailing zeros for rates like 0.0725."""
    pct = (rate() * 100).normalize()
    text = format(pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def tax_cents(amount_cents: int) -> int:
    """Tax on an integer-cent amount, rounded half-up to the cent."""
    if amount_cents <= 0:
        return 0
    return int((Decimal(int(amount_cents)) * rate()).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def note() -> str:
    """Checkout copy, empty when tax is disabled."""
    if not enabled():
        return ""
    return (
        f"{label()} (6% state plus the local option rate for your ZIP) is added to taxable orders at checkout. "
        "Business buyers with a valid exemption certificate pay no tax."
    )
