"""Storefront blueprint: /store, /store/<slug>, token-gated downloads.

  GET  /store                    -> store index (full catalog, grouped)
  GET  /store/<slug>             -> product page (fully spec'd, checkout)
  GET  /store/download/<slug>    -> deliverable file, valid token required
  POST /store/admin/token        -> mint a download token (X-Admin-Key)

Presentation + delivery only: no payment processing happens here. Buy
buttons link out to the product's configured checkout options — a
PayPal payment link / plan subscribe URL (env-overridable per option,
SINCOR_STORE_PAYPAL_*), or a "Request invoice" mailto for the six
over-$100K engagements that never route through PayPal. An option with
no configured link renders an honest disabled "Opening soon" state.
Deliverables live outside the repo in SINCOR_STORE_DELIVERY_DIR and
are served only against an untampered, unexpired, single-product
token (see sincor2.storefront). No current catalog product carries a
deliverable — SKU products are services/engagements — so the download
route 404s for every slug; it remains as generic machinery should a
future product record gain a "deliverable" entry.
"""
from __future__ import annotations

import re
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_file

from sincor2 import storefront
from sincor2.admin_api_key import (
    admin_key_rate_limit_response,
    check_admin_header_key,
    record_failed_admin_key_attempt,
)

store_bp = Blueprint("store", __name__)

# Index section order; categories not listed sort after, alphabetically.
CATEGORY_ORDER = (
    "Security reviews",
    "Marketplace & protocol",
    "DeFi suite engagements",
    "Intelligence & fleets",
)


def _view(product: dict) -> dict:
    # Options flagged "listed": False (the P53 Indie BITE and ANTIVENOM
    # Roving tiers, under the $3,500 public-listing floor) stay recorded
    # and resolvable through storefront.checkout_options — private
    # offers already made keep working links — but never render here.
    options = [
        o for o in storefront.checkout_options(product) if o.get("listed", True)
    ]
    paypal_urls = [o["url"] for o in options if o["kind"] == "paypal" and o["enabled"]]
    view = dict(product)
    view["options"] = options
    view["buy_link"] = paypal_urls[0] if paypal_urls else ""
    view["buy_enabled"] = any(o["enabled"] for o in options)
    view["hide_price"] = bool(product.get("price_hidden"))
    if "price_display" not in view:
        view["price_display"] = f"${view['price_usd']}"
        view["price_qualifier"] = "USD · one-time"
    # Numeric price for the Product JSON-LD, derived from the price
    # string the page itself prints ("$12,500", "$112,000/yr"). Only a
    # plain dollar figure qualifies; anything else (including every
    # price-hidden product) gets no Offer price at all.
    view["schema_price"] = None
    if not view["hide_price"]:
        _price_match = re.fullmatch(
            r"\$([\d,]+)(?:/yr)?", view.get("price_display") or ""
        )
        if _price_match:
            view["schema_price"] = int(_price_match.group(1).replace(",", ""))
    view["badges_resolved"] = [
        {"key": key, **storefront.BADGES[key]}
        for key in view.get("badges", ())
        if key in storefront.BADGES
    ]
    view["next_products"] = [
        {
            "slug": nxt["slug"],
            "name": nxt["name"],
            "tagline": nxt["tagline"],
            "price_line": (
                "Ask now"
                if nxt.get("price_hidden")
                else "From " + (nxt.get("price_display") or f"${nxt['price_usd']}")
            ),
        }
        for nxt in (storefront.get_product(s) for s in view.get("next_steps", ()))
        if nxt is not None and nxt.get("listed", True)
    ]
    return view


@store_bp.get("/store")
def store_index():
    views = [_view(p) for p in storefront.LISTED_PRODUCTS]
    by_category: dict[str, list[dict]] = {}
    for view in views:
        by_category.setdefault(view.get("category", "More"), []).append(view)
    ordered = [c for c in CATEGORY_ORDER if c in by_category]
    ordered += sorted(c for c in by_category if c not in CATEGORY_ORDER)
    groups = [{"category": c, "products": by_category[c]} for c in ordered]
    return render_template(
        "store_index.html", groups=groups, products=views,
        x402_resources=_x402_store_resources())


def _x402_store_resources() -> list[dict]:
    """The pay-per-call x402 APIs for the store's agent section.

    Read from the trust API's own discovery document (whose prices
    come from config/x402_pricing.yaml), so the store can never
    quote a price the endpoint would not charge. Fail-soft: any
    error yields an empty section, never a broken store page.
    """
    try:
        from sincor2.x402_trust_api import DEFAULT_PAY_TO, discovery_document
        doc = discovery_document(DEFAULT_PAY_TO)
        return [
            {
                "id": r["id"],
                "method": r["method"],
                "path": r["path"],
                "description": r["description"],
                "price_usdc": r["price_usdc"],
            }
            for r in doc.get("resources", [])
        ]
    except Exception:
        return []


@store_bp.get("/store/<slug>")
def store_product(slug: str):
    product = storefront.get_product(slug)
    if product is None or not product.get("listed", True):
        abort(404)
    return render_template("store_product.html", product=_view(product))


@store_bp.get("/store/download/<slug>")
def store_download(slug: str):
    product = storefront.get_product(slug)
    if product is None or not product.get("deliverable"):
        abort(404)
    token = request.args.get("token", "")
    secret = current_app.config.get("SECRET_KEY", "")
    if not storefront.verify_download_token(token, slug, secret=secret):
        abort(403)
    base = storefront.delivery_dir()
    if not base:
        abort(404)
    path = (Path(base) / product["deliverable"]).resolve()
    if path.parent != Path(base).resolve() or not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=product["deliverable"])


@store_bp.post("/store/admin/token")
def store_admin_token():
    if not check_admin_header_key(request.headers.get("X-Admin-Key", "")):
        if record_failed_admin_key_attempt(request.remote_addr or ""):
            return admin_key_rate_limit_response()
        return jsonify({"error": "admin key required"}), 403
    data = request.get_json(silent=True) or {}
    slug = (data.get("product") or "").strip()
    product = storefront.get_product(slug)
    if product is None:
        return jsonify({"error": "unknown product"}), 400
    ttl = data.get("ttl_seconds")
    try:
        ttl_seconds = int(ttl) if ttl is not None else storefront.TOKEN_TTL_DEFAULT_SECONDS
    except (TypeError, ValueError):
        return jsonify({"error": "ttl_seconds must be an integer"}), 400
    token = storefront.mint_download_token(
        slug, secret=current_app.config.get("SECRET_KEY", ""), ttl_seconds=ttl_seconds
    )
    return jsonify(
        {
            "product": slug,
            "token": token,
            "download_path": f"/store/download/{slug}?token={token}",
            "ttl_seconds": ttl_seconds,
        }
    )
