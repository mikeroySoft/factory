"""Escape attribution reads only selected closed-bug bodies over REST."""

from __future__ import annotations

import unittest
from unittest import mock

from factory import stats


class EscapeLightweightListsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.object(stats, "REPOSITORY", "acme/widgets"))

    def test_closed_bugs_hydrate_bodies_and_preserve_declared_and_blame_attribution(self) -> None:
        bugs = [{"number": n, "title": f"bug {n}", "closedAt": "2026-10-10T00:00:00Z"}
                for n in (12, 9, 11)]
        bodies = {9: "Steps...\r\nRegressed-by: #3\nRegressed-by: #5\nRegressed-by: #3\n",
                  11: None, 12: ""}

        def gh(*args: str):
            if args[:2] == ("issue", "list"):
                self.assertEqual(args, ("issue", "list", "--state", "closed", "--label", "bug",
                                        "--limit", "1000", "--json", "number,title,closedAt"))
                return bugs
            if args[0] == "api":
                if "?" in args[1]:
                    return []  # Selected bugs have since reopened or lost their bug label.
                number = int(args[1].rsplit("/", 1)[1])
                self.assertIn(number, bodies)
                return {"number": number, "body": bodies[number], "state": "open", "labels": []}
            self.assertEqual(args, ("pr", "list", "--state", "merged", "--limit", "1000",
                                    "--json", "mergeCommit,closingIssuesReferences"))
            return []

        with mock.patch.object(stats, "gh", side_effect=gh) as reads, \
             mock.patch.object(stats, "agent_commits", return_value=[
                 ("source", 5, "add f"), ("fix9", 9, "fix declared"), ("fix11", 11, "fix blamed")]), \
             mock.patch.object(stats, "present", return_value=True) as present, \
             mock.patch.object(stats, "blamed_lines", return_value=[("f", "agent/5: add f")]) as blame:
            rows = stats.escapes()

        self.assertEqual([row["bug"] for row in rows], [9, 11, 12])
        self.assertEqual(rows[0], {
            "bug": 9, "title": "bug 9", "closed_at": "2026-10-10T00:00:00Z", "fixes": ["fix9"],
            "source": "declared", "status": "candidates", "skipped": [], "candidates": [
                {"ticket": 3, "title": "", "lines": None, "paths": []},
                {"ticket": 5, "title": "add f", "lines": None, "paths": []}],
        })
        self.assertEqual((rows[1]["source"], rows[1]["status"], rows[1]["candidates"]),
                         ("blame", "candidates", [{"ticket": 5, "title": "add f", "lines": 1, "paths": ["f"]}]))
        self.assertEqual((rows[2]["source"], rows[2]["status"], rows[2]["candidates"]),
                         ("blame", "unlinked", []))
        self.assertEqual([call for call in reads.call_args_list
                          if call.args[0] == "api" and "?" not in call.args[1]], [
            mock.call("api", f"repos/acme/widgets/issues/{number}") for number in (9, 11, 12)
        ])
        self.assertFalse(any(call.args[:2] == ("issue", "view") for call in reads.call_args_list))
        present.assert_called_once_with("fix11")
        blame.assert_called_once_with("fix11")

    def test_unlinked_bug_still_uses_declared_regression(self) -> None:
        bug = {"number": 9, "title": "bug 9", "closedAt": "2026-10-10T00:00:00Z"}
        with mock.patch.object(stats, "gh", side_effect=[
                [bug], [], [], {"number": 9, "body": "Regressed-by: #5", "state": "open", "labels": []}]) as reads, \
             mock.patch.object(stats, "agent_commits", return_value=[]):
            rows = stats.escapes()
        self.assertEqual((rows[0]["fixes"], rows[0]["source"], rows[0]["status"]),
                         ([], "declared", "candidates"))
        self.assertEqual(rows[0]["candidates"], [{"ticket": 5, "title": "", "lines": None, "paths": []}])
        self.assertFalse(any(call.args[:2] == ("issue", "view") for call in reads.call_args_list))
        self.assertIn(mock.call("api", "repos/acme/widgets/issues/9"), reads.call_args_list)

    def test_empty_closed_bug_list_needs_no_issue_views_or_git_reads(self) -> None:
        with mock.patch.object(stats, "gh", return_value=[]) as reads, \
             mock.patch.object(stats, "agent_commits") as commits:
            self.assertEqual(stats.escapes(), [])
        reads.assert_called_once_with("issue", "list", "--state", "closed", "--label", "bug",
                                      "--limit", "1000", "--json", "number,title,closedAt")
        commits.assert_not_called()

    def test_closed_bug_body_reads_are_batched_and_bounded(self) -> None:
        for count in (1, 99, 100, 101, 1000):
            with self.subTest(count=count):
                bugs = [{"number": n, "title": f"bug {n}", "closedAt": "2026-10-10T00:00:00Z"}
                        for n in range(1, count + 1)]
                pages = [
                    [{"number": n, "body": f"Regressed-by: #{n + 1000}"}
                     for n in range(start, min(start + 100, count + 1))]
                    for start in range(1, count + 1, 100)
                ]
                # A labelled PR and an unselected issue must not enter the attribution output.
                pages[-1].extend([
                    {"number": count + 1, "body": "Regressed-by: #9999", "pull_request": {}},
                    {"number": count + 2, "body": "Regressed-by: #9998"},
                ])

                def gh(*args: str):
                    if args[:2] == ("issue", "list"):
                        return bugs
                    if args[:2] == ("pr", "list"):
                        return []
                    prefix = "repos/acme/widgets/issues?state=closed&labels=bug&per_page=100&page="
                    self.assertEqual(args[0], "api")
                    self.assertTrue(args[1].startswith(prefix), args)
                    return pages[int(args[1].removeprefix(prefix)) - 1]

                with mock.patch.object(stats, "gh", side_effect=gh) as reads, \
                     mock.patch.object(stats, "agent_commits", return_value=[]):
                    rows = stats.escapes()
                self.assertEqual([row["bug"] for row in rows], list(range(1, count + 1)))
                self.assertEqual([row["candidates"][0]["ticket"] for row in rows],
                                 list(range(1001, count + 1001)))
                self.assertEqual([call.args[1] for call in reads.call_args_list
                                  if call.args[0] == "api"], [
                    f"repos/acme/widgets/issues?state=closed&labels=bug&per_page=100&page={page}"
                    for page in range(1, len(pages) + 1)
                ])

    def test_mixed_rest_page_falls_back_only_for_missing_selected_bug(self) -> None:
        bugs = [{"number": n, "title": f"bug {n}", "closedAt": "2026-10-10T00:00:00Z"}
                for n in range(1, 101)]
        page = [{"number": 101, "body": "Regressed-by: #999", "pull_request": {}}] + [
            {"number": n, "body": None} for n in range(1, 100)
        ]
        with mock.patch.object(stats, "gh", side_effect=[
                bugs, page, [], {"number": 100, "body": "Regressed-by: #5"}]) as reads, \
             mock.patch.object(stats, "agent_commits", return_value=[]):
            rows = stats.escapes()
        self.assertEqual(rows[-1]["candidates"],
                         [{"ticket": 5, "title": "", "lines": None, "paths": []}])
        self.assertEqual([row["bug"] for row in rows], list(range(1, 101)))
        self.assertEqual([call for call in reads.call_args_list
                          if call.args[0] == "api" and "?" not in call.args[1]],
                         [mock.call("api", "repos/acme/widgets/issues/100")])


if __name__ == "__main__":
    unittest.main()
