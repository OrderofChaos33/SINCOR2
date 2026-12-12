#!/usr/bin/env python3
"""Record a PayPal NCP payment in the immutable order/tax ledger.

PayPal NCP payment links (the VENOM Pilot and Flagship links, and the
store buttons) do not pass through /checkout, so they never reach the
automatic ledger. Run this after each NCP payment lands so the sale,
the tax treatment, and the ledger stay complete.

Examples:
    python scripts/record_ncp_sale.py --resource rail-pack-venom_pilot \
        --order-id NCP-2026-001 --email buyer@example.com \
        --transaction-id 8AB12345CD678901E

    python scripts/record_ncp_sale.py --resource rail-pack-webbuilder_site \
        --order-id NCP-2026-002 --email buyer@example.com \
        --profile-id bp_abc123 --dry-run

Tax: when --profile-id is supplied, tax is computed by billing_tax with the
SKU's taxability (services 0%, SaaS/digital at the Iowa ZIP rate). Without a
profile, tax is recorded as 0 and the script warns — use that only when the
buyer is outside Iowa or the SKU is a service.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sincor2 import billing_tax  # noqa: E402
from sincor2.paypal_checkout import resolve_resource  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--resource", required=True, help="rail-pack-<sku> or rail-sub-<plan>")
    parser.add_argument("--order-id", required=True, help="ledger order id, e.g. NCP-2026-001")
    parser.add_argument("--email", default=None, help="buyer email")
    parser.add_argument("--transaction-id", default=None, help="PayPal capture/transaction id")
    parser.add_argument("--amount-cents", type=int, default=None, help="override for a custom quote")
    parser.add_argument("--profile-id", default=None, help="billing profile for tax calculation")
    parser.add_argument("--dry-run", action="store_true", help="print without writing")
    args = parser.parse_args()

    resource = resolve_resource(args.resource)
    if not resource:
        print(f"ERROR: unknown resource {args.resource!r}", file=sys.stderr)
        return 2

    subtotal = int(args.amount_cents if args.amount_cents is not None else resource["amount_cents"])
    sku = resource.get("sku")
    if args.profile_id:
        totals = billing_tax.calculate_totals(args.profile_id, subtotal, sku=sku)
        tax_cents = int(totals["tax_cents"])
        jurisdiction = totals["jurisdiction"]
        exemption_id = totals.get("exemption_id")
    else:
        tax_cents = 0
        jurisdiction = "IA_UNVERIFIED" if args.amount_cents is None else "MANUAL"
        exemption_id = None
        print(
            "WARNING: no --profile-id; recording tax=0. Services may be 0%, but "
            "SaaS/digital sales to Iowa buyers need a tax calculation.",
            file=sys.stderr,
        )

    total = subtotal + tax_cents
    print(f"resource : {args.resource} ({resource['name']})")
    print(f"sku      : {sku}  taxability: {billing_tax.taxability_for(sku)}")
    print(f"subtotal : ${subtotal/100:,.2f}")
    print(f"tax      : ${tax_cents/100:,.2f}  ({jurisdiction})")
    print(f"total    : ${total/100:,.2f}")

    if args.dry_run:
        print("DRY RUN — nothing written.")
        return 0

    written = billing_tax.record_order(
        order_id=args.order_id,
        payment_rail="paypal",
        subtotal_cents=subtotal,
        tax_cents=tax_cents,
        total_cents=total,
        tax_jurisdiction=jurisdiction,
        external_transaction_id=args.transaction_id,
        email=args.email,
        applied_exemption_id=exemption_id,
    )
    if written:
        print(f"RECORDED {args.order_id} in the ledger.")
        return 0
    print(f"ALREADY RECORDED {args.order_id}; ledger is append-only, nothing changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
