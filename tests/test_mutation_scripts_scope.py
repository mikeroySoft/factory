"""Scripts-only PR mutation proofs use the same trusted scope as their reader."""
import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from factory import gate, mutation_scope
from scripts import mutation
from tests.test_mutation_proof import KILLED, RunnerHarness, fake_runner
from tests.test_mutation_scope import commit, git


class ScriptsScopeTest(RunnerHarness):
    def setUp(self):
        super().setUp()
        git(self.root, "checkout", "-q", "--detach", self.base)
        self.head = commit(self.root, {"scripts/tool.py": "value = 1\n"}, "scripts only")

    def test_scripts_only_pr_proof_samples_changed_lines(self):
        spec = SimpleNamespace(module_path=Path("scripts/tool.py"), operator_name="NumberReplacer",
                               occurrence=0, start_pos=(1, 0), end_pos=(1, 9))
        os.environ[mutation.PROOF_ENV] = str(self.proof)
        os.environ[mutation.PROOF_BASE_ENV] = self.base
        with fake_runner(KILLED), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(mutation, "sample", return_value=([spec], 1)) as sample:
            code = mutation.main(["--blocking"])
        self.assertEqual(code, 0)
        self.assertTrue(sample.called)
        self.assertEqual(sample.call_args.args[0], {"scripts/tool.py": {1}})
        proof = self.record()
        self.assertEqual(proof["files"], ["scripts/tool.py"])
        self.assertEqual(proof["counts"]["ran"], 1)
        self.assertEqual(proof["scope"], mutation_scope.compute(self.base).receipt())
        self.assertEqual(self.verdict(code), "PASS")

    def test_reader_rejects_old_factory_only_skip_for_scripts_change(self):
        old_scope = mutation_scope.Scope(self.base, self.base, self.head, ())
        proof = mutation.proof_record(
            mode="blocking", status="skip", reason="no-applicable-files", exit_code=0,
            files=[], scope=old_scope.receipt())
        verdict, detail = gate.read_mutation_proof(
            json.dumps(proof).encode(), 0, mutation_scope.compute(self.base))
        self.assertEqual(verdict, "FAIL")
        self.assertIn("stale or mismatched scope", detail)
