#!/usr/bin/env python3
"""Verify that balancewises.io is reachable over valid TLS end to end, and
verify static corporate & policy-page CSP, route, link, anchor and budget
integrity offline and online.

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
   policy route exists on disk with:
   - a non-empty ``<title>`` and ``<main>`` landmark,
   - ``<meta http-equiv="Content-Security-Policy">`` with zero
     ``'unsafe-inline'``, zero ``'unsafe-eval'``, and strict route-scoped
     directives,
   - ``<meta name="referrer" content="strict-origin-when-cross-origin">``,
   - zero inline ``<style>`` blocks, zero ``style=`` attributes, zero inline
     executable ``<script>`` tags (Schema.org ``application/ld+json`` data
     blocks are JSON-parsed), zero ``on*=`` event attributes, and zero
     ``javascript:`` URIs,
   - zero protocol-relative ``//`` or double-slash ``balancewises.io//``
     canonical/OG/internal URLs,
   - zero mixed-content ``http://`` script/stylesheet/image assets,
   - valid internal ``<a href="...">`` and ``balancewises.io`` apex links +
     ``#id`` anchors and local ``<link rel="stylesheet">`` / ``<script src>``
     targets across all 19 corporate/policy pages,
   - cross-app anchors linked by BSCAN, Wisers, Console and Admin
     (``/#services``, ``/#products``, ``/#contact``),
   - static asset budgets: ``<= 524,288`` bytes (512 KiB) per own HTML/CSS/JS
     file, ``<= 768,000`` bytes (750 KiB) vendor ceiling for ``js/vendor/``,
     and ``<= 15,728,640`` bytes (15 MiB) total corporate static site size
     (excluding the standalone ``Public/`` coursework archive),
   - tracked hygiene artefacts (e.g. ``.DS_Store``; fail-closed under
     ``--strict-hygiene``).
2. Online TLS probe: the certificate GitHub Pages itself presents for each
   hostname, by connecting straight to the GitHub Pages anycast address with
   SNI. This is the certificate Cloudflare validates in "Full (strict)" mode,
   so its expiry is the early-warning signal for a 526.
3. Optionally, the GitHub Pages API certificate state via the ``gh`` CLI
   (skipped when ``gh`` is not installed or not authenticated).
4. Online HTTP status and live HTML CSP/referrer/zero-inline policy check of
   every corporate and policy route through normal DNS, with full certificate
   verification (never disabled).

Exit status is non-zero when any check fails, so it can run in CI or cron.

Usage:
  python3 -I scripts/verify_hosting.py [--warn-days 21] [--skip-origin]
  python3 -I scripts/verify_hosting.py --offline-repo . [--strict-hygiene]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html.parser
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

REQUIRED_REFERRER_POLICY = "strict-origin-when-cross-origin"
REQUIRED_CSP_DIRECTIVES = (
    "default-src",
    "script-src",
    "style-src",
    "img-src",
    "font-src",
    "connect-src",
    "object-src",
    "base-uri",
    "form-action",
)
MAX_OWN_ASSET_BYTES = 524_288          # 512 KiB per own HTML/CSS/JS asset
MAX_VENDOR_ASSET_BYTES = 750 * 1024    # 750 KiB vendor ceiling (js/vendor/)
MAX_TOTAL_SITE_BYTES = 15 * 1024 * 1024  # 15 MiB total corporate site ceiling

_ID_RE = re.compile(r"""\bid=["']([^"']+)["']""", re.IGNORECASE)
_HREF_RE = re.compile(r"""<a\b[^>]*\bhref=["']([^"']+)["']""", re.IGNORECASE)
_MIXED_ASSET_RE = re.compile(
    r"""<(?:script|link|img)\b[^>]*(?:src|href)=["'](http://[^"']+)["']""",
    re.IGNORECASE,
)
_DOUBLE_SLASH_APEX_RE = re.compile(
    r"""https?://(?:www\.)?balancewises\.io//[^\s"'<>]*""",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"""<title>\s*([^<]+?)\s*</title>""", re.IGNORECASE)
_MAIN_RE = re.compile(r"""<main\b""", re.IGNORECASE)

_LAST_ROUTE_HTML: dict[str, str] = {}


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


