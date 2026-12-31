"""#389: a claim whose dispatcher was killed is released, not skipped forever."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, watch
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


class OrphanedClaimTest(unittest.TestCase):
    """The same recovery in process, one hazard at a time, with real git worktrees and locks."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {
            lifecycle.CONTEXT_ENV: "", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        }))
        self.cfg = config.Config(root, "acme/widgets", signoff=False)
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=root, REPO=self.cfg.repo, FACTORY=self.cfg.factory,
            EVENTS=self.cfg.factory / "events.jsonl", MAX_ACTIVE=1,
        ))
        self.enterContext(mock.patch.object(dispatch, "_ESCALATED", set()))
        self.issue = {
            "number": 7, "title": "ready ticket", "labels": [{"name": config.LABEL_AGENT}], "state": "OPEN",
            "assignees": [{"login": "Bot"}], "createdAt": "2026-01-01T00:00:00Z", "body": "",
        }
        self.claims, self.edits, self.picked = [], [], []
        self.edit_fails = False
        self.real_run = dispatch.run
        for name, value in {
            "gh_json": self.gh_json, "run": self.run_command, "host_claim_login": lambda: "bot",
            "host_claims": lambda n: self.claims, "open_blockers": lambda *a: [], "fairness_session": dict,
            "process_ticket": lambda issue, *a: self.picked.append(issue["number"]),
        }.items():
            self.enterContext(mock.patch.object(dispatch, name, value))
        self.log = self.enterContext(mock.patch.object(dispatch, "log"))

    def gh_json(self, args):
        if args[:2] == ["pr", "list"]:
            return []
        self.assertIn(args[:2], (["issue", "list"], ["issue", "view"]), args)
        row = json.loads(json.dumps(self.issue))
        return [row] if args[1] == "list" else row

    def run_command(self, cmd, *args, **kwargs):
        if cmd[0] == "git":
            return self.real_run(cmd, *args, **kwargs)
        if cmd[:3] == ["gh", "issue", "edit"]:
            if self.edit_fails:
                raise subprocess.CalledProcessError(1, cmd)
            self.edits.append(cmd[cmd.index("--repo") + 2:])
            if "--remove-assignee" in cmd:
                self.issue["assignees"] = []
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def claimed(self, execution="killed"):
        dispatch.record("claimed", ticket=7, execution_id=execution)

    def one_pass(self, dry_run=False):
        self.picked.clear()
        if dry_run:
            dispatch.ticket_pass(1, True)
        else:
            with lifecycle.scope(dispatch.EVENTS, "dispatcher", dispatcher=True, lazy=True):
                dispatch.ticket_pass(1, False)

    def rows(self, event):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == event]

    def worktree(self):
        wt = self.cfg.factory / "wt-7"
        wt.mkdir(parents=True)
        for args in (["init", "-q", "-b", "agent/7"], ["config", "user.name", "t"], ["config", "user.email", "t@t"],
                     ["commit", "-q", "--allow-empty", "-m", "base"]):
            subprocess.run(["git", *args], cwd=wt, check=True)
        return wt

    def assert_held(self):
        self.one_pass()
        self.assertEqual((self.edits, self.picked, self.rows("reclaim")), ([], [], []))

    def test_clean_orphan_is_released_journaled_and_ranked_in_the_same_pass(self):
        self.claimed()
        wt = self.worktree()
        (wt / ".factory-prompt.md").write_text("the dispatcher's own file is not unfinished work")
        self.one_pass()
        self.assertEqual(self.edits, [["--remove-assignee", "@me"]])
        self.assertEqual([row["ticket"] for row in self.rows("reclaim")], [7])
        self.assertEqual(self.picked, [7])
        self.assertEqual(self.rows("claim-orphaned"), [])

    def test_kill_before_the_claimed_row_is_recovered_from_the_claim_decision(self):
        dispatch.record_claim_decision(7, True, None)
        self.one_pass()
        self.assertEqual(self.picked, [7])

    def test_reconciled_interruption_is_an_orphan_but_a_finished_attempt_is_not(self):
        def exited(outcome):
            return {"event": "lifecycle", "kind": "exit", "ticket": 7, "execution_id": "killed",
                    "outcome": outcome, "at": lifecycle._now()}

        for outcome in ("interrupted", "unknown", "mechanism_failure"):
            with self.subTest(outcome=outcome):
                self.claimed()
                lifecycle.append(dispatch.EVENTS, exited(outcome))
                self.assertEqual(dispatch.orphaned_claim(7, lifecycle.read_events(dispatch.EVENTS)), "interrupted")
        # Another execution's exit, or any other row, says nothing about this claim.
        for execution in ("an-other", "other"):
            lifecycle.append(dispatch.EVENTS, {**exited("completed"), "execution_id": execution})
        for kind in ("child_exit", "lock_acquired"):
            lifecycle.append(dispatch.EVENTS, {**exited(None), "kind": kind})
        dispatch.record("scheduling", ticket=7)
        self.assertEqual(dispatch.orphaned_claim(7, lifecycle.read_events(dispatch.EVENTS)), "interrupted")
        lifecycle.append(dispatch.EVENTS, exited("completed"))
        self.assert_held()
        self.assertEqual(self.rows("claim-orphaned"), [])

    def test_only_a_won_claim_decision_proves_a_local_claim(self):
        for stage, chosen in (("admit", "claimed"), ("review", "claimed"), ("claim", "blocked"), ("claim", "lost")):
            lifecycle.append(dispatch.EVENTS, {"event": "decision", "ticket": 7, "stage": stage, "chosen": chosen})
        self.assertEqual(dispatch.orphaned_claim(7, lifecycle.read_events(dispatch.EVENTS)), "unproven")

    def test_every_listed_orphan_is_handled(self):
        numbers = (6, 7001, 7002)  # 6 is not an orphan
        for n in numbers[1:]:
            dispatch.record("claimed", ticket=n, execution_id="killed")
        rows = [{**self.issue, "number": n, "assignees": [{"login": "bot"}] if n > 6 else []} for n in numbers]
        gh = self.gh_json

        def gh_json(args):
            return json.loads(json.dumps(rows)) if args[1] == "list" else {**gh(args), "assignees": [{"login": "bot"}]}

        with mock.patch.object(dispatch, "gh_json", side_effect=gh_json):
            dispatch.reclaim_orphans(dispatch.frontier(), True)
            for n in numbers[1:]:
                self.log.assert_any_call(f"#{n}: would reclaim (dispatcher killed during its claim)")
            self.assertEqual(dispatch.reclaim_orphans(dispatch.frontier(), False), set(numbers[1:]))
        self.assertEqual([row["ticket"] for row in self.rows("reclaim")], list(numbers[1:]))

    def test_dry_run_leaves_an_unreleasable_orphan_unplanned(self):
        for event in ({"event": "escalate"}, {"event": "reclaim"}):
            with self.subTest(event=event):
                self.claimed()
                dispatch.record(event["event"], ticket=7)
                self.one_pass(dry_run=True)
                self.assertEqual(self.picked, [])
        self.assertFalse([call for call in self.log.call_args_list if "would" in call.args[0]])

    def test_approved_ticket_waiting_for_its_merge_stays_assigned(self):
        self.claimed()
        dispatch.record("approved", ticket=7)
        self.assert_held()
        self.assertEqual(self.rows("claim-orphaned"), [])

    def test_other_assignees_are_never_released(self):
        self.claimed()
        for logins in (["alice"], ["zoe"], ["bot", "alice"]):
            with self.subTest(logins=logins):
                self.issue["assignees"] = [{"login": login} for login in logins]
                self.assert_held()
        self.assertEqual(self.rows("claim-orphaned"), [])

    def test_unreadable_login_holds_the_ticket_without_failing_the_pass(self):
        self.claimed()
        with mock.patch.object(dispatch, "host_claim_login", side_effect=subprocess.CalledProcessError(1, "gh")):
            self.assert_held()

    def test_live_lock_holds_the_ticket(self):
        self.claimed()
        with dispatch.ticket_lock(7).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(dispatch.reclaim_orphan(7), "assigned")
            [issue] = dispatch.frontier()
        self.assertEqual(issue["held"], "assigned")
        self.assertNotIn("orphaned", issue)
        self.assertEqual(self.edits, [])

    def test_state_changed_since_the_frontier_read_is_left_alone(self):
        self.claimed()
        for change in ({"state": "CLOSED"}, {"state": "UNKNOWN"}, {"labels": []}, {"assignees": [{"login": "alice"}]}):
            with self.subTest(change=change), mock.patch.dict(self.issue, change):
                self.assertEqual(dispatch.reclaim_orphan(7), "assigned")
        with mock.patch.dict(self.issue, {"assignees": []}):
            self.assertEqual(dispatch.reclaim_orphan(7), "assigned")
        self.cfg.host_name = "tank"
        for host, hours in (("ultron", 0), ("ultron", 9), ("tank", 0)):
            with self.subTest(host=host, hours=hours):
                self.host_claim(host, hours)
                self.assertEqual(dispatch.reclaim_orphan(7), "assigned")
        # A foreign claim or label that lands after the frontier read still wins.
        self.host_claim("tank", 9)
        with mock.patch.dict(self.issue, {"labels": [{"name": config.LABEL_AGENT}, {"name": "host:ultron"}]}):
            self.assertEqual(dispatch.reclaim_orphan(7), "assigned")
        with mock.patch.dict(self.issue, {"assignees": [{"login": "alice"}]}):
            self.assertEqual(dispatch.reclaim_orphan(7), "assigned")
        self.assertEqual((self.edits, self.rows("reclaim")), ([], []))

    def host_claim(self, host, hours, nonce="n1"):
        at = datetime.now(UTC) - timedelta(hours=hours)
        self.claims = [{"id": 1, "host": host, "nonce": nonce, "at": at.isoformat(), "heartbeat": at, "created": at}]

    def child(self):
        lifecycle.append(dispatch.EVENTS, {
            "event": "lifecycle", "kind": "child_start", "ticket": 7, "execution_id": "killed",
            "at": lifecycle._now(), "child_process": {"pid": 4242},
        })

    def test_worker_not_confirmed_dead_holds_the_claim_and_is_reported(self):
        self.claimed()
        self.child()
        for _ in range(2):
            self.assert_held()  # `{"pid": 4242}` carries no identity, so its state is unknown
        self.assertEqual([row["state"] for row in self.rows("claim-orphaned")], ["unverified"] * 2)
        self.assertEqual(len(self.watch_keys()), 1)
        with mock.patch.object(lifecycle, "_process_state", return_value="alive"):
            self.assert_held()
        self.assertEqual(self.watch_keys(), [], "a live worker is not an orphan")
        with mock.patch.object(lifecycle, "_process_state", return_value="dead"):
            self.one_pass()
        self.assertEqual(self.picked, [7])

    def test_own_expired_host_claim_is_checked_and_journaled_once_per_election(self):
        self.cfg.host_name = "tank"
        self.host_claim("tank", 9)
        # Killed after, or before, it assigned.
        for nonce, assignees in (("n2", [{"login": "bot"}]), ("n1", []), ("n3", [])):
            with self.subTest(nonce=nonce):
                self.issue["assignees"] = assignees
                self.host_claim("tank", 9, nonce=nonce)
                dispatch.record("claimed", ticket=7, execution_id="killed", claim_nonce=self.claims[0]["nonce"])
                for _ in range(2):
                    self.one_pass()
                    self.assertEqual(self.picked, [7])
                self.assertEqual([row["claim_nonce"] for row in self.rows("reclaim")].count(self.claims[0]["nonce"]), 1)
        self.assertEqual(self.edits, [], "the shared assignee stays until a replacement is elected")

    def test_own_expired_host_claim_holds_while_its_worker_may_run(self):
        self.cfg.host_name = "tank"
        self.host_claim("tank", 9)
        self.issue["assignees"] = []
        self.claimed()
        self.child()
        self.assert_held()
        self.assertEqual([row["state"] for row in self.rows("claim-orphaned")], ["unverified"])
        with mock.patch.object(lifecycle, "_process_state", return_value="alive"):
            self.assert_held()
            self.assertEqual(dispatch.frontier()[0]["held"], "interrupted host claim; worker running")
        self.assertEqual(len(self.rows("claim-orphaned")), 1)

    def test_own_expired_host_claim_mid_merge_escalates(self):
        self.cfg.host_name = "tank"
        self.host_claim("tank", 9)
        self.claimed()
        wt = self.worktree()
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True)
        (wt / ".git" / "MERGE_HEAD").write_text(head.stdout)
        with mock.patch.object(dispatch, "escalate") as escalate:
            self.one_pass()
        self.assertEqual((self.picked, self.rows("reclaim")), ([], []))
        self.assertEqual(escalate.call_args.kwargs, {"code": "orphaned_claim"})
        self.assertIn("is mid-merge", escalate.call_args.args[1])

    def test_a_clear_pass_between_sightings_resets_the_watch_signal(self):
        def unassigned():
            return mock.patch.dict(self.issue, {"assignees": []})

        def unlabeled():
            return mock.patch.object(dispatch, "list_issues", return_value=[])

        @contextmanager
        def live_lock(slots):
            with mock.patch.object(dispatch, "MAX_ACTIVE", slots), dispatch.ticket_lock(7).open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield

        self.assert_held()
        for clear in (unassigned, unlabeled, lambda: live_lock(2), lambda: live_lock(1)):
            with self.subTest(clear=clear):
                self.assert_held()
                self.assertEqual(len(self.watch_keys()), 1)
                cleared = len(self.rows("claim-cleared"))
                with clear():
                    self.one_pass()
                    self.one_pass()
                self.assertEqual(self.watch_keys(), [], "resolved, so no longer reportable")
                self.assertEqual(len(self.rows("claim-cleared")), cleared + 1)
                self.assert_held()
                self.assertEqual(self.watch_keys(), [], "separated sightings are not a persistent orphan")

    def test_mid_pass_refresh_clears_a_resolved_sighting(self):
        self.assert_held()
        found = dispatch.frontier()
        with mock.patch.dict(self.issue, {"assignees": []}):
            self.one_pass(dry_run=True)
            self.assertEqual(self.rows("claim-cleared"), [], "a dry run writes nothing")
        with mock.patch.object(dispatch, "WATCH_POLL", 0), \
                mock.patch.object(dispatch, "frontier", side_effect=[found, []]):
            self.one_pass()
        self.assertEqual(len(self.rows("claim-orphaned")), 2)
        self.assertEqual([row["ticket"] for row in self.rows("claim-cleared")], [7])
        self.assertEqual(self.watch_keys(), [])

    def test_named_host_without_a_claim_comment_recovers_only_its_own_claim(self):
        self.cfg.host_name = "tank"
        self.assert_held()
        self.assertEqual([row["state"] for row in self.rows("claim-orphaned")], ["unproven"])
        self.claimed()
        self.one_pass()
        self.assertEqual(self.picked, [7])

    def test_unfinished_worktree_escalates_and_is_kept(self):
        def dirty(wt):
            (wt / "half.txt").write_text("half")

        def merging(wt):
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True)
            (wt / ".git" / "MERGE_HEAD").write_text(head.stdout)

        def broken(wt):
            (wt / ".git" / "HEAD").unlink()

        def no_git(wt):
            (wt / ".git").rename(wt / "git")

        for damage, reason in ((dirty, "has uncommitted changes"), (merging, "is mid-merge"),
                               (broken, "is unreadable"), (no_git, "is not a git worktree")):
            with self.subTest(reason=reason):
                wt = self.worktree()
                damage(wt)
                self.edits.clear()
                self.issue["assignees"] = [{"login": "bot"}]
                self.claimed()
                self.one_pass(dry_run=True)
                self.assertEqual((self.edits, self.picked), ([], []))
                self.one_pass()
                self.assertEqual(self.picked, [])
                self.assertEqual(self.edits, [["--remove-assignee", "@me", "--remove-label", config.LABEL_AGENT,
                                               "--add-label", config.LABEL_HUMAN]])
                row = self.rows("escalate")[-1]
                self.assertEqual(row["code"], "orphaned_claim")
                self.assertIn(reason, row["reason"])
                self.assertTrue(wt.is_dir())
                self.assertEqual(self.rows("reclaim"), [])
                wt.rename(self.cfg.factory / f"kept-{damage.__name__}")

    def test_blocked_orphan_is_released_but_not_ranked(self):
        self.claimed()
        with mock.patch.object(dispatch, "open_blockers", return_value=[3]):
            self.one_pass()
        self.assertEqual(self.edits, [["--remove-assignee", "@me"]])
        self.assertEqual(self.picked, [])

    def test_orphan_found_by_a_mid_pass_refresh_is_reclaimed(self):
        self.claimed()
        found = dispatch.frontier()
        with mock.patch.object(dispatch, "WATCH_POLL", 0), \
                mock.patch.object(dispatch, "frontier", side_effect=[[], found]):
            self.one_pass()
        self.assertEqual(self.edits, [["--remove-assignee", "@me"]])
        self.assertEqual(self.picked, [7])

    def test_dry_run_plans_the_reclaim_without_writing(self):
        self.claimed()
        before = lifecycle.read_events(dispatch.EVENTS)
        self.one_pass(dry_run=True)
        self.assertEqual((self.edits, self.picked), ([], [7]))
        self.assertEqual(lifecycle.read_events(dispatch.EVENTS), before)
        self.log.assert_any_call("#7: would reclaim (dispatcher killed during its claim)")

    def watch_keys(self):
        with mock.patch.object(watch, "failed_units", return_value=[]), \
                mock.patch.object(watch, "runtime_errors", return_value=[]):
            found = watch.signals(self.cfg, lifecycle.read_events(dispatch.EVENTS))
        return [signal for signal in found if signal["kind"] == "orphaned-claim"]

    def test_watch_files_a_claim_stuck_for_more_than_one_pass_until_it_is_recovered(self):
        self.claimed()
        self.edit_fails = True
        self.one_pass()
        self.assertEqual(self.picked, [])
        self.assertEqual(self.watch_keys(), [], "one pass may still recover it")
        self.one_pass()
        [signal] = self.watch_keys()
        self.assertIn("#7", signal["excerpt"])
        self.assertEqual(signal["latest"], self.rows("claim-orphaned")[-1]["at"])
        self.assertIn("orphaned-claim", watch.body(signal, self.cfg.repo))
        self.edit_fails = False
        self.one_pass()
        self.assertEqual(self.picked, [7])
        self.assertEqual(self.watch_keys(), [])

    def test_escalation_that_never_reached_github_is_reported_not_reworked(self):
        self.claimed()
        dispatch.record("escalate", ticket=7, code="gate_failed", reason="gate failed")
        lifecycle.append(dispatch.EVENTS, {"event": "lifecycle", "kind": "exit", "ticket": 7, "outcome": "escalated",
                                           "execution_id": "killed", "at": lifecycle._now()})
        for _ in range(2):
            self.assert_held()
        self.assertEqual([row["state"] for row in self.rows("claim-orphaned")], ["escalated"] * 2)
        self.assertEqual(len(self.watch_keys()), 1)

    def test_repeated_sightings_within_one_pass_are_not_filed(self):
        for _ in range(3):
            dispatch.record("claim-orphaned", ticket=7, state="unproven", dispatcher_run_id="one")
        dispatch.record("claim-orphaned", ticket=8, state="unproven", dispatcher_run_id="two")
        self.assertEqual(self.watch_keys(), [])
        dispatch.record("claim-orphaned", ticket=7, state="unproven", dispatcher_run_id="two")
        dispatch.record("claim-orphaned", ticket=8, state="unproven", dispatcher_run_id="one")
        [signal] = self.watch_keys()
        self.assertIn("#7, #8", signal["excerpt"])


if __name__ == "__main__":
    unittest.main()
