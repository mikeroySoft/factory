#!/usr/bin/env python3
"""Run the paired native worker comparison (issue #1305) through `learn.replay_ticket`.

    run.py [--selection FILE] [--host-config FILE] [--budget-min N] [--dry-run] [--only N]

Each selected ticket is replayed once per arm, serially, alternating which arm goes first.
One JSON line per finished trial is appended to trials.jsonl; trials already there are
skipped, so an interrupted comparison continues where it stopped. A replay that raises is a
plumbing failure: nothing is recorded, the run stops, and that trial runs again next time.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from factory import config, dispatch, learn

MODEL = "openai-codex/gpt-6.2-sol"
ARMS = {"omp": "default", "native": "native-codex"}  # arm -> worker profile in the host config
TRIALS = HERE / "trials.jsonl"
REPORTS = Path(tempfile.gettempdir()) / "native-comparison-reports"  # failed gate reports


def order(tickets):
    """(ticket, arm) in run order: the first ticket runs omp then native, the next the reverse."""
    arms = list(ARMS)
    return [(ticket, arm) for index, ticket in enumerate(tickets)
            for arm in (arms if index % 2 == 0 else arms[::-1])]


def pending(tickets, rows):
    """(position, ticket, arm) of the trials not in `rows`; positions count the whole order."""
    done = {(row["ticket"], row["arm"]) for row in rows}
    return [(position, *trial) for position, trial in enumerate(order(tickets), 1)
            if trial not in done]


def load(host_config):
    if host_config.parts[-2:] != ("factory", "config.toml") or not host_config.is_file():
        sys.exit(f"{host_config}: the host config must be an existing <dir>/factory/config.toml")
    # Only while loading: workers, gate and reviewer keep the host's real XDG_CONFIG_HOME.
    with mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(host_config.parents[1])):
        return config.load()


def problems(cfg, base):
    """Why a run would measure something other than the decided arms."""
    found = []
    for arm, profile in ARMS.items():
        # `replay_ticket` picks the profile with `cfg.worker_key(labels)`, which falls back to
        # `default` (the omp arm) when no profile owns the label.
        if profile not in cfg.workers or cfg.worker_key({profile}) != profile:
            found.append(f"arm {arm}: worker profile `{profile}` is not configured")
            continue
        spec = cfg.worker_spec(profile, Path("{prompt}"), Path("{cwd}"))
        if spec.model != MODEL:
            found.append(f"arm {arm}: model is {spec.model}, not {MODEL}")
        if missing := dispatch.worker_missing(spec, os.environ):
            found.append(f"arm {arm}: `{missing}` is not on PATH")
    if subprocess.run(["git", "-C", str(cfg.root), "cat-file", "-e", f"{base}^{{commit}}"],
                      capture_output=True, check=False).returncode:
        found.append(f"base {base} is not in {cfg.root}; run `git fetch origin` there")
    # The gate starts as `<python> -P -E -m factory gate`, which ignores this checkout's path.
    if subprocess.run([sys.executable, "-P", "-E", "-c", "import factory.gate"],
                      capture_output=True, check=False).returncode:
        found.append(f"{sys.executable} has no `factory` installed, so every gate run would fail; "
                     "use `uv run` (see README.md)")
    return found


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def trial(cfg, base, issue, arm, budget_min):
    ticket, profile, workers, gates = issue["number"], ARMS[arm], [], []
    launch, gate = dispatch.run_worker, dispatch.run_gate

    def run_gate(wt, n, *args, **kwargs):
        # The replay deletes the reports; a trial that was not approved must say why.
        if kwargs.get("tier") == "pr":
            # The mutation check gets the gate's whole hour, did not finish on the first
            # ticket in either arm, and a failed PR tier ends a replay before any review.
            kwargs["skip"] = "mutation"
        ok, report = gate(wt, n, *args, **kwargs)
        if not ok:
            REPORTS.mkdir(exist_ok=True)
            (REPORTS / f"{ticket}-{arm}-{n}.md").write_text(report)
        gates.append({"run": str(n), "tier": kwargs.get("tier", "attempt"), "ok": ok,
                      "failed": re.findall(r"(?m)^- (.+?): FAIL", report)})
        return ok, report

    def run_worker(cmd, wt, *args, **kwargs):
        # `replay_ticket` returns neither the worker's exit nor the native result record, and
        # deletes the clone holding the record: note both as each worker run ends.
        # The replay blocks pushes with a hook set through git's environment. A gate run
        # started by the worker (the native harness's, or one the omp model starts) hands that
        # environment to the suite, where every test that pushes in its own temporary
        # repository then fails. The same hook goes in the clone's own config instead.
        env = dict(kwargs.get("env_overrides") or {})
        if env.get("GIT_CONFIG_KEY_0") == "core.hooksPath":
            subprocess.run(["git", "-C", str(wt), "config", "core.hooksPath",
                            env.pop("GIT_CONFIG_VALUE_0")], check=True)
            del env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_COUNT"]
            kwargs["env_overrides"] = env
        launched = time.time()
        code, fired = launch(cmd, wt, *args, **kwargs)
        record, result = wt / ".factory" / f"result-{ticket}.json", None
        if record.is_file() and record.stat().st_mtime >= launched - 1:  # not an earlier run's
            try:
                result = json.loads(record.read_text())
            except ValueError:  # a worker stopped while writing must not cost the trial
                result = None
        workers.append({
            "exit": code, "timeout": fired, "result": result,
            # Relative to the root: published experiment data holds no host paths.
            "session_dir": (os.path.relpath(cmd[cmd.index("--session-dir") + 1], cfg.root)
                            if "--session-dir" in cmd else None),
        })
        return code, fired

    case = learn.ReplayCase(ticket, base, issue["title"], (profile,), issue)
    started = now()
    with (mock.patch.object(dispatch, "run_worker", run_worker),
          mock.patch.object(dispatch, "run_gate", run_gate)):
        metrics = learn.replay_ticket(cfg, case, None, time.monotonic() + budget_min * 60)
    return {"ticket": ticket, "arm": arm, "profile": profile, "base": base,
            "budget_min": budget_min, "started": started, "ended": now(), **metrics,
            "workers": workers, "gates": gates}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--selection", type=Path, default=HERE / "selection.json")
    parser.add_argument("--host-config", type=Path, default=HERE / "host" / "factory" / "config.toml")
    parser.add_argument("--budget-min", type=int,
                        help="wall-clock minutes per trial (default: the dispatcher's budget_min)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, launch nothing")
    parser.add_argument("--only", type=int, metavar="N", help="run the first N unfinished trials")
    args = parser.parse_args()
    selection = json.loads(args.selection.read_text())
    issues = {issue["number"]: issue for issue in selection["tickets"]}
    cfg = load(args.host_config.resolve())
    dispatch.configure(cfg)  # the replay's gate, reviewer and transcripts read this
    budget_min = args.budget_min or cfg.budget_min
    rows = [json.loads(line) for line in TRIALS.read_text().splitlines()] if TRIALS.exists() else []
    left = pending(list(issues), rows)
    plan = left[:args.only]
    found = problems(cfg, selection["base"])
    if args.dry_run:
        print(f"root {cfg.root}, base {selection['base']}")
        print(f"per trial: {budget_min} min, {cfg.max_attempts} attempts, {cfg.review_rounds} "
              "review rounds; no GitHub credential, pushes blocked")
        print(f"reviewer: {shlex.join(cfg.reviewer)}")
        for arm, profile in ARMS.items():
            if profile in cfg.workers:
                print(f"arm {arm} = profile {profile}: "
                      f"{shlex.join(cfg.worker_command(profile, Path('{prompt}'), Path('{cwd}')))}")
        print("both commands also get `--session-dir <root>/.factory/transcripts/learn-...`")
        print(f"{len(plan)} of {len(left)} unfinished trials ({len(rows)} finished):")
        for position, ticket, arm in plan:
            print(f"  {position:2}  #{ticket}  {arm:6}  {issues[ticket]['title']}")
        for problem in found:
            print(f"would refuse to run: {problem}")
        return
    if found:
        sys.exit("\n".join(found))
    for position, ticket, arm in plan:
        print(f"trial {position}: #{ticket} {arm}", flush=True)
        row = {"position": position, **trial(cfg, selection["base"], issues[ticket], arm, budget_min)}
        with TRIALS.open("a") as file:
            file.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
