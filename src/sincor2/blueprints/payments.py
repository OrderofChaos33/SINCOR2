from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from sincor2.error_handling import ApiError
from sincor2.validation_models import PaymentCreateRequest, validate_request

payments_bp = Blueprint("payments", __name__, url_prefix="/api/payment")


@payments_bp.post("/stripe/create-checkout")
def stripe_checkout():
    payload = request.get_json(silent=True) or {}
    validated, error = validate_request(PaymentCreateRequest, payload)
    if error:
        raise ApiError("invalid_payment_request", error, status=400)

    stripe_processor = current_app.extensions.get("stripe_checkout")
    if not stripe_processor:
        raise ApiError("stripe_unavailable", "Stripe is not configured", status=503)

    result = stripe_processor.create_checkout_session(
        product_name=validated["description"],
        price_cents=int(round(validated["amount"] * 100)),
        customer_email=validated.get("customer_email"),
        is_subscription=False,
    )
    if not result.get("success"):
        raise ApiError("stripe_error", result.get("error", "Failed to create checkout"), status=502)
    return jsonify(result), 201
