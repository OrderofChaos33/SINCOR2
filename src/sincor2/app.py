#!/usr/bin/env python3
"""
DEPRECATED: legacy Flask app. Production serves sincor2.mvp_app (see
railway_start.py and the Procfile); local dev serves it via run.py.
This module is kept only for the routes/tests still importing it
(tests/test_value.py) and is slated for removal once they migrate.
Do not add new routes, blueprints, or imports against sincor2.app.

SINCOR Main Flask Application with Product Showcase and Waitlist System
FIXED: Removed async/await for Flask compatibility
ADDED: JWT Authentication for admin endpoints
ADDED: Rate Limiting for DDoS protection
"""

import os
from datetime import datetime
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_file, make_response, session
from flask_jwt_extended import jwt_required, get_jwt_identity
from sincor2.runtime_secrets import resolve_flask_secret

# Load environment variables from .env file
from dotenv import load_dotenv
load_dotenv()

# Import authentication system
try:
    from sincor2.auth_system import SINCORAuth, admin_required
    AUTH_AVAILABLE = True
except ImportError as e:
    print(f"Auth system not available: {e}")
    AUTH_AVAILABLE = False

# Import rate limiter
try:
    from sincor2.rate_limiter import (
        SINCORRateLimiter,
        AUTH_LIMITS,
        PAYMENT_LIMITS,
        PUBLIC_LIMITS,
        ADMIN_LIMITS,
        MONITORING_LIMITS,
        ANALYTICS_LIMITS
    )
    RATE_LIMIT_AVAILABLE = True
except ImportError as e:
    print(f"Rate limiter not available: {e}")
    RATE_LIMIT_AVAILABLE = False

# Shared credential-verifier throttling (audit P2-A3): stacked IP + account
# rate limits plus progressive backoff on the limiter's own storage backend.
try:
    from sincor2.login_throttle import (
        credential_rate_limits,
        note_login_failure,
        note_login_success,
    )
    LOGIN_THROTTLE_AVAILABLE = True
except ImportError as e:
    print(f"Login throttle not available: {e}")
    LOGIN_THROTTLE_AVAILABLE = False
    credential_rate_limits = None  # type: ignore

    def note_login_failure(identifier=None):  # type: ignore
        return 0.0

    def note_login_success(identifier=None):  # type: ignore
        return None

# Import security headers
try:
    from sincor2.security_headers import SecurityHeaders
    SECURITY_HEADERS_AVAILABLE = True
except ImportError as e:
    print(f"Security headers not available: {e}")
    SECURITY_HEADERS_AVAILABLE = False

# Import production logger
try:
    from sincor2.production_logger import SINCORLogger
    LOGGING_AVAILABLE = True
except ImportError as e:
    print(f"Production logger not available: {e}")
    LOGGING_AVAILABLE = False

# Import monitoring dashboard
try:
    from sincor2.monitoring_dashboard import MonitoringDashboard
    MONITORING_AVAILABLE = True
except ImportError as e:
    print(f"Monitoring dashboard not available: {e}")
    MONITORING_AVAILABLE = False

# Import validation models
try:
    from sincor2.validation_models import (
        WaitlistSignup,
        PaymentCreateRequest,
        PaymentExecuteRequest,
        validate_request
    )
    VALIDATION_AVAILABLE = True
except ImportError as e:
    print(f"Validation models not available: {e}")
    VALIDATION_AVAILABLE = False

# Import waitlist system with error handling
try:
    from sincor2.waitlist_system import waitlist_manager
    WAITLIST_AVAILABLE = True
except ImportError as e:
    print(f"Waitlist system not available: {e}")
    WAITLIST_AVAILABLE = False

# Import PayPal integration with SYNC wrappers
try:
    from sincor2.paypal_integration_sync import PayPalIntegrationSync
    from sincor2.paypal_integration import PaymentRequest
    paypal_processor = PayPalIntegrationSync()
    PAYPAL_AVAILABLE = True
    print("PayPal Integration Loaded Successfully (Sync Mode)")
except ImportError as e:
    print(f"PayPal integration not available: {e}")
    PAYPAL_AVAILABLE = False
    paypal_processor = None
except Exception as e:
    print(f"PayPal configuration error: {e}")
    PAYPAL_AVAILABLE = False
    paypal_processor = None

# Import monetization engine with error handling
try:
    from sincor2.monetization_engine import MonetizationEngine
    monetization_engine = MonetizationEngine()
    MONETIZATION_AVAILABLE = True
    print("Monetization Engine Loaded Successfully")
except ImportError as e:
    print(f"Monetization engine not available: {e}")
    MONETIZATION_AVAILABLE = False
    monetization_engine = None
except Exception as e:
    print(f"Monetization engine error: {e}")
    MONETIZATION_AVAILABLE = False
    monetization_engine = None

# Import order fulfillment system
try:
    from sincor2.order_fulfillment import fulfillment_system
    FULFILLMENT_AVAILABLE = True
    print("Order Fulfillment System Loaded Successfully")
except ImportError as e:
    print(f"Fulfillment system not available: {e}")
    FULFILLMENT_AVAILABLE = False
    fulfillment_system = None
except Exception as e:
    print(f"Fulfillment system error: {e}")
    FULFILLMENT_AVAILABLE = False
    fulfillment_system = None

# Initialize Flask app
app = Flask(__name__)
app.config['SECRET_KEY'] = resolve_flask_secret()

# Configure template folder (resolve to root-level templates directory)
app.template_folder = str(Path(__file__).resolve().parent.parent.parent / 'templates')

# Register A2A blueprint (agent-to-agent protocol endpoints)
try:
    from sincor2.a2a_bootstrap import register_a2a
    if register_a2a(app):
        print("✓ A2A routes initialized")
    else:
        print("✗ A2A registration failed")
    try:
        from sincor2.task_queue import register_flask_routes
        register_flask_routes(app)
        print("✓ Task queue poll routes initialized")
    except Exception as _q_err:
        print(f"WARNING: Task queue routes not available: {_q_err}")
except Exception as _a2a_err:
    print(f"WARNING: A2A routes not available: {_a2a_err}")

# Initialize Stripe routes (MUST be after app creation, BEFORE other routes)
try:
    from sincor2.stripe_routes import init_stripe_routes
    from sincor2.stripe_checkout import StripeCheckout
    
    stripe_processor = StripeCheckout()
    init_stripe_routes(app, stripe_processor)
    print("✓ Stripe routes initialized")
except ImportError as e:
    print(f"WARNING: Stripe not available: {e}")
except Exception as e:
    print(f"WARNING: Stripe initialization error: {e}")

# Initialize authentication
if AUTH_AVAILABLE:
    sincor_auth = SINCORAuth(app)
    print("JWT Authentication Enabled")
else:
    sincor_auth = None
    print("WARNING: JWT Authentication NOT available - admin endpoints unprotected!")

# Initialize rate limiter
if RATE_LIMIT_AVAILABLE:
    rate_limiter = SINCORRateLimiter(app)
    limiter = rate_limiter.get_limiter()
    print("Rate Limiting Enabled")
else:
    limiter = None
    print("WARNING: Rate Limiting NOT available - vulnerable to abuse!")

# Initialize security headers
if SECURITY_HEADERS_AVAILABLE:
    security_headers = SecurityHeaders(app)
    print("Security Headers Enabled")
else:
    print("WARNING: Security Headers NOT available - vulnerable to XSS, clickjacking!")

# Add COOP header for PayPal popup compatibility
@app.after_request
def set_coop_header(response):
    """
    Set Cross-Origin-Opener-Policy header to allow PayPal popups.
    This fixes the spinning popup issue with PayPal JavaScript SDK.
    Required for PayPal buttons to open payment popups properly.
    Also sets X-Request-ID for request correlation.
    """
    import uuid
    from flask import g
    response.headers['Cross-Origin-Opener-Policy'] = 'same-origin-allow-popups'
    request_id = getattr(g, 'request_id', None) or str(uuid.uuid4())
    response.headers['X-Request-ID'] = request_id
    return response

