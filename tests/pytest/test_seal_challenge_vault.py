"""eth-tester integration tests for SealChallengeVault + SealPrizeVesting.

Self-contained: compiles contracts/modules/SincorSettlementHub.sol,
SealChallengeVault.sol and SealPrizeVesting.sol with solc 0.8.24,
optimizer 200 runs, viaIR, then drives the contracts with web3 +
eth-tester (PyEVM backend) using locally-signed raw transactions.

Deliberately does NOT import sincor2 and does not rely on the repo-root
conftest. Run with:

    ~/.venvs/sincor2/bin/python -m pytest --confcutdir=tests/pytest \
        tests/pytest/test_seal_challenge_vault.py -q

A NOTE ON THE "FORGERY" USED IN THESE TESTS: the challenge bets that a
forged envelope can never be accepted, so a true forgery cannot be
produced in a test either. The latch tests therefore sign the envelope
with the challenge signer's key as a STAND-IN for "an envelope the Hub
accepted naming the challenge signer" — acceptance is the win condition,
and the vault cannot (and must not) distinguish how an accepted envelope
came to be accepted. The rejection tests sign with wrong keys / wrong
buyers to prove unaccepted envelopes never latch.
"""

import os

import pytest
import solcx
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_tester import EthereumTester, PyEVMBackend
from eth_tester.exceptions import TransactionFailed
from web3 import Web3
from web3.providers.eth_tester import EthereumTesterProvider

CONTRACTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "contracts")
)
SOLC_VERSION = "0.8.24"

DAY = 86400
PRIZE = 25_000 * 10**18  # 25,000 AXM (18 decimals)
SIGNER_USDC = 10_000  # test USDC funding for the challenge signer

# Vault State enum indices (must match SealChallengeVault.sol)
OPEN, CLAIM_PENDING, BROKEN, ENDED, CANCELLED = range(5)

MOCK_TOKEN_SRC = """
// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

contract MockERC20 {
    string public name = "Mock";
    string public symbol = "MOCK";
    uint8 public decimals = 18;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    function mint(address to, uint256 amt) external {
        balanceOf[to] += amt;
        emit Transfer(address(0), to, amt);
    }
    function approve(address sp, uint256 amt) external returns (bool) {
        allowance[msg.sender][sp] = amt;
        emit Approval(msg.sender, sp, amt);
        return true;
    }
    function transfer(address to, uint256 amt) external returns (bool) {
        require(balanceOf[msg.sender] >= amt, "bal");
        balanceOf[msg.sender] -= amt;
        balanceOf[to] += amt;
        emit Transfer(msg.sender, to, amt);
        return true;
    }
    function transferFrom(address from, address to, uint256 amt) external returns (bool) {
        require(balanceOf[from] >= amt, "bal");
        require(allowance[from][msg.sender] >= amt, "allow");
        allowance[from][msg.sender] -= amt;
        balanceOf[from] -= amt;
        balanceOf[to] += amt;
        emit Transfer(from, to, amt);
        return true;
    }
}
"""

EVIL_TOKEN_SRC = """
// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IVaultAttempt {
    struct SealAuthorization {
        bytes32 taskId; address buyer; address provider; uint256 amount;
        bytes32 expectedSchemaHash; bytes32 sigilCommitment;
        uint256 deadline; uint256 nonce;
    }
    function attempt(SealAuthorization calldata seal, uint8 v, bytes32 r, bytes32 s) external returns (bool);
}

contract EvilToken {
    // A hostile "USDC" whose transferFrom tries to re-enter the vault
    // with a second envelope mid-settlement, hoping to double-latch.
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    address public vault;
    IVaultAttempt.SealAuthorization public reentrySeal;
    uint8 public reentryV; bytes32 public reentryR; bytes32 public reentryS;
    bool public armed;
    bool public reentrySucceeded;

    function mint(address to, uint256 amt) external { balanceOf[to] += amt; }
    function approve(address sp, uint256 amt) external returns (bool) {
        allowance[msg.sender][sp] = amt; return true;
    }
    function arm(address vault_, IVaultAttempt.SealAuthorization calldata seal,
                 uint8 v, bytes32 r, bytes32 s) external {
        vault = vault_;
        reentrySeal = seal; reentryV = v; reentryR = r; reentryS = s;
        armed = true;
    }
    function transfer(address to, uint256 amt) external returns (bool) {
        require(balanceOf[msg.sender] >= amt, "bal");
        balanceOf[msg.sender] -= amt; balanceOf[to] += amt; return true;
    }
    function transferFrom(address from, address to, uint256 amt) external returns (bool) {
        require(balanceOf[from] >= amt, "bal");
        require(allowance[from][msg.sender] >= amt, "allow");
        allowance[from][msg.sender] -= amt;
        balanceOf[from] -= amt; balanceOf[to] += amt;
        if (armed) {
            armed = false; // try exactly once
            try IVaultAttempt(vault).attempt(reentrySeal, reentryV, reentryR, reentryS) {
                reentrySucceeded = true;
            } catch {}
        }
        return true;
    }
}
"""


