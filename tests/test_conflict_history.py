"""Conflict rounds follow authenticated provider history when land changes hosts."""
import copy
import json
import subprocess
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from factory import config, dispatch, generation, lifecycle, manage
from tests import test_host_claim_context
from tests import test_refresh_conflict as refresh

LOGIN = "factory"


def comment(number, body, login=LOGIN, association="MEMBER"):
    return {"id": number, "body": body, "user": {"login": login},
            "author_association": association, "created_at": "2026-12-13T00:00:00Z"}


def conflict(number, round_number, **kwargs):
    return comment(number, f"Factory requeue: nonce=claim-{number}\n"
                   f"## Refresh conflict, round {round_number}\n\nPR #102 conflicts.", **kwargs)


def commented(row):
    return {"event": "commented", "id": row["id"]}


def labeled(name, actor=LOGIN):
    return {"event": "labeled", "label": {"name": name}, "actor": {"login": actor}}


def guarded(number=20, actor="alice"):
    return comment(number, generation.SHARED_PREFIX + json.dumps({
        "repository": "acme/widgets", "ticket": 9, "actor": actor,
        "decision": "a" * 32, "intent": "resume",
    }), login=actor, association="OWNER")


class SharedConflictRoundsTest(unittest.TestCase):
    def test_counts_authenticated_rounds_once_not_copied_or_nested_context(self):
        rows = [conflict(1, 1), conflict(2, 2), conflict(3, 2),
                conflict(4, 99, login="outsider", association="NONE"),
                comment(5, "Quoted context:\n" + conflict(50, 99)["body"]),
                comment(6, "Factory dispatcher escalating: failed\n" + conflict(60, 99)["body"]),
                comment(7, "Factory requeue: nonce=gate\n## Refresh gate failure, round 1\n\n"
                        + conflict(70, 99)["body"])]
        timeline = [commented(row) for row in rows]
        # Comment pages may overlap; their order cannot override provider timeline order.
        self.assertEqual(generation.shared_conflict_rounds(list(reversed(rows)) + [rows[1]], timeline, "FACTORY"), 2)

    def test_plain_owner_release_resets_only_after_an_escalation(self):
        old, new = conflict(1, 3), conflict(2, 1)
        timeline = [commented(old), labeled(config.LABEL_AGENT, "alice")]
        self.assertEqual(generation.shared_conflict_rounds([old], timeline, LOGIN), 3)
        timeline += [labeled(config.LABEL_HUMAN),
                     {"event": "unlabeled", "label": {"name": config.LABEL_HUMAN}},
                     labeled(config.LABEL_AGENT, "alice"), commented(new)]
        self.assertEqual(generation.shared_conflict_rounds([new, old], timeline, LOGIN), 1)

    def test_guarded_owner_release_starts_a_generation_in_provider_order(self):
        old, decision, new = conflict(1, 3), guarded(), conflict(2, 1)
        timeline = [commented(old), commented(decision),
                    {"event": "assigned"}, labeled("unrelated"),
                    labeled(config.LABEL_AGENT, "alice"), commented(new)]
        self.assertEqual(generation.shared_conflict_rounds([new, old, decision], timeline, LOGIN), 1)

    def test_factory_release_after_escalation_keeps_conflict_budget(self):
        old = conflict(1, 3)
        release = comment(2, "Factory requeue: nonce=manager\n")
        timeline = [commented(old), labeled(config.LABEL_HUMAN), commented(release),
                    labeled(config.LABEL_AGENT)]
        self.assertEqual(generation.shared_conflict_rounds([old, release], timeline, LOGIN), 3)

    def test_escalation_context_is_not_a_factory_release(self):
        old = conflict(1, 3)
        escalation = comment(2, "Factory dispatcher escalating: rounds exhausted\n"
                             "Factory requeue: nonce=old-claim\n\nEscalation packet: packet")
        timeline = [commented(old), labeled(config.LABEL_HUMAN), commented(escalation),
                    labeled(config.LABEL_AGENT, "alice")]
        self.assertEqual(generation.shared_conflict_rounds([old, escalation], timeline, LOGIN), 0)

    def test_forged_or_unapplied_guarded_decisions_cannot_reset_rounds(self):
        old = conflict(1, 3)
        for decision, actor in ((guarded(), "bob"),
                                ({**guarded(), "author_association": "NONE"}, "alice"),
                                (guarded(), None)):
            with self.subTest(decision=decision, actor=actor):
                timeline = [commented(old), commented(decision)]
                if actor:
                    timeline.append(labeled(config.LABEL_AGENT, actor))
                self.assertEqual(generation.shared_conflict_rounds([old, decision], timeline, LOGIN), 3)


