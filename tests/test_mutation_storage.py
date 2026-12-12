"""Storage exhaustion is infrastructure evidence, never a caught mutation."""
from __future__ import annotations

import contextlib
import errno
import io
import os
import shlex
import subprocess
import sys
from unittest import mock

from scripts import mutation
from tests.test_mutation_proof import RunnerHarness, TestOutcome, fake_runner, outcome

STORAGE_ERROR = "OSError: [Errno 28] No space left on device: '/tmp/result'\n"
STORAGE_REPORT = (
    "======================================================================\n"
    "ERROR: test_write (tests.test_example.ExampleTest.test_write)\n"
    "----------------------------------------------------------------------\n"
    "Traceback (most recent call last):\n"
    '  File "tests/test_example.py", line 8, in test_write\n'
    '    path.write_text("result")\n'
    + STORAGE_ERROR
    + "\n----------------------------------------------------------------------\n"
    "Ran 1 test in 0.001s\n\nFAILED (errors=1)\n"
)
ASSERTION_REPORT = (
    "======================================================================\n"
    "FAIL: test_value (tests.test_example.ExampleTest.test_value)\n"
    "----------------------------------------------------------------------\n"
    "Traceback (most recent call last):\n"
    '  File "tests/test_example.py", line 8, in test_value\n'
    "    self.assertEqual(value, 1)\n"
    "AssertionError: 2 != 1\n"
)


