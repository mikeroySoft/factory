"""The dispatcher runs the native worker through an ordinary label-selected profile.

Real worker subprocess, sandbox, git worktree and gate; only the model endpoint and GitHub
are fake. `NativeDispatchTest` drives one `dispatch.worker_round`; `NativeTicketTest` runs
`factory dispatch --ticket` as a subprocess, the whole ticket loop, against a stub `gh`."""

import json
import os
import subprocess
import sys
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, native_sandbox
from tests import test_dispatch_lifecycle as cli
from tests import test_native_worker as native

N = native.N
setUpModule = native.setUpModule
BLOCKED = json.dumps({"disposition": "scope_conflict", "detail": "not mine to decide"})


class NativeDispatchTest(unittest.TestCase):
    git, turn = native.WorkerTest.git, native.WorkerTest.turn
    config = native.WorkerTest.config

    def profile(self, gate_rounds: str = "2") -> None:
        """The worker fixture with the template's `native` profile in the host config and
        `factory-native-worker` on `self.path`."""
        native.WorkerTest.setUp(self)
        try:
            native_sandbox.argv(self.repo)
        except native_sandbox.Unavailable as exc:
            self.skipTest(str(exc))
        # The profile as the template documents it, in the host config, with only this
        # host's model and endpoint (and, for the ticket loop, the gate rounds) substituted.
        template = (native.ROOT / "factory" / "templates" / "factory.toml").read_text()
        block = template[template.index("# [defaults.workers.native]"):
                         template.index("# [defaults.workers.native-codex]")]
        text = "".join(line[2:] + "\n" for line in block.splitlines())
        documented = tomllib.loads(text)["defaults"]["workers"]["native"]
        self.version = documented["version"]
        command = documented["command"]
        self.assertEqual(command[0], "factory-native-worker")
        self.assertEqual(command[command.index("--gate-rounds") + 1], "2")
        url = f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions"
        text = (text.replace(command[command.index("--model") + 1], "test-model")
                .replace(documented["env"]["FACTORY_LLM_URL"], url)
                .replace('"--gate-rounds", "2"', f'"--gate-rounds", "{gate_rounds}"'))
        host = self.root / "xdg" / "factory" / "config.toml"
        host.parent.mkdir(parents=True)
        host.write_text(f"[defaults.workers]\ndefault = {json.dumps([sys.executable, '-c', 'pass'])}\n"
                        + text)
        # The installed entry point (`factory.native_worker:main`), without installing.
        script = self.root / "bin" / "factory-native-worker"
        script.parent.mkdir()
        script.write_text(f"#!{native.PYTHON}\n"
                          "import sys; from factory.native_worker import main; sys.exit(main())\n")
        script.chmod(0o755)
        self.path = f"{script.parent}{os.pathsep}{os.environ['PATH']}"

    def setUp(self) -> None:
        self.profile()
        self.wt = self.repo / ".factory" / f"wt-{N}"
        self.git("worktree", "add", "-q", str(self.wt), "-b", f"agent/{N}")
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": self.path, "no_proxy": "127.0.0.1",
            # The fixture repository ignores nothing: the gate's test run must leave it clean.
            "PYTHONDONTWRITEBYTECODE": "1",
        }))
        cfg = config.load(self.repo)
        logs = cfg.factory / "logs"
        logs.mkdir()
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=cfg.repo, FACTORY=cfg.factory,
            EVENTS=cfg.factory / "events.jsonl", LOGS=logs, UNAVAILABLE_WORKERS={},
        ))
        prompt = (self.repo / ".factory-prompt.md").read_text()  # `# Issue #7: <title>` + body
        self.enterContext(mock.patch.object(dispatch, "build_prompt", return_value=prompt))
        # The gate runs as `<python> -P -E -m factory gate`: only an installed package imports.
        self.enterContext(mock.patch.object(dispatch.sys, "executable", str(native.PYTHON)))
        self.gate = self.enterContext(mock.patch.object(dispatch, "run_gate", wraps=dispatch.run_gate))

    def round(self) -> tuple[str, dict]:
        ok, report, logfile, head = dispatch.worker_round(
            N, self.wt, {"native"}, native.TITLE, "", 1, time.monotonic() + 120,
        )
        (attempt,) = self.events("attempt")
        self.assertEqual(head, attempt["head"], logfile.read_text())
        self.assertEqual((attempt["worker"], attempt["worker_model"], attempt["worker_version"]),
                         ("native", "test-model", self.version))
        self.assertEqual(self.events("worker-infra") + self.events("worker-health"), [])
        self.assertTrue(ok, report)
        return head, attempt

    def events(self, name: str) -> list[dict]:
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == name]

    def test_labelled_ticket_is_worked_gated_and_read_as_finished(self):
        self.assertEqual(dispatch.cfg.worker_key({"native", "bug"}), "native")
        self.assertEqual(dispatch.cfg.worker_key({"bug"}), "default")
        self.replies += [
            {"tool_calls": [native.call("write_file", path="value.py", content=native.FIXED),
                            native.call("commit", message="Fix value")],
             "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                       "prompt_tokens_details": {"cached_tokens": 60}}},
            {"tool_calls": [native.finish("value() now returns True")],
             "usage": {"prompt_tokens": 150, "completion_tokens": 5}},
        ]
        head, attempt = self.round()
        counts = {"model": "test-model", "prompt_tokens": 250, "completion_tokens": 25,
                  "cached_tokens": 60}
        (usage,) = self.events("llm-usage")
        self.assertEqual(usage, usage | counts | {
            "ticket": N, "stage": "worker", "attempt": 1, "worker": "native",
            "worker_model": "test-model", "worker_version": self.version})
        self.assertEqual(self.events("worker-model-mismatch"), [])
        session = Path(attempt["transcript"])
        self.assertEqual(session.parent, dispatch.FACTORY / "transcripts" / str(N))
        self.assertEqual(dispatch.transcript_usage(session), counts)
        self.assertEqual(self.git("rev-parse", f"agent/{N}"), head)
        self.assertEqual(self.git("log", "--format=%s", f"origin/main..agent/{N}"), "Fix value")
        self.assertEqual(self.git("show", f"agent/{N}:value.py") + "\n", native.FIXED)
        self.gate.assert_called_once()  # the dispatcher's own run, after the worker's
        self.assertEqual(
            (attempt["worker_exit"], attempt["gate"], attempt["actual_head"], attempt["clean"]),
            (0, "PASS", head, True),
        )
        self.assertTrue(attempt["finished"])
        self.assertEqual(attempt["handoff"]["status"], "complete")
        self.assertTrue(dispatch._handoff_done(self.wt / ".factory" / f"handoff-{N}.md"))

    def test_worker_checks_are_repaired_in_the_launch_and_the_suite_runs_once(self):
        counter = self.root / "unrelated"
        # The unrelated test counts actual discovery runs, including any worker-side run.
        (self.wt / "tests/test_existing.py").write_text(
            native.EXISTING + f"\n        with open({str(counter)!r}, 'a') as f: f.write('run\\n')\n"
        )
        lint = [sys.executable, "-c", (
            "from pathlib import Path; import sys; "
            "sys.exit('remove BAD' if 'BAD' in Path('value.py').read_text() else 0)"
        )]
        with (self.repo / ".factory.toml").open("a") as conf:
            conf.write('[[gate.check]]\nname = "lint"\nrun = ' + json.dumps(lint) + "\n")
        self.git("-C", str(self.wt), "commit", "-qam", "fixture checks")
        self.git("update-ref", "refs/remotes/origin/main", f"agent/{N}")
        self.turn(native.call("write_file", path="tests/test_regression.py", content=native.REGRESSION),
                  native.call("write_file", path="value.py", content="def value(): return False  # BAD\n"),
                  native.finish("first try"))
        self.turn(native.call("write_file", path="value.py", content=native.FIXED),
                  native.finish("fixed"))
        _, attempt = self.round()
        feedback = self.requests[1][2]["messages"][-1]["content"]
        self.assertIn("False is not true", feedback)
        self.assertIn("remove BAD", feedback)
        self.assertEqual(counter.read_text(), "run\n")
        log = (dispatch.LOGS / f"{N}-attempt-1.log").read_text()
        for run in (1, 2):
            self.assertIn(f"native worker: gate run {run} of 3 (without the test suite)\n", log)
        self.assertEqual(attempt["gate"], "PASS")
        self.assertTrue(attempt["finished"])
        result = json.loads((self.wt / ".factory" / f"result-{N}.json").read_text())
        self.assertEqual(result["gate"], [])
        self.assertEqual([row["failed"] for row in result["focused_checks"]],
                         [["lint", "focused-tests"], []])

    def fake_round(self, command: list[str], seconds: float = 120) -> tuple[str, dict]:
        """One round whose `native` profile runs `command`: the report and the attempt row."""
        dispatch.cfg.workers["native"] = command
        dispatch.cfg.worker_transcript.pop("native", None)  # no `--session-dir` added to `command`
        _, report, _, _ = dispatch.worker_round(
            N, self.wt, {"native"}, native.TITLE, "", 1, time.monotonic() + seconds,
        )
        (attempt,) = self.events("attempt")
        return report, attempt

    def stand_in(self, script: str) -> list[str]:
        """A command the dispatcher takes for the native worker by its name, running `script`.
        Launched by its own path: the real worker on PATH, in `bin`, is left as it is."""
        worker = self.root / "stand-in" / "factory-native-worker"
        worker.parent.mkdir(exist_ok=True)
        worker.write_text(f"#!/bin/sh\n{script}\n")
        worker.chmod(0o755)
        return [str(worker)]

    def test_a_result_printed_by_a_worker_the_deadline_stopped_decides_nothing(self):
        # The native worker prints its result when it is terminated too. Only a worker that
        # stopped by itself is believed: this one is the ordinary budget stop, not `blocked`.
        line = self.root / "line"
        line.write_text(BLOCKED + "\n")
        script = f"trap 'cat {line}; exit 1' TERM; echo working; sleep 60 & wait"
        with mock.patch.object(dispatch, "WATCH_POLL", 0.1):
            report, attempt = self.fake_round(self.stand_in(script), seconds=1)
        self.assertEqual((attempt["worker_exit"], attempt["timeout"]), (1, "budget_min"))
        self.assertEqual(report, "budget exceeded before gate")

    def test_only_a_known_disposition_on_a_bounded_last_line_is_a_result(self):
        # Neither an earlier line, nor an unknown disposition, nor a last line longer than the
        # 64 KiB the dispatcher reads: each is an ordinary attempt, gated as before.
        output = self.root / "output"
        long = json.dumps({"disposition": "scope_conflict", "detail": "x" * 70_000})
        for name, text in (("earlier line", BLOCKED + '\n{"disposition": "gave_up"}\n'),
                           ("long line", long + "\n")):
            with self.subTest(name):
                dispatch.EVENTS.unlink(missing_ok=True)
                self.gate.reset_mock()
                output.write_text(text)
                _, attempt = self.fake_round(self.stand_in(f"cat {output}; exit 1"))
                self.gate.assert_called_once()
                self.assertEqual((attempt["worker_exit"], attempt["gate"]), (1, "PASS"))

    def test_a_result_line_from_another_worker_decides_nothing(self):
        # Only the native worker's own result is believed. Any other command that prints one
        # last and exits 1 is an ordinary attempt: gated, and never an infrastructure outcome.
        for disposition in ("scope_conflict", "provider_failure"):
            with self.subTest(disposition):
                dispatch.EVENTS.unlink(missing_ok=True)
                self.gate.reset_mock()
                line = json.dumps({"disposition": disposition, "detail": "not the native worker"})
                _, attempt = self.fake_round(["sh", "-c", f"echo '{line}'; exit 1"])
                self.gate.assert_called_once()
                self.assertEqual((attempt["worker_exit"], attempt["gate"]), (1, "PASS"))
                self.assertEqual(self.events("worker-infra"), [])


class NativeTicketTest(unittest.TestCase):
    git, turn = native.WorkerTest.git, native.WorkerTest.turn
    config = native.WorkerTest.config

    def setUp(self) -> None:
        # No feedback round: a failed worker gate ends that launch as `verification_failed`.
        NativeDispatchTest.profile(self, gate_rounds="0")
        (self.repo / ".factory-prompt.md").unlink()  # a root with changes is not dispatched
        subprocess.run(["git", "init", "-q", "--bare", str(self.root / "origin.git")], check=True)
        self.git("remote", "add", "origin", str(self.root / "origin.git"))
        self.git("push", "-q", "origin", "main")
        tools = self.root / "bin"  # beside `factory-native-worker`
        self.calls, self.state = self.root / "gh-calls.log", self.root / "state.json"
        self.calls.touch()
        self.state.write_text("{}")
        labels = '"labels": [{"name": "ready-for-agent"}'
        self.assertIn(labels, cli.GH)
        (tools / "gh-stub").write_text(
            cli.GH.replace("local/smoke", "local/native").replace(labels, labels + ', {"name": "native"}'))
        (tools / "gh").write_text(
            "#!/usr/bin/env python3\nimport os, sys\n"
            f"open({str(self.calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            f"os.execv({str(tools / 'gh-stub')!r}, ['gh', *sys.argv[1:]])\n"
        )
        for tool in tools.iterdir():
            tool.chmod(0o755)
        self.env = {
            **os.environ, "PATH": self.path, "no_proxy": "127.0.0.1",
            "PYTHONPATH": str(native.ROOT),  # the stub imports `tests.gh_helpers`
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "SMOKE_STATE": str(self.state),
        }
        self.env.pop(lifecycle.CONTEXT_ENV, None)

    def dispatch(self, expected: int) -> None:
        result = subprocess.run(
            [str(native.PYTHON), "-m", "factory", "dispatch", "--ticket", str(N)], cwd=self.repo,
            env=self.env, capture_output=True, text=True, timeout=180, check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def events(self, name: str) -> list[dict]:
        return [row for row in lifecycle.read_events(self.repo / ".factory" / "events.jsonl")
                if row.get("event") == name]

    def assert_unpublished(self) -> None:
        self.assertEqual(self.git("ls-remote", "origin", f"agent/{N}"), "")
        self.assertNotIn("pr create", self.calls.read_text())

    def assert_blocked(self, turns: int) -> None:
        """Escalated once with the worker's reason: no gate, no second launch, nothing published."""
        self.dispatch(0)
        [attempt] = self.events("attempt")
        self.assertEqual((attempt["attempt"], attempt["worker_exit"], attempt["gate"]), (1, 1, None))
        self.assertNotIn("gate", {row["stage"] for row in self.events("lifecycle")})
        self.assertEqual(len(self.requests), turns)
        [escalation] = self.events("escalate")
        self.assertEqual(escalation["code"], "scope_conflict")
        self.assertIn("worker blocked: needs a schema decision", escalation["reason"])
        calls = self.calls.read_text()
        self.assertIn("Factory dispatcher escalating: worker blocked: needs a schema decision", calls)
        self.assertIn(f"--add-label {config.LABEL_HUMAN}", calls)
        self.assert_unpublished()

    def test_blocked_escalates_at_once_without_a_gate_run(self):
        self.turn(native.call("blocked", detail="needs a\nschema decision"))
        self.assert_blocked(turns=1)
        self.assertEqual(self.git("rev-parse", f"agent/{N}"), self.git("rev-parse", "origin/main"))

    def test_blocked_after_a_commit_publishes_nothing(self):
        self.turn(native.call("write_file", path="value.py", content=native.FIXED),
                  native.call("commit", message="Fix value"))
        # A long reason is cut to its start, where the worker says what it needs.
        self.turn(native.call("blocked", detail="needs a schema decision" + ", and more" * 300))
        self.assert_blocked(turns=2)
        # The commit stays on the kept worktree's branch for the human who takes the ticket.
        self.assertEqual(self.git("log", "--format=%s", f"origin/main..agent/{N}"), "Fix value")

    def test_endpoint_failure_mid_run_hands_the_claim_back_and_keeps_the_commit(self):
        self.turn(native.call("write_file", path="value.py", content=native.FIXED),
                  native.call("commit", message="Fix value"))
        self.dispatch(1)  # no second reply: the endpoint answers 503
        [infra] = self.events("worker-infra")
        self.assertEqual((infra["worker"], infra["attempt"], infra["worker_exit"], infra["reason"]),
                         ("native", 1, 1, "provider_failure"))
        self.assertIn("503", infra["detail"])
        self.assertEqual((self.events("attempt"), self.events("escalate")), ([], []))
        self.assertNotIn("gate", {row["stage"] for row in self.events("lifecycle")})
        [health] = self.events("worker-health")  # a label-selected profile has no fallback
        self.assertEqual((health["worker"], health["available"], health["fallback"], health["source"]),
                         ("native", False, None, "launch"))
        calls = self.calls.read_text().splitlines()
        self.assertIn(f"issue edit {N} --repo local/native --remove-assignee @me", calls)
        self.assertFalse([call for call in calls if config.LABEL_HUMAN in call or "issue comment" in call])
        # The commit is kept, unpublished, on the ticket's branch in a clean worktree, which is
        # what the next claim requires to continue from it.
        self.assert_unpublished()
        self.assertEqual(self.git("log", "--format=%s", f"origin/main..agent/{N}"), "Fix value")
        wt = self.repo / ".factory" / f"wt-{N}"
        self.assertEqual(subprocess.run(
            ["git", "-C", str(wt), "status", "--porcelain", "--", ".", ":(exclude).factory-prompt.md",
             ":(exclude).factory"], check=True, capture_output=True, text=True).stdout, "")
        kept = self.git("rev-parse", f"agent/{N}")
        self.turn(native.call("blocked", detail="stop here"))  # the next launch starts from it
        self.dispatch(0)
        self.assertEqual([row["head"] for row in self.events("attempt")], [kept])

    def test_suite_failure_is_the_dispatchers_and_drives_the_next_attempt(self):
        # Only the suite runs this module: no file the worker changes matches it. It records
        # the head of every run, the worker's included.
        counter = self.root / "suite-heads"
        (self.repo / "tests/test_contract.py").write_text(
            "import subprocess, unittest\n\nfrom value import value\n\n"
            "class ContractTest(unittest.TestCase):\n"
            "    def test_value_is_a_bool(self):\n"
            f"        with open({str(counter)!r}, 'a') as f:\n"
            "            f.write(subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True))\n"
            "        self.assertIsInstance(value(), bool)\n"
        )
        reviewer = [sys.executable, "-c", (
            "print('```json\\n{\"verdict\":\"APPROVE\",\"findings\":[]}\\n```\\nVERDICT: APPROVE')"
        )]
        with (self.repo / ".factory.toml").open("a") as conf:
            conf.write('[review]\ncommand = ' + json.dumps(reviewer) + '\n')
        self.git("add", "-A")
        self.git("commit", "-qm", "add a contract test and a reviewer")
        self.git("push", "-q", "origin", "main")
        self.turn(native.call("write_file", path="value.py", content="def value():\n    return 1\n"),
                  native.finish("first try"))
        self.turn(native.call("write_file", path="value.py", content=native.FIXED),
                  native.finish("repaired"))
        self.dispatch(0)
        first, second = self.events("attempt")
        # The worker's own checks passed; the dispatcher's gate, alone, ran the suite and failed.
        log = (self.repo / ".factory" / "logs" / f"{N}-attempt-1.log").read_text()
        self.assertIn('"disposition": "completed"', log)
        self.assertIn("native worker: gate run 1 of 1 (without the test suite)\n", log)
        self.assertEqual([(row["worker_exit"], row["gate"]) for row in (first, second)],
                         [(0, "FAIL"), (0, "PASS")])
        self.assertNotEqual(first["head"], second["head"])
        self.assertEqual(counter.read_text().splitlines(), [first["head"], second["head"]])
        # Its report is in the next attempt's prompt.
        self.assertIn("1 is not an instance of <class 'bool'>",
                      self.requests[1][2]["messages"][1]["content"])
        self.assertEqual(self.git("rev-parse", f"origin/agent/{N}"), second["head"])
        self.assertEqual([row["verdict"] for row in self.events("review")], ["APPROVE"])

    def test_verification_failed_is_still_gated_and_retried(self):
        self.turn(native.call("write_file", path="tests/test_regression.py", content=native.REGRESSION),
                  native.finish("Added the regression test", unverified="value() is still wrong"))
        self.dispatch(1)  # the second launch gets no reply (503), which ends the run here
        self.assertIn('"disposition": "verification_failed"',
                      (self.repo / ".factory" / "logs" / f"{N}-attempt-1.log").read_text())
        self.assertEqual([(row["attempt"], row["worker_exit"], row["gate"]) for row in self.events("attempt")],
                         [(1, 1, "FAIL")])
        self.assertEqual([row["attempt"] for row in self.events("worker-infra")], [2])
        self.assertEqual(self.events("escalate"), [])
