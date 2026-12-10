"""Exercise the reported GitHub reads with the gate's scratch environment."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import runner
from tests.test_factory import stub_bin


class GateGhFixtureTest(unittest.TestCase):
    def test_macos_shell_list_fixtures_work_without_credentials(self):
        body = '''
case "$1 $2" in
  "pr list" | "issue list") printf '%s\\n' '[]';;
  *) exit 41;;
esac
'''
        with runner.temp_root('gate') as scratch:
            with mock.patch.dict(os.environ, {'TMPDIR': str(scratch)}):
                with tempfile.TemporaryDirectory(dir=scratch) as directory:
                    executable = Path(stub_bin(Path(directory), gh=body)) / 'gh'
                    env = {key: value for key, value in os.environ.items()
                           if key not in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN',
                                          'GITHUB_ENTERPRISE_TOKEN')}
                    env['HOME'] = directory
                    env['XDG_CONFIG_HOME'] = directory
                    for command, label in [('pr', 'needs-review'), ('issue', 'ready-for-human')]:
                        with self.subTest(command=command):
                            proc = subprocess.run(
                                ['/bin/sh', str(executable), command, 'list', '--repo',
                                 'acme/widgets', '--state', 'open', '--label', label,
                                 '--json', 'number,title,labels', '--limit', '1000'],
                                env=env, capture_output=True, text=True, check=False,
                            )
                            self.assertEqual(proc.returncode, 0, proc.stderr)
                            self.assertEqual(json.loads(proc.stdout), [])
