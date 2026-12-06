"""Worker idle detection follows bounded child work and ignored output (#1143)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch
from tests.test_factory import ROOT, git, make_repo


class WorkerIdleActivityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = make_repo(Path(self.tmp.name))
        (self.repo / ".gitignore").write_text(".factory/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore factory artifacts")
        self.artifacts = self.repo / ".factory"
        self.artifacts.mkdir()
        self.log = self.artifacts / "worker.log"
        self.handoff = self.artifacts / "handoff-7.md"
        self.sessions = self.artifacts / "transcripts" / "7"
        self.sessions.mkdir(parents=True)
        dispatch.configure(config.Config(
            root=self.repo, repo="acme/widgets", idle_timeout=0.005, exit_grace=60,
        ))
        self.enterContext(mock.patch.object(dispatch, "WATCH_POLL", 0.025))
        self.enterContext(mock.patch.dict(os.environ, {
            "PYTHONPATH": str(ROOT), "XDG_CONFIG_HOME": str(self.repo / "xdg"),
        }))

    def worker(self, script, *, deadline=float("inf"), session=False):
        cmd = [sys.executable, "-c", script]
        if session:
            cmd += ["--session-dir", str(self.sessions)]
        return dispatch.run_worker(cmd, self.repo, self.log, self.handoff, deadline, journal=False)

    def gate_script(self, *, duration=0.8, timeout=3):
        """The real gate timeout owns a silent check, in its own process session."""
        (self.repo / config.CONFIG_NAME).write_text(
            '[repo]\nslug = "acme/widgets"\n[gate]\ntimeout = ' + str(timeout)
            + '\n[[gate.check]]\nname = "slow"\nrun = '
            + json.dumps([sys.executable, "-c", f"import time; time.sleep({duration})"])
            + '\nexclusive = false\n'
        )
        git(self.repo, "add", config.CONFIG_NAME)
        git(self.repo, "commit", "-qm", "bounded check")
        command = [sys.executable, "-m", "factory", "gate", "--report", ".factory/gate-report-7.md"]
        return (
            "import subprocess\n"
            "with open('.factory/gate-output.log', 'w') as out:\n"
            f"    p = subprocess.run({command!r}, stdout=out, stderr=out)\n"
            "raise SystemExit(p.returncode)\n"
        )

    def test_long_silent_gate_is_not_idle_killed(self):
        code, fired = self.worker(self.gate_script())
        self.assertEqual((code, fired), (0, None), self.log.read_text())
        self.assertEqual(self.log.read_text(), "")
        self.assertIn("- slow: PASS", (self.artifacts / "gate-report-7.md").read_text())

    def test_gate_retains_its_own_timeout(self):
        code, fired = self.worker(self.gate_script(duration=2, timeout=1))
        self.assertEqual((code, fired), (1, None), self.log.read_text())
        self.assertIn("check timed out after 1", (self.artifacts / "gate-report-7.md").read_text())

    def test_silent_worker_is_idle_killed(self):
        started = time.monotonic()
        code, fired = self.worker("import time; time.sleep(60)")
        self.assertEqual((code, fired), (-signal.SIGTERM, "idle_timeout"))
        self.assertLess(time.monotonic() - started, 3)

    def test_output_growth_without_attempt_log_keeps_worker_alive(self):
        for path, session in ((self.sessions / "session.jsonl", True),
                              (self.artifacts / "gate-report-7.md", False)):
            with self.subTest(path=path):
                code, fired = self.worker(
                    "import pathlib, time\n"
                    f"p = pathlib.Path({str(path)!r})\n"
                    "for i in range(12):\n"
                    "    with p.open('a') as out: out.write('progress\\n')\n"
                    "    time.sleep(0.075)\n",
                    session=session,
                )
                self.assertEqual((code, fired), (0, None))
                self.assertEqual(self.log.read_text(), "")

    def test_finished_child_does_not_keep_hung_parent_alive(self):
        code, fired = self.worker(
            "import pathlib, sys, time\n"
            "from factory import gate, lifecycle\n"
            "with lifecycle.scope(pathlib.Path('.factory/events.jsonl'), 'gate-check'):\n"
            "    gate.timed([sys.executable, '-c', 'import time; time.sleep(0.6)'], timeout=2)\n"
            "open('.factory/check-finished', 'w').write('done')\n"
            "time.sleep(60)\n"
        )
        self.assertEqual((code, fired), (-signal.SIGTERM, "idle_timeout"))
        self.assertEqual((self.artifacts / "check-finished").read_text(), "done")

    def test_old_artifacts_and_unrelated_child_do_not_hide_hang(self):
        (self.sessions / "old.jsonl").write_text("old transcript\n")
        (self.artifacts / "gate-report-old.md").write_text("old report\n")
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as other:
            try:
                code, fired = self.worker("import time; time.sleep(60)", session=True)
                self.assertEqual((code, fired), (-signal.SIGTERM, "idle_timeout"))
            finally:
                other.terminate()
                other.wait()

    def test_ticket_budget_still_stops_active_gate(self):
        # Gate finishes shortly after the ticket expires; don't leak its separate check session.
        script = self.gate_script()
        code, fired = self.worker(script, deadline=time.monotonic() + 0.5)
        self.assertEqual((code, fired), (-signal.SIGTERM, "budget_min"))

    def test_idle_tool_child_does_not_hide_hung_worker(self):
        code, fired = self.worker(
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "time.sleep(60)\n"
        )
        self.assertEqual((code, fired), (-signal.SIGTERM, "idle_timeout"))

    def test_child_cpu_progress_keeps_worker_alive(self):
        dispatch.cfg.idle_timeout = 0.025  # ps CPU counters have whole-second precision on Linux.
        child = "import time; end = time.monotonic() + 2.5\nwhile time.monotonic() < end: pass"
        code, fired = self.worker(
            "import subprocess, sys\n"
            f"subprocess.run([sys.executable, '-c', {child!r}], check=True)\n"
        )
        self.assertEqual((code, fired), (0, None))

    def test_expired_or_wrong_identity_check_cannot_hide_hang(self):
        for invalid in ("expired", "wrong_identity"):
            with self.subTest(invalid=invalid):
                code, fired = self.worker(
                    "import json, pathlib, subprocess, sys, time\n"
                    "from factory import lifecycle\n"
                    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    "identity = lifecycle._identity(p.pid)\n"
                    + ("identity['start_ticks'] += 1\n" if invalid == "wrong_identity" else "")
                    + "where = pathlib.Path('.factory/active-checks'); where.mkdir(exist_ok=True)\n"
                    + f"deadline = time.monotonic() + {60 if invalid == 'wrong_identity' else -1}\n"
                    + "(where / (str(p.pid) + '.json')).write_text("
                    "json.dumps({'process': identity, 'deadline': deadline}))\n"
                    "time.sleep(60)\n"
                )
                self.assertEqual((code, fired), (-signal.SIGTERM, "idle_timeout"))

    def test_same_size_gate_report_writes_keep_worker_alive(self):
        code, fired = self.worker(
            "import pathlib, time\n"
            "p = pathlib.Path('.factory/gate-report-7.md')\n"
            "for i in range(12):\n"
            "    p.write_text('progress')\n"
            "    time.sleep(0.075)\n"
        )
        self.assertEqual((code, fired), (0, None))


if __name__ == "__main__":
    unittest.main()
