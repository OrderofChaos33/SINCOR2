"""Production route blueprints extracted from mvp_app."""
from __future__ import annotations

from flask import Flask


# NOTE (machine surfaces, 2026-10-28; updated 2026-12-09): there used
# to be a before_request hook here that redirected browser-Accept GETs
# away from machine URLs (/.well-known/agent-card.json -> /agent-card,
# /api/a2a/quote?skill_id=toa-decision -> /toa, /docs/a2a ->
# /register-agent). The redirect hook stays removed on purpose: machine
# URLs never bounce. What changed on 2026-12-09 (founder-directed — the
# homepage buttons land humans on these URLs, and raw JSON read as
# broken) is representation, not routing: /.well-known/agent-card.json
# and /api/a2a/quote now negotiate in place (see
# sincor2/a2a_human_views.py). A GET whose Accept header prefers
# text/html receives an HTML rendering of the same payload at the same
# URL; every other request receives the identical JSON as before. The
# legacy card (/.well-known/agent.json) and /docs/a2a were not part of
# the directive and still serve JSON for every Accept header. The human
# explainers live at /agent-card, /toa and /register-agent and link TO
# the machine URLs. Pinned by tests/pytest/test_machine_surfaces.py
# and tests/pytest/test_human_readable_cards.py.


def register_mvp_blueprints(app: Flask) -> None:
    from sincor2.mvp_blueprints.health_aliases import bp as health_alias_bp
    from sincor2.mvp_blueprints.health import bp as health_bp
    from sincor2.mvp_blueprints.ops import bp as ops_bp
    from sincor2.mvp_blueprints.auth import bp as auth_bp
    from sincor2.mvp_blueprints.billing import bp as billing_bp
    from sincor2.mvp_blueprints.pages import bp as pages_bp
    from sincor2.mvp_blueprints.webbuilder import bp as webbuilder_bp
    from sincor2.mvp_blueprints.sinc import bp as sinc_bp
    from sincor2.mvp_blueprints.launch import bp as launch_bp
    from sincor2.mvp_blueprints.admin import bp as admin_bp
    from sincor2.mvp_blueprints.discovery import bp as discovery_bp

    app.register_blueprint(health_alias_bp)
    app.register_blueprint(discovery_bp)

    for bp in (
        health_bp,
        ops_bp,
        auth_bp,
        billing_bp,
        pages_bp,
        webbuilder_bp,
        sinc_bp,
        launch_bp,
        admin_bp,
    ):
        app.register_blueprint(bp)

    try:
        from sincor2.mvp_blueprints.wardrobe import bp as wardrobe_bp

        app.register_blueprint(wardrobe_bp)
    except Exception as exc:  # pragma: no cover — checkout must still boot
        print(f"Wardrobe blueprint not available: {exc}")

    try:
        from sincor2.mvp_blueprints.freshness import bp as freshness_bp

        app.register_blueprint(freshness_bp)
    except Exception as exc:  # pragma: no cover
        print(f"Freshness blueprint not available: {exc}")

    try:
        from verticals.auto_detailing.blueprint import register_chroma

        register_chroma(app)
    except Exception as exc:  # pragma: no cover - platform still boots without CHROMA
        print(f"CHROMA blueprint not available: {exc}")

    try:
        from sincor2.underwriting.blueprint import mount_underwriting

        mount_underwriting(app)
    except Exception as exc:  # pragma: no cover
        print(f"Underwriting blueprint not available: {exc}")

    try:
        # Consolidation: /api/metrics/treasury previously lived only on the
        # legacy sincor2.app. Attach the maintained view from the monitoring
        # blueprint (without its /health route, which mvp_app already serves).
        from sincor2.blueprints.monitoring import (
            treasury_metrics,
            treasury_metrics_public,
        )

        app.add_url_rule(
            "/api/metrics/treasury", view_func=treasury_metrics, methods=["GET"]
        )
        # Anonymous ledger-only variant for the homepage stats strip
        # (observability build #1): the JWT-gated route above 401s every
        # anonymous homepage fetch, which is what broke the strip.
        app.add_url_rule(
            "/api/metrics/treasury/public",
            view_func=treasury_metrics_public,
            methods=["GET"],
        )
    except Exception as exc:  # pragma: no cover
        print(f"Treasury metrics route not available: {exc}")
