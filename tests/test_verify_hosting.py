"""Unit, failure-injection and static-repository regression tests for scripts/verify_hosting.py."""
from __future__ import annotations

import datetime as dt
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import verify_hosting  # noqa: E402

STRICT_STATIC_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'none'; "
    "manifest-src 'self'; object-src 'none'; base-uri 'self'; "
    "form-action 'self'; upgrade-insecure-requests"
)

STRICT_HEAD_METAS = (
    f'<meta http-equiv="Content-Security-Policy" content="{STRICT_STATIC_CSP}">'
    '<meta name="referrer" content="strict-origin-when-cross-origin">'
)


def _synthetic_page(
    body_inner: str,
    *,
    title: str = "Balancewise",
    head_metas: str = STRICT_HEAD_METAS,
    extra_head: str = '<link rel="stylesheet" href="/css/style.css">',
) -> str:
    return (
        f"<!DOCTYPE html><html><head><title>{title}</title>"
        f"{head_metas}{extra_head}</head>"
        f'<body><main id="main-content">{body_inner}</main></body></html>'
    )


def _build_synthetic_site(root: pathlib.Path) -> None:
    css_dir = root / "css"
    css_dir.mkdir(parents=True, exist_ok=True)
    (css_dir / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")

    for route in verify_hosting.ROUTES:
        rel = "index.html" if route == "/" else f"{route.strip('/')}/index.html"
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        anchors = ""
        if route == "/":
            anchors = (
                '<section id="services"></section>'
                '<section id="products"></section>'
                '<section id="contact"></section>'
            )
        fp.write_text(
            _synthetic_page(
                f"{anchors}"
                '<a href="/privacy/">Privacy</a>'
                '<a href="/#products">Products</a>'
            ),
            encoding="utf-8",
        )


class VerifyHostingOfflineTests(unittest.TestCase):
    def test_live_repository_passes_offline_audit(self) -> None:
        failures, _warnings = verify_hosting.offline_repo_audit(REPO_ROOT, strict_hygiene=False)
        self.assertEqual(failures, [])
        self.assertEqual(len(verify_hosting.ROUTES), 19)

    def test_offline_cli_returns_zero_on_live_repository(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = verify_hosting.main(["--offline-repo", str(REPO_ROOT)])
        self.assertEqual(rc, 0)
        self.assertIn("PASS offline-repo: 19 routes", buf.getvalue())

    def test_live_repository_passes_strict_hygiene_audit(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git binary required")
        failures, warnings = verify_hosting.offline_repo_audit(REPO_ROOT, strict_hygiene=True)
        self.assertEqual(failures, [])
        self.assertEqual(warnings, [])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = verify_hosting.main(["--offline-repo", str(REPO_ROOT), "--strict-hygiene"])
        self.assertEqual(rc, 0)
        self.assertIn("0 failure(s)", buf.getvalue())
        self.assertNotIn("WARN", buf.getvalue())

    def test_strict_hygiene_flags_tracked_ds_store_in_synthetic_git_repo(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git binary required")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
            (root / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
            subprocess.run(["git", "-C", str(root), "add", "-f", ".DS_Store"], check=True)
            failures, _ = verify_hosting.offline_repo_audit(root, strict_hygiene=True)
            self.assertTrue(any(".DS_Store" in item for item in failures))
            _, warnings = verify_hosting.offline_repo_audit(root, strict_hygiene=False)
            self.assertTrue(any(".DS_Store" in item for item in warnings))

    def test_ci_workflow_enforces_strict_hygiene_and_read_only_permissions(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("contents: read", workflow)
        self.assertIn("python3 -I -m py_compile scripts/verify_hosting.py tests/test_verify_hosting.py", workflow)
        self.assertIn("python3 -I -m unittest discover -s tests -v", workflow)
        self.assertIn("python3 -I scripts/verify_hosting.py --offline-repo . --strict-hygiene", workflow)
        self.assertIn("PR_BASE_SHA", workflow)
        self.assertIn("PR_HEAD_SHA", workflow)
        self.assertIn("corporate-site-SHA256SUMS.txt", workflow)
        self.assertNotIn("if [ -f", workflow)
        self.assertNotIn("if [ ! -f", workflow)
        self.assertNotIn("uses:", workflow)
        self.assertNotIn("actions/deploy-pages", workflow)
        self.assertNotIn("appleboy/scp-action", workflow)

    def test_monitor_workflow_is_scheduled_read_only_and_local_only_compliant(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "monitor-hosting.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", workflow)
        self.assertIn("cron:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("EXPECTED_SHA", workflow)
        self.assertIn("PR_BASE_SHA", workflow)
        self.assertIn("python3 -I scripts/verify_hosting.py --warn-days", workflow)
        self.assertNotIn("uses:", workflow)
        self.assertNotIn("actions/deploy-pages", workflow)

    def test_detects_broken_fragment_and_relative_subdir_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "services" / "index.html").write_text(
                _synthetic_page(
                    '<a href="index.html#contribute">Broken relative anchor</a>',
                    title="Services",
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertEqual(len(failures), 1)
            self.assertIn("index.html#contribute", failures[0])

    def test_detects_missing_cross_app_anchor_and_mixed_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "index.html").write_text(
                _synthetic_page(
                    "",
                    title="Home",
                    extra_head='<script src="http://example.com/insecure.js"></script>',
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("mixed-content" in f for f in failures))
            self.assertTrue(any("missing cross-app anchor #services" in f for f in failures))
            self.assertTrue(any("missing cross-app anchor #contact" in f for f in failures))

    def test_rejects_missing_csp_meta_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "legal" / "index.html").write_text(
                _synthetic_page(
                    "<p>No CSP</p>",
                    head_metas='<meta name="referrer" content="strict-origin-when-cross-origin">',
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(
                any('missing <meta http-equiv="Content-Security-Policy"> in legal/index.html' in f for f in failures),
                failures,
            )

    def test_rejects_unsafe_inline_and_unsafe_eval_in_csp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            weak_csp = STRICT_STATIC_CSP.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'").replace(
                "script-src 'self'", "script-src 'self' 'unsafe-eval'"
            )
            (root / "privacy" / "index.html").write_text(
                _synthetic_page(
                    "<p>Weak CSP</p>",
                    head_metas=(
                        f'<meta http-equiv="Content-Security-Policy" content="{weak_csp}">'
                        '<meta name="referrer" content="strict-origin-when-cross-origin">'
                    ),
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("'unsafe-inline'" in f for f in failures), failures)
            self.assertTrue(any("'unsafe-eval'" in f for f in failures), failures)

    def test_rejects_missing_or_weak_referrer_meta_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "cookies" / "index.html").write_text(
                _synthetic_page(
                    "<p>Weak referrer</p>",
                    head_metas=(
                        f'<meta http-equiv="Content-Security-Policy" content="{STRICT_STATIC_CSP}">'
                        '<meta name="referrer" content="unsafe-url">'
                    ),
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any('invalid <meta name="referrer"> in cookies/index.html' in f for f in failures), failures)

    def test_rejects_inline_onclick_event_attribute_and_javascript_uri(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "team" / "index.html").write_text(
                _synthetic_page(
                    '<button type="button" onclick="alert(1)">Click</button>'
                    '<a href="javascript:void(0)">Bad link</a>'
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("onclick=" in f for f in failures), failures)
            self.assertTrue(any("javascript: URI" in f for f in failures), failures)

    def test_rejects_inline_style_block_and_inline_style_attribute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "terms" / "index.html").write_text(
                _synthetic_page(
                    '<div style="margin-top:3.5rem">Inline style attr</div>',
                    extra_head="<style>.bad { color: red; }</style>",
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("prohibited inline <style> block in terms/index.html" in f for f in failures), failures)
            self.assertTrue(any("prohibited inline style= attribute on <div> in terms/index.html" in f for f in failures), failures)

    def test_rejects_inline_executable_script_and_malformed_json_ld_while_allowing_valid_json_ld(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            # Valid JSON-LD on contact/index.html must pass cleanly
            (root / "contact" / "index.html").write_text(
                _synthetic_page(
                    "<p>Contact</p>",
                    extra_head='<script type="application/ld+json">{"@context":"https://schema.org","@type":"Organization"}</script>',
                ),
                encoding="utf-8",
            )
            ok_failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertEqual(ok_failures, [])

            # Executable inline <script> and malformed JSON-LD must fail closed
            (root / "ai" / "index.html").write_text(
                _synthetic_page(
                    "<script>window.__evil = 1;</script>",
                    extra_head='<script type="application/ld+json">{bad json</script>',
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("prohibited inline executable <script>" in f for f in failures), failures)
            self.assertTrue(any("invalid JSON-LD" in f for f in failures), failures)

    def test_rejects_double_slash_canonical_and_protocol_relative_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "apply" / "index.html").write_text(
                _synthetic_page(
                    '<a href="//balancewises.io/privacy/">Protocol-relative</a>',
                    extra_head='<link rel="canonical" href="https://balancewises.io//apply/">',
                ),
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("double-slash" in f for f in failures), failures)
            self.assertTrue(any("protocol-relative URL" in f for f in failures), failures)

    def test_rejects_oversized_own_asset_vendor_asset_and_total_site_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            js_dir = root / "js"
            vendor_dir = js_dir / "vendor"
            vendor_dir.mkdir(parents=True, exist_ok=True)

            # Standalone Public/ coursework archive is excluded from corporate site budget
            public_dir = root / "Public" / "robotics"
            public_dir.mkdir(parents=True, exist_ok=True)
            (public_dir / "course.bin").write_bytes(b"x" * (16 * 1024 * 1024))
            ok_failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertEqual(ok_failures, [])

            # 1) Own JS > 524,288 bytes fails closed
            (js_dir / "bloated.js").write_bytes(b"a" * (verify_hosting.MAX_OWN_ASSET_BYTES + 1))
            # 2) Vendor JS > 768,000 bytes fails closed
            (vendor_dir / "huge-vendor.js").write_bytes(b"b" * (verify_hosting.MAX_VENDOR_ASSET_BYTES + 1))
            # 3) Total corporate site > 15 MiB fails closed
            assets_dir = root / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            (assets_dir / "huge.ttf").write_bytes(b"c" * (verify_hosting.MAX_TOTAL_SITE_BYTES + 1))

            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("oversized static asset js/bloated.js" in f for f in failures), failures)
            self.assertTrue(any("oversized vendor asset js/vendor/huge-vendor.js" in f for f in failures), failures)
            self.assertTrue(any("total static site size" in f for f in failures), failures)


class VerifyHostingOnlineMockTests(unittest.TestCase):
    def test_online_mode_passes_when_cert_fresh_and_all_19_routes_200(self) -> None:
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=60)
        buf = io.StringIO()
        with (
            mock.patch.object(verify_hosting, "origin_cert_expiry", return_value=future),
            mock.patch.object(verify_hosting, "pages_api_state", return_value="approved (expires 2027-03-12)"),
            mock.patch.object(verify_hosting, "route_status", return_value=200) as route_mock,
            redirect_stdout(buf),
        ):
            rc = verify_hosting.main(["--warn-days", "21"])
        self.assertEqual(rc, 0)
        self.assertEqual(route_mock.call_count, 19)
        self.assertIn("0 failure(s)", buf.getvalue())

    def test_online_mode_fails_on_expiring_cert_bad_authz_or_http_526(self) -> None:
        soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)
        buf = io.StringIO()
        with (
            mock.patch.object(verify_hosting, "origin_cert_expiry", return_value=soon),
            mock.patch.object(verify_hosting, "pages_api_state", return_value="bad_authz (expires 2026-12-12)"),
            mock.patch.object(verify_hosting, "route_status", side_effect=lambda u: 526 if u.endswith("/privacy/") else 200),
            redirect_stdout(buf),
        ):
            rc = verify_hosting.main(["--warn-days", "21"])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL pages-api certificate", buf.getvalue())
        self.assertIn("https://balancewises.io/privacy/ -> 526", buf.getvalue())

    def test_online_mode_fails_closed_when_live_html_violates_csp_policy(self) -> None:
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=60)
        bad_live_html = _synthetic_page(
            "<p>Live drift</p>",
            head_metas='<meta name="referrer" content="strict-origin-when-cross-origin">',
        ).encode("utf-8")

        class _FakeResp:
            status = 200

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, _limit: int = -1) -> bytes:
                return bad_live_html

        buf = io.StringIO()
        with (
            mock.patch.object(verify_hosting, "origin_cert_expiry", return_value=future),
            mock.patch.object(verify_hosting, "pages_api_state", return_value="approved (expires 2027-03-12)"),
            mock.patch.object(verify_hosting.urllib.request, "urlopen", return_value=_FakeResp()),
            redirect_stdout(buf),
        ):
            rc = verify_hosting.main(["--warn-days", "21"])
        self.assertEqual(rc, 1)
        self.assertIn('FAIL live-policy: missing <meta http-equiv="Content-Security-Policy">', buf.getvalue())


class ClientJavaScriptResilienceTests(unittest.TestCase):
    def test_unsubscribe_and_enquire_js_enforce_timeout_nfc_and_429_retry_after(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node binary required")
        harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

(async () => {
  const unsubSrc = fs.readFileSync('js/unsubscribe.js', 'utf8');
  const enquireSrc = fs.readFileSync('js/enquire.js', 'utf8');
  assert.ok(unsubSrc.includes('15_000') && unsubSrc.includes('AbortController'));
  assert.ok(enquireSrc.includes('15_000') && enquireSrc.includes('AbortController'));
  assert.ok(unsubSrc.includes(".normalize('NFC')") && enquireSrc.includes(".normalize('NFC')"));
  assert.ok(unsubSrc.includes('Retry-After') && enquireSrc.includes('Retry-After'));

  // Execute js/unsubscribe.js against mocked DOM + fetch for NFC+\u0000, 429 Retry-After, and AbortError timeout
  const runUnsub = async (fetchImpl, rawHash) => {
    let clickHandler = null;
    const msgEl = { textContent: '' };
    const btnEl = {
      hidden: true,
      disabled: false,
      addEventListener(ev, fn) { if (ev === 'click') clickHandler = fn; }
    };
    const ctx = vm.createContext({
      URLSearchParams,
      AbortController,
      setTimeout,
      clearTimeout,
      location: { hash: rawHash, pathname: '/unsubscribe/' },
      history: { replaceState() {} },
      document: {
        getElementById(id) {
          return id === 'unsubscribe-message' ? msgEl : btnEl;
        }
      },
      fetch: fetchImpl
    });
    vm.runInContext(unsubSrc, ctx);
    await clickHandler();
    return { text: msgEl.textContent, disabled: btnEl.disabled, hidden: btnEl.hidden };
  };

  // Case 1: NFC normalisation + NUL control char stripping
  let postedBody = null;
  const decomposedToken = 'cafe\u0301\u0000token';
  const okRes = await runUnsub(async (_url, opts) => {
    postedBody = JSON.parse(opts.body);
    assert.ok(opts.signal instanceof AbortSignal);
    return {
      ok: true,
      status: 200,
      headers: { get: () => null },
      json: async () => ({ message: 'Unsubscribed.' })
    };
  }, '#token=' + encodeURIComponent(decomposedToken));
  assert.equal(postedBody.token, 'caf\u00e9token');
  assert.equal(okRes.text, 'Unsubscribed.');
  assert.equal(okRes.hidden, true);

  // Case 2: HTTP 429 with Retry-After header
  const rateRes = await runUnsub(async () => ({
    ok: false,
    status: 429,
    headers: { get: (h) => (h === 'Retry-After' ? '42' : null) },
    json: async () => ({ detail: 'Rate limit exceeded' })
  }), '#token=signed-abc');
  assert.match(rateRes.text, /42 seconds/);
  assert.equal(rateRes.disabled, false);

  // Case 3: Hanging fetch aborted via AbortSignal -> clean British English timeout message
  const abortRes = await runUnsub(async (_url, _opts) => {
    const err = new Error('Aborted');
    err.name = 'AbortError';
    throw err;
  }, '#token=signed-abc');
  assert.match(abortRes.text, /timed out after 15 seconds/);
  assert.equal(abortRes.disabled, false);

  console.log('JS_RESILIENCE_OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", harness],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        self.assertIn("JS_RESILIENCE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
