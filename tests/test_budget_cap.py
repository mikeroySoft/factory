"""#564: the hard wall-clock cap, the inputs it journals, and recovery once it ran out."""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import chdir
from datetime import UTC, datetime
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest import mock

from factory import (
    budget,
    config,
    dispatch,
    generation,
    lifecycle,
    manage,
    runner,
    settings,
    ticket_snapshot,
    watch,
)
from tests import test_dispatch_lifecycle as fixtures
from tests import (
    test_host_claim_transitions,
    test_host_claims,
    test_host_config,
    test_manager_fix_outcomes,
    test_settings,
)

MONOTONIC = time.monotonic
COMMUNICATE = subprocess.Popen.communicate
# A command that waits for another one in a session of its own, as a gate does for each check and
# `scripts/mutation.py` for its baseline and for every mutant.
DETACH = "import subprocess, sys; subprocess.run([sys.executable, *sys.argv[1:]], start_new_session=True)"


def wait_gone(test, pid):
    """A killed orphan stays visible until init reaps it."""
    end = MONOTONIC() + 10
    with test.assertRaises(ProcessLookupError):
        while MONOTONIC() < end:
            os.kill(pid, 0)
            time.sleep(0.01)


class TicketTest(unittest.TestCase):
    """One real dispatcher pass; GitHub, the worker and the reviewer are local stand-ins."""

    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config
    commit_config = fixtures.LocalCLI.commit_config

    def dispatch(self, *patches, floor=90, **settings):
        with contextlib.ExitStack() as stack:
            stack.enter_context(chdir(self.repo))
            stack.enter_context(mock.patch.dict(os.environ, self.env))
            stack.enter_context(mock.patch.object(
                dispatch.risk, "classify", return_value=("Medium", ["medium:fixture"])))
            for patch in patches:
                stack.enter_context(patch)
            cfg = config.load(self.repo)
            for key, value in settings.items():
                setattr(cfg, key, value)
            dispatch.configure(cfg)
            dispatch.process_ticket(dispatch.gh_json(["issue", "view", "7"]), floor, False, forced=True)

    def journaled(self, name):
        return [row for row in lifecycle.read_events(self.events)
                if row.get("event") == name]

    def pr_check(self, *argv):
        return '\n[[gate.check]]\nname = "mutation"\nwhen = "pr"\nrun = ' + json.dumps([sys.executable, *argv]) + "\n"


class HungStageTest(TicketTest):
    def hang(self, stage):
        """Hang `stage`; the clock jumps past the cap once the hung process has started."""
        pid = self.base / "hung.pid"
        sleeper = (
            "import os, time\nfrom pathlib import Path\n"
            f"tmp = Path({str(pid)!r} + '.tmp')\ntmp.write_text(str(os.getpid()))\n"
            f"os.replace(tmp, {str(pid)!r})\ntime.sleep(75)\n"
        )
        script = self.base / "sleeper.py"
        script.write_text(sleeper)
        check = [sys.executable, "-c", DETACH, "-c", DETACH, str(script)]
        if stage in {"worker", "review"}:
            getattr(self, {"review": "reviewer"}.get(stage, stage)).write_text(sleeper)
        else:
            self.write_config(
                check=check if stage != "pr" else None,
                extra=self.pr_check(*check[1:]) if stage == "pr" else "",
            )
            self.commit_config()
        if stage == "worker_gate":
            self.worker.write_text("import subprocess, sys\n"
                                   "subprocess.run([sys.executable, '-m', 'factory', 'gate'])\n")
        scratch = self.base / "tmp"
        scratch.mkdir()
        self.env["TMPDIR"] = str(scratch)

        def communicate(process, input=None, timeout=None):
            while timeout is not None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    return COMMUNICATE(process, input, 0.05)
                if pid.exists():
                    raise subprocess.TimeoutExpired(process.args, timeout)
            return COMMUNICATE(process, input)

        started = MONOTONIC()
        self.dispatch(
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: 1e6 if pid.exists() else 0.0),
            mock.patch.object(subprocess.Popen, "communicate", communicate),
            mock.patch.object(dispatch, "WATCH_POLL", 0.05),
        )
        self.assertLess(MONOTONIC() - started, 60)
        wait_gone(self, int(pid.read_text()))
        with mock.patch.object(tempfile, "tempdir", str(scratch)):
            runner.reap()  # as the next pass does
        self.assertEqual(list(scratch.iterdir()), [])
        escalation, = self.journaled("escalate")
        self.assertEqual(escalation["code"], "budget")
        self.assertEqual(escalation["reason"], "hard wall-clock cap (1440 min) exceeded; "
                         f"worktree kept at {self.repo / '.factory' / 'wt-7'}")
        self.assertEqual(self.journaled("approved"), [])
        self.assertIsNone(budget.CURRENT.get())
        attempt, = self.journaled("attempt")
        return attempt, self.journaled("dispatch-budget")[-1]

    def test_hung_worker_is_stopped_at_the_cap(self):
        attempt, row = self.hang("worker")
        self.assertEqual((attempt["gate"], attempt["timeout"]), (None, "budget_min"))
        self.assertEqual(sum(row["measured_seconds"].values()), 0)

    def test_hung_gate_of_a_worker_is_stopped_at_the_cap_with_its_check(self):
        attempt, _ = self.hang("worker_gate")
        self.assertEqual((attempt["gate"], attempt["timeout"]), (None, "budget_min"))

    def test_hung_attempt_gate_is_stopped_at_the_cap_with_its_check(self):
        attempt, row = self.hang("attempt")
        self.assertEqual((attempt["gate"], attempt["timeout"], attempt["reason"]),
                         (None, "budget_cap_min", "budget_exceeded"))
        self.assertEqual(row["measured_seconds"]["attempt_gate"], 1e6)
        self.assertEqual(row["effective_seconds"], 1440 * 60)

    def test_hung_mutation_check_is_stopped_at_the_cap(self):
        attempt, row = self.hang("pr")
        self.assertEqual(attempt["gate"], "PASS")
        measured = row["measured_seconds"]
        self.assertGreater(measured["mutation"], 0)
        self.assertEqual(measured["mutation"] + measured["pr_gate"], 1e6)

    def test_hung_review_is_stopped_at_the_cap(self):
        attempt, row = self.hang("review")
        self.assertEqual(attempt["gate"], "PASS")
        self.assertEqual(row["measured_seconds"]["review"], 1e6)


class KilledWorkerGateTest(TicketTest):
    def killed_gate(self, *, cap=1440):
        """The gate dies without an exit row after launching a detached check."""
        killed = self.base / "killed"
        ready = self.base / "check-started"
        self.write_config(check=[sys.executable, "-c", (
            "from pathlib import Path; import os, time; "
            f"tmp = Path({str(ready.with_suffix('.tmp'))!r}); tmp.write_text(str(os.getpid())); "
            f"tmp.rename({str(ready)!r}); time.sleep(20)"
        )])
        self.commit_config()
        self.worker.write_text(
            "import json, subprocess, sys, time\nfrom pathlib import Path\n"
            f"journal = Path({str(self.events)!r})\n"
            "gate = subprocess.Popen([sys.executable, '-m', 'factory', 'gate'])\n"
            f"while not Path({str(ready)!r}).exists() or not any(\n"
            "    row.get('kind') == 'child_start'\n"
            f"    and row['child_process']['pid'] == int(Path({str(ready)!r}).read_text())\n"
            "    for row in (json.loads(line) for line in journal.read_text().splitlines() if line.endswith('}'))\n"
            "):\n    time.sleep(0.05)\n"
            f"gate.kill()\ngate.wait()\nPath({str(killed)!r}).touch()\ntime.sleep(20)\n")
        wall = time.time
        started = MONOTONIC()
        self.dispatch(
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: 6000.0 if killed.exists() else 0.0),
            mock.patch.object(dispatch.time, "time", side_effect=lambda: wall() + 6000 * killed.exists()),
            mock.patch.object(dispatch, "WATCH_POLL", 0.05),
            budget_cap_min=cap,
        )
        self.assertLess(MONOTONIC() - started, 20)
        child, = (row["child_process"] for row in self.journaled("lifecycle")
                  if row["kind"] == "child_start"
                  and row["child_process"]["pid"] == int(ready.read_text()))
        try:
            wait_gone(self, child["pid"])
        finally:
            dispatch._stop_registered_check(child)
        attempt, = self.journaled("attempt")
        self.assertEqual((attempt["gate"], attempt["timeout"]), (None, "budget_min"))
        return self.journaled("dispatch-budget")[-1]

    def test_worker_that_killed_its_own_gate_and_went_on_is_stopped_at_the_floor(self):
        row = self.killed_gate()
        self.assertGreater(row["measured_seconds"]["worker_gate"], 0)
        self.assertLess(row["measured_seconds"]["worker_gate"], 60)

    def test_orphaned_gate_check_is_stopped_at_the_cap(self):
        self.killed_gate(cap=100)
        escalation, = self.journaled("escalate")
        self.assertTrue(escalation["reason"].startswith("hard wall-clock cap (100 min) exceeded;"))


