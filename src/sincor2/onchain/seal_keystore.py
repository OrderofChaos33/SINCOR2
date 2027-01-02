"""SEAL signing keystore: encrypted keys at rest, narrow signing only.

How SEAL signing keys are held and used, as of the 2027-01-01 gap fix:

* Keys live in ONE encrypted keystore file OUTSIDE the repository
  (default ``~/.sincor/seal-keystore.json``, override with
  ``SEAL_KEYSTORE_PATH``).  Each key is stored as a standard Web3
  Secret Storage (keystore v3) object — scrypt-encrypted with the
  keystore passphrase — so the file on disk contains no usable key
  material, and standard Ethereum tooling can read it.
* The passphrase comes from the ``SEAL_KEYSTORE_PASSPHRASE``
  environment variable (or an interactive prompt in the CLI).  It is
  never written to disk, never logged, and never accepted on a
  command line.
* The file is created with mode 0600 and this module REFUSES to load
  a keystore whose permissions grant group/other access.  Its parent
  directory is created 0700.
* The signing interface is narrow by construction: callers ask the
  keystore to sign a typed-data envelope or a digest for a named
  label, and receive a signature.  Decryption happens inside this
  module, per call; no method returns key material, and no other
  module in the tree is given a raw key by this one.
* Rotation is a procedure, not a flag: generate the successor key,
  run dual-approval during the overlap, revoke the predecessor's
  outstanding records in the seal registry, then delete the old
  entry.  See docs/ops/SEAL_KEYSTORE_RUNBOOK.md.

What this module does NOT do: it does not hold Court's owner wallet
(that key never leaves Court's own custody — the production cutover
in the runbook is his tap), it does not broadcast anything, and it
does not decide who is an approver.  It signs what it is asked to
sign for labels it holds; authorization policy lives in
``fee_authorization``.

Usage:
    python -m sincor2.onchain.seal_keystore init
    python -m sincor2.onchain.seal_keystore add-generated seal-signer-1
    python -m sincor2.onchain.seal_keystore list
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import stat
import sys
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("sincor.seal.keystore")

#: Environment variable naming the keystore file.
ENV_KEYSTORE_PATH = "SEAL_KEYSTORE_PATH"

#: Environment variable carrying the keystore passphrase.
ENV_KEYSTORE_PASSPHRASE = "SEAL_KEYSTORE_PASSPHRASE"

#: Default keystore location — the operator's home, never the repo.
DEFAULT_KEYSTORE_PATH = "~/.sincor/seal-keystore.json"

_KEYSTORE_VERSION = 1


class SealKeystoreError(RuntimeError):
    """Any keystore failure.  Messages never contain key material."""


def default_keystore_path() -> str:
    """The keystore path in force: SEAL_KEYSTORE_PATH, else the
    default under the operator's home directory."""
    raw = os.environ.get(ENV_KEYSTORE_PATH, "").strip()
    return os.path.expanduser(raw or DEFAULT_KEYSTORE_PATH)


