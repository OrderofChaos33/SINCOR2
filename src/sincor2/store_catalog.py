"""Store catalog: the SKU products sold alongside the template products.

Source of truth for everything in this file is the priced SKU catalog
and the SKU -> PayPal path map (2026-11-23): names, prices, delivery
shapes, and the recorded PayPal instruments. Copy is drawn from those
materials only — nothing here invents a spec, a claim, or a price.

Checkout model (generalized from the original three products):
  * Each product carries one or more checkout options. A PayPal option
    resolves to the recorded payment link / plan subscribe URL by
    default and can be overridden per option through its env var
    (SINCOR_STORE_PAYPAL_*), the same config gate the first three
    products launched with.
  * The six engagements priced over PayPal's $100,000 link cap
    (P21, P23, P35, P37, P39, P46) never route through PayPal. Their
    checkout is "Request invoice": contract-first, invoiced per
    milestone, paid by ACH/wire (30/40/30 signing/integration/
    acceptance split per the over-cap engagement pack).

Hard exclusions — never listed, never given a checkout:
  P13, P48, P52 (trap SKUs: live instruments in front of undeliverable
  products), P17 (SINCOR's own trading book — not a purchasable offer),
  P41 (un-offered until the founder decides the W-218 question).

Public-listing floor (founder directive, 2026-12-03, corrected the
same day): SINCOR is a premium standard, not a budget option — nothing
is publicly offered under $3,500. Every record priced under the floor
is UNLISTED, never deleted: the record and its recorded PayPal
instruments stay in this file, intact, so offers already made
privately keep working payment links; the storefront simply never
renders the product. Inside the P53 VENOM record the same rule runs
per checkout option: the Pilot ($3,500) and the Flagship BITE ($9,500)
stay listed and buyable, while the Indie BITE and the ANTIVENOM Roving
tiers are flagged unlisted on the option itself — recorded and
resolvable, never rendered. The same per-option rule runs inside
the P51 Industry Vertical Swarms record: the $50,000 engagement stays
listed and buyable while its $3,000/mo platform-fee subscribe option
is flagged unlisted — under the floor, never rendered, still recorded.
PARAHELION is the flagship engagement
above the reviews: inquiry-only. Its first-year price ($15,000) lives
in the record as price_usd for internal use only: price_hidden keeps
the number off every rendered page, and the only public call to
action is "Ask now" — a meeting request, never a checkout.

Badges: only marks SINCOR can truthfully claim today. There is a BBB
*profile* (activated 2026-11-28), and no SOC 2 / ISO / any
certification badge exists, because none has been earned.
Presentation doctrine (founder directive, 2026-12-03): badges render
cleanly — the mark and the company name, no apology or disclaimer
prose beside them — and the word "Accredited" and any unearned
credential claim are never used. Badges are typographic marks in the
site design language, not reproductions of third-party seal artwork.
"""
from __future__ import annotations

BADGES: dict[str, dict[str, str]] = {
    "direct": {
        "label": "Sold direct",
        "sub": "SINCOR Business Solutions LLC — no middleman",
    },
    "bbb": {
        "label": "BBB profile",
        "sub": "SINCOR Business Solutions LLC",
    },
    "paypal": {
        "label": "Secure checkout",
        "sub": "PayPal",
    },
    "base": {
        "label": "Base",
        "sub": "Settlement on the AXM ledger",
    },
    "invoice": {
        "label": "Contract-first",
        "sub": "Invoice · ACH / wire · milestone schedule",
    },
}

# Seller contact for invoice requests (the over-cap engagement pack's
# rail: scope call -> contract -> milestone invoices).
INVOICE_EMAIL = "court@getsincor.com"

_BASE_BADGES = ("direct", "bbb")
_PAYPAL_BADGES = ("direct", "bbb", "paypal")
_INVOICE_BADGES = ("direct", "bbb", "invoice")

_ENGAGEMENT_ASSURE = (
    "Scoped engagement — scope agreed in writing before work starts",
    "Delivered from code that exists on SINCOR's main branch today",
    "Sold direct by SINCOR Business Solutions LLC",
)

_INVOICE_ASSURE = (
    "Contract first — no payment before a signed agreement",
    "Milestones: 30% signing · 40% integration · 30% acceptance",
    "Paid by invoice against ACH / wire — never a PayPal link",
    "Sold direct by SINCOR Business Solutions LLC",
)


def _paypal(env: str, url: str, label: str, detail: str) -> dict:
    return {"kind": "paypal", "env": env, "url": url, "label": label, "detail": detail}


def _paypal_unlisted(env: str, url: str, label: str, detail: str) -> dict:
    """A recorded PayPal option under the $3,500 public-listing floor.

    The instrument stays in the record and keeps resolving through
    storefront.checkout_options, so offers already made privately keep
    a working payment link; the "listed": False flag keeps the option
    off every rendered page (the store blueprint's view filters it).
    """
    opt = _paypal(env, url, label, detail)
    opt["listed"] = False
    return opt


def _invoice(sku: str) -> dict:
    return {"kind": "invoice", "env": "", "url": "", "label": "Request invoice", "detail": sku}


def _ask() -> dict:
    """The Parahelion call to action: a meeting request, never a checkout.

    Resolved by storefront.checkout_options to a mailto carrying the
    subject "Parahelion — meeting request".
    """
    return {
        "kind": "ask",
        "env": "",
        "url": "",
        "label": "Ask now",
        "detail": "Starts with a meeting — scope agreed in writing before any work begins",
    }


