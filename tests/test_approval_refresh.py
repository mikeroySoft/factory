"""Refresh reports policy waits separately from a newly earned approval."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_agent_merge_signoff as merge_fixture
from tests import test_refresh_conflict as refresh_fixture


class ApprovalRefreshTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo, origin, _, _, _ = merge_fixture.repository(Path(temp.name), "agent/9")
        self.cfg = config.Config(repo, "acme/widgets")
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.github = refresh_fixture.FakeGitHub(origin, merge_fixture.REAL_RUN)
        self.approval_reads = 0
        self.racing_hold = False
        self.drift = False
        self.head = ""
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(lifecycle.CONTEXT_ENV, None)
        for name, replacement in (
            ("gh_json", mock.Mock(side_effect=self.gh_json)),
            ("run", mock.Mock(side_effect=self.github.run)),
            ("run_gate", mock.Mock(return_value=(True, "gate ok"))),
            ("push_agent", mock.Mock(side_effect=self.push)),
            ("record_risk", mock.Mock()),
            ("risk_for_head", mock.Mock(return_value=("Low", []))),
            ("review", mock.Mock(side_effect=self.review)),
            ("pr_comment", mock.Mock()),
            ("retain_handoff", mock.Mock(return_value=True)),
            ("escalate", mock.Mock()),
            ("log", mock.Mock()),
        ):
            patcher = mock.patch.object(dispatch, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def gh_json(self, args: list[str]) -> object:
        result = self.github.gh_json(args)
        if args[:2] == ["pr", "view"] and "headRefOid" in args[-1]:
            self.approval_reads += 1
            if self.approval_reads == 2:
                if self.racing_hold:
                    self.github.pr_labels.add("factory-held")
                    result = self.github.pr()
                if self.drift:
                    result = {**result, "headRefOid": "f" * 40}
        return result

    def push(self, wt: Path, n: int, expected: str, **kwargs: object) -> str:
        self.assertEqual(self.github.head(), expected)
        merge_fixture.git(wt, "push", "origin", f"HEAD:agent/{n}")
        self.head = merge_fixture.git(wt, "rev-parse", "HEAD")
        return self.head

    def review(self, wt: Path, n: int, report: str, head: str) -> tuple[str, str]:
        dispatch.record(
            "review", ticket=n, head=head, actual_head=head,
            verdict="APPROVE", accepted=True, role="primary",
        )
        return "APPROVE", "review ok"

    def events(self, name: str) -> list[dict]:
        return [row for row in lifecycle.read_events(dispatch.EVENTS)
                if row.get("event") == name]

    def assert_wait(self, message: str) -> None:
        dispatch.log.assert_called_with(message)
        self.assertFalse(any("re-approved" in call.args[0]
                             for call in dispatch.log.call_args_list))
        dispatch.escalate.assert_not_called()
        dispatch.retain_handoff.assert_not_called()
        self.assertEqual(self.events("approved"), [])
        self.assertEqual(self.events("decision"), [])
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertNotIn(config.LABEL_HUMAN, self.github.issue_labels)

    def test_initial_hold_is_not_reapproval(self) -> None:
        self.github.pr_labels.add("factory-held")
        self.assertTrue(dispatch.refresh_pr_branch(9, 102, True))
        self.assert_wait(f"#9: held (approval skipped, factory-held) at {self.head[:12]}")
        self.assertEqual(self.approval_reads, 1)
        self.assertIn("factory-held", self.github.pr_labels)
        self.assertFalse(any("--add-label" in call for call in self.github.calls))

    def test_racing_hold_withdraws_new_label_without_escalation(self) -> None:
        self.racing_hold = True
        self.assertTrue(dispatch.refresh_pr_branch(9, 102, True))
        self.assert_wait(f"#9: held (approval skipped, factory-held) at {self.head[:12]}")
        self.assertIn(mock.call("#9: approval withdrawn (factory-held)"),
                      dispatch.log.call_args_list)
        self.assertEqual(self.approval_reads, 2)
        self.assertIn("factory-held", self.github.pr_labels)
        edits = [call for call in self.github.calls if call[1:3] == ["pr", "edit"]]
        self.assertEqual(["--add-label" in call for call in edits], [False, True, False])

    def test_manager_policy_wait_is_not_reapproval(self) -> None:
        self.cfg.manager = ["unused-manager"]
        self.cfg.manager_review = "all"
        self.assertTrue(dispatch.refresh_pr_branch(9, 102, True))
        self.assert_wait(f"#9: waiting (manager approval) at {self.head[:12]}")
        self.assertIn(mock.call(
            f"#9: gate and review passed at {self.head[:12]}; waiting for manager approval (manager.review = all)"
        ), dispatch.log.call_args_list)
        self.assertEqual(self.approval_reads, 0)

    def test_approved_refresh_records_exact_head_and_reports_reapproval(self) -> None:
        self.assertTrue(dispatch.refresh_pr_branch(9, 102, True))
        dispatch.log.assert_called_with(
            f"#9: PR #102 merged onto current main, re-gated, and re-approved at {self.head[:12]}"
        )
        dispatch.escalate.assert_not_called()
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        [approved] = self.events("approved")
        self.assertEqual(
            (approved["ticket"], approved["pr"], approved["head"],
             approved["gate_head"], approved["review_head"]),
            (9, 102, self.head, self.head, self.head),
        )
        [decision] = self.events("decision")
        self.assertEqual((decision["stage"], decision["chosen"]), ("manager", "APPROVE"))
        dispatch.retain_handoff.assert_called_once_with(9, self.head)

    def test_racing_head_drift_still_withdraws_and_escalates(self) -> None:
        self.drift = True
        self.assertFalse(dispatch.refresh_pr_branch(9, 102, True))
        dispatch.escalate.assert_called_once_with(
            9,
            "PR #102: approval evidence, head, or human review state changed before refreshed approval; `factory-approved` label removed",
            None, extra="", code="approval_drift", refreshed_head=None, evidence_ref=None,
        )
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("approved"), [])
        dispatch.retain_handoff.assert_not_called()
        self.assertFalse(any("re-approved" in call.args[0]
                             for call in dispatch.log.call_args_list))
        edits = [call for call in self.github.calls if call[1:3] == ["pr", "edit"]]
        self.assertEqual(["--add-label" in call for call in edits], [False, True, False])
