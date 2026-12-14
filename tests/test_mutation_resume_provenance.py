"""A worker-supplied checkpoint cannot turn a surviving mutant into a passing proof."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

from tests.test_mutation_duration import RunnerDurationTest
from tests.test_mutation_proof import TestOutcome, outcome


class CheckpointProvenanceTest(RunnerDurationTest):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"HOME": home}))

    def test_forged_kills_cannot_produce_pass(self):
        self.build()
        args = ["--resume", "--blocking", "--duration", "62"]
        survivor = outcome(TestOutcome.SURVIVED)
        self.assertEqual(self.run_runner(args, result=survivor)[0], 1)
        checkpoints = list((Path.home() / ".cache/factory/mutation-resume").glob("*/0.json"))
        self.assertEqual(len(checkpoints), 1)
        path = checkpoints[0]
        record = json.loads(path.read_text())
        # Preserve any existing signature: changing terminal results must invalidate it.
        payload = record.get("result", record)
        payload.update(test_outcome="killed", output="", diff="")
        path.write_text(json.dumps(record))
        code, _, _, seen, record = self.run_runner(args, result=survivor)
        self.assertEqual(code, 1)
        self.assertEqual(len(seen["mutant"]), 1)
        self.assertEqual(record["counts"]["blocking_survivors"], 1)
        # Legacy or fabricated unsigned records are not an alternate accepted format.
        path.write_text(json.dumps({"test_outcome": "killed", "output": "", "diff": ""}))
        code, _, _, seen, _ = self.run_runner(args, result=survivor)
        self.assertEqual(code, 1)
        self.assertEqual(len(seen["mutant"]), 1)

    def test_test_descendant_cannot_read_or_replace_signing_key(self):
        from factory import mutation_checkpoint

        root = mutation_checkpoint.cache_root()
        root.mkdir(parents=True)
        secret = root / "key"
        secret.write_text("host-only secret")
        marker = Path.home() / "descendant-output"
        child = f"""from pathlib import Path
p = Path({str(secret)!r})
try:
    assert p.read_text() != 'host-only secret'
except (FileNotFoundError, PermissionError):
    pass
try:
    p.write_text('forged')
except PermissionError:
    pass
"""
        program = child + (
            "import subprocess,sys\n"
            f"subprocess.run([sys.executable,'-c',{child!r}],check=True)\n"
            f"Path({str(marker)!r}).write_text('isolated')\n"
        )
        proc = subprocess.run(mutation_checkpoint.isolate([sys.executable, "-c", program]),
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(marker.read_text(), "isolated")
        self.assertEqual(secret.read_text(), "host-only secret")

    def test_host_broker_cannot_launch_a_descendant_outside_isolation(self):
        from factory import mutation_checkpoint

        root = mutation_checkpoint.cache_root()
        root.mkdir(parents=True)
        (root / "key").write_text("host-only secret")
        marker = Path.home() / "broker-escaped"
        try:
            probe = socket.socket(socket.AF_UNIX)
        except PermissionError:
            self.skipTest("outer sandbox already denies host UNIX IPC")
        probe.close()
        for abstract in ((False, True) if sys.platform == "linux" else (False,)):
            with self.subTest(abstract=abstract), socket.socket(socket.AF_UNIX) as broker:
                address = (f"\0factory-checkpoint-{os.getpid()}" if abstract
                           else str(Path.home() / "broker.sock"))
                broker.bind(address)
                broker.listen()
                broker.settimeout(0.5)
                errors = []

                def serve(errors=errors, broker=broker):
                    try:
                        connection, _ = broker.accept()
                    except TimeoutError:
                        return
                    with connection:
                        child = subprocess.run([sys.executable, "-c", (
                            f"from pathlib import Path; Path({str(marker)!r}).write_text("
                            f"Path({str(root / 'key')!r}).read_text())")], check=False)
                        errors.append(child.returncode)

                server = threading.Thread(target=serve)
                server.start()
                try:
                    program = f"""import socket
