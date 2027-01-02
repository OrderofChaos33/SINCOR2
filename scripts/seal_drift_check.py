#!/usr/bin/env python3
"""SEAL / money-surface drift check — canon vs live reality, read-only.

Run: PYTHONPATH=src:. ~/.venvs/sincor2/bin/python scripts/seal_drift_check.py [--base-url https://getsincor.com] [--production-ref cb59c9aa]

Prints one line per item: ``ITEM: STATUS — evidence`` with STATUS in
{NO-DRIFT, DRIFT, UNKNOWN}. Exit code 1 when any item is DRIFT.
Nothing here writes, signs, sends, or changes any state: tree items
read source files, live items issue plain GETs, and the production-ref
item reads one file out of a git object without checking anything out.
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

PRICE_FLOOR = 3500.0


def _get(url: str, timeout: int = 20):
    """(status, text) for a plain GET; status None on transport error.

    Prefers ``requests`` when importable: on the production network
    path (Cloudflare -> Railway), stdlib http.client reads are
    truncated mid-body (IncompleteRead) while urllib3 reads complete.
    The urllib fallback retries transport failures before giving up,
    and a truncated body is never treated as content.
    """
    headers = {"User-Agent": "seal-drift-check/1"}
    try:
        import requests  # type: ignore
    except Exception:
        requests = None
    if requests is not None:
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            return resp.status_code, resp.text
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
    last_exc: Exception | None = None
    for _attempt in range(3):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read().decode("utf-8", "replace")
            except Exception:
                return exc.code, ""
        except Exception as exc:  # transport failure: retry, then report
            last_exc = exc
    return None, f"{type(last_exc).__name__}: {last_exc}"


def check_tree_scheme() -> tuple:
    try:
        from sincor2.onchain import fee_authorization as fa
        default = inspect.signature(
            fa.verify_authorization).parameters["scheme"].default
        if default == fa.SCHEME_EIP712:
            return ("seal_signature_scheme", "NO-DRIFT",
                    "verify_authorization default scheme is 'eip712' "
                    "in this tree")
        return ("seal_signature_scheme", "DRIFT",
                f"verify_authorization default scheme is {default!r}, "
                "canon is 'eip712'")
    except Exception as exc:
        return ("seal_signature_scheme", "UNKNOWN",
                f"could not inspect fee_authorization: {exc}")


def check_tree_store() -> tuple:
    registry = REPO_ROOT / "src/sincor2/onchain/seal_registry.py"
    endpoint = REPO_ROOT / "src/sincor2/x402_authorize_verify.py"
    try:
        wired = "resolve_registry" in endpoint.read_text(encoding="utf-8")
    except OSError as exc:
        return ("seal_single_use_store", "UNKNOWN", f"read failed: {exc}")
    if registry.exists() and wired:
        return ("seal_single_use_store", "NO-DRIFT",
                "seal_registry module exists and x402_authorize_verify "
                "resolves it (consumed-nonce + revocation store wired)")
    return ("seal_single_use_store", "DRIFT",
            f"registry module exists={registry.exists()}, endpoint "
            f"wiring resolve_registry={wired}")


def check_tree_keystore() -> tuple:
    module = REPO_ROOT / "src/sincor2/onchain/seal_keystore.py"
    if not module.exists():
        return ("seal_keystore", "DRIFT", "seal_keystore module missing")
    try:
        from sincor2.onchain.seal_keystore import default_keystore_path
        default = Path(default_keystore_path()).expanduser()
        if REPO_ROOT in default.parents or default == REPO_ROOT:
            return ("seal_keystore", "DRIFT",
                    f"default keystore path {default} is inside the repo")
        return ("seal_keystore", "NO-DRIFT",
                f"seal_keystore module exists; default path {default} "
                "is outside the repo tree")
    except Exception as exc:
        return ("seal_keystore", "UNKNOWN",
                f"could not resolve default keystore path: {exc}")


def check_well_known(base: str) -> tuple:
    status, _ = _get(f"{base}/.well-known/x402")
    if status == 200:
        return ("live_well_known_x402", "NO-DRIFT",
                f"GET {base}/.well-known/x402 -> 200")
    if status is None:
        return ("live_well_known_x402", "UNKNOWN",
                f"GET {base}/.well-known/x402 unreachable")
    return ("live_well_known_x402", "DRIFT",
            f"GET {base}/.well-known/x402 -> {status} (canon: served)")


def _catalog(base: str):
    status, text = _get(f"{base}/api/x402/resources")
    if status != 200:
        return None, status
    try:
        return json.loads(text).get("resources", []), status
    except ValueError:
        return None, status


def check_catalog_token(base: str) -> tuple:
    resources, status = _catalog(base)
    if resources is None:
        return ("live_catalog_no_dead_token", "UNKNOWN",
                f"GET /api/x402/resources -> {status}, unparseable")
    dead = [r.get("id") for r in resources if r.get("token") == "SINC"]
    if dead:
        return ("live_catalog_no_dead_token", "DRIFT",
                "SINC-priced resources still listed (SINC was shut "
                f"down Dec 2026): {', '.join(map(str, dead))}")
    return ("live_catalog_no_dead_token", "NO-DRIFT",
            f"{len(resources)} resources listed, none SINC-priced")


def check_catalog_floor(base: str) -> tuple:
    resources, status = _catalog(base)
    if resources is None:
        return ("live_catalog_price_floor", "UNKNOWN",
                f"GET /api/x402/resources -> {status}, unparseable")
    offenders = []
    for r in resources:
        if "free_daily_ration" in r:
            continue  # per-call micro resource with a free ration: exempt
        amount = r.get("amount_display")
        if isinstance(amount, (int, float)) and 1 <= amount < PRICE_FLOOR:
            offenders.append(f"{r.get('id')} ${amount}")
    if offenders:
        return ("live_catalog_price_floor", "DRIFT",
                "non-micro resources priced under the $3,500 floor: "
                + ", ".join(offenders))
    return ("live_catalog_price_floor", "NO-DRIFT",
            "no non-micro resource priced under the $3,500 floor")


def check_flagship(base: str) -> tuple:
    status, text = _get(f"{base}/store")
    if status != 200:
        return ("live_flagship_price", "UNKNOWN",
                f"GET /store -> {status}")
    if "$9,500" in text or "$12,500" not in text:
        return ("live_flagship_price", "DRIFT",
                "store page: $9,500 present="
                f"{'$9,500' in text}, $12,500 present="
                f"{'$12,500' in text} (canon Flagship is $12,500 "
                "from 2027-01-01)")
    return ("live_flagship_price", "NO-DRIFT",
            "store page shows Flagship at $12,500 and no $9,500")


def check_production_ref(ref: str) -> tuple:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show",
             f"{ref}:src/sincor2/onchain/fee_authorization.py"],
            capture_output=True, text=True, timeout=30)
    except Exception as exc:
        return ("production_code_scheme", "UNKNOWN",
                f"git show failed: {exc}")
    if proc.returncode != 0:
        return ("production_code_scheme", "UNKNOWN",
                f"git show {ref} failed: {proc.stderr.strip()[:200]}")
    source = proc.stdout
    if "SCHEME_EIP712" not in source:
        # Pre-migration module: no EIP-712 scheme constant exists, and
        # its header documents EIP-191 personal_sign as the chosen
        # scheme. That is the drift this branch fixes.
        return ("production_code_scheme", "DRIFT",
                f"ref {ref} fee_authorization has no EIP-712 scheme "
                "(header: EIP-191 personal_sign chosen over EIP-712) "
                "— pre-migration code")
    match = re.search(r"def verify_authorization\([^)]*?scheme\s*=\s*"
                      r"([A-Za-z_0-9\"']+)", source, re.S)
    if match and "EIP712" in match.group(1):
        return ("production_code_scheme", "NO-DRIFT",
                f"ref {ref} verify_authorization defaults to the "
                "EIP-712 scheme")
    return ("production_code_scheme", "UNKNOWN",
            f"ref {ref} has SCHEME_EIP712 but the verify default "
            "could not be determined")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="https://getsincor.com")
    parser.add_argument("--production-ref", default=None,
                        help="git ref production is known to run "
                             "(default: skip the item)")
    args = parser.parse_args(argv)
    base = args.base_url.rstrip("/")

    results = [
        check_tree_scheme(),
        check_tree_store(),
        check_tree_keystore(),
        check_well_known(base),
        check_catalog_token(base),
        check_catalog_floor(base),
        check_flagship(base),
    ]
    if args.production_ref:
        results.append(check_production_ref(args.production_ref))

    drift = False
    for item, status, evidence in results:
        print(f"{item}: {status} — {evidence}")
        drift = drift or status == "DRIFT"
    return 1 if drift else 0


if __name__ == "__main__":
    raise SystemExit(main())
