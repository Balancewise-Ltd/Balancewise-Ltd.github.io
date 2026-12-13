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

## Monitoring and offline policy-page verification

`scripts/verify_hosting.py` (Python standard library, read-only) checks both
live TLS/HTTP availability across all 19 corporate and legal/policy routes and
offline static HTML route, internal-link, cross-app `#anchor` (`/#services`,
`/#products`, `/#contact`) and mixed-content integrity:

- **Offline CI / pre-push check:** `python3 -I scripts/verify_hosting.py --offline-repo .`
- **Unit regression suite:** `python3 -B -m unittest discover -s tests -v`
- **Live TLS & route check:** `python3 -I scripts/verify_hosting.py` (fails when
  the origin certificate is within `--warn-days`, default 21, of expiry or any
  of the 19 corporate/policy routes returns non-200). Scheduled daily at `06:00 UTC`
  via `.github/workflows/monitor-hosting.yml` (read-only `contents: read`, zero
  external Marketplace actions, non-deploying, manual `workflow_dispatch` supported)
  once integrated on `main`, giving three weeks' warning before any repeat
  certificate outage.