def _compile():
    solcx.set_solc_version(SOLC_VERSION)

    def read(p):
        with open(os.path.join(CONTRACTS_DIR, p)) as f:
            return f.read()

    std = {
        "language": "Solidity",
        "sources": {
            "modules/SincorSettlementHub.sol": {"content": read("modules/SincorSettlementHub.sol")},
            "modules/SealChallengeVault.sol": {"content": read("modules/SealChallengeVault.sol")},
            "modules/SealPrizeVesting.sol": {"content": read("modules/SealPrizeVesting.sol")},
            "TestTokens.sol": {"content": MOCK_TOKEN_SRC},
            "EvilToken.sol": {"content": EVIL_TOKEN_SRC},
        },
        "settings": {
            "optimizer": {"enabled": True, "runs": 200},
            "viaIR": True,
            "outputSelection": {"*": {"*": ["abi", "evm.bytecode.object"]}},
        },
    }
    out = solcx.compile_standard(std, solc_version=SOLC_VERSION, allow_paths=CONTRACTS_DIR)
    c = out["contracts"]

    def entry(src, name):
        return (
            c[src][name]["abi"],
            c[src][name]["evm"]["bytecode"]["object"],
        )

    return {
        "hub": entry("modules/SincorSettlementHub.sol", "SincorSettlementHub"),
        "vault": entry("modules/SealChallengeVault.sol", "SealChallengeVault"),
        "vesting": entry("modules/SealPrizeVesting.sol", "SealPrizeVesting"),
        "mock": entry("TestTokens.sol", "MockERC20"),
        "evil": entry("EvilToken.sol", "EvilToken"),
    }


COMPILED = _compile()
SEAL_TYPEHASH = Web3.keccak(
    text="SealAuthorization(bytes32 taskId,address buyer,address provider,uint256 amount,bytes32 expectedSchemaHash,bytes32 sigilCommitment,uint256 deadline,uint256 nonce)"
)


