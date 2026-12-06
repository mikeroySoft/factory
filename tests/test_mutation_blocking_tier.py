"""Repository mutation thresholds through the gate and exact-head approval boundary."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from scripts import mutation
from tests import test_mutation_caller_witness as witness
from tests import test_mutation_proof_caller as proof_caller


def survivor(child):
    if mutation.PROOF_ENV in child.kwargs["env"]:
        return witness.SURVIVOR_EXIT1(child)
    return "1 survived\n", int("--blocking" in child.args)


def complete(child):
    if mutation.PROOF_ENV in child.kwargs["env"]:
        return witness.COMPLETE_PASS(child)
    return "0 survived\n", 0


class BlockingTierConfig(unittest.TestCase):
    def test_load_threshold_and_reject_invalid_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(config, "repo_root", return_value=root), mock.patch.object(config, "host_config", return_value={}):
                for value in (None, "Low", "Medium", "High"):
                    with self.subTest(value=value):
                        text = '[repo]\nslug = "acme/widgets"\n[gate]\n'
                        if value is not None:
                            text += f'mutation_blocking_tier = {json.dumps(value)}\n'
                        (root / config.CONFIG_NAME).write_text(text)
                        cfg = config.load(root)
                        self.assertEqual(cfg.mutation_blocking_tier, value or "High")
                        self.assertEqual(config.unknown_keys(cfg.raw_repo), [])
                for value in ('"medium"', '"Critical"', '""', 'false', '1', '[]', '{}'):
                    with self.subTest(invalid=value):
                        (root / config.CONFIG_NAME).write_text(
                            '[repo]\nslug = "acme/widgets"\n[gate]\nmutation_blocking_tier = ' + value)
                        with self.assertRaisesRegex(config.ConfigError, "mutation_blocking_tier"):
                            config.load(root)


class BlockingTierCaller(proof_caller.ProofCallerCases.__bases__[0]):
    def test_medium_survivor_blocks_approval(self):
        self.configure(tier="Medium")
        self.cfg.mutation_blocking_tier = "Medium"
        result = self.invoke([survivor])
        self.assertEqual(result["verdict"], "REVISE")
        self.assertEqual(result["gate_exit"], 1)
        self.assertFalse(result["head_accepted"])
        with mock.patch.object(dispatch, "gh_json") as gh:
            self.assertFalse(dispatch.approve_pr(witness.N, self.head))
        gh.assert_not_called()

    def test_medium_default_and_high_remain_report_only(self):
        self.configure(tier="Medium")
        for threshold in (None, "High"):
            with self.subTest(threshold=threshold):
                if threshold is not None:
                    self.cfg.mutation_blocking_tier = threshold
                result = self.invoke([survivor])
                self.assertEqual((result["verdict"], result["head_accepted"], result["gate_exit"]),
                                 ("APPROVE", True, 0))
                self.assertNotIn("--blocking-mutation", self.gate_cmds[-1])
                self.assertNotIn("--mutation-proof", self.gate_cmds[-1])

    def test_threshold_matrix_and_low_fallback(self):
        self.configure()
        for threshold in ("Low", "Medium", "High"):
            for tier in ("Low", "Medium", "High"):
                for fallback in (False, True) if tier == "Low" else (False,):
                    with self.subTest(threshold=threshold, tier=tier, fallback=fallback):
                        dispatch.configure(self.cfg)
                        self.record_ticket(tier)
                        self.cfg.mutation_blocking_tier = threshold
                        if fallback:
                            dispatch._LOW_FALLBACK.add(witness.N)
                        policy = "Medium" if fallback else tier
                        blocking = ("Low", "Medium", "High").index(policy) >= ("Low", "Medium", "High").index(threshold)
                        runs_gate = policy != "Low" or blocking
                        result = self.invoke(*([[complete]] if runs_gate else []))
                        self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))
                        if runs_gate:
                            self.assertEqual("--blocking-mutation" in self.gate_cmds[-1], blocking)
                            self.assertEqual("--mutation-proof" in self.gate_cmds[-1], blocking)
                        events = lifecycle.read_events(dispatch.EVENTS)
                        without_proof = [e for e in events if e.get("event") != "risk-check"]
                        self.assertEqual(dispatch._head_evidence_matches(without_proof, witness.N, self.head), not blocking)
                        self.assertEqual(len(dispatch._PENDING_SECOND_REVIEWS), int(policy == "High"))

    def test_medium_fixup_uses_blocking_flag(self):
        self.configure(tier="Medium")
        self.cfg.mutation_blocking_tier = "Medium"
        self.cfg.fixups = [["repair"]]
        with mock.patch.object(dispatch, "retry_gate_fixups", return_value=(False, "failed", self.head)) as retry:
            result = self.invoke([survivor])
        self.assertTrue(retry.call_args.kwargs["blocking_mutation"])
        self.assertEqual(result["verdict"], "REVISE")

    def test_missing_legacy_mutation_skips_non_factory_heads(self):
        self.changed = "M\tdocs/guide.md\n"
        self.configure(tier="Medium", proof=None)
        self.cfg.checks = []
        for tier in ("Low", "Medium"):
            with self.subTest(tier=tier):
                self.record_ticket(tier)
                self.cfg.mutation_blocking_tier = tier
                result = self.invoke()
                self.assertEqual(result["verdict"], "APPROVE")
                self.assertEqual(result["risk"][-1], ("SKIP", "PASS"))
                self.assertTrue(result["head_accepted"])

    def test_missing_legacy_mutation_for_factory_code_is_not_worker_rework(self):
        self.configure(tier="Medium", proof=None)
        self.cfg.checks = []
        self.cfg.mutation_blocking_tier = "Medium"
        result = self.invoke()
        self.assertIsNone(result["verdict"])
        self.assertFalse(result["head_accepted"])
        self.assertIn("mutation", result["findings"])

    def test_release_checks_do_not_run_before_medium_review(self):
        self.configure(tier="Medium", proof=None)
        self.cfg.checks = [config.Check("release", ["release-only"], when="release")]
        result = self.invoke()
        self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))
        self.assertEqual(self.gate_cmds, [])

    def test_missing_legacy_mutation_ignores_non_factory_python_and_non_python_factory_files(self):
        self.configure(tier="Medium", proof=None)
        self.cfg.mutation_blocking_tier = "Medium"
        self.cfg.checks = []
        for changed in ("M\ttools/example.py\n", "M\tfactory/notes.md\n",
                        "R100\tfactory/notes.md\ttools/notes.py\n"):
            with self.subTest(changed=changed):
                self.changed = changed
                result = self.invoke()
                self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))
                self.assertEqual(result["risk"][-1], ("SKIP", "PASS"))

    def test_missing_mutation_on_renamed_factory_python_stops_without_worker_rework(self):
        self.configure(tier="Medium", proof=None)
        self.cfg.mutation_blocking_tier = "Medium"
        self.cfg.checks = []
        for changed in ("M\tfactory/example.py\n",
                        "R100\tfactory/example.py\ttools/example.py\n",
                        "R100\ttools/example.py\tfactory/example.py\n"):
            with self.subTest(changed=changed):
                self.changed = changed
                verdict, findings, pr_failed = dispatch.pr_gate_and_review(
                    self.root, witness.N, "attempt report", self.head, {},
                )
                self.assertIsNone(verdict)
                self.assertIn("mutation check missing", findings)
                self.assertFalse(pr_failed)
                with mock.patch.object(dispatch, "gh_json") as gh:
                    self.assertFalse(dispatch.approve_pr(witness.N, self.head))
                gh.assert_not_called()

    def test_cached_legacy_mutation_failure_requests_worker_rework(self):
        self.configure(tier="Medium", proof=None)
        self.cfg.mutation_blocking_tier = "Medium"
        # Even an old cache's success bit cannot override its explicit mutation failure.
        report = "# Gate report (pr tier)\n\n- mutation: FAIL\n"
        verdict, _, pr_failed = dispatch.pr_gate_and_review(
            self.root, witness.N, "attempt report", self.head, {self.head: (True, report)},
        )
        self.assertEqual(verdict, "REVISE")
        self.assertTrue(pr_failed)
        with mock.patch.object(dispatch, "gh_json") as gh:
            self.assertFalse(dispatch.approve_pr(witness.N, self.head))
        gh.assert_not_called()

    def test_low_fallback_approval_requires_medium_mutation_evidence(self):
        self.configure(tier="Low")
        self.cfg.mutation_blocking_tier = "Medium"
        dispatch._LOW_FALLBACK.add(witness.N)
        self._review(self.root, witness.N, "attempt report", self.head)
        # No earlier risk-check row from another matrix cell may mask missing proof.
        with mock.patch.object(dispatch, "gh_json") as gh:
            self.assertFalse(dispatch.approve_pr(witness.N, self.head))
        gh.assert_not_called()
        result = self.invoke([complete])
        self.assertEqual((result["verdict"], result["head_accepted"]), ("APPROVE", True))

    def test_high_head_in_low_fallback_still_requires_high_proof_and_both_reviews(self):
        self.configure(tier="High")
        dispatch._LOW_FALLBACK.add(witness.N)
        result = self.invoke([complete])
        self.assertTrue(result["head_accepted"])
        events = lifecycle.read_events(dispatch.EVENTS)
        for omitted in ("risk-check", "second"):
            with self.subTest(omitted=omitted):
                incomplete = [
                    event for event in events
                    if event.get("event") != omitted and event.get("role") != omitted
                ]
                with mock.patch.object(lifecycle, "read_events", return_value=incomplete), \
                        mock.patch.object(dispatch, "gh_json") as gh:
                    self.assertFalse(dispatch.approve_pr(witness.N, self.head))
                gh.assert_not_called()
