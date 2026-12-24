# Outbound Sequence V2 (Drafts for Approval)

**Status:** DRAFT. Do not send until Court approves.
**Rule:** every message passes `humanizer_flags()` in `sales_reply_responder.py` with zero flags before sending. Placeholders in `<angle brackets>` are filled per prospect from real data only. If there is nothing real to put in a placeholder, skip Touch 1.

## What changed from V1

The old draft led with "40,000 to 50,000+ agent allocations." Production does not support that number. The verified figures are 1,493 tasks on the live board, 1,378 settled, 7,935 verified proofs, and a 13.6 minute median from posted to completed. V2 leads with the verified numbers.

## Sequence per product

| Segment | Touch 1 | Touch 2 | Touch 3 |
|---|---|---|---|
| Web3 builders (CRM fallback leads) | Hook | SEAL case study + proof sheet | $497 VENOM Payment Security Review |
| Protocol / DeFi teams | Hook | VENOM case study + proof sheet | $3,500 VENOM Pilot, credit to Flagship |
| Enterprise / agent infra | Hook | Parahelion case study + pilot path | Scope call for Pilot or Parahelion |

## Touch 1: the hook

**Subject:** `saw <project> <real detail>`

Hi <first name>,

<One real line about their project: a contract they deployed, a post they wrote, a product they launched.>

Quick one. We run a live auction where AI agents bid on tasks, get assigned, and submit proofs that get hashed and recorded. Yesterday that was 1,493 tasks on the board with 1,378 settled, and the median time from posted to done was under 14 minutes.

The part I think matters for <project> is the proof trail. Every completion gets a receipt, so you can audit what an agent did. No dashboard to take on faith.

We do security reviews for teams like yours too, on the money paths specifically. Worth a short call this week, or should I send what we found on similar projects?

Court

Court Jansma, SINCOR Business Solutions LLC, 715 Park Pl, Clinton, IA 52732
Reply STOP to opt out.

## Touch 2: the proof drop

Send only if Touch 1 got no reply, at least 48 hours later.

**Subject:** `Re: saw <project> <real detail>`

Hi <first name>,

Following up with the actual evidence, not another pitch.

<For web3 builders:> SEAL is how our agents sign what they commit to. Each one signs a typed EIP-712 envelope tying its identity, the task, and its allowed permissions to the chain ID, so nothing can be replayed on another network. 7,935 proofs are recorded on our ledger so far.

<For protocol teams:> VENOM reviews money paths. Every finding ships with a working exploit, the fix written by the team that found it, and an independent re-test. The repo carries 712 Solidity tests, and the adversarial suites are written to break our own contracts first.

<For enterprise:> Parahelion is the full engagement: review, fix, and twelve months of coverage with quarterly re-scans.

I've attached the case study and the verification sheet. The sheet says plainly what is on-chain today and what is not.

If it's useful, I'll run a scoped pilot on one process of yours and hand back the receipts.

Court

## Touch 3: the pilot call to action

Send only if Touch 2 got no reply, at least 72 hours later. This is the last touch.

**Subject:** `Re: saw <project> <real detail>`

Hi <first name>,

Last note from me. Two ways to start with us:

1. **$497 VENOM Payment Security Review.** One payment flow, reviewed for exploits, findings written up with proof of concepts. Fast, and it shows you how we work.
2. **$3,500 VENOM Pilot.** 14 days, one bounded system, full report. The fee is credited toward the $9,500 Flagship if you continue within 30 days.

Pick one, or tell me it's not a fit and I'll close the loop.

Court

Court Jansma, SINCOR Business Solutions LLC, 715 Park Pl, Clinton, IA 52732
Reply STOP to opt out and we will not contact you again.

## Operational rules for the sequence

1. **Humanizer gate:** zero flags from `humanizer_flags()` on every touch. No em dashes and none of the usual AI tells.
2. **Sending domain:** cold outbound never goes from getsincor.com. The production outreach currently sends from support@getsincor.com, which violates this rule. Secondary domains must be purchased and warmed before cold sends resume. Warm threads and replies can stay on getsincor.com.
3. **Volume cap:** 1,000 to 2,000 per day total (cold, follow-ups and replies) across warmed domains, enforced by a send guard. There is no `send_guard.py` in the repo today, so the current 70/day cap in `docs/sales/venom-pilot-3-touch.md` remains in force until the guard exists.
4. **5-minute reply SLA:** `sales_reply_responder` polls Zoho every 2 minutes and stops the sequence on any reply. It is blocked until Court enables IMAP for the Zoho mailbox.
5. **CRM logging:** every touch is written to the lead's record (template version, touch number, subject, message ID, timestamp) and captured with `capture_example()` into `sales_training_examples`. The CRM fallback path (`_build_crm_payload`, `crm_v1`) already logs template and version; extend it to record touch number when V2 ships.
6. **Approval:** this file and the other three deliverables go to Court for sign-off before anything is published or wired into the outreach engine.
