"""PayPal Orders v2 checkout — the PayPal rail beside x402.

PayPal is a redirect flow: the server creates an order, the buyer approves it
on paypal.com, and PayPal returns the buyer to /payment/paypal/return where
the server captures the payment. The price always comes from the server-side
tables; a client-supplied amount is never trusted.

Configuration (Railway):
  PAYPAL_REST_API_ID       PayPal REST app client ID
  PAYPAL_REST_API_SECRET   PayPal REST app secret
  PAYPAL_ENV               "live" or "sandbox" (default: live)
  PAYPAL_SANDBOX           "true" forces sandbox when PAYPAL_ENV is unset

Defaulting to live is deliberate: PayPal REST credentials are
environment-specific, so a sandbox client id against the live API fails
loudly at token time instead of quietly sending buyers to a sandbox page
where no real payment can be made.

When the credentials are absent the rail reports itself unconfigured and the
buy page hides the PayPal option, so a dead button never reaches a buyer.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from sincor2.data_paths import data_dir
from sincor2.plan_gate import PLAN_DISPLAY_NAMES, PLAN_PRICE_CENTS

logger = logging.getLogger("sincor.paypal")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS paypal_orders (
    order_id      TEXT PRIMARY KEY,
    resource_id   TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    tax_cents     INTEGER NOT NULL DEFAULT 0,
    billing_profile_id TEXT,
    tax_jurisdiction   TEXT,
    exemption_id       TEXT,
    status        TEXT NOT NULL,
    capture_id    TEXT,
    payer_email   TEXT,
    captured_cents INTEGER,
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
)
"""


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def is_configured() -> bool:
    """True only when both PayPal REST credentials are present."""
    return bool(_env("PAYPAL_REST_API_ID") and _env("PAYPAL_REST_API_SECRET"))


def resolve_resource(resource_id: str) -> Optional[dict[str, Any]]:
    """Map a /rail/pay resource id to a server-side price.

    Packs and digital downloads come from the same PACK_SKUS table the x402
    rail uses, so the two rails can never drift. Plans come from plan_gate.
    """
    rid = (resource_id or "").strip()

    if rid.startswith("rail-sub-"):
        plan = rid[len("rail-sub-"):]
        if plan not in PLAN_PRICE_CENTS:
            return None
        return {
            "resource_id": rid,
            "kind": "subscription",
            "sku": plan,
            "name": f"{PLAN_DISPLAY_NAMES[plan]} — 30 days",
            "amount_cents": int(PLAN_PRICE_CENTS[plan]),
        }

    # Imported lazily: rail_routes pulls the full rail stack at import.
    from sincor2.rail_routes import PACK_SKUS

    if rid.startswith("rail-pack-"):
        sku = rid[len("rail-pack-"):]
    elif rid in PACK_SKUS:
        # Bare pack ids are accepted and normalized to the canonical
        # "rail-pack-" id. A link built from the SKU alone must never 404
        # on a prefix the caller did not know about.
        sku = rid
    else:
        return None

    pack = PACK_SKUS.get(sku)
    if not pack:
        return None
    return {
        "resource_id": f"rail-pack-{sku}",
        "kind": "pack",
        "sku": sku,
        "name": str(pack["name"]),
        "amount_cents": int(pack["price_cents"]),
    }

    return None


