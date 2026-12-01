"""Issue discovery must not download ticket bodies for the entire queue."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, handoff, manage


class PassIssueListingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dispatch.configure(config.Config(Path(tmp.name), "example/project", manager=["manager"]))

    def test_pass_lists_without_bodies(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[1:3] in (["issue", "list"], ["pr", "list"]):
                self.assertNotIn("body", argv[argv.index("--json") + 1].split(","))
            return subprocess.CompletedProcess(argv, 0, json.dumps([]), "")

        with patch.object(dispatch, "run", side_effect=run):
            dispatch.frontier()
            manage.viability_pass(True)
            manage.escalation_pass(True)
            handoff.handoff_pass(True)
        self.assertTrue(calls)
