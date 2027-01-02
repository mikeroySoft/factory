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
import posixpath
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import contextmanager, nullcontext
from itertools import chain, pairwise
from pathlib import Path
from xml.etree import ElementTree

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
    *, binary: bool = False, input_data: bytes | None = None,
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
        cmd, cwd=cwd, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if binary else subprocess.STDOUT,
        stdin=subprocess.PIPE if input_data is not None else None,
        encoding=None if binary else "utf-8", errors=None if binary else "replace",
        start_new_session=True, env=env, pass_fds=_MUTATION_SLOT_FDS.get(),
    )
    if execution:
        execution.child(proc.pid)
        # Git paths can carry filesystem surrogate escapes; journal rows must be UTF-8.
        command = [arg if arg.isascii() else arg.encode("utf-8", "backslashreplace").decode("utf-8")
                   for arg in cmd]
    try:
        if input_data is None:
            out, err = proc.communicate(timeout=limit)
        else:
            out, err = proc.communicate(input_data, timeout=limit)
        if execution:
            execution.emit("result", command=command, returncode=proc.returncode, timed_out=False)
            if proc.returncode < 0:
                execution.outcome = "unknown"
                execution.reason = "check_terminated_by_signal"
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err if binary else "")
    except subprocess.TimeoutExpired:
        if execution:
            execution.outcome = "unknown"
            execution.reason = "check_timeout"
            execution.emit("timeout", command=command, timeout_seconds=limit)
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        if execution:
            execution.emit("result", command=command, returncode=proc.returncode, timed_out=True)
        message = f"\ncheck timed out after {limit}s"
        if binary:
            return subprocess.CompletedProcess(cmd, 124, out, err + message.encode())
        return subprocess.CompletedProcess(cmd, 124, out + message, "")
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


def _is_test_check(name: str) -> bool:
    words = set(re.split(r"[^a-z0-9]+", name.casefold()))
    return bool(words & {"test", "tests", "pytest", "unittest"}) and not words & {"lint", "mutation"}


_EXCEPTION_LINE = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Z]\w*(?::|$)")
_PYTEST_HEADING = re.compile(r"^_+\s+.*[A-Za-z0-9].*\s+_+$")


def _failure_block(lines: list[str], test_id: str) -> tuple[str, list[str]]:
    unittest_heading = re.compile(
        rf"^(?:FAIL|ERROR): \S+ \({re.escape(test_id)}\)"
    )
    cargo_heading = re.compile(rf"^---- {re.escape(test_id)} stdout ----$")
    for index, line in enumerate(lines):
        if unittest_heading.match(line):
            end = next((
                later for later in range(index + 1, len(lines))
                if re.match(r"^(?:FAIL|ERROR): \S+ \(", lines[later])
            ), len(lines))
            # The docstring's first line comes before the traceback and can look like an exception.
            start = next((
                later for later in range(index + 1, end)
                if lines[later] == "Traceback (most recent call last):"
            ), end)
            return "unittest", lines[start:end]
        if cargo_heading.match(line):
            end = next((
                later for later in range(index + 1, len(lines))
                if re.match(r"^---- [^\s]+ stdout ----$", lines[later])
            ), len(lines))
            return "cargo", lines[index:end]

    node = test_id.partition("::")[2]
    name, bracket, parameter = node.partition("[")
    pytest_name = name.replace("::", ".") + bracket + parameter
    pytest_heading = re.compile(rf"^_+\s+{re.escape(pytest_name)}\s+_+$")
    for index, line in enumerate(lines):
        if pytest_heading.match(line):
            end = next((
                later for later in range(index + 1, len(lines))
                if _PYTEST_HEADING.match(lines[later])
                or re.match(r"^(?:-+\s+Captured |=+\s)", lines[later])
            ), len(lines))
            return "pytest", lines[index:end]
    return "pytest", []


def _terminal_exception_block(block: list[str]) -> list[str]:
    start = 0
    in_message = False
    for index, line in enumerate(block):
        # Frames after an exception line are embedded in its multiline message.
        if in_message and line.startswith('  File "'):
            break
        if line in {
            "The above exception was the direct cause of the following exception:",
            "During handling of the above exception, another exception occurred:",
        }:
            start = index + 1
            in_message = False
        elif _EXCEPTION_LINE.match(line):
            in_message = True
    return block[start:]


def _test_frame(path: str, test_id: str) -> bool:
    if "::" in test_id:
        test_file = test_id.partition("::")[0]
    else:
        # unittest reports a module it cannot import as unittest.loader._FailedTest.<module>.
        _, failed_import, module = test_id.partition("._FailedTest.")
        test_file = (module if failed_import else test_id.rsplit(".", 2)[0]).replace(".", "/") + ".py"
    directory = Path(test_file).parent
    parent = Path(path).parent
    return Path(path).name == Path(test_file).name or (
        directory != Path(".")
        and (parent == directory or str(parent).endswith(f"/{directory}"))
    )


def _failure_location(
    kind: str, block: list[str], test_id: str
) -> tuple[str | None, int]:
    patterns = {
        "unittest": r'File "([^"]+)", line (\d+)',
        "cargo": r"panicked at (.+?):(\d+)(?::\d+)?:$",
        "pytest": r"^(\S.*\.py):(\d+)(?::\d+)?:",
    }
    if kind == "unittest":
        end = next((
            index for index, line in enumerate(block) if _EXCEPTION_LINE.match(line)
        ), len(block))
        block = block[:end]
    location = None, 0
    for index in reversed(range(len(block))):
        if match := re.search(patterns[kind], block[index]):
            candidate = f"{match[1]}:{match[2]}", index
            if location[0] is None:
                location = candidate
            if kind == "cargo" or _test_frame(match[1], test_id):
                return candidate
    return location


def _pytest_source_message(block: list[str]) -> str | None:
    for line in block:
        if match := re.match(r"^>\s+(.*)", line):
            source = match[1]
            if "assert" in source or "raise" in source:
                return source.strip()
    return None


def _pytest_failure_message(block: list[str]) -> str | None:
    errors = []
    for line in block:
        if match := re.match(r"^E\s+(.*)", line):
            errors.append(match[1].strip())
    for line in errors:
        if _EXCEPTION_LINE.match(line):
            return line
    for line in errors:
        if "assert" in line:
            return line
    return _pytest_source_message(block)


