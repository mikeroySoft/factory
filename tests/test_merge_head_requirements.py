"""Exact-head merge admission, including #1028's refreshed/held head shape."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle

HEAD = "eaaa277918584a468946bf5f8766aa623708be3d"
OLD = "b" * 40


class MergeHeadRequirementsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cfg = config.Config(root, "acme/widgets")
        self.cfg.checks = [
            config.Check("test-pr-tier", ["test"], when="pr"),
            config.Check("mutation", ["mutation"], when="pr"),
        ]
        self.enterContext(mock.patch.multiple(
            dispatch, cfg=self.cfg, ROOT=root, FACTORY=root / ".factory",
            REPO=self.cfg.repo, UPSTREAM=None, EVENTS=root / ".factory/events.jsonl", create=True,
        ))
        self.enterContext(mock.patch.object(lifecycle, "current", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=False))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.enterContext(mock.patch.object(dispatch, "cleanup_after_merge"))
        self.enterContext(mock.patch.object(dispatch, "retain_handoff"))
        self.enterContext(mock.patch.object(dispatch, "escalate"))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]))
        self.enterContext(mock.patch.object(dispatch, "triage_cancelled", side_effect=lambda _p, checks, *_: checks))
        self.pr = {
            "number": 1028, "headRefName": "agent/889", "headRefOid": HEAD,
            "baseRefName": "main", "isDraft": False, "state": "OPEN",
            "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "APPROVED",
            "title": "Preserve no-PR handoff", "files": [{"path": "factory/dispatch.py"}],
        }
        self.issue = {"title": "Preserve no-PR handoff", "labels": []}
        self.final_hold = False
        self.views = 0
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.github))
        self.commands = self.enterContext(mock.patch.object(
            dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", ""),
        ))

    def github(self, args):
        if args[:2] == ["pr", "list"]:
            return [self.pr]
        if args[:2] == ["pr", "view"]:
            self.views += 1
            if self.final_hold and self.views >= 2:
                self.pr["labels"].append({"name": "factory-held"})
            return self.pr
        if args[:2] == ["issue", "view"]:
            return self.issue
        if args[0] == "api":
            return {"behind_by": 0}
        self.fail(str(args))

    def evidence(self, *, tier="High", mutation="PASS", pr_gate="PASS", second=True, head=HEAD):
        rows = [
            {"event": "risk", "tier": tier, "matched_rules": ["high:dispatcher"]},
            {"event": "refreshed", "gate_head": head, "actual_head": head, "gate": "PASS"},
            {"event": "attempt", "worker_model": "worker/model", "gate": "PASS", "actual_head": head},
            {"event": "review", "role": "primary", "actual_head": head,
             "accepted": True, "verdict": "APPROVE", "model": "primary/model"},
            {"event": "risk-check", "mutation": mutation, "pr_gate": pr_gate,
             "pr_checks": {"test-pr-tier": pr_gate, "mutation": mutation}},
            {"event": "approved", "pr": 1028, "gate_head": head, "review_head": head},
        ]
        if second:
            rows.append({"event": "review", "role": "second", "actual_head": head,
                         "accepted": True, "verdict": "APPROVE", "model": "second/model"})
        for row in rows:
            lifecycle.append(dispatch.EVENTS, {"ticket": 889, "head": head, **row})

    def merged(self):
        return any(c.args[0][:3] == ["gh", "pr", "merge"] for c in self.commands.call_args_list)

    def refusal(self):
        rows = lifecycle.read_events(dispatch.EVENTS)
        return "\n".join(row.get("rationale", "") for row in rows if row.get("stage") == "merge")

    def assert_refused(self, reason):
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged())
        self.assertIn(reason, self.refusal())
        self.assertTrue(any("--remove-label" in c.args[0] for c in self.commands.call_args_list))

    def test_1028_shape_refuses_skipped_tiers_and_one_review(self):
        self.evidence(mutation="SKIP", pr_gate="SKIP", second=False)
        self.assert_refused("test-pr-tier")
        self.assertIn("mutation", self.refusal())
        self.assertIn("1 of 2", self.refusal())

    def test_high_mutation_skip_and_absent_never_approve_or_merge(self):
        for mutation in ("SKIP", None):
            with self.subTest(mutation=mutation):
                dispatch.EVENTS.unlink(missing_ok=True)
                self.commands.reset_mock()
                self.evidence(mutation=mutation)
                self.assertFalse(dispatch.approve_pr(889, HEAD))
                self.assert_refused("mutation")

    def test_high_missing_pr_tier_result_is_named(self):
        self.evidence(pr_gate=None)
        self.assert_refused("test-pr-tier")

    def test_high_failed_pr_check_cannot_hide_behind_aggregate_pass(self):
        self.evidence()
        dispatch.record("risk-check", ticket=889, head=HEAD, mutation="PASS", pr_gate="PASS",
                        pr_checks={"test-pr-tier": "SKIP", "mutation": "PASS"})
        self.assert_refused("test-pr-tier")

    def test_exact_head_requires_two_reviews(self):
        self.evidence(head=OLD)
        self.evidence(second=False)
        self.assert_refused("1 of 2")

    def test_complete_high_head_merges(self):
        self.evidence()
        self.assertTrue(dispatch.approve_pr(889, HEAD))
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_1013_bound_zero_line_config_proof_merges(self):
        self.pr["headRefOid"] = head = "fdd95548" + "a" * 32
        self.pr["files"] = [{"path": ".factory.toml"}]
        self.evidence(head=head)
        dispatch.record("risk-check", ticket=889, head=head, mutation="VACUOUS", mutation_n=0,
                        mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                        mutation_scope="d" * 64, pr_gate="PASS",
                        pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_unbound_or_nonzero_vacuous_result_refuses(self):
        for extra in ({}, {"mutation_n": 1}, {"mutation_n": 0}):
            with self.subTest(extra=extra):
                dispatch.EVENTS.unlink(missing_ok=True)
                self.commands.reset_mock()
                self.evidence(mutation="VACUOUS")
                dispatch.record("risk-check", ticket=889, head=HEAD, mutation="VACUOUS",
                                pr_gate="PASS", **extra)
                self.assert_refused("mutation")

    def test_medium_keeps_gate_plus_one_primary_policy(self):
        self.pr["files"] = [{"path": "factory/brief.py"}]
        self.evidence(tier="Medium", mutation="SKIP", pr_gate="SKIP", second=False)
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_1028_medium_held_pr_cannot_merge_then_reviewed_release_merges(self):
        self.pr["files"] = [{"path": "factory/brief.py"}]
        self.evidence(tier="Medium", mutation="SKIP", pr_gate="SKIP", second=False)
        self.pr["labels"].append({"name": "factory-held"})
        dispatch.approve_pr(889, HEAD)
        self.assertFalse(any("--add-label" in c.args[0] for c in self.commands.call_args_list))
        self.assert_refused("factory-held")
        self.pr["labels"] = [{"name": config.LABEL_APPROVED}]
        self.pr["headRefOid"] = OLD
        dispatch.record("risk", ticket=889, head=OLD, tier="Medium", matched_rules=["medium:fixture"])
        dispatch.record("attempt", ticket=889, head=OLD, actual_head=OLD, gate="PASS")
        self.assertFalse(dispatch.approve_pr(889, OLD))  # Prior-head verdict is not transferable.
        result = {
            "verdict": "APPROVE", "accepted": True, "parsed": True, "usage": None,
            "actual_head": OLD, "counts": {}, "reason": None, "rejection_reason": None,
            "returncode": 0, "findings": "reviewed exact head",
        }
        with mock.patch("factory.binding.accepted", return_value=None), \
                mock.patch.object(dispatch, "review_prompt", return_value="review packet"), \
                mock.patch.object(dispatch, "_native_proof", return_value=""), \
                mock.patch.object(dispatch, "run_reviewer", return_value=result), \
                mock.patch.object(dispatch, "run_gate", return_value=(True, "- test-pr-tier: PASS\n")), \
                mock.patch.dict(dispatch._PENDING_REVIEWS, clear=True):
            verdict, _, _ = dispatch.pr_gate_and_review(Path("."), 889, "refresh", OLD, {})
        self.assertEqual(verdict, "APPROVE")
        self.assertTrue(dispatch.approve_pr(889, OLD))
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())

    def test_issue_hold_refuses_approval_and_merge(self):
        self.evidence()
        self.issue["labels"] = [{"name": "factory-held"}]
        dispatch.approve_pr(889, HEAD)
        self.assertFalse(any("--add-label" in c.args[0] for c in self.commands.call_args_list))
        self.assert_refused("factory-held")

    def test_hold_added_at_final_merge_read_refuses(self):
        self.evidence()
        self.final_hold = True
        self.assert_refused("factory-held")

    def test_missing_mutation_for_config_is_not_synthesized_as_skip(self):
        self.evidence()

        def review(*_args, role="primary", **_kwargs):
            pending = dispatch._PENDING_SECOND_REVIEWS if role == "second" else dispatch._PENDING_REVIEWS
            pending[889] = {"verdict": "APPROVE", "model": f"{role}/model"}
            return "APPROVE", "ok"

        with mock.patch.object(dispatch, "run_gate", return_value=(True, "- test-pr-tier: PASS\n")), \
                mock.patch.object(dispatch, "review", side_effect=review), \
                mock.patch.dict(dispatch._PENDING_REVIEWS, clear=True), \
                mock.patch.dict(dispatch._PENDING_SECOND_REVIEWS, clear=True), \
                mock.patch.dict(dispatch._PENDING_RISK, clear=True):
            verdict, _, _ = dispatch.pr_gate_and_review(Path("."), 889, "refresh", HEAD, {})
        self.assertEqual(verdict, "REVISE")
        row = lifecycle.read_events(dispatch.EVENTS)[-1]
        self.assertEqual(row["mutation"], "MISSING")
        self.assertFalse(dispatch._head_evidence_matches(lifecycle.read_events(dispatch.EVENTS), 889, HEAD))

    def test_configured_proof_name_allows_only_bound_vacuous_merge(self):
        self.cfg.checks[1] = config.Check(
            "proofs/mutation v1.py", ["mutation"], when="pr", proof=config.MUTATION_PROOF,
        )
        self.evidence()
        dispatch.record("risk-check", ticket=889, head=HEAD, mutation="VACUOUS", mutation_n=0,
                        mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                        mutation_scope="d" * 64, pr_gate="PASS",
                        pr_checks={"test-pr-tier": "PASS", "proofs/mutation v1.py": "SKIP"})
        self.assertTrue(dispatch.approve_pr(889, HEAD))
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())


class VacuousProofJournalTest(unittest.TestCase):
    def test_real_zero_line_config_proof_is_distinct_from_not_run(self):
        from tests import test_mutation_caller_witness as witness

        harness = witness.MutationCallerWitness()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        harness.changed = "M\t.factory.toml\n"
        harness.configure()
        result = harness.invoke([witness.NO_CHANGE_EXIT0])
        row = next(
            row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
            if row.get("event") == "risk-check"
        )
        self.assertEqual((row["mutation"], row["mutation_n"]), ("VACUOUS", 0))
        self.assertEqual((row["head"], row["mutation_base"]), (harness.head, harness.base))
        self.assertRegex(row["mutation_scope"], r"^[0-9a-f]{64}$")
        self.assertEqual(row["mutation_proof"], config.MUTATION_PROOF)
        self.assertEqual(row["pr_checks"], {"mutation": "SKIP"})
        self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))


class ConfiguredCheckJournalTest(unittest.TestCase):
    def test_complete_configured_names_reach_approval_without_reading_check_output(self):
        from tests import test_mutation_caller_witness as witness

        for name in ("integration.py", "integration suite", "suites/api", "check: shard"):
            with self.subTest(name=name):
                harness = witness.MutationCallerWitness()
                try:
                    harness.setUp()
                    harness.configure()
                    harness.cfg.checks.insert(0, config.Check(name, ["integration"], when="pr"))
                    # A successful child's output cannot overwrite its gate-written summary.
                    output = f"- {name}: FAIL\n"
                    result = harness.invoke([(output, 0)], [witness.COMPLETE_PASS])
                    row = next(
                        row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
                        if row.get("event") == "risk-check"
                    )
                    self.assertEqual(row["pr_checks"], {name: "PASS", "mutation": "PASS"})
                    self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))
                finally:
                    harness.doCleanups()

    def test_configured_proof_names_preserve_pass_and_zero_line_vacuity(self):
        from tests import test_mutation_caller_witness as witness

        for name in ("mutation-proof", "proofs/mutation v1.py"):
            for vacuous in (False, True):
                with self.subTest(name=name, vacuous=vacuous):
                    harness = witness.MutationCallerWitness()
                    try:
                        harness.setUp()
                        if vacuous:
                            harness.changed = "M\t.factory.toml\n"
                        harness.configure()
                        harness.cfg.checks[0].name = name
                        result = harness.invoke([
                            witness.NO_CHANGE_EXIT0 if vacuous else witness.COMPLETE_PASS,
                        ])
                        row = next(
                            row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
                            if row.get("event") == "risk-check"
                        )
                        self.assertEqual(row["pr_checks"], {name: "SKIP" if vacuous else "PASS"})
                        self.assertEqual(row["mutation"], "VACUOUS" if vacuous else "PASS")
                        if vacuous:
                            self.assertEqual(row["mutation_n"], 0)
                        self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))
                    finally:
                        harness.doCleanups()