class _RoutePolicyParser(html.parser.HTMLParser):
    """Collect CSP/referrer meta tags, inline code/styles, event handlers and asset refs."""

    def __init__(self) -> None:
        super().__init__()
        self.in_head = False
        self.csp_metas: list[tuple[bool, str]] = []
        self.referrer_metas: list[tuple[bool, str]] = []
        self.style_blocks = 0
        self.style_attrs: list[str] = []
        self.event_attrs: list[tuple[str, str]] = []
        self.javascript_uris: list[tuple[str, str]] = []
        self.protocol_relative_refs: list[tuple[str, str, str]] = []
        self.canonical_hrefs: list[str] = []
        self.local_subresources: list[tuple[str, str]] = []
        self.scripts: list[tuple[dict[str, str], str]] = []
        self._active_script_attrs: dict[str, str] | None = None
        self._active_script_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}

        if tag_l == "head":
            self.in_head = True
        elif tag_l == "style":
            self.style_blocks += 1
        elif tag_l == "meta":
            http_equiv = attr_map.get("http-equiv", "").strip().lower()
            name = attr_map.get("name", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if http_equiv == "content-security-policy":
                self.csp_metas.append((self.in_head, content))
            if name == "referrer":
                self.referrer_metas.append((self.in_head, content))
        elif tag_l == "link":
            rels = {r.lower() for r in attr_map.get("rel", "").split()}
            href = attr_map.get("href", "").strip()
            if "canonical" in rels and href:
                self.canonical_hrefs.append(href)
            if "stylesheet" in rels and href and not href.startswith(("http://", "https://", "//", "data:")):
                self.local_subresources.append(("link", href))
        elif tag_l == "script":
            self._active_script_attrs = attr_map
            self._active_script_chunks = []
            src = attr_map.get("src", "").strip()
            if src and not src.startswith(("http://", "https://", "//", "data:")):
                self.local_subresources.append(("script", src))

        for raw_k, raw_v in attrs:
            k_l = raw_k.lower()
            val = (raw_v or "").strip()
            if k_l == "style":
                self.style_attrs.append(tag_l)
            elif len(k_l) > 2 and k_l.startswith("on") and k_l[2].isalpha():
                self.event_attrs.append((tag_l, k_l))
            if k_l in ("href", "src", "action", "formaction") and val:
                if val.lower().startswith("javascript:"):
                    self.javascript_uris.append((tag_l, k_l))
                elif val.startswith("//"):
                    self.protocol_relative_refs.append((tag_l, k_l, val))

    def handle_data(self, data: str) -> None:
        if self._active_script_attrs is not None:
            self._active_script_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "head":
            self.in_head = False
        elif tag_l == "script" and self._active_script_attrs is not None:
            self.scripts.append((self._active_script_attrs, "".join(self._active_script_chunks)))
            self._active_script_attrs = None
            self._active_script_chunks = []


def _parse_csp_directives(csp: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for raw_part in csp.split(";"):
        tokens = raw_part.strip().split()
        if not tokens:
            continue
        name = tokens[0].lower()
        directives[name] = tokens[1:]
    return directives


def audit_html_policy(route: str, label: str, text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Verify strict zero-'unsafe-inline' CSP, referrer, inline-code and URL hygiene on *text*."""
    failures: list[str] = []
    parser = _RoutePolicyParser()
    parser.feed(text)
    if parser._active_script_attrs is not None:
        parser.scripts.append((parser._active_script_attrs, "".join(parser._active_script_chunks)))

    # 1. Content-Security-Policy <meta> verification
    if not parser.csp_metas:
        failures.append(f'missing <meta http-equiv="Content-Security-Policy"> in {label}')
    elif len(parser.csp_metas) > 1:
        failures.append(f'duplicate <meta http-equiv="Content-Security-Policy"> in {label}')
    else:
        in_head, csp = parser.csp_metas[0]
        if not in_head:
            failures.append(f'<meta http-equiv="Content-Security-Policy"> must be inside <head> in {label}')
        if not csp:
            failures.append(f'empty Content-Security-Policy content in {label}')
        csp_lower = csp.lower()
        if "unsafe-inline" in csp_lower:
            failures.append(f"prohibited 'unsafe-inline' in CSP of {label}")
        if "unsafe-eval" in csp_lower:
            failures.append(f"prohibited 'unsafe-eval' in CSP of {label}")

        directives = _parse_csp_directives(csp)
        for req_dir in REQUIRED_CSP_DIRECTIVES:
            if req_dir not in directives:
                failures.append(f"missing CSP directive {req_dir} in {label}")

        if directives.get("object-src") != ["'none'"]:
            failures.append(f"CSP object-src must be 'none' in {label}")
        if directives.get("base-uri") != ["'self'"]:
            failures.append(f"CSP base-uri must be 'self' in {label}")
        if directives.get("style-src") != ["'self'"]:
            failures.append(f"CSP style-src must be strictly 'self' in {label}")

        allowed_scripts = {"'self'", "https://challenges.cloudflare.com"} if route == "/enquire/" else {"'self'"}
        script_tokens = set(directives.get("script-src", []))
        if not script_tokens or not script_tokens.issubset(allowed_scripts):
            failures.append(f"unapproved CSP script-src tokens in {label}: {sorted(script_tokens)}")

        if route == "/enquire/":
            allowed_connect = {"'none'", "'self'", "https://api-bscan.balancewises.io", "https://challenges.cloudflare.com"}
        elif route == "/unsubscribe/":
            allowed_connect = {"'none'", "'self'", "https://api-bscan.balancewises.io"}
        else:
            allowed_connect = {"'none'", "'self'"}
        connect_tokens = set(directives.get("connect-src", []))
        if not connect_tokens or not connect_tokens.issubset(allowed_connect):
            failures.append(f"unapproved CSP connect-src tokens in {label}: {sorted(connect_tokens)}")

        for dir_name, tokens in directives.items():
            if "*" in tokens or "http:" in tokens or "https:" in tokens:
                failures.append(f"overly broad wildcard/scheme source in CSP {dir_name} of {label}")

    # 2. Referrer policy <meta> verification
    if not parser.referrer_metas:
        failures.append(
            f'missing <meta name="referrer" content="{REQUIRED_REFERRER_POLICY}"> in {label}'
        )
    elif len(parser.referrer_metas) > 1:
        failures.append(f'duplicate <meta name="referrer"> in {label}')
    else:
        in_head, ref_val = parser.referrer_metas[0]
        if not in_head or ref_val.lower() != REQUIRED_REFERRER_POLICY:
            failures.append(
                f'invalid <meta name="referrer"> in {label}: expected "{REQUIRED_REFERRER_POLICY}", got "{ref_val}"'
            )

    # 3. Zero inline <style>, style=, inline executable <script>, on*= and javascript:
    if parser.style_blocks:
        failures.append(f"prohibited inline <style> block in {label} ({parser.style_blocks} found)")
    for tag_l in parser.style_attrs:
        failures.append(f"prohibited inline style= attribute on <{tag_l}> in {label}")
    for tag_l, attr_l in parser.event_attrs:
        failures.append(f"prohibited inline event attribute {attr_l}= on <{tag_l}> in {label}")
    for tag_l, attr_l in parser.javascript_uris:
        failures.append(f"prohibited javascript: URI in <{tag_l} {attr_l}=...> in {label}")

    for script_attrs, script_body in parser.scripts:
        src = script_attrs.get("src", "").strip()
        script_type = script_attrs.get("type", "").split(";", 1)[0].strip().lower()
        if src:
            if script_body.strip():
                failures.append(f"prohibited inline script body inside external <script src> in {label}")
        elif script_type == "application/ld+json":
            try:
                parsed_json = json.loads(script_body)
                if not isinstance(parsed_json, (dict, list)):
                    failures.append(f"JSON-LD <script> must decode to an object or array in {label}")
            except json.JSONDecodeError as exc:
                failures.append(f"invalid JSON-LD <script type=\"application/ld+json\"> in {label}: {exc.msg}")
        else:
            failures.append(f"prohibited inline executable <script> tag in {label}")

    # 4. Zero protocol-relative // or double-slash balancewises.io// canonical/internal URLs
    for tag_l, attr_l, val in parser.protocol_relative_refs:
        failures.append(f"prohibited protocol-relative URL in {label} (<{tag_l} {attr_l}=\"{val}\">)")
    for dbl in _DOUBLE_SLASH_APEX_RE.findall(text):
        failures.append(f"prohibited double-slash canonical/apex URL in {label}: {dbl}")
    for canon in parser.canonical_hrefs:
        parsed_canon = urllib.parse.urlsplit(canon)
        if "//" in parsed_canon.path:
            failures.append(f"double-slash canonical path in {label}: {canon}")

    return failures, parser.local_subresources


def offline_repo_audit(
    repo_root: str | pathlib.Path,
    strict_hygiene: bool = False,
) -> tuple[list[str], list[str]]:
    """Audit static corporate & policy HTML routes, CSP, anchors, budgets and hygiene.

    Returns ``(failures, warnings)``. Standalone ``Public/`` coursework folders
    are excluded from corporate policy-page link traversal and site budget.
    """
    root = pathlib.Path(repo_root).resolve()
    failures: list[str] = []
    warnings: list[str] = []

    page_texts: dict[str, str] = {}
    page_ids: dict[str, set[str]] = {}
    referenced_subresources: list[tuple[str, str, str]] = []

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

        policy_failures, subresources = audit_html_policy(route, rel, text)
        failures.extend(policy_failures)
        for tag_l, ref in subresources:
            referenced_subresources.append((rel, tag_l, ref))

    for route, anchor in REQUIRED_ANCHORS:
        rel = _route_to_relpath(route)
        if rel in page_ids and anchor not in page_ids[rel]:
            failures.append(f"missing cross-app anchor #{anchor} in {rel}")

    for source_rel, tag_l, raw_ref in referenced_subresources:
        clean_path = urllib.parse.urlsplit(raw_ref).path
        if not clean_path:
            continue
        resolved_sub = _resolve_repo_target(root, source_rel, clean_path)
        if resolved_sub is None:
            failures.append(f"missing local {tag_l} asset in {source_rel}: {raw_ref}")

    for rel, text in sorted(page_texts.items()):
        for raw_href in _HREF_RE.findall(text):
            href = raw_href.strip()
            if not href or href.startswith(("mailto:", "tel:", "javascript:")):
                continue
            if href.startswith("//"):
                continue  # Already recorded by audit_html_policy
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

    # Static asset & total corporate site size budget checks (excluding Public/ coursework archive)
    excluded_top_dirs = {".git", "node_modules", "Public", ".github", "scripts", "tests", "__pycache__"}
    total_site_bytes = 0
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        rel_parts = file_path.relative_to(root).parts
        if not rel_parts or rel_parts[0] in excluded_top_dirs or "__pycache__" in rel_parts:
            continue
        rel_posix = file_path.relative_to(root).as_posix()
        size = file_path.stat().st_size
        total_site_bytes += size

        suffix = file_path.suffix.lower()
        if suffix in (".html", ".css", ".js"):
            is_vendor = rel_posix.startswith("js/vendor/")
            limit = MAX_VENDOR_ASSET_BYTES if is_vendor else MAX_OWN_ASSET_BYTES
            if size > limit:
                kind = "vendor" if is_vendor else "static"
                failures.append(
                    f"oversized {kind} asset {rel_posix}: {size} bytes exceeds {limit} byte budget"
                )

    if total_site_bytes > MAX_TOTAL_SITE_BYTES:
        failures.append(
            f"total static site size {total_site_bytes} bytes exceeds "
            f"{MAX_TOTAL_SITE_BYTES} byte (15 MiB) budget"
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
    _LAST_ROUTE_HTML.pop(url, None)
    req = urllib.request.Request(url, headers={"User-Agent": "balancewise-hosting-check"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            status = resp.status
            if status == 200:
                raw_bytes = resp.read(MAX_OWN_ASSET_BYTES + 1)
                _LAST_ROUTE_HTML[url] = raw_bytes.decode("utf-8", errors="replace")
            return status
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
                    help="audit static routes, CSP, links, cross-app anchors and budgets offline")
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
                f"PASS offline-repo: {len(ROUTES)} routes, strict zero-'unsafe-inline' CSP, "
                f"{len(REQUIRED_ANCHORS)} cross-app anchors, internal links and size budgets verified"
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
        url = f"https://balancewises.io{route}"
        code = route_status(url)
        html_body = _LAST_ROUTE_HTML.pop(url, None)
        policy_errors: list[str] = []
        if code == 200 and html_body is not None:
            if len(html_body.encode("utf-8")) > MAX_OWN_ASSET_BYTES:
                policy_errors.append(f"live HTML response exceeds {MAX_OWN_ASSET_BYTES} byte budget")
            route_policy_errors, _ = audit_html_policy(route, url, html_body)
            policy_errors.extend(route_policy_errors)
        ok = code == 200 and not policy_errors
        failures += (0 if ok else max(1, len(policy_errors)))
        print(f"{'PASS' if ok else 'FAIL'} {url} -> {code or 'TLS/network error'}")
        for err in policy_errors:
            print(f"FAIL live-policy: {err}")

    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
