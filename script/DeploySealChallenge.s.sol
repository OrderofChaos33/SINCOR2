// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";
import {SealChallengeVault} from "../contracts/modules/SealChallengeVault.sol";
import {SealPrizeVesting} from "../contracts/modules/SealPrizeVesting.sol";

/// @notice Deploys the "Break the SEAL" challenge contracts. NO keys in
///         this script: it runs keyless in simulation (plain
///         `forge script`), and broadcasts only when the caller passes
///         --broadcast with their own key (e.g. --private-key
///         $DEPLOYER_PRIVATE_KEY). See the ceremony runbook:
///         docs/deployment/SEAL_CHALLENGE_DEPLOY_CEREMONY.md.
///
/// Modes (SEAL_DEPLOY_MODE):
///   "pair" (default) — the challenge chain (Base Sepolia): deploys
///     SealPrizeVesting + SealChallengeVault wired together (the
///     automatic wiring: the vault operates the vesting contract and
///     confirmWin() starts the lock). Also the rehearsal wiring.
///   "vesting-only" — the prize chain (where the real AXM lives):
///     deploys SealPrizeVesting alone and sets its operator to
///     SEAL_GUARDIAN (the audit committee), which starts vesting under
///     its published receipt once the Sepolia vault confirms a win.
///
/// Env:
///   SEAL_HUB             SincorSettlementHub address (pair mode).
///                        Deploy it first with
///                        script/DeploySettlementHub.s.sol.
///   SEAL_AXM             Prize token (AXM) address for the vesting
///                        contract. Required in both modes. There is NO
///                        default on purpose: pointing the prize lock at
///                        the wrong token is the one unforgivable typo.
///   SEAL_CHALLENGE_SIGNER  The designated buyer whose key never signs a
///                        SEAL envelope (pair mode).
///   SEAL_GUARDIAN        Audit committee address. Adjudicates claims;
///                        in vesting-only mode also the vesting operator.
///   SEAL_FOUNDER         Founder address. Defaults to the broadcaster.
///   SEAL_DEADLINE        Challenge end, unix seconds (pair mode).
///   SEAL_WRITE_MANIFEST  "true" only on a real broadcast run: writes
///                        onchain/deployments/base-sepolia-seal-challenge.json
///                        (pair mode, chain 84532) or
///                        onchain/deployments/base-8453-seal-prize-vesting.json
///                        (vesting-only mode, chain 8453). Broadcast-gated
///                        via vm.isContext(ScriptBroadcast): a simulation
///                        never writes a manifest.
contract DeploySealChallenge is Script {
    function run() external {
        string memory mode = vm.envOr("SEAL_DEPLOY_MODE", string("pair"));
        address axm = vm.envAddress("SEAL_AXM");
        address guardian = vm.envAddress("SEAL_GUARDIAN");
        address founder = vm.envOr("SEAL_FOUNDER", address(0));
        if (founder == address(0)) founder = msg.sender;
        require(axm != address(0), "SEAL_AXM zero");
        require(guardian != address(0), "SEAL_GUARDIAN zero");

        if (keccak256(bytes(mode)) == keccak256(bytes("vesting-only"))) {
            _runVestingOnly(axm, guardian, founder);
        } else {
            _runPair(axm, guardian, founder);
        }
    }

    function _runPair(address axm, address guardian, address founder) internal {
        address hub = vm.envAddress("SEAL_HUB");
        address signer = vm.envAddress("SEAL_CHALLENGE_SIGNER");
        uint256 deadline = vm.envUint("SEAL_DEADLINE");
        require(hub != address(0), "SEAL_HUB zero");
        require(signer != address(0), "SEAL_CHALLENGE_SIGNER zero");
        require(deadline > block.timestamp, "SEAL_DEADLINE must be in the future");

        vm.startBroadcast();
        SealPrizeVesting vesting = new SealPrizeVesting(axm, founder);
        SealChallengeVault vault = new SealChallengeVault(
            hub,
            signer,
            guardian,
            founder,
            deadline,
            address(vesting)
        );
        vesting.setOperator(address(vault));
        vm.stopBroadcast();

        console.log("SealPrizeVesting deployed (or simulated) at:", address(vesting));
        console.log("SealChallengeVault deployed (or simulated) at:", address(vault));
        console.log("chainId:", block.chainid);
        console.log("hub:", hub);
        console.log("challengeSigner:", signer);
        console.log("guardian:", guardian);
        console.log("founder:", founder);
        console.log("challengeDeadline:", deadline);

        if (vm.envOr("SEAL_WRITE_MANIFEST", false)) {
            if (!vm.isContext(VmSafe.ForgeContext.ScriptBroadcast)) {
                console.log("SEAL_WRITE_MANIFEST set but not in broadcast context - manifest NOT written (simulation).");
            } else if (block.chainid != 84532) {
                console.log("Pair-mode manifest is defined for Base Sepolia (84532) only - manifest NOT written.");
            } else {
                string memory json = string.concat(
                    "{\n",
                    '  "network": "base-sepolia",\n',
                    '  "chainId": 84532,\n',
                    '  "deployedAt": "',
                    vm.toString(block.timestamp),
                    '",\n',
                    '  "deployer": "',
                    vm.toString(msg.sender),
                    '",\n',
                    '  "guardian": "',
                    vm.toString(guardian),
                    '",\n',
                    '  "treasury": null,\n',
                    '  "contracts": {\n    "SealChallengeVault": {\n      "address": "',
                    vm.toString(address(vault)),
                    '",\n      "hub": "',
                    vm.toString(hub),
                    '",\n      "challengeSigner": "',
                    vm.toString(signer),
                    '",\n      "challengeDeadline": ',
                    vm.toString(deadline),
                    '\n    },\n    "SealPrizeVesting": {\n      "address": "',
                    vm.toString(address(vesting)),
                    '",\n      "token": "',
                    vm.toString(axm),
                    '",\n      "operator": "',
                    vm.toString(address(vault)),
                    '"\n    }\n  },\n',
                    '  "deployRun": "script/DeploySealChallenge.s.sol",\n',
                    '  "onchainVerification": "pending"\n',
                    "}\n"
                );
                vm.writeFile("onchain/deployments/base-sepolia-seal-challenge.json", json);
                console.log("Manifest written to onchain/deployments/base-sepolia-seal-challenge.json");
            }
        }
    }

    function _runVestingOnly(address axm, address guardian, address founder) internal {
        vm.startBroadcast();
        SealPrizeVesting vesting = new SealPrizeVesting(axm, founder);
        vesting.setOperator(guardian);
        vm.stopBroadcast();

        console.log("SealPrizeVesting (prize chain) deployed (or simulated) at:", address(vesting));
        console.log("chainId:", block.chainid);
        console.log("operator (audit committee):", guardian);
        console.log("founder:", founder);

        if (vm.envOr("SEAL_WRITE_MANIFEST", false)) {
            if (!vm.isContext(VmSafe.ForgeContext.ScriptBroadcast)) {
                console.log("SEAL_WRITE_MANIFEST set but not in broadcast context - manifest NOT written (simulation).");
            } else if (block.chainid != 8453) {
                console.log("Vesting-only manifest is defined for Base mainnet (8453) only - manifest NOT written.");
            } else {
                string memory json = string.concat(
                    "{\n",
                    '  "network": "base",\n',
                    '  "chainId": 8453,\n',
                    '  "deployedAt": "',
                    vm.toString(block.timestamp),
                    '",\n',
                    '  "deployer": "',
                    vm.toString(msg.sender),
                    '",\n',
                    '  "guardian": "',
                    vm.toString(guardian),
                    '",\n',
                    '  "treasury": null,\n',
                    '  "contracts": {\n    "SealPrizeVesting": {\n      "address": "',
                    vm.toString(address(vesting)),
                    '",\n      "token": "',
                    vm.toString(axm),
                    '",\n      "operator": "',
                    vm.toString(guardian),
                    '"\n    }\n  },\n',
                    '  "deployRun": "script/DeploySealChallenge.s.sol (vesting-only)",\n',
                    '  "onchainVerification": "pending"\n',
                    "}\n"
                );
                vm.writeFile("onchain/deployments/base-8453-seal-prize-vesting.json", json);
                console.log("Manifest written to onchain/deployments/base-8453-seal-prize-vesting.json");
            }
        }
    }
}