class MutationStorageTest(RunnerHarness):
    def execute(self, *, baseline=None, result=None, source=None, expired=False):
        os.environ[mutation.PROOF_ENV] = str(self.proof)
        os.environ[mutation.PROOF_BASE_ENV] = self.base
        output = io.StringIO()
        result = outcome(TestOutcome.KILLED) if result is None else result
        clock = [0, 0, 0, 0, 2000] if expired else None
        with fake_runner(result, clock=clock), contextlib.redirect_stdout(output):
            process = mutation.subprocess.run

            def run(command, **kwargs):
                if command[:1] == ["env"] and baseline is not None:
                    if isinstance(baseline, BaseException):
                        raise baseline
                    return baseline
                return process(command, **kwargs)

            def execute_mutant(*_args):
                state, text = sys.modules["cosmic_ray.mutating"].run_tests(
                    shlex.join([sys.executable, "-c", source]), 2,
                )
                return outcome(state, text)

            with mock.patch.object(mutation.subprocess, "run", side_effect=run):
                if source is None:
                    code = mutation.main(["--blocking"])
                else:
                    with mock.patch("cosmic_ray.mutating.mutate_and_test", side_effect=execute_mutant):
                        code = mutation.main(["--blocking"])
        return code, output.getvalue()

    def assert_storage(self, code, output):
        self.assertEqual(code, 75, output)
        self.assertIn("runner_storage_low", output)
        self.assertNotIn("baseline suite failed", output)
        self.assertNotIn("mutation check broke", output)
        self.assertNotIn("included in killed", output)
        record = self.record()
        if record is not None:
            self.assertNotEqual(record["status"], "complete")
            self.assertEqual(record["counts"]["killed"], 0)

    def test_mutation_exhaustion_is_not_a_killed_mutant_or_check_failure(self):
        code, output = self.execute(source="raise OSError(28, 'No space left on device')")
        self.assert_storage(code, output)

    def test_chained_cleanup_storage_error_is_not_a_killed_mutant(self):
        for cause in ("", " from original"):
            with self.subTest(cause=cause):
                code, output = self.execute(source=(
                    "try:\n"
                    "    raise AssertionError('ordinary product regression')\n"
                    "except AssertionError as original:\n"
                    f"    raise OSError(28, 'No space left on device'){cause}\n"
                ))
                self.assert_storage(code, output)

    def test_pytest_quoted_exception_chain_remains_a_killed_assertion(self):
        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                report = (
                    f"E   AssertionError: unexpected report:\nE   {marker}\n"
                    "E   OSError: [Errno 28] No space left on device"
                )
                code, output = self.execute(result=outcome(TestOutcome.KILLED, report))
                self.assertEqual(code, 0, output)
                self.assertEqual(self.record()["counts"]["killed"], 1)
                self.assertNotIn("runner_storage_low", output)

    def test_baseline_completed_storage_output_is_infrastructure(self):
        code, output = self.execute(baseline=subprocess.CompletedProcess([], 1, STORAGE_REPORT, ""))
        self.assert_storage(code, output)

    def test_baseline_timeout_retains_byte_and_string_stdout_and_stderr(self):
        for field in ("output", "stderr"):
            for binary in (False, True):
                with self.subTest(field=field, binary=binary):
                    diagnostic = STORAGE_REPORT.encode() if binary else STORAGE_REPORT
                    timeout = subprocess.TimeoutExpired("baseline", 1, **{field: diagnostic})
                    code, output = self.execute(baseline=timeout)
                    self.assert_storage(code, output)

    def test_completed_storage_output_precedes_exhausted_deadline(self):
        code, output = self.execute(
            baseline=subprocess.CompletedProcess([], 1, STORAGE_REPORT, ""), expired=True,
        )
        self.assert_storage(code, output)
        self.assertNotIn("baseline suite did not finish", output)

    def test_cosmic_ray_swallowed_storage_output_is_infrastructure(self):
        code, output = self.execute(result=outcome(TestOutcome.INCOMPETENT, STORAGE_ERROR))
        self.assert_storage(code, output)

    def test_cosmic_ray_killed_storage_output_is_still_infrastructure(self):
        code, output = self.execute(result=outcome(TestOutcome.KILLED, STORAGE_REPORT))
        self.assert_storage(code, output)

    def test_mixed_assertion_and_real_storage_error_is_infrastructure(self):
        report = STORAGE_REPORT.split("\n----------------------------------------------------------------------\nRan", 1)[0]
        report += "\n" + ASSERTION_REPORT
        report += "\n----------------------------------------------------------------------\nRan 2 tests in 0.001s\n\nFAILED (failures=1, errors=1)\n"
        code, output = self.execute(result=outcome(TestOutcome.KILLED, report))
        self.assert_storage(code, output)

    def test_pytest_real_error_prefix_is_infrastructure(self):
        report = "tests/test_example.py:8: in test_write\n    path.write_text('x')\nE   " + STORAGE_ERROR
        code, output = self.execute(result=outcome(TestOutcome.KILLED, report))
        self.assert_storage(code, output)

    def test_storage_exception_from_mutation_work_is_infrastructure(self):
        with fake_runner(outcome(TestOutcome.KILLED)), \
                mock.patch.object(mutation, "sample", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = mutation.main(["--blocking"])
        self.assert_storage(code, output.getvalue())

    def test_nested_quoted_storage_report_remains_a_killed_assertion(self):
        source = (
            "import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        self.assertEqual({STORAGE_REPORT!r}, 'expected report')\n"
            "unittest.main()\n"
        )
        code, output = self.execute(source=source)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.record()["counts"]["killed"], 1)
        self.assertNotIn("runner_storage_low", output)

    def test_expected_storage_warning_remains_a_killed_assertion(self):
        source = (
            "import warnings\n"
            f"warnings.warn({STORAGE_ERROR!r})\n"
            "raise AssertionError('ordinary product regression')\n"
        )
        code, output = self.execute(source=source)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.record()["counts"]["killed"], 1)
        self.assertNotIn("runner_storage_low", output)

    def test_ordinary_baseline_timeout_remains_incomplete(self):
        code, output = self.execute(baseline=subprocess.TimeoutExpired("baseline", 1, output=b"still running"))
        self.assertEqual(code, 1, output)
        self.assertIn("baseline suite did not finish", output)
        self.assertEqual(self.record()["reason"], "baseline-deadline")
        self.assertNotIn("runner_storage_low", output)

    def test_mutant_timeout_retains_storage_output(self):
        process = mock.MagicMock()
        process.communicate.side_effect = [
            subprocess.TimeoutExpired("mutant", 1, output=b"", stderr=STORAGE_REPORT.encode()),
            (b"", STORAGE_REPORT.encode()),
        ]
        process.pid = 12345
        with fake_runner(outcome(TestOutcome.KILLED)), \
                mock.patch.object(mutation.subprocess, "Popen") as popen, \
                mock.patch.object(mutation.os, "killpg"), \
                mock.patch.object(mutation.os, "getpgid", return_value=12345):
            popen.return_value.__enter__.return_value = process
            with self.assertRaises(RuntimeError) as raised:
                mutation.mutant_tests("python -m unittest", 1)
        self.assertIn("runner_storage_low", str(raised.exception))

    def test_ordinary_mutant_timeout_is_unchanged(self):
        process = mock.MagicMock()
        process.communicate.side_effect = [subprocess.TimeoutExpired("mutant", 1), (b"", b"")]
        process.pid = 12345
        with fake_runner(outcome(TestOutcome.KILLED)), \
                mock.patch.object(mutation.subprocess, "Popen") as popen, \
                mock.patch.object(mutation.os, "killpg"), \
                mock.patch.object(mutation.os, "getpgid", return_value=12345):
            popen.return_value.__enter__.return_value = process
            state, output = mutation.mutant_tests("python -m unittest", 1)
        self.assertEqual((state, output), (TestOutcome.KILLED, "timeout"))

    def test_finally_storage_error_after_failing_unittest_report_is_infrastructure(self):
        for message in ("ordinary product regression", STORAGE_REPORT):
            with self.subTest(message=message):
                source = (
                    "import unittest\n"
                    "class Example(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    f"        self.fail({message!r})\n"
                    "try:\n"
                    "    unittest.main()\n"
                    "finally:\n"
                    "    raise OSError(28, 'No space left on device')\n"
                )
                code, output = self.execute(source=source)
                self.assert_storage(code, output)

    def test_unprefixed_quoted_chain_remains_a_killed_assertion(self):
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
                            "import unittest\nclass Example(unittest.TestCase):\n"
                            "    def test_value(self):\n"
                            "        " + source + "unittest.main()\n"
                        )
                    code, output = self.execute(source=source)
                    self.assertEqual(code, 0, output)
                    self.assertEqual(self.record()["counts"]["killed"], 1)
                    self.assertNotIn("runner_storage_low", output)

    def test_errno_diagnostic_does_not_require_platform_message_or_other_prefix(self):
        code, output = self.execute(
            source="print('IOError: [Errno 28] exhausted capacity'); raise SystemExit(1)",
        )
        self.assert_storage(code, output)

    def test_classifier_accepts_bytes_and_none_and_excludes_expected_diagnostics(self):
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
                self.assertEqual(mutation.storage_diagnostic(output), expected)

    def test_nested_quoted_chain_and_standalone_cleanup_diagnostics(self):
        nested = (
            "unexpected nested report:\n" + ASSERTION_REPORT
            + "\nDuring handling of the above exception, another exception occurred:\n\n"
            "Traceback (most recent call last):\n"
            '  File "inner.py", line 8, in cleanup\n'
            + STORAGE_ERROR
            + "-" * 70 + "\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n"
        )
        for cleanup, infrastructure in (
            ("", False),
            ("warning: expected ENOSPC during cleanup", False),
            ("fatal: cleanup cannot write: No space left on device", True),
        ):
            with self.subTest(cleanup=cleanup):
                self.proof.unlink(missing_ok=True)
                code, output = self.execute(source=(
                    "import sys, unittest\n"
                    "class Example(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    f"        self.fail({nested!r})\n"
                    "try:\n"
                    "    unittest.main()\n"
                    "finally:\n"
                    f"    print({cleanup!r}, file=sys.stderr)\n"
                ))
                if infrastructure:
                    self.assert_storage(code, output)
                else:
                    self.assertEqual(code, 0, output)
                    self.assertEqual(self.record()["counts"]["killed"], 1)
                    self.assertNotIn("runner_storage_low", output)

    def test_quoted_chain_requires_a_complete_exact_traceback_header(self):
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
                    code, output = self.execute(source=f"raise AssertionError({message!r})\n")
                    self.assertEqual(code, 0, output)
                    self.assertEqual(self.record()["counts"]["killed"], 1)
                    self.assertNotIn("runner_storage_low", output)

    def test_sequential_unittest_reports_keep_later_storage_error(self):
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
        code, output = self.execute(source=source)
        self.assert_storage(code, output)

    def test_pytest_long_cleanup_chain_is_infrastructure(self):
        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                report = (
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
                self.assertIsNotNone(mutation.storage_diagnostic(report))
                code, output = self.execute(result=outcome(TestOutcome.KILLED, report))
                self.assert_storage(code, output)

    def test_bare_assertion_quoting_complete_traceback_chain_remains_killed(self):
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
                code, output = self.execute(source=f"raise AssertionError({message!r})\n")
                self.assertEqual(code, 0, output)
                self.assertEqual(self.record()["counts"]["killed"], 1)
                self.assertNotIn("runner_storage_low", output)

    def test_expected_warning_does_not_hide_later_genuine_diagnostic(self):
        report = "warning: expected ENOSPC\nOSError: [Errno 28] exhausted capacity\n"
        self.assertEqual(
            mutation.storage_diagnostic(report), "OSError: [Errno 28] exhausted capacity",
        )
        code, output = self.execute(result=outcome(TestOutcome.KILLED, report))
        self.assert_storage(code, output)
