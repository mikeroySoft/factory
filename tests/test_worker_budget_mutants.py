"""Consumer boundaries for worker-budget exhaustion and gate failures."""
from __future__ import annotations

import json
import os
import unittest
from contextlib import chdir
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_worker_budget as fixtures


class WorkerBudgetMutantsTest(unittest.TestCase):
    setUp = fixtures.WorkerBudgetTest.setUp
    git = fixtures.WorkerBudgetTest.git
    write_config = fixtures.WorkerBudgetTest.write_config
    commit_config = fixtures.WorkerBudgetTest.commit_config
    run_timed_ticket = fixtures.WorkerBudgetTest.run_timed_ticket

    def test_failed_attempt_at_exact_budget_escalates_instead_of_retrying(self):
        events, deadlines = self.run_timed_ticket(
            (90,), gate_minutes=0, pr_minutes=0, review_minutes=0,
            budget_min=90, attempt_failures=1, bounce=False,
        )

        self.assertEqual(deadlines, [90])
        self.assertEqual([row["gate"] for row in events if row.get("event") == "attempt"], ["FAIL"])
        escalation, = [row for row in events if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "budget")
        self.assertIn("budget_exceeded", escalation["reason"])

    def test_failed_attempt_with_half_second_remaining_retries(self):
        events, deadlines = self.run_timed_ticket(
            (90 - 0.5 / 60, 0), gate_minutes=0, pr_minutes=0, review_minutes=0,
            budget_min=90, attempt_failures=1, bounce=False,
        )

        self.assertEqual([row["gate"] for row in events if row.get("event") == "attempt"],
                         ["FAIL", "PASS"])
        self.assertAlmostEqual(deadlines[1] * 60, 0.5)
        self.assertFalse([row for row in events if row.get("event") == "escalate"])
        self.assertTrue(any(row.get("event") == "approved" for row in events))

    def test_three_attempt_gates_do_not_reduce_worker_deadlines(self):
        load = config.load

        def three_attempts(*args, **kwargs):
            loaded = load(*args, **kwargs)
            loaded.max_attempts = 3
            return loaded

        with mock.patch.object(config, "load", side_effect=three_attempts):
            events, deadlines = self.run_timed_ticket(
                (20, 20, 20), gate_minutes=120, pr_minutes=0, review_minutes=0,
                budget_min=90, attempt_failures=2, bounce=False,
            )

        self.assertEqual(deadlines, [90, 70, 50])
        self.assertEqual([row["gate"] for row in events if row.get("event") == "attempt"],
                         ["FAIL", "FAIL", "PASS"])
        self.assertFalse([row for row in events if row.get("event") == "escalate"])
        self.assertTrue(any(row.get("event") == "approved" for row in events))

    def run_with_bounce_gate_failure(self, worker_minutes):
        run_gate = dispatch.run_gate
        attempt_gates = 0

        def fail_second_attempt_gate(*args, **kwargs):
            nonlocal attempt_gates
            result = run_gate(*args, **kwargs)
            if kwargs.get("tier") != "pr":
                attempt_gates += 1
                if attempt_gates == 2:
                    return False, "- code: FAIL\n"
            return result

        with mock.patch.object(dispatch, "run_gate", side_effect=fail_second_attempt_gate):
            return self.run_timed_ticket(
                worker_minutes, gate_minutes=0, pr_minutes=0, review_minutes=0,
                budget_min=90, bounce=True,
            )

    def test_first_review_bounce_uses_attempt_after_configured_worker_attempts(self):
        load = config.load

        def three_attempts(*args, **kwargs):
            loaded = load(*args, **kwargs)
            loaded.max_attempts = 3
            return loaded

        with mock.patch.object(config, "load", side_effect=three_attempts):
            events, deadlines = self.run_timed_ticket(
                (30, 30), gate_minutes=0, pr_minutes=0, review_minutes=0,
                budget_min=90, bounce=True,
            )

        self.assertEqual(deadlines, [90, 60])
        self.assertEqual([row["attempt"] for row in events if row.get("event") == "attempt"],
                         [1, 4])

    def test_review_bounce_gate_failure_with_budget_remaining_is_gate_failed(self):
        events, deadlines = self.run_with_bounce_gate_failure((30, 30))

        self.assertEqual(deadlines, [90, 60])
        self.assertEqual([row["gate"] for row in events if row.get("event") == "attempt"],
                         ["PASS", "FAIL"])
        escalation, = [row for row in events if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "gate_failed")
        self.assertIn("gate failed after review bounce", escalation["reason"])

    def test_review_bounce_gate_failure_at_exhaustion_is_budget(self):
        events, deadlines = self.run_with_bounce_gate_failure((30, 60))

        self.assertEqual(deadlines, [90, 60])
        self.assertEqual([row["gate"] for row in events if row.get("event") == "attempt"],
                         ["PASS", "FAIL"])
        escalation, = [row for row in events if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "budget")
        self.assertIn("budget_exceeded", escalation["reason"])

    def test_review_bounce_gate_failure_with_half_second_remaining_is_gate_failed(self):
        events, deadlines = self.run_with_bounce_gate_failure((30, 60 - 0.5 / 60))

        self.assertEqual(deadlines, [90, 60])
        escalation, = [row for row in events if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "gate_failed")

    def escalation_messages(self, timeout, reason):
        log = Path("worker.log")
        rows = [
            {"event": "attempt", "ticket": 7, "gate": "PASS"},
            {
                "event": "attempt", "ticket": 7, "gate": None, "worker_exit": 143,
                "timeout": timeout, "reason": reason, "log": str(log),
            },
        ]
        comments = []
        run = dispatch.run

        def capture(command, **kwargs):
            if command[:3] == ["gh", "issue", "comment"]:
                comments.append(command[command.index("--body") + 1])
            return run(command, **kwargs)

        with chdir(self.repo), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(dispatch, "run", side_effect=capture):
            dispatch.configure(config.load(self.repo))
            self.events.parent.mkdir(exist_ok=True)
            self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))
            dispatch.escalate(7, "gate failed after worker", log, code="gate_failed")

        escalation, = [
            row for row in lifecycle.read_events(self.events) if row.get("event") == "escalate"
        ]
        return escalation, Path(escalation["packet"]).read_text(), comments[-1]

    def test_reason_only_budget_cut_reports_budget_exceeded_not_none(self):
        escalation, packet, comment = self.escalation_messages(None, "budget_exceeded")

        self.assertEqual(escalation["code"], "budget")
        for message in (escalation["reason"], packet, comment):
            self.assertIn("budget_exceeded", message)
            self.assertNotIn("None", message)

    def test_dynamic_budget_min_timeout_reclassifies_current_cut(self):
        timeout = bytearray(b"budget_min").decode()
        escalation, packet, comment = self.escalation_messages(timeout, "worker stopped")

        self.assertEqual(escalation["code"], "budget")
        for message in (escalation["reason"], packet, comment):
            self.assertIn("budget_min", message)
            self.assertIn("budget_exceeded", message)


if __name__ == "__main__":
    unittest.main()
