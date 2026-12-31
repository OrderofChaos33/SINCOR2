"""
SINCOR2 MVP - Minimal Flask Application
Platform billing: SINC (subscriptions) + AXM (one-off intel). Legacy Stripe/PayPal gated off by default.
"""

import os
import re
import json
import time
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
# NOTE: Path, urllib_error, urllib_request, send_file, jwt_required and
# get_jwt_identity are unused in this module but are re-exported to the mvp
# blueprints, which bind mvp_app globals via _bind_mvp(). Do not remove.
from pathlib import Path  # noqa: F401
from urllib import error as urllib_error  # noqa: F401
from urllib import request as urllib_request  # noqa: F401

from flask import Flask, render_template, request, jsonify, g, make_response, send_file, redirect, session, url_for  # noqa: F401
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity  # noqa: F401
from werkzeug.middleware.proxy_fix import ProxyFix
try:
    from authlib.integrations.flask_client import OAuth
    OAUTH_AVAILABLE = True
except ImportError:
    OAUTH_AVAILABLE = False
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv

from sincor2.data_paths import data_dir, migrate_legacy_orders_db
from sincor2.pdf_loader import get_pdf_generator
from sincor2.email_sender import get_email_sender
from sincor2.shadow_monitor.runtime import build_shadow_runtime
# Runtime secret resolver (from #223): no committed fallbacks, fail closed in production.
from sincor2.runtime_secrets import resolve_flask_secret, resolve_jwt_secret
from sincor2.cookie_security import is_production_https, secure_cookie_kwargs

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger('sincor2')


def _fiat_payments_unavailable() -> bool:
    return False


def _env_first(*keys: str, default: str = '') -> str:
    for key in keys:
        val = (os.environ.get(key) or '').strip()
        if val:
            return val
    return default


load_dotenv()

project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
template_dir = os.path.join(project_root, 'templates')
static_dir = os.path.join(project_root, 'static')
app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)

# Agent-facing effects are proposal-only in this process. This registry does
# not convert legacy customer-facing billing/outreach routes; those callsites
# must be migrated separately before claiming app-wide side-effect isolation.
app.extensions['sincor_shadow_runtime'] = build_shadow_runtime()

if os.environ.get('RAILWAY_ENVIRONMENT') or os.environ.get('TRUST_PROXY', '').lower() in ('1', 'true', 'yes'):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config['PREFERRED_URL_SCHEME'] = 'https'


@app.context_processor
def inject_payment_links():
    """PayPal-first payment links for every public offer.

    When PayPal is configured the primary CTA goes through the B2B
    checkout gate; otherwise it falls back to the x402 wallet page. The
    templates render the other rail as the secondary link.
    """
    from sincor2 import paypal_checkout

    enabled = paypal_checkout.is_configured()

    def pay_url(resource_id: str) -> str:
        prefix = "/checkout" if enabled else "/rail/pay"
        return f"{prefix}/{resource_id}"

    return {"paypal_enabled": enabled, "pay_url": pay_url}


@app.context_processor
def inject_social_links():
    from sincor2.social_links import SOCIAL_LINKS
    return {'social_links': SOCIAL_LINKS}


@app.context_processor
def inject_onchain_addresses():
    from sincor2.onchain.constants import AXIOM_TOKEN, SINC_TOKEN, TREASURY
    return {
        'sinc_token': SINC_TOKEN,
        'axiom_token': AXIOM_TOKEN,
        'treasury_address': TREASURY,
    }


@app.context_processor
def inject_build_stamp():
    # Observability build #5: templates (shared footer) can render the
    # deployed commit's short SHA. build_info() never raises and degrades
    # to "unknown" off-Railway; the footer hides the stamp in that case.
    from sincor2.build_info import build_info

    info = build_info()
    return {
        'build_sha': info['sha'],
        'build_sha_short': info['short'],
        'build_time': info['time'],
    }


@app.context_processor
def inject_auth_state():
    return {
        'is_admin': bool(session.get('is_admin')),
        'admin_username': session.get('admin_username') or '',
        'is_customer': bool(session.get('user_email')) and not session.get('is_admin'),
        'username': session.get('username') or session.get('admin_username') or '',
    }


@app.context_processor
def inject_payment_rails():
    # The buy page shows the PayPal option only when both REST credentials
    # are present, so a dead button never reaches a buyer.
    try:
        from sincor2.paypal_checkout import is_configured

        enabled = is_configured()
    except Exception:
        enabled = False
    try:
        from sincor2.billing_tax import checkout_note as sales_tax_note

        tax_note = sales_tax_note()
    except Exception:
        tax_note = ''
    return {
        'paypal_enabled': enabled,
        'pay_rails': 'PayPal or USDC on Base' if enabled else 'USDC on Base',
        'sales_tax_note': tax_note,
    }


app.config['JWT_SECRET_KEY'] = resolve_jwt_secret()
app.config['JWT_ACCESS_TOKEN_EXPIRES'] = timedelta(hours=8)
app.config['MAX_CONTENT_LENGTH'] = 1 * 1024 * 1024
app.config['SECRET_KEY'] = resolve_flask_secret()

app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# C3 (P2 audit): Secure follows the effective production-HTTPS posture, not a
# single provider's environment label.
app.config['SESSION_COOKIE_SECURE'] = is_production_https()
logger.info('[COOKIE] SESSION_COOKIE_SECURE=%s (production_https=%s)',
            app.config['SESSION_COOKIE_SECURE'], is_production_https())
jwt = JWTManager(app)

try:
    from sincor2.a2a_bootstrap import register_a2a
    if register_a2a(app):
        logger.info('[A2A] discovery surfaces registered')
    else:
        logger.error('[A2A] registration failed')
except Exception as _a2a_exc:
    logger.error('[A2A] bootstrap error: %s', _a2a_exc)

try:
    from sincor2.a2a_inbound import register as register_a2a_inbound
    register_a2a_inbound(app)
    logger.info('[A2A] Inbound registered')
except Exception as _a2a_in_exc:
    logger.warning('[A2A] Inbound not registered: %s', _a2a_in_exc)

try:
    from sincor2.task_queue import register_flask_routes as _register_queue_routes
    _register_queue_routes(app)
except Exception as _q_exc:
    logger.warning('[QUEUE] poll routes not registered: %s', _q_exc)

# Liveness disclosure (observability build #7): the cohort disclosure at
# /.well-known/liveness-agents.json was previously attached only in the
# legacy sincor2.app module, so the production app 404'd it. Attach it
# here, on the app production actually runs, exactly as legacy did.
try:
    from sincor2.liveness import attach_liveness
    attach_liveness(app)
    logger.info('[LIVENESS] disclosure route registered')
except Exception as _liveness_exc:
    logger.warning('[LIVENESS] disclosure not registered: %s', _liveness_exc)

# OFAC freshness badge (observability build #6): provenance-only readout
# of the active sanctions snapshot at /api/compliance/ofac-status.
try:
    from sincor2.ofac_status import attach_ofac_status
    attach_ofac_status(app)
    logger.info('[OFAC] freshness badge route registered')
except Exception as _ofac_exc:
    logger.warning('[OFAC] freshness badge not registered: %s', _ofac_exc)

# x402 trust-data API: free discovery at /api/x402 plus the standard
# facilitator-settled paid sanctions-screen / KYA trust-score calls.
# Mount outcome is tracked in X402_TRUST_MOUNT_STATUS and surfaced on
# /health (see _expose_rail_mount_status below), like the rail mounts:
# this mount used to fail with only a warning log, so a build where
# the attach raised (or a deployed build predating a route) served
# silent 404s for the whole surface — the Dec 8 production probe
# found POST /api/x402/authorize/verify answering 404 while the
# discovery document listed it. After a successful attach the
# registered rules are verified, so a partial registration is an
# error in the boot log AND visible in the health payload, never a
# silent 404.
X402_TRUST_MOUNT_STATUS = {
    'mounted': False,
    'authorize_verify': False,
}
try:
    from sincor2.x402_trust_api import attach_x402_trust_api
    attach_x402_trust_api(app)
    _x402_rules = {
        (rule.rule, method)
        for rule in app.url_map.iter_rules()
        for method in (rule.methods or set())
    }
    X402_TRUST_MOUNT_STATUS['authorize_verify'] = (
        ('/api/x402/authorize/verify', 'POST') in _x402_rules)
    X402_TRUST_MOUNT_STATUS['mounted'] = (
        ('/api/x402', 'GET') in _x402_rules
        and X402_TRUST_MOUNT_STATUS['authorize_verify'])
    if X402_TRUST_MOUNT_STATUS['mounted']:
        logger.info('[X402] trust-data API routes registered')
    else:
        logger.error(
            '[X402] trust-data API attach returned but expected '
            'routes are missing from the URL map: %s',
            X402_TRUST_MOUNT_STATUS)
