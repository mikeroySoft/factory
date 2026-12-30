"""Deterministic quality gate for agent worktrees.

Runs from a worktree root. Exit 0 = all checks pass, 1 = any failure.
Writes a short Markdown report (PASS/FAIL per check + failure excerpts).
"""

from __future__ import annotations

import argparse
import ast
import contextvars
import fcntl
import fnmatch
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from itertools import accumulate, count
from pathlib import Path
from typing import NamedTuple

from factory import config, lifecycle, mutation_scope, runner
from factory.config import CONFIG_NAME, Config

cfg: Config
GPU_LOCK: Path
LEAK_RE: re.Pattern[str] | None = None
GPU_CHECKS: set[str] = set()
TAIL_LINES = 80
CHECK_TIMEOUT = 1200  # seconds; overridable via --check-timeout
# Completion-record transport for `proof = "mutation-v1"` checks (scripts/mutation.py writes it).
MUTATION_PROOF_ENV = "FACTORY_MUTATION_PROOF"
MUTATION_PROOF_BASE_ENV = "FACTORY_MUTATION_PROOF_BASE"  # the caller base, resolved by the gate
MUTATION_PROOF_MAX_BYTES = 64 * 1024
MUTATION_PROOF_STREAM = b"factory-mutation-proof-jsonl-v1\n"
MUTATION_RESERVE = 60  # scripts/mutation.py's cleanup reserve; an explicit total must exceed it
MUTATION_PROOF_COUNTS = ("planned", "ran", "killed", "survived", "timeouts", "blocking_survivors",
                         "not_started", "cut_short", "broken")
MUTATION_PROOF_KEYS = {"protocol", "version", "mode", "status", "reason", "exit", "files", "counts",
                       "scope", "hot", "timeout_mutants"}
SKIP_NO_FACTORY_CODE = "SKIP (no changed factory code)"
# Fixed host namespace: never under a repo, gate.lock, or the gate's private TMPDIR.
MUTATION_SLOT_PREFIX = Path("/tmp/factory-mutation")
_MUTATION_SLOT_FDS = contextvars.ContextVar("factory_mutation_slot_fds", default=())


def configure(c: Config) -> None:
    global cfg, GPU_LOCK, LEAK_RE, GPU_CHECKS, CHECK_TIMEOUT
    cfg = c
    GPU_LOCK = cfg.lock
    LEAK_RE = re.compile(cfg.leak_pattern, re.IGNORECASE) if cfg.leak_pattern else None
    GPU_CHECKS = {check.name for check in cfg.checks if check.exclusive}
    CHECK_TIMEOUT = cfg.check_timeout


def mutation_duration(value: str) -> float:
    """`--mutation-duration`: an explicit total for the opted proof check, finite and longer
    than the runner's existing cleanup reserve (scripts/mutation.py RESERVE)."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not math.isfinite(seconds) or seconds <= MUTATION_RESERVE:
        raise argparse.ArgumentTypeError(
            f"must be finite and greater than the {MUTATION_RESERVE}s cleanup reserve: {value!r}")
    return seconds


def timed(
    cmd: list[str], cwd: Path | None = None, pythonpath: Path | None = None,
    proof_path: Path | None = None, proof_base: str | None = None,
    timeout: float | None = None, unittest_path: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run a command with the per-check timeout (`timeout`, when given, for this call only).

    A wedged check must FAIL, not sit on the GPU lock (ticket #5's gate hung
    for 2h). The check runs in its own session so a timeout kills the whole
    tree (cargo/test grandchildren included), not just the direct child.
    """
    limit = CHECK_TIMEOUT if timeout is None else timeout
    execution = lifecycle.current()
    # The handoff row is still recorded, but the check never inherits the context:
    # a repo's own tests would otherwise append their fixture rows to the live ledger.
    env = execution.env() if execution else dict(os.environ)
    env.pop(lifecycle.CONTEXT_ENV, None)
    # Only the gate names a completion-record path, and only for the opted-in check.
    env.pop(MUTATION_PROOF_ENV, None)
    env.pop(MUTATION_PROOF_BASE_ENV, None)
    env.pop("FACTORY_UNITTEST_RESULT", None)
    if unittest_path is not None:
        env["FACTORY_UNITTEST_RESULT"] = str(unittest_path)
    if proof_path is not None:
        env[MUTATION_PROOF_ENV] = str(proof_path)
        if proof_base is not None:
            env[MUTATION_PROOF_BASE_ENV] = proof_base
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace", start_new_session=True, env=env,
        pass_fds=_MUTATION_SLOT_FDS.get(),
    )
    if execution:
        execution.child(proc.pid)
    try:
        out, _ = proc.communicate(timeout=limit)
        if execution:
            execution.emit("result", command=cmd, returncode=proc.returncode, timed_out=False)
            if proc.returncode < 0:
                execution.outcome = "unknown"
                execution.reason = "check_terminated_by_signal"
        return subprocess.CompletedProcess(cmd, proc.returncode, out, "")
    except subprocess.TimeoutExpired:
        if execution:
            execution.outcome = "unknown"
            execution.reason = "check_timeout"
            execution.emit("timeout", command=cmd, timeout_seconds=limit)
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        if execution:
            execution.emit("result", command=cmd, returncode=proc.returncode, timed_out=True)
        return subprocess.CompletedProcess(
            cmd, 124, f"{out}\ncheck timed out after {limit}s", ""
        )
    finally:
        if execution and proc.poll() is not None:
            execution.child_done(proc.pid)


def run(
    cmd: list[str], unittest_path: Path | None = None, *, timeout: float | None = None,
) -> tuple[bool, str]:
    """Run a command, return (passed, combined output)."""
    proc = timed(cmd, unittest_path=unittest_path, timeout=timeout)
    execution = lifecycle.current()
    if execution and proc.returncode != 0 and execution.outcome == "completed":
        execution.outcome = "product_feedback"
        execution.reason = "configured_check_failed"
    return proc.returncode == 0, proc.stdout + proc.stderr

def _check_status(name: str, passed: bool, output: str, blocking_mutation: bool) -> str:
    if (
        blocking_mutation
        and name == "mutation"
        and passed
        and "no mutable files" in output.splitlines()
    ):
        return SKIP_NO_FACTORY_CODE
    return "PASS" if passed else "FAIL"


def _proof_counts(counts: object) -> dict[str, int] | None:
    if not isinstance(counts, dict) or counts.keys() != set(MUTATION_PROOF_COUNTS):
        return None
    if any(type(value) is not int or value < 0 for value in counts.values()):
        return None
    return counts


def read_mutation_proof(
    data: bytes | dict | None, returncode: int, expected: mutation_scope.Scope,
    *, evidence: list[str] | None = None,
) -> tuple[str, str]:
    """`("PASS" | SKIP_NO_FACTORY_CODE | "FAIL", why)` from a mutation-v1 completion record.

    Exit status and stdout are never proof. A missing, oversized, malformed, report-only,
    incomplete or self-contradictory record fails, as does one whose `exit` differs from
    the observed returncode (the gate reports a timeout as 124, a signal as negative), and
    a skip or complete record whose scope or files differ from `expected`, the gate's own
    factory.mutation_scope computation for the caller's base. `evidence` receives validated
    hot/timeout details for incomplete/error records, separately from their summary."""
    if data is None:
        return "FAIL", "missing completion record"
    if isinstance(data, dict):  # assembled from individually bounded JSON-lines frames
        record = data
    else:
        if len(data) > MUTATION_PROOF_MAX_BYTES:
            return "FAIL", "oversized completion record"
        try:
            record = json.loads(data)
        except ValueError:
            return "FAIL", "malformed completion record"
    if not isinstance(record, dict) or record.keys() != MUTATION_PROOF_KEYS:
        return "FAIL", "malformed completion record"
    counts, files = _proof_counts(record["counts"]), record["files"]
    hot, timeout_mutants = record["hot"], record["timeout_mutants"]
    if (
        record["protocol"] != "factory-mutation-proof"
        or type(record["version"]) is not int or record["version"] != 1
        or type(record["exit"]) is not int
        or not all(isinstance(record[key], str) and record[key] for key in ("mode", "status", "reason"))
        or counts is None
        or not isinstance(hot, int) or isinstance(hot, bool) or hot < 0
        or not isinstance(timeout_mutants, list)
        or not all(isinstance(identity, str) and identity for identity in timeout_mutants)
        or len(timeout_mutants) != counts["timeouts"]
        or not isinstance(files, list) or not all(isinstance(path, str) and path for path in files)
    ):
        return "FAIL", "malformed or unsupported completion record"
    timeout_details = (f"\n{hot} changed-line mutants" if hot else "")
    timeout_details += "".join(f"\ntimeout: {identity}" for identity in timeout_mutants)
    if record["exit"] != returncode:
        return "FAIL", (f"record exit {record['exit']} contradicts observed exit {returncode}"
                        f"{timeout_details}")
    if record["mode"] != "blocking":
        return "FAIL", f"{record['mode']} run is not blocking mutation proof"
    status, reason = record["status"], record["reason"]
    if status not in {"skip", "complete"}:
        if evidence is not None:
            evidence.append(timeout_details)
        return "FAIL", f"{status} ({reason})"
    if record["scope"] != expected.receipt():
        return "FAIL", f"stale or mismatched scope: record {record['scope']!r}, gate {expected.receipt()!r}"
    applicable = expected.line_count
    if counts["ran"] < hot:
        return "FAIL", (f"incomplete hot coverage: ran {counts['ran']} of {hot} "
                        f"changed-line mutants{timeout_details}")
    if status == "skip":
        if (applicable == 0 and reason == "no-applicable-files" and not files
                and not any(counts.values()) and returncode == 0):
            return SKIP_NO_FACTORY_CODE, "no added or modified factory/*.py destination lines"
        return "FAIL", f"contradictory skip record ({applicable} applicable changed lines)"
    if files != sorted(expected.lines):
        return "FAIL", "record files differ from the applicable files"
    blocking = counts["blocking_survivors"]
    expected_reason = ("blocking-survivors" if blocking
                       else "no-mutation-candidates" if counts["planned"] == 0
                       else "no-blocking-survivors")
    if not (
        applicable
        and counts["ran"] == counts["planned"]
        and counts["killed"] + counts["survived"] == counts["ran"]
        and counts["not_started"] == counts["cut_short"] == counts["broken"] == 0
        and counts["timeouts"] <= counts["killed"]
        and blocking <= counts["survived"]
        and reason == expected_reason
        and returncode == (1 if blocking else 0)
    ):
        return "FAIL", "contradictory complete record"
    if blocking:
        return "FAIL", f"complete with {blocking} blocking survivors{timeout_details}"
    if counts["planned"] == 0:
        return "PASS", (f"complete: 0 mutation candidates enumerated on {applicable} applicable "
                        f"changed lines (not a skip)")
    # Timeout-scored kills are the runner's legacy scoring, disclosed rather than re-judged.
    return "PASS", (f"complete: ran {counts['ran']} of {counts['planned']} mutants, "
                    f"{counts['killed']} killed ({counts['timeouts']} by timeout), "
                    f"{counts['survived']} survived{timeout_details}")


def _read_proof_file(path: Path) -> bytes | dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"unreadable: {exc}".encode()  # parsed as malformed: fails closed
    try:
        import stat
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return b"unreadable: completion record is not a regular file"
        if os.pread(fd, len(MUTATION_PROOF_STREAM), 0) == MUTATION_PROOF_STREAM:
            os.lseek(fd, len(MUTATION_PROOF_STREAM), os.SEEK_SET)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                frames = iter(lambda: stream.readline(MUTATION_PROOF_MAX_BYTES), b"")
                header = next(frames, b"")
                if not header.endswith(b"\n"):
                    raise ValueError("unterminated or oversized completion header")
                record = json.loads(header)
                if not isinstance(record, dict) or record.get("timeout_mutants") != []:
                    raise ValueError("malformed completion header")
                for frame in frames:
                    if not frame.endswith(b"\n"):
                        raise ValueError("unterminated or oversized timeout identity")
                    record["timeout_mutants"].append(json.loads(frame))
                return record
        return os.read(fd, MUTATION_PROOF_MAX_BYTES + 1)
    except (OSError, ValueError) as exc:
        return f"unreadable: {exc}".encode()
    finally:
        os.close(fd)


# Record-reading tests pass this stub; it does not name a producer. Every other
# command that lacks the exact token `scripts/mutation.py` fails closed.
_PLACEHOLDER_MUTATION_COMMANDS = (["mutation"],)


