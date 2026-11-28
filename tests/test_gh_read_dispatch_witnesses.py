"""Consumer-visible witnesses for dispatch GitHub-read survivors."""
from __future__ import annotations

import copy
import subprocess
import unittest
from unittest import mock

from factory import dispatch, lifecycle, schedule
from tests import test_gh_read_intake, test_gh_read_merge, test_gh_read_recovery


class AssignmentWitnessTest(unittest.TestCase):
    setUp = test_gh_read_recovery.DispatchRecoveryTest.setUp
    dispatcher = test_gh_read_recovery.DispatchRecoveryTest.dispatcher
    launch = test_gh_read_recovery.DispatchRecoveryTest.launch
    connected_dispatcher = test_gh_read_recovery.DispatchRecoveryTest.connected_dispatcher
    append = staticmethod(test_gh_read_recovery.DispatchRecoveryTest.append)

    def test_recovery_uses_only_decisions_as_claim_authority(self) -> None:
        module = self.connected_dispatcher(None)
        issue = copy.deepcopy(self.github.issue)
        issue["assignees"] = [{"login": "@me"}]
        self.append(
            module,
            {"event": "decision", "stage": "claim", "chosen": "claimed", "execution_id": "claim"},
            {"event": "escalate", "stage": "claim", "chosen": "claimed", "execution_id": "other"},
            {"event": "ticket-read-deferred", "execution_id": "claim"},
        )

        self.assertIs(module.recoverable_single_host_assignment(7, issue), True)

    def test_recovery_rejects_a_different_claim_execution(self) -> None:
        module = self.connected_dispatcher(None)
        issue = copy.deepcopy(self.github.issue)
        issue["assignees"] = [{"login": "@me"}]
        self.append(
            module,
            {"event": "decision", "stage": "claim", "chosen": "claimed", "execution_id": "claim"},
            {"event": "ticket-read-deferred", "execution_id": "other"},
        )

        self.assertIs(module.recoverable_single_host_assignment(7, issue), False)


class EscalationRecoveryWitnessTest(unittest.TestCase):
    setUp = test_gh_read_recovery.DispatchRecoveryTest.setUp
    dispatcher = test_gh_read_recovery.DispatchRecoveryTest.dispatcher
    launch = test_gh_read_recovery.DispatchRecoveryTest.launch
    connected_dispatcher = test_gh_read_recovery.DispatchRecoveryTest.connected_dispatcher
    escalation = staticmethod(test_gh_read_recovery.DispatchRecoveryTest.escalation)

    def test_failed_checked_issue_edit_does_not_publish_or_mark_recovered(self) -> None:
        module = self.connected_dispatcher(None)
        escalation = self.escalation("failed-edit")

        def reject_edit(cmd, cwd, check, stdout, stderr, env, timeout):
            self.commands.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "edit"]:
                if check:
                    raise subprocess.CalledProcessError(1, cmd, "", "edit rejected")
                return subprocess.CompletedProcess(cmd, 1, "", "edit rejected")
            raise AssertionError(cmd)

        with mock.patch.object(module, "_run", side_effect=reject_edit):
            with self.assertRaises(subprocess.CalledProcessError):
                module._recover_escalation(7, escalation, [])

        self.assertEqual(
            [cmd for cmd in self.commands if cmd[:3] == ["gh", "issue", "comment"]],
            [],
        )
        self.assertFalse(any(
            row.get("event") == "escalation-recovered"
            for row in lifecycle.read_events(module.EVENTS)
        ))


class ReviewIntakeWitnessTest(unittest.TestCase):
    setUp = test_gh_read_intake.GhReadIntakeTest.setUp
    pr = staticmethod(test_gh_read_intake.GhReadIntakeTest.pr)
    _run = test_gh_read_intake.GhReadIntakeTest._run
    events = test_gh_read_intake.GhReadIntakeTest.events

    def test_same_head_prior_result_does_not_stop_the_next_pr(self) -> None:
        self.prs = [self.pr(17), self.pr(18)]
        dispatch.record("review-result", pr=17, head="head-17", verdict="REQUEST_CHANGES")

        dispatch.review_intake_pass(False)

        self.assertEqual(
            [(row["pr"], row["verdict"]) for row in self.events("review-result")],
            [(17, "REQUEST_CHANGES"), (18, "APPROVE")],
        )


