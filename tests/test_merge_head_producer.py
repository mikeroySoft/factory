"""Producer policy through the isolated real gate/proof and reviewer harnesses."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_mutation_caller_witness as witness
from tests import test_risk_merge as risk_suite


class MergeHeadProducerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = witness.MutationCallerWitness()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()

    def patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    reviews = risk_suite.HighPipelineBoundaryTest.reviews

    def risk_row(self) -> dict:
        return next(
            row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
            if row.get("event") == "risk-check" and row.get("head") == self.h.head
        )

    def test_bound_pass_does_not_claim_zero_line_vacuity(self) -> None:
        self.h.configure()
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual(self.h.summary(result), {
            "approve": True, "head_accepted": True, "gate_exit": 0,
            "risk": [("PASS", "PASS")],
        })
        row = self.risk_row()
        self.assertEqual(row["mutation_proof"], config.MUTATION_PROOF)
        self.assertEqual(row["mutation_base"], self.h.base)
        self.assertNotIn("mutation_n", row)
        self.assertFalse(dispatch._PENDING_RISK[witness.N]["disagreement"])

    def test_bound_configuration_only_skip_records_vacuous_zero_lines(self) -> None:
        self.h.changed = "M\t.factory.toml\n"
        self.h.configure()
        result = self.h.invoke([witness.NO_CHANGE_EXIT0])
        self.assertEqual(self.h.summary(result), {
            "approve": True, "head_accepted": True, "gate_exit": 0,
            "risk": [("VACUOUS", "PASS")],
        })
        row = self.risk_row()
        self.assertEqual(result["report_status"], "SKIP")
        self.assertEqual(row["mutation_n"], 0)
        self.assertEqual(row["mutation_base"], self.h.base)
        self.assertFalse(dispatch._PENDING_RISK[witness.N]["disagreement"])

    def test_dual_revise_with_passing_mutation_is_not_disagreement(self) -> None:
        self.h.configure()
        self.reviews(("REVISE", "REVISE"))
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual((result["verdict"], result["head_accepted"]), ("REVISE", False))
        self.assertFalse(dispatch._PENDING_RISK[witness.N]["disagreement"])
        self.assertEqual(dispatch.risk_disagreement_transition(
            "previous-head", dispatch._PENDING_RISK[witness.N], self.h.head,
        ), (None, False))

    def test_dual_revise_with_failed_mutation_is_not_disagreement(self) -> None:
        self.h.configure()
        self.reviews(("REVISE", "REVISE"))
        result = self.h.invoke([witness.SURVIVOR_EXIT1])
        self.assertEqual(self.h.summary(result), witness.BLOCKED)
        self.assertEqual(result["verdict"], "REVISE")
        self.assertFalse(dispatch._PENDING_RISK[witness.N]["disagreement"])
        self.assertIn("Blocking mutation: FAIL", result["findings"])

    def test_primary_revise_second_approve_remains_disagreement(self) -> None:
        self.h.configure()
        self.reviews(("REVISE", "APPROVE"))
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual((result["verdict"], result["head_accepted"]), ("REVISE", False))
        self.assertTrue(dispatch._PENDING_RISK[witness.N]["disagreement"])
        self.assertIn("Primary reviewer: REVISE", result["findings"])
        self.assertIn("Second reviewer: APPROVE", result["findings"])

    def test_primary_approve_second_revise_remains_disagreement(self) -> None:
        self.h.configure()
        self.reviews(("APPROVE", "REVISE"))
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual((result["verdict"], result["head_accepted"]), ("REVISE", False))
        self.assertTrue(dispatch._PENDING_RISK[witness.N]["disagreement"])
        self.assertIn("Primary reviewer: APPROVE", result["findings"])
        self.assertIn("Second reviewer: REVISE", result["findings"])

    def test_dual_approve_cannot_override_blocking_mutation_failure(self) -> None:
        self.h.configure()
        result = self.h.invoke([witness.SURVIVOR_EXIT1])
        self.assertEqual(self.h.summary(result), witness.BLOCKED)
        self.assertEqual(result["verdict"], "REVISE")
        self.assertTrue(dispatch._PENDING_RISK[witness.N]["disagreement"])
        self.assertIn("Blocking mutation: FAIL", result["findings"])

    def test_dual_approve_cannot_turn_missing_proof_into_vacuity(self) -> None:
        self.h.configure()
        result = self.h.invoke([witness.MISSING_PROOF_EXIT0])
        self.assertEqual(self.h.summary(result), witness.BLOCKED)
        self.assertEqual(result["verdict"], "REVISE")
        self.assertTrue(dispatch._PENDING_RISK[witness.N]["disagreement"])
        self.assertNotIn("mutation_n", self.risk_row())

    def test_equal_deserialized_verdicts_are_not_model_disagreement(self) -> None:
        self.h.configure()
        primary, second = json.loads('["APPROVE", "APPROVE"]')
        self.assertIsNot(primary, second)
        self.reviews((primary, second))
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))
        self.assertFalse(dispatch._PENDING_RISK[witness.N]["disagreement"])

    def test_passing_mutation_allows_actionable_review_rework(self) -> None:
        self.h.configure()
        self.reviews(("REVISE", "APPROVE"))
        reviewer = dispatch.review.side_effect

        def required_review(*args, **kwargs):
            verdict, findings = reviewer(*args, **kwargs)
            if verdict == "REVISE":
                findings = "## Required fixes\n- factory/example.py:2 repair the changed behavior"
            return verdict, findings

        dispatch.review.side_effect = required_review
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual(result["verdict"], "REVISE")
        state = dispatch._PENDING_RISK[witness.N]
        self.assertTrue(state["actionable"])
        self.assertEqual(dispatch.risk_disagreement_transition(
            "previous-head", state, self.h.head,
        ), (None, False))

    def test_passing_mutation_does_not_make_rejected_review_actionable(self) -> None:
        self.h.configure()
        self.reviews(("APPROVE", "REJECT"))
        result = self.h.invoke([witness.COMPLETE_PASS])
        self.assertEqual(result["verdict"], "REJECT")
        state = dispatch._PENDING_RISK[witness.N]
        self.assertFalse(state["actionable"])
        self.assertEqual(dispatch.risk_disagreement_transition(
            "previous-head", state, self.h.head,
        ), (self.h.head, True))
