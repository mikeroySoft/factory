"""#671: owner requeues are journaled before landing, as one documented receipt shape."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_requeue_held_pr as held

AT = "2026-11-05T00:00:00Z"
READY = {"name": config.LABEL_AGENT}
HUMAN = {"name": config.LABEL_HUMAN}


def escalated(n: int = 7, **fields) -> dict:
    return {"at": AT, "event": "escalate", "ticket": n, "code": "gate_failed", "reason": "gate failed",
            "round": 1, **fields}


def guarded(n: int = 7, intent: str = "fresh") -> dict:
    return {"event": "human-decision", "ticket": n, "status": "success", "actor": "alice", "proposal_id": "p1",
            "action": {"name": "requeue_agent", "args": {"number": n, "intent": intent}}}


class Journal(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(dispatch.__dict__))
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.cfg = config.Config(root, "acme/widgets")
        dispatch.configure(self.cfg)
        lifecycle.append(dispatch.EVENTS, escalated())

    def receipts(self) -> list[dict]:
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == "generation"]


class ReceiptShapeTest(Journal):
    def setUp(self) -> None:
        super().setUp()
        self.ready = {"labels": [READY], "assignees": []}

    def assert_receipt(self, receipt: dict, **expected) -> None:
        self.assertRegex(receipt["at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(receipt, {
            "at": receipt["at"], "event": "generation", "kind": "generation", "ticket": 7,
            "cause": "owner_requeue", "escalation_at": AT, **expected,
        })

    def test_plain_label_resume_and_guarded_fresh_share_one_complete_shape(self) -> None:
        with lifecycle.scope(dispatch.EVENTS, "dispatcher", dispatcher=True) as execution:
            dispatch.observe_owner_requeue(7, self.ready)
            lifecycle.append(dispatch.EVENTS, escalated())
            lifecycle.append(dispatch.EVENTS, guarded())
            dispatch.observe_owner_requeue(7, self.ready)
        resume, fresh = self.receipts()
        context = {"execution_id": execution.execution_id, "dispatcher_run_id": execution.dispatcher_run_id}
        self.assertIsNotNone(execution.dispatcher_run_id)
        self.assert_receipt(resume, generation=1, intent="resume", source="label", actor=None, decision=None, **context)
        self.assert_receipt(fresh, generation=2, intent="fresh", source="requeue_agent", actor="alice",
                            decision="p1", **context)

    def test_context_is_absent_outside_a_scope_and_has_no_run_outside_a_dispatcher(self) -> None:
        dispatch.observe_owner_requeue(7, self.ready)
        lifecycle.append(dispatch.EVENTS, escalated())
        with lifecycle.scope(dispatch.EVENTS, "manage") as execution:
            dispatch.observe_owner_requeue(7, self.ready)
        bare, standalone = self.receipts()
        label = {"intent": "resume", "source": "label", "actor": None, "decision": None}
        self.assert_receipt(bare, generation=1, **label)
        self.assert_receipt(standalone, generation=2, execution_id=execution.execution_id,
                            dispatcher_run_id=None, **label)

    def test_only_generation_rows_are_stamped_with_the_receipt_kind(self) -> None:
        for event in ("claimed", "risk", json.loads('"generation"')):
            dispatch.record(event, ticket=7)
        kinds = {row["event"]: row.get("kind") for row in lifecycle.read_events(dispatch.EVENTS)}
        self.assertEqual(kinds, {"escalate": None, "claimed": None, "risk": None, "generation": "generation"})


class BeforeLandTest(Journal):
    """`dispatch.main` against a fake GitHub whose listing can disagree with its direct reads."""

    def setUp(self) -> None:
        super().setUp()
        self.issue = {"number": 7, "state": "OPEN", "labels": [READY], "assignees": []}
        self.listed: list[dict] | Exception = [self.issue]  # what `issue list` says
        self.fresh: dict[int, dict | Exception] = {7: self.issue}  # what `issue view` says
        self.lists, self.views = 0, []
        self.at_land: list[dict] | None = None

    def lock(self, name: str) -> Path:
        path = dispatch.FACTORY / "locks" / f"{name}.lock"
        path.parent.mkdir(exist_ok=True)
        return path

    def github(self, args: list[str], **_kwargs) -> object:
        if args[:2] == ["issue", "list"]:
            self.lists += 1
            answer = self.listed
        else:
            self.assertEqual(args[:2], ["issue", "view"])
            self.assertEqual(set(args[-1].split(",")), {"state", "labels", "assignees"})
            n = int(args[2])
            self.assertTrue(dispatch.lock_held(dispatch.ticket_lock(n)), "read without the ticket lock")
            self.assertTrue(dispatch.lock_held(self.lock("merge")), "read while a landing could escalate")
            self.views.append(n)
            answer = self.fresh[n]
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    def land(self, _dry_run: bool) -> None:
        self.at_land = self.receipts()
        self.assertFalse(dispatch.lock_held(self.lock("merge")), "landing needs the merge lock")
        for n in self.views:
            self.assertFalse(dispatch.lock_held(dispatch.ticket_lock(n)))

    def scheduled(self, *argv: str) -> list[tuple[int, int]]:
        """One pass; returns (ticket, generation) of every receipt already journaled at `land_pass` entry."""
        dispatch.configure(self.cfg)
        self.lists, self.views, self.at_land = 0, [], None
        with mock.patch.object(dispatch, "pin_root", return_value=[]), \
                mock.patch.object(config, "load", return_value=self.cfg), \
                mock.patch.object(config, "engine_commit", return_value=None), \
                mock.patch.object(dispatch, "github_preflight", return_value=None), \
                mock.patch.object(dispatch, "_sweep_stale_factory_tempdirs"), \
                mock.patch.object(dispatch, "worker_health_pass"), \
                mock.patch.object(dispatch, "gh_json", side_effect=self.github), \
                mock.patch.object(dispatch, "land_pass", side_effect=self.land), \
                mock.patch.object(dispatch, "review_intake_pass"), \
                mock.patch("factory.manage.manage_pass"), \
                mock.patch.object(dispatch, "ticket_pass"), \
                mock.patch("factory.learn.learn_pass"):
            self.assertEqual(dispatch.main(list(argv)), 0)
        self.assertIsNotNone(self.at_land, "the pass must still land")
        return [(row["ticket"], row["generation"]) for row in self.at_land]

    def test_reset_is_journaled_before_landing_and_drops_spent_rounds(self) -> None:
        for number, argv in enumerate(([], ["--land-only"]), 1):
            with self.subTest(argv=argv):
                for spent in range(1, self.cfg.review_rounds + 1):
                    dispatch.record("review-rework", ticket=7, round=spent)
                lifecycle.append(dispatch.EVENTS, escalated())
                self.assertEqual(dispatch._review_rounds_used(7), self.cfg.review_rounds)
                opened = [(7, count) for count in range(1, number + 1)]
                self.assertEqual(self.scheduled(*argv), opened)
                self.assertEqual(dispatch._review_rounds_used(7), 0)
                self.assertEqual(dispatch.escalation_packet(7, "again", None, self.cfg.factory / "wt-7")[1], 1)
                self.assertEqual(self.scheduled(*argv), opened)  # the same release opens nothing more
                self.assertEqual(self.views, [])

    def test_stale_ready_listing_cannot_release_another_dispatchers_escalation(self) -> None:
        for labels in ([HUMAN], [READY, HUMAN], []):
            with self.subTest(labels=labels):
                self.fresh[7] = {**self.issue, "labels": labels}
                self.assertEqual(self.scheduled(), [])
                self.assertEqual(self.views, [7])
        self.assertEqual(self.receipts(), [])

    def test_closed_initiative_and_assigned_tickets_are_not_released(self) -> None:
        for change in ({"state": "CLOSED"}, {"state": "UNKNOWN"}, {"assignees": [{"login": "alice"}]},
                       {"labels": [READY, {"name": config.LABEL_INITIATIVE}]}):
            with self.subTest(change=change):
                self.fresh[7] = {**self.issue, **change}
                self.assertEqual(self.scheduled(), [])
                self.assertEqual(self.views, [7])

    def test_dry_run_and_held_locks_change_nothing(self) -> None:
        before = dispatch.EVENTS.read_bytes()
        self.assertEqual(self.scheduled("--dry-run"), [])
        self.assertEqual((self.lists, self.views), (0, []))
        for name in ("7", "merge"):
            with self.subTest(lock=name), self.lock(name).open("w") as holder, \
                    mock.patch.object(self, "land", side_effect=lambda _: setattr(self, "at_land", self.receipts())):
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.scheduled(), [])
                self.assertEqual(self.views, [])
        self.assertEqual(dispatch.EVENTS.read_bytes(), before)
        self.assertEqual(self.scheduled(), [(7, 1)])  # the next free pass retries

    def test_only_listed_tickets_with_an_unresolved_escalation_are_read(self) -> None:
        lifecycle.append(dispatch.EVENTS, {"event": "claimed", "ticket": 8})  # never escalated
        lifecycle.append(dispatch.EVENTS, escalated(9))
        lifecycle.append(dispatch.EVENTS, {"event": "conflict-requeue", "ticket": 9})  # factory release
        lifecycle.append(dispatch.EVENTS, escalated(10))  # parked or closed: not listed as ready
        lifecycle.append(dispatch.EVENTS, escalated(11, reason="manager_failed"))
        self.listed = [{"number": n} for n in (11, 9, 8, 7)]
        self.assertEqual(self.scheduled(), [(7, 1)])
        self.assertEqual((self.lists, self.views), (1, [7]))

    def test_no_escalation_history_costs_no_github_read(self) -> None:
        dispatch.EVENTS.write_text("")
        for event in ("claimed", "merged"):
            lifecycle.append(dispatch.EVENTS, {"event": event, "ticket": 7})
        self.assertEqual(self.scheduled(), [])
        self.assertEqual((self.lists, self.views), (0, []))

    def test_failed_reads_do_not_block_other_tickets_or_landing(self) -> None:
        unavailable = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
        lifecycle.append(dispatch.EVENTS, escalated(8))
        self.listed = unavailable
        self.assertEqual(self.scheduled(), [])
        self.listed = [{"number": 7}, {"number": 8}]
        self.fresh = {7: unavailable, 8: {**self.issue, "number": 8}}
        self.assertEqual(self.scheduled(), [(8, 1)])
        self.assertEqual(self.views, [7, 8])

    def claimed(self, host: str = "local", **fields) -> dict:
        lapsed = datetime.now(UTC) - timedelta(days=1)
        return {"host": host, "id": 1, "nonce": "n1", "created": lapsed, "heartbeat": lapsed, **fields}

    def hosted(self, claims: object, *, labels: tuple = (), assignees: tuple = ()) -> list[tuple[int, int]]:
        self.cfg.host_name = "local"
        self.fresh[7] = {**self.issue, "labels": [READY, *({"name": name} for name in labels)],
                         "assignees": [{"login": login} for login in assignees]}
        with mock.patch.object(dispatch, "host_claims", side_effect=lambda _n: self.answer(claims)), \
                mock.patch.object(dispatch, "_open_ticket_prs", return_value=[]), \
                mock.patch.object(dispatch, "host_claim_login", return_value="factory"):
            opened = self.scheduled()
        self.assertEqual(self.views, [7])
        return opened

    @staticmethod
    def answer(value: object) -> object:
        if isinstance(value, Exception):
            raise value
        return value

    def test_host_claims_hold_pre_land_observation(self) -> None:
        live = self.claimed("other", heartbeat=datetime.now(UTC))
        released = {"requeue": "factory release"}
        for name, claims, issue in (
            ("live claim", [live], {}),
            ("foreign host label", [], {"labels": ("host:other",)}),
            ("assigned without a claim", [], {"assignees": ("factory",)}),
            ("assigned to someone else", [self.claimed(**released)], {"assignees": ("alice",)}),
            ("interrupted election", [self.claimed()], {}),
            ("election-bound resume", [self.claimed(**released, owner_requeue={"decision": "d"})], {}),
            ("unreadable resume", [self.claimed(**released, owner_requeue_error="HTTP 502")], {}),
            ("claims unavailable", subprocess.CalledProcessError(1, ["gh"]), {}),
        ):
            with self.subTest(name):
                self.assertEqual(self.hosted(claims, **issue), [])
        self.assertEqual(self.receipts(), [])

    def test_released_claims_keep_shared_bot_assignment_eligible(self) -> None:
        claims = [self.claimed(requeue="factory release")]
        self.assertEqual(self.hosted(claims, assignees=("factory",)), [(7, 1)])

    def test_unclaimed_unassigned_ticket_is_eligible_on_a_named_host(self) -> None:
        self.assertEqual(self.hosted([]), [(7, 1)])


class ElectionBoundResumeTest(unittest.TestCase):
    """The held-PR recovery fixture of `test_requeue_held_pr`, borrowed without its tests."""

    setUp, dispatcher, launch = (held.RequeueHeldPRTest.setUp, held.RequeueHeldPRTest.dispatcher,
                                 held.RequeueHeldPRTest.launch)
    transport, requeue = held.RequeueHeldPRTest.transport, held.RequeueHeldPRTest.requeue

    def resume(self) -> dict:
        self.requeue()
        self.module.observe_owner_requeues(False)
        rows = lifecycle.read_events(self.module.EVENTS)
        self.assertFalse([row for row in rows if row["event"] == "generation"], "admission owns this resume")
        [issue] = self.module.frontier()
        self.assertNotIn("held", issue)
        self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["ultron"])
        [receipt] = [row for row in lifecycle.read_events(self.module.EVENTS) if row["event"] == "generation"]
        return receipt

    def test_admission_receipt_has_the_same_complete_shape(self) -> None:
        for at in (None, AT):
            with self.subTest(escalation_at=at):
                if at is not None:
                    self.setUp()
                    lifecycle.append(self.module.EVENTS, escalated())
                receipt = self.resume()
                self.assertRegex(receipt["decision"], r"^[0-9a-f]{32}$")
                self.assertEqual(receipt, {
                    "at": receipt["at"], "event": "generation", "kind": "generation", "ticket": 7,
                    "cause": "owner_requeue", "generation": 1, "intent": "resume", "source": "requeue_agent",
                    "actor": "alice", "decision": receipt["decision"], "escalation_at": at,
                    "execution_id": receipt["execution_id"], "dispatcher_run_id": None,
                })
                self.assertTrue(receipt["execution_id"])


if __name__ == "__main__":
    unittest.main()