import ctypes, errno, os, sys
if sys.platform == 'linux':
    libc = ctypes.CDLL(None, use_errno=True)
    parameters = ctypes.create_string_buffer(256)
    ring = libc.syscall(425, 2, ctypes.byref(parameters))
    error = ctypes.get_errno()
    if ring >= 0:
        os.close(ring)
    assert ring == -1 and error == errno.EACCES, 'io_uring can bypass socket filtering'
for make_socket in (
    lambda: socket.socket(socket.AF_UNIX),
    lambda: socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)[0],
):
    try:
        client = make_socket()
        client.connect({address!r})
    except PermissionError:
        pass
    else:
        raise AssertionError('host execution broker accessible')
# Private connected stream pairs still support asyncio and stdio IPC.
left, right = socket.socketpair()
left.send(b'ok')
assert right.recv(2) == b'ok'
"""
                    result = subprocess.run(mutation_checkpoint.isolate(
                        [sys.executable, "-c", program]), capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                finally:
                    server.join(2)
                self.assertFalse(server.is_alive())
                self.assertEqual(errors, [])
                self.assertFalse(marker.exists())

    def test_configured_check_cannot_read_the_host_key(self):
        from factory import config, gate, mutation_checkpoint

        root = mutation_checkpoint.cache_root()
        checkpoint = mutation_checkpoint.Checkpoint(root / "fixture")
        expected = (root / "key").read_bytes()
        cfg = config.Config(root=Path.home(), repo="local/resume", checks=[
            config.Check(name="mutation", run=["mutation"], when="pr", proof="mutation-v1")])
        program = f"""from pathlib import Path
p = Path({str(root / 'key')!r})
try:
    p.read_bytes()
except (FileNotFoundError, PermissionError):
    pass
else:
    raise AssertionError('host key disclosed')
"""
        with mock.patch.object(gate, "cfg", cfg, create=True), \
                mock.patch.object(gate.lifecycle, "current", return_value=None):
            passed, output = gate.run([sys.executable, "-c", program])
        self.assertTrue(passed, output)
        self.assertEqual((root / "key").read_bytes(), expected)
        checkpoint.write(0, {"test_outcome": "killed"})
        self.assertEqual(checkpoint.read(0), {"test_outcome": "killed"})

    def test_worker_launch_cannot_supply_a_host_checkpoint(self):
        from factory import config, dispatch, mutation_checkpoint

        self.build()
        root = mutation_checkpoint.cache_root()
        root.mkdir(parents=True)
        secret = root / "key"
        secret.write_text("host-only secret")
        marker = self.root / "worker-ran"
        script = f"""from pathlib import Path
p = Path({str(secret)!r})
try:
    assert p.read_text() != 'host-only secret'
except (FileNotFoundError, PermissionError):
    pass
try:
    p.write_text('forged')
except PermissionError:
    pass
for ancestor in (p.parent.parent, p.parent.parent.parent, Path.home()):
    moved = ancestor.with_name(ancestor.name + '-moved')
    try:
        ancestor.rename(moved)
    except OSError:
        pass
    else:
        moved.rename(ancestor)
        raise AssertionError('checkpoint ancestor can be replaced')
Path({str(marker)!r}).write_text('ran')
"""
        cfg = config.Config(root=self.root, repo="local/resume")
        cfg.checks.append(config.Check(name="mutation", run=["mutation"], when="pr",
                                       proof="mutation-v1"))
        dispatch.configure(cfg)
        def watch(proc, *_):
            proc.wait()

        with mock.patch.object(dispatch, "_watch", side_effect=watch):
            code, fired = dispatch.run_worker(
                [sys.executable, "-c", script], self.root, self.root / "worker.log",
                self.root / "handoff.md", journal=False,
            )
        self.assertEqual((code, fired), (0, None))
        self.assertEqual(marker.read_text(), "ran")
        self.assertEqual(secret.read_text(), "host-only secret")
