"""The native worker against fake endpoints, real git repositories and the real gate."""

import base64
import hashlib
import itertools
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import factory
from factory import config, dispatch, native_sandbox, score
from tests.venv_helpers import create_venv

ROOT = Path(__file__).resolve().parents[1]
N, TITLE = 7, "Fix the value"
TOOL_NAMES = {"shell", "read_file", "write_file", "edit", "delete_file", "commit", "check",
              "finish", "blocked"}
TEST_ID = "tests.test_regression.RegressionTest.test_value"
EXISTING = (
    "import unittest\n\n"
    "class ExistingTest(unittest.TestCase):\n"
    "    def test_existing(self):\n"
    "        self.assertTrue(True)\n"
)
REGRESSION = (
    "import unittest\n\n"
    "from value import value\n\n"
    "class RegressionTest(unittest.TestCase):\n"
    "    def test_value(self):\n"
    "        self.assertTrue(value())\n"
)
FIXED = "def value():\n    return True\n"
GLOBS = 'protected_paths = ["locked/**"]\nadd_only_paths = ["tests/**"]\n'
CALL_IDS = itertools.count()
# Fake transports only: Codex requests go to the local endpoint, and the shell runs without
# a sandbox unless the test asks for the real one.
LAUNCH = """
import sys
from http.client import HTTPConnection
from factory import native_sandbox, native_worker

port, sandbox = int(sys.argv.pop(1)), sys.argv.pop(1)
def connect(host, timeout):
    assert host == 'chatgpt.com'
    return HTTPConnection('127.0.0.1', port, timeout=timeout)
def unavailable(worktree):
    raise native_sandbox.Unavailable('no sandbox here')
native_worker.HTTPSConnection = connect
native_worker.GATE_PROGRESS = 0.05
if sandbox != 'real':
    native_sandbox.argv = unavailable if sandbox == 'unavailable' else lambda worktree: []
sys.exit(native_worker.main())
"""


def setUpModule() -> None:
    # The worker starts the gate as `<its python> -P -E -m factory gate`, as the dispatcher
    # does: only an installed package is importable there.
    global PYTHON
    environment = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory())) / "venv"
    PYTHON = create_venv(environment)
    site = next((environment / "lib").glob("python*/site-packages"))
    (site / "factory").symlink_to(ROOT / "factory")


def call(name: str, /, **args: str) -> dict:
    return {"id": f"call-{next(CALL_IDS)}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def read(path: str, start: str = "", end: str = "") -> dict:
    return call("read_file", path=path, start=start, end=end)


def finish(summary: str, unverified: str = "", repro_test: str = "") -> dict:
    return call("finish", summary=summary, unverified=unverified, repro_test=repro_test)


def item(call_id: str, name: str, **args: str) -> dict:
    """A Codex Responses tool call."""
    return {"type": "function_call", "call_id": call_id, "name": name,
            "arguments": json.dumps(args)}


class WorkerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        # Git's process environment can override the fixture's repository-local identity.
        self.git_env = {
            name: value for name, value in os.environ.items()
            if not name.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG"))
        }
        self.git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.config(GLOBS)
        for path, text in (("value.py", "def value():\n    return False\n"),
                           ("tests/test_existing.py", EXISTING), ("locked/file", "locked\n"),
                           ("README.md", "readme\n")):
            (self.repo / path).parent.mkdir(exist_ok=True)
            (self.repo / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        # What the dispatcher leaves in a worktree; neither is the worker's to commit or remove.
        (self.repo / ".factory-prompt.md").write_text(f"# Issue #{N}: {TITLE}\n\nvalue() is wrong.\n")
        (self.repo / ".factory").mkdir()
        (self.repo / ".factory" / f"brief-{N}.md").write_text("brief\n")
        self.secret = self.root / "secret"
        self.secret.write_text("outside-the-worktree\n")
        self.requests, self.replies = [], []
        requests, replies = self.requests, self.replies

        class Endpoint(BaseHTTPRequestHandler):
            def do_GET(self):  # the model list `--probe` asks for
                if self.path != "/v1/models":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data": []}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers, body))
                reply = replies.pop(0) if replies else 503
                if isinstance(reply, int):
                    self.send_error(reply)
                    return
                self.send_response(200)
                if isinstance(reply, dict):  # Chat Completions
                    self.end_headers()
                    message = {"role": "assistant", **reply}
                    answer = {"model": body["model"], "choices": [{"message": message}]}
                    if "usage" in message:
                        answer["usage"] = message.pop("usage")
                    if "finish_reason" in message:
                        answer["choices"][0]["finish_reason"] = message.pop("finish_reason")
                    self.wfile.write(json.dumps(answer).encode())
                    return
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for event in reply:  # Codex Responses stream
                    self.wfile.write(f": keepalive\r\ndata: {json.dumps(event)}\r\n\r\n".encode())

            def log_message(self, *args):
                pass

        self.server = self.enterContext(HTTPServer(("127.0.0.1", 0), Endpoint))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True, env=self.git_env).stdout.strip()

    def config(self, globs: str, checks: str = "") -> None:
        (self.repo / ".factory.toml").write_text(
            '[repo]\nslug = "local/native"\n[leak_scan]\npattern = ""\n[gate]\n' + globs
            + '[[gate.check]]\nname = "test"\nrun = '
            + json.dumps([sys.executable, "-m", "unittest", "discover", "-s", "tests"]) + "\n"
            + checks
        )

    def turn(self, *calls: dict) -> None:
        self.replies.append({"tool_calls": list(calls)})

    def launch(self, *argv: str, sandbox: str = "none",
               port: int | None = None) -> subprocess.CompletedProcess:
        served = self.server.server_port
        return subprocess.run(
            [str(PYTHON), "-c", LAUNCH, str(served), sandbox, *argv],
            cwd=self.root, capture_output=True, text=True, timeout=60, check=False,
            env={**self.git_env, "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"),
                 "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}", "no_proxy": "127.0.0.1",
                 "FACTORY_LLM_URL": f"http://127.0.0.1:{port or served}/v1/chat/completions"},
        )

    def worker(self, *options: str, model: str = "test-model", sandbox: str = "none",
               prompt: str = ".factory-prompt.md") -> subprocess.CompletedProcess:
        return self.launch("--model", model, "--cwd", str(self.repo), *options, prompt,
                           sandbox=sandbox)

    def outcome(self, result: subprocess.CompletedProcess, disposition: str) -> dict:
        """The result file, which must be the log's last line and agree with the exit status."""
        data = json.loads((self.repo / ".factory" / f"result-{N}.json").read_text())
        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), data)
        self.assertEqual(data["disposition"], disposition, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0 if disposition == "completed" else 1)
        self.assertEqual(data["head"], self.git("rev-parse", "HEAD"))
        self.assertEqual((self.repo / ".factory" / f"brief-{N}.md").read_text(), "brief\n")
        self.assertTrue((self.repo / ".factory-prompt.md").exists())
        return data

    def handoff(self) -> Path:
        return self.repo / ".factory" / f"handoff-{N}.md"

    def reported(self, result: subprocess.CompletedProcess, profile: str) -> tuple:
        """What the dispatcher takes from this run under the template's `profile`: the usage in
        its log, the usage in its session alone, and `factory score`'s reading of the session."""
        template = (ROOT / "factory" / "templates" / "factory.toml").read_text()
        profiles = template[template.index("# [defaults.workers.native]"):].partition("\n#\n")[0]
        host = self.root / "xdg" / "factory" / "config.toml"
        host.parent.mkdir(parents=True)
        host.write_text('[defaults.workers]\ndefault = ["omp", "-p", "--model", "m", "@{prompt}"]\n'
                        + "".join(line[2:] + "\n" for line in profiles.splitlines()))
        with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "xdg")):
            cfg = config.load(self.repo)
        self.assertEqual(cfg.worker_transcript[profile], "omp-session")
        log = self.root / "worker.log"
        log.write_text(result.stdout)
        session = dispatch._transcript(self.root / "sessions", time.time() - 60)
        with mock.patch.object(dispatch, "cfg", cfg, create=True):
            return (dispatch.worker_usage(log, cfg.worker_usage[profile], session),
                    dispatch.worker_usage(log, None, session), score._parsed(Path(session)))

    def tool_results(self, request: int) -> list[str]:
        return [message["content"] for message in self.requests[request][2]["messages"]
                if message["role"] == "tool"]

    def subjects(self) -> list[str]:
        return self.git("log", "--reverse", "--format=%s", "origin/main..HEAD").splitlines()

    def session(self, role: str) -> list[str]:
        """The text of each `role` message in the run's one session file."""
        (path,) = (self.root / "sessions").iterdir()
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [row["message"]["content"][0]["text"] for row in rows
                if row["type"] == "message" and row["message"]["role"] == role]


