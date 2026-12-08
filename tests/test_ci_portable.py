"""#571: CI requires native macOS success and accounts for every skipped test."""
from __future__ import annotations

import contextlib
import importlib
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci_portable.py"


class MacosRequirementTest(unittest.TestCase):
    def require_macos(self, result):
        env = os.environ.copy()
        env.pop("MACOS_RESULT", None)
        if result is not None:
            env["MACOS_RESULT"] = result
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--require-macos"],
            cwd=ROOT, env=env, capture_output=True, text=True, check=False,
        )

    def test_successful_macos_is_accepted(self):
        result = self.require_macos("success")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cancelled_skipped_failed_and_missing_macos_block_gate(self):
        for status in ("cancelled", "skipped", "failure", None, "", "Success", "success "):
            with self.subTest(status=status):
                result = self.require_macos(status)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("macOS must succeed", result.stdout + result.stderr)


class PortableSuiteTest(unittest.TestCase):
    def run_suite(self, reason=None, *, fail=False):
        class Example(unittest.TestCase):
            def runTest(self):
                if reason is not None:
                    self.skipTest(reason)
                if fail:
                    self.fail("portable regression")

        output = io.StringIO()
        portable = importlib.import_module("scripts.ci_portable")
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            passed = portable.run_tests(unittest.TestSuite([Example()]))
        return passed, output.getvalue()

    def test_explained_platform_skip_is_reported_and_counted(self):
        reason = "Requires Linux procfs (#571)"
        passed, output = self.run_suite(reason)
        self.assertTrue(passed, output)
        self.assertIn("Example.runTest", output)
        self.assertIn(reason, output)
        self.assertIn("Skipped tests (including platform skips): 1", output)
        self.assertIn("Unexplained skips: 0", output)

    def test_unexplained_skips_fail_even_when_unittest_succeeds(self):
        for reason in ("", "Linux only", "#571", "   #571", "Requires Linux (#0)"):
            with self.subTest(reason=reason):
                passed, output = self.run_suite(reason)
                self.assertFalse(passed, output)
                self.assertIn("Unexplained skips: 1", output)

    def test_failure_is_not_hidden_by_skip_accounting(self):
        passed, output = self.run_suite(fail=True)
        self.assertFalse(passed, output)
        self.assertIn("portable regression", output)

    def test_success_without_skips(self):
        passed, output = self.run_suite()
        self.assertTrue(passed, output)
        self.assertIn("Skipped tests (including platform skips): 0", output)


if __name__ == "__main__":
    unittest.main()