class MergeWitnessTest(unittest.TestCase):
    setUp = test_gh_read_merge.MergePassTest.setUp
    _escalate = test_gh_read_merge.MergePassTest._escalate
    _head = staticmethod(test_gh_read_merge.MergePassTest._head)
    _pr = test_gh_read_merge.MergePassTest._pr
    _ticket = staticmethod(test_gh_read_merge.MergePassTest._ticket)
    _evidence = test_gh_read_merge.MergePassTest._evidence
    _events = test_gh_read_merge.MergePassTest._events
    _execute = test_gh_read_merge.MergePassTest._execute

    def test_pending_log_preserves_two_pass_and_two_pending_checks(self) -> None:
        candidate = self._pr(30)
        checks = [
            {"name": "unit-a", "bucket": "pass"},
            {"name": "unit-b", "bucket": "pass"},
            {"name": "queue-a", "bucket": "pending"},
            {"name": "queue-b", "bucket": "pending"},
        ]

        self._execute([candidate], {candidate["number"]: checks})

        self.log.assert_any_call(
            f"PR #{candidate['number']}: CI pending {{'pass': 2, 'pending': 2}}; waiting"
        )
        self.assertEqual(self._events("merged"), [])

    def test_non_infra_check_does_not_trigger_runner_outage_handling(self) -> None:
        candidate = self._pr(31)
        self._evidence(candidate)
        checks = [
            {"name": "cancelled", "bucket": "cancel"},
            {"name": "unit", "bucket": "pass"},
        ]

        with mock.patch.object(dispatch, "runner_unavailable", return_value=True) as unavailable:
            self._execute([candidate], {candidate["number"]: checks})

        unavailable.assert_not_called()
        self.assertEqual([row["pr"] for row in self._events("merged")], [candidate["number"]])

    def test_lexically_greater_changed_branch_refuses_merge(self) -> None:
        candidate = self._pr(32)
        self._evidence(candidate)

        self._execute(
            [candidate],
            {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            fresh={candidate["number"]: {"headRefName": candidate["headRefName"] + "z"}},
            final={candidate["number"]: {"headRefName": candidate["headRefName"]}},
        )

        self.assertEqual(self._events("merged"), [])

    def test_older_approved_head_does_not_authorize_current_head(self) -> None:
        candidate = self._pr(33)
        ticket, head = self._ticket(candidate), candidate["headRefOid"]
        dispatch.record("attempt", ticket=ticket, head=head, actual_head=head, gate="PASS")
        dispatch.record(
            "review", ticket=ticket, head=head, actual_head=head,
            accepted=True, verdict="APPROVE", role="primary", model="review/model",
        )
        dispatch.record(
            "approved", ticket=ticket, pr=candidate["number"], head="0" * 40,
            gate_head=head, review_head=head,
        )

        self._execute(
            [candidate],
            {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
        )

        self.assertEqual(self._events("merged"), [])
        self.assertEqual([row["code"] for row in self._events("escalate")], ["approval_missing"])


class TicketCapacityWitnessTest(unittest.TestCase):
    setUp = test_gh_read_merge.MergePassTest.setUp
    _escalate = test_gh_read_merge.MergePassTest._escalate

    def test_ticket_pass_never_records_a_zero_capacity_pick_round(self) -> None:
        issues = [
            {"number": number, "title": str(number), "body": "", "createdAt": f"2026-01-0{number}T00:00:00Z"}
            for number in (1, 2, 3)
        ]

        def plan(rows, capacity, **_kwargs):
            selected = rows[:1] if capacity else []
            explained = [
                {"ticket": row["number"], "decision": "selected" if row in selected else "deferred",
                 "reason": "capacity witness"}
                for row in rows
            ]
            return {"selected": selected, "explained": explained, "decisions": []}

        def process(issue, _budget, _dry_run):
            issue["_factory_admitted"].set()

        with mock.patch.object(dispatch, "MAX_ACTIVE", 2), \
                mock.patch.object(dispatch, "active_tickets", return_value=[]), \
                mock.patch.object(dispatch, "frontier", return_value=issues), \
                mock.patch.object(dispatch, "fairness_session", return_value={}), \
                mock.patch.object(dispatch, "process_ticket", side_effect=process), \
                mock.patch.object(schedule, "explicit_streak", return_value=0), \
                mock.patch.object(schedule, "active_experiments", return_value=0), \
                mock.patch.object(schedule, "advance", return_value=(0, 0)), \
                mock.patch.object(schedule, "plan", side_effect=plan):
            dispatch.ticket_pass(1, False)

        capacities = [
            row["capacity"] for row in lifecycle.read_events(dispatch.EVENTS)
            if row.get("event") == "scheduling"
        ]
        self.assertEqual(capacities, [2, 1])


if __name__ == "__main__":
    unittest.main()
