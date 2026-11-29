"""Requeue admission preserves the elected claim's exact identity."""
import copy
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from tests import test_host_claims


class RequeueElectionIdentityTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_lower_id_loser_cannot_replace_earlier_elected_claim(self):
        loser = self.dispatcher("ultron")
        winner = self.dispatcher("tank")
        stale_issue = copy.deepcopy(self.github.issue)
        published = []

        def publish_winner(*_args):
            self.github.next_id = 10
            published.append(self.github.add_claim(
                "tank", datetime.now(UTC) - timedelta(seconds=1),
            ))
            self.github.next_id = 2

        with mock.patch.object(loser, "admit_plan", side_effect=publish_winner):
            loser.process_ticket(stale_issue, 1, False)

        self.assertEqual(self.launched, [])
        self.assertIsNone(loser.owned_host_claim(7))
        elected = winner.owned_host_claim(7)
        self.assertEqual((elected["host"], elected["id"]), ("tank", 10))
        self.assertEqual(self.github.comments, published)
        self.assertEqual(
            [row["name"] for row in self.github.issue["labels"]
             if row["name"].startswith("host:")],
            ["host:tank"],
        )

    def test_equal_elected_comment_id_admits_owner(self):
        tank = self.dispatcher("tank")
        self.github.next_id = 2
        claim = tank.acquire_host_claim(7, copy.deepcopy(self.github.issue), [])
        self.assertIsNotNone(claim)
        self.addCleanup(claim.release)
        self.assertEqual(tank.owned_host_claim(7)["id"], 2)
        self.assertEqual(self.github.comments[0]["id"], claim.comment["id"])

    def test_cleanup_preserves_other_same_host_claim_on_either_side_of_id(self):
        from factory import lifecycle

        tank = self.dispatcher("tank")
        for other_first in (False, True):
            with self.subTest(other_first=other_first):
                self.github.comments.clear()
                first = self.github.add_claim("tank", datetime.now(UTC))
                second = self.github.add_claim("tank", datetime.now(UTC))
                own, other = (second, first) if other_first else (first, second)
                before = len([row for row in lifecycle.read_events(tank.EVENTS)
                              if row.get("event") == "claim-label-removed"])
                tank.delete_host_claim(7, {**own, "host": "tank"})
                self.assertEqual(self.github.comments, [other])
                self.assertIn({"name": "host:tank"}, self.github.issue["labels"])
                self.assertEqual(
                    len([row for row in lifecycle.read_events(tank.EVENTS)
                         if row.get("event") == "claim-label-removed"]), before,
                )


if __name__ == "__main__":
    unittest.main()
