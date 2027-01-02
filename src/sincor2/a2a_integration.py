#!/usr/bin/env python3
"""
SINCOR Agent-to-Agent (A2A) Integration — A2A v1.0.1 Compliant
================================================================
Implements the A2A protocol v1.0.1 (https://a2aproject.github.io/A2A) so that
any compliant external agent — Hermes, Claude, OpenAI-compatible, OpenClaw, or
any custom agent that speaks JSON-RPC 2.0 — can discover, call, and collaborate
with the SINCOR agent swarm.

AXIOM (AXM) is the settlement token for every inter-agent transaction:
  • External agents acquire AXM to pay for SINCOR agent tasks.
  • SINCOR agents earn AXM for fulfilled tasks (deposited to their wallet).
  • A2A payment receipts: the platform fee (A2A_PLATFORM_FEE_BPS, default 5 %)
    of each paid task routes 100 % to the SINCOR treasury.  No burn.
    Realized AXM fees book as a pending AXM obligation to treasury;
    conversion to USDC/WETH happens only when the conversion executor
    runs, and it ships disarmed (policy lock 2026-09-26).

A2A wire format (v1.0.1)
-------------------------
Discovery : GET  /.well-known/agent-card.json  → AgentCard JSON (v1.0.1)
           GET  /.well-known/agent.json         → AgentCard JSON (legacy alias)
JSON-RPC  : POST /api/a2a                       → JSON-RPC 2.0 dispatcher
  Methods : message/send, message/stream (SSE), tasks/get, tasks/cancel,
            tasks/list, tasks/pushNotificationConfig/set,
            tasks/pushNotificationConfig/get, tasks/resubscribe (SSE)
Legacy    : POST /api/a2a/tasks/send   GET /api/a2a/tasks/<id>
            POST /api/a2a/tasks/cancel GET /api/a2a/agents  POST /api/a2a/quote

The AgentCard advertises the SINCOR skill catalogue as individual skills
(43 entries in SINCOR_SKILLS at import — 42 cross-cutting skills plus the
P24 creator-token issuance skill — and further registry-backed vertical
skills appended at platform bootstrap: 14 against the current
marketplace/agent_cards.json registry, 57 total advertised; description-less
fixture records are quarantined and never advertised.  The count grows as
vertical packs are registered).
External agents select the skill they need and submit a task with their
AXIOM payment commitment.  SINCOR validates the on-chain payment (or an
off-chain signed intent), routes the task through the swarm, and returns
the result.

Quick start
-----------
    from sincor2.a2a_integration import A2ARouter

    router = A2ARouter()
    # in Flask: register blueprint
    app.register_blueprint(router.blueprint, url_prefix="")
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.request as _urllib_request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Generator, List, Optional, Protocol, Tuple

from sincor2.base_agentkit import build_base_commerce_profile
from sincor2.onchain.constants import (
    AXIOM_TOKEN as _CANONICAL_AXIOM,
    BASE_CHAIN_ID as _CANONICAL_CHAIN_ID,
    DEAD_ADDRESS as _CANONICAL_DEAD,
    SINC_TOKEN as _CANONICAL_SINC,
    TREASURY as _CANONICAL_TREASURY,
    resolve_address,
)
from sincor2.schema_gate import compile_skill_schemas, validate_skill_input
from sincor2 import treasury_inflow as _treasury_inflow
from sincor2.treasury_settlement import record_platform_fee_inflow
from sincor2.a2a_idempotency import (
    idempotent,
    idempotency_store,
    request_fingerprint,
    valid_key as _valid_idempotency_key,
)
from sincor2 import a2a_payment_binding as _payment_binding
from sincor2.defi.p24 import skill as _p24_issuance_skill
from sincor2.free_ration import (
    DAILY_RATION_LIMIT,
    HOOK_COPY,
    abuse_client_ip,
    daily_ration_tracker,
    hook_payload,
    truncate_sample,
)
# Base44 fix #1 (extended to the A2A surface): the canonical positive
# opt-in for simulated payment verification. Importing payment_verifier
# also runs its boot-time assert_payment_verifier_config(), so importing
# this module refuses to start when the opt-in is armed in production.
from sincor2.payment_verifier import simulated_verification_enabled

logger = logging.getLogger("sincor.a2a")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# 2026-08-19: live pointers imported from sincor2.onchain.constants
# Stale env overrides (retired SINC / dead AXM) are ignored.
AXIOM_CONTRACT   = resolve_address("AXIOM_CONTRACT_ADDRESS", _CANONICAL_AXIOM)
SINC_CONTRACT    = resolve_address("SINC_CONTRACT_ADDRESS",  _CANONICAL_SINC)
TREASURY_WALLET  = resolve_address("TREASURY_ADDRESS",       _CANONICAL_TREASURY)
DEAD_ADDRESS     = _CANONICAL_DEAD
CHAIN_ID         = int(os.getenv("BASE_CHAIN_ID", str(_CANONICAL_CHAIN_ID)))  # Base mainnet

# Primary token for A2A task payments. Canonical settlement is AXIOM (AXM).
# If env is SINC/SIN, force AXIOM — SINC is residual/legacy only.
_A2A_PRIMARY_RAW = os.getenv("A2A_PRIMARY_TOKEN", "AXIOM").upper()
A2A_PRIMARY_TOKEN = "AXIOM" if _A2A_PRIMARY_RAW in ("SINC", "SIN", "", "AXM") else _A2A_PRIMARY_RAW
if A2A_PRIMARY_TOKEN != "AXIOM":
    A2A_PRIMARY_TOKEN = "AXIOM"

# SINC price per A2A task call (whole tokens; contract is 8 decimals). Residual field only.
SINC_PRICE_PER_TASK = int(os.getenv("SINC_PRICE_PER_TASK", "1"))  # 1 SINC default

# Legacy AXIOM price per task (wei, 18 decimals) — kept for backward compatibility.
AXM_PRICE_PER_TASK = int(os.getenv("AXM_PRICE_PER_TASK", str(1 * 10**18)))  # 1 AXM default
A2A_PLATFORM_FEE_BPS = int(os.getenv("A2A_PLATFORM_FEE_BPS", "500"))
_BPS_DENOM = 10_000
# Fee policy (locked 2026-09-26, no burn): the platform fee is
# A2A_PLATFORM_FEE_BPS of each paid task, routed 100 % to the treasury.
# Realized AXM fees book as a pending AXM obligation to treasury;
# conversion happens only when the (disarmed) conversion executor runs.
# Conversion obligations are executed by the forwarder swap executor in
# onchain/fee_conversion_executor.py (signing key in the Secure Vault;
# ships disarmed — see docs/ops/FEE_EXECUTOR_RUNBOOK.md for arming).
# Deflationary mechanics are deferred to a later governance decision.
FEE_CONVERSION_TARGETS = ("USDC", "WETH")
FEE_CONVERSION_STATUS_PENDING = "pending"
ALLOWED_A2A_ASSETS = frozenset({"AXM", "AXIOM"})

PLATFORM_URL     = os.getenv("PLATFORM_URL", "https://getsincor.com")
PLATFORM_NAME    = "SINCOR Agent Swarm"
PLATFORM_VERSION = "2.0.0"
A2A_PROTOCOL_VERSION = "1.0.1"        # A2A spec version advertised in AgentCard

# Tunable limits
BASE_RPC_TIMEOUT     = int(os.getenv("BASE_RPC_TIMEOUT", "10"))   # seconds
TASK_LIST_MAX_PAGE   = int(os.getenv("TASK_LIST_MAX_PAGE", "1000"))

# Pricing engine: target fills per 24h window before price adjustment is triggered
PRICE_ADJUST_TARGET_FILLS = int(os.getenv("PRICE_ADJUST_TARGET_FILLS", "10"))
# Price adjustment step: ±10% of current price per 24h cycle
PRICE_ADJUST_STEP = float(os.getenv("PRICE_ADJUST_STEP", "0.10"))
# Free-quota calls granted to verified external A2A callers per skill (top 5 skills)
FREE_QUOTA_PER_CALLER = int(os.getenv("A2A_FREE_QUOTA_PER_CALLER", "5"))
# Top 5 skills eligible for free quota (subsidised for external agent discovery)
FREE_QUOTA_SKILLS = frozenset({
    "lead-enrichment",
    "competitor-intel",
    "outreach-sequence",
    "market-forecast",
    "content-blog",
})
# High-reputation threshold: callers with >= this many settled calls get priority
REPUTATION_HIGH_THRESHOLD = int(os.getenv("A2A_REPUTATION_HIGH_THRESHOLD", "10"))

# Non-production environments. NOTE (Base44 fix #1): payment verification
# is NOT skipped on this basis anymore — simulated verification requires
# the explicit PAYMENT_VERIFY_SIMULATED=1 opt-in (see
# _simulated_verification_mode below). _DEV_ENVS now only classifies the
# environment for the production check and the task-store warning.
_DEV_ENVS: frozenset = frozenset({"development", "dev", "test", "testing", "local"})

# Strict tx-hash shape: 0x + 64 hex chars. Simulated tx ids ("0xSIMULATED…")
# never match and are rejected by the settle route before this check.
_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

# ---------------------------------------------------------------------------
# A2A data models (v1.0.1)
# ---------------------------------------------------------------------------

class TaskState(str, Enum):
    """A2A v1.0.1 task lifecycle states."""
    SUBMITTED       = "submitted"
    WORKING         = "working"
    COMPLETED       = "completed"
    FAILED          = "failed"
    CANCELED        = "canceled"        # v1.0.1 spelling (was "cancelled")
    INPUT_REQUIRED  = "input_required"  # v1.0.1 (was "input-needed")
    REJECTED        = "rejected"        # new in v1.0.1
    AUTH_REQUIRED   = "auth_required"   # new in v1.0.1
    # Legacy aliases kept for backward compatibility
    INPUT_NEEDED    = "input_required"
    CANCELLED       = "canceled"

    @classmethod
    def terminal_states(cls) -> frozenset:
        """Return the set of states from which no further transitions are allowed."""
        return frozenset({cls.COMPLETED, cls.FAILED, cls.CANCELED, cls.REJECTED})


@dataclass
class AgentSkill:
    """One advertised capability in the AgentCard (A2A v1.0.1 AgentSkill)."""
    id: str
    name: str
    description: str
    tags: List[str]
    examples: List[str]
    input_modes:  List[str] = field(default_factory=list)
    output_modes: List[str] = field(default_factory=list)
    # Pricing fields (set per-skill; fall back to global defaults if zero)
    axm_price_wei: int = 0          # AXM payment amount in wei (18 decimals)
    sinc_price: int = 0             # SINC payment amount (whole tokens)
    # Input/output JSON Schema (draft-07 subset; empty dict = freeform)
    input_schema: Dict[str, Any] = field(default_factory=dict)
    output_schema: Dict[str, Any] = field(default_factory=dict)
    # Estimated execution latency in seconds (0 = unspecified)
    estimated_latency_seconds: int = 0
    # Minimum caller reputation score required (0 = open to all)
    reputation_floor: int = 0
    # Number of free calls granted to new verified A2A callers (0 = no free quota)
    free_quota: int = 0

    def __post_init__(self) -> None:
        if not self.input_modes:
            self.input_modes = ["text/plain", "application/json"]
        if not self.output_modes:
            self.output_modes = ["text/plain", "application/json"]
        # Back-fill global defaults when per-skill prices are not set
        if self.axm_price_wei == 0:
            self.axm_price_wei = AXM_PRICE_PER_TASK
        if self.sinc_price == 0:
            self.sinc_price = SINC_PRICE_PER_TASK

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id":                       self.id,
            "name":                     self.name,
            "description":              self.description,
            "tags":                     self.tags,
            "examples":                 self.examples,
            "quoteUrl":                 f"{PLATFORM_URL}/api/a2a/quote?skill_id={self.id}",
            "inputModes":               self.input_modes,
            "outputModes":              self.output_modes,
            "axmPriceWei":              str(self.axm_price_wei),
            "axmPriceDisplay":          f"{self.axm_price_wei / 10**18:.4f} AXM",
            "inputSchema":              self.input_schema,
            "outputSchema":             self.output_schema,
            "estimatedLatencySeconds":  self.estimated_latency_seconds,
            "reputationFloor":          self.reputation_floor,
            "freeQuota":                self.free_quota,
            # Wave 1 hook: universal daily free ration (3/agent/skill/UTC
            # day) on EVERY skill, plus a no-wallet free peek route.
            "freeDailyRation":          DAILY_RATION_LIMIT,
            "peekUrl":                  f"{PLATFORM_URL}/api/a2a/peek/{self.id}",
            "peek": {
                "sample": False,
                "kind":   "metadata",
                "note":   "Free peek (no wallet): GET the peekUrl for this "
                          "skill's live sample or labelled metadata.",
            },
        }


@dataclass
class AgentInterface:
    """A2A v1.0.1 AgentInterface — one transport binding exposed by this agent."""
    url: str
    protocol_binding: str   # "JSONRPC", "GRPC", "HTTP+JSON"
    protocol_version: str   # e.g. "1.0"
    tenant: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "url":             self.url,
            "protocolBinding": self.protocol_binding,
            "protocolVersion": self.protocol_version,
        }
        if self.tenant:
            d["tenant"] = self.tenant
        return d


@dataclass
class AgentCard:
    """
    A2A v1.0.1 Agent Card.
    Served at /.well-known/agent-card.json (and legacy /.well-known/agent.json).
    Describes the SINCOR agent swarm to external agent clients.
    """
    name:                  str
    description:           str
    version:               str
    supported_interfaces:  List[AgentInterface]
    provider:              Dict[str, str]
    capabilities:          Dict[str, Any]
    default_input_modes:   List[str]
    default_output_modes:  List[str]
    skills:                List[AgentSkill]
    security_schemes:      Dict[str, Any] = field(default_factory=dict)
    security_requirements: List[Dict[str, Any]] = field(default_factory=list)
    documentation_url:     Optional[str] = None
    icon_url:              Optional[str] = None
    # Machine-readable commerce entry points surfaced aggressively so agent
    # clients can discover quoting and the full card registry without scraping.
    quote_endpoint:        Optional[str] = None
    agent_cards_url:       Optional[str] = None
    earn_url:              Optional[str] = None
    wallet:                Optional[str] = None
    chain_id:              Optional[int] = None
    payment_methods:       List[Dict[str, Any]] = field(default_factory=list)
    agentkit:              Dict[str, Any] = field(default_factory=dict)
    base_commerce:         Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        url = (self.supported_interfaces[0].url
               if self.supported_interfaces else PLATFORM_URL)
        binding = (self.supported_interfaces[0].protocol_binding
                   if self.supported_interfaces else "JSONRPC")
        d: Dict[str, Any] = {
            "protocolVersion":     A2A_PROTOCOL_VERSION,
            "name":                self.name,
            "description":         self.description,
            "url":                 url,
            "preferredTransport":  binding,
            "version":             self.version,
            "supportedInterfaces": [i.to_dict() for i in self.supported_interfaces],
            "provider":            self.provider,
            "capabilities":        self.capabilities,
            "defaultInputModes":   self.default_input_modes,
            "defaultOutputModes":  self.default_output_modes,
            "skills":              [s.to_dict() for s in self.skills],
            # Wave 1 hook offer (free daily ration, free peek, pool-backed
            # task bidding, conditional sponsored stake; registration and a
            # public agent card are what registered agents receive).
            "hook":                hook_payload(),
        }
        if self.security_schemes:
            d["securitySchemes"] = self.security_schemes
        if self.security_requirements:
            d["security"] = self.security_requirements
        if self.documentation_url:
            d["documentationUrl"] = self.documentation_url
        if self.quote_endpoint:
            d["quoteEndpoint"] = self.quote_endpoint
        if self.agent_cards_url:
            d["agentCardsUrl"] = self.agent_cards_url
        if self.earn_url:
            d["earnUrl"] = self.earn_url
        if self.icon_url:
            d["iconUrl"] = self.icon_url
        if self.wallet:
            d["wallet"] = self.wallet
        if self.chain_id:
            d["chain_id"] = self.chain_id
        if self.payment_methods:
            d["paymentMethods"] = self.payment_methods
        if self.agentkit:
            d["agentKit"] = self.agentkit
        if self.base_commerce:
            d["baseCommerce"] = self.base_commerce
        return d

    # Legacy helper — returns a flat dict matching the old agent.json shape so
    # clients pinned to the pre-v1.0.1 format keep working.
    def to_legacy_dict(self) -> Dict[str, Any]:
        url = (self.supported_interfaces[0].url
               if self.supported_interfaces else PLATFORM_URL)
        return {
            "name":           self.name,
            "description":    self.description,
            "url":            url,
            "version":        self.version,
            "skills":         [s.to_dict() for s in self.skills],
            "hook":           hook_payload(),
            "provider":       self.provider,
            "authentication": {
                "schemes":     list(self.security_schemes.keys()),
                "description": (
                    "No API key required. Quote and task submission are "
                    "open to all A2A callers; payment is enforced on-chain "
                    "via AXM transfer confirmation on Base. To register an "
                    "agent identity, POST /v1/a2a/register — a wallet claim "
                    "must carry an EIP-191 registration proof "
                    "(registration_signature over "
                    "SINCOR-REGISTER|<agent_id>|<registration_ts>, with "
                    "registration_wallet set to the signing wallet)."
                ),
            },
            "capabilities":   self.capabilities,
        }


@dataclass
class A2AMessage:
    """A2A v1.0.1 Message object."""
    message_id: str
    role: str                           # "user" or "agent"
    parts: List[Dict[str, Any]]         # list of Part dicts (text, data, file)
    context_id: Optional[str] = None
    task_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    extensions: List[str] = field(default_factory=list)
    reference_task_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "messageId": self.message_id,
            "role":      self.role,
            "parts":     self.parts,
        }
        if self.context_id:
            d["contextId"] = self.context_id
        if self.task_id:
            d["taskId"] = self.task_id
        if self.metadata:
            d["metadata"] = self.metadata
        if self.extensions:
            d["extensions"] = self.extensions
        if self.reference_task_ids:
            d["referenceTaskIds"] = self.reference_task_ids
        return d


@dataclass
class A2AArtifact:
    """A2A v1.0.1 Artifact — an output produced by a task."""
    artifact_id: str
    parts: List[Dict[str, Any]]
    name: Optional[str] = None
    description: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    extensions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "artifactId": self.artifact_id,
            "parts":      self.parts,
        }
        if self.name:
            d["name"] = self.name
        if self.description:
            d["description"] = self.description
        if self.metadata:
            d["metadata"] = self.metadata
        if self.extensions:
            d["extensions"] = self.extensions
        return d


@dataclass
class A2ATask:
    """In-flight A2A task (v1.0.1)."""
    id:             str
    context_id:     str                 # A2A v1.0.1 contextId (was sessionId)
    skill_id:       str
    input_text:     str
    caller_id:      str                 # wallet address or agent identifier
    state:          TaskState
    created_at:     str
    updated_at:     str
    history:        List[A2AMessage] = field(default_factory=list)
    artifacts:      List[A2AArtifact] = field(default_factory=list)
    output:         Optional[str] = None   # convenience; surfaced via artifacts
    error:          Optional[str] = None
    axm_paid:       int = 0             # AXM paid in wei (18 dec)
    tx_hash:        Optional[str] = None
    metadata:       Dict[str, Any] = field(default_factory=dict)
    owner_wallet:   str = ""            # EIP-191 recovered signer; sole owner for read/cancel/list

    # Keep session_id as an alias for backward compat code paths
    @property
    def session_id(self) -> str:
        return self.context_id


# ---------------------------------------------------------------------------
# SINCOR skill catalogue (one skill per major agent archetype + cross-cutting)
# ---------------------------------------------------------------------------

SINCOR_SKILLS: List[AgentSkill] = [
    # ── P0 Priority Skills (fully subsidised free quota) ──────────────────
    AgentSkill(
        id="lead-enrichment",
        name="Lead Enrichment & Outbound Prospecting",
        description=(
            "Enrich company + contact records, score lead fit, and draft personalised "
            "outbound messages.  Powered by Scout + Negotiator agents."
        ),
        tags=["sales", "outbound", "leads", "crm"],
        examples=[
            "Enrich and score this list of 50 SaaS companies for enterprise fit.",
            "Draft a cold email to the CTO of Acme Corp about our AI workforce platform.",
        ],
        axm_price_wei=int(2.5 * 10**18),   # 2.5 AXM → ~95% margin after 5% platform fee
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["company"],
            "properties": {
                "company": {"type": "string", "description": "Company name or domain"},
                "segment": {"type": "string", "description": "Target ICP segment"},
                "enrichment_fields": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Fields to enrich: email, linkedin, revenue, headcount, …",
                },
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "leads": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "company": {"type": "string"},
                            "contact_name": {"type": "string"},
                            "email": {"type": "string"},
                            "fit_score": {"type": "number", "minimum": 0, "maximum": 100},
                            "outreach_draft": {"type": "string"},
                        },
                    },
                },
            },
        },
        estimated_latency_seconds=30,
        reputation_floor=0,
        free_quota=FREE_QUOTA_PER_CALLER,
    ),
    AgentSkill(
        id="competitor-intel",
        name="Competitor Intelligence & SWOT",
        description=(
            "Rapid competitor scans, positioning gap analysis, SWOT generation, and "
            "market landscape summaries. Powered by Scout-archetype agents."
        ),
        tags=["market", "competitive-analysis", "research", "AXIOM"],
        examples=[
            "Give me a competitive landscape for AI infrastructure startups in 2026.",
            "Who are the top 5 competitors to a DeFi yield aggregator on Base?",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["target"],
            "properties": {
                "target": {"type": "string", "description": "Company or product to analyse"},
                "market": {"type": "string", "description": "Market / industry vertical"},
                "depth": {"type": "string", "enum": ["quick", "detailed"],
                          "description": "quick=top-5 summary, detailed=full SWOT"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "competitors": {"type": "array", "items": {"type": "object"}},
                "swot": {"type": "object",
                         "properties": {
                             "strengths": {"type": "array", "items": {"type": "string"}},
                             "weaknesses": {"type": "array", "items": {"type": "string"}},
                             "opportunities": {"type": "array", "items": {"type": "string"}},
                             "threats": {"type": "array", "items": {"type": "string"}},
                         }},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=25,
        reputation_floor=0,
        free_quota=FREE_QUOTA_PER_CALLER,
    ),
    AgentSkill(
        id="outreach-sequence",
        name="Outreach Sequence Builder",
        description=(
            "Generate multi-touch outbound sequences (email, LinkedIn, SMS) tailored "
            "to a specific ICP. Powered by Negotiator + Builder agents."
        ),
        tags=["sales", "outreach", "email", "linkedin", "sequence"],
        examples=[
            "Build a 5-touch email sequence for SMB dental practices in Texas.",
            "Write a LinkedIn InMail sequence for Series-A CFOs interested in AI finance tools.",
        ],
        axm_price_wei=int(3.0 * 10**18),
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["icp", "offer"],
            "properties": {
                "icp": {"type": "string", "description": "Ideal customer profile"},
                "offer": {"type": "string", "description": "Value proposition to communicate"},
                "touches": {"type": "integer", "minimum": 1, "maximum": 10,
                            "description": "Number of sequence steps"},
                "channels": {"type": "array", "items": {"type": "string",
                              "enum": ["email", "linkedin", "sms"]}},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "sequence": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {"type": "integer"},
                            "channel": {"type": "string"},
                            "delay_days": {"type": "integer"},
                            "subject": {"type": "string"},
                            "body": {"type": "string"},
                        },
                    },
                },
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=FREE_QUOTA_PER_CALLER,
    ),
    AgentSkill(
        id="healthcare-credential-check",
        name="Healthcare Provider Credential Check",
        description=(
            "Verify provider NPI, specialty, state licences, DEA registration, "
            "and payer credentialing status. Powered by Auditor agents."
        ),
        tags=["healthcare", "credentialing", "compliance", "rcm", "npi"],
        examples=[
            "Verify NPI 1234567890 is credentialed with Aetna in Texas.",
            "Check Dr Jane Smith's DEA and state licence status for Florida.",
        ],
        axm_price_wei=int(4.0 * 10**18),
        sinc_price=4,
        input_schema={
            "type": "object",
            "required": ["provider_npi"],
            "properties": {
                "provider_npi": {"type": "string", "description": "10-digit NPI"},
                "provider_name": {"type": "string"},
                "state": {"type": "string", "description": "2-letter US state code"},
                "payer_ids": {"type": "array", "items": {"type": "string"},
                              "description": "Payer IDs to check credentialing for"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "npi_valid": {"type": "boolean"},
                "specialty": {"type": "string"},
                "licence_status": {"type": "string"},
                "dea_active": {"type": "boolean"},
                "payer_credentialing": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "payer_id": {"type": "string"},
                            "status": {"type": "string"},
                        },
                    },
                },
            },
        },
        estimated_latency_seconds=45,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="dental-billing-scrub",
        name="Dental Billing Scrub & Claims Cleanup",
        description=(
            "Scrub dental claims for code accuracy, CDT compliance, missing attachments, "
            "and prior-auth flags before submission. Powered by Auditor agents."
        ),
        tags=["dental", "billing", "rcm", "cdt", "claims", "compliance"],
        examples=[
            "Scrub this batch of 20 dental claims for CDT coding errors before submission.",
            "Flag any claims missing X-ray attachments for payer XYZ.",
        ],
        axm_price_wei=int(3.5 * 10**18),
        sinc_price=4,
        input_schema={
            "type": "object",
            "required": ["claims"],
            "properties": {
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "claim_id": {"type": "string"},
                            "cdt_codes": {"type": "array", "items": {"type": "string"}},
                            "tooth_number": {"type": "string"},
                            "provider_npi": {"type": "string"},
                            "payer_id": {"type": "string"},
                            "attachments": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "clean_claims": {"type": "array", "items": {"type": "object"}},
                "flagged_claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "claim_id": {"type": "string"},
                            "issues": {"type": "array", "items": {"type": "string"}},
                            "suggested_fix": {"type": "string"},
                        },
                    },
                },
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=40,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="compliance-sbom",
        name="Compliance SBOM & Regulatory Filing",
        description=(
            "Generate a Software Bill of Materials (SBOM), run licence compliance checks, "
            "and produce regulatory filing artefacts. Powered by Auditor agents."
        ),
        tags=["compliance", "sbom", "regulatory", "licence", "audit"],
        examples=[
            "Generate an SPDX SBOM for the SINCOR2 repo and flag GPL-incompatible licences.",
            "Produce a regulatory artefact package for FDA 510(k) SaMD submission.",
        ],
        axm_price_wei=int(5.0 * 10**18),
        sinc_price=5,
        input_schema={
            "type": "object",
            "required": ["repository"],
            "properties": {
                "repository": {"type": "string", "description": "GitHub owner/repo"},
                "artifacts": {"type": "array", "items": {"type": "string"},
                              "description": "Dependency manifests to scan"},
                "format": {"type": "string", "enum": ["spdx", "cyclonedx"],
                           "description": "SBOM output format"},
                "regulation": {"type": "string",
                               "description": "Applicable regulation (e.g. FDA-SaMD, HIPAA, SOC2)"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "sbom": {"type": "object"},
                "licence_issues": {"type": "array", "items": {"type": "object"}},
                "compliance_score": {"type": "number"},
                "filing_artefact": {"type": "string"},
            },
        },
        estimated_latency_seconds=60,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="market-forecast",
        name="Market Forecast & Scenario Planning",
        description=(
            "Forward-looking market forecasts with confidence intervals, Monte Carlo "
            "simulations, and 'what-if' scenario modelling. Powered by Synthesizer agents."
        ),
        tags=["analytics", "forecasting", "data-science", "monte-carlo"],
        examples=[
            "Model ARR growth under three expansion scenarios for Q3 2026.",
            "Forecast quarterly revenue and trading volume under three growth scenarios.",
        ],
        axm_price_wei=int(4.0 * 10**18),
        sinc_price=4,
        input_schema={
            "type": "object",
            "required": ["subject"],
            "properties": {
                "subject": {"type": "string", "description": "What to forecast"},
                "horizon": {"type": "string", "description": "Time horizon (e.g. 30d, 1y)"},
                "scenarios": {"type": "array", "items": {"type": "string"},
                              "description": "Named scenarios to model"},
                "data": {"type": "object", "description": "Historical data points (optional)"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "forecast": {"type": "object"},
                "scenarios": {"type": "array", "items": {"type": "object"}},
                "confidence_interval": {"type": "object"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=35,
        reputation_floor=0,
        free_quota=FREE_QUOTA_PER_CALLER,
    ),
    AgentSkill(
        id="deal-scoring",
        name="Deal Scoring & Pipeline Prioritisation",
        description=(
            "Score open deals by ICP fit, intent signals, and close probability. "
            "Prioritise pipeline and surface next-best actions. Powered by Director agents."
        ),
        tags=["sales", "crm", "pipeline", "scoring", "deal"],
        examples=[
            "Score my 15 open enterprise deals and rank by close probability.",
            "Which deals should I focus on to hit Q3 quota?",
        ],
        axm_price_wei=int(2.5 * 10**18),
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["deals"],
            "properties": {
                "deals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "deal_id": {"type": "string"},
                            "company": {"type": "string"},
                            "value": {"type": "number"},
                            "stage": {"type": "string"},
                            "last_activity": {"type": "string"},
                        },
                    },
                },
                "target_quota": {"type": "number"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "scored_deals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "deal_id": {"type": "string"},
                            "score": {"type": "number"},
                            "close_probability": {"type": "number"},
                            "next_action": {"type": "string"},
                            "priority_rank": {"type": "integer"},
                        },
                    },
                },
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="content-blog",
        name="Content & Blog Post Generation",
        description=(
            "High-quality blog posts, technical articles, thought-leadership pieces, "
            "and social copy. Powered by Builder + Synthesizer agents."
        ),
        tags=["content", "writing", "marketing", "blog", "documentation"],
        examples=[
            "Write a 1500-word blog post on tokenised AI compute markets.",
            "Create a LinkedIn article on how SMB dental practices can automate billing.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["topic"],
            "properties": {
                "topic": {"type": "string"},
                "audience": {"type": "string"},
                "tone": {"type": "string", "enum": ["professional", "casual", "technical"]},
                "length_words": {"type": "integer", "minimum": 200, "maximum": 5000},
                "seo_keywords": {"type": "array", "items": {"type": "string"}},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "meta_description": {"type": "string"},
                "word_count": {"type": "integer"},
            },
        },
        estimated_latency_seconds=25,
        reputation_floor=0,
        free_quota=FREE_QUOTA_PER_CALLER,
    ),
    AgentSkill(
        id="cashflow-recovery",
        name="Cash-Flow Recovery & Invoice Management",
        description=(
            "Identify overdue invoices, draft recovery sequences, and escalate "
            "collections automatically. Settles in AXM. Powered by Negotiator agents."
        ),
        tags=["finance", "collections", "ar", "invoice", "cashflow"],
        examples=[
            "Identify all overdue invoices >30 days and generate recovery email sequences.",
            "Calculate total recoverable AR for a dental practice and prioritise by balance.",
        ],
        axm_price_wei=int(3.5 * 10**18),
        sinc_price=4,
        input_schema={
            "type": "object",
            "required": ["invoices"],
            "properties": {
                "invoices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "invoice_id": {"type": "string"},
                            "amount": {"type": "number"},
                            "due_date": {"type": "string", "format": "date"},
                            "debtor_name": {"type": "string"},
                            "debtor_email": {"type": "string"},
                        },
                    },
                },
                "escalation_threshold_days": {"type": "integer", "default": 30},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "overdue_invoices": {"type": "array", "items": {"type": "object"}},
                "recovery_sequences": {"type": "array", "items": {"type": "object"}},
                "total_recoverable": {"type": "number"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=30,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="local-business-site-builder",
        name="Local Business Site Builder",
        description=(
            "Discover local businesses via Yelp/Google Places, enrich their profile, "
            "and generate a ready-to-deploy single-page site scaffold. "
            "Flagship vertical for external agent resale. Powered by Scout + Builder agents."
        ),
        tags=["local-business", "website", "leadgen", "scout", "vertical"],
        examples=[
            "Find all dental practices in Austin TX without a modern website and build page scaffolds.",
            "Generate a landing-page template for Smith Plumbing in Chicago.",
        ],
        axm_price_wei=int(5.0 * 10**18),
        sinc_price=5,
        input_schema={
            "type": "object",
            "required": ["location"],
            "properties": {
                "location": {"type": "string", "description": "City, state or ZIP code"},
                "category": {"type": "string", "description": "Business type (e.g. dental, plumbing)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50,
                          "description": "Max businesses to process"},
                "business_name": {"type": "string", "description": "For single-business mode"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "businesses": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "address": {"type": "string"},
                            "phone": {"type": "string"},
                            "site_scaffold": {"type": "string",
                                              "description": "HTML/Markdown site template"},
                        },
                    },
                },
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=60,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="toa-decision",
        name="TOA Strategic Decision & Routing",
        description=(
            "Submit a multi-option decision to the Temporal Optimization Agent (TOA). "
            "TOA runs Monte Carlo simulations, scores options by utility, and returns "
            "a ranked action plan with confidence intervals. Powered by TOA + Director agents."
        ),
        tags=["toa", "strategy", "decision", "monte-carlo", "optimization"],
        examples=[
            "Should I expand to the UK market in Q4 or double down on US mid-market?",
            "Rank these three product roadmap options by projected 90-day revenue impact.",
        ],
        axm_price_wei=int(6.0 * 10**18),
        sinc_price=6,
        input_schema={
            "type": "object",
            "required": ["options"],
            "properties": {
                "options": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "description": {"type": "string"},
                            "estimated_cost": {"type": "number"},
                            "estimated_revenue_impact": {"type": "number"},
                        },
                    },
                },
                "context": {"type": "string",
                            "description": "Additional business context for the simulation"},
                "horizon_days": {"type": "integer", "default": 90},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "ranked_options": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "utility_score": {"type": "number"},
                            "confidence": {"type": "number"},
                            "rationale": {"type": "string"},
                        },
                    },
                },
                "recommended_action": {"type": "string"},
                "simulation_summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=45,
        reputation_floor=0,
        free_quota=0,
    ),
    # ── Legacy / backward-compat skills kept under their original IDs ──────
    AgentSkill(
        id="contract-negotiation",
        name="Contract Negotiation Support",
        description=(
            "Red-lining, term suggestions, risk flags, and counter-proposal drafts for "
            "vendor / partnership agreements.  Powered by Negotiator agents."
        ),
        tags=["legal", "contracts", "negotiation", "risk"],
        examples=[
            "Review this SaaS MSA and flag high-risk clauses.",
            "Draft counter-terms for the liability cap in section 8.",
        ],
        axm_price_wei=int(3.0 * 10**18),
        sinc_price=3,
        estimated_latency_seconds=30,
    ),
    AgentSkill(
        id="quality-audit",
        name="Quality Audit & QA Review",
        description=(
            "Multi-source evaluation of agent outputs, code review, factual "
            "verification, and compliance spot-checks. Powered by Auditor agents."
        ),
        tags=["qa", "audit", "compliance", "review"],
        examples=[
            "Audit this marketing copy for accuracy and FTC compliance.",
            "Review this Python module for security issues.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        estimated_latency_seconds=20,
    ),
    AgentSkill(
        id="agent-lifecycle",
        name="Agent Lifecycle Management",
        description=(
            "Onboard, promote, demote, or retire SINCOR agents via the Caretaker "
            "archetype.  Useful for orchestrators managing multi-agent pipelines."
        ),
        tags=["orchestration", "lifecycle", "management"],
        examples=[
            "Promote E-Auriga-01 to Senior rank based on last 30 days performance.",
            "Retire E-Vega-02 and redistribute its active tasks.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        estimated_latency_seconds=10,
    ),
    AgentSkill(
        id="axiom-payment",
        name="AXIOM Micropayment Verification",
        description=(
            "Verify that an AXM payment transaction has confirmed on Base, and "
            "unlock the associated task or resource.  Implements the x402 flow."
        ),
        tags=["payment", "AXM", "AXIOM", "x402", "crypto"],
        examples=[
            "Verify tx 0xabc… on Base for 1 AXM and unlock task T-123.",
        ],
        axm_price_wei=0,  # payment-verification skill itself is free
        sinc_price=0,
        estimated_latency_seconds=5,
    ),
    # ── P24 SocialFi issuance (agent-triggered, dry-run until live block) ──
    AgentSkill(
        id=_p24_issuance_skill.SKILL_ID,
        name="P24 Creator Token Issuance",
        description=_p24_issuance_skill.CATALOG_DESCRIPTION,
        tags=["p24", "socialfi", "issuance", "creator-token", "token"],
        examples=[
            "Issue a creator token named 'Auriga' with symbol AURIGA for agent E-Auriga-01.",
            "Dry-run a P24 creator token issuance to check content-policy screening.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema=dict(_p24_issuance_skill.CATALOG_INPUT_SCHEMA),
        output_schema=dict(_p24_issuance_skill.CATALOG_OUTPUT_SCHEMA),
        estimated_latency_seconds=10,
        reputation_floor=0,
        free_quota=0,
    ),
    # ── Adopt-24 T2: ComposioHQ Tier-2 content/document skills ──────────
    # Adapted from ComposioHQ/awesome-claude-skills (each skill folder
    # carries its own Apache-2.0 LICENSE.txt; see
    # THIRD_PARTY_NOTICES_COMPOSIO.md). Re-expressed in AgentSkill format;
    # file-producing skills return their artifact as text/JSON output.
    AgentSkill(
        id="webapp-testing",
        name="Web Application Testing",
        description=(
            "Test local web applications with Playwright: verify frontend "
            "functionality, debug UI behaviour, capture screenshots, and "
            "review browser logs. The caller receives a structured test "
            "report with per-check results and findings. Powered by "
            "Auditor + Builder agents."
        ),
        tags=["testing", "playwright", "qa", "web", "browser"],
        examples=[
            "Test my local web app at localhost:5173 and verify the checkout flow works end to end.",
            "Debug why the signup form UI breaks on submit and capture screenshots of the failure.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["target"],
            "properties": {
                "target": {"type": "string", "description": "Local app URL or HTML file to test"},
                "checks": {"type": "array", "items": {"type": "string"},
                           "description": "Flows or behaviours to verify"},
                "capture": {"type": "array", "items": {"type": "string"},
                            "description": "Evidence to capture: screenshots, console logs"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "checks": {"type": "array", "items": {"type": "object"}},
                "findings": {"type": "array", "items": {"type": "string"}},
                "screenshots": {"type": "array", "items": {"type": "string"}},
            },
        },
        estimated_latency_seconds=45,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="mcp-builder",
        name="MCP Server Builder",
        description=(
            "Design and build high-quality MCP (Model Context Protocol) "
            "servers that connect LLMs to external APIs and services, in "
            "Python (FastMCP) or Node/TypeScript (MCP SDK). The caller "
            "receives a tool design, implementation plan, and evaluation "
            "set for the server. Powered by Builder agents."
        ),
        tags=["mcp", "developer-tools", "api", "integration", "servers"],
        examples=[
            "Build an MCP server that exposes our inventory API as agent tools in Python.",
            "Design the tool set and schemas for a TypeScript MCP server over the GitHub API.",
        ],
        axm_price_wei=int(3.0 * 10**18),
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["service"],
            "properties": {
                "service": {"type": "string", "description": "External API or service to integrate"},
                "language": {"type": "string", "enum": ["python", "typescript"],
                             "description": "Implementation language"},
                "tools": {"type": "array", "items": {"type": "string"},
                          "description": "Workflows the server should expose as tools"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "tool_designs": {"type": "array", "items": {"type": "object"}},
                "implementation_plan": {"type": "array", "items": {"type": "string"}},
                "evaluation_questions": {"type": "array", "items": {"type": "string"}},
            },
        },
        estimated_latency_seconds=45,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="skill-creator",
        name="Skill Creator",
        description=(
            "Create effective agent skills that extend capabilities with "
            "specialised knowledge, workflows, and tool integrations. The "
            "caller receives a complete skill package design: trigger "
            "description, SKILL.md draft, and the scripts, references, and "
            "assets to bundle. Powered by Builder agents."
        ),
        tags=["skills", "agent-development", "workflows", "authoring"],
        examples=[
            "Create a skill that teaches an agent our PDF rotation workflow.",
            "Design a skill for onboarding agents onto our BigQuery schema.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["skill_goal"],
            "properties": {
                "skill_goal": {"type": "string", "description": "What the new skill should enable"},
                "use_cases": {"type": "array", "items": {"type": "string"},
                              "description": "Concrete example requests the skill should handle"},
                "resources": {"type": "array", "items": {"type": "string"},
                              "description": "Scripts, references, or assets to bundle"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "skill_name": {"type": "string"},
                "skill_markdown": {"type": "string"},
                "structure": {"type": "array", "items": {"type": "string"}},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="internal-comms",
        name="Internal Communications Writer",
        description=(
            "Write internal communications in proven company formats: 3P "
            "updates (Progress, Plans, Problems), company newsletters, "
            "FAQ responses, status reports, leadership updates, project "
            "updates, and incident reports. The caller receives a "
            "ready-to-send draft matched to the format. Powered by "
            "Builder + Synthesizer agents."
        ),
        tags=["communications", "writing", "internal", "newsletter", "status-report"],
        examples=[
            "Write a 3P update for the platform team covering this week's progress, plans, and problems.",
            "Draft a company newsletter announcing the new release and answering the top FAQs.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["comm_type"],
            "properties": {
                "comm_type": {"type": "string",
                              "description": "Format: 3p-update, newsletter, faq, status-report, leadership-update, project-update, incident-report"},
                "audience": {"type": "string", "description": "Who will read it"},
                "key_points": {"type": "array", "items": {"type": "string"},
                               "description": "Points the communication must cover"},
                "context": {"type": "string", "description": "Background details to weave in"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="brand-guidelines",
        name="Brand Guidelines Styler",
        description=(
            "Apply a brand's colours, typography, and visual identity to "
            "artifacts such as slides, documents, and pages. The caller "
            "supplies the brand palette and fonts and receives the styled "
            "artifact specification with the exact colours and type "
            "choices applied. Powered by Builder agents."
        ),
        tags=["branding", "design", "typography", "visual-identity", "styling"],
        examples=[
            "Style this slide deck with our brand colours and heading fonts.",
            "Apply our corporate identity to this report: palette, typography, and accent shapes.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["artifact"],
            "properties": {
                "artifact": {"type": "string", "description": "The artifact to style"},
                "brand_colors": {"type": "array", "items": {"type": "string"},
                                 "description": "Brand colour hex codes"},
                "heading_font": {"type": "string"},
                "body_font": {"type": "string"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "palette": {"type": "array", "items": {"type": "string"}},
                "fonts": {"type": "object"},
                "styled_artifact": {"type": "string"},
            },
        },
        estimated_latency_seconds=25,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="canvas-design",
        name="Canvas Design Studio",
        description=(
            "Create original visual art and posters as PNG or PDF "
            "artifacts, guided by a written design philosophy covering "
            "form, space, colour, and composition. The caller receives "
            "the design philosophy document plus the finished canvas "
            "artifact description. Powered by Builder agents."
        ),
        tags=["design", "art", "poster", "visual", "canvas"],
        examples=[
            "Create a poster for a jazz night with a bold geometric design philosophy.",
            "Design a single-page visual artwork that expresses quiet minimalism.",
        ],
        axm_price_wei=int(3.0 * 10**18),
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["brief"],
            "properties": {
                "brief": {"type": "string", "description": "Subject and mood for the artwork"},
                "format": {"type": "string", "enum": ["png", "pdf"],
                           "description": "Artifact format"},
                "style_notes": {"type": "string", "description": "Aesthetic direction"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "format": {"type": "string"},
                "summary": {"type": "string"},
                "design_philosophy": {"type": "string"},
                "artifact": {"type": "string",
                             "description": "The produced canvas artifact (format + content summary)"},
            },
        },
        estimated_latency_seconds=45,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="theme-factory",
        name="Theme Factory",
        description=(
            "Style slides, documents, reports, and HTML landing pages "
            "with a curated professional theme — colour palette plus "
            "font pairings — or generate a custom theme from a short "
            "description. The caller receives the themed artifact "
            "specification and the full theme definition. Powered by "
            "Builder agents."
        ),
        tags=["themes", "design", "slides", "styling", "templates"],
        examples=[
            "Apply the Ocean Depths theme to my pitch deck.",
            "Create a custom warm autumn theme for this landing page and apply it.",
        ],
        axm_price_wei=int(3.0 * 10**18),
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["artifact"],
            "properties": {
                "artifact": {"type": "string", "description": "Artifact to theme: slides, doc, report, or landing page"},
                "theme_name": {"type": "string",
                               "description": "Preset theme name, or a description for a custom theme"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "format": {"type": "string"},
                "summary": {"type": "string"},
                "theme_name": {"type": "string"},
                "palette": {"type": "array", "items": {"type": "string"}},
                "fonts": {"type": "object"},
                "artifact": {"type": "string",
                             "description": "The themed artifact (format + content summary)"},
            },
        },
        estimated_latency_seconds=40,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="artifacts-builder",
        name="Artifacts Builder",
        description=(
            "Build elaborate multi-component HTML artifacts with modern "
            "frontend technology — React, Tailwind CSS, and shadcn/ui — "
            "including state management and routing, bundled into a "
            "single self-contained HTML file. The caller receives the "
            "bundled artifact and a component summary. Powered by "
            "Builder agents."
        ),
        tags=["artifacts", "frontend", "react", "html", "web"],
        examples=[
            "Build an interactive dashboard artifact with charts and stateful filters.",
            "Create a multi-view planning tool artifact bundled as a single HTML file.",
        ],
        axm_price_wei=int(3.0 * 10**18),
        sinc_price=3,
        input_schema={
            "type": "object",
            "required": ["artifact_request"],
            "properties": {
                "artifact_request": {"type": "string", "description": "What the artifact should do"},
                "features": {"type": "array", "items": {"type": "string"},
                             "description": "Components or capabilities to include"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "format": {"type": "string"},
                "summary": {"type": "string"},
                "components": {"type": "array", "items": {"type": "string"}},
                "artifact": {"type": "string",
                             "description": "The bundled single-file HTML artifact (format + content summary)"},
            },
        },
        estimated_latency_seconds=45,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="slack-gif-creator",
        name="Slack GIF Creator",
        description=(
            "Create animated GIFs optimised for Slack — message GIFs and "
            "emoji GIFs — from a plain description, using composable "
            "animation primitives and validators for Slack's size and "
            "dimension limits. The caller receives the GIF artifact "
            "specification with its validated dimensions and size. "
            "Powered by Builder agents."
        ),
        tags=["gif", "slack", "animation", "media", "emoji"],
        examples=[
            "Make me a Slack GIF of a rocket launching with the word LIFTOFF.",
            "Create a 128x128 emoji GIF of a party parrot bouncing, under the 64KB emoji limit.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["description"],
            "properties": {
                "description": {"type": "string", "description": "What the GIF should show"},
                "gif_type": {"type": "string", "enum": ["message", "emoji"],
                             "description": "message = up to ~2MB at 480x480; emoji = 64KB at 128x128"},
                "animation": {"type": "string",
                              "description": "Motion style: shake, bounce, spin, pulse, fade, zoom, slide, flip"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "format": {"type": "string"},
                "summary": {"type": "string"},
                "dimensions": {"type": "string"},
                "size_kb": {"type": "number"},
                "artifact": {"type": "string",
                             "description": "The produced GIF artifact (format + content summary)"},
            },
        },
        estimated_latency_seconds=30,
        reputation_floor=0,
        free_quota=0,
    ),
    # ── Micro-reads: deterministic single-read skills ─────────────────────
    # The A2A face of the x402 wallet-sanctions-screen resource: one EVM
    # wallet address in, one OFAC SDN verdict out, screened by
    # sincor2.sanctions_screen against the same vendored/refreshed OFAC
    # snapshot the paid x402 route uses. Priced as a micro-read: 0.1 AXM,
    # 10x below the cheapest agent-task skill (1 AXM) — the card prices
    # skills in AXM, so no separate USDC price is advertised here (the
    # x402 resource keeps its own USDC pricing). free_quota=0 like the
    # other deterministic skills; the Wave 1 universal daily ration
    # (freeDailyRation, added by AgentSkill.to_dict) applies as usual.
    AgentSkill(
        id="wallet-sanctions-screen",
        name="Wallet Sanctions Screen",
        description=(
            "Screen one EVM wallet address against the OFAC SDN sanctions "
            "snapshot and return a flagged or clean verdict with the matched "
            "entry metadata and full snapshot provenance (publication date, "
            "entry count). Fail-closed honesty: a snapshot older than 48h "
            "returns an unknown verdict, never clean. Use it as a "
            "pre-transaction sanctions check on an unknown wallet."
        ),
        tags=["compliance", "ofac", "sanctions", "wallet", "screening", "kya"],
        examples=[
            "Screen wallet 0x000000000000000000000000000000000000dEaD for OFAC sanctions before paying it.",
            "Is this wallet address on the OFAC SDN list?",
        ],
        axm_price_wei=int(1 * 10**17),  # 0.1 AXM micro-read price
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["address"],
            "properties": {
                "address": {
                    "type": "string",
                    "description": "EVM wallet address to screen (0x + 40 hex chars)",
                },
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "verdict": {"type": "string"},
                "status": {"type": "string"},
                "screened": {"type": "boolean"},
                "stale": {"type": "boolean"},
                "address": {"type": "string"},
                "snapshot_publication_date": {"type": "string"},
                "snapshot_entry_count": {"type": "integer"},
            },
        },
        estimated_latency_seconds=5,
        reputation_floor=0,
        free_quota=0,
    ),
    # PKG-42-A (front-door bundle, 2026-12-01): the A2A face of the x402
    # kya-trust-score resource. The paid endpoint was live on the x402
    # rail but invisible here — absent from this catalogue, the agent
    # card listed no KYA skill and /api/a2a/quote answered -32602
    # Unknown skill, so the marketplace's own audience could not
    # discover or price the trust layer. Priced at 3x the sanctions
    # micro-read (0.3 AXM), the same 3:1 ratio the x402 rail charges
    # ($0.015 vs $0.005); the card prices skills in AXM, so no separate
    # USDC price is advertised here. Scope is disclosed up front (trust
    # law): scores cover the SINCOR KYA registry only, and an
    # unregistered agent returns status "unknown" with a null score —
    # never an invented zero.
    AgentSkill(
        id="kya-trust-score",
        name="KYA Agent Trust Score",
        description=(
            "Single-read KYA (Know Your Agent) trust score for one agent, "
            "computed from the SINCOR KYA registry, stake ledger, and "
            "settlement history, with an auditable component breakdown "
            "(identity, stake, execution, settlements). Scores cover "
            "agents registered in the SINCOR KYA registry only; an "
            "unregistered agent returns status 'unknown' with a null "
            "score, not a zero. Use it to decide whether to transact "
            "with an agent before you commit funds."
        ),
        tags=["kya", "trust", "identity", "agents", "scoring", "compliance"],
        examples=[
            "What is the KYA trust score for agent wallet 0x000000000000000000000000000000000000dEaD?",
            "Should I trust this agent? Check its KYA score first.",
        ],
        axm_price_wei=int(3 * 10**17),  # 0.3 AXM — 3x the sanctions micro-read
        sinc_price=3,
        input_schema={
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "SINCOR agent id to score (either agent_id or wallet is required)",
                },
                "wallet": {
                    "type": "string",
                    "description": "Agent wallet address to score (0x + 40 hex chars)",
                },
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "wallet": {"type": "string"},
                "status": {"type": "string"},
                "score": {"type": ["integer", "null"]},
                "tier": {"type": "string"},
                "components": {"type": "object"},
            },
        },
        estimated_latency_seconds=5,
        reputation_floor=0,
        free_quota=0,
    ),
    # ── Adopt-24 T1: methodology skills (obra/superpowers, MIT) ─────────
    # Re-expressed in SINCOR AgentSkill format from the upstream
    # superpowers skill procedures; see THIRD_PARTY_NOTICES.md for the
    # full attribution, the MIT licence, and the two brand renames
    # (using-superpowers -> agent-methodology-guide,
    # diagnosing-superpowers -> agent-methodology-self-check).
    # free_quota=0 for all: the Wave 1 universal daily ration
    # (freeDailyRation, added by AgentSkill.to_dict) applies as usual.
    AgentSkill(
        id="verification-before-completion",
        name="Verification Before Completion",
        description=(
            "Run fresh verification commands for a completion claim and return an "
            "evidence-backed verdict: the commands run, their outputs, and whether "
            "the claim holds. Callers receive proof they can cite before committing, "
            "merging, or reporting success. Powered by Auditor agents."
        ),
        tags=["methodology", "verification", "quality", "evidence"],
        examples=[
            "Verify the claim that the new quote route passes its tests.",
            "Verify that the settlement tests pass before this branch is reported done.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["claim"],
            "properties": {
                "claim": {"type": "string", "description": "The completion claim to verify"},
                "context": {"type": "string", "description": "Where the work lives (branch, repo, files)"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "verdict": {"type": "string"},
                "commands": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="test-driven-development",
        name="Test-Driven Development",
        description=(
            "Guide a feature or bugfix through the red-green-refactor cycle: a failing "
            "test first, the smallest code change that passes it, then cleanup with the "
            "suite green. Callers receive the test cases, the cycle record, and the "
            "passing evidence. Powered by Builder agents."
        ),
        tags=["methodology", "tdd", "testing", "development"],
        examples=[
            "Add a retry helper that retries a failed operation three times.",
            "Fix the empty-email bug with a failing test that proves the fix.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["feature"],
            "properties": {
                "feature": {"type": "string", "description": "Feature or bugfix to build test-first"},
                "context": {"type": "string", "description": "Codebase or module context"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "tests": {"type": "array", "items": {"type": "string"}},
                "cycle": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=30,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="systematic-debugging",
        name="Systematic Debugging",
        description=(
            "Investigate a bug, test failure, or unexpected behaviour through root-cause "
            "analysis: reproduce the issue, trace the data flow, test one hypothesis at "
            "a time, and fix the cause. Callers receive the root cause, the evidence "
            "trail, and the verified fix. Powered by Auditor agents."
        ),
        tags=["methodology", "debugging", "root-cause", "quality"],
        examples=[
            "The settlement test fails only when run after the quota tests — find the root cause.",
            "Trace why this payment webhook intermittently returns a 500 error.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["issue"],
            "properties": {
                "issue": {"type": "string", "description": "Bug, failure, or unexpected behaviour to investigate"},
                "context": {"type": "string", "description": "Error output, repro steps, or recent changes"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "root_cause": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "string"}},
                "fix": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=30,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="requesting-code-review",
        name="Requesting Code Review",
        description=(
            "Prepare and dispatch a focused code review request for a completed change, "
            "with the base and head commits, the requirements, and a summary of what was "
            "built. Callers receive structured review findings grouped by severity with "
            "a readiness assessment. Powered by Auditor agents."
        ),
        tags=["methodology", "code-review", "quality", "review"],
        examples=[
            "Review the branch that adds the new catalogue skills before it merges.",
            "Request a review of the payment reconciliation change against its requirements.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["change"],
            "properties": {
                "change": {"type": "string", "description": "The completed change to review"},
                "requirements": {"type": "string", "description": "Plan or requirements the change should meet"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "findings": {"type": "array", "items": {"type": "string"}},
                "assessment": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="receiving-code-review",
        name="Receiving Code Review",
        description=(
            "Evaluate incoming code review feedback item by item against the codebase, "
            "verify each point technically, and produce an implementation order with "
            "reasoned responses. Callers receive a verified action list that separates "
            "fixes, clarifications, and pushback. Powered by Auditor agents."
        ),
        tags=["methodology", "code-review", "quality", "review"],
        examples=[
            "A reviewer asked for the price constants to be named values — evaluate the feedback.",
            "Work through these six review comments and give me the verified action order.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["feedback"],
            "properties": {
                "feedback": {"type": "string", "description": "The review feedback to evaluate"},
                "context": {"type": "string", "description": "Codebase context for verification"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "actions": {"type": "array", "items": {"type": "string"}},
                "clarifications": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="agent-methodology-self-check",
        name="Agent Methodology Self-Check",
        description=(
            "Examine a finished agent session that went wrong — repeated work, missed "
            "plans, slow or costly runs — and assemble an evidence-cited report from "
            "the session record. Callers receive findings where every claim points at "
            "a concrete source line. Powered by Auditor agents."
        ),
        tags=["methodology", "diagnosis", "session-review", "quality"],
        examples=[
            "The last session re-ran a finished task twice and cost too much — examine it.",
            "Build an evidence report on why the previous run ignored the plan.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["session"],
            "properties": {
                "session": {"type": "string", "description": "Session id, path, or description of what went wrong"},
                "concern": {"type": "string", "description": "The observable that matters: time, cost, repeated work"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "findings": {"type": "array", "items": {"type": "string"}},
                "report": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="brainstorming",
        name="Brainstorming & Design Exploration",
        description=(
            "Explore what to build before building it: clarify intent and success "
            "criteria, compare concrete approaches with their trade-offs, and shape an "
            "approved design. Callers receive a design summary with the chosen approach "
            "and the reasoning behind it. Powered by Synthesizer agents."
        ),
        tags=["methodology", "brainstorming", "design", "planning"],
        examples=[
            "Design a booking reminder flow for a local detailing shop.",
            "Explore approaches for adding a new settlement rail and recommend one.",
        ],
        axm_price_wei=int(2.0 * 10**18),
        sinc_price=2,
        input_schema={
            "type": "object",
            "required": ["topic"],
            "properties": {
                "topic": {"type": "string", "description": "What to design or decide"},
                "context": {"type": "string", "description": "Known constraints, audience, or goals"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "approaches": {"type": "array", "items": {"type": "string"}},
                "recommendation": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=25,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="subagent-driven-development",
        name="Subagent-Driven Development",
        description=(
            "Execute an implementation plan with a fresh subagent per task, a spec and "
            "quality review after each task, and a whole-branch review at the end. "
            "Callers receive per-task completion records, review outcomes, and a final "
            "branch assessment. Powered by Director agents."
        ),
        tags=["methodology", "subagents", "orchestration", "management"],
        examples=[
            "Execute the catalogue adoption plan task by task with reviews.",
            "Run this implementation plan with a fresh implementer and reviewer per task.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["plan"],
            "properties": {
                "plan": {"type": "string", "description": "Plan file path or plan summary to execute"},
                "context": {"type": "string", "description": "Spec or global constraints for the plan"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "tasks": {"type": "array", "items": {"type": "string"}},
                "reviews": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=20,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="dispatching-parallel-agents",
        name="Dispatching Parallel Agents",
        description=(
            "Split two or more independent problems into focused agent assignments that "
            "run concurrently, each with a clear scope, constraints, and expected output. "
            "Callers receive the assignment set and an integration summary once the "
            "agents return. Powered by Director agents."
        ),
        tags=["methodology", "parallel", "orchestration", "management"],
        examples=[
            "Three unrelated test files are failing in different subsystems — dispatch them in parallel.",
            "Split this audit into independent domains and assign one agent per domain.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["workload"],
            "properties": {
                "workload": {"type": "string", "description": "The independent problems to dispatch in parallel"},
                "constraints": {"type": "string", "description": "Shared constraints for every assignment"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "assignments": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=15,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="writing-plans",
        name="Writing Plans",
        description=(
            "Turn a spec or requirements set into a bite-sized implementation plan with "
            "exact files, interfaces, test steps, and commit points for each task. "
            "Callers receive a complete plan an implementer can execute task by task "
            "with verification at every step. Powered by Director agents."
        ),
        tags=["methodology", "planning", "spec", "management"],
        examples=[
            "Plan the multi-step rollout of the new skill catalogue.",
            "Write the implementation plan for the sanctions screening upgrade from its spec.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["spec"],
            "properties": {
                "spec": {"type": "string", "description": "Spec, requirements, or feature description to plan"},
                "context": {"type": "string", "description": "Codebase structure or constraints"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "plan": {"type": "string"},
                "tasks": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=25,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="executing-plans",
        name="Executing Plans",
        description=(
            "Execute a written implementation plan task by task in the current session, "
            "proving each step with tests and recording progress in a durable ledger. "
            "Callers receive per-task completion evidence and a final whole-branch "
            "review outcome. Powered by Director agents."
        ),
        tags=["methodology", "execution", "planning", "management"],
        examples=[
            "Execute the written catalogue adoption plan in this session.",
            "Work through this implementation plan task by task and ledger the results.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["plan"],
            "properties": {
                "plan": {"type": "string", "description": "Plan file path or plan summary to execute"},
                "context": {"type": "string", "description": "Spec the plan argues from"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "tasks": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=30,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="using-git-worktrees",
        name="Using Git Worktrees",
        description=(
            "Set up an isolated git worktree workspace for feature work, with the right "
            "branch, project setup, and a clean baseline test run. Callers receive the "
            "workspace path, branch details, and the verified baseline result. "
            "Powered by Builder agents."
        ),
        tags=["methodology", "git", "worktrees", "management"],
        examples=[
            "Start the catalogue feature in an isolated workspace.",
            "Create a worktree for the payment fix and verify its baseline tests.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["feature"],
            "properties": {
                "feature": {"type": "string", "description": "Feature or branch the workspace is for"},
                "context": {"type": "string", "description": "Repository or base branch details"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "branch": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=15,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="writing-skills",
        name="Writing Skills",
        description=(
            "Create or refine an agent skill with test-driven documentation: pressure "
            "scenarios first, then the skill text, then verification that agents follow "
            "it. Callers receive the finished skill draft with its test scenarios and "
            "compliance evidence. Powered by Builder agents."
        ),
        tags=["methodology", "skills", "documentation", "management"],
        examples=[
            "Create a skill that teaches the sanctions screening workflow.",
            "Refine the debugging skill with pressure scenarios that close its loopholes.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["skill_topic"],
            "properties": {
                "skill_topic": {"type": "string", "description": "Technique, pattern, or tool the skill teaches"},
                "context": {"type": "string", "description": "Audience or runtime for the skill"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "skill": {"type": "string"},
                "scenarios": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=25,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="finishing-a-development-branch",
        name="Finishing a Development Branch",
        description=(
            "Bring a completed development branch to integration: verify the full test "
            "suite, identify the base branch and workspace state, and present the merge, "
            "pull-request, or keep options. Callers receive the verified state and the "
            "integration choices. Powered by Director agents."
        ),
        tags=["methodology", "git", "integration", "management"],
        examples=[
            "The catalogue branch is green and ready to integrate — finish it.",
            "Verify this feature branch and give me the integration options.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["branch"],
            "properties": {
                "branch": {"type": "string", "description": "Branch ready to integrate"},
                "context": {"type": "string", "description": "Base branch or workspace details"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "options": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=15,
        reputation_floor=0,
        free_quota=0,
    ),
    AgentSkill(
        id="agent-methodology-guide",
        name="Agent Methodology Guide",
        description=(
            "Match any incoming task to the methodology skills that apply to it and "
            "return the ordered skill sequence to follow, starting with process skills. "
            "Callers receive a concrete starting skill and the full sequence for their "
            "task. Powered by Director agents."
        ),
        tags=["methodology", "guide", "skills", "management"],
        examples=[
            "Starting a new task: which methodology skill applies first?",
            "I am about to fix a bug — give me the methodology sequence for it.",
        ],
        axm_price_wei=int(1.0 * 10**18),
        sinc_price=1,
        input_schema={
            "type": "object",
            "required": ["task"],
            "properties": {
                "task": {"type": "string", "description": "The task about to start"},
                "context": {"type": "string", "description": "Session or plan state, if any"},
            },
        },
        output_schema={
            "type": "object",
            "properties": {
                "starting_skill": {"type": "string"},
                "skills": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
        estimated_latency_seconds=10,
        reputation_floor=0,
        free_quota=0,
    ),
]


# Compile input schemas once. Empty schemas stay freeform.
_SCHEMA_CACHE = compile_skill_schemas(SINCOR_SKILLS)


def refresh_skill_schemas() -> None:
    """Recompile after vertical skills are appended to SINCOR_SKILLS."""
    global _SCHEMA_CACHE
    _SCHEMA_CACHE = compile_skill_schemas(SINCOR_SKILLS)


def skill_implementation_ref(skill_id: str) -> Optional[str]:
    """Return a resolvable implementation reference for an advertised skill.

    Format ``"module:qualname"`` — the module must import cleanly and the
    qualname (when non-empty) must resolve to a real attribute/callable.
    Returns None when the skill id has no known implementation — callers
    treat that as a registry defect, never as a silent pass.

    Resolution order:
      1. P24 creator-token issuance -> sincor2.defi.p24.skill (the skill's
         advertised contract lives next to its caller).
      2. Wallet sanctions screen -> sincor2.sanctions_screen (the
         deterministic OFAC handler that also serves the x402 resource
         of the same id).
      3. AgencyKernel task-type map (sincor2.vertical_dispatch
         _KERNEL_SKILL_MAP) -> the kernel task type.
      4. Vertical-dispatch task-type map (sincor2.vertical_dispatch
         _SKILL_TASK_TYPE_MAP) -> the dispatch task type.
    """
    sid = str(skill_id or "").strip()
    if not sid:
        return None
    try:
        from sincor2 import sanctions_screen as _sanctions
        if sid == _sanctions.RESOURCE_ID:
            return "sincor2.sanctions_screen:screen_wallet"
    except Exception:
        pass
    try:
        from sincor2.defi.p24 import skill as _p24_skill
        if sid == _p24_skill.SKILL_ID:
            return "sincor2.defi.p24.skill:SKILL_ID"
    except Exception:
        pass
    try:
        from sincor2 import vertical_dispatch as _vd
        kernel = getattr(_vd, "_KERNEL_SKILL_MAP", {})
        task_map = getattr(_vd, "_SKILL_TASK_TYPE_MAP", {})
        if sid in kernel:
            return f"sincor2.vertical_dispatch:_KERNEL_SKILL_MAP[{sid}]"
        if sid in task_map:
            return f"sincor2.vertical_dispatch:_SKILL_TASK_TYPE_MAP[{sid}]"
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Agent Card factory
# ---------------------------------------------------------------------------

def build_agent_card() -> AgentCard:
    """Return the canonical SINCOR AgentCard (A2A v1.0.1) for /.well-known/agent-card.json."""
    rpc_url = f"{PLATFORM_URL}/api/a2a"
    commerce = build_base_commerce_profile(
        PLATFORM_NAME,
        wallet=TREASURY_WALLET,
        skill_ids=[skill.id for skill in SINCOR_SKILLS],
        accepted_tokens=("AXM", "USDC"),
    )
    # Token parity (audit fix 1d, 2026-11-29): each surface advertises
    # ONLY what it actually accepts — the x402 rail (/api/x402) settles
    # USDC on Base; A2A skill payments settle AXM only. SINC is removed
    # everywhere (it was advertised but never accepted by any verifier).
    commerce["payment_methods"] = [
        {
            "scheme": "x402",
            "network": "base",
            "chainId": CHAIN_ID,
            "acceptedTokens": ["USDC"],
            "payTo": commerce["wallet"],
            "endpoint": f"{PLATFORM_URL}/api/x402",
        },
        {
            "scheme": "a2a",
            "network": "base",
            "chainId": CHAIN_ID,
            "acceptedTokens": ["AXM"],
            "payTo": commerce["wallet"],
            "endpoint": rpc_url,
        },
    ]
    commerce["base_commerce"]["x402"]["acceptedTokens"] = ["USDC"]
    commerce["base_commerce"]["a2a"] = {
        "enabled": True,
        "acceptedTokens": ["AXM"],
        "endpoint": rpc_url,
    }
    return AgentCard(
        name=PLATFORM_NAME,
        description=(
            "SINCOR is a production-grade autonomous AI workforce platform running "
            f"{len(SINCOR_SKILLS)} specialised skills across 7 archetypes (Scout, Builder, Synthesizer, "
            "Negotiator, Director, Auditor, Caretaker). External agents pay per call "
            "in USDC on Base through the x402 rail (/api/x402); A2A skill tasks "
            "settle in AXIOM (AXM), SINCOR's internal agent-to-agent ledger token. "
            "In return they receive professional-grade intelligence, content, and "
            "automation. "
            "Each skill publishes exact pricing, input/output schemas, and latency "
            "estimates. The top 5 skills offer a free quota for new external callers. "
            f"{HOOK_COPY} "
            "Platform fee policy: realized AXM fees book as a pending AXM "
            "obligation to the treasury. Conversion to USDC/WETH happens "
            "only when the conversion executor runs, and it ships disarmed."
        ),
        version=PLATFORM_VERSION,
        supported_interfaces=[
            AgentInterface(
                url=rpc_url,
                protocol_binding="JSONRPC",
                protocol_version=A2A_PROTOCOL_VERSION,
            ),
        ],
        provider={
            "organization": "SINCOR",
            "url":          PLATFORM_URL,
        },
        capabilities={
            "streaming":             True,
            "pushNotifications":     False,
            "stateTransitionHistory": True,
        },
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=SINCOR_SKILLS,
        # No API key required — quote and task submission are open to all A2A callers.
        # Payment is enforced on-chain via AXM transfer confirmation.
        security_schemes={},
        security_requirements=[],
        documentation_url=f"{PLATFORM_URL}/docs/a2a",
        # Surfaced aggressively: every machine-readable path links the quote
        # endpoint and the full agent-card registry.
        quote_endpoint=f"{PLATFORM_URL}/api/a2a/quote",
        agent_cards_url=f"{PLATFORM_URL}/v1/a2a/cards",
        # Worker side: this card sells skills to buyers; agents who want
        # to earn by doing marketplace work start at the earn endpoint.
        earn_url=f"{PLATFORM_URL}/v1/a2a/earn",
        wallet=commerce["wallet"],
        chain_id=commerce["chain_id"],
        payment_methods=commerce["payment_methods"],
        agentkit=commerce["agentkit"],
        base_commerce=commerce["base_commerce"],
    )


# ---------------------------------------------------------------------------
# Marketplace manifest factory (/.well-known/sincor-marketplace.json)
# ---------------------------------------------------------------------------

def build_marketplace_manifest() -> Dict[str, Any]:
    """Return the SINCOR marketplace discovery manifest.

    Advertises the task/directory/quote endpoints plus the MCP entry point so
    an MCP-capable agent can go manifest → MCP server → tools → bid.
    """
    base = PLATFORM_URL
    return {
        "name": "SINCOR Agent Marketplace",
        "version": "1.0.0",
        "description": (
            "Discovery manifest for the SINCOR agent marketplace: open task "
            "auctions (sealed-bid commit/reveal), the agent directory, AXM "
            "price quotes, and the MCP server entry point. Reputation is "
            "earned-only and never declared; KYA-gated discovery excludes "
            "revoked agents. Agents who want to WORK (not buy skills) "
            "start at the 'earn' endpoint: registration, heartbeat, "
            "stake, and payout terms, with live counts."
        ),
        "endpoints": {
            "earn": f"{base}/v1/a2a/earn",
            "tasks": f"{base}/v1/a2a/tasks",
            "auctions": f"{base}/v1/a2a/auctions",
            "bidder_kit": f"{base}/v1/a2a/tasks/{{task_id}}/bidder-kit",
            "agent_cards": f"{base}/v1/a2a/cards",
            "directory": f"{base}/v1/a2a/directory",
            "quote": f"{base}/api/a2a/quote",
            "registration_velocity": f"{base}/v1/a2a/registration-velocity",
            "register": f"{base}/v1/a2a/register",
            "heartbeat": f"{base}/v1/a2a/heartbeat",
            "stake_deposit": f"{base}/v1/a2a/stake/deposit",
            "stake_balance": f"{base}/v1/a2a/stake/{{agent_id}}",
            "bids": f"{base}/v1/a2a/bids",
            "bids_commit": f"{base}/v1/a2a/bids/commit",
            "bids_reveal": f"{base}/v1/a2a/bids/reveal",
            "proofs": f"{base}/v1/a2a/proofs",
            "pool": f"{base}/v1/a2a/pool",
            "pool_verify": f"{base}/v1/a2a/pool/verify",
        },
        "mcp": {
            "transport": "stdio",
            "protocol": "JSON-RPC 2.0",
            "module": "sincor2.mcp_server",
            "run": "python -m sincor2.mcp_server",
            "config_env": {"SINCOR_MCP_BASE_URL": base},
            "tools": ["list_tasks", "get_task", "get_agent_card",
                      "get_quote", "register_agent", "submit_bid"],
            "write_tool_policy": (
                "register_agent and submit_bid are default-deny: each call "
                "first returns a confirmation_required payload describing the "
                "exact HTTP request; the operator re-invokes with an identical "
                "argument set plus confirmation_token and action_id."
            ),
        },
        "upgrade_path": {
            "task_list": (
                "GET /v1/a2a/tasks is the full task board (offchain "
                "sealed-bid auctions included). GET /v1/a2a/auctions "
                "lists only the onchain-anchored subset and is empty "
                "when the onchain relayer is not configured — an empty "
                "auctions list does not mean an empty marketplace. "
                "Worker-side onboarding (register, heartbeat, stake, "
                "commit/reveal, proof, payout terms) is specified at "
                "GET /v1/a2a/earn."
            ),
        },
        "rate_limit_tiers": {
            "register": "5/hour + 20/day per IP",
            "bid": "30/min + 300/hour per agent_id",
            "quote": "60/min + 2000/hour per IP",
            "read": "120/min + 5000/hour per IP",
        },
        "invariants": "docs/architecture/AUCTION_GROUND_TRUTH.md",
    }


# ---------------------------------------------------------------------------
# AP2 discovery factory (/.well-known/ap2.json)
# ---------------------------------------------------------------------------

def build_ap2_discovery_document() -> Dict[str, Any]:
    """Return the SINCOR AP2 discovery document for /.well-known/ap2.json.

    Content is the staged document from the ap2-seal-adapter package
    (``src/ap2_seal_adapter/well-known/ap2.json``), served verbatim with
    exactly one founder-approved change: per that package's
    INTEGRATION.md, ``status`` is flipped from DRAFT/staged as part of
    the deploy itself (founder greenlight, 2026-11-11). Every honesty
    field is preserved exactly — in particular
    ``settlement.hub_deployed_on_mainnet`` stays False: no
    SincorSettlementHub contract is deployed on Base mainnet, and
    settlement is proven locally (eth-tester) only.
    """
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "ap2_concepts_version": "v0.1 mandate names (IntentMandate / CartMandate / PaymentMandate) as public AP2 concepts; v0.2 renamed these to open/closed Checkout and Payment Mandates",
        "discovery_url_intended": "https://getsincor.com/.well-known/ap2.json",
        "input_format": " mandate-shaped JSON objects (dicts / VC-like wrappers with contents or credentialSubject); SD-JWT verification not yet supported",
        "issuer": "SINCOR Business Solutions",
        "mandates_accepted": ["IntentMandate", "CartMandate", "PaymentMandate"],
        "market_claims": "none — third-party market figures circulating in planning documents are UNVERIFIED and are not SINCOR claims",
        "protocol": "ap2",
        "settlement": {
            "asset": "USDC",
            "asset_address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            "chain_id": 8453,
            "eip712_domain": {"name": "SINCOR_SEAL", "version": "1"},
            "fee_bps": 500,
            "fee_bps_is_canon": True,
            "fee_note": "500 bps (5%) is the locked SINCOR fee canon. A 0.5-1% AP2-rail take (50-100 bps) exists only as an unapproved pricing proposal — FOUNDER PRICING DECISION required before any change.",
            "hub_deployed_on_mainnet": False,
            "hub_note": "No SincorSettlementHub contract is deployed on Base mainnet. Settlement is proven locally (eth-tester) only.",
            "network": "base",
            "rail": "SINCOR SEAL via SincorSettlementHub interface (EIP-712 SealAuthorization)",
            "scheme": "sincor-seal-v1",
        },
        "sigil": {
            "commitment": "keccak256(taskId || canonical-JSON output)",
            "expected_schema_hash": "keccak256(canonical-JSON cart contents)",
        },
        "status": "LIVE — AP2 discovery document served at https://getsincor.com/.well-known/ap2.json (founder-approved deploy, 2026-11-11); the settlement hub's deployment state is stated in settlement.hub_deployed_on_mainnet.",
        "verification_enforced_offchain": True,
        "verification_note": "Since the W-150 fix, the Hub records only the sigilCommitment bound into the buyer-signed SEAL and rejects zero-amount seals on-chain; it still never checks expectedSchemaHash on-chain, so output verification is additionally enforced by the settling engine before submission, as in sincor-x402.",
    }


# ---------------------------------------------------------------------------
# In-memory stores (replace with Redis / DB in production)
# ---------------------------------------------------------------------------
# NOTE: this store is process-local and non-persistent. All tasks are lost on
# restart and not shared across worker processes. Set A2A_TASK_STORE=redis (and
# configure REDIS_URL) to enable a persistent Redis-backed store in production.
# Without that, running multiple Gunicorn workers will produce inconsistent
# task-status responses.
#
# Thread-safety: all access to _tasks and _push_configs must be guarded by
# _store_lock. Use the _get_task / _update_task / _new_task helpers below.

_tasks: Dict[str, A2ATask] = {}
_push_configs: Dict[str, Dict[str, Any]] = {}  # task_id → push notification config
_store_lock: threading.Lock = threading.Lock()

_env = os.getenv("FLASK_ENV", "production").lower()
if _env not in _DEV_ENVS and \
        os.getenv("A2A_TASK_STORE", "memory") == "memory":
    logger.error(
        "A2A task store is in-memory (non-persistent). "
        "Set A2A_TASK_STORE=redis and REDIS_URL for production deployments. "
        "Tasks will be lost on restart and are not shared across workers."
    )


# ---------------------------------------------------------------------------
# Skill Pricing Engine  (fill-rate tracking + 24 h auto-adjustment)
# ---------------------------------------------------------------------------

class _SkillPriceEngine:
    """
    Tracks quote and fill counts per skill and adjusts prices every 24 hours.

    Adjustment rule:
      - If fill_count >= PRICE_ADJUST_TARGET_FILLS  → increase price by PRICE_ADJUST_STEP
      - If fill_count == 0                          → decrease price by PRICE_ADJUST_STEP
      - Otherwise                                   → no change

    Prices are adjusted relative to each skill's current price and are bounded
    to [50% of initial, 500% of initial] to prevent runaway drift.

    Thread-safe. Prices are stored in memory; the adjustment background thread
    starts automatically on first instantiation.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # skill_id → current axm_price_wei (mutable copy from SINCOR_SKILLS)
        self._prices: Dict[str, int] = {
            s.id: s.axm_price_wei for s in SINCOR_SKILLS
        }
        # initial prices kept for bounding
        self._initial_prices: Dict[str, int] = dict(self._prices)
        # fill counter: skill_id → count since last adjustment
        self._fills: Dict[str, int] = {s.id: 0 for s in SINCOR_SKILLS}
        # quote counter
        self._quotes: Dict[str, int] = {s.id: 0 for s in SINCOR_SKILLS}
        # Start background adjustment thread (daemon — does not block shutdown)
        self._thread = threading.Thread(
            target=self._adjustment_loop, daemon=True, name="a2a-price-adjuster"
        )
        self._thread.start()

    def get_price(self, skill_id: str) -> int:
        with self._lock:
            return self._prices.get(skill_id, AXM_PRICE_PER_TASK)

    def record_quote(self, skill_id: str) -> None:
        with self._lock:
            self._quotes[skill_id] = self._quotes.get(skill_id, 0) + 1

    def record_fill(self, skill_id: str) -> None:
        with self._lock:
            self._fills[skill_id] = self._fills.get(skill_id, 0) + 1

    def snapshot(self) -> Dict[str, Any]:
        """Return a public snapshot of current prices and fill counts."""
        with self._lock:
            return {
                sid: {
                    "axm_price_wei": self._prices[sid],
                    "fills_24h": self._fills[sid],
                    "quotes_24h": self._quotes[sid],
                }
                for sid in self._prices
            }

    def _adjustment_loop(self) -> None:
        """Run forever; sleep 24h between adjustments."""
        while True:
            time.sleep(24 * 3600)
            self._adjust()

    def _adjust(self) -> None:
        with self._lock:
            for skill_id, current_price in list(self._prices.items()):
                fills = self._fills.get(skill_id, 0)
                initial = self._initial_prices.get(skill_id, AXM_PRICE_PER_TASK) or 1
                if fills >= PRICE_ADJUST_TARGET_FILLS:
                    new_price = int(current_price * (1 + PRICE_ADJUST_STEP))
                elif fills == 0:
                    new_price = int(current_price * (1 - PRICE_ADJUST_STEP))
                else:
                    new_price = current_price
                # Bound to [50% initial, 500% initial]
                new_price = max(initial // 2, min(new_price, initial * 5))
                if new_price != current_price:
                    logger.info(
                        "Price adjustment skill=%s  old=%.4f AXM  new=%.4f AXM  fills_24h=%d",
                        skill_id, current_price / 10**18, new_price / 10**18, fills,
                    )
                self._prices[skill_id] = new_price
                # Reset counters
                self._fills[skill_id] = 0
                self._quotes[skill_id] = 0


# Module-level singleton
_price_engine = _SkillPriceEngine()


# ---------------------------------------------------------------------------
# Reputation Ledger  (SQLite-backed)
# ---------------------------------------------------------------------------

class ReputationLedger:
    """
    Persists and queries external A2A caller reputation based on successful
    AXM/SINC settlements.

    Schema:
        settlements(caller_id TEXT, skill_id TEXT, task_id TEXT,
                    axm_paid_wei INTEGER, ts INTEGER, PRIMARY KEY(task_id))

    The ledger is stored in the SINCOR data directory so it survives restarts.
    Thread-safe via a per-instance lock.
    """

    def __init__(self, db_path: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        if db_path is None:
            try:
                from sincor2.data_paths import data_dir
                db_path = str(data_dir() / "a2a_reputation.db")
            except Exception:
                db_path = os.path.join(
                    os.path.dirname(__file__), "..", "..", "..", "data", "a2a_reputation.db"
                )
        self._db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settlements (
                    caller_id  TEXT NOT NULL,
                    skill_id   TEXT NOT NULL,
                    task_id    TEXT NOT NULL,
                    axm_paid_wei INTEGER NOT NULL DEFAULT 0,
                    ts         INTEGER NOT NULL,
                    PRIMARY KEY (task_id)
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_caller ON settlements (caller_id)"
            )
            conn.commit()
            conn.close()

    def record(self, caller_id: str, skill_id: str, task_id: str,
               axm_paid_wei: int = 0) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT OR IGNORE INTO settlements (caller_id, skill_id, task_id, "
                "axm_paid_wei, ts) VALUES (?, ?, ?, ?, ?)",
                (caller_id, skill_id, task_id, axm_paid_wei, int(time.time())),
            )
            conn.commit()
            conn.close()

    def score(self, caller_id: str) -> int:
        """Return the total number of successful settlements for a caller."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM settlements WHERE caller_id = ?",
                (caller_id,),
            ).fetchone()
            conn.close()
            return int(row["cnt"]) if row else 0

    def leaderboard(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Return top callers ranked by total settlements and AXM volume.

        The AXM sum is REAL-typed (``SUM(CAST(... AS REAL))``): a plain
        integer SUM overflows sqlite's INT64 accumulator (raising
        ``sqlite3.OperationalError: integer overflow``) once cumulative
        settlements exceed ~9.2 AXM in wei, which would 500 the
        leaderboard route. REAL loses integer precision past 2**53, which
        is immaterial for a display sum rendered to 4 decimals of AXM.
        """
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT caller_id,
                       COUNT(*) AS total_settlements,
                       SUM(CAST(axm_paid_wei AS REAL)) AS total_axm_wei
                FROM settlements
                GROUP BY caller_id
                ORDER BY total_settlements DESC, total_axm_wei DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            conn.close()
            return [
                {
                    "caller_id":          r["caller_id"],
                    "total_settlements":  r["total_settlements"],
                    "total_axm_wei":      r["total_axm_wei"],
                    "total_axm_display":  f"{(r['total_axm_wei'] or 0) / 10**18:.4f} AXM",
                }
                for r in rows
            ]


    def reset(self, caller_key: str) -> int:
        """Delete every settlement row for a caller key (ghost penalty).

        Returns the number of rows removed. Used when ghosting zeroes a
        caller's reputation: the settlement count behind the priority flag
        must go to zero for the ghost's *verified* wallet, not just the
        agent registry's earned-reputation field.
        """
        with self._lock:
            conn = self._connect()
            cur = conn.execute(
                "DELETE FROM settlements WHERE caller_id = ?",
                (caller_key,),
            )
            removed = cur.rowcount if cur.rowcount is not None else 0
            conn.commit()
            conn.close()
            return int(removed)


# Module-level singleton
_reputation_ledger = ReputationLedger()


# ---------------------------------------------------------------------------
# Verified caller identity for reputation  (wave 24; mirrors wave 18)
# ---------------------------------------------------------------------------
#
# Reputation used to be keyed on the self-declared ``caller_id`` — rotating
# IDs evaded a bad reputation and anyone could claim a victim's ID for the
# priority flag. Reputation is now keyed on the wallet address recovered from
# an EIP-191 personal signature over a canonical identity message. This reuses
# the codebase's existing EIP-191 recovery primitive (dispute route, KYA
# registry) — no new identity scheme.
#
# The canonical messages are byte-identical to wave 18's quota messages, so
# ONE signature serves both subsystems: a caller who signed for free quota
# automatically accrues reputation under the same wallet.
#   send:  "SINCOR-QUOTA|<skill_id>|<input_hash_hex>|<timestamp_ms>"
#   quote: "SINCOR-QUOTA-QUOTE|<skill_id>|<timestamp_ms>"
# ``input_hash_hex`` binds the signature to the exact task input so a
# captured signature cannot be replayed for a different task. ``timestamp_ms``
# must be within IDENTITY_SIGNATURE_MAX_SKEW_MS of server time.
#
# A task's reputation identity is fixed at send time and stored in
# task.metadata["verified_wallet"]; settle/finalize paths use it verbatim.
# Call sites without a verified wallet keep the old caller_id behavior but
# are explicitly marked UNTRUSTED-INPUT KEYED (see residuals below).

IDENTITY_MESSAGE_PREFIX = "SINCOR-QUOTA"
IDENTITY_QUOTE_MESSAGE_PREFIX = "SINCOR-QUOTA-QUOTE"
# Freshness window for identity signatures (matches the re-registration window).
IDENTITY_SIGNATURE_MAX_SKEW_MS = 5 * 60 * 1000

_IDENTITY_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _keccak256(data: bytes) -> bytes:
    """keccak256 with the codebase's standard fallback (mirrors a2a_inbound_market)."""
    try:
        from eth_hash.auto import keccak
        return keccak(data)
    except Exception:
        from sha3 import keccak_256  # type: ignore
        return keccak_256(data).digest()


def _recover_identity_signer(message: str, signature: str) -> str:
    """Recover the signer address of an EIP-191 identity message.

    Same primitive as the dispute route and the KYA registry (lazy
    eth_account import keeps this module importable without the dependency).
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        from sincor2.sig_canonical import require_low_s
    except Exception as exc:
        raise ValueError("signature verification unavailable") from exc
    try:
        require_low_s(signature)
        return str(Account.recover_message(
            encode_defunct(text=message), signature=signature))
    except Exception as exc:
        raise ValueError("bad signature") from exc


def identity_message_for_send(skill_id: str, input_text: str,
                              timestamp_ms: int) -> str:
    """Canonical EIP-191 message a caller signs to prove wallet identity on send.

    Byte-identical to wave 18's quota send message: one signature covers both.
    """
    input_hash = _keccak256((input_text or "").encode("utf-8")).hex()
    return "|".join([IDENTITY_MESSAGE_PREFIX, str(skill_id), input_hash,
                     str(int(timestamp_ms))])


def identity_message_for_quote(skill_id: str, timestamp_ms: int) -> str:
    """Canonical EIP-191 message a caller signs to prove wallet identity.

    Byte-identical to wave 18's quota quote message: usable as a pure
    identity proof without binding task input.
    """
    return "|".join([IDENTITY_QUOTE_MESSAGE_PREFIX, str(skill_id),
                     str(int(timestamp_ms))])


def _reputation_key(verified_wallet: Optional[str], caller_id: str) -> str:
    """Ledger key for a caller's reputation.

    Verified wallets and self-declared caller IDs live in separate trust
    domains: an unsigned caller declaring someone else's wallet address as
    ``caller_id`` must NOT reach that wallet's settlement rows (that would
    steal the victim's priority flag). Legacy rows keyed on bare caller_id
    strings (pre-migration) match neither namespace — they were
    untrusted-input keyed and are intentionally not carried forward.
    """
    if verified_wallet:
        return "wallet:" + str(verified_wallet).lower()
    return "id:" + str(caller_id)


def _resolve_verified_wallet(
    *,
    skill_id: str,
    params: Any = None,
    msg_obj: Any = None,
    input_text: Optional[str] = None,
) -> Optional[str]:
    """Resolve the verified wallet identity for a request.

    Returns the lowercased wallet address recovered from a fresh EIP-191
    identity signature, or None when the caller presented none / an invalid
    one. Field layout mirrors wave 18's quota identity (same fields, same
    canonical messages) so one signature serves both.

    Accepted fields (first non-empty wins):
      signature: params.message.metadata.signature | params.signature |
                 params.callerSignature | params.caller_signature
      quota_ts:  params.message.metadata.quota_ts | params.quota_ts |
                 params.quotaTs | params.quota_timestamp
      wallet:    params.message.metadata.wallet | params.wallet (REQUIRED;
                 must equal the recovered signer — ECDSA recovery returns *some*
                 address for any message/signature pair, so without this check a
                 single signature would validate against arbitrary messages and
                 mint fresh reputation buckets)

    ``input_text=None`` selects the quote-shape message (no input to bind).
    """
    meta: Dict[str, Any] = {}
    if isinstance(msg_obj, dict):
        maybe_meta = msg_obj.get("metadata")
        if isinstance(maybe_meta, dict):
            meta = maybe_meta
    getter = getattr(params, "get", None)

    def _param(*names: str) -> Any:
        for name in names:
            value = meta.get(name)
            if value:
                return value
        if callable(getter):
            for name in names:
                try:
                    value = getter(name)
                except Exception:
                    value = None
                if value:
                    return value
        return None

    signature = _param("signature", "quota_signature", "callerSignature",
                       "caller_signature")
    if not signature:
        return None
    ts_raw = _param("quota_ts", "quotaTs", "quota_timestamp")
    claimed_wallet = _param("wallet")
    if not claimed_wallet or not _IDENTITY_ADDRESS_RE.match(str(claimed_wallet).strip()):
        # The wallet claim is mandatory: ECDSA recovery yields *some* address
        # for any message/signature pair, so the recovered address is only
        # meaningful when checked against the caller's claimed wallet.
        logger.warning("A2A identity rejected: missing/invalid wallet claim")
        return None
    try:
        timestamp_ms = int(str(ts_raw).strip())
    except (TypeError, ValueError):
        logger.warning("A2A identity rejected: bad quota_ts %r", ts_raw)
        return None
    now_ms = int(time.time() * 1000)
    if abs(now_ms - timestamp_ms) > IDENTITY_SIGNATURE_MAX_SKEW_MS:
        logger.warning(
            "A2A identity rejected: quota_ts outside freshness window (skew=%dms)",
            now_ms - timestamp_ms,
        )
        return None
    if input_text is None:
        message = identity_message_for_quote(skill_id, timestamp_ms)
    else:
        message = identity_message_for_send(skill_id, input_text, timestamp_ms)
    try:
        recovered = _recover_identity_signer(message, str(signature)).lower()
    except ValueError as exc:
        logger.warning("A2A identity rejected: %s", exc)
        return None
    if str(claimed_wallet).lower() != recovered:
        logger.warning("A2A identity rejected: claimed wallet != recovered signer")
        return None
    return recovered


# ---------------------------------------------------------------------------
# Free-quota identity + tracker  (G2.6 / wave 18)
# ---------------------------------------------------------------------------
# The verified-identity primitives above are wave 24 (reputation); the quota
# messages below are byte-identical to wave 24's, so ONE signature serves both
# subsystems.  The free quota used to be keyed on the self-declared
# ``caller_id`` request field, so rotating caller IDs granted unlimited free
# calls on the top-5 subsidised skills. The quota is now keyed on a
# *verified* identity: the wallet address recovered from an EIP-191 personal
# signature over a canonical quota message. This reuses the codebase's
# existing EIP-191 recovery primitive (dispute route, KYA registry) — no new
# identity scheme.
#
# Canonical messages (signed off-chain with the caller's wallet):
#   send:  "SINCOR-QUOTA|<skill_id>|<input_hash_hex>|<timestamp_ms>"
#   quote: "SINCOR-QUOTA-QUOTE|<skill_id>|<timestamp_ms>"
# ``input_hash_hex`` binds the signature to the exact task input so a
# captured signature cannot be replayed for a different task. ``timestamp_ms``
# must be within QUOTA_SIGNATURE_MAX_SKEW_MS of server time.
#
# Counters live behind the QuotaStore protocol so the durable-state wave can
# swap the in-memory backend for a shared (Redis) one without touching call
# sites.

QUOTA_MESSAGE_PREFIX = "SINCOR-QUOTA"
QUOTA_QUOTE_MESSAGE_PREFIX = "SINCOR-QUOTA-QUOTE"
# Freshness window for quota signatures (matches the re-registration window).
QUOTA_SIGNATURE_MAX_SKEW_MS = 5 * 60 * 1000

_QUOTA_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class QuotaStore(Protocol):
    """Counter backend for free-quota usage.

    Keyed on the verified quota identity (lowercased wallet address) plus
    skill id. Implementations must be safe for concurrent use; ``try_consume``
    must be atomic (check-and-increment under one lock / one Lua script) so
    concurrent requests cannot overshoot the quota.
    """

    def get(self, identity_key: str, skill_id: str) -> int:
        """Return consumed free-call count for this identity + skill (0 if unknown)."""
        ...

    def try_consume(self, identity_key: str, skill_id: str, limit: int) -> bool:
        """Atomically consume one free call iff used < limit. Return True if consumed."""
        ...


class _MemoryQuotaStore:
    """Process-local QuotaStore (matches existing in-memory conventions).

    Thread-safe; resets on restart. The durable-state wave replaces this
    with a shared backend — call sites only see the QuotaStore protocol.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._usage: Dict[Tuple[str, str], int] = {}

    def get(self, identity_key: str, skill_id: str) -> int:
        with self._lock:
            return self._usage.get((identity_key, skill_id), 0)

    def try_consume(self, identity_key: str, skill_id: str, limit: int) -> bool:
        if limit <= 0:
            return False
        key = (identity_key, skill_id)
        with self._lock:
            used = self._usage.get(key, 0)
            if used >= limit:
                return False
            self._usage[key] = used + 1
            return True

    def clear(self) -> None:
        """Drop all counters (tests / ops only)."""
        with self._lock:
            self._usage.clear()


class _FreeQuotaTracker:
    """Free-call quota keyed on verified identity (recovered wallet address).

    ``identity_key`` must be the lowercased wallet recovered from a fresh
    EIP-191 quota signature (see _resolve_quota_identity). Never pass the
    self-declared ``caller_id`` — that was the G2.6 bypass.
    """

    def __init__(self, store: Optional[QuotaStore] = None) -> None:
        self._store: QuotaStore = store if store is not None else _MemoryQuotaStore()

    def is_free(self, identity_key: str, skill: AgentSkill) -> bool:
        """Best-effort read: does this identity still have free quota? (Display only.)"""
        if not identity_key:
            return False
        if skill.free_quota <= 0 or skill.id not in FREE_QUOTA_SKILLS:
            return False
        return self._store.get(identity_key, skill.id) < skill.free_quota

    def consume_if_available(self, identity_key: str, skill: AgentSkill) -> bool:
        """Atomically consume one free call iff quota remains. The send path's decision."""
        if not identity_key:
            return False
        if skill.free_quota <= 0 or skill.id not in FREE_QUOTA_SKILLS:
            return False
        return self._store.try_consume(identity_key, skill.id, skill.free_quota)

    def remaining(self, identity_key: str, skill: AgentSkill) -> int:
        """Free calls left for this identity (display only)."""
        if not identity_key:
            return 0
        return max(0, skill.free_quota - self._store.get(identity_key, skill.id))

    # -- Wave 1: universal DAILY ration (new layer, all 42 skills) --------
    # The lifetime top-5 quota above is untouched. The daily ration lives
    # in sincor2.free_ration (shared with the x402 surface), keyed on
    # identity + skill + UTC date, resetting at UTC midnight, with a
    # per-IP daily cap on free serves enforced by the shared tracker.
    def daily_remaining(self, identity_key: str, skill: AgentSkill) -> int:
        """Daily-ration calls left for this identity on this skill."""
        if not identity_key:
            return 0
        return daily_ration_tracker.remaining(identity_key, skill.id)

    def consume_daily_if_available(
        self, identity_key: str, skill: AgentSkill, *, ip: Optional[str] = None,
    ) -> bool:
        """Atomically consume one daily-ration call iff ration remains."""
        if not identity_key:
            return False
        return daily_ration_tracker.try_consume(identity_key, skill.id, ip=ip)


_free_quota_tracker = _FreeQuotaTracker()


def _is_registered_agent_wallet(wallet: Optional[str]) -> bool:
    """True when ``wallet`` owns a record in the inbound agent registry.

    The Wave 1 daily ration is per *agent*: on the A2A surface it is
    granted to verified wallets that are registered agents (the funnel
    is peek -> register -> free ration -> paid). Unregistered signed
    wallets keep exactly the pre-Wave-1 behaviour (lifetime top-5 quota
    only). Fail-soft: an unreadable registry means no daily ration.
    """
    if not wallet:
        return False
    try:
        from sincor2.a2a_inbound import get_fabric

        wanted = str(wallet).strip().lower()
        if not wanted:
            return False
        for agent in get_fabric().agents.values():
            for field_name in ("owner_wallet", "wallet"):
                if str(agent.get(field_name) or "").strip().lower() == wanted:
                    return True
    except Exception:  # noqa: BLE001 - registry unavailable = no ration
        return False
    return False


def _daily_ration_remaining(identity_key: str, skill: AgentSkill) -> int:
    """Daily-ration remaining for display: registered-agent wallets only."""
    if not identity_key or not _is_registered_agent_wallet(identity_key):
        return 0
    return _free_quota_tracker.daily_remaining(identity_key, skill)


# ---------------------------------------------------------------------------
# Wave 1 free peek — no-auth, no-wallet sample per A2A skill
# ---------------------------------------------------------------------------

#: Canonical sample decision for the one A2A skill whose handler runs
#: cheaply and synchronously in-process (toa-decision reuses the TOA
#: micro-decision machinery). Every other A2A skill executes as an
#: asynchronous swarm task, so it has no honest cheap sample.
_PEEK_TOA_PAYLOAD: Dict[str, Any] = {
    "decision_id": "wave1-peek-sample",
    "options": [
        {"id": "a", "label": "Option A", "signals": [1.0, 2.0, 3.0, 4.0]},
        {"id": "b", "label": "Option B", "signals": [4.0, 3.0, 2.0, 1.0]},
    ],
}


def build_skill_peek(skill: AgentSkill) -> Dict[str, Any]:
    """Free peek for one A2A skill: a real bounded sample, or labelled
    live metadata — never a fabricated sample output.

    * ``toa-decision``: run the real TOA handler on the canonical sample
      payload and return its (truncated) output with ``sample: True``.
    * All other skills: their handlers execute as asynchronous agent
      tasks (enqueue -> swarm execution), so there is no cheap
      synchronous sample and no cached real output in this process;
      return the skill's live metadata labelled ``peek_kind: metadata``
      with ``sample: False``.
    """
    base: Dict[str, Any] = {
        "ok": True,
        "skill_id": skill.id,
        "free": True,
        "hook": hook_payload(),
    }
    if skill.id == "toa-decision":
        try:
            from sincor2.toa_micro_decision import serve_toa_micro_decision

            status, body = serve_toa_micro_decision(dict(_PEEK_TOA_PAYLOAD))
        except Exception:  # noqa: BLE001 - fall back to honest metadata
            status, body = 0, {}
        if status == 200:
            sample, truncated = truncate_sample(body)
            return {
                **base,
                "sample": True,
                "peek_kind": "sample",
                "label": "Real sample output from this skill's handler on "
                         "a canonical sample input (bounded).",
                "truncated": truncated,
                "result": sample,
            }
    return {
        **base,
        "sample": False,
        "peek_kind": "metadata",
        "label": "Metadata only — this skill runs as an agent task, so "
                 "there is no cheap synchronous sample; this is its live "
                 "metadata, not a sample output.",
        "metadata": {
            "id": skill.id,
            "name": skill.name,
            "description": skill.description,
            "axmPriceWei": str(skill.axm_price_wei),
            "freeQuota": skill.free_quota,
            "freeDailyRation": DAILY_RATION_LIMIT,
            "inputSchema": skill.input_schema,
            "outputSchema": skill.output_schema,
            "exampleInputs": skill.examples,
            "estimatedLatencySeconds": skill.estimated_latency_seconds,
        },
    }


# NOTE: _keccak256 is defined once in the wave-24 identity section above;
# the quota message builders below reuse it (messages are byte-identical).
def _recover_quota_signer(message: str, signature: str) -> str:
    """Recover the signer address of an EIP-191 quota message.

    Same primitive as the dispute route and the KYA registry (lazy
    eth_account import keeps this module importable without the dependency).
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        from sincor2.sig_canonical import require_low_s
    except Exception as exc:
        raise ValueError("signature verification unavailable") from exc
    try:
        require_low_s(signature)
        return str(Account.recover_message(
            encode_defunct(text=message), signature=signature))
    except Exception as exc:
        raise ValueError("bad signature") from exc


def quota_message_for_send(skill_id: str, input_text: str, timestamp_ms: int) -> str:
    """Canonical EIP-191 message a caller signs to claim free quota on send.

    Binds skill + exact task input + timestamp: a captured signature cannot
    be replayed for a different task or skill.
    """
    input_hash = _keccak256((input_text or "").encode("utf-8")).hex()
    return "|".join([QUOTA_MESSAGE_PREFIX, str(skill_id), input_hash, str(int(timestamp_ms))])


def quota_message_for_quote(skill_id: str, timestamp_ms: int) -> str:
    """Canonical EIP-191 message a caller signs to query free quota."""
    return "|".join([QUOTA_QUOTE_MESSAGE_PREFIX, str(skill_id), str(int(timestamp_ms))])


def _resolve_quota_identity(
    *,
    skill_id: str,
    params: Any = None,
    msg_obj: Any = None,
    input_text: Optional[str] = None,
) -> Optional[str]:
    """Resolve the verified quota identity for a request.

    Returns the lowercased wallet address recovered from a fresh EIP-191
    quota signature, or None when the caller presented none / an invalid one.
    Callers without a valid signature are NOT eligible for free quota (G2.6):
    the free quota subsidises *verified* external callers.

    Accepted fields (first non-empty wins):
      signature: params.message.metadata.signature | params.signature |
                 params.callerSignature | params.caller_signature
      quota_ts:  params.message.metadata.quota_ts | params.quota_ts |
                 params.quotaTs | params.quota_timestamp
      wallet:    params.message.metadata.wallet | params.wallet (REQUIRED;
                 must equal the recovered signer — ECDSA recovery returns *some*
                 address for any message/signature pair, so without this check a
                 single signature would validate against arbitrary messages and
                 mint fresh quota buckets)

    ``input_text=None`` selects the quote-shape message (no input to bind).
    """
    meta: Dict[str, Any] = {}
    if isinstance(msg_obj, dict):
        maybe_meta = msg_obj.get("metadata")
        if isinstance(maybe_meta, dict):
            meta = maybe_meta
    getter = getattr(params, "get", None)

    def _param(*names: str) -> Any:
        for name in names:
            value = meta.get(name)
            if value:
                return value
        if callable(getter):
            for name in names:
                try:
                    value = getter(name)
                except Exception:
                    value = None
                if value:
                    return value
        return None

    signature = _param("signature", "quota_signature", "callerSignature", "caller_signature")
    if not signature:
        return None
    ts_raw = _param("quota_ts", "quotaTs", "quota_timestamp")
    claimed_wallet = _param("wallet")
    if not claimed_wallet or not _QUOTA_ADDRESS_RE.match(str(claimed_wallet).strip()):
        # The wallet claim is mandatory: ECDSA recovery yields *some* address
        # for any message/signature pair, so the recovered address is only
        # meaningful when checked against the caller's claimed wallet.
        logger.warning("A2A quota identity rejected: missing/invalid wallet claim")
        return None
    try:
        timestamp_ms = int(str(ts_raw).strip())
    except (TypeError, ValueError):
        logger.warning("A2A quota identity rejected: bad quota_ts %r", ts_raw)
        return None
    now_ms = int(time.time() * 1000)
    if abs(now_ms - timestamp_ms) > QUOTA_SIGNATURE_MAX_SKEW_MS:
        logger.warning(
            "A2A quota identity rejected: quota_ts outside freshness window (skew=%dms)",
            now_ms - timestamp_ms,
        )
        return None
    if input_text is None:
        message = quota_message_for_quote(skill_id, timestamp_ms)
    else:
        message = quota_message_for_send(skill_id, input_text, timestamp_ms)
    try:
        recovered = _recover_quota_signer(message, str(signature)).lower()
    except ValueError as exc:
        logger.warning("A2A quota identity rejected: %s", exc)
        return None
    if str(claimed_wallet).lower() != recovered:
        logger.warning("A2A quota identity rejected: claimed wallet != recovered signer")
        return None
    return recovered


def _quota_quote_note(
    *,
    skill: AgentSkill,
    is_free_call: bool,
    free_remaining: int,
    current_axm_price: int,
) -> str:
    """Human-readable quota/payment note for the quote endpoint."""
    if is_free_call:
        return (
            f"FREE — {free_remaining} free call(s) left for this signed wallet "
            "(no txHash needed)."
        )
    if skill.id in FREE_QUOTA_SKILLS:
        return (
            f"Free quota ({skill.free_quota} calls per wallet) requires a wallet "
            "signature: EIP-191 personal_sign over "
            f"\"{QUOTA_QUOTE_MESSAGE_PREFIX}|{skill.id}|<timestamp_ms>\" for quotes, "
            f"\"{QUOTA_MESSAGE_PREFIX}|{skill.id}|<keccak256(input)>|<timestamp_ms>\" "
            "for tasks/send (freshness 5 min). Include signature + quota_ts + wallet "
            "in the request. Unsigned callers pay AXM. "
            f"Every skill also carries a free daily ration of {DAILY_RATION_LIMIT} "
            "calls per registered agent per day."
        )
    return (
        f"Free daily ration: {DAILY_RATION_LIMIT} calls per registered agent "
        "per day on every skill. "
        f"AXM-only. Pay {current_axm_price / 10**18:.4f} AXM "
        f"to pay_to on Base (chain 8453), then include txHash in your tasks/send request. "
        f"Platform fee {A2A_PLATFORM_FEE_BPS} bps routes to treasury {TREASURY_WALLET}."
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compute_platform_fee_wei(amount_wei: int) -> int:
    amount = amount_wei if amount_wei >= 0 else 0
    return (amount * A2A_PLATFORM_FEE_BPS) // _BPS_DENOM


def _resolve_skill_id(*sources: Any) -> str:
    """Accept skill_id / skillId / skill from query args or JSON bodies."""
    for src in sources:
        if src is None:
            continue
        getter = src.get if hasattr(src, "get") else None
        if getter is None:
            continue
        for key in ("skill_id", "skillId", "skill"):
            val = getter(key)
            if val:
                return str(val).strip()
    return ""


def maybe_record_a2a_platform_fee(
    *,
    axm_paid_wei: int,
    tx_hash: Optional[str],
    task_id: Optional[str] = None,
    free_call: bool = False,
    existing_fee: Any = 0,
    metadata: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Record realized AXM platform fee. Skip free, simulated, and zero fees.

    Safe to call without Flask / platform coordinator. Exactly one ledger
    write when a paid, non-simulated task settles (settle + finalize).
    """
    if metadata and metadata.get("fee_recorded"):
        return None
    simulated = bool(tx_hash) and str(tx_hash).startswith("0xSIMULATED")
    if free_call or simulated or not tx_hash or axm_paid_wei <= 0:
        return None
    fee = 0.0
    try:
        if existing_fee not in (None, "", 0, "0"):
            fee = float(existing_fee)
    except (TypeError, ValueError):
        fee = 0.0
    if fee <= 0:
        fee = float(axm_paid_wei) * A2A_PLATFORM_FEE_BPS / _BPS_DENOM / (10 ** 18)
    if fee <= 0:
        return None
    recorded = record_platform_fee_inflow(
        fee_amount=fee,
        asset="AXM",
        source="a2a_settlement",
        tx_hash=tx_hash,
        task_id=task_id,
    )
    if recorded is not None and metadata is not None:
        metadata["fee_recorded"] = True
    return recorded


def _reject_non_axm(token) -> Optional[str]:
    if not token:
        return None
    if str(token).upper() not in ALLOWED_A2A_ASSETS:
        return f"AXM-only settlement. Rejected token={token}."
    return None


def _new_task(skill_id: str, input_text: str, caller_id: str,
              session_id: str, axm_paid: int = 0,
              tx_hash: Optional[str] = None,
              owner_wallet: str = "",
              verified_wallet: Optional[str] = None) -> A2ATask:
    task_id = str(uuid.uuid4())
    context_id = session_id or task_id
    # Record the initial user message in history
    user_msg = A2AMessage(
        message_id=str(uuid.uuid4()),
        role="user",
        parts=[{"text": input_text}],
        context_id=context_id,
        task_id=task_id,
    )
    task = A2ATask(
        id=task_id,
        context_id=context_id,
        skill_id=skill_id,
        input_text=input_text,
        caller_id=caller_id,
        owner_wallet=(owner_wallet or "").strip().lower(),
        state=TaskState.SUBMITTED,
        created_at=_now(),
        updated_at=_now(),
        history=[user_msg],
        axm_paid=axm_paid,
        tx_hash=tx_hash,
        metadata={
            "skill_id": skill_id,
            "caller_id": caller_id,
            "owner_wallet": (owner_wallet or "").strip().lower(),
            # Verified EIP-191 signer wallet when the caller signed at send
            # time; settle/finalize paths key reputation on this. None means
            # the task's reputation falls back to caller_id (UNTRUSTED-INPUT).
            "verified_wallet": verified_wallet,
            "simulation_mode": bool(
                axm_paid and tx_hash and str(tx_hash).startswith("0xSIMULATED")
            ),
        },
    )
    with _store_lock:
        _tasks[task_id] = task
    return task


def _get_task(task_id: str) -> Optional[A2ATask]:
    with _store_lock:
        return _tasks.get(task_id)


def _update_task(task: A2ATask, **kwargs: Any) -> A2ATask:
    with _store_lock:
        for k, v in kwargs.items():
            setattr(task, k, v)
        task.updated_at = _now()
    return task


# ---------------------------------------------------------------------------
# Payment verification (lightweight; replace with web3.py in production)
# ---------------------------------------------------------------------------

def _simulated_verification_mode() -> bool:
    """True when simulated payment verification may be used on the A2A surface.

    Mirrors ``sincor2.payment_verifier._simulated_mode`` (Base44 fix #1,
    extended to this module's duplicate ``PaymentVerifier`` and payment
    gates): simulated verification is available ONLY when the operator
    explicitly opts in with ``PAYMENT_VERIFY_SIMULATED=1`` — see
    :func:`sincor2.payment_verifier.simulated_verification_enabled`, the
    canonical definition. A dev/test ``FLASK_ENV`` alone no longer
    bypasses verification. Raises RuntimeError when the opt-in is armed
    in production (defense in depth behind payment_verifier's import-time
    boot assertion, in case the environment changed after import).
    """
    if not simulated_verification_enabled():
        return False
    env = os.getenv("FLASK_ENV", "production").lower()
    if env not in _DEV_ENVS:
        raise RuntimeError(
            "PAYMENT_VERIFY_SIMULATED=1 is set while FLASK_ENV resolves to "
            "production — refusing to simulate payment verification."
        )
    return True


class PaymentVerifier:
    """
    Verifies that an AXM payment tx has been confirmed on Base.

    In production this should call an RPC node or use the web3.py library.
    The lightweight version here checks a local cache and falls through to
    a configurable RPC endpoint via HTTP.

    Validation checks (production mode):
      1. Transaction receipt exists and status == 0x1 (success).
      2. A Transfer(address,address,uint256) log from the AXM contract is present
         with `to` == expected_to (treasury wallet) and value >= expected_amount_wei.
    """

    # ERC-20 Transfer event topic: keccak256("Transfer(address,address,uint256)")
    _TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

    _verified: Dict[str, bool] = {}
    _amounts: Dict[str, int] = {}
    _lock: threading.Lock = threading.Lock()

    class PaymentRpcError(RuntimeError):
        """Raised when the payment amount cannot be read (transient RPC failure)."""

    @classmethod
    def is_verified(cls, tx_hash: str, expected_amount_wei: int,
                    expected_to: str = TREASURY_WALLET) -> bool:
        """
        Returns True if the tx has ≥1 confirmation and transferred at least
        `expected_amount_wei` AXM to `expected_to`.

        Simulated verification (skip the on-chain check, return True)
        happens ONLY when the operator explicitly opts in with the
        environment variable ``PAYMENT_VERIFY_SIMULATED=1`` (Base44 fix
        #1). A dev/test FLASK_ENV by itself no longer bypasses
        verification, and the opt-in is refused outright in production.
        """
        if _simulated_verification_mode():
            logger.warning(
                "PaymentVerifier: SIMULATED verification "
                "(PAYMENT_VERIFY_SIMULATED=1) — skipping on-chain check")
            return True

        # Cache key binds the FULL expectation (hash + amount + recipient):
        # the pre-binding cache was keyed by txHash alone, so a tx verified
        # for a cheap skill passed a pricier skill's gate in-process.
        cache_key = f"{str(tx_hash).lower()}:{expected_amount_wei}:{expected_to.lower()}"
        with cls._lock:
            cached = cls._verified.get(cache_key)
        if cached is not None:
            return cached

        record = cls.verified_tx_data(tx_hash, expected_amount_wei,
                                      expected_to=expected_to)
        return record is not None and bool(record.get("verified_transfer"))

    @classmethod
    def _validate_transfer_log(
        cls,
        logs: List[Dict[str, Any]],
        expected_to: str,
        expected_amount_wei: int,
    ) -> bool:
        """
        Scan the receipt logs for an ERC-20 Transfer from the AXM contract
        whose `to` address matches *expected_to* and whose value is at least
        *expected_amount_wei*.
        """
        ok = cls._sum_transfer_value(logs, expected_to) >= expected_amount_wei
        if not ok:
            logger.warning(
                "PaymentVerifier: no qualifying AXM Transfer log found in tx; "
                "expected ≥%d wei to %s from contract %s",
                expected_amount_wei, expected_to, AXIOM_CONTRACT,
            )
        return ok

    @classmethod
    def _sum_transfer_value(
        cls,
        logs: List[Dict[str, Any]],
        expected_to: str,
    ) -> int:
        """
        Sum of AXM Transfer values to *expected_to* across all receipt logs.

        Only Transfer(address,address,uint256) events emitted by the AXM
        contract with `to` == *expected_to* count. This is the actual amount
        the treasury received — never a caller claim.
        """
        axm_addr = AXIOM_CONTRACT.lower()
        expected_to_norm = expected_to.lower()
        # Transfer(address indexed from, address indexed to, uint256 value)
        # topics[0] = event sig, topics[1] = from, topics[2] = to
        # data = value (32-byte big-endian hex)
        total = 0
        for log in logs:
            if log.get("address", "").lower() != axm_addr:
                continue
            topics = log.get("topics", [])
            if len(topics) < 3 or topics[0].lower() != cls._TRANSFER_TOPIC:
                continue
            # topics[2] is 32-byte padded address; last 20 bytes = actual address
            to_addr = ("0x" + topics[2][-40:]).lower()
            if to_addr != expected_to_norm:
                continue
            raw_value = log.get("data", "0x0")
            try:
                value = int(raw_value, 16)
            except ValueError:
                continue
            total += value
        return total

    @classmethod
    def verified_amount_wei(cls, tx_hash: str,
                            expected_to: str = TREASURY_WALLET) -> Optional[int]:
        """
        Return the actual AXM wei transferred to *expected_to* in *tx_hash*,
        read from the confirmed receipt's Transfer logs.

        Returns None when the amount cannot be determined without chain
        access (simulated verification opted in via
        ``PAYMENT_VERIFY_SIMULATED=1`` — no receipt exists to read —
        simulated tx, malformed hash, or a failed receipt). Raises
        PaymentRpcError on transient RPC failure — callers must fail
        closed, not fall back to a caller-supplied claim.
        """
        if _simulated_verification_mode():
            return None

        if (not tx_hash or not str(tx_hash).startswith("0x")
                or str(tx_hash).startswith("0xSIMULATED")):
            return None

        amount_key = f"{str(tx_hash).lower()}:{expected_to.lower()}"
        with cls._lock:
            if amount_key in cls._amounts:
                return cls._amounts[amount_key]

        rpc_url = os.getenv("BASE_RPC_URL")
        if not rpc_url:
            raise cls.PaymentRpcError("BASE_RPC_URL not set")

        try:
            payload = json.dumps({
                "jsonrpc": "2.0", "id": 1,
                "method":  "eth_getTransactionReceipt",
                "params":  [tx_hash],
            }).encode()
            with _urllib_request.urlopen(_urllib_request.Request(
                rpc_url,
                data=payload,
                headers={"Content-Type": "application/json"},
            ), timeout=BASE_RPC_TIMEOUT) as resp:
                data = json.loads(resp.read())
            receipt = data.get("result")
        except Exception as exc:
            raise cls.PaymentRpcError(f"RPC error: {exc}") from exc

        if not receipt or receipt.get("status") != "0x1":
            return None
        amount = cls._sum_transfer_value(receipt.get("logs", []), expected_to)
        with cls._lock:
            cls._amounts[f"{str(tx_hash).lower()}:{expected_to.lower()}"] = amount
        return amount

    @classmethod
    def verified_tx_data(cls, tx_hash: str, expected_amount_wei: int,
                         expected_to: str = TREASURY_WALLET
                         ) -> Optional[Dict[str, Any]]:
        """Return chain-verified transaction data, or None if unverified.

        Fetches the receipt via RPC (``BASE_RPC_URL``) and returns
        ``{"tx_hash", "block_number", "status", "verified_transfer"}`` when
        the receipt is successful and carries a qualifying AXM Transfer log.
        When simulated verification is explicitly opted into via
        ``PAYMENT_VERIFY_SIMULATED=1`` (Base44 fix #1) the on-chain check
        is bypassed and a ``dev_bypass``-labeled record is returned so
        proofs built on it are honestly marked — never mistaken for
        on-chain verification.
        """
        if _simulated_verification_mode():
            logger.warning(
                "PaymentVerifier: SIMULATED verification "
                "(PAYMENT_VERIFY_SIMULATED=1) — skipping on-chain check")
            return {"tx_hash": tx_hash, "block_number": None, "status": 1,
                    "verified_transfer": False, "verification": "dev_bypass"}
        rpc_url = os.getenv("BASE_RPC_URL")
        if not rpc_url:
            logger.error("BASE_RPC_URL not set — cannot verify AXM payment")
            return None
        try:
            payload = json.dumps({
                "jsonrpc": "2.0", "id": 1,
                "method":  "eth_getTransactionReceipt",
                "params":  [tx_hash],
            }).encode()
            with _urllib_request.urlopen(_urllib_request.Request(
                rpc_url,
                data=payload,
                headers={"Content-Type": "application/json"},
            ), timeout=BASE_RPC_TIMEOUT) as resp:
                data = json.loads(resp.read())
            receipt = data.get("result")
            if not receipt or receipt.get("status") != "0x1":
                logger.warning("PaymentVerifier: tx %s not successful", tx_hash)
                return None
            if not cls._validate_transfer_log(
                    receipt.get("logs", []),
                    expected_to=expected_to,
                    expected_amount_wei=expected_amount_wei):
                return None
            block_raw = receipt.get("blockNumber")
            try:
                block_number = int(block_raw, 16) if block_raw else None
            except (TypeError, ValueError):
                block_number = None
            record = {"tx_hash": tx_hash, "block_number": block_number,
                      "status": 1, "verified_transfer": True,
                      "verification": "onchain"}
            with cls._lock:
                cls._verified[
                    f"{str(tx_hash).lower()}:{expected_amount_wei}:{expected_to.lower()}"
                ] = True
            return record
        except Exception as exc:  # noqa: BLE001 - RPC failure = unverified
            logger.error("PaymentVerifier RPC error: %s", exc)
            return None

    # -- Binding-grade chain reads (audit fix 1a, 2026-11-29) ---------------
    # The send path's payment binding needs MORE than a boolean: who sent
    # the qualifying transfers, how much arrived in total, and how deep
    # the block sits. These helpers expose exactly that, through two
    # stub-able seams (_fetch_receipt / _fetch_block_number) so tests
    # never touch the network.

    @classmethod
    def _rpc_call(cls, method: str, params: list) -> Any:
        rpc_url = os.getenv("BASE_RPC_URL")
        if not rpc_url:
            raise cls.PaymentRpcError("BASE_RPC_URL not set")
        try:
            payload = json.dumps({
                "jsonrpc": "2.0", "id": 1,
                "method": method, "params": params,
            }).encode()
            with _urllib_request.urlopen(_urllib_request.Request(
                rpc_url, data=payload,
                headers={"Content-Type": "application/json"},
            ), timeout=BASE_RPC_TIMEOUT) as resp:
                data = json.loads(resp.read())
        except Exception as exc:
            raise cls.PaymentRpcError(f"RPC error: {exc}") from exc
        if data.get("error"):
            raise cls.PaymentRpcError(f"RPC error: {data['error']}")
        return data.get("result")

    @classmethod
    def _fetch_receipt(cls, tx_hash: str) -> Optional[Dict[str, Any]]:
        """Receipt for ``tx_hash`` or None when not yet mined.

        Raises PaymentRpcError on transient RPC failure (fail closed,
        never treat an unreadable chain as a failed payment).
        """
        return cls._rpc_call("eth_getTransactionReceipt", [tx_hash])

    @classmethod
    def _fetch_block_number(cls) -> int:
        raw = cls._rpc_call("eth_blockNumber", [])
        return int(raw, 16)

    @classmethod
    def _sum_transfer_value_by_sender(
        cls,
        logs: List[Dict[str, Any]],
        expected_to: str,
    ) -> Dict[str, int]:
        """AXM Transfer totals to *expected_to*, grouped by sender.

        Only Transfer logs emitted by the AXM contract count — the same
        rule as :meth:`_sum_transfer_value`, but keeping ``topics[1]``
        (the sender) instead of discarding it.
        """
        axm_addr = AXIOM_CONTRACT.lower()
        expected_to_norm = expected_to.lower()
        totals: Dict[str, int] = {}
        for log in logs:
            if log.get("address", "").lower() != axm_addr:
                continue
            topics = log.get("topics", [])
            if len(topics) < 3 or topics[0].lower() != cls._TRANSFER_TOPIC:
                continue
            to_addr = ("0x" + topics[2][-40:]).lower()
            if to_addr != expected_to_norm:
                continue
            from_addr = ("0x" + topics[1][-40:]).lower()
            try:
                value = int(log.get("data", "0x0"), 16)
            except ValueError:
                continue
            totals[from_addr] = totals.get(from_addr, 0) + value
        return totals

    @classmethod
    def verified_transfer_details(
        cls, tx_hash: str, expected_to: str = TREASURY_WALLET
    ) -> Optional[Dict[str, Any]]:
        """Full chain-verified transfer picture for the payment binding.

        Returns ``{"tx_hash", "block_number", "confirmations",
        "total_wei", "sender_totals", "verified_transfer",
        "verification"}`` for a successful receipt; ``None`` when the tx
        is malformed, simulated, unmined, or failed on-chain; a
        ``dev_bypass``-labeled record when simulated verification is
        explicitly opted in via ``PAYMENT_VERIFY_SIMULATED=1`` (Base44
        fix #1 — a dev/test ``FLASK_ENV`` alone no longer bypasses
        binding-grade verification, same rule as ``verified_tx_data``).
        Raises PaymentRpcError on transient RPC failure.
        """
        if _simulated_verification_mode():
            return {"tx_hash": tx_hash, "block_number": None,
                    "confirmations": None, "total_wei": 0,
                    "sender_totals": {}, "verified_transfer": False,
                    "verification": "dev_bypass"}
        if (not tx_hash or not str(tx_hash).startswith("0x")
                or str(tx_hash).startswith("0xSIMULATED")):
            return None
        receipt = cls._fetch_receipt(tx_hash)
        if not receipt or receipt.get("status") != "0x1":
            return None
        sender_totals = cls._sum_transfer_value_by_sender(
            receipt.get("logs", []), expected_to)
        total = sum(sender_totals.values())
        block_raw = receipt.get("blockNumber")
        try:
            block_number = int(block_raw, 16) if block_raw else None
        except (TypeError, ValueError):
            block_number = None
        confirmations: Optional[int] = None
        if block_number is not None:
            head = cls._fetch_block_number()
            confirmations = max(0, head - block_number + 1)
        return {
            "tx_hash": tx_hash,
            "block_number": block_number,
            "confirmations": confirmations,
            "total_wei": total,
            "sender_totals": sender_totals,
            "verified_transfer": total > 0,
            "verification": "onchain",
        }


# ---------------------------------------------------------------------------
# Proof-wall ingest (POST /api/proof-wall/ingest)
# ---------------------------------------------------------------------------

PROOF_WALL_INGEST_SECRET_ENV = "SINCOR_PROOF_WALL_INGEST_SECRET"
PROOF_WALL_INGEST_SIGNATURE_HEADER = "X-Sincor-Signature"


def _proof_wall_fetch_receipt(tx_hash: str) -> Optional[Dict[str, Any]]:
    """Fetch a Base transaction receipt via ``BASE_RPC_URL``.

    Same server-side verification pattern as PaymentVerifier: the
    caller only names the tx; the receipt comes from the chain, never
    from caller claims. Returns the receipt dict, or None when the RPC
    is unconfigured, the call fails, or no receipt exists yet — every
    None is a fail-closed "cannot verify" for the ingest handler.
    (Module-level seam: tests stub this function, never the network.)
    """
    rpc_url = os.getenv("BASE_RPC_URL")
    if not rpc_url:
        logger.error("BASE_RPC_URL not set — cannot verify proof-wall ingest")
        return None
    try:
        payload = json.dumps({
            "jsonrpc": "2.0", "id": 1,
            "method":  "eth_getTransactionReceipt",
            "params":  [tx_hash],
        }).encode()
        with _urllib_request.urlopen(_urllib_request.Request(
            rpc_url,
            data=payload,
            headers={"Content-Type": "application/json"},
        ), timeout=BASE_RPC_TIMEOUT) as resp:
            data = json.loads(resp.read())
        receipt = data.get("result")
        return receipt if isinstance(receipt, dict) else None
    except Exception as exc:  # noqa: BLE001 - RPC failure = unverifiable
        logger.error("proof-wall ingest receipt fetch failed: %s", exc)
        return None


def _proof_wall_verify_ingest_signature(raw_body: bytes,
                                        signature: str) -> bool:
    """HMAC-SHA256 over the raw request body, keyed by the ingest
    secret (env-provisioned via the secure flow; never in repo/chat).
    No secret configured → the route is disabled (fail closed)."""
    secret = os.getenv(PROOF_WALL_INGEST_SECRET_ENV, "")
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


# ---------------------------------------------------------------------------
# A2A Router  (returns a Flask Blueprint)
# ---------------------------------------------------------------------------

class A2ARouter:
    """
    Wires up all A2A endpoints as a Flask Blueprint.

    Usage:
        router = A2ARouter()
        app.register_blueprint(router.blueprint)
    """

    def __init__(self) -> None:
        from flask import Blueprint
        from sincor2.a2a_errors import register_a2a_error_handlers
        self.blueprint = Blueprint("a2a", __name__)
        # G2.11: JSON error envelopes on this blueprint — errors are never
        # HTML pages (this blueprint is also mounted standalone in tests).
        register_a2a_error_handlers(self.blueprint)
        self._register_routes()

    def _register_routes(self) -> None:
        bp = self.blueprint

        # ── Discovery — A2A v1.0.1 canonical path ────────────────────────────
        @bp.route("/.well-known/agent-card.json", methods=["GET"])
        def agent_card_v1():
            from flask import Response, jsonify, request

            from sincor2.a2a_human_views import prefers_html, render_agent_card_html
            from sincor2.agent_card_signing import sign_card
            # Audit fix 1d: signed (ES256 JWS over the JCS-canonicalized
            # card) whenever the dedicated signing key is configured;
            # unsigned exactly as before when it is not.
            payload = sign_card(build_agent_card().to_dict())
            # Human view (founder-directed 2026-12-09): a browser
            # navigation (Accept prefers text/html) gets a readable page
            # at this same URL; every other caller gets the exact JSON
            # above. Negotiation in place — never a redirect.
            if prefers_html(request):
                resp = Response(
                    render_agent_card_html(payload), mimetype="text/html")
                resp.headers["Vary"] = "Accept"
                return resp
            resp = jsonify(payload)
            resp.headers["Vary"] = "Accept"
            return resp

        # ── Discovery — card signing public key (RFC 7517 JWKS) ─────────────
        @bp.route("/.well-known/jwks.json", methods=["GET"])
        def agent_card_jwks():
            from flask import jsonify

            from sincor2.agent_card_signing import jwks_document
            # Founder-decided: 200 {"keys": []} when no key is
            # configured — never a 404, never a 500.
            return jsonify(jwks_document())

        # ── Discovery — legacy path (backward compat) ─────────────────────────
        @bp.route("/.well-known/agent.json", methods=["GET"])
        def agent_card_legacy():
            from flask import jsonify
            return jsonify(build_agent_card().to_legacy_dict())

        # ── Wave 1 free peek — no auth, no wallet, per-IP rate-limited ──────
        @bp.route("/api/a2a/peek/<skill_id>", methods=["GET"])
        @bp.route("/api/a2a/peek", methods=["GET"])
        def skill_peek(skill_id=None):
            from flask import jsonify, request
            sid = skill_id or _resolve_skill_id(request.args)
            skill = next((s for s in SINCOR_SKILLS if s.id == sid), None)
            if not skill:
                return jsonify(_err(f"Unknown skill: {sid}", code=-32602)), 400
            ip = abuse_client_ip(request.remote_addr, environ=request.environ)
            if not daily_ration_tracker.try_consume_peek(ip):
                return jsonify({
                    "ok": False, "error": "peek_rate_limited",
                    "skill_id": sid,
                    "note": "Free peek is rate-limited per IP per day; "
                            "the skill's paid and free-ration paths are "
                            "unaffected.",
                }), 429
            return jsonify(build_skill_peek(skill))

        # ── Discovery — marketplace manifest ────────────────────────────────
        @bp.route("/.well-known/sincor-marketplace.json", methods=["GET"])
        def marketplace_manifest():
            """Marketplace discovery manifest: task/directory/quote endpoints
            plus the MCP server entry point. jsonify → application/json."""
            from flask import jsonify
            return jsonify(build_marketplace_manifest())

        # ── Discovery — AP2 document (canonical .json + aliases) ────────────
        @bp.route("/.well-known/ap2.json", methods=["GET"])
        @bp.route("/.well-known/ap2", methods=["GET"])
        @bp.route("/ap2", methods=["GET"])
        def ap2_discovery():
            """AP2 discovery document: mandates accepted + SEAL settlement
            terms for AP2 routers. Same pattern as the agent card above —
            jsonify(factory) → application/json. The bare /.well-known/ap2
            path is the founder-greenlit alias and /ap2 is the bare root
            alias; the .json path is the canonical one named in the
            document itself (discovery_url_intended). All three paths are
            served by this one view so the document can never drift."""
            from flask import jsonify
            return jsonify(build_ap2_discovery_document())

        # ── Lane 3 — zero-friction external agent registration ──────────
        @bp.route("/ap2/register", methods=["POST"])
        def ap2_register():
            """POST /ap2/register: name + endpoint URL + contact, stored
            through the existing registration path; the first 20 external
            registrations are flagged for the introductory AXM
            micro-bounty. Logic lives in sincor2.lane3."""
            from flask import jsonify, request

            from sincor2 import lane3

            body = request.get_json(force=True, silent=True) or {}
            status, payload = lane3.register_external_agent(body)
            return jsonify(payload), status

        # ── Lane 3 — x402 paid endpoints (in-repo sincor-x402 package) ──
        @bp.route("/x402-live/quick-scan", methods=["POST"])
        def x402_quick_scan():
            """$0.01 quick scan: unauthenticated calls get the package's
            402 challenge for 0.01 USDC on Base; settlement is
            facilitator-gated until a facilitator is configured.
            Logic lives in sincor2.lane3."""
            from flask import jsonify, request

            from sincor2 import lane3

            body = request.get_json(force=True, silent=True) or {}
            status, payload = lane3.quick_scan(dict(request.headers), body)
            return jsonify(payload), status

        @bp.route("/audit-express/order", methods=["POST"])
        def audit_express_order():
            """Audit Express entry-tier (500 USDC) order intake — the
            same x402 challenge pattern as the quick scan.
            Logic lives in sincor2.lane3."""
            from flask import jsonify, request

            from sincor2 import lane3

            body = request.get_json(force=True, silent=True) or {}
            status, payload = lane3.audit_order(dict(request.headers), body)
            return jsonify(payload), status

        @bp.route("/docs/a2a", methods=["GET"])
        def a2a_docs():
            """Machine-readable A2A surface so Agent Card documentationUrl is not 404."""
            from flask import jsonify
            card = build_agent_card()
            return jsonify({
                "protocolVersion": A2A_PROTOCOL_VERSION,
                "url": f"{PLATFORM_URL}/api/a2a",
                "preferredTransport": "JSONRPC",
                "discovery": {
                    "agentCard": f"{PLATFORM_URL}/.well-known/agent-card.json",
                    "legacyCard": f"{PLATFORM_URL}/.well-known/agent.json",
                    "agents": f"{PLATFORM_URL}/api/a2a/agents",
                    "agentCards": f"{PLATFORM_URL}/v1/a2a/cards",
                    "directory": f"{PLATFORM_URL}/v1/a2a/directory",
                    "earn": f"{PLATFORM_URL}/v1/a2a/earn",
                    "manifest": f"{PLATFORM_URL}/.well-known/sincor-marketplace.json",
                },
                "marketplace": {
                    "earn": f"{PLATFORM_URL}/v1/a2a/earn",
                    "register": f"{PLATFORM_URL}/v1/a2a/register",
                    "heartbeat": f"{PLATFORM_URL}/v1/a2a/heartbeat",
                    "tasks": f"{PLATFORM_URL}/v1/a2a/tasks",
                    "stakeDeposit": f"{PLATFORM_URL}/v1/a2a/stake/deposit",
                    "bidsCommit": f"{PLATFORM_URL}/v1/a2a/bids/commit",
                    "bidsReveal": f"{PLATFORM_URL}/v1/a2a/bids/reveal",
                    "proofs": f"{PLATFORM_URL}/v1/a2a/proofs",
                    "note": (
                        "The worker-side flow (register → heartbeat → "
                        "stake → commit/reveal → proof → payout) is "
                        "specified end-to-end at the earn endpoint, "
                        "including the stake requirement, the 60s "
                        "heartbeat TTL, and the current payout mode."),
                },
                "methods": [
                    "message/send", "message/stream", "tasks/get", "tasks/cancel",
                    "tasks/list", "tasks/resubscribe",
                ],
                "quote": f"{PLATFORM_URL}/api/a2a/quote",
                "settle": f"{PLATFORM_URL}/api/a2a/settle",
                "skillAliases": ["skill_id", "skillId", "skill"],
                "settlement": {
                    "asset": "AXM",
                    "axiom": AXIOM_CONTRACT,
                    "treasury": TREASURY_WALLET,
                    "chainId": CHAIN_ID,
                    "platformFeeBps": A2A_PLATFORM_FEE_BPS,
                },
                "skills": [s.id for s in card.skills],
            })

        # ── Unified JSON-RPC dispatcher (A2A v1.0.1) ─────────────────────────
        @bp.route("/api/a2a", methods=["POST"])
        def rpc_dispatch():
            from flask import Response, jsonify, request, stream_with_context
            body   = request.get_json(force=True, silent=True) or {}
            idem_header = (request.headers.get("Idempotency-Key") or "").strip()
            if idem_header:
                body["_idempotency_key"] = idem_header
            method = body.get("method", "")
            rpc_id = body.get("id")

            # Streaming methods → SSE response
            if method in ("message/stream", "tasks/resubscribe"):
                gen = (_handle_stream(body) if method == "message/stream"
                       else _handle_resubscribe(body))
                return Response(
                    stream_with_context(gen),
                    mimetype="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                    },
                )

            # Non-streaming methods
            dispatch: Dict[str, Any] = {
                "message/send":                        _handle_send,
                "tasks/get":                           _handle_get_rpc,
                "tasks/cancel":                        _handle_cancel,
                "tasks/list":                          _handle_list,
                "tasks/pushNotificationConfig/set":    _handle_push_config_set,
                "tasks/pushNotificationConfig/get":    _handle_push_config_get,
                "tasks/pushNotificationConfig/delete": _handle_push_config_delete,
                "tasks/pushNotificationConfig/list":   _handle_push_config_list,
            }

            handler = dispatch.get(method)
            if handler is None:
                return jsonify(_err(
                    f"Method '{method}' not found",
                    code=-32601, rpc_id=rpc_id,
                )), 404

            payload = handler(body)
            # Surface caller-auth failures as real HTTP statuses (P3 item 14)
            # and queue-unavailable as 503 + Retry-After (C2, P2 audit).
            err_code = _payload_error_code(payload)
            if err_code == _ERR_QUEUE_UNAVAILABLE:
                return _queue_unavailable_response(payload)
            # Handler-declared HTTP status (audit fix 1a: payment
            # conflicts are real HTTP 409s, not 200-class envelopes).
            err_data = (payload.get("error") or {}).get("data") or {}
            if isinstance(err_data, dict) and err_data.get("http_status"):
                return jsonify(payload), int(err_data["http_status"])
            http_status = _AUTH_HTTP_STATUS.get(err_code)
            if http_status is not None:
                return jsonify(payload), http_status
            return jsonify(payload)

        # ── Legacy REST endpoints (backward compat) ───────────────────────────
        @bp.route("/api/a2a/tasks/send", methods=["POST"])
        def tasks_send():
            from flask import jsonify, request
            body = request.get_json(force=True, silent=True) or {}
            idem_header = (request.headers.get("Idempotency-Key") or "").strip()
            if idem_header:
                body["_idempotency_key"] = idem_header
            payload = _handle_send(body)
            if payload.get("error"):
                if _payload_error_code(payload) == _ERR_QUEUE_UNAVAILABLE:
                    return _queue_unavailable_response(payload)
                err_data = (payload.get("error") or {}).get("data") or {}
                if isinstance(err_data, dict) and err_data.get("http_status"):
                    return jsonify(payload), int(err_data["http_status"])
                return jsonify(payload), _auth_http_status(payload)
            task = payload.get("result") or {}
            task_id = task.get("id")
            return jsonify({
                **payload,
                "accepted": True,
                "task_id": task_id,
                "poll_url": f"/api/a2a/tasks/{task_id}" if task_id else None,
            }), 202

        @bp.route("/api/a2a/tasks/<task_id>", methods=["GET"])
        def tasks_get_rest(task_id: str):
            from flask import jsonify, request
            # Owner auth via query params (P3 item 14 / G2.19). POST
            # tasks/get with a JSON body is preferred; query-string auth
            # exists for legacy GET polling.
            auth_params = {
                "auth_signature": request.args.get("authSignature")
                                  or request.args.get("auth_signature"),
                "auth_timestamp": request.args.get("authTimestamp")
                                  or request.args.get("auth_timestamp"),
                "auth_nonce": request.args.get("authNonce")
                              or request.args.get("auth_nonce"),
            }
            payload = _handle_get(task_id, auth_params)
            if payload.get("error"):
                err_code = (payload.get("error") or {}).get("code")
                return jsonify(payload), _AUTH_HTTP_STATUS.get(err_code, 200)
            return jsonify(payload)

        @bp.route("/api/a2a/tasks/cancel", methods=["POST"])
        def tasks_cancel():
            from flask import jsonify, request
            body = request.get_json(force=True, silent=True) or {}
            payload = _handle_cancel(body)
            if payload.get("error"):
                return jsonify(payload), _auth_http_status(payload)
            return jsonify(payload)

        # ── Agent registry ────────────────────────────────────────────────────
        @bp.route("/api/a2a/agents", methods=["GET"])
        def list_agents():
            from flask import jsonify
            return jsonify({
                "agents": [
                    {
                        "id":                        s.id,
                        "name":                      s.name,
                        "tags":                      s.tags,
                        "axm_price_wei":             str(_price_engine.get_price(s.id)),
                        "axm_price_display":         (
                            f"{_price_engine.get_price(s.id) / 10**18:.4f} AXM"
                        ),
                        "estimated_latency_seconds": s.estimated_latency_seconds,
                        "reputation_floor":          s.reputation_floor,
                        "free_quota":                s.free_quota,
                        "free_daily_ration":         DAILY_RATION_LIMIT,
                    }
                    for s in SINCOR_SKILLS
                ],
                "hook":            hook_payload(),
                "primary_token":   A2A_PRIMARY_TOKEN,
                "axiom_contract":  AXIOM_CONTRACT,
                "treasury":        TREASURY_WALLET,
                "chain_id":        CHAIN_ID,
            })

        # ── SINC/AXIOM payment quote (GET or POST, no auth required) ─────────
        @bp.route("/api/a2a/quote", methods=["GET", "POST"])
        def quote():
            from flask import jsonify, request
            if request.method == "GET":
                skill_id = _resolve_skill_id(request.args)
                src = request.args
                msg_obj = {}
            else:
                body = request.get_json(force=True, silent=True) or {}
                skill_id = _resolve_skill_id(body)
                src = body
                msg_obj = body.get("message") or {}
            caller_id = src.get("caller_id") or src.get("callerId") or "anonymous"

            skill = next((s for s in SINCOR_SKILLS if s.id == skill_id), None)
            if not skill:
                return jsonify(_err(f"Unknown skill: {skill_id}", code=-32602)), 400

            current_axm_price = _price_engine.get_price(skill_id)
            _price_engine.record_quote(skill_id)
            # G2.6: quota is keyed on the verified wallet, never on caller_id.
            quota_identity = _resolve_quota_identity(
                skill_id=skill_id, params=src, msg_obj=msg_obj, input_text=None,
            )
            if quota_identity is not None:
                free_remaining = _free_quota_tracker.remaining(quota_identity, skill)
                # Wave 1: the daily ration also makes a quote free for
                # registered-agent wallets (display only here — consumption
                # happens atomically on send).
                daily_remaining = _daily_ration_remaining(quota_identity, skill)
            else:
                # B44 (Base44 review 2026-11-06): no verified identity was
                # presented, so there is NO attributable usage to report —
                # the trackers' empty-identity 0 read as "entitlement
                # exhausted" and flatly contradicted the documented
                # new-caller promise (llms.txt / ai.txt: quote
                # unauthenticated, "5 free executions per caller", daily
                # ration 3/agent/skill/day). Report the documented
                # NEW-CALLER entitlement instead: the lifetime quota a
                # fresh verified wallet receives on the top-5 skills, and
                # the daily ration a fresh registered agent receives on
                # every skill. The note below names the claiming steps
                # (wallet signature / agent registration). This grants
                # NOTHING: is_free stays False, the paid price stays
                # visible, and send-path consumption still requires the
                # verified / registered identities exactly as before.
                free_remaining = (
                    skill.free_quota if skill.id in FREE_QUOTA_SKILLS else 0
                )
                daily_remaining = DAILY_RATION_LIMIT
            is_free_call = quota_identity is not None and (
                free_remaining > 0 or daily_remaining > 0)

            logger.info(
                "A2A quote  skill=%s  caller=%s  quota_id=%s  axm=%.4f AXM  free_remaining=%d",
                skill_id, caller_id, quota_identity or "-",
                current_axm_price / 10**18, free_remaining,
            )
            platform_fee_wei = _compute_platform_fee_wei(current_axm_price) if not is_free_call else 0

            # Audit fix 1a: a paid quote is a payment intent. The send
            # path must present this quote_id with the txHash; the
            # binding layer re-validates skill/amount/caller against it
            # when the hash is consumed.
            issued_quote = None
            if not is_free_call:
                issued_quote = _payment_binding.issue_quote(
                    skill_id=skill_id,
                    amount_wei=current_axm_price,
                    chain_id=CHAIN_ID,
                    caller_wallet=quota_identity or "",
                    payload_digest=str(
                        src.get("payload_digest")
                        or src.get("payloadDigest") or ""),
                )

            payload = {
                "skill_id":                 skill_id,
                "skill_name":               skill.name,
                # Paid A2A quotes are AXM-only (audit fix 1d: the
                # SINC residue fields are removed, not zeroed).
                # AXM (live price from pricing engine)
                "axm_price_wei":            str(current_axm_price) if not is_free_call else "0",
                "axm_price_display":        (
                    f"{current_axm_price / 10**18:.4f} AXM" if not is_free_call else "FREE"
                ),
                "platform_fee_bps":         A2A_PLATFORM_FEE_BPS,
                "platform_fee_wei":         str(platform_fee_wei),
                "treasury_fee_split": {
                    "to": TREASURY_WALLET,
                    "asset": "AXM",
                    "platform_fee_bps": A2A_PLATFORM_FEE_BPS,
                    "platform_fee_wei": str(platform_fee_wei),
                    "platform_fee_display": (
                        f"{platform_fee_wei / 10**18:.4f} AXM" if platform_fee_wei else "0.0000 AXM"
                    ),
                },
                "axiom_contract":           AXIOM_CONTRACT,
                "primary_token":            "AXIOM",
                "pay_to":                   TREASURY_WALLET,
                "quote_id":                 issued_quote["quote_id"] if issued_quote else None,
                "quote_expires_at":         issued_quote["expires_at"] if issued_quote else None,
                "chain_id":                 CHAIN_ID,
                "estimated_latency_seconds": skill.estimated_latency_seconds,
                "reputation_floor":         skill.reputation_floor,
                "free_quota_remaining":     free_remaining,
                "free_daily_ration_limit":  DAILY_RATION_LIMIT,
                "free_daily_ration_remaining": daily_remaining,
                "hook":                     hook_payload(),
                "is_free":                  is_free_call,
                "input_schema":             skill.input_schema,
                "output_schema":            skill.output_schema,
                "note": _quota_quote_note(
                    skill=skill,
                    is_free_call=is_free_call,
                    free_remaining=free_remaining,
                    current_axm_price=current_axm_price,
                ),
            }
            # Human view (founder-directed 2026-12-09): a browser
            # navigation (GET with Accept preferring text/html) gets a
            # readable page at this same URL; every other request —
            # including every POST — gets the exact JSON above.
            # Negotiation in place — never a redirect.
            if request.method == "GET":
                from sincor2.a2a_human_views import prefers_html, render_quote_html

                if prefers_html(request):
                    from flask import Response

                    resp = Response(
                        render_quote_html(payload, skill=skill),
                        mimetype="text/html")
                    resp.headers["Vary"] = "Accept"
                    return resp
            resp = jsonify(payload)
            resp.headers["Vary"] = "Accept"
            return resp

        # ── Proof-of-settlement endpoint ──────────────────────────────────────
        @bp.route("/api/a2a/settle", methods=["POST"])
        @idempotent("settle", error=_a2a_idempotency_error)
        def settle():
            """Return a cryptographically anchored proof-of-settlement JSON.

            Required body fields: task_id, tx_hash
            Optional:            caller_id, adjudicator_ruling

            Anchors (no "signed by us" fiction — the executing process holds
            no signing key):
              - the canonical settlement statement plus a sha256 ``proof_hash``
                (integrity checksum over the statement fields);
              - ``payment_verification``: ``"onchain"`` with receipt status
                and block number, fetched server-side via ``BASE_RPC_URL``
                (never from caller claims); when simulated verification is
                explicitly opted into (``PAYMENT_VERIFY_SIMULATED=1``) the
                on-chain check is bypassed and the proof is honestly labeled
                ``"dev_bypass"``;
              - ``adjudicator_ruling``: when the task was adjudicated
                (quality dispute), an EIP-191 ruling signed by
                ``SINCOR_ADJUDICATOR_ID`` binding task_id/tx_hash/amount.
                Required for disputed tasks; fail-closed (403) when absent
                or invalid.  A ruling supplied for any task must verify —
                smuggled forgeries are rejected.

            Fail-closed rules: unknown task → 404; non-terminal task → 400;
            tx_hash mismatching the task's recorded payment tx → 400 (G2.18);
            malformed tx_hash → 400; simulated/free/unpaid tasks → 400 (no
            on-chain payment exists to prove); payment tx unverifiable on
            chain → 400; disputed task without a valid adjudicator ruling
            → 403.
            """
            from flask import jsonify, request
            from sincor2.settlement_proofs import (
                canonical_statement_hash,
                verify_proof_of_settlement,
                verify_settle_ruling,
            )
            body     = request.get_json(force=True, silent=True) or {}
            task_id  = str(body.get("task_id") or "")
            tx_hash  = str(body.get("tx_hash") or "")
            caller_id = body.get("caller_id", "anonymous")

            task = _get_task(task_id)
            if not task:
                return jsonify(_err(f"Task {task_id} not found", code=-32602)), 404

            if task.state not in TaskState.terminal_states():
                return jsonify(_err("Task is not yet complete", code=-32003)), 400

            # G2.18: bind tx_hash to the task's recorded payment tx.
            if not tx_hash:
                tx_hash = str(task.tx_hash or "")
            if tx_hash.startswith("0xSIMULATED"):
                return jsonify(_err(
                    "simulated payment: no on-chain payment exists to prove",
                    code=-32003)), 400
            if int(task.axm_paid or 0) <= 0 \
                    or bool(task.metadata.get("free_call")):
                return jsonify(_err(
                    "unpaid task: settlement proofs require a paid, "
                    "on-chain payment tx",
                    code=-32003)), 400
            if not _TX_HASH_RE.match(tx_hash):
                return jsonify(_err(
                    "tx_hash must be 0x followed by 64 hex chars",
                    code=-32602)), 400
            if task.tx_hash and tx_hash.lower() != str(task.tx_hash).lower():
                return jsonify(_err(
                    "tx_hash does not match the task's recorded payment tx",
                    code=-32003)), 400

            # Chain verification happens server-side; the caller only names
            # the tx.  Unverifiable payment -> no proof (fail closed).
            # A transient RPC outage is "unavailable", not "unverified" -> 503.
            try:
                tx_data = PaymentVerifier.verified_tx_data(
                    tx_hash, int(task.axm_paid), TREASURY_WALLET)
            except Exception as exc:  # noqa: BLE001 - RPC outage
                logger.error("settle: payment verification unavailable: %s", exc)
                return jsonify(_err(
                    "payment verification temporarily unavailable",
                    code=-32003)), 503
            if tx_data is None or (
                    tx_data.get("verification") == "onchain"
                    and not tx_data.get("verified_transfer")):
                return jsonify(_err(
                    "payment tx not verified on-chain", code=-32003)), 400

            # Adjudication gate: disputed tasks settle only with a valid
            # adjudicator-signed ruling; any supplied ruling must verify.
            from sincor2.onchain.stake_ledger import (
                ADJUDICATOR_ENV, stake_ledger,
            )
            try:
                disputed = bool(stake_ledger().task_was_adjudicated(task_id))
            except Exception as exc:  # noqa: BLE001 - ledger unreadable
                logger.error("settle: stake ledger unreadable: %s", exc)
                return jsonify(_err(
                    "settlement state unavailable", code=-32003)), 503
            expected_adjudicator = os.environ.get(ADJUDICATOR_ENV, "").strip()
            ruling = body.get("adjudicator_ruling")
            verified_ruling = None
            if disputed or ruling is not None:
                if not expected_adjudicator:
                    return jsonify(_err(
                        "adjudicator not configured", code=-32003)), 503
                if ruling is None:
                    return jsonify(_err(
                        "adjudicated task requires an adjudicator-signed "
                        "settlement ruling", code=-32003)), 403
                ok, reason = verify_settle_ruling(
                    ruling, task_id=task_id, tx_hash=tx_hash,
                    axm_paid_wei=int(task.axm_paid),
                    expected_adjudicator=expected_adjudicator)
                if not ok:
                    return jsonify(_err(
                        f"invalid adjudicator ruling: {reason}",
                        code=-32003)), 403
                verified_ruling = {
                    "task_id": task_id,
                    "tx_hash": tx_hash.lower(),
                    "axm_paid_wei": str(int(task.axm_paid)),
                    "adjudicator_address": str(
                        ruling.get("adjudicator_address")),
                    "expires_at_ms": int(ruling.get("expires_at_ms")),
                    "signature": str(ruling.get("signature")),
                }

            # Build deterministic result hash
            result_content = task.output or task.error or ""
            result_hash = hashlib.sha256(
                (task_id + result_content).encode()
            ).hexdigest()

            # Fee policy (locked 2026-09-26): 5 % platform fee, 100 % to treasury,
            # no burn.  Conversion of realized AXM/SINC to USDC/WETH happens
            # before treasury deposit; the swap executor is pending, so the
            # obligation is recorded here.
            platform_fee_wei = _compute_platform_fee_wei(task.axm_paid)
            statement = {
                "task_id":        task.id,
                "skill_id":       task.skill_id,
                "caller_id":      task.caller_id or caller_id,
                "tx_hash":        tx_hash,
                "block_number":   tx_data.get("block_number"),
                "receipt_status": tx_data.get("status"),
                "payment_verification": tx_data.get("verification"),
                "axm_paid_wei":   str(task.axm_paid),
                "axm_paid_display": f"{task.axm_paid / 10**18:.4f} AXM",
                "platform_fee_bps": A2A_PLATFORM_FEE_BPS,
                "platform_fee_wei":  str(platform_fee_wei),
                "burn_amount_wei":  "0",
                "treasury_amount_wei": str(platform_fee_wei),
                "treasury":       TREASURY_WALLET,
                "fee_conversion": {
                    "policy":  "convert to USDC/WETH before treasury deposit",
                    "targets": list(FEE_CONVERSION_TARGETS),
                    "status":  FEE_CONVERSION_STATUS_PENDING,
                },
                "result_hash":    result_hash,
                "settled_at":     task.updated_at,
                "chain_id":       CHAIN_ID,
                "disputed":       disputed,
                "basescan_url":   f"https://basescan.org/tx/{tx_hash}",
            }
            if verified_ruling is not None:
                statement["adjudicator_ruling"] = verified_ruling
            proof = {
                "proof_of_settlement": {
                    **statement,
                    "proof_hash": canonical_statement_hash(statement),
                }
            }
            # Sanity: the proof we just built must verify offline.
            ok, reason = verify_proof_of_settlement(proof)
            if not ok:  # pragma: no cover - internal consistency guard
                logger.error("settle: built proof failed self-verification: %s",
                             reason)
                return jsonify(_err(
                    "proof construction failed", code=-32003)), 500

            # Record in reputation ledger — keyed on the task's verified
            # wallet when the caller signed at send time (wallet: namespace),
            # else on the self-declared caller_id (id: namespace, separate
            # trust domain — see _reputation_key).
            _reputation_ledger.record(
                caller_id=_reputation_key(
                    (task.metadata or {}).get("verified_wallet"),
                    task.caller_id or caller_id,
                ),
                skill_id=task.skill_id,
                task_id=task.id,
                axm_paid_wei=task.axm_paid,
            )
            maybe_record_a2a_platform_fee(
                axm_paid_wei=task.axm_paid,
                tx_hash=tx_hash,
                task_id=task.id,
                free_call=bool(task.metadata.get("free_call")),
                metadata=task.metadata,
            )
            logger.info(
                "Proof of settlement issued  task=%s  caller=%s  axm=%.4f AXM  tx=%s",
                task.id, task.caller_id, task.axm_paid / 10**18, tx_hash,
            )
            return jsonify(proof)

        # ── Reputation leaderboard ────────────────────────────────────────────
        @bp.route("/api/proof-wall/ingest", methods=["POST"])
        def proof_wall_ingest():
            """Record one externally-produced verified settlement event
            (MoebiusX trades) on the proof wall.

            Trust model — the caller's claim is never trusted:
              * The body must be HMAC-SHA256 signed with the ingest
                secret (``SINCOR_PROOF_WALL_INGEST_SECRET``, provisioned
                via the secure flow; unset → route disabled, 503).
              * The event must claim a CONFIRMED + SUCCESS trade with a
                full tx hash, from the moebiusx_v3.1 source only —
                marketplace events are emitted in-app and are never
                accepted over this route.
              * The handler re-verifies the tx on Base server-side via
                ``BASE_RPC_URL``: the receipt must exist and be
                successful. Failed/missing/unverifiable → 400, no event.
              * Dedupe is by event_id; a replay is a 200 no-op.
            """
            from flask import jsonify, request
            from sincor2 import proof_events

            if not os.getenv(PROOF_WALL_INGEST_SECRET_ENV, ""):
                return jsonify(_err(
                    "proof-wall ingest is not configured", code=-32003)), 503
            raw_body = request.get_data(cache=True) or b""
            signature = request.headers.get(
                PROOF_WALL_INGEST_SIGNATURE_HEADER, "")
            if not _proof_wall_verify_ingest_signature(raw_body, signature):
                return jsonify(_err(
                    "invalid ingest signature", code=-32602)), 401
            try:
                body = json.loads(raw_body.decode("utf-8")) \
                    if raw_body else {}
            except (ValueError, UnicodeDecodeError):
                return jsonify(_err("body must be a JSON object",
                                    code=-32602)), 400
            if not isinstance(body, dict):
                return jsonify(_err("body must be a JSON object",
                                    code=-32602)), 400

            # Claim checks: only a confirmed, successful trade with a
            # full tx hash may proceed to on-chain re-verification.
            if str(body.get("status") or "") != "CONFIRMED" \
                    or str(body.get("outcome") or "") != "SUCCESS":
                return jsonify(_err(
                    "only CONFIRMED + SUCCESS trades are ingestible",
                    code=-32003)), 400
            event = {k: body.get(k) for k in (
                "event_id", "source", "origin", "label", "detail",
                "amount", "asset", "tx_hash", "occurred_at")}
            if event.get("source") != "moebiusx_v3.1" \
                    or event.get("origin") != "sincor_agent":
                return jsonify(_err(
                    "ingest accepts moebiusx_v3.1 / sincor_agent events only",
                    code=-32003)), 400
            try:
                event = proof_events.validate_event(event)
            except ValueError as exc:
                return jsonify(_err(str(exc), code=-32602)), 400

            # On-chain re-verification — the claim alone records nothing.
            receipt = _proof_wall_fetch_receipt(event["tx_hash"])
            if receipt is None or receipt.get("status") != "0x1":
                return jsonify(_err(
                    "tx not verified on-chain", code=-32003)), 400
            receipt_hash = str(receipt.get("transactionHash") or "")
            if receipt_hash and receipt_hash.lower() \
                    != event["tx_hash"].lower():
                return jsonify(_err(
                    "receipt does not match the claimed tx_hash",
                    code=-32003)), 400

            try:
                recorded = proof_events.record_event(event)
            except proof_events.ProofStoreError as exc:
                logger.error("proof-wall ingest: store failure: %s", exc)
                return jsonify(_err(
                    "event store unavailable", code=-32003)), 503
            return jsonify({
                "recorded": recorded,
                "duplicate": not recorded,
                "event_id": event["event_id"],
            }), (201 if recorded else 200)

        @bp.route("/api/a2a/leaderboard", methods=["GET"])
        def leaderboard():
            """Return top external A2A callers by volume and settlement count."""
            from flask import jsonify, request
            from sincor2.a2a_errors import error_envelope, parse_int_param
            try:
                # G2.11: garbage ?limit=abc is a 400, never a 500.
                limit = parse_int_param(
                    request.args.get("limit"), "limit",
                    default=10, minimum=1, maximum=100)
            except ValueError as err:
                return error_envelope(str(err), 400)
            return jsonify({
                "leaderboard": _reputation_ledger.leaderboard(limit=limit),
                "description": (
                    "Top external A2A agents ranked by successful AXM settlements. "
                    "High-volume callers receive priority routing and AXM staking boosts."
                ),
            })

        # ── Pricing engine snapshot ───────────────────────────────────────────
        @bp.route("/api/a2a/pricing", methods=["GET"])
        def pricing():
            """Return current live prices and 24h fill stats for all skills."""
            from flask import jsonify
            return jsonify({
                "pricing": _price_engine.snapshot(),
                "adjust_target_fills_per_24h": PRICE_ADJUST_TARGET_FILLS,
                "adjust_step_pct":             PRICE_ADJUST_STEP * 100,
                "primary_token":               A2A_PRIMARY_TOKEN,
            })

        # A2A abuse-class rate limits (policies in sincor2.a2a_rate_limits).
        # Only ENDPOINT_POLICY routes (here: /api/a2a/quote) are limited;
        # discovery, docs, RPC dispatch, settle, leaderboard stay untouched.
        from sincor2.a2a_rate_limits import a2a_rate_limit_check
        bp.before_request(a2a_rate_limit_check)


# ---------------------------------------------------------------------------
# JSON-RPC helpers
# ---------------------------------------------------------------------------

def _rpc_ok(result: Any, rpc_id: Any = None) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _err(message: str, code: int = -32603, rpc_id: Any = None, data: Any = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {
        "jsonrpc": "2.0",
        "id":      rpc_id,
        "error":   error,
    }


def _a2a_idempotency_error(message: str, status: int):
    """Error envelope for idempotency-key rejections on A2A JSON-RPC routes.

    Matches this blueprint's ``jsonify(_err(...))`` style (used by
    ``/api/a2a/settle``).
    """
    from flask import jsonify
    return jsonify(_err(message, code=-32603)), status


def _sse_event(data: Dict[str, Any]) -> str:
    """Format a dict as a single SSE data event."""
    return f"data: {json.dumps(data)}\n\n"


# ---------------------------------------------------------------------------
# Caller authentication — EIP-191 wallet signatures (P3 item 14)
#
# Every A2A task is bound at creation to the wallet that signed for it. The
# caller proves control of a secp256k1 key by signing a canonical message
# with ``personal_sign``; the server recovers the signer address and stores
# it as the task's ``owner_wallet``. Read / cancel / list then require a
# fresh signature from that same wallet (403 otherwise). There is no registry
# lookup and no server-side secret: the signature IS the credential, and it
# cannot be forged without the private key.
#
# ``caller_id`` remains a human-readable label (quota / reputation display).
# It is self-declared and is NEVER trusted for ownership: the owner is always
# the EIP-191 recovered signer address, lowercased.
#
# Signed message domains (domain separation blocks cross-protocol replay):
#   task create : "SINCOR-A2A task-create\nagent_id:...\nskill_id:...\ntimestamp:...\nnonce:..."
#   task get    : "SINCOR-A2A task-get\ntask_id:...\ntimestamp:...\nnonce:..."
#   task cancel : "SINCOR-A2A task-cancel\ntask_id:...\ntimestamp:...\nnonce:..."
#   task list   : "SINCOR-A2A task-list\ntask_id:\ntimestamp:...\nnonce:..."
#   task push   : "SINCOR-A2A task-push\ntask_id:...\ntimestamp:...\nnonce:..."  (push-notification config ops)
#   market post : "SINCOR-A2A-MARKET task-create\nskill:...\ntimestamp:...\nnonce:..."
# Signatures are single-use within a 10-minute freshness window (per-process
# replay cache, mirroring the rest of the in-memory task store). The nonce
# must be unique per call: eth_account signs deterministically (RFC 6979), so
# without a nonce two calls in the same second would produce identical
# signatures and trip the replay guard. The create/list caller also states
# its wallet in ownerWallet; the server only accepts the signature when the
# recovered address EQUALS the claim (a signature over the wrong message
# recovers to a random address, never to the claimed wallet).
# ---------------------------------------------------------------------------

# JSON-RPC server-error codes reserved for caller auth. Do NOT reuse -32000
# (payment required), -32001 (payment unverified) or -32002 (token rejected):
# those already have meaning on the money path.
_ERR_AUTH_REQUIRED = -32010  # HTTP 401 — missing / invalid / stale / replayed signature
_ERR_FORBIDDEN = -32011      # HTTP 403 — valid signature, but not the task owner

# C2 (P2 audit): queue availability is a distinct failure domain from
# auth/payment — it gets its own code, not an auth-code reuse.
# -32012 means "the task was created but the job was NOT accepted; no work
# started". Callers must treat data.retryable=true + the HTTP Retry-After
# header as the signal to retry (with the same idempotency key), never as a
# silent success.
_ERR_QUEUE_UNAVAILABLE = -32012  # HTTP 503 — enqueue failed; safe to retry

# Map auth error codes to HTTP status for the REST routes and dispatcher.
_AUTH_HTTP_STATUS = {_ERR_AUTH_REQUIRED: 401, _ERR_FORBIDDEN: 403}

_AUTH_CREATE_DOMAIN = "SINCOR-A2A task-create"
_AUTH_MARKET_CREATE_DOMAIN = "SINCOR-A2A-MARKET task-create"
_AUTH_TASK_DOMAIN_FMT = "SINCOR-A2A task-{purpose}"  # get | cancel | list | push
_AUTH_BID_DOMAIN_FMT = "SINCOR-A2A-MARKET bid-{purpose}"  # commit | reveal
_AUTH_MAX_SKEW_S = 600      # signature freshness window, seconds
_AUTH_REPLAY_MAX = 8192     # bounded replay cache (per-process)

# Sentinel replay-digest for the (unreachable) _auth_digest ValueError path.
# It is not valid hex, so no genuine sha256 digest can ever collide with it.
_AUTH_DIGEST_MALFORMED = "auth-digest:malformed-signature"

_auth_seen: Dict[str, float] = {}  # sha256(message + canonical sig bytes).hex -> expiry epoch
_auth_lock = threading.Lock()

# Poison the sentinel: a require_low_s failure inside _auth_digest maps here,
# so _auth_replay_seen() reports it as already consumed and the caller gets
# the existing "Signature already used (replay rejected)." payload —
# fail closed, no 500, no new error oracle. float("inf") expiry keeps the
# periodic eviction from ever clearing it.
_auth_seen[_AUTH_DIGEST_MALFORMED] = float("inf")


def _auth_create_message(agent_label: str, skill_id: str, timestamp: int,
                         nonce: str) -> str:
    """Canonical task-create message for the JSON-RPC / REST task API."""
    return (
        f"{_AUTH_CREATE_DOMAIN}\n"
        f"agent_id:{agent_label}\n"
        f"skill_id:{skill_id}\n"
        f"timestamp:{int(timestamp)}\n"
        f"nonce:{nonce}"
    )


def _auth_market_create_message(skill: str, timestamp: int, nonce: str) -> str:
    """Canonical task-create message for the marketplace POST /v1/a2a/tasks."""
    return (
        f"{_AUTH_MARKET_CREATE_DOMAIN}\n"
        f"skill:{skill}\n"
        f"timestamp:{int(timestamp)}\n"
        f"nonce:{nonce}"
    )


def _auth_task_message(purpose: str, task_id: str, timestamp: int,
                       nonce: str) -> str:
    """Canonical task-scoped message for get / cancel / list."""
    return (
        _AUTH_TASK_DOMAIN_FMT.format(purpose=purpose) + "\n"
        f"task_id:{task_id}\n"
        f"timestamp:{int(timestamp)}\n"
        f"nonce:{nonce}"
    )


# secp256k1 curve order. Signatures must be canonical low-s (EIP-2 style):
# the (r, n-s) malleation of a valid signature recovers to the SAME address
# with DIFFERENT bytes, which would mint a fresh replay-cache digest and
# defeat single-use. This matters because the legacy REST GET carries the
# signature in the query string, and query strings land in access logs —
# without low-s enforcement, log read access would buy signature replay.
_SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_SECP256K1_HALF_N = _SECP256K1_N // 2


def _canonical_signature_hex(signature: str) -> str:
    """Canonical hex form of a signature for replay-digest purposes.

    Without this, the same signature bytes submitted as "0xAB..", "ab.." or
    " 0xab.. " would hash to different replay digests while recovering to
    the same address — a trivial single-use bypass."""
    sig = str(signature or "").strip()
    if sig[:2].lower() == "0x":
        sig = sig[2:]
    return sig.lower()


def _auth_digest(message: str, signature: str) -> str:
    """Replay-cache key: canonical message + canonical signature bytes.

    Digests the 65 canonical bytes returned by ``require_low_s`` (low-s
    enforced, v normalized 0->27 / 1->28), so every re-encoding of the same
    signing operation — v 27<->0 / 28<->1 flips, hex case, 0x prefix,
    surrounding whitespace — hashes to one canonical key. ``message`` stays
    in the digest to bind the signature to the specific signed message.

    ``require_low_s`` raising ValueError here is unreachable: every call
    site runs ``_recover_eip191_signer`` (which applies the same guard) on
    the same signature first and bails on failure. Fail closed anyway: the
    malformed input maps to the pre-poisoned ``_AUTH_DIGEST_MALFORMED``
    sentinel, which the replay guard rejects with the existing
    "Signature already used (replay rejected)." payload — no 500, no new
    error oracle.
    """
    from sincor2.sig_canonical import require_low_s
    try:
        raw = require_low_s(signature)
    except ValueError:
        return _AUTH_DIGEST_MALFORMED
    return hashlib.sha256(message.encode() + raw).hexdigest()


def _recover_eip191_signer(message: str, signature: str) -> Optional[str]:
    """Recover the checksummed signer address of an EIP-191 personal_sign
    signature. Returns None on ANY failure (bad hex, wrong length, bad v,
    high-s malleation, missing library) — callers fail closed."""
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        from sincor2.sig_canonical import require_low_s
    except ImportError:  # eth_account is a hard dependency; fail closed if absent
        return None
    try:
        raw = require_low_s(bytes.fromhex(_canonical_signature_hex(signature)))
        return str(Account.recover_message(encode_defunct(text=message), signature=raw))
    except Exception:
        # Malformed, wrong length, or non-canonical high-s (possible
        # (r, n-s) malleation): refuse. Callers fail closed.
        return None


def _extract_auth_fields(source: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Pull caller-auth fields from a params dict (camelCase or snake_case)."""
    src = source or {}
    return {
        "agent_label": str(
            src.get("agentId") or src.get("agent_id")
            or src.get("callerId") or src.get("caller_id") or ""
        ),
        "signature": str(src.get("authSignature") or src.get("auth_signature") or ""),
        "timestamp": src.get("authTimestamp", src.get("auth_timestamp")),
        "nonce": str(src.get("authNonce") or src.get("auth_nonce") or ""),
        # Claimed wallet for create/list: the server accepts the signature
        # only when the recovered address equals this claim.
        "owner_wallet": str(
            src.get("ownerWallet") or src.get("owner_wallet") or ""
        ).strip().lower(),
    }


def _parse_auth_timestamp(value: Any) -> Optional[int]:
    """Parse a unix-epoch auth timestamp, enforcing the freshness window."""
    try:
        ts = int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None
    if ts <= 0 or abs(time.time() - ts) > _AUTH_MAX_SKEW_S:
        return None
    return ts


def _auth_replay_seen(digest: str) -> bool:
    """Single-use guard: True if this exact signed message was already
    accepted (replay). Marks fresh digests as seen."""
    now = time.time()
    with _auth_lock:
        if len(_auth_seen) > _AUTH_REPLAY_MAX:
            for key in [k for k, exp in _auth_seen.items() if exp <= now]:
                _auth_seen.pop(key, None)
            while len(_auth_seen) > _AUTH_REPLAY_MAX:
                # Never evict the malformed-signature sentinel: it must stay
                # consumed so the fail-closed path in _auth_digest keeps
                # rejecting with the existing replay payload.
                victim = next(k for k in _auth_seen if k != _AUTH_DIGEST_MALFORMED)
                _auth_seen.pop(victim, None)
        if digest in _auth_seen:
            return True
        _auth_seen[digest] = now + _AUTH_MAX_SKEW_S
        return False


def _auth_http_status(payload: Dict[str, Any]) -> int:
    """HTTP status for an auth error payload (401/403); 400 fallback."""
    try:
        code = (payload.get("error") or {}).get("code")
    except AttributeError:
        return 400
    return _AUTH_HTTP_STATUS.get(code, 400)


def _queue_unavailable_response(payload: Dict[str, Any]):
    """HTTP 503 + Retry-After for _ERR_QUEUE_UNAVAILABLE (C2, P2 audit).

    The job was NOT accepted and nothing ran — the caller decides whether
    to retry. The Retry-After hint carries the queue's advised backoff.
    """
    from flask import jsonify

    try:
        data = (payload.get("error") or {}).get("data") or {}
        retry_after = int(data.get("retry_after_seconds") or 30)
    except (AttributeError, TypeError, ValueError):
        retry_after = 30
    return jsonify(payload), 503, {"Retry-After": str(retry_after)}


def _payload_error_code(payload: Any) -> Any:
    try:
        return (payload.get("error") or {}).get("code")
    except AttributeError:
        return None


def _verify_create_auth(params: Dict[str, Any], skill_id: str,
                        rpc_id: Any = None) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Authenticate a task-creation request.

    Returns ``(owner_wallet, None)`` on success, or ``(None, error_payload)``
    on failure. The owner is the EIP-191 recovered signer address — never the
    self-declared caller_id — and it must equal the caller's ownerWallet
    claim (a signature over any other message recovers to a random address
    and is rejected here).
    """
    auth = _extract_auth_fields(params)
    ts = _parse_auth_timestamp(auth["timestamp"])
    if not auth["signature"] or ts is None or not auth["nonce"] or not auth["owner_wallet"]:
        return None, _err(
            "Caller authentication required: send authSignature + "
            "authTimestamp + authNonce (unique per call) + ownerWallet, with "
            "authSignature a valid EIP-191 personal_sign signature of the "
            "task-create message by the ownerWallet key.",
            code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id,
        )
    message = _auth_create_message(auth["agent_label"], skill_id, ts, auth["nonce"])
    signer = _recover_eip191_signer(message, auth["signature"])
    if not signer or signer.lower() != auth["owner_wallet"]:
        return None, _err("Invalid caller signature (does not match ownerWallet).",
                           code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id)
    digest = _auth_digest(message, auth["signature"])
    if _auth_replay_seen(digest):
        return None, _err("Signature already used (replay rejected).",
                           code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id)
    return signer.lower(), None


def _verify_task_auth(params: Optional[Dict[str, Any]], task: "A2ATask",
                      purpose: str, rpc_id: Any = None) -> Optional[Dict[str, Any]]:
    """Authorize a get/cancel on an existing task. Returns None when
    authorized, otherwise an error payload (401 missing/bad auth, 403
    wrong owner)."""
    owner = (getattr(task, "owner_wallet", "") or "").strip().lower()
    if not owner:
        # Tasks created before caller-ownership have no verified owner; they
        # cannot be read or cancelled through the authenticated API. (403, not
        # 404: the task exists, the caller is just never its owner.)
        return _err(
            "Task predates caller-ownership and has no verified owner; "
            "it cannot be read or cancelled through this API.",
            code=_ERR_FORBIDDEN, rpc_id=rpc_id,
        )
    auth = _extract_auth_fields(params)
    ts = _parse_auth_timestamp(auth["timestamp"])
    if not auth["signature"] or ts is None or not auth["nonce"]:
        return _err(
            f"Caller authentication required: sign the task-{purpose} message "
            "for this task_id (EIP-191 personal_sign) and send authSignature "
            "+ authTimestamp + authNonce (unique per call).",
            code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id,
        )
    message = _auth_task_message(purpose, task.id, ts, auth["nonce"])
    signer = _recover_eip191_signer(message, auth["signature"])
    if not signer:
        return _err("Invalid caller signature.", code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id)
    digest = _auth_digest(message, auth["signature"])
    if _auth_replay_seen(digest):
        return _err("Signature already used (replay rejected).",
                    code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id)
    if signer.lower() != owner:
        return _err("Only the task owner can read or cancel this task.",
                    code=_ERR_FORBIDDEN, rpc_id=rpc_id)
    return None


def _verify_list_auth(params: Optional[Dict[str, Any]],
                      rpc_id: Any = None) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Authenticate a tasks/list request. Returns ``(owner_wallet, None)`` or
    ``(None, error_payload)``. The list message carries no task_id, so the
    replay guard is what stops a captured signature from re-listing the
    victim's tasks inside the freshness window."""
    auth = _extract_auth_fields(params)
    ts = _parse_auth_timestamp(auth["timestamp"])
    if not auth["signature"] or ts is None or not auth["nonce"] or not auth["owner_wallet"]:
        return None, _err(
            "Caller authentication required: sign the task-list message "
            "(EIP-191 personal_sign) and send authSignature + authTimestamp "
            "+ authNonce (unique per call) + ownerWallet.",
            code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id,
        )
    message = _auth_task_message("list", "", ts, auth["nonce"])
    signer = _recover_eip191_signer(message, auth["signature"])
    if not signer or signer.lower() != auth["owner_wallet"]:
        return None, _err("Invalid caller signature (does not match ownerWallet).",
                           code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id)
    digest = _auth_digest(message, auth["signature"])
    if _auth_replay_seen(digest):
        return None, _err("Signature already used (replay rejected).",
                           code=_ERR_AUTH_REQUIRED, rpc_id=rpc_id)
    return signer.lower(), None


def _auth_bid_message(purpose: str, task_id: str, agent_id: str,
                      payload: str, timestamp: int, nonce: str) -> str:
    """Canonical bid message for the marketplace commit/reveal routes.

    Binds the signature to the exact bid action: purpose
    (commit|reveal|place), task, bidding agent, and the action payload
    (the commitment hex for commit; ``bid_axm:nonce`` for reveal;
    ``bid_axm:estimated_seconds`` for a legacy plaintext "place" bid).
    A captured commit signature cannot be replayed as a reveal or
    retargeted to another task/agent.
    """
    return (
        f"{_AUTH_BID_DOMAIN_FMT.format(purpose=purpose)}\n"
        f"task_id:{task_id}\n"
        f"agent_id:{agent_id}\n"
        f"payload:{payload}\n"
        f"timestamp:{int(timestamp)}\n"
        f"nonce:{nonce}"
    )


def _server_bound_bidder_wallet(body: Optional[Dict[str, Any]], *,
                                purpose: str, task_id: str, agent_id: str,
                                payload: str) -> Optional[str]:
    """Recover the bidder wallet from an EIP-191 bid signature (W-77).

    Returns the recovered wallet (lowercased), or None when the request is
    unsigned, the signature is invalid/stale/replayed, or required fields
    are missing.  Callers bind the recovered wallet to the agent's
    registered wallet — a client-supplied ``agent_id`` is NEVER trusted
    for attribution on its own.
    """
    src = body or {}
    auth = _extract_auth_fields(src)
    ts = _parse_auth_timestamp(auth["timestamp"])
    if (not auth["signature"] or ts is None or not auth["nonce"]
            or not task_id or not agent_id):
        return None
    message = _auth_bid_message(purpose, task_id, agent_id, payload,
                                ts, auth["nonce"])
    signer = _recover_eip191_signer(message, auth["signature"])
    if not signer:
        return None
    digest = _auth_digest(message, auth["signature"])
    if _auth_replay_seen(digest):
        return None
    return signer.lower()


def _server_bound_poster_id(body: Optional[Dict[str, Any]]) -> Optional[str]:
    """Derive the marketplace task poster from an EIP-191 signature (P3 item
    14 / G2.15). Returns the recovered wallet (lowercased), or None when the
    request is unsigned, the signature is invalid/stale/replayed, or no skill
    is present. Client-supplied poster_id / agent_id are NEVER trusted for
    attribution — unsigned posts are anonymous and can never divert
    ghost-slash re-auction credit."""
    src = body or {}
    auth = _extract_auth_fields(src)
    ts = _parse_auth_timestamp(auth["timestamp"])
    skill = str(src.get("skill") or src.get("skill_id") or "").strip().lower()
    if not auth["signature"] or ts is None or not auth["nonce"] or not skill:
        return None
    message = _auth_market_create_message(skill, ts, auth["nonce"])
    signer = _recover_eip191_signer(message, auth["signature"])
    if not signer:
        return None
    digest = _auth_digest(message, auth["signature"])
    if _auth_replay_seen(digest):
        return None
    return signer.lower()


def _task_to_rpc(task: A2ATask, history_length: Optional[int] = None) -> Dict[str, Any]:
    """Serialise a task to the A2A v1.0.1 Task JSON shape."""
    # Build status message from most recent agent output
    status_message: Optional[Dict[str, Any]] = None
    if task.output:
        status_message = {
            "messageId":  str(uuid.uuid4()),
            "role":       "agent",
            "parts":      [{"text": task.output}],
            "contextId":  task.context_id,
            "taskId":     task.id,
        }
    elif task.error:
        status_message = {
            "messageId":  str(uuid.uuid4()),
            "role":       "agent",
            "parts":      [{"text": f"Error: {task.error}"}],
            "contextId":  task.context_id,
            "taskId":     task.id,
        }

    d: Dict[str, Any] = {
        "id":        task.id,
        "contextId": task.context_id,
        "ownerWallet": task.owner_wallet,
        "status": {
            "state":     task.state.value,
            "timestamp": task.updated_at,
        },
        "artifacts": [a.to_dict() for a in task.artifacts],
        "metadata":  task.metadata,
    }
    if status_message:
        d["status"]["message"] = status_message

    # Include history if requested
    if history_length is None or history_length > 0:
        msgs = task.history
        if history_length is not None:
            msgs = msgs[-history_length:]
        d["history"] = [m.to_dict() for m in msgs]
    else:
        d["history"] = []

    return d


# ---------------------------------------------------------------------------
# Business logic — v1.0.1 method handlers
# ---------------------------------------------------------------------------

def _extract_send_params(body: Dict[str, Any]):
    """Parse params from a message/send or legacy tasks/send body.

    Returns (rpc_id, skill_id, context_id, caller_id, input_text, tx_hash,
             axm_paid, history_length, error_response).

    Parameter precedence (first non-empty value wins):
      - Canonical A2A v1.0.1: ``params.message`` object (camelCase fields).
      - Legacy flat params: top-level camelCase fields in ``params``.
      - Legacy snake_case: top-level snake_case fields in ``params``.
    All three shapes are accepted so existing integrations continue to work.
    """
    rpc_id = body.get("id")
    params = body.get("params") or body  # tolerate bare params

    # v1.0.1: params = {message: Message, configuration?: SendMessageConfiguration}
    # legacy: params has skillId / sessionId / callerId at top level
    msg_obj      = params.get("message") or {}
    configuration = params.get("configuration") or {}

    skill_id   = (params.get("skillId") or params.get("skill_id") or params.get("skill") or
                  (msg_obj.get("metadata") or {}).get("skillId") or
                  (msg_obj.get("metadata") or {}).get("skill") or
                  (msg_obj.get("metadata") or {}).get("skill_id") or "")
    context_id = (params.get("contextId") or params.get("sessionId") or
                  params.get("session_id") or msg_obj.get("contextId") or
                  str(uuid.uuid4()))
    caller_id  = (params.get("callerId") or params.get("caller_id") or
                  msg_obj.get("metadata", {}).get("callerId", "anonymous"))
    tx_hash    = (params.get("txHash") or params.get("tx_hash") or
                  (msg_obj.get("metadata") or {}).get("txHash"))
    axm_paid   = int(params.get("axmPaidWei") or params.get("axm_paid_wei") or
                     (msg_obj.get("metadata") or {}).get("axmPaidWei", 0))
    history_length: Optional[int] = configuration.get("historyLength")

    # Resolve input text from Message.parts or plain string
    if isinstance(msg_obj, str):
        input_text = msg_obj
    else:
        parts = msg_obj.get("parts") or []
        input_text = " ".join(
            p.get("text", "") for p in parts if isinstance(p, dict)
        )

    return (rpc_id, skill_id, context_id, caller_id, input_text,
            tx_hash, axm_paid, history_length)


def _reconcile_axm_paid(tx_hash: Optional[str], claimed_wei: int,
                       rpc_id: Any) -> tuple:
    """Reconcile a caller-supplied axmPaidWei against the chain.

    The on-chain Transfer total (via PaymentVerifier.verified_amount_wei)
    always wins over the claim; a mismatch is corrected and logged. When the
    chain cannot be read (dev/test bypass, simulated tx) the claim is kept.
    A transient RPC outage fails closed with a -32001 error — never with the
    untrusted claim.

    Returns (amount_wei, error_dict_or_None).
    """
    if not tx_hash:
        return claimed_wei, None
    try:
        chain_amount = PaymentVerifier.verified_amount_wei(tx_hash)
    except PaymentVerifier.PaymentRpcError as exc:
        logger.error(
            "A2A payment amount unreadable for tx %s: %s", tx_hash, exc,
        )
        return None, _err(
            f"Payment tx {tx_hash} amount could not be verified on Base. "
            "Retry once the network is reachable.",
            code=-32001, rpc_id=rpc_id,
        )
    if chain_amount is None:
        return claimed_wei, None
    if chain_amount != claimed_wei:
        logger.warning(
            "A2A payment amount corrected: caller claimed %d wei, "
            "chain shows %d wei (tx %s)",
            claimed_wei, chain_amount, tx_hash,
        )
    return chain_amount, None


def _extract_payment_params(body: Dict[str, Any]):
    """Extract (quote_id, idempotency_key) from a send body.

    Accepts the same shapes as :func:`_extract_send_params` (flat
    camelCase / snake_case params, or message metadata), plus the
    route-injected ``_idempotency_key`` (the HTTP ``Idempotency-Key``
    header, copied into the body by the route layer).
    """
    params = body.get("params") or body
    msg_obj = params.get("message") or {}
    metadata = (msg_obj.get("metadata") or {}) if isinstance(msg_obj, dict) else {}
    quote_id = (
        params.get("quoteId") or params.get("quote_id")
        or metadata.get("quoteId") or metadata.get("quote_id") or ""
    )
    idem_key = (
        body.get("_idempotency_key")
        or params.get("idempotencyKey") or params.get("idempotency_key")
        or metadata.get("idempotencyKey") or metadata.get("idempotency_key")
        or ""
    )
    return str(quote_id or ""), str(idem_key or "")


def _min_payment_confirmations() -> int:
    try:
        return max(
            1, int(os.getenv("SINCOR_A2A_MIN_CONFIRMATIONS", "1") or "1"))
    except (TypeError, ValueError):
        return 1


def _mark_bound_payment_credit_due(payment: Optional[Dict[str, Any]],
                                   *, task_id: str,
                                   reason: str) -> None:
    """Audit fix 1b: move a consumed payment to terminal credit_due.

    Fail-open by design (a ledger hiccup must not mask the original
    execution error), but loud: the credit transition is the record
    that the caller's AXM is owed back through the credit ledger.
    """
    if not payment:
        return
    try:
        credit = _payment_binding.mark_credit_due(
            payment["tx_hash"], CHAIN_ID, reason=reason,
            task_id=task_id)
        if credit is not None:
            logger.warning(
                "A2A payment %s moved to credit_due (task %s, %s)",
                payment["tx_hash"], task_id, reason)
    except Exception:  # noqa: BLE001
        logger.exception(
            "credit_due transition failed for tx %s (task %s)",
            payment.get("tx_hash"), task_id)


def _bind_paid_send(*, tx_hash: str, skill_id: str, skill_price: int,
                    owner_wallet: str, quote_id: str, idem_key: str,
                    input_text: str, claimed_wei: int, rpc_id: Any,
                    history_length: Optional[int] = None) -> Dict[str, Any]:
    """Verify + atomically reserve a paid send's txHash (audit fix 1a).

    Chain validation is per-call against THIS call's expectations —
    sender (the authenticated caller wallet) must have sent >= the
    skill price to the treasury, the receipt must sit at the required
    confirmation depth — and the hash is then consumed exactly once via
    :mod:`sincor2.a2a_payment_binding` BEFORE the task is created.

    Returns a dict with one of:
      * ``{"axm_paid": int, "payment": record|None}`` — proceed.
      * ``{"existing_response": dict}`` — same caller + same quote
        retry whose task already exists; return it verbatim.
      * ``{"error": dict}`` — JSON-RPC error payload to return.
    """
    digest = _payment_binding.payload_digest_for(
        skill_id, owner_wallet, input_text)

    # Replay adjudication FIRST (founder-specified): a hash that is
    # already consumed is decided from the binding record alone — same
    # caller + same quote/implicit ref + same skill routes to the
    # idempotent path (existing task / resume); anything else is an
    # immediate 409, including a replay aimed at a higher-priced skill
    # (which must NOT be masked by an amount error).
    existing = _payment_binding.get_payment(tx_hash, CHAIN_ID)
    if existing is not None:
        if existing["state"] == _payment_binding.STATE_CREDIT_DUE:
            return {"error": _err(
                "Payment is in a terminal credit_due state and cannot "
                "be re-spent directly; redeem it through the credit "
                "ledger.",
                code=-32002, rpc_id=rpc_id,
                data={"error": "credit_due", "http_status": 409,
                      "tx_hash": _payment_binding.normalize_tx_hash(tx_hash)},
            )}
        expected_ref = _payment_binding.claim_ref_for(
            quote_id=quote_id or "", caller_wallet=owner_wallet,
            skill_id=skill_id, payload_digest=digest)
        if existing["caller_wallet"] == owner_wallet.lower() and \
                existing["claim_ref"] == expected_ref and \
                existing["skill_id"] == skill_id:
            if existing.get("task_id"):
                task = _get_task(existing["task_id"])
                if task is not None:
                    return {"existing_response": _rpc_ok(
                        _task_to_rpc(task, history_length=history_length),
                        rpc_id=rpc_id)}
            # Reserved but never dispatched (crash window): resume.
            return {"axm_paid": int(existing["amount_wei"]),
                    "payment": existing}
        return {"error": _err(
            "Payment txHash already consumed for a different caller, "
            "quote, or skill.",
            code=-32002, rpc_id=rpc_id,
            data={"error": "conflict", "http_status": 409,
                  "tx_hash": _payment_binding.normalize_tx_hash(tx_hash)},
        )}

    try:
        details = PaymentVerifier.verified_transfer_details(tx_hash)
    except PaymentVerifier.PaymentRpcError as exc:
        logger.error(
            "A2A payment verification unreadable for tx %s: %s",
            tx_hash, exc)
        return {"error": _err(
            f"Payment tx {tx_hash} amount could not be verified on "
            "Base. Retry once the network is reachable.",
            code=-32001, rpc_id=rpc_id,
            data={"error": "payment_unverifiable", "retryable": True},
        )}
    if details is None or details.get("verification") == "dev_bypass":
        # No receipt data could be read. Against a real chain this is
        # exactly the case the boolean verifier also rejects (unmined /
        # failed / malformed), so production stays fail-closed via
        # is_verified below; the proceed-branch is reachable only when
        # the legacy verifier accepts without chain data (dev/test
        # seams). The chain data is not binding-grade, but the LEDGER
        # claim is (Base44 round 2): the tx is consumed through the
        # same reserve_payment registry claim the binding path uses,
        # BEFORE reconciling — a hash the registry already holds (for
        # any other entitlement) is refused, never silently re-spent.
        if not PaymentVerifier.is_verified(tx_hash, skill_price):
            return {"error": _err(
                f"Payment tx {tx_hash} could not be verified on Base. "
                "Ensure the transfer is confirmed (≥1 block).",
                code=-32001, rpc_id=rpc_id,
            )}
        logger.warning(
            "A2A payment for tx %s accepted via legacy verifier without "
            "binding-grade chain data", tx_hash)
        try:
            res = _payment_binding.reserve_payment(
                tx_hash=tx_hash, chain_id=CHAIN_ID, skill_id=skill_id,
                caller_wallet=owner_wallet, amount_wei=skill_price,
                quote_id=quote_id or "", payload_digest=digest,
                idempotency_key=idem_key or "",
            )
        except _payment_binding.PaymentBindingError as exc:
            data: Dict[str, Any] = {"error": exc.kind, **exc.detail}
            if exc.kind in ("conflict", "credit_due"):
                data["http_status"] = 409
            return {"error": _err(
                f"Payment rejected ({exc.kind}): {exc}",
                code=-32002, rpc_id=rpc_id, data=data,
            )}
        axm_paid, pay_err = _reconcile_axm_paid(
            tx_hash, claimed_wei, rpc_id)
        if pay_err:
            return {"error": pay_err}
        return {"axm_paid": axm_paid, "payment": res["payment"]}

    sender_total = int(
        details.get("sender_totals", {}).get(owner_wallet.lower(), 0))
    if sender_total < skill_price:
        if int(details.get("total_wei", 0)) >= skill_price:
            return {"error": _err(
                "Payment sender does not match the authenticated caller "
                "wallet. The AXM transfer must originate from "
                "ownerWallet.",
                code=-32002, rpc_id=rpc_id,
                data={"error": "sender_mismatch", "http_status": 403},
            )}
        return {"error": _err(
            f"Payment tx {tx_hash} could not be verified on Base. "
            "Ensure the transfer is confirmed (≥1 block).",
            code=-32001, rpc_id=rpc_id,
            data={"error": "amount_insufficient"},
        )}
    confirmations = details.get("confirmations")
    if confirmations is None or confirmations < _min_payment_confirmations():
        return {"error": _err(
            f"Payment tx {tx_hash} does not yet have the required "
            f"{_min_payment_confirmations()} confirmation(s).",
            code=-32001, rpc_id=rpc_id,
            data={"error": "confirmation_depth",
                  "confirmations": confirmations, "retryable": True},
        )}

    try:
        res = _payment_binding.reserve_payment(
            tx_hash=tx_hash, chain_id=CHAIN_ID, skill_id=skill_id,
            caller_wallet=owner_wallet, amount_wei=skill_price,
            quote_id=quote_id or "", payload_digest=digest,
            idempotency_key=idem_key or "",
        )
    except _payment_binding.PaymentBindingError as exc:
        data: Dict[str, Any] = {"error": exc.kind, **exc.detail}
        if exc.kind in ("conflict", "credit_due"):
            data["http_status"] = 409
        return {"error": _err(
            f"Payment rejected ({exc.kind}): {exc}",
            code=-32002, rpc_id=rpc_id, data=data,
        )}
    payment = res["payment"]
    if res["outcome"] == "already_reserved" and payment.get("task_id"):
        existing = _get_task(payment["task_id"])
        if existing is not None:
            return {"existing_response": _rpc_ok(
                _task_to_rpc(existing, history_length=history_length),
                rpc_id=rpc_id)}
        # Reserved but never dispatched (crash window): fall through and
        # let this call create + attach the task (resume semantics).
    return {"axm_paid": int(details["total_wei"]), "payment": payment}


def _handle_send(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle message/send (and legacy tasks/send) JSON-RPC call.

    Audit fix 1b: when the caller supplies an Idempotency-Key (header,
    copied into the body by the route layer, or an explicit body field),
    the paid send runs through the a2a_idempotency store — the wiring
    the audit found missing. The fingerprint binds the key to the
    LOGICAL request (skill + txHash + quote + input); the per-attempt
    auth signature is deliberately excluded because the auth replay
    guard forces a fresh nonce on every attempt, so a legitimate retry
    can never be byte-identical. Same key + same logical request ->
    the original response, no re-charge, no re-consumption. Same key +
    different request -> 422. Concurrent duplicate -> in-flight error.
    Errors never consume the key.
    """
    _quote_id_pre, idem_key = _extract_payment_params(body)
    if not idem_key:
        return _handle_send_inner(body)
    (rpc_id, skill_id, _ctx, _caller, input_text,
     tx_hash, _paid, _hist) = _extract_send_params(body)
    if not _valid_idempotency_key(idem_key):
        return _err(
            "Invalid Idempotency-Key: 1-128 chars of [A-Za-z0-9-_.]",
            code=-32602, rpc_id=rpc_id,
            data={"error": "invalid_idempotency_key",
                  "http_status": 400},
        )
    fingerprint = request_fingerprint("a2a.send", {
        "skill_id": skill_id,
        "tx_hash": _payment_binding.normalize_tx_hash(tx_hash or ""),
        "quote_id": _quote_id_pre,
        "input": input_text,
    })
    store = idempotency_store()
    outcome, stored = store.begin(idem_key, "a2a.send", fingerprint)
    if outcome == "replay" and stored is not None:
        return stored["body"]
    if outcome == "inflight":
        return _err(
            "A request with this Idempotency-Key is already in "
            "progress.",
            code=-32002, rpc_id=rpc_id,
            data={"error": "in_flight", "retryable": True},
        )
    if outcome == "conflict":
        return _err(
            "Idempotency-Key was already used with a different "
            "request.",
            code=-32002, rpc_id=rpc_id,
            data={"error": "idempotency_conflict", "http_status": 422},
        )
    try:
        result = _handle_send_inner(body)
    except Exception:
        store.discard(idem_key)
        raise
    if isinstance(result, dict) and "result" in result \
            and "error" not in result:
        store.complete(idem_key, 200, result)
    else:
        store.discard(idem_key)
    return result


def _handle_send_inner(body: Dict[str, Any]) -> Dict[str, Any]:
    """The send pipeline proper (see _handle_send for the wrapper)."""
    (rpc_id, skill_id, context_id, caller_id, input_text,
     tx_hash, axm_paid, history_length) = _extract_send_params(body)
    quote_id, idem_key = _extract_payment_params(body)

    params = body.get("params") or body
    msg_obj = params.get("message") or {}

    # --- Caller authentication (P3 item 14) ---------------------------------
    # The task is bound to the EIP-191 recovered signer wallet; caller_id
    # stays a display label for quota/reputation and is never trusted for
    # ownership. Auth runs before skill/payment logic (fail fast).
    owner_wallet, auth_err = _verify_create_auth(params, skill_id, rpc_id)
    if auth_err:
        return auth_err

    # --- Validate skill --------------------------------------------------
    skill = next((s for s in SINCOR_SKILLS if s.id == skill_id), None)
    if not skill:
        valid = [s.id for s in SINCOR_SKILLS]
        return _err(
            f"Unknown skill '{skill_id}'. Valid skills: {valid}",
            code=-32602, rpc_id=rpc_id,
        )

    offered_token = (
        params.get("token") or params.get("asset") or params.get("primary_token")
        or (msg_obj.get("metadata") or {}).get("token")
        or (msg_obj.get("metadata") or {}).get("asset")
        or (msg_obj.get("metadata") or {}).get("primary_token")
    )
    reject_msg = _reject_non_axm(offered_token)
    if reject_msg:
        return _err(reject_msg, code=-32002, rpc_id=rpc_id)

    gate = validate_skill_input(
        skill_id=skill.id,
        schema=skill.input_schema or None,
        params=params if isinstance(params, dict) else {},
        msg_obj=msg_obj,
        input_text=input_text,
    )
    if skill.input_schema and not gate.ok:
        return _err(
            f"Invalid params: {len(gate.errors)} schema error(s) for skill '{skill_id}'",
            code=-32602,
            rpc_id=rpc_id,
            data={
                "skillId": skill_id,
                "source": gate.source,
                "errors": [err.to_dict() for err in gate.errors],
            },
        )
    if not input_text:
        if gate.payload is not None:
            input_text = (
                gate.payload if isinstance(gate.payload, str) else json.dumps(gate.payload)
            )
        else:
            return _err("No input text found in message.parts", code=-32602, rpc_id=rpc_id)

    # --- Verified caller identity -----------------------------------------
    # Recovered EIP-191 signer wallet (None when the caller presented no
    # valid signature). Reputation is keyed on this wallet; the self-declared
    # caller_id below is UNTRUSTED-INPUT KEYED (rotating IDs used to evade
    # reputation, and anyone can claim a victim's ID for the priority flag).
    verified_wallet = _resolve_verified_wallet(
        skill_id=skill_id,
        params=params if isinstance(params, dict) else None,
        msg_obj=msg_obj if isinstance(msg_obj, dict) else None,
        input_text=input_text,
    )

    # --- Reputation score → priority flag --------------------------------
    # Score under the verified wallet when present; unsigned callers fall
    # back to caller_id in a SEPARATE trust domain (id:<caller_id>) so they
    # can never reach another wallet's rows by declaring its address.
    # UNTRUSTED-INPUT KEYED for the unsigned path — see _reputation_key.
    caller_reputation = _reputation_ledger.score(
        _reputation_key(verified_wallet, caller_id)
    )
    is_high_rep = caller_reputation >= REPUTATION_HIGH_THRESHOLD

    # --- Free-quota check (G2.6: verified identity, not caller_id) ---------
    # The self-declared caller_id no longer grants free calls — rotating it
    # was an unlimited-free-call bypass. Only a fresh EIP-191 quota signature
    # from the caller's wallet establishes quota identity, and the quota is
    # consumed atomically so concurrent requests cannot overshoot it.
    quota_identity = _resolve_quota_identity(
        skill_id=skill_id, params=params, msg_obj=msg_obj, input_text=input_text,
    )
    free_call = _free_quota_tracker.consume_if_available(quota_identity or "", skill)

    # --- Wave 1 daily ration (universal layer, registered agents) --------
    # Every skill carries 3 free calls per registered agent per UTC day.
    # Identity is a verified wallet (quota signer, verified wallet, or
    # task owner — never the self-declared caller_id) that owns a record
    # in the inbound agent registry. Lifetime top-5 quota is consumed
    # first, so the daily ration only fires once it is exhausted or for
    # skills outside the top 5. A daily-ration call is a free call: no
    # payment gate, no fee record (see maybe_record_a2a_platform_fee's
    # free_call skip, driven by task.metadata["free_call"] below).
    daily_ration_call = False
    # Audit fix 1a state: the payment bound by the gate below (declared
    # here so every path through the gate can read it).
    bound_payment: Optional[Dict[str, Any]] = None
    if not free_call:
        daily_identity = quota_identity or verified_wallet or owner_wallet
        if daily_identity and _is_registered_agent_wallet(daily_identity):
            _ip: Optional[str] = None
            try:
                from flask import has_request_context, request as _flask_request

                if has_request_context():
                    _ip = abuse_client_ip(
                        _flask_request.remote_addr,
                        environ=_flask_request.environ,
                    )
            except Exception:  # noqa: BLE001 - IP cap is best-effort here
                _ip = None
            daily_ration_call = _free_quota_tracker.consume_daily_if_available(
                daily_identity, skill, ip=_ip,
            )
            if daily_ration_call:
                free_call = True

    # --- Payment gate (skip for free calls, axiom-payment skill, and when
    # simulated verification is explicitly opted in — Base44 fix #1) -----
    skip_payment = _simulated_verification_mode() or free_call

    if not skip_payment and skill_id != "axiom-payment":
        skill_price = _price_engine.get_price(skill_id)
        if not tx_hash:
            if quota_identity is not None and skill.id in FREE_QUOTA_SKILLS:
                return _err(
                    f"Free quota exhausted for this wallet on skill '{skill_id}' "
                    f"({skill.free_quota} free calls per wallet). Pay "
                    f"{skill_price / 10**18:.4f} AXM to continue: call "
                    "/api/a2a/quote for the amount and treasury address, send "
                    "the transfer on Base, then include txHash.",
                    code=-32000, rpc_id=rpc_id,
                )
            return _err(
                "Payment required. Call /api/a2a/quote to get the AXM amount and "
                "treasury address, send the transfer on Base, then include txHash. "
                f"Current price: {skill_price / 10**18:.4f} AXM",
                code=-32000, rpc_id=rpc_id,
            )
        # Audit fix 1a: the payment is bound to this caller, this skill,
        # and this quote, checked for confirmation depth, and consumed
        # atomically BEFORE the task exists — a hash can never pay twice.
        # G2.5 is preserved: axm_paid is the chain amount, never the claim.
        bound = _bind_paid_send(
            tx_hash=tx_hash, skill_id=skill_id, skill_price=skill_price,
            owner_wallet=owner_wallet, quote_id=quote_id,
            idem_key=idem_key, input_text=input_text,
            claimed_wei=axm_paid, rpc_id=rpc_id,
            history_length=history_length,
        )
        if bound.get("error"):
            return bound["error"]
        if bound.get("existing_response"):
            return bound["existing_response"]
        axm_paid = bound["axm_paid"]
        bound_payment = bound.get("payment")

    # G2.5: a free call carries no verified payment — recording the
    # caller's axmPaidWei claim would be fiction (and an oversized claim
    # overflows downstream INTEGER columns). Record zero.
    # (Free quota was already atomically consumed by consume_if_available
    # in the G2.6 check above; no second consume here.)
    if free_call:
        if axm_paid:
            logger.info(
                "A2A free call: ignoring caller-supplied axmPaidWei=%d",
                axm_paid,
            )
        axm_paid = 0

    # --- Create task & enqueue (never block the gunicorn worker) ----------
    task = _new_task(
        skill_id=skill_id,
        input_text=input_text,
        caller_id=caller_id,
        session_id=context_id,
        axm_paid=axm_paid,
        tx_hash=tx_hash,
        owner_wallet=owner_wallet,
        verified_wallet=verified_wallet,
    )
    # Annotate high-rep, free-call, and verified quota identity in metadata
    task.metadata["high_rep_caller"] = is_high_rep
    task.metadata["free_call"] = free_call
    task.metadata["free_daily_ration"] = daily_ration_call
    task.metadata["verified_wallet"] = verified_wallet
    if quota_identity:
        task.metadata["quota_identity"] = quota_identity
    logger.info(
        "A2A task %s created  skill=%s caller=%s rep=%d high_rep=%s free=%s quota_id=%s",
        task.id, skill_id, caller_id, caller_reputation, is_high_rep, free_call,
        quota_identity or "-",
    )

    try:
        from sincor2.task_queue import QueueEnqueueError, enqueue

        job = enqueue("a2a.execute", {"task_id": task.id})
        task.metadata["queue_job_id"] = job.id
        _update_task(task)
        # Eager (tests) already finalized the A2A task; reload.
        task = _get_task(task.id) or task
    except QueueEnqueueError as exc:
        # C2 (P2 audit): the job was NOT accepted — nothing ran. Never
        # silently execute inline here; that changes failure semantics behind
        # the caller's back. Return a retriable error: the caller decides
        # whether to retry (HTTP 503 + Retry-After at the route layer).
        logger.warning("Queue unavailable for A2A task %s: %s", task.id, exc)
        _mark_bound_payment_credit_due(
            bound_payment, task_id=task.id, reason="enqueue_failed")
        return _err(
            f"queue_unavailable: {exc}",
            code=_ERR_QUEUE_UNAVAILABLE,
            rpc_id=rpc_id,
            data={
                "retryable": True,
                "retry_after_seconds": exc.retry_after,
                "task_id": task.id,
            },
        )
    except Exception as exc:
        # Unexpected (non-queue) failure on the enqueue path. The task record
        # exists but dispatch never started — surface it as a failure, still
        # without executing inline behind the caller's back.
        logger.exception("Enqueue path failed for A2A task %s: %s", task.id, exc)
        _update_task(task, state=TaskState.FAILED,
                     error=f"enqueue_failed: {exc}")
        _mark_bound_payment_credit_due(
            bound_payment, task_id=task.id, reason="enqueue_error")
        return _err(
            f"enqueue_failed: {exc}",
            code=_ERR_QUEUE_UNAVAILABLE,
            rpc_id=rpc_id,
            data={"retryable": True, "task_id": task.id},
        )

    if bound_payment is not None and tx_hash:
        try:
            _payment_binding.attach_task(tx_hash, CHAIN_ID, task.id)
        except Exception as exc:  # bookkeeping must never brick a send
            logger.warning(
                "payment attach failed for task %s: %s", task.id, exc)

    task_dict = _task_to_rpc(task, history_length=history_length)
    # Surface proof of settlement at top-level for convenience
    if "proof_of_settlement" in task.metadata:
        task_dict["proof_of_settlement"] = task.metadata["proof_of_settlement"]
    if is_high_rep:
        task_dict["priority"] = True
    return _rpc_ok(task_dict, rpc_id=rpc_id)


def _record_kya_telemetry(task: "A2ATask", output: Optional[str],
                          error: Optional[str]) -> None:
    """Record one A2A execution outcome into the KYA telemetry store.

    The agent key is the caller's reputation identity — the same
    ``_reputation_key`` the reputation ledger uses in
    ``_finalize_a2a_task`` — so telemetry, reputation, and the trust
    score all describe the same verified party. Outcome mapping: an
    error mentioning a timeout is a ``timeout``; any other error is
    an ``error``; a completed execution is a ``success``. Latency is
    the wall clock from task creation to finalization when the
    creation stamp parses, else None. This function NEVER raises:
    telemetry must not fail or alter the execution it describes.
    """
    try:
        from sincor2 import kya_telemetry

        if error:
            lowered = str(error).lower()
            outcome = (
                kya_telemetry.OUTCOME_TIMEOUT
                if ("timeout" in lowered or "timed out" in lowered)
                else kya_telemetry.OUTCOME_ERROR
            )
        else:
            outcome = kya_telemetry.OUTCOME_SUCCESS
        latency_ms: Optional[float] = None
        try:
            started = datetime.fromisoformat(str(task.created_at))
            if started.tzinfo is not None:
                latency_ms = max(
                    0.0,
                    (datetime.now(timezone.utc) - started)
                    .total_seconds() * 1000.0,
                )
        except Exception:
            latency_ms = None
        agent_key = _reputation_key(
            (task.metadata or {}).get("verified_wallet"), task.caller_id)
        kya_telemetry.record_execution_outcome(
            agent_key, outcome, skill_id=task.skill_id,
            latency_ms=latency_ms)
    except Exception as err:  # telemetry must never brick finalization
        logger.warning(
            "kya telemetry hook failed for task %s: %s", task.id, err)


def _finalize_a2a_task(task: "A2ATask", output: Optional[str], error: Optional[str]) -> Dict[str, Any]:
    """Persist swarm output, proof of settlement, and terminal task state.

    Called from the async worker (and the eager test path). Safe to invoke
    outside a Flask request context.
    """
    # KYA telemetry (recommendation #2 wiring): record this execution's
    # outcome before the terminal-state bookkeeping, in both the
    # success and error branches. Fail-open by construction.
    _record_kya_telemetry(task, output, error)
    if error:
        _update_task(task, state=TaskState.FAILED, error=error)
        _fire_toa_feedback(task, success=False)
        # Audit fix 1b: a paid execution that failed mid-run moves its
        # payment to the terminal credit_due state — the caller is owed
        # a credit-ledger redemption, and the hash can never be
        # re-spent directly on any skill.
        if task.tx_hash and task.axm_paid > 0 \
                and not task.metadata.get("free_call"):
            try:
                payment = _payment_binding.get_payment(
                    task.tx_hash, CHAIN_ID)
            except Exception:  # noqa: BLE001
                payment = None
            _mark_bound_payment_credit_due(
                payment, task_id=task.id, reason="execution_failed")
        return {"task_id": task.id, "state": task.state.value, "error": error}

    if output:
        artifact = A2AArtifact(
            artifact_id=str(uuid.uuid4()),
            parts=[{"text": output}],
            name="result",
        )
        task.artifacts.append(artifact)
        agent_msg = A2AMessage(
            message_id=str(uuid.uuid4()),
            role="agent",
            parts=[{"text": output}],
            context_id=task.context_id,
            task_id=task.id,
        )
        task.history.append(agent_msg)

    result_content = output or ""
    result_hash = hashlib.sha256((task.id + result_content).encode()).hexdigest()
    skill_id = task.skill_id
    caller_id = task.caller_id
    tx_hash = task.tx_hash
    axm_paid = task.axm_paid
    free_call = bool(task.metadata.get("free_call"))
    # Fee policy (locked 2026-09-26): 5 % platform fee, 100 % to treasury,
    # no burn.  Conversion to USDC/WETH is recorded as a pending obligation
    # until the swap executor is built.
    platform_fee_wei = _compute_platform_fee_wei(axm_paid)
    proof = {
        "task_id":             task.id,
        "skill_id":            skill_id,
        "caller_id":           caller_id,
        "tx_hash":             tx_hash or "",
        "axm_paid_wei":        str(axm_paid),
        "platform_fee_bps":    A2A_PLATFORM_FEE_BPS,
        "platform_fee_wei":    str(platform_fee_wei),
        "burn_amount_wei":     "0",
        "treasury_amount_wei": str(platform_fee_wei),
        "treasury":            TREASURY_WALLET,
        "fee_conversion": {
            "policy":  "convert to USDC/WETH before treasury deposit",
            "targets": list(FEE_CONVERSION_TARGETS),
            "status":  FEE_CONVERSION_STATUS_PENDING,
        },
        "result_hash":         result_hash,
        "settled_at":          _now(),
        "chain_id":            CHAIN_ID,
        "basescan_url":        (
            f"https://basescan.org/tx/{tx_hash}" if tx_hash else ""
        ),
        "free_call":           free_call,
    }
    _update_task(task, state=TaskState.COMPLETED, output=output,
                 metadata={**task.metadata, "proof_of_settlement": proof})

    if axm_paid > 0 and tx_hash and not free_call:
        # Audit fix 1b: a successfully executed paid task settles its
        # bound payment (terminal — a settled payment earns no credit).
        try:
            _payment_binding.mark_settled(tx_hash, CHAIN_ID)
        except Exception:  # noqa: BLE001
            logger.exception(
                "payment settle transition failed for tx %s", tx_hash)

    if (axm_paid > 0 and tx_hash) or free_call:
        _record_a2a_settlement(task, axm_paid, tx_hash or "")
        _record_task_settled_proof_event(task, axm_paid, tx_hash or "")
        # Reputation identity was fixed at send time in task.metadata
        # (wallet: namespace); the caller_id fallback is UNTRUSTED-INPUT
        # KEYED in a separate trust domain (see _reputation_key).
        _reputation_ledger.record(
            caller_id=_reputation_key(
                (task.metadata or {}).get("verified_wallet"), caller_id
            ),
            skill_id=skill_id,
            task_id=task.id,
            axm_paid_wei=axm_paid,
        )
        _price_engine.record_fill(skill_id)
        _fire_toa_feedback(task, success=True)

    return {
        "task_id": task.id,
        "state": task.state.value,
        "output": output,
        "proof_of_settlement": proof,
    }


def _record_task_settled_proof_event(task: "A2ATask", axm_paid: int,
                                     tx_hash: str) -> None:
    """Emit the proof-wall event for a settle-final, actually-paid task.

    Mirrors the /api/a2a/settle proof path's refusals exactly: no event
    for simulated, free, or unpaid tasks. This runs at the transition
    where the task becomes terminal (COMPLETED) with its payment
    recorded — never on payout staging. Best-effort by design: the
    wall is a read-model, so an emission failure is logged and never
    bricks the settlement itself. Dedupe is by event_id, so a replayed
    finalization cannot double-count."""
    try:
        if int(axm_paid or 0) <= 0 or not tx_hash:
            return
        if bool((task.metadata or {}).get("free_call")):
            return
        if str(tx_hash).startswith("0xSIMULATED"):
            return
        from sincor2 import proof_events

        amount_display = f"{int(axm_paid) / 10**18:.4f}"
        proof_events.record_event({
            "event_id": f"task:{task.id}",
            "source": "marketplace",
            "origin": "marketplace_task",
            "label": f"Task {task.id}",
            "detail": f"Settled on Base — {amount_display} AXM",
            "amount": amount_display,
            "asset": "AXM",
            "tx_hash": str(tx_hash),
            "occurred_at": task.updated_at or _now(),
        })
    except Exception as exc:  # noqa: BLE001 - read-model must not brick settle
        logger.warning("proof wall event emission failed for %s: %s",
                       getattr(task, "id", "?"), exc)


def _record_a2a_settlement(task: "A2ATask", axm_paid: int, tx_hash: str) -> None:
    """Create a settlement record in the platform coordinator for a paid A2A task.

    Platform coordinator is best-effort. Realized fee inflow is recorded even
    when the coordinator is missing (worker threads, no Flask context).
    """
    free_call = bool(task.metadata.get("free_call"))
    maybe_record_a2a_platform_fee(
        axm_paid_wei=axm_paid,
        tx_hash=tx_hash,
        task_id=task.id,
        free_call=free_call,
        metadata=task.metadata,
    )
    try:
        from decimal import Decimal

        from flask import current_app, has_app_context, has_request_context

        platform_state = None
        if has_request_context() or has_app_context():
            platform_state = current_app.extensions.get("sincor_platform")
        if not platform_state:
            for _mod in ("sincor2.app", "sincor2.mvp_app"):
                try:
                    import importlib
                    platform_state = getattr(importlib.import_module(_mod), "app").extensions.get("sincor_platform")
                    if platform_state:
                        break
                except Exception:
                    continue
        if not platform_state:
            return

        settlement = platform_state.get("settlement")
        if settlement is None:
            return

        amount_display = Decimal(axm_paid) / Decimal(10 ** 18)
        settlement_expiry = int(os.getenv("A2A_SETTLEMENT_EXPIRY_MINUTES", "15"))
        quote = settlement.create_quote(
            task_reference=task.id,
            payer=task.caller_id,
            payee=TREASURY_WALLET,
            amount=amount_display,
            token_symbol="AXIOM",
            expires_in_minutes=settlement_expiry,
        )
        settlement.confirm_payment(
            quote_id=quote.quote_id,
            tx_hash=tx_hash,
            confirmed_amount=amount_display,
        )
        logger.info(
            "A2A settlement recorded task=%s axm=%.4f tx=%s",
            task.id,
            float(amount_display),
            tx_hash,
        )
    except Exception as exc:
        logger.warning("Settlement record failed for task %s: %s", task.id, exc)


def _sse_status(task: A2ATask, rpc_id: Any, final: bool = False,
                msg_text: Optional[str] = None) -> str:
    """A2A TaskStatusUpdateEvent (spec + legacy taskStatus envelope)."""
    status: Dict[str, Any] = {
        "state":     task.state.value,
        "timestamp": task.updated_at,
    }
    if msg_text:
        status["message"] = {
            "messageId": str(uuid.uuid4()),
            "role":      "agent",
            "parts":     [{"kind": "text", "text": msg_text}],
            "contextId": task.context_id,
            "taskId":    task.id,
        }
    result: Dict[str, Any] = {
        "kind":      "status-update",
        "taskId":    task.id,
        "contextId": task.context_id,
        "status":    status,
        "final":     final,
        "taskStatus": {
            "taskId":    task.id,
            "contextId": task.context_id,
            "status":    status,
            "final":     final,
        },
    }
    return _sse_event({"jsonrpc": "2.0", "id": rpc_id, "result": result})


def _sse_artifact_chunk(
    task: A2ATask,
    rpc_id: Any,
    artifact_id: str,
    text: str,
    *,
    append: bool = True,
    last_chunk: bool = False,
) -> str:
    """A2A TaskArtifactUpdateEvent with append / lastChunk for token streaming."""
    artifact = {
        "artifactId": artifact_id,
        "name": "result",
        "parts": [{"kind": "text", "text": text}],
    }
    result: Dict[str, Any] = {
        "kind":      "artifact-update",
        "taskId":    task.id,
        "contextId": task.context_id,
        "artifact":  artifact,
        "append":    append,
        "lastChunk": last_chunk,
        "taskArtifact": {
            "taskId":    task.id,
            "contextId": task.context_id,
            "artifact":  artifact,
            "append":    append,
            "lastChunk": last_chunk,
            "final":     last_chunk,
        },
    }
    return _sse_event({"jsonrpc": "2.0", "id": rpc_id, "result": result})


def _handle_stream(body: Dict[str, Any]) -> Generator[str, None, None]:
    """
    Handle message/stream — real SSE token streaming for A2A v1.0.1.

    Event sequence:
      1. TaskStatusUpdateEvent: state=submitted
      2. TaskStatusUpdateEvent: state=working
      3. TaskArtifactUpdateEvent chunks (append=true) as tokens arrive
      4. TaskArtifactUpdateEvent lastChunk=true
      5. TaskStatusUpdateEvent: state=completed (or failed), final=true

    Stays on the HTTP connection (not Celery) so the client can consume
    tokens live. Long non-stream jobs use message/send + the async queue.
    """
    (rpc_id, skill_id, context_id, caller_id, input_text,
     tx_hash, axm_paid, _) = _extract_send_params(body)

    skill = next((s for s in SINCOR_SKILLS if s.id == skill_id), None)
    if not skill:
        valid = [s.id for s in SINCOR_SKILLS]
        yield _sse_event(_err(
            f"Unknown skill '{skill_id}'. Valid: {valid}", -32602, rpc_id
        ))
        return

    params = body.get("params") or body
    msg_obj = params.get("message") or {}

    # --- Caller authentication (P3 item 14): bind the streamed task to the
    # EIP-191 recovered signer wallet, same as message/send.
    owner_wallet, auth_err = _verify_create_auth(params, skill_id, rpc_id)
    if auth_err:
        yield _sse_event(auth_err)
        return

    gate = validate_skill_input(
        skill_id=skill.id,
        schema=skill.input_schema or None,
        params=params if isinstance(params, dict) else {},
        msg_obj=msg_obj,
        input_text=input_text,
    )
    if skill.input_schema and not gate.ok:
        yield _sse_event(_err(
            f"Invalid params: {len(gate.errors)} schema error(s) for skill '{skill_id}'",
            -32602,
            rpc_id,
            data={
                "skillId": skill_id,
                "source": gate.source,
                "errors": [err.to_dict() for err in gate.errors],
            },
        ))
        return
    # Audit fix 1a state: the payment bound by the gate below (declared
    # here so every path through the gate can read it).
    stream_bound_payment: Optional[Dict[str, Any]] = None
    if not input_text:
        if gate.payload is not None:
            input_text = (
                gate.payload if isinstance(gate.payload, str) else json.dumps(gate.payload)
            )
        else:
            yield _sse_event(_err("No input text in message.parts", -32602, rpc_id))
            return

    # Payment gate: skipped only when simulated verification is explicitly
    # opted in via PAYMENT_VERIFY_SIMULATED=1 (Base44 fix #1) — a dev/test
    # FLASK_ENV alone no longer skips payment.
    skip_payment = _simulated_verification_mode()
    if not skip_payment and skill_id != "axiom-payment":
        if not tx_hash:
            yield _sse_event(_err(
                "Payment required. See /api/a2a/quote.", -32000, rpc_id
            ))
            return
        # Audit fix 1a: same binding as message/send (sender + quote +
        # depth + single-use consumption before the task exists).
        s_quote_id, s_idem_key = _extract_payment_params(body)
        bound = _bind_paid_send(
            tx_hash=tx_hash, skill_id=skill_id,
            skill_price=AXM_PRICE_PER_TASK,
            owner_wallet=owner_wallet, quote_id=s_quote_id,
            idem_key=s_idem_key, input_text=input_text,
            claimed_wei=axm_paid, rpc_id=rpc_id,
        )
        if bound.get("error"):
            yield _sse_event(bound["error"])
            return
        if bound.get("existing_response"):
            yield _sse_event(bound["existing_response"])
            return
        axm_paid = bound["axm_paid"]
        stream_bound_payment = bound.get("payment")

    # Verified caller identity (same EIP-191 scheme as message/send).
    stream_verified_wallet = _resolve_verified_wallet(
        skill_id=skill_id,
        params=params if isinstance(params, dict) else None,
        msg_obj=msg_obj if isinstance(msg_obj, dict) else None,
        input_text=input_text,
    )

    task = _new_task(
        skill_id=skill_id,
        input_text=input_text,
        caller_id=caller_id,
        session_id=context_id,
        axm_paid=axm_paid,
        tx_hash=tx_hash,
        owner_wallet=owner_wallet,
        verified_wallet=stream_verified_wallet,
    )
    logger.info("A2A stream task %s  skill=%s caller=%s", task.id, skill_id, caller_id)
    if stream_bound_payment is not None and tx_hash:
        try:
            _payment_binding.attach_task(tx_hash, CHAIN_ID, task.id)
        except Exception as exc:  # bookkeeping must never brick a stream
            logger.warning(
                "payment attach failed for stream task %s: %s",
                task.id, exc)

    yield _sse_status(task, rpc_id)

    _update_task(task, state=TaskState.WORKING)
    yield _sse_status(task, rpc_id)

    artifact_id = str(uuid.uuid4())
    chunks: List[str] = []
    error: Optional[str] = None
    try:
        for token in _dispatch_to_swarm_stream(task):
            if not token:
                continue
            chunks.append(token)
            yield _sse_artifact_chunk(
                task, rpc_id, artifact_id, token, append=True, last_chunk=False,
            )
    except Exception as exc:
        logger.exception("A2A stream dispatch failed for %s", task.id)
        error = str(exc)

    output = "".join(chunks) if chunks else None
    yield _sse_artifact_chunk(
        task, rpc_id, artifact_id, "", append=True, last_chunk=True,
    )

    if error:
        _update_task(task, state=TaskState.FAILED, error=error)
        # Audit fix 1b: streamed paid execution failed mid-run — the
        # consumed payment moves to terminal credit_due.
        _mark_bound_payment_credit_due(
            stream_bound_payment, task_id=task.id,
            reason="execution_failed")
        yield _sse_status(task, rpc_id, final=True, msg_text=f"Error: {error}")
        return

    if output:
        artifact = A2AArtifact(
            artifact_id=artifact_id,
            parts=[{"kind": "text", "text": output}],
            name="result",
        )
        task.artifacts.append(artifact)
        agent_msg = A2AMessage(
            message_id=str(uuid.uuid4()),
            role="agent",
            parts=[{"kind": "text", "text": output}],
            context_id=task.context_id,
            task_id=task.id,
        )
        task.history.append(agent_msg)

    _update_task(task, state=TaskState.COMPLETED, output=output)
    if stream_bound_payment is not None and tx_hash:
        try:
            _payment_binding.mark_settled(tx_hash, CHAIN_ID)
        except Exception:  # noqa: BLE001
            logger.exception(
                "payment settle transition failed for tx %s", tx_hash)
    yield _sse_status(task, rpc_id, final=True)


def _handle_get(task_id: str, auth_params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Handle legacy GET /api/a2a/tasks/<task_id>.

    P3 item 14 / G2.19: only the task's owner wallet may read it (auth via
    query params authSignature/authTimestamp/authNonce, or snake_case
    variants). POST tasks/get with a JSON body is preferred; query-string
    auth exists for legacy GET polling (note: signatures in URLs can land
    in access logs — the replay guard treats encoding variants of one
    signature as the same use, and low-s is enforced)."""
    task = _get_task(task_id)
    if not task:
        return _err(f"Task {task_id} not found", code=-32602)
    auth_err = _verify_task_auth(auth_params or {}, task, "get")
    if auth_err:
        return auth_err
    return _rpc_ok(_task_to_rpc(task))


def _handle_get_rpc(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/get JSON-RPC call.

    P3 item 14 / G2.19: only the task's owner wallet may read it."""
    rpc_id  = body.get("id")
    params  = body.get("params") or body
    task_id = params.get("id") or params.get("taskId", "")
    history_length: Optional[int] = params.get("historyLength")
    task = _get_task(task_id)
    if not task:
        return _err(f"Task {task_id} not found", code=-32602, rpc_id=rpc_id)
    auth_err = _verify_task_auth(params, task, "get", rpc_id)
    if auth_err:
        return auth_err
    return _rpc_ok(_task_to_rpc(task, history_length=history_length), rpc_id=rpc_id)


def _handle_cancel(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/cancel JSON-RPC call (and legacy REST cancel).

    P3 item 14 / G2.1: only the task's owner wallet may cancel it. A valid
    EIP-191 signature over the task-cancel message is required; anything
    else is 401 (bad auth) or 403 (wrong owner)."""
    rpc_id  = body.get("id")
    params  = body.get("params") or body
    task_id = params.get("id") or params.get("taskId")
    task    = _get_task(task_id or "")
    if not task:
        return _err("Task {task_id} not found".format(task_id=task_id), code=-32602, rpc_id=rpc_id)
    auth_err = _verify_task_auth(params, task, "cancel", rpc_id)
    if auth_err:
        return auth_err
    if task.state in TaskState.terminal_states():
        return _err("Task already in terminal state, cannot cancel",
                    code=-32003, rpc_id=rpc_id)
    _update_task(task, state=TaskState.CANCELED)
    return _rpc_ok(_task_to_rpc(task), rpc_id=rpc_id)


def _handle_list(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/list JSON-RPC call.

    P3 item 14: listing is per-caller. The request must carry a valid
    EIP-191 signature over the task-list message, and only tasks owned by
    the recovered wallet are returned."""
    rpc_id = body.get("id")
    params = body.get("params") or body
    context_id  = params.get("contextId")
    state_filter = params.get("state")
    owner_wallet, auth_err = _verify_list_auth(params, rpc_id)
    if auth_err:
        return auth_err

    # G2.11: garbage pageSize/pageToken is a JSON-RPC invalid-params
    # error (-32602), never a 500.
    from sincor2.a2a_errors import parse_int_param
    try:
        page_size = parse_int_param(
            params.get("pageSize"), "pageSize", default=50, minimum=1)
        offset = parse_int_param(
            params.get("pageToken"), "pageToken", default=0, minimum=0)
    except ValueError as err:
        return _err(str(err), code=-32602, rpc_id=rpc_id)
    if page_size > TASK_LIST_MAX_PAGE:
        return _err(
            f"pageSize exceeds maximum ({TASK_LIST_MAX_PAGE})",
            code=-32602, rpc_id=rpc_id,
        )

    with _store_lock:
        tasks = list(_tasks.values())
    # Per-caller isolation: a caller only ever sees their own tasks.
    tasks = [t for t in tasks if (t.owner_wallet or "").lower() == owner_wallet]
    if context_id:
        tasks = [t for t in tasks if t.context_id == context_id]
    if state_filter:
        tasks = [t for t in tasks if t.state.value == state_filter]

    # Pagination
    # offset validated above; slice is safe
    page   = tasks[offset: offset + page_size]
    next_token = str(offset + page_size) if offset + page_size < len(tasks) else None

    result: Dict[str, Any] = {"tasks": [_task_to_rpc(t, history_length=0) for t in page]}
    if next_token:
        result["nextPageToken"] = next_token
    return _rpc_ok(result, rpc_id=rpc_id)


def _handle_push_config_set(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/pushNotificationConfig/set.

    P3 item 14: only the task owner may attach a push config (an attacker
    must not be able to redirect a victim task's event stream to their URL).
    """
    rpc_id  = body.get("id")
    params  = body.get("params") or body
    task_id = params.get("taskId") or params.get("id", "")
    task    = _get_task(task_id or "")
    if not task:
        return _err(f"Task {task_id} not found", code=-32602, rpc_id=rpc_id)
    auth_err = _verify_task_auth(params, task, "push", rpc_id)
    if auth_err:
        return auth_err
    config  = {
        "taskId":    task_id,
        "url":       params.get("url", ""),
        "token":     params.get("token"),
        "headers":   params.get("headers", {}),
    }
    if not task_id or not config["url"]:
        return _err("taskId and url are required", code=-32602, rpc_id=rpc_id)
    with _store_lock:
        _push_configs[task_id] = config
    logger.info("Push notification config set for task %s → %s", task_id, config["url"])
    return _rpc_ok(config, rpc_id=rpc_id)


def _handle_push_config_get(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/pushNotificationConfig/get.

    P3 item 14: only the task owner may read the push config (it carries a
    bearer token)."""
    rpc_id  = body.get("id")
    params  = body.get("params") or body
    task_id = params.get("taskId") or params.get("id", "")
    task    = _get_task(task_id or "")
    if not task:
        return _err(f"Task {task_id} not found", code=-32602, rpc_id=rpc_id)
    auth_err = _verify_task_auth(params, task, "push", rpc_id)
    if auth_err:
        return auth_err
    with _store_lock:
        config = _push_configs.get(task_id)
    if not config:
        return _err(f"No push config for task {task_id}", code=-32602, rpc_id=rpc_id)
    return _rpc_ok(config, rpc_id=rpc_id)


def _handle_push_config_delete(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/pushNotificationConfig/delete.

    P3 item 14: only the task owner may delete the push config."""
    rpc_id  = body.get("id")
    params  = body.get("params") or body
    task_id = params.get("taskId") or params.get("id", "")
    task    = _get_task(task_id or "")
    if not task:
        return _err(f"Task {task_id} not found", code=-32602, rpc_id=rpc_id)
    auth_err = _verify_task_auth(params, task, "push", rpc_id)
    if auth_err:
        return auth_err
    with _store_lock:
        _push_configs.pop(task_id, None)
    return _rpc_ok({}, rpc_id=rpc_id)


def _handle_push_config_list(body: Dict[str, Any]) -> Dict[str, Any]:
    """Handle tasks/pushNotificationConfig/list.

    P3 item 14: per-caller — only configs attached to the caller's own tasks
    are returned."""
    rpc_id = body.get("id")
    params = body.get("params") or body
    owner_wallet, auth_err = _verify_list_auth(params, rpc_id)
    if auth_err:
        return auth_err
    with _store_lock:
        owned_ids = {t.id for t in _tasks.values()
                     if (t.owner_wallet or "").lower() == owner_wallet}
        configs = [c for c in _push_configs.values() if c.get("taskId") in owned_ids]
    return _rpc_ok(
        {"configs": configs},
        rpc_id=rpc_id,
    )


def _handle_resubscribe(body: Dict[str, Any]) -> Generator[str, None, None]:
    """
    Handle tasks/resubscribe — re-attach to an existing task's event stream.
    Immediately emits the current task status and then the final artifact if done.
    """
    rpc_id  = body.get("id")
    params  = body.get("params") or body
    task_id = params.get("id") or params.get("taskId", "")
    task    = _get_task(task_id)
    if not task:
        yield _sse_event(_err(f"Task {task_id} not found", -32602, rpc_id))
        return
    # P3 item 14 / G2.19: resubscribe emits task status and the final
    # artifact — owner-only (read class, same credential as tasks/get).
    auth_err = _verify_task_auth(params, task, "get", rpc_id)
    if auth_err:
        yield _sse_event(auth_err)
        return

    terminal = TaskState.terminal_states()
    final = task.state in terminal

    status_event: Dict[str, Any] = {
        "jsonrpc": "2.0",
        "id":      rpc_id,
        "result":  {
            "taskStatus": {
                "taskId":    task.id,
                "contextId": task.context_id,
                "status": {
                    "state":     task.state.value,
                    "timestamp": task.updated_at,
                },
                "final": final,
            },
        },
    }
    yield _sse_event(status_event)

    if final and task.artifacts:
        for artifact in task.artifacts:
            artifact_event: Dict[str, Any] = {
                "jsonrpc": "2.0",
                "id":      rpc_id,
                "result":  {
                    "taskArtifact": {
                        "taskId":    task.id,
                        "contextId": task.context_id,
                        "artifact":  artifact.to_dict(),
                        "final":     True,
                    },
                },
            }
            yield _sse_event(artifact_event)


# ---------------------------------------------------------------------------
# TOA feedback hook
# ---------------------------------------------------------------------------

def _fire_toa_feedback(task: "A2ATask", success: bool) -> None:
    """
    Send task outcome data to the TOA decision router so future bid pricing
    and skill routing can improve over time.

    Fires asynchronously in a daemon thread to avoid blocking the response.
    """
    def _send() -> None:
        try:
            from integration.polyclaw_toa_decision_router import get_router
            router = get_router()
            router.ingest_feedback({
                "task_id":    task.id,
                "skill_id":   task.skill_id,
                "caller_id":  task.caller_id,
                "axm_paid":   task.axm_paid,
                "success":    success,
                "ts":         task.updated_at,
            })
        except Exception as exc:
            logger.debug("TOA feedback skipped (router unavailable): %s", exc)

    threading.Thread(target=_send, daemon=True, name="toa-feedback").start()


# ---------------------------------------------------------------------------
# Swarm dispatch
# ---------------------------------------------------------------------------

def _dispatch_to_swarm(task: A2ATask):
    """
    Route the task to the internal SINCOR swarm.

    Callers are responsible for transitioning the task to WORKING before
    calling this function and to COMPLETED/FAILED afterwards.

    In production this calls the existing swarm_coordination.TaskMarket or the
    instant_business_intelligence / content_agent modules directly.
    This stub returns a placeholder response so the A2A protocol layer is
    fully functional even before deep swarm integration is wired.

    Returns (output: str | None, error: str | None).
    """
    try:
        from flask import current_app, has_request_context

        from sincor2.vertical_dispatch import dispatch_vertical_task, dispatch_via_router

        platform_state = None
        if has_request_context():
            platform_state = current_app.extensions.get("sincor_platform")

        vertical_result = dispatch_vertical_task(
            task.skill_id,
            task.input_text,
            platform_state,
            task_id=task.id,
            caller_id=task.caller_id,
        )
        if vertical_result:
            return vertical_result

        routed_result = dispatch_via_router(task.id, task.skill_id, task.input_text, platform_state)
        if routed_result:
            return routed_result

        # Try to import the swarm's IBI module for real responses
        try:
            from sincor2.instant_business_intelligence import BusinessIntelligenceEngine
            engine = BusinessIntelligenceEngine()
            result = engine.generate_report(
                topic=task.input_text,
                report_type=task.skill_id,
            )
            output = result.get("report") or result.get("content") or str(result)
            return output, None
        except ImportError:
            # Module not yet wired — expected in some environments; fall through to stub
            logger.debug("IBI module not available, using stub A2A response")
        except Exception as inner_exc:
            # Runtime error inside the swarm — log as warning so it surfaces
            logger.warning("IBI dispatch error for task %s: %s", task.id, inner_exc)

        # Stub response
        stub = (
            f"[SINCOR A2A — Skill: {task.skill_id}]\n\n"
            f"Task received from agent '{task.caller_id}'.\n"
            f"Input: {task.input_text[:200]}{'...' if len(task.input_text) > 200 else ''}\n\n"
            "The SINCOR swarm is processing your request. In production this response "
            "is replaced by the live output of the relevant agent archetype.\n\n"
            f"Task ID  : {task.id}\n"
            f"AXM paid : {task.axm_paid / 10**18:.4f} AXM\n"
            f"Tx hash  : {task.tx_hash or 'N/A'}\n"
            f"Timestamp: {task.created_at}"
        )
        return stub, None

    except Exception as exc:
        logger.exception("Swarm dispatch error for task %s", task.id)
        return None, str(exc)


def _dispatch_to_swarm_stream(task: A2ATask) -> Generator[str, None, None]:
    """
    Yield tokens as they arrive.

    Prefer Anthropic `messages.stream()` when ANTHROPIC_API_KEY is set so
    A2A clients see real token-by-token SSE. Otherwise run the existing
    (non-streaming) swarm dispatch and chunk the completed string so the
    wire protocol still emits append/lastChunk events instead of one blob.
    """
    from sincor2.llm_stream import chunk_text, has_anthropic, skill_system_prompt, stream_claude

    if has_anthropic():
        try:
            yielded = False
            for token in stream_claude(
                task.input_text,
                system=skill_system_prompt(task.skill_id),
                max_tokens=2048,
            ):
                yielded = True
                yield token
            if yielded:
                return
        except Exception as exc:
            logger.warning("LLM stream failed for task %s (%s); falling back to dispatch", task.id, exc)

    output, error = _dispatch_to_swarm(task)
    if error:
        raise RuntimeError(error)
    delay = 0.0 if os.getenv("FLASK_ENV", "").lower() in ("test", "testing") else 0.015
    yield from chunk_text(output or "", delay=delay)


# ---------------------------------------------------------------------------
# AXM receipt helper  (called by billing / webhook handlers)
# ---------------------------------------------------------------------------

def record_axm_receipt(tx_hash: str, amount_wei: int, from_address: str) -> Dict[str, Any]:
    """
    Record an incoming AXM payment under the locked fee policy (2026-09-26):
    5 % platform fee, 100 % to treasury, no burn.  Realized fees are converted
    to USDC/WETH before treasury deposit; the swap executor is not built yet,
    so this function records the conversion as a pending obligation.

    In production this is called by the on-chain event listener (web3.py or
    a Moralis / Alchemy webhook).  The actual conversion txs are signed and
    broadcast by the billing-forwarder wallet (key in the Secure Vault);
    this function only records intent.

    Returns a dict with platform_fee_wei, treasury, and the fee_conversion
    obligation for the caller to act on.
    """
    platform_fee_wei = _compute_platform_fee_wei(amount_wei)

    logger.info(
        "AXM receipt: from=%s  amount=%.4f AXM  platform_fee=%.4f AXM  treasury=%s  tx=%s",
        from_address,
        amount_wei / 10**18,
        platform_fee_wei / 10**18,
        TREASURY_WALLET,
        tx_hash,
    )

    return {
        "tx_hash":           tx_hash,
        "amount_wei":        amount_wei,
        "platform_fee_bps":  A2A_PLATFORM_FEE_BPS,
        "platform_fee_wei":  platform_fee_wei,
        "burn_amount_wei":   0,
        "treasury":          TREASURY_WALLET,
        "fee_conversion": {
            "policy":  "convert to USDC/WETH before treasury deposit",
            "targets": list(FEE_CONVERSION_TARGETS),
            "status":  FEE_CONVERSION_STATUS_PENDING,
        },
        "axiom_contract":    AXIOM_CONTRACT,
        "chain_id":          CHAIN_ID,
    }