except Exception as _x402_trust_exc:
    logger.error(
        '[X402] trust-data API not registered: %s', _x402_trust_exc)

# C2 (P2 audit): boot-time queue readiness gate. A configured-but-unreachable
# broker or a celery backend without shared job storage fails boot fast with
# a clear error instead of booting a half-working queue. Degraded (no-broker)
# mode is allowed but loudly logged — never silent.
try:
    from sincor2.task_queue import verify_queue_readiness
    _queue_report = verify_queue_readiness()
    if _queue_report.get("degraded"):
        logger.warning('[QUEUE] DEGRADED mode at boot: %s',
                       _queue_report.get("degraded_reason"))
    else:
        logger.info('[QUEUE] ready: backend=%s job_store=%s',
                    _queue_report.get("backend"), _queue_report.get("job_store"))
except Exception as _qgate_exc:
    logger.error('[QUEUE] readiness gate failed — refusing to boot: %s', _qgate_exc)
    raise

oauth = None
OAUTH_REDIRECT_BASE = _env_first('OAUTH_REDIRECT_BASE_URL', 'PUBLIC_BASE_URL', 'SITE_URL', default='').rstrip('/')
OAUTH_ERROR_MESSAGES = {
    'oauth_unavailable': 'Social login is temporarily unavailable. Please use email signup.',
    'oauth_failed': 'Social login failed. Please try again or use email signup.',
    'no_email': 'We could not get your email from that provider. Try another method.',
    'email_unverified': 'That provider account has an unverified email. Verify it with the provider, then try again.',
}


def _oauth_redirect_uri(endpoint: str) -> str:
    if OAUTH_REDIRECT_BASE:
        return f'{OAUTH_REDIRECT_BASE}{url_for(endpoint)}'
    return url_for(endpoint, _external=True)


def _oauth_provider_ready(name: str) -> bool:
    return bool(oauth and hasattr(oauth, name))


def _auth_cookie_response(email: str, redirect_url: str = '/dashboard'):
    session['user_email'] = email
    if not session.get('username'):
        session['username'] = (email or '').split('@')[0]
    access_token = create_access_token(identity=email)
    sep = '&' if '?' in redirect_url else '?'
    if 'email=' not in redirect_url:
        redirect_url = f'{redirect_url}{sep}email={email}'
    resp = make_response(redirect(redirect_url))
    resp.set_cookie(
        'access_token', access_token, max_age=28800,
        **secure_cookie_kwargs(),
    )
    return resp


def _session_email() -> str:
    email = (session.get('user_email') or '').strip()
    if email:
        return email
    token = request.cookies.get('access_token', '')
    if token:
        try:
            from flask_jwt_extended import decode_token
            email = (decode_token(token).get('sub') or '').strip()
            if email:
                return email
        except Exception:
            pass
    return (request.args.get('email') or '').strip()


def _customer_exists(email: str) -> bool:
    if not email:
        return False
    db = get_db()
    if db.execute('SELECT 1 FROM customer_profiles WHERE email=?', (email,)).fetchone():
        return True
    if db.execute('SELECT 1 FROM orders WHERE customer_email=? LIMIT 1', (email,)).fetchone():
        return True
    try:
        if db.execute('SELECT 1 FROM platform_subscriptions WHERE email=? LIMIT 1', (email,)).fetchone():
            return True
    except Exception:
        pass
    return False


def _identity_candidates(identifier: str) -> list:
    ident = (identifier or '').strip().lower()
    if not ident:
        return []
    out = [ident]
    if '@' in ident:
        local = ident.split('@', 1)[0].strip()
        if local and local not in out:
            out.append(local)
    return out


def _slug_username(raw: str) -> str:
    slug = re.sub(r'[^a-z0-9_]+', '', (raw or '').lower())
    return (slug or 'user')[:24]


def _is_admin_identity(identifier: str) -> bool:
    # Exact full-identity match ONLY. The local-part expansion in
    # _identity_candidates made 'admin@attacker.example' an admin on
    # /api/orders/<email> and /api/cancel-subscription (outside review
    # 2026-12-10, P1). Local-part expansion stays only in
    # _admin_credentials_match, where the password is also checked.
    expected = (os.environ.get('ADMIN_USERNAME') or '').strip().lower()
    if not expected:
        return False
    if not isinstance(identifier, str):
        return False
    # Unbound str methods: a str subclass can override strip()/lower()
    # to lie about its value (re-check 2026-12-12 Seat 2); the gate must
    # compare the identifier's actual content, never dispatched methods.
    return str.lower(str.strip(identifier)) == expected


def _username_taken(db, username: str, except_email: str = '') -> bool:
    if not username:
        return True
    if _is_admin_identity(username):
        return True
    row = db.execute(
        'SELECT email FROM customer_profiles WHERE lower(username)=? LIMIT 1',
        (username.lower(),),
    ).fetchone()
    if not row:
        return False
    email = row['email'] if isinstance(row, sqlite3.Row) else row[0]
    if except_email and (email or '').lower() == except_email.lower():
        return False
    return True


def _allocate_username(db, seed: str, email: str) -> str:
    base = _slug_username(seed or (email or '').split('@')[0])
    if len(base) < 3:
        base = (base + 'user')[:8]
    candidate = base
    n = 1
    while _username_taken(db, candidate, except_email=email):
        n += 1
        suffix = str(n)
        candidate = f'{base[:24 - len(suffix)]}{suffix}'
        if n > 9999:
            candidate = 'user' + uuid.uuid4().hex[:8]
            break
    return candidate


def _ensure_customer_username_schema(db) -> None:
    cols = {row[1] for row in db.execute('PRAGMA table_info(customer_profiles)').fetchall()}
    if 'username' not in cols:
        db.execute('ALTER TABLE customer_profiles ADD COLUMN username TEXT')
        db.commit()
    missing = db.execute(
        "SELECT id, email, first_name FROM customer_profiles WHERE username IS NULL OR username = ''"
    ).fetchall()
    for row in missing:
        rid = row['id'] if isinstance(row, sqlite3.Row) else row[0]
        email = row['email'] if isinstance(row, sqlite3.Row) else row[1]
        first = row['first_name'] if isinstance(row, sqlite3.Row) else row[2]
        seed = (first or '').split()[0] if first else (email or '').split('@')[0]
        uname = _allocate_username(db, seed, email or '')
        db.execute('UPDATE customer_profiles SET username=? WHERE id=?', (uname, rid))
    if missing:
        db.commit()
    try:
        db.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS idx_customer_profiles_username ON customer_profiles(username)'
        )
    except Exception:
        logger.debug('[DB] username unique index not applied')


def _resolve_customer(identifier: str):
    ident = (identifier or '').strip()
    if not ident:
        return None
    db = get_db()
    _ensure_customer_username_schema(db)
    if '@' in ident:
        email = ident.lower()
        if not _customer_exists(email):
            return None
        row = db.execute(
            'SELECT email, username FROM customer_profiles WHERE lower(email)=? LIMIT 1',
            (email,),
        ).fetchone()
        if not row:
            _upsert_lead(email, email.split('@')[0])
            row = db.execute(
                'SELECT email, username FROM customer_profiles WHERE lower(email)=? LIMIT 1',
                (email,),
            ).fetchone()
        username = ''
        if row:
            username = row['username'] if isinstance(row, sqlite3.Row) else row[1]
        return {'email': email, 'username': username or email.split('@')[0]}
    row = db.execute(
        'SELECT email, username FROM customer_profiles WHERE lower(username)=? LIMIT 1',
        (ident.lower(),),
    ).fetchone()
    if not row:
        return None
    email = row['email'] if isinstance(row, sqlite3.Row) else row[0]
    username = row['username'] if isinstance(row, sqlite3.Row) else row[1]
    return {'email': email, 'username': username}


