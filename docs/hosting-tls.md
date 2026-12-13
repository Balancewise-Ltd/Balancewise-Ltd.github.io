# Hosting and TLS: balancewises.io

The corporate site is served by **GitHub Pages** (repository
`Balancewise-Ltd/Balancewise-Ltd.github.io`, branch `main`, path `/`, custom
domain from `CNAME`). DNS is on **Cloudflare** (`guy`/`angelina.ns.cloudflare.com`).
GitHub Pages obtains and renews the site's Let's Encrypt certificate itself.

## Incident: HTTP 526 on every page (2026-12-12)

Observed (read-only checks, 2026-12-12 ~22:40 UTC):

| Check | Result |
|---|---|
| `https://balancewises.io/`, `/legal/`, `/privacy/`, `/data-rights/` and all other policy routes | Cloudflare **526** (invalid origin certificate) |
| Public DNS for apex and `www` | Cloudflare anycast addresses, so the records are **proxied** (orange cloud) |
| Certificate GitHub Pages presents (direct to `185.199.108.153`, SNI `balancewises.io`) | Let's Encrypt `YR2`, SAN `balancewises.io, www.balancewises.io`, **notAfter 2026-12-12 16:55:22 UTC (expired)** |
| GitHub Pages API `https_certificate.state` | **`bad_authz`**: "The ACME authorization is in a bad state. We need to start over." |
| GitHub Pages API `protected_domain_state` | `unverified` |
| Repository content | All 24 pages present; 0 broken internal links; every `balancewises.io/...` path linked from BSCAN, Wisers, Console and Admin exists |

So Cloudflare is doing the right thing: it validates the origin certificate
(Full (strict)) and refuses an expired one. The page content is fine. The fault
is that the origin certificate was not renewed.

GitHub documents that Pages certificate issuance and renewal need the domain's
DNS to resolve **directly** to GitHub Pages. A proxied record answers with
Cloudflare addresses instead. The observed `bad_authz` state while the records
are proxied is consistent with that, but this record does not claim a proven
cause beyond the observations above.

## Fix (production change: owner only)

Do **not** switch Cloudflare SSL to *Flexible* or *Full* (non-strict). Either
would hide the 526 by accepting an expired or invalid origin certificate, which
weakens TLS.

1. **Cloudflare → DNS:** set these records to **DNS only** (grey cloud), with
   exactly these values:

   | Type | Name | Content |
   |---|---|---|
   | A | `@` | `185.199.108.153`, `185.199.109.153`, `185.199.110.153`, `185.199.111.153` (four records) |
   | AAAA | `@` | `2606:50c0:8000::153`, `2606:50c0:8001::153`, `2606:50c0:8002::153`, `2606:50c0:8003::153` (four records) |
   | CNAME | `www` | `balancewise-ltd.github.io` |

   Remove any other A, AAAA or CNAME records for `@` or `www`. Leave MX, TXT
   and the subdomains (`bscan`, `api-bscan`, `console`, `admin-bscan`, and so
   on) unchanged.
2. **GitHub → repository Settings → Pages:** clear the custom domain, save, then
   re-enter `balancewises.io` and save. This restarts the ACME order that is
   stuck in `bad_authz`. Wait until the DNS check is green and the certificate
   is issued (usually minutes, at most about an hour). Then make sure
   **Enforce HTTPS** is ticked.
3. **Verify:** run `python3 -I scripts/verify_hosting.py`. It must report 0
   failures (a new origin certificate valid for at least 21 days, and HTTP 200
   on every policy route).
4. **Recommended: verify the domain** for the organisation (GitHub →
   organisation Settings → Pages → *Add a domain*, then add the TXT record it
   gives). This turns `protected_domain_state` from `unverified` to `verified`
   and prevents another account from claiming the domain on Pages.

### Keep the records DNS-only

Turning the proxy back on is expected to block the next automatic renewal (the
certificate lasts 90 days), so the site would return 526 again. GitHub Pages
already provides a CDN, HTTPS redirect and a publicly trusted certificate for
this static site. Cloudflare Turnstile on `/enquire/` keeps working because it
loads from `challenges.cloudflare.com` and does not depend on proxying.

If Cloudflare proxy features are ever required here, the site needs an origin
whose certificate does not depend on public HTTP validation, such as Cloudflare
Pages or Workers static assets. Make that a separately approved hosting
change, not an SSL-mode change.

## 19-Route Zero-`'unsafe-inline'` CSP, Referrer Policy & Client Resilience (`D-08` / `D-26`)

Under Balancewise's authoritative infrastructure classification (`D-26` / `R1A`)
and DNS-only Pages TLS renewal rule (`D-08`), `balancewises.io` and
`www.balancewises.io` are served directly from unproxied **GitHub Pages** so
Let's Encrypt HTTP-01 ACME validation and 90-day automatic origin certificate
renewal never regress to Cloudflare HTTP 526. Because unproxied GitHub Pages
does not expose custom HTTP response headers, browser content-security and
referrer controls are delivered deterministically via `<head>` `<meta>` tags
across all **19** corporate and legal/policy routes (`ROUTES` in
`scripts/verify_hosting.py`):

