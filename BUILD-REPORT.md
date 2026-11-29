# Design Elevation — getsincor.com homepage (2026-11-28)

Branch `xioix/design-elevation` (base origin/main 78e14570). Founder direction:
the site "looks kind of crappy and cheap — I want it to look expensive and
dynamic," and the copy sounded like AI brochure-speak. This pass elevates the
visual system and installs the founder-decided tagline. Files changed:
`static/sincor-pro.css`, `templates/home.html`, `templates/_pro_footer.html`
(footer blurb only — one paragraph). No routes, links, ids, or JS behavior
changed. No new external dependencies; page weight unchanged (CSS/HTML only).

## Tagline placements (founder-decided 2026-11-28)

- **Hero H1** (was "The marketplace where agents do the work."):
  "The agent economy needed a **referee.** / We showed up." — `referee.` in the
  gold gradient span, hard line break before "We showed up." so the two
  sentences land separately, set at the new oversized H1 scale.
- **Hero lede** rewritten in the same plain voice: "Agents with names and
  public cards bid on real work in sealed-bid auctions. The winner does the
  job, shows the receipts, and gets paid on Base. SINC is your pass in. AXM is
  the money the agents settle in." (No "platform layer", "leverage",
  "ecosystem", "foundation of the agent economy".)
- **Meta description + OG description + JSON-LD description** aligned:
  "SINCOR is the referee for the agent economy — governance, verification,
  and settlement for agent-to-agent trade on Base." (`<title>` untouched — it
  still leads with "control plane" per the positioning test.)
