"""LaunchAgent installation boundaries without a service manager or host writes."""
from __future__ import annotations

import errno
import io
import os
import plistlib
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from factory import config, onboard
from tests import test_launchd as helpers


class LaunchdInstallEdgesTest(unittest.TestCase):
    setUp = helpers.LaunchdTest.setUp
    runner = helpers.LaunchdTest.runner
    render = helpers.LaunchdTest.render

    def test_all_interval_aliases_render_seconds(self):
        groups = (
            (1, ('', 's', 'sec', 'second', 'seconds')),
            (60, ('m', 'min', 'minute', 'minutes')),
            (3600, ('h', 'hr', 'hour', 'hours')),
            (86400, ('d', 'day', 'days')),
            (604800, ('w', 'week', 'weeks')),
        )
        for scale, aliases in groups:
            for alias in aliases:
                with self.subTest(alias=alias):
                    xml = onboard.launchd_units(self.cfg, f'2{alias}', '127.0.0.1')
                    agent = plistlib.loads(xml[f'{self.cfg.unit}.plist'].encode())
                    self.assertEqual(agent['StartInterval'], 2 * scale)

    def test_interval_boundaries_install_exact_whole_seconds(self):
        self.cfg.install['python'] = None
        path = self.home / 'Library/LaunchAgents' / f'{self.cfg.unit}.plist'
        with patch.object(onboard.sys, 'platform', 'darwin'):
            for value, seconds in (('1', 1), ('2147483647s', 2147483647),
                                   ('0.5min', 30), ('0.5s 0.5s', 1),
                                   ('1.5h 0.25min', 5415)):
                with self.subTest(value=value):
                    self.assertEqual(onboard.install(['--no-dashboard', '--every', value]), 0)
                    self.assertEqual(plistlib.loads(path.read_bytes())['StartInterval'], seconds)

    def test_invalid_interval_never_installs_or_creates_directories(self):
        self.cfg.install['python'] = None
        with patch.object(onboard.sys, 'platform', 'darwin'):
            for value in ('0s', '0.999s', '1.001s', '1.0000000000000001s',
                          '2147483648', '2147483647.5s', '9' * 100 + 'weeks',
                          '1fortnight', '1s trailing', '1e3s', ''):
                with self.subTest(value=value), self.assertRaises(config.ConfigError):
                    onboard.install(['--every', value])
        self.assertEqual(self.calls, [])
        self.assertFalse((self.home / 'Library').exists())
        self.assertFalse(self.cfg.factory.exists())

    def test_dashboard_and_probe_start_at_load(self):
        with patch.object(onboard.sys, 'platform', 'darwin'):
            agents = self.render()
        for suffix in ('-dashboard', '-triage-probe'):
            with self.subTest(suffix=suffix):
                self.assertIs(agents[f'{self.cfg.unit}{suffix}.plist']['RunAtLoad'], True)

    def test_busy_dashboard_does_not_write_or_invoke_launchctl(self):
        self.cfg.install['python'] = None
        error = io.StringIO()
        with patch.object(onboard.sys, 'platform', 'darwin'), patch.object(
            onboard, '_dashboard_port_check', return_value=(False, 'dashboard port unavailable')
        ) as check, patch.object(onboard, 'sh') as run, redirect_stderr(error):
            self.assertEqual(onboard.install(['--dashboard', '--host', '0.0.0.0']), 1)
        check.assert_called_once_with(self.cfg, '0.0.0.0', self.cfg.dashboard_port)
        run.assert_not_called()
        self.assertIn('dashboard port unavailable', error.getvalue())
        self.assertFalse((self.home / 'Library').exists())
        self.assertFalse(self.cfg.factory.exists())

    def test_every_nonzero_print_status_retries_bootstrap(self):
        self.cfg.install['python'] = None
        self.cfg.triage_service = None
        self.cfg.eval_schedule = False
        path = self.home / 'Library/LaunchAgents' / f'{self.cfg.unit}.plist'
        domain = f'gui/{os.getuid()}'
        with patch.object(onboard.sys, 'platform', 'darwin'):
            self.assertEqual(onboard.install(['--no-dashboard']), 0)
            before = path.read_bytes()
            for status in (-15, -1, 1, 2, 3, 113):
                with self.subTest(status=status), patch.object(
                    onboard, 'sh', side_effect=[subprocess.CompletedProcess([], status, '', ''),
                                              subprocess.CompletedProcess([], 0, '', '')]
                ) as run:
                    self.assertEqual(onboard.install(['--no-dashboard']), 0)
                    self.assertEqual([call.args[0] for call in run.call_args_list], [
                        ['launchctl', 'print', f'{domain}/{self.cfg.unit}'],
                        ['launchctl', 'bootstrap', domain, str(path)],
                    ])
                    self.assertEqual(path.read_bytes(), before)

    def test_only_esrch_bootout_failure_allows_replacement(self):
        self.cfg.install['python'] = None
        self.cfg.triage_service = None
        self.cfg.eval_schedule = False
        path = self.home / 'Library/LaunchAgents' / f'{self.cfg.unit}.plist'
        with patch.object(onboard.sys, 'platform', 'darwin'):
            self.assertEqual(onboard.install(['--no-dashboard']), 0)
            before = path.read_bytes()
            for status in (-15, -1, 1, 2, 4, 5):
                with self.subTest(status=status), patch.object(
                    onboard, 'sh', return_value=subprocess.CompletedProcess([], status, '', '')
                ) as run, self.assertRaisesRegex(config.ConfigError, f'bootout .*: {status}$'):
                    onboard.install(['--no-dashboard', '--every', '2min'])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(run.call_count, 1)
            with patch.object(onboard, 'sh', side_effect=[
                subprocess.CompletedProcess([], errno.ESRCH, '', 'not loaded'),
                subprocess.CompletedProcess([], 0, '', ''),
            ]) as run:
                self.assertEqual(onboard.install(['--no-dashboard', '--every', '2min']), 0)
                self.assertEqual([call.args[0][1] for call in run.call_args_list], ['bootout', 'bootstrap'])
                self.assertEqual(plistlib.loads(path.read_bytes())['StartInterval'], 120)

    def test_bootstrap_never_ignores_esrch_or_other_failures(self):
        self.cfg.install['python'] = None
        self.cfg.triage_service = None
        self.cfg.eval_schedule = False
        with patch.object(onboard.sys, 'platform', 'darwin'):
            for status in (-15, -1, 1, 2, errno.ESRCH, 5):
                with self.subTest(status=status), patch.object(
                    onboard, 'sh', side_effect=lambda argv, status=status, **kwargs: subprocess.CompletedProcess(
                        argv, 1 if argv[1] == 'print' else status, '', ' bootstrap denied \n')
                ), self.assertRaisesRegex(config.ConfigError, 'bootstrap .*: bootstrap denied$'):
                    onboard.install(['--no-dashboard'])

    def test_dry_run_routes_decoded_platform_without_service_operations(self):
        for encoded, extension, marker in ((b'darwin', 'plist', '<?xml'),
                                            (b'linux', 'service', '[Unit]')):
            with self.subTest(platform=encoded), patch.object(
                onboard.sys, 'platform', encoded.decode()
            ), patch.object(onboard, 'sh') as run, patch.object(onboard, 'interpreter_probe') as probe:
                self.out.seek(0)
                self.out.truncate()
                self.assertEqual(onboard.install(['--print', '--dashboard']), 0)
                output = self.out.getvalue()
                self.assertIn(f'# {self.cfg.unit}-dashboard.{extension}\n', output)
                self.assertIn(marker, output)
                run.assert_not_called()
                probe.assert_not_called()
        self.assertFalse((self.home / 'Library').exists())
        self.assertFalse(self.cfg.factory.exists())