# Initialize production logging
if LOGGING_AVAILABLE:
    sincor_logger = SINCORLogger(app)
    print("Production Logging Enabled")
else:
    sincor_logger = None
    print("WARNING: Production Logging NOT available - limited monitoring!")

# Initialize monitoring dashboard
if MONITORING_AVAILABLE:
    monitoring_dashboard = MonitoringDashboard(app)
    print("Monitoring Dashboard Enabled")
else:
    print("WARNING: Monitoring Dashboard NOT available!")

# ==================== AUTHENTICATION ROUTES ====================

@app.route('/api/auth/login', methods=['POST'])
@credential_rate_limits(limiter) if credential_rate_limits else (lambda f: f)
def login():
    """Authenticate and get access token (RATE LIMITED + progressive backoff, P2-A3)"""
    if not AUTH_AVAILABLE:
        return jsonify({'error': 'Authentication system not available'}), 503

    try:
        auth_data = request.get_json() or {}

        username = auth_data.get('username')
        password = auth_data.get('password')

        if not username or not password:
            return jsonify({
                'status': 'error',
                'code': 'invalid_request',
                'message': 'Username and password are required',
                'details': {},
                'request_id': None,
            }), 400

        # Authenticate user
        result = sincor_auth.authenticate_user(username, password)

        if result['success']:
            note_login_success(username)
            return jsonify(result), 200
        else:
            note_login_failure(username)  # progressive backoff (P2-A3)
            return jsonify(result), 401

    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'Authentication failed: {str(e)}'
        }), 500


@app.route('/api/auth/refresh', methods=['POST'])
@jwt_required(refresh=True)
@limiter.limit(AUTH_LIMITS) if limiter else lambda f: f
def refresh():
    """Refresh access token using refresh token (RATE LIMITED)"""
    if not AUTH_AVAILABLE:
        return jsonify({'error': 'Authentication system not available'}), 503

    try:
        current_user = get_jwt_identity()

        # Create new access token
        from flask_jwt_extended import create_access_token
        access_token = create_access_token(identity=current_user)

        return jsonify({
            'success': True,
            'access_token': access_token,
            'expires_in': 3600
        }), 200

    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'Token refresh failed: {str(e)}'
        }), 500


@app.route('/api/auth/me')
@jwt_required()
@limiter.limit(ADMIN_LIMITS) if limiter else lambda f: f
def get_current_user():
    """Get current authenticated user info (RATE LIMITED)"""
    if not AUTH_AVAILABLE:
        return jsonify({'error': 'Authentication system not available'}), 503

    try:
        current_user = get_jwt_identity()

        return jsonify({
            'success': True,
            'user': {
                'username': current_user,
                'role': sincor_auth.get_current_user_role()
            }
        }), 200

    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'Failed to get user info: {str(e)}'
        }), 500


# ==================== PUBLIC ROUTES ====================

@app.route('/')
@limiter.exempt if limiter else lambda f: f
def index():
    """Main landing page — competitive intelligence (NO RATE LIMIT)"""
    return render_template('home.html')


@app.route('/api/waitlist', methods=['POST'])
@limiter.limit(PUBLIC_LIMITS) if limiter else lambda f: f
def join_waitlist():
    """Handle waitlist signups (RATE LIMITED + VALIDATED)"""
    try:
        if not WAITLIST_AVAILABLE:
            return jsonify({'success': False, 'error': 'Waitlist system temporarily unavailable'})

        signup_data = request.get_json()

        # Validate required fields
        if not signup_data or not signup_data.get('email'):
            return jsonify({'success': False, 'error': 'Email address is required'})

        # SECURITY: Validate input using Pydantic model
        if VALIDATION_AVAILABLE:
            validated_data, error = validate_request(WaitlistSignup, signup_data)
            if error:
                return jsonify({'success': False, 'error': error}), 400
            signup_data = validated_data

        # Add to waitlist using the waitlist manager
        result = waitlist_manager.add_to_waitlist(signup_data)

        return jsonify(result)

    except Exception as e:
        return jsonify({'success': False, 'error': f'Server error: {str(e)}'})


@app.route('/api/products')
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def get_products():
    """Get information about all SINCOR products (RATE LIMITED)"""
    try:
        # Return static product information for now
        product_info = {
            'growth_engine': {
                'product_name': 'SINCOR Growth Engine',
                'tagline': 'Your AI sales org in a box',
                'color_theme': 'purple',
                'agent_count': 5
            },
            'ops_core': {
                'product_name': 'SINCOR Ops Core',
                'tagline': 'Run leaner, faster, cleaner',
                'color_theme': 'teal',
                'agent_count': 6
            },
            'creative_forge': {
                'product_name': 'SINCOR Creative Forge',
                'tagline': 'Creative firepower, amplified',
                'color_theme': 'lime',
                'agent_count': 5
            },
            'intelligence_hub': {
                'product_name': 'SINCOR Intelligence Hub',
                'tagline': 'Intelligence that drives decisions',
                'color_theme': 'red',
                'agent_count': 5
            }
        }

        return jsonify({
            'success': True,
            'products': product_info
        })

    except Exception as e:
        return jsonify({'success': False, 'error': f'Error loading products: {str(e)}'})


@app.route('/dashboard')
def dashboard():
    """SINCOR Control Center Dashboard - unified console overview (live data)."""
    return render_template('dashboard.html', nav_active='overview')


# Unified console pages (dashboard overhaul): /agents, /tasks, /pool.
# Read-only presentation routes; also registered on mvp_app (production).
from sincor2.blueprints.console import console_bp as _console_bp

app.register_blueprint(_console_bp)

# Page routes follow the codebase convention of limiter exemption
# (dashboard pages are exempt site-wide; the limiter guards API/write paths).
if limiter:
    limiter.exempt(_console_bp)

# DeFi product-arm catalog: /catalog + GET /api/defi/catalog (read-only).
from sincor2.blueprints.defi_catalog import defi_catalog_bp as _defi_catalog_bp

app.register_blueprint(_defi_catalog_bp)
if limiter:
    limiter.exempt(_defi_catalog_bp)

# Public observability surfaces: /status + /skills (read-only aggregates).
from sincor2.blueprints.observability import observability_bp as _observability_bp

app.register_blueprint(_observability_bp)
if limiter:
    limiter.exempt(_observability_bp)

# Human payment rail: GET /rail/pay/<sku> + GET /rail/onramp (read-only page;
# the money movement happens client-side via the x402 challenge endpoints).
from sincor2.blueprints.rail_pay import rail_pay_bp as _rail_pay_bp

app.register_blueprint(_rail_pay_bp)
if limiter:
    limiter.exempt(_rail_pay_bp)


@app.route('/health')
@limiter.exempt if limiter else lambda f: f
def health_check():
    """Health check endpoint (NO RATE LIMIT)"""
    import datetime

    # Check if monetization is available based on loaded systems
    monetization_available = bool(PAYPAL_AVAILABLE and MONETIZATION_AVAILABLE)

    # Fleet size is read live from the skill registry, never hardcoded.
    try:
        from sincor2.a2a_integration import SINCOR_SKILLS

        ai_agents = len(SINCOR_SKILLS)
    except Exception:
        ai_agents = None

    return jsonify({
        'status': 'healthy',
        'service': 'SINCOR Master Platform',
        'ai_agents': ai_agents,
        'waitlist_available': WAITLIST_AVAILABLE,
        'monetization_available': monetization_available,
        'auth_available': AUTH_AVAILABLE,
        'rate_limit_available': RATE_LIMIT_AVAILABLE,
        'google_api_available': bool(os.environ.get('GOOGLE_API_KEY')),
        'email_available': bool(os.environ.get('SMTP_HOST') and os.environ.get('SMTP_USER')),
        'port': os.environ.get('PORT', '5000'),
        'timestamp': datetime.datetime.now().isoformat()
    })


