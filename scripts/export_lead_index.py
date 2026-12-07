#!/usr/bin/env python3
"""
export_lead_index.py — build the x402 lead-lookup index from a lead bank
=========================================================================

Reads a lead-bank JSON file (a list of records, or an object with a
``leads`` / ``records`` list), filters it down to sellable business
contacts, and writes the compact index the paid lead-lookup endpoint
(``GET /api/x402/leads/lookup`` in ``sincor2.x402_trust_api``) serves.

Filtering rules (in order):

1. Records missing a usable ``name``, ``org`` or ``email`` (an email
   must contain ``@`` and a domain) are dropped as incomplete.
2. Records whose email domain is a personal-mail domain (see
   ``PERSONAL_DOMAINS`` and the regional-variant stem rule in
   ``PERSONAL_DOMAIN_STEMS``) are excluded — the lookup sells
   business contacts only.
3. Records are deduped by email, case-insensitively; the first
   occurrence wins.

Output records carry exactly ``name``, ``org``, ``email``, ``hook``
and ``source_url`` (``hook`` / ``source_url`` default to ``""``), and
the index is sorted by org, then name, then email (all
case-insensitive) so the output is deterministic — no timestamps are
written anywhere.

Usage:

    python scripts/export_lead_index.py BANK.json [--out INDEX.json]

The default output is ``data/lead-index.json`` (gitignored — the real
index must never be committed; the repo is public). The CLI prints the
filter counts: records in, personal-domain excluded, dropped
incomplete, duplicates removed, final index size.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

#: Personal-mail domains: a lead reachable only at one of these is a
#: private individual, not a business contact, and is excluded.
PERSONAL_DOMAINS = frozenset({
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "yahoo.co.uk",
    "hotmail.com",
    "hotmail.co.uk",
    "outlook.com",
    "live.com",
    "msn.com",
    "protonmail.com",
    "proton.me",
    "pm.me",
    "icloud.com",
    "me.com",
    "mac.com",
    "aol.com",
    "gmx.com",
    "gmx.net",
    "mail.com",
    "yandex.com",
    "yandex.ru",
    "zoho.com",
    "fastmail.com",
    "tutanota.com",
    "hushmail.com",
})

#: Provider stems derived from ``PERSONAL_DOMAINS``: the first DNS
#: label of each blocklisted domain (gmail, yahoo, hotmail, outlook,
#: live, msn, protonmail, icloud, aol, gmx, yandex, ...). Personal
#: providers sell the same mailbox under many regional / TLD variants
#: (hotmail.it, live.co.uk, gmx.de, yahoo.com.br, ...), so exact-domain
#: matching misses every country variant. The rule below therefore
#: treats a domain as personal when the FIRST label of its
#: REGISTRABLE domain exactly equals a provider stem, whatever TLD(s)
#: follow. This is an exact-label comparison, never a substring match,
#: so legitimate business domains that merely contain a provider name
#: survive: "livewiretech.com" (stem "livewiretech") and
#: "companylive.com" (stem "companylive") are not "live".
#:
#: The stem test applies to the registrable domain, NOT the full
#: domain: subdomains are stripped first (see
#: ``_registrable_domain``). Applying it to the full domain killed
#: business / institutional contacts whose mail subdomain happens to
#: be a provider stem — e.g. "mail" in mail.<company>.com or
#: mail.<university>.it — even though the registrable domain belongs
#: to the business / institution, not to a personal-mail provider.
#: With subdomains stripped, mail.<company>.com reduces to
#: <company>.com (stem "<company>", not personal) while genuine
#: regional variants still reduce to themselves: live.co.uk and
#: hotmail.it keep stems "live" / "hotmail" and stay excluded.
PERSONAL_DOMAIN_STEMS = frozenset(
    domain.split(".", 1)[0] for domain in PERSONAL_DOMAINS
)

#: Two-part public suffixes: for these, the registrable domain is the
#: last THREE labels, not two (e.g. the registrable domain of
#: live.co.uk is live.co.uk, not co.uk; of yahoo.com.br is
#: yahoo.com.br). A small explicit set, covering the two-part suffixes
#: the personal providers and the lead bank actually use.
TWO_PART_PUBLIC_SUFFIXES = frozenset({
    "co.uk", "org.uk", "com.br", "com.au", "co.jp", "co.kr",
    "com.cn", "com.tw", "co.in", "com.mx", "com.ar", "com.pl",
    "com.tr", "co.za", "com.sg", "com.hk", "co.nz", "com.co",
    "com.pe", "com.vn", "com.ph", "com.my", "com.ng", "co.il",
    "com.eg", "com.pk", "com.bd", "com.ua", "com.ru",
})

#: The exact fields an index record carries, in output order.
INDEX_FIELDS = ("name", "org", "email", "hook", "source_url")


def _email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def _registrable_domain(domain: str) -> str:
    """Return the registrable domain: the last two labels, or the
    last three when the last two form a known two-part public suffix
    (e.g. co.uk, com.br). Subdomains are stripped, so
    mail.<company>.com -> <company>.com and
    mail.<university>.it -> <university>.it, while live.co.uk and
    yahoo.com.br are already registrable and pass through whole."""
    labels = domain.split(".")
    if len(labels) <= 2:
        return domain
    if ".".join(labels[-2:]) in TWO_PART_PUBLIC_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _is_personal_domain(domain: str) -> bool:
    # A domain is personal iff (a) the full domain or its registrable
    # domain exactly matches PERSONAL_DOMAINS (this also catches a
    # personal provider used as a subdomain, e.g. sub.gmail.com), or
    # (b) the first label of the REGISTRABLE domain is a provider
    # stem. Testing the registrable domain — not the full domain —
    # keeps business / institutional mail subdomains alive:
    # mail.<company>.com-style addresses reduce to their company
    # domain, whose stem is not a provider stem.
    registrable = _registrable_domain(domain)
    if domain in PERSONAL_DOMAINS or registrable in PERSONAL_DOMAINS:
        return True
    return registrable.split(".", 1)[0] in PERSONAL_DOMAIN_STEMS


def build_index(records: List[Any]) -> Tuple[List[Dict[str, str]], Dict[str, int]]:
    """Filter ``records`` into the lookup index plus the filter counts."""
    counts = {
        "records_in": len(records),
        "personal_domain_excluded": 0,
        "dropped_incomplete": 0,
        "duplicates_removed": 0,
        "final_index_size": 0,
    }
    seen_emails = set()
    index: List[Dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            counts["dropped_incomplete"] += 1
            continue
        name = str(record.get("name") or "").strip()
        org = str(record.get("org") or "").strip()
        email = str(record.get("email") or "").strip()
        if not name or not org or "@" not in email or not _email_domain(email):
            counts["dropped_incomplete"] += 1
            continue
        if _is_personal_domain(_email_domain(email)):
            counts["personal_domain_excluded"] += 1
            continue
        key = email.lower()
        if key in seen_emails:
            counts["duplicates_removed"] += 1
            continue
        seen_emails.add(key)
        index.append({
            "name": name,
            "org": org,
            "email": email,
            "hook": str(record.get("hook") or ""),
            "source_url": str(record.get("source_url") or ""),
        })
    index.sort(key=lambda r: (r["org"].lower(), r["name"].lower(),
                              r["email"].lower()))
    counts["final_index_size"] = len(index)
    return index, counts


def _load_bank(path: Path) -> List[Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("leads", "records"):
            if isinstance(data.get(key), list):
                return data[key]
    raise ValueError("bank JSON must be a list of records "
                     "(or an object with a 'leads'/'records' list)")


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export a filtered lead index from a lead bank JSON.")
    parser.add_argument("bank", help="path to the lead-bank JSON file")
    parser.add_argument(
        "--out", default="data/lead-index.json",
        help="output index path (default: data/lead-index.json, "
             "which is gitignored — never commit a real index)")
    args = parser.parse_args(argv)

    records = _load_bank(Path(args.bank))
    index, counts = build_index(records)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(index, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8")

    print(f"records in: {counts['records_in']}")
    print(f"personal-domain excluded: {counts['personal_domain_excluded']}")
    print(f"dropped-incomplete: {counts['dropped_incomplete']}")
    print(f"duplicates removed: {counts['duplicates_removed']}")
    print(f"final index size: {counts['final_index_size']}")
    print(f"index written to: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