def _upsert_lead(email: str, name: str) -> None:
    import secrets
    email = email.strip().lower()
    parts = (name or '').strip().split(None, 1)
    first = parts[0] if parts else email.split('@')[0]
    last = parts[1] if len(parts) > 1 else ''
    now = datetime.utcnow().isoformat()
    db = get_db()
    _ensure_customer_username_schema(db)
    existing = db.execute('SELECT profile_id FROM customer_profiles WHERE email=?', (email,)).fetchone()
    if existing:
        db.execute(
            'UPDATE customer_profiles SET first_name=?, last_name=?, updated_at=? WHERE email=?',
            (first, last, now, email),
        )
    else:
        profile_id = 'lead_' + secrets.token_urlsafe(12)
        uname = _allocate_username(db, first, email)
        db.execute(
            '''INSERT INTO customer_profiles
               (profile_id, email, first_name, last_name, username, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)''',
            (profile_id, email, first, last, uname, now, now),
        )
    row = db.execute('SELECT username FROM customer_profiles WHERE email=?', (email,)).fetchone()
    current = (row['username'] if row else '') or ''
    if not current:
        uname = _allocate_username(db, first, email)
        db.execute('UPDATE customer_profiles SET username=? WHERE email=?', (uname, email))
    db.commit()


def _oauth_finish_login(email: str, name: str, provider: str):
    session['user_name'] = name or email.split('@')[0]
    _upsert_lead(email, name or email.split('@')[0])
    logger.info('[OAUTH] %s login: %s', provider, email)
    return _auth_cookie_response(email)


def _google_userinfo(token: dict):
    user_info = token.get('userinfo')
    if user_info:
        return user_info
    if token.get('id_token') and hasattr(oauth.google, 'parse_id_token'):
        try:
            return oauth.google.parse_id_token(token)
        except Exception as exc:
            logger.warning('[OAUTH] Google id_token parse failed: %s', exc)
    resp = oauth.google.get('userinfo')
    return resp.json()


def _github_email_entries() -> list:
    """Raw /user/emails entries for the GitHub OAuth session (may be [])."""
    resp = oauth.github.get('user/emails')
    emails = resp.json() if resp.ok else []
    return emails if isinstance(emails, list) else []


def _github_primary_email(verified_only: bool = False, _entries: list | None = None) -> str:
    """Return the GitHub account's primary email.

    With verified_only=True, only an email the provider marks verified is
    returned (audit P1: never link an account on an unverified address).
    """
    emails = _entries if _entries is not None else _github_email_entries()
    if verified_only:
        for entry in emails:
            if entry.get('primary') and entry.get('verified'):
                return entry.get('email', '')
        for entry in emails:
            if entry.get('verified'):
                return entry.get('email', '')
        return ''
    for entry in emails:
        if entry.get('primary') and entry.get('verified'):
            return entry.get('email', '')
    for entry in emails:
        if entry.get('primary'):
            return entry.get('email', '')
    for entry in emails:
        if entry.get('verified'):
            return entry.get('email', '')
    return emails[0].get('email', '') if emails else ''


def _raw_jwt_type_claim(token):
    """Return the token's RAW ``type`` claim (None if absent/unparsable).

    flask_jwt_extended.decode_token NORMALIZES a missing ``type`` claim
    to 'access' in its output, so a hand-signed typeless token is
    indistinguishable from a real access token there. Callers read the
    raw payload segment here — only AFTER decode_token has verified the
    signature on the same token string — so typeless tokens fail closed.
    """
    try:
        import base64
        import json

        segment = token.split('.')[1]
        segment += '=' * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment.encode('ascii')))
        return payload.get('type') if isinstance(payload, dict) else None
    except Exception:
        return None


def _request_jwt_identity():
    """Resolve the JWT identity (sub) for this request.

    Accepts the standard Authorization: Bearer header and the httponly
    ``access_token`` cookie the app sets on login. Returns None when no
    usable token is present.
    """
    from flask_jwt_extended import decode_token
    auth = request.headers.get('Authorization', '')
    token = auth[7:] if auth.startswith('Bearer ') else ''
    if not token:
        token = request.cookies.get('access_token', '')
    if not token:
        return None
    try:
        decoded = decode_token(token)
        # Token-type gate (fail closed): only ACCESS tokens authenticate
        # a request. decode_token verifies the signature but not the
        # token type, so a correctly-signed REFRESH token (or a typeless
        # token) would otherwise be accepted here as an access token —
        # refresh tokens are minted for every login (auth_system.py) and
        # must never authorize /api/orders/<email> or
        # /api/cancel-subscription. The RAW type claim is checked too:
        # decode_token normalizes a MISSING type to 'access', so the
        # decoded value alone cannot reject typeless tokens.
        if decoded.get('type') != 'access' or _raw_jwt_type_claim(token) != 'access':
            return None
        return decoded.get('sub')
    except Exception:
        return None


if OAUTH_AVAILABLE:
    oauth = OAuth(app)
    _gcid = _env_first('GOOGLE_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_ID')
    _gcs = _env_first('GOOGLE_CLIENT_SECRET', 'GOOGLE_OAUTH_CLIENT_SECRET')
    _ghid = _env_first('GITHUB_CLIENT_ID', 'GITHUB_OAUTH_CLIENT_ID')
    _ghs = _env_first('GITHUB_CLIENT_SECRET', 'GITHUB_OAUTH_CLIENT_SECRET')
    if _gcid and _gcs:
        oauth.register(
            'google',
            client_id=_gcid,
            client_secret=_gcs,
            server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
            client_kwargs={'scope': 'openid email profile'},
        )
        logger.info('[OAUTH] Google OAuth registered')
    if _ghid and _ghs:
        oauth.register(
            'github',
            client_id=_ghid,
            client_secret=_ghs,
            access_token_url='https://github.com/login/oauth/access_token',
            authorize_url='https://github.com/login/oauth/authorize',
            api_base_url='https://api.github.com/',
            client_kwargs={'scope': 'read:user user:email'},
        )
        logger.info('[OAUTH] GitHub OAuth registered')

limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    # Base44 review (2026-11-06): limit refusals existed but were
    # invisible — no X-RateLimit-* / Retry-After headers on any
    # response. headers_enabled makes every limited response carry its
    # limit / remaining / reset, and 429s carry Retry-After.
    headers_enabled=True,
    default_limits=["10000 per day", "1000 per hour"],
    # SINCOR_LIMITER_STORAGE_URI=redis://... shares the app-wide limiter
    # across gunicorn workers (G2.8). Default memory:// preserves dev/test
    # behavior. NOTE: when a Redis URI is configured but unreachable,
    # flask-limiter surfaces the storage error instead of silently
    # allowing — fail closed, matching the A2A fabric shared state.
    storage_uri=os.environ.get("SINCOR_LIMITER_STORAGE_URI", "memory://"),
)

# Shared credential-verifier throttling (audit P2-A3). Imported here so the
# mvp blueprints pick these up via _bind_mvp(); app.py imports them directly.
from sincor2.login_throttle import (  # noqa: E402, F401
    credential_rate_limits,
    note_login_failure,
    note_login_success,
)

try:
    from sincor2.safety_locks import ProductionSafetyError, assert_production_safety
    assert_production_safety()
except ProductionSafetyError:
    # Fail-closed: a dangerous production config must crash startup, not
    # just log. Re-raise so the process does not serve traffic.
    raise
except Exception as e:
    logger.warning('[SAFETY] Lock check failed: %s', e)

try:
    # These names are unused in this module but are re-exported to the
    # billing blueprint, which binds mvp_app globals via _bind_mvp().
    # Do not remove.
    from sincor2.platform_payments import (
        activate_subscription,  # noqa: F401
        activate_subscription_idempotent,  # noqa: F401
        create_checkout as platform_create_checkout,  # noqa: F401
        fiat_payments_enabled,
        get_subscription,  # noqa: F401
        init_platform_payments_db,
        list_plans as platform_list_plans,  # noqa: F401
        list_subscriptions,  # noqa: F401
        mark_checkout_fulfilled as platform_mark_checkout_fulfilled,  # noqa: F401
        verify_checkout as platform_verify_checkout,  # noqa: F401
    )
    init_platform_payments_db()
    PLATFORM_PAYMENTS_AVAILABLE = True
except Exception as e:
    logger.warning('[PAYMENTS] init failed: %s', e)
    PLATFORM_PAYMENTS_AVAILABLE = False
    fiat_payments_enabled = _fiat_payments_unavailable

