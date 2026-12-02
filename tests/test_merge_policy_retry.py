"""Land retries only uncomputed policy, without spending its one merge/refresh slot."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class MergePolicyRetryTest(unittest.TestCase):
    HEAD = "a" * 40

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg = config.Config(root=Path(temp.name), repo="acme/widgets", signoff=False)
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=cfg.repo, UPSTREAM=None,
            FACTORY=cfg.factory, EVENTS=cfg.factory / "events.jsonl",
        ))
        self.prs = [{
            "number": n * 10, "headRefName": f"agent/{n}", "headRefOid": self.HEAD,
            "baseRefName": "main", "isDraft": False, "state": "OPEN",
            "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "APPROVED",
            "title": "approved change", "files": [],
        } for n in (7, 8)]
        self.states = {70: ["unknown", "clean"], 80: ["clean"]}
        self.pulls = {70: 0, 80: 0}
        self.display_reads = []
        self.merged = []
        self.behind = 0
        self.required_conclusion = "success"
        self.required_head = self.HEAD
        self.retry_head = self.HEAD
        self.retry_base = "main"
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.github))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.command))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "_head_evidence_matches", return_value=True))
        self.enterContext(mock.patch.object(dispatch, "cleanup_after_merge"))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.refresh = self.enterContext(mock.patch.object(
            dispatch, "refresh_pr_branch", return_value=True,
        ))
        for n in (7, 8):
            dispatch.record("approved", ticket=n, pr=n * 10, head=self.HEAD,
                            gate_head=self.HEAD, review_head=self.HEAD)

    def github(self, args):
        if args[:2] == ["pr", "list"]:
            return self.prs
        if args[:2] == ["pr", "view"]:
            return next(pr for pr in self.prs if pr["number"] == int(args[2]))
        if args[0] == "api" and "/compare/" in args[1]:
            return {"behind_by": self.behind}
        self.fail(f"Unexpected GitHub read: {args}")

    def command(self, cmd, **kwargs):
        value = None
        if cmd[:3] == ["gh", "pr", "checks"]:
            self.display_reads.append(int(cmd[3]))
            value = [{"name": "gate", "bucket": "pass", "link": ""}]
        elif cmd[:2] == ["gh", "api"]:
            endpoint = cmd[2]
            if "/pulls/" in endpoint:
                pr = int(endpoint.rsplit("/", 1)[1])
                index = self.pulls[pr]
                self.pulls[pr] += 1
                state = self.states[pr][min(index, len(self.states[pr]) - 1)]
                retry = pr == 70 and index == 2
                value = {"head": {"sha": self.retry_head if retry else self.HEAD},
                         "base": {"ref": self.retry_base if retry else "main"},
                         "mergeable_state": state}
            elif "/rules/branches/" in endpoint:
                value = [[{"type": "required_status_checks", "parameters": {
                    "required_status_checks": [{"context": "gate", "integration_id": 1}],
                }}]]
            elif "/check-runs" in endpoint:
                value = [{"check_runs": [{"name": "gate", "head_sha": self.required_head,
                          "app": {"id": 1}, "status": "completed",
                          "conclusion": self.required_conclusion}]}]
            else:
                self.fail(f"Unexpected API: {cmd}")
        elif cmd[:3] == ["gh", "pr", "merge"]:
            self.merged.append(int(cmd[3]))
            self.assertIn("--match-head-commit", cmd)
            self.assertEqual(cmd[cmd.index("--match-head-commit") + 1], self.HEAD)
        elif cmd[:2] != ["git", "fetch"]:
            self.fail(f"Unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(value), "")

    def exits(self):
        return [row for row in lifecycle.read_events(dispatch.EVENTS)
                if row.get("event") == "lifecycle" and row.get("kind") == "exit"
                and row.get("stage") == "merge-eligibility"]

    def assert_no_ci_wait(self):
        self.assertFalse(any(row.get("kind") == "wait"
                             and row.get("wait", {}).get("reason") == "ci_pending"
                             for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_unknown_then_clean_merges_in_same_pass(self):
        dispatch.land_pass(False)
        self.assertEqual(self.merged, [70])
        self.refresh.assert_not_called()
        self.assert_no_ci_wait()

    def test_unknown_then_behind_refreshes_in_same_pass(self):
        self.states[70] = ["unknown", "behind"]
        self.behind = 1
        dispatch.land_pass(False)
        self.refresh.assert_called_once_with(7, 70, False)
        self.assertEqual(self.merged, [])
        self.assert_no_ci_wait()

    def test_persistent_unknown_skips_to_next_candidate_with_reason(self):
        self.states[70] = ["unknown"]
        dispatch.land_pass(False)
        self.assertEqual(self.merged, [80])
        self.assertEqual(self.pulls[70], 3)
        self.assertEqual([(row["ticket"], row["outcome"], row["reason"])
                          for row in self.exits()],
                         [(7, "not_eligible", "merge_policy_unknown"), (8, "merged", None)])
        self.assert_no_ci_wait()

    def test_null_policy_is_retried(self):
        self.states[70] = [None, None, "clean"]
        dispatch.land_pass(False)
        self.assertEqual(self.merged, [70])
        self.assertEqual(self.pulls[70], 5)  # initial pair, retry, final eligibility pair

    def test_unknown_at_final_merge_check_does_not_merge(self):
        self.states[70] = ["clean", "clean", "unknown"]
        dispatch.land_pass(False)
        self.assertEqual(self.merged, [80])
        self.assertEqual(self.pulls[70], 5)
        self.assertEqual(self.exits()[0]["reason"], "merge_policy_unknown")
        self.assert_no_ci_wait()

    def test_real_veto_is_not_erased_by_later_clean_policy(self):
        self.states[70] = ["blocked", "unknown", "clean"]
        dispatch.land_pass(False)
        self.assertEqual(self.merged, [80])
        self.assertEqual(self.pulls[70], 2)

    def test_unknown_retry_cannot_accept_changed_head_or_base(self):
        for field, value in (("retry_head", "b" * 40), ("retry_base", "other")):
            with self.subTest(field=field):
                setattr(self, field, value)
                self.states[70] = ["unknown", "unknown", "clean"]
                self.pulls[70] = 0
                checks = dispatch.pr_checks(70, self.HEAD)
                self.assertIn("pending", {row["bucket"] for row in checks})
                setattr(self, field, self.HEAD if field == "retry_head" else "main")

    def test_missing_exact_head_required_ci_does_not_trigger_policy_retry(self):
        for field, value in (("required_conclusion", "failure"),
                             ("required_head", "b" * 40)):
            with self.subTest(field=field):
                setattr(self, field, value)
                self.pulls[70] = 0
                checks = dispatch.pr_checks(70, self.HEAD)
                self.assertIn("pending", {row["bucket"] for row in checks})
                self.assertEqual(self.pulls[70], 2)
                setattr(self, field, "success" if field == "required_conclusion" else self.HEAD)
