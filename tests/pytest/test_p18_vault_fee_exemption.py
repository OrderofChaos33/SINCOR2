"""P18 — Agentic Liquidity Vault: SINCOR-internal deposit exemption.

Extension of the fee-rule switch suite (test_p18_vault_fee_switch.py)
for the remaining section-4.2 rule (SKU unblock report 2026-11-28):

  * Accounts the admin marks fee-exempt by configuration
    (``setFeeExemptAccount`` — SINCOR-internal wallets) are excluded
    from the management fee's AUM base: ``accruedManagementFee``
    accrues on totalAssets minus the current asset value of exempt
    accounts' shares.
  * Exemption is by account, not by deposit: it applies whenever set,
    and unsetting it restores the full base.
  * The performance leg stays vault-level: pooled yield is fungible,
    so one depositor's share of realized yield cannot be isolated
    without a separate share class — the exemption covers the AUM leg,
    which is the leg configuration can actually isolate.
  * While the switch is OFF the exemption changes nothing (accrual is
    zero either way), and only DEFAULT_ADMIN_ROLE may configure it.

Self-contained harness mirroring the switch suite: compiles
onchain/src/sincor/Sinc4626Vault.sol with solc 0.8.30. Run with:

    ~/.venvs/sincor2/bin/python -m pytest --noconftest \
        tests/pytest/test_p18_vault_fee_exemption.py -q
"""

import os
import re

import pytest
import solcx
from eth_tester import EthereumTester, PyEVMBackend
from eth_tester.exceptions import TransactionFailed
from web3 import Web3
from web3.providers.eth_tester import EthereumTesterProvider

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SOLC_VERSION = "0.8.30"
YEAR = 365 * 86_400

MOCKS_SRC = """
// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;

contract MockAsset {
    string public name = "Mock Asset";
    string public symbol = "MA";
    uint8 public decimals = 18;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    function mint(address to, uint256 amount) external {
        totalSupply += amount;
        balanceOf[to] += amount;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        _move(msg.sender, to, amount);
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        require(allowed >= amount, "allowance");
        if (allowed != type(uint256).max) allowance[from][msg.sender] = allowed - amount;
        _move(from, to, amount);
        return true;
    }

    function _move(address from, address to, uint256 amount) internal {
        require(balanceOf[from] >= amount, "balance");
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
    }
}

contract MockRouter {
    address public asset;
    uint256 public yieldToPay;

    constructor(address asset_) { asset = asset_; }

    function setYield(uint256 amount) external { yieldToPay = amount; }
    function allocate(uint256) external {}
    function deallocate(uint256 amount) external returns (uint256) { return amount; }
    function totalManagedAssets() external pure returns (uint256) { return 0; }

    function harvestStrategies() external returns (uint256 grossYield, uint256 loss) {
        grossYield = yieldToPay;
        if (grossYield > 0) {
            MockAsset(asset).transfer(msg.sender, grossYield);
            yieldToPay = 0;
        }
        return (grossYield, 0);
    }
}

contract MockFlywheel {
    uint256 public totalReceived;
    address public treasuryAddr;

    constructor(address treasury_) { treasuryAddr = treasury_; }

    function processFees(address baseAsset, uint256 feeAmount, address)
        external returns (uint256 buybackAmount, uint256 treasuryAmount)
    {
        MockAsset(baseAsset).transferFrom(msg.sender, address(this), feeAmount);
        totalReceived += feeAmount;
        return (0, feeAmount);
    }

    function treasury() external view returns (address) { return treasuryAddr; }
}
"""

_IMPORT_RE = re.compile(r'import\s+(?:[^"\']*?from\s+)?["\']([^"\']+)["\']')
_NAMED_IMPORT_RE = re.compile(r'import\s*\{[^}]*\}\s*from\s*["\']([^"\']+)["\']')


