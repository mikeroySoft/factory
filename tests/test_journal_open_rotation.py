import gzip
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import lifecycle


class OpenJournalRotationTest(unittest.TestCase):
    def test_open_only_journal_does_not_repeat_rotation_or_shift_archives(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ), mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            archive = path.with_name(path.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(b'{"event":"record","n":1}\n')
            original = archive.read_bytes()
            execution = lifecycle.Execution(path, "worker")
            execution.emit("enter", padding="x" * 5000)
            # The hypothesis: all open lifecycle evidence remains in the live inode.
            self.assertGreater(path.stat().st_size, lifecycle.MAX_BYTES)
            self.assertEqual(json.loads(path.read_text())["execution_id"], execution.execution_id)
            with mock.patch.object(lifecycle, "_rotate", wraps=lifecycle._rotate) as rotate:
                for _ in range(3):
                    execution.emit("child_exit")
                self.assertEqual(rotate.call_count, 0)
            self.assertEqual(archive.read_bytes(), original)
            self.assertFalse(path.with_name(path.name + ".2.gz").exists())
            self.assertEqual(len(lifecycle.read_events(path)), 5)

    def test_empty_rotations_preserve_seeded_closed_history_at_small_retention(self):
        for retention in (1, 2):
            with self.subTest(retention=retention), tempfile.TemporaryDirectory() as tmp, \
                 mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                 mock.patch.object(lifecycle, "MAX_BYTES", 4096), \
                 mock.patch.object(lifecycle, "RETENTION", retention):
                path = Path(tmp) / "events.jsonl"
                finished = lifecycle.Execution(path, "finished")
                seeded = [finished.emit("enter"), finished.emit("exit")]
                archive = path.with_name(path.name + ".1.gz")
                with gzip.open(archive, "wt") as handle:
                    for row in seeded:
                        handle.write(json.dumps(row) + "\n")
                path.write_bytes(b"")
                original = archive.read_bytes()

                execution = lifecycle.Execution(path, "worker")
                for index in range(4):
                    # Each append exceeds the checkpoint's growth budget, but none
                    # of this execution's rows can be archived before its exit.
                    execution.emit("enter" if index == 0 else "result", padding="x" * 5000)
                    self.assertGreater(path.stat().st_size, lifecycle.MAX_BYTES)
                    self.assertEqual(archive.read_bytes(), original)
                    self.assertEqual(list(Path(tmp).glob("events.jsonl.*.gz")), [archive])
                    with gzip.open(archive, "rt") as handle:
                        self.assertEqual([json.loads(line) for line in handle], seeded)
                    self.assertEqual(
                        [row for row in lifecycle.read_events(path)
                         if row["execution_id"] == finished.execution_id],
                        seeded,
                    )

    def test_growth_budget_rotates_again_and_preserves_open_history(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ), mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            execution = lifecycle.Execution(path, "worker")
            execution.emit("enter", padding="x" * 5000)
            execution.emit("result", padding="y" * 5000)
            self.assertFalse(path.with_name(path.name + ".1.gz").exists())
            execution.emit("exit", padding="z" * 5000)
            self.assertEqual(path.stat().st_size, 0)
            self.assertEqual(
                [row["kind"] for row in lifecycle.read_events(path)],
                ["enter", "result", "exit"],
            )

    def test_committed_lazy_scope_and_child_both_record_exit(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ):
            path = Path(tmp) / "events.jsonl"
            with lifecycle.scope(path, "triage", lazy=True) as parent:
                with lifecycle.scope(path, "child") as child:
                    child.emit("result")
                parent.emit("child_exit")
            rows = lifecycle.read_events(path)
            for execution in (parent, child):
                kinds = [row["kind"] for row in rows
                         if row["execution_id"] == execution.execution_id]
                self.assertEqual(kinds[0], "enter")
                self.assertEqual(kinds[-1], "exit")

    def test_rotation_explains_no_exit_in_live_journal(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {lifecycle.CONTEXT_ENV: ""}
        ), mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            with lifecycle.scope(path, "finished") as finished:
                finished.emit("result")
            unfinished = lifecycle.Execution(path, "unfinished")
            unfinished.emit("enter", padding="x" * 5000)
            live = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual({row["execution_id"] for row in live}, {unfinished.execution_id})
            self.assertNotIn("exit", [row["kind"] for row in live])
            archived = [row for row in lifecycle.read_events(path)
                        if row["execution_id"] == finished.execution_id]
            self.assertEqual([row["kind"] for row in archived], ["enter", "result", "exit"])


class DispatchJournalReconciliationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / ".factory" / "events.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))

    def run_python(self, code, *args):
        # Bound lock/recursion regressions without leaving a stuck writer in the suite.
        result = subprocess.run(
            ["uv", "run", "--frozen", "python", "-c", code, str(self.root), *map(str, args)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def seed_dead_executions(self, count=1, padding=0):
        return json.loads(self.run_python("""
import json
import sys
from pathlib import Path
from factory import lifecycle

path = Path(sys.argv[1]) / ".factory" / "events.jsonl"
executions = []
for _ in range(int(sys.argv[2])):
    execution = lifecycle.Execution(path, "dead-worker")
    execution.emit("enter", padding="x" * int(sys.argv[3]))
    executions.append(execution.execution_id)
print(json.dumps(executions))
""", count, padding))

    def dispatch_pass(self, *args, max_bytes=64 * 1024 * 1024):
        self.run_python("""
import sys
from pathlib import Path
from unittest import mock
from factory import config, dispatch, learn, lifecycle, manage, results

cfg = config.Config(root=Path(sys.argv[1]), repo="local/journal")
lifecycle.MAX_BYTES = int(sys.argv[2])
lifecycle.RETENTION = 2
with (
    mock.patch.object(config, "load", return_value=cfg),
    mock.patch.object(config, "engine_commit", return_value=None),
    mock.patch.object(config, "engine_target", return_value=None),
    mock.patch.object(dispatch, "pin_root", return_value=[]),
    mock.patch.object(dispatch, "_sweep_stale_factory_tempdirs"),
    mock.patch.object(dispatch, "github_preflight", return_value=None),
    mock.patch.object(dispatch, "worker_health_pass"),
    mock.patch.object(dispatch, "land_pass"),
    mock.patch.object(dispatch, "review_intake_pass"),
    mock.patch.object(dispatch, "ticket_pass"),
    mock.patch.object(manage, "manage_pass"),
    mock.patch.object(learn, "learn_pass"),
    mock.patch.object(results, "prune", return_value={"status": "complete"}),
):
    assert dispatch.main(sys.argv[3:]) == 0
""", max_bytes, *args)

    def test_dispatch_reconciles_dead_pid_and_prior_boot_without_deadlock(self):
        dead_id, = self.seed_dead_executions()
        previous_boot = lifecycle.Execution(self.path, "previous-boot")
        previous_boot.process["boot_id"] = "previous-boot"
        previous_boot.emit("enter")
        previous_boot.env()  # Even a pending launch cannot survive a proven reboot.
        expected = {dead_id, previous_boot.execution_id}

        self.dispatch_pass()
        rows = lifecycle.read_events(self.path)
        self.assertEqual({row["execution_id"] for row in rows}, expected)
        exits = [row for row in rows if row["kind"] == "exit"]
        self.assertEqual({row["execution_id"] for row in exits}, expected)
        for row in exits:
            self.assertEqual(row["outcome"], "interrupted")
            self.assertTrue(row["reconciled"])
            self.assertEqual(row["evidence"]["process"], "dead")
            self.assertEqual(
                row["sequence"],
                max(event["sequence"] for event in rows
                    if event["execution_id"] == row["execution_id"] and event["kind"] != "exit") + 1,
            )
        self.dispatch_pass()
        self.assertEqual(lifecycle.read_events(self.path), rows)

    def test_dispatch_archives_oversized_journal_of_only_dead_open_executions(self):
        expected = set(self.seed_dead_executions(count=2, padding=5000))
        self.assertGreater(self.path.stat().st_size, 4096)
        self.assertEqual(
            {json.loads(line)["kind"] for line in self.path.read_text().splitlines()},
            {"enter"},
        )

        self.dispatch_pass(max_bytes=4096)
        self.assertEqual(self.path.read_bytes(), b"")
        archives = sorted(self.path.parent.glob("events.jsonl.*.gz"))
        self.assertTrue(archives)
        archived = []
        for archive in archives:
            with gzip.open(archive, "rt") as handle:
                batch = [json.loads(line) for line in handle]
            self.assertTrue(batch)
            archived.extend(batch)
        self.assertEqual({row["execution_id"] for row in archived}, expected)
        for execution_id in expected:
            history = sorted(
                (row for row in archived if row["execution_id"] == execution_id),
                key=lambda row: row["sequence"],
            )
            self.assertEqual([row["kind"] for row in history], ["enter", "exit"])
            self.assertTrue(history[-1]["reconciled"])
            self.assertEqual(history[-1]["outcome"], "interrupted")
        before = lifecycle.read_events(self.path)
        self.dispatch_pass(max_bytes=4096)
        self.assertEqual(lifecycle.read_events(self.path), before)
        self.assertEqual(self.path.read_bytes(), b"")

    def test_land_only_reconciles_without_manufacturing_dispatcher_activity(self):
        dead_id, = self.seed_dead_executions()
        self.dispatch_pass("--land-only")
        rows = lifecycle.read_events(self.path)
        self.assertEqual({row["execution_id"] for row in rows}, {dead_id})
        self.assertEqual([row["kind"] for row in rows], ["enter", "exit"])
        self.assertEqual(rows[-1]["outcome"], "interrupted")

    def test_dispatch_leaves_live_and_unprovable_executions_open(self):
        alive = lifecycle.Execution(self.path, "alive")
        alive.emit("enter")
        unknown = lifecycle.Execution(self.path, "unknown")
        unknown.process = None
        unknown.emit("enter")
        before = self.path.read_bytes()
        self.dispatch_pass()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(
            {state["execution_id"]: state["state"] for state in lifecycle.observe(self.path)},
            {alive.execution_id: "active", unknown.execution_id: "unknown"},
        )

    def test_dry_runs_do_not_reconcile_or_rotate_stale_history(self):
        self.seed_dead_executions(padding=5000)
        archive = self.path.with_name(self.path.name + ".1.gz")
        with gzip.open(archive, "wt") as handle:
            handle.write('{"event":"record","n":1}\n')
        before = {path.name: path.read_bytes() for path in self.path.parent.iterdir()}
        for args in (("--dry-run",), ("--dry-run", "--land-only")):
            with self.subTest(args=args):
                self.dispatch_pass(*args, max_bytes=4096)
                self.assertEqual(
                    {path.name: path.read_bytes() for path in self.path.parent.iterdir()
                     if path.is_file()},
                    before,
                )

    def test_idle_startup_does_not_create_reconciliation_or_dispatcher_rows(self):
        self.dispatch_pass("--dry-run")
        self.assertFalse(self.path.exists())
        self.dispatch_pass("--land-only")
        self.assertFalse(self.path.exists())
        self.dispatch_pass()
        self.assertEqual(lifecycle.read_events(self.path), [])

