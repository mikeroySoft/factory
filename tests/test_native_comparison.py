"""The native comparison's run order and pass rule: the two places a slip corrupts the result."""

import importlib.util
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "experiments" / "native-comparison"


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"native_comparison_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run, report = load("run"), load("report")


def trial(ticket: int, arm: str, approved: bool = True, seconds: float = 1000, tokens: int | None = 1000) -> dict:
    return {"ticket": ticket, "arm": arm, "approved": approved, "seconds": seconds,
            "tokens": tokens, "reported_tokens": tokens or 0}


def trials(native: dict, omp: dict | None = None, tickets: tuple[int, ...] = (7, 8)) -> list[dict]:
    return [trial(ticket, arm, **values) for ticket in tickets
            for arm, values in (("omp", omp or {}), ("native", native))]


class OrderTest(unittest.TestCase):
    def test_each_ticket_runs_both_arms_and_the_first_arm_alternates(self) -> None:
        self.assertEqual(run.order([11, 22, 33]), [
            (11, "omp"), (11, "native"), (22, "native"), (22, "omp"), (33, "omp"), (33, "native"),
        ])

    def test_finished_trials_are_skipped_and_the_rest_keep_their_positions(self) -> None:
        done = [{"ticket": 11, "arm": "omp"}, {"ticket": 22, "arm": "native"}]
        self.assertEqual(run.pending([11, 22, 33], done), [
            (2, 11, "native"), (4, 22, "omp"), (5, 33, "omp"), (6, 33, "native"),
        ])
        every = [{"ticket": ticket, "arm": arm} for ticket, arm in run.order([11, 22, 33])]
        self.assertEqual(run.pending([11, 22, 33], every), [])


class PassRuleTest(unittest.TestCase):
    def status(self, rows: list[dict], tickets: tuple[int, ...] = (7, 8)) -> str:
        return report.verdict(list(tickets), rows)[0]

    def test_efficiency_needs_fifteen_percent_on_seconds_or_on_tokens(self) -> None:
        for native, expected in (
            ({"seconds": 850}, "PASS"),
            ({"seconds": 850.001}, "FAIL"),
            ({"tokens": 850}, "PASS"),
            ({"tokens": 851}, "FAIL"),
            ({"seconds": 2000, "tokens": 850}, "PASS"),
            ({}, "FAIL"),
        ):
            with self.subTest(native=native):
                self.assertEqual(self.status(trials(native)), expected)

    def test_efficiency_is_judged_on_sums_not_per_ticket(self) -> None:
        rows = [trial(7, "omp"), trial(7, "native", seconds=1100),
                trial(8, "omp"), trial(8, "native", seconds=600)]
        self.assertEqual(self.status(rows), "PASS")

    def test_parity_counts_approved_tickets_per_arm(self) -> None:
        fast = {"seconds": 500}
        fewer = [trial(7, "omp"), trial(7, "native", approved=False, **fast),
                 trial(8, "omp"), trial(8, "native", **fast)]
        self.assertEqual(self.status(fewer), "FAIL")
        swapped = [trial(7, "omp", approved=False), trial(7, "native", **fast),
                   trial(8, "omp"), trial(8, "native", approved=False, **fast)]
        self.assertEqual(self.status(swapped), "PASS")

    def test_incomplete_data_is_never_a_pass_or_a_fail(self) -> None:
        winning, losing = trials({"seconds": 500}), trials({"approved": False})
        for rows in (winning[:-1], losing[:-1], [], winning + winning[:1], winning + [trial(9, "omp")]):
            with self.subTest(rows=len(rows)):
                self.assertEqual(self.status(rows), "INCOMPLETE")

    def test_unreported_tokens_decide_only_when_seconds_do_not(self) -> None:
        self.assertEqual(self.status(trials({"tokens": None})), "INCOMPLETE")
        self.assertEqual(self.status(trials({"tokens": None, "seconds": 850})), "PASS")
        self.assertEqual(self.status(trials({"tokens": None, "approved": False})), "FAIL")


if __name__ == "__main__":
    unittest.main()