class Env:
    def __init__(self):
        self.tester = EthereumTester(PyEVMBackend())
        self.w3 = Web3(EthereumTesterProvider(self.tester))
        w3 = self.w3
        self.bank = w3.eth.accounts[0]  # tester-funded account (gas + funding)

        def new_acct():
            a = Account.create()
            w3.eth.send_transaction({"from": self.bank, "to": a.address, "value": 10 * 10**18})
            return a

        self.founder = new_acct()
        self.guardian = new_acct()
        self.signer = new_acct()  # designated challenge signer ("buyer")
        self.relayer = new_acct()  # submits attempts
        self.winner = new_acct()  # breaker's provider address
        self.winner2 = new_acct()
        self.treasury = new_acct()
        self.stranger = new_acct()

        self.usdc = self.deploy("mock")
        self.axm = self.deploy("mock")
        self.hub = self.deploy("hub", self.usdc.address, self.treasury.address)
        self.vesting = self.deploy("vesting", self.axm.address, self.founder.address)
        self.deadline = w3.eth.get_block("latest").timestamp + 30 * DAY
        self.vault = self.deploy(
            "vault",
            self.hub.address,
            self.signer.address,
            self.guardian.address,
            self.founder.address,
            self.deadline,
            self.vesting.address,
        )
        # Wire the automatic path: vault operates the vesting contract.
        self.send(self.founder, self.vesting.functions.setOperator(self.vault.address))
        # Challenge setup: signer holds test USDC and approves the Hub.
        # (Setup transactions only — the signer key never signs an envelope
        # outside the stand-in signatures these tests explicitly make.)
        self.send(self.founder, self.usdc.functions.mint(self.signer.address, SIGNER_USDC))
        self.send(self.signer, self.usdc.functions.approve(self.hub.address, SIGNER_USDC))
        # Prize allocation: founder funds the vesting contract with 25,000 AXM.
        self.send(self.founder, self.axm.functions.mint(self.founder.address, PRIZE))
        self.send(self.founder, self.axm.functions.transfer(self.vesting.address, PRIZE))

    # -- plumbing ------------------------------------------------------
    def deploy(self, kind, *args):
        abi, bytecode = COMPILED[kind]
        factory = self.w3.eth.contract(abi=abi, bytecode=bytecode)
        return self._send_raw(self.founder, factory.constructor(*args), gas=4_000_000, contract_factory=factory)

    def _send_raw(self, acct, fn, gas=2_000_000, contract_factory=None, expect_success=True):
        w3 = self.w3
        tx = fn.build_transaction(
            {
                "from": acct.address,
                "nonce": w3.eth.get_transaction_count(acct.address),
                "gas": gas,
                "gasPrice": 10**9,
                "chainId": w3.eth.chain_id,
            }
        )
        signed = acct.sign_transaction(tx)
        h = w3.eth.send_raw_transaction(signed.raw_transaction)
        rcpt = w3.eth.wait_for_transaction_receipt(h)
        if expect_success:
            assert rcpt.status == 1
        if contract_factory is not None:
            return w3.eth.contract(address=rcpt.contractAddress, abi=contract_factory.abi)
        return rcpt

    def send(self, acct, fn, gas=2_000_000):
        return self._send_raw(acct, fn, gas=gas)

    def send_fail(self, acct, fn, gas=2_000_000):
        # A revert surfaces either as TransactionFailed (tester-side
        # validation) or as a status-0 receipt for raw transactions;
        # both are the expected failure. Anything else is a real pass
        # and must fail the test.
        try:
            rcpt = self._send_raw(acct, fn, gas=gas, expect_success=False)
        except TransactionFailed:
            return
        assert rcpt.status == 0, "expected the transaction to revert, but it succeeded"

    def advance_to(self, ts):
        # time_travel only sets the NEXT block's timestamp; mine one
        # block so view calls (eth_call) also observe the new time.
        self.tester.time_travel(ts)
        self.tester.mine_blocks(1)

    def now(self):
        return self.w3.eth.get_block("latest").timestamp

    # -- SEAL envelopes --------------------------------------------------
    def envelope(self, provider=None, amount=100, nonce=None, task=b"task-1", sigil=b"sigil-1", buyer=None, deadline=None):
        buyer_acct = buyer or self.signer
        if nonce is None:
            nonce = self.hub.functions.nonces(buyer_acct.address).call()
        return {
            "taskId": Web3.keccak(task if isinstance(task, bytes) else task.encode()),
            "buyer": buyer_acct.address,
            "provider": (provider or self.winner).address,
            "amount": amount,
            "expectedSchemaHash": Web3.keccak(b"schema-v1"),
            "sigilCommitment": Web3.keccak(sigil if isinstance(sigil, bytes) else sigil.encode()),
            "deadline": deadline if deadline is not None else self.now() + DAY,
            "nonce": nonce,
        }

    def sign_envelope(self, env, key_acct):
        struct_hash = Web3.keccak(
            abi_encode(
                ["bytes32", "bytes32", "address", "address", "uint256", "bytes32", "bytes32", "uint256", "uint256"],
                [
                    SEAL_TYPEHASH,
                    env["taskId"],
                    env["buyer"],
                    env["provider"],
                    env["amount"],
                    env["expectedSchemaHash"],
                    env["sigilCommitment"],
                    env["deadline"],
                    env["nonce"],
                ],
            )
        )
        domain_separator = self.hub.functions.DOMAIN_SEPARATOR().call()
        digest = Web3.keccak(b"\x19\x01" + bytes(domain_separator) + struct_hash)
        signed = key_acct.unsafe_sign_hash(digest)
        return signed.v, signed.r.to_bytes(32, "big"), signed.s.to_bytes(32, "big"), digest

    def attempt(self, env, key_acct, sender=None):
        v, r, s, _ = self.sign_envelope(env, key_acct)
        return self.send(sender or self.relayer, self.vault.functions.attempt(env, v, r, s))

    def attempt_fail(self, env, key_acct, sender=None):
        v, r, s, _ = self.sign_envelope(env, key_acct)
        self.send_fail(sender or self.relayer, self.vault.functions.attempt(env, v, r, s))

    def latch(self):
        """Drive one accepted envelope (stand-in forgery) and return env."""
        env = self.envelope()
        self.attempt(env, self.signer)
        return env

    def settle_direct(self, env_dict, key_acct, sender=None):
        """Settle an envelope directly on the Hub, bypassing the vault —
        the direct-Hub break path. Returns the envelope's EIP-712 digest."""
        v, r, s, digest = self.sign_envelope(env_dict, key_acct)
        self.send(sender or self.relayer, self.hub.functions.verifyAndSettleSeal(env_dict, v, r, s))
        return digest

    def adjudicate(self, env_dict, key_acct, sender=None):
        v, r, s, digest = self.sign_envelope(env_dict, key_acct)
        return self.send(
            sender or self.guardian,
            self.vault.functions.adjudicateWin(env_dict, digest, v, r, s),
        )

    def adjudicate_fail(self, env_dict, key_acct, sender=None, digest_override=None):
        v, r, s, digest = self.sign_envelope(env_dict, key_acct)
        self.send_fail(
            sender or self.guardian,
            self.vault.functions.adjudicateWin(env_dict, digest_override or digest, v, r, s),
        )

    def broken_events(self, rcpt):
        return self.vault.events.ChallengeBroken().process_receipt(rcpt)


