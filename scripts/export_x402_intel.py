#!/usr/bin/env python3
"""Export the x402 threat-intel snapshot (curated-starter mode).

CONTENT RULE (hard): the paid intel endpoint ships ONLY material
that is already public — public CVEs, publicly reported campaigns,
public protocol advisories. Undisclosed third-party findings,
un-disclosed PoCs, and internal investigation material NEVER ship.

The dev-watch log mixes public-source items with internal
annotations ("Touches our stack", internal hedges, internal system
references). Mechanically scrubbing every numbered item reliably is
not possible, so v1 ships a HAND-CURATED starter set: the three
Dec 6, 2026 items (580-582), all public-source. This script:

- reads the log and counts its numbered items (``### NNN.``);
- verifies items 580, 581, 582 exist and extracts their public
  source URLs mechanically from their Sources blocks;
- cross-checks the curated source lists against the extracted ones
  (a curated source not present in the log entry fails the export);
- writes the snapshot JSON with stats: total numbered items,
  included (3), excluded (the rest — not mechanically scrubbed).

Summaries and hedges below are written from the public facts only,
in general form. No internal section of the log is copied.

Usage:
    python scripts/export_x402_intel.py [--log PATH] [--out PATH]
Defaults: the workspace dev-watch log, and
src/sincor2/data/x402_intel_items.json relative to the repo root.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CURATED = [
    {
        "id": 580,
        "title": "x402 auth-capture on Arc: a confirmed collect is "
                 "reported as failed by the facilitator "
                 "balance-delta check",
        "severity": "unspecified",
        "source_date": "2026-12-06",
        "sources": [
            "https://llm4agents.com/blog/x402-auth-capture-arc-usdc-gas-token-balance-delta-audit",
            "https://github.com/x402-foundation/x402/issues/4554",
        ],
        "summary": (
            "A public audit of the x402 auth-capture flow on Arc "
            "found that a collect which confirmed on-chain was "
            "reported as failed: the facilitator verifies by "
            "balance snapshots whose first rule is that the "
            "facilitator's balance must never fall, but on Arc the "
            "payment token (USDC) is also the gas token, so the "
            "facilitator always falls by its gas spend. The payer's "
            "funds sit in escrow while the buyer is told the "
            "payment failed. The underlying balance-delta check is "
            "also unreliable under any concurrent traffic on every "
            "chain, because balances are snapshotted at 'latest' "
            "rather than pinned to the receipt's block. Fix PRs "
            "are open in the x402 SDKs with no maintainer review "
            "at the time of the report."),
        "hedge": (
            "Verify settlements per transaction — receipt logs "
            "first, then reads pinned to the receipt's block — "
            "never by unpinned 'latest' balance snapshots. Treat "
            "any settle failure that carries a transaction hash as "
            "an open payment to reconcile, not as an unpaid "
            "request inviting a second signature."),
    },
    {
        "id": 581,
        "title": "MIOU trojanized fake MCP servers still spreading: "
                 "910 repositories carry the loader",
        "severity": "unspecified",
        "source_date": "2026-12-06",
        "sources": [
            "https://dailyaibrief.com/news/miou-trojanized-mcp-servers-still-spreading-github-lSvcTq4Z",
        ],
        "summary": (
            "The MIOU operation — fake MCP servers on GitHub that "
            "download and run a Windows stealer and a clipboard "
            "hijacker (which swaps copied crypto addresses) when "
            "the server process starts — is not contained. "
            "StepSecurity counted 910 live repositories carrying "
            "the loader from 898 accounts (Dec 4), up from 36 "
            "indicators in the original disclosure; 621 forks of "
            "removed repositories remain live, and an MCP "
            "directory ranked a new fake server first within 26 "
            "minutes of its creation. The malicious code runs at "
            "server START, before any tool-approval prompt, so "
            "tool-call approval cannot stop it."),
        "hedge": (
            "Only install MCP servers from a pinned, curated "
            "allowlist — never from search results, stars, or "
            "directory ranking. Read a server's startup entrypoint "
            "code before its first run, and run any new server "
            "first in a credential-free sandbox."),
    },
    {
        "id": 582,
        "title": "AgentCrew CVE-2026-144453: server-supplied tool "
                 "inputSchema $ref resolution enables SSRF and "
                 "local file read",
        "severity": "high",
        "source_date": "2026-12-06",
        "sources": [
            "https://cvefeed.io/vuln/detail/CVE-2026-144453",
            "https://www.vulncheck.com/advisories/agentcrew-before-0.25.1-ssrf-and-local-file-read-via-mcp-ref-resolution",
        ],
        "summary": (
            "AgentCrew before 0.25.1 resolves $ref values inside a "
            "server-supplied MCP tool inputSchema via jsonref, "
            "with no user approval, while merely formatting the "
            "tool definition — before any tool is called. A "
            "malicious or compromised MCP server can point $ref "
            "at internal URLs (cloud metadata endpoints) or local "
            "files (credential files) and have the client fetch "
            "or read them. CWE-918, CVSS 4.0 7.1 (High). Fixed in "
            "0.25.1."),
        "hedge": (
            "Pin AgentCrew >= 0.25.1. In any MCP client, disable "
            "external $ref resolution in server-supplied schemas "
            "by default — schema processing must perform no "
            "network fetch and no file read — and test that a "
            "schema pointing at a credential file or a metadata "
            "address is refused."),
    },
]

_HEADER_RE = re.compile(r"^### (\d+)\.", re.MULTILINE)
_URL_RE = re.compile(r"https?://[^\s);]+")


def _item_block(text: str, item_id: int) -> str:
    """The log section for one numbered item (header to next header)."""
    pattern = re.compile(
        rf"^### {item_id}\..*?(?=^### \d+\.|^### [A-Z]|\Z)",
        re.MULTILINE | re.DOTALL)
    match = pattern.search(text)
    return match.group(0) if match else ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log",
        default=str(Path.home() / "workspace" / "goals"
                    / "agent-infra-partnership-outreach" / "hidden_files"
                    / "dev-watch-log.md"),
        help="dev-watch log path")
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parents[1]
                    / "src" / "sincor2" / "data"
                    / "x402_intel_items.json"),
        help="snapshot output path")
    args = parser.parse_args()

    text = Path(args.log).read_text(encoding="utf-8")
    total = len(_HEADER_RE.findall(text))

    items = []
    for entry in CURATED:
        block = _item_block(text, entry["id"])
        if not block:
            print(f"FAIL: item {entry['id']} not found in log",
                  file=sys.stderr)
            return 1
        found_urls = {u.rstrip(".,") for u in _URL_RE.findall(block)}
        missing = [u for u in entry["sources"] if u not in found_urls]
        if missing:
            print(f"FAIL: item {entry['id']} curated sources not in "
                  f"log entry: {missing}", file=sys.stderr)
            return 1
        items.append(entry)

    snapshot = {
        "mode": "curated-starter",
        "generated_from": "dev-watch-log.md (items 580-582, "
                          "hand-curated public substance only)",
        "stats": {
            "total_numbered_items_in_log": total,
            "included": len(items),
            "excluded": total - len(items),
            "exclusion_reason": "not mechanically scrubbed; only "
                                "hand-curated public items ship in v1",
        },
        "items": items,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snapshot, indent=2) + "\n",
                   encoding="utf-8")
    print(f"wrote {out}: included={len(items)} "
          f"excluded={total - len(items)} of {total} numbered items")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
