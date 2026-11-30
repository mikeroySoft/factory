"""Refresh deferrals retain ownership and permit later landing candidates."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch


class RefreshRetryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        dispatch.configure(config.Config(root=Path(temp.name), repo="acme/widgets"))

    def test_refresh_mutation_deferral_preserves_host(self):
        with mock.patch.object(dispatch, "unclaim") as unclaim, \
                mock.patch.object(dispatch, "record"), mock.patch.object(dispatch, "log"):
            dispatch.defer_mutation_proof(9, "head", "refresh")
        self.assertTrue(unclaim.call_args.kwargs.get("preserve_host", False))

    def test_deferred_review_rework_preserves_host(self):
        with mock.patch.object(dispatch, "unclaim") as unclaim, \
                mock.patch.object(dispatch, "record"), \
                mock.patch.object(dispatch, "_review_rounds_used", return_value=0):
            dispatch._record_rework(9, "head", "fix required", deferred=True, source="refresh")
        self.assertTrue(unclaim.call_args.kwargs.get("preserve_host", False))

    def test_stopped_refresh_allows_later_candidate_to_refresh(self):
        for late in (False, True):
            with self.subTest(late=late):
                prs = [
                    {"number": n + 100, "headRefName": f"agent/{n}", "headRefOid": f"head{n}",
                     "baseRefName": "main", "isDraft": False, "state": "OPEN",
                     "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "APPROVED"}
                    for n in (9, 10)
                ]
                comparisons = iter([0, 1, 1] if late else [1, 1])

                def github(cmd, prs=prs, comparisons=comparisons):
                    if cmd[:2] == ["pr", "list"]:
                        return prs
                    if cmd[:2] == ["pr", "view"]:
                        return next(pr for pr in prs if pr["number"] == int(cmd[2]))
                    if cmd[0] == "api":
                        return {"behind_by": next(comparisons)}
                    self.fail(str(cmd))

                events = [{"event": "approved", "ticket": n, "pr": n + 100, "head": f"head{n}",
                           "gate_head": f"head{n}", "review_head": f"head{n}"} for n in (9, 10)]
                with mock.patch.multiple(
                    dispatch, gh_json=github, run=mock.Mock(), UPSTREAM=None,
                    initiative_kind=mock.Mock(return_value=None),
                    pr_checks=mock.Mock(return_value=[{"name": "gate", "bucket": "pass"}]),
                    triage_cancelled=mock.Mock(side_effect=lambda pr, checks, *args: checks),
                    _head_evidence_matches=mock.Mock(return_value=True),
                    record_merge_decision=mock.Mock(),
                ), mock.patch.object(dispatch.lifecycle, "read_events", return_value=events), \
                        mock.patch("factory.learn.promote_pass"), \
                        mock.patch.object(dispatch, "refresh_pr_branch",
                                          side_effect=[None, True]) as refresh:
                    dispatch.merge_pass_locked(False)
                self.assertEqual(refresh.call_args_list, [
                    mock.call(9, 109, False), mock.call(10, 110, False),
                ])

    def test_withdrawal_restores_evidence_without_second_label_removal(self):
        from tests.test_refresh_failure import RefreshFailureTest

        fixture = RefreshFailureTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.commit("shared.txt", "agent\n")
        fixture.commit("later.txt", "main moved\n")
        real = fixture.github.run
        removals = []

        def run(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "pr", "edit"] and "--remove-label" in cmd:
                removals.append(cmd)
                self.assertEqual(len(removals), 1)
            return real(cmd, *args, **kwargs)

        with mock.patch.object(dispatch, "gh_json", side_effect=fixture.github.gh_json), \
                mock.patch.object(dispatch, "run", side_effect=run), \
                mock.patch.object(dispatch, "ensure_worktree", return_value=fixture.wt), \
                mock.patch.object(dispatch, "run_gate", return_value=(False, "failed")), \
                mock.patch.object(dispatch, "_refresh_failure_scope", return_value=([], False)), \
                mock.patch.object(dispatch, "_generation_rows", return_value=[
                    {"event": "gate-requeue"} for _ in range(dispatch.cfg.review_rounds)
                ]), mock.patch.object(dispatch, "pr_comment"), \
                mock.patch.object(dispatch, "escalate") as escalate:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, True))
        self.assertEqual(len(removals), 1)
        self.assertEqual(dispatch.run(["git", "rev-parse", "HEAD"], cwd=fixture.wt).stdout.strip(),
                         fixture.github.head())
        self.assertTrue(escalate.call_args.kwargs["evidence_ref"].startswith("refs/factory-evidence/"))
