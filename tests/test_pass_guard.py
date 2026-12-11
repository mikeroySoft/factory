"""Scheduled-pass admission must happen before any Factory stage starts."""
# The tests-first reproducer must stay byte-identical; its callback runs within
# each loop iteration, never after the captured variables change.
# ruff: noqa: B023
from __future__ import annotations

import fcntl
import io
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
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
        account = mock.Mock(pw_dir=str(self.root / "account"))
        account_patch = mock.patch("pwd.getpwuid", return_value=account)
        account_patch.start()
        self.addCleanup(account_patch.stop)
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
        bin_dir = package.parent / "bin"
        bin_dir.mkdir()
        launchctl = bin_dir / "launchctl"
        launchctl.write_text('#!/bin/sh\n[ "$*" = list ] || exit 97\n')
        launchctl.chmod(0o755)
        self.calls = self.root / "calls"
        self.env = {
            **os.environ, "HOME": str(self.root / "home"),
            "XDG_STATE_HOME": str(self.state.parent),
            "PYTHONPATH": os.pathsep.join((str(package.parent), str(ROOT))),
            "FACTORY_TEST_ACCOUNT_HOME": str(self.root / "account"),
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "CALLS": str(self.calls),
        }

    def command(self, repo: str = "benito-app", *arguments: str) -> list[str]:
        return [sys.executable, "-P", "-m", "factory", "pass", repo, *arguments]

    def run_pass(self, repo: str = "benito-app", *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.command(repo, *arguments), cwd=self.root, env=self.env,
            input="", capture_output=True, text=True, check=False, timeout=5,
        )

    def test_weekly_eval_catches_up_and_persists_across_processes(self) -> None:
        for _ in range(2):
            result = self.run_pass("factory", "eval", "--scheduled")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["eval"])
        self.assertEqual(self.run_pass("benito-app", "eval", "--scheduled").returncode, 0)
        self.assertEqual(self.run_pass("factory", "eval").returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["eval", "eval", "eval"])

    def test_weekly_eval_uses_local_monday_not_elapsed_seven_days(self) -> None:
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "datetime", wraps=datetime) as clock, \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
            for stamp, count in (
                ("2026-12-13T23:59:59", 1), ("2026-12-14T00:00:00", 2),
                ("2026-12-20T23:59:59", 2), ("2026-12-28T12:00:00", 3),
            ):
                clock.now.return_value = datetime.fromisoformat(stamp)
                self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
                self.assertEqual(stage.call_count, count)

    def test_weekly_eval_failed_and_limited_runs_remain_due(self) -> None:
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "_run", side_effect=[
                    (7, False), (0, True), (0, False), (0, False),
                ]) as stage:
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 7)
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            (self.state / "anthropic-backoff-until").unlink()
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            self.assertEqual(stage.call_count, 3)

    def test_weekly_eval_future_marker_does_not_suppress_current_week(self) -> None:
        stamp = self.state / "factory.eval-week"
        stamp.write_text("2026-12-21\n")
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "datetime", wraps=datetime) as clock, \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
            clock.now.return_value = datetime.fromisoformat("2026-12-14T12:00:00")
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            self.assertEqual(stamp.read_text(), "2026-12-14\n")
            self.assertEqual(stage.call_count, 1)

    def test_weekly_eval_signal_exit_remains_due_until_success(self) -> None:
        stamp = self.state / "factory.eval-week"
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "_run", side_effect=[
                    (-15, False), (0, False),
                ]) as stage:
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), -15)
            self.assertFalse(stamp.exists())
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            self.assertTrue(stamp.exists())
            self.assertEqual(stage.call_count, 2)

    def test_non_eval_scheduled_argument_does_not_hide_stage_errors(self) -> None:
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)):
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
        # The wrapper forwards stage options; only eval owns --scheduled. A bad
        # option on another stage must report that stage's error, not skip it.
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "_run", return_value=(2, False)):
            for command in ("dispatch", "triage-probe"):
                with self.subTest(command=command):
                    self.assertEqual(pass_guard.main(["factory", command, "--scheduled"]), 2)

    def test_weekly_eval_skipped_admission_remains_due(self) -> None:
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.drain, "main", side_effect=[1, 0, 0]), \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
            (self.state / "host.pause").touch()
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            (self.state / "host.pause").unlink()
            (self.state / "anthropic-backoff-until").write_text(str(int(time.time()) + 600))
            self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            (self.state / "anthropic-backoff-until").unlink()
            for _ in range(3):
                self.assertEqual(pass_guard.main(["factory", "eval", "--scheduled"]), 0)
            self.assertEqual(stage.call_count, 1)

    def test_weekly_lock_survives_wrapper_death_without_blocking_tickets(self) -> None:
        self.env["HOLD"] = "eval"
        wrapper = subprocess.Popen(
            self.command("factory", "eval", "--scheduled"), cwd=self.root, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: wrapper.poll() is None and wrapper.kill())
        self.assertTrue(select.select([wrapper.stdout], [], [], 3)[0])
        self.assertEqual(wrapper.stdout.readline().strip(), "eval")
        wrapper.kill()
        wrapper.wait(timeout=3)
        try:
            duplicate = self.run_pass("factory", "eval", "--scheduled")
            self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
            self.assertIn("skip:", duplicate.stdout)
            self.assertEqual(self.run_pass().returncode, 0)
            self.assertEqual(self.calls.read_text().splitlines(), ["eval", "triage", "dispatch", "watch"])
        finally:
            wrapper.stdin.close()
            wrapper.stdout.close()
            wrapper.stderr.close()

    def test_linux_ticket_never_resolves_macos_account_home(self) -> None:
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.sys, "platform", "linux"), \
                mock.patch.object(pass_guard.pwd, "getpwuid", side_effect=AssertionError("macOS only")), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
            self.assertEqual(pass_guard.main(["factory"]), 0)
            self.assertEqual(stage.call_count, 3)

    def test_admitted_stage_preserves_limit_seen_before_ordinary_output(self) -> None:
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                **self.env, "OUTPUT": json.dumps({"eval": "rate_limit_error\nordinary output"}),
        }), redirect_stdout(output):
            self.assertEqual(pass_guard._run(["eval"], None), (0, True))
        self.assertIn("rate_limit_error\nordinary output", output.getvalue())
        self.assertEqual(self.calls.read_text().splitlines(), ["eval"])

    def test_account_lock_contention_skips_promptly_without_stages(self) -> None:
        for darwin in (False, True):
            with self.subTest(darwin=darwin):
                guard = (self.root / "account" / ".local/state/factory-guard") if darwin else self.state
                guard.mkdir(parents=True, exist_ok=True)
                script = (
                    "import os\n"
                    "from types import SimpleNamespace\n"
                    "from factory import pass_guard\n"
                    f"pass_guard.platform_identity.darwin = lambda: {darwin!r}\n"
                    "pass_guard.pwd.getpwuid = lambda uid: SimpleNamespace("
                    "pw_dir=os.environ['FACTORY_TEST_ACCOUNT_HOME'])\n"
                    "raise SystemExit(pass_guard.main(['factory']))\n"
                )
                with (guard / "pass.lock").open("a+") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    result = subprocess.run(
                        [sys.executable, "-P", "-c", script], cwd=self.root, env=self.env,
                        input="", capture_output=True, text=True, check=False, timeout=1,
                    )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("skip: peer factory pass is running", result.stdout)
                self.assertFalse(self.calls.exists())

    def test_macos_child_uses_sandbox_while_operator_pass_holds_account_lock(self) -> None:
        operator = self.root / "operator"
        guard = operator / ".local/state/factory-guard"
        guard.mkdir(parents=True)
        sandbox = self.root / "child-account"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        launchctl = bin_dir / "launchctl"
        launchctl.write_text('#!/bin/sh\n[ "$*" = list ] || exit 97\n')
        launchctl.chmod(0o755)
        script = (
            "import os, pwd, runpy, sys\n"
            "account = pwd.getpwuid(os.getuid())\n"
            f"pwd.getpwuid = lambda uid: pwd.struct_passwd((*account[:5], {str(operator)!r}, *account[6:]))\n"
            f"runpy.run_path({str(ROOT / 'sitecustomize.py')!r})\n"
            "import factory.pass_guard\n"
            "sys.platform = 'darwin'\n"
            "sys.argv = ['factory', 'pass', 'benito-app']\n"
            "runpy.run_module('factory', run_name='__main__')\n"
        )
        with (guard / "pass.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(
                [sys.executable, "-P", "-c", script], cwd=self.root,
                env={**self.env, "FACTORY_TEST_ACCOUNT_HOME": str(sandbox),
                     "PATH": str(bin_dir) + os.pathsep + self.env["PATH"]},
                input="", capture_output=True, text=True, check=False, timeout=5,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("skip:", result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), ["triage", "dispatch", "watch"])
        self.assertTrue((sandbox / ".local/state/factory-guard/pass.lock").exists())
        self.assertEqual(list(guard.iterdir()), [guard / "pass.lock"])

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

    def test_macos_lock_winner_ignores_guarded_loser_still_in_launchctl(self) -> None:
        for winner, loser in (("factory", "benito-app"), ("benito-app", "factory")):
            with self.subTest(winner=winner):
                losing_output = io.StringIO()
                label = pass_guard.LAUNCHD_PREFIX + loser

                def launchctl(command, **kwargs):
                    if command == ["launchctl", "list"]:
                        # The loser fails flock but remains in launchd's snapshot
                        # while its process finishes exiting.
                        with redirect_stdout(losing_output):
                            self.assertEqual(pass_guard.main([loser]), 0)
                        return subprocess.CompletedProcess(command, 0, f"{os.getpid() + 1} 0 {label}\n")
                    self.assertEqual(command, ["launchctl", "print", f"gui/{os.getuid()}/{label}"])
                    return subprocess.CompletedProcess(command, 0, (
                        f"gui/{os.getuid()}/{label} = {{\n"
                        "\tstate = running\n\targuments = {\n"
                        f"\t\t{sys.executable}\n\t\t-P\n\t\t-m\n\t\tfactory\n\t\tpass\n\t\t{loser}\n"
                        "\t}\n}\n"
                    ))

                with mock.patch.dict(os.environ, self.env), \
                        mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                        mock.patch.object(pass_guard.drain, "main", return_value=0), \
                        mock.patch.object(pass_guard.subprocess, "run", side_effect=launchctl), \
                        mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
                    self.assertEqual(pass_guard.main([winner]), 0)
                self.assertIn("skip: peer factory pass is running", losing_output.getvalue())
                self.assertEqual(
                    [call.args[0] for call in stage.call_args_list],
                    [["triage"], ["dispatch"], ["watch"]],
                )

    def test_macos_different_job_state_roots_share_ticket_exclusion(self) -> None:
        for winner, loser in (("factory", "benito-app"), ("benito-app", "factory")):
            label = pass_guard.LAUNCHD_PREFIX + loser
            losing_output = io.StringIO()
            entered = False

            def stage(command, lock_fd):
                nonlocal entered
                if command == ["triage"] and not entered:
                    entered = True
                    with mock.patch.dict(os.environ, {
                        "XDG_STATE_HOME": str(self.root / loser / "state"),
                        "HOME": str(self.root / loser / "home"),
                    }), redirect_stdout(losing_output):
                        self.assertEqual(pass_guard.main([loser]), 0)
                return 0, False

            def launchctl(command, **kwargs):
                if command == ["launchctl", "list"]:
                    return subprocess.CompletedProcess(command, 0, f"{os.getpid() + 1} 0 {label}\n")
                return subprocess.CompletedProcess(command, 0, (
                    f"arguments = {{\n{sys.executable}\n-P\n-m\nfactory\npass\n{loser}\n}}\n"
                ))

            with self.subTest(winner=winner), mock.patch.dict(os.environ, self.env), \
                    mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                    mock.patch.object(pass_guard.drain, "main", return_value=0), \
                    mock.patch.object(pass_guard.subprocess, "run", side_effect=launchctl), \
                    mock.patch.object(pass_guard, "_run", side_effect=stage) as run:
                self.assertEqual(pass_guard.main([winner]), 0)
            self.assertIn("skip: peer factory pass is running", losing_output.getvalue())
            self.assertEqual([call.args[0] for call in run.call_args_list],
                             [["triage"], ["dispatch"], ["watch"]])

    def test_macos_legacy_argument_prefix_cannot_masquerade_as_guarded(self) -> None:
        label = pass_guard.LAUNCHD_PREFIX + "legacy"
        for arguments in (
            f"{sys.executable}\n-P\n-m\nfactory\npasq\nlegacy",
            f"{sys.executable}\n-P\n-m\nfactory\npass\n",
        ):
            with self.subTest(arguments=arguments), mock.patch.dict(os.environ, self.env), \
                    mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                    mock.patch.object(pass_guard.drain, "main", return_value=0), \
                    mock.patch.object(pass_guard.subprocess, "run", side_effect=[
                        subprocess.CompletedProcess([], 0, f"{os.getpid() + 1} 0 {label}\n"),
                        subprocess.CompletedProcess([], 0, f"arguments = {{\n{arguments}\n}}\n"),
                    ]), mock.patch.object(pass_guard, "_run") as stage, \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(pass_guard.main(["factory"]), 0)
                self.assertIn(f"skip: peer {label} is running", output.getvalue())
                stage.assert_not_called()

    def test_nonrunning_foreign_self_and_malformed_launchctl_rows_do_not_block(self) -> None:
        label = pass_guard.LAUNCHD_PREFIX + "legacy"
        listing = "\n".join((
            "PID Status Label", f"- 0 {label}", f"{os.getpid()} 0 {label}",
            f"{os.getpid() + 1} 0 com.other.job", "123 0",
            f"123 0 {label} extra",
        ))
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard.subprocess, "run", return_value=(
                    subprocess.CompletedProcess([], 0, listing)
                )) as launchctl, \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
            self.assertEqual(pass_guard.main(["factory"]), 0)
        self.assertEqual(launchctl.call_count, 1)
        self.assertEqual([call.args[0] for call in stage.call_args_list],
                         [["triage"], ["dispatch"], ["watch"]])

    def test_backoff_expires_at_the_recorded_second(self) -> None:
        (self.state / "anthropic-backoff-until").write_text("100")
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(pass_guard.sys, "platform", "linux"), \
                mock.patch.object(pass_guard.time, "time", return_value=100), \
                mock.patch.object(pass_guard.drain, "main", return_value=0), \
                mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
            self.assertEqual(pass_guard.main(["factory"]), 0)
        self.assertEqual([call.args[0] for call in stage.call_args_list],
                         [["triage"], ["dispatch"], ["watch"]])

    def test_first_pass_creates_missing_state_hierarchy(self) -> None:
        self.env["XDG_STATE_HOME"] = str(self.root / "missing" / "nested" / "state")
        result = self.run_pass()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["triage", "dispatch", "watch"])

    def test_macos_loaded_guarded_peers_admit_but_legacy_or_unknown_peers_block(self) -> None:
        for repo, peer in (("factory", "benito-app"), ("benito-app", "factory")):
            label = pass_guard.LAUNCHD_PREFIX + peer
            for arguments, guarded in (
                (f"{sys.executable}\n-P\n-m\nfactory\npass\n{peer}", True),
                ("/bin/bash\n-c\nfactory triage; factory dispatch; factory watch", False),
                (f"{sys.executable}\n-P\n-m\nfactory\npass\nwrong-repo", False),
                (f"{sys.executable}\n-m\nfactory\npass\n{peer}", False),
                ("", False),
            ):
                with self.subTest(repo=repo, arguments=arguments), \
                        mock.patch.dict(os.environ, self.env), \
                        mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                        mock.patch.object(pass_guard.drain, "main", return_value=0), \
                        mock.patch.object(pass_guard.subprocess, "run", side_effect=[
                            subprocess.CompletedProcess([], 0, f"{os.getpid() + 1} 0 {label}\n"),
                            subprocess.CompletedProcess([], 0, f"arguments = {{\n{arguments}\n}}\n"),
                        ]) as launchctl, \
                        mock.patch.object(pass_guard, "_run", return_value=(0, False)) as stage, \
                        redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(pass_guard.main([repo]), 0)
                    self.assertEqual(launchctl.call_args_list, [
                        mock.call(["launchctl", "list"], capture_output=True, text=True, check=True),
                        mock.call(
                            ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                            capture_output=True, text=True, check=True,
                        ),
                    ])
                    if guarded:
                        self.assertEqual(
                            [call.args[0] for call in stage.call_args_list],
                            [["triage"], ["dispatch"], ["watch"]],
                        )
                        self.assertNotIn("skip:", output.getvalue())
                    else:
                        self.assertIn(f"skip: peer {label} is running", output.getvalue())
                        stage.assert_not_called()

    def test_macos_legacy_peer_still_blocks_after_guarded_peer(self) -> None:
        guarded = pass_guard.LAUNCHD_PREFIX + "benito-app"
        legacy = pass_guard.LAUNCHD_PREFIX + "legacy"
        for arguments in (
            "/bin/bash\n-c\nfactory triage; factory dispatch; factory watch",
            "/bin/bash\n-c\n-P\n-m\nfactory\npass\nlegacy",
            f"{sys.executable}\n-P\n-m\nfactory\npass\nwrong-repo",
            "",
        ):
            with self.subTest(arguments=arguments), mock.patch.dict(os.environ, self.env), \
                    mock.patch.object(pass_guard.sys, "platform", "darwin"), \
                    mock.patch.object(pass_guard.drain, "main", return_value=0), \
                    mock.patch.object(pass_guard.subprocess, "run", side_effect=[
                        subprocess.CompletedProcess([], 0, (
                            f"{os.getpid() + 1} 0 {guarded}\n{os.getpid() + 2} 0 {legacy}\n"
                        )),
                        subprocess.CompletedProcess([], 0, (
                            f"arguments = {{\n{sys.executable}\n-P\n-m\nfactory\npass\nbenito-app\n}}\n"
                        )),
                        subprocess.CompletedProcess([], 0, f"arguments = {{\n{arguments}\n}}\n"),
                    ]), mock.patch.object(pass_guard, "_run") as stage, \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(pass_guard.main(["factory"]), 0)
                self.assertIn(f"skip: peer {legacy} is running", output.getvalue())
                stage.assert_not_called()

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
