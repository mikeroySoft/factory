"""Candidate escaped defects: closed bugs blamed back to the agent ticket that introduced the lines (#194)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, learn, stats


class EscapesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        self.commit("agent/5: add f", f="a\nb\nc\nd\n")
        self.commit("tweak f", f="a\nb\nc\nD\n")  # hand commit: never a candidate
        self.fix9 = self.commit("agent/9: fix f", f="a\nB\nc\nDD\n")  # modifies agent/5's b and the hand D
        self.fix11 = self.commit("agent/11: add g", g="new\n")  # only adds lines
        self.fix14 = self.commit("Fix f again (#40)", f="a\nB\nC\nDD\n")  # PR-linked squash; agent/5's c
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        stats.configure(config.Config(self.root, "acme/widgets"))
        self.bugs = [self.bug(9), self.bug(11), self.bug(12), self.bug(14)]

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, subject: str, **files: str) -> str:
        for name, text in files.items():
            (self.root / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def bug(self, number: int, body: str = "") -> dict:
        return {"number": number, "title": f"bug {number}", "body": body,
                "closedAt": f"2026-10-{number:02d}T00:00:00Z"}

    def gh(self, *args: str):
        if args[:2] == ("issue", "list"):
            self.assertEqual(args[args.index("--label") + 1], "bug")
            self.assertEqual(args[args.index("--state") + 1], "closed")
            return self.bugs
        if args[:2] == ("pr", "list"):
            return [{"mergeCommit": {"oid": self.fix14}, "closingIssuesReferences": [{"number": 14}]},
                    {"mergeCommit": None, "closingIssuesReferences": [{"number": 12}]}]
        self.fail(f"unexpected gh call: {args}")

    def rows(self) -> dict[int, dict]:
        with mock.patch.object(stats, "gh", side_effect=self.gh):
            return {row["bug"]: row for row in stats.escapes()}

    def test_blame_names_the_introducing_agent_ticket_and_ignores_hand_commits(self) -> None:
        row = self.rows()[9]
        self.assertEqual((row["fixes"], row["source"], row["status"]), ([self.fix9], "blame", "candidates"))
        self.assertEqual(row["candidates"], [{"ticket": 5, "title": "add f", "lines": 1, "paths": ["f"]}])

    def test_fix_that_only_adds_lines_has_no_blamed_lines(self) -> None:
        row = self.rows()[11]
        self.assertEqual((row["fixes"], row["status"], row["candidates"]), ([self.fix11], "no_blamed_lines", []))

    def test_pr_closing_reference_links_a_fix_without_an_agent_subject(self) -> None:
        row = self.rows()[14]
        self.assertEqual((row["fixes"], row["source"]), ([self.fix14], "blame"))
        self.assertEqual([c["ticket"] for c in row["candidates"]], [5])

    def test_bug_without_a_fix_commit_is_unlinked(self) -> None:
        row = self.rows()[12]
        self.assertEqual((row["fixes"], row["status"], row["candidates"]), ([], "unlinked", []))

    def test_only_unprefixed_blame_is_no_candidates(self) -> None:
        self.commit("hand: reword", f="a\nB\nC\nD5\n")
        fix = self.commit("agent/21: fix D", f="a\nB\nC\nD6\n")  # D5 came from a hand commit
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.bugs = [self.bug(21)]
        row = self.rows()[21]
        self.assertEqual((row["fixes"], row["status"], row["candidates"]), ([fix], "no_candidates", []))

    def test_path_with_a_space_is_blamed(self) -> None:
        self.commit("agent/5: add spaced", **{"x y.txt": "a\nb\n"})
        fix = self.commit("agent/22: fix spaced", **{"x y.txt": "a\nB\n"})  # git ends `--- a/x y.txt` with a TAB
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.bugs = [self.bug(22)]
        row = self.rows()[22]
        self.assertEqual((row["fixes"], row["candidates"]),
                         ([fix], [{"ticket": 5, "title": "add spaced", "lines": 1, "paths": ["x y.txt"]}]))

    def test_regressed_by_overrides_blame(self) -> None:
        self.bugs = [self.bug(9, "Steps...\r\nRegressed-by: #3\nRegressed-by: #5\n")]
        row = self.rows()[9]
        self.assertEqual((row["source"], row["status"]), ("declared", "candidates"))
        self.assertEqual(row["candidates"], [{"ticket": 3, "title": "", "lines": None, "paths": []},
                                             {"ticket": 5, "title": "add f", "lines": None, "paths": []}])

    def test_cli_prints_rows_and_candidate_footer(self) -> None:
        with mock.patch.object(stats, "gh", side_effect=self.gh), \
             mock.patch.object(stats.config, "load", return_value=stats.cfg), \
             mock.patch("builtins.print") as printed:
            stats.main(["--escapes"])
            text = "\n".join(str(c.args[0]) for c in printed.call_args_list)
            printed.reset_mock()
            stats.main(["--escapes", "--json"])
            rows = json.loads(printed.call_args.args[0])
        self.assertIn(f"#9    {self.fix9[:7]}  blame    #5 (1 line)", text)
        self.assertIn("#11", text)
        self.assertIn("no_blamed_lines", text)
        self.assertIn("unlinked", text)
        self.assertNotIn("caused", text)
        # Merged agent tickets on main: 5, 9, 11; candidates among them: 5.
        self.assertIn("Candidate escapes: 1 of 3 merged agent tickets (33.3%)", text)
        self.assertEqual([row["bug"] for row in rows], [9, 11, 12, 14])

    def test_learn_evidence_carries_recent_candidates(self) -> None:
        events = self.root / "events.jsonl"
        events.write_text(json.dumps({"event": "escalate", "ticket": 2, "at": "2026-10-01T00:00:00Z"}) + "\n")
        with mock.patch.object(stats, "gh", side_effect=self.gh), \
             mock.patch.multiple(dispatch, FACTORY=self.root, EVENTS=events, create=True):
            _, text = learn.evidence(10)
        section = text[text.index("## Candidate escapes"):]
        self.assertIn("Bug #9: bug 9 <- candidate #5: add f (blame; f)", section)
        self.assertIn("Bug #14: bug 14 <- candidate #5", section)
        self.assertNotIn("#11", section)
        self.assertLessEqual(len(text), learn.MAX_EVIDENCE)


if __name__ == "__main__":
    unittest.main()


class EscapeBodyCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        stats.configure(config.Config(self.root, "acme/widgets"))
        self.bugs = [
            {"number": n, "title": f"bug {n}", "closedAt": "2026-10-01T00:00:00Z",
             "updatedAt": "2026-10-02T00:00:00Z"}
            for n in (9, 11, 12)
        ]
        self.bodies = {9: "Regressed-by: #5", 11: "", 12: "Regressed-by: #7"}
        self.views = []
        self.requests = []
        self.enterContext(mock.patch.object(stats, "agent_commits", return_value=[]))
        self.enterContext(mock.patch.object(dispatch, "FACTORY", self.root / "wrong-factory", create=True))
        self.enterContext(mock.patch.object(dispatch, "REPO", "wrong/repository", create=True))
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=AssertionError("wrong transport")))
        self.enterContext(mock.patch.object(stats.subprocess, "run", side_effect=self.transport))

    def transport(self, command, **kwargs):
        self.requests.append(command)
        self.assertEqual(command[0], "gh")
        self.assertEqual(command.count("--repo"), 1)
        self.assertEqual(command[command.index("--repo") + 1], stats.cfg.repo)
        self.assertEqual(kwargs, {"text": True, "capture_output": True, "check": False})
        fields = command[command.index("--json") + 1].split(",")
        if command[1:3] == ["issue", "list"]:
            self.assertEqual(command[command.index("--state") + 1], "closed")
            self.assertEqual(command[command.index("--label") + 1], "bug")
            self.assertEqual(set(fields), {"number", "title", "closedAt", "updatedAt"})
            result = self.bugs
        elif command[1:3] == ["issue", "view"]:
            number = int(command[3])
            self.views.append(number)
            self.assertEqual(set(fields), {"body", "updatedAt"})
            result = {"body": self.bodies[number],
                      "updatedAt": next(b["updatedAt"] for b in self.bugs if b["number"] == number)}
        elif command[1:3] == ["pr", "list"]:
            self.assertEqual(set(fields), {"mergeCommit", "closingIssuesReferences"})
            result = []
        else:
            self.fail(f"unexpected transport request: {command}")
        if command[2] == "list":
            self.assertTrue({"body", "comments"}.isdisjoint(fields))
        return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

    def test_cold_warm_changed_and_empty_bodies_through_stats_and_learn(self) -> None:
        cold = stats.escapes()
        # All three historical bugs need hydration, including empty and unlinked bodies.
        self.assertEqual(self.views, [9, 11, 12])
        self.assertEqual([(r["bug"], r["source"], [c["ticket"] for c in r["candidates"]])
                          for r in cold], [(9, "declared", [5]), (11, "blame", []),
                                          (12, "declared", [7])])
        self.assertEqual(stats.escapes(), cold)
        self.assertEqual(self.views, [9, 11, 12])
        self.bugs[1]["updatedAt"] = "2026-10-03T00:00:00Z"
        self.bodies[11] = "Regressed-by: #8"
        changed = stats.escapes()
        self.assertEqual(self.views, [9, 11, 12, 11])
        self.assertEqual([c["ticket"] for c in changed[1]["candidates"]], [8])
        with mock.patch.object(dispatch, "EVENTS", self.root / "events.jsonl", create=True):
            _, evidence = learn.evidence(10)
        self.assertIn("Bug #11: bug 11 <- candidate #8", evidence)
        self.assertEqual(self.views, [9, 11, 12, 11])
        self.assertFalse((self.root / "wrong-factory").exists())
        cached = json.loads((stats.cfg.factory / "issue-bodies" / "11.json").read_text())
        self.assertEqual(cached, {"repo": "acme/widgets", "updatedAt": self.bugs[1]["updatedAt"],
                                  "body": "Regressed-by: #8"})

    def test_foreign_repository_cache_never_supplies_declared_regressions(self) -> None:
        stats.escapes()
        self.assertEqual(self.views, [9, 11, 12])
        stats.configure(config.Config(self.root, "other/widgets"))
        self.bodies = {9: "Regressed-by: #90", 11: "", 12: ""}
        rows = stats.escapes()
        self.assertEqual(self.views, [9, 11, 12, 9, 11, 12])
        self.assertEqual([c["ticket"] for c in rows[0]["candidates"]], [90])
        self.assertEqual(rows[2]["candidates"], [])
        self.assertEqual(stats.escapes(), rows)
        self.assertEqual(self.views, [9, 11, 12, 9, 11, 12])
