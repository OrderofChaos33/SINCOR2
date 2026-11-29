"""SINCOR storefront: packaged digital products sold on getsincor.com.

Three products, sold direct — no third-party storefront taking a cut:

  * AI Governance Template Suite  ($79) -> AI-Governance-Template-Suite.zip
  * Compliance Roadmap            ($49) -> Small-Company-Compliance-Roadmap.pdf
  * Growth Forecast Template      ($27) -> 90-Day-Growth-Forecast-Template.pdf

Product copy is reused from the packaged deliverables themselves
(their README / guide / template documents); nothing here invents
claims the packages do not make.

Money path posture:
  * Buy buttons are config-gated on per-product PayPal payment links
    held in env vars (SINCOR_STORE_PAYPAL_*). While a link is unset the
    product renders an honest disabled "Opening soon" state.
  * Deliverables are NEVER in the repo. They are served only by the
    download route from the private directory named by
    SINCOR_STORE_DELIVERY_DIR, which the founder populates on the
    server at activation.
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

TOKEN_TTL_DEFAULT_SECONDS = 72 * 3600  # 3 days to download after purchase

PRODUCTS: tuple[dict, ...] = (
    {
        "slug": "ai-governance-template-suite",
        "name": "AI Governance Template Suite",
        "tagline": "The working AI governance document set from a live AI-operations business — templated for yours.",
        "price_usd": 79,
        "format": "ZIP + PDF · template edition, 11 documents",
        "deliverable": "AI-Governance-Template-Suite.zip",
        "paypal_env": "SINCOR_STORE_PAYPAL_AI_GOVERNANCE_SUITE",
        "blurb": (
            "The template edition of a working internal AI governance suite: the same "
            "document set used to run a real AI-operations business day to day, with "
            "company specifics replaced by placeholders like [Your Company] and "
            "[Accountable Executive]. Adopt it in an afternoon: replace the "
            "placeholders, set your review dates, and have your accountable "
            "executive sign the policy."
        ),
        "includes": (
            "AI Guardrail Policy — the controlling policy: core rules, prohibited uses, use-tiering, data rules, vendor review (aligned with NIST AI RMF 1.0 and ISO/IEC 42001 expectations)",
            "AI Tool Register — approved / denied / retired tools with owner, data-class maximum, and reassessment dates, plus a worked sample entry",
            "AI Risk Assessment — tier-by-tier (internal, client-facing, consequential) with controls and residual-risk ratings",
            "AI System Impact Assessment — the Tier 3 worksheet and approval gate",
            "Accountability Roles — named accountable humans and escalation paths; accountability is never delegated to AI",
            "AI Incident Register + Incident Report Form — log format and the form your team files the moment something goes wrong",
            "Vendor Due-Diligence Checklist — the 12-point review to complete before any AI tool is approved",
            "Verification Log — the record of human verification for client-facing AI outputs",
        ),
        "note": (
            "Templates and working documents — not legal advice and not a "
            "certification. Adopting them does not by itself make a company "
            "certified or compliant; that takes implementation, evidence, and, "
            "where required, an accredited audit."
        ),
    },
    {
        "slug": "compliance-roadmap",
        "name": "Compliance Roadmap",
        "tagline": "SOC 2 · ISO/IEC 27001 · ISO/IEC 42001 · CSA STAR — sequenced cheapest-first, with researched 2026 pricing.",
        "price_usd": 49,
        "format": "PDF guide",
        "deliverable": "Small-Company-Compliance-Roadmap.pdf",
        "paypal_env": "SINCOR_STORE_PAYPAL_COMPLIANCE_ROADMAP",
        "blurb": (
            "Enterprise buyers don't ask for \"compliance\" — they ask for specific "
            "artifacts in a predictable order. This roadmap sequences them in four "
            "layers, cheapest and fastest first, so you stop paying for a full audit "
            "before the cheaper trust signals would have unblocked the deal in "
            "front of you. Compiled from live vendor and issuer research conducted "
            "in November 2026."
        ),
        "includes": (
            "Layer 0 — Business identity & registrations: DUNS, SAM.gov, BBB and D&B profiles (days, mostly free)",
            "Layer 1 — Self-assessments & trust signals: CSA STAR Level 1 (CAIQ), cyber liability & Tech E&O insurance benchmarks ($1,200–$2,400/yr for $1M), your own AI governance documents",
            "Layer 2 — Audited certifications: SOC 2 Type I/II, ISO/IEC 27001, ISO/IEC 42001, CSA STAR Level 2 — plus the platform decision with researched entry pricing (Secureframe, Sprinto, Vanta, Drata) and separate auditor budgeting",
            "Layer 3 — Executive certifications: AIGP, CISSP, CSSLP, CCSP, CCISO (plus CCSK and AAISM) with gates, exam fees, and the earn order that compounds",
            "The 90-day starter plan — what to file, submit, and schedule in days 1–7, 8–30, 31–60, and 61–90",
        ),
        "note": (
            "Prices are November 2026 researched market benchmarks, not quotes; "
            "vendors reprice and auditors vary. A planning document from a company "
            "executing this exact sequence itself — not legal, tax, or audit advice."
        ),
    },
    {
        "slug": "growth-forecast-template",
        "name": "Growth Forecast Template",
        "tagline": "A structured 90-day forecasting workbook: five models, one board-ready summary.",
        "price_usd": 27,
        "format": "PDF template workbook",
        "deliverable": "90-Day-Growth-Forecast-Template.pdf",
        "paypal_env": "SINCOR_STORE_PAYPAL_GROWTH_FORECAST",
        "blurb": (
            "Enter your last 12 months of numbers and build a 90-day forecast in "
            "about an hour: input your historical data (~30 minutes), review the "
            "trend and growth-rate projections (~15 minutes), then adjust the "
            "assumptions until the scenarios are yours (~20 minutes). Output is a "
            "pre-formatted executive summary that presents the forecast the way "
            "investors and boards expect."
        ),
        "includes": (
            "Executive Summary Template — your 90-day forecast in board-ready format",
            "Revenue Forecasting Model — historical analysis, seasonality adjustments, growth rates, confidence intervals",
            "Customer Growth Model — acquisition projections, churn predictions, LTV forecasts, cohort analysis",
            "Unit Economics Model — CAC trends, payback period, gross margin evolution, operating leverage",
            "Market Sizing Model — TAM / SAM / SOM, penetration projections, competitive dynamics, share targets",
            "Scenario Planning Model — best case (+30%), base case, worst case (−20%), and sensitivity analysis",
        ),
        "note": "Questions about the template: support@getsincor.com.",
    },
)

_PRODUCTS_BY_SLUG = {p["slug"]: p for p in PRODUCTS}


def get_product(slug: str) -> dict | None:
    return _PRODUCTS_BY_SLUG.get(slug)


def payment_link(product: dict) -> str:
    """The product's PayPal payment link from env config, '' when unset."""
    return (os.environ.get(product["paypal_env"]) or "").strip()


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
    """True only for an untampered, unexpired token minted for `slug`."""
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