def _failure_message(kind: str, block: list[str], location_index: int) -> str | None:
    match kind:
        case "cargo":
            return next((
                line.strip() for line in block[location_index + 1:] if line.strip()
            ), None)
        case "unittest":
            return next((
                line.strip() for line in block[location_index + 1:]
                if _EXCEPTION_LINE.match(line)
            ), None)
        case _:
            return _pytest_failure_message(block)


def _expected_actual_line(line: str, message: str) -> str | None:
    marked = re.match(r"^[E>]\s+(.*)", line)
    candidate = marked[1].strip() if marked else line.strip()
    if candidate == message:
        return None
    if candidate.startswith(("- ", "+ ")):
        return candidate
    if candidate.lower().startswith(("expected:", "actual:", "left:", "right:")):
        return candidate
    if marked and (" == " in candidate or " != " in candidate):
        return candidate
    return None


def _expected_actual(block: list[str], message: str) -> list[str]:
    excerpt = []
    for line in block:
        candidate = _expected_actual_line(line, message)
        if candidate and candidate not in excerpt:
            excerpt.append(candidate)
            if len(excerpt) == 4:
                break
    return excerpt


def first_failure_summary(output: str, test_id: str) -> dict | None:
    """Location, message and expected/actual excerpt for the first failed test."""
    kind, block = _failure_block(output.splitlines(), test_id)
    if kind != "cargo":
        block = _terminal_exception_block(block)
    location, location_index = _failure_location(kind, block, test_id)
    message = _failure_message(kind, block, location_index)
    if location is None or message is None:
        return None
    return {
        "test": test_id,
        "location": location,
        "message": message,
        "expected_actual": _expected_actual(block, message),
    }


def failure_summary_lines(
    failed_tests: list[str], summary: dict | None
) -> list[str]:
    if not failed_tests:
        return ["could not identify failing tests"]
    lines = []
    for test_id in failed_tests:
        entry = f"- `{test_id}`"
        if summary is not None:
            entry += f" — `{summary['location']}`: {summary['message']}"
        lines.append(entry)
        if summary and summary["expected_actual"]:
            lines.append("  Expected/actual: " + " | ".join(summary["expected_actual"]))
        summary = None
    return lines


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


def _swift_fold(path: str) -> Path:
    return Path(unicodedata.normalize("NFC", path).casefold())


_SWIFT_MANIFEST = re.compile(r"Package(?:@swift-.*)?\.swift", re.IGNORECASE)


def _swift_manifest(path: Path) -> bool:
    return _SWIFT_MANIFEST.fullmatch(path.name) is not None


def _swift_packages(paths: Iterable[str]) -> set[Path]:
    return {Path(path).parent for path in paths if _SWIFT_MANIFEST.fullmatch(posixpath.basename(path))}


def _swift_roots(path: Path, packages: set[Path]) -> tuple[Path, ...]:
    if _swift_manifest(path):
        return ()
    return tuple(parent for parent in path.parents if parent in packages)


_SWIFT_REPRO_UNICODE = r"[^\x00-\x7f\s]"
_SWIFT_REPRO_NAME = rf"(?:`[^`\n]+`|(?:[^\W\d]|{_SWIFT_REPRO_UNICODE})(?:\w|{_SWIFT_REPRO_UNICODE})*)"
_SWIFT_INTERPOLATION_ARGS = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
_SWIFT_PAREN = re.compile(r"[()]")
_SWIFT_REPRO_TRIVIA = re.compile(
    r'//[^\n]*|/\*(?:/\*.*?\*/|(?!/\*|\*/).)*\*/'
    r'|(?P<hashes>\#*)(?P<quote>"""|")'
    rf'(?:\\(?P=hashes){_SWIFT_INTERPOLATION_ARGS}|\\.|(?!(?P=quote)(?P=hashes))[^\\])*'
    r'(?P=quote)(?P=hashes)'
    r'|(?P<regex_hashes>\#+)/.*?/(?P=regex_hashes)'
    r'|(?<![\w)/])/(?![/*\s])(?:\\.|\[[^\]\n]*\]|[^/\n\\\[])+/',
    re.DOTALL,
)
_SWIFT_REPRO_TOKEN = re.compile(
    r'(?<![\w.])\bimport[^\n;{}]*'
    r'|@(?P<attribute>[\w.]+)(?:<[^\n{}()]*>)?\s*'
    rf'|(?<![\w.])\b(?P<type>class|struct|enum|actor|extension|protocol)\s+'
    rf'(?P<scope>(?!func\b){_SWIFT_REPRO_NAME}(?:\s*\.\s*{_SWIFT_REPRO_NAME})*)\s*'
    r'(?P<header>(?:(?:[<:]|where\b)[^{};]*)?)\{'
    rf'|(?<![\w.])\b(?P<method>(?:class|static)\s+(?:\w+\s+)*)?func\s+(?P<name>{_SWIFT_REPRO_NAME})'
    r'\s*(?P<empty>\(\s*\)(?:[ \t]+(?:async|(?:re)?throws)(?:\([^()\n]*\))?)*)?'
    r'(?:[ \t]*->[ \t]*(?P<return>[\w.]+|\(\s*\)|[^\s]))?'
    r'|(?P<open>\{)|(?P<close>\})|;',
    re.DOTALL,
)


def _swift_args_end(source: str, start: int) -> int | None:
    steps = {"(": 1, ")": -1}
    depth = 0
    for paren in _SWIFT_PAREN.finditer(source, start):
        depth += steps[paren[0]]
        if not depth:
            return paren.end()
    return None


_SWIFT_BODY_START = re.compile(r"\s*\{")
_SWIFT_BRACE = re.compile(r"[{}]")


def _swift_body(source: str, offset: int) -> tuple[tuple[int, int, int, int], set[int]] | None:
    masked = _SWIFT_REPRO_TRIVIA.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), source)
    opening = _SWIFT_BODY_START.match(masked, offset)
    if opening is None:
        return None
    start = opening.end() - 1
    depth = 1
    for brace in _SWIFT_BRACE.finditer(masked, start + 1):
        depth += 1 if brace[0] == "{" else -1
        if depth == 0:
            end = brace.end()
            line = source.count("\n", 0, start) + 1

            def column(pos):
                return len(source[source.rfind("\n", 0, pos) + 1:pos].encode()) + 1

            contents = masked[start + 1:end - 1].split("\n")
            return ((line, column(start), line + len(contents) - 1, column(end)),
                    {i for i, text in enumerate(contents, line) if text.strip()})
    return None


