"""Reviewer failures are mechanism errors, not product change requests."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle
from factory.domain import ReviewVerdict


class ReviewerEnumsTest(unittest.TestCase):
    def test_reviewer_crash_produces_error_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch.configure(config.Config(root=root, repo="acme/widgets", reviewer=["reviewer"]))
            failed = subprocess.CompletedProcess(["reviewer"], 1, "", "provider crashed")
            def git_result(command, **kwargs):
                return subprocess.CompletedProcess(command, 0, "head\n" if command[1] == "rev-parse" else "", "")
            with patch.object(dispatch, "run", side_effect=git_result), \
                    patch.object(dispatch, "_review_policy", return_value=(None, 5)), \
                    patch.object(dispatch, "_run_reviewer", return_value=failed), \
                    patch.object(dispatch.time, "sleep"), \
                    patch.object(dispatch, "gh_json", return_value={"title": "Fix defect", "body": ""}), \
                    patch("factory.binding.accepted", return_value=None):
                verdict, findings = dispatch.review(root, 7, "PASS", "head")
            self.assertIs(verdict, ReviewVerdict.ERROR)
            self.assertIn("provider crashed", findings)
            rows = lifecycle.read_events(dispatch.EVENTS)
            review = next(row for row in rows if row["event"] == "review")
            self.assertIs(review["verdict"], ReviewVerdict.ERROR)
            self.assertFalse(review["accepted"])
            dispatch._record_review_decision(7, verdict, findings, "head", False, False, None, 0)
            result = lifecycle.read_events(dispatch.EVENTS)[-1]
            self.assertEqual(result["event"], "review-result")
            self.assertIs(result["verdict"], ReviewVerdict.ERROR)

    def test_unparseable_review_is_error_not_revise(self):
        _, verdict, parsed, _, reason = dispatch._parse_review_output("provider unavailable", 5)
        self.assertIs(verdict, ReviewVerdict.ERROR)
        self.assertFalse(parsed)
        self.assertEqual(reason, "unparsed_verdict")

    def test_inconsistent_review_is_error_not_revise(self):
        text = '```json\n{"verdict":"REVISE","findings":[]}\n```\nVERDICT: REVISE'
        _, verdict, _, counts, reason = dispatch._parse_review_output(text, 5)
        self.assertIs(verdict, ReviewVerdict.ERROR)
        self.assertEqual(counts["important"], 0)
        self.assertEqual(reason, "verdict_counts_mismatch")

    def test_valid_product_feedback_remains_revise(self):
        text = ('```json\n{"verdict":"REVISE","findings":[{"severity":"important",'
                '"pass":"bug","path":"factory/dispatch.py","line":1,"summary":"Defect"}]}\n```\n'
                'VERDICT: REVISE')
        _, verdict, parsed, counts, reason = dispatch._parse_review_output(text, 5)
        self.assertIs(verdict, ReviewVerdict.REVISE)
        self.assertTrue(parsed)
        self.assertEqual(counts["important"], 1)
        self.assertIsNone(reason)

    def test_external_error_retries_same_head_then_recovers_or_escalates(self):
        for failure in ("exit", "malformed", "launch"):
            for recover in (True, False):
                with self.subTest(failure=failure, recover=recover), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    failed_command = {
                        "exit": [sys.executable, "-c", "raise SystemExit(1)"],
                        "malformed": [sys.executable, "-c", "print('provider unavailable')"],
                        "launch": [str(root / "missing-reviewer")],
                    }[failure]
                    cfg = config.Config(root=root, repo="acme/widgets",
                                        reviewer=failed_command, review_rounds=1)
                    dispatch.configure(cfg)
                    pr = {
                        "number": 17, "state": "OPEN", "isDraft": False,
                        "headRefOid": "same-head", "baseRefOid": "base",
                        "headRefName": "agent/lessons-2026-11-12" if recover else "contributor/fix",
                        "labels": [] if recover else [{"name": config.LABEL_REVIEW}],
                        "reviewRequests": [],
                    }
                    publications, escalations = [], []
                    real_run = dispatch.run

                    def run(command, **kwargs):
                        if command[0] != "gh":
                            return real_run(command, **kwargs)
                        if "--method" in command:
                            publications.append(command)
                        if command[:3] == ["gh", "issue", "create"]:
                            escalations.append(command)
                            return subprocess.CompletedProcess(
                                command, 0, "https://github.com/acme/widgets/issues/99\n", "")
                        if command[1:3] == ["pr", "checks"]:
                            output = json.dumps([{"name": "test", "bucket": "pass", "link": ""}])
                        elif command[1:3] == ["pr", "view"]:
                            output = json.dumps({"headRefOid": "same-head"})
                        else:
                            output = "diff"
                        return subprocess.CompletedProcess(command, 0, output, "")

                    with patch.object(dispatch, "gh_json", return_value=[pr]), \
                            patch.object(dispatch, "_review_policy", return_value=(None, 5)), \
                            patch.object(dispatch, "_required_ci", return_value=[]), \
                            patch.object(dispatch, "run", side_effect=run):
                        dispatch.review_intake_pass(False)
                        rows = lifecycle.read_events(dispatch.EVENTS)
                        result = next(row for row in rows if row["event"] == "review-result")
                        self.assertIs(result["verdict"], ReviewVerdict.ERROR)
                        self.assertTrue(result["reason"])
                        self.assertEqual(publications, [])
                        self.assertEqual(rows[-1]["state"], "review_pending")
                        before = dispatch.EVENTS.read_bytes()
                        dispatch.review_intake_pass(True)
                        self.assertEqual(dispatch.EVENTS.read_bytes(), before)
                        if recover:
                            output = '```json\n{"verdict":"APPROVE","findings":[]}\n```\nVERDICT: APPROVE'
                            cfg.reviewer = [sys.executable, "-c", f"print({output!r})"]
                        # A fresh pass must recover from the durable ERROR, not an in-memory cache.
                        dispatch.configure(cfg)
                        dispatch.review_intake_pass(False)
                        dispatch.review_intake_pass(False)
                        dispatch.review_intake_pass(False)
                    rows = lifecycle.read_events(dispatch.EVENTS)
                    results = [row for row in rows if row["event"] == "review-result"]
                    self.assertEqual([row["head"] for row in results], ["same-head", "same-head"])
                    self.assertEqual([row["verdict"] for row in results], [
                        ReviewVerdict.ERROR, ReviewVerdict.APPROVE if recover else ReviewVerdict.ERROR,
                    ])
                    self.assertEqual(len(publications), int(recover))
                    self.assertEqual(len(escalations), int(not recover))
                    if recover:
                        self.assertIn("commit_id=same-head", publications[0])
                        self.assertIn("event=COMMENT", publications[0])
                        self.assertEqual(rows[-1]["state"], "ready")
                    else:
                        escalation = next(row for row in rows if row["event"] == "escalate")
                        self.assertEqual(escalation["code"], "review_intake")
                        self.assertIn("2 automated review attempt(s)", escalation["reason"])
                        self.assertIn("same-head", Path(escalation["packet"]).read_text())
