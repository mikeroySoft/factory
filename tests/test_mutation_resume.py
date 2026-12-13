"""Exact-head mutation progress survives a deadline, not a revision change."""
from scripts import mutation
from tests.test_mutation_duration import RunnerDurationTest, SPEC2
from tests.test_mutation_proof import SPEC
from tests.test_mutation_scope import git


class MutationResumeTest(RunnerDurationTest):
    def test_resume_matches_uninterrupted_and_rejects_other_head(self):
        self.build()
        args = ["--resume", "--duration", "62"]
        sampled = ([SPEC, SPEC2], 2)
        code, _, _, seen, partial = self.run_runner(
            args, sampled=sampled, baseline_cost=0.5, mutant_cost=1.1)
        self.assertEqual(code, 1)
        self.assertEqual(partial["ran"], 1)
        self.assertEqual(len(seen["mutant"]), 1)
        code, _, _, seen, resumed = self.run_runner(args, sampled=sampled)
        self.assertEqual(code, 0)
        self.assertEqual(len(seen["mutant"]), 1)
        _, _, _, _, uninterrupted = self.run_runner(
            ["--duration", "62"], sampled=sampled)
        for field in (*mutation.PROOF_COUNTS, "status", "reason", "timeout_mutants"):
            self.assertEqual(resumed[field], uninterrupted[field], field)
        (self.root / "docs/guide.md").write_text("new revision\n")
        git(self.root, "add", "docs/guide.md")
        git(self.root, "commit", "-qm", "different head")
        code, _, _, seen, record = self.run_runner(args, sampled=sampled)
        self.assertEqual(code, 0)
        self.assertEqual(len(seen["mutant"]), 2)
        self.assertEqual(record["ran"], 2)
