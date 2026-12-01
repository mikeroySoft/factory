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

    def test_discovery_is_shared_and_expires_after_pass(self):
        human = {"number": 1, "title": "human", "labels": [{"name": "ready-for-human"}]}
        ready = {"number": 2, "title": "ready", "labels": [{"name": "ready-for-agent"}],
                 "assignees": [{"login": "owner"}], "createdAt": "2026-01-01T00:00:00Z"}
        lists = []

        def run(argv, **kwargs):
            if argv[1:3] == ["issue", "list"]:
                lists.append(argv)
                result = [human, ready]
            elif argv[1:3] == ["pr", "list"]:
                result = []
            else:
                raise AssertionError(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

        with patch.object(dispatch, "run", side_effect=run), patch.object(dispatch, "lock_held", return_value=True):
            with dispatch.issue_discovery_pass():
                manage.viability_pass(True)
                manage.escalation_pass(True)
                handoff.handoff_pass(True)
                self.assertEqual([row["number"] for row in dispatch.frontier()], [2])
            self.assertEqual(len(lists), 1)
            with dispatch.issue_discovery_pass():
                dispatch.frontier()
            self.assertEqual(len(lists), 2)
