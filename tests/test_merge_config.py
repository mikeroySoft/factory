"""Merge policy configuration rejects malformed evidence-selection settings."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config


class MergeConfigTest(unittest.TestCase):
    def load(self, text: str = "") -> config.Config:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / config.CONFIG_NAME).write_text(text + '\n[repo]\nslug = "acme/widgets"\n')
            with mock.patch.object(config, "repo_root", return_value=root), \
                    mock.patch.object(config, "host_config", return_value={}):
                return config.load(root)

    def test_merge_policy_loads_patterns_and_duration(self) -> None:
        cfg = self.load('[merge]\nadvisory_checks = ["coverage*", "CI / lint?", "build[12]"]\n'
                        'queued_check_timeout = "1d2h3m4s"\n')
        self.assertEqual(cfg.merge_advisory_checks, ["coverage*", "CI / lint?", "build[12]"])
        self.assertEqual(cfg.merge_queued_check_timeout, "1d2h3m4s")
        self.assertEqual(cfg.merge_queued_check_timeout_seconds, 93784)
        self.assertEqual(config.unknown_keys(cfg.raw_repo), [])
        self.assertEqual(config.unknown_keys({"merge": {"typo": True}}), ["merge.typo"])

    def test_merge_policy_defaults_and_positive_duration_boundary(self) -> None:
        cfg = self.load()
        self.assertEqual(cfg.merge_advisory_checks, [])
        self.assertEqual(cfg.merge_queued_check_timeout, "6h")
        self.assertEqual(cfg.merge_queued_check_timeout_seconds, 21600)
        for duration, seconds in (("1s", 1), ("0h1s", 1), ("1m", 60),
                                  ("1h", 3600), ("1d", 86400)):
            with self.subTest(duration=duration):
                cfg = self.load(f'[merge]\nqueued_check_timeout = "{duration}"\n')
                self.assertEqual(cfg.merge_queued_check_timeout_seconds, seconds)

    def test_merge_policy_rejects_invalid_schema_and_values(self) -> None:
        invalid = (
            'merge = false', 'merge = []', 'merge = "disabled"',
            '[merge]\nadvisory_checks = "coverage*"',
            '[merge]\nadvisory_checks = {}',
            '[merge]\nadvisory_checks = [1]',
            '[merge]\nadvisory_checks = [false]',
            '[merge]\nadvisory_checks = [""]',
            '[merge]\nadvisory_checks = ["   "]',
        )
        for text in invalid:
            with self.subTest(text=text), self.assertRaisesRegex(config.ConfigError, "merge"):
                self.load(text)
        for value in ('""', '"0s"', '"0h0m"', '"-1h"', '"1.5h"', '"6"',
                      '"1fortnight"', '"1H"', '" 6h"', '"6h "', '"1h 30m"',
                      '6', 'true', '[]', '{}'):
            with self.subTest(value=value), self.assertRaisesRegex(config.ConfigError, "merge.queued_check_timeout"):
                self.load(f'[merge]\nqueued_check_timeout = {value}\n')