def _swift_tests(path: str, source: str, roots: tuple[Path, ...]) -> dict[str, dict]:
    """Suggest repro names, not target membership or test protection. Execution confirms the match."""
    found = {}
    scopes: list[tuple[str, bool] | None] = []
    test_line, objc = None, None
    original = source
    source = _SWIFT_REPRO_TRIVIA.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), source)
    pos = line_offset = 0
    line = 1
    while token := _SWIFT_REPRO_TOKEN.search(source, pos):
        pos = token.end()
        if attribute := token["attribute"]:
            if source.startswith("(", pos):
                end = _swift_args_end(source, pos)
                if end is None:
                    break
                pos = end
            if attribute in {"Test", "Testing.Test"} and test_line is None:
                line += source.count("\n", line_offset, token.start())
                line_offset = token.start()
                test_line = line
            if attribute == "objc":
                selector = re.fullmatch(r"\(\s*(test\w*)\s*\)", source[token.end():pos])
                objc = selector[1] if selector else None
            continue
        if kind := token["type"]:
            scope = ".".join(part.strip().strip("`") for part in token["scope"].split("."))
            xctest = kind == "extension" or (kind == "class" and ":" in token["header"])
            scopes.append((scope, xctest))
        elif token["open"]:
            scopes.append(None)
        elif token["close"] and scopes:
            scopes.pop()
        elif (raw_name := token["name"]) and all(scope is not None for scope in scopes):
            name = raw_name.strip("`")
            parent = ".".join(scope[0] for scope in scopes)
            xctest = (scopes and scopes[-1][1] and not token["method"] and token["empty"]
                      and (name.startswith("test") or objc)
                      and (token["return"] in {None, "Void", "Swift.Void"} or re.fullmatch(r"\(\s*\)", token["return"])))
            testing = test_line is not None
            if testing or xctest:
                qualified = f"{parent}.{name}" if parent else name
                names = {qualified}
                if not testing and objc:
                    names.add(f"{parent}.{objc}")
                key = f"swift:{path}:{qualified}:{testing}"
                record = found.setdefault(key, {
                    "aliases": set(), "language": "swift", "path": path, "package": str(roots[0]),
                    "package_roots": roots, "qualified": qualified, "xctest": not testing,
                    "lines": set(),
                })
                if testing:
                    record["lines"].add(test_line)
                else:
                    record.setdefault("body_offsets", []).append(token.end())
                    record["source"] = original
                    record["objc_alias"] = record.get("objc_alias", False) or bool(objc and objc != name)
                record["aliases"].update(names, (f"{root}::{name}" for root in roots for name in names))
        test_line, objc = None, None
    return found


def _git_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _git_read_error(result: subprocess.CompletedProcess) -> str:
    detail = "".join(_git_text(stream) if isinstance(stream, bytes) else stream
                     for stream in (result.stdout, result.stderr))
    return detail or f"git {' '.join(result.args[1:])} exited {result.returncode}"


def _git_tree(ref: str, directory: str | None = None) -> tuple[dict[str, tuple[bytes, bytes]], str]:
    match directory:
        case None:
            cmd = ["git", "ls-tree", "-r", "-z", ref]
        case ".":
            cmd = ["git", "--literal-pathspecs", "ls-tree", "-z", ref, "--"]
        case _:
            cmd = ["git", "--literal-pathspecs", "ls-tree", "-z", ref, "--", f"{directory}/"]
    result = timed(cmd, binary=True)
    if result.returncode:
        return {}, _git_read_error(result)
    entries = result.stdout.split(b"\0")
    paths = {}
    error = f"git ls-tree {ref}: malformed tree listing"
    if entries.pop():
        return {}, error
    for entry in entries:
        header, _, raw_path = entry.partition(b"\t")
        match = re.fullmatch(rb"[0-7]{6} (blob|commit|tree) ([0-9a-f]{40}|[0-9a-f]{64})", header)
        path = os.fsdecode(raw_path)
        if not match or not path or path in paths:
            return {}, error
        paths[path] = match[2], match[1]
    return paths, ""


def _git_sources(entries: dict[str, tuple[bytes, bytes]]) -> tuple[dict[bytes, str], str]:
    if not entries:
        return {}, ""
    objects = {oid: (kind, path) for path, (oid, kind) in entries.items()}
    result = timed(["git", "cat-file", "--batch"], binary=True,
                   input_data=b"\n".join(objects) + b"\n")
    if result.returncode:
        return {}, _git_read_error(result)
    data = result.stdout
    sources = {}
    commits = []
    start = 0
    for oid, (kind, path) in objects.items():
        newline = data.find(b"\n", start)
        if newline < 0:
            return {}, f"{path}: git cat-file returned a truncated batch header"
        header = data[start:newline]
        if header == oid + b" missing":
            return {}, f"{path}: git cat-file object {oid.decode()} is missing"
        match = re.fullmatch(rb"([0-9a-f]+) (blob|commit) (0|[1-9][0-9]{0,19})", header)
        if not match or match[1] != oid or match[2] != kind:
            return {}, f"{path}: git cat-file returned an unexpected batch header"
        end = newline + 1 + int(match[3])
        if data[end:end + 1] != b"\n":
            return {}, f"{path}: git cat-file returned a truncated or malformed batch object"
        match kind:
            case b"commit":
                commits.append(oid)
            case _:
                sources[oid] = _git_text(data[newline + 1:end])
        start = end + 1
    if data[start:]:
        return {}, "git cat-file returned trailing batch data"
    if commits:
        # A gitlink with a locally available commit was rendered by git show, not read as a blob.
        result = timed(["git", "show", "--stdin", "--no-walk=unsorted", "--no-abbrev-commit",
                        "--format=medium"], binary=True, input_data=b"\n".join(commits) + b"\n")
        if result.returncode:
            return {}, _git_read_error(result)
        headers = list(re.finditer(rb"^commit ([0-9a-f]+)(?=[ \n])", result.stdout, re.MULTILINE))
        if [header[1] for header in headers] != commits or headers[0].start():
            return {}, "git show returned malformed gitlink output"
        boundaries = chain(map(re.Match.start, headers), (len(result.stdout),))
        for header, (start, end) in zip(headers, pairwise(boundaries)):
            sources[header[1]] = _git_text(result.stdout[start:end])
    return sources, ""


