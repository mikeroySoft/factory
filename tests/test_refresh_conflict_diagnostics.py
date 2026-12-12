"""#1220: a failed refresh must not send workers unnamed conflicts."""
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch
from tests import test_refresh_conflict as refresh


class RefreshConflictDiagnosticsTest(unittest.TestCase):
    setUp = refresh.RefreshConflictTest.setUp
    patched = refresh.RefreshConflictTest.patched
    events = refresh.RefreshConflictTest.events

    def command_results(self, results):
        def run(cmd, *args, check=True, **kwargs):
            result = self.github.run(cmd, *args, check=check, **kwargs)
            if tuple(cmd) in results:
                returncode, stdout, stderr = results[tuple(cmd)]
                result = subprocess.CompletedProcess(
                    cmd, returncode, result.stdout if stdout is None else stdout, stderr,
                )
                if check:
                    result.check_returncode()
            return result
        return run

    def test_signal_terminated_refresh_still_reports_named_conflicts(self):
        run = self.command_results({("git", "rebase", "origin/main"): (-15, None, "terminated")})
        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=run), \
                mock.patch.object(dispatch, "log") as logs:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["files"], ["shared.txt"])
        self.assertEqual(self.events("escalate"), [])
        self.assertIn("conflicts in shared.txt; requeued to a worker", str(logs.call_args_list))
        self.assertIn("- `shared.txt`", dispatch.refresh_requeue_context(9))

    def test_failed_diff_command_is_captured_before_abort(self):
        run = self.command_results({
            ("git", "diff", "--name-only", "-z", "--diff-filter=U"):
                (128, "shared.txt\0", "index read failed"),
        })
        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=run), \
                mock.patch.object(dispatch, "log") as self.logs:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        packet = self.assert_escalated()
        self.assertIn("`git diff --name-only -z --diff-filter=U` (exit 128)", packet)
        self.assertIn("index read failed", packet)
        self.assertIn("rebase in progress", packet)

    def test_failed_status_command_still_escalates_with_diagnostics(self):
        run = self.command_results({
            ("git", "diff", "--name-only", "-z", "--diff-filter=U"): (0, "", ""),
            ("git", "status", "--untracked-files=no"): (128, "", "status read failed"),
        })
        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=run), \
                mock.patch.object(dispatch, "log") as self.logs:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        packet = self.assert_escalated()
        self.assertIn("`git status --untracked-files=no` (exit 128)", packet)
        self.assertIn("status read failed", packet)
        self.assertIn("CONFLICT", packet)

    def assert_escalated(self):
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(dispatch.refresh_requeue_context(9), "")
        [event] = self.events("escalate")
        self.assertEqual(event["code"], "refresh_conflict")
        self.assertIn("unmerged paths", event["reason"])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        comments = [cmd[cmd.index("--body") + 1] for cmd in self.github.calls
                    if cmd[1:3] == ["issue", "comment"]]
        self.assertTrue(comments)
        self.assertFalse(any("conflicts in:\n\n\nRun" in body for body in comments))
        self.assertFalse(any("requeued to a worker" in str(call) for call in self.logs.call_args_list))
        wt = dispatch.FACTORY / "wt-9"
        self.assertEqual(refresh.git(wt, "rev-parse", "HEAD"), self.approved_head)
        self.assertEqual(refresh.git(wt, "diff", "--name-only", "--diff-filter=U"), "")
        return Path(event["packet"]).read_text()

    def failed_path_query(self, returncode, stdout, carries_upstream=False):
        def run(cmd, *args, **kwargs):
            if cmd == ["git", "diff", "--name-only", "-z", "--diff-filter=U"]:
                return subprocess.CompletedProcess(cmd, returncode, stdout, "index read failed" if returncode else "")
            return self.github.run(cmd, *args, **kwargs)

        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=run), \
                mock.patch.object(dispatch, "log") as self.logs:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, carries_upstream))
        packet = self.assert_escalated()
        self.assertIn(f"exit {returncode}", packet)
        self.assertIn("CONFLICT", packet)
        self.assertIn("shared.txt", packet)
        if returncode:
            self.assertIn("index read failed", packet)
        else:
            self.assertIn("no unmerged paths", packet)
        return packet

    def test_empty_unmerged_paths_escalate_without_empty_brief(self):
        packet = self.failed_path_query(0, "")
        self.assertIn("rebase in progress", packet)

    def test_empty_merge_paths_escalate_without_empty_brief(self):
        packet = self.failed_path_query(0, "", carries_upstream=True)
        self.assertIn("merging", packet)

    def test_failed_unmerged_query_escalates_with_stderr(self):
        self.failed_path_query(128, "")

    def test_failed_unmerged_query_does_not_trust_partial_paths(self):
        self.failed_path_query(128, "shared.txt\0")

    def test_rerere_autoupdate_leaves_no_unmerged_paths(self):
        wt = dispatch.ensure_worktree(9)
        refresh.git(self.root, "config", "rerere.enabled", "true")
        refresh.git(self.root, "config", "rerere.autoupdate", "true")
        first = self.github.real_run(["git", "rebase", "origin/main"], cwd=wt, check=False)
        self.assertNotEqual(first.returncode, 0)
        (wt / "shared.txt").write_text("main version\nagent version\n")
        refresh.git(wt, "add", "shared.txt")
        refresh.git(wt, "-c", "core.editor=true", "rebase", "--continue")
        refresh.git(wt, "reset", "--hard", self.approved_head)
        results = {}

        def run(cmd, *args, **kwargs):
            result = self.github.run(cmd, *args, **kwargs)
            if cmd in (["git", "rebase", "origin/main"],
                       ["git", "diff", "--name-only", "-z", "--diff-filter=U"]):
                results[cmd[1]] = result
            return result

        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=run), \
                mock.patch.object(dispatch, "log") as self.logs:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        self.assertNotEqual(results["rebase"].returncode, 0)
        self.assertEqual((results["diff"].returncode, results["diff"].stdout), (0, ""))
        packet = self.assert_escalated()
        self.assertIn("Staged 'shared.txt' using previous resolution", packet)
        self.assertIn("all conflicts fixed", packet)
        self.assertIn("no unmerged paths", packet)

    def test_named_conflicts_remain_in_log_and_worker_brief(self):
        with self.patched(), mock.patch.object(dispatch, "log") as logs:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        self.assertEqual(self.events("escalate"), [])
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["files"], ["shared.txt"])
        logs.assert_any_call(
            "#9: PR #102 rebase onto main conflicts in shared.txt; requeued to a worker"
        )
        self.assertIn("conflicts in:\n\n- `shared.txt`\n", dispatch.refresh_requeue_context(9))