STRIPE_AVAILABLE = False
stripe_processor = None
if fiat_payments_enabled():
    try:
        from sincor2.stripe_checkout import get_stripe_checkout
        from sincor2.stripe_routes import init_stripe_routes
        STRIPE_AVAILABLE = True
        stripe_processor = get_stripe_checkout()
        if stripe_processor and stripe_processor.enabled:
            init_stripe_routes(app, stripe_processor)
    except Exception as e:
        logger.warning('[STRIPE] %s', e)
        STRIPE_AVAILABLE = False

# x402/USDC pack rail (B2B skill packs) — always mounted; the rail is the
# human-payments rail, independent of the Stripe fiat path above.
# Mount outcomes are tracked in RAIL_MOUNT_STATUS and surfaced on /health
# (see _expose_rail_mount_status below): a failed mount must be loud —
# full traceback in the boot log AND visible in the health payload —
# never a one-line warning that leaves the rail silently absent.
RAIL_MOUNT_STATUS = {
    'rail_routes': False,
    'rail_delivery': False,
    'rail_pay': False,
    'rail_intake': False,
    'paypal_buy': False,
    'checkout': False,
}
try:
    from sincor2.rail_routes import init_rail_routes
    init_rail_routes(app)
    RAIL_MOUNT_STATUS['rail_routes'] = True
except Exception:
    logger.exception('[RAIL] init_rail_routes failed — /rail/checkout and '
                     '/rail/settle are NOT mounted')

# Token-gated digital-pack downloads (rail rework w4) — mounted next to
# the rail routes; this is the route the buyer email's download link
# points at.
try:
    from sincor2.rail_delivery import init_rail_delivery_routes
    init_rail_delivery_routes(app)
    RAIL_MOUNT_STATUS['rail_delivery'] = True
except Exception:
    logger.exception('[RAIL-DELIVERY] init_rail_delivery_routes failed — '
                     'token-gated /download/<id> is NOT mounted')

# Token-gated pack intake pages (Wren PR 1) — mounted next to the rail
# delivery routes; this is the route the B2B / WebBuilder buyer email's
# intake link points at.
try:
    from sincor2.blueprints.intake import init_intake_routes
    init_intake_routes(app)
    RAIL_MOUNT_STATUS['rail_intake'] = True
except Exception:
    logger.exception('[RAIL-INTAKE] init_intake_routes failed — '
                     'token-gated /intake/<id> is NOT mounted')

# Human payment pages: GET /rail/pay/<resource_id> + GET /rail/onramp.
# This blueprint was previously registered only in the legacy
# sincor2.app module, so the production app never served the pay pages
# that the checkout flow depends on.
try:
    from sincor2.blueprints.rail_pay import rail_pay_bp
    app.register_blueprint(rail_pay_bp)
    RAIL_MOUNT_STATUS['rail_pay'] = True
except Exception:
    logger.exception('[RAIL-PAY] rail_pay_bp failed to mount — '
                     '/rail/pay/<id> pages are NOT served')

# PayPal Orders v2 rail: GET /paypal/buy/<resource_id> creates the order and
# redirects to paypal.com; GET /payment/paypal/return captures it. This is the
# PayPal counterpart to /rail/pay and shares the same server-side prices.
try:
    from sincor2.blueprints.paypal_buy import paypal_buy_bp
    app.register_blueprint(paypal_buy_bp)
    RAIL_MOUNT_STATUS['paypal_buy'] = True
except Exception:
    logger.exception('[PAYPAL] paypal_buy_bp failed to mount — '
                     'the PayPal checkout is NOT served')

# B2B checkout gate: billing profile, Iowa Form 31-014 exemption, tax
# totals. PayPal links redirect here until a profile exists.
try:
    from sincor2.blueprints.checkout import checkout_bp
    app.register_blueprint(checkout_bp)
    RAIL_MOUNT_STATUS['checkout'] = True
except Exception:
    logger.exception('[CHECKOUT] checkout_bp failed to mount — '
                     'the billing gate is NOT served')

# WREN PR 4: per-route rate limits on the money rail. The wraps are
# applied HERE — after every rail blueprint is registered — because the
# limiter decorator must replace the registered view function, and
# importing the limiter into the route modules would be circular. Keys
# are the limiter default (get_remote_address, i.e. the ProxyFix-derived
# client address) — never free_ration.abuse_client_ip, which without a
# pinned trusted proxy collapses every client into the edge peer's one
# bucket. If a mount failed above, its endpoint is absent and skipped.
#
# Trusted-edge assumption (explicit): production runs behind Railway's
# single appending edge proxy, and ProxyFix above is enabled with
# x_for=1 (only when TRUST_PROXY / RAILWAY_ENVIRONMENT is set). With
# exactly one trusted hop, get_remote_address is the LAST
# X-Forwarded-For entry — the address the edge itself observed — and
# client-supplied prefix entries are ignored for keying, so rotating
# them cannot mint a fresh bucket. If the proxy chain ever grows
# beyond one appending hop this keying must be revisited; the app-wide
# trusted-proxy treatment is a separate standing item, not handled here.
for _endpoint, _limit in (
    ('rail.rail_checkout', '30 per hour'),
    ('rail_digital_delivery.download_digital_pack', '30 per hour'),
):
    _view = app.view_functions.get(_endpoint)
    if _view is not None:
        app.view_functions[_endpoint] = limiter.limit(_limit)(_view)


def _settle_request_challenge_id() -> str:
    """challenge_id from the in-flight /rail/settle JSON body.

    Mirrors the settle view's extraction exactly: rail_settle reads
    request.get_json(force=True, silent=True) and never touches form
    data, so this helper force-parses too and has NO form fallback. A
    mimetype-gated parse keys the same body into the plain-address
    bucket whenever the Content-Type is not JSON — exhaust the
    per-challenge bucket, resend as text/plain, and the cap is diluted
    2x (B delta re-check F2). Absent, malformed, or non-string ids
    return '' — the caller falls back to the plain address bucket.
    Never raises.
    """
    try:
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict):
            return ""
        cid = data.get("challenge_id")
        if not isinstance(cid, str):
            return ""
        return cid.strip()
    except Exception:
        return ""


def _settle_limit_key() -> str:
    """Per-(client, challenge) settle bucket (WREN PR 4 repair).

    Junk settles against OTHER challenge ids must not burn a given
    challenge's settle budget: the challenge TTL is 900s but the
    limiter window is 1h, so a shared per-address bucket lets 60 junk
    settles strand a paid buyer past expiry. A body with no
    challenge_id falls back to the plain address bucket.
    """
    addr = get_remote_address() or ""
    cid = _settle_request_challenge_id()
    return f"{addr}:{cid}" if cid else addr


def _settle_limit() -> str:
    """60/hour per (client, challenge); 600/hour once fulfilled.

    A settle against an already-fulfilled challenge is the W-115
    proven-duplicate ack — a paid buyer re-asking for their delivery.
    Recovering a delivery takes dozens of retries at most, so fulfilled
    challenges get a bounded but generous ceiling (600/hour per
    (client, challenge)): far beyond any real retry pattern, yet finite
    on trees where the ack path is not yet proof-gated (PR #577) — an
    unbounded exemption there would let anyone who learns a fulfilled
    challenge_id harvest its ack at full rate (B delta re-check F1).
    Once #577 lands in the same tree this bound is belt-and-braces.
    The status lookup is read-only; ANY failure applies the normal
    limit (fail toward limiting, never toward crashing).
    """
    cid = _settle_request_challenge_id()
    if cid:
        try:
            from sincor2.x402_payments import challenge_status
            if challenge_status(cid) == "fulfilled":
                return "600 per hour"
        except Exception:
            logger.warning(
                "[RAIL] settle-limit status lookup failed for %s; "
                "applying the normal limit", cid)
    return "60 per hour"


# /rail/settle gets its own wrap: per-(client, challenge) keying plus
# the dynamic fulfilled-challenge limit above.
_view = app.view_functions.get('rail.rail_settle')
if _view is not None:
    app.view_functions['rail.rail_settle'] = limiter.limit(
        _settle_limit, key_func=_settle_limit_key)(_view)

# The intake route (WREN PR 1) is built on a sibling branch and may land
# before or after this one: wrap any registered /intake POST view at
# 20/hour, and skip silently when none exists yet.
_intake_endpoints = {
    rule.endpoint
    for rule in app.url_map.iter_rules()
    if rule.rule.startswith('/intake') and 'POST' in (rule.methods or set())
}
for _endpoint in _intake_endpoints:
    _view = app.view_functions.get(_endpoint)
    if _view is not None:
        app.view_functions[_endpoint] = limiter.limit('20 per hour')(_view)


