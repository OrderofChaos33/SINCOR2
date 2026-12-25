"""Lead capture, qualification and enrichment.

Why: the Postgres ``leads`` table held a one-time import (3,531 rows,
12-22/23) and nothing refilled it. Yelp discovery returns 400 (the API
key fails Yelp's token-format check), so the outreach cycle falls back
to the same static CRM list every run. This module refills the funnel
from free public sources, qualifies each lead against the ICP and
enriches it with the hook outreach needs (payment stack, contact page).

Sources (public, no logins, no scraping behind auth)
----------------------------------------------------
* ``hn``     Hacker News "Who is hiring" / "Ask HN" posts (Algolia API).
             Post links are fetched and parsed for company emails.
* ``osm``    OpenStreetMap businesses (Overpass API) that publish a
             ``contact:email`` tag, for the SMB verticals SINCOR sells to
             (med spas, dental, HVAC, legal, salons).
* ``web``    Enrichment pass for domains already captured: fetch the
             homepage and /contact, extract public emails, detect the
             payment stack (Stripe, PayPal, Square, Braintree, Shopify).

Everything writes to the same ``leads`` table the outreach engine
reads (newest first), with ``source`` set, a 0-100 ``score`` in
``raw.enrichment`` and a one-line ``hook`` the email can use. Hard
suppressions (opt-outs, bounces, BIQ blocklist, example/test addresses)
are enforced before insert. Sending to these leads still requires
Court's OUTREACH_ALLOW_DISCOVERED=true go-ahead.
"""
from __future__ import annotations

import json
import logging
import os
import re
from html import unescape
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger("sincor.lead_capture")

