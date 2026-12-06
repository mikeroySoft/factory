"""Required launchd review regressions: cancellation never becomes a failed pass."""
from __future__ import annotations

import errno
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import cli, config, dispatch, lifecycle, onboard
from tests.interrupts import deliverable_sigint


class LaunchdReviewTest(unittest.TestCase):
    def test_terminated_command_waits_for_dispatcher_cancellation(self):
        """A child can observe a group stop before its dispatcher's main thread."""
        self.addCleanup(dispatch._CANCEL.clear)
        for signum in (signal.SIGINT, signal.SIGTERM):
            for shell_status in (False, True):
                for check in (False, True):
                    with self.subTest(signal=signum, shell_status=shell_status, check=check):
                        dispatch._CANCEL.clear()
                        code = (f'raise SystemExit({128 + signum})' if shell_status else
                                f'import os, signal; signal.signal({signum}, signal.SIG_DFL); os.kill(os.getpid(), {signum})')
                        with tempfile.TemporaryDirectory() as tmp, lifecycle.scope(
                            Path(tmp) / 'events.jsonl', 'dispatch'
                        ), patch.object(dispatch._CANCEL, 'wait', side_effect=lambda _: dispatch._CANCEL.set()), \
                                self.assertRaises(KeyboardInterrupt):
                            dispatch.run([sys.executable, '-c', code], check=check)

    def test_missing_native_observer_preserves_fail_closed_port_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
            cfg = config.Config(Path(tmp), 'acme/widgets')
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            port = listener.getsockname()[1]
            for missing in ('launchctl', 'lsof'):
                def observe(argv, missing=missing):
                    if argv[0] == missing:
                        raise FileNotFoundError(errno.ENOENT, 'No such file', missing)
                    return subprocess.CompletedProcess(argv, 0, 'pid = 123\n', '')
                with self.subTest(missing=missing), patch.object(onboard.sys, 'platform', 'darwin'), patch.object(
                    onboard, 'sh', side_effect=observe
                ):
                    ok, detail = onboard._dashboard_port_check(cfg, '127.0.0.1', port)
                    self.assertFalse(ok)
                    self.assertIn('is in use by an unknown process (`ss` is not available on this platform)', detail)
                    self.assertIn(missing, detail)
                    self.assertNotIn('Errno', detail)
                    self.assertNotIn('No such file', detail)

    def test_interrupt_wrapper_stops_phase_and_descendant_before_watch(self):
        script = textwrap.dedent('''
            import json, os, signal, subprocess, sys, time
            from pathlib import Path
            from unittest.mock import patch
            from factory import onboard
            mode, phase, directory, number = sys.argv[1:]
            root, signum = Path(directory), int(number)
            if mode == 'descendant':
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                (root / 'descendant.ready').touch()
                time.sleep(60)
            elif mode == phase:
                child = subprocess.Popen([sys.executable, __file__, 'descendant', phase, directory, number])
                (root / 'descendant.pid').write_text(str(child.pid))
                (root / 'phase.pid').write_text(str(os.getpid()))
                signal.signal(signum, lambda *_: sys.exit(0))
                while not (root / 'descendant.ready').exists():
                    time.sleep(.01)
                (root / 'ready').touch()
                time.sleep(60)
            elif mode == 'watch':
                def alive(pid):
                    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)],
                                           capture_output=True, text=True).stdout.strip()
                    return bool(state) and not state.startswith('Z')
                deadline = time.monotonic() + 1
                descendant = int((root / 'descendant.pid').read_text())
                while alive(descendant) and time.monotonic() < deadline:
                    time.sleep(.01)
                os.kill(os.getppid(), signum)  # A repeated interrupt must not abort watch.
                time.sleep(.02)
                (root / 'watch.json').write_text(json.dumps({
                    'phase_alive': alive(int((root / 'phase.pid').read_text())),
                    'descendant_alive': alive(descendant),
                    **{k: os.environ[k] for k in ('SERVICE_RESULT', 'EXIT_CODE', 'EXIT_STATUS')},
                }))
            elif mode == 'wrapper':
                popen = subprocess.Popen
                def launch(argv, **kwargs):
                    return popen([sys.executable, __file__, argv[4], phase, directory, number], **kwargs)
                previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
                with patch.object(onboard.subprocess, 'Popen', side_effect=launch):
                    status = onboard.pass_main([])
                assert previous == {s: signal.getsignal(s) for s in previous}
                sys.exit(status)
        ''')
        for signum in (signal.SIGINT, signal.SIGTERM):
            for phase in ('triage', 'dispatch'):
                with self.subTest(signal=signum, phase=phase), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    source = root / 'interrupt_pass.py'
                    source.write_text(script)
                    with deliverable_sigint():
                        proc = subprocess.Popen(
                            [sys.executable, str(source), 'wrapper', phase, tmp, str(signum)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])},
                            start_new_session=True,
                        )
                    try:
                        deadline = time.monotonic() + 5
                        while not (root / 'ready').exists() and proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(.01)
                        self.assertTrue((root / 'ready').exists(), 'phase did not start')
                        proc.send_signal(signum)
                        _, stderr = proc.communicate(timeout=5)
                        self.assertEqual(proc.returncode, 128 + signum, stderr)
                        self.assertEqual(json.loads((root / 'watch.json').read_text()), {
                            'phase_alive': False, 'descendant_alive': False,
                            'SERVICE_RESULT': 'signal', 'EXIT_CODE': 'killed', 'EXIT_STATUS': str(signum),
                        })
                    finally:
                        for name in ('phase.pid', 'descendant.pid'):
                            if (root / name).exists():
                                with suppress(ProcessLookupError):
                                    os.kill(int((root / name).read_text()), signal.SIGKILL)
                        with suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        proc.communicate()

    def test_watch_receives_exact_dispatch_status_and_cannot_replace_it(self):
        real_run = subprocess.run
        real_popen = subprocess.Popen
        for status in (-1, 0, 1, 7):
            calls = []
            def launch(argv, status=status, calls=calls, **_):
                calls.append(argv[4])
                return SimpleNamespace(wait=lambda: 9 if argv[4] == 'triage' else status)
            # Run a real failing watch, so check=True would incorrectly raise.
            def watch(argv, status=status, **kwargs):
                self.assertEqual(argv[4], 'watch')
                self.assertEqual({k: kwargs['env'][k] for k in ('SERVICE_RESULT', 'EXIT_CODE', 'EXIT_STATUS')}, {
                    'SERVICE_RESULT': 'signal' if status < 0 else 'success' if status == 0 else 'exit-code',
                    'EXIT_CODE': 'killed' if status < 0 else 'exited', 'EXIT_STATUS': str(abs(status)),
                })
                with patch.object(onboard.subprocess, 'Popen', real_popen):
                    return real_run([sys.executable, '-c', 'raise SystemExit(9)'], **kwargs)
            with self.subTest(status=status), patch.object(onboard.drain, 'main', return_value=0), patch.object(
                onboard.subprocess, 'Popen', side_effect=launch
            ), patch.object(onboard.subprocess, 'run', side_effect=watch):
                self.assertEqual(cli.main(['pass']), 128 - status if status < 0 else status)
            self.assertEqual(calls, ['triage', 'dispatch'])

    def test_watch_records_failed_launch_even_if_no_child_was_created(self):
        with patch.object(onboard.drain, 'main', return_value=0), patch.object(
            onboard.subprocess, 'Popen', side_effect=FileNotFoundError('python missing')
        ), patch.object(onboard.subprocess, 'run') as watch, self.assertRaises(FileNotFoundError):
            cli.main(['pass'])
        self.assertEqual({k: watch.call_args.kwargs['env'][k] for k in ('SERVICE_RESULT', 'EXIT_CODE', 'EXIT_STATUS')}, {
            'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '1',
        })
