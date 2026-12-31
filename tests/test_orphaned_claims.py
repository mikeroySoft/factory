"""#389: a claim whose dispatcher was killed is released, not skipped forever."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import unittest

from factory import lifecycle
from tests import test_dispatch_lifecycle as smoke

# Issue assignment is the state under test; everything else goes to the shared stand-in.
GH = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
p = Path(os.environ["SMOKE_STATE"])
s = json.loads(p.read_text())
a = sys.argv[1:]
def issue(n):
    return {"number": int(n), "title": "local change", "body": "Acceptance: make the local change", "comments": [],
            "labels": [{"name": name} for name in s["issues"][n]["labels"]], "state": "OPEN",
            "assignees": [{"login": login} for login in s["issues"][n]["assignees"]],
            "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "v1"}
if a == ["api", "user"]:
    print(json.dumps({"login": "bot"}))
elif a[:2] == ["issue", "list"]:
    print(json.dumps([issue(n) for n in s["issues"]]))
elif a[:2] == ["issue", "view"]:
    print(json.dumps(issue(a[2])))
elif a[:2] == ["issue", "edit"]:
    row = s["issues"][a[2]]
    for flag, value in zip(a, a[1:]):
        if flag.startswith(("--add-", "--remove-")):
            field = "labels" if flag.endswith("label") else "assignees"
            value = "bot" if value == "@me" else value
            row[field] = [v for v in row[field] if v != value] + ([value] if flag.startswith("--add-") else [])
            s["edits"].append([a[2], flag, value])
    p.write_text(json.dumps(s))
else:
    os.execv(sys.executable, [sys.executable, os.environ["SMOKE_GH"], *a])
'''

# The first run blocks like a worker mid-attempt; a later one returns at once.
WORKER = '''import os, sys, time
from pathlib import Path
started = Path(sys.argv[1])
first = not started.exists()
part = started.with_suffix(".part")
part.write_text(str(os.getpid()))
part.replace(started)
if first:
    time.sleep(120)
'''


class KilledDispatcherTest(unittest.TestCase):
    setUp = smoke.LocalCLI.setUp
    git = smoke.LocalCLI.git
    write_config = smoke.LocalCLI.write_config
    commit_config = smoke.LocalCLI.commit_config
    cli = smoke.LocalCLI.cli

    def edits(self, n):
        return [edit[1:] for edit in json.loads(self.state.read_text())["edits"] if edit[0] == str(n)]

    def test_sigterm_orphan_is_reclaimed_but_live_claim_is_held(self):
        shared = self.base / "shared-gh.py"
        shared.write_text(smoke.GH)
        (self.bin / "gh").write_text(GH)
        self.env["SMOKE_GH"] = str(shared)
        self.state.write_text(json.dumps({"edits": [], "issues": {
            "7": {"labels": ["ready-for-agent"], "assignees": []},
            "8": {"labels": ["ready-for-agent"], "assignees": ["bot"]},
        }}))
        started = self.base / "worker.pid"
        self.worker.write_text(WORKER)
        self.write_config(worker=[sys.executable, str(self.worker), str(started)])
        self.commit_config()

        # #8 is claimed by a live pipeline: same journal evidence as an orphan, but its lock is held.
        locks = self.repo / ".factory" / "locks"
        locks.mkdir(parents=True)
        live = (locks / "8.lock").open("w")
        self.addCleanup(live.close)
        fcntl.flock(live, fcntl.LOCK_EX)
        lifecycle.append(self.events, {"at": lifecycle._now(), "event": "claimed", "ticket": 8,
                                       "execution_id": "live"})

        log = self.base / "dispatch.log"
        with log.open("w") as out:
            dispatcher = subprocess.Popen([sys.executable, "-m", "factory", "dispatch"], cwd=self.repo,
                                          env=self.env, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(dispatcher.wait)
        self.addCleanup(dispatcher.kill)
        deadline = time.monotonic() + 60
        while not started.exists():
            self.assertIsNone(dispatcher.poll(), log.read_text())
            self.assertLess(time.monotonic(), deadline, log.read_text())
            time.sleep(0.05)
        worker = int(started.read_text())
        identity = lifecycle._identity(worker)

        def stop_worker():
            if lifecycle._process_state(identity) == "alive":
                os.killpg(worker, signal.SIGKILL)

        self.addCleanup(stop_worker)
        dispatcher.send_signal(signal.SIGTERM)
        self.assertEqual(dispatcher.wait(timeout=30), -signal.SIGTERM)
        self.assertEqual(self.edits(7), [["--add-assignee", "bot"]], "killed after the claim, before any release")

        # The worker outlived its dispatcher: a second one must not share its worktree.
        self.cli("dispatch")
        self.assertEqual(self.edits(7), [["--add-assignee", "bot"]])

        stop_worker()
        deadline = time.monotonic() + 30
        while lifecycle._process_state(identity) == "alive":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        result = self.cli("dispatch")

        self.assertEqual(self.edits(7)[:3], [["--add-assignee", "bot"], ["--remove-assignee", "bot"],
                                             ["--add-assignee", "bot"]], result.stdout)
        story = [row["event"] for row in lifecycle.read_events(self.events)
                 if row.get("ticket") == 7 and row.get("event") in {"claimed", "reclaim"}]
        self.assertEqual(story, ["claimed", "reclaim", "claimed"])
        self.assertEqual(self.edits(8), [])
        self.assertIn("#8: skipped (assigned)", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
