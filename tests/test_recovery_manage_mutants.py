"""Manager recovery defers the affected candidate, not the rest of the pass."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, manage

FIRST, SECOND = 7, 8
FIRST_PR, SECOND_PR = 17, 18
HEAD = "a" * 40


class ManagerRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(
            root, "acme/widgets", host_name="local", manager=["manager-stub", "{prompt}"]
        )
        dispatch.configure(self.cfg)
        self.cfg.factory.mkdir()
        self.foreign_tickets: set[int] = set()
        self.takeover_at: str | None = None
        self.checks: list[dict] = []
        self.issues = {
            n: {"number": n, "title": f"Ticket {n}", "body": "Scope", "labels": [], "state": "OPEN"}
            for n in (FIRST, SECOND)
        }
        now = datetime.now(UTC).isoformat()
        self.prs = {
            pr: {
                "number": pr, "headRefName": f"agent/{n}", "baseRefName": self.cfg.main,
                "isCrossRepository": False, "isDraft": False, "reviewDecision": "",
                "state": "OPEN", "headRefOid": HEAD, "updatedAt": now, "labels": [],
            }
            for n, pr in ((FIRST, FIRST_PR), (SECOND, SECOND_PR))
        }
        self.timelines: dict[int, list[dict]] = {}
        self.enterContext(mock.patch.object(dispatch, "host_claims", side_effect=self.host_claims))
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.gh_json))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.run_command))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", side_effect=self.pr_checks))
        self.enterContext(mock.patch.object(manage, "observe_pr", side_effect=self.observe_pr))

    def host_claims(self, n: int) -> list[dict]:
        if n not in self.foreign_tickets:
            return []
        now = datetime.now(UTC)
        return [{"host": "other", "created": now, "heartbeat": now}]

    def takeover(self, stage: str, n: int) -> None:
        if self.takeover_at == stage and n == FIRST:
            self.foreign_tickets.add(n)

    def gh_json(self, args: list[str]) -> dict | list:
        match args[:2]:
            case ["pr", "list"]:
                return list(self.prs.values())
            case ["pr", "view"]:
                return self.prs[int(args[2])]
            case ["issue", "list"]:
                return list(self.issues.values())
            case ["issue", "view"]:
                return self.issues[int(args[2])]
            case ["api", path] if path.endswith("/timeline"):
                return self.timelines.get(int(path.split("/")[-2]), [])
        raise AssertionError(args)

    def run_command(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        match cmd:
            case ["manager-stub", prompt]:
                n = int(Path(prompt).stem.removeprefix("manager-prompt-"))
                self.takeover("manager", n)
                stdout = "DECISION: HUMAN\nNeeds a project decision."
            case ["gh", subject, "comment", number, *_]:
                stdout = f"https://example.test/{subject}/{number}#issuecomment-100{number}"
            case ["gh", "issue", "edit", *_]:
                stdout = ""
            case _:
                raise AssertionError(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    def observe_pr(self, _pr: dict, n: int, _events: list[dict]) -> dict:
        self.takeover("observation", n)
        return {"owner": {"relation": "factory_issue"}, "items": []}

    def pr_checks(self, number: int, _head: str) -> list[dict]:
        if number == FIRST_PR:
            self.takeover("checks", FIRST)
        return self.checks

    def events(self, event: str) -> list[dict]:
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row["event"] == event]

    def assert_second_escalated_for_ci(self) -> None:
        self.assertEqual(
            [(row["ticket"], row["code"], row["reason"]) for row in self.events("escalate")],
            [(SECOND, "ci_failed", f"PR #{SECOND_PR}: CI failed (unit)")],
        )

    def seed_escalations(self) -> None:
        packet = self.cfg.factory / "packet.md"
        packet.write_text("Manager evidence")
        at = "2026-01-01T00:00:00Z"
        for n, issue in self.issues.items():
            issue["labels"] = [{"name": config.LABEL_HUMAN}]
            dispatch.record(
                "escalate", ticket=n, at=at, round=1, packet=str(packet), reason="Gate failed"
            )
            dispatch.record("comment", ticket=n, at=at, kind="escalation", round=1, comment=n)
            self.timelines[n] = [{"event": "commented", "id": n, "created_at": at}]

    def assert_only_second_managed(self, pr: int | None = None) -> None:
        self.assertEqual(
            [(row["ticket"], row.get("pr"), row["decision"]) for row in self.events("manage")],
            [(SECOND, pr, "HUMAN")],
        )

    def test_ownership_refusal_identifies_the_pr(self) -> None:
        self.foreign_tickets.add(FIRST)
        with mock.patch.object(dispatch, "log") as log:
            self.assertFalse(manage._manager_owns_ticket(n=FIRST, pr=FIRST_PR))
        log.assert_called_once_with(f"PR #{FIRST_PR}: skipped, elected claim belongs to host other")

    def test_resumed_fix_preserves_pr_identity_in_journal(self) -> None:
        pending = {
            "worker": "default", "guidance": "Repair the gate",
            "packet": str(self.cfg.factory / "packet.md"),
        }
        with mock.patch.object(manage, "apply", return_value=None):
            manage.resume_fix(n=FIRST, issue=self.issues[FIRST], pending=pending, pr=FIRST_PR, head=HEAD)

        self.assertEqual(
            [(r["ticket"], r["pr"], r["head"], r["decision"]) for r in self.events("manage-resume")],
            [(FIRST, FIRST_PR, HEAD, "FIX")],
        )

    def test_pr_watermark_records_feedback_held_for_the_fresh_attempt(self) -> None:
        late = [{"kind": "review", "evidence_id": "review-1", "source_revision": "v1"}]
        observation = {"coverage": {"reviews": {"status": "complete"}}}
        self.assertEqual(
            manage.after_watermark(
                n=FIRST, rows=[], observation=observation, late=late, head=HEAD,
                dry_run=False, pr=FIRST_PR,
            ),
            [],
        )
        self.assertEqual(
            [(r["ticket"], r["head"], r["pairs"]) for r in self.events("feedback-watermark")],
            [(FIRST, HEAD, [["review-1", "v1"]])],
        )

    def test_frontier_continues_when_first_pr_cannot_watermark(self) -> None:
        dispatch.record("generation", ticket=FIRST, generation=1, intent="resume")
        self.takeover_at = "observation"
        self.checks = [{"name": "unit", "bucket": "fail"}]

        manage.frontier_pass()

        self.assertEqual(self.events("feedback-watermark"), [])
        self.assert_second_escalated_for_ci()

    def test_frontier_continues_when_first_pr_loses_ownership_before_escalation(self) -> None:
        self.takeover_at = "checks"
        self.checks = [{"name": "unit", "bucket": "fail"}]

        manage.frontier_pass()

        self.assert_second_escalated_for_ci()

    def test_frontier_continues_when_first_pr_loses_ownership_after_manager_review(self) -> None:
        self.takeover_at = "manager"
        self.cfg.manager_review = "all"
        for n in self.issues:
            dispatch.record("attempt", ticket=n, head=HEAD, actual_head=HEAD, gate="PASS")
            dispatch.record("review", ticket=n, head=HEAD, actual_head=HEAD, accepted=True, verdict="APPROVE")

        manage.frontier_pass()

        self.assert_only_second_managed(pr=SECOND_PR)

    def test_escalation_pass_continues_when_first_ticket_is_owned_by_another_host(self) -> None:
        self.seed_escalations()
        self.foreign_tickets.add(FIRST)

        manage.escalation_pass()

        self.assert_only_second_managed()

    def test_escalation_pass_continues_when_first_ticket_loses_ownership_during_review(self) -> None:
        self.seed_escalations()
        self.takeover_at = "manager"

        manage.escalation_pass()

        self.assert_only_second_managed()
