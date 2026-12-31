"""Exercise hold lifting through dashboard and MCP without real provider writes."""
import json
import subprocess
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from unittest import mock

from factory import config, decisions, dispatch, generation
from tests import test_actions


class LiftPRHoldTest(unittest.TestCase):
    via_dashboard = test_actions.ActionPathsTest.via_dashboard
    apply_dashboard = test_actions.ActionPathsTest.apply_dashboard
    via_mcp = test_actions.ActionPathsTest.via_mcp
    apply_mcp = test_actions.ActionPathsTest.apply_mcp
    refusals = test_actions.ActionPathsTest.refusals
    journal = test_actions.ActionPathsTest.journal

    def setUp(self):
        test_actions.ActionPathsTest.setUp(self)
        self.cfg = replace(self.cfg, host_name="tank")
        self.dashboard.repository_config.return_value = self.cfg
        self.issue["assignees"] = [{"login": "factory"}]
        self.pr = {
            "number": 19, "title": "Fix parser", "state": "OPEN", "isDraft": True,
            "headRefName": "agent/7", "headRefOid": "a" * 40, "baseRefName": "main",
            "reviewDecision": "", "updatedAt": "2026-10-09T00:00:01Z",
            "labels": [{"name": "factory-held"}],
        }
        self.comments = []
        self.timeline = []
        self.actor = "alice"
        self.failed_adds = 0
        self.add_attempts = 0
        self.confirm_add = True
        self.timeline_unavailable = False

    def transport(self, argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.pr), "")
        if f"repos/{test_actions.SLUG}/issues/7/comments" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps([self.comments]), "")
        if f"repos/{test_actions.SLUG}/issues/7/timeline" in argv:
            if self.timeline_unavailable:
                return subprocess.CompletedProcess(argv, 1, "", "timeline unavailable")
            if "--jq" in argv:
                page = int(next(arg for arg in argv if arg.startswith("page=")).split("=")[1])
                size = int(next(arg for arg in argv if arg.startswith("per_page=")).split("=")[1])
                rows = [
                    {"event": row.get("event"), "id": row.get("id"),
                     "label": row.get("label"), "actor": row.get("actor")}
                    for row in self.timeline[(page - 1) * size:page * size]
                ]
            else:
                rows = [self.timeline]
            payload = json.dumps(rows)
            if len(payload.encode()) > kwargs["cap"]:
                return subprocess.CompletedProcess(argv, 1, "", "output exceeded cap")
            return subprocess.CompletedProcess(argv, 0, payload, "")
        if argv[:2] == ["gh", "api"] and "user" in argv:
            return subprocess.CompletedProcess(argv, 0, self.actor + "\n", "")
        command = argv[:3]
        result = test_actions.ActionPathsTest.transport(self, argv, **kwargs)
        if command == ["gh", "issue", "edit"] and "--add-label" in argv:
            self.add_attempts += 1
            if self.failed_adds:
                self.failed_adds -= 1
                return subprocess.CompletedProcess(argv, 1, "", "label edit failed")
        if command == ["gh", "pr", "ready"]:
            self.pr["isDraft"] = False
        if command == ["gh", "issue", "comment"]:
            comment = {"id": len(self.comments) + 10, "body": argv[-1],
                       "user": {"login": self.actor}, "author_association": "OWNER"}
            self.comments.append(comment)
            self.timeline.append({**comment, "event": "commented"})
        if command in (["gh", "issue", "edit"], ["gh", "pr", "edit"]):
            labels = (self.issue if argv[1] == "issue" else self.pr)["labels"]
            for flag, event in (("--remove-label", "unlabeled"), ("--add-label", "labeled")):
                if flag not in argv:
                    continue
                label = {"name": argv[argv.index(flag) + 1]}
                if event == "labeled" and label not in labels:
                    labels.append(label)
                elif event == "unlabeled" and label in labels:
                    labels.remove(label)
                else:
                    continue
                if argv[1] == "issue" and (event != "labeled" or self.confirm_add):
                    self.timeline.append({"event": event, "label": label, "actor": {"login": self.actor}})
        return result

    def route(self, *, live=False):
        self.issue["labels"] = [{"name": name} for name in (config.LABEL_AGENT, "host:tank", "factory-held")]
        at = datetime.now(UTC).isoformat() if live else "2025-01-01T00:00:00Z"
        self.comments[:] = [{"id": 1, "created_at": at, "user": {"login": "factory"},
                            "author_association": "MEMBER",
                            "body": f"Factory claim: host=tank nonce=elected at={at}"}]

    def test_lift_then_approve_still_needs_exact_head_evidence(self):
        preview = self.via_dashboard("lift_pr_hold", {"number": 19, "comment": "Resume review"})
        self.assertEqual(self.apply_dashboard(preview)["status"], "success")
        receipt = decisions.receipt(self.cfg, preview["proposal_id"], observe=True)
        observed, = receipt["observation"]["targets"]
        self.assertFalse(observed["draft"])
        self.assertEqual(observed["head"], "a" * 40)
        self.assertEqual(observed["labels"], [])
        self.assertEqual(receipt["observation"]["postconditions"][0]["status"], "partial")
        self.assertEqual(self.issue["labels"], [{"name": config.LABEL_HUMAN}])
        self.assertEqual([row["status"] for row in self.journal()], ["prepared", "started", "success"])
        self.assertEqual({row["action"]["name"] for row in self.journal()}, {"lift_pr_hold"})
        self.mutations.clear()
        self.assertEqual(self.refusals("approve_pr", {"number": 19})[0], "approval_evidence")

    def test_refuses_ineligible_prs_and_raw_hold_edits(self):
        for overrides in ({"state": "CLOSED"}, {"state": "MERGED"}, {"headRefName": "topic"},
                          {"headRefName": "agent/7/extra"}, {"baseRefName": "dev"},
                          {"isDraft": False, "labels": []}):
            with self.subTest(overrides=overrides), mock.patch.dict(self.pr, overrides):
                code, _ = self.refusals("lift_pr_hold", {"number": 19})
                self.assertEqual(code, "precondition_failed")
        for extra in ({"remove": ["factory-held"]}, {"ready": True}, {"op": "lift_pr_hold"}):
            with self.assertRaises(decisions.DecisionError):
                decisions.prepare(self.cfg, [{"op": "pr", "number": 19, **extra}])
        self.assertEqual(self.mutations, [])

    def test_mcp_lifts_draft_only_and_label_only(self):
        for draft, labels in ((True, []), (False, [{"name": "factory-held"}])):
            with self.subTest(draft=draft):
                self.pr.update(isDraft=draft, labels=labels)
                preview = self.via_mcp("lift_pr_hold", {"number": 19})
                self.assertEqual(self.apply_mcp(preview)["status"], "success")
                self.assertFalse(self.pr["isDraft"])
                self.assertEqual(self.pr["labels"], [])

    def test_expired_claim_receipt_allows_only_owning_dispatcher_to_resume(self):
        self.route()
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.assertEqual(self.apply_dashboard(preview)["status"], "success")
        receipt = decisions.receipt(self.cfg, preview["proposal_id"], observe=True)
        self.assertEqual([row["status"] for row in receipt["observation"]["postconditions"]],
                         ["satisfied", "satisfied"])
        shared = generation.shared_requeue(self.comments, self.timeline, self.cfg.repo, 7)
        self.assertEqual((shared["intent"], shared["election"], shared["decision"]),
                         ("resume", "elected", preview["proposal_id"]))
        issue = {**self.issue, "labels": list(self.issue["labels"])}
        self.assertEqual(issue["labels"], [{"name": name} for name in ("host:tank", "factory-held", config.LABEL_AGENT)])
        self.assertEqual(issue["assignees"], [{"login": "factory"}])
        for host in ("tank", "other"):
            with (mock.patch.multiple(dispatch, create=True, cfg=replace(self.cfg, host_name=host),
                                      REPO=self.cfg.repo, EVENTS=self.cfg.factory / "events.jsonl"),
                  mock.patch.object(dispatch, "host_claim_login", return_value="factory"),
                  mock.patch.object(dispatch, "_shared_requeue_rows", side_effect=lambda _, endpoint:
                                    self.comments if endpoint == "comments" else self.timeline),
                  mock.patch.object(dispatch, "_open_ticket_prs", return_value=[{"number": 19}]),
                  mock.patch.object(dispatch.lifecycle, "read_events", return_value=[
                      {"event": "claimed", "ticket": 7, "claim_nonce": "elected", "execution_id": "run"},
                      {"event": "approved", "ticket": 7, "execution_id": "run"},
                  ])):
                claims, _ = dispatch.host_claim_state(7)
                if host != "tank":
                    # Unpinned by a human, so only the open PR is left to hold other hosts.
                    issue["labels"].remove({"name": "host:tank"})
                self.assertEqual(dispatch.host_claim_hold(7, issue, claims), None if host == "tank" else "open PR")

    def test_released_claim_label_holds_other_hosts_after_lift(self):
        self.route()
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.assertEqual(self.apply_dashboard(preview)["status"], "success")
        with (mock.patch.multiple(dispatch, create=True, cfg=replace(self.cfg, host_name="other"),
                                  REPO=self.cfg.repo, EVENTS=self.cfg.factory / "events.jsonl"),
              mock.patch.object(dispatch, "host_claim_login", return_value="factory"),
              mock.patch.object(dispatch, "_shared_requeue_rows", side_effect=lambda _, endpoint:
                                self.comments if endpoint == "comments" else self.timeline),
              mock.patch.object(dispatch, "_open_ticket_prs", return_value=[{"number": 19}]),
              mock.patch.object(dispatch.lifecycle, "read_events", return_value=[])):
            claims, _ = dispatch.host_claim_state(7)
            self.assertEqual(dispatch.host_claim_hold(7, self.issue, claims), "host label (tank)")

    def test_live_claim_is_not_released(self):
        self.route(live=True)
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.assertEqual(self.apply_dashboard(preview)["status"], "success")
        self.assertFalse(any(argv[1] == "issue" for argv in self.mutations))

    def test_claim_replaced_after_prepare_refuses_before_writes(self):
        self.route()
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.route(live=True)
        with self.assertRaises(decisions.DecisionError) as stale:
            self.apply_dashboard(preview)
        self.assertEqual(stale.exception.code, "stale_target")
        self.assertEqual(self.mutations, [])

    def interrupt_resume(self, failures):
        self.route()
        self.failed_adds = failures
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        return preview, self.apply_dashboard(preview)

    def test_failed_readd_is_compensated_before_lifting_pr(self):
        preview, receipt = self.interrupt_resume(1)
        self.assertEqual(self.add_attempts, 2)
        self.assertEqual(receipt["status"], "success")
        self.assertTrue(any(not step["ok"] for step in receipt["steps"]))
        self.assertEqual(self.apply_dashboard(preview), receipt)
        self.assertFalse(self.pr["isDraft"])
        self.assertEqual(generation.shared_requeue(self.comments, self.timeline, self.cfg.repo, 7)["decision"],
                         preview["proposal_id"])

    def test_failed_compensation_keeps_pr_held(self):
        _, receipt = self.interrupt_resume(2)
        self.assertEqual(self.add_attempts, 2)
        self.assertEqual(receipt["status"], "uncertain")
        self.assertTrue(self.pr["isDraft"])
        self.assertIn({"name": "factory-held"}, self.pr["labels"])
        self.assertNotIn({"name": config.LABEL_AGENT}, self.issue["labels"])

    def test_retry_confirms_original_decision_without_republishing(self):
        first, _ = self.interrupt_resume(2)
        self.failed_adds = 0
        retry = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.assertEqual(self.apply_dashboard(retry)["status"], "success")
        self.assertFalse(self.pr["isDraft"])
        self.assertEqual(len(self.comments), 2)
        shared = generation.shared_requeue(self.comments, self.timeline, self.cfg.repo, 7)
        self.assertIsNotNone(shared, "retry lifted the PR without confirming the original decision")
        self.assertEqual(shared["decision"], first["proposal_id"])
        receipt = decisions.receipt(self.cfg, retry["proposal_id"], observe=True)
        self.assertEqual([row["status"] for row in receipt["observation"]["postconditions"]],
                         ["satisfied", "satisfied"])

    def test_retry_refuses_different_actor(self):
        self.interrupt_resume(2)
        self.actor = "bob"
        self.mutations.clear()
        code, message = self.refusals("lift_pr_hold", {"number": 19})
        self.assertEqual(code, "precondition_failed")
        self.assertIn("@alice", message)
        self.assertTrue(self.pr["isDraft"])

    def test_large_raw_timeline_can_confirm_resume_across_pages(self):
        self.route()
        self.timeline.extend(
            {"event": "cross-referenced", "id": i, "source": {"body": "x" * decisions.READ_CAP}}
            if i == 0 else {"event": "cross-referenced", "id": i}
            for i in range(100)
        )
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.assertEqual(self.apply_dashboard(preview)["status"], "success")
        self.assertFalse(self.pr["isDraft"])
        self.assertNotIn({"name": "factory-held"}, self.pr["labels"])

    def test_unreadable_timeline_refuses_prepare_before_mutation(self):
        self.route()
        self.timeline_unavailable = True
        with self.assertRaises(decisions.DecisionError) as refused:
            self.via_dashboard("lift_pr_hold", {"number": 19})
        self.assertEqual(refused.exception.code, "provider_unavailable")
        self.assertEqual(self.mutations, [])

    def test_timeline_becoming_unreadable_refuses_apply_before_mutation(self):
        self.route()
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.timeline_unavailable = True
        with self.assertRaises(decisions.DecisionError) as refused:
            self.apply_dashboard(preview)
        self.assertEqual(refused.exception.code, "provider_unavailable")
        self.assertEqual(self.mutations, [])

    def test_pr_only_proposal_cannot_skip_new_pending_resume(self):
        self.route(live=True)
        pr_only = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.interrupt_resume(2)
        self.mutations.clear()
        with self.assertRaises(decisions.DecisionError) as refused:
            self.apply_dashboard(pr_only)
        self.assertEqual(refused.exception.code, "stale_target")
        self.assertEqual(self.mutations, [])

    def test_recovery_preview_skips_changed_or_live_election(self):
        self.interrupt_resume(2)
        for nonce, at, reason in (
            ("replacement", "2025-01-01T00:00:00Z", "does not match"),
            ("elected", datetime.now(UTC).isoformat(), "live claim"),
        ):
            with self.subTest(reason=reason):
                self.comments[0]["body"] = f"Factory claim: host=tank nonce={nonce} at={at}"
                preview = self.via_dashboard("lift_pr_hold", {"number": 19})
                changes = [change for effect in preview["effects"] for change in effect["changes"]]
                self.assertTrue(any(change.startswith("Skip issue resume:") and reason in change
                                    for change in changes), changes)

    def test_recovery_election_change_after_prepare_refuses_before_mutation(self):
        self.interrupt_resume(2)
        preview = self.via_dashboard("lift_pr_hold", {"number": 19})
        self.comments[0]["body"] = self.comments[0]["body"].replace("nonce=elected", "nonce=replacement")
        self.mutations.clear()
        with self.assertRaises(decisions.DecisionError) as refused:
            self.apply_dashboard(preview)
        self.assertEqual(refused.exception.code, "stale_target")
        self.assertEqual(self.mutations, [])

    def test_unconfirmed_resume_does_not_lift_pr(self):
        self.confirm_add = False
        _, receipt = self.interrupt_resume(1)
        self.assertEqual(self.add_attempts, 2)
        self.assertEqual(receipt["status"], "uncertain")
        self.assertTrue(self.pr["isDraft"])

    def test_preview_explains_skipped_resume(self):
        cases = (
            ("host configuration is missing", {}, "", False),
            ("exactly one assignee", {"assignees": []}, "tank", False),
            ("exactly one assignee", {"assignees": [{"login": "factory"}, {"login": "alice"}]}, "tank", False),
            ("live claim", {}, "tank", True),
            ("linked issue is closed", {"state": "CLOSED"}, "tank", False),
            ("linked issue lacks ready-for-agent", {"labels": []}, "tank", False),
            ("linked issue is ready-for-human", {"labels": [{"name": config.LABEL_HUMAN}]}, "tank", False),
            ("no elected claim", {"assignees": [{"login": "other"}]}, "tank", False),
        )
        for reason, issue, host, live in cases:
            with self.subTest(reason=reason, issue=issue):
                self.route(live=live)
                self.dashboard.repository_config.return_value = replace(self.cfg, host_name=host)
                with mock.patch.dict(self.issue, issue):
                    preview = self.via_dashboard("lift_pr_hold", {"number": 19})
                    effects = [change for effect in preview["effects"] for change in effect["changes"]]
                    self.assertTrue(any(e.startswith("Skip issue resume:") and reason in e for e in effects),
                                    effects)
        self.assertEqual(self.mutations, [])
