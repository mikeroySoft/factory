"""#1163: the post-PR manager scans read each journal file once, not per ticket."""
import gzip
import json
import os
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from factory import dispatch, handoff, lifecycle, manage


class DispatchJournalReadsTest(unittest.TestCase):
    def test_post_pr_scans_read_each_file_once_and_see_mid_pass_appends(self):
        for manager in (None, ["unused-manager"]):
            with self.subTest(manager=manager), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                journal = root / "events.jsonl"
                cfg = SimpleNamespace(factory=root, repo="acme/widgets", manager=manager,
                                      manager_rounds=1, host_name=None, triage_host=None)
                tickets = (761, 752, 747)

                def rows(n, *, reason="original", request=None):
                    return [
                        {"event": "escalate", "ticket": n, "round": 2,
                         "packet": str(root / f"{n}.md"), "reason": reason,
                         "at": "2026-12-06T00:00:00Z", "probe": f"{n}-{reason}"},
                        {"event": "comment", "ticket": n, "kind": "handoff",
                         "request": request or f"{n}/2", "target": "@owner", "token": "done"},
                    ]

                journal.write_bytes(lifecycle._dump(rows(747)))
                for segment, n in ((1, 752), (2, 761), (8, 999)):
                    with gzip.open(root / f"events.jsonl.{segment}.gz", "wb") as output:
                        output.write(lifecycle._dump(rows(n)))
                opened, decoded = Counter(), Counter()
                path_open, gzip_open, loads = Path.open, gzip.open, json.loads

                def open_path(path, mode="r", *args, **kwargs):
                    if path == journal and mode == "rb":
                        opened[path.name] += 1
                    return path_open(path, mode, *args, **kwargs)

                def open_gzip(path, mode="rb", *args, **kwargs):
                    if mode == "rb":
                        opened[Path(path).name] += 1
                    return gzip_open(path, mode, *args, **kwargs)

                def decode(data, *args, **kwargs):
                    value = loads(data, *args, **kwargs)
                    if isinstance(value, dict) and "probe" in value:
                        decoded[value["probe"]] += 1
                    return value

                observed = []

                def observe(_cfg, n, escalation, **kwargs):
                    self.assertTrue(dispatch.lock_held(root / "locks" / f"{n}.lock"))
                    observed.append((n, escalation["reason"]))
                    if n == 761:
                        # A different writer changes a later ticket after the initial read.
                        lifecycle.append(journal, {"event": "generation", "ticket": 752,
                                                   "generation": 1, "intent": "resume"})
                        for row in rows(752, reason="appended", request="752/g1/2"):
                            lifecycle.append(journal, row)
                    return {"route": {"status": "selected", "owner": "@owner",
                                      "candidates": [], "source": "explicit"}, "pr_url": None}

                with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                     mock.patch.multiple(dispatch, cfg=cfg, FACTORY=root, EVENTS=journal, create=True), \
                     mock.patch.object(dispatch, "gh_json", return_value=[{"number": n} for n in tickets]), \
                     mock.patch.object(dispatch, "initiative_kind", return_value=False), \
                     mock.patch.object(dispatch, "run") as run, \
                     mock.patch.object(manage, "viability_pass"), \
                     mock.patch.object(manage, "frontier_pass"), \
                     mock.patch.object(handoff, "observe", side_effect=observe), \
                     mock.patch.object(Path, "open", open_path), \
                     mock.patch.object(gzip, "open", open_gzip), \
                     mock.patch.object(json, "loads", side_effect=decode):
                    manage.manage_pass()

                self.assertEqual(observed, [(761, "original"), (752, "appended"), (747, "original")])
                run.assert_not_called()  # Includes the receipt appended after the snapshot.
                self.assertEqual(opened, {"events.jsonl": 1, "events.jsonl.1.gz": 1,
                                          "events.jsonl.2.gz": 1, "events.jsonl.8.gz": 1})
                self.assertEqual(decoded, {f"{n}-original": 1 for n in (*tickets, 999)} |
                                 {"752-appended": 1})


if __name__ == "__main__":
    unittest.main()
