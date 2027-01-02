"""Signal deaths are incomplete mutation evidence, not caught mutants."""
import contextlib
import shlex
import sys
from unittest import mock

from scripts import mutation
from tests.test_mutation_proof import SPEC, RunnerHarness, TestOutcome, outcome
from tests.test_mutation_scope import REAL_RUN


class SignalProofTest(RunnerHarness):
    def run_command(self, source, *, reviewed=False):
        import io
        import os
        import subprocess

        from tests.test_mutation_proof import fake_runner

        command = shlex.join([sys.executable, "-c", source])

        def cosmic_tests(command, timeout):
            # Cosmic Ray 8.7's contract discards the subprocess return code.
            with subprocess.Popen(shlex.split(command), stdout=subprocess.PIPE) as proc:
                stdout, _ = proc.communicate(timeout=timeout)
            return (TestOutcome.KILLED if proc.returncode else TestOutcome.SURVIVED,
                    stdout.decode())

        def execute(*_args):
            # The proof harness fakes baseline launch, not the live mutant lifecycle.
            with mock.patch.object(mutation.subprocess, "run", REAL_RUN):
                result, output = sys.modules["cosmic_ray.mutating"].run_tests(command, 2)
            return outcome(TestOutcome[result.name], output)

        key = mutation.mutation_key(SPEC, outcome(TestOutcome.KILLED))
        registry = {key: {"argument": "reviewed", "reviewer": "reviewer"}} if reviewed else {}
        disproven = []
        original = mutation.stale_equivalents

        def stale(entries, invalid):
            disproven.extend(invalid)
            return original(entries, invalid)

        os.environ[mutation.PROOF_ENV] = str(self.proof)
        os.environ[mutation.PROOF_BASE_ENV] = self.base
        with mock.patch.object(mutation, "load_equivalents", return_value=registry), \
                mock.patch.object(mutation, "stale_equivalents", side_effect=stale), \
                fake_runner(None), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("cosmic_ray.mutating.run_tests", cosmic_tests, create=True), \
                mock.patch("cosmic_ray.mutating.mutate_and_test", side_effect=execute):
            code = mutation.main(["--blocking"])
        return code, disproven

    def test_sigkill_is_error_and_gate_fails(self):
        self.assert_signal("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")

    def test_negative_sigterm_is_error_and_gate_fails(self):
        self.assert_signal("import os, signal; os.kill(os.getpid(), signal.SIGTERM)")

    def test_shell_signal_exits_are_errors(self):
        for code in (137, 143):
            with self.subTest(code=code):
                self.assert_signal(f"raise SystemExit({code})")

    def assert_signal(self, source):
        code, disproven = self.run_command(source, reviewed=True)
        self.assertIn(self.record()["status"], ("error", "incomplete"))
        self.assertEqual(self.record()["counts"]["killed"], 0)
        self.assertEqual(self.record()["counts"]["broken"], 1)
        self.assertEqual(disproven, [])
        self.assertEqual(code, 1)
        self.assertEqual(self.verdict(code), "FAIL")

    def test_exit_one_remains_caught(self):
        code, _ = self.run_command("raise SystemExit(1)")
        self.assertEqual(self.record()["counts"]["killed"], 1)
        self.assertEqual(code, 0)
        self.assertEqual(self.verdict(code), "PASS")
