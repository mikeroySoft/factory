from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, stats

NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)


def stamp(seconds: int) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def evidence() -> list[dict]:
    return [
        {"at": stamp(-30), "event": "merged", "ticket": 1, "pr": 11,
         "work_type": "speed", "work_type_source": "pr", "work_type_labels": ["speed"]},
        # A repeated receipt is one merge, and its explicit class survives.
        {"at": stamp(-29), "event": "merged", "pr": 11},
        {"at": stamp(-28), "event": "merged", "ticket": 2, "pr": 12,
         "work_type": "unclassified", "work_type_source": "ticket:2", "work_type_labels": []},
        {"at": stamp(-27), "event": "merged", "pr": 13,
         "work_type": "polish", "work_type_source": "pr", "work_type_labels": ["polish"]},
        {"at": stamp(-26), "event": "merged", "ticket": 3, "pr": 14},
        {"at": stamp(-25), "event": "lifecycle", "gate_event": "gate-start", "run_id": "attempt-1",
         "started_at": stamp(-25), "ended_at": None, "duration_seconds": None,
         "ticket": 1, "head": "aaa", "host": "alpha", "tier": "attempt", "rerun": False},
        {"at": stamp(-20), "event": "lifecycle", "gate_event": "gate-run", "run_id": "attempt-1",
         "started_at": stamp(-25), "ended_at": stamp(-20), "duration_seconds": 5,
         "ticket": 1, "head": "aaa", "host": "alpha", "tier": "attempt", "rerun": False},
        {"at": stamp(-18), "event": "lifecycle", "gate_event": "gate-run", "run_id": "pr-1",
         "started_at": stamp(-20), "ended_at": stamp(-18), "duration_seconds": 2,
         "ticket": 1, "head": "aaa", "host": "beta", "tier": "pr", "rerun": True},
        {"at": stamp(-17), "event": "lifecycle", "gate_event": "gate-run", "run_id": "release-2",
         "started_at": stamp(-18), "ended_at": stamp(-17), "duration_seconds": 1,
         "ticket": 2, "head": "bbb", "host": "alpha", "tier": "release", "rerun": True},
        # An unmatched start is a run with unknown duration, never zero.
        {"at": stamp(-16), "event": "lifecycle", "gate_event": "gate-start", "run_id": "release-open",
         "started_at": stamp(-16), "ended_at": None, "duration_seconds": None,
         "ticket": 2, "head": "bbb", "host": "alpha", "tier": "release", "rerun": False},
        # Legacy timestamps alone do not supply the new measured duration/tier/rerun.
        {"at": stamp(-15), "event": "lifecycle", "stage": "gate", "kind": "enter",
         "execution_id": "legacy-life", "ticket": 3, "attempt": 1},
        {"at": stamp(-12), "event": "lifecycle", "stage": "gate", "kind": "exit",
         "execution_id": "legacy-life", "ticket": 3, "attempt": 1},
        # This is the same legacy run and must not be counted a second time.
        {"at": stamp(-11), "event": "attempt", "ticket": 3, "attempt": 1, "gate": "PASS"},
        {"at": stamp(-10), "event": "attempt", "ticket": 3, "attempt": 2, "gate": "FAIL"},
        {"at": stamp(-9), "event": "manage", "host": "idle", "decision": "FIX"},
        {"at": stamp(-8), "event": "lifecycle", "gate_event": "gate-run", "run_id": ""},
        {"at": stamp(-7), "event": "lifecycle", "stage": "gate", "kind": "noise",
         "execution_id": "malformed"},
        {"at": stamp(-6), "event": "attempt", "ticket": 4, "gate": "noise"},
    ]


