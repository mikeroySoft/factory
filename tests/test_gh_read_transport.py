"""Focused transport and classifier mutation witnesses for GitHub reads."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from factory import config, evidence, gh_reads, lifecycle, manage, onboard, release, stats
from tests import test_viability as viability_fixture


class GitHubReadTransportTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.journal = self.root / "events.jsonl"

    @staticmethod
    def budget(*, core=(0, 1200), graphql=(0, 1200)) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps({
                "resources": {
                    "core": {"remaining": core[0], "reset": core[1]},
                    "graphql": {"remaining": graphql[0], "reset": graphql[1]},
                }
            }),
            "",
        )

    def failed_read(
        self,
        cmd: list[str],
        *,
        probe: subprocess.CompletedProcess[str],
        diagnostic: str = "API rate limit exceeded; Retry-After: 17",
        env: dict[str, str] | None = None,
    ) -> tuple[gh_reads.Pass, mock.Mock, str]:
        output = io.StringIO()
        with (
            mock.patch("factory.gh_reads.time.time", return_value=1000),
            mock.patch("factory.gh_reads.subprocess.run", return_value=probe) as run,
            redirect_stdout(output),
            gh_reads.scope(self.journal, "transport", persistent=False) as state,
            gh_reads.item(7),
        ):
            gh_reads.run(
                cmd,
                lambda: subprocess.CompletedProcess(cmd, 1, "", diagnostic),
                env=env,
            )
        return state, run, output.getvalue()

    def test_read_classifier_requires_gh_and_distinguishes_graphql_queries(self) -> None:
        self.assertFalse(gh_reads.is_read(["echo", "issue", "view"]))
        cases = (
            (["gh", "api", "graphql", "-f", "query=query { viewer { login } }"], True),
            (["gh", "api", "https://host/api/graphql", "-F", "query=query Q { viewer { login } }"], True),
            (["gh", "api", "graphql", "-f", "query=mutation { deleteProjectV2(input: {}) { clientMutationId } }"], False),
            (["gh", "api", "repos/acme/widgets", "-f", "query=query { viewer { login } }"], False),
        )
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self.assertIs(gh_reads.is_read(cmd), expected)

    def test_api_field_forms_are_writes_without_an_explicit_read_method(self) -> None:
        forms = (
            ["-f", "name=value"],
            ["-F", "name=@value.txt"],
            ["--field", "name=value"],
            ["--raw-field", "name=value"],
            ["--input", "payload.json"],
            ["-fname=value"],
            ["-Fname=@value.txt"],
            ["--field=name=value"],
            ["--raw-field=name=value"],
            ["--input=payload.json"],
        )
        for form in forms:
            with self.subTest(form=form):
                self.assertFalse(gh_reads.is_read(["gh", "api", "repos/acme/widgets", *form]))
                self.assertFalse(gh_reads.is_read(["gh", "api", *form, "repos/acme/widgets"]))
        self.assertTrue(gh_reads.is_read(
            ["gh", "api", "repos/acme/widgets", "--method", "GET", "--field", "ignored=value"]
        ))

    def test_api_method_equals_form_is_parsed_as_a_read(self) -> None:
        self.assertTrue(gh_reads.is_read([
            "gh", "api", "repos/acme/widgets", "--method=GET", "--field", "ignored=value",
        ]))

    def test_pass_persists_by_default(self) -> None:
        self.assertTrue(gh_reads.Pass(self.journal, "transport").persistent)

    def test_failure_probe_preserves_hostname_and_environment(self) -> None:
        env = {"GH_HOST": "ghe.example"}
        state, run, _output = self.failed_read(
            ["gh", "api", "repos/acme/widgets/issues/7", "--hostname", "ghe.example"],
            probe=self.budget(),
            diagnostic="connection refused",
            env=env,
        )
        self.assertEqual(state.codes, {"rate_limited": 0, "gh_read_failed": 1})
        run.assert_called_once_with(
            ["gh", "api", "rate_limit", "--hostname", "ghe.example"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_rate_limit_reset_requires_nonnegative_budget_and_future_reset(self) -> None:
        scenarios = (
            (["gh", "issue", "view", "7"], self.budget(graphql=(-1, 1200)), 1017),
            (["gh", "issue", "view", "7"], self.budget(graphql=(0, 900)), 1017),
            (["gh", "issue", "view", "7"], self.budget(graphql=(0, 1200)), 1200),
            (["gh", "release", "view", "v1.2.3"], self.budget(core=(0, 1300)), 1300),
            (["gh", "pr", "diff", "7"], self.budget(core=(0, 1300), graphql=(0, 1400)), 1300),
        )
        for cmd, probe, expected in scenarios:
            with self.subTest(cmd=cmd, expected=expected):
                state, _, _ = self.failed_read(cmd, probe=probe)
                self.assertEqual(state.reason, "rate_limited")
                self.assertEqual(state.reset, expected)

    def test_retry_after_preserves_fractional_clock_and_defers_the_next_pass(self) -> None:
        cmd = ["gh", "issue", "view", "7"]
        with (
            mock.patch("factory.gh_reads.time.time", return_value=1001.5),
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget(graphql=(0, 900))),
            gh_reads.scope(self.journal, "dispatch"), gh_reads.item(7),
        ):
            gh_reads.run(cmd, lambda: subprocess.CompletedProcess(
                cmd, 1, "", "HTTP 429; Retry-After: 17"))
        later = mock.Mock()
        with (
            mock.patch("factory.gh_reads.time.time", return_value=1018),
            gh_reads.scope(self.journal, "dispatch") as state,
        ):
            gh_reads.run(cmd, later)
        self.assertEqual(state.reset, 1018.5)
        later.assert_not_called()

    def test_signal_termination_is_not_a_read_failure_or_successful_data(self) -> None:
        cmd = ["gh", "pr", "view", "7"]
        with (
            mock.patch("factory.gh_reads.subprocess.run") as probe,
            gh_reads.scope(self.journal, "dispatch") as state,
            self.assertRaises(subprocess.CalledProcessError) as raised,
        ):
            gh_reads.run(cmd, lambda: subprocess.CompletedProcess(cmd, -15, "", ""), check=False)
        self.assertEqual(raised.exception.returncode, -15)
        self.assertEqual(state.failed_reads, 0)
        probe.assert_not_called()

    def test_failed_graphql_read_journal_excludes_query_arguments(self) -> None:
        query = "query { repository(owner: \"private-owner\", name: \"private-repo\") { id } }"
        cmd = ["gh", "api", "graphql", f"-fquery={query}"]
        with (
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()),
            gh_reads.scope(self.journal, "dispatch"), gh_reads.item(7),
        ):
            gh_reads.run(cmd, lambda: subprocess.CompletedProcess(cmd, 1, "", "connection refused"))
        journal = self.journal.read_text()
        self.assertIn("gh_read_failed", journal)
        self.assertNotIn("private-owner", journal)
        self.assertNotIn("private-repo", journal)

    def test_expected_absences_are_operation_specific(self) -> None:
        result = lambda code, out="", err="": subprocess.CompletedProcess([], code, out, err)
        accepted = (
            (["gh", "pr", "view", "agent/7"], result(1, err="No pull requests found for branch"), True),
            (["gh", "api", "repos/acme/widgets/issues/7/dependencies/blocked_by"], result(1, err="HTTP 404"), True),
            (["gh", bytearray(b"api").decode(), "repos/acme/widgets/issues/8/dependencies/blocked_by"],
             result(1, err="HTTP 404"), True),
            (["gh", "release", "view", "v1.2.3"], result(1, err="Release not found."), False),
            (["gh", "pr", "checks", "7"], result(1, "[]"), False),
            (["gh", "pr", "checks", "7"], result(8, "[]"), False),
            (["gh", "pr", "checks", "7"], result(1, err="no checks reported"), False),
            (["gh", "pr", "checks", "7", "--required"],
             result(1, err="no required checks reported"), False),
        )
        for cmd, completed, check in accepted:
            with self.subTest(accepted=cmd):
                self.assertTrue(gh_reads._expected_result(cmd, completed, check))

        rejected = (
            (["gh", "api", "repos/acme/widgets/compare/a...b"], result(1, err="HTTP 404"), True),
            (["gh", "issue", "view", "7"], result(1, err="No pull requests found"), True),
            (["gh", "issue", "view", "repos/acme/widgets/compare/a...b"], result(1, err="HTTP 404"), True),
            (["gh", "api", "repos/acme/widgets/issues/7"], result(1, err="HTTP 404"), True),
            (["gh", "release", "watch", "v1.2.3"], result(1, err="Release not found"), False),
            (["gh", "release", "view", "v1.2.3"], result(1, err="Release not found"), True),
            (["gh", "release", "status", "v1.2.3"], result(1, err="Release not found"), False),
            (["gh", "pr", "branch", "7"], result(1, "[]"), False),
            (["gh", "pr", "status", "7"], result(1, "[]"), False),
            (["gh", "pr", "checks", "7"], result(1, err="connection refused"), False),
            (["gh", "pr", "checks", "7"], result(1, err="no checks reported\nconnection refused"), False),
            (["gh", "pr", "checks", "7"], result(1, "partial", "no checks reported"), False),
            (["gh", "pr", "checks", "7"], result(8, err="no checks reported"), False),
        )
        for cmd, completed, check in rejected:
            with self.subTest(rejected=cmd):
                self.assertFalse(gh_reads._expected_result(cmd, completed, check))

    def test_failed_compare_read_skips_ticket_before_any_write(self) -> None:
        compare = ["gh", "api", "repos/acme/widgets/compare/main...agent/7"]
        mutate = mock.Mock()
        with (
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()),
            gh_reads.scope(self.journal, "compare", persistent=False) as state,
        ):
            with gh_reads.item(7):
                gh_reads.run(compare, lambda: subprocess.CompletedProcess(compare, 1, "", "HTTP 404"))
            with gh_reads.item(7):
                gh_reads.run(["gh", "issue", "edit", "7"], mutate)
        mutate.assert_not_called()
        self.assertEqual((state.failed_reads, state.skipped), (1, 1))

    def test_checked_run_is_the_default_for_missing_releases(self) -> None:
        cmd = ["gh", "release", "view", "v1.2.3"]
        with (
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()),
            gh_reads.scope(self.journal, "release", persistent=False) as state,
            gh_reads.item(7),
        ):
            gh_reads.run(cmd, lambda: subprocess.CompletedProcess(cmd, 1, "", "Release not found"))
        self.assertEqual(state.failed_reads, 1)

    def test_majority_stop_is_evaluated_after_more_than_three_reads(self) -> None:
        output = io.StringIO()
        with (
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()),
            redirect_stdout(output),
            gh_reads.scope(self.journal, "majority", persistent=False) as state,
        ):
            for ticket in range(1, 8):
                cmd = ["gh", "issue", "view", str(ticket)]
                code = 0 if ticket <= 3 else 1
                with gh_reads.item(ticket):
                    gh_reads.run(
                        cmd,
                        lambda cmd=cmd, code=code: subprocess.CompletedProcess(
                            cmd, code, "{}" if code == 0 else "", "" if code == 0 else "offline",
                        ),
                    )
        self.assertEqual((state.reads, state.failed_reads, state.reason),
                         (7, 4, "gh_reads_unavailable"))

    def test_majority_is_strictly_more_than_half(self) -> None:
        output = io.StringIO()
        with (
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()),
            redirect_stdout(output),
            gh_reads.scope(self.journal, "majority", persistent=False) as state,
        ):
            for ticket in range(1, 5):
                cmd = ["gh", "issue", "view", str(ticket)]
                with gh_reads.item(ticket):
                    gh_reads.run(cmd, lambda cmd=cmd: subprocess.CompletedProcess(cmd, 0, "{}", ""))
            for ticket in range(5, 8):
                cmd = ["gh", "issue", "view", str(ticket)]
                with gh_reads.item(ticket):
                    gh_reads.run(cmd, lambda cmd=cmd: subprocess.CompletedProcess(cmd, 1, "", "offline"))
            self.assertEqual((state.reads, state.failed_reads, state.reason), (7, 3, None))

    def test_stopped_items_do_not_consume_the_remaining_input(self) -> None:
        consumed: list[int] = []

        def rows():
            for value in (1, 2, 3):
                consumed.append(value)
                yield value

        with gh_reads.scope(self.journal, "items", persistent=False) as state:
            state.reason = "rate_limited"
            self.assertEqual(list(gh_reads.items(rows())), [])
        self.assertEqual(consumed, [1])

    def test_stopped_reason_and_keyword_call_contract_are_preserved(self) -> None:
        marker = object()
        self.assertIs(gh_reads.run(cmd=["echo"], invoke=lambda: marker), marker)
        with gh_reads.scope(self.journal, "stopped", persistent=False) as state:
            state.reason = "rate_limited"
            with self.assertRaises(gh_reads.ReadFailed) as raised:
                gh_reads.run(["gh", "issue", "view", "7"], lambda: marker)
        self.assertEqual(raised.exception.code, "rate_limited")

    def test_failed_ticket_reuses_the_original_failure_code(self) -> None:
        first = ["gh", "issue", "view", "7"]
        later = mock.Mock()
        output = io.StringIO()
        with (
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()),
            redirect_stdout(output),
            gh_reads.scope(self.journal, "failed-ticket", persistent=False) as state,
        ):
            with gh_reads.item(7):
                gh_reads.run(first, lambda: subprocess.CompletedProcess(first, 1, "", "offline"))
            self.assertIsNone(state.reason)
            with self.assertRaises(gh_reads.ReadFailed) as raised:
                gh_reads.run(["gh", "pr", "view", "7"], later)
        self.assertEqual(raised.exception.code, "gh_read_failed")
        later.assert_not_called()

    def test_bounded_reader_accepts_named_transport_arguments(self) -> None:
        with (
            mock.patch("factory.evidence.time.monotonic", return_value=10),
            self.assertRaises(evidence.EvidenceError) as raised,
        ):
            evidence._bounded_github_read(
                command=["gh", "api", "repos/acme/widgets"],
                endpoint="repos/acme/widgets",
                deadline=9,
            )
        self.assertEqual(raised.exception.code, "collection_timeout")

    def test_repository_listing_without_a_ticket_has_successful_read_accounting(self) -> None:
        command = ["gh", "issue", "list"]
        with gh_reads.scope(self.journal, "listing") as state:
            result = gh_reads.run(command, lambda: subprocess.CompletedProcess(
                command, 0, '[{"number":7}]', "",
            ))
        self.assertEqual(json.loads(result.stdout), [{"number": 7}])
        self.assertEqual((state.reads, state.failed_reads), (1, 0))

    def test_selected_mutation_after_query_defaults_remains_a_write(self) -> None:
        document = (
            "query Preview($first: Int! = 1) { viewer { starredRepositories(first: $first) { totalCount } } } "
            "mutation AddStar($id: ID!) { addStar(input: {starrableId: $id}) { starrable { id } } }"
        )
        command = ["gh", "api", "graphql", "-f", f"query={document}",
                   "-f", "operationName=AddStar", "-F", "id=R_123"]
        with mock.patch("factory.gh_reads.subprocess.run") as probe, \
                self.assertRaises(subprocess.CalledProcessError), \
                gh_reads.scope(self.journal, "mutation") as state:
            gh_reads.run(command, mock.Mock(side_effect=subprocess.CalledProcessError(
                1, command, stderr="permission denied",
            )))
        self.assertEqual((state.reads, state.failed_reads), (0, 0))
        probe.assert_not_called()

    def test_pass_stop_receipt_excludes_private_query_arguments(self) -> None:
        query = '-fquery=query { repository(owner:"private-owner",name:"private-repo") { id } }'
        with mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()), \
                gh_reads.scope(self.journal, "dispatch") as state:
            with gh_reads.item(7):
                gh_reads.run(["gh", "issue", "view", "7"], lambda: subprocess.CompletedProcess(
                    [], 1, "", "HTTP 429 rate limit exceeded",
                ))
            with gh_reads.item(8):
                gh_reads.run(["gh", "api", "graphql", query],
                             mock.Mock(side_effect=AssertionError("provider called during backoff")))
        self.assertEqual(state.skipped, 2)
        rows = lifecycle.read_events(self.journal)
        self.assertEqual([row["ticket"] for row in rows if row["event"] == "gh-read-skipped"], [7, 8])
        self.assertNotIn("private-owner", self.journal.read_text())
        self.assertNotIn("private-repo", self.journal.read_text())

    def oversized_stderr_gh(self, status: int, suffix: str | None = None) -> dict[str, str]:
        command = self.root / "gh"
        suffix = suffix or f"token {'x' * 24}"
        command.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            "json.dump({'ok': True}, sys.stdout)\n"
            f"sys.stderr.write('warning ' * 700 + {suffix!r})\n"
            f"raise SystemExit({status})\n"
        )
        command.chmod(0o755)
        return {**os.environ, "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}"}

    def test_oversized_failed_stderr_reaches_classifier_and_blocks_mutation(self) -> None:
        command = ["gh", "api", "--method", "GET", "repos/acme/widgets/issues/7"]
        mutate = mock.Mock()
        with (
            mock.patch.dict(os.environ, self.oversized_stderr_gh(3), clear=True),
            mock.patch("factory.gh_reads.subprocess.run", return_value=self.budget()) as probe,
            gh_reads.scope(self.journal, "viability", persistent=True) as state,
            gh_reads.item(7),
        ):
            with self.assertRaises(gh_reads.ReadFailed):
                evidence._github_read(command, command[-1], float("inf"))
            with self.assertRaises(gh_reads.ReadFailed):
                gh_reads.run(["gh", "issue", "edit", "7"], mutate)

        mutate.assert_not_called()
        probe.assert_called_once()
        self.assertEqual((state.codes, state.failed_reads, state.skipped),
                         ({"rate_limited": 0, "gh_read_failed": 1}, 1, 1))
        [skipped] = [row for row in lifecycle.read_events(self.journal)
                     if row["event"] == "gh-read-skipped"]
        self.assertEqual(skipped["code"], "gh_read_failed")
        self.assertLessEqual(len(skipped["stderr_tail"]), 2000)
        self.assertIn("[REDACTED]", skipped["stderr_tail"])
        self.assertNotIn("x" * 24, skipped["stderr_tail"])
        self.assertEqual(skipped["rate_limit"], {
            "core": {"remaining": 0, "reset": 1200},
            "graphql": {"remaining": 0, "reset": 1200},
        })

    def test_oversized_success_warning_is_not_a_failed_read(self) -> None:
        command = ["gh", "api", "--method", "GET", "repos/acme/widgets/issues/7"]
        with (
            mock.patch.dict(os.environ, self.oversized_stderr_gh(0), clear=True),
            mock.patch("factory.gh_reads.subprocess.run") as probe,
            gh_reads.scope(self.journal, "viability", persistent=True) as state,
            gh_reads.item(7),
        ):
            value, truncated = evidence._github_read(command, command[-1], float("inf"))

        self.assertEqual((value, truncated), ({"ok": True}, False))
        self.assertEqual((state.reads, state.failed_reads, state.skipped), (1, 0, 0))
        probe.assert_not_called()
        self.assertFalse(self.journal.exists())


    def test_oversized_rate_limit_tail_uses_budget_probe(self) -> None:
        command = ["gh", "api", "--method", "GET", "repos/acme/widgets/issues/7"]
        with (
            mock.patch("factory.gh_reads.time.time", return_value=1000),
            mock.patch.dict(
                os.environ,
                self.oversized_stderr_gh(3, "HTTP 429 rate limit exceeded"),
                clear=True,
            ),
            mock.patch(
                "factory.gh_reads.subprocess.run",
                return_value=self.budget(core=(0, 1300)),
            ),
            gh_reads.scope(self.journal, "viability", persistent=True) as state,
            gh_reads.item(7),
            self.assertRaises(gh_reads.ReadFailed),
        ):
            evidence._github_read(command, command[-1], float("inf"))

        self.assertEqual((state.reason, state.reset), ("rate_limited", 1300))
        [skipped] = [row for row in lifecycle.read_events(self.journal)
                     if row["event"] == "gh-read-skipped"]
        self.assertEqual(skipped["code"], "rate_limited")
        self.assertIn("HTTP 429 rate limit exceeded", skipped["stderr_tail"])
        self.assertEqual(skipped["rate_limit"]["core"], {"remaining": 0, "reset": 1300})




    def test_consumer_wrappers_keep_subprocess_error_and_output_contracts(self) -> None:
        cfg = config.Config(self.root, "acme/widgets")
        command = self.root / "gh"
        command.write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            "print(os.environ['FAKE_GH_STDOUT'])\n"
            "print('permission denied', file=sys.stderr)\n"
            "sys.exit(int(os.environ.get('FAKE_GH_STATUS', '0')))\n"
        )
        command.chmod(0o755)
        with mock.patch.dict(os.environ, {
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_STDOUT": "octocat",
            "FAKE_GH_STATUS": "0",
        }):
            self.assertEqual(onboard.gh_login(dict(os.environ)), "octocat")
            with self.assertRaises(subprocess.CalledProcessError) as failed:
                onboard.gh_login({**os.environ, "FAKE_GH_STATUS": "3"})
            self.assertEqual((failed.exception.returncode, failed.exception.stderr),
                             (3, "permission denied\n"))

            os.environ["FAKE_GH_STDOUT"] = '{"id": 7}'
            self.assertEqual(release._gh(cfg, "repos/acme/widgets/releases/latest"), {"id": 7})
            os.environ["FAKE_GH_STDOUT"] = "v1.2.3"
            result = release._gh_release(cfg, "view", "v1.2.3")
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, "v1.2.3\n", "permission denied\n"))

            os.environ["FAKE_GH_STATUS"] = "3"
            diagnostic = io.StringIO()
            with mock.patch.object(stats, "REPOSITORY", "acme/widgets"), \
                    redirect_stderr(diagnostic), self.assertRaises(SystemExit) as failed:
                stats.gh("issue", "list")
            self.assertEqual(failed.exception.code, 3)
            self.assertEqual(diagnostic.getvalue(), "permission denied\n")


class ViabilityOversizedStderrTest(unittest.TestCase):
    setUp = viability_fixture.ViabilityTest.setUp
    configure = viability_fixture.ViabilityTest.configure
    save = viability_fixture.ViabilityTest.save
    load = viability_fixture.ViabilityTest.load
    add = viability_fixture.ViabilityTest.add
    events = viability_fixture.ViabilityTest.events
    labels = viability_fixture.ViabilityTest.labels
    viability_sources = viability_fixture.ViabilityTest.viability_sources

    def test_optional_evidence_failure_skips_mutations_and_next_ticket_continues(self) -> None:
        gh = self.bin / "gh"
        gh.write_text(gh.read_text().replace(
            'save()\nprint("unexpected gh fixture call: " + repr(args), file=sys.stderr)',
            '''if args and args[0] == "api" and args[-1].endswith("/optional-evidence"):
    number = int(args[-1].split("/")[-2])
    print("warning " * 700, end="", file=sys.stderr)
    if number == 7:
        print("connection refused", file=sys.stderr)
        save()
        raise SystemExit(3)
    print("[]")
    save()
    raise SystemExit

save()
print("unexpected gh fixture call: " + repr(args), file=sys.stderr)''',
        ))
        original = self.viability_sources

        def collect(cfg, target, kind="issue"):
            wire = {"ok": True, "errors": [], "coverage": {"notices": []}, "sources": []}
            reader = evidence.GitHub(
                {"repository": cfg.repo},
                wire,
                float("inf"),
            )
            reader.optional_page(
                "Optional evidence",
                f"issues/{target['number']}/optional-evidence",
                cite=False,
            )
            return original(cfg, target, kind)

        self.sources.side_effect = collect
        self.add("issue", 7, "Broken optional evidence", "VERDICT: BUILD")
        self.add("issue", 8, "Healthy optional evidence", "Useful [S1]\nVERDICT: BUILD")

        manage.viability_pass()

        state = self.load()
        self.assertEqual(
            [(row["action"], row["number"]) for row in state["mutations"]],
            [("comment", 8), ("edit", 8)],
        )
        self.assertEqual(self.labels("issue", 7), {"needs-viability"})
        self.assertEqual(self.labels("issue", 8), {"needs-triage"})
        skipped = [row for row in self.events() if row.get("event") == "gh-read-skipped"]
        self.assertEqual([(row["ticket"], row["code"]) for row in skipped],
                         [(7, "gh_read_failed")])
if __name__ == "__main__":
    unittest.main()
