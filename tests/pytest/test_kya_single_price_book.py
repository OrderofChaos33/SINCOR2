"""Regression: one KYA price book (founder decision 2026-12-06).

PRICE_BOOK in sincor2.kya.pricing is the single source of truth for the
KYA verify fee and minimum stake. Both registry modules — canonical
sincor2.kya.registry and legacy sincor2.kya_registry — must derive
their VERIFY_FEE_WEI / MIN_STAKE_WEI from it. Before this fix both
hardcoded 2 AXM / 10 AXM against the book's 25 AXM / 50 AXM (the
two-price contradiction recorded in docs/KYA_SPEC.md). TOA decision
2026-12-10 resolved the values question: the book was repriced DOWN
to the live operational values (2 AXM fee, 10 AXM stake) rather than
raising the registries to 25 / 50. The value pins below pin 2 and 10
explicitly, so a silent change to either number fails here.

The AST scan below is the anti-regression core: it fails if either
registry ever assigns these constants from anything other than a call
to the pricing helpers — including a "correct-looking" hardcoded
2 * 10**18 literal, which would silently fork the price again the
next time the book changes.
"""
from __future__ import annotations

import ast
import json
import os
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("SINCOR_DATA_DIR", tempfile.mkdtemp(prefix="kya_price_book_"))

from sincor2 import kya_registry as legacy_registry
from sincor2.kya import registry as canonical_registry
from sincor2.kya.pricing import PRICE_BOOK, kya_min_stake_wei, kya_verify_fee_wei
from sincor2.kya.registry import KYARegistry

AXM_WEI = 10**18
SRC = Path(__file__).resolve().parents[2] / "src" / "sincor2"
W1 = "0x1111111111111111111111111111111111111111"


def test_price_book_holds_the_decided_values():
    assert PRICE_BOOK["kya_verify"]["axm"] == 2
    assert PRICE_BOOK["kya_verify"]["stake_axm_min"] == 10


def test_helpers_derive_from_price_book():
    assert kya_verify_fee_wei() == PRICE_BOOK["kya_verify"]["axm"] * AXM_WEI
    assert kya_min_stake_wei() == PRICE_BOOK["kya_verify"]["stake_axm_min"] * AXM_WEI


def test_canonical_registry_uses_price_book():
    assert canonical_registry.VERIFY_FEE_WEI == kya_verify_fee_wei() == 2 * AXM_WEI
    assert canonical_registry.MIN_STAKE_WEI == kya_min_stake_wei() == 10 * AXM_WEI


def test_legacy_registry_uses_price_book():
    assert legacy_registry.VERIFY_FEE_WEI == kya_verify_fee_wei() == 2 * AXM_WEI
    assert legacy_registry.MIN_STAKE_WEI == kya_min_stake_wei() == 10 * AXM_WEI


def test_both_registries_agree_on_price():
    assert canonical_registry.VERIFY_FEE_WEI == legacy_registry.VERIFY_FEE_WEI
    assert canonical_registry.MIN_STAKE_WEI == legacy_registry.MIN_STAKE_WEI


def test_underwriting_verify_fee_comes_from_price_book():
    # The underwriting engine charges the same KYA verify fee; it must
    # take it from the book, never from an independent copy (cycle-2
    # review LOW-1: engine defaults + config/underwriting_fees.json
    # each hardcoded 2, outside the drift test's reach).
    from sincor2.underwriting import engine as uw_engine

    assert uw_engine.VERIFY_FEE_AXM == PRICE_BOOK["kya_verify"]["axm"] == 2
    cfg_path = (
        Path(__file__).resolve().parents[2]
        / "config"
        / "underwriting_fees.json"
    )
    cfg = json.loads(cfg_path.read_text())
    assert "verify_fee_axm" not in cfg


def test_underwriting_fee_config_cannot_desync_from_book(tmp_path, monkeypatch):
    # Even if a verify_fee_axm key reappears in the fee config, the
    # loader must override it with the book value.
    from sincor2.underwriting import engine as uw_engine

    fake = tmp_path / "underwriting_fees.json"
    fake.write_text(json.dumps({"verify_fee_axm": 999}))
    monkeypatch.setattr(uw_engine, "_fee_config_path", lambda: fake)
    assert uw_engine._load_fee_config()["verify_fee_axm"] == 2


def test_legacy_snapshot_surfaces_price_book_values():
    snap = legacy_registry.snapshot()
    assert snap["verify_fee_wei"] == str(2 * AXM_WEI)
    assert snap["min_stake_wei"] == str(10 * AXM_WEI)


def _module_level_assignment(path: Path, name: str) -> ast.expr:
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
    raise AssertionError(f"{name} is not assigned at module level in {path}")


@pytest.mark.parametrize("rel", ["kya/registry.py", "kya_registry.py"])
@pytest.mark.parametrize(
    "name,helper",
    [
        ("VERIFY_FEE_WEI", "kya_verify_fee_wei"),
        ("MIN_STAKE_WEI", "kya_min_stake_wei"),
    ],
)
def test_no_hardcoded_price_in_registries(rel, name, helper):
    expr = _module_level_assignment(SRC / rel, name)
    assert isinstance(expr, ast.Call), (
        f"{rel}: {name} must be derived by calling a sincor2.kya.pricing "
        f"helper, got assignment: {ast.dump(expr)}"
    )
    func = expr.func
    assert isinstance(func, ast.Name) and func.id == helper, (
        f"{rel}: {name} must call {helper} specifically, "
        f"got: {ast.dump(expr)}"
    )


def test_legacy_module_is_marked_legacy():
    assert legacy_registry.LEGACY is True
    assert legacy_registry.CANONICAL_REGISTRY_MODULE == "sincor2.kya.registry"
    assert "LEGACY" in (legacy_registry.__doc__ or "")


def _fresh_registry() -> KYARegistry:
    os.environ["SINCOR_DATA_DIR"] = tempfile.mkdtemp(prefix="kya_price_book_one_")
    return KYARegistry()


def test_verify_charges_the_book_minimum_stake():
    reg = _fresh_registry()
    listed = reg.list_agent({"agent_id": "bot-price", "wallet": W1})
    reg.bind("bot-price", W1)
    # One wei below the book minimum: verification must refuse.
    reg.apply_stake(listed["kya_id"], str(kya_min_stake_wei() - 1), "0xstake")
    with pytest.raises(PermissionError):
        reg.verify(listed["kya_id"])
    # Exactly the book minimum: verification succeeds.
    reg.apply_stake(listed["kya_id"], str(kya_min_stake_wei()), "0xstake")
    verified = reg.verify(listed["kya_id"])
    assert verified["verified"] is True
    assert verified["status"] == "verified"