def _provision_trusted_uv_environment(
    uv: str, options: list[str], project: Path, environment: Path,
) -> None:
    """Build the base lock's dependency environment without installing the project.

    `uv run` on 0.12.21 has no `--no-install-project` (that flag exists on `uv sync`).
    Installing the temp checkout would try to build an incomplete project, and running
    `uv` without the `run` subcommand drops the environment provisioning entirely.
    """
    command = [
        uv, "sync", "--no-config", *options, "--project", str(project),
        "--no-install-project", "--python", sys.executable,
    ]
    env = dict(os.environ)
    env["UV_PROJECT_ENVIRONMENT"] = str(environment)
    # uv writes cache lock files into TMPDIR; keep them beside the environment
    # (not inside it: a pre-existing environment dir without a Python executable
    # makes uv sync refuse the project venv) so a suite that isolates TMPDIR
    # does not see leftover `uv-*.lock` files.
    scratch = environment.parent / "uv-tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = env["TMP"] = env["TEMP"] = str(scratch)
    for name in ("UV_NO_SYNC", "VIRTUAL_ENV", "UV_CONFIG_FILE", "UV_PROJECT",
                 "UV_WORKING_DIR", "UV_PYTHON"):
        env.pop(name, None)
    proc = subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise mutation_scope.ScopeError(
            "trusted mutation environment provisioning timed out"
        ) from None
    if proc.returncode != 0:
        detail = (out or "").strip() or f"exit {proc.returncode}"
        raise mutation_scope.ScopeError(
            f"trusted mutation environment could not be provisioned: {detail}"
        )


def _isolated_environment_paths(environment: Path) -> list[str]:
    """Site paths from `environment` itself, not this interpreter's packaging scheme.

    Debian and Ubuntu interpreters report a posix_local/dist-packages layout that does
    not match a uv virtualenv's `lib/pythonX.Y/site-packages`. Glob that layout first.
    A `python -I -S` probe is not used: without site.py the venv is never activated, so
    sysconfig reports the base interpreter's site-packages when that directory exists.
    """
    paths = [
        str(path)
        for pattern in ("lib/python*/site-packages", "lib64/python*/site-packages")
        for path in environment.glob(pattern)
        if path.is_dir()
    ]
    if not paths:
        venv_python = environment / "bin" / "python"
        if venv_python.exists():
            try:
                proc = subprocess.run(
                    [str(venv_python), "-I", "-c",
                     ("import sysconfig; print(sysconfig.get_path('purelib')); "
                      "print(sysconfig.get_path('platlib'))")],
                    check=False, capture_output=True, text=True, timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired):
                proc = None
            if proc is not None and proc.returncode == 0:
                paths = [
                    line.strip() for line in proc.stdout.splitlines()
                    if line.strip() and Path(line.strip()).is_dir()
                ]
    paths = list(dict.fromkeys(paths))
    if not paths:
        raise mutation_scope.ScopeError(
            "trusted mutation environment has no site-packages"
        )
    return paths


def _trusted_mutation_command(
    cmd: list[str], base: str, directory: Path,
) -> list[str]:
    """Run the proof producer, interpreter environment and imports from trusted inputs.

    Keep cwd at the reviewed head: it supplies mutation targets, never producer code.
    Python starts without site processing; the launcher explicitly adds only the isolated
    environment provisioned from the base commit's frozen dependency configuration."""
    if "scripts/mutation.py" not in cmd:
        if cmd in _PLACEHOLDER_MUTATION_COMMANDS:
            return cmd
        raise mutation_scope.ScopeError(
            "mutation proof command must name the producer as the exact token "
            "`scripts/mutation.py`"
        )
    for name in ("scripts/mutation.py", "factory/__init__.py", "factory/mutation_scope.py"):
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mutation_scope._git(None, "show", f"{base}:{name}"))
    index = cmd.index("scripts/mutation.py")
    uv = len(cmd) > 2 and Path(cmd[0]).name == "uv" and cmd[1] == "run"
    if uv:
        if cmd[index - 1] != "python":
            raise mutation_scope.ScopeError("trusted mutation command has no Python entry point")
        for name in ("pyproject.toml", "uv.lock"):
            (directory / name).write_text(mutation_scope._git(None, "show", f"{base}:{name}"))
        environment = directory / "environment"
        _provision_trusted_uv_environment(cmd[0], cmd[2:index - 1], directory, environment)
        paths = _isolated_environment_paths(environment)
    elif index == 1 and Path(cmd[0]).resolve() == Path(sys.executable).resolve():
        # This interpreter's own paths, not parent.parent (which can resolve to a
        # different /usr/bin/python and a Debian dist-packages layout).
        import sysconfig
        paths = list(dict.fromkeys(
            path for path in (sysconfig.get_path("purelib"), sysconfig.get_path("platlib"))
            if path and Path(path).is_dir()
        ))
        if not paths:
            raise mutation_scope.ScopeError(
                "trusted mutation environment has no site-packages"
            )
    else:
        raise mutation_scope.ScopeError("unsupported trusted mutation command")
    launcher = directory / "launch.py"
    launcher.write_text(
        "import runpy, sys\n"
        f"sys.path[:0] = [{str(directory)!r}, *{paths!r}]\n"
        f"runpy.run_path({str(directory / 'scripts/mutation.py')!r}, run_name='__main__')\n"
    )
    return [sys.executable, "-I", "-S", str(launcher), *cmd[index + 1:]]


def _proof_run(
    cmd: list[str], base: str, duration: float | None = None,
) -> tuple[str, str, str, mutation_scope.Scope | None]:
    """`(output, status, why, scope)`: the caller base is resolved to a commit once, before
    the run, and the scope recomputed from that commit after it (a moved HEAD fails).
    `duration` (explicit `--mutation-duration`) is this check's enclosing timeout."""
    try:
        expected = mutation_scope.compute(base)
        dirty = mutation_scope.tracked_mismatches(expected.head, Path.cwd())
    except mutation_scope.ScopeError as exc:
        return "", "FAIL", f"caller base {base!r} has no resolvable scope: {exc}", None
    if dirty:  # the scope names committed blobs: never certify other bytes; nothing runs
        return "", "FAIL", (f"tracked inputs differ from HEAD {expected.head}: "
                            f"{', '.join(dirty[:20])}"), None
    with tempfile.TemporaryDirectory(prefix="factory-mutation-proof-") as directory:
        path = Path(directory) / "proof.json"
        try:
            cmd = _trusted_mutation_command(cmd, expected.base, Path(directory))
        except mutation_scope.ScopeError as exc:
            return "", "FAIL", f"trusted mutation producer unavailable: {exc}", expected
        limit = {} if duration is None else {"timeout": duration}
        proc = timed(
            cmd, proof_path=path, proof_base=expected.base, **limit,
        )
        data = _read_proof_file(path)
    evidence: list[str] = []
    status, why = read_mutation_proof(data, proc.returncode, expected, evidence=evidence)
    why += "".join(evidence)
    _, separator, details = why.partition("\n")
    try:
        after = mutation_scope.compute(expected.base)
        changed = mutation_scope.tracked_mismatches(expected.head, Path.cwd())
    except mutation_scope.ScopeError as exc:
        after, changed = exc, []
    if status != "FAIL" and after != expected:
        status, why = "FAIL", f"HEAD or the applicable scope changed during the run{separator}{details}"
    elif status != "FAIL" and changed:
        status, why = "FAIL", (f"tracked inputs changed during the run: "
                               f"{', '.join(changed[:20])}{separator}{details}")
    return f"{proc.stdout}{proc.stderr}", status, why, expected


def run_mutation_proof(
    cmd: list[str], base: str, duration: float | None = None,
) -> tuple[bool, str, str, str]:
    """Like `run`, plus the report status decided by the runner's completion record and,
    for PASS/SKIP, the ` base=… head=… scope=…` binding the dispatcher checks."""
    output, status, why, scope = _proof_run(cmd, base, duration)
    execution = lifecycle.current()
    if execution and execution.reason in {"check_timeout", "check_terminated_by_signal"}:
        _, separator, details = why.partition("\n")
        status, why = "FAIL", f"{execution.reason} overrides any completion record{separator}{details}"
    passed = status != "FAIL"
    if execution and not passed and execution.outcome == "completed":
        execution.outcome = "product_feedback"
        execution.reason = "configured_check_failed"
    binding = (f" base={scope.base} head={scope.head} scope={scope.fingerprint}"
               if passed and scope else "")
    summary, separator, details = why.partition("\n")
    return passed, f"{output}\nmutation proof: {status} ({summary}){separator}{details}\n", status, binding



def failed_test_ids(output: str) -> list[str]:
    """Canonical unittest, pytest and cargo libtest IDs, in report order."""
    found = []
    for line in output.splitlines():
        match = re.match(r"^(?:FAIL|ERROR): \S+ \(([^()\s]+)\)", line)
        if match is None:
            match = re.match(r"^FAILED ([^\s]+::[^\s]+)(?:\s+-|\s*$)", line)
        if match is None:
            match = re.match(r"^---- ([^\s]+) stdout ----$", line)
        if match is not None and match[1] not in found:
            found.append(match[1])
    return found


def changed_paths(base: str) -> list[str]:
    proc = timed(["git", "diff", "--name-only", "-z", f"{base}...HEAD"])
    return proc.stdout.rstrip("\0").split("\0") if proc.returncode == 0 and proc.stdout else []



def _acquire_exclusive(execution):
    lock = open(GPU_LOCK, "w")  # noqa: SIM115 — caller controls lock lifetime
    try:
        requested = execution.resource("requested", GPU_LOCK, scope="host", blocking=True)
        if lifecycle._lock_state(lifecycle._lock(GPU_LOCK)) == "held":
            execution.wait(
                "exclusive_resource", mode="blocking", resource=requested["resource"]
            )
        fcntl.flock(lock, fcntl.LOCK_EX)
        execution.resource("acquired", GPU_LOCK, scope="host", blocking=True)
        execution.wait_end()
        return lock
    except BaseException:
        lock.close()
        raise


def _release_exclusive(execution, lock) -> None:
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()
    execution.resource("released", GPU_LOCK, scope="host", blocking=True)


@contextmanager
def _mutation_slot(slots: int, execution):
    started = time.monotonic()
    lock = None
    waiting = False
    try:
        while lock is None:
            for index in range(slots):
                path = MUTATION_SLOT_PREFIX.with_name(f"{MUTATION_SLOT_PREFIX.name}-{index}.lock")
                candidate = path.open("a")
                try:
                    fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    candidate.close()
                except BaseException:
                    candidate.close()
                    raise
                else:
                    lock = candidate
                    break
            if lock is None:
                if not waiting:
                    execution.wait("mutation_slot", mode="blocking", slots=slots)
                    waiting = True
                time.sleep(0.1)
        execution.resource("acquired", path, scope="host", blocking=True)
        execution.wait_end()
        token = _MUTATION_SLOT_FDS.set((lock.fileno(),))
        try:
            # Share the flock's open file description with the mutation process.
            # Parent interruption (even SIGKILL) cannot release a live child's slot.
            yield time.monotonic() - started
        finally:
            _MUTATION_SLOT_FDS.reset(token)
    finally:
        if lock is not None:
            lock.close()  # release without unlinking: other processes may hold this inode
            execution.resource("released", path, scope="host", blocking=True)
        execution.wait_end()



def check_mutation_equivalents(checks: list[config.Check]) -> tuple[bool, str]:
    """Validate configured registries during the attempt gate, before PR proof work."""
    outputs = []
    for check in checks:
        index = check.run.index("scripts/mutation.py")
        path = check.run[check.run.index("--equivalents") + 1]
        # Use the established validator interface, not a version-specific CLI flag.
        command = [
            *check.run[:index], "-c",
            ("import runpy, sys; producer = runpy.run_path(sys.argv[1]); "
             "reviewed = producer['load_equivalents'](sys.argv[2]); "
             "sys.exit(producer['stale_equivalents'](reviewed, set()))"),
            check.run[index], path,
        ]
        passed, output = run(command)
        outputs.append(output)
        execution = lifecycle.current()
        if execution:
            for line in output.splitlines():
                if line.startswith("relocated equivalent:"):
                    execution.emit("equivalent-relocation", detail=line)
        if not passed:
            return False, "\n".join(outputs)
    return True, "\n".join(outputs)


def check_conflict_markers() -> tuple[bool, str]:
    proc = timed(
        # Exactly-7-char markers only; long ===== separator lines are legit.
        ["git", "grep", "-nE", r"^(<{7}|={7}|>{7})( |$)"],
    )
    # git grep exits 1 when nothing matches — that is the pass case.
    if proc.returncode == 1:
        return True, ""
    execution = lifecycle.current()
    if execution and execution.outcome == "completed":
        execution.outcome = "product_feedback" if proc.returncode == 0 else "unknown"
        execution.reason = "conflict_markers" if proc.returncode == 0 else "git_grep_failed"
    return False, proc.stdout + proc.stderr


def check_leaks(base: str) -> tuple[bool, str]:
    # .factory.toml is always excluded: its `pattern` literal matches the scan.
    # Other excludes come from `leak_exclude` (paths that never go upstream).
    proc = timed(
        [
            "git",
            "diff",
            "--unified=0",
            "--no-prefix",
            f"{base}..HEAD",
            "--",
            f":(exclude){CONFIG_NAME}",
            *(f":(exclude){p}" for p in cfg.leak_exclude),
        ],
    )
    if proc.returncode != 0:
        execution = lifecycle.current()
        if execution and execution.outcome == "completed":
            execution.outcome = "unknown"
            execution.reason = "git_diff_failed"
        return False, proc.stdout + proc.stderr
    hits, path, header, n = [], "", True, 0
    for line in proc.stdout.splitlines():
        if line.startswith("diff --git "):
            header = True
        elif header and line.startswith("+++ "):
            path = line[4:]
        elif line.startswith("@@ "):
            header, n = False, int(re.match(r"@@ -\S+ \+(\d+)", line).group(1))
        elif not header and line.startswith("+"):
            if m := LEAK_RE.search(line[1:]):
                hits.append(f"{path}:{n}: [{m.group(0)}] {line[1:]}")
            n += 1
    execution = lifecycle.current()
    if hits and execution:
        execution.outcome = "product_feedback"
        execution.reason = "leak_scan_matches"
    return not hits, "\n".join(hits)


