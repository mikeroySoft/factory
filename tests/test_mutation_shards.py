"""Hermetic mutation shard coverage and fail-closed completion evidence."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import mutation
from tests import test_mutation_proof
from tests.test_mutation_proof import baseline_popen

ROOT = Path(__file__).resolve().parent.parent
REAL_RUN = subprocess.run
SHARDS_ENV = "FACTORY_MUTATION_TEST_SHARDS"
SLOW_MODULES = {
    "test_dispatch_lifecycle": 347,
    "test_factory": 205,
    "test_tempdir_hygiene": 202,
    "test_gate_resources": 190,
}


class MutationShardAssignmentTest(unittest.TestCase):
    def test_assignment_covers_every_module_once_at_all_worker_counts(self):
        modules = {**dict.fromkeys(SLOW_MODULES, 1), "test_risk_scope": 3,
                   "test_related": 5, "nested.test_other": 2}
        for workers in (1, 4, 32, len(modules) + 1):
            with self.subTest(workers=workers):
                shards = mutation.assign_test_shards(modules, workers, {"test_related"})
                assigned = [module for shard in shards for module in shard]
                self.assertEqual(Counter(assigned), Counter(modules.keys()))
                self.assertLessEqual(len(shards), workers)

    def test_slow_modules_are_spread_across_four_or_more_workers(self):
        modules = {**dict.fromkeys(SLOW_MODULES, 1),
                   **{f"test_small_{i}": 1 for i in range(40)}}
        for workers in (4, 8, 32):
            with self.subTest(workers=workers):
                shards = mutation.assign_test_shards(modules, workers, set())
                owners = [index for index, shard in enumerate(shards)
                          for name in shard if name in SLOW_MODULES]
                self.assertEqual(len(set(owners)), len(SLOW_MODULES))

    def test_each_shard_runs_risk_then_related_then_other_modules(self):
        modules = {
            "test_other_heavy": 1000, "test_related_heavy": 100,
            "test_risk_light": 1, "nested.test_risk_nested": 2,
            "test_related_light": 1, "test_other_light": 1,
        }
        related = {"test_related_heavy", "test_related_light"}

        def priority(name):
            return (0 if name.rsplit(".", 1)[-1].startswith("test_risk_")
                    else 1 if name in related else 2)

        for workers in (1, 4):
            with self.subTest(workers=workers):
                shards = mutation.assign_test_shards(modules, workers, related)
                for shard in shards:
                    priorities = list(map(priority, shard))
                    self.assertEqual(priorities, sorted(priorities))
                if workers == 1:
                    self.assertEqual(list(map(priority, shards[0])), [0, 0, 1, 1, 2, 2])

    def test_fallback_case_counts_balance_unmeasured_modules(self):
        modules = {"test_large": 20, "test_medium": 12, "test_small": 8}
        shards = mutation.assign_test_shards(modules, 2, set())
        loads = sorted(sum(modules[name] for name in shard) for shard in shards)
        self.assertEqual(loads, [20, 20])


class MutationShardRunnerTest(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / ".tmp")
        parent.mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="mutation-shards-", dir=parent)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "tests").mkdir()
        (self.root / "tests/__init__.py").write_text("")
        (self.root / "AGENTS.md").write_text(
            "| Example | `factory/example.py` | `tests/test_related.py` | test |\n"
        )
        environment = mock.patch.dict(os.environ, {SHARDS_ENV: "4"})
        environment.start()
        self.addCleanup(environment.stop)

    def module(self, name, bodies):
        path = self.root / "tests" / (name.replace(".", "/") + ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        for parent in path.parents:
            if parent == self.root / "tests":
                break
            (parent / "__init__.py").write_text("")
        methods = []
        for index, body in enumerate(bodies):
            methods.append(f"    def test_{index:02d}(self):\n" +
                           "".join(f"        {line}\n" for line in body.splitlines()))
        path.write_text("import os, signal, unittest\nfrom pathlib import Path\n"
                        "class Cases(unittest.TestCase):\n" + "".join(methods))

    def environment(self, workers):
        return mock.patch.dict(os.environ, {SHARDS_ENV: str(workers),
                                            "PYTHONDONTWRITEBYTECODE": "1"})

    def classify(self, command):
        outcome_type = test_mutation_proof.TestOutcome
        with mock.patch.dict(sys.modules, {
            "cosmic_ray.work_item": SimpleNamespace(TestOutcome=outcome_type),
        }):
            return mutation.mutant_tests(command, 15)[0]

    def classify_code(self, code):
        return self.classify(shlex.join([sys.executable, "-c", f"raise SystemExit({code})"]))

    def command(self):
        return mutation.test_command(self.root, "factory/example.py")

    def test_discovery_is_static_and_includes_nested_package_modules(self):
        self.module("test_alpha", ["self.assertTrue(True)", "self.assertTrue(True)"])
        self.module("nested.test_beta", ["self.assertTrue(True)"])
        (self.root / "tests/test_alpha.py").write_text(
            "raise RuntimeError('discovery must not import test modules')\n" +
            (self.root / "tests/test_alpha.py").read_text()
        )
        (self.root / "tests/helper.py").write_text("raise RuntimeError('not a test module')\n")
        with contextlib.chdir(self.root):
            modules = mutation.discover_test_modules()
        self.assertEqual(modules, {"test_alpha": 2, "nested.test_beta": 1})

    def test_passing_and_failing_verdicts_are_invariant_at_1_4_32_shards(self):
        for name in ("test_risk_tiny", "test_related", "nested.test_other"):
            self.module(name, [(f"with Path({name!r} + '.ran').open('a') as marker:\n"
                                "    marker.write('ran\\n')")])
        for failing in (False, True):
            self.module("test_verdict", ["self.assertEqual(1, " + ("2)" if failing else "1)")])
            for workers in (1, 4, 32):
                with self.subTest(failing=failing, workers=workers), self.environment(workers):
                    for marker in self.root.glob("*.ran"):
                        marker.unlink()
                    process = REAL_RUN(shlex.split(self.command()), capture_output=True,
                                       text=True, timeout=15)
                    self.assertEqual(process.returncode, int(failing), process.stdout + process.stderr)
                    if not failing:
                        self.assertEqual({path.name: path.read_text() for path in self.root.glob("*.ran")},
                                         {name + ".ran": "ran\n" for name in (
                                             "test_risk_tiny", "test_related", "nested.test_other")})
                    self.assertEqual(self.classify(self.command()),
                                     test_mutation_proof.TestOutcome.KILLED if failing
                                     else test_mutation_proof.TestOutcome.SURVIVED)

    def shard_command(self, module, result):
        command = shlex.split(self.command())
        index = command.index("--test-module")
        command[index:] = ["--test-shard", module, "--shard-result", str(result)]
        return command

    def test_shard_summary_accounts_for_skips_expected_failures_and_failfast(self):
        self.module("test_summary", ["self.skipTest('intentional')", "self.assertTrue(True)"])
        self.module("test_failure", ["self.fail('caught mutant')", "self.assertTrue(True)"])
        self.module("test_expected", ["self.fail('expected')"])
        path = self.root / "tests/test_expected.py"
        path.write_text(path.read_text().replace("    def test_00", "    @unittest.expectedFailure\n    def test_00"))
        for name, expected in (
            ("test_summary", {"expected": 2, "run": 2, "failures": 0, "skipped": 1,
                              "expected_failures": 0, "stopped": False}),
            ("test_failure", {"expected": 2, "run": 1, "failures": 1, "skipped": 0,
                              "expected_failures": 0, "stopped": True}),
            ("test_expected", {"expected": 1, "run": 1, "failures": 0, "skipped": 0,
                               "expected_failures": 1, "stopped": False}),
        ):
            with self.subTest(module=name):
                result = self.root / (name + ".json")
                process = REAL_RUN(self.shard_command(name, result), capture_output=True,
                                   text=True, timeout=15)
                self.assertEqual(process.returncode, int(bool(expected["failures"])), process.stderr)
                summary = json.loads(result.read_text())
                self.assertEqual(summary, {"module": name, "errors": 0,
                                           "unexpected_successes": 0, **expected})

    def run_fault(self, fault, *, failing_neighbor=False):
        self.module("test_fault", ["self.assertTrue(True)", "self.assertTrue(True)"])
        self.module("test_neighbor", ["self.assertTrue(True)"])
        launched = []

        def process(command, **kwargs):
            self.assertFalse(kwargs.get("start_new_session", False))
            name = command[command.index("--test-shard") + 1]
            result = Path(command[command.index("--shard-result") + 1])
            launched.append(name)
            count = 2 if name == "test_fault" else 1
            summary = {"module": name, "expected": count, "run": count, "failures": 0,
                       "errors": 0, "skipped": 0, "expected_failures": 0,
                       "unexpected_successes": 0, "stopped": False}
            code = 0
            if name == "test_fault":
                if fault == "timeout":
                    raise subprocess.TimeoutExpired(command, 0.1)
                if fault == "missing":
                    return subprocess.CompletedProcess(command, 0, "", "")
                if fault == "unparsable":
                    result.write_text("{not json")
                    return subprocess.CompletedProcess(command, 0, "", "")
                if fault == "signal":
                    code = -9
                elif fault == "nonstandard_exit":
                    code = 2
                elif fault == "not_started":
                    summary["run"] = 0
                elif fault == "partial_clean_stop":
                    summary.update(run=1, stopped=True)
                elif fault == "skipped_not_run":
                    summary.update(run=0, skipped=2)
                elif fault == "wrong_module":
                    summary["module"] = "test_neighbor"
                elif fault == "missing_field":
                    del summary["expected"]
                elif fault == "bad_type":
                    summary["run"] = True
                elif fault == "exit_disagrees":
                    code = 1
                else:
                    raise AssertionError(fault)
            elif failing_neighbor:
                summary.update(failures=1, stopped=True)
                code = 1
            result.write_text(json.dumps(summary))
            return subprocess.CompletedProcess(command, code, "", "")

        with contextlib.chdir(self.root), mock.patch.object(
                mutation.subprocess, "run", side_effect=process), \
                contextlib.redirect_stdout(io.StringIO()):
            code = mutation.run_tests("factory/example.py")
        self.assertCountEqual(launched, ["test_fault", "test_neighbor"])
        return code

    def test_incomplete_shard_evidence_is_never_a_kill_or_survival(self):
        for fault in ("missing", "unparsable", "signal", "nonstandard_exit", "not_started",
                      "partial_clean_stop", "skipped_not_run", "wrong_module", "missing_field",
                      "bad_type", "exit_disagrees", "timeout"):
            with self.subTest(fault=fault):
                code = self.run_fault(fault)
                self.assertEqual(code, 3)
                self.assertEqual(self.classify_code(code), test_mutation_proof.TestOutcome.INCOMPETENT)

    def test_incomplete_evidence_overrides_a_genuine_failure(self):
        for fault in ("missing", "signal", "partial_clean_stop", "timeout"):
            with self.subTest(fault=fault):
                code = self.run_fault(fault, failing_neighbor=True)
                self.assertEqual(code, 3)
                self.assertEqual(self.classify_code(code), test_mutation_proof.TestOutcome.INCOMPETENT)

    def test_invalid_assignment_is_incomplete_before_any_module_launches(self):
        self.module("test_alpha", ["self.assertTrue(True)"])
        self.module("test_beta", ["self.assertTrue(True)"])
        for shards in ([["test_alpha"]], [["test_alpha", "test_beta", "test_alpha"]],
                       [["test_alpha", "test_beta", "test_unknown"]]):
            with self.subTest(shards=shards), contextlib.chdir(self.root), \
                    mock.patch.object(mutation, "assign_test_shards", return_value=shards), \
                    mock.patch.object(mutation.subprocess, "run") as process, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mutation.run_tests("factory/example.py"), 3)
                process.assert_not_called()

    def test_failed_failfast_module_is_a_definitive_kill(self):
        self.module("test_failfast", ["self.fail('caught mutant')",
                                      "self.fail('failfast should not run this case')"])
        process = REAL_RUN(shlex.split(self.command()), capture_output=True,
                           text=True, timeout=15)
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertEqual(self.classify(self.command()), test_mutation_proof.TestOutcome.KILLED)

    def test_verified_mutant_failure_terminates_a_running_shard_and_skips_queued_work(self):
        self.module("test_risk_kill", [(
            "import time\n"
            "deadline = time.monotonic() + 4\n"
            "while not Path('slow.started').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "self.assertTrue(Path('slow.started').exists(), 'peer shard did not start')\n"
            "self.fail('caught mutant')"
        )])
        self.module("test_slow", [(
            "import fcntl, time\n"
            "with open('slow.lock', 'w') as lock:\n"
            "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "    Path('slow.started').touch()\n"
            "    time.sleep(5)\n"
            "    Path('slow.finished').touch()"
        )])
        self.module("test_z_queued", ["Path('queued.ran').touch()"])
        with self.environment(2):
            self.assertEqual(self.classify(self.command()), test_mutation_proof.TestOutcome.KILLED)
        self.assertTrue((self.root / "slow.started").exists())
        with (self.root / "slow.lock").open() as lock:
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.assertLess(time.monotonic(), deadline, "peer shard is still alive")
                    time.sleep(0.01)
        self.assertFalse((self.root / "slow.finished").exists())
        self.assertFalse((self.root / "queued.ran").exists())

    def test_failed_baseline_still_finishes_every_shard_and_queued_module(self):
        self.module("test_risk_failure", ["self.fail('baseline should fail')"])
        self.module("test_slow", ["import time; time.sleep(0.2); Path('slow.finished').touch()"])
        self.module("test_z_queued", ["Path('queued.ran').touch()"])
        command = mutation.test_command(self.root)
        with self.environment(2):
            process = REAL_RUN(shlex.split(command), capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertTrue((self.root / "slow.finished").exists())
        self.assertTrue((self.root / "queued.ran").exists())

    def test_mutant_failure_cannot_override_an_observed_shard_crash(self):
        self.module("test_risk_crash", ["os.kill(os.getpid(), signal.SIGKILL)"])
        self.module("test_risk_kill", [(
            "import time\n"
            "deadline = time.monotonic() + 4\n"
            "while not Path('after-crash.ran').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "self.fail('caught mutant after peer crashed')"
        )])
        self.module("test_z_after_crash", ["Path('after-crash.ran').touch()"])
        with self.environment(2):
            self.assertEqual(self.classify(self.command()), test_mutation_proof.TestOutcome.INCOMPETENT)
        self.assertTrue((self.root / "after-crash.ran").exists())

    def test_crashed_shard_with_open_output_cannot_be_counted_as_killed(self):
        self.module("test_risk_crash", [(
            "import time\n"
            "parent = os.getpid()\n"
            "if os.fork() == 0:\n"
            "    signal.alarm(10)\n"
            "    while os.getppid() == parent:\n"
            "        time.sleep(0.01)\n"
            "    Path('crash.observed').touch()\n"
            "    signal.pause()\n"
            "    os._exit(0)\n"
            "os.kill(parent, signal.SIGKILL)"
        )])
        self.module("test_risk_kill", [(
            "import time\n"
            "deadline = time.monotonic() + 4\n"
            "while not Path('crash.observed').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "if not Path('crash.observed').exists():\n"
            "    os._exit(3)\n"
            "self.fail('caught mutant after peer process exited')"
        )])
        with self.environment(2):
            result = self.classify(self.command())
        self.assertTrue((self.root / "crash.observed").exists())
        self.assertEqual(result, test_mutation_proof.TestOutcome.INCOMPETENT)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin responsibility scan")
    def test_exited_peer_snapshots_do_not_make_a_finished_mutant_incomplete(self):
        self.module("test_pass", ["Path('test.finished').touch()"])
        command = shlex.split(self.command())
        launcher = command.index("-c") + 1
        with subprocess.Popen(["/usr/bin/true"]) as peer:
            os.waitid(os.P_PID, peer.pid, os.WEXITED | os.WNOWAIT)
            # Recreate a peer captured live by ps but already dead by the lookup.
            # Stop replay after two snapshots so a regression fails without hanging.
            command[launcher] = (
                "import subprocess\n"
                "from unittest.mock import MagicMock\n"
                "popen = subprocess.Popen\n"
                "scan = MagicMock(pid=-1, returncode=0)\n"
                "scan.__enter__.return_value = scan\n"
                f"scan.communicate.return_value = ({f'{peer.pid} R'.encode()!r}, None)\n"
                "snapshots = iter((scan, scan))\n"
                "def launch(args, **kwargs):\n"
                "    if args[0] != '/bin/ps': return popen(args, **kwargs)\n"
                "    return next(snapshots)\n"
                "subprocess.Popen = launch\n"
                + command[launcher]
            )
            outcome = self.classify(shlex.join(command))
        self.assertTrue((self.root / "test.finished").exists())
        self.assertEqual(outcome, test_mutation_proof.TestOutcome.SURVIVED)

    @contextlib.contextmanager
    def replay_darwin_exits(self, peers):
        # Replay reaped PIDs in the scoring parent's census, then resume real snapshots.
        peers = iter(peers)
        replayed = []
        real_init = mutation.DarwinShardScope.__init__

        def initialize(scope):
            real_init(scope)
            list_pids = scope.lib.proc_listpids

            def snapshots(kind, typeinfo, buf, size):
                if buf is not None and (peer := next(peers, None)) is not None:
                    buf[0], buf[1] = os.getpid(), peer
                    replayed.append(peer)
                    return 2 * scope.c.sizeof(scope.c.c_int)
                return list_pids(kind, typeinfo, buf, size)

            scope.lib.proc_listpids = snapshots

        with mock.patch.object(mutation.DarwinShardScope, "__init__", initialize):
            yield replayed

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_repeated_unrelated_exits_make_darwin_cleanup_bounded_and_fail_closed(self):
        self.module("test_pass", ["Path('test.finished').touch()"])
        with contextlib.ExitStack() as stack:
            peers = [stack.enter_context(subprocess.Popen(["/usr/bin/true"])) for _ in range(12)]
            for peer in peers:
                self.assertEqual(peer.wait(), 0)
        task_count = mutation.DarwinShardScope.task_count
        for exits, expected in (
            (1, test_mutation_proof.TestOutcome.SURVIVED),
            (12, test_mutation_proof.TestOutcome.INCOMPETENT),
        ):
            with self.subTest(exits=exits):
                marker = self.root / "test.finished"
                marker.unlink(missing_ok=True)
                # A PID census no longer certifies cleanup. Make the coalition
                # evidence unavailable in the inconclusive case.
                pids = [p.pid for p in peers[:exits]]
                with self.replay_darwin_exits(pids) as replayed:
                    def count(scope, identity, expected_exits=exits):
                        if len(replayed) < expected_exits:
                            return 1
                        if expected_exits > 1:
                            raise OSError("coalition table unavailable")
                        return task_count(scope, identity)

                    with mock.patch.object(mutation.DarwinShardScope, "task_count", count):
                        outcome = self.classify(self.command())
                self.assertEqual(replayed, pids)
                self.assertTrue(marker.exists())
                self.assertEqual(outcome, expected)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_darwin_rescans_for_an_orphan_after_a_snapshot_member_vanishes(self):
        with subprocess.Popen(["/usr/bin/true"]) as peer:
            self.assertEqual(peer.wait(), 0)
        with self.replay_darwin_exits([peer.pid]) as replayed:
            self.test_early_stop_reaps_orphan_with_new_session_and_replaced_environment()
        self.assertEqual(replayed, [peer.pid])

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_eight_ambiguous_pids_do_not_hide_a_detached_orphan(self):
        peers = []
        for _ in range(8):
            with subprocess.Popen(["/usr/bin/true"]) as peer:
                self.assertEqual(peer.wait(), 0)
                peers.append(peer.pid)
        with self.replay_darwin_exits(peers) as replayed:
            self.test_early_stop_reaps_orphan_with_new_session_and_replaced_environment()
        self.assertEqual(replayed, peers)

    def command_with_cleanup_probe(self, probe):
        command = shlex.split(self.command())
        launcher = command.index("-c") + 1
        command[launcher] = command[launcher].rsplit(";", 1)[0] + """
