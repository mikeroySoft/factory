"""A refused factory requeue must not spend the next owner's generation budget."""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from unittest import mock

from factory import config, dispatch, generation, lifecycle, manage
from tests import test_owner_state as owner_suite
from tests import test_refresh_conflict as refresh_suite


class OwnerReleaseAccountingTest(unittest.TestCase):
    query = owner_suite.OwnerStateTest.query
    run_command = owner_suite.OwnerStateTest.run_command
    hold = owner_suite.OwnerStateTest.hold

    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        owner_suite.OwnerStateTest.setUp(self)

    def seed(self) -> None:
        dispatch.configure(config.Config(self.root, "acme/widgets"))
        dispatch.EVENTS.unlink(missing_ok=True)
        self.labels = {config.LABEL_HUMAN}
        self.timeline, self.commands, self.comments = [], [], []
        self.assigned = True
        self.packet = dispatch.FACTORY / "escalations" / "7.md"
        self.packet.parent.mkdir(parents=True, exist_ok=True)
        self.packet.write_text("The previous review budget is exhausted.\n")
        dispatch.record("review-rework", ticket=7, head=owner_suite.HEAD, round=3,
                        findings="Previous required fix", deferred=False)
        lifecycle.append(dispatch.EVENTS, {
            "event": "escalate", "ticket": 7, "round": 1, "reason": "review budget exhausted",
            "code": "review_revise", "packet": str(self.packet), "at": owner_suite.CLAIM,
        })

    def owner_releases(self) -> None:
        self.labels, self.assigned = {config.LABEL_AGENT}, False
        dispatch.configure(dispatch.cfg)
        self.assertTrue(dispatch.observe_owner_requeue(7, self.query(["issue", "view"])))
        self.assertEqual(generation.current(lifecycle.read_events(dispatch.EVENTS), 7).number, 1)
        self.assertEqual(dispatch._review_rounds_used(7), 0)
        dispatch._record_rework(7, "b" * 40, "The owner's next attempt needs a fix", deferred=False)
        self.assertEqual(dispatch._generation_rows(7)[-1]["round"], 1)

    def test_refused_review_and_mutation_requeues_leave_the_owner_a_fresh_budget(self) -> None:
        for transition in (
            lambda: dispatch._record_rework(7, owner_suite.HEAD, "Required fix", deferred=True),
            lambda: dispatch.defer_mutation_proof(7, owner_suite.HEAD, "ticket review"),
        ):
            with self.subTest(transition=transition):
                self.seed()
                self.hold()
                transition()
                self.assertIn(config.LABEL_HUMAN, self.labels)
                self.assertNotIn(config.LABEL_AGENT, self.labels)
                self.assertTrue(self.assigned)
                self.owner_releases()

    def manager_requeue(self, decision: str, *, veto_at: str | None) -> None:
        self.seed()
        dispatch.cfg.manager = ["release-accounting-manager"]
        dispatch.cfg.workers["specialist"] = ["worker"]
        dispatch.VERIFIED_WORKERS.add("specialist")
        data = {
            "RETRY": "Try again.",
            "REWRITE": "A narrower issue body.",
            "AUTHORIZE": json.dumps({"justification": "Necessary edit", "guidance": "Try again"}),
            "ROUTE": json.dumps({"add": ["specialist"], "guidance": "Try again"}),
        }[decision]
        self.timeline.append({"event": "commented", "id": 1,
                              "created_at": owner_suite.CLAIM, "updated_at": owner_suite.CLAIM,
                              "body": "Escalation evidence", "user": {"login": "runner"}})
        lifecycle.append(dispatch.EVENTS, {"event": "comment", "ticket": 7, "kind": "escalation",
                                          "round": 1, "comment": 1, "at": owner_suite.CLAIM})
        record = dispatch.record

        def record_decision(event, **fields):
            record(event, **fields)
            if event == "manage" and veto_at == "apply":
                self.hold()

        def command(args, **kwargs):
            if args[0] == "release-accounting-manager":
                return subprocess.CompletedProcess(args, 0, f"DECISION: {decision}\n{data}", "")
            result = self.run_command(args, **kwargs)
            if args[:3] == ["gh", "issue", "comment"] and veto_at == "unclaim":
                self.hold()
            return result

        with mock.patch.object(dispatch, "record", side_effect=record_decision), \
                mock.patch.object(dispatch, "run", side_effect=command):
            manage.escalation_pass()
        self.assertTrue(any(row.get("decision") == decision
                            for row in dispatch._generation_rows(7) if row["event"] == "manage"))

    def test_all_manager_releases_preserve_later_owner_budgets_after_either_veto(self) -> None:
        for decision in sorted(generation.RELEASING_DECISIONS):
            for veto_at in ("apply", "unclaim"):
                with self.subTest(decision=decision, veto_at=veto_at):
                    self.manager_requeue(decision, veto_at=veto_at)
                    self.assertIn(config.LABEL_HUMAN, self.labels)
                    self.assertNotIn(config.LABEL_AGENT, self.labels)
                    self.assertTrue(self.assigned)
                    self.owner_releases()

    def test_successful_manager_releases_keep_the_existing_budget(self) -> None:
        for decision in sorted(generation.RELEASING_DECISIONS):
            with self.subTest(decision=decision):
                self.manager_requeue(decision, veto_at=None)
                self.assertEqual(self.labels & {config.LABEL_AGENT, config.LABEL_HUMAN},
                                 {config.LABEL_AGENT})
                self.assertFalse(self.assigned)
                dispatch.configure(dispatch.cfg)
                dispatch.observe_owner_requeue(7, self.query(["issue", "view"]))
                self.assertEqual(generation.current(lifecycle.read_events(dispatch.EVENTS), 7).number, 0)
                self.assertEqual(dispatch._review_rounds_used(7), 1)

    def test_release_journal_survives_a_crash_after_the_label_write(self) -> None:
        self.seed()

        def crash_after_edit(args, **kwargs):
            result = self.run_command(args, **kwargs)
            if args[:3] == ["gh", "issue", "edit"]:
                raise KeyboardInterrupt("crashed after GitHub applied the release")
            return result

        with mock.patch.object(dispatch, "run", side_effect=crash_after_edit), \
                self.assertRaises(KeyboardInterrupt):
            dispatch._record_rework(7, owner_suite.HEAD, "Required fix", deferred=True)
        self.assertEqual(self.labels, {config.LABEL_AGENT})
        self.assertFalse(self.assigned)
        dispatch.configure(dispatch.cfg)
        dispatch.observe_owner_requeue(7, self.query(["issue", "view"]))
        self.assertEqual(generation.current(lifecycle.read_events(dispatch.EVENTS), 7).number, 0)
        self.assertEqual(dispatch._review_rounds_used(7), 2)

    def test_failed_edits_leave_the_owner_a_fresh_budget(self) -> None:
        for checked in (False, True):
            with self.subTest(checked=checked):
                self.seed()

                def fail_edit(args, **kwargs):
                    if args[:3] == ["gh", "issue", "edit"]:
                        result = subprocess.CompletedProcess(args, 1, "", "GitHub refused the edit")
                        if kwargs.get("check", True):
                            result.check_returncode()
                        return result
                    return self.run_command(args, **kwargs)

                with mock.patch.object(dispatch, "run", side_effect=fail_edit):
                    if checked:
                        with self.assertRaises(subprocess.CalledProcessError):
                            dispatch._record_rework(7, owner_suite.HEAD, "Required fix", deferred=True)
                    else:
                        self.assertFalse(dispatch.unclaim(
                            7, "--remove-label", config.LABEL_HUMAN, "--add-label", config.LABEL_AGENT,
                        ))
                self.assertEqual(self.labels, {config.LABEL_HUMAN})
                self.owner_releases()

    def test_unlaunchable_edit_leaves_the_owner_a_fresh_budget(self) -> None:
        self.seed()
        with mock.patch.object(dispatch, "run", side_effect=FileNotFoundError("gh")), \
                self.assertRaises(FileNotFoundError):
            dispatch._record_rework(7, owner_suite.HEAD, "Required fix", deferred=True)
        self.assertEqual(self.labels, {config.LABEL_HUMAN})
        self.owner_releases()

    def test_legacy_release_rows_still_keep_the_existing_budget(self) -> None:
        for release in (
            {"event": "conflict-requeue"}, {"event": "gate-requeue"},
            {"event": "risk-requeue"}, {"event": "mutation-proof-wait"},
            {"event": "review-rework", "deferred": True},
            *({"event": "manage", "decision": decision} for decision in generation.RELEASING_DECISIONS),
        ):
            with self.subTest(release=release):
                self.seed()
                lifecycle.append(dispatch.EVENTS, {"ticket": 7, **release})
                self.labels, self.assigned = {config.LABEL_AGENT}, False
                dispatch.observe_owner_requeue(7, self.query(["issue", "view"]))
                self.assertEqual(generation.current(lifecycle.read_events(dispatch.EVENTS), 7).number, 0)
                self.assertGreater(dispatch._review_rounds_used(7), 0)

    def test_resource_only_and_escalating_unclaims_do_not_explain_an_owner_release(self) -> None:
        for labels in ((), ("--remove-label", config.LABEL_AGENT, "--add-label", config.LABEL_HUMAN)):
            with self.subTest(labels=labels):
                self.seed()
                self.assertTrue(dispatch.unclaim(7, *labels))
                self.owner_releases()


