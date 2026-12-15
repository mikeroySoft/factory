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