def _oz_contracts_dir():
    candidates = [
        os.environ.get("SINCOR_OZ_CONTRACTS"),
        os.path.join(REPO, "onchain", "lib", "openzeppelin-contracts", "contracts"),
        os.path.expanduser("~/workspace/.deps/openzeppelin-contracts/contracts"),
        os.path.expanduser("~/workspace/sincor2/onchain/lib/openzeppelin-contracts/contracts"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(os.path.join(cand, "token", "ERC20", "IERC20.sol")):
            return cand
    raise RuntimeError("openzeppelin-contracts checkout not found; set SINCOR_OZ_CONTRACTS")


def _collect_sources():
    oz_dir = _oz_contracts_dir()
    sources = {}

    def add_file(unit_name, path):
        if unit_name in sources:
            return
        with open(path) as f:
            content = f.read()
        sources[unit_name] = {"content": content}
        base = os.path.dirname(unit_name)
        for imp in set(_IMPORT_RE.findall(content)) | set(_NAMED_IMPORT_RE.findall(content)):
            if imp.startswith("@openzeppelin/contracts/"):
                rel = imp[len("@openzeppelin/contracts/"):]
                add_file(imp, os.path.join(oz_dir, rel))
            elif imp.startswith("."):
                resolved = os.path.normpath(os.path.join(base, imp))
                if resolved.startswith("@openzeppelin/contracts/"):
                    rel = resolved[len("@openzeppelin/contracts/"):]
                    add_file(resolved, os.path.join(oz_dir, rel))
                else:
                    add_file(resolved, os.path.join(REPO, "onchain", "src", resolved.split("src/", 1)[-1]) if "src/" in resolved else os.path.join(REPO, resolved))

    vault_rel = "onchain/src/sincor/Sinc4626Vault.sol"
    with open(os.path.join(REPO, vault_rel)) as f:
        vault_src = f.read()
    sources[vault_rel] = {"content": vault_src}
    for imp in set(_IMPORT_RE.findall(vault_src)) | set(_NAMED_IMPORT_RE.findall(vault_src)):
        if imp.startswith("@openzeppelin/contracts/"):
            rel = imp[len("@openzeppelin/contracts/"):]
            add_file(imp, os.path.join(oz_dir, rel))
        elif imp.startswith("."):
            resolved = os.path.normpath(os.path.join("onchain/src/sincor", imp))
            add_file(resolved, os.path.join(REPO, resolved))
    sources["Mocks.sol"] = {"content": MOCKS_SRC}
    return sources


def _compile():
    solcx.set_solc_version(SOLC_VERSION)
    std = {
        "language": "Solidity",
        "sources": _collect_sources(),
        "settings": {
            "optimizer": {"enabled": True, "runs": 200},
            "outputSelection": {
                "onchain/src/sincor/Sinc4626Vault.sol": {
                    "Sinc4626Vault": ["abi", "evm.bytecode.object"]
                },
                "Mocks.sol": {
                    "MockAsset": ["abi", "evm.bytecode.object"],
                    "MockRouter": ["abi", "evm.bytecode.object"],
                    "MockFlywheel": ["abi", "evm.bytecode.object"],
                },
            },
        },
    }
    out = solcx.compile_standard(std, solc_version=SOLC_VERSION)
    c = out["contracts"]
    v = c["onchain/src/sincor/Sinc4626Vault.sol"]["Sinc4626Vault"]
    m = c["Mocks.sol"]
    return {
        "vault": (v["abi"], v["evm"]["bytecode"]["object"]),
        "asset": (m["MockAsset"]["abi"], m["MockAsset"]["evm"]["bytecode"]["object"]),
        "router": (m["MockRouter"]["abi"], m["MockRouter"]["evm"]["bytecode"]["object"]),
        "flywheel": (m["MockFlywheel"]["abi"], m["MockFlywheel"]["evm"]["bytecode"]["object"]),
    }


COMPILED = _compile()


def _deploy(w3, pair, *args, sender):
    abi, bin_ = pair
    contract = w3.eth.contract(abi=abi, bytecode=bin_)
    tx = contract.constructor(*args).transact({"from": sender})
    addr = w3.eth.wait_for_transaction_receipt(tx)["contractAddress"]
    return w3.eth.contract(address=addr, abi=abi)


@pytest.fixture()
def env():
    tester = EthereumTester(PyEVMBackend())
    w3 = Web3(EthereumTesterProvider(tester))
    admin, user, stranger = tester.get_accounts()[0], tester.get_accounts()[1], tester.get_accounts()[2]

    asset = _deploy(w3, COMPILED["asset"], sender=admin)
    router = _deploy(w3, COMPILED["router"], asset.address, sender=admin)
    flywheel = _deploy(w3, COMPILED["flywheel"], admin, sender=admin)
    # idleBufferBps = 10000 -> everything stays idle; performanceFeeBps = 1500 (15%)
    vault = _deploy(
        w3, COMPILED["vault"],
        asset.address, "Sinc Vault", "SVLT", admin, router.address,
        flywheel.address, 10_000, 1500, admin,
        sender=admin,
    )
    internal = tester.get_accounts()[3]
    asset.functions.mint(user, 1_000_000).transact({"from": admin})
    asset.functions.mint(internal, 1_000_000).transact({"from": admin})
    asset.functions.mint(router.address, 1_000_000).transact({"from": admin})
    asset.functions.approve(vault.address, 2**256 - 1).transact({"from": user})
    asset.functions.approve(vault.address, 2**256 - 1).transact({"from": internal})
    return {
        "tester": tester, "w3": w3, "asset": asset, "router": router,
        "flywheel": flywheel, "vault": vault, "admin": admin,
        "user": user, "stranger": stranger, "internal": internal,
        "t0": w3.eth.get_block("latest")["timestamp"],
    }


def _deposit(env, amount=10_000):
    env["vault"].functions.deposit(amount, env["user"]).transact({"from": env["user"]})


def _harvest(env):
    return env["vault"].functions.harvest().call({"from": env["admin"]}), (
        env["vault"].functions.harvest().transact({"from": env["admin"]})
    )



def _deposit_from(env, who, amount=10_000):
    env["vault"].functions.deposit(amount, who).transact({"from": who})


def _enable(env):
    env["vault"].functions.setFeesEnabled(True).transact({"from": env["admin"]})


def _set_exempt(env, who, flag=True):
    env["vault"].functions.setFeeExemptAccount(who, flag).transact(
        {"from": env["admin"]})


def test_exemption_defaults_off_and_is_admin_only(env):
    assert env["vault"].functions.feeExemptAccount(env["internal"]).call() is False
    with pytest.raises(TransactionFailed):
        env["vault"].functions.setFeeExemptAccount(
            env["internal"], True).transact({"from": env["stranger"]})
    _set_exempt(env, env["internal"])
    assert env["vault"].functions.feeExemptAccount(env["internal"]).call() is True


def test_exempt_assets_view_tracks_exempt_balances(env):
    _deposit_from(env, env["user"])
    _deposit_from(env, env["internal"])
    assert env["vault"].functions.feeExemptAssets().call() == 0
    _set_exempt(env, env["internal"])
    # 1:1 exchange rate pre-yield: the internal half of AUM is exempt.
    assert env["vault"].functions.feeExemptAssets().call() == 10_000
    _set_exempt(env, env["internal"], False)
    assert env["vault"].functions.feeExemptAssets().call() == 0


def test_exempt_deposit_excluded_from_management_base(env):
    _deposit_from(env, env["user"])      # 10,000 outside
    _deposit_from(env, env["internal"])  # 10,000 internal
    _set_exempt(env, env["internal"])
    _enable(env)
    env["tester"].time_travel(env["t0"] + YEAR)
    accrued = env["vault"].functions.accruedManagementFee().call()
    # 1% of the 10,000 feeable base over ~one year — NOT 1% of 20,000.
    assert 99 <= accrued <= 100
    (_, fee), _ = _harvest(env)
    assert fee == accrued
    assert env["flywheel"].functions.totalReceived().call() == fee


def test_all_exempt_accrues_zero_management_fee(env):
    _deposit_from(env, env["internal"])
    _set_exempt(env, env["internal"])
    _enable(env)
    env["tester"].time_travel(env["t0"] + YEAR)
    assert env["vault"].functions.accruedManagementFee().call() == 0
    (_, fee), _ = _harvest(env)
    assert fee == 0
    assert env["flywheel"].functions.totalReceived().call() == 0


def test_unexempting_restores_full_base(env):
    _deposit_from(env, env["user"])
    _deposit_from(env, env["internal"])
    _set_exempt(env, env["internal"])
    _set_exempt(env, env["internal"], False)
    _enable(env)
    env["tester"].time_travel(env["t0"] + YEAR)
    accrued = env["vault"].functions.accruedManagementFee().call()
    assert 198 <= accrued <= 200  # 1% of the full 20,000 again


def test_exemption_changes_nothing_while_switch_off(env):
    _deposit_from(env, env["internal"])
    _set_exempt(env, env["internal"])
    env["router"].functions.setYield(1000).transact({"from": env["admin"]})
    (yield_, fee), _ = _harvest(env)
    assert yield_ == 1000
    assert fee == 0
    assert env["vault"].functions.accruedManagementFee().call() == 0
