"""Acceptance for the repository's dispatcher budget, including after refresh."""

import unittest
from pathlib import Path
from unittest import mock

from factory import config


class DispatchBudgetConfigTest(unittest.TestCase):
    def test_repository_dispatch_budget(self):
        root = Path(__file__).resolve().parents[1]
        with mock.patch.object(config, "host_config", return_value={}):
            cfg = config.load(root, worktree=True)
        self.assertEqual(cfg.root, root)
        self.assertEqual(cfg.budget_min, 300)
        self.assertEqual(cfg.exit_grace, 3600)
