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
    issue = leases.WatchLeaseResolutionTest.issue
    assert_quiet = leases.WatchLeaseResolutionTest.assert_quiet

    def setUp(self):
        leases.WatchLeaseResolutionTest.setUp(self)
        self.enterContext(mock.patch.object(watch, "failed_units", return_value=[]))
        self.enterContext(mock.patch.object(watch, "runtime_errors", return_value=[]))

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

    def test_completed_owner_attempt_cannot_resolve_a_later_lease_from_unmatched_labels(self):
        self.escalation(200)
        timeline = self.uncertain_requeue()
        boundary = timeline[-1]["created_at"]
        new_lease = escalate_row(200, "lease_refused", "new unresolved fork", at=leases.ago(24))
        self.install.journal(new_lease)
        self.github.timeline[200] = timeline + [
            {**row, "created_at": leases.ago(23)} for row in timeline
        ]  # A later label edit has no new matching owner decision attempt.
        self.escalation(300, 1)
        self.escalation(400, 1)

        signals = self.install.run()
        self.assertEqual(len(signals), 1, "the unmatched label edit must not hide the new lease cohort")
        [signal] = signals
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertEqual([row for row in signal["rows"] if row["ticket"] == 200], [new_lease])
        [recovery] = [row for row in lifecycle.read_events(dispatch.EVENTS)
                      if row.get("event") == "watch-lease-recovery"]
        self.assertEqual((recovery["source"], recovery["resolved_at"]), ("owner", boundary))
        self.assertEqual(self.github.ops("comment"), [])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_uncertain_status_or_live_labels_alone_do_not_prove_owner_release(self):
        self.escalation(200)
        timeline = self.uncertain_requeue()
        self.escalation(300, 1)
        self.escalation(400, 1)
        dispatch.configure(self.install.cfg)
        events = lifecycle.read_events(dispatch.EVENTS)

        def assert_unresolved(rows):
            self.github.calls.clear()
            ignored, deferred = watch._unresolved_leases(self.install.cfg, rows, False)
            self.assertEqual((ignored, deferred), (set(), set()))
            self.assertTrue(any(
                arg.endswith("/issues/200/timeline")
                for call in self.github.calls for arg in call
            ), "the admitted lease cohort must exercise provider recovery validation")
            [signal] = watch.signals(self.install.cfg, rows, ignored_leases=ignored)
            self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})

        for name, transitions in (
            ("missing", []),
            ("partial", timeline[:1]),
            ("partial add", timeline[1:]),
            ("wrong actor before owner", [{**row, "actor": {"login": "another"}} for row in timeline]),
            ("wrong actor after owner", [{**row, "actor": {"login": "stranger"}} for row in timeline]),
            ("wrong actor then valid labels",
             [{**timeline[0], "actor": {"login": "stranger"}}, *timeline]),
            ("before decision", [{**row, "created_at": leases.ago(27)} for row in timeline]),
            ("only removal before decision",
             [{**timeline[0], "created_at": leases.ago(27)}, timeline[1]]),
            ("interrupted", [timeline[0], {**timeline[1], "label": {"name": config.LABEL_HUMAN}}, *timeline]),
            ("agent removed", [timeline[1], {**timeline[1], "event": "unlabeled"}, *timeline]),
        ):
            with self.subTest(name=name):
                self.github.timeline[200] = transitions
                assert_unresolved(events)
        self.github.timeline[200] = timeline
        for name, changed in (
            ("no started row", [row for row in events if row.get("status") != "started"]),
            ("failed start", [{**row, "status": "failure"} if row.get("status") == "started" else row for row in events]),
            ("wrong repository before ours", [{**row, "repository": "another/repo"} if row.get("event") == "human-decision" else row for row in events]),
            ("wrong repository after ours", [{**row, "repository": "other/repo"} if row.get("event") == "human-decision" else row for row in events]),
            ("missing repository", [{key: value for key, value in row.items() if key != "repository"} for row in events]),
            ("wrong actor receipt", [{**row, "actor": "other"} if row.get("status") == "uncertain" else row for row in events]),
            ("missing actor", [{**row, "actor": ""} if row.get("event") == "human-decision" else row for row in events]),
            ("wrong decision receipt", [{**row, "proposal_id": "f" * 32} if row.get("status") == "uncertain" else row for row in events]),
            ("missing decision", [{**row, "proposal_id": ""} if row.get("event") == "human-decision" else row for row in events]),
            ("failed receipt", [{**row, "status": "failure"} if row.get("status") == "uncertain" else row for row in events]),
            ("unknown receipt status", [{**row, "status": "unknown"} if row.get("status") == "uncertain" else row for row in events]),
            ("receipt before start", [{**row, "at": leases.ago(27)} if row.get("status") == "uncertain" else row for row in events]),
        ):
            with self.subTest(name=name):
                self.github.timeline[200] = [
                    {**row, "actor": {"login": ""}} for row in timeline
                ] if name == "missing actor" else timeline
                assert_unresolved(changed)
        self.github.timeline[200] = timeline
        self.assertFalse(any(row.get("event") == "watch-lease-recovery"
                             for row in lifecycle.read_events(dispatch.EVENTS)))
        # The same admitted cohort with intact evidence must retire ticket 200's old lease.
        ignored, deferred = watch._unresolved_leases(self.install.cfg, events, False)
        self.assertEqual(deferred, set())
        self.assertEqual({row["ticket"] for row in events if id(row) in ignored}, {200})
        self.assertEqual(watch.signals(self.install.cfg, events, ignored_leases=ignored), [])

    def test_owner_release_in_start_second_and_equal_receipt_time_is_verified(self):
        self.escalation(200)
        timeline = self.uncertain_requeue()
        self.escalation(300, 1)
        self.escalation(400, 1)
        dispatch.configure(self.install.cfg)
        events = lifecycle.read_events(dispatch.EVENTS)
        started = next(row["at"] for row in events if row.get("status") == "started")
        # GitHub rounds to seconds; a start may have microseconds or be exact.
        for microseconds in (0, 123456):
            with self.subTest(microseconds=microseconds):
                at = datetime.fromisoformat(started).replace(microsecond=microseconds)
                rows = [{**row, "at": at.isoformat()} if row.get("event") == "human-decision"
                        else row for row in events]
                self.github.timeline[200] = [
                    {**row, "created_at": at.replace(microsecond=0).isoformat()}
                    for row in timeline
                ]
                ignored, deferred = watch._unresolved_leases(self.install.cfg, rows, False)
                self.assertEqual(deferred, set())
                self.assertEqual({row["ticket"] for row in rows if id(row) in ignored}, {200})
                self.assertEqual(watch.signals(self.install.cfg, rows, ignored_leases=ignored), [])

    def test_old_timeline_events_do_not_stop_a_later_complete_owner_release(self):
        self.escalation(200)
        timeline = self.uncertain_requeue()
        self.github.timeline[200] = [
            {**row, "created_at": leases.ago(27)} for row in timeline
        ] + timeline
        self.escalation(300, 1)
        self.escalation(400, 1)
        self.assert_quiet()

    def test_reobserved_owner_release_does_not_duplicate_or_regress_recovery(self):
        self.escalation(200)
        self.uncertain_requeue()
        self.escalation(300, 1)
        self.escalation(400, 1)
        self.assert_quiet()
        saved = [row for row in lifecycle.read_events(dispatch.EVENTS)
                 if row.get("event") == "watch-lease-recovery"]
        self.assertEqual(len(saved), 1)
        # A later failure requires provider revalidation even with a saved boundary.
        self.escalation(200, 1)
        rows = lifecycle.read_events(dispatch.EVENTS)
        ignored, deferred = watch._unresolved_leases(self.install.cfg, rows, False)
        self.assertEqual(deferred, set())
        [signal] = watch.signals(self.install.cfg, rows, ignored_leases=ignored)
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertEqual([row for row in lifecycle.read_events(dispatch.EVENTS)
                          if row.get("event") == "watch-lease-recovery"], saved)
        # Newer recovery must not be replaced by the older provider owner release.
        self.install.journal(
            {"event": "generation", "ticket": 200, "at": leases.ago(23), "generation": 2},
            escalate_row(200, "lease_refused", "also resolved by generation", at=leases.ago(24)),
        )
        dispatch.configure(self.install.cfg)
        rows = lifecycle.read_events(dispatch.EVENTS)
        ignored, deferred = watch._unresolved_leases(self.install.cfg, rows, False)
        self.assertEqual(deferred, set())
        [signal] = watch.signals(self.install.cfg, rows, ignored_leases=ignored)
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(leases.ago(2))
                            for row in signal["rows"]))
        self.assertEqual([row for row in lifecycle.read_events(dispatch.EVENTS)
                          if row.get("event") == "watch-lease-recovery"], saved)

    def test_older_owner_release_cannot_regress_a_newer_saved_recovery_audit(self):
        self.escalation(200)
        self.uncertain_requeue()
        saved = {
            "event": "watch-lease-recovery", "ticket": 200, "repository": self.repo,
            "source": "manager", "resolved_at": leases.ago(24), "at": leases.ago(23),
        }
        self.install.journal(saved)
        self.escalation(200, 1)
        self.escalation(300, 1)
        self.escalation(400, 1)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(saved["resolved_at"])
                            for row in signal["rows"]))
        self.assertEqual(
            [row for row in lifecycle.read_events(dispatch.EVENTS)
             if row.get("event") == "watch-lease-recovery"],
            [saved],
            "older provider recovery must not emit a regressed recovery receipt",
        )
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])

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