ADD_ONLY_NOTE = "add-only path removed or changed existing lines"
_BLOB = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def parse_add_only_allow(value: str) -> tuple[str, str]:
    """`<path>=<blob-sha>`: a canonical repository-relative path and a full lowercase blob id."""
    path, sep, sha = value.rpartition("=")
    if not sep or not _BLOB.fullmatch(sha):
        raise argparse.ArgumentTypeError(f"expected <path>=<full blob sha>: {value!r}")
    parts = path.split("/")
    if not path or "\\" in path or any(part in ("", ".", "..") for part in parts):
        raise argparse.ArgumentTypeError(f"non-canonical path: {path!r}")
    return path, sha


# The one PM-reviewed protected change the product itself knows: `proof = "mutation-v1"` added
# to the committed `.factory.toml` of the reviewed base. No other tuple can ever be exempted.
REVIEWED_TRANSITION = (CONFIG_NAME, "36dee1c6386165f2f434c32d09ee98d26c88e7d4",
                       "7c1c0aad5e8bf221df02c1c2329cda354530f1c5")
REVIEWED_TRANSITION_BASE = "19457e840460e0163e1172f08580538c4dcae767"


def parse_protected_transition(value: str) -> tuple[str, str, str]:
    """`.factory.toml=<pre blob>:<post blob>`: full lowercase blob ids, pre differing from post."""
    path, sep, pins = value.partition("=")
    pre, colon, post = pins.partition(":")
    if (not sep or not colon or path != CONFIG_NAME or pre == post
            or not _BLOB.fullmatch(pre) or not _BLOB.fullmatch(post)):
        raise argparse.ArgumentTypeError(f"expected {CONFIG_NAME}=<pre blob>:<post blob>: {value!r}")
    return path, pre, post


def _verify_transition(
    base: str, transition: tuple[str, str, str], transition_base: str | None,
    raw: dict[str, tuple[str, str, str]],
) -> str:
    """Empty when `transition` is the reviewed tuple observed exactly: the supplied reviewed
    base, the gate base and the merge-base all resolve to the reviewed commit, the path is an
    in-place 100644 edit from `pre` to `post`, and the working tree is a non-executable regular
    file hashing to `post`; otherwise the refusal."""
    path, pre, post = transition
    refused = f"protected transition {path}={pre}:{post} (base {transition_base}) refused: "
    if tuple(transition) != REVIEWED_TRANSITION:
        return refused + "not the reviewed transition"
    commits = [timed(["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"]).stdout.strip()
               for ref in (transition_base, base)]
    commits.append(timed(["git", "merge-base", base, "HEAD"]).stdout.strip())
    if commits != [REVIEWED_TRANSITION_BASE] * 3:
        return refused + f"reviewed base, gate base, merge-base are {commits}, not {REVIEWED_TRANSITION_BASE}"
    old_mode, new_mode, status = raw.get(path, ("", "", ""))
    if (old_mode, new_mode, status) != ("100644", "100644", "M"):
        return refused + f"not an in-place 100644 edit ({status or 'unchanged'} {old_mode}->{new_mode})"
    blobs = [timed(["git", "rev-parse", "--verify", "-q", f"{ref}:{path}"]).stdout.strip()
             for ref in (REVIEWED_TRANSITION_BASE, "HEAD")]
    if blobs != [pre, post]:
        return refused + f"committed {blobs[0] or '-'} -> {blobs[1] or '-'}"
    if os.path.islink(path) or not os.path.isfile(path) or os.stat(path).st_mode & 0o111:
        return refused + "working tree is not a non-executable regular file"
    worktree = timed(["git", "hash-object", "--no-filters", "--", path]).stdout.strip()
    if worktree != post:
        return refused + f"working tree {worktree or '-'}"
    return ""


def _verify_allows(
    base: str, allow: dict[str, str], allow_base: str | None, raw: dict[str, tuple[str, str, str]],
    protected: list[str], add_only: list[str],
) -> str:
    """Empty when every approved `{path: blob}` names an in-place text edit of an add-only file
    whose committed and working-tree bytes both equal the approved blob, against the approved
    merge-base; otherwise the first refusal."""
    common = timed(["git", "merge-base", base, "HEAD"])
    pinned = timed(["git", "rev-parse", "--verify", "-q", f"{allow_base}^{{commit}}"]) if allow_base else None
    if common.returncode or pinned is None or pinned.returncode or pinned.stdout.strip() != common.stdout.strip():
        return f"add-only allow base {allow_base!r} is not the merge-base {common.stdout.strip()!r}"
    for path, sha in allow.items():
        if any(fnmatch.fnmatchcase(path, g) for g in protected) or not any(
            fnmatch.fnmatchcase(path, g) for g in add_only
        ):
            return f"{path}: outside add-only scope"
        old_mode, new_mode, status = raw.get(path, ("", "", ""))
        if status != "M" or old_mode != new_mode or new_mode not in ("100644", "100755"):
            return f"{path}: not an in-place regular-file edit ({status or 'unchanged'} {old_mode}->{new_mode})"
        numstat = timed(["git", "diff", "--no-renames", "--numstat", f"{base}...HEAD", "--", path])
        if numstat.returncode or numstat.stdout.startswith("-\t-\t"):
            return f"{path}: binary or unreadable diff"
        committed = timed(["git", "rev-parse", "--verify", "-q", f"HEAD:{path}"]).stdout.strip()
        if not os.path.isfile(path) or os.path.islink(path):
            return f"{path}: working tree is not a regular file"
        worktree = timed(["git", "hash-object", "--no-filters", "--", path]).stdout.strip()
        if committed != sha or worktree != sha:
            return f"{path}: approved {sha}, committed {committed or '-'}, working tree {worktree or '-'}"
    return ""


def check_protected_paths(
    base: str, upstream: list[str] = (), add_only_override: bool = False,
    allow: dict[str, str] | None = None, allow_base: str | None = None,
    transition: tuple[str, str, str] | None = None, transition_base: str | None = None,
) -> tuple[bool, str, str]:
    """(passed, reason, detail): reason is `protected_paths`, or `add_only_paths` when
    every hit is an add-only glob whose change was not purely additive. With `upstream`
    (the tip, then the staged head) a hit is ignored when its HEAD content equals the
    staged head's, or equals the tip's for a path upstream itself changed since it
    diverged from `base`; fork-only paths the worker deletes or resets still count.
    `allow` ({path: blob}, externally approved) exempts exactly those add-only files once
    `_verify_allows` accepts every entry; any refusal fails the whole check. `transition`
    ((path, pre, post), with `transition_base`) exempts only that path's protected hit, only
    for the reviewed tuple `_verify_transition` accepts; otherwise the check fails."""
    listing = timed(["git", "ls-tree", "--name-only", base, "--", CONFIG_NAME])
    if listing.returncode:
        # A new repository has no base commit yet; no worker diff exists to guard.
        unborn = timed(["git", "rev-parse", "--verify", "HEAD"])
        return (True, "", "") if unborn.returncode else (False, "protected_paths", listing.stdout + listing.stderr)
    protected, add_only = [], []
    if listing.stdout.strip():
        source = timed(["git", "show", f"{base}:{CONFIG_NAME}"])
        if source.returncode:
            return False, "protected_paths", source.stdout + source.stderr
        try:
            gate = tomllib.loads(source.stdout).get("gate", {})
        except tomllib.TOMLDecodeError as exc:
            return False, "protected_paths", f"base {CONFIG_NAME}: {exc}"
        protected, add_only = gate.get("protected_paths", []), gate.get("add_only_paths", [])
        for key, globs in (("protected_paths", protected), ("add_only_paths", add_only)):
            if not isinstance(globs, list) or any(not isinstance(p, str) or not p for p in globs):
                return False, "protected_paths", f"base gate.{key} must be an array of nonempty globs"
    proc = timed(["git", "diff", "--no-renames", "--raw", "-z", f"{base}...HEAD"])
    if proc.returncode:
        return False, "protected_paths", proc.stdout + proc.stderr
    fields = proc.stdout.split("\0")
    hits, not_additive, additive = [], [], []  # additive: add-only files modified in place, pending numstat
    raw = {}
    for meta, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, _, _, status = meta.lstrip(":").split()
        raw[path] = (old_mode, new_mode, status)
        if any(fnmatch.fnmatchcase(path, g) for g in protected):
            hits.append(path)
        elif path in (allow or {}):
            continue
        elif any(fnmatch.fnmatchcase(path, g) for g in add_only):
            if status == "M" and old_mode == new_mode:
                additive.append(path)
            elif status != "A":
                not_additive.append(path)
    if allow and (refusal := _verify_allows(base, allow, allow_base, raw, protected, add_only)):
        return False, "add_only_paths", refusal
    if transition:
        if refusal := _verify_transition(base, transition, transition_base, raw):
            return False, "protected_paths", refusal
        hits = [path for path in hits if path != transition[0]]
    if upstream and (candidates := hits + not_additive + additive):
        tip = upstream[0]
        fork_point = timed(["git", "merge-base", base, tip])
        if fork_point.returncode:
            return False, "protected_paths", fork_point.stdout + fork_point.stderr
        changed = timed(["git", "diff", "--no-renames", "--name-only", "-z",
                         fork_point.stdout.strip(), tip, "--", *candidates])
        if changed.returncode:
            return False, "protected_paths", changed.stdout + changed.stderr
        upstream_changed = set(changed.stdout.split("\0"))
        authored = set(candidates)
        for ref in upstream:
            diff = timed(["git", "diff", "--no-renames", "--name-only", "-z", ref, "HEAD", "--", *candidates])
            if diff.returncode:
                return False, "protected_paths", diff.stdout + diff.stderr
            same = authored - set(diff.stdout.split("\0"))
            if ref == tip:  # absent-at-both or reset-to-upstream is not upstream authorship
                same &= upstream_changed
            authored -= same
        hits, not_additive, additive = ([p for p in group if p in authored] for group in (hits, not_additive, additive))
    assertion_paths = []
    pure_addition_paths = []
    if additive:
        numstat = timed(["git", "diff", "--no-renames", "--numstat", "-z", f"{base}...HEAD", "--", *additive])
        if numstat.returncode:
            return False, "protected_paths", numstat.stdout + numstat.stderr
        for line in numstat.stdout.split("\0"):
            if line:
                added, deleted, path = line.split("\t")
                if added == "-" or deleted == "-" or (not add_only_override and deleted != "0"):
                    not_additive.append(path)
                elif deleted != "0":
                    assertion_paths.append(path)
                elif add_only_override:
                    pure_addition_paths.append(path)
    if (
        add_only_override and assertion_paths and not hits
        and (refusal := _check_preserved_assertions(base, assertion_paths))
    ):
        return False, "add_only_paths", refusal
    if (
        add_only_override and pure_addition_paths and not hits
        and (refusal := _check_preserved_assertions(
            base, pure_addition_paths, allow_parse_failure=True))
    ):
        return False, "add_only_paths", refusal
    if not hits and not not_additive:
        return True, "", ""
    reason = "protected_paths" if hits else "add_only_paths"
    diff = timed(["git", "diff", "--no-renames", "--binary", f"{base}...HEAD", "--", *hits, *not_additive])
    return False, reason, diff.stdout + diff.stderr


