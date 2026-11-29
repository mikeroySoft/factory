"""Claim owners land even when obsolete host configuration names another host."""
import unittest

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