class SealKeystore:
    """An encrypted-at-rest store of named SEAL signing keys."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))

    # --- file handling ------------------------------------------------------

    @classmethod
    def create(cls, path: str, passphrase: str) -> "SealKeystore":
        """Create a new, empty keystore.  Refuses to overwrite, and
        refuses a relative path (a keystore must never land inside a
        working tree by accident)."""
        if not os.path.isabs(os.path.expanduser(path)):
            raise SealKeystoreError(
                "keystore path must be absolute (it must live outside "
                "any repository working tree)")
        ks = cls(path)
        if os.path.exists(ks.path):
            raise SealKeystoreError(
                f"keystore already exists at {ks.path}")
        ks._ensure_parent_dir()
        ks._write({"version": _KEYSTORE_VERSION,
                   "created_at": int(time.time()), "keys": {}},
                  exclusive=True)
        # Prove the passphrase round-trips the file format now, not at
        # first signing: an empty store has nothing to decrypt, so the
        # check is structural (load + permission audit).
        ks._load()
        return ks

    @classmethod
    def open(cls, path: str) -> "SealKeystore":
        ks = cls(path)
        ks._load()
        return ks

    def _ensure_parent_dir(self) -> None:
        directory = os.path.dirname(self.path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)
            os.chmod(directory, 0o700)

    def _check_permissions(self) -> None:
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        if mode & 0o077:
            raise SealKeystoreError(
                f"keystore {self.path} has permissions {oct(mode)}: "
                f"group/other access to signing keys is refused "
                f"(chmod 600 the file)")

    def _load(self) -> Dict[str, Any]:
        if not os.path.exists(self.path):
            raise SealKeystoreError(
                f"no keystore at {self.path} (create one with "
                f"seal_keystore init)")
        self._check_permissions()
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise SealKeystoreError(
                f"keystore {self.path} is unreadable: {exc}")
        if not isinstance(data, dict) \
                or data.get("version") != _KEYSTORE_VERSION \
                or not isinstance(data.get("keys"), dict):
            raise SealKeystoreError(
                f"keystore {self.path} has unexpected shape")
        return data

    def _write(self, data: Dict[str, Any], *, exclusive: bool = False
               ) -> None:
        self._ensure_parent_dir()
        if exclusive:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            return
        tmp = f"{self.path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)
        dir_fd = os.open(os.path.dirname(self.path), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    # --- key management -----------------------------------------------------

    def labels(self) -> Dict[str, str]:
        """label -> address for every key held.  Addresses are public;
        this is the only inventory the module exposes."""
        data = self._load()
        return {label: str(entry.get("address"))
                for label, entry in sorted(data["keys"].items())}

    def address(self, label: str) -> str:
        labels = self.labels()
        if label not in labels:
            raise SealKeystoreError(f"no key labeled {label!r}")
        return labels[label]

    def add_generated(self, label: str, passphrase: str) -> str:
        """Generate a fresh key inside the keystore and return its
        address.  The key is born encrypted: it is generated, encrypted
        with the passphrase, and stored — it never transits caller
        memory as a return value or a log line."""
        from eth_account import Account

        account = Account.create()
        return self._add_account(label, account, passphrase,
                                 kind="generated")

    def add_private_key(self, label: str, private_key_hex: str,
                        passphrase: str) -> str:
        """Import an existing key (migration tooling and tests only —
        prefer add_generated, which never exposes the key outside the
        target machine).  Returns the address."""
        from eth_account import Account

        try:
            account = Account.from_key(private_key_hex)
        except Exception as exc:
            raise SealKeystoreError(f"invalid private key: {exc}")
        return self._add_account(label, account, passphrase,
                                 kind="imported")

    def _add_account(self, label: str, account: Any, passphrase: str,
                     *, kind: str) -> str:
        if not passphrase:
            raise SealKeystoreError("a non-empty passphrase is required")
        data = self._load()
        if label in data["keys"]:
            raise SealKeystoreError(f"label {label!r} already exists")
        encrypted = account.encrypt(passphrase)
        data["keys"][label] = {
            "address": account.address,
            "crypto": encrypted,
            "created_at": int(time.time()),
            "kind": kind,
        }
        self._write(data)
        logger.info("seal keystore: added %s key %s at %s",
                    kind, label, account.address)
        return account.address

    def remove(self, label: str) -> None:
        """Delete a key entry (the rotation end-state).  Irreversible:
        anything only this key could sign becomes unsignable."""
        data = self._load()
        if label not in data["keys"]:
            raise SealKeystoreError(f"no key labeled {label!r}")
        del data["keys"][label]
        self._write(data)
        logger.info("seal keystore: removed key %s", label)

    # --- the narrow signing interface ---------------------------------------

    def _decrypt(self, label: str, passphrase: str) -> Any:
        """Decrypt one key for immediate in-module use.  The account
        object never leaves this module's signing methods."""
        from eth_account import Account

        data = self._load()
        entry = data["keys"].get(label)
        if entry is None:
            raise SealKeystoreError(f"no key labeled {label!r}")
        try:
            # eth_account's decrypt returns the raw private key bytes;
            # it is wrapped into an account here and never returned.
            return Account.from_key(Account.decrypt(
                entry["crypto"], passphrase))
        except Exception:
            raise SealKeystoreError(
                f"cannot decrypt key {label!r}: wrong passphrase or "
                f"corrupt keystore entry")

    def sign_typed_data(self, label: str, passphrase: str,
                        envelope: Dict[str, Any]) -> str:
        """Sign an EIP-712 typed-data envelope with the named key.
        Returns the 0x-prefixed signature; key material stays inside
        this call."""
        from eth_account.messages import encode_typed_data

        account = self._decrypt(label, passphrase)
        signed = account.sign_message(
            encode_typed_data(full_message=envelope))
        return "0x" + signed.signature.hex()

    def sign_digest(self, label: str, passphrase: str,
                    digest: bytes) -> str:
        """Sign a raw 32-byte digest with the named key (ECDSA over the
        digest itself — the EIP-712 signing digest, never a bare
        message hash a caller invented).  Returns the signature."""
        from eth_keys import keys

        if len(digest) != 32:
            raise SealKeystoreError(
                f"digest must be 32 bytes, got {len(digest)}")
        account = self._decrypt(label, passphrase)
        signature = keys.PrivateKey(account.key).sign_msg_hash(digest)
        return "0x" + signature.to_bytes().hex()

    def sign_record(self, label: str, passphrase: str, record: Any,
                    *, chain_id: Optional[int] = None,
                    verifying_contract: Optional[str] = None) -> str:
        """Sign a SEAL AuthorizationRecord (EIP-712) with the named
        key — the production signing entry point for records the
        server itself must sign."""
        envelope = record.eip712_typed_data(
            int(chain_id) if chain_id is not None
            else int(record.chain_ids[0]),
            verifying_contract)
        return self.sign_typed_data(label, passphrase, envelope)


