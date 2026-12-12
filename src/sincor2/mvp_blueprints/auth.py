"""Login, OAuth, onboarding, profile.

Extracted from mvp_app so the gunicorn entry stays the app factory.
Helpers and Flask `app` live in sincor2.mvp_app; this module binds them
after that module has finished constructing the application object.
"""
from __future__ import annotations

from flask import Blueprint
from werkzeug.wrappers import Response as _HttpResponse

bp = Blueprint("mvp_auth", __name__)


def _bind_mvp():
    import sincor2.mvp_app as mvp
    g = globals()
    for key, value in vars(mvp).items():
        if key.startswith("__") or key in {"bp", "_bind_mvp"}:
            continue
        g[key] = value


_bind_mvp()


@bp.route('/api/auth/login', methods=['POST'])
@credential_rate_limits(limiter)  # Brute-force protection (P2-A3): stacked IP + account limits
def login():
    """
    Admin login endpoint. Validates credentials against ADMIN_USERNAME / ADMIN_PASSWORD
    environment variables. Accepts `username` (preferred) or `email` as the identity field.
    Returns a signed JWT on success.
    """
    if not _admin_username() or not _admin_password():
        logger.error('[AUTH] ADMIN_USERNAME or ADMIN_PASSWORD not configured')
        return jsonify({'error': 'Authentication not configured on this server'}), 503

    data = request.get_json(silent=True) or {}
    username = sanitize_string(
        str(
            data.get('username')
            or data.get('email')
            or data.get('identifier')
            or data.get('user')
            or ''
        ),
        max_length=254,
    ).strip()
    password = data.get('password', '')

    if not username or not password:
        return jsonify({'error': 'username and password required'}), 400

    if not _admin_credentials_match(username, password):
        logger.warning(f'[AUTH] Failed login attempt for: {username} from {request.remote_addr}')
        note_login_failure(username)  # progressive backoff (P2-A3)
        return jsonify({'error': 'Invalid credentials'}), 401

    note_login_success(username)
    identity = _admin_username()
    access_token = create_access_token(identity=identity, additional_claims={'role': 'admin'})
    logger.info(f'[AUTH] Successful login: {identity}')
    return jsonify({
        'access_token': access_token,
        'user': {
            'username': identity,
            'email': username if '@' in username else identity,
            'role': 'admin',
        },
        'expires_in': 86400
    }), 200


@bp.route('/api/protected', methods=['GET'])
@jwt_required()
def protected():
    """Protected endpoint that requires a valid JWT token."""
    user_identity = get_jwt_identity()
    return jsonify({
        'message': 'You have access to protected data',
        'user': user_identity,
        'timestamp': datetime.utcnow().isoformat()
    }), 200


# ============================================================================
# BUY / PAYMENT ENDPOINTS
# ============================================================================

# Product pricing � server-side validation of amounts
PRODUCT_PRICES = {
    'Starter': 297,
    'Professional': 997,
    'Enterprise': 2997,
}


@bp.route('/signup', methods=['GET'])
def signup_page():
    """Render signup page."""
    err_key = request.args.get('error', '')
    return render_template(
        'signup.html',
        oauth_error=OAUTH_ERROR_MESSAGES.get(err_key, ''),
        oauth_google=_oauth_provider_ready('google'),
        oauth_github=_oauth_provider_ready('github'),
    )


# ── OAuth Routes ────────────────────────────────────────────────────────────
@bp.route('/api/auth/oauth-status', methods=['GET'])
def oauth_status():
    """Report which OAuth providers are configured (no secrets)."""
    return jsonify({
        'available': OAUTH_AVAILABLE,
        'google': _oauth_provider_ready('google'),
        'github': _oauth_provider_ready('github'),
        'redirect_base': OAUTH_REDIRECT_BASE or None,
    }), 200