@app.route('/api/metrics/treasury')
@jwt_required()
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def treasury_metrics():
    """Treasury KPI snapshot (AUTHENTICATED — audit P2-A2 remediation).

    Previously public for homepage metrics; now requires a valid Bearer
    JWT and returns an explicit field allowlist only (no raw ledger
    internals). FOUNDER DECISION: confirm whether any subset should stay
    intentionally public for the homepage, and if so via which surface.
    """
    try:
        from sincor2.treasury_inflow import (
            get_treasury_snapshot,
            ledger_summary_24h,
            public_treasury_dto,
        )
    except ImportError as exc:
        logger.error("treasury_inflow import failed: %s", exc)
        return jsonify({"status": "error", "detail": "treasury_inflow unavailable"}), 503

    try:
        snap = get_treasury_snapshot(include_onchain=True)
        summary = ledger_summary_24h()
        return jsonify(public_treasury_dto(snap, summary)), 200
    except Exception as exc:
        logger.exception("treasury metrics failed")
        return jsonify({"status": "error", "detail": "treasury_metrics_unavailable"}), 500


@app.route('/api/metrics/treasury/public')
def treasury_metrics_public():
    """Public ledger-only treasury view (observability build #1).

    Answers the P2-A2 founder-decision note above: the intentionally
    public homepage subset is THIS surface — inflow-ledger 24h aggregates
    plus the bounty-pool figures /v1/a2a/pool already publishes. No
    on-chain snapshot, no balances, no address. The route above stays
    JWT-gated. Mirrors sincor2.blueprints.monitoring.treasury_metrics_public.
    """
    try:
        from sincor2.treasury_inflow import (
            ledger_summary_24h,
            public_treasury_public_dto,
        )
        from sincor2.a2a_bounty_pool import bounty_pool
    except ImportError as exc:
        logger.error("treasury_inflow import failed: %s", exc)
        return jsonify({"status": "error", "detail": "treasury_inflow unavailable"}), 503

    try:
        summary = ledger_summary_24h()
        pool_status = bounty_pool().status()
        return jsonify(public_treasury_public_dto(summary, pool_status)), 200
    except Exception:
        logger.exception("treasury public metrics failed")
        return jsonify({"status": "error", "detail": "treasury_public_unavailable"}), 500


# ==================== PROTECTED ADMIN ROUTES ====================

@app.route('/api/waitlist/analytics')
@jwt_required()
@limiter.limit(ANALYTICS_LIMITS) if limiter else lambda f: f
def waitlist_analytics():
    """Get waitlist analytics (PROTECTED + RATE LIMITED)"""
    try:
        if not WAITLIST_AVAILABLE:
            return jsonify({'success': False, 'error': 'Analytics temporarily unavailable'})

        current_user = get_jwt_identity()
        print(f"Waitlist analytics accessed by: {current_user}")

        analytics = waitlist_manager.get_analytics()
        return jsonify({
            'success': True,
            'analytics': analytics
        })
    except Exception as e:
        return jsonify({'success': False, 'error': f'Error loading analytics: {str(e)}'})


