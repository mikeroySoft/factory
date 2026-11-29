"""Manager decisions retry only when a failed GitHub read preceded every write."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, gh_reads, handoff, lifecycle, manage
from tests import test_frontier

REAL_RUN = dispatch.run
H = test_frontier.H


class FrontierManagerReadRetryTest(unittest.TestCase):
    setUp = test_frontier.FrontierTest.setUp
    read = test_frontier.FrontierTest.read
    gh_json = test_frontier.FrontierTest.gh_json
    fake_run = test_frontier.FrontierTest.fake_run
    events = test_frontier.FrontierTest.events
    quiet_provider = test_frontier.FrontierTest.quiet_provider
    approved_head = test_frontier.FrontierTest.approved_head

    @staticmethod
    def failed_read(args: list[str]):
        command = ["gh", *args]
        return gh_reads.run(
            command,
            lambda: subprocess.CompletedProcess(command, 1, "", "connection refused"),
        )

    @staticmethod
    def probe_result() -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 0, json.dumps({"resources": {
            name: {"remaining": 5000, "reset": 4102444800}
            for name in ("core", "graphql")
        }}), "")

    def run_passes(self, query, count: int = 2) -> None:
        with mock.patch.object(dispatch, "run", new=REAL_RUN), \
                mock.patch.object(dispatch, "_run", side_effect=self.fake_run), \
                mock.patch.object(dispatch, "gh_json", side_effect=query), \
                mock.patch("factory.gh_reads.subprocess.run", return_value=self.probe_result()):
            for _ in range(count):
                manage.frontier_pass()

    def prepare(self, decision: str) -> None:
        self.cfg.manager_review = "all"
        self.quiet_provider()
        self.approved_head(H)
        self.manager_output = f"DECISION: {decision}\nSafe to proceed"

    def test_close_read_failure_before_writes_retries_the_same_head(self) -> None:
        self.prepare("CLOSE")
        failed = False

        def query(args):
            nonlocal failed
            if args[:3] == ["pr", "view", "agent/79"] and not failed:
                failed = True
                return self.failed_read(args)
            return self.gh_json(args)

        self.run_passes(query)

        rows = self.events()
        decisions = [row for row in rows if row.get("event") == "manage"]
        [deferred] = [row for row in rows if row.get("event") == "manage-deferred"]
        self.assertEqual([(row["pr"], row["head"], row["decision"]) for row in decisions], [
            (80, H, "CLOSE"), (80, H, "CLOSE"),
        ])
        self.assertEqual(deferred["execution_id"], decisions[0]["execution_id"])
        self.assertEqual(sum(command[1:3] == ["pr", "close"] for command in self.mutations), 1)


    def test_approve_read_failure_after_a_write_is_never_replayed(self) -> None:
        self.prepare("APPROVE")
        numeric_views = 0

        def query(args):
            nonlocal numeric_views
            if args[:3] == ["pr", "view", "80"]:
                numeric_views += 1
                if numeric_views == 2:
                    return self.failed_read(args)
            return self.gh_json(args)

        self.run_passes(query)

        rows = self.events()
        self.assertEqual([row["decision"] for row in rows if row.get("event") == "manage"], ["APPROVE"])
        self.assertFalse(any(row.get("event") == "manage-deferred" for row in rows))
        self.assertEqual(sum(command[1:3] == ["pr", "edit"] for command in self.mutations), 1)
        self.assertFalse(any(row.get("event") == "approved" for row in rows))



    def test_equal_runtime_decoded_head_and_decision_reuse_existing_approval(self) -> None:
        self.cfg.manager_review = "all"
        self.quiet_provider()
        current_head = json.loads(f'"{H}"')
        recorded_head = json.loads(f'"{H}"')
        self.assertIsNot(current_head, recorded_head)
        recorded_decision = json.loads('"APPROVE"')
        self.assertIsNot(recorded_decision, "APPROVE")
        self.pr = test_frontier.pr_row(head=current_head)
        self.approved_head(current_head)
        dispatch.record(
            "manage",
            ticket=79,
            pr=80,
            head=recorded_head,
            decision=recorded_decision,
            round=1,
        )

        manage.frontier_pass()

        self.assertEqual(
            [(row["head"], row["decision"]) for row in self.events() if row.get("event") == "manage"],
            [(recorded_head, "APPROVE")],
        )
        self.assertEqual(self.mutations, [])

    def test_same_head_characters_in_a_different_order_do_not_match(self) -> None:
        self.cfg.manager_review = "all"
        self.cfg.manager_rounds = 2
        self.quiet_provider()
        current_head = json.loads('"0123456789abcdef0123456789abcdef01234567"')
        prior_head = current_head[::-1]
        self.pr = test_frontier.pr_row(head=current_head)
        self.approved_head(current_head)
        dispatch.record(
            "manage",
            ticket=79,
            pr=80,
            head=prior_head,
            decision="APPROVE",
            round=1,
        )
        self.manager_output = "DECISION: APPROVE\nSafe to proceed"

        manage.frontier_pass()

        self.assertEqual(
            [(row["head"], row["decision"]) for row in self.events() if row.get("event") == "manage"],
            [(prior_head, "APPROVE"), (current_head, "APPROVE")],
        )
        self.assertEqual([row["round"] for row in self.events() if row.get("event") == "manage"],
                         [1, 2])
        self.assertTrue(
            any("--add-label" in command and "factory-approved" in command for command in self.mutations)
        )

    def test_runtime_decoded_approve_takes_the_approval_path(self) -> None:
        self.prepare("APPROVE")
        decision = json.loads('"APPROVE"')
        self.assertIsNot(decision, "APPROVE")

        with mock.patch.object(
            manage,
            "parse",
            return_value=(decision, "Safe to proceed", None),
        ):
            manage.frontier_pass()

        self.assertTrue(
            any("--add-label" in command and "factory-approved" in command for command in self.mutations)
        )

    def test_existing_factory_approval_does_not_launch_another_manager_review(self) -> None:
        self.prepare("APPROVE")
        self.pr["labels"] = [{"name": config.LABEL_APPROVED}]
        with mock.patch.object(manage, "parse") as parse:
            manage.frontier_pass()
        parse.assert_not_called()
        self.assertEqual([row for row in self.events() if row.get("event") == "manage"], [])
        self.assertEqual(self.mutations, [])

    def test_unverified_head_cannot_launch_manager_approval(self) -> None:
        self.cfg.manager_review = "all"
        self.quiet_provider()
        dispatch.record("claimed", ticket=79)
        self.manager_output = "DECISION: APPROVE\nSafe to proceed"
        with mock.patch.object(manage, "parse") as parse:
            manage.frontier_pass()
        parse.assert_not_called()
        self.assertEqual([row for row in self.events() if row.get("event") == "manage"], [])
        self.assertEqual(self.mutations, [])

    def test_large_pr_approval_is_reused_after_journal_round_trip(self) -> None:
        from tests import test_feedback

        self.prepare("APPROVE")
        number = json.loads("1000000007")
        self.pr["number"] = number
        dispatch.record("manage", ticket=79, pr=number, head=H, decision="APPROVE", round=1)
        with mock.patch.dict(test_feedback.PR, {"number": number}), \
                mock.patch.object(manage, "parse") as parse:
            manage.frontier_pass()
        parse.assert_not_called()
        self.assertEqual([(row["pr"], row["decision"]) for row in self.events()
                          if row.get("event") == "manage"], [(number, "APPROVE")])
        self.assertEqual(self.mutations, [])


class EscalationManagerFixReadRetryTest(unittest.TestCase):
    TICKET = 7
    LEASE = "remote-head"
    LOCAL = LEASE

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cfg = config.Config(
            self.root,
            "acme/widgets",
            manager=["manager"],
            manager_rounds=1,
            workers={"worker": ["worker"]},
        )
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        dispatch.LOGS.mkdir()
        (self.cfg.factory / f"wt-{self.TICKET}").mkdir()
        self.packet = self.cfg.factory / "packet.md"
        self.packet.write_text("Gate failed.")
        self.issue = {
            "number": self.TICKET,
            "title": "Ticket",
            "body": "",
            "labels": [{"name": config.LABEL_HUMAN}],
        }
        dispatch.record(
            "escalate",
            ticket=self.TICKET,
            round=1,
            packet=str(self.packet),
            reason="gate failed",
            at="2026-11-28T00:00:00Z",
        )
        self.manager_commands: list[str] = []
        self.worker_tickets: list[int] = []
        self.pushes: list[int] = []
        self.worker_results: list[tuple[bool, str, Path, str]] = []

    @property
    def pr(self) -> dict:
        return {
            "state": "OPEN",
            "headRefName": f"agent/{self.TICKET}",
            "headRefOid": self.LEASE,
            "baseRefName": self.cfg.main,
            "reviewDecision": None,
        }

    def command(self, command, *args, **kwargs):
        if command[0] == "manager":
            self.manager_commands.append(command[0])
            return subprocess.CompletedProcess(
                command,
                0,
                'DECISION: FIX\n{"worker":"worker","guidance":"repair the gate"}',
                "",
            )
        if command[:3] == ["git", "branch", "--show-current"]:
            return subprocess.CompletedProcess(command, 0, f"agent/{self.TICKET}\n", "")
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(command, 0, self.LOCAL + "\n", "")
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(command)

    def worker_round(self, ticket, *args, **kwargs):
        self.worker_tickets.append(ticket)
        dispatch.record("llm-usage", ticket=ticket, stage="worker", cost=0.25)
        return self.worker_results.pop(0)

    def push_agent(self, worktree, ticket, lease, check=True):
        self.pushes.append(ticket)
        return self.LOCAL

    def run_passes(self, query) -> None:
        with mock.patch.object(dispatch, "_run", side_effect=self.command), \
                mock.patch.object(dispatch, "gh_json", side_effect=query), \
                mock.patch.object(dispatch, "initiative_kind", return_value=False), \
                mock.patch.object(dispatch, "worker_round", side_effect=self.worker_round), \
                mock.patch.object(dispatch, "push_agent", side_effect=self.push_agent), \
                mock.patch.object(manage, "human_activity", return_value=False), \
                mock.patch.object(manage, "selectable_workers", return_value={"worker": []}), \
                mock.patch(
                    "factory.gh_reads.subprocess.run",
                    return_value=FrontierManagerReadRetryTest.probe_result(),
                ):
            manage.escalation_pass()
            manage.escalation_pass()

    def rows(self) -> list[dict]:
        return lifecycle.read_events(dispatch.EVENTS)

    def test_paid_worker_then_failed_read_is_not_replayed(self) -> None:
        pr_views = 0
        self.worker_results = [
            (True, "gate passed", self.cfg.factory / "worker.log", self.LOCAL),
            (False, "gate failed", self.cfg.factory / "worker.log", self.LOCAL),
        ]

        def query(args):
            nonlocal pr_views
            if args[:2] == ["issue", "list"]:
                return [self.issue]
            if args[:3] == ["pr", "view", f"agent/{self.TICKET}"]:
                pr_views += 1
                if pr_views == 2:
                    return FrontierManagerReadRetryTest.failed_read(args)
                return self.pr
            raise AssertionError(args)

        self.run_passes(query)

        rows = self.rows()
        self.assertEqual(self.manager_commands, ["manager"])
        self.assertEqual(self.worker_tickets, [self.TICKET])
        self.assertEqual(
            [row["decision"] for row in rows if row.get("event") == "manage"],
            ["FIX"],
        )
        self.assertFalse(any(row.get("event") == "manage-deferred" for row in rows))

    def test_push_then_failed_read_is_not_replayed(self) -> None:
        self.LOCAL = "local-head"
        self.issue["labels"].append({"name": "bug"})
        dispatch.record("attempt", ticket=self.TICKET, head=self.LOCAL, attempt=1)
        comment_reads = 0
        self.worker_results = [
            (False, "gate failed", self.cfg.factory / "worker.log", self.LOCAL),
        ]

        def query(args):
            nonlocal comment_reads
            if args[:2] == ["issue", "list"]:
                return [self.issue]
            if args[:3] == ["pr", "view", f"agent/{self.TICKET}"]:
                return self.pr
            if args[:3] == ["issue", "view", str(self.TICKET)]:
                comment_reads += 1
                if comment_reads == 1:
                    return FrontierManagerReadRetryTest.failed_read(args)
                return {"comments": []}
            raise AssertionError(args)

        self.run_passes(query)

        rows = self.rows()
        self.assertEqual(self.manager_commands, ["manager"])
        self.assertEqual(self.pushes, [self.TICKET])
        self.assertEqual(self.worker_tickets, [])
        self.assertEqual(
            [row["decision"] for row in rows if row.get("event") == "manage"],
            ["FIX"],
        )
        self.assertFalse(any(row.get("event") == "manage-deferred" for row in rows))

    def test_worker_and_one_comment_before_failed_approval_read_are_not_replayed(self) -> None:
        self.worker_results = [
            (True, "gate passed", self.cfg.factory / "worker.log", self.LOCAL),
            (False, "gate failed", self.cfg.factory / "worker.log", self.LOCAL),
        ]
        comments = []
        original = self.command

        def command(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "pr", "comment"]:
                comments.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return original(cmd, *args, **kwargs)

        def query(args):
            if args[:2] == ["issue", "list"]:
                return [self.issue]
            if args[:3] == ["pr", "view", f"agent/{self.TICKET}"]:
                return self.pr
            raise AssertionError(args)

        with mock.patch.object(self, "command", side_effect=command), \
                mock.patch.object(dispatch, "record_risk"), \
                mock.patch.object(dispatch, "pr_gate_and_review",
                                  return_value=("APPROVE", "Reviewed", False)), \
                mock.patch.object(dispatch, "pr_comment", side_effect=lambda n, text: dispatch.run(
                    ["gh", "pr", "comment", str(n), "--body", text],
                )), \
                mock.patch.object(dispatch, "approve_pr", side_effect=lambda n, head:
                                  FrontierManagerReadRetryTest.failed_read(["pr", "view", str(n)])):
            self.run_passes(query)

        self.assertEqual(self.manager_commands, ["manager"])
        self.assertEqual(self.worker_tickets, [self.TICKET])
        self.assertEqual(len(comments), 1)
        self.assertFalse(any(row.get("event") == "manage-deferred" for row in self.rows()))

    def test_failed_read_after_local_fix_inspection_retries(self) -> None:
        self.issue["labels"].append({"name": "bug"})
        comment_reads = 0
        self.worker_results = [
            (False, "gate failed", self.cfg.factory / "worker.log", self.LOCAL),
        ]

        def query(args):
            nonlocal comment_reads
            if args[:2] == ["issue", "list"]:
                return [self.issue]
            if args[:3] == ["pr", "view", f"agent/{self.TICKET}"]:
                return self.pr
            if args[:3] == ["issue", "view", str(self.TICKET)]:
                comment_reads += 1
                if comment_reads == 1:
                    return FrontierManagerReadRetryTest.failed_read(args)
                return {"comments": []}
            raise AssertionError(args)

        self.run_passes(query)

        rows = self.rows()
        self.assertEqual(self.manager_commands, ["manager", "manager"])
        self.assertEqual(self.worker_tickets, [self.TICKET])
        self.assertEqual(self.pushes, [])
        self.assertEqual(
            [
                row["event"]
                for row in rows
                if row.get("event") in {"manage", "manage-deferred"}
            ],
            ["manage", "manage-deferred", "manage"],
        )

    def test_failed_read_before_fix_effects_retries(self) -> None:
        pr_views = 0
        self.worker_results = [
            (False, "gate failed", self.cfg.factory / "worker.log", self.LOCAL),
        ]

        def query(args):
            nonlocal pr_views
            if args[:2] == ["issue", "list"]:
                return [self.issue]
            if args[:3] == ["pr", "view", f"agent/{self.TICKET}"]:
                pr_views += 1
                if pr_views == 1:
                    return FrontierManagerReadRetryTest.failed_read(args)
                return self.pr
            raise AssertionError(args)

        self.run_passes(query)

        rows = self.rows()
        self.assertEqual(self.manager_commands, ["manager", "manager"])
        self.assertEqual(self.worker_tickets, [self.TICKET])
        self.assertEqual(self.pushes, [])
        self.assertEqual(
            [
                row["event"]
                for row in rows
                if row.get("event") in {"manage", "manage-deferred"}
            ],
            ["manage", "manage-deferred", "manage"],
        )


class ManagerEligibilityWitnessTest(unittest.TestCase):
    def test_escalation_round_zero_is_never_manager_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / ".factory").mkdir()
            cfg = config.Config(repo, "acme/widgets", manager=["manager"], manager_rounds=1)
            dispatch.configure(cfg)
            packet = cfg.factory / "packet.md"
            packet.write_text("Failure evidence")
            dispatch.record(
                "escalate", ticket=7, round=0, packet=str(packet),
                reason="gate failed", at="2026-11-28T00:00:00Z",
            )
            issue = {"number": 7, "title": "Ticket", "body": "", "labels": []}
            logs: list[str] = []
            with mock.patch.object(dispatch, "gh_json", return_value=[issue]), \
                    mock.patch.object(dispatch, "initiative_kind", return_value=False), \
                    mock.patch.object(manage, "human_activity", return_value=False) as activity, \
                    mock.patch.object(dispatch, "log", side_effect=logs.append):
                manage.escalation_pass(dry_run=True)

            activity.assert_not_called()
            self.assertEqual(logs, [])

    def test_issue_viability_read_failure_is_not_identified_as_a_pr(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / ".factory").mkdir()
            dispatch.configure(config.Config(repo, "acme/widgets", manager=["manager"]))
            issue = {
                "number": 7, "title": "Proposal", "body": "Scope", "state": "OPEN",
                "labels": [{"name": config.LABEL_VIABILITY}],
            }

            def command(cmd, *args, **kwargs):
                if cmd[1:3] == ["pr", "list"]:
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if cmd[1:3] == ["issue", "list"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([issue]), "")
                if cmd[1:3] == ["issue", "view"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "connection refused")
                raise AssertionError(cmd)

            probe = subprocess.CompletedProcess([], 0, json.dumps({"resources": {
                name: {"remaining": 5000, "reset": 4102444800}
                for name in ("core", "graphql")
            }}), "")
            with mock.patch.object(dispatch, "_run", side_effect=command), \
                    mock.patch("factory.gh_reads.subprocess.run", return_value=probe):
                manage.viability_pass()

            [skipped] = [
                row for row in lifecycle.read_events(dispatch.EVENTS)
                if row.get("event") == "gh-read-skipped"
            ]
            self.assertEqual(skipped["ticket"], 7)
            self.assertNotIn("pr", skipped)


class ResolveReferenceReadTest(unittest.TestCase):
    def test_absent_ref_resolves_but_failed_compare_of_existing_ref_defers(self) -> None:
        for exists in (False, True):
            with self.subTest(exists=exists), tempfile.TemporaryDirectory() as directory:
                dispatch.configure(config.Config(Path(directory), "acme/widgets"))
                calls = []

                def command(cmd, *args, exists=exists, calls=calls, **kwargs):
                    calls.append(cmd)
                    if cmd[1:3] == ["pr", "view"]:
                        raise subprocess.CalledProcessError(1, cmd, stderr="no pull requests found")
                    if cmd[1] == "api":
                        if "/git/ref/" in cmd[2] and exists:
                            return subprocess.CompletedProcess(cmd, 0, '{"object":{"sha":"abc"}}', "")
                        raise subprocess.CalledProcessError(1, cmd, stderr="gh: Not Found (HTTP 404)")
                    return subprocess.CompletedProcess(cmd, 0, "https://example.test/comment", "")

                probe = FrontierManagerReadRetryTest.probe_result()
                with mock.patch.object(dispatch, "_run", side_effect=command), \
                        mock.patch("factory.gh_reads.subprocess.run", return_value=probe), \
                        gh_reads.scope(dispatch.EVENTS, "manage") as state, gh_reads.item(7):
                    manage.apply(7, {"title": "Already shipped"}, "RESOLVE", "Present on main.", None, Path("unused"))
                self.assertEqual(any(cmd[1:3] == ["issue", "close"] for cmd in calls), not exists)
                self.assertEqual(state.failed_reads, int(exists))
                if exists:
                    self.assertFalse(any(cmd[1:3] in (["issue", "comment"], ["issue", "edit"]) for cmd in calls))
                else:
                    self.assertFalse(any("/compare/" in arg for cmd in calls for arg in cmd))

    def test_incomplete_deferred_receipt_does_not_drop_legacy_decisions(self) -> None:
        legacy = {"event": "manage", "ticket": 7, "decision": "HUMAN"}
        deferred = {"event": "manage", "ticket": 7, "decision": "CLOSE", "execution_id": "failed"}
        events = [
            legacy, deferred,
            {"event": "manage-deferred"},
            {"event": "manage-deferred", "execution_id": None},
            {"event": "manage-deferred", "execution_id": "failed"},
        ]
        self.assertEqual(handoff.manager_decisions(events, ticket=7), [legacy])


if __name__ == "__main__":
    unittest.main()
