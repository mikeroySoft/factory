"""Watch's native-service failure evidence and reproduction instructions."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from factory import config, watch


class LaunchdWatchEdgesTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "widgets"
        root.mkdir()
        self.cfg = config.Config(root, "acme/widgets")
        # Decode boundary values rather than depending on interned Python literals.
        self.darwin = json.loads('"darwin"')
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch("factory.darwin_observer.abi_facts",
                                return_value=("darwin", "arm64", 8, "little", (27, 2))))
        self.enterContext(patch.object(watch, "runtime_errors", return_value=[]))

    def test_darwin_success_empty_and_missing_result_have_no_failed_unit(self) -> None:
        for env in ({}, {"SERVICE_RESULT": ""}, json.loads('{"SERVICE_RESULT":"success"}')):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch.object(watch.sys, "platform", self.darwin), \
                    patch.object(watch.subprocess, "run", side_effect=AssertionError("unexpected service probe")):
                self.assertEqual(watch.failed_units(self.cfg), [])
                self.assertEqual(watch.signals(self.cfg, []), [])

    def test_darwin_exit_code_and_signal_preserve_all_metadata(self) -> None:
        cases = (
            ('{"SERVICE_RESULT":"exit-code","EXIT_CODE":"exited","EXIT_STATUS":"7"}',
             "SERVICE_RESULT=exit-code EXIT_CODE=exited EXIT_STATUS=7"),
            ('{"SERVICE_RESULT":"signal","EXIT_CODE":"killed","EXIT_STATUS":"15"}',
             "SERVICE_RESULT=signal EXIT_CODE=killed EXIT_STATUS=15"),
            ('{"SERVICE_RESULT":"exit-code"}',
             "SERVICE_RESULT=exit-code EXIT_CODE= EXIT_STATUS="),
        )
        for encoded, detail in cases:
            with self.subTest(env=encoded), patch.dict(os.environ, json.loads(encoded), clear=True), \
                    patch.object(watch.sys, "platform", self.darwin), \
                    patch.object(watch.subprocess, "run", side_effect=AssertionError("unexpected service probe")):
                self.assertEqual(watch.failed_units(self.cfg), [("factory-widgets", detail)])

    def test_darwin_signal_projects_launchd_role_and_launchctl_reproduction(self) -> None:
        env = json.loads('{"SERVICE_RESULT":"signal","EXIT_CODE":"killed","EXIT_STATUS":"15"}')
        with patch.dict(os.environ, env, clear=True), patch.object(watch.sys, "platform", self.darwin), \
                patch.object(watch.os, "getuid", return_value=501), \
                patch.object(watch.subprocess, "run", side_effect=AssertionError("unexpected service probe")):
            signals = watch.signals(self.cfg, [])
        self.assertEqual(signals, [{
            "fingerprint": watch.fingerprint("unit", "factory-<repo>"),
            "kind": "unit", "stage": "launchd", "key": "factory-widgets", "rows": [],
            "excerpt": "SERVICE_RESULT=signal EXIT_CODE=killed EXIT_STATUS=15",
            "log": None, "latest": None,
            "command": "launchctl print gui/501/factory-widgets",
        }])
        body = watch.body(signals[0], self.cfg.repo)
        self.assertIn("stage `launchd`, `factory-widgets`", body)
        self.assertIn("SERVICE_RESULT=signal EXIT_CODE=killed EXIT_STATUS=15", body)
        self.assertIn("launchctl print gui/501/factory-widgets\nfactory watch --dry-run", body)
        self.assertNotIn("systemctl", body)

    def test_linux_still_reads_systemd_and_projects_systemctl_reproduction(self) -> None:
        listed = "factory-widgets-dashboard.service loaded failed failed dashboard\n"
        with patch.object(watch.sys, "platform", json.loads('"linux"')), \
                patch.object(watch.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, listed, ""),
                    subprocess.CompletedProcess([], 3, "dashboard failed\n", "process exited\n"),
                ]) as run:
            signals = watch.signals(self.cfg, [])
        self.assertEqual(run.call_args_list, [
            call(["systemctl", "--user", "list-units", "--failed", "--plain", "--no-legend", "factory-*"],
                 capture_output=True, text=True, check=False),
            call(["systemctl", "--user", "status", "--no-pager", "-n", "20", "factory-widgets-dashboard.service"],
                 capture_output=True, text=True, check=False),
        ])
        self.assertEqual(signals, [{
            "fingerprint": watch.fingerprint("unit", "factory-<repo>-dashboard.service"),
            "kind": "unit", "stage": "systemd", "key": "factory-widgets-dashboard.service", "rows": [],
            "excerpt": "dashboard failed\nprocess exited", "log": None, "latest": None,
            "command": "systemctl --user status factory-widgets-dashboard.service",
        }])
        body = watch.body(signals[0], self.cfg.repo)
        self.assertIn("stage `systemd`", body)
        self.assertIn("systemctl --user status factory-widgets-dashboard.service\nfactory watch --dry-run", body)
        self.assertNotIn("launchctl", body)


if __name__ == "__main__":
    unittest.main()
