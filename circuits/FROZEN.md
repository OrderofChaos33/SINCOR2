# FROZEN: BN254 circuit spike (2026-12-23)

Everything under `circuits/` is frozen. It is the 2026-11-01 feasibility spike (circom + snarkjs PLONK on BN254, about 489 constraints), kept for reference only.

On 2026-12-06 the Ethereum Foundation published a warning that BN254 "should now be treated as insecure, including against classical, non-quantum attackers" (https://blog.ethereum.org/2026/12/06/bn254-security-warning). Put no value behind any BN254 proof.

Do not add new circuits here. The replacement plan follows MyCo's 2026-12-23 research: a STARK-based port (Plonky3, SP1 or RISC Zero) verified off-chain, with a signed hybrid post-quantum attestation anchored on-chain, until Base ships native proving upgrades. Off-chain hybrid signing (Ed25519 + ML-DSA-65) is implemented in `src/sincor2/pq_hybrid.py`.
