"""Checkout, x402, orders, crypto, PayPal.

Extracted from mvp_app so the gunicorn entry stays the app factory.
Helpers and Flask `app` live in sincor2.mvp_app; this module binds them
after that module has finished constructing the application object.
"""
from __future__ import annotations

import hashlib as _hashlib
import threading as _threading

from flask import Blueprint

bp = Blueprint("mvp_billing", __name__)


def _bind_mvp():
    import sincor2.mvp_app as mvp
    g = globals()
    for key, value in vars(mvp).items():
        if key.startswith("__") or key in {"bp", "_bind_mvp"}:
            continue
        g[key] = value


# B4: canonical paid/active order states. The single source of truth is
# sincor2.mvp_app._PAID_STATUSES, bound into this namespace by _bind_mvp()
# (called below). Vault materials are served ONLY for orders whose canonical
# record carries one of these states. Anything else (pending, failed,
# refunded, expired, complete-without-payment) is denied — the check re-reads
# the order row on every request; client-supplied flags and cached statuses
# are never trusted.
#
# NOTE: _VAULT_PAID_STATUSES is defined AFTER the _bind_mvp() call below,
# because the binding populates _PAID_STATUSES.


def _order_is_paid(order) -> bool:
    """B4: is this order record canonically paid/active?"""
    try:
        status = order["payment_status"] if not isinstance(order, dict) \
            else order.get("payment_status")
    except Exception:
        status = ""
    return str(status or "").strip().lower() in _VAULT_PAID_STATUSES


def _vault_denied_response(order) -> tuple:
    """B4: denial response for an order that exists but is not paid."""
    status = str((order["payment_status"] if not isinstance(order, dict)
                  else order.get("payment_status")) or "").strip().lower()
    if status == "pending":
        return render_template(
            'error.html', code=402, title='Payment Pending',
            message="Your payment has not completed yet. Once it is confirmed, "
                    "your training materials will be available here."), 402
    logger.warning('[VAULT] denied vault access for unpaid order: %s (status=%s)',
                   order["order_id"] if not isinstance(order, dict) else order.get("order_id"),
                   status or "unknown")
    return render_template(
        'error.html', code=403, title='Access Denied',
        message="This order is not in a paid state, so training materials "
                "cannot be served. Please contact support if you believe this "
                "is an error."), 403


_bind_mvp()

# Bound above: mvp_app._PAID_STATUSES is now in this namespace.
_VAULT_PAID_STATUSES = frozenset(s.lower() for s in _PAID_STATUSES)


# ---------------------------------------------------------------------------
# Wave 1 agent hook — daily free ration + free peek for the 7 x402 skills
# ---------------------------------------------------------------------------
#: The 7 skill resources (config/x402_pricing.yaml) that carry the Wave 1
#: daily free ration and free peek. Other x402 resources are untouched.
X402_FREE_RATION_RESOURCES = frozenset({
    'web-search-read',
    'local-business-site-check',
    'market-data-read',
    'toa-micro-decision',
    'polymarket-whale-signal',
    'kya-trust-score',
    'wallet-sanctions-screen',
})

#: Canonical sample payloads for the x402 handlers that run cheaply and
#: synchronously in-process. toa-micro-decision is deterministic local
#: compute; kya-trust-score is a local registry read (an unknown agent is
#: an honest real result). The other five handlers need a live external
#: read (web fetch, Chainlink round, OFAC snapshot freshness, whale
#: feed), so their peeks return labelled metadata — never a fake sample.
_X402_PEEK_SAMPLE_PAYLOADS = {
    'toa-micro-decision': {
        'decision_id': 'wave1-peek-sample',
        'options': [
            {'id': 'a', 'label': 'Option A', 'signals': [1.0, 2.0, 3.0, 4.0]},
            {'id': 'b', 'label': 'Option B', 'signals': [4.0, 3.0, 2.0, 1.0]},
        ],
    },
    'kya-trust-score': {'agent_id': 'wave1-peek-unknown-agent'},
}


def _x402_token_payer_wallet(token, resource_id):
    """Bound payer wallet for an access token, or None (read-only).

    A presented payment token is bound at challenge-bind time to the
    payer wallet that proved ownership by EIP-191 signature, so that
    wallet — not the source IP — is the token bearer's ration identity.
    Read-only SELECT through the x402 store's own connection helper;
    any failure (unknown token, store unavailable) yields None.
    """
    if not token:
        return None
    try:
        import sincor2.x402_payments as _x402

        with _x402._conn() as conn:
            row = conn.execute(
                "SELECT payer_wallet FROM x402_challenges "
                "WHERE access_token = :tok AND resource_id = :rid",
                {"tok": token, "rid": resource_id},
            ).fetchone()
        if row:
            wallet = validate_wallet(str(row[0] or ''))
            if wallet:
                return wallet.lower()
    except Exception:  # noqa: BLE001 - identity falls back gracefully
        return None
    return None


def _x402_free_identity(body, token=''):
    """Free-ration identity for this request (see sincor2.free_ration).

    Precedence: the bound payer wallet of a presented access token;
    else the wallet param (query ``wallet`` or body
    ``payer_wallet``/``wallet``) when present and well-formed; else
    ``agent:<agent_id>`` from query, body, or the ``X-Agent-Id``
    header; else ``ip:<remote_addr>``.
    """
    from sincor2.free_ration import abuse_client_ip, resolve_caller_identity

    body = body or {}
    wallet = validate_wallet(
        request.args.get('wallet', '')
        or body.get('payer_wallet', '')
        or body.get('wallet', '')
        or request.headers.get('X-Agent-Wallet', ''))
    agent_id = (
        request.args.get('agent_id', '')
        or body.get('agent_id', '')
        or request.headers.get('X-Agent-Id', ''))
    return resolve_caller_identity(
        wallet=wallet, agent_id=agent_id,
        ip=abuse_client_ip(request.remote_addr, environ=request.environ))


def _x402_peek_body(resource_id):
    """Free-peek body: real bounded sample where honestly possible, else
    the resource's live pricing metadata labelled as metadata."""
    from sincor2.free_ration import hook_payload, truncate_sample

    base = {'ok': True, 'resource': resource_id, 'free': True,
            'hook': hook_payload()}
    payload = _X402_PEEK_SAMPLE_PAYLOADS.get(resource_id)
    if payload is not None:
        status, body = 0, {}
        try:
            if resource_id == 'toa-micro-decision':
                from sincor2.toa_micro_decision import serve_toa_micro_decision
                status, body = serve_toa_micro_decision(dict(payload))
            elif resource_id == 'kya-trust-score':
                from sincor2.kya_trust_score import serve_kya_trust_score
                status, body = serve_kya_trust_score(dict(payload))
        except Exception:  # noqa: BLE001 - fall back to honest metadata
            status, body = 0, {}
        if status == 200:
            sample, truncated = truncate_sample(body)
            return {**base, 'sample': True, 'peek_kind': 'sample',
                    'label': 'Real sample output from this resource\'s '
                             'handler on a canonical sample input '
                             '(bounded).',
                    'truncated': truncated, 'result': sample}
    metadata = None
    try:
        from sincor2.x402_payments import get_resource
        metadata = get_resource(resource_id)
    except Exception:  # noqa: BLE001 - metadata is best-effort
        metadata = None
    return {**base, 'sample': False, 'peek_kind': 'metadata',
            'label': 'Metadata only — this resource\'s handler needs a '
                     'live external read, so there is no cheap '
                     'synchronous sample; this is its live metadata, '
                     'not a sample output.',
            'metadata': metadata or {'id': resource_id}}


def _x402_peek_response(resource_id):
    """No-auth, no-wallet free peek, rate-limited per IP per day."""
    if not X402_AVAILABLE:
        return jsonify({'error': 'x402_unavailable'}), 503
    from sincor2.free_ration import abuse_client_ip, daily_ration_tracker
    from sincor2.x402_payments import get_resource

    if resource_id not in X402_FREE_RATION_RESOURCES \
            and get_resource(resource_id) is None:
        return jsonify({'ok': False, 'error': 'unknown_resource'}), 404
    ip = abuse_client_ip(request.remote_addr, environ=request.environ)
    if not daily_ration_tracker.try_consume_peek(ip):
        return jsonify({'ok': False, 'error': 'peek_rate_limited',
                        'resource': resource_id,
                        'note': 'Free peek is rate-limited per IP per '
                                'day; paid and free-ration paths are '
                                'unaffected.'}), 429
    resp = jsonify(_x402_peek_body(resource_id))
    resp.headers['X-Free-Peek'] = 'true'
    return resp, 200


@bp.route('/buy', methods=['GET'])
def buy_page():
    """Platform checkout — USDC on Base (x402) with PayPal for fiat buyers."""
    # D2 item 6: buy.html is the rewired rail offer (10 /rail/pay links);
    # buy_tokens.html (0 rail links) was the legacy token page.
    return render_template('buy.html')


@bp.route('/buy-sinc', methods=['GET'])
def buy_sinc_page():
    """Legacy curve URL — retired."""
    return redirect('/buy', code=302)


# ============================================================================
# PAYMENT WEBHOOK - Called by Stripe after successful payment
# This is the CORE endpoint that triggers asset delivery
# ============================================================================

@bp.route('/api/platform/plans', methods=['GET'])
def platform_plans():
    """List SINC/AXM-priced platform plans with live spot quotes."""
    if not PLATFORM_PAYMENTS_AVAILABLE:
        return jsonify({'ok': False, 'error': 'platform_payments_unavailable'}), 503
    return jsonify({'ok': True, 'plans': platform_list_plans(), 'fiat_enabled': fiat_payments_enabled()})


@bp.route('/api/platform/checkout', methods=['POST'])
@limiter.limit("60 per hour")
def platform_checkout():
    """Create a SINC or AXM checkout quote."""
    if not PLATFORM_PAYMENTS_AVAILABLE:
        return jsonify({'ok': False, 'error': 'platform_payments_unavailable'}), 503
    data = request.get_json(silent=True) or {}
    plan_id = sanitize_string(data.get('plan_id', 'intel'), max_length=32)
    email = validate_email(data.get('customer_email', '')) or ''
    wallet = validate_wallet(data.get('payer_wallet', '')) or ''
    idem = sanitize_string(data.get('idempotency_key', ''), max_length=128)
    result = platform_create_checkout(
        plan_id,
        payer_wallet=wallet or '',
        customer_email=email,
        idempotency_key=idem,
    )
    if not result.get('ok'):
        code = 400 if result.get('error') != 'spot_price_unavailable' else 503
        return jsonify(result), code
    return jsonify(result), 201


@bp.route('/api/platform/verify', methods=['POST'])
@limiter.limit("60 per hour")
def platform_verify():
    """Verify ERC-20 payment to treasury and trigger fulfillment (post-finality).

    B1: a valid receipt alone never provisions. While the tx is below the
    confirmation-depth gate the order stays 'pending' (HTTP 202); provisioning
    (order completion, fulfillment, subscription) happens only once the
    checkout is 'finalized'.
    """
    if not PLATFORM_PAYMENTS_AVAILABLE:
        return jsonify({'ok': False, 'error': 'platform_payments_unavailable'}), 503
    data = request.get_json(silent=True) or {}
    # Loop re-check 2026-12-14 ~18:09 Seat 2 LOW: a non-object JSON
    # body (list / string / number / bool) survived the `or {}`
    # fallback and crashed on data.get with an unhandled 500. Any
    # non-dict body is treated as empty, like a missing body.
    if not isinstance(data, dict):
        data = {}
    payment_id = sanitize_string(data.get('payment_id', ''), max_length=64)
    tx_hash = sanitize_string(data.get('tx_hash', ''), max_length=66)
    email = validate_email(data.get('customer_email', '')) or ''
    wallet = validate_wallet(data.get('payer_wallet', '')) or ''
    # W-113: payer proof — the caller must sign the platform bind
    # message with the payer wallet (EIP-191 personal_sign); a bare
    # tx_hash no longer verifies anything.
    signature = sanitize_string(data.get('payer_signature', ''), max_length=256)
    try:
        result = platform_verify_checkout(
            payment_id, tx_hash, customer_email=email, payer_wallet=wallet or '',
            payer_signature=signature,
        )
    except Exception as exc:
        # Item 307 round 2 (belt-and-braces): a raising verifier has
        # settled nothing — answer the payment-required shape (402 +
        # this endpoint's JSON envelope), never a 500 HTML page.
        logger.exception('[PAYMENTS] platform verify raised for %s',
                         payment_id)
        # Loop re-check 2026-12-14 Seat 2 LOW-3: never leak the
        # verifier's exception text (RPC URLs/paths) to the client.
        return jsonify({'ok': False, 'error': 'rpc_failed'}), 402
    if not result.get('ok'):
        error = result.get('error')
        if error == 'sanctions_hit':
            status = 403
        elif error in ('payer_wallet_required', 'payer_wallet_mismatch',
                       'ownership_signature_required',
                       'ownership_proof_failed'):
            status = 403
        elif error == 'ofac_screening_unavailable':
            status = 503
        elif error in ('tx_pending', 'insufficient_amount', 'no_treasury_transfer',
                       'confirmations_unavailable', 'receipt_malformed',
                       # Item 307 round 3: the real verifier RETURNS
                       # rpc_failed for a failed receipt fetch (it
                       # does not raise), so the returned-dict path
                       # needs the entry too — the except-branch above
                       # only covers a verifier that raises.
                       'rpc_failed'):
            status = 402
        elif error in ('reorg_detected', 'tx_failed', 'tx_already_used',
                       'checkout_blocked', 'checkout_reverted',
                       'checkout_disputed', 'tx_hash_mismatch'):
            status = 409
        else:
            status = 400
        return jsonify(result), status

    checkout_status = result.get('status')
    order_id = result.get('order_id')
    customer_email = result.get('customer_email') or ''

    if checkout_status == 'awaiting_finality':
        # Receipt valid but below the confirmation-depth gate: record a
        # pending order and provision NOTHING.
        _upsert_pending_platform_order(result, customer_email)
        return jsonify({
            'ok': True,
            'status': 'awaiting_finality',
            'payment_id': payment_id,
            'order_id': order_id,
            'tx_hash': tx_hash,
            'confirmations': result.get('confirmations'),
            'required_confirmations': result.get('required_confirmations'),
            'message': 'Payment seen on-chain; awaiting confirmation depth '
                       'before fulfillment.',
        }), 202

    if checkout_status == 'already_fulfilled':
        # Idempotent re-poll: never provision twice.
        return jsonify(result), 200

    if checkout_status != 'finalized':
        logger.error('[PAYMENTS] unexpected checkout status %r for %s',
                     checkout_status, payment_id)
        return jsonify({'ok': False, 'error': 'unexpected_checkout_status',
                        'status': checkout_status}), 500

    # 'finalized': confirmation depth reached and sanctions screen passed.
    # Provision exactly once, then record fulfillment on the checkout.
    product_name = result['product_name']
    amount = result['usd_reference']
    order_type = result.get('order_type', 'generic')
    product_info = PRODUCT_CATALOG.get(product_name, {'type': order_type})

    payer = result.get('payer_wallet', '')
    if result.get('billing') == 'month' and payer:
        # MP-13 (outside review 2026-12-10): the journaled idempotent
        # entry point — a re-drive of this payment_id returns the
        # journaled result instead of extending a second time. The
        # plain activate_subscription stays for first-party callers
        # that journal elsewhere (rail path has its own wrapper).
        # ORDERING (loop re-check 2026-12-14, Seat 2 LOW-2 + Seat 3
        # adjudication): activation runs BEFORE the orders-row
        # promotion and trigger_fulfillment below. A refused
        # activation (ValueError -> 409) must produce NO fulfillment
        # side effect: trigger_fulfillment's effect-boundary
        # idempotency key dedupes only the boundary's own receipt —
        # check_money_effect maps a duplicate dispatch back to
        # (True, ...) and the delivery body (thank-you email) would
        # run a second time on the corrected retry.
        try:
            sub = activate_subscription_idempotent(
                wallet=payer,
                plan_id=result.get('plan_id', ''),
                product_name=product_name,
                token=result['token'],
                tx_hash=tx_hash,
                payment_id=payment_id,
                email=customer_email,
            )
        except ValueError as e:
            # Loop re-check 2026-12-13 Seat 3 F1: the idempotent
            # entry point raises ValueError for a blank payment_id
            # and for a journal binding mismatch (payment_id already
            # journaled under a different wallet/plan). Neither may
            # escape as a 500 on this route — return before the
            # checkout is marked fulfilled so a corrected retry can
            # re-enter.
            logger.warning('[PAYMENTS] subscription activation refused '
                           'for %s: %s', payment_id, e)
            # Loop re-check 2026-12-14 ~18:09 Seat 2 LOW: str(e) was
            # echoed verbatim, so any detail-carrying ValueError
            # subclass would leak its text in the 409 body. Only the
            # known constant refusal codes from the idempotent entry
            # point are echoed; anything else gets a generic code
            # (same treatment as the verifier / non-ValueError
            # branches).
            _code = str(e)
            if _code not in ('payment_id_required', 'payment_id_invalid',
                             'payment_id_binding_mismatch',
                             'subscription_missing'):
                _code = 'activation_refused'
            return jsonify({'ok': False, 'error': _code}), 409
        except Exception:
            # Loop re-check 2026-12-14 Seat 2 LOW-5: a non-ValueError
            # activation failure (e.g. sqlite OperationalError) must
            # not escape as a 500 — answer a generic retryable 503,
            # leak nothing, and leave the checkout un-fulfilled.
            logger.exception('[PAYMENTS] subscription activation failed '
                             'for %s', payment_id)
            return jsonify({'ok': False, 'error': 'activation_failed'}), 503
        result['subscription'] = sub

    db = get_db()
    # Captured BEFORE this drive's orders upsert (see LOW-2 gate at
    # the trigger_fulfillment call below).
    _order_previously_completed = db.execute(
        "SELECT 1 FROM orders WHERE order_id=? "
        "AND payment_status='completed'", (order_id,),
    ).fetchone() is not None
    order_meta = json.dumps({
        'tx_hash': tx_hash,
        'payment_id': payment_id,
        'token': result['token'],
        'payer_wallet': result.get('payer_wallet'),
        'billing': 'platform_tokens',
        'confirmations': result.get('confirmations'),
        'required_confirmations': result.get('required_confirmations'),
        'ofac_verdict': result.get('ofac_verdict'),
    })
    try:
        # A 202 'pending' row may already exist from an awaiting_finality
        # poll — promote it instead of inserting a duplicate.
        cur = db.execute(
            """UPDATE orders SET payment_status='completed',
               delivery_status=CASE WHEN delivery_status IN
                   ('fulfillment_claimed', 'delivered')
                   THEN delivery_status ELSE 'processing' END,
               paypal_order_id=?,
               customer_email=COALESCE(NULLIF(?, ''), customer_email),
               updated_at=?, metadata=?
               WHERE order_id=?""",
            (tx_hash, customer_email,
             datetime.utcnow().isoformat(), order_meta, order_id),
        )
        if cur.rowcount == 0:
            db.execute(
                '''INSERT INTO orders
                   (order_id, paypal_order_id, customer_email, product_name, amount,
                    currency, payment_status, delivery_status, delivery_url, order_type,
                    created_at, updated_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (order_id, tx_hash, customer_email or result.get('payer_wallet', ''),
                 product_name, amount, result['token'], 'completed', 'processing',
                 f'/my-orders?email={customer_email}' if customer_email else '/dashboard',
                 order_type, datetime.utcnow().isoformat(), datetime.utcnow().isoformat(),
                 order_meta)
            )
        db.commit()
    except sqlite3.IntegrityError:
        logger.warning('[PAYMENTS] order row race for %s', order_id)

    # Loop re-check 2026-12-14 Seat 2 LOW-2: a re-drive whose
    # activation was already applied AND whose order was already
    # completed by an earlier drive must not dispatch fulfillment
    # again — the delivery body re-executes on a duplicate
    # dispatch. (already_applied alone is NOT the gate: a
    # journal-hit retry after a refused first drive has no
    # completed order yet and must still dispatch its one
    # fulfillment.)
    _sub = result.get('subscription') or {}
    if customer_email and not (_sub.get('already_applied') and _order_previously_completed):
        # Loop re-check 2026-12-14 ~18:09 Seat 2 MEDIUM: the LOW-2
        # gate above is check-then-act — concurrent duplicate drives
        # all captured _order_previously_completed=False before any
        # of them dispatched, and each fired trigger_fulfillment
        # (2-3x observed), re-executing the delivery body. Claim the
        # fulfillment atomically first: a single UPDATE under
        # BEGIN IMMEDIATE flips delivery_status 'processing' ->
        # 'fulfillment_claimed'; only the drive whose claim lands
        # (rowcount 1) dispatches, every other concurrent drive
        # skips. The promotion UPDATE above preserves the claimed /
        # delivered marker, so a late promotion cannot reopen the
        # claim window.
        try:
            db.execute("BEGIN IMMEDIATE")
            _claim = db.execute(
                "UPDATE orders SET delivery_status='fulfillment_claimed', "
                "updated_at=? WHERE order_id=? "
                "AND payment_status='completed' "
                "AND delivery_status='processing'",
                (datetime.utcnow().isoformat(), order_id),
            )
            _claimed = _claim.rowcount == 1
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            logger.exception('[PAYMENTS] fulfillment claim failed '
                             'for %s', order_id)
            return jsonify({'ok': False, 'error': 'fulfillment_failed'}), 503
        if not _claimed:
            logger.warning('[PAYMENTS] fulfillment for %s already '
                           'claimed by a concurrent drive', order_id)
            result['status'] = 'fulfilled'
            return jsonify(result), 200
        try:
            trigger_fulfillment(order_id, customer_email, product_name, amount, order_type, product_info)
        except Exception:
            # Loop re-check 2026-12-14 Seat 3 LOW-2: if the dispatch
            # itself raises, the order row is already committed as
            # 'completed', so the LOW-2 gate above would suppress
            # every re-drive and the fulfillment would be lost behind
            # a 200. Roll the order back to 'pending', answer a
            # retryable 503, and let the re-drive dispatch again.
            logger.exception('[PAYMENTS] fulfillment dispatch failed '
                             'for %s', order_id)
            try:
                db.execute(
                    "UPDATE orders SET payment_status='pending', "
                    "delivery_status='processing', "
                    "updated_at=? WHERE order_id=?",
                    (datetime.utcnow().isoformat(), order_id),
                )
                db.commit()
            except Exception:
                logger.exception('[PAYMENTS] order rollback failed '
                                 'for %s', order_id)
            return jsonify({'ok': False, 'error': 'fulfillment_failed'}), 503

    payer = result.get('payer_wallet', '')
    if result.get('token') == 'SINC' and result.get('amount_atomic'):
        try:
            from sincor2.agent_billing import record_platform_payment
            record_platform_payment(
                tx_hash=tx_hash,
                payer_wallet=payer,
                token='SINC',
                amount_atomic=int(result['amount_atomic']),
                product_name=product_name,
                plan_id=result.get('plan_id', ''),
                payment_id=payment_id,
            )
        except Exception as e:
            logger.warning('[BILLING] agent_billing log failed: %s', e)

    # Subscription activation for monthly billing already ran above,
    # before any fulfillment side effect (see ORDERING note there).

    if not platform_mark_checkout_fulfilled(payment_id):
        logger.warning('[PAYMENTS] %s already fulfilled (fulfillment race)',
                       payment_id)
    result['status'] = 'fulfilled'
    logger.info('[PAYMENTS] %s verified+finalized: %s %s tx=%s', result['token'], product_name, order_id, tx_hash)
    return jsonify(result), 200


def _upsert_pending_platform_order(result, customer_email):
    """Record a pending (not yet final) platform order.

    INSERT OR IGNORE keyed on order_id: re-polls must never downgrade or
    duplicate the row. The row is promoted to 'completed' once the checkout
    is finalized.
    """
    db = get_db()
    try:
        db.execute(
            '''INSERT OR IGNORE INTO orders
               (order_id, paypal_order_id, customer_email, product_name, amount,
                currency, payment_status, delivery_status, delivery_url, order_type,
                created_at, updated_at, metadata)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', 'pending', ?, ?, ?, ?, ?)''',
            (result['order_id'], result.get('tx_hash'),
             customer_email or result.get('payer_wallet', ''),
             result['product_name'], result['usd_reference'], result['token'],
             f'/my-orders?email={customer_email}' if customer_email else '/dashboard',
             result.get('order_type', 'generic'),
             datetime.utcnow().isoformat(), datetime.utcnow().isoformat(),
             json.dumps({
                 'tx_hash': result.get('tx_hash'),
                 'payment_id': result.get('payment_id'),
                 'token': result['token'],
                 'payer_wallet': result.get('payer_wallet'),
                 'billing': 'platform_tokens',
                 'awaiting_finality': True,
                 'confirmations': result.get('confirmations'),
                 'required_confirmations': result.get('required_confirmations'),
             }))
        )
        db.commit()
    except Exception as e:
        logger.warning('[PAYMENTS] pending order upsert failed for %s: %s',
                       result.get('order_id'), e)


