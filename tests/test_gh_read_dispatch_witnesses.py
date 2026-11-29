"""Consumer-visible witnesses for dispatch GitHub-read survivors."""
from __future__ import annotations

import copy
import fcntl
import json
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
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

    def test_recovery_rejects_greater_ticket_claim_rows(self) -> None:
        module = self.connected_dispatcher(None)
        issue = copy.deepcopy(self.github.issue)
        issue["assignees"] = [{"login": "@me"}]
        for row in (
            {"event": "decision", "ticket": 7, "stage": "claim",
             "chosen": "claimed", "execution_id": "local"},
            {"event": "ticket-read-deferred", "ticket": 8, "execution_id": "local"},
            {"event": "decision", "ticket": 8, "stage": "claim",
             "chosen": "claimed", "execution_id": "foreign"},
            {"event": "ticket-read-deferred", "ticket": 7, "execution_id": "foreign"},
        ):
            lifecycle.append(module.EVENTS, {"at": "2026-11-17T00:00:00Z", **row})

        self.assertIs(module.recoverable_single_host_assignment(7, issue), False)

    def test_recovery_rejects_malformed_foreign_and_mixed_assignees(self) -> None:
        module = self.connected_dispatcher(None)
        self.append(
            module,
            {"event": "decision", "stage": "claim", "chosen": "claimed",
             "execution_id": "claim"},
            {"event": "ticket-read-deferred", "execution_id": "claim"},
        )

        for assignees in (
            [{"login": None}],
            [{"login": "another-user"}],
            [{"login": "@me"}, {"login": "another-user"}],
        ):
            with self.subTest(assignees=assignees):
                issue = copy.deepcopy(self.github.issue)
                issue["assignees"] = assignees
                self.assertIs(module.recoverable_single_host_assignment(7, issue), False)

    def test_recovery_rejects_malformed_current_identity(self) -> None:
        module = self.connected_dispatcher(None)
        issue = copy.deepcopy(self.github.issue)
        issue["assignees"] = [{"login": "@me"}]
        self.append(
            module,
            {"event": "decision", "stage": "claim", "chosen": "claimed",
             "execution_id": "claim"},
            {"event": "ticket-read-deferred", "execution_id": "claim"},
        )

        for current in ([], {"login": None}):
            with self.subTest(current=current), \
                    mock.patch.object(module, "gh_json", return_value=current):
                self.assertIs(module.recoverable_single_host_assignment(7, issue), False)

    def test_preclaim_deferred_marker_does_not_allow_open_pr_resume(self) -> None:
        module = self.connected_dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC))
        [claim] = module.host_claims(7)
        module.record("ticket-read-deferred", ticket=7, execution_id="attempt")
        module.record(
            "claimed", ticket=7, execution_id="attempt", claim_nonce=claim["nonce"],
        )
        self.github.open_prs = [{"number": 9}]

        with mock.patch.object(module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            [issue] = module.frontier()
            self.assertNotIn("held", issue)
            module.process_ticket(issue, 1, False)

        self.assertEqual(self.launched, [])
        self.assertEqual(
            [row["code"] for row in lifecycle.read_events(module.EVENTS)
             if row.get("event") == "escalate"],
            ["dispatcher_error"],
        )

    def test_only_a_read_deferral_can_recover_a_single_host_assignment(self) -> None:
        module = self.connected_dispatcher(None)
        self.github.issue["assignees"] = [{"login": "@me"}]
        self.append(
            module,
            {"event": "decision", "stage": "claim", "chosen": "claimed", "execution_id": "claim"},
            {"event": "attempt", "execution_id": "claim"},
        )
        self.assertFalse(module.recoverable_single_host_assignment(7, self.github.issue))
        [issue] = module.frontier()
        self.assertEqual(issue["held"], "assigned")
        self.assertEqual(self.launched, [])

    def test_standalone_frontier_classifies_listing_failure_and_recovers_next_pass(self) -> None:
        module = self.connected_dispatcher(None)
        self.failure = lambda cmd: "connection refused" if cmd[1:3] == ["issue", "list"] else None
        self.assertEqual(module.frontier(), [])
        [skip] = [row for row in lifecycle.read_events(module.EVENTS)
                  if row.get("event") == "gh-read-skipped"]
        self.assertEqual(skip["code"], "gh_read_failed")
        self.failure = None
        self.assertEqual([issue["number"] for issue in module.frontier()], [7])

    def test_pending_escalation_does_not_remove_a_lexically_smaller_human_assignee(self) -> None:
        module = self.connected_dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC))
        self.github.issue["assignees"] = [{"login": "@ma"}]
        with lifecycle.scope(module.EVENTS, "ticket", ticket=7):
            module.record(
                "escalate", ticket=7, code="dispatcher_error", reason="worker crashed",
                packet=str(module.FACTORY / "escalations" / "7.md"), round=1, log=None,
            )
            module.record("ticket-read-deferred", ticket=7, code="gh_read_failed")
        before = copy.deepcopy((self.github.issue, self.github.comments))
        module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
        self.assertEqual((self.github.issue, self.github.comments), before)
        self.assertEqual(self.launched, [])
        self.assertFalse(any(row.get("event") == "escalation-recovered"
                             for row in lifecycle.read_events(module.EVENTS)))

    def test_heartbeat_resumes_after_not_only_at_its_rate_limit_reset(self) -> None:
        module = self.connected_dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC))
        [comment] = module.host_claims(7)
        heartbeat = module.HostClaim(7, comment)
        self.reset, self.remaining = 200, 0
        failed = False

        def fail_once(cmd):
            nonlocal failed
            if not failed and any(arg.endswith("/comments") for arg in cmd):
                failed = True
                return "API rate limit exceeded"
            return None

        self.failure = fail_once
        clock = [100]
        ticks = iter([100, 101, 201, None])

        def wait(_interval):
            tick = next(ticks)
            if tick is None:
                return True
            clock[0] = tick
            return False

        with mock.patch.object(heartbeat.stopped, "wait", side_effect=wait), \
                mock.patch("factory.gh_reads.time.time", side_effect=lambda: clock[0]):
            heartbeat.heartbeat()
        self.assertEqual(self.github.patch_count, 1)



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

        with mock.patch.object(module, "_run", side_effect=reject_edit), \
                self.assertRaises(subprocess.CalledProcessError):
            module._recover_escalation(7, escalation, [])

        self.assertEqual(
            [cmd for cmd in self.commands if cmd[:3] == ["gh", "issue", "comment"]],
            [],
        )
        self.assertFalse(any(
            row.get("event") == "escalation-recovered"
            for row in lifecycle.read_events(module.EVENTS)
        ))

    def test_a_different_comment_kind_cannot_suppress_escalation_publication(self) -> None:
        module = self.connected_dispatcher(None)
        escalation = self.escalation("pending-publication")
        module.record("comment", ticket=7, kind="decision", round=escalation["round"])
        module._recover_escalation(7, escalation, [])
        posted = [cmd for cmd in self.commands if cmd[:3] == ["gh", "issue", "comment"]]
        self.assertEqual(len(posted), 1)
        self.assertIn(escalation["reason"], posted[0][-1])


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

    def test_lexically_greater_label_does_not_opt_in_a_pr(self) -> None:
        candidate = self.pr(501)
        candidate["labels"] = [{"name": f"{dispatch.LABEL_REVIEW}z"}]
        self.assertGreater(candidate["labels"][0]["name"], dispatch.LABEL_REVIEW)
        self.prs = [candidate]

        dispatch.review_intake_pass(False)

        self.assertEqual(self.events("review-intake"), [])
        self.assertEqual(self.events("review-result"), [])

    def test_large_pr_number_matches_separately_parsed_history(self) -> None:
        listed_number = json.loads("1000000007")
        recorded_number = json.loads("1000000007")
        self.assertEqual(listed_number, recorded_number)
        self.assertIsNot(listed_number, recorded_number)
        candidate = self.pr(listed_number)
        candidate["labels"] = []
        self.prs = [candidate]
        dispatch.record(
            "review-result", pr=recorded_number, head="older-head",
            verdict="REQUEST_CHANGES",
        )

        dispatch.review_intake_pass(False)

        self.assertEqual(
            [(row["pr"], row["head"], row["verdict"]) for row in self.events("review-result")],
            [
                (recorded_number, "older-head", "REQUEST_CHANGES"),
                (listed_number, candidate["headRefOid"], "APPROVE"),
            ],
        )

    def test_review_readiness_history_does_not_exhaust_intake_retries(self) -> None:
        self.cfg.review_rounds = 1
        candidate = self.pr(17)
        self.prs = [candidate]
        dispatch.record("review-intake", pr=17, head=candidate["headRefOid"])
        dispatch.record(
            "review-readiness", pr=17, head=candidate["headRefOid"],
            state="review_pending",
        )

        dispatch.review_intake_pass(False)

        self.assertEqual(len(self.events("review-intake")), 1)
        self.assertEqual(
            [(row["pr"], row["verdict"]) for row in self.events("review-result")],
            [(17, "APPROVE")],
        )
        self.assertEqual(self.events("escalate"), [])

    def test_held_pr_lock_skips_without_blocking_later_intake(self) -> None:
        self.prs = [self.pr(17), self.pr(18)]
        with dispatch.ticket_lock(17).open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                dispatch.review_intake_pass(False)
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)

        self.assertEqual(
            [(row["pr"], row["verdict"]) for row in self.events("review-result")],
            [(18, "APPROVE")],
        )

    def test_large_pr_approval_history_prevents_duplicate_review(self) -> None:
        candidate = self.pr(json.loads("1000000007"))
        self.prs = [candidate]
        dispatch.record(
            "review-result", pr=json.loads("1000000007"), head="older-head", verdict="APPROVE",
        )
        dispatch.review_intake_pass(False)
        self.assertEqual([(row["head"], row["verdict"]) for row in self.events("review-result")],
                         [("older-head", "APPROVE")])
        self.assertEqual(self.events("review-intake"), [])

    def test_readiness_without_intake_recovers_a_missing_admission_receipt(self) -> None:
        candidate = self.pr(17)
        self.prs = [candidate]
        dispatch.record("review-readiness", pr=17, head=candidate["headRefOid"], state="review_pending")
        dispatch.review_intake_pass(False)
        self.assertEqual([(row["pr"], row["head"]) for row in self.events("review-intake")],
                         [(17, candidate["headRefOid"])])
        self.assertEqual([row["verdict"] for row in self.events("review-result")], ["APPROVE"])


