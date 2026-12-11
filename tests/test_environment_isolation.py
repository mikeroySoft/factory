"""Test startup must hide an inherited operator home and fail closed for gh."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class EnvironmentIsolationTest(unittest.TestCase):
    def test_children_share_disposable_account_and_cannot_query_live_launchctl(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for job in ("factory", "benito-app"):
                with self.subTest(job=job):
                    home = base / job
                    script = (
                        "import json, os, pwd, subprocess\n"
                        "p = subprocess.run(['launchctl', 'list'], capture_output=True, text=True)\n"
                        "print(json.dumps([pwd.getpwuid(os.getuid()).pw_dir,\n"
                        " os.environ['HOME'], p.returncode, p.stderr]))\n"
                    )
                    result = subprocess.run(
                        [sys.executable, "-P", "-c", script], cwd=base,
                        env=os.environ | {"HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
                                          "PYTHONPATH": str(ROOT)},
                        capture_output=True, text=True, check=False, timeout=5,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    account, child_home, code, error = json.loads(result.stdout)
                    self.assertEqual(account, os.environ["FACTORY_TEST_ACCOUNT_HOME"])
                    self.assertEqual(child_home, str(home))
                    self.assertEqual(code, 97)
                    self.assertIn("Unstubbed launchctl call: launchctl list", error)

    def test_mock_only_children_preserve_explicit_test_fixtures(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            xdg = base / "config"
            host = xdg / "factory/config.toml"
            host.parent.mkdir(parents=True)
            host.write_text('[defaults.dashboard]\nport = 12345\n')
            gh = base / "gh"
            gh.write_text('#!/bin/sh\nprintf "fixture response\\n"\n')
            gh.chmod(0o755)
            for mock_import in ("from unittest import mock", "from unittest.mock import patch"):
                with self.subTest(mock_import=mock_import):
                    script = (
                        mock_import + "\n"
                        "import json, os, subprocess\n"
                        "from pathlib import Path\n"
                        "from factory import config\n"
                        "gh = subprocess.run(['gh', 'issue', 'list'], capture_output=True, text=True)\n"
                        "print(json.dumps([config.host_config(), str(Path.home()),\n"
                        " os.environ['XDG_CONFIG_HOME'], gh.returncode, gh.stdout]))\n"
                    )
                    proc = subprocess.run(
                        [sys.executable, "-c", script], cwd=base,
                        env=os.environ | {
                            "HOME": str(base), "XDG_CONFIG_HOME": str(xdg),
                            "PYTHONPATH": str(ROOT),
                            "PATH": str(base) + os.pathsep + os.environ["PATH"],
                        },
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), [
                        {"defaults": {"dashboard": {"port": 12345}}},
                        str(base), str(xdg), 0, "fixture response\n",
                    ])

    def test_gate_bug_repro_runner_hides_host_and_blocks_live_gh(self):
        from factory.gate import _UNITTEST_ONE

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            home = base / "operator"
            xdg = base / "operator-xdg"
            for path in (home / ".config" / "factory" / "config.toml", xdg / "factory" / "config.toml"):
                path.parent.mkdir(parents=True)
                path.write_text('[defaults.dashboard]\nport = 12345\n')
            marker = base / "live-gh-called"
            gh = base / "gh"
            gh.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 98\n")
            gh.chmod(0o755)
            probe = base / "test_repro_probe.py"
            # The gate loads this file directly, without importing the tests package.
            probe.write_text(
                "import os, subprocess, unittest\n"
                "from pathlib import Path\n"
                "from factory import config\n"
                "class Probe(unittest.TestCase):\n"
                " def test_isolation(self):\n"
                "  with self.subTest('host'):\n"
                "   self.assertEqual(config.host_config(), {})\n"
                "   self.assertNotEqual(str(Path.home()), os.environ['OPERATOR_HOME'])\n"
                "   self.assertNotEqual(os.environ['XDG_CONFIG_HOME'], os.environ['OPERATOR_XDG'])\n"
                "   self.assertEqual(config.host_config_path(), Path(os.environ['XDG_CONFIG_HOME']) / 'factory/config.toml')\n"
                "  with self.subTest('gh'):\n"
                "   p = subprocess.run(['gh', 'issue', 'list'], capture_output=True, text=True)\n"
                "   self.assertEqual(p.returncode, 97)\n"
                "   self.assertIn('Unstubbed gh call: gh issue list', p.stderr)\n"
            )
            for xdg_value in (str(xdg), ""):
                with self.subTest(xdg=xdg_value):
                    proc = subprocess.run(
                        [sys.executable, "-c", _UNITTEST_ONE, str(probe), "Probe.test_isolation"],
                        cwd=base,
                        env=os.environ | {
                            "HOME": str(home), "XDG_CONFIG_HOME": xdg_value,
                            "OPERATOR_HOME": str(home), "OPERATOR_XDG": str(xdg),
                            "PYTHONPATH": str(ROOT),
                            "PATH": str(base) + os.pathsep + os.environ["PATH"],
                        },
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertFalse(marker.exists(), "bug-repro runner reached the operator gh")

    def test_user_site_dependencies_remain_importable_in_children(self):
        # Use the base interpreter: venvs normally disable the user site that CI uses.
        python = sys._base_executable
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            probe = base / "test_user_site_probe.py"
            probe.write_text(
                "import subprocess, sys, unittest\n"
                "import factory_user_site_probe\n"
                "class Probe(unittest.TestCase):\n"
                " def test_child_import(self):\n"
                "  self.assertEqual(factory_user_site_probe.VALUE, 1192)\n"
                "  child = subprocess.run([sys.executable, '-c',\n"
                "   'import factory_user_site_probe; print(factory_user_site_probe.VALUE)'],\n"
                "   capture_output=True, text=True)\n"
                "  self.assertEqual(child.returncode, 0, child.stderr)\n"
                "  self.assertEqual(child.stdout.strip(), '1192')\n"
            )
            for explicit_base in (False, True):
                env = os.environ | {
                    "HOME": str(base / "home"),
                    "XDG_CONFIG_HOME": str(base / "xdg"),
                    "PYTHONPATH": os.pathsep.join((str(ROOT), str(base))),
                }
                env.pop("PYTHONNOUSERSITE", None)
                env.pop("PYTHONUSERBASE", None)
                if explicit_base:
                    env["PYTHONUSERBASE"] = str(base / "custom-user-base")
                site_dir = subprocess.run(
                    [python, "-c", "import site; print(site.getusersitepackages())"],
                    cwd=base, env=env, capture_output=True, text=True, check=True,
                ).stdout.strip()
                site_dir = Path(site_dir)
                site_dir.mkdir(parents=True, exist_ok=True)
                (site_dir / "factory_user_site_probe.py").write_text("VALUE = 1192\n")
                for entry in (
                    ["-m", "unittest", probe.stem],
                    ["-c", (
                        "import tests, unittest; "
                        "suite = unittest.defaultTestLoader.loadTestsFromName('test_user_site_probe'); "
                        "raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())"
                    )],
                ):
                    with self.subTest(explicit_base=explicit_base, entry=entry):
                        proc = subprocess.run(
                            [python, *entry], cwd=base, env=env,
                            capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_poisoned_host_is_hidden_in_test_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            home = base / "operator"
            xdg = base / "operator-xdg"
            for path in (home / ".config" / "factory" / "config.toml", xdg / "factory" / "config.toml"):
                path.parent.mkdir(parents=True)
                path.write_text('[defaults.dashboard]\nport = 12345\n')
            probe = base / "test_operator_probe.py"
            probe.write_text(
                "import os, unittest\n"
                "from pathlib import Path\n"
                "from factory import config\n"
                "class Probe(unittest.TestCase):\n"
                " def test_host_is_hidden(self):\n"
                "  self.assertEqual(config.host_config(), {})\n"
                "  self.assertNotEqual(str(Path.home()), os.environ['OPERATOR_HOME'])\n"
                "  self.assertNotEqual(os.environ['XDG_CONFIG_HOME'], os.environ['OPERATOR_XDG'])\n"
                "  self.assertEqual(config.host_config_path(), Path(os.environ['XDG_CONFIG_HOME']) / 'factory/config.toml')\n"
            )
            for xdg_value in (str(xdg), ""):
                for entry in (['discover', '-s', str(base), '-p', probe.name], [probe.stem]):
                    with self.subTest(xdg=xdg_value, entry=entry):
                        env = os.environ | {
                            "HOME": str(home), "XDG_CONFIG_HOME": xdg_value,
                            "OPERATOR_HOME": str(home), "OPERATOR_XDG": str(xdg),
                            "PYTHONPATH": os.pathsep.join((str(ROOT), str(base))),
                        }
                        proc = subprocess.run(
                            [sys.executable, "-m", "unittest", *entry], cwd=ROOT,
                            env=env, text=True, capture_output=True, check=False,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_scratch_package_hides_host_in_cli_and_instrumented_runners(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            home = base / "operator"
            xdg = base / "operator-xdg"
            for path in (home / ".config" / "factory" / "config.toml", xdg / "factory" / "config.toml"):
                path.parent.mkdir(parents=True)
                path.write_text('[defaults.dashboard]\nport = 12345\n')
            package = base / "tests"
            package.mkdir()
            (package / "__init__.py").write_text("")
            probe = package / "test_operator_probe.py"
            probe.write_text(
                "import os, unittest\n"
                "from pathlib import Path\n"
                "from factory import config\n"
                "class Probe(unittest.TestCase):\n"
                " def test_host_is_hidden(self):\n"
                "  self.assertEqual(config.host_config(), {})\n"
                "  self.assertNotEqual(str(Path.home()), os.environ['OPERATOR_HOME'])\n"
                "  self.assertNotEqual(os.environ['XDG_CONFIG_HOME'], os.environ['OPERATOR_XDG'])\n"
                "  self.assertEqual(config.host_config_path(), Path(os.environ['XDG_CONFIG_HOME']) / 'factory/config.toml')\n"
            )
            for xdg_value in (str(xdg), ""):
                # Match both the ordinary CLI and the gate's instrumented unittest entry.
                for entry in (
                    ["discover", "-s", str(package), "-t", str(base), "-p", probe.name],
                    ["tests." + probe.stem],
                ):
                    with self.subTest(xdg=xdg_value, entry=entry):
                        env = os.environ | {
                            "HOME": str(home), "XDG_CONFIG_HOME": xdg_value,
                            "OPERATOR_HOME": str(home), "OPERATOR_XDG": str(xdg),
                            "PYTHONPATH": os.pathsep.join((str(ROOT), str(base))),
                        }
                        commands = (
                            [sys.executable, "-m", "unittest", *entry],
                            [sys.executable, "-c", "import unittest; unittest.main(module=None)", *entry],
                        )
                        for command in commands:
                            proc = subprocess.run(
                                command, cwd=base, env=env, text=True, capture_output=True, check=False,
                            )
                            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_discovery_and_package_host_fixtures_do_not_drift(self):
        script = (
            "import sys, unittest\n"
            "sys.path.insert(0, 'tests')\n"
            "import test_factory, tests.test_factory\n"
            "suite = unittest.TestSuite([\n"
            " test_factory.HostConfigTest('test_precedence_and_filter'),\n"
            " tests.test_factory.HostConfigTest('test_repo_table_matched_by_resolved_slug'),\n"
            "])\n"
            "raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script], cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_unhandled_gh_cannot_fall_through_to_operator_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            marker = base / "live-gh-called"
            gh = base / "gh"
            gh.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 98\n")
            gh.chmod(0o755)
            script = (
                "import tests, subprocess, json\n"
                "p = subprocess.run(['gh', 'issue', 'list', '--repo', 'acme/widgets'], capture_output=True, text=True)\n"
                "print(json.dumps([p.returncode, p.stderr]))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script], cwd=ROOT,
                env=os.environ | {"PATH": str(base) + os.pathsep + os.environ["PATH"]},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            status, error = json.loads(proc.stdout)
            self.assertFalse(marker.exists(), "test process reached the operator gh")
            self.assertNotEqual(status, 0)
            self.assertIn("Unstubbed gh call", error)
            self.assertIn("issue list --repo acme/widgets", error)

    def test_shell_fixture_preserves_case_patterns_and_owner_defaults(self):
        from tests.test_factory import stub_bin

        with tempfile.TemporaryDirectory() as directory:
            gh = Path(stub_bin(Path(directory), gh='case "$1 $2" in "pr list") echo "[]";; esac')) / "gh"
            for args, expected in (
                (["pr", "list"], []),
                (["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"], {"labels": []}),
            ):
                with self.subTest(args=args):
                    proc = subprocess.run([str(gh), *args], capture_output=True, text=True, check=False)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), expected)
