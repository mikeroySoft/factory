"""Exact profiler deltas and zero-operation summaries are an operator contract."""
from __future__ import annotations

import contextlib
import io
import json
import os
import resource
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from factory import pass_profile


class IdleProfileMathTest(unittest.TestCase):
    def test_stage_and_operation_costs_use_elapsed_user_plus_system_cpu(self) -> None:
        usages = [SimpleNamespace(ru_utime=user, ru_stime=system) for user, system in (
            (11, 2), (17, 3),  # stage starts: self 13, children 20
            (23, 5), (31, 7),  # gh starts: self 28, children 38
            (41, 11), (43, 13),  # gh ends: self 52, children 56
            (59, 17), (61, 19),  # stage ends: self 76, children 80
        )]
        output = io.StringIO()
        with (
            patch.object(pass_profile.resource, "getrusage", side_effect=usages) as usage,
            patch.object(pass_profile.time, "perf_counter", side_effect=[100.25, 110.5, 117.75, 149.5]),
            contextlib.redirect_stderr(output),
            pass_profile.stage("dispatch", detailed=True),
            pass_profile.gh_call(),
        ):
            pass
        summary = json.loads(output.getvalue().removeprefix("[pass-profile] "))
        self.assertEqual(summary, {
            "stage": "dispatch", "wall_seconds": 49.25, "self_cpu_seconds": 63,
            "child_cpu_seconds": 60, "total_cpu_seconds": 123,
            "gh": {"count": 1, "wall_seconds": 7.25, "self_cpu_seconds": 24,
                   "child_cpu_seconds": 18, "total_cpu_seconds": 42},
            "journal": {"count": 0, "wall_seconds": 0.0, "self_cpu_seconds": 0.0,
                        "child_cpu_seconds": 0.0, "total_cpu_seconds": 0.0},
        })
        self.assertEqual([call.args[0] for call in usage.call_args_list],
                         [resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN] * 4)
        self.assertEqual(pass_profile.take_last(), summary)
        self.assertIsNone(pass_profile.take_last())

    def test_repeated_operations_accumulate_and_empty_stage_stays_zero(self) -> None:
        with (
            patch.object(pass_profile, "_cpu", side_effect=[
                1, 2, 3, 5, 10, 16, 12, 18, 17, 25, 30, 40,
            ]),
            patch.object(pass_profile.time, "perf_counter", side_effect=[2, 3, 7, 8, 14, 20]),
            pass_profile.stage("triage", detailed=True, emit=False),
        ):
            with pass_profile.journal_read():
                pass
            with pass_profile.journal_read():
                pass
        summary = pass_profile.take_last()
        self.assertEqual(summary["journal"], {
            "count": 2, "wall_seconds": 10, "self_cpu_seconds": 12,
            "child_cpu_seconds": 18, "total_cpu_seconds": 30,
        })
        self.assertEqual(summary["gh"], {
            "count": 0, "wall_seconds": 0, "self_cpu_seconds": 0,
            "child_cpu_seconds": 0, "total_cpu_seconds": 0,
        })
        self.assertEqual(
            [summary[key] for key in ("wall_seconds", "self_cpu_seconds",
                                     "child_cpu_seconds", "total_cpu_seconds")],
            [18, 29, 38, 67],
        )
        with pass_profile.stage("watch", detailed=True, emit=False):
            pass
        summary = pass_profile.take_last()
        for operation in ("gh", "journal"):
            self.assertEqual(summary[operation], {
                "count": 0, "wall_seconds": 0, "self_cpu_seconds": 0,
                "child_cpu_seconds": 0, "total_cpu_seconds": 0,
            })

    def test_opt_out_keeps_stage_summary_but_omits_operation_counters(self) -> None:
        for value in ("", "0", "false", "no", "FALSE", "NO"):
            with self.subTest(value=value), patch.dict(os.environ, {"FACTORY_PASS_PROFILE": value}):
                with pass_profile.stage("triage", emit=False), \
                        pass_profile.gh_call(), pass_profile.journal_read():
                    pass
                self.assertEqual(set(pass_profile.take_last()), {
                    "stage", "wall_seconds", "self_cpu_seconds", "child_cpu_seconds", "total_cpu_seconds",
                })


if __name__ == "__main__":
    unittest.main()