@app.errorhandler(429)
def _rate_limited_json(_error):
    """Rate-limit refusals answer the shared JSON shape, never HTML."""
    return jsonify({'error': 'rate_limited'}), 429


@app.after_request
def _expose_rail_mount_status(response):
    """Attach the rail mount status to the /health payload.

    /health itself is served by sincor2.mvp_blueprints.health; this hook,
    registered where the rail mounts happen, adds a 'rail' section so an
    unmounted rail is visible in the health surface, not only in logs.
    """
    if request.path == '/health' and response.is_json:
        try:
            payload = json.loads(response.get_data(as_text=True))
        except Exception:
            payload = None
        if isinstance(payload, dict):
            payload['rail'] = {
                'mounted': all(RAIL_MOUNT_STATUS.values()),
                **RAIL_MOUNT_STATUS,
            }
            payload['x402_trust'] = dict(X402_TRUST_MOUNT_STATUS)
            response.set_data(json.dumps(payload))
    return response

pdf_guides_dir = str(data_dir() / 'files' / 'guides')
try:
    pdf_generator = get_pdf_generator(pdf_guides_dir)
except Exception as e:
    logger.warning('[PDF] %s', e)
    pdf_generator = None

try:
    email_sender = get_email_sender()
except Exception as e:
    logger.warning('[EMAIL] %s', e)
    email_sender = None

# One-scheduler consolidation (2026-10-11): exactly ONE BackgroundScheduler for
# the whole app, owned by the central registry in sincor2.scheduler. The 8
# standalone *_scheduler modules are job-function libraries now — they no
# longer create schedulers of their own. Canonical job IDs and defaults live
# in sincor2.scheduler.SCHEDULER_DEFAULTS.
try:
    from sincor2.scheduler import start_central_scheduler, stop_central_scheduler
    import atexit as _atexit_central
    central_scheduler = start_central_scheduler(app)
    if central_scheduler:
        _atexit_central.register(stop_central_scheduler)
        logger.info('[SCHEDULER] central scheduler started')
    else:
        logger.info('[SCHEDULER] central scheduler not started (no jobs enabled)')
except Exception as e:
    logger.warning('[SCHEDULER] %s', e)
    central_scheduler = None

try:
    from sincor2.x402_payments import init_x402_db
    init_x402_db()
    X402_AVAILABLE = True
except Exception as e:
    logger.warning('[X402] %s', e)
    X402_AVAILABLE = False

try:
    # Real /api/polyclaw/status view — registered here, ahead of the legacy
    # route defined later, so Flask's first-registered rule lets the real
    # implementation win. The trading loop itself now runs as the
    # "polyclaw_scan" job on the central scheduler above; this is route-only.
    # Live-mode CLOB warm-up stays async so it never blocks gunicorn boot
    # (dry-run default: no-op). Live/dry-run posture and private-key env
    # handling are untouched by the one-scheduler consolidation.
    from sincor2.polyclaw_scheduler import register_polyclaw_status_route, maybe_bootstrap_live_client
    register_polyclaw_status_route(app)
    maybe_bootstrap_live_client()
except Exception as e:
    logger.warning('[POLYCLAW] %s', e)


@app.before_request
def log_request():
    g.start_time = time.time()
    if request.headers.get('X-Forwarded-Proto', 'https') == 'http':
        url = request.url.replace('http://', 'https://', 1)
        return redirect(url, code=301)
    if request.path not in ('/health', '/favicon.ico'):
        logger.info('%s %s', request.method, request.path)


# Content-Security-Policy (Base44 review 2026-11-06: header set was
# good but carried no CSP at all). The directives below are the
# strictest set the current templates survive, inventoried from
# templates/ + static/ on 2026-11-06:
#   * script-src 'unsafe-inline' — 50 inline <script> blocks and ~101
#     inline event-handler attributes across the templates; removing it
#     means rewriting every template, out of scope here.
#   * script-src 'unsafe-eval' — the Alpine.js standard build (unpkg)
#     evaluates x-data expressions through the Function constructor,
#     and the Tailwind Play CDN (cdn.tailwindcss.com) compiles in the
#     browser. Dropping eval breaks the dashboards that use them.
#   * script host allowlist — cdn.jsdelivr.net (chart.js),
#     cdn.tailwindcss.com, unpkg.com (alpine), cdnjs.cloudflare.com
#     (three.js, socket.io), esm.sh (WalletConnect provider, dynamically
#     imported by static/js/sinc_wallet.js).
#   * style-src 'unsafe-inline' — 60 <style> blocks + ~595 style=
#     attributes, plus the Tailwind Play CDN's runtime-injected styles.
#     Hosts: fonts.googleapis.com (font CSS), jsdelivr / tailwindcss
#     (tailwind stylesheet).
#   * img-src https: — image URLs are partly data-driven (API-returned
#     media, api.qrserver.com QR codes in refer.html, the team.finance
#     badge); images cannot execute script, so the scheme-wide allow is
#     the functional floor. data:/blob: cover inline + generated media.
#   * font-src — fonts.gstatic.com serves the Google Font files.
#   * connect-src — 'self' covers same-origin fetch/XHR and the
#     socket.io client (io() with no URL = same origin, incl. its ws
#     upgrade); api.dexscreener.com is fetched by templates/axiom.html;
#     mainnet.base.org is the Base RPC the wallet config names;
#     *.walletconnect.com / *.walletconnect.org (https + wss) are the
#     WalletConnect relay/verify endpoints for the esm.sh provider.
#   * frame-src 'self' — the genesis gate iframes /?inner=1 as its
#     backdrop; frame-ancestors 'self' matches the X-Frame-Options
#     SAMEORIGIN posture below (the gate frames its own homepage, so
#     'none' would break it).
#   * object-src 'none', base-uri 'self', form-action 'self' — no
#     plugins, no base-tag hijack, forms post same-origin only.
_CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' 'unsafe-eval'"
    " https://cdn.jsdelivr.net https://cdn.tailwindcss.com"
    " https://unpkg.com https://cdnjs.cloudflare.com https://esm.sh",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com"
    " https://cdn.jsdelivr.net https://cdn.tailwindcss.com",
    "img-src 'self' data: blob: https:",
    "font-src 'self' data: https://fonts.gstatic.com",
    "connect-src 'self' https://api.dexscreener.com https://esm.sh"
    " https://mainnet.base.org https://*.walletconnect.com"
    " wss://*.walletconnect.com https://*.walletconnect.org"
    " wss://*.walletconnect.org",
    "media-src 'self' data: blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "frame-src 'self'",
    "frame-ancestors 'self'",
    "form-action 'self'",
    "worker-src 'self' blob:",
    "manifest-src 'self'",
))


@app.after_request
def apply_security_headers(response):
    response.headers['Content-Security-Policy'] = _CONTENT_SECURITY_POLICY
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    # Views that must not leak URLs (tokenised links) set their own value.
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    elapsed = time.time() - getattr(g, 'start_time', time.time())
    if request.path not in ('/health', '/favicon.ico'):
        logger.info('%s %s -> %s (%.3fs)', request.method, request.path, response.status_code, elapsed)
    return response


# Public marketing pages a shared cache may hold (SEO pass 2026-12-25).
# Exact paths plus the public catalog prefixes; anything authenticated,
# session-bearing, or under /api is out of scope by construction.
_PUBLIC_MARKETING_CACHE_EXACT = frozenset({
    '/', '/pricing', '/venom', '/venom/pilot', '/venom/review',
    '/venom/flagship', '/seal', '/seal/check', '/marketplace',
    '/products', '/store', '/antivenom', '/partners', '/shield',
    '/scan', '/blog', '/whitepaper', '/security', '/terms', '/privacy',
    '/example', '/refunds', '/sitemap',
})
_PUBLIC_MARKETING_CACHE_PREFIXES = ('/products/', '/store/', '/blog/')