def _validated_provider_redirect(response):
    """Return a FRESH redirect built from a provider start response, or None.

    Re-check 2026-12-11 seat 2 LOW: the previous guard read the overridable
    ``status_code`` property and returned the provider Response verbatim, so
    a Response subclass spoofing ``status_code`` to 302 while its real
    status was 500 passed the guard and emitted the 500 with its body.
    Never trust the object: require an exact-int status_code, cross-check
    it against the parsed ``status`` string, require a Location header,
    and emit our own redirect (own status line, own empty body) to that
    Location. A spoofed object can then at most supply a Location — the
    same provider-trust bound as a genuine 3xx — never a status or a body.

    Re-check 2026-12-11 ~04:09 CST seat 1 LOW-1: the range check also
    passed non-redirect 3xx codes (300/304/305), which browsers do not
    follow as redirects (304 is a cache response) and would strand the
    user. Only genuine redirect codes are accepted.
    """
    if not isinstance(response, _HttpResponse):
        return None
    code = response.status_code
    if type(code) is not int or code not in (301, 302, 303, 307, 308):
        return None
    try:
        status_code = int(str(response.status).split(' ', 1)[0])
    except Exception:
        return None
    if status_code != code:
        return None
    location = response.headers.get('Location') if response.headers else None
    if not location:
        return None
    # Whitespace-only Location is truthy but Werkzeug strips it to an
    # empty header, which browsers treat as a self-redirect (re-check
    # 2026-12-11 ~06:09 CST seat 2 LOW-1). Fail closed instead.
    # Re-check 2026-12-11 ~10:09 CST seat 3 LOW-1: str.strip() does not
    # remove NUL / zero-width / BOM characters, so an invisible-only
    # Location slipped that check the same way. Reject a Location with
    # no visible character at all.
    _invisible = frozenset('\x00​‌‍⁠﻿')
    # Named blank fillers whose Unicode category is Lo/So, so the
    # category test below cannot catch them (re-check 2026-12-11
    # ~11:09 CST seat 2 LOW-1): Hangul choseong/jungseong fillers,
    # Hangul filler, halfwidth Hangul filler, Braille pattern blank.
    _blank_fillers = frozenset('\u115f\u1160\u3164\uffa0\u2800\ufffc\U0001d159')
    import unicodedata

    def _no_visible(c):
        # Whitespace, the enumerated invisibles, control/format chars
        # (Cc/Cf/Zl/Zp), and combining-only marks (Mn/Me) render nothing
        # on their own (re-check 2026-12-11 ~10:17 CST seat 4 LOW-2: an
        # enumerated list alone missed LRM/RLM/ALM, soft hyphen, CGJ,
        # variation selectors, ...).
        # Re-check 2026-12-11 ~12:09 CST seats 1+2 LOW-1: unassigned and
        # private-use codepoints (Cn/Co) and spacing combining marks (Mc)
        # also render as blank/.notdef on their own, and the So blanks
        # U+FFFC / U+1D159 slipped the category test — all are now in the
        # no-visible set (Cn/Co/Mc by category, the So pair enumerated).
        return (
            c.isspace()
            or c in _invisible
            or c in _blank_fillers
            or unicodedata.category(c)
            in ('Cc', 'Cf', 'Cn', 'Co', 'Mc', 'Mn', 'Me', 'Zl', 'Zp')
        )

    if all(_no_visible(c) for c in str(location)):
        return None
    # A Location that STARTS with an invisible character is mangled by
    # Werkzeug into a percent-encoded relative path even when a real URL
    # follows it (re-check 2026-12-11 ~12:09 CST seat 1 LOW-2) — a genuine
    # provider redirect never begins with an invisible. Fail closed.
    if _no_visible(str(location)[0]):
        return None
    fresh = redirect(location, code=code)
    # Validate the EMITTED Location, not only the input string
    # (re-check 2026-12-11 ~11:09 CST seat 2 LOW-2): punctuation-only
    # Locations such as "?", "#" and "//" contain visible characters
    # but Werkzeug normalizes them to an EMPTY Location header — the
    # self-redirect stranding this guard exists to prevent.
    emitted = fresh.headers.get('Location') if fresh.headers else None
    if not emitted or not str(emitted).strip():
        return None
    # "?", "#" and "//" survive the header check above as non-empty
    # strings, but carry no scheme, host or path — there is nowhere to
    # go, and the WSGI layer drops them to an empty Location. Require
    # at least one real destination component.
    # Re-check 2026-12-11 ~12:09 CST seats 1+2 LOW-2/LOW-3: a path of
    # pure punctuation or dot-segments (".", "..", "%", "\\", ...) also
    # satisfied that test, and non-http(s) schemes (javascript:, data:,
    # file:, ftp:), scheme-relative "//host" targets and userinfo host
    # spoofs passed verbatim. A genuine provider start redirect is an
    # absolute http(s) URL with a host and no userinfo, or a relative
    # reference whose decoded path names something (an alphanumeric, or
    # the root "/" itself). Everything else fails closed.
    from urllib.parse import unquote, urlsplit

    try:
        _parts = urlsplit(str(emitted))
    except Exception:
        return None
    if _parts.scheme:
        if _parts.scheme not in ('http', 'https') or not _parts.netloc:
            return None
        if '@' in _parts.netloc:
            return None
        # Re-check 2026-12-11 ~15:09 CST seat B LOW: an invalid port
        # (non-numeric or out of range) passes urlsplit but makes
        # Werkzeug raise ValueError at WSGI send time — after the view
        # returns, outside the routes' try/except — crashing the
        # response instead of failing closed. Force the parse here.
        try:
            _parts.port
        except Exception:
            return None
        # Re-check 2026-12-11 ~15:16 CST seats C+D LOW: the hostname
        # side of the same bug — empty hosts ("https://:443/x"),
        # empty or over-long IDNA labels ("https://./x",
        # "https://provider..example/x", a 64-char label) pass
        # urlsplit, then Werkzeug's iri_to_uri raises UnicodeError at
        # send time; and a percent-encoded netloc
        # ("https://evil.example%2f/x") is not a valid WHATWG host at
        # all, stranding the browser. Require a real hostname, no
        # percent-encoding in the netloc (no genuine provider host
        # needs it), and force the IDNA encoding here.
        if '%' in _parts.netloc or not _parts.hostname:
            return None
        try:
            _parts.hostname.encode('idna')
        except Exception:
            return None
        # Re-check 2026-12-11 ~17:09 CST seats 1+2 LOW-1: a bracketed
        # netloc must be a real IPv6 literal. RFC 3986 IPvFuture forms
        # ("[v1.fe80]") are not WHATWG hosts: urlsplit strips their
        # brackets into a colon-free hostname, so they fell through to
        # the domain checks and were emitted WITHOUT brackets — a
        # different host than the one validated, and one browsers
        # reject outright. Validate the literal itself.
        if _parts.netloc.startswith('['):
            import ipaddress

            try:
                ipaddress.IPv6Address(_parts.hostname)
            except Exception:
                return None
        # Re-check 2026-12-11 ~15:21 CST seat E LOW-1/LOW-2: Python's
        # idna codec passes pure-ASCII labels unchecked, so hosts with
        # WHATWG-forbidden domain code points (C0 controls, space,
        # # % / : < > ? @ [ \ ] ^ |, DEL) or all-numeric dotted forms
        # that fail WHATWG IPv4 parsing ("999.999.999.999",
        # "example.123") passed verbatim and stranded the browser on
        # an invalid URL; and a backslash in the netloc is a parser
        # differential (WHATWG treats "\" as an authority delimiter,
        # so the browser lands on a different host than the one
        # validated). Reject all three shapes.
        _host = _parts.hostname
        if '\\' in _parts.netloc:
            return None
        # IPv6 literals are exempt from the domain checks below (their
        # hostname form legitimately contains ':'); urlsplit's bracket
        # parsing plus the port check above bound them. Every other
        # host is checked in its IDNA-encoded wire form, because
        # nameprep mapping at send time can INSERT forbidden ASCII
        # into the emitted host (U+3000 -> space, U+FF3B -> "[",
        # U+FF05 -> "%") that the raw hostname does not contain
        # (re-check 2026-12-11 ~15:24 CST seat F LOW-3).
        if ':' not in _host:
            try:
                _wire_host = _host.encode('idna').decode('ascii')
            except Exception:
                return None
            # Re-check 2026-12-11 ~17:09 CST seat 2 LOW-2: the idna
            # codec enforces the 63-char per-label limit but not the
            # 253-char total domain length WHATWG/DNS enforce; an
            # over-long host passed verbatim and stranded the browser
            # on an unresolvable name.
            if len(_wire_host) > 253:
                return None
            if any(
                ord(c) <= 0x1F or ord(c) == 0x7F or c in ' #%/:<>?@[\\]^|'
                for c in _wire_host
            ):
                return None

            def _ipv4_number(s):
                # WHATWG IPv4 number: hex (0x.., empty rest = 0),
                # octal (leading 0, digits 0-7 only), or decimal.
                # Returns the value, or None if not a valid number.
                if not s:
                    return None
                if s.lower().startswith('0x'):
                    rest = s[2:]
                    if rest == '':
                        return 0
                    # Explicit charset first: Python int() also
                    # accepts a leading +/- and PEP 515 underscores,
                    # none of which are WHATWG hex digits
                    # (re-check 2026-12-11 ~15:27 CST seat G LOW-1).
                    if not all(c in '0123456789abcdefABCDEF' for c in rest):
                        return None
                    return int(rest, 16)
                if len(s) > 1 and s[0] == '0':
                    rest = s[1:]
                    if all(c in '01234567' for c in rest):
                        return int(rest, 8) if rest else 0
                    return None
                if s.isdigit():
                    return int(s, 10)
                return None

            def _looks_numeric(s):
                # WHATWG "ends in a number" test: all-decimal, or any
                # 0x-prefixed label (its rest is validated, and
                # rejected when non-hex, by _ipv4_number).
                # "08"/"09" ARE numeric by this test (all digits) even
                # though they then FAIL octal parsing — both shapes
                # must route into IPv4 validation, which rejects them
                # (re-check 2026-12-11 ~15:24 CST seat F LOW-2).
                if s.isdigit():
                    return True
                if s.lower().startswith('0x'):
                    # Any 0x-prefixed final label routes into IPv4
                    # validation regardless of the rest charset, so
                    # lenient-parser shapes like "0x7f_1" are rejected
                    # by _ipv4_number instead of escaping as a domain
                    # label (re-check 2026-12-11 ~19:12 CST seat 1
                    # LOW-1; the multi-piece form was already caught).
                    return True
                return False

            _labels = _wire_host.split('.')
            if _labels and _labels[-1] == '':
                _labels.pop()
            if _labels and _looks_numeric(_labels[-1]):
                # Ends in a number: WHATWG forces IPv4 validation on
                # the whole host. Only a valid 1-4 piece IPv4 form
                # may pass.
                if not 1 <= len(_labels) <= 4:
                    return None
                _nums = [_ipv4_number(p) for p in _labels]
                if any(n is None for n in _nums):
                    return None
                if any(n > 255 for n in _nums[:-1]):
                    return None
                if _nums[-1] >= 256 ** (5 - len(_nums)):
                    return None
    elif _parts.netloc:
        return None
    else:
        _path = unquote(_parts.path)
        if _path != '/' and not any(c.isalnum() for c in _path):
            return None
        # Re-check 2026-12-11 ~15:09 CST seat B HIGH / seat A LOW-1:
        # a leading run of slashes or backslashes is scheme-relative
        # in disguise. urlsplit puts "////evil.example/phish" in the
        # path (netloc empty), and Werkzeug's iri_to_uri collapses the
        # slash run by two at send time, so the WIRE Location becomes
        # "//evil.example/phish" — a cross-origin open redirect.
        # Browsers likewise treat backslashes as slashes for special
        # schemes. A genuine relative reference never starts with two
        # separator characters. Fail closed.
        if _path.replace('\\', '/').startswith('//'):
            return None
    # Belt-and-braces on the emitted value itself: no accepted
    # Location may begin with a scheme-relative separator run.
    if str(emitted).replace('\\', '/').startswith('//'):
        return None
    return fresh


