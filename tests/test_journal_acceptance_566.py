"""Opt-in native acceptance: FACTORY_566_NATIVE=1 python -m unittest this module."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from factory import gate, lifecycle


@unittest.skipUnless(os.environ.get("FACTORY_566_NATIVE") == "1", "native acceptance (61s child and GitHub)")
class NativeJournalAcceptanceTest(unittest.TestCase):
    def test_child_over_sixty_seconds_has_six_transition_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "events.jsonl"
            start = time.monotonic()
            with lifecycle.scope(journal, "gate-check", ticket=566):
                result = gate.timed([sys.executable, "-u", "-c",
                                     "import time\nfor i in range(61):\n print(i, flush=True)\n time.sleep(1)"])
            self.assertGreater(time.monotonic() - start, 60)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.splitlines(), list(map(str, range(61))))
            rows = lifecycle.read_events(journal)
            self.assertEqual([row["kind"] for row in rows],
                             ["enter", "handoff", "child_start", "result", "child_exit", "exit"])
            self.assertEqual(rows[2]["child_process"], rows[4]["child_process"])

    def test_stats_escapes_on_69734_row_journal_under_sixty_seconds(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            subprocess.run(["git", "clone", "--shared", "--quiet", str(source), str(root)], check=True)
            # Preserve real upstream history for escape attribution, not the local clone URL.
            remote = subprocess.check_output(["git", "-C", str(source), "remote", "get-url", "origin"], text=True).strip()
            subprocess.run(["git", "-C", str(root), "remote", "set-url", "origin", remote], check=True)
            journal = root / ".factory" / "events.jsonl"
            journal.parent.mkdir()
            row = (json.dumps({"event": "lifecycle", "ticket": 489, "kind": "child_process",
                               "padding": "x" * 870}) + "\n").encode()
            with journal.open("wb") as handle:
                for _ in range(69734):
                    handle.write(row)
            self.assertGreaterEqual(journal.stat().st_size, 63 * 1024 * 1024)
            host = Path(directory) / "config" / "factory"
            host.mkdir(parents=True)
            (host / "config.toml").write_text('[repo."mikeroySoft/factory"]\npath = ' + json.dumps(str(root)) + '\n')
            start = time.monotonic()
            result = subprocess.run([sys.executable, "-m", "factory", "stats", "--repo", "mikeroySoft/factory", "--escapes"],
                                    cwd=source, env={**os.environ, "XDG_CONFIG_HOME": str(host.parent)},
                                    capture_output=True, text=True, timeout=59, check=False)
            elapsed = time.monotonic() - start
            print(f"stats fixture: {journal.stat().st_size} bytes, 69734 rows, {elapsed:.3f}s\n{result.stdout}", flush=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(elapsed, 60)
            self.assertIn("Candidate escapes:", result.stdout)
