// SPDX-License-Identifier: MIT
pragma solidity ^0.8.27;

import {Test} from "forge-std/Test.sol";
import {SincorTaskEscrow} from "../contracts/escrow/SincorTaskEscrow.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract SlashAuthMockToken is ERC20 {
    constructor() ERC20("SINCOR", "SINCOR") {
        _mint(msg.sender, 1_000_000 * 1e18);
    }
}

/// @notice Gap 1 regression suite (keeper-exploit trace, 2026-12-25):
///         slashTask must not be callable by an uninvolved stranger once a
///         Claimed task expires. Before the fix, anyone could slash an
///         expired Claimed task and name any reporter — including
///         themselves — to collect half the agent's bond.
contract SincorTaskEscrowSlashAuthTest is Test {
    SincorTaskEscrow public escrow;
    SlashAuthMockToken public token;

    address public creator = address(0x1);
    address public agent = address(0x2);
    address public treasury = address(0x3);
    address public reporter = address(0x4);
    address public adjudicator = address(0x5);
    address public stranger = address(0x6);

    uint256 constant REWARD = 100 * 1e18;
    uint256 constant BOND = 10 * 1e18;

    function setUp() public {
        token = new SlashAuthMockToken();
        escrow = new SincorTaskEscrow(address(token), treasury);

        token.transfer(creator, 10_000 * 1e18);
        token.transfer(agent, 10_000 * 1e18);

        vm.prank(creator);
        token.approve(address(escrow), type(uint256).max);

        vm.prank(agent);
        token.approve(address(escrow), type(uint256).max);
    }

    function _createAndClaim() internal returns (uint256 taskId) {
        vm.prank(creator);
        taskId = escrow.createTask(REWARD, BOND, 1 days);
        vm.prank(agent);
        escrow.claimTask(taskId);
    }

    function _status(uint256 taskId) internal view returns (SincorTaskEscrow.TaskStatus) {
        (,,,,, SincorTaskEscrow.TaskStatus status,) = escrow.tasks(taskId);
        return status;
    }

    // (a) A stranger cannot slash an expired Claimed task.
    function test_StrangerCannotSlashExpiredClaimedTask() public {
        uint256 taskId = _createAndClaim();
        vm.warp(block.timestamp + 1 days + 1);

        vm.prank(stranger);
        vm.expectRevert();
        escrow.slashTask(taskId, reporter);

        // Nothing moved and the task is still Claimed.
        assertEq(uint256(_status(taskId)), uint256(SincorTaskEscrow.TaskStatus.Claimed));
        assertEq(token.balanceOf(reporter), 0);
        assertEq(token.balanceOf(address(escrow)), REWARD + BOND);
    }

    // (b) A stranger cannot slash naming THEMSELVES as reporter to harvest
    //     half the bond.
    function test_StrangerCannotSlashNamingSelfAsReporter() public {
        uint256 taskId = _createAndClaim();
        vm.warp(block.timestamp + 1 days + 1);

        vm.prank(stranger);
        vm.expectRevert();
        escrow.slashTask(taskId, stranger);

        assertEq(token.balanceOf(stranger), 0);
        assertEq(uint256(_status(taskId)), uint256(SincorTaskEscrow.TaskStatus.Claimed));
        assertEq(token.balanceOf(address(escrow)), REWARD + BOND);
    }

    // (c, creator leg) The creator's adjudicated slash after expiry keeps
    //     the exact legacy fund split: reward back to creator, bond halved
    //     between reporter and treasury.
    function test_CreatorSlashAfterExpirySplitsExactly() public {
        uint256 taskId = _createAndClaim();
        uint256 creatorBefore = token.balanceOf(creator);

        vm.warp(block.timestamp + 1 days + 1);
        vm.prank(creator);
        escrow.slashTask(taskId, reporter);

        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
        assertEq(token.balanceOf(reporter), BOND / 2);
        assertEq(token.balanceOf(treasury), BOND - BOND / 2);
        assertEq(token.balanceOf(address(escrow)), 0);
        assertEq(uint256(_status(taskId)), uint256(SincorTaskEscrow.TaskStatus.Slashed));
    }

    // (d1) Non-expired Claimed task: a stranger's slash reverts exactly as
    //      before the fix.
    function test_SlashNonExpiredByStrangerRevertsAsBefore() public {
        uint256 taskId = _createAndClaim();

        vm.prank(stranger);
        vm.expectRevert("Slash condition not met");
        escrow.slashTask(taskId, reporter);
    }

    // (d2) Non-Claimed tasks: slash reverts exactly as before the fix.
    function test_SlashNonClaimedRevertsAsBefore() public {
        // Unassigned task.
        vm.prank(creator);
        uint256 unassignedId = escrow.createTask(REWARD, BOND, 1 days);
        vm.prank(creator);
        vm.expectRevert("Task not active");
        escrow.slashTask(unassignedId, reporter);

        // Verified (completed) task.
        uint256 taskId = _createAndClaim();
        vm.prank(creator);
        escrow.completeTask(taskId);
        vm.prank(creator);
        vm.expectRevert("Task not active");
        escrow.slashTask(taskId, reporter);
    }

    // (d3) Zero reporter still reverts as before for an authorized caller.
    function test_SlashRevertsOnZeroReporterForCreator() public {
        uint256 taskId = _createAndClaim();
        vm.warp(block.timestamp + 1 days + 1);
        vm.prank(creator);
        vm.expectRevert("Invalid reporter");
        escrow.slashTask(taskId, address(0));
    }

    // ── Adjudicator role (the fix's authorized path) ─────────────────

    // The deployer starts as adjudicator and can rotate the role.
    function test_DeployerIsInitialAdjudicatorAndCanRotate() public {
        assertEq(escrow.adjudicator(), address(this));
        escrow.setAdjudicator(adjudicator);
        assertEq(escrow.adjudicator(), adjudicator);
    }

    // Only the sitting adjudicator may rotate the role.
    function test_StrangerCannotSetAdjudicator() public {
        vm.prank(stranger);
        vm.expectRevert(SincorTaskEscrow.Unauthorized.selector);
        escrow.setAdjudicator(stranger);
    }

    function test_SetAdjudicatorRevertsOnZeroAddress() public {
        vm.expectRevert("Invalid adjudicator");
        escrow.setAdjudicator(address(0));
    }

    // (c, adjudicator leg) After rotation, the adjudicator slashes an
    //     expired Claimed task with the exact legacy fund split.
    function test_AdjudicatorSlashAfterExpirySplitsExactly() public {
        escrow.setAdjudicator(adjudicator);
        uint256 taskId = _createAndClaim();
        uint256 creatorBefore = token.balanceOf(creator);

        vm.warp(block.timestamp + 1 days + 1);
        vm.prank(adjudicator);
        escrow.slashTask(taskId, reporter);

        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
        assertEq(token.balanceOf(reporter), BOND / 2);
        assertEq(token.balanceOf(treasury), BOND - BOND / 2);
        assertEq(token.balanceOf(address(escrow)), 0);
        assertEq(uint256(_status(taskId)), uint256(SincorTaskEscrow.TaskStatus.Slashed));
    }

    // (a, specific) The stranger's post-expiry slash reverts with the
    //     family's Unauthorized() error.
    function test_StrangerSlashRevertsUnauthorized() public {
        uint256 taskId = _createAndClaim();
        vm.warp(block.timestamp + 1 days + 1);

        vm.prank(stranger);
        vm.expectRevert(SincorTaskEscrow.Unauthorized.selector);
        escrow.slashTask(taskId, reporter);
    }

    // Once rotated out, the previous adjudicator loses slash authority.
    function test_RotatedOutAdjudicatorCannotSlash() public {
        escrow.setAdjudicator(adjudicator);
        uint256 taskId = _createAndClaim();
        vm.warp(block.timestamp + 1 days + 1);

        // Test contract was the initial adjudicator; it is neither the
        // sitting adjudicator nor the task creator now.
        vm.expectRevert(SincorTaskEscrow.Unauthorized.selector);
        escrow.slashTask(taskId, reporter);
    }

    // The adjudicator is still bound by the legacy slash condition: no
    // pre-expiry slash for a non-creator, exactly as before the fix.
    function test_AdjudicatorCannotSlashBeforeExpiry() public {
        escrow.setAdjudicator(adjudicator);
        uint256 taskId = _createAndClaim();

        vm.prank(adjudicator);
        vm.expectRevert("Slash condition not met");
        escrow.slashTask(taskId, reporter);
    }

    // The adjudicator naming a zero reporter reverts as before.
    function test_AdjudicatorSlashRevertsOnZeroReporter() public {
        escrow.setAdjudicator(adjudicator);
        uint256 taskId = _createAndClaim();
        vm.warp(block.timestamp + 1 days + 1);

        vm.prank(adjudicator);
        vm.expectRevert("Invalid reporter");
        escrow.slashTask(taskId, address(0));
    }
}