import os, signal, subprocess, time
from pathlib import Path
g = runpy.run_path(script)['main'].__globals__
""" + probe + "\nraise SystemExit(g['main']())"
        return shlex.join(command)

    def command_before_receipt(self, probe):
        return self.command_with_cleanup_probe(probe + """
pwrite = os.pwrite
def write(fd, receipt, offset):
    if receipt in (g['SHARD_DONE'], g['SHARD_TIMEOUT']):
        before_receipt()
    return pwrite(fd, receipt, offset)
os.pwrite = write
""")

    def confirmed_darwin_exits(self, *, repeat):
        return self.command_before_receipt(f"repeat = {repeat!r}\n" + """
def before_receipt():
    api = g['DarwinShardScope']()
    scope = api.coalition(os.getpid())
    confirmed = 0
    while not Path('release').exists():
        with subprocess.Popen(['/bin/sleep', '10']) as peer:
            assert scope and api.coalition(peer.pid) == scope, 'peer did not inherit the coalition'
            peer.kill()
            peer.wait()
        confirmed += 1
        Path('confirmed.tmp').write_text(str(confirmed))
        Path('confirmed.tmp').replace('confirmed')
        if not repeat:
            return
""")

    def classify_timeout(self, command):
        self.module("test_slow", ["Path('started').touch(); signal.alarm(10); signal.pause()"])
        with mock.patch.dict(sys.modules, {
            "cosmic_ray.work_item": SimpleNamespace(TestOutcome=test_mutation_proof.TestOutcome),
        }):
            outcome = mutation.mutant_tests(command, 1)
        self.assertTrue((self.root / "started").exists(), "the shard did not reach its test")
        return outcome

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_repeated_confirmed_exits_cannot_keep_the_parent_waiting(self):
        # The watchdog releases the stuck coordinator if forced cleanup regresses.
        released = threading.Event()

        def release_scan():
            released.set()
            (self.root / "release").touch()

        watchdog = threading.Timer(4.5, release_scan)
        watchdog.start()
        try:
            with mock.patch.object(mutation, "SHARD_CLEANUP_GRACE", 1.25):
                outcome, output = self.classify_timeout(self.confirmed_darwin_exits(repeat=True))
        finally:
            watchdog.cancel()
            watchdog.join()
        self.assertGreater(int((self.root / "confirmed").read_text()), 8)
        self.assertFalse(released.is_set(), "parent waited until the watchdog ended confirmed churn")
        self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)
        self.assertIn("timeout cleanup stalled", output)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_confirmed_darwin_exit_does_not_hide_a_cleanable_orphan(self):
        command = self.confirmed_darwin_exits(repeat=False)
        with mock.patch.object(self, "command", return_value=command):
            self.test_early_stop_reaps_orphan_with_new_session_and_replaced_environment()
        self.assertEqual((self.root / "confirmed").read_text(), "1")

    def test_parent_aborts_stuck_timeout_cleanup_and_reaps_its_scope(self):
        command = self.command_before_receipt("""
