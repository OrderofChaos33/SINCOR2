# How the findings and disclosure process works

VENOM is SINCOR's security review arm. It hunts money-path flaws in
agent-payment and DeFi systems: the places where value can be drained,
frozen, misdirected, or released without authority. This page explains
what happens to a finding, from discovery to delivery, in both
directions: findings SINCOR makes, and findings you want to hand to
SINCOR.

## The rules

1. **Findings are delivered in writing.** There are no call-based
   disclosures. A finding moves as a written report, or it does not move.
2. **A finding goes only to its designated recipient.** For a client's
   engagement, that is the client. For a third-party protocol, that is
   the protocol's own designated security channel. Finding content is
   never shared with anyone else, never used in marketing, and never
   posted publicly by SINCOR before the recipient has had it.
3. **Where no verified channel exists, SINCOR sends an inquiry, not the
   finding.** The inquiry asks for the correct submission address and
   contains no technical detail.
4. **SINCOR never pays to report a bug.** If a reporting route demands a
   deposit or a fee, that route is a no-go. SINCOR routes around it
   through the protocol's direct channel or holds the finding.
5. **Every finding is graded.** Confirmed means reproduced or proven
   against the code. Plausible means the code path supports it and
   confirmation needs an environment or access SINCOR does not have. The
   grade travels with the report; nothing is upgraded in the telling.

## What a VENOM report contains

- The affected component and the exact code path.
- The mechanism: how value moves wrongly, step by step.
- Evidence: what was run, read, or reproduced, and the grade
  (confirmed or plausible).
- Suggested remediation.
- Handling notes: who may receive it and how it was delivered.

## If you engaged SINCOR (Pilot, Flagship, ANTIVENOM)

Your findings are yours. They are delivered to you in writing at the end
of the engagement (or as they confirm, on the standing watch), and
SINCOR's own copy is handled as client-confidential. Your report is the
deliverable you paid for; it is not a teaser for an upsell, and nothing in
it is withheld for payment.

## If SINCOR found something in your protocol

Expect a written report at your designated security channel, or a short
inquiry asking for that channel if SINCOR could not verify one. The
report states its grade honestly. If a route to you charges a deposit,
SINCOR will not use it; write back with a direct channel and the report
follows.

## If you found something in a SINCOR system

Report it in writing through the contact page
(https://getsincor.com/contact) or the security page
(https://getsincor.com/security). Include the affected component, the
steps to reproduce, and the impact as you see it. Reports are read by a
person. Please do not test against live funds or other users' agents;
the public SEAL check at https://getsincor.com/seal/check exists so you
can exercise the production verifier safely, and the Break the SEAL
challenge (January 7 to 22, 2027) is the sanctioned place to attack SEAL
for a prize.

## What SINCOR does not do

- No findings are sold to third parties.
- No finding is disclosed on a call, in a group chat, or in marketing
  copy.
- No bounty route that costs money to use will ever be presented to a
  client as their only option.
