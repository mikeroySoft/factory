"""#1231: invalid individual receipts must not hide unresolved lease recurrences."""
from __future__ import annotations

import json
import unittest

from factory import config, generation
from tests import test_watch_lease_resolution as leases
from tests import test_watch_lease_revision as revision
from tests.test_watch import escalate_row
from tests.test_watch_routing import Install


class InvalidLeaseReceiptTest(unittest.TestCase):
    setUp = leases.WatchLeaseResolutionTest.setUp
    issue = leases.WatchLeaseResolutionTest.issue
    escalation = revision.LeaseRevisionTest.escalation
    shared_recovery = revision.LeaseRevisionTest.shared_recovery
    assert_quiet = leases.WatchLeaseResolutionTest.assert_quiet

    def invalid_receipts(self):
        decision = {"repository": self.repo, "ticket": 200, "actor": "owner",
                    "intent": "fresh", "decision": "d" * 32}
        comment = {"id": 8, "author_association": "OWNER", "user": {"login": "owner"},
                   "created_at": leases.ago(24)}
        payloads = ["{", "null", "[]", "{}"] + [
            json.dumps({**decision, field: value})
            for field, value in (("repository", "other/repo"), ("ticket", 999),
                                 ("actor", "stranger"), ("intent", "restart"),
                                 ("decision", "invalid"), ("decision", None))
        ]
        return [
            {**comment, "body": generation.SHARED_PREFIX + payload}
            for payload in payloads
        ] + [
            {**comment, "body": generation.SHARED_PREFIX + json.dumps(decision), "user": user}
            for user in ({}, None)
        ]

    def test_invalid_receipts_do_not_hide_new_unresolved_cohorts(self):
        for comment in self.invalid_receipts():
            with self.subTest(comment=comment):
                self.install = Install(self, self.repo)
                self.github.issues.clear()
                self.github.timeline.clear()
                self.github.calls.clear()
                for ticket in (200, 300, 400):
                    self.escalation(ticket)
                self.github.issues[200]["comments"] = [comment]
                # Even a matching label transition cannot validate a bad receipt.
                self.github.timeline[200] = [
                    {"event": "commented", "id": 8, "created_at": leases.ago(24)},
                    {"event": "labeled", "label": {"name": config.LABEL_AGENT},
                     "actor": {"login": "owner"}, "created_at": leases.ago(24)},
                ]
                filed = self.install.run()
                self.assertEqual(len(filed), 1)
                self.assertEqual({row["ticket"] for row in filed[0]["rows"]}, {200, 300, 400})
                self.assertEqual(len(self.github.ops("create")), 1)
                self.assertEqual(self.github.ops("comment"), [])

    def test_invalid_neighbor_preserves_recovery_but_not_a_later_lease(self):
        for invalid_first in (True, False):
            with self.subTest(invalid_first=invalid_first):
                self.install = Install(self, self.repo)
                self.github.issues.clear()
                self.github.timeline.clear()
                self.github.calls.clear()
                self.escalation(200, hours=26)
                self.shared_recovery(200)
                valid = self.github.issues[200]["comments"][0]
                invalid = self.invalid_receipts()[0]
                self.github.issues[200]["comments"] = (
                    [invalid, valid] if invalid_first else [valid, invalid]
                )
                self.escalation(300)
                self.escalation(400)
                self.assert_quiet()
                self.install.journal(escalate_row(200, "lease_refused", "new retained fork", at=leases.ago(1)))
                [signal] = self.install.run()
                self.assertEqual({row["ticket"] for row in signal["rows"]}, {200, 300, 400})
                self.assertTrue(all(row["at"] > valid["created_at"] for row in signal["rows"]))
                self.assertEqual(len(self.github.ops("create")), 1)
                self.assertEqual(self.github.ops("comment"), [])

    def test_admission_still_refuses_invalid_individual_receipts(self):
        for comment in self.invalid_receipts():
            with self.subTest(comment=comment), self.assertRaises((KeyError, TypeError, ValueError)):
                generation.shared_requeue([comment], [], self.repo, 200)


if __name__ == "__main__":
    unittest.main()
