"""AntiVenom extension licensing: signed keys, seat bindings, pages.

Covers the server side built for the AntiVenom browser extension's paid
tiers (sincor2.antivenom_licenses + blueprints/antivenom.py + the three
catalog records in store_catalog.py):

  * key issue + verify round trip, exact payload shape
  * tampered / expired keys fail verification
  * seat binding enforces the seat count; rebind releases the old seat
  * email recovery reissue keeps the licenseId and the seat count
  * the PayPal completion issue function maps catalog items to tiers
  * /antivenom, /antivenom/privacy, /antivenom/activate routes
  * the catalog carries the three extension products under distinct
    names and leaves the ANTIVENOM Sentinel / Warden / Apex
    subscription options (a separate product, inside the P53 record)
    untouched

No live PayPal calls: issue is exercised through the module function
and the admin-gated route only.
"""
from __future__ import annotations

import base64
import json
import time

import pytest

from sincor2 import antivenom_licenses as licenses
from sincor2 import storefront


@pytest.fixture
def license_env(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "ANTIVENOM_LICENSE_SIGNING_KEY_PEM", licenses.generate_signing_key_pem()
    )
    monkeypatch.setenv("ANTIVENOM_LICENSES_DB", str(tmp_path / "licenses.db"))
    monkeypatch.delenv("ANTIVENOM_LICENSE_VERIFY_KEY_PEM", raising=False)
    return licenses.LicenseStore()


FP_A = "a" * 64
FP_B = "b" * 64
FP_C = "c" * 64


# ---------------- key issue + verify ----------------


def test_issue_and_verify_round_trip(license_env):
    key = licenses.issue_license(
        licenses.TIER_SOLO_PRO, 1, store=license_env, price_variant="launch-a"
    )
    payload = licenses.verify_license_key(key)
    assert set(payload) == {
        "licenseId",
        "tier",
        "seats",
        "fingerprintHash",
        "issuedAt",
        "expiresAt",
        "priceVariant",
    }
    assert payload["tier"] == "SOLO_PRO"
    assert payload["seats"] == 1
    assert payload["fingerprintHash"] is None  # unbound at issue
    assert payload["priceVariant"] == "launch-a"
    assert payload["expiresAt"] > payload["issuedAt"]


def test_tampered_payload_fails_verify(license_env):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    segment, signature = key.split(".")
    payload = json.loads(
        base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    )
    payload["seats"] = 99  # buyer tries to mint seats
    forged_segment = (
        base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    )
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key(f"{forged_segment}.{signature}")


def test_tampered_signature_and_garbage_fail_verify(license_env):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    segment, signature = key.split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key(f"{segment}.{flipped}")
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key("not-a-key")
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key("")


def test_expired_key_fails_verify(license_env):
    now = int(time.time() * 1000)
    key = licenses.issue_license(
        licenses.TIER_SOLO_PRO,
        1,
        store=license_env,
        duration_ms=1000,
        now_ms=now,
    )
    assert licenses.verify_license_key(key, now_ms=now + 500)["tier"] == "SOLO_PRO"
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key(key, now_ms=now + 2000)


def test_team_minimum_seats_enforced(license_env):
    with pytest.raises(licenses.LicenseError):
        licenses.issue_license(licenses.TIER_TEAM_PRO, 2, store=license_env)
    key = licenses.issue_license(licenses.TIER_TEAM_PRO, 3, store=license_env)
    assert licenses.verify_license_key(key)["seats"] == 3


# ---------------- seat binding / rebind / recovery ----------------


def test_seat_binding_enforces_seat_count(license_env):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    bound = licenses.bind_seat(key, FP_A, store=license_env)
    payload = licenses.verify_license_key(bound)
    assert payload["fingerprintHash"] == FP_A
    # Same fingerprint again is idempotent, not a second seat.
    licenses.bind_seat(key, FP_A, store=license_env)
    with pytest.raises(licenses.LicenseError):
        licenses.bind_seat(key, FP_B, store=license_env)


