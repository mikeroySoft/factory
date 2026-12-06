from __future__ import annotations

import contextlib
import errno
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import mutation
from tests.test_mutation_deadline import MutationDeadlineTest, TestOutcome

DIAGNOSTIC = "OSError: [Errno 28] No space left on device\n"
QUOTED = "FAIL: test_message\nAssertionError: unexpected report:\n" + DIAGNOSTIC


class MutationStorageTest(unittest.TestCase):
    def runner(self, *, baseline=None, result=None, clock=None, prep=None):
        scope = SimpleNamespace(head="head", receipt=dict)
        def scope_lines(_base, computed):
            computed.append(scope)
            return {"factory/example.py": {1}}

        attrs = SimpleNamespace(evolve=lambda value, **changes: SimpleNamespace(**{**vars(value), **changes}))
        mutate = mock.Mock(return_value=result or SimpleNamespace(
            test_outcome=TestOutcome.KILLED, output="", diff=""))
        modules = {"attrs": attrs, "cosmic_ray": types.ModuleType("cosmic_ray"),
                   "cosmic_ray.mutating": SimpleNamespace(mutate_and_test=mutate),
                   "cosmic_ray.work_item": SimpleNamespace(TestOutcome=TestOutcome)}
        calls = 0

        def process(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                if prep:
                    raise prep
                return subprocess.CompletedProcess([], 0, "", "")
            if isinstance(baseline, Exception):
                raise baseline
            return baseline or subprocess.CompletedProcess([], 0, "", "")

        with tempfile.TemporaryDirectory() as directory:
            proof = Path(directory) / "proof.json"
            output = io.StringIO()
            with mock.patch.dict(os.environ, {mutation.PROOF_ENV: str(proof), mutation.PROOF_BASE_ENV: "base"}), \
                    mock.patch.dict(sys.modules, modules), \
                    mock.patch.object(mutation.time, "monotonic", side_effect=clock or (lambda: 0)), \
                    mock.patch.object(mutation, "scope_lines", side_effect=scope_lines), \
                    mock.patch.object(mutation, "pinned_drift", return_value=[]), \
                    mock.patch.object(mutation, "exclude_non_head", return_value=[]), \
                    mock.patch.object(mutation, "WORKERS", 1), \
                    mock.patch.object(mutation, "sample", return_value=([MutationDeadlineTest.spec], 1)), \
                    mock.patch.object(mutation.subprocess, "run", side_effect=process), \
                    mock.patch.object(mutation.shutil, "copytree"), \
                    mock.patch.object(mutation, "stale_equivalents", return_value=False) as stale, \
                    contextlib.redirect_stdout(output):
                code = mutation.main(["--blocking"])
            return code, output.getvalue(), proof.exists(), mutate, stale

    def assert_infra(self, **kwargs):
        code, output, proof, mutate, stale = self.runner(**kwargs)
        self.assertEqual(code, 75)
        self.assertIn("runner_storage_low", output)
        self.assertFalse(proof)
        self.assertNotIn("included in killed", output)
        self.assertEqual(stale.call_count, 1)
        return mutate

    def test_baseline_timeout_captured_storage(self):
        for stdout, stderr in ((DIAGNOSTIC, None), (DIAGNOSTIC.encode(), None),
                               (b"partial", DIAGNOSTIC.encode())):
            with self.subTest(stdout=stdout, stderr=stderr):
                self.assert_infra(baseline=subprocess.TimeoutExpired("suite", 1, output=stdout, stderr=stderr)).assert_not_called()

    def test_completed_baseline_storage_precedes_deadline(self):
        self.assert_infra(baseline=subprocess.CompletedProcess([], 1, DIAGNOSTIC, ""),
                          clock=iter([0, 0, 0, 0, 2000]).__next__).assert_not_called()

    def test_baseline_assertion_quoting_storage_is_product_failure(self):
        code, output, _, mutate, _ = self.runner(baseline=subprocess.CompletedProcess([], 1, QUOTED, ""))
        self.assertEqual(code, 1)
        self.assertIn("baseline suite failed", output)
        mutate.assert_not_called()

    def test_mutant_storage_precedes_accounting(self):
        self.assert_infra(result=SimpleNamespace(test_outcome=TestOutcome.INCOMPETENT,
                                                output=DIAGNOSTIC, diff=""))

    def test_preparation_oserror_storage(self):
        self.assert_infra(prep=OSError(errno.ENOSPC, "No space left on device"))

    def boundary(self, stdout=b"", stderr=b"", *, timeout=None, final=(b"", b""), error=None):
        proc = mock.MagicMock(returncode=1, pid=123)
        proc.__enter__.return_value = proc
        proc.communicate.side_effect = [timeout, final] if timeout else None
        proc.communicate.return_value = (stdout, stderr)
        with mock.patch.dict(sys.modules, {"cosmic_ray.work_item": SimpleNamespace(TestOutcome=TestOutcome)}), \
                mock.patch.object(mutation.subprocess, "Popen", side_effect=error, return_value=proc), \
                mock.patch.object(mutation.os, "killpg"), mock.patch.object(mutation.os, "getpgid", return_value=123):
            return mutation.mutant_tests("suite", 1)

    def test_completed_mutant_storage_on_either_stream(self):
        for stdout, stderr in ((DIAGNOSTIC.encode(), b""), (b"", DIAGNOSTIC.encode())):
            with self.subTest(stderr=stderr):
                outcome, output = self.boundary(stdout, stderr)
                self.assertEqual(outcome, TestOutcome.INCOMPETENT)
                self.assertIn(DIAGNOSTIC.strip(), output)

    def test_mutant_timeout_retains_exception_and_final_output(self):
        for captured, final in ((DIAGNOSTIC.encode(), (b"", b"")),
                                (b"", (b"", DIAGNOSTIC.encode()))):
            with self.subTest(captured=captured):
                outcome, output = self.boundary(timeout=subprocess.TimeoutExpired(
                    "suite", 1, output=b"partial", stderr=captured), final=final)
                self.assertEqual(outcome, TestOutcome.INCOMPETENT)
                self.assertIn(DIAGNOSTIC.strip(), output)

    def test_mutant_assertion_quoting_storage_remains_killed(self):
        outcome, _ = self.boundary(stderr=QUOTED.encode())
        self.assertEqual(outcome, TestOutcome.KILLED)

    def test_mutant_launch_oserror_preserves_storage_diagnostic(self):
        outcome, output = self.boundary(error=OSError(errno.ENOSPC, "No space left on device"))
        self.assertEqual(outcome, TestOutcome.INCOMPETENT)
        self.assertIn("No space left on device", output)

    def test_mutation_exhaustion_is_not_a_killed_mutant_or_check_failure(self):
        with self.subTest(phase="baseline"):
            self.assert_infra(baseline=subprocess.TimeoutExpired(
                "suite", 1, output=b"partial", stderr=DIAGNOSTIC.encode()),
            ).assert_not_called()
        with self.subTest(phase="mutant"):
            outcome, output = self.boundary(timeout=subprocess.TimeoutExpired(
                "suite", 1, output=b"partial", stderr=DIAGNOSTIC.encode()),
                final=(b"final partial output", b""))
            self.assertEqual(outcome, TestOutcome.INCOMPETENT)
            self.assertIn(DIAGNOSTIC.strip(), output)
            self.assert_infra(result=SimpleNamespace(
                test_outcome=outcome, output=output, diff=""))

    def test_nested_assertion_report_does_not_hide_independent_storage_error(self):
        nested = ("FAIL: test_assertion\nAssertionError: child report:\n"
                  + "=" * 70 + "\nERROR: test_write\n" + DIAGNOSTIC
                  + "Ran 1 test\nFAILED (errors=1)\nERROR: quoted again\n" + DIAGNOSTIC)
        killed, _ = self.boundary(stderr=nested.encode())
        self.assertEqual(killed, TestOutcome.KILLED)
        incomplete, output = self.boundary(
            stderr=("ERROR: test_write\n" + DIAGNOSTIC + nested).encode())
        self.assertEqual(incomplete, TestOutcome.INCOMPETENT)
        self.assert_infra(result=SimpleNamespace(
            test_outcome=incomplete, output=output, diff=""))
