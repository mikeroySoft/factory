"""Dispatch recovery isolates failed reads and resumes the same owner decision."""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from factory import lifecycle
from tests import test_host_claims, test_requeue_held_pr


class DispatchClaimReadIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        fixture = test_host_claims.HostClaimRaceTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.dispatch = fixture.dispatcher("ultron")
        self.issue = fixture.github.issue

    @staticmethod
    def host_claims(number: int) -> list[dict]:
        if number == 7:
            raise OSError("claim read failed")
        return []

    def test_frontier_evaluates_next_issue_after_claim_read_failure(self) -> None:
        issues = [dict(self.issue), {**self.issue, "number": 8}]
        with mock.patch.object(self.dispatch, "list_issues", return_value=issues), \
                mock.patch.object(self.dispatch, "host_claims", side_effect=self.host_claims), \
                mock.patch.object(self.dispatch, "open_blockers", return_value=[9]):
            frontier = self.dispatch.frontier()

        self.assertEqual([(row["number"], row.get("held")) for row in frontier], [
            (7, "host claims unavailable: claim read failed"), (8, "blocked by #9"),
        ])

    def test_merge_checks_next_pr_after_claim_read_failure(self) -> None:
        prs = [{
            "number": number, "headRefName": f"agent/{ticket}", "headRefOid": "a" * 40,
            "baseRefName": self.dispatch.cfg.main, "isDraft": False,
            "labels": [{"name": self.dispatch.FACTORY_APPROVED}], "reviewDecision": "APPROVED",
        } for number, ticket in [(70, 7), (80, 8)]]
        output = io.StringIO()
        with mock.patch.object(self.dispatch, "gh_json_retry", return_value=prs), \
                mock.patch.object(self.dispatch, "host_claims", side_effect=self.host_claims), \
                mock.patch.object(self.dispatch, "pr_checks", return_value=[{"bucket": "pending"}]), \
                mock.patch("factory.learn.promote_pass"), redirect_stdout(output):
            self.dispatch.merge_pass_locked(dry_run=True)

        self.assertIn("PR #70: skipped (host claims unavailable: claim read failed)", output.getvalue())
        self.assertIn("PR #80: CI pending", output.getvalue())
        self.assertNotIn("PR #70: CI pending", output.getvalue())


class DispatchOwnerRequeueRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = test_requeue_held_pr.RequeueHeldPRTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.dispatch = self.fixture.module
        self.fixture.requeue()
        [self.issue] = self.dispatch.frontier()
        self.assertNotIn("held", self.issue)

    def events(self, event: str, **fields: object) -> list[dict]:
        return [row for row in lifecycle.read_events(self.dispatch.EVENTS)
                if row.get("event") == event and row.get("ticket") == 7
                and all(row.get(key) == value for key, value in fields.items())]

    def test_owner_requeue_reread_failure_leaves_recovery_pending(self) -> None:
        for error in (OSError, ValueError, TypeError, KeyError):
            with self.subTest(error=error.__name__), mock.patch.object(
                self.dispatch, "host_claims", side_effect=error("re-read failed"),
            ):
                self.dispatch.process_ticket(self.issue, 1, False)
                exits = self.events("lifecycle", kind="exit", stage="ticket")
                self.assertEqual((exits[-1]["outcome"], exits[-1]["reason"]),
                                 ("not_admitted", "host_claims_unavailable"))
                self.assertEqual(self.events("generation"), [])
                self.assertEqual(self.fixture.launched, [])
                self.assertIn(self.fixture.old, self.fixture.github.comments)

    def test_owner_requeue_proceeds_when_fresh_decision_has_equal_contents(self) -> None:
        # The in-memory provider returns independent snapshots; both claim reads parse the receipt anew.
        self.dispatch.process_ticket(self.issue, 1, False)

        self.assertEqual(self.fixture.launched, ["ultron"])
        self.assertNotIn(self.fixture.old, self.fixture.github.comments)

    def test_owner_requeue_refuses_changed_decision_on_reread(self) -> None:
        read = self.dispatch.host_claims

        def changed_claims(number: int) -> list[dict]:
            claims = read(number)
            elected = self.dispatch.elected_host_claim(claims)
            if elected and elected.get("owner_requeue"):
                elected["owner_requeue"]["decision"] = "replacement-decision"
            return claims

        with mock.patch.object(self.dispatch, "host_claims", side_effect=changed_claims):
            self.dispatch.process_ticket(self.issue, 1, False)

        [exit_row] = self.events("lifecycle", kind="exit", stage="ticket")
        self.assertEqual((exit_row["outcome"], exit_row["reason"]), ("not_admitted", "claim_changed"))
        self.assertEqual(self.fixture.launched, [])

    def test_owner_requeue_advances_generation_one_to_two(self) -> None:
        self.dispatch.record("generation", ticket=7, generation=1, intent="resume")
        self.dispatch.process_ticket(self.issue, 1, False)

        self.assertEqual([row["generation"] for row in self.events("generation")], [1, 2])
        self.assertEqual([row["generation"] for row in self.events("claimed", generation=2)], [2])

    def test_recovered_pr_log_uses_exactly_twelve_head_characters(self) -> None:
        head = "0123456789abcdef" * 2 + "01234567"
        output = io.StringIO()
        with mock.patch.object(self.dispatch, "worker_round", return_value=(True, "PASS", None, head)), \
                redirect_stdout(output):
            self.dispatch.process_ticket(self.issue, 1, False)

        self.assertIn("[dispatch] #7: recovered PR reviewed at 0123456789ab; approval left unchanged",
                      output.getvalue().splitlines())