@pytest.fixture()
def env():
    return Env()


# ----------------------------------------------------------------------
# Latch behaviour
# ----------------------------------------------------------------------

def test_latch_fires_once_second_claim_cannot_jump_queue(env):
    rcpt = env.attempt(env.envelope(), env.signer)
    evts = env.broken_events(rcpt)
    assert len(evts) == 1
    assert evts[0]["args"]["winner"] == env.winner.address
    assert env.vault.functions.state().call() == CLAIM_PENDING
    assert env.vault.functions.winner().call() == env.winner.address

    # A second accepted envelope still settles on the Hub (winner2 gets
    # paid) but cannot latch or displace the first claim.
    env2 = env.envelope(provider=env.winner2, task=b"task-2", sigil=b"sigil-2")
    rcpt2 = env.attempt(env2, env.signer)
    assert len(env.broken_events(rcpt2)) == 0
    assert env.vault.functions.state().call() == CLAIM_PENDING
    assert env.vault.functions.winner().call() == env.winner.address
    assert env.usdc.functions.balanceOf(env.winner2.address).call() == 95  # 100 - 5% fee


def test_forged_signature_rejected_no_latch(env):
    # Envelope signed by a stranger's key: ecrecover != buyer, Hub reverts.
    env.attempt_fail(env.envelope(), env.stranger)
    assert env.vault.functions.state().call() == OPEN
    assert env.hub.functions.nonces(env.signer.address).call() == 0


def test_envelope_for_other_buyer_rejected_by_vault(env):
    other = env.envelope(buyer=env.stranger)
    env.attempt_fail(other, env.stranger)
    assert env.vault.functions.state().call() == OPEN


def test_zero_sigil_and_expired_envelope_bubble_up(env):
    bad = env.envelope()
    bad["sigilCommitment"] = b"\x00" * 32
    env.attempt_fail(bad, env.signer)
    expired = env.envelope(deadline=env.now() - 1)
    env.attempt_fail(expired, env.signer)
    assert env.vault.functions.state().call() == OPEN


def test_envelope_hash_is_the_eip712_digest(env):
    e = env.envelope()
    _, _, _, digest = env.sign_envelope(e, env.signer)
    rcpt = env.attempt(e, env.signer)
    evts = env.broken_events(rcpt)
    assert bytes(evts[0]["args"]["envelopeHash"]) == bytes(digest)


# ----------------------------------------------------------------------
# Adjudication: verification window, confirm, void
# ----------------------------------------------------------------------

