"""#1218: transient failures on landing and watch filing-state reads are retried."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, watch


class LandWatchReadRetryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(root, "acme/widgets", release_auto=False)
        self.enterContext(mock.patch.dict(dispatch.__dict__))
        dispatch.configure(self.cfg)
        self.calls = root / "calls.jsonl"
        self.remaining = root / "remaining"
        self.error = root / "error"
        self.response = root / "response"
        self.set_failure("HTTP 504: 504 Gateway Timeout", 1)
        self.response.write_text("[]")
        gh = root / "gh"
        gh.write_text(f"#!{sys.executable}\n" + '''import json
import sys
from pathlib import Path
root = Path(__file__).parent
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
remaining = int((root / "remaining").read_text())
if remaining:
    (root / "remaining").write_text(str(remaining - 1))
    print((root / "error").read_text(), file=sys.stderr)
    sys.exit(1)
print((root / "response").read_text())
''')
        gh.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": f"{root}{os.pathsep}{os.environ['PATH']}", lifecycle.CONTEXT_ENV: "",
        }))
        self.sleep = self.enterContext(mock.patch.object(dispatch.time, "sleep"))
        self.enterContext(mock.patch.object(config, "load", return_value=self.cfg))
        self.enterContext(mock.patch.object(config, "engine_commit", return_value=None))
        self.enterContext(mock.patch.object(config, "engine_target", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "pin_root", return_value=[]))
        self.enterContext(mock.patch.object(dispatch, "github_preflight", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "sync_pass"))
        self.enterContext(mock.patch("factory.learn.promote_pass"))

    def set_failure(self, error, count):
        self.remaining.write_text(str(count))
        self.error.write_text(error)

    def commands(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def rows(self):
        return lifecycle.read_events(dispatch.EVENTS)

    def prepare_watch(self):
        now = datetime.now(UTC)
        dispatch.record("watch", fingerprint="recurring", issue=998,
                        repo="mikeroySoft/factory", at=(now - timedelta(hours=1)).isoformat())
        self.response.write_text(json.dumps({"state": "OPEN", "closedAt": None, "body": "evidence"}))
        self.enterContext(mock.patch.object(watch, "signals", return_value=[{
            "fingerprint": "recurring", "latest": now.isoformat(),
        }]))

    def test_land_pass_recovers_from_504_with_rc_zero(self):
        self.assertEqual(dispatch.main(["--land-only"]), 0)
        commands = self.commands()
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], commands[1])
        self.assertEqual(commands[0][:2], ["pr", "list"])
        retries = [row for row in self.rows() if row["event"] == "github-read-retry"]
        self.assertEqual(len(retries), 1)
        self.assertIn("HTTP 504", retries[0]["reason"])
        self.assertEqual(retries[0]["delay"], 1)
        self.assertEqual(retries[0]["attempt"], 1)
        self.sleep.assert_called_once_with(1)

    def test_watch_run_pass_recovers_from_504_without_duplicate_filing(self):
        self.prepare_watch()
        self.assertEqual(watch.main([]), 0)
        commands = self.commands()
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], commands[1])
        self.assertEqual(commands[0][:3], ["issue", "view", "998"])
        self.assertEqual(commands[0][-1], "state,closedAt,body")
        retries = [row for row in self.rows() if row["event"] == "github-read-retry"]
        self.assertEqual(len(retries), 1)
        self.assertIn("HTTP 504", retries[0]["reason"])
        self.assertEqual(len([row for row in self.rows() if row["event"] == "watch"]), 1)

    def test_exhausted_retries_still_raise_and_journal_failure(self):
        for stage in ("land", "watch"):
            with self.subTest(stage=stage):
                self.calls.unlink(missing_ok=True)
                dispatch.EVENTS.unlink(missing_ok=True)
                self.sleep.reset_mock()
                self.set_failure("HTTP 504: 504 Gateway Timeout", 10)
                if stage == "watch":
                    self.prepare_watch()
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    watch.main([]) if stage == "watch" else dispatch.main(["--land-only"])
                self.assertIn("HTTP 504", caught.exception.stderr)
                self.assertEqual(len(self.commands()), 3)
                self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])
                retries = [row for row in self.rows() if row["event"] == "github-read-retry"]
                self.assertEqual([row["attempt"] for row in retries], [1, 2])
                self.assertTrue(all("HTTP 504" in row["reason"] for row in retries))
                failures = [row for row in self.rows() if row.get("kind") == "exit"
                            and row.get("outcome") == "unknown"
                            and row.get("reason", "").startswith("CalledProcessError:")]
                self.assertTrue(any(row["stage"] == ("watch" if stage == "watch" else "landing")
                                    for row in failures))

    def test_server_and_connection_failures_recover(self):
        for error in ("HTTP 500: Internal Server Error", "HTTP 502: Bad Gateway",
                      "HTTP 503: Service Unavailable", "HTTP 599: server error",
                      "error connecting to api.github.com",
                      "dial tcp: lookup api.github.com: no such host",
                      "read: connection reset by peer", "connect: connection refused"):
            with self.subTest(error=error):
                self.calls.unlink(missing_ok=True)
                self.set_failure(error, 1)
                self.assertEqual(dispatch.main(["--land-only"]), 0)
                self.assertEqual(len(self.commands()), 2)

    def test_non_transient_errors_and_bad_json_are_not_retried(self):
        for stage in ("land", "watch"):
            for error in ("HTTP 400: Bad Request", "HTTP 401: Unauthorized", "HTTP 403: Forbidden",
                          "HTTP 404: Not Found", "HTTP 429: Too Many Requests",
                          "HTTP 422: error connecting an invalid resource", "unknown flag: --json", None):
                with self.subTest(stage=stage, error=error):
                    self.calls.unlink(missing_ok=True)
                    self.sleep.reset_mock()
                    self.set_failure(error or "", 1 if error else 0)
                    if stage == "watch":
                        self.prepare_watch()
                    if error is None:
                        self.response.write_text("not JSON")
                    expected = subprocess.CalledProcessError if error else json.JSONDecodeError
                    with self.assertRaises(expected):
                        watch.main([]) if stage == "watch" else dispatch.main(["--land-only"])
                    self.assertEqual(len(self.commands()), 1)
                    self.sleep.assert_not_called()

    def test_land_dry_run_recovers_without_journaling(self):
        self.assertEqual(dispatch.main(["--land-only", "--dry-run"]), 0)
        self.assertEqual(len(self.commands()), 2)
        self.assertEqual(self.rows(), [])
        self.sleep.assert_called_once_with(1)

    def test_http_status_boundaries_are_not_retried(self):
        for stage in ("land", "watch"):
            for status in (499, 600, 601):
                with self.subTest(stage=stage, status=status):
                    self.calls.unlink(missing_ok=True)
                    self.sleep.reset_mock()
                    self.set_failure(f"HTTP {status}: error connecting", 10)
                    if stage == "watch":
                        self.prepare_watch()
                    with self.assertRaises(subprocess.CalledProcessError):
                        watch.main([]) if stage == "watch" else dispatch.main(["--land-only"])
                    self.assertEqual(len(self.commands()), 1)
                    self.sleep.assert_not_called()

    def test_final_attempt_recovers_after_two_transient_failures(self):
        for stage in ("land", "watch"):
            with self.subTest(stage=stage):
                self.calls.unlink(missing_ok=True)
                dispatch.EVENTS.unlink(missing_ok=True)
                self.sleep.reset_mock()
                self.set_failure("HTTP 504: 504 Gateway Timeout", 2)
                if stage == "watch":
                    self.prepare_watch()
                result = watch.main([]) if stage == "watch" else dispatch.main(["--land-only"])
                self.assertEqual(result, 0)
                self.assertEqual(len(self.commands()), 3)
                self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])
                retries = [row for row in self.rows() if row["event"] == "github-read-retry"]
                self.assertEqual([row["attempt"] for row in retries], [1, 2])
                self.assertEqual([row["delay"] for row in retries], [1, 2])

    def test_unscoped_gh_json_does_not_retry(self):
        with self.assertRaises(subprocess.CalledProcessError):
            dispatch.gh_json(["issue", "list", "--repo", self.cfg.repo, "--json", "number"])
        self.assertEqual(len(self.commands()), 1)
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
