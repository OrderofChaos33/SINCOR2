"""PayPal checkout routes — start, capture, cancel, status.

The x402 rail lives at /rail/pay/<resource_id>; this blueprint is the PayPal
counterpart at /paypal/buy/<resource_id>. Both resolve the same resource ids
and the same server-side prices.
"""
from __future__ import annotations

import json
import logging
import os

from flask import Blueprint, abort, jsonify, redirect, render_template, request, session

from sincor2 import billing_tax
from sincor2 import paypal_checkout as pp

logger = logging.getLogger("sincor.paypal.routes")

paypal_buy_bp = Blueprint("paypal_buy", __name__)


def _client() -> pp.PayPalClient:
    return pp.PayPalClient()


def _store() -> pp.PayPalOrderStore:
    return pp.PayPalOrderStore()


def _root() -> str:
    return request.url_root.rstrip("/")


def _safe_paypal_reason(exc: Exception) -> str:
    """Extract only PayPal's error name/debug id — never tokens or headers."""
    text = str(exc)
    name = ""
    debug_id = ""
    detail = ""
    start = text.find("{")
    if start != -1:
        try:
            payload = json.loads(text[start:])
        except ValueError:
            payload = {}
        name = str(payload.get("name") or "")
        debug_id = str(payload.get("debug_id") or "")
        detail = str(payload.get("message") or "")
    if not detail:
        detail = text
    for secret_name in ("PAYPAL_REST_API_ID", "PAYPAL_REST_API_SECRET"):
        secret = (os.environ.get(secret_name) or "").strip()
        if secret:
            detail = detail.replace(secret, "[redacted]")
    detail = " ".join(detail.split())[:160]
    mode = "sandbox" if "sandbox" in _client().base_url else "live"
    parts = [
        p
        for p in (
            name,
            f"mode={mode}",
            f"debug_id={debug_id}" if debug_id else "",
            f"detail: {detail}" if detail else "",
        )
        if p
    ]
    return ", ".join(parts) or "unrecognized PayPal response"


@paypal_buy_bp.get("/paypal/buy/<resource_id>")
def start(resource_id: str):
    resource = pp.resolve_resource(resource_id)
    if not resource:
        abort(404)

    if not pp.is_configured():
        return (
            render_template(
                "paypal_result.html",
                ok=False,
                title="PayPal is not configured yet",
                message=(
                    "This payment option needs PAYPAL_REST_API_ID and "
                    "PAYPAL_REST_API_SECRET in the server environment. "
                    "The USDC option on the buy page works today."
                ),
            ),
            503,
        )

    profile_id = session.get("billing_profile_id")
    if not profile_id or not billing_tax.get_profile(profile_id):
        session.pop("billing_profile_id", None)
        return redirect(f"/checkout/{resource_id}", code=303)

    try:
        totals = billing_tax.calculate_totals(profile_id, resource["amount_cents"], sku=resource.get("sku"))
        tax_cents = totals["tax_cents"]
        order = _client().create_order(
            amount_cents=resource["amount_cents"],
            tax_cents=tax_cents,
            description=resource["name"],
            reference_id=resource["resource_id"],
            return_url=f"{_root()}/payment/paypal/return",
            cancel_url=f"{_root()}/payment/paypal/cancel",
        )
    except Exception as exc:
        reason = _safe_paypal_reason(exc)
        logger.exception("PayPal order creation failed for %s (%s)", resource["resource_id"], reason)
        return (
            render_template(
                "paypal_result.html",
                ok=False,
                title="PayPal could not start the checkout",
                message=(
                    f"Nothing was charged. PayPal said: {reason}. "
                    "Send this line to support if it keeps happening."
                ),
            ),
            502,
        )

    if not order.get("id") or not order.get("approve_url"):
        logger.error("PayPal returned no approval link: %s", order)
        return (
            render_template(
                "paypal_result.html",
                ok=False,
                title="PayPal could not start the checkout",
                message="Nothing was charged. Try again, or use the USDC option on the buy page.",
            ),
            502,
        )

    _store().create(
        order["id"],
        resource["resource_id"],
        resource["amount_cents"],
        tax_cents=tax_cents,
        billing_profile_id=profile_id,
        tax_jurisdiction=totals["jurisdiction"],
        exemption_id=totals["exemption_id"],
        partner_code=(session.pop("partner_code", "") or ""),
    )
    logger.info(
        "PayPal order %s created for %s ($%.2f + $%.2f tax)",
        order["id"],
        resource["resource_id"],
        resource["amount_cents"] / 100,
        tax_cents / 100,
    )
    return redirect(order["approve_url"], code=302)