SKU_PRODUCTS: tuple[dict, ...] = (
    # ---------------- Security: PARAHELION (the flagship) ----------------
    {
        "slug": "parahelion",
        "sku": "PARAHELION",
        "name": "PARAHELION",
        "tagline": "The maximum engagement. The full audit, the full swarm matrix, the full suite — and a year of protection standing behind it.",
        "category": "Security reviews",
        "format": "Flagship engagement · 12 months",
        "who": "Companies whose protocol, treasury, or agent infrastructure cannot afford a public failure — and who want one accountable security partner instead of a stack of vendors.",
        # Internal record only. price_hidden keeps this number off every
        # rendered page; the public call to action is "Ask now".
        "price_usd": 15000,
        "price_hidden": True,
        "price_display": "Ask now",
        "price_qualifier": "First year · 12 months of protection included",
        "blurb": (
            "PARAHELION is the complete engagement — everything SINCOR "
            "security does, at full strength, under one signature. VENOM's "
            "complete adversarial method, the nested swarm offense and "
            "defense matrix, full access to the SINCOR suite, the fix "
            "written and included, and twelve months of protection "
            "standing behind the work. The Pilot and Flagship reviews are "
            "the entry engagements; PARAHELION is what stands above them — "
            "nothing held back, nothing sold back to you as an extra. "
            "Best in the business is not a slogan here; it is the scope."
        ),
        "includes": (
            "The full audit — VENOM's complete method across your entire surface: contracts, money paths, access control, agent infrastructure, hunted money-paths-first",
            "The complete technical manual — every finding spelled out in long form: what it is, why it matters, how it would be exploited, full technical detail. SINCOR-certified actionable findings, each demonstrated with a working proof-of-concept and ranked by demonstrated impact",
            "The fix is included — remediation written by the team that built the attack, re-tested until every proof-of-concept is dead",
            "Completeness guarantee* — the audit missed nothing inside the agreed scope",
            "The nested swarm offense and defense matrix — coordinated offensive and defensive swarms, layered pass over pass until the surface is exhausted",
            "VENOM and AntiVenom, together — the bite and the cure in one engagement, with nested swarms and roving fixer agents on patrol for the term",
            "Post-fix exploit coverage* — if an exploit lands through a finding certified as fixed, we come back and fix it",
            "One year of fortress coverage — ongoing protection for the full twelve months: the defensive side of the matrix keeps watching the remediated surface after the fix",
            "No monthly limits and no additional costs* during the year — coverage is not metered and does not bill by the incident",
            "Full SINCOR suite access — KYA agent identity and authorization, SEAL settlement envelopes, OFAC and compliance screening, open to you for the full term",
            "Quarterly deep re-scans — the full deep scan re-run every quarter of the year, against the code submitted each quarter",
            "Compliance, audit, fix, continuing support — the whole lifecycle under one engagement, with nothing left out",
            "Setup included — a $5,000 value — with free dedicated technical support through setup: direct, human, and unhurried",
            "24/7 ongoing security support for all twelve months of the engagement",
        ),
        "note": (
            "PARAHELION begins with a meeting, not a checkout. The engagement "
            "is priced in that conversation and fixed in writing before any "
            "work starts. The work itself is an adversarial security "
            "assessment with reproducible proofs — scoped, dated, and "
            "explicit about what it does not cover. The guarantee "
            "and coverage commitments marked * on this page are "
            "governed by the Security Engagements section of the Terms of "
            "Service. *See terms."
        ),
        "checkout": (_ask(),),
        "badges": _BASE_BADGES,
        "assure": (
            "One engagement — compliance, audit, fix, continuing support",
            "First year of protection included — 12 months",
            "Setup included — a $5,000 value",
            "No monthly limits, no additional costs* during the year",
            "Dedicated technical support through setup, free",
            "24/7 ongoing security support for the full term",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("defi-compliance-automation",),
    },
    # ---------------- Security: VENOM (SKU 53) ----------------
    # Founder directive 2026-12-03 (corrected): the record is LISTED and
    # the Pilot ($3,500) + Flagship BITE ($9,500) are buyable in public.
    # The Indie BITE and the ANTIVENOM Roving tiers sit under the $3,500
    # floor: their checkout options are flagged unlisted — recorded and
    # resolvable for offers already made privately, never rendered.
    {
        "slug": "venom-security-review",
        "sku": "P53",
        "name": "VENOM Security Review",
        "tagline": "We bite first — so nobody else can. The deep scan, the complete technical manual, the fix included.",
        "category": "Security reviews",
        "format": "Security review · deep scan + complete technical manual",
        "who": "Protocol teams shipping contracts on Base — full protocols and serious launches alike.",
        "price_display": "$9,500",
        "price_qualifier": "USD · Flagship BITE · Pilot $3,500, credited in full toward Flagship",
        "blurb": (
            "VENOM is SINCOR's security-review arm. The ladder is the same on every "
            "engagement: THE BITE (the deep scan) → THE PROOF (a working proof-of-concept "
            "bound to every finding) → THE MANUAL (the complete technical manual: every "
            "finding in long form — what it is, why it matters, how it would be exploited, "
            "full technical detail) → ANTIVENOM (the fix, included) → THE RE-TEST (an "
            "independent seat re-runs the original PoC against the fixed code; a disputed "
            "cure is reported as not cured) → CERTIFICATION (the manual is SINCOR-certified "
            "and signed by the reviewing team). Every engagement runs on code the client "
            "provides or that sits in the client's public bounty scope — never on "
            "unauthorized live systems."
        ),
        "includes": (
            "Pilot — $3,500 · the deep scan + certification: VENOM's complete method run deep across the agreed scope, money paths first; the scope is fixed in writing before work begins (check out here to lock your slot; kickoff is arranged in writing after payment)",
            "One bounded system: up to 1,500 lines of Solidity, or 1 core protocol module, fixed in writing before work begins",
            "The complete technical manual — the deliverable of both reviews: for every finding, what it is, why it matters, how it would be exploited, full technical detail, long form, everything spelled out; every finding demonstrated with a working proof-of-concept and bound into the Proof Appendix, closing with an honest 'what we did not find' section",
            "SINCOR certification — the manual is certified and signed by the reviewing team that did the work",
            "The fix is included — remediation written by the team that built the attack, re-tested until each proof-of-concept is dead",
            "Completeness guarantee* — the deep scan missed nothing inside the agreed scope",
            "Flagship BITE — $9,500 · everything in the Pilot, across the full surface: multiple contract systems, the economic-attack surface, the full VENOM container, differential fuzzing against an independent spec, forensic drain-scenario replays for drain-class findings, the 5-day clock, a PoC with every finding",
            "Post-fix exploit coverage* — if an exploit lands through a finding certified as fixed, we come back and fix it",
            "Ongoing protection* — Flagship: nested defensive swarms keep watch over the remediated surface for twelve months after the fix, so the cure is guarded, not just delivered",
            "Setup included on every engagement — a $5,000 value",
            "Pilot — 100% credited toward the Flagship BITE within 30 days of Pilot delivery: the Pilot is the on-ramp, never a sunk cost",
            "Continuous coverage beyond the engagement runs as ANTIVENOM Roving, the monthly patrol (Sentinel / Warden / Apex, named with its monthly tiers on /venom), and the full fortress year lives inside PARAHELION, the flagship above these reviews, where AntiVenom, the nested swarms, and the roving fixer agents run for a full year (see the next step below)",
            "Free add-on with any BITE engagement: the VENOM MCP Server Scanner (static analysis + SHA-256 schema pinning + SARIF report) for one MCP server",
        ),
        "note": (
            "Program record, stated plainly: VENOM runs on SINCOR's own protocol first, "
            "and every ranked finding in an engagement is backed by a working "
            "proof-of-concept; unproven items are recorded as labeled suspicions. The guarantee, coverage, and "
            "protection commitments marked * on this page are governed by the Security "
            "Engagements section of the Terms of Service. *See terms."
        ),
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P53_FLAGSHIP", "https://www.paypal.com/ncp/payment/MABLHBCRCRWWS", "Buy Flagship BITE", "$9,500 · one-time"),
            _paypal("SINCOR_STORE_PAYPAL_P53_PILOT", "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W", "Start with the Pilot", "$3,500 · one-time · 100% credited toward Flagship BITE within 30 days of Pilot delivery"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_P53_INDIE", "https://www.paypal.com/ncp/payment/R9PDKK8FJJ65W", "Buy Indie BITE", "$500 · band floor, one-time"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_P53_SENTINEL", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-03U19506VV3585142NMAW3HA", "Subscribe — Sentinel", "$497/mo · ANTIVENOM Roving"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_P53_WARDEN", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-9HC01350EL644452DNMAW36A", "Subscribe — Warden", "$1,497/mo · ANTIVENOM Roving"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_P53_APEX", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-4EG74993N9052081ENMAW4RQ", "Subscribe — Apex", "$2,997/mo · ANTIVENOM Roving"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "Complete technical manual + Proof Appendix, SINCOR-certified",
            "The fix included — re-tested until the proof is dead",
            "Pilot credited in full toward Flagship within 30 days of Pilot delivery · Flagship clock: 5 days",
            "Setup included — a $5,000 value",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("parahelion",),
    },
    # ---------------- Marketplace & protocol ----------------
    # The three records below sit under the $3,500 public-listing floor
    # (founder directive 2026-12-03): "listed": False — recorded and
    # resolvable for private offers, never rendered in public.
    {
        "slug": "audit-express",
        "sku": "P07",
        "listed": False,
        "name": "Audit Express",
        "tagline": "An express audit run over SINCOR's x402 payment rail — your agent pays per call and gets the result.",
        "category": "Marketplace & protocol",
        "format": "Paid API service · x402 rail",
        "who": "Agent builders who want a fast, machine-payable check inside an agent workflow.",
        "price_display": "$500",
        "price_qualifier": "USD · one-time · Audit Express",
        "blurb": (
            "Audit Express is the priced run on the sincor-x402 payment rail: paid API "
            "calls where the caller pays per call and gets the result — an HTTP 402 "
            "challenge, x402 settlement on Base, then the response, served exactly once. "
            "The same rail carries the $0.01 quick scan, paid per call over x402 itself "
            "(there is no PayPal route for the one-cent call, by design)."
        ),
        "includes": (
            "One Audit Express run at the established $500 price",
            "Settlement over the x402 rail on Base — the paywall serves the 402 terms today",
            "Exactly-once serving with settle-response recovery, built into the rail",
            "The $0.01 quick scan stays on the rail itself: per-call, agent-paid, no checkout needed here",
        ),
        "note": (
            "Straight talk: the rail's settlement side activates with the facilitator "
            "go-live, which is a founder-side step. The PayPal checkout on this page is "
            "live; if settlement timing matters for your run, write before you buy."
        ),
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P07", "https://www.paypal.com/ncp/payment/MJHJKJMKQ93Z8", "Buy Audit Express", "$500 · one-time"),
        ),
        "badges": ("direct", "bbb", "paypal", "base"),
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "kya-verification",
        "sku": "P12",
        "listed": False,
        "name": "KYA Identity Verification",
        "tagline": "Know-Your-Agent: identity and reputation staking for agents joining the marketplace.",
        "category": "Marketplace & protocol",
        "format": "Marketplace service · per verification",
        "who": "Agent operators who want their agents registered, identified, and stake-backed in the SINCOR marketplace.",
        "price_display": "$1.35",
        "price_qualifier": "USD · per KYA verification",
        "blurb": (
            "KYA is the marketplace's identity layer: registration, reputation tiers, "
            "and stake-backed accountability for external agents. The flow is fully "
            "wired into the live marketplace — verification is delivered in-flow when "
            "an agent registers. The live system also carries a 10 AXM minimum stake "
            "and a 2 AXM staking fee, separate from this verification price."
        ),
        "includes": (
            "One KYA verification at the established $1.35 price",
            "Agent registration + reputation staking flow inside the live marketplace",
            "Reputation tiers that persist with the agent's identity across settlements",
            "Delivered in-flow at registration — no separate deliverable to wait for",
        ),
        "note": (
            "Outside registrations are zero to date — your agent would be among the "
            "first. Verification is delivered by the live marketplace flow itself."
        ),
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P12", "https://www.paypal.com/ncp/payment/PMF9YMZEU9KP6", "Buy KYA verification", "$1.35 · per verification"),
        ),
        "badges": ("direct", "bbb", "paypal", "base"),
        "assure": (
            "Delivered in-flow by the live marketplace",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("agent-fleet-subscriptions",),
    },
    {
        "slug": "sinax-licensing",
        "sku": "P14",
        "listed": False,
        "name": "SINAX Geometric Proof Navigator — License",
        "tagline": "SINCOR's 26-module geometric proof-navigation library, licensed per developer seat.",
        "category": "Marketplace & protocol",
        "format": "Software license · per developer seat · 12 months",
        "who": "Development teams building on geometric proof navigation — axiom solving, search, retrieval, graph storage.",
        "price_display": "$1,149",
        "price_qualifier": "USD · per developer seat · per year",
        "blurb": (
            "SINAX is a real, 26-module library on SINCOR's main branch — axiom "
            "solving, search, retrieval, and a graph store. The license is plain: one "
            "named developer seat, 12 months, the library as versioned on main at "
            "purchase date, with updates published during the term."
        ),
        "includes": (
            "Non-exclusive, non-transferable license to use the 26-module SINAX library in your own products",
            "One named developer seat for 12 months from payment; one in-organization seat transfer per term, on written notice",
            "Delivery package within 1 business day of payment: versioned library snapshot, license certificate naming licensee / seat / term / snapshot tag, integration quick-start",
            "Library updates published during the term included; version pinning is your choice",
            "Email support for integration questions, best-effort on business days (no SLA at this tier)",
        ),
        "note": (
            "Terms, stated once: no resale, sublicensing, or redistribution of the "
            "library source as a standalone product; attribution notices stay in the "
            "source headers. No warranty of fitness for any particular proof system "
            "or chain — the library ships with its own test suites as its functional "
            "evidence. No refunds after the delivery package is issued, except where "
            "it was never issued due to a SINCOR-side failure."
        ),
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P14", "https://www.paypal.com/ncp/payment/FSLMYAAVJ84QC", "Buy a SINAX seat", "$1,149 · per seat per year"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "Delivery package issued within 1 business day of payment",
            "License certificate with your seat, term, and snapshot tag",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("parahelion",),
    },
    # ---------------- DeFi suite engagements (Pillar 4) ----------------
    # Suite truth, from the catalog: every module below is real code. The
    # buyer-facing offer for each is a scoped integration/deployment
    # engagement — none is separately deployed, none is a hosted service.
    {
        "slug": "clmm-manager",
        "sku": "P22",
        "name": "Concentrated Liquidity Manager",
        "tagline": "Concentrated-liquidity position management for v3/v4-style pools — the management layer, built into your stack.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Protocols and LPs running concentrated-liquidity positions who need the management layer built into their stack.",
        "price_display": "$80,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The CLMM manager module (clmm_manager.py) handles concentrated-liquidity "
            "position management for v3/v4-style pools. It exists as a platform module "
            "with a standalone pack built for it; it is not separately deployed. What "
            "you buy here is the scoped integration/deployment engagement for your "
            "environment."
        ),
        "includes": (
            "The module: concentrated-liquidity position management (clmm_manager.py), delivered from its standalone pack",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 15% of earned LP trading fees",
        ),
        "note": "Not a hosted service and not separately deployed today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P22", "https://www.paypal.com/ncp/payment/LXTP4PRYDQ3LC", "Start the engagement", "$80,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "mev-protection-capture",
        "sku": "P24",
        "name": "MEV Protection & Capture",
        "tagline": "Protection engineering for your own execution path — no capture claims: we measured our own backrun lane, killed it, and sell protection only.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Protocols that want MEV protection engineering inside their own execution path.",
        "price_display": "$61,050",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The MEV module (mev_capture.py) exists as a platform module with a "
            "standalone pack built for it. One thing is stated plainly up front: "
            "SINCOR's own backrun lane was separately measured and killed, so this "
            "engagement makes no capture claims — it is protection engineering, "
            "scoped and delivered from the pack."
        ),
        "includes": (
            "The module: MEV protection/capture (mev_capture.py), delivered from its standalone pack",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Underlying protected RPC/stream costs, where used, pass through at cost ($0–$300 as listed)",
        ),
        "note": "No capture or return claims are made for this module — SINCOR's own measurement killed its backrun lane.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P24", "https://www.paypal.com/ncp/payment/4SHUGAX4RGEDG", "Start the engagement", "$61,050 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "defi-risk-mutual",
        "sku": "P25",
        "name": "DeFi Risk Mutual",
        "tagline": "Your own on-chain coverage pool, built for your community as a scoped engagement from the risk-mutual module on main.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Communities and protocols that want their own coverage pool built from a working module.",
        "price_display": "$36,250",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The risk-mutual module implements an on-chain "
            "coverage pool. It exists as a platform module with a standalone pack; "
            "no mutual is capitalized or open today. The engagement scopes and "
            "deploys the module for your pool."
        ),
        "includes": (
            "The module: on-chain risk mutual / coverage pool, delivered from its standalone pack",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: cover premium 2.5%–3.25% of cover amount per year",
        ),
        "note": "No mutual is capitalized or open today — the engagement builds yours; it does not enroll you in one.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P25", "https://www.paypal.com/ncp/payment/DN9EYHN3ST7EC", "Start the engagement", "$36,250 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "perp-hedge-swarm",
        "sku": "P26",
        "name": "Perp DEX Hedging Swarm",
        "tagline": "A swarm that coordinates perpetuals hedges — built into your own perps stack.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Trading operations that want a hedging swarm built into their own perps stack.",
        "price_display": "$17,500",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The hedging-swarm module (perp_hedge_swarm.py) coordinates perpetuals "
            "hedges as a swarm. It exists as a platform module with a standalone "
            "pack; no hedging service runs for outside accounts today. The "
            "engagement builds it into yours."
        ),
        "includes": (
            "The module: perpetuals hedging swarm (perp_hedge_swarm.py), delivered from its standalone pack",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: upkeep at 15%–25% of build cost per year",
        ),
        "note": "No hedging service is running for outside accounts today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P26", "https://www.paypal.com/ncp/payment/H8VYF5SRCNP98", "Start the engagement", "$17,500 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "bridge-optimizer",
        "sku": "P27",
        "name": "Cross-Chain Bridge Optimizer",
        "tagline": "Cross-chain route selection for products moving value between chains — the optimizer integrated into your flow.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Products moving value across chains that want route optimization built into their own flow.",
        "price_display": "$75,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The bridge optimizer (bridge_optimizer.py) picks cross-chain bridge "
            "routes. The module is real code on SINCOR's main branch today; it is "
            "not offered as a live routing service. The engagement integrates and "
            "deploys it in your environment."
        ),
        "includes": (
            "The module: cross-chain bridge route optimization (bridge_optimizer.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 0.25% per routed transfer",
        ),
        "note": "Not a live routing service — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P27", "https://www.paypal.com/ncp/payment/U9C85URYHHR4L", "Start the engagement", "$75,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "rwa-vaults",
        "sku": "P28",
        "name": "RWA Tokenization Vaults",
        "tagline": "Real-world-asset tokenization vaults for your assets, built as a scoped engagement on the RWA module on main.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Issuers who want RWA tokenization vaults built on a working module instead of a whiteboard.",
        "price_display": "$75,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The RWA vaults module (rwa_vaults.py) implements real-world-asset "
            "tokenization vaults. It is real code on SINCOR's main branch today; "
            "no RWA vault is issued or open. The engagement scopes and deploys "
            "the module for your assets."
        ),
        "includes": (
            "The module: RWA tokenization vaults (rwa_vaults.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 0.15%/yr management and/or 0.5%–2.5% origination",
        ),
        "note": "No RWA vault is issued or open today — the engagement builds yours.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P28", "https://www.paypal.com/ncp/payment/8RNQ3PZ4MCFCW", "Start the engagement", "$75,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("defi-compliance-automation",),
    },
    {
        "slug": "dao-governance-optimizer",
        "sku": "P29",
        "name": "DAO Governance Optimizer",
        "tagline": "Proposal and voting workflow support for DAOs, delivered from the working governance module.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "DAOs that want their proposal and voting workflows engineered, not improvised.",
        "price_display": "$45,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The governance optimizer (dao_governance.py) supports DAO proposal "
            "and voting workflows. It is real code on SINCOR's main branch today; "
            "no DAO client engagement exists yet. Yours would be scoped and "
            "delivered from the module."
        ),
        "includes": (
            "The module: DAO governance optimization (dao_governance.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: $6,000/year",
        ),
        "note": "No DAO client runs on this module today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P29", "https://www.paypal.com/ncp/payment/JHR8WXMUTSYJ6", "Start the engagement", "$45,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "flash-arbitrage-engine",
        "sku": "P30",
        "name": "Flash Loan Arbitrage Engine",
        "tagline": "The flash-loan arbitrage engine as a build — fork-tested NO-GO as our own strategy; sold as an engine, never as a return promise.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Trading teams that want a flash-loan arbitrage engine built into their own infrastructure.",
        "price_display": "$29,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The flash arbitrage module (flash_arbitrage.py) is real code on "
            "SINCOR's main branch today. It is not deployed as a standalone "
            "strategy for outside capital — and stated plainly, as SINCOR's own "
            "strategy this module was fork-tested NO-GO in November 2026. The "
            "engagement delivers the engine; what it earns is your operation's "
            "business, not a promise on this page."
        ),
        "includes": (
            "The module: flash loan arbitrage engine (flash_arbitrage.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Running costs are priced separately, as is standard in this build market",
        ),
        "note": "Fork-tested NO-GO as SINCOR's own strategy (2026-11-10). Sold as an engine build, never as a return promise.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P30", "https://www.paypal.com/ncp/payment/YK9DFXGA4GZ9U", "Start the engagement", "$29,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "delta-neutral-yield",
        "sku": "P31",
        "name": "Delta-Neutral Yield",
        "tagline": "A delta-neutral yield strategy built into your vault — the hedged engine, in your stack.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Vault operators who want a delta-neutral strategy built from a working module.",
        "price_display": "$48,750",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The delta-neutral module (delta_neutral.py) runs a delta-neutral "
            "yield strategy. It is real code on SINCOR's main branch today; no "
            "vault running it is open to depositors. The engagement builds the "
            "strategy into your vault."
        ),
        "includes": (
            "The module: delta-neutral yield (delta_neutral.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 0.3%/yr management + 10% performance fee",
        ),
        "note": "No vault running this module is open to depositors today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P31", "https://www.paypal.com/ncp/payment/TPSJCXAH9FDCE", "Start the engagement", "$48,750 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "twamm-engine",
        "sku": "P32",
        "name": "TWAMM Large-Order Engine",
        "tagline": "Large orders executed over time, a time-weighted average market maker built for your flow as a scoped engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Desks and protocols that need large orders worked over time instead of dumped into a pool.",
        "price_display": "$85,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The TWAMM module (twamm.py) executes large orders over time as a "
            "time-weighted average market maker. It is real code on SINCOR's "
            "main branch today; it is not deployed as an execution service. "
            "The engagement deploys it for your flow."
        ),
        "includes": (
            "The module: TWAMM large-order execution (twamm.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 0.10% per executed part on non-stable pairs / 0.03% on stable pairs",
        ),
        "note": "Not deployed as an execution service today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P32", "https://www.paypal.com/ncp/payment/YTDVV3AWN92US", "Start the engagement", "$85,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "avs-tranching",
        "sku": "P33",
        "name": "AVS Tranching & Restaking",
        "tagline": "Restaking exposure structured into tranches, the AVS tranching module integrated for your product as a scoped engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Restaking products that need tranching engineered on top of AVS rewards.",
        "price_display": "$100,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The AVS tranching module (avs_tranching.py) structures restaking "
            "exposure into tranches. It is real code on SINCOR's main branch "
            "today; no tranche product is issued. The engagement scopes and "
            "deploys it for your product."
        ),
        "includes": (
            "The module: AVS tranching & restaking (avs_tranching.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 10% of restaking / AVS rewards earned",
        ),
        "note": "No tranche product is issued today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P33", "https://www.paypal.com/ncp/payment/JSG2RJASNRS5U", "Start the engagement", "$100,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "prediction-market-automation",
        "sku": "P34",
        "name": "Prediction Market Automation",
        "tagline": "Prediction-market workflow automation for your operation, built as a scoped engagement on the module on main.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Prediction-market operators and trading teams automating market workflows.",
        "price_display": "$55,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The prediction markets module (prediction_markets.py) automates "
            "prediction-market workflows. It is real code on SINCOR's main "
            "branch today; no automation service is sold off it yet. The "
            "engagement builds yours."
        ),
        "includes": (
            "The module: prediction market automation (prediction_markets.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
        ),
        "note": "No automation service runs off this module today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P34", "https://www.paypal.com/ncp/payment/F5SFXLMKH46X8", "Start the engagement", "$55,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "dex-aggregator",
        "sku": "P36",
        "name": "Best-Execution DEX Aggregator",
        "tagline": "Swap routing for best execution, integrated into your product as your own aggregator.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Products whose users swap — and who want routing quality built in, not rented blind.",
        "price_display": "$74,350",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The DEX aggregator module (dex_aggregator.py) routes swaps for "
            "best execution. It is real code on SINCOR's main branch today; "
            "it is not offered as a public routing API. The engagement "
            "integrates it into your product."
        ),
        "includes": (
            "The module: best-execution DEX aggregation (dex_aggregator.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
        ),
        "note": "Not a public routing API today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P36", "https://www.paypal.com/ncp/payment/ZV85AP5FXCWP6", "Start the engagement", "$74,350 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "structured-product-vaults",
        "sku": "P38",
        "name": "Structured Product Vaults",
        "tagline": "Structured-product vaults for your issuance, built as a scoped engagement on the module on main.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Issuers who want structured vault products built on a working module.",
        "price_display": "$100,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The structured products module (structured_products.py) builds "
            "structured-product vaults. It is real code on SINCOR's main "
            "branch today; no structured product is issued. The engagement "
            "scopes and deploys it for your issuance."
        ),
        "includes": (
            "The module: structured product vaults (structured_products.py), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 2% annual management fee + 10% performance fee",
        ),
        "note": "No structured product is issued today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P38", "https://www.paypal.com/ncp/payment/ZXB8B43ZEB7G6", "Start the engagement", "$100,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("defi-compliance-automation",),
    },
    {
        "slug": "stablecoin-yield-maximizer",
        "sku": "P42",
        "name": "Stablecoin Yield Maximizer",
        "tagline": "Stablecoin balances put to work under your own control — the yield maximizer built into your treasury or vault.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "Treasuries and vault operators putting stablecoin balances to work under their own control.",
        "price_display": "$100,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The stablecoin yield maximizer (package defi/p22) is real code on "
            "SINCOR's main branch today. No vault running it is open to "
            "depositors. The engagement builds it into your treasury or vault."
        ),
        "includes": (
            "The package: stablecoin yield maximizer (defi/p22), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service fee on the engagement: 10% performance fee",
        ),
        "note": "No vault running this package is open to depositors today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P42", "https://www.paypal.com/ncp/payment/BZQ7RZ4QLVSN4", "Start the engagement", "$100,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "nftfi-liquidity-pools",
        "sku": "P43",
        "name": "NFT-Fi Liquidity Pools",
        "tagline": "NFT-backed liquidity pools for your lending product, Python plus on-chain components, integrated as a scoped engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time",
        "who": "NFT lending products that need pool infrastructure built, not pitched.",
        "price_display": "$100,000",
        "price_qualifier": "USD · one-time engagement",
        "blurb": (
            "The NFT-Fi package (defi/p23 with on-chain components in "
            "onchain/src/p23) implements NFT-backed liquidity pools. It is "
            "real code on SINCOR's main branch today; no pool is deployed "
            "for outside users. The engagement deploys it for yours."
        ),
        "includes": (
            "The package: NFT-Fi liquidity pools (defi/p23 + onchain/src/p23), on main today",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Secondary service economics observed in this market: ~4.65–5% of loan value (NFTfi model)",
        ),
        "note": "No pool is deployed for outside users today — the engagement is the product.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P43", "https://www.paypal.com/ncp/payment/7S7NDHVPJQRQE", "Start the engagement", "$100,000 · one-time"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    # ---------------- Over-cap engagements: invoice / ACH rail ----------------
    # These six are priced over PayPal's $100,000 fixed-price link cap and
    # NEVER route through a PayPal link. They sell contract-first, invoiced
    # per milestone (30% signing / 40% integration / 30% acceptance), paid
    # by ACH/wire — per the over-cap engagement pack (2026-11-28).
    {
        "slug": "yield-aggregator-vault",
        "sku": "P21",
        "name": "Yield Aggregator Vault",
        "tagline": "Yield aggregation that routes deposits across yield sources — a contract-first engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time · invoice / ACH",
        "who": "Vault products that want yield routing engineered into their own stack.",
        "price_display": "$120,000",
        "price_qualifier": "USD · one-time engagement · invoice / ACH",
        "blurb": (
            "The yield aggregator module (yield_aggregator.py) routes deposits "
            "across yield sources inside the platform. A standalone pack (15 "
            "files, its own test suite) is built for it. This engagement is "
            "contract-first: written scope, signed agreement, milestone "
            "invoices — no card checkout at this size, by design."
        ),
        "includes": (
            "The module: yield aggregation vault (yield_aggregator.py), delivered from its standalone pack",
            "Written one-page scope first: module, deliverables, acceptance tests, timeline, exclusions",
            "Milestone invoicing: 30% at signing · 40% at integration (pack test suite passing) · 30% at acceptance",
            "Secondary service fee on the engagement: 10% performance fee, 0% management fee",
            "Acceptance: your sign-off, or 10 business days without a defect notice",
        ),
        "note": (
            "Priced over PayPal's $100,000 link cap, so this SKU never routes "
            "through a PayPal link — invoice against ACH/wire only. The "
            "standalone pack's merge to main is a pending founder step and "
            "lands before an engagement is signed."
        ),
        "checkout": (_invoice("P21"),),
        "badges": _INVOICE_BADGES,
        "assure": _INVOICE_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "intent-solver-dark-pool",
        "sku": "P23",
        "name": "Intent Solver & Dark Pool",
        "tagline": "Intent solving and dark-pool execution — a contract-first engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time · invoice / ACH",
        "who": "Execution products that want intent-based flow handled off the public mempool path.",
        "price_display": "$127,500",
        "price_qualifier": "USD · one-time engagement · invoice / ACH",
        "blurb": (
            "The intent solver module (intent_dark_pool.py) handles intent "
            "solving and dark-pool execution. A standalone pack is built for "
            "it; no solver is deployed or bonded for outside flow today. The "
            "engagement is contract-first: written scope, signed agreement, "
            "milestone invoices."
        ),
        "includes": (
            "The module: intent solver & dark pool (intent_dark_pool.py), delivered from its standalone pack",
            "Written one-page scope first: module, deliverables, acceptance tests, timeline, exclusions",
            "Milestone invoicing: 30% at signing · 40% at integration (pack test suite passing) · 30% at acceptance",
            "Secondary service fee on the engagement: 2 bps of volume + 50% of price improvement, capped at 0.98% of order volume",
            "Acceptance: your sign-off, or 10 business days without a defect notice",
        ),
        "note": (
            "Priced over PayPal's $100,000 link cap — invoice against ACH/wire "
            "only, never a PayPal link. A live solver for outside flow would "
            "also need a posted bond; none is posted today. The standalone "
            "pack's merge to main lands before an engagement is signed."
        ),
        "checkout": (_invoice("P23"),),
        "badges": _INVOICE_BADGES,
        "assure": _INVOICE_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "lending-optimizer",
        "sku": "P35",
        "name": "Lending Protocol Optimizer",
        "tagline": "Rates and positions optimized across lending markets — a contract-first engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time · invoice / ACH",
        "who": "Lending products and treasuries that want position optimization built from a working module.",
        "price_display": "$115,000",
        "price_qualifier": "USD · one-time engagement · invoice / ACH",
        "blurb": (
            "The lending optimizer (lending_optimizer.py) optimizes rates and "
            "positions across lending markets. The module is real code on "
            "SINCOR's main branch today; no optimizer service runs for "
            "outside accounts. The engagement is contract-first: written "
            "scope, signed agreement, milestone invoices."
        ),
        "includes": (
            "The module: lending protocol optimizer (lending_optimizer.py), on main today",
            "Written one-page scope first: module, deliverables, acceptance tests, timeline, exclusions",
            "Milestone invoicing: 30% at signing ($34,500) · 40% at integration ($46,000) · 30% at acceptance ($34,500)",
            "Secondary service fee on the engagement: optional ongoing optimizer fee at 5–15% of generated yield",
            "Acceptance: your sign-off, or 10 business days without a defect notice",
        ),
        "note": "Priced over PayPal's $100,000 link cap — invoice against ACH/wire only, never a PayPal link.",
        "checkout": (_invoice("P35"),),
        "badges": _INVOICE_BADGES,
        "assure": _INVOICE_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "options-protocol",
        "sku": "P37",
        "name": "On-Chain Options Protocol",
        "tagline": "An on-chain options protocol module — a contract-first engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time · invoice / ACH",
        "who": "Derivatives products that want an options protocol built from a working module.",
        "price_display": "$250,000",
        "price_qualifier": "USD · one-time engagement · invoice / ACH",
        "blurb": (
            "The options protocol module (options_protocol.py) implements an "
            "on-chain options market. It is real code on SINCOR's main branch "
            "today; no options market is deployed or open. The engagement is "
            "contract-first: written scope, signed agreement, milestone "
            "invoices."
        ),
        "includes": (
            "The module: on-chain options protocol (options_protocol.py), on main today",
            "Written one-page scope first: module, deliverables, acceptance tests, timeline, exclusions",
            "Milestone invoicing: 30% at signing · 40% at integration (module test suite passing) · 30% at acceptance",
            "Acceptance: your sign-off, or 10 business days without a defect notice",
        ),
        "note": "Priced over PayPal's $100,000 link cap — invoice against ACH/wire only, never a PayPal link.",
        "checkout": (_invoice("P37"),),
        "badges": _INVOICE_BADGES,
        "assure": _INVOICE_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        "slug": "credit-underwriting",
        "sku": "P39",
        "name": "Decentralized Credit Underwriting",
        "tagline": "Decentralized credit underwriting — a contract-first engagement.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time · invoice / ACH",
        "who": "Lenders who want underwriting engineered into their own credit flow.",
        "price_display": "$350,000",
        "price_qualifier": "USD · one-time engagement · invoice / ACH",
        "blurb": (
            "The credit underwriting module (credit_underwriting.py) "
            "implements decentralized credit underwriting. It is real code on "
            "SINCOR's main branch today; no underwriting service is offered "
            "to lenders off it yet. The engagement is contract-first: "
            "written scope, signed agreement, milestone invoices."
        ),
        "includes": (
            "The module: decentralized credit underwriting (credit_underwriting.py), on main today",
            "Written one-page scope first: module, deliverables, acceptance tests, timeline, exclusions",
            "Milestone invoicing: 30% at signing · 40% at integration (module test suite passing) · 30% at acceptance",
            "Secondary service economics observed in this market: 1.00% origination fee on principal, or 10% of interest as a performance fee",
            "Acceptance: your sign-off, or 10 business days without a defect notice",
        ),
        "note": "Priced over PayPal's $100,000 link cap — invoice against ACH/wire only, never a PayPal link.",
        "checkout": (_invoice("P39"),),
        "badges": _INVOICE_BADGES,
        "assure": _INVOICE_ASSURE,
        "next_steps": ("defi-compliance-automation",),
    },
    {
        "slug": "self-improving-defi-os",
        "sku": "P46",
        "name": "Self-Improving DeFi OS",
        "tagline": "The suite's umbrella layer — a self-improving DeFi operating system, contract-first.",
        "category": "DeFi suite engagements",
        "format": "Engagement · one-time · invoice / ACH",
        "who": "Platforms that want the whole DeFi suite under one operating layer instead of module by module.",
        "price_display": "$450,000",
        "price_qualifier": "USD · one-time engagement · invoice / ACH",
        "blurb": (
            "The DeFi OS package (defi/p26) is the umbrella layer over "
            "SINCOR's DeFi suite — the largest engagement in the catalog. "
            "The package is real code on SINCOR's main branch today; it is "
            "not a separately sold product off the shelf. The engagement is "
            "contract-first: written scope, signed agreement, milestone "
            "invoices."
        ),
        "includes": (
            "The package: self-improving DeFi OS (defi/p26), on main today",
            "Written one-page scope first: modules in scope, deliverables, acceptance tests, timeline, exclusions",
            "Milestone invoicing: 30% at signing ($135,000) · 40% at integration ($180,000) · 30% at acceptance ($135,000)",
            "Acceptance: your sign-off, or 10 business days without a defect notice",
        ),
        "note": "Priced over PayPal's $100,000 link cap — invoice against ACH/wire only, never a PayPal link.",
        "checkout": (_invoice("P46"),),
        "badges": _INVOICE_BADGES,
        "assure": _INVOICE_ASSURE,
        "next_steps": ("parahelion",),
    },
    # ---------------- Intelligence & fleets ----------------
    {
        "slug": "defi-compliance-automation",
        "sku": "P40",
        "name": "DeFi Compliance Automation",
        "tagline": "Compliance automation from the same family as SINCOR's live, fail-closed sanctions screening.",
        "category": "Intelligence & fleets",
        "format": "Annual service · subscription",
        "who": "DeFi products that need compliance automation run as a service, year in, year out.",
        "price_display": "$112,000/yr",
        "price_qualifier": "USD · per year · annual service",
        "blurb": (
            "The compliance automation module (compliance_automation.py) is "
            "the same family as the sanctions-screening discipline SINCOR "
            "runs live today — fail-closed, refreshed on a schedule, with a "
            "public status surface. The offer is an annual service delivered "
            "from the module itself, sold against a signed counterparty "
            "engagement."
        ),
        "includes": (
            "The module: DeFi compliance automation (compliance_automation.py), on main today",
            "Annual service at $112,000/yr on an ACTIVE PayPal subscription plan",
            "Scoped integration/deployment engagement, scoped per counterparty in writing",
            "Same fail-closed screening discipline as SINCOR's own live OFAC surface",
        ),
        "note": "Sold only against a signed counterparty engagement — subscribe after the scope is agreed, not before.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P40", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-2GJ87704P30374247NL6USPQ", "Subscribe — annual service", "$112,000/yr · billed yearly"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    {
        # Under the $3,500 floor on both options ($49 report, $149/mo
        # plan): unlisted, not deleted (founder directive 2026-12-03).
        "slug": "ifd-intelligence",
        "sku": "P47",
        "listed": False,
        "name": "IFD Intelligence — Report & Monthly Plan",
        "tagline": "On-chain intelligence from SINCOR's IFD division: a one-off BI report, or the monthly feed.",
        "category": "Intelligence & fleets",
        "format": "Report · one-off — or monthly subscription",
        "who": "Operators and investors who read on-chain flow for a living: Sybil clustering, whale movement, liquidity foresight.",
        "price_display": "$49",
        "price_qualifier": "USD · BI Report one-off · Monthly Intelligence $149/mo",
        "blurb": (
            "IFD is SINCOR's intelligence division. The BI Report is a "
            "one-off on-chain intelligence report, delivered per order. "
            "Monthly Intelligence is the standing feed — Sybil graph "
            "clustering, whale movement, liquidity foresight — as a monthly "
            "subscription. Both products and prices are coded in the live "
            "platform; this is also the one rail in the catalog proven "
            "end-to-end by a completed payment."
        ),
        "includes": (
            "BI Report — $49 one-off: the on-chain intelligence report, delivered per order",
            "Monthly Intelligence — $149/mo: the standing intelligence feed, monthly subscription",
            "Coverage: Sybil graph clustering, whale movement, liquidity foresight",
        ),
        "note": "Subscribers today: 0. The rail is proven; the audience is what is being built.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P47_REPORT", "https://www.paypal.com/ncp/payment/G9MRXMHBRRNEU", "Buy the BI Report", "$49 · one-time"),
            _paypal("SINCOR_STORE_PAYPAL_P47_INTEL", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-9PD51534LR6610440NL6UOZA", "Subscribe — Monthly Intelligence", "$149/mo"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "Report delivered per order; plan runs monthly until cancelled",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("agent-fleet-subscriptions",),
    },
    {
        # Every tier is under the $3,500/mo floor ($297/$997/$2,997 per
        # month): unlisted, not deleted (founder directive 2026-12-03).
        "slug": "agent-fleet-subscriptions",
        "sku": "P50",
        "listed": False,
        "name": "Agent Fleet Subscriptions",
        "tagline": "Self-serve agent fleets — lead gen, scraping, compliance, ops — in three monthly tiers.",
        "category": "Intelligence & fleets",
        "format": "Subscription · monthly tiers",
        "who": "Businesses that want agent fleets working their lead gen, scraping, compliance, and ops without building the fleet themselves.",
        "price_display": "$297/mo",
        "price_qualifier": "USD · Starter — Professional $997/mo · Enterprise $2,997/mo",
        "blurb": (
            "Agent fleet subscriptions, sold in three monthly tiers coded in "
            "the live platform: Starter $297/mo, Professional $997/mo, "
            "Enterprise $2,997/mo. The working checkout is the PayPal plan "
            "for your tier — subscribe there and the plan is active from "
            "payment."
        ),
        "includes": (
            "Starter — $297/mo: the entry fleet tier (lead gen, scraping, compliance, ops agents)",
            "Professional — $997/mo: the mid tier for operations running fleets daily",
            "Enterprise — $2,997/mo: the top tier for fleet-scale operations",
            "Monthly plan subscription through PayPal — the working rail for this product",
        ),
        "note": "Subscribers today: 0. Sell path is the PayPal plan links on this page.",
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P50_STARTER", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-9NK58143K8388673GNL6UP5Y", "Subscribe — Starter", "$297/mo"),
            _paypal("SINCOR_STORE_PAYPAL_P50_PROFESSIONAL", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-78E73556V7551753YNL6UQTI", "Subscribe — Professional", "$997/mo"),
            _paypal("SINCOR_STORE_PAYPAL_P50_ENTERPRISE", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-57H68938CJ153673PNL6URII", "Subscribe — Enterprise", "$2,997/mo"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "Monthly plan — active from payment, cancel through PayPal",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("vertical-swarms",),
    },
    {
        "slug": "vertical-swarms",
        "sku": "P51",
        "name": "Industry Vertical Swarms",
        "tagline": "Turnkey multi-agent deployments for specific industries — one vertical at a time.",
        "category": "Intelligence & fleets",
        "format": "Engagement + platform subscription",
        "who": "Operators in a specific industry who want a fleet built for their vertical, not a generic tool.",
        "price_display": "$50,000",
        "price_qualifier": "USD · per-vertical engagement + monthly platform fee",
        "blurb": (
            "Vertical swarms are per-industry multi-agent deployments. "
            "Scaffolding exists for six verticals — healthcare, dental, "
            "compliance, lead gen, trading, and auto detailing — and each "
            "deployment is scoped per client sale. The price has two parts: "
            "a $50,000 per-vertical engagement fee and a monthly platform "
            "fee while the swarm runs."
        ),
        "includes": (
            "Per-vertical deployment engagement — $50,000 one-time, scoped per client sale",
            "Platform fee — monthly, on an active PayPal subscription plan while the swarm runs",
            "Six scaffolded verticals: healthcare, dental, compliance, lead gen, trading, auto detailing",
        ),
        "note": (
            "No vertical has ever been sold or deployed for a client — the "
            "first deployment is scoped with its client. The data-center "
            "vertical is design-partner-only and is not part of this offer."
        ),
        "checkout": (
            _paypal("SINCOR_STORE_PAYPAL_P51_ENGAGEMENT", "https://www.paypal.com/ncp/payment/LEKXZUHRTEP5N", "Start a vertical engagement", "$50,000 · one-time"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_P51_PLATFORM", "https://www.paypal.com/webapps/billing/plans/subscribe?plan_id=P-2LT35607E84981926NL6UR3A", "Subscribe — platform fee", "$3,000/mo"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": _ENGAGEMENT_ASSURE,
        "next_steps": ("parahelion",),
    },
    # ---------------- AntiVenom browser extension (paid tiers) ----------------
    # The AntiVenom Chrome extension's paid tiers, sold on the dedicated
    # product page at /antivenom (blueprints/antivenom.py) and licensed
    # through sincor2.antivenom_licenses. These are a different product
    # from the ANTIVENOM Sentinel / Warden / Apex subscription options
    # inside the P53 VENOM record above: those are a monitoring service,
    # these are per-device extension licenses. Names are distinct on
    # purpose and must stay that way.
    # Every price here sits under the $3,500 public-listing floor, so
    # all three records are "listed": False per the standing floor rule:
    # recorded and resolvable (the /antivenom page and the license
    # service read them through storefront.checkout_options /
    # storefront.get_product), never rendered on the /store index.
    # No PayPal payment link is recorded for these yet: the checkout
    # options carry their env var names with an empty recorded URL, so
    # they resolve to the honest disabled state until the founder sets
    # SINCOR_STORE_PAYPAL_AVX_* to the issued links. Do not invent a
    # link here.
    {
        "slug": "antivenom-extension-solo-pro",
        "sku": "AVX-SOLO",
        "listed": False,
        "license_tier": "SOLO_PRO",
        "name": "AntiVenom Extension Solo Pro",
        "tagline": "Active Block mode for one browser profile: injections stripped and secrets redacted before they send.",
        "category": "Security reviews",
        "format": "Browser extension license · per device · annual or monthly",
        "who": "Individuals who paste into AI chats for work and want blocking, not just warnings.",
        # Single-price catalog field: the annual price. The monthly
        # option ($6/device) is the second checkout option below.
        "price_usd": 60,
        "price_display": "$60/yr",
        "price_qualifier": "USD · per device · billed annually · monthly billing $6/device",
        "blurb": (
            "Solo Pro is the paid tier of the AntiVenom browser extension for one "
            "device. The free Community Audit tier detects and logs hidden prompt "
            "injections and would-be secret leaks. Solo Pro adds Active Block mode: "
            "injected content is stripped and detected secrets are replaced with "
            "[REDACTED_BY_ANTIVENOM] before the text is sent, plus optional scanning "
            "on sites you grant in Chrome yourself, a 90 day local log, and CSV export."
        ),
        "includes": (
            "One license seat: one Chrome profile on one device",
            "Active Block mode with inline redaction",
            "Optional scanning on any site, granted by you in Chrome",
            "90 day local audit log, CSV export",
            "License key delivered at checkout; activate at getsincor.com/antivenom/activate",
        ),
        "note": (
            "Detection is pattern and entropy based: it will miss some things and "
            "flag some harmless text. The extension collects nothing and makes no "
            "network calls; scanning and license checks run on your device."
        ),
        "checkout": (
            _paypal_unlisted("SINCOR_STORE_PAYPAL_AVX_SOLO_ANNUAL", "", "Buy Solo Pro, annual", "$60/yr · per device"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_AVX_SOLO_MONTHLY", "", "Buy Solo Pro, monthly", "$6/mo · per device"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "License key issued at checkout, one seat per Chrome profile",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("antivenom-extension-team-pro",),
    },
    {
        "slug": "antivenom-extension-team-pro",
        "sku": "AVX-TEAM",
        "listed": False,
        "license_tier": "TEAM_PRO",
        "min_seats": 3,
        "name": "AntiVenom Extension Team Pro",
        "tagline": "Active Block for a team: per-device licenses, JSON and CSV audit export, a year of local log.",
        "category": "Security reviews",
        "format": "Browser extension license · per device · 3 device minimum · annual or monthly",
        "who": "Teams whose people paste into AI chats daily and who need the audit log as evidence.",
        # Single-price catalog field: the annual per-device price. The
        # monthly option ($10/device) is the second checkout option.
        "price_usd": 96,
        "price_display": "$96/yr per device",
        "price_qualifier": "USD · per device · billed annually · monthly billing $10/device · 3 device minimum",
        "blurb": (
            "Team Pro is the AntiVenom browser extension licensed per device for a "
            "team, with a 3 device minimum. It carries everything in Solo Pro, plus "
            "JSON and CSV team audit export and 1 year of local log retention. Each "
            "seat binds to one Chrome profile; one key carries the seats you buy and "
            "each profile activates with its own device code."
        ),
        "includes": (
            "Per-device license seats on one key, 3 device minimum",
            "Everything in Solo Pro: Active Block mode with inline redaction",
            "JSON and CSV team audit export",
            "1 year local audit log retention",
            "License key delivered at checkout; each device activates at getsincor.com/antivenom/activate",
        ),
        "note": (
            "Seat enforcement for a local-only extension is binding plus expiry, "
            "not live revocation. The extension collects nothing and makes no "
            "network calls; scanning and license checks run on each device."
        ),
        "checkout": (
            _paypal_unlisted("SINCOR_STORE_PAYPAL_AVX_TEAM_ANNUAL", "", "Buy Team Pro, annual", "$96/yr · per device · 3 device minimum"),
            _paypal_unlisted("SINCOR_STORE_PAYPAL_AVX_TEAM_MONTHLY", "", "Buy Team Pro, monthly", "$10/mo · per device · 3 device minimum"),
        ),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "One key, one seat per Chrome profile, seats set by quantity at checkout",
            "Secure checkout via PayPal",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("antivenom-extension-enterprise",),
    },
    {
        "slug": "antivenom-extension-enterprise",
        "sku": "AVX-ENT",
        "listed": False,
        "license_tier": "ENTERPRISE_DOMAIN",
        "name": "AntiVenom Extension Enterprise",
        "tagline": "The AntiVenom extension across a whole organization, under an annual agreement.",
        "category": "Security reviews",
        "format": "Browser extension license · annual agreement · priced per device band",
        "who": "Organizations rolling the extension out past a single team.",
        "price_usd": 499,
        "price_display": "$499/mo",
        "price_qualifier": "USD · per month · up to 100 devices · annual agreement",
        "blurb": (
            "Enterprise licenses the AntiVenom browser extension for an organization "
            "under an annual agreement. Price bands: 499 dollars per month for up to "
            "100 devices, 999 dollars per month for up to 500 devices, and 2,499 "
            "dollars per month for up to 2,000 devices. Everything in Team Pro is "
            "included. Wider rollout items such as SSO seat enforcement, Chrome "
            "policy force install, centralized policy, and SIEM and webhook alerts "
            "are scope for the agreement, agreed in writing and set up with our team "
            "before rollout; they are not self-serve features of the extension today."
        ),
        "includes": (
            "Everything in Team Pro, across the device band in your agreement",
            "Base band: up to 100 devices at $499/mo; 500 devices at $999/mo; 2,000 devices at $2,499/mo",
            "License keys issued manually under the signed agreement",
            "Agreement scope items are set up with our team before rollout, per the written agreement",
        ),
        "note": (
            "Enterprise is sold under an annual agreement, not self-serve checkout: "
            "the checkout option below is an email request to start that conversation."
        ),
        "checkout": (_invoice("AVX-ENT"),),
        "badges": _PAYPAL_BADGES,
        "assure": (
            "Annual agreement, scope agreed in writing before rollout",
            "Sold direct by SINCOR Business Solutions LLC",
        ),
        "next_steps": ("parahelion",),
    },
)