@bp.route('/auth/google')
def auth_google():
    """Redirect to Google OAuth."""
    try:
        if not _oauth_provider_ready('google'):
            return redirect('/signup?error=oauth_unavailable')
        redirect_uri = _oauth_redirect_uri('mvp_auth.auth_google_callback')
        response = oauth.google.authorize_redirect(redirect_uri)
        validated = _validated_provider_redirect(response)
        if validated is None:
            # A provider returning None/bool/int instead of raising would
            # escape this guard: Flask rejects an invalid view return with
            # a 500 raised outside the try. A Response carrying a non-3xx
            # status (e.g. a 500 with a provider-controlled body) is just
            # as much a start failure — authorize_redirect's contract is a
            # redirect to the provider. Treat both as a start failure.
            # (flask.Response subclasses werkzeug's Response, so this one
            # check covers both.) Log type/status only, never the body.
            logger.error(
                '[OAUTH] Google start error: provider returned invalid response %r status %r',
                type(response),
                getattr(response, 'status_code', None),
            )
            return redirect('/signup?error=oauth_failed')
        return validated
    except Exception as e:
        logger.error('[OAUTH] Google start error: %s', e, exc_info=True)
        return redirect('/signup?error=oauth_failed')


@bp.route('/auth/google/callback')
def auth_google_callback():
    """Handle Google OAuth callback."""
    try:
        if not _oauth_provider_ready('google'):
            return redirect('/signup?error=oauth_unavailable')
        token = oauth.google.authorize_access_token()
        user_info = _google_userinfo(token)
        email = (user_info.get('email') or '').strip()
        name = (user_info.get('name') or email.split('@')[0]).strip()
        if not email:
            return redirect('/signup?error=no_email')
        # AUDIT P1 finding 4: never link an account on an unverified email
        # claim. Google asserts email_verified; refuse the link otherwise.
        if not user_info.get('email_verified'):
            logger.warning('[OAUTH] Google login refused: unverified email claim')
            return redirect('/signup?error=email_unverified')
        return _oauth_finish_login(email, name, 'Google')
    except Exception as e:
        logger.error('[OAUTH] Google callback error: %s', e, exc_info=True)
        return redirect('/signup?error=oauth_failed')


