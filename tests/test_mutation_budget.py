from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import mutation
from tests import test_mutation_deadline, test_mutation_duration
from tests.test_mutation_deadline import TestOutcome, WorkerOutcome


class MutationBudgetTest(unittest.TestCase):
    def test_2155_second_baseline_never_gets_2144_second_allowance(self) -> None:
        runner = test_mutation_duration.RunnerDurationTest()
        self.addCleanup(runner.doCleanups)
        runner.build()
        code, output, _, seen, record = runner.run_runner(
            ["--blocking", "--duration", str(60 + 2155 + 4 * 2144)],
            baseline_cost=2155, mutant_cost=2155,
        )

        self.assertEqual(seen["mutant"], [2155.0], output)
        self.assertEqual(code, 0)
        self.assertIn("baseline: 2155s, per-mutant timeout 2155s, 8576s left", output)
        self.assertEqual((record["status"], record["counts"]["ran"]), ("complete", 1))

    def test_baseline_sized_admission_boundaries_and_completion_record(self) -> None:
        for remaining, expected_code, expected_mutants in ((79, 1, []), (80, 0, [80.0])):
            with self.subTest(remaining=remaining):
                runner = test_mutation_duration.RunnerDurationTest()
                self.addCleanup(runner.doCleanups)
                runner.build()
                code, output, _, seen, record = runner.run_runner(
                    ["--blocking", "--duration", str(60 + 80 + remaining)],
                    baseline_cost=80, mutant_cost=80,
                )

                self.assertEqual(code, expected_code, output)
                self.assertEqual(seen["mutant"], expected_mutants)
                self.assertEqual(record["status"], "incomplete" if expected_code else "complete")
                self.assertEqual(record["counts"]["not_started"], expected_code)
                self.assertEqual(record["counts"]["cut_short"], 0)
                if expected_code:
                    self.assertIn("cannot afford one baseline-sized mutant allowance", output)
                    self.assertEqual(record["reason"], "baseline-budget")

    def test_later_mutant_is_not_started_with_sub_baseline_budget(self) -> None:
        runner = test_mutation_duration.RunnerDurationTest()
        self.addCleanup(runner.doCleanups)
        runner.build()
        code, output, _, seen, record = runner.run_runner(
            ["--blocking", "--duration", "240"], baseline_cost=80, mutant_cost=80,
            sampled=([test_mutation_duration.SPEC, test_mutation_duration.SPEC2], 2),
        )

        self.assertEqual(code, 1, output)
        self.assertEqual(seen["mutant"], [80.0])
        self.assertEqual((record["status"], record["reason"]), ("incomplete", "baseline-budget"))
        self.assertEqual((record["counts"]["ran"], record["counts"]["not_started"]), (1, 1))
        self.assertEqual(record["counts"]["cut_short"], 0)

    def test_baseline_budget_refusal_is_explained_and_nonzero_in_both_modes(self) -> None:
        for blocking in (False, True):
            for remaining, verification_cost, mutant_cost, expected_runs in (
                (79, 0, 0, 0),  # already unaffordable when the baseline finishes
                (82, 5, 0, 0),  # post-baseline input verification consumes the margin
                (82, 82, 0, 0),  # verification reaches the absolute deadline
                (82, 85, 0, 0),  # verification exceeds the absolute deadline
                (100, 0, 80, 1),  # a completed mutant consumes the margin
            ):
                with self.subTest(blocking=blocking, remaining=remaining):
                    runner = test_mutation_duration.RunnerDurationTest()
                    self.addCleanup(runner.doCleanups)
                    runner.build()
                    exclude = mutation.exclude_non_head
                    exclusions = 0

                    def verify_inputs(*args, exclude=exclude, cost=verification_cost):
                        nonlocal exclusions
                        removed = exclude(*args)
                        exclusions += 1
                        if exclusions == 2:  # prepared copy, then post-baseline verification
                            mutation.time.monotonic.advance(cost)
                        return removed

                    argv = ["--duration", str(60 + 80 + remaining)]
                    if blocking:
                        argv.append("--blocking")
                    with mock.patch.object(mutation, "exclude_non_head", side_effect=verify_inputs):
                        code, output, _, seen, record = runner.run_runner(
                            argv, baseline_cost=80, mutant_cost=mutant_cost,
                            sampled=([test_mutation_duration.SPEC, test_mutation_duration.SPEC2], 2),
                        )

                    self.assertEqual(code, 1, output)
                    self.assertEqual(record["exit"], 1)
                    self.assertEqual(record["mode"], "blocking" if blocking else "report-only")
                    self.assertEqual((record["status"], record["reason"]),
                                     ("incomplete", "baseline-budget"))
                    self.assertEqual(seen["mutant"], [80.0] * expected_runs)
                    self.assertEqual((record["counts"]["ran"], record["counts"]["not_started"]),
                                     (expected_runs, 2 - expected_runs))
                    self.assertEqual(record["counts"]["cut_short"], 0)
                    warning = "incomplete: remaining budget cannot afford one baseline-sized mutant allowance"
                    self.assertEqual(output.count(warning), 1, output)
                    self.assertLess(output.index(warning), output.index("ran "))

    def test_zero_candidates_need_no_baseline_sized_mutant_budget(self) -> None:
        runner = test_mutation_duration.RunnerDurationTest()
        self.addCleanup(runner.doCleanups)
        runner.build()
        code, output, _, seen, record = runner.run_runner(
            ["--blocking", "--duration", "180"], baseline_cost=80, sampled=([], 0),
        )

        self.assertEqual(code, 0, output)
        self.assertEqual(seen["mutant"], [])
        self.assertEqual((record["status"], record["reason"]), ("complete", "no-mutation-candidates"))

    def test_deadline_shortened_timeout_stays_cut_not_killed(self) -> None:
        result = SimpleNamespace(
            worker_outcome=WorkerOutcome.NORMAL, test_outcome=TestOutcome.KILLED,
            diff="", output="timeout",
        )
        status, output, mutate, _ = test_mutation_deadline.MutationDeadlineTest().run_mutation(
            result, clock=[0, 0, 0, 0.1, 0.2, 0.875, 2, 2],
        )
        self.assertEqual(status, 0)
        self.assertAlmostEqual(mutate.call_args.args[2], 0.125)
        self.assertIn("ran 0 of 1 mutants", output)
        self.assertIn("0 timeouts", output)
        self.assertIn("incomplete: 0 mutants not started and 1 cut short", output)

    def test_timeout_returned_after_deadline_is_cut_not_killed(self) -> None:
        result = SimpleNamespace(
            worker_outcome=WorkerOutcome.NORMAL, test_outcome=TestOutcome.KILLED,
            diff="", output="timeout",
        )
        status, output, mutate, _ = test_mutation_deadline.MutationDeadlineTest().run_mutation(
            result, clock=[0, 0, 0, 0.1, 0.2, 0.3, 2, 2],
        )
        self.assertEqual(status, 0)
        self.assertAlmostEqual(mutate.call_args.args[2], 0.2)
        self.assertIn("ran 0 of 1 mutants", output)
        self.assertIn("0 timeouts", output)
        self.assertIn("incomplete: 0 mutants not started and 1 cut short", output)

    def test_sub_baseline_budget_leaves_equivalents_incomplete_without_starting(self) -> None:
        now = [0.0]
        timeouts = []
        completed = []
        specs = [SimpleNamespace(
            module_path=Path("factory/example.py"), operator_name="NumberReplacer",
            start_pos=(n, 0), end_pos=(n, 9), occurrence=n,
        ) for n in range(1, 5)]

        def run(command, **kwargs):
            if command[0] != "git":
                now[0] += 80  # deadline 120, remaining 40: cannot afford one baseline
            return subprocess.CompletedProcess(command, 0, "", "")

        def mutate_and_test(local, command, timeout):
            timeouts.append(timeout)
            number = local[0].occurrence
            duration = 100 if number == 1 else 80 if number == 3 else 1
            now[0] += min(duration, timeout)
            completed.append(number)
            return SimpleNamespace(
                worker_outcome=WorkerOutcome.NORMAL,
                test_outcome=(
                    TestOutcome.SURVIVED if number == 3 and duration <= timeout else TestOutcome.KILLED
                ),
                output="timeout" if duration > timeout else "",
                diff=f"-{'abcd'[number - 1]} = 1\n+{'abcd'[number - 1]} = 2\n",
            )

        modules = {
            "attrs": types.SimpleNamespace(evolve=lambda value, **changes: SimpleNamespace(
                **{**vars(value), **changes},
            )),
            "cosmic_ray": types.ModuleType("cosmic_ray"),
            "cosmic_ray.mutating": types.SimpleNamespace(mutate_and_test=mutate_and_test),
            "cosmic_ray.work_item": types.SimpleNamespace(TestOutcome=TestOutcome),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "factory").mkdir()
            (root / "factory/example.py").write_text("a = 1\nb = 1\nc = 1\nd = 1\n")
            (root / "reviewed.json").write_text(json.dumps([{
                "file": "factory/example.py", "line": 3, "operator": "NumberReplacer",
                "original": "c = 1", "mutated": "c = 2",
                "argument": "The value is unused.", "reviewer": "Fixture reviewer",
            }]))
            output = io.StringIO()
            with contextlib.chdir(root), mock.patch.dict(sys.modules, modules), \
                    mock.patch.object(mutation.time, "monotonic", side_effect=lambda: now[0]), \
                    mock.patch.object(mutation, "WORKERS", 1), \
                    mock.patch.object(mutation, "gate_timeout", return_value=180), \
                    mock.patch.object(mutation, "changed_lines", return_value={"factory/example.py": {1, 2, 3, 4}}), \
                    mock.patch.object(mutation, "sample", return_value=(specs, 4)), \
                    mock.patch.object(mutation.subprocess, "run", side_effect=run), \
                    contextlib.redirect_stdout(output):
                status = mutation.main(["--blocking", "--equivalents", "reviewed.json"])

        self.assertEqual(timeouts, [])
        self.assertEqual(completed, [])
        self.assertEqual(now[0], 80)
        text = output.getvalue()
        self.assertEqual(status, 1, text)  # an unfinished equivalent is not disproven
        self.assertIn("baseline: 80s, per-mutant timeout 80s, 40s left", text)
        self.assertIn("cannot afford one baseline-sized mutant allowance", text)
        self.assertIn("ran 0 of 4 mutants", text)
        self.assertIn("0 timeouts (included in killed); none; 0 survived", text)
        self.assertIn("0 timeouts", text)
        self.assertIn("0 survived", text)
        self.assertIn("incomplete: 4 mutants not started and 0 cut short", text)
        self.assertNotIn("stale equivalent:", text)

    def test_timeout_with_baseline_sized_budget_still_counts_as_killed(self) -> None:
        result = SimpleNamespace(
            worker_outcome=WorkerOutcome.NORMAL, test_outcome=TestOutcome.KILLED,
            diff="", output="timeout",
        )
        status, output, mutate, _ = test_mutation_deadline.MutationDeadlineTest().run_mutation(
            result, clock=[0, 0, 0, 0.1, 0.2, 0.3, 0.5, 0.5, 0.5],
        )
        self.assertEqual(status, 0, output)
        self.assertAlmostEqual(mutate.call_args.args[2], 0.2)  # baseline 0.1s fits
        self.assertIn("1 timeouts (included in killed); 1 killed; 0 survived", output)
        self.assertNotIn("incomplete:", output)

    def test_completed_survivor_output_remains_actionable_for_dispatch(self) -> None:
        from factory import dispatch

        survivor = SimpleNamespace(
            worker_outcome=WorkerOutcome.NORMAL, test_outcome=TestOutcome.SURVIVED,
            diff="-value = 1\n+value = 2\n", output="",
        )
        status, output, _, _ = test_mutation_deadline.MutationDeadlineTest().run_mutation(survivor)

        self.assertEqual(status, 1)
        self.assertTrue(dispatch._actionable_mutation(output), output)


if __name__ == "__main__":
    unittest.main()
