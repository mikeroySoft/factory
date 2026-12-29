"""Real child-process coverage for module errors, fixture skips and diagnostics."""
from __future__ import annotations

import json
import shlex
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from scripts import mutation
from tests import test_mutation_proof, test_mutation_shards


class MutationModuleCompletionTest(unittest.TestCase):
    def setUp(self):
        self.runner = test_mutation_shards.MutationShardRunnerTest("runTest")
        self.addCleanup(self.runner.doCleanups)
        self.runner.setUp()
        self.root = self.runner.root
        (self.root / "factory").mkdir()
        (self.root / "factory/__init__.py").write_text("")

    def assert_verdict(self, code, outcome):
        command = self.runner.command()
        process = test_mutation_shards.REAL_RUN(
            shlex.split(command), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, code, process.stdout + process.stderr)
        self.assertEqual(self.runner.classify(command), outcome)
        return process

    def shard_summary(self, module, code, *, fixture_skipped=0):
        path = self.root / (module + ".json")
        process = test_mutation_shards.REAL_RUN(
            self.runner.shard_command(module, path), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, code, process.stdout + process.stderr)
        summary = json.loads(path.read_text())
        fields = {
            "module", "expected", "run", "failures", "errors", "skipped",
            "expected_failures", "unexpected_successes", "stopped",
        }
        if fixture_skipped:
            fields.add("fixture_skipped")
        self.assertEqual(set(summary), fields)
        self.assertEqual(summary["module"], module)
        return summary

    def importing_module(self, *, fixture=False):
        self.runner.module("test_import", ["self.fail('broken import must prevent this test')"])
        path = self.root / "tests/test_import.py"
        source = path.read_text()
        if fixture:
            source += "\ndef setUpModule():\n    import factory.broken\n"
        else:
            source = "import factory.broken\n" + source
        path.write_text(source)

    def test_exceptions_importing_factory_module_are_definitive_kills(self):
        self.importing_module()
        for kind, source in (
            ("SyntaxError", "def broken(:\n"),
            ("ImportError", "raise ImportError('broken factory import')\n"),
            ("RuntimeError", "raise RuntimeError('broken factory import')\n"),
        ):
            with self.subTest(exception=kind):
                (self.root / "factory/broken.py").write_text(source)
                process = self.assert_verdict(1, test_mutation_proof.TestOutcome.KILLED)
                self.assertIn(kind, process.stdout + process.stderr)
                summary = self.shard_summary("test_import", 1)
                self.assertEqual(summary["errors"], 1)
                self.assertEqual(summary["failures"], 0)

    def test_exceptions_importing_factory_from_module_fixture_are_definitive_kills(self):
        self.importing_module(fixture=True)
        for kind, source in (
            ("SyntaxError", "def broken(:\n"),
            ("ImportError", "raise ImportError('broken fixture import')\n"),
            ("RuntimeError", "raise RuntimeError('broken fixture import')\n"),
        ):
            with self.subTest(exception=kind):
                (self.root / "factory/broken.py").write_text(source)
                process = self.assert_verdict(1, test_mutation_proof.TestOutcome.KILLED)
                self.assertIn(kind, process.stdout + process.stderr)
                summary = self.shard_summary("test_import", 1)
                self.assertEqual(summary["errors"], 1)
                self.assertEqual(summary["failures"], 0)

    def test_factory_import_process_exit_is_incomplete_not_a_kill(self):
        for fixture in (False, True):
            self.importing_module(fixture=fixture)
            for code in (0, 1):
                with self.subTest(fixture=fixture, code=code):
                    (self.root / "factory/broken.py").write_text(
                        f"import os\nos._exit({code})\n",
                    )
                    self.assert_verdict(mutation.INCOMPLETE,
                                        test_mutation_proof.TestOutcome.INCOMPETENT)

    def skipped_module(self, *, fixture):
        self.runner.module("test_skips", ["self.fail('fixture should skip this test')"] * 2)
        path = self.root / "tests/test_skips.py"
        source = path.read_text()
        if fixture == "module":
            source += "\ndef setUpModule():\n    raise unittest.SkipTest('module unavailable')\n"
            second_body = "self.fail('module fixture should skip this class too')"
        else:
            source = source.replace(
                "class Cases(unittest.TestCase):\n",
                "class Cases(unittest.TestCase):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        raise unittest.SkipTest('class unavailable')\n",
            )
            second_body = "self.assertTrue(True)"
        source += (
            "\nclass RemainingCases(unittest.TestCase):\n"
            f"    def test_00(self):\n        {second_body}\n"
            f"    def test_01(self):\n        {second_body}\n"
        )
        path.write_text(source)
        return path

    def test_module_fixture_skip_accounts_for_every_test_in_multiple_classes(self):
        self.skipped_module(fixture="module")
        self.assert_verdict(0, test_mutation_proof.TestOutcome.SURVIVED)
        self.assertEqual(self.shard_summary("test_skips", 0, fixture_skipped=4), {
            "module": "test_skips", "expected": 4, "run": 0,
            "failures": 0, "errors": 0, "skipped": 1, "fixture_skipped": 4,
            "expected_failures": 0, "unexpected_successes": 0, "stopped": False,
        })

    def test_class_fixture_skip_accounts_for_tests_without_skipping_other_class(self):
        self.skipped_module(fixture="class")
        self.assert_verdict(0, test_mutation_proof.TestOutcome.SURVIVED)
        self.assertEqual(self.shard_summary("test_skips", 0, fixture_skipped=2), {
            "module": "test_skips", "expected": 4, "run": 2,
            "failures": 0, "errors": 0, "skipped": 1, "fixture_skipped": 2,
            "expected_failures": 0, "unexpected_successes": 0, "stopped": False,
        })

    def test_skipped_class_does_not_hide_partial_clean_stop_in_another_class(self):
        path = self.skipped_module(fixture="class")
        path.write_text(path.read_text().replace(
            "class RemainingCases(unittest.TestCase):\n"
            "    def test_00(self):\n        self.assertTrue(True)\n",
            "class RemainingCases(unittest.TestCase):\n"
            "    def test_00(self):\n        self._outcome.result.stop()\n",
        ))
        self.assert_verdict(mutation.INCOMPLETE, test_mutation_proof.TestOutcome.INCOMPETENT)
        self.assertEqual(self.shard_summary("test_skips", 0, fixture_skipped=2), {
            "module": "test_skips", "expected": 4, "run": 1,
            "failures": 0, "errors": 0, "skipped": 1, "fixture_skipped": 2,
            "expected_failures": 0, "unexpected_successes": 0, "stopped": True,
        })

    def test_incomplete_mutant_preserves_stderr_diagnostic_without_changing_outcome(self):
        diagnostic = "incomplete test shards: test_missing: missing completion evidence"
        command = shlex.join([
            sys.executable, "-c",
            f"import sys; print({diagnostic!r}, file=sys.stderr); raise SystemExit(3)",
        ])
        with mock.patch.dict(sys.modules, {
            "cosmic_ray.work_item": SimpleNamespace(TestOutcome=test_mutation_proof.TestOutcome),
        }):
            outcome, output = mutation.mutant_tests(command, 15)
        self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)
        self.assertIn(diagnostic, output)


if __name__ == "__main__":
    unittest.main()
