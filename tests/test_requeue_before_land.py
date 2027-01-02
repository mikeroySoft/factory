"""#671: owner requeues are journaled before landing, as one documented receipt shape."""
from __future__ import annotations

import fcntl
import json
import os
import re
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
        # Decoded, not a literal: the stamp must compare the event's value, not its identity.
        for event in ("claimed", "risk", json.loads('"generation"')):
            dispatch.record(event, ticket=7)
        kinds = {row["event"]: row.get("kind") for row in lifecycle.read_events(dispatch.EVENTS)}
        self.assertEqual(kinds, {"escalate": None, "claimed": None, "risk": None, "generation": "generation"})


class BeforeLandTest(Journal):
    """`dispatch.main` against a fake GitHub whose listing, by-number and locked reads can disagree."""

    def setUp(self) -> None:
        super().setUp()
        self.issue = {"number": 7, "state": "OPEN", "labels": [READY], "assignees": []}
        self.listed: list[dict] = [self.issue]  # what a label listing says
        self.found: dict[int, dict] | Exception = {7: self.issue}  # what the by-number read says, unlocked
        self.fresh: dict[int, dict | Exception] = {7: self.issue}  # what the locked `issue view` says
        self.comments: list[list[dict] | Exception] = [[]]  # successive comment reads; the last repeats
        self.asked, self.views = [], []
        self.landing_elsewhere = False
        self.at_land: list[dict] | None = None

    def lock(self, name: str) -> Path:
        path = dispatch.FACTORY / "locks" / f"{name}.lock"
        path.parent.mkdir(exist_ok=True)
        return path

    def by_number(self, query: str) -> subprocess.CompletedProcess:
        """GraphQL answers a missing issue with null, and gh then exits 1 but still prints the rest."""
        self.assertIn('repository(owner: "acme", name: "widgets")', query)
        self.assertEqual(dispatch.lock_held(self.lock("merge")), self.landing_elsewhere, "discovery needs no lock")
        self.asked.append([int(n) for n in re.findall(r"issue\(number: (\d+)\)", query)])
        if isinstance(self.found, Exception):
            return subprocess.CompletedProcess([], 1, "", str(self.found))
        rows = {f"i{n}": self.found.get(n) for n in self.asked[-1]}
        for key, row in rows.items():
            if row is not None:
                rows[key] = {"number": row["number"], "state": row["state"], "labels": {"nodes": row["labels"]}}
        return subprocess.CompletedProcess([], int(None in rows.values()), json.dumps({"data": {"repository": rows}}), "")

    def github(self, cmd: list[str], check: bool = True, **_kwargs) -> subprocess.CompletedProcess:
        if cmd[:3] == ["gh", "api", "graphql"]:
            result = self.by_number(cmd[-1])
            if check:
                result.check_returncode()
            return result
        if cmd[:3] == ["gh", "issue", "list"]:
            answer = self.listed
        elif cmd[:2] == ["gh", "api"] and re.search(r"/issues/\d+/comments$", cmd[-1]):
            answer = self.comments.pop(0) if len(self.comments) > 1 else self.comments[0]
            answer = answer if isinstance(answer, Exception) else [answer]
        else:
            self.assertEqual(cmd[:3], ["gh", "issue", "view"])
            self.assertEqual(set(cmd[-1].split(",")), {"state", "labels", "assignees"})
            n = int(cmd[3])
            self.assertTrue(dispatch.lock_held(dispatch.ticket_lock(n)), "read without the ticket lock")
            self.assertTrue(dispatch.lock_held(self.lock("merge")), "read while a landing could escalate")
            self.views.append(n)
            answer = self.fresh[n]
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")

    def land(self, _dry_run: bool) -> None:
        self.at_land = self.receipts()
        self.assertFalse(dispatch.lock_held(self.lock("merge")), "landing needs the merge lock")
        for n in self.views:
            self.assertFalse(dispatch.lock_held(dispatch.ticket_lock(n)))

    def scheduled(self, *argv: str) -> list[tuple[int, int]]:
        """One pass; returns (ticket, generation) of every receipt already journaled at `land_pass` entry."""
        dispatch.configure(self.cfg)
        self.asked, self.views, self.at_land = [], [], None
        with mock.patch.object(dispatch, "pin_root", return_value=[]), \
                mock.patch.object(config, "load", return_value=self.cfg), \
                mock.patch.object(config, "engine_commit", return_value=None), \
                mock.patch.object(dispatch, "github_preflight", return_value=None), \
                mock.patch.object(dispatch, "_sweep_stale_factory_tempdirs"), \
                mock.patch.object(dispatch, "worker_health_pass"), \
                mock.patch.object(dispatch, "_gh_read", side_effect=self.github), \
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

    def test_listing_that_omits_a_released_ticket_cannot_hide_it(self) -> None:
        self.listed = []
        self.assertEqual(self.scheduled(), [(7, 1)])

    def test_merged_closed_and_resolved_tickets_stay_settled_until_they_escalate_again(self) -> None:
        for number, settled in enumerate(({"event": "merged"}, {"event": "decision", "stage": "wontfix", "chosen": "CLOSE"},
                                          {"event": "decision", "stage": "wontfix", "chosen": "RESOLVE"}), 1):
            with self.subTest(settled=settled):
                before = [(7, count) for count in range(1, number)]
                lifecycle.append(dispatch.EVENTS, escalated())
                lifecycle.append(dispatch.EVENTS, {**settled, "ticket": 7})
                self.assertEqual(self.scheduled(), before)
                self.assertEqual((self.asked, self.views), ([], []))
                dispatch.observe_owner_requeue(7, self.issue)  # the other stages agree
                self.assertEqual(len(self.receipts()), number - 1)
                lifecycle.append(dispatch.EVENTS, escalated())
                self.assertEqual(self.scheduled(), [*before, (7, number)])

    def test_guarded_requeue_names_only_an_escalation_nothing_else_ended(self) -> None:
        close = {"event": "decision", "stage": "wontfix", "chosen": "CLOSE", "ticket": 7}
        release = {"event": "conflict-requeue", "ticket": 7}
        for number, (between, at) in enumerate((([], AT), ([guarded()], AT), ([close], None), ([release], None),
                                                ([close, guarded()], None)), 1):
            with self.subTest(between=between):
                for row in (escalated(), *between, guarded()):
                    lifecycle.append(dispatch.EVENTS, row)
                self.assertEqual(self.scheduled()[-1], (7, number))
                self.assertEqual(self.receipts()[-1]["escalation_at"], at)
        lifecycle.append(dispatch.EVENTS, guarded())  # the last receipt already released that escalation
        self.assertEqual(self.scheduled()[-1], (7, 6))
        self.assertIsNone(self.receipts()[-1]["escalation_at"])

    def test_other_rows_after_an_escalation_do_not_settle_it(self) -> None:
        for number, row in enumerate(({"event": "manage", "decision": "HUMAN"}, {"event": "review"},
                                      {"event": "decision", "stage": "wontfix", "chosen": config.LABEL_WONTFIX},  # triage
                                      {"event": "decision", "stage": "manager", "chosen": "CLOSE"},
                                      {"event": "decision", "stage": "zone", "chosen": "CLOSE"},
                                      {"event": "attempt", "stage": "wontfix", "chosen": "CLOSE"},
                                      {"event": "review", "stage": "wontfix", "chosen": "CLOSE"}), 1):
            with self.subTest(row=row):
                lifecycle.append(dispatch.EVENTS, escalated())
                lifecycle.append(dispatch.EVENTS, {**row, "ticket": 7})
                self.assertEqual(self.scheduled()[-1], (7, number))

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
        self.assertEqual((self.asked, self.views), ([], []))
        for name in ("7", "merge"):
            self.landing_elsewhere = name == "merge"
            with self.subTest(lock=name), self.lock(name).open("w") as holder, \
                    mock.patch.object(self, "land", side_effect=lambda _: setattr(self, "at_land", self.receipts())):
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.scheduled(), [])
                self.assertEqual(self.views, [])
        self.landing_elsewhere = False
        self.assertEqual(dispatch.EVENTS.read_bytes(), before)
        self.assertEqual(self.scheduled(), [(7, 1)])  # the next free pass retries

    def test_only_released_tickets_with_an_unresolved_escalation_are_read_again(self) -> None:
        lifecycle.append(dispatch.EVENTS, {"event": "claimed", "ticket": 8})  # never escalated
        lifecycle.append(dispatch.EVENTS, escalated(9))
        lifecycle.append(dispatch.EVENTS, {"event": "conflict-requeue", "ticket": 9})  # factory release
        for n in (13, 12, 10):
            lifecycle.append(dispatch.EVENTS, escalated(n))
        lifecycle.append(dispatch.EVENTS, escalated(11, reason="manager_failed"))
        self.found |= {n: {**self.issue, "number": n} for n in (8, 9, 11)}
        self.found |= {10: {**self.issue, "number": 10, "labels": [{"name": "bug"}, HUMAN]},
                       12: {**self.issue, "number": 12, "state": "CLOSED"},
                       13: {**self.issue, "number": 13, "state": "UNKNOWN"}}
        self.assertEqual(self.scheduled(), [(7, 1)])
        self.assertEqual((self.asked, self.views), ([[7, 10, 12, 13]], [7]))

    def test_many_unresolved_escalations_are_looked_up_a_hundred_at_a_time(self) -> None:
        for n in range(1001, 1101):
            lifecycle.append(dispatch.EVENTS, escalated(n))
        self.found[1100] = self.fresh[1100] = {**self.issue, "number": 1100}
        self.assertEqual(self.scheduled(), [(7, 1), (1100, 1)])
        self.assertEqual(self.asked, [[7, *range(1001, 1100)], [1100]])

    def test_an_unusable_batch_does_not_discard_the_others_or_stop_the_pass(self) -> None:
        for n in range(1001, 1201):
            lifecycle.append(dispatch.EVENTS, escalated(n))
        self.found[1200] = self.fresh[1200] = {**self.issue, "number": 1200}
        answer = self.by_number
        unusable = ('{"data": {"repository": null}}', '{"data": null}', "", '{"data": {"repository": {}}}')
        for body in unusable:
            def middle(query: str, body: str = body) -> subprocess.CompletedProcess:
                result = answer(query)
                return subprocess.CompletedProcess([], 1, body, "") if len(self.asked) == 2 else result

            with self.subTest(body=body), mock.patch.object(self, "by_number", side_effect=middle):
                lifecycle.append(dispatch.EVENTS, escalated())
                lifecycle.append(dispatch.EVENTS, escalated(1200))
                opened = self.scheduled()
                self.assertEqual([len(batch) for batch in self.asked], [100, 100, 1])
                self.assertEqual([n for n, _ in opened[-2:]], [7, 1200])
        self.assertEqual(len(self.receipts()), 2 * len(unusable))

    def test_nothing_released_leaves_the_landing_lock_alone(self) -> None:
        self.found = {7: {**self.issue, "labels": [HUMAN]}}
        self.assertEqual(self.scheduled(), [])
        self.assertFalse(self.lock("merge").exists())

    def test_no_escalation_history_costs_no_github_read(self) -> None:
        dispatch.EVENTS.write_text("")
        for event in ("claimed", "merged"):
            lifecycle.append(dispatch.EVENTS, {"event": event, "ticket": 7})
        self.assertEqual(self.scheduled(), [])
        self.assertEqual((self.asked, self.views), ([], []))
        del dispatch.__dict__["REPO"]  # callers that stub `configure` leave it unset
        dispatch.observe_owner_requeues(False)

    def test_failed_reads_do_not_block_other_tickets_or_landing(self) -> None:
        unavailable = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
        lifecycle.append(dispatch.EVENTS, escalated(8))
        lifecycle.append(dispatch.EVENTS, escalated(9))  # deleted or transferred since
        self.found = unavailable
        self.assertEqual(self.scheduled(), [])
        self.found = {7: self.issue, 8: {**self.issue, "number": 8}}
        self.fresh = {7: unavailable, 8: self.found[8]}
        self.assertEqual(self.scheduled(), [(8, 1)])
        self.assertEqual(self.views, [7, 8])

    def test_host_that_cannot_land_leaves_released_tickets_untouched(self) -> None:
        self.cfg.host_name, self.cfg.land_host = "local", "other"
        before = dispatch.EVENTS.read_bytes()
        for argv in ([], ["--land-only"]):
            with self.subTest(argv=argv), \
                    mock.patch.object(dispatch, "host_claim_login", return_value="factory"):
                self.assertEqual(self.scheduled(*argv), [])
                self.assertEqual((self.asked, self.views), ([], []))
        self.assertFalse(self.lock("merge").exists())
        self.assertFalse(dispatch.ticket_lock(7).exists())
        self.assertEqual(dispatch.EVENTS.read_bytes(), before)

    def test_every_host_that_can_land_still_observes_first(self) -> None:
        # Separately allocated, as names loaded from a host file are.
        hosts = (("local", None), ("local", "".join(["lo", "cal"])), (None, "other"))  # land_host needs a host_name
        for number, (self.cfg.host_name, self.cfg.land_host) in enumerate(hosts, 1):
            with self.subTest(host=self.cfg.host_name, land_host=self.cfg.land_host), \
                    mock.patch.object(dispatch, "host_claim_login", return_value="factory"):
                lifecycle.append(dispatch.EVENTS, escalated())
                self.assertEqual(self.scheduled("--land-only")[-1:], [(7, number)])

    def test_failed_receipt_write_stops_the_pass_before_landing(self) -> None:
        append = lifecycle.append

        def full_disk(path: Path, row: dict) -> None:
            if row["event"] == "generation":
                raise OSError(28, "No space left on device")
            append(path, row)

        for argv in ([], ["--land-only"]):
            with self.subTest(argv=argv), mock.patch.object(lifecycle, "append", side_effect=full_disk):
                with self.assertRaisesRegex(OSError, "No space left"):
                    self.scheduled(*argv)
                self.assertEqual(self.views, [7])
                self.assertIsNone(self.at_land, "landing would count the spent rounds")
        self.assertEqual(self.receipts(), [])
        self.fresh[7] = OSError(5, "gh could not run")  # the same error from the provider read only skips
        self.assertEqual(self.scheduled(), [])
        self.fresh[7] = self.issue
        self.assertEqual(self.scheduled(), [(7, 1)])  # the release is still there for the next pass

    def claimed(self, host: str = "local", **fields) -> dict:
        lapsed = datetime.now(UTC) - timedelta(days=1)
        return {"host": host, "id": 1, "nonce": "n1", "created": lapsed, "heartbeat": lapsed, **fields}

    def hosted(self, claims: object, *, labels: tuple = (), assignees: tuple = ()) -> list[tuple[int, int]]:
        self.cfg.host_name = "local"
        self.fresh[7] = {**self.issue, "labels": [READY, *({"name": name} for name in labels)],
                         "assignees": [{"login": login} for login in assignees]}
        with mock.patch.object(dispatch, "host_claim_state", side_effect=lambda _n, **_kw: (self.answer(claims), "")), \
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

    @staticmethod
    def claim_comment(association: str) -> dict:
        now = datetime.now(UTC).isoformat()
        return {"id": 1, "created_at": now, "user": {"login": "mallory"}, "author_association": association,
                "body": f"Factory claim: host=other nonce=n1 at={now}"}

    def test_host_evidence_newer_than_preflight_refuses_release_on_an_unnamed_host(self) -> None:
        self.assertIsNone(self.cfg.host_name)
        for name, labels, comments in (
            ("host label", [{"name": "host:other"}], []),
            ("trusted claim", [], [self.claim_comment("COLLABORATOR")]),
            ("unreadable claims", [], subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")),
        ):
            with self.subTest(name):
                self.fresh[7] = {**self.issue, "labels": [READY, *labels]}
                self.comments = [comments]
                self.assertEqual(self.scheduled(), [])  # preflight passed; the locked read must refuse
                self.assertEqual(self.views, [7])
        self.fresh[7] = self.issue
        self.comments = [[self.claim_comment("NONE")]]  # an outsider's comment holds nothing
        self.assertEqual(self.scheduled(), [(7, 1)])

    def test_another_logins_trusted_claim_refuses_release_as_admission_does(self) -> None:
        self.cfg.host_name = "local"
        self.comments = [[self.claim_comment("COLLABORATOR")]]
        with mock.patch.object(dispatch, "host_claim_login", return_value="factory"):
            self.assertEqual(self.scheduled(), [])
            self.assertEqual(self.views, [7])
            self.comments[0][0]["author_association"] = "NONE"  # an outsider's comment holds nothing
            self.assertEqual(self.scheduled(), [(7, 1)])

    def test_unreadable_shared_intent_is_skipped_without_escalating(self) -> None:
        self.cfg.host_name = "local"
        self.fresh[7] = {**self.issue, "labels": [READY, {"name": "host:local"}]}
        for argv in ([], ["--land-only"]):
            with self.subTest(argv=argv), mock.patch.object(dispatch, "escalate") as escalate, \
                    mock.patch.object(dispatch, "host_claim_login", return_value="factory"):
                self.comments = [[], subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")]
                self.assertEqual(self.scheduled(*argv), [])
                self.assertEqual((self.views, len(self.comments)), ([7], 1))  # claims read, intent did not
                escalate.assert_not_called()
        self.comments = [[]]
        with mock.patch.object(dispatch, "host_claim_login", return_value="factory"):
            self.assertEqual(self.scheduled(), [(7, 1)])


class ElectionBoundResumeTest(unittest.TestCase):
    """The held-PR recovery fixture of `test_requeue_held_pr`, borrowed without its tests."""

    setUp, dispatcher, launch = (held.RequeueHeldPRTest.setUp, held.RequeueHeldPRTest.dispatcher,
                                 held.RequeueHeldPRTest.launch)
    transport, requeue = held.RequeueHeldPRTest.transport, held.RequeueHeldPRTest.requeue

    def resume(self) -> dict:
        self.requeue()
        with mock.patch.object(self.module, "_ready_tickets", return_value=[7]):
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