class _RefreshReleaseBudget:
    patched = refresh_suite.RefreshConflictTest.patched
    events = refresh_suite.RefreshConflictTest.events

    def refresh_requeue(self, kind: str, *, refused: bool) -> None:
        self.github.issue_labels = {config.LABEL_HUMAN}
        dispatch.record("review-rework", ticket=9, head=self.approved_head,
                        round=3, findings="Old review budget", deferred=False)
        dispatch.record("escalate", ticket=9, round=1, reason="Old escalation", code="review_revise")
        record = dispatch.record

        def owner_holds(kind_recorded, **fields):
            record(kind_recorded, **fields)
            if kind_recorded == kind and refused:
                self.github.issue_labels.add("factory-held")

        def disagree(_wt, n, _report, head):
            dispatch._PENDING_RISK[n] = {"head": head, "disagreement": True, "packet": "Machine disagreement"}
            return "REVISE", "Machine disagreement"

        with self.patched(), mock.patch.object(dispatch, "record", side_effect=owner_holds), \
                mock.patch.object(dispatch, "run_gate", return_value=(kind != "gate-requeue", "Gate report")), \
                mock.patch.object(dispatch, "review", side_effect=disagree):
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
            self.assertEqual(len(self.events(kind)), 1)
            if refused:
                self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
                self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
                self.assertEqual(self.github.assignees, ["factory"])
                self.github.issue_labels, self.github.assignees = {config.LABEL_AGENT}, []
            else:
                self.assertEqual(self.github.issue_labels, {config.LABEL_AGENT})
                self.assertEqual(self.github.assignees, [])
            dispatch.configure(self.cfg)
            dispatch.observe_owner_requeue(9, self.github.issue())
        current = generation.current(lifecycle.read_events(dispatch.EVENTS), 9)
        self.assertEqual(current.number, int(refused))
        if refused:
            self.assertEqual(dispatch._review_rounds_used(9), 0)
            dispatch._record_rework(9, "b" * 40, "Next owner attempt", deferred=False)
            self.assertEqual(dispatch._generation_rows(9)[-1]["round"], 1)
        else:
            self.assertGreater(dispatch._review_rounds_used(9), 0)


