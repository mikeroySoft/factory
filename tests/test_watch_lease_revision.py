"""#1231 review: repeated lease admission and durable cross-host recovery."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from factory import config, dispatch, generation, watch
from tests import test_watch_lease_resolution as leases
from tests.test_watch import escalate_row


class LeaseRevisionTest(unittest.TestCase):
    setUp = leases.WatchLeaseResolutionTest.setUp
    issue = leases.WatchLeaseResolutionTest.issue
    failure = leases.WatchLeaseResolutionTest.failure
    requeue = leases.WatchLeaseResolutionTest.requeue
    assert_quiet = leases.WatchLeaseResolutionTest.assert_quiet

    def escalation(self, ticket, hours=1):
        self.issue(ticket)
        self.install.journal(escalate_row(ticket, "lease_refused", f"retained fork #{ticket}", at=leases.ago(hours)))

    def shared_recovery(self, ticket, hours=25, *, association="OWNER", actor="owner"):
        decision = {"repository": self.repo, "ticket": ticket, "actor": "owner", "intent": "fresh", "decision": "d" * 32}
        self.github.issues[ticket]["comments"] = [{
            "id": 7, "body": generation.SHARED_PREFIX + json.dumps(decision), "created_at": leases.ago(hours),
            "author_association": association, "user": {"login": "owner"},
        }]
        timeline = [
            {"event": "commented", "id": 7, "created_at": leases.ago(hours)},
            {"event": "labeled", "label": {"name": config.LABEL_AGENT}, "actor": {"login": actor}, "created_at": leases.ago(hours)},
            {"event": "labeled", "label": {"name": config.LABEL_HUMAN}, "actor": {"login": "manager"}, "created_at": leases.ago(2)},
        ]
        self.github.timeline[ticket] = timeline
        return timeline

    def test_single_or_two_escalations_do_not_create_duplicate_ticket_trackers(self):
        self.escalation(200)
        self.assert_quiet()
        self.escalation(300)
        self.assert_quiet()
        self.escalation(400)
        [signal] = self.install.run()
        self.assertEqual(signal["kind"], "escalation")
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])
        self.assertNotEqual(signal["fingerprint"], "escalation:lease_refused")

    def test_old_unresolved_journal_does_not_file_on_upgrade(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=8 * 24)
        self.assert_quiet()

    def test_resolved_tickets_do_not_count_toward_new_repeat_threshold(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=26)
            self.requeue(ticket)
        self.escalation(500)
        self.assert_quiet()
        self.escalation(600)
        self.escalation(700)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {500, 600, 700})
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_different_ticket_set_does_not_recomment_prior_repeat_tracker(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=26)
        [first] = self.install.run()
        self.github.calls.clear()
        self.escalation(500)
        [second] = self.install.run()
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(self.github.ops("comment"), [])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_verified_cross_host_recovery_survives_later_unrelated_escalation(self):
        self.failure(200)
        self.shared_recovery(200)
        self.install.journal(escalate_row(200, "gate_failed", "unrelated later failure", at=leases.ago(2)))
        self.assert_quiet()

    def test_new_lease_after_historical_recovery_still_reports(self):
        self.failure(200)
        self.shared_recovery(200)
        new = self.failure(200, hours=1)
        [signal] = self.install.run()
        self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_untrusted_or_wrong_actor_release_never_retires_failure(self):
        for association, actor in (("NONE", "owner"), ("OWNER", "stranger")):
            with self.subTest(association=association, actor=actor):
                self.failure(200)
                self.shared_recovery(200, association=association, actor=actor)
                dispatch.configure(self.install.cfg)
                events = watch.lifecycle.read_events(dispatch.EVENTS)
                ignored, deferred = watch._unresolved_leases(self.install.cfg, events, False)
                self.assertEqual(ignored, set())
                self.assertEqual(deferred, set())

    def test_manager_release_needs_matching_applied_receipt_and_live_labels(self):
        for fields in (
            {"kind": "worker", "decision": "RETRY", "comment": 9},
            {"kind": "manager", "decision": "REWRITE", "comment": 9},
            {"kind": "manager", "decision": "RETRY", "comment": None},
        ):
            with self.subTest(fields=fields):
                self.failure(200)
                self.install.journal(
                    {"event": "manage", "ticket": 200, "at": leases.ago(25), "decision": "RETRY"},
                    {"event": "comment", "ticket": 200, "at": leases.ago(24), **fields},
                )
                self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
                events = watch.lifecycle.read_events(self.install.cfg.factory / "events.jsonl")
                dispatch.configure(self.install.cfg)
                ignored, deferred = watch._unresolved_leases(self.install.cfg, events, False)
                self.assertEqual(ignored, set())
                self.assertEqual(deferred, set())

    def test_lease_reproduce_command_selects_real_reason_or_code_rows(self):
        self.failure(200)
        [signal] = self.install.run()
        self.assertIn("lease_refused", signal["command"])
        self.assertNotIn("'\"reason\":\"lease_refuse\"'", signal["command"])

    def test_dry_run_threshold_is_provider_free(self):
        self.escalation(200)
        dispatch.configure(self.install.cfg)
        with (
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(watch.run_pass(self.install.cfg, dry_run=True), [])
        self.assertEqual(self.github.calls, [])


if __name__ == "__main__":
    unittest.main()