class GateCostAggregationTest(unittest.TestCase):
    def test_work_split_deduplicates_receipts_and_keeps_unknown_separate(self) -> None:
        result = stats.work_type_metrics(evidence())

        self.assertEqual(result["total"], 4)
        self.assertEqual(result["counts"], {
            "speed": 1, "bug": 0, "polish": 1, "unclassified": 1, "unknown": 1,
        })
        self.assertEqual(result["percentages"], {
            "speed": 25.0, "bug": 0.0, "polish": 25.0,
            "unclassified": 25.0, "unknown": 25.0,
        })

    def test_nonmerge_rows_cannot_reassign_merge_receipt_identity(self) -> None:
        journal_rows = json.loads(json.dumps([
            {"event": "merged", "ticket": 10, "pr": 100, "work_type": "speed",
             "work_type_source": "pr"},
            {"event": "review", "ticket": 99, "pr": 100, "work_type": "bug"},
            {"event": "merged", "pr": 100},
            {"event": "merged", "ticket": 20, "pr": 200, "work_type_source": "legacy"},
        ]))

        result = stats.work_type_metrics(journal_rows)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["counts"]["speed"], 1)
        self.assertEqual(result["counts"]["unknown"], 1)

        ticket_rows = [{"ticket": 20, "state": "merged"}]
        stats.enrich_ticket_rows(ticket_rows, journal_rows)
        self.assertIsNone(ticket_rows[0]["work_type"])
        self.assertIsNone(ticket_rows[0]["work_type_source"])

    def test_pairs_runs_across_tiers_and_reports_unknowns_honestly(self) -> None:
        result = stats.gate_cost_metrics(evidence())

        ticket1 = result["by_ticket"]["1"]
        self.assertEqual(ticket1["total_count"], 2)
        self.assertEqual(ticket1["rerun_count"], 1)
        self.assertEqual(ticket1["total_wall_time_seconds"], 7)
        self.assertEqual(ticket1["rerun_wall_time_seconds"], 2)
        self.assertEqual(ticket1["rerun_share"], 0.5)
        self.assertAlmostEqual(ticket1["rerun_wall_time_share"], 2 / 7)
        self.assertEqual(set(ticket1["by_tier"]), {"attempt", "pr"})
        self.assertEqual(ticket1["by_host"]["alpha"]["total_count"], 1)
        self.assertEqual(ticket1["by_host"]["beta"]["total_count"], 1)
        self.assertEqual(ticket1["by_host"]["idle"]["total_count"], 0)
        self.assertIsNone(ticket1["by_host"]["idle"]["total_wall_time_seconds"])

        ticket2 = result["by_ticket"]["2"]
        self.assertEqual(ticket2["total_count"], 2)
        self.assertEqual(ticket2["known_total_wall_time_seconds"], 1)
        self.assertEqual(ticket2["missing_duration_count"], 1)
        self.assertIsNone(ticket2["total_wall_time_seconds"])
        self.assertEqual(ticket2["rerun_wall_time_seconds"], 1)

        ticket3 = result["by_ticket"]["3"]
        self.assertEqual(ticket3["total_count"], 2)
        self.assertEqual(ticket3["known_total_wall_time_seconds"], 0)
        self.assertIsNone(ticket3["rerun_count"])
        self.assertEqual(ticket3["missing_rerun_count"], 2)
        self.assertEqual(result["by_host"]["idle"]["total_count"], 0)
        self.assertIsNone(result["by_host"]["idle"]["total_wall_time_seconds"])

    def test_window_uses_completion_and_audit_rows_do_not_duplicate_modern_runs(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "cross", "ticket": 8, "head": "abc",
             "host": "alpha", "tier": "attempt", "rerun": True,
             "attempt": 1,
             "at": stamp(-700000), "started_at": stamp(-700000)},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "cross", "ticket": 8, "head": "abc",
             "host": "alpha", "tier": "attempt", "rerun": True, "duration_seconds": 600000,
             "attempt": 1,
             "at": stamp(-100000), "ended_at": stamp(-100000)},
            {"event": "attempt", "ticket": 8, "head": "abc", "attempt": 1,
             "gate": "PASS", "at": stamp(-99999)},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "later", "ticket": 9,
             "at": stamp(-1), "started_at": stamp(-1)},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "later", "ticket": 9,
             "at": stamp(1), "ended_at": stamp(1), "duration_seconds": 2},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "edge", "ticket": 10,
             "at": stamp(-7 * 24 * 60 * 60 + 1),
             "started_at": stamp(-7 * 24 * 60 * 60 - 1)},
        ]
        result = stats.gate_cost_metrics(rows, NOW - timedelta(days=7), NOW)
        self.assertEqual(result["by_ticket"]["8"]["total_count"], 1)
        self.assertEqual(result["by_ticket"]["8"]["rerun_wall_time_seconds"], 600000)
        self.assertEqual(result["by_ticket"]["9"]["total_count"], 0)
        self.assertIsNone(result["by_ticket"]["9"]["rerun_count"])
        self.assertEqual(result["by_ticket"]["10"]["total_count"], 0)

    def test_modern_runs_ignore_gate_shaped_noise_and_keep_completed_evidence(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "done",
             "ticket": 1, "host": "zeta", "tier": "attempt", "rerun": False,
             "at": stamp(-3), "ended_at": stamp(-3), "duration_seconds": 7},
            # A late duplicate start cannot replace a completed receipt.
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "done",
             "ticket": 1, "host": "zeta", "tier": "attempt", "rerun": False,
             "at": stamp(-2), "started_at": stamp(-2), "ended_at": None,
             "duration_seconds": None},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "zero",
             "ticket": 1, "host": "unknown", "tier": "pr", "rerun": True,
             "at": stamp(-1), "ended_at": stamp(-1), "duration_seconds": 0},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "negative",
             "ticket": 2, "host": "neg", "tier": "release", "rerun": False,
             "at": stamp(-1), "ended_at": stamp(-1), "duration_seconds": -0.5},
            {"event": "attempt", "gate_event": "gate-run", "run_id": "wrong-event",
             "ticket": 91, "tier": "attempt", "rerun": False, "duration_seconds": 4},
            {"event": "lifecycle", "gate_event": "noise", "run_id": "wrong-gate-event",
             "ticket": 92, "tier": "attempt", "rerun": False, "duration_seconds": 4},
            {"event": "merged", "gate": "PASS", "ticket": 93, "attempt": 1},
            {"event": "attempt", "gate": "noise", "ticket": 94, "attempt": 1},
            {"event": "attempt", "gate": "PASS", "ticket": "not-an-int", "attempt": 1},
        ]))

        result = stats.gate_cost_metrics(rows)
        ticket1 = result["by_ticket"]["1"]
        self.assertEqual(ticket1["total_count"], 2)
        self.assertEqual(ticket1["total_wall_time_seconds"], 7)
        self.assertEqual(ticket1["by_tier"]["pr"]["total_wall_time_seconds"], 0)
        self.assertEqual(ticket1["by_tier"]["pr"]["missing_duration_count"], 0)
        self.assertEqual(set(ticket1["by_tier"]), {"attempt", "pr"})
        self.assertEqual(result["by_ticket"]["2"]["known_total_wall_time_seconds"], 0)
        self.assertEqual(result["by_ticket"]["2"]["missing_duration_count"], 1)
        self.assertIsNone(result["by_ticket"]["2"]["total_wall_time_seconds"])
        self.assertEqual(sum(group["total_count"] for group in result["by_host"].values()), 3)
        self.assertNotIn("unknown", result["by_ticket"])
        for ticket in ("91", "92", "93", "94"):
            self.assertEqual(result["by_ticket"][ticket]["total_count"], 0)

    def test_weekly_legacy_run_uses_completion_and_ignores_unrelated_lifecycle(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "stage": "gate", "kind": "enter",
             "execution_id": "cross-window", "ticket": 30, "attempt": 1,
             "at": stamp(-8 * 24 * 60 * 60)},
            {"event": "lifecycle", "stage": "gate", "kind": "exit",
             "execution_id": "cross-window", "ticket": 30, "attempt": 1,
             "at": stamp(-24 * 60 * 60)},
            {"event": "lifecycle", "stage": "review", "kind": "exit",
             "execution_id": "not-gate", "ticket": 31, "at": stamp(-60)},
            {"event": "review", "stage": "gate", "kind": "exit",
             "execution_id": "not-lifecycle", "ticket": 32, "at": stamp(-60)},
        ]))

        result = stats.gate_cost_metrics(rows, NOW - timedelta(days=7), NOW)
        completed = result["by_ticket"]["30"]
        self.assertEqual(completed["total_count"], 1)
        self.assertEqual(completed["missing_duration_count"], 1)
        self.assertIsNone(completed["total_wall_time_seconds"])
        self.assertIsNone(completed["rerun_count"])
        self.assertEqual(result["by_ticket"]["31"]["total_count"], 0)
        self.assertEqual(result["by_ticket"]["32"]["total_count"], 0)

    def test_mixed_unknown_measurements_remain_unknown(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": f"mixed-{index}",
             "ticket": 40, "tier": "attempt", "rerun": rerun,
             "duration_seconds": duration, "at": stamp(-1)}
            for index, (rerun, duration) in enumerate([
                (True, 2), (False, 5), (None, 11), (False, None),
            ])
        ]))

        result = stats.gate_cost_metrics(rows)["by_ticket"]["40"]
        self.assertEqual(result["total_count"], 4)
        self.assertIsNone(result["rerun_count"])
        self.assertEqual(result["known_rerun_count"], 1)
        self.assertEqual(result["missing_rerun_count"], 1)
        self.assertIsNone(result["total_wall_time_seconds"])
        self.assertEqual(result["known_total_wall_time_seconds"], 18)
        self.assertEqual(result["missing_duration_count"], 1)
        self.assertIsNone(result["rerun_wall_time_seconds"])
        self.assertEqual(result["known_rerun_wall_time_seconds"], 2)
        self.assertIsNone(result["rerun_share"])
        self.assertIsNone(result["rerun_wall_time_share"])

    def test_complete_run_counts_above_small_integer_cache_keep_totals_known(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": f"large-{index}",
             "ticket": 41, "tier": "attempt", "rerun": index == 0,
             "duration_seconds": 2 if index == 0 else 1, "at": stamp(-1)}
            for index in range(257)
        ]

        result = stats.gate_cost_metrics(rows)["by_ticket"]["41"]
        self.assertEqual(result["total_count"], 257)
        self.assertEqual(result["rerun_count"], 1)
        self.assertEqual(result["missing_rerun_count"], 0)
        self.assertEqual(result["total_wall_time_seconds"], 258)
        self.assertEqual(result["rerun_wall_time_seconds"], 2)
        self.assertAlmostEqual(result["rerun_share"], 1 / 257)
        self.assertAlmostEqual(result["rerun_wall_time_share"], 2 / 258)

    def test_unfinished_run_window_uses_measured_start_not_receipt_time(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "old-start",
             "ticket": 42, "started_at": stamp(-8 * 24 * 60 * 60), "at": stamp(-1)},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "late-receipt",
             "ticket": 43, "started_at": stamp(-1), "at": stamp(1)},
        ]
        result = stats.gate_cost_metrics(rows, NOW - timedelta(days=7), NOW)["by_ticket"]
        self.assertEqual(result["42"]["total_count"], 0)
        self.assertEqual(result["43"]["total_count"], 1)
        self.assertIsNone(result["43"]["total_wall_time_seconds"])

    def test_only_populated_tiers_are_emitted_for_ticket_and_host(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "pr-only",
             "ticket": 60, "host": "tank", "tier": "pr", "rerun": False,
             "duration_seconds": 7, "at": stamp(-1)},
        ]
        result = stats.gate_cost_metrics(rows)
        for group in (result["by_ticket"]["60"], result["by_host"]["tank"]):
            self.assertEqual(set(group["by_tier"]), {"pr"})
            self.assertEqual(group["by_tier"]["pr"]["total_count"], 1)
            self.assertEqual(group["by_tier"]["pr"]["total_wall_time_seconds"], 7)

    def test_mixed_tiers_keep_counts_and_wall_time_separate(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": tier,
             "ticket": 64, "host": "tank", "tier": tier, "rerun": rerun,
             "duration_seconds": duration, "at": stamp(-1)}
            for tier, duration, rerun in [
                ("attempt", 5, False), ("pr", 7, True),
                ("release", 11, False), ("unknown", 13, None),
            ]
        ]
        result = stats.gate_cost_metrics(rows)
        for group in (result["by_ticket"]["64"], result["by_host"]["tank"]):
            for tier, duration, reruns in [
                ("attempt", 5, 0), ("pr", 7, 1),
                ("release", 11, 0), ("unknown", 13, None),
            ]:
                with self.subTest(tier=tier):
                    totals = group["by_tier"][tier]
                    self.assertEqual(totals["total_count"], 1)
                    self.assertEqual(totals["total_wall_time_seconds"], duration)
                    self.assertEqual(totals["rerun_count"], reruns)

    def test_ambiguous_legacy_attempts_keep_missing_gate_cost(self) -> None:
        for modern_attempt, legacy_attempt, modern_head, legacy_head in [
            (2, 1, "same", "same"),
            (None, 1, "same", "same"),
            (2, None, "same", "same"),
            (1, 1, None, None),
            (1, 1, "new", "old"),
        ]:
            with self.subTest(modern_attempt=modern_attempt, legacy_attempt=legacy_attempt,
                              modern_head=modern_head, legacy_head=legacy_head):
                rows = [
                    {"event": "attempt", "ticket": 65, "attempt": legacy_attempt,
                     "head": legacy_head, "host": "tank", "gate": "PASS", "at": stamp(-2)},
                    {"event": "lifecycle", "gate_event": "gate-run", "run_id": "modern",
                     "ticket": 65, "attempt": modern_attempt, "head": modern_head,
                     "host": "tank", "tier": "attempt", "rerun": True,
                     "duration_seconds": 7, "at": stamp(-1)},
                ]
                result = stats.gate_cost_metrics(rows)
                for group in (result["by_ticket"]["65"], result["by_host"]["tank"]):
                    self.assertEqual(group["total_count"], 2)
                    self.assertEqual(group["known_total_wall_time_seconds"], 7)
                    self.assertEqual(group["missing_duration_count"], 1)
                    self.assertIsNone(group["total_wall_time_seconds"])
                    self.assertEqual(group["known_rerun_count"], 1)
                    self.assertIsNone(group["rerun_count"])
                    self.assertIsNone(group["rerun_wall_time_seconds"])
                    self.assertIsNone(group["rerun_wall_time_share"])

    def test_legacy_gate_receipts_keep_partial_totals_unknown(self) -> None:
        for event, ticket in [("gate-rerun", 66), ("gate", 66), ("gate", None)]:
            with self.subTest(event=event, ticket=ticket):
                rows = [
                    {"event": event, "ticket": ticket, "head": "same",
                     "host": "tank", "gate": "PASS", "at": stamp(-2)},
                    {"event": "lifecycle", "gate_event": "gate-run", "run_id": "modern",
                     "ticket": ticket, "attempt": 2, "head": "same",
                     "host": "tank", "tier": "attempt", "rerun": False,
                     "duration_seconds": 7, "at": stamp(-1)},
                ]
                result = stats.gate_cost_metrics(rows)
                key = str(ticket) if ticket is not None else "unknown"
                for group in (result["by_ticket"][key], result["by_host"]["tank"]):
                    self.assertEqual(group["total_count"], 2)
                    self.assertEqual(group["known_total_wall_time_seconds"], 7)
                    self.assertEqual(group["missing_duration_count"], 1)
                    self.assertIsNone(group["total_wall_time_seconds"])
                    self.assertIsNone(group["rerun_count"])
                    self.assertIsNone(group["rerun_wall_time_seconds"])
                    self.assertEqual(group["by_tier"]["unknown"]["total_count"], 1)

    def test_linked_gate_summaries_do_not_duplicate_lifecycle_runs(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "modern",
             "ticket": 67, "host": "tank", "tier": "pr", "rerun": False,
             "duration_seconds": 7, "at": stamp(-4)},
            {"event": "gate-rerun", "ticket": 67, "host": "tank", "gate": "PASS",
             "execution_id": "modern", "at": stamp(-3)},
            {"event": "lifecycle", "stage": "gate", "kind": "exit",
             "execution_id": "legacy", "ticket": 68, "host": "old", "at": stamp(-2)},
            {"event": "gate", "ticket": 68, "host": "old", "gate": "FAIL",
             "execution_id": "legacy", "at": stamp(-1)},
        ]
        result = stats.gate_cost_metrics(rows)
        self.assertEqual(result["by_ticket"]["67"]["total_count"], 1)
        self.assertEqual(result["by_ticket"]["67"]["total_wall_time_seconds"], 7)
        self.assertEqual(result["by_ticket"]["68"]["total_count"], 1)
        self.assertIsNone(result["by_ticket"]["68"]["total_wall_time_seconds"])

    def test_conflicting_ticket_attributions_leave_the_measured_gate_unassigned(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "upstream",
             "parent_execution_id": "sync", "head": "same", "host": "tank",
             "ticket": None, "tier": "attempt", "rerun": None, "duration_seconds": 7},
            *({"event": "attempt", "execution_id": "sync", "ticket": ticket,
               "attempt": 0, "head": "same", "gate": "PASS"} for ticket in (101, 102, 101)),
        ]
        result = stats.gate_cost_metrics(rows)["by_ticket"]
        self.assertEqual(result["unknown"]["total_count"], 1)
        self.assertEqual(result["unknown"]["total_wall_time_seconds"], 7)
        for ticket in ("101", "102"):
            self.assertEqual(result[ticket]["total_count"], 1)
            self.assertIsNone(result[ticket]["total_wall_time_seconds"])

    def test_noise_and_late_starts_cannot_replace_completed_gate_cost(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-zombie", "run_id": "repeat",
             "ticket": 61, "host": "tank", "tier": "pr", "rerun": True,
             "duration_seconds": 99, "at": stamp(-5)},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "repeat",
             "ticket": 61, "host": "tank", "tier": "pr", "rerun": False,
             "started_at": stamp(-4), "at": stamp(-4)},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "repeat",
             "ticket": 61, "host": "tank", "tier": "pr", "rerun": True,
             "started_at": stamp(-3), "at": stamp(-3)},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "repeat",
             "ticket": 61, "host": "tank", "tier": "pr", "rerun": True,
             "ended_at": stamp(-2), "duration_seconds": 1, "at": stamp(-2)},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "repeat",
             "ticket": 61, "host": "tank", "tier": "pr", "rerun": False,
             "ended_at": None, "duration_seconds": None, "at": stamp(-1)},
        ]
        result = stats.gate_cost_metrics(rows)["by_ticket"]["61"]
        self.assertEqual(result["total_count"], 1)
        self.assertEqual(result["total_wall_time_seconds"], 1)
        self.assertEqual(result["rerun_count"], 1)
        self.assertEqual(result["rerun_wall_time_seconds"], 1)
        self.assertEqual(result["rerun_share"], 1)
        self.assertEqual(result["rerun_wall_time_share"], 1)

    def test_legacy_receipt_uses_latest_exit_or_first_unfinished_enter(self) -> None:
        rows = [
            {"event": "lifecycle", "stage": "gate", "kind": kind,
             "execution_id": run_id, "ticket": 62, "attempt": attempt,
             "host": host, "at": stamp(at)}
            for run_id, kind, attempt, host, at in [
                ("finished", "enter", 1, "start-host", -8),
                ("finished", "exit", 1, "old-exit-host", -7),
                ("finished", "exit", 2, "latest-exit-host", -6),
                ("unfinished", "enter", 3, "first-enter-host", -5),
                ("unfinished", "enter", 4, "late-enter-host", -4),
            ]
        ]
        rows.extend([
            {"event": "attempt", "ticket": 62, "attempt": attempt,
             "gate": "PASS", "host": host, "at": stamp(-1)}
            for attempt, host in [(2, "latest-exit-host"), (3, "first-enter-host")]
        ])
        result = stats.gate_cost_metrics(rows)
        self.assertEqual(result["by_ticket"]["62"]["total_count"], 2)
        for host in ("latest-exit-host", "first-enter-host"):
            self.assertEqual(result["by_host"][host]["total_count"], 1)
            self.assertIsNone(result["by_host"][host]["total_wall_time_seconds"])
            self.assertIsNone(result["by_host"][host]["rerun_count"])
        for host in ("start-host", "old-exit-host", "late-enter-host"):
            self.assertEqual(result["by_host"][host]["total_count"], 0)

    def test_partial_receipts_keep_latest_start_and_completion_fields(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "partial",
             "ticket": 63, "host": "tank", "tier": "pr", "rerun": False,
             "started_at": stamp(-10), "at": stamp(-10)},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "partial",
             "rerun": True, "started_at": stamp(-3), "at": stamp(-3)},
        ]
        result = stats.gate_cost_metrics(rows, NOW - timedelta(seconds=5), NOW)["by_ticket"]["63"]
        self.assertEqual(result["total_count"], 1)
        self.assertEqual(result["rerun_count"], 1)
        self.assertIsNone(result["total_wall_time_seconds"])

        rows.extend([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "partial",
             "ended_at": stamp(-2), "duration_seconds": 1, "at": stamp(-2)},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "partial",
             "ended_at": stamp(-1), "duration_seconds": 2, "at": stamp(-1)},
        ])
        result = stats.gate_cost_metrics(rows)["by_ticket"]["63"]
        self.assertEqual(result["total_count"], 1)
        self.assertEqual(result["rerun_count"], 1)
        self.assertEqual(result["total_wall_time_seconds"], 2)
        self.assertEqual(result["rerun_wall_time_seconds"], 2)
        self.assertEqual(result["by_host"]["tank"]["total_count"], 1)
        self.assertEqual(set(result["by_tier"]), {"pr"})

    def test_default_rows_keep_list_shape_and_expose_per_ticket_class_and_hosts(self) -> None:
        rows = [
            {"ticket": ticket, "state": "merged"}
            for ticket in (1, 2, 3, 4)
        ]
        stats.enrich_ticket_rows(rows, evidence())

        self.assertEqual(rows[0]["work_type"], "speed")
        self.assertEqual(rows[0]["work_type_source"], "pr")
        self.assertEqual(rows[0]["work_type_count"], 1)
        self.assertEqual(rows[0]["work_type_percentage"], 20.0)
        self.assertIsNone(rows[2]["work_type"])
        self.assertIsNone(rows[2]["work_type_source"])
        self.assertEqual(rows[2]["work_type_count"], 2)
        self.assertEqual(rows[2]["work_type_percentage"], 40.0)
        self.assertIn("idle", rows[0]["gate_cost"]["by_host"])

    def test_nonmerged_row_does_not_truncate_following_enrichment(self) -> None:
        rows = json.loads(json.dumps([
            {"ticket": 50, "state": "open"},
            {"ticket": 51, "state": "merged"},
            {"ticket": 52, "state": "merged"},
        ]))

        stats.enrich_ticket_rows(rows, [])
        self.assertIsNone(rows[0]["work_type_count"])
        self.assertIsNone(rows[0]["work_type_percentage"])
        for row in rows[1:]:
            self.assertEqual(row["work_type_count"], 2)
            self.assertEqual(row["work_type_percentage"], 100.0)

    def test_invalid_merge_identities_do_not_hide_later_receipts_or_rounding(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "merged", "ticket": 1, "pr": 11, "work_type": "speed"},
            {"event": "manage", "ticket": 99, "pr": 11},
            {"event": "merged", "work_type": "polish"},
            {"event": "merged", "ticket": "2", "pr": False, "work_type": "polish"},
            {"event": "merged", "ticket": True, "pr": "12", "work_type": "polish"},
            {"event": "merged", "pr": 11},
            {"event": "merged", "ticket": 2, "pr": 12, "work_type": "bug"},
            {"event": "merged", "ticket": 3, "work_type": "speed"},
        ]))

        result = stats.work_type_metrics(rows)
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["counts"], {
            "speed": 2, "bug": 1, "polish": 0, "unclassified": 0, "unknown": 0,
        })
        self.assertEqual(result["percentages"], {
            "speed": 66.7, "bug": 33.3, "polish": 0.0,
            "unclassified": 0.0, "unknown": 0.0,
        })

    def test_invalid_run_ids_and_late_starts_do_not_hide_later_runs(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": run_id,
             "ticket": 70, "duration_seconds": 99, "rerun": True}
            for run_id in ("", 17, None, True)
        ]
        rows.extend([
            {"event": "merged", "gate_event": "gate-run", "run_id": "not-lifecycle",
             "ticket": 70, "duration_seconds": 99, "rerun": True},
            {"event": "gate", "stage": "gate", "kind": "exit",
             "execution_id": "not-lifecycle", "ticket": 70},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "finished",
             "ticket": 70, "duration_seconds": 7, "rerun": False},
            {"event": "lifecycle", "gate_event": "gate-start", "run_id": "finished",
             "ticket": 70, "duration_seconds": None, "rerun": True},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "later",
             "ticket": 70, "duration_seconds": 2, "rerun": True},
        ])

        result = stats.gate_cost_metrics(json.loads(json.dumps(rows)))["by_ticket"]["70"]
        self.assertEqual(result["total_count"], 2)
        self.assertEqual(result["total_wall_time_seconds"], 9)
        self.assertEqual(result["rerun_count"], 1)
        self.assertEqual(result["rerun_wall_time_seconds"], 2)

    def test_deduplicated_journal_rows_do_not_truncate_later_gate_history(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "modern",
             "ticket": 71, "attempt": 1, "head": "same", "host": "measured",
             "tier": "attempt", "duration_seconds": 7, "rerun": False},
            {"event": "lifecycle", "stage": "gate", "kind": "exit",
             "execution_id": "modern", "ticket": 71, "attempt": 1, "host": "shadow"},
            {"event": "lifecycle", "stage": "gate", "kind": "exit",
             "execution_id": "legacy", "ticket": 71, "attempt": 2, "host": "legacy"},
            {"event": "attempt", "ticket": 71, "attempt": 1, "head": "same",
             "gate": "PASS", "host": "shadow"},
            {"event": "attempt", "ticket": 71, "attempt": 2, "gate": "PASS", "host": "shadow"},
            {"event": "attempt", "ticket": 71, "attempt": 2, "gate": "PASS", "host": "duplicate"},
            {"event": "attempt", "ticket": 71, "attempt": 3, "gate": "FAIL", "host": "later"},
            {"event": "attempt", "ticket": 71, "attempt": 3, "gate": "PASS", "host": "duplicate"},
            {"event": "attempt", "ticket": 71, "attempt": 4, "gate": "PASS", "host": "last"},
        ]))

        result = stats.gate_cost_metrics(rows)
        ticket = result["by_ticket"]["71"]
        self.assertEqual(ticket["total_count"], 4)
        self.assertEqual(ticket["known_total_wall_time_seconds"], 7)
        self.assertEqual(ticket["missing_duration_count"], 3)
        self.assertIsNone(ticket["total_wall_time_seconds"])
        self.assertEqual(ticket["by_tier"]["attempt"]["total_count"], 3)
        self.assertEqual(ticket["by_tier"]["unknown"]["total_count"], 1)
        for host in ("measured", "legacy", "later", "last"):
            self.assertEqual(result["by_host"][host]["total_count"], 1)
        for host in ("shadow", "duplicate"):
            self.assertEqual(result["by_host"][host]["total_count"], 0)

    def test_other_tiers_and_empty_heads_cannot_hide_legacy_attempts(self) -> None:
        for tier, head in [("pr", "same"), ("release", "same"), ("attempt", "")]:
            with self.subTest(tier=tier, head=head):
                rows = json.loads(json.dumps([
                    {"event": "lifecycle", "gate_event": "gate-run", "run_id": "modern",
                     "ticket": 72, "attempt": 1, "head": head, "host": "tank",
                     "tier": tier, "duration_seconds": 7, "rerun": False},
                    {"event": "attempt", "ticket": 72, "attempt": 1, "head": head,
                     "gate": "PASS", "host": "tank"},
                ]))

                result = stats.gate_cost_metrics(rows)["by_ticket"]["72"]
                self.assertEqual(result["total_count"], 2)
                self.assertEqual(result["known_total_wall_time_seconds"], 7)
                self.assertEqual(result["missing_duration_count"], 1)
                self.assertIsNone(result["total_wall_time_seconds"])
                self.assertIsNone(result["rerun_count"])

    def test_partial_legacy_lifecycle_identity_does_not_claim_an_attempt(self) -> None:
        for identity in ({"ticket": 73}, {"attempt": 1}):
            with self.subTest(identity=identity):
                rows = [
                    {"event": "lifecycle", "stage": "gate", "kind": "exit",
                     "execution_id": "partial", "host": "old", **identity},
                    {"event": "attempt", "ticket": 73, "attempt": 1,
                     "gate": "PASS", "host": "later"},
                ]

                result = stats.gate_cost_metrics(rows)
                self.assertEqual(result["by_host"]["old"]["total_count"], 1)
                self.assertEqual(result["by_host"]["later"]["total_count"], 1)
                self.assertEqual(result["by_ticket"]["73"]["total_count"],
                                 2 if "ticket" in identity else 1)
                if "ticket" not in identity:
                    self.assertEqual(result["by_ticket"]["unknown"]["total_count"], 1)
                self.assertIsNone(result["by_ticket"]["73"]["total_wall_time_seconds"])

    def test_many_reruns_keep_their_complete_measured_wall_time(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": f"rerun-{index}",
             "ticket": 74, "host": "tank", "tier": "pr", "rerun": index > 0,
             "duration_seconds": 2 if index > 0 else 1}
            for index in range(258)
        ]

        result = stats.gate_cost_metrics(rows)
        for group in (result["by_ticket"]["74"], result["by_host"]["tank"]):
            self.assertEqual(group["total_count"], 258)
            self.assertEqual(group["rerun_count"], 257)
            self.assertEqual(group["total_wall_time_seconds"], 515)
            self.assertEqual(group["rerun_wall_time_seconds"], 514)
            self.assertAlmostEqual(group["rerun_share"], 257 / 258)
            self.assertAlmostEqual(group["rerun_wall_time_share"], 514 / 515)

    def test_missing_rerun_duration_is_not_reported_as_complete_rerun_cost(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": f"partial-{index}",
             "ticket": 75, "host": "tank", "tier": "attempt",
             "rerun": rerun, "duration_seconds": duration}
            for index, (rerun, duration) in enumerate([(False, 5), (True, 2), (True, None)])
        ]

        result = stats.gate_cost_metrics(rows)["by_ticket"]["75"]
        self.assertEqual(result["rerun_count"], 2)
        self.assertEqual(result["missing_rerun_count"], 0)
        self.assertEqual(result["known_total_wall_time_seconds"], 7)
        self.assertEqual(result["missing_duration_count"], 1)
        self.assertIsNone(result["total_wall_time_seconds"])
        self.assertEqual(result["known_rerun_wall_time_seconds"], 2)
        self.assertIsNone(result["rerun_wall_time_seconds"])
        self.assertAlmostEqual(result["rerun_share"], 2 / 3)
        self.assertIsNone(result["rerun_wall_time_share"])

    def test_ticket_host_cells_separate_other_tickets_unknown_and_idle_hosts(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "two",
             "ticket": 2, "host": "alpha", "tier": "attempt",
             "duration_seconds": 3, "rerun": False},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "ten-pr",
             "ticket": 10, "host": "beta", "tier": "pr",
             "duration_seconds": 5, "rerun": True},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "ten-attempt",
             "ticket": 10, "host": "alpha", "tier": "attempt",
             "duration_seconds": 7, "rerun": True},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "unassigned",
             "duration_seconds": 11, "rerun": False},
            {"event": "manage", "ticket": 99, "host": "idle"},
        ]

        result = stats.gate_cost_metrics(rows)
        expected = {
            "2": {"alpha": (3, False)},
            "10": {"alpha": (7, True), "beta": (5, True)},
            "unknown": {"unknown": (11, False)},
            "99": {},
        }
        self.assertEqual(set(result["by_ticket"]), set(expected))
        self.assertEqual(set(result["by_host"]), {"alpha", "beta", "unknown", "idle"})
        for ticket, hosts in expected.items():
            group = result["by_ticket"][ticket]
            self.assertEqual(group["total_count"], len(hosts))
            self.assertEqual(group["total_wall_time_seconds"],
                             sum(duration for duration, _ in hosts.values()) if hosts else None)
            self.assertEqual(set(group["by_host"]), set(result["by_host"]))
            for host, cell in group["by_host"].items():
                with self.subTest(ticket=ticket, host=host):
                    measurement = hosts.get(host)
                    self.assertEqual(cell["total_count"], int(measurement is not None))
                    self.assertEqual(cell["total_wall_time_seconds"],
                                     measurement[0] if measurement else None)
                    self.assertEqual(cell["rerun_count"],
                                     int(measurement[1]) if measurement else None)
                    self.assertEqual(cell["rerun_wall_time_seconds"],
                                     measurement[0] if measurement and measurement[1]
                                     else 0 if measurement else None)
        self.assertEqual(result["by_host"]["alpha"]["total_wall_time_seconds"], 10)
        self.assertEqual(result["by_host"]["alpha"]["rerun_wall_time_seconds"], 7)
        self.assertEqual(result["by_host"]["beta"]["total_wall_time_seconds"], 5)
        self.assertEqual(result["by_host"]["unknown"]["total_wall_time_seconds"], 11)
        self.assertIsNone(result["by_host"]["idle"]["total_wall_time_seconds"])

    def test_mixed_ticket_states_enrich_only_merged_work_denominator(self) -> None:
        rows = json.loads(json.dumps([
            {"ticket": 80, "state": "closed"},
            {"ticket": 81, "state": "open"},
            {"ticket": 82, "state": "merged"},
            {"ticket": 83, "state": "merged"},
            {"ticket": 84, "state": "merged"},
        ]))
        journal = [
            {"event": "merged", "ticket": 82, "work_type": "speed", "work_type_source": "pr"},
            {"event": "merged", "ticket": 83, "work_type": "bug", "work_type_source": 17},
            {"event": "merged", "ticket": 84, "work_type": "speed", "work_type_source": "ticket:84"},
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "measured",
             "ticket": 82, "host": "tank", "tier": "attempt",
             "duration_seconds": 7, "rerun": False},
            {"event": "manage", "host": "idle"},
        ]

        stats.enrich_ticket_rows(rows, journal)
        for row in rows[:2]:
            self.assertIsNone(row["work_type_count"])
            self.assertIsNone(row["work_type_percentage"])
            self.assertEqual(row["gate_cost"]["total_count"], 0)
            self.assertIsNone(row["gate_cost"]["total_wall_time_seconds"])
            self.assertEqual(set(row["gate_cost"]["by_host"]), {"tank", "idle"})
            self.assertTrue(all(cell["total_count"] == 0
                                for cell in row["gate_cost"]["by_host"].values()))
        for row, work_type, count, percentage in [
            (rows[2], "speed", 2, 66.7), (rows[3], "bug", 1, 33.3),
            (rows[4], "speed", 2, 66.7),
        ]:
            self.assertEqual(row["work_type"], work_type)
            self.assertEqual(row["work_type_count"], count)
            self.assertEqual(row["work_type_percentage"], percentage)
        self.assertEqual(rows[2]["work_type_source"], "pr")
        self.assertIsNone(rows[3]["work_type_source"])
        self.assertEqual(rows[2]["gate_cost"]["total_wall_time_seconds"], 7)

    def test_only_exact_attempt_events_can_attribute_upstream_gate_cost(self) -> None:
        for noise_event in ("abort", "review"):
            with self.subTest(noise_event=noise_event):
                rows = json.loads(json.dumps([
                    {"event": "lifecycle", "gate_event": "gate-run", "run_id": "upstream",
                     "parent_execution_id": "sync", "head": "same", "host": "tank",
                     "ticket": None, "tier": "attempt", "duration_seconds": 7},
                    {"event": "attempt", "execution_id": "sync", "ticket": 111,
                     "attempt": 2, "head": "same", "gate": "PASS"},
                    {"event": noise_event, "execution_id": "sync", "ticket": 999,
                     "attempt": 1, "head": "same"},
                ]))

                result = stats.gate_cost_metrics(rows)["by_ticket"]
                self.assertEqual(result["111"]["total_count"], 1)
                self.assertEqual(result["111"]["total_wall_time_seconds"], 7)
                self.assertEqual(result["999"]["total_count"], 0)
                self.assertNotIn("unknown", result)

    def test_equal_duplicate_attributions_keep_the_measured_gate_assigned(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "upstream",
             "parent_execution_id": "sync", "head": "same", "host": "tank",
             "ticket": None, "tier": "attempt", "duration_seconds": 7},
            *({"event": "attempt", "execution_id": "sync", "ticket": 112,
               "attempt": 3, "head": "same", "gate": "PASS"} for _ in range(2)),
        ]))

        result = stats.gate_cost_metrics(rows)
        self.assertEqual(set(result["by_ticket"]), {"112"})
        self.assertEqual(result["by_ticket"]["112"]["total_count"], 1)
        self.assertEqual(result["by_ticket"]["112"]["total_wall_time_seconds"], 7)
        self.assertEqual(result["by_host"]["tank"]["total_count"], 1)

    def test_conflicting_attempt_numbers_remain_unassigned_in_either_order(self) -> None:
        for attempts in ((3, 4, 3), (4, 3, 4)):
            with self.subTest(attempts=attempts):
                rows = json.loads(json.dumps([
                    {"event": "lifecycle", "gate_event": "gate-run", "run_id": "upstream",
                     "parent_execution_id": "sync", "head": "same", "host": "tank",
                     "ticket": None, "tier": "attempt", "duration_seconds": 7},
                    *({"event": "attempt", "execution_id": "sync", "ticket": 113,
                       "attempt": attempt, "head": "same", "gate": "PASS"}
                      for attempt in attempts),
                ]))

                result = stats.gate_cost_metrics(rows)["by_ticket"]
                self.assertEqual(result["unknown"]["total_count"], 1)
                self.assertEqual(result["unknown"]["total_wall_time_seconds"], 7)
                self.assertEqual(result["113"]["total_count"], 2)
                self.assertEqual(result["113"]["missing_duration_count"], 2)
                self.assertIsNone(result["113"]["total_wall_time_seconds"])

    def test_upstream_attribution_cannot_overwrite_an_explicit_gate_ticket(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "explicit",
             "parent_execution_id": "sync", "head": "same", "host": "tank",
             "ticket": 114, "attempt": 1, "tier": "attempt", "duration_seconds": 7},
            {"event": "attempt", "execution_id": "sync", "ticket": 115,
             "attempt": 2, "head": "same", "gate": "PASS"},
        ]))

        result = stats.gate_cost_metrics(rows)["by_ticket"]
        self.assertEqual(result["114"]["total_count"], 1)
        self.assertEqual(result["114"]["total_wall_time_seconds"], 7)
        self.assertEqual(result["115"]["total_count"], 1)
        self.assertEqual(result["115"]["missing_duration_count"], 1)
        self.assertIsNone(result["115"]["total_wall_time_seconds"])

    def test_attributed_attempt_number_deduplicates_matching_legacy_summary(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "upstream",
             "parent_execution_id": "sync", "head": "same", "host": "tank",
             "ticket": None, "tier": "attempt", "duration_seconds": 7},
            {"event": "attempt", "execution_id": "sync", "ticket": 116,
             "attempt": 2, "head": "same", "gate": "PASS"},
            {"event": "attempt", "ticket": 116, "attempt": 2,
             "head": "same", "host": "legacy", "gate": "PASS"},
        ]))

        result = stats.gate_cost_metrics(rows)
        self.assertEqual(result["by_ticket"]["116"]["total_count"], 1)
        self.assertEqual(result["by_ticket"]["116"]["total_wall_time_seconds"], 7)
        self.assertEqual(result["by_ticket"]["116"]["missing_duration_count"], 0)
        self.assertEqual(result["by_host"]["legacy"]["total_count"], 0)

    def test_malformed_lifecycle_execution_ids_cannot_collapse_unrelated_rows(self) -> None:
        for execution_id in ("", 17, True, None, ["bad"], {"bad": "id"}):
            with self.subTest(execution_id=execution_id):
                rows = [
                    {"event": "lifecycle", "stage": "gate", "kind": kind,
                     "execution_id": execution_id, "ticket": 117, "host": host}
                    for kind, host in (("enter", "first"), ("exit", "second"))
                ]

                result = stats.gate_cost_metrics(rows)
                self.assertEqual(result["by_ticket"]["117"]["total_count"], 2)
                self.assertEqual(result["by_ticket"]["117"]["missing_duration_count"], 2)
                self.assertIsNone(result["by_ticket"]["117"]["total_wall_time_seconds"])
                for host in ("first", "second"):
                    self.assertEqual(result["by_host"][host]["total_count"], 1)

    def test_linked_summary_deduplication_keeps_all_following_legacy_evidence(self) -> None:
        rows = json.loads(json.dumps([
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": "modern",
             "ticket": 118, "host": "measured", "tier": "pr",
             "duration_seconds": 7, "rerun": False},
            {"event": "gate", "ticket": 118, "host": "shadow",
             "execution_id": "modern", "gate": "PASS"},
            {"event": "gate", "ticket": 118, "host": "old-gate", "gate": "PASS"},
            {"event": "gate-rerun", "ticket": 118, "host": "old-rerun", "gate": "FAIL"},
            {"event": "attempt", "ticket": 118, "attempt": 2,
             "host": "old-attempt", "gate": "PASS"},
        ]))

        result = stats.gate_cost_metrics(rows)
        ticket = result["by_ticket"]["118"]
        self.assertEqual(ticket["total_count"], 4)
        self.assertEqual(ticket["known_total_wall_time_seconds"], 7)
        self.assertEqual(ticket["missing_duration_count"], 3)
        self.assertIsNone(ticket["total_wall_time_seconds"])
        self.assertEqual(result["by_host"]["shadow"]["total_count"], 0)
        for host in ("measured", "old-gate", "old-rerun", "old-attempt"):
            self.assertEqual(result["by_host"][host]["total_count"], 1)

    def test_gate_cost_window_requires_both_bounds(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": run_id,
             "ticket": ticket, "host": "tank", "tier": "attempt",
             "duration_seconds": duration, "rerun": False, "at": stamp(at)}
            for run_id, ticket, duration, at in [
                ("before", 119, 3, -60), ("after", 120, 5, 60),
            ]
        ]
        for start, end in ((NOW, None), (None, NOW)):
            with self.subTest(start=start, end=end):
                result = stats.gate_cost_metrics(rows, start=start, end=end)
                self.assertEqual(set(result["by_ticket"]), {"119", "120"})
                self.assertEqual(result["by_ticket"]["119"]["total_wall_time_seconds"], 3)
                self.assertEqual(result["by_ticket"]["120"]["total_wall_time_seconds"], 5)
                self.assertEqual(result["by_host"]["tank"]["total_count"], 2)
                self.assertEqual(result["by_host"]["tank"]["total_wall_time_seconds"], 8)


class StatsCliOutputTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(self.root, "acme/widgets")
        self.cfg.factory.mkdir()
        self.journal = self.cfg.factory / "events.jsonl"
        self.rows = evidence()
        self.journal.write_text("".join(json.dumps(row) + "\n" for row in self.rows))

    def run_main(self, args: list[str]) -> str:
        output = io.StringIO()
        with mock.patch.object(stats, "resolve", return_value=self.cfg), \
             mock.patch.object(stats, "_now", return_value=NOW), \
             mock.patch.object(stats, "stuck_over_days", return_value=[]), \
             contextlib.redirect_stdout(output):
            self.assertEqual(stats.main(args), 0)
        return output.getvalue()

    def test_week_json_and_text_add_aggregates_without_changing_weekly_metrics(self) -> None:
        result = json.loads(self.run_main(["--week", "--json"]))

        self.assertEqual(result["merges"], 3)
        self.assertEqual(result["work_types"]["total"], 4)
        self.assertEqual(result["work_types"]["counts"]["unclassified"], 1)
        self.assertEqual(result["work_types"]["counts"]["unknown"], 1)
        self.assertEqual(result["gate_cost"]["by_ticket"]["1"]["total_count"], 2)
        self.assertEqual(result["gate_cost"]["by_host"]["idle"]["total_count"], 0)

        text = self.run_main(["--week"])
        self.assertIn("Work classes", text)
        self.assertIn("unclassified", text)
        self.assertIn("Gate cost by ticket", text)
        self.assertIn("Gate cost by host", text)
        ticket_line = next(line for line in text.splitlines() if line.strip().startswith("1 "))
        self.assertIn("50.0%", ticket_line)
        self.assertIn("28.6%", ticket_line)
        self.assertIn("idle", text)
        self.assertIn("unknown", text)

    def test_week_text_distinguishes_known_and_unknown_rerun_counts(self) -> None:
        rows = [
            {"event": "lifecycle", "gate_event": "gate-run", "run_id": f"known-{index}",
             "ticket": 61, "host": "tank", "tier": "attempt", "rerun": index > 0,
             "duration_seconds": 1, "at": stamp(-1)}
            for index in range(3)
        ]
        rows.append({"event": "attempt", "ticket": 62, "host": "legacy",
                     "attempt": 1, "gate": "PASS", "at": stamp(-1)})
        self.journal.write_text("".join(json.dumps(row) + "\n" for row in rows))

        text = self.run_main(["--week"])
        ticket_table = text.split("Gate cost by ticket\n", 1)[1].split("Gate cost by host\n", 1)[0]
        lines = [line.split() for line in ticket_table.splitlines() if line[:1].isdigit()]
        self.assertEqual(lines, [
            ["61", "3", "2", "3.0", "2.0", "66.7%", "66.7%"],
            ["62", "1", "unknown", "unknown", "unknown", "unknown", "unknown"],
        ])

    def test_default_json_remains_a_list_and_default_text_has_shared_tables(self) -> None:
        ticket_rows = [
            {
                "ticket": 1, "title": "fast work", "state": "merged", "attempts": 1,
                "review_rounds": 0, "merge_hours": 1.0, "llm_usage": {},
                "review_findings": [], "escalation_count": 0, "manager_failures": 0,
                "resolutions": [], "ready_for_human_minutes": 0.0, "requeue_count": 0,
            },
            {
                "ticket": 3, "title": "legacy work", "state": "merged", "attempts": 2,
                "review_rounds": 0, "merge_hours": 2.0, "llm_usage": {},
                "review_findings": [], "escalation_count": 0, "manager_failures": 0,
                "resolutions": [], "ready_for_human_minutes": 0.0, "requeue_count": 0,
            },
        ]

        def collect(*, progress: bool, journal_rows: list[dict]) -> list[dict]:
            del progress
            stats.enrich_ticket_rows(ticket_rows, journal_rows)
            return ticket_rows

        with mock.patch.object(stats, "collect_rows", side_effect=collect):
            result = json.loads(self.run_main(["--json", "--quiet"]))
        self.assertIsInstance(result, list)
        self.assertEqual(result[0]["work_type"], "speed")
        self.assertIsNone(result[1]["work_type"])
        self.assertIn("by_host", result[0]["gate_cost"])

        with mock.patch.object(stats, "collect_rows", side_effect=collect):
            text = self.run_main(["--quiet"])
        self.assertIn("Work classes", text)
        self.assertIn("Gate cost by ticket", text)
        self.assertIn("Gate cost by host", text)


if __name__ == "__main__":
    unittest.main()