@bp.route('/auth/github')
def auth_github():
    """Redirect to GitHub OAuth."""
    try:
        if not _oauth_provider_ready('github'):
            return redirect('/signup?error=oauth_unavailable')
        redirect_uri = _oauth_redirect_uri('mvp_auth.auth_github_callback')
        response = oauth.github.authorize_redirect(redirect_uri)
        validated = _validated_provider_redirect(response)
        if validated is None:
            # See auth_google: an invalid return escapes the guard and
            # Flask turns it into a 500 outside the try; a non-3xx Response
            # is likewise a start failure, not a provider redirect.
            logger.error(
                '[OAUTH] GitHub start error: provider returned invalid response %r status %r',
                type(response),
                getattr(response, 'status_code', None),
            )
            return redirect('/signup?error=oauth_failed')
        return validated
    except Exception as e:
        logger.error('[OAUTH] GitHub start error: %s', e, exc_info=True)
        return redirect('/signup?error=oauth_failed')


@bp.route('/auth/github/callback')
def auth_github_callback():
    """Handle GitHub OAuth callback."""
    try:
        if not _oauth_provider_ready('github'):
            return redirect('/signup?error=oauth_unavailable')
        oauth.github.authorize_access_token()
        resp = oauth.github.get('user')
        if not resp.ok:
            logger.error('[OAUTH] GitHub /user failed: %s', resp.status_code)
            return redirect('/signup?error=oauth_failed')
        user_info = resp.json()
        public_email = (user_info.get('email') or '').strip()
        # AUDIT P1 finding 4: only a provider-verified email may be linked.
        # The /user payload carries no verified flag, so the public email is
        # accepted only if it appears in the verified /user/emails list.
        entries = _github_email_entries()
        verified = {
            (e.get('email') or '').strip().lower()
            for e in entries if e.get('verified') and e.get('email')
        }
        email = public_email if public_email and public_email.lower() in verified else ''
        if not email:
            email = _github_primary_email(verified_only=True, _entries=entries)
        if not email:
            logger.warning('[OAUTH] GitHub login refused: no verified email')
            return redirect('/signup?error=email_unverified')
        name = (user_info.get('name') or user_info.get('login') or '').strip()
        return _oauth_finish_login(email, name, 'GitHub')
    except Exception as e:
        logger.error('[OAUTH] GitHub callback error: %s', e, exc_info=True)
        return redirect('/signup?error=oauth_failed')