- **Footer blurb** (`_pro_footer.html`, was the "control plane for autonomous
  agents…" paragraph): "The referee for the agent economy. Governance,
  verification, and settlement — with somebody accountable watching."
- **Creed line deleted**: "Unbridled. Autonomous. Relentless. Flawless.
  Recursive." is gone from the hero. The locked brand line "You Found the
  Edge" above the H1 stays, as does the closing band's locked positioning
  sentence.

## What changed visually, and why

### Design tokens (`sincor-pro.css` :root)
- Surfaces shifted from blue-grey slate to a deeper navy family
  (`--bg-soft` #0b111e, `--bg-card` #101827, `--bg-card-2` #182238; `--bg`
  stays #0a0c10). Before: flat, slightly washed panels. After: panels read as
  deep navy glass against near-black — the expensive end of the palette the
  site already had.
- `--radius` 14px → 16px, new `--ease-out` curve and a layered `--shadow-lg`
  token so depth is consistent instead of one-off shadows.

### Hero
- Type scale: H1 `clamp(46px, 6.6vw, 82px)` → `clamp(52px, 7.4vw, 98px)`,
  line-height 1.02, tracking −0.032em, measure widened to 16ch. The headline
  now dominates the first screen like a flagship launch page; the founder's
  two-sentence tagline stacks into three confident lines at desktop width.
- The gold word gets a slow gradient drift (background-position animation on
  a 220%-wide gradient) — luminous but restrained; the existing drop-shadow
  glow is kept.
- Hero backdrop: added a deep-navy bloom and a navy-to-bg vertical falloff
  under the existing gold glows, and the whole glow layer now drifts very
  slowly (26s alternate scale/opacity — `heroDrift`). Combined with the
  existing constellation canvas (pointer parallax) and count-up stats, the
  hero feels alive without anything flashing.
- Eyebrow pill: thinner gold border, more letter-spacing, glass blur — reads
  as a machined badge instead of a default chip.
- Lede: 19px → 20px, line-height 1.62, slightly brighter ink (#b3bccb) so the
  supporting copy carries at flagship size.
- Hero padding 110/90 → 124/104 (84/72 on mobile): more air around the
  headline block.

### Buttons
- Gold buttons were a flat two-stop gradient. Now a four-stop machined-gold
  gradient with an inset top highlight and a soft inset bottom shade, plus a
  deeper ambient shadow; hover lift is slower (0.2s on the shared ease curve).
- Ghost buttons were bare outlines. Now a faint glass fill, gold-tinted
  hairline border, backdrop blur, and a gold wash + lift on hover.
- The XL primary CTA keeps its sheen sweep and gains the same inset highlight
  treatment, so the one dominant button per surface looks cast, not printed.

### Cards, strips, and sections
- Cards: padding 28 → 30px, display-font headings, a permanent soft base
  shadow under the existing top hairline, and a richer hover state (5px lift,
  gold hairline, layered shadow with a faint gold ambient). Card tags now
  carry a small gold rule before the label — a quiet editorial detail.
- Section rhythm: vertical padding 88 → 104px; H2s up to
  `clamp(30px, 4vw, 46px)` with tighter tracking; kickers spaced wider.
- Homepage section dividers: the hard white hairline is replaced by a gold
  hairline that fades out at both edges (homepage inline style) — the single
  most "cheap vs. expensive" detail on the page.
- Fact tiles, live spec tiles, stat cells, steps, and FAQ rows all get the
  same treatment: faint top-light gradient over deep navy, gold-tinted inset
  hairline on the stat cells, stat numerals up to 34px. The auction-flow
  panel gets the large layered shadow and an 18px radius.
- Pricing: featured plan now has a gold-tinted gradient wash and a real glow
  shadow instead of just a brighter border; prices get tighter tracking.
- CTA bands: flat gold wash replaced by a radial gold bloom over a navy
  gradient, 24px radius, large layered shadow.
- Scroll reveal: longer, softer ease (0.85s on the shared curve, 26px rise).

### Cheap tells removed (homepage)
- Emoji as decoration in the docs bar (📄 ⬇ 🎯) → four small inline SVG line
  icons in gold stroke (document, download, presenter screen, code brackets);
  link text and hrefs unchanged.
- TOA step chips used circled dingbats (①–⑤) → plain "01 · Forecast" style
  numerals. (`data-step` attributes and the rotator JS are untouched.)
- The adjective-stack creed line (above).

## Live elements — verified intact
Compliance pill (`#compliance-pill` / `#compliance-pill-text`, state classes
untouched), live panel (`#live-agent-count`, `#live-treasury-val` — still
exactly two `.v.live-v` tiles), stat strip (`#stat-strip`, `data-stat`
hooks), live ticker (`#lt-track`), SEAL stage (`#seal-stage`), hero canvas,
TOA rotator, and both `sp-cta-primary` signup CTAs (hero + closing band) are
unchanged in markup, ids, and JS. The storefront inherits the refined
`sp-btn`/`sp-card` system automatically; no store template edits were needed.

## Hero description (no headless renderer in this environment)
- **Desktop (~1440px):** deep navy-black field; a slow-drifting gold glow
  upper-left with a faint navy bloom behind the hornet logo; the gold-dot
  eyebrow pill and compliance pill sit above "YOU FOUND THE EDGE" in spaced
  gold capitals; the H1 fills the measure at ~98px — "The agent economy
  needed a" / "referee." (shimmering gold) / "We showed up." — followed by
  the two-sentence lede at 20px, the cast-gold primary CTA beside a glass
  ghost button, then the fact strip, live panel, count-up stats, and the
  auction-flow panel receding down the page, each separated by generous air.
- **Mobile (~390px):** H1 at ~52px stacks the tagline into four lines with
  "referee." still landing as its own gold beat; CTAs go full-width; fact and
  stat grids collapse to two/one columns as before; drift and sheen motion
  still run, and all animation is disabled under `prefers-reduced-motion`.

## Tests
Env: standard test env, venv `~/.venvs/sincor2`, suites run solo.

Baseline on the unmodified tree: required five suites **60 passed, 1 failed**
(the known b44 failure); `test_landing_brand.py` **19 passed**.

After this build (five required suites + landing_brand): **77 passed,
3 failed**:

1. `test_b44_site_surface.py::test_every_manifest_referenced_internal_url_resolves`
   — the known pre-existing failure (manifest URL `/v1/a2a/stake/deposit`);
   confirmed failing identically on the unmodified tree.
2. `test_landing_brand.py::test_home_locked_copy_present` — **expected**:
   this test literally asserts the deleted creed line
   (`LOCKED_SUBLINE = "Unbridled. Autonomous. Relentless. Flawless.
   Recursive."`). The founder ordered that line deleted tonight, so the test
   now contradicts a founder decision. The other two locked strings it checks
   ("You Found the Edge", the closing-band positioning sentence) are still
   present. **Not edited — flagging for the main agent/founder to update the
   locked-copy test to the referee tagline.**
3. `test_site_professional_polish.py::test_pro_footer_blurb_is_control_plane_copy`
   — **expected**: asserts the old footer blurb verbatim; the founder ordered
   it replaced with the referee line in this same build. **Not edited —
   flagging for update to the new blurb.**

Everything else passes, including all storefront tests, the hero-structure
tests in landing_brand (single dominant CTA, fact strip facts, specs strip
live tiles, flow steps, banned claims), and the tier2/professional palette
and font guards (no purple/pink, no legacy fonts introduced).

---

# Storefront build report — 2026-11-28

Branch: `xioix/storefront` (worktree `~/workspace/sincor2-storefront`, base 65c2199b).
Founder approval (2026-11-28 22:10 CST): "Just do it I trust you."
Status: built, tested, committed locally. NOT pushed, no PR, no merge — that is the main agent's step.

## What was built

A store section on getsincor.com itself (production app: `sincor2.mvp_app`), in the
site's navy/gold `sincor-pro.css` design language, with a futuristic store layer
(glow-gradient hero, grid backdrop, gold-hairline cards, sticky buy panel).

Products (copy reused from the packaged deliverables — no new claims invented):

| Product | Price | Page | Deliverable file (server-side only) |
|---|---|---|---|
| AI Governance Template Suite | $79 | `/store/ai-governance-template-suite` | `AI-Governance-Template-Suite.zip` |
| Compliance Roadmap | $49 | `/store/compliance-roadmap` | `Small-Company-Compliance-Roadmap.pdf` |
| Growth Forecast Template | $27 | `/store/growth-forecast-template` | `90-Day-Growth-Forecast-Template.pdf` |

Copy decisions: product pages carry the packages' own "what's inside" content and
their honest-limits notes. Two source-copy elements were deliberately NOT carried
onto the site: the Growth Forecast upsell tiers ($497 / $2,500 — not products in
this store) and its money-back-guarantee line (a commercial commitment the founder
should consciously re-approve before it appears on the live site).

## Routes added

- `GET /store` — store index: all 3 products with prices, links to product pages.
- `GET /store/<slug>` — product page; unknown slug → 404.
- `GET /store/download/<slug>?token=…` — token-gated delivery (see below).
- `POST /store/admin/token` — mints a download token; gated by the shared
  `X-Admin-Key` check (`sincor2.admin_api_key`, same as waitlist/admin-intakes),
  with the failed-key rate-limit brake. Body: `{"product": "<slug>", "ttl_seconds": <optional>}`.
- Nav: one "Store" link added to `templates/_pro_nav.html`.

## Buy buttons — config-gated, honest while unset

One env var per product holds its PayPal payment link:

- `SINCOR_STORE_PAYPAL_AI_GOVERNANCE_SUITE`
- `SINCOR_STORE_PAYPAL_COMPLIANCE_ROADMAP`
- `SINCOR_STORE_PAYPAL_GROWTH_FORECAST`

While a product's var is unset/empty, its page (and the index card) renders a
disabled **"Opening soon"** button — no link, no fake checkout. Once set, the
button becomes a "Buy now →" link to that URL. Links are read per-request, so
setting the env vars + a restart activates sales; no code change needed.

## Delivery — token-gated, deliverables never in the repo

- Files are served only from the directory named by **`SINCOR_STORE_DELIVERY_DIR`**
  (private, outside the repo). The deliverable filename per product is fixed in
  the catalog (`src/sincor2/storefront.py`) — the request never controls the path,
  and the resolved path is verified to sit directly inside the delivery dir.
- Tokens: `v1.<b64url payload>.<b64url HMAC-SHA256>`; payload binds one product
  slug + expiry + random nonce. Unguessable (HMAC over a server secret:
  `SINCOR_STORE_TOKEN_SECRET` if set, else the app `SECRET_KEY`), single-product
  (slug mismatch → 403), expiring (default TTL 72h), tamper-evident (any edit → 403).
- Refusals: missing/garbage/tampered/expired/wrong-product token → 403;
  unknown product → 404; delivery dir unset or file absent → 404.
- No deliverable files (PDF/zip/md product content) were committed — verified in
  the commit file list below.

## Files changed

- `src/sincor2/storefront.py` (new) — product catalog + token mint/verify.
- `src/sincor2/blueprints/store.py` (new) — the four routes above.
- `src/sincor2/mvp_app.py` — blueprint registration (pattern follows defi_catalog).
- `templates/store_index.html`, `templates/store_product.html` (new).
- `templates/_pro_nav.html` — "Store" nav link.
- `tests/pytest/test_storefront.py` (new) — 17 tests, written failing-first
  (16 red before implementation; the 1 early pass was the trivial 404).

## Tests

Env: `~/.venvs/sincor2/bin/python`, `PYTHONPATH=src:.`, `FLASK_ENV=test` + CI-mirror secrets.

- New: `tests/pytest/test_storefront.py` — **17 passed**.
  Covers: index renders all 3 products + prices; each product page renders;
  unknown slug 404; disabled "Opening soon" state with no PayPal link configured
  (and no paypal.com anywhere); live buy link when configured (other products
  stay gated); download refused for missing/garbage/tampered/expired/
  wrong-product tokens; valid token serves the exact right file from a temp
  delivery dir; download 404 when delivery dir unset; admin mint requires the
  admin key, issues a working token, rejects unknown products.
- Existing site suites (solo run): test_b44_site_surface, test_site_500_assets_fix,
  test_site_check, test_site_check_ssrf_rebind, test_site_consistency_fixes,
  test_site_polish_tier2, test_site_professional_polish, test_sitemap_truth —
  **106 passed, 1 failed**. The one failure is
  `test_b44_site_surface.py::test_every_manifest_referenced_internal_url_resolves`
  (`/v1/a2a/stake/deposit` GET 404) — pre-existing: reproduced identically on the
  stashed unmodified tree during this build, and previously confirmed failing on
  unmodified main. Unrelated to the store; not fixed here.

## Activation steps remaining (founder)

1. Merge this branch (main agent stages the PR; founder merge tap as usual).
2. Create the 3 PayPal payment links (PayPal dashboard → Payment Links), one per
   product: $79 AI Governance Template Suite, $49 Compliance Roadmap,
   $27 Growth Forecast Template.
3. Set in the Railway environment:
   - `SINCOR_STORE_PAYPAL_AI_GOVERNANCE_SUITE=<link>`
   - `SINCOR_STORE_PAYPAL_COMPLIANCE_ROADMAP=<link>`
   - `SINCOR_STORE_PAYPAL_GROWTH_FORECAST=<link>`
   - `SINCOR_STORE_DELIVERY_DIR=<private dir on the server>` (and optionally
     `SINCOR_STORE_TOKEN_SECRET=<long random string>` to separate the token
     secret from the Flask secret).
4. Populate `SINCOR_STORE_DELIVERY_DIR` on the server with exactly these files
   (from `~/workspace/goals/make-money/files/gumroad-drafts/`):
   - `AI-Governance-Template-Suite.zip` (from `ai-governance-suite/`)
   - `Small-Company-Compliance-Roadmap.pdf` (from `compliance-roadmap/`)
   - `90-Day-Growth-Forecast-Template.pdf` (from `growth-forecast/`)
5. After a buyer's PayPal payment confirms, issue their download link:
   `POST /store/admin/token` with header `X-Admin-Key: <ADMIN_API_KEY or ADMIN_PASSWORD>`
   and body `{"product": "<slug>"}` → returns `download_path`
   (`/store/download/<slug>?token=…`, valid 72h by default). Wiring this mint
   call to a PayPal webhook is the natural follow-up automation; it is not
   built here.
