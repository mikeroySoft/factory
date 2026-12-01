"""Worker budgets exclude dispatcher-owned checks, including between review bounces."""
from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import chdir
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_dispatch_lifecycle as fixtures


class WorkerBudgetTest(unittest.TestCase):
    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config
    commit_config = fixtures.LocalCLI.commit_config

    def run_timed_ticket(self, worker_minutes=(30, 30), *, gate_minutes=15, pr_minutes=60,
                         review_minutes=45, budget_min=90, attempt_failures=0, bounce=True,
                         bookkeeping_minutes=0):
        self.state.write_text(json.dumps({"reviews": 0 if bounce else 1}))
        self.write_config(extra='\n[[gate.check]]\nname = "mutation-fixture"\nwhen = "pr"\nrun = '
                          + json.dumps([sys.executable, "-c", "print('PR proof')"]) + "\n")
        self.commit_config()
        clock = [0.0]
        workers = iter(worker_minutes)
        deadlines = []
        attempt_gates = []
        self.comments = []
        original_run = dispatch.run
        original_prompt = dispatch.build_prompt
        original_leftovers = dispatch.commit_leftovers
        original_worker = dispatch.run_worker
        original_gate = dispatch.run_gate
        original_review = dispatch.review

        def worker(*args, **kwargs):
            deadlines.append((args[4] - clock[0]) / 60)
            result = original_worker(*args, **kwargs)
            clock[0] += next(workers) * 60
            if clock[0] > args[4]:
                return 143, "budget_min"
            return result

        def gate(*args, **kwargs):
            result = original_gate(*args, **kwargs)
            clock[0] += (pr_minutes if kwargs.get("tier") == "pr" else gate_minutes) * 60
            if kwargs.get("tier") != "pr":
                attempt_gates.append(args)
                if len(attempt_gates) <= attempt_failures:
                    return False, "- code: FAIL\n"
            return result

        def review(*args, **kwargs):
            result = original_review(*args, **kwargs)
            clock[0] += review_minutes * 60
            return result

        def run(cmd, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                self.comments.append(cmd[cmd.index("--body") + 1])
            return original_run(cmd, **kwargs)

        def prompt(*args, **kwargs):
            clock[0] += bookkeeping_minutes * 60
            return original_prompt(*args, **kwargs)

        def leftovers(*args, **kwargs):
            clock[0] += bookkeeping_minutes * 60
            return original_leftovers(*args, **kwargs)

        with chdir(self.repo), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(dispatch, "run_worker", side_effect=worker), \
                mock.patch.object(dispatch, "run_gate", side_effect=gate), \
                mock.patch.object(dispatch, "review", side_effect=review), \
                mock.patch.object(dispatch, "run", side_effect=run), \
                mock.patch.object(dispatch, "build_prompt", side_effect=prompt), \
                mock.patch.object(dispatch, "commit_leftovers", side_effect=leftovers), \
                mock.patch.object(dispatch.risk, "classify", return_value=("Medium", ["medium:fixture"])):
            dispatch.configure(config.load(self.repo))
            issue = dispatch.gh_json(["issue", "view", "7"])
            dispatch.process_ticket(issue, budget_min, False, forced=True)
        return lifecycle.read_events(self.events), deadlines

    def test_sixty_worker_minutes_plus_150_check_minutes_fits_ninety_minute_budget(self):
        events, deadlines = self.run_timed_ticket()
        self.assertFalse([row for row in events if row.get("event") == "escalate"])
        self.assertTrue(any(row.get("event") == "approved" for row in events))
        self.assertEqual(deadlines, [90, 60])
        attempts = [row for row in events if row.get("event") == "attempt"]
        self.assertEqual([row["worker_seconds"] / 60 for row in attempts], [30, 30])
        self.assertEqual([row["factory_check_seconds"] / 60 for row in attempts], [15, 15])
        checks = [row for row in events if row.get("event") == "factory-check"]
        self.assertEqual([row["factory_check_seconds"] / 60 for row in checks], [105, 105])

    def test_worker_alone_over_budget_escalates_with_worker_budget_reason(self):
        events, deadlines = self.run_timed_ticket((91,), bounce=False)
        self.assertEqual(deadlines, [90])
        attempt, = [row for row in events if row.get("event") == "attempt"]
        self.assertEqual((attempt["worker_exit"], attempt["timeout"], attempt["reason"]),
                         (143, "budget_min", "budget_exceeded"))
        self.assertIsNone(attempt["gate"])
        self.assertEqual(attempt["worker_seconds"] / 60, 91)
        self.assertEqual(attempt["factory_check_seconds"], 0)
        escalation, = [row for row in events if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "budget")
        for message in (escalation["reason"], Path(escalation["packet"]).read_text(),
                        self.comments[-1]):
            self.assertIn("worker runtime", message)
            self.assertIn("budget_min", message)
            self.assertIn("budget_exceeded", message)

    def test_review_bounce_shares_remaining_worker_budget(self):
        events, deadlines = self.run_timed_ticket((30, 61))
        self.assertEqual(deadlines, [90, 60])
        attempts = [row for row in events if row.get("event") == "attempt"]
        self.assertEqual([row["gate"] for row in attempts], ["PASS", None])
        self.assertEqual([row["worker_seconds"] / 60 for row in attempts], [30, 61])
        self.assertEqual(attempts[-1]["reason"], "budget_exceeded")
        escalation, = [row for row in events if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "budget")
        self.assertIn("worker runtime", escalation["reason"])

    def test_failed_attempt_gate_does_not_charge_retry_budget(self):
        events, deadlines = self.run_timed_ticket(
            gate_minutes=75, pr_minutes=0, review_minutes=0, attempt_failures=1, bounce=False,
        )
        self.assertEqual(deadlines, [90, 60])
        self.assertFalse([row for row in events if row.get("event") == "escalate"])
        self.assertTrue(any(row.get("event") == "approved" for row in events))
        attempts = [row for row in events if row.get("event") == "attempt"]
        self.assertEqual([row["gate"] for row in attempts], ["FAIL", "PASS"])
        self.assertEqual([row["factory_check_seconds"] / 60 for row in attempts], [75, 75])

    def test_dispatch_bookkeeping_does_not_charge_worker_budget(self):
        events, deadlines = self.run_timed_ticket(bookkeeping_minutes=120)
        self.assertEqual(deadlines, [90, 60])
        self.assertFalse([row for row in events if row.get("event") == "escalate"])
        self.assertTrue(any(row.get("event") == "approved" for row in events))


if __name__ == "__main__":
    unittest.main()
