"""Launchd uses the same host-wide admission decision as systemd."""
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import cli, onboard


class LaunchdDrainTest(unittest.TestCase):
    def test_drain_skips_entire_pass_and_expiry_resumes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / 'district' / 'drain'
            flag.parent.mkdir()
            flag.write_text(json.dumps({'schema_version': 1, 'reason': 'maintenance',
                                        'expires_at': '2026-11-06T13:00:00Z'}))
            os.utime(flag, (1793966400, 1793966400))  # 2026-11-06T12:00:00Z
            for now, skipped in [('2026-11-06T12:01:00Z', True),
                                 ('2026-11-06T13:01:00Z', False)]:
                with self.subTest(now=now):
                    calls = []
                    def launch(argv, calls=calls, **kwargs):
                        calls.append(argv[4])
                        return SimpleNamespace(wait=lambda: 0)
                    def watch(argv, calls=calls, **kwargs):
                        calls.append(argv[4])
                        self.assertEqual(kwargs['env']['SERVICE_RESULT'], 'success')
                        return subprocess.CompletedProcess(argv, 0)
                    with patch.dict(os.environ, {'XDG_STATE_HOME': tmp, 'FACTORY_NOW': now}), \
                            patch.object(onboard.subprocess, 'Popen', side_effect=launch), \
                            patch.object(onboard.subprocess, 'run', side_effect=watch), \
                            redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(cli.main(['pass']), 0)
                    self.assertEqual(calls, [] if skipped else ['triage', 'dispatch', 'watch'])
                    if skipped:
                        self.assertIn('skipped: district drain (maintenance', err.getvalue())
