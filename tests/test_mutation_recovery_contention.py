"""Exercise Darwin recovery across independent trial copies and TMPDIRs."""
from __future__ import annotations

import contextlib
import fcntl
import os
import runpy
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve()
MUTATION = HERE.parents[1] / "scripts/mutation.py"
OUTCOMES = SimpleNamespace(KILLED="KILLED", SURVIVED="SURVIVED", INCOMPETENT="INCOMPLETE")


def role(name, *args):
    return [sys.executable, "-B", str(HERE), name, *map(str, args)]


def score(run, command, timeout=25):
    with mock.patch.dict(sys.modules, {
        "cosmic_ray.work_item": SimpleNamespace(TestOutcome=OUTCOMES),
    }):
        return run(shlex.join(command), timeout)


def helper(shared):
    signal.alarm(60)
    with (shared / "helper.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        directory = os.environ["_FACTORY_MUTATION_SHARD_CONTROL"].split(":", 1)[1]
        with (shared / "ready").open("wb", buffering=0) as ready:
            ready.write(os.fsencode(directory) + b"\n")
        with (shared / "stop").open("rb") as stop:
            stop.read(1)


def bootstrap(*command):
    # This replaces only the bootstrap client, not launchd: it still loads the real job.
    # The client inherits exactly the descriptors the scorer passed to launchctl.
    signal.alarm(60)
    print("booting", flush=True)
    sys.stdin.buffer.read(1)
    subprocess.run(command, check=True)
    print("bootstrapped", flush=True)
    sys.stdin.buffer.read()


def actor(mode, shared):
    run = runpy.run_path("scripts/mutation.py")["mutant_tests"]
    if mode == "reap":
        tidy = run.__globals__["tidy_darwin_job"]

        def pause_with_lease(directory, scope, deadline):
            run.__globals__["tidy_darwin_job"] = tidy
            print("leased", flush=True)
            sys.stdin.buffer.read()
            return tidy(directory, scope, deadline)

        run.__globals__["tidy_darwin_job"] = pause_with_lease
    if mode == "bootstrap":
        real_run = subprocess.run

        def pause_bootstrap(command, **kwargs):
            if command[:2] == ["/bin/launchctl", "bootstrap"]:
                command = role("bootstrap", *command)
            return real_run(command, **kwargs)

        subprocess.run = pause_bootstrap
    if mode == "wait":
        flock = fcntl.flock
        attempted = False

        def report_contention(fd, operation):
            nonlocal attempted
            try:
                flock(fd, operation)
            except BlockingIOError:
                if attempted:
                    fcntl.flock = flock
                    print("waiting", flush=True)
                attempted = True
                raise

        fcntl.flock = report_contention
    command = role("helper", shared) if mode in ("own", "bootstrap") else [
        sys.executable, "-c", "pass",
    ]
    if mode in ("contend", "peer", "wait"):
        command = role("probe", shared, mode)
    outcome, output = score(run, command)
    if mode == "reap" and outcome == "INCOMPLETE":
        # The barrier can outlast the original deadline. Finish on a fresh sweep,
        # without extending the deadline of the sweep that acquired the lease.
        outcome, output = score(run, command)
    if outcome == "INCOMPLETE":
        print(output, file=sys.stderr)
    print(outcome, flush=True)


def probe(shared, mode):
    (shared / "ran").touch()
    if mode != "peer":
        with (shared / "helper.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@unittest.skipUnless(sys.platform == "darwin", "Darwin launchd recovery")
class DarwinRecoveryContentionTest(unittest.TestCase):
    def run_isolated(self, scenario):
        from tests.test_mutation_scope import commit, git

        # Keep all inner jobs in a private registry; even a failing assertion leaves
        # the outer job responsible for draining processes and retiring nested jobs.
        with tempfile.TemporaryDirectory(prefix="mutation-contention-") as tmp:
            shared = Path(tmp).resolve()
            owner, contender = shared / "owner", shared / "contender"
            owner.mkdir()
            git(owner, "init", "-q")
            commit(owner, {"scripts/mutation.py": MUTATION.read_text()}, "trial fixture")
            git(owner, "worktree", "add", "-q", "--detach", str(contender))
            for workspace in (owner, contender):
                (workspace / "tmp").mkdir()
            run = runpy.run_path(str(MUTATION))["mutant_tests"]
            result, output = score(run, role("scenario", scenario, shared), 55)
            self.assertEqual(result, "SURVIVED", output)

    def test_contending_sweep_times_out_then_recovers_after_peer_finishes(self):
        self.run_isolated("finished")

    def test_contending_sweep_times_out_then_recovers_after_peer_is_killed(self):
        self.run_isolated("killed")

    def test_waiting_contender_rechecks_when_peer_finishes_within_deadline(self):
        self.run_isolated("wait")

    def test_orphaned_bootstrap_lease_does_not_certify_live_owner(self):
        self.run_isolated("bootstrap")

    def test_live_peer_is_ignored_during_bootstrap_and_while_running(self):
        self.run_isolated("live")

    def read_line(self, pipe):
        self.assertTrue(select.select([pipe], [], [], 15)[0], "actor did not reach its barrier")
        return pipe.readline().strip()

    @contextlib.contextmanager
    def start(self, workspace, mode, shared):
        env = dict(os.environ, TMPDIR=str(workspace / "tmp"))
        with subprocess.Popen(role("actor", mode, shared), cwd=workspace, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()

    def trial(self, workspace, mode, shared):
        with self.start(workspace, mode, shared) as proc:
            out, _ = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, out)
            return out.decode().strip()

    def launchd_status(self, directory):
        target = f"gui/{os.getuid()}/factory.mutation.{directory.name}"
        return subprocess.run(["/bin/launchctl", "print", target], capture_output=True,
                              check=False, timeout=5).returncode

    def assert_active(self, directory, shared):
        self.assertTrue(directory.is_dir(), "unverified registry entry was discarded")
        self.assertEqual(self.launchd_status(directory), 0, "peer job was unloaded")
        with (shared / "helper.lock").open() as lock, self.assertRaises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def assert_lease_busy(self, directory):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def scenario(self, scenario, shared):
        owner_copy, contender_copy = shared / "owner", shared / "contender"
        os.mkfifo(shared / "ready")
        os.mkfifo(shared / "stop")
        boot = scenario in ("bootstrap", "live")
        with contextlib.ExitStack() as stack:
            ready = stack.enter_context(os.fdopen(os.open(shared / "ready", os.O_RDWR), "rb"))
            stop = stack.enter_context(os.fdopen(os.open(shared / "stop", os.O_RDWR), "wb", 0))
            owner = stack.enter_context(self.start(owner_copy, "bootstrap" if boot else "own",
                                                   shared))
            if boot:
                self.assertEqual(self.read_line(owner.stdout), b"booting")
                if scenario == "live":
                    self.assertEqual(self.trial(contender_copy, "peer", shared), "SURVIVED")
                    self.assertTrue((shared / "ran").exists())
                    (shared / "ran").unlink()
                owner.stdin.write(b"1")
                owner.stdin.flush()
                self.assertEqual(self.read_line(owner.stdout), b"bootstrapped")
            registration = self.read_line(ready)
            self.assertTrue(registration, "helper did not publish its registration")
            directory = Path(os.fsdecode(registration))
            self.assert_active(directory, shared)

            if scenario == "live":
                first = self.trial(contender_copy, "peer", shared)
                self.assert_active(directory, shared)
                owner.stdin.close()
                stop.write(b"1")
                self.assertEqual(self.read_line(owner.stdout), b"SURVIVED")
                self.assertEqual(owner.wait(timeout=5), 0)
                self.assertEqual(first, "SURVIVED")
                self.assertTrue((shared / "ran").exists())
            else:
                owner.kill()
                self.assertEqual(owner.wait(timeout=5), -signal.SIGKILL)
                if not boot:
                    if scenario == "killed":
                        (directory / "owner").unlink(missing_ok=True)  # legacy registry entry
                    reaper = stack.enter_context(self.start(owner_copy, "reap", shared))
                    self.assertEqual(self.read_line(reaper.stdout), b"leased")
                self.assert_lease_busy(directory)
                if scenario == "wait":
                    contender = stack.enter_context(self.start(contender_copy, "wait", shared))
                    self.assertEqual(self.read_line(contender.stdout), b"waiting")
                else:
                    first = self.trial(contender_copy, "contend", shared)
                    ran = (shared / "ran").exists()
                self.assert_active(directory, shared)
                if boot:
                    owner.stdin.close()
                    self.assertEqual(self.read_line(owner.stdout), b"")  # client exited
                elif scenario == "killed":
                    reaper.kill()
                    self.assertEqual(reaper.wait(timeout=5), -signal.SIGKILL)
                else:
                    reaper.stdin.close()
                    self.assertEqual(self.read_line(reaper.stdout), b"SURVIVED")
                    self.assertEqual(reaper.wait(timeout=5), 0)
                    self.assertFalse(directory.exists(), "the reaper did not finish recovery")
                if scenario == "wait":
                    self.assertEqual(self.read_line(contender.stdout), b"SURVIVED")
                    self.assertEqual(contender.wait(timeout=5), 0)
                else:
                    (shared / "ran").unlink(missing_ok=True)
                    self.assertEqual(self.trial(contender_copy, "contend", shared), "SURVIVED")
                self.assertTrue((shared / "ran").exists(), "recovery did not run the test command")
            self.assertFalse(directory.exists(), "recovered job retained its registry entry")
            self.assertNotEqual(self.launchd_status(directory), 0, "job is still loaded")
            if scenario not in ("live", "wait"):
                self.assertEqual((first, ran), ("INCOMPLETE", False))


if __name__ == "__main__":
    name, *args = sys.argv[1:]
    if name == "scenario":
        DarwinRecoveryContentionTest().scenario(args[0], Path(args[1]))
    elif name == "actor":
        actor(args[0], Path(args[1]))
    elif name == "helper":
        helper(Path(args[0]))
    elif name == "bootstrap":
        bootstrap(*args)
    elif name == "probe":
        probe(Path(args[0]), args[1])
    else:
        raise ValueError(name)
