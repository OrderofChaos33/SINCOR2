"""SINCOR storefront: the full sellable catalog on getsincor.com.

The sellable catalog is the SKU catalog in sincor2.store_catalog
(founder directive 2026-11-29: every sellable SKU gets its own fully
spec'd page with a working checkout) — security reviews, protocol
services, the DeFi suite engagements, intelligence and fleet
subscriptions — sold direct, no third-party storefront taking a cut.

Product copy is reused from the priced SKU catalog and the
SKU -> PayPal path map; nothing here invents claims those materials
do not make.

Eliminated 2026-12-27 (founder order): the three packaged template
products formerly defined here (the $79 / $49 / $27 downloads added
by PR #764) are removed from the catalog altogether — no records, no
checkout options, no download route. PRODUCTS is retained as an
empty tuple only so the module's public shape is unchanged.

Money path posture:
  * Checkout options are config-gated per option on env vars
    (SINCOR_STORE_PAYPAL_*). A PayPal option resolves to its recorded
    payment link / plan URL by default; setting its env var overrides
    it. An option with no recorded link and no env override renders
    an honest disabled "Opening soon" state — never a dead link.
  * The six over-$100K engagements never route through PayPal: their
    checkout option is "Request invoice" (contract-first, milestone
    invoicing, ACH/wire).
  * A product with "listed": False stays in the catalog data (its
    recorded payment links keep working for offers already made
    privately) but is never rendered: LISTED_PRODUCTS is the only
    sequence the storefront pages may show. The $3,500 public-listing
    floor (founder directive 2026-12-03) unlists everything priced
    under it. A checkout option flagged
    "listed": False (the P53 Indie BITE and ANTIVENOM tiers) likewise
    stays resolvable here but is filtered out of every rendered view
    by the store blueprint. PARAHELION (founder directive 2026-12-03)
    is the flagship security offering: its price is internal-only
    (price_hidden) and its single checkout option is kind "ask" — an
    "Ask now" meeting request, never a payment link.
  * No current catalog product carries a deliverable file (the only
    products that did were eliminated 2026-12-27). The token-gated
    download route remains as generic machinery: were a product
    record to carry a "deliverable" filename, the file itself would
    live outside the repo in the private directory named by
    SINCOR_STORE_DELIVERY_DIR and be served only by that route.
  * Downloads require a token: HMAC-signed, bound to one product,
    expiring. Tokens are minted by the admin-gated route in
    blueprints/store.py (post-payment issuance step).

Token format:  v1.<b64url(payload-json)>.<b64url(hmac-sha256)>
Payload: {"p": <product slug>, "exp": <epoch seconds>, "n": <nonce>}
The signing secret is SINCOR_STORE_TOKEN_SECRET when set, else the
app's Flask SECRET_KEY (passed in by the blueprint via current_app).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import quote

from sincor2.store_catalog import BADGES, INVOICE_EMAIL, SKU_PRODUCTS

__all__ = [
    "BADGES",
    "PRODUCTS",
    "SKU_PRODUCTS",
    "ALL_PRODUCTS",
    "LISTED_PRODUCTS",
    "get_product",
    "payment_link",
    "checkout_options",
    "delivery_dir",
    "mint_download_token",
    "verify_download_token",
    "TOKEN_TTL_DEFAULT_SECONDS",
]

TOKEN_TTL_DEFAULT_SECONDS = 72 * 3600  # 3 days to download after purchase

PRODUCTS: tuple[dict, ...] = ()
# The packaged template products that used to sit here were eliminated
# by founder order on 2026-12-27 — see the module docstring. The name
# stays exported (empty) so importers and the ALL_PRODUCTS shape are
# unchanged; the catalog is SKU_PRODUCTS alone.

ALL_PRODUCTS: tuple[dict, ...] = PRODUCTS + SKU_PRODUCTS

# The public catalog: everything except products flagged unlisted.
# Unlisted records (everything priced under the $3,500 floor) remain
# in ALL_PRODUCTS so their recorded payment links stay resolvable for
# private offers.
LISTED_PRODUCTS: tuple[dict, ...] = tuple(
    p for p in ALL_PRODUCTS if p.get("listed", True)
)

_PRODUCTS_BY_SLUG = {p["slug"]: p for p in ALL_PRODUCTS}


def get_product(slug: str) -> dict | None:
    return _PRODUCTS_BY_SLUG.get(slug)


def _raw_checkout_options(product: dict) -> tuple[dict, ...]:
    """The product's checkout options in raw (unresolved) form.

    SKU products carry an explicit "checkout" tuple. A record without
    one falls back to its per-product "paypal_env" var as its single
    option (no current catalog record uses this legacy path).
    """
    options = product.get("checkout")
    if options:
        return tuple(options)
    env = product.get("paypal_env")
    if env:
        return ({"kind": "paypal", "env": env, "url": "", "label": "Buy now", "detail": ""},)
    return ()


def _request_path(intent: str, slug: str) -> str:
    """The form-backed request link for contract-first SKUs.

    A mailto link dies on devices with no configured mail app; the contact
    form stores the lead and alerts the owner either way.
    """
    return f"/contact?intent={intent}&product={quote(slug)}"


def checkout_options(product: dict) -> list[dict]:
    """Resolve a product's checkout options to renderable dicts.

    PayPal option: the env var (SINCOR_STORE_PAYPAL_*) overrides the
    recorded link; empty when neither exists (the "Opening soon" gate).
    Invoice option: a form request at /contact?intent=invoice (primary) with
    the seller's mailto kept as a secondary "prefer email" link. These SKUs
    never route through a payment link.
    Ask option: a form meeting request at /contact?intent=meeting (primary),
    same mailto fallback. It never carries a price or a payment link.
    An option's "listed": False flag is carried through untouched:
    resolution is not rendering, and unlisted options must stay
    resolvable for private offers (the store blueprint filters them
    out of its views).
    """
    resolved: list[dict] = []
    for raw in _raw_checkout_options(product):
        opt = dict(raw)
        if opt["kind"] == "ask":
            subject = quote("Parahelion — meeting request")
            opt["mailto_url"] = f"mailto:{INVOICE_EMAIL}?subject={subject}"
            opt["url"] = _request_path("meeting", product["slug"])
            opt["enabled"] = True
        elif opt["kind"] == "invoice":
            subject = quote(f"Invoice request — {product.get('sku', '')} {product['name']}")
            opt["mailto_url"] = f"mailto:{INVOICE_EMAIL}?subject={subject}"
            opt["url"] = _request_path("invoice", product["slug"])
            opt["enabled"] = True
        else:
            override = (os.environ.get(opt.get("env") or "") or "").strip() if opt.get("env") else ""
            opt["url"] = override or (opt.get("url") or "").strip()
            opt["enabled"] = bool(opt["url"])
        resolved.append(opt)
    return resolved


def payment_link(product: dict) -> str:
    """The product's primary PayPal payment link, '' when unconfigured."""
    for opt in checkout_options(product):
        if opt["kind"] == "paypal":
            return opt["url"]
    return ""


