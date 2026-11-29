// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @notice Minimal ERC-20 surface the vault needs (prize token moves happen
///         inside SealPrizeVesting; the vault itself never holds tokens).
interface ISealPrizeToken {
    function transferFrom(address from, address to, uint256 value) external returns (bool);
    function transfer(address to, uint256 value) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
}

/// @notice The slice of SincorSettlementHub the vault interacts with.
///         The SealAuthorization struct MUST match
///         contracts/modules/SincorSettlementHub.sol field-for-field so the
///         ABI encoding (and therefore the EIP-712 struct hash) is identical.
interface ISealHub {
    struct SealAuthorization {
        bytes32 taskId;
        address buyer;
        address provider;
        uint256 amount;
        bytes32 expectedSchemaHash;
        bytes32 sigilCommitment;
        uint256 deadline;
        uint256 nonce;
    }

    function verifyAndSettleSeal(
        SealAuthorization calldata seal,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external returns (bool);

    function DOMAIN_SEPARATOR() external view returns (bytes32);
    function SEAL_TYPEHASH() external view returns (bytes32);
    function nonces(address buyer) external view returns (uint256);

    /// @notice True iff the Hub has recorded `expectedSigil` as the
    ///         verified SIGIL commitment for `taskId` — i.e. a settlement
    ///         carrying that commitment actually executed on the Hub.
    function isTaskVerified(bytes32 taskId, bytes32 expectedSigil) external view returns (bool);
}

/// @notice The slice of SealPrizeVesting the vault drives in the automatic
///         (same-chain) wiring, where the vault is the vesting contract's
///         `operator`.
interface ISealPrizeVesting {
    function beginVesting(address beneficiary_) external;
    function reclaimTo(address to) external returns (uint256);
    function begun() external view returns (bool);
}

/// @title SealChallengeVault — "Break the SEAL" challenge latch
/// @notice Designates the challenge signer and the prize, and latches the
///         first accepted SEAL forgery against that signer.
///
///         THE CLAIM (rules.md): nobody can get a SEAL envelope accepted
///         for a signer who never signed it. The designated challenge
///         signer's key is NEVER used to sign a SEAL envelope (it is used
///         only for deployment setup: receiving test USDC and approving
///         the Hub, so that a forgery — if one ever verifies — can
///         actually settle). Any envelope the Hub accepts naming that
///         signer as `buyer` is therefore, by construction, a forgery.
///
///         WIN PATHS (both end in the same ClaimPending state):
///         1. Automatic / trustless: `attempt()` relays the envelope to
///            the Hub in the same transaction. If the Hub accepts it and
///            the buyer is the challenge signer, the win latches in that
///            same transaction and `ChallengeBroken` is emitted. Nobody
///            at SINCOR can un-see it or quietly decline it.
///         2. Adjudicated: the Hub can also be called directly, bypassing
///            this vault (an ERC-20 approval cannot restrict callers).
///            A direct-Hub `SealSettled` is, per rules.md, the same
///            on-chain fact and makes its provider the presumptive
///            winner. Contracts cannot read event logs, so this path is
///            latched by `adjudicateWin()`, callable ONLY by the audit
///            committee (guardian), emitting the same `ChallengeBroken`
///            event publicly. This path is EVIDENCE-BOUND (lane A
///            re-check fix): the committee must present the full
///            envelope and its signature, and the vault verifies them
///            against the Hub on-chain — the recomputed EIP-712 digest
///            must equal the claimed hash, the signature must recover
///            to the challenge signer, and the Hub must record the
///            envelope's SIGIL commitment as verified for its taskId.
///            The winner is the envelope's signed `provider`, derived
///            from the evidence, never a free parameter: a win that
///            never settled on the Hub cannot be latched. The
///            committee's published receipt (rules.md) remains the
///            accountability layer on top of that proof.
///
///         STATE MACHINE:
///           Open --(accepted forgery / adjudication)--> ClaimPending
///           ClaimPending --(guardian confirmWin, after the 14-day
///           verification window)--> Broken (terminal; vesting begins)
///           ClaimPending --(guardian voidWin)--> Open (a void claim
///           awards nothing and does NOT end the challenge — rules.md)
///           Open --(deadline passes, anyone calls endChallenge)--> Ended
///           Open --(cancel: guardian at any time; founder ONLY after
///           the challenge deadline)--> Cancelled
///
///         PRIZE CUSTODY: the 25,000 AXM sits in SealPrizeVesting, not
///         here. The founder can reclaim the allocation ONLY while no
///         valid claim stands latched AND the challenge is no longer
///         live: in state Ended or Cancelled, or in state Open after
///         the challenge deadline has passed. While the challenge is
///         live (Open, before the deadline) the allocation is
///         committed and `reclaimPrize()` reverts — the founder alone
///         cannot pull the prize out from under a running challenge,
///         the same gate `cancel()` carries (lane A re-check fix).
///         While ClaimPending or Broken, `reclaimPrize()` reverts —
///         the prize is locked behind the committee's ruling the moment
///         a claim latches, and behind the winner forever once confirmed.
///
///         PAUSE: pause is a PUBLIC on-chain action (rules.md end
///         condition 3, "safety stop") and emits an event. It blocks new
///         attempts and adjudications. It deliberately does NOT block
///         confirmWin/voidWin — adjudication of an already-latched claim
///         must be able to resolve during a safety stop.
contract SealChallengeVault {
    // ---- configuration (set once at deployment) ----
    ISealHub public immutable hub;
    address public immutable challengeSigner;
    address public immutable guardian; // audit committee
    address public immutable founder;
    uint256 public immutable challengeDeadline;
    ISealPrizeVesting public vesting; // optional same-chain prize lock

    /// @notice The 14-day verification window from rules.md. The lock
    ///         clock (vesting) starts only when validity is CONFIRMED,
    ///         never before, and confirmation cannot happen early.
    uint256 public constant VERIFICATION_WINDOW = 14 days;

    enum State {
        Open,
        ClaimPending,
        Broken,
        Ended,
        Cancelled
    }

    State public state;
    bool public paused;

    // ---- latched claim (meaningful only in ClaimPending / Broken) ----
    address public winner;
    bytes32 public winTaskId;
    bytes32 public winEnvelopeHash;
    uint256 public claimTime;

    // ---- events ----
    /// @notice The win latch. Consumed by the live feed (feed-spec.md).
    event ChallengeBroken(address indexed winner, bytes32 indexed taskId, bytes32 envelopeHash);
    event WinAdjudicated(bytes32 indexed taskId, bytes32 envelopeHash);
    event WinConfirmed(address indexed winner, bytes32 indexed taskId);
    event ClaimVoided(address indexed winner, bytes32 indexed taskId, bytes32 receiptHash);
    event ChallengePaused(address indexed by);
    event ChallengeUnpaused(address indexed by);
    event ChallengeCancelled(address indexed by);
    event ChallengeEnded(address indexed by);
    event PrizeReclaimed(address indexed to, uint256 amount);

    // ---- errors ----
    error NotFounder();
    error NotGuardian();
    error NotAuthorized();
    error ChallengePausedError();
    error ChallengeNotOpen();
    error ChallengeAlreadyBroken();
    error NoClaimPending();
    error VerificationWindowOpen();
    error NotChallengeEnvelope();
    error ZeroProvider();
    error PrizeLockedByClaim();
    error ClaimPendingMustBeAdjudicated();
    error DeadlineNotReached();
    error ChallengeDeadlinePassed();
    error EnvelopeHashMismatch();
    error InvalidEnvelopeSignature();
    error EnvelopeNotSettledOnHub();
    error CancelBlockedBeforeDeadline();
    error ReclaimBlockedBeforeDeadline();
    error VestingAlreadyBegun();
    error Reentrant();

    modifier onlyFounder() {
        if (msg.sender != founder) revert NotFounder();
        _;
    }

    modifier onlyGuardian() {
        if (msg.sender != guardian) revert NotGuardian();
        _;
    }

    modifier onlyFounderOrGuardian() {
        if (msg.sender != founder && msg.sender != guardian) revert NotAuthorized();
        _;
    }

    modifier whenNotPaused() {
        if (paused) revert ChallengePausedError();
        _;
    }

    // Hand-rolled reentrancy guard (repo contracts are self-contained for
    // bare solc; no imports). attempt() makes an external call into the
    // Hub, which calls transferFrom on an ERC-20 — a hostile token could
    // try to re-enter and double-latch. The latch state is only written
    // after the Hub returns, so the mutex is what stands in front of it.
    uint256 private _lock = 1;

    modifier nonReentrant() {
        if (_lock != 1) revert Reentrant();
        _lock = 2;
        _;
        _lock = 1;
    }

    /// @param hub_             SincorSettlementHub (the SEAL verifier).
    /// @param challengeSigner_ The designated buyer whose key never signs
    ///                         a SEAL envelope.
    /// @param guardian_        Audit committee address (adjudication).
    /// @param founder_         Founder address (pause/cancel/reclaim).
    /// @param challengeDeadline_ Unix time the challenge closes.
    /// @param vesting_         SealPrizeVesting for the automatic wiring,
    ///                         or address(0) if the prize lock lives on
    ///                         another chain and is started by the
    ///                         committee under its published receipt
    ///                         (see SealPrizeVesting header).
    constructor(
        address hub_,
        address challengeSigner_,
        address guardian_,
        address founder_,
        uint256 challengeDeadline_,
        address vesting_
    ) {
        hub = ISealHub(hub_);
        challengeSigner = challengeSigner_;
        guardian = guardian_;
        founder = founder_;
        challengeDeadline = challengeDeadline_;
        vesting = ISealPrizeVesting(vesting_);
        state = State.Open;
    }

    // ------------------------------------------------------------------
    // Attempts
    // ------------------------------------------------------------------

    /// @notice Relay a SEAL envelope to the Hub. If the Hub accepts it
    ///         and it names the challenge signer as buyer, the win
    ///         latches in this same transaction.
    /// @dev    Reverts bubble up from the Hub unchanged (SealExpired,
    ///         InvalidNonce, InvalidSealSignature, SigilCommitmentZero,
    ///         SealAmountZero) — a rejected attempt is a reverted tx,
    ///         which is exactly what the feed displays. Envelopes naming
    ///         any other buyer revert NotChallengeEnvelope: this vault is
    ///         the challenge entrypoint, not a general settlement relay.
    function attempt(
        ISealHub.SealAuthorization calldata seal,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external nonReentrant whenNotPaused returns (bool) {
        if (state == State.Broken) revert ChallengeAlreadyBroken();
        if (state != State.Open && state != State.ClaimPending) revert ChallengeNotOpen();
        if (block.timestamp > challengeDeadline) revert ChallengeNotOpen();
        if (seal.buyer != challengeSigner) revert NotChallengeEnvelope();

        // The Hub reverts on any invalid envelope; success here means the
        // verifier ACCEPTED an envelope for a signer who never signed.
        hub.verifyAndSettleSeal(seal, v, r, s);

        // Latch only the FIRST accepted forgery. While a claim is pending
        // review (or the challenge is broken), further accepted envelopes
        // still settle on the Hub but cannot jump the queue (rules.md).
        if (state == State.Open) {
            if (seal.provider == address(0)) revert ZeroProvider();
            _latch(seal.provider, seal.taskId, _envelopeDigest(seal));
        }
        return true;
    }

    /// @notice Latch a win proven by a direct-Hub `SealSettled` (the
    ///         bypass path — see header). Guardian (audit committee)
    ///         only; public; emits the same ChallengeBroken event so the
    ///         feed and status banner treat both paths identically.
    /// @dev    EVIDENCE-BOUND (lane A re-check fix — previously this
    ///         latched any guardian-supplied (winner, taskId, hash)
    ///         with no verification at all, so a single guardian key
    ///         could fabricate a win from nothing and take the prize).
    ///         The caller must now present the full envelope and its
    ///         signature, and every element of the claimed win is
    ///         checked against on-chain evidence:
    ///           - the envelope names the challenge signer as `buyer`
    ///             (the same test `attempt()` applies);
    ///           - the EIP-712 digest recomputed from the envelope
    ///             against the Hub's domain separator equals the
    ///             claimed `envelopeHash`;
    ///           - the signature recovers to the challenge signer over
    ///             that digest — the envelope is in the exact form the
    ///             Hub accepts, so it cannot be re-pointed at a
    ///             different provider after the fact;
    ///           - the Hub records this envelope's SIGIL commitment as
    ///             verified for its taskId (`isTaskVerified`), i.e. a
    ///             settlement carrying this envelope actually executed.
    ///         The winner is the envelope's signed `provider` — derived
    ///         from the evidence, never a free parameter. No win may be
    ///         latched after the challenge deadline (a late latch would
    ///         block the published deadline end condition).
    function adjudicateWin(
        ISealHub.SealAuthorization calldata seal,
        bytes32 envelopeHash,
        uint8 v,
        bytes32 r,
        bytes32 s
    ) external onlyGuardian whenNotPaused {
        if (state == State.Broken) revert ChallengeAlreadyBroken();
        if (state != State.Open) revert ChallengeNotOpen();
        if (block.timestamp > challengeDeadline) revert ChallengeDeadlinePassed();
        if (seal.buyer != challengeSigner) revert NotChallengeEnvelope();
        if (seal.provider == address(0)) revert ZeroProvider();
        bytes32 digest = _envelopeDigest(seal);
        if (digest != envelopeHash) revert EnvelopeHashMismatch();
        address recovered = ecrecover(digest, v, r, s);
        if (recovered == address(0) || recovered != challengeSigner) {
            revert InvalidEnvelopeSignature();
        }
        if (!hub.isTaskVerified(seal.taskId, seal.sigilCommitment)) {
            revert EnvelopeNotSettledOnHub();
        }
        _latch(seal.provider, seal.taskId, envelopeHash);
        emit WinAdjudicated(seal.taskId, envelopeHash);
    }

    function _latch(address winner_, bytes32 taskId, bytes32 envelopeHash) internal {
        state = State.ClaimPending;
        winner = winner_;
        winTaskId = taskId;
        winEnvelopeHash = envelopeHash;
        claimTime = block.timestamp;
        emit ChallengeBroken(winner_, taskId, envelopeHash);
    }

    /// @dev The EIP-712 signing digest of the envelope, computed from the
    ///      Hub's own DOMAIN_SEPARATOR and SEAL_TYPEHASH — the exact
    ///      bytes a signer would have had to sign.
    function _envelopeDigest(ISealHub.SealAuthorization calldata seal) internal view returns (bytes32) {
        bytes32 structHash = keccak256(
            abi.encode(
                hub.SEAL_TYPEHASH(),
                seal.taskId,
                seal.buyer,
                seal.provider,
                seal.amount,
                seal.expectedSchemaHash,
                seal.sigilCommitment,
                seal.deadline,
                seal.nonce
            )
        );
        return keccak256(abi.encodePacked("\x19\x01", hub.DOMAIN_SEPARATOR(), structHash));
    }

    // ------------------------------------------------------------------
    // Adjudication (audit committee)
    // ------------------------------------------------------------------

    /// @notice Confirm the latched claim valid. Only after the full
    ///         14-day verification window has run. Starts the prize
    ///         vesting clock for the winner (automatic wiring) — the
    ///         lock starts at confirmation, per rules.md.
    function confirmWin() external onlyGuardian {
        if (state != State.ClaimPending) revert NoClaimPending();
        if (block.timestamp < claimTime + VERIFICATION_WINDOW) revert VerificationWindowOpen();
        state = State.Broken;
        emit WinConfirmed(winner, winTaskId);
        if (address(vesting) != address(0)) {
            vesting.beginVesting(winner);
        }
    }

    /// @notice Rule the latched claim void (out-of-scope vector,
    ///         collusion, rule violation). Awards nothing and does NOT
    ///         end the challenge: the latch clears and the challenge
    ///         reopens. `receiptHash` binds the ruling to the
    ///         committee's published receipt (rules.md).
    function voidWin(bytes32 receiptHash) external onlyGuardian {
        if (state != State.ClaimPending) revert NoClaimPending();
        address w = winner;
        bytes32 t = winTaskId;
        state = State.Open;
        winner = address(0);
        winTaskId = bytes32(0);
        winEnvelopeHash = bytes32(0);
        claimTime = 0;
        emit ClaimVoided(w, t, receiptHash);
    }

    // ------------------------------------------------------------------
    // Safety stop / end conditions (all public on-chain actions)
    // ------------------------------------------------------------------

    function pause() external onlyFounderOrGuardian {
        paused = true;
        emit ChallengePaused(msg.sender);
    }

    function unpause() external onlyFounderOrGuardian {
        paused = false;
        emit ChallengeUnpaused(msg.sender);
    }

    /// @notice Terminal safety stop. Attempts and adjudications stop
    ///         permanently; the prize allocation becomes reclaimable.
    /// @dev    Deliberately NOT available while a claim is pending: a
    ///         latched claim must be adjudicated (confirmed or voided
    ///         by the committee, in public) before the challenge can be
    ///         cancelled — otherwise cancel would be a founder dodge
    ///         around a presumptive winner, which rules.md forbids in
    ///         spirit ("nobody can quietly decline" a latched win).
    ///         GATED (lane A re-check fix): the founder alone cannot
    ///         kill a live challenge. Before the challenge deadline,
    ///         cancel is the guardian's call alone (the audit
    ///         committee, a multisig at deployment); the founder may
    ///         cancel only once the deadline has passed, when the
    ///         challenge is over either way.
    function cancel() external onlyFounderOrGuardian {
        if (state == State.Broken) revert ChallengeAlreadyBroken();
        if (state == State.ClaimPending) revert ClaimPendingMustBeAdjudicated();
        if (msg.sender != guardian && block.timestamp <= challengeDeadline) {
            revert CancelBlockedBeforeDeadline();
        }
        state = State.Cancelled;
        winner = address(0);
        winTaskId = bytes32(0);
        winEnvelopeHash = bytes32(0);
        claimTime = 0;
        emit ChallengeCancelled(msg.sender);
    }

    /// @notice Close the challenge at its deadline with no standing
    ///         claim. Anyone may call this once the deadline has passed.
    function endChallenge() external {
        if (state != State.Open) revert ChallengeNotOpen();
        if (block.timestamp <= challengeDeadline) revert DeadlineNotReached();
        state = State.Ended;
        emit ChallengeEnded(msg.sender);
    }

    // ------------------------------------------------------------------
    // Prize reclaim (founder) — only while no valid claim stands
    // ------------------------------------------------------------------

    /// @notice Withdraw the prize allocation back to the founder.
    /// @dev    HONEST SCOPE: in the automatic wiring (this vault is the
    ///         vesting operator) this is enforceable in code exactly as
    ///         the rules promise — it reverts while a claim is pending
    ///         or confirmed. It is available in state Ended (deadline
    ///         passed, prize withdrawn per rules.md) or Cancelled, or
    ///         in state Open once the challenge deadline has passed.
    ///         While the challenge is live (Open, before the deadline)
    ///         it reverts: the gate is deliberately consistent with
    ///         `cancel()` (lane A re-check fix) — otherwise the founder
    ///         could drain the prize mid-challenge without cancelling,
    ///         and the cancel gate would be theater.
    function reclaimPrize() external onlyFounder {
        if (state == State.ClaimPending || state == State.Broken) revert PrizeLockedByClaim();
        if (state == State.Open && block.timestamp <= challengeDeadline) {
            revert ReclaimBlockedBeforeDeadline();
        }
        if (address(vesting) == address(0)) return; // no local prize lock wired
        if (vesting.begun()) revert VestingAlreadyBegun();
        uint256 amount = vesting.reclaimTo(founder);
        emit PrizeReclaimed(founder, amount);
    }
}
