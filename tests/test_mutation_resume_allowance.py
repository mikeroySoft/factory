"""Timeout checkpoints are evidence for one effective mutant allowance only."""
import os
from unittest import mock

from tests import test_mutation_resume
from tests.test_mutation_proof import TestOutcome, outcome


class MutationResumeAllowanceTest(test_mutation_resume.MutationResumeTest):
    def build(self, toml=None):
        super().build(toml)
        home = self.root.parent / "home"
        home.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(home)}))
        self.home = home

    def assert_same_completion(self, resumed, uninterrupted):
        for field in ("counts", "status", "reason", "timeout_mutants", "exit"):
            self.assertEqual(resumed[field], uninterrupted[field], field)

    def test_later_allowance_retries_timeout_and_matches_blocking_survivor(self):
        self.build()
        timeout = outcome(TestOutcome.KILLED, "timeout")
        code, _, _, seen, first = self.run_runner(
            ["--blocking", "--resume", "--duration", "62"], result=timeout)
        self.assertEqual(code, 0)
        self.assertEqual(seen["mutant"], [0.5])
        self.assertEqual(first["counts"]["timeouts"], 1)

        survivor = outcome(TestOutcome.SURVIVED)
        code, _, _, seen, resumed = self.run_runner(
            ["--blocking", "--resume", "--duration", "64"], result=survivor)
        uninterrupted_code, _, _, _, uninterrupted = self.run_runner(
            ["--blocking", "--duration", "64"], result=survivor)
        self.assertEqual(code, 1)
        self.assertEqual(code, uninterrupted_code)
        self.assertEqual(seen["mutant"], [1.0])
        self.assertEqual(resumed["counts"]["blocking_survivors"], 1)
        self.assert_same_completion(resumed, uninterrupted)

    def test_same_allowance_retains_timeout(self):
        self.build()
        args = ["--blocking", "--resume", "--duration", "62"]
        timeout = outcome(TestOutcome.KILLED, "timeout")
        self.run_runner(args, result=timeout)
        code, _, _, seen, resumed = self.run_runner(
            args, result=outcome(TestOutcome.SURVIVED))
        _, _, _, _, uninterrupted = self.run_runner(
            ["--blocking", "--duration", "62"], result=timeout)
        self.assertEqual(code, 0)
        self.assertEqual(seen["mutant"], [])
        self.assert_same_completion(resumed, uninterrupted)

    def test_ordinary_kill_survives_allowance_change(self):
        self.build()
        self.run_runner(["--blocking", "--resume", "--duration", "62"])
        code, _, _, seen, resumed = self.run_runner(
            ["--blocking", "--resume", "--duration", "64"],
            result=outcome(TestOutcome.SURVIVED))
        _, _, _, _, uninterrupted = self.run_runner(["--blocking", "--duration", "64"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["mutant"], [])
        self.assert_same_completion(resumed, uninterrupted)

    def test_timeout_evidence_remains_until_terminal_replacement(self):
        self.build()
        timeout = outcome(TestOutcome.KILLED, "timeout")
        self.run_runner(["--blocking", "--resume", "--duration", "62"], result=timeout)
        checkpoint, = self.home.glob(".cache/factory/mutation-resume/*/0.json")
        original = checkpoint.read_bytes()
        _, _, _, seen, interrupted = self.run_runner(
            ["--blocking", "--resume", "--duration", "64"],
            result=timeout, mutant_cost=4)
        self.assertEqual(seen["mutant"], [1.0])
        self.assertEqual(interrupted["counts"]["cut_short"], 1)
        self.assertEqual(checkpoint.read_bytes(), original)
        _, _, _, seen, retained = self.run_runner(
            ["--blocking", "--resume", "--duration", "62"],
            result=outcome(TestOutcome.SURVIVED))
        self.assertEqual(seen["mutant"], [])
        self.assertEqual(retained["counts"]["timeouts"], 1)
