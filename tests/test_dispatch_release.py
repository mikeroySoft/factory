"""Assignment lifetime and open-PR admission for #555."""
from __future__ import annotations

import copy
import io
import json
import subprocess
import unittest
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import decisions, generation, lifecycle, schedule
from tests import test_host_claims


class DispatchRelease(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def publishing(self, module):
        """A dispatcher whose publication opens PR #70, as GitHub would list it."""
        def publish(*args, **kwargs):
            self.github.open_prs = [{"number": 70}]
            return True

        self.enterContext(mock.patch.object(module, "push_and_pr", side_effect=publish))
        return module

    def after_ttl(self, module):
        clock = mock.patch.object(module, "datetime", wraps=datetime)
        self.enterContext(clock).now.return_value = datetime.now(UTC) + timedelta(hours=3)

    def cleared(self, module):
        return [(row["ticket"], row["login"], row["exit_path"])
                for row in lifecycle.read_events(module.EVENTS) if row.get("event") == "assignee-cleared"]

    def assert_not_dispatched(self, module, reason):
        before = copy.deepcopy((self.github.issue, self.github.comments))
        launched = list(self.launched)
        [issue] = module.frontier()
        self.assertEqual(issue.get("held"), reason)
        self.assertEqual(schedule.plan([issue], 1, repo=module.REPO, streak=0, experiments=0)["selected"], [])
        with mock.patch.object(module, "push_agent") as push:
            for forced in (False, True):
                module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=forced)
        push.assert_not_called()
        self.assertEqual(self.launched, launched)
        self.assertEqual((self.github.issue, self.github.comments), before)

    def test_approved_pr_without_an_assignee_or_claim_holds_the_ticket(self):
        for host in (None, "tank"):
            with self.subTest(host=host):
                self.setUp()
                module = self.dispatcher(host)
                self.github.open_prs = [{"number": 70}]
                module.record("claimed", ticket=7)
                module.record("approved", ticket=7, head="a" * 40)
                self.assert_not_dispatched(module, "open agent PR #70")
                output = io.StringIO()
                with redirect_stdout(output):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, True, forced=True)
                self.assertIn("#7: skipped (open agent PR #70)", output.getvalue())
                self.assertNotIn("would claim", output.getvalue())

    def test_approval_while_worker_runs_blocks_publication_without_rerouting(self):
        module = self.dispatcher(None)

        def publish(wt, *args, **kwargs):
            self.github.open_prs = [{"number": 70, "labels": [{"name": "factory-approved"}]}]
            module.push_agent(wt, 7, "a" * 40)

        with mock.patch.object(module, "push_and_pr", side_effect=publish):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(self.github.issue["labels"], [{"name": "ready-for-agent"}])
        self.assertEqual(self.cleared(module), [(7, "@me", "held")])
        self.assertFalse(any(args[:2] == ["git", "push"] for _, args in self.github.calls))

    def test_open_pr_holds_even_when_this_host_has_no_record_of_it(self):
        module = self.dispatcher(None)
        self.github.open_prs = [{"number": 70}, {"number": 71}]
        self.assert_not_dispatched(module, "open agent PR #70, #71")

    def test_approval_releases_the_assignment_and_its_open_pr_holds_the_next_pass(self):
        for host, hold in ((None, "open agent PR #70"), ("tank", "open PR")):
            with self.subTest(host=host):
                self.setUp()
                module = self.publishing(self.dispatcher(host))
                module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                self.assertEqual(self.github.issue["assignees"], [])
                self.assertEqual(self.launched, [host])
                self.after_ttl(module)
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assert_not_dispatched(module, hold)
                self.assertIn("open agent PR #70" if host is None else "waiting on its open PR #70",
                              output.getvalue())
                output = io.StringIO()
                with redirect_stdout(output):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, True, forced=True)
                self.assertIn(f"#7: skipped ({hold})", output.getvalue())
                # Closing the PR without merging makes the ticket eligible again.
                self.github.open_prs = []
                [issue] = module.frontier()
                self.assertNotIn("held", issue)
                module.process_ticket(issue, 1, False)
                self.assertEqual(self.launched, [host, host])

    def test_publication_holds_across_listing_lag_and_hosts_without_retaining_assignee(self):
        for host in (None, "tank"):
            with self.subTest(host=host):
                self.setUp()
                module = self.dispatcher(host)
                pr = {"number": 70, "headRefName": "agent/7", "state": "OPEN",
                      "labels": [{"name": "factory-approved"}]}

                def publish(*args, module=module, **kwargs):
                    module._record_publication(7, 70)
                    return True

                with mock.patch.object(module, "push_and_pr", side_effect=publish):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                self.assertEqual(self.github.issue["assignees"], [])
                self.assertEqual(self.cleared(module), [(7, "@me", "done")])
                other = self.dispatcher("ultron") if host else self.dispatcher_state(None)
                self.after_ttl(other)
                read = other.gh_json

                def lookup(args, pr=pr, read=read):
                    if args[:3] == ["pr", "view", "70"]:
                        return pr
                    return read(args)

                with mock.patch.object(other, "gh_json", side_effect=lookup):
                    self.assert_not_dispatched(other, "open agent PR #70")
                    pr["state"] = "CLOSED"
                    self.assertNotIn("held", other.frontier()[0])

    def test_publication_survives_a_transient_claim_receipt_failure(self):
        module = self.dispatcher("tank")
        run = module.run
        tried = []

        def publish(*args, **kwargs):
            module._record_publication(7, 70)
            return True

        def transient(cmd, *args, **kwargs):
            if "PATCH" in cmd and any("Factory publication: pr=70" in arg for arg in cmd):
                tried.append(cmd)
                if len(tried) == 1:
                    raise subprocess.CalledProcessError(1, cmd)
            return run(cmd, *args, **kwargs)

        with mock.patch.object(module, "push_and_pr", side_effect=publish), \
                mock.patch.object(module, "run", side_effect=transient):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.cleared(module), [(7, "@me", "done")])
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertIn("Factory publication: pr=70", self.github.comments[0]["body"])

    def test_one_ticket_that_cannot_settle_does_not_keep_the_others_waiting(self):
        for state in ("running", "settled meanwhile"):
            with self.subTest(state=state):
                self.setUp()
                module = self.dispatcher(None)
                self.github.issue["assignees"] = [{"login": "@me"}]
                for ticket in (7, 8):
                    module.record("assignment", ticket=ticket, owner="factory", login="@me")
                locks = decisions._coordination_locks

                @contextmanager
                def settled_first(cfg, scopes, module=module, locks=locks):
                    if scopes[0]["number"] == 7:
                        module.record("assignment", ticket=7, owner="nobody")
                    with locks(cfg, scopes):
                        yield

                with module.ticket_lock(7).open("w") as lock:
                    if state == "running":
                        module.fcntl.flock(lock, module.fcntl.LOCK_EX)
                        module.settle_assignments()
                    else:
                        with mock.patch.object(decisions, "_coordination_locks", settled_first):
                            module.settle_assignments()
                self.assertEqual(self.cleared(module), [(8, "@me", "settled")])

    def test_pr_closed_between_approval_and_cleanup_leaves_no_assignment(self):
        for host in (None, "tank"):
            with self.subTest(host=host):
                self.setUp()
                module = self.dispatcher(host)

                def publish(*args, module=module, **kwargs):
                    module._record_publication(7, 70)
                    return True

                read = module.gh_json
                with mock.patch.object(module, "push_and_pr", side_effect=publish), \
                        mock.patch.object(module, "gh_json", side_effect=lambda args, read=read: (
                            {"number": 70, "headRefName": "agent/7", "state": "CLOSED"}
                            if args[:3] == ["pr", "view", "70"] else read(args))):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                    self.assertEqual(self.github.issue["assignees"], [])
                    self.assertEqual(self.cleared(module), [(7, "@me", "done")])
                    self.after_ttl(module)
                    self.assertNotIn("held", module.frontier()[0])

    def exit_through(self, module, path):
        """Run ticket 7 to one exit while a human also assigns themselves mid-run."""
        outcome = module.ApprovalOutcome
        run = module.run

        def github(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(cmd, 0, "https://example.invalid/comment/1", "")
            result = run(cmd, *args, **kwargs)
            if path == "claim_failed" and "--add-assignee" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="response lost after the edit landed")
            return result

        def worker(*args, **kwargs):
            if {"login": "human"} not in self.github.issue["assignees"]:
                self.github.issue["assignees"].append({"login": "human"})
            if path == "dispatcher_error":
                raise RuntimeError("worker crash")
            if path == "worker_unavailable":
                raise FileNotFoundError("missing worker")
            if path == "interrupted":
                raise KeyboardInterrupt
            return path not in {"gate_failed", "budget"}, "gate result", None, "a" * 40

        raised = {"dispatcher_error": RuntimeError, "interrupted": KeyboardInterrupt}.get(path)
        with mock.patch.object(module, "run", side_effect=github), \
                mock.patch.object(module, "worker_round", side_effect=worker), \
                mock.patch.object(module, "escalation_packet", return_value=(module.FACTORY / "packet.md", 1)), \
                mock.patch.object(module, "approve_pr", return_value={
                    "held": outcome.HELD, "manager_review": outcome.WAITING_MANAGER,
                }.get(path, outcome.APPROVED)), \
                mock.patch.object(module, "pr_gate_and_review", return_value=(
                    "REJECT" if path == "review_revise" else "APPROVE", "", False)), \
                self.assertRaises(raised) if raised else nullcontext():
            module.process_ticket(copy.deepcopy(self.github.issue), -1 if path == "budget" else 1,
                                  False, forced=True)

    def test_every_exit_clears_only_the_runs_own_assignment_and_journals_the_path(self):
        for host in (None, "tank"):
            for path in ("done", "held", "manager_review", "review_revise", "gate_failed", "budget",
                         "dispatcher_error", "claim_failed", "worker_unavailable", "interrupted"):
                with self.subTest(host=host, exit_path=path):
                    self.setUp()
                    module = self.publishing(self.dispatcher(host))
                    self.exit_through(module, path)
                    self.assertEqual(self.github.issue["assignees"],
                                     [] if path == "claim_failed" else [{"login": "human"}])
                    self.assertEqual(self.cleared(module), [(7, "@me", path)])
                    self.assertFalse(module.lock_held(module.ticket_lock(7)))
                    self.assertEqual(module._HOST_CLAIMS, {})

    def test_recovered_pr_review_releases_the_assignment(self):
        module = self.publishing(self.dispatcher("tank"))
        self.github.open_prs = [{"number": 70}]
        claim = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        requeue = {"decision": "d" * 32, "actor": "alice", "intent": "resume"}
        claims = module.host_claim_state

        def state(n, **kwargs):
            rows, context = claims(n, **kwargs)
            for row in rows:
                if row["id"] == claim["id"]:
                    row["owner_requeue"] = requeue
            return rows, context

        nonce = claim["body"].split("nonce=")[1].split()[0]
        module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="old")
        module.record("approved", ticket=7, execution_id="old")
        with mock.patch.object(module, "host_claim_state", side_effect=state):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, ["tank"])
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(self.cleared(module), [(7, "@me", "recovered")])

    def test_human_assignments_hold_the_ticket_and_survive_a_forced_run(self):
        for host in (None, "tank"):
            for login in ("human", "@me"):
                with self.subTest(host=host, login=login):
                    self.setUp()
                    self.github.issue["assignees"] = [{"login": login}]
                    module = self.publishing(self.dispatcher(host))
                    [issue] = module.frontier()
                    self.assertEqual(issue.get("held"), "assigned")
                    module.process_ticket(issue, 1, False)
                    self.assertEqual(self.launched, [])
                    # `--ticket` may work despite the hold; it must not erase it.
                    module.process_ticket(issue, 1, False, forced=True)
                    self.assertEqual(self.launched, [host])
                    self.assertEqual(self.github.issue["assignees"], [{"login": login}])
                    self.assertEqual(self.cleared(module), [] if login == "@me" else [(7, "@me", "done")])

    def test_own_claims_assignment_is_not_mistaken_for_a_human_one(self):
        for marker, left in (("", []), ("\nFactory assignment: human", [{"login": "@me"}])):
            with self.subTest(marker=marker):
                self.setUp()
                old = self.github.add_claim("ultron", datetime.now(UTC) - timedelta(hours=3))
                old["body"] += marker
                module = self.publishing(self.dispatcher("tank"))
                with mock.patch.object(module, "_claim_hold", return_value=None), \
                        mock.patch.object(module, "host_claim_hold", return_value=None):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
                self.assertEqual(self.launched, ["tank"])
                self.assertEqual(self.github.issue["assignees"], left)
                self.assertEqual("Factory assignment: human" in self.github.comments[-1]["body"], bool(marker))

    def test_other_humans_assignment_does_not_mark_the_claim_as_human(self):
        self.github.issue["assignees"] = [{"login": "0aa"}, {"login": "zzz"}]
        module = self.publishing(self.dispatcher("tank"))
        module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
        self.assertNotIn("Factory assignment: human", self.github.comments[0]["body"])
        self.assertEqual(self.github.issue["assignees"], [{"login": "0aa"}, {"login": "zzz"}])

    def failing_unassign(self, module):
        run = module.run

        def github(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "--remove-assignee" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="unassign unavailable")
            return run(cmd, *args, **kwargs)

        return mock.patch.object(module, "run", side_effect=github)

    def test_failed_cleanup_surfaces_and_still_releases_the_local_lock(self):
        for host in (None, "tank"):
            with self.subTest(host=host):
                self.setUp()
                module = self.publishing(self.dispatcher(host))
                with self.failing_unassign(module), self.assertRaises(subprocess.CalledProcessError):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                self.assertFalse(module.lock_held(module.ticket_lock(7)))
                self.assertEqual((self.cleared(module), module._HOST_CLAIMS), ([], {}))

    def test_worker_unavailable_cleanup_retries_with_the_original_exit_path(self):
        module = self.dispatcher("tank")
        with self.failing_unassign(module), \
                mock.patch.object(module, "worker_round", side_effect=FileNotFoundError("worker")), \
                self.assertRaises(subprocess.CalledProcessError):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        module.settle_assignments()
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(self.github.comments, [])
        self.assertEqual(self.cleared(module), [(7, "@me", "worker_unavailable")])

    def test_failed_cleanup_never_replaces_the_original_interruption(self):
        module = self.dispatcher("tank")
        output = io.StringIO()
        with self.failing_unassign(module), redirect_stdout(output), \
                mock.patch.object(module, "worker_round", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertIn("#7: assignment cleanup failed", output.getvalue())
        self.assertFalse(module.lock_held(module.ticket_lock(7)))

    def test_failed_cleanup_of_a_failed_claim_surfaces_and_the_next_pass_recovers(self):
        for host in (None, "tank"):
            with self.subTest(host=host):
                self.setUp()
                module = self.dispatcher(host)
                run = module.run

                def github(cmd, *args, run=run, **kwargs):
                    if "--add-assignee" in cmd:
                        run(cmd, *args, **kwargs)
                    if "--add-assignee" in cmd or "--remove-assignee" in cmd:
                        raise subprocess.CalledProcessError(1, cmd, stderr="offline")
                    return run(cmd, *args, **kwargs)

                output = io.StringIO()
                with mock.patch.object(module, "run", side_effect=github), redirect_stdout(output):
                    with self.assertRaises(subprocess.CalledProcessError) as raised:
                        module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                    module.settle_assignments()
                self.assertIn("--remove-assignee", raised.exception.cmd)
                self.assertIn("#7: assignment cleanup waits for the next pass (", output.getvalue())
                self.assertIn("claim-failed", [row["event"] for row in lifecycle.read_events(module.EVENTS)])
                self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
                self.assertEqual(len(self.github.comments), int(host is not None))
                self.assertEqual((module._ASSIGNMENTS, self.cleared(module)), ({}, []))
                if host:  # another host can take the assignment over once the claim expires
                    other = self.dispatcher("ultron")
                    self.after_ttl(other)
                    self.assertNotIn("held", other.frontier()[0])
                later = self.dispatcher_state(host)
                later.settle_assignments()
                self.assertEqual(self.github.issue["assignees"], [])
                self.assertEqual(self.cleared(later), [(7, "@me", "claim_failed")])
                self.after_ttl(later)
                self.assertNotIn("held", later.frontier()[0])
                self.assertEqual(self.launched, [])

    def test_released_marker_github_refused_is_retried_without_a_second_clear(self):
        module = self.publishing(self.dispatcher("tank"))
        run = module.run

        def github(cmd, *args, **kwargs):
            if "PATCH" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="offline")
            return run(cmd, *args, **kwargs)

        with mock.patch.object(module, "run", side_effect=github), \
                self.assertRaises(subprocess.CalledProcessError):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertNotIn("released", self.github.comments[0]["body"])
        self.github.issue["assignees"] = [{"login": "@me"}]  # a person's reassignment
        module.settle_assignments()
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertEqual(self.github.comments[0]["body"].splitlines()[1:], ["Factory assignment: released"])
        self.assertEqual(self.cleared(module), [(7, "@me", "done")])
        self.assertEqual(generation.unsettled_assignments(lifecycle.read_events(module.EVENTS)), {})

    def dispatcher_state(self, host):
        """A new dispatcher process over the same checkout and journal."""
        (self.root / (host or "single") / ".factory" / "wt-7").rmdir()
        return self.dispatcher(host)

    def test_human_assignment_to_the_shared_login_survives_later_processes(self):
        for host in (None, "tank"):
            for predates in (True, False):
                with self.subTest(host=host, predates=predates):
                    self.setUp()
                    human = [{"login": "@me"}]
                    if predates:
                        self.github.issue["assignees"] = list(human)
                    module = self.publishing(self.dispatcher(host))
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
                    self.assertEqual(self.github.issue["assignees"], human if predates else [])
                    self.github.issue["assignees"] = list(human)
                    self.github.open_prs = []
                    # Every host reads the reassignment as a person's hold, not a stale claim's.
                    readers = [self.dispatcher_state(host)] + ([self.dispatcher("ultron")] if host else [])
                    for reader in readers:
                        self.after_ttl(reader)
                        self.assertEqual(reader.frontier()[0].get("held"), "assigned")
                    later = readers[0]
                    later.settle_assignments()
                    before = self.cleared(later)
                    with mock.patch.object(later, "escalation_packet",
                                           return_value=(later.FACTORY / "packet.md", 1)), \
                            self.accepting_comments(later):
                        later.escalate(7, "CI failed", None, code="ci_failed")
                    self.assertEqual(self.github.issue["assignees"], human)
                    self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
                    self.assertEqual(self.cleared(later), before)

    def accepting_comments(self, module, refuse=()):
        run = module.run

        def github(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if any(flag in cmd for flag in refuse):
                return subprocess.CompletedProcess(cmd, 1, "", "refused")
            return run(cmd, *args, **kwargs)

        return mock.patch.object(module, "run", side_effect=github)

    def test_escalation_alone_does_not_release_the_open_pr_to_a_forced_run(self):
        module = self.dispatcher(None)
        self.github.open_prs = [{"number": 70}]
        module.record("approved", ticket=7)
        with mock.patch.object(module, "escalation_packet", return_value=(module.FACTORY / "packet.md", 1)), \
                self.accepting_comments(module):
            module.escalate(7, "approval withdrawal failed", None, code="gh_failed")
        self.github.issue["assignees"] = []
        for labels in (["ready-for-human"], [], ["ready-for-agent", "ready-for-human"]):
            with self.subTest(labels=labels):
                self.github.issue["labels"] = [{"name": name} for name in labels]
                module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
                self.assertEqual(self.launched, [])
        self.github.issue["labels"] = [{"name": "ready-for-agent"}]
        self.github.open_prs = [{"number": 70, "labels": [{"name": "factory-approved"}]}]
        self.assert_not_dispatched(module, "open agent PR #70")
        for labels in ([{"name": "aaa"}, {"name": "zzz"}], []):
            self.github.open_prs = [{"number": 70, "labels": labels}]
            self.assert_not_dispatched(module, "open agent PR #70")

    def test_escalation_github_refused_holds_the_ticket_until_the_next_pass_applies_it(self):
        for host in (None, "tank"):
            with self.subTest(host=host):
                self.setUp()
                module = self.publishing(self.dispatcher(host))
                with self.accepting_comments(module, refuse=["ready-for-human"]), \
                        mock.patch.object(module, "pr_gate_and_review", return_value=("REJECT", "", False)), \
                        self.assertRaises(subprocess.CalledProcessError):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
                self.github.issue["assignees"] = []  # even without it, the escalation never took effect
                self.assertTrue(module.frontier()[0]["held"])
                self.github.issue["assignees"] = [{"login": "@me"}]
                later = self.dispatcher_state(host)
                self.assertIsNone(generation.owner_requeue(lifecycle.read_events(later.EVENTS), 7))
                self.assertNotIn(7, later._ESCALATED)
                later.settle_assignments()
                self.assertEqual(self.github.issue["assignees"], [])
                self.assertEqual([row for row in self.github.issue["labels"]
                                  if not row["name"].startswith("host:")], [{"name": "ready-for-human"}])
                self.assertEqual(self.cleared(later), [(7, "@me", "review_revise")])
                self.assertIsNotNone(generation.owner_requeue(lifecycle.read_events(later.EVENTS), 7))
                calls = len(self.github.calls)
                later.settle_assignments()
                self.assertEqual(len(self.github.calls), calls)

    def test_later_skipped_pass_does_not_touch_the_assignment_an_earlier_run_kept(self):
        module = self.dispatcher(None)
        module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.github.open_prs = [{"number": 70}]
        module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])

    def test_replacement_host_keeps_the_assignment_it_set_during_cleanup(self):
        module = self.publishing(self.dispatcher("tank"))
        read = module.gh_json
        replacement = []

        def github(args):
            result = read(args)
            if args[:2] == ["issue", "view"] and args[-1] == "assignees" and not replacement:
                self.github.comments.clear()
                replacement.append(self.github.add_claim("ultron", datetime.now(UTC)))
            return result

        with mock.patch.object(module, "gh_json", side_effect=github):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertEqual(self.github.comments, replacement)
        self.assertEqual(self.cleared(module), [])

    def test_journaled_release_without_provider_authorization_holds_the_open_pr(self):
        owner = {"event": "human-decision", "action": {"name": "requeue_agent"}, "status": "success"}
        releases = (
            {"event": "escalate", "code": "ci_failed"}, {"event": "conflict-requeue"},
            {"event": "generation", "generation": 1, "intent": "resume"},
            {"event": "review-rework", "deferred": True}, {"event": "manage", "decision": "RETRY"}, owner,
            {"event": "assignee-cleared", "exit_path": "worker_unavailable"},
            {"event": "assignee-cleared", "exit_path": "unclaim"},
        )
        others = (
            {"event": "attempt"}, {"event": "review-rework", "deferred": False},
            {"event": "manage", "decision": "HUMAN"}, {**owner, "status": "refused"},
            {"event": "assignee-cleared", "exit_path": "done"},
            {"event": "assignee-cleared", "exit_path": "zzz"},
            {"event": "zzz", "exit_path": "unclaim"}, {"event": "aaa", "exit_path": "unclaim"},
        )
        module = self.dispatcher(None)
        self.github.open_prs = [{"number": 70}]
        for finished in ("claimed", "approved"):
            for row in releases + others:
                with self.subTest(finished=finished, row=row):
                    module.record(finished, ticket=7)
                    fields = {k: v for k, v in row.items() if k != "event"}
                    for ticket in (6, 8):
                        module.record("escalate", ticket=ticket)
                    self.assertEqual(module.frontier()[0].get("held"), "open agent PR #70")
                    module.record(row["event"], ticket=7, **fields)
                    self.assertEqual(module.frontier()[0]["held"], "open agent PR #70")
        module.record("conflict-requeue", ticket=7)
        module.record("review", ticket=7)
        self.github.issue["assignees"] = []
        module.process_ticket(module.frontier()[0], 1, False)
        self.assertEqual(self.launched, [])

    def test_assignment_receipts_match_ticket_numbers_by_value(self):
        rows = json.loads('[{"ticket": 1269, "event": "assignment", "owner": "factory"},'
                          ' {"ticket": 1268, "event": "assignment", "owner": "human"},'
                          ' {"ticket": 1270, "event": "assignee-cleared", "owner": "nobody"}]')
        self.assertEqual([generation.assignment(rows, n).get("owner") for n in (1267, 1268, json.loads("1269"), 1270)],
                         [None, "human", "factory", "nobody"])

    def test_bare_shared_markers_cannot_authorize_an_open_pr_resume(self):
        module = self.dispatcher("tank")
        self.github.open_prs = [{"number": 70}]
        now = datetime.now(UTC).replace(microsecond=0)
        nonce = "Factory requeue: nonce=00000000-0000-4000-8000-000000000001"
        escalated = "Factory dispatcher escalating: gate failed.\n" + nonce
        cases = [
            (now + timedelta(seconds=5), nonce, "@me"),
            (now, nonce, "@me"),
            (now + timedelta(seconds=5), escalated, "@me"),
            (now - timedelta(seconds=5), nonce, "@me"),
            (now + timedelta(seconds=5), nonce, "aaa"),
            (now + timedelta(seconds=5), nonce, "0aa"),
            (now + timedelta(seconds=5), "quoted\n" + nonce, "zzz"),
            (now + timedelta(seconds=5), "quoted\n\n" + nonce, "@me"),
            (now + timedelta(seconds=5), None, "@me"),
        ]
        for at, body, login in cases:
            with self.subTest(at=at, body=body, login=login):
                stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                module.record("approved", ticket=7)
                with module.EVENTS.open("a") as journal:
                    journal.write(json.dumps({"event": "approved", "ticket": 7, "at": stamp}) + "\n")
                self.github.comments = [
                    {"id": 1, "body": body, "created_at": at.isoformat(), "user": {"login": login}}]
                self.assertEqual(module.frontier()[0]["held"], "open agent PR #70")
        # A different host also cannot use the marker as a release.
        ultron = self.dispatcher("ultron")
        self.github.comments = [{"id": 1, "body": nonce, "created_at": now.isoformat(), "user": {"login": "@me"}},
                                {"id": 2, "body": "ghost", "created_at": now.isoformat(), "user": None}]
        self.assertEqual(ultron.frontier()[0]["held"], "open agent PR #70")
        # A single-host install never reads shared comments.
        self.assertEqual(self.dispatcher(None).frontier()[0]["held"], "open agent PR #70")

    def test_interrupted_recovery_names_the_open_pr(self):
        module = self.dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        self.github.open_prs = [{"number": 70}]
        with mock.patch.object(module, "escalate") as escalate:
            module.process_ticket(module.frontier()[0], 1, False)
        self.assertIn("open PR #70", escalate.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
