"""Storage exhaustion defers factory work without manufacturing product evidence."""
from __future__ import annotations

import errno
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, gate, learn, lifecycle


class StorageRecovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cfg = config.Config(
            root=self.root, repo="local/storage", workers={"default": [sys.executable]},
        )
        self.cfg.factory.mkdir()
        self.events = self.cfg.factory / "events.jsonl"
        self.enterContext(mock.patch.dict("os.environ", {}, clear=False))
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=self.root, REPO=self.cfg.repo,
            FACTORY=self.cfg.factory, EVENTS=self.events, LOGS=self.cfg.factory / "logs",
            SYNC_LOG=self.cfg.factory / "upstream-sync.jsonl", UPSTREAM=None,
            MAX_ATTEMPTS=1, MAX_ACTIVE=1,
        ))
        self.enterContext(mock.patch.object(dispatch, "log"))
        self.enterContext(mock.patch.object(lifecycle, "_inherited", return_value={}))
        self.issue = {
            "number": 7, "title": "storage recovery", "state": "OPEN", "body": "",
            "comments": [], "assignees": [], "labels": [{"name": config.LABEL_AGENT}],
        }

    def completed(self, cmd, stdout="", code=0, stderr=""):
        return subprocess.CompletedProcess(cmd, code, stdout, stderr)

    def storage_error(self):
        return gate.RunnerStorageLow("OSError: [Errno 28] No space left on device")

    def test_gate_exit_75_raises_before_recording_product_failure(self):
        for report_exists in (False, True):
            with self.subTest(report_exists=report_exists):
                def run(cmd, report_exists=report_exists, **kwargs):
                    if "rev-parse" in cmd:
                        return self.completed(cmd, "head\n")
                    if report_exists:
                        (self.cfg.factory / "gate-report-7.md").write_text("partial report")
                    return self.completed(cmd, code=75, stderr="runner_storage_low")

                with mock.patch.object(dispatch, "run", side_effect=run), \
                     mock.patch.object(dispatch, "_record_gate_decision") as decision, \
                     self.assertRaises(gate.RunnerStorageLow):
                    dispatch.run_gate(self.root, 7)
                decision.assert_not_called()

    def test_completed_assertion_report_remains_product_failure(self):
        report = "- tests: FAIL\nE AssertionError: 'OSError: [Errno 28] No space left on device'\n"

        def run(cmd, **kwargs):
            if "rev-parse" in cmd:
                return self.completed(cmd, "head\n")
            (self.cfg.factory / "gate-report-7.md").write_text(report)
            return self.completed(cmd, code=1, stdout=report)

        with mock.patch.object(dispatch, "run", side_effect=run), \
             mock.patch.object(dispatch, "_record_gate_decision") as decision:
            self.assertEqual(dispatch.run_gate(self.root, 7), (False, report))
        self.assertFalse(decision.call_args.args[1])

    def test_high_pr_gate_storage_never_becomes_disagreement(self):
        self.cfg.checks = [config.Check(name="mutation", run=["true"], when="pr")]
        with mock.patch.object(dispatch, "risk_for_head", return_value=("High", [])), \
             mock.patch.object(dispatch, "_mutation_proof_opted", return_value=False), \
             mock.patch.object(dispatch, "run_gate", side_effect=self.storage_error()), \
             mock.patch.object(dispatch, "review") as review, \
             self.assertRaises(gate.RunnerStorageLow):
            dispatch.pr_gate_and_review(self.root, 7, "attempt passed", "head", {})
        review.assert_not_called()
        self.assertNotIn(7, dispatch._PENDING_RISK)

    def process_storage(self, *, full_journal=False, record_error=False):
        exhausted = False
        released = []
        append = lifecycle.Execution._append
        append_event = lifecycle.append
        real_run = dispatch.run

        def journal(execution, rows):
            if exhausted and full_journal:
                raise OSError(errno.ENOSPC, "No space left on device")
            return append(execution, rows)

        def journal_event(path, row):
            if exhausted and full_journal:
                raise OSError(errno.ENOSPC, "No space left on device")
            return append_event(path, row)

        def worker(*args, **kwargs):
            nonlocal exhausted
            exhausted = True
            if record_error:
                dispatch.record("attempt", ticket=7, gate="PASS")
            raise self.storage_error()

        def run(cmd, **kwargs):
            if "--remove-assignee" in cmd:
                # Real launch path: lifecycle.env/child journaling must not gate the gh release.
                return real_run(cmd, **kwargs)
            return self.completed(cmd, "head\n" if "rev-parse" in cmd else "")

        def child(cmd, **kwargs):
            released.append((cmd, lifecycle.current()))
            return self.completed(cmd)

        with mock.patch.object(dispatch, "gh_json", return_value=self.issue), \
             mock.patch.object(dispatch.runner, "preflight", return_value=None), \
             mock.patch.object(dispatch, "worker_missing", return_value=None), \
             mock.patch.object(dispatch, "record_worker_selection", return_value="default"), \
             mock.patch.object(dispatch, "record_claim_decision"), \
             mock.patch.object(dispatch, "admit_plan", return_value=None), \
             mock.patch.object(dispatch, "ensure_worktree", return_value=self.root), \
             mock.patch.object(dispatch, "agent_lease", return_value="head"), \
             mock.patch.object(dispatch, "sync_staged", return_value=None), \
             mock.patch.object(dispatch, "worker_round", side_effect=worker), \
             mock.patch.object(dispatch, "run", side_effect=run), \
             mock.patch.object(dispatch.subprocess, "run", side_effect=child), \
             mock.patch.object(lifecycle.Execution, "_append", journal), \
             mock.patch.object(lifecycle, "append", side_effect=journal_event), \
             mock.patch.object(dispatch, "escalate") as escalate:
            self.assertIs(dispatch.process_ticket(self.issue, 1, False), False)
        escalate.assert_not_called()
        self.assertTrue(released, "the claimed ticket must be returned to the frontier")
        self.assertIsNone(released[0][1], "release must bypass lifecycle subprocess journaling")
        self.assertIn(config.LABEL_AGENT, released[0][0])
        self.assertFalse(dispatch.lock_held(dispatch.ticket_lock(7)))

    def test_runner_storage_low_dispatch_requeues_without_gate_failure(self):
        self.process_storage()
        rows = lifecycle.read_events(self.events)
        terminal = next(row for row in rows if row.get("stage") == "ticket" and row.get("kind") == "exit")
        self.assertEqual((terminal["outcome"], terminal["reason"]), ("unknown", "runner_storage_low"))
        self.assertFalse(any(row.get("event") == "attempt" and row.get("gate") == "FAIL" for row in rows))

    def test_ticket_release_survives_record_and_lifecycle_enospc(self):
        self.process_storage(full_journal=True, record_error=True)

    def test_ticket_release_survives_cleanup_lifecycle_enospc(self):
        self.process_storage(full_journal=True)

    def test_refresh_restores_unpushed_head_before_storage_requeue(self):
        for failed_run in (1, 2):
            with self.subTest(failed_run=failed_run):
                state = {"head": "remote"}
                order = []

                def run(cmd, state=state, order=order, **kwargs):
                    if cmd[0] == "git":
                        if cmd[1] == "rebase":
                            state["head"] = "refreshed"
                        if cmd[1:3] == ["reset", "--hard"]:
                            state["head"] = "remote"
                            order.append("restore")
                        if cmd[1:3] == ["rev-parse", "HEAD"]:
                            return self.completed(cmd, state["head"])
                        if cmd[1] == "rev-parse":
                            return self.completed(cmd, "remote")
                        if cmd[1] == "merge-base":
                            return self.completed(cmd, code=1)
                    return self.completed(cmd)

                def unclaim(*args, state=state, order=order, **kwargs):
                    self.assertEqual(state["head"], "remote")
                    order.append("release")

                results = [(False, "- tests: FAIL")] * (failed_run - 1) + [self.storage_error()]
                with mock.patch.object(dispatch, "gh_json", side_effect=lambda args: {"baseRefName": "main"} if args[0] == "pr" else self.issue), \
                     mock.patch.object(dispatch, "ensure_worktree", return_value=self.root), \
                     mock.patch.object(dispatch, "sync_event", return_value=None), \
                     mock.patch.object(dispatch, "run", side_effect=run), \
                     mock.patch.object(dispatch, "run_gate", side_effect=results), \
                     mock.patch.object(dispatch, "unclaim", side_effect=unclaim), \
                     mock.patch.object(dispatch, "escalate") as escalate, \
                     mock.patch.object(dispatch, "push_agent") as push:
                    self.assertFalse(dispatch.refresh_pr_branch(7, 70, False))
                self.assertEqual(order, ["restore", "release"])
                escalate.assert_not_called()
                push.assert_not_called()

    def test_sync_storage_defers_without_opening_a_product_ticket(self):
        def run(cmd, **kwargs):
            return self.completed(cmd, "tip", code=1 if "--is-ancestor" in cmd else 0)

        with mock.patch.object(dispatch, "UPSTREAM", "upstream"), \
             mock.patch.object(dispatch, "run", side_effect=run), \
             mock.patch.object(dispatch, "open_sync_issue", return_value=None), \
             mock.patch.object(dispatch, "merge_upstream_rev", return_value=self.completed([], "")), \
             mock.patch.object(dispatch, "run_gate", side_effect=self.storage_error()), \
             mock.patch.object(dispatch, "sync_issue") as issue:
            dispatch.sync_pass(False)
        issue.assert_not_called()
        terminal = next(row for row in lifecycle.read_events(self.events) if row.get("stage") == "upstream-sync" and row.get("kind") == "exit")
        self.assertEqual((terminal["outcome"], terminal["reason"]), ("unknown", "runner_storage_low"))

    def test_learning_replay_storage_is_not_tested(self):
        case = learn.ReplayCase(7, "base", "title", (), self.issue)
        with mock.patch.object(learn, "replay_ticket", side_effect=self.storage_error()):
            result = learn.evaluate_candidates(self.cfg, [case], [learn.Candidate("lessons", "lesson")])
        self.assertEqual(result["lessons"]["status"], "not_tested")
        self.assertEqual(result["lessons"]["baseline"], [])
        self.assertIn("runner_storage_low", result["lessons"]["reason"])

    def test_learning_storage_defers_proposal_without_gate_failure(self):
        self.cfg.manager = ["manager"]
        with mock.patch.object(learn, "evidence", return_value=([7], "evidence")), \
             mock.patch.object(learn, "propose", return_value=(["lesson"], None)), \
             mock.patch.object(learn, "chore_pr", side_effect=self.storage_error()), \
             mock.patch.object(dispatch, "record") as record:
            self.assertIsNone(learn.run(self.cfg, evaluate=False))
        self.assertFalse(any(call.args[0] == "learn" for call in record.call_args_list))

    def test_learning_gate_head_does_not_journal_gate_fail_on_storage(self):
        with mock.patch.object(dispatch, "run", return_value=self.completed([], "head")), \
             mock.patch.object(dispatch, "run_gate", side_effect=self.storage_error()), \
             mock.patch.object(dispatch, "record") as record, \
             self.assertRaises(gate.RunnerStorageLow):
            learn.gate_head(self.root, "agent/lessons-test", False)
        record.assert_not_called()

    def test_learning_promotion_storage_does_not_pin_gate_or_refresh_failure(self):
        branch, head = "agent/lessons-test", "head"
        pr = {"number": 70, "headRefName": branch, "headRefOid": head, "mergeStateStatus": "BEHIND"}
        review = {"event": "review-result", "pr": 70, "head": head, "verdict": "APPROVE"}
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                events = [review] + ([] if legacy else [{"event": "gate", "branch": branch, "head": head, "gate": "PASS"}])
                with mock.patch.object(learn, "_gate_pr_head", side_effect=self.storage_error()), \
                     mock.patch.object(learn, "refresh", side_effect=self.storage_error()), \
                     mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "pass"}]), \
                     mock.patch.object(dispatch, "gh_json", return_value={"behind_by": 1}), \
                     mock.patch.object(learn, "_promotion_blocked") as blocked:
                    learn.promote(self.cfg, pr, events, False)
                blocked.assert_not_called()