def before_receipt():
    child = '''
import fcntl, os, signal
from pathlib import Path
signal.alarm(10)
with open('cleanup.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path('cleanup-child.tmp').write_text(str(os.getpid()))
    Path('cleanup-child.tmp').rename('cleanup-child.pid')
    signal.pause()
'''
    subprocess.Popen([sys.executable, '-c', child], start_new_session=True, env={})
    deadline = time.monotonic() + 2
    while not Path('cleanup-child.pid').exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    Path('coordinator.tmp').write_text(str(os.getpid()))
    Path('coordinator.tmp').rename('coordinator.pid')
    os.kill(os.getpid(), signal.SIGSTOP)
""")
        coordinator = self.root / "coordinator.pid"
        child = self.root / "cleanup-child.pid"
        released = threading.Event()

        def release_stop():
            released.set()
            if coordinator.exists():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(int(coordinator.read_text()), signal.SIGKILL)

        watchdog = threading.Timer(4.5, release_stop)
        watchdog.start()
        try:
            with mock.patch.object(mutation, "SHARD_CLEANUP_GRACE", 0.75, create=True):
                outcome, output = self.classify_timeout(command)
            self.assertTrue(coordinator.exists(), "coordinator never got stuck in cleanup")
            self.assertFalse(released.is_set(), "parent waited for the watchdog to kill the coordinator")
            self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)
            self.assertIn("timeout cleanup stalled", output)
            self.assertTrue(child.exists(), "detached descendant did not reach the lock")
            with (self.root / "cleanup.lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            watchdog.cancel()
            watchdog.join()
            if child.exists():
                with (self.root / "cleanup.lock").open() as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(int(child.read_text()), signal.SIGKILL)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_darwin_cleanup_kills_a_stopped_member_before_an_inconclusive_count(self):
        self.module("test_frozen", ["""
