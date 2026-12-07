"""Unmeasured Darwin ABIs retain process identity without reading native structs."""
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from factory import darwin_observer, lifecycle, platform_identity, runtime_events

BOOT = "11111111-2222-3333-4444-555555555555"
START = "Wed Nov  4 17:15:00 2026"
TICKS = int(datetime(2026, 11, 4, 17, 15, tzinfo=UTC).timestamp())


class DarwinPsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(platform_identity.sys, "platform", "darwin"))
        self.enterContext(patch.object(darwin_observer, "installed", return_value=None))
        self.enterContext(patch.object(darwin_observer.platform, "machine", return_value="arm64"))
        self.enterContext(patch.object(darwin_observer.platform, "mac_ver", return_value=("26.7.2", (), "")))
        self.enterContext(patch.object(platform_identity, "boot_id", return_value=BOOT))
        self.enterContext(patch.object(platform_identity, "host_id", return_value="host"))
        self.enterContext(patch.object(darwin_observer, "_lib", side_effect=AssertionError("unmeasured ABI")))
        self.reply = subprocess.CompletedProcess([], 0, f"{START} 1 {os.getuid()} S+\n", "")
        self.real_run = subprocess.run
        self.probe = self.enterContext(patch("subprocess.run", return_value=self.reply))

    def test_macos_26_7_2_identity_reaches_lifecycle_and_passive_reader(self):
        identity = lifecycle._identity(os.getpid())
        self.assertEqual(identity, {
            "pid": os.getpid(), "boot_id": BOOT, "start_ticks": TICKS,
            "pid_namespace": "darwin", "ppid": 1, "uid": os.getuid(), "state": "S",
        })
        self.assertEqual(lifecycle._process_state(identity), "alive")
        self.assertEqual(runtime_events._Observation([]).process_state(identity), "alive")
        args, kwargs = self.probe.call_args
        self.assertEqual(args[0], ["/bin/ps", "-o", "lstart=,ppid=,uid=,stat=", "-p", str(os.getpid())])
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")
        self.assertEqual(kwargs["env"]["TZ"], "UTC")
        self.assertEqual(kwargs["timeout"], 2)

    def test_reuse_and_zombie_are_dead_but_changed_uid_is_unknown(self):
        identity = lifecycle._identity(os.getpid())
        for output, expected in (
            (f"Wed Nov  4 17:16:00 2026 1 {os.getuid()} S\n", "dead"),
            (f"{START} 1 {os.getuid()} Z\n", "dead"),
            (f"{START} 1 {os.getuid() + 1} S\n", "unknown"),
        ):
            with self.subTest(output=output):
                self.reply.stdout = output
                self.assertEqual(lifecycle._process_state(identity), expected)

    def test_failed_fallback_does_not_prove_death(self):
        identity = lifecycle._identity(os.getpid())
        for result in (
            subprocess.CompletedProcess([], 1, "", "permission denied"),
            subprocess.CompletedProcess([], 0, "malformed", ""),
            subprocess.CompletedProcess([], 0, f"{START} -1 0 S", ""),
            subprocess.CompletedProcess([], 0, f"{START} 1 -1 S", ""),
            subprocess.CompletedProcess([], 0, f"{START} 1 0 ?", ""),
            subprocess.CompletedProcess([], 0, self.reply.stdout, "warning"),
        ):
            with self.subTest(result=result):
                self.probe.return_value = result
                self.assertEqual(lifecycle._process_state(identity), "unknown")
        for error in (PermissionError(), UnicodeError(), subprocess.TimeoutExpired("ps", 2)):
            with self.subTest(error=error):
                self.probe.side_effect = error
                self.assertEqual(lifecycle._process_state(identity), "unknown")

    def test_absence_requires_visible_observer_and_reconciles_interruption(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}):
            path = Path(directory) / "events.jsonl"
            execution = lifecycle.Execution(path, "worker")
            execution.process = lifecycle._identity(424242)
            execution.emit("enter")
            missing = subprocess.CompletedProcess([], 1, "", "")
            def probe(args, **kwargs):
                return missing if args[-1] == "424242" else self.reply
            self.probe.side_effect = probe
            self.assertEqual(lifecycle.observe(path)[0]["state"], "interrupted")
            self.probe.side_effect = None
            self.probe.return_value = missing
            self.assertEqual(lifecycle._process_state(execution.process), "unknown")

    def test_missing_boot_and_invalid_pid_do_not_spawn(self):
        with patch.object(platform_identity, "boot_id", return_value=None):
            self.assertIsNone(lifecycle._identity(os.getpid())["start_ticks"])
        for pid in (0, -1, True, "42"):
            with self.subTest(pid=pid), self.assertRaises((OSError, ValueError)):
                platform_identity.process(pid)
        self.probe.assert_not_called()

    def test_measured_abi_keeps_native_path_and_native_failures(self):
        with patch.object(darwin_observer.platform, "mac_ver", return_value=("27.2", (), "")), \
                patch.object(darwin_observer, "native_process", side_effect=OSError("native failure")) as native:
            with self.assertRaisesRegex(OSError, "native failure"):
                platform_identity.process(42)
            native.assert_called_once_with(42, BOOT)
        self.probe.assert_not_called()

    def test_init_identity_accepts_epoch_root_and_zero_parent(self):
        self.reply.stdout = "Thu Jan  1 00:00:00 1970 0 0 S+\n"
        identity = platform_identity.process(1)
        self.assertEqual(identity, {
            "pid": 1, "boot_id": BOOT, "start_ticks": 0,
            "pid_namespace": "darwin", "ppid": 0, "uid": 0, "state": "S",
        })
        self.assertEqual(lifecycle._process_state(identity), "alive")

    def test_invalid_rows_cannot_become_process_identities(self):
        for output in (
            f"{START} 1 0",  # Missing state.
            f"{START} 1 0 S extra",  # Ambiguous extra column.
            "Wed Dec 31 23:59:59 1969 1 0 S",  # Negative start time.
            f"{START} -1 0 S",
            f"{START} 1 -1 S",
        ):
            with self.subTest(output=output):
                self.reply.stdout = output
                with self.assertRaises(ValueError):
                    platform_identity.process(42)
                self.assertIsNone(lifecycle._identity(42)["start_ticks"])

    def test_probe_status_errors_are_unknown_even_with_visible_observer(self):
        identity = lifecycle._identity(424242)
        for result in (
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 2, "", ""),
            subprocess.CompletedProcess([], -1, "", ""),
            subprocess.CompletedProcess([], -1, self.reply.stdout, ""),
            subprocess.CompletedProcess([], 1, self.reply.stdout, ""),
            subprocess.CompletedProcess([], 1, "", "permission denied"),
            subprocess.CompletedProcess([], 0, self.reply.stdout, "warning"),
        ):
            with self.subTest(result=result):
                self.probe.side_effect = lambda args, result=result, **kwargs: (
                    result if args[-1] == "424242" else self.reply)
                self.assertEqual(lifecycle._process_state(identity), "unknown")
                self.assertEqual(runtime_events._Observation([]).process_state(identity), "unknown")

    def test_numeric_impostor_cannot_spawn_or_create_an_identity(self):
        class NumericType(type):
            def __eq__(cls, other):
                return other is int

        class NumericPid(metaclass=NumericType):
            def __le__(self, other):
                return False

        with self.assertRaises(ValueError):
            platform_identity.process(NumericPid())
        self.probe.assert_not_called()

    def test_real_subprocess_capture_text_and_missing_process_contract(self):
        # Exercise subprocess.run itself: CompletedProcess mocks ignore its options.
        for code, output in ((0, self.reply.stdout), (1, "")):
            with self.subTest(returncode=code):
                script = f"import sys; sys.stdout.write({output!r}); sys.exit({code})"
                self.probe.side_effect = lambda args, script=script, **kwargs: self.real_run(
                    [sys.executable, "-c", script], **kwargs)
                if code:
                    with self.assertRaises(ProcessLookupError):
                        platform_identity.process(42)
                else:
                    self.assertEqual(platform_identity.process(42), {
                        "pid": 42, "boot_id": BOOT, "start_ticks": TICKS,
                        "pid_namespace": "darwin", "ppid": 1,
                        "uid": os.getuid(), "state": "S",
                    })

    def test_missing_or_invalid_boot_identity_cannot_spawn(self):
        for boot in (None, "", 42):
            with (
                self.subTest(boot=boot),
                patch.object(platform_identity, "boot_id", return_value=boot),
                self.assertRaises(OSError),
            ):
                platform_identity.process(42)
        self.probe.assert_not_called()
