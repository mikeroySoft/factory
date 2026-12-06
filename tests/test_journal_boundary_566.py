"""Repository-bound lifecycle inheritance, including unconfigured selected tests."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle


class JournalBoundaryTest(unittest.TestCase):
    def test_scope_without_configure_detaches_foreign_context(self):
        with tempfile.TemporaryDirectory() as directory:
            live = Path(directory) / "live.jsonl"
            fixture = Path(directory) / "fixture.jsonl"
            sentinel = b'{"event":"sentinel"}\n'
            live.write_bytes(sentinel)
            context = json.dumps({"schema_version": 1, "path": str(live),
                                  "ticket": 566, "parent_execution_id": "worker"})
            with patch.dict(os.environ, {lifecycle.CONTEXT_ENV: context}):
                with lifecycle.scope(fixture, "fixture", ticket=7):
                    pass
                self.assertEqual(os.environ[lifecycle.CONTEXT_ENV], context)
            self.assertEqual(live.read_bytes(), sentinel)
            rows = lifecycle.read_events(fixture)
            self.assertEqual([row["kind"] for row in rows], ["enter", "exit"])
            self.assertEqual({row["ticket"] for row in rows}, {7})
            self.assertEqual({row["parent_execution_id"] for row in rows}, {None})

    def test_root_round_trip_preserves_handoff(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(dispatch.__dict__):
            root = config.Config(root=Path(directory) / "live", repo="local/live")
            other = config.Config(root=Path(directory) / "fixture", repo="local/fixture")
            journal = root.factory / "events.jsonl"
            context = json.dumps({"schema_version": 1, "path": str(journal),
                                  "ticket": 566, "parent_execution_id": "worker"})
            with patch.dict(os.environ, {lifecycle.CONTEXT_ENV: context}):
                dispatch.configure(other)
                with lifecycle.scope(other.factory / "events.jsonl", "fixture", ticket=7):
                    pass
                dispatch.configure(root)
                with lifecycle.scope(journal, "review"):
                    pass
                self.assertEqual(os.environ[lifecycle.CONTEXT_ENV], context)
            rows = lifecycle.read_events(journal)
            self.assertEqual({row["parent_execution_id"] for row in rows}, {"worker"})
            self.assertEqual({row["ticket"] for row in rows}, {566})

    def test_nested_foreign_scope_does_not_write_parent_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            live = Path(directory) / "live.jsonl"
            fixture = Path(directory) / "fixture.jsonl"
            with lifecycle.scope(live, "worker", ticket=566) as parent:
                with lifecycle.scope(fixture, "fixture", ticket=7) as child:
                    self.assertIsNone(child.parent_execution_id)
                self.assertIs(lifecycle.current(), parent)
            self.assertEqual({row["ticket"] for row in lifecycle.read_events(live)}, {566})
            self.assertEqual({row["ticket"] for row in lifecycle.read_events(fixture)}, {7})