class SharedConflictHistoryValidationTest(unittest.TestCase):
    def test_guarded_boundary_rejects_another_ticket_or_repository(self):
        old, decision = conflict(1, 3), guarded()
        timeline = [commented(old), commented(decision), labeled(config.LABEL_AGENT, "alice")]
        for repo, n in (("other/repository", 9), ("acme/widgets", 10)):
            with self.subTest(repo=repo, n=n), self.assertRaises(ValueError):
                generation.shared_conflict_rounds([old, decision], timeline, LOGIN, repo=repo, n=n)

    def test_malformed_trusted_guarded_receipt_refuses_to_discard_history(self):
        old = conflict(1, 3)
        invalid = comment(2, generation.SHARED_PREFIX + "{", login="alice", association="OWNER")
        with self.assertRaises(ValueError):
            generation.shared_conflict_rounds([old, invalid], [commented(old), commented(invalid)], LOGIN)

    def test_missing_provider_timeline_receipt_refuses_to_discard_history(self):
        with self.assertRaises(ValueError):
            generation.shared_conflict_rounds([conflict(1, 3)], [], LOGIN)


class ConflictHistoryBoundaryTest(unittest.TestCase):
    def test_valid_scoped_guarded_release_uses_value_identity(self):
        decision = guarded()
        payload = json.loads(decision["body"][len(generation.SHARED_PREFIX):])
        payload["ticket"] = 1240
        decision["body"] = generation.SHARED_PREFIX + json.dumps(payload)
        old, new = conflict(1, 3), conflict(2, 1)
        self.assertEqual(generation.shared_conflict_rounds(
            comments=[old, decision, new],
            timeline=[commented(old), commented(decision),
                      labeled(config.LABEL_AGENT, "alice"), commented(new)],
            login=LOGIN, repo=bytearray("acme/widgets", "ascii").decode(), n=int("1240"),
        ), 1)

    def test_empty_history_starts_without_rounds(self):
        self.assertEqual(generation.shared_conflict_rounds([], [], LOGIN), 0)

    def test_absent_outsider_receipts_cannot_block_history_reads(self):
        for login in ("attacker", "outsider"):
            with self.subTest(login=login):
                self.assertEqual(generation.shared_conflict_rounds(
                    [conflict(1, 99, login=login, association="NONE")], [], LOGIN,
                ), 0)

    def test_outsider_receipts_on_both_sides_of_login_do_not_spend_rounds(self):
        rows = [conflict(1, 99, login="attacker", association="NONE"),
                conflict(2, 99, login="outsider", association="NONE"), conflict(3, 1)]
        self.assertEqual(generation.shared_conflict_rounds(
            rows, [commented(row) for row in rows], LOGIN,
        ), 1)

    def test_deleted_unrelated_timeline_comment_does_not_hide_later_rounds(self):
        row = conflict(1, 2)
        self.assertEqual(generation.shared_conflict_rounds(
            [row], [{"event": "commented", "id": 999}, commented(row)], LOGIN,
        ), 2)

    def test_wrong_guarded_actor_on_either_side_cannot_reset_rounds(self):
        old, decision = conflict(1, 3), guarded()
        for actor in ("aaron", "bob"):
            with self.subTest(actor=actor):
                self.assertEqual(generation.shared_conflict_rounds(
                    [old, decision], [commented(old), commented(decision),
                                      labeled(config.LABEL_AGENT, actor)], LOGIN,
                ), 3)

    def test_wrong_scope_on_either_side_cannot_reset_rounds(self):
        old, decision = conflict(1, 3), guarded()
        for repo, number in (("aaa/widgets", 9), ("zzz/widgets", 9),
                             ("acme/widgets", 8), ("acme/widgets", 10)):
            with self.subTest(repo=repo, number=number), self.assertRaises(ValueError):
                generation.shared_conflict_rounds(
                    [old, decision], [commented(old), commented(decision),
                                      labeled(config.LABEL_AGENT, "alice")],
                    LOGIN, repo=repo, n=number,
                )

    def test_repeated_agent_label_without_escalation_does_not_reset_rounds(self):
        old, new = conflict(1, 1), conflict(2, 2)
        timeline = [commented(old), labeled(config.LABEL_AGENT),
                    {"event": "unlabeled", "label": {"name": config.LABEL_AGENT}},
                    commented(new), labeled(config.LABEL_AGENT, "alice")]
        self.assertEqual(generation.shared_conflict_rounds([old, new], timeline, LOGIN), 2)

    def test_unapplied_owner_decision_cannot_cancel_a_factory_release(self):
        old, decision = conflict(1, 3), guarded()
        release = comment(2, "Factory requeue: nonce=manager\n")
        timeline = [commented(old), labeled(config.LABEL_HUMAN),
                    commented(release), commented(decision),
                    labeled(config.LABEL_AGENT, "bob")]
        self.assertEqual(generation.shared_conflict_rounds([old, release, decision], timeline, LOGIN), 3)


