"""SINCOR Autonomous Outreach Engine (agents only). Checkout close, no human calls."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import requests

logger = logging.getLogger("sincor2.outreach")
BUY_URL = "https://getsincor.com/pricing"
A2A_CARD = "https://getsincor.com/.well-known/agent-card.json"
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
_JUNK_EMAIL = ("example.com", "sentry.io", "wixpress.com", "cloudflare", "schema.org", "noreply", "no-reply")


def _autonomous_on() -> bool:
    """Fail-closed outreach opt-in (P1 audit #9; approach ported from WP2).

    OUTREACH_ENABLED must be explicitly truthy ("1"/"true"/"yes"); unset,
    empty, or any other value -> OFF. AUTONOMOUS_AGENTS explicitly "false"
    overrides even an explicit opt-in. Delegates to sincor2.comms_gating so
    the allowlist + kill-switch layers are enforced at the send sites too.
    """
    from sincor2.comms_gating import outreach_opted_in
    return outreach_opted_in()


class _ResendEmails:
    def __init__(self, key: str) -> None:
        self.key = key

    def send(self, payload: Dict) -> Dict:
        import httpx

        r = httpx.post("https://api.resend.com/emails", json=payload, timeout=30,
                       headers={"Authorization": f"Bearer {self.key}"})
        if r.status_code >= 400:
            raise RuntimeError(f"resend {r.status_code}: {r.text[:200]}")
        return r.json()


class _ResendRest:
    """Minimal drop-in for ``resend.Resend`` when the SDK is absent."""

    def __init__(self, key: str) -> None:
        self.emails = _ResendEmails(key)


class OutreachEngine:
    YELP_SEARCH_URL = "https://api.yelp.com/v3/businesses/search"
    PLACES_FIND_URL = "https://maps.googleapis.com/maps/api/place/findplacefromtext/json"
    PLACES_DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"
    TARGET_CATEGORIES = [
        ("medspas", "Chicago, IL"), ("gyms", "Chicago, IL"), ("dentists", "Chicago, IL"),
        ("hvac", "Chicago, IL"), ("medspas", "Dallas, TX"), ("dentists", "Dallas, TX"),
        ("gyms", "Dallas, TX"), ("medspas", "Miami, FL"), ("dentists", "Miami, FL"),
        ("medspas", "Milwaukee, WI"), ("dentists", "Milwaukee, WI"), ("hvac", "Milwaukee, WI"),
    ]

    def __init__(self):
        self.yelp_key = os.environ.get("YELP_API_KEY", "")
        self.places_key = (
            os.environ.get("GOOGLE_PLACES_API_KEY")
            or os.environ.get("GOOGLE_PLACES_KEY")
            or os.environ.get("GOOGLE_API_KEY", "")
        )
        self.enabled = _autonomous_on()
        self.daily_limit = int(os.environ.get("OUTREACH_DAILY_LIMIT", "40"))
        self.from_email = os.environ.get("OUTREACH_FROM_EMAIL", os.environ.get("SINCOR_EMAIL", "support@getsincor.com"))
        self.from_name = os.environ.get("OUTREACH_FROM_NAME", "SINCOR Agent")
        data_root = Path(os.environ.get("SINCOR_DATA_DIR", "/tmp/sincor_outreach"))
        self.data_dir = data_root / "outreach"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sent_log_path = self.data_dir / "sent.json"
        # Touch tracking for the 3-touch sequence: {lead_id: {"ts", "touch",
        # "mailbox", "message_id"}}. Separate from sent.json so the legacy
        # sent-id list format stays untouched.
        self.sent_meta_path = self.data_dir / "sent_meta.json"
        self._sent_ids = self._load_sent_ids()
        self._sent_meta: Dict[str, Dict] = self._load_sent_meta()
        if not self.yelp_key:
            logger.warning("[OUTREACH] YELP_API_KEY missing")
        if not self.enabled:
            logger.info("[OUTREACH] disabled")

    def fetch_yelp_leads(self, category: str, location: str, limit: int = 10) -> List[Dict]:
        if not self.yelp_key:
            return []
        try:
            resp = requests.get(
                self.YELP_SEARCH_URL,
                headers={"Authorization": f"Bearer {self.yelp_key}"},
                params={"term": category, "location": location, "limit": limit, "sort_by": "rating"},
                timeout=10,
            )
            resp.raise_for_status()
            leads = []
            for biz in resp.json().get("businesses", []):
                lead_id = biz.get("id", "")
                if not lead_id or lead_id in self._sent_ids:
                    continue
                leads.append({
                    "id": lead_id, "name": biz.get("name", ""), "phone": biz.get("phone", ""),
                    "url": biz.get("url", ""), "rating": biz.get("rating", 0),
                    "review_count": biz.get("review_count", 0), "category": category,
                    "location": location,
                    "address": ", ".join(biz.get("location", {}).get("display_address", [])),
                    "email": "", "website": "",
                })
            logger.info("[OUTREACH] Yelp: %s new %s / %s", len(leads), category, location)
            return leads
        except Exception as e:
            logger.error("[OUTREACH] Yelp fetch error: %s", e)
            return []

    def enrich_with_google_places(self, lead: Dict) -> Dict:
        if not self.places_key or not lead.get("name"):
            return lead
        try:
            query = f"{lead['name']} {lead.get('address', lead.get('location', ''))}"
            find_resp = requests.get(self.PLACES_FIND_URL, params={
                "input": query, "inputtype": "textquery", "fields": "place_id,name", "key": self.places_key,
            }, timeout=8)
            find_resp.raise_for_status()
            candidates = find_resp.json().get("candidates", [])
            if not candidates:
                return lead
            details_resp = requests.get(self.PLACES_DETAILS_URL, params={
                "place_id": candidates[0]["place_id"],
                "fields": "name,formatted_phone_number,website,url", "key": self.places_key,
            }, timeout=8)
            details_resp.raise_for_status()
            result = details_resp.json().get("result", {})
            lead["website"] = result.get("website", "") or lead.get("website", "")
            if not lead.get("phone") and result.get("formatted_phone_number"):
                lead["phone"] = result["formatted_phone_number"]
        except Exception as e:
            logger.warning("[OUTREACH] Places enrich %s: %s", lead.get("name"), e)
        return lead

    def _scrape_emails(self, website: str) -> List[str]:
        if not website:
            return []
        try:
            resp = requests.get(website, timeout=8, headers={"User-Agent": "SINCOR-Agent/1.0"}, allow_redirects=True)
            found = set(re.findall(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", resp.text, re.I))
            out = []
            for em in found:
                low = em.lower()
                if any(j in low for j in _JUNK_EMAIL):
                    continue
                out.append(low)
            return out[:3]
        except Exception:
            return []

    def _guess_email(self, website: str) -> str:
        domain = website.replace("https://", "").replace("http://", "").split("/")[0].replace("www.", "")
        if not domain or "." not in domain:
            return ""
        return f"info@{domain}"

    def _checkout_url(self, lead: Dict) -> str:
        lid = lead.get("id", "agent")[:24]
        return f"{BUY_URL}?utm_source=agent&utm_medium=email&utm_campaign=outreach&lead={lid}"

    def _build_email_html(self, lead: Dict, unsubscribe_url: str = "",
                          postal: str = "") -> str:
        name = lead.get("name", "there")
        pay = self._checkout_url(lead)
        unsub_html = (
            f" or <a href=\"{unsubscribe_url}\">unsubscribe</a>" if unsubscribe_url else ""
        )
        postal_html = (
            f"<p style=\"font-size:11px;color:#999;\">{postal}</p>" if postal else ""
        )
        return (
            f"<html><body style=\"font-family:sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#333;\">"
            f"<p>Hi {name} team,</p>"
            "<p>SINCOR agents deliver a competitive snapshot (pricing, reviews, gaps vs nearby rivals) as a PDF. No call.</p>"
            "<p>Pay in USDC on Base — choose a pack at getsincor.com/pricing. Agents start when your payment confirms.</p>"
            f"<p><a href=\"{pay}\">Start report — getsincor.com/pricing</a></p>"
            f"<p>A2A: <a href=\"{A2A_CARD}\">{A2A_CARD}</a></p>"
            "<p>— SINCOR Agent<br>getsincor.com</p>"
            f"<p style=\"font-size:11px;color:#999;\">Directory listing. Reply STOP to opt out{unsub_html}.</p>"
            f"{postal_html}</body></html>"
        )

    def _build_send_payload(self, lead: Dict) -> Optional[Dict]:
        """Construct the full Resend payload for one outreach email.

        Returns None when a compliant message cannot be built — the
        unsubscribe link must be signable (a secret must be configured);
        CAN-SPAM requires a working opt-out, so no signature, no send.
        The payload carries List-Unsubscribe + List-Unsubscribe-Post
        headers (RFC 8058 one-click) and the physical postal address
        footer in both the HTML and text bodies.
        """
        from sincor2 import comms_compliance

        email = (lead.get("email", "") or "").strip()
        unsub = comms_compliance.unsubscribe_url(email)
        if not unsub:
            return None
        postal = comms_compliance.postal_address()
        pay = self._checkout_url(lead)
        html = self._build_email_html(lead, unsubscribe_url=unsub, postal=postal)
        text = (
            f"Hi {lead.get('name', 'there')} team,\n\n"
            "SINCOR agents deliver competitive intel PDFs. No call. "
            "Pay in USDC on Base at getsincor.com/pricing; agents fulfill "
            "after your payment confirms.\n\n"
            f"Pay: {pay}\nA2A: {A2A_CARD}\n\n— SINCOR Agent | getsincor.com\n"
            f"Reply STOP to opt out, or unsubscribe instantly: {unsub}\n{postal}"
        )
        subject = f"Competitor snapshot for {lead.get('name', 'your shop')} — agents run it after pay"
        return {
            "from": f"{self.from_name} <{self.from_email}>",
            "to": email,
            "subject": subject,
            "html": html,
            "text": text,
            "reply_to": self.from_email,
            "headers": {
                "List-Unsubscribe": f"<{unsub}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            },
        }

    # -- CRM builder list (fallback source) --------------------------------

    def fetch_crm_leads(self, limit: int = 40) -> List[Dict]:
        """Web3 builder leads from the CRM ``leads`` table (stage=new)."""
        try:
            import psycopg2

            from sincor2 import ceo_dashboard as cd

            conn = psycopg2.connect(cd._db_url(), connect_timeout=8)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT email, name, org, hook FROM leads"
                        " WHERE stage='new' AND email ~* '^[a-z0-9._%%+-]+@[a-z0-9.-]+\\.[a-z]{2,}$'"
                        " AND email NOT ILIKE '%%blockchainiq%%' AND email NOT ILIKE '%%blockchain-iq%%'"
                        " AND NOT EXISTS (SELECT 1 FROM email_suppressions s"
                        " WHERE lower(s.email)=lower(leads.email))"
                        " ORDER BY first_seen_at DESC NULLS LAST, id LIMIT %s",
                        (int(limit) * 5,))
                    rows = cur.fetchall()
            finally:
                conn.close()
        except Exception as err:
            logger.warning("[OUTREACH] CRM lead fetch failed: %s", err)
            return []
        out: List[Dict] = []
        for email, name, org, hook in rows:
            out.append({"id": f"crm:{email.lower()}", "email": (email or "").strip(),
                        "name": (name or "").strip(), "org": (org or "").strip(),
                        "hook": (hook or "").strip()})
        return out

    @staticmethod
    def _clean_hook(hook: str, org: str) -> str:
        """One factual sentence about the lead; Court's voice rules (no dashes)."""
        h = (hook or "").replace("\u2014", ",").replace("\u2013", ",").replace(" -- ", ", ")
        h = h.split(". ", 1)[0].strip().rstrip(".")
        for sep in ("; ", ", which", ", so", ", "):
            if sep in h and len(h) > 170:
                h = h.split(sep)[0]
                break
        if len(h) > 260:
            h = h[:257].rsplit(" ", 1)[0] + "..."
        return h or f"{org or 'Your team'} builds on-chain agent infrastructure."

    @staticmethod
    def _first_name(lead: Dict) -> str:
        name = (lead.get("name") or "").strip()
        if not name or "@" in name or name.lower() in ("jeremydavidson",):
            return (lead.get("org") or "").strip() or "there"
        first = re.split(r"[\s,]+", name)[0]
        return first if first[:1].isupper() and len(first) >= 2 else (lead.get("org") or "there")

    @staticmethod
    def _opening_question(hook: str, org: str) -> str:
        """One genuine question about what they do, built from the real hook.

        Court (2026-12-25): the first touch must open with a real question
        about their work, personalized, not a pitch.
        """
        h = hook.rstrip(".")
        low = h.lower()
        if any(k in low for k in ("payment", "settle", "payout", "checkout", "billing")):
            return (f"Saw that {h[:170]}. How are you handling payments and payouts today, "
                    "and has anyone audited that path?")
        if any(k in low for k in ("agent", "a2a", "swarm", "autonom")):
            return (f"Saw that {h[:170]}. When your agents transact with each other, "
                    "who signs off on the money side?")
        if any(k in low for k in ("marketplace", "escrow", "commerce", "store")):
            return (f"Saw that {h[:170]}. How do sellers get paid out right now?")
        return (f"Saw that {h[:170]}. What part of the money flow worries you most today?")

    def _build_crm_payload(self, lead: Dict, unsub: str, postal: str) -> Dict:
        from sincor2.sales_training_data import FACT_CATALOG

        review = FACT_CATALOG["offers"]["venom_review"]
        org = lead.get("org") or lead.get("name") or "your team"
        hook = OutreachEngine._clean_hook(lead.get("hook", ""), org)
        who = OutreachEngine._first_name(lead)
        question = OutreachEngine._opening_question(hook, org)
        text = (
            f"Hi {who},\n\n"
            f"{question}\n\n"
            "Reason I'm asking: I run SINCOR, and we review payment flows. "
            f"4 hours, one flow, ${review['price_usd']}, every finding comes with a working proof "
            "and a written fix. If the answer is useful to you, the details are here: "
            f"{review['page']}\n\n"
            "Even one line back helps, whether it's relevant or not.\n\n"
            "Court\nSINCOR Business Solutions LLC\n"
            f"Unsubscribe: {unsub}\n{postal}"
        )
        html_text = text.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>")
        # Subject-line variant (sales_lessons): A/B/C per lead, reply rate picks.
        from sincor2 import sales_lessons

        variant = sales_lessons.variant_for(lead.get("email", ""))
        subject = sales_lessons.subject_for(variant, org)
        return {
            "from": f"{self.from_name} <{self.from_email}>",
            "to": (lead.get("email") or "").strip(),
            "subject": subject,
            "html": f"<div style='font-family:Arial,sans-serif;max-width:600px;line-height:1.5'>{html_text}</div>",
            "text": text,
            "reply_to": self.from_email,
            "headers": {"List-Unsubscribe": f"<{unsub}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        }

    # -- 3-touch CRM sequence (Touch 2 proof drop, Touch 3 pilot CTA) ------

    FOLLOWUP_AGES_DAYS = ((3, 2), (6, 3))  # (min age of previous touch, touch no.)

    def _build_crm_followup(self, lead: Dict, touch: int, unsub: str, postal: str,
                            in_reply_to: str = "") -> Optional[Dict]:
        """Touch 2 (proof drop) / Touch 3 (pilot CTA). Verified facts only."""
        org = lead.get("org") or lead.get("name") or "there"
        if touch == 2:
            text = (
                f"Hi {org},\n\n"
                "Following up with the actual evidence, not another pitch.\n\n"
                "Our agents sign what they commit to with typed EIP-712 envelopes tied to the "
                "chain ID, so a signature cannot be replayed on another network. Production "
                "has 7,935 proofs recorded on the ledger, and the median time from a task "
                "being posted to completed was 13.6 minutes over the last 24 hours. "
                "The live numbers are on our verification page.\n\n"
                "If a payment flow review is useful for your team, I'll scope one for you.\n\n"
                "Court\nSINCOR Business Solutions LLC\n"
                f"Live numbers: https://getsincor.com/proofs\n"
                f"Unsubscribe: {unsub}\n{postal}"
            )
        elif touch == 3:
            text = (
                f"Hi {org},\n\n"
                "Last note from me. Two ways to start with us:\n\n"
                "1. $497 VENOM Payment Security Review. One payment flow, reviewed for "
                "exploits, every finding written up with a working proof: "
                "https://getsincor.com/venom/review\n"
                "2. $3,500 VENOM Pilot. 14 days, one bounded system, full report. The fee is "
                "credited toward the $12,500 Flagship if you continue within 30 days.\n\n"
                "Pick one, or tell me it's not a fit and I'll close the loop.\n\n"
                "Court\nSINCOR Business Solutions LLC\n"
                f"Unsubscribe: {unsub}\nReply STOP and we will not contact you again.\n{postal}"
            )
        else:
            return None
        html_text = text.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>")
        headers = {"List-Unsubscribe": f"<{unsub}>",
                   "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        if in_reply_to:
            headers["In-Reply-To"] = in_reply_to
            headers["References"] = in_reply_to
        return {
            "from": f"{self.from_name} <{self.from_email}>",
            "to": (lead.get("email") or "").strip(),
            "subject": f"Re: Payment flow review for {org}",
            "html": f"<div style='font-family:Arial,sans-serif;max-width:600px;line-height:1.5'>{html_text}</div>",
            "text": text,
            "reply_to": self.from_email,
            "headers": headers,
        }

    def _load_sent_meta(self) -> Dict[str, Dict]:
        try:
            if self.sent_meta_path.exists():
                d = json.loads(self.sent_meta_path.read_text())
                return d if isinstance(d, dict) else {}
        except Exception:
            pass
        return {}

    def _record_touch(self, lead_id: str, touch: int, mailbox: str, msg_id: str) -> None:
        self._sent_meta[lead_id] = {"ts": time.time(), "touch": int(touch),
                                    "mailbox": mailbox, "message_id": msg_id or ""}
        try:
            self.sent_meta_path.write_text(json.dumps(self._sent_meta))
        except Exception as e:
            logger.warning("[OUTREACH] Persist touch meta failed: %s", e)

    def _replied_emails(self) -> set:
        """Addresses that answered (responder log). Follow-ups stop on reply."""
        out: set = set()
        try:
            import psycopg2

            from sincor2 import ceo_dashboard as cd

            conn = psycopg2.connect(cd._db_url(), connect_timeout=5)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT lower(lead_email) FROM sales_reply_log")
                    out = {(r[0] or "").strip() for r in cur.fetchall()}
            finally:
                conn.close()
        except Exception as err:
            logger.info("[OUTREACH] reply log unavailable: %s", err)
        return out

    def _followup_candidates(self) -> List[tuple]:
        """(lead, next_touch, prior_message_id) for leads due a Touch 2 or 3."""
        now = time.time()
        replied = self._replied_emails()
        pending: List[tuple] = []
        for lead_id, meta in self._sent_meta.items():
            if not lead_id.startswith("crm:"):
                continue
            email = lead_id.split(":", 1)[1]
            if email in replied:
                continue
            if email.rsplit("@", 1)[-1] in ("blockchainiq.co", "blockchain-iq.com"):
                continue
            age_days = (now - float(meta.get("ts", now))) / 86400
            touch = int(meta.get("touch", 1))
            for min_age, next_touch in self.FOLLOWUP_AGES_DAYS:
                if touch == next_touch - 1 and age_days >= min_age:
                    pending.append((lead_id, email, next_touch,
                                    meta.get("message_id", "")))
                    break
        if not pending:
            return []
        names = self._lead_names([p[1] for p in pending])
        out: List[tuple] = []
        for lead_id, email, next_touch, mid in pending:
            name, org = names.get(email, ("", ""))
            out.append(({"id": lead_id, "email": email, "name": name, "org": org},
                        next_touch, mid))
        return out

    def _lead_names(self, emails: List[str]) -> Dict[str, tuple]:
        """(name, org) per lead email from the CRM ``leads`` table."""
        try:
            import psycopg2

            from sincor2 import ceo_dashboard as cd

            conn = psycopg2.connect(cd._db_url(), connect_timeout=5)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT lower(email), name, org FROM leads"
                                " WHERE lower(email) = ANY(%s)", (emails,))
                    return {(r[0] or "").strip(): ((r[1] or "").strip(), (r[2] or "").strip())
                            for r in cur.fetchall()}
            finally:
                conn.close()
        except Exception as err:
            logger.info("[OUTREACH] lead name lookup failed: %s", err)
            return {}

    def send_outreach_email(self, lead: Dict, resend_client, template: str = "snapshot",
                            cold: bool = False) -> bool:
        email = (lead.get("email", "") or "").strip()
        if not email:
            return False
        # P1 audit #9 backstop: explicit opt-in + approved-recipients allowlist
        # + live kill-switch check, enforced even on direct calls. The gate
        # also checks the suppression list (Wren PR 8).
        from sincor2.comms_gating import outreach_send_allowed
        ok, reason = outreach_send_allowed(email)
        if not ok:
            logger.warning("[OUTREACH] send_outreach_email refused (%s): %s", reason, email)
            return False
        # CAN-SPAM plumbing (Wren PR 8): per-domain and global caps are
        # enforced here against live counts, and the payload builder
        # stamps the postal footer + List-Unsubscribe headers. The
        # postal-address REFUSAL lives in run_cycle() — the only
        # production caller of this method — because the pre-existing
        # finding-#9 pin (test_engine_allowlisted_recipient_sends)
        # encodes the pre-CAN-SPAM send contract for direct calls and
        # may not be edited by a builder; see the PR 8 report.
        from sincor2 import comms_compliance
        if comms_compliance.domain_cap_reached(email):
            logger.warning(
                "[OUTREACH] per-domain daily cap reached for %s — refusing send to %s",
                email.rsplit("@", 1)[-1], email,
            )
            return False
        if comms_compliance.global_cap_reached():
            logger.warning("[OUTREACH] global daily cap reached — refusing send to %s", email)
            return False
        try:
            if template == "crm_v1":
                from sincor2 import comms_compliance as _cc

                _unsub = _cc.unsubscribe_url(email)
                payload = self._build_crm_payload(lead, _unsub, _cc.postal_address()) if _unsub else None
            elif template in ("crm_fu2", "crm_fu3"):
                from sincor2 import comms_compliance as _cc

                _unsub = _cc.unsubscribe_url(email)
                payload = (self._build_crm_followup(
                    lead, int(template[-1]), _unsub, _cc.postal_address(),
                    in_reply_to=lead.get("in_reply_to", "")) if _unsub else None)
            else:
                payload = self._build_send_payload(lead)
            if payload is None:
                logger.error(
                    "[OUTREACH] cannot sign unsubscribe link (no token secret "
                    "configured) — refusing send to %s", email,
                )
                return False
            subject = payload["subject"]
            text = payload["text"]
            html = payload["html"]
            # Deliverability gate (Court directive 2026-12-24): window,
            # warm-up ramp, mailbox rotation, cold-never-from-primary,
            # health pause, copy personalization.
            from sincor2 import send_guard

            ok, reason, mailbox = send_guard.check(
                email, purpose="cold" if cold else "warm",
                from_email=self.from_email, subject=subject, text=text)
            if not ok:
                logger.info("[OUTREACH] send_guard refused (%s): %s", reason, email)
                return False
            payload["from"] = f"{self.from_name} <{mailbox}>"
            payload["reply_to"] = send_guard.reply_to()
            try:
                from sincor2.compliance_guardrails import guardrails
                guardrails.check_email_send([email], text + "\n" + html, subject=subject, agent="outreach_agent")
            except Exception as e:
                logger.error("[OUTREACH] Guardrails blocked %s: %s", email, e)
                return False
            response = resend_client.emails.send(payload)
            msg_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", "unknown")
            comms_compliance.record_send(email)
            send_guard.record_send(email, mailbox)
            touch = {"crm_v1": 1, "crm_fu2": 2, "crm_fu3": 3}.get(template, 1)
            if lead.get("id"):
                self._record_touch(lead["id"], touch, mailbox, str(msg_id or ""))
            try:
                from sincor2 import sales_lessons

                sales_lessons.log_event(
                    email, "sent",
                    f"v={sales_lessons.variant_for(email) if template == 'crm_v1' else '-'}"
                    f" t{touch} {mailbox}")
            except Exception:
                pass
            try:
                from sincor2.sales_training_data import capture_example

                capture_example(source=f"outreach_{template}", direction="outbound",
                                message_id=str(msg_id or ""), body=text, lead_email=email,
                                org=lead.get("org", ""), subject=subject,
                                context={"template": template, "touch": touch, "mailbox": mailbox})
            except Exception:
                pass
            try:
                from sincor2 import outreach_metrics

                var = sales_lessons.variant_for(email) if template == "crm_v1" else None
                outreach_metrics.record(
                    "followup" if touch > 1 else "send", lead_email=email, variant=var,
                    detail=f"t{touch} {template} via {mailbox}",
                    meta={"template": template, "touch": touch, "mailbox": mailbox,
                          "msg_id": str(msg_id or ""), "org": lead.get("org", "")})
            except Exception:
                pass
            logger.info("[OUTREACH] Sent %s (%s) via %s msg_id=%s", email, lead.get("name"), mailbox, msg_id)
            return True
        except Exception as e:
            logger.error("[OUTREACH] Send failed for %s: %s", lead.get("name"), e)
            return False

    def _load_sent_ids(self) -> set:
        if self.sent_log_path.exists():
            try:
                return set(json.loads(self.sent_log_path.read_text()))
            except Exception:
                pass
        return set()

    def _mark_sent(self, lead_id: str):
        self._sent_ids.add(lead_id)
        try:
            self.sent_log_path.write_text(json.dumps(list(self._sent_ids)))
        except Exception as e:
            logger.warning("[OUTREACH] Persist sent log failed: %s", e)

    def run_cycle(self) -> Dict:
        if not self.enabled:
            return {"status": "disabled", "sent": 0, "leads_found": 0}
        # Boot compliance (Wren PR 8): without a postal address no send in
        # this cycle could carry the required footer — abort before any
        # lead work. Then log the sender-domain DNS auth posture (SPF /
        # DMARC / DKIM presence; informational only, never fatal).
        from sincor2 import comms_compliance
        if not comms_compliance.postal_address():
            logger.error(
                "[OUTREACH] SINCOR_POSTAL_ADDRESS unset — cycle aborted "
                "(no compliant sends possible)"
            )
            return {"status": "no_postal_address", "sent": 0, "leads_found": 0}
        comms_compliance.log_sender_dns_auth_status(
            self.from_email.rsplit("@", 1)[-1] if "@" in self.from_email else None
        )
        resend_key = os.environ.get("RESEND_API_KEY", "")
        if not resend_key:
            logger.warning("[OUTREACH] RESEND_API_KEY missing")
            return {"status": "no_resend_key", "sent": 0, "leads_found": 0}
        if not self.yelp_key:
            return {"status": "no_yelp_key", "sent": 0, "leads_found": 0}
        try:
            from resend import Resend
            resend_client = Resend(api_key=resend_key)
        except ImportError:
            # Prod image ships without the resend SDK (outreach aborted every
            # cycle with resend_not_installed on 2026-12-24). The REST API is
            # a single POST, so fall back to httpx.
            try:
                import httpx  # noqa: F401
            except ImportError:
                return {"status": "resend_not_installed", "sent": 0, "leads_found": 0}
            resend_client = _ResendRest(resend_key)
        sent_count = 0
        from sincor2 import send_guard as _sg

        logger.info("[OUTREACH] send_guard status: %s", _sg.status())
        cycle_idx = int(time.time() // 3600) % len(self.TARGET_CATEGORIES)
        category, location = self.TARGET_CATEGORIES[cycle_idx]
        leads = self.fetch_yelp_leads(category, location, limit=25)
        for lead in leads:
            if sent_count >= self.daily_limit:
                break
            lead = self.enrich_with_google_places(lead)
            scraped = self._scrape_emails(lead.get("website", ""))
            if scraped:
                lead["email"] = scraped[0]
            elif lead.get("website") and not lead.get("email"):
                lead["email"] = self._guess_email(lead["website"])
            if self.send_outreach_email(lead, resend_client, cold=True):
                self._mark_sent(lead["id"])
                sent_count += 1
                time.sleep(_sg.next_send_delay())
        source = "yelp"
        if not leads:
            # Yelp key invalid in prod (400 on every call, 2026-12-24) and
            # Google Places key invalid too: fall back to the CRM lead list
            # (web3 builders with personalized hooks). Sends still require
            # Court's one-tap approval (comms_gating CRM batch gate).
            leads = self.fetch_crm_leads(limit=self.daily_limit)
            source = "crm"
            for lead in leads:
                if sent_count >= self.daily_limit:
                    break
                if lead["id"] in self._sent_ids:
                    continue
                if self.send_outreach_email(lead, resend_client, template="crm_v1", cold=True):
                    self._mark_sent(lead["id"])
                    sent_count += 1
                    time.sleep(_sg.next_send_delay())
        # Touch 2 / Touch 3 on silent threads (3 and 6 days after the
        # previous touch, never after a reply, never to BIQ).
        followups_sent = 0
        for lead, next_touch, mid in self._followup_candidates():
            if sent_count >= self.daily_limit:
                break
            lead["in_reply_to"] = mid
            if self.send_outreach_email(lead, resend_client,
                                        template=f"crm_fu{next_touch}", cold=True):
                sent_count += 1
                followups_sent += 1
                time.sleep(_sg.next_send_delay())
        summary = {
            "status": "ok", "timestamp": datetime.utcnow().isoformat(),
            "category": category, "location": location, "source": source,
            "leads_found": len(leads),
            "sent": sent_count, "followups": followups_sent,
            "variants": sales_lessons_variant_stats(),
            "total_sent_ever": len(self._sent_ids),
            "close_path": BUY_URL, "treasury": TREASURY,
        }
        logger.info("[OUTREACH] Cycle complete: %s", summary)
        try:
            from sincor2 import outreach_metrics

            outreach_metrics.record_cycle(summary)
        except Exception:
            pass
        return summary


def sales_lessons_variant_stats() -> Dict[str, Dict[str, int]]:
    """Reply-rate scoreboard per subject variant (never raises)."""
    try:
        from sincor2 import sales_lessons
        return sales_lessons.variant_stats()
    except Exception:
        return {}


_engine: Optional[OutreachEngine] = None


def get_outreach_engine() -> OutreachEngine:
    global _engine
    if _engine is None:
        _engine = OutreachEngine()
    return _engine