def _tests_at(ref: str, include_swift: bool = True) -> tuple[dict[str, dict], str]:
    paths, error = _git_tree(ref)
    if error:
        return {}, error
    packages = _swift_packages(paths) if include_swift else set()
    selected = {}
    for path in paths:
        roots = _swift_roots(Path(path), packages) if packages and path.endswith(".swift") else ()
        if roots or path.endswith((".py", ".rs")):
            selected[path] = roots
    sources, error = _git_sources({path: paths[path] for path in selected})
    if error:
        return {}, error
    found = {}
    for path, roots in selected.items():
        source = sources[paths[path][0]]
        try:
            if path.endswith(".py"):
                tests = _python_tests(path, source)
            elif roots:
                tests = _swift_tests(path, source, roots)
            else:
                tests = _rust_tests(path, source)
        except SyntaxError:
            continue
        found.update(tests)
    return found, ""


def _same_test(before: dict, after: dict) -> bool:
    return before["source"] == after["source"]


# Swift allows whitespace, comments and backticks here. From a comment on, accept any text up to
# a line or comment end, so nested comments cannot hide a test.
_SWIFT_GAP = r"[\s`]*(?:/[/*].*?(?:\*/|\n)[\s`]*)?"
_SWIFT_TEST_MARKER = re.compile(
    rf"\bimport\b{_SWIFT_GAP}(?:(?:typealias|struct|class|enum|protocol|let|var|func)\b{_SWIFT_GAP})?"
    r"(?:XCTest|Testing)\b"
    rf"|\bXCTestCase\b|@{_SWIFT_GAP}(?:Testing\b{_SWIFT_GAP}\.{_SWIFT_GAP})?(?:Test|Suite)\b",
    re.DOTALL,
)
_SWIFT_TEST_METHOD = re.compile(rf"\bfunc\b{_SWIFT_GAP}test", re.DOTALL)


def _check_swift_existing_tests(base: str, exempt: frozenset[str]) -> tuple[bool, str]:
    paths, error = _git_tree(base)
    if error:
        return False, error
    diff = timed(["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"], binary=True)
    if diff.returncode:
        return False, _git_read_error(diff)
    if diff.stdout and not diff.stdout.endswith(b"\0"):
        return False, "git diff returned a truncated path listing"
    swift_paths = [path for path in paths if path.endswith(".swift")]
    if not swift_paths:
        return True, ""
    packages = {_swift_fold(str(root)) for root in _swift_packages(paths)}
    changes = set(os.fsdecode(diff.stdout).split("\0")) - exempt
    manifests: dict[Path, list[str]] = defaultdict(list)
    for path in changes:
        if _swift_manifest(Path(path)):
            manifests[_swift_fold(path).parent].append(path)
    protected_manifests = set()
    errors = []
    candidates = []
    for path in swift_paths:
        changed = path in changes
        if not changed and not manifests:
            continue
        folded_path = _swift_fold(path)
        affected = manifests.keys() & folded_path.parents
        if not changed and not affected:
            continue
        swift = Path(path)
        if _swift_manifest(swift):
            continue
        candidates.append((path, changed, folded_path, affected))
    sources, error = _git_sources({path: paths[path] for path, _, folded, _ in candidates
                                  if "tests" not in folded.parts})
    if error:
        return False, error
    for path, changed, folded_path, affected in candidates:
        if "tests" not in folded_path.parts:
            source = sources[paths[path][0]]
            swift = Path(path)
            nearest = next((parent for parent, folded in zip(swift.parents, folded_path.parents)
                            if folded in packages), None)
            relative = swift.relative_to(nearest) if nearest is not None else swift
            outside_sources = "Sources" not in relative.parts
            if not (_SWIFT_TEST_MARKER.search(source)
                    or (outside_sources and _SWIFT_TEST_METHOD.search(source))):
                continue
        protected_manifests.update(affected)
        if changed:
            errors.append(f"{path}: existing Swift test files are immutable on bug tickets; add new tests in a new file")
    errors.extend(f"{path}: SwiftPM manifests at or above existing Swift tests are immutable on bug tickets"
                  for parent in sorted(protected_manifests) for path in manifests[parent])
    return not errors, "\n".join(errors)


def check_existing_tests(base: str, exempt: frozenset[str] = frozenset()) -> tuple[bool, str]:
    """Protect existing tests except in paths explicitly approved by `--add-only-allow`."""
    common = timed(["git", "merge-base", base, "HEAD"])
    if common.returncode:
        return False, common.stdout + common.stderr
    base = common.stdout.strip()
    (before, before_error), (after, after_error) = (
        _tests_at(ref, include_swift=False) for ref in (base, "HEAD"))
    if error := before_error or after_error:
        return False, error
    changed = []
    for key, record in before.items():
        if record.get("path") not in exempt and (key not in after or not _same_test(record, after[key])):
            changed.append(f"{record['display']}: {'deleted' if key not in after else 'modified'}")
    passed, detail = _check_swift_existing_tests(base, exempt)
    if not passed:
        changed.append(detail)
    return passed and not changed, "\n".join(changed)


def _matches_test_id(test_id: str, record: dict) -> bool:
    return test_id in record["aliases"] or (
        record["language"] == "rust" and test_id.rsplit("::", 1)[-1] in record["aliases"]
    )


def _names_swift_package(test_id: str, base: str) -> tuple[bool, str]:
    """Whether the ID starts with a SwiftPM package that exists at `base` or HEAD."""
    package, _, _ = test_id.rpartition("::")
    if "\0" in package:
        return False, ""
    root = Path(package)
    if root.is_absolute() or ".." in root.parts or package != str(root):
        return False, ""
    named = False
    for ref in (base, "HEAD"):
        paths, error = _git_tree(ref, directory=package)
        if error:
            return False, f"cannot list {ref}: {error}"
        named |= root in _swift_packages(
            path for path, (_, kind) in paths.items() if kind in (b"blob", b"commit"))
    return named, ""


