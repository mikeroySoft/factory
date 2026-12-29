"""Ticket evidence boundaries that must not disappear during offline handoff."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from factory import ticket_snapshot


class TicketSnapshotBoundariesTest(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "repo": "acme/widgets", "number": 7, "title": "Zulu scope", "body": "Zulu acceptance",
            "fetched_at": "2026-12-10T12:00:00Z",
            "comments": [{"id": 10, "author": {"login": "pm"}, "body": "Keep this ruling",
                          "updated_at": "2026-12-10T11:00:00Z", "fetched_at": "2026-12-10T12:00:00Z"}],
        }

    def test_anonymous_comments_keep_their_ruling_and_unknown_attribution(self):
        for author in (None, {}, {"name": "Deleted account"}):
            with self.subTest(author=author):
                self.snapshot["comments"][0]["author"] = author
                rendered = ticket_snapshot.render(self.snapshot)
                self.assertIn("\n## Comment by unknown\n", rendered)
                self.assertIn("\nSource comment id: 10\n", rendered)
                self.assertIn("\nKeep this ruling\n", rendered)
        del self.snapshot["comments"][0]["author"]
        self.assertIn("\n## Comment by unknown\n", ticket_snapshot.render(self.snapshot))

    def test_lexically_downward_title_and_body_edits_are_drift(self):
        for field in ("title", "body"):
            with self.subTest(field=field):
                current = copy.deepcopy(self.snapshot)
                current[field] = "Alpha replacement"
                current["fetched_at"] = "2026-12-10T13:00:00Z"
                self.assertEqual(ticket_snapshot.drift(self.snapshot, current),
                                 "## Ticket ruling drift\n\n"
                                 "Launch — Fetched at: 2026-12-10T12:00:00Z\n"
                                 "Before review — Fetched at: 2026-12-10T13:00:00Z\n\n"
                                 f"- {field} edited\n")

    def test_unchanged_comment_does_not_hide_later_ruling_edits(self):
        self.snapshot["comments"].append({
            "id": 20, "author": {"login": "zoe"}, "body": "Zulu ruling",
            "updated_at": "2026-12-10T11:30:00Z", "fetched_at": "2026-12-10T12:00:00Z",
        })
        for field, replacement in (("body", "Alpha ruling"), ("author", {"login": "amy"}),
                                   ("updated_at", "2026-12-10T11:00:00Z")):
            with self.subTest(field=field):
                current = copy.deepcopy(self.snapshot)
                current["comments"][1][field] = replacement
                drift = ticket_snapshot.drift(self.snapshot, current)
                self.assertIn("\n- comment 20: edited\n", drift)
                self.assertNotIn("comment 10:", drift)

    def test_unicode_evidence_round_trips_as_json_and_readable_markdown(self):
        self.snapshot.update(title="Décision 日本語", body="承認: café ☕")
        self.snapshot["comments"][0].update(author={"login": "élise"}, body="Ruling: 続行 🚀")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "handoff" / "issue.json"
            ticket_snapshot.write(path, self.snapshot)
            restored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(restored, self.snapshot)
            rendered = path.with_suffix(".md").read_text(encoding="utf-8")
        for text in ("Décision 日本語", "承認: café ☕", "## Comment by élise", "Ruling: 続行 🚀"):
            self.assertIn(text, rendered)
        self.assertEqual(ticket_snapshot.drift(self.snapshot, restored), "")

    def test_extension_follows_omp_and_preserves_direct_and_wrapped_argv(self):
        cases = [
            (["omp"], ["omp", "--extension", str(ticket_snapshot.EXTENSION)]),
            (["omp", "-p", "omp"], ["omp", "--extension", str(ticket_snapshot.EXTENSION), "-p", "omp"]),
            (["/opt/bin/omp", "--model", "local", "-p", "Read the ruling"],
             ["/opt/bin/omp", "--extension", str(ticket_snapshot.EXTENSION),
              "--model", "local", "-p", "Read the ruling"]),
            (["env", "MODE=offline", "timeout", "20s", "/opt/bin/omp", "--model", "local", "-p", "Read"],
             ["env", "MODE=offline", "timeout", "20s", "/opt/bin/omp", "--extension",
              str(ticket_snapshot.EXTENSION), "--model", "local", "-p", "Read"]),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                original = command.copy()
                self.assertEqual(ticket_snapshot.agent_command(command, Path("issue.json")), expected)
                self.assertEqual(command, original)

    def test_only_exact_omp_basename_receives_extension(self):
        for executable in ("a-tool", "z-tool", "om", "omp-extra", "xomp", "/opt/bin/omp-helper"):
            with self.subTest(executable=executable):
                command = [executable, "-p", "Read the ruling"]
                self.assertEqual(ticket_snapshot.agent_command(command, Path("issue.json")), command)

    def test_no_snapshot_leaves_even_wrapped_omp_commands_unchanged(self):
        for command in ([], ["omp", "-p", "Read"], ["env", "MODE=offline", "/opt/bin/omp", "-p", "Read"],
                        ["other-cli", "-p", "Read"]):
            with self.subTest(command=command):
                self.assertEqual(ticket_snapshot.agent_command(command, None), command)


if __name__ == "__main__":
    unittest.main()