def test_multi_seat_binding_up_to_count(license_env):
    key = licenses.issue_license(licenses.TIER_TEAM_PRO, 3, store=license_env)
    for fp in (FP_A, FP_B, FP_C):
        licenses.bind_seat(key, fp, store=license_env)
    with pytest.raises(licenses.LicenseError):
        licenses.bind_seat(key, "d" * 64, store=license_env)


def test_rebind_releases_old_binding(license_env):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    bound_a = licenses.bind_seat(key, FP_A, store=license_env)
    bound_b = licenses.rebind_seat(bound_a, FP_B, store=license_env)
    assert licenses.verify_license_key(bound_b)["fingerprintHash"] == FP_B
    record = license_env.get_license(licenses.verify_license_key(key)["licenseId"])
    assert license_env.active_fingerprints(record["license_id"]) == [FP_B]
    # The released fingerprint no longer holds the seat: binding it
    # again must compete for the (full) seat count and fail.
    with pytest.raises(licenses.LicenseError):
        licenses.bind_seat(key, FP_A, store=license_env)


# ---------------- W-265: store-backed binding enforcement ----------------


def test_rebound_old_key_fails_store_backed_verify(license_env):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    bound_a = licenses.bind_seat(key, FP_A, store=license_env)
    bound_b = licenses.rebind_seat(bound_a, FP_B, store=license_env)
    # The superseded key is still well-formed, correctly signed, and
    # unexpired, but its binding was released by the rebind: against
    # the store it must fail verification.
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key(bound_a, store=license_env)
    # The current key verifies against the store.
    payload = licenses.verify_license_key(bound_b, store=license_env)
    assert payload["fingerprintHash"] == FP_B


def test_superseded_key_cannot_bind_or_rebind_via_server(license_env):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    bound_a = licenses.bind_seat(key, FP_A, store=license_env)
    licenses.rebind_seat(bound_a, FP_B, store=license_env)
    # Every server-side path verifies against the store first, so the
    # superseded key cannot claim a seat or rebind itself back in.
    with pytest.raises(licenses.LicenseError):
        licenses.bind_seat(bound_a, FP_C, store=license_env)
    with pytest.raises(licenses.LicenseError):
        licenses.rebind_seat(bound_a, FP_C, store=license_env)


def test_never_rebound_keys_pass_store_backed_verify(license_env):
    # Unbound original: on record, no fingerprint to revoke.
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    assert licenses.verify_license_key(key, store=license_env)["fingerprintHash"] is None
    # Bound once and never rebound: its binding is still active.
    bound = licenses.bind_seat(key, FP_A, store=license_env)
    payload = licenses.verify_license_key(bound, store=license_env)
    assert payload["fingerprintHash"] == FP_A
    # A key issued already bound (Enterprise/renewal path) likewise.
    direct = licenses.issue_license(
        licenses.TIER_SOLO_PRO, 1, fingerprint_hash=FP_B, store=license_env
    )
    assert (
        licenses.verify_license_key(direct, store=license_env)["fingerprintHash"]
        == FP_B
    )


def test_store_backed_verify_fails_closed_for_unknown_license(
    license_env, tmp_path
):
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    other_store = licenses.LicenseStore(tmp_path / "other.db")
    # A store that never recorded the license cannot vouch for its
    # binding state, so store-backed verification fails closed.
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key(key, store=other_store)


def test_offline_verify_without_store_cannot_see_rebind(license_env):
    # Documented residual limit (W-265): the extension verifies
    # offline against the fixed key format, with no store to consult,
    # so a superseded key still passes purely offline verification
    # until it expires. Store-backed verification (above) is the
    # enforcement point this architecture supports.
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    bound_a = licenses.bind_seat(key, FP_A, store=license_env)
    licenses.rebind_seat(bound_a, FP_B, store=license_env)
    assert licenses.verify_license_key(bound_a)["fingerprintHash"] == FP_A


# ---------------- W-267: rebind may only release its own seat ----------------