def _assertions(source: str, path: str) -> tuple[Counter, dict, dict]:
    """Index assertions by test identity and the control flow that reaches them."""
    tree = ast.parse(source, filename=path)
    tests = {test["qualified"] for test in _python_tests(path, source).values()}
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def name(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{name(node.value)}.{node.attr}"
        return ""

    def canonical(node):
        return ast.dump(node, include_attributes=False)

    skip_names = {
        "unittest.skip", "unittest.skipIf", "unittest.skipUnless",
        "unittest.expectedFailure", "pytest.mark.skip", "pytest.mark.skipif",
        "pytest.mark.xfail",
    }

    def markers(nodes):
        return tuple(sorted(
            canonical(node) for root in nodes for node in ast.walk(root)
            if name(node.func if isinstance(node, ast.Call) else node) in skip_names
        ))

    def exits(node):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        return any(
            isinstance(child, ast.Return)
            or isinstance(child, ast.Call) and name(child.func) in {"self.skipTest", "pytest.skip"}
            for child in ast.walk(node)
        )

    assertions, displays, test_markers = Counter(), {}, {}

    def visit(node, scope="", parents=(), context=(), inherited=()):
        if isinstance(node, (ast.Module, ast.ClassDef)):
            marks = [
                statement for statement in node.body
                if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                and any(isinstance(target, ast.Name) and target.id == "pytestmark"
                        for target in (statement.targets if isinstance(statement, ast.Assign)
                                       else [statement.target]))
            ]
            inherited += markers(marks)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            qualified = ".".join((*parents, node.name))
            inherited += markers(node.decorator_list)
            if qualified in tests:
                scope = qualified
                test_markers[scope] = inherited
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = qualified
            parents = (*parents, node.name)

        assertion = isinstance(node, ast.Assert)
        if isinstance(node, ast.Call):
            assertion = (
                isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert")
                or name(node.func) == "self.fail"
                or name(node.func) in {
                    "pytest.raises", "pytest.warns", "pytest.fail", "pytest.deprecated_call",
                }
            )
        if assertion:
            key = (scope, canonical(node), context)
            assertions[key] += 1
            displays[key] = ast.unparse(node)

        guarded = isinstance(node, (ast.If, ast.Match, ast.match_case, ast.For, ast.AsyncFor, ast.While))
        guarded |= isinstance(node, (ast.Try, ast.TryStar)) and bool(node.handlers)
        header = tuple(
            (field, tuple(canonical(item) for item in value) if isinstance(value, list)
             else canonical(value) if isinstance(value, ast.AST) else repr(value))
            for field, value in ast.iter_fields(node)
            if field not in {"body", "orelse", "finalbody", "cases"}
        ) if guarded else ()
        for field, value in ast.iter_fields(node):
            branch = context + ((type(node).__name__, header, field),) if guarded else context
            if isinstance(value, list):
                preceding = ()
                for child in value:
                    if isinstance(child, ast.AST):
                        visit(child, scope, parents, branch + preceding, inherited)
                        if isinstance(child, ast.stmt) and exits(child):
                            preceding += (("exit", canonical(child)),)
            elif isinstance(value, ast.AST):
                visit(value, scope, parents, branch, inherited)

    visit(tree)
    return assertions, displays, test_markers


def _check_preserved_assertions(
    base: str, paths: list[str], *, allow_parse_failure: bool = False,
) -> str:
    paths = [path for path in paths if path.endswith(".py") and _python_test_path(path)]
    if not paths:
        return ""
    common = timed(["git", "merge-base", base, "HEAD"])
    if common.returncode:
        return common.stdout + common.stderr
    for path in paths:
        counts = []
        for ref in (common.stdout.strip(), "HEAD"):
            blob = timed(["git", "show", f"{ref}:{path}"])
            if blob.returncode:
                return blob.stdout + blob.stderr
            try:
                counts.append(_assertions(blob.stdout, path))
            except SyntaxError as exc:
                if allow_parse_failure:
                    break
                return f"{path}: cannot verify preserved assertions: {exc}"
        if len(counts) != 2:
            continue
        before, displays, old_tests = counts[0]
        after, _, new_tests = counts[1]
        for test, markers in old_tests.items():
            if test not in new_tests:
                return f"{path}: pre-existing test removed or renamed: {test}"
            if Counter(new_tests[test]) - Counter(markers):
                return f"{path}: pre-existing test newly skipped or xfailed: {test}"
        if missing := before - after:
            return (
                f"{path}: pre-existing assertion removed, changed, or made unreachable "
                f"({missing.total()}):\n"
                + "\n".join(displays[key] for key in missing)
            )
    return ""


def _python_test_path(path: str) -> bool:
    file = Path(path)
    return (
        any(part in {"test", "tests"} for part in file.parts[:-1])
        or file.stem.startswith("test_")
        or file.stem.endswith("_test")
    )


def _python_tests(path: str, source: str) -> dict[str, dict]:
    if not _python_test_path(path):
        return {}
    tree = ast.parse(source, filename=path)
    lines = source.splitlines(keepends=True)
    module = path.removesuffix(".py").replace("/", ".")
    found = {}

    def is_pytestmark(node: ast.stmt) -> bool:
        targets = (
            node.targets if isinstance(node, ast.Assign)
            else [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign))
            else []
        )
        return any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in targets)

    def visit(
        nodes: list[ast.stmt],
        parents: tuple[str, ...] = (),
        enclosing_source: str = "",
    ) -> None:
        scope_source = enclosing_source + "".join(
            "".join(lines[node.lineno - 1:node.end_lineno])
            for node in nodes
            if is_pytestmark(node)
        )
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                start = min(
                    [node.lineno, *(decorator.lineno for decorator in node.decorator_list)]
                )
                visit(
                    node.body,
                    (*parents, node.name),
                    scope_source + "".join(lines[start - 1:node.lineno - 1]),
                )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                start = min(
                    [node.lineno, *(decorator.lineno for decorator in node.decorator_list)]
                )
                qualified = ".".join((*parents, node.name))
                found[f"python:{path}:{qualified}"] = {
                    "source": scope_source + "".join(lines[start - 1:node.end_lineno]),
                    "aliases": {
                        f"{module}.{qualified}",
                        f"{path}::{'::'.join((*parents, node.name))}",
                    },
                    "language": "python",
                    "display": f"{path}:{qualified}",
                    "path": path,
                    "qualified": qualified,
                }
    visit(tree.body)
    return found


_RUST_TEST = re.compile(
    r"(?m)(?P<attrs>(?:^[ \t]*#\[[^\n]+\][ \t]*\n)+)"
    r"^[ \t]*(?:(?:pub(?:\([^)]*\))?)[ \t]+)?(?:async[ \t]+)?fn[ \t]+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
)
_RUST_MOD = re.compile(
    r"(?m)(?P<attrs>(?:^[ \t]*#\[[^\n]+\][ \t]*\n)*)"
    r"^[ \t]*(?:(?:pub(?:\([^)]*\))?)[ \t]+)?mod[ \t]+"
    r"[A-Za-z_][A-Za-z0-9_]*[ \t]*\{"
)
_RUST_MASK = re.compile(
    r"//[^\n]*|/\*.*?\*/|r(?P<hashes>#+)?\".*?\"(?P=hashes)|\"(?:\\.|[^\"\\])*\"|"
    r"'(?:[^'\\\r\n\t]|\\(?:[nrt0\\'\"]|x[0-7][0-9a-fA-F]|u\{[0-9a-fA-F]{1,6}\}))'",
    re.DOTALL,
)


def _rust_tests(path: str, source: str) -> dict[str, dict]:
    masked = _RUST_MASK.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), source)

    def block_end(brace: int) -> int | None:
        depth = 0
        for index in range(brace, len(masked)):
            if masked[index] == "{":
                depth += 1
            elif masked[index] == "}":
                depth -= 1
                if depth == 0:
                    return index + 1
        return None

    modules = []
    for module in _RUST_MOD.finditer(masked):
        end = block_end(module.end() - 1)
        if end is not None:
            modules.append((
                module.end() - 1,
                end,
                source[module.start("attrs"):module.end("attrs")],
            ))

    found, occurrences = {}, {}
    for match in _RUST_TEST.finditer(source):
        if not re.search(r"#\[(?:[A-Za-z_][A-Za-z0-9_]*::)*test(?:\([^]]*\))?\]", match["attrs"]):
            continue
        brace = masked.find("{", match.end("name"))
        end = block_end(brace) if brace >= 0 else None
        if end is None:
            continue
        name = match["name"]
        occurrence = occurrences.get(name, 0)
        occurrences[name] = occurrence + 1
        enclosing = "".join(
            attrs for start, stop, attrs in modules
            if start < match.start() < stop
        )
        found[f"rust:{path}:{name}:{occurrence}"] = {
            "source": enclosing + source[match.start():end],
            "aliases": {name},
            "language": "rust",
            "display": f"{path}:{name}",
        }
    return found


_SWIFT_OPERATOR = (
    r"/=\-+!*%<>&|^?~\u00a1-\u00a7\u00a9\u00ab\u00ac\u00ae\u00b0-\u00b1"
    r"\u00b6\u00bb\u00bf\u00d7\u00f7\u2016-\u2017\u2020-\u2027\u2030-\u203e"
    r"\u2041-\u2053\u2055-\u205e\u2190-\u23ff\u2500-\u2775\u2794-\u2bff"
    r"\u2e00-\u2e7f\u3001-\u3003\u3008-\u3030"
)
_SWIFT_IDENTIFIER = rf"(?:`[^`\n]+`|(?![0-9])(?:[a-zA-Z_0-9]|[^\x00-\x7f\s{_SWIFT_OPERATOR}])+)"
_SWIFT_TOKEN = re.compile(
    r'[ \t]*#(?:(?P<if>if\b)|(?P<branch>else(?:if)?\b)|(?P<endif>endif\b))|'
    r'(?P<comment>//[^\n]*)|(?P<block_comment>/\*)|(?P<regex>\#+)/|'
    r'(?P<hashes>\#*)(?P<quote>"""|")|'
    rf'(?P<operator>\.{{2,}}|(?:(?!//|/\*)[{_SWIFT_OPERATOR}])+)|{_SWIFT_IDENTIFIER}|[^\s]',
)
_SWIFT_NESTING = {"/*": "(", "*/": ")"}
_SWIFT_COMMENT = re.compile(r"/\*|\*/")
_SWIFT_DIRECTIVE_END = re.compile(r"(?P<line_comment>//[^\r\n]*)|(?P<block_comment>/\*)|[\r\n]")
_SWIFT_DIRECTIVE_TRAILER = re.compile(r"[ \t]*(?://|[\r\n]|$)")
_SWIFT_NEWLINE = re.compile(r"[\r\n]")
_SWIFT_MULTILINE_START = re.compile(r"[ \t]*[\r\n]")
# A bare regex starts and ends with a nonblank character, unless the last blank is escaped.
_SWIFT_BARE_REGEX = re.compile(
    r"[^/]*/(?![/*\s])(?:\\[^\r\n]|[^/\\\r\n])*(?:\\[^\r\n]|[^/\\\r\n \t])/(?![/*])")
_SWIFT_REGEX_GROUP = re.compile(r"\\.|[\[\]()]")
_SWIFT_EXPRESSION_INTRODUCERS = {
    "(", "[", "{", ",", ":", ";", "return", "throw", "yield", "case", "in", "where",
    "if", "guard", "while", "switch", "try", "await", "consume", "borrow", "copy",
    "repeat", "each", "discard",
}

# The declaration grammar reads sibling tokens one per line. A closed (), [] or {} group is
# a single token: "()" when empty, "(...)" otherwise. `import struct A.B` declares nothing, and
# a declaration without a body ends where the next one starts.
_SWIFT_PATH = rf"{_SWIFT_IDENTIFIER}(?:\n\.\n{_SWIFT_IDENTIFIER})*"
# `@Builder<Set<Int>>` ends at the first closing `>` that arguments, an attribute or a word follow.
_SWIFT_ATTRIBUTE_GENERICS = r"(?:<\n(?:(?![{;}]).*\n)*?(?!->\n)[^\w\s]*>\n(?=[(@`\w]))?"
_SWIFT_DECLARATION_MODIFIER = (
    rf"(?:@\n(?:{_SWIFT_PATH}\n{_SWIFT_ATTRIBUTE_GENERICS})?(?:\(.*\)\n)?|"
    r"(?:public|package|private|fileprivate|internal|open|final|static|nonisolated(?:\n\(.*\))?|"
    r"mutating|nonmutating|consuming|borrowing|distributed|"
    r"override|required|convenience|dynamic|indirect)\n)"
)
_SWIFT_DECLARATION = re.compile(
    rf"(?m)^(?P<prefix>(?:(?<!^\.\n)(?:{_SWIFT_DECLARATION_MODIFIER}|"
    rf"class\n(?={_SWIFT_DECLARATION_MODIFIER}*+func\n)))*+)"
    r"(?<!^\.\n)(?:(?<!^import\n)|(?<=^\.\nimport\n))"
    rf"(?P<kind>class|struct|enum|actor|protocol|extension|func)\n(?P<name>{_SWIFT_PATH})\n"
    r"(?P<signature>(?:(?![{;}]|(?:class|struct|enum|actor|protocol|extension|func|import)\n).*\n)*+)"
    r"(?P<body>\{.*\}\n)"
)
_SWIFT_TEST_ATTRIBUTE = re.compile(
    r"(?m)^@\n(?:(?:Testing\n\.\n)?(?P<trait>Test|Suite)\n(?!\.\n)|`?objc`?\n(?P<args>\(\.\.\.\))\n)")
