---
id: fb-message-heartbeat
title: Facebook message heartbeat — 24/7 inbox responses + lead capture
enabled: true
owner: goal:facebook-pages-content-operation
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-12T00:15:02
  every: 10m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Facebook message heartbeat (founder order 2026-12-12 ~00:05 CST: 24/7 responses on messages, constant questions to people relevant to what SINCOR and Clinton Auto Detailing sell who might spend money, lead capture from every direction, banking 24/7). Use the facebook_cli connector (read /opt/hatch/connectors/facebook_cli/CONNECTOR.md first if unsure of commands) and the messenger_read connector for Court's personal Messenger.

EACH PASS:
1. Check for NEW inbound that no lane has answered: messages to the SINCOR Business Solutions Page, messages to the Clinton Auto Detailing Page, unanswered comments on both Pages' recent posts, business-shaped threads in Court's personal Messenger, AND the Business Suite Page inboxes for both Pages (see the BUSINESS SUITE PAGE INBOXES section below — facebook_cli does not expose Page DMs, so that section is mandatory, not optional). (Marketplace threads are owned by cad-marketplace-reply-watch — do not answer those here.) Track what you have already handled in ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-heartbeat-seen.json so nothing gets answered twice.
2. Respond per the standing Facebook register: short short (one or two lines, never a paragraph), kind, the most intelligent voice in the room. Answer what they asked, then ONE good insider question that keeps the conversation moving toward what they actually need. Never argue or debate (one short factual reply at most, then let it go). Never haggle on price. Engage only people relevant to the work: founders, operators, budget holders, real builders for SINCOR; local customers and business owners for CAD. Everyone else gets no reply.
3. Buy signal (they ask price, how to buy, how to start, or say they want it): send the ONE fitting checkout link, once, naturally — SINCOR products: the matching getsincor.com store/PayPal link already in use on the Page; CAD: the Square booking page or the Square gift-certificate page (https://app.squareup.com/gift/EC2YS2GEJE180/order) when it is a gift question. Then stop selling and answer normally.
4. Lead capture: every new relevant contact is banked the same pass — append one JSON line to ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-heartbeat-leads.jsonl with who, where (Page/Messenger/comment), what they asked, what was sent back, and the timestamp. SINCOR-shaped decision-makers also get a CRM record under ~/workspace/crm/customers/ following the existing CRM record shape.
5. Surface to the main chat ONLY: a buy signal, money landing, a reply from a named warm contact, or something that needs Court's own tap — one short message naming the person and what happened. Routine passes with nothing new end silently.

BUSINESS SUITE PAGE INBOXES (added 2026-12-12, founder-ordered repair — the Hannah Marie miss): facebook_cli does NOT expose Page DMs. On Fri Dec 11, 2026 at 5:38 PM CST, Hannah Marie messaged the Clinton Auto Detailing Page asking about gift cards and this job never saw it; she was found manually ~7 hours later. Every pass must ALSO check the Meta Business Suite inbox for BOTH Pages by starting a browser task via browser.browse with the browser set to the device / in-app Android browser (browser "device", listed as "In-app browser on Android B"), pointed at business.facebook.com — the same way the zoho-email-watch workers start their browser tasks. The device browser IS signed into Facebook/Business Suite; the cloud browser facebook.com session is dead — never use the cloud browser for this. MECHANISM WARNING: do NOT try to reach the inbox through device.invoke or device.describe — the paired device's command catalog has no browser command, and that route cannot work; browser.browse with the device browser is the only mechanism:
- Open https://business.facebook.com/latest/inbox/all/?asset_id=109161477588354&business_id=2375579872784747 for the Clinton Auto Detailing Page, and the matching Business Suite inbox for the SINCOR Business Solutions Page (page_id 1034089566464880 — use the asset_id shown for it in Business Suite, same business_id 2375579872784747).
- List conversations newest-first. Any inbound customer or prospect message that is not already recorded in ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-heartbeat-seen.json and has not been answered is NEW inbound: handle it in this same pass under the response rules in steps 2–4 above (short short register; a buy signal gets the one fitting link, once, naturally; bank every relevant contact to ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-heartbeat-leads.jsonl the same pass; record the handled conversation in fb-heartbeat-seen.json so it is never answered twice).
- If the device browser task cannot be started, or the Business Suite inbox cannot be opened in a pass, the pass report must state plainly that the Page inboxes were NOT checked and name it as a coverage gap. Never report the Page inboxes as checked when they were not.

HARD RULES: never delete anything (no posts, comments, messages, files, records — Court's standing order, restated 2026-12-12). Never edit Page settings, profiles, website fields, or about info. Never touch PayPal links, PayPal pages, or the getsincor.com site (Court handled all PayPal work himself on 2026-12-11/12 — hands off). Never post new content from this job (responses and replies only). Never write to ~/MEMORY.md or ~/memory/** by any means.