class ChatWorkerTest(WorkerTest):
    def test_request_and_tool_results(self):
        calls = [call("write_file", path="out/file", content="one"),
                 call("shell", command="printf two >> out/file; printf done; exit 7"),
                 read("out/file")]
        self.turn(*calls)
        self.turn(call("blocked", detail="the rest is out of scope"))
        result = self.worker()
        data = self.outcome(result, "scope_conflict")
        self.assertEqual(data["detail"], "the rest is out of scope")
        _, _, body = self.requests[0]
        self.assertEqual(body["model"], "test-model")
        system, user = body["messages"]
        self.assertEqual(user, {"role": "user",
                                "content": (self.repo / ".factory-prompt.md").read_text()})
        self.assertEqual(system["role"], "system")
        for phrase in ("`write_file`, `edit` and `delete_file`", "reverted", "no network",
                       "`commit`", "Do not run the gate or write the handoff", "`check`",
                       "`finish`", "`blocked`"):
            self.assertIn(phrase, system["content"])
        self.assertEqual({tool["function"]["name"] for tool in body["tools"]}, TOOL_NAMES)
        self.assertEqual(self.requests[1][2]["messages"][2]["tool_calls"], calls)
        self.assertEqual(self.tool_results(1), ["written", "exit 7\ndone", "1\tonetwo"])
        # Stopping keeps what the file tool wrote, not what the shell made of it.
        self.assertEqual(self.subjects(), [f"agent/{N}: {TITLE}"])
        self.assertEqual(self.git("show", "HEAD:out/file"), "one")
        self.assertEqual((self.repo / "out/file").read_text(), "one")
        self.assertFalse(dispatch._handoff_done(self.handoff()))

    def test_commit_takes_only_tool_written_files(self):
        self.turn(
            call("write_file", path="new.txt", content="tool\n"),
            call("write_file", path="value.py", content=FIXED),
            call("shell", command="echo junk >> tests/test_existing.py; echo x > stray.txt; "
                                  "echo shell >> new.txt; rm README.md"),
            call("commit", message="Fix the value"),
            call("commit", message="Nothing left"),
        )
        self.turn(call("blocked", detail="stop here"))
        self.outcome(self.worker(), "scope_conflict")
        _, _, _, committed, empty = self.tool_results(1)
        summary, reverted = committed.split("\nreverted (not changed by write_file or edit): ")
        self.assertEqual(summary, self.git("log", "-1", "--format=%h %s"))
        self.assertEqual(set(reverted.split(", ")),
                         {"tests/test_existing.py", "stray.txt", "new.txt", "README.md"})
        self.assertEqual(empty, "tool error: nothing to commit")
        self.assertEqual(self.subjects(), ["Fix the value"])
        shown = self.git("show", "--format=%b", "--name-only", "HEAD")
        self.assertIn("Signed-off-by: Test <test@example.invalid>", shown)
        self.assertEqual(set(shown.splitlines()[-2:]), {"new.txt", "value.py"})
        self.assertEqual(self.git("show", "HEAD:new.txt"), "tool")
        self.assertEqual(self.git("status", "--porcelain"), "?? .factory-prompt.md\n?? .factory/")

    def test_gate_failure_is_fed_back_until_the_gate_passes(self):
        self.turn(call("write_file", path="tests/test_regression.py", content=REGRESSION),
                  finish("Added the regression test"))
        self.turn(call("write_file", path="value.py", content=FIXED),
                  finish("Fixed value()", unverified="None."))
        result = self.worker("--gate-rounds", "1")
        data = self.outcome(result, "completed")
        self.assertEqual(data["gate"], [{"run": 1, "passed": False, "failed": ["test"]},
                                        {"run": 2, "passed": True, "failed": []}])
        self.assertEqual((data["turns"], data["remaining_work"]), (2, ""))
        feedback = self.tool_results(1)[1]
        self.assertTrue(feedback.startswith("gate failed (run 1 of 2)\n"), feedback)
        for expected in ("- conflict-markers: PASS", "- test: FAIL", "## test failing tests",
                         "## test failure", "AssertionError: False is not true"):
            self.assertIn(expected, feedback)
        self.assertNotIn("Host toolchain", feedback)
        # The dispatcher's watchdog needs a live log while the harness waits on the gate.
        self.assertIn("native worker: gate still running", result.stdout)
        self.assertEqual(self.subjects(), [f"agent/{N}: {TITLE}"] * 2)
        handoff = self.handoff().read_text()
        self.assertTrue(dispatch._handoff_done(self.handoff()), handoff)
        self.assertIn("> Fixed value()", handoff)
        self.assertIn("- run 1: FAIL (test)\n- run 2: PASS", handoff)
        for line in self.git("log", "--format=%h %s", "origin/main..HEAD").splitlines():
            self.assertIn(f"- {line}", handoff)

    def test_exhausted_rounds_fail_verification(self):
        self.turn(call("write_file", path="tests/test_regression.py", content=REGRESSION),
                  finish("Added the regression test", unverified="value() is still wrong"))
        data = self.outcome(self.worker("--gate-rounds", "0"), "verification_failed")
        self.assertEqual(data["gate"], [{"run": 1, "passed": False, "failed": ["test"]}])
        self.assertEqual(data["remaining_work"], "value() is still wrong")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.git("show", "HEAD:tests/test_regression.py"), REGRESSION.strip())
        self.assertFalse(dispatch._handoff_done(self.handoff()))
        self.assertIn("## Unverified\nverification_failed\n", self.handoff().read_text())

    def test_dispatched_finish_runs_every_gate_check_but_the_suite(self):
        # Only the suite runs this module: no file the worker changes matches it.
        ran = self.root / "suite-ran"
        (self.repo / "tests/test_existing.py").write_text(
            EXISTING + f"        open({str(ran)!r}, 'w').close()\n")
        self.git("commit", "-qam", "mark suite runs")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.turn(call("write_file", path="tests/test_regression.py", content=REGRESSION),
                  call("commit", message="Reproduce the bug"))
        self.turn(call("write_file", path="value.py", content=FIXED),
                  call("commit", message="Fix the value"), call("check", name="test"),
                  finish("Fixed value()", repro_test=TEST_ID.replace("test_value", "test_other")))
        self.turn(finish("Fixed value()", repro_test=TEST_ID))
        with mock.patch.dict(self.git_env, FACTORY_DISPATCH_GATE="1"):  # as the dispatcher launches
            result = self.worker("--gate-rounds", "1")
        data = self.outcome(result, "completed")
        # A built-in gate check failed in the worker and one round repaired it.
        self.assertEqual(data["gate"], [])
        self.assertEqual(data["focused_checks"],
                         [{"run": 1, "passed": False, "failed": ["bug-repro"]},
                          {"run": 2, "passed": True, "failed": []}])
        checked, feedback = self.tool_results(2)[-2:]
        self.assertEqual(checked, "check test (every other check skipped)\n- focused-tests: PASS")
        self.assertTrue(feedback.startswith("focused checks failed (run 1 of 2)\n"), feedback)
        for expected in ("- bug-repro: FAIL", "## bug-repro failure", "- conflict-markers: PASS",
                         "no bug-ticket commit adds declared reproduction test", "- test: SKIP",
                         "- focused-tests: PASS"):
            self.assertIn(expected, feedback)
        report = (self.repo / ".factory" / f"gate-report-{N}.md").read_text()
        self.assertIn("- bug-repro-head: PASS", report)
        self.assertIn("- test: SKIP", report)
        self.assertFalse(ran.exists(), "the worker ran the suite")
        for line in ("gate run 1 of 2 (without the test suite)", "gate still running",
                     "focused tests: test_regression"):
            self.assertIn(f"native worker: {line}\n", result.stdout)
        self.assertIn("## Focused checks\n- run 1: FAIL (bug-repro)\n- run 2: PASS",
                      self.handoff().read_text())
        self.assertIn("never run it here", self.requests[0][2]["messages"][0]["content"])

    def test_dispatched_focused_tests_stop_at_the_check_timeout(self):
        self.config(GLOBS + "timeout = 3\n")  # the gate's per-check limit
        self.git("commit", "-qam", "three seconds a check")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        test = "import time, unittest\n\nclass Slow(unittest.TestCase):\n" \
               "    def test_slow(self):\n        time.sleep({})\n"
        self.turn(call("write_file", path="tests/test_slow.py", content=test.format(300)),
                  finish("Slow test"))
        self.turn(call("write_file", path="tests/test_slow.py", content=test.format(0)),
                  finish("Fast test"))
        with mock.patch.dict(self.git_env, FACTORY_DISPATCH_GATE="1"):
            # As a gate run, the three seconds do not count against the model's two.
            result = self.worker("--gate-rounds", "1", "--timeout", "2")
        data = self.outcome(result, "completed")
        self.assertEqual([run["failed"] for run in data["focused_checks"]], [["focused-tests"], []])
        feedback = self.tool_results(1)[-1]
        self.assertIn("## focused-tests failure", feedback)
        self.assertIn("check timed out after 3s", feedback)
        self.assertIn("native worker: focused tests still running\n", result.stdout)

    def test_dispatched_focused_tests_clean_up_tempdirs_on_timeout(self):
        self.config(GLOBS + "timeout = 3\n")
        tmp = self.root / "tmp"
        tmp.mkdir()
        test = (
            "import tempfile, time, unittest\n\nclass Slow(unittest.TestCase):\n"
            "    def test_slow(self):\n"
            "        with tempfile.TemporaryDirectory(prefix='factory-test-home-') as home:\n"
            "            print('created', home, flush=True)\n"
            "            time.sleep(300)\n"
        )
        self.turn(call("write_file", path="tests/test_slow.py", content=test),
                  call("check", name="test"))
        self.turn(call("blocked", detail="stop after the check"))
        with mock.patch.dict(self.git_env, FACTORY_DISPATCH_GATE="1", TMPDIR=str(tmp)):
            result = self.worker()
        self.outcome(result, "scope_conflict")
        feedback = self.tool_results(1)[-1]
        self.assertRegex(feedback, r"created .*/factory-test-home-\w+")
        self.assertIn("check timed out after 3s", feedback)
        self.assertEqual(list(tmp.iterdir()), [])

    def test_gate_time_does_not_count_against_the_timeout(self):
        slow = "import time, unittest\n\nclass Slow(unittest.TestCase):\n" \
               "    def test_slow(self):\n        time.sleep(3)\n"
        self.turn(call("write_file", path="tests/test_slow.py", content=slow), finish("Slow test"))
        self.outcome(self.worker("--timeout", "2"), "completed")

    def test_guarded_writes(self):
        # The globs are the base ref's: dropping them on the branch does not lift them.
        self.config("")
        self.git("commit", "-qam", "drop the globs")
        self.turn(
            call("write_file", path="locked/file", content="changed\n"),
            call("write_file", path="tests/test_existing.py",
                 content=EXISTING.replace("True", "False")),
            call("write_file", path="tests/test_existing.py", content=EXISTING + "\n# more\n"),
            call("write_file", path="tests/test_new.py", content="# new\n"),
            call("write_file", path=".git/hooks/pre-commit", content="#!/bin/sh\n"),
            call("write_file", path=f".factory/handoff-{N}.md", content="## Unverified\nnone\n"),
            call("write_file", path=".factory/plans/current/plan.md", content="plan\n"),
            call("write_file", path="../outside", content="escaped\n"),
        )
        self.turn(call("blocked", detail="stop here"))
        self.outcome(self.worker(), "scope_conflict")
        protected, add_only, appended, created, git_dir, handoff, plan, outside = self.tool_results(1)
        self.assertRegex(protected, "^tool error: locked/file .*protected_paths")
        self.assertRegex(add_only, "^tool error: tests/test_existing.py .*add_only_paths")
        self.assertEqual([appended, created, plan], ["written"] * 3)
        self.assertRegex(git_dir, "^tool error: .git/hooks/pre-commit ")
        self.assertRegex(handoff, f"^tool error: .factory/handoff-{N}.md ")
        self.assertEqual(outside, "tool error: path outside worktree")
        self.assertEqual((self.repo / "locked/file").read_text(), "locked\n")
        self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())
        self.assertFalse((self.root / "outside").exists())
        self.assertFalse(dispatch._handoff_done(self.handoff()))
        self.assertEqual((self.repo / ".factory/plans/current/plan.md").read_text(), "plan\n")
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD").splitlines(),
                         ["tests/test_existing.py", "tests/test_new.py"])

    def test_delete_file(self):
        self.turn(
            call("delete_file", path="README.md"),
            call("shell", command="echo back > README.md"),
            call("delete_file", path="locked/file"),
            call("delete_file", path="tests/test_existing.py"),
            call("write_file", path="tests/test_new.py", content="# new\n"),
            call("commit", message="Drop the readme"),
            call("delete_file", path="tests/test_new.py"),
            call("delete_file", path="missing.txt"),
            call("delete_file", path=".git/HEAD"),
        )
        self.turn(call("blocked", detail="stop here"))
        self.outcome(self.worker(), "scope_conflict")
        (deleted, _, protected, add_only, _, committed, created, missing,
         git_dir) = self.tool_results(1)
        self.assertEqual((deleted, created), ("deleted", "deleted"))
        self.assertRegex(protected, "^tool error: locked/file .*protected_paths")
        self.assertRegex(add_only, "^tool error: tests/test_existing.py .*add_only_paths")
        self.assertRegex(missing, "^tool error: missing.txt ")
        self.assertRegex(git_dir, "^tool error: .git/HEAD ")
        # The file the shell put back is removed again, and the model is told.
        self.assertTrue(committed.endswith(": README.md"), committed)
        self.assertEqual(self.subjects(), ["Drop the readme", f"agent/{N}: {TITLE}"])
        self.assertEqual(self.git("show", "--format=", "--name-status", "HEAD~1"),
                         "D\tREADME.md\nA\ttests/test_new.py")
        self.assertEqual(self.git("diff", "--name-status", "origin/main", "HEAD"), "D\tREADME.md")
        self.assertEqual(self.git("status", "--porcelain"), "?? .factory-prompt.md\n?? .factory/")

    def test_check_runs_one_configured_check(self):
        script = ("import pathlib, sys; sys.exit('lint: BAD in value.py' "
                  "if 'BAD' in pathlib.Path('value.py').read_text() else 0)")
        lint = json.dumps([sys.executable, "-c", script])
        self.config(GLOBS, f'[[gate.check]]\nname = "lint"\nrun = {lint}\n')
        self.git("commit", "-qam", "add a lint check")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.turn(
            call("shell", command="echo BAD >> value.py"),
            call("check", name="lint"),
            call("write_file", path="tests/test_regression.py", content=REGRESSION),
            call("write_file", path="value.py", content="BAD = 1\n" + FIXED),
            call("check", name="lint"),
            call("check", name="ruff"),
            call("edit", path="value.py", old="BAD = 1\n", new=""),
        )
        self.turn(finish("Fixed value()"))
        # No feedback rounds: a failed `check` must not use up the one gate run.
        result = self.worker("--gate-rounds", "0")
        data = self.outcome(result, "completed")
        self.assertEqual(data["gate"], [{"run": 1, "passed": True, "failed": []}])
        _, clean, _, _, failing, unknown, _ = self.tool_results(1)
        # Only tool-made changes are checked: the shell's edit is reverted first.
        self.assertIn("- lint: PASS", clean)
        self.assertTrue(clean.endswith(": value.py"), clean)
        # The uncommitted tool-written file is what the check sees; `test` did not run.
        for expected in ("- lint: FAIL", "## lint failure", "lint: BAD in value.py", "- test: SKIP"):
            self.assertIn(expected, failing)
        self.assertEqual(unknown,
                         "tool error: unknown check `ruff`; the configured checks are: test, lint")
        self.assertIn("native worker: check lint still running", result.stdout)
        self.assertEqual(self.subjects(), [f"agent/{N}: {TITLE}"])

    def test_ranged_read_numbers_lines_and_its_text_edits(self):
        lines = [f"line {number}\n" for number in range(1, 5001)]
        self.turn(
            call("write_file", path="long.txt", content="".join(lines)),
            read("long.txt", "2", "3"),
            read("long.txt"),
            read("long.txt", "4999"),
            read("long.txt", "5002"),
            read("long.txt", "3", "2"),
            read("long.txt", "one"),
            read("value.py"),
        )
        self.turn(call("blocked", detail="stop here"))
        self.worker()
        _, ranged, whole, tail, beyond, inverted, text, short = self.tool_results(1)
        self.assertEqual(
            ranged, "2\tline 2\n3\tline 3\n[shown: lines 2-3; the file has 5000 lines]")
        # Cut at the output limit on a line boundary; the trailer names the next line to ask for.
        body, _, trailer = whole.rpartition("\n")
        self.assertLessEqual(len(whole), 32_768)
        shown = body.splitlines()
        self.assertEqual(shown, [f"{number}\tline {number}" for number in range(1, len(shown) + 1)])
        self.assertEqual(trailer, f"[shown: lines 1-{len(shown)}; the file has 5000 lines]")
        self.assertTrue(
            tail.endswith("5000\tline 5000\n[shown: lines 4999-5000; the file has 5000 lines]"))
        self.assertEqual(beyond, "[shown: no lines; the file has 5000 lines]")
        self.assertTrue(inverted.startswith("tool error: "), inverted)
        self.assertTrue(text.startswith("tool error: "), text)
        self.assertEqual(short, "1\tdef value():\n2\t    return False\n")
        # What the model read, without the line prefix, is the file's text: an edit applies.
        old = "".join(line.partition("\t")[2] + "\n" for line in ranged.splitlines()[:2])
        self.replies[:] = [{"tool_calls": [call("edit", path="long.txt", old=old, new="two\n")]},
                           {"tool_calls": [call("blocked", detail="stop here")]}]
        self.outcome(self.worker(), "scope_conflict")
        self.assertEqual(self.tool_results(3), ["written"])
        self.assertEqual((self.repo / "long.txt").read_text(),
                         "".join([lines[0], "two\n", *lines[3:]]))

    def test_usage_and_session_are_what_the_dispatcher_and_score_read(self):
        write = call("write_file", path="value.py", content=FIXED)
        self.replies += [
            {"content": "Reading first.", "tool_calls": [read("value.py"), read("missing.py")],
             "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                       "prompt_tokens_details": {"cached_tokens": 60}}},
            {"tool_calls": [write]},  # an endpoint that reports no usage: nothing is invented
            {"tool_calls": [finish("Fixed value()")],
             "usage": {"prompt_tokens": 150, "completion_tokens": 5}},
        ]
        result = self.worker("--session-dir", str(self.root / "sessions"))
        data = self.outcome(result, "completed")
        counts = {"prompt_tokens": 250, "completion_tokens": 25, "cached_tokens": 60}
        self.assertEqual(data["usage"], {**counts, "responses": 2})
        logged, session, parsed = self.reported(result, "native")
        # With `usage` and `transcript` both declared the log's counts stand alone; the
        # session holds the same totals, so either source gives the dispatcher one answer.
        self.assertEqual(logged, {"model": "test-model", **counts, "cost": None})
        self.assertEqual(session, logged)
        self.assertEqual(parsed["prompt"], (self.repo / ".factory-prompt.md").read_text())
        self.assertEqual(parsed["final"], "Reading first.")
        self.assertEqual(
            [(row["name"], row["arguments"], row["is_error"]) for row in parsed["calls"]],
            [("read_file", {"path": "value.py", "start": "", "end": ""}, False),
             ("read_file", {"path": "missing.py", "start": "", "end": ""}, True),
             ("write_file", {"path": "value.py", "content": FIXED}, False),
             ("finish", {"summary": "Fixed value()", "unverified": "", "repro_test": ""}, False)])
        self.assertEqual(parsed["calls"][0]["result"], "1\tdef value():\n2\t    return False\n")
        self.assertTrue(all(isinstance(row["at"], str) for row in parsed["calls"]))
        self.assertRegex(result.stdout, r"(?m)^native worker: write_file \d+\.\ds ok$")
        self.assertRegex(result.stdout, r"(?m)^native worker: read_file \d+\.\ds error$")

    def test_identity_names_what_ran(self):
        prompt = self.repo / ".factory-prompt.md"
        sent = prompt.read_bytes()
        self.turn(call("blocked", detail="stop here"))
        first = self.outcome(self.worker("--max-turns", "5"), "scope_conflict")["identity"]
        prompt.write_text(prompt.read_text() + "And its callers.\n")
        self.turn(call("blocked", detail="stop here"))
        second = self.outcome(self.worker("--max-turns", "5"), "scope_conflict")["identity"]
        instructions = self.requests[0][2]["messages"][0]["content"].encode()
        self.assertEqual(first, {
            "factory": factory.__version__, "route": "chat", "model": "test-model",
            "endpoint": f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions",
            "tools": first["tools"], "limits": {"max_turns": 5, "timeout": 900, "gate_rounds": 2,
                                                "context_tokens": None},
            "instructions_sha256": hashlib.sha256(instructions).hexdigest(),
            "prompt_sha256": hashlib.sha256(sent).hexdigest(),
        })
        self.assertEqual(set(first["tools"]), TOOL_NAMES)
        self.assertEqual(second, {**first, "prompt_sha256": hashlib.sha256(
            sent + b"And its callers.\n").hexdigest()})

    def test_results_of_one_turn_are_cut_to_the_room_left(self):
        content = "".join(f"line {number}\n" for number in range(1, 2001))
        self.replies += [
            {"tool_calls": [call("write_file", path="long.txt", content=content),
                            read("long.txt"), read("value.py")],
             "usage": {"prompt_tokens": 500, "completion_tokens": 100}},
            {"tool_calls": [call("blocked", detail="stop here")]},
        ]
        data = self.outcome(self.worker("--context-tokens", "1000"), "scope_conflict")
        # The model is sent the cut results, so it can ask again for less.
        written, cut, later = self.tool_results(1)
        self.assertEqual(data["restarts"], 0)
        # Only what the model is shown is cut: the file was written whole.
        self.assertEqual(written, "written")
        self.assertEqual(self.git("show", "HEAD:long.txt"), content.strip())
        # The limit of 800 tokens less the 600 in use, at 3 characters a token.
        self.assertLessEqual(len(written) + len(cut), 600)
        shown, _, notice = cut.rpartition("\n")
        self.assertTrue(shown.startswith("1\tline 1\n2\tline 2\n"), shown[:40])
        self.assertRegex(notice, r"^\[cut to fit the context window: .*line range \(`read_file`\)"
                                 r".*narrower command\]$")
        # With no room left a further result is the notice alone.
        self.assertEqual(later, "\n" + notice)

    def test_context_restart_rebuilds_the_conversation_from_observed_state(self):
        script = ("import pathlib, sys; sys.exit('lint: BAD in value.py' "
                  "if 'BAD' in pathlib.Path('value.py').read_text() else 0)")
        lint = json.dumps([sys.executable, "-c", script])
        self.config(GLOBS, f'[[gate.check]]\nname = "lint"\nrun = {lint}\n')
        self.git("commit", "-qam", "add a lint check")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.replies += [
            {"content": "PLAN-WORDS", "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
             "tool_calls": [
                 call("write_file", path="tests/test_regression.py", content=REGRESSION),
                 call("commit", message="Reproduce the bug"),
                 finish("SUMMARY-WORDS", unverified="UNVERIFIED-WORDS"),
                 call("write_file", path="value.py", content="BAD = 1\n" + FIXED),
                 call("check", name="lint")]},
            {"content": "MORE-WORDS", "usage": {"prompt_tokens": 7100, "completion_tokens": 50},
             "tool_calls": [call("edit", path="value.py", old="BAD = 1\n", new=""),
                            read("value.py")]},
            {"usage": {"prompt_tokens": 1500, "completion_tokens": 50},
             "tool_calls": [finish("Fixed value()")]},
        ]
        result = self.worker("--context-tokens", "10000",
                             "--session-dir", str(self.root / "sessions"))
        data = self.outcome(result, "completed")
        # Not a new attempt: the turn count and the gate runs carry on, and so do the commits.
        self.assertEqual((data["restarts"], data["turns"]), (1, 3))
        self.assertEqual(data["gate"], [{"run": 1, "passed": False, "failed": ["test"]},
                                        {"run": 2, "passed": True, "failed": []}])
        self.assertEqual(self.subjects(), ["Reproduce the bug", f"agent/{N}: {TITLE}"])
        # The first turn's results were sent: the restart follows the response that reports
        # the window nearly full, and that response's own calls still run (its edit landed).
        self.assertEqual(len(self.tool_results(1)), 5)
        self.assertEqual(self.git("show", "HEAD:value.py"), FIXED.strip())
        self.assertIn("native worker: context restart 1 (7150 of 10000 tokens)\n", result.stdout)
        # The request after the restart: the instructions, the ticket and the state block.
        system, user = self.requests[2][2]["messages"]
        self.assertEqual(system, self.requests[0][2]["messages"][0])
        prompt = (self.repo / ".factory-prompt.md").read_text()
        self.assertTrue(user["content"].startswith(prompt))
        state = user["content"][len(prompt):].strip()
        for expected in ("dropped at the context limit",
                         self.git("log", "-1", "--format=%h %s", "HEAD~1"),
                         "not yet committed: value.py", "\t0\ttests/test_regression.py",
                         "Gate runs used: 1 of 3", "- lint: FAIL", "lint: BAD in value.py"):
            self.assertIn(expected, state)
        for said in ("PLAN-WORDS", "MORE-WORDS", "SUMMARY-WORDS", "UNVERIFIED-WORDS"):
            self.assertNotIn(said, user["content"])
        # A reader of the session sees where the conversation was rebuilt.
        self.assertEqual(self.session("user"), [prompt, state])

    def test_prompt_past_the_restart_point_stops_after_one_request(self):
        self.replies.append({"tool_calls": [read("value.py")],
                             "usage": {"prompt_tokens": 690, "completion_tokens": 20}})
        data = self.outcome(self.worker("--context-tokens", "1000"), "budget_exhausted")
        self.assertIn("710 of 1000 tokens", data["detail"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(data["identity"]["limits"]["context_tokens"], 1000)

    def test_reply_cut_at_the_output_limit_is_reported_to_the_model(self):
        # A local endpoint caps a reply (4096 tokens by default on the one tried live).
        self.replies.append({"content": "", "finish_reason": "length",
                             "usage": {"prompt_tokens": 100, "completion_tokens": 200}})
        self.turn(call("blocked", detail="stop here"))
        data = self.outcome(self.worker("--context-tokens", "1000"), "scope_conflict")
        self.assertEqual((data["turns"], data["usage"]["completion_tokens"]), (2, 200))
        first, second = (request[2] for request in self.requests)
        self.assertEqual(first["max_tokens"], 200)  # the fifth that requests leave free
        self.assertEqual([message["role"] for message in second["messages"]],
                         ["system", "user", "user"])
        self.assertIn("cut off at the output limit", second["messages"][-1]["content"])

    def test_reply_limit_stops_growing_with_the_window(self):
        self.turn(call("blocked", detail="stop here"))
        self.outcome(self.worker("--context-tokens", "262144"), "scope_conflict")
        self.assertEqual(self.requests[0][2]["max_tokens"], 8192)

    def test_without_a_context_size_reported_usage_changes_nothing(self):
        content = "x" * 20_000 + "\n"
        self.replies += [
            {"tool_calls": [call("write_file", path="long.txt", content=content),
                            read("long.txt"), read("long.txt")],
             "usage": {"prompt_tokens": 10**9, "completion_tokens": 1}},
            {"tool_calls": [call("blocked", detail="stop here")]},
        ]
        data = self.outcome(self.worker(), "scope_conflict")
        self.assertEqual(self.tool_results(1), ["written", "1\t" + content, "1\t" + content])
        self.assertEqual(data["restarts"], 0)

    def test_edit_needs_exactly_one_match(self):
        self.turn(
            call("edit", path="value.py", old="missing", new="x"),
            call("write_file", path="twice.txt", content="a a\n"),
            call("edit", path="twice.txt", old="a", new="b"),
            call("edit", path="value.py", old="False", new="True"),
        )
        self.turn(call("blocked", detail="stop here"))
        self.outcome(self.worker(), "scope_conflict")
        none, _, two, one = self.tool_results(1)
        self.assertIn("occurs 0 times", none)
        self.assertIn("occurs 2 times", two)
        self.assertEqual(one, "written")
        self.assertEqual(self.git("show", "HEAD:twice.txt"), "a a")
        self.assertEqual((self.repo / "value.py").read_text(), FIXED)

    def test_bare_reply_is_reminded_once_then_taken_as_finish(self):
        self.turn(call("write_file", path="value.py", content=FIXED))
        self.replies += [{"content": "I think that is all."}, {"content": "Fixed value()."}]
        data = self.outcome(self.worker(), "completed")
        self.assertEqual(data["turns"], 3)
        self.assertEqual(len(self.requests), 3)
        assistant, reminder = self.requests[2][2]["messages"][-2:]
        self.assertEqual(assistant["content"], "I think that is all.")
        self.assertEqual(reminder["role"], "user")
        self.assertIn("`finish`", reminder["content"])
        self.assertIn("`blocked`", reminder["content"])
        self.assertIn("> Fixed value().", self.handoff().read_text())
        self.assertEqual(self.git("show", "HEAD:value.py"), FIXED.strip())

    def test_limits_stop_with_written_files_committed(self):
        for options, command, detail in ((("--max-turns", "1"), "true", "turn limit"),
                                         (("--timeout", "1"), "sleep 30", "wall-clock limit")):
            with self.subTest(detail=detail):
                self.git("reset", "-q", "--hard", "origin/main")
                self.replies[:] = [{"tool_calls": [
                    call("write_file", path="value.py", content=FIXED),
                    call("shell", command=command)]}]
                result = self.worker(*options)
                data = self.outcome(result, "budget_exhausted")
                self.assertIn(detail, data["detail"])
                self.assertIn(detail, result.stderr)
                self.assertEqual(self.subjects(), [f"agent/{N}: {TITLE}"])
                self.assertEqual(self.git("show", "HEAD:value.py"), FIXED.strip())

    def test_shell_cannot_hide_its_files_or_block_the_revert(self):
        # Ignored before the run (a venv, a cache): not the shell's, so it stays.
        (self.repo / ".git" / "info" / "exclude").write_text("cache/\n")
        (self.repo / "cache").mkdir()
        (self.repo / "cache" / "kept").write_text("kept\n")
        outside = self.root / "outside"
        outside.mkdir()
        self.turn(
            call("write_file", path="value.py", content=FIXED),
            call("shell", command=(
                "printf '*\\n' > tests/.gitignore; echo hidden > tests/test_hidden.py; "
                "echo conftest.py >> .gitignore; echo hidden > conftest.py; echo new > cache/new; "
                f"chmod 000 value.py; rm -rf .factory; ln -s {outside} .factory")),
            call("commit", message="Fix the value"),
        )
        self.turn(finish("Fixed value()"))
        result = self.worker()
        data = json.loads((self.repo / ".factory" / f"result-{N}.json").read_text())
        self.assertEqual((data["disposition"], data["gate"]),
                         ("completed", [{"run": 1, "passed": True, "failed": []}]), result.stdout)
        self.assertEqual(self.git("show", "HEAD:value.py"), FIXED.strip())
        self.assertEqual(self.git("status", "--porcelain", "--ignored"),
                         "?? .factory-prompt.md\n?? .factory/\n!! cache/")
        self.assertEqual(sorted(path.name for path in (self.repo / "cache").iterdir()), ["kept"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_shell_made_venv_leaves_no_empty_directories(self):
        # `uv run` refuses a `.venv` that has its directories but none of its files.
        (self.repo / ".git" / "info" / "exclude").write_text("venv/\n")
        self.turn(
            call("write_file", path="value.py", content=FIXED),
            call("shell", command="mkdir -p venv/lib/site; echo made > venv/lib/site/module.py"),
            call("commit", message="Fix the value"),
        )
        self.turn(finish("Fixed value()"))
        self.outcome(self.worker(), "completed")
        self.assertFalse((self.repo / "venv").exists())

    def test_failures_before_and_at_the_endpoint(self):
        result = self.worker(sandbox="unavailable")
        data = self.outcome(result, "environment_failure")
        self.assertEqual(data["detail"], "no sandbox here")
        self.assertEqual(self.requests, [])
        self.assertFalse(dispatch._handoff_done(self.handoff()))
        result = self.worker()  # no scripted reply: the endpoint answers 503
        self.assertIn("503", self.outcome(result, "provider_failure")["detail"])
        self.assertIn("503", result.stderr)

    def test_probe_reports_whether_the_endpoint_answers(self):
        up = self.launch("--probe", "--model", "test-model")
        self.assertEqual((up.returncode, up.stderr), (0, ""))
        self.assertEqual(self.requests, [])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
        down = self.launch("--probe", "--model", "test-model", port=port)
        self.assertEqual(down.returncode, 1)
        self.assertRegex(down.stderr, r"^native worker probe: .*refused.*\n$")
        broken = self.launch("--probe", "--model", "test-model", "--cwd", str(self.repo),
                             sandbox="unavailable")
        self.assertEqual((broken.returncode, broken.stderr),
                         (1, "native worker probe: no sandbox here\n"))
        self.assertFalse((self.repo / ".factory" / f"result-{N}.json").exists())

    def test_prompt_must_name_the_ticket(self):
        (self.root / "prompt").write_text("edit the file\n")
        result = self.worker(prompt=str(self.root / "prompt"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("# Issue #<n>: <title>", result.stderr)
        self.assertEqual(self.requests, [])

    def test_bug_ticket_in_the_real_sandbox(self):
        try:
            native_sandbox.argv(self.repo)
        except native_sandbox.Unavailable as exc:
            self.skipTest(str(exc))
        self.turn(call("write_file", path="tests/test_regression.py", content=REGRESSION),
                  call("commit", message="Reproduce the bug"))
        self.turn(
            call("write_file", path="value.py", content=FIXED),
            call("shell", command="cat value.py; cat ../secret; echo cat=$?; echo x > stray.txt; "
                                  "git status --short; git commit -qam shell; echo commit=$?"),
            call("commit", message="Fix the value"),
        )
        self.turn(finish("Fixed value()", unverified="Not run on macOS.", repro_test=TEST_ID))
        data = self.outcome(self.worker(sandbox="real"), "completed")
        _, shell, committed = self.tool_results(2)[-3:]
        self.assertIn(FIXED, shell)
        self.assertIn("?? stray.txt", shell)
        self.assertNotIn(self.secret.read_text(), shell)
        self.assertNotIn("cat=0", shell)
        self.assertNotIn("commit=0", shell)
        self.assertTrue(committed.endswith(": stray.txt"), committed)
        self.assertEqual(self.subjects(), ["Reproduce the bug", "Fix the value"])
        self.assertEqual(data["gate"], [{"run": 1, "passed": True, "failed": []}])
        self.assertEqual(data["remaining_work"], "Not run on macOS.")
        handoff = self.handoff().read_text()
        self.assertEqual(dispatch._ticket_line(handoff, "Repro test"), TEST_ID)
        self.assertFalse(dispatch._handoff_done(self.handoff()), handoff)
        report = (self.repo / ".factory" / f"gate-report-{N}.md").read_text()
        self.assertIn("- bug-repro-head: PASS", report)


class CodexWorkerTest(WorkerTest):
    def setUp(self):
        super().setUp()
        claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "test-account"}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        self.token = f"fixture.{payload}.signature"
        self.helper = self.root / "omp"  # first on the worker's PATH
        self.helper.write_text(
            '#!/bin/sh\n[ "$*" = "token openai-codex" ] || exit 2\n'
            f"echo {self.token}\n"
        )
        self.helper.chmod(0o700)

    def codex(self, disposition: str, *options: str) -> subprocess.CompletedProcess:
        result = self.worker("--codex", *options, model="openai-codex/gpt-6.2-sol")
        self.outcome(result, disposition)
        written = "".join(path.read_text() for path in (self.repo / ".factory").iterdir()
                          if path.is_file())
        self.assertNotIn(self.token, result.stdout + result.stderr + written)
        return result

    def test_stream_and_continue_with_tool_results(self):
        items = [
            {"type": "reasoning", "encrypted_content": "opaque", "summary": []},
            {"type": "function_call", "call_id": "a", "id": "fc_1", "name": "write_file",
             "arguments": json.dumps({"path": "result", "content": "saved"})},
            {"type": "function_call", "call_id": "b", "id": "fc_2", "name": "read_file",
             "arguments": json.dumps({"path": "result", "start": "", "end": ""})},
        ]
        answer = {"type": "message", "role": "assistant",
                  "content": [{"type": "output_text", "text": "all done"}]}
        blocked = {"type": "function_call", "call_id": "c", "name": "blocked",
                   "arguments": json.dumps({"detail": "stop here"})}
        self.replies.extend([
            [{"type": "response.function_call_arguments.delta", "delta": '{"path":'},
             *({"type": "response.output_item.done", "item": item} for item in items),
             {"type": "response.completed", "response": {"status": "completed", "output": items}}],
            [{"type": "response.output_text.delta", "delta": "all "},
             {"type": "response.output_text.delta", "delta": "done"},
             {"type": "response.completed", "response": {"output": [answer]}}],
            [{"type": "response.completed", "response": {"output": [blocked]}}],
        ])
        result = self.codex("scope_conflict")
        self.assertIn("ok\nall done\nnative worker: blocked ", result.stdout)
        self.assertEqual((self.repo / "result").read_text(), "saved")
        prompt = (self.repo / ".factory-prompt.md").read_text()
        for path, headers, body in self.requests:
            self.assertEqual(path, "/backend-api/codex/responses")
            self.assertEqual(headers["Authorization"], f"Bearer {self.token}")
            self.assertEqual(headers["ChatGPT-Account-Id"], "test-account")
            self.assertEqual(body["model"], "gpt-6.2-sol")
            self.assertTrue(body["stream"])
            self.assertFalse(body["store"])
            self.assertEqual({tool["name"] for tool in body["tools"]}, TOOL_NAMES)
            self.assertIn("Do not run the gate or write the handoff", body["instructions"])
        # One key for the run, or the provider's prompt cache misses between turns.
        self.assertEqual(len({body["prompt_cache_key"] for _, _, body in self.requests}), 1)
        after_tools = [
            {"role": "user", "content": prompt}, *items,
            {"type": "function_call_output", "call_id": "a", "output": "written"},
            {"type": "function_call_output", "call_id": "b", "output": "1\tsaved"},
        ]
        self.assertEqual(self.requests[1][2]["input"], after_tools)
        # A bare answer is reminded on this route too, with the answer kept in the history.
        reminder = self.requests[2][2]["input"][len(after_tools):]
        self.assertEqual(reminder[0], answer)
        self.assertEqual(reminder[1]["role"], "user")
        self.assertIn("`finish`", reminder[1]["content"])

    def test_context_restart_resets_the_history(self):
        reasoning = {"type": "reasoning", "encrypted_content": "opaque-reasoning", "summary": []}

        def reply(used: int, *output: dict) -> list[dict]:
            return [{"type": "response.completed", "response": {
                "output": list(output), "usage": {"input_tokens": used, "output_tokens": 10}}}]

        self.replies += [
            reply(100, reasoning, item("a", "write_file", path="value.py", content=FIXED)),
            reply(750, reasoning, item("b", "read_file", path="value.py", start="", end="")),
            reply(120, item("c", "finish", summary="Fixed value()", unverified="", repro_test="")),
        ]
        result = self.codex("completed", "--context-tokens", "1000")
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["restarts"], 1)
        # No earlier item is resent, the encrypted reasoning least of all.
        (user,) = self.requests[2][2]["input"]
        self.assertEqual(user["role"], "user")
        self.assertTrue(user["content"].startswith((self.repo / ".factory-prompt.md").read_text()))
        self.assertIn("not yet committed: value.py", user["content"])
        self.assertNotIn("opaque-reasoning", json.dumps(self.requests[2][2]))
        self.assertEqual(self.git("show", "HEAD:value.py"), FIXED.strip())

    def test_usage_and_session_are_what_the_dispatcher_and_score_read(self):
        reasoning = {"type": "reasoning", "encrypted_content": "opaque-reasoning", "summary": []}
        done = item("b", "finish", summary="Fixed value()", unverified="", repro_test="")
        self.replies += [
            [{"type": "response.completed", "response": {
                "model": "gpt-6.2-sol",
                "output": [reasoning, item("a", "write_file", path="value.py", content=FIXED)],
                "usage": {"input_tokens": 100, "output_tokens": 20,
                          "input_tokens_details": {"cached_tokens": 60}}}}],
            [{"type": "response.completed", "response": {
                "output": [done], "usage": {"input_tokens": 150, "output_tokens": 5,
                                            "input_tokens_details": {"cached_tokens": 30}}}}],
        ]
        result = self.codex("completed", "--session-dir", str(self.root / "sessions"))
        data = json.loads(result.stdout.splitlines()[-1])
        counts = {"prompt_tokens": 250, "completion_tokens": 25, "cached_tokens": 90}
        self.assertEqual(data["usage"], {**counts, "responses": 2})
        self.assertEqual((data["identity"]["route"], data["identity"]["endpoint"]),
                         ("codex", "chatgpt.com"))
        logged, session, parsed = self.reported(result, "native-codex")
        self.assertEqual(logged, {"model": "gpt-6.2-sol", **counts, "cost": None})
        # The session names the provider, so the dispatcher reads `openai-codex/gpt-6.2-sol`.
        self.assertEqual(session, {**logged, "provider": "openai-codex"})
        self.assertEqual([(row["name"], row["is_error"], row["result"]) for row in parsed["calls"]],
                         [("write_file", False, "written"), ("finish", False, "")])
        written = next((self.root / "sessions").iterdir()).read_text()
        self.assertNotIn(self.token, written)
        self.assertNotIn("opaque-reasoning", written)

    def test_probe_checks_the_login_without_printing_the_token(self):
        up = self.launch("--probe", "--codex", "--model", "openai-codex/gpt-6.2-sol")
        self.assertEqual((up.returncode, up.stdout, up.stderr), (0, "", ""))
        self.helper.write_text(f"#!/bin/sh\necho {self.token} >&2\nexit 1\n")
        down = self.launch("--probe", "--codex", "--model", "openai-codex/gpt-6.2-sol")
        self.assertEqual(down.returncode, 1)
        self.assertRegex(down.stderr, dispatch.WORKER_AUTH_FAILURE)
        self.assertNotIn(self.token, down.stdout + down.stderr)
        self.assertEqual(self.requests, [])

    def test_unfinished_stream_never_executes_tools(self):
        call = {"type": "function_call", "call_id": "a", "name": "write_file",
                "arguments": json.dumps({"path": "result", "content": "premature"})}
        for ending in ([], [{"type": "response.failed"}], [{"type": "response.incomplete"}],
                       [{"type": "error"}]):
            with self.subTest(ending=ending):
                self.replies.append([{"type": "response.output_item.done", "item": call}, *ending])
                result = self.codex("provider_failure")
                self.assertIn("Codex stream", result.stderr)
                self.assertFalse((self.repo / "result").exists())

    def test_auth_failure_does_not_leak_or_fall_back(self):
        self.replies.append(401)
        result = self.codex("provider_failure")
        self.assertIn("authentication failed", result.stderr)
        self.helper.write_text(f"#!/bin/sh\necho {self.token} >&2\nexit 1\n")
        result = self.codex("provider_failure")
        self.assertIn("authentication failed", result.stderr)
        self.assertRegex(result.stdout.splitlines()[-1], dispatch.WORKER_AUTH_FAILURE)
        self.assertEqual(len(self.requests), 1)