_SWIFT_TYPE_METHOD = re.compile(r"(?m)^(?:static|class)$")
_SWIFT_EFFECTS = re.compile(r"(?m)^(?:async|rethrows|throws(?:\n\(.*\))?)\n")
_SWIFT_XCTEST_SIGNATURES = {"()", "()->Void", "()->Swift.Void", "()->()"}
_SWIFT_NONVOID_RETURNS = {"Int", "Bool", "String", "Double"}
_SWIFT_GENERICS = re.compile(r"<(?:->|[^<>])*+>")
_SWIFT_SUPERCLASS = re.compile(rf"(?m)^:\n({_SWIFT_PATH})?")
_SWIFT_RAW_PATH = rf"{_SWIFT_IDENTIFIER}(?:\s*\.\s*{_SWIFT_IDENTIFIER})*"
_SWIFT_CENSUS = re.compile(
    r"(?P<member>\.{2,}|\.\s*(?:import|func|class|struct|enum|actor|protocol|typealias)\b)"
    rf"|\bimport\s+(?:(?:class|struct|enum|protocol|typealias|func|var|let)\s+)?(?P<module>{_SWIFT_RAW_PATH})"
    r"|@\s*`?objc`?\s*\(\s*(?P<selector>`?test)"
    rf"|@\s*(?P<attribute>{_SWIFT_RAW_PATH})|#(?P<macro>{_SWIFT_IDENTIFIER})"
    r"|\b(?P<method>func)\s+`?test"
    rf"|\b(?P<type>class|struct|enum|actor|protocol|typealias)\s+"
    rf"(?!(?:func|var|subscript)\b)(?P<name>{_SWIFT_IDENTIFIER})"
)
_SWIFT_KNOWN_ATTRIBUTES = {
    "Test", "Suite", "Tag", "testable", "available", "MainActor", "Sendable", "unchecked",
    "preconcurrency", "retroactive", "discardableResult", "escaping", "autoclosure", "convention",
    "isolated", "concurrent", "objc", "objcMembers", "nonobjc", "inline", "inlinable",
    "usableFromInline", "frozen", "globalActor", "propertyWrapper", "resultBuilder", "attached",
    "freestanding", "dynamicMemberLookup", "dynamicCallable", "main", "unknown", "TaskLocal",
    "_exported", "_implementationOnly", "_extern", "_spi",
}
_SWIFT_KNOWN_MACROS = {
    "if", "elseif", "else", "endif", "expect", "require", "warning", "error", "sourceLocation",
    "available", "unavailable", "file", "fileID", "filePath", "line", "column", "function",
    "dsohandle", "selector", "keyPath", "externalMacro", "Preview",
}


@dataclass
class _SwiftNode:
    text: str
    start: int
    end: int
    guards: str
    children: list[_SwiftNode]


def _swift_group_end(delimiters: Iterable[tuple[str, int]]) -> int | None:
    """Where an already open parenthesis or block comment closes, allowing nested ones."""
    nested = ["("]
    for text, end in delimiters:
        match text:
            case "(":
                nested.append(text)
            case ")":
                nested.pop()
                if not nested:
                    return end
    return None


def _swift_block_comment_end(source: str, cursor: int) -> int | None:
    return _swift_group_end(
        (_SWIFT_NESTING[delimiter.group()], delimiter.end())
        for delimiter in _SWIFT_COMMENT.finditer(source, cursor))


def _swift_directive_end(
    source: str, cursor: int, trivia: list[tuple[int, int]] | None,
) -> tuple[int, bool]:
    while found := _SWIFT_DIRECTIVE_END.search(source, cursor):
        start, cursor = found.span()
        match found.lastgroup:
            case "line_comment":
                if trivia is not None:
                    trivia.append((start, cursor))
                return cursor, True
            case "block_comment":
                end = _swift_block_comment_end(source, cursor)
                if end is None:
                    return len(source), False
                if trivia is not None:
                    trivia.append((start, end))
                cursor = end
                if _SWIFT_NEWLINE.search(source, start, end):
                    # Do not swallow possible declarations after a multiline comment.
                    return cursor, _SWIFT_DIRECTIVE_TRAILER.match(source, cursor) is not None
            case _:
                return start, True
    return len(source), True


def _swift_string_end(source: str, cursor: int, quote: str, hashes: str) -> int | None:
    multiline = quote == '"""'
    escape = r"(?s:.)" if multiline else r"[^\r\n]"
    newline = "" if multiline else r"|(?P<newline>[\r\n])"
    delimiter = re.compile(rf'(?P<close>{quote}{hashes})|\\{hashes}(?:(?P<interpolation>\()|{escape}){newline}')
    while found := delimiter.search(source, cursor):
        cursor = found.end()
        match found.lastgroup:
            case "close":
                return cursor
            case "interpolation":
                end = _swift_group_end((token.text, token.end) for token in _swift_scan(source, cursor))
                if end is None or (not multiline and _SWIFT_NEWLINE.search(source, cursor, end)):
                    return None
                cursor = end
            case "newline":
                return None
    return None


def _swift_bare_regex_end(source: str, start: int) -> int | None:
    literal = _SWIFT_BARE_REGEX.match(source, start)
    if not literal:
        return None
    # SE-0354: an unmatched ')' is an operator use such as foo(/x)/2,
    # not a regex. Parentheses inside a character class are literal.
    nested = []
    for delimiter in _SWIFT_REGEX_GROUP.findall(literal.group()):
        match delimiter, nested:
            case ("[", _) | ("(", [] | [*_, "("]):
                nested.append(delimiter)
            case ("]", [*_, "["]) | (")", [*_, "("]):
                nested.pop()
            case ")", []:
                return None
    return literal.end()


def _swift_literal_end(source: str, token: re.Match, operand: bool) -> int | None:
    start, cursor = token.span()
    match token.lastgroup:
        case "quote":
            quote, hashes = token["quote"], token["hashes"]
            if quote == '"""':
                # An extended single-line literal may start with two literal quotes.
                if hashes and (end := _swift_string_end(source, cursor - 2, '"', hashes)):
                    return end
                if not _SWIFT_MULTILINE_START.match(source, cursor):
                    return None
            return _swift_string_end(source, cursor, quote, hashes)
        case "regex":
            closing = f"/{token['regex']}"
            char = "." if _SWIFT_MULTILINE_START.match(source, cursor) else r"[^\r\n]"
            literal = re.compile(rf"(?s)(?:\\{char}|(?!{closing}){char})*{closing}").match(source, cursor)
            return literal and literal.end()
        case "operator" if operand and "/" in token["operator"]:
            return _swift_bare_regex_end(source, start)
    return None


def _swift_scan(
    source: str, cursor: int, trivia: list[tuple[int, int]] | None = None,
) -> Iterator[_SwiftNode]:
    guards = []
    previous, previous_end = "(", cursor
    while found := _SWIFT_TOKEN.search(source, cursor):
        start, cursor = found.span()
        text = found.group()
        kind = found.lastgroup
        if kind in {"if", "branch", "endif"}:
            cursor, balanced = _swift_directive_end(source, cursor, trivia)
            text = source[start:cursor]
            if not balanced:
                yield _SwiftNode("<unbalanced>", start, cursor, "", [])
        match kind, guards:
            case "if", _:
                guards.append(f"{text}\n")
            case "branch", [*outer, branches]:
                guards = [*outer, f"{branches}{text}\n"]
            case "endif", [*outer, _]:
                guards = outer
            case "branch" | "endif", _:
                yield _SwiftNode("<unbalanced>", start, cursor, "", [])
            case "comment" | "block_comment", _:
                if kind == "block_comment":
                    end = _swift_block_comment_end(source, cursor)
                    if end is None:
                        yield _SwiftNode("<unbalanced>", start, len(source), "", [])
                        return
                    cursor = end
                if trivia is not None:
                    trivia.append((start, cursor))
            case _:
                # An infix slash needs balanced whitespace. With no space on its
                # right, a regex can start after trivia, or in operand position
                # (including inside a prefix operator token such as ^^/x/).
                operand = previous not in {"func", "operator"} and (
                    previous in _SWIFT_EXPRESSION_INTRODUCERS or source[previous_end:start])
                if end := _swift_literal_end(source, found, operand):
                    cursor, text = end, "<literal>"
                    if trivia is not None and found.lastgroup != "operator":
                        trivia.append((start, cursor))
                elif kind in {"quote", "regex"} or text == "'":
                    yield _SwiftNode("<unbalanced>", start, len(source), "", [])
                    return
                yield _SwiftNode(text, start, cursor, "".join(guards), [])
                previous, previous_end = text, cursor
    if guards:
        yield _SwiftNode("<unbalanced>", cursor, cursor, "", [])


def _swift_tree(tokens: Iterable[_SwiftNode]) -> tuple[list[_SwiftNode], bool]:
    root = siblings = []
    unclosed = []
    balanced = True
    for token in tokens:
        match token.text, unclosed:
            case "(" | "[" | "{", _:
                siblings.append(token)
                unclosed.append((token.text, token, siblings))
                siblings = token.children
            case (
                (")", [*_, ("(", group, parent)])
                | ("]", [*_, ("[", group, parent)])
                | ("}", [*_, ("{", group, parent)])
            ):
                group.text += f"...{token.text}" if siblings else token.text
                group.end = token.end
                siblings = parent
                unclosed.pop()
            case ")" | "]" | "}" | "<unbalanced>", _:
                balanced = False
            case _:
                siblings.append(token)
    # Alternative #if branches can each open the brace that one shared '}' closes.
    # Keep what follows an unclosed delimiter visible beside it.
    for _, group, parent in reversed(unclosed):
        parent += group.children
    return root, balanced and not unclosed


class _SwiftSuite(NamedTuple):
    path: str
    header: str
    superclass: str | None


_SwiftSuiteKey = tuple[Path, str]


def _swift_superclass(signature: str) -> str | None:
    for _ in range(signature.count("<")):  # innermost generic clauses first
        signature = _SWIFT_GENERICS.sub("", signature)
    base = _SWIFT_SUPERCLASS.search(signature)
    return (base[1] or "").replace("\n", "").replace("`", "") if base else None


class _SwiftProtection:
    def __init__(self) -> None:
        self.opaque: dict[str, tuple[Path, ...]] = {}
        self.uncertain_types: dict[str, set[tuple[str, str]]] = defaultdict(set)

    def census(
        self, path: str, source: str, roots: tuple[Path, ...], trivia: list[tuple[int, int]],
        resolved: set[int], bodies: list[range], protocols: list[range], balanced: bool,
    ) -> None:
        # Only the lexer can excuse comments and literals. The raw census does not
        # depend on the declaration grammar and retains every source offset.
        pieces, end = [], 0
        for start, stop in trivia:
            pieces.extend((source[end:start], " " * (stop - start)))
            end = stop
        pieces.append(source[end:])
        text = "".join(pieces)
        types, unresolved_types = set(), set()
        test_context, unexplained, unknown_macro, orphan_suite = False, False, False, False
        functions = iter(bodies)
        body = next(functions, range(0))
        for token in _SWIFT_CENSUS.finditer(text):
            start = token.start()
            while body and start >= body.stop:
                body = next(functions, range(0))
            if token["member"]:
                continue
            if module := token["module"]:
                test_context |= module.split(".")[0].strip(" \t\r\n`") in {"Testing", "XCTest"}
            elif token["selector"]:
                test_context = True
                unexplained |= start not in resolved
            elif attribute := token["attribute"]:
                name = re.sub(r"[\s`]", "", attribute)
                trait = name.rsplit(".", 1)[-1]
                if trait == "Test":
                    test_context = True
                    unexplained |= start not in resolved
                elif trait == "Suite":
                    test_context = True
                    orphan_suite |= start not in resolved
                if start not in body:
                    unknown_macro |= name.removeprefix("Testing.") not in _SWIFT_KNOWN_ATTRIBUTES
            elif macro := token["macro"]:
                unknown_macro |= start not in body and macro not in _SWIFT_KNOWN_MACROS
            elif token["method"]:
                if start not in body and not any(start in protocol for protocol in protocols):
                    test_context = True
                    unexplained |= start not in resolved
            else:
                name = token["name"].strip("`")
                types.add(name)
                if token["type"] == "typealias" or start not in resolved:
                    unresolved_types.add(name)
        unknown_test_macro = test_context and unknown_macro
        if unexplained or orphan_suite or unknown_test_macro or (test_context and not balanced):
            self.opaque[path] = roots
        if orphan_suite or unknown_test_macro or not balanced:
            unresolved_types = types
        for name in unresolved_types:
            self.uncertain_types[name].add((path, source))


