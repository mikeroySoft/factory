#!/usr/bin/env python3
"""Profile real idle pass mains against local GitHub/process adapters."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from factory import cli, lifecycle, pass_profile

GH = r'''#!__PYTHON__
import json, os, sys
from pathlib import Path
state = json.loads(Path(os.environ["IDLE_PROFILE_STATE"]).read_text())
a = sys.argv[1:]
if a == ["api", "rate_limit"]:
    value = {"resources": {name: {"remaining": 5000, "reset": 0} for name in ("graphql", "core")}}
elif a[:3] == ["api", "--paginate", "--slurp"]:
    value = [[]]
elif a[:2] == ["pr", "list"]:
    value = state["prs"]
elif a[:2] == ["issue", "list"]:
    value = []
elif a[:2] == ["api", "user"]:
    value = {"login": "fixture-bot"}
elif a and a[0] == "api":
    value = []
else:
    raise SystemExit("unexpected fixture gh call: " + repr(a))
print(json.dumps(value, separators=(",", ":")))
'''

SYSTEMCTL = "#!/bin/sh\nexit 0\n"


def _run(command: list[str], cwd: Path) -> None:
    subprocess.run(command, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _fixture(root: Path, rows: int, prs: int) -> tuple[Path, dict[str, str]]:
    repo = root / "repo"
    bindir = root / "bin"
    repo.mkdir()
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(GH.replace("__PYTHON__", sys.executable))
    gh.chmod(0o755)
    systemctl = bindir / "systemctl"
    systemctl.write_text(SYSTEMCTL)
    systemctl.chmod(0o755)
    state = root / "state.json"
    state.write_text(json.dumps({"prs": [
        {
            "id": f"PR_{n}", "number": n, "title": f"Open fixture PR {n}",
            "url": f"https://example.invalid/pull/{n}", "state": "OPEN",
            "headRefName": f"untracked/{n}", "headRefOid": f"{n:040x}",
            "baseRefName": "main", "baseRefOid": "0" * 40,
            "isCrossRepository": True, "isDraft": False, "labels": [],
            "reviewDecision": "", "reviewRequests": [],
            "updatedAt": "2026-01-01T00:00:00Z",
        }
        for n in range(1, prs + 1)
    ]}))
    (repo / ".factory.toml").write_text(
        '[repo]\nslug = "fixture/idle"\n'
        '[workers]\ndefault = ["true"]\n'
        '[review]\ncommand = ["true"]\n'
        '[leak_scan]\npattern = ""\n'
        '[watch]\nengine_repo = "fixture/engine"\n'
        f'[gate]\nlock = "{root / "factory.lock"}"\n'
    )
    _run(["git", "init", "-q", "-b", "main"], repo)
    _run(["git", "config", "user.name", "Idle Profile"], repo)
    _run(["git", "config", "user.email", "idle@example.invalid"], repo)
    _run(["git", "add", ".factory.toml"], repo)
    _run(["git", "commit", "-qm", "fixture"], repo)
    journal = repo / ".factory" / "events.jsonl"
    journal.parent.mkdir()
    with journal.open("w") as output:
        for n in range(rows):
            output.write(json.dumps({
                "at": "2026-01-01T00:00:00Z", "event": "fixture",
                "ticket": n % max(prs, 1), "value": n,
            }, separators=(",", ":")) + "\n")
    env = {
        "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "IDLE_PROFILE_STATE": str(state),
        "FACTORY_PASS_PROFILE": "1",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_STATE_HOME": str(root / "state"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    return repo, env


def _average(summaries: list[dict]) -> dict:
    result = {"runs": len(summaries), "stage": summaries[0]["stage"]}
    for key in ("wall_seconds", "self_cpu_seconds", "child_cpu_seconds", "total_cpu_seconds"):
        result[key] = sum(row[key] for row in summaries) / len(summaries)
    for name in ("gh", "journal"):
        result[name] = {}
        for key in (
            "count", "wall_seconds", "self_cpu_seconds", "child_cpu_seconds", "total_cpu_seconds",
        ):
            result[name][key] = sum(row[name][key] for row in summaries) / len(summaries)
    return result


def profile(rows: int, prs: int, repeats: int, uncached: bool) -> dict:
    with tempfile.TemporaryDirectory(prefix="factory-idle-profile-") as temporary:
        repo, fixture_env = _fixture(Path(temporary), rows, prs)
        old_cwd = Path.cwd()
        old_env = os.environ.copy()
        original_read = lifecycle.read_events
        if uncached:
            lifecycle.read_events = lifecycle._read_events
        summaries: dict[str, list[dict]] = {name: [] for name in ("triage", "dispatch", "watch")}
        try:
            os.environ.clear()
            os.environ.update(old_env | fixture_env)
            os.chdir(repo)
            for _ in range(repeats):
                for name, stage_summaries in summaries.items():
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        result = cli.main([name, "--dry-run"])
                    if result != 0:
                        raise RuntimeError(f"{name} fixture pass exited {result}")
                    summary = pass_profile.take_last()
                    if summary is None:
                        raise RuntimeError(f"{name} produced no profile")
                    stage_summaries.append(summary)
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)
            lifecycle.read_events = original_read
        return {
            "mode": "uncached" if uncached else "cached",
            "rows": rows,
            "open_prs": prs,
            "stages": {name: _average(values) for name, values in summaries.items()},
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=10_000)
    parser.add_argument("--prs", type=int, default=25)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--uncached", "--baseline", action="store_true", dest="uncached")
    args = parser.parse_args(argv)
    if args.rows < 0 or args.prs < 0 or args.repeats < 1:
        parser.error("rows/prs must be non-negative and repeats must be positive")
    print(json.dumps(profile(args.rows, args.prs, args.repeats, args.uncached), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
