#!/usr/bin/env python3
"""Verify that balancewises.io is reachable over valid TLS end to end.

Why this exists
---------------
On 2026-12-12 every page (including /legal/ and /data-rights/, which all
Balancewise apps link to) returned Cloudflare HTTP 526. The GitHub Pages
origin certificate had expired at 16:55 UTC and its automatic renewal was
stuck in the ``bad_authz`` state while the DNS records were Cloudflare-proxied.
See docs/hosting-tls.md for the full record and the owner runbook.

What it checks (read-only; standard library only, no packages)
--------------------------------------------------------------
1. The certificate GitHub Pages itself presents for each hostname, by
   connecting straight to the GitHub Pages anycast address with SNI. This is
   the certificate Cloudflare validates in "Full (strict)" mode, so its
   expiry is the early-warning signal for a 526.
2. Optionally, the GitHub Pages API certificate state via the ``gh`` CLI
   (skipped when ``gh`` is not installed or not authenticated).
3. The public HTTP status of every policy route through normal DNS, with full
   certificate verification (never disabled).

Exit status is non-zero when any check fails, so it can run in CI or cron.

Usage:  python3 -I scripts/verify_hosting.py [--warn-days 21] [--skip-origin]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

HOSTS = ("balancewises.io", "www.balancewises.io")
# GitHub's documented Pages apex address; any of .108-.111 serves the same cert.
GITHUB_PAGES_IP = "185.199.108.153"
PAGES_REPO = "Balancewise-Ltd/Balancewise-Ltd.github.io"
# Every route the Balancewise apps link to (see the apps' footer/legal links).
ROUTES = (
    "/", "/legal/", "/privacy/", "/data-rights/", "/terms/", "/cookies/",
    "/children/", "/guidelines/", "/refunds/", "/accessibility/",
    "/licenses/", "/enquire/", "/services/",
)


def origin_cert_expiry(host: str) -> dt.datetime:
    """Return the notAfter of the certificate GitHub Pages serves for *host*.

    Verification is deliberately disabled for this single probe so that an
    already-expired certificate can still be read and reported; the probe
    sends no data and its result is never trusted for anything else.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((GITHUB_PAGES_IP, 443), timeout=15) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    # getpeercert() returns {} under CERT_NONE, so decode the raw certificate
    # with the stdlib's PEM decoder (private helper; no third-party packages).
    pem = ssl.DER_cert_to_PEM_cert(der)
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as fh:
        fh.write(pem)
        path = fh.name
    try:
        decoded = ssl._ssl._test_decode_cert(path)  # stdlib helper, read-only
    finally:
        os.unlink(path)
    return dt.datetime.strptime(decoded["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=dt.timezone.utc
    )


def pages_api_state() -> str | None:
    """Return GitHub's Pages certificate state, or None if gh is unavailable."""
    if not shutil.which("gh"):
        return None
    try:
        out = subprocess.run(
            ["gh", "api", f"repos/{PAGES_REPO}/pages"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    cert = json.loads(out).get("https_certificate") or {}
    return f"{cert.get('state')} (expires {cert.get('expires_at')})"


def route_status(url: str) -> int:
    """GET *url* with normal certificate verification; return the HTTP status."""
    req = urllib.request.Request(url, headers={"User-Agent": "balancewise-hosting-check"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:  # 4xx/5xx such as Cloudflare 526
        return exc.code
    except (urllib.error.URLError, OSError):
        return 0  # TLS or network failure


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--warn-days", type=int, default=21,
                    help="fail if the origin certificate expires within N days")
    ap.add_argument("--skip-origin", action="store_true",
                    help="skip the direct GitHub Pages certificate probe")
    args = ap.parse_args()
    failures = 0
    now = dt.datetime.now(dt.timezone.utc)

    if not args.skip_origin:
        for host in HOSTS:
            try:
                expiry = origin_cert_expiry(host)
            except OSError as exc:
                print(f"FAIL origin-cert {host}: {exc}")
                failures += 1
                continue
            days = (expiry - now).total_seconds() / 86400
            ok = days >= args.warn_days
            failures += not ok
            print(f"{'PASS' if ok else 'FAIL'} origin-cert {host}: expires "
                  f"{expiry:%Y-%m-%d %H:%MZ} ({days:.1f} days)")

    state = pages_api_state()
    if state is None:
        print("SKIP pages-api: gh CLI unavailable or unauthenticated")
    else:
        ok = state.startswith(("approved", "issued"))
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'} pages-api certificate: {state}")

    for route in ROUTES:
        code = route_status(f"https://balancewises.io{route}")
        ok = code == 200
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'} https://balancewises.io{route} -> {code or 'TLS/network error'}")

    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
