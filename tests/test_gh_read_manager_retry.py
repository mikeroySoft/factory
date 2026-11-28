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
