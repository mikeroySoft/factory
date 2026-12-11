"""Portable launchd rendering, guarded execution, and non-destructive installation."""
from __future__ import annotations

import errno
import fcntl
import io
import os
import plistlib
import socket
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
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

    def install(self, *arguments: str, expected: int = 0) -> str:
        output = io.StringIO()
        with patch.object(onboard.sys, "platform", "darwin"), \
                patch.object(onboard.config, "load", return_value=self.cfg), \
                patch.object(onboard.Path, "home", return_value=self.home), \
                patch.object(onboard, "sh", side_effect=self.command), \
                patch.object(onboard.shutil, "which", return_value="/bin/launchctl"), \
                patch.object(onboard, "interpreter_probe", return_value=(True, "installed")), \
                patch.dict(os.environ, self.env), redirect_stdout(output):
            self.assertEqual(onboard.install(list(arguments)), expected)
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
                    self.assertEqual(job["RunAtLoad"], name.endswith("-eval.plist"))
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

    def test_weekly_eval_uses_calendar_and_load_catchup_not_restart_interval(self) -> None:
        self.cfg.eval_schedule = True
        self.install()
        path = self.directory / f"{self.prefix}-eval.plist"
        job = plistlib.loads(path.read_bytes())
        self.assertEqual(job["StartCalendarInterval"], {"Weekday": 1, "Hour": 0, "Minute": 0})
        self.assertTrue(job["RunAtLoad"])
        self.assertNotIn("StartInterval", job)
        self.assertNotIn("KeepAlive", job)
        self.assertEqual(job["ProgramArguments"][4:], [
            "pass", "benito-app", "eval", "--profile", self.cfg.eval_profile, "--scheduled",
        ])
        self.calls.clear()
        self.install("--enable")
        self.assertEqual(plistlib.loads(path.read_bytes()), job)
        self.assertIn(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], self.calls)

    def test_dashboard_install_accepts_free_wildcard_host_with_real_preflight(self) -> None:
        with socket.socket() as unused:
            unused.bind(("0.0.0.0", 0))
            self.cfg.dashboard_port = unused.getsockname()[1]
        self.install("--dashboard", "--host", "0.0.0.0")
        path = self.directory / f"{self.prefix}-dashboard.plist"
        job = plistlib.loads(path.read_bytes())
        self.assertEqual(job["ProgramArguments"][4:], [
            "dashboard", "--host", "0.0.0.0", "--port", str(self.cfg.dashboard_port), "--no-open",
        ])
        self.assertIn(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], self.calls)

    def test_dashboard_install_free_wildcard_under_bsd_exclusive_bind_semantics(self) -> None:
        probes = []

        class BSDProbe(socket.socket):
            def bind(probe, address):
                if probe.family == socket.AF_INET and address[0] == "0.0.0.0" and any(
                    other.fileno() != -1 and other.getsockname() == address for other in probes
                ):
                    raise OSError(errno.EADDRINUSE, "Address already in use")
                super().bind(address)
                probes.append(probe)

        with socket.socket() as unused:
            unused.bind(("0.0.0.0", 0))
            self.cfg.dashboard_port = unused.getsockname()[1]
        with patch.object(onboard.socket, "socket", BSDProbe):
            self.install("--dashboard", "--host", "0.0.0.0")
        path = self.directory / f"{self.prefix}-dashboard.plist"
        self.assertTrue(path.exists())
        self.assertIn(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], self.calls)

    def test_dashboard_install_wildcard_refuses_foreign_listener(self) -> None:
        with socket.socket() as listener:
            listener.bind(("0.0.0.0", 0))
            listener.listen()
            self.cfg.dashboard_port = listener.getsockname()[1]
            command = self.command

            def native(cmd: list[str]) -> subprocess.CompletedProcess:
                if cmd[0] == "lsof":
                    self.calls.append(cmd)
                    return subprocess.CompletedProcess(
                        cmd, 0, f"p123\ncforeign\nn*:{self.cfg.dashboard_port}\n", "",
                    )
                return command(cmd)

            self.states[f"{self.prefix}-dashboard"] = "pid = 456\n"
            errors = io.StringIO()
            with patch.object(self, "command", side_effect=native), redirect_stderr(errors):
                self.install("--dashboard", "--host", "0.0.0.0", expected=1)
            self.assertIn("is in use by foreign", errors.getvalue())
            self.assertEqual(list(self.directory.iterdir()), [])
            self.assertTrue(all(cmd[0] == "lsof" or cmd[1] == "print" for cmd in self.calls))

    def test_dashboard_reinstall_verifies_native_listener_ownership(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.cfg.dashboard_port = listener.getsockname()[1]
            port = self.cfg.dashboard_port
            command = self.command
            target = f"{self.prefix}-dashboard"
            owned = f"p123\ncpython\nn127.0.0.1:{port}\n"
            unrelated = f"p456\ncforeign\nn[::1]:{port}\n"
            cases = (
                (owned, "state = running\npid = 123\n", 0),
                (owned + unrelated, "state = running\npid = 123\n", 0),
                (f"p123\ncpython\nn*:{port}\n", "pid = 123\n", 0),
                (f"p123\ncpython\nn[::ffff:127.0.0.1]:{port}\n", "pid = 123\n", 0),
                (owned, "state = running\npid = 456\n", 1),
                (owned, None, 1),
                (owned + f"p456\ncforeign\nn*:{port}\n", "pid = 123\n", 1),
                (owned, "state = not running\n", 1),
                ("", "pid = 123\n", 1),
                (unrelated, "pid = 123\n", 1),
                (f"p0\ncpython\nn127.0.0.1:{port}\n", "pid = 123\n", 1),
                (f"punknown\ncpython\nn127.0.0.1:{port}\n", "pid = 123\n", 1),
                (f"cpython\nn127.0.0.1:{port}\n", "pid = 123\n", 1),
            )
            for listing, state, expected in cases:
                with self.subTest(listing=listing, state=state):
                    if state is None:
                        self.states.pop(target, None)
                    else:
                        self.states[target] = state
                    self.calls.clear()

                    def native(cmd: list[str], listing=listing) -> subprocess.CompletedProcess:
                        if cmd[0] == "ss":
                            raise FileNotFoundError("ss is not installed on macOS")
                        if cmd[0] == "lsof":
                            self.calls.append(cmd)
                            self.assertEqual(cmd, [
                                "lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpcn",
                            ])
                            return subprocess.CompletedProcess(cmd, 0, listing, "")
                        return command(cmd)

                    before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
                    errors = io.StringIO()
                    with patch.object(self, "command", side_effect=native), redirect_stderr(errors):
                        self.install("--dashboard", expected=expected)
                    self.assertTrue(any(cmd[0] == "lsof" for cmd in self.calls))
                    if expected:
                        self.assertEqual(
                            {path.name: path.read_bytes() for path in self.directory.iterdir()}, before,
                        )
                        self.assertTrue(all(cmd[0] == "lsof" or cmd[1] == "print" for cmd in self.calls))
                        self.assertIn("is in use", errors.getvalue())
                    else:
                        self.assertTrue((self.directory / f"{target}.plist").exists())

    def test_dashboard_native_probe_failures_refuse_before_writing(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.cfg.dashboard_port = listener.getsockname()[1]
            for failure in (FileNotFoundError(), subprocess.CompletedProcess([], 1, "", "denied")):
                with self.subTest(failure=failure):
                    def unavailable(cmd: list[str], failure=failure) -> subprocess.CompletedProcess:
                        if cmd[0] == "ss":
                            raise FileNotFoundError()
                        self.assertEqual(cmd[0], "lsof")
                        if isinstance(failure, OSError):
                            raise failure
                        return failure

                    with patch.object(self, "command", side_effect=unavailable), \
                            redirect_stderr(io.StringIO()):
                        self.install("--dashboard", expected=1)
                    self.assertEqual(list(self.directory.iterdir()), [])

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

    def test_binary_plist_migration_preserves_loaded_job_safeguards(self) -> None:
        path = self.directory / f"{self.prefix}.plist"
        binary = plistlib.dumps({
            "Label": self.prefix, "ProgramArguments": ["/bin/bash", "-c", "factory triage"],
        }, fmt=plistlib.FMT_BINARY)
        for enable in (False, True):
            with self.subTest(enable=enable):
                path.write_bytes(binary)
                self.states[self.prefix] = "state = running\npid = 43821\n"
                self.calls.clear()
                with self.assertRaisesRegex(config.ConfigError, "is running;.*must be unloaded"):
                    self.install()
                self.assertEqual(path.read_bytes(), binary)
                self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))
                self.states.clear()
                self.calls.clear()
                output = self.install(*(["--enable"] if enable else []))
                job = plistlib.loads(path.read_bytes())
                self.assertEqual(job["Label"], self.prefix)
                self.assertEqual(job["ProgramArguments"][4:], ["pass", "benito-app"])
                bootstrap = ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)]
                if enable:
                    self.assertIn(bootstrap, self.calls)
                else:
                    self.assertNotIn(bootstrap, self.calls)
                    self.assertIn(f"left unloaded {path.name}", output)
                self.assertFalse(any(cmd[1] == "bootout" for cmd in self.calls))

    def test_native_listener_pid_values_and_foreign_process_diagnostic(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = self.cfg.dashboard_port = listener.getsockname()[1]
            target = f"{self.prefix}-dashboard"
            command = self.command
            for pid, owner, expected in ((7, 7, 0), (43821, 43821, 0), (54821, 43821, 1)):
                with self.subTest(pid=pid, owner=owner):
                    self.states[target] = f"state = running\npid = {owner}\n"

                    def native(cmd: list[str], pid=pid) -> subprocess.CompletedProcess:
                        if cmd[0] == "lsof":
                            return subprocess.CompletedProcess(
                                cmd, 0, f"p{pid}\ncforeign-listener\nn127.0.0.1:{port}\n", "",
                            )
                        return command(cmd)

                    errors = io.StringIO()
                    with patch.object(self, "command", side_effect=native), redirect_stderr(errors):
                        self.install("--dashboard", expected=expected)
                    if expected:
                        self.assertEqual(
                            errors.getvalue().strip(),
                            onboard.dashboard_port_error(
                                self.cfg, "127.0.0.1", port, "is in use by foreign-listener",
                            ),
                        )
                    else:
                        self.assertEqual(errors.getvalue(), "")
                        self.assertTrue((self.directory / f"{target}.plist").exists())

    def test_running_legacy_job_refuses_upgrade_before_writing_or_unloading(self) -> None:
        old = self.directory / f"{self.prefix}.plist"
        old.write_text("legacy shell job")
        self.states[self.prefix] = "state = running\npid = 123\n"
        with self.assertRaisesRegex(config.ConfigError, "is running"):
            self.install()
        self.assertEqual(old.read_text(), "legacy shell job")
        self.assertEqual(len(list(self.directory.iterdir())), 1)
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_idle_legacy_job_requires_external_unloading_before_migration(self) -> None:
        old = self.directory / f"{self.prefix}.plist"
        old.write_text("legacy shell job")
        self.states[self.prefix] = "state = not running\n"
        with self.assertRaisesRegex(config.ConfigError, "must be unloaded"):
            self.install()
        self.assertEqual(old.read_text(), "legacy shell job")
        self.assertEqual(list(self.directory.iterdir()), [old])
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))
        # Only an externally established stopped window is safe for legacy jobs.
        self.states.clear()
        self.calls.clear()
        self.install("--enable")
        self.assertIn("pass", plistlib.loads(old.read_bytes())["ProgramArguments"])
        self.assertFalse(any(cmd[1] == "bootout" for cmd in self.calls))

    def test_loaded_guarded_job_is_not_replaced_based_on_an_idle_snapshot(self) -> None:
        self.install()
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        self.states[self.prefix] = "state = not running\n"
        self.calls.clear()
        with self.assertRaisesRegex(config.ConfigError, "must be unloaded"):
            self.install("--every", "15min")
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_unchanged_loaded_jobs_do_not_block_reinstall_or_use_a_host_lock(self) -> None:
        self.install()
        self.states.update({self.prefix: "state = running\n", f"{self.prefix}-land": "state = running\n"})
        self.calls.clear()
        state = Path(self.env["XDG_STATE_HOME"]) / "factory-guard"
        state.mkdir(parents=True, exist_ok=True)
        with (state / "pass.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.install()
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_changed_unloaded_job_stays_unloaded_and_does_not_use_shell_state_lock(self) -> None:
        self.install()
        self.calls.clear()
        self.cfg.install["env"] = {"XDG_STATE_HOME": str(self.home / "job state")}
        self.cfg.install["dispatch_env"] = {"XDG_STATE_HOME": str(self.home / "dispatch state")}
        state = Path(self.env["XDG_STATE_HOME"]) / "factory-guard"
        state.mkdir(parents=True, exist_ok=True)
        with (state / "pass.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.install("--every", "15min")
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))
        job = plistlib.loads((self.directory / f"{self.prefix}.plist").read_bytes())
        self.assertEqual(job["EnvironmentVariables"]["XDG_STATE_HOME"], str(self.home / "dispatch state"))
        self.assertEqual(job["StartInterval"], 900)

    def test_loaded_optional_scheduled_job_cannot_be_removed(self) -> None:
        self.cfg.eval_schedule = True
        self.install()
        path = self.directory / f"{self.prefix}-eval.plist"
        before = path.read_bytes()
        self.cfg.eval_schedule = False
        self.states[f"{self.prefix}-eval"] = "state = not running\n"
        self.calls.clear()
        with self.assertRaisesRegex(config.ConfigError, "must be unloaded"):
            self.install()
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))
        self.states.clear()
        self.calls.clear()
        self.install()
        self.assertFalse(path.exists())
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_install_preserves_xdg_config_in_scheduled_stages(self) -> None:
        home = self.home / "custom config"
        (home / "factory").mkdir(parents=True)
        (home / "factory" / "config.toml").write_text("[defaults.dispatch]\nmax_active_cap = 3\n")
        self.env["XDG_CONFIG_HOME"] = str(home)
        self.install()
        for path in self.directory.glob("*.plist"):
            job = plistlib.loads(path.read_bytes())
            result = subprocess.run(
                [job["ProgramArguments"][0], "-P", "-c",
                 ("from factory.config import host_config; "
                  "print(host_config()['defaults']['dispatch']['max_active_cap'])")],
                cwd=job["WorkingDirectory"],
                env={**os.environ, **job["EnvironmentVariables"], "PYTHONPATH": str(ROOT)},
                capture_output=True, text=True, timeout=5, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "3")
        self.cfg.install["env"]["XDG_CONFIG_HOME"] = str(self.home / "explicit config")
        self.install()
        for path in self.directory.glob("*.plist"):
            self.assertEqual(plistlib.loads(path.read_bytes())["EnvironmentVariables"]["XDG_CONFIG_HOME"],
                             str(self.home / "explicit config"))

    def test_dashboard_preflight_refuses_before_writing_or_mutating_launchd(self) -> None:
        errors = io.StringIO()
        with patch.object(onboard, "_dashboard_port_check", return_value=(False, "foreign holder")) as check, \
                redirect_stderr(errors):
            self.install("--dashboard", expected=1)
        check.assert_called_once_with(self.cfg, "127.0.0.1", self.cfg.dashboard_port)
        self.assertIn("foreign holder", errors.getvalue())
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertFalse(self.cfg.factory.exists())

    def test_dashboard_preflight_admits_and_print_does_not_probe(self) -> None:
        with patch.object(onboard, "_dashboard_port_check", return_value=(True, "free")) as check:
            self.install("--dashboard", "--print")
            check.assert_not_called()
            self.assertEqual(self.calls, [])
            self.install("--dashboard", "--host", "0.0.0.0")
        check.assert_called_once_with(self.cfg, "0.0.0.0", self.cfg.dashboard_port)
        job = plistlib.loads((self.directory / f"{self.prefix}-dashboard.plist").read_bytes())
        self.assertIn("0.0.0.0", job["ProgramArguments"])
        self.assertTrue(job["KeepAlive"])

    def test_invalid_interval_is_rejected_without_launchctl(self) -> None:
        for value in ("0", "0.1s", "-1min", "weekly", "inf", "1min garbage"):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                self.install("--print", f"--every={value}")
        self.assertEqual(self.calls, [])

    def test_launchd_interval_units_and_optional_job_cadence(self) -> None:
        self.cfg.triage_service = "local-model.service"
        self.cfg.eval_schedule = True
        for interval, seconds in (("1", 1), ("1s", 1), ("0.5min", 30), ("1m", 60),
                                  ("1h", 3600), ("1d", 86400), ("1w", 604800)):
            with self.subTest(interval=interval):
                jobs = onboard.launchd_units(self.cfg, interval, "127.0.0.1")
                self.assertEqual(plistlib.loads(jobs[f"{self.prefix}.plist"].encode())["StartInterval"], seconds)
                for suffix, cadence in (("-land", 120), ("-triage-probe", 120)):
                    job = plistlib.loads(jobs[f"{self.prefix}{suffix}.plist"].encode())
                    self.assertEqual(job["StartInterval"], cadence)
                evaluation = plistlib.loads(jobs[f"{self.prefix}-eval.plist"].encode())
                self.assertEqual(evaluation["StartCalendarInterval"], {"Weekday": 1, "Hour": 0, "Minute": 0})
                self.assertNotIn("StartInterval", evaluation)

    def test_launchctl_inspection_failure_preserves_all_files(self) -> None:
        self.install()
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        self.calls.clear()
        with patch.object(self, "command", return_value=subprocess.CompletedProcess([], 1, "", "unavailable")), \
                self.assertRaisesRegex(config.ConfigError, "cannot inspect.*unavailable"):
            self.install("--every", "15min")
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)

    def test_loaded_changed_dashboard_can_be_replaced_and_removed(self) -> None:
        with patch.object(onboard, "_dashboard_port_check", return_value=(True, "free")):
            self.install("--dashboard")
            target = f"{self.prefix}-dashboard"
            self.states[target] = "state = running\n"
            self.calls.clear()
            self.install("--dashboard", "--host", "0.0.0.0")
            self.assertEqual([cmd[1] for cmd in self.calls if cmd[1] != "print"], ["bootout", "bootstrap"])
            self.calls.clear()
            self.install()
        self.assertEqual([cmd[1] for cmd in self.calls if cmd[1] != "print"], ["bootout"])
        self.assertFalse((self.directory / f"{target}.plist").exists())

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

    def test_install_routes_platform_values_to_the_matching_service_format(self) -> None:
        for platform, extension in ((bytearray(b"darwin").decode(), ".plist"), ("aix", ".timer"),
                                    ("linux", ".timer")):
            output = io.StringIO()
            with self.subTest(platform=platform), \
                    patch.object(onboard.sys, "platform", platform), \
                    patch.object(onboard.config, "load", return_value=self.cfg), \
                    redirect_stdout(output):
                self.assertEqual(onboard.install(["--print"]), 0)
            self.assertIn(f"{self.cfg.unit}{extension}", output.getvalue())

    def test_interpreter_probe_routes_platform_values_to_the_service_environment(self) -> None:
        for platform in (bytearray(b"darwin").decode(), "aix", "linux"):
            with self.subTest(platform=platform), \
                    patch.object(onboard.sys, "platform", platform), \
                    patch.object(onboard, "sh", return_value=subprocess.CompletedProcess(
                        [], 0, "MANAGER_ONLY=present\n", "",
                    )), \
                    patch.object(onboard, "_probe_interpreter", return_value=(True, "ok")) as probe:
                self.assertEqual(onboard.interpreter_probe(self.cfg), (True, "ok"))
            environment = probe.call_args.args[2]
            if platform == "darwin":
                self.assertIn("HOME", environment)
                self.assertNotIn("MANAGER_ONLY", environment)
            else:
                self.assertEqual(environment["MANAGER_ONLY"], "present")

    def test_systemd_manager_failure_rejects_probe_and_install_before_writing(self) -> None:
        self.cfg.install["python"] = onboard.sys.executable
        with patch.object(onboard.sys, "platform", "linux"), \
                patch.object(onboard.config, "load", return_value=self.cfg), \
                patch.object(onboard, "sh", return_value=subprocess.CompletedProcess(
                    [], 1, "", "manager unavailable",
                )):
            ok, detail = onboard.interpreter_probe(self.cfg)
            self.assertFalse(ok)
            self.assertIn("manager unavailable", detail)
            with self.assertRaisesRegex(config.ConfigError, "service interpreter:.*manager unavailable"):
                onboard.install([])
        self.assertFalse(self.cfg.factory.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_fresh_install_creates_missing_library_hierarchy(self) -> None:
        self.directory.rmdir()
        self.directory.parent.rmdir()
        self.install()
        self.assertTrue((self.directory / f"{self.prefix}.plist").is_file())
        self.assertTrue((self.directory / f"{self.prefix}-land.plist").is_file())

    def test_changed_loaded_triage_job_refuses_replacement_before_any_writes(self) -> None:
        self.cfg.triage_service = "local-model.service"
        self.install()
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        self.states[f"{self.prefix}-triage-probe"] = "state = not running\n"
        self.cfg.install["env"]["POLICY"] = "changed"
        self.calls.clear()
        with self.assertRaisesRegex(config.ConfigError, "triage-probe.*must be unloaded"):
            self.install()
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)
        self.assertTrue(all(cmd[1] == "print" for cmd in self.calls))

    def test_inspection_failure_without_stderr_reports_status_and_preserves_files(self) -> None:
        self.install()
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        with patch.object(self, "command", return_value=subprocess.CompletedProcess(
                [], 5, "unusable inspection output", "")), \
                self.assertRaisesRegex(config.ConfigError, "cannot inspect.*: 5$"):
            self.install("--every", "15min")
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)

    def test_bootstrap_failure_reports_stderr_or_exit_status(self) -> None:
        command = self.command
        for stderr, expected in (("permission denied", "permission denied"), ("", "5")):
            def fail_bootstrap(cmd: list[str], stderr=stderr) -> subprocess.CompletedProcess:
                if cmd[1] == "bootstrap":
                    return subprocess.CompletedProcess(cmd, 5, "unusable launchctl output", stderr)
                return command(cmd)

            with self.subTest(stderr=stderr), patch.object(self, "command", side_effect=fail_bootstrap), \
                    self.assertRaisesRegex(config.ConfigError, f"launchctl bootstrap.*: {expected}$"):
                self.install("--enable")
        self.assertTrue((self.directory / f"{self.prefix}-land.plist").is_file())

    def test_all_optional_removals_complete_and_retained_jobs_are_updated(self) -> None:
        self.cfg.triage_service = "local-model.service"
        self.cfg.eval_schedule = True
        with patch.object(onboard, "_dashboard_port_check", return_value=(True, "free")):
            self.install("--dashboard")
        self.cfg.triage_service = ""
        self.cfg.eval_schedule = False
        self.cfg.install["env"]["POLICY"] = "updated"
        self.calls.clear()
        self.install("--enable", "--every", "15min")
        self.assertEqual({path.name for path in self.directory.iterdir()},
                         {f"{self.prefix}.plist", f"{self.prefix}-land.plist"})
        for path in self.directory.iterdir():
            self.assertEqual(plistlib.loads(path.read_bytes())["EnvironmentVariables"]["POLICY"], "updated")
        dispatcher = plistlib.loads((self.directory / f"{self.prefix}.plist").read_bytes())
        self.assertEqual(dispatcher["StartInterval"], 900)
        self.assertEqual(sum(cmd[1] == "bootstrap" for cmd in self.calls), 2)


class LegacyPeerTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        account_patch = patch("pwd.getpwuid")
        account_patch.start().return_value.pw_dir = temporary.name
        self.addCleanup(account_patch.stop)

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
