"""#566: real selected discovery must not inherit another repository's journal."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle

ROOT = Path(__file__).resolve().parents[1]


class RepositoryJournalIsolationTest(unittest.TestCase):
    def test_selected_real_suite_cannot_write_inherited_journal(self) -> None:
        # Unlike package discovery or the full suite, this supported unittest
        # invocation imports neither tests/__init__.py nor test_factory.py.
        # Keep the complete real tree: no synthetic suite or missing bootstrap.
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "events.jsonl"
            before = b'{"event":"sentinel"}\n'
            journal.write_bytes(before)
            context = json.dumps({
                "schema_version": 1, "path": str(journal), "ticket": 566,
                "root_execution_id": "operator-root", "parent_execution_id": "operator-worker",
            })
            result = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests",
                 "-p", "test_dispatch_identity.py", "-k", "test_reviewer_gets_no_github_credential"],
                cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
                env={**os.environ, lifecycle.CONTEXT_ENV: context,
                     "XDG_CONFIG_HOME": directory, "PYTHONPATH": str(ROOT)},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(journal.read_bytes(), before)

    def test_configuring_same_root_preserves_worker_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ), \
                patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="local/same-root")
            journal = cfg.factory / "events.jsonl"
            context = json.dumps({
                "schema_version": 1, "path": str(journal), "ticket": 566,
                "root_execution_id": "operator-root", "parent_execution_id": "operator-worker",
            })
            os.environ[lifecycle.CONTEXT_ENV] = context
            dispatch.configure(cfg)
            with lifecycle.scope(journal, "review"):
                pass
            rows = lifecycle.read_events(journal)
            self.assertEqual([r["kind"] for r in rows], ["enter", "exit"])
            self.assertEqual({r["parent_execution_id"] for r in rows}, {"operator-worker"})
            self.assertEqual({r["ticket"] for r in rows}, {566})
            self.assertEqual(os.environ[lifecycle.CONTEXT_ENV], context)

    def test_selected_unconfigured_scope_keeps_foreign_journal_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "events.jsonl"
            before = b'{"event":"sentinel"}\n'
            journal.write_bytes(before)
            context = json.dumps({
                "schema_version": 1, "path": str(journal), "ticket": 566,
                "root_execution_id": "operator-root", "parent_execution_id": "operator-worker",
            })
            # Capture the existing test's fixture before its normal cleanup;
            # neither suite bootstrap nor dispatch.configure runs in this child.
            command = """
import json
import os
import tempfile
import unittest
from pathlib import Path
from factory import lifecycle

fixtures = []
class CapturedDirectory(tempfile.TemporaryDirectory):
    def __exit__(self, *args):
        journal = Path(self.name) / "events.jsonl"
        fixtures.append(lifecycle.read_events(journal))
        return super().__exit__(*args)

tempfile.TemporaryDirectory = CapturedDirectory
before = os.environ[lifecycle.CONTEXT_ENV]
program = unittest.main(module=None, argv=[
    "unittest", "discover", "-s", "tests", "-p", "test_subprocess_encoding.py",
    "-k", "test_lifecycle_run_replaces_non_utf8_output",
], exit=False)
print(json.dumps({"fixtures": fixtures,
                  "environment_preserved": os.environ[lifecycle.CONTEXT_ENV] == before,
                  "tests_run": program.result.testsRun}))
raise SystemExit(not program.result.wasSuccessful())
"""
            result = subprocess.run(
                [sys.executable, "-c", command], cwd=ROOT, capture_output=True,
                text=True, timeout=30, check=False,
                env={**os.environ, lifecycle.CONTEXT_ENV: context,
                     "XDG_CONFIG_HOME": directory, "PYTHONPATH": str(ROOT)},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(journal.read_bytes(), before)
            report = json.loads(result.stdout)
            self.assertEqual(report["tests_run"], 1)
            self.assertTrue(report["environment_preserved"])
            self.assertEqual(len(report["fixtures"]), 1)
            rows = report["fixtures"][0]
            self.assertEqual([row["kind"] for row in rows],
                             ["enter", "handoff", "child_start", "child_exit", "exit"])
            self.assertEqual({row["stage"] for row in rows}, {"dispatch"})
            self.assertEqual({row["parent_execution_id"] for row in rows}, {None})
            self.assertEqual({row["ticket"] for row in rows}, {None})

    def test_foreign_nested_scope_does_not_commit_lazy_parent(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
            os.environ.pop(lifecycle.CONTEXT_ENV, None)
            live = Path(directory) / "live.jsonl"
            fixture = Path(directory) / "fixture.jsonl"
            before = b'{"event":"sentinel"}\n'
            live.write_bytes(before)
            with lifecycle.scope(live, "dispatcher", dispatcher=True, lazy=True) as parent:
                with lifecycle.scope(fixture, "fixture", ticket=7) as child:
                    self.assertIsNone(child.parent_execution_id)
                    self.assertIsNone(child.dispatcher_run_id)
                    self.assertEqual(child.root_execution_id, child.execution_id)
                self.assertIs(lifecycle.current(), parent)
            self.assertEqual(live.read_bytes(), before)
            self.assertEqual([row["kind"] for row in lifecycle.read_events(fixture)], ["enter", "exit"])

    def test_foreign_configuration_preserves_same_journal_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ), \
                patch.dict(dispatch.__dict__):
            journal = Path(directory) / "events.jsonl"
            alias = Path(directory) / "journal-link"
            alias.symlink_to(journal)
            context = json.dumps({
                "schema_version": 1, "path": str(alias), "ticket": 566,
                "dispatcher_run_id": "operator-dispatcher",
                "root_execution_id": "operator-root", "parent_execution_id": "operator-worker",
            })
            os.environ[lifecycle.CONTEXT_ENV] = context
            dispatch.configure(config.Config(root=Path(directory) / "other", repo="local/other"))
            with lifecycle.scope(journal, "review") as execution:
                with lifecycle.scope(alias, "nested") as nested:
                    self.assertEqual(nested.parent_execution_id, execution.execution_id)
            rows = lifecycle.read_events(journal)
            self.assertEqual({row["root_execution_id"] for row in rows}, {"operator-root"})
            self.assertEqual({row["dispatcher_run_id"] for row in rows}, {"operator-dispatcher"})
            self.assertEqual({row["ticket"] for row in rows}, {566})
            self.assertEqual(rows[0]["parent_execution_id"], "operator-worker")
            self.assertEqual(os.environ[lifecycle.CONTEXT_ENV], context)
