"""Storage failures are host infrastructure, not product feedback."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import gate as gate_module
from tests.test_gate import gate, repo_with_test


class StorageReportBoundariesTest(unittest.TestCase):
    def run_check(self, source: str) -> tuple[int, str, list[dict]]:
        with tempfile.TemporaryDirectory() as directory:
            command = json.dumps([sys.executable, "check.py"])
            repo = repo_with_test(Path(directory), f'[[gate.check]]\nname="test"\nrun={command}\n')
            (repo / "check.py").write_text(source)
            code, output, report = gate(repo)
            rows = [json.loads(line) for line in (repo / ".factory/events.jsonl").read_text().splitlines()]
            self.assertIn("report:", output)
            return code, report, rows

    def test_completed_storage_error_is_infrastructure_not_product_failure(self) -> None:
        code, report, rows = self.run_check(
            "import unittest\n"
            "class Check(unittest.TestCase):\n"
            "    def test_storage(self):\n"
            "        raise OSError(28, 'No space left on device')\n"
            "unittest.main()\n"
        )
        self.assertEqual(code, 75, report)
        self.assertIn("- test: INFRA (runner_storage_low)", report)
        self.assertNotIn(": FAIL", report)
        terminal = [row for row in rows if row.get("stage") == "gate" and row.get("kind") == "exit"][-1]
        self.assertEqual((terminal["outcome"], terminal["reason"]), ("unknown", "runner_storage_low"))

    def test_gate_distinguishes_storage_diagnostics_from_expected_warning_output(self) -> None:
        cases = [
            ("print('warning: expected OSError: [Errno 28] No space left on device')\n", 0),
            ("print('AssertionError: expected ENOSPC, got success'); raise SystemExit(1)\n", 1),
            ("print('E       OSError: [Errno 28] No space left on device'); raise SystemExit(1)\n", 75),
            ("print('fatal: cannot create temporary file: No space left on device'); raise SystemExit(1)\n", 75),
            ("print('error: cannot allocate file (os error 28)'); raise SystemExit(1)\n", 75),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                code, report, _ = self.run_check(source)
                self.assertEqual(code, expected, report)

    def test_product_failure_with_expected_python_storage_warning(self) -> None:
        code, report, _ = self.run_check(
            "import warnings\n"
            "warnings.warn('OSError: [Errno 28] No space left on device')\n"
            "raise AssertionError('ordinary product regression')\n"
        )
        self.assertEqual(code, 1, report)
        self.assertIn("- test: FAIL", report)
        self.assertNotIn("runner_storage_low", report)

    def test_nested_summary_does_not_end_outer_assertion(self) -> None:
        nested = (
            '=' * 70 + '\nERROR: test_inner (inner.Check.test_inner)\n' + '-' * 70
            + '\nTraceback (most recent call last):\nOSError: [Errno 28] No space left on device\n'
            + '-' * 70 + '\nRan 1 test in 0.001s\n\nFAILED (errors=1)\n'
        )
        for genuine in (False, True):
            with self.subTest(genuine=genuine):
                source = (
                    "import unittest\n"
                    "class Check(unittest.TestCase):\n"
                    "    def test_quoted(self):\n"
                    f"        self.fail({nested!r})\n"
                )
                if genuine:
                    source += (
                        "    def test_storage(self):\n"
                        "        raise OSError(28, 'No space left on device')\n"
                    )
                code, report, _ = self.run_check(source + "unittest.main()\n")
                self.assertEqual(code, 75 if genuine else 1, report)

    def test_chained_cleanup_storage_error_is_infrastructure(self) -> None:
        for cause in ("", " from original"):
            for unittest_report in (False, True):
                with self.subTest(cause=cause, unittest_report=unittest_report):
                    body = (
                        "try:\n"
                        "    raise AssertionError('ordinary product regression')\n"
                        "except AssertionError as original:\n"
                        f"    raise OSError(28, 'No space left on device'){cause}\n"
                    )
                    if unittest_report:
                        body = (
                            "import unittest\nclass Check(unittest.TestCase):\n"
                            "    def test_cleanup(self):\n"
                            + "".join("        " + line + "\n" for line in body.splitlines())
                            + "unittest.main()\n"
                        )
                    code, report, _ = self.run_check(body)
                    self.assertEqual(code, 75, report)
                    self.assertIn("- test: INFRA (runner_storage_low)", report)

    def test_pytest_quoted_exception_chain_remains_product_failure(self) -> None:
        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                quoted = (
                    f"E   AssertionError: unexpected report:\nE   {marker}\n"
                    "E   OSError: [Errno 28] No space left on device"
                )
                code, report, _ = self.run_check(f"print({quoted!r}); raise SystemExit(1)\n")
                self.assertEqual(code, 1, report)
                self.assertIn("- test: FAIL", report)

    def test_builtin_subprocess_storage_error_returns_infrastructure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = repo_with_test(Path(directory))
            previous = Path.cwd()
            try:
                configuration = gate_module.config.load(repo)
                os.chdir(repo)
                proc = mock.Mock(pid=123, returncode=1)
                proc.communicate.return_value = ("fatal: No space left on device", None)
                proc.poll.return_value = 1
                with mock.patch.object(gate_module.config, "load", return_value=configuration), \
                        mock.patch.object(gate_module, "toolchain", return_value={
                            "rocm": "unavailable", "kernel": "test", "amdgpu": "unavailable",
                        }), mock.patch.object(gate_module.subprocess, "Popen", return_value=proc), \
                        mock.patch.object(gate_module.runner, "_users", return_value=False), \
                        contextlib.redirect_stdout(io.StringIO()):
                    code = gate_module.main(["--report", ".factory/storage.md"])
                report = (repo / ".factory/storage.md").read_text()
            finally:
                os.chdir(previous)
            self.assertEqual(code, 75, report)
            self.assertIn("runner_storage_low", report)

    def test_timed_out_storage_output_is_infrastructure(self) -> None:
        # Use the subprocess boundary directly so the timeout stays local to this check.
        from factory import runner
        with mock.patch.object(gate_module, "CHECK_TIMEOUT", 0.1), \
                self.assertRaises(runner.RunnerStorageLow):
            gate_module.timed([sys.executable, "-c", (
                "import time; print('OSError: [Errno 28] No space left on device', flush=True); "
                "time.sleep(10)"
            )])

    def test_finally_storage_error_after_failing_unittest_report_is_infrastructure(self) -> None:
        nested = (
            "=" * 70 + "\nERROR: test_inner (inner.Check.test_inner)\n" + "-" * 70
            + "\nTraceback (most recent call last):\nOSError: [Errno 28] quoted\n"
            + "-" * 70 + "\nRan 1 test in 0.001s\n\nFAILED (errors=1)\n"
        )
        for message in ("ordinary product regression", nested):
            with self.subTest(message=message):
                code, report, _ = self.run_check(
                    "import unittest\n"
                    "class Check(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    f"        self.fail({message!r})\n"
                    "try:\n"
                    "    unittest.main()\n"
                    "finally:\n"
                    "    raise OSError(28, 'No space left on device')\n"
                )
                self.assertEqual(code, 75, report)
                self.assertIn("- test: INFRA (runner_storage_low)", report)

    def test_unprefixed_quoted_chain_remains_product_failure(self) -> None:
        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            for unittest_report in (False, True):
                with self.subTest(marker=marker, unittest_report=unittest_report):
                    quoted = f"unexpected report:\n\n{marker}\n\nOSError: [Errno 28] quoted"
                    source = f"raise AssertionError({quoted!r})\n"
                    if unittest_report:
                        source = (
                            "import unittest\nclass Check(unittest.TestCase):\n"
                            "    def test_value(self):\n"
                            "        " + source + "unittest.main()\n"
                        )
                    code, report, _ = self.run_check(source)
                    self.assertEqual(code, 1, report)
                    self.assertIn("- test: FAIL", report)
                    self.assertNotIn("runner_storage_low", report)

    def test_errno_diagnostic_does_not_require_platform_message_or_other_prefix(self) -> None:
        code, report, _ = self.run_check(
            "print('IOError: [Errno 28] exhausted capacity'); raise SystemExit(1)\n"
        )
        self.assertEqual(code, 75, report)
        self.assertIn("- test: INFRA (runner_storage_low)", report)

    def test_classifier_accepts_bytes_and_none_and_excludes_expected_diagnostics(self) -> None:
        from factory import runner
        cases = [
            (None, None),
            (b"", None),
            (b"\xff\nIOError: [Errno 28] exhausted capacity\n",
             "IOError: [Errno 28] exhausted capacity"),
            ("ENOSPC: scratch allocation failed\n", "ENOSPC: scratch allocation failed"),
            ("runner_storage_low: scratch allocation failed\n",
             "runner_storage_low: scratch allocation failed"),
            (("warning: ENOSPC expected\nWARN: No space left on device\n"
              "expected: os error 28\ncheck.py:8: ResourceWarning: ENOSPC\n"), None),
            ("E   OSError: [Errno 28] exhausted capacity\n",
             "OSError: [Errno 28] exhausted capacity"),
            (("OSError: [Errno 2] missing file\n"
              "AssertionError: expected failure\nOSError: [Errno 28] quoted\n"), None),
        ]
        for output, expected in cases:
            with self.subTest(output=output):
                self.assertEqual(runner.storage_diagnostic(output), expected)

    def test_nested_quoted_chain_and_standalone_cleanup_diagnostics(self) -> None:
        nested = (
            "unexpected nested report:\n"
            + "=" * 70 + "\nFAIL: test_inner (inner.Check.test_inner)\n" + "-" * 70
            + "\nAssertionError: nested regression\n\n"
            "During handling of the above exception, another exception occurred:\n\n"
            "Traceback (most recent call last):\n"
            '  File "inner.py", line 8, in cleanup\n'
            "OSError: [Errno 28] quoted\n"
            + "-" * 70 + "\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n"
        )
        for cleanup, expected in (
            ("", 1),
            ("warning: expected ENOSPC during cleanup", 1),
            ("fatal: cleanup cannot write: No space left on device", 75),
        ):
            with self.subTest(cleanup=cleanup):
                code, report, _ = self.run_check(
                    "import sys, unittest\n"
                    "class Check(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    f"        self.fail({nested!r})\n"
                    "try:\n"
                    "    unittest.main()\n"
                    "finally:\n"
                    f"    print({cleanup!r}, file=sys.stderr)\n"
                )
                self.assertEqual(code, expected, report)
                if expected == 75:
                    self.assertIn("- test: INFRA (runner_storage_low)", report)
                else:
                    self.assertNotIn("runner_storage_low", report)

    def test_quoted_chain_requires_a_complete_exact_traceback_header(self) -> None:
        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            for suffix in (
                "",
                "\n",
                "\n\nTraceback (most recent call last): quoted header\nOSError: [Errno 28] quoted",
            ):
                with self.subTest(marker=marker, suffix=suffix):
                    message = f"unexpected report:\n\n{marker}{suffix}"
                    code, report, _ = self.run_check(f"raise AssertionError({message!r})\n")
                    self.assertEqual(code, 1, report)
                    self.assertIn("- test: FAIL", report)
                    self.assertNotIn("runner_storage_low", report)

    def test_sequential_unittest_reports_keep_later_storage_error(self) -> None:
        import subprocess

        from factory import runner

        source = (
            "import unittest\n"
            "class First(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.fail('ordinary product regression')\n"
            "class Second(unittest.TestCase):\n"
            "    def test_storage(self):\n"
            "        raise OSError(28, 'No space left on device')\n"
            "runner = unittest.TextTestRunner()\n"
            "runner.run(unittest.defaultTestLoader.loadTestsFromTestCase(First))\n"
            "runner.run(unittest.defaultTestLoader.loadTestsFromTestCase(Second))\n"
            "raise SystemExit(1)\n"
        )
        proc = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, check=False)
        self.assertIsNotNone(runner.storage_diagnostic(proc.stderr))
        code, report, _ = self.run_check(source)
        self.assertEqual(code, 75, report)
        self.assertIn("- test: INFRA (runner_storage_low)", report)

    def test_pytest_long_cleanup_chain_is_infrastructure(self) -> None:
        from factory import runner

        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                # pytest's default --tb=long has source excerpts, not Traceback headers.
                output = (
                    "_________________________________ test_cleanup _________________________________\n\n"
                    "    def test_cleanup():\n"
                    "        try:\n"
                    ">           raise AssertionError('ordinary product regression')\n"
                    "E           AssertionError: ordinary product regression\n\n"
                    "test_cleanup.py:3: AssertionError\n\n"
                    f"{marker}\n\n"
                    "    def test_cleanup():\n"
                    "        try:\n"
                    "            raise AssertionError('ordinary product regression')\n"
                    "        except AssertionError:\n"
                    ">           raise OSError(28, 'No space left on device')\n"
                    "E           OSError: [Errno 28] No space left on device\n\n"
                    "test_cleanup.py:5: OSError\n"
                )
                self.assertIsNotNone(runner.storage_diagnostic(output))
                code, report, _ = self.run_check(f"print({output!r}); raise SystemExit(1)\n")
                self.assertEqual(code, 75, report)
                self.assertIn("- test: INFRA (runner_storage_low)", report)

    def test_bare_assertion_quoting_complete_traceback_chain_is_product_failure(self) -> None:
        import subprocess

        from factory import runner

        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                message = (
                    "Traceback (most recent call last):\n"
                    '  File "inner.py", line 2, in check\n'
                    "AssertionError: nested regression\n\n"
                    f"{marker}\n\n"
                    "Traceback (most recent call last):\n"
                    '  File "inner.py", line 4, in cleanup\n'
                    "OSError: [Errno 28] quoted"
                )
                source = f"raise AssertionError({message!r})\n"
                proc = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, check=False)
                self.assertIsNone(runner.storage_diagnostic(proc.stderr))
                code, report, _ = self.run_check(source)
                self.assertEqual(code, 1, report)
                self.assertIn("- test: FAIL", report)
                self.assertNotIn("runner_storage_low", report)

    def test_expected_warning_does_not_hide_later_genuine_diagnostic(self) -> None:
        from factory import runner

        output = "warning: expected ENOSPC\nOSError: [Errno 28] exhausted capacity\n"
        self.assertEqual(
            runner.storage_diagnostic(output), "OSError: [Errno 28] exhausted capacity",
        )
        code, report, _ = self.run_check(f"print({output!r}); raise SystemExit(1)\n")
        self.assertEqual(code, 75, report)