def delivery_dir() -> str:
    return (os.environ.get("SINCOR_STORE_DELIVERY_DIR") or "").strip()


# ---------------- download tokens ----------------


def _secret_bytes(secret: str | None) -> bytes:
    env_secret = (os.environ.get("SINCOR_STORE_TOKEN_SECRET") or "").strip()
    chosen = env_secret or (secret or "")
    return chosen.encode("utf-8")


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def mint_download_token(
    slug: str,
    *,
    secret: str | None = None,
    ttl_seconds: int = TOKEN_TTL_DEFAULT_SECONDS,
) -> str:
    """Mint an unguessable, single-product, expiring download token."""
    payload = {
        "p": slug,
        "exp": int(time.time()) + int(ttl_seconds),
        "n": secrets.token_hex(12),
    }
    payload_b64 = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"v1.{payload_b64}".encode("ascii")
    sig = hmac.new(_secret_bytes(secret), signing_input, hashlib.sha256).digest()
    return f"v1.{payload_b64}.{_b64encode(sig)}"


def verify_download_token(token: str, slug: str, *, secret: str | None = None) -> bool:
    """True only for an untampered, unexpired token minted for `slug`.

    Accepted limitation (Loop round 1/2, 2026-12-11): tokens are
    stateless HMAC payloads (slug + expiry + nonce) and are NOT bound
    to order state, so a token already emailed to a buyer keeps
    working until its expiry even if the payment is later refunded
    and the order revoked. Binding tokens to order state is a
    separate design decision, not yet taken.
    """
    if not token or not isinstance(token, str):
        return False
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    _, payload_b64, sig_b64 = parts
    signing_input = f"v1.{payload_b64}".encode("ascii")
    expected = hmac.new(_secret_bytes(secret), signing_input, hashlib.sha256).digest()
    try:
        provided = _b64decode(sig_b64)
    except Exception:
        return False
    if not hmac.compare_digest(expected, provided):
        return False
    try:
        payload = json.loads(_b64decode(payload_b64).decode("utf-8"))
    except Exception:
        return False
    if payload.get("p") != slug:
        return False
    try:
        exp = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return False
    return exp > int(time.time())
