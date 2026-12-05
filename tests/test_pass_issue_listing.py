"""Issue discovery must not download ticket bodies for the entire queue."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, handoff, manage
from tests.test_schedule import BOUND, ticket


class PassIssueListingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dispatch.configure(config.Config(Path(tmp.name), "example/project", manager=["manager"]))

    def test_pass_lists_without_bodies(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[1:3] in (["issue", "list"], ["pr", "list"]):
                self.assertNotIn("body", argv[argv.index("--json") + 1].split(","))
            return subprocess.CompletedProcess(argv, 0, json.dumps([]), "")

        with patch.object(dispatch, "run", side_effect=run):
            dispatch.frontier()
            manage.viability_pass(True)
            manage.escalation_pass(True)
            handoff.handoff_pass(True)
        self.assertTrue(calls)

    def test_discovery_is_shared_and_expires_after_pass(self):
        human = {"number": 1, "title": "human", "labels": [{"name": "ready-for-human"}]}
        ready = {"number": 2, "title": "ready", "labels": [{"name": "ready-for-agent"}],
                 "assignees": [{"login": "owner"}], "createdAt": "2026-01-01T00:00:00Z"}
        lists = []

        def run(argv, **kwargs):
            if argv[1:3] == ["issue", "list"]:
                lists.append(argv)
                result = [human, ready]
            elif argv[1:3] == ["pr", "list"]:
                result = []
            else:
                raise AssertionError(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

        with patch.object(dispatch, "run", side_effect=run), patch.object(dispatch, "lock_held", return_value=True):
            with dispatch.issue_discovery_pass():
                manage.viability_pass(True)
                manage.escalation_pass(True)
                handoff.handoff_pass(True)
                self.assertEqual([row["number"] for row in dispatch.frontier()], [2])
            self.assertEqual(len(lists), 1)
            with dispatch.issue_discovery_pass():
                dispatch.frontier()
            self.assertEqual(len(lists), 2)

    def test_discovery_covers_more_than_one_thousand_issues(self):
        rows = [{"number": n, "labels": [{"name": "unrelated"}]} for n in range(1201, 0, -1)]
        rows[-1]["labels"] = [{"name": "ready-for-agent"}]
        calls = []

        def run(argv, **kwargs):
            self.assertEqual(argv[1:3], ["issue", "list"])
            self.assertNotIn("--label", argv)  # label/search connections are capped at 1,000
            self.assertNotIn("body", argv[argv.index("--json") + 1].split(","))
            calls.append(argv)
            limit = int(argv[argv.index("--limit") + 1])
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows[:limit]), "")

        with patch.object(dispatch, "run", side_effect=run), dispatch.issue_discovery_pass():
            self.assertEqual([row["number"] for row in dispatch.listed_issues("ready-for-agent")], [1])
            self.assertEqual(len(dispatch.listed_issues("unrelated")), 1200)
        self.assertEqual(len(calls), 1)

    def test_saturated_discovery_fails_instead_of_scheduling_partial_queue(self):
        rows = [{"number": n, "labels": []} for n in range(3)]
        with patch.object(dispatch, "_ISSUE_LIST_LIMIT", 3), \
                patch.object(dispatch, "gh_json", return_value=rows), dispatch.issue_discovery_pass():
            with self.assertRaisesRegex(RuntimeError, "saturated.*refusing incomplete selection"):
                dispatch.listed_issues("ready-for-agent")
            self.assertNotIn("issues", dispatch._ISSUE_DISCOVERY.get())

    def test_selection_cache_preserves_priority_blockers_and_skips_unneeded_bodies(self):
        from factory import schedule

        ready = [ticket(1, "2026-01-01", body="unbound"),
                 ticket(3, "2026-01-03", body=BOUND),
                 ticket(5, "2026-01-02", body=BOUND + "\nBlocked by: #99"),
                 ticket(6, "2026-01-01", body="assigned"),
                 ticket(7, "2026-01-01", body="initiative", labels=("ready-for-agent", "initiative")),
                 ticket(8, "2026-01-01", body="unrelated", labels=("unrelated",))]
        ready[3]["assignees"] = [{"login": "owner"}]
        listed = [{k: v for k, v in row.items() if k != "body"} | {"updatedAt": "revision-1"}
                  for row in ready]
        bodies = {row["number"]: row["body"] for row in ready}
        reads = []

        def github(args):
            if args[:2] == ["issue", "list"]:
                return listed
            self.assertEqual(args[:2], ["issue", "view"])
            n = int(args[2])
            reads.append(n)
            return {"body": bodies[n], "updatedAt": next(
                row["updatedAt"] for row in listed if row["number"] == n)}

        def blockers(n, body):
            return [99] if "Blocked by: #99" in body else []

        expected = [dict(row) for row in ready if row["number"] != 8]
        expected[2]["held"] = "blocked by #99"
        expected[3]["held"] = "assigned"
        expected[4]["held"] = "initiative record"
        reference = schedule.plan(expected, 1, repo=dispatch.REPO, streak=0, experiments=0)
        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "open_blockers", side_effect=blockers):
            for _ in range(2):
                with dispatch.issue_discovery_pass():
                    result = schedule.plan(dispatch.frontier(), 1, repo=dispatch.REPO, streak=0, experiments=0)
                self.assertEqual(result["explained"], reference["explained"])
                self.assertEqual([row["number"] for row in result["selected"]], [3])
            self.assertEqual(reads, [1, 3, 5])
            # Editing the previously deferred ticket changes ranking on the next pass.
            listed[2]["updatedAt"] = "revision-2"
            bodies[5] = BOUND
            with dispatch.issue_discovery_pass():
                result = schedule.plan(dispatch.frontier(), 1, repo=dispatch.REPO, streak=0, experiments=0)
            self.assertEqual([row["number"] for row in result["selected"]], [5])
        self.assertEqual(reads, [1, 3, 5, 5])
        self.assertTrue(all("body" not in row for row in listed))

    def test_body_cache_uses_returned_revision_and_recovers_from_invalid_cache(self):
        issue = {"number": 7, "updatedAt": "old"}
        with patch.object(dispatch, "gh_json", return_value={"body": "new body", "updatedAt": "new"}) as read:
            self.assertEqual(dispatch._selection_body(issue), "new body")
            self.assertEqual(dispatch._selection_body(issue), "new body")
            self.assertEqual(read.call_count, 2)  # a racing view cannot poison the old revision
            issue["updatedAt"] = "new"
            self.assertEqual(dispatch._selection_body(issue), "new body")
            self.assertEqual(read.call_count, 2)
            path = dispatch.FACTORY / "issue-bodies" / "7.json"
            for invalid in ("{", "[]", '{"repo": "other/repo", "updatedAt": "new", "body": "wrong"}'):
                path.write_text(invalid)
                self.assertEqual(dispatch._selection_body(issue), "new body")
            self.assertEqual(read.call_count, 5)
            # Missing revision information must never hit a persistent entry.
            read.return_value = {"body": "unversioned"}
            self.assertEqual(dispatch._selection_body({"number": 7}), "unversioned")
            self.assertEqual(dispatch._selection_body({"number": 7}), "unversioned")
            self.assertEqual(read.call_count, 7)

    def test_actual_dispatch_pass_shares_discovery_and_never_lists_bodies(self):
        from factory import learn

        human = {"number": 1, "title": "human", "labels": [{"name": "ready-for-human"}],
                 "assignees": [], "createdAt": "2026-01-01", "updatedAt": "v1"}
        ready = {"number": 2, "title": "ready", "labels": [{"name": "ready-for-agent"}],
                 "assignees": [], "createdAt": "2026-01-02", "updatedAt": "v1"}
        assigned = {**ready, "number": 3, "assignees": [{"login": "owner"}]}
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[1:3] in (["issue", "list"], ["pr", "list"]):
                fields = argv[argv.index("--json") + 1].split(",")
                self.assertNotIn("body", fields)
                self.assertNotIn("comments", fields)
                result = [human, ready, assigned] if argv[1] == "issue" else []
            elif argv[1:3] == ["issue", "view"]:
                self.assertEqual(argv[3], "2")
                result = {"body": "unbound", "updatedAt": "v1"}
            elif argv[1:3] == ["api", f"repos/{dispatch.REPO}/issues/2/dependencies/blocked_by"]:
                result = []
            else:
                raise AssertionError(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

        cfg = dispatch.cfg
        with patch.object(config, "load", return_value=cfg), \
                patch.object(config, "engine_commit", return_value=None), \
                patch.object(config, "engine_target", return_value=None), \
                patch.object(dispatch, "github_preflight", return_value=None), \
                patch.object(dispatch, "run", side_effect=run), \
                patch.object(dispatch, "lock_held", side_effect=lambda path: path.name == "1.lock"), \
                patch.object(dispatch, "process_ticket") as process, \
                patch.object(learn, "finished_since_learn", return_value=learn.AUTO_EVERY):
            for _ in range(2):
                self.assertEqual(dispatch.main(["--dry-run"]), 0)
        self.assertEqual([call.args[0]["number"] for call in process.call_args_list], [2, 2])
        self.assertEqual(len([call for call in calls if call[1:3] == ["issue", "list"]]), 2)
        self.assertEqual(len([call for call in calls if call[1:3] == ["issue", "view"]]), 1)
        self.assertTrue(any(call[1:3] == ["pr", "list"] for call in calls))
        # Learn isolates exceptions, including assertions raised by the transport fake.
        # Inspect the recorded calls outside every stage's exception handler.
        for call in calls:
            if call[1:3] in (["issue", "list"], ["pr", "list"]):
                self.assertFalse({"body", "comments"} & set(call[call.index("--json") + 1].split(",")), call)

    def test_saturation_rejects_exact_and_overfull_noninterned_limits(self):
        for count in (257, 258):
            with (
                self.subTest(count=count),
                patch.object(dispatch, "_ISSUE_LIST_LIMIT", 257),
                patch.object(dispatch, "gh_json", return_value=[{"number": n, "labels": []}
                                                              for n in range(count)]),
                dispatch.issue_discovery_pass(),
                self.assertRaisesRegex(RuntimeError, "saturated"),
            ):
                dispatch.listed_issues("ready-for-agent")

    def test_cache_rejects_older_newer_foreign_and_nontext_entries(self):
        issue = {"number": 7, "updatedAt": "middle"}
        path = dispatch.FACTORY / "issue-bodies" / "7.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        matching = {"repo": dispatch.REPO, "updatedAt": "middle", "body": "cached"}
        invalid = [
            matching | {"repo": "aaa/project"},
            matching | {"repo": "zzz/project"},
            matching | {"updatedAt": "aaa"},
            matching | {"updatedAt": "zzz"},
            *(matching | {"body": body} for body in (None, 1, [], {})),
        ]
        with patch.object(dispatch, "gh_json", return_value={"body": "fresh", "updatedAt": "middle"}) as read:
            for count, entry in enumerate(invalid, 1):
                with self.subTest(entry=entry):
                    path.write_text(json.dumps(entry))
                    self.assertEqual(dispatch._selection_body(issue), "fresh")
                    self.assertEqual(read.call_count, count)

    def test_empty_body_is_versioned_and_reused(self):
        issue = {"number": 7, "updatedAt": "revision"}
        with patch.object(dispatch, "gh_json", return_value={"body": "", "updatedAt": "revision"}) as read:
            self.assertEqual(dispatch._selection_body(issue), "")
            self.assertEqual(dispatch._selection_body(issue), "")
        read.assert_called_once()

    def test_refill_observes_added_and_removed_body_blockers_without_relisting(self):
        import threading

        for added in (True, False):
            with self.subTest(added=added), tempfile.TemporaryDirectory() as directory:
                dispatch.configure(config.Config(Path(directory), "example/project", max_active=2))
                listed = [{k: v for k, v in ticket(n, f"2026-01-0{n}").items() if k != "body"}
                          | {"updatedAt": "v1"} for n in (1, 2, 3)]
                remote = {n: {"body": "unbound", "updatedAt": "v1"} for n in (1, 2, 3)}
                remote[3]["body"] += "" if added else "\nBlocked by: #99"
                sibling = threading.Event()
                refreshed = threading.Event()
                calls, picked = [], []

                def github(args, calls=calls, listed=listed, refreshed=refreshed, remote=remote):
                    calls.append(args)
                    if args[:2] == ["issue", "list"]:
                        return [dict(row) for row in listed]
                    self.assertEqual(args[:2], ["issue", "view"])
                    n = int(args[2])
                    if n == 3 and args[-1] == "updatedAt":
                        refreshed.set()
                    return dict(remote[n])

                def work(issue, budget_min, dry_run, picked=picked, sibling=sibling,
                         remote=remote, added=added, refreshed=refreshed):
                    n = issue["number"]
                    picked.append(n)
                    issue["_factory_admitted"].set()
                    if n == 1:
                        if not sibling.wait(2):
                            raise AssertionError("slow sibling did not start")
                        remote[3] = {"body": "unbound" + ("\nBlocked by: #99" if added else ""),
                                     "updatedAt": "v2"}
                    elif n == 2:
                        sibling.set()
                        if not refreshed.wait(2):
                            raise AssertionError("frontier did not refresh while sibling ran")

                with patch.object(dispatch, "gh_json", side_effect=github), \
                        patch.object(dispatch, "fairness_session", return_value={}), \
                        patch.object(dispatch, "process_ticket", side_effect=work), \
                        patch.object(dispatch, "open_blockers",
                                     side_effect=lambda n, body: [99] if "Blocked by:" in body else []), \
                        dispatch.issue_discovery_pass():
                    dispatch.ticket_pass(1, False)
                self.assertEqual(picked, [1, 2] if added else [1, 2, 3])
                self.assertEqual(sum(args[:2] == ["issue", "list"] for args in calls), 1)
                self.assertEqual(sum(args[:3] == ["issue", "view", "3"]
                                     and args[-1] == "body,updatedAt" for args in calls), 2)
                self.assertTrue(all("body" not in row for row in listed))

    def test_admission_refuses_a_body_blocker_added_after_ranking(self):
        ranked = ticket(7, "2026-01-01", body="unbound")
        fresh = {**ranked, "state": "OPEN", "comments": [], "body": "Blocked by: #99"}
        with patch.object(dispatch, "gh_json", return_value=fresh), \
                patch.object(dispatch.runner, "preflight", return_value=None), \
                patch.object(dispatch, "worker_missing", return_value=None), \
                patch.object(dispatch, "open_blockers", return_value=[99]) as blockers, \
                patch.object(dispatch, "run") as mutations:
            dispatch.process_ticket(ranked, 1, False)
        blockers.assert_called_once_with(7, "Blocked by: #99")
        mutations.assert_not_called()

    def test_standalone_discovery_refuses_saturation_too(self):
        with patch.object(dispatch, "_ISSUE_LIST_LIMIT", 3), \
                patch.object(dispatch, "gh_json", return_value=[{"number": n} for n in range(3)]), \
                self.assertRaisesRegex(RuntimeError, "saturated"):
            dispatch.listed_issues("ready-for-agent")

    def test_standalone_discovery_keeps_oldest_tickets_beyond_search_ceiling(self):
        for count in (1000, 1001, 1201):
            with self.subTest(count=count):
                rows = [{"number": n, "labels": [{"name": "ready-for-agent"}]}
                        for n in range(count, 0, -1)]

                def run(argv, rows=rows, **kwargs):
                    limit = int(argv[argv.index("--limit") + 1])
                    return subprocess.CompletedProcess(argv, 0, json.dumps(rows[:limit]), "")

                with patch.object(dispatch, "run", side_effect=run):
                    discovered = dispatch.listed_issues("ready-for-agent")
                self.assertEqual(discovered, rows)
                self.assertEqual(discovered[-1]["number"], 1)
