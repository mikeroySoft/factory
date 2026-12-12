"""Scripts-only PRs must participate in the shared mutation proof contract."""
from types import SimpleNamespace
from pathlib import Path

from factory import gate, mutation_scope
from tests.test_mutation_proof import RunnerHarness, SPEC
from tests.test_mutation_scope import commit, git


class ScriptsScopeTest(RunnerHarness):
    def setUp(self):
        super().setUp()
        git(self.root, "checkout", "-q", "--detach", self.base)
        self.head = commit(self.root, {"scripts/example.py": "value = 1\n"}, "scripts only")

    def test_scripts_only_pr_proof_samples_changed_lines(self):
        spec = SimpleNamespace(**{**vars(SPEC), "module_path": Path("scripts/example.py")})
        code, _, observed = self.runner(["--blocking"], sampled=([spec], 1))
        self.assertEqual(code, 0)
        self.assertTrue(any(event[0] == "mutant" for event in observed))
        record = self.record()
        self.assertEqual(record["files"], ["scripts/example.py"])
        self.assertEqual(record["scope"]["lines"], 1)
        self.assertEqual(record["counts"]["ran"], 1)
        self.assertEqual(self.verdict(code), "PASS")

    def test_reader_rejects_factory_only_skip_receipt(self):
        stale = mutation_scope.Scope(self.base, self.base, self.head, ())
        receipt = {"status": "skip", "reason": "no-applicable-files", "files": [],
                   "scope": stale.receipt(), "counts": {"planned": 0, "ran": 0, "killed": 0}}
        expected = mutation_scope.compute(self.base)
        self.assertEqual(expected.lines, {"scripts/example.py": {1}})
        self.assertEqual(gate.read_mutation_proof(receipt, 0, expected)[0], "FAIL")
