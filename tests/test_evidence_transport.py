"""Consumer-visible regression checks for the Astra transport findings on C1.

Producer (the real `factory evidence` CLI via subprocess, controlled `gh`
fixture, no live credentials):
- a full 100-case page whose wire response approaches 1 MiB must still emit
  one ASCII JSON envelope of at most 500000 bytes plus one newline (the
  `RESPONSE_CAP` contract), retaining useful partial evidence and reporting
  a truthful null attention count / honest omission notice;
- a hung GitHub read (fixture sleeps and forks a marked descendant) must
  return a bounded `collection_timeout` partial and leave no live
  descendant processes behind;
- a direct SIGINT during the same hung read must unwind cleanly (bounded
  outcome, no live descendants), matching production Ctrl+C behavior.

The console extension's real `collect` path is exercised by
console/app/check-transport.ts (healthy read accepted, hung read
cancelled through an actual AbortSignal with no surviving descendants, and
a byte-bounded partial accepted instead of being discarded).

The byte-boundary assertions fail before the bounded transport fix and pass
after it; the hung-read and direct-SIGINT tests guard descendant reaping and
unwinding that the producer's finally block already covers on the baseline.

This class is standalone: no subclassing of `EvidenceCliTest` (discovery would
otherwise re-run its 19 tests); reusable helpers are bound from it narrowly.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from tests._process_wait import wait_for_child_exit

ROOT = Path(__file__).resolve().parents[1]
REPO = "example/evidence"
AT = "2026-01-02T03:04:05Z"
PREFIX = f"repos/{REPO}/"
# Transport contract: exactly one ASCII JSON object of at most 500000 bytes
# (evidence.py RESPONSE_CAP) plus one trailing newline on stdout.
RESPONSE_TOTAL = 500001

from factory import lifecycle, platform_identity

try:
    import test_evidence as _base
except ImportError:  # full-suite discovery imports tests as a package
    from tests import test_evidence as _base
try:
    from interrupts import LAUNCHER_MODES, deliverable_sigint, detached_launcher_sigint
except ImportError:  # full-suite discovery imports tests as a package
    from tests.interrupts import LAUNCHER_MODES, deliverable_sigint, detached_launcher_sigint

# The interrupted CLI must exit within this bound; a raw (helper-less) CLI under a
# hostile launcher must still be running after it.
UNDELIVERED_WINDOW = 15


def runner_sigint() -> tuple[object, bool]:
    return (signal.getsignal(signal.SIGINT),
            signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set()))

# Contract label shape: the ready-for-human marker plus 19 label slots, each
# exactly 50 chars ("中" * 48 + two-digit slot position). CJK labels carry the
# multibyte weight, so the 100-case page's ASCII-escaped wire form exceeds the
# 500000-byte envelope cap while the raw gh input stays under the 1 MiB bound.

# Controlled `gh` stand-in. `fork` spawns a marked descendant in the gh
# child's own session (the producer isolates each gh call in a new
# session), so surviving-marker checks prove the producer reaped its whole
# descent — the unhandled Ctrl+C / cancel regression surface.
GH = '''
import json, os, sys, time
from urllib.parse import parse_qsl, urlencode, urlsplit
args = sys.argv[1:]
endpoint = next((a for a in args if a.startswith("repos/") or a == "graphql"), "")
parts = urlsplit(endpoint)
query = dict(parse_qsl(parts.query))
with open(os.environ["EVIDENCE_CALLS"], "a") as stream:
    stream.write(json.dumps({"path": parts.path}) + "\\n")
with open(os.environ["EVIDENCE_RESPONSES"]) as stream:
    responses = json.load(stream)
key = parts.path + ("?" + urlencode(sorted(query.items())) if query else "")
response = responses.get(key, responses.get(parts.path))
if response is None:
    raise SystemExit(96)
if response.get("fork"):
    if os.fork() == 0:
        null = os.open(os.devnull, os.O_RDWR)
        os.dup2(null, 0)
        os.dup2(null, 1)
        os.dup2(null, 2)
        os.execvpe("python3", ["python3", "-c", "import time; time.sleep(120)", os.environ["EVIDENCE_FORK_MARKER"]], os.environ)
if response.get("sleep"):
    time.sleep(response["sleep"])
if "raw" in response:
    sys.stdout.write(response["raw"])
else:
    json.dump(response.get("json"), sys.stdout)
raise SystemExit(response.get("exit", 0))
'''

# A marked process and its exec'd marked descendant: proves the portable
# marker enumeration sees real descendants and that the kill reaches them.
FORK = '''
import os, sys, time
child = os.fork()
if child == 0:
    os.execv(sys.executable, [sys.executable, "-c", "import time; time.sleep(120)", sys.argv[1]])
print(child, flush=True)
time.sleep(120)
'''


def expected_labels(number: int) -> list[str]:
    return ["ready-for-human"] + ["中" * 48 + f"{p:02d}" for p in range(1, 20)]


def build_issue(number: int) -> dict:
    # A realistic GitHub issue: 20 labels at the 50-char API cap — 19 unique
    # CJK labels per issue at the GitHub cap, plus the ready-for-human marker.
    return {"number": number, "title": f"Case {number:03d} transport-boundary probe",
            "state": "open", "html_url": f"https://github.com/{REPO}/issues/{number}",
            "labels": [{"name": name} for name in expected_labels(number)],
            "created_at": AT, "updated_at": AT}


def build_issues(count: int) -> list[dict]:
    return [build_issue(n) for n in range(1, count + 1)]


class EvidenceTransportTest(unittest.TestCase):
    def setUp(self):
        context = patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""})
        context.start()
        self.addCleanup(context.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name).resolve()
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.tools = self.directory / "bin"
        self.tools.mkdir()
        for name in ("git", "python3"):
            (self.tools / name).symlink_to(shutil.which(name))
        self.responses_path = self.directory / "responses.json"
        self.calls_path = self.directory / "calls.jsonl"
        self.marker = uuid.uuid4().hex
        self.env = {**os.environ, "PYTHONPATH": str(ROOT),
                    "PYTHONDONTWRITEBYTECODE": "1", "PATH": str(self.tools),
                    "HOME": str(self.directory / "home"),
                    "XDG_CONFIG_HOME": str(self.directory / "host"),
                    "GH_CONFIG_DIR": str(self.directory / "gh"),
                    "GH_TOKEN": "", "GITHUB_TOKEN": "", lifecycle.CONTEXT_ENV: "",
                    "EVIDENCE_FORK_MARKER": self.marker,
                    "EVIDENCE_RESPONSES": str(self.responses_path),
                    "EVIDENCE_CALLS": str(self.calls_path)}
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)],
                       check=True, capture_output=True)
        (self.root / ".factory.toml").write_text(
            f'[repo]\nslug = "{REPO}"\n[gate]\nlock = "{self.root / "gpu.lock"}"\n')
        self.responses = {"graphql": {"json": {"data": {"repository": {"pullRequests": {
            "nodes": [], "pageInfo": {"hasNextPage": False},
        }}}}}}
        # Narrow bindings of reusable fixture helpers from the shared suite.
        for name in ("executable", "state", "error_codes", "assert_darwin_lock_gap_only"):
            setattr(self, name, getattr(_base.EvidenceCliTest, name).__get__(self, type(self)))
        self.executable("gh", GH)
        self.executable("systemctl", 'print("ActiveState=inactive\\nNextElapseUSecRealtime=0")\n')
        self.addCleanup(self.kill_marker_pids)

    def invoke(self, op="observe", *, code=0, timeout=45, **fields):
        self.responses_path.write_text(json.dumps(self.responses))
        before = self.state()
        payload = json.dumps({"schema_version": 1, "repository": REPO, "op": op, **fields}).encode()
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "factory.cli", "evidence", "--root", str(self.root)],
            cwd=self.root, env=self.env, input=payload, capture_output=True, timeout=timeout, check=False)
        self.elapsed = time.monotonic() - started
        self.raw = proc.stdout
        self.assertEqual(before, self.state(), "Evidence read changed the selected checkout")
        self.assertEqual(proc.returncode, code, (proc.stdout[:4000], proc.stderr.decode()))
        self.assertLess(len(proc.stdout), 1_048_576)
        data = json.loads(proc.stdout)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["ok"], code == 0)
        self.assertEqual(data["scope"], {"repository": REPO, "root": str(self.root)})
        for source in data["sources"]:
            self.assertTrue(all(isinstance(source[key], str) for key in ("id", "label", "text")))
        self.last = data
        return data

    def marker_pids(self) -> list[int]:
        """Live PIDs whose argv carries this run's unique marker (ours only).

        POSIX `ps -A`, not Linux-only /proc. The listing must include this test
        process, so a failed or empty enumeration never reads as "none left"."""
        ps = shutil.which("ps")
        self.assertIsNotNone(ps, "process enumeration (ps) is unavailable")
        listing = subprocess.run([ps, "-A", "-ww", "-o", "pid=", "-o", "args="],
                                 capture_output=True, check=True, timeout=10)
        listed, found = set(), []
        for line in listing.stdout.decode(errors="replace").splitlines():
            pid, _, command = line.strip().partition(" ")
            listed.add(int(pid))
            if self.marker in command:
                found.append(int(pid))
        self.assertIn(os.getpid(), listed, "process enumeration did not list this test process")
        return found

    def kill_marker_pids(self) -> None:
        # Self-owned processes identified by this run's unique marker only.
        for pid in self.marker_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def reap_process(self, proc: subprocess.Popen) -> None:
        # Cleanup: an assertion failure must not orphan the CLI it spawned.
        if proc.poll() is None:
            proc.kill()
        proc.wait()


    def test_complete_page_reports_known_attention_not_null(self):
        self.responses[PREFIX + "issues"] = {"json": build_issues(8)}
        (self.root / ".factory").mkdir()
        (self.root / ".factory" / "events.jsonl").touch()
        (self.root / ".factory" / "locks").mkdir()
        (self.root / ".factory" / "locks" / "merge.lock").touch()
        (self.root / "gpu.lock").touch()
        # Linux reads /proc/locks passively; on Darwin lock attribution is the only gap.
        code = 1 if platform_identity.darwin() else 0
        data = self.invoke("observe", code=code)
        self.assertEqual(data["coverage"]["status"], "partial" if code else "bounded")
        self.assertEqual(len(data["cases"]), 8)
        self.assertEqual(data["attention_count"], 8, "complete page must keep the grounded count")
        self.assertTrue(any(row["label"].startswith("Local runtime") for row in data["sources"]))
        self.assertLessEqual(len(self.raw), RESPONSE_TOTAL)
        first = data["cases"][0]
        self.assertEqual(first["number"], 8)
        self.assertEqual(first["stage"], "escalated")
        self.assertIn(expected_labels(8)[8], first["labels"])
        self.assertEqual(first["labels"], sorted(expected_labels(8)),
                         "labels must round-trip the full Unicode text unchanged")
        if code:
            self.assert_darwin_lock_gap_only(data)

    def test_marker_enumeration_sees_and_kills_a_real_process_and_descendant(self):
        proc = subprocess.Popen([sys.executable, "-c", FORK, self.marker], stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        self.addCleanup(self.reap_process, proc)
        self.addCleanup(proc.stdout.close)
        child = int(proc.stdout.readline())
        expected = sorted((proc.pid, child))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and sorted(self.marker_pids()) != expected:
            time.sleep(0.05)
        self.assertEqual(sorted(self.marker_pids()), expected, "process and descendant must both be visible")
        self.kill_marker_pids()
        self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.marker_pids():
            time.sleep(0.05)
        self.assertEqual(self.marker_pids(), [], "the killed descendant is still live")

    def test_marker_discovery_and_cleanup_without_proc(self):
        listdir = os.listdir

        def without_proc(path="."):
            if os.fsdecode(path).rstrip("/") == "/proc":
                raise FileNotFoundError("/proc is unavailable")
            return listdir(path)

        with patch.object(os, "listdir", side_effect=without_proc):
            self.test_marker_enumeration_sees_and_kills_a_real_process_and_descendant()

    def test_marker_enumeration_fails_instead_of_reporting_no_processes(self):
        empty = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with patch.object(subprocess, "run", return_value=empty), self.assertRaises(AssertionError):
            self.marker_pids()
        with patch.object(shutil, "which", return_value=None), self.assertRaises(AssertionError):
            self.marker_pids()

    def test_hung_read_kills_every_descendant_without_false_success(self):
        self.responses[PREFIX + "issues"] = {"json": [], "sleep": 60, "fork": True}
        data = self.invoke("observe", code=1)
        self.assertLess(self.elapsed, 30, "one hung read must stay within the command bound")
        self.assertIn("collection_timeout", self.error_codes(data))
        self.assertEqual(data["coverage"]["status"], "partial")
        self.assertTrue(any(row["label"].startswith("Local runtime") for row in data["sources"]),
                        "independent local evidence must survive the hung read")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.marker_pids():
            time.sleep(0.2)
        self.assertEqual(self.marker_pids(), [], "hung GitHub read left live descendant processes")

    def test_byte_bounded_partial_preserves_useful_evidence(self):
        issues = build_issues(100)
        self.responses[PREFIX + "issues"] = {"json": issues}
        # The multilingual wire input sits within the per-read 1 MiB bound; the
        # ASCII-escaped producer output alone must exceed the 500000-byte cap.
        self.assertLess(len(json.dumps(self.responses).encode()), 1_048_576)
        self.assertGreater(len(json.dumps(issues, ensure_ascii=True, separators=(",", ":"))), 500_000,
                           "the ASCII-escaped page alone must exceed the response cap")
        data = self.invoke("observe", code=1)
        # Each retained source is byte-bounded (20k), not char-bounded: a
        # char-vs-byte bug in the producer would clip this boundary case.
        for source in data["sources"]:
            self.assertLessEqual(len(source["text"].encode("utf-8")), 20_000,
                                 source["label"])
        # ... but the emitted envelope stays at or under the contract cap.
        self.assertLessEqual(len(self.raw), RESPONSE_TOTAL)
        self.assertEqual(data["coverage"]["status"], "partial")
        self.assertIsNone(data["attention_count"], "reduced case coverage must not report a grounded count")
        count_errors = [error for error in data["errors"]
                        if error["scope"] == "attention_count"]
        self.assertEqual({error["code"] for error in count_errors}, {"issues_incomplete"})
        self.assertIn("output_truncated", self.error_codes(data))
        source_ids = {source["id"] for source in data["sources"]}
        self.assertTrue(all(error["source"] in source_ids for error in count_errors))
        self.assertTrue(any(notice.startswith("Attention count unavailable:")
                            for notice in data["coverage"]["notices"]))
        self.assertTrue(any(row["label"].startswith("Local runtime") for row in data["sources"]),
                        "the local runtime source must survive byte trimming")
        self.assertLess(len(data["cases"]), 100, "case clipping must be visible and honest")
        if data["cases"]:
            self.assertEqual(data["cases"][0]["number"], 100, "trimming keeps the newest cases")

    def spawn_hung_cli(self, *, deliverable: bool = True) -> subprocess.Popen:
        """Start the evidence CLI on a hung, forking issues read and wait until
        both the read and its marker descendant are live (pre-interrupt controls).

        The CLI inherits SIGINT from this runner: a blocked or ignored SIGINT here
        would stay so in the CLI and its read loop, so only the spawn is made
        deliverable. ``deliverable=False`` is the raw negative control."""
        self.responses[PREFIX + "issues"] = {"json": [], "sleep": 60, "fork": True}
        self.responses_path.write_text(json.dumps(self.responses))
        payload = json.dumps({"schema_version": 1, "repository": REPO, "op": "observe"}).encode()
        with deliverable_sigint() if deliverable else contextlib.nullcontext():
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "factory.cli", "evidence", "--root", str(self.root)],
                cwd=self.root, env=self.env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.reap_process, proc)
        proc.stdin.write(payload)  # far under the pipe buffer; the child closes on EOF
        proc.stdin.close()
        served = False
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not served:
            if self.calls_path.exists():
                served = "issues" in self.calls_path.read_text()
            if not served:
                time.sleep(0.05)
        self.assertTrue(served, "the hung fixture was reached before interrupt")
        descended = False
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not descended:
            descended = bool(self.marker_pids())
            if not descended:
                time.sleep(0.05)
        self.assertTrue(descended, "marker descendant was not visible before interrupt; coverage gap")
        return proc

    def test_direct_cli_sigint_unwounds_without_orphans(self):
        """Ctrl+C during a hung read: the producer already unwinds through its
        per-read finally block on the baseline; this guards that path for no
        published envelope, prompt signal exit (-2 unhandled, 130 handled), and
        no orphaned marker descendant in the gh descent."""
        proc = self.spawn_hung_cli()
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=UNDELIVERED_WINDOW)
        except subprocess.TimeoutExpired:
            self.fail(f"the CLI did not exit within {UNDELIVERED_WINDOW}s after SIGINT")
        self.assertEqual(proc.stdout.read(), b"", "a cancelled read must not publish an envelope")
        proc.stdout.close()
        proc.stderr.close()
        self.assertIn(proc.returncode, (-2, 130), "interrupt exits the CLI promptly (signum 130 once handled, -2 on an unhandled one)")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.marker_pids():
            time.sleep(0.2)
        self.assertEqual(self.marker_pids(), [], "direct SIGINT left live descendant processes")

    def test_direct_cli_sigint_exits_under_detached_launcher_sigint(self):
        # A detached launcher can hand the suite SIGINT ignored and blocked; the
        # CLI must still receive the test's SIGINT instead of waiting out its read.
        self.enterContext(detached_launcher_sigint())
        self.test_direct_cli_sigint_unwounds_without_orphans()

    def test_direct_cli_sigint_exits_under_blocked_only_launcher_sigint(self):
        self.enterContext(detached_launcher_sigint("blocked"))
        self.test_direct_cli_sigint_unwounds_without_orphans()

    def test_direct_cli_sigint_exits_under_ignored_only_launcher_sigint(self):
        self.enterContext(detached_launcher_sigint("ignored"))
        self.test_direct_cli_sigint_unwounds_without_orphans()

    def test_deliverable_sigint_covers_only_the_cli_spawn(self):
        for mode in LAUNCHER_MODES:
            with self.subTest(mode), detached_launcher_sigint(mode):
                hostile = runner_sigint()
                with patch.object(subprocess, "Popen", side_effect=OSError("spawn refused")), \
                        self.assertRaisesRegex(OSError, "spawn refused"):
                    self.spawn_hung_cli()
                self.assertEqual(runner_sigint(), hostile)

    def assert_raw_interrupt_is_not_delivered(self, mode: str) -> None:
        # Negative control: the same hung CLI, spawned without the helper under
        # the hostile launcher, never sees the real SIGINT and keeps reading.
        with detached_launcher_sigint(mode):
            raw = self.spawn_hung_cli(deliverable=False)
        raw.send_signal(signal.SIGINT)
        with self.assertRaises(subprocess.TimeoutExpired,
                               msg=f"raw CLI exited after SIGINT under {mode} launcher; control is void"):
            raw.wait(timeout=UNDELIVERED_WINDOW)
        self.assertIsNone(raw.poll(), "raw CLI must still be alive after the undelivered SIGINT")
        self.assertIsNone(raw.returncode)
        self.assertTrue(self.marker_pids(), "the raw CLI's hung read must still be live")

    def test_raw_interrupt_is_not_delivered_under_detached_launcher_sigint(self):
        self.assert_raw_interrupt_is_not_delivered("both")

    def test_raw_interrupt_is_not_delivered_under_blocked_only_launcher_sigint(self):
        self.assert_raw_interrupt_is_not_delivered("blocked")

    def test_raw_cli_overrides_an_inherited_ignored_sigint(self):
        # No ignored-only negative control exists for this CLI: evidence.main()
        # installs its own SIGINT handler, which replaces an inherited SIG_IGN
        # (only a blocked mask survives that). Pin that fact, so the blocked and
        # both controls above stay the ones that prove the helper is needed here.
        with detached_launcher_sigint("ignored"):
            raw = self.spawn_hung_cli(deliverable=False)
        raw.send_signal(signal.SIGINT)
        try:
            raw.wait(timeout=UNDELIVERED_WINDOW)
        except subprocess.TimeoutExpired:
            self.fail(f"the raw CLI did not exit within {UNDELIVERED_WINDOW}s after SIGINT")
        self.assertEqual(raw.stdout.read(), b"", "a cancelled read must not publish an envelope")
        raw.stdout.close()
        raw.stderr.close()
        self.assertEqual(raw.returncode, 130, "the CLI's own handler, not SIG_IGN, met the SIGINT")


class ClippedLogCleanupTest(unittest.TestCase):
    def test_exited_group_leader_does_not_discard_log_prefix(self):
        from factory import evidence

        killpg = os.killpg
        denied = set()

        def kill_group(pid, sig):
            if pid not in denied:
                # Reproduce Darwin's EPERM for a group with an unreaped zombie.
                wait_for_child_exit(pid)
                denied.add(pid)
                raise PermissionError
            killpg(pid, sig)

        command = [sys.executable, "-c", "print('x' * 32)"]
        with (
            subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True) as child,
            patch.object(evidence.subprocess, "Popen", return_value=child),
            patch.object(evidence.briefing, "SOURCE_CAP", 16),
            patch.object(evidence.os, "killpg", side_effect=kill_group),
        ):
            text, truncated = evidence._github_read(
                command, "fixture", time.monotonic() + 20, text=True,
            )
        self.assertEqual((text, truncated), ("x" * 16, True))

    def test_exiting_group_leader_does_not_discard_log_prefix(self):
        from factory import evidence

        killpg = os.killpg
        denied = set()

        def kill_group(pid, sig):
            if pid not in denied:
                # On Darwin the leader can be unsignalable before it is waitable.
                denied.add(pid)
                raise PermissionError
            killpg(pid, sig)

        command = [sys.executable, "-c", "import sys; print('x' * 32, flush=True); sys.stdin.read()"]
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        ) as child:
            wait = child.wait

            def finish_exit(timeout=None):
                child.stdin.close()
                return wait(timeout)

            with (
                patch.object(child, "wait", side_effect=finish_exit),
                patch.object(evidence.subprocess, "Popen", return_value=child),
                patch.object(evidence.briefing, "SOURCE_CAP", 16),
                patch.object(evidence.os, "killpg", side_effect=kill_group),
            ):
                text, truncated = evidence._github_read(
                    command, "fixture", time.monotonic() + 20, text=True,
                )
        self.assertEqual((text, truncated), ("x" * 16, True))

    def test_permission_denied_cleanup_stays_within_read_deadline(self):
        from factory import evidence

        command = [sys.executable, "-c", "print('x' * 32)"]
        for remaining in (0.25, -0.25):
            with (
                self.subTest(remaining=remaining),
                subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True) as child,
                patch.object(evidence, "time") as clock,
                patch.object(evidence.subprocess, "Popen", return_value=child),
                patch.object(evidence.briefing, "SOURCE_CAP", 16),
            ):
                clock.monotonic.return_value = 100
                deadline = 120
                denied = PermissionError()

                def kill_group(pid, sig, *, now=deadline - remaining, error=denied):
                    clock.monotonic.return_value = now
                    raise error

                with (
                    patch.object(evidence.os, "killpg", side_effect=kill_group),
                    patch.object(child, "wait", side_effect=subprocess.TimeoutExpired(command, 0)) as wait,
                    self.assertRaises(PermissionError) as raised,
                ):
                    evidence._github_read(command, "fixture", deadline, text=True)

                self.assertIs(raised.exception, denied)
                wait.assert_called_once()
                timeout = wait.call_args.kwargs["timeout"]
                if remaining > 0:
                    self.assertEqual(timeout, remaining)
                else:
                    self.assertLessEqual(timeout, 0)


if __name__ == "__main__":
    unittest.main()