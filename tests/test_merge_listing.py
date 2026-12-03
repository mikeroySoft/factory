"""#836: older approved PRs must not disappear behind gh's default list limit."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import dispatch, lifecycle
from factory.config import Config


class MergeListingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.events = Path(temp.name) / ".factory" / "events.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(mock.patch.multiple(
            dispatch, create=True,
            cfg=Config(root=Path(temp.name), repo="acme/widgets"),
            REPO="acme/widgets", FACTORY=self.events.parent, EVENTS=self.events,
        ))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=None))
        self.log = self.enterContext(mock.patch.object(dispatch, "log"))
        self.checks = self.enterContext(mock.patch.object(
            dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pending"}],
        ))
        self.prs = []
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.gh_json))

    def gh_json(self, args):
        self.assertEqual(args[:2], ["pr", "list"])
        limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
        return self.prs[:limit]

    def open_prs(self, count):
        return [{"number": n, "headRefName": f"agent/{n}", "headRefOid": f"head-{n}",
                 "baseRefName": "main", "isDraft": False, "labels": [], "reviewDecision": ""}
                for n in range(count, 0, -1)]

    def test_considers_approved_pr_older_than_newest_thirty(self):
        self.prs = self.open_prs(64)
        self.prs[-1]["labels"] = [{"name": dispatch.FACTORY_APPROVED}]

        dispatch.merge_pass_locked(False)

        self.checks.assert_called_once_with(1, "head-1")
        self.assertFalse(any(row.get("event") == "merge-list-limit"
                             for row in lifecycle.read_events(self.events)))

    def test_listing_at_limit_journals_and_logs_warning(self):
        self.prs = self.open_prs(1001)

        dispatch.merge_pass_locked(False)

        warnings = [row for row in lifecycle.read_events(self.events)
                    if row.get("event") == "merge-list-limit"]
        self.assertEqual([(row["limit"], row["count"]) for row in warnings], [(1000, 1001)])
        self.assertTrue(any("warning" in call.args[0].lower()
                            and "1000" in call.args[0]
                            and "truncat" in call.args[0].lower()
                            for call in self.log.call_args_list))

    def test_exactly_list_limit_does_not_warn(self):
        self.prs = self.open_prs(1000)

        dispatch.merge_pass_locked(False)

        self.assertFalse(any(row.get("event") == "merge-list-limit"
                             for row in lifecycle.read_events(self.events)))
        self.assertFalse(any("warning" in call.args[0].lower()
                             for call in self.log.call_args_list))

    def test_listing_above_limit_dry_run_warns_without_journaling(self):
        self.prs = self.open_prs(1001)
        self.prs[-1]["labels"] = [{"name": dispatch.FACTORY_APPROVED}]

        dispatch.merge_pass_locked(True)

        self.checks.assert_called_once_with(1, "head-1")
        self.assertFalse(self.events.exists())
        self.assertTrue(any("warning" in call.args[0].lower()
                            and "1000" in call.args[0]
                            and "truncat" in call.args[0].lower()
                            for call in self.log.call_args_list))

    def test_approved_precheck_skips_have_eligibility_reasons(self):
        cases = [
            ({"isDraft": True}, None, "draft"),
            ({"baseRefName": "release"}, None, "wrong_base"),
            ({"reviewDecision": "CHANGES_REQUESTED"}, None, "changes_requested"),
            ({}, {"host": "other"}, "foreign_host"),
        ]
        for fields, claim, reason in cases:
            with self.subTest(reason=reason):
                self.prs = self.open_prs(64)
                self.prs[-1].update(fields, labels=[{"name": dispatch.FACTORY_APPROVED}])
                with mock.patch.object(dispatch.cfg, "host_name", "local"), \
                        mock.patch.object(dispatch, "host_claims", return_value=[]), \
                        mock.patch.object(dispatch, "elected_host_claim", return_value=claim):
                    dispatch.merge_pass_locked(False)
                exits = [row for row in lifecycle.read_events(self.events)
                         if row.get("stage") == "merge-eligibility"
                         and row.get("kind") == "exit" and row.get("ticket") == 1]
                self.assertEqual(exits[-1]["outcome"], "not_eligible")
                self.assertEqual(exits[-1]["reason"], reason)
                self.checks.assert_not_called()

    def test_approved_precheck_skips_dry_run_do_not_journal(self):
        for fields in ({"isDraft": True}, {"baseRefName": "release"},
                       {"reviewDecision": "CHANGES_REQUESTED"}, {}):
            with self.subTest(fields=fields):
                self.prs = self.open_prs(64)
                self.prs[-1].update(fields, labels=[{"name": dispatch.FACTORY_APPROVED}])
                with mock.patch.object(dispatch.cfg, "host_name", "local"), \
                        mock.patch.object(dispatch, "host_claims", return_value=[]), \
                        mock.patch.object(dispatch, "elected_host_claim",
                                          return_value={"host": "other"}):
                    dispatch.merge_pass_locked(True)
                self.assertFalse(self.events.exists())
                self.checks.assert_not_called()

    def test_approved_later_skips_have_eligibility_reasons(self):
        cases = [
            ("ci_failed", "initial", [{"name": "ci", "bucket": "fail"}], {}),
            ("ci_infra", "initial", [{"name": "ci", "bucket": "infra"}], {}),
            ("state_changed", "fresh", None, {"isDraft": True}),
            ("head_changed", "fresh", None, {"headRefOid": "moved"}),
            ("refresh_failed", "behind", None, {}),
            ("ci_failed", "latest", [{"name": "ci", "bucket": "fail"}], {}),
            ("ci_infra", "latest", [{"name": "ci", "bucket": "infra"}], {}),
            ("state_changed", "final", None, {"reviewDecision": "CHANGES_REQUESTED"}),
            ("refresh_failed", "latest_behind", None, {}),
        ]
        for reason, phase, checks, fields in cases:
            with self.subTest(reason=reason, phase=phase):
                self.events.unlink(missing_ok=True)
                self.prs = self.open_prs(1)
                self.prs[0]["labels"] = [{"name": dispatch.FACTORY_APPROVED}]
                fresh = dict(self.prs[0], state="OPEN", files=[])
                final = dict(fresh)
                if phase == "fresh":
                    fresh.update(fields)
                if phase == "final":
                    final.update(fields)
                passed = [{"name": "ci", "bucket": "pass"}]
                views = iter([fresh, final])
                comparisons = iter([int(phase == "behind"), int(phase == "latest_behind")])

                def gh(args, views=views, comparisons=comparisons):
                    if args[:2] == ["pr", "list"]:
                        return self.gh_json(args)
                    if args[:2] == ["pr", "view"]:
                        return next(views)
                    return {"behind_by": next(comparisons)}

                with mock.patch.object(dispatch, "gh_json", side_effect=gh), \
                        mock.patch.object(dispatch, "pr_checks",
                                          side_effect=[checks if phase == "initial" else passed,
                                                       checks if phase == "latest" else passed]), \
                        mock.patch.object(dispatch, "triage_cancelled",
                                          side_effect=lambda pr, rows, *args: rows), \
                        mock.patch.object(dispatch, "runner_unavailable", return_value=True), \
                        mock.patch.object(dispatch, "latest_head_review_verdict", return_value=None), \
                        mock.patch.object(dispatch, "_head_evidence_matches", return_value=True), \
                        mock.patch.object(dispatch, "record_merge_decision"), \
                        mock.patch.object(dispatch, "escalate"), \
                        mock.patch.object(dispatch, "run"), \
                        mock.patch.object(dispatch, "refresh_pr_branch", return_value=False), \
                        mock.patch.object(dispatch, "ROOT", self.events.parent.parent, create=True), \
                        mock.patch.object(dispatch, "UPSTREAM", None, create=True):
                    dispatch.record("approved", ticket=1, pr=1, head="head-1",
                                    gate_head="head-1", review_head="head-1")
                    dispatch.merge_pass_locked(False)
                exits = [row for row in lifecycle.read_events(self.events)
                         if row.get("stage") == "merge-eligibility" and row.get("kind") == "exit"]
                self.assertEqual(exits[-1]["reason"], reason)
                self.assertEqual(exits[-1]["outcome"],
                                 "project_escalation" if reason == "ci_failed" else "not_eligible")

    def test_remaining_approved_candidates_are_deferred(self):
        for phase in ("behind", "latest_behind", "merge", "dry_run"):
            with self.subTest(phase=phase):
                self.events.unlink(missing_ok=True)
                self.prs = self.open_prs(3)
                for pr in self.prs:
                    pr["labels"] = [{"name": dispatch.FACTORY_APPROVED}]
                fresh = dict(self.prs[-1], state="OPEN", files=[], title="First PR")
                comparisons = iter([int(phase == "behind"), int(phase == "latest_behind")])

                def gh(args, comparisons=comparisons, fresh=fresh):
                    if args[:2] == ["pr", "list"]:
                        return self.gh_json(args)
                    if args[:2] == ["pr", "view"]:
                        return fresh
                    return {"behind_by": next(comparisons)}

                with mock.patch.object(dispatch, "gh_json", side_effect=gh), \
                        mock.patch.object(dispatch, "pr_checks", return_value=[
                            {"name": "ci", "bucket": "pass"},
                        ]) as checks, \
                        mock.patch.object(dispatch, "triage_cancelled",
                                          side_effect=lambda pr, rows, *args: rows), \
                        mock.patch.object(dispatch, "latest_head_review_verdict", return_value=None), \
                        mock.patch.object(dispatch, "_head_evidence_matches", return_value=True), \
                        mock.patch.object(dispatch, "record_merge_decision"), \
                        mock.patch.object(dispatch, "run"), \
                        mock.patch.object(dispatch, "refresh_pr_branch", return_value=True) as refresh, \
                        mock.patch.object(dispatch, "cleanup_after_merge"), \
                        mock.patch.object(dispatch, "ROOT", self.events.parent.parent, create=True), \
                        mock.patch.object(dispatch, "UPSTREAM", None, create=True):
                    if phase != "dry_run":
                        dispatch.record("approved", ticket=1, pr=1, head="head-1",
                                        gate_head="head-1", review_head="head-1")
                    dispatch.merge_pass_locked(phase == "dry_run")
                self.assertTrue(all(call.args[0] == 1 for call in checks.call_args_list))
                if phase == "dry_run":
                    self.assertFalse(self.events.exists())
                    refresh.assert_not_called()
                    continue
                exits = [row for row in lifecycle.read_events(self.events)
                         if row.get("stage") == "merge-eligibility" and row.get("kind") == "exit"]
                deferred = [row for row in exits if row["ticket"] != 1]
                self.assertEqual(
                    [(row["ticket"], row["outcome"], row["reason"]) for row in deferred],
                    [(2, "not_eligible", "deferred"), (3, "not_eligible", "deferred")],
                )
                first = next(row for row in exits if row["ticket"] == 1)
                self.assertEqual(first["outcome"], "merged" if phase == "merge" else "refreshed")
