"""Linux subreapers must collect exited orphans before the test process exits."""
import os
import shlex
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from scripts import mutation
from tests.test_mutation_proof import TestOutcome

PROBE = '''
import os, signal, subprocess, sys, time

def orphan(live):
    return int(subprocess.check_output([sys.executable, '-I', '-S', '-c', """
import os, signal, sys
pid = os.fork()
if pid:
    print(pid)
else:
    os.close(1)
    if sys.argv[1] == 'True':
        signal.alarm(10)
        signal.pause()
    os._exit(42)
""", str(live)]))

if sys.argv[1] == 'grace':
    fd = int(os.environ['_FACTORY_MUTATION_SHARD_CONTROL'].split(':', 1)[0])
    signals = {signal.SIGUSR1}
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    os.pwrite(fd, b'R', 0)
    signal.sigwait(signals)

live = orphan(True)
exited = orphan(False)
deadline = time.monotonic() + 2
while True:
    try:
        os.kill(exited, 0)
    except ProcessLookupError:
        break
    if time.monotonic() >= deadline:
        raise AssertionError('exited orphan was not reaped during the wait')
    time.sleep(0.01)

with open(f'/proc/{live}/stat') as status:
    assert status.read().rpartition(') ')[2].split()[0] != 'Z', 'live orphan was killed'
print(live)
if sys.argv[1] == 'grace':
    os.pwrite(fd, b'D', 0)
'''


@unittest.skipUnless(sys.platform == "linux", "Linux subreaper ownership")
class MutationLiveReapingTest(unittest.TestCase):
    def run_probe(self, phase, timeout):
        command = shlex.join([sys.executable, "-I", "-S", "-c", PROBE, phase])
        with mock.patch.dict(sys.modules, {
            "cosmic_ray.work_item": SimpleNamespace(TestOutcome=TestOutcome),
        }):
            return mutation.mutant_tests(command, timeout)

    def test_reaps_exited_orphan_during_run_and_live_orphan_before_scoring(self):
        outcome, output = self.run_probe("normal", 8)
        self.assertEqual(outcome, TestOutcome.SURVIVED, output)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(output), 0)

    def test_reaps_exited_orphan_during_timeout_grace(self):
        self.assertEqual(self.run_probe("grace", 1), (TestOutcome.KILLED, "timeout"))
