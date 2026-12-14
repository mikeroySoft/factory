"""#1231 review: repeated lease admission and durable cross-host recovery."""
from __future__ import annotations

import json
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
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

    def test_old_lifecycle_lease_still_observes_and_replays_closure_recovery(self):
        self.failure(200, hours=8 * 24)
        boundary = leases.ago(8 * 24 - 1)
        self.github.issues[200].update(state="CLOSED", closedAt=boundary)
        self.assert_quiet()

        self.github.issues[200].update(state="OPEN", closedAt=None)
        self.github.unavailable = "view"
        self.assert_quiet()
        [recovery] = [
            row for row in watch.lifecycle.read_events(self.install.cfg.factory / "events.jsonl")
            if row.get("event") == "watch-lease-recovery"
        ]
        self.assertEqual(datetime.fromisoformat(recovery["resolved_at"]),
                         datetime.fromisoformat(boundary))

    def test_escalation_at_exact_repeat_cutoff_observes_own_ticket_recovery(self):
        now = datetime.now(UTC)
        cutoff = (now - timedelta(days=watch.REPEAT_DAYS)).isoformat().replace("+00:00", "Z")
        self.issue(200).update(state="CLOSED", closedAt=cutoff)
        self.install.journal(escalate_row(200, "lease_refused", "resolved at cutoff", at=cutoff))
        for ticket in (300, 400):
            self.escalation(ticket)
        with mock.patch.object(watch, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            self.assert_quiet()
        self.escalation(200)
        self.github.issues[200].update(state="OPEN", closedAt=None)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertNotIn("resolved at cutoff", [row["reason"] for row in signal["rows"]])

    def test_expired_escalation_provider_failure_does_not_block_quiet_tracker_closure(self):
        self.escalation(200, hours=8 * 24)
        self.github.issues[100].update(
            body="Fingerprint: escalation:lease_refused", labels=[{"name": config.LABEL_TRIAGE}],
        )
        self.install.journal({
            "event": "watch", "fingerprint": "escalation:lease_refused",
            "issue": 100, "repo": self.repo, "latest": leases.ago(8 * 24),
            "at": leases.ago(8 * 24 - 1),
        })

        def provider(cmd, **kwargs):
            if cmd[1:4] == ["issue", "view", "200"]:
                raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 403: unavailable")
            return self.github(cmd, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=provider):
            self.assertEqual(self.install.run(), [])
        self.assertEqual([cmd[3] for cmd in self.github.ops("close")], ["100"])
        self.assertEqual(self.github.ops("create"), [])
        self.assertEqual(self.github.ops("comment"), [])

    def test_observed_closure_survives_reopen_without_hiding_new_leases(self):
        self.failure(200, hours=26)
        self.escalation(200, hours=26)
        boundary = leases.ago(25)
        self.github.issues[200].update(state="CLOSED", closedAt=boundary)
        self.assert_quiet()

        self.github.issues[200].update(state="OPEN", closedAt=None)
        for ticket in (300, 400):
            self.escalation(ticket)
        # A refusal at the closure timestamp is resolved inclusively, even on reopen.
        self.install.journal(escalate_row(200, "lease_refused", "at closure", at=boundary))
        self.assert_quiet()
        self.assert_quiet()  # Recovery must survive another journal replay.

        self.escalation(200)
        [signal] = self.install.run()
        self.assertEqual(signal["kind"], "escalation")
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(boundary)
                            for row in signal["rows"]))
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])

    def test_unobserved_closure_survives_reopen_and_preserves_later_refusals(self):
        self.escalation(200, hours=26)
        boundary = leases.ago(25)
        self.github.timeline[200] = [
            {"event": "closed", "created_at": boundary},
            {"event": "reopened", "created_at": leases.ago(24)},
        ]
        for ticket in (300, 400):
            self.escalation(ticket)
        self.install.journal(escalate_row(200, "lease_refused", "at closure", at=boundary))
        self.assert_quiet()

        # The recovered closure must replay locally even when provider reads fail.
        self.github.unavailable = "view"
        self.assert_quiet()
        self.github.unavailable = None
        self.escalation(200)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(boundary)
                            for row in signal["rows"]))
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])

    def test_successful_owner_receipt_cannot_hide_same_second_post_generation_refusal(self):
        for microsecond in (0, 100000):
            with self.subTest(receipt_microsecond=microsecond):
                self.github = leases.LeaseGitHub()
                self.enterContext(mock.patch.object(dispatch, "run", self.github))
                install = leases.Install(self, self.repo)
                at = datetime.fromisoformat(leases.ago(1)).replace(microsecond=0)
                for ticket in (200, 300, 400):
                    self.issue(ticket)
                install.journal(
                    escalate_row(200, "lease_refused", "old fork", at=at.isoformat()),
                    {"event": "human-decision", "ticket": 200, "repository": self.repo,
                     "status": "success", "at": at.replace(microsecond=microsecond).isoformat(),
                     "action": {"name": "requeue_agent", "args": {"number": 200}}},
                    {"event": "generation", "ticket": 200, "at": at.isoformat(),
                     "generation": 2, "intent": "resume", "source": "requeue_agent"},
                    escalate_row(200, "lease_refused", "new fork after resume", at=at.isoformat()),
                    escalate_row(300, "lease_refused", "another fork", at=at.isoformat()),
                    escalate_row(400, "lease_refused", "third fork", at=at.isoformat()),
                )
                dispatch.configure(install.cfg)
                with (
                    mock.patch.object(watch, "failed_units", return_value=[]),
                    mock.patch.object(watch, "runtime_errors", return_value=[]),
                    mock.patch("builtins.print"),
                ):
                    previews = watch.run_pass(install.cfg, dry_run=True)
                self.assertEqual(self.github.calls, [])
                self.assertEqual(len(previews), 1, "the post-generation refusal must remain unresolved")
                [signal] = install.run()
                for observed in (*previews, signal):
                    self.assertEqual({row["ticket"] for row in observed["rows"]}, {200, 300, 400})
                    self.assertEqual([row["reason"] for row in observed["rows"] if row["ticket"] == 200],
                                     ["new fork after resume"])
                self.assertEqual(len(self.github.ops("create")), 1)
                self.assertEqual(self.github.ops("comment"), [])

    def test_lone_closed_escalation_stays_resolved_when_a_cohort_forms_after_reopen(self):
        self.escalation(200, hours=26)
        boundary = leases.ago(25)
        self.github.issues[200].update(state="CLOSED", closedAt=boundary)
        self.assert_quiet()

        self.github.issues[200].update(state="OPEN", closedAt=None)
        for ticket in (300, 400):
            self.escalation(ticket)
        self.assert_quiet()
        self.assert_quiet()

        self.escalation(200)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(boundary)
                            for row in signal["rows"]))
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])

    def test_same_second_generation_retires_only_preceding_journal_occurrences(self):
        at = datetime.fromisoformat(leases.ago(1)).replace(microsecond=0).isoformat()
        for ticket in (200, 300, 400):
            self.issue(ticket)
        self.install.journal(
            escalate_row(200, "lease_refused", "old fork", at=at),
            {"event": "generation", "ticket": 200, "at": at, "generation": 2,
             "intent": "resume", "source": "requeue_agent"},
            escalate_row(200, "lease_refused", "new fork after resume", at=at),
            escalate_row(300, "lease_refused", "another fork", at=at),
            escalate_row(400, "lease_refused", "third fork", at=at),
        )
        dispatch.configure(self.install.cfg)
        with (
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
            mock.patch("builtins.print"),
        ):
            [preview] = watch.run_pass(self.install.cfg, dry_run=True)
        self.assertEqual(self.github.calls, [])
        [signal] = self.install.run()
        for observed in (preview, signal):
            self.assertEqual({row["ticket"] for row in observed["rows"]}, {200, 300, 400})
            self.assertEqual([row["reason"] for row in observed["rows"] if row["ticket"] == 200],
                             ["new fork after resume"])
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])

    def test_reobserved_closure_does_not_duplicate_or_regress_recovery_audit(self):
        for hours in (25, 24):
            with self.subTest(saved_boundary_hours=hours):
                install = leases.Install(self, self.repo)
                self.issue(200)
                boundary = leases.ago(25)
                saved = {
                    "event": "watch-lease-recovery", "ticket": 200, "repository": self.repo,
                    "source": "closure", "resolved_at": boundary if hours == 25 else leases.ago(hours),
                    "at": leases.ago(23),
                }
                new = leases.exit_row("ticket", "mechanism_failure", "lease_refused",
                                      at=leases.ago(1), ticket=200)
                install.journal(
                    leases.exit_row("ticket", "mechanism_failure", "lease_refused",
                                    at=leases.ago(26), ticket=200),
                    saved, new,
                )
                self.github.issues[200].update(state="CLOSED", closedAt=boundary)
                [signal] = install.run()
                self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
                recoveries = [
                    row for row in watch.lifecycle.read_events(install.cfg.factory / "events.jsonl")
                    if row.get("event") == "watch-lease-recovery"
                ]
                self.assertEqual(recoveries, [saved])
                self.github.calls.clear()

    def test_in_window_legacy_filing_does_not_duplicate_reported_cohort(self):
        boundary = leases.ago(25)
        for ticket in (200, 300):
            self.escalation(ticket, hours=26)
        self.issue(400)
        self.install.journal(
            escalate_row(400, "lease_refused", "last reported fork", at=boundary),
            {"event": "watch", "fingerprint": "escalation:lease_refused",
             "issue": 100, "repo": self.repo, "commented": True,
             "latest": boundary, "at": leases.ago(24)},
        )
        self.github.issues[100]["body"] = "Fingerprint: escalation:lease_refused\n\nOld tracker"
        self.assert_quiet()
        self.assert_quiet()

    def test_legacy_filing_excludes_only_evidence_at_or_before_its_latest(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=26)
        self.install.journal({
            "event": "watch", "fingerprint": "escalation:lease_refused",
            "issue": 100, "repo": self.repo, "commented": True,
            "latest": leases.ago(25), "at": leases.ago(1),
        })
        self.github.issues[100]["body"] = "Fingerprint: escalation:lease_refused\n\nOld tracker"
        # Unreported refusals may predate posting time, but follow its evidence cutoff.
        for ticket in (200, 300):
            self.escalation(ticket, hours=2)
        self.assert_quiet()  # Old evidence must not supply the third ticket.
        self.escalation(400, hours=2)
        [signal] = self.install.run()
        self.assertEqual(signal["kind"], "escalation")
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(leases.ago(3))
                            for row in signal["rows"]))
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])
        self.assertNotEqual(signal["fingerprint"], "escalation:lease_refused")

    def test_legacy_tracker_closing_time_does_not_hide_unreported_recurrence(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=26)
        self.install.journal(
            {"event": "watch", "fingerprint": "escalation:lease_refused",
             "issue": 100, "repo": self.repo, "commented": True,
             "latest": leases.ago(25), "at": leases.ago(24)},
            {"event": "watch", "fingerprint": "escalation:lease_refused",
             "issue": 100, "repo": self.repo, "closed": True,
             "latest": leases.ago(1), "at": leases.ago(1)},
        )
        self.github.issues[100].update(state="CLOSED", closedAt=leases.ago(1))
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=2)
        [signal] = self.install.run()
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertTrue(all(datetime.fromisoformat(row["at"]) > datetime.fromisoformat(leases.ago(3))
                            for row in signal["rows"]))
        self.assertEqual(len(self.github.ops("create")), 1)
        self.assertEqual(self.github.ops("comment"), [])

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
        self.assert_quiet()
        self.escalation(600)
        self.escalation(700)
        [second] = self.install.run()
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual({row["ticket"] for row in second["rows"]}, {500, 600, 700})
        self.assertEqual(self.github.ops("comment"), [])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_verified_cross_host_recovery_survives_later_unrelated_escalation(self):
        self.failure(200)
        self.shared_recovery(200)
        self.install.journal(escalate_row(200, "gate_failed", "unrelated later failure", at=leases.ago(2)))
        self.assert_quiet()

    def test_verified_manager_recovery_survives_later_human_escalation(self):
        self.failure(200)
        self.escalation(200, hours=26)
        self.install.journal(
            {"event": "manage", "ticket": 200, "at": leases.ago(25), "decision": "RETRY"},
            {"event": "comment", "ticket": 200, "at": leases.ago(25),
             "kind": "manager", "decision": "RETRY", "comment": 1050},
        )
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        self.assert_quiet()

        self.github.calls.clear()
        self.github.issues[200]["labels"] = [{"name": config.LABEL_HUMAN}]
        self.install.journal(escalate_row(200, "gate_failed", "unrelated later failure", at=leases.ago(2)))
        self.escalation(300)
        self.escalation(400)
        self.assert_quiet()

        # A new lease after that release still reports, independently of the old rows.
        new = self.failure(200, hours=1)
        [signal] = self.install.run()
        self.assertEqual(signal["kind"], "lifecycle")
        self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_manager_recovery_before_first_watch_survives_later_human_escalation(self):
        self.failure(200)
        self.escalation(200, hours=26)
        at = leases.ago(25)
        self.install.journal(
            {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"},
            {"event": "comment", "ticket": 200, "at": at,
             "kind": "manager", "decision": "RETRY", "comment": 1050},
            escalate_row(200, "gate_failed", "unrelated later failure", at=leases.ago(2)),
        )
        self.github.issues[200]["comments"] = [{
            "id": 1050, "body": "Factory manager: retry with corrected guidance",
            "user": {"login": "manager"}, "created_at": at,
        }]
        boundary = leases.ago(24)
        self.github.timeline[200] = [
            {"event": "commented", "id": 1050, "created_at": at},
            {"event": "unlabeled", "label": {"name": config.LABEL_HUMAN},
             "actor": {"login": "manager"}, "created_at": at},
            {"event": "labeled", "label": {"name": config.LABEL_AGENT},
             "actor": {"login": "manager"}, "created_at": boundary},
            {"event": "labeled", "label": {"name": config.LABEL_HUMAN},
             "actor": {"login": "manager"}, "created_at": leases.ago(2)},
        ]
        self.escalation(300)
        self.escalation(400)
        self.assert_quiet()
        [recovery] = [
            row for row in watch.lifecycle.read_events(dispatch.EVENTS)
            if row.get("event") == "watch-lease-recovery"
        ]
        self.assertEqual(datetime.fromisoformat(recovery["resolved_at"]),
                         datetime.fromisoformat(boundary))

        new = self.failure(200, hours=1)
        [signal] = self.install.run()
        self.assertEqual(signal["kind"], "lifecycle")
        self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_historical_manager_recovery_requires_receipt_author_and_complete_release(self):
        failure = self.failure(200)
        at = leases.ago(25)
        choice = {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"}
        receipt = {"event": "comment", "ticket": 200, "at": at,
                   "kind": "manager", "decision": "RETRY", "comment": 1050}
        posted = {"event": "commented", "id": 1050, "created_at": at}
        remove = {"event": "unlabeled", "label": {"name": config.LABEL_HUMAN},
                  "actor": {"login": "manager"}, "created_at": at}
        add = {"event": "labeled", "label": {"name": config.LABEL_AGENT},
               "actor": {"login": "manager"}, "created_at": at}
        self.github.issues[200]["comments"] = [{
            "id": 1050, "body": "Anything: receipt identity, not prose, proves its provenance.",
            "user": {"login": "manager"}, "created_at": at,
        }]
        dispatch.configure(self.install.cfg)
        cases = [
            ("no choice", [failure, receipt], [posted, remove, add]),
            ("no receipt", [failure, choice], [posted, remove, add]),
            ("wrong receipt", [failure, choice, {**receipt, "comment": 1051}], [posted, remove, add]),
            ("PR choice", [failure, {**choice, "pr": 99}, receipt], [posted, remove, add]),
            ("wrong ticket receipt", [failure, choice, {**receipt, "ticket": 201}], [posted, remove, add]),
            ("wrong timeline comment", [failure, choice, receipt], [{**posted, "id": 1051}, remove, add]),
            ("missing comment event", [failure, choice, receipt], [remove, add]),
            ("missing label addition", [failure, choice, receipt], [posted, remove]),
            ("missing human removal", [failure, choice, receipt], [posted, add]),
            ("wrong label actor", [failure, choice, receipt],
             [posted, remove, {**add, "actor": {"login": "stranger"}}]),
            ("wrong removal actor", [failure, choice, receipt],
             [posted, {**remove, "actor": {"login": "stranger"}}, add]),
            ("label before comment", [failure, choice, receipt], [add, posted, remove]),
            ("intervening escalation", [failure, choice, receipt],
             [posted, remove, {**add, "label": {"name": config.LABEL_HUMAN}}, add]),
            ("backdated release", [failure, choice, receipt],
             [posted, remove, {**add, "created_at": leases.ago(27)}]),
        ]
        for name, events, timeline in cases:
            with self.subTest(name=name):
                self.github.timeline[200] = timeline
                self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False),
                                 (set(), set()))
        self.assertFalse(any(
            row.get("event") == "watch-lease-recovery"
            for row in watch.lifecycle.read_events(dispatch.EVENTS)
        ))

        self.github.timeline[200] = [posted, remove, add]
        for user in ({}, {"login": "other"}):
            with self.subTest(user=user):
                self.github.issues[200]["comments"][0]["user"] = user
                self.assertEqual(watch._unresolved_leases(
                    self.install.cfg, [failure, choice, receipt], False,
                ), (set(), set()))
        self.github.issues[200]["comments"][0]["user"] = {"login": "manager"}

        # Both GitHub edit orderings complete the same release, inclusively at its boundary.
        equal = {**failure, "at": at}
        newer = {**failure, "at": leases.ago(24)}
        for transitions in ([remove, add], [add, remove]):
            with self.subTest(transitions=transitions):
                self.github.timeline[200] = [posted, *transitions]
                self.assertEqual(watch._unresolved_leases(
                    self.install.cfg, [failure, equal, newer, choice, receipt], False,
                ), ({id(failure), id(equal)}, set()))
        # Reconstructing a release is still forbidden in provider-free dry runs.
        self.github.calls.clear()
        self.assertEqual(watch._unresolved_leases(
            self.install.cfg, [failure, choice, receipt], True,
        ), (set(), set()))
        self.assertEqual(self.github.calls, [])

    def test_agent_label_removal_cancels_pending_manager_release(self):
        failure = self.failure(200)
        at = leases.ago(25)
        choice = {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"}
        receipt = {"event": "comment", "ticket": 200, "at": at,
                   "kind": "manager", "decision": "RETRY", "comment": 1050}
        posted = {"event": "commented", "id": 1050, "created_at": at}
        add = {"event": "labeled", "label": {"name": config.LABEL_AGENT},
               "actor": {"login": "manager"}, "created_at": at}
        undo = {**add, "event": "unlabeled"}
        remove = {**undo, "label": {"name": config.LABEL_HUMAN}}
        self.github.issues[200]["comments"] = [{
            "id": 1050, "user": {"login": "manager"}, "created_at": at,
        }]
        self.github.timeline[200] = [posted, add, undo, remove]
        dispatch.configure(self.install.cfg)
        events = [failure, choice, receipt]
        self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False),
                         (set(), set()))
        self.assertFalse(any(
            row.get("event") == "watch-lease-recovery"
            for row in watch.lifecycle.read_events(dispatch.EVENTS)
        ))

        # A wrong-actor attempt must not stop observation of a later genuine release.
        refused, later = leases.ago(24), leases.ago(23)
        self.github.issues[200]["comments"].extend([
            {"id": 1051, "user": {"login": "manager"}, "created_at": refused},
            {"id": 1052, "user": {"login": "manager"}, "created_at": later},
        ])
        self.github.timeline[200].extend([
            {**posted, "id": 1051, "created_at": refused},
            {**add, "actor": {"login": "stranger"}, "created_at": refused},
            {**posted, "id": 1052, "created_at": later},
            {**remove, "created_at": later}, {**add, "created_at": later},
        ])
        newer = {**failure, "at": leases.ago(1)}
        events.extend([
            newer, {**choice, "at": refused}, {**receipt, "comment": 1051, "at": refused},
            {**choice, "at": later}, {**receipt, "comment": 1052, "at": later},
        ])
        self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False),
                         ({id(failure)}, set()))

    def test_reobserved_manager_release_does_not_duplicate_or_regress_recovery_audit(self):
        for number, (mode, newer_recovery) in enumerate(
            (("live", False), ("live", True), ("historical", False), ("historical", True)),
            start=200,
        ):
            with self.subTest(mode=mode, newer_recovery=newer_recovery):
                install = leases.Install(self, self.repo)
                issue = self.issue(number, label=config.LABEL_AGENT)
                at = leases.ago(25)
                old = leases.exit_row("ticket", "mechanism_failure", "lease_refused",
                                      at=leases.ago(26), ticket=number)
                install.journal(
                    old, {"event": "manage", "ticket": number, "at": at, "decision": "RETRY"},
                    {"event": "comment", "ticket": number, "at": at,
                     "kind": "manager", "decision": "RETRY", "comment": 1050},
                )
                self.assertEqual(install.run(), [])
                def recovery_audit(install):
                    return [
                        row for row in watch.lifecycle.read_events(install.cfg.factory / "events.jsonl")
                        if row.get("event") == "watch-lease-recovery"
                    ]
                saved = recovery_audit(install)
                self.assertEqual([datetime.fromisoformat(row["resolved_at"]) for row in saved],
                                 [datetime.fromisoformat(at)])
                if newer_recovery:
                    install.journal({
                        "event": "human-decision", "ticket": number, "repository": self.repo,
                        "at": leases.ago(24), "status": "success",
                        "action": {"name": "requeue_agent", "args": {"number": number}},
                    })
                issue["comments"] = [{
                    "id": 1050, "user": {"login": "manager"}, "created_at": at,
                }]
                self.github.timeline[number] = [
                    {"event": "commented", "id": 1050, "created_at": at},
                    {"event": "unlabeled", "label": {"name": config.LABEL_HUMAN},
                     "actor": {"login": "manager"}, "created_at": at},
                    {"event": "labeled", "label": {"name": config.LABEL_AGENT},
                     "actor": {"login": "manager"}, "created_at": at},
                ]
                if mode == "historical":
                    issue["labels"] = [{"name": config.LABEL_HUMAN}]
                new = leases.exit_row("ticket", "mechanism_failure", "lease_refused",
                                      at=leases.ago(1), ticket=number)
                install.journal(new)
                self.github.calls.clear()
                [signal] = install.run()
                self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
                self.assertEqual(len(self.github.ops("create")), 1)
                # Reobserving old evidence must not claim another recovery or regress the audit.
                self.assertEqual(recovery_audit(install), saved)

    def test_new_lease_after_historical_recovery_still_reports(self):
        self.failure(200)
        self.shared_recovery(200)
        new = self.failure(200, hours=1)
        [signal] = self.install.run()
        self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_untrusted_or_wrong_actor_release_never_retires_failure(self):
        for association, actor in (("NONE", "owner"), ("OWNER", "stranger"), ("OWNER", "aaa")):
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
        failure = self.failure(200)
        self.install.journal(escalate_row(200, "lease_refused", "fork", at=leases.ago(1)))
        self.install.journal(escalate_row(300, "gate_failed", "other failure", at=leases.ago(1)))
        [signal] = self.install.run()
        result = subprocess.run(signal["command"], shell=True, cwd=self.install.cfg.root,
                                text=True, capture_output=True, check=True)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["execution_id"], failure["execution_id"])
        self.assertEqual(rows[1]["code"], "lease_refused")

    def test_recovery_boundary_includes_equal_timestamp_but_not_new_failure(self):
        at = leases.ago(25)
        before, equal, after = self.failure(200, 26), self.failure(200, 25), self.failure(200, 24)
        # Pin equality exactly rather than depending on separate clock reads.
        events = [before, {**equal, "at": at}, after, {
            "event": "human-decision", "at": at, "status": "success",
            "action": {"name": "requeue_agent", "args": {"number": 200}},
        }]
        dispatch.configure(self.install.cfg)
        ignored, deferred = watch._unresolved_leases(self.install.cfg, events, False)
        self.assertEqual(ignored, {id(events[0]), id(events[1])})
        self.assertEqual(deferred, set())

    def test_provider_recovery_does_not_replay_fresh_for_admission(self):
        self.failure(200)
        timeline = self.shared_recovery(200)
        comments = self.github.issues[200]["comments"]
        self.assertIsNone(generation.shared_requeue(comments, timeline, self.repo, 200))
        release = generation.shared_requeue(comments, timeline, self.repo, 200, historical=True)
        self.assertEqual(release["released_at"], timeline[1]["created_at"])
        # An unauthenticated later release cannot erase an already verified recovery.
        timeline.append({"event": "labeled", "label": {"name": config.LABEL_AGENT},
                         "actor": {"login": "stranger"}, "created_at": leases.ago(1)})
        self.assert_quiet()

    def test_recovery_failure_cannot_close_a_reported_repeat_cohort(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket, hours=26)
        [signal] = self.install.run()
        filing = self.install.watch_rows()[-1]
        self.install.journal({**filing, "at": leases.ago(25)})
        self.github.calls.clear()
        self.github.unavailable = "/timeline"
        with mock.patch.object(dispatch, "log"):
            self.install.run()
        self.assertEqual(self.github.ops("close"), [])
        self.assertFalse(any(r.get("closed") for r in self.install.watch_rows()))
        self.assertEqual(filing["lease_tickets"], [200, 300, 400])
        self.assertEqual(filing["fingerprint"], signal["fingerprint"])

    def test_other_repository_recovery_cannot_retire_local_failures(self):
        failure = self.failure(200)
        for repo in ("aaa/repo", "zzz/repo"):
            with self.subTest(repo=repo):
                events = [failure, {
                    "event": "human-decision", "at": leases.ago(25), "repository": repo,
                    "status": "success", "action": {"name": "requeue_agent", "args": {"number": 200}},
                }]
                dispatch.configure(self.install.cfg)
                self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False), (set(), set()))

    def test_manager_receipt_boundary_and_live_release_are_both_required(self):
        failure = self.failure(200)
        at = leases.ago(25)
        choice = {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"}
        receipt = {"event": "comment", "ticket": 200, "at": at, "kind": "manager", "decision": "RETRY", "comment": 1050}
        dispatch.configure(self.install.cfg)
        for labels in ([config.LABEL_AGENT], [], [config.LABEL_HUMAN], [config.LABEL_AGENT, config.LABEL_HUMAN]):
            with self.subTest(labels=labels):
                self.github.issues[200]["labels"] = [{"name": label} for label in labels]
                ignored, deferred = watch._unresolved_leases(self.install.cfg, [failure, choice, receipt], False)
                self.assertEqual(ignored, {id(failure)} if labels == [config.LABEL_AGENT] else set())
                self.assertEqual(deferred, set())
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        early = {**receipt, "at": leases.ago(27)}
        self.assertEqual(watch._unresolved_leases(self.install.cfg, [failure, choice, early], False), (set(), set()))

    def test_saved_manager_recovery_replays_inclusively_without_live_labels(self):
        failure = self.failure(200)
        at = leases.ago(25)
        resolution = [
            {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"},
            {"event": "comment", "ticket": 200, "at": at, "kind": "manager",
             "decision": "RETRY", "comment": 1050},
        ]
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        dispatch.configure(self.install.cfg)
        self.assertEqual(watch._unresolved_leases(
            self.install.cfg, [failure, *resolution], False,
        ), ({id(failure)}, set()))
        [recovery] = [
            row for row in watch.lifecycle.read_events(dispatch.EVENTS)
            if row.get("event") == "watch-lease-recovery"
        ]
        self.assertEqual((recovery["ticket"], recovery["repository"], recovery["source"]),
                         (200, self.repo, "manager"))
        self.assertEqual(datetime.fromisoformat(recovery["resolved_at"]),
                         datetime.fromisoformat(at))

        self.github.issues[200]["labels"] = [{"name": config.LABEL_HUMAN}]
        self.github.calls.clear()
        equal = {**failure, "at": at}
        after = self.failure(200, hours=24)
        events = [failure, equal, after, recovery]
        # A saved boundary is local evidence even in a provider-free dry run.
        self.assertEqual(watch._unresolved_leases(self.install.cfg, events, True),
                         ({id(failure), id(equal)}, set()))
        self.assertEqual(self.github.calls, [])
        # Without the newer lease, even a real pass needs no current provider state.
        self.github.unavailable = "view"
        self.assertEqual(watch._unresolved_leases(self.install.cfg, [failure, recovery], False),
                         ({id(failure)}, set()))
        self.assertEqual(self.github.calls, [])

    def test_manager_recovery_is_not_recorded_in_dry_run_or_without_applied_labels(self):
        failure = self.failure(200)
        resolution = [
            {"event": "manage", "ticket": 200, "at": leases.ago(25), "decision": "RETRY"},
            {"event": "comment", "ticket": 200, "at": leases.ago(25), "kind": "manager",
             "decision": "RETRY", "comment": 1050},
        ]
        dispatch.configure(self.install.cfg)
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        self.assertEqual(watch._unresolved_leases(
            self.install.cfg, [failure, *resolution], True,
        ), (set(), set()))
        self.assertEqual(self.github.calls, [])
        self.github.issues[200]["labels"] = [{"name": config.LABEL_HUMAN}]
        self.assertEqual(watch._unresolved_leases(
            self.install.cfg, [failure, *resolution], False,
        ), (set(), set()))
        self.assertFalse(any(
            row.get("event") == "watch-lease-recovery"
            for row in watch.lifecycle.read_events(dispatch.EVENTS)
        ))

    def test_saved_manager_recovery_is_bound_to_repository_and_ticket(self):
        failure = self.failure(200)
        dispatch.configure(self.install.cfg)
        for repo, ticket in (("other/repo", 200), (None, 200), (self.repo, 201)):
            with self.subTest(repo=repo, ticket=ticket):
                recovery = {
                    "event": "watch-lease-recovery", "source": "manager",
                    "repository": repo, "ticket": ticket, "resolved_at": leases.ago(25),
                }
                self.assertEqual(watch._unresolved_leases(
                    self.install.cfg, [failure, recovery], True,
                ), (set(), set()))

    def test_closure_resolves_only_prior_failures(self):
        failure = self.failure(200, 25)
        self.github.issues[200].update(state="CLOSED", closedAt=failure["at"])
        dispatch.configure(self.install.cfg)
        self.assertEqual(watch._unresolved_leases(self.install.cfg, [failure], False), ({id(failure)}, set()))
        newer = self.failure(200, 24)
        ignored, deferred = watch._unresolved_leases(self.install.cfg, [failure, newer], False)
        self.assertEqual(ignored, {id(failure)})
        self.assertEqual(deferred, set())

    def test_nonlease_rows_and_ticketless_lease_rows_keep_their_original_reporting(self):
        for row in (
            {"event": "attempt", "ticket": 200, "reason": "lease_refused"},
            {"event": "escalate", "ticket": 200, "code": "gate_failed", "reason": "lease_refused"},
            {"event": "lifecycle", "kind": "exit", "outcome": "completed", "reason": "lease_refused"},
        ):
            self.assertFalse(watch._lease_failure(row))
        dispatch.configure(self.install.cfg)
        rows = [
            {"event": "lifecycle", "kind": "exit", "outcome": "mechanism_failure", "ticket": None,
             "reason": "lease_refused", "at": leases.ago(1)},
            {"event": "lifecycle", "kind": "exit", "outcome": "mechanism_failure", "ticket": 200,
             "reason": "KeyError: other failure", "at": leases.ago(1)},
        ]
        with mock.patch.object(watch, "failed_units", return_value=[]), mock.patch.object(watch, "runtime_errors", return_value=[]):
            signals = watch.signals(self.install.cfg, rows)
        self.assertEqual({signal["fingerprint"] for signal in signals}, {
            watch.fingerprint("lifecycle", "lease_refused"), watch.fingerprint("lifecycle", "KeyError: other failure"),
        })
        self.assertEqual({signal["stage"] for signal in signals}, {"None"})

    def test_applied_recovery_is_not_deferred_by_unneeded_provider_reads(self):
        for boundary in ("generation", "manager"):
            for hours in (25, 26):
                with self.subTest(boundary=boundary, hours=hours):
                    failure = self.failure(200, hours)
                    at = failure["at"] if hours == 25 else leases.ago(25)
                    if boundary == "generation":
                        resolution = [{"event": "generation", "ticket": 200, "at": at}]
                        self.github.unavailable = "view"
                    else:
                        resolution = [
                            {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"},
                            {"event": "comment", "ticket": 200, "at": at, "kind": "manager", "decision": "RETRY", "comment": 1050},
                        ]
                        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
                        self.github.unavailable = "/timeline"
                    dispatch.configure(self.install.cfg)
                    ignored, deferred = watch._unresolved_leases(self.install.cfg, [failure, *resolution], False)
                    self.assertEqual(ignored, {id(failure)})
                    self.assertEqual(deferred, set(), "already verified recovery must not defer closure")

    def test_pr_manager_decision_and_nonreleasing_choice_do_not_retire_ticket_failure(self):
        failure = self.failure(200)
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        for choice in ({"decision": "RETRY", "pr": 99}, {"decision": "FIX"}, {"decision": "ESCALATE"}):
            with self.subTest(choice=choice):
                events = [failure,
                    {"event": "manage", "ticket": 200, "at": leases.ago(25), **choice},
                    {"event": "comment", "ticket": 200, "at": leases.ago(24), "kind": "manager", "decision": choice["decision"], "comment": 1050},
                ]
                dispatch.configure(self.install.cfg)
                self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False), (set(), set()))

    def test_comment_before_manager_choice_cannot_retire_failure(self):
        failure = self.failure(200, 28)
        self.github.issues[200]["labels"] = [{"name": config.LABEL_AGENT}]
        events = [
            failure,
            {"event": "manage", "ticket": 200, "at": leases.ago(25), "decision": "RETRY"},
            {"event": "comment", "ticket": 200, "at": leases.ago(26), "kind": "manager", "decision": "RETRY", "comment": 1050},
        ]
        dispatch.configure(self.install.cfg)
        self.assertEqual(watch._unresolved_leases(self.install.cfg, events, False), (set(), set()))

    def test_unrelated_failure_is_not_suppressed_when_lease_recovery_is_unavailable(self):
        self.failure(200)
        row = {"event": "lifecycle", "kind": "exit", "outcome": "mechanism_failure", "ticket": 300,
               "reason": "KeyError: unrelated", "at": leases.ago(1)}
        self.install.journal(row)
        self.github.unavailable = "view"
        with mock.patch.object(dispatch, "log"):
            [signal] = self.install.run()
        self.assertEqual(signal["key"], "KeyError: unrelated")
        self.assertEqual(signal["rows"][0]["ticket"], 300)

    def test_deferred_lease_does_not_block_closing_unrelated_tracker(self):
        self.failure(200)
        self.github.unavailable = "view"
        self.issue(300, body="Fingerprint: unrelated", label=config.LABEL_TRIAGE)
        self.install.journal({"event": "watch", "fingerprint": "unrelated", "issue": 300, "repo": self.repo,
                              "at": leases.ago(26), "latest": leases.ago(27)})
        # Only lease issue reads fail, not the unrelated tracker's closing read.
        original = self.github.__call__
        def provider(cmd, **kwargs):
            if cmd[1:4] == ["issue", "view", "300"]:
                self.github.unavailable = None
                try:
                    return original(cmd, **kwargs)
                finally:
                    self.github.unavailable = "view"
            return original(cmd, **kwargs)
        with mock.patch.object(dispatch, "run", provider), mock.patch.object(dispatch, "log"):
            self.install.run()
        self.assertEqual([cmd[3] for cmd in self.github.ops("close")], ["300"])

    def test_commenting_install_never_closes_another_install_tracker(self):
        self.issue(300, body="Fingerprint: other-host", label=config.LABEL_TRIAGE)
        self.install.journal({"event": "watch", "fingerprint": "other-host", "issue": 300, "repo": self.repo,
                              "at": leases.ago(26), "latest": leases.ago(27), "commented": True})
        self.assert_quiet()
        self.assertEqual(self.github.ops("close"), [])

    def test_ineligible_filing_does_not_prevent_closing_a_later_quiet_tracker(self):
        for closed in (False, True):
            with self.subTest(closed=closed):
                self.github.calls.clear()
                self.issue(300, body="Fingerprint: first", label=config.LABEL_TRIAGE)
                self.issue(400, body="Fingerprint: second", label=config.LABEL_TRIAGE)
                self.install.journal(
                    {"event": "watch", "fingerprint": "first", "issue": 300, "repo": self.repo,
                     "at": leases.ago(26), "latest": leases.ago(27), "commented": not closed, "closed": closed},
                    {"event": "watch", "fingerprint": "second", "issue": 400, "repo": self.repo,
                     "at": leases.ago(26), "latest": leases.ago(27)},
                )
                self.install.run()
                self.assertEqual([cmd[3] for cmd in self.github.ops("close")], ["400"])

    def test_ticketless_failure_does_not_prevent_resolving_later_ticketed_failure(self):
        self.install.journal({"event": "lifecycle", "kind": "exit", "outcome": "mechanism_failure",
                              "reason": "lease_refused", "ticket": None, "at": leases.ago(26)})
        self.failure(200)
        self.requeue(200)
        [signal] = self.install.run()
        self.assertEqual([row["ticket"] for row in signal["rows"]], [None])

    def test_repeated_lease_reproduce_command_selects_only_lease_escalations(self):
        for ticket in (200, 300, 400):
            self.escalation(ticket)
        self.install.journal(escalate_row(500, "gate_failed", "other failure", at=leases.ago(1)))
        [signal] = self.install.run()
        result = subprocess.run(signal["command"], shell=True, cwd=self.install.cfg.root,
                                text=True, capture_output=True, check=True)
        self.assertEqual({json.loads(line)["ticket"] for line in result.stdout.splitlines()}, {200, 300, 400})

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

    def test_provider_release_preserves_same_second_post_generation_refusal(self):
        at = datetime.fromisoformat(leases.ago(1)).replace(microsecond=0).isoformat()
        for ticket in (200, 300, 400):
            self.issue(ticket)
        timeline = self.shared_recovery(200, hours=1)
        for event in timeline[:2]:
            event["created_at"] = at
        timeline[-1]["created_at"] = (datetime.fromisoformat(at) + timedelta(seconds=1)).isoformat()
        self.github.issues[200]["comments"][0]["created_at"] = at
        old = escalate_row(200, "lease_refused", "old fork", at=at)
        new = escalate_row(200, "lease_refused", "new fork after resume", at=at)
        self.install.journal(
            old,
            {"event": "generation", "ticket": 200, "at": at, "generation": 2,
             "intent": "fresh", "source": "requeue_agent", "decision": "d" * 32},
            new,
            escalate_row(300, "lease_refused", "another fork", at=at),
            escalate_row(400, "lease_refused", "third fork", at=at),
        )
        # Recovery from the same release must not overwrite known journal order.
        signals = self.install.run()
        self.assertEqual(len(signals), 1, "provider recovery must preserve the new unresolved cohort")
        [signal] = signals
        self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
        self.assertEqual([row for row in signal["rows"] if row["ticket"] == 200], [new])
        self.assertEqual(self.github.ops("comment"), [])
        self.assertEqual(len(self.github.ops("create")), 1)
        # Replaying the verified provider boundary must preserve that ordering too.
        dispatch.configure(self.install.cfg)
        rows = watch.lifecycle.read_events(dispatch.EVENTS)
        ignored, deferred = watch._unresolved_leases(self.install.cfg, rows, True)
        self.assertEqual([row["reason"] for row in rows
                          if row.get("ticket") == 200 and watch._lease_failure(row) and id(row) not in ignored],
                         ["new fork after resume"])
        self.assertEqual(deferred, set())

    def test_shared_owner_recovery_replays_after_receipt_invalidated_or_removed(self):
        self.failure(200)
        self.shared_recovery(200)
        self.assert_quiet()
        for ticket in (300, 400):
            self.escalation(ticket)
        comment = self.github.issues[200]["comments"][0]
        comment["body"] = generation.SHARED_PREFIX + "{}"
        self.assert_quiet()
        self.github.issues[200]["comments"] = []
        self.assert_quiet()
        # The durable boundary retires only the old lease, not a later refusal.
        new = self.failure(200, hours=1)
        [signal] = self.install.run()
        self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
        self.assertEqual(len(self.github.ops("create")), 1)

    def test_repeat_window_uses_chronological_whole_second_cutoff(self):
        base = datetime.now(UTC).replace(microsecond=0)
        for clock_microsecond, row_microsecond, expected in (
            (500000, 0, False),  # A production whole-second row is already expired.
            (0, 0, True),       # Exactly at the cutoff is inclusive.
            (0, 1, True),       # A fractional row is newer, despite sorting before Z.
        ):
            with self.subTest(clock_microsecond=clock_microsecond, row_microsecond=row_microsecond):
                now = base.replace(microsecond=clock_microsecond)
                at = (base - timedelta(days=watch.REPEAT_DAYS)).replace(
                    microsecond=row_microsecond,
                ).isoformat().replace("+00:00", "Z")
                rows = [escalate_row(ticket, "lease_refused", "fork", at=at)
                        for ticket in (200, 300, 400)]
                with (
                    mock.patch.object(watch, "datetime", wraps=datetime) as clock,
                    mock.patch.object(watch, "failed_units", return_value=[]),
                    mock.patch.object(watch, "runtime_errors", return_value=[]),
                ):
                    clock.now.return_value = now
                    signals = watch.signals(self.install.cfg, rows)
                self.assertEqual([signal["lease_tickets"] for signal in signals],
                                 [[200, 300, 400]] if expected else [])

    def test_historical_closure_cannot_regress_recovery_or_use_unrelated_events(self):
        for saved_hours in (25, 24):
            with self.subTest(saved_hours=saved_hours):
                install = leases.Install(self, self.repo)
                self.issue(200)
                boundary = leases.ago(25)
                saved = {
                    "event": "watch-lease-recovery", "ticket": 200, "repository": self.repo,
                    "source": "closure", "resolved_at": boundary if saved_hours == 25 else leases.ago(24),
                    "at": leases.ago(23),
                }
                new = leases.exit_row("ticket", "mechanism_failure", "lease_refused",
                                     at=leases.ago(1), ticket=200)
                install.journal(
                    leases.exit_row("ticket", "mechanism_failure", "lease_refused",
                                   at=leases.ago(26), ticket=200),
                    saved, new,
                )
                self.github.timeline[200] = [
                    {"event": "closed", "created_at": boundary},
                    {"event": "reopened", "created_at": leases.ago(23)},
                    {"event": "assigned", "created_at": leases.ago(0)},
                ]
                signals = install.run()
                self.assertEqual(len(signals), 1, "unrelated timeline activity cannot resolve the new lease")
                [signal] = signals
                self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
                self.assertEqual(
                    [row for row in watch.lifecycle.read_events(install.cfg.factory / "events.jsonl")
                     if row.get("event") == "watch-lease-recovery"],
                    [saved],
                )
                self.github.calls.clear()

    def test_historical_manager_release_cannot_regress_newer_owner_recovery(self):
        self.failure(200)
        at = leases.ago(25)
        saved = {
            "event": "watch-lease-recovery", "ticket": 200, "repository": self.repo,
            "source": "owner", "resolved_at": leases.ago(24), "at": leases.ago(23),
        }
        self.install.journal(
            {"event": "manage", "ticket": 200, "at": at, "decision": "RETRY"},
            {"event": "comment", "ticket": 200, "at": at, "kind": "manager",
             "decision": "RETRY", "comment": 1050},
            saved,
        )
        self.github.issues[200]["comments"] = [{
            "id": 1050, "user": {"login": "manager"}, "created_at": at,
        }]
        self.github.timeline[200] = [
            {"event": "commented", "id": 1050, "created_at": at},
            {"event": "unlabeled", "label": {"name": config.LABEL_HUMAN},
             "actor": {"login": "manager"}, "created_at": at},
            {"event": "labeled", "label": {"name": config.LABEL_AGENT},
             "actor": {"login": "manager"}, "created_at": at},
        ]
        new = self.failure(200, hours=1)
        [signal] = self.install.run()
        self.assertEqual([row["execution_id"] for row in signal["rows"]], [new["execution_id"]])
        self.assertEqual(
            [row for row in watch.lifecycle.read_events(dispatch.EVENTS)
             if row.get("event") == "watch-lease-recovery"],
            [saved],
        )


if __name__ == "__main__":
    unittest.main()