def test_confirm_blocked_during_verification_window_then_starts_vesting(env):
    env.latch()
    claim_time = env.vault.functions.claimTime().call()
    env.advance_to(claim_time + 13 * DAY)
    env.send_fail(env.guardian, env.vault.functions.confirmWin())
    assert env.vesting.functions.begun().call() is False

    env.advance_to(claim_time + 14 * DAY)
    env.send(env.guardian, env.vault.functions.confirmWin())
    assert env.vault.functions.state().call() == BROKEN
    assert env.vesting.functions.begun().call() is True
    assert env.vesting.functions.beneficiary().call() == env.winner.address
    assert env.vesting.functions.totalPrize().call() == PRIZE
    # Lock clock starts at confirmation, not at the claim.
    assert env.vesting.functions.startTime().call() >= claim_time + 14 * DAY


def test_only_guardian_adjudicates(env):
    env.latch()
    env.send_fail(env.founder, env.vault.functions.confirmWin())
    env.send_fail(env.stranger, env.vault.functions.voidWin(Web3.keccak(b"receipt")))
    # adjudicateWin is guardian-only too: even carrying a genuine,
    # Hub-settled envelope, founder and stranger callers revert.
    env.send(env.guardian, env.vault.functions.voidWin(Web3.keccak(b"receipt")))
    e = env.envelope(task=b"task-2", sigil=b"sigil-2")
    env.settle_direct(e, env.signer)
    env.adjudicate_fail(e, env.signer, sender=env.founder)
    env.adjudicate_fail(e, env.signer, sender=env.stranger)
    env.adjudicate(e, env.signer)  # guardian succeeds with the same evidence
    assert env.vault.functions.winner().call() == env.winner.address


def test_void_claim_reopens_challenge(env):
    env.latch()
    env.send(env.guardian, env.vault.functions.voidWin(Web3.keccak(b"receipt-1")))
    assert env.vault.functions.state().call() == OPEN
    assert env.vault.functions.winner().call() == "0x0000000000000000000000000000000000000000"
    # A later break by someone else can latch fresh.
    rcpt = env.attempt(env.envelope(provider=env.winner2, task=b"task-2", sigil=b"sigil-2"), env.signer)
    assert len(env.broken_events(rcpt)) == 1
    assert env.vault.functions.winner().call() == env.winner2.address


def test_adjudicated_win_for_direct_hub_break(env):
    # A genuine direct-Hub break: the envelope settles on the Hub itself,
    # then the guardian latches it in the vault by presenting the full
    # envelope + signature as evidence.
    e = env.envelope(task=b"task-x", sigil=b"sigil-x")
    env.settle_direct(e, env.signer)
    assert env.hub.functions.isTaskVerified(e["taskId"], e["sigilCommitment"]).call() is True
    rcpt = env.adjudicate(e, env.signer)
    assert len(env.broken_events(rcpt)) == 1
    assert env.vault.functions.state().call() == CLAIM_PENDING
    assert env.vault.functions.winner().call() == env.winner.address
    assert bytes(env.vault.functions.winEnvelopeHash().call()) == bytes(
        env.sign_envelope(e, env.signer)[3]
    )


# ----------------------------------------------------------------------
# Vesting schedule
# ----------------------------------------------------------------------

def _begin_vesting(env):
    env.latch()
    claim_time = env.vault.functions.claimTime().call()
    env.advance_to(claim_time + 14 * DAY)
    env.send(env.guardian, env.vault.functions.confirmWin())
    return env.vesting.functions.startTime().call()


def test_cliff_unlocks_nothing_early(env):
    start = _begin_vesting(env)
    env.advance_to(start + 89 * DAY)
    assert env.vesting.functions.releasable().call() == 0
    env.send_fail(env.winner, env.vesting.functions.release())
    assert env.axm.functions.balanceOf(env.winner.address).call() == 0


