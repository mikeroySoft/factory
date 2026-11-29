"""Every started item deferred by a pass-wide stop has one counted receipt."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import gh_reads, lifecycle, runtime_events


class DeferredItemTest(unittest.TestCase):
    def test_majority_stop_counts_newly_deferred_item_once_without_probe_or_write(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "events.jsonl"
            probe_result = subprocess.CompletedProcess([], 0, json.dumps({"resources": {
                name: {"remaining": 5000, "reset": 4102444800} for name in ("core", "graphql")
            }}), "")
            write = mock.Mock()
            with mock.patch("factory.gh_reads.subprocess.run", return_value=probe_result) as probe:
                with gh_reads.scope(journal, "dispatch") as reads:
                    visited = []
                    for number in gh_reads.items(range(1, 7)):
                        visited.append(number)
                        with lifecycle.scope(journal, "ticket", ticket=number), gh_reads.item(number):
                            command = ["gh", "issue", "view", str(number)]
                            gh_reads.run(command, lambda number=number, command=command: subprocess.CompletedProcess(
                                command, int(number < 3), "{}", "connection refused" if number < 3 else "",
                            ))
                            gh_reads.run(["gh", "issue", "edit", str(number)], write)
                    # Another stage touching the same ticket must not double-count its deferral.
                    with gh_reads.item(3):
                        gh_reads.run(["gh", "issue", "edit", "3"], write)
                    self.assertEqual((reads.reads, reads.failed_reads, reads.skipped), (3, 2, 3))
                self.assertEqual(probe.call_count, 2, "a refused operation is not another provider failure")
            self.assertEqual(visited, [1, 2, 3], "unvisited work must not be enumerated as skipped")
            write.assert_not_called()
            rows = lifecycle.read_events(journal)
            skips = [row for row in rows if row.get("event") == "gh-read-skipped"]
            self.assertEqual([(row["ticket"], row["code"]) for row in skips], [
                (1, "gh_read_failed"), (2, "gh_read_failed"), (3, "gh_read_failed"),
            ])
            self.assertEqual((skips[-1]["reason"], skips[-1]["deferred"]),
                             ("gh_reads_unavailable", True))
            [summary] = [row for row in rows if row.get("event") == "pass-summary"]
            self.assertEqual((summary["reads"], summary["failed_reads"], summary["skipped"]), (3, 2, 3))
            execution = next(row for row in runtime_events.project(journal)["executions"]
                             if row["ticket"] == 3)
            self.assertEqual((execution["outcome"], execution["reason"]),
                             ("mechanism_failure", "gh_read_failed"))

    def test_ticket_and_pr_failure_aliases_survive_stage_changes(self):
        for initial, later in (
            ({"pr": 70}, ({"ticket": 7, "pr": 70}, {"ticket": 7})),
            ({"ticket": 7, "pr": 70}, ({"pr": 70}, {"ticket": 7})),
        ):
            with self.subTest(initial=initial), tempfile.TemporaryDirectory() as directory:
                journal = Path(directory) / "events.jsonl"
                command = ["gh", "pr", "view", "70"]
                effects = []
                probe = subprocess.CompletedProcess([], 0, json.dumps({"resources": {
                    name: {"remaining": 5000, "reset": 4102444800}
                    for name in ("core", "graphql")
                }}), "")
                with mock.patch("factory.gh_reads.subprocess.run", return_value=probe):
                    with gh_reads.scope(journal, "dispatch"):
                        with gh_reads.item(**initial):
                            gh_reads.run(command, lambda command=command: subprocess.CompletedProcess(
                                command, 1, "", "connection refused"))
                        for identity in later:
                            with gh_reads.item(**identity):
                                gh_reads.run(["gh", "issue", "edit", "7"],
                                             lambda effects=effects: effects.append("failed work changed"))
                        with gh_reads.item(ticket=8, pr=80):
                            gh_reads.run(["gh", "issue", "edit", "8"],
                                         lambda effects=effects: effects.append("healthy work changed"))
                    with gh_reads.scope(journal, "dispatch"), gh_reads.item(ticket=7, pr=70):
                        gh_reads.run(["gh", "issue", "edit", "7"],
                                     lambda effects=effects: effects.append("next pass recovered"))
                self.assertEqual(effects, ["healthy work changed", "next pass recovered"])
                summaries = [row for row in lifecycle.read_events(journal)
                             if row.get("event") == "pass-summary"]
                self.assertEqual([(row["failed_reads"], row["skipped"]) for row in summaries],
                                 [(1, 1)])
