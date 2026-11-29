// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

interface IERC20Minimal {
    function transfer(address to, uint256 value) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
}

/// @title SealPrizeVesting — the "Break the SEAL" prize lock
/// @notice Holds the 25,000 AXM prize and releases it to the adjudicated
///         winner on the schedule published in rules.md:
///
///           - The lock clock starts when validity is CONFIRMED (the
///             `beginVesting` call), never before — the 14-day
///             verification window runs first, outside this contract.
///           - 90-day cliff: nothing is releasable before start + 90 days.
///           - Then linear unlocks over 12 months total, fully unlocked
///             at month 12. The linear formula mirrors the repo's one
///             existing vesting pattern, CreatorTokenFactory's
///             CreatorToken.vestedAmount():
///                 vested = total * elapsed / duration
///             Under that formula each 30-day month adds exactly
///             total/12 — equal monthly installments, accruing linearly
///             rather than in discrete monthly steps (documented choice;
///             rules.md's implementation note promises this pattern).
///             Constants use 30-day months: CLIFF = 90 days,
///             DURATION = 360 days, so the math is exact at every month
///             boundary (e.g. at the cliff, exactly total/4 is vested).
///
///         ROLES — deliberately minimal:
///           - `operator`: the only address that can begin vesting or
///             reclaim the un-started allocation. Set ONCE by the founder
///             after deployment (`setOperator`), so deployment order is
///             not circular: deploy vesting, deploy vault, set the vault
///             as operator.
///           - beneficiary: set by beginVesting; the only address funds
///             can ever be released TO.
///           - The founder has NO direct function on this contract once
///             the operator is set. There is no admin withdrawal, no
///             pause, no upgrade path.
///
///         REVOCATION — stated honestly:
///           The founder can recover the allocation only BEFORE a valid
///           claim latches, and this contract enforces the half it can
///           see: `reclaimTo` reverts forever once vesting has begun.
///           In the automatic wiring (operator == SealChallengeVault,
///           same chain) the vault adds the other half: its
///           reclaimPrize() reverts while a claim is pending or
///           confirmed, so pre-latch is enforced end-to-end in code.
///           In the cross-chain prize wiring (vesting deployed where the
///           real AXM lives; operator == audit committee) the vault
///           cannot gate this contract — no contract can read another
///           chain's state — so the pre-latch limit there rests on
///           committee custody of the operator key plus the public
///           ChallengeBroken event and the committee's published
///           receipts. That is the same committee trust the rules
///           already place in adjudication; it is named here, not hidden.
///
///         FUNDING: the founder allocates by an ordinary ERC-20 transfer
///         of exactly 25,000 AXM to this contract before launch.
///         `beginVesting` snapshots the balance as `totalPrize`; tokens
///         sent after vesting begins are NOT part of the prize and are
///         not releasable — allocate once, exactly (see the ceremony
///         runbook).
contract SealPrizeVesting {
    IERC20Minimal public immutable token; // AXM
    address public immutable founder;
    address public operator;

    uint256 public constant CLIFF = 90 days;
    uint256 public constant VESTING_DURATION = 360 days; // 12 x 30-day months

    bool public begun;
    address public beneficiary;
    uint256 public totalPrize;
    uint256 public startTime;
    uint256 public released;

    event OperatorSet(address indexed operator);
    event VestingBegun(address indexed beneficiary, uint256 totalPrize, uint256 startTime);
    event Released(address indexed beneficiary, uint256 amount);
    event PrizeReclaimed(address indexed to, uint256 amount);

    error NotFounder();
    error NotOperator();
    error OperatorAlreadySet();
    error AlreadyBegun();
    error NotBegun();
    error NothingReleasable();
    error ZeroBeneficiary();
    error EmptyPrize();
    error TransferFailed();
    error Reentrant();

    uint256 private _lock = 1;

    modifier nonReentrant() {
        if (_lock != 1) revert Reentrant();
        _lock = 2;
        _;
        _lock = 1;
    }

    constructor(address token_, address founder_) {
        token = IERC20Minimal(token_);
        founder = founder_;
    }

    /// @notice Set the operator exactly once. In the automatic wiring
    ///         this is the SealChallengeVault; in the cross-chain prize
    ///         wiring it is the audit committee address.
    function setOperator(address operator_) external {
        if (msg.sender != founder) revert NotFounder();
        if (operator != address(0)) revert OperatorAlreadySet();
        operator = operator_;
        emit OperatorSet(operator_);
    }

    /// @notice Start the lock for the adjudicated winner. Snapshots the
    ///         contract's token balance as the prize and starts the
    ///         cliff/vesting clock NOW (confirmation time).
    function beginVesting(address beneficiary_) external {
        if (msg.sender != operator) revert NotOperator();
        if (begun) revert AlreadyBegun();
        if (beneficiary_ == address(0)) revert ZeroBeneficiary();
        uint256 bal = token.balanceOf(address(this));
        if (bal == 0) revert EmptyPrize();
        begun = true;
        beneficiary = beneficiary_;
        totalPrize = bal;
        startTime = block.timestamp;
        emit VestingBegun(beneficiary_, bal, block.timestamp);
    }

    /// @notice Vested amount at the current time, following
    ///         CreatorToken.vestedAmount()'s linear formula with the
    ///         90-day cliff gated in front of it.
    function vestedAmount() public view returns (uint256) {
        if (!begun) return 0;
        uint256 elapsed = block.timestamp - startTime;
        if (elapsed < CLIFF) return 0;
        if (elapsed >= VESTING_DURATION) return totalPrize;
        return (totalPrize * elapsed) / VESTING_DURATION;
    }

    function releasable() public view returns (uint256) {
        return vestedAmount() - released;
    }

    /// @notice Release the currently vested amount. Anyone may trigger
    ///         the call; funds can only ever go to the beneficiary, so
    ///         a third-party trigger cannot divert anything.
    function release() external nonReentrant returns (uint256 amount) {
        if (!begun) revert NotBegun();
        amount = releasable();
        if (amount == 0) revert NothingReleasable();
        released += amount;
        if (!token.transfer(beneficiary, amount)) revert TransferFailed();
        emit Released(beneficiary, amount);
    }

    /// @notice Return the full allocation to `to` (the founder). Only
    ///         the operator, and only before vesting has begun — after
    ///         beginVesting this reverts forever; the winner's schedule
    ///         cannot be revoked.
    function reclaimTo(address to) external nonReentrant returns (uint256 amount) {
        if (msg.sender != operator) revert NotOperator();
        if (begun) revert AlreadyBegun();
        amount = token.balanceOf(address(this));
        if (amount > 0) {
            if (!token.transfer(to, amount)) revert TransferFailed();
        }
        emit PrizeReclaimed(to, amount);
    }
}
