"""A worker-supplied checkpoint cannot turn a surviving mutant into a passing proof."""
import json
import os
import subprocess
import sys
import tempfile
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