def _swift_tests(
    path: str, source: str, roots: tuple[Path, ...], suites: dict[_SwiftSuiteKey, list[_SwiftSuite]],
    protection: _SwiftProtection | None = None,
) -> dict[str, dict]:
    """Collect test-like declarations without assuming which targets compile the file."""
    package = str(roots[0])
    # Any enclosing package may compile this source. The outermost root groups
    # all sources that could share one of those packages, without parsing manifests.
    suite_root = roots[-1]
    found, occurrences = {}, defaultdict(count)
    resolved, bodies, protocols, trivia = set(), [], [], []
    line_starts = [line.start() for line in re.finditer("(?m)^", source)]

    def position(offset):
        """The 1-based line and UTF-8 column that Swift reports for an offset."""
        line = bisect_right(line_starts, offset)
        return line, len(source[line_starts[line - 1]:offset].encode()) + 1

    def visit(nodes, parent, enclosing, extended, could_be_xctest):
        lines = [f"{node.text}\n" for node in nodes]
        at = dict(zip(accumulate(map(len, lines), initial=0), nodes))
        for declaration in _SWIFT_DECLARATION.finditer("".join(lines)):
            first = at[declaration.start()]
            beginning = first.start
            body = at[declaration.start("body")]
            name = declaration["name"].replace("\n", "").replace("`", "")
            qualified = f"{parent}.{name}" if parent else name
            suite = suite_root, qualified
            # Directives after the first attribute are already part of the source.
            header = first.guards + enclosing + source[beginning:body.start]
            kind, prefix = declaration["kind"], declaration["prefix"]
            testing, selectors = False, {}
            offset = declaration.start()
            for attribute in _SWIFT_TEST_ATTRIBUTE.finditer(prefix):
                first_attr = at[offset + attribute.start()].start
                if attribute["args"]:
                    selector = at[offset + attribute.start("args")].children[0].text.strip("`")
                    if selector.startswith("test"):
                        selectors[first_attr] = f"{parent}.{selector}"
                elif attribute["trait"] == ("Test" if kind == "func" else "Suite"):
                    testing = kind == "func"
                    if protection is not None:
                        resolved.add(first_attr)
            if protection is not None:
                start = at[declaration.start("kind")].start
                resolved.add(start)
            match kind:
                case "func":
                    signature = _SWIFT_EFFECTS.sub("", declaration["signature"]).replace("\n", "")
                    xctest = (could_be_xctest and (name.startswith("test") or selectors)
                              and not _SWIFT_TYPE_METHOD.search(prefix))
                    if protection is not None:
                        bodies.append(range(body.start, body.end))
                        # A named return type can be an alias for Void. If it is not
                        # a standard non-Void return, do not certify this as a helper.
                        if (xctest and signature.startswith("()->")
                                and signature not in _SWIFT_XCTEST_SIGNATURES
                                and signature[4:].removeprefix("Swift.") not in _SWIFT_NONVOID_RETURNS):
                            resolved.discard(start)
                        else:
                            resolved.update(selectors)
                    if testing or (xctest and signature in _SWIFT_XCTEST_SIGNATURES):
                        occurrence = next(occurrences[qualified])
                        names = {qualified} if testing else {qualified, *selectors.values()}
                        found[f"swift:{package}:{path}:{qualified}:{occurrence}"] = {
                            "source": header + source[body.start:body.end],
                            "aliases": names | {f"{root}::{name}" for root in roots for name in names},
                            "language": "swift",
                            "display": f"{path}:{qualified}",
                            "path": path,
                            "package": package,
                            "package_roots": roots,
                            "qualified": qualified,
                            "extended": extended,
                            "xctest_suite": None if testing else (suite_root, parent),
                            "declaration_span": (position(beginning), position(body.start)),
                        }
                case "extension":
                    # A superclass may come from another target or module. A source
                    # scan cannot safely rule out XCTest for it or for an extension.
                    visit(body.children, qualified, header, suite, True)
                case "protocol":
                    protocols.append(range(body.start, body.end))
                case _:
                    superclass = _swift_superclass(declaration["signature"]) if kind == "class" else None
                    suites[suite].append(_SwiftSuite(path, header, superclass))
                    visit(body.children, qualified, header, extended, superclass is not None)

    tree, balanced = _swift_tree(_swift_scan(source, 0, trivia if protection is not None else None))
    visit(tree, "", "", None, False)
    if protection is not None:
        protection.census(path, source, roots, trivia, resolved, bodies, protocols, balanced)
    return found


def _swift_suite_headers(
    suite: _SwiftSuiteKey, suites: dict[_SwiftSuiteKey, list[_SwiftSuite]],
    by_name: dict[str, list[_SwiftSuite]], uncertain_types: dict[str, set[tuple[str, str]]],
) -> tuple[Counter[tuple[str, str]], frozenset[tuple[str, str]], frozenset[str], Counter[_SwiftSuite]]:
    """Keep all plausible base/extension headers without assigning them to targets."""
    root, name = suite

    def declarations(name):
        return suites.get((root, name)) or by_name.get(name, ())

    # Another extension can declare a nested type, so its enclosing types count too.
    scopes = name.split(".")
    names = list(accumulate(scopes, "{}.{}".format))
    missing = {(name, "") for name in names if not declarations(name)}
    if (root, scopes[0]) not in suites:  # `extension Module.Suite`
        names += accumulate(scopes[1:], "{}.{}".format)
    seen, aliases, headers = set(names), set(), Counter()
    superclass_names = set()
    for name in names:  # grows while superclasses are found
        aliases.update(part for part in name.split(".") if part in uncertain_types)
        for path, header, base in declarations(name):
            headers[path, header] += 1
            if base is None:
                continue
            if not base:
                missing.add((name, base))
                continue
            # A declaration in another package is a candidate, but can still be shadowed locally.
            bases = [base, base.partition(".")[2]]
            bases.extend(f"{scope}.{base}" for scope in accumulate(name.split("."), "{}.{}".format))
            if not any((root, candidate) in suites for candidate in bases):
                missing.add((name, base))
            for candidate in filter(None, bases):
                superclass_names.add(candidate)
                if candidate not in seen:
                    seen.add(candidate)
                    names.append(candidate)
    # Even declarations outside the preferred package can shadow an imported superclass.
    superclass_declarations = Counter(
        item for name in superclass_names for item in by_name.get(name, ())
    )
    return headers, frozenset(missing), frozenset(aliases), superclass_declarations


def _swift_manifest(path: Path) -> bool:
    return re.fullmatch(r"Package(?:@swift-.*)?\.swift", path.name) is not None


def _tests_at(ref: str, protection: _SwiftProtection | None = None) -> tuple[dict[str, dict], str]:
    listing = timed(["git", "ls-tree", "-r", "--name-only", "-z", ref])
    if listing.returncode:
        return {}, listing.stdout + listing.stderr
    found, swift_tests = {}, {}
    swift_suites = defaultdict(list)
    listing_paths = listing.stdout.split("\0")
    packages = {Path(path).parent for path in listing_paths
                if path == "Package.swift" or path.endswith("/Package.swift")}
    for path in listing_paths:
        roots = ()
        if path.endswith(".swift"):
            source = Path(path)
            if not _swift_manifest(source) or source.parent not in packages:
                roots = tuple(parent for parent in source.parents if parent in packages)
        if not roots and not path.endswith((".py", ".rs")):
            continue
        blob = timed(["git", "show", f"{ref}:{path}"])
        if blob.returncode:
            return {}, blob.stdout + blob.stderr
        try:
            if path.endswith(".py"):
                tests = _python_tests(path, blob.stdout)
            elif roots:
                swift_tests.update(_swift_tests(path, blob.stdout, roots, swift_suites, protection))
                continue
            else:
                tests = _rust_tests(path, blob.stdout)
        except SyntaxError:
            continue
        found.update(tests)
    by_name = defaultdict(list)
    if protection is not None:
        for (_, name), group in swift_suites.items():
            by_name[name].extend(group)
    uncertain_types = protection.uncertain_types if protection is not None else {}
    headers = {None: (Counter(), frozenset(), frozenset(), Counter())}
    all_headers = None
    for record in swift_tests.values():
        suite = record["xctest_suite"] or record["extended"]
        if suite not in headers:
            resolved, missing, aliases, bases = _swift_suite_headers(
                suite, swift_suites, by_name, uncertain_types,
            )
            # The framework root is normally missing from source but can still be shadowed.
            if aliases or any(base not in {"XCTestCase", "XCTest.XCTestCase"} for _, base in missing):
                # An alias or unresolved reference can lead to any suite.
                if all_headers is None:
                    all_headers = Counter((item.path, item.header) for group in swift_suites.values()
                                          for item in group)
                    all_headers.update({item for group in uncertain_types.values() for item in group})
                resolved = all_headers
            headers[suite] = resolved, missing, aliases, bases
        resolved, missing, aliases, bases = headers[suite]
        record["suite_headers"] = resolved
        if protection is not None:
            record["suite_state"] = bool(resolved), missing, aliases, bases
    found.update(swift_tests)
    return found, ""


def _same_test(before: dict, after: dict) -> bool:
    return before["source"] == after["source"] and (
        "suite_headers" not in before or (
            before.get("suite_state") == after.get("suite_state")
            and not (before["suite_headers"] - after["suite_headers"])
        )
    )


def check_existing_tests(base: str, exempt: frozenset[str] = frozenset()) -> tuple[bool, str]:
    """`exempt`: paths whose exact content was externally approved (`--add-only-allow`); test
    functions in them may change, every other existing test may not."""
    common = timed(["git", "merge-base", base, "HEAD"])
    if common.returncode:
        return False, common.stdout + common.stderr
    base = common.stdout.strip()
    base_swift, head_swift = _SwiftProtection(), _SwiftProtection()
    before, error = _tests_at(base, base_swift)
    if error:
        return False, error
    after, error = _tests_at("HEAD", head_swift)
    if error:
        return False, error
    changed, reported = [], set()
    for key, record in before.items():
        path = record.get("path")
        if path not in exempt and (key not in after or not _same_test(record, after[key])):
            changed.append(f"{record['display']}: {'deleted' if key not in after else 'modified'}")
            reported.add(path)
            if key in after and "suite_headers" in record:
                reported.update(suite_path for suite_path, _ in record["suite_headers"] - after[key]["suite_headers"])
    # An enclosing package can use a custom target inside a nested package.
    packages = {root for record in before.values() for root in record.get("package_roots", ())}
    packages.update(root for roots in base_swift.opaque.values() for root in roots)
    if packages:
        diff = timed(["git", "diff", "--name-status", "--no-renames", "-z", base, "HEAD"])
        if diff.returncode:
            return False, diff.stdout + diff.stderr
        fields = iter(diff.stdout.split("\0"))
        for status, path in zip(fields, fields):
            if path in exempt:
                continue
            manifest = Path(path)
            if manifest.parent in packages and _swift_manifest(manifest):
                changed.append(f"{path}: SwiftPM manifest changed in a package with existing tests")
            if path not in reported and (path in base_swift.opaque or (
                status != "A" and not packages.isdisjoint(head_swift.opaque.get(path, ()))
            )):
                changed.append(f"{path}: unresolved Swift test syntax; leave this file unchanged")
    return not changed, "\n".join(changed)


def _matches_test_id(test_id: str, record: dict) -> bool:
    return test_id in record["aliases"] or (
        record["language"] == "rust" and test_id.rsplit("::", 1)[-1] in record["aliases"]
    )


def _added_tests(test_id: str, records: dict[str, dict], before: dict[str, dict]) -> dict[str, dict]:
    """The tests an ID names that `before` lacks."""
    named = {key: record for key, record in records.items() if _matches_test_id(test_id, record)}
    if "::" in test_id:
        # `Package::test` is an exact Swift ID, but its last part can also match a Rust test.
        named = {key: record for key, record in named.items() if key.startswith("swift:")} or named
    added = {key: record for key, record in named.items() if key not in before}
    # It also names tests below nested manifests; the package's own test comes first.
    return {key: record for key, record in added.items()
            if test_id == f"{record.get('package')}::{record.get('qualified')}"} or added


_UNITTEST_ONE = """import importlib.util, sys, unittest
path, name = sys.argv[1:]
spec = importlib.util.spec_from_file_location("_factory_repro", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromName(name, module))
raise SystemExit(not result.wasSuccessful())
"""


# Factory PM moved XCTest repros from #1185 to #1320: a completion does not prove which body ran.
_XCTEST_REPRO_UNSUPPORTED = (
    "XCTest bug repros are not supported yet. Write the repro as a Swift Testing @Test instead. "
    "See follow-up issue #1320."
)


def _swift_selector(record: dict) -> str:
    name = re.escape(record["qualified"].replace(".", "/")).replace("/", "[./]", 1)
    return rf"^(?:[^./]+\.)?{name}(?:\(|$)"


def _swift_repro_packages(test_id: str, record: dict) -> list[Path]:
    """The packages that may compile the test, nearest first. A qualified ID allows only its own."""
    name = record["qualified"]
    return [root for root in record["package_roots"] if test_id in {name, f"{root}::{name}"}]


def _swift_repro_checks(test_id: str, record: dict) -> list[config.Check]:
    # bug-repro belongs to the attempt tier, where later-tier checks are skipped.
    return [check for root in _swift_repro_packages(test_id, record) for check in cfg.checks
            if (check.swift_package, check.when) == (root, "attempt")]


def _repro_command(test_id: str, record: dict) -> tuple[list[str], bool]:
    language = record["language"]
    for check in cfg.checks:
        if language == "python" and "pytest" in check.run:
            selector = next(alias for alias in record["aliases"] if "::" in alias)
            return (
                [*check.run[:check.run.index("pytest") + 1], selector],
                check.name in GPU_CHECKS,
            )
        if language == "python" and "unittest" in check.run:
            runner = check.run.index("unittest")
            prefix = check.run[:runner - 1] if runner and check.run[runner - 1] == "-m" else check.run[:runner]
            return (
                [*(prefix or [sys.executable]), "-c", _UNITTEST_ONE, record["path"], record["qualified"]],
                check.name in GPU_CHECKS,
            )
        if language == "rust" and "cargo" in check.run and "test" in check.run:
            separator = check.run.index("--") if "--" in check.run else len(check.run)
            return (
                [*check.run[:separator], test_id, *check.run[separator:]],
                check.name in GPU_CHECKS,
            )
    if language == "python" and "::" not in test_id:
        return [sys.executable, "-c", _UNITTEST_ONE, record["path"], record["qualified"]], False
    if language == "python":
        return [sys.executable, "-m", "pytest", test_id], False
    match language:
        case "rust":
            return ["cargo", "test", test_id], False
    raise ValueError(f"no standalone repro command for {language}")


