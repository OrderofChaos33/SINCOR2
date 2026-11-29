"""Storefront blueprint: /store, /store/<slug>, token-gated downloads.

  GET  /store                    -> store index (all products + prices)
  GET  /store/<slug>             -> product page (buy button config-gated)
  GET  /store/download/<slug>    -> deliverable file, valid token required
  POST /store/admin/token        -> mint a download token (X-Admin-Key)

Presentation + delivery only: no payment processing happens here. Buy
buttons link out to the per-product PayPal payment link when one is
configured (SINCOR_STORE_PAYPAL_* env) and otherwise render a disabled
"Opening soon" state. Deliverables live outside the repo in
SINCOR_STORE_DELIVERY_DIR and are served only against an untampered,
unexpired, single-product token (see sincor2.storefront).
"""
from __future__ import annotations

from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_file

from sincor2 import storefront
from sincor2.admin_api_key import (
    admin_key_rate_limit_response,
    check_admin_header_key,
    record_failed_admin_key_attempt,
)

store_bp = Blueprint("store", __name__)


def _view(product: dict) -> dict:
    link = storefront.payment_link(product)
    return {**product, "buy_link": link, "buy_enabled": bool(link)}


@store_bp.get("/store")
def store_index():
    return render_template("store_index.html", products=[_view(p) for p in storefront.PRODUCTS])


@store_bp.get("/store/<slug>")
def store_product(slug: str):
    product = storefront.get_product(slug)
    if product is None:
        abort(404)
    return render_template("store_product.html", product=_view(product))


@store_bp.get("/store/download/<slug>")
def store_download(slug: str):
    product = storefront.get_product(slug)
    if product is None:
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