@paypal_buy_bp.get("/payment/paypal/return")
def capture():
    order_id = (request.args.get("token") or "").strip()
    if not order_id:
        return redirect("/buy?paypal=missing", code=302)

    store = _store()
    row = store.get(order_id)
    if not row:
        return (
            render_template(
                "paypal_result.html",
                ok=False,
                title="Order not found",
                message="We could not find that order. If you were charged, email court@getsincor.com with your PayPal receipt.",
            ),
            404,
        )

    if row["status"] == "captured":
        return redirect("/payment/success?provider=paypal", code=302)

    result = _client().capture_order(order_id)
    if not result.get("ok"):
        store.mark_failed(order_id, str(result.get("status") or "failed"), str(result.get("error") or ""))
        return (
            render_template(
                "paypal_result.html",
                ok=False,
                title="PayPal did not complete the payment",
                message="Nothing was charged. You can try again from the buy page.",
            ),
            402,
        )

    expected = int(row["amount_cents"]) + int(row.get("tax_cents") or 0)
    captured = int(result.get("amount_cents") or 0)
    if captured < expected:
        store.mark_failed(order_id, "amount_mismatch", f"expected {expected}, captured {captured}")
        logger.error("PayPal amount mismatch on %s: expected %s, captured %s", order_id, expected, captured)
        return (
            render_template(
                "paypal_result.html",
                ok=False,
                title="Payment amount did not match",
                message="Your payment was received but the amount did not match the order. Email court@getsincor.com and we will resolve it.",
            ),
            402,
        )

    applied = store.mark_captured(
        order_id,
        capture_id=result.get("capture_id"),
        payer_email=result.get("payer_email"),
        captured_cents=captured,
    )
    if applied:
        try:
            profile = billing_tax.get_profile(row.get("billing_profile_id") or "")
            billing_tax.record_order(
                order_id=order_id,
                payment_rail="paypal",
                external_transaction_id=result.get("capture_id"),
                subtotal_cents=int(row["amount_cents"]),
                tax_cents=int(row.get("tax_cents") or 0),
                total_cents=expected,
                tax_jurisdiction=row.get("tax_jurisdiction") or "IA",
                email=(result.get("payer_email") or (profile or {}).get("email")),
                applied_exemption_id=row.get("exemption_id"),
            )
        except Exception:
            logger.exception("Tax ledger write failed for PayPal order %s", order_id)
        _notify(row, result)
        # Partner referral split (Dec 27, 2026): compute the partner
        # share for this settled sale and dispatch/queue its payout.
        # This hook never blocks or breaks a capture — any failure is
        # recorded inside the partner ledger instead.
        try:
            from sincor2 import partner_program

            partner_program.on_sale_settled(
                rail="paypal",
                sale_ref=order_id,
                gross_cents=int(row["amount_cents"]),
                partner_code=(row.get("partner_code") or ""),
                buyer_email=result.get("payer_email") or "",
                rail_ref=result.get("capture_id") or "",
            )
        except Exception:
            logger.exception(
                "Partner split hook failed for PayPal order %s", order_id)
        logger.info("PayPal order %s captured ($%.2f)", order_id, captured / 100)

    return redirect("/payment/success?provider=paypal", code=302)


@paypal_buy_bp.get("/payment/paypal/cancel")
def cancel():
    return redirect("/buy?paypal=canceled", code=302)


@paypal_buy_bp.get("/api/payment/paypal/status/<order_id>")
def status(order_id: str):
    row = _store().get(order_id)
    if not row:
        abort(404)
    return jsonify(
        {
            "order_id": row["order_id"],
            "resource_id": row["resource_id"],
            "amount_cents": row["amount_cents"],
            "tax_cents": row["tax_cents"],
            "total_cents": int(row["amount_cents"]) + int(row["tax_cents"]),
            "status": row["status"],
            "capture_id": row["capture_id"],
            "payer_email": row["payer_email"],
        }
    )


def _notify(row: dict, result: dict) -> None:
    """Tell the owner and the buyer. A mail failure never blocks a capture."""
    tax_cents = int(row.get("tax_cents") or 0)
    amount = f"${(int(row['amount_cents']) + tax_cents) / 100:,.2f}"
    try:
        from sincor2.email_sender import EmailSender

        sender = EmailSender()
        ops_email = os.environ.get("SINCOR_OPS_EMAIL", "court@getsincor.com")
        buyer = result.get("payer_email") or "unknown"

        sender.send_email(
            ops_email,
            "SINCOR",
            f"PayPal paid: {amount} — {row['resource_id']}",
            (
                "<p>A PayPal payment settled.</p><ul>"
                f"<li>Order: {row['order_id']}</li>"
                f"<li>Item: {row['resource_id']}</li>"
                f"<li>Amount: {amount} (tax ${tax_cents / 100:,.2f})</li>"
                f"<li>Buyer: {buyer}</li>"
                f"<li>Capture: {result.get('capture_id')}</li>"
                "</ul><p>Fulfill from the admin intakes page.</p>"
            ),
            f"PayPal paid {amount} for {row['resource_id']}. Buyer: {buyer}. Order: {row['order_id']}.",
        )

        if result.get("payer_email"):
            sender.send_email(
                result["payer_email"],
                "",
                "Your SINCOR order is confirmed",
                (
                    f"<p>Thank you — your payment of {amount} is confirmed.</p>"
                    "<p>We will send your intake link within one business day.</p>"
                    f"<p>Order reference: {row['order_id']}</p>"
                ),
                f"Thank you — your payment of {amount} is confirmed. Order reference: {row['order_id']}.",
            )
    except Exception:
        logger.exception("PayPal notification failed for %s", row.get("order_id"))
