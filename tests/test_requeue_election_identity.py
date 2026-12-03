"""Requeue admission preserves the elected claim's exact identity."""
import copy
import threading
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

    def test_live_target_claim_cannot_cancel_explicit_requeue_pin(self):
        ultron, tank = self.dispatcher("ultron"), self.dispatcher("tank")
        stale = copy.deepcopy(self.github.issue)
        before_post, allow_post = threading.Event(), threading.Event()
        posted, finish_admission = threading.Event(), threading.Event()
        tank_read, ultron_read = tank.gh_json, ultron.gh_json
        acquire = ultron.acquire_host_claim
        target_claims, errors = [], []

        def target_read(argv):
            if "--method" not in argv or argv[argv.index("--method") + 1] != "POST":
                return tank_read(argv)
            before_post.set()
            self.assertTrue(allow_post.wait(5))
            result = tank_read(argv)
            posted.set()
            self.assertTrue(finish_admission.wait(5))
            return result

        def target_admission():
            try:
                target_claims.append(tank.acquire_host_claim(
                    7, copy.deepcopy(self.github.issue), [],
                ))
            except AssertionError as exc:
                errors.append(exc)

        contender = threading.Thread(target=target_admission)

        def foreign_read(argv):
            result = ultron_read(argv)
            if "--method" in argv and argv[argv.index("--method") + 1] == "POST":
                allow_post.set()
                self.assertTrue(posted.wait(5))
                claims = ultron.host_claims(7)
                self.assertEqual([row["host"] for row in claims], ["ultron", "tank"])
                self.assertEqual(len(ultron.live_host_claims(claims)), 2)
            return result

        def requeue_then_acquire(n, issue, claims, **kwargs):
            self.assertEqual(claims, [])
            tank.unclaim(7, "--add-label", tank.LABEL_AGENT, host="tank")
            contender.start()
            self.assertTrue(before_post.wait(5))
            return acquire(n, issue, claims, **kwargs)

        with mock.patch.object(tank, "gh_json", side_effect=target_read), \
                mock.patch.object(ultron, "gh_json", side_effect=foreign_read), \
                mock.patch.object(ultron, "acquire_host_claim", side_effect=requeue_then_acquire):
            try:
                ultron.process_ticket(stale, 1, False)
            finally:
                allow_post.set()
                finish_admission.set()
                if contender.ident is not None:
                    contender.join(5)
                for claim in target_claims:
                    if claim is not None:
                        self.addCleanup(claim.release)

        self.assertFalse(contender.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.launched, [])
        self.assertEqual(len(target_claims), 1)
        self.assertIsNotNone(target_claims[0])
        self.assertEqual(tank.owned_host_claim(7)["host"], "tank")
        self.assertEqual([row["host"] for row in tank.host_claims(7)], ["tank"])
        self.assertEqual({row["name"] for row in self.github.issue["labels"]},
                         {tank.LABEL_AGENT, "host:tank"})


if __name__ == "__main__":
    unittest.main()