def _added_tests(
    test_id: str, records: dict[str, dict], before: dict[str, dict], swift_only: bool,
) -> dict[str, dict]:
    """The tests an ID names that `before` lacks."""
    # `Package::test` is an exact Swift ID, but its last part can also match a Rust test.
    added = {key: record for key, record in records.items()
             if _matches_test_id(test_id, record) and key not in before
             and (key.startswith("swift:") or not swift_only)}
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


def _swift_selector(record: dict) -> str:
    if record.get("xctest"):
        suite, method = map(re.escape, record["qualified"].rsplit(".", 1))
        return rf"^(?:[^./]+\.)?{suite}[./]{method}$"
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


def _swift_testing_outcome(
    events: Path, record: dict, checkout: Path, exit_code: int,
) -> tuple[str | None, tuple[int, int] | None]:
    """The selected test's result, and the line and column of the declaration that ran."""
    selector = re.compile(_swift_selector(record))
    source_path = checkout.resolve() / record["path"]
    tests, ran, failed, ended, failures = {}, set(), set(), set(), set()
    functions, started, stopped, entered = set(), set(), set(), set()
    declaration = None
    try:
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                match row["kind"], row["payload"]:
                    case "test", {"kind": "function", "id": test, "sourceLocation": location} as function:
                        path = Path(location.get("_filePath", location.get("filePath", "")))
                        functions.add(test)
                        if path == source_path and selector.search(test) and location["line"] in record["lines"]:
                            tests[test] = function["isParameterized"]
                            declaration = location["line"], location["column"]
                    case "event", {"kind": kind, "testID": test} as event if test in functions:
                        if kind == "testStarted":
                            started.add(test)
                        elif kind in {"testEnded", "testSkipped", "testCancelled"}:
                            stopped.add(test)
                        if test not in tests:
                            continue
                        if kind == ("testCaseStarted" if tests[test] else "testStarted"):
                            entered.add(test)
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
                                ended.add(test)
                        if test in failed and test in ran:
                            failures.add(test)
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    if len(tests) > 1:
        return "ambiguous", None
    if failures:
        return "failed", declaration
    if exit_code not in (0, 124) and entered and started - stopped == entered:
        return "crashed", declaration
    return "passed" if ended else None, declaration


_XCTEST_CASE = re.compile(
    r"^Test Case '([^'\n]+)' (started|passed|failed|skipped)(?:[ .][^\n]*)?$", re.MULTILINE)
_XCTEST_HOOK = re.compile(
    r"(?:\.|\s)(?:setUp(?:WithError)?|tearDown(?:WithError)?|invokeTest|"
    r"testInvocations|defaultTestSuite|testCaseWillStart|testSuiteWillStart|testBundleWillStart)"
    r"(?=[(.:\]\s])|\.perform\([^\n)]*\bXCTestRun\b| performTest:")
_XCTEST_PROOF = "XCTest runtime evidence: "


def _xctest_fresh_file(
    path: Path, scratch: Path, since: int, artifact: str = "coverage artifacts",
) -> Path:
    if (not path.is_relative_to(scratch) or path.resolve() != path
            or not path.is_file() or path.stat().st_mtime_ns < since):
        raise ValueError(f"missing, stale or relocated SwiftPM {artifact}")
    return path


def _xctest_product(
    scratch: Path, package: Path, source: Path, since: int,
) -> tuple[Path, str, bool]:
    """Bind the test image and its module to this invocation's package and source."""
    def load(path):
        return json.loads(_xctest_fresh_file(path, scratch, since).read_text(encoding="utf-8"))

    descriptions = list(scratch.glob("*/*/description.json"))
    pif = scratch / "manifest.pif"
    custom_entry = False
    if len(descriptions) == 1 and not pif.exists():
        plan = load(descriptions[0])
        product, = plan["builtTestProducts"]
        if Path(product["packagePath"]) != package:
            raise ValueError("the wrapper tested a different SwiftPM package")
        commands = [cmd for cmd in plan["swiftCommands"].values() if str(source) in cmd["sources"]]
        modules = {cmd["moduleName"] for cmd in commands}
        if len(modules) != 1:
            raise ValueError("the declared XCTest file has no unique compiled module")
        module, = modules
        custom_entry = sys.platform == "linux" and not plan["testEntryPointCommands"]
        binary = Path(product["binaryPath"])
    elif pif.is_file() and not descriptions:
        plan = load(pif)
        workspace, = (row["contents"] for row in plan if row["type"] == "workspace")
        if Path(workspace["path"]) != package:
            raise ValueError("the wrapper tested a different SwiftPM package")
        bundles = list(scratch.glob("*/Products/*/*.xctest"))
        if len(bundles) != 1:
            raise ValueError("expected exactly one Swift Build XCTest bundle")
        bundle, = bundles
        targets = {signature for row in plan if row["type"] == "project"
                   and Path(row["contents"]["projectDirectory"]) == package
                   for signature in row["contents"]["targets"]}
        products = []
        for row in plan:
            if row["type"] != "target" or row["signature"] not in targets:
                continue
            product = row["contents"]
            if product.get("productTypeIdentifier") != "com.apple.product-type.bundle.unit-test":
                continue
            reference = product["productReference"]["name"]
            settings = [item["buildSettings"] for item in product["buildConfigurations"]]
            # SwiftPM 6.3 emits this exact macro chain for test product names.
            if reference in {bundle.name, bundle.stem} or (
                reference == "$(EXECUTABLE_NAME)" and settings and all(
                    item.get("PRODUCT_NAME") == "$(TARGET_NAME)" and item.get("TARGET_NAME") == bundle.stem
                    for item in settings
                )
            ):
                products.append(settings)
        if len(products) != 1:
            raise ValueError("the Swift Build XCTest bundle has no unique test target in the build plan")
        settings, = products
        module, = {item["PRODUCT_MODULE_NAME"] for item in settings}
        binary = bundle / "Contents" / "MacOS" / bundle.stem
    else:
        raise ValueError("missing or ambiguous SwiftPM coverage build layout")
    if not isinstance(module, str) or not re.fullmatch(r"\w+", module):
        raise ValueError("missing or ambiguous XCTest module")
    return _xctest_fresh_file(binary, scratch, since), module, custom_entry


