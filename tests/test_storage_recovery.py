"""Storage exhaustion defers orchestration without producing ticket failures."""
from __future__ import annotations

import errno
import itertools
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_risk_merge as risk_tests

from factory import config, dispatch, learn, lifecycle, manage, runner
from tests.test_refresh_conflict import FakeGitHub, build_fork, git


class StorageRecoveryTest(unittest.TestCase):
    patch = risk_tests.HighPipelineBoundaryTest.patch
    github = risk_tests.HighPipelineBoundaryTest.github
    command_result = risk_tests.HighPipelineBoundaryTest.command_result
    work = risk_tests.HighPipelineBoundaryTest.work

    def setUp(self):
        risk_tests.HighPipelineBoundaryTest.setUp(self)
        self.patch(runner, "preflight", return_value=None)
        self.stack.enter_context(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))

    def storage_error(self):
        return getattr(runner, "RunnerStorageLow", RuntimeError)(
            "OSError: [Errno 28] No space left on device"
        )

    def events(self, name):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == name]

    def assert_requeued(self):
        self.escalate.assert_not_called()
        commands = [call.args[0] for call in self.command.call_args_list]
        self.assertTrue(any(command[:3] == ["gh", "issue", "edit"]
                            and "--remove-assignee" in command for command in commands))
        self.assertFalse(any(flag == "--add-label" and label == config.LABEL_HUMAN
                             for command in commands
                             for flag, label in itertools.pairwise(command)))
        self.assertEqual(self.events("review-rework"), [])
        self.assertEqual(self.events("risk-requeue"), [])

    def test_exit_75_raises_before_any_product_gate_decision_or_report_write(self):
        def command(args, **kwargs):
            if "gate" in args:
                return subprocess.CompletedProcess(args, 75, "", "runner_storage_low: ENOSPC")
            return self.command_result(args, **kwargs)

        self.command.side_effect = command
        decision = self.patch(dispatch, "_record_gate_decision")
        with self.assertRaisesRegex(RuntimeError, "runner_storage_low|ENOSPC") as caught:
            dispatch.run_gate(self.wt, 7)
        self.assertIs(type(caught.exception), runner.RunnerStorageLow)
        decision.assert_not_called()
        self.assertFalse((self.wt / ".factory" / "gate-report-7.md").exists())

    def test_preclaim_storage_failure_does_not_release_an_unowned_ticket(self):
        for seam in ("journal_enter", "preflight"):
            with self.subTest(seam=seam):
                target, method = (
                    (lifecycle.Execution, "_append") if seam == "journal_enter"
                    else (runner, "preflight")
                )
                with mock.patch.object(target, method, side_effect=OSError(errno.ENOSPC, "full")):
                    dispatch.process_ticket(self.issue, 1, False, forced=True)
                commands = [call.args[0] for call in self.command.call_args_list]
                self.assertFalse(any("--remove-assignee" in command for command in commands))
                self.escalate.assert_not_called()
                self.assertEqual(self.events("attempt"), [])

    def test_gate_timeout_keeps_storage_output_out_of_product_decisions(self):
        def command(args, **kwargs):
            if "gate" in args:
                raise subprocess.TimeoutExpired(
                    args, 1, output=b"", stderr=b"OSError: [Errno 28] No space left on device",
                )
            return self.command_result(args, **kwargs)

        self.command.side_effect = command
        decision = self.patch(dispatch, "_record_gate_decision")
        with self.assertRaises(runner.RunnerStorageLow):
            dispatch.run_gate(self.wt, 7, timeout=1)
        decision.assert_not_called()

    def test_gate_timeout_reads_stdout_but_preserves_an_ordinary_timeout(self):
        for output, expected in (
            ("OSError: [Errno 28] No space left on device", runner.RunnerStorageLow),
            ("check still running", subprocess.TimeoutExpired),
        ):
            with self.subTest(output=output):
                timeout = subprocess.TimeoutExpired(["gate"], 1, output=output, stderr="")

                def command(args, _timeout=timeout, **kwargs):
                    if "gate" in args:
                        raise _timeout
                    return self.command_result(args, **kwargs)

                self.command.side_effect = command
                with self.assertRaises(expected) as caught:
                    dispatch.run_gate(self.wt, 7, timeout=1)
                if expected is subprocess.TimeoutExpired:
                    self.assertIs(caught.exception, timeout)

    def test_worker_gate_runner_storage_low_requeues_without_attempt_or_escalation(self):
        self.worker.side_effect = self.storage_error()
        dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assert_requeued()
        self.assertEqual(self.events("attempt"), [])
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")

    def test_requeue_survives_full_journal_and_runs_outside_child_lifecycle(self):
        exhausted = False
        real_append = lifecycle.Execution._append
        real_record = dispatch.record
        released_contexts = []

        def work(*args, **kwargs):
            nonlocal exhausted
            exhausted = True
            raise self.storage_error()

        def append(execution, rows):
            if exhausted:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_append(execution, rows)

        def record(*args, **kwargs):
            if exhausted:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_record(*args, **kwargs)

        def command(args, **kwargs):
            if "--remove-assignee" in args:
                released_contexts.append(lifecycle.current())
                if lifecycle.current() is not None:
                    raise OSError(errno.ENOSPC, "child lifecycle cannot write")
            return self.command_result(args, **kwargs)

        self.worker.side_effect = work
        self.command.side_effect = command
        self.patch(dispatch, "record", side_effect=record)
        self.patch(lifecycle.Execution, "_append", new=append)
        dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assert_requeued()
        self.assertEqual(released_contexts, [None])

    def test_nonstorage_restore_errors_keep_their_original_classification(self):
        for error in (
            OSError(errno.EIO, "I/O error"),
            subprocess.CalledProcessError(128, ["git", "update-ref"], stderr="permission denied"),
        ):
            with self.subTest(error=error), \
                    mock.patch.object(dispatch, "record") as record:
                with self.assertRaises(type(error)) as caught:
                    dispatch.defer_runner_storage(
                        7, self.storage_error(), restore=mock.Mock(side_effect=error),
                    )
                self.assertIs(caught.exception, error)
                record.assert_not_called()

    def test_local_enospc_requeues_before_dispatcher_error_escalation(self):
        self.worker.side_effect = OSError(errno.ENOSPC, "No space left on device")
        dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assert_requeued()
        self.assertEqual(self.events("attempt"), [])

    def test_high_pr_storage_is_not_disagreement_or_review_rework(self):
        self.patch(dispatch, "run_gate", side_effect=self.storage_error())
        reviewer = self.patch(dispatch, "review")
        dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assert_requeued()
        reviewer.assert_not_called()
        self.assertEqual(self.events("risk-check"), [])

    def test_manager_fix_storage_requeues_without_failed_fix_outcome(self):
        self.issue["labels"] = [{"name": config.LABEL_HUMAN}]
        packet = self.root / "packet.md"
        packet.write_text("repair")
        self.worker.side_effect = self.storage_error()
        manage.apply_fix(7, self.issue, {"worker": "default", "guidance": "repair"}, packet)
        self.assert_requeued()
        commands = [call.args[0] for call in self.command.call_args_list]
        self.assertTrue(any("--remove-label" in command and config.LABEL_HUMAN in command
                            and "--add-label" in command and config.LABEL_AGENT in command
                            for command in commands))
        self.assertFalse(any(row.get("chosen") == "FIX_FAILED" for row in self.events("decision")))

    def test_sync_storage_defers_without_filing_a_failed_product_ticket(self):
        self.patch(dispatch, "UPSTREAM", new="upstream")
        self.patch(dispatch, "open_sync_issue", return_value=None)
        self.patch(dispatch, "merge_upstream_rev", return_value=subprocess.CompletedProcess([], 0, "", ""))
        self.patch(dispatch, "run_gate", side_effect=self.storage_error())
        publish = self.patch(dispatch, "sync_issue")

        def command(args, **kwargs):
            if args[:2] == ["git", "merge-base"]:
                return subprocess.CompletedProcess(args, 1, "", "")
            return self.command_result(args, **kwargs)

        self.command.side_effect = command
        dispatch.sync_pass(False)
        publish.assert_not_called()
        self.assertEqual(self.events("attempt"), [])
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")

    def test_learn_chore_storage_does_not_publish_or_reject_candidate(self):
        self.patch(dispatch, "run_gate", side_effect=self.storage_error())
        publish = self.patch(dispatch, "push_and_pr")
        with self.assertRaisesRegex(RuntimeError, "No space left on device"):
            learn.chore_pr(self.cfg, "agent/lessons-storage", lambda wt: ["lesson"], "lesson", "body")
        publish.assert_not_called()
        self.assertEqual(self.events("gate"), [])
        self.assertEqual(self.events("learn-candidate-review"), [])
        self.assertEqual(self.events("escalate"), [])

    def test_learn_run_defers_without_claiming_a_pr_was_published(self):
        self.cfg.manager = ["manager"]
        self.patch(learn, "evidence", return_value=([7], "evidence"))
        self.patch(learn, "propose", return_value=(["lesson"], None))
        self.patch(learn, "lessons_content", return_value="lesson")
        self.patch(learn, "chore_pr", side_effect=self.storage_error())
        decision = self.patch(learn, "record_learn_decision")
        with mock.patch("builtins.print") as output:
            result = learn.run(self.cfg, evaluate=False)
        self.assertIsNone(result)
        self.assertFalse(any("opened a" in str(call) for call in output.call_args_list))
        self.assertEqual(self.events("learn"), [])
        self.assertEqual(self.events("learn-candidate-review"), [])
        decision.assert_not_called()
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")

    def test_learn_promotion_storage_does_not_permanently_block_the_head(self):
        branch = "agent/lessons-storage"
        pr = {**self.pr, "headRefName": branch}
        events = [{"event": "review-result", "pr": 70, "head": risk_tests.HEAD, "verdict": "APPROVE"}]
        self.patch(learn, "_gate_pr_head", side_effect=self.storage_error())
        learn.promote(self.cfg, pr, events, False)
        self.assertEqual(self.events("promotion-blocked"), [])
        self.assertFalse(any(call.args[0][:3] == ["gh", "pr", "merge"]
                             for call in self.command.call_args_list))


