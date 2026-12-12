"""Storage gate boundaries preserve exit codes, payloads and product failures."""
from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from enum import IntEnum
from pathlib import Path
from unittest import mock

from factory import config, gate, lifecycle, mutation_scope, runner


class StorageErrno(IntEnum):
    FULL = errno.ENOSPC


class StorageGateEdgesTest(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.report = self.root / "reports" / "gate.md"
        self.report.parent.mkdir()
        self.cfg = config.Config(self.root, "acme/widgets", leak_pattern=None)
        for name in ("cfg", "GPU_LOCK", "LEAK_RE", "GPU_CHECKS", "CHECK_TIMEOUT"):
            stack.enter_context(mock.patch.object(gate, name, getattr(gate, name, None), create=True))
        gate.configure(self.cfg)
        stack.enter_context(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        stack.enter_context(mock.patch.object(gate.config, "load", return_value=self.cfg))
        stack.enter_context(mock.patch.object(gate, "toolchain", return_value={
            "rocm": "unavailable", "kernel": "test", "amdgpu": "unavailable",
        }))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def invoke(self, *args):
        self.output.seek(0)
        self.output.truncate()
        return gate.main(["--report", str(self.report), *args])

    def exits(self, stage):
        return [row for row in lifecycle.read_events(self.cfg.factory / "events.jsonl")
                if row.get("stage") == stage and row.get("kind") == "exit"]

    def test_timed_exit_75_is_distinct_from_neighboring_exit_codes(self):
        for code in (0, 74, 75, 76):
            with self.subTest(code=code):
                command = [sys.executable, "-c", f"print('producer unavailable'); raise SystemExit({code})"]
                if code == 75:
                    with self.assertRaises(runner.RunnerStorageLow) as caught:
                        gate.timed(command)
                    self.assertEqual(str(caught.exception), "producer unavailable\n")
                else:
                    result = gate.timed(command)
                    self.assertEqual(result.returncode, code)
                    self.assertEqual(result.stdout, "producer unavailable\n")

    def test_timed_uses_full_exit_75_payload_but_only_matched_diagnostic_otherwise(self):
        diagnostic = "fatal: cannot create file: No space left on device"
        payload = f"producer context\n{diagnostic}\nproducer trailer\n"
        for code in (0, 1, 74, 75, 76):
            with self.subTest(code=code), lifecycle.scope(
                self.cfg.factory / "events.jsonl", "gate-check",
            ) as execution:
                command = [sys.executable, "-c", f"print({payload!r}, end=''); raise SystemExit({code})"]
                if not code:
                    result = gate.timed(command)
                    self.assertEqual(result.stdout, payload)
                    self.assertEqual(execution.outcome, "completed")
                else:
                    with self.assertRaises(runner.RunnerStorageLow) as caught:
                        gate.timed(command)
                    self.assertEqual(str(caught.exception), payload if code == 75 else diagnostic)
                    self.assertEqual((execution.outcome, execution.reason), ("unknown", "runner_storage_low"))
        self.assertTrue(all(row["reason"] == "runner_storage_low"
                            for row in self.exits("gate-check")[1:]))

    def test_provision_timeout_uses_drained_or_retained_storage_output(self):
        diagnostic = "OSError: [Errno 28] No space left on device"
        for drained, retained in ((diagnostic, ""), ("", diagnostic.encode())):
            with self.subTest(drained=drained):
                process = mock.Mock(pid=123)
                process.communicate.side_effect = [
                    subprocess.TimeoutExpired(["uv"], 1, output=retained), (drained, None),
                ]
                with mock.patch.object(gate.subprocess, "Popen", return_value=process), \
                        mock.patch.object(gate.os, "killpg"), \
                        self.assertRaises(runner.RunnerStorageLow) as caught:
                    gate._provision_trusted_uv_environment("uv", [], self.root, self.root / "env")
                self.assertEqual(str(caught.exception), diagnostic)

    def test_provision_success_does_not_promote_expected_storage_output(self):
        diagnostic = "OSError: [Errno 28] No space left on device"
        for code in (0, 1):
            with self.subTest(code=code):
                process = mock.Mock(returncode=code)
                process.communicate.return_value = (diagnostic, None)
                with mock.patch.object(gate.subprocess, "Popen", return_value=process):
                    if code:
                        with self.assertRaises(runner.RunnerStorageLow) as caught:
                            gate._provision_trusted_uv_environment("uv", [], self.root, self.root / "env")
                        self.assertEqual(str(caught.exception), diagnostic)
                    else:
                        gate._provision_trusted_uv_environment("uv", [], self.root, self.root / "env")

    def test_provision_nonstorage_timeout_keeps_scope_error(self):
        process = mock.Mock(pid=123)
        process.communicate.side_effect = [subprocess.TimeoutExpired(["uv"], 1), ("resolver busy", None)]
        with mock.patch.object(gate.subprocess, "Popen", return_value=process), \
                mock.patch.object(gate.os, "killpg"), \
                self.assertRaisesRegex(mutation_scope.ScopeError, "provisioning timed out"):
            gate._provision_trusted_uv_environment("uv", [], self.root, self.root / "env")

    def test_early_gate_storage_marks_lifecycle_and_writes_nested_report(self):
        for number in (errno.ENOSPC, StorageErrno.FULL):
            with self.subTest(number=number):
                error = OSError(number, "allocation failed")
                with mock.patch.object(gate, "execute", side_effect=error):
                    self.assertEqual(self.invoke(), 75)
                self.assertIn("- infrastructure: INFRA (runner_storage_low)", self.report.read_text())
                terminal = self.exits("gate")[-1]
                self.assertEqual((terminal["outcome"], terminal["reason"]), ("unknown", "runner_storage_low"))

    def test_nonstorage_gate_errors_are_not_infrastructure(self):
        for number in (errno.EIO, errno.ENOSPC - 1, errno.ENOSPC + 1):
            with self.subTest(number=number):
                error = OSError(number, "not storage exhaustion")
                with mock.patch.object(gate, "execute", side_effect=error), \
                        self.assertRaises(OSError) as caught:
                    self.invoke()
                self.assertIs(caught.exception, error)
                self.assertFalse(self.report.exists())
                self.assertNotEqual(self.exits("gate")[-1].get("reason"), "runner_storage_low")

    def test_gate_startup_does_not_swallow_unrelated_oserrors(self):
        for number in (errno.ENOSPC, StorageErrno.FULL, errno.EIO, errno.ENOSPC + 1):
            with self.subTest(number=number):
                error = OSError(number, "scratch root unavailable")
                with mock.patch.object(gate.runner, "temp_root", side_effect=error):
                    if number == errno.ENOSPC:
                        self.assertEqual(self.invoke(), 75)
                        self.assertIn("runner_storage_low", self.report.read_text())
                    else:
                        with self.assertRaises(OSError) as caught:
                            self.invoke()
                        self.assertIs(caught.exception, error)

    def test_infrastructure_report_write_only_tolerates_enospc(self):
        for number in (errno.ENOSPC, StorageErrno.FULL, errno.EIO, errno.ENOSPC - 1, errno.ENOSPC + 1):
            with self.subTest(number=number):
                write_error = OSError(number, "report write failed")
                with mock.patch.object(gate, "execute", side_effect=runner.RunnerStorageLow("allocation failed")), \
                        mock.patch.object(Path, "write_text", side_effect=write_error):
                    if number == errno.ENOSPC:
                        self.assertEqual(self.invoke(), 75)
                    else:
                        with self.assertRaises(OSError) as caught:
                            self.invoke()
                        self.assertIs(caught.exception, write_error)

    def test_check_storage_stops_later_commands_and_keeps_infra_summary(self):
        self.cfg.checks = [config.Check("allocate", ["allocate"]), config.Check("later", ["later"])]
        for number in (errno.ENOSPC, StorageErrno.FULL):
            with self.subTest(number=number), \
                    mock.patch.object(gate, "timed", return_value=subprocess.CompletedProcess([], 0, "head", "")), \
                    mock.patch.object(gate, "check_protected_paths", return_value=(True, "", "")), \
                    mock.patch.object(gate, "check_conflict_markers", return_value=(True, "")), \
                    mock.patch.object(gate, "run", side_effect=[OSError(number, "cannot allocate"), (False, "later failure")]) as run:
                self.assertEqual(self.invoke(), 75)
                self.assertEqual(run.call_count, 1)
                report = self.report.read_text()
                self.assertIn("gate INFRA: runner_storage_low\n", self.output.getvalue())
                self.assertIn("- allocate: INFRA (runner_storage_low)", report)
                self.assertIn("cannot allocate", report)
                self.assertNotIn("- later:", report)
                self.assertEqual((self.exits("gate")[-1]["outcome"], self.exits("gate")[-1]["reason"]),
                                 ("unknown", "runner_storage_low"))

    def test_check_nonstorage_errors_escape_instead_of_becoming_infrastructure(self):
        self.cfg.checks = [config.Check("allocate", ["allocate"])]
        for number in (errno.EIO, errno.ENOSPC + 1):
            with self.subTest(number=number), \
                    mock.patch.object(gate, "timed", return_value=subprocess.CompletedProcess([], 0, "head", "")), \
                    mock.patch.object(gate, "check_protected_paths", return_value=(True, "", "")), \
                    mock.patch.object(gate, "check_conflict_markers", return_value=(True, "")), \
                    mock.patch.object(gate, "run", side_effect=OSError(number, "not full")), \
                    self.assertRaises(OSError) as caught:
                self.invoke()
            self.assertEqual(caught.exception.errno, number)
            self.assertFalse(self.report.exists())

    def test_pr_report_keeps_passing_findings_and_failure_output(self):
        self.cfg.checks = [config.Check("allocation-audit", ["audit"], when="pr")]
        for passed, output in ((True, "review finding\n"), (True, ""), (False, "product broke\n")):
            with self.subTest(passed=passed, output=output), \
                    mock.patch.object(gate, "run", return_value=(passed, output)):
                self.assertEqual(self.invoke("--tier", json.loads('"pr"')), 0 if passed else 1)
                self.assertIn("gate PASS\n" if passed else "gate FAIL: allocation-audit\n",
                              self.output.getvalue())
                report = self.report.read_text()
                self.assertIn(f"- allocation-audit: {'PASS' if passed else 'FAIL'}", report)
                if output:
                    self.assertIn(output, report)
                    self.assertIn("## allocation-audit " + ("output" if passed else "failure"), report)
                else:
                    self.assertNotIn("## allocation-audit", report)

    def test_pr_proof_preserves_value_equal_status_and_findings(self):
        self.cfg.checks = [config.Check(
            "mutation", ["mutation"], when="pr", proof=config.MUTATION_PROOF,
        )]
        for status in ("PASS", "FAIL"):
            passed = status == "PASS"
            binding = " bound-head" if passed else ""
            with self.subTest(status=status), mock.patch.object(gate, "run_mutation_proof", return_value=(
                passed, "audit finding\nmutation proof: exact-head completion",
                json.loads(json.dumps(status)), binding,
            )):
                self.assertEqual(self.invoke("--tier", json.loads('"pr"'), "--mutation-proof"),
                                 0 if passed else 1)
                report = self.report.read_text()
                self.assertIn(f"Mutation proof: mutation {status}{binding}", report)
                self.assertIn("## mutation " + ("output" if passed else "failure")
                              + "\n```\naudit finding\n```", report)
                self.assertIn("mutation proof: exact-head completion", report)
                self.assertIn("gate PASS\n" if passed else "gate FAIL: mutation\n", self.output.getvalue())

    def test_passing_non_pr_output_is_not_reported_as_findings(self):
        for tier in ("attempt", "release"):
            self.cfg.checks = [config.Check("audit", ["audit"], when=tier)]
            with self.subTest(tier=tier), \
                    mock.patch.object(gate, "timed", return_value=subprocess.CompletedProcess([], 0, "head", "")), \
                    mock.patch.object(gate, "check_protected_paths", return_value=(True, "", "")), \
                    mock.patch.object(gate, "check_conflict_markers", return_value=(True, "")), \
                    mock.patch.object(gate, "run", return_value=(True, "successful audit\n")):
                self.assertEqual(self.invoke("--tier", tier), 0)
                self.assertIn("- audit: PASS", self.report.read_text())
                self.assertNotIn("successful audit", self.report.read_text())
                self.assertIn("gate PASS\n", self.output.getvalue())

    def test_pr_skipped_mutation_payload_is_not_a_passing_finding(self):
        self.cfg.checks = [config.Check("mutation", ["mutation"], when="pr")]
        with mock.patch.object(gate, "run", return_value=(True, "no mutable files\n")):
            self.assertEqual(self.invoke("--tier", "pr", "--blocking-mutation"), 0)
        report = self.report.read_text()
        self.assertIn("- mutation: SKIP (no changed factory code)", report)
        self.assertNotIn("## mutation output", report)

    def test_infrastructure_report_creates_missing_ancestors(self):
        self.report = self.root / "missing" / "ancestors" / "gate.md"
        with mock.patch.object(gate, "execute", side_effect=runner.RunnerStorageLow("allocation failed")):
            self.assertEqual(self.invoke(), 75)
        self.assertIn("runner_storage_low", self.report.read_text())
        self.assertIn("gate INFRA: runner_storage_low\n", self.output.getvalue())

    def test_timeout_prefers_drained_output_and_falls_back_only_when_empty(self):
        diagnostic = "OSError: [Errno 28] No space left on device"
        for drained, retained, storage in (
            (diagnostic, "obsolete output", True),
            ("", diagnostic, True),
            ("ordinary failure", diagnostic, False),
        ):
            with self.subTest(drained=drained, retained=retained):
                process = mock.Mock(pid=123, returncode=-9)
                process.communicate.side_effect = [
                    subprocess.TimeoutExpired(["check"], 1, output=retained), (drained, None),
                ]
                with mock.patch.object(gate.subprocess, "Popen", return_value=process), \
                        mock.patch.object(gate.os, "killpg"):
                    if storage:
                        with self.assertRaises(runner.RunnerStorageLow) as caught:
                            gate.timed(["check"])
                        self.assertEqual(str(caught.exception), diagnostic)
                    else:
                        result = gate.timed(["check"])
                        self.assertEqual(result.returncode, 124)
                        self.assertIn(drained, result.stdout)
                        self.assertNotIn(diagnostic, result.stdout)

    def test_check_storage_reason_from_lifecycle_payload_keeps_infrastructure_exit(self):
        self.cfg.checks = [config.Check("allocation-audit", ["audit"], when="pr")]

        def check(*args):
            execution = lifecycle.current()
            payload = json.loads('{"outcome":"unknown","reason":"runner_storage_low"}')
            execution.outcome, execution.reason = payload["outcome"], payload["reason"]
            return False, "allocation audit could not complete"

        with mock.patch.object(gate, "run", side_effect=check):
            self.assertEqual(self.invoke("--tier", "pr"), 75)
        self.assertIn("gate INFRA: runner_storage_low\n", self.output.getvalue())
        self.assertIn("allocation audit could not complete", self.report.read_text())
        self.assertEqual(
            (self.exits("gate")[-1]["outcome"], self.exits("gate")[-1]["reason"]),
            ("unknown", "runner_storage_low"),
        )

    def test_report_inclusion_for_real_check_exit_codes_across_tiers(self):
        timed = gate.timed

        def local_command(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 0, "local-head\n", "")
            return timed(cmd, *args, **kwargs)

        for tier in ("attempt", "pr", "release"):
            for code, status in ((0, "PASS"), (1, "FAIL"), (75, "INFRA (runner_storage_low)")):
                diagnostic = f"{tier} audit diagnostic for exit {code}"
                self.cfg.checks = [config.Check(
                    "audit", [sys.executable, "-c",
                              f"print({diagnostic!r}); raise SystemExit({code})"],
                    when=tier,
                )]
                with self.subTest(tier=tier, code=code), \
                        mock.patch.object(gate, "timed", side_effect=local_command), \
                        mock.patch.object(gate, "check_protected_paths", return_value=(True, "", "")), \
                        mock.patch.object(gate, "check_conflict_markers", return_value=(True, "")):
                    self.assertEqual(self.invoke("--tier", tier), code)
                report = self.report.read_text()
                self.assertIn(f"- audit: {status}\n", report)
                if code or tier == "pr":
                    heading = "failure" if code == 1 else "output"
                    self.assertIn(f"## audit {heading}\n```\n{diagnostic}\n```", report)
                else:
                    self.assertNotIn("## audit ", report)
                    self.assertNotIn(diagnostic, report)
