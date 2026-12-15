# Court's Email Voice and Cadence

**Owner:** Court Jansma. **Applies to:** every email sent in Court's voice from court@getsincor.com (outreach, follow-ups, replies, lead replies).
**Status:** mandatory gate. Nothing goes out until `scripts/humanize_check.py` passes on it.

Court's rule (2026-12-15): "the worst case scenario is my emails going out look like AI wrote them". Two tells he named are a double long dash and "talking about what you're not". Everything in his voice runs through the humanizer first.

## Hard bans

1. No em dashes (—), en dashes (–) or double hyphens. Use a comma, a period or parentheses.
2. No negation-first framing. These are out: "not just", "not only", "rather than", "instead of", "does not fix", "it isn't X, it's Y", "the other half is", "That covers X. The other half is Y." Say plainly what the thing does. If a contrast truly matters, say it in a normal sentence without the contrast template.
3. No AI filler phrases: "right shape", "strong base", "natural next question", "concrete review target", "real signing surface", "That is a lot of surface", "genuinely", "robust", "landscape", "tapestry", "leverage", "in today's". The checker also flags stock wording ("Worth a 15-minute look", "I would want to know"); vary the wording on every send.
4. No boilerplate sentences reused across a batch. Each email gets its own sentences for the offer and the SEAL description, written fresh. The checker compares emails in a batch and fails on repeated sentences of eight words or more.
5. No stacked CTAs. One ask per email (the free scan, or the 15-minute call), never both plus the referral page.

## Voice

- Direct, plain, first person. Short sentences. Contractions are fine. Slightly irreverent, practical, confident. No corporate speak and no hype.
- Lead with one true, specific fact about the recipient's product, dated and sourced from public material. No guesses.
- Say the problem in one sentence in plain words. Spell out the three parts of the SEAL envelope in normal language ("the amount, who gets paid, and how long the approval lasts"), not as a stacked noun phrase.
- Make the ask easy to decline: a one-line "no" is fine.
- Only claim what getsincor.com claims. No invented audits, badges, customers or dates.
- Say whether a follow-up will come, and keep that promise. If the email says "I won't follow up", do not follow up.
- Sign-off block (exact):

```
Court Jansma
Founder and CEO, SINCOR Business Solutions LLC
court@getsincor.com
715 Park Pl, Clinton, IA 52732

Reply "unsubscribe" to never hear from me again.
```

Keep the postal line (CAN-SPAM) and the List-Unsubscribe header. Put the sign-off below a line containing only `---` so the checker ignores it.

## Cadence

- First touch: one email per prospect, business hours, plain text, from court@getsincor.com, reply-to the same address.
- One follow-up maximum, and only to prospects whose first email did not promise otherwise (batch 01, sent 2026-12-15, said "I won't follow up", so no follow-up for them). Follow-ups go out in-thread as a reply to the original.
- Stop for any prospect who replies, bounces or unsubscribes. Answer replies before anything else.
- Cap 10 to 15 first-touch sends per day. Never email court@getsincor.com with test traffic.
- Follow-ups go out Tuesday or Thursday at 10:00 ET.

## Workflow

1. Draft the email in Court's voice.
2. Run `python scripts/humanize_check.py --batch <folder>` and `python scripts/humanize_check.py <file>`.
3. Fix every flag. Rewrite, do not patch words.
4. Send through Resend with the postal footer, the List-Unsubscribe header and an idempotency key.
5. Log to the send log, then re-run the checker on the final text if anything changed.

## Recorded facts

- No earlier written notes of Court's email voice existed in the repo or the sandbox on 2026-12-15. The social-copy files (`docs/CONTENT_STANDARDS.md`, `prompts/sincor-social-copy-mastery-v2.md`) cover Farcaster, X and Facebook, not personal email. This file is the first written record; Court can amend it and the amendment wins.
