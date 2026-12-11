"""Outside review (2026-12-10) top live fix: the OAuth START routes
/auth/google and /auth/github returned HTTP 500 when the provider call
threw, because authorize_redirect() had no exception handler (the
callbacks already redirect with error=oauth_failed). A customer facing
the login page hit a dead end. The start routes must redirect to
/signup?error=oauth_failed instead of 500ing.
"""
from __future__ import annotations

import pytest
from flask import redirect


@pytest.fixture()
def mvp_client():
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app.test_client()


class _BoomProvider:
    def authorize_redirect(self, redirect_uri):
        raise RuntimeError("provider blew up")


class _OkProvider:
    def __init__(self):
        self.seen_redirect_uri = None

    def authorize_redirect(self, redirect_uri):
        self.seen_redirect_uri = redirect_uri
        return redirect("https://provider.example/authorize")


class _StubOAuth:
    def __init__(self, provider):
        self.google = provider
        self.github = provider


@pytest.fixture()
def boom_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    stub = _StubOAuth(_BoomProvider())
    monkeypatch.setattr(mvp, "oauth", stub)
    monkeypatch.setattr(auth_mod, "oauth", stub)
    return stub


@pytest.fixture()
def ok_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    stub = _StubOAuth(_OkProvider())
    monkeypatch.setattr(mvp, "oauth", stub)
    monkeypatch.setattr(auth_mod, "oauth", stub)
    return stub


@pytest.fixture()
def no_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    class _Empty:
        pass

    monkeypatch.setattr(mvp, "oauth", _Empty())
    monkeypatch.setattr(auth_mod, "oauth", _Empty())


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
def test_oauth_start_failure_redirects_not_500(mvp_client, boom_oauth, path):
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]


@pytest.mark.parametrize(
    "path,provider,callback",
    [
        ("/auth/google", "google", "/auth/google/callback"),
        ("/auth/github", "github", "/auth/github/callback"),
    ],
)
def test_oauth_start_success_still_redirects_to_provider(
    mvp_client, ok_oauth, path, provider, callback
):
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, r.status_code)
    assert r.headers["Location"].startswith("https://provider.example/authorize")
    # The provider must receive the REAL callback URI for this provider —
    # a wrong-but-resolvable endpoint would silently break live OAuth.
    seen = getattr(ok_oauth, provider).seen_redirect_uri
    assert seen is not None and seen.endswith(callback), seen


class _NoneProvider:
    """Provider whose authorize_redirect returns None instead of raising.

    Regression (re-check 2026-12-10, seat 2): a None return escaped the
    start-route guard — Flask raises TypeError for a None view return
    OUTSIDE the try/except, producing a 500 in production.
    """

    def authorize_redirect(self, redirect_uri):
        return None


@pytest.fixture()
def none_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    stub = _StubOAuth(_NoneProvider())
    monkeypatch.setattr(mvp, "oauth", stub)
    monkeypatch.setattr(auth_mod, "oauth", stub)
    return stub


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
def test_oauth_start_none_response_redirects_not_500(mvp_client, none_oauth, path):
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]


class _BadTypeProvider:
    """Provider returning a non-Response value (bool/int) instead of raising.

    Same flaw class as _NoneProvider, generalized by the re-review of the
    None fix: Flask's invalid-return TypeError fires outside the try for
    ANY non-Response return, so the guard must validate the type.
    """

    def __init__(self, value):
        self._value = value

    def authorize_redirect(self, redirect_uri):
        return self._value


@pytest.fixture()
def badtype_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    def _install(value):
        stub = _StubOAuth(_BadTypeProvider(value))
        monkeypatch.setattr(mvp, "oauth", stub)
        monkeypatch.setattr(auth_mod, "oauth", stub)
        return stub

    return _install


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize("value", [False, 12345])
def test_oauth_start_invalid_type_response_redirects_not_500(
    mvp_client, badtype_oauth, path, value
):
    badtype_oauth(value)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, value, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]


class _BadStatusProvider:
    """Provider returning a real Response with a non-redirect status.

    Regression (re-check 2026-12-10 ~22:09 CST, seat 2 LOW): the type-only
    isinstance guard passed ANY werkzeug Response through verbatim, so a
    provider response carrying status 500 (or 200) with a provider body
    reached the client — the start routes' no-500 / no-leak guarantee did
    not hold for that class. authorize_redirect's contract is a 3xx
    redirect to the provider; anything else is a start failure.
    """

    def __init__(self, status):
        self._status = status

    def authorize_redirect(self, redirect_uri):
        from werkzeug.wrappers import Response

        return Response("provider-body-marker", status=self._status)


@pytest.fixture()
def badstatus_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    def _install(status):
        stub = _StubOAuth(_BadStatusProvider(status))
        monkeypatch.setattr(mvp, "oauth", stub)
        monkeypatch.setattr(auth_mod, "oauth", stub)
        return stub

    return _install


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize("status", [200, 500])
def test_oauth_start_non_redirect_response_redirects_not_passed_through(
    mvp_client, badstatus_oauth, path, status
):
    badstatus_oauth(status)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, status, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
def test_oauth_start_provider_not_ready_redirects_unavailable(
    mvp_client, no_oauth, path
):
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_unavailable")