@bp.route('/auth/logout')
def auth_logout():
    """Clear session and JWT cookie."""
    session.clear()
    resp = make_response(redirect('/'))
    resp.delete_cookie('access_token')
    return resp


@bp.route('/onboarding', methods=['GET'])
def onboarding_page():
    """Customer intake form — shown after signup/payment."""
    import secrets
    email = request.args.get('email', '')
    order_id = request.args.get('order_id', '')
    # Simple CSRF token via session
    csrf = secrets.token_hex(32)
    from flask import session
    session['csrf_token'] = csrf
    return render_template('onboarding.html', email=email, order_id=order_id,
                           csrf_token=csrf, is_admin=_is_admin_session())


# ── Email-OTP verification for onboarding writes (audit P1 finding 5) ───────
# No standalone OTP system existed in the repo; the challenge flow below is
# built on the existing email-sending infrastructure (sincor2.email_sender)
# rather than inventing a parallel one. Anonymous visitors cannot write
# profile/consent rows without proving control of the email address via a
# single-use, expiring code.
OTP_TTL_SECONDS = 15 * 60
OTP_MAX_ATTEMPTS = 5


def _ensure_onboarding_proof_schema(db) -> None:
    """Create the verification-challenge table and consent-proof columns."""
    db.execute('''CREATE TABLE IF NOT EXISTS email_verification_challenges (
        challenge_id TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        purpose TEXT NOT NULL DEFAULT 'onboarding',
        expires_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        used INTEGER NOT NULL DEFAULT 0,
        ip_hash TEXT,
        created_at TEXT NOT NULL
    )''')
    cols = {row[1] for row in db.execute('PRAGMA table_info(customer_profiles)').fetchall()}
    for col in ('consent_proof_ref', 'consent_actor', 'consent_purpose'):
        if col not in cols:
            db.execute(f'ALTER TABLE customer_profiles ADD COLUMN {col} TEXT')
    db.commit()


