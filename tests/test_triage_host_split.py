"""Two-host intake and single-writer lessons regressions (#987)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, learn, manage
from tests import test_learn


class TriageHostSplitTest(unittest.TestCase):
    def test_other_host_runs_review_and_viability(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = config.Config(Path(directory), "acme/widgets", manager=["true"],
                                host_name="ultron", triage_host="tank")
            with (
                mock.patch.object(dispatch, "cfg", cfg, create=True),
                mock.patch.object(dispatch, "REPO", cfg.repo, create=True),
                mock.patch.object(dispatch, "gh_json", return_value=[]) as github,
                mock.patch.object(dispatch, "log") as log,
                mock.patch.object(manage, "viability_pass") as viability,
                mock.patch.object(manage, "frontier_pass"),
                mock.patch.object(manage, "escalation_pass"),
                mock.patch.object(manage.handoff, "handoff_pass"),
            ):
                dispatch.review_intake_pass(False)
                manage.manage_pass(False)
            github.assert_called_once()
            viability.assert_called_once_with(False)
            log.assert_not_called()


class LessonsWriterTest(unittest.TestCase):
    BRANCH = test_learn.PromoteRegressionTest.BRANCH
    HEAD = test_learn.PromoteRegressionTest.HEAD
    setUp = test_learn.PromoteRegressionTest.setUp
    journal = test_learn.PromoteRegressionTest.journal
    review = test_learn.PromoteRegressionTest.review
    gate = test_learn.PromoteRegressionTest.gate
    rows = test_learn.PromoteRegressionTest.rows

    def test_foreign_or_unnamed_host_cannot_promote_even_with_review_and_claim(self) -> None:
        self.cfg.triage_host = "tank"
        self.journal(self.review(), self.gate(), {
            "event": "claimed", "ticket": 42, "host": "ultron",
            "at": "2000-01-01T00:00:00Z",
        })
        for host in ("ultron", None):
            with self.subTest(host=host), mock.patch.object(learn, "refresh") as refresh:
                self.cfg.host_name = host
                self.compare["behind_by"] = 3
                learn.promote_pass([self.pr])
                learn.promote(self.cfg, self.pr, [self.review(), self.gate()], False)
                refresh.assert_not_called()
        self.run.assert_not_called()
        self.gh.assert_not_called()
        self.assertEqual(self.rows("merged"), [])

    def test_only_writer_refreshes_a_behind_pr(self) -> None:
        self.cfg.triage_host = "tank"
        self.journal(self.review(), self.gate())
        self.compare["behind_by"] = 3
        with mock.patch.object(learn, "refresh") as refresh:
            for host in ("ultron", "tank"):
                self.cfg.host_name = host
                learn.promote_pass([self.pr])
            refresh.assert_called_once_with(self.cfg, 42, self.BRANCH, self.HEAD)
        self.run.assert_not_called()

    def test_only_writer_merges_with_exact_head(self) -> None:
        self.cfg.triage_host = "tank"
        self.journal(self.review(), self.gate())
        for host in ("ultron", "tank"):
            self.cfg.host_name = host
            learn.promote_pass([self.pr])
        merges = [call.args[0] for call in self.run.call_args_list
                  if call.args[0][:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merges, [["gh", "pr", "merge", "42", "--repo", "acme/widgets",
                                   "--squash", "--match-head-commit", self.HEAD]])
        self.assertEqual(len(self.rows("merged")), 1)

    def test_foreign_writer_skips_learning_and_direct_refresh(self) -> None:
        self.cfg.triage_host = "tank"
        for host in ("ultron", None):
            self.cfg.host_name = host
            with (
                mock.patch.object(learn.score, "run") as score,
                mock.patch.object(learn, "auto_learn") as auto,
                mock.patch.object(learn, "evidence") as evidence,
            ):
                learn.learn_pass()
                learn.run(self.cfg)
                learn.decide_promotions(self.cfg)
                learn.refresh(self.cfg, 42, self.BRANCH, self.HEAD)
            score.assert_not_called()
            auto.assert_not_called()
            evidence.assert_not_called()
        self.run.assert_not_called()
        self.gh.assert_not_called()
