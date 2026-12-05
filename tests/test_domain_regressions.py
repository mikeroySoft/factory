from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from factory import lifecycle, runtime_events


class DomainRegressionTest(unittest.TestCase):
    def test_check_failure_is_a_reason_not_a_lifecycle_outcome(self) -> None:
        fixture = Path(__file__).with_name("fixtures") / "journal-enums.jsonl"
        row = json.loads(fixture.read_text().splitlines()[-1])
        row.update(outcome="completed", reason="check_failed")
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "events.jsonl"
            lifecycle.append(journal, row)
            self.assertEqual(lifecycle.read_events(journal)[0]["reason"], "check_failed")
            projected = runtime_events.project(journal)
            self.assertEqual(projected["events"][0]["outcome"], "completed")
            self.assertEqual(projected["events"][0]["reason"], "check_failed")

            row["outcome"] = "check_failed"
            with self.assertRaises(ValueError):
                lifecycle.append(journal, row)
            journal.write_text(json.dumps(row) + "\n")
            with self.assertRaises(ValueError):
                lifecycle.read_events(journal)
            projected = runtime_events.project(journal)
            self.assertEqual(projected["events"], [])
            self.assertIn("invalid_lifecycle", projected["history"]["gaps"])


if __name__ == "__main__":
    unittest.main()
