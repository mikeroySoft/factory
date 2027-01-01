"""All changed-line candidates are required; timeout kills retain their identities.

The existing fixtures run real enumeration, preparation, worker queues and proof reading;
only cosmic-ray's database/trial and the baseline child are synthetic boundaries.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from factory import dispatch, gate, mutation_scope
from scripts import mutation
from tests import test_mutation_caller_witness as witness
from tests.test_mutation_input_integrity import ProducerFixture
from tests.test_mutation_proof import (
    EMPTY,
    KILLED,
    NOT_STARTED_CLOCK,
    SCOPE,
    SKIP,
    SPEC,
    RunnerHarness,
    TestOutcome,
    fake_runner,
    outcome,
    read,
    record,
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
            (outcome(TestOutcome.KILLED, "timeout"), [0, 0, 0, 0.1, 0.2, 0.875, 2, 2], 1),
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

    def test_lifecycle_override_retains_validated_timeout_evidence(self):
        total = 81
        identities = [f"factory/example.py:{i}: core/NumberReplacer" for i in range(total)]
        proof = record(hot=total, timeout_mutants=identities,
                       scope=mutation_scope.compute(self.base).receipt(),
                       counts={"planned": total, "ran": total, "killed": total, "timeouts": total})

        def timed(cmd, proof_path=None, **kwargs):
            mutation.write_proof(str(proof_path), proof)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        for reason in ("check_timeout", "check_terminated_by_signal"):
            with self.subTest(reason=reason), \
                    mock.patch.object(gate, "timed", timed), \
                    mock.patch.object(gate, "_trusted_mutation_command", lambda cmd, *_: cmd), \
                    mock.patch.object(gate.lifecycle, "current",
                                      return_value=SimpleNamespace(reason=reason, outcome="unknown")):
                passed, report, status, binding = gate.run_mutation_proof(["mutation"], self.base)
            self.assertEqual((passed, status, binding), (False, "FAIL", ""))
            self.assertIn(f"mutation proof: FAIL ({reason} overrides", report)
            self.assertIn(f"{total} changed-line mutants", report)
            for identity in identities:
                self.assertIn(f"timeout: {identity}", report)

    def test_post_run_changed_paths_are_bounded_before_timeout_details(self):
        expected = mutation_scope.compute(self.base)
        identity = "factory/example.py:1: core/NumberReplacer"
        proof = record(hot=1, timeout_mutants=[identity], scope=expected.receipt(),
                       counts={"planned": 1, "ran": 1, "killed": 1, "timeouts": 1})
        changed = [f"factory/input{i:02}.py" for i in range(21)]

        def timed(cmd, proof_path=None, **kwargs):
            mutation.write_proof(str(proof_path), proof)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(gate, "timed", timed), \
                mock.patch.object(gate, "_trusted_mutation_command", lambda cmd, *_: cmd), \
                mock.patch.object(mutation_scope, "tracked_mismatches", side_effect=[[], changed]), \
                mock.patch.object(gate.lifecycle, "current", return_value=None):
            passed, report, status, binding = gate.run_mutation_proof(["mutation"], self.base)
        self.assertEqual((passed, status, binding), (False, "FAIL", ""))
        self.assertIn(
            f"mutation proof: FAIL (tracked inputs changed during the run: "
            f"{', '.join(changed[:20])})\n1 changed-line mutants\ntimeout: {identity}\n",
            report,
        )
        self.assertNotIn(changed[20], report)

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


class HotRecordBoundaryTest(unittest.TestCase):
    def test_named_proof_fields_preserve_full_hot_coverage_validation(self):
        total = mutation.CAP + 7
        for hot, status in ((total, "PASS"), (total + 1, "FAIL")):
            with self.subTest(hot=hot):
                proof = record(hot=hot, counts={"planned": total, "ran": total, "killed": total})
                verdict, why = gate.read_mutation_proof(
                    data=json.dumps(proof).encode(), returncode=0, expected=SCOPE,
                )
                self.assertEqual(verdict, status)
                self.assertIn(f"{hot} changed-line mutants", why)

    def test_hot_total_requires_a_nonnegative_json_integer(self):
        for hot in (True, False, -1, 1.0, "1", None, [], {}):
            with self.subTest(hot=hot):
                self.assertEqual(read(record(hot=hot)), "FAIL")
        self.assertEqual(read(record(hot=2)), "PASS")

    def test_timeout_identities_must_be_nonempty_strings(self):
        for identities in ([""], [42], [None], [False], [[]]):
            with self.subTest(identities=identities):
                self.assertEqual(
                    read(record(timeout_mutants=identities, counts={"timeouts": 1})), "FAIL",
                )

    def test_timeout_count_requires_every_identity_and_no_extras(self):
        identity = "factory/example.py:1: core/NumberReplacer"
        for identities, timeouts in (([], 1), ([identity], 0)):
            with self.subTest(identities=identities, timeouts=timeouts):
                self.assertEqual(
                    read(record(timeout_mutants=identities, counts={"timeouts": timeouts})), "FAIL",
                )

    def test_large_timeout_set_is_valid_and_every_identity_is_reported(self):
        # Exceed CPython 3.15's integer cache so count equality is by value, not identity.
        total = 1025
        identities = [f"factory/example.py:{i}: core/NumberReplacer" for i in range(1, total + 1)]
        proof = record(hot=total, timeout_mutants=identities,
                       counts={"planned": total, "ran": total, "killed": total, "timeouts": total})
        status, why = gate.read_mutation_proof(json.dumps(proof).encode(), 0, SCOPE)
        self.assertEqual(status, "PASS")
        for identity in identities:
            self.assertIn(f"\ntimeout: {identity}", why)

    def test_empty_scope_cannot_skip_an_unrun_hot_set(self):
        for hot in (1, mutation.CAP + 7):
            with self.subTest(hot=hot):
                self.assertEqual(read(record(**SKIP, hot=hot), expected=EMPTY), "FAIL")

    def test_signalled_producer_cannot_claim_a_successful_skip(self):
        self.assertEqual(read(record(**SKIP, exit=-15), -15, EMPTY), "FAIL")


class HotSavedReportTest(witness.MutationCallerWitness):
    def assert_saved_timeout_evidence(self, total, *, incomplete=False):
        self.configure()
        identities = [f"factory/example.py:{i}: core/NumberReplacer" for i in range(1, total + 1)]
        counts = {"planned": total, "ran": total, "killed": total, "timeouts": total}
        hot = total
        if incomplete:
            hot += 1
            counts.update(planned=hot, not_started=1)
        proof = record(hot=hot, timeout_mutants=identities, counts=counts)
        if total == 2000:
            self.assertGreater(len(json.dumps(proof).encode()), 64 * 1024)
        noise = "".join(f"child noise {i}\n" for i in range(200))
        result = self.invoke([witness.produced(noise, 0,
            hot=hot, timeout_mutants=identities, **counts,
            status="incomplete" if incomplete else "complete",
            reason="deadline" if incomplete else "no-blocking-survivors",
        )])
        self.assertEqual(result["report_status"], "FAIL" if incomplete else "PASS")
        report = self.review_reports[-1]
        self.assertIn(f"{hot} changed-line mutants", report)
        for identity in identities:
            self.assertIn(f"timeout: {identity}", report)
        self.assertNotIn("child noise 0\n", report)
        self.assertIn("child noise 199\n", report)
        if incomplete:
            self.assertIn("incomplete (deadline)", report)
            self.assertNotIn("mutation proof: PASS", report)
        else:
            self.assertIn(f"complete: ran {total} of {total} mutants", report)

    def test_saved_report_retains_more_than_80_timeout_identities_and_hot_total(self):
        for incomplete in (False, True):
            with self.subTest(incomplete=incomplete):
                self.assert_saved_timeout_evidence(81, incomplete=incomplete)

    def test_saved_report_accepts_timeout_evidence_exceeding_old_record_limit(self):
        self.assert_saved_timeout_evidence(2000)

    def test_saved_incomplete_verdict_precedes_multiline_timeout_evidence(self):
        self.assert_saved_timeout_evidence(81, incomplete=True)
        self.assertIn("mutation proof: FAIL (incomplete (deadline))\n",
                      self.review_reports[-1])

    def test_saved_report_retains_timeout_set_exceeding_compressed_wire_limit(self):
        self.configure()
        total = 2000
        identities = [
            f"factory/{hashlib.sha512(str(i).encode()).hexdigest()}.py:{i}: core/NumberReplacer"
            for i in range(total)
        ]
        proof = record(hot=total, timeout_mutants=identities,
                       counts={"planned": total, "ran": total, "killed": total, "timeouts": total})
        self.assertGreater(len(gzip.compress(json.dumps(proof).encode())), 65536)
        step = witness.produced(
            "".join(f"noise {i}\n" for i in range(200)), 0,
            hot=total, timeout_mutants=identities,
            status="complete", reason="no-blocking-survivors",
            planned=total, ran=total, killed=total, timeouts=total,
        )
        result = self.invoke([step])
        self.assertEqual(result["report_status"], "PASS")
        report = self.review_reports[-1]
        self.assertIn(f"{total} changed-line mutants", report)
        self.assertIn(f"complete: ran {total} of {total} mutants", report)
        for identity in identities:
            self.assertIn(f"\ntimeout: {identity}\n", report)
        self.assertNotIn("noise 0\n", report)
        self.assertIn("noise 199\n", report)

    def test_many_timeouts_keep_survivor_actionable_in_saved_report(self):
        self.configure()
        total = 82
        specs = [SimpleNamespace(**{**vars(SPEC), "operator_name": f"core/Replacer{i}"})
                 for i in range(total)]
        survivor = outcome(TestOutcome.SURVIVED)
        timeout = outcome(TestOutcome.KILLED, "timeout")

        def step(child):
            Path("mutation-equivalents.json").write_text("[]\n")
            output = io.StringIO()
            with mock.patch.dict(os.environ, child.kwargs["env"], clear=True), \
                    fake_runner(None, sampled=(specs, total)), \
                    mock.patch("cosmic_ray.mutating.mutate_and_test",
                               side_effect=[survivor] + [timeout] * (total - 1)), \
                    contextlib.redirect_stdout(output):
                code = mutation.main(child.args[child.args.index("scripts/mutation.py") + 1:])
            return output.getvalue(), code

        result = self.invoke([step])
        self.assertEqual(result["report_status"], "FAIL")
        self.assertEqual(result["verdict"], "REVISE")
        report = self.review_reports[-1]
        self.assertIn("factory/example.py:1: core/Replacer0 `", report)
        self.assertTrue(dispatch._actionable_mutation(report))
        for spec in specs[1:]:
            self.assertIn(f"timeout: {spec.module_path}:1: {spec.operator_name}", report)

    def assert_integrity_failure_retains_timeouts(self, change):
        self.configure()
        total = 81
        identities = [f"factory/example.py:{i}: core/NumberReplacer" for i in range(total)]
        produced = witness.produced(
            "".join(f"noise {i}\n" for i in range(200)), 0,
            hot=total, timeout_mutants=identities,
            status="complete", reason="no-blocking-survivors",
            planned=total, ran=total, killed=total, timeouts=total,
        )
        compute = mutation_scope.compute

        def step(child):
            result = produced(child)
            if change == "tracked":
                (self.root / "factory/example.py").write_text("value = 99\n")
            elif change == "head":
                commit(self.root, {"factory/example.py": "value = 99\n"}, "moved head")
            else:
                def unavailable(*args, **kwargs):
                    raise mutation_scope.ScopeError("scope unavailable after run")
                mutation_scope.compute = unavailable
            return result

        try:
            result = self.invoke([step])
        finally:
            mutation_scope.compute = compute
        self.assertEqual(result["report_status"], "FAIL")
        report = self.review_reports[-1]
        self.assertIn(f"{total} changed-line mutants", report)
        for identity in identities:
            self.assertIn(f"timeout: {identity}", report)
        self.assertNotIn("mutation proof: PASS", report)

    def test_tracked_input_failure_retains_all_timeout_evidence(self):
        self.assert_integrity_failure_retains_timeouts("tracked")

    def test_moved_head_failure_retains_all_timeout_evidence(self):
        self.assert_integrity_failure_retains_timeouts("head")

    def test_post_run_scope_error_retains_all_timeout_evidence(self):
        self.assert_integrity_failure_retains_timeouts("scope-error")

    def assert_terminated_producer_retains_timeouts(self, *, timed_out):
        self.configure()
        total = 81
        identities = [f"factory/example.py:{i}: core/NumberReplacer" for i in range(total)]
        noise = "".join(f"noise {i}\n" for i in range(200))
        produced = witness.produced(
            noise, 0, hot=total, timeout_mutants=identities,
            status="complete", reason="no-blocking-survivors",
            planned=total, ran=total, killed=total, timeouts=total,
        )

        def step(child):
            output, _ = produced(child)
            if timed_out:
                raise subprocess.TimeoutExpired(child.args, 1)
            return output, -15

        result = self.invoke([step, (noise, -9)] if timed_out else [step])
        self.assertEqual(self.summary(result), witness.BLOCKED)
        report = self.review_reports[-1]
        reason = "check_timeout" if timed_out else "check_terminated_by_signal"
        self.assertIn(f"mutation proof: FAIL ({reason} overrides any completion record)\n", report)
        self.assertIn(f"{total} changed-line mutants", report)
        for identity in identities:
            self.assertIn(f"\ntimeout: {identity}\n", report)
        self.assertNotIn("Mutation proof: mutation PASS", report)
        self.assertNotIn("noise 0\n", report)
        self.assertIn("noise 199\n", report)

    def test_saved_report_retains_timeouts_after_producer_timeout_with_complete_record(self):
        self.assert_terminated_producer_retains_timeouts(timed_out=True)

    def test_saved_report_retains_timeouts_after_producer_signal_with_complete_record(self):
        self.assert_terminated_producer_retains_timeouts(timed_out=False)


for _name in dir(witness.MutationCallerWitness):
    if _name.startswith("test_"):
        setattr(HotSavedReportTest, _name, None)


class FramedProofBoundaryTest(unittest.TestCase):
    def read_file(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proof.json"
            path.write_bytes(data)
            return gate.read_mutation_proof(gate._read_proof_file(path), 0, SCOPE)

    def test_unsupported_gzip_format_is_rejected(self):
        self.assertEqual(read(gzip.compress(json.dumps(record()).encode())), "FAIL")

    def test_header_rejects_non_list_timeout_fields_without_raising(self):
        prefix = b"factory-mutation-proof-jsonl-v1\n"
        for value in (None, False, 0, "", {}):
            with self.subTest(value=value):
                header = json.dumps(record(timeout_mutants=value)).encode() + b"\n"
                self.assertEqual(self.read_file(prefix + header)[0], "FAIL")

    def test_streamed_timeout_records_are_bounded_and_fail_closed(self):
        prefix = b"factory-mutation-proof-jsonl-v1\n"
        header = json.dumps(record(counts={"timeouts": 1})).encode() + b"\n"
        identity = b'"factory/example.py:1: core/NumberReplacer"\n'
        valid = prefix + header + identity
        self.assertEqual(self.read_file(valid)[0], "PASS")
        for data in (
            prefix,
            prefix + b"null\n" + identity,
            prefix + header,
            prefix + header + b"null\n",
            prefix + header + b'""\n',
            prefix + header + b"bad json\n",
            valid + identity,
            valid + b"trailing junk",
            valid[:-1],
            prefix + b" " * 65537 + header + identity,
            prefix + header + b'"' + b"x" * 65536 + b'"\n',
            prefix + json.dumps(record(timeout_mutants=["hidden"],
                                       counts={"timeouts": 2})).encode() + b"\n" + identity,
        ):
            with self.subTest(prefix=data[:80]):
                self.assertEqual(self.read_file(data)[0], "FAIL")

    def test_exact_identity_frame_limit_is_accepted(self):
        prefix = b"factory-mutation-proof-jsonl-v1\n"
        header = json.dumps(record(counts={"timeouts": 1})).encode() + b"\n"
        identity = "factory/example.py:1: core/NumberReplacer"
        line = json.dumps(identity).encode()
        line += b" " * (65535 - len(line)) + b"\n"
        status, why = self.read_file(prefix + header + line)
        self.assertEqual(status, "PASS")
        self.assertIn(f"timeout: {identity}", why)

    def test_exact_header_frame_limit_is_accepted(self):
        header = json.dumps(record()).encode()
        header += b" " * (65535 - len(header)) + b"\n"
        status, _ = self.read_file(b"factory-mutation-proof-jsonl-v1\n" + header)
        self.assertEqual(status, "PASS")

    def test_total_stream_size_is_not_limited_by_legacy_gzip_expansion(self):
        total = 260
        identities = [f"factory/example.py:{i}: " + "x" * 65000 for i in range(total)]
        proof = record(hot=total, timeout_mutants=identities,
                       counts={"planned": total, "ran": total, "killed": total, "timeouts": total})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proof.json"
            mutation.write_proof(str(path), proof)
            self.assertGreater(path.stat().st_size, 16777216)
            decoded = gate._read_proof_file(path)
            self.assertEqual(decoded["timeout_mutants"], identities)
            status, why = gate.read_mutation_proof(decoded, 0, SCOPE)
            self.assertEqual(status, "PASS")
            for identity in identities:
                self.assertIn(f"\ntimeout: {identity}", why)
