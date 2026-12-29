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

    def transport(self, argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.pr), "")
        if f"repos/{test_actions.SLUG}/issues/7/comments" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps([self.comments]), "")
        if f"repos/{test_actions.SLUG}/issues/7/timeline" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps([self.timeline]), "")
        command = argv[:3]
        result = test_actions.ActionPathsTest.transport(self, argv, **kwargs)
        if command == ["gh", "pr", "ready"]:
            self.pr["isDraft"] = False
        if command == ["gh", "issue", "comment"]:
            comment = {"id": len(self.comments) + 10, "body": argv[-1],
                       "user": {"login": "alice"}, "author_association": "OWNER"}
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
                if argv[1] == "issue":
                    self.timeline.append({"event": event, "label": label, "actor": {"login": "alice"}})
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
                self.assertEqual(dispatch.host_claim_hold(7, issue, claims), None if host == "tank" else "open PR")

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