class MissingPgrepTest(TicketTest):
    def test_ticket_is_not_claimed_on_a_host_that_cannot_stop_a_hung_gate(self):
        original = runner.shutil.which
        self.dispatch(mock.patch.object(
            runner.shutil, "which", side_effect=lambda tool, *args, **kwargs: (
                None if tool == "pgrep" else original(tool, *args, **kwargs))))
        refusal, = self.journaled("runner-infra")
        self.assertEqual((refusal["reason"], refusal["ticket"]), ("runner_pgrep_missing", 7))
        self.assertEqual(self.journaled("claimed") + self.journaled("attempt") + self.journaled("escalate"), [])
        self.assertIsNotNone(watch._host_reason(next(
            row for row in self.journaled("lifecycle") if row["kind"] == "exit" and row["stage"] == "ticket")))


class MutationNameTest(TicketTest):
    def test_mutation_check_by_another_name_is_measured_as_mutation(self):
        """`scripts/mutation.py` is an unused argument here: checks are classified by it."""
        self.write_config(extra=self.pr_check("-c", "import time; time.sleep(0.2)", "scripts/mutation.py").replace(
            '"mutation"', '"mutants"'))
        self.commit_config()
        self.dispatch()
        # It ran in both PR gates; the rest of their time is not mutation.
        measured = self.journaled("dispatch-budget")[-1]["measured_seconds"]
        self.assertGreaterEqual(measured["mutation"], 0.4)
        self.assertGreater(measured["pr_gate"], 0)

    def test_classification(self):
        for name, proof, run, expected in (
            ("mutation", None, [], True), ("lint", "mutation-v1", [], True),
            ("lint", None, ["python", "scripts/mutation.py"], True), ("lint", None, ["lint"], False),
            ("zlint", "mutation-v0", [], False), ("zlint", "mutation-v2", [], False),
        ):
            with self.subTest(name=name, proof=proof, run=run):
                # As TOML gives them: equal to the constants, not the same objects.
                name, proof = json.loads(json.dumps([name, proof]))
                self.assertIs(config.Check(name, run, proof=proof).mutation, expected)


class ReviewDeadlineTest(TicketTest):
    def review(self, *, packet, snapshot):
        """Minutes each reviewer was given under a 100 min cap, when preparing its packet and its
        private snapshot took this many."""
        clock = [0.0]
        launched = []
        original_run, original_prompt, original_write = dispatch._run, dispatch.review_prompt, ticket_snapshot.write

        def run(cmd, *args):
            if str(self.reviewer) in cmd:
                launched.append(args[-1] / 60)
            return original_run(cmd, *args)

        def prompt(*args, **kwargs):
            clock[0] += packet * 60
            return original_prompt(*args, **kwargs)

        def write(path, value):
            clock[0] += snapshot * 60 if path.name == "issue.json" else 0
            return original_write(path, value)

        self.state.write_text('{"reviews": 1}')  # the reviewer approves
        self.dispatch(
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(dispatch, "_run", side_effect=run),
            mock.patch.object(dispatch, "review_prompt", side_effect=prompt),
            mock.patch.object(ticket_snapshot, "write", side_effect=write),
            floor=50, budget_cap_min=100,
        )
        return launched

    def test_reviewer_gets_only_what_preparing_the_review_left(self):
        self.assertEqual(self.review(packet=25, snapshot=5), [70])
        self.assertEqual(len(self.journaled("approved")), 1)

    def test_no_reviewer_starts_once_the_cap_passed(self):
        self.assertEqual(self.review(packet=60, snapshot=40), [])
        escalation, = self.journaled("escalate")
        self.assertTrue(escalation["reason"].startswith("hard wall-clock cap (100 min) exceeded;"), escalation)

    def hang_preparation(self, target):
        clock = [0.0]
        hung, release = [], []
        popen, gh_json = subprocess.Popen, dispatch.gh_json

        def in_review():
            execution = lifecycle.current()
            return execution is not None and execution.stage == "review"

        def launch(cmd, *args, **kwargs):
            if in_review() and cmd[:len(target)] == target:
                child = popen([sys.executable, "-c", "import time; time.sleep(20)"], *args, **kwargs)
                hung.append(child)
                return child
            return popen(cmd, *args, **kwargs)

        def communicate(process, input=None, timeout=None):
            if "--remove-assignee" in process.args:
                release.append((timeout, budget.CURRENT.get()))
            if process not in hung:
                return COMMUNICATE(process, input, timeout)
            self.assertEqual(timeout, 90 * 60)
            with self.assertRaises(subprocess.TimeoutExpired):
                COMMUNICATE(process, input, timeout=0.05)
            clock[0] += timeout
            raise subprocess.TimeoutExpired(process.args, timeout)

        def read(args, **kwargs):
            result = gh_json(args, **kwargs)
            if in_review() and target == ["gh", "api", "--paginate"] and args[:2] == ["issue", "view"]:
                result["comments"] = [{"body": "Existing comment"}]
            return result

        self.dispatch(
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(popen, "communicate", communicate),
            mock.patch.object(subprocess, "Popen", side_effect=launch),
            mock.patch.object(dispatch, "gh_json", side_effect=read),
            floor=60, budget_cap_min=90,
        )
        child, = hung
        self.assertEqual(child.poll(), -signal.SIGKILL)
        self.assertEqual(release, [(None, None)])
        self.assertEqual(self.journaled("review") + self.journaled("approved"), [])
        escalation, = self.journaled("escalate")
        self.assertTrue(escalation["reason"].startswith("hard wall-clock cap (90 min) exceeded;"))

    def test_hung_review_archive_is_cut_at_the_cap(self):
        self.hang_preparation(["git", "archive"])

    def test_hung_review_extraction_is_cut_at_the_cap(self):
        self.hang_preparation(["tar", "-x"])

    def test_hung_review_issue_read_is_cut_at_the_cap(self):
        self.hang_preparation(["gh", "issue", "view"])

    def test_hung_review_comments_pagination_is_cut_at_the_cap(self):
        self.hang_preparation(["gh", "api", "--paginate"])

    def test_hung_review_policy_git_read_is_cut_at_the_cap(self):
        self.hang_preparation(["git", "show"])

    def test_hung_review_diff_is_cut_at_the_cap(self):
        self.hang_preparation(["git", "diff"])

    def test_expired_launch_reports_a_timeout(self):
        for left in (0, -1):
            with self.subTest(left=left), mock.patch.object(dispatch, "run") as run, \
                    mock.patch.object(dispatch.time, "monotonic", return_value=500.0), \
                    self.assertRaises(subprocess.TimeoutExpired) as expired:
                dispatch._run_reviewer(["reviewer", "--flag"], deadline=500.0 + left)
            self.assertEqual((expired.exception.cmd, expired.exception.timeout), ("reviewer", 0))
            run.assert_not_called()
        with mock.patch.object(dispatch, "run") as run, \
                mock.patch.object(dispatch.time, "monotonic", return_value=500.0):
            dispatch._run_reviewer(["reviewer"], deadline=501.0)
        self.assertEqual(run.call_args.kwargs["timeout"], 1)


class JournaledInputsTest(TicketTest):
    def test_every_attempt_journals_its_effective_budget_and_inputs(self):
        self.worker.write_text(
            fixtures.WORKER + "import subprocess, sys\n"
            "subprocess.run([sys.executable, '-m', 'factory', 'gate', '--report', '.factory/own.md'], check=True)\n"
        )
        self.write_config(extra=self.pr_check("-c", "import time; time.sleep(0.2)"))
        self.commit_config()
        self.dispatch()
        rows = self.journaled("dispatch-budget")
        # One row before each worker, then after it and after each gate and review.
        self.assertEqual([row["attempt"] for row in rows], [1] * 5 + [3] * 5)
        first, last = rows[0], rows[-1]
        self.assertEqual(
            (first["ticket"], first["floor_seconds"], first["cap_seconds"], first["effective_seconds"]),
            (7, 90 * 60, 1440 * 60, 90 * 60))
        self.assertEqual(first["measured_seconds"], dict.fromkeys(budget.INPUTS, 0))
        for name in budget.INPUTS:
            self.assertGreater(last["measured_seconds"][name], 0, name)
        self.assertGreaterEqual(last["measured_seconds"]["mutation"], 0.4)
        self.assertAlmostEqual(last["effective_seconds"], 90 * 60 + sum(last["measured_seconds"].values()))
        self.assertGreater(last["elapsed_seconds"], sum(last["measured_seconds"].values()))


