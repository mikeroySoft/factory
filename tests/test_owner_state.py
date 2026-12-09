"""Owner decisions win over stale dispatcher work; recovery clears only its own human gate."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, handoff, lifecycle, manage

CLAIM = "2026-10-30T16:00:00Z"
APPROVAL = "2026-10-30T17:00:00Z"
LATER = "2026-10-30T18:00:00Z"
HEAD = "a" * 40


class OwnerStateTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        dispatch.configure(config.Config(self.root, "acme/widgets"))
        self.labels = {config.LABEL_AGENT, "priority"}
        self.timeline = []
        self.commands = []
        self.comments = []
        self.assigned = True
        self.merged = False
        self.pr_labels = {config.LABEL_APPROVED}
        self.pr = {
            "number": 70, "state": "OPEN", "headRefName": "agent/7",
            "headRefOid": HEAD, "baseRefName": "main", "isDraft": False,
            "reviewDecision": "APPROVED", "title": "Fix widgets", "files": [],
        }
        lifecycle.append(dispatch.EVENTS, {"event": "claimed", "ticket": 7, "at": CLAIM})
        for patch in (
            mock.patch.object(dispatch, "gh_json", side_effect=self.query),
            mock.patch.object(dispatch, "run", side_effect=self.run_command),
            mock.patch.object(dispatch, "retain_handoff", return_value=True),
            mock.patch.object(dispatch, "cleanup_after_merge"),
            mock.patch.object(dispatch, "_head_evidence_matches", return_value=True),
            mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def query(self, args):
        if args[:2] == ["issue", "view"]:
            return {"number": 7, "title": "Fix widgets", "body": "A scoped fix.",
                    "state": "OPEN", "labels": [{"name": label} for label in self.labels],
                    "comments": [], "assignees": [{"login": "runner"}] if self.assigned else []}
        if args[:2] == ["issue", "list"]:
            return [self.query(["issue", "view"])] if config.LABEL_HUMAN in self.labels else []
        if args[:2] == ["pr", "list"]:
            return [] if self.merged else [self.query(["pr", "view"])]
        if args[:2] == ["pr", "view"]:
            return {**self.pr, "labels": [{"name": label} for label in self.pr_labels],
                    "mergeCommit": {"oid": "b" * 40}}
        if args[0] == "api" and any("/timeline" in arg for arg in args):
            return [self.timeline]
        if args[0] == "api" and any("/compare/" in arg for arg in args):
            return {"behind_by": 0}
        raise AssertionError(args)

    def run_command(self, args, **kwargs):
        self.commands.append(args)
        if args[:3] in (["gh", "issue", "edit"], ["gh", "pr", "edit"]):
            labels = self.labels if args[1] == "issue" else self.pr_labels
            for i, arg in enumerate(args[:-1]):
                if arg == "--remove-label":
                    labels.discard(args[i + 1])
                elif arg == "--add-label":
                    labels.add(args[i + 1])
            if "--remove-assignee" in args:
                self.assigned = False
        if args[:3] == ["gh", "issue", "comment"]:
            self.comments.append(args[args.index("--body") + 1])
            return subprocess.CompletedProcess(args, 0, "https://github.com/acme/widgets/issues/7#issuecomment-123", "")
        if args[:3] == ["gh", "pr", "merge"]:
            self.merged = True
        return subprocess.CompletedProcess(args, 0, "[]", "")

    def owner_comment(self, body="Owner decision (Michael): hold this ticket.", at=LATER,
                      login="acme", association="OWNER"):
        self.timeline.append({"event": "commented", "id": 11, "body": body,
                              "created_at": at, "updated_at": at,
                              "user": {"login": login}, "author_association": association})

    def hold(self, at=LATER):
        self.labels.add("factory-held")
        self.timeline.append({"event": "labeled", "label": {"name": "factory-held"},
                              "created_at": at, "actor": {"login": "acme"}})

    def escalate(self):
        dispatch.escalate(7, "rounds exhausted", None, code="review_revise")

    def approve(self):
        lifecycle.append(dispatch.EVENTS, {"event": "approved", "ticket": 7, "pr": 70,
                                          "head": HEAD, "gate_head": HEAD,
                                          "review_head": HEAD, "at": APPROVAL})

    def assert_quiet(self, labels):
        self.assertEqual(self.labels, labels)
        self.assertEqual(self.comments, [])
        self.assertFalse(any(cmd[:3] == ["gh", "issue", "edit"] for cmd in self.commands))
        self.assertFalse(any(row.get("event") == "escalate"
                             for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_owner_held_mid_pass_suppresses_escalation_and_handoff(self):
        self.hold()
        self.escalate()
        handoff.handoff_pass()
        self.assert_quiet({config.LABEL_AGENT, "priority", "factory-held"})
        self.assertTrue(any(row.get("event") == "owner-state-deferred"
                            for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_post_claim_owner_decision_suppresses_escalation(self):
        self.owner_comment("Owner decision (Michael): route this elsewhere.")
        self.escalate()
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_unchanged_owner_state_still_escalates(self):
        self.owner_comment(at="2026-10-30T15:00:00Z")
        self.escalate()
        self.assertEqual(self.labels, {config.LABEL_HUMAN, "priority"})
        self.assertFalse(self.assigned)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Factory dispatcher escalating:", self.comments[0])

    def test_outsider_cannot_forge_owner_decision(self):
        self.owner_comment(login="outsider", association="NONE")
        self.escalate()
        self.assertIn(config.LABEL_HUMAN, self.labels)
        self.assertEqual(len(self.comments), 1)

    def test_edited_owner_decision_uses_updated_timestamp(self):
        self.owner_comment(at="2026-10-30T15:00:00Z")
        self.timeline[-1]["updated_at"] = LATER
        self.escalate()
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_unreadable_owner_state_fails_closed(self):
        with mock.patch.object(dispatch, "gh_json", side_effect=subprocess.CalledProcessError(1, ["gh"])):
            self.escalate()
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_malformed_owner_state_fails_closed(self):
        with mock.patch.object(dispatch, "gh_json", return_value={}):
            self.escalate()
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_paginated_owner_comment_is_not_truncated(self):
        self.owner_comment()
        query = self.query

        def pages(args):
            if args[0] == "api" and any("/timeline" in arg for arg in args):
                return [[{"event": "commented", "body": "ordinary discussion"}], self.timeline]
            return query(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=pages):
            self.escalate()
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_stale_human_label_does_not_block_merge_and_is_resolved_once(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged)
        self.assertEqual(self.labels, {"priority"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn("resolved the escalation without a human", self.comments[0])
        self.assertIn("merged", self.comments[0])
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.comments), 1)

    def test_newer_owner_hold_blocks_merge(self):
        self.approve()
        self.hold()
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged)
        self.assertEqual(self.labels, {config.LABEL_AGENT, "priority", "factory-held"})
        self.assertEqual(self.comments, [])

    def test_newer_owner_do_not_merge_comment_blocks_merge(self):
        self.approve()
        self.owner_comment("Owner decision (Michael): do not merge.")
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged)
        self.assertEqual(self.comments, [])

    def test_approval_newer_than_owner_hold_can_merge(self):
        self.hold(at=CLAIM)
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged)
        self.assertIn("factory-held", self.labels)

    def test_non_hold_owner_decision_does_not_block_merge(self):
        self.approve()
        self.owner_comment("Owner decision (Michael): proceed with the fix.")
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged)

    def test_merge_fails_closed_on_unreadable_owner_state(self):
        self.approve()
        query = self.query

        def unreadable(args):
            if args[0] == "api" and any("/timeline" in arg for arg in args):
                raise subprocess.CalledProcessError(1, ["gh"])
            return query(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=unreadable):
            dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged)

    def test_hold_during_failed_ci_followup_suppresses_escalation(self):
        self.approve()

        def ci(*args):
            self.hold()
            return [{"name": "ci", "bucket": "fail"}]

        with mock.patch.object(dispatch, "pr_checks", side_effect=ci):
            dispatch.merge_pass_locked(False)
        self.assert_quiet({config.LABEL_AGENT, "priority", "factory-held"})

    def test_requeue_clears_human_gate_and_explains_resolution_once(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        dispatch._record_rework(7, HEAD, "Required fix", deferred=True)
        self.assertEqual(self.labels, {config.LABEL_AGENT, "priority"})
        self.assertFalse(self.assigned)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("resolved the escalation without a human", self.comments[0])
        self.assertIn("requeue", self.comments[0])
        dispatch._record_rework(7, HEAD, "Required fix", deferred=True)
        self.assertEqual(len(self.comments), 1)

    def test_hold_before_requeue_preserves_owner_labels(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        self.hold()
        dispatch._record_rework(7, HEAD, "Required fix", deferred=True)
        self.assertEqual(self.labels, {config.LABEL_HUMAN, "priority", "factory-held"})
        self.assertEqual(self.comments, [])

    def test_later_review_approval_resolves_human_gate(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        self.assertTrue(dispatch.approve_pr(7, HEAD))
        self.assertEqual(self.labels, {"priority"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn("approved", self.comments[0])

    def test_manager_retry_resolves_human_gate(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        manage.apply(7, self.query(["issue", "view"]), "RETRY", "Try the fix.", None, Path("unused"))
        self.assertEqual(self.labels, {config.LABEL_AGENT, "priority"})
        notes = [body for body in self.comments if "resolved the escalation without a human" in body]
        self.assertEqual(len(notes), 1)
        self.assertIn("RETRY", notes[0])

    def test_manager_retry_does_not_override_owner_hold(self):
        stale = self.query(["issue", "view"])
        self.hold()
        manage.apply(7, stale, "RETRY", "Try the fix.", None, Path("unused"))
        self.assert_quiet({config.LABEL_AGENT, "priority", "factory-held"})

    def test_manager_resolve_unreadable_owner_state_prevents_all_pr_actions(self):
        with mock.patch.object(dispatch, "gh_json", side_effect=subprocess.CalledProcessError(1, ["gh"])) as query:
            manage.apply(7, {"title": "Already fixed"}, "RESOLVE", "Shipped.", None, Path("unused"))
        self.assertEqual(query.call_args_list, [mock.call(
            ["issue", "view", "7", "--repo", dispatch.REPO, "--json", "labels"],
        )])
        self.assertEqual(self.commands, [])

    def test_held_terminal_escalation_posts_no_handoff(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        packet = dispatch.FACTORY / "escalations" / "7.md"
        packet.parent.mkdir(parents=True, exist_ok=True)
        packet.write_text("Escalation evidence")
        lifecycle.append(dispatch.EVENTS, {"event": "escalate", "ticket": 7, "round": 1,
                                          "packet": str(packet), "at": APPROVAL})
        self.hold()
        with mock.patch.object(handoff, "observe", return_value={
            "route": {"status": "unassigned", "candidates": [], "sources": []}, "pr_url": None,
        }):
            handoff.handoff_pass()
        self.assertEqual(self.comments, [])
        self.assertIn("factory-held", self.labels)

    def test_newer_owner_hold_prevents_review_reapproval(self):
        self.hold()
        self.assertTrue(dispatch.approve_pr(7, HEAD))
        self.assertEqual(self.comments, [])
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "edit"] for cmd in self.commands))
        self.assertFalse(any(row.get("event") == "approved"
                             for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_owner_decision_before_requeue_preserves_labels(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        self.owner_comment("Owner decision (Michael): leave this for manual work.")
        dispatch._record_rework(7, HEAD, "Required fix", deferred=True)
        self.assertEqual(self.labels, {config.LABEL_HUMAN, "priority"})
        self.assertEqual(self.comments, [])

    def test_timezone_offsets_are_compared_as_instants(self):
        self.owner_comment(at="2026-10-30T09:30:00-07:00")
        self.escalate()
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_missing_hold_timestamp_fails_closed_before_merge(self):
        self.approve()
        self.labels.add("factory-held")
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged)
        self.assertEqual(self.comments, [])

    def test_old_owner_decision_before_generation_does_not_suppress_preclaim_escalation(self):
        lifecycle.append(dispatch.EVENTS, {
            "event": "generation", "ticket": 7, "generation": 1, "intent": "resume", "at": APPROVAL,
        })
        self.owner_comment(at=CLAIM)
        dispatch.escalate(7, "shared claim unreadable", None,
                          code="dispatcher_error", release_claim=False)
        self.assertEqual(self.labels, {config.LABEL_HUMAN, "priority"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Factory dispatcher escalating:", self.comments[0])

    def test_new_owner_decision_after_generation_suppresses_preclaim_escalation(self):
        lifecycle.append(dispatch.EVENTS, {
            "event": "generation", "ticket": 7, "generation": 1, "intent": "resume", "at": APPROVAL,
        })
        self.owner_comment()
        dispatch.escalate(7, "shared claim unreadable", None,
                          code="dispatcher_error", release_claim=False)
        self.assert_quiet({config.LABEL_AGENT, "priority"})

    def test_repeated_escalation_does_not_claim_to_resolve_the_human_gate(self):
        self.labels = {config.LABEL_HUMAN, "priority"}
        self.escalate()
        self.assertEqual(self.labels, {config.LABEL_HUMAN, "priority"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Factory dispatcher escalating:", self.comments[0])
        self.assertNotIn("resolved the escalation", self.comments[0])

    def test_merge_cleanup_survives_resolution_edit_or_comment_failure(self):
        for action in ("edit", "comment"):
            with self.subTest(action=action):
                self.labels = {config.LABEL_HUMAN, "priority"}
                self.merged = False
                self.approve()

                def fail_resolution(args, action=action, **kwargs):
                    if args[:3] == ["gh", "issue", action]:
                        raise subprocess.CalledProcessError(1, args, stderr="GitHub unavailable")
                    return self.run_command(args, **kwargs)

                with mock.patch.object(dispatch, "run", side_effect=fail_resolution), \
                        mock.patch.object(dispatch, "cleanup_after_merge") as cleanup:
                    dispatch.merge_pass_locked(False)
                self.assertTrue(self.merged)
                cleanup.assert_called_once_with(7, HEAD)
                rows = lifecycle.read_events(dispatch.EVENTS)
                self.assertTrue(any(row.get("event") == "escalation-resolution-deferred"
                                    and row.get("ticket") == 7 for row in rows))
                self.assertEqual(rows[-1]["outcome"], "merged")
                self.assertEqual(self.comments, [])

    def test_legacy_untimestamped_row_does_not_hide_the_claim_checkpoint(self):
        self.owner_comment(at="2026-10-30T15:00:00Z")
        rows = [{"event": "attempt", "ticket": 7},
                {"event": "claimed", "ticket": 7, "at": CLAIM}]
        with mock.patch.object(lifecycle, "read_events", return_value=rows):
            self.escalate()
        self.assertEqual(self.labels, {config.LABEL_HUMAN, "priority"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Factory dispatcher escalating:", self.comments[0])

    def test_missing_or_invalid_approval_timestamp_refuses_merge_without_writes(self):
        self.approve()
        rows = lifecycle.read_events(dispatch.EVENTS)
        approval = next(row for row in reversed(rows) if row.get("event") == "approved")
        for at in (None, "", "invalid", "2026-10-30T17:00:00", 42):
            with self.subTest(at=at):
                approval.pop("at", None)
                if at is not None:
                    approval["at"] = at
                self.commands.clear()
                with mock.patch.object(lifecycle, "read_events", return_value=rows):
                    dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged)
                self.assertEqual(self.labels, {config.LABEL_AGENT, "priority"})
                self.assertEqual(self.comments, [])
                self.assertFalse(any(cmd[:1] == ["gh"] for cmd in self.commands))

    def test_failed_escalation_label_edit_still_posts_evidence(self):
        def fail_edit(args, **kwargs):
            if args[:3] == ["gh", "issue", "edit"]:
                return subprocess.CompletedProcess(args, 1, "", "GitHub unavailable")
            return self.run_command(args, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=fail_edit):
            self.escalate()
        self.assertEqual(self.labels, {config.LABEL_AGENT, "priority"})
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Factory dispatcher escalating:", self.comments[0])
        self.assertTrue(any(row.get("event") == "comment" and row.get("kind") == "escalation"
                            for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_resolution_failure_does_not_undo_approval_or_manager_requeue(self):
        cases = (("approval", "edit"), ("approval", "comment"), ("manager", "comment"))
        for expected, (transition, action) in enumerate(cases, 1):
            with self.subTest(transition=transition, action=action):
                self.labels = {config.LABEL_HUMAN, "priority"}
                self.comments.clear()

                def fail_resolution(args, action=action, **kwargs):
                    if args[:3] == ["gh", "issue", action] and (
                        action == "edit" or "Factory resolved the escalation" in args[-1]
                    ):
                        raise subprocess.CalledProcessError(1, args, stderr="GitHub unavailable")
                    return self.run_command(args, **kwargs)

                with mock.patch.object(dispatch, "run", side_effect=fail_resolution), \
                        mock.patch.object(dispatch, "retain_handoff") as retain:
                    if transition == "approval":
                        self.assertTrue(dispatch.approve_pr(7, HEAD))
                        retain.assert_called_once_with(7, HEAD)
                        self.assertIn(config.LABEL_APPROVED, self.pr_labels)
                    else:
                        manage.apply(7, self.query(["issue", "view"]), "RETRY",
                                     "Try the fix.", None, Path("unused"))
                        self.assertEqual(self.labels, {config.LABEL_AGENT, "priority"})
                rows = lifecycle.read_events(dispatch.EVENTS)
                self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])
                deferred = [row for row in rows if row.get("event") == "escalation-resolution-deferred"]
                self.assertEqual(len(deferred), expected)
                self.assertEqual(deferred[-1]["cleared"], action == "comment")
                self.assertFalse(any(row.get("kind") == "escalation-resolved" for row in rows))
