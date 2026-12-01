"""Policy retry races and vetoes must retain their fail-closed land receipts."""
import unittest

import test_merge_policy_retry as retry

from factory import dispatch


class MergePolicyRetryBoundariesTest(unittest.TestCase):
    def setUp(self):
        self.case = retry.MergePolicyRetryTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def test_retry_refuses_lexically_lower_head(self):
        self.case.retry_head = "0" * 40
        self.case.states[70] = ["unknown", "unknown", "clean"]
        dispatch.land_pass(False)
        self.assertEqual(self.case.merged, [80])
        self.assertEqual(self.case.pulls[70], 3)
        self.assertEqual(self.case.exits()[0]["reason"], "ci_pending")
        self.case.refresh.assert_not_called()

    def test_retry_refuses_lexically_lower_base(self):
        self.case.retry_base = "feature"
        self.case.states[70] = ["unknown", "unknown", "clean"]
        dispatch.land_pass(False)
        self.assertEqual(self.case.merged, [80])
        self.assertEqual(self.case.pulls[70], 3)
        self.assertEqual(self.case.exits()[0]["reason"], "ci_pending")
        self.case.refresh.assert_not_called()

    def test_real_veto_is_not_journaled_as_unknown(self):
        self.case.states[70] = ["blocked", "unknown", "clean"]
        dispatch.land_pass(False)
        self.assertEqual(self.case.merged, [80])
        self.assertEqual(self.case.pulls[70], 2)
        self.assertEqual(self.case.exits()[0]["reason"], "ci_pending")
        self.case.refresh.assert_not_called()
