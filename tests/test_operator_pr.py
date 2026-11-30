from __future__ import annotations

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
