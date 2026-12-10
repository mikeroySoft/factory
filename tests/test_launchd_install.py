"""Portable launchd rendering, guarded execution, and non-destructive installation."""
from __future__ import annotations

import fcntl
import io
import os
import plistlib
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from factory import config, onboard, pass_guard

ROOT = Path(__file__).resolve().parents[1]


class LaunchdInstallTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / 'repo space & quote"'
        self.root.mkdir()
        self.directory = self.home / "Library" / "LaunchAgents"
        self.directory.mkdir(parents=True)
        self.cfg = config.Config(self.root, "acme/benito-app", signoff=False)
        self.cfg.install = {
            "every": "10min", "dashboard": False, "host": "127.0.0.1", "env": {},
        }
        self.prefix = "com.mikeroysoft.factory-benito-app"
        self.states: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.env = {"XDG_STATE_HOME": str(self.home / "state")}

    def command(self, cmd: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(cmd)
        self.assertEqual(cmd[0], "launchctl")
        if cmd[1] == "print":
            label = cmd[2].rsplit("/", 1)[-1]
            state = self.states.get(label)
            return subprocess.CompletedProcess(cmd, 113 if state is None else 0, state or "", "")
        self.assertIn(cmd[1], ("bootout", "bootstrap", "enable"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def install(self, *arguments: str) -> str:
        output = io.StringIO()
        with patch.object(onboard.sys, "platform", "darwin"), \
                patch.object(onboard.config, "load", return_value=self.cfg), \
                patch.object(onboard.Path, "home", return_value=self.home), \
                patch.object(onboard, "sh", side_effect=self.command), \
                patch.object(onboard.shutil, "which", return_value="/bin/launchctl"), \
                patch.object(onboard, "interpreter_probe", return_value=(True, "installed")), \
                patch.dict(os.environ, self.env), redirect_stdout(output):
            self.assertEqual(onboard.install(list(arguments)), 0)
        return output.getvalue()

    def test_all_scheduled_jobs_use_versioned_wrapper_and_literal_arguments(self) -> None:
        self.cfg.triage_service = "model.service"
        self.cfg.eval_schedule = True
        self.cfg.eval_profile = 'profile space & "quote"'
        self.cfg.install.update({
            "python": str(self.home / 'python space & "quote"'),
            "env": {"POLICY": 'two words & "quotes"'},
            "dispatch_env": {"GH_CONFIG_DIR": "/dispatch identity"},
        })
        jobs = onboard.launchd_units(self.cfg, "15min", "127.0.0.1")
        self.assertEqual(len(jobs), 5)
        for name, body in jobs.items():
            with self.subTest(name=name):
                job = plistlib.loads(body.encode())
                self.assertEqual(job["WorkingDirectory"], str(self.root))
                self.assertEqual(job["ProgramArguments"][:4], [
                    self.cfg.install["python"], "-P", "-m", "factory",
                ])
                self.assertEqual(job["EnvironmentVariables"]["POLICY"], 'two words & "quotes"')
                self.assertIn(str(self.root / ".factory" / "logs"), job["StandardOutPath"])
                if name.endswith("-dashboard.plist"):
                    self.assertEqual(job["ProgramArguments"][4], "dashboard")
                    self.assertTrue(job["KeepAlive"])
                    self.assertNotIn("GH_CONFIG_DIR", job["EnvironmentVariables"])
                else:
                    self.assertEqual(job["ProgramArguments"][4:6], ["pass", "benito-app"])
                    self.assertFalse(job["RunAtLoad"])
        dispatcher = plistlib.loads(jobs[f"{self.prefix}.plist"].encode())
        self.assertEqual(dispatcher["StartInterval"], 900)
        self.assertEqual(dispatcher["EnvironmentVariables"]["GH_CONFIG_DIR"], "/dispatch identity")
        land = plistlib.loads(jobs[f"{self.prefix}-land.plist"].encode())
        self.assertEqual(land["StartInterval"], 120)
        self.assertEqual(land["ProgramArguments"][6:], ["dispatch", "--land-only"])
        evaluation = plistlib.loads(jobs[f"{self.prefix}-eval.plist"].encode())
        self.assertEqual(evaluation["ProgramArguments"][6:], [
            "eval", "--profile", self.cfg.eval_profile, "--scheduled",
        ])

    def test_print_is_read_only_and_rendered_job_obeys_pause(self) -> None:
        output = self.install("--print")
        self.assertIn(f"# {self.prefix}.plist", output)
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.directory.iterdir()), [])
        job = plistlib.loads(onboard.launchd_units(self.cfg, "600", "127.0.0.1")[f"{self.prefix}.plist"].encode())
        state = Path(self.env["XDG_STATE_HOME"]) / "factory-guard"
        state.mkdir(parents=True)
        (state / "benito-app.pause").touch()
        result = subprocess.run(
            job["ProgramArguments"], cwd=job["WorkingDirectory"],
            env={**os.environ, **job["EnvironmentVariables"], **self.env, "PYTHONPATH": str(ROOT)},
            capture_output=True, text=True, check=False, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("skip: paused", result.stdout)
        self.assertFalse((self.root / ".factory").exists())

    def test_fresh_install_loads_pass_and_landing_without_shell(self) -> None:
        self.install()
        files = sorted(self.directory.glob("*.plist"))
        self.assertEqual(len(files), 2)
        self.assertEqual(sum(cmd[1] == "bootstrap" for cmd in self.calls), 2)
        self.assertFalse(any(cmd[1] in ("disable", "bootout") for cmd in self.calls))
        self.assertTrue((self.root / ".factory" / "logs").is_dir())
        for path in files:
            self.assertNotIn("/bin/bash", plistlib.loads(path.read_bytes())["ProgramArguments"])

    def test_reinstall_preserves_unloaded_jobs_and_pause_files(self) -> None:
        self.install()
        self.calls.clear()
        state = Path(self.env["XDG_STATE_HOME"]) / "factory-guard"
        state.mkdir(parents=True, exist_ok=True)
        flag = state / "host.pause"
        stamp = '{"owner":"district","reason":"install","created_at":"2026-12-10T16:00:00Z"}'
        flag.write_text(stamp)
        output = self.install()
        self.assertIn("left unloaded", output)
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))
        self.assertEqual(flag.read_text(), stamp)
        self.calls.clear()
        self.install("--enable")
        self.assertEqual(sum(cmd[1] == "bootstrap" for cmd in self.calls), 2)
        self.assertEqual(flag.read_text(), stamp)

    def test_running_legacy_job_refuses_upgrade_before_writing_or_unloading(self) -> None:
        old = self.directory / f"{self.prefix}.plist"
        old.write_text("legacy shell job")
        self.states[self.prefix] = "state = running\npid = 123\n"
        with self.assertRaisesRegex(config.ConfigError, "is running"):
            self.install()
        self.assertEqual(old.read_text(), "legacy shell job")
        self.assertEqual(len(list(self.directory.iterdir())), 1)
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_idle_job_is_migrated_and_unchanged_loaded_job_is_left_alone(self) -> None:
        old = self.directory / f"{self.prefix}.plist"
        old.write_text("legacy shell job")
        self.states[self.prefix] = "state = not running\n"
        self.install()
        self.assertEqual(sum(cmd[1] == "bootout" for cmd in self.calls), 1)
        self.assertIn("pass", plistlib.loads(old.read_bytes())["ProgramArguments"])
        self.states[f"{self.prefix}-land"] = "state = not running\n"
        self.calls.clear()
        self.install()
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_newly_running_job_is_not_unloaded(self) -> None:
        (self.directory / f"{self.prefix}.plist").write_text("legacy shell job")
        self.states[self.prefix] = "state = not running\n"
        original = self.command
        seen = 0

        def command(cmd):
            nonlocal seen
            if cmd[1] == "print" and cmd[-1].endswith("/" + self.prefix):
                seen += 1
                if seen == 2:
                    self.states[self.prefix] = "state = running\n"
            return original(cmd)

        with patch.object(self, "command", side_effect=command), \
                self.assertRaisesRegex(config.ConfigError, "not confirmed idle"):
            self.install()
        self.assertFalse(any(cmd[1] == "bootout" for cmd in self.calls))

    def test_install_cannot_reload_while_a_wrapped_pass_holds_the_host_lock(self) -> None:
        state = Path(self.env["XDG_STATE_HOME"]) / "factory-guard"
        state.mkdir(parents=True)
        with (state / "pass.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(config.ConfigError, "a factory pass is running"):
                self.install()
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_invalid_interval_is_rejected_without_launchctl(self) -> None:
        for value in ("0", "0.1s", "-1min", "weekly", "inf", "1min garbage"):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                self.install("--print", f"--every={value}")
        self.assertEqual(self.calls, [])

    def test_macos_interpreter_probe_uses_plist_environment_not_systemd(self) -> None:
        self.cfg.install["env"] = {"POLICY": "test value"}
        with patch.object(onboard.sys, "platform", "darwin"), \
                patch.object(onboard, "sh", side_effect=AssertionError("systemctl called")), \
                patch.object(onboard, "_probe_interpreter", return_value=(True, "ok")) as probe:
            self.assertEqual(onboard.interpreter_probe(self.cfg), (True, "ok"))
        environment = probe.call_args.args[2]
        self.assertEqual(environment["POLICY"], "test value")
        self.assertEqual(environment["PATH"], os.environ["PATH"])
        self.assertIn("HOME", environment)


class LegacyPeerTest(unittest.TestCase):
    def test_legacy_peers_are_checked_in_both_directions_but_not_self_or_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for repo, peer in (("factory", "benito-app"), ("benito-app", "factory")):
                output = io.StringIO()
                listing = f"PID\tStatus\tLabel\n123\t0\tcom.mikeroysoft.factory-{peer}\n"
                with self.subTest(repo=repo), \
                        patch.dict(os.environ, {"XDG_STATE_HOME": directory}), \
                        patch.object(pass_guard.sys, "platform", "darwin"), \
                        patch.object(pass_guard.os, "getpid", return_value=999), \
                        patch.object(pass_guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, listing, "")), \
                        patch.object(pass_guard, "_run") as stage, redirect_stdout(output):
                    self.assertEqual(pass_guard.main([repo]), 0)
                    self.assertIn(f"skip: peer com.mikeroysoft.factory-{peer}", output.getvalue())
                    stage.assert_not_called()
            listing = "999\t0\tcom.mikeroysoft.factory-factory\n123\t0\tcom.mikeroysoft.factory-factory-dashboard\n"
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}), \
                    patch.object(pass_guard.sys, "platform", "darwin"), \
                    patch.object(pass_guard.os, "getpid", return_value=999), \
                    patch.object(pass_guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, listing, "")), \
                    patch.object(pass_guard, "_run", return_value=(0, False)) as stage:
                self.assertEqual(pass_guard.main(["factory"]), 0)
                self.assertEqual([call.args[0] for call in stage.call_args_list], [["triage"], ["dispatch"], ["watch"]])


if __name__ == "__main__":
    unittest.main()
