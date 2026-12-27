"""CPU worker limits through the real runner, with only external work stubbed."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

from factory import gate
from scripts import mutation
from tests import test_mutation_proof
from tests.test_mutation_proof import SPEC, TestOutcome, baseline_popen, outcome

CAP_ENV = "FACTORY_MUTATION_MAX_WORKERS"
# Keep the existing timeout-kill matrix at the normal allowance; squeeze only the regression.
WORKER_GATE_TIMEOUT = 301
SCOPE = test_mutation_proof.SCOPE


class MutationWorkersTest(unittest.TestCase):
    def run_workers(self, cap=None, *, cpus=32, count=36, mixed=False, blocking=True, shards=1):
        # Import afresh under the CPU probe, without reloading the shared module used by
        # other tests. Pool sizing, queue draining and classifications remain real.
        spec = importlib.util.spec_from_file_location("mutation_workers_subject", mutation.__file__)
        runner = importlib.util.module_from_spec(spec)
        with mock.patch.object(os, "cpu_count", return_value=cpus):
            spec.loader.exec_module(runner)
        mutants = [SimpleNamespace(**{**vars(SPEC), "occurrence": i,
                                     "start_pos": (i + 1, 0), "end_pos": (i + 1, 9)})
                   for i in range(count)]
        now = [0.0]
        seen = {}

        def process(cmd, **kwargs):
            if cmd[0] == "env":
                now[0] = 0.5  # baseline consumes half the one-second test window
            return subprocess.CompletedProcess(cmd, 0, "baseline passed\n", "")

        def mutate_and_test(local, command, timeout):
            self.assertGreaterEqual(timeout, 0.5)  # measured baseline
            self.assertEqual(timeout, 0.5 if WORKER_GATE_TIMEOUT == 61 else 60.0)
            i = local[0].occurrence
            kind = i % 3 if mixed else 0
            seen[i] = ("killed", "survived", "timeout")[kind]
            return outcome(TestOutcome.SURVIVED if kind == 1 else TestOutcome.KILLED,
                           "timeout" if kind == 2 else "")

        modules = {
            "attrs": SimpleNamespace(evolve=lambda value, **changes:
                                     SimpleNamespace(**{**vars(value), **changes})),
            "cosmic_ray": SimpleNamespace(),
            "cosmic_ray.mutating": SimpleNamespace(mutate_and_test=mutate_and_test),
            "cosmic_ray.work_item": SimpleNamespace(TestOutcome=TestOutcome),
        }
        env = {key: value for key, value in os.environ.items()
               if key not in (CAP_ENV, runner.SHARDS_ENV, runner.PROOF_ENV, runner.PROOF_BASE_ENV)}
        if shards is not None:
            env[runner.SHARDS_ENV] = str(shards)
        if cap is not None:
            env[CAP_ENV] = cap
        record = {}
        output = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.dict(sys.modules, modules), \
                mock.patch.object(runner, "changed_lines", return_value={
                    "factory/example.py": set(range(1, count + 1)),
                }), \
                mock.patch.object(runner, "sample", return_value=(mutants, count)), \
                mock.patch.object(runner, "gate_timeout", return_value=61), \
                mock.patch.object(runner.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(runner.subprocess, "run", side_effect=process), \
                baseline_popen(process), \
                mock.patch.object(runner.shutil, "copytree"), \
                mock.patch.object(runner, "ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool, \
                mock.patch.object(runner, "gate_timeout", return_value=WORKER_GATE_TIMEOUT), \
                contextlib.redirect_stdout(output):
            code = runner._main(["--blocking"] if blocking else [], record, runner.BASE)
        return pool.call_args.args[0], code, output.getvalue(), record, seen

    def test_fleet_defaults_run_multiple_workers_without_reducing_the_sample(self):
        for cpus, expected in ((32, 8), (20, 5)):
            with self.subTest(cpus=cpus):
                workers, code, report, record, seen = self.run_workers(
                    cpus=cpus, count=200, blocking=False, shards=None,
                )
                self.assertEqual((workers, code), (expected, 0))
                self.assertEqual(record["killed"], 200)
                self.assertEqual(set(seen), set(range(200)))
                self.assertIn(f"workers: {expected} (source: os.cpu_count() or 1 = {cpus}", report)
                self.assertIn("test shards: 4", report)

    def test_runtime_caps_and_fallbacks(self):
        for cap, expected in (("8", 8), ("64", 32), ("invalid", 32), ("", 32),
                              ("0", 1), ("-5", 1), ("1.5", 32)):
            with self.subTest(cap=cap):
                workers, code, report, record, _ = self.run_workers(cap)
                self.assertEqual(workers, expected)
                self.assertEqual(code, 0)
                self.assertEqual(record["killed"], 36)
                self.assertIn(f"workers: {expected} (source:", report)
                self.assertIn(f"{CAP_ENV}={cap!r}", report)
                if cap in ("invalid", "", "1.5"):
                    self.assertIn("invalid/empty, using cpu_count", report)

    def test_mutant_count_bounds_workers_and_empty_sample_keeps_one(self):
        for count, expected in ((3, 3), (0, 1)):
            with self.subTest(count=count):
                workers, code, report, record, _ = self.run_workers(count=count)
                self.assertEqual(workers, expected)
                self.assertEqual(code, 0)
                self.assertEqual(record["planned"], count)
                self.assertIn(f"workers: {expected} (source:", report)
                self.assertIn(f"mutants: {count})", report)

    def test_unknown_cpu_count_keeps_at_least_one_worker(self):
        workers, code, report, _, _ = self.run_workers(cpus=None)
        self.assertEqual((workers, code), (1, 0))
        self.assertIn("os.cpu_count() or 1 = 1", report)

    def test_verdict_and_classifications_equivalent_at_1_4_32_workers(self):
        expected_sets = {kind: set(range(offset, 36, 3))
                         for offset, kind in enumerate(("killed", "survived", "timeout"))}
        for blocking in (False, True):
            reference = None
            for workers in (1, 4, 32):
                with self.subTest(workers=workers, blocking=blocking):
                    actual, code, report, record, seen = self.run_workers(
                        str(workers), mixed=True, blocking=blocking,
                    )
                    self.assertEqual(actual, workers)
                    self.assertEqual(code, int(blocking))
                    self.assertEqual(record["status"], "complete")
                    self.assertEqual((record["killed"], record["survived"], record["cut_short"],
                                      record["not_started"]), (24, 12, 0, 0))
                    self.assertEqual({kind: {i for i, result in seen.items() if result == kind}
                                      for kind in expected_sets}, expected_sets)
                    survivor_lines = [line for line in report.splitlines()
                                      if line.startswith("factory/example.py:")]
                    self.assertEqual([int(line.split(":")[1]) for line in survivor_lines],
                                     [i + 1 for i in sorted(expected_sets["survived"])])
                    self.assertEqual(record["timeouts"], 12)
                    self.assertIn(
                        "12 timeouts (included in killed); 24 killed, 12 survived; 12 survived",
                        report,
                    )
                    self.assertNotIn("incomplete:", report)
                    result = (code, record, survivor_lines, seen)
                    if reference is None:
                        reference = result
                    else:
                        self.assertEqual(result, reference)


class DeadlineClampedWorkersTest(unittest.TestCase):
    run_workers = MutationWorkersTest.run_workers

    def test_baseline_clamped_timeouts_are_incomplete_at_1_4_32_workers(self):
        for blocking in (False, True):
            reference = None
            for workers in (1, 4, 32):
                with self.subTest(workers=workers, blocking=blocking), \
                        mock.patch.dict(self.run_workers.__func__.__globals__,
                                        WORKER_GATE_TIMEOUT=61):
                    actual, code, report, record, seen = self.run_workers(
                        str(workers), mixed=True, blocking=blocking,
                    )
                    self.assertEqual(actual, workers)
                    self.assertEqual(record["status"], "incomplete")
                    self.assertEqual(
                        tuple(record[key] for key in
                              ("killed", "survived", "cut_short", "not_started", "timeouts")),
                        (12, 12, 12, 0, 0),
                    )
                    self.assertEqual(record["timeout_mutants"], [])
                    self.assertIn("12 cut short", report)
                    self.assertIn("0 timeouts (included in killed)", report)
                    if blocking:
                        proof = mutation.proof_record(exit_code=code, **record)
                        verdict, why = gate.read_mutation_proof(proof, code, SCOPE)
                        self.assertEqual((verdict, why), ("FAIL", "incomplete (deadline)"))
                    result = (code, record, seen)
                    if reference is None:
                        reference = result
                    else:
                        self.assertEqual(result, reference)

    def test_normal_allowance_timeouts_keep_disclosed_kills_and_pass_gate(self):
        for workers in (1, 4, 32):
            with self.subTest(workers=workers), \
                    mock.patch.dict(self.run_workers.__func__.__globals__,
                                    outcome=mock.Mock(
                                        return_value=outcome(TestOutcome.KILLED, "timeout"))):
                _, code, report, record, _ = self.run_workers(str(workers))
                self.assertEqual(code, 0)
                self.assertEqual(record["status"], "complete")
                self.assertEqual(
                    tuple(record[key] for key in ("killed", "timeouts", "cut_short", "not_started")),
                    (36, 36, 0, 0),
                )
                self.assertIn("36 timeouts (included in killed)", report)
                proof = mutation.proof_record(
                    exit_code=code, **{**record, "scope": SCOPE.receipt()},
                )
                self.assertEqual(
                    gate.read_mutation_proof(proof, code, SCOPE)[0], "PASS",
                )


if __name__ == "__main__":
    unittest.main()
