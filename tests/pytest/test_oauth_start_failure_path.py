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


class _SpoofedStatusResponse:
    pass


class _SpoofProvider:
    """Provider returning a Response subclass that spoofs status_code.

    Regression (re-check 2026-12-11 ~02:09 CST, seat 2 LOW-1): a werkzeug
    Response subclass overriding the status_code property to return 302
    (or 302.9) while its real status was 500 (or 200) passed the old
    property-only guard and reached the client with its real status and
    provider body. The fix never returns the provider object: it requires
    an exact-int status_code cross-checked against the status string and
    a Location header, and emits a fresh redirect.
    """

    def __init__(self, spoof_value, real_status):
        self._spoof_value = spoof_value
        self._real_status = real_status

    def authorize_redirect(self, redirect_uri):
        from werkzeug.wrappers import Response

        spoof_value = self._spoof_value

        class _Spoofed(Response):
            @property
            def status_code(self):
                return spoof_value

            @status_code.setter
            def status_code(self, value):
                pass

        return _Spoofed("provider-body-marker", status=self._real_status)


@pytest.fixture()
def spoof_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    def _install(spoof_value, real_status):
        stub = _StubOAuth(_SpoofProvider(spoof_value, real_status))
        monkeypatch.setattr(mvp, "oauth", stub)
        monkeypatch.setattr(auth_mod, "oauth", stub)
        return stub

    return _install


class _NonRedirect3xxProvider:
    """Provider returning a Response with a non-redirect 3xx status + Location.

    Regression (re-check 2026-12-11 ~04:09 CST, seat 1 LOW-1): the range
    check 300 <= code < 400 passed 300/304/305 through as fresh redirects.
    Browsers do not follow a Location on 304/305 (304 is a cache response),
    so the user dead-ends. Only 301/302/303/307/308 are real redirects.
    """

    def __init__(self, status):
        self._status = status

    def authorize_redirect(self, redirect_uri):
        from werkzeug.wrappers import Response

        return Response(
            "provider-body-marker",
            status=self._status,
            headers={"Location": "https://provider.example/authorize"},
        )


@pytest.fixture()
def nonredirect3xx_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    def _install(status):
        stub = _StubOAuth(_NonRedirect3xxProvider(status))
        monkeypatch.setattr(mvp, "oauth", stub)
        monkeypatch.setattr(auth_mod, "oauth", stub)
        return stub

    return _install


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize("status", [300, 304, 305])
def test_oauth_start_non_redirect_3xx_redirects_not_passed_through(
    mvp_client, nonredirect3xx_oauth, path, status
):
    nonredirect3xx_oauth(status)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, status, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


class _WhitespaceLocationProvider:
    """Provider returning a 302 Response whose Location is whitespace only.

    Regression (re-check 2026-12-11 ~06:09 CST, seat 2 LOW-1): a
    whitespace-only Location is truthy, passed the emptiness check, and
    Werkzeug stripped it to an empty Location header — a self-redirect
    that strands the user instead of reaching oauth_failed.
    """

    def __init__(self, location):
        self._location = location

    def authorize_redirect(self, redirect_uri):
        from werkzeug.wrappers import Response

        return Response(
            "provider-body-marker",
            status=302,
            headers={"Location": self._location},
        )


@pytest.fixture()
def whitespace_location_oauth(monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.auth as auth_mod

    def _install(location):
        stub = _StubOAuth(_WhitespaceLocationProvider(location))
        monkeypatch.setattr(mvp, "oauth", stub)
        monkeypatch.setattr(auth_mod, "oauth", stub)
        return stub

    return _install


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize("location", ["   ", "\t", " \t "])
def test_oauth_start_whitespace_location_redirects_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, location, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    ["\x00", "\x00\x00", " \x00 ", "​", "﻿", "​﻿", "‌‍"],
)
def test_oauth_start_invisible_location_redirects_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~10:09 CST, seat 3 LOW-1): str.strip()
    # does not remove NUL / zero-width / BOM, so an invisible-only Location
    # slipped the emptiness check; NUL-only emitted an empty Location header
    # (self-redirect) and ZWSP/BOM-only passed through as garbage.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    ["‎", "‏", "؜", "­", "͏", "️", "‎​"],
)
def test_oauth_start_format_char_location_redirects_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~10:17 CST, seat 4 LOW-2): the
    # enumerated invisible set missed other format/combining-only
    # characters (LRM/RLM/ALM, soft hyphen, CGJ, variation selector);
    # an all-invisible Location built from them passed through as garbage.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    ["\u115f", "\u1160", "\u3164", "\uffa0", "\u2800", "\u115f\u1160\u3164", "\u2800\u2800"],
)
def test_oauth_start_blank_filler_location_redirects_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~11:09 CST, seats 1+2 LOW-1): named
    # blank fillers are category Lo/So, so the generic category check
    # missed them; an all-filler Location passed through as percent-encoded
    # garbage and stranded the user on a blank relative path.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize("location", ["?", "#", "//"])