@app.after_request
def apply_public_marketing_cache(response):
    """Give public marketing pages a shared-cache lifetime.

    Only plain 200 HTML GETs on the allowlisted marketing routes, only
    when the view set no Cache-Control of its own, and never on a
    response that sets a cookie (a session was just established, so the
    page is no longer anonymous-shareable). API and authenticated
    surfaces never match the allowlist.
    """
    if request.method != 'GET' or response.status_code != 200:
        return response
    if 'text/html' not in (response.content_type or ''):
        return response
    if response.headers.get('Set-Cookie'):
        return response
    if 'Cache-Control' in response.headers:
        return response
    path = request.path
    if path in _PUBLIC_MARKETING_CACHE_EXACT or path.startswith(
        _PUBLIC_MARKETING_CACHE_PREFIXES
    ):
        response.headers['Cache-Control'] = (
            'public, s-maxage=3600, stale-while-revalidate=86400'
        )
    return response


def validate_email(email):
    if not email or not isinstance(email, str):
        return None
    email = email.strip().lower()[:254]
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return email if re.match(pattern, email) else None


def validate_wallet(wallet):
    if not wallet or not isinstance(wallet, str):
        return None
    wallet = wallet.strip()
    return wallet if re.match(r'^0x[a-fA-F0-9]{40}$', wallet) else None


def sanitize_string(value, max_length=200):
    if not value or not isinstance(value, str):
        return ''
    value = value.strip()[:max_length]
    value = re.sub(r'[\x00-\x1f\x7f]', '', value)
    return value


DB_PATH = str(migrate_legacy_orders_db())


