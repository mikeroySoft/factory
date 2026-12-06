#!/usr/bin/env python3
"""#571: native import smoke, complete suite, and fail-closed macOS CI policy."""
from __future__ import annotations

import argparse
import importlib
import os
import pkgutil
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TICKET = re.compile(r"#[1-9]\d*\b")


def import_smoke() -> None:
    import factory

    modules = sorted(
        module.name
        for module in pkgutil.walk_packages(factory.__path__, "factory.")
        if module.name != "factory.__main__"
    )
    for name in modules:
        importlib.import_module(name)
        print(f"Imported {name}", flush=True)
    subprocess.run([sys.executable, "-m", "factory", "--help"], cwd=ROOT, check=True)
    print(f"Imported factory and {len(modules)} modules; factory.__main__ --help passed", flush=True)


def run_tests(suite: unittest.TestSuite) -> bool:
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    unexplained = 0
    for test, reason in result.skipped:
        explained = bool(TICKET.search(reason)) and any(
            character.isalpha() for character in TICKET.sub("", reason)
        )
        unexplained += not explained
        print(f"{'SKIP' if explained else 'UNEXPLAINED SKIP'} {test.id()}: {reason}", flush=True)
    print(f"Skipped tests (including platform skips): {len(result.skipped)}", flush=True)
    print(f"Unexplained skips: {unexplained}", flush=True)
    return result.wasSuccessful() and unexplained == 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-macos", action="store_true", help="require MACOS_RESULT=success")
    args = parser.parse_args()
    if args.require_macos:
        result = os.environ.get("MACOS_RESULT", "")
        if result != "success":
            print(f"macOS must succeed; result={result!r}", file=sys.stderr)
            return 1
        return 0

    os.chdir(ROOT)
    import_smoke()
    suite = unittest.TestSuite(
        unittest.TestLoader().discover(directory) for directory in ("tests", "tests/pr_tier")
    )
    return 0 if run_tests(suite) else 1


if __name__ == "__main__":
    raise SystemExit(main())
