"""Worker budgets exclude dispatcher-owned checks, including between review bounces."""
from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import chdir
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_dispatch_lifecycle as fixtures


class WorkerBudgetTest(unittest.TestCase):
    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config
    commit_config = fixtures.LocalCLI.commit_config

    def run_timed_ticket(self, worker_minutes=(30, 30), *, gate_minutes=15, pr_minutes=60,
                         review_minutes=45, budget_min=90):
        self.write_config(extra='\n[[gate.check]]\nname = "mutation-fixture"\nwhen = "pr"\nrun = '
                          + json.dumps([sys.executable, "-c", "print('PR proof')"]) + "\n")
        self.commit_config()
        clock = [0.0]
        workers = iter(worker_minutes)
        deadlines = []
        original_worker = dispatch.run_worker
        original_gate = dispatch.run_gate
        original_review = dispatch.review

        def worker(*args, **kwargs):
            deadlines.append((args[4] - clock[0]) / 60)
            result = original_worker(*args, **kwargs)
            clock[0] += next(workers) * 60
            return result

        def gate(*args, **kwargs):
            result = original_gate(*args, **kwargs)
            clock[0] += (pr_minutes if kwargs.get("tier") == "pr" else gate_minutes) * 60
            return result

        def review(*args, **kwargs):
            result = original_review(*args, **kwargs)
            clock[0] += review_minutes * 60
            return result

        with chdir(self.repo), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(dispatch, "run_worker", side_effect=worker), \
                mock.patch.object(dispatch, "run_gate", side_effect=gate), \
                mock.patch.object(dispatch, "review", side_effect=review), \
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


if __name__ == "__main__":
    unittest.main()
