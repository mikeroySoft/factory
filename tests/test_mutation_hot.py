"""All changed-line candidates are required; timeout kills retain their identities.

The existing fixtures run real enumeration, preparation, worker queues and proof reading;
only cosmic-ray's database/trial and the baseline child are synthetic boundaries.
"""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from unittest import mock

from factory import gate, mutation_scope
from scripts import mutation
from tests.test_mutation_input_integrity import ProducerFixture
from tests.test_mutation_proof import (
    KILLED,
    NOT_STARTED_CLOCK,
    SPEC,
    RunnerHarness,
    TestOutcome,
    outcome,
)
from tests.test_mutation_scope import commit


class HotEnumerationTest(ProducerFixture):
    def test_more_than_cap_hot_mutants_all_run_and_print_total(self):
        total = mutation.CAP + 7
        source = "".join(f"hot{i} = {i + 1000}\n" for i in range(total))
        source += "cold = 99\n"
        self.head = commit(self.root, {"factory/example.py": source}, "many hot candidates")
        # Retain one unchanged candidate, so neither mode can hide a missing hot mutant
        # behind a cold fill entry.
        self.base = self.head
        source = "".join(f"hot{i} = {i + 2000}\n" for i in range(total)) + "cold = 99\n"
        self.head = commit(self.root, {"factory/example.py": source}, "change every hot line")
        for argv in (("--blocking",), ()):
            with self.subTest(argv=argv):
                code, output, log = self.produce(argv)
                record = self.record()
                self.assertEqual(len(log["mutants"]), total)
                self.assertEqual({key[1][0] for key, _ in log["mutants"]}, set(range(1, total + 1)))
                self.assertEqual((record["hot"], record["counts"]["planned"],
                                  record["counts"]["ran"], record["status"]),
                                 (total, total, total, "complete"))
                self.assertIn(f"{total} changed-line mutants", output)
                self.assertIn(f"ran {total} of {total} mutants", output)
                if argv:
                    self.assertEqual(self.verdict(code), "PASS")
                    # Same capped N/N claim that previously passed: the hot set is larger.
                    record["hot"] = total + 1
                    verdict, why = gate.read_mutation_proof(
                        json.dumps(record).encode(), code, mutation_scope.compute(self.base),
                    )
                    self.assertEqual(verdict, "FAIL")
                    self.assertIn("hot", why)


class HotProofTest(RunnerHarness):
    def test_gate_reports_exact_unrun_hot_total(self):
        code, _, _ = self.runner(["--blocking"])
        record = self.record()
        record["hot"] = mutation.CAP + 7
        verdict, why = gate.read_mutation_proof(
            json.dumps(record).encode(), code, mutation_scope.compute(self.base),
        )
        self.assertEqual(verdict, "FAIL")
        self.assertIn(f"{record['hot']} changed-line mutants", why)

    def test_hot_set_larger_than_budget_is_incomplete_never_pass(self):
        total = mutation.CAP + 7
        for result, clock, cut in (
            (KILLED, NOT_STARTED_CLOCK, 0),
            (outcome(TestOutcome.KILLED, "timeout"), [0, 0, 0, 0.1, 0.2, 0.9, 2, 2], 1),
        ):
            with self.subTest(cut=cut):
                code, output, _ = self.runner(["--blocking"], result, clock=clock,
                                              sampled=([SPEC] * total, total))
                record = self.record()
                self.assertEqual((record["status"], record["reason"], record["hot"]),
                                 ("incomplete", "deadline", total))
                self.assertEqual((record["counts"]["ran"], record["counts"]["cut_short"],
                                  record["counts"]["not_started"]), (0, cut, total - cut))
                self.assertEqual(record["timeout_mutants"], [])
                self.assertIn("incomplete:", output)
                self.assertEqual(self.verdict(code), "FAIL")

    def test_runner_cannot_call_a_truncated_hot_set_complete(self):
        total = mutation.CAP + 7
        code, output, _ = self.runner(["--blocking"],
                                      sampled=([SPEC] * mutation.CAP, total))
        record = self.record()
        self.assertEqual((record["status"], record["reason"], record["hot"]),
                         ("incomplete", "hot-not-run", total))
        self.assertIn(f"incomplete: ran {mutation.CAP} of {total} changed-line mutants", output)
        self.assertEqual(self.verdict(code), "FAIL")

    def test_timeout_identities_survive_proof_transport_into_gate_report(self):
        second = SimpleNamespace(**{**vars(SPEC), "operator_name": "core/OtherReplacer"})
        code, output, _ = self.runner(
            ["--blocking"], outcome(TestOutcome.KILLED, "timeout"),
            sampled=([SPEC, second], 2),
        )
        identities = sorted(f"{spec.module_path}:{spec.start_pos[0]}: {spec.operator_name}"
                            for spec in (SPEC, second))
        record = self.record()
        self.assertEqual(record["timeout_mutants"], identities)
        self.assertEqual((record["counts"]["killed"], record["counts"]["timeouts"]), (2, 2))
        for identity in identities:
            self.assertIn(f"timeout: {identity}", output)

        # The child need not echo identities: the gate must retain the record's evidence
        # before its private temporary record is deleted.
        def timed(cmd, proof_path=None, **kwargs):
            mutation.write_proof(str(proof_path), record)
            return subprocess.CompletedProcess(cmd, code, "", "")

        with mock.patch.object(gate, "timed", timed), \
                mock.patch.object(gate, "_trusted_mutation_command", lambda cmd, *_: cmd), \
                mock.patch.object(gate.lifecycle, "current", return_value=None):
            passed, report, status, _ = gate.run_mutation_proof(["mutation"], self.base)
        self.assertEqual((passed, status), (True, "PASS"))
        for identity in identities:
            self.assertIn(f"timeout: {identity}", report)

    def test_reader_requires_hot_total_and_consistent_timeout_identities(self):
        code, _, _ = self.runner(["--blocking"])
        record = self.record()
        self.assertEqual(self.verdict(code), "PASS")
        expected = mutation_scope.compute(self.base)
        for changes in ({"hot": True}, {"hot": -1}, {"timeout_mutants": "not a list"},
                        {"timeout_mutants": [""]}, {"timeout_mutants": ["unexpected timeout"]}):
            with self.subTest(changes=changes):
                bad = {**record, **changes}
                self.assertEqual(gate.read_mutation_proof(json.dumps(bad).encode(), code, expected)[0],
                                 "FAIL")
        for key in ("hot", "timeout_mutants"):
            with self.subTest(missing=key):
                bad = {**record}
                bad.pop(key, None)
                self.assertEqual(gate.read_mutation_proof(json.dumps(bad).encode(), code, expected)[0],
                                 "FAIL")
