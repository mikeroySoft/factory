"""Admission and reporting contracts for the front-of-line landing refresh."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_land_front


class RefreshFrontAdmissionTest(unittest.TestCase):
    def configure(self, root: Path) -> None:
        dispatch.configure(config.Config(root=root, repo="acme/widgets"))

    @staticmethod
    def git_result(cmd, tip: str):
        stdout = f"{tip}\n" if cmd[1] == "rev-parse" else ""
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    def test_only_exact_refresh_start_for_equal_pr_and_tip_blocks(self):
        pr = int("10000")
        tip = bytearray(b"tip-b").decode()
        distractors = [
            {"event": "refreshed", "ticket": 7, "pr": pr, "main_head": tip},
            {"event": "refresh-start", "ticket": 7, "pr": pr - 1, "main_head": tip},
            {"event": "refresh-start", "ticket": 7, "pr": pr + 1, "main_head": tip},
            {"event": "refresh-start", "ticket": 7, "pr": pr, "main_head": "tip-a"},
            {"event": "refresh-start", "ticket": 7, "pr": pr, "main_head": "tip-c"},
            {"event": "approved", "ticket": 7, "pr": pr + 4, "main_head": tip},
        ]
        with tempfile.TemporaryDirectory() as directory:
            self.configure(Path(directory))
            for row in distractors:
                lifecycle.append(dispatch.EVENTS, row)
            with (
                mock.patch.object(
                    dispatch, "run", side_effect=lambda cmd, **_: self.git_result(cmd, tip)
                ),
                mock.patch.object(dispatch, "refresh_pr_branch", return_value=True) as refresh,
            ):
                self.assertTrue(dispatch._refresh_front_pr(7, pr, True))

            refresh.assert_called_once_with(7, pr, True, main_head=tip)
            starts = [
                row for row in lifecycle.read_events(dispatch.EVENTS)
                if row.get("event") == "refresh-start"
            ]
            self.assertEqual(starts[-1]["ticket"], 7)
            self.assertEqual(starts[-1]["pr"], pr)
            self.assertEqual(starts[-1]["main_head"], tip)
            self.assertEqual(len(starts), 5)

    def test_equal_noninterned_pr_and_tip_block_a_second_refresh(self):
        recorded_pr = int("10000")
        requested_pr = int("10000")
        recorded_tip = bytearray(b"immutable-main-tip").decode()
        fetched_tip = bytearray(b"immutable-main-tip").decode()
        self.assertIsNot(recorded_pr, requested_pr)
        self.assertIsNot(recorded_tip, fetched_tip)

        with tempfile.TemporaryDirectory() as directory:
            self.configure(Path(directory))
            lifecycle.append(dispatch.EVENTS, {
                "event": "refresh-start", "ticket": 7,
                "pr": recorded_pr, "main_head": recorded_tip,
            })
            with (
                mock.patch.object(
                    dispatch, "run", side_effect=lambda cmd, **_: self.git_result(cmd, fetched_tip)
                ),
                mock.patch.object(dispatch, "refresh_pr_branch") as refresh,
            ):
                self.assertFalse(dispatch._refresh_front_pr(7, requested_pr, False))

            refresh.assert_not_called()
            self.assertEqual(
                len([
                    row for row in lifecycle.read_events(dispatch.EVENTS)
                    if row.get("event") == "refresh-start"
                ]),
                1,
            )


class RefreshCountReportTest(unittest.TestCase):
    def test_counts_duplicates_and_keeps_pr_and_tip_keys_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            dispatch.configure(config.Config(root=Path(directory), repo="acme/widgets"))
            rows = [
                {"event": "refresh-start", "ticket": 1, "pr": 1001, "main_head": "tip-a"},
                {"event": "refresh-start", "ticket": 1, "pr": 1001, "main_head": "tip-a"},
                {"event": "refresh-start", "ticket": 1, "pr": 1001, "main_head": "tip-b"},
                {"event": "refresh-start", "ticket": 2, "pr": 1002, "main_head": "tip-a"},
                {"event": "approved", "ticket": 1, "pr": 1001, "main_head": "tip-a"},
            ]
            for row in rows:
                lifecycle.append(dispatch.EVENTS, row)

            def fill_report(_dry_run, report):
                report["front_pr"] = 1001
                report["deferred_prs"] = [1002]

            with mock.patch.object(dispatch, "_merge_front", side_effect=fill_report):
                dispatch.merge_pass_locked(False)

            report = next(
                row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
                if row.get("event") == "land-pass"
            )
            self.assertEqual(report["front_pr"], 1001)
            self.assertEqual(report["deferred_prs"], [1002])
            self.assertEqual(report["refresh_counts"], [
                {"pr": 1001, "main_head": "tip-a", "count": 2},
                {"pr": 1001, "main_head": "tip-b", "count": 1},
                {"pr": 1002, "main_head": "tip-a", "count": 1},
            ])


class CandidateAdmissionTest(unittest.TestCase):
    def test_interrupted_admission_matches_dynamically_equal_large_pr(self):
        recorded_pr = int("10000")
        listed_pr = int("10000")
        self.assertIsNot(recorded_pr, listed_pr)
        with tempfile.TemporaryDirectory() as directory:
            dispatch.configure(config.Config(root=Path(directory), repo="acme/widgets"))
            lifecycle.append(dispatch.EVENTS, {
                "event": "refresh-start", "ticket": 1,
                "pr": recorded_pr, "main_head": "tip-a",
            })
            lifecycle.append(dispatch.EVENTS, {
                "event": "conflict-requeue", "ticket": 1, "pr": recorded_pr,
            })
            listing = [{
                "number": listed_pr, "headRefName": "agent/1", "headRefOid": "head-1",
                "baseRefName": "main", "isDraft": False, "labels": [],
                "reviewDecision": "",
            }]
            class CopyingReport(dict):
                def __setitem__(self, key, value):
                    if key == "front_pr" and value is not None:
                        value = int(str(value))
                    super().__setitem__(key, value)

            report = CopyingReport(front_pr=None, deferred_prs=[])
            with (
                mock.patch.object(dispatch, "gh_json", return_value=listing),
                mock.patch.object(dispatch, "pr_checks") as checks,
                mock.patch.object(dispatch, "initiative_kind", return_value=None),
                mock.patch.object(dispatch, "issue_is_open", return_value=True),
                mock.patch("factory.learn.promote_pass"),
            ):
                dispatch._merge_front(False, report)

            self.assertEqual((report["front_pr"], report["deferred_prs"]), (listed_pr, []))
            self.assertIsNot(report["front_pr"], listed_pr)
            checks.assert_not_called()
            eligibility = [
                row for row in lifecycle.read_events(dispatch.EVENTS)
                if row.get("event") == "lifecycle"
                and row.get("stage") == "merge-eligibility"
                and row.get("kind") == "exit"
            ]
            self.assertEqual(
                [(row["ticket"], row["outcome"], row["reason"]) for row in eligibility],
                [(1, "not_eligible", "refresh_pending")],
            )

    def test_pending_admission_does_not_admit_an_unapproved_replacement_pr(self):
        for pending_pr in (999, 1001):
            with self.subTest(pending_pr=pending_pr), tempfile.TemporaryDirectory() as directory:
                dispatch.configure(config.Config(root=Path(directory), repo="acme/widgets"))
                lifecycle.append(dispatch.EVENTS, {
                    "event": "refresh-start", "ticket": 1, "pr": pending_pr, "main_head": "tip",
                })
                listing = [{
                    "number": 1000, "headRefName": "agent/1", "headRefOid": "head",
                    "baseRefName": "main", "isDraft": False, "labels": [], "reviewDecision": "",
                }]
                report = {"front_pr": None, "deferred_prs": []}
                with (
                    mock.patch.object(dispatch, "gh_json", return_value=listing),
                    mock.patch.object(dispatch, "initiative_kind", return_value=None),
                    mock.patch.object(dispatch, "pr_checks") as checks,
                    mock.patch.object(dispatch, "run") as run,
                    mock.patch("factory.learn.promote_pass"),
                ):
                    dispatch._merge_front(False, report)
                self.assertIsNone(report["front_pr"])
                checks.assert_not_called()
                run.assert_not_called()

    def test_deferred_ci_reason_preserves_approval(self):
        cases = [
            ([{"name": "ci", "bucket": bytearray(b"pass").decode()}], "front_of_line"),
            ([], "no_passing_ci"),
            ([{"name": "ci", "bucket": "pending"}], "ci_pending"),
            ([{"name": "ci", "bucket": "fail"}], "no_passing_ci"),
            ([{"name": "ci", "bucket": "skipping"}], "no_passing_ci"),
        ]
        for deferred_checks, expected_reason in cases:
            with self.subTest(reason=expected_reason), tempfile.TemporaryDirectory() as directory:
                dispatch.configure(config.Config(root=Path(directory), repo="acme/widgets"))
                front_pr = int("1000")
                deferred_pr = int("1001")
                listings = [
                    {
                        "number": front_pr, "headRefName": "agent/1", "headRefOid": "head-1",
                        "baseRefName": "main", "isDraft": False,
                        "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "",
                    },
                    {
                        "number": deferred_pr, "headRefName": "agent/2", "headRefOid": "head-2",
                        "baseRefName": "main", "isDraft": False,
                        "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "",
                    },
                ]

                def checks(pr, _head, front_pr=front_pr, deferred_checks=deferred_checks):
                    if pr == front_pr:
                        return [{"name": "ci", "bucket": "pending"}]
                    return deferred_checks

                with (
                    mock.patch.object(dispatch, "gh_json", return_value=listings),
                    mock.patch.object(dispatch, "pr_checks", side_effect=checks),
                    mock.patch.object(dispatch, "initiative_kind", return_value=None),
                    mock.patch.object(dispatch, "run") as run,
                    mock.patch("factory.learn.promote_pass"),
                ):
                    dispatch.merge_pass_locked(False)

                report = next(
                    row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
                    if row.get("event") == "land-pass"
                )
                self.assertEqual(
                    (report["front_pr"], report["deferred_prs"]),
                    (front_pr, [deferred_pr]),
                )
                eligibility = [
                    row for row in lifecycle.read_events(dispatch.EVENTS)
                    if row.get("event") == "lifecycle"
                    and row.get("stage") == "merge-eligibility"
                    and row.get("kind") == "exit"
                ]
                self.assertEqual(
                    [(row["ticket"], row["outcome"], row["reason"]) for row in eligibility],
                    [
                        (1, "not_eligible", "ci_pending"),
                        (2, "not_eligible", expected_reason),
                    ],
                )
                self.assertEqual(
                    listings[1]["labels"], [{"name": config.LABEL_APPROVED}]
                )
                run.assert_not_called()

class SecondComparisonAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_land_front.LandFrontTest("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def exercise_refresh_result(
        self, refresh_result: bool, expected_outcome: str, *, final_comparison: bool = True,
    ) -> None:
        comparisons = 0
        moved_tip = None

        def move_between_comparisons(args):
            nonlocal comparisons, moved_tip
            if args[0] == "api" and "/compare/" in args[1]:
                comparisons += 1
                if comparisons == 1 and final_comparison:
                    return {"behind_by": 0}
                if comparisons == (2 if final_comparison else 1):
                    moved_tip = self.fixture.move_main()
                    return {"behind_by": 1}
            return self.fixture.query(args)

        with (
            mock.patch.object(dispatch, "gh_json", side_effect=move_between_comparisons),
            mock.patch.object(
                dispatch, "refresh_pr_branch", return_value=refresh_result
            ) as refresh,
        ):
            dispatch.merge_pass_locked(False)

        self.assertEqual(comparisons, 2 if final_comparison else 1)
        refresh.assert_called_once_with(1, 101, False, main_head=moved_tip)
        starts = self.fixture.rows("refresh-start")
        self.assertEqual(len(starts), 1)
        self.assertEqual((starts[0]["pr"], starts[0]["main_head"]), (101, moved_tip))
        [eligibility] = [
            row for row in lifecycle.read_events(dispatch.EVENTS)
            if row.get("event") == "lifecycle"
            and row.get("stage") == "merge-eligibility"
            and row.get("kind") == "exit"
        ]
        self.assertEqual((eligibility["outcome"], eligibility["reason"]),
                         (expected_outcome, None))
        self.assertEqual(self.fixture.closed, set())

    def test_main_move_at_final_comparison_records_successful_refresh(self):
        self.exercise_refresh_result(True, "refreshed")

    def test_main_move_at_final_comparison_records_unsuccessful_refresh(self):
        self.exercise_refresh_result(False, "completed")

    def test_initial_stale_comparison_records_successful_refresh(self):
        self.exercise_refresh_result(True, "refreshed", final_comparison=False)

    def test_initial_stale_comparison_records_unsuccessful_refresh(self):
        self.exercise_refresh_result(False, "completed", final_comparison=False)

    def test_initiative_exclusion_does_not_hide_the_next_eligible_pr(self):
        self.fixture.pending.add(2)
        with mock.patch.object(dispatch, "initiative_kind", side_effect=lambda n: n == 1):
            self.fixture.land()
        self.assertEqual(self.fixture.rows("land-pass")[-1]["front_pr"], 102)
        self.assertEqual(self.fixture.rows("land-pass")[-1]["deferred_prs"], [103])
        self.fixture.assert_untouched(1, 2, 3)
        self.fixture.gate.assert_not_called()