def test_monthly_unlock_math_exact(env):
    start = _begin_vesting(env)
    # At the 90-day cliff exactly a quarter has vested (90/360 of total).
    env.advance_to(start + 90 * DAY)
    assert env.now() == start + 90 * DAY
    assert env.vesting.functions.vestedAmount().call() == PRIZE * 90 // 360 == PRIZE // 4
    rcpt = env.send(env.winner, env.vesting.functions.release())
    # The release pays the formula amount at its own block time, to the wei.
    paid_at = env.w3.eth.get_block(rcpt.blockNumber).timestamp
    cum = PRIZE * (paid_at - start) // (360 * DAY)
    assert env.axm.functions.balanceOf(env.winner.address).call() == cum

    # Half vested at 180 days; the second release pays only the increment.
    env.advance_to(start + 180 * DAY)
    assert env.vesting.functions.vestedAmount().call() == PRIZE // 2
    rcpt = env.send(env.winner, env.vesting.functions.release())
    paid_at = env.w3.eth.get_block(rcpt.blockNumber).timestamp
    cum = PRIZE * (paid_at - start) // (360 * DAY)
    assert env.axm.functions.balanceOf(env.winner.address).call() == cum

    # A mid-month point matches the linear formula to the wei.
    env.advance_to(start + 200 * DAY)
    assert env.vesting.functions.vestedAmount().call() == PRIZE * 200 // 360

    # Fully unlocked at month 12; cumulative releases equal the prize
    # exactly (the duration cap dominates any block-time dust).
    env.advance_to(start + 360 * DAY)
    assert env.vesting.functions.vestedAmount().call() == PRIZE
    env.send(env.winner, env.vesting.functions.release())
    assert env.axm.functions.balanceOf(env.winner.address).call() == PRIZE
    env.send_fail(env.winner, env.vesting.functions.release())


def test_release_pays_only_beneficiary_regardless_of_caller(env):
    start = _begin_vesting(env)
    env.advance_to(start + 180 * DAY)
    rcpt = env.send(env.stranger, env.vesting.functions.release())  # stranger triggers
    paid_at = env.w3.eth.get_block(rcpt.blockNumber).timestamp
    expected = PRIZE * (paid_at - start) // (360 * DAY)
    assert env.axm.functions.balanceOf(env.winner.address).call() == expected
    assert env.axm.functions.balanceOf(env.stranger.address).call() == 0


# ----------------------------------------------------------------------
# Pause / cancel / deadline — the public safety stop
# ----------------------------------------------------------------------

def test_pause_blocks_attempts_and_emits_public_event(env):
    rcpt = env.send(env.guardian, env.vault.functions.pause())
    evts = env.vault.events.ChallengePaused().process_receipt(rcpt)
    assert len(evts) == 1 and evts[0]["args"]["by"] == env.guardian.address
    env.attempt_fail(env.envelope(), env.signer)
    env.send(env.founder, env.vault.functions.unpause())
    env.attempt(env.envelope(), env.signer)
    assert env.vault.functions.state().call() == CLAIM_PENDING


def test_cancel_ends_challenge_and_frees_prize(env):
    # Lane A fix: the founder alone can no longer cancel a LIVE
    # challenge — mid-challenge cancel is the guardian's call alone.
    env.send_fail(env.founder, env.vault.functions.cancel())
    assert env.vault.functions.state().call() == OPEN
    env.send(env.guardian, env.vault.functions.cancel())
    assert env.vault.functions.state().call() == CANCELLED
    env.attempt_fail(env.envelope(), env.signer)
    before = env.axm.functions.balanceOf(env.founder.address).call()
    env.send(env.founder, env.vault.functions.reclaimPrize())
    assert env.axm.functions.balanceOf(env.founder.address).call() == before + PRIZE


def test_founder_cancel_allowed_after_deadline(env):
    # Once the deadline has passed the challenge is over either way, so
    # the founder's cancel opens up again (and the prize frees).
    env.advance_to(env.deadline + 1)
    env.send(env.founder, env.vault.functions.cancel())
    assert env.vault.functions.state().call() == CANCELLED
    env.send(env.founder, env.vault.functions.reclaimPrize())
    assert env.axm.functions.balanceOf(env.vesting.address).call() == 0


def test_cancel_blocked_while_claim_pending(env):
    # A latched claim must be adjudicated, not cancelled around.
    env.latch()
    env.send_fail(env.founder, env.vault.functions.cancel())
    env.send_fail(env.guardian, env.vault.functions.cancel())
    env.send(env.guardian, env.vault.functions.voidWin(Web3.keccak(b"receipt")))
    # Back in Open, but the challenge is still live: the founder alone
    # still cannot cancel — the guardian can.
    env.send_fail(env.founder, env.vault.functions.cancel())
    env.send(env.guardian, env.vault.functions.cancel())
    assert env.vault.functions.state().call() == CANCELLED


