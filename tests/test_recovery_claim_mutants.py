"""Provider comment and journal boundaries for shared open-PR recovery."""
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from factory import dispatch, generation

STAMP = "2025-01-01T00:00:00+00:00"
NOW = datetime(2025, 1, 2, tzinfo=UTC)
DECISION = "a" * 32
REPO = "acme/widgets"


def claim(*, comment_id=4, host="ultron", author="factory", at=STAMP, created=STAMP):
    return {"id": comment_id, "body": f"Factory claim: host={host} nonce=old at={at}",
            "created_at": created, "user": {"login": author}}


class ClaimParsingTest(unittest.TestCase):
    def test_only_comment_endpoint_checks_comment_fields(self):
        row = {"body": 42}
        endpoint_parts = ["com", "ments"]
        with self.assertRaisesRegex(ValueError, "invalid issue comment"):
            dispatch.shared_requeue_rows([[row]], "".join(endpoint_parts))
        for endpoint in ("timeline", "abc"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(dispatch.shared_requeue_rows([[row]], endpoint), [row])

    def test_nullable_comment_author(self):
        row = {"user": None}
        self.assertEqual(dispatch.shared_requeue_rows([[row]], "comments"), [row])

    def test_comment_author_login_must_be_a_string(self):
        with self.assertRaisesRegex(ValueError, "invalid issue comment"):
            dispatch.shared_requeue_rows([[{"user": {"login": 42}}]], "comments")

    def test_earlier_sorting_login_does_not_own_claim(self):
        self.assertEqual(dispatch.parse_host_claims([claim(author="aaa")], "factory"), ([], ""))

    def test_malformed_claim_does_not_hide_later_claim(self):
        malformed = {**claim(comment_id=3), "body": "Factory claim: malformed"}
        claims, _ = dispatch.parse_host_claims([malformed, claim()], "factory")
        self.assertEqual([entry["id"] for entry in claims], [4])

    def test_both_claim_timestamps_require_timezones(self):
        naive = STAMP.removesuffix("+00:00")
        for at, created in ((naive, STAMP), (STAMP, naive)):
            with self.subTest(at=at, created=created):
                self.assertEqual(dispatch.parse_host_claims([claim(at=at, created=created)], "factory"),
                                 ([], ""))

    def test_bool_is_not_a_claim_id(self):
        with self.assertRaisesRegex(ValueError, "invalid claim comment ID"):
            dispatch.parse_host_claims([claim(comment_id=True)], "factory")

    def test_escalation_without_second_line_is_not_a_release(self):
        escalation = {**claim(comment_id=5), "body": "Factory dispatcher escalating: error"}
        claims, context = dispatch.parse_host_claims([claim(), escalation], "factory")
        self.assertNotIn("requeue", claims[0])
        self.assertEqual(context, "")


class RecoveryReceiptTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dispatch, "cfg", new=SimpleNamespace(
            host_name="ultron", claim_ttl_seconds=60,
        ), create=True))
        self.enterContext(mock.patch.object(dispatch, "REPO", REPO, create=True))
        self.enterContext(mock.patch.object(dispatch, "EVENTS", create=True))
        clock = self.enterContext(mock.patch.object(dispatch, "datetime", wraps=datetime))
        clock.now.return_value = NOW

    def test_login_requirement_without_claim_comments(self):
        with mock.patch.object(dispatch, "_shared_requeue_rows", return_value=[]), \
                mock.patch.object(dispatch, "host_claim_login", return_value="factory") as login, \
                mock.patch.object(dispatch, "host_setup_problem", return_value="missing setup"):
            self.assertEqual(dispatch.host_claim_state(7, require_shared_login=False), ([], ""))
            login.assert_not_called()
            with self.assertRaisesRegex(dispatch.HostSetupError, "missing setup"):
                dispatch.host_claim_state(7, require_shared_login=True)
            login.assert_called_once_with()

    def owner_receipt(self, *, host="ultron", intent="resume", election="old", position=4,
                      consumed=None):
        shared = {"repository": REPO, "ticket": 7, "actor": "owner", "decision": DECISION,
                  "intent": intent, "election": election}
        receipt = {"id": 5, "body": generation.SHARED_PREFIX + json.dumps(shared),
                   "user": {"login": "owner"}, "author_association": "OWNER"}
        timeline = [{"event": "commented", "id": 5},
                    {"event": "labeled", "label": {"name": "ready-for-agent"},
                     "actor": {"login": "owner"}}]
        comments = [{"id": i, "body": "unrelated"} for i in range(1, 4)] + [claim(host=host)]
        comments.insert(position, receipt)
        events = [{"event": "claimed", "ticket": 7, "claim_nonce": "old", "execution_id": "old"},
                  {"event": "escalate", "ticket": 7, "execution_id": "old"}]
        if consumed is not None:
            events.append({**consumed, "decision": DECISION})
        with mock.patch.object(dispatch, "_shared_requeue_rows", side_effect=[comments, timeline]), \
                mock.patch.object(dispatch, "host_claim_login", return_value="factory"), \
                mock.patch.object(dispatch.lifecycle, "read_events", return_value=events):
            [elected], _ = dispatch.host_claim_state(7)
        self.assertNotIn("owner_requeue_error", elected)
        return elected.get("owner_requeue")

    def test_foreign_host_after_local_host_cannot_recover(self):
        self.assertIsNone(self.owner_receipt(host="zzz"))

    def test_receipt_must_resume_the_exact_elected_nonce(self):
        self.assertEqual(self.owner_receipt()["decision"], DECISION)
        self.assertIsNone(self.owner_receipt(intent="fresh"))
        self.assertIsNone(self.owner_receipt(election="zzz"))
        # The provider parser rejects unknown intents. Check admission independently.
        with mock.patch.object(generation, "shared_requeue", return_value={
            "intent": "zzz", "election": "old", "comment_id": 5, "decision": DECISION,
        }):
            self.assertIsNone(self.owner_receipt())

    def test_receipt_must_follow_the_election(self):
        self.assertIsNone(self.owner_receipt(position=3))
        self.assertIsNotNone(self.owner_receipt(position=4))
        # Even if a provider event points at the election's ID, it is not later.
        with mock.patch.object(generation, "shared_requeue", return_value={
            "intent": "resume", "election": "old", "comment_id": 4, "decision": DECISION,
        }):
            self.assertIsNone(self.owner_receipt())

    def test_only_a_generation_for_this_ticket_consumes_the_receipt(self):
        for event, ticket in (("generation", 6), ("generation", 8), ("manage", 7)):
            with self.subTest(event=event, ticket=ticket):
                self.assertIsNotNone(self.owner_receipt(consumed={"event": event, "ticket": ticket}))
        self.assertIsNone(self.owner_receipt(consumed={"event": "generation", "ticket": 7}))

    def test_election_expires_at_ttl(self):
        earlier = NOW - timedelta(seconds=120)
        old = {"heartbeat": earlier, "created": earlier}
        boundary = {"heartbeat": NOW - timedelta(seconds=60), "created": earlier}
        self.assertIs(dispatch.elect_host_claim([old, boundary], 60), old)


class SharedReceiptAuthorTest(unittest.TestCase):
    def test_shared_receipt_rejects_empty_login(self):
        comment = {"id": 5, "author_association": "OWNER", "user": {"login": ""},
                   "body": generation.SHARED_PREFIX + json.dumps({
                       "repository": REPO, "ticket": 7, "actor": "", "decision": DECISION,
                       "intent": "resume",
                   })}
        with self.assertRaisesRegex(ValueError, "invalid shared requeue decision"):
            generation.shared_requeue([comment], [], REPO, 7)
