"""#1231: resolved lease occurrences stay quiet; new occurrences keep their own tracker."""
from __future__ import annotations

import json
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import config, dispatch, generation, watch
from tests.test_watch import escalate_row, exit_row
from tests.test_watch_routing import GitHub, Install


def ago(hours: int) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


class LeaseGitHub(GitHub):
    def __init__(self) -> None:
        super().__init__()
        self.timeline: dict[int, list[dict]] = {}
        self.unavailable: str | None = None

    def __call__(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        if cmd[1] == "api":
            self.calls.append(cmd)
            endpoint = cmd[2]
            if self.unavailable and endpoint.endswith(self.unavailable):
                raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 403: unavailable")
            number = int(endpoint.split("/issues/")[1].split("/")[0])
            data = self.timeline.get(number, []) if endpoint.endswith("/timeline") else self.issues[number]["comments"]
            return subprocess.CompletedProcess(cmd, 0, json.dumps([data] if "--slurp" in cmd else data), "")
        if cmd[1:3] == ["issue", "view"] and self.unavailable == "view":
            self.calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 403: unavailable")
        return super().__call__(cmd, **kwargs)


class WatchLeaseResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.github = LeaseGitHub()
        self.enterContext(mock.patch.object(dispatch, "run", self.github))
        self.enterContext(mock.patch.object(config, "engine_commit", return_value="a" * 40))
        self.install = Install(self, config.ENGINE_REPO)
        self.repo = self.install.cfg.repo
        self.legacy = watch.fingerprint("lifecycle", "lease_refused")
        self.issue(100, body=f"Fingerprint: {self.legacy}\n\nOriginal lease tracker")

    def issue(self, number: int, *, body: str = "Ticket", state: str = "OPEN", label: str = config.LABEL_HUMAN) -> dict:
        issue = {"number": number, "repo": self.repo, "state": state, "closedAt": None,
                 "body": body, "labels": [{"name": "bug"}, {"name": label}], "comments": [], "assignees": []}
        self.github.issues[number] = issue
        return issue

    def failure(self, ticket: int, hours: int = 26) -> dict:
        if ticket not in self.github.issues:
            self.issue(ticket)
        row = exit_row("ticket", "mechanism_failure", "lease_refused", at=ago(hours), ticket=ticket)
        self.install.journal(row)
        return row

    def previous(self) -> None:
        self.install.journal({"event": "watch", "fingerprint": self.legacy, "issue": 100, "repo": self.repo,
                              "commented": True, "latest": ago(50), "at": ago(49)})

    def assert_quiet(self) -> None:
        self.assertEqual(self.install.run(), [])
        self.assertEqual(self.github.ops("comment"), [], "resolved evidence must not re-comment its tracker")
        self.assertEqual(self.github.ops("create"), [], "resolved evidence must not open a replacement tracker")

    def requeue(self, ticket: int, hours: int = 25, *, status: str = "success") -> None:
        self.install.journal({"event": "human-decision", "ticket": ticket, "repository": self.repo, "at": ago(hours), "status": status,
                              "actor": "owner", "proposal_id": "d" * 32,
                              "action": {"name": "requeue_agent", "args": {"number": ticket, "intent": "fresh"}}})
        self.github.issues[ticket]["labels"] = [{"name": config.LABEL_AGENT}]

    def test_own_ticket_generation_resolves_the_old_occurrence(self) -> None:
        self.previous()
        self.failure(100)
        self.requeue(100)
        self.install.journal({"event": "generation", "ticket": 100, "at": ago(25), "generation": 1,
                              "intent": "fresh", "source": "requeue_agent"})
        self.assert_quiet()

    def test_applied_owner_requeue_resolves_before_generation_is_observed(self) -> None:
        self.failure(100)
        self.requeue(100)
        self.assert_quiet()

    def test_another_repositorys_owner_decision_does_not_resolve_this_ticket(self) -> None:
        self.failure(200)
        self.install.journal({"event": "human-decision", "ticket": 200, "repository": "other/repo", "at": ago(25),
                              "status": "success", "action": {"name": "requeue_agent", "args": {"number": 200, "intent": "fresh"}}})
        self.assertEqual(len(self.install.run()), 1)
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_dry_run_does_not_read_provider_recovery_state(self) -> None:
        self.failure(200)
        dispatch.configure(self.install.cfg)
        with (
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(len(watch.run_pass(self.install.cfg, dry_run=True)), 1)
        self.assertEqual(self.github.calls, [])

    def test_other_host_requeue_is_read_from_provider_evidence(self) -> None:
        self.failure(100)
        self.github.issues[100]["labels"] = [{"name": config.LABEL_AGENT}]
        decision = {"repository": self.repo, "ticket": 100, "actor": "owner", "intent": "fresh", "decision": "d" * 32}
        self.github.issues[100]["comments"] = [{
            "id": 7, "body": generation.SHARED_PREFIX + json.dumps(decision), "created_at": ago(25),
            "author_association": "OWNER", "user": {"login": "owner"},
        }]
        self.github.timeline[100] = [
            {"event": "commented", "id": 7, "created_at": ago(25)},
            {"event": "labeled", "label": {"name": config.LABEL_AGENT}, "actor": {"login": "owner"}, "created_at": ago(25)},
        ]
        self.assert_quiet()

    def test_live_ticket_closed_after_failure_resolves_on_another_host(self) -> None:
        self.failure(200)
        self.github.issues[200].update(state="CLOSED", closedAt=ago(25))
        self.assert_quiet()

    def test_different_ticket_does_not_comment_the_old_global_tracker(self) -> None:
        self.previous()
        failure = self.failure(200)
        filed = self.install.run()
        self.assertEqual(self.github.ops("comment"), [], "another ticket needs its own tracker")
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual([row["ticket"] for signal in filed for row in signal["rows"]], [200])
        self.assertIn(failure["execution_id"], self.github.ops("create")[0][-1])

    def test_unresolved_occurrence_is_reported_once_across_watch_hosts(self) -> None:
        failure = self.failure(200)
        self.assertEqual(len(self.install.run()), 1)
        other = Install(self, self.repo)
        other.journal(failure)
        other.run()
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.issues[100]["comments"], [], "legacy tracker is unrelated")

    def test_new_failure_after_resolution_in_same_ticket_is_reported(self) -> None:
        self.failure(100)
        self.requeue(100)
        self.install.journal({"event": "generation", "ticket": 100, "at": ago(25), "generation": 1,
                              "intent": "fresh", "source": "requeue_agent"})
        new = self.failure(100, hours=1)
        self.github.issues[100]["labels"] = [{"name": config.LABEL_HUMAN}]
        filed = self.install.run()
        self.assertEqual(self.github.ops("comment"), [], "do not recycle the old global tracker")
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual([row["execution_id"] for signal in filed for row in signal["rows"]], [new["execution_id"]])

    def test_manager_comment_alone_does_not_resolve_an_occurrence(self) -> None:
        self.failure(200)
        self.github.issues[200]["comments"] = [{
            "body": "Factory manager: Resolved without a code change.\n\nNo longer reproducible.", "createdAt": ago(25),
        }]
        self.assertEqual(len(self.install.run()), 1)
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_applied_manager_retry_resolves_before_next_generation(self) -> None:
        self.failure(200)
        self.install.journal(
            {"event": "manage", "ticket": 200, "at": ago(25), "decision": "RETRY", "round": 6},
            {"event": "comment", "ticket": 200, "at": ago(25), "kind": "manager", "decision": "RETRY", "comment": 1050},
        )
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        self.assert_quiet()

    def test_unapplied_manager_decision_does_not_resolve_an_occurrence(self) -> None:
        self.failure(200)
        self.install.journal({"event": "manage", "ticket": 200, "at": ago(25), "decision": "RETRY", "round": 6})
        self.assertEqual(len(self.install.run()), 1)
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_failed_owner_decision_does_not_resolve_an_occurrence(self) -> None:
        self.failure(200)
        self.requeue(200, status="failure")
        self.assertEqual(len(self.install.run()), 1)
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_repeated_escalations_do_not_recomment_resolved_global_tracker(self) -> None:
        self.github.issues[100]["body"] = "Fingerprint: escalation:lease_refused\n\nOld lease tracker"
        for ticket in (100, 200, 300):
            self.issue(ticket)
            self.install.journal(escalate_row(ticket, "lease_refused", "divergent heads", at=ago(26)))
            self.requeue(ticket)
            self.install.journal({"event": "generation", "ticket": ticket, "at": ago(25), "generation": 1,
                                  "intent": "fresh", "source": "requeue_agent"})
        self.github.issues[100]["body"] = "Fingerprint: escalation:lease_refused\n\nOld lease tracker"
        self.assert_quiet()

    def test_repeated_escalation_history_reports_only_new_unresolved_ticket(self) -> None:
        self.github.issues[100]["body"] = "Fingerprint: escalation:lease_refused\n\nOld lease tracker"
        for ticket in (200, 300, 400):
            self.issue(ticket)
            self.install.journal(escalate_row(ticket, "lease_refused", "old divergent heads", at=ago(26)))
            self.requeue(ticket)
        self.issue(500)
        self.install.journal(escalate_row(500, "lease_refused", "new divergent heads", at=ago(1)))
        self.assert_quiet()  # resolved history cannot promote a single ticket to a repeated defect
        for ticket in (600, 700):
            self.issue(ticket)
            self.install.journal(escalate_row(ticket, "lease_refused", "new divergent heads", at=ago(1)))
        filed = self.install.run()
        self.assertEqual(self.github.ops("comment"), [])
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual([row["ticket"] for signal in filed for row in signal["rows"]], [500, 600, 700])

    def test_resolved_lease_still_counts_in_historical_escalation_rate(self) -> None:
        now = datetime.now(UTC)
        self.install.cfg.watch_bands = [
            config.Band(metric="ready_for_human_rate", window_days=2, rules=(
                config.BandRule(kind="sigma", tier="act", sigma=3, count=1, span=1),
            )),
        ]
        for days in (1, 2):
            self.install.journal({
                "event": "merged", "ticket": 200 + days,
                "at": (now - timedelta(days=days)).isoformat(),
            })
        self.issue(200)
        failure = escalate_row(200, "lease_refused", "divergent heads", at=now.isoformat())
        self.install.journal(failure, {
            "event": "human-decision", "ticket": 200, "status": "success",
            "at": (now + timedelta(seconds=1)).isoformat(),
            "action": {"name": "requeue_agent", "args": {"number": 200, "intent": "fresh"}},
        })
        [alarm] = self.install.run()
        self.assertEqual(alarm["kind"], "band")
        self.assertEqual(alarm["metric"], "ready_for_human_rate")
        self.assertIn("Current: 1", self.github.ops("create")[0][-1])
        self.assertIn(failure, alarm["rows"])

    def test_recovery_read_failure_cannot_close_the_tracked_occurrence(self) -> None:
        failure = self.failure(200)
        self.install.run()
        filing = self.install.watch_rows()[-1]
        self.install.journal({**filing, "at": ago(25), "latest": failure["at"]})
        self.github.calls.clear()
        self.github.unavailable = "/timeline"
        with mock.patch.object(dispatch, "log"):
            self.install.run()
        self.assertEqual(self.github.ops("close"), [], "unknown recovery must not close a live tracker")
        self.assertFalse(any(row.get("closed") for row in self.install.watch_rows()))

    def test_recovery_read_failure_defers_without_claiming_resolution(self) -> None:
        for unavailable in ("view", "/timeline", "/comments"):
            with self.subTest(unavailable=unavailable):
                self.github.calls.clear()
                self.github.unavailable = unavailable
                self.failure(200)
                with mock.patch.object(dispatch, "log") as log:
                    self.assertEqual(self.install.run(), [])
                self.assertTrue(any("lease" in str(call) and "unavailable" in str(call) for call in log.call_args_list),
                                "a failed recovery read must be visible, not mistaken for resolution")
                self.assertEqual(self.github.ops("create"), [])
                self.assertEqual(self.github.ops("comment"), [])
                self.assertEqual(self.install.watch_rows(), [], "unknown resolution must not be journaled as handled")


if __name__ == "__main__":
    unittest.main()
