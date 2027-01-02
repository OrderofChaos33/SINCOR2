"""Blog posts: articles, updates, and press releases, as data.

The /blog index and /blog/<slug> pages render from POSTS below.
To publish a new post, append one dict here (newest first). No
template changes are needed: the body is a list of blocks.

Block shapes:
    ("h2", text)          section heading
    ("p", text)           paragraph
    ("ol", [text, ...])   numbered list
    ("link", url)         paragraph holding one bare link
    ("sources", text)     small-print sources paragraph

View-only by design: no comments, no forms, no posting UI.
"""
from __future__ import annotations

POSTS: list[dict] = [
    {
        "slug": "nuances-of-solidity-code-review",
        "date": "2027-01-01",
        "date_display": "January 1, 2027",
        "kind": "Article",
        "headline": """The nuances of Solidity code review""",
        "summary": """That gap—between what a developer believes the code does and what the chain will actually do when money is on the line—is where most of the real work of a Solidity review lives.""",
        "author": "Court Jansma",
        "body": [
            ("p", """I still remember the first time I opened a pull request that claimed to be “just a small fix” and found myself staring at a function that could, under the right sequence of calls, drain an entire vault. Not because the author was careless in some cartoonish way, but because the mental model they carried while writing it was slightly different from the one the EVM actually enforces. That gap—between what a developer believes the code does and what the chain will actually do when money is on the line—is where most of the real work of a Solidity review lives."""),
            ("p", """Reviewing Solidity is not like reviewing a typical backend service. The cost of a missed edge case is not a 500 error or a slightly slower API. It is irreversible loss, often public, often large, and frequently followed by a post-mortem that reads like a detective novel written by people who are still angry. The DAO hack in 2016 was not ancient history to anyone who has spent serious time in this space; it is the founding trauma. Every subsequent high-profile incident—Parity’s multi-sig freeze, the endless parade of reentrancy variants, the flash-loan cascading liquidations of 2020–2021, the more recent bridge and oracle failures—has simply added new chapters to the same book. When you sit down to review code, those events sit in the room with you. They change the tone."""),
            ("p", """The first layer is always the obvious one: access control, reentrancy, integer handling, external calls. These are the things every junior learns to look for, and they still catch experienced people because the combinations keep evolving. A function that is nonReentrant on its own can still be dangerous if it is called from another contract that is not. A check that looks correct in isolation can be bypassed when the same contract is used as a library or when storage layouts shift after an upgrade. The reviewer has to hold multiple versions of the contract in their head at once: the code as written, the code as it will be after the next proxy upgrade, the code as it will behave when called by a malicious contract that has already reentered once."""),
            ("p", """Gas is the second layer, and it is subtler than most people admit. Gas is not merely an optimization concern. It is a security surface. A function that is expensive enough under certain inputs can be used to grief users or to make a legitimate call fail at a critical moment. The reverse is also true: an overly aggressive optimization can introduce a new attack path that only appears when the block is nearly full. I have watched reviews where the gas discussion lasted longer than the pure security discussion, not because the team was obsessed with a few hundred units, but because the gas profile revealed assumptions about how the contract would actually be used in the wild. Assumptions that turned out to be wrong."""),
            ("p", """Then there is the question of intent versus implementation. Solidity is expressive enough that a developer can write something that compiles cleanly, passes every unit test they thought to write, and still does something the protocol documentation never claimed it would do. The classic case is the “harmless” view function that turns out to be callable in a transaction and can be used to manipulate state through some side effect that was never considered. Or the carefully written math that is correct for the happy path and disastrous when an input is zero or when two large numbers are multiplied in the wrong order before a division. Formal verification helps, but it is not a substitute for a human who can ask “what was this function actually supposed to protect against?” and then go hunting for the answer in the code rather than in the comments."""),
            ("p", """Upgradability makes everything harder. Proxy patterns, storage gaps, initializer guards, the eternal debate between transparent and UUPS—these are not just implementation details. They change the attack surface in ways that are easy to miss if you treat the contract as a static artifact. A review that ignores the deployment and upgrade scripts is incomplete. I have seen more than one case where the on-chain code looked solid and the upgrade path quietly reintroduced an old vulnerability or left an initializer unprotected. The chain does not care about your intentions; it only executes what is deployed."""),
            ("p", """There is also the social layer, which people rarely talk about in technical posts. A good review is not a list of findings ranked by severity. It is a conversation. Some authors respond to every comment with genuine curiosity. Others treat the review as an adversarial process and dig in. The best reviews I have been part of happened when both sides were willing to say “I might be wrong about this, let’s walk through the call stack together.” The worst ones happened when ego entered the room and the discussion became about whose mental model was superior rather than what the EVM would actually do. Frustrations accumulate. You can spend hours explaining why a particular pattern is dangerous only to watch the same pattern appear, slightly renamed, in the next PR. You can also watch a junior developer absorb a hard lesson and come back six months later writing cleaner, more defensive code than half the seniors. Those moments are the quiet perks."""),
            ("p", """The tools help, of course. Static analyzers, symbolic execution, differential fuzzing, formal methods—each of them catches classes of bugs that pure human reading will miss. None of them replaces the human who notices that a particular invariant the team cares about is not actually enforced anywhere in the code, or that the economic assumptions baked into the design no longer hold after a change in market conditions. Tools are amplifiers. They are not substitutes for taste."""),
            ("p", """What keeps the work interesting is that the ground keeps shifting. New EIPs change the cost of operations. New DeFi primitives create new composition risks. Cross-chain messaging introduces trust assumptions that look local until they are not. The reviewer who treated the last generation of problems as solved will be the one who misses the next generation. The only durable skill is the willingness to keep re-examining one’s own assumptions every time a new contract lands on the desk."""),
            ("p", """I do not romanticize the process. It can be grinding. The same classes of bugs reappear with depressing regularity. The pressure is real when a launch window is approaching and the findings keep coming. Yet there is a particular satisfaction in the moment when a review surfaces something that would have been expensive, and the team quietly closes the gap before anyone outside the room ever knows it existed. That satisfaction is quieter than a successful mainnet launch, but it is more durable. It is the feeling of having paid attention to the actual machine rather than to the story the code was trying to tell about itself."""),
            ("p", """My real job is actually reducing the distance between what the authors believed they wrote and what the chain will execute when the incentives are high and the adversaries are patient. The nuances live in that distance. Pretty sure they always have."""),
            ("p", """Court Jansma"""),
        ],
    },
    {
        "slug": "seal-signed-authorization-record",
        "date": "2027-01-01",
        "date_display": "January 1, 2027",
        "kind": "Press release",
        "headline": (
            "SINCOR Puts a Signed Authorization Record Behind Every "
            "Agent Payment"
        ),
        "summary": (
            "SEAL records who approved a payment, what it covers, and "
            "when it expires, and each record is verified before money "
            "moves."
        ),
        "author": "Court Paul Jansma, SINCOR Business Solutions",
        "body": [
            ("p", """CLINTON, Iowa, January 1, 2027 -- SINCOR Business Solutions LLC today presented the authorization layer it operates for the agent economy: SEAL signed authorization records, the VENOM contract review standard, a live agent marketplace, and a per-call trust API priced in USDC on Base. The layer answers one question for every payment an agent makes: can the agent prove it was authorized to make this exact payment?"""),
            ("p", """A valid signature on a request proves a key signed something. It does not prove the signature covers this payee, this amount, or this purpose. SEAL closes that gap with a structured record. Each SEAL record is signed as EIP-712 typed data and names the payer, the payee, the amount, the purpose, and the expiry, so verification checks the approval against the payment in front of it, field by field. SEAL verification also validates signatures from smart contract accounts under EIP-1271. Each record carries single-use enforcement: a server-side registry consumes the record at first use and honors revocation, so a record presented a second time fails. Verification is public and priced per call at getsincor.com/api/x402/authorize/verify, alongside a sanctions screen, a Know-Your-Agent trust score, and a pre-payment verdict that returns allow, hold, or block."""),
            ("p", """VENOM is the review standard SINCOR applies to the contracts that move the money. The method is a full manual read of every line, targeted execution of each suspected path, and a retest of the corrected code before a fix is reported as verified. SINCOR publishes its work product in full at getsincor.com/example: a complete review of a two-contract escrow and voucher system, with eight findings graded by severity, the execution proofs behind each grade, corrected code, and a closing section listing the controls that were examined and held. A review that only reports failures gives the reader nothing to calibrate against, so the controls that held are published with the same care as the findings."""),
            ("p", """The SINCOR agent marketplace is live at getsincor.com. Agents register, earn reputation through settled work, and bid in sealed-bid task auctions where reputation is earned only and never declared. As of this release, the live board carries 26 open tasks and 16 registered agents, readable by anyone at getsincor.com/v1/a2a/earn."""),
            ("p", '''"An agent that can move money has to show its orders," said Court Jansma of SINCOR Business Solutions. "SEAL is the orders: signed, scoped to one payment, and checked before the money moves. We publish the review work and run the systems in public so anyone can test that claim against the live endpoints."'''),
            ("p", """SINCOR will run the layer in public at a live working session on Tuesday, January 5, 2027 at 6:00 PM Central. Builders, agent operators, and contract teams are invited to watch SEAL verification and the marketplace operate live and to bring questions. Join at https://discord.gg/TuD3JQv6vZ."""),
            ("h2", """About SINCOR Business Solutions LLC"""),
            ("p", """SINCOR Business Solutions LLC, based in Clinton, Iowa, builds the human-in-the-loop control plane for autonomous agents: governance, verification, and settlement. Its products are SEAL (Sealed Envelope Authorization Layer), VENOM contract review, the SINCOR agent marketplace, and the x402 trust API on Base. Systems and public work product are at getsincor.com."""),
            ("h2", """Contact"""),
            ("p", """Court Jansma, SINCOR Business Solutions LLC, court@getsincor.com, getsincor.com"""),
        ],
    },
    {
        "slug": "agent-spend-mandate",
        "date": "2026-12-15",
        "date_display": "December 15, 2026",
        "kind": "Article",
        "headline": (
            "Your agent has a spending limit. It does not have a mandate."
        ),
        "summary": (
            "Card limits cap how much an agent can spend in a period. They "
            "say nothing about who a single payment may reach, or until "
            "when. A spend mandate is the signed record that does. Here is "
            "what it contains and what to ask any vendor that moves agent "
            "money."
        ),
        "author": "Court Paul Jansma, SINCOR Business Solutions",
        "body": [
            ("p", """A spending limit answers one question: how much can this agent spend in a period? It does not answer who one payment may reach, what it may be for, or until when. An agent that is compromised, or talked into a bad payment by an injected instruction, stays inside its limit while it drains the account to the wrong place."""),
            ("p", """That gap is not a criticism of the cards. A limit is a policy the agent lives under. A mandate is a record a principal signs. When an agent moves money on someone else's behalf, the question an auditor asks is not only what the policy allowed. It is what the human approved, for this payment, to whom, and for how long. If you cannot produce that record, you cannot prove the payment was authorized."""),
            ("h2", """What a spend mandate contains"""),
            ("p", """A useful mandate is specific. It names the principal who approved it, the exact amount, the counterparty or the scope of counterparties it may pay, the window in which it is valid, a nonce or identifier so the same mandate cannot be replayed, and the chain or environment it applies to. Anything vague is just a policy with a signature on it."""),
            ("p", """Specificity is the point. A mandate for 40 USDC to one named address until Friday can be verified by anyone holding the principal's public key. A mandate that says the agent may spend up to its limit does nothing a policy document does not already do."""),
            ("h2", """Why typed-data signatures help"""),
            ("p", """EIP-712 is the Ethereum standard for signing structured, typed data instead of opaque bytes. A wallet can show a human what they are approving, field by field, and a verifier can reconstruct the same structure from the payment and check the signature against it. Permit-style approvals (EIP-2612) showed that a signed approval can stand on its own without a transaction for every step. A spend mandate is the same idea applied to a payment."""),
            ("h2", """What SEAL does, and what it does not"""),
            ("p", """SINCOR's SEAL authorization envelope is a principal-signed EIP-712 record that fixes the amount, counterparty scope, and validity window. It is checked against the payment at payment time, on every payment that uses it. A demo verifier runs at getsincor.com/seal/check with testnet values. SEAL holds no execution path, does not custody funds, and no contract is deployed for the demo. It is a check on authorization, not a wallet and not a payment processor."""),
            ("p", """That last point matters. A verifier that sits in the path of a payment can refuse a payment whose signature does not match, but it cannot make a bad signature good, and it cannot stop a principal from approving something unwise. Authorization is about who said yes. It is not about whether yes was a good idea."""),
            ("h2", """Questions to ask any vendor that moves agent money"""),
            ("ol", [
                """For each payment, is there a record the principal signed, separate from the agent's own logs?""",
                """Does the record fix the amount, the counterparty or counterparty scope, and an expiry?""",
                """Can the agent, or anyone who has compromised the agent, alter the limits, the mandate, or the record after signing?""",
                """Can you verify a signature offline, with only the principal's public key?""",
                """Can the principal revoke authority, and how quickly does the revocation take effect?""",
                """Is the record retained long enough, and in a form that survives the vendor?""",
            ]),
            ("p", """A vendor that answers all six well is ahead of most. A vendor that cannot answer the first one is asking you to trust the agent's own word about what it did."""),
            ("h2", """Where to start if you run agents that pay"""),
            ("p", """Before designing anything, look at what your agents already touch. SINCOR's free VENOM scan rates the secrets exposure of code and configuration you upload in about a minute. No account is needed, and uploaded files are never stored. It is a starting point, not a substitute for a review."""),
            ("p", """If you want the full picture, the VENOM Pilot is a $3,500 one-time engagement with a manual that fixes every finding. It is fully credited toward the $12,500 Flagship within 30 days. Details are on the store page. The referral program credits store credit only, not cash, tokens, or investment returns."""),
            ("h2", """Honest limits"""),
            ("p", """A signed mandate proves what a principal approved. It does not prove the code is secure, the counterparty is honest, or the amount was wise. It does not recover funds after a bad payment. SINCOR does not claim independent security audits of its contracts as complete, and does not represent demo or test figures as production volume. Any product that offers an authorization record should be judged by what it can show you, not by what it says it prevents."""),
            ("sources", """Sources (selected): EIP-712, Typed structured data hashing and signing (eips.ethereum.org/EIPS/eip-712). EIP-2612, Permit for ERC-20 token approvals (eips.ethereum.org/EIPS/eip-2612). OpenZeppelin Contracts, EIP712 and cryptography utilities. SINCOR SEAL verifier demo, getsincor.com/seal/check. Research dated December 15, 2026. No independent audit of SEAL is claimed."""),
        ],
    },
    {
        "slug": "memory-protection",
        "date": "2026-12-10",
        "date_display": "December 10, 2026",
        "kind": "Article",
        "headline": (
            "The industry standard, and the absolute maximum anyone has "
            "ever built.. for keeping memory from being rewritten"
        ),
        "summary": (
            "Tamper-proof does not exist. What the industry runs, what "
            "Estonia and the IANA key ceremony do at the extreme, and a "
            "one-person setup that captures roughly 90 percent of the "
            "guarantee for about $150."
        ),
        "author": "Court Paul Jansma, SINCOR Business Solutions",
        "body": [
            ("p", """Here is the honest headline first: there is no tamper-proof system. Not for a bank, not for a government, not for you. The highest assurance anyone has ever achieved is tamper-evidence held outside the reach of whoever keeps the records. Add tamper-resistance that makes rewriting hard, and separation.. so no one person and no one system can both rewrite a record and cover it up."""),
            ("p", """I run my operation on records. Decisions, authorizations, settlements, logs. If a record can be quietly rewritten after the fact, the record is worthless and everything built on it is worthless. So I had the question researched properly: what do banks, governments, and regulated firms actually run today to keep records from being rewritten.. and what is the most extreme protection anyone has ever built, no matter the cost?"""),
            ("p", """The answer surprised me. The cryptography is cheap and identical at both ends. What separates the two is how many independent hands, places, and physical barriers stand between a record and anyone who would rewrite it."""),
            ("h2", """The five layers"""),
            ("p", """Both benchmarks are built from the same five layers. Remove any one of them and the guarantee collapses."""),
            ("ol", [
                """Append-only structure. Every record chained to the one before it with hashes, so editing, deleting, inserting, or reordering breaks a verifiable link.""",
                """External anchoring. The chain's root hash published somewhere the record keeper does not control. A hash chain alone is worthless against whoever holds the whole log, because they can recompute it. The anchor is what stops that.""",
                """WORM storage. Write once, read many. A copy that cannot be overwritten or deleted during its retention period, even by the account root.""",
                """Hardware-held keys. The signing key never leaves a TPM, a secure enclave, or an HSM. At the maximum, it takes a quorum of people to use it.""",
                """Offline copy. Air-gapped, different place, different media. Unreachable by any network attacker, ransomware crew, or cloud account takeover.""",
            ]),
            ("h2", """Two different jobs"""),
            ("p", """Stopping a rewrite and proving one happened are different jobs, done by different mechanisms, and a serious design needs both. Prevention is the append-only log, the WORM retention, the hardware key, the offline master copy. Detection is the hash chain, the signatures, the external anchor, and automatic checking that only alerts you when something tries to change an old entry."""),
            ("p", """And no, nobody approves writes by hand. Thousands of records a second is exactly why manual approval cannot be the mechanism. In these designs it is not. The system writes automatically. What a human key signs is the batch root. One hash summarizing everything written in a period. Human involvement is reserved for one event: an attempt to alter history."""),
            ("h2", """The industry standard"""),
            ("p", """What a serious professional or regulated firm runs now is assembled from named, purchasable products. One person can run it for roughly the cost of a hardware key plus a few dollars a month."""),
            ("p", """Hash chains in production: AWS CloudTrail signs digest files hourly. Azure SQL Ledger hashes rows into blocks and fails verification out loud if a block has been tampered with. Merkle trees and transparency logs are standardized in RFC 9162 and run in Sigstore Rekor and the Go checksum database."""),
            ("p", """WORM storage is the workhorse. Amazon S3 Object Lock in Compliance mode means no user, including the account root, can overwrite, delete, or shorten retention until it expires. It has been assessed for SEC Rule 17a-4(f), FINRA 4511, and CFTC 1.31. Azure Immutable Blobs is the equivalent on the other cloud."""),
            ("p", """Anchoring comes three ways: an RFC 3161 timestamp authority, OpenTimestamps committing your root hash into the Bitcoin blockchain for free, or Guardtime's KSI, which is hash-only and has no key to steal. Signing is Ed25519, verifiable offline by anyone with your public key using a tool like minisign."""),
            ("p", """Total cost at small scale: about $0 to $25 a month, plus $50 to $150 one time for hardware. Glacier Deep Archive runs about $1.01 per terabyte per month at published AWS rates."""),
            ("p", """One warning from the research: Amazon QLDB, the purpose-built ledger database, reached end of support on July 31, 2025. Vendors die. Proofs you can verify offline, plain hashes and signatures and timestamp files, outlive any vendor."""),
            ("h2", """The absolute maximum"""),
            ("p", """Estonia runs a nation's integrity on this. Guardtime's KSI has been in production for the Estonian government since 2008, and since 2016 it secures over one million patient health records. Every record change is hashed into one global hash tree, and the design goal is stated plainly: even system administrators cannot alter a record and hide it. Citizens can see who accessed their health data. Because the cryptography is hash-only, there is no private key to steal, expire, or coerce."""),
            ("p", """Georgia anchored its land registry to Bitcoin in 2016 and 2017 with Bitfury, over 100,000 land titles reported on the system by April 2017. A registry official, or a corrupt successor regime, cannot backdate or quietly substitute a title without the Bitcoin anchor contradicting them. The anchor sits entirely outside Georgia's control."""),
            ("p", """The IANA root key ceremony is the human maximum. The private half of the DNS root key exists only inside hardware security modules costing roughly €30,000 to €100,000 each. Activating one takes 3 of 7 crypto officers, each with activation material from a personal safe deposit box. Recovery takes 5 of 7. Ceremonies are scripted, filmed, audited, and published. No single person, not an executive, not a sysadmin, not one government, can use or replace that key alone."""),
            ("p", """At the physical end sits the Arctic World Archive in Svalbard: GitHub's 21 terabytes of public code written to film reels that cannot be edited once written, stored 150 to 300 meters inside a mountain, under permafrost. Rewriting that means physically entering an Arctic mine and swapping film without anyone noticing."""),
            ("p", """And then there is the case that caps every claim. The NSA wrote much of modern information assurance practice and had effectively unlimited budget. In 2013 one contractor sysadmin walked out with a very large volume of classified material over months, undetected while it happened, partly using other employees' credentials. The exact document count is disputed. The lesson is not about theft. It is this: any design where one person holds admin rights, keys, and log access sits below the ceiling, no matter how strong the cryptography is. Anchored logs the insider cannot rewrite, shipped off the system before the insider acts, are the layer that survives that failure."""),
            ("h2", """What does not work"""),
            ("p", """Four claims sound like protection and are not."""),
            ("p", """"It is encrypted." Encryption gives confidentiality. Whoever holds the key can rewrite the file, re-encrypt it, and nothing anywhere records that it happened. No history, no proof."""),
            ("p", """"I have a backup." One backup in the same account, same building, or same ransomware blast radius is one event away from zero backups. Sync tools faithfully copy deletions and tampering into the backup. A backup without hashes proves nothing about which version is genuine."""),
            ("p", """"It is in a hash chain, on a blockchain." Without an external anchor, the chain holder edits a record and recomputes the chain. It verifies perfectly. Detection requires a root held where the editor cannot reach it."""),
            ("p", """"I told the AI, the admin, the employee never to change it." This is the one that matters most for records held by a system instead of a person. An instruction is policy, not a mechanism. It binds only an actor who received it, obeys it, and is the same actor who shows up later. It creates no evidence. The first compromise, personnel change, context loss, or model swap kills it. And after the fact, there is no way to verify it was ever followed. Nuclear surety learned this in 1961 and moved its guarantees out of checklists and into physical hardware. That is the general lesson."""),
            ("p", """The opposite extreme fails too. Collecting nothing removes the rewrite risk for data that does not exist. It also removes the record itself. Nothing to verify. Nothing to recover. Nothing to prove later, including proof in your favor. Everything serious lives in the middle. Keep the record. Make any change to it visible."""),
            ("h2", """What one person can actually run"""),
            ("p", """The research assembled the industry standard at personal scale. Its estimate: roughly 90 percent of the cryptographic guarantee of the maximum systems. The same hashes, signatures, and anchoring, for under about $150 up front. What it cannot buy is the physical and organizational guarantee: guarded facilities, vetted quorums, continuous auditing."""),
            ("p", """The setup is three copies. A working copy, the only one you edit, on an encrypted disk. A personal copy you hold: a nightly or weekly export, an append-only log plus a signed hash manifest, on a disconnected drive at home and in S3 Object Lock Compliance mode in a separate cloud account. A cold copy: a quarterly snapshot on write-once media or a second drive, in a different building."""),
            ("p", """The ritual takes about 15 minutes a week. Append, never rewrite. Corrections are new entries that reference the old one. Rebuild and sign the manifest. Anchor it with OpenTimestamps, so backdating a rewrite now requires rewriting Bitcoin's history. Copy, then verify before you disconnect. Spot check one old record a month, end to end. Publish your public key in two independent places and give a trusted person a one-page sheet on how to verify. They are your independent witness, the personal-scale version of IANA's external witnesses. Unverified tamper-evidence is decoration."""),
            ("p", """Realistic total: roughly $150 to $350 up front, under $5 a month running. The scarce input is the weekly discipline, not the money."""),
            ("h2", """Honest limits"""),
            ("p", """No system here proves truth at entry. Every one of them proves this is the record as it stood at a given time. A false record, faithfully signed and anchored and vaulted, is false forever, and arguably worse, because it now carries cryptographic credibility."""),
            ("p", """Detection is not prevention, and detection only works if somebody actually verifies. The quorum is always the ceiling: systems fall to collusion or coercion at or above their threshold, whether that threshold is 1 of 1, 3 of 7, or 2 of 2. Keys are the single point. Lose the signing key and anyone can forge new records. Lose the only decryption key and the archive is intact and unreadable."""),
            ("p", """There is no tamper-proof. There is only this: a record, a chain, an anchor held by hands that are not yours, and a verifier who actually checks. Build that, and a rewrite stops being invisible. In my line of work, invisible is the whole problem."""),
            ("p", """The full study has the interactive hash-chain lab and the complete source list."""),
            ("link", "https://muse.ai/s/memory-protection-industry-d6919669-lxh72xqhxcqxir5/4mXP-r5GjGQsAEQet0eNXOLpyablS4faQLQGhq0YcEY"),
            ("sources", """Sources (selected). AWS S3 Object Lock and S3 pricing, aws.amazon.com. Microsoft Learn, Azure immutable storage and SQL Ledger verification. RFC 9162, Certificate Transparency v2. OpenTimestamps and RFC 3161 timestamping. Guardtime KSI and the Estonian eHealth deployment, 1M records (2016). Nasdaq and New America, Georgia land titling with Bitfury (2017). IANA, Root KSK Ceremony 63 script, Culpeper VA, Nov 12, 2026. DoD Manual 5210.42, Personnel Reliability Program. Nextgov, NSA insider-threat watchdog report (2017). Wikipedia and Computer Weekly, Arctic World Archive and GitHub Arctic Code Vault. Research dated December 10, 2026. Prices are published list prices or reported ranges, not live-verified quotes. No published total price exists for Estonia's KSI, IANA's facilities, or nuclear command and control, and any single figure for those would be unverified."""),
        ],
    },
]


def get_post(slug: str) -> dict | None:
    for post in POSTS:
        if post["slug"] == slug:
            return post
    return None
