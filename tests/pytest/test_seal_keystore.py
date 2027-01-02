"""SEAL keystore — encrypted-at-rest signing key tests.

Covers sincor2.onchain.seal_keystore: creation outside the repo,
0600 file permissions (and refusal of a loosened file), generated
and imported TEST keys only, the narrow signing interface
(sign_record round-trips through the real EIP-712 verifier;
sign_digest recovers to the key's address), wrong-passphrase
failure, and the guarantee that imported key material never appears
in the keystore file in plaintext. No production key is touched;
every key here is created inside tmp_path for the test.
"""

import os
import stat
from pathlib import Path

import pytest
from eth_keys import keys as eth_keys

from sincor2.onchain.fee_authorization import (
    demo_record,
    verify_authorization,
)
from sincor2.onchain.seal_keystore import (
    SealKeystore,
    SealKeystoreError,
    default_keystore_path,
)

PASSPHRASE = "test-passphrase-not-a-real-one"
CHAIN = 84532
TOKEN_IN = "0x4200000000000000000000000000000000000006"
TOKEN_OUT = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
NOW = 1_800_000_000
TEST_KEY = "0x" + "11" * 32  # synthetic test key, never a real one


@pytest.fixture()
def keystore(tmp_path):
    path = str(tmp_path / "seal-keystore.json")
    return SealKeystore.create(path, PASSPHRASE), path


def test_create_and_add_generated(keystore):
    ks, _ = keystore
    address = ks.add_generated("ops", PASSPHRASE)
    assert ks.address("ops") == address
    assert ks.labels() == {"ops": address}


def test_create_refuses_relative_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SealKeystoreError, match="absolute"):
        SealKeystore.create("relative-keystore.json", PASSPHRASE)


def test_create_refuses_overwrite(keystore):
    _, path = keystore
    with pytest.raises(SealKeystoreError, match="already exists"):
        SealKeystore.create(path, PASSPHRASE)


def test_sign_record_round_trips_through_verifier(keystore):
    ks, _ = keystore
    address = ks.add_generated("ops", PASSPHRASE)
    from eth_account import Account
    from sincor2.onchain.fee_authorization import AuthorizationRecord
    placeholder = Account.from_key(TEST_KEY)
    base = demo_record(chain_id=CHAIN, token_in=TOKEN_IN,
                       token_out=TOKEN_OUT, treasury=TREASURY,
                       approvers=[placeholder], quorum=1, nonce="ks-1",
                       now=NOW)
    rec = AuthorizationRecord(
        **{**base.canonical_dict(), "approvers": [address],
           "receipt_owner": address})
    sig = ks.sign_record("ops", PASSPHRASE, rec)
    out = verify_authorization(rec, [sig], now=NOW)
    assert out is rec


def test_sign_digest_recovers_to_key_address(keystore):
    ks, _ = keystore
    address = ks.add_generated("ops", PASSPHRASE)
    digest = bytes(range(32))
    sig_hex = ks.sign_digest("ops", PASSPHRASE, digest)
    signature = eth_keys.Signature(
        signature_bytes=bytes.fromhex(sig_hex[2:]))
    recovered = signature.recover_public_key_from_msg_hash(digest)
    assert recovered.to_checksum_address() == address


def test_wrong_passphrase_rejected(keystore):
    ks, _ = keystore
    ks.add_generated("ops", PASSPHRASE)
    with pytest.raises(SealKeystoreError, match="cannot decrypt"):
        ks.sign_digest("ops", "wrong-passphrase", bytes(32))


def test_keystore_file_is_0600(keystore):
    ks, path = keystore
    ks.add_generated("ops", PASSPHRASE)
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600


def test_open_refuses_loosened_permissions(keystore):
    ks, path = keystore
    ks.add_generated("ops", PASSPHRASE)
    os.chmod(path, 0o644)
    with pytest.raises(SealKeystoreError, match="permissions"):
        SealKeystore.open(path)


def test_imported_key_never_stored_in_plaintext(keystore):
    ks, path = keystore
    ks.add_private_key("imported", TEST_KEY, PASSPHRASE)
    raw = Path(path).read_bytes()
    assert TEST_KEY.encode() not in raw
    assert TEST_KEY[2:].encode() not in raw


def test_remove_deletes_key(keystore):
    ks, _ = keystore
    ks.add_generated("ops", PASSPHRASE)
    ks.remove("ops")
    assert ks.labels() == {}
    with pytest.raises(SealKeystoreError, match="no key labeled"):
        ks.address("ops")


def test_default_keystore_path_is_outside_the_repo():
    repo_root = Path(__file__).resolve().parents[2]
    default = Path(default_keystore_path()).expanduser()
    assert repo_root not in default.parents
    assert str(default).startswith(str(Path.home()))


# --- boot-time production provisioning (ensure_keystore_from_env) ----------

from sincor2.onchain.seal_keystore import (  # noqa: E402
    PRODUCTION_KEY_LABEL,
    ensure_keystore_from_env,
)


def _provision_env(monkeypatch, tmp_path, **overrides):
    env = {
        "SEAL_KEYSTORE_INIT": "generate",
        "SEAL_KEYSTORE_PATH": str(tmp_path / "seal-keystore.json"),
        "SEAL_KEYSTORE_PASSPHRASE": PASSPHRASE,
    }
    env.update(overrides)
    for name in ("SEAL_KEYSTORE_INIT", "SEAL_KEYSTORE_PATH",
                 "SEAL_KEYSTORE_PASSPHRASE"):
        if env.get(name) is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, env[name])
    return env


def test_ensure_keystore_disabled_without_init_flag(monkeypatch, tmp_path):
    _provision_env(monkeypatch, tmp_path, SEAL_KEYSTORE_INIT=None)
    assert ensure_keystore_from_env() == "disabled"
    assert not (tmp_path / "seal-keystore.json").exists()


def test_ensure_keystore_creates_and_generates_server_key(monkeypatch, tmp_path):
    _provision_env(monkeypatch, tmp_path)
    assert ensure_keystore_from_env() == "created"
    ks = SealKeystore.open(str(tmp_path / "seal-keystore.json"))
    labels = ks.labels()
    assert PRODUCTION_KEY_LABEL in labels
    assert labels[PRODUCTION_KEY_LABEL].startswith("0x")
    mode = stat.S_IMODE(os.stat(tmp_path / "seal-keystore.json").st_mode)
    assert mode == 0o600
    # Second boot: the existing keystore is never touched.
    assert ensure_keystore_from_env() == "exists"
    assert SealKeystore.open(str(tmp_path / "seal-keystore.json")).labels() == labels


def test_ensure_keystore_refuses_without_passphrase(monkeypatch, tmp_path):
    _provision_env(monkeypatch, tmp_path, SEAL_KEYSTORE_PASSPHRASE=None)
    with pytest.raises(SealKeystoreError, match="refusing"):
        ensure_keystore_from_env()
    assert not (tmp_path / "seal-keystore.json").exists()