class LaterPassTest(TicketTest):
    """Review rework moved to a later pass continues the ticket's clock."""

    def passes(self, cap, *, post_review=0, count=2):
        self.worker.write_text(
            fixtures.WORKER + "import subprocess\n"
            "subprocess.run(['git', 'add', 'change.txt'], check=True)\n"
            "subprocess.run(['git', 'commit', '-qm', 'done'], check=True)\n"
            "Path('.factory').mkdir(exist_ok=True)\n"
            "Path('.factory/handoff-7.md').write_text('## Still unverified\\nNone.\\n')\n"
        )
        clock = [0.0]
        original_run, original_worker = dispatch._run, dispatch.run_worker

        def run(cmd, *args, **kwargs):
            result = original_run(cmd, *args, **kwargs)
            clock[0] += 60 * (30 if cmd[4:6] == ["factory", "gate"] else 10 if str(self.reviewer) in cmd else 0)
            return result

        def worker(*args, **kwargs):
            result = original_worker(*args, **kwargs)
            clock[0] += 100 * 60
            return result

        original_comment = dispatch.pr_comment

        def comment(*args):
            original_comment(*args)
            clock[0] += post_review * 60

        for _ in range(count):
            self.dispatch(
                mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]),
                mock.patch.object(dispatch, "_run", side_effect=run),
                mock.patch.object(dispatch, "run_worker", side_effect=worker),
                mock.patch.object(dispatch, "pr_comment", side_effect=comment),
                budget_cap_min=cap,
            )
            clock[0] += 1e6  # waiting for the next pass

        if count == 2:
            self.assertEqual([row["deferred"] for row in self.journaled("review-rework")], [True])
            rows = self.journaled("dispatch-budget")
            return next(row for row in rows[1:] if row["attempt"] == 1 and row["earlier_work_seconds"])
        return None

    def test_later_pass_keeps_measured_time_and_gets_its_own_floor(self):
        start = self.passes(cap=1440)
        self.assertEqual(start["elapsed_seconds"], 140 * 60)
        self.assertEqual(start["measured_seconds"],
                         {**dict.fromkeys(budget.INPUTS, 0), "attempt_gate": 1800, "review": 600})
        self.assertEqual(start["earlier_work_seconds"], 100 * 60)
        self.assertEqual(start["effective_seconds"], (140 + 90) * 60)
        self.assertEqual(self.journaled("escalate"), [])
        self.assertEqual(len(self.journaled("approved")), 1)

    def test_later_pass_also_counts_time_spent_posting_review(self):
        start = self.passes(cap=1440, post_review=8)
        self.assertEqual(start["elapsed_seconds"], 148 * 60)
        self.assertEqual(start["earlier_work_seconds"], 108 * 60)

    def test_expiring_while_posting_review_escalates_instead_of_deferring(self):
        self.passes(cap=150, post_review=10, count=1)
        self.assertEqual(self.journaled("review-rework"), [])
        escalation, = self.journaled("escalate")
        self.assertTrue(escalation["reason"].startswith("hard wall-clock cap (150 min) exceeded;"))
        self.assertEqual(self.journaled("dispatch-budget")[-1]["elapsed_seconds"], 150 * 60)

    def test_cap_is_not_renewed_by_a_later_pass(self):
        start = self.passes(cap=200)
        self.assertEqual(start["effective_seconds"], 200 * 60)
        escalation, = self.journaled("escalate")
        self.assertTrue(escalation["reason"].startswith("hard wall-clock cap (200 min) exceeded;"), escalation)
        self.assertEqual(self.journaled("approved"), [])


class BudgetGitHub(test_host_claim_transitions.TimelineGitHub):
    def __init__(self):
        super().__init__()
        self.pr_labels = set()

    def json(self, host, args):
        if "repos/local/claims/issues/7/timeline" in args:
            return [self.timeline.copy()]
        if args[:2] == ["pr", "view"]:
            return {
                "number": 70, "state": "OPEN", "headRefName": "agent/7", "headRefOid": "a" * 40,
                "baseRefName": "main", "reviewDecision": "",
                "labels": [{"name": label} for label in sorted(self.pr_labels)],
            }
        result = super().json(host, args)
        if args[0] == "api" and "repos/local/claims/issues/7/comments" in args and "POST" in args:
            self.timeline.append({"event": "commented", "id": result["id"]})
        return result

    def run(self, host, cmd, *args, **kwargs):
        match cmd[:3]:
            case ["git", "branch", "--show-current"]:
                return subprocess.CompletedProcess(cmd, 0, "agent/7\n", "")
            case ["git", "rebase", "origin/main"]:
                return subprocess.CompletedProcess(cmd, 1, "", "conflict")
            case ["git", "diff", "--name-only"] if "--diff-filter=U" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "app.py\0", "")
            case ["gh", "pr", "edit"]:
                if "--add-label" in cmd:
                    self.pr_labels.add(cmd[cmd.index("--add-label") + 1])
                else:
                    self.pr_labels.discard(cmd[cmd.index("--remove-label") + 1])
                return subprocess.CompletedProcess(cmd, 0, "", "")
        start = len(self.timeline)
        result = super().run(host, cmd, *args, **kwargs)
        for event in self.timeline[start:]:
            if event["event"] == "labeled":
                event.update(id=self.next_id, actor={"login": "@me"})
                self.next_id += 1
        return result