def test_rebind_cannot_release_another_seat(license_env):
    # Hunt 104 arm C: Alice's bound key must not evict Bob's seat by
    # naming his fingerprint as old_fingerprint_hash.
    key = licenses.issue_license(licenses.TIER_TEAM_PRO, 3, store=license_env)
    license_id = licenses.verify_license_key(key)["licenseId"]
    bound_alice = licenses.bind_seat(key, FP_A, store=license_env)
    licenses.bind_seat(key, FP_B, store=license_env)
    with pytest.raises(licenses.LicenseError):
        licenses.rebind_seat(
            bound_alice, FP_C, old_fingerprint_hash=FP_B, store=license_env
        )
    # Bob's seat is untouched and Eve/Carol was not bound by the attempt.
    assert sorted(license_env.active_fingerprints(license_id)) == [FP_A, FP_B]


def test_rebind_with_unbound_key_cannot_release_a_seat(license_env):
    # The unbound original carries no fingerprint of its own, so it
    # cannot name a seat to release either (W-267).
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    license_id = licenses.verify_license_key(key)["licenseId"]
    licenses.bind_seat(key, FP_A, store=license_env)
    with pytest.raises(licenses.LicenseError):
        licenses.rebind_seat(
            key, FP_B, old_fingerprint_hash=FP_A, store=license_env
        )
    assert license_env.active_fingerprints(license_id) == [FP_A]


def test_rebind_naming_its_own_fingerprint_still_works(license_env):
    # Explicitly naming the presented key's OWN fingerprint is the
    # legitimate move-my-seat flow and keeps working.
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    license_id = licenses.verify_license_key(key)["licenseId"]
    bound_a = licenses.bind_seat(key, FP_A, store=license_env)
    bound_b = licenses.rebind_seat(
        bound_a, FP_B, old_fingerprint_hash=FP_A, store=license_env
    )
    assert licenses.verify_license_key(bound_b)["fingerprintHash"] == FP_B
    assert license_env.active_fingerprints(license_id) == [FP_B]


# ---------------- W-266: unbound key is a bind voucher only ----------------


def test_unbound_key_fails_bound_only_verification(license_env):
    # An unbound key is a voucher for the bind_seat exchange, not an
    # activatable entitlement: a caller checking entitlement with
    # require_bound=True must reject it, while the bound key returned
    # by the exchange passes (W-266).
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    with pytest.raises(licenses.LicenseError):
        licenses.verify_license_key(key, store=license_env, require_bound=True)
    bound = licenses.bind_seat(key, FP_A, store=license_env)
    payload = licenses.verify_license_key(
        bound, store=license_env, require_bound=True
    )
    assert payload["fingerprintHash"] == FP_A


def test_recovery_reissue_by_email(license_env):
    key = licenses.issue_license(
        licenses.TIER_TEAM_PRO,
        3,
        store=license_env,
        buyer_email="buyer@example.com",
    )
    original = licenses.verify_license_key(key)
    licenses.bind_seat(key, FP_A, store=license_env)
    reissued = licenses.recovery_reissue("buyer@example.com", store=license_env)
    payload = licenses.verify_license_key(reissued)
    assert payload["licenseId"] == original["licenseId"]
    assert payload["tier"] == "TEAM_PRO"
    assert payload["seats"] == 3
    assert payload["expiresAt"] == original["expiresAt"]
    # Bindings survive recovery: the reissued key does not mint seats.
    assert license_env.active_fingerprints(original["licenseId"]) == [FP_A]
    with pytest.raises(licenses.LicenseError):
        licenses.recovery_reissue("nobody@example.com", store=license_env)


def test_enterprise_manual_issue(license_env):
    key = licenses.issue_enterprise_license(100, store=license_env)
    payload = licenses.verify_license_key(key)
    assert payload["tier"] == "ENTERPRISE_DOMAIN"
    assert payload["seats"] == 100


# ---------------- PayPal completion issue function ----------------


