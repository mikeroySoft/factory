"""Real-git regressions for stopped refreshes and merged-main history (#992)."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch
from tests.test_refresh_conflict import FakeGitHub, build_fork, git


class RefreshFailureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root, self.origin = build_fork(Path(temp.name))
        git(self.origin, "checkout", "-qb", "agent/9")
        self.commit("shared.txt", "agent\n")
        git(self.origin, "checkout", "-q", "main")
        self.commit("shared.txt", "main\n")
        dispatch.configure(config.Config(root=self.root, repo="acme/widgets", main="main"))
        self.github = FakeGitHub(self.origin, dispatch.run)
        self.wt = dispatch.ensure_worktree(9)

    def commit(self, path, text):
        (self.origin / path).write_text(text)
        git(self.origin, "add", path)
        git(self.origin, "commit", "-qm", text.strip())

    def refresh(self, merge=False, runner=None):
        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json,
                                 run=runner or self.github.run), \
                mock.patch.object(dispatch, "ensure_worktree", return_value=self.wt), \
                mock.patch.object(dispatch, "record") as events, \
                mock.patch.object(dispatch, "record_merge_decision"), \
                mock.patch.object(dispatch, "log") as logs, \
                mock.patch.object(dispatch, "unclaim") as unclaim, \
                mock.patch.object(dispatch, "run_gate", return_value=(True, "PASS")), \
                mock.patch.object(dispatch, "record_risk"), \
                mock.patch.object(dispatch, "risk_for_head", return_value=("Low", [])), \
                mock.patch.object(dispatch, "review", return_value=("APPROVE", "approved")), \
                mock.patch.object(dispatch, "pr_comment"), \
                mock.patch.object(dispatch, "approve_pr", return_value=True):
            result = dispatch.refresh_pr_branch(9, 102, merge)
        return result, events, logs, unclaim

    def assert_failed(self, outcome, stderr):
        result, events, logs, unclaim = outcome
        self.assertFalse(result)
        failures = [c for c in events.call_args_list if c.args[0] == "refresh_failed"]
        self.assertEqual(len(failures), 1)
        self.assertIn(stderr, failures[0].kwargs["stderr"])
        self.assertFalse(any(c.args[0] == "conflict-requeue" for c in events.call_args_list))
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertTrue(any(stderr in c.args[0] for c in logs.call_args_list))
        unclaim.assert_not_called()

    def test_untracked_merge_blocker_preserves_approval(self):
        self.commit("shared.txt", "agent\n")
        self.commit("blocker.txt", "tracked on main\n")
        (self.wt / "blocker.txt").write_text("local evidence\n")
        self.assert_failed(self.refresh(merge=True), "untracked working tree files")
        self.assertEqual((self.wt / "blocker.txt").read_text(), "local evidence\n")

    def test_rerere_resolved_rebase_stop_is_not_a_conflict(self):
        # Record a resolution, then replay that exact conflict with rerere autoupdate.
        for key in ("rerere.enabled", "rerere.autoupdate"):
            git(self.wt, "config", key, "true")
        main = "origin/main"
        first = subprocess.run(["git", "rebase", main], cwd=self.wt, capture_output=True, text=True, check=False)
        self.assertNotEqual(first.returncode, 0)
        (self.wt / "shared.txt").write_text("resolved\n")
        git(self.wt, "rerere")
        git(self.wt, "rebase", "--abort")
        real = self.github.run

        def replay(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "rebase"] and "--abort" not in cmd:
                # Simulate a stopped operation from a rerere-enabled external Git invocation.
                stopped = subprocess.run(cmd, cwd=self.wt, capture_output=True, text=True, check=False)
                self.assertNotEqual(stopped.returncode, 0)
                self.assertEqual(git(self.wt, "diff", "--name-only", "--diff-filter=U"), "")
                self.assertIn("Staged 'shared.txt'", stopped.stderr)
                return stopped
            return real(cmd, *args, **kwargs)

        self.assert_failed(self.refresh(runner=replay), "Staged 'shared.txt'")

    def test_existing_main_merge_refreshes_by_merge(self):
        git(self.origin, "checkout", "-q", "agent/9")
        failed = subprocess.run(["git", "merge", "main", "--no-edit"], cwd=self.origin,
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.commit("shared.txt", "resolved\n")
        git(self.origin, "checkout", "-q", "main")
        self.commit("later.txt", "later main\n")
        git(self.wt, "fetch", "origin")
        git(self.wt, "reset", "--hard", "origin/agent/9")
        result, events, _, _ = self.refresh()
        self.assertTrue(result)
        refreshed = self.github.head()
        self.assertEqual(len(git(self.origin, "rev-list", "--parents", "-n", "1", refreshed).split()), 3)
        self.assertEqual(git(self.origin, "show", f"{refreshed}:shared.txt"), "resolved")
        self.assertFalse(any(c.args[0] == "conflict-requeue" for c in events.call_args_list))

    def test_dispatcher_git_ignores_user_rerere(self):
        for key in ("rerere.enabled", "rerere.autoupdate"):
            git(self.wt, "config", key, "true")
            result = dispatch.run(["git", "config", "--get", key], cwd=self.wt)
            self.assertEqual(result.stdout.strip(), "false")
            self.assertEqual(git(self.wt, "config", "--get", key), "true")

    def test_refresh_conflict_requests_host_retention(self):
        result, events, _, unclaim = self.refresh()
        self.assertFalse(result)
        self.assertTrue(any(c.args[0] == "conflict-requeue" for c in events.call_args_list))
        self.assertTrue(unclaim.call_args.kwargs["preserve_host"])

    def test_conflict_requeue_keeps_owned_host_pin(self):
        claim = {"host": "tank", "id": 1, "nonce": "owned"}
        dispatch.cfg.host_name = "tank"
        self.github.issue_labels.add("host:tank")
        with mock.patch.multiple(dispatch, host_claims=mock.Mock(return_value=[claim]),
                                 owned_host_claim=mock.Mock(return_value=claim),
                                 elected_host_claim=mock.Mock(return_value=claim),
                                 refresh_requeue_context=mock.Mock(return_value="context"),
                                 release_stale_claims=mock.Mock()), \
                mock.patch.object(dispatch, "delete_host_claim") as delete, \
                mock.patch.object(dispatch, "gh_json", return_value={}), \
                mock.patch.object(dispatch, "run", side_effect=self.github.run):
            dispatch.unclaim(9, "--add-label", config.LABEL_AGENT, preserve_host=True)
        delete.assert_not_called()
        self.assertIn("host:tank", self.github.issue_labels)