def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        _ensure_customer_username_schema(g.db)
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute('''CREATE TABLE IF NOT EXISTS customer_profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_id TEXT UNIQUE NOT NULL,
        email TEXT NOT NULL,
        first_name TEXT,
        last_name TEXT,
        company_name TEXT,
        industry TEXT,
        team_size TEXT,
        primary_use_case TEXT,
        growth_challenge TEXT,
        revenue_target TEXT,
        consent_given INTEGER DEFAULT 0,
        consent_timestamp TEXT,
        ip_hash TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT,
        username TEXT
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT UNIQUE NOT NULL,
        paypal_order_id TEXT,
        customer_email TEXT NOT NULL,
        product_name TEXT NOT NULL,
        amount REAL NOT NULL,
        currency TEXT DEFAULT 'USD',
        payment_status TEXT DEFAULT 'pending',
        delivery_status TEXT DEFAULT 'pending',
        delivery_url TEXT,
        order_type TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT,
        metadata TEXT
    )''')
    # Post-sale chain (Loop L1, 2026-12-11): one order per PayPal
    # transaction. Partial index (legacy rows share empty ids); a
    # legacy duplicate must never break startup, hence the guard.
    try:
        db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS
            idx_orders_paypal_txn ON orders(paypal_order_id)
            WHERE paypal_order_id IS NOT NULL AND paypal_order_id != '' ''')
    except Exception as idx_err:
        # Loop round-2 N6: never silent — a legacy-duplicate DB runs
        # without the index, and that must be visible in the logs.
        logger.warning('[ORDERS] paypal_order_id unique index not '
                       'created (legacy duplicates?): %s', idx_err)
    db.execute('''CREATE TABLE IF NOT EXISTS stripe_webhook_events (
        event_id TEXT PRIMARY KEY,
        event_type TEXT,
        received_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'claimed'
    )''')
    db.commit()
    db.close()
    logger.info('[DB] ready at %s', DB_PATH)


# --- B3: Stripe webhook event idempotency --------------------------------------
# Every received Stripe event ID is persisted with a UNIQUE constraint BEFORE
# processing (insert-or-ignore claim). Duplicate deliveries are acknowledged
# without re-fulfillment, so fulfillment is idempotent keyed on event ID.
# Stripe is legacy/not-supported per founder decision D3 — this makes the
# webhook path safe IF the integration is ever enabled.
STRIPE_EVENT_CLAIM_TTL_SEC = 300  # reclaim window for crashed (claimed, never processed) events


def _ensure_stripe_event_schema(db) -> None:
    db.execute('''CREATE TABLE IF NOT EXISTS stripe_webhook_events (
        event_id TEXT PRIMARY KEY,
        event_type TEXT,
        received_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'claimed'
    )''')


def claim_stripe_webhook_event(event_id: str, event_type: str = "unknown") -> str:
    """Atomically claim a Stripe webhook event for processing.

    Insert-or-ignore on the PRIMARY KEY means exactly one concurrent delivery
    wins the claim. Returns:
      'claimed'             — first delivery; caller owns processing.
      'reclaimed'           — stale 'claimed' row from a crashed attempt;
                              caller owns processing.
      'duplicate_processed' — already fulfilled; ack without re-processing.
      'duplicate_inflight'  — claimed moments ago by a concurrent delivery;
                              ack without re-processing.
    """
    event_id = (event_id or "").strip()
    if not event_id:
        return "missing"
    db = get_db()
    db.execute("PRAGMA busy_timeout=5000")
    _ensure_stripe_event_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT OR IGNORE INTO stripe_webhook_events "
        "(event_id, event_type, received_at, status) VALUES (?, ?, ?, 'claimed')",
        (event_id, event_type, now),
    )
    db.commit()
    if cur.rowcount == 1:
        return "claimed"
    row = db.execute(
        "SELECT status, received_at FROM stripe_webhook_events WHERE event_id=?",
        (event_id,),
    ).fetchone()
    if row is None:
        return "claimed"  # defensive; cannot happen without a deleter
    if row["status"] == "processed":
        return "duplicate_processed"
    # Claimed but not processed: a concurrent delivery in flight, or a crashed
    # attempt. Reclaim only after the TTL so concurrent duplicates are dropped.
    try:
        claimed_at = datetime.fromisoformat(
            (row["received_at"] or "").replace("Z", "+00:00")
        )
        age_sec = (datetime.now(timezone.utc) - claimed_at).total_seconds()
    except (ValueError, TypeError):
        age_sec = 0
    if age_sec < STRIPE_EVENT_CLAIM_TTL_SEC:
        return "duplicate_inflight"
    cur = db.execute(
        "UPDATE stripe_webhook_events SET status='claimed', received_at=?, "
        "event_type=? WHERE event_id=? AND status='claimed'",
        (now, event_type, event_id),
    )
    db.commit()
    return "reclaimed" if cur.rowcount == 1 else "duplicate_inflight"


def mark_stripe_webhook_event_processed(event_id: str) -> None:
    """Mark a claimed Stripe event as processed (fulfilled)."""
    db = get_db()
    _ensure_stripe_event_schema(db)
    db.execute(
        "UPDATE stripe_webhook_events SET status='processed' WHERE event_id=?",
        ((event_id or "").strip(),),
    )
    db.commit()


def release_stripe_webhook_event_claim(event_id: str) -> None:
    """Release a 'claimed' event after a processing failure.

    The failed attempt is over, so no concurrent processing is possible;
    deleting the claim lets a redelivery claim and retry instead of being
    acked as a duplicate.
    """
    db = get_db()
    _ensure_stripe_event_schema(db)
    db.execute(
        "DELETE FROM stripe_webhook_events WHERE event_id=? AND status='claimed'",
        ((event_id or "").strip(),),
    )
    db.commit()


init_db()

_PAID_STATUSES = frozenset({'completed', 'paid', 'verified'})


def _row_to_dict(row):
    if row is None:
        return {}
    try:
        return dict(row)
    except Exception:
        return {}


def _confirmed_paid_order(email: str):
    email = (email or '').strip()
    if not email:
        return None
    db = get_db()
    placeholders = ','.join('?' * len(_PAID_STATUSES))
    statuses = tuple(_PAID_STATUSES)
    try:
        row = db.execute(
            f"""SELECT * FROM orders
                WHERE customer_email=? AND lower(coalesce(payment_status,'')) IN ({placeholders})
                ORDER BY created_at DESC LIMIT 1""",
            (email, *statuses),
        ).fetchone()
        if row:
            return _row_to_dict(row)
    except Exception as exc:
        logger.warning('[DASHBOARD] orders lookup failed: %s', exc)
    return None


PRODUCT_CATALOG = {
    'Starter': {'type': 'subscription', 'agents': 10, 'features': ['Scout', 'Synthesizer', 'Builder']},
    'Professional': {'type': 'subscription', 'agents': 25, 'features': ['All Starter features']},
    'Enterprise': {'type': 'subscription', 'agents': 42, 'features': ['All 42 AI Agents']},
    'Operator': {'type': 'internal', 'agents': 42, 'features': ['Full swarm']},
    # Current offers (post-sale chain, 2026-12-11). The canonical offer
    # records live in sincor2.postsale.OFFERS; these entries route
    # trigger_fulfillment to the postsale branches. Types are distinct
    # from the legacy 'subscription' type on purpose: a current offer
    # must never receive the legacy agent-tier thank-you email.
    'VENOM Pilot': {'type': 'postsale_service', 'postsale_key': 'venom-pilot'},
    'Flagship BITE': {'type': 'postsale_service', 'postsale_key': 'venom-flagship'},
    'Indie BITE': {'type': 'postsale_service', 'postsale_key': 'indie-bite'},
    'ANTIVENOM Sentinel': {'type': 'postsale_subscription', 'postsale_key': 'antivenom-sentinel'},
    'ANTIVENOM Warden': {'type': 'postsale_subscription', 'postsale_key': 'antivenom-warden'},
    'ANTIVENOM Apex': {'type': 'postsale_subscription', 'postsale_key': 'antivenom-apex'},
    'Shield': {'type': 'postsale_service', 'postsale_key': 'shield'},
    'AUD-01 Forensic Audit': {'type': 'postsale_service', 'postsale_key': 'aud-01'},
    'OBS-02 Audit Trail': {'type': 'postsale_subscription', 'postsale_key': 'obs-02'},
    'AUD-02 Monthly Review': {'type': 'postsale_subscription', 'postsale_key': 'aud-02'},
    'AUD-02 Setup': {'type': 'postsale_service', 'postsale_key': 'aud-02-setup'},
    'Industry Vertical Swarms Engagement': {'type': 'postsale_service', 'postsale_key': 'p51-engagement'},
    'Industry Vertical Swarms Platform': {'type': 'postsale_subscription', 'postsale_key': 'p51-platform'},
    'Best-Execution DEX Aggregator Engagement': {'type': 'postsale_service', 'postsale_key': 'p36-engagement'},
}


def _admin_username() -> str:
    return (os.environ.get('ADMIN_USERNAME') or '').strip()


def _admin_password() -> str:
    return os.environ.get('ADMIN_PASSWORD') or ''


ADMIN_USERNAME = _admin_username()
ADMIN_PASSWORD = _admin_password()


def _ct_eq(left: str, right: str) -> bool:
    import hmac
    a = (left or '').encode('utf-8')
    b = (right or '').encode('utf-8')
    if len(a) != len(b):
        hmac.compare_digest(a, a)
        return False
    return hmac.compare_digest(a, b)


def _admin_credentials_match(username: str, password: str) -> bool:
    expected_user = _admin_username()
    expected_pass = _admin_password()
    if not expected_user or not expected_pass:
        return False
    user_ok = any(_ct_eq(c, expected_user.lower()) for c in _identity_candidates(username))
    pass_ok = _ct_eq(password or '', expected_pass)
    return user_ok and pass_ok


def _safe_next_url(raw: str, default: str = '/admin') -> str:
    value = (raw or '').strip() or default
    if not value.startswith('/') or value.startswith('//'):
        return default
    return value


def _check_admin_token(req):
    from flask_jwt_extended import decode_token
    auth = req.headers.get('Authorization', '')
    token = ''
    if auth.startswith('Bearer '):
        token = auth[7:]
    elif getattr(req, 'cookies', None):
        token = req.cookies.get('access_token', '')
    if not token or not _admin_username():
        return False
    try:
        decoded = decode_token(token)
        # Token-type gate (fail closed): only ACCESS tokens count as
        # admin tokens. decode_token verifies the signature but not the
        # token type, so a correctly-signed REFRESH token (or a typeless
        # token) carrying sub=<admin> + role='admin' would otherwise
        # pass this gate. The RAW type claim is checked too:
        # decode_token normalizes a MISSING type to 'access', so the
        # decoded value alone cannot reject typeless tokens.
        if decoded.get('type') != 'access' or _raw_jwt_type_claim(token) != 'access':
            return False
        # BOTH the admin identity AND the admin role claim are required
        # (hunt-32 W-44): sub alone used to suffice, which admitted any
        # token minted for the admin identity without a role — e.g. a
        # customer OAuth cookie token or a role='user' token. Every real
        # admin login mints role='admin' (mvp_blueprints/auth.py,
        # auth_system.py, _admin_cookie_response). Mirrors
        # auth_system.admin_required semantics.
        if decoded.get('role') != 'admin':
            return False
        return _ct_eq(str(decoded.get('sub') or '').lower(), _admin_username().lower())
    except Exception:
        return False


def _check_admin_key(req) -> bool:
    # Header ONLY (hunt-32 W-44): the admin key is never accepted from
    # the request body, query string, form, or cookies — the
    # secret-in-body fallback admitted anyone who could place the key
    # in a JSON payload (it flipped the Command Center killswitch).
    # Same posture as sponsored_stake._admin_key_ok and the waitlist
    # handler's _is_admin_request.
    #
    # Wren PR 4: the comparison itself lives in the shared helper
    # (sincor2.admin_api_key.check_admin_header_key). When a dedicated
    # ADMIN_API_KEY (>= 32 chars) is configured it is the ONLY accepted
    # header key and the login password stops doubling as an API key;
    # while it is unset, the legacy ADMIN_PASSWORD header key keeps
    # working. Constant-time, and an un-comparable (non-ASCII) header
    # value fails CLOSED (401), never a 500 (hunt-32 W-44).
    from sincor2.admin_api_key import check_admin_header_key
    return check_admin_header_key(req.headers.get('X-Admin-Key', ''))


def _is_admin_session() -> bool:
    if session.get('is_admin') and _ct_eq(str(session.get('admin_username') or '').lower(), _admin_username().lower()):
        return True
    return _check_admin_token(request)


def _require_admin(req):
    if _check_admin_token(req) or _check_admin_key(req) or (req is request and _is_admin_session()):
        return None
    return jsonify({'error': 'Unauthorized'}), 401


def _admin_cookie_response(username: str, redirect_url: str = '/admin'):
    identity = _admin_username() or username
    session['is_admin'] = True
    session['admin_username'] = identity
    session['username'] = identity
    session['user_email'] = identity
    access_token = create_access_token(identity=identity, additional_claims={'role': 'admin'})
    resp = make_response(redirect(_safe_next_url(redirect_url, '/admin')))
    resp.set_cookie(
        'access_token', access_token, max_age=28800,
        **secure_cookie_kwargs(),
    )
    return resp


# Unified console pages (dashboard overhaul): /agents, /tasks, /pool.
# Registered BEFORE the mvp blueprints on purpose: the wardrobe blueprint
# also defines an (orphan, unlinked) /agents index, and the user-facing
# console fleet page must win that URL. Wardrobe's /agents/<id> detail
# pages are unaffected (distinct route rule).
from sincor2.blueprints.console import console_bp as _console_bp

app.register_blueprint(_console_bp)

# DeFi product-arm catalog: /catalog + GET /api/defi/catalog (read-only).
from sincor2.blueprints.defi_catalog import defi_catalog_bp as _defi_catalog_bp

app.register_blueprint(_defi_catalog_bp)

# SINCOR storefront: /store + /store/<slug> product pages, token-gated
# downloads from SINCOR_STORE_DELIVERY_DIR, admin-gated token minting.
# Buy buttons are env-gated on per-product PayPal links and render an
# honest "Opening soon" state until the founder configures them.
from sincor2.blueprints.store import store_bp as _store_bp

app.register_blueprint(_store_bp)

# AntiVenom browser extension: /antivenom product page, /antivenom/privacy,
# /antivenom/activate seat binding, and the admin-gated license issue
# route. PAYPAL COMPLETION INTEGRATION POINT: store checkout runs on
# hosted PayPal links, so this app has no server-side capture callback;
# a confirmed capture for an AntiVenom Extension catalog item is turned
# into an unbound license key by calling
# sincor2.antivenom_licenses.issue_license_for_completed_order (directly,
# or through POST /antivenom/admin/issue-license) and surfacing the
# returned key on the confirmation page / receipt. See
# blueprints/antivenom.py for the full note.
from sincor2.blueprints.antivenom import antivenom_bp as _antivenom_bp

app.register_blueprint(_antivenom_bp)

# Free public VENOM scan: /scan — upload code/config, get a secrets-
# exposure rating + findings + the Pilot upsell. Static analysis only;
# uploads are read in memory and never stored (see blueprints/scan.py).
from sincor2.blueprints.scan import scan_bp as _scan_bp

app.register_blueprint(_scan_bp)

# Revenue pipeline: /r/<code> referral links, /rewards program page,
# POST /scan/report optional lead capture, admin lead/ledger view.
# Leads are stored durably before mail is attempted (see blueprints/revenue).
from sincor2.blueprints.revenue import revenue_bp as _revenue_bp

app.register_blueprint(_revenue_bp)

# Public observability surfaces: /status + /skills (read-only aggregates;
# the third surface, GET /v1/a2a/pool/verify, rides the a2a blueprint).
from sincor2.blueprints.observability import observability_bp as _observability_bp

app.register_blueprint(_observability_bp)

# OBS-01 Agent Vitals (BETA): /obs/vitals + GET /api/obs/vitals. Read-only,
# customer-session gated, deliberately unlinked from all public nav/pricing/
# sitemaps (direct URL only) until the beta walkthrough passes. No money
# path, no auth changes, no ledger writes.
from sincor2.blueprints.vitals import vitals_bp as _vitals_bp

app.register_blueprint(_vitals_bp)

# /command-center page on production (GET only). Admin-session gate —
# stricter than the other operator surfaces on this app (see /dashboard,
# /operator): the console is operators-only (Wren PR 4). This page route
# is registered BEFORE the command-center API blueprint below, so it stays
# the handler for /command-center (the blueprint's own page route is
# shadowed and never runs on this app).
@app.get("/command-center")
def _console_command_center_page():
    # Wren PR 4: admin session ONLY. The old `session.get("user_email")`
    # fallback admitted ANY logged-in customer to the operator console
    # page; a login is not an admin credential.
    if not _is_admin_session():
        return redirect("/login?next=/command-center")
    return render_template("command_center.html", nav_active="command")

# Command Center APIs (/api/command-center/*) on production. The blueprint
# was previously mounted ONLY by the legacy app because its killswitch POST
# is unauthenticated upstream. It is mounted here behind the same admin gate
# as every other operator API on this app: _require_admin (admin session /
# admin token / admin key) runs as a before_request guard over EVERY
# /api/command-center/* path — reads and writes alike, SSE included.
# Anonymous and non-admin sessions get 401: no data, and no killswitch or
# grade state can change. The blueprint declares no auth of its own; do not
# mount it on any app without an equivalent guard in front of these paths.
from sincor2.blueprints.command_center import command_center_bp as _command_center_bp

app.register_blueprint(_command_center_bp)


@app.before_request
def _admin_key_rate_limit_gate():
    # Wren PR 4: failed X-Admin-Key attempts are rate-limited per
    # client address (10/min -> 429 JSON) across every admin surface —
    # /api/command-center/, /api/waitlist/stats, /api/airdrop/stats,
    # /api/admin/, and any other path where a key is presented. This
    # guard is registered BEFORE the admin auth guards below so a
    # brute-force burst is refused before credential checks run;
    # requests that authenticate never consume budget (see
    # sincor2.admin_api_key).
    from sincor2.admin_api_key import admin_key_rate_limit_response
    return admin_key_rate_limit_response()


@app.before_request
def _command_center_api_admin_gate():
    if request.path.startswith("/api/command-center/"):
        return _require_admin(request)
    return None

# Waitlist on production: the waitlist blueprint was previously mounted
# ONLY by the legacy app, so production served no /api/waitlist/* routes
# at all and the website signup count was trapped in the Railway host's
# SQLite file (data/waitlist.db) with no read path. Mount it here with
# the production WaitlistManager singleton (the same data/waitlist.db
# the signups land in). POST join stays public — it IS the signup
# endpoint and its behavior is unchanged. The aggregate stats route
# (GET /api/waitlist/stats) is admin-gated twice: _require_admin runs
# as a before_request guard over that path (same treatment as the
# command-center APIs above), and the handler re-checks admin itself.
from sincor2.blueprints.waitlist import waitlist_bp as _waitlist_bp
from sincor2.error_handling import ApiError as _WaitlistApiError
from sincor2.error_handling import api_error as _waitlist_api_error
from sincor2.waitlist_system import waitlist_manager as _waitlist_manager

app.extensions["waitlist_manager"] = _waitlist_manager
app.register_blueprint(_waitlist_bp)


# The waitlist handlers raise ApiError (400 invalid payload / 400 join
# failure / 503 unavailable). The legacy app renders those through
# register_error_handlers; this app never registered an ApiError
# handler, so without this the newly mounted routes would surface
# every refusal as a bare 500. Register ONLY the ApiError handler —
# this app's own 404/500/413 handlers below stay exactly as they are.
@app.errorhandler(_WaitlistApiError)
def _waitlist_api_error_handler(error):
    return _waitlist_api_error(error.code, error.message, error.status, error.details)


@app.before_request
def _waitlist_stats_admin_gate():
    if request.path.startswith("/api/waitlist/stats"):
        return _require_admin(request)
    if request.path.startswith("/api/airdrop/stats"):
        return _require_admin(request)
    return None

# Admin intake visibility (WREN PR 6): GET /api/admin/intakes lists pack
# intakes stuck at intake_complete for 24h+ so a buyer who finished
# their intake never sits unnoticed. Same double gate as the waitlist
# stats route above: _require_admin runs as a before_request guard over
# the path, and the handler re-checks admin itself (the blueprint's own
# credential check mirrors the waitlist blueprint's).
from sincor2.blueprints.admin_intakes import admin_intakes_bp as _admin_intakes_bp

app.register_blueprint(_admin_intakes_bp)


@app.before_request
def _admin_intakes_admin_gate():
    if request.path.startswith("/api/admin/intakes"):
        return _require_admin(request)
    return None


# One-click unsubscribe (Wren PR 8): public by design — the HMAC-signed
# token IS the credential, the same way /download links work. A valid
# token suppresses the address it names; anything else 404s (fail
# closed, no validity oracle). No admin gate applies here.
from sincor2.blueprints.unsubscribe import unsubscribe_bp as _unsubscribe_bp

app.register_blueprint(_unsubscribe_bp)

# Public verification page (Court-approved 2026-12-24) and the Resend
# webhook that feeds bounces/complaints into send_guard.
from sincor2.blueprints.proofs import proofs_bp as _proofs_bp
from sincor2.blueprints.email_events import email_events_bp as _email_events_bp

app.register_blueprint(_proofs_bp)
app.register_blueprint(_email_events_bp)

# Partner-program signup portal: GET /partners is the public application
# page and POST /api/partners/apply deposits applications into Postgres
# (partner_applications, via sincor2.partner_applications). Public by
# design — the form IS the signup surface; validation lives in the
# blueprint and the endpoint answers 503 rather than faking receipt
# when no database store is available.
from sincor2.blueprints.partners import partners_bp as _partners_bp

app.register_blueprint(_partners_bp)

# Partner-program mechanism (Dec 27, 2026): verification approval,
# referral splits, payouts, the append-only accountability ledger, the
# partner statement view, and admin reconciliation. See
# sincor2.partner_program and sincor2.partner_ledger.
from sincor2.blueprints.partner_program import (
    partner_program_bp as _partner_program_bp,
)

app.register_blueprint(_partner_program_bp)

from sincor2.mvp_blueprints import register_mvp_blueprints
register_mvp_blueprints(app)


@app.errorhandler(404)
def not_found(error):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Not found', 'status': 404}), 404
    lowered = request.path.lower()
    if lowered != request.path:
        try:
            adapter = app.url_map.bind('')
            endpoint, _args = adapter.match(lowered)
            if endpoint:
                target = lowered
                if request.query_string:
                    target += '?' + request.query_string.decode('utf-8', 'ignore')
                return redirect(target, code=301)
        except Exception:
            pass
    return render_template('error.html', code=404, title='Page Not Found',
                           message="The page you're looking for doesn't exist or has been moved."), 404


@app.errorhandler(500)
def server_error(error):
    logger.error('[500] %s: %s', request.path, error)
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error', 'status': 500}), 500
    return render_template('error.html', code=500, title='Server Error',
                           message='Something went wrong on our end. Please try again later.'), 500


@app.errorhandler(413)
def request_too_large(error):
    return jsonify({'error': 'Request too large (max 1MB)'}), 413


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_ENV') == 'development' and not os.environ.get('RAILWAY_ENVIRONMENT')
    app.run(host='0.0.0.0', port=port, debug=debug)