def _xctest_line_counts(segments: list, start: int, end: int) -> dict[int, int]:
    """LLVM's LineCoverageStats: use the wrapped count and non-gap region entries."""
    entries = defaultdict(list)
    previous = (0, 0)
    for line, column, count, mapped, entry, gap in segments:
        if (type(line) is not int or type(column) is not int or line < 1 or column < 1
                or (line, column) <= previous or type(count) is not int or count < 0
                or not all(type(flag) is bool for flag in (mapped, entry, gap))):
            raise ValueError("malformed LLVM coverage segments")
        previous = line, column
        entries[line].append((count, mapped, entry, gap))
    counts = {}
    wrapped = (0, False, False, False)
    for line in range(min(entries, default=start), min(end, max(entries, default=0)) + 1):
        rows = entries.get(line, ())
        region_counts = [count for count, mapped, entry, gap in rows if mapped and entry and not gap]
        if (line >= start and (wrapped[1] or region_counts)
                and not (rows and not rows[0][1] and rows[0][2])):
            counts[line] = max(wrapped[0], *region_counts) if region_counts else wrapped[0]
        if rows:
            wrapped = rows[-1]
    return counts


def _xctest_coverage(
    report: bytes, record: dict, checkout: Path, scratch: Path, identity: str, run,
) -> str:
    export = json.loads(report)
    version = export["version"]
    # LLVM 3.0.1 changed branch/MC/DC data, not the segments and function regions we read.
    if export["type"] != "llvm.coverage.json.export" or (
        version != "3.0.1" and not re.fullmatch(r"2\.\d+\.\d+", version)
    ):
        raise ValueError("unsupported LLVM coverage export format")
    data, = export["data"]
    source = checkout / record["path"]
    files = [file for file in data["files"] if Path(file["filename"]) == source]
    if len(files) != 1:
        raise ValueError("the declared XCTest source has no unique LLVM coverage mapping")
    file = files[0]
    span, body_lines = record["body"]
    start, _, end, _ = span
    counts = _xctest_line_counts(file["segments"], start, end)
    covered_lines = len(body_lines.intersection(counts))
    if not covered_lines or any(count == 0 for count in counts.values()):
        raise ValueError("the declared XCTest body has zero or no countable lines")

    functions = []
    for function in data["functions"]:
        name, count, files = (function[key] for key in ("name", "count", "filenames"))
        if not isinstance(name, str) or not name or "\n" in name or type(count) is not int or count < 0:
            raise ValueError("malformed LLVM function coverage")
        if not count and str(source) not in files:
            continue
        first = function["regions"][0]
        begin_line, begin_column, end_line, end_column, entry_count, index, _, kind = first
        if (not all(type(value) is int and value >= 0 for value in first)
                or not 0 <= index < len(files)):
            raise ValueError("malformed LLVM function coverage region")
        path = Path(files[index])
        if str(source) in files and (len(files) != 1 or path != source):
            raise ValueError("ambiguous LLVM function mapping for the declared XCTest file")
        region = (begin_line, begin_column, end_line, end_column)
        functions.append((name, count, path, region, kind, entry_count))
    symbols = run(["swift", "demangle", "--compact"],
                  input_data="\n".join(name for name, *_ in functions).encode() + b"\n").decode().splitlines()
    module, qualified = identity.split(".", 1)
    signature = re.compile(rf"(\w+)\.{re.escape(qualified)}\(\)(?: async)?(?: throws(?:\([^)]*\))?)? -> \(\)")
    overlaps = []
    methods = []
    covered_sources = set()
    for name, (_, count, path, region, kind, entry_count) in zip(symbols, functions, strict=True):
        method_module = signature.fullmatch(name)
        if count:
            observer = path.is_relative_to(scratch) and ".SwiftPMXCTestObserver." in name
            if not observer and _XCTEST_HOOK.search(name):
                raise ValueError("XCTest lifecycle code could account for coverage")
            covered_sources.add(path)
        intersects = path == source and region[0] <= end and region[2] >= start
        # SwiftPM can report one testcase for sync and async overloads in the same module.
        if method_module and method_module[1] == module and (intersects or count):
            methods.append((name, count, path, region, kind, entry_count))
        elif intersects:
            overlaps.append((name, region))
    if len(methods) != 1:
        raise ValueError("LLVM coverage does not identify a unique declared XCTest method")
    (name, count, path, region, kind, entry_count), = methods
    if count != 1 or entry_count != 1 or kind != 0 or path != source or region != span:
        raise ValueError("LLVM coverage does not identify one execution of the declared XCTest body")
    for other, region in overlaps:
        if not (other.endswith(f" in {name}") and span[:2] <= region[:2] and region[2:] <= span[2:]):
            raise ValueError("another function shares the counted XCTest body lines")

    selector = re.escape(identity.rsplit(".", 1)[1])
    alias = re.compile(rf"@objc\s*\(\s*{selector}\s*\)")
    for path in covered_sources:
        if ((path.is_relative_to(checkout) or path.is_relative_to(scratch))
                and path.resolve() == path and path.suffix == ".swift"
                and alias.search(path.read_text(encoding="utf-8"))):
            raise ValueError("an Objective-C selector alias could account for the XCTest completion")
    return f"{_XCTEST_PROOF}{identity}, {covered_lines} covered body lines in {record['path']}"