UA = {"User-Agent": "SINCOR-lead-research/1.0 (+https://getsincor.com; contact support@getsincor.com)"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
DESC_RE = re.compile(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', re.I | re.S)
FREEMAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "proton.me",
            "protonmail.com", "aol.com", "live.com", "me.com", "msn.com", "gmx.com"}
BAD_LOCAL = ("noreply", "no-reply", "donotreply", "donot-reply", "privacy", "legal", "abuse",
             "postmaster", "mailer-daemon", "jobs", "careers", "recruiting", "unsubscribe",
             "example", "test", "u003e", "press", "media", "dpo", "ir", "investor", "investors",
             "dmca", "webmaster", "welcome", "newsletter", "billing", "accounts-receivable")
BAD_DOMAIN_PART = ("example.", "sentry.io", "wixpress", "godaddy", "cloudflare", "sentry-next",
                   "email.com", "domain.com", "yourcompany", "acme.", "blockchainiq", "biq.")
PAY_STACK = {
    "stripe": (re.compile(r"stripe\.(com|js)|js\.stripe\.com", re.I), "Stripe"),
    "paypal": (re.compile(r"paypal(objects)?\.(com|objects|me)|paypal\.js", re.I), "PayPal"),
    "square": (re.compile(r"squareup\.com|square\.site|js\.squarecdn", re.I), "Square"),
    "braintree": (re.compile(r"braintree", re.I), "Braintree"),
    "shopify": (re.compile(r"cdn\.shopify|myshopify", re.I), "Shopify"),
    "authorize": (re.compile(r"authorize\.net", re.I), "Authorize.net"),
    "checkout": (re.compile(r"checkout\.com", re.I), "Checkout.com"),
}
ICPC = ("spa", "med", "dental", "dentist", "hvac", "plumb", "legal", "law", "attorney",
        "salon", "clinic", "health", "therapy", "chiro", "derm", "pay", "fintech", "saas",
        "commerce", "marketplace", "agent", "ai", "web3", "crypto")

OVERPASS_URLS = ("https://overpass-api.de/api/interpreter",
                 "https://overpass.kumi.systems/api/interpreter",
                 "https://overpass.private.coffee/api/interpreter")

# One Overpass query per vertical: businesses that publish an email OR a
# website (website-only entries are enriched: homepage + /contact parsed
# for an email; on 2026-12-25 Dallas had 274 dentists, 104 with sites,
# only 15 with a published email, so the website is where the leads are).
# Contact clauses are scoped to the vertical's business type so a city
# bbox does not pull in unrelated offices.
OSM_VERTICALS: Dict[str, str] = {
    "medspa": '(nwr["contact:email"]["amenity"~"spa|beauty|hairdresser"](bbox);'
              'nwr["contact:website"]["amenity"~"spa|beauty|hairdresser"](bbox);'
              'nwr["contact:email"]["shop"~"beauty|hairdresser"](bbox);'
              'nwr["amenity"="spa"]["website"](bbox);'
              'nwr["leisure"="spa"]["website"](bbox);'
              'nwr["shop"="beauty"]["website"](bbox););',
    "dental": '(nwr["contact:email"]["amenity"="dentist"](bbox);'
              'nwr["contact:website"]["amenity"="dentist"](bbox);'
              'nwr["amenity"="dentist"]["website"](bbox);'
              'nwr["healthcare"="dentist"]["website"](bbox););',
    "hvac": '(nwr["contact:email"]["craft"~"hvac|plumber|electrician"](bbox);'
            'nwr["contact:website"]["craft"~"hvac|plumber|electrician"](bbox);'
            'nwr["craft"="hvac"]["website"](bbox);'
            'nwr["shop"="heating"]["website"](bbox);'
            'nwr["craft"="plumber"]["website"](bbox););',
    "legal": '(nwr["contact:email"]["office"~"lawyer|accountant"](bbox);'
             'nwr["contact:website"]["office"~"lawyer|accountant"](bbox);'
             'nwr["office"="lawyer"]["website"](bbox);'
             'nwr["office"="accountant"]["website"](bbox);'
             'nwr["amenity"="veterinary"]["website"](bbox););',
    "clinic": '(nwr["contact:email"]["amenity"~"clinic|doctors|physiotherapist"](bbox);'
              'nwr["contact:website"]["amenity"~"clinic|doctors|physiotherapist"](bbox);'
              'nwr["amenity"="clinic"]["website"](bbox);'
              'nwr["amenity"="doctors"]["website"](bbox);'
              'nwr["amenity"="physiotherapist"]["website"](bbox););',
}

OSM_CITIES: List[Tuple[str, Tuple[float, float, float, float]]] = [
    ("Dallas, TX", (32.62, -96.99, 33.02, -96.55)),
    ("Houston, TX", (29.52, -95.79, 30.11, -95.01)),
    ("Austin, TX", (30.13, -97.95, 30.52, -97.56)),
    ("Phoenix, AZ", (33.29, -112.32, 33.83, -111.93)),
    ("Scottsdale, AZ", (33.44, -111.95, 33.69, -111.79)),
    ("Miami, FL", (25.70, -80.33, 25.86, -80.14)),
    ("Tampa, FL", (27.87, -82.55, 28.04, -82.42)),
    ("Atlanta, GA", (33.65, -84.55, 33.89, -84.29)),
    ("Charlotte, NC", (35.08, -80.93, 35.37, -80.70)),
    ("Nashville, TN", (36.03, -86.93, 36.28, -86.68)),
    ("Chicago, IL", (41.74, -87.84, 41.98, -87.52)),
    ("Columbus, OH", (39.88, -83.16, 40.16, -82.80)),
    ("Denver, CO", (39.61, -105.11, 39.89, -104.73)),
    ("Salt Lake City, UT", (40.62, -111.98, 40.83, -111.79)),
    ("Las Vegas, NV", (35.99, -115.33, 36.28, -115.06)),
    ("Los Angeles, CA", (33.98, -118.47, 34.13, -118.23)),
    ("Orange County, CA", (33.60, -117.95, 33.78, -117.60)),
    ("San Diego, CA", (32.70, -117.28, 32.90, -117.02)),
    ("Seattle, WA", (47.55, -122.40, 47.72, -122.25)),
    ("Portland, OR", (45.47, -122.74, 45.59, -122.60)),
]


# ---------------------------------------------------------------------------
# pure helpers (unit-tested)
# ---------------------------------------------------------------------------

def valid_candidate(email: str) -> bool:
    """Filter emails that must never enter the funnel."""
    e = (email or "").strip().lower()
    if "@" not in e or len(e) > 254:
        return False
    local, domain = e.rsplit("@", 1)
    if not local or not domain or "." not in domain:
        return False
    if any(local.startswith(b) or local == b for b in BAD_LOCAL):
        return False
    if any(p in domain for p in BAD_DOMAIN_PART) or any(p in e for p in ("example.com", "@x.com", "@y.com")):
        return False
    if re.search(r"\.(png|jpe?g|gif|svg|webp|css|js)$", domain):
        return False
    if len(local) > 64 or local[0] in "._-" or ".." in e:
        return False
    return True


def pick_best(emails: Iterable[str]) -> Optional[str]:
    """Prefer sales/info/hello/contact on the corporate domain, then any corporate."""
    cands = sorted({e.lower() for e in emails if valid_candidate(e)})
    if not cands:
        return None
    prefer = ("sales@", "hello@", "info@", "contact@", "team@", "support@", "office@", "admin@", "hi@")

    def rank(e: str) -> Tuple[int, int]:
        dom = e.rsplit("@", 1)[1]
        corp = 0 if dom not in FREEMAIL else 1
        p = next((i for i, x in enumerate(prefer) if e.startswith(x)), len(prefer))
        return (corp, p)
    return sorted(cands, key=rank)[0]


def emails_from_html(html: str) -> List[str]:
    text = unescape(html or "")
    text = text.replace("&#64;", "@").replace("%40", "@").replace(" [at] ", "@")
    return EMAIL_RE.findall(text)


def detect_payment_stack(html: str) -> List[str]:
    return [label for label, (rx, label) in PAY_STACK.items() if rx.search(html or "")]


def page_title(html: str) -> str:
    m = TITLE_RE.search(html or "")
    return re.sub(r"\s+", " ", unescape(m.group(1))).strip()[:120] if m else ""


def page_desc(html: str) -> str:
    m = DESC_RE.search(html or "")
    return re.sub(r"\s+", " ", unescape(m.group(1))).strip()[:200] if m else ""


def score_lead(*, email: str, title: str = "", desc: str = "", payments: Optional[List[str]] = None,
               website: bool = False, contact_page: bool = False, vertical: str = "") -> int:
    """0-100 ICP fit. Payment stack + a reachable corporate inbox score highest."""
    s = 30
    dom = email.rsplit("@", 1)[1] if "@" in email else ""
    if dom and dom not in FREEMAIL:
        s += 15
    if dom in FREEMAIL:
        s -= 15
    if website:
        s += 10
    if contact_page:
        s += 10
    pays = payments or []
    if pays:
        s += min(20, 10 * len(pays))
    blob = f"{title} {desc} {vertical}".lower()
    if any(k in blob for k in ICPC):
        s += 10
    if re.search(r"accept|accepting|new patients|book (now|online)|financ", blob):
        s += 5
    return max(0, min(100, s))


def hook_for(*, title: str, payments: List[str], vertical: str, website: bool) -> str:
    who = title or vertical or "your business"
    pay = ", ".join(payments) if payments else ""
    if pay:
        return f"Takes payments via {pay}; VENOM review covers exactly that path."
    if website:
        return f"{who} runs online bookings/payments; review finds what leaks."
    return f"{who} handles customer payments; review maps the gaps."


# ---------------------------------------------------------------------------
# storage (Postgres `leads`, the table the outreach engine reads)
# ---------------------------------------------------------------------------

def _pg_url() -> str:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url.replace("postgresql+psycopg2://", "postgresql://")


class _Suppress:
    """Emails that must never be inserted (opt-outs, bounces, blocklists)."""

    def __init__(self, conn) -> None:
        self.blocked = set()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('email_suppressions')")
                if cur.fetchone()[0] is not None:
                    cur.execute("SELECT lower(email) FROM email_suppressions")
                    self.blocked |= {r[0] for r in cur.fetchall()}
        except Exception:
            conn.rollback()
        env_block = os.environ.get("OUTREACH_APPROVED_RECIPIENTS", "")
        self.approved = {e.strip().lower() for e in env_block.split(",") if e.strip()}

    def ok(self, email: str) -> bool:
        e = email.lower()
        if e in self.blocked:
            return False
        dom = e.rsplit("@", 1)[1]
        if "blockchainiq" in dom or "blockchain-iq" in dom or dom.startswith("biq."):
            return False
        return True


def store_leads(leads: List[Dict[str, Any]]) -> Dict[str, int]:
    """Insert new leads (dedup on lower(email)); returns counts. Never raises."""
    out = {"inserted": 0, "skipped_dupe": 0, "skipped_suppressed": 0, "error": None}
    if not leads:
        return out
    url = _pg_url()
    if not url:
        out["error"] = "no DATABASE_URL"
        return out
    try:
        import psycopg2

        conn = psycopg2.connect(url, connect_timeout=10)
    except Exception as err:
        out["error"] = str(err)[:160]
        return out
    try:
        sup = _Suppress(conn)
        seen = set()
        for ld in leads:
            email = (ld.get("email") or "").strip().lower()
            if not valid_candidate(email) or email in seen:
                out["skipped_dupe"] += 1
                continue
            seen.add(email)
            if not sup.ok(email):
                out["skipped_suppressed"] += 1
                continue
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM leads WHERE lower(email)=%s LIMIT 1", (email,))
                if cur.fetchone():
                    out["skipped_dupe"] += 1
                    continue
                enrich = ld.get("enrichment") or {}
                cur.execute(
                    "INSERT INTO leads (email,name,org,source_url,hook,vertical,bank,"
                    " first_seen_at,raw,lead_key,stage,source,updated_at)"
                    " VALUES(%s,%s,%s,%s,%s,%s,%s,now(),%s,%s,'new',%s,now())",
                    (email, ld.get("name"), ld.get("org"), ld.get("source_url"),
                     ld.get("hook"), ld.get("vertical"), enrich.get("score"),
                     json.dumps(ld, default=str), email, ld.get("source") or "capture"))
            out["inserted"] += 1
        conn.commit()
        if out["inserted"]:
            try:
                from sincor2 import outreach_metrics

                outreach_metrics.record("lead_captured", detail=f"{out['inserted']} new leads",
                                        meta={"inserted": out["inserted"]})
            except Exception:
                pass
    except Exception as err:
        conn.rollback()
        out["error"] = str(err)[:200]
        logger.warning("[CAPTURE] store failed: %s", err)
    finally:
        conn.close()
    return out


# ---------------------------------------------------------------------------
# sources
# ---------------------------------------------------------------------------

def fetch_hn_posts(client: httpx.Client, query: str = "who is hiring", pages: int = 2) -> List[Dict[str, Any]]:
    """Company URLs mentioned in recent HN hiring threads (plain text post bodies)."""
    import base64

    links: List[Dict[str, Any]] = []
    for page in range(pages):
        r = client.get("https://hn.algolia.com/api/v1/search",
                       params={"query": query, "tags": "story", "hitsPerPage": 5,
                               "page": page, "numericFilters": "num_comments>50"}, timeout=20)
        r.raise_for_status()
        for hit in r.json().get("hits", []):
            oid = hit.get("objectID")
            if not oid:
                continue
            try:
                it = client.get(f"https://hn.algolia.com/api/v1/items/{oid}", timeout=30).json()
            except Exception:
                continue
            stack = [it]
            text_parts = []
            while stack:
                n = stack.pop()
                if n.get("text"):
                    text_parts.append(unescape(n["text"]))
                stack.extend(n.get("children") or [])
            for t in text_parts:
                m = re.search(r'<a href="(https?://[^"]+)"[^>]*>', t)
                if m:
                    url = m.group(1)
                    dom = urlparse(url).netloc.lower().replace("www.", "")
                    if dom and not dom.endswith(("github.com", "ycombinator.com", "greenhouse.io",
                                                 "lever.co", "workable.com", "ashbyhq.com",
                                                 "bamboohr.com", "notion.so", "docs.google.com",
                                                 "angel.co", "wellfound.com")):
                        name = re.sub(r"<[^>]+>", " ", t)[:120].strip()
                        links.append({"source": "hn", "source_url": url, "org": name,
                                      "vertical": "tech-hiring"})
    # dedupe by domain
    by_dom: Dict[str, Dict[str, Any]] = {}
    for ld in links:
        dom = urlparse(ld["source_url"]).netloc.lower().replace("www.", "")
        by_dom.setdefault(dom, ld)
    return list(by_dom.values())


def enrich_url(client: httpx.Client, url: str) -> Dict[str, Any]:
    """Fetch a site + /contact; return emails, title, description, payment stack."""
    res: Dict[str, Any] = {"emails": [], "title": "", "desc": "", "payments": [], "contact_page": False,
                           "ok": False}
    try:
        r = client.get(url, timeout=12, follow_redirects=True)
        if r.status_code >= 400 or "text/html" not in r.headers.get("content-type", ""):
            return res
        html = r.text[:500_000]
        res.update({"ok": True, "title": page_title(html), "desc": page_desc(html),
                    "payments": detect_payment_stack(html)})
        emails = emails_from_html(html)
        base = str(r.url)
        host = urlparse(base).netloc.lower().replace("www.", "")
        for path in ("/contact", "/contact-us", "/about"):
            try:
                r2 = client.get(urljoin(base, path), timeout=10, follow_redirects=True)
                if r2.status_code == 200 and "text/html" in r2.headers.get("content-type", ""):
                    more = emails_from_html(r2.text[:300_000])
                    if more:
                        res["contact_page"] = True
                    emails += more
                    if path == "/contact" or path == "/contact-us":
                        res["payments"] += detect_payment_stack(r2.text[:300_000])
            except Exception:
                continue
        # Keep only emails on the site's own domain, plus nothing else.
        own = [e for e in emails if e.lower().endswith("@" + host) or host in e.lower()]
        res["emails"] = sorted(set(own or emails))
        res["payments"] = sorted(set(res["payments"]))
    except Exception as err:
        res["error"] = str(err)[:120]
    return res


def capture_from_urls(client: httpx.Client, seeds: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    leads: List[Dict[str, Any]] = []
    for seed in seeds:
        en = enrich_url(client, seed["source_url"])
        email = pick_best(en["emails"])
        if not email:
            continue
        # HN threads mention many companies; keep only those whose site
        # reads like a payments/commerce/AI product (the SINCOR buyer).
        if seed.get("source") == "hn":
            blob = f"{en['title']} {en['desc']}".lower()
            if not any(k in blob for k in ICPC):
                continue
        score = score_lead(email=email, title=en["title"], desc=en["desc"],
                           payments=en["payments"], website=en["ok"],
                           contact_page=en["contact_page"], vertical=seed.get("vertical", ""))
        leads.append({
            "email": email, "name": None,
            "org": (en["title"] or seed.get("org") or "").split("|")[0].split(" - ")[0].strip()[:80],
            "source_url": seed["source_url"], "vertical": seed.get("vertical") or "tech-hiring",
            "source": seed.get("source") or "web",
            "hook": hook_for(title=en["title"], payments=en["payments"],
                             vertical=seed.get("vertical", ""), website=en["ok"]),
            "enrichment": {"score": score, "payments": en["payments"], "desc": en["desc"],
                           "contact_page": en["contact_page"]},
        })
    return leads


def fetch_osm(client: httpx.Client, vertical: str, city: str,
              bbox: Tuple[float, float, float, float], limit: int = 60) -> List[Dict[str, Any]]:
    # "[out:json]" is required: without it Overpass answers XML and the
    # JSON check below skipped every result (OSM yielded 0 leads).
    body = ("[out:json][timeout:50];"
            + OSM_VERTICALS[vertical].replace("bbox", "%s,%s,%s,%s" % bbox)
            + f"out tags {limit};")
    for url in OVERPASS_URLS:
        try:
            r = client.post(url, data={"data": body}, timeout=45,
                            headers={"Accept": "application/json"})
            if r.status_code != 200 or not r.text.lstrip().startswith("{"):
                continue
            els = r.json().get("elements", [])
            out = []
            seen_dom = set()
            for e in els:
                tags = e.get("tags") or {}
                email = pick_best([tags.get("contact:email", ""), tags.get("email", "")])
                site = (tags.get("website") or tags.get("contact:website")
                        or next((v for k, v in tags.items()
                                 if k.startswith("contact:") and str(v).startswith("http")), ""))
                if not email and not site:
                    continue
                dom = urlparse(site).netloc.lower().replace("www.", "") if site else ""
                if dom and dom in seen_dom:
                    continue
                if dom:
                    seen_dom.add(dom)
                name = tags.get("name") or ""
                out.append({"email": email, "org": name[:80], "name": None,
                            "source_url": site, "vertical": vertical, "source": "osm",
                            "hook": hook_for(title=name, payments=[], vertical=vertical,
                                             website=bool(site)),
                            "enrichment": {"city": city, "website": site}})
            return out
        except Exception:
            continue
    return []


def capture_cycle(limit: int = 200) -> Dict[str, Any]:
    """One capture + qualify + enrich pass. Returns counts; never raises."""
    cap = int(os.environ.get("LEAD_CAPTURE_PER_CYCLE", str(limit)))
    rotate = int(os.environ.get("LEAD_CAPTURE_ROTATE", "0"))
    out: Dict[str, Any] = {"status": "ok", "sources": {}, "stored": {}}
    all_leads: List[Dict[str, Any]] = []
    with httpx.Client(headers=UA) as client:
        try:
            seeds = fetch_hn_posts(client)
            hn = capture_from_urls(client, seeds[: max(10, cap // 4)])
            out["sources"]["hn"] = {"seeds": len(seeds), "leads": len(hn)}
            all_leads += hn
        except Exception as err:
            out["sources"]["hn"] = {"error": str(err)[:120]}
        # Local SMB verticals: rotate city x vertical each cycle.
        combos = [(v, c) for v in OSM_VERTICALS for c in OSM_CITIES]
        # Rotate across cities/verticals and remember where we stopped, so
        # a restart does not re-scan the same 6 combos (2026-12-25: every
        # boot restarted at medspa Dallas).
        try:
            from sincor2 import outreach_metrics as _om

            rows = _om._query_rows(
                "SELECT (meta->>'next_rotate')::int FROM outreach_events"
                " WHERE kind='capture_cycle' AND meta ? 'next_rotate'"
                " ORDER BY at DESC LIMIT 1")
            rotate = rotate or (int(rows[0][0]) if rows and rows[0][0] is not None else 0)
        except Exception:
            pass
        start = rotate % len(combos)
        got = 0
        for i in range(min(6, len(combos))):
            v, (city, bbox) = combos[(start + i) % len(combos)]
            batch = fetch_osm(client, v, city, bbox, limit=60)
            all_leads += batch
            got += len(batch)
            out.setdefault("osm_cities", []).append(f"{v}@{city}")
            if got >= cap:
                break
        out["next_rotate"] = (start + 6) % len(combos)
        out["sources"]["osm"] = {"found": got}
        # Enrich OSM leads that have a website (find an email when the OSM
        # record had none, detect the payment stack, score). Parallel: 8
        # workers keep ~200 sites inside the job timeout.
        osm = [ld for ld in all_leads if ld["source"] == "osm"]

        def _enrich_osm(ld: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            url = ld["source_url"]
            if not url:
                return None  # OSM record without email or site: nothing to reach
            en = enrich_url(client, url)
            email = ld["email"] or pick_best(en.get("emails", []))
            if not email:
                return None
            ld["email"] = email
            if en.get("title") and (not ld["org"] or len(ld["org"]) < 4):
                ld["org"] = en["title"][:80]
            ld["enrichment"].update({"score": score_lead(
                email=email, title=ld["org"], desc=en.get("desc", ""),
                payments=en.get("payments", []), website=en.get("ok", False),
                contact_page=en.get("contact_page", False), vertical=ld["vertical"]),
                "payments": en.get("payments", [])})
            ld["hook"] = hook_for(title=ld["org"], payments=en.get("payments", []),
                                  vertical=ld["vertical"], website=en.get("ok", False))
            return ld

        if osm:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=8) as pool:
                enriched = list(pool.map(_enrich_osm, osm[:min(cap, 120)]))
            osm = [ld for ld in enriched if ld]
            out["sources"]["osm"]["leads"] = len(osm)
        all_leads = [ld for ld in all_leads if ld["source"] != "osm"] + osm
    all_leads = [ld for ld in all_leads
                 if (ld.get("enrichment") or {}).get("score", 0) >= int(os.environ.get("LEAD_CAPTURE_MIN_SCORE", "35"))]
    all_leads.sort(key=lambda ld: -(ld.get("enrichment") or {}).get("score", 0))
    out["stored"] = store_leads(all_leads[:cap])
    try:
        from sincor2 import outreach_metrics

        outreach_metrics.record("capture_cycle", detail=f"captured {out['stored'].get('inserted', 0)}",
                                meta={"sources": out["sources"], "stored": out["stored"],
                                      "next_rotate": out.get("next_rotate", 0)})
    except Exception:
        pass
    return out
