# How to install and license AntiVenom

AntiVenom is SINCOR's browser extension. It screens agent-payment pages
and signing prompts, so a person (or an agent driving a browser) gets a
check before a signature happens. Do not confuse it with ANTIVENOM, the
monitoring service; the names are close and the products are different.

## The tiers

| Tier | Price | Seats |
|---|---|---|
| Free | $0 | Base screening |
| Solo Pro | $60 per year | 1 seat |
| Team Pro | $96 per device per year | Per-device seats |
| Enterprise Domain | By arrangement | Domain-wide, issued manually |

## Install

1. Open the AntiVenom page: https://getsincor.com/antivenom
2. Follow the page's link to the Chrome Web Store listing and add the
   extension to Chrome.
3. Pin it, so its verdict is visible before you sign anything.

## Buy a paid tier

1. On https://getsincor.com/antivenom, choose Solo Pro or Team Pro.
2. Check out with PayPal. PayPal is SINCOR's only fiat rail; the store's
   AntiVenom links are PayPal payment links.
3. After your payment is confirmed, SINCOR issues your license key. Keys
   are currently issued by SINCOR after payment confirmation rather than
   by an automatic email, so keep your PayPal receipt until the key
   arrives.

## Activate

A license key is a signed token: a payload (license id, tier, seats,
issue and expiry times) plus an Ed25519 signature. The extension verifies
keys locally, on your machine. It makes no network calls to check a key.

1. Open the extension and find the license field (or use the activation
   page at https://getsincor.com/antivenom/activate).
2. Paste the full key, both segments, exactly as issued.
3. The extension verifies the signature and binds the key to this
   device's fingerprint. A license with N seats holds at most N distinct
   active device bindings.

## Seats, moves, and recovery

- **Moving to a new device** uses a seat. If your seats are full, the old
  binding has to be released first; contact SINCOR through
  https://getsincor.com/contact
- **Lost key:** recovery reissue is done by email. Write from the buyer
  email on the license and SINCOR reissues it.
- **Expiry:** keys carry an `expiresAt`. When a key expires, paid features
  stop; renewal issues a fresh key. There is no live revocation list,
  because the extension is local-only by design: seat enforcement is
  binding plus expiry, exactly as the product page's FAQ states.

## Honest limits

- The extension checks what it can see: the page and the prompt in front
  of it. It is a screening layer, not a guarantee, and it is not
  insurance.
- Keys issued against a restarted development issuer stop verifying; that
  only affects test keys. Production keys are signed with the production
  signing key and verify for their full term.