def _hash_otp(code: str) -> str:
    import hashlib
    import secrets
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', code.encode('utf-8'), salt.encode('utf-8'), 120_000).hex()
    return f'{salt}${digest}'


def _otp_matches(code: str, stored: str) -> bool:
    import hashlib
    import hmac
    try:
        salt, digest = stored.split('$', 1)
    except ValueError:
        return False
    check = hashlib.pbkdf2_hmac('sha256', code.encode('utf-8'), salt.encode('utf-8'), 120_000).hex()
    return hmac.compare_digest(check, digest)


@bp.route('/api/onboarding/challenge', methods=['POST'])
@limiter.limit('5 per hour')
def onboarding_challenge():
    """Issue a single-use email verification code for onboarding.

    Fail-closed: if email delivery is unavailable (stub mode), no challenge
    is issued — the code could never reach the address owner.
    """
    import hashlib
    import secrets
    from datetime import timedelta
    data = request.get_json(silent=True) or {}
    email = validate_email(data.get('email', ''))
    if not email:
        return jsonify({'error': 'A valid email address is required'}), 400

    sender = email_sender
    if sender is None or getattr(sender, 'mode', 'stub') == 'stub':
        logger.error('[ONBOARDING] Challenge refused: email delivery not configured')
        return jsonify({'error': 'Email verification is unavailable right now. Please try again later.'}), 503

    code = f'{secrets.randbelow(1_000_000):06d}'
    challenge_id = 'otp_' + secrets.token_urlsafe(18)
    now = datetime.now(timezone.utc)
    raw_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    ip_hash = hashlib.sha256(raw_ip.encode()).hexdigest()[:16] if raw_ip else ''

    db = get_db()
    _ensure_onboarding_proof_schema(db)
    db.execute(
        '''INSERT INTO email_verification_challenges
           (challenge_id, email, code_hash, purpose, expires_at, attempts, used, ip_hash, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)''',
        (challenge_id, email, _hash_otp(code), 'onboarding',
         (now + timedelta(seconds=OTP_TTL_SECONDS)).isoformat(), 0, 0, ip_hash,
         now.isoformat()),
    )
    db.commit()

    result = sender.send_email(
        to_email=email,
        to_name=email.split('@')[0],
        subject='Your SINCOR verification code',
        html_content=(
            f'<p>Your SINCOR verification code is:</p>'
            f'<h2 style="letter-spacing:4px">{code}</h2>'
            f'<p>It expires in 15 minutes. If you did not request this, ignore this email.</p>'
        ),
        text_content=f'Your SINCOR verification code is: {code} (expires in 15 minutes).',
        metadata={'purpose': 'onboarding'},
    )
    if not isinstance(result, dict) or result.get('status') != 'sent':
        logger.error('[ONBOARDING] Challenge email failed for %s: %s', email, result)
        db.execute('DELETE FROM email_verification_challenges WHERE challenge_id=?', (challenge_id,))
        db.commit()
        return jsonify({'error': 'Could not send the verification email. Please try again later.'}), 503

    logger.info('[ONBOARDING] Challenge issued: %s for %s', challenge_id, email)
    return jsonify({'status': 'sent', 'challenge_id': challenge_id,
                    'expires_in': OTP_TTL_SECONDS}), 200


