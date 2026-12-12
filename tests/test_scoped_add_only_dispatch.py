"""Scoped grants reach every dispatcher gate invocation without a legacy fallback."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch


class ScopedDispatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        dispatch.configure(config.Config(self.root, "acme/widgets"))
        self.scope = ["tests/test_old.py:2", "tests/test_old.py:5"]
        self.comment = {
            "body": "Factory add-only authorization: " + json.dumps({
                "schema_version": 1, "repository": "acme/widgets", "ticket": 7,
                "actor": "alice", "at": "2026-12-12T08:00:00Z", "ruling_id": "r6-1550",
                "scope": self.scope,
            }),
            "user": {"login": "alice"}, "author_association": "COLLABORATOR",
            "created_at": "2026-12-12T08:00:01Z", "updated_at": "2026-12-12T08:00:01Z",
        }
        self.commands = []

    def transport(self, argv, **kwargs):
        self.commands.append(argv)
        if "gate" in argv:
            report = self.root / ".factory" / "gate-report-7.md"
            report.write_text("gate proof\n")
        return subprocess.CompletedProcess(argv, 0, "a" * 40, "")

    def gated(self, comments):
        with mock.patch.object(dispatch, "gh_json", return_value=[comments]) as read, \
                mock.patch.object(dispatch, "run", side_effect=self.transport), \
                mock.patch.object(dispatch, "_record_gate_decision"):
            result = dispatch.run_gate(self.root, 7, add_only_override=True, bug=True)
        return result, read

    def test_dispatch_passes_recorded_scope_instead_of_blanket_authority(self):
        (ok, report), read = self.gated([self.comment])
        self.assertTrue(ok, report)
        read.assert_called_once_with([
            "api", "--paginate", "--slurp", "repos/acme/widgets/issues/7/comments",
        ])
        command = next(command for command in self.commands if "gate" in command)
        self.assertIn("--add-only-override", command)
        self.assertEqual([
            command[i + 1] for i, value in enumerate(command) if value == "--add-only-scope"
        ], self.scope)

    def test_invalid_trusted_scope_never_falls_back_to_blanket_override(self):
        for mutate in ("scope", "actor", "edited"):
            with self.subTest(mutate=mutate):
                comment = json.loads(json.dumps(self.comment))
                data = json.loads(comment["body"].partition(": ")[2])
                if mutate == "scope":
                    data["scope"] = []
                elif mutate == "actor":
                    data["actor"] = "mallory"
                else:
                    comment["updated_at"] = "2026-12-12T09:00:00Z"
                comment["body"] = "Factory add-only authorization: " + json.dumps(data)
                self.commands.clear()
                (ok, report), _ = self.gated([comment])
                self.assertFalse(ok)
                self.assertIn("authorization", report.lower())
                self.assertFalse(any("gate" in command for command in self.commands))

    def test_legacy_unscoped_label_keeps_its_existing_authority(self):
        (ok, report), _ = self.gated([])
        self.assertTrue(ok, report)
        command = next(command for command in self.commands if "gate" in command)
        self.assertIn("--add-only-override", command)
        self.assertNotIn("--add-only-scope", command)

    def test_outsider_comment_cannot_grant_scope(self):
        from factory import add_only

        self.comment["author_association"] = "NONE"
        self.assertIsNone(add_only.read_scope([self.comment], "acme/widgets", 7))

    def test_newest_grant_replaces_rather_than_accumulates_scope(self):
        from factory import add_only

        newer = json.loads(json.dumps(self.comment))
        data = json.loads(newer["body"].partition(": ")[2])
        data["scope"] = [self.scope[0]]
        newer["body"] = "Factory add-only authorization: " + json.dumps(data)
        self.assertEqual(add_only.read_scope([self.comment, newer], "acme/widgets", 7), [self.scope[0]])


class ScopedReceiptBoundaryTest(unittest.TestCase):
    def test_invalid_entry_formats_cannot_be_authorized(self):
        from factory import add_only

        for scope in (None, [], ["../test.py:1"], ["/test.py:1"], ["test.py:0"],
                      ["test.py:1", "test.py:01"], ["test.py:1\\n"], ["test.py:-1"]):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                add_only.parse_scope(scope)

    def test_unreadable_provider_evidence_blocks_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch.configure(config.Config(root, "acme/widgets"))
            for pages in (None, {}, [None], [[None]]):
                with self.subTest(pages=pages), \
                        mock.patch.object(dispatch, "gh_json", return_value=pages), \
                        mock.patch.object(dispatch, "run", return_value=subprocess.CompletedProcess(
                            [], 0, "a" * 40, ""
                        )) as run, mock.patch.object(dispatch, "_record_gate_decision"):
                    ok, report = dispatch.run_gate(root, 7, add_only_override=True)
                    self.assertFalse(ok, report)
                    self.assertIn("authorization", report.lower())
                    self.assertFalse(any("gate" in call.args[0] for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