class CrossHostConflictHistoryTest(unittest.TestCase):
    setUp = refresh.RefreshConflictTest.setUp
    events = refresh.RefreshConflictTest.events

    def provider_history(self):
        self.comments, self.timeline = [], []
        now = datetime.now(UTC)
        self.claim = {"id": 1000, "host": "builder", "nonce": "live-builder",
                      "created": now, "heartbeat": now}
        self.github.issue_labels.add("host:builder")
        self.enterContext(mock.patch.object(dispatch, "host_claims", return_value=[self.claim]))
        self.enterContext(mock.patch.object(dispatch, "host_claim_login", return_value=LOGIN))
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.provider))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.provider_run))

    def publish(self, body):
        row = comment(len(self.comments) + 1, body)
        self.comments.append(row)
        self.timeline.append(commented(row))
        return row

    def provider(self, args):
        if args == ["api", "user"]:
            return {"login": LOGIN}
        if args[0] == "api":
            endpoint = next(arg for arg in args if arg.startswith("repos/"))
            if endpoint.endswith("/comments"):
                if "POST" in args:
                    return self.publish(next(arg[5:] for arg in args if arg.startswith("body=")))
                return [[copy.deepcopy(row)] for row in self.comments] or [[]]
            if endpoint.endswith("/timeline"):
                return [[copy.deepcopy(row)] for row in self.timeline] or [[]]
        result = self.github.gh_json(args)
        if args[:2] == ["pr", "list"]:
            return [{**row, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"} for row in result]
        if args[:2] == ["pr", "view"]:
            return {**result, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        return result

    def provider_run(self, cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.publish(cmd[cmd.index("--body") + 1])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        before = set(self.github.issue_labels)
        result = self.github.run(cmd, *args, **kwargs)
        if cmd[:3] == ["gh", "issue", "edit"] and result.returncode == 0:
            for name in sorted(self.github.issue_labels - before):
                self.timeline.append(labeled(name))
        return result

    def land_on(self, host):
        self.cfg.host_name = host
        self.cfg.land_host = None
        dispatch.configure(self.cfg)
        self.github.pr_labels.add(config.LABEL_APPROVED)
        with mock.patch.object(dispatch, "EVENTS", self.tmp / f"{host}-events.jsonl"):
            dispatch.land_pass(False)
            return lifecycle.read_events(dispatch.EVENTS)

    def publish_rounds_on_foreign_host(self, count):
        self.provider_history()
        for round_number in range(1, count + 1):
            rows = self.land_on("ultron")
            self.assertEqual([row["round"] for row in rows if row.get("event") == "conflict-requeue"],
                             list(range(1, round_number + 1)))
        self.assertEqual(len(self.comments), count)
        self.assertTrue(all(row["body"].startswith("Factory requeue: nonce=live-builder\n"
                                                "## Refresh conflict, round ") for row in self.comments))

    def test_exhausted_foreign_history_escalates_instead_of_restarting_round_one(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        rows = self.land_on("tank")
        self.assertEqual([row for row in rows if row.get("event") == "conflict-requeue"], [])
        [escalation] = [row for row in rows if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "refresh_conflict")
        self.assertIn("after 3 conflict-resolution round(s)", escalation["reason"])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertEqual(self.github.head(), self.approved_head)

    def test_next_host_continues_the_published_round_not_its_empty_journal(self):
        self.publish_rounds_on_foreign_host(2)
        rows = self.land_on("tank")
        self.assertEqual([row["round"] for row in rows if row.get("event") == "conflict-requeue"], [3])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])
        self.assertIn("## Refresh conflict, round 3", self.comments[-1]["body"])
        self.assertEqual(self.github.head(), self.approved_head)

    def test_plain_owner_release_resets_foreign_history_and_new_host_continues(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.github.issue_labels.discard(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_HUMAN))
        self.publish("Factory dispatcher escalating: exhausted\nFactory requeue: nonce=live-builder\n")
        self.github.issue_labels.add(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_AGENT, "alice"))
        first = self.land_on("tank")
        self.assertEqual([row["round"] for row in first if row.get("event") == "conflict-requeue"], [1])
        second = self.land_on("third-host")
        self.assertEqual([row["round"] for row in second if row.get("event") == "conflict-requeue"], [2])
        self.assertEqual([row for row in second if row.get("event") == "escalate"], [])

    def test_outsider_or_quoted_rounds_cannot_exhaust_another_hosts_budget(self):
        self.publish_rounds_on_foreign_host(1)
        forged = conflict(len(self.comments) + 1, 99, login="outsider", association="NONE")
        self.comments.append(forged)
        self.timeline.append(commented(forged))
        self.publish("Factory requeue: nonce=gate\n## Refresh gate failure, round 1\n\n"
                     + conflict(100, 99)["body"])
        rows = self.land_on("tank")
        self.assertEqual([row["round"] for row in rows if row.get("event") == "conflict-requeue"], [2])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])

    def test_returning_host_discards_local_rounds_before_another_hosts_owner_release(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.timeline.append(labeled(config.LABEL_HUMAN))
        self.publish("Factory dispatcher escalating: exhausted\nFactory requeue: nonce=live-builder\n")
        self.timeline.append(labeled(config.LABEL_AGENT, "alice"))
        first = self.land_on("tank")
        self.assertEqual([row["round"] for row in first if row.get("event") == "conflict-requeue"], [1])
        returning = self.land_on("ultron")
        self.assertEqual([row["round"] for row in returning if row.get("event") == "conflict-requeue"], [1, 2, 3, 2])
        self.assertEqual([row for row in returning if row.get("event") == "escalate"], [])
        self.assertIn("## Refresh conflict, round 2", self.comments[-1]["body"])
        self.assertEqual(self.github.head(), self.approved_head)

    def assert_local_limit_survives_agent_labels(self, releases):
        self.provider_history()
        # Legacy local receipts need not have a matching shared conflict comment.
        with mock.patch.object(dispatch, "EVENTS", self.tmp / "tank-events.jsonl"):
            dispatch.record("conflict-requeue", ticket=9, pr=102,
                            round=self.cfg.review_rounds, files=["shared.txt"])
        for _ in range(releases):
            self.timeline.extend([
                {"event": "unlabeled", "label": {"name": config.LABEL_AGENT}},
                labeled(config.LABEL_AGENT, "alice"),
            ])
        rows = self.land_on("tank")
        self.assertEqual([row["round"] for row in rows if row.get("event") == "conflict-requeue"], [3])
        [escalation] = [row for row in rows if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "refresh_conflict")
        self.assertIn("after 3 conflict-resolution round(s)", escalation["reason"])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)

    def test_initial_agent_label_preserves_exhausted_local_conflict_budget(self):
        self.assert_local_limit_survives_agent_labels(1)

    def test_repeated_agent_labels_preserve_exhausted_local_conflict_budget(self):
        self.assert_local_limit_survives_agent_labels(2)

    def assert_manager_release_preserves_conflict_budget(self, decision, data=None):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.land_on("tank")
        before = len(self.comments)
        with mock.patch.object(dispatch, "EVENTS", self.tmp / "tank-events.jsonl"):
            dispatch.record("manage", ticket=9, decision=decision, round=1)
            manage.apply(9, self.github.issue(), decision, "Keep the accepted change.",
                         data, self.tmp / "manager-packet.md")
        self.assertTrue(any(row["body"].startswith("Factory manager:")
                            for row in self.comments[before:]))
        self.assertFalse(any(row["body"].startswith("Factory requeue: nonce=")
                             for row in self.comments[before:]))
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertNotIn(config.LABEL_HUMAN, self.github.issue_labels)
        rows = self.land_on("third-host")
        self.assertEqual([row for row in rows if row.get("event") == "conflict-requeue"], [])
        [escalation] = [row for row in rows if row.get("event") == "escalate"]
        self.assertIn("after 3 conflict-resolution round(s)", escalation["reason"])
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)

    def test_manager_retry_preserves_exhausted_conflict_budget(self):
        self.assert_manager_release_preserves_conflict_budget("RETRY")

    def test_manager_rewrite_preserves_exhausted_conflict_budget(self):
        self.assert_manager_release_preserves_conflict_budget("REWRITE")

    def test_manager_authorize_preserves_exhausted_conflict_budget(self):
        self.assert_manager_release_preserves_conflict_budget(
            "AUTHORIZE", {"justification": "Resolve the accepted conflict.", "guidance": "Keep scope."})

    def test_manager_route_preserves_exhausted_conflict_budget(self):
        self.assert_manager_release_preserves_conflict_budget(
            "ROUTE", {"add": ["chore"], "remove": [], "guidance": "Keep scope."})

    def assert_unpublished_local_rounds_survive_historical_release(self, *, guarded_release):
        self.provider_history()
        old = self.publish(conflict(1, 3)["body"])
        self.timeline.append(labeled(config.LABEL_HUMAN))
        if guarded_release:
            decision = guarded()
            payload = json.loads(decision["body"][len(generation.SHARED_PREFIX):])
            payload["repository"] = self.cfg.repo
            decision["body"] = generation.SHARED_PREFIX + json.dumps(payload)
            self.comments.append(decision)
            self.timeline.append(commented(decision))
        release = {**labeled(config.LABEL_AGENT, "alice"),
                   "created_at": "2026-01-01T00:00:00Z"}
        self.timeline.append(release)
        with mock.patch.object(dispatch, "EVENTS", self.tmp / "tank-events.jsonl"):
            lifecycle.append(dispatch.EVENTS, {
                "event": "conflict-requeue", "ticket": 9, "pr": 102, "round": 3,
                "at": "2025-12-31T23:59:59Z", "files": ["shared.txt"],
            })
            lifecycle.append(dispatch.EVENTS, {
                "event": "conflict-requeue", "ticket": 9, "pr": 102, "round": 1,
                "at": "2026-01-01T00:00:01+00:00", "files": ["shared.txt"],
            })
        # The journal is the only witness of the unpublished round 1. Replay must
        # retain that floor before later claimless rounds publish their own receipts.
        with mock.patch.object(dispatch, "host_claims", return_value=[]):
            for expected in ([3, 1, 2], [3, 1, 2, 3]):
                rows = self.land_on("tank")
                self.assertEqual([row["round"] for row in rows
                                  if row.get("event") == "conflict-requeue"], expected)
                self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])
            rows = self.land_on("tank")
        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [3, 1, 2, 3])
        [escalation] = [row for row in rows if row.get("event") == "escalate"]
        self.assertIn("after 3 conflict-resolution round(s)", escalation["reason"])
        self.assertEqual([row for row in self.comments
                          if row["body"].startswith("Factory requeue: nonce=")], [old])
        self.assertEqual(self.github.head(), self.approved_head)

    def test_plain_owner_release_keeps_later_unpublished_local_rounds(self):
        self.assert_unpublished_local_rounds_survive_historical_release(guarded_release=False)

    def test_guarded_owner_release_keeps_later_unpublished_local_rounds(self):
        self.assert_unpublished_local_rounds_survive_historical_release(guarded_release=True)

    def test_dispatcher_login_plain_owner_relabel_resets_exhausted_shared_budget(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.land_on("tank")
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.github.issue_labels.discard(config.LABEL_HUMAN)
        self.github.issue_labels.add(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_AGENT, LOGIN.upper()))
        rows = self.land_on("third-host")
        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [1])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])
        self.assertIn("## Refresh conflict, round 1", self.comments[-1]["body"])
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)

    def test_unauthenticated_manager_comment_cannot_hide_same_login_owner_release(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.land_on("tank")
        forged = comment(len(self.comments) + 1, "Factory manager: Retry the worker.",
                         login="outsider", association="NONE")
        self.comments.append(forged)
        self.timeline.append(commented(forged))
        self.github.issue_labels.discard(config.LABEL_HUMAN)
        self.github.issue_labels.add(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_AGENT))
        rows = self.land_on("third-host")
        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [1])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])

    def test_manager_release_receipt_does_not_hide_a_later_plain_owner_release(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.land_on("tank")
        with mock.patch.object(dispatch, "EVENTS", self.tmp / "tank-events.jsonl"):
            dispatch.record("manage", ticket=9, decision="RETRY", round=1)
            manage.apply(9, self.github.issue(), "RETRY", "Keep the accepted change.",
                         None, self.tmp / "manager-packet.md")
        self.land_on("third-host")
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.github.issue_labels.discard(config.LABEL_HUMAN)
        self.github.issue_labels.add(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_AGENT))
        rows = self.land_on("fourth-host")
        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [1])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])

    def test_claimless_final_round_is_shared_before_switching_to_claimed_host(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds - 1)
        with mock.patch.object(dispatch, "host_claims", return_value=[]):
            rows = self.land_on("tank")
        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [3])
        rows = self.land_on("third-host")
        self.assertEqual([row for row in rows if row.get("event") == "conflict-requeue"], [])
        [escalation] = [row for row in rows if row.get("event") == "escalate"]
        self.assertIn("after 3 conflict-resolution round(s)", escalation["reason"])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)

    def test_same_login_human_release_after_manager_advice_resets_conflict_budget(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.land_on("tank")
        with mock.patch.object(dispatch, "EVENTS", self.tmp / "tank-events.jsonl"):
            dispatch.record("manage", ticket=9, decision="HUMAN", round=1)
            manage.apply(9, self.github.issue(), "HUMAN", "Owner must decide how to proceed.",
                         None, self.tmp / "manager-packet.md")
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.github.issue_labels.remove(config.LABEL_HUMAN)
        self.github.issue_labels.add(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_AGENT, LOGIN.upper()))

        rows = self.land_on("third-host")

        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [1])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])

    def test_failed_foreign_conflict_receipt_routes_to_human(self):
        self.provider_history()

        def github(args):
            if "POST" in args and any(arg.startswith("body=Factory requeue: nonce=")
                                      for arg in args):
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 503")
            return self.provider(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=github):
            rows = self.land_on("tank")

        [escalation] = [row for row in rows if row.get("event") == "escalate"]
        self.assertEqual(escalation["code"], "gh_failed")
        self.assertIn("`shared.txt`", Path(escalation["packet"]).read_text())
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertIn("host:builder", self.github.issue_labels)
        self.assertEqual(self.github.assignees, [LOGIN])
        self.assertIn(f"\nFactory requeue: nonce={self.claim['nonce']}\n", self.comments[-1]["body"])
        self.assertEqual(self.github.head(), self.approved_head)

    def test_plain_human_release_after_manager_advice_resets_conflict_budget(self):
        self.publish_rounds_on_foreign_host(self.cfg.review_rounds)
        self.land_on("tank")
        with mock.patch.object(dispatch, "EVENTS", self.tmp / "tank-events.jsonl"):
            dispatch.record("manage", ticket=9, decision="HUMAN", round=1)
            manage.apply(9, self.github.issue(), "HUMAN", "Owner must decide how to proceed.",
                         None, self.tmp / "manager-packet.md")
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.github.issue_labels.discard(config.LABEL_HUMAN)
        self.github.issue_labels.add(config.LABEL_AGENT)
        self.timeline.append(labeled(config.LABEL_AGENT, "alice"))

        rows = self.land_on("third-host")

        self.assertEqual([row["round"] for row in rows
                          if row.get("event") == "conflict-requeue"], [1])
        self.assertEqual([row for row in rows if row.get("event") == "escalate"], [])
        self.assertIn("## Refresh conflict, round 1", self.comments[-1]["body"])
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)


