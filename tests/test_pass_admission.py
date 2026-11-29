"""Scheduled-pass admission on both host schedulers, including foreign repositories."""
from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, onboard


class PassAdmissionTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="factory admission ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cfg = config.Config(self.root, "acme/widgets", signoff=False)
        self.cfg.install = {"every": "10min", "dashboard": False, "host": "127.0.0.1", "env": {}}
        self.agents = self.root / "LaunchAgents"
        self.agents.mkdir()
        self.units = self.root / "units"
        self.units.mkdir()
        self.calls: list[list[str]] = []
        self.loaded = False
        self.disabled = False
        self.label = self.cfg.unit
        self.plist = self.agents / f"{self.label}.plist"

    def command(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[0] != "launchctl":
            raise AssertionError(f"unexpected scheduler command: {argv}")
        action = argv[1]
        if action == "print-disabled":
            return subprocess.CompletedProcess(argv, 0, f'{{\n "{self.label}" => {str(self.disabled).lower()}\n}}', "")
        if action == "print":
            return subprocess.CompletedProcess(argv, 0 if self.loaded else 113, "service" if self.loaded else "", "Could not find service" if not self.loaded else "")
        if action == "bootout":
            self.loaded = False
        elif action == "bootstrap":
            self.loaded = True
        elif action == "enable":
            self.disabled = False
        elif action == "disable":
            self.disabled = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    def install(self, *args):
        output = io.StringIO()
        with patch.object(onboard.config, "load", return_value=self.cfg), \
                patch.object(onboard.platform_identity, "darwin", return_value=True), \
                patch.object(onboard, "launchd_dir", return_value=self.agents, create=True), \
                patch.object(onboard, "sh", side_effect=self.command), \
                patch.object(onboard.shutil, "which", side_effect=lambda name: None if name == "systemctl" else f"/bin/{name}"), \
                contextlib.redirect_stdout(output):
            self.assertEqual(onboard.install(list(args)), 0)
        return output.getvalue()

    def rendered(self):
        output = self.install("--print")
        bodies = re.findall(r"<\?xml.*?</plist>", output, re.DOTALL)
        self.assertTrue(bodies, "darwin install --print must render launchd plists, not systemd units")
        plists = [plistlib.loads(body.encode()) for body in bodies]
        return next(item for item in plists if item["Label"] == self.label)

    def test_launchd_print_is_side_effect_free_and_uses_interval(self):
        job = self.rendered()
        self.assertEqual(job["StartInterval"], 600)
        self.assertEqual(job["WorkingDirectory"], str(self.root))
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.agents.iterdir()), [])

    def test_launchd_pass_executes_admission_once_before_all_stages(self):
        marker = self.root / "stages"
        interpreter = self.root / "python fixture"
        interpreter.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\nfrom pathlib import Path\n"
            f"p = Path({str(marker)!r})\n"
            "with p.open('a') as out: out.write(sys.argv[-1] + '\\n')\n"
            "if sys.argv[-1] == 'drain-check':\n"
            "    print('skip: paused', file=sys.stderr) if os.environ.get('SKIP') else None\n"
            "    raise SystemExit(1 if os.environ.get('SKIP') else 0)\n"
            "if sys.argv[-1] == 'triage': raise SystemExit(7)\n"
            "if sys.argv[-1] == 'dispatch': raise SystemExit(int(os.environ.get('DISPATCH_EXIT', '0')))\n"
        )
        interpreter.chmod(0o755)
        self.cfg.install["python"] = str(interpreter)
        job = self.rendered()
        for skip, dispatch_exit, expected in ((True, 0, ["drain-check"]), (False, 0, ["drain-check", "triage", "dispatch", "watch"]), (False, 9, ["drain-check", "triage", "dispatch", "watch"])):
            with self.subTest(skip=skip, dispatch_exit=dispatch_exit):
                marker.unlink(missing_ok=True)
                env = {**os.environ, **job["EnvironmentVariables"], "DISPATCH_EXIT": str(dispatch_exit)}
                if skip:
                    env["SKIP"] = "1"
                else:
                    env.pop("SKIP", None)
                proc = subprocess.run(job["ProgramArguments"], cwd=job["WorkingDirectory"], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0 if skip else dispatch_exit, proc.stderr)
                self.assertEqual(marker.read_text().splitlines(), expected)
                if skip:
                    self.assertIn("skip: paused", proc.stderr)

    def test_launchd_rerender_preserves_loaded_and_disabled_independently(self):
        for loaded, disabled in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(loaded=loaded, disabled=disabled):
                self.calls.clear()
                self.loaded, self.disabled = loaded, disabled
                self.plist.write_bytes(plistlib.dumps({"Label": self.label, "ProgramArguments": ["/usr/bin/true"]}))
                self.install()
                self.assertEqual((self.loaded, self.disabled), (loaded, disabled))
                self.assertEqual(plistlib.loads(self.plist.read_bytes())["StartInterval"], 600)
                actions = [call[1] for call in self.calls]
                self.assertEqual(actions.count("enable"), int(loaded and disabled))
                self.assertEqual(actions.count("disable"), int(loaded and disabled))
                self.assertEqual(actions.count("bootstrap"), int(loaded))
                self.assertEqual(actions.count("bootout"), int(loaded))

    def test_launchd_fresh_install_and_explicit_enable_start_job(self):
        self.install()
        self.assertTrue(self.loaded)
        self.loaded, self.disabled = False, True
        self.install("--enable")
        self.assertEqual((self.loaded, self.disabled), (True, False))
        self.assertIn("enable", [call[1] for call in self.calls])

    def doctor_row(self, darwin):
        (self.root / config.CONFIG_NAME).touch()
        self.cfg.workers = {}
        output = io.StringIO()

        original_glob = Path.glob
        def command(argv, **kwargs):
            stdout = ""
            if argv[:3] == ["gh", "repo", "view"]:
                stdout = "WRITE"
            elif argv[:3] == ["gh", "label", "list"]:
                stdout = json.dumps(list(config.LABELS))
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        with patch.object(onboard.config, "load", return_value=self.cfg), \
                patch.object(onboard.config, "host_config", return_value={}), \
                patch.object(onboard.config, "engine_drift", return_value=None), \
                patch.object(Path, "glob", autospec=True, side_effect=lambda path, pattern: original_glob(path, pattern) if path in (self.units, self.agents) else iter(())), \
                patch("factory.claims.repository_host_problem", return_value=None), \
                patch.object(onboard, "ssh_signing_key_status", return_value=None), \
                patch.object(onboard.platform_identity, "darwin", return_value=darwin), \
                patch.object(onboard, "unit_dir", return_value=self.units), \
                patch.object(onboard, "launchd_dir", return_value=self.agents, create=True), \
                patch.object(onboard, "sh", side_effect=command), \
                patch.object(onboard.shutil, "which", return_value="/bin/tool"), \
                patch("factory.triage.probe_endpoint", return_value=(True, "ready")), \
                patch.object(onboard, "_dashboard_port_check", return_value=(True, "available")), \
                contextlib.redirect_stdout(output):
            onboard.doctor(["--json"])
        rows = json.loads(output.getvalue())["rows"]
        return next(row for row in rows if row["label"] == "scheduled pass admission")

    def test_doctor_names_every_unguarded_systemd_pass_not_only_current_repo(self):
        good = onboard.units(self.cfg, "10min", "127.0.0.1")[f"{self.cfg.unit}.service"]
        (self.units / f"{self.cfg.unit}.service").write_text(good)
        for name in ("factory-other.service", "factory-third.service"):
            (self.units / name).write_text(good.replace("ExecCondition=", "#ExecCondition="))
        (self.units / "factory-widgets-dashboard.service").write_text("ExecStart=python -m factory dashboard\n")
        row = self.doctor_row(False)
        self.assertEqual(row["status"], "FAIL")
        for name in ("factory-other.service", "factory-third.service"):
            self.assertIn(name, row["detail"])
        self.assertNotIn("factory-widgets-dashboard.service", row["detail"])
        for name in ("factory-other.service", "factory-third.service"):
            (self.units / name).write_text(good)
        self.assertEqual(self.doctor_row(False)["status"], "PASS")

    def test_doctor_names_legacy_launchd_pass_and_accepts_rendered_admission(self):
        good = self.rendered()
        self.plist.write_bytes(plistlib.dumps(good))
        legacy = self.agents / "com.example.factory-other.plist"
        legacy.write_bytes(plistlib.dumps({"Label": "com.example.factory-other", "ProgramArguments": ["/bin/sh", "-c", "python -m factory triage; python -m factory dispatch; python -m factory watch"]}))
        dashboard = self.agents / "factory-dashboard.plist"
        dashboard.write_bytes(plistlib.dumps({"Label": "factory-dashboard", "ProgramArguments": ["python", "-m", "factory", "dashboard"]}))
        row = self.doctor_row(True)
        self.assertEqual(row["status"], "FAIL")
        self.assertIn(legacy.name, row["detail"])
        self.assertNotIn(dashboard.name, row["detail"])
        legacy.write_bytes(plistlib.dumps({**good, "Label": "com.example.factory-other"}))
        self.assertEqual(self.doctor_row(True)["status"], "PASS")

    def test_doctor_rejects_launchd_comments_and_late_or_unguarded_checks(self):
        self.rendered()
        for script in (
            "# python -m factory drain-check || exit 0\npython -m factory dispatch",
            "python -m factory dispatch; python -m factory drain-check || exit 0",
            "python -m factory drain-check; python -m factory dispatch",
            "echo drain-check; python -m factory dispatch",
            "true || python -m factory drain-check || exit 0; python -m factory dispatch",
            "echo -m factory drain-check || exit 0; python -m factory dispatch",
            "/some/path/factory-pass-guard.sh widgets",
        ):
            with self.subTest(script=script):
                self.plist.write_bytes(plistlib.dumps({"Label": self.label, "ProgramArguments": ["/bin/sh", "-c", script]}))
                self.assertEqual(self.doctor_row(True)["status"], "FAIL")

    def test_doctor_rejects_ignored_systemd_admission(self):
        good = onboard.units(self.cfg, "10min", "127.0.0.1")[f"{self.cfg.unit}.service"]
        for replacement in ("#ExecCondition=", "ExecCondition=-"):
            with self.subTest(replacement=replacement):
                (self.units / f"{self.cfg.unit}.service").write_text(good.replace("ExecCondition=", replacement))
                self.assertEqual(self.doctor_row(False)["status"], "FAIL")

    def test_launchd_optional_jobs_keep_admission_and_dispatch_credentials_on_pass_only(self):
        self.cfg.triage_service = "model.service"
        self.cfg.eval_schedule = True
        self.cfg.install["env"] = {"COMMON": "value with spaces"}
        self.cfg.install["dispatch_env"] = {"GH_TOKEN": "dispatcher"}
        output = self.install("--print", "--dashboard")
        jobs = {job["Label"]: job for job in (plistlib.loads(body.encode()) for body in re.findall(r"<\?xml.*?</plist>", output, re.DOTALL))}
        self.assertEqual(len(jobs), 4)
        for label, job in jobs.items():
            self.assertEqual(job["EnvironmentVariables"]["COMMON"], "value with spaces")
            if label == self.label:
                self.assertEqual(job["EnvironmentVariables"]["GH_TOKEN"], "dispatcher")
                self.assertEqual(job["ProgramArguments"][-1].count("drain-check"), 1)
            else:
                self.assertNotIn("GH_TOKEN", job["EnvironmentVariables"])
                self.assertNotIn("drain-check", " ".join(job["ProgramArguments"]))
        self.assertEqual(jobs[f"{self.label}-triage-probe"]["StartInterval"], 120)
        self.assertEqual(jobs[f"{self.label}-eval"]["StartInterval"], 604800)


if __name__ == "__main__":
    unittest.main()
