"""Claim owners land even when obsolete host configuration names another host."""
import unittest
from unittest import mock

from tests import test_land_host as fixture


class ClaimOwnerLandingTest(unittest.TestCase):
    setUp = fixture.LandHostTest.setUp
    dispatcher = fixture.LandHostTest.dispatcher
    claim = fixture.LandHostTest.claim
    approve = fixture.LandHostTest.approve

    def test_claim_owner_ignores_legacy_land_host(self):
        ultron = self.dispatcher("ultron")
        self.claim("ultron")
        self.approve(ultron)
        ultron.land_pass(False)
        self.assertTrue(self.github.merged)

    def test_expired_foreign_claim_with_local_evidence_lands(self):
        tank = self.dispatcher("tank")
        self.claim("ultron", age=3 * 3600)
        self.approve(tank)
        tank.land_pass(False)
        self.assertTrue(self.github.merged)

    def test_live_foreign_claim_preserves_approval(self):
        tank = self.dispatcher("tank")
        self.claim("ultron")
        self.github.pr_labels.add("factory-approved")
        tank.merge_pass_locked(False)
        self.assertFalse(self.github.merged)
        self.assertIn("factory-approved", self.github.pr_labels)
        self.assertEqual(self.commands["tank"], [])

    def test_expired_foreign_claim_without_evidence_preserves_approval(self):
        tank = self.dispatcher("tank")
        self.claim("ultron", age=3 * 3600)
        self.github.pr_labels.add("factory-approved")
        tank.merge_pass_locked(False)
        self.assertFalse(self.github.merged)
        self.assertIn("factory-approved", self.github.pr_labels)
        self.assertEqual(self.commands["tank"], [])

    def test_non_triage_host_does_not_promote_lessons(self):
        ultron = self.dispatcher("ultron")
        ultron.cfg.triage_host = "tank"
        with mock.patch("factory.learn.promote_pass") as promote:
            ultron.merge_pass_locked(False)
        promote.assert_not_called()