def _run_xctest_repro(
    command: list[str], check: config.Check, record: dict, checkout: Path, directory: Path,
) -> tuple[subprocess.CompletedProcess, str | None, str | None]:
    scratch = directory / "build"
    clock = directory / "start"
    clock.touch()
    since = clock.stat().st_mtime_ns
    deadline = time.monotonic() + CHECK_TIMEOUT
    xunit = directory / "xunit.xml"
    command.extend(["--enable-code-coverage", "--scratch-path", str(scratch),
                    "--disable-swift-testing", "--parallel", "--verbose", "--xunit-output", str(xunit)])
    checkout = checkout.resolve()
    process = timed(command, cwd=checkout, pythonpath=checkout, timeout=deadline - time.monotonic())
    output = _TERMINAL_STYLE.sub("", process.stdout + process.stderr)
    cases = _XCTEST_CASE.findall(output)
    try:
        if _SWIFT_BUILD_ERROR.search(output):
            raise ValueError("Swift compilation failed; no test body executed")
        source = checkout / record["path"]
        package = checkout / check.swift_package
        if source.resolve() != source or source.read_text(encoding="utf-8") != record["source"]:
            raise ValueError("the wrapper changed the declared XCTest source")
        binary, module, custom_entry = _xctest_product(scratch, package, source, since)
        suite, method = record["qualified"].rsplit(".", 1)
        classname = f"{module}.{suite}"
        identity = f"{classname}.{method}"
        try:
            root = ElementTree.parse(_xctest_fresh_file(xunit, directory, since, "xUnit report")).getroot()
        except (ElementTree.ParseError, LookupError) as exc:
            raise ValueError(f"malformed SwiftPM xUnit report: {exc}") from exc
        testcases = list(root.iter("testcase"))
        if (root.tag != "testsuites" or len(testcases) != 1
                or root.find("./testsuite/testcase") is not testcases[0]):
            raise ValueError("expected exactly one testcase in the SwiftPM xUnit report")
        testcase, = testcases
        if (testcase.get("classname"), testcase.get("name")) != (classname, method):
            raise ValueError(f"the SwiftPM xUnit testcase does not identify {classname}/{method}")

        # xUnit treats a skipped XCTest as successful; stdout must still prove completion.
        if (process.returncode not in (0, 1) or len(cases) != 2
                or cases[0] != (cases[1][0], "started") or cases[1][1] not in {"passed", "failed"}
                or output.count("Test Case '") != 2 or "Test run started." in output
                or (process.returncode == 0) != (cases[1][1] == "passed")):
            raise ValueError("expected exactly one matching XCTest start and completion")
        if (testcase.find("failure") is not None) != (process.returncode == 1):
            raise ValueError("the SwiftPM xUnit result disagrees with the XCTest completion")
        runtime_names = {identity, f"-[{classname} {method}]"}
        if sys.platform == "linux":
            runtime_names.add(f"{suite}.{method}")
        if cases[1][0] not in runtime_names:
            raise ValueError(f"the XCTest completion does not identify {identity}")
        profiles = sorted(scratch.glob("**/codecov/*.profraw"))
        if not profiles or len({path.parent for path in profiles}) != 1:
            raise ValueError("missing or ambiguous fresh SwiftPM coverage profiles")
        for path in profiles:
            _xctest_fresh_file(path, scratch, since)

        def run(argv, *, input_data=None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("XCTest coverage exceeded the check timeout")
            result = timed(argv, cwd=checkout, timeout=remaining, binary=True, input_data=input_data)
            if result.returncode or result.stderr:
                detail = _git_text(result.stderr).strip()
                raise ValueError(f"{' '.join(argv[:2])} could not read XCTest coverage (exit {result.returncode}): {detail}")
            return result.stdout

        prefix = ["xcrun"] if sys.platform == "darwin" else []
        profile = directory / "repro.profdata"
        # SwiftPM writes raw profiles on failure, but only merges/exports them on success.
        run([*prefix, "llvm-profdata", "merge", "-sparse", *map(str, profiles), "-o", str(profile)])
        report = run([*prefix, "llvm-cov", "export", str(binary), f"-instr-profile={profile}"])
        proof = _xctest_coverage(report, record, checkout, scratch, identity, run)
        if custom_entry:
            raise ValueError("a custom XCTest entry point cannot prove test identity")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        process.stderr = (process.stderr or "") + f"\nXCTest repro evidence rejected: {exc}\n"
        return process, None, None
    process.stdout += f"\n{proof}\n"
    return process, cases[1][1], identity


def _run_swift_repro(
    check: config.Check, record: dict, execution, ref: str | None = None,
) -> tuple[subprocess.CompletedProcess, str | None, tuple[int, int] | str | None]:
    command = [*check.run, "--filter", _swift_selector(record)]
    lock = _acquire_exclusive(execution) if check.name in GPU_CHECKS else None
    try:
        xctest = record.get("xctest")
        worktree = (nullcontext((Path.cwd(), None)) if ref is None and not xctest
                    else _repro_checkout(ref or "HEAD"))
        with worktree as (checkout, error):
            if error is not None:
                return error, None, None
            with tempfile.TemporaryDirectory(prefix="factory-swift-repro-") as directory:
                scratch = Path(directory).resolve()
                if xctest:
                    return _run_xctest_repro(command, check, record, checkout, scratch)
                events = scratch / "events.jsonl"
                command.extend(["--event-stream-output-path", str(events), "--event-stream-version", "0"])
                process = timed(command, cwd=checkout, pythonpath=checkout)
                return process, *_swift_testing_outcome(events, record, checkout, process.returncode)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc)), None, None
    finally:
        if lock is not None:
            _release_exclusive(execution, lock)


def _repro_head_record(
    test_id: str, test_key: str, test_record: dict, head: dict[str, dict],
) -> tuple[dict | None, str]:
    record = head.get(test_key)
    if record is None or not _matches_test_id(test_id, record):
        return None, f"declared reproduction test `{test_id}` is missing at HEAD"
    if not _same_test(test_record, record):
        return None, f"declared reproduction test changed at HEAD: `{test_id}`"
    return record, ""


def _swift_head_failure(
    test_id: str, check: config.Check, process: subprocess.CompletedProcess, outcome: str | None,
) -> str:
    match outcome:
        case "failed" | "crashed":
            reason = "reproduction test still fails at HEAD"
        case "ambiguous":
            reason = f"multiple Swift test functions match `{test_id}` at HEAD"
        case _:
            reason = f"selected Swift test `{test_id}` did not pass in execution"
    return f"{reason} ({check.name}, exit {process.returncode})\n{process.stdout}{process.stderr}"


def _select_swift_repro(
    test_id: str, head_record: dict, execution,
) -> tuple[config.Check | None, tuple[int, int] | str | None, str]:
    """Choose by execution at HEAD; a Swift Testing red revision may not compile."""
    checks = _swift_repro_checks(test_id, head_record)
    if not checks:
        settings = " or ".join(f"`swift_package = {json.dumps(str(package), ensure_ascii=False)}`"
                               for package in _swift_repro_packages(test_id, head_record))
        return None, None, (f"no Swift repro check declared for `{test_id}`: add "
                            f"{settings} to its attempt-tier `[[gate.check]]` in {CONFIG_NAME}")
    failures = []
    for check in checks:
        process, outcome, declaration = _run_swift_repro(check, head_record, execution)
        match process.returncode, outcome:
            case 0, "passed":
                proof = process.stdout.rstrip().rsplit("\n", 1)[-1] if head_record.get("xctest") else ""
                return check, declaration, proof
        failures.append(_swift_head_failure(test_id, check, process, outcome))
        if outcome is not None:
            break
    return None, None, "\n".join(failures)