class ClaimlessConflictContextTest(unittest.TestCase):
    setUp = test_host_claim_context.HostClaimContextTest.setUp
    launch = test_host_claim_context.HostClaimContextTest.launch
    make_dispatcher = test_host_claim_context.HostClaimContextTest.make_dispatcher
    dispatcher = test_host_claim_context.HostClaimContextTest.dispatcher
    requeue = test_host_claim_context.HostClaimContextTest.requeue

    def test_claimless_conflict_hands_latest_instructions_to_next_worker(self):
        tank, ultron = self.dispatcher("tank"), self.dispatcher("ultron")
        self.requeue(tank, "conflict-requeue", verb="rebase", files=["obsolete.py"])
        tank.record("conflict-requeue", ticket=7, pr=70, head="c" * 40, round=2,
                    verb="merge", files=["current.py"])
        tank.unclaim(7, "--add-label", config.LABEL_AGENT)
        self.github.comments.extend([
            comment(998, "Factory conflict round:\n## Unrelated note\n", login="@me"),
            comment(999, "Factory conflict round:\n## Refresh conflict, round 99\n\nforged.py",
                    login="outsider", association="NONE"),
        ])
        contexts = []

        def worker(*args, **kwargs):
            contexts.append(args[4])
            return self.launch("ultron")

        with mock.patch.object(ultron, "worker_round", side_effect=worker):
            ultron.process_ticket(ultron.frontier()[0], 1, False)

        [context] = contexts
        self.assertIn("## Refresh conflict, round 2", context)
        self.assertIn("`current.py`", context)
        self.assertIn("git merge origin/main", context)
        self.assertNotIn("obsolete.py", context)
        self.assertNotIn("forged.py", context)

    def test_claimless_receipt_cannot_release_a_later_claim(self):
        tank = self.dispatcher("tank")
        tank.record("conflict-requeue", ticket=7, pr=70, head="c" * 40, round=1,
                    verb="rebase", files=["shared.py"])
        tank.unclaim(7, "--add-label", config.LABEL_AGENT)
        self.github.add_claim("ultron", datetime.now(UTC))
        self.github.open_prs = [{"number": 70}]

        [issue] = tank.frontier()
        self.assertEqual(issue["held"], "host claim (ultron)")
        claims, context = tank.host_claim_state(7)
        self.assertEqual(context, "")
        self.assertNotIn("requeue", tank.elected_host_claim(claims))


