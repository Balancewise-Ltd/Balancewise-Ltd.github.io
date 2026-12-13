#!/usr/bin/env python3
"""Verify that balancewises.io is reachable over valid TLS end to end, and
verify static corporate & policy-page route/link/anchor integrity offline.

Why this exists
---------------
On 2026-12-12 every page (including /legal/ and /data-rights/, which all
Balancewise apps link to) returned Cloudflare HTTP 526. The GitHub Pages
origin certificate had expired at 16:55 UTC and its automatic renewal was
stuck in the ``bad_authz`` state while the DNS records were Cloudflare-proxied.
See docs/hosting-tls.md for the full record and the owner runbook.

What it checks (read-only; standard library only, no packages)
--------------------------------------------------------------
1. Offline mode (``--offline-repo <path>``): verifies every corporate and
   policy route exists on disk with a non-empty ``<title>`` and ``<main>``,
   zero mixed-content ``http://`` script/stylesheet/image assets, valid
   internal ``<a href="...">`` and ``balancewises.io`` apex links + ``#id``
   anchors across all corporate/policy pages, and cross-app anchors linked by
   BSCAN, Wisers, Console and Admin (``/#services``, ``/#products``,
   ``/#contact``). Also reports tracked hygiene artefacts (e.g. ``.DS_Store``;
   enforced fail-closed under ``--strict-hygiene``).
2. Online TLS probe: the certificate GitHub Pages itself presents for each
   hostname, by connecting straight to the GitHub Pages anycast address with
   SNI. This is the certificate Cloudflare validates in "Full (strict)" mode,
   so its expiry is the early-warning signal for a 526.
3. Optionally, the GitHub Pages API certificate state via the ``gh`` CLI
   (skipped when ``gh`` is not installed or not authenticated).
4. Online HTTP status of every corporate and policy route through normal DNS,
   with full certificate verification (never disabled).

Exit status is non-zero when any check fails, so it can run in CI or cron.

Usage:
  python3 -I scripts/verify_hosting.py [--warn-days 21] [--skip-origin]
  python3 -I scripts/verify_hosting.py --offline-repo . [--strict-hygiene]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import posixpath
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

HOSTS = ("balancewises.io", "www.balancewises.io")
# GitHub's documented Pages apex address; any of .108-.111 serves the same cert.
GITHUB_PAGES_IP = "185.199.108.153"
PAGES_REPO = "Balancewise-Ltd/Balancewise-Ltd.github.io"
# Every corporate and legal/policy route served by balancewises.io and linked
# across BSCAN, Wisers, Developer Console, Admin and customer emails.
ROUTES = (
    "/", "/legal/", "/privacy/", "/data-rights/", "/terms/", "/cookies/",
    "/children/", "/guidelines/", "/refunds/", "/accessibility/",
    "/licenses/", "/enquire/", "/services/", "/staffing/", "/ai/",
    "/team/", "/apply/", "/contact/", "/unsubscribe/",
)
# Cross-app deep-link anchors referenced by Balancewise product frontends.
REQUIRED_ANCHORS = (
    ("/", "main-content"),
    ("/", "services"),
    ("/", "products"),
    ("/", "contact"),
)

_ID_RE = re.compile(r"""\bid=["']([^"']+)["']""", re.IGNORECASE)
_HREF_RE = re.compile(r"""<a\b[^>]*\bhref=["']([^"']+)["']""", re.IGNORECASE)
_MIXED_ASSET_RE = re.compile(
    r"""<(?:script|link|img)\b[^>]*(?:src|href)=["'](http://[^"']+)["']""",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"""<title>\s*([^<]+?)\s*</title>""", re.IGNORECASE)
_MAIN_RE = re.compile(r"""<main\b""", re.IGNORECASE)


def _route_to_relpath(route: str) -> str:
    return "index.html" if route == "/" else f"{route.strip('/')}/index.html"


def _resolve_repo_target(root: pathlib.Path, source_rel: str, raw_path: str) -> str | None:
    if not raw_path or raw_path == "/":
        candidate = "index.html"
    elif raw_path.startswith("/"):
        candidate = posixpath.normpath(raw_path.lstrip("/"))
    else:
        base_dir = posixpath.dirname(source_rel)
        candidate = (
            posixpath.normpath(posixpath.join(base_dir, raw_path))
            if base_dir
            else posixpath.normpath(raw_path)
        )
    if candidate.startswith(".."):
        return None
    for probe in (candidate, f"{candidate.rstrip('/')}/index.html", f"{candidate}.html"):
        if (root / probe).is_file():
            return probe
    return None


def offline_repo_audit(
    repo_root: str | pathlib.Path,
    strict_hygiene: bool = False,
) -> tuple[list[str], list[str]]:
    """Audit static corporate & policy HTML routes, anchors and asset hygiene.

    Returns ``(failures, warnings)``. Standalone ``Public/`` coursework folders
    are excluded from corporate policy-page link traversal.
    """
    root = pathlib.Path(repo_root).resolve()
    failures: list[str] = []
    warnings: list[str] = []

    page_texts: dict[str, str] = {}
    page_ids: dict[str, set[str]] = {}

    for route in ROUTES:
        rel = _route_to_relpath(route)
        fp = root / rel
        if not fp.is_file():
            failures.append(f"missing route file for {route}: {rel}")
            continue
        text = fp.read_text(encoding="utf-8", errors="replace")
        page_texts[rel] = text
        page_ids[rel] = set(_ID_RE.findall(text))
        if not _TITLE_RE.search(text):
            failures.append(f"missing or empty <title> in {rel}")
        if not _MAIN_RE.search(text):
            failures.append(f"missing <main> landmark in {rel}")
        for asset in _MIXED_ASSET_RE.findall(text):
            failures.append(f"mixed-content insecure asset in {rel}: {asset}")

    for route, anchor in REQUIRED_ANCHORS:
        rel = _route_to_relpath(route)
        if rel in page_ids and anchor not in page_ids[rel]:
            failures.append(f"missing cross-app anchor #{anchor} in {rel}")

    for rel, text in sorted(page_texts.items()):
        for raw_href in _HREF_RE.findall(text):
            href = raw_href.strip()
            if not href or href.startswith(("mailto:", "tel:", "javascript:")):
                continue
            if href.startswith(("http://", "https://")):
                parsed = urllib.parse.urlsplit(href)
                if parsed.hostname not in HOSTS:
                    continue
                local_ref = (parsed.path or "/") + (f"#{parsed.fragment}" if parsed.fragment else "")
            else:
                local_ref = href

            path_part, _, fragment = local_ref.partition("#")
            target_rel = rel if path_part == "" else _resolve_repo_target(root, rel, path_part)
            if target_rel is None:
                failures.append(f"broken internal link in {rel}: {raw_href}")
                continue
            if fragment:
                if target_rel not in page_ids:
                    target_text = (root / target_rel).read_text(encoding="utf-8", errors="replace")
                    page_ids[target_rel] = set(_ID_RE.findall(target_text))
                if fragment not in page_ids[target_rel]:
                    failures.append(
                        f"broken internal anchor in {rel}: {raw_href} "
                        f"(missing #{fragment} in {target_rel})"
                    )

    if (root / ".git").exists() and shutil.which("git"):
        try:
            tracked = subprocess.run(
                ["git", "-C", str(root), "ls-files"],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            ).stdout.splitlines()
            hygiene_hits = [
                p for p in tracked
                if os.path.basename(p) == ".DS_Store" or p.startswith("node_modules/")
            ]
            for hit in hygiene_hits:
                msg = f"tracked repository hygiene artefact: {hit}"
                if strict_hygiene:
                    failures.append(msg)
                else:
                    warnings.append(msg)
        except (subprocess.SubprocessError, OSError):
            pass

    return failures, warnings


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--warn-days", type=int, default=21,
                    help="fail if the origin certificate expires within N days")
    ap.add_argument("--skip-origin", action="store_true",
                    help="skip the direct GitHub Pages certificate probe")
    ap.add_argument("--offline-repo", metavar="PATH",
                    help="audit static routes, links, cross-app anchors and mixed content offline")
    ap.add_argument("--strict-hygiene", action="store_true",
                    help="fail offline audit if tracked .DS_Store or node_modules entries exist")
    args = ap.parse_args(argv)
    failures = 0

    if args.offline_repo:
        repo_failures, repo_warnings = offline_repo_audit(
            args.offline_repo,
            strict_hygiene=args.strict_hygiene,
        )
        for warning in repo_warnings:
            print(f"WARN offline-repo: {warning}")
        for item in repo_failures:
            print(f"FAIL offline-repo: {item}")
        if not repo_failures:
            print(
                f"PASS offline-repo: {len(ROUTES)} routes, "
                f"{len(REQUIRED_ANCHORS)} cross-app anchors and internal links verified"
            )
        failures += len(repo_failures)
        print(f"\n{failures} failure(s)")
        return 1 if failures else 0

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
