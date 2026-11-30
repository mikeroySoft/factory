"""Host pause admission is independent of repository and drain expiry."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import drain


class HostPauseTest(unittest.TestCase):
    def test_host_pause_blocks_every_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            flag = state / 'factory' / 'pause'
            flag.parent.mkdir()
            flag.write_text(json.dumps({'owner': 'operator', 'reason': 'engine install',
                                        'timestamp': '2026-11-29T12:00:00Z'}))
            with patch.dict(os.environ, {'XDG_STATE_HOME': directory}, clear=False):
                for repo in ('factory', 'benito-app'):
                    with self.subTest(repo=repo), contextlib.redirect_stderr(io.StringIO()) as output:
                        self.assertEqual(drain.main([]), 1)
                        self.assertIn('skip: paused', output.getvalue())
                        self.assertIn('operator', output.getvalue())
                flag.unlink()
                self.assertEqual(drain.main([]), 0)

    def test_unowned_pause_warns_and_still_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            flag = Path(directory) / 'factory' / 'pause'
            flag.parent.mkdir()
            for payload in ('', '{}', '{"owner":"operator","reason":"install"}',
                            '{"owner":"operator","reason":"install","timestamp":"yesterday"}'):
                flag.write_text(payload)
                with patch.dict(os.environ, {'XDG_STATE_HOME': directory}), contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(drain.main([]), 1)
                    self.assertIn('WARN', output.getvalue())
                    self.assertIn('unowned', output.getvalue())
                    self.assertIn('skip: paused', output.getvalue())

    def test_legacy_factory_pause_is_host_wide(self):
        with tempfile.TemporaryDirectory() as directory:
            flag = Path(directory) / 'factory-guard' / 'factory.pause'
            flag.parent.mkdir()
            flag.touch()
            with patch.dict(os.environ, {'XDG_STATE_HOME': directory}), contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(drain.main([]), 1)
                self.assertIn('unowned', output.getvalue())
