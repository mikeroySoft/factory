"""Exact-head merge admission, including #1028's refreshed/held head shape."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle

HEAD = "eaaa277918584a468946bf5f8766aa623708be3d"
OLD = "b" * 40


class MergeHeadRequirementsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cfg = config.Config(root, "acme/widgets")
        self.cfg.checks = [
            config.Check("test-pr-tier", ["test"], when="pr"),
            config.Check("mutation", ["mutation"], when="pr"),
        ]
        self.enterContext(mock.patch.multiple(
            dispatch, cfg=self.cfg, ROOT=root, FACTORY=root / ".factory",
            REPO=self.cfg.repo, UPSTREAM=None, EVENTS=root / ".factory/events.jsonl", create=True,
        ))
        self.enterContext(mock.patch.object(lifecycle, "current", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=False))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.enterContext(mock.patch.object(dispatch, "cleanup_after_merge"))
        self.enterContext(mock.patch.object(dispatch, "retain_handoff"))
        self.enterContext(mock.patch.object(dispatch, "escalate"))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]))
        self.enterContext(mock.patch.object(dispatch, "triage_cancelled", side_effect=lambda _p, checks, *_: checks))
        self.pr = {
            "number": 1028, "headRefName": "agent/889", "headRefOid": HEAD,
            "baseRefName": "main", "isDraft": False, "state": "OPEN",
            "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "APPROVED",
            "title": "Preserve no-PR handoff", "files": [{"path": "factory/dispatch.py"}],
        }
        self.issue = {"labels": []}
        self.final_hold = False
        self.views = 0
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.github))
        self.commands = self.enterContext(mock.patch.object(
            dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", ""),
        ))

    def github(self, args):
        if args[:2] == ["pr", "list"]:
            return [self.pr]
        if args[:2] == ["pr", "view"]:
            self.views += 1
            if self.final_hold and self.views >= 2:
                self.pr["labels"].append({"name": "factory-held"})
            return self.pr
        if args[:2] == ["issue", "view"]:
            return self.issue
        if args[0] == "api":
            return {"behind_by": 0}
        self.fail(str(args))

    def evidence(self, *, tier="High", mutation="PASS", pr_gate="PASS", second=True, head=HEAD):
        rows = [
            {"event": "risk", "tier": tier, "matched_rules": ["high:dispatcher"]},
            {"event": "refreshed", "gate_head": head, "actual_head": head, "gate": "PASS"},
            {"event": "attempt", "worker_model": "worker/model", "gate": "PASS", "actual_head": head},
            {"event": "review", "role": "primary", "actual_head": head,
             "accepted": True, "verdict": "APPROVE", "model": "primary/model"},
            {"event": "risk-check", "mutation": mutation, "pr_gate": pr_gate,
             "pr_checks": {"test-pr-tier": pr_gate, "mutation": mutation}},
            {"event": "approved", "pr": 1028, "gate_head": head, "review_head": head},
        ]
        if second:
            rows.append({"event": "review", "role": "second", "actual_head": head,
                         "accepted": True, "verdict": "APPROVE", "model": "second/model"})
        for row in rows:
            lifecycle.append(dispatch.EVENTS, {"ticket": 889, "head": head, **row})

    def merged(self):
        return any(c.args[0][:3] == ["gh", "pr", "merge"] for c in self.commands.call_args_list)

    def refusal(self):
        rows = lifecycle.read_events(dispatch.EVENTS)
        return "\n".join(row.get("rationale", "") for row in rows if row.get("stage") == "merge")

    def assert_refused(self, reason):
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged())
        self.assertIn(reason, self.refusal())
        self.assertTrue(any("--remove-label" in c.args[0] for c in self.commands.call_args_list))

    def test_1028_shape_refuses_skipped_tiers_and_one_review(self):
        self.evidence(mutation="SKIP", pr_gate="SKIP", second=False)
        self.assert_refused("test-pr-tier")
        self.assertIn("mutation", self.refusal())
        self.assertIn("1 of 2", self.refusal())

    def test_high_mutation_skip_and_absent_never_approve_or_merge(self):
        for mutation in ("SKIP", None):
            with self.subTest(mutation=mutation):
                dispatch.EVENTS.unlink(missing_ok=True)
                self.commands.reset_mock()
                self.evidence(mutation=mutation)
                self.assertFalse(dispatch.approve_pr(889, HEAD))
                self.assert_refused("mutation")

    def test_high_missing_pr_tier_result_is_named(self):
        self.evidence(pr_gate=None)
        self.assert_refused("test-pr-tier")

    def test_high_failed_pr_check_cannot_hide_behind_aggregate_pass(self):
        self.evidence()
        dispatch.record("risk-check", ticket=889, head=HEAD, mutation="PASS", pr_gate="PASS",
                        pr_checks={"test-pr-tier": "SKIP", "mutation": "PASS"})
        self.assert_refused("test-pr-tier")

    def test_exact_head_requires_two_reviews(self):
        self.evidence(head=OLD)
        self.evidence(second=False)
        self.assert_refused("1 of 2")

    def test_complete_high_head_merges(self):
        self.evidence()
        self.assertTrue(dispatch.approve_pr(889, HEAD))
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_1013_bound_zero_line_config_proof_merges(self):
        self.pr["headRefOid"] = head = "fdd95548" + "a" * 32
        self.pr["files"] = [{"path": ".factory.toml"}]
        self.evidence(head=head)
        dispatch.record("risk-check", ticket=889, head=head, mutation="VACUOUS", mutation_n=0,
                        mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                        mutation_scope="d" * 64, pr_gate="PASS",
                        pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_unbound_or_nonzero_vacuous_result_refuses(self):
        for extra in ({}, {"mutation_n": 1}, {"mutation_n": 0}):
            with self.subTest(extra=extra):
                dispatch.EVENTS.unlink(missing_ok=True)
                self.commands.reset_mock()
                self.evidence(mutation="VACUOUS")
                dispatch.record("risk-check", ticket=889, head=HEAD, mutation="VACUOUS",
                                pr_gate="PASS", **extra)
                self.assert_refused("mutation")

    def test_medium_keeps_gate_plus_one_primary_policy(self):
        self.pr["files"] = [{"path": "factory/brief.py"}]
        self.evidence(tier="Medium", mutation="SKIP", pr_gate="SKIP", second=False)
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_1028_medium_held_pr_cannot_merge_then_reviewed_release_merges(self):
        self.pr["files"] = [{"path": "factory/brief.py"}]
        self.evidence(tier="Medium", mutation="SKIP", pr_gate="SKIP", second=False)
        self.pr["labels"].append({"name": "factory-held"})
        dispatch.approve_pr(889, HEAD)
        self.assertFalse(any("--add-label" in c.args[0] for c in self.commands.call_args_list))
        self.assert_refused("factory-held")
        self.pr["labels"] = [{"name": config.LABEL_APPROVED}]
        self.evidence(tier="Medium", second=False)
        self.assertTrue(dispatch.approve_pr(889, HEAD))
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_issue_hold_refuses_approval_and_merge(self):
        self.evidence()
        self.issue["labels"] = [{"name": "factory-held"}]
        dispatch.approve_pr(889, HEAD)
        self.assertFalse(any("--add-label" in c.args[0] for c in self.commands.call_args_list))
        self.assert_refused("factory-held")

    def test_hold_added_at_final_merge_read_refuses(self):
        self.evidence()
        self.final_hold = True
        self.assert_refused("factory-held")
