"""Manager FIX storage recovery must distinguish completed transitions from intent."""
from __future__ import annotations

import errno
import os
import subprocess
import unittest
from unittest import mock

from factory import config, dispatch, lifecycle, manage, results, runner
from tests import test_risk_merge as risk_tests

_REAL_ESCALATE = dispatch.escalate
_REAL_RETAIN_HANDOFF = dispatch.retain_handoff


class ManagerFixTerminalStorageTest(unittest.TestCase):
    patch = risk_tests.HighPipelineBoundaryTest.patch
    github = risk_tests.HighPipelineBoundaryTest.github
    command_result = risk_tests.HighPipelineBoundaryTest.command_result
    work = risk_tests.HighPipelineBoundaryTest.work
    reviews = risk_tests.HighPipelineBoundaryTest.reviews

    def setUp(self):
        risk_tests.HighPipelineBoundaryTest.setUp(self)
        self.stack.enter_context(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.patch(dispatch, "run_gate", return_value=(True, "- mutation: PASS\n"))
        self.escalate.side_effect = _REAL_ESCALATE
        self.command.side_effect = self.update_github
        self.pr["labels"] = []
        self.issue["assignees"] = [{"login": "factory-bot"}]
        self.packet = self.root / "packet.md"
        self.packet.write_text("repair the retained PR")

    def update_github(self, args, **kwargs):
        if args[:3] == ["gh", "issue", "edit"]:
            labels = {label["name"] for label in self.issue["labels"]}
            if "--add-label" in args:
                labels.add(args[args.index("--add-label") + 1])
            if "--remove-label" in args:
                labels.discard(args[args.index("--remove-label") + 1])
            self.issue["labels"] = [{"name": label} for label in sorted(labels)]
            if "--remove-assignee" in args:
                self.issue["assignees"] = []
        elif args[:3] == ["gh", "pr", "edit"] and "--add-label" in args:
            self.pr["labels"].append({"name": args[args.index("--add-label") + 1]})
        if args[:3] == ["gh", "issue", "comment"]:
            return subprocess.CompletedProcess(
                args, 0, "https://github.com/acme/widgets/issues/7#issuecomment-123\n", "",
            )
        return self.command_result(args, **kwargs)

    def apply_fix(self):
        with lifecycle.scope(dispatch.EVENTS, "manager", ticket=7) as execution:
            manage.apply_fix(7, self.issue, {"worker": "default", "guidance": "repair"}, self.packet)
        return execution

    def events(self, name):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == name]

    def assert_no_storage_requeue(self):
        self.assertFalse(any(
            flag == "--add-label" and label == config.LABEL_AGENT
            for call in self.command.call_args_list
            for flag, label in zip(call.args[0], call.args[0][1:])
        ))

    def test_completed_approval_survives_retention_journal_enospc(self):
        self.reviews(("APPROVE", "APPROVE"))
        self.patch(dispatch, "retain_handoff", side_effect=_REAL_RETAIN_HANDOFF)
        self.patch(results, "retain", return_value={"status": "retained", "cleanup_safe": True})
        append = lifecycle.append
        failures = []

        def full_retention(path, row):
            if row.get("event") == "result-retention":
                failures.append(row)
                raise OSError(errno.ENOSPC, "No space left on device")
            return append(path, row)

        with mock.patch.object(lifecycle, "append", side_effect=full_retention):
            execution = self.apply_fix()
        self.assertEqual(len(failures), 1)
        self.assertEqual(len(self.events("approved")), 1)
        self.assertIn({"name": config.LABEL_APPROVED}, self.pr["labels"])
        self.assertEqual(self.issue["assignees"], [{"login": "factory-bot"}])
        self.assert_no_storage_requeue()
        self.assertEqual(execution.outcome, "approved")
        self.escalate.assert_not_called()

    def test_completed_escalation_survives_comment_receipt_enospc(self):
        self.worker.side_effect = lambda *args, **kwargs: (False, "- test: FAIL\n", None, risk_tests.HEAD)
        append = lifecycle.append
        failures = []

        def full_receipt(path, row):
            if row.get("event") == "comment" and row.get("kind") == "escalation":
                failures.append(row)
                raise OSError(errno.ENOSPC, "No space left on device")
            return append(path, row)

        with mock.patch.object(lifecycle, "append", side_effect=full_receipt):
            execution = self.apply_fix()
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.events("escalate")[-1]["code"], "gate_failed")
        self.assertEqual(self.issue["labels"], [{"name": config.LABEL_HUMAN}])
        self.assertEqual(self.issue["assignees"], [])
        self.assert_no_storage_requeue()
        self.assertEqual(execution.outcome, "project_escalation")

    def test_unfinished_worker_storage_failure_requeues_human_ticket(self):
        for error in (OSError(errno.ENOSPC, "No space left on device"), runner.RunnerStorageLow("ENOSPC")):
            with self.subTest(error=type(error).__name__):
                self.issue["labels"] = [{"name": config.LABEL_HUMAN}]
                self.issue["assignees"] = [{"login": "factory-bot"}]
                self.worker.side_effect = error
                execution = self.apply_fix()
                self.assertEqual(self.issue["labels"], [{"name": config.LABEL_AGENT}])
                self.assertEqual(self.issue["assignees"], [])
                self.assertEqual(execution.outcome, "mechanism_failure")
                self.assertFalse(any(row.get("chosen") == "FIX_FAILED" for row in self.events("decision")))
                self.escalate.assert_not_called()

    def test_escalation_intent_without_completed_transition_still_requeues(self):
        self.worker.side_effect = lambda *args, **kwargs: (False, "- test: FAIL\n", None, risk_tests.HEAD)
        for seam in ("escalation_journal", "human_transition"):
            with self.subTest(seam=seam):
                self.issue["labels"] = [{"name": config.LABEL_AGENT}]
                self.issue["assignees"] = [{"login": "factory-bot"}]
                append = lifecycle.append
                failures = []

                def full_journal(path, row, _seam=seam, _failures=failures, _append=append):
                    if _seam == "escalation_journal" and row.get("event") == "escalate":
                        _failures.append(row)
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return _append(path, row)

                def full_transition(args, _seam=seam, _failures=failures, **kwargs):
                    if _seam == "human_transition" and "--add-label" in args and args[args.index("--add-label") + 1] == config.LABEL_HUMAN:
                        _failures.append(args)
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return self.update_github(args, **kwargs)

                self.command.side_effect = full_transition
                with mock.patch.object(lifecycle, "append", side_effect=full_journal):
                    execution = self.apply_fix()
                self.assertEqual(len(failures), 1)
                self.assertEqual(self.issue["labels"], [{"name": config.LABEL_AGENT}])
                self.assertEqual(self.issue["assignees"], [])
                self.assertEqual(execution.outcome, "mechanism_failure")
