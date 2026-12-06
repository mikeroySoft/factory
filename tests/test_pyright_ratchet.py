from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/pyright_ratchet.py"
BAD = 'def lower(value: str | None) -> str:\n    return value.lower()\n'


class PyrightRatchetTest(unittest.TestCase):
    def test_touched_optional_access_and_monotone_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                     "-c", "commit.gpgsign=false", *args], cwd=root, env=env, text=True,
                ).strip()

            def check(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(SCRIPT), "--base", "base", *args],
                    cwd=root, env=env, text=True, capture_output=True, check=False,
                )

            def expect(status: int, *args: str) -> str:
                result = check(*args)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                return result.stdout + result.stderr

            git("init", "-q")
            (root / "pyrightconfig.json").write_text(json.dumps({
                "typeCheckingMode": "standard", "pythonVersion": "3.11", "include": ["."],
            }))
            (root / "untouched.py").write_text(BAD)
            (root / "touched.py").write_text(BAD)
            git("add", ".")
            git("commit", "-qm", "fixture before ratchet")
            git("tag", "base")
            expect(0, "--write-baseline")
            baseline = root / "pyright-baseline.json"
            original = baseline.read_text()
            git("add", ".")
            git("commit", "-qm", "initial baseline")
            git("tag", "-f", "base")

            # Line shifts preserve an existing error; untouched debt does not block.
            (root / "touched.py").write_text("# shifted\n" + BAD)
            expect(0)
            # An identical second occurrence cannot consume the same allowance twice.
            (root / "touched.py").write_text(BAD + BAD.replace("def lower", "def other"))
            self.assertIn("reportOptionalMemberAccess", expect(1))
            # Neither normal checking nor the update command may buy new allowances.
            data = json.loads(original)
            data["diagnostics"][0]["count"] += 1
            baseline.write_text(json.dumps(data))
            self.assertIn("baseline grew", expect(1))
            self.assertIn("baseline grew", expect(1, "--write-baseline"))
            baseline.write_text(original)
            # A different expression with the same rule/message is also new.
            (root / "touched.py").write_text(BAD.replace("value.lower()", "(value).lower()"))
            self.assertIn("reportOptionalMemberAccess", expect(1))
            # New untracked files are checked before the worker commits them.
            (root / "touched.py").write_text(BAD)
            (root / "new.py").write_text(BAD)
            self.assertIn("new.py", expect(1))
            (root / "new.py").unlink()
            # Fixing an error can remove its allowance, but not restore it later.
            (root / "touched.py").write_text(BAD.replace("str | None", "str"))
            expect(0, "--write-baseline")
            self.assertLess(len(json.loads(baseline.read_text())["diagnostics"]),
                            len(json.loads(original)["diagnostics"]))
            git("add", ".")
            git("commit", "-qm", "shrink baseline")
            git("tag", "-f", "base")
            baseline.write_text(original)
            self.assertIn("baseline grew", expect(1))
            baseline.unlink()
            self.assertIn("baseline", expect(1))


if __name__ == "__main__":
    unittest.main()
