"""Post-sale chain for current offers (PayPal NCP / subscription plans).

Before this module, a completed PayPal payment for a current offer
produced one anonymous orders row ('PayPal IPN Purchase'), no buyer
email, no delivery, and no CRM anchor (see
~/workspace/org/POST-SALE-AUDIT-2026-12-11.md). This module is the
missing wiring, and it all runs AFTER payment completes:

  * resolve_paypal_product() identifies what was actually bought from
    the verified IPN fields (plan id / payment-link code / item name /
    amount), against the curated offer table below.
  * build_purchase_email() renders the one plain-words email the buyer
    receives on fulfillment: what they bought, what happens next, and
    the single next step if there is one. Copy passes the humanizer
    gate (tests pin that).
  * append_payments_inbox() records the payment in
    ~/workspace/crm/payments-inbox.jsonl in the shape the
    payment-alert-watch and crm_purchase.py already consume, carrying
    the delivered_at the fulfillment step recorded so the CRM post-sale
    cadence (crm_sync.derive_postsale) anchors without an operator.

Nothing here touches the buy path: no checkout, link, or price logic.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime

logger = logging.getLogger('sincor2.postsale')

SITE_BASE = 'https://getsincor.com'

# ---------------------------------------------------------------------------
# The current-offer table.
#
# kind: 'service' (human-delivered engagement), 'subscription' (ANTIVENOM
# monthly plans), 'digital' (token-gated download from the storefront).
# tier: the string written to payments-inbox.jsonl (crm_purchase accepts
# the VENOM tiers natively; the rest ride the postsale tier extension).
# identifiers: every PayPal-side string that can name this offer in an
# IPN — NCP payment-link codes, subscription plan ids, and the item
# names PayPal puts on the link/plan (matched normalized).
# ---------------------------------------------------------------------------

OFFERS = [
    {
        'key': 'venom-pilot',
        'product_name': 'VENOM Pilot',
        'tier': 'Pilot',
        'product_line': 'VENOM',
        'kind': 'service',
        'price_usd': 3500.0,
        'ncp_codes': {'KDEQPUQKQH46W'},
        'plan_ids': set(),
        'item_names': {'venom pilot', 'pilot', 'start with the pilot',
                       'venom security review pilot'},
        'detail': (
            'The Pilot runs deep across the scope we fix in writing, '
            'money paths first. You receive the complete technical '
            'manual, with a working proof for every finding. Your '
            '$3,500 is credited in full toward the Flagship BITE when '
            'you proceed within 30 days of Pilot delivery.'),
        'next_step': (
            'Reply to this email with the system you want reviewed and '
            'the repo link or code access details. I confirm the '
            'written scope and your start date in my reply. That is '
            'all I need to start.'),
    },
    {
        'key': 'venom-flagship',
        'product_name': 'Flagship BITE',
        'tier': 'Flagship',
        'product_line': 'VENOM',
        'kind': 'service',
        'price_usd': 9500.0,
        'ncp_codes': {'MABLHBCRCRWWS', '4T9E7678ZMKUC'},
        'plan_ids': set(),
        'item_names': {'flagship bite', 'buy flagship bite', 'flagship',
                       'venom security review flagship'},
        'detail': (
            'The Flagship runs across your full surface, and the fix is '
            'included, retested until each proof is dead. The 5 day '
            'clock starts once the scope is fixed in writing. Twelve '
            'months of post-fix coverage follow, and the coverage clock '
            'starts with our written retest confirmation, which I send '
            'you personally.'),
        'next_step': (
            'Reply to this email with the systems in scope and the '
            'repo links or code access details. I confirm the written '
            'scope and your start date in my reply. That is all I '
            'need to start.'),
    },
    {
        'key': 'indie-bite',
        'product_name': 'Indie BITE',
        'tier': 'Indie BITE',
        'product_line': 'VENOM',
        'kind': 'service',
        'price_usd': 500.0,
        'ncp_codes': {'R9PDKK8FJJ65W'},
        'plan_ids': set(),
        'item_names': {'indie bite', 'buy indie bite'},
        'detail': (
            'Your review runs across the scope we fix in writing, and '
            'you receive the complete technical manual, with a working '
            'proof for every finding.'),
        'next_step': (
            'Reply to this email with the system you want reviewed and '
            'the repo link or code access details. I confirm the '
            'written scope and your start date in my reply. That is '
            'all I need to start.'),
    },
    {
        'key': 'antivenom-sentinel',
        'product_name': 'ANTIVENOM Sentinel',
        'tier': 'ANTIVENOM Sentinel',
        'product_line': 'ANTIVENOM',
        'kind': 'subscription',
        'price_usd': 497.0,
        'ncp_codes': set(),
        'plan_ids': {'P-03U19506VV3585142NMAW3HA'},
        'item_names': {'antivenom sentinel', 'sentinel',
                       'subscribe sentinel', 'subscribe — sentinel'},
        'detail': (
            'Your ANTIVENOM Sentinel subscription is active as of '
            'today. The roving protection starts with a short intake, '
            'so we cover the right systems from day one. Billing '
            'renews monthly through PayPal, and you can cancel in '
            'PayPal at any time.'),
        'next_step': (
            'Reply to this email with the systems and agents this '
            'subscription covers. I take it from there.'),
    },
    {
        'key': 'antivenom-warden',
        'product_name': 'ANTIVENOM Warden',
        'tier': 'ANTIVENOM Warden',
        'product_line': 'ANTIVENOM',
        'kind': 'subscription',
        'price_usd': 1497.0,
        'ncp_codes': set(),
        'plan_ids': {'P-9HC01350EL644452DNMAW36A'},
        'item_names': {'antivenom warden', 'warden',
                       'subscribe warden', 'subscribe — warden'},
        'detail': (
            'Your ANTIVENOM Warden subscription is active as of today. '
            'The roving protection starts with a short intake, so we '
            'cover the right systems from day one. Billing renews '
            'monthly through PayPal, and you can cancel in PayPal at '
            'any time.'),
        'next_step': (
            'Reply to this email with the systems and agents this '
            'subscription covers. I take it from there.'),
    },
    {
        'key': 'antivenom-apex',
        'product_name': 'ANTIVENOM Apex',
        'tier': 'ANTIVENOM Apex',
        'product_line': 'ANTIVENOM',
        'kind': 'subscription',
        'price_usd': 2997.0,
        'ncp_codes': set(),
        'plan_ids': {'P-4EG74993N9052081ENMAW4RQ'},
        'item_names': {'antivenom apex', 'apex',
                       'subscribe apex', 'subscribe — apex'},
        'detail': (
            'Your ANTIVENOM Apex subscription is active as of today. '
            'The roving protection starts with a short intake, so we '
            'cover the right systems from day one. Billing renews '
            'monthly through PayPal, and you can cancel in PayPal at '
            'any time.'),
        'next_step': (
            'Reply to this email with the systems and agents this '
            'subscription covers. I take it from there.'),
    },
    {
        'key': 'shield',
        'product_name': 'Shield',
        'tier': 'Shield',
        'product_line': 'VENOM',
        'kind': 'service',
        'price_usd': 19500.0,
        'ncp_codes': {'BML4YVGHRTSRC'},
        'plan_ids': set(),
        'item_names': {'shield', 'sincor shield'},
        'detail': (
            'Shield work starts with a scope call, and the scope is '
            'fixed in writing before anything runs. You receive the '
            'complete technical manual, with a working proof for every '
            'finding.'),
        'next_step': (
            'Reply to this email with the system in scope and a good '
            'time for the scope call. That is all I need to start.'),
    },
    {
        'key': 'governance-suite',
        'product_name': 'AI Governance Template Suite',
        'tier': 'Governance Suite',
        'product_line': 'STORE',
        'kind': 'digital',
        'price_usd': 79.0,
        'store_slug': 'ai-governance-template-suite',
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'ai governance template suite',
                       'governance suite'},
        'detail': (
            'The suite holds 11 working documents: the guardrail '
            'policy, the tool register, the risk assessments, and the '
            'forms your team files when something goes wrong. Replace '
            'the placeholders, set your review dates, and have your '
            'accountable executive sign the policy.'),
        'next_step': 'Download your copy now, while the link is fresh.',
    },
    {
        'key': 'compliance-roadmap',
        'product_name': 'Compliance Roadmap',
        'tier': 'Compliance Roadmap',
        'product_line': 'STORE',
        'kind': 'digital',
        'price_usd': 49.0,
        'store_slug': 'compliance-roadmap',
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'compliance roadmap',
                       'small company compliance roadmap'},
        'detail': (
            'The roadmap sequences the trust artifacts enterprise '
            'buyers ask for, cheapest and fastest first, in four '
            'layers. It closes with a 90 day starter plan: what to '
            'file, submit, and schedule in each stretch.'),
        'next_step': 'Download your copy now, while the link is fresh.',
    },
    {
        'key': 'growth-forecast',
        'product_name': 'Growth Forecast Template',
        'tier': 'Growth Forecast',
        'product_line': 'STORE',
        'kind': 'digital',
        'price_usd': 27.0,
        'store_slug': 'growth-forecast-template',
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'growth forecast template', 'growth forecast',
                       '90 day growth forecast template'},
        'detail': (
            'The workbook holds five models and one board ready '
            'summary. Enter your last 12 months of numbers and the '
            '90 day forecast builds in about an hour.'),
        'next_step': 'Download your copy now, while the link is fresh.',
    },
    {
        'key': 'aud-01',
        'product_name': 'AUD-01 Forensic Audit',
        'tier': 'AUD-01',
        'product_line': 'SKU',
        'kind': 'service',
        'price_usd': 499.0,
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'aud-01', 'aud 01', 'forensic audit'},
        'detail': (
            'AUD-01 is a written findings report, produced by a human '
            'reviewer running the forensic toolkit over your records. '
            'Every finding lands in writing, with the evidence behind '
            'it.'),
        'next_step': (
            'Reply to this email with the system or records the audit '
            'covers. I confirm the start date in my reply.'),
    },
    {
        'key': 'obs-02',
        'product_name': 'OBS-02 Audit Trail',
        'tier': 'OBS-02',
        'product_line': 'SKU',
        'kind': 'subscription',
        'price_usd': 199.0,
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'obs-02', 'obs 02', 'audit trail'},
        'detail': (
            'OBS-02 meters an append-only audit trail for one '
            'deployment: every entry hash linked, every entry signed. '
            'Onboarding is per deployment, and it starts with the '
            'details in your reply.'),
        'next_step': (
            'Reply to this email with the deployment to onboard: the '
            'service name and where it runs. I take it from there.'),
    },
    {
        'key': 'aud-02',
        'product_name': 'AUD-02 Monthly Review',
        'tier': 'AUD-02',
        'product_line': 'SKU',
        'kind': 'subscription',
        'price_usd': 999.0,
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'aud-02', 'aud 02', 'monthly review'},
        'detail': (
            'AUD-02 is a monthly human review of your agent payment '
            'surface, with findings in writing each month. The setup '
            'comes first, and it starts with the scope in your reply.'),
        'next_step': (
            'Reply to this email with the system the first monthly '
            'review covers. I confirm the start date in my reply.'),
    },
    {
        'key': 'aud-02-setup',
        'product_name': 'AUD-02 Setup',
        'tier': 'AUD-02 Setup',
        'product_line': 'SKU',
        'kind': 'service',
        'price_usd': 2500.0,
        'ncp_codes': set(),
        'plan_ids': set(),
        'item_names': {'aud-02 setup', 'aud 02 setup'},
        'detail': (
            'The setup engagement scopes your agent payment surface '
            'and stands up the monthly review. The scope is fixed in '
            'writing before work begins.'),
        'next_step': (
            'Reply to this email with the system in scope and a good '
            'time for a short scope call. That is all I need to '
            'start.'),
    },
    {
        'key': 'p51-engagement',
        'product_name': 'Industry Vertical Swarms Engagement',
        'tier': 'P51 Engagement',
        'product_line': 'VENOM',
        'kind': 'service',
        'price_usd': 50000.0,
        'ncp_codes': {'LEKXZUHRTEP5N'},
        'plan_ids': set(),
        'item_names': {'industry vertical swarms',
                       'vertical swarms engagement'},
        'detail': (
            'The engagement starts with a scoping session, and the '
            'first deployment is scoped with you in writing before '
            'anything is built.'),
        'next_step': (
            'Reply to this email with the vertical you want covered '
            'and a good time for the scoping session.'),
    },
    {
        'key': 'p51-platform',
        'product_name': 'Industry Vertical Swarms Platform',
        'tier': 'P51 Platform',
        'product_line': 'VENOM',
        'kind': 'subscription',
        'price_usd': 3000.0,
        'ncp_codes': set(),
        'plan_ids': {'P-2LT35607E84981926NL6UR3A'},
        'item_names': {'industry vertical swarms platform',
                       'vertical swarms platform'},
        'detail': (
            'Your platform subscription is active as of today. '
            'Onboarding starts with the deployment details in your '
            'reply.'),
        'next_step': (
            'Reply to this email with the first deployment to stand '
            'up. I take it from there.'),
    },
    {
        'key': 'p36-engagement',
        'product_name': 'Best-Execution DEX Aggregator Engagement',
        'tier': 'P36 Engagement',
        'product_line': 'VENOM',
        'kind': 'service',
        'price_usd': 74350.0,
        'ncp_codes': {'ZV85AP5FXCWP6'},
        'plan_ids': set(),
        'item_names': {'best-execution dex aggregator',
                       'dex aggregator engagement'},
        'detail': (
            'The engagement starts with a scoping session, and the '
            'scope is fixed in writing before work begins.'),
        'next_step': (
            'Reply to this email with a good time for the scoping '
            'session. That is all I need to start.'),
    },
]

OFFERS_BY_KEY = {o['key']: o for o in OFFERS}


def _norm_name(value: str) -> str:
    text = (value or '').lower()
    text = text.replace('—', ' ').replace('–', ' ')
    text = re.sub(r'[^a-z0-9 ]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def _amount(ipn_data: dict) -> float:
    try:
        return float(ipn_data.get('mc_gross') or 0)
    except (TypeError, ValueError):
        return 0.0


def resolve_paypal_product(ipn_data: dict):
    """Identify the offer a verified IPN payment bought.

    Match order, strongest evidence first:
      1. subscription plan id (item_number / recurring_payment_id
         prefix / plan fields PayPal echoes on subscr_payment IPNs);
      2. NCP payment-link code appearing in item_number, item_id, or
         the custom field;
      3. normalized item_name against the offer aliases;
      4. amount, only where the amount is unique across the table
         (with txn_type used to confirm subscription matches).

    Returns (offer, evidence) or (None, '') when nothing identifies
    the purchase. An unidentified payment is still recorded by the
    caller; it is never guessed into a fulfillment.
    """
    plan_fields = ' '.join(str(ipn_data.get(k) or '') for k in (
        'item_number', 'item_id', 'recurring_payment_id', 'subscr_id',
        'custom', 'invoice'))
    for offer in OFFERS:
        for plan_id in offer['plan_ids']:
            if plan_id and plan_id in plan_fields:
                return offer, f'plan_id:{plan_id}'
    code_fields = ' '.join(str(ipn_data.get(k) or '') for k in (
        'item_number', 'item_id', 'custom', 'invoice'))
    for offer in OFFERS:
        for code in offer['ncp_codes']:
            if code and code in code_fields:
                return offer, f'ncp_code:{code}'

    item_name = _norm_name(ipn_data.get('item_name') or
                           ipn_data.get('item_name1') or '')
    if item_name:
        for offer in OFFERS:
            aliases = {_norm_name(offer['product_name'])}
            aliases |= {_norm_name(a) for a in offer['item_names']}
            if item_name in aliases:
                return offer, f'item_name:{item_name}'

    amount = _amount(ipn_data)
    if amount > 0:
        matches = [o for o in OFFERS
                   if abs(o['price_usd'] - amount) < 0.01]
        if len(matches) == 1:
            offer = matches[0]
            if offer['kind'] == 'subscription':
                txn_type = (ipn_data.get('txn_type') or '')
                if txn_type.startswith('subscr') or ipn_data.get(
                        'recurring_payment_id') or ipn_data.get(
                        'subscr_id'):
                    return offer, f'amount:{amount}'
                # A one-off payment at a subscription price with no
                # subscription evidence stays unidentified rather
                # than guessed.
                return None, ''
            return offer, f'amount:{amount}'
    return None, ''


# ---------------------------------------------------------------------------
# payments-inbox.jsonl — the capture line the alert watch + CRM consume.
# ---------------------------------------------------------------------------

def payments_inbox_path() -> str:
    override = os.environ.get('SINCOR_PAYMENTS_INBOX_PATH')
    if override:
        return override
    return os.path.expanduser('~/workspace/crm/payments-inbox.jsonl')


def append_payments_inbox(entry: dict) -> bool:
    """Append one purchase line. Never raises: a failed append is
    logged and reported False so the caller can flag the order."""
    path = payments_inbox_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + '\n')
        return True
    except Exception as exc:  # noqa: BLE001 - capture must not break IPN
        logger.error('[POSTSALE] payments-inbox append failed: %s', exc)
        return False


# ---------------------------------------------------------------------------
# The buyer email. One email per purchase: what they bought, what
# happens next, the single next step. Plain words, founder voice.
# Copy in this module passes ~/workspace/humanizer/humanizer_gate.py.
# ---------------------------------------------------------------------------

def inbox_contains(event_id) -> bool:
    """True if a line with this event_id is already in the payments
    inbox. The resume path consults it so an append whose metadata
    stamp was lost is not duplicated on the next redelivery (the CRM
    capture dedupes by event_id regardless; this protects the alert
    watch from a double fire)."""
    if not event_id:
        return False
    try:
        with open(payments_inbox_path(), encoding='utf-8') as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    if json.loads(line).get('event_id') == event_id:
                        return True
                except ValueError:
                    continue
    except OSError:
        return False
    return False


def cancellations_path() -> str:
    """Path of the subscription-cancellations file the CRM sender
    reads (env override SINCOR_CANCELLATIONS_PATH; default beside the
    payments inbox in the CRM dir)."""
    override = os.environ.get('SINCOR_CANCELLATIONS_PATH')
    if override:
        return override
    return os.path.join(os.path.dirname(payments_inbox_path()),
                        'subscription-cancellations.jsonl')


def append_subscription_cancellation(entry: dict) -> bool:
    """Append one cancellation line {ts, payer_email, tier, subscr_id,
    event}. Best effort like the inbox append: True/False, never
    raises. The CRM care sender reads this file and stops renewal
    prompts for the cancelled subscription.

    Idempotent per (subscr_id, event) (Loop round-3 N8): PayPal
    redelivers cancel IPNs, and the file must stay truthful — one
    line per cancellation event, however many times it arrives."""
    try:
        path = cancellations_path()
        if os.path.exists(path):
            with open(path, encoding='utf-8') as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        prior = json.loads(line)
                    except ValueError:
                        continue
                    if (prior.get('subscr_id') == entry.get('subscr_id')
                            and prior.get('event')
                            == entry.get('event')):
                        return True
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(entry) + '\n')
        return True
    except OSError:
        return False


def build_purchase_email(offer: dict, first_name: str, order_id: str,
                         delivery_url: str = '') -> tuple[str, str]:
    """Return (subject, text_body) for the fulfillment email."""
    name = (first_name or '').strip() or 'there'
    product = offer['product_name']
    if offer['kind'] == 'digital':
        subject = f'Your {product} is ready .. download inside'
        lines = [
            f'Hi {name},',
            '',
            f'Thank you for buying the {product}. Your payment is '
            'confirmed, and your copy is ready.',
            '',
            offer['detail'],
            '',
            'Your download link:',
            delivery_url,
            '',
            'The link works for 72 hours and downloads the complete '
            'file. If anything blocks the download, reply to this '
            'email and I will sort it the same day.',
            '',
            offer['next_step'],
            '',
            'Court Jansma',
            'Founder, SINCOR Business Solutions',
            'court@getsincor.com',
            f'Order: {order_id}',
        ]
    elif offer['kind'] == 'subscription':
        subject = f'Your {product} is active .. what happens next'
        lines = [
            f'Hi {name},',
            '',
            f'Thank you for subscribing. Your payment is confirmed.',
            '',
            offer['detail'],
            '',
            'Your one next step:',
            offer['next_step'],
            '',
            'Court Jansma',
            'Founder, SINCOR Business Solutions',
            'court@getsincor.com',
            f'Order: {order_id}',
        ]
    else:
        subject = f'Your {product} is booked in .. what happens next'
        lines = [
            f'Hi {name},',
            '',
            f'Thank you for buying the {product}. Your payment is '
            'confirmed, and your engagement is in our queue.',
            '',
            offer['detail'],
            '',
            'You will hear from me within one business day to fix the '
            'scope in writing.',
            '',
            'Your one next step:',
            offer['next_step'],
            '',
            'Court Jansma',
            'Founder, SINCOR Business Solutions',
            'court@getsincor.com',
            f'Order: {order_id}',
        ]
    return subject, '\n'.join(lines)


def first_name_from(ipn_data: dict, payer_email: str) -> str:
    first = (ipn_data.get('first_name') or '').strip()
    if first:
        return first
    if payer_email and '@' in payer_email:
        return payer_email.split('@')[0].split('.')[0].title()
    return ''