class ConflictReleaseAccountingTest(_RefreshReleaseBudget, unittest.TestCase):
    setUp = refresh_suite.RefreshConflictTest.setUp

    def test_refused_conflict_requeue_leaves_the_owner_a_fresh_budget(self) -> None:
        self.refresh_requeue("conflict-requeue", refused=True)

    def test_applied_conflict_requeue_keeps_the_existing_budget(self) -> None:
        self.refresh_requeue("conflict-requeue", refused=False)


class GateAndRiskReleaseAccountingTest(_RefreshReleaseBudget, unittest.TestCase):
    setUp = refresh_suite.RefreshGateFailureTest.setUp

    def test_refused_gate_requeue_leaves_the_owner_a_fresh_budget(self) -> None:
        self.refresh_requeue("gate-requeue", refused=True)

    def test_applied_gate_requeue_keeps_the_existing_budget(self) -> None:
        self.refresh_requeue("gate-requeue", refused=False)

    def test_refused_risk_requeue_leaves_the_owner_a_fresh_budget(self) -> None:
        self.refresh_requeue("risk-requeue", refused=True)

    def test_applied_risk_requeue_keeps_the_existing_budget(self) -> None:
        self.refresh_requeue("risk-requeue", refused=False)


if __name__ == "__main__":
    unittest.main()
