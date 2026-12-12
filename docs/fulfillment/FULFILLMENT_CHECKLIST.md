# SINCOR Fulfillment Checklist and Intake Queue

Owner: Court. Last updated: 2026-12-12. This is the runbook for the first paid sale and every sale after it. The standard is simple: a buyer should never have to ask whether their order was received.

## 1. Where a paid order appears

| Payment path | What happens automatically | What a human must do |
|---|---|---|
| PayPal REST checkout (`/checkout/<id>` → `/paypal/buy/<id>`) | Order row + tax ledger row; buyer and ops emails; intake record | Watch `/api/admin/intakes`; fulfill from the intake |
| PayPal NCP link (Pilot, Flagship, store buttons) | PayPal receipt only — **no ledger row, no intake** | Record the sale with `scripts/record_ncp_sale.py`; email the intake form within 1 business day |
| x402 (USDC on Base) | Rail settlement + delivery token for digital SKUs | Confirm the delivery token worked; watch for a failed download |

NCP payments bypass the automatic ledger and intake. That is the single biggest fulfillment gap until REST keys are live. Every NCP payment must get a manual ledger row the same day it lands.

### Recording an NCP sale

```bash
python scripts/record_ncp_sale.py \
  --resource rail-pack-venom_pilot \
  --order-id NCP-2026-001 \
  --email buyer@example.com \
  --transaction-id <PayPal transaction id>
```

Add `--profile-id bp_...` when the buyer gave a billing address so tax is computed with the SKU map. Add `--dry-run` first if unsure. The ledger is append-only: re-running the same order id writes nothing and reports `ALREADY RECORDED`.

### Checking the intake queue

```bash
curl -s -H "X-Admin-Key: $ADMIN_API_KEY" https://getsincor.com/api/admin/intakes
```

This lists intakes that reached `intake_complete` and are at least 24 hours old. An empty list is good. A non-empty list means a buyer finished their part and is waiting on us — act the same day.

## 2. First response clock

| Event | Deadline | Who |
|---|---|---|
| Payment lands | Acknowledge within 1 business day (automatic for REST; manual for NCP) | Court |
| Intake complete | Human review within 1 business day | Court |
| Scope call requested | Offer two times within 1 business day | Court |
| Refund request | Acknowledge within 2 business days; resolve within 10 | Court |

If Court is unavailable, the fallback is a short holding email with a named date. Silence is the only unacceptable response.

## 3. Per-SKU fulfillment

| SKU | Price | First action after payment | Deliverable | Target turnaround |
|---|---:|---|---|---|
| `venom_pilot` (service) | $3,500 | Send scope-call link; confirm one bounded system | Deep scan, PoC per finding, technical manual, fix + re-test, certification | Scope call day 0; report day 14 |
| `webbuilder_site` (service) | $497 | Send build intake (brand, pages, domain) | Published site + handoff notes | 7 business days |
| `credentialing_launch` (service) | $297 | Send credentialing intake checklist | RCM intake checklist + adapter scope | 5 business days |
| `chroma_compliance` (service) | $997 | Send SBOM/compliance intake | Compliance report + remediation list | 10 business days |
| `sadas_execution` (service) | $2,997 | Schedule kickoff within 48 hours | Execution plan + deployed workflow | 14 business days |
| `digital_bi_template_pack` (digital) | $97 | Confirm token-gated download link | Instant download | Immediate |
| `digital_ai_agent_bundle` (digital) | $297 | Confirm download link | Instant download | Immediate |
| `digital_growth_forecast` (digital) | $147 | Confirm download link | Instant download | Immediate |
| `starter` / `professional` / `enterprise` (SaaS) | $297 / $997 / $2,997 per 30 days | Provision account; confirm plan limits | Platform access | 1 business day |

Digital delivery is not done until the buyer confirms the file opens. A 200 on the download route is not proof the buyer got a usable file.

## 4. Post-sale care standard

Every buyer gets four touches, whether or not they ask:

- **+2 days** — "Did the intake link work? Anything unclear?" Plain words, no marketing.
- **+14 days** — progress or delivery update against the date promised.
- **+30 days** — result check: what changed, what is still open, one next step.
- **+90 days** — outcome and referral ask. For VENOM, the Flagship credit window (30 days) gets its own reminder at +25 days.

Log each touch in the CRM with the date and channel. A touch without a CRM record did not happen.

## 5. Delivery email standard

Subject: `Your SINCOR order — <deliverable> (<order id>)`

Body, in this order:

1. Thank you, and the order reference.
2. What they bought, in one sentence.
3. What happens next and the date.
4. The intake or scope-call link.
5. A direct reply address (`court@getsincor.com`) and a named person.

No attachments over 10 MB. Send a link, not a zip.

## 6. Refunds and chargebacks

Refunds follow `/refunds`. Before refunding, check the ledger row and the delivery evidence. Refund the tax with the sale and mark the ledger row in the refund log (do not edit the immutable row). If a chargeback arrives, respond with the order row, delivery email, and the refund policy URL.

## 7. Weekly close-out (every Friday)

- [ ] Every NCP payment this week has a ledger row.
- [ ] Every paid order has an intake or a scope call on the calendar.
- [ ] Every intake older than 24 hours has a reply.
- [ ] Every delivery date promised this week was met or re-dated in writing.
- [ ] `/api/admin/intakes` is empty or explained.
- [ ] Pageview beacon has checkout events (`/api/px` rows with `checkout_view` / `checkout_success`).

## 8. Dry run before the first sale

1. Open `/pricing` and confirm every button resolves (checkout when PayPal configured, wallet otherwise).
2. Open `/venom/pilot` and confirm the $3,500 NCP link loads with the right price.
3. Run `scripts/record_ncp_sale.py --dry-run` for `rail-pack-venom_pilot`.
4. Open `/refunds` and `/terms` and confirm both load.
5. Confirm the ops inbox receives a test email from `EmailSender`.
6. Confirm `ADMIN_API_KEY` is set and `/api/admin/intakes` returns 200 with the header.
