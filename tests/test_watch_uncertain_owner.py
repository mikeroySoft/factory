"""#1231: a timed-out owner edit can still have released the originating lease."""
from __future__ import annotations

import json
import subprocess
import unittest
from datetime import datetime, timedelta
from unittest import mock

from factory import actions, config, decisions, dispatch, lifecycle, watch
from tests import test_watch_lease_resolution as leases
from tests.test_watch import escalate_row


class UncertainOwnerLeaseTest(unittest.TestCase):
    setUp = leases.WatchLeaseResolutionTest.setUp
    issue = leases.WatchLeaseResolutionTest.issue
    assert_quiet = leases.WatchLeaseResolutionTest.assert_quiet

    def escalation(self, ticket: int, hours: int = 26) -> None:
        if ticket not in self.github.issues:
            self.issue(ticket)
        self.install.journal(escalate_row(ticket, "lease_refused", "retained fork", at=leases.ago(hours)))

    def uncertain_requeue(self, ticket: int = 200) -> list[dict]:
        """Run the real named action; GitHub applies the edit but its response is lost."""
        issue = self.github.issues[ticket]
        started = datetime.fromisoformat(leases.ago(25))
        boundary = started + timedelta(seconds=1)
        finished = boundary + timedelta(seconds=1)
        issue.update(title="Retained fork", updatedAt=started.isoformat(),
                     url=f"https://github.com/{self.repo}/issues/{ticket}")
        clock = [started]
        timeline = [
            {"event": "unlabeled", "label": {"name": config.LABEL_HUMAN},
             "actor": {"login": "owner"}, "created_at": boundary.isoformat()},
            {"event": "labeled", "label": {"name": config.LABEL_AGENT},
             "actor": {"login": "owner"}, "created_at": boundary.isoformat()},
        ]

        def provider(argv, **kwargs):
            if argv[:2] == ["gh", "api"]:
                data = "[]" if any(arg.endswith("/events") for arg in argv) else "owner\n"
                return subprocess.CompletedProcess(argv, 0, data, "")
            if argv[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps(issue), "")
            self.assertEqual(argv[:4], ["gh", "issue", "edit", str(ticket)])
            issue["labels"] = [{"name": config.LABEL_AGENT}]
            issue["assignees"] = []
            self.github.timeline[ticket] = timeline
            clock[0] = finished
            raise decisions._AmbiguousCommand("response lost after GitHub applied the edit")

        with (mock.patch.object(decisions, "_run", side_effect=provider),
              mock.patch.object(decisions, "_now", side_effect=lambda: clock[0])):
            preview = actions.prepare(self.install.cfg, "requeue_agent", {"number": ticket}, caller="mcp")
            receipt = decisions.apply(self.install.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "uncertain")
        self.assertEqual(issue["comments"], [], "unpinned requeues have no shared receipt comment")
        return timeline

    def test_applied_uncertain_owner_requeue_does_not_complete_lease_cohort(self):
        self.escalation(200)
        self.uncertain_requeue()
        self.escalation(300, 1)
        self.escalation(400, 1)
        self.assert_quiet()  # No generation has been opened by dispatch yet.

        self.github.calls.clear()
        self.github.issues[200]["labels"] = [{"name": config.LABEL_HUMAN}]
        self.install.journal(escalate_row(200, "gate_failed", "unrelated", at=leases.ago(2)))
        self.assert_quiet()  # Recovery is historical, not conditional on today's labels.
        self.escalation(200, 1)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(leases.ago(2))
                            for row in signal["rows"]))
        self.assertEqual(self.github.ops("comment"), [])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_historical_owner_release_before_first_watch_preserves_new_lease(self):
        self.escalation(200)
        timeline = self.uncertain_requeue()
        boundary = timeline[-1]["created_at"]
        self.github.issues[200]["labels"] = [{"name": config.LABEL_HUMAN}]
        self.install.journal(escalate_row(200, "gate_failed", "unrelated", at=leases.ago(2)))
        self.escalation(300, 1)
        self.escalation(400, 1)
        self.assert_quiet()
        [recovery] = [row for row in lifecycle.read_events(self.install.cfg.factory / "events.jsonl")
                      if row.get("event") == "watch-lease-recovery"]
        self.assertEqual((recovery["source"], recovery["resolved_at"]), ("owner", boundary))
        # Use the completed release time, not the later uncertain receipt/observation time.
        self.install.journal(escalate_row(200, "lease_refused", "new fork",
                                         at=(datetime.fromisoformat(boundary) + timedelta(microseconds=1)).isoformat()))
        [signal] = self.install.run()
        self.assertEqual(len(signal["rows"]), 3)
        self.assertEqual(next(row["reason"] for row in signal["rows"] if row["ticket"] == 200), "new fork")

    def test_uncertain_status_or_live_labels_alone_do_not_prove_owner_release(self):
        self.escalation(200)
        timeline = self.uncertain_requeue()
        dispatch.configure(self.install.cfg)
        events = lifecycle.read_events(dispatch.EVENTS)
        for name, transitions in (
            ("missing", []),
            ("partial", timeline[:1]),
            ("partial add", timeline[1:]),
            ("wrong actor", [{**row, "actor": {"login": "other"}} for row in timeline]),
            ("before decision", [{**row, "created_at": leases.ago(27)} for row in timeline]),
            ("interrupted", [timeline[0], {**timeline[1], "label": {"name": config.LABEL_HUMAN}}, timeline[1]]),
            ("agent removed", [timeline[1], {**timeline[1], "event": "unlabeled"}, timeline[0]]),
        ):
            with self.subTest(name=name):
                self.github.timeline[200] = transitions
                self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False), (set(), set()))
        self.github.timeline[200] = timeline
        for name, changed in (
            ("no started row", [row for row in events if row.get("status") != "started"]),
            ("wrong repository", [{**row, "repository": "other/repo"} if row.get("event") == "human-decision" else row for row in events]),
            ("wrong actor receipt", [{**row, "actor": "other"} if row.get("status") == "uncertain" else row for row in events]),
            ("wrong decision receipt", [{**row, "proposal_id": "f" * 32} if row.get("status") == "uncertain" else row for row in events]),
            ("failed receipt", [{**row, "status": "failure"} if row.get("status") == "uncertain" else row for row in events]),
        ):
            with self.subTest(name=name):
                self.assertEqual(watch._unresolved_leases(self.install.cfg, changed, False), (set(), set()))
        self.assertFalse(any(row.get("event") == "watch-lease-recovery"
                             for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_uncertain_owner_provider_failure_defers_and_dry_run_is_local_only(self):
        self.escalation(200)
        self.uncertain_requeue()
        self.escalation(300, 1)
        self.escalation(400, 1)
        dispatch.configure(self.install.cfg)
        events = lifecycle.read_events(dispatch.EVENTS)
        self.github.calls.clear()
        self.assertEqual(watch._unresolved_leases(self.install.cfg, events, True), (set(), set()))
        self.assertEqual(self.github.calls, [])
        self.github.unavailable = "/timeline"
        with mock.patch.object(dispatch, "log"):
            self.assert_quiet()
        self.assertFalse(any(row.get("event") == "watch-lease-recovery"
                             for row in lifecycle.read_events(dispatch.EVENTS)))


if __name__ == "__main__":
    unittest.main()
