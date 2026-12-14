"""Installed gates and base-pinned producers must agree without narrowing scope."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from factory import gate, mutation_scope
from tests.test_mutation_proof import record
from tests.test_mutation_scope import Fixture, build_repo

HELPER = Path(mutation_scope.__file__).read_text()
# A tiny trusted fixture producer: scope computation and record transport are real;
# mutant execution is deliberately outside this scope-version regression.
PRODUCER = """import json, os
from factory import mutation_scope
scope = mutation_scope.compute(os.environ['FACTORY_MUTATION_PROOF_BASE'])
record = json.loads(RECORD)
record['scope'] = scope.receipt()
record['files'] = sorted(scope.lines)
with open(os.environ['FACTORY_MUTATION_PROOF'], 'w') as stream:
    json.dump(record, stream)
""".replace("RECORD", repr(json.dumps(record())))


class MutationResumeScopeTest(Fixture):
    def build(self, helper=HELPER):
        self.base, self.head = build_repo(self.root, {
            "factory/__init__.py": "",
            "factory/mutation_scope.py": helper,
            "scripts/mutation.py": PRODUCER,
            "factory/example.py": "value = 0\n",
            "scripts/example.py": "value = 0\n",
        }, {
            "factory/example.py": "value = 1\nvalue2 = 2\n",
            "scripts/example.py": "".join(f"value{i} = {i}\n" for i in range(57)),
            # Executing the HEAD producer instead of base would abort the check.
            "scripts/mutation.py": "raise RuntimeError('untrusted head producer executed')\n",
        })

    def run_proof(self):
        def execute(cmd, proof_path=None, proof_base=None, **kwargs):
            return subprocess.run(cmd, capture_output=True, text=True, check=False, env={
                **os.environ, gate.MUTATION_PROOF_ENV: str(proof_path),
                gate.MUTATION_PROOF_BASE_ENV: proof_base,
            })

        with contextlib.chdir(self.root), mock.patch.object(gate, "timed", execute):
            return gate._proof_run([sys.executable, "scripts/mutation.py"], self.base)

    def test_old_installed_policy_uses_new_base_full_sixty_line_scope(self):
        self.build()
        with mock.patch.object(mutation_scope, "PATHSPEC", ("factory/*.py",)):
            self.assertEqual(mutation_scope.compute(self.base, self.root).line_count, 2)
            output, status, why, scope = self.run_proof()
        self.assertEqual(status, "PASS", (output, why))
        self.assertEqual(scope.line_count, 60)  # factory + scripts, including replaced producer
        self.assertIn("scripts/example.py", scope.lines)
        self.assertIn("scripts/mutation.py", scope.lines)

    def test_old_base_cannot_silently_narrow_new_installed_policy(self):
        self.build(HELPER.replace('PATHSPEC = ("factory/*.py", "scripts/*.py")',
                                  'PATHSPEC = ("factory/*.py",)'))
        with mock.patch.object(gate, "_trusted_mutation_command",
                               side_effect=AssertionError("producer ran")):
            _, status, why, scope = self.run_proof()
        self.assertEqual(status, "FAIL")
        self.assertIn("does not cover the installed gate's mutation policy", why)
        self.assertIsNone(scope)

    def test_missing_base_helper_does_not_import_head(self):
        self.base, self.head = build_repo(self.root, {
            "factory/__init__.py": "", "scripts/mutation.py": PRODUCER,
            "factory/example.py": "value = 0\n",
        }, {"factory/example.py": "value = 1\n",
            "factory/mutation_scope.py": "raise RuntimeError('head helper executed')\n"})
        _, status, why, _ = self.run_proof()
        self.assertEqual(status, "FAIL")
        self.assertIn("trusted mutation producer unavailable", why)

    def test_helperless_record_fixture_keeps_placeholder_contract(self):
        self.base, self.head = build_repo(self.root,
            {"factory/example.py": "value = 0\n"},
            {"factory/example.py": "value = 1\n"})

        def complete(cmd, proof_path=None, proof_base=None):
            scope = mutation_scope.compute(proof_base)
            proof_path.write_text(json.dumps(record(scope=scope.receipt())))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with contextlib.chdir(self.root), mock.patch.object(gate, "timed", complete):
            _, status, why, _ = gate._proof_run(["mutation"], self.base)
        self.assertEqual(status, "PASS", why)