@bp.route('/api/platform/subscription', methods=['GET'])
@limiter.limit("120 per hour")
def platform_subscription_status():
    """Wallet-linked SINC subscription status."""
    wallet = validate_wallet(request.args.get('wallet', ''))
    if not wallet:
        return jsonify({'ok': False, 'error': 'wallet_required'}), 400
    plan_id = sanitize_string(request.args.get('plan_id', ''), max_length=32) or None
    if plan_id:
        sub = get_subscription(wallet, plan_id)
        subs = [sub] if sub else []
    else:
        subs = list_subscriptions(wallet)
    return jsonify({'ok': True, 'wallet': wallet, 'subscriptions': subs})


@bp.route('/api/sinc/curve', methods=['GET'])
@limiter.limit("120 per minute")
def api_sinc_curve():
    """Bonding curve API retired."""
    return jsonify({'ok': False, 'error': 'bonding_curve_retired'}), 410


@bp.route('/api/sinc/burn-stats', methods=['GET'])
@limiter.limit("60 per minute")
def api_sinc_burn_stats():
    """Burn-stats API retired. Locked policy: 5% platform fee to treasury, no burn."""
    return jsonify({
        'ok': False,
        'error': 'burn_stats_retired',
        'note': 'Burn mechanics are retired. Platform policy: 5% platform fee to treasury, converted to USDC/WETH before deposit. No burn.',
    }), 410


# ---------------------------------------------------------------------------
# x402 paid-surface checklist (docs/ops/X402_PAID_SURFACE_CHECKLIST.md).
# R1: every 402 carries `Cache-Control: no-store`. R2: every challenge 402
# emits a PAYMENT-REQUIRED header whose decoded envelope deep-equals the
# body's `accepts`. R3: CORS exposes PAYMENT-REQUIRED and preflight allows
# the payment headers. R4: undeclared methods get a JSON 405, never HTML.
# Implemented as ONE blueprint after_request hook + ONE errorhandler so no
# per-resource serve block's return flow is disturbed.
# ---------------------------------------------------------------------------

#: Verify failures that mean "the payment has NOT settled" — the x402
#: answer is 402 (retry once settled), never a generic 400, and the 402
#: carries the payment envelope (see _paid_surface_envelope). Item 307:
#: a settlement that fails mid-flow — the tx reverted on-chain
#: (tx_failed) or the finality gate refuses below 12 confirmations
#: (awaiting_finality) — belongs to this family exactly like a still-
#: pending transfer. Item 307 round 2: verification that could not be
#: COMPLETED — the RPC layer failed (rpc_failed) or the receipt was
#: malformed (receipt_malformed) — is the same family: the payment is
#: not settled, so the answer is 402 on every surface (rail/settle
#: already answered 402 for rpc_failed; this tuple is what made
#: /api/x402/verify drift to 400). x402_verify consults this same
#: tuple for its status mapping, so the two can never drift apart.
#: Item 307 round 3: the chain head unreachable while counting
#: confirmations (confirmations_unavailable) is the third member of
#: the could-not-complete family — Builder B reproduced it answering
#: 400 here while both sibling surfaces answered 402.
_PAID_SURFACE_VERIFY_402_ERRORS = ('tx_pending', 'insufficient_amount',
                                   'no_treasury_transfer', 'tx_failed',
                                   'awaiting_finality', 'rpc_failed',
                                   'receipt_malformed',
                                   'confirmations_unavailable',
                                   # Item 307 tidy: claim-step store
                                   # races — the transfer verified, the
                                   # atomic claim lost a transient lock
                                   # race; a clean retry settles, so the
                                   # answer is 402 (rail agrees), not a
                                   # 400 client-error label.
                                   'store_busy', 'fulfill_conflict')


def _merge_header_tokens(existing, *tokens):
    """Merge comma-separated header tokens without duplicating any."""
    merged = [t.strip() for t in (existing or '').split(',') if t.strip()]
    lowered = {t.lower() for t in merged}
    for token in tokens:
        if token.lower() not in lowered:
            merged.append(token)
            lowered.add(token.lower())
    return ', '.join(merged)


