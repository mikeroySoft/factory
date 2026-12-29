"""Failure identities must survive bounded gate diagnostic tails (#1209)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_gate import TOML, gate, repo_with_test


class FailureReportTest(unittest.TestCase):
    def test_report_retains_all_failure_ids_outside_tail(self):
        identities = [f"fixture.C.test_{index}" for index in range(100)]
        script = (
            f"ids = {identities!r}; "
            "[print('FAIL: ' + value.rsplit('.', 1)[1] + ' (' + value + ')') for value in ids]; "
            "print('diagnostic\\n' * 100); raise SystemExit(1)"
        )
        toml = TOML + (
            '\n[[gate.check]]\nname = "test"\n'
            f'run = [{json.dumps(sys.executable)}, "-c", {json.dumps(script)}]\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            repo = repo_with_test(Path(directory), toml)
            code, output, report = gate(repo, '--skip', 'conflict-markers,leak-scan')
            self.assertEqual(code, 1, output)
            for identity in identities:
                self.assertIn(f'- `{identity}`', report)
            self.assertLess(report.count('diagnostic'), 100)