def test_oauth_start_punctuation_only_location_redirects_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~11:09 CST, seat 2 LOW-2): "?", "#"
    # and "//" contain visible punctuation but Werkzeug normalizes them
    # to an EMPTY emitted Location header — a self-redirect. The guard
    # must validate the emitted Location, not only the input string.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    ["\u0378", "\uffff", "\ufffc", "\u093e", "\u0903", "\ue000", "\uf8ff", "\U0001d159"],
)
def test_oauth_start_unassigned_privateuse_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~12:09 CST, seats 1+2 LOW-1):
    # invisible-only Locations built from unassigned (Cn), private-use
    # (Co), spacing-mark (Mc) or So blank codepoints slipped the
    # category-based _no_visible test and were emitted as percent-encoded
    # garbage relative paths.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    ["​https://provider.example/authorize"],
)
def test_oauth_start_leading_invisible_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~12:09 CST, seat 1 LOW-2): a leading
    # invisible character makes Werkzeug percent-encode it and turn an
    # absolute provider URL into a same-origin relative path.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        ".", "..", "./", "../", ":", "%", "\\", "-", "_", "~", "!",
        ";", "=", "&", "'", "(", ")", "*", "+", ",", "$", "@", "////",
        "javascript:alert(1)", "data:text/html,hi", "vbscript:x",
        "file:///etc/passwd", "ftp://evil.example/x",
        "//evil.example/phish",
        "https://provider.example@evil.example/authorize",
        "http:evil.example",
    ],
)
def test_oauth_start_destinationless_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~12:09 CST, seats 1+2 LOW-2/LOW-3):
    # punctuation/dot-segment-only paths satisfied the old destination
    # test, and non-http(s) schemes, scheme-relative targets and
    # userinfo host spoofs passed verbatim. None is a provider
    # destination; all must land on oauth_failed.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "////evil.example/phish",
        "////evil.example",
        "/////evil.example/phish",
        "//////evil.example/phish",
        "////user@evil.example/phish",
        "////evil.example:443/phish",
        "\\\\evil.example/phish",
        "\\/evil.example/phish",
        "/\\evil.example/phish",
    ],
)
def test_oauth_start_slash_run_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:09 CST, seat B HIGH / seat A
    # LOW-1): a leading slash/backslash run is scheme-relative in
    # disguise — urlsplit leaves it in the path, Werkzeug's iri_to_uri
    # collapses the run at send time, and the wire Location becomes
    # "//evil.example/..." (cross-origin open redirect).
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example:badport/phish",
        "https://evil.example:99999999/phish",
    ],
)
def test_oauth_start_invalid_port_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:09 CST, seat B LOW): an
    # invalid port passed the guard, then Werkzeug raised ValueError
    # at WSGI send time — a 500/aborted response instead of the
    # fail-closed oauth_failed redirect.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://./phish",
        "https://../phish",
        "https://provider..example/x",
        "https://.provider.example/x",
        "https://:443/phish",
        "https://" + "a" * 64 + ".example/x",
        "https://evil.example%2f/x",
        "https://evil.example%5c/x",
        "https://evil.example%00/x",
        "https://accounts.google.com%40evil.example/x",
    ],
)
def test_oauth_start_invalid_host_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:16 CST, seats C+D LOW):
    # empty hosts, empty/over-long IDNA labels and percent-encoded
    # netlocs passed the guard — the first two crash Werkzeug's
    # iri_to_uri with UnicodeError at WSGI send time (a 500 instead of
    # the fail-closed redirect), the last is not a valid WHATWG host.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://exa mple.example/x",
        "https://exam\x01ple.example/x",
        "https://exam\x7fple.example/x",
        "https://evil^.example/x",
        "https://evil|.example/x",
        "https://exam<ple.example/x",
        "https://exam>ple.example/x",
        "https://999.999.999.999/x",
        "https://1.2.3.4.5/x",
        "https://0x100000000/x",
        "https://4294967296/x",
        "https://example.0x123/x",
        "https://example.123/x",
        "https://exam\\ple.example/x",
    ],
)
def test_oauth_start_whatwg_invalid_host_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:21 CST, seat E LOW-1/LOW-2):
    # hosts with WHATWG-forbidden domain code points, all-numeric
    # dotted hosts that fail WHATWG IPv4 parsing, and a backslash in
    # the netloc (parser differential — the browser lands on a
    # different host than the one validated) all passed verbatim and
    # stranded the browser on an invalid or different URL.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://example.0x/x",
        "https://example.0X/x",
        "https://example.08/x",
        "https://example.09/x",
        "https://1.2.3.08/x",
        "https://08/x",
        "https://exa\u3000mple.example/x",
        "https://exa\uff3bmple.example/x",
        "https://exa\uff05mple.example/x",
        "https://exa\u00a0mple.example/x",
    ],
)
def test_oauth_start_numeric_evasion_and_nameprep_host_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:24 CST, seat F LOW-2/LOW-3):
    # WHATWG "ends in a number" shapes whose pieces fail IPv4 number
    # parsing (bare 0x, leading-zero pieces with 8/9) slipped the old
    # _ipv4_piece test and stranded the browser; and nameprep mapping
    # at send time inserts WHATWG-forbidden ASCII (space, "[", "%")
    # into the wire host from innocuous-looking Unicode codepoints,
    # so the checks must run on the IDNA-encoded wire hostname.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://0x1_0.1.2.3/x",
        "https://0x+1.1.2.3/x",
        "https://0x-1.1.2.3/x",
    ],
)
def test_oauth_start_hex_piece_int_leniency_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:27 CST, seat G LOW-1):
    # Python int(..., 16) accepts a leading +/- and PEP 515
    # underscores, so hex IPv4 pieces like "0x1_0" validated while
    # WHATWG rejects the host outright — stranding the browser.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://0x7f_1/x",
        "https://0x_1/x",
        "https://0xg1/x",
        "https://0x7f.0x1_0/x",
    ],
)
def test_oauth_start_single_label_hex_evasion_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~19:12 CST, seat 1 LOW-1): a
    # single-label host like "0x7f_1" escaped IPv4 routing because
    # _looks_numeric required the post-0x rest to be pure hex digits,
    # so the label was treated as an ordinary domain and passed
    # verbatim — while the identical token in a multi-piece host was
    # rejected. Any 0x-prefixed final label must route into IPv4
    # validation, which rejects non-hex rests fail-closed.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://[::1]/authorize",
        "https://[2001:db8::1]:443/authorize",
    ],
)
def test_oauth_start_ipv6_literal_location_still_passes(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~15:24 CST, seat F LOW-1): the
    # WHATWG-forbidden check ran over the bare hostname, whose IPv6
    # form legitimately contains ":" — every IPv6-literal provider
    # redirect was wrongly rejected. IPv6 literals are genuine.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].startswith(location), r.headers["Location"]


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://[v1.fe80]/x",
        "https://[vF.abc]:443/x",
        "https://[v7.a-b_c]/x",
        "https://[v1.fe80::]/authorize",
    ],
)
def test_oauth_start_ipvfuture_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~17:09 CST, seats 1+2 LOW-1):
    # RFC 3986 IPvFuture literals ("[v1.fe80]") are not WHATWG hosts.
    # urlsplit strips the brackets into a colon-free hostname, so the
    # host was validated as an ordinary domain and Werkzeug emitted it
    # WITHOUT brackets — a different host than the one validated, and
    # one browsers reject outright. Bracketed netlocs must parse as
    # real IPv6 literals or fail closed.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "location",
    [
        "https://" + ".".join(["a" * 63] * 4 + ["example"]) + "/x",
    ],
)
def test_oauth_start_overlong_host_location_not_passed_through(
    mvp_client, whitespace_location_oauth, path, location
):
    # Regression (re-check 2026-12-11 ~17:09 CST, seat 2 LOW-2): the
    # idna codec enforces the 63-char per-label limit but not the
    # 253-char total domain length WHATWG/DNS enforce, so a 263-char
    # host passed verbatim and stranded the browser on an
    # unresolvable name. Total wire-host length must be checked.
    whitespace_location_oauth(location)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, repr(location), r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data


@pytest.mark.parametrize("path", ["/auth/google", "/auth/github"])
@pytest.mark.parametrize(
    "spoof_value,real_status",
    [(302, 500), (302.9, 200)],
)
def test_oauth_start_spoofed_status_code_not_passed_through(
    mvp_client, spoof_oauth, path, spoof_value, real_status
):
    spoof_oauth(spoof_value, real_status)
    r = mvp_client.get(path, follow_redirects=False)
    assert r.status_code == 302, (path, spoof_value, real_status, r.status_code)
    assert r.headers["Location"].endswith("/signup?error=oauth_failed"), r.headers["Location"]
    assert b"provider-body-marker" not in r.data
