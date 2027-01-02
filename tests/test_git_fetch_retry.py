"""#1335: transient `git fetch` failures are retried before failing the pass or escalating."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from factory import dispatch, lifecycle
from tests import test_dispatch_lifecycle as smoke

FLUSH = "fatal: expected flush after ref listing"

# Fails the first `count` runs of exactly `argv`, logs every run of it, else runs the real git.
GIT = '''import json, os, sys
from pathlib import Path
plan = Path(__file__).with_name("git-plan.json")
p = json.loads(plan.read_text())
if sys.argv[1:] == p["argv"]:
    p["runs"] += 1
    plan.write_text(json.dumps(p))
    if p["runs"] <= p["count"]:
        print(p["error"], file=sys.stderr)
        raise SystemExit(128)
os.execv(p["git"], [p["git"], *sys.argv[1:]])
'''


class FetchRetryPassTest(unittest.TestCase):
    """Whole `factory dispatch` passes against a git whose fetch fails."""
    setUp = smoke.LocalCLI.setUp
    git = smoke.LocalCLI.git
    write_config = smoke.LocalCLI.write_config
    cli = smoke.LocalCLI.cli

    def fail_fetch(self, *argv, error=FLUSH, count=1):
        self.plan = self.bin / "git-plan.json"
        self.plan.write_text(json.dumps({
            "argv": ["fetch", *argv], "error": error, "count": count, "runs": 0, "git": shutil.which("git"),
        }))
        script = self.bin / "git"
        script.write_text(f"#!{sys.executable}\n{GIT}")
        script.chmod(0o755)

    def fetches(self):
        return json.loads(self.plan.read_text())["runs"]

    def events_named(self, name):
        return [row for row in lifecycle.read_events(self.events) if row.get("event") == name]

    def test_transient_ticket_fetch_failure_does_not_escalate(self):
        self.fail_fetch("origin")
        self.cli("dispatch", "--ticket", "7")
        self.assertGreater(self.fetches(), 1)
        self.assertEqual(self.events_named("escalate"), [])
        self.assertTrue(self.events_named("approved"))
        [retry] = self.events_named("git-fetch-transient")
        self.assertEqual((retry["command"], retry["attempt"], retry["delay"]), ("git fetch origin", 1, 2))
        self.assertIn(FLUSH, retry["reason"])

    def test_transient_pin_fetch_failure_does_not_fail_the_pass(self):
        self.fail_fetch("origin", "main")
        self.cli("dispatch")
        self.assertGreater(self.fetches(), 1)
        # Journaled in the root's own journal although the pass was not configured yet.
        [retry] = self.events_named("git-fetch-transient")
        self.assertEqual((retry["command"], retry["attempt"]), ("git fetch origin main", 1))

    def test_authentication_failure_escalates_without_a_retry(self):
        self.fail_fetch("origin", error="fatal: Authentication failed for 'https://github.com/o/r/'", count=99)
        self.cli("dispatch", "--ticket", "7", expected=1)
        self.assertEqual(self.fetches(), 1)
        self.assertEqual([row["code"] for row in self.events_named("escalate")], ["dispatcher_error"])
        self.assertEqual(self.events_named("git-fetch-transient"), [])


class GitFetchTest(unittest.TestCase):
    def fetch(self, *errors, returncode=128):
        """Run one `git_fetch` whose attempts fail with `errors`, then succeed."""
        cmd = ["git", "fetch", "origin", "main"]
        done = subprocess.CompletedProcess(cmd, 0, "", "")
        failures = [subprocess.CalledProcessError(returncode, cmd, "", error) for error in errors]
        with mock.patch.object(dispatch, "run", side_effect=[*failures, done]) as run, \
                mock.patch.object(dispatch, "_CANCEL") as cancel, \
                mock.patch.object(dispatch, "log") as log, \
                mock.patch.object(dispatch, "record") as record:
            try:
                dispatch.git_fetch("origin", "main", cwd=Path("/repo"))
                raised = None
            except subprocess.CalledProcessError as exc:
                raised = exc
        self.assertTrue(all(call == mock.call(cmd, cwd=Path("/repo")) for call in run.call_args_list))
        self.waits = [call.args[0] for call in cancel.wait.call_args_list]
        self.logs = [call.args[0] for call in log.call_args_list]
        self.rows = [call.kwargs for call in record.call_args_list]
        return run.call_count, raised, failures

    def test_attempts_and_total_wait_are_bounded(self):
        runs, raised, failures = self.fetch(*[FLUSH] * 10)
        self.assertEqual(runs, 3)
        self.assertEqual(self.waits, [2, 8])
        self.assertIs(raised, failures[2])  # callers see git's own last error, as before
        self.assertEqual([(row["attempt"], row["delay"]) for row in self.rows], [(1, 2), (2, 8), (3, None)])
        self.assertEqual(self.logs, [
            "git fetch origin main: transient failure on attempt 1 of 3; retrying in 2s",
            "git fetch origin main: transient failure on attempt 2 of 3; retrying in 8s",
            "git fetch origin main: transient failure on attempt 3 of 3; giving up",
        ])

    def test_transient_failures_are_retried(self):
        for error in (
            FLUSH,
            "fatal: early EOF",
            "error: RPC failed; curl 56 recv failure",
            "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502",
            "fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 500",
            "error: RPC failed; HTTP 599",
            "fatal: unable to access 'https://github.com/o/r/': Received HTTP code 502 from proxy after CONNECT",
            "fatal: unable to access 'https://github.com/o/r/': CONNECT tunnel failed, response 503",
            "fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com",
            "ssh: Could not resolve hostname github.com: Temporary failure in name resolution",
            "Recv failure: Connection reset by peer",
            "fetch-pack: unexpected disconnect while reading sideband packet",
        ):
            with self.subTest(error=error):
                runs, raised, _ = self.fetch(error)
                self.assertEqual((runs, raised, self.waits), (2, None, [2]))

    def test_permanent_failures_are_not_retried(self):
        for error, returncode in (
            ("fatal: Authentication failed for 'https://github.com/o/r/'", 128),
            ("fatal: couldn't find remote ref main", 128),
            ("fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 403", 128),
            ("error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403", 128),
            ("error: RPC failed; HTTP 499", 128),
            ("error: RPC failed; HTTP 600", 128),
            ("fatal: unable to access 'https://github.com/o/r/': Received HTTP code 407 from proxy after CONNECT", 128),
            ("fatal: unable to access 'https://github.com/o/r/': CONNECT tunnel failed, response 407", 128),
            ("error: RPC failed; curl 56 Received HTTP code 407 from proxy after CONNECT", 128),
            ("error: RPC failed; curl 56 CONNECT tunnel failed, response 407", 128),
            (FLUSH, 1),
            (FLUSH, 129),
            (None, 128),
        ):
            with self.subTest(error=error, returncode=returncode):
                runs, raised, failures = self.fetch(error, returncode=returncode)
                self.assertEqual((runs, self.waits, self.logs, self.rows), (1, [], [], []))
                self.assertIs(raised, failures[0])

    def test_permanent_failure_after_a_transient_one_stops_the_retries(self):
        runs, raised, failures = self.fetch(FLUSH, "fatal: Authentication failed", FLUSH)
        self.assertEqual((runs, self.waits), (2, [2]))
        self.assertIs(raised, failures[1])


if __name__ == "__main__":
    unittest.main()
