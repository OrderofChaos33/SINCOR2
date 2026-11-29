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
