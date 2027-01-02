"""#1153: pass listings are metadata-only; selected work retains its body."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, handoff, learn, lifecycle, manage, stats, triage, watch


class LightweightListsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(root, "acme/widgets", manager=["manager-stub"], signoff=False)
        self.cfg.factory.mkdir()
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=root, REPO=self.cfg.repo,
            FACTORY=self.cfg.factory, EVENTS=self.cfg.factory / "events.jsonl",
            LOGS=self.cfg.factory / "logs", UPSTREAM=None,
        ))
        self.enterContext(patch.multiple(stats, create=True, cfg=self.cfg))

    def assert_metadata_list(self, args):
        self.assertIn(args[:2], (["issue", "list"], ["pr", "list"]))
        fields = set(args[args.index("--json") + 1].split(","))
        self.assertFalse(fields & {"body", "comments"}, args)

    def test_pass_list_calls_never_request_body_or_comments(self):
        calls = []

        def listing(args, **kwargs):
            self.assert_metadata_list(args)
            calls.append(args)
            return []

        with patch.object(dispatch, "gh_json", side_effect=listing), \
                patch.object(learn, "promote_pass"), \
                patch.object(learn, "finished_since_learn", return_value=learn.AUTO_EVERY), \
                patch.object(stats, "gh", side_effect=lambda *args: listing(list(args))), \
                patch.object(stats, "audit_by_ticket", return_value={}), \
                patch.object(triage, "gh", side_effect=lambda *args, **kw: json.dumps(listing(list(args)))):
            stages = [
                (dispatch.frontier, 1),
                (dispatch.open_sync_issue, 1),
                (lambda: dispatch.review_intake_pass(True), 1),
                (lambda: dispatch.merge_pass_locked(True), 1),
                (lambda: manage.manage_pass(True), 5),
                (lambda: handoff.handoff_pass(True), 1),
                (lambda: learn.auto_learn(self.cfg, True), 1),
                (stats.collect_rows, 3),
                (stats.escapes, 1),
                (triage.list_needs_triage, 1),
                (lambda: watch.open_filings(self.cfg.repo), 1),
            ]
            for stage, expected_lists in stages:
                calls.clear()
                stage()
                self.assertEqual(len(calls), expected_lists, stage)

    def test_terminal_handoff_probes_missing_pr_with_metadata_only(self):
        from factory import plan

        dispatch.record("escalate", ticket=3, round=1, packet="missing.md", reason="gate_failed")
        dispatch.record("handoff-pr-missing", ticket=3, request="3/1")
        lists, views, routes = [], [], []
        route = {"status": "unassigned", "owner": None, "candidates": []}

        def route_ticket(reader, number, reason, paths):
            routes.append((number, reason, paths))
            reader.result["route"] = route

        for present in (False, True):
            with self.subTest(present=present):
                lists.clear()
                views.clear()
                routes.clear()

                def github(args, present=present):
                    if args[1] == "list":
                        self.assert_metadata_list(args)
                        lists.append(args)
                        if args[0] == "issue":
                            return [{"number": 3}]
                        return [{"number": 80}] if present else []
                    self.assertEqual(args[:3], ["pr", "view", "agent/3"])
                    views.append(args)
                    return {"url": "https://github.com/acme/widgets/pull/80", "files": [{"path": "app.py"}]}

                with patch.object(dispatch, "gh_json", side_effect=github), \
                        patch.object(dispatch, "initiative_kind", return_value=False), \
                        patch.object(plan.Reader, "route", route_ticket), \
                        patch.object(dispatch, "run") as run:
                    handoff.handoff_pass(True)
                self.assertEqual([args[:2] for args in lists], [["issue", "list"], ["pr", "list"]])
                self.assertEqual(lists[1][lists[1].index("--head") + 1], "agent/3")
                self.assertEqual(len(views), int(present))
                self.assertEqual(routes, [(3, "implementation", ["app.py"] if present else [])])
                run.assert_not_called()

    def test_expired_claim_pr_probe_is_metadata_only(self):
        claim = {"host": "tank"}
        issue = {"labels": [], "assignees": []}

        def github(args):
            self.assert_metadata_list(args)
            return [{"number": 80}]

        with patch.object(self.cfg, "host_name", "tank"), \
                patch.object(dispatch, "live_host_claims", return_value=[]), \
                patch.object(dispatch, "elected_host_claim", return_value=claim), \
                patch.object(dispatch, "host_claim_login", return_value="bot"), \
                patch.object(dispatch, "interrupted_host_claim", return_value=None), \
                patch.object(dispatch, "gh_json", side_effect=github) as reads:
            self.assertEqual(dispatch.host_claim_hold(3, issue, [claim]), "open PR")
        reads.assert_called_once()
        args = reads.call_args.args[0]
        self.assertEqual(args[:2], ["pr", "list"])
        self.assertEqual(args[args.index("--head") + 1], "agent/3")

    def test_interrupted_admission_pr_probe_is_metadata_only(self):
        claim = {"host": "tank", "nonce": "interrupted"}
        issue = {"number": 3, "title": "bug", "state": "OPEN", "assignees": [],
                 "labels": [{"name": config.LABEL_AGENT}], "body": ""}
        lists = []

        def github(args):
            if args[:2] == ["issue", "view"]:
                return issue
            self.assert_metadata_list(args)
            lists.append(args)
            return [{"number": 80}]

        with patch.object(self.cfg, "host_name", "tank"), \
                patch.object(dispatch.runner, "preflight", return_value=None), \
                patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "host_claim_state", return_value=([claim], "")), \
                patch.object(dispatch, "release_stale_claims", return_value=issue), \
                patch.object(dispatch, "interrupted_host_claim", return_value=claim), \
                patch.object(dispatch, "host_claims", return_value=[claim]), \
                patch.object(dispatch, "host_claim_hold", return_value=None), \
                patch.object(dispatch, "escalate") as escalate, \
                patch.object(dispatch, "run") as run:
            dispatch.process_ticket(issue, 1, False)
        self.assertEqual(len(lists), 1)
        self.assertEqual(lists[0][:2], ["pr", "list"])
        self.assertEqual(lists[0][lists[0].index("--head") + 1], "agent/3")
        escalate.assert_called_once()
        self.assertIn("expired", escalate.call_args.args[1])
        run.assert_not_called()

    def test_escape_attribution_conditional_pr_list_is_metadata_only(self):
        lists = []

        def github(*args):
            if args[1] == "list":
                self.assert_metadata_list(list(args))
                lists.append(args[:2])
                return [{"number": 3, "title": "bug", "closedAt": ""}] if args[0] == "issue" else []
            self.assertEqual(args, ("api", "repos/acme/widgets/issues/3"))
            return {"body": "Regressed-by: #1"}

        with patch.object(stats, "REPOSITORY", self.cfg.repo), \
                patch.object(stats, "gh", side_effect=github), \
                patch.object(stats, "agent_commits", return_value=[]):
            rows = stats.escapes()
        self.assertEqual(lists, [("issue", "list"), ("pr", "list")])
        self.assertEqual(rows[0]["candidates"][0]["ticket"], 1)

    def test_existing_pr_publication_probe_is_metadata_only(self):
        def github(args):
            self.assert_metadata_list(args)
            return [{"number": 80, "baseRefName": "other"}]

        def run(args, **kwargs):
            self.assertEqual(args[:2], ["git", "fetch"] if args[1] == "fetch" else ["git", "rev-list"])
            return subprocess.CompletedProcess(args, 0, "1", "")

        with patch.object(dispatch, "run", side_effect=run), \
                patch.object(dispatch, "gh_json", side_effect=github) as reads:
            self.assertFalse(dispatch.push_and_pr(self.cfg.root, "agent/3", "title", "body"))
        reads.assert_called_once()
        args = reads.call_args.args[0]
        self.assertEqual(args[args.index("--head") + 1], "agent/3")

    def test_merge_rechecks_live_head_labels_and_checks_instead_of_list_metadata(self):
        head = "a" * 40
        listed = {
            "number": 80, "headRefName": "agent/3", "headRefOid": head,
            "baseRefName": "main", "state": "OPEN", "isDraft": False,
            "labels": [{"name": "factory-approved"}], "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"state": "SUCCESS"}],
        }
        for drift in ("head", "labels", "checks"):
            with self.subTest(drift=drift):
                fresh = {**listed, "headRefOid": "b" * 40} if drift == "head" else {**listed, "labels": []}
                calls = []

                def github(args, calls=calls, fresh=fresh):
                    calls.append(args)
                    if args[:2] == ["pr", "list"]:
                        return [listed]
                    if args[:2] == ["issue", "view"]:
                        return {"labels": []}
                    self.assertEqual(args[:3], ["pr", "view", "80"])
                    return fresh

                with patch.object(dispatch, "gh_json", side_effect=github), \
                        patch.object(learn, "promote_pass"), \
                        patch.object(dispatch, "pr_checks", return_value=[
                            {"name": "live CI", "bucket": "fail" if drift == "checks" else "pass"},
                        ]) as checks, \
                        patch.object(dispatch, "escalate"), \
                        patch.object(dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                    dispatch.merge_pass_locked(False)
                checks.assert_called_once_with(80, head)
                if drift != "checks":
                    self.assertTrue(any(args[:3] == ["pr", "view", "80"] for args in calls))
                self.assertFalse(any(call.args[0][:3] == ["gh", "pr", "merge"] for call in run.call_args_list))

    def test_frontier_reads_bodies_only_for_schedulable_candidates(self):
        self.enterContext(patch.object(dispatch, "_open_ticket_prs", return_value=[]))
        rows = [
            {"number": 1, "title": "initiative", "labels": [{"name": "initiative"}], "assignees": []},
            {"number": 2, "title": "assigned", "labels": [], "assignees": [{"login": "alice"}]},
            {"number": 3, "title": "candidate", "labels": [], "assignees": []},
        ]
        reads = []

        def github(args):
            if args[:2] == ["issue", "list"]:
                fields = args[args.index("--json") + 1].split(",")
                return [{k: v for k, v in row.items() if k in fields} for row in rows]
            self.assertEqual(args[:3], ["issue", "view", "3"])
            reads.append(3)
            return {"body": "Blocked by: #99"}

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "open_blockers", return_value=[99]) as blockers:
            result = dispatch.frontier()
        self.assertEqual(reads, [3])
        blockers.assert_called_once_with(3, "Blocked by: #99")
        self.assertEqual([row["held"] for row in result], ["initiative record", "assigned", "blocked by #99"])

    def test_frontier_body_read_preserves_pinned_priority_order(self):
        self.enterContext(patch.object(dispatch, "_open_ticket_prs", return_value=[]))
        from factory import schedule
        from tests.test_schedule import REPO, ticket

        candidates = [ticket(1, "2025-01-01", body="unbound"), ticket(3, "2026-01-01")]

        def github(args):
            if args[:2] == ["issue", "list"]:
                fields = args[args.index("--json") + 1].split(",")
                return [{k: v for k, v in row.items() if k in fields} for row in candidates]
            return {"body": next(row["body"] for row in candidates if row["number"] == int(args[2]))}

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "open_blockers", return_value=[]):
            rows = dispatch.frontier()
        decided = schedule.plan(rows, 1, repo=REPO, streak=0, experiments=0)
        self.assertEqual([row["number"] for row in decided["selected"]], [3])

    def test_escalation_fetches_body_only_after_selecting_actionable_round(self):
        packet = self.cfg.factory / "packet.md"
        packet.write_text("gate evidence")
        dispatch.record("escalate", ticket=3, round=1, packet=str(packet), reason="gate_failed")
        rows = [{"number": n, "title": f"ticket {n}", "labels": []} for n in (1, 3)]
        reads, prompts = [], []

        def github(args):
            if args[:2] == ["issue", "list"]:
                return rows
            self.assertEqual(args[:3], ["issue", "view", "3"])
            reads.append(3)
            return {"body": "selected ticket acceptance criteria"}

        def run(cmd, **kwargs):
            if cmd[0] == "manager-stub":
                prompts.append((self.cfg.factory / "manager-prompt-3.md").read_text())
                return subprocess.CompletedProcess(cmd, 0, "DECISION: HUMAN\nNeeds owner", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "initiative_kind", return_value=False), \
                patch.object(manage, "human_activity", return_value=False), \
                patch.object(manage, "apply"), \
                patch.object(manage, "record_manager_decision"), \
                patch.object(dispatch, "run", side_effect=run):
            manage.escalation_pass()
        self.assertEqual(reads, [3])
        self.assertEqual(len(prompts), 1)
        self.assertIn("selected ticket acceptance criteria", prompts[0])

    def test_dispatch_lists_issues_once_across_real_stages(self):
        rows = [
            {"number": 1, "title": "assigned", "labels": [{"name": config.LABEL_AGENT}],
             "assignees": [{"login": "alice"}], "createdAt": "2026-01-01", "updatedAt": "v1"},
            {"number": 2, "title": "human", "labels": [{"name": config.LABEL_HUMAN}],
             "assignees": [], "createdAt": "2026-01-02", "updatedAt": "v1"},
            {"number": 3, "title": "ready", "labels": [{"name": config.LABEL_AGENT}],
             "assignees": [], "createdAt": "2026-01-03", "updatedAt": "v1"},
        ]
        calls, selected = [], []

        def github(args, **kwargs):
            calls.append(args)
            if args[:2] in (["issue", "list"], ["pr", "list"]):
                if args[0] == "pr":
                    return []
                label = args[args.index("--label") + 1] if "--label" in args else None
                fields = args[args.index("--json") + 1].split(",")
                return [{k: v for k, v in row.items() if k in fields} for row in rows
                        if label is None or label in {item["name"] for item in row["labels"]}]
            if args[args.index("--json") + 1] == "assignees":
                row = next(row for row in rows if row["number"] == int(args[2]))
                return {"assignees": row["assignees"]}
            self.assertEqual(args[:3], ["issue", "view", "3"])
            return {"body": "unbound", "updatedAt": "v1"}

        with patch.object(config, "load", return_value=self.cfg), \
                patch.object(config, "engine_commit", return_value=None), \
                patch.object(config, "engine_target", return_value=None), \
                patch.object(dispatch, "github_preflight", return_value=None), \
                patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "fairness_session", return_value={}), \
                patch.object(dispatch, "open_blockers", return_value=[]), \
                patch.object(dispatch, "process_ticket", side_effect=lambda issue, *args: selected.append(issue["number"])), \
                patch.object(learn, "promote_pass"), \
                patch.object(learn, "finished_since_learn", return_value=learn.AUTO_EVERY), \
                patch.object(learn, "decide_promotions"):
            self.assertEqual(dispatch.main(["--dry-run"]), 0)
        for args in calls:
            if args[:2] in (["issue", "list"], ["pr", "list"]):
                self.assert_metadata_list(args)
        self.assertEqual(selected, [3])
        self.assertEqual(sum(args[:2] == ["issue", "list"] for args in calls), 1)

    def test_discovery_keeps_oldest_ticket_beyond_one_thousand(self):
        rows = [{"number": n, "title": str(n), "labels": [{"name": config.LABEL_HUMAN}],
                 "assignees": []} for n in range(1002, 0, -1)]
        calls = []

        def github(args):
            self.assert_metadata_list(args)
            calls.append(args)
            return rows[:int(args[args.index("--limit") + 1])]

        with patch.object(dispatch, "gh_json", side_effect=github), dispatch.issue_list_session():
            first = dispatch.list_issues(config.LABEL_HUMAN, "number,title,labels")
            first[0]["held"] = "local annotation"
            second = dispatch.list_issues(config.LABEL_HUMAN, "number,title,labels")
        self.assertEqual(len(calls), 1)
        self.assertEqual(second[-1]["number"], 1)
        self.assertNotIn("held", second[0])
        with patch.object(dispatch, "gh_json", return_value=rows[:2]), \
                patch.object(dispatch.sys, "maxsize", 2), dispatch.issue_list_session(), \
                self.assertRaisesRegex(RuntimeError, "saturat"):
            dispatch.list_issues(config.LABEL_HUMAN, "number")

    def test_refill_revalidates_body_revision_without_relisting(self):
        revision, body = "v1", "Blocked by: #99"
        lists, body_reads = [], []

        def github(args):
            if args[:2] == ["issue", "list"]:
                lists.append(args)
                return [{"number": 3, "title": "ready", "labels": [{"name": config.LABEL_AGENT}],
                         "assignees": [], "createdAt": "2026-01-01", "updatedAt": revision}]
            fields = args[args.index("--json") + 1].split(",")
            if "body" in fields:
                body_reads.append(body)
            return {key: value for key, value in {"body": body, "updatedAt": revision}.items() if key in fields}

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "open_blockers", side_effect=lambda n, text: [99] if text else []), \
                dispatch.issue_list_session():
            self.assertEqual(dispatch.frontier()[0]["held"], "blocked by #99")
            self.assertEqual(dispatch.frontier()[0]["held"], "blocked by #99")
            revision, body = "v2", ""
            self.assertNotIn("held", dispatch.frontier()[0])
            revision, body = "v3", "Blocked by: #99"
            self.assertEqual(dispatch.frontier()[0]["held"], "blocked by #99")
        self.assertEqual(len(lists), 1)
        self.assertEqual(body_reads, ["Blocked by: #99", "", "Blocked by: #99"])

    def test_discovery_body_cache_preserves_priority_and_expires_with_pass(self):
        self.enterContext(patch.object(dispatch, "_open_ticket_prs", return_value=[]))
        from factory import schedule
        from tests.test_schedule import REPO, ticket

        candidates = [ticket(1, "2025-01-01", body="unbound"), ticket(3, "2026-01-01")]
        for row in candidates:
            row["labels"].append({"name": config.LABEL_AGENT})
        body_reads = []

        def github(args):
            if args[:2] == ["issue", "list"]:
                fields = args[args.index("--json") + 1].split(",")
                return [{k: v for k, v in row.items() if k in fields} for row in candidates]
            row = next(row for row in candidates if row["number"] == int(args[2]))
            fields = args[args.index("--json") + 1].split(",")
            if "body" in fields:
                body_reads.append(row["number"])
            return {k: v for k, v in {**row, "updatedAt": "v1"}.items() if k in fields}

        expected = schedule.plan(candidates, 1, repo=REPO, streak=0, experiments=0)
        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "open_blockers", return_value=[]):
            for _ in range(2):
                with dispatch.issue_list_session():
                    for _ in range(2):
                        actual = schedule.plan(dispatch.frontier(), 1, repo=REPO, streak=0, experiments=0)
                        self.assertEqual(actual["explained"], expected["explained"])
        self.assertEqual(body_reads, [1, 3, 1, 3])

    def test_stats_reuses_open_discovery_and_still_reads_selected_details(self):
        rows = [
            {"number": n, "title": str(n), "labels": [{"name": label}], "assignees": []}
            for n, label in ((2, config.LABEL_HUMAN), (3, config.LABEL_AGENT))
        ]
        reads = []

        def gh(*args):
            reads.append(args)
            if args[:2] == ("pr", "list"):
                return []
            if args[:2] == ("issue", "view"):
                n = int(args[2])
                return {"number": n, "title": str(n), "state": "OPEN", "comments": [],
                        "createdAt": "2026-01-01T00:00:00Z", "closedAt": None}
            self.assertEqual(args[0], "api")
            return []

        with patch.object(dispatch, "gh_json", return_value=rows) as listing, \
                patch.object(stats, "REPOSITORY", self.cfg.repo), \
                patch.object(stats, "gh", side_effect=gh), \
                patch.object(stats, "audit_by_ticket", return_value={}), \
                patch.object(stats, "dispatcher_login", return_value=""), \
                dispatch.issue_list_session():
            dispatch.list_issues(config.LABEL_AGENT, "number")
            result = stats.collect_rows()
        self.assertEqual([(row["ticket"], row["state"]) for row in result], [(2, "escalated"), (3, "queued")])
        listing.assert_called_once()
        self.assertEqual({int(args[2]) for args in reads if args[:2] == ("issue", "view")}, {2, 3})
        self.assertFalse(any(args[:2] == ("issue", "list") for args in reads))

    def test_shared_discovery_does_not_cache_live_merge_state(self):
        with dispatch.issue_list_session():
            self.test_merge_rechecks_live_head_labels_and_checks_instead_of_list_metadata()

    def test_sync_created_after_discovery_is_available_without_relisting(self):
        row = {"number": 7, "title": "upstream sync: 1 commit(s)", "labels": [{"name": config.LABEL_AGENT}],
               "assignees": [], "createdAt": "2026-01-01"}
        calls = []

        def github(args):
            calls.append(args)
            if args[:2] == ["issue", "list"]:
                return []
            self.assertEqual(args[:3], ["issue", "view", "7"])
            self.assertNotIn("body", args[args.index("--json") + 1].split(","))
            return row

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "UPSTREAM_REPO", "acme/upstream", create=True), \
                patch.object(dispatch, "run", return_value=subprocess.CompletedProcess(
                    [], 0, "https://github.com/acme/widgets/issues/7\n", "",
                )), dispatch.issue_list_session():
            self.assertEqual(dispatch.list_issues(config.LABEL_AGENT, "number"), [])
            self.assertEqual(dispatch.sync_issue("a" * 40, "1", "staged", "gate passed"), 7)
            dispatch._discover_sync_issue(7)
            self.assertEqual(dispatch.list_issues(config.LABEL_AGENT, "number"), [{"number": 7}])
            self.assertEqual(dispatch.open_sync_issue(), 7)
        self.assertEqual(sum(args[:2] == ["issue", "list"] for args in calls), 1)

    def test_sync_metadata_failure_preserves_staged_branch_and_upstream_enforcement(self):
        from tests.test_factory import build_fork, git

        (self.cfg.root / "fork").mkdir()
        root, origin, upstream = build_fork(self.cfg.root / "fork")
        (upstream / "new.txt").write_text("upstream change\n")
        git(upstream, "add", "new.txt")
        git(upstream, "commit", "-qm", "upstream change")
        tip = git(upstream, "rev-parse", "HEAD")
        main = git(origin, "rev-parse", "main")
        cfg = config.Config(root, "acme/widgets", upstream="upstream", signoff=False)
        calls = []
        real_run = dispatch.run

        def run(cmd, **kwargs):
            if cmd[:3] == ["gh", "issue", "create"]:
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/acme/widgets/issues/42/\n", "")
            return real_run(cmd, **kwargs)

        def github(args):
            if args[:2] == ["issue", "list"]:
                return []
            self.assertEqual(args[:3], ["issue", "view", "42"])
            raise subprocess.CalledProcessError(1, ["gh", *args], stderr="rate limit exceeded")

        with patch.dict(dispatch.__dict__), \
                patch.object(config, "remote_slug", return_value="acme/upstream"):
            dispatch.configure(cfg)
            with patch.object(dispatch, "run", side_effect=run), \
                    patch.object(dispatch, "gh_json", side_effect=github), \
                    patch.object(dispatch, "run_gate", return_value=(True, "upstream gate passed")), \
                    dispatch.issue_list_session(), self.assertRaises(subprocess.CalledProcessError):
                dispatch.sync_pass(False)
            wt = cfg.factory / "wt-42"
            self.assertTrue(wt.is_dir(), "discovery failure must not discard the sync candidate")
            self.assertEqual(git(wt, "branch", "--show-current"), "agent/42")
            head = git(wt, "rev-parse", "HEAD")
            sync = dispatch.sync_event(42)
            self.assertEqual(sync["upstream"], tip)
            self.assertEqual(dispatch.gate_flags(sync, set())["upstream"], [tip, head])
            self.assertEqual(dispatch.sync_staged(42, wt), ("upstream gate passed", head))
            self.assertEqual(git(origin, "rev-parse", "main"), main)
            self.assertFalse((cfg.factory / "wt-upstream").exists())
            with patch.object(dispatch, "run", side_effect=run), \
                    patch.object(dispatch, "gh_json", return_value=[{
                        "number": 42, "title": f"{dispatch.SYNC_TITLE}1 commit(s)",
                    }]), patch.object(dispatch, "run_gate") as gate, dispatch.issue_list_session():
                dispatch.sync_pass(False)
            gate.assert_not_called()
            self.assertEqual(len(calls), 1, "a durable sync ticket must not be staged twice")

    def test_standalone_discovery_covers_unlabelled_pages_and_rejects_search_saturation(self):
        rows = [{"number": n} for n in range(1002)]

        def github(args):
            return rows[:int(args[args.index("--limit") + 1])]

        with patch.object(dispatch, "gh_json", side_effect=github):
            self.assertEqual(dispatch.list_issues(label=None, fields="number"), rows)
            with self.assertRaisesRegex(RuntimeError, "saturat"):
                dispatch.list_issues(config.LABEL_HUMAN, "number")
        with patch.object(dispatch, "gh_json", return_value=rows[:1000]), \
                self.assertRaisesRegex(RuntimeError, "saturat"):
            dispatch.list_issues(config.LABEL_HUMAN, "number")
        for count in (1000, 1001):
            with self.subTest(count=count), \
                    patch.object(dispatch.sys, "maxsize", int("1000")), \
                    patch.object(dispatch, "gh_json", return_value=rows[:count]), \
                    dispatch.issue_list_session(), self.assertRaisesRegex(RuntimeError, "saturat"):
                dispatch.list_issues(config.LABEL_HUMAN, "number")

    def test_body_cache_compares_revision_values_and_invalidates_older_revisions(self):
        revision, body = "2026-12-09T03:00:00Z", "Blocked by: #99"
        body_reads = []

        def github(args):
            fields = args[args.index("--json") + 1].split(",")
            if "body" in fields:
                body_reads.append(body)
            # Separate JSON responses hold equal strings, not shared Python objects.
            return json.loads(json.dumps({key: value for key, value in
                                         {"body": body, "updatedAt": revision}.items() if key in fields}))

        with patch.object(dispatch, "gh_json", side_effect=github), dispatch.issue_list_session():
            self.assertEqual(dispatch.selection_body({"number": 3}), body)
            self.assertEqual(dispatch.selection_body({"number": 3}), body)
            self.assertEqual(body_reads, ["Blocked by: #99"])
            revision, body = "2026-12-09T01:00:00Z", ""
            self.assertEqual(dispatch.selection_body({"number": 3}), "")
        self.assertEqual(body_reads, ["Blocked by: #99", ""])