class ManagerStorageRecovery(unittest.TestCase):
    setUp = StorageRecovery.setUp
    completed = StorageRecovery.completed
    storage_error = StorageRecovery.storage_error

    def test_manager_fix_storage_requeues_without_product_failure(self):
        from factory import manage

        packet = self.cfg.factory / "packet.md"
        packet.write_text("manager evidence")
        wt = self.cfg.factory / "wt-7"
        wt.mkdir()
        pr = {
            "state": "OPEN", "headRefName": "agent/7", "headRefOid": "head",
            "baseRefName": "main", "reviewDecision": "",
        }
        for stage in ("worker", "pr"):
            with self.subTest(stage=stage):
                def run(cmd, **kwargs):
                    return self.completed(cmd, "agent/7" if "--show-current" in cmd else "head")

                with mock.patch.object(dispatch, "gh_json", return_value=pr), \
                     mock.patch.object(dispatch, "run", side_effect=run), \
                     mock.patch.object(dispatch, "worker_round", side_effect=self.storage_error() if stage == "worker" else None,
                                       return_value=(True, "passed", self.root / "log", "head")), \
                     mock.patch.object(dispatch, "pr_gate_and_review", side_effect=self.storage_error()), \
                     mock.patch.object(dispatch, "push_agent"), \
                     mock.patch.object(dispatch, "record_risk"), \
                     mock.patch.object(dispatch, "unclaim") as unclaim, \
                     mock.patch.object(dispatch, "escalate") as escalate, \
                     mock.patch.object(dispatch, "record") as record:
                    manage.apply_fix(7, self.issue, {"worker": "default", "guidance": "repair"}, packet)
                unclaim.assert_called_once()
                escalate.assert_not_called()
                self.assertFalse(any(call.args[0] == "decision" for call in record.call_args_list))


if __name__ == "__main__":
    unittest.main()