def test_issue_for_completed_order_maps_catalog(license_env):
    solo = storefront.get_product("antivenom-extension-solo-pro")
    key = licenses.issue_license_for_completed_order(
        solo, quantity=1, billing_period="annual", store=license_env
    )
    payload = licenses.verify_license_key(key)
    assert payload["tier"] == "SOLO_PRO"
    assert payload["seats"] == 1
    assert payload["priceVariant"] is None
    span_days = (payload["expiresAt"] - payload["issuedAt"]) / 86400000
    assert 364 < span_days < 366

    team = storefront.get_product("antivenom-extension-team-pro")
    key = licenses.issue_license_for_completed_order(
        team,
        quantity=5,
        billing_period="monthly",
        price_variant="team-19-c",
        store=license_env,
    )
    payload = licenses.verify_license_key(key)
    assert payload["tier"] == "TEAM_PRO"
    assert payload["seats"] == 5
    assert payload["priceVariant"] == "team-19-c"
    span_days = (payload["expiresAt"] - payload["issuedAt"]) / 86400000
    assert 29 < span_days < 31

    # A non-extension catalog product issues nothing.
    parahelion = storefront.get_product("parahelion")
    assert (
        licenses.issue_license_for_completed_order(parahelion, store=license_env)
        is None
    )


# ---------------- catalog ----------------

NEW_NAMES = (
    "AntiVenom Extension Solo Pro",
    "AntiVenom Extension Team Pro",
    "AntiVenom Extension Enterprise",
)


def test_catalog_carries_extension_products_without_shadowing():
    by_name = {p["name"]: p for p in storefront.ALL_PRODUCTS}
    for name in NEW_NAMES:
        assert name in by_name, name
    solo = by_name["AntiVenom Extension Solo Pro"]
    team = by_name["AntiVenom Extension Team Pro"]
    enterprise = by_name["AntiVenom Extension Enterprise"]
    assert solo["price_usd"] == 60
    assert team["price_usd"] == 96
    assert team["min_seats"] == 3
    assert enterprise["price_usd"] == 499
    assert "999" in enterprise["blurb"] and "2,499" in enterprise["blurb"]
    # Distinct from, and not shadowing, the ANTIVENOM subscription
    # product: the P53 VENOM record still carries its Sentinel /
    # Warden / Apex subscribe options, unchanged.
    venom = storefront.get_product("venom-security-review")
    option_labels = [o["label"] for o in venom["checkout"]]
    assert any("Sentinel" in label for label in option_labels)
    assert any("Warden" in label for label in option_labels)
    assert any("Apex" in label for label in option_labels)
    for name in NEW_NAMES:
        assert "Sentinel" not in name and "Warden" not in name and "Apex" not in name


# ---------------- routes ----------------


@pytest.fixture
def client(license_env, monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    from sincor2.mvp_app import app

    app.config["TESTING"] = True
    return app.test_client()


def test_product_and_privacy_pages(client):
    page = client.get("/antivenom")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "Stop secrets and hidden instructions before they reach the AI" in body
    for name in NEW_NAMES:
        assert name in body
    assert "Sentinel, Warden, and Apex are a separate monitoring service" in body
    # The Chrome Web Store URL is not issued yet: no placeholder token
    # leaks into the rendered page.
    assert "[CWS_URL]" not in body

    privacy = client.get("/antivenom/privacy")
    assert privacy.status_code == 200
    pbody = privacy.get_data(as_text=True)
    assert "does not collect, transmit, sell, or share any personal data" in pbody
    assert "fingerprint hash" in pbody


def test_activate_route_binds_and_returns_bound_key(client, license_env):
    assert client.get("/antivenom/activate").status_code == 200
    key = licenses.issue_license(licenses.TIER_SOLO_PRO, 1, store=license_env)
    response = client.post(
        "/antivenom/activate",
        data={"license_key": key, "fingerprint_code": FP_A},
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    # The bound key is rendered in the result textarea; it verifies and
    # carries the fingerprint hash inside its signed payload.
    import re

    match = re.search(r"<textarea readonly[^>]*>([^<]+)</textarea>", body)
    assert match, body[:400]
    payload = licenses.verify_license_key(match.group(1).strip())
    assert payload["fingerprintHash"] == FP_A
    # A second, different device is refused on the now-full seat.
    refused = client.post(
        "/antivenom/activate",
        data={"license_key": key, "fingerprint_code": FP_B},
    )
    assert refused.status_code == 400
