"""A running local pipeline retains its claim across remote heartbeat expiry."""
import copy
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from tests import test_host_claims


class RunningHostClaimTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_long_attempt_keeps_own_claim_live_without_escalation(self):
        tank = self.dispatcher("tank")
        future = datetime.now(UTC) + timedelta(hours=3)

        def long_pr_gate(*args):
            self.github.open_prs = [{"number": 70}]
            clock.now.return_value = future
            claims = tank.host_claims(7)
            self.assertEqual(tank.live_host_claims(claims), claims)
            self.assertIsNone(tank.interrupted_host_claim(7, claims))
            self.assertEqual(tank.frontier()[0]["held"], "host claim (tank)")
            return "APPROVE", "", False

        with mock.patch.object(tank, "datetime", wraps=datetime) as clock, \
                mock.patch.object(tank, "pr_gate_and_review", side_effect=long_pr_gate), \
                mock.patch.object(tank, "escalate") as escalate:
            clock.now.return_value = datetime.now(UTC)
            tank.process_ticket(copy.deepcopy(self.github.issue), 1, False)
            escalate.assert_not_called()
            self.assertEqual(tank.live_host_claims(tank.host_claims(7)), [])
        self.assertNotIn({"name": "ready-for-human"}, self.github.issue["labels"])
        self.assertEqual(self.launched, ["tank"])
