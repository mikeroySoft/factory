"""Review-bounce budget cuts retain PR evidence without inventing gate failures."""
from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import chdir
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, stats
from tests import test_dispatch_lifecycle as fixtures


class BounceBudgetTest(unittest.TestCase):
    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config
    commit_config = fixtures.LocalCLI.commit_config

    def exercise_bounce(self, killed):
        self.write_config(extra=(
            '\n[[gate.check]]\nname = "pr-proof"\nwhen = "pr"\nrun = '
            + json.dumps([sys.executable, '-c', 'print("bounce-proof-evidence"); raise SystemExit(1)'])
            + '\n'
        ))
        self.commit_config()
        clock = [0]
        workers = []
        gates = []
        original_worker = dispatch.run_worker
        original_gate = dispatch.run_gate

        def worker(*args, **kwargs):
            workers.append(args)
            if len(workers) == 1:
                return original_worker(*args, **kwargs)
            if killed:
                clock[0] = 120
                return 143, 'budget_min'
            return 0, None

        def gate(wt, ticket, **kwargs):
            gates.append(ticket)
            if len(workers) > 1:
                return False, '- code: FAIL\nactual bounce gate failure'
            return original_gate(wt, ticket, **kwargs)

        with chdir(self.repo), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(dispatch.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(dispatch, 'run_worker', side_effect=worker), \
                mock.patch.object(dispatch, 'run_gate', side_effect=gate), \
                mock.patch.object(dispatch.risk, 'classify', return_value=('Medium', ['medium:fixture'])):
            dispatch.configure(config.load(self.repo))
            dispatch.process_ticket(dispatch.gh_json(['issue', 'view', '7']), 1, False, forced=True)
        events = lifecycle.read_events(self.events)
        escalation, = [row for row in events if row.get('event') == 'escalate']
        return events, escalation, gates

    def test_failed_pr_proof_then_budget_cut_is_budget(self):
        events, escalation, gates = self.exercise_bounce(True)
        self.assertEqual(escalation['code'], 'budget')
        self.assertIn('worker killed by budget_min before gate after review bounce 1', escalation['reason'])
        self.assertIn('last attempt-gate result: PASS', escalation['reason'])
        self.assertIn('last PR-tier result: FAIL', escalation['reason'])
        self.assertIn('bounce-proof-evidence', Path(escalation['packet']).read_text())
        self.assertEqual(gates, [7, '7-pr'])
        attempts = [row for row in events if row.get('event') == 'attempt']
        self.assertIsNone(attempts[-1]['gate'])
        self.assertEqual(attempts[-1]['timeout'], 'budget_min')
        now = datetime.now(UTC)
        self.assertEqual(stats.weekly_metrics(events, now, now, None)['escalations_by_code'], {'budget': 1})

    def test_real_bounce_gate_failure_is_gate_failed(self):
        _, escalation, gates = self.exercise_bounce(False)
        self.assertEqual(escalation['code'], 'gate_failed')
        self.assertEqual(gates, [7, '7-pr', 7])

    def test_reviewer_routed_pr_failure_reports_actual_result(self):
        original = dispatch.pr_gate_and_review

        def reviewer_routed(*args, **kwargs):
            verdict, findings, _ = original(*args, **kwargs)
            # High-risk mutation-only failures reach review with pr_failed=False.
            return verdict, findings, False

        with mock.patch.object(dispatch, 'pr_gate_and_review', side_effect=reviewer_routed):
            _, escalation, _ = self.exercise_bounce(True)
        self.assertEqual(escalation['code'], 'budget')
        self.assertIn('last PR-tier result: FAIL', escalation['reason'])
        self.assertIn('bounce-proof-evidence', Path(escalation['packet']).read_text())

    def test_absent_pr_run_is_not_reported_as_pass(self):
        def no_pr_run(*args, **kwargs):
            return 'REVISE', 'Reviewer requests changes without PR-tier checks', False

        with mock.patch.object(dispatch, 'pr_gate_and_review', side_effect=no_pr_run):
            _, escalation, gates = self.exercise_bounce(True)
        self.assertEqual(escalation['code'], 'budget')
        self.assertIn('last PR-tier result: not run', escalation['reason'])
        self.assertEqual(gates, [7])


    def test_effective_pr_failure_without_cached_candidate(self):
        original = dispatch.pr_gate_and_review

        def fixup_candidate(*args, **kwargs):
            result = original(*args, **kwargs)
            args[4].clear()
            return result

        with mock.patch.object(dispatch, 'pr_gate_and_review', side_effect=fixup_candidate):
            _, escalation, _ = self.exercise_bounce(True)
        self.assertEqual(escalation['code'], 'budget')
        self.assertIn('last PR-tier result: FAIL', escalation['reason'])
        self.assertIn('bounce-proof-evidence', Path(escalation['packet']).read_text())

    def test_passing_pr_fixup_then_failed_attempt_then_budget(self):
        original_load = config.load
        original_gate = dispatch.run_gate

        def load(*args, **kwargs):
            cfg = original_load(*args, **kwargs)
            cfg.fixups = [["fixture-fixup"]]
            return cfg

        def repair(wt, ticket, report, head, **kwargs):
            (wt / "fixed.txt").write_text("mechanical repair\n")
            dispatch.run(["git", "add", "fixed.txt"], cwd=wt)
            dispatch.run(["git", "commit", "-m", "repair"], cwd=wt)
            candidate = dispatch.run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
            return True, "- pr-proof: PASS\nrepaired-pr-evidence", candidate

        def gate(wt, ticket, **kwargs):
            if ticket == 7 and (wt / "fixed.txt").exists():
                return False, "- code: FAIL\ncandidate attempt failed"
            return original_gate(wt, ticket, **kwargs)

        with mock.patch.object(config, "load", side_effect=load), \
                mock.patch.object(dispatch, "retry_gate_fixups", side_effect=repair), \
                mock.patch.object(dispatch, "run_gate", side_effect=gate):
            _, escalation, gates = self.exercise_bounce(True)
        self.assertEqual(escalation["code"], "budget")
        self.assertIn("last PR-tier result: PASS", escalation["reason"])
        self.assertIn("after review bounce 1", escalation["reason"])
        self.assertIn("repaired-pr-evidence", Path(escalation["packet"]).read_text())
        self.assertEqual(gates, [7, "7-pr", 7])

    def test_fixup_failed_gate_supersedes_previous_attempt_pass(self):
        original = dispatch.escalate

        def escalate(*args, **kwargs):
            self.assertIn("last attempt-gate result: FAIL", args[1])
            return original(*args, **kwargs)

        with mock.patch.object(dispatch, "escalate", side_effect=escalate):
            self.test_passing_pr_fixup_then_failed_attempt_then_budget()

    def test_fixup_candidate_cannot_reuse_medium_gate_for_high(self):
        original = dispatch.pr_gate_and_review
        original_gate = dispatch.run_gate
        blocking_runs = []

        def gate(wt, ticket, **kwargs):
            if kwargs.get("blocking_mutation"):
                blocking_runs.append(ticket)
                return False, "- mutation: FAIL\nhigh-tier blocking failure"
            return original_gate(wt, ticket, **kwargs)

        def check_candidate(wt, ticket, report, head, runs, **kwargs):
            result = original(wt, ticket, report, head, runs, **kwargs)
            candidate = dispatch.run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
            with mock.patch.object(dispatch, "risk_for_head", return_value=("High", ["high:fixture"])), \
                    mock.patch.object(dispatch, "run_gate", side_effect=gate):
                verdict, findings, failed = original(wt, ticket, report, candidate, dict(runs), fixups=False)
            self.assertEqual(verdict, "REVISE")
            self.assertTrue(failed)
            self.assertIn("high-tier blocking failure", findings)
            return result

        with mock.patch.object(dispatch, "pr_gate_and_review", side_effect=check_candidate), \
                mock.patch.object(dispatch, "run_gate", side_effect=gate):
            self.test_passing_pr_fixup_then_failed_attempt_then_budget()
        self.assertEqual(blocking_runs, ["7-pr"])

    def test_real_stale_high_proof_then_bounce_budget(self):
        original_gate = dispatch.run_gate
        stale_report = (
            "Mutation proof: mutation PASS\n"
            "- mutation: PASS\nstale-proof-evidence"
        )

        def gate(wt, ticket, **kwargs):
            if kwargs.get("tier") == "pr":
                self.assertTrue(kwargs["blocking_mutation"])
                self.assertTrue(kwargs["mutation_proof"])
                head = dispatch.run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
                base = dispatch._resolved_commit(wt, "origin/main")
                self.assertEqual(dispatch._mutation_proof(stale_report, head, base), ("STALE", None))
                return True, stale_report
            return original_gate(wt, ticket, **kwargs)

        with mock.patch.object(dispatch, "risk_for_head", return_value=("High", ["high:fixture"])), \
                mock.patch.object(dispatch, "_mutation_proof_opted", return_value=True), \
                mock.patch.object(dispatch, "run_gate", side_effect=gate):
            events, escalation, gates = self.exercise_bounce(True)
        self.assertEqual(escalation["code"], "budget")
        self.assertIn("after review bounce 1", escalation["reason"])
        self.assertIn("last PR-tier result: FAIL", escalation["reason"])
        self.assertIn("stale-proof-evidence", Path(escalation["packet"]).read_text())
        self.assertEqual(gates, [7, "7-pr"])
        attempts = [row for row in events if row.get("event") == "attempt"]
        self.assertIsNone(attempts[-1]["gate"])
        self.assertEqual(attempts[-1]["timeout"], "budget_min")

    def test_fixup_attempt_head_change_preserves_pr_result(self):
        original_review = dispatch.pr_gate_and_review
        moved = []

        def review(*args, **kwargs):
            original_gate = dispatch.run_gate

            def gate(wt, ticket, **gate_kwargs):
                if ticket == 7 and (wt / "fixed.txt").exists():
                    before = dispatch.run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
                    dispatch.run(["git", "commit", "--allow-empty", "-m", "attempt moved head"], cwd=wt)
                    after = dispatch.run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
                    self.assertNotEqual(before, after)
                    moved.append(after)
                return original_gate(wt, ticket, **gate_kwargs)

            with mock.patch.object(dispatch, "run_gate", side_effect=gate):
                return original_review(*args, **kwargs)

        with mock.patch.object(dispatch, "pr_gate_and_review", side_effect=review):
            self.test_passing_pr_fixup_then_failed_attempt_then_budget()
        self.assertEqual(len(moved), 1)
