"""Scheduled-pass admission must happen before any Factory stage starts."""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import pass_guard

ROOT = Path(__file__).resolve().parents[1]


class PassGuardTest(unittest.TestCase):
    def test_repo_pause_skips_all_stages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            guard = state / "factory-guard"
            guard.mkdir(parents=True)
            (guard / "benito-app.pause").touch()
            # No repository/config exists: admission must return before any stage
            # could load config, contact GitHub or start a worker.
            result = subprocess.run(
                [sys.executable, "-m", "factory", "pass", "benito-app"],
                cwd=root,
                env={**os.environ, "PYTHONPATH": str(ROOT), "XDG_STATE_HOME": str(state)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("skip: paused", result.stdout)
            self.assertFalse((root / ".factory").exists())



class PassRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state" / "factory-guard"
        self.state.mkdir(parents=True)
        package = self.root / "shim" / "factory"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(f"__path__.append({str(ROOT / 'factory')!r})\n")
        (package / "__main__.py").write_text(
            "import json, os, sys\n"
            "if sys.argv[1] == 'pass':\n"
            " from factory.pass_guard import main\n"
            " raise SystemExit(main(sys.argv[2:]))\n"
            "command = sys.argv[1]\n"
            "with open(os.environ['CALLS'], 'a') as f: f.write(command + '\\n')\n"
            "print(command, flush=True)\n"
            "if os.environ.get('HOLD') == command: sys.stdin.readline()\n"
            "print(json.loads(os.environ.get('OUTPUT', '{}')).get(command, ''), flush=True)\n"
            "raise SystemExit(json.loads(os.environ.get('CODES', '{}')).get(command, 0))\n"
        )
        self.calls = self.root / "calls"
        self.env = {
            **os.environ, "HOME": str(self.root / "home"),
            "XDG_STATE_HOME": str(self.state.parent), "PYTHONPATH": str(package.parent),
            "CALLS": str(self.calls),
        }

    def command(self, repo: str = "benito-app", *arguments: str) -> list[str]:
        return [sys.executable, "-P", "-m", "factory", "pass", repo, *arguments]

    def run_pass(self, repo: str = "benito-app", *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.command(repo, *arguments), cwd=self.root, env=self.env,
            input="", capture_output=True, text=True, check=False, timeout=5,
        )

    def test_pause_metadata_and_host_pause_are_fail_safe(self) -> None:
        stamp = {"owner": "district", "reason": "engine upgrade", "created_at": "2026-12-10T16:00:00+00:00"}
        for name in ("benito-app.pause", "host.pause"):
            for content, unowned in (
                (json.dumps(stamp), False), ("", True), ("{", True),
                (json.dumps({k: v for k, v in stamp.items() if k != "owner"}), True),
                (json.dumps({**stamp, "created_at": "2026-12-10T16:00:00"}), True),
            ):
                with self.subTest(name=name, content=content):
                    flag = self.state / name
                    flag.write_text(content)
                    result = self.run_pass()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("skip: paused", result.stdout)
                    if unowned:
                        self.assertIn('"unowned": true', result.stdout)
                        self.assertIn('"mtime":', result.stdout)
                    else:
                        for value in stamp.values():
                            self.assertIn(value, result.stdout)
                    self.assertFalse(self.calls.exists())
                    flag.unlink()

    def test_other_repo_pause_does_not_block_and_watch_runs_after_failure(self) -> None:
        (self.state / "factory.pause").touch()
        self.env["CODES"] = json.dumps({"triage": 3, "dispatch": 7, "watch": 9})
        result = self.run_pass()
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["triage", "dispatch", "watch"])

    def test_provider_backoff_skips_and_expired_backoff_admits(self) -> None:
        backoff = self.state / "anthropic-backoff-until"
        backoff.write_text(str(int(time.time()) + 600))
        result = self.run_pass()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skip: provider backoff", result.stdout)
        self.assertFalse(self.calls.exists())
        backoff.write_text(str(int(time.time()) - 1))
        result = self.run_pass()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["triage", "dispatch", "watch"])

    def test_provider_limit_output_advances_shared_backoff(self) -> None:
        self.env["OUTPUT"] = json.dumps({"dispatch": "anthropic rate_limit_error: too many requests"})
        before = int(time.time())
        result = self.run_pass()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rate_limit_error", result.stdout)
        until = int((self.state / "anthropic-backoff-until").read_text())
        self.assertGreaterEqual(until, before + 3600)
        self.assertLessEqual(until, int(time.time()) + 3600)
        self.calls.unlink()
        result = self.run_pass("factory")
        self.assertIn("skip: provider backoff", result.stdout)
        self.assertFalse(self.calls.exists())

    def test_default_home_state_path_when_xdg_unset_or_empty(self) -> None:
        guard = Path(self.env["HOME"]) / ".local" / "state" / "factory-guard"
        guard.mkdir(parents=True)
        (guard / "host.pause").touch()
        for value in (None, ""):
            with self.subTest(value=value):
                if value is None:
                    self.env.pop("XDG_STATE_HOME", None)
                else:
                    self.env["XDG_STATE_HOME"] = value
                self.assertIn("skip: paused", self.run_pass().stdout)
                self.assertFalse(self.calls.exists())

    def test_drain_blocks_the_whole_pass(self) -> None:
        flag = self.state.parent / "district" / "drain"
        flag.parent.mkdir()
        flag.write_text(json.dumps({
            "reason": "engine upgrade",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }))
        result = self.run_pass()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped: district drain", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_peer_exclusion_is_symmetric_and_mid_pass_pause_does_not_interrupt(self) -> None:
        for first, second in (("factory", "benito-app"), ("benito-app", "factory")):
            with self.subTest(first=first), subprocess.Popen(
                self.command(first), cwd=self.root, env={**self.env, "HOLD": "triage"},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0], "stage never started")
                    self.assertEqual(proc.stdout.readline().strip(), "triage")
                    result = self.run_pass(second)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("skip: peer", result.stdout)
                    self.assertEqual(self.calls.read_text().splitlines(), ["triage"])
                    flag = self.state / f"{first}.pause"
                    flag.touch()
                    output, error = proc.communicate(input="\n", timeout=5)
                    self.assertEqual(proc.returncode, 0, output + error)
                    self.assertEqual(self.calls.read_text().splitlines(), ["triage", "dispatch", "watch"])
                    self.calls.unlink()
                    self.assertIn("skip: paused", self.run_pass(first).stdout)
                    self.assertFalse(self.calls.exists())
                    flag.unlink()
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=5)

    def test_auxiliary_commands_run_while_ticket_lock_is_held(self) -> None:
        with subprocess.Popen(
            self.command("factory"), cwd=self.root, env={**self.env, "HOLD": "triage"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 5)[0], "stage never started")
                self.assertEqual(proc.stdout.readline().strip(), "triage")
                for arguments in (("dispatch", "--land-only"), ("triage-probe",), ("eval", "--scheduled")):
                    with self.subTest(arguments=arguments):
                        result = self.run_pass("benito-app", *arguments)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertNotIn("skip:", result.stdout)
                self.assertEqual(
                    self.calls.read_text().splitlines(), ["triage", "dispatch", "triage-probe", "eval"],
                )
            finally:
                proc.communicate(input="\n", timeout=5)

    def test_ticket_pass_runs_while_auxiliary_command_is_in_flight(self) -> None:
        for arguments in (("dispatch", "--land-only"), ("triage-probe",), ("eval", "--scheduled")):
            with self.subTest(arguments=arguments), subprocess.Popen(
                self.command("factory", *arguments), cwd=self.root,
                env={**self.env, "HOLD": arguments[0]},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0], "stage never started")
                    self.assertEqual(proc.stdout.readline().strip(), arguments[0])
                    result = self.run_pass("benito-app")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(
                        self.calls.read_text().splitlines(), [arguments[0], "triage", "dispatch", "watch"],
                    )
                finally:
                    proc.communicate(input="\n", timeout=5)
                self.calls.unlink()

    def test_legacy_auxiliary_jobs_do_not_exclude_ticket_pass(self) -> None:
        listing = "\n".join(
            f"{os.getpid() + 1} 0 com.mikeroysoft.factory-benito-app-{suffix}"
            for suffix in ("land", "triage-probe", "eval", "dashboard")
        )
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard.subprocess, "run", return_value=mock.Mock(stdout=listing)), \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as run:
            self.assertEqual(pass_guard.main(["factory"]), 0)
        self.assertEqual([call.args[0] for call in run.call_args_list], [["triage"], ["dispatch"], ["watch"]])

    def test_auxiliary_commands_do_not_check_legacy_ticket_peers(self) -> None:
        for arguments in (("dispatch", "--land-only"), ("triage-probe",), ("eval", "--scheduled")):
            with self.subTest(arguments=arguments), mock.patch.dict(os.environ, self.env), \
                    mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                    mock.patch.object(pass_guard.drain, "main", return_value=0), \
                    mock.patch.object(pass_guard.subprocess, "run") as snapshot, \
                    mock.patch.object(pass_guard, "_run", return_value=(0, False)) as run:
                self.assertEqual(pass_guard.main(["factory", *arguments]), 0)
                snapshot.assert_not_called()
                self.assertEqual(run.call_args.args[0], list(arguments))

    def test_landing_and_auxiliary_commands_use_the_same_boundary(self) -> None:
        for arguments in (("dispatch", "--land-only"), ("triage-probe",), ("eval", "--scheduled")):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_pass("factory", *arguments).returncode, 0)
                self.assertEqual(self.calls.read_text().splitlines(), [arguments[0]])
                self.calls.unlink()
                (self.state / "host.pause").touch()
                self.assertIn("skip: paused", self.run_pass("factory", *arguments).stdout)
                self.assertFalse(self.calls.exists())
                (self.state / "host.pause").unlink()
                (self.state / "anthropic-backoff-until").write_text(str(int(time.time()) + 600))
                self.assertIn("skip: provider backoff", self.run_pass("factory", *arguments).stdout)
                self.assertFalse(self.calls.exists())
                (self.state / "anthropic-backoff-until").unlink()
                drain = self.state.parent / "district" / "drain"
                drain.parent.mkdir(exist_ok=True)
                drain.write_text(json.dumps({
                    "reason": "upgrade",
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                }))
                self.assertIn("skipped: district drain", self.run_pass("factory", *arguments).stderr)
                self.assertFalse(self.calls.exists())
                drain.unlink()

    def test_invalid_repository_or_command_never_runs_stages(self) -> None:
        for repo in ("../factory", "/", ".", "..", "two words"):
            with self.subTest(repo=repo):
                result = self.run_pass(repo)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("repo must be a repository basename", result.stderr)
        result = self.run_pass("factory", "watch")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("only dispatch, triage-probe or eval", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_malformed_backoff_and_state_io_errors_fail_without_stages(self) -> None:
        backoff = self.state / "anthropic-backoff-until"
        backoff.write_text("invalid")
        result = self.run_pass()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ERROR: invalid anthropic-backoff-until", result.stderr)
        backoff.unlink()
        backoff.mkdir()
        result = self.run_pass()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ERROR: pass guard:", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_launchctl_failure_fails_closed_before_stages(self) -> None:
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard.subprocess, "run",
                                  side_effect=subprocess.CalledProcessError(1, "launchctl")), \
                mock.patch.object(pass_guard, "_run") as run:
            self.assertEqual(pass_guard.main(["factory"]), 1)
        run.assert_not_called()

if __name__ == "__main__":
    unittest.main()
