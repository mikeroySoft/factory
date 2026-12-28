"""The dispatcher runs the native worker through an ordinary label-selected profile.

Real `dispatch.worker_round`, worker subprocess, sandbox, git worktree and gate; only the
model endpoint and the ticket prompt's source (GitHub) are fake."""

import json
import os
import sys
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, native_sandbox
from tests import test_native_worker as native

N = native.N
setUpModule = native.setUpModule


class NativeDispatchTest(unittest.TestCase):
    git, turn = native.WorkerTest.git, native.WorkerTest.turn
    config = native.WorkerTest.config

    def setUp(self) -> None:
        native.WorkerTest.setUp(self)
        try:
            native_sandbox.argv(self.repo)
        except native_sandbox.Unavailable as exc:
            self.skipTest(str(exc))
        # The profile as the template documents it, in the host config, with only this
        # host's model and endpoint substituted.
        template = (native.ROOT / "factory" / "templates" / "factory.toml").read_text()
        block = template[template.index("# [defaults.workers.native]"):
                         template.index("# [defaults.workers.native-codex]")]
        text = "".join(line[2:] + "\n" for line in block.splitlines())
        documented = tomllib.loads(text)["defaults"]["workers"]["native"]
        self.version = documented["version"]
        command = documented["command"]
        self.assertEqual(command[0], "factory-native-worker")
        url = f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions"
        text = (text.replace(command[command.index("--model") + 1], "test-model")
                .replace(documented["env"]["FACTORY_LLM_URL"], url))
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
        self.wt = self.repo / ".factory" / f"wt-{N}"
        self.git("worktree", "add", "-q", str(self.wt), "-b", f"agent/{N}")
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": f"{script.parent}{os.pathsep}{os.environ['PATH']}", "no_proxy": "127.0.0.1",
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

    def test_blocked_is_an_ordinary_attempt_that_the_gate_passes(self):
        # Current behaviour, pinned for the open question of what `blocked` should cost: exit 1
        # with no commit is neither a launch failure nor a failed round. The dispatcher gates
        # the unchanged branch, which passes, so `process_ticket` goes on to its `no_change`
        # escalation (nothing over main, handoff present) without spending another attempt.
        self.turn(native.call("blocked", detail="needs a schema decision"))
        head, attempt = self.round()
        self.assertEqual(head, self.git("rev-parse", "origin/main"))
        self.gate.assert_called_once()
        self.assertEqual((attempt["worker_exit"], attempt["gate"]), (1, "PASS"))
        self.assertFalse(attempt["finished"])
        handoff = self.wt / ".factory" / f"handoff-{N}.md"
        self.assertIn("needs a schema decision", handoff.read_text())
        self.assertFalse(dispatch._handoff_done(handoff))
