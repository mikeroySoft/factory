"""A caught test exception stays a definitive error when formatting its traceback raises."""
from __future__ import annotations

import unittest

from scripts import mutation
from tests import test_mutation_module_completion
from tests.test_mutation_proof import TestOutcome

# importlib's name property raises ValueError without arguments; CPython 3.15 reads it
# from the chained exception while formatting the NameError.
PACKAGE_NOT_FOUND = """\
from importlib import metadata
try:
    raise metadata.PackageNotFoundError
except (ValueError, MissingMutantName):
    pass"""
# Same formatter crash on every supported interpreter.
UNFORMATTABLE = """\
class Unformattable(NameError):
    @property
    def name(self):
        raise ValueError('name is unavailable')
raise Unformattable('original failure')"""


class MutationResultReportingTest(unittest.TestCase):
    def setUp(self):
        self.completion = test_mutation_module_completion.MutationModuleCompletionTest("runTest")
        self.addCleanup(self.completion.doCleanups)
        self.completion.setUp()

    def assert_killed(self, body, kind):
        self.completion.runner.module("test_report", [body, "self.assertTrue(True)"])
        process = self.completion.assert_verdict(1, TestOutcome.KILLED)
        self.assertIn(kind, process.stderr)
        self.assertEqual(self.completion.shard_summary("test_report", 1), {
            "module": "test_report", "expected": 2, "run": 1,
            "failures": 0, "errors": 1, "skipped": 0,
            "expected_failures": 0, "unexpected_successes": 0, "stopped": True,
        })
        return process

    def test_nameless_package_not_found_chain_is_a_kill(self):
        self.assert_killed(PACKAGE_NOT_FOUND, "NameError")

    def test_unformattable_exception_is_a_kill_with_both_diagnostics(self):
        process = self.assert_killed(UNFORMATTABLE, "Unformattable")
        self.assertIn("in test_00", process.stderr)
        self.assertIn("traceback formatting raised ValueError", process.stderr)

    def test_unformattable_subtest_exception_is_a_kill(self):
        body = "with self.subTest(case=1):\n" + "".join(
            f"    {line}\n" for line in UNFORMATTABLE.splitlines())
        self.assert_killed(body, "Unformattable")

    def test_unformattable_expected_failure_is_not_a_kill(self):
        self.completion.runner.module("test_report", [UNFORMATTABLE])
        path = self.completion.root / "tests/test_report.py"
        path.write_text(path.read_text().replace(
            "    def test_00", "    @unittest.expectedFailure\n    def test_00"))
        self.completion.assert_verdict(0, TestOutcome.SURVIVED)

    def test_process_exit_while_formatting_stays_incomplete(self):
        self.completion.runner.module("test_report", [
            UNFORMATTABLE.replace("raise ValueError('name is unavailable')", "os._exit(1)"),
        ])
        self.completion.assert_verdict(mutation.INCOMPLETE, TestOutcome.INCOMPETENT)


if __name__ == "__main__":
    unittest.main()