1. **Zero-`'unsafe-inline'` and zero-`'unsafe-eval'` `<meta http-equiv="Content-Security-Policy">`:**
   - **17 static informational & legal routes** (`/`, `/legal/`, `/privacy/`,
     `/data-rights/`, `/terms/`, `/cookies/`, `/children/`, `/guidelines/`,
     `/refunds/`, `/accessibility/`, `/licenses/`, `/services/`, `/staffing/`,
     `/ai/`, `/team/`, `/apply/`, `/contact/`):
     `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'none'; manifest-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; upgrade-insecure-requests`
   - **`/unsubscribe/` (`unsubscribe/index.html`):** same strict zero-inline
     baseline with `connect-src https://api-bscan.balancewises.io`.
   - **`/enquire/` (`enquire/index.html`):** same strict zero-inline baseline
     with `script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; connect-src https://api-bscan.balancewises.io https://challenges.cloudflare.com`
     for explicit Cloudflare Turnstile verification and enquiry intake.
   - All inline `<style>` blocks (extracted to `/css/legal.css`), inline
     `style="..."` attributes, inline executable `<script>` blocks, and `on*=`
     event attributes are eliminated across all 19 routes. Schema.org JSON-LD
     `<script type="application/ld+json">` data blocks on `/` and `/contact/`
     are non-executable per HTML5 §4.12.1 / W3C CSP3 §6.7.3 and are validated
     as strict JSON by `scripts/verify_hosting.py`.
   - **W3C CSP3 `<meta>` enforcement boundary:** W3C CSP Level 3 `<meta>`
     delivery enforces XSS, script, stylesheet, image, font, network
     (`connect-src`), iframe (`frame-src`), plugin (`object-src 'none'`),
     `base-uri 'self'`, `form-action 'self'`, and `upgrade-insecure-requests`
     controls in the browser, whereas framing directives (`frame-ancestors`),
     `report-uri` / `report-to`, and `sandbox` require HTTP response headers
     that are not configurable on unproxied GitHub Pages.
2. **Referrer policy:** every route sets
   `<meta name="referrer" content="strict-origin-when-cross-origin">`;
   `/unsubscribe/` additionally clears `#token=` from `location.hash` via
   `history.replaceState` before rendering and sends its API request with
   `referrerPolicy: 'no-referrer'` and `credentials: 'omit'`.
3. **Interactive API resilience & input hygiene (`js/enquire.js`, `js/unsubscribe.js`):**
   - `15_000 ms` `AbortController` timeout on every `fetch(...)` call with an
     explicit British English timeout message if the backend hangs.
   - Unicode `.normalize('NFC')` normalisation and ASCII control-character
     (`\u0000`–`\u001F`, `\u007F`) stripping on submitted text, email and token
     fields (with zero unapproved CORS request headers per `cicd-standard.md` §4).
   - Explicit HTTP `429` rate-limit handling parsing `Retry-After` (delta
     seconds or HTTP-date) and surfacing the wait duration to the user.

## Monitoring, static budgets and offline policy-page verification

`scripts/verify_hosting.py` (Python standard library, read-only, fail-closed)
verifies both live TLS/HTTP availability across all 19 corporate and
legal/policy routes and offline static HTML/CSP/budget integrity:

- **19-route CSP, referrer, zero-inline & canonical policy gates:** fails closed
  if any route is missing `<meta http-equiv="Content-Security-Policy">` or
  `<meta name="referrer" content="strict-origin-when-cross-origin">`, contains
  `'unsafe-inline'` or `'unsafe-eval'`, contains any `<style>` block, `style=`
  attribute, executable inline `<script>`, or `on*=` event handler, or contains
  protocol-relative / double-slash `balancewises.io//` canonical or internal URLs.
- **Static asset size budgets:** enforces `<= 512 KiB` (`524,288` bytes) per
  first-party `.html`, `.css`, and `.js` file, `<= 750 KiB` (`768,000` bytes)
  vendor ceiling for `js/vendor/three-r128.min.js`, and `<= 15 MiB`
  (`15,728,640` bytes) total corporate static site budget (excluding the
  standalone `Public/` coursework archive).
- **Offline CI / pre-push check:** `python3 -I scripts/verify_hosting.py --offline-repo . --strict-hygiene`
- **Unit & failure-injection regression suite:** `python3 -I -m unittest discover -s tests -v`
- **Live TLS & route check:** `python3 -I scripts/verify_hosting.py` (fails when
  the origin certificate is within `--warn-days`, default 21, of expiry, any of
  the 19 corporate/policy routes returns non-200, or any live HTML response
  violates the CSP/referrer/zero-inline policy). Scheduled daily at `06:00 UTC`
  via `.github/workflows/monitor-hosting.yml` (read-only `contents: read`, zero
  external Marketplace actions, immutable checkout verification, non-deploying,
  manual `workflow_dispatch` supported) once integrated on `main`, giving three
  weeks' warning before any repeat certificate outage.
