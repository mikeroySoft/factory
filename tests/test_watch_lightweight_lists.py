from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, watch


class WatchLightweightListsTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cfg = config.Config(Path(temporary.name), "acme/downstream")
        self.cfg.watch_engine_repo = "acme/engine"
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.issues: dict[int, dict] = {}
        self.calls: list[list[str]] = []
        for patch in (
            mock.patch.object(dispatch, "run", side_effect=self.github),
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
            mock.patch("factory.darwin_observer.abi_problem", return_value=None),
            mock.patch.object(config, "engine_commit", return_value="a" * 40),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def add_issue(self, number: int, body: str | None, title: str = "unrelated bug") -> None:
        self.issues[number] = {
            "number": number, "title": title, "body": body, "state": "OPEN", "closedAt": None,
        }

    def github(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.calls.append(command)
        if command[1] == "api":
            endpoint = command[2]
            prefix = f"repos/{self.cfg.watch_engine_repo}/issues?state=open&labels=bug&per_page=100&page="
            self.assertTrue(endpoint.startswith(prefix), command)
            page = int(endpoint.removeprefix(prefix))
            rows = [issue for issue in self.issues.values() if issue["state"] == "OPEN"]
            return subprocess.CompletedProcess(command, 0, json.dumps(rows[(page - 1) * 100:page * 100]), "")
        self.assertEqual(command[:2], ["gh", "issue"])
        self.assertEqual(command[command.index("--repo") + 1], self.cfg.watch_engine_repo)
        operation = command[2]
        output = ""
        if operation in {"list", "view"}:
            fields = command[command.index("--json") + 1].split(",")
            if operation == "list":
                self.assertEqual(command[command.index("--state") + 1], "open")
                self.assertEqual(command[command.index("--label") + 1], "bug")
                self.assertEqual(command[command.index("--limit") + 1], str(watch.MAX_OPEN))
                rows = [issue for issue in self.issues.values() if issue["state"] == "OPEN"][:watch.MAX_OPEN]
                output = json.dumps([{field: issue[field] for field in fields} for issue in rows])
            else:
                issue = self.issues[int(command[3])]
                output = json.dumps({field: issue[field] for field in fields})
        elif operation == "create":
            number = max(self.issues, default=0) + 1
            self.add_issue(number, command[command.index("--body") + 1],
                           command[command.index("--title") + 1])
            output = f"https://github.com/{self.cfg.watch_engine_repo}/issues/{number}\n"
        elif operation == "edit":
            self.issues[int(command[3])]["body"] = command[command.index("--body") + 1]
        elif operation != "comment":
            self.fail(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")

    def failure(self) -> dict:
        row = {
            "event": "lifecycle", "kind": "exit", "stage": "manage",
            "outcome": "mechanism_failure", "reason": "KeyError: 'state'",
            "at": lifecycle._now(),
        }
        lifecycle.append(dispatch.EVENTS, row)
        return row

    def operations(self, operation: str) -> list[list[str]]:
        return [command for command in self.calls if command[2] == operation]

    def test_active_dedup_reads_bounded_rest_candidate_fingerprints(self) -> None:
        self.failure()
        fingerprint = watch.fingerprint("lifecycle", "KeyError: 'state'")
        unrelated = f"A manually filed bug\nFingerprint: {fingerprint}\n"
        newest = f"Fingerprint: {fingerprint}\n\nRenamed filing\n\n## Observed by\n- `acme/first`\n"
        older = f"Fingerprint: {fingerprint}\n\nOlder duplicate\n"
        self.add_issue(30, unrelated)
        self.add_issue(29, newest, "A human renamed this filing")
        self.add_issue(28, older, "factory runtime failure: lifecycle worker KeyError: 'state'")

        filed = watch.run_pass(self.cfg)

        self.assertEqual([signal["fingerprint"] for signal in filed], [fingerprint])
        self.assertEqual([command[command.index("--json") + 1]
                          for command in self.operations("list")], ["number"])
        self.assertEqual(self.operations("view"), [])
        self.assertEqual(len([call for call in self.calls if call[1] == "api"]), 1)
        self.assertEqual([command[3] for command in self.operations("comment")], ["29"])
        self.assertEqual([command[3] for command in self.operations("edit")], ["29"])
        self.assertEqual(self.operations("create"), [])
        self.assertEqual(self.issues[29]["body"], watch.observed(newest, self.cfg.repo))
        self.assertEqual(self.issues[30]["body"], unrelated)
        self.assertEqual(self.issues[28]["body"], older)
        rows = [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == "watch"]
        self.assertEqual([(row["issue"], row.get("commented")) for row in rows], [(29, True)])

    def test_unrelated_fingerprint_does_not_prevent_new_filing(self) -> None:
        self.failure()
        self.add_issue(30, "Fingerprint: unrelated\n", watch.title({
            "kind": "lifecycle", "stage": "manage", "key": "KeyError: 'state'",
        }))

        filed = watch.run_pass(self.cfg)

        self.assertEqual(self.operations("view"), [])
        self.assertEqual(len([call for call in self.calls if call[1] == "api"]), 1)
        self.assertEqual(len(self.operations("create")), 1)
        self.assertEqual(self.operations("comment"), [])
        self.assertTrue(self.issues[31]["body"].startswith(f"Fingerprint: {filed[0]['fingerprint']}\n"))

    def test_idle_pass_does_not_list_or_read_open_bugs(self) -> None:
        self.add_issue(30, "Fingerprint: unrelated\n")

        self.assertEqual(watch.run_pass(self.cfg), [])

        self.assertEqual(self.calls, [])

    def test_already_reported_signal_does_not_reconcile_open_bugs(self) -> None:
        row = self.failure()
        fingerprint = watch.fingerprint("lifecycle", row["reason"])
        self.add_issue(30, f"Fingerprint: {fingerprint}\n")
        lifecycle.append(dispatch.EVENTS, {
            "event": "watch", "fingerprint": fingerprint, "issue": 30,
            "repo": self.cfg.watch_engine_repo, "commented": True, "at": row["at"],
        })

        self.assertEqual(watch.run_pass(self.cfg), [])

        self.assertEqual(self.calls, [])

    def test_tracked_active_signal_reads_only_its_issue(self) -> None:
        row = self.failure()
        fingerprint = watch.fingerprint("lifecycle", row["reason"])
        self.add_issue(30, "Fingerprint: unrelated\n")
        original = f"Fingerprint: {fingerprint}\n\n## Observed by\n- `acme/first`\n"
        self.add_issue(29, original, "Renamed tracked filing")
        lifecycle.append(dispatch.EVENTS, {
            "event": "watch", "fingerprint": fingerprint, "issue": 29,
            "repo": self.cfg.watch_engine_repo, "commented": True,
            "at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
        })

        self.assertEqual(len(watch.run_pass(self.cfg)), 1)

        self.assertEqual(self.operations("list"), [])
        self.assertEqual([command[3] for command in self.operations("view")], ["29"])
        self.assertEqual([command[3] for command in self.operations("comment")], ["29"])
        self.assertEqual(self.issues[29]["body"], watch.observed(original, self.cfg.repo))

    def test_newest_matching_filing_wins_without_graphql_body_reads(self) -> None:
        self.failure()
        fingerprint = watch.fingerprint("lifecycle", "KeyError: 'state'")
        self.add_issue(30, f"Fingerprint: {fingerprint}\n")
        self.add_issue(29, "Fingerprint: unrelated\n")

        watch.run_pass(self.cfg)

        self.assertEqual(self.operations("view"), [])
        self.assertEqual([command[3] for command in self.operations("comment")], ["30"])
        self.assertEqual(self.operations("create"), [])

    def test_multiple_actionable_fingerprints_share_rest_pages(self) -> None:
        first = self.failure()
        second = {**first, "reason": "TypeError: broken"}
        lifecycle.append(dispatch.EVENTS, second)
        fp1 = watch.fingerprint("lifecycle", first["reason"])
        fp2 = watch.fingerprint("lifecycle", second["reason"])
        self.add_issue(30, f"Fingerprint: {fp1}\n")
        self.add_issue(29, f"Fingerprint: {fp1}\n\nOlder duplicate\n")
        self.add_issue(28, f"Fingerprint: {fp2}\n")
        self.add_issue(27, "Fingerprint: unrelated\n")

        watch.run_pass(self.cfg)

        self.assertEqual(self.operations("view"), [])
        self.assertEqual(len([call for call in self.calls if call[1] == "api"]), 1)
        self.assertEqual({command[3] for command in self.operations("comment")}, {"30", "28"})
        self.assertEqual(self.operations("create"), [])

    def test_already_reported_fingerprint_is_not_commented_again(self) -> None:
        first = self.failure()
        second = {**first, "reason": "TypeError: broken"}
        lifecycle.append(dispatch.EVENTS, second)
        fp1 = watch.fingerprint("lifecycle", first["reason"])
        fp2 = watch.fingerprint("lifecycle", second["reason"])
        lifecycle.append(dispatch.EVENTS, {
            "event": "watch", "fingerprint": fp2, "issue": 29,
            "repo": self.cfg.watch_engine_repo, "commented": True, "at": second["at"],
        })
        self.add_issue(30, f"Fingerprint: {fp1}\n")
        self.add_issue(29, f"Fingerprint: {fp2}\n")

        watch.run_pass(self.cfg)

        self.assertEqual(self.operations("view"), [])
        self.assertEqual([command[3] for command in self.operations("comment")], ["30"])
        self.assertEqual(self.operations("create"), [])

    def test_rest_scan_is_capped_and_does_not_match_outside_selected_candidates(self) -> None:
        for limit in (100, 101, 200):
            with self.subTest(limit=limit), mock.patch.object(watch, "MAX_OPEN", limit):
                self.issues.clear()
                self.calls.clear()
                for number in range(limit + 1):
                    self.add_issue(number, f"Fingerprint: fp{number}\n")
                # The provider may return a full page beyond the metadata selection.
                found = watch.open_filings(self.cfg.watch_engine_repo)
                self.assertEqual(set(found), {f"fp{number}" for number in range(limit)})
                self.assertEqual(len([call for call in self.calls if call[1] == "api"]),
                                 (limit + 99) // 100)
                self.assertEqual(self.operations("view"), [])

    def test_null_body_is_ignored_and_renamed_filing_still_matches(self) -> None:
        self.add_issue(30, None)
        self.add_issue(29, "Fingerprint: renamed\n", "Human title")
        self.assertEqual(set(watch.open_filings(self.cfg.watch_engine_repo)), {"renamed"})

    def test_empty_listing_does_not_fetch_rest_pages(self) -> None:
        self.assertEqual(watch.open_filings(self.cfg.watch_engine_repo), {})
        self.assertFalse(any(call[1] == "api" for call in self.calls))

    def test_mixed_issue_pr_boundary_reads_only_the_missing_selected_issue(self) -> None:
        self.failure()
        fingerprint = watch.fingerprint("lifecycle", "KeyError: 'state'")
        for number in range(200, 0, -1):
            self.add_issue(number, f"Fingerprint: unrelated-{number}\n")
        original = f"Fingerprint: {fingerprint}\n\nRenamed old filing\n"
        self.issues[1]["body"] = original
        # REST includes this newer PR; issue list correctly excludes it.
        rest_rows = [{"number": 201, "body": f"Fingerprint: {fingerprint}\n", "pull_request": {}}]
        rest_rows.extend(self.issues.values())

        def mixed_github(command: list[str], **kwargs):
            if command[1] != "api":
                return self.github(command, **kwargs)
            self.calls.append(command)
            endpoint = command[2]
            if "?" in endpoint:
                page = int(endpoint.rsplit("=", 1)[1])
                result = rest_rows[(page - 1) * 100:page * 100]
            else:
                self.assertEqual(endpoint, f"repos/{self.cfg.watch_engine_repo}/issues/1")
                result = self.issues[1]
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

        with mock.patch.object(dispatch, "run", side_effect=mixed_github):
            watch.run_pass(self.cfg)
        self.assertEqual(self.operations("create"), [])
        self.assertEqual([command[3] for command in self.operations("comment")], ["1"])
        self.assertEqual(self.issues[1]["body"], watch.observed(original, self.cfg.repo))
        self.assertEqual([call[2] for call in self.calls if call[1] == "api"], [
            f"repos/{self.cfg.watch_engine_repo}/issues?state=open&labels=bug&per_page=100&page=1",
            f"repos/{self.cfg.watch_engine_repo}/issues?state=open&labels=bug&per_page=100&page=2",
            f"repos/{self.cfg.watch_engine_repo}/issues/1",
        ])

    def test_partial_rest_page_does_not_discard_a_selected_renamed_issue(self) -> None:
        self.add_issue(30, "Fingerprint: renamed\n", "Human title")
        original = self.github

        def moved_issue(command: list[str], **kwargs):
            if command[1] != "api":
                return original(command, **kwargs)
            self.calls.append(command)
            result = [] if "?" in command[2] else self.issues[30]
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

        with mock.patch.object(dispatch, "run", side_effect=moved_issue):
            found = watch.open_filings(self.cfg.watch_engine_repo)
        self.assertEqual(found["renamed"]["number"], 30)
        self.assertEqual([call[2] for call in self.calls if call[1] == "api"], [
            f"repos/{self.cfg.watch_engine_repo}/issues?state=open&labels=bug&per_page=100&page=1",
            f"repos/{self.cfg.watch_engine_repo}/issues/30",
        ])


if __name__ == "__main__":
    unittest.main()
