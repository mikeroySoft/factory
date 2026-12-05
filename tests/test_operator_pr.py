from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class OperatorPRTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dispatch.configure(config.Config(root=Path(tmp.name), repo="acme/widgets"))
        dispatch.FACTORY.mkdir(exist_ok=True)
        (dispatch.FACTORY / "locks").mkdir(exist_ok=True)
        self.head = "a" * 40
        self.pr = {"number": 989, "state": "OPEN", "headRefName": "operator/config",
                   "headRefOid": self.head, "baseRefName": "main", "baseRefOid": "b" * 40,
                   "isDraft": False, "isCrossRepository": False, "labels": [{"name": "needs-review"}],
                   "reviewDecision": "", "title": "Adjust configuration", "files": []}
        self.commands = []
        self.moved = False
        self.gate_ok = True
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.provider))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.command))
        self.enterContext(mock.patch.object(dispatch, "run_gate", side_effect=self.gate))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.enterContext(mock.patch.object(dispatch, "review_readiness"))
        self.enterContext(mock.patch.object(dispatch, "review_external_pr"))
        dispatch.record("review-result", pr=989, head=self.head, verdict="APPROVE", reason=None)

    def approve(self, head=None):
        head = head or self.head
        self.pr["labels"].append({"name": "factory-approved"})
        dispatch.record("approved", pr=989, head=head, gate_head=head, review_head=head)

    def provider(self, args, **kwargs):
        if args[:2] == ["pr", "list"]:
            return [dict(self.pr)]
        if args[:2] == ["pr", "view"]:
            return dict(self.pr)
        if args[0] == "api" and "/compare/" in args[1]:
            return {"behind_by": 0}
        self.fail(f"Unexpected provider call: {args}")

    def command(self, args, **kwargs):
        self.commands.append(args)
        out = self.head if args[:3] == ["git", "rev-parse", "HEAD"] else ""
        if args[:3] == ["gh", "pr", "edit"] and "--add-label" in args:
            self.pr["labels"].append({"name": "factory-approved"})
        return subprocess.CompletedProcess(args, 0, out, "")

    def gate(self, wt, number, **kwargs):
        if self.moved:
            self.pr["headRefOid"] = "c" * 40
        return self.gate_ok, "gate report"

    def merges(self):
        return [cmd for cmd in self.commands if cmd[:3] == ["gh", "pr", "merge"]]

    def test_non_agent_lands_at_reviewed_head(self):
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)
        cmd = self.merges()[0]
        self.assertEqual(cmd[cmd.index("--match-head-commit") + 1], self.head)
        self.assertNotIn("Closes #989", " ".join(cmd))

    def test_push_during_gate_refuses_merge(self):
        self.approve()
        self.moved = True
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])

    def test_failed_protected_gate_refuses_merge(self):
        self.approve()
        self.gate_ok = False
        self.pr["files"] = [{"path": ".factory.toml"}]
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        self.assertFalse(any(e.get("event") == "merge-decision" for e in lifecycle.read_events(dispatch.EVENTS)))

    def test_review_only_does_not_merge(self):
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        self.assertTrue(dispatch.operator_head_evidence(
            lifecycle.read_events(dispatch.EVENTS), 989, self.head, {"needs-review"},
        ))

    def test_label_without_durable_approval_does_not_merge(self):
        self.pr["labels"].append({"name": "factory-approved"})
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])

    def test_old_head_approval_does_not_merge(self):
        self.approve("d" * 40)
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])

    def test_new_head_is_reviewed_after_old_approval(self):
        self.pr["reviewRequests"] = []
        self.pr["author"] = {"login": "operator"}
        self.pr["headRefOid"] = "d" * 40
        dispatch.review_intake_pass(False)
        dispatch.review_external_pr.assert_called_once()
        self.assertEqual(dispatch.review_external_pr.call_args.args[2], "d" * 40)

    def test_override_flags_and_gate_cache(self):
        self.pr["labels"].append({"name": "factory-protected-override"})
        dispatch.merge_pass_locked(False)
        self.assertTrue(dispatch.run_gate.call_args_list[0].kwargs["protected_override"])
        calls = dispatch.run_gate.call_count
        dispatch.merge_pass_locked(False)
        self.assertEqual(dispatch.run_gate.call_count, calls)
        self.pr["labels"] = [{"name": "needs-review"}]
        self.gate_ok = False
        dispatch.merge_pass_locked(False)
        self.assertGreater(dispatch.run_gate.call_count, calls)
        self.assertFalse(dispatch.operator_head_evidence(
            lifecycle.read_events(dispatch.EVENTS), 989, self.head, {"needs-review"},
        ))

    def policy_gate(self, path):
        from factory import gate

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)

        def git(*args):
            return subprocess.run(
                ["git", "-c", "commit.gpgsign=false", "-c", "user.name=Test",
                 "-c", "user.email=test@example.invalid", *args],
                cwd=root, capture_output=True, text=True, check=True,
            ).stdout.strip()

        git("init", "-q")
        (root / ".factory.toml").write_text(
            '[gate]\nprotected_paths = ["settings.txt"]\nadd_only_paths = ["tests/**"]\n',
        )
        (root / "settings.txt").write_text("old\n")
        (root / "tests").mkdir()
        (root / "tests/test_sample.py").write_text("old\n")
        git("add", ".")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        (root / path).write_text("new\n")
        git("add", ".")
        git("commit", "-qm", "operator change")

        def timed(cmd, **kwargs):
            return subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False)

        def check(wt, number, **kwargs):
            if kwargs["protected_override"]:
                return True, "protected override"
            with mock.patch.object(gate, "timed", side_effect=timed):
                passed, reason, detail = gate.check_protected_paths(
                    base, add_only_override=kwargs["add_only_override"],
                )
            return passed, reason + detail

        dispatch.run_gate.side_effect = check

    def test_real_protected_policy_requires_override(self):
        self.policy_gate("settings.txt")
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        self.pr["labels"].append({"name": "factory-protected-override"})
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)

    def test_real_add_only_policy_requires_override(self):
        self.policy_gate("tests/test_sample.py")
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        self.pr["labels"].append({"name": "factory-add-only-override"})
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)

    def test_fork_never_runs_credentialed_operator_gate(self):
        self.pr["isCrossRepository"] = True
        with mock.patch.dict(os.environ, {"GH_TOKEN": "test-dispatch-token",
                                         "OTHER_CREDENTIAL": "test-secret"}):
            dispatch.merge_pass_locked(False)
        dispatch.run_gate.assert_not_called()
        self.assertFalse(any(cmd[:3] == ["git", "worktree", "add"] for cmd in self.commands))
        self.assertEqual(self.merges(), [])

    def test_fork_detected_on_refresh_never_runs_operator_gate(self):
        original = self.provider

        def provider(args, **kwargs):
            result = original(args, **kwargs)
            if args[:2] == ["pr", "view"]:
                result["isCrossRepository"] = True
            return result

        dispatch.gh_json.side_effect = provider
        dispatch.merge_pass_locked(False)
        dispatch.run_gate.assert_not_called()
        self.assertEqual(self.merges(), [])

    def test_failed_gate_is_not_retried_until_new_head(self):
        self.gate_ok = False
        dispatch.merge_pass_locked(False)
        dispatch.run_gate.assert_called_once()
        dispatch.merge_pass_locked(False)
        dispatch.run_gate.assert_called_once()
        self.assertEqual(self.merges(), [])
        failures = [e for e in lifecycle.read_events(dispatch.EVENTS)
                    if e.get("event") == "operator-gate"]
        self.assertEqual([(e["head"], e["gate"]) for e in failures], [(self.head, "FAIL")])
        self.head = "d" * 40
        self.pr["headRefOid"] = self.head
        dispatch.record("review-result", pr=989, head=self.head, verdict="APPROVE", reason=None)
        self.gate_ok = True
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(dispatch.run_gate.call_count, 3)
        self.assertEqual(len(self.merges()), 1)
        self.assertIn(self.head, self.merges()[0])

    def test_failed_pr_tier_is_not_retried(self):
        dispatch.run_gate.side_effect = [(True, "attempt pass"), (False, "PR failure")]
        dispatch.merge_pass_locked(False)
        dispatch.merge_pass_locked(False)
        self.assertEqual(dispatch.run_gate.call_count, 2)
        self.assertEqual(self.merges(), [])

    def test_operator_review_budget_is_per_head(self):
        self.pr["reviewRequests"] = []
        for index in range(dispatch.cfg.review_rounds + 1):
            old = str(index) * 40
            dispatch.record("review-intake", pr=989, head=old)
            dispatch.record("review-result", pr=989, head=old, verdict="REQUEST_CHANGES")
        dispatch.record("escalate", pr=989, head="0" * 40, code="review_intake")
        self.pr["headRefOid"] = "d" * 40
        dispatch.review_intake_pass(False)
        dispatch.review_external_pr.assert_called_once()
        self.assertEqual(dispatch.review_external_pr.call_args.args[2], "d" * 40)
        self.assertFalse(any(cmd[:3] == ["gh", "issue", "create"] for cmd in self.commands))

    def test_operator_same_head_review_cap_still_blocks(self):
        self.pr["reviewRequests"] = []
        self.pr["headRefOid"] = "d" * 40
        for _ in range(dispatch.cfg.review_rounds + 1):
            dispatch.record("review-intake", pr=989, head=self.pr["headRefOid"])

        def command(args, **kwargs):
            if args[:3] == ["gh", "issue", "create"]:
                self.commands.append(args)
                return subprocess.CompletedProcess(args, 0, "https://github.com/acme/widgets/issues/99\n", "")
            return self.command(args, **kwargs)

        dispatch.run.side_effect = command
        dispatch.review_intake_pass(False)
        dispatch.review_intake_pass(False)
        dispatch.review_external_pr.assert_not_called()
        self.assertEqual(sum(cmd[:3] == ["gh", "issue", "create"] for cmd in self.commands), 1)

    def test_skipped_ci_does_not_block_passing_head(self):
        self.approve()
        dispatch.pr_checks.return_value = [{"name": "ci", "bucket": "pass"},
                                          {"name": "optional", "bucket": "skipping"}]
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)

    def test_skipped_ci_alone_or_with_bad_checks_does_not_land(self):
        self.approve()
        for bucket in ("skipping", "fail", "pending", "cancel", "infra", "unknown"):
            with self.subTest(bucket=bucket):
                dispatch.pr_checks.return_value = [{"name": "ci", "bucket": bucket},
                                                  {"name": "optional", "bucket": "skipping"}]
                dispatch.merge_pass_locked(False)
                self.assertEqual(self.merges(), [])

    def test_operator_config_requires_exact_head_eval_keep(self):
        dispatch.cfg.eval_schedule = True
        self.pr["files"] = [{"path": ".factory.toml"}]
        self.pr["labels"].append({"name": "factory-protected-override"})
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        dispatch.record("eval-summary", candidate="d" * 40, status="completed", verdict="keep")
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        dispatch.record("eval-summary", candidate=self.head, status="completed", verdict="keep")
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)

    def test_operator_eval_revert_blocks_prior_keep(self):
        dispatch.cfg.eval_schedule = True
        self.pr["files"] = [{"path": "factory/dispatch.py"}]
        self.approve()
        dispatch.record("eval-summary", candidate=self.head, status="completed", verdict="keep")
        dispatch.record("eval-summary", candidate=self.head, status="completed", verdict="revert")
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])

    def test_operator_unrelated_change_needs_no_eval(self):
        dispatch.cfg.eval_schedule = True
        self.pr["files"] = [{"path": "notes.txt"}]
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)

    def test_unknown_fork_status_never_runs_operator_gate(self):
        self.pr.pop("isCrossRepository")
        dispatch.merge_pass_locked(False)
        dispatch.run_gate.assert_not_called()
        self.assertEqual(self.merges(), [])

    def test_new_head_does_not_exhaust_old_review_rounds(self):
        self.pr["reviewRequests"] = []
        for _ in range(dispatch.cfg.review_rounds + 1):
            dispatch.record("review-intake", pr=989, head=self.head)
        self.pr["headRefOid"] = "d" * 40
        dispatch.review_intake_pass(False)
        dispatch.review_external_pr.assert_called_once()
        self.assertEqual(dispatch.review_external_pr.call_args.args[2], "d" * 40)

    def test_operator_eval_missing_file_evidence_refuses_merge(self):
        dispatch.cfg.eval_schedule = True
        self.pr.pop("files")
        self.approve()
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])

    def test_passing_ci_does_not_hide_blocking_checks(self):
        self.approve()
        for bucket in ("fail", "pending", "cancel", "infra", "unknown"):
            with self.subTest(bucket=bucket):
                dispatch.pr_checks.return_value = [{"name": "ci", "bucket": "pass"},
                                                  {"name": "other", "bucket": bucket}]
                dispatch.merge_pass_locked(False)
                self.assertEqual(self.merges(), [])