def _check_swift_reproduction(
    base: str, test_id: str, test_record: dict, test_commit: str, head_record: dict | None, execution,
) -> list[tuple[str, str, str]]:
    path = test_record["path"]
    common = timed(["git", "merge-base", base, "HEAD"])
    if common.returncode:
        return [("bug-repro-head", "FAIL", common.stdout + common.stderr)]
    existing = timed(["git", "--literal-pathspecs", "ls-tree", "--full-tree", "-z", common.stdout.strip(), "--", path])
    if existing.returncode:
        return [("bug-repro-head", "FAIL", existing.stdout + existing.stderr)]
    if existing.stdout:
        return [("bug-repro-head", "FAIL", f"put the reproduction test in a new Swift file: {path} already exists at the merge-base")]
    if head_record is None or not _matches_test_id(test_id, head_record):
        return [("bug-repro-head", "FAIL", f"declared reproduction test `{test_id}` is missing at HEAD")]
    blobs = timed(["git", "rev-parse", f"{test_commit}:{path}", f"HEAD:{path}"])
    if blobs.returncode:
        return [("bug-repro-head", "FAIL", blobs.stdout + blobs.stderr)]
    before_blob, head_blob = blobs.stdout.splitlines()
    if before_blob != head_blob:
        return [("bug-repro-head", "FAIL", f"reproduction test changed at HEAD: {path}; put later tests in a separate file")]
    if test_record.get("xctest"):
        offsets = test_record["body_offsets"]
        if test_record["objc_alias"] or not test_record["qualified"].rsplit(".", 1)[1].startswith("test"):
            return [("bug-repro-head", "FAIL", "XCTest repros must use a test method without a selector alias")]
        body = _swift_body(test_record["source"], offsets[0]) if len(offsets) == 1 else None
        if body is None or not body[1]:
            return [("bug-repro-head", "FAIL", "XCTest repro needs one unambiguous, nonempty method body")]
        test_record["body"] = head_record["body"] = body

    check, head_declaration, detail = _select_swift_repro(test_id, head_record, execution)
    if check is None:
        return [("bug-repro-head", "FAIL", detail)]

    process, outcome, declaration = _run_swift_repro(check, test_record, execution, test_commit)
    # Xcode's build system colors diagnostics even when they are captured.
    output = _TERMINAL_STYLE.sub("", process.stdout + process.stderr)
    match process.returncode, outcome:
        case 124, _:
            return [("bug-repro-before", "FAIL", output)]
        case _, "ambiguous":
            return [("bug-repro-before", "FAIL", f"multiple Swift test functions match `{test_id}` at the test commit\n{output}")]
        case _, None if test_record.get("xctest") or not _SWIFT_BUILD_ERROR.search(output):
            return [("bug-repro-before", "FAIL", f"selected Swift test `{test_id}` did not run\n{output}")]
        case (0, _) | (_, "passed"):
            return [("bug-repro-before", "FAIL", "test does not reproduce the bug: it passes at the test commit")]
        case _, "failed" | "crashed" if declaration != head_declaration:
            return [("bug-repro-before", "FAIL",
                     f"a different declaration of `{test_id}` ran at the test commit than at HEAD\n{output}")]
    return [("bug-repro-before", "EXPECTED FAIL", output), ("bug-repro-head", "PASS", detail)]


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
    swift_only, error = _names_swift_package(test_id, base)
    if error:
        return [("bug-repro", "FAIL", error)]
    for test_commit in revisions:
        with_test, error = _tests_at(test_commit)
        if error:
            return [("bug-repro", "FAIL", error)]
        # HEAD also decides what the ID names, so an earlier commit's Rust test can't claim a Swift ID.
        named = _added_tests(test_id, {**with_test, **head}, before, swift_only)
        added = [(key, record) for key, record in with_test.items() if key in named]
        if added:
            break
    else:
        return [(
            "bug-repro",
            "FAIL",
            f"no bug-ticket commit adds declared reproduction test `{test_id}`",
        )]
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
            if added[1:]:
                return [("bug-repro", "FAIL", f"multiple Swift reproduction candidates match `{test_id}`; use a unique test ID")]
            return _check_swift_reproduction(
                base, test_id, test_record, test_commit, head.get(test_key), execution)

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
                    "## protected-tests failure\n\n```\n" + detail + "\n```\n",
                    encoding="utf-8", errors="backslashreplace",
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
    if results and results[-1][1] == "PASS" and results[-1][2].startswith(_XCTEST_PROOF):
        for name, _, output in results:
            proof_details[name] = output.rstrip().rsplit("\n", 1)[-1]
    outcome, reason = (
        ("product_feedback", "bug_reproduction_failed")
        if any(status == "FAIL" for _, status, _ in results)
        else ("completed", None)
    )
    test_failures: dict[str, list[str]] = {}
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
                fields = {}
                if not passed:
                    failed_tests = failed_test_ids(output)
                    fields["failed_tests"] = failed_tests
                    if _is_test_check(name):
                        summary = first_failure_summary(
                            output, failed_tests[0]
                        ) if failed_tests else None
                        test_failures[name] = failure_summary_lines(failed_tests, summary)
                        if summary is not None:
                            fields["failure_summary"] = summary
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
            failures = test_failures.get(name) or [
                f"- `{test_id}`" for test_id in failed_test_ids(output)
            ]
            if failures:
                lines += ["", f"## {name} failing tests", *failures]
            tail = "\n".join(output.splitlines()[-TAIL_LINES:])
            lines += ["", f"## {name} {'failure' if status == 'FAIL' else 'output'}", "```", tail, "```"]
    report = Path(args.report)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines) + "\n", encoding="utf-8", errors="backslashreplace")

    failed = [name for name, status, _ in results if status == "FAIL"]
    summary = "gate FAIL: " + ", ".join(failed) if failed else "gate PASS"
    print(f"report: {report}")
    print(summary)
    execution.outcome, execution.reason = outcome, reason
    return 1 if failed else 0