# --- CLI ----------------------------------------------------------------------

def _passphrase() -> str:
    pw = os.environ.get(ENV_KEYSTORE_PASSPHRASE, "")
    if pw:
        return pw
    if sys.stdin.isatty():
        return getpass.getpass("Keystore passphrase: ")
    raise SealKeystoreError(
        f"set {ENV_KEYSTORE_PASSPHRASE} (the passphrase is never "
        f"accepted on a command line)")


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="seal_keystore",
        description="SEAL signing keystore: encrypted keys, narrow "
                    "signing interface.  Passphrase comes from "
                    f"{ENV_KEYSTORE_PASSPHRASE}, never from argv.")
    parser.add_argument("--path", default=None,
                        help="keystore path (default: "
                             f"{ENV_KEYSTORE_PATH} or "
                             f"{DEFAULT_KEYSTORE_PATH})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create a new empty keystore")
    p_add = sub.add_parser("add-generated",
                           help="generate a key inside the keystore")
    p_add.add_argument("label")
    p_addr = sub.add_parser("address", help="print one key's address")
    p_addr.add_argument("label")
    sub.add_parser("list", help="list labels and addresses")
    args = parser.parse_args(argv)

    path = args.path or default_keystore_path()
    try:
        if args.command == "init":
            ks = SealKeystore.create(path, _passphrase())
            print(f"keystore created at {ks.path}")
        elif args.command == "add-generated":
            ks = SealKeystore.open(path)
            address = ks.add_generated(args.label, _passphrase())
            print(f"{args.label}: {address}")
        elif args.command == "address":
            print(SealKeystore.open(path).address(args.label))
        elif args.command == "list":
            for label, address in SealKeystore.open(path).labels().items():
                print(f"{label}: {address}")
    except SealKeystoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