def _verify_onboarding_proof(data: dict, email: str):
    """Return (proof_ref, actor) or None.

    Proof of email control is required for every onboarding write unless the
    caller is an authenticated admin (operational override, recorded as such).
    """
    if _is_admin_session():
        return ('admin-console', 'admin:' + (_admin_username() or 'admin'))
    challenge_id = str(data.get('challenge_id') or '')
    code = str(data.get('otp') or data.get('code') or '').strip()
    if not challenge_id or not code:
        return None
    db = get_db()
    _ensure_onboarding_proof_schema(db)
    row = db.execute(
        'SELECT email, code_hash, expires_at, attempts, used FROM email_verification_challenges WHERE challenge_id=?',
        (challenge_id,),
    ).fetchone()
    if not row:
        return None
    row_email, code_hash, expires_at, attempts, used = row[0], row[1], row[2], row[3], row[4]
    if used or str(row_email).lower() != email.lower():
        return None
    try:
        expired = datetime.now(timezone.utc) >= datetime.fromisoformat(expires_at)
    except Exception:
        expired = True
    if expired:
        return None
    if (attempts or 0) >= OTP_MAX_ATTEMPTS:
        logger.warning('[ONBOARDING] Challenge attempts exhausted: %s', challenge_id)
        return None
    if not _otp_matches(code, code_hash):
        db.execute(
            'UPDATE email_verification_challenges SET attempts=attempts+1 WHERE challenge_id=?',
            (challenge_id,),
        )
        db.commit()
        logger.warning('[ONBOARDING] Wrong OTP attempt for challenge %s', challenge_id)
        return None
    db.execute(
        'UPDATE email_verification_challenges SET used=1 WHERE challenge_id=?',
        (challenge_id,),
    )
    db.commit()
    return (challenge_id, email)


