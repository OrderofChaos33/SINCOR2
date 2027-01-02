"""EIP-1271 smart-account signature checking for SEAL verification.

``fee_authorization`` verifies purely: it never touches a network.
Smart-account approvers (Safe, ERC-4337 wallets, session-key setups)
cannot be verified by ECDSA recovery — their signatures are validated
by the account contract itself through EIP-1271
``isValidSignature(bytes32, bytes)``.  This module builds the checker
callable that ``verify_authorization`` accepts as its injected
``is_valid_signature`` effect:

* the approver address must actually hold contract code on the
  configured chain (an EOA address is never offered the call);
* the call is ``isValidSignature(eip712_digest, signature)`` and the
  signature counts only when the contract returns the EIP-1271 magic
  value ``0x1626ba7e``;
* every failure mode — no code, RPC error, timeout, malformed
  return — attributes NOBODY.  The checker fails closed and logs; it
  never raises into the verifier and never guesses.

Configuration: ``SEAL_RPC_URL`` names the JSON-RPC endpoint for the
chain the SEAL domain signatures are being checked against.  When it
is unset, ``checker_from_env()`` returns None and smart-account
signatures simply cannot attribute (ECDSA approvers are unaffected) —
the endpoints report that state rather than pretending otherwise.
"""

from __future__ import annotations

import logging
import os
from typing import Callable, Optional

logger = logging.getLogger("sincor.seal.eip1271")

#: EIP-1271 magic value: bytes4(keccak256("isValidSignature(bytes32,bytes)")).
EIP1271_MAGIC_VALUE = bytes.fromhex("1626ba7e")

#: Environment variable naming the JSON-RPC endpoint for EIP-1271 calls.
ENV_RPC_URL = "SEAL_RPC_URL"

_IS_VALID_SIGNATURE_ABI = [
    {
        "inputs": [
            {"internalType": "bytes32", "name": "_hash", "type": "bytes32"},
            {"internalType": "bytes", "name": "_signature", "type": "bytes"},
        ],
        "name": "isValidSignature",
        "outputs": [{"internalType": "bytes4", "name": "", "type": "bytes4"}],
        "stateMutability": "view",
        "type": "function",
    }
]


def make_is_valid_signature_checker(
        rpc_url: str, *, timeout: int = 10
) -> Callable[[str, bytes, bytes], bool]:
    """Build an EIP-1271 checker bound to one RPC endpoint.

    The returned callable matches the checker protocol
    ``fee_authorization`` expects: (approver, digest, signature) ->
    bool.  Web3 is imported lazily so the pure verification module
    never pays for — or breaks on — the chain stack.
    """
    from web3 import Web3

    w3 = Web3(Web3.HTTPProvider(
        rpc_url, request_kwargs={"timeout": timeout}))

    def _check(approver: str, digest: bytes, signature: bytes) -> bool:
        from eth_utils import to_checksum_address

        try:
            address = to_checksum_address(approver)
            code = w3.eth.get_code(address)
            if not code:
                return False  # no contract code: not a smart account
            contract = w3.eth.contract(
                address=address, abi=_IS_VALID_SIGNATURE_ABI)
            result = contract.functions.isValidSignature(
                digest, signature).call()
        except Exception as exc:
            logger.warning(
                "EIP-1271 check for %s failed (attributing nobody): %s",
                approver, exc)
            return False
        if isinstance(result, str):
            raw = bytes.fromhex(
                result[2:] if result.startswith("0x") else result)
        else:
            raw = bytes(result)
        return raw[:4] == EIP1271_MAGIC_VALUE

    return _check


_CHECKER_CACHE: dict = {}


def checker_from_env() -> Optional[Callable[[str, bytes, bytes], bool]]:
    """The process-wide EIP-1271 checker from ``SEAL_RPC_URL``, or
    None when no RPC endpoint is configured.  Cached per URL: one
    provider per process is the intent."""
    rpc_url = os.environ.get(ENV_RPC_URL, "").strip()
    if not rpc_url:
        return None
    checker = _CHECKER_CACHE.get(rpc_url)
    if checker is None:
        checker = make_is_valid_signature_checker(rpc_url)
        _CHECKER_CACHE[rpc_url] = checker
    return checker