@contextmanager
def _repro_checkout(ref: str):
    with tempfile.TemporaryDirectory(prefix="factory-repro-") as directory:
        checkout = Path(directory) / "checkout"
        added = timed(["git", "worktree", "add", "--detach", str(checkout), ref])
        try:
            yield checkout, added if added.returncode else None
        finally:
            if not added.returncode:
                timed(["git", "worktree", "remove", "--force", str(checkout)])


def _run_at(
    ref: str, command: list[str]
) -> tuple[subprocess.CompletedProcess, bool]:
    with _repro_checkout(ref) as (checkout, error):
        if error is not None:
            return error, False
        return timed(command, cwd=checkout, pythonpath=checkout), True


_TERMINAL_STYLE = re.compile(r"\x1b\[[0-9;]*m")
_SWIFT_BUILD_ERROR = re.compile(r"(?m)^(?:error: .+\.swift:\d+:\d+ |.+\.swift:\d+:\d+: error: )")


def _swift_testing_outcome(events: Path, record: dict, checkout: Path) -> str | None:
    selector = re.compile(_swift_selector(record))
    source_path = checkout.resolve() / record["path"]
    first, last = record["declaration_span"]
    tests, ran, failed = {}, set(), set()
    passed = False
    try:
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                match row["kind"], row["payload"]:
                    case "test", {"kind": "function", "id": test, "sourceLocation": location} as function:
                        path = Path(location.get("_filePath", location.get("filePath", "")))
                        if (first <= (location["line"], location["column"]) <= last and path == source_path
                                and selector.search(test)):
                            tests[test] = function["isParameterized"]
                    case "event", {"kind": kind, "testID": test} as event if test in tests:
                        match kind:
                            case "testStarted" if not tests[test]:
                                # ABI v0 omits case events for non-parameterized tests.
                                ran.add(test)
                            case "testCaseEnded":
                                ran.add(test)
                            case "testCancelled" | "testSkipped":
                                ran.discard(test)
                            case "issueRecorded":
                                issue = event["issue"]
                                if issue.get("isFailure", not issue.get("isKnown")):
                                    failed.add(test)
                            case "testEnded" if test in ran:
                                passed = True
                        if test in failed and test in ran:
                            return "failed"
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return "passed" if passed else None


def _run_swift_repro(
    check: config.Check, record: dict, execution, ref: str | None = None,
) -> tuple[subprocess.CompletedProcess, str | None]:
    command = [*check.run, "--filter", _swift_selector(record)]
    lock = _acquire_exclusive(execution) if check.name in GPU_CHECKS else None
    try:
        worktree = nullcontext((Path.cwd(), None)) if ref is None else _repro_checkout(ref)
        with worktree as (checkout, error):
            if error is not None:
                return error, None
            with tempfile.TemporaryDirectory(prefix="factory-swift-repro-") as directory:
                events = Path(directory).resolve() / "events.jsonl"
                command.extend(["--event-stream-output-path", str(events), "--event-stream-version", "0"])
                process = timed(command, cwd=checkout, pythonpath=checkout)
                return process, _swift_testing_outcome(events, record, checkout)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc)), None
    finally:
        if lock is not None:
            _release_exclusive(execution, lock)


def _repro_head_record(
    test_id: str, test_key: str, test_record: dict, head: dict[str, dict],
) -> tuple[dict | None, str]:
    record = head.get(test_key)
    if record is None or not _matches_test_id(test_id, record):
        return None, f"declared reproduction test `{test_id}` is missing at HEAD"
    if record.get("xctest_suite"):
        return None, _XCTEST_REPRO_UNSUPPORTED
    if not _same_test(test_record, record):
        return None, f"declared reproduction test changed at HEAD: `{test_id}`"
    return record, ""


def _swift_head_failure(
    test_id: str, check: config.Check, process: subprocess.CompletedProcess, outcome: str | None,
) -> str:
    match outcome:
        case "failed":
            reason = "reproduction test still fails at HEAD"
        case _:
            reason = f"selected Swift test `{test_id}` did not pass in execution"
    return f"{reason} ({check.name}, exit {process.returncode})\n{process.stdout}{process.stderr}"


def _select_swift_repro(
    test_id: str, head_record: dict, execution,
) -> tuple[config.Check | None, str]:
    """Choose by execution at HEAD; a red revision may not compile in any framework."""
    checks = _swift_repro_checks(test_id, head_record)
    if not checks:
        settings = " or ".join(f"`swift_package = {json.dumps(str(package), ensure_ascii=False)}`"
                               for package in _swift_repro_packages(test_id, head_record))
        return None, (f"no Swift repro check declared for `{test_id}`: add "
                      f"{settings} to its attempt-tier `[[gate.check]]` in {CONFIG_NAME}")
    failures = []
    for check in checks:
        process, outcome = _run_swift_repro(check, head_record, execution)
        match process.returncode, outcome:
            case 0, "passed":
                return check, ""
        failures.append(_swift_head_failure(test_id, check, process, outcome))
        if outcome is not None:
            break
    return None, "\n".join(failures)


def _check_swift_reproduction(
    test_id: str, test_key: str, test_record: dict, test_commit: str, head: dict[str, dict], execution,
) -> list[tuple[str, str, str]]:
    head_record, error = _repro_head_record(test_id, test_key, test_record, head)
    if head_record is None:
        return [("bug-repro-head", "FAIL", error)]
    check, error = _select_swift_repro(test_id, head_record, execution)
    if check is None:
        return [("bug-repro-head", "FAIL", error)]

    process, outcome = _run_swift_repro(check, test_record, execution, test_commit)
    # Xcode's build system colors diagnostics even when they are captured.
    output = _TERMINAL_STYLE.sub("", process.stdout + process.stderr)
    match process.returncode, outcome:
        case 124, _:
            return [("bug-repro-before", "FAIL", output)]
        case _, None if not _SWIFT_BUILD_ERROR.search(output):
            return [("bug-repro-before", "FAIL", f"selected Swift test `{test_id}` did not run\n{output}")]
        case (0, _) | (_, "passed"):
            return [("bug-repro-before", "FAIL", "test does not reproduce the bug: it passes at the test commit")]
    return [("bug-repro-before", "EXPECTED FAIL", output), ("bug-repro-head", "PASS", "")]


