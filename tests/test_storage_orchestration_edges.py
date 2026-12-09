"""Consumer boundaries for storage recovery and ordinary orchestration errors."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
import unittest
from enum import IntEnum
from pathlib import Path
from unittest import mock

import test_storage_recovery as storage_tests

from factory import config, dispatch, learn, lifecycle, runner
from tests.test_refresh_conflict import FakeGitHub, build_fork, git


class StorageOrchestrationEdgesTest(unittest.TestCase):
    patch = storage_tests.StorageRecoveryTest.patch
    github = storage_tests.StorageRecoveryTest.github
    command_result = storage_tests.StorageRecoveryTest.command_result
    work = storage_tests.StorageRecoveryTest.work
    setUp = storage_tests.StorageRecoveryTest.setUp
    storage_error = storage_tests.StorageRecoveryTest.storage_error
    events = storage_tests.StorageRecoveryTest.events

    def test_recovery_public_keywords_release_the_claim(self):
        dispatch.defer_runner_storage(n=7, error=self.storage_error())
        with dispatch.runner_storage_recovery(n=7):
            raise OSError(errno.ENOSPC, "full")
        releases = [call for call in self.command.call_args_list
                    if "--remove-assignee" in call.args[0]]
        self.assertEqual(len(releases), 2)
        self.assertTrue(all(call.kwargs["check"] for call in releases))
        self.assertEqual([row["ticket"] for row in self.events("runner-infra")], [7, 7])

    def test_gate_nonzero_subprocess_reaches_storage_classification(self):
        def command(args, **kwargs):
            if "gate" in args:
                return subprocess.run(
                    [sys.executable, "-c", "import sys; sys.stderr.write('disk full'); sys.exit(75)"],
                    check=kwargs.get("check", True), capture_output=True, text=True,
                )
            return self.command_result(args, **kwargs)

        self.command.side_effect = command
        with self.assertRaises(runner.RunnerStorageLow) as caught:
            dispatch.run_gate(self.wt, 7)
        self.assertEqual(str(caught.exception), "disk full")
        self.assertFalse((self.wt / ".factory" / "gate-report-7.md").exists())

    def test_curate_patch_write_storage_failure_is_deferred(self):
        self.cfg.manager = ["manager"]
        self.patch(learn, "evidence", return_value=([7], "evidence"))
        self.patch(learn, "propose", return_value=([], "diff"))
        self.patch(learn, "evaluate_candidates", return_value={
            "curate": {"status": "kept", "reason": ""},
        })
        self.patch(learn, "lessons_content", return_value="")
        write_text = Path.write_text
        failed_paths = []

        def write(path, *args, **kwargs):
            if path.suffix == ".patch":
                failed_paths.append(path)
                raise OSError(errno.ENOSPC, "curate patch full")
            return write_text(path, *args, **kwargs)

        publish = self.patch(dispatch, "push_and_pr")
        with mock.patch.object(Path, "write_text", new=write), mock.patch("builtins.print"):
            self.assertIsNone(learn.run(self.cfg, evaluate=True))
        self.assertEqual(len(failed_paths), 1)
        publish.assert_not_called()
        self.assertEqual(self.events("learn"), [])
        self.assertEqual(self.events("gate"), [])
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")

    def test_promotion_raw_storage_failure_in_refresh_does_not_block_head(self):
        branch = "agent/lessons-storage"
        pr = {**self.pr, "headRefName": branch}
        events = [
            {"event": "review-result", "pr": 70, "head": pr["headRefOid"], "verdict": "APPROVE"},
            {"event": "gate", "branch": branch, "head": pr["headRefOid"], "gate": "PASS"},
        ]
        for trigger in ("behind", "strict_base"):
            with self.subTest(trigger=trigger):
                self.command.reset_mock()
                fetches = []

                def github(args, _trigger=trigger):
                    if args[0] == "api" and "/compare/" in args[1]:
                        return {"behind_by": int(_trigger == "behind"), "files": []}
                    return self.github(args)

                def command(args, _fetches=fetches, **kwargs):
                    if args[:3] == ["gh", "pr", "merge"]:
                        raise subprocess.CalledProcessError(1, args, stderr="head not up to date")
                    if args[:3] == ["git", "fetch", "origin"]:
                        _fetches.append(args)
                        raise OSError(errno.ENOSPC, "refresh fetch full")
                    return self.command_result(args, **kwargs)

                self.command.side_effect = command
                with mock.patch.object(dispatch, "gh_json", side_effect=github):
                    self.assertIsNone(learn.promote(self.cfg, pr, events, False))
                self.assertEqual(len(fetches), 1)
                self.assertEqual(self.events("promotion-blocked"), [])
                self.assertEqual(self.events("approved"), [])
                self.assertEqual(self.events("merged"), [])
                self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")
                self.assertFalse(any(call.args[0][:2] == ["git", "push"]
                                     for call in self.command.call_args_list))

    def test_restore_preserves_nonstorage_errors_on_both_sides_of_enospc(self):
        for number in (errno.EIO, errno.ENOTEMPTY):
            with self.subTest(errno=number):
                error = OSError(number, "restore failed")
                with mock.patch.object(dispatch, "record") as record, \
                        mock.patch.object(dispatch, "unclaim") as release:
                    with self.assertRaises(OSError) as caught:
                        dispatch.defer_runner_storage(7, self.storage_error(),
                                                      restore=mock.Mock(side_effect=error))
                    self.assertIs(caught.exception, error)
                    record.assert_not_called()
                    release.assert_not_called()

    def test_value_equal_storage_errno_recovers_at_each_boundary(self):
        class NativeErrno(IntEnum):
            ENOSPC = errno.ENOSPC

        for boundary in ("restore", "journal", "worker"):
            with self.subTest(boundary=boundary):
                error = OSError(NativeErrno.ENOSPC, "filesystem full")
                self.assertEqual(error.errno, errno.ENOSPC)
                self.assertIsNot(error.errno, errno.ENOSPC)
                self.command.reset_mock()
                with mock.patch.object(dispatch, "record", wraps=dispatch.record) as record:
                    if boundary == "restore":
                        dispatch.defer_runner_storage(
                            7, self.storage_error(), restore=mock.Mock(side_effect=error),
                        )
                    elif boundary == "journal":
                        record.side_effect = error
                        dispatch.defer_runner_storage(7, self.storage_error())
                    else:
                        self.worker.side_effect = error
                        dispatch.process_ticket(self.issue, 1, False, forced=True)
                releases = [call for call in self.command.call_args_list
                            if "--remove-assignee" in call.args[0]]
                self.assertEqual(len(releases), 1)
                self.assertTrue(releases[0].kwargs["check"])
                args = releases[0].args[0]
                self.assertLess(args.index(config.LABEL_AGENT), args.index("--remove-assignee"))
                self.escalate.assert_not_called()
                if boundary == "worker":
                    self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")
                    self.assertEqual(self.events("attempt"), [])

    def test_infrastructure_journal_keeps_zero_ticket_and_omits_unowned_ticket(self):
        for ticket in (0, None):
            with self.subTest(ticket=ticket):
                dispatch.defer_runner_storage(ticket, self.storage_error())
                row = self.events("runner-infra")[-1]
                if ticket is None:
                    self.assertNotIn("ticket", row)
                else:
                    self.assertEqual(row["ticket"], 0)
                releases = [call.args[0] for call in self.command.call_args_list
                            if "--remove-assignee" in call.args[0]]
                self.assertEqual(len(releases), int(ticket is not None))
                if releases:
                    self.assertEqual(releases[0][3], "0")
                self.command.reset_mock()

    def test_journal_only_swallows_enospc_before_claim_release(self):
        for number in (errno.EIO, errno.ENOSPC, errno.ENOTEMPTY):
            with self.subTest(errno=number):
                error = OSError(number, "journal failed")
                with mock.patch.object(dispatch, "record", side_effect=error):
                    if number == errno.ENOSPC:
                        dispatch.defer_runner_storage(7, self.storage_error())
                    else:
                        with self.assertRaises(OSError) as caught:
                            dispatch.defer_runner_storage(7, self.storage_error())
                        self.assertIs(caught.exception, error)
                releases = [call for call in self.command.call_args_list
                            if "--remove-assignee" in call.args[0]]
                self.assertEqual(len(releases), int(number == errno.ENOSPC))
                self.command.reset_mock()

    def test_checked_release_applies_labels_before_releasing_assignment(self):
        observed = []
        failure = subprocess.CalledProcessError(1, ["gh"], stderr="release refused")

        def command(args, **kwargs):
            if "--remove-assignee" in args:
                observed.append(args)
                if kwargs.get("check"):
                    raise failure
                return subprocess.CompletedProcess(args, 1, "", "release refused")
            return self.command_result(args, **kwargs)

        self.command.side_effect = command
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            dispatch.defer_runner_storage(7, self.storage_error())
        self.assertIs(caught.exception, failure)
        self.assertEqual(len(observed), 1)
        args = observed[0]
        self.assertLess(args.index(config.LABEL_HUMAN), args.index("--remove-assignee"))
        self.assertLess(args.index(config.LABEL_AGENT), args.index("--remove-assignee"))

    def test_gate_exit_boundary_and_diagnostic_payload(self):
        for code in (74, 75, 76):
            for stdout, stderr, expected in (("", "", "runner_storage_low"),
                                              ("  stdout", " stderr  ", "stdout stderr")):
                with self.subTest(code=code, output=expected):
                    def command(args, _code=code, _stdout=stdout, _stderr=stderr, **kwargs):
                        if "gate" in args:
                            return subprocess.CompletedProcess(args, _code, _stdout, _stderr)
                        return self.command_result(args, **kwargs)

                    self.command.side_effect = command
                    report = self.wt / ".factory" / "gate-report-7.md"
                    if code == 75:
                        with self.assertRaises(runner.RunnerStorageLow) as caught:
                            dispatch.run_gate(self.wt, 7)
                        self.assertEqual(str(caught.exception), expected)
                        self.assertFalse(report.exists())
                    else:
                        ok, text = dispatch.run_gate(self.wt, 7)
                        self.assertFalse(ok)
                        self.assertIn(f"exit {code}", text)
                        self.assertEqual(report.read_text(), text)

    def test_process_ticket_does_not_reclassify_nonstorage_oserrors(self):
        for number in (errno.EIO, errno.ENOTEMPTY):
            with self.subTest(errno=number):
                error = OSError(number, "worker I/O failure")
                self.worker.side_effect = error
                with self.assertRaises(OSError) as caught:
                    dispatch.process_ticket(self.issue, 1, False, forced=True)
                self.assertIs(caught.exception, error)
                self.assertEqual(self.escalate.call_args.kwargs["code"], "dispatcher_error")
                self.assertEqual(self.events("runner-infra"), [])
                self.escalate.reset_mock()

    def test_curate_gate_storage_failure_is_deferred_without_publishing(self):
        self.cfg.manager = ["manager"]
        self.patch(learn, "evidence", return_value=([7], "evidence"))
        self.patch(learn, "propose", return_value=([], "diff"))
        self.patch(learn, "lessons_content", return_value="")
        self.patch(learn, "branch_name", return_value="agent/curate-storage")
        # Keep the real curate -> chore_pr -> gate_head -> run_gate path.
        wt = self.cfg.factory / "wt-curate-storage"
        wt.mkdir()

        def command(args, **kwargs):
            if args[:3] == ["git", "status", "--porcelain"]:
                return subprocess.CompletedProcess(args, 0, " M AGENTS.md\0", "")
            if "gate" in args:
                raise OSError(errno.ENOSPC, "replay gate full")
            return self.command_result(args, **kwargs)

        self.command.side_effect = command
        publish = self.patch(dispatch, "push_and_pr")
        decision = self.patch(learn, "record_learn_decision")
        with mock.patch("builtins.print"):
            result = learn.run(self.cfg, evaluate=False)
        self.assertIsNone(result)
        publish.assert_not_called()
        decision.assert_not_called()
        self.assertEqual(self.events("learn"), [])
        self.assertEqual(self.events("gate"), [])
        self.assertEqual(self.events("learn-candidate-review"), [])
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")


class RefreshStorageEdgesTest(unittest.TestCase):
    def test_refresh_recovery_at_each_post_gate_boundary(self):
        for stage in ("protected_fixup", "rerun", "rerun_fixup", "pr_gate"):
            for local in (False, True):
                with self.subTest(stage=stage, local=local), tempfile.TemporaryDirectory() as directory:
                    root, origin = build_fork(Path(directory))
                    git(origin, "checkout", "-qb", "agent/9")
                    (origin / "agent.txt").write_text("agent\n")
                    git(origin, "add", "-A")
                    git(origin, "commit", "-qm", "agent")
                    git(origin, "checkout", "-q", "main")
                    (origin / "main.txt").write_text("main\n")
                    git(origin, "add", "-A")
                    git(origin, "commit", "-qm", "main")
                    cfg = config.Config(root, "acme/widgets")
                    dispatch.configure(cfg)
                    cfg.fixups = [["fixup"]]
                    github = FakeGitHub(origin, dispatch.run)
                    original = github.head()
                    error = (OSError(errno.ENOSPC, "full") if local
                             else runner.RunnerStorageLow("runner_storage_low"))
                    gates = ([(True, "PASS")] if stage == "pr_gate" else
                             [(False, "- protected-paths: FAIL")] if stage == "protected_fixup" else
                             [(False, "test failed"), error] if stage == "rerun" else
                             [(False, "test failed"), (False, "test failed again")])
                    with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                            mock.patch.multiple(dispatch, gh_json=github.gh_json, run=github.run), \
                            mock.patch.object(dispatch, "run_gate", side_effect=gates) as gate, \
                            mock.patch.object(dispatch, "retry_gate_fixups", side_effect=error) as fixup, \
                            mock.patch.object(dispatch, "risk_for_head", return_value=("High", [])), \
                            mock.patch.object(dispatch, "record_risk"), \
                            mock.patch.object(dispatch, "pr_gate_and_review", side_effect=error) as pr_gate, \
                            mock.patch.object(dispatch, "approve_pr") as approve:
                        self.assertIs(dispatch.refresh_pr_branch(9, 102, False), False)
                    self.assertEqual(gate.call_count, 2 if stage in {"rerun", "rerun_fixup"} else 1)
                    self.assertEqual(fixup.call_count, int(stage in {"protected_fixup", "rerun_fixup"}))
                    self.assertEqual(pr_gate.call_count, int(stage == "pr_gate"))
                    approve.assert_not_called()
                    self.assertEqual(github.assignees, [])
                    self.assertNotIn(config.LABEL_APPROVED, github.pr_labels)
                    self.assertIn(config.LABEL_AGENT, github.issue_labels)
                    rows = lifecycle.read_events(dispatch.EVENTS)
                    self.assertFalse(any(row.get("event") in {"escalate", "gate-requeue", "risk-requeue", "approved"}
                                         for row in rows))
                    if stage != "pr_gate":
                        self.assertEqual(github.head(), original)
                    self.assertEqual(git(root / ".factory" / "wt-9", "rev-parse", "HEAD"), github.head())