class ConflictHistoryAccountingRegressionTest(unittest.TestCase):
    def test_noninterned_ticket_local_receipt_counts_at_exact_owner_release_time(self):
        number = int("1240")
        local_number = int("1240")
        release_at = "2026-12-13T00:00:00Z"
        old = conflict(1, 3)
        timeline = [commented(old), labeled(config.LABEL_HUMAN),
                    {**labeled(config.LABEL_AGENT, "alice"), "created_at": release_at}]
        events = [
            {"event": "conflict-requeue", "ticket": local_number, "round": 99,
             "at": "2026-12-12T23:59:59Z"},
            {"event": "conflict-requeue", "ticket": local_number, "round": 2,
             "at": release_at},
            {"event": "conflict-requeue", "ticket": int("1241"), "round": 99,
             "at": release_at},
        ]
        self.assertEqual(generation.shared_conflict_rounds(
            [old], timeline, LOGIN, repo="acme/widgets", n=number, local_events=events,
        ), 2)

    def test_empty_owner_generation_reports_zero_not_a_negative_round(self):
        old = conflict(1, 3)
        timeline = [commented(old), labeled(config.LABEL_HUMAN),
                    labeled(config.LABEL_AGENT, "alice")]
        self.assertEqual(generation.shared_conflict_rounds(
            [old], timeline, LOGIN, repo="acme/widgets", n=int("1240"),
        ), 0)
        self.assertEqual(generation.shared_conflict_rounds(
            [], [], LOGIN, repo="acme/widgets", n=int("1240"),
        ), 0)

    def test_claimless_round_receipts_require_authenticated_top_level_context(self):
        rows = [
            comment(1, "Factory conflict round:\n## Refresh conflict, round 2\n\nPR #102 conflicts."),
            comment(2, "Factory conflict round:\n## Refresh conflict, round 99\n\nPR #102 conflicts.",
                    login="outsider", association="NONE"),
            comment(3, "Quoted:\nFactory conflict round:\n## Refresh conflict, round 99\n"),
            comment(4, "Factory conflict round:\n## Refresh gate failure, round 1\n"
                    "## Refresh conflict, round 99\n"),
        ]
        self.assertEqual(generation.shared_conflict_rounds(
            rows, [commented(row) for row in rows], LOGIN,
        ), 2)

    def test_claimless_receipt_missing_from_timeline_fails_closed(self):
        receipt = comment(1, "Factory conflict round:\n## Refresh conflict, round 3\n\nPR #102 conflicts.")
        with self.assertRaises(ValueError):
            generation.shared_conflict_rounds([receipt], [], LOGIN)

    def test_manager_advice_without_escalation_cannot_reset_rounds(self):
        old = conflict(1, 3)
        advice = comment(2, "Factory manager: Owner must decide how to proceed.")
        timeline = [commented(old), commented(advice), labeled(config.LABEL_AGENT, "alice")]
        self.assertEqual(generation.shared_conflict_rounds([old, advice], timeline, LOGIN), 3)

    def test_new_escalation_after_manager_advice_allows_same_login_human_release(self):
        old = conflict(1, 3)
        advice = comment(2, "Factory manager: Owner must decide how to proceed.")
        timeline = [commented(old), commented(advice), labeled(config.LABEL_HUMAN),
                    labeled(config.LABEL_AGENT, LOGIN.upper())]
        self.assertEqual(generation.shared_conflict_rounds([old, advice], timeline, LOGIN), 0)

    def test_manager_release_actor_is_casefolded_and_later_escalation_resets_it(self):
        old = conflict(1, 3)
        release = comment(2, "Factory manager:\nRelease decision: RETRY\n\nRetry the worker.")
        timeline = [commented(old), labeled(config.LABEL_HUMAN), commented(release),
                    labeled(config.LABEL_AGENT, LOGIN.upper())]
        self.assertEqual(generation.shared_conflict_rounds([old, release], timeline, LOGIN), 3)
        timeline.extend([labeled(config.LABEL_HUMAN), labeled(config.LABEL_AGENT, LOGIN.upper())])
        self.assertEqual(generation.shared_conflict_rounds([old, release], timeline, LOGIN), 0)
