"""Exact-head mutation progress survives a deadline, not a revision change."""
from scripts import mutation
from tests.test_mutation_duration import SPEC2, RunnerDurationTest
from tests.test_mutation_proof import SPEC, TestOutcome, outcome
from tests.test_mutation_scope import git


class MutationResumeTest(RunnerDurationTest):
    def setUp(self):
        import os
        import tempfile
        from unittest import mock

        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"HOME": home}))

    def run_runner(self, *args, **kwargs):
        code, out, err, seen, record = super().run_runner(*args, **kwargs)
        # Preserve the original reproducer's flat-count fixture interface.
        if record is not None:
            record = {**record, **record["counts"]}
        return code, out, err, seen, record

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

    def test_resume_retains_survivors_and_identified_timeouts(self):
        for result in (outcome(TestOutcome.SURVIVED), outcome(TestOutcome.KILLED, "timeout")):
            with self.subTest(result=result):
                self.build()
                args = ["--resume", "--duration", "62"]
                self.run_runner(args, result=result)
                _, _, _, seen, resumed = self.run_runner(args, result=result)
                _, _, _, _, uninterrupted = self.run_runner(["--duration", "62"], result=result)
                self.assertEqual(len(seen["mutant"]), 0)
                for field in ("counts", "status", "reason", "timeout_mutants"):
                    self.assertEqual(resumed[field], uninterrupted[field], field)

    def test_cut_short_and_broken_results_are_retried(self):
        for result, cost in ((outcome(TestOutcome.KILLED, "timeout"), 2),
                             (outcome(TestOutcome.INCOMPETENT), 0)):
            with self.subTest(result=result):
                self.build()
                args = ["--resume", "--duration", "62"]
                code, _, _, _, partial = self.run_runner(args, result=result, mutant_cost=cost)
                self.assertNotEqual(partial["status"], "complete")
                code, _, _, seen, complete = self.run_runner(args)
                self.assertEqual(code, 0)
                self.assertEqual(len(seen["mutant"]), 1)
                self.assertEqual(complete["counts"]["killed"], 1)
