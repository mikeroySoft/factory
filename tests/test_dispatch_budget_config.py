"""Acceptance for the repository's dispatcher budget, including after refresh."""

import unittest
from pathlib import Path
from unittest import mock

from factory import config


class DispatchBudgetConfigTest(unittest.TestCase):
    def setUp(self):
        # Mutation copies have local origins; this test only checks repository budgets.
        self.enterContext(mock.patch.object(config, "remote_slug", return_value="acme/widgets"))

    def test_repository_dispatch_budget(self):
        root = Path(__file__).resolve().parents[1]
        # Mutation scratch clones have a local origin; only budget settings are under test.
        self.enterContext(mock.patch.object(config, "remote_slug", return_value="acme/widgets"))
        with mock.patch.object(config, "host_config", return_value={}):
            cfg = config.load(root, worktree=True)
        self.assertEqual(cfg.root, root)
        self.assertEqual(cfg.budget_min, 300)
        self.assertEqual(cfg.exit_grace, 3600)