class RefreshStorageRecoveryTest(unittest.TestCase):
    def test_refresh_restores_live_remote_head_before_requeue(self):
        with tempfile.TemporaryDirectory() as directory:
            root, origin = build_fork(Path(directory))
            git(origin, "checkout", "-qb", "agent/9")
            (origin / "agent.txt").write_text("agent\n")
            git(origin, "add", "-A")
            git(origin, "commit", "-qm", "agent")
            git(origin, "checkout", "-q", "main")
            (origin / "main.txt").write_text("main\n")
            git(origin, "add", "-A")
            git(origin, "commit", "-qm", "main")
            dispatch.configure(config.Config(root, "acme/widgets"))
            github = FakeGitHub(origin, dispatch.run)
            remote_head = github.head()
            restored_at_release = []
            failed_head = []

            def gate(*args, **kwargs):
                failed_head.append(git(args[0], "rev-parse", "HEAD"))
                raise getattr(runner, "RunnerStorageLow", RuntimeError)("ENOSPC")

            def command(args, **kwargs):
                if "--remove-assignee" in args:
                    restored_at_release.append(git(root / ".factory" / "wt-9", "rev-parse", "HEAD"))
                return github.run(args, **kwargs)

            with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                    mock.patch.multiple(dispatch, gh_json=github.gh_json, run=command), \
                    mock.patch.object(dispatch, "run_gate", side_effect=gate):
                self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
            self.assertNotEqual(failed_head, [remote_head])
            self.assertEqual(restored_at_release, [remote_head])
            self.assertEqual(github.head(), remote_head)
            self.assertEqual(github.assignees, [])
            self.assertIn(config.LABEL_AGENT, github.issue_labels)
            self.assertNotIn(config.LABEL_HUMAN, github.issue_labels)
            self.assertNotIn(config.LABEL_APPROVED, github.pr_labels)
            rows = lifecycle.read_events(dispatch.EVENTS)
            self.assertFalse(any(row.get("event") in {"escalate", "gate-requeue", "risk-requeue"}
                                 for row in rows))

    def test_persistent_storage_failure_during_restore_still_releases_claim(self):
        for operation in ("update-ref", "fetch", "reset"):
            for local_error in (False, True):
                with self.subTest(operation=operation, local_error=local_error), \
                        tempfile.TemporaryDirectory() as directory:
                    root, origin = build_fork(Path(directory))
                    git(origin, "checkout", "-qb", "agent/9")
                    (origin / "agent.txt").write_text("agent\n")
                    git(origin, "add", "-A")
                    git(origin, "commit", "-qm", "agent")
                    git(origin, "checkout", "-q", "main")
                    (origin / "main.txt").write_text("main\n")
                    git(origin, "add", "-A")
                    git(origin, "commit", "-qm", "main")
                    dispatch.configure(config.Config(root, "acme/widgets"))
                    github = FakeGitHub(origin, dispatch.run)
                    remote_head = github.head()
                    failed_head = []
                    restore_attempts = []
                    release_contexts = []

                    def gate(wt, *args, _heads=failed_head, **kwargs):
                        _heads.append(git(wt, "rev-parse", "HEAD"))
                        raise runner.RunnerStorageLow("ENOSPC")

                    def command(args, _operation=operation, _local_error=local_error,
                                _heads=failed_head, _attempts=restore_attempts,
                                _contexts=release_contexts, _github=github, **kwargs):
                        if _heads and args[:2] == ["git", _operation]:
                            _attempts.append(args)
                            if _local_error:
                                raise OSError(errno.ENOSPC, "No space left on device")
                            raise subprocess.CalledProcessError(
                                128, args, stderr="fatal: No space left on device",
                            )
                        if "--remove-assignee" in args:
                            _contexts.append(lifecycle.current())
                        return _github.run(args, **kwargs)

                    with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                            mock.patch.multiple(dispatch, gh_json=github.gh_json, run=command), \
                            mock.patch.object(dispatch, "run_gate", side_effect=gate), \
                            mock.patch.object(dispatch, "record", side_effect=OSError(
                                errno.ENOSPC, "journal remains full",
                            )):
                        self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
                    self.assertEqual(len(restore_attempts), 1)
                    self.assertEqual(release_contexts, [None])
                    self.assertEqual(github.assignees, [])
                    self.assertIn(config.LABEL_AGENT, github.issue_labels)
                    self.assertNotIn(config.LABEL_HUMAN, github.issue_labels)
                    self.assertNotIn(config.LABEL_APPROVED, github.pr_labels)
                    self.assertEqual(github.head(), remote_head)
                    wt = root / ".factory" / "wt-9"
                    self.assertNotEqual(failed_head, [remote_head])
                    self.assertEqual(git(wt, "rev-parse", "HEAD"), failed_head[0])
                    if operation != "update-ref":
                        evidence = f"refs/factory-evidence/9-refreshed-{failed_head[0][:12]}"
                        self.assertEqual(git(wt, "rev-parse", evidence), failed_head[0])


if __name__ == "__main__":
    unittest.main()
