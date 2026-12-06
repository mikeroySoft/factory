"""Storage diagnostics must not turn quoted product failures into infrastructure."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import gate, lifecycle
from tests.test_gate import gate as run_gate
from tests.test_gate import repo_with_test

ERROR = "OSError: [Errno 28] No space left on device"
SEPARATOR = "=" * 70


def error_report(kind="ERROR", message=ERROR):
    return (f"{SEPARATOR}\n{kind}: test_value (tests.Sample.test_value)\n"
            f"{'-' * 70}\nTraceback (most recent call last):\n{message}\n"
            f"{'-' * 70}\nRan 1 test in 0.001s\n\nFAILED (errors=1)\n")


class StorageReportBoundariesTest(unittest.TestCase):
    def test_gate_distinguishes_storage_diagnostics_from_expected_warning_output(self):
        quoted = error_report("FAIL", "AssertionError: child output:\n" + error_report())
        pytest_quoted = ("___ test_assertion ___\nE       AssertionError: child output:\n"
                         + error_report() + "\nE       " + ERROR)
        genuine = [ERROR, "E       " + ERROR, "fatal: write error: No space left on device",
                   error_report(), "___ test_write ___\nE       " + ERROR]
        for output in genuine:
            with self.subTest(output=output):
                self.assertIsNotNone(gate.storage_diagnostic(output))
        for output in [quoted, pytest_quoted, "warning: " + ERROR,
                       "assert '" + ERROR + "' in report", "print('" + ERROR + "')"]:
            with self.subTest(output=output):
                self.assertIsNone(gate.storage_diagnostic(output))

    def test_nested_summary_does_not_end_outer_assertion(self):
        nested = error_report("FAIL", "AssertionError: child:\n" + error_report())
        output = error_report("FAIL", "AssertionError: grandchild:\n" + nested + error_report())
        self.assertIsNone(gate.storage_diagnostic(output))
        self.assertIsNotNone(gate.storage_diagnostic(error_report() + output))
        pytest_mixed = ("___ test_assertion ___\nE       AssertionError: child:\n" + output
                        + "\n___ test_write ___\nE       " + ERROR)
        self.assertIsNotNone(gate.storage_diagnostic(pytest_mixed))

    def test_completed_storage_error_is_infrastructure_not_product_failure(self):
        scenarios = [(error_report(), 75),
                     (error_report("FAIL", "AssertionError: child:\n" + error_report()), 1),
                     (error_report() + error_report("FAIL", "AssertionError: child:\n" + error_report()), 75)]
        for output, expected in scenarios:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                command = [sys.executable, "-c", f"import sys; print({output!r}); sys.exit(1)"]
                toml = "[[gate.check]]\nname='test'\nrun=" + json.dumps(command) + "\n"
                repo = repo_with_test(Path(tmp), toml)
                code, _, report = run_gate(repo)
                self.assertEqual(code, expected, report)
                self.assertIn("- test: INFRA (runner_storage_low)" if expected == 75
                              else "- test: FAIL", report)
                rows = lifecycle.read_events(repo / ".factory" / "events.jsonl")
                exits = [row for row in rows if row.get("kind") == "exit" and row.get("stage") == "gate"]
                self.assertEqual(exits[-1]["outcome"], "unknown" if expected == 75 else "product_feedback")

    def test_builtin_command_and_timeout_storage_are_infrastructure(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                proc = mock.Mock(pid=123, returncode=1)
                if timeout:
                    proc.communicate.side_effect = [subprocess.TimeoutExpired(["git"], 1, output=ERROR.encode()), (ERROR, None)]
                else:
                    proc.communicate.return_value = (ERROR, None)
                with mock.patch.object(gate.subprocess, "Popen", return_value=proc), \
                        mock.patch.object(gate.os, "killpg"), \
                        self.assertRaisesRegex(gate.RunnerStorageLow, "No space"):
                    gate.timed(["git", "ls-tree"])

    def test_before_fix_real_allocation_error_is_not_expected_failure(self):
        # A process may release files before exit; host free space says nothing about its error.
        completed = subprocess.CompletedProcess(["python"], 1, ERROR, "")
        with mock.patch.object(gate.subprocess, "Popen", side_effect=OSError(28, "No space left on device")), \
                self.assertRaises(gate.RunnerStorageLow):
            gate.timed(completed.args)

    def test_mutation_preparation_storage_exit_is_infrastructure(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = "runner_storage_low\n[Errno 28] No space left on device"
            command = [sys.executable, "-c", f"import sys; print({output!r}); sys.exit(75)"]
            toml = "[[gate.check]]\nname='mutation'\nrun=" + json.dumps(command) + "\n"
            repo = repo_with_test(Path(tmp), toml)
            code, _, report = run_gate(repo)
            self.assertEqual(code, 75, report)
            self.assertIn("- mutation: INFRA (runner_storage_low)", report)


if __name__ == "__main__":
    unittest.main()
