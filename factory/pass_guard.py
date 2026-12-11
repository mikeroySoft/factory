"""Versioned launchd pass boundary; shared state contract with District."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path

from factory import drain, platform_identity

PROVIDER_LIMIT = re.compile(
    r"rate_limit_error|overloaded_error|insufficient_quota|usage limit|"
    r"you['’]ve hit your.*limit|credit balance.*too low|anthropic.*rate.?limit",
    re.IGNORECASE,
)
BACKOFF_SECONDS = 3600
LAUNCHD_PREFIX = "com.mikeroysoft.factory-"


def _paused(path: Path) -> bool:
    try:
        info = path.stat()
    except FileNotFoundError:
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(
            isinstance(data.get(key), str) and data[key].strip()
            for key in ("owner", "reason", "created_at")
        ):
            raise ValueError("missing pause metadata")
        if datetime.fromisoformat(data["created_at"]).utcoffset() is None:
            raise ValueError("pause timestamp requires an offset")
        detail = {key: data[key] for key in ("owner", "reason", "created_at")}
    except (OSError, UnicodeError, ValueError, TypeError):
        detail = {"unowned": True, "mtime": info.st_mtime}
    print(f"skip: paused {path.name} {json.dumps(detail)}")
    return True


def _run(arguments: list[str], lock_fd: int | None) -> tuple[int, bool]:
    limited = False
    with subprocess.Popen(
        [sys.executable, "-P", "-m", "factory", *arguments],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        # Keep exclusion if the wrapper dies while its stage is still running.
        pass_fds=(lock_fd,) if lock_fd is not None else (),
    ) as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            limited |= bool(PROVIDER_LIMIT.search(line))
        return proc.wait(), limited


def _write_backoff(state: Path) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False) as temporary:
        temporary.write(f"{int(time.time()) + BACKOFF_SECONDS}\n")
    try:
        os.replace(temporary.name, state / "anthropic-backoff-until")
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="factory pass", description="Guard one scheduled pass without stopping an in-flight pass.",
    )
    parser.add_argument("repo", help="repository basename used by <repo>.pause")
    parser.add_argument("command", nargs=argparse.REMAINDER,
                        help="optional dispatch, triage-probe or eval command; default: triage, dispatch, watch")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.repo) or args.repo in (".", ".."):
        parser.error("repo must be a repository basename")
    if args.command and args.command[0] not in ("dispatch", "triage-probe", "eval"):
        parser.error("only dispatch, triage-probe or eval may replace the default pass")
    weekly_eval = bool(args.command and args.command[0] == "eval" and "--scheduled" in args.command)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "factory-guard"
    try:
        state.mkdir(parents=True, exist_ok=True)
        lock_state = state
        if not args.command and platform_identity.darwin():
            # A launchd job may override HOME/XDG_STATE_HOME. Ticket exclusion is
            # per account, not per job's pause/backoff namespace.
            lock_state = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/factory-guard"
            lock_state.mkdir(parents=True, exist_ok=True)
        # Weekly eval excludes only the same repo's eval, never ticket passes.
        lock_path = (state / f"{args.repo}.eval.lock") if weekly_eval else (
            lock_state / "pass.lock" if not args.command else None
        )
        # Never unlink the lock: replacing its inode would admit a second holder.
        with (lock_path.open("a+") if lock_path is not None else nullcontext()) as lock:
            if lock is not None:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print("skip: peer scheduled eval is running" if weekly_eval else
                          "skip: peer factory pass is running")
                    return 0
            if _paused(state / f"{args.repo}.pause") or _paused(state / "host.pause"):
                return 0
            try:
                until = int((state / "anthropic-backoff-until").read_text().strip())
                if time.time() < until:
                    print(f"skip: provider backoff until {until}")
                    return 0
            except FileNotFoundError:
                pass
            except ValueError:
                print("ERROR: invalid anthropic-backoff-until; repair or remove it", file=sys.stderr)
                return 1
            if drain.main([]):
                return 0
            if not args.command and platform_identity.darwin():
                # Also yield to legacy ticket jobs during migration; flock handles
                # races between versioned wrappers, unlike launchctl's snapshot.
                peers = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=True)
                for line in peers.stdout.splitlines():
                    fields = line.split()
                    if (len(fields) == 3 and fields[0].isdigit() and int(fields[0]) != os.getpid()
                            and fields[2].startswith(LAUNCHD_PREFIX)
                            and not fields[2].endswith(("-land", "-triage-probe", "-eval", "-dashboard"))):
                        job = subprocess.run(
                            ["launchctl", "print", f"gui/{os.getuid()}/{fields[2]}"],
                            capture_output=True, text=True, check=True,
                        )
                        arguments = re.search(r"(?ms)^\s*arguments = \{\n(.*?)^\s*\}", job.stdout)
                        argv = [line.strip() for line in arguments[1].splitlines()] if arguments else []
                        # Inspect the loaded definition, not a possibly replaced plist.
                        # Unknown argument shapes remain legacy peers (fail closed).
                        if argv[1:] == [
                            "-P", "-m", "factory", "pass", fields[2].removeprefix(LAUNCHD_PREFIX),
                        ]:
                            continue
                        print(f"skip: peer {fields[2]} is running")
                        return 0
            if weekly_eval:
                today = datetime.now().astimezone().date()
                week = (today - timedelta(days=today.weekday())).isoformat()
                stamp = state / f"{args.repo}.eval-week"
                try:
                    if stamp.read_text().strip() == week:
                        print("skip: scheduled eval already succeeded this week")
                        return 0
                except FileNotFoundError:
                    pass
            commands = [args.command] if args.command else [["triage"], ["dispatch"], ["watch"]]
            result: int
            for command in commands:
                code, limited = _run(command, lock.fileno() if lock is not None else None)
                if limited:
                    _write_backoff(state)
                if weekly_eval and code == 0 and not limited:
                    with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False) as temporary:
                        temporary.write(week + "\n")
                    try:
                        os.replace(temporary.name, stamp)
                    finally:
                        Path(temporary.name).unlink(missing_ok=True)
                if args.command or "dispatch" in command:
                    result = code
            return result
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: pass guard: {exc}", file=sys.stderr)
        return 1
