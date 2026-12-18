import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import lifecycle


def _jsonl(*rows):
    return b"".join(
        (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        for row in rows
    )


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
            archive = path.with_name(path.name + ".1.gz")
            with mock.patch.object(lifecycle, "_rotate", wraps=lifecycle._rotate) as rotate:
                execution.emit("enter", padding="x" * 5000)
                self.assertEqual(rotate.call_count, 1)
                execution.emit("result", padding="y" * 5000)
                self.assertEqual(rotate.call_count, 2)
                self.assertFalse(archive.exists())
                execution.emit("exit", padding="z" * 5000)
                self.assertEqual(rotate.call_count, 3)
            self.assertEqual(list(path.parent.glob("events.jsonl.*.gz")), [archive])
            self.assertEqual(path.stat().st_size, 0)
            self.assertEqual(
                [row["kind"] for row in lifecycle.read_events(path)],
                ["enter", "result", "exit"],
            )

    def test_small_completions_do_not_expire_history_behind_oversized_unknown(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                mock.patch.object(lifecycle, "MAX_BYTES", 8192), \
                mock.patch.object(lifecycle, "RETENTION", 3):
            path = Path(tmp) / "events.jsonl"
            unknown = lifecycle.Execution(path, "unknown")
            unknown.process = None
            unknown.emit("enter", padding="x" * 9000)
            self.assertGreater(path.stat().st_size, lifecycle.MAX_BYTES)

            completed = []
            with mock.patch.object(lifecycle, "_rotate", wraps=lifecycle._rotate) as rotate:
                for _ in range(10):
                    with lifecycle.scope(path, "small") as execution:
                        completed.append(execution.execution_id)
                self.assertGreater(rotate.call_count, 0)
                self.assertLess(rotate.call_count, len(completed))
            rows = lifecycle.read_events(path)
            for execution_id in completed:
                self.assertEqual(
                    [row["kind"] for row in rows if row["execution_id"] == execution_id],
                    ["enter", "exit"],
                )
            self.assertEqual(
                [row["kind"] for row in rows if row["execution_id"] == unknown.execution_id],
                ["enter"],
            )

    def test_checkpoint_does_not_apply_after_live_file_replacement_or_truncation(self):
        for change in ("replace", "truncate"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                    mock.patch.object(lifecycle, "MAX_BYTES", 4096):
                path = Path(tmp) / "events.jsonl"
                execution = lifecycle.Execution(path, "worker")
                execution.emit("enter", padding="x" * 5000)
                if change == "replace":
                    # Keep the contents and size, but not the inode of the live file.
                    replacement = path.with_suffix(".new")
                    replacement.write_bytes(path.read_bytes())
                    replacement.replace(path)
                    record = {"event": "record"}
                else:
                    path.write_bytes(b"")
                    # Above the normal threshold, but below the old retained size.
                    record = {"event": "record", "padding": "x" * 4096}
                lifecycle.append(path, record)
                with gzip.open(path.with_suffix(".jsonl.1.gz"), "rt") as archive:
                    self.assertEqual([json.loads(line) for line in archive], [record])

    def test_malformed_checkpoints_do_not_delay_rotation(self):
        for retained in ("x", True, None, "5", "null", "[1, 2, -1]", "[1, 2, true]"):
            with self.subTest(retained=retained), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(lifecycle, "MAX_BYTES", 4096):
                path = Path(tmp) / "events.jsonl"
                path.touch()
                stat = path.stat()
                contents = (json.dumps([stat.st_dev, stat.st_ino, retained])
                            if retained in ("x", True, None) else retained)
                path.with_suffix(".jsonl.rotation").write_text(contents)
                # One byte over the default budget must rotate despite the bad checkpoint.
                record = {"padding": "x" * (4096 - len(b'{"padding":""}\n') + 1)}
                lifecycle.append(path, record)
                self.assertEqual(path.read_bytes(), b"")
                self.assertEqual(lifecycle.read_events(path), [record])

    def test_nonempty_rotation_refreshes_budget_for_retained_open_rows(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            open_execution = lifecycle.Execution(path, "worker")
            open_execution.emit("enter", padding="x" * 5000)
            open_execution.emit("result", padding="x" * 1000)
            record = {"event": "record", "padding": "x" * 3000}
            lifecycle.append(path, record)
            archive = path.with_suffix(".jsonl.1.gz")
            self.assertTrue(archive.exists())

            # The extra open result belongs to the new baseline. Exactly half
            # the limit in additional bytes reaches, but does not exceed, the budget.
            overhead = len(b'{"event":"later","padding":""}\n')
            later = {"event": "later", "padding": "x" * (4096 // 2 - overhead)}
            lifecycle.append(path, later)
            self.assertFalse(path.with_suffix(".jsonl.2.gz").exists())
            self.assertEqual(json.loads(path.read_bytes().splitlines()[-1]), later)
            with gzip.open(archive, "rt") as handle:
                self.assertEqual([json.loads(line) for line in handle], [record])

            extra = {"event": "record", "after": "budget"}
            lifecycle.append(path, extra)
            with gzip.open(archive, "rt") as handle:
                self.assertEqual([json.loads(line) for line in handle], [later, extra])

    def test_checkpoint_write_failure_does_not_fail_append(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(lifecycle, "MAX_BYTES", 4096):
            path = Path(tmp) / "events.jsonl"
            record = {"event": "record", "padding": "x" * 4096}
            with mock.patch.object(Path, "write_text", side_effect=OSError("checkpoint failed")):
                lifecycle.append(path, record)
            self.assertEqual(path.read_bytes(), b"")
            self.assertEqual(lifecycle.read_events(path), [record])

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
            [sys.executable, "-c", code, str(self.root), *map(str, args)],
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

    def dispatch_pass(self, *args, max_bytes=64 * 1024 * 1024, retention=2):
        self.run_python("""
import sys
from pathlib import Path
from unittest import mock
from factory import config, dispatch, learn, lifecycle, manage, results

cfg = config.Config(root=Path(sys.argv[1]), repo="local/journal")
lifecycle.MAX_BYTES = int(sys.argv[2])
lifecycle.RETENTION = int(sys.argv[3])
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
    assert dispatch.main(sys.argv[4:]) == 0
""", max_bytes, retention, *args)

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

    def test_reconciliation_rotates_once_and_preserves_seeded_archive(self):
        finished = lifecycle.Execution(self.path, "finished")
        seeded = [finished.emit("enter"), finished.emit("exit")]
        first = self.path.with_suffix(".jsonl.1.gz")
        with gzip.open(first, "wb") as archive:
            archive.write(self.path.read_bytes())
        original = first.read_bytes()
        self.path.write_bytes(b"")
        expected = self.seed_dead_executions(count=6, padding=5000)
        stat = self.path.stat()
        checkpoint = self.path.with_suffix(".jsonl.rotation")
        checkpoint.write_text(json.dumps([stat.st_dev, stat.st_ino, stat.st_size]))

        with mock.patch.object(lifecycle, "MAX_BYTES", 4096), \
                mock.patch.object(lifecycle, "RETENTION", 2), \
                mock.patch.object(lifecycle, "_rotate", wraps=lifecycle._rotate) as rotate:
            lifecycle.observe(self.path)
            rotate.assert_called_once()
        self.assertEqual(self.path.read_bytes(), b"")
        self.assertEqual(json.loads(checkpoint.read_text()), [stat.st_dev, stat.st_ino, 0])
        self.assertEqual(self.path.with_suffix(".jsonl.2.gz").read_bytes(), original)
        rows = lifecycle.read_events(self.path)
        self.assertEqual(rows[:2], seeded)
        for execution_id in expected:
            history = [row for row in rows if row["execution_id"] == execution_id]
            self.assertEqual([row["kind"] for row in history], ["enter", "exit"])
            self.assertTrue(history[-1]["reconciled"])
            self.assertEqual(history[-1]["outcome"], "interrupted")

    def measure_reconciliation(self):
        self.seed_dead_executions()
        # Measure the actual exit format, with the same observer identity on replay.
        identity = lifecycle._identity(os.getpid())
        self.enterContext(mock.patch.object(lifecycle, "_identity", return_value=identity))
        state, = lifecycle.observe(self.path)
        entry, exit_row = state["events"]
        self.assertTrue(exit_row["reconciled"])
        return entry, len(_jsonl(exit_row))

    def observe_at_size(self, entry, background, exit_size, *, retained=None):
        self.path.write_bytes(_jsonl(*background, entry))
        if retained is not None:
            stat = self.path.stat()
            self.assertLessEqual(retained, stat.st_size)
            self.path.with_suffix(".jsonl.rotation").write_text(
                json.dumps([stat.st_dev, stat.st_ino, retained])
            )
        expected_size = self.path.stat().st_size + exit_size

        lifecycle.observe(self.path)

        rows = lifecycle.read_events(self.path)
        exit_row, = [row for row in rows if row.get("reconciled")]
        self.assertEqual(exit_row["execution_id"], entry["execution_id"])
        self.assertEqual(exit_row["kind"], "exit")
        self.assertEqual(exit_row["outcome"], "interrupted")
        self.assertEqual(len(_jsonl(*rows)), expected_size)
        return self.path.with_suffix(".jsonl.1.gz")

    def test_observe_rotates_at_reconciled_byte_boundary(self):
        max_bytes = 65_536
        entry, exit_size = self.measure_reconciliation()
        base = len(_jsonl(entry)) + exit_size
        retained = max_bytes
        # Leave two bytes of headroom so the +1 case still tests only reconciled bytes.
        background = {"padding": "x" * (retained - 2 - len(_jsonl({"padding": ""})))}
        with mock.patch.object(lifecycle, "MAX_BYTES", max_bytes):
            for delta in (-1, 0, 1):
                with self.subTest(delta=delta):
                    target = max_bytes // 2 + delta
                    entry["padding"] = "x" * (target - base)
                    self.assertEqual(len(_jsonl(entry)) + exit_size, target)
                    archive = self.observe_at_size(
                        entry, [background], exit_size, retained=retained,
                    )
                    self.assertEqual(archive.exists(), delta >= 0)
                    archive.unlink(missing_ok=True)

    def test_observe_rotates_only_above_live_size_threshold(self):
        max_bytes = 65_536
        entry, exit_size = self.measure_reconciliation()
        retained = max_bytes
        threshold = retained + max_bytes // 2
        background = {"padding": ""}
        base = len(_jsonl(background, entry)) + exit_size
        self.assertLess(len(_jsonl(entry)) + exit_size, max_bytes // 2)
        with mock.patch.object(lifecycle, "MAX_BYTES", max_bytes):
            for delta in (0, 1):
                with self.subTest(delta=delta):
                    background["padding"] = "x" * (threshold + delta - base)
                    archive = self.observe_at_size(
                        entry, [background], exit_size, retained=retained,
                    )
                    self.assertEqual(archive.exists(), delta == 1)

    def test_observe_keeps_default_budget_without_checkpoint(self):
        max_bytes = 65_536
        entry, exit_size = self.measure_reconciliation()
        self.path.write_bytes(b"")
        finished = lifecycle.Execution(self.path, "finished")
        enter = finished.emit("enter")
        exit_row = finished.emit("exit", padding="x" * 40_000)
        size = len(_jsonl(enter, exit_row, entry)) + exit_size
        self.assertLess(max_bytes // 2, size)
        self.assertLessEqual(size, max_bytes)
        self.assertFalse(self.path.with_suffix(".jsonl.rotation").exists())
        with mock.patch.object(lifecycle, "MAX_BYTES", max_bytes):
            archive = self.observe_at_size(entry, [enter, exit_row], exit_size)
        self.assertFalse(archive.exists())

    def test_small_reconciliations_share_growth_budget_across_dispatch_passes(self):
        max_bytes = 65_536
        seeded = []
        for n in range(1, 9):
            finished = lifecycle.Execution(self.path, "finished")
            seeded.extend([finished.emit("enter"), finished.emit("exit")])
            with gzip.open(self.path.with_suffix(f".jsonl.{n}.gz"), "wb") as archive:
                archive.write(self.path.read_bytes())
            self.path.write_bytes(b"")

        unknown = lifecycle.Execution(self.path, "unknown")
        unknown.process = None
        open_row = unknown.emit("enter", padding="x" * max_bytes)
        stat = self.path.stat()
        self.assertGreater(stat.st_size, max_bytes)
        checkpoint = self.path.with_suffix(".jsonl.rotation")
        checkpoint.write_text(json.dumps([stat.st_dev, stat.st_ino, stat.st_size]))

        first = self.path.with_suffix(".jsonl.1.gz")
        previous = first.read_bytes()
        rotations = 0
        reconciled = set()
        for _ in range(10):
            dead_id, = self.seed_dead_executions()
            reconciled.add(dead_id)
            self.dispatch_pass("--land-only", max_bytes=max_bytes, retention=8)
            current = first.read_bytes()
            rotations += current != previous
            previous = current

        self.assertEqual(rotations, 0)
        rows = lifecycle.read_events(self.path)
        seeded_ids = {row["execution_id"] for row in seeded}
        self.assertEqual(
            {row["event_id"]: row for row in rows if row["execution_id"] in seeded_ids},
            {row["event_id"]: row for row in seeded},
        )
        self.assertEqual([row for row in rows if row["execution_id"] == unknown.execution_id],
                         [open_row])
        self.assertEqual(
            {row["execution_id"] for row in rows if row.get("reconciled")},
            reconciled,
        )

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