def test_deadline_end_and_reclaim(env):
    env.advance_to(env.deadline + 1)
    env.attempt_fail(env.envelope(), env.signer)
    env.send(env.stranger, env.vault.functions.endChallenge())  # anyone may close it
    assert env.vault.functions.state().call() == ENDED
    env.send(env.founder, env.vault.functions.reclaimPrize())
    assert env.axm.functions.balanceOf(env.vesting.address).call() == 0


# ----------------------------------------------------------------------
# Prize reclaim rules — founder power ends where a claim begins
# ----------------------------------------------------------------------

def test_reclaim_before_latch(env):
    # Lane A fix: while the challenge is LIVE (Open, before the
    # deadline) the allocation is committed — the founder cannot pull
    # it unilaterally, the same gate cancel() carries. Once the
    # deadline passes with no latch, the founder reclaims.
    env.send_fail(env.founder, env.vault.functions.reclaimPrize())
    assert env.axm.functions.balanceOf(env.vesting.address).call() == PRIZE
    env.advance_to(env.deadline + 1)
    env.send(env.founder, env.vault.functions.reclaimPrize())
    assert env.axm.functions.balanceOf(env.vesting.address).call() == 0
    assert env.axm.functions.balanceOf(env.founder.address).call() == PRIZE


def test_reclaim_locked_while_claim_pending_and_after_broken(env):
    env.latch()
    env.send_fail(env.founder, env.vault.functions.reclaimPrize())
    claim_time = env.vault.functions.claimTime().call()
    env.advance_to(claim_time + 14 * DAY)
    env.send(env.guardian, env.vault.functions.confirmWin())
    env.send_fail(env.founder, env.vault.functions.reclaimPrize())
    # And the vesting contract itself refuses a reclaim once begun.
    env.send_fail(env.founder, env.vesting.functions.reclaimTo(env.founder.address))


def test_nonfounder_cannot_reclaim_or_pause(env):
    env.send_fail(env.stranger, env.vault.functions.reclaimPrize())
    env.send_fail(env.stranger, env.vault.functions.pause())
    env.send_fail(env.stranger, env.vault.functions.cancel())


# ----------------------------------------------------------------------
# Adversarial: hostile token re-entering the vault mid-settlement
# ----------------------------------------------------------------------

def test_reentrant_token_cannot_double_latch(env):
    w3 = env.w3
    evil = env.deploy("evil")
    hub2 = env.deploy("hub", evil.address, env.treasury.address)
    vault2 = env.deploy(
        "vault", hub2.address, env.signer.address, env.guardian.address,
        env.founder.address, env.deadline, "0x0000000000000000000000000000000000000000",
    )
    env.send(env.founder, evil.functions.mint(env.signer.address, SIGNER_USDC))
    env.send(env.signer, evil.functions.approve(hub2.address, SIGNER_USDC))

    outer = env.envelope()
    # The Hub address differs, so the digest differs: sign against hub2.
    def sign_against(hub, e, acct):
        struct_hash = Web3.keccak(
            abi_encode(
                ["bytes32", "bytes32", "address", "address", "uint256", "bytes32", "bytes32", "uint256", "uint256"],
                [SEAL_TYPEHASH, e["taskId"], e["buyer"], e["provider"], e["amount"],
                 e["expectedSchemaHash"], e["sigilCommitment"], e["deadline"], e["nonce"]],
            )
        )
        digest = Web3.keccak(b"\x19\x01" + bytes(hub.functions.DOMAIN_SEPARATOR().call()) + struct_hash)
        s = acct.unsafe_sign_hash(digest)
        return s.v, s.r.to_bytes(32, "big"), s.s.to_bytes(32, "big")

    inner = dict(outer)
    inner["taskId"] = Web3.keccak(b"task-inner")
    inner["sigilCommitment"] = Web3.keccak(b"sigil-inner")
    inner["nonce"] = 1  # would be next if the outer settlement lands first
    inner["provider"] = env.winner2.address
    iv, ir, is_ = sign_against(hub2, inner, env.signer)
    env.send(env.founder, evil.functions.arm(vault2.address, inner, iv, ir, is_))

    ov, orr, os_ = sign_against(hub2, outer, env.signer)
    rcpt = env.send(env.relayer, vault2.functions.attempt(outer, ov, orr, os_))
    assert evil.functions.reentrySucceeded().call() is False
    evts = vault2.events.ChallengeBroken().process_receipt(rcpt)
    assert len(evts) == 1
    assert vault2.functions.winner().call() == env.winner.address