class LandReadBoundaryWitnessTest(unittest.TestCase):
    setUp = test_gh_read_intake.GhReadIntakeTest.setUp
    _run = test_gh_read_intake.GhReadIntakeTest._run
    events = test_gh_read_intake.GhReadIntakeTest.events

    def test_failed_sync_read_stops_merge_in_that_landing_pass(self) -> None:
        failures = 1

        def fail_once(cmd, cwd, check, stdout, stderr, env, timeout):
            nonlocal failures
            if cmd[:3] == ["gh", "pr", "list"] and failures:
                failures -= 1
                return subprocess.CompletedProcess(cmd, 1, "", "API rate limit exceeded")
            return self._run(cmd, cwd, check, stdout, stderr, env, timeout)

        @dispatch.gh_reads.guarded(lambda: dispatch.EVENTS, "sync-witness")
        def sync(_dry_run):
            dispatch.gh_json(["pr", "list", "--repo", dispatch.REPO])

        merged = []

        @dispatch.gh_reads.guarded(lambda: dispatch.EVENTS, "merge-witness")
        def merge(dry_run):
            dispatch.gh_json(["pr", "list", "--repo", dispatch.REPO])
            merged.append(dry_run)

        clock = [0]
        with mock.patch.object(dispatch, "_run", side_effect=fail_once), \
                mock.patch.object(dispatch, "sync_pass", side_effect=sync), \
                mock.patch.object(dispatch, "merge_pass_locked", side_effect=merge), \
                mock.patch("factory.gh_reads.time.time", side_effect=lambda: clock[0]):
            dispatch.land_pass(False)
            clock[0] = 4102444801
            dispatch.land_pass(False)

        [skip] = self.events("gh-read-skipped")
        self.assertEqual((skip["stage"], skip["code"]), ("landing", "rate_limited"))
        self.assertEqual(merged, [False])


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

    def test_first_unapproved_listing_does_not_stop_a_later_candidate(self) -> None:
        skipped, mergeable = self._pr(34), self._pr(35)
        skipped["labels"] = []
        self._evidence(mergeable)

        self._execute(
            [skipped, mergeable],
            {mergeable["number"]: [{"name": "unit", "bucket": "pass"}]},
        )

        self.assertEqual([row["pr"] for row in self._events("merged")], [mergeable["number"]])
        self.assertEqual(self._events("escalate"), [])

    def test_final_closed_and_review_vetoed_prs_do_not_stop_a_later_candidate(self) -> None:
        closed, vetoed, mergeable = self._pr(36), self._pr(37), self._pr(38)
        for candidate in (closed, vetoed, mergeable):
            self._evidence(candidate)
        checks = {
            candidate["number"]: [{"name": "unit", "bucket": "pass"}]
            for candidate in (closed, vetoed, mergeable)
        }

        self._execute(
            [closed, vetoed, mergeable],
            checks,
            final={
                closed["number"]: {"state": "CLOSED"},
                vetoed["number"]: {"reviewDecision": "CHANGES_REQUESTED"},
            },
        )

        self.assertEqual([row["pr"] for row in self._events("merged")], [mergeable["number"]])
        self.assertEqual(self._events("escalate"), [])

    def test_dry_run_escalation_row_cannot_impersonate_approval(self) -> None:
        candidate = self._pr(39)
        self._evidence(candidate, event="escalate")

        self._execute(
            [candidate],
            {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            dry_run=True,
        )

        self.log.assert_any_call(
            f"PR #{candidate['number']}: would refuse (missing SHA-bound approval evidence)"
        )

    def test_first_human_vetoed_listing_does_not_stop_a_later_candidate(self) -> None:
        vetoed, mergeable = self._pr(40), self._pr(41)
        vetoed["reviewDecision"] = "CHANGES_REQUESTED"
        self._evidence(mergeable)

        self._execute(
            [vetoed, mergeable],
            {mergeable["number"]: [{"name": "unit", "bucket": "pass"}]},
        )

        self.assertEqual([row["pr"] for row in self._events("merged")], [mergeable["number"]])

    def test_latest_pending_checks_do_not_stop_a_later_candidate(self) -> None:
        pending, mergeable = self._pr(42), self._pr(43)
        for candidate in (pending, mergeable):
            self._evidence(candidate)
        passed = [{"name": "unit", "bucket": "pass"}]

        self._execute(
            [pending, mergeable],
            {
                pending["number"]: [passed, [*passed, {"name": "queue", "bucket": "pending"}]],
                mergeable["number"]: passed,
            },
        )

        self.assertEqual([row["pr"] for row in self._events("merged")], [mergeable["number"]])

    def test_review_required_is_not_a_human_changes_requested_veto(self) -> None:
        candidate = self._pr(44)
        self._evidence(candidate)
        self._execute(
            [candidate], {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            final={candidate["number"]: {"reviewDecision": "REVIEW_REQUIRED"}},
        )
        self.assertEqual([row["pr"] for row in self._events("merged")], [candidate["number"]])

    def test_fresh_review_required_is_not_a_changes_requested_veto(self) -> None:
        candidate = self._pr(45)
        self._evidence(candidate)
        self._execute(
            [candidate], {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            fresh={candidate["number"]: {"reviewDecision": "REVIEW_REQUIRED"}},
        )
        self.assertEqual([row["pr"] for row in self._events("merged")], [candidate["number"]])

    def test_final_lexically_smaller_head_cannot_use_old_approval(self) -> None:
        candidate = self._pr(46)
        self._evidence(candidate)
        changed_head = "0" * 40
        self.assertLess(changed_head, candidate["headRefOid"])
        self._execute(
            [candidate], {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            final={candidate["number"]: {"headRefOid": changed_head}},
        )
        self.assertEqual(self._events("merged"), [])

    def test_smaller_ticket_approval_cannot_authorize_another_ticket(self) -> None:
        candidate = self._pr(47)
        self._evidence(candidate, ticket=self._ticket(candidate) - 1)
        with mock.patch.object(dispatch, "_head_evidence_matches", return_value=True):
            self._execute(
                [candidate], {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            )
        self.assertEqual(self._events("merged"), [])
        self.assertEqual([row["code"] for row in self._events("escalate")], ["approval_missing"])

    def test_incomplete_file_metadata_cannot_enter_approval_evidence_paths(self) -> None:
        candidate = self._pr(48)
        candidate["files"] = [{"path": None}, {"path": 7}, {}, {"path": "factory/dispatch.py"}]
        self._evidence(candidate)
        with mock.patch.object(dispatch, "_head_evidence_matches", return_value=True) as evidence:
            self._execute(
                [candidate], {candidate["number"]: [{"name": "unit", "bucket": "pass"}]},
            )
        self.assertEqual(evidence.call_args.kwargs["changed_paths"], ["factory/dispatch.py"])
        self.assertEqual([row["pr"] for row in self._events("merged")], [candidate["number"]])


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
