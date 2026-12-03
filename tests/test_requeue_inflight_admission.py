"""Explicit host requeues win against admissions already in flight."""
import copy
import json
import subprocess
import threading
import unittest
from unittest import mock

from factory import config, decisions, lifecycle
from tests.test_host_claims import FakeGitHub
from tests.test_host_claims import HostClaimRaceTest as ClaimHarness
from tests.test_host_pin_retention import HostRequeueActionTest as ActionHarness


class RequeueInflightAdmissionTest(unittest.TestCase):
    base_set_up = ActionHarness.setUp
    transport = ActionHarness.transport
    base_transport = ActionHarness.base_transport
    via_mcp = ActionHarness.via_mcp
    apply_mcp = ActionHarness.apply_mcp
    dispatcher = ClaimHarness.dispatcher
    launch = ClaimHarness.launch

    def setUp(self):
        self.base_set_up()
        self.issue["labels"].append({"name": config.LABEL_AGENT})
        self.issue["assignees"] = []
        self.github = FakeGitHub()
        self.github.issue = self.issue
        self.launched = []
        self.tank = self.dispatcher("tank")

    def assert_requeue_beats_inflight_admission(self, requeue):
        ultron = self.dispatcher("ultron")
        acquire_host_claim = ultron.acquire_host_claim
        interleavings = 0

        def acquire(n, stale_issue, stale_claims, **kwargs):
            nonlocal interleavings
            interleavings += 1
            self.assertEqual(stale_claims, [])
            self.assertIn(config.LABEL_AGENT, {row["name"] for row in stale_issue["labels"]})
            self.assertFalse(any(row["name"].startswith("host:") for row in stale_issue["labels"]))

            requeue()

            labels = {row["name"] for row in self.issue["labels"]}
            self.assertIn(config.LABEL_AGENT, labels)
            self.assertIn("host:tank", labels)
            return acquire_host_claim(n, stale_issue, stale_claims, **kwargs)

        with mock.patch.object(ultron, "acquire_host_claim", side_effect=acquire):
            ultron.process_ticket(copy.deepcopy(self.issue), 1, False)

        self.assertEqual(interleavings, 1)
        self.assertEqual(self.launched, [])
        self.assertEqual(
            [row["name"] for row in self.issue["labels"] if row["name"].startswith("host:")],
            ["host:tank"],
        )
        self.assertFalse(any("Factory claim: host=ultron " in row["body"] for row in self.github.comments))

        tank = self.tank
        tank.process_ticket(copy.deepcopy(self.issue), 1, False)
        self.assertEqual(self.launched, ["tank"])
        self.assertTrue(any("Factory claim: host=tank " in row["body"] for row in self.github.comments))

    def test_dispatcher_explicit_requeue_blocks_inflight_foreign_acquire(self):
        tank = self.tank

        def requeue():
            tank.unclaim(
                7,
                "--remove-label", "ready-for-human",
                "--add-label", config.LABEL_AGENT,
                host="tank",
            )
            pins = [row for row in lifecycle.read_events(tank.EVENTS)
                    if row.get("event") == "requeue-host-pinned"]
            self.assertEqual([(row["ticket"], row["host"]) for row in pins], [(7, "tank")])

        self.assert_requeue_beats_inflight_admission(requeue)

    def test_mcp_explicit_requeue_blocks_inflight_foreign_acquire(self):
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"})
        self.assertNotIn("error", preview, preview)

        def requeue():
            receipt = self.apply_mcp(preview)
            self.assertEqual(receipt["status"], "success")
            pins = [row for row in lifecycle.read_events(self.cfg.factory / "events.jsonl")
                    if row.get("event") == "requeue-host-pinned"]
            self.assertEqual(
                [(row["ticket"], row["host"], row["caller"]) for row in pins],
                [(7, "tank", "mcp")],
            )

        self.assert_requeue_beats_inflight_admission(requeue)

    def test_losing_admission_cleans_own_label_unless_explicitly_pinned(self):
        tank = self.tank
        read, run = tank.gh_json, tank.run
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                self.issue["labels"] = [{"name": config.LABEL_AGENT}]
                if pinned:
                    self.issue["labels"].append({"name": "host:tank"})
                self.github.comments.clear()
                admission = copy.deepcopy(self.issue)

                def withdraw_after_claim(args):
                    result = read(args)
                    if "--method" in args and args[args.index("--method") + 1] == "POST":
                        self.issue["labels"] = [
                            row for row in self.issue["labels"] if row["name"] != config.LABEL_AGENT
                        ]
                        self.issue["labels"].append({"name": "host:ultron"})
                    return result

                def refuse_own_removal(cmd, *args, **kwargs):
                    if "--remove-label" in cmd:
                        self.assertEqual(cmd[cmd.index("--remove-label") + 1], "host:tank")
                        raise subprocess.CalledProcessError(1, cmd, stderr="label cleanup failed")
                    return run(cmd, *args, **kwargs)

                with mock.patch.object(tank, "gh_json", side_effect=withdraw_after_claim), \
                        mock.patch.object(tank, "run", side_effect=refuse_own_removal):
                    if pinned:
                        self.assertIsNone(tank.acquire_host_claim(7, admission, []))
                        self.assertEqual(self.github.comments, [])
                    else:
                        with self.assertRaises(subprocess.CalledProcessError):
                            tank.acquire_host_claim(7, admission, [])
                        self.assertEqual([row["host"] for row in tank.host_claims(7)], ["tank"])
                self.assertEqual(
                    {row["name"] for row in self.issue["labels"]},
                    {"host:tank", "host:ultron"} if pinned else {"host:ultron"},
                )

    def assert_target_loser_preserves_pin(self, *, named_action, delayed_release):
        tank = self.tank
        self.issue["labels"] = [{"name": config.LABEL_HUMAN}, {"name": config.LABEL_AGENT}]
        stale = copy.deepcopy(self.issue)
        stale["assignees"] = []
        self.issue["assignees"] = []
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}) if named_action else None
        release_started, finish_release = threading.Event(), threading.Event()
        release = tank.HostClaim.release
        contenders, errors = [], []
        append = lifecycle.append

        def paused_release(claim, **kwargs):
            release_started.set()
            if delayed_release and not finish_release.wait(5):
                raise AssertionError("requeue did not finish while losing release was paused")
            return release(claim, **kwargs)

        def contend():
            try:
                self.assertIsNone(tank.acquire_host_claim(7, stale, []))
            except AssertionError as exc:
                errors.append(exc)

        def audit(path, row):
            if row.get("event") == "requeue-host-pinned":
                contender = threading.Thread(target=contend)
                contenders.append(contender)
                contender.start()
                self.assertTrue(release_started.wait(5))
                if not delayed_release:
                    contender.join(5)
                    self.assertFalse(contender.is_alive())
            return append(path, row)

        with mock.patch.object(tank.HostClaim, "release", paused_release), \
                mock.patch.object(lifecycle, "append", side_effect=audit):
            try:
                if named_action:
                    self.assertEqual(self.apply_mcp(preview)["status"], "success")
                else:
                    tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                                 "--add-label", config.LABEL_AGENT, host="tank")
            finally:
                finish_release.set()
                for contender in contenders:
                    contender.join(5)
                    self.assertFalse(contender.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(contenders), 1)
        self.assertEqual({row["name"] for row in self.issue["labels"]},
                         {config.LABEL_AGENT, "host:tank"})
        self.assertEqual(self.github.comments, [])
        ultron = self.dispatcher("ultron" if delayed_release else "thor")
        ultron.process_ticket(copy.deepcopy(self.issue), 1, False)
        self.assertEqual(self.launched, [])

    def test_dispatcher_target_loser_cannot_erase_requeue_pin(self):
        for delayed in (False, True):
            with self.subTest(delayed_release=delayed):
                self.assert_target_loser_preserves_pin(named_action=False, delayed_release=delayed)

    def test_mcp_target_loser_cannot_erase_requeue_pin(self):
        for delayed in (False, True):
            with self.subTest(delayed_release=delayed):
                self.assert_target_loser_preserves_pin(named_action=True, delayed_release=delayed)

    def assert_admitted_target_rechecked(self, *, release_before_recheck):
        self.issue["labels"] = [
            {"name": config.LABEL_HUMAN},
            {"name": config.LABEL_AGENT},
        ]
        self.issue["assignees"] = []
        self.github.comments = []
        tank = self.tank
        tank._HOST_CLAIMS.pop(7, None)
        stale = copy.deepcopy(self.issue)
        run = tank.run
        claim = None
        released = False

        def interleave(cmd, *args, **kwargs):
            nonlocal claim, released
            if (
                claim is None
                and cmd[:3] == ["gh", "issue", "edit"]
                and "--remove-label" in cmd
                and cmd[cmd.index("--remove-label") + 1] == config.LABEL_AGENT
            ):
                claim = tank.acquire_host_claim(7, stale, [])
                self.assertIsNotNone(claim)
            result = run(cmd, *args, **kwargs)
            if (
                release_before_recheck
                and claim is not None
                and not released
                and "--remove-assignee" in cmd
            ):
                released = True
                claim.release()
            return result

        error = None
        with mock.patch.object(tank, "run", side_effect=interleave):
            try:
                tank.unclaim(
                    7,
                    "--remove-label", config.LABEL_HUMAN,
                    "--add-label", config.LABEL_AGENT,
                    host="tank",
                )
            except ValueError as exc:
                error = exc

        self.assertIsNotNone(claim)
        labels = {row["name"] for row in self.issue["labels"]}
        if release_before_recheck:
            tank._HOST_CLAIMS.pop(7, None)
            self.assertIsNone(error)
            self.assertEqual(labels, {config.LABEL_AGENT, "host:tank"})
            self.assertEqual(self.github.comments, [])
            return

        claim.release()
        tank._HOST_CLAIMS.pop(7, None)
        self.assertIsNotNone(error)
        self.assertNotIn(config.LABEL_AGENT, labels)
        self.assertIn("host:tank", labels)
        self.assertNotIn(config.LABEL_AGENT, {row["name"] for row in self.issue["labels"]})

    def test_dispatcher_rechecks_admitted_target_before_publishing_pin(self):
        for released in (False, True):
            with self.subTest(release_before_recheck=released):
                self.assert_admitted_target_rechecked(release_before_recheck=released)


    def test_stale_unpinned_target_cleanup_cannot_unpin_successful_requeue(self):
        for named_action in (False, True):
            for before_pin in (False, True):
                with self.subTest(named_action=named_action, before_pin=before_pin):
                    self.assert_stale_target_cleanup_safe(named_action, before_pin)

    def assert_stale_target_cleanup_safe(self, named_action, before_pin):
        tank = self.tank
        self.issue["labels"] = [{"name": config.LABEL_HUMAN}, {"name": config.LABEL_AGENT}]
        self.issue["assignees"] = []
        self.github.comments.clear()
        stale = copy.deepcopy(self.issue)
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}) if named_action else None
        posting, resume_post = threading.Event(), threading.Event()
        releasing, resume_release = threading.Event(), threading.Event()
        read, run, release, append = tank.gh_json, tank.run, tank.HostClaim.release, lifecycle.append
        errors = []

        def read_claim(args):
            if "--method" in args and args[args.index("--method") + 1] == "POST":
                posting.set()
                self.assertTrue(resume_post.wait(5))
            return read(args)

        def pause_release(claim, **kwargs):
            releasing.set()
            self.assertTrue(resume_release.wait(5))
            return release(claim, **kwargs)

        def contend():
            try:
                self.assertIsNone(tank.acquire_host_claim(7, stale, []))
            except (AssertionError, subprocess.CalledProcessError) as exc:
                errors.append(exc)

        def start_cleanup():
            resume_post.set()
            self.assertTrue(releasing.wait(5))

        def edit(cmd, *args, **kwargs):
            if before_pin and "--add-label" in cmd and "host:tank" in cmd:
                start_cleanup()
            return run(cmd, *args, **kwargs)

        def transport(argv, **kwargs):
            if argv[:2] == ["gh", "api"] and any("/comments" in arg for arg in argv):
                pages = [[{**row, "user": {"login": "alice"}} for row in self.github.comments]]
                return subprocess.CompletedProcess(argv, 0, json.dumps(pages), "")
            if before_pin and "--add-label" in argv and "host:tank" in argv:
                start_cleanup()
            return self.transport(argv, **kwargs)

        def audit(path, row):
            if not before_pin and row.get("event") == "requeue-host-pinned":
                start_cleanup()
            return append(path, row)

        with mock.patch.object(tank, "gh_json", side_effect=read_claim), \
                mock.patch.object(tank, "run", side_effect=edit), \
                mock.patch.object(tank.HostClaim, "release", pause_release), \
                mock.patch.object(decisions, "_run", side_effect=transport), \
                mock.patch.object(lifecycle, "append", side_effect=audit):
            contender = threading.Thread(target=contend)
            contender.start()
            try:
                self.assertTrue(posting.wait(5))
                if named_action:
                    receipt = self.apply_mcp(preview)
                    self.assertEqual(receipt["status"], "uncertain" if before_pin else "success")
                elif before_pin:
                    with self.assertRaisesRegex(ValueError, "unresolved host claim"):
                        tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                                     "--add-label", config.LABEL_AGENT, host="tank")
                else:
                    tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                                 "--add-label", config.LABEL_AGENT, host="tank")
            finally:
                resume_post.set()
                resume_release.set()
                contender.join(5)
                self.assertFalse(contender.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.github.comments, [])
        labels = {row["name"] for row in self.issue["labels"]}
        if before_pin:
            self.assertNotIn(config.LABEL_AGENT, labels)
        else:
            self.assertEqual(labels, {config.LABEL_AGENT, "host:tank"})
            self.dispatcher("thor" if named_action else "ultron").process_ticket(
                copy.deepcopy(self.issue), 1, False,
            )
            self.assertEqual(self.launched, [])

    def test_pre_admission_pin_survives_transient_label_absence(self):
        tank = self.tank
        self.issue["labels"] = json.loads(
            '[{"name": "ready-for-agent"}, {"name": "host:tank"}]'
        )
        admission = copy.deepcopy(self.issue)
        read = tank.gh_json
        posted = False

        def interleave(args):
            nonlocal posted
            result = read(args)
            if "--method" in args and args[args.index("--method") + 1] == "POST":
                posted = True
                self.issue["labels"] = []
            elif posted and args[:2] == ["issue", "view"]:
                # The final admission snapshot is unready and temporarily unpinned;
                # restore the explicit pin before the losing contender cleans up.
                self.issue["labels"] = [{"name": "host:tank"}]
            return result

        with mock.patch.object(tank, "gh_json", side_effect=interleave):
            self.assertIsNone(tank.acquire_host_claim(7, admission, []))

        self.assertTrue(posted)
        self.assertEqual(self.issue["labels"], [{"name": "host:tank"}])
        self.assertEqual(self.github.comments, [])
        self.assertFalse(any("--remove-label" in args and "host:tank" in args
                             for _, args in self.github.calls))

    def test_failed_claim_post_cannot_remove_a_concurrent_explicit_pin(self):
        tank = self.tank
        read = tank.gh_json

        def fail_post(args):
            if "--method" in args and args[args.index("--method") + 1] == "POST":
                tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                             "--add-label", config.LABEL_AGENT, host="tank")
                raise subprocess.CalledProcessError(1, args)
            return read(args)

        with mock.patch.object(tank, "gh_json", side_effect=fail_post), \
                self.assertRaises(subprocess.CalledProcessError):
            tank.acquire_host_claim(7, copy.deepcopy(self.issue), [])
        self.assertEqual({row["name"] for row in self.issue["labels"]},
                         {config.LABEL_AGENT, "host:tank"})
        self.assertEqual(self.github.comments, [])

    def assert_completed_loser_cleanup_blocks_publication(self, named_action, during_claim_read):
        tank = self.tank
        self.issue["labels"] = [
            {"name": config.LABEL_HUMAN}, {"name": config.LABEL_AGENT},
            {"name": "bug"}, {"name": "retained-work"},
        ]
        stale = copy.deepcopy(self.issue)
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}) if named_action else None
        read, run, release = tank.gh_json, tank.run, tank.HostClaim.release
        pending = []
        started = pinned = cleaned = False

        def defer_release(claim, **kwargs):
            self.assertTrue(kwargs["remove_label"])
            pending.append((claim, kwargs))

        def finish_cleanup():
            nonlocal cleaned
            claim, kwargs = pending.pop()
            cleaned = True
            release(claim, **kwargs)
            self.assertEqual(self.github.comments, [])
            self.assertNotIn({"name": "host:tank"}, self.issue["labels"])

        def after_command(argv, result):
            nonlocal started, pinned
            if not started and "--remove-label" in argv and config.LABEL_AGENT in argv:
                started = True
                self.assertIsNone(tank.acquire_host_claim(7, stale, []))
                self.assertEqual(len(pending), 1)
            if "--add-label" in argv and "host:tank" in argv:
                pinned = True
                if not during_claim_read:
                    finish_cleanup()
            return result

        def read_claims(argv):
            if pinned and pending and argv[0] == "api" and "--method" not in argv:
                finish_cleanup()
            return read(argv)

        def edit(argv, *args, **kwargs):
            return after_command(argv, run(argv, *args, **kwargs))

        def transport(argv, **kwargs):
            if argv[:2] == ["gh", "api"] and any("/comments" in arg for arg in argv):
                if pinned and pending:
                    finish_cleanup()
                pages = [[{**row, "user": {"login": "alice"}} for row in self.github.comments]]
                return subprocess.CompletedProcess(argv, 0, json.dumps(pages), "")
            return after_command(argv, self.transport(argv, **kwargs))

        with mock.patch.object(tank.HostClaim, "release", defer_release), \
                mock.patch.object(tank, "gh_json", side_effect=read_claims), \
                mock.patch.object(tank, "run", side_effect=edit), \
                mock.patch.object(decisions, "_run", side_effect=transport):
            if named_action:
                self.assertEqual(self.apply_mcp(preview)["status"], "uncertain")
            else:
                with self.assertRaisesRegex(ValueError, "pin"):
                    tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                                 "--add-label", config.LABEL_AGENT, host="tank")
        self.assertTrue(cleaned)
        self.assertNotIn({"name": config.LABEL_AGENT}, self.issue["labels"])
        events = lifecycle.read_events(self.cfg.factory / "events.jsonl")
        events += lifecycle.read_events(tank.EVENTS)
        self.assertFalse(any(row.get("event") == "requeue-host-pinned" for row in events))
        self.dispatcher("ultron" if during_claim_read else "thor").process_ticket(
            copy.deepcopy(self.issue), 1, False,
        )
        self.assertEqual(self.launched, [])

    def test_dispatcher_completed_loser_cleanup_blocks_unpinned_publication(self):
        for during_read in (False, True):
            with self.subTest(during_claim_read=during_read):
                self.assert_completed_loser_cleanup_blocks_publication(False, during_read)

    def test_mcp_completed_loser_cleanup_blocks_unpinned_publication(self):
        for during_read in (False, True):
            with self.subTest(during_claim_read=during_read):
                self.assert_completed_loser_cleanup_blocks_publication(True, during_read)

    def test_failed_final_admission_read_preserves_concurrent_explicit_pin(self):
        tank = self.tank
        read = tank.gh_json
        posted = False

        def interleave(argv):
            nonlocal posted
            if "--method" in argv and argv[argv.index("--method") + 1] == "POST":
                tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                             "--add-label", config.LABEL_AGENT, host="tank")
                posted = True
            elif posted and argv[:2] == ["issue", "view"]:
                raise subprocess.CalledProcessError(1, argv, stderr="admission read failed")
            return read(argv)

        with mock.patch.object(tank, "gh_json", side_effect=interleave), \
                self.assertRaises(subprocess.CalledProcessError):
            tank.acquire_host_claim(7, copy.deepcopy(self.issue), [])
        self.assertEqual({row["name"] for row in self.issue["labels"]},
                         {config.LABEL_AGENT, "host:tank"})
        self.assertEqual(self.github.comments, [])

    def assert_post_pin_label_read_failure_nonready(self, named_action):
        tank = self.tank
        read, run = tank.gh_json, tank.run
        self.issue["labels"] = [{"name": config.LABEL_HUMAN}, {"name": config.LABEL_AGENT}]
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}) if named_action else None
        pinned = False

        def edit(argv, *args, **kwargs):
            nonlocal pinned
            result = run(argv, *args, **kwargs)
            if "--add-label" in argv and "host:tank" in argv:
                pinned = True
            return result

        def failed_read(argv):
            if pinned and argv[:2] == ["issue", "view"]:
                raise subprocess.CalledProcessError(1, argv)
            return read(argv)

        def transport(argv, **kwargs):
            nonlocal pinned
            if pinned and argv[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(argv, 1, "", "label read failed")
            result = self.transport(argv, **kwargs)
            if "--add-label" in argv and "host:tank" in argv:
                pinned = True
            return result

        with mock.patch.object(tank, "run", side_effect=edit), \
                mock.patch.object(tank, "gh_json", side_effect=failed_read), \
                mock.patch.object(decisions, "_run", side_effect=transport):
            if named_action:
                self.assertEqual(self.apply_mcp(preview)["status"], "uncertain")
            else:
                with self.assertRaises(subprocess.CalledProcessError):
                    tank.unclaim(7, "--remove-label", config.LABEL_HUMAN,
                                 "--add-label", config.LABEL_AGENT, host="tank")
        self.assertTrue(pinned)
        self.assertEqual(self.issue["labels"], [{"name": "host:tank"}])

    def test_post_pin_label_read_failure_keeps_both_requeue_paths_nonready(self):
        for named_action in (False, True):
            with self.subTest(named_action=named_action):
                self.assert_post_pin_label_read_failure_nonready(named_action)

del ActionHarness, ClaimHarness