import fcntl
if os.fork() == 0:
    signal.alarm(10)
    with open('frozen.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        Path('frozen.pid').write_text(str(os.getpid()))
        os.kill(os.getpid(), signal.SIGSTOP)
    os._exit(0)
import time
deadline = time.monotonic() + 3
while not Path('frozen.pid').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
self.assertTrue(Path('frozen.pid').exists())
"""])
        task_count = mutation.DarwinShardScope.task_count
        observed = False

        def count(scope, identity):
            nonlocal observed
            if observed:
                raise OSError("cannot verify the final coalition count")
            count = task_count(scope, identity)
            observed = count > 0
            return count

        try:
            with mock.patch.object(mutation.DarwinShardScope, "task_count", count):
                self.assertEqual(self.classify(self.command()),
                                 test_mutation_proof.TestOutcome.INCOMPETENT)
            self.assertTrue(observed)
            with (self.root / "frozen.lock").open() as lock:
                deadline = time.monotonic() + 0.5
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        self.assertLess(time.monotonic(), deadline, "stopped cohort member leaked")
                        time.sleep(0.01)
        finally:
            if (pid_file := self.root / "frozen.pid").exists():
                with (self.root / "frozen.lock").open() as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def test_timeout_with_verified_shard_cleanup_is_killed(self):
        self.assertEqual(self.classify_timeout(self.command()),
                         (test_mutation_proof.TestOutcome.KILLED, "timeout"))

    def test_timeout_after_an_earlier_shard_crash_is_incomplete(self):
        self.module("test_crash", [
            "Path('crashed').touch(); os.kill(os.getpid(), signal.SIGKILL)",
        ])
        outcome, output = self.classify_timeout(self.command())
        self.assertTrue((self.root / "crashed").exists())
        self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)
        self.assertIn("return code 3", output)

    def test_early_stop_waits_for_new_session_descendant_to_exit(self):
        import signal

        from tests.test_mutation_baseline_group import subreaper

        self.module("test_risk_slow", [(
            "import fcntl\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    with open(os.devnull, 'wb') as sink:\n"
            "        os.dup2(sink.fileno(), 1)\n"
            "        os.dup2(sink.fileno(), 2)\n"
            "    signal.alarm(10)\n"
            "    with open('detached.lock', 'w') as lock:\n"
            "        fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "        Path('detached.tmp').write_text(str(os.getpid()))\n"
            "        Path('detached.tmp').rename('detached.pid')\n"
            "        signal.pause()\n"
            "    os._exit(0)\n"
            "signal.pause()"
        )])
        self.module("test_risk_kill", [(
            "import time\n"
            "deadline = time.monotonic() + 4\n"
            "while not Path('detached.pid').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "if not Path('detached.pid').exists():\n"
            "    os._exit(3)\n"
            "self.fail('caught mutant with a detached peer descendant')"
        )])
        pidfile = self.root / "detached.pid"
        with self.environment(2), subreaper():
            try:
                outcome = self.classify(self.command())
                self.assertTrue(pidfile.exists())
                self.assertEqual(outcome, test_mutation_proof.TestOutcome.KILLED)
                with (self.root / "detached.lock").open() as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.fail("new-session descendant was still live at runner return")
            finally:
                if pidfile.exists():
                    pid = int(pidfile.read_text())
                    with (self.root / "detached.lock").open() as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            with contextlib.suppress(ProcessLookupError):
                                os.kill(pid, signal.SIGKILL)
                    if sys.platform == "linux":
                        with contextlib.suppress(ChildProcessError):
                            os.waitpid(pid, 0)

    def test_early_stop_reaps_orphan_with_new_session_and_replaced_environment(self):
        import signal

        from tests.test_mutation_baseline_group import subreaper

        child = (
            "import fcntl, os, signal, sys, time\n"
            "from pathlib import Path\n"
            "signal.alarm(10)\n"
            "with open('orphan.lock', 'w') as lock:\n"
            "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "    while os.getppid() == int(sys.argv[1]):\n"
            "        time.sleep(0.01)\n"
            "    Path('orphan.tmp').write_text(str(os.getpid()))\n"
            "    Path('orphan.tmp').rename('orphan.pid')\n"
            "    signal.pause()\n"
        )
        parent = (
            "import os, subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}, str(os.getpid())], "
            "start_new_session=True, env={}, stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL)\n"
        )
        self.module("test_risk_slow", [(
            "import subprocess, sys\n"
            f"subprocess.run([sys.executable, '-c', {parent!r}], check=True, env={{}})\n"
            "signal.pause()"
        )])
        self.module("test_risk_kill", [(
            "import time\n"
            "deadline = time.monotonic() + 4\n"
            "while not Path('orphan.pid').exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "if not Path('orphan.pid').exists():\n"
            "    os._exit(3)\n"
            "self.fail('caught mutant after its peer descendant was orphaned')"
        )])
        pidfile = self.root / "orphan.pid"
        with self.environment(2), subreaper():
            outcome = self.classify(self.command())
            self.assertTrue(pidfile.exists(), "detached child did not reach the lock")
            pid = int(pidfile.read_text())
            try:
                self.assertEqual(outcome, test_mutation_proof.TestOutcome.KILLED)
                with (self.root / "orphan.lock").open() as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.fail("orphaned new-session descendant was still live at runner return")
            finally:
                with (self.root / "orphan.lock").open() as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)
                if sys.platform == "linux":
                    with contextlib.suppress(ChildProcessError):
                        os.waitpid(pid, 0)

    def assert_nested_mutant_cleanup(self, *, verify):
        helper = """
import fcntl, json, os, signal
from pathlib import Path
signal.alarm(10)
with open('nested.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    directory = os.environ['_FACTORY_MUTATION_SHARD_CONTROL'].split(':', 1)[1]
    Path('nested.tmp').write_text(json.dumps([os.getpid(), directory]))
    Path('nested.tmp').rename('nested.json')
    signal.pause()
"""
        self.module("test_risk_nested", [f"""
import runpy, shlex, sys, tempfile
from types import SimpleNamespace
tempfile.tempdir = os.getcwd()
os.environ.clear()
sys.modules['cosmic_ray.work_item'] = SimpleNamespace(TestOutcome=SimpleNamespace(
    KILLED='killed', SURVIVED='survived', INCOMPETENT='incomplete'))
run = runpy.run_path({mutation.__file__!r})['mutant_tests']
run(shlex.join([sys.executable, '-c', {helper!r}]), 10)
os._exit(3)
"""])
        self.module("test_risk_kill", ["""
import time
deadline = time.monotonic() + 4
while not Path('nested.json').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
if not Path('nested.json').exists():
    os._exit(3)
self.fail('caught mutant while the nested helper held its lock')
"""])
        marker = self.root / "nested.json"
        unavailable = False
        task_count = mutation.DarwinShardScope.task_count

        def count(scope, identity):
            nonlocal unavailable
            if not verify and marker.exists():
                _, directory = json.loads(marker.read_text())
                if (Path(directory) / "coalition").read_text() == str(identity):
                    unavailable = True
                    raise OSError("cannot verify the nested coalition count")
            return task_count(scope, identity)

        with self.environment(2), mock.patch.object(mutation.DarwinShardScope, "task_count", count):
            outcome = self.classify(self.command())
        self.assertTrue(marker.exists(), "nested helper did not acquire its lock")
        pid, directory = json.loads(marker.read_text())
        target = f"gui/{os.getuid()}/factory.mutation.{Path(directory).name}"
        try:
            if not verify:
                self.assertTrue(unavailable, "the parent did not check the nested coalition count")
                self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)
                return
            self.assertEqual(outcome, test_mutation_proof.TestOutcome.KILLED)
            with (self.root / "nested.lock").open() as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.fail("nested helper still held its lock after the mutant was scored")
            if sys.platform == "darwin":
                job = REAL_RUN(["/bin/launchctl", "print", target], capture_output=True, timeout=2)
                self.assertNotEqual(job.returncode, 0, "nested launchd job was left registered")
        finally:
            if sys.platform == "darwin":
                REAL_RUN(["/bin/launchctl", "bootout", target], capture_output=True, timeout=2)
            with (self.root / "nested.lock").open() as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    def test_early_stop_reaps_a_nested_mutants_lock_before_scoring(self):
        self.assert_nested_mutant_cleanup(verify=True)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin coalition ownership")
    def test_early_stop_is_incomplete_when_nested_cleanup_cannot_be_verified(self):
        self.assert_nested_mutant_cleanup(verify=False)

    def interruptible_darwin_trial(self, *, finish=False, terminate=False):
        helper = """
import fcntl, json, os, signal, sys
from pathlib import Path
signal.alarm(20)
with open('recovery.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    nested = os.environ['_FACTORY_MUTATION_SHARD_CONTROL'].split(':', 1)[1]
    jobs = [(path, int((Path(path) / 'coalition').read_text()))
            for path in (nested, sys.argv[1])]
    Path('recovery.tmp').write_text(json.dumps([os.getpid(), jobs]))
    Path('recovery.tmp').rename('recovery.json')
    if sys.argv[2] != '0':
        os.kill(int(sys.argv[2]), signal.SIGTERM)
    signal.pause()
"""
        caller = f"""
import os, runpy, shlex, sys
from types import SimpleNamespace
sys.modules['cosmic_ray.work_item'] = SimpleNamespace(TestOutcome=SimpleNamespace(
    KILLED='killed', SURVIVED='survived', INCOMPETENT='incomplete'))
run = runpy.run_path({mutation.__file__!r})['mutant_tests']
"""
        nested = caller + f"""
outer = os.environ['_FACTORY_MUTATION_SHARD_CONTROL'].split(':', 1)[1]
run(shlex.join([sys.executable, '-c', {helper!r}, outer, sys.argv[1]]), 15)
"""
        outer = nested
        if finish:
            outer = f"""
import subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, '-c', {nested!r}, '0'], start_new_session=True)
deadline = time.monotonic() + 4
while not Path('recovery.json').exists():
    if time.monotonic() >= deadline:
        sys.exit(3)
    time.sleep(0.01)
"""
        command = [sys.executable, "-c", caller + f"""
outcome, _ = run(shlex.join([sys.executable, '-c', {outer!r},
                            str(os.getpid()) if {terminate!r} else '0']), 15)
print(outcome)
"""]
        return command, shlex.join([sys.executable, "-c", outer, "0"])

    @contextlib.contextmanager
    def abandoned_darwin_jobs(self):
        pid, registrations = json.loads((self.root / "recovery.json").read_text())
        jobs = [(mutation.darwin_job_target(Path(path)), mutation.darwin_scope_link(identity))
                for path, identity in registrations]
        try:
            yield jobs
        finally:
            for target, link in jobs:
                REAL_RUN(["/bin/launchctl", "bootout", target], capture_output=True, timeout=2)
                link.unlink(missing_ok=True)
            with (self.root / "recovery.lock").open() as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    def assert_later_trial_recovers_jobs(self, jobs):
        # The new command itself needs the lock: cleaning only after it runs is too late.
        command = shlex.join([sys.executable, "-c", """
import fcntl
with open('recovery.lock') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
"""])
        with contextlib.chdir(self.root):
            self.assertEqual(self.classify(command), test_mutation_proof.TestOutcome.SURVIVED)
        for target, link in jobs:
            job = REAL_RUN(["/bin/launchctl", "print", target], capture_output=True, timeout=2)
            self.assertNotEqual(job.returncode, 0, f"still registered: {target}")
            self.assertFalse(link.is_symlink(), f"stale registration: {link}")

    @unittest.skipUnless(sys.platform == "darwin", "Darwin launchd recovery")
    def test_later_trial_recovers_interrupted_scoring_jobs(self):
        from factory.gate import timed

        for terminate, expected in ((False, 124), (True, -signal.SIGTERM)):
            with self.subTest(returncode=expected):
                (self.root / "recovery.json").unlink(missing_ok=True)
                command, _ = self.interruptible_darwin_trial(terminate=terminate)
                result = timed(command, cwd=self.root, timeout=3)
                self.assertEqual(result.returncode, expected, result.stdout)
                self.assertNotIn("killed", result.stdout)
                self.assertTrue((self.root / "recovery.json").exists(), "nested job did not start")
                with self.abandoned_darwin_jobs() as jobs:
                    self.assert_later_trial_recovers_jobs(jobs)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin launchd recovery")
    def test_cleanup_deadline_retains_nested_registration_for_retry(self):
        _, command = self.interruptible_darwin_trial(finish=True)

        def lose_outer_bootout_response(args, **kwargs):
            start = time.monotonic()
            result = REAL_RUN(args, **kwargs)
            if args[:2] == ["/bin/launchctl", "bootout"]:
                self.assertEqual(result.returncode, 0, result.stderr)
                time.sleep(max(0, start + kwargs["timeout"] - time.monotonic()))
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return result

        with contextlib.chdir(self.root), \
                mock.patch.object(mutation, "SHARD_CLEANUP_GRACE", 1.0), \
                mock.patch.object(mutation, "DARWIN_CLEANUP_GRACE", 0.25), \
                mock.patch.object(mutation.subprocess, "run", side_effect=lose_outer_bootout_response):
            outcome = self.classify(command)
        self.assertTrue((self.root / "recovery.json").exists(), "nested job did not start")
        with self.abandoned_darwin_jobs() as jobs:
            self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)
            target, link = jobs[0]
            running = REAL_RUN(["/bin/launchctl", "print", target], capture_output=True, timeout=2)
            self.assertTrue(running.returncode != 0 or link.is_symlink(),
                            "an unverified nested job lost its registry entry")
            self.assert_later_trial_recovers_jobs(jobs)

    def test_sigterm_to_coordinator_before_deadline_cannot_certify_survival(self):
        self.module("test_risk_interrupted", [(
            "Path('interrupted.started').touch()\n"
            "os.kill(os.getppid(), signal.SIGTERM)\n"
            "signal.pause()"
        )])
        self.module("test_z_queued", ["Path('queued.ran').touch()"])
        with self.environment(1):
            outcome = self.classify(self.command())
        self.assertTrue((self.root / "interrupted.started").exists())
        self.assertFalse((self.root / "queued.ran").exists())
        self.assertEqual(outcome, test_mutation_proof.TestOutcome.INCOMPETENT)

    def test_class_setup_error_is_a_definitive_failure_not_incomplete(self):
        self.module("test_setup", ["self.assertTrue(True)"])
        path = self.root / "tests/test_setup.py"
        path.write_text(path.read_text().replace(
            "class Cases(unittest.TestCase):\n",
            "class Cases(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        raise RuntimeError('broken setup')\n",
        ))
        process = REAL_RUN(shlex.split(self.command()), capture_output=True,
                           text=True, timeout=15)
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertEqual(self.classify(self.command()), test_mutation_proof.TestOutcome.KILLED)

    def test_parent_sizes_baseline_and_each_mutant_within_cpu_share(self):
        specs = [SimpleNamespace(**{**vars(test_mutation_proof.SPEC), "occurrence": index})
                 for index in range(8)]
        for override, shards, expected_workers in (
            (None, 4, 4), ("4", 4, 4), ("8", 8, 2),
            ("999", 20, 1), ("invalid", 4, 4),
        ):
            with self.subTest(override=override):
                baseline_seen = []
                mutant_seen = []
                allowances = []
                now = [0.0]
                durations = {20: 551.0, 8: 600.0, 4: 700.0, 1: 2285.0}

                def process(command, baseline_seen=baseline_seen, now=now,
                            durations=durations, **kwargs):
                    if command[0] == "env":
                        count = int(kwargs["env"][SHARDS_ENV])
                        baseline_seen.append(count)
                        now[0] += durations[count]
                    return subprocess.CompletedProcess(command, 0, "baseline passed\n", "")

                def tests(_command, timeout, *, shards, mutant_seen=mutant_seen,
                          allowances=allowances, durations=durations):
                    mutant_seen.append(shards)
                    allowances.append(timeout)
                    if durations[shards] >= timeout:
                        return test_mutation_proof.TestOutcome.KILLED, "timeout"
                    return test_mutation_proof.TestOutcome.SURVIVED, ""

                def mutate_and_test(_specs, command, timeout):
                    kind, output = sys.modules["cosmic_ray.mutating"].run_tests(command, timeout)
                    return test_mutation_proof.outcome(kind, output)

                modules = {
                    "attrs": SimpleNamespace(evolve=lambda value, **changes:
                                             SimpleNamespace(**{**vars(value), **changes})),
                    "cosmic_ray": SimpleNamespace(),
                    "cosmic_ray.mutating": SimpleNamespace(mutate_and_test=mutate_and_test),
                    "cosmic_ray.work_item": SimpleNamespace(
                        TestOutcome=test_mutation_proof.TestOutcome),
                }
                env = {key: value for key, value in os.environ.items()
                       if key not in (SHARDS_ENV, mutation.PROOF_ENV, mutation.PROOF_BASE_ENV)}
                env["FACTORY_MUTATION_MAX_WORKERS"] = "4"
                if override is not None:
                    env[SHARDS_ENV] = override
                record = {}
                with contextlib.chdir(self.root), mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.dict(sys.modules, modules), \
                        mock.patch.object(mutation, "WORKERS", 20), \
                        mock.patch.object(mutation, "gate_timeout", return_value=3600), \
                        mock.patch.object(mutation.time, "monotonic", side_effect=lambda now=now: now[0]), \
                        mock.patch.object(mutation, "changed_lines",
                                          return_value={"factory/example.py": {1}}), \
                        mock.patch.object(mutation, "sample", return_value=(specs, len(specs))), \
                        mock.patch.object(mutation.subprocess, "run", side_effect=process), \
                        baseline_popen(process), \
                        mock.patch.object(mutation.shutil, "copytree") as copytree, \
                        mock.patch.object(mutation, "mutant_tests", side_effect=tests), \
                        contextlib.redirect_stdout(io.StringIO()):
                    code = mutation._main([], record, mutation.BASE)
                self.assertEqual(code, 0)
                self.assertEqual(baseline_seen, [shards])
                self.assertEqual(mutant_seen, [shards] * len(specs))
                self.assertEqual(copytree.call_count, expected_workers)
                baseline = durations[shards]
                remaining = 3600 - mutation.RESERVE - baseline
                timeout = min(max(60.0, 3 * baseline), max(baseline, remaining / 4))
                self.assertEqual(allowances, [timeout] * len(specs))
                self.assertLess(baseline, timeout)
                self.assertGreater(durations[1], timeout)
                self.assertEqual(record["survived"], len(specs))
                self.assertEqual((record["killed"], record["timeouts"]), (0, 0))

    def test_real_signal_and_partial_clean_stop_are_incomplete(self):
        for body in ("os.kill(os.getpid(), signal.SIGKILL)", "os._exit(0)",
                     "self._outcome.result.stop()"):
            self.module("test_interrupted", [body, "self.assertTrue(True)"])
            with self.subTest(body=body), self.environment(1):
                command = self.command()
                process = REAL_RUN(shlex.split(command), capture_output=True, text=True, timeout=15)
                self.assertEqual(process.returncode, 3, process.stdout + process.stderr)
                self.assertEqual(self.classify(command), test_mutation_proof.TestOutcome.INCOMPETENT)


if __name__ == "__main__":
    unittest.main()