class OtherHostTest(unittest.TestCase):
    """Two hosts with a journal each, sharing one GitHub repository."""

    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch
    FINDINGS = "## Required fixes\n\n- `a.py:1` is wrong\n"

    def round(self, module, host, minutes, verdict):
        """One pass on `host`: `minutes` of (worker, gate, review). Returns what its worker started with."""
        worker, gate, review = (60 * value for value in minutes)
        seen = []

        def worker_round(*args, **_kwargs):
            allowance = budget.CURRENT.get()
            seen.append((allowance.elapsed(), allowance.effective(), dict(allowance.measured), args[4]))
            allowance.begin_attempt(1)
            self.now += worker
            with budget.measured("attempt_gate"):
                self.now += gate
            module.record("attempt", ticket=7, head="a" * 40, finished=True)
            return self.launch(host)

        def pr_gate_and_review(*_args):
            with budget.measured("review"):
                self.now += review
            return verdict, self.FINDINGS, False

        with mock.patch.multiple(module, worker_round=worker_round, pr_gate_and_review=pr_gate_and_review), \
                mock.patch.object(module, "escalate") as escalate, \
                mock.patch.object(module, "refresh_requeue_context", return_value=f"findings of {host}\n"):
            module.process_ticket(module.frontier()[0], 90, False)
        self.now += 1e6  # waiting for the next pass
        return seen[0], escalate

    def test_rework_resumed_on_another_host_continues_the_total(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        tank, ultron = self.dispatcher("tank"), self.dispatcher("ultron")
        first, escalate = self.round(tank, "tank", (1000, 300, 100), "REVISE")
        escalate.assert_not_called()
        self.assertEqual(first[:2], (0, 90 * 60))
        (elapsed, effective, measured, context), escalate = self.round(ultron, "ultron", (30, 20, 0), "APPROVE")
        self.assertEqual(elapsed, 1400 * 60)
        self.assertEqual(effective, 1440 * 60)
        self.assertEqual(measured, {**dict.fromkeys(budget.INPUTS, 0), "attempt_gate": 300 * 60, "review": 100 * 60})
        self.assertEqual(context, "findings of tank\n", "the totals are not part of the instructions")
        self.assertEqual(escalate.call_args.kwargs["code"], "budget")
        self.assertIn("hard wall-clock cap (1440 min) exceeded", escalate.call_args.args[1])

    def test_returning_rework_continues_the_other_hosts_larger_total(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        tank, ultron = self.dispatcher("tank"), self.dispatcher("ultron")
        self.round(tank, "tank", (100, 10, 5), "REVISE")
        second, _ = self.round(ultron, "ultron", (100, 20, 5), "REVISE")
        self.assertEqual(second[:2], (115 * 60, (115 + 90) * 60))
        third, _ = self.round(tank, "tank", (1, 1, 1), "APPROVE")
        self.assertEqual(third[:2], (240 * 60, (240 + 90) * 60))
        self.assertEqual(third[2], {**dict.fromkeys(budget.INPUTS, 0), "attempt_gate": 30 * 60, "review": 10 * 60})

    def test_bad_worker_handoff_does_not_block_admission_unclaim_or_escalation(self):
        self.github = BudgetGitHub()
        tank = self.dispatcher("tank")
        wt = tank.FACTORY / "wt-7"
        (wt / ".factory").mkdir()
        (wt / ".factory" / "handoff-7.md").write_text("Notes\n<!-- factory-budget {…} -->")
        self.github.add_claim("tank", datetime.now(UTC))
        tank.escalate(7, "first escalation", None, code="gate_failed")
        tank.unclaim(7, "--remove-label", "ready-for-human", "--add-label", "ready-for-agent", check=True)
        [issue] = tank.frontier()
        self.assertNotIn("held", issue)
        tank.process_ticket(issue, 90, False)
        self.assertEqual(self.launched, ["tank"])
        tank.escalate(7, "second escalation", None, code="gate_failed")
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(self.github.issue["labels"], [{"name": "ready-for-human"}])

    def test_unusable_requeue_receipts_do_not_replace_usable_totals(self):
        valid = budget.handover({"generation_key": "", "elapsed_seconds": 30,
                                 "measured_seconds": {"review": 10}})
        for payload in (
            "{…}", "{}", '{"generation_key":"","elapsed_seconds":NaN,"measured_seconds":{}}',
            '{"generation_key":"","elapsed_seconds":30,"measured_seconds":{"review":[]}}',
            '{"generation_key":"","elapsed_seconds":-1,"measured_seconds":{}}',
        ):
            with self.subTest(payload=payload):
                comments = [
                    {"user": {"login": "bot"}, "body": "Factory requeue: nonce=n" + suffix + "\nnotes"}
                    for suffix in (valid, f"\n<!-- factory-budget {payload} -->")
                ]
                _, totals = budget.shared_state(comments, list, "local/claims", 7, "bot")
                self.assertEqual(totals["elapsed_seconds"], 30)

    def test_release_metadata_is_read_only_from_authenticated_headers(self):
        def comment(body, login="factory", association="NONE"):
            return {"body": body, "user": {"login": login}, "author_association": association}

        def receipt(seconds):
            return budget.handover({"generation_key": "", "elapsed_seconds": seconds,
                                    "measured_seconds": {}})

        def requeue(seconds, **kwargs):
            return comment("Factory requeue: nonce=n" + receipt(seconds) + "\nfindings", **kwargs)

        for comments, seconds in (
            ([], None), ([comment(None), {"body": "x"}], None), ([requeue(1), requeue(2)], 2),
            ([requeue(1, login="Factory")], 1), ([requeue(1), comment("Factory requeue: nonce=m\n")], 1),
            ([requeue(1), comment("thanks", login="mike", association="OWNER")], 1),
            ([requeue(1, login="alice")], None), ([requeue(1, login="mallory")], None),
            ([requeue(1), requeue(9, login="zed")], 1),
            ([comment("Factory requeue:" + receipt(2))], 2),
            ([requeue(1), comment("Factory requeue:" + receipt(9), login="mallory")], 1),
            ([comment(budget.FIX_CHECKPOINT + receipt(2))], 2),
            ([requeue(1), comment(budget.FIX_CHECKPOINT + receipt(9), login="mallory")], 1),
            ([requeue(1), comment("Factory dispatcher escalating: x")], 1),
            ([requeue(1), comment("Factory dispatcher escalating: x" + receipt(2))], 2),
            ([requeue(1), comment("Factory dispatcher escalating: x" + receipt(9), login="mallory")], 1),
            ([comment("Factory dispatcher escalating: x\n\nWorker handoff notes:\nnotes" + receipt(1))], None),
            ([comment("Note" + receipt(1))], None),
        ):
            with self.subTest(comments=comments):
                _, totals = budget.shared_state(comments, list, "local/claims", 7, "factory")
                self.assertEqual(totals and totals["elapsed_seconds"], seconds)

    def test_continuation_takes_the_largest_total_only_in_its_own_generation(self):
        def row(seconds, key):
            return {"event": "dispatch-budget", "generation_key": key, "elapsed_seconds": seconds,
                    "measured_seconds": {}}

        own = [row(150, "old"), row(50, "new"), {"event": "claimed"}]
        for receipt, expected in ((row(300, "old"), 50), (row(10, "new"), 50), (row(90, "new"), 90)):
            with self.subTest(receipt=receipt):
                self.assertEqual(budget.latest(budget.continued(own, receipt, "new"))["elapsed_seconds"], expected)
        self.assertEqual(budget.continued(own, None, "fresh"), [])
        self.assertEqual(budget.handover(None), "")

    def escalate_after_work(self, tank, worker=65):
        self.round(tank, "tank", (worker, 10, 5), "REJECT")
        tank.escalate(7, "needs operator", None, code="review_revise")

    def test_manager_releases_keep_the_escalated_total_on_another_host(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        root = self.root
        for decision, data in (
            ("RETRY", {}), ("REWRITE", {}), ("AUTHORIZE", {"justification": "Needed", "guidance": "Add tests"}),
            ("ROUTE", {"add": ["bug"], "remove": [], "guidance": "Route to bug worker"}),
        ):
            with self.subTest(decision=decision):
                self.root = root / decision
                self.root.mkdir()
                self.github = BudgetGitHub()
                tank, other = self.dispatcher("tank"), self.dispatcher("other")
                self.escalate_after_work(tank)
                with mock.patch.object(manage, "dispatch", tank):
                    manage.apply(7, self.github.issue, decision, "Revised requirements.", data, self.root)
                (elapsed, _, measured, _), escalate = self.round(other, "other", (1, 1, 1), "APPROVE")
                self.assertEqual(elapsed, 80 * 60)
                self.assertEqual((measured["attempt_gate"], measured["review"]), (600, 300))
                escalate.assert_not_called()

    def apply_fix(self, host, verdict):
        [escalation] = [row for row in lifecycle.read_events(host.EVENTS) if row["event"] == "escalate"]
        self.assertEqual(host.host_claims(7), [], "escalation released the claim")
        self.github.open_prs = [{"number": 70}]

        def worker(*args, **kwargs):
            budget.CURRENT.get().begin_attempt(args[5])
            self.now += 20 * 60
            with budget.measured("attempt_gate"):
                self.now += 10 * 60
            return self.launch(host.cfg.host_name)

        def review(*args):
            with budget.measured("review"):
                self.now += 5 * 60
            return verdict, "findings", False

        approve = FunctionType(dispatch.approve_pr.__code__, host.__dict__)
        with mock.patch.object(manage, "dispatch", host), mock.patch.multiple(
            host, worker_round=worker, pr_gate_and_review=review, push_agent=mock.DEFAULT,
            approve_pr=approve, _head_evidence_matches=mock.Mock(return_value=True),
            retain_handoff=mock.DEFAULT,
        ):
            manage.apply_fix(7, self.github.issue, {"worker": "default", "guidance": "Repair"},
                             Path(escalation["packet"]))

    def test_scheduled_fix_retries_failed_budget_history_without_a_new_decision(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        root = self.root
        for endpoint in ("comments", "timeline"):
            with self.subTest(endpoint=endpoint):
                self.root = root / endpoint
                self.assert_scheduled_fix_retries(endpoint)

    def assert_scheduled_fix_retries(self, endpoint):
        self.github = BudgetGitHub()
        tank = self.dispatcher("tank")
        tank.cfg.manager = ["fake-manager", "{prompt}"]
        tank.cfg.triage_host = "other"
        tank.cfg.workers["repair"] = tank.cfg.workers["default"]
        self.round(tank, "tank", (65, 10, 5), "REJECT")
        for event in self.github.timeline:
            event["created_at"] = "2026-01-01T00:00:00Z"
        tank.escalate(7, "needs operator", None, code="review_revise")
        reads = []
        provider, run = tank.gh_json, tank.run
        in_fix, refused = False, False

        def read(args):
            nonlocal in_fix, refused
            if args[:2] == ["pr", "view"]:
                in_fix = True
            if in_fix and args[:2] == ["api", "--paginate"]:
                resource = args[-1].rsplit("/", 1)[-1]
                reads.append(resource)
                if resource == endpoint and not refused:
                    refused = True
                    raise subprocess.CalledProcessError(1, args)
            return provider(args)

        def manager(cmd, *args, **kwargs):
            if cmd[0] == "fake-manager":
                return subprocess.CompletedProcess(
                    cmd, 0, 'DECISION: FIX\n{"worker":"repair","guidance":"Repair"}', "",
                )
            return run(cmd, *args, **kwargs)

        def worker(*args, **kwargs):
            self.assertEqual(reads, ["comments", "timeline", "comments"])
            allowance = budget.CURRENT.get()
            self.assertEqual(allowance.elapsed(), 80 * 60)
            allowance.begin_attempt(args[5])
            return False, "gate failed", None, None

        with mock.patch.object(manage, "dispatch", tank), \
                mock.patch.object(manage.handoff, "dispatch", tank), \
                mock.patch.object(manage.handoff, "handoff_pass"), \
                mock.patch.multiple(tank, gh_json=read, run=manager, worker_round=mock.Mock(side_effect=worker),
                                    VERIFIED_WORKERS={"repair"}):
            manage.manage_pass()
            tank.worker_round.assert_not_called()
            self.assertEqual(reads, ["comments"] if endpoint == "comments" else ["comments", "timeline"])
            in_fix = False
            reads.clear()
            manage.manage_pass()
            tank.worker_round.assert_called_once()

        rows = lifecycle.read_events(tank.EVENTS)
        self.assertEqual([row["event"] for row in rows if row["event"] in (
            "manage", "manage-pending", "manage-resume",
        )], ["manage", "manage-pending", "manage-resume"])
        self.assertEqual(self.github.issue["labels"], [{"name": config.LABEL_HUMAN}])

    def test_invalid_budget_timeline_does_not_launch_a_fix_or_claim(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.github = BudgetGitHub()
        tank, other = self.dispatcher("tank"), self.dispatcher("other")
        self.escalate_after_work(tank)
        self.github.timeline.append({"event": "labeled", "label": "ready-for-agent"})
        with self.assertRaisesRegex(ValueError, "invalid shared requeue timeline event"):
            self.apply_fix(tank, "APPROVE")
        other.run(["gh", "issue", "edit", "7", "--remove-label", "ready-for-human",
                   "--add-label", "ready-for-agent"])
        other.process_ticket(other.frontier()[0], 90, False)
        outcomes = [row.get("reason") for row in lifecycle.read_events(other.EVENTS)
                    if row.get("kind") == "exit" and row.get("stage") == "ticket"]
        self.assertEqual(outcomes, ["shared_budget_unavailable"])
        self.assertEqual(self.launched, ["tank"])

    def test_fix_stops_if_another_host_claims_during_the_budget_timeline_read(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.github = BudgetGitHub()
        tank = self.dispatcher("tank")
        self.escalate_after_work(tank)
        provider = tank.gh_json

        def read(args):
            result = provider(args)
            if args[-1].endswith("/timeline"):
                self.github.add_claim("other", datetime.now(UTC))
            return result

        with mock.patch.object(tank, "gh_json", side_effect=read):
            self.apply_fix(tank, "APPROVE")
        self.assertEqual(self.launched, ["tank"])
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def assert_fix_budget_continues(self, tank, other):
        self.assertEqual(self.github.issue["labels"], [{"name": config.LABEL_AGENT}])
        for host in (tank, other):
            resumed = host.ticket_budget(7, 90)
            self.assertEqual((resumed.elapsed(), resumed.remaining()), (1400 * 60, 40 * 60))
            self.assertEqual((resumed.measured["attempt_gate"], resumed.measured["review"]), (1200, 600))

    def test_fix_mutation_wait_requeues_with_its_budget_without_a_claim(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.github = BudgetGitHub()
        tank, other = self.dispatcher("tank"), self.dispatcher("other")
        self.escalate_after_work(tank, worker=1350)
        self.apply_fix(tank, tank.PR_GATE_WAIT)
        self.assertTrue(any(row["event"] == "mutation-proof-wait" for row in lifecycle.read_events(tank.EVENTS)))
        self.assert_fix_budget_continues(tank, other)

    def test_landing_conflict_after_fix_approval_keeps_budget_on_either_host(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        root = self.root
        for name in ("tank", "other"):
            with self.subTest(landing_host=name):
                self.root = root / name
                self.github = BudgetGitHub()
                tank, other = self.dispatcher("tank"), self.dispatcher("other")
                self.escalate_after_work(tank, worker=1350)
                self.apply_fix(tank, "APPROVE")
                self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual(self.github.issue["labels"], [{"name": config.LABEL_HUMAN}])
                landing = tank if name == "tank" else other
                context = FunctionType(dispatch.refresh_requeue_context.__code__, landing.__dict__)
                with mock.patch.object(landing, "refresh_requeue_context", context):
                    self.assertFalse(landing.refresh_pr_branch(7, 70, False))
                self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertIn("- `app.py`", other.host_claim_state(7)[1])
                self.assert_fix_budget_continues(tank, other)

    def test_fix_checkpoint_does_not_disguise_an_owner_requeue_as_a_factory_release(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.github = BudgetGitHub()
        tank, other = self.dispatcher("tank"), self.dispatcher("other")
        self.escalate_after_work(tank, worker=1350)
        self.apply_fix(tank, "APPROVE")
        self.assertEqual(other.ticket_budget(7, 90).elapsed(), 1400 * 60)
        other.run(["gh", "issue", "edit", "7", "--remove-label", "ready-for-human",
                   "--add-label", "ready-for-agent"])
        self.assertEqual(other.ticket_budget(7, 90).elapsed(), 0)

    def test_malformed_owner_decision_keeps_fix_human_and_admission_escalates(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        root = self.root
        receipt = {
            "repository": "local/claims", "ticket": 7, "decision": uuid.uuid4().hex,
            "actor": "@me", "intent": "resume",
        }
        for i, value in enumerate(([], {}, {**receipt, "decision": []})):
            with self.subTest(value=value):
                self.root = root / str(i)
                self.github = BudgetGitHub()
                tank, other = self.dispatcher("tank"), self.dispatcher("other")
                self.escalate_after_work(tank)
                other.run(["gh", "issue", "comment", "7", "--body", generation.SHARED_PREFIX + json.dumps(value)])
                self.github.comments[-1]["author_association"] = "OWNER"
                with self.assertRaisesRegex(ValueError, "invalid shared requeue decision"):
                    self.apply_fix(tank, "APPROVE")
                self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual(self.github.issue["labels"], [{"name": config.LABEL_HUMAN}])
                other.run(["gh", "issue", "edit", "7", "--remove-label", "ready-for-human",
                           "--add-label", "ready-for-agent"])
                [issue] = other.frontier()
                other.process_ticket(issue, 90, False)
                [escalation] = [row for row in lifecycle.read_events(other.EVENTS) if row["event"] == "escalate"]
                self.assertEqual(escalation["code"], "dispatcher_error")
                self.assertIn("invalid shared requeue decision", escalation["reason"])
                self.assertEqual(self.github.issue["labels"], [{"name": config.LABEL_HUMAN}])
        self.assertEqual(self.launched, ["tank"] * 3)

    def test_plain_owner_requeue_on_other_host_cannot_inherit_or_replay_old_totals(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.github = BudgetGitHub()
        tank, other = self.dispatcher("tank"), self.dispatcher("other")
        self.escalate_after_work(tank, worker=1350)
        # The same login can make a genuine manual requeue. There is no factory release receipt.
        other.run(["gh", "issue", "edit", "7", "--remove-label", "ready-for-human",
                   "--add-label", "ready-for-agent"])
        first, _ = self.round(other, "other", (91, 1, 1), "REVISE")
        self.assertEqual(first[0], 0)
        resumed, _ = self.round(tank, "tank", (1, 1, 1), "APPROVE")
        self.assertEqual(resumed[0], 93 * 60)
        self.assertEqual((resumed[2]["attempt_gate"], resumed[2]["review"]), (60, 60))

    def test_guarded_owner_release_supersedes_a_manager_release_receipt(self):
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.github = BudgetGitHub()
        tank, other = self.dispatcher("tank"), self.dispatcher("other")
        self.escalate_after_work(tank, worker=1350)
        # A manager posted before its label edit failed. The subsequently confirmed
        # owner decision, even with the same login, is the release that opens the budget.
        for body in (
            budget.manager_release("Factory manager: RETRY", None),
            generation.SHARED_PREFIX + json.dumps({
                "repository": "local/claims", "ticket": 7, "actor": "@me", "intent": "resume",
                "decision": uuid.uuid4().hex,
            }),
        ):
            other.run(["gh", "issue", "comment", "7", "--body", body])
            self.github.comments[-1]["author_association"] = "OWNER"
        other.run(["gh", "issue", "edit", "7", "--remove-label", "ready-for-human",
                   "--add-label", "ready-for-agent"])
        resumed, _ = self.round(other, "other", (1, 1, 1), "APPROVE")
        self.assertEqual(resumed[0], 0)


class RecoveryTest(TicketTest):
    def test_terminal_recovery_runs_after_the_cap_expired(self):
        lease = dispatch.LeaseRefused(subprocess.CompletedProcess(["git", "push"], 1), "remote moved")
        for failure, code in (
            (lease, "lease_refused"),
            (dispatch.WorkerUnavailable("no worker"), None),
            (FileNotFoundError("omp"), None),
            (RuntimeError("unexpected"), "dispatcher_error"),
            (budget.BudgetExceeded("1440"), "budget"),
        ):
            with self.subTest(failure=type(failure).__name__):
                self.events.unlink(missing_ok=True)
                clock = [0.0]
                commands = []
                original = dispatch._run

                def run(cmd, *args, commands=commands, original=original, **kwargs):
                    commands.append((cmd, args[-1], budget.CURRENT.get()))
                    return original(cmd, *args, **kwargs)

                def fail(*_args, clock=clock, commands=commands, failure=failure, **_kwargs):
                    clock[0] = 1e6
                    commands.clear()
                    raise failure

                raises = self.assertRaises(RuntimeError) if code == "dispatcher_error" else contextlib.nullcontext()
                with raises:
                    self.dispatch(
                        mock.patch.object(dispatch.time, "monotonic", side_effect=lambda clock=clock: clock[0]),
                        mock.patch.object(dispatch, "_run", side_effect=run),
                        mock.patch.object(dispatch, "worker_round", side_effect=fail),
                    )
                released = [cmd for cmd, *_ in commands if "--remove-assignee" in cmd]
                self.assertEqual(len(released), 1, "the claim must be given back")
                self.assertEqual({(timeout, active) for _, timeout, active in commands}, {(None, None)},
                                 "recovery runs with no time limit and the budget off")
                self.assertEqual([row["code"] for row in self.journaled("escalate")], [code] if code else [])
                self.assertIsNone(budget.CURRENT.get())


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = self.root / "events.jsonl"
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(budget.time, "time", side_effect=lambda: 1e9 + self.now))

    def budget(self, floor=1, cap=100, rows=()):
        return budget.Budget(7, floor, cap, self.journal, self.record, list(rows))

    def record(self, event, **fields):
        lifecycle.append(self.journal, {"event": event, **fields})

    def gate(self, kind, *, execution="g", parent="w", stage="gate", ticket=7, process=None):
        self.record("lifecycle", stage=stage, kind=kind, execution_id=execution, parent_execution_id=parent,
                    ticket=ticket, process=process or lifecycle._identity(os.getpid()),
                    at=datetime.fromtimestamp(1e9 + self.now, UTC).isoformat())

    def test_worker_is_not_killed_for_time_its_own_gates_take(self):
        self.now = 1000.0
        allowance = self.budget()
        reads = []
        rows_since = lifecycle.rows_since

        class Process:
            def wait(_self, timeout):
                self.now += 7
                if (kind := {1028: "enter", 1147: "exit"}.get(self.now)) is not None:
                    self.gate(kind)
                    for other in ("a-worker", "z-worker"):
                        self.gate(kind, execution=other, parent=other)
                    # Rows a busy journal also holds: none is a gate of this worker.
                    self.gate(kind, execution="c", stage="gate-check")
                    self.gate("result")
                    self.record("attempt")
                    self.record("review")
                raise subprocess.TimeoutExpired("worker", timeout)

        cfg = SimpleNamespace(exit_grace=0, idle_timeout=0)
        with budget.active(allowance), allowance.worker("w"), \
                mock.patch.object(dispatch, "cfg", cfg, create=True), \
                mock.patch.object(lifecycle, "rows_since",
                                  side_effect=lambda *args: reads.append(self.now) or rows_since(*args)), \
                mock.patch.object(dispatch, "_activity", return_value=(None,) * 4):
            fired = dispatch._watch(Process(), self.root, self.root, self.root, allowance.deadline(), (None,) * 4)
            self.assertEqual(fired, "budget_min")
        self.assertEqual(self.now, 1182, "first poll past 60 s of work plus the 119 s gate")
        self.assertEqual(reads[0], 1063, "the journal is not read before the deadline")
        row = budget.latest(lifecycle.read_events(self.journal))
        self.assertEqual(row["measured_seconds"]["worker_gate"], 119)
        # A second worker adds to the first one's gates.
        with allowance.worker("w2"):
            self.gate("enter", execution="g2", parent="w2")
            self.now += 5
        self.assertEqual(allowance.measured["worker_gate"], 124)

    def test_gate_running_when_the_deadline_strikes_moves_it(self):
        allowance = self.budget()
        polls = []

        class Process:
            def wait(_self, timeout):
                self.now += 60  # exactly the deadline, again and again
                polls.append(self.now)
                if len(polls) < 4:
                    raise subprocess.TimeoutExpired("worker", timeout)

        cfg = SimpleNamespace(exit_grace=0, idle_timeout=0)
        with budget.active(allowance), allowance.worker("w"), \
                mock.patch.object(dispatch, "cfg", cfg, create=True), \
                mock.patch.object(dispatch, "_activity", return_value=(None,) * 4):
            self.gate("enter")
            self.assertIsNone(
                dispatch._watch(Process(), self.root, self.root, self.root, allowance.deadline(), (None,) * 4))
        self.assertEqual(polls, [60, 120, 180, 240])

    def test_time_a_workers_gates_share_counts_once(self):
        """Gates as (start, end) in seconds of a 200 s worker; None is still running at its end."""
        for gates, seconds in (
            ([(0, None), (0, None)], 200),
            ([(60, 90), (60, 90)], 30),
            ([(60, 90), (70, 120)], 60),
            ([(60, 120), (70, 80)], 60),
            ([(10, 20), (20, 50), (100, 130)], 70),
            ([(50, 100), (150, None)], 100),
        ):
            with self.subTest(gates=gates):
                self.journal.unlink(missing_ok=True)
                begin = self.now = self.now + 500
                allowance = self.budget()
                moments = sorted((at, kind, str(index)) for index, gate in enumerate(gates)
                                 for at, kind in zip(gate, ("enter", "exit"), strict=True) if at is not None)
                with allowance.worker("w"):
                    for at, kind, execution in moments:
                        self.now = begin + at
                        self.gate(kind, execution=execution)
                    self.now = begin + 200
                self.assertEqual(allowance.measured["worker_gate"], seconds)

    def test_gate_its_worker_killed_stops_counting(self):
        """Killed 50 s into a 400 s worker, 20 s after the last row it or its check wrote."""
        for seen, seconds in ((False, 30), (True, 50)):
            with self.subTest(seen_running_when_killed=seen):
                self.journal.unlink(missing_ok=True)
                begin = self.now = self.now + 500
                killed = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                self.addCleanup(killed.wait)
                self.addCleanup(killed.kill)
                process = lifecycle._identity(killed.pid)
                allowance = self.budget()
                with allowance.worker("w"):
                    self.gate("enter", process=process)
                    self.now = begin + 30
                    self.gate("enter", execution="check", parent="g", stage="gate-check", process=process)
                    self.now = begin + 40
                    self.gate("enter", execution="other", parent="another", stage="gate-check", process=process)
                    self.now = begin + 50
                    if seen:
                        self.assertEqual(allowance.credit_worker(), allowance.started + 60 + 50)
                    killed.kill()
                    killed.wait()
                    for now in (100, 400):
                        self.now = begin + now
                        self.assertEqual(allowance.credit_worker(), allowance.started + 60 + seconds)
                self.assertEqual(allowance.measured["worker_gate"], seconds)

    def test_gate_whose_process_cannot_be_read_does_not_extend_the_deadline(self):
        allowance = self.budget()
        with allowance.worker("w"):
            self.gate("enter", process={"pid": 1})
            self.now += 90
        self.assertEqual(allowance.measured["worker_gate"], 0)

    def test_only_the_workers_own_gates_extend_its_deadline(self):
        for execution, parent, stage in (
            ("before", "a-worker", "gate"), ("after", "z-worker", "gate"),
            ("child", "w", "gate-check"), ("other", "w", "attempt"),
        ):
            with self.subTest(parent=parent, stage=stage):
                allowance = self.budget()
                with allowance.worker("w"):
                    self.gate("enter", execution=f"own-{execution}")
                    self.now += 30
                    self.gate("exit", execution=f"own-{execution}")
                    self.gate("enter", execution=execution, parent=parent, stage=stage)
                    self.now += 50  # time the worker's own gates do not share
                    self.gate("exit", execution=execution, parent=parent, stage=stage)
                self.assertEqual(allowance.measured["worker_gate"], 30)

    def test_clock_step_buys_a_worker_no_time(self):
        self.now = 500.0
        allowance = self.budget()
        with allowance.worker("w"):
            self.gate("enter")
            self.now += 40
            budget.time.time.side_effect = lambda: 1e9 + 4000
        self.assertEqual(allowance.measured["worker_gate"], 40)

    def rotate(self):
        with mock.patch.object(lifecycle, "MAX_BYTES", 1):
            self.record("padding")
        self.assertEqual([row for row in lifecycle.rows_since(self.journal, lifecycle.journal_mark(self.journal))], [])

    def test_rotation_keeps_the_time_of_gates_that_already_ended(self):
        for earlier in (False, True):
            with self.subTest(earlier_segment=earlier):
                # The same ticket's earlier runs, one of them never closed: not this pass's time.
                self.gate("enter", execution="crashed", parent="w", ticket=7)
                for stage in ("gate", "gate-check"):
                    self.gate("enter", execution=f"old-{stage}", stage=stage)
                self.record("lifecycle", stage="gate-check", kind="check", check="mutation", ticket=7,
                            execution_id="old-gate-check", parent_execution_id="g", at="")
                self.now += 10
                for stage in ("gate", "gate-check"):
                    self.gate("exit", execution=f"old-{stage}", stage=stage)
                if earlier:
                    self.rotate()
                self.now += 10
                allowance = self.budget()
                with budget.active(allowance), allowance.worker("w"):
                    for execution in ("one", "two"):
                        self.gate("enter", execution=execution)
                        self.now += 30
                        self.gate("exit", execution=execution)
                        self.now += 5
                        self.rotate()
                    self.assertEqual(allowance.credit_worker(), allowance.started + 60 + 60)
                with budget.active(allowance), budget.measured("pr_gate", mutations={"mutation"}):
                    self.record("lifecycle", stage="gate-check", kind="check", check="mutation", ticket=7,
                                execution_id="m", parent_execution_id="g", at="")
                    self.gate("enter", execution="m", stage="gate-check")
                    self.now += 50
                    self.gate("exit", execution="m", stage="gate-check")
                    self.rotate()
                    self.now += 3
                self.assertEqual(allowance.measured, {
                    "worker_gate": 60, "attempt_gate": 0, "pr_gate": 3, "mutation": 50, "review": 0})
                row = budget.latest(lifecycle.read_events(self.journal))
                self.assertEqual(row["measured_seconds"], allowance.measured)
                self.now += 100

    def test_only_the_tickets_mutation_check_in_a_pr_gate_counts_as_mutation(self):
        allowance = self.budget()
        for stage in budget.INPUTS[1:]:
            # Not the interned literal: callers build the name from the gate tier.
            with self.subTest(stage=stage), budget.active(allowance), \
                    budget.measured("".join(list(stage)), mutations={"mutation"}):
                for ticket, check, execution in ((7, "mutation", "m"), (6, "mutation", "t6"), (8, "mutation", "t8"),
                                                 (7, "lint", "l"), (7, "ruff", "r"), (None, "mutation", "n")):
                    self.record("lifecycle", stage="gate-check", kind="check", check=check, ticket=ticket,
                                execution_id=f"{stage}-{execution}", parent_execution_id="g", at="")
                    self.gate("enter", execution=f"{stage}-{execution}", stage="gate-check", ticket=ticket)
                self.now += 40
                self.gate("exit", execution=f"{stage}-m", stage="gate-check", ticket=7)
                self.now += 60
        self.assertEqual(allowance.measured, {
            "worker_gate": 0, "attempt_gate": 100, "pr_gate": 60, "mutation": 140, "review": 100})

    def test_later_pass_deadline_starts_at_the_pass_not_at_the_claim(self):
        self.now = 300.0
        allowance = self.budget(rows=[{"event": "dispatch-budget", "elapsed_seconds": 200,
                                       "measured_seconds": {"review": 50}}])
        self.assertEqual(allowance.deadline(), 360)
        self.assertEqual(allowance.effective(), 260)
        self.assertEqual(allowance.remaining(), 100 * 60 - 200)

    def test_callers_own_timeout_still_applies_and_is_measured(self):
        allowance = self.budget()
        with budget.active(allowance):
            with self.assertRaises(subprocess.TimeoutExpired), budget.measured("review", 30) as limit:
                self.assertEqual(limit, 30)
                self.now = 30
                raise subprocess.TimeoutExpired("review", 30)
            with budget.measured("review", 1e9) as limit:
                self.assertEqual(limit, 100 * 60 - 30)
        self.assertEqual(allowance.measured["review"], 30)
        with budget.measured("review", 5) as limit:
            self.assertEqual(limit, 5, "no ticket budget: the caller's timeout is unchanged")

    def test_cap_ends_exactly_at_its_last_second(self):
        allowance = self.budget(cap=2)
        self.now = 119
        self.assertEqual(allowance.remaining(), 1)
        self.now = 120
        with self.assertRaisesRegex(budget.BudgetExceeded, "^2$"):
            allowance.begin_attempt(1)
        self.assertEqual(lifecycle.read_events(self.journal), [])

    def test_stage_that_outlasts_the_cap_raises_and_is_still_recorded(self):
        allowance = self.budget(cap=2)
        with budget.active(allowance), self.assertRaises(budget.BudgetExceeded), budget.measured("attempt_gate"):
            self.now = 121
        row = budget.latest(lifecycle.read_events(self.journal))
        self.assertEqual((row["measured_seconds"]["attempt_gate"], row["elapsed_seconds"]), (121, 121))

    def test_rows_since_a_mark(self):
        def names(mark):
            return [row["event"] for row in lifecycle.rows_since(self.journal, mark)]

        missing = lifecycle.journal_mark(self.journal)
        self.assertEqual((missing, names(missing)), ((0, None), []))
        self.record("first")
        self.assertEqual(names(missing), ["first"])
        mark = lifecycle.journal_mark(self.journal)
        self.assertEqual(names(mark), [])
        self.record("second")
        self.assertEqual(names(mark), ["second"])
        self.rotate()
        self.record("third")
        self.assertEqual(names(mark), ["first", "second", "padding", "third"])
        later = lifecycle.journal_mark(self.journal)
        self.record("fourth")
        self.assertEqual(names(later), ["fourth"], "an archive older than the mark is not read")
        self.rotate()
        self.rotate()
        self.record("fifth")
        self.assertEqual(names(later), ["third", "fourth", "padding", "padding", "fifth"], "oldest first")


class EscalationTextTest(TicketTest):
    def test_budget_escalations_name_the_effective_budget_not_the_floor(self):
        """A worker that overruns floor plus gate time, on the first attempt and on a bounce."""
        for reviews, bounce in ((1, False), (0, True)):
            with self.subTest(bounce=bounce):
                self.events.unlink(missing_ok=True)
                self.state.write_text(json.dumps({"reviews": reviews}))
                self.write_config(check=[sys.executable, "-c", f"raise SystemExit({int(not bounce)})"])
                self.commit_config()
                clock = [0.0]
                workers = []
                original_run, original_worker = dispatch._run, dispatch.run_worker

                def run(cmd, *args, clock=clock, original=original_run, **kwargs):
                    result = original(cmd, *args, **kwargs)
                    clock[0] += 1800 if cmd[4:6] == ["factory", "gate"] else 0
                    return result

                def worker(*args, clock=clock, workers=workers, original=original_worker, **kwargs):
                    workers.append(args)
                    if len(workers) == 1:
                        return original(*args, **kwargs)
                    clock[0] += 91 * 60
                    return 143, "budget_min"

                self.dispatch(
                    mock.patch.object(dispatch.time, "monotonic", side_effect=lambda clock=clock: clock[0]),
                    mock.patch.object(dispatch, "_run", side_effect=run),
                    mock.patch.object(dispatch, "run_worker", side_effect=worker),
                )
                escalation, = self.journaled("escalate")
                self.assertEqual(escalation["code"], "budget")
                self.assertIn("effective budget 120 min" if bounce else "wall-clock budget (120 min) exceeded",
                              escalation["reason"])


class DeadlineTest(TicketTest):
    def passes(self, *, gates_fail=0, worker_minutes=90, own_gate=0, reviews=1):
        """Workers that take `worker_minutes`, of which `own_gate` ran their own gate."""
        self.state.write_text(json.dumps({"reviews": reviews}))
        runs = self.base / "runs"
        runs.write_text("")
        self.write_config(check=[sys.executable, "-c", (
            f"from pathlib import Path; p = Path({str(runs)!r}); p.write_text(p.read_text() + 'x'); "
            f"raise SystemExit(len(p.read_text()) <= {gates_fail})")])
        self.commit_config()
        clock = [0.0]
        original = dispatch.run_worker
        workers = []

        def worker(*args, **kwargs):
            result = original(*args, **kwargs)
            workers.append(args)
            if len(workers) == 1:
                clock[0] += worker_minutes * 60
                budget.CURRENT.get().measured["worker_gate"] += own_gate * 60
            return result

        self.dispatch(
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(dispatch, "run_worker", side_effect=worker),
        )
        return len(workers)

    def test_a_deadline_reached_exactly_still_allows_another_attempt(self):
        self.assertEqual(self.passes(gates_fail=1), 2)
        self.assertEqual(self.journaled("escalate"), [])

    def test_a_failed_gate_with_time_left_is_retried(self):
        self.assertEqual(self.passes(gates_fail=1, worker_minutes=10), 2)
        self.assertEqual(self.journaled("escalate"), [])

    def test_a_deadline_reached_exactly_still_allows_a_review_bounce(self):
        self.assertEqual(self.passes(reviews=0), 2)
        self.assertEqual(self.journaled("escalate"), [])

    def test_time_a_finished_worker_spent_on_its_own_gate_does_not_expire_it(self):
        self.assertEqual(self.passes(worker_minutes=100, own_gate=20), 1)
        self.assertEqual([row["gate"] for row in self.journaled("attempt")], ["PASS"])
        self.assertEqual(len(self.journaled("approved")), 1)


class StopTreeTest(unittest.TestCase):
    """Real processes: a worker in its own session, as `run_worker` starts it."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def start(self, **options):
        """`root` starts a helper that leaves an orphan in root's group, and a command two
        sessions deep. Returns root and the pids below it."""
        (self.root / "leaf.py").write_text(
            "import os, sys, time\nfrom pathlib import Path\n"
            "Path(sys.argv[1] + '.tmp').write_text(str(os.getpid()))\n"
            "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\ntime.sleep(60)\n")
        (self.root / "root.py").write_text(
            "import signal, subprocess, sys\nfrom pathlib import Path\n"
            "def stop(*_):\n    Path('stopped').write_text('clean')\n    sys.exit(3)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "subprocess.run([sys.executable, '-c', 'import subprocess, sys; "
            "subprocess.Popen([sys.executable, *sys.argv[1:]])', 'leaf.py', 'orphan'])\n"
            f"subprocess.run([sys.executable, '-c', {DETACH!r}, '-c', {DETACH!r}, 'leaf.py', 'detached'])\n")
        process = subprocess.Popen([sys.executable, "root.py"], cwd=self.root, **options)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        files = [self.root / name for name in ("orphan", "detached")]
        end = MONOTONIC() + 20
        while not all(file.exists() for file in files):
            self.assertLess(MONOTONIC(), end)
            time.sleep(0.01)
        pids = [int(file.read_text()) for file in files]
        for pid in pids:
            self.addCleanup(dispatch._signal, pid, signal.SIGKILL)
        return process, pids

    def test_reused_gate_check_pid_is_not_stopped(self):
        with lifecycle.scope(self.root / "events.jsonl", "gate-check") as execution, \
                subprocess.Popen([sys.executable, "-c", "input()"],
                                 start_new_session=True, stdin=subprocess.PIPE) as process:
            try:
                execution.child(process.pid)
                child = lifecycle.read_events(execution.path)[-1]["child_process"]
                self.assertTrue(lifecycle.process_is_alive(child))
                dispatch._stop_registered_check({**child, "start_ticks": child["start_ticks"] - 1})
                process.communicate(b"\n", timeout=2)
                self.assertEqual(process.returncode, 0)
            finally:
                process.kill()
                process.wait()
                execution.child_done(process.pid)

    def test_worker_ends_cleanly_and_nothing_it_started_survives(self):
        process, (orphan, detached) = self.start(start_new_session=True)
        sent = []
        original = dispatch._signal
        with mock.patch.object(dispatch, "_signal",
                               side_effect=lambda pid, sig: sent.append((pid, sig)) or original(pid, sig)), \
                mock.patch.object(dispatch, "log") as log:
            dispatch._stop(process)
        self.assertEqual(process.returncode, 3, "the worker handled SIGTERM itself")
        self.assertEqual((self.root / "stopped").read_text(), "clean")
        wait_gone(self, orphan)
        wait_gone(self, detached)
        log.assert_not_called()
        killed = {pid for pid, sig in sent if sig == signal.SIGKILL}
        self.assertEqual(len(killed), 2, "the leaders of both other sessions")
        self.assertIn(detached, killed)
        frozen = [pid for pid, sig in sent if sig == signal.SIGSTOP]
        self.assertEqual(len(frozen), 5, "once each: those two and the three in the worker's group")
        self.assertLess(killed | {process.pid, orphan}, set(frozen))
        self.assertLess(max(i for i, (_, sig) in enumerate(sent) if sig == signal.SIGSTOP),
                        min(i for i, (_, sig) in enumerate(sent) if sig != signal.SIGSTOP),
                        "everything is frozen before anything is killed")

    def test_timed_out_command_dies_with_what_it_started(self):
        process, (orphan, detached) = self.start()
        dispatch._stop_tree(process.pid)
        self.assertEqual(process.wait(timeout=20), -signal.SIGKILL)
        self.assertFalse((self.root / "stopped").exists())
        wait_gone(self, detached)
        os.kill(orphan, 0)  # in this test's own group, which a command's timeout must not touch

    def test_command_timeout_stops_the_tree(self):
        pid = self.root / "pid"
        (self.root / "leaf.py").write_text(
            f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)")
        with lifecycle.scope(self.root / "events.jsonl", "gate"), self.assertRaises(subprocess.TimeoutExpired):
            dispatch.run([sys.executable, "-c", DETACH, str(self.root / "leaf.py")], timeout=3)
        wait_gone(self, int(pid.read_text()))

    def test_interrupted_listing_leaves_nothing_frozen(self):
        process, _ = self.start(start_new_session=True)
        with mock.patch.object(dispatch, "_pgrep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            dispatch._stop_tree(process.pid, signal.SIGTERM)
        self.assertEqual(process.wait(timeout=20), 3)

    def test_without_pgrep_the_process_itself_is_still_stopped(self):
        process, _ = self.start(start_new_session=True)
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}), mock.patch.object(dispatch, "log") as log:
            dispatch._stop_tree(process.pid)
        self.assertEqual(process.wait(timeout=20), -signal.SIGKILL)
        self.assertIn("cannot list processes to stop", log.call_args.args[0])


class ManagerFixTest(unittest.TestCase):
    setUp = test_manager_fix_outcomes.ManagerFixOutcomeTest.setUp
    patched = test_manager_fix_outcomes.ManagerFixOutcomeTest.patched
    events = test_manager_fix_outcomes.ManagerFixOutcomeTest.events
    prepare_fix = test_manager_fix_outcomes.ManagerFixOutcomeTest.prepare_fix

    def fix(self, labels, owned=True):
        # `gh` returns fresh strings, never the constants the code compares them with.
        issue = {**self.github.issue(), "labels": json.loads(json.dumps([{"name": label} for label in labels]))}
        with self.patched(), mock.patch.object(dispatch, "escalate") as escalate, \
                mock.patch.object(manage, "_manager_owns_ticket", side_effect=[True] + [owned] * 9):
            manage.apply_fix(9, issue, {"worker": "default", "guidance": "Repair"}, self.packet)
        self.assertIsNone(budget.CURRENT.get())
        return escalate

    def test_fix_runs_on_the_tickets_remaining_cap(self):
        reason = "hard wall-clock cap (1440 min) exceeded during manager FIX"
        self.prepare_fix()
        dispatch.record("dispatch-budget", ticket=9, attempt=1, effective_seconds=0, elapsed_seconds=1440 * 60,
                        measured_seconds={})
        escalate = self.fix([])
        escalate.assert_called_once_with(9, reason, None, code="budget")
        self.fix([], owned=False).assert_not_called()
        cause = str(uuid.uuid4())
        with mock.patch.object(dispatch, "_latest_decision_id", return_value=cause):
            self.fix([config.LABEL_HUMAN]).assert_not_called()
        receipt = self.events("decision")[-1]
        self.assertEqual(receipt["causes"], [{"decision_id": cause, "relation": "follows"}])
        self.assertEqual(receipt["options"],
                         [{"option": "FIX_FAILED", "eligible": True, "reason": f"budget: {reason}"}])
        self.assertEqual((receipt["chosen"], receipt["rationale"]), ("FIX_FAILED", f"budget: {reason}"))
        self.assertEqual(self.events("attempt"), [])

    def test_fix_waits_on_a_host_without_pgrep(self):
        self.prepare_fix()
        with mock.patch.object(manage.shutil, "which", side_effect=lambda tool: None if tool == "pgrep" else tool), \
                self.assertRaisesRegex(dispatch.WorkerUnavailable, "pgrep is not on PATH"):
            self.fix([])
        self.assertEqual(len(self.events("manage-pending")), 1)
        self.assertEqual(self.events("attempt"), [])

    def test_fix_attempt_journals_its_budget(self):
        self.prepare_fix()
        self.cfg.budget_min = 30
        with mock.patch.object(dispatch, "pr_gate_and_review", return_value=("REVISE", "no", False)):
            self.fix([])
        rows = self.events("dispatch-budget")
        self.assertEqual({row["floor_seconds"] for row in rows}, {1800})
        self.assertGreater(rows[-1]["measured_seconds"]["attempt_gate"], 0)


class ConfigurationTest(unittest.TestCase):
    load = test_host_config.HostDispatchCapTest.load
    doctor_rows = test_host_config.HostDispatchCapTest.doctor_rows

    def config(self, settings):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return self.load(root, {}, '[repo]\nslug = "acme/widgets"\n[dispatch]\n' + settings)

    def test_floor_and_cap(self):
        for text, expected in (("", (90, 1440)), ("budget_min = 1440\n", (1440, 1440)),
                               ("budget_min = 1\nbudget_cap_min = 1\n", (1, 1))):
            with self.subTest(text=text):
                cfg = self.config(text)
                self.assertEqual((cfg.budget_min, cfg.budget_cap_min), expected)
                self.assertEqual(config.unknown_keys(cfg.raw_repo), [])
        for value in ("0", "-1", "1.5", "true", '"90"'):
            with self.subTest(value=value), self.assertRaisesRegex(
                    config.ConfigError, "dispatch.budget_cap_min must be a positive integer$"):
                self.config(f"budget_cap_min = {value}\n")
        with self.assertRaisesRegex(config.ConfigError, r"budget_min \(1441\) must not exceed .*budget_cap_min \(1440\)"):
            self.config("budget_min = 1441\n")

    def test_doctor_shows_the_effective_budget_and_the_cap(self):
        cfg = self.config("budget_min = 300\nbudget_cap_min = 2000\n")
        row = self.doctor_rows(cfg, {})["dispatch budget"]
        self.assertEqual(row["status"], "INFO")
        self.assertEqual(self.doctor_rows(cfg, {})["pgrep on PATH"]["status"], "PASS")
        self.assertEqual(row["detail"], "effective 300 min, no attempt measured yet; "
                         "floor 300 min (budget_min); hard cap 2000 min (budget_cap_min)")
        for effective in (60, 372.44 * 60):
            lifecycle.append(cfg.factory / "events.jsonl", {
                "event": "dispatch-budget", "ticket": 7, "attempt": 2, "effective_seconds": effective,
                "earlier_work_seconds": 120,
                "measured_seconds": {**dict.fromkeys(budget.INPUTS, 0), "attempt_gate": 1740, "mutation": 2604},
            })
        self.assertEqual(
            self.doctor_rows(cfg, {})["dispatch budget"]["detail"],
            "effective 372.4 min for #7 attempt 2 (measured min: worker_gate 0, attempt_gate 29, pr_gate 0, "
            "mutation 43.4, review 0; earlier passes' work 2); "
            "floor 300 min (budget_min); hard cap 2000 min (budget_cap_min)")
        lifecycle.append(cfg.factory / "events.jsonl", {
            "event": "dispatch-budget", "ticket": 8, "attempt": None, "effective_seconds": 60,
            "earlier_work_seconds": 0, "measured_seconds": dict.fromkeys(budget.INPUTS, 0),
        })
        self.assertIn("min for #8 (measured", self.doctor_rows(cfg, {})["dispatch budget"]["detail"])

    def test_command_line_floor_is_checked_once_against_the_cap(self):
        cfg = config.Config(Path("/nonexistent"), "acme/widgets")
        for minutes, code in ((1441, 2), (1440, None), (1439, None)):
            with self.subTest(minutes=minutes), mock.patch.object(dispatch.config, "load", return_value=cfg), \
                    mock.patch.object(dispatch, "configure"), \
                    mock.patch.object(dispatch, "cfg", cfg, create=True), \
                    mock.patch.object(dispatch, "github_preflight", return_value=75) as preflight, \
                    contextlib.redirect_stderr(io.StringIO()):
                argv = ["--dry-run", "--ticket", "7", "--budget-min", str(minutes)]
                if code is None:
                    self.assertEqual(dispatch.main(argv), 75)
                    continue
                with self.assertRaises(SystemExit) as stopped:
                    dispatch.main(argv)
                self.assertEqual(stopped.exception.code, code)
                preflight.assert_not_called()

    def test_settings_refuse_a_floor_above_the_cap_without_writing(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(test_settings.isolated_xdg(base))
        repo = test_settings.make_repo(base, "[dispatch]\nbudget_cap_min = 180\n")
        revision = settings.snapshot(repo)["revision"]
        refused = settings.save(repo, {"revision": revision, "changes": {"dispatch.budget_min": 181}})
        self.assertEqual(refused, {
            "ok": False, "error": "dispatch.budget_min must be at most 180 (dispatch.budget_cap_min)",
            "errors": {"dispatch.budget_min": "must be at most 180 (dispatch.budget_cap_min)"},
        })
        self.assertEqual(config.load(repo).budget_min, 90)
        self.assertTrue(settings.save(repo, {"revision": revision, "changes": {"dispatch.budget_min": 180}})["ok"])
        self.assertEqual(config.load(repo).budget_min, 180)
        revision = settings.snapshot(repo)["revision"]
        self.assertTrue(settings.save(repo, {"revision": revision, "changes": {"dispatch.budget_min": 179}})["ok"])


if __name__ == "__main__":
    unittest.main()