@bp.route('/api/onboarding', methods=['POST'])
@limiter.limit('10 per hour')
def submit_onboarding():
    """Securely save customer profile. GDPR/CCPA compliant."""
    import hashlib
    import secrets
    from flask import session

    data = request.get_json(silent=True) or {}

    # CSRF check
    csrf_token = data.get('csrf_token', '')
    if not csrf_token or csrf_token != session.get('csrf_token', ''):
        return jsonify({'error': 'Invalid request'}), 403

    # Input sanitization
    def clean(v, maxlen=200):
        if not isinstance(v, str):
            return ''
        return re.sub(r'[<>"\']', '', v.strip())[:maxlen]

    email = clean(data.get('email', ''), 254)
    first_name = clean(data.get('first_name', ''), 50)
    last_name = clean(data.get('last_name', ''), 50)
    company_name = clean(data.get('company_name', ''), 100)
    industry = clean(data.get('industry', ''), 100)
    team_size = clean(data.get('team_size', ''), 50)
    primary_use_case = clean(data.get('primary_use_case', ''), 100)
    growth_challenge = clean(data.get('growth_challenge', ''), 500)
    revenue_target = clean(data.get('revenue_target', ''), 50)
    consent = bool(data.get('consent_data'))

    if not all([first_name, last_name, company_name, industry, team_size, primary_use_case]):
        return jsonify({'error': 'Please fill in all required fields'}), 400

    if not consent:
        return jsonify({'error': 'You must agree to the Terms of Service'}), 400

    # AUDIT P1 finding 5: onboarding writes require proof of control of the
    # email address (single-use OTP challenge) — anonymous visitors cannot
    # write profile/consent rows. Admins may act on behalf (recorded).
    email = (validate_email(email) or '').lower()
    if not email:
        return jsonify({'error': 'A valid email address is required'}), 400
    proof = _verify_onboarding_proof(data, email)
    if not proof:
        logger.warning('[ONBOARDING] Refused write without email proof for %s', email)
        return jsonify({'error': 'Verify your email address before completing onboarding.'}), 403
    proof_ref, proof_actor = proof

    # Hash IP for fraud detection (never store raw IP)
    raw_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    ip_hash = hashlib.sha256(raw_ip.encode()).hexdigest()[:16] if raw_ip else ''

    profile_id = 'prof_' + secrets.token_urlsafe(16)
    now = datetime.now(timezone.utc).isoformat()

    db = get_db()
    _ensure_onboarding_proof_schema(db)
    try:
        # Upsert by email — consent stored with proof reference, actor,
        # timestamp, and purpose (GDPR/CCPA evidence).
        existing = db.execute('SELECT profile_id FROM customer_profiles WHERE email=?', (email,)).fetchone()
        if existing:
            db.execute('''UPDATE customer_profiles SET
                first_name=?, last_name=?, company_name=?, industry=?, team_size=?,
                primary_use_case=?, growth_challenge=?, revenue_target=?,
                consent_given=?, consent_timestamp=?, consent_proof_ref=?,
                consent_actor=?, consent_purpose=?, ip_hash=?, updated_at=?
                WHERE email=?''',
                (first_name, last_name, company_name, industry, team_size,
                 primary_use_case, growth_challenge, revenue_target,
                 1, now, proof_ref, proof_actor, 'onboarding',
                 ip_hash, now, email))
            profile_id = existing[0]
        else:
            db.execute('''INSERT INTO customer_profiles
                (profile_id, email, first_name, last_name, company_name, industry,
                 team_size, primary_use_case, growth_challenge, revenue_target,
                 consent_given, consent_timestamp, consent_proof_ref,
                 consent_actor, consent_purpose, ip_hash, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?)''',
                (profile_id, email, first_name, last_name, company_name, industry,
                 team_size, primary_use_case, growth_challenge, revenue_target,
                 now, proof_ref, proof_actor, 'onboarding',
                 ip_hash, now, now))
        db.commit()
        logger.info('[ONBOARDING] Profile saved: %s proof=%s actor=%s', profile_id, proof_ref, proof_actor)
        session.pop('csrf_token', None)  # Consume token

        # Send personalized welcome email if email_sender available
        order_id_ref = clean(data.get('order_id', ''), 100)
        if email_sender and email:
            try:
                email_sender.send_welcome_email(
                    customer_email=email,
                    customer_name=f'{first_name} {last_name}'.strip(),
                    company_name=company_name,
                    use_case=primary_use_case,
                    order_id=order_id_ref
                )
                logger.info(f'[ONBOARDING] Welcome email sent to {email}')
            except Exception as e:
                logger.warning(f'[ONBOARDING] Welcome email failed: {e}')

        return jsonify({'status': 'ok', 'profile_id': profile_id,
                        'redirect': f'/thank-you/{order_id_ref}' if order_id_ref else '/dashboard'})
    except Exception as e:
        logger.error(f'[ONBOARDING] DB error: {e}')
        return jsonify({'error': 'Server error, please try again'}), 500


@bp.route('/api/profile', methods=['GET'])
@jwt_required()
def get_profile():
    """Return logged-in user profile data."""
    email = get_jwt_identity()
    db = get_db()
    row = db.execute(
        'SELECT first_name, last_name, company_name, industry, team_size, primary_use_case, created_at FROM customer_profiles WHERE email=?',
        (email,)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Profile not found'}), 404
    return jsonify({
        'first_name': row[0], 'last_name': row[1], 'company_name': row[2],
        'industry': row[3], 'team_size': row[4], 'primary_use_case': row[5],
        'member_since': row[6]
    })


@bp.route('/api/profile/delete', methods=['DELETE'])
@jwt_required()
@limiter.limit('3 per day')
def delete_profile():
    """GDPR right-to-erasure: permanently delete customer profile."""
    email = get_jwt_identity()
    db = get_db()
    db.execute('DELETE FROM customer_profiles WHERE email=?', (email,))
    db.commit()
    logger.info(f'[GDPR] Profile deleted for {email}')
    return jsonify({'status': 'deleted', 'message': 'Your data has been permanently removed.'})