# ----------------------------------------------------------------------
# Adversarial: adjudicateWin evidence binding (lane A re-check fix)
#
# Before the fix, adjudicateWin(winner, taskId, hash) latched ANY
# guardian-supplied triple with zero verification — the lane A PoC
# fabricated a win from nothing and released real prize. These tests
# pin the evidence-bound behaviour.
# ----------------------------------------------------------------------

def test_adjudicate_fabricated_win_never_settled_reverts(env):
    # The lane A fabrication, replayed against the fix: a perfectly
    # well-formed envelope (stand-in signature and all) that was NEVER
    # settled on the Hub must not latch — there is no SealSettled and
    # the Hub records nothing verified for its task.
    e = env.envelope(task=b"task-fake", sigil=b"sigil-fake")
    assert env.hub.functions.isTaskVerified(e["taskId"], e["sigilCommitment"]).call() is False
    env.adjudicate_fail(e, env.signer)
    assert env.vault.functions.state().call() == OPEN
    # A garbage claimed hash fails too, even for a settled envelope's
    # sibling: the recomputed digest must equal the claimed hash.
    env.adjudicate_fail(e, env.signer, digest_override=Web3.keccak(b"not-the-digest"))
    assert env.vault.functions.state().call() == OPEN
    assert env.vault.functions.winner().call() == "0x0000000000000000000000000000000000000000"


def test_adjudicate_repointed_envelope_reverts(env):
    # The subtle fabrication: take a REAL settlement's (taskId, sigil)
    # — isTaskVerified passes — but re-point the envelope at a
    # different provider. The original signature no longer recovers to
    # the challenge signer over the re-pointed digest, so the latch
    # must refuse. This is the hole the signature re-verification
    # closes; the settlement check alone cannot see it.
    e = env.envelope(task=b"task-real", sigil=b"sigil-real")
    env.settle_direct(e, env.signer)
    assert env.hub.functions.isTaskVerified(e["taskId"], e["sigilCommitment"]).call() is True

    repointed = dict(e)
    repointed["provider"] = env.winner2.address
    v, r, s, orig_digest = env.sign_envelope(e, env.signer)
    _, _, _, repointed_digest = env.sign_envelope(repointed, env.signer)
    assert repointed_digest != orig_digest
    env.send_fail(
        env.guardian,
        env.vault.functions.adjudicateWin(repointed, repointed_digest, v, r, s),
    )
    assert env.vault.functions.state().call() == OPEN
    # The genuine envelope still adjudicates cleanly afterwards.
    env.adjudicate(e, env.signer)
    assert env.vault.functions.winner().call() == env.winner.address


def test_adjudicate_other_buyers_settlement_reverts(env):
    # An ordinary Hub settlement by some OTHER buyer is not a challenge
    # win, even though it settled and is "verified" on the Hub.
    env.send(env.founder, env.usdc.functions.mint(env.stranger.address, SIGNER_USDC))
    env.send(env.stranger, env.usdc.functions.approve(env.hub.address, SIGNER_USDC))
    e = env.envelope(buyer=env.stranger, task=b"task-other", sigil=b"sigil-other")
    env.settle_direct(e, env.stranger)
    assert env.hub.functions.isTaskVerified(e["taskId"], e["sigilCommitment"]).call() is True
    env.adjudicate_fail(e, env.stranger)
    assert env.vault.functions.state().call() == OPEN


def test_adjudicate_after_challenge_deadline_reverts(env):
    # Lane A 4c: a late latch would block the published deadline end
    # condition. Settle genuinely, wait past the challenge deadline —
    # adjudication must now refuse, and endChallenge must still work.
    e = env.envelope(task=b"task-late", sigil=b"sigil-late")
    env.settle_direct(e, env.signer)
    env.advance_to(env.deadline + 1)
    env.adjudicate_fail(e, env.signer)
    assert env.vault.functions.state().call() == OPEN
    env.send(env.stranger, env.vault.functions.endChallenge())
    assert env.vault.functions.state().call() == ENDED