def check_bug_reproduction(
    base: str, test_id: str | None, no_repro_test: str | None, execution=None
) -> list[tuple[str, str, str]]:
    if no_repro_test:
        return [("bug-repro", f"SKIP (No repro test: {no_repro_test})", "")]
    if not test_id:
        return [(
            "bug-repro",
            "FAIL",
            "bug ticket needs a `Repro test:` handoff line or `No repro test:` ticket line",
        )]
    commits = timed(["git", "rev-list", "--reverse", "--first-parent", f"{base}..HEAD"])
    if commits.returncode:
        return [("bug-repro", "FAIL", commits.stdout + commits.stderr)]
    revisions = commits.stdout.split()
    if len(revisions) < 2:
        return [(
            "bug-repro",
            "FAIL",
            "bug ticket needs a test commit followed by a separate fix commit",
        )]
    before, error = _tests_at(base)
    if error:
        return [("bug-repro", "FAIL", error)]
    head, error = _tests_at("HEAD")
    if error:
        return [("bug-repro", "FAIL", error)]
    for test_commit in revisions:
        with_test, error = _tests_at(test_commit)
        if error:
            return [("bug-repro", "FAIL", error)]
        # HEAD also decides what the ID names, so an earlier commit's Rust test can't claim a Swift ID.
        named = _added_tests(test_id, {**with_test, **head}, before)
        added = [(key, record) for key, record in with_test.items() if key in named]
        if added:
            break
    else:
        return [(
            "bug-repro",
            "FAIL",
            f"no bug-ticket commit adds declared reproduction test `{test_id}`",
        )]
    if any(record.get("xctest_suite") for _, record in added):
        return [("bug-repro-before", "FAIL", _XCTEST_REPRO_UNSUPPORTED)]
    match sorted({record["language"] for record in named.values()}):
        case [_, *_, "swift"] as languages:
            error = f"`{test_id}` is ambiguous: the branch adds matching tests in {' and '.join(languages)}"
            return [("bug-repro", "FAIL", f"{error}; use a `::`-qualified ID")]
    if test_commit == revisions[-1]:
        return [(
            "bug-repro",
            "FAIL",
            "bug ticket needs a test commit followed by a separate fix commit",
        )]
    test_key, test_record = added[0]
    match test_record["language"]:
        case "swift":
            return _check_swift_reproduction(test_id, test_key, test_record, test_commit, head, execution)

    command, exclusive = _repro_command(test_id, test_record)
    gpu_lock = _acquire_exclusive(execution) if exclusive else None
    try:
        reproduced, ran = _run_at(test_commit, command)
        if not ran or reproduced.returncode == 124:
            return [(
                "bug-repro-before",
                "FAIL",
                reproduced.stdout + reproduced.stderr,
            )]
        if reproduced.returncode == 0:
            return [(
                "bug-repro-before",
                "FAIL",
                "test does not reproduce the bug: it passes at the test commit",
            )]
        results = [(
            "bug-repro-before",
            "EXPECTED FAIL",
            reproduced.stdout + reproduced.stderr,
        )]
        _, error = _repro_head_record(test_id, test_key, test_record, head)
        if error:
            return [*results, ("bug-repro-head", "FAIL", error)]
        fixed = timed(command, cwd=Path.cwd(), pythonpath=Path.cwd())
        return [
            *results,
            (
                "bug-repro-head",
                "PASS" if fixed.returncode == 0 else "FAIL",
                "" if fixed.returncode == 0 else "reproduction test still fails at HEAD\n" + fixed.stdout + fixed.stderr,
            ),
        ]
    finally:
        if gpu_lock is not None:
            _release_exclusive(execution, gpu_lock)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Quality gate for agent worktrees.")
    parser.add_argument("--base", default=None, help="base ref for leak scan and protected paths")
    parser.add_argument(
        "--report", default=".factory/gate-report.md", help="report output path"
    )
    parser.add_argument(
        "--skip",
        default="",
        help="comma-separated check names to skip "
        "(conflict-markers, leak-scan, <configured names>)",
    )
    parser.add_argument(
        "--check-timeout",
        type=int,
        default=None,
        help="per-check timeout in seconds",
    )
    parser.add_argument("--protected-override", action="store_true",
                        help="human-authorized protected-path override")
    parser.add_argument("--test-override", action="store_true",
                        help="ticket-authorized existing-test override")
    parser.add_argument("--add-only-override", action="store_true",
                        help="manager- or human-authorized edits to add-only paths")
    parser.add_argument("--add-only-allow", action="append", default=[], type=parse_add_only_allow,
                        metavar="PATH=BLOB",
                        help="externally reviewed add-only edit (repeatable): PATH may change in place only "
                        "when its committed and working-tree bytes both hash to BLOB; needs --add-only-allow-base")
    parser.add_argument("--add-only-allow-base", metavar="COMMIT",
                        help="merge-base the --add-only-allow blobs were reviewed against")
    parser.add_argument("--protected-transition", action="append", default=[],
                        type=parse_protected_transition, metavar="PATH=PRE:POST",
                        help="the one product-known reviewed protected change (given once): PATH must "
                        "change in place from blob PRE to POST, committed and working tree, against "
                        "the reviewed base; needs --protected-transition-base")
    parser.add_argument("--protected-transition-base", action="append", default=[], metavar="COMMIT",
                        help="reviewed merge-base of --protected-transition (given once)")
    parser.add_argument("--bug", action="store_true",
                        help="enforce failing-test-first and existing-test protection")
    parser.add_argument("--repro-test", help="test ID named by the worker handoff")
    parser.add_argument("--no-repro-test", help="ticket-author or authenticated-triage reason a reproduction test is impractical")
    parser.add_argument("--upstream", action="append", default=[], metavar="REF",
                        help="upstream sync: first REF is the tip, later REFs the staged head (repeatable); "
                        "protected-path hits equal to the staged head, or to the tip for paths upstream changed, "
                        "are upstream-authored, not worker edits; the leak scan diffs from the tip")
    parser.add_argument("--tier", choices=config.CHECK_TIERS, default="attempt",
                        help="attempt: every check except `when = \"pr\"`/`\"release\"` ones (reported SKIP); "
                        "pr: only the `when = \"pr\"` checks (release ones reported SKIP); "
                        "release: only the `when = \"release\"` checks")
    parser.add_argument("--blocking-mutation", action="store_true", help=argparse.SUPPRESS)
    # Passed by the dispatcher only for High heads of repositories whose check declares
    # `proof = "mutation-v1"`; that check's status then comes from its completion record.
    parser.add_argument("--mutation-proof", action="store_true", help=argparse.SUPPRESS)
    # Explicit total seconds for the opted proof check only: its enclosing timeout and the
    # runner's `--duration`. Absent: the legacy budgets. Never changes other checks.
    parser.add_argument("--mutation-duration", type=mutation_duration, default=None,
                        metavar="SECONDS", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.mutation_duration is not None and not args.mutation_proof:
        parser.error("--mutation-duration needs --mutation-proof")
    allowed = [path for path, _ in args.add_only_allow]
    if len(set(allowed)) != len(allowed):
        parser.error("--add-only-allow names a path more than once")
    if allowed and not args.add_only_allow_base:
        parser.error("--add-only-allow needs --add-only-allow-base")
    transitions, transition_bases = args.protected_transition, args.protected_transition_base
    if len(transitions) > 1 or len(transition_bases) > 1:
        parser.error("--protected-transition and --protected-transition-base are each given at most once")
    if len(transitions) != len(transition_bases):
        parser.error("--protected-transition and --protected-transition-base need each other")
    args.protected_transition = transitions[0] if transitions else None
    args.protected_transition_base = transition_bases[0] if transition_bases else None
    configure(config.load())
    previous_tmpdir = os.environ.get("TMPDIR")
    with runner.temp_root("gate") as tmpdir:
        os.environ["TMPDIR"] = tmpdir
        try:
            with lifecycle.scope(cfg.factory / "events.jsonl", "gate") as execution:
                return execute(args, execution)
        finally:
            if previous_tmpdir is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = previous_tmpdir


def toolchain() -> dict[str, str]:
    values = {}
    for name, command in (
        ("rocm", ["hipconfig", "--version"]),
        ("kernel", ["uname", "-r"]),
        ("amdgpu", ["modinfo", "-F", "version", "amdgpu"]),
    ):
        try:
            result = subprocess.run(
                command, capture_output=True, encoding="utf-8", errors="replace",
                timeout=5, check=False,
            )
            values[name] = result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unavailable"
        except (OSError, subprocess.TimeoutExpired):
            values[name] = "unavailable"
    return values


def execute(args: argparse.Namespace, execution) -> int:
    global CHECK_TIMEOUT
    head = None
    host = toolchain()
    execution.emit("toolchain", **host)
    if args.base is None:
        args.base = f"origin/{cfg.main}"
    if args.check_timeout is not None:
        CHECK_TIMEOUT = args.check_timeout
    skip = {name.strip() for name in args.skip.split(",") if name.strip()}
    if LEAK_RE is None:
        skip.add("leak-scan")
    audit = []  # the reviewed protected transition this run actually verified and exempted

    if args.tier == "attempt":
        head = timed(["git", "rev-parse", "--verify", "-q", "HEAD"]).stdout.strip() or "unavailable"
        if not args.protected_override:
            passed, reason, detail = check_protected_paths(
                args.base, args.upstream, args.add_only_override,
                dict(args.add_only_allow), args.add_only_allow_base,
                args.protected_transition, args.protected_transition_base,
            )
            if passed and args.protected_transition:
                path, pre, post = REVIEWED_TRANSITION
                audit.append(f"- protected-transition: {path} {pre} -> {post} "
                             f"(reviewed base {REVIEWED_TRANSITION_BASE})")
            if not passed:
                execution.outcome, execution.reason = "project_escalation", reason
                report = Path(args.report)
                report.parent.mkdir(parents=True, exist_ok=True)
                note = f" ({ADD_ONLY_NOTE})" if reason == "add_only_paths" else ""
                report.write_text(f"# Gate report\n\n- protected-paths: FAIL{note}\n\n"
                                  "## protected-paths failure\n\n```diff\n" + detail + "\n```\n")
                print(f"report: {report}\ngate FAIL: protected-paths")
                return 1
        if args.bug and not (
            args.protected_override or args.test_override or args.add_only_override
        ):
            passed, detail = check_existing_tests(args.base, frozenset(dict(args.add_only_allow)))
            if not passed:
                execution.outcome, execution.reason = "project_escalation", "protected_tests"
                report = Path(args.report)
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(
                    "# Gate report\n\n"
                    "- protected-tests: FAIL (existing test deleted or modified, or SwiftPM manifest changed)\n\n"
                    "## protected-tests failure\n\n```\n" + detail + "\n```\n"
                )
                print(f"report: {report}\ngate FAIL: protected-tests")
                return 1
    # attempt lists every configured check, pr the pr+release ones, release only its own;
    # listed checks of a later tier are reported `SKIP (<tier> tier)` instead of run.
    rank = config.CHECK_TIERS.index(args.tier)
    listed = [check for check in cfg.checks if config.CHECK_TIERS.index(check.when) >= rank]
    proofs: dict[str, tuple[str, str]] = {}  # check name -> (record-decided status, binding)
    proof_details: dict[str, str] = {}
    slot_waits: dict[str, float] = {}
    test_evidence: dict[str, dict] = {}
    unittest_checks: set[str] = set()

    def proved(check: config.Check) -> bool:
        return args.mutation_proof and check.proof == config.MUTATION_PROOF

    def command(check: config.Check) -> list[str]:
        blocking = args.blocking_mutation and (check.name == "mutation" or proved(check))
        cmd = [*check.run, *(["--blocking"] if blocking else [])]
        if rank:
            return cmd
        entry = 0
        if (Path(cmd[0]).name, *cmd[1:2]) == ("uv", "run"):
            # Leave unknown wrappers/options alone rather than rewrite their arguments.
            entry = next((i for i in range(2, len(cmd)) if cmd[i] not in {
                "--frozen", "--no-managed-python", "--no-project", "--offline",
            }), entry)
        if cmd[entry].startswith("-") or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(cmd[entry]).name):
            return cmd
        for index in range(entry + 1, len(cmd)):
            if cmd[index:index + 2] == ["-m", "unittest"]:
                unittest_checks.add(check.name)
                cmd[index:index + 2] = ["-c", (
                    "import json, os, unittest\n"
                    "class Result(unittest.TextTestResult):\n"
                    "    def addSkip(self, test, reason):\n"
                    "        super().addSkip(test, reason)\n"
                    "        self.records.append({'id': test.id(), 'name': str(test), 'reason': reason})\n"
                    "    def startTestRun(self):\n"
                    "        self.records = []\n"
                    "    def stopTestRun(self):\n"
                    "        with open(os.environ['FACTORY_UNITTEST_RESULT'], 'w') as stream:\n"
                    "            json.dump({'testsRun': self.testsRun, 'skipped': self.records}, stream)\n"
                    "class Runner(unittest.TextTestRunner):\n"
                    "    def __init__(self, **kwargs):\n"
                    "        super().__init__(resultclass=Result, **kwargs)\n"
                    "unittest.main(module=None, testRunner=Runner)\n"
                )]
                return cmd
            if not re.fullmatch(r"-[bBdEiIOPqRsSuvx]+|-(?:W|X).+", cmd[index]):
                return cmd  # a script, another module, or unsupported interpreter option
        return cmd

    def run_proved(check: config.Check) -> tuple[bool, str]:
        duration = args.mutation_duration
        cmd = [*command(check), *([] if duration is None else ["--duration", str(duration)])]
        passed, output, status, binding = run_mutation_proof(cmd, args.base, duration)
        proofs[check.name] = (status, binding)
        output, _, details = output.rpartition("\nmutation proof: ")
        proof_details[check.name] = f"mutation proof: {details}"
        return passed, output

    def run_configured(check: config.Check) -> tuple[bool, str]:
        cmd = command(check)
        if check.name in unittest_checks:
            with tempfile.TemporaryDirectory(prefix="factory-unittest-") as directory:
                record = Path(directory) / "result.json"
                record.touch()
                passed, output = run(cmd, unittest_path=record)
                try:
                    evidence = json.loads(record.read_text())
                    if (
                        not isinstance(evidence["testsRun"], int)
                        or isinstance(evidence["testsRun"], bool)
                        or evidence["testsRun"] < 0
                        or not isinstance(evidence["skipped"], list)
                        or not all(
                            isinstance(skip["name"], str) and isinstance(skip["reason"], str)
                            for skip in evidence["skipped"]
                        )
                    ):
                        raise ValueError("invalid unittest result record fields")
                    test_evidence[check.name] = evidence
                except (ValueError, OSError, KeyError, TypeError) as error:
                    return False, output + f"\nunittest result record unavailable: {error}"
                return passed, output
        duration = cfg.mutation_report_duration
        if proved(check):
            fn = lambda: run_proved(check)
        elif (duration is not None and args.tier == "pr" and not args.blocking_mutation
              and args.check_timeout is None and check.proof == config.MUTATION_PROOF
              # The runner's argparse accepts every nonempty prefix of "blocking".
              and not any(arg.startswith("--b") and "--blocking".startswith(arg) for arg in cmd)):
            fn = lambda: run([*cmd, "--duration", str(duration)], timeout=duration)
        else:
            fn = lambda: run(cmd)
        mutation = (check.name == "mutation" or check.proof == config.MUTATION_PROOF
                    or "scripts/mutation.py" in check.run)
        if args.tier != "pr" or cfg.mutation_slots is None or not mutation:
            return fn()
        with _mutation_slot(cfg.mutation_slots, lifecycle.current()) as waited:
            slot_waits[check.name] = waited
            return fn()

    configured = [(check.name, lambda c=check: run_configured(c)) for check in listed]
    registries = [
        check for check in cfg.checks
        if "scripts/mutation.py" in check.run and "--equivalents" in check.run
    ]
    checks = [
        ("conflict-markers", check_conflict_markers),
        *([("mutation-equivalents", lambda: check_mutation_equivalents(registries))]
          if registries else []),
        *configured,
        ("leak-scan", lambda: check_leaks(args.upstream[0] if args.upstream else args.base)),
    ] if args.tier == "attempt" else configured
    later_tier = {check.name: check.when for check in listed if check.when != args.tier}

    results: list[tuple[str, str, str]] = (
        check_bug_reproduction(
            args.base, args.repro_test, args.no_repro_test, execution
        )
        if args.bug and args.tier == "attempt" else []
    )
    outcome, reason = (
        ("product_feedback", "bug_reproduction_failed")
        if any(status == "FAIL" for _, status, _ in results)
        else ("completed", None)
    )
    gpu_lock = None
    try:
        for name, fn in checks:
            if name in skip or name in later_tier:
                results.append((name, f"SKIP ({later_tier[name]} tier)" if name in later_tier else "SKIP", ""))
                continue
            if name in GPU_CHECKS and gpu_lock is None:
                gpu_lock = _acquire_exclusive(execution)
            with lifecycle.scope(
                cfg.factory / "events.jsonl", "gate-check", lock=GPU_LOCK if gpu_lock else None
            ) as check:
                check.emit("check", check=name)
                passed, output = fn()
                if not passed and check.outcome == "completed":
                    check.outcome = "product_feedback"
                    check.reason = "check_failed"
                fields = {"failed_tests": failed_test_ids(output)} if not passed else {}
                if fields.get("failed_tests"):
                    fields["changed_paths"] = changed_paths(args.base)
                check.emit("result", check=name, passed=passed, **fields)
                status = proofs[name][0] if name in proofs else _check_status(
                    name, passed, output, args.blocking_mutation,
                )
                results.append((name, status, output))
            if not passed and (outcome == "completed" or check.outcome == "unknown"):
                outcome, reason = check.outcome, check.reason
    finally:
        if gpu_lock is not None:
            _release_exclusive(execution, gpu_lock)

    # Gate-written, above every check output: the dispatcher reads proof status only here.
    proof_lines = [f"Mutation proof: {name} {status.split()[0]}{binding}"
                   for name, (status, binding) in proofs.items()]
    lines = [
        "# Gate report" if args.tier == "attempt" else f"# Gate report ({args.tier} tier)", "",
        *([f"Head SHA: {head}", ""] if head is not None else []),
        *([*proof_lines, ""] if proof_lines else []),
        *[f"Mutation slot wait: {name} {waited:.3f}s" for name, waited in slot_waits.items()],
        "## Host toolchain",
        f"ROCm: {host['rocm']}", f"Kernel: {host['kernel']}", f"amdgpu: {host['amdgpu']}", "",
        *audit,
    ]
    for name, status, _ in results:
        lines.append(f"- {name}: {status}")
    for name, details in proof_details.items():
        lines += ["", f"## {name} proof", "```", details.rstrip(), "```"]
    for name, status, output in results:
        if not rank and status == "PASS" and name in test_evidence:
            record = test_evidence[name]
            evidence = [
                f"{skip['name']} ... skipped {skip['reason']!r}" for skip in record["skipped"]
            ]
            evidence.append(f"Ran {record['testsRun']} tests")
            lines += ["", f"## {name} test evidence", "```", *evidence, "```"]
        # pr-tier checks may be report-only (exit 0, findings on stdout); the reviewer sees
        # them only through this report, so keep their output when they pass too.
        if status == "FAIL" or (args.tier == "pr" and status == "PASS" and output.strip()):
            failures = failed_test_ids(output)
            if failures:
                lines += ["", f"## {name} failing tests", *[f"- `{test_id}`" for test_id in failures]]
            tail = "\n".join(output.splitlines()[-TAIL_LINES:])
            lines += ["", f"## {name} {'failure' if status == 'FAIL' else 'output'}", "```", tail, "```"]
    report = Path(args.report)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines) + "\n")

    failed = [name for name, status, _ in results if status == "FAIL"]
    summary = "gate FAIL: " + ", ".join(failed) if failed else "gate PASS"
    print(f"report: {report}")
    print(summary)
    execution.outcome, execution.reason = outcome, reason
    return 1 if failed else 0
