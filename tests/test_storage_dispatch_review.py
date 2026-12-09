"""Storage diagnostics must not undo terminal ticket decisions or become fixup failures."""
from __future__ import annotations

import errno
import os
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from itertools import pairwise
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, runner
from tests import test_risk_merge as risk_tests

_REAL_ESCALATE = dispatch.escalate
_STORAGE_DIAGNOSTIC = "OSError: [Errno 28] No space left on device"


class TicketFinalizationStorageTest(unittest.TestCase):
    patch = risk_tests.HighPipelineBoundaryTest.patch
    github = risk_tests.HighPipelineBoundaryTest.github
    command_result = risk_tests.HighPipelineBoundaryTest.command_result
    work = risk_tests.HighPipelineBoundaryTest.work
    reviews = risk_tests.HighPipelineBoundaryTest.reviews

    def setUp(self):
        risk_tests.HighPipelineBoundaryTest.setUp(self)
        self.patch(runner, "preflight", return_value=None)
        self.stack.enter_context(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.patch(dispatch, "run_gate", return_value=(True, "- mutation: PASS\n"))
        self.escalate.side_effect = _REAL_ESCALATE
        self.command.side_effect = self.update_github
        self.pr["labels"] = []

    def update_github(self, args, **kwargs):
        if args[:3] == ["gh", "issue", "edit"]:
            labels = {label["name"] for label in self.issue["labels"]}
            if "--add-label" in args:
                labels.add(args[args.index("--add-label") + 1])
            if "--remove-label" in args:
                labels.discard(args[args.index("--remove-label") + 1])
            self.issue["labels"] = [{"name": label} for label in sorted(labels)]
            if "--add-assignee" in args:
                self.issue["assignees"] = [{"login": "factory-bot"}]
            if "--remove-assignee" in args:
                self.issue["assignees"] = []
        elif args[:3] == ["gh", "pr", "edit"] and "--add-label" in args:
            self.pr["labels"].append({"name": args[args.index("--add-label") + 1]})
        return self.command_result(args, **kwargs)

    def events(self, name):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == name]

    def finalize_with_storage_failure(self, kind):
        original_emit = lifecycle.Execution.emit
        failures = []

        def emit(execution, emitted, **fields):
            if execution.stage == "ticket" and emitted == kind:
                failures.append(emitted)
                raise OSError(errno.ENOSPC, "No space left on device")
            return original_emit(execution, emitted, **fields)

        with mock.patch.object(lifecycle.Execution, "emit", new=emit):
            dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assertEqual(failures, [kind])

    def assert_no_storage_requeue(self):
        self.assertFalse(any(
            (flag, label) == ("--remove-label", config.LABEL_HUMAN)
            for call in self.command.call_args_list for flag, label in pairwise(call.args[0])
        ))

    def test_final_storage_failure_preserves_successful_approval(self):
        self.reviews(("APPROVE", "APPROVE"))
        for kind in ("lock_released", "exit"):
            with self.subTest(kind=kind):
                self.command.reset_mock()
                self.heads.clear()
                self.pr["headRefOid"] = risk_tests.HEAD
                self.finalize_with_storage_failure(kind)
                self.assertEqual(self.events("approved")[-1]["head"], risk_tests.HEAD)
                self.assertIn(config.LABEL_APPROVED, {label["name"] for label in self.pr["labels"]})
                self.assertEqual(self.issue["assignees"], [{"login": "factory-bot"}])
                self.assert_no_storage_requeue()
                self.escalate.assert_not_called()

    def test_final_storage_failure_preserves_genuine_escalation(self):
        self.worker.side_effect = lambda *args, **kwargs: (
            False, "- protected-paths: FAIL\n", None, risk_tests.HEAD,
        )
        for kind in ("lock_released", "exit"):
            with self.subTest(kind=kind):
                self.command.reset_mock()
                self.finalize_with_storage_failure(kind)
                self.assertEqual(self.events("escalate")[-1]["code"], "protected_paths")
                self.assertEqual(self.issue["labels"], [{"name": config.LABEL_HUMAN}])
                self.assertEqual(self.issue["assignees"], [])
                self.assert_no_storage_requeue()
                self.assertEqual(self.events("approved"), [])

    def test_final_storage_failure_preserves_held_pr(self):
        self.reviews(("APPROVE", "APPROVE"))
        self.pr["labels"] = [{"name": "factory-held"}]
        for kind in ("lock_released", "exit"):
            with self.subTest(kind=kind):
                self.command.reset_mock()
                self.heads.clear()
                self.pr["headRefOid"] = risk_tests.HEAD
                self.finalize_with_storage_failure(kind)
                self.assertEqual(self.issue["labels"], [{"name": config.LABEL_AGENT}])
                self.assertEqual(self.issue["assignees"], [{"login": "factory-bot"}])
                self.assert_no_storage_requeue()
                self.assertEqual(self.events("approved"), [])
                self.escalate.assert_not_called()

    def test_final_storage_failure_preserves_manager_wait(self):
        self.reviews(("APPROVE", "APPROVE"))
        self.cfg.manager = ["manager"]
        self.cfg.manager_review = "all"
        for kind in ("lock_released", "exit"):
            with self.subTest(kind=kind):
                self.command.reset_mock()
                self.heads.clear()
                self.pr["headRefOid"] = risk_tests.HEAD
                self.finalize_with_storage_failure(kind)
                self.assertEqual(self.issue["assignees"], [{"login": "factory-bot"}])
                self.assert_no_storage_requeue()
                self.assertEqual(self.events("approved"), [])
                self.escalate.assert_not_called()

    def test_storage_failure_releases_genuinely_unfinished_claimed_work(self):
        self.worker.side_effect = OSError(errno.ENOSPC, "No space left on device")
        dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assertEqual(self.issue["labels"], [{"name": config.LABEL_AGENT}])
        self.assertEqual(self.issue["assignees"], [])
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")
        self.assertEqual(self.events("approved"), [])
        self.escalate.assert_not_called()

    def test_storage_failure_in_escalation_comment_receipt_preserves_handoff(self):
        self.worker.side_effect = lambda *args, **kwargs: (
            False, "- protected-paths: FAIL\n", None, risk_tests.HEAD,
        )
        original_append = lifecycle.append
        failed_rows = []

        def append(path, row):
            if row.get("event") == "comment" and row.get("kind") == "escalation":
                failed_rows.append(row)
                raise OSError(errno.ENOSPC, "No space left on device")
            return original_append(path, row)

        def command(args, **kwargs):
            if args[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(
                    args, 0, "https://github.com/acme/widgets/issues/7#issuecomment-123\n", "",
                )
            return self.update_github(args, **kwargs)

        self.command.side_effect = command
        with mock.patch.object(lifecycle, "append", side_effect=append):
            dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assertEqual(len(failed_rows), 1)
        self.assertEqual(self.events("escalate")[-1]["code"], "protected_paths")
        self.assertEqual(self.issue["labels"], [{"name": config.LABEL_HUMAN}])
        self.assertEqual(self.issue["assignees"], [])
        self.assert_no_storage_requeue()
        exits = [row for row in self.events("lifecycle")
                 if row.get("stage") == "ticket" and row.get("kind") == "exit"]
        self.assertEqual(exits[-1]["outcome"], "project_escalation")

    def test_final_storage_failure_preserves_dispatcher_error_handoff(self):
        self.worker.side_effect = RuntimeError("dispatcher broke")
        for kind in ("lock_released", "exit"):
            with self.subTest(kind=kind):
                self.command.reset_mock()
                context = self.assertRaisesRegex(RuntimeError, "dispatcher broke") if kind == "exit" else nullcontext()
                with context:
                    self.finalize_with_storage_failure(kind)
                self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")
                self.assertEqual(self.issue["labels"], [{"name": config.LABEL_HUMAN}])
                self.assertEqual(self.issue["assignees"], [])
                self.assert_no_storage_requeue()

    def test_storage_failure_after_completed_held_pr_does_not_reclassify_exit(self):
        self.reviews(("APPROVE", "APPROVE"))
        self.pr["labels"] = [{"name": "factory-held"}]
        original_log = dispatch.log
        failures = []

        def log(message):
            if ": done (approved at " in message:
                failures.append(message)
                raise OSError(errno.ENOSPC, "completion log full")
            return original_log(message)

        with mock.patch.object(dispatch, "log", side_effect=log):
            dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.issue["assignees"], [{"login": "factory-bot"}])
        self.assert_no_storage_requeue()
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")
        exits = [row for row in self.events("lifecycle")
                 if row.get("stage") == "ticket" and row.get("kind") == "exit"]
        self.assertEqual(exits[-1]["outcome"], "unknown")
        self.assertNotEqual(exits[-1]["reason"], "runner_storage_low")
        self.escalate.assert_not_called()

    def test_storage_before_human_transition_releases_unfinished_claim(self):
        self.worker.side_effect = lambda *args, **kwargs: (
            False, "- protected-paths: FAIL\n", None, risk_tests.HEAD,
        )
        original_unclaim = dispatch.unclaim
        failures = []

        def unclaim(n, *labels, **kwargs):
            if any(flag == "--add-label" and label == config.LABEL_HUMAN
                   for flag, label in pairwise(labels)):
                failures.append(n)
                raise OSError(errno.ENOSPC, "handoff journal full before gh edit")
            return original_unclaim(n, *labels, **kwargs)

        with mock.patch.object(dispatch, "unclaim", side_effect=unclaim):
            dispatch.process_ticket(self.issue, 1, False, forced=True)
        self.assertEqual(failures, [7])
        self.assertEqual(self.issue["assignees"], [])
        self.assertEqual(self.issue["labels"], [{"name": config.LABEL_AGENT}])
        self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")


class GateFixupStorageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.wt = Path(temporary.name)
        dispatch.configure(config.Config(self.wt, "acme/widgets"))
        dispatch.cfg.fixups = [["repair"]]
        (self.wt / ".factory").mkdir()
        self.report = self.wt / ".factory" / "gate-report-7.md"
        self.report.write_text("original failed gate report")

    def run_fixup(self, result):
        def command(argv, **kwargs):
            if argv == ["repair"]:
                if isinstance(result, Exception):
                    raise result
                return result
            if argv[:3] == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(argv, 0, risk_tests.HEAD, "")
            if argv[:2] == ["git", "status"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        with mock.patch.object(dispatch, "run", side_effect=command):
            return dispatch.retry_gate_fixups(
                self.wt, 7, "original failed gate report", risk_tests.HEAD,
            )

    def assert_storage_failure(self, result):
        with self.assertRaisesRegex(runner.RunnerStorageLow, "No space left on device") as caught:
            self.run_fixup(result)
        if isinstance(result, Exception):
            self.assertIs(caught.exception.__cause__, result)
        self.assertEqual(self.report.read_text(), "original failed gate report")

    def test_nonzero_fixup_storage_diagnostics_escape_before_report_write(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                output = {"stdout": "repair output", "stderr": "repair failed"}
                output[stream] = _STORAGE_DIAGNOSTIC
                self.assert_storage_failure(subprocess.CompletedProcess(["repair"], 1, **output))

    def test_timeout_storage_diagnostics_escape_before_report_write(self):
        for stream in ("stdout", "stderr"):
            for encode in (str, str.encode):
                with self.subTest(stream=stream, encoding=encode.__name__):
                    output = {"output": encode("repair still running"), "stderr": encode("")}
                    output["output" if stream == "stdout" else stream] = encode(_STORAGE_DIAGNOSTIC)
                    self.assert_storage_failure(subprocess.TimeoutExpired(["repair"], 1, **output))

    def test_spawn_enospc_propagates_by_value_not_integer_identity(self):
        class DistinctErrno(int):
            pass

        for number in (errno.ENOSPC, DistinctErrno(errno.ENOSPC)):
            with self.subTest(errno_type=type(number).__name__):
                error = OSError(number, "No space left on device")
                if isinstance(number, DistinctErrno):
                    self.assertIsNot(error.errno, errno.ENOSPC)
                with self.assertRaises(OSError) as caught:
                    self.run_fixup(error)
                self.assertIs(caught.exception, error)
                self.assertEqual(self.report.read_text(), "original failed gate report")

    def test_nonstorage_spawn_errors_below_and_above_enospc_remain_fixup_failures(self):
        for number in (errno.ENOSPC - 1, errno.ENOSPC + 1):
            with self.subTest(errno=number):
                ok, report, head = self.run_fixup(OSError(number, "ordinary spawn failure"))
                self.assertFalse(ok)
                self.assertEqual(head, risk_tests.HEAD)
                self.assertIn("ordinary spawn failure", report)
                self.assertEqual(self.report.read_text(), report)

    def test_ordinary_nonzero_exit_and_timeout_remain_fixup_failures(self):
        for result in (
            subprocess.CompletedProcess(["repair"], 9, "repair output", "permission denied"),
            subprocess.TimeoutExpired(["repair"], 1, output="repair still running", stderr=b""),
        ):
            with self.subTest(error_type=type(result).__name__):
                ok, report, head = self.run_fixup(result)
                self.assertFalse(ok)
                self.assertEqual(head, risk_tests.HEAD)
                self.assertIn("Mechanical fixups", report)
                self.assertIn("exit 9" if isinstance(result, subprocess.CompletedProcess)
                              else "timed out", report)
                self.assertEqual(self.report.read_text(), report)


if __name__ == "__main__":
    unittest.main()