def _paid_surface_envelope(body):
    """Payment envelope for a 402 body, or None when not derivable.

    Challenge 402s already carry the envelope under ``payment``. Verify
    402s (tx_pending & friends) return the bare transfer-verification
    error with no envelope, so theirs is rebuilt from the still-pending
    challenge: build_payment_payload is deterministic in
    (resource, challenge_id), so the rebuilt envelope is identical to
    the one issued at challenge time. Read-only lookup; any failure
    returns None and the caller simply skips R2 for that response.
    """
    payment = body.get('payment')
    if isinstance(payment, dict):
        # Every `payment` value on a paid-surface 402 body is a
        # build_payment_payload envelope (challenge bodies carry a
        # challenge_id; the wallet-less discovery offer deliberately
        # does not — it is still the body's own envelope).
        return payment
    if body.get('error') not in _PAID_SURFACE_VERIFY_402_ERRORS:
        return None
    try:
        import sqlite3

        from sincor2.data_paths import orders_db_path
        from sincor2.x402_payments import build_payment_payload, get_resource

        data = request.get_json(silent=True) or {}
        challenge_id = sanitize_string(
            data.get('challenge_id', ''), max_length=64)
        if not challenge_id:
            return None
        conn = sqlite3.connect(orders_db_path())
        try:
            row = conn.execute(
                'SELECT resource_id FROM x402_challenges '
                'WHERE challenge_id=?', (challenge_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        resource = get_resource(row[0])
        if not resource:
            return None
        return build_payment_payload(resource, row[0], challenge_id)
    except Exception:
        return None


#: The paid surface proper (checklist "Our paid surface"): only these
#: paths get CORS origin reflection. The billing blueprint also serves
#: non-paid routes (payment/paypal webhooks, orders, platform checkout)
#: that must never reflect a caller-supplied Origin.
_PAID_SURFACE_PATH_PREFIXES = ('/x402/', '/api/x402/', '/api/paid/')


def _is_paid_surface_path(path):
    return bool(path) and path.startswith(_PAID_SURFACE_PATH_PREFIXES)


@bp.after_request
def _paid_surface_headers(response):
    # R3b: a CORS preflight against a PAID route must succeed and allow
    # the payment headers a browser buyer sends. Reflection is narrowed
    # to the paid surface only — non-paid billing routes (webhooks,
    # orders, checkout) get no CORS reflection at all.
    if request.method == 'OPTIONS':
        if _is_paid_surface_path(request.path) \
                and request.headers.get('Origin'):
            response.headers['Access-Control-Allow-Origin'] = \
                request.headers['Origin']
            response.headers['Access-Control-Allow-Headers'] = \
                _merge_header_tokens(
                    response.headers.get('Access-Control-Allow-Headers'),
                    'Content-Type', 'Authorization', 'X-Payment',
                    'X-Payment-Token')
            response.headers['Access-Control-Allow-Methods'] = \
                _merge_header_tokens(
                    response.headers.get('Access-Control-Allow-Methods'),
                    'GET', 'POST', 'OPTIONS')
        return response
    if response.status_code != 402:
        return response
    # R1: a 402 is a per-challenge, per-payer, expiring offer — a cached
    # copy replays a dead challenge. Never store it.
    response.headers['Cache-Control'] = _merge_header_tokens(
        response.headers.get('Cache-Control'), 'no-store')
    # R3c: a cross-origin browser buyer cannot even READ the 402 unless
    # the origin is reflected on the response itself (Expose-Headers
    # alone is not enough). Paid routes only; never Allow-Credentials.
    _origin = request.headers.get('Origin')
    if _origin and _is_paid_surface_path(request.path):
        response.headers['Access-Control-Allow-Origin'] = _origin
        response.headers['Vary'] = _merge_header_tokens(
            response.headers.get('Vary'), 'Origin')
    # R2: mirror the envelope into the x402-v2 `accepts` body key and the
    # PAYMENT-REQUIRED header (base64 JSON) so header readers and body
    # readers authorize identical terms. The envelope's Bazaar discovery
    # extension is additionally mirrored to a top-level `extensions` body
    # key (the x402 discovery shape; sibling of `accepts`).
    if response.is_json:
        body = response.get_json(silent=True)
        if isinstance(body, dict):
            envelope = _paid_surface_envelope(body)
            if envelope is not None:
                import base64

                accepts = [envelope]
                new_body = None
                if body.get('accepts') != accepts:
                    new_body = dict(body)
                    new_body['accepts'] = accepts
                # Discovery Step 0: the x402 discovery shape also puts
                # `extensions` at the TOP LEVEL of the 402 body (sibling
                # of `accepts`). The envelope already carries the
                # complete Bazaar extension (dev-watch 317) nested
                # inside it; mirror that exact object top-level so a
                # discovery reader scanning the body finds
                # extensions.bazaar without unwrapping `payment`.
                # Mirror only — no extension is built or altered here.
                ext = envelope.get('extensions')
                if isinstance(ext, dict) and body.get('extensions') != ext:
                    if new_body is None:
                        new_body = dict(body)
                    new_body['extensions'] = ext
                if new_body is not None:
                    raw = json.dumps(new_body).encode('utf-8')
                    response.set_data(raw)
                    response.headers['Content-Length'] = str(len(raw))
                response.headers['PAYMENT-REQUIRED'] = base64.b64encode(
                    json.dumps(accepts).encode('utf-8')).decode('ascii')
                # R3a: browser buyers may only read the header cross-origin
                # if it is explicitly exposed.
                response.headers['Access-Control-Expose-Headers'] = \
                    _merge_header_tokens(
                        response.headers.get(
                            'Access-Control-Expose-Headers'),
                        'PAYMENT-REQUIRED')
    return response


@bp.app_errorhandler(405)
def _paid_surface_method_not_allowed(error):
    """R4: undeclared methods return a JSON 405, never Werkzeug's HTML.

    Registered app-wide (via the blueprint) on purpose: a routing-raised
    405 is raised before any blueprint is active, so a blueprint-scoped
    errorhandler never sees it — verified on Flask 3.0.3, where
    ``bp.errorhandler(405)`` still serves the default HTML page.

    RFC 9110 §15.5.6: a 405 MUST carry an ``Allow`` header listing the
    valid methods. Werkzeug's MethodNotAllowed carries them on
    ``valid_methods``; restore the header the default HTML page would
    have sent (the JSON body alone dropped it).
    """
    response = jsonify({'ok': False, 'error': 'method_not_allowed'})
    valid_methods = getattr(error, 'valid_methods', None)
    if valid_methods:
        response.headers['Allow'] = ', '.join(valid_methods)
    return response, 405


@bp.route('/api/x402/resources', methods=['GET'])
def x402_resources():
    if not X402_AVAILABLE:
        return jsonify({'ok': False, 'error': 'x402_unavailable'}), 503
    from sincor2.free_ration import DAILY_RATION_LIMIT, hook_payload
    from sincor2.x402_payments import list_resources
    resources = list_resources()
    for res in resources:
        if res.get('id') in X402_FREE_RATION_RESOURCES:
            res['free_daily_ration'] = DAILY_RATION_LIMIT
            res['peek_url'] = f"/api/x402/peek/{res['id']}"
    return jsonify({'ok': True, 'resources': resources,
                    'hook': hook_payload()})


@bp.route('/api/x402/peek/<resource_id>', methods=['GET'])
def x402_peek(resource_id):
    """Wave 1 free peek — no auth, no wallet, no token (per-IP capped)."""
    return _x402_peek_response(resource_id)


@bp.route('/api/kya/verify', methods=['GET'])
def kya_verify():
    """Free KYA verify tier (G2): known/status/verified/tier only.

    The deep read (score + component breakdown) is the paid
    ``kya-trust-score`` x402 resource; this route never returns it.
    """
    from sincor2.kya_trust_score import serve_kya_verify
    status, body = serve_kya_verify(
        request.args.get('agent_id', ''), request.args.get('wallet', ''))
    return jsonify(body), status


def _x402_walletless_offer(resource_id):
    """D2 item 7a: the 402 offer envelope for a wallet-less discovery
    probe, or None when the resource is unknown.

    A probe with no wallet hint cannot receive a payable challenge:
    minting one requires the wallet to build the EIP-191 bind message,
    and an unbound draft minted for nobody would be a bearer
    instrument. So the probe gets the standard 402 challenge terms —
    the payment envelope (resource, price, payTo, asset) — with NO
    challenge_id and NO row written. The buyer re-requests with
    ?wallet=<address> to mint the payable (unbound-draft) challenge,
    exactly as before.
    """
    from sincor2.x402_payments import build_payment_payload, get_resource
    resource = get_resource(resource_id)
    if not resource:
        return None
    payment = build_payment_payload(resource, resource_id, '')
    # The envelope for an unminted offer carries no challenge binding.
    payment = dict(payment)
    extra = dict(payment.get('extra') or {})
    extra.pop('challenge_id', None)
    payment['extra'] = extra
    return {
        'ok': False,
        'error': 'payment_required',
        'resource': resource_id,
        'resource_id': resource_id,
        'price': resource['amount_display'],
        'token': resource['token'],
        'payTo': payment['payTo'],
        'asset': payment['asset'],
        'payment': payment,
        'accepts': [payment],
        # PKG-41-A (front-door bundle, 2026-12-01): name the working
        # fulfillment endpoint in the 402 body. The paid call itself
        # also works as a POST to this resource URL (see x402_challenge),
        # which is what the Bazaar declaration advertises.
        'paid_endpoint': f'/api/paid/{resource_id}',
        'note': 'Discovery offer only — pass ?wallet=<your 0x address> '
                '(or payer_wallet in the JSON body) to receive a '
                'payable challenge.',
    }


@bp.route('/x402/<resource_id>', methods=['GET', 'POST'])
@limiter.limit("200 per hour")
def x402_challenge(resource_id):
    """HTTP 402 Payment Required — token micropayment challenge.

    PKG-41-A (front-door bundle, 2026-12-01): POST is delegated to the
    paid-resource flow (x402_paid_resource). The Bazaar discovery
    declaration embedded in every 402 advertises this URL with
    method POST; the route previously accepted GET only, so a standard
    x402 client following discovery literally received a 405 on step
    one. A POST now behaves exactly like POST /api/paid/<resource_id>:
    free-ration serve when the caller has ration left, otherwise the
    same 402 challenge minting (wallet from the JSON body).
    """
    if request.method == 'POST':
        return x402_paid_resource(resource_id)
    if not X402_AVAILABLE:
        return jsonify({'error': 'x402_unavailable'}), 503
    from sincor2.x402_payments import (
        access_granted, challenge_bind_message, create_challenge)
    token = request.headers.get('X-Payment-Token') or request.args.get('access_token', '')
    # Informational status check: must not burn the single-use token.
    # The actual serve path (x402_paid_resource below) consumes it.
    if access_granted(token, resource_id, consume=False):
        return jsonify({'ok': True, 'resource_id': resource_id, 'access': 'granted'}), 200
    wallet = validate_wallet(request.args.get('wallet', ''))
    # W-102 round 3: a bare address string is no longer a capability.
    # create_challenge mints an UNBOUND draft only; the payer must prove
    # wallet ownership by signing the bind message (EIP-191 personal_sign
    # over challenge_id | resource_id | payer_wallet) and POSTing it to
    # /api/x402/challenge-bind. The draft can never be fulfilled before
    # that (verify rejects unbound challenges as challenge_unbound).
    if not wallet:
        # D2 item 7a: a wallet-less discovery probe gets the 402 offer
        # envelope, not a 400 — no challenge is minted (see
        # _x402_walletless_offer).
        offer = _x402_walletless_offer(resource_id)
        if offer is None:
            return jsonify({'ok': False, 'error': 'unknown_resource'}), 404
        return jsonify(offer), 402
    challenge = create_challenge(resource_id)
    if challenge.get('challenge_id'):
        challenge['sign_message'] = challenge_bind_message(
            challenge['challenge_id'], resource_id, wallet)
        challenge['payer_wallet_hint'] = wallet
    return jsonify(challenge), 402


@bp.route('/api/x402/challenge-bind', methods=['POST'])
@limiter.limit("120 per hour")
def x402_challenge_bind():
    """Bind a payer wallet to a challenge draft after ownership proof.

    Body: {challenge_id, payer_wallet, signature} where signature is an
    EIP-191 personal_sign by payer_wallet over
    SINCOR-X402-CHALLENGE-BIND|<challenge_id>|<resource_id>|<payer_wallet>.
    Without the wallet's private key the binding cannot be created — this
    is what stops the W-102 round-3 front-run (an attacker could mint a
    challenge naming the victim's wallet and claim the victim's payment
    under it, because the binding was a bare unverified string).
    """
    if not X402_AVAILABLE:
        return jsonify({'error': 'x402_unavailable'}), 503
    from sincor2.x402_payments import bind_challenge_payer
    data = request.get_json(silent=True) or {}
    payer_wallet = validate_wallet(data.get('payer_wallet', ''))
    if not payer_wallet:
        return jsonify({'ok': False, 'error': 'payer_wallet_required'}), 400
    challenge_id = sanitize_string(data.get('challenge_id', ''), max_length=64)
    if not challenge_id:
        return jsonify({'ok': False, 'error': 'challenge_id_required'}), 400
    signature = data.get('signature', '')
    if not signature:
        return jsonify({'ok': False, 'error': 'ownership_signature_required'}), 400
    result = bind_challenge_payer(challenge_id, payer_wallet, signature)
    if result.get('error') == 'payment_required':
        # D2 item 2 (P0): bind_challenge_payer reports a SUCCESSFUL
        # bind as error='payment_required' (the challenge is now bound
        # and awaiting payment) with ownership_proven=True — but a 402
        # here is a browser-buyer blocker: rail_pay.html's postJSON
        # throws on any non-2xx, so "Pay" never enabled. Translate the
        # successful bind into the 2xx success response the page (and
        # any API buyer) accepts. The binding itself is unchanged:
        # the payment envelope is carried through, ownership_proven
        # stays True, and every failure shape below (409 second bind,
        # 403 wrong signer, expired, not found) is untouched.
        return jsonify({
            'ok': True,
            'ownership_proven': True,
            'bound': True,
            'status': 'bound',
            'challenge_id': result.get('challenge_id'),
            'resource_id': result.get('resource_id'),
            'payer_wallet': result.get('payer_wallet'),
            'expires_at': result.get('expires_at'),
            'payment': result.get('payment'),
            'message': result.get('message'),
        }), 200
    status = {
        'challenge_not_found': 404,
        'challenge_expired': 410,
        'challenge_already_bound': 409,
        'ownership_proof_failed': 403,
        'ownership_signature_required': 400,
        'payer_wallet_required': 400,
        'challenge_id_required': 400,
        'unknown_resource': 404,
    }.get(result.get('error'), 400)
    return jsonify(result), status


@bp.route('/api/x402/verify', methods=['POST'])
@limiter.limit("120 per hour")
def x402_verify():
    if not X402_AVAILABLE:
        return jsonify({'ok': False, 'error': 'x402_unavailable'}), 503
    from sincor2.x402_payments import finalize_challenge_payment, verify_challenge
    data = request.get_json(silent=True) or {}
    # W-102: payer_wallet is mandatory on verify. Without it, an observer of
    # a confirmed treasury transfer could claim the victim's tx_hash under
    # their own challenge_id — first-claim-wins would grant the attacker the
    # victim's entitlement. Missing, blank, or malformed wallets are rejected.
    # W-102 round 2: require_bound_challenge=True — a challenge with no
    # recorded payer is a bearer instrument and can never be claimed through
    # this route (error: challenge_unbound).
    payer_wallet = validate_wallet(data.get('payer_wallet', ''))
    if not payer_wallet:
        return jsonify({'ok': False, 'error': 'payer_wallet_required'}), 400
    # W-103: replay credentials for re-issuing an already-fulfilled
    # challenge's token. Sanitized like the existing body fields and passed
    # through into verify_challenge(); replay_ts_ms parses to int or None
    # (malformed -> rejected as replay_auth_failed downstream). Accepts a
    # JSON number or a numeric string for replay_ts_ms.
    replay_ts_in = data.get('replay_ts_ms', '')
    if isinstance(replay_ts_in, int) and not isinstance(replay_ts_in, bool):
        replay_ts_ms = replay_ts_in
    else:
        replay_ts_raw = sanitize_string(replay_ts_in, max_length=16)
        try:
            replay_ts_ms = int(replay_ts_raw)
        except (TypeError, ValueError):
            replay_ts_ms = None
    try:
        result = verify_challenge(
            sanitize_string(data.get('challenge_id', ''), max_length=64),
            sanitize_string(data.get('tx_hash', ''), max_length=66),
            payer_wallet=payer_wallet,
            require_bound_challenge=True,
            replay_signature=sanitize_string(
                data.get('replay_signature', ''), max_length=140),
            replay_ts_ms=replay_ts_ms,
        )
    except Exception as exc:
        # Item 307 round 2 (belt-and-braces): a verifier that RAISES
        # has not settled anything — answer 402 (rpc_failed family)
        # with the JSON envelope, never Flask's 500 HTML page. The
        # challenge stays pending; no token is minted.
        logger.exception('[X402] verify_challenge raised')
        result = {'ok': False, 'error': 'rpc_failed', 'detail': str(exc)}
    if not result.get('ok'):
        # Item 307 (settle-then-serve): every "payment has not settled"
        # failure — pending, reverted, or below the finality gate — is
        # answered 402 with the payment envelope, from the one canonical
        # list the paid-surface headers also consult. Client/auth faults
        # (unbound challenge, payer mismatch, replay failures) stay 400.
        code = 402 if result.get('error') in _PAID_SURFACE_VERIFY_402_ERRORS else 400
        return jsonify(result), code
    try:
        result.update(finalize_challenge_payment(result))
    except Exception:
        pass
    return jsonify(result), 200


# ---------------------------------------------------------------------------
# W-107 single-flight guard for the paid-token pipeline.
#
# The P1-1 peek -> dispatch -> consume split (PR #533) deliberately
# runs the provider dispatch BEFORE the atomic token consume, so a
# failed dispatch (400/503) never burns the buyer's token. That left
# a race: concurrent requests carrying the SAME single-use token all
# passed the peek, all dispatched (spending provider money / egress),
# and only the consume winner was served — the losers' provider
# results were discarded (W-107, verified 8/8 synchronised trials:
# provider_calls == N for N concurrent duplicates).
#
# This guard makes the pipeline single-flight PER TOKEN: the first
# in-flight request (the leader) proceeds; a concurrent duplicate is
# refused with the existing 409 access_token_already_consumed
# semantics WITHOUT dispatching. It is NOT consume-before-dispatch:
# the leader still consumes only on a 200, and the flight entry is
# released on EVERY exit path (success, 400, 503, exception) via
# try/finally, so a failed leader leaves no stale flight and the
# legitimate retry dispatches fresh (P1-1 preservation intact).
# Different tokens hold different flights and dispatch concurrently.
# ---------------------------------------------------------------------------
_PAID_FLIGHT_GUARD = _threading.Lock()
# flight key -> [lock, refcount]; entries are dropped at refcount 0.
_PAID_TOKEN_FLIGHTS: dict = {}


def _paid_flight_key(token, resource_id):
    # Hash the bearer token so the registry never stores it raw.
    digest = _hashlib.sha256(
        (resource_id + '\x00' + token).encode('utf-8')).hexdigest()
    return digest


def _free_flight_key(identity, resource_id):
    # W-111: hash the free-ration identity so the registry never
    # stores it raw (identities can be wallet addresses). The
    # "free\x00" namespace prefix guarantees this key can never
    # collide with a token flight key, which is hashed from
    # resource_id + "\x00" + token without the prefix.
    digest = _hashlib.sha256(
        ('free\x00' + resource_id + '\x00' + identity).encode('utf-8')
    ).hexdigest()
    return digest


def _drop_paid_flight_ref(key, entry):
    with _PAID_FLIGHT_GUARD:
        entry[1] -= 1
        if entry[1] <= 0 and _PAID_TOKEN_FLIGHTS.get(key) is entry:
            _PAID_TOKEN_FLIGHTS.pop(key, None)


def _acquire_paid_token_flight(token, resource_id):
    """Try to become the flight leader for (token, resource_id).

    Returns the flight handle for the leader, or None when another
    request already leads this token's flight (caller must refuse
    without dispatching).
    """
    key = _paid_flight_key(token, resource_id)
    with _PAID_FLIGHT_GUARD:
        entry = _PAID_TOKEN_FLIGHTS.get(key)
        if entry is None:
            entry = [_threading.Lock(), 0]
            _PAID_TOKEN_FLIGHTS[key] = entry
        entry[1] += 1
    if entry[0].acquire(blocking=False):
        return (key, entry)
    _drop_paid_flight_ref(key, entry)
    return None


def _release_paid_token_flight(flight):
    key, entry = flight
    _drop_paid_flight_ref(key, entry)
    entry[0].release()


def _acquire_free_ration_flight(identity, resource_id):
    """Try to become the flight leader for (identity, resource_id).

    W-111 counterpart of _acquire_paid_token_flight, reusing the
    same registry (_PAID_TOKEN_FLIGHTS / _PAID_FLIGHT_GUARD) with a
    namespaced hashed key. Returns the flight handle for the leader,
    or None when another request already leads this identity's free
    flight (caller must NOT dispatch; it falls through to the paid
    flow instead).
    """
    key = _free_flight_key(identity, resource_id)
    with _PAID_FLIGHT_GUARD:
        entry = _PAID_TOKEN_FLIGHTS.get(key)
        if entry is None:
            entry = [_threading.Lock(), 0]
            _PAID_TOKEN_FLIGHTS[key] = entry
        entry[1] += 1
    if entry[0].acquire(blocking=False):
        return (key, entry)
    _drop_paid_flight_ref(key, entry)
    return None


def _release_free_ration_flight(flight):
    key, entry = flight
    _drop_paid_flight_ref(key, entry)
    entry[0].release()


@bp.route('/api/paid/<resource_id>', methods=['GET', 'POST'])
@limiter.limit("120 per hour")
def x402_paid_resource(resource_id):
    """Serve paid API payloads after x402 access token presented."""
    if not X402_AVAILABLE:
        return jsonify({'error': 'x402_unavailable'}), 503
    # Wave 1 free peek via param: /api/paid/<resource>?peek=1 — no auth,
    # no wallet, no token; rate-limited per IP (see _x402_peek_response).
    if request.args.get('peek', '').strip().lower() in ('1', 'true', 'yes'):
        return _x402_peek_response(resource_id)
    from sincor2.x402_payments import access_granted
    token = request.headers.get('X-Payment-Token') or request.args.get('access_token', '')
    # W-107: claim this token's flight BEFORE the peek, so a duplicate
    # that arrives at any point during the leader's peek -> dispatch ->
    # consume pipeline is refused without dispatching. Token-less
    # requests skip the guard entirely (they can only fail the peek
    # and receive a challenge; there is no token to single-flight).
    flight = None
    if token:
        flight = _acquire_paid_token_flight(token, resource_id)
        if flight is None:
            return jsonify({'ok': False,
                            'error': 'access_token_already_consumed'}), 409
    try:
        return _x402_paid_resource_leader(resource_id, token, access_granted)
    finally:
        if flight is not None:
            _release_paid_token_flight(flight)


def _x402_paid_resource_leader(resource_id, token, access_granted):
    """The peek -> dispatch -> consume pipeline (flight leader only).

    Sequential behavior is exactly the pre-W-107 flow plus the Wave 1
    daily free ration check at its head; the caller
    (x402_paid_resource) owns the single-flight guard + release, so
    the flight is claimed before the ration dispatch and the peek.
    """
    # Wave 1 daily free ration (the 7 skill resources only): BEFORE the
    # paid-token flow, serve free while the caller's daily ration
    # remains. Identity = wallet param, else agent id, else source IP
    # (sincor2.free_ration). The ration is consumed ONLY when the
    # dispatch returns a 200 — a 400/503 free attempt consumes nothing
    # and falls through to the exact existing paid path below, and a
    # free serve never consumes a payment token and never writes fee,
    # pool, or settlement records (the dispatch handlers are read-only).
    if resource_id in X402_FREE_RATION_RESOURCES:
        from sincor2.free_ration import abuse_client_ip, daily_ration_tracker

        _ration_body = request.get_json(silent=True) or {}
        _identity = _x402_token_payer_wallet(token, resource_id) \
            or _x402_free_identity(_ration_body)
        _ip = abuse_client_ip(request.remote_addr, environ=request.environ)
        if daily_ration_tracker.remaining(_identity, resource_id) > 0 \
                and daily_ration_tracker.ip_remaining(_ip) > 0:
            # W-111: single-flight the free dispatch per
            # (identity, resource_id). The token flight guard above
            # only covers token-bearing requests, so concurrent
            # token-less requests for the same identity+resource
            # could all dispatch before any of them consumed the
            # ration, paying the provider cost repeatedly for one
            # logical free serve. Acquire the free flight BEFORE
            # dispatch; if another request already leads it, do NOT
            # dispatch — fall through to the unchanged paid flow
            # below. Consume-on-200 semantics are unchanged, so a
            # failed leader burns no ration (P1-1 property).
            _free_flight = _acquire_free_ration_flight(
                _identity, resource_id)
            if _free_flight is not None:
                try:
                    _status, _body = _paid_skill_dispatch(resource_id)
                    if _status == 200 and daily_ration_tracker.try_consume(
                            _identity, resource_id, ip=_ip):
                        _body = dict(_body)
                        _body['x402_free_ration'] = True
                        _body['free_ration_remaining'] = \
                            daily_ration_tracker.remaining(
                                _identity, resource_id)
                        _resp = jsonify(_body)
                        _resp.headers['X-Free-Ration'] = 'true'
                        return _resp, 200
                finally:
                    _release_free_ration_flight(_free_flight)
            # Non-200 dispatch, a lost consume race, or a lost free
            # flight: fall through to the unchanged paid flow below.
    # P1-1: PEEK first (consume=False) — never burn the buyer's
    # single-use token before a deliverable exists. A 400 bad payload
    # or a 503/500 upstream failure previously consumed the token up
    # front and charged the buyer for no service. The token is
    # consumed atomically below, only when the dispatch returns a 200.
    if not access_granted(token, resource_id, consume=False):
        from sincor2.x402_payments import challenge_bind_message, create_challenge
        # W-102 round 3: mint an unbound draft; the payer proves wallet
        # ownership by signing the bind message and POSTing it to
        # /api/x402/challenge-bind (see x402_challenge). Accept the wallet
        # from the query string or the JSON body to build the exact
        # sign_message; refuse to issue a draft with no wallet hint.
        body = request.get_json(silent=True) or {}
        wallet = validate_wallet(
            request.args.get('wallet', '')
            or body.get('payer_wallet', '')
            or body.get('wallet', ''))
        if not wallet:
            # D2 item 7a: wallet-less discovery probe — the 402 offer
            # envelope, no challenge minted (see _x402_walletless_offer).
            offer = _x402_walletless_offer(resource_id)
            if offer is None:
                return jsonify({'ok': False,
                                'error': 'unknown_resource'}), 404
            return jsonify(offer), 402
        ch = create_challenge(resource_id)
        if ch.get('challenge_id'):
            ch['sign_message'] = challenge_bind_message(
                ch['challenge_id'], resource_id, wallet)
            ch['payer_wallet_hint'] = wallet
        return jsonify(ch), 402
    status, body = _paid_skill_dispatch(resource_id)
    if status == 200:
        # Deliverable in hand: burn the token now. The consume
        # re-checks expiry/consumption and stamps token_consumed_at
        # via a conditional UPDATE, so the token still grants exactly
        # one delivered 200 even under concurrency; a caller that
        # loses the race is refused rather than served twice.
        if not access_granted(token, resource_id, consume=True):
            return jsonify({'ok': False,
                            'error': 'access_token_already_consumed'}), 409
    return jsonify(body), status


#: x402 transport keys: fields the payment layer itself put in the
#: buyer's request (the token, the payer binding, and the W-103
#: replay proof a recovery re-serve carries). They are never
#: domain input to a skill handler.
_TRANSPORT_KEYS = frozenset({
    'access_token', 'payer_wallet',
    'replay_signature', 'replay_ts_ms',
})


def _strip_transport_keys(payload, strip_wallet=False):
    """Copy of ``payload`` without the x402 transport keys.

    Removes ``access_token``, ``payer_wallet``, ``replay_signature``
    and ``replay_ts_ms`` case-insensitively (a replayed serve
    re-sends them in whatever case the buyer's client kept), plus
    ``wallet`` when ``strip_wallet`` is set. Non-dict payloads pass
    through unchanged — the handlers reject those themselves.
    """
    if not isinstance(payload, dict):
        return payload
    drop = _TRANSPORT_KEYS | ({'wallet'} if strip_wallet else frozenset())
    return {k: v for k, v in payload.items()
            if not (isinstance(k, str) and k.lower() in drop)}


def _skill_request_payload(strip_wallet):
    """The buyer's payload for a paid skill serve, transport-stripped.

    The payload arrives as a JSON body or, failing that, as query
    args; both shapes go through the same stripping (Wren PR 9 —
    previously only args payloads lost ``access_token``, exact-case,
    and JSON bodies lost nothing, so a replay carrying ``wallet`` or
    a case-variant transport key 400'd on the strict-allowlist
    handlers AFTER the token was presented). ``strip_wallet`` is set
    only for the strict-allowlist resources where ``wallet`` is not
    a domain field; for wallet-sanctions-screen, kya-trust-score and
    polymarket-whale-signal the wallet IS the domain input (screen
    target / agent wallet / tracked-wallet filter) and is preserved.
    """
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.args.to_dict(flat=True)
    return _strip_transport_keys(payload, strip_wallet=strip_wallet)


def _paid_skill_dispatch(resource_id):
    """Run the paid handler for ``resource_id`` -> (status, body).

    Called only after the access token has been PEEK-verified
    (x402_paid_resource); this function never touches token state.
    Non-200 outcomes leave the token unconsumed so the buyer can fix
    the payload (or wait out an upstream outage) and retry (P1-1).
    """
    from sincor2.x402_payments import execute_paid_resource
    if resource_id == 'web-search-read':
        # Web search + page read (G5). The buyer's {mode, query|url}
        # payload is validated by the handler; the caller consumes
        # the token only when this returns a 200 (P1-1). Stateless:
        # every call re-runs through the module's provider seam.
        from sincor2.web_search_read import serve_web_search_read
        wsr_payload = _skill_request_payload(strip_wallet=True)
        status, body = serve_web_search_read(wsr_payload)
        return status, body
    if resource_id == 'local-business-site-check':
        # Local-business site check (G8). The business URL/name
        # arrive in the request payload, validated by the handler;
        # the caller consumes the token only on a 200 (P1-1).
        # Stateless: every call re-fetches through the module's
        # fetch seam.
        from sincor2.site_check import serve_site_check
        sc_payload = _skill_request_payload(strip_wallet=True)
        status, body = serve_site_check(sc_payload)
        return status, body
    if resource_id == 'market-data-read':
        # Market-data single price read (G6). The pair/mode arrive
        # in the request payload, validated by the handler; the
        # caller consumes the token only on a 200 (P1-1). Stateless:
        # every call re-reads the Chainlink feed seam.
        from sincor2.market_data_read import serve_market_data_read
        md_payload = _skill_request_payload(strip_wallet=True)
        status, body = serve_market_data_read(md_payload)
        return status, body
    if resource_id == 'polymarket-whale-signal':
        # Polymarket whale signal single read (G3). Optional
        # wallet/market filters come from the request payload; the
        # caller consumes the token only on a 200 (P1-1) — an empty
        # registry's 503 never consumes it (P1-3b).
        from sincor2.whale_signal import serve_whale_signal
        signal_payload = _skill_request_payload(strip_wallet=False)
        status, body = serve_whale_signal(signal_payload)
        return status, body
    if resource_id == 'kya-trust-score':
        # KYA trust score deep read (G2). The agent to score comes
        # from the request payload; the caller consumes the token
        # only on a 200 (P1-1).
        from sincor2.kya_trust_score import serve_kya_trust_score
        score_payload = _skill_request_payload(strip_wallet=False)
        status, body = serve_kya_trust_score(score_payload)
        return status, body
    if resource_id == 'wallet-sanctions-screen':
        # Single-read OFAC screen (G1). The address to screen comes
        # from the request payload; the caller consumes the token
        # only on a 200 (P1-1) — a stale snapshot's 503 never
        # consumes it (P1-3a).
        from sincor2.sanctions_screen import serve_sanctions_screen
        screen_payload = _skill_request_payload(strip_wallet=False)
        status, body = serve_sanctions_screen(screen_payload)
        return status, body
    if resource_id == 'hook_status':
        try:
            from sincor2.hook_stats import fetch_hook_status
            return 200, {'ok': True, 'resource': resource_id,
                         'data': fetch_hook_status()}
        except Exception as e:
            return 500, {'ok': False, 'error': str(e)}
    if resource_id == 'toa-micro-decision':
        # TOA micro-decision (G7). The decision question arrives as
        # structured options+signals in the request payload,
        # validated by the handler; the caller consumes the token
        # only on a 200 (P1-1).
        from sincor2.toa_micro_decision import serve_toa_micro_decision
        toa_payload = _skill_request_payload(strip_wallet=True)
        status, body = serve_toa_micro_decision(toa_payload)
        return status, body
    # Default branch (Wren PR 8): route through the same
    # transport-stripping as every named branch. The previous shape
    # stripped nothing from JSON bodies and popped only an
    # exact-case 'access_token' from args payloads, so a replayed
    # serve could carry transport keys (or case variants) into
    # execute_paid_resource. 'wallet' is preserved (strip_wallet
    # off): for unlisted resources it may be a domain field.
    payload = _skill_request_payload(strip_wallet=False)
    status, body = execute_paid_resource(resource_id, payload)
    return status, body


@bp.route('/api/payment/webhook', methods=['POST'])
@limiter.limit("500 per minute")
def payment_webhook():
    """
    Receive Stripe webhook events for payment processing.
    Verifies webhook signature before processing.
    Stores order in DB and triggers product fulfillment/delivery.
    """
    if not fiat_payments_enabled():
        # B3: log loudly — a webhook arriving while the integration is
        # disabled is either a misconfiguration or a probe; never silent.
        logger.error('[WEBHOOK] Stripe webhook received while legacy fiat payments '
                     'are DISABLED (founder decision D3: Stripe is legacy/not-supported). '
                     'Event dropped; no processing performed.')
        return jsonify({'error': 'Legacy fiat payments disabled. Use SINC/AXM at /buy.'}), 410
    if not stripe_processor or not stripe_processor.enabled:
        logger.error('[WEBHOOK] Stripe webhook received but the Stripe processor is '
                     'not configured/enabled. Event dropped; no processing performed.')
        return jsonify({'error': 'Payment processor not configured'}), 503

    payload = request.get_data()
    sig_header = request.headers.get('Stripe-Signature', '')

    if not sig_header:
        logger.warning('[WEBHOOK] Missing Stripe-Signature header')
        return jsonify({'error': 'Missing signature'}), 400

    success, event_data = stripe_processor.verify_webhook(payload, sig_header)
    if not success:
        logger.warning('[WEBHOOK] Stripe webhook verification failed')
        return jsonify({'error': 'Webhook verification failed'}), 400

    event_type = event_data.get('event', 'unknown')

    # B3: persist the Stripe event ID with a UNIQUE constraint BEFORE
    # processing (insert-or-ignore claim). Duplicate deliveries are
    # acknowledged without re-fulfillment; fulfillment is idempotent keyed
    # on the event ID.
    event_id = (event_data.get('event_id') or '').strip()
    if not event_id:
        logger.error('[WEBHOOK] Stripe event without event_id — refusing to process')
        return jsonify({'error': 'Missing Stripe event id'}), 400
    claim = claim_stripe_webhook_event(event_id, event_type)
    if claim in ('duplicate_processed', 'duplicate_inflight'):
        logger.warning('[WEBHOOK] Duplicate Stripe event %s (%s) — acknowledged '
                       'without re-fulfillment', event_id, claim)
        return jsonify({'success': True, 'event': event_type, 'duplicate': True}), 200
    if claim == 'reclaimed':
        logger.warning('[WEBHOOK] Reclaimed stale Stripe event %s from a crashed '
                       'attempt — reprocessing', event_id)

    logger.info(f"[WEBHOOK] Stripe event: {event_type}")

    # Only process completed payments
    if event_type != 'payment_completed':
        mark_stripe_webhook_event_processed(event_id)
        return jsonify({'success': True, 'event': event_type}), 200

    customer_email = validate_email(event_data.get('customer_email', ''))
    if not customer_email:
        logger.warning('[WEBHOOK] No valid email in payment event')
        return jsonify({'error': 'Missing customer email'}), 400

    amount_cents = event_data.get('amount_total', 0)
    amount = amount_cents / 100 if amount_cents else 0
    session_id = sanitize_string(event_data.get('session_id', ''), max_length=100)
    subscription_id = sanitize_string(event_data.get('subscription_id', '') or '', max_length=100)

    # Determine product from amount.
    # NOTE: PRODUCT_PRICES lives on the auth blueprint; bind lazily so the
    # legacy webhook can never NameError at runtime if module wiring changes.
    try:
        from sincor2.mvp_blueprints.auth import PRODUCT_PRICES as _STRIPE_PRICES
    except ImportError:
        _STRIPE_PRICES = {'Starter': 297, 'Professional': 997, 'Enterprise': 2997}
    product_name = 'Unknown'
    for name, price in _STRIPE_PRICES.items():
        if abs(amount - price) < 1:  # Allow for rounding
            product_name = name
            break

    order_id = f"ORD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{session_id[:8]}"
    product_info = PRODUCT_CATALOG.get(product_name, {'type': 'generic'})
    order_type = product_info.get('type', 'generic')

    if order_type == 'subscription':
        delivery_url = f"/dashboard?email={customer_email}&plan={product_name}"
        delivery_status = 'delivered'
    else:
        delivery_url = f"/my-orders?email={customer_email}"
        delivery_status = 'processing'

    # Store order in database
    db = get_db()
    try:
        db.execute(
            '''INSERT INTO orders
               (order_id, paypal_order_id, customer_email, product_name, amount,
                currency, payment_status, delivery_status, delivery_url, order_type,
                created_at, updated_at, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (order_id, session_id, customer_email, product_name, amount,
             'USD', 'completed', delivery_status, delivery_url, order_type,
             datetime.utcnow().isoformat(), datetime.utcnow().isoformat(),
             json.dumps({'stripe_session_id': session_id, 'subscription_id': subscription_id}))
        )
        db.commit()
        logger.info(f"[ORDER] Saved: {order_id} | {product_name} | ${amount} | {customer_email}")
    except sqlite3.IntegrityError:
        logger.warning(f"[ORDER] Duplicate order: {session_id}")

    # Trigger product delivery
    try:
        trigger_fulfillment(order_id, customer_email, product_name, amount, order_type, product_info)
    except Exception:
        # Processing failed: release the claim so a redelivery can retry
        # instead of being acked as a duplicate.
        release_stripe_webhook_event_claim(event_id)
        raise

    # B3: fulfillment done — mark the event processed so redeliveries are
    # acknowledged as duplicates instead of re-fulfilling.
    mark_stripe_webhook_event_processed(event_id)

    return jsonify({'success': True, 'order_id': order_id}), 200


def _fulfill_postsale_order(order_id, email, product_name, product_info,
                            result):
    """Fulfill a current-offer order (post-sale chain, 2026-12-11).

    Sends the ONE buyer email for the purchase (what they bought, what
    happens next, the single next step). Digital products are delivered
    in that same email via an auto-minted storefront download token —
    no human step stands between payment and product. What "fulfilled"
    records depends on the kind (Loop H2): digital products and
    subscriptions are delivered by the email itself, so a confirmed
    send marks the order delivered with delivered_at recorded (the
    caller carries it into payments-inbox.jsonl and the CRM cadence
    anchors on it). A human service is only CONFIRMED at payment —
    confirmed_at is recorded, delivery stays 'processing', and
    delivered_at waits for the delivery itself to be recorded, so
    the cadence and the Pilot credit window anchor on the truth.
    A failed (or stub-mode, i.e. unconfigured) send records neither:
    the payment stays captured and the order stays 'processing'.
    """
    from sincor2 import postsale as _postsale

    offer = _postsale.OFFERS_BY_KEY.get(product_info.get('postsale_key'))
    if offer is None:
        logger.error(f"[POSTSALE] No offer record for {product_name} "
                     f"(order {order_id}) — fulfillment skipped")
        result['message'] = 'Order received and being processed.'
        result['delivered'] = False
        return result

    first_name = (product_info.get('buyer_first_name')
                  or _postsale.first_name_from({}, email))
    buyer_name = (product_info.get('buyer_name')
                  or _postsale.first_name_from({}, email))

    delivery_url = f'/my-orders?email={email}'
    if offer['kind'] == 'digital':
        try:
            from sincor2.storefront import mint_download_token
            try:
                from flask import current_app
                secret = current_app.config.get('SECRET_KEY', '')
            except Exception:
                secret = os.environ.get('SECRET_KEY', '')
            token = mint_download_token(offer['store_slug'],
                                        secret=secret)
            delivery_url = (f"{_postsale.SITE_BASE}/store/download/"
                            f"{offer['store_slug']}?token={token}")
        except Exception as exc:
            logger.error(f"[POSTSALE] Token mint failed for {order_id}: "
                         f"{exc}")
            result['message'] = 'Order received and being processed.'
            result['delivered'] = False
            return result

    subject, text_body = _postsale.build_purchase_email(
        offer, first_name, order_id,
        delivery_url if offer['kind'] == 'digital' else '')

    email_sent = False
    if email_sender:
        try:
            email_result = email_sender.send_purchase_email(
                customer_email=email,
                customer_name=buyer_name,
                subject=subject,
                text_content=text_body,
                order_id=order_id,
                product_key=offer['key'],
            )
            # Loop M2 (2026-12-11): 'stub' means the email service is
            # NOT configured and nothing was sent. Counting it as sent
            # would mark orders delivered with the only copy of a
            # download token sitting in an unsent email.
            email_sent = email_result.get('status') == 'sent'
            if email_result.get('status') == 'stub':
                logger.critical(
                    f"[POSTSALE] Email service not configured — "
                    f"purchase email for {order_id} ({offer['key']}) "
                    f"was NOT sent; order left unconfirmed/undelivered")
            logger.info(f"[POSTSALE] Purchase email for {order_id} "
                        f"({offer['key']}): {email_result.get('status')}")
        except Exception as exc:
            logger.error(f"[POSTSALE] Purchase email failed for "
                         f"{order_id}: {exc}")
    result['email_sent'] = email_sent
    result['next_steps'] = [offer['next_step']]

    if not email_sent:
        result['message'] = 'Order received and being processed.'
        result['delivered'] = False
        return result

    if offer['kind'] == 'service':
        # Loop H2 (2026-12-11): a human service is NOT delivered at
        # payment time — the scope call / review has not happened.
        # Record the truthful anchor (confirmed_at: paid + booked in,
        # buyer emailed) and leave delivery_status='processing' with
        # delivered_at unset until the delivery itself is recorded,
        # so the CRM cadence and the Pilot credit window anchor on
        # the delivery, not the payment. Subscriptions and digital
        # products ARE delivered by the email itself and keep the
        # delivered block below.
        confirmed_at = datetime.utcnow().isoformat()
        try:
            db = get_db()
            row = db.execute(
                "SELECT metadata FROM orders WHERE order_id=?",
                (order_id,)).fetchone()
            metadata = {}
            if row is not None:
                try:
                    metadata = json.loads(row[0] or '{}')
                except (TypeError, ValueError):
                    metadata = {}
            metadata['confirmed_at'] = confirmed_at
            metadata['postsale_product'] = offer['key']
            db.execute(
                "UPDATE orders SET metadata=?, updated_at=? "
                "WHERE order_id=?",
                (json.dumps(metadata),
                 datetime.utcnow().isoformat(), order_id))
            db.commit()
        except Exception as exc:
            logger.error(f"[POSTSALE] Confirmation record failed for "
                         f"{order_id}: {exc}")
            result['delivered'] = False
            return result
        result['message'] = (f"Your {product_name} purchase is "
                             f"confirmed and booked in.")
        result['confirmed'] = True
        result['confirmed_at'] = confirmed_at
        result['delivered'] = False
        logger.info(f"[POSTSALE] Confirmed {offer['key']} order "
                    f"{order_id} for {email} (delivery pending)")
        return result

    delivered_at = datetime.utcnow().isoformat()
    try:
        db = get_db()
        row = db.execute(
            "SELECT metadata FROM orders WHERE order_id=?",
            (order_id,)).fetchone()
        metadata = {}
        if row is not None:
            try:
                metadata = json.loads(row[0] or '{}')
            except (TypeError, ValueError):
                metadata = {}
        metadata['delivered_at'] = delivered_at
        metadata['postsale_product'] = offer['key']
        db.execute(
            "UPDATE orders SET delivery_status='delivered', "
            "delivery_url=?, metadata=?, updated_at=? WHERE order_id=?",
            (delivery_url, json.dumps(metadata),
             datetime.utcnow().isoformat(), order_id))
        db.commit()
    except Exception as exc:
        logger.error(f"[POSTSALE] Delivery record failed for "
                     f"{order_id}: {exc}")
        result['delivered'] = False
        return result

    result['message'] = (f"Your {product_name} purchase is confirmed "
                         f"and delivered.")
    result['delivered'] = True
    result['delivered_at'] = delivered_at
    result['delivery_url'] = delivery_url
    logger.info(f"[POSTSALE] Delivered {offer['key']} order {order_id} "
                f"to {email}")
    return result


def trigger_fulfillment(order_id, email, product_name, amount, order_type, product_info):
    """
    Trigger asset delivery based on product type.
    Includes sending thank-you email for subscription orders.
    Returns delivery result dict.
    """
    result = {'message': '', 'next_steps': [], 'email_sent': False}

    # C4: route value-granting fulfillment through the effect boundary BEFORE
    # any delivery. Fail-closed: a denied intent aborts fulfillment.
    # W-80: the treasury HALT file is consulted explicitly — a tripped
    # (or unreadable/tampered) halt denies fulfillment via the money gate.
    try:
        from sincor2.governance.money_gate import (
            check_money_effect,
            treasury_halt_tripped,
        )
    except ImportError:
        try:
            from src.sincor2.governance.money_gate import (  # type: ignore
                check_money_effect,
                treasury_halt_tripped,
            )
        except ImportError as exc:
            logger.critical(
                "[FULFILL] money gate unavailable (%s) — fulfillment DENIED "
                "for %s (fail closed)", exc, order_id)
            result['message'] = 'Fulfillment blocked by governance gate.'
            return result
    allowed, gate_reason = check_money_effect(
        effect_type="payment.transfer",
        payload={"order_id": order_id, "amount": amount,
                 "order_type": order_type, "product_name": product_name},
        agent_id="billing_fulfillment",
        risk_tier="high",
        idempotency_key=f"fulfill-{order_id}",
        target="order_fulfillment",
        estimated_cost=float(amount or 0),
        kill_switch_tripped=treasury_halt_tripped(),
    )
    if not allowed:
        logger.critical(
            "[FULFILL] effect boundary denied fulfillment for %s: %s",
            order_id, gate_reason)
        result['message'] = 'Fulfillment blocked by governance gate.'
        return result

    # Current offers (post-sale chain, 2026-12-11): the buyer receives
    # the plain-words purchase email, digital products are delivered by
    # an auto-minted download token, and the delivery is recorded on
    # the order so the CRM cadence can anchor on it.
    if order_type in ('postsale_service', 'postsale_subscription',
                      'postsale_digital'):
        return _fulfill_postsale_order(
            order_id, email, product_name, product_info, result)

    # First, determine all the delivery details
    agent_count = product_info.get('agents', 10)

    if order_type == 'subscription':
        # Subscription: Activate account + agents immediately
        result['message'] = f'Your {product_name} plan is ACTIVE! {agent_count} AI agents are now working for you.'
        result['next_steps'] = [
            'Check your email for login credentials and training guides',
            f'Access your dashboard with {agent_count} active AI agents',
            'Your agents will begin generating leads and content within 24 hours'
        ]
        logger.info(f"[FULFILL] Subscription activated: {product_name} ({agent_count} agents) for {email}")

        # Update delivery status to delivered
        db = get_db()
        db.execute(
            "UPDATE orders SET delivery_status='delivered', updated_at=? WHERE order_id=?",
            (datetime.utcnow().isoformat(), order_id)
        )
        db.commit()

        # Send thank-you email with training guides
        if email_sender:
            try:
                customer_name = email.split('@')[0].title()
                tier = product_name if product_name in ['Starter', 'Professional', 'Enterprise'] else 'Professional'

                # Build download URLs
                download_urls = {
                    'starter': f'/files/guides/sincor-starter-guide-{order_id}.pdf',
                    'professional': f'/files/guides/sincor-professional-guide-{order_id}.pdf',
                    'enterprise': f'/files/guides/sincor-enterprise-guide-{order_id}.pdf',
                    'quickstart': f'/files/guides/quickstart-checklist-{order_id}.pdf'
                }

                email_result = email_sender.send_thank_you_email(
                    customer_email=email,
                    customer_name=customer_name,
                    tier=tier,
                    order_id=order_id,
                    download_urls=download_urls
                )

                result['email_sent'] = email_result.get('status') in ['sent', 'stub']
                logger.info(f"[EMAIL] Thank-you email for {email}: {email_result.get('status')}")

            except Exception as e:
                logger.error(f"[EMAIL] Error sending thank-you email for {order_id}: {e}")
                result['email_sent'] = False

    elif order_type == 'bi_report':
        # BI Report: Queue for generation (delivered within 48h)
        sections = product_info.get('sections', [])
        pages = product_info.get('pages', 20)
        result['message'] = f'Your {product_name} is being generated! {pages}-page report with {len(sections)} sections.'
        result['next_steps'] = [
            'Report generation started automatically',
            f'You will receive a {pages}-page report within 48 hours',
            'Download link will be emailed and available at /my-orders'
        ]
        logger.info(f"[FULFILL] BI Report queued: {product_name} ({pages} pages) for {email}")

    elif order_type == 'content':
        # Content Package: Queue for creation
        pieces = product_info.get('pieces', '1-5')
        days = product_info.get('delivery_days', 7)
        result['message'] = f'Your content package is in production! {pieces} pieces being created.'
        result['next_steps'] = [
            f'Content creation started - {pieces} professional pieces',
            f'Expected delivery within {days} business days',
            'Download link will be emailed and available at /my-orders'
        ]
        logger.info(f"[FULFILL] Content Package queued: {product_name} ({pieces} pieces) for {email}")

    else:
        result['message'] = 'Order received and being processed.'
        result['next_steps'] = ['Check /my-orders for delivery status']
        logger.info(f"[FULFILL] Generic order: {order_id} for {email}")

    return result


# ============================================================================
# PAYMENT SUCCESS PAGE
# ============================================================================

@bp.route('/payment/success')
def payment_success():
    """
    Render payment success page after Stripe checkout.
    """
    session_id = request.args.get('session_id', '')
    order_id = request.args.get('order_id', '')

    # Try to find order in DB
    lookup_id = order_id or session_id
    if lookup_id:
        db = get_db()
        row = db.execute(
            "SELECT * FROM orders WHERE paypal_order_id=? OR order_id=? ORDER BY created_at DESC LIMIT 1",
            (lookup_id, lookup_id)
        ).fetchone()
        if row:
            email = row['customer_email'] if isinstance(row, dict) else row[3]
            oid = row['order_id'] if isinstance(row, dict) else row[1]
            # Redirect to onboarding intake form first, then thank-you
            return redirect(f'/onboarding?email={email}&order_id={oid}')

    return render_template('payment_success.html', order_data=None)


@bp.route('/thank-you/<order_id>')
def thank_you_email(order_id):
    """
    Render the thank-you email template with order and customer personalization.
    This can be used for both email rendering and live preview.
    """
    # Fetch order data from database
    db = get_db()
    row = db.execute(
        "SELECT * FROM orders WHERE order_id=? OR paypal_order_id=? ORDER BY created_at DESC LIMIT 1",
        (order_id, order_id)
    ).fetchone()

    if not row:
        return render_template('error.html', code=404, title='Order Not Found',
                             message=f"Order {order_id} not found."), 404

    order_data = dict(row)
    product_name = order_data.get('product_name', '').strip()

    # Determine tier (Starter, Professional, Enterprise)
    tier_name = product_name if product_name in ['Starter', 'Professional', 'Enterprise'] else 'Enterprise'
    tier_slug = tier_name.lower()

    # Extract customer details
    customer_name = order_data.get('customer_email', 'Customer').split('@')[0].title()

    # Get product info for page count and feature count
    product_info = PRODUCT_CATALOG.get(product_name, {})
    agent_count = product_info.get('agents', 10)
    features = product_info.get('features', [])
    feature_list = ', '.join(features) if features else 'All core features'

    # Determine which tier sections are visible
    tier_flags = {
        'STARTER_SELECTED': tier_name == 'Starter',
        'PROFESSIONAL_SELECTED': tier_name == 'Professional',
        'ENTERPRISE_SELECTED': tier_name == 'Enterprise',
    }

    # Template variables for personalization
    template_vars = {
        'CUSTOMER_NAME': customer_name,
        'CUSTOMER_EMAIL': order_data.get('customer_email', ''),
        'TIER_NAME': tier_name,
        'TIER_SLUG': tier_slug,
        'AGENT_COUNT': agent_count,
        'FEATURE_LIST': feature_list,
        'ACTIVATION_DATE': order_data.get('created_at', '').split('T')[0],
        'PAGE_COUNT': {'Starter': 30, 'Professional': 60, 'Enterprise': 120}.get(tier_name, 30),
        'INTEGRATION_COUNT': {'Starter': 5, 'Professional': 15, 'Enterprise': 25}.get(tier_name, 5),
        'DOWNLOAD_STARTER_GUIDE': f'/files/guides/sincor-starter-guide-{order_data.get("order_id")}.pdf',
        'DOWNLOAD_PROFESSIONAL_GUIDE': f'/files/guides/sincor-professional-guide-{order_data.get("order_id")}.pdf',
        'DOWNLOAD_ENTERPRISE_GUIDE': f'/files/guides/sincor-enterprise-guide-{order_data.get("order_id")}.pdf',
        'DOWNLOAD_QUICKSTART': f'/files/guides/quickstart-checklist-{order_data.get("order_id")}.pdf',
        'DASHBOARD_URL': f'/dashboard?email={order_data.get("customer_email", "")}&order={order_id}',
        'HELP_URL': 'https://help.sincor.com',
        'STATUS_URL': 'https://status.sincor.com',
        'UNSUBSCRIBE': 'mailto:support@getsincor.com?subject=Unsubscribe',
        'COMPANY_ADDRESS': '123 Innovation Drive, Tech City, TC 12345',
        **tier_flags
    }

    logger.info(f"[EMAIL] Rendering thank-you email for {order_id} | {tier_name} | {order_data.get('customer_email')}")

    return render_template('thank_you_purchase_email.html', **template_vars)


@bp.route('/admin/training-vault')
@limiter.limit("500 per minute")
def admin_training_vault():
    """
    Render the training vault dashboard for logged-in customers.
    Shows tier-specific guides, videos, industry guides, and onboarding progress.
    SECURITY: Requires a valid order token (order_id tied to email) or an admin session.
    Email alone is NOT sufficient — prevents trivial enumeration access.
    """
    is_admin = _is_admin_session()
    customer_email = request.args.get('email') or request.args.get('customer_email')
    order_token = sanitize_string((request.args.get('order_id') or '').strip(), max_length=64)

    if is_admin:
        if customer_email and not validate_email(customer_email):
            # Staff usernames are not customer emails — ignore them.
            customer_email = None
    else:
        if not customer_email or not validate_email(customer_email):
            return render_template('error.html', code=401, title='Authentication Required',
                                 message="Please log in to access your training vault."), 401
        if not order_token:
            return render_template('error.html', code=401, title='Authentication Required',
                                 message="Access token required. Check your confirmation email for your order link."), 401

    db = get_db()
    rows = None
    if is_admin and customer_email:
        rows = db.execute(
            "SELECT * FROM orders WHERE customer_email=? AND product_name IN ('Starter', 'Professional', 'Enterprise') "
            "ORDER BY created_at DESC LIMIT 1",
            (customer_email,)
        ).fetchone()
    elif not is_admin:
        rows = db.execute(
            "SELECT * FROM orders WHERE customer_email=? AND order_id=? "
            "AND product_name IN ('Starter', 'Professional', 'Enterprise') LIMIT 1",
            (customer_email, order_token)
        ).fetchone()

    if not rows:
        if is_admin:
            customer_email = customer_email or 'operator@getsincor.com'
            order_data = {
                'order_id': 'operator',
                'customer_email': customer_email,
                'product_name': 'Enterprise',
                'created_at': datetime.utcnow().isoformat(),
            }
        else:
            return render_template('error.html', code=404, title='No Active Subscription',
                                 message="You don't have an active SINCOR subscription. Please purchase one to access training materials."), 404
    else:
        order_data = dict(rows)
        # B4: confirm the order's canonical paid/active state before serving
        # vault materials. Re-reads the order record; never trusts a
        # client-supplied flag or cached status. Admin sessions bypass (server
        # -side trust domain, not a customer claim).
        if not is_admin and not _order_is_paid(order_data):
            return _vault_denied_response(order_data)

    product_name = order_data.get('product_name', 'Enterprise')
    tier_name = product_name if product_name in ['Starter', 'Professional', 'Enterprise'] else 'Enterprise'
    tier_slug = tier_name.lower()

    # Get product info
    product_info = PRODUCT_CATALOG.get(product_name, {})
    agent_count = product_info.get('agents', 10)

    # Determine onboarding progress (default all pending; update based on customer activity)
    onboarding_steps = {
        'GUIDE_DOWNLOADED': False,
        'CONFIG_COMPLETE': False,
        'INTEGRATIONS_ACTIVE': False,
        'WORKFLOW_ACTIVE': False,
        'MULTI_AGENT_ENABLED': tier_name in ['Professional', 'Enterprise'],
        'WHITE_LABEL_ENABLED': tier_name == 'Enterprise',
        'CUSTOM_AGENTS_ENABLED': tier_name == 'Enterprise',
    }

    # Template variables for training vault
    template_vars = {
        'TIER': tier_name,
        'TIER_SLUG': tier_slug,
        'CUSTOMER_EMAIL': customer_email,
        'CUSTOMER_NAME': (customer_email or 'operator').split('@')[0].title(),
        'AGENT_COUNT': agent_count,
        'PAGE_COUNT': {'Starter': 30, 'Professional': 60, 'Enterprise': 120}.get(tier_name, 30),
        'INTEGRATION_COUNT': {'Starter': 5, 'Professional': 15, 'Enterprise': 25}.get(tier_name, 5),
        # Tier conditional flags for template
        'STARTER': tier_name == 'Starter',
        'PROFESSIONAL': tier_name == 'Professional',
        'ENTERPRISE': tier_name == 'Enterprise',
        # Onboarding status flags
        'GUIDE_DOWNLOADED': onboarding_steps['GUIDE_DOWNLOADED'],
        'CONFIG_COMPLETE': onboarding_steps['CONFIG_COMPLETE'],
        'INTEGRATIONS_ACTIVE': onboarding_steps['INTEGRATIONS_ACTIVE'],
        'WORKFLOW_ACTIVE': onboarding_steps['WORKFLOW_ACTIVE'],
        # Download URLs (these would point to actual PDF files in production)
        'DOWNLOAD_GUIDE_URL': f'/files/guides/sincor-{tier_slug}-guide-{order_data.get("order_id")}.pdf',
        'VIEW_GUIDE_URL': f'/guides/{tier_slug}-guide-online',
        'DOWNLOAD_QUICKSTART': f'/files/guides/quickstart-{order_data.get("order_id")}.pdf',
        'DOWNLOAD_CONFIG_TEMPLATE': f'/files/templates/config-template-{tier_slug}-{order_data.get("order_id")}.xlsx',
    }

    logger.info(f"[VAULT] Training vault accessed: {customer_email} | {tier_name}")

    return render_template('admin_training_vault.html', **template_vars)


@bp.route('/files/guides/<filename>', methods=['GET'])
@limiter.limit("2000 per hour")
def download_guide(filename):
    """
    Serve training guide PDF files.
    Generates PDF on first request, caches for subsequent requests.
    SECURITY: Requires email + order_id query params to verify the requester
    actually owns an order � prevents downloading guides without paying.
    """
    # Verify ownership: email + order_id must match a real order
    req_email = validate_email(request.args.get('email', ''))
    req_order = sanitize_string(request.args.get('order_id', ''), max_length=64)

    if not _is_admin_session():
        if not req_email or not req_order:
            return jsonify({'error': 'Authentication required. Include email and order_id params.'}), 401

        db = get_db()
        # B4: re-read the canonical order record and require a paid/active
        # payment_status before serving any vault material.
        order_row = db.execute(
            "SELECT order_id, payment_status FROM orders WHERE customer_email=? AND order_id=? LIMIT 1",
            (req_email, req_order)
        ).fetchone()
        if not order_row:
            logger.warning(f'[DOWNLOAD] Unauthorized guide access attempt: {req_email} / {req_order} from {request.remote_addr}')
            return jsonify({'error': 'Order not found or access denied'}), 403
        if not _order_is_paid(order_row):
            order_status = str(order_row["payment_status"] or "").strip().lower()
            logger.warning(f'[DOWNLOAD] Denied guide for unpaid order: {req_email} / {req_order} (status={order_status})')
            if order_status == "pending":
                return jsonify({'error': 'Payment pending. Materials unlock once payment completes.'}), 402
            return jsonify({'error': 'Order is not in a paid state. Access denied.'}), 403

        # Verify the filename contains this order_id (so you can only download your own guide)
        if req_order not in filename:
            logger.warning(f'[DOWNLOAD] Order/filename mismatch: {req_order} vs {filename} from {request.remote_addr}')
            return jsonify({'error': 'Access denied'}), 403

    # Validate filename to prevent directory traversal
    if '..' in filename or '/' in filename or '\\' in filename:
        return jsonify({'error': 'Invalid filename'}), 400

    if not filename.endswith('.pdf'):
        return jsonify({'error': 'Only PDF files allowed'}), 400

    # Whitelist allowed filename patterns
    ALLOWED_GUIDE_PATTERNS = [
        'sincor-starter-guide-',
        'sincor-professional-guide-',
        'sincor-enterprise-guide-',
        'quickstart-checklist-'
    ]
    if not any(filename.startswith(pattern) for pattern in ALLOWED_GUIDE_PATTERNS):
        return jsonify({'error': 'Invalid guide filename'}), 400

    # Check if file already exists
    filepath = Path(pdf_guides_dir) / filename
    if filepath.exists():
        logger.info(f"[DOWNLOAD] Serving cached guide: {filename}")
        try:
            return send_file(
                filepath,
                mimetype='application/pdf',
                as_attachment=True,
                download_name=filename
            )
        except Exception as e:
            logger.error(f"[DOWNLOAD] Error serving file {filename}: {e}")
            return jsonify({'error': 'Error serving file'}), 500

    # PDF doesn't exist, try to generate it
    if not pdf_generator:
        return jsonify({'error': 'PDF generation not available'}), 503

    try:
        # Extract tier and order_id from filename
        if 'starter' in filename:
            order_id = filename.replace('sincor-starter-guide-', '').replace('.pdf', '')
            filepath, pages = pdf_generator.generate_starter_guide(order_id)
        elif 'professional' in filename:
            order_id = filename.replace('sincor-professional-guide-', '').replace('.pdf', '')
            filepath, pages = pdf_generator.generate_professional_guide(order_id)
        elif 'enterprise' in filename:
            order_id = filename.replace('sincor-enterprise-guide-', '').replace('.pdf', '')
            filepath, pages = pdf_generator.generate_enterprise_guide(order_id)
        elif 'quickstart' in filename:
            order_id = filename.replace('quickstart-checklist-', '').replace('.pdf', '')
            filepath, pages = pdf_generator.generate_quickstart_checklist(order_id)
        else:
            return jsonify({'error': 'Unknown guide type'}), 400

        logger.info(f"[DOWNLOAD] Generated and serving guide: {filename} ({pages} pages)")

        return send_file(
            filepath,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=filename
        )

    except Exception as e:
        logger.error(f"[DOWNLOAD] Error generating guide {filename}: {e}")
        return jsonify({'error': 'Could not generate PDF. Please contact support.'}), 500


@bp.route('/payment/cancel')
def payment_cancel():
    """Render payment cancelled page."""
    return render_template('payment_cancel.html')


# ============================================================================
# ORDER MANAGEMENT
# ============================================================================

@bp.route('/my-orders')
def my_orders_page():
    """Render My Orders page where customers can view/download purchases."""
    return render_template('my_orders.html')


@bp.route('/api/orders/<email>', methods=['GET'])
@limiter.limit("200 per minute")
def get_customer_orders(email):
    """
    Get all orders for a customer by email.
    AUDIT P1 finding 2: requires authentication. The caller must present a
    JWT (Authorization header or access_token cookie) whose identity is the
    requested email (case-insensitive); admins may query any email.
    """
    identity = _request_jwt_identity()
    if not identity:
        return jsonify({'error': 'Authentication required'}), 401
    email = validate_email(email)
    if not email:
        return jsonify({'error': 'Invalid email format'}), 400
    if not (_is_admin_identity(identity) or str(identity).lower() == email.lower()):
        logger.warning(
            "[ORDERS] Forbidden order lookup: identity=%r requested=%r from %s",
            identity, email, request.remote_addr,
        )
        return jsonify({'error': 'Forbidden'}), 403

    db = get_db()
    rows = db.execute(
        "SELECT * FROM orders WHERE customer_email=? ORDER BY created_at DESC",
        (email,)
    ).fetchall()

    orders = []
    for row in rows:
        orders.append({
            'order_id': row['order_id'],
            'product_name': row['product_name'],
            'amount': row['amount'],
            'currency': row['currency'],
            'payment_status': row['payment_status'],
            'delivery_status': row['delivery_status'],
            'delivery_url': row['delivery_url'],
            'order_type': row['order_type'],
            'created_at': row['created_at']
        })

    # Always return 200 to prevent email enumeration
    return jsonify({
        'success': True,
        'email': email,
        'orders': orders,
        'count': len(orders)
    }), 200


@bp.route('/api/orders', methods=['GET'])
@jwt_required()
def list_all_orders():
    """Admin endpoint: list all orders. Requires valid admin JWT."""
    current_user = get_jwt_identity()
    if not _ct_eq(str(current_user or '').lower(), _admin_username().lower()):
        return jsonify({'error': 'Forbidden'}), 403
    db = get_db()
    rows = db.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT 100").fetchall()
    orders = [dict(row) for row in rows]
    return jsonify({'success': True, 'orders': orders, 'count': len(orders)}), 200


# ============================================================================
# SIN TOKEN AIRDROP
# ============================================================================

@bp.route('/sin-airdrop')
def sin_airdrop():
    """SIN Token Airdrop funnel page."""
    return render_template('sin-airdrop.html')


def _airdrop_db_path():
    """SQLite store for airdrop registrations (persistent data dir)."""
    from sincor2.data_paths import data_dir

    return data_dir() / "airdrop_registrations.db"


def _airdrop_conn():
    import sqlite3

    conn = sqlite3.connect(_airdrop_db_path())
    conn.execute(
        """CREATE TABLE IF NOT EXISTS airdrop_registrations (
               wallet TEXT PRIMARY KEY,
               created_at TEXT NOT NULL,
               source TEXT,
               utm_source TEXT,
               utm_medium TEXT,
               utm_campaign TEXT,
               ip_hash TEXT
           )""")
    return conn


def _airdrop_ip_hash() -> str | None:
    """SHA-256 of the caller IP — the raw IP is never stored."""
    import hashlib

    raw = (request.remote_addr or "").strip()
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _record_airdrop_registration(wallet, source, utm, ip_hash) -> bool:
    """Insert one registration; True when newly inserted, False when
    the wallet was already registered (idempotent — no second row)."""
    conn = _airdrop_conn()
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO airdrop_registrations"
            " (wallet, created_at, source, utm_source, utm_medium,"
            " utm_campaign, ip_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (wallet, datetime.now(timezone.utc).isoformat(), source,
             utm.get("source"), utm.get("medium"), utm.get("campaign"),
             ip_hash))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


@bp.route('/api/airdrop/register', methods=['POST'])
@limiter.limit("200 per minute")
def register_airdrop():
    """Register wallet for SIN token airdrop (persisted, idempotent)."""
    data = request.get_json(silent=True) or {}
    raw_wallet = data.get('wallet', '')

    wallet = validate_wallet(raw_wallet)
    if not wallet:
        return jsonify({'error': 'Invalid or missing wallet address (must be 0x + 40 hex chars)'}), 400

    wallet = wallet.lower()
    source = sanitize_string(data.get('source', ''), max_length=100) or None
    utm = {
        'source': sanitize_string(
            data.get('utm_source', ''), max_length=100) or None,
        'medium': sanitize_string(
            data.get('utm_medium', ''), max_length=100) or None,
        'campaign': sanitize_string(
            data.get('utm_campaign', ''), max_length=100) or None,
    }
    try:
        inserted = _record_airdrop_registration(
            wallet, source, utm, _airdrop_ip_hash())
    except Exception:
        # Never claim a registration that was not persisted.
        logger.exception("[AIRDROP] Registration store unavailable")
        return jsonify({'error': 'registration_unavailable'}), 503

    if not inserted:
        return jsonify({
            'status': 'already_registered',
            'message': 'Wallet already registered for SIN airdrop',
            'wallet': wallet
        }), 200

    logger.info(f"[AIRDROP] New registration: {wallet}")
    return jsonify({
        'status': 'success',
        'message': 'Successfully registered for SIN airdrop',
        'wallet': wallet
    }), 201


@bp.route('/api/airdrop/stats', methods=['GET'])
def airdrop_stats():
    """Admin-only aggregate: total airdrop registrations (count only).

    Gated twice, mirroring /api/waitlist/stats: mvp_app runs
    _require_admin as a before_request guard over this path, and this
    handler re-checks admin itself before reading the store.
    """
    denied = _require_admin(request)
    if denied is not None:
        return denied
    conn = _airdrop_conn()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM airdrop_registrations").fetchone()[0]
    finally:
        conn.close()
    return jsonify({'status': 'success', 'total_registrations': count}), 200



@bp.route('/api/crypto/checkout', methods=['POST'])
def crypto_checkout():
    """RETIRED (Wren PR 3, 2026-11-04): legacy direct crypto checkout.

    The rail checkout is the only supported payment path. This route
    returns 410 Gone unconditionally — regardless of whether
    BASE_PAYMENT_ADDRESS is configured or of any query/body parameters —
    and never persists a checkout expectation, creates an order, or
    triggers a fulfillment.
    """
    return jsonify({'error': 'use_rail_checkout'}), 410


def _unique_id_suffix() -> str:
    """Random suffix for timestamp-based ids (DW-308 REPAIR 3, S1/S2).

    A bare second-resolution timestamp is predictable and collides for
    any two ids minted in the same second; the random suffix makes the
    id unique and unguessable while keeping the readable prefix.
    """
    import secrets

    return secrets.token_hex(4)


def _ensure_crypto_checkout_table(db):
    db.execute(
        '''CREATE TABLE IF NOT EXISTS crypto_checkouts
           (payment_id TEXT PRIMARY KEY,
            currency TEXT NOT NULL,
            token_address TEXT NOT NULL DEFAULT '',
            expected_atomic INTEGER NOT NULL,
            amount_usd REAL NOT NULL,
            wallet TEXT,
            product_name TEXT NOT NULL DEFAULT '',
            settled_tx_hash TEXT,
            settled_at TEXT,
            created_at TEXT NOT NULL)'''
    )
    # DW-308 REPAIR 3: columns added after the table first shipped —
    # add them to pre-existing tables (S1b product binding, S3
    # consumption marker).
    columns = {row[1] for row in db.execute(
        'PRAGMA table_info(crypto_checkouts)')}
    altered = False
    if 'product_name' not in columns:
        db.execute(
            "ALTER TABLE crypto_checkouts "
            "ADD COLUMN product_name TEXT NOT NULL DEFAULT ''")
        altered = True
    if 'settled_tx_hash' not in columns:
        db.execute(
            'ALTER TABLE crypto_checkouts ADD COLUMN settled_tx_hash TEXT')
        altered = True
    if 'settled_at' not in columns:
        db.execute(
            'ALTER TABLE crypto_checkouts ADD COLUMN settled_at TEXT')
        altered = True
    if altered:
        db.commit()


def _persist_crypto_checkout(payment_id, currency, token_address,
                             expected_atomic, amount_usd, wallet,
                             product_name=''):
    """Record the server-side expectation for a crypto checkout.

    DW-308 REPAIR 3 (S1): plain INSERT — an existing record is NEVER
    overwritten. A payment_id collision raises sqlite3.IntegrityError
    (after rolling back the failed statement); the caller regenerates
    the id and retries.
    """
    db = get_db()
    _ensure_crypto_checkout_table(db)
    try:
        db.execute(
            '''INSERT INTO crypto_checkouts
               (payment_id, currency, token_address, expected_atomic,
                amount_usd, wallet, product_name, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            (payment_id, currency, token_address, int(expected_atomic),
             float(amount_usd), wallet, product_name or '',
             datetime.utcnow().isoformat()),
        )
    except sqlite3.IntegrityError:
        db.rollback()
        raise
    db.commit()


def _crypto_checkout_record(payment_id):
    """The persisted checkout expectation for *payment_id*, or None."""
    db = get_db()
    _ensure_crypto_checkout_table(db)
    row = db.execute(
        '''SELECT currency, token_address, expected_atomic, amount_usd,
                  product_name, settled_tx_hash
           FROM crypto_checkouts WHERE payment_id=?''',
        (payment_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        'currency': row[0],
        'token_address': row[1],
        'expected_atomic': int(row[2]),
        'amount_usd': row[3],
        'product_name': row[4] or '',
        'settled_tx_hash': row[5] or '',
    }


def _settled_transfer_total(receipt, token_address, recipient_address) -> int:
    """Summed value (atomic units) of *receipt*'s qualifying payment
    Transfer logs.

    DW-308: a mined receipt with status 0x1 is NOT settlement proof by
    itself — the payment recipient appears ONLY in the Transfer event
    (the receipt's own `to` names the token contract for ERC-20
    payments), and a bare value-less call to the recipient produces a
    successful receipt with no Transfer event at all.

    DW-308 REPAIR (Builder B): a Transfer event is not proof either,
    unless it is the EXPECTED one. A log qualifies only when it was
    emitted by *token_address* (the expected payment token contract —
    a Transfer from any other contract settles nothing), pays
    *recipient_address*, and is not flagged `removed` (reorged out).
    Log parsing mirrors the in-repo reference,
    ``platform_payments._parse_transfer_logs``; the caller compares the
    SUM against the expected amount, so split payments across several
    logs settle exactly like one full payment.
    """
    if not token_address or not recipient_address:
        return 0
    from sincor2.platform_payments import _parse_transfer_logs

    live_logs = [log for log in receipt.get('logs') or []
                 if not log.get('removed')]
    # DW-308 REPAIR 3 (S4): a log listed twice in one receipt (same
    # transactionHash + logIndex) is ONE transfer — the reference
    # parser sums every entry it is handed, so duplicates are dropped
    # HERE (platform_payments is shared with other consumers and keeps
    # its current behavior). Logs without a logIndex cannot be told
    # apart this way and are kept as-is.
    seen_logs = set()
    unique_logs = []
    for log in live_logs:
        log_index = log.get('logIndex')
        if log_index is not None:
            key = (
                str(log.get('transactionHash')
                    or receipt.get('transactionHash') or '').lower(),
                _log_index_key(log_index),
            )
            if key in seen_logs:
                continue
            seen_logs.add(key)
        unique_logs.append(log)
    try:
        transfers = _parse_transfer_logs(
            {**receipt, 'logs': unique_logs}, token_address, recipient_address)
    except (ValueError, TypeError, AttributeError):
        return 0
    return sum(t['amount_atomic'] for t in transfers)


def _log_index_key(value):
    """Normalize a receipt logIndex (int, decimal or 0x-hex) so the
    same index compares equal in any representation."""
    if isinstance(value, int):
        return ('n', value)
    text = str(value).strip().lower()
    try:
        return ('n', int(text, 16) if text.startswith('0x') else int(text))
    except ValueError:
        return ('s', text)


@bp.route('/api/crypto/verify-payment', methods=['POST'])
@limiter.limit("200 per minute")
def crypto_verify_payment():
    """RETIRED (Wren PR 3, 2026-11-04): legacy direct payment verify.

    The previous handler verified a caller-claimed tx_hash on-chain and
    fulfilled directly, bypassing the rail settlement path whenever
    BASE_PAYMENT_ADDRESS was set. This route now returns 410 Gone
    unconditionally — regardless of environment variables or any
    query/body parameters — and never creates an order row or a
    fulfillment record. Settlement runs only through the rail flow.
    """
    return jsonify({'error': 'use_rail_checkout'}), 410


# ============================================================================
# SUBSCRIPTION CANCELLATION
# ============================================================================

@bp.route('/api/cancel-subscription', methods=['POST'])
@limiter.limit("20 per minute")
def cancel_subscription():
    """Cancel subscription — wallet/SINC by default; legacy Stripe if enabled.

    AUDIT P1 finding 3: requires authentication. The caller's JWT identity
    must own the subscription being cancelled (email match, case-insensitive);
    admins may cancel any subscription. Returns 403 on owner mismatch.
    """
    identity = _request_jwt_identity()
    if not identity:
        return jsonify({'error': 'Authentication required'}), 401
    is_admin = bool(_is_admin_identity(identity))
    identity_email = str(identity).lower()

    data = request.get_json(silent=True) or {}
    email = validate_email(data.get('email', ''))
    wallet = validate_wallet(data.get('wallet', ''))
    reason = sanitize_string(data.get('reason', 'No reason provided'), max_length=500)
    subscription_id = sanitize_string(data.get('subscription_id', ''), max_length=200)

    if not email and not wallet:
        return jsonify({'error': 'email or wallet required'}), 400

    if not is_admin:
        # Email-scoped requests must target the caller's own email.
        if email and email != identity_email:
            logger.warning(
                "[CANCEL] Forbidden: identity=%r tried to cancel email=%r from %s",
                identity, email, request.remote_addr,
            )
            return jsonify({'error': 'Forbidden'}), 403
        # Wallet-scoped requests must target a wallet whose active
        # subscription is registered to the caller's email.
        if wallet:
            try:
                from sincor2.platform_payments import list_subscriptions
                subs = list_subscriptions(wallet)
                active = [s for s in subs if s.get('status') == 'active']
                owned = [
                    s for s in active
                    if str(s.get('email') or '').lower() == identity_email
                ]
            except Exception as e:
                logger.error(f"[CANCEL] Subscription ownership lookup failed: {e}")
                return jsonify({'error': 'Could not verify subscription ownership'}), 503
            if not active:
                return jsonify({'error': 'No active subscription found for this wallet'}), 404
            if not owned:
                logger.warning(
                    "[CANCEL] Forbidden: identity=%r tried to cancel wallet=%r from %s",
                    identity, wallet, request.remote_addr,
                )
                return jsonify({'error': 'Forbidden'}), 403

    logger.info(f"[CANCEL] Request by={identity} email={email} wallet={wallet} sub={subscription_id} reason={reason}")

    if not fiat_payments_enabled() and wallet and PLATFORM_PAYMENTS_AVAILABLE:
        try:
            from sincor2.platform_payments import cancel_wallet_subscriptions
            n = cancel_wallet_subscriptions(wallet)
            return jsonify({
                'ok': True,
                'cancelled': n,
                'message': 'SINC subscription marked cancelled. No further renewals required.',
            }), 200
        except Exception as e:
            logger.error(f"[CANCEL] Wallet cancel error: {e}")

    if not fiat_payments_enabled():
        return jsonify({
            'ok': True,
            'message': 'SINC billing: simply do not renew at /buy. Email support@getsincor.com to confirm.',
        }), 200

    # Legacy Stripe cancellation
    if STRIPE_AVAILABLE and stripe_processor and stripe_processor.enabled:
        try:
            import stripe as stripe_lib
            stripe_lib.api_key = stripe_processor.api_key

            # Find the customer
            customers = stripe_lib.Customer.list(email=email, limit=1)
            if customers and customers.data:
                customer = customers.data[0]
                # Find active subscriptions
                subs = stripe_lib.Subscription.list(customer=customer.id, status='active', limit=10)
                if subs and subs.data:
                    cancelled = []
                    for sub in subs.data:
                        if not subscription_id or sub.id == subscription_id:
                            stripe_lib.Subscription.cancel(sub.id)
                            cancelled.append(sub.id)
                            logger.info(f"[CANCEL] Stripe sub cancelled: {sub.id} for {email}")

                    if cancelled:
                        # Notify customer
                        email_sender = get_email_sender()
                        if email_sender:
                            try:
                                email_sender.send_email(
                                    to=email,
                                    subject='Your SINCOR subscription has been cancelled',
                                    html_content=f'''
                                        <h2>Subscription Cancelled</h2>
                                        <p>Your SINCOR subscription has been cancelled successfully.</p>
                                        <p>You will retain access until the end of your current billing period.</p>
                                        <p>If you cancelled by mistake or have questions, reply to this email or
                                        contact <a href="mailto:support@getsincor.com">support@getsincor.com</a>.</p>
                                        <p>We'd love to know how we can improve: {reason}</p>
                                    '''
                                )
                            except Exception as mail_err:
                                logger.warning(f"[CANCEL] Could not send cancellation email: {mail_err}")

                        return jsonify({
                            'success': True,
                            'message': 'Subscription cancelled successfully. You retain access until the end of your billing period.',
                            'cancelled_subscriptions': cancelled
                        }), 200

            # No active subscription found via Stripe
            logger.info(f"[CANCEL] No active Stripe subscription found for {email}")

        except Exception as e:
            logger.error(f"[CANCEL] Stripe cancellation error: {e}")

    # Fallback: log request and notify support
    db = get_db()
    try:
        db.execute(
            '''INSERT OR IGNORE INTO orders
               (order_id, paypal_order_id, customer_email, product_name, amount,
                currency, payment_status, delivery_status, delivery_url, order_type,
                created_at, updated_at, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (
                f"CANCEL-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}", subscription_id or 'manual',
                email, 'CANCELLATION REQUEST', 0, 'USD', 'cancellation_requested',
                'pending', '', 'cancellation',
                datetime.utcnow().isoformat(), datetime.utcnow().isoformat(),
                json.dumps({'reason': reason, 'subscription_id': subscription_id})
            )
        )
        db.commit()
    except Exception as db_err:
        logger.warning(f"[CANCEL] Could not log cancellation to DB: {db_err}")

    # Notify support
    email_sender = get_email_sender()
    if email_sender:
        try:
            support_email = os.environ.get('SUPPORT_EMAIL', 'support@getsincor.com')
            email_sender.send_email(
                to=support_email,
                subject=f'[ACTION REQUIRED] Cancellation Request: {email}',
                html_content=f'''
                    <h2>Subscription Cancellation Request</h2>
                    <p><strong>Customer:</strong> {email}</p>
                    <p><strong>Subscription ID:</strong> {subscription_id or "Not provided"}</p>
                    <p><strong>Reason:</strong> {reason}</p>
                    <p><strong>Time:</strong> {datetime.utcnow().isoformat()} UTC</p>
                    <p>Please cancel this subscription in PayPal and confirm with the customer.</p>
                '''
            )
        except Exception as mail_err:
            logger.warning(f"[CANCEL] Could not notify support: {mail_err}")

    return jsonify({
        'success': True,
        'message': 'Cancellation request received. Our team will process it within 24 hours and confirm via email. You retain access until cancelled.',
    }), 200


# ============================================================================
# PAYPAL DISPUTE / IPN WEBHOOK
# ============================================================================

#: The store's configured email: postsale/storefront mail runs as
#: this address, and it is SINCOR's PayPal merchant email unless
#: PAYPAL_MERCHANT_EMAIL overrides it (W-250 receiver binding).
_PAYPAL_DEFAULT_MERCHANT_EMAIL = 'court@getsincor.com'


def _paypal_sandbox_mode() -> bool:
    return (os.environ.get('PAYPAL_SANDBOX', 'false').lower() == 'true'
            or os.environ.get('PAYPAL_ENV', 'live') == 'sandbox')


def _paypal_merchant_emails() -> set:
    """Merchant receiver emails an IPN may be addressed to (W-250).

    PAYPAL_MERCHANT_EMAIL (comma-separated) wins. Otherwise the
    store's configured email. Empty only in sandbox mode with
    nothing configured: the sandbox account's receiver is its
    sandbox address, which this deployment cannot know — and
    sandbox moves no real money.
    """
    raw = os.environ.get('PAYPAL_MERCHANT_EMAIL', '')
    emails = {part.strip().lower() for part in raw.split(',')
              if part.strip()}
    if emails:
        return emails
    if _paypal_sandbox_mode():
        return set()
    return {_PAYPAL_DEFAULT_MERCHANT_EMAIL}


def _ipn_receiver_is_ours(ipn_data: dict) -> bool:
    """W-250: is this verified IPN addressed to SINCOR's account?

    VERIFIED (cmd=_notify-validate) proves PayPal generated the
    message — not that SINCOR was the payee. A genuine IPN always
    carries receiver_email / receiver_id; a missing receiver is a
    mismatch. A configured PAYPAL_MERCHANT_ID binds on receiver_id
    alone (immutable per account); otherwise receiver_email must
    match the configured merchant email(s).
    """
    receiver_email = (ipn_data.get('receiver_email')
                      or '').strip().lower()
    receiver_id = (ipn_data.get('receiver_id') or '').strip()
    merchant_id = os.environ.get('PAYPAL_MERCHANT_ID', '').strip()
    if merchant_id and receiver_id and receiver_id == merchant_id:
        return True
    emails = _paypal_merchant_emails()
    if not emails:
        # Sandbox with no configured merchant: nothing to bind
        # against. Loud, never silent.
        logger.warning("[PAYPAL-IPN] Receiver binding skipped "
                       "(sandbox mode, PAYPAL_MERCHANT_EMAIL unset)")
        return True
    return bool(receiver_email) and receiver_email in emails


@bp.route('/api/paypal/webhook', methods=['POST'])
@limiter.limit("500 per minute")
def paypal_webhook():
    """
    PayPal IPN handler (form-encoded only).
    Handles: payment completed, subscription events, refunds.
    JSON webhook posts are rejected: that dispatch was deleted (Base44
    fix #2) because it performed no signature verification.
    Verification: IPN verification via PayPal IPN verification endpoint.
    """
    if not fiat_payments_enabled():
        return jsonify({'error': 'Legacy PayPal disabled. Use SINC/AXM at /buy.'}), 410
    content_type = request.content_type or ''

    # Base44 fix #2: the JSON webhook dispatch was DELETED. It switched
    # on event_type and invoked the payment/refund handlers with NO
    # signature verification, so a forged PAYMENT.SALE.COMPLETED post
    # could mint orders and a forged refund could alter them. Only the
    # form-encoded IPN path remains; it verifies every message with
    # PayPal (cmd=_notify-validate) before any handling.
    if 'application/json' in content_type:
        logger.warning("[PAYPAL-WH] Rejected unverified JSON webhook post")
        return jsonify({'error': 'JSON webhook events are not accepted. Use verified IPN.'}), 400

    # Legacy IPN handling (form-encoded)
    ipn_data = request.form.to_dict()
    txn_type = ipn_data.get('txn_type', '')
    payment_status = ipn_data.get('payment_status', '')
    logger.info(f"[PAYPAL-IPN] txn_type={txn_type} | payment_status={payment_status}")

    # Verify IPN with PayPal
    try:
        import urllib.request as _ur
        import urllib.parse as _up
        verify_payload = b'cmd=_notify-validate&' + _up.urlencode(ipn_data).encode('utf-8')
        paypal_sandbox = os.environ.get('PAYPAL_SANDBOX', 'false').lower() == 'true'
        paypal_env = os.environ.get('PAYPAL_ENV', 'live')
        if paypal_sandbox or paypal_env == 'sandbox':
            ipn_url = 'https://ipnpb.sandbox.paypal.com/cgi-bin/webscr'
        else:
            ipn_url = 'https://ipnpb.paypal.com/cgi-bin/webscr'

        req = _ur.Request(ipn_url, data=verify_payload,
                          headers={'Content-Type': 'application/x-www-form-urlencoded',
                                   'User-Agent': 'sincor-ipn/1.0'})
        with _ur.urlopen(req, timeout=10) as resp:  # nosec B310 — hardcoded PayPal IPN URL
            ipn_response = resp.read().decode('utf-8')

        if ipn_response.strip() != 'VERIFIED':
            logger.warning(f"[PAYPAL-IPN] Verification FAILED. Response: {ipn_response[:50]}")
            return make_response('INVALID', 200)

    except Exception as verify_err:
        logger.error(f"[PAYPAL-IPN] Could not verify IPN: {verify_err}")
        return make_response('ERROR', 200)

    # W-250 (2026-12-12): bind the verified message to SINCOR's
    # merchant account before ANY handling. An attacker who pays
    # THEMSELVES harvests a genuine IPN whose receiver is their own
    # account; replaying it here must not create, fulfill, renew, or
    # revoke anything. 200 so PayPal does not retry a message that
    # can never become valid for us.
    if not _ipn_receiver_is_ours(ipn_data):
        logger.critical(
            f"[PAYPAL-IPN] Receiver mismatch — IPN rejected: "
            f"receiver_email={ipn_data.get('receiver_email', '')!r} "
            f"receiver_id={ipn_data.get('receiver_id', '')!r} "
            f"txn_id={ipn_data.get('txn_id', '')!r} "
            f"txn_type={txn_type!r} payment_status={payment_status!r}")
        return make_response('REJECTED', 200)

    # Process verified IPN
    if payment_status == 'Completed':
        _handle_paypal_ipn_payment(ipn_data)
    elif txn_type in ('subscr_cancel', 'subscr_eot', 'subscr_failed'):
        _handle_paypal_ipn_subscription_event(ipn_data)
    elif payment_status == 'Refunded':
        # Base44 fix #3: a verified IPN refund revokes the entitlement,
        # same as any other refund path (was previously a bare log line).
        # A real refund IPN carries a NEW txn_id of its own; the
        # original payment's id is in parent_txn_id — that is the key
        # the order is stored under (Loop H5, 2026-12-11).
        _handle_paypal_refund({
            'sale_id': ipn_data.get('parent_txn_id')
                       or ipn_data.get('txn_id', ''),
            'amount': {'total': ipn_data.get('mc_gross', '')},
            'payer_email': ipn_data.get('payer_email', ''),
        })

    return make_response('OK', 200)


# ============================================================================
# REFUND ENTITLEMENT REVOCATION (Base44 fix #3)
#
# The orders table is the entitlement store for billing purchases:
# delivery_status='delivered' is what grants the buyer access. Before this
# fix a refund only flipped payment_status — the buyer kept the money AND
# the delivered product. A refund now revokes delivery in the orders store
# and runs the sincor2.payment_finality revoker registry.
# ============================================================================

def _set_orders_delivery_revoked(*, paypal_order_id: str = '',
                                 order_id: str = '') -> int:
    """Revoke delivered access for billing orders. Returns rows revoked."""
    if not paypal_order_id and not order_id:
        return 0
    try:
        db = get_db()
        close_after = False
    except RuntimeError:
        # No Flask app context (e.g. the finality poller): hit the store
        # directly at the same DB_PATH the app uses.
        import sqlite3 as _sqlite3
        db = _sqlite3.connect(DB_PATH)
        close_after = True
    try:
        if paypal_order_id:
            cur = db.execute(
                "UPDATE orders SET delivery_status='revoked', updated_at=? "
                "WHERE paypal_order_id=? AND delivery_status != 'revoked'",
                (datetime.utcnow().isoformat(), paypal_order_id))
        else:
            cur = db.execute(
                "UPDATE orders SET delivery_status='revoked', updated_at=? "
                "WHERE order_id=? AND delivery_status != 'revoked'",
                (datetime.utcnow().isoformat(), order_id))
        db.commit()
        return cur.rowcount or 0
    finally:
        if close_after:
            db.close()


def _orders_entitlement_revoker(record):
    """payment_finality revoker: revoke billing-order access for a payment.

    Registered below so a disputed/reorged payment whose entitlements
    reference a billing order revokes that order's delivered access.
    """
    entitlements = getattr(record, 'entitlements', None) or {}
    evidence = getattr(record, 'provider_evidence', None) or {}
    order_id = str(entitlements.get('order_id') or '')
    paypal_order_id = str(entitlements.get('paypal_order_id')
                          or evidence.get('paypal_order_id') or '')
    revoked = _set_orders_delivery_revoked(
        paypal_order_id=paypal_order_id, order_id=order_id)
    return {'revoked_orders': revoked, 'order_id': order_id,
            'paypal_order_id': paypal_order_id}


def _register_orders_entitlement_revoker() -> None:
    """Register the orders revoker with payment_finality (idempotent)."""
    try:
        import sincor2.payment_finality as _pf
        if _orders_entitlement_revoker not in _pf._revokers:
            _pf.register_entitlement_revoker(_orders_entitlement_revoker)
    except Exception as exc:  # hook wiring must never break billing import
        logger.error('[PAYPAL] entitlement revoker registration failed: %s', exc)


_register_orders_entitlement_revoker()


def _fetch_order_by_paypal_id(paypal_order_id: str):
    """Return the orders row for a PayPal id as a dict, or None."""
    try:
        db = get_db()
        row = db.execute(
            "SELECT order_id, customer_email, currency FROM orders "
            "WHERE paypal_order_id=? LIMIT 1", (paypal_order_id,)).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    try:
        return dict(row)
    except (TypeError, ValueError):
        return {'order_id': row[0], 'customer_email': row[1], 'currency': row[2]}


def _revoke_refunded_entitlements(paypal_order_id: str, resource: dict) -> dict:
    """Revoke access for a refunded PayPal order (Base44 fix #3).

    1) Revoke delivery in the orders store (the billing entitlement store).
    2) Run the payment_finality revoker registry with a PaymentRecord for
       the refunded payment, so cross-system entitlements tied to this
       payment are revoked too. Failures are logged, never raised — the
       refund itself has already been recorded.
    """
    summary = {'revoked_orders': 0, 'revokers': []}
    if not paypal_order_id:
        return summary
    try:
        summary['revoked_orders'] = _set_orders_delivery_revoked(
            paypal_order_id=paypal_order_id)
    except Exception as e:
        logger.warning(f"[PAYPAL-WH] Entitlement revocation failed: {e}")
    try:
        from sincor2.payment_finality import _revoke_entitlements
        from sincor2.payment_ledger import PaymentRecord, PaymentState
        order = _fetch_order_by_paypal_id(paypal_order_id) or {}
        try:
            amount_display = float(
                resource.get('amount', {}).get('total', 0) or 0)
        except (TypeError, ValueError):
            amount_display = 0.0
        record = PaymentRecord(
            payment_id=f"paypal:{paypal_order_id}",
            owner=order.get('customer_email', ''),
            amount_atomic=int(amount_display * 100),
            amount_display=amount_display,
            currency=order.get('currency', 'USD'),
            provider='legacy',
            provider_evidence={'paypal_order_id': paypal_order_id,
                               'source': 'paypal_refund'},
            entitlements={'paypal_order_id': paypal_order_id,
                          'order_id': order.get('order_id', '')},
            state=PaymentState.REFUNDED,
        )
        summary['revokers'] = _revoke_entitlements(record)
    except Exception as e:
        logger.warning(f"[PAYPAL-WH] Revoker registry run failed: {e}")
    if summary['revoked_orders']:
        logger.info(
            f"[PAYPAL-WH] Revoked entitlements for refunded order {paypal_order_id}")
    return summary


def _handle_paypal_refund(resource: dict):
    """Handle a PayPal refund (verified IPN refund path).

    Base44 fix #3: the refund also revokes the buyer's entitlement —
    see _revoke_refunded_entitlements.
    """
    sale_id = resource.get('sale_id', resource.get('id', ''))
    amount = resource.get('amount', {}).get('total', 'unknown')
    logger.info(f"[PAYPAL-WH] Refund processed: sale_id={sale_id} | amount=${amount}")

    db = get_db()
    try:
        db.execute(
            "UPDATE orders SET payment_status='refunded', updated_at=? WHERE paypal_order_id=?",
            (datetime.utcnow().isoformat(), sale_id)
        )
        db.commit()
    except Exception as e:
        logger.warning(f"[PAYPAL-WH] Could not update refund record: {e}")

    _revoke_refunded_entitlements(sale_id, resource)


def _postsale_stamp_metadata(db, order_id, updates):
    """Merge updates into an order's metadata JSON. Returns the merged
    metadata, or None on failure (logged, never raised)."""
    try:
        row = db.execute(
            "SELECT metadata FROM orders WHERE order_id=?",
            (order_id,)).fetchone()
        metadata = {}
        if row is not None:
            try:
                metadata = json.loads(row[0] or '{}')
            except (TypeError, ValueError):
                metadata = {}
        metadata.update(updates)
        db.execute(
            "UPDATE orders SET metadata=?, updated_at=? WHERE order_id=?",
            (json.dumps(metadata), datetime.utcnow().isoformat(),
             order_id))
        db.commit()
        return metadata
    except Exception as exc:
        logger.error(f"[POSTSALE] Metadata stamp failed for "
                     f"{order_id}: {exc}")
        return None


def _postsale_append_inbox(db, order_id, entry):
    """Append a payment line to payments-inbox.jsonl and stamp the
    outcome on the order (Loop M3, 2026-12-11): a failed append means
    no alert and no CRM capture for a real payment, so it is flagged
    on the order itself and logged critical — never swallowed."""
    from sincor2 import postsale as _postsale
    if _postsale.append_payments_inbox(entry):
        _postsale_stamp_metadata(db, order_id, {'inbox_appended': True})
    else:
        logger.critical(
            f"[POSTSALE] payments-inbox append FAILED for order "
            f"{order_id} (event {entry.get('event_id')}) — the alert "
            f"watch and CRM capture will miss this payment")
        _postsale_stamp_metadata(db, order_id,
                                 {'inbox_append_failed': True})


def _resume_postsale_order(db, ipn_data, row, payer_email, payer_name):
    """Finish an order a redelivered IPN finds unfinished (Loop H3).

    The order row is committed before fulfillment and the inbox
    append; a crash in between must not strand a paid buyer. On
    redelivery: fulfill if the order is an identified postsale order
    still awaiting it, and append the inbox line if it never landed.
    Fully processed orders are left alone.

    Round-2 hardening (N3/N5): resume re-verifies what the fresh
    path verified — the stored amount/currency must match the
    catalog (a row written by anything else is not fulfilled on
    trust), payment_status must still be 'completed', fulfillment
    addresses the order's own customer_email, and a subscription
    whose sibling payment already delivered is marked as the renewal
    it is instead of emailing a second welcome.
    """
    from sincor2 import postsale as _postsale
    (order_id, product_name, delivery_status, raw_meta,
     amount, currency, payment_status, customer_email) = row
    try:
        metadata = json.loads(raw_meta or '{}')
    except (TypeError, ValueError):
        metadata = {}
    if metadata.get('source') != 'paypal_ipn':
        return
    if payment_status != 'completed':
        logger.warning(f"[PAYPAL-IPN] Resume skipped for {order_id}: "
                       f"payment_status={payment_status}")
        return
    offer = _postsale.OFFERS_BY_KEY.get(metadata.get('postsale_product'))
    delivered_at = metadata.get('delivered_at')
    needs_fulfillment = (
        offer is not None and delivery_status == 'processing'
        and not metadata.get('renewal')
        and not metadata.get('confirmed_at') and not delivered_at)
    if needs_fulfillment and (
            currency != 'USD'
            or abs(amount - offer['price_usd']) > 0.01):
        logger.critical(f"[PAYPAL-IPN] Resume blocked for {order_id}: "
                        f"stored {amount} {currency} != catalog "
                        f"{offer['price_usd']} USD for {offer['key']}")
        _postsale_stamp_metadata(db, order_id, {
            'resume_blocked': 'price_or_currency_mismatch'})
        needs_fulfillment = False
    if needs_fulfillment and offer['kind'] == 'subscription' \
            and metadata.get('subscr_id'):
        # N5: a sibling payment of this same subscription already
        # delivered (e.g. this payment's welcome failed and the NEXT
        # payment was treated as the first). This order is a renewal.
        siblings = db.execute(
            "SELECT metadata FROM orders WHERE customer_email=? AND "
            "product_name=? AND delivery_status='delivered'",
            (customer_email, product_name)).fetchall()
        for srow in siblings:
            try:
                smeta = json.loads(srow[0] or '{}')
            except (TypeError, ValueError):
                continue
            if smeta.get('subscr_id') == metadata['subscr_id']:
                _postsale_stamp_metadata(db, order_id, {
                    'renewal': True, 'resumed_as_renewal': True})
                try:
                    db.execute(
                        "UPDATE orders SET delivery_status='delivered', "
                        "updated_at=? WHERE order_id=?",
                        (datetime.utcnow().isoformat(), order_id))
                    db.commit()
                except Exception as exc:
                    logger.error(f"[PAYPAL-IPN] Renewal mark failed "
                                 f"for {order_id}: {exc}")
                metadata['renewal'] = True
                needs_fulfillment = False
                break
    if needs_fulfillment:
        product_info = dict(PRODUCT_CATALOG.get(product_name, {}))
        product_info['buyer_first_name'] = _postsale.first_name_from(
            ipn_data, customer_email)
        product_info['buyer_name'] = payer_name
        try:
            result = trigger_fulfillment(
                order_id, customer_email, product_name, amount,
                product_info.get('type', 'paypal'), product_info)
            if result and result.get('delivered'):
                delivered_at = result.get('delivered_at')
        except Exception as exc:
            logger.error(f"[PAYPAL-IPN] Resume fulfillment failed for "
                         f"{order_id}: {exc}")
        fresh = db.execute(
            "SELECT metadata FROM orders WHERE order_id=?",
            (order_id,)).fetchone()
        if fresh is not None:
            try:
                metadata = json.loads(fresh[0] or '{}')
                delivered_at = metadata.get('delivered_at',
                                            delivered_at)
            except (TypeError, ValueError):
                pass
    if not metadata.get('inbox_appended') \
            and not _postsale.inbox_contains(metadata.get('txn_id')):
        now = datetime.utcnow().isoformat()
        if offer is None:
            entry = {
                'event_id': metadata.get('txn_id'), 'ts': now,
                'payer_email': customer_email,
                'payer_name': payer_name,
                'tier': 'unknown', 'product': None,
                'product_line': None, 'amount': amount,
                'amount_usd': amount, 'currency': currency,
                'source': 'paypal-ipn', 'delivered_at': None,
            }
        else:
            entry = {
                'event_id': metadata.get('txn_id'), 'ts': now,
                'payer_email': customer_email,
                'payer_name': payer_name,
                'tier': offer['tier'], 'product': offer['key'],
                'product_line': offer['product_line'],
                'amount': amount, 'amount_usd': amount,
                'currency': currency, 'source': 'paypal-ipn',
                'delivered_at': delivered_at,
            }
        _postsale_append_inbox(db, order_id, entry)
        logger.info(f"[PAYPAL-IPN] Resumed unfinished order {order_id} "
                    f"on redelivery")


def _handle_ipn_insert_race(db, ipn_data, payer_email, payer_name):
    """A duplicate-txn INSERT lost the race to the unique
    paypal_order_id index (W-250 hardening): the winning delivery's
    row is the one true order for this txn. Re-read it and hand it
    to the redelivery path, which finishes it if it is unfinished
    and leaves it alone if it is done — never a second order, never
    a second fulfillment."""
    try:
        db.rollback()
    except Exception:
        pass
    txn_id = ipn_data.get('txn_id', '')
    row = db.execute(
        "SELECT order_id, product_name, delivery_status, metadata, "
        "amount, currency, payment_status, customer_email FROM orders "
        "WHERE paypal_order_id=? LIMIT 1",
        (txn_id,)).fetchone()
    if row is None:
        logger.error(f"[PAYPAL-IPN] Insert race for txn {txn_id} "
                     f"but no winning row found — recorded nowhere")
        return
    logger.warning(f"[PAYPAL-IPN] Duplicate txn {txn_id} insert "
                   f"raced; routed to the redelivery path")
    _resume_postsale_order(db, ipn_data, row, payer_email, payer_name)


def _handle_paypal_ipn_payment(ipn_data: dict):
    """Handle verified PayPal IPN payment_status=Completed.

    Post-sale chain (2026-12-11): the product is identified from the
    IPN (sincor2.postsale.resolve_paypal_product) AND price-checked
    against the catalog (Loop H1), a real order record replaces the
    old anonymous 'PayPal IPN Purchase' row, fulfillment runs for
    current offers (buyer email + digital delivery), and the payment
    is appended to payments-inbox.jsonl so the alert watch fires and
    the CRM captures the customer. Idempotent on txn_id, with a
    resume path: a redelivery that finds the order unfinished
    finishes it instead of ignoring it (Loop H3).
    """
    from sincor2 import postsale as _postsale

    txn_id = ipn_data.get('txn_id', '')
    payer_email = validate_email(ipn_data.get('payer_email', ''))
    try:
        amount = float(ipn_data.get('mc_gross', 0))
    except (TypeError, ValueError):
        amount = 0.0
    currency = ipn_data.get('mc_currency', 'USD')
    payer_name = ' '.join(part for part in (
        (ipn_data.get('first_name') or '').strip(),
        (ipn_data.get('last_name') or '').strip()) if part)
    now = datetime.utcnow().isoformat()

    logger.info(f"[PAYPAL-IPN] Payment completed: txn_id={txn_id} | ${amount} | {payer_email}")

    if not payer_email or amount <= 0 or not txn_id:
        logger.warning("[PAYPAL-IPN] Completed IPN missing payer, "
                       "amount, or txn_id — recorded nowhere")
        return

    db = get_db()
    existing = db.execute(
        "SELECT order_id, product_name, delivery_status, metadata, "
        "amount, currency, payment_status, customer_email FROM orders "
        "WHERE paypal_order_id=? LIMIT 1",
        (txn_id,)).fetchone()
    if existing is not None:
        # Redelivery. A finished order is a true duplicate; an
        # unfinished one is a rescue (Loop H3).
        _resume_postsale_order(db, ipn_data, existing, payer_email,
                               payer_name)
        return

    offer, evidence = _postsale.resolve_paypal_product(ipn_data)

    # Loop H1 + L2 (2026-12-11): identification by name/code/plan is
    # not proof of payment. The amount must equal the catalog price
    # and the currency must be USD, or the payment is recorded as
    # unidentified for operator review — never fulfilled. (A $0.01
    # payment carrying the Pilot's item name must not mint the Pilot
    # onboarding with its written $3,500 credit promise.)
    mismatch = None
    if offer is not None:
        if currency != 'USD':
            mismatch = f"currency {currency} is not USD"
        elif abs(amount - offer['price_usd']) > 0.01:
            mismatch = (f"paid {amount} != catalog "
                        f"{offer['price_usd']} for {offer['key']}")
    if mismatch:
        logger.critical(f"[PAYPAL-IPN] Price/currency mismatch for "
                        f"txn {txn_id}: {mismatch} — recorded as "
                        f"unidentified, NOT fulfilled")
        offer = None
    # Full txn_id, never a prefix: a truncated id beside a
    # seconds-resolution timestamp collided for burst payments whose
    # txn ids shared an 8-char prefix, and the UNIQUE constraint
    # silently ate the second payment (regression-tested).
    order_id = f"IPN-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}-{txn_id}"

    if offer is None:
        # Unidentified: record honestly, alert via the inbox, never
        # guess a fulfillment. An operator identifies it by hand.
        item_name = (ipn_data.get('item_name') or '').strip()
        try:
            db.execute(
                '''INSERT INTO orders
                   (order_id, paypal_order_id, customer_email, product_name, amount,
                    currency, payment_status, delivery_status, delivery_url, order_type,
                    created_at, updated_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (order_id, txn_id, payer_email,
                 item_name or 'Unidentified PayPal Purchase', amount,
                 currency, 'completed', 'processing',
                 f'/my-orders?email={payer_email}', 'paypal', now, now,
                 json.dumps({'txn_id': txn_id, 'source': 'paypal_ipn',
                             'unidentified': True,
                             'item_name': item_name,
                             'item_number':
                                 ipn_data.get('item_number', ''),
                             'price_mismatch': mismatch})))
            db.commit()
        except sqlite3.IntegrityError:
            # W-250 hardening: the unique paypal_order_id index
            # fired — a concurrent delivery of this same txn won
            # the insert race. One txn, one order: hand the row to
            # the redelivery path instead of erroring out.
            _handle_ipn_insert_race(db, ipn_data, payer_email,
                                    payer_name)
            return
        except Exception as e:
            logger.error(f"[PAYPAL-IPN] DB error: {e}")
            return
        _postsale_append_inbox(db, order_id, {
            'event_id': txn_id, 'ts': now, 'payer_email': payer_email,
            'payer_name': payer_name, 'tier': 'unknown',
            'product': None, 'product_line': None,
            'amount': amount, 'amount_usd': amount,
            'currency': currency, 'source': 'paypal-ipn',
            'delivered_at': None,
        })
        logger.warning(f"[PAYPAL-IPN] Unidentified product for txn "
                       f"{txn_id} (${amount}) — order {order_id} "
                       f"flagged for operator review")
        return

    product_name = offer['product_name']
    product_info = dict(PRODUCT_CATALOG.get(product_name, {}))
    order_type = product_info.get('type', 'paypal')
    product_info['buyer_first_name'] = _postsale.first_name_from(
        ipn_data, payer_email)
    product_info['buyer_name'] = payer_name

    # A subscription renewal is a new payment, not a new welcome: the
    # first delivered order for THIS subscription already carried the
    # onboarding email and the delivered_at anchor. Loop M1
    # (2026-12-11): the match is on subscr_id, not email + product —
    # a second, distinct subscription from the same buyer (OBS-02 is
    # sold per deployment) is a new purchase and gets its welcome.
    # No subscr_id on the IPN: treat as a first payment rather than
    # guessing a renewal.
    is_renewal = False
    if offer['kind'] == 'subscription':
        subscr_id = ipn_data.get('subscr_id', '')
        if subscr_id:
            priors = db.execute(
                "SELECT metadata FROM orders WHERE customer_email=? "
                "AND product_name=? AND delivery_status='delivered'",
                (payer_email, product_name)).fetchall()
            for prow in priors:
                try:
                    pmeta = json.loads(prow[0] or '{}')
                except (TypeError, ValueError):
                    continue
                if pmeta.get('subscr_id') == subscr_id:
                    is_renewal = True
                    break

    metadata = {'txn_id': txn_id, 'source': 'paypal_ipn',
                'postsale_product': offer['key'],
                'identified_by': evidence}
    if is_renewal:
        metadata['renewal'] = True
    if ipn_data.get('subscr_id'):
        metadata['subscr_id'] = ipn_data['subscr_id']
    try:
        db.execute(
            '''INSERT INTO orders
               (order_id, paypal_order_id, customer_email, product_name, amount,
                currency, payment_status, delivery_status, delivery_url, order_type,
                created_at, updated_at, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (order_id, txn_id, payer_email, product_name, amount,
             currency, 'completed',
             'delivered' if is_renewal else 'processing',
             f'/my-orders?email={payer_email}', order_type, now, now,
             json.dumps(metadata)))
        db.commit()
    except sqlite3.IntegrityError:
        # W-250 hardening: unique paypal_order_id index — a
        # concurrent delivery of this same txn won the insert race.
        # Route the winning row through the redelivery path so the
        # txn still ends with exactly one order and one fulfillment.
        _handle_ipn_insert_race(db, ipn_data, payer_email, payer_name)
        return
    except Exception as e:
        logger.error(f"[PAYPAL-IPN] DB error: {e}")
        return

    delivered_at = None
    if not is_renewal:
        try:
            fulfill_result = trigger_fulfillment(
                order_id, payer_email, product_name, amount,
                order_type, product_info)
            if fulfill_result and fulfill_result.get('delivered'):
                delivered_at = fulfill_result.get('delivered_at')
        except Exception as e:
            # The payment is real and recorded; fulfillment failure
            # must not lose it. The order stays 'processing' and the
            # CRM delivery check is the safety net.
            logger.error(f"[PAYPAL-IPN] Fulfillment failed for "
                         f"{order_id}: {e}")

    _postsale_append_inbox(db, order_id, {
        'event_id': txn_id, 'ts': now, 'payer_email': payer_email,
        'payer_name': payer_name, 'tier': offer['tier'],
        'product': offer['key'], 'product_line': offer['product_line'],
        'amount': amount, 'amount_usd': amount, 'currency': currency,
        'source': 'paypal-ipn', 'delivered_at': delivered_at,
    })


def _handle_paypal_ipn_subscription_event(ipn_data: dict):
    """Handle PayPal IPN subscription cancellation / EOT / failure.

    Loop M6 (2026-12-11): postsale orders are keyed by txn_id in
    paypal_order_id; the subscr_id lives in order metadata. Match on
    it (the old paypal_order_id=subscr_id update matched nothing for
    these orders), mark matched orders cancelled, and append a
    cancellation line the CRM care sender reads so renewal prompts
    stop for the cancelled subscription.
    """
    from sincor2 import postsale as _postsale

    txn_type = ipn_data.get('txn_type', '')
    subscr_id = ipn_data.get('subscr_id', '')
    payer_email = ipn_data.get('payer_email', '')
    logger.info(f"[PAYPAL-IPN] Subscription event: {txn_type} | subscr_id={subscr_id} | {payer_email}")

    db = get_db()
    try:
        db.execute(
            "UPDATE orders SET payment_status='cancelled', updated_at=? WHERE paypal_order_id=?",
            (datetime.utcnow().isoformat(), subscr_id)
        )
        db.commit()
    except Exception as e:
        logger.warning(f"[PAYPAL-IPN] Could not update subscription record: {e}")

    # subscr_failed is deliberately NOT a cancellation: PayPal
    # retries failed subscription payments, and a single failure must
    # not cancel the customer's state or stop their prompts.
    if not subscr_id or txn_type not in ('subscr_cancel', 'subscr_eot'):
        return
    # Round-2 N4: match on the subscr_id itself, scanned across
    # orders — never on the raw payer_email, whose case or absence
    # in the cancel IPN must not silently miss the subscription.
    try:
        rows = db.execute(
            "SELECT order_id, customer_email, product_name, metadata "
            "FROM orders").fetchall()
    except Exception as e:
        logger.warning(f"[PAYPAL-IPN] Cancellation match failed: {e}")
        return
    matched = []
    for order_id, email, product_name, raw_meta in rows:
        try:
            metadata = json.loads(raw_meta or '{}')
        except (TypeError, ValueError):
            continue
        if metadata.get('subscr_id') != subscr_id:
            continue
        matched.append((order_id, email, product_name, metadata))
        _postsale_stamp_metadata(db, order_id, {
            'subscription_cancelled': True,
            'cancelled_at': datetime.utcnow().isoformat(),
            'cancel_event': txn_type,
        })
        try:
            db.execute(
                "UPDATE orders SET delivery_status='cancelled', "
                "payment_status='cancelled', updated_at=? "
                "WHERE order_id=?",
                (datetime.utcnow().isoformat(), order_id))
            db.commit()
        except Exception as e:
            logger.warning(f"[PAYPAL-IPN] Cancellation status update "
                           f"failed for {order_id}: {e}")
    if matched:
        # ONE line per cancellation event, however many payment
        # orders the subscription has (the sender loads a set, but
        # the file stays truthful).
        order_id, email, product_name, metadata = matched[0]
        offer = _postsale.OFFERS_BY_KEY.get(
            metadata.get('postsale_product'))
        _postsale.append_subscription_cancellation({
            'ts': datetime.utcnow().isoformat(),
            'payer_email': email, 'subscr_id': subscr_id,
            'tier': offer['tier'] if offer else product_name,
            'event': txn_type,
        })
        logger.info(f"[PAYPAL-IPN] Subscription {subscr_id} "
                    f"{txn_type}: {len(matched)} order(s) cancelled, "
                    f"cancellation recorded for the care sender")