@app.route('/admin')
@jwt_required()
@limiter.limit(ADMIN_LIMITS) if limiter else lambda f: f
def admin_panel():
    """Simple admin panel to view waitlist analytics (PROTECTED + RATE LIMITED)"""
    try:
        current_user = get_jwt_identity()

        if not WAITLIST_AVAILABLE:
            return f"""
            <!DOCTYPE html>
            <html>
            <head><title>SINCOR Admin</title></head>
            <body style="font-family: system-ui; margin: 2rem;">
                <h1>SINCOR Admin Panel</h1>
                <p>Logged in as: <strong>{current_user}</strong></p>
                <p>Waitlist system temporarily unavailable.</p>
                <p><a href="/">← Back to Main Site</a></p>
            </body>
            </html>
            """

        analytics = waitlist_manager.get_analytics()
        return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>SINCOR Admin - Waitlist Analytics</title>
            <style>
                body {{ font-family: system-ui; margin: 2rem; }}
                .header {{ background: #333; color: white; padding: 1rem; border-radius: 8px; margin-bottom: 1rem; }}
                .stat {{ background: #f0f0f0; padding: 1rem; margin: 1rem 0; border-radius: 8px; }}
                .product {{ background: #e0f0ff; padding: 0.5rem; margin: 0.5rem 0; }}
            </style>
        </head>
        <body>
            <div class="header">
                <h1>SINCOR Waitlist Analytics</h1>
                <p>Logged in as: <strong>{current_user}</strong></p>
            </div>

            <div class="stat">
                <h2>Total Signups: {analytics['total_signups']}</h2>
            </div>

            <div class="stat">
                <h3>Signups by Product:</h3>
                {''.join(f'<div class="product">{product}: {count} signups</div>'
                        for product, count in analytics['products'].items())}
            </div>

            <div class="stat">
                <h3>High Priority Signups:</h3>
                {''.join(f'<div class="product">Score {signup[0]}: {signup[1]} - {signup[2]}</div>'
                        for signup in analytics['high_priority_signups'][:10])}
            </div>

            <p><a href="/">← Back to Main Site</a></p>
        </body>
        </html>
        """
    except Exception as e:
        return f"<h1>Error loading analytics</h1><p>{str(e)}</p>"


# ==================== DASHBOARD ROUTES ====================

@app.route('/executive')
@limiter.exempt if limiter else lambda f: f
def executive_dashboard():
    """Executive Dashboard - Command center with KPIs"""
    return render_template('executive_dashboard.html')


@app.route('/professional')
@limiter.exempt if limiter else lambda f: f
def professional_dashboard():
    """Professional Dashboard - Advanced analytics"""
    from datetime import datetime

    # Mock data for demonstration
    mock_data = {
        'company_name': 'SINCOR Demo',
        'industry': 'technology',
        'current_date': datetime.now().strftime('%B %d, %Y'),
        'metrics': {
            'new_leads_today': 42,
            'appointments_scheduled': 12,
            'completion_rate': 87,
            'customer_satisfaction': 4.8,
            'revenue_today': '$2,450'
        },
        'industry_metrics': {
            'vehicles_completed': 156,
            'monthly_revenue': '$45,230',
            'avg_service_value': '$290',
            'booking_conversion': '78%',
            'repeat_customers': '45%',
            'next_available': 'Tomorrow 9AM'
        },
        'agents': {
            'coordination_score': 94
            # NOTE: fleet size is rendered live from /api/a2a/agents; never hardcoded here.
        }
    }

    return render_template('professional_dashboard.html', **mock_data)


@app.route('/consciousness-transfer')
@jwt_required()
@limiter.exempt if limiter else lambda f: f
def consciousness_transfer_dashboard():
    """Consciousness Transfer Dashboard - Monitoring"""
    return render_template('consciousness_transfer_dashboard.html')


@app.route('/admin-dashboard')
@jwt_required()
@limiter.exempt if limiter else lambda f: f
def admin_dashboard():
    """Admin Dashboard - Full control panel with real data"""
    # Get real metrics from fulfillment system
    metrics = {
        'total_leads': 1 if FULFILLMENT_AVAILABLE and len(fulfillment_system.orders) > 0 else 0,
        'active_clients': len(fulfillment_system.orders) if FULFILLMENT_AVAILABLE else 0,
        'uptime_percentage': 99.9,
        'uptime_days': 3,
        'agent_tasks_completed': len(fulfillment_system.orders) if FULFILLMENT_AVAILABLE else 0
    }

    # Get agent network status
    # NOTE: fleet size is rendered live from /api/a2a/agents; never hardcoded here.
    agents = {
        'coordination_score': 94,
        'all_online': True,
        'categories': {
            'Business Operations': {'count': 12, 'status': 'Online', 'agents': ['Sales Agent', 'Support Agent', 'Operations Manager']},
            'Intelligence & Analytics': {'count': 8, 'status': 'Active', 'agents': ['Data Analyst', 'BI Reporter', 'Forecaster']},
            'Marketing & Content': {'count': 10, 'status': 'Running', 'agents': ['Content Writer', 'SEO Specialist', 'Social Media Manager']},
            'Compliance & Legal': {'count': 6, 'status': 'Monitoring', 'agents': ['Compliance Officer', 'Legal Advisor', 'Risk Manager']},
            'Technical': {'count': 6, 'status': 'Active', 'agents': ['DevOps', 'Security', 'Database Admin']}
        }
    }

    # Get recent activity
    activity = []
    if FULFILLMENT_AVAILABLE:
        for order in list(fulfillment_system.orders.values())[:5]:
            activity.append({
                'category': 'success' if order.delivery_status.value == 'delivered' else 'info',
                'title': f'Order {order.order_id[:8]}...',
                'description': f'{order.product_name} - {order.customer_email} - Status: {order.delivery_status.value}'
            })

    if not activity:
        activity = [{
            'category': 'success',
            'title': 'System Initialized',
            'description': 'SINCOR platform is running and all systems operational'
        }]

    return render_template('admin_dashboard.html', metrics=metrics, agents=agents, activity=activity)


# ==================== PUBLIC PAGE ROUTES ====================

@app.route('/discovery-dashboard')
@limiter.exempt if limiter else lambda f: f
def discovery_dashboard():
    """Live Demo page"""
    return render_template('discovery-dashboard.html')


@app.route('/enterprise-dashboard')
@limiter.exempt if limiter else lambda f: f
def enterprise_dashboard():
    """Enterprise solutions page"""
    return render_template('enterprise-dashboard.html')


# NOTE: /dashboards is served by the console blueprint above (302 -> /command-center).


# Route aliases for dashboard menu compatibility
@app.route('/executive-dashboard')
@limiter.exempt if limiter else lambda f: f
def executive_dashboard_alias():
    """Executive Dashboard - Alias route"""
    return executive_dashboard()


@app.route('/professional-dashboard')
@limiter.exempt if limiter else lambda f: f
def professional_dashboard_alias():
    """Professional Dashboard - Alias route"""
    return professional_dashboard()


@app.route('/consciousness-dashboard')
@limiter.exempt if limiter else lambda f: f
def consciousness_dashboard_alias():
    """Consciousness Transfer Dashboard - Alias route"""
    return consciousness_transfer_dashboard()


@app.route('/franchise-empire')
@limiter.exempt if limiter else lambda f: f
def franchise_empire():
    """Franchise opportunities page"""
    return render_template('franchise-empire.html')


@app.route('/affiliate-program')
@limiter.exempt if limiter else lambda f: f
def affiliate_program():
    """Affiliate program page"""
    return render_template('affiliate-program.html')


@app.route('/media-packs')
@limiter.exempt if limiter else lambda f: f
def media_packs():
    """Media packs and resources page"""
    return render_template('media-packs.html')


@app.route('/pricing')
@limiter.exempt if limiter else lambda f: f
def pricing():
    """Pricing plans page"""
    return render_template('pricing.html')


@app.route('/products/starter')
@limiter.exempt if limiter else lambda f: f
def product_starter():
    """Starter plan landing page"""
    return render_template('product_starter.html')


@app.route('/products/professional')
@limiter.exempt if limiter else lambda f: f
def product_professional():
    """Professional plan landing page"""
    return render_template('product_professional.html')


@app.route('/products/enterprise')
@limiter.exempt if limiter else lambda f: f
def product_enterprise():
    """Enterprise plan landing page"""
    return render_template('product_enterprise.html')


@app.route('/sinc')
@limiter.exempt if limiter else lambda f: f
def sinc_token():
    """SINC token gateway page"""
    return render_template('sinc_gateway.html')


@app.route('/refer')
@limiter.exempt if limiter else lambda f: f
def sinc_refer():
    """SINC referral program — generate a ?ref= link that pays 3% on-chain."""
    return render_template('refer.html')


@app.route('/sinc/acceptance')
@limiter.exempt if limiter else lambda f: f
def sinc_acceptance():
    return render_template('sinc_acceptance.html')


@app.route('/sinc/recover-hook')
@limiter.exempt if limiter else lambda f: f
def sinc_recover_hook():
    """MetaMask-signed hook floor cancel — Account 6, no private key export."""
    return render_template('hook_recover.html')


@app.route('/earn')
@limiter.exempt if limiter else lambda f: f
def earn_value():
    """Live value-creation hub — referrals, curve, hook, SaaS, token list."""
    return render_template('earn.html')


@app.route('/api/value/summary')
@limiter.exempt if limiter else lambda f: f
def api_value_summary():
    try:
        from sincor2.value_engine import fetch_value_summary
        return jsonify(fetch_value_summary())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/value/social')
@limiter.exempt if limiter else lambda f: f
def api_value_social():
    try:
        from sincor2.value_engine import social_pack
        wallet = request.args.get('wallet', '').strip() or None
        if wallet and not wallet.startswith('0x'):
            wallet = None
        return jsonify(social_pack(wallet))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/hook/status')
@limiter.exempt if limiter else lambda f: f
def api_hook_status():
    try:
        from sincor2.hook_stats import fetch_hook_status
        return jsonify(fetch_hook_status())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/price/official')
@limiter.exempt if limiter else lambda f: f
def api_price_official():
    """Canonical official SINC price payload."""
    try:
        from launch_content_engine.onchain_stats import build_official_price_payload
        return jsonify(build_official_price_payload())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/acceptance/status')
@limiter.exempt if limiter else lambda f: f
def api_acceptance_status():
    try:
        from sincor2.acceptance_status import fetch_acceptance
        return jsonify(fetch_acceptance())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/tokenlists/sincor.tokenlist.json')
@app.route('/.well-known/tokenlist.json')
@limiter.exempt if limiter else lambda f: f
def token_list_json():
    path = Path(__file__).resolve().parent.parent.parent / 'static' / 'tokenlists' / 'sincor.tokenlist.json'
    if not path.is_file():
        return jsonify({'error': 'not found'}), 404
    resp = make_response(send_file(path, mimetype='application/json'))
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


@app.route('/sinc/vs-agent-tokens')
@limiter.exempt if limiter else lambda f: f
def sinc_vs_agent_tokens():
    """SEO comparison: verified agent tokens vs vaporware launches."""
    return render_template('sinc_vs_agent_tokens.html')


@app.route('/launch/review')
@limiter.exempt if limiter else lambda f: f
def launch_review_page():
    """Human review queue for agent-drafted launch content."""
    return render_template('launch_review.html')


def _launch_review_modules():
    import sys
    root = Path(__file__).resolve().parent.parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from launch_content_engine.review_queue import (
        approve_and_post,
        list_drafts,
        set_status,
    )
    return list_drafts, set_status, approve_and_post


@app.route('/api/launch/review')
@limiter.exempt if limiter else lambda f: f
def launch_review_list():
    status = request.args.get('status', 'pending')
    list_drafts, _, _ = _launch_review_modules()
    return jsonify(list_drafts(status=status or None))


@app.route('/api/launch/review/<draft_id>', methods=['POST'])
@limiter.exempt if limiter else lambda f: f
def launch_review_action(draft_id):
    data = request.get_json(silent=True) or {}
    action = data.get('action', '')
    _, set_status, approve_and_post = _launch_review_modules()

    if action == 'reject':
        ok = set_status(draft_id, 'rejected')
        return jsonify({'ok': ok, 'status': 'rejected'})
    if action == 'approve':
        result = approve_and_post(draft_id)
        return jsonify(result)
    return jsonify({'ok': False, 'error': 'invalid_action'}), 400


@app.route('/why-no-dex')
@limiter.exempt if limiter else lambda f: f
def why_no_dex():
    """SEO explainer: why SINC shows 'no route' on DEXes"""
    return render_template('why_no_dex.html')


@app.route('/docs')
@app.route('/docs/')
@limiter.exempt if limiter else lambda f: f
def docs():
    """SINCOR project documentation"""
    return render_template('docs.html')


@app.route('/buy')
@limiter.exempt if limiter else lambda f: f
def buy():
    """Buy SINCOR - Main store page with all products"""
    # Get PayPal client ID from environment only (no hardcoded fallback)
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('buy.html', paypal_client_id=paypal_client_id)


@app.route('/paypal-test')
@limiter.exempt if limiter else lambda f: f
def paypal_test():
    """PayPal SDK test page"""
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('paypal_test.html', paypal_client_id=paypal_client_id)


@app.route('/paypal-test2')
@limiter.exempt if limiter else lambda f: f
def paypal_test2():
    """PayPal SDK test - No intent parameter"""
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('paypal_test2.html', paypal_client_id=paypal_client_id)


@app.route('/paypal-test3')
@limiter.exempt if limiter else lambda f: f
def paypal_test3():
    """PayPal SDK test - Subscription intent"""
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('paypal_test3.html', paypal_client_id=paypal_client_id)


@app.route('/paypal-test4')
@limiter.exempt if limiter else lambda f: f
def paypal_test4():
    """PayPal SDK test - Components parameter"""
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('paypal_test4.html', paypal_client_id=paypal_client_id)


@app.route('/paypal-summary')
@limiter.exempt if limiter else lambda f: f
def paypal_summary():
    """PayPal SDK test summary page"""
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('paypal_summary.html', paypal_client_id=paypal_client_id)


@app.route('/paypal-diagnostic')
@limiter.exempt if limiter else lambda f: f
def paypal_diagnostic():
    """PayPal SDK diagnostic with detailed logging"""
    paypal_client_id = os.getenv('PAYPAL_REST_API_ID', '')
    return render_template('paypal_diagnostic.html', paypal_client_id=paypal_client_id)


@app.route('/payment/success')
@limiter.exempt if limiter else lambda f: f
def payment_success():
    """Payment success page with order details"""
    return render_template('payment_success.html')


@app.route('/payment/cancel')
@limiter.exempt if limiter else lambda f: f
def payment_cancel():
    """Payment cancellation page"""
    return render_template('payment_cancel.html')


@app.route('/api/payment/webhook', methods=['POST'])
@limiter.limit(PAYMENT_LIMITS) if limiter else lambda f: f
def payment_webhook():
    """Legacy PayPal webhook — fulfillment dispatch REMOVED (fail closed).

    Loop scope payment-webhook-auth (seat-1 review, 2026-12-10, of
    main @ bad60f61b): this handler fulfilled orders built entirely
    from unauthenticated, unsigned JSON — a forged post could mint a
    DELIVERED order for any product at any price and receive its
    delivery_url. That is exactly the dispatch the production billing
    blueprint deleted in Base44 fix #2 (see paypal_webhook in
    mvp_blueprints/billing.py): an unverified JSON webhook must never
    reach fulfillment. The legacy app has no PayPal verification path
    (no webhook-signature verification, no IPN _notify-validate), so
    there is no safe way to keep any dispatch here: every post is
    rejected and nothing is fulfilled. Verified payment intake lives
    in the production app (Stripe signature-verified webhook and
    PayPal IPN verified with PayPal before handling).
    """
    print("[WEBHOOK] Rejected unverified legacy /api/payment/webhook post")
    return jsonify({
        'error': 'Unverified webhook events are not accepted. '
                 'Use the verified payment intake on the production app.'
    }), 400


@app.route('/my-orders')
@limiter.exempt if limiter else lambda f: f
def my_orders():
    """Customer portal - view purchased products"""
    return render_template('my_orders.html')


# ---------------------------------------------------------------------------
# Customer-order lookup guard (loop scope orders-email-auth, 2026-12-10).
#
# GET /api/orders/<email> previously returned any customer's orders —
# including delivery_url — to anonymous callers (the production billing
# blueprint copy was identity-gated in AUDIT P1 finding 2; this legacy
# copy was not). The contract now mirrors billing.py, hardened per the
# independent review:
#   * admin: _legacy_admin_request_ok() (full-match admin session /
#     admin-role JWT / X-Admin-Key header) may query any email;
#   * customer: an ACCESS JWT (Bearer header or access_token cookie)
#     whose sub, normalized, equals the requested email, normalized —
#     or a signed session carrying user_email equal to it. Refresh
#     tokens are rejected explicitly (decode_token does not check the
#     type claim, and refresh tokens live 30 days). No identity is ever
#     taken from query args, the body, or non-allowlisted headers;
#   * 401 when no usable credential is presented, 400 for a malformed
#     email (after authentication), 403 when a valid credential names
#     someone else — identical for existent and nonexistent emails.
# In a pure legacy deployment no customer tokens are minted (the legacy
# login issues admin tokens only), so the customer leg is fail-closed
# admin-only in practice; mvp-minted customer tokens validate here via
# the shared JWT config, which is the intended billing parity.
# All comparisons go through a bytes-based constant-time compare that
# fails closed on non-ASCII input instead of raising TypeError.
# ---------------------------------------------------------------------------

def _orders_ct_eq(a: str, b: str) -> bool:
    import hmac

    try:
        return hmac.compare_digest(
            str(a).encode("utf-8", "surrogatepass"),
            str(b).encode("utf-8", "surrogatepass"),
        )
    except (TypeError, ValueError):
        return False


def _ascii_lower(value: str) -> str:
    """Lowercase ASCII A-Z only.

    str.lower() also maps Unicode confusables (e.g. U+212A KELVIN SIGN
    -> 'k'), which would let a confusable spelling collide with the
    ASCII spelling of a different customer's email (seat-2 finding
    F-C). Email matching here is ASCII-only by contract.
    """
    return "".join(
        chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in value
    )


def _raw_jwt_token_type(token):
    """The token's RAW 'type' claim, read from the unverified payload.

    flask_jwt_extended.decode_token() silently defaults a MISSING
    'type' claim to 'access', so a type check on its output cannot
    distinguish a real access token from a typeless one (seat-2
    finding F-A). Read the claim from the raw payload segment instead;
    signature/expiry verification still happens in decode_token().
    Returns None for anything malformed.
    """
    import base64
    import json

    try:
        parts = str(token).split(".")
        if len(parts) != 3:
            return None
        segment = parts[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")))
        if not isinstance(payload, dict):
            return None
        raw_type = payload.get("type")
        return raw_type if isinstance(raw_type, str) else None
    except Exception:
        return None


def _orders_normalize_email(value):
    """strip + ASCII-lower + format check (mirrors mvp_app.validate_email,
    except non-ASCII input is rejected outright — see _ascii_lower)."""
    import re

    if not value or not isinstance(value, str):
        return None
    if not value.isascii():
        return None
    candidate = _ascii_lower(value.strip())[:254]
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return candidate if re.match(pattern, candidate) else None


def _orders_customer_identity():
    """Normalized customer identity for this request, or None.

    Sources, in order: an access JWT (Bearer header, then the
    access_token cookie) — sub claim only, type must be 'access'; then
    the signed session's user_email. Anything else (query, body,
    custom headers) is never an identity source.
    """
    token = None
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[len("Bearer "):].strip()
    if not token and request.cookies:
        token = request.cookies.get("access_token")
    if token:
        try:
            from flask_jwt_extended import decode_token

            # The RAW type claim must be 'access' — decode_token()
            # defaults a missing claim to 'access', so its output
            # alone cannot enforce this (seat-2 finding F-A).
            if _raw_jwt_token_type(token) == "access":
                decoded = decode_token(token)
                if decoded.get("type") == "access":
                    sub = decoded.get("sub")
                    if sub:
                        return _ascii_lower(str(sub).strip())
        except Exception:
            pass
    try:
        session_email = session.get("user_email")
    except Exception:
        session_email = None
    if session_email:
        return _ascii_lower(str(session_email).strip())
    return None


@app.route('/api/orders/<email>')
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def get_customer_orders(email):
    """Get all orders for a customer email (owner or admin only)."""
    # Authenticate before the availability branch and before email
    # validation, so status codes never oracle system state or address
    # validity to anonymous callers (billing.py order: 401 -> 400 -> 403).
    is_admin = _legacy_admin_request_ok()
    identity = None if is_admin else _orders_customer_identity()
    if not is_admin and not identity:
        return jsonify({'error': 'Authentication required'}), 401

    normalized_email = _orders_normalize_email(email)
    if not normalized_email:
        return jsonify({'error': 'Invalid email format'}), 400

    if not is_admin and not _orders_ct_eq(identity, normalized_email):
        print(
            f"[ORDERS] Forbidden order lookup: identity={identity!r} "
            f"requested={normalized_email!r} from {request.remote_addr}"
        )
        return jsonify({'error': 'Forbidden'}), 403

    if not FULFILLMENT_AVAILABLE:
        return jsonify({'error': 'Fulfillment system not available'}), 503

    try:
        # The in-process store matches customer_email exactly
        # (case-sensitive); filter case-insensitively here so an owner
        # whose stored case differs from the normalized query still gets
        # exactly their own orders — and nobody else's.
        orders = [
            order
            for order in fulfillment_system.orders.values()
            if _ascii_lower(str(order.customer_email).strip()) == normalized_email
        ]

        return jsonify({
            'success': True,
            'orders': [
                {
                    'order_id': order.order_id,
                    'product_name': order.product_name,
                    'amount': order.amount,
                    'created_at': order.created_at,
                    'delivery_status': order.delivery_status.value,
                    'delivery_url': order.delivery_url
                }
                for order in orders
            ]
        })

    except Exception:
        # Never return exception text to the caller (loop finding F3).
        print("[ORDERS] Order lookup failed unexpectedly")
        return jsonify({'error': 'Order lookup failed'}), 500


@app.route('/privacy')
@limiter.exempt if limiter else lambda f: f
def privacy():
    """Privacy policy page"""
    return render_template('privacy.html')


@app.route('/example')
@limiter.exempt if limiter else lambda f: f
def example():
    """Sample smart contract review (public demonstration)"""
    return render_template('example.html')


@app.route('/terms')
@limiter.exempt if limiter else lambda f: f
def terms():
    """Terms of service page"""
    return render_template('terms.html')


@app.route('/security')
@limiter.exempt if limiter else lambda f: f
def security():
    """Security and compliance page"""
    return render_template('security.html')


# ==================== ENVIRONMENT TEST ROUTES ====================

@app.route('/api/test/paypal')
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def test_paypal():
    """Test PayPal environment variables (ADMIN ONLY, RATE LIMITED).

    Never returns any part of a credential value: presence booleans
    only. The route is additionally gated by _test_routes_admin_gate.
    """
    paypal_client_id = os.environ.get('PAYPAL_REST_API_ID')
    paypal_secret = os.environ.get('PAYPAL_REST_API_SECRET')
    paypal_sandbox = os.environ.get('PAYPAL_SANDBOX', 'true')

    return jsonify({
        'paypal_configured': bool(paypal_client_id and paypal_secret),
        'client_id_set': bool(paypal_client_id),
        'secret_set': bool(paypal_secret),
        'sandbox_mode': paypal_sandbox.lower() == 'true'
    })


@app.route('/api/test/google')
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def test_google():
    """Test Google API environment variables (ADMIN ONLY, RATE LIMITED).

    Presence booleans only — no key previews. Gated by
    _test_routes_admin_gate.
    """
    google_api_key = os.environ.get('GOOGLE_API_KEY')
    google_places_key = os.environ.get('GOOGLE_PLACES_API_KEY')

    return jsonify({
        'google_api_configured': bool(google_api_key),
        'google_places_configured': bool(google_places_key)
    })


@app.route('/api/test/environment')
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def test_environment():
    """Test all environment variables for presence and basic validation.

    ADMIN ONLY (gated by _test_routes_admin_gate) and redacted: each
    variable reports only whether it is configured and passes a coarse
    format check. No preview of the value and no length are ever
    returned — a prefix plus an exact length materially narrows a
    secret search and confirms which credentials exist.
    """

    # Test core environment variables for SINCOR platform
    test_vars = [
        'ANTHROPIC_API_KEY',
        'GOOGLE_ADS_API_ID',
        'GOOGLE_ADS_API_KEY',
        'GOOGLE_API_KEY',
        'GOOGLE_OAUTH_CLIENT_ID',
        'GOOGLE_OAUTH_CLIENT_SECRET',
        'PAYPAL_ENV',
        'PAYPAL_REST_API_ID',
        'PAYPAL_REST_API_SECRET',
        'SECRET_KEY',
        'JWT_SECRET_KEY',
        'ADMIN_USERNAME',
        'ADMIN_PASSWORD',
        'SQUARE_APP_ID',
        'SQUARE_APP_SECRET',
        'TWILO_AUTH',
        'TWILO_ID',
        'TWILO_NUMBER'
    ]

    results = {}
    for var_name in test_vars:
        actual_value = os.environ.get(var_name)
        if actual_value:
            # Basic validation for each type
            is_valid = len(actual_value.strip()) > 10  # All should be longer than 10 chars
            results[var_name] = {
                'configured': True,
                'valid_format': is_valid
            }
        else:
            results[var_name] = {
                'configured': False,
                'valid_format': False
            }

    # Calculate summary
    total_vars = len(test_vars)
    configured_vars = sum(1 for r in results.values() if r['configured'])
    valid_vars = sum(1 for r in results.values() if r['valid_format'])

    # Service readiness based on presence and basic validation
    paypal_ready = (results.get('PAYPAL_REST_API_ID', {}).get('valid_format', False) and
                   results.get('PAYPAL_REST_API_SECRET', {}).get('valid_format', False))
    google_ready = results.get('GOOGLE_API_KEY', {}).get('valid_format', False)
    anthropic_ready = results.get('ANTHROPIC_API_KEY', {}).get('valid_format', False)
    auth_ready = results.get('JWT_SECRET_KEY', {}).get('valid_format', False)

    return jsonify({
        'total_variables': total_vars,
        'configured_count': configured_vars,
        'valid_count': valid_vars,
        'success_rate': round((valid_vars / total_vars) * 100, 1),
        'services': {
            'paypal_integration_ready': paypal_ready,
            'google_apis_ready': google_ready,
            'anthropic_ai_ready': anthropic_ready,
            'authentication_ready': auth_ready,
            'rate_limiting_ready': RATE_LIMIT_AVAILABLE,
            'monetization_available': paypal_ready
        },
        'detailed_results': results
    })


# ==================== PAYMENT ROUTES (PROTECTED + RATE LIMITED) ====================

@app.route('/api/payment/create', methods=['POST'])
@limiter.limit(PAYMENT_LIMITS) if limiter else lambda f: f
def create_payment():
    """Create a PayPal payment (PUBLIC + RATE LIMITED + VALIDATED)"""
    if not PAYPAL_AVAILABLE:
        return jsonify({'error': 'PayPal integration not available'}), 503

    try:
        # Allow both authenticated and public purchases
        current_user = None
        if request.headers.get('Authorization'):
            try:
                from flask_jwt_extended import verify_jwt_in_request
                verify_jwt_in_request(optional=True)
                current_user = get_jwt_identity()
            except Exception:
                pass

        payment_data = request.get_json()

        # SECURITY: Validate input using Pydantic model
        if VALIDATION_AVAILABLE:
            validated_data, error = validate_request(PaymentCreateRequest, payment_data)
            if error:
                return jsonify({'error': error}), 400
            payment_data = validated_data

        # Create payment request
        payment_request = PaymentRequest(
            amount=float(payment_data['amount']),
            currency=payment_data.get('currency', 'USD'),
            description=payment_data['description'],
            customer_email=payment_data.get('customer_email', ''),
            order_id=payment_data.get('order_id', ''),
            return_url=payment_data.get('return_url', request.host_url + 'payment/success'),
            cancel_url=payment_data.get('cancel_url', request.host_url + 'payment/cancel')
        )

        # Process payment synchronously
        result = paypal_processor.create_payment_sync(payment_request)

        user_info = current_user if current_user else "guest"
        print(f"Payment created by: {user_info} - Amount: ${payment_data['amount']}")

        return jsonify({
            'success': result.success,
            'payment_id': result.payment_id,
            'approval_url': result.approval_url,
            'amount': result.amount,
            'status': result.status.value
        })

    except Exception as e:
        return jsonify({'error': f'Payment creation failed: {str(e)}'}), 500


@app.route('/api/payment/execute', methods=['POST'])
@limiter.limit(PAYMENT_LIMITS) if limiter else lambda f: f
def execute_payment():
    """Execute a PayPal payment after approval (PUBLIC + RATE LIMITED + VALIDATED)"""
    if not PAYPAL_AVAILABLE:
        return jsonify({'error': 'PayPal integration not available'}), 503

    try:
        # Allow both authenticated and public purchases
        current_user = None
        if request.headers.get('Authorization'):
            try:
                from flask_jwt_extended import verify_jwt_in_request
                verify_jwt_in_request(optional=True)
                current_user = get_jwt_identity()
            except Exception:
                pass

        payment_data = request.get_json()

        # SECURITY: Validate input using Pydantic model
        if VALIDATION_AVAILABLE:
            validated_data, error = validate_request(PaymentExecuteRequest, payment_data)
            if error:
                return jsonify({'error': error}), 400
            payment_data = validated_data

        payment_id = payment_data.get('payment_id')
        payer_id = payment_data.get('payer_id')

        # Execute payment synchronously
        result = paypal_processor.execute_payment_sync(payment_id, payer_id)

        user_info = current_user if current_user else "guest"
        print(f"Payment executed by: {user_info} - Payment ID: {payment_id}")

        return jsonify({
            'success': result.success,
            'payment_id': result.payment_id,
            'status': result.status.value,
            'amount': result.amount,
            'net_amount': result.net_amount,
            'transaction_fee': result.transaction_fee
        })

    except Exception as e:
        return jsonify({'error': f'Payment execution failed: {str(e)}'}), 500


@app.route('/api/monetization/start', methods=['POST'])
@admin_required()
@limiter.limit(ADMIN_LIMITS) if limiter else lambda f: f
def start_monetization():
    """Start the monetization engine (PROTECTED + RATE LIMITED - admin only)"""
    if not MONETIZATION_AVAILABLE:
        return jsonify({'error': 'Monetization engine not available'}), 503

    try:
        current_user = get_jwt_identity()
        print(f"Monetization engine started by: {current_user}")

        # Execute monetization strategy synchronously
        # Note: This should be moved to a background task queue (Celery) for production

        return jsonify({
            'success': True,
            'message': 'Monetization engine started successfully',
            'note': 'Running synchronously - consider using Celery for background processing',
            'started_by': current_user
        })

    except Exception as e:
        return jsonify({'error': f'Failed to start monetization: {str(e)}'}), 500


@app.route('/api/monetization/status')
@limiter.limit(MONITORING_LIMITS) if limiter else lambda f: f
def monetization_status():
    """Get monetization engine status (RATE LIMITED)"""
    return jsonify({
        'paypal_available': PAYPAL_AVAILABLE,
        'monetization_available': MONETIZATION_AVAILABLE,
        'waitlist_available': WAITLIST_AVAILABLE,
        'auth_available': AUTH_AVAILABLE,
        'rate_limit_available': RATE_LIMIT_AVAILABLE,
        'environment_configured': bool(os.environ.get('PAYPAL_REST_API_ID')),
        'production_mode': os.environ.get('PAYPAL_ENV', 'sandbox') == 'live'
    })


# ==================== ERROR HANDLERS ====================

@app.errorhandler(404)
def not_found(error):
    return jsonify({'error': 'Not found'}), 404


@app.errorhandler(500)
def internal_error(error):
    return jsonify({'error': 'Internal server error'}), 500


# ---------------------------------------------------------------------------
# Command Center admin gate (hunt-32 W-44 — Builder B bypass closure).
#
# create_app() mounts command_center_bp, whose routes declare no auth of
# their own. Production (sincor2.mvp_app) runs _require_admin as a
# before_request guard over every /api/command-center/* path, with the
# standing rule: do not mount this blueprint on any app without an
# equivalent guard in front of these paths. This factory mounted it
# bare, so the killswitch POST, the grade-task POST, and the
# roster/status GETs were anonymous here (Builder B PoC: an
# unauthenticated kill flipped the token-budget controller to killed).
#
# The check below mirrors mvp_app._require_admin semantics against the
# same credential sources (ADMIN_USERNAME / ADMIN_PASSWORD env), in the
# same shape as the waitlist handler's _is_admin_request mirror:
#   * admin session: session["is_admin"] set and session
#     ["admin_username"] matching ADMIN_USERNAME, or
#   * a Bearer JWT (or access_token cookie) whose sub is the admin
#     username AND whose role claim is 'admin' (sub alone is never
#     sufficient — hunt-32 W-44), or
#   * the X-Admin-Key header matching ADMIN_PASSWORD (header ONLY —
#     never the request body, query string, form, or cookies).
# Fail-closed: any missing, mismatched, or un-comparable credential
# (e.g. a non-ASCII key, which hmac.compare_digest cannot compare)
# returns False and the gate answers 401.
# ---------------------------------------------------------------------------

def _legacy_admin_request_ok() -> bool:
    import hmac

    admin_username = (os.environ.get("ADMIN_USERNAME") or "").strip()
    admin_password = (os.environ.get("ADMIN_PASSWORD") or "").strip()

    def _ct_eq(a: str, b: str) -> bool:
        try:
            return hmac.compare_digest(a, b)
        except (TypeError, ValueError):
            return False

    if session.get("is_admin") and admin_username:
        if _ct_eq(
            str(session.get("admin_username") or "").lower(),
            admin_username.lower(),
        ):
            return True

    token = None
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[len("Bearer "):].strip()
    elif request.cookies:
        token = request.cookies.get("access_token")
    if token and admin_username:
        try:
            from flask_jwt_extended import decode_token

            decoded = decode_token(token)
            # The RAW type claim must be 'access': decode_token()
            # defaults a missing 'type' to 'access', and a refresh
            # token carrying a role claim must never authenticate as
            # an access token (loop seat-2 finding F-B).
            if (
                decoded.get("role") == "admin"
                and _raw_jwt_token_type(token) == "access"
                and _ct_eq(
                    str(decoded.get("sub") or "").lower(), admin_username.lower()
                )
            ):
                return True
        except Exception:
            pass

    key = request.headers.get("X-Admin-Key", "")
    if key and admin_password:
        if _ct_eq(str(key), admin_password):
            return True

    return False


@app.before_request
def _command_center_api_admin_gate():
    if request.path.startswith("/api/command-center/"):
        if not _legacy_admin_request_ok():
            return jsonify({'error': 'Unauthorized'}), 401
    return None


@app.before_request
def _test_routes_admin_gate():
    # The /api/test/* diagnostics report which credentials are
    # configured. They were previously reachable anonymously (only
    # rate-limited) and returned secret previews + lengths. Same rule
    # as the Command Center mount: never expose this surface without
    # the admin gate in front of it.
    if request.path.startswith("/api/test/"):
        if not _legacy_admin_request_ok():
            return jsonify({'error': 'Unauthorized'}), 401
    return None


def create_app():
    """Application factory for testing and programmatic use."""
    try:
        from sincor2.error_handling import register_error_handlers
        register_error_handlers(app)
    except Exception as e:
        print(f"Error handlers not available: {e}")
    try:
        from sincor2.sinc_access import SINCAccessManager, SINCMeter
        app.extensions["sinc_access"] = SINCAccessManager()
        app.extensions["sinc_meter"] = SINCMeter()
    except Exception as e:
        print(f"SINC access manager not available: {e}")
    try:
        from sincor2.platform_bootstrap import bootstrap_platform
        bootstrap_platform(app)
    except Exception as e:
        print(f"Platform bootstrap not available: {e}")
    # Register Stripe processor into extensions so blueprints can access it.
    try:
        import sincor2.app as _self
        stripe_cls = getattr(_self, "StripeCheckout", None)
        if stripe_cls is None:
            from sincor2.stripe_checkout import StripeCheckout as stripe_cls  # type: ignore[assignment]
        app.extensions["stripe_checkout"] = stripe_cls(
            api_key=os.environ.get("STRIPE_SECRET_KEY")
        )
    except Exception as e:
        print(f"Stripe extension not available: {e}")
    try:
        from sincor2.blueprints.auth import auth_bp
        app.register_blueprint(auth_bp)
    except Exception as e:
        print(f"Auth blueprint not available: {e}")
    try:
        from sincor2.blueprints.marketplace import marketplace_bp
        app.register_blueprint(marketplace_bp)
    except Exception as e:
        print(f"Marketplace blueprint not available: {e}")
    try:
        from sincor2.blueprints.contract_net import contract_net_bp
        app.register_blueprint(contract_net_bp)
    except Exception as e:
        print(f"Contract-Net blueprint not available: {e}")
    try:
        from sincor2.blueprints.cortex import cortex_bp
        app.register_blueprint(cortex_bp)
    except Exception as e:
        print(f"Cortex blueprint not available: {e}")
    try:
        from sincor2.blueprints.registry import registry_bp
        app.register_blueprint(registry_bp)
    except Exception as e:
        print(f"Registry blueprint not available: {e}")
    try:
        from sincor2.blueprints.payments import payments_bp
        app.register_blueprint(payments_bp)
    except Exception as e:
        print(f"Payments blueprint not available: {e}")
    try:
        from sincor2.blueprints.sinc import sinc_bp
        app.register_blueprint(sinc_bp)
    except Exception as e:
        print(f"SINC blueprint not available: {e}")
    try:
        from sincor2.blueprints.waitlist import waitlist_bp
        app.register_blueprint(waitlist_bp)
    except Exception as e:
        print(f"Waitlist blueprint not available: {e}")
    try:
        from sincor2.mvp_blueprints.discovery import bp as discovery_bp
        app.register_blueprint(discovery_bp)
    except Exception as e:
        print(f"Discovery blueprint not available: {e}")
    try:
        from verticals.auto_detailing.blueprint import register_chroma
        register_chroma(app)
    except Exception as e:
        print(f"CHROMA blueprint not available: {e}")
    try:
        from sincor2.blueprints.command_center import command_center_bp
        app.register_blueprint(command_center_bp)
        # Bootstrap token budget controller from agent YAML definitions
        try:
            from sincor2.token_budget_controller import bootstrap_from_agent_yamls
            import os as _os
            _agents_dir = _os.path.join(
                _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))),
                "agents",
            )
            bootstrap_from_agent_yamls(_agents_dir)
        except Exception as _tbc_err:
            print(f"Token budget bootstrap warning: {_tbc_err}")
    except Exception as e:
        print(f"Command center blueprint not available: {e}")
    try:
        from sincor2.liveness import attach_liveness
        attach_liveness(app)
    except Exception as e:
        print(f"Liveness disclosure not available: {e}")
    try:
        from sincor2.a2a_bootstrap import register_a2a
        if not register_a2a(app):
            print("A2A integration not available: register_a2a returned False")
        from sincor2.task_queue import register_flask_routes
        register_flask_routes(app)
    except Exception as e:
        print(f"A2A integration not available: {e}")
    try:
        from sincor2.a2a_inbound import register as register_a2a_inbound
        register_a2a_inbound(app)
    except Exception as e:
        print(f"A2A inbound not available: {e}")
    try:
        from sincor2.rail_routes import init_rail_routes
        init_rail_routes(app)
    except Exception as e:
        print(f"Rail routes not available: {e}")
    try:
        from sincor2.rail_delivery import init_rail_delivery_routes
        init_rail_delivery_routes(app)
    except Exception as e:
        print(f"Rail delivery routes not available: {e}")
    return app


# ==================== MAIN ====================

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug_mode = os.environ.get('FLASK_ENV') == 'development'

    print("\n" + "="*60)
    print("SINCOR MASTER PLATFORM")
    print("="*60)
    print(f"Port: {port}")
    print(f"Debug mode: {debug_mode}")
    print(f"Authentication: {'ENABLED' if AUTH_AVAILABLE else 'DISABLED'}")
    print(f"Rate Limiting: {'ENABLED' if RATE_LIMIT_AVAILABLE else 'DISABLED'}")
    print(f"PayPal: {'ENABLED' if PAYPAL_AVAILABLE else 'DISABLED'}")
    print(f"Monetization: {'ENABLED' if MONETIZATION_AVAILABLE else 'DISABLED'}")
    print(f"Waitlist: {'ENABLED' if WAITLIST_AVAILABLE else 'DISABLED'}")

    if WAITLIST_AVAILABLE:
        print(f"Database: {waitlist_manager.db_path}")

    if AUTH_AVAILABLE:
        env = os.environ.get('FLASK_ENV', os.environ.get('ENVIRONMENT', 'production')).lower()
        is_prod = env not in ('development', 'dev', 'test', 'testing', 'local')
        admin_pw_set = bool(os.environ.get('ADMIN_PASSWORD')) and os.environ.get('ADMIN_PASSWORD') != 'changeme123'
        print("\nAdmin credentials:")
        print(f"  Username: {os.environ.get('ADMIN_USERNAME', 'admin')}")
        if admin_pw_set:
            print("  Password: <configured via ADMIN_PASSWORD env var>")
        elif is_prod:
            print("  Password: NOT CONFIGURED — admin auth is REJECTED in production")
            print("  ⚠️  Set ADMIN_PASSWORD env var to a strong value before launch.")
        else:
            print("  Password: <dev default — DO NOT use in production>")

    if RATE_LIMIT_AVAILABLE:
        print("\nRate Limiting Active:")
        print("  Authentication: 5/min, 20/hour, 50/day")
        print("  Payments: 10/min, 50/hour, 200/day")
        print("  Public endpoints: 20/min, 100/hour, 500/day")

    print("="*60 + "\n")

    app.run(host='0.0.0.0', port=port, debug=debug_mode)