def parse_capture(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract the capture facts we verify before marking an order paid."""
    status = str(payload.get("status") or "")
    captures: list[dict[str, Any]] = []
    for unit in payload.get("purchase_units") or []:
        payments = unit.get("payments") or {}
        captures.extend(payments.get("captures") or [])

    captured_cents = 0
    capture_id = None
    capture_status = ""
    for capture in captures:
        if str(capture.get("status") or "") in ("COMPLETED", "PENDING"):
            try:
                captured_cents += int(round(float(capture["amount"]["value"]) * 100))
            except (KeyError, TypeError, ValueError):
                continue
            capture_id = capture.get("id") or capture_id
            capture_status = str(capture.get("status") or "")

    payer = payload.get("payer") or {}
    return {
        "ok": status == "COMPLETED" and bool(captures),
        "status": status,
        "capture_status": capture_status,
        "amount_cents": captured_cents,
        "capture_id": capture_id,
        "payer_email": payer.get("email_address"),
        "raw": payload,
    }


class PayPalClient:
    """Minimal synchronous Orders v2 client (create, capture, get)."""

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        base_url: Optional[str] = None,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.client_id = client_id or _env("PAYPAL_REST_API_ID")
        self.client_secret = client_secret or _env("PAYPAL_REST_API_SECRET")

        env = _env("PAYPAL_ENV").lower()
        if base_url:
            self.base_url = base_url.rstrip("/")
        elif env == "sandbox" or (not env and _env("PAYPAL_SANDBOX").lower() == "true"):
            self.base_url = "https://api.sandbox.paypal.com"
        else:
            self.base_url = "https://api.paypal.com"

        logger.info("PayPal Orders v2 client targeting %s", self.base_url)
        self._http = httpx.Client(timeout=30.0, transport=transport)
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self.last_error = ""

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._access_token()}",
        }

    def _access_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token

        response = self._http.post(
            f"{self.base_url}/v1/oauth2/token",
            data={"grant_type": "client_credentials"},
            auth=(self.client_id, self.client_secret),
            headers={"Accept": "application/json"},
        )
        if response.status_code != 200:
            self.last_error = f"token {response.status_code}: {response.text[:200]}"
            raise RuntimeError(self.last_error)

        payload = response.json()
        self._token = payload["access_token"]
        self._token_expires_at = time.time() + int(payload.get("expires_in", 3600))
        return self._token

    def create_order(
        self,
        *,
        amount_cents: int,
        tax_cents: int = 0,
        description: str,
        reference_id: str,
        return_url: str,
        cancel_url: str,
    ) -> dict[str, Any]:
        total_cents = int(amount_cents) + int(tax_cents)
        amount_obj: dict[str, Any] = {
            "currency_code": "USD",
            "value": f"{total_cents / 100:.2f}",
        }
        if tax_cents:
            amount_obj["breakdown"] = {
                "item_total": {
                    "currency_code": "USD",
                    "value": f"{int(amount_cents) / 100:.2f}",
                },
                "tax_total": {
                    "currency_code": "USD",
                    "value": f"{int(tax_cents) / 100:.2f}",
                },
            }
        body = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "reference_id": reference_id[:127],
                    "description": description[:127],
                    "amount": amount_obj,
                }
            ],
            "application_context": {
                "brand_name": "SINCOR",
                "user_action": "PAY_NOW",
                "return_url": return_url,
                "cancel_url": cancel_url,
            },
        }
        response = self._http.post(
            f"{self.base_url}/v2/checkout/orders",
            json=body,
            headers=self._headers(),
        )
        if response.status_code not in (200, 201):
            self.last_error = f"create {response.status_code}: {response.text[:300]}"
            raise RuntimeError(self.last_error)

        payload = response.json()
        approve_url = next(
            (
                link.get("href")
                for link in payload.get("links") or []
                if link.get("rel") in ("approve", "payer-action")
            ),
            None,
        )
        return {
            "id": payload.get("id"),
            "status": payload.get("status"),
            "approve_url": approve_url,
        }

    def capture_order(self, order_id: str) -> dict[str, Any]:
        response = self._http.post(
            f"{self.base_url}/v2/checkout/orders/{order_id}/capture",
            json={},
            headers=self._headers(),
        )
        if response.status_code not in (200, 201):
            return {
                "ok": False,
                "status": f"http_{response.status_code}",
                "amount_cents": 0,
                "capture_id": None,
                "payer_email": None,
                "error": response.text[:300],
            }
        return parse_capture(response.json())

    def get_order(self, order_id: str) -> dict[str, Any]:
        response = self._http.get(
            f"{self.base_url}/v2/checkout/orders/{order_id}",
            headers=self._headers(),
        )
        if response.status_code != 200:
            return {"ok": False, "status": f"http_{response.status_code}"}
        return response.json()

    def create_payout(self, *, receiver_email: str, amount_cents: int,
                      sender_item_id: str, note: str = "") -> dict[str, Any]:
        """PayPal Payouts: send one partner share to a partner's PayPal.

        This is PayPal's recommended mechanism for paying third parties
        out of the merchant's own balance (the partner never touches
        buyer funds). ``sender_item_id`` is the idempotency key: our
        payout ids are unique per sale, so a payout cannot be sent
        twice for the same sale. Requires the Payouts permission on the
        merchant account; callers gate on it (see partner_program).
        """
        body = {
            "sender_batch_header": {
                "sender_batch_id": sender_item_id,
                "email_subject": "Your SINCOR partner share",
            },
            "items": [{
                "recipient_type": "EMAIL",
                "receiver": receiver_email,
                "amount": {
                    "value": f"{int(amount_cents) / 100:.2f}",
                    "currency": "USD",
                },
                "sender_item_id": sender_item_id,
                "note": note or "SINCOR partner share",
            }],
        }
        response = self._http.post(
            f"{self.base_url}/v1/payments/payouts",
            json=body,
            headers=self._headers(),
        )
        if response.status_code not in (200, 201):
            self.last_error = (
                f"payout {response.status_code}: {response.text[:300]}")
            raise RuntimeError(self.last_error)
        payload = response.json()
        batch_header = payload.get("batch_header") or {}
        return {
            "batch_id": batch_header.get("payout_batch_id", ""),
            "batch_status": batch_header.get("batch_status", ""),
            "raw": payload,
        }

    def get_payout_batch(self, batch_id: str) -> dict[str, Any]:
        response = self._http.get(
            f"{self.base_url}/v1/payments/payouts/{batch_id}",
            headers=self._headers(),
        )
        if response.status_code != 200:
            return {"ok": False, "status": f"http_{response.status_code}"}
        return response.json()


class PayPalOrderStore:
    """Durable order records so a capture is verified and applied exactly once."""

    def __init__(self, path: Optional[str | Path] = None) -> None:
        self.path = Path(path) if path else data_dir() / "paypal_orders.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(_SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(paypal_orders)")}
            if "tax_cents" not in columns:
                conn.execute(
                    "ALTER TABLE paypal_orders ADD COLUMN tax_cents INTEGER NOT NULL DEFAULT 0"
                )
            for column in ("billing_profile_id", "tax_jurisdiction", "exemption_id"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE paypal_orders ADD COLUMN {column} TEXT")
            if "partner_code" not in columns:
                # Partner referral attribution (Dec 27, 2026): the code
                # the buyer entered at checkout, bound to this order so
                # the partner split can run at capture.
                conn.execute(
                    "ALTER TABLE paypal_orders"
                    " ADD COLUMN partner_code TEXT NOT NULL DEFAULT ''")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def create(
        self,
        order_id: str,
        resource_id: str,
        amount_cents: int,
        tax_cents: int = 0,
        billing_profile_id: Optional[str] = None,
        tax_jurisdiction: Optional[str] = None,
        exemption_id: Optional[str] = None,
        partner_code: str = "",
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO paypal_orders "
                "(order_id, resource_id, amount_cents, tax_cents, billing_profile_id, "
                "tax_jurisdiction, exemption_id, partner_code, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'created', ?, ?)",
                (
                    order_id,
                    resource_id,
                    int(amount_cents),
                    int(tax_cents),
                    billing_profile_id,
                    tax_jurisdiction,
                    exemption_id,
                    (partner_code or "").strip().upper(),
                    now,
                    now,
                ),
            )

    def partner_code_for(self, order_id: str) -> str:
        """The referral code bound to an order ('' when none)."""
        row = self.get(order_id)
        return ((row or {}).get("partner_code") or "")

    def get(self, order_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM paypal_orders WHERE order_id = ?", (order_id,)
            ).fetchone()
        return dict(row) if row else None

    def mark_captured(
        self,
        order_id: str,
        *,
        capture_id: Optional[str],
        payer_email: Optional[str],
        captured_cents: int,
    ) -> bool:
        """Mark paid. Returns True only for the transition that applied it."""
        now = time.time()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE paypal_orders SET status='captured', capture_id=?, payer_email=?, "
                "captured_cents=?, updated_at=? WHERE order_id=? AND status!='captured'",
                (capture_id, payer_email, int(captured_cents), now, order_id),
            )
            return cursor.rowcount == 1

    def mark_failed(self, order_id: str, status: str, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE paypal_orders SET status=?, error=?, updated_at=? "
                "WHERE order_id=? AND status!='captured'",
                (status[:40], error[:500], time.time(), order_id),
            )
