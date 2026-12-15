import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import lifecycle


class OpenJournalRotationTest(unittest.TestCase):
    def test_open_only_journal_does_not_repeat_rotation_or_shift_archives(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ), mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            archive = path.with_name(path.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(b'{"event":"record","n":1}\n')
            original = archive.read_bytes()
            execution = lifecycle.Execution(path, "worker")
            execution.emit("enter", padding="x" * 5000)
            # The hypothesis: all open lifecycle evidence remains in the live inode.
            self.assertGreater(path.stat().st_size, lifecycle.MAX_BYTES)
            self.assertEqual(json.loads(path.read_text())["execution_id"], execution.execution_id)
            with mock.patch.object(lifecycle, "_rotate", wraps=lifecycle._rotate) as rotate:
                for _ in range(3):
                    execution.emit("child_exit")
                self.assertEqual(rotate.call_count, 0)
            self.assertEqual(archive.read_bytes(), original)
            self.assertFalse(path.with_name(path.name + ".2.gz").exists())
            self.assertEqual(len(lifecycle.read_events(path)), 5)

    def test_growth_budget_rotates_again_and_preserves_open_history(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ), mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            execution = lifecycle.Execution(path, "worker")
            execution.emit("enter", padding="x" * 5000)
            execution.emit("result", padding="y" * 5000)
            self.assertFalse(path.with_name(path.name + ".1.gz").exists())
            execution.emit("exit", padding="z" * 5000)
            self.assertEqual(path.stat().st_size, 0)
            self.assertEqual(
                [row["kind"] for row in lifecycle.read_events(path)],
                ["enter", "result", "exit"],
            )

    def test_committed_lazy_scope_and_child_both_record_exit(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ):
            path = Path(tmp) / "events.jsonl"
            with lifecycle.scope(path, "triage", lazy=True) as parent:
                with lifecycle.scope(path, "child") as child:
                    child.emit("result")
                parent.emit("child_exit")
            rows = lifecycle.read_events(path)
            for execution in (parent, child):
                kinds = [row["kind"] for row in rows
                         if row["execution_id"] == execution.execution_id]
                self.assertEqual(kinds[0], "enter")
                self.assertEqual(kinds[-1], "exit")

    def test_rotation_explains_no_exit_in_live_journal(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ), mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            with lifecycle.scope(path, "finished") as finished:
                finished.emit("result")
            unfinished = lifecycle.Execution(path, "unfinished")
            unfinished.emit("enter", padding="x" * 5000)
            live = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual({row["execution_id"] for row in live}, {unfinished.execution_id})
            self.assertNotIn("exit", [row["kind"] for row in live])
            archived = [row for row in lifecycle.read_events(path)
                        if row["execution_id"] == finished.execution_id]
            self.assertEqual([row["kind"] for row in archived], ["enter", "result", "exit"])

