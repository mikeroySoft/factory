"""External review errors retry within budget; valid output survives a CLI error exit."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import dispatch, lifecycle
from factory.config import Config

APPROVE_OUTPUT = '```json\n{"verdict":"APPROVE","findings":[]}\n```\nVERDICT: APPROVE'
REVISE_OUTPUT = (
    '```json\n{"verdict":"REVISE","findings":[{"severity":"important",'
    '"pass":"bug","path":"src/a.py","line":1,"summary":"Reject invalid input."}]}'
    '\n```\nVERDICT: REVISE'
)


class ReviewRetryEnumsTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.cfg = Config(
            root=Path(temporary.name), repo="acme/widgets", review_rounds=1,
            reviewer=["reviewer", "{prompt}"],
        )
        self.cfg.factory.mkdir()
        self.events = self.cfg.factory / "events.jsonl"
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=self.cfg.root, REPO=self.cfg.repo,
            FACTORY=self.cfg.factory, LOGS=self.cfg.factory / "logs", EVENTS=self.events,
        ))
        self.enterContext(mock.patch.object(dispatch, "log"))
        self.enterContext(mock.patch.object(dispatch, "_review_policy", return_value=(None, 5)))
        self.pr = {
            "number": 17, "state": "OPEN", "isDraft": False,
            "isCrossRepository": False, "headRefName": "contributor/fix",
            "headRefOid": "unchanged-head", "baseRefOid": "base",
            "labels": [{"name": "needs-review"}], "reviewRequests": [],
        }
        self.enterContext(mock.patch.object(dispatch, "gh_json", return_value=[self.pr]))
        self.run = self.enterContext(mock.patch.object(dispatch, "run", side_effect=self._run))
        self.reviewer = self.enterContext(mock.patch.object(dispatch, "_run_reviewer"))

    def _run(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        if command[:4] == ["gh", "api", "--method", "POST"]:
            self.assertTrue(command[4].endswith("/reviews"))
            output = "{}"
        elif command[:2] == ["gh", "api"] and "/compare/" in command[2]:
            output = "diff --git a/src/a.py b/src/a.py\n"
        elif command[:3] == ["gh", "pr", "checks"]:
            output = '[{"name":"test","bucket":"pending","link":""}]'
        elif command[:3] == ["gh", "pr", "view"]:
            output = json.dumps({"headRefOid": self.pr["headRefOid"]})
        elif command[:3] == ["gh", "issue", "create"]:
            output = "https://github.com/acme/widgets/issues/99\n"
        else:
            self.fail(f"Unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")

    def rows(self, event: str) -> list[dict]:
        return [row for row in lifecycle.read_events(self.events) if row.get("event") == event]

    def commands(self, prefix: list[str]) -> list[list[str]]:
        return [call.args[0] for call in self.run.call_args_list
                if call.args[0][:len(prefix)] == prefix]

    def test_unchanged_head_error_retries_then_publishes_approval(self) -> None:
        self.reviewer.side_effect = [
            subprocess.CompletedProcess(["reviewer"], 1, "Reviewer unavailable", ""),
            subprocess.CompletedProcess(["reviewer"], 0, APPROVE_OUTPUT, ""),
        ]

        dispatch.review_intake_pass(False)
        self.assertEqual([row["verdict"] for row in self.rows("review-result")], ["ERROR"])
        self.assertEqual(self.commands(["gh", "api", "--method", "POST"]), [])

        # The initial admission and its ERROR are one attempt, not two.
        dispatch.review_intake_pass(False)
        dispatch.review_intake_pass(False)

        self.assertEqual(self.reviewer.call_count, 2)
        results = self.rows("review-result")
        self.assertEqual([row["verdict"] for row in results], ["ERROR", "APPROVE"])
        self.assertEqual([row["head"] for row in results], ["unchanged-head"] * 2)
        [publication] = self.commands(["gh", "api", "--method", "POST"])
        self.assertIn("event=APPROVE", publication)
        self.assertIn("commit_id=unchanged-head", publication)
        self.assertEqual(self.rows("review-readiness")[-1]["state"], "ci_pending")
        self.assertEqual(self.commands(["gh", "issue", "create"]), [])
        self.assertEqual(self.rows("escalate"), [])

    def test_repeated_errors_on_one_head_exhaust_budget_and_escalate_once(self) -> None:
        self.cfg.review_rounds = 2
        self.reviewer.return_value = subprocess.CompletedProcess(
            ["reviewer"], 0, "No validated review was produced", "",
        )

        for attempt in range(self.cfg.review_rounds + 1):
            dispatch.review_intake_pass(False)
            self.assertEqual(self.reviewer.call_count, attempt + 1)
            self.assertEqual(self.commands(["gh", "issue", "create"]), [])

        before = self.events.read_text()
        dispatch.review_intake_pass(True)
        self.assertEqual(self.events.read_text(), before)
        self.assertEqual(self.commands(["gh", "issue", "create"]), [])
        dispatch.review_intake_pass(False)
        dispatch.review_intake_pass(False)

        self.assertEqual(self.reviewer.call_count, 3)
        self.assertEqual([row["verdict"] for row in self.rows("review-result")], ["ERROR"] * 3)
        self.assertEqual(self.commands(["gh", "api", "--method", "POST"]), [])
        [issue] = self.commands(["gh", "issue", "create"])
        self.assertIn("ready-for-human", issue)
        [escalation] = self.rows("escalate")
        self.assertEqual((escalation["pr"], escalation["ticket"]), (17, 99))
        self.assertEqual(escalation["code"], "review_intake")
        evidence = Path(escalation["packet"]).read_text()
        self.assertIn("unchanged-head", evidence)
        self.assertIn("No validated review was produced", evidence)
        self.assertIn("https://github.com/acme/widgets/pull/17", evidence)

    def test_validated_verdict_is_published_despite_nonzero_reviewer_exit(self) -> None:
        for output, expected in ((APPROVE_OUTPUT, "APPROVE"), (REVISE_OUTPUT, "REQUEST_CHANGES")):
            for returncode in (1, 137):
                with self.subTest(verdict=expected, returncode=returncode):
                    self.reviewer.return_value = subprocess.CompletedProcess(
                        ["reviewer"], returncode, output, "CLI failed after emitting its review",
                    )
                    self.run.reset_mock()

                    dispatch.review_external_pr(17, "base", "unchanged-head")

                    [publication] = self.commands(["gh", "api", "--method", "POST"])
                    self.assertIn(f"event={expected}", publication)
                    self.assertIn("commit_id=unchanged-head", publication)
                    result = self.rows("review-result")[-1]
                    self.assertEqual(result["verdict"], expected)
                    self.assertEqual(result["head"], "unchanged-head")
                    exits = [row for row in self.rows("lifecycle") if row.get("kind") == "exit"]
                    self.assertEqual(exits[-1]["outcome"],
                                     "approved" if expected == "APPROVE" else "product_feedback")


    def test_run_reviewer_accepts_validated_verdict_despite_nonzero_exit(self) -> None:
        def git_result(command: list[str], **kwargs) -> subprocess.CompletedProcess:
            if command[:2] == ["git", "rev-parse"]:
                output = "unchanged-head\n"
            elif command[:2] == ["git", "diff"]:
                output = (
                    "diff --git a/src/a.py b/src/a.py\n"
                    "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+new\n"
                )
            else:
                self.fail(f"Unexpected command: {command}")
            return subprocess.CompletedProcess(command, 0, output, "")
        nit_output = "```json\n" + json.dumps({
            "verdict": "APPROVE",
            "findings": [
                {"severity": "nit", "pass": "bug", "path": "src/a.py", "line": 1,
                 "summary": f"Optional improvement {index}"}
                for index in range(8)
            ],
        }) + "\n```\nVERDICT: APPROVE"

        with mock.patch.object(dispatch, "run", side_effect=git_result):
            for output, expected in (
                (APPROVE_OUTPUT, "APPROVE"), (REVISE_OUTPUT, "REVISE"), (nit_output, "APPROVE"),
            ):
                for returncode in (1, 137):
                    with self.subTest(verdict=expected, returncode=returncode):
                        self.reviewer.reset_mock()
                        self.reviewer.return_value = subprocess.CompletedProcess(
                            ["reviewer"], returncode, output, "CLI failed after emitting its review",
                        )

                        result = dispatch.run_reviewer(
                            self.cfg.root, "Review this change.", "unchanged-head",
                        )

                        self.assertTrue(result["accepted"])
                        self.assertEqual(result["verdict"], expected)
                        self.assertEqual(result["returncode"], returncode)
                        self.assertIsNone(result["rejection_reason"])
                        self.assertEqual(self.reviewer.call_count, 1)
                        self.assertNotIn("CLI failed", result["findings"])
                        if output == nit_output:
                            self.assertIn("3 additional nit findings omitted", result["findings"])
                            self.assertIn("Optional improvement 4", result["findings"])
                            self.assertNotIn("Optional improvement 5", result["findings"])


if __name__ == "__main__":
    unittest.main()
