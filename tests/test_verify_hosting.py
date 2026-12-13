"""Unit and static-repository regression tests for scripts/verify_hosting.py."""
from __future__ import annotations

import datetime as dt
import io
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import verify_hosting  # noqa: E402


def _build_synthetic_site(root: pathlib.Path) -> None:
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
            "<!DOCTYPE html><html><head><title>Balancewise</title>"
            '<link rel="stylesheet" href="/css/style.css"></head>'
            f'<body><main id="main-content">{anchors}'
            '<a href="/privacy/">Privacy</a>'
            '<a href="/#products">Products</a>'
            "</main></body></html>",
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
        self.assertIn("--offline-repo . --strict-hygiene", workflow)
        self.assertNotIn("uses:", workflow)
        self.assertNotIn("actions/deploy-pages", workflow)
        self.assertNotIn("appleboy/scp-action", workflow)

    def test_monitor_workflow_is_scheduled_read_only_and_local_only_compliant(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "monitor-hosting.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", workflow)
        self.assertIn("cron:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("python3 -I scripts/verify_hosting.py --warn-days", workflow)
        self.assertNotIn("uses:", workflow)
        self.assertNotIn("actions/deploy-pages", workflow)

    def test_detects_broken_fragment_and_relative_subdir_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _build_synthetic_site(root)
            (root / "services" / "index.html").write_text(
                "<!DOCTYPE html><html><head><title>Services</title></head>"
                '<body><main id="main-content">'
                '<a href="index.html#contribute">Broken relative anchor</a>'
                "</main></body></html>",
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
                "<!DOCTYPE html><html><head><title>Home</title>"
                '<script src="http://example.com/insecure.js"></script></head>'
                '<body><main id="main-content"></main></body></html>',
                encoding="utf-8",
            )
            failures, _ = verify_hosting.offline_repo_audit(root)
            self.assertTrue(any("mixed-content" in f for f in failures))
            self.assertTrue(any("missing cross-app anchor #services" in f for f in failures))
            self.assertTrue(any("missing cross-app anchor #contact" in f for f in failures))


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


if __name__ == "__main__":
    unittest.main()
