"""#1160: a failed refill is visible before siblings drain, and admission retries."""
from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle
from tests.test_schedule import REPO, ticket


class RefillFailureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        cfg = config.Config(root=Path(temp.name), repo=REPO, max_active=4,
                            host_name="tank", mutation_slots=1)
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=REPO, FACTORY=cfg.factory,
            EVENTS=cfg.factory / "events.jsonl", MAX_ACTIVE=4, WATCH_POLL=0.01,
        ))
        self.enterContext(patch.object(dispatch, "fairness_session", return_value={}))
        self.enterContext(patch.object(dispatch, "log"))
        self.enterContext(patch.object(dispatch, "host_claims", return_value=[]))
        self.enterContext(patch.object(dispatch, "open_blockers", return_value=[]))
        self.started = {n: threading.Event() for n in range(1, 7)}
        self.release = {n: threading.Event() for n in range(1, 7)}
        self.clock = 100.0
        self.enterContext(patch.object(dispatch.time, "monotonic", side_effect=lambda: self.clock))
        self.enterContext(patch.object(dispatch.time, "time", return_value=1000.0))

    def rows(self, *numbers):
        return [ticket(n, f"2026-01-{n:02d}", body="unbound",
                       labels=("ready-for-agent", "host:tank")) for n in numbers]

    def work(self, issue, *_args):
        n = issue["number"]
        with dispatch.ticket_lock(n).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            issue["_factory_admitted"].set()
            self.started[n].set()
            if not self.release[n].wait(2):
                raise AssertionError(f"worker {n} never released")

    def test_rate_limited_issue_list_retries_after_reset_with_two_workers_running(self):
        reads, polls = [], []
        real_wait = dispatch.wait
        error = subprocess.CalledProcessError(
            1, ["gh", "issue", "list"],
            stderr="GraphQL: API rate limit already exceeded for user ID 123",
        )

        def github(args, **_kwargs):
            if args == ["api", "rate_limit"]:
                return {"resources": {"graphql": {"remaining": 0, "reset": 1030},
                                      "core": {"remaining": 1000, "reset": 2000}}}
            self.assertEqual(args[:2], ["issue", "list"])
            reads.append(self.clock)
            if len(reads) == 2:
                raise error
            return self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)

        def poll(pending, **_kwargs):
            polls.append(self.clock)
            if len(polls) == 1:
                for n in (1, 2, 3, 4):
                    self.assertTrue(self.started[n].wait(1))
                self.release[1].set()
                self.release[2].set()
                completed = set()
                for future in pending:
                    if future.done():
                        completed.add(future)
                while len(completed) < 2:
                    done, _ = real_wait(pending - completed, timeout=1,
                                        return_when=dispatch.FIRST_COMPLETED)
                    self.assertTrue(done)
                    completed.update(done)
                return completed, pending - completed
            failures = [r for r in lifecycle.read_events(dispatch.EVENTS)
                        if r.get("event") == "scheduling" and r.get("reason") == "github_rate_limit"]
            self.assertEqual(len(failures), 1, "refill failure vanished behind worker join")
            self.assertEqual(failures[0]["remaining"], 2, "mutation_slots reduced admission capacity")
            self.assertEqual(failures[0]["reset_at"], 1030)
            self.assertFalse(self.release[3].is_set())
            self.assertFalse(self.release[4].is_set())
            if len(polls) == 2:
                self.assertEqual(reads, [100.0, 100.0])
                self.clock = 129.999
                return set(), pending
            if len(polls) == 3:
                self.assertEqual(reads, [100.0, 100.0], "retried before the API reset")
                self.clock = 130.0
                return set(), pending
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(1), "free slots did not refill after reset")
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=1)

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(reads, [100.0, 100.0, 130.0])
        self.assertFalse(any(r.get("event") == "escalate"
                             for r in lifecycle.read_events(dispatch.EVENTS)))


if __name__ == "__main__":
    unittest.main()
