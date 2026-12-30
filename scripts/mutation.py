"""Mutation testing of changed `factory/` files for the pr-tier gate.

Mutates Python files under `factory/` changed in `origin/main...HEAD` and runs the
discovered unittest suite in balanced parallel module shards (risk and related modules
first). A definitive mutant failure stops the remaining shards; baseline and surviving
mutants require all shards. The runner prints each survivor as `path:line: <mutation>`.
The default report-only mode exits zero after a complete trial even when mutants survive.
``--blocking`` exits nonzero for completed survivors on changed lines, except exact
reviewed ``--equivalents`` matches.
Invalid or stale equivalent entries, tool and baseline failures always exit nonzero.
Insufficient budget for a baseline-sized pending mutant also exits nonzero, even
in report-only mode; it is incomplete proof, never a passing run.
Mutants are sampled deterministically (sorted, then shuffled with a fixed
seed): every changed-line mutant, then unchanged-line fill up to CAP total. One
absolute deadline, `[gate].timeout` - 60 (or, with an
explicit ``--duration SECONDS``, exactly SECONDS - 60, unclamped), covers preparation, the baseline and every mutant: each run is bounded by the time
left, and mutants not started or cut short are reported as incomplete.

Each worker runs in its own copy of the tree because cosmic-ray mutates files on disk;
the worktree itself is never touched.

When the gate sets ``FACTORY_MUTATION_PROOF`` (repositories that opted in with
``proof = "mutation-v1"``), the runner writes one JSON completion record there (JSON-lines
frames above 64 KiB) just before exiting: mode, status, reason, counts, the exit code it returns and the scope
(resolved base, merge-base, head, fingerprint) of the lines it mutated. The gate also sets
``FACTORY_MUTATION_PROOF_BASE`` to its caller's resolved base commit, which then replaces
``origin/main``. Both variables are removed from this process's environment first, so
test descendants cannot see them. Applicability is factory.mutation_scope, shared with the
gate. A proof run also requires every tracked file to hold the pinned head's bytes: in the
checkout before and after enumeration, in each prepared copy before use, and in the
checkout and every copy again after the baseline and before any mutation (with base, head
and scope re-resolved). Any difference is an error record; nothing is mutated. Each
prepared copy also keeps only the paths the pinned head lists: right after it is copied,
and again (every copy) after the baseline and before any mutation, any other path
(untracked, ignored or staged-new in the checkout, or baseline output) is deleted from the
copy, never from the checkout, and the run continues. Runs
without a record path keep the historical changed_lines() and never import the helper.
"""

from __future__ import annotations

import argparse
import ast
import collections
import errno
import fcntl
import json
import math
import os
import plistlib
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from functools import partial
from pathlib import Path, PurePosixPath

CAP = 200
BASE = "origin/main"  # without a gate-named base (report-only and unopted runs)
SEED = 197
RESERVE = 60  # seconds kept for cleanup after the one deadline
WORKERS = os.cpu_count() or 1
SHARDS_ENV = "FACTORY_MUTATION_TEST_SHARDS"
SHARD_CONTROL_ENV = "_FACTORY_MUTATION_SHARD_CONTROL"
DARWIN_CLEANUP_GRACE = 2.0
SHARD_CLEANUP_GRACE = 5.0
SHARD_RUNNING, SHARD_DONE, SHARD_BROKEN, SHARD_TIMEOUT = b"R", b"D", b"3", b"T"
INCOMPLETE = 3  # Test child: missing, interrupted or invalid shard evidence; never a kill.
# Measured Ultron module seconds; unknown modules use their static test-case count.
MODULE_SECONDS = {
    "test_dispatch_lifecycle": 347,
    "test_factory": 205,
    "test_tempdir_hygiene": 202,
    "test_gate_resources": 190,
}
COPY_IGNORE = shutil.ignore_patterns(".git", ".venv", ".factory", "__pycache__", ".ruff_cache")
PROOF_ENV = "FACTORY_MUTATION_PROOF"
PROOF_BASE_ENV = "FACTORY_MUTATION_PROOF_BASE"  # the gate's resolved caller base commit
PROOF_PROTOCOL = "factory-mutation-proof"
PROOF_VERSION = 1
PROOF_COUNTS = ("planned", "ran", "killed", "survived", "timeouts", "blocking_survivors",
                "not_started", "cut_short", "broken")


def proof_record(*, mode: str, status: str, reason: str, exit_code: int,
                 files: list[str] | tuple[str, ...] = (), scope: dict | None = None,
                 hot: int = 0, timeout_mutants: list[str] | tuple[str, ...] = (),
                 **counts: int) -> dict:
    """The runner's completion record; the gate re-checks every field against its exit
    and `scope` against its own factory.mutation_scope computation."""
    unknown = counts.keys() - set(PROOF_COUNTS)
    if unknown:
        raise TypeError(f"unknown proof counts: {sorted(unknown)}")
    return {
        "protocol": PROOF_PROTOCOL, "version": PROOF_VERSION, "mode": mode, "status": status,
        "reason": reason, "exit": exit_code, "files": sorted(files), "scope": scope,
        "counts": {name: int(counts.get(name, 0)) for name in PROOF_COUNTS},
        "hot": hot, "timeout_mutants": sorted(timeout_mutants),
    }


def write_proof(path: str, record: dict) -> None:
    target = Path(path)
    partial = target.with_name(target.name + ".partial")
    data = json.dumps(record, sort_keys=True).encode()
    with partial.open("wb") as stream:
        if len(data) <= 64 * 1024:
            stream.write(data)
        else:
            stream.write(b"factory-mutation-proof-jsonl-v1\n")
            header = {**record, "timeout_mutants": []}
            stream.write(json.dumps(header, sort_keys=True).encode() + b"\n")
            for identity in record["timeout_mutants"]:
                stream.write(json.dumps(identity).encode() + b"\n")
    os.replace(partial, target)  # never a half-written record at `path`


def changed_lines() -> dict[str, set[int]]:
    """Changed `factory/*.py` files (added or modified) -> line numbers added or modified."""
    out = subprocess.run(
        ["git", "diff", "--unified=0", "--no-renames", "--diff-filter=AM", "origin/main...HEAD", "--", "factory/*.py"],
        capture_output=True, text=True, check=True,
    ).stdout
    lines: dict[str, set[int]] = {}
    for line in out.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
            lines[path] = set()
        elif line.startswith("@@"):
            start, _, count = line.split()[2].lstrip("+").partition(",")
            lines[path].update(range(int(start), int(start) + int(count or 1)))
    return {path: changed for path, changed in lines.items() if changed}


def scope_lines(base: str, computed: list) -> dict[str, set[int]]:
    """Proof runs only: changed_lines' rule as the shared, commit-resolved
    factory.mutation_scope Scope (also the gate's), appended to `computed` so the record
    describes exactly what was mutated. Imported here: unopted runs never need it."""
    from factory import mutation_scope

    scope = mutation_scope.compute(base)
    computed.append(scope)
    return {path: set(lines) for path, _, lines in scope.files}


def pinned_drift(scope, *directories: Path) -> list[str]:
    """Proof runs only: `<directory>: <path>` for each path tracked in the pinned head
    whose bytes under a directory differ from that commit's; [] when all match."""
    from factory import mutation_scope

    return [f"{directory}: {path}" for directory in directories
            for path in mutation_scope.tracked_mismatches(scope.head, directory)]


def exclude_non_head(scope, *copies: Path) -> list[str]:
    """Proof runs only: delete from each disposable prepared copy every path the pinned
    head's tree does not list (the copy's own top-level .git excepted); returns
    `<copy>: <path>` for each removed path. The checkout is never touched.

    Read-only modes inside a copy do not stop it: a removed directory gets owner rwx before
    its entries go; a retained directory gets owner rwx only while its entries go, then its
    own mode back. Symlinks are unlinked, never followed or chmodded. A removal that still
    fails raises (no completion record: the gate fails closed).

    Before anything is deleted or chmodded, every copy must be a real directory (lstat: not
    a symlink) owned by this process's effective uid, and no parent directory of a head
    path inside it may be a symlink (mutation_scope.linked_ancestors: lstat, shallow-first,
    the shallowest link is named and left untouched); otherwise an OSError is raised. Any
    directory the walk cannot list (the copy itself or a retained one) raises that error,
    and so does a walk that does not start at the copy itself. This is a type/owner check
    of the starting path only, not a guarantee against concurrent replacement."""
    from factory import mutation_scope

    def check_copy(copy: Path) -> None:
        info = os.lstat(copy)  # a missing copy raises FileNotFoundError here
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "prepared copy is not a real directory", os.fspath(copy))
        if info.st_uid != os.geteuid():
            raise PermissionError(errno.EPERM, "prepared copy is not owned by this process", os.fspath(copy))

    def unlistable(error: OSError) -> None:
        raise error  # never skip a directory the walk could not list

    def remove(path: str) -> None:
        if not stat.S_ISDIR(os.lstat(path).st_mode):  # a file or a symlink (not followed)
            os.unlink(path)
            return
        os.chmod(path, stat.S_IRWXU)  # removed next: its mode needs no restoring
        with os.scandir(path) as entries:
            children = [entry.path for entry in entries]
        for child in children:
            remove(child)
        os.rmdir(path)

    tracked = mutation_scope.tracked_paths(scope.head)
    keep = tracked | {parent.as_posix() for path in tracked for parent in PurePosixPath(path).parents}
    removed = []
    for copy in copies:
        check_copy(copy)
        linked = mutation_scope.linked_ancestors(tracked, copy)  # lstat only, shallow-first
        if linked:
            raise NotADirectoryError(errno.ENOTDIR, "retained head ancestor directory is a symlink",
                                     os.fspath(Path(copy) / linked[0]))
    for copy in copies:
        top = os.fspath(copy)
        visited = False
        for current, dirs, files in os.walk(copy, onerror=unlistable):
            if not visited:
                if current != top:
                    raise NotADirectoryError(errno.ENOTDIR, "traversal did not start at the prepared copy", top)
                visited = True
            here = Path(current).relative_to(copy)
            mode = None  # `current`'s own mode, set once it is made owner-writable
            try:
                for name in [*dirs, *files]:
                    rel = (here / name).as_posix()
                    if rel in keep or (rel == ".git" and here == Path(".")):
                        continue
                    if mode is None:
                        mode = stat.S_IMODE(os.lstat(current).st_mode)
                        os.chmod(current, mode | stat.S_IRWXU)
                    remove(os.path.join(current, name))
                    removed.append(f"{copy}: {rel}")
            finally:
                if mode is not None:
                    os.chmod(current, mode)  # a retained directory keeps its own mode
            dirs[:] = [d for d in dirs if (here / d).as_posix() in keep]  # never into .git
        if not visited:
            raise NotADirectoryError(errno.ENOTDIR, "traversal never visited the prepared copy", top)
    return removed


def on_changed_line(mutation, lines: dict[str, set[int]]) -> bool:
    return not lines[str(mutation.module_path)].isdisjoint(
        range(mutation.start_pos[0], mutation.end_pos[0] + 1),
    )


def total_duration(value: str) -> float:
    """`--duration SECONDS`: an explicit total, finite and longer than the cleanup RESERVE."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not math.isfinite(seconds) or seconds <= RESERVE:
        raise argparse.ArgumentTypeError(
            f"must be finite and greater than the {RESERVE}s cleanup reserve: {value!r}")
    return seconds


def gate_timeout() -> int:
    try:
        return int(tomllib.loads(Path(".factory.toml").read_text()).get("gate", {}).get("timeout", 1200))
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return 1200


def sample(lines: dict[str, set[int]], scratch: Path) -> tuple[list, int]:
    """Deterministic mutant sample: mutants on changed lines first, then the rest of each
    file; sorted, then shuffled with a fixed seed within each group. Only fill is capped."""
    import cosmic_ray.commands
    from cosmic_ray.work_db import use_db

    with use_db(scratch / "session.sqlite") as db:
        cosmic_ray.commands.init([Path(p) for p in lines], db, {})
        items = list(db.work_items)
    source = {}
    annotations = {}
    for path in lines:
        text = Path(path).read_text()
        source[path] = text.splitlines()
        tree = ast.parse(text)
        if not any(isinstance(node, ast.ImportFrom) and node.module == "__future__"
                   and any(name.name == "annotations" for name in node.names)
                   for node in tree.body):
            continue
        spans = []
        for node in ast.walk(tree):
            annotation = getattr(node, "annotation", None) or getattr(node, "returns", None)
            if annotation is not None:
                spans.append(((annotation.lineno, annotation.col_offset),
                              (annotation.end_lineno, annotation.end_col_offset)))
        annotations[path] = spans

    def key(m):
        return (str(m.module_path), m.start_pos, m.end_pos, m.operator_name, m.occurrence)

    def applicable(m):
        path = str(m.module_path)
        if annotations.get(path):
            # AST columns are UTF-8 byte offsets; cosmic-ray columns count characters.
            start, end = ((row, len(source[path][row - 1][:column].encode()))
                          for row, column in (m.start_pos, m.end_pos))
            if any(left <= start and end <= right for left, right in annotations[path]):
                return False
        # cosmic-ray 8.7.0's ExceptionReplacer crashes on a dotted name (`config.ConfigError`)
        # in an except clause; its span is then not a bare identifier.
        if not m.operator_name.endswith("ExceptionReplacer"):
            return True
        (row, start), (_, end) = m.start_pos, m.end_pos
        return source[str(m.module_path)][row - 1][start:end].isidentifier()

    mutations = sorted((item.mutations[0] for item in items if applicable(item.mutations[0])), key=key)
    rng = random.Random(SEED)
    groups = [
        [m for m in mutations if on_changed_line(m, lines)],
        [m for m in mutations if not on_changed_line(m, lines)],
    ]
    for group in groups:
        rng.shuffle(group)
    hot = len(groups[0])
    groups[0].extend(groups[1][:max(0, CAP - hot)])
    return groups[0], hot


def test_command(copy: Path, module: str | None = None) -> str:
    """Run the trusted producer's test-only entry point against a prepared head copy."""
    # Reuse the provisioned environment already on this process's sys.path (baked
    # into launch.py). Do not recompute paths from this interpreter's packaging scheme.
    trusted_root = Path(__file__).resolve().parent.parent
    paths = []
    for entry in sys.path:
        if not entry:
            continue
        path = Path(entry)
        if not path.is_dir() or path.resolve() == trusted_root:
            continue
        if path.name in {"site-packages", "dist-packages"}:
            paths.append(str(path))
    paths = list(dict.fromkeys(paths))
    if not paths:
        raise SystemExit("trusted mutation child has no provisioned site-packages")
    launcher = (
        "import runpy,sys;"
        "i=sys.argv.index('--');"
        "sys.path[:0]=sys.argv[1:i];"
        "script=sys.argv[i+1];"
        "sys.argv=sys.argv[i+1:];"
        "runpy.run_path(script,run_name='__main__')"
    )
    command = [
        "env", "-C", str(copy), sys.executable, "-I", "-S", "-B", "-c", launcher,
        str(copy), *paths, "--", str(Path(__file__).resolve()), "--test-module", module or "",
    ]
    return shlex.join(command)


def test_shard_workers(cpus: int) -> int:
    """Reserve CPU capacity for several mutants unless an override requests more shards."""
    default = min(4, cpus)
    try:
        return min(cpus, max(1, int(os.environ.get(SHARDS_ENV, default))))
    except ValueError:
        return default


def discover_test_modules() -> dict[str, int]:
    """Match unittest's test*.py/package discovery without importing tests in the parent."""
    modules = {}

    def unreadable(error):
        raise error

    for current, dirs, files in os.walk("tests", onerror=unreadable):
        dirs[:] = sorted(d for d in dirs if d.isidentifier()
                         and (Path(current) / d / "__init__.py").is_file())
        for name in sorted(files):
            if not re.fullmatch(r"test\w*\.py", name):
                continue
            path = Path(current) / name
            module = ".".join(path.relative_to("tests").with_suffix("").parts)
            try:
                tree = ast.parse(path.read_text())
                count = sum(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and node.name.startswith("test") for node in ast.walk(tree))
            except (SyntaxError, UnicodeError):
                count = 1  # The child loader will report the actual import error.
            modules[module] = max(1, count)
    return modules


def assign_test_shards(modules: dict[str, int], workers: int,
                       related: set[str]) -> list[list[str]]:
    """Priority-ordered LPT bins; each module is still run in its own fresh process."""
    def priority(module):
        name = module.rsplit(".", 1)[-1]
        return 0 if name.startswith("test_risk_") else 1 if name in related else 2

    def weight(module):
        return MODULE_SECONDS.get(module.rsplit(".", 1)[-1], modules[module])

    shards = [[] for _ in range(min(max(1, workers), len(modules)))]
    loads = [0] * len(shards)
    for module in sorted(modules, key=lambda name: (priority(name), -weight(name), name)):
        index = min(range(len(shards)), key=lambda i: (loads[i], i))
        shards[index].append(module)
        loads[index] += weight(module)
    return shards


def run_test_module(module: str, result_path: str) -> int:
    """Publish definitive loader failures or evidence after unittest returns normally."""
    sys.path.insert(0, str(Path("tests").resolve()))
    name = f"tests.{module}" if Path("tests/__init__.py").is_file() else module
    try:
        suite = unittest.TestLoader().loadTestsFromName(name)
    except Exception:  # noqa: BLE001 - importing mutated code can raise any exception.
        # Only loader exceptions are test failures; crashes while running tests must
        # still leave no completion record.
        expected = 1
        result = unittest.TestResult()
        result.testsRun = 1
        result.errors.append((module, traceback.format_exc()))
        print(result.errors[0][1], file=sys.stderr)
        fixture_skipped = 0
    else:
        fixtures = collections.Counter()

        def count_fixtures(tests):
            for test in tests:
                if isinstance(test, unittest.TestSuite):
                    count_fixtures(test)
                else:
                    cls = type(test)
                    fixtures[f"setUpModule ({cls.__module__})"] += 1
                    fixtures[f"setUpClass ({cls.__module__}.{cls.__qualname__})"] += 1

        count_fixtures(suite)

        class ModuleResult(unittest.TextTestResult):
            fixture_skipped = 0

            def startTest(self, test):
                cls = type(test)
                fixtures[f"setUpModule ({cls.__module__})"] -= 1
                fixtures[f"setUpClass ({cls.__module__}.{cls.__qualname__})"] -= 1
                super().startTest(test)

            def addSkip(self, test, reason):
                super().addSkip(test, reason)
                if not isinstance(test, unittest.TestCase):
                    self.fixture_skipped += fixtures.pop(test.id(), 0)

            def _exc_info_to_string(self, err, test):
                # The test's exception is already caught here, so its verdict stands even
                # when formatting it raises (CPython 3.15 reads chained exceptions' `name`).
                try:
                    return super()._exc_info_to_string(err, test)
                except Exception as exc:  # noqa: BLE001 - exception attributes can raise anything.
                    kind, _, tb = err
                    return (f"{''.join(traceback.format_tb(tb))}{kind.__name__}: "
                            f"traceback formatting raised {type(exc).__name__}\n")

        expected = suite.countTestCases()
        result = unittest.TextTestRunner(
            failfast=True, verbosity=0, resultclass=ModuleResult,
        ).run(suite)
        fixture_skipped = result.fixture_skipped
    summary = {
        "module": module, "expected": expected, "run": result.testsRun,
        "failures": len(result.failures), "errors": len(result.errors),
        "skipped": len(result.skipped), "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses), "stopped": result.shouldStop,
    }
    if fixture_skipped:
        summary["fixture_skipped"] = fixture_skipped
    Path(result_path).write_text(json.dumps(summary))
    return 0 if result.wasSuccessful() else 1


def shard_result(module: str, path: Path, returncode: int) -> int:
    """No exit status alone proves completion, including zero and ordinary exit one."""
    if returncode not in (0, 1):
        return INCOMPLETE
    try:
        summary = json.loads(path.read_text())
        if not isinstance(summary, dict) or summary.get("module") != module:
            return INCOMPLETE
        counts = ("expected", "run", "failures", "errors", "skipped",
                  "expected_failures", "unexpected_successes")
        if any(type(summary.get(key)) is not int or summary[key] < 0 for key in counts):
            return INCOMPLETE
        fixture_skipped = summary.get("fixture_skipped", 0)
        if type(fixture_skipped) is not int or fixture_skipped < 0:
            return INCOMPLETE
        if fixture_skipped and not summary["skipped"]:
            return INCOMPLETE
        if type(summary.get("stopped")) is not bool:
            return INCOMPLETE
        failed = bool(summary["failures"] or summary["errors"] or summary["unexpected_successes"])
        completed = summary["run"] + fixture_skipped
        if returncode != int(failed) or completed > summary["expected"]:
            return INCOMPLETE
        # Failfast failures are definitive; a clean early stop is not a passing module.
        if not failed and (summary["stopped"] or completed != summary["expected"]):
            return INCOMPLETE
        return int(failed)
    except (OSError, ValueError, TypeError):
        return INCOMPLETE


def signal_process(pid: int, sig: int) -> None:
    with suppress(ProcessLookupError):
        os.kill(pid, sig)


def wait_linux_shard(proc: subprocess.Popen, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while proc.returncode is None:
        # This supervisor is the only waiter. Hand Popen its own child's
        # status; all other children are adopted orphans. No signals here.
        pid, status = os.waitpid(-1, os.WNOHANG)
        if pid == proc.pid:
            proc.returncode = (-os.WSTOPSIG(status) if os.WIFSTOPPED(status)
                               else os.waitstatus_to_exitcode(status))
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if proc.poll() is None:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            return
        if not pid:
            time.sleep(min(0.01, remaining))


def reap_linux_shard_descendants(deadline: float) -> bool:
    # Only this single-threaded supervisor waits for its children. A listed
    # child cannot have its PID reused before we reap it, even if it exits.
    children = Path("/proc/thread-self/children")
    while True:
        try:
            reaped, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if time.monotonic() >= deadline:
            return False
        if not reaped:
            for pid in children.read_text().split():
                signal_process(int(pid), signal.SIGKILL)
            time.sleep(0.01)


class DarwinShardScope:
    """A launchd resource coalition: inherited by the kernel, independent of PPID."""

    def __init__(self):
        import ctypes as c

        self.c = c
        self.lib = c.CDLL(None, use_errno=True)
        self.lib.proc_pidinfo.argtypes = (c.c_int, c.c_int, c.c_uint64, c.c_void_p, c.c_int)
        self.lib.proc_listpids.argtypes = (c.c_uint32, c.c_uint32, c.c_void_p, c.c_int)
        self.lib.proc_listcoalitions.argtypes = (c.c_int, c.c_int, c.c_void_p, c.c_int)
        self.lib.proc_signal_with_audittoken.argtypes = (c.c_void_p, c.c_int)

        class Entry(c.Structure):
            _fields_ = (("id", c.c_uint64), ("kind", c.c_uint32), ("tasks", c.c_uint32))

        self.entry = Entry

    def coalition(self, pid: int) -> int:
        info = (self.c.c_uint64 * 5)()
        size = self.lib.proc_pidinfo(pid, 20, 0, info, self.c.sizeof(info))  # PIDCOALITIONINFO
        return info[0] if size == self.c.sizeof(info) else 0

    def task_count(self, scope: int) -> int:
        c = self.c

        size = self.lib.proc_listcoalitions(2, 0, None, 0)  # SINGLE_TYPE, RESOURCE
        if size <= 0:
            raise OSError(c.get_errno(), "cannot size the Darwin coalition table")
        width = c.sizeof(self.entry)
        entries = (self.entry * (size // width + 1))()
        size = self.lib.proc_listcoalitions(2, 0, entries, c.sizeof(entries))
        if not 0 < size < c.sizeof(entries) or size % width:
            raise OSError(c.get_errno(), "cannot read the complete Darwin coalition table")
        for index in range(size // width):
            if entries[index].id == scope:
                return entries[index].tasks
        # launchd may already have reaped this empty coalition; IDs are not reused.
        return 0

    def kill_members(self, scope: int) -> None:
        c = self.c
        size = self.lib.proc_listpids(1, 0, None, 0)  # ALL_PIDS
        if size <= 0:
            raise OSError(c.get_errno(), "cannot size the Darwin PID table")
        pids = (c.c_int * (size // c.sizeof(c.c_int)))()
        size = self.lib.proc_listpids(1, 0, pids, c.sizeof(pids))
        if size <= 0:
            raise OSError(c.get_errno(), "cannot read the Darwin PID table")
        version = (c.c_uint32 * 14)()  # proc_uniqidentifierinfo
        token = (c.c_uint32 * 8)()     # audit_token_t
        for index in range(size // c.sizeof(c.c_int)):
            pid = pids[index]
            if pid <= 0:
                continue
            # Get the generation *before* checking membership. The kernel
            # checks it again when signaling, so PID reuse cannot hit a peer.
            if self.lib.proc_pidinfo(pid, 17, 0, version, c.sizeof(version)) != c.sizeof(version):
                continue
            if self.coalition(pid) != scope:
                continue
            token[5], token[7] = pid, version[8]
            error = self.lib.proc_signal_with_audittoken(token, signal.SIGKILL)
            if error not in (0, errno.ESRCH):
                raise OSError(error, "cannot terminate Darwin coalition member")

    def drain(self, scope: int, deadline: float) -> bool:
        deadline = min(deadline, time.monotonic() + DARWIN_CLEANUP_GRACE)
        while True:
            try:
                remaining = self.task_count(scope)
            except OSError:
                # A broken receipt does not prevent signaling known members.
                with suppress(OSError):
                    self.kill_members(scope)
                raise
            if not remaining:
                return True
            if time.monotonic() >= deadline:
                return False
            self.kill_members(scope)
            time.sleep(0.01)


def run_mutant_shards(shards: list[list[str]], directory: Path, control: int) -> int:
    """Observe process exits before cancelling; never wait for inherited output FDs."""

    failed = incomplete = interrupted = timed_out = False

    def request_stop(signum, _frame):
        nonlocal interrupted, timed_out
        if signum == signal.SIGTERM:
            interrupted = True
        else:
            timed_out = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGUSR1, request_stop)  # reserved for the supervisor's test timeout
    os.pwrite(control, SHARD_RUNNING, 0)
    pending = [iter(enumerate(names)) for names in shards]
    active = {}
    command = shlex.split(test_command(Path.cwd()))[:-2]

    def record(verdict):
        nonlocal failed, incomplete
        failed |= verdict == 1
        if verdict == INCOMPLETE and not incomplete:
            incomplete = True
            os.pwrite(control, SHARD_BROKEN, 0)

    def launch(index):
        for position, name in pending[index]:
            if interrupted or timed_out:
                return
            result = directory / f"{index}-{position}.json"
            log = result.with_suffix(".log")
            try:
                with log.open("wb") as stream:
                    proc = subprocess.Popen(
                        [*command, "--test-shard", name, "--shard-result", str(result)],
                        stdout=stream, stderr=subprocess.STDOUT,
                    )
            except OSError:
                record(INCOMPLETE)
            else:
                active[index] = proc, name, result, log
                return

    def collect(proc, name, result, log):
        verdict = shard_result(name, result, proc.returncode)
        try:
            output = log.read_text()
            log.unlink()
            if verdict:
                print(output, end="", file=sys.stderr)
        except (OSError, UnicodeError):
            verdict = INCOMPLETE
        record(verdict)

    try:
        for index in range(len(shards)):
            launch(index)
        while active:
            finished = []
            for index, job in active.items():
                if job[0].poll() is not None:
                    collect(*job)
                    finished.append(index)
            for index in finished:
                del active[index]
            if failed or interrupted or timed_out:
                # Resolve exits that raced this poll before sending any SIGKILL.
                # A stopped shard is still live; an exited one gets its own verdict.
                for proc, *_ in active.values():
                    signal_process(proc.pid, signal.SIGSTOP)
                for job in active.values():
                    proc = job[0]
                    _, status = os.waitpid(proc.pid, os.WUNTRACED)
                    if not os.WIFSTOPPED(status):
                        proc.returncode = os.waitstatus_to_exitcode(status)
                        collect(*job)
                break
            for index in finished:
                launch(index)
            if not finished:
                time.sleep(0.01)
    finally:
        for proc, *_ in active.values():
            if proc.returncode is None:
                signal_process(proc.pid, signal.SIGKILL)
        for proc, *_ in active.values():
            proc.wait()
    if incomplete or interrupted:
        return INCOMPLETE
    if timed_out:
        os.pwrite(control, SHARD_TIMEOUT, 0)
        return INCOMPLETE
    os.pwrite(control, SHARD_DONE, 0)
    return int(failed)


def run_tests(module: str) -> int:
    """Run all assigned modules unless a mutant has a verified failure."""
    related = set()
    try:
        control = os.environ.pop(SHARD_CONTROL_ENV, None)
        if control is not None and os.getpid() != os.getpgrp():
            return INCOMPLETE
        for line in Path("AGENTS.md").read_text().splitlines():
            if f"`{module}`" in line:
                related.update(re.findall(r"`tests/(\w+)\.py`", line))
        modules = discover_test_modules()
        shards = assign_test_shards(modules, test_shard_workers(WORKERS), related)
        assigned = [name for shard in shards for name in shard]
        # Fail closed before launching anything: exact union AND no duplicates.
        if not modules or collections.Counter(assigned) != collections.Counter(modules.keys()):
            print("incomplete test shards: module coverage mismatch", file=sys.stderr)
            return INCOMPLETE

        if control is not None:
            fd, directory = control.split(":", 1)
            fd = int(fd)
            os.set_inheritable(fd, False)
            return run_mutant_shards(shards, Path(directory), fd)

        with tempfile.TemporaryDirectory(prefix="factory-test-shards-") as tmp:
            directory = Path(tmp)

            def run_shard(item):
                index, names = item
                results = []
                for position, name in enumerate(names):
                    path = directory / f"{index}-{position}.json"
                    command = shlex.split(test_command(Path.cwd()))
                    command[-2:] = ["--test-shard", name, "--shard-result", str(path)]
                    try:
                        proc = subprocess.run(command, stdout=subprocess.PIPE,
                                              stderr=subprocess.STDOUT, text=True, check=False)
                        verdict = shard_result(name, path, proc.returncode)
                        if verdict:
                            print(proc.stdout, end="", file=sys.stderr)
                    except (OSError, subprocess.SubprocessError, UnicodeError):
                        verdict = INCOMPLETE
                    results.append(verdict)
                return INCOMPLETE if INCOMPLETE in results else int(any(results))

            with ThreadPoolExecutor(len(shards)) as pool:
                results = list(pool.map(run_shard, enumerate(shards)))
        if len(results) != len(shards) or INCOMPLETE in results:
            print("incomplete test shards: missing or interrupted module result", file=sys.stderr)
            return INCOMPLETE
        return int(any(results))
    except (OSError, ValueError, RuntimeError):
        return INCOMPLETE


def describe(diff: str) -> str:
    lines = diff.splitlines()
    old = next((x[1:].strip() for x in lines if x.startswith("-") and not x.startswith("---")), "")
    new = next((x[1:].strip() for x in lines if x.startswith("+") and not x.startswith("+++")), "")
    return f"`{old[:80]}` -> `{new[:80]}`"


def load_equivalents(path: str | None) -> dict[tuple, dict]:
    """Load reviewed identities; never match the truncated display description."""
    if path is None:
        return {}
    entries = json.loads(Path(path).read_text())
    if not isinstance(entries, list):
        raise TypeError("expected an array of reviewed equivalents")
    reviewed = {}
    fields = ("file", "line", "operator", "original", "mutated")
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or not {*fields, "argument", "reviewer"} <= entry.keys():
            raise ValueError(f"entry {index}: requires file, line, operator, original, mutated, argument, reviewer")
        for field in ("file", "operator", "argument", "reviewer"):
            value = entry[field]
            if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
                raise ValueError(f"entry {index}: {field} must be a nonempty single line")
        file = Path(entry["file"])
        if file.is_absolute() or ".." in file.parts or file.as_posix() != entry["file"]:
            raise ValueError(f"entry {index}: file must be a repository-relative path")
        if type(entry["line"]) is not int or entry["line"] < 1:
            raise ValueError(f"entry {index}: line must be a positive integer")
        if any(not isinstance(entry[field], str) for field in ("original", "mutated")):
            raise ValueError(f"entry {index}: original and mutated must be exact source strings")
        if entry["original"] == entry["mutated"]:
            raise ValueError(f"entry {index}: original and mutated must differ")
        key = tuple(entry[field] for field in fields)
        if key in reviewed:
            raise ValueError(f"entry {index}: duplicate equivalent")
        reviewed[key] = entry
    return resolve_equivalents(path, reviewed)


def enclosing_scope(tree: ast.AST, line: int) -> tuple:
    """Qualified lexical owner, including classes and outer functions."""
    owners = sorted(
        (node.lineno, type(node).__name__, node.name)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.lineno <= line <= node.end_lineno
    )
    return tuple((kind, name) for _, kind, name in owners)


def resolve_equivalents(path: str | None, reviewed: dict[tuple, dict]) -> dict[tuple, dict]:
    """The registry's last committed revision pins reviewed source and lexical owners.

    Untracked, ad-hoc registries have no reviewed window: keep them line-pinned,
    never guess a relocation from the candidate's own context.
    """
    if not reviewed:
        return reviewed
    revision = subprocess.run(
        ["git", "log", "-1", "--format=%H", "--", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if not revision:
        return reviewed
    if subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        capture_output=True, text=True, check=True,
    ).stdout.strip() != "false":
        raise ValueError("equivalent context requires complete Git history")
    sources = {}
    resolved = {}
    for key, entry in reviewed.items():
        file, line, operator, original, mutated = key
        if file not in sources:
            reference = subprocess.run(
                ["git", "show", f"{revision}:{file}"],
                capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            try:
                current = Path(file).read_text().splitlines()
            except (OSError, UnicodeError):
                current = []
            try:
                trees = ast.parse("\n".join(reference)), ast.parse("\n".join(current))
            except SyntaxError as exc:
                raise ValueError(f"equivalent context requires valid Python: {file}") from exc
            sources[file] = reference, current, trees
        reference, current, (reference_tree, current_tree) = sources[file]
        expected = original.split("\n")
        start, end = line - 1, line - 1 + len(expected)
        scope = enclosing_scope(reference_tree, line)
        if scope:
            matches = [
                offset + 1
                for offset in range(len(current) - len(expected) + 1)
                if reference[start:end] == expected
                and current[offset:offset + len(expected)] == expected
                and enclosing_scope(current_tree, offset + 1) == scope
            ]
        else:
            # Module-level entries have no function identity; retain reviewed context.
            left, right = max(0, start - 3), min(len(reference), end + 3)
            window = reference[left:right]
            matches = [
                offset + start - left + 1
                for offset in range(len(current) - len(window) + 1)
                if reference[start:end] == expected
                and current[offset:offset + len(window)] == window
                and not enclosing_scope(current_tree, offset + start - left + 1)
                # Missing neighbours at BOF/EOF are boundaries, not wildcard context.
                and (start >= 3 or offset == 0)
                and (end + 3 <= len(reference) or offset + len(window) == len(current))
            ]
        if len(matches) != 1:
            print(f"stale equivalent: {file}:{line}: {operator} "
                  f"{original!r} -> {mutated!r} ({len(matches)} source/context matches)")
            raise ValueError("expected exactly one reviewed source/context identity")
        relocated = matches[0]
        if relocated != line:
            print(f"relocated equivalent: {file}:{line} -> {relocated}: {operator} "
                  f"{original!r} -> {mutated!r} (context revision {revision})")
        resolved[(file, relocated, operator, original, mutated)] = {**entry, "line": relocated}
    return resolved


def mutation_key(mutation, result) -> tuple:
    lines = (result.diff or "").splitlines()
    # Ignore unified-diff headers, preserving all changed source lines verbatim.
    start = next((i + 1 for i, line in enumerate(lines) if line.startswith("@@")), 0)
    changes = lines[start:]
    original = "\n".join(line[1:] for line in changes if line.startswith("-"))
    mutated = "\n".join(line[1:] for line in changes if line.startswith("+"))
    return (str(mutation.module_path), mutation.start_pos[0], mutation.operator_name,
            original, mutated)


def stale_equivalents(reviewed: dict[tuple, dict], disproven: set[tuple]) -> bool:
    # Sampling/deadlines leave entries untested, but source invalidation is deterministic.
    stale = reviewed.keys() & disproven
    sources = {}
    for key in reviewed:
        file, line, _, original, _ = key
        if file not in sources:
            try:
                sources[file] = Path(file).read_text().splitlines()
            except (OSError, UnicodeError):
                sources[file] = []
        expected = original.split("\n")
        if sources[file][line - 1:line - 1 + len(expected)] != expected:
            stale.add(key)
    for file, line, operator, original, mutated in sorted(stale):
        print(f"stale equivalent: {file}:{line}: {operator} {original!r} -> {mutated!r}")
    return bool(stale)


def darwin_scope_link(coalition: int) -> Path:
    # Use Darwin's per-user temp directory, not the shard's possibly replaced TMPDIR.
    temporary = os.confstr(65537)  # _CS_DARWIN_USER_TEMP_DIR
    if not temporary:
        raise OSError("cannot locate the Darwin mutation scope registry")
    return Path(temporary) / f".factory-mutation-coalition-{coalition}"


def darwin_job_parent(scope: DarwinShardScope) -> tuple[int, Path]:
    coalition = scope.coalition(os.getpid())
    if not coalition:
        raise OSError("cannot identify the caller's Darwin coalition")
    link = darwin_scope_link(coalition)
    try:
        parent = link.readlink()
    except FileNotFoundError:
        # Gate TMPDIR and the checkout can be deleted before another run recovers this job.
        parent = link.parent.resolve() / ".factory-mutation-jobs"
        parent.mkdir(mode=0o700, exist_ok=True)
    return coalition, parent


@contextmanager
def darwin_job_lease(directory: Path):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def register_darwin_job(parent: Path, coalition: int):
    prefix = f"factory-test-shards-{coalition}-"
    with tempfile.TemporaryDirectory(prefix=f".pending-{prefix}", dir=parent) as pending:
        staging = Path(pending)
        directory = staging.with_name(staging.name.removeprefix(".pending-"))
        with darwin_job_lease(staging) as lease, (staging / "owner").open("xb") as owner:
            fcntl.flock(lease, fcntl.LOCK_EX)
            # Bootstrap inherits the directory lease, but only the scorer holds this lock.
            fcntl.flock(owner, fcntl.LOCK_EX)
            staging.rename(directory)
            try:
                yield directory, lease
            finally:
                if (directory / "clean").exists():
                    shutil.rmtree(directory)


def darwin_cleanup_deadline() -> float:
    return time.monotonic() + SHARD_CLEANUP_GRACE + DARWIN_CLEANUP_GRACE


def darwin_owner_alive(directory: Path) -> bool:
    try:
        with (directory / "owner").open("rb") as owner:
            fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass  # legacy entry, or a peer has already removed it
    return False


def recover_darwin_job(directory: Path, scope: DarwinShardScope, deadline: float) -> bool:
    with darwin_job_lease(directory) as lease:
        waiting = False
        while True:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waiting and darwin_owner_alive(directory):
                    return True
                if not directory.exists():
                    return True
                if (remaining := deadline - time.monotonic()) <= 0:
                    return False
                waiting = True
                time.sleep(min(0.01, remaining))
        if directory.exists():
            if not tidy_darwin_job(directory, scope, deadline):
                return False
            shutil.rmtree(directory)
    return True


def sweep_darwin_jobs(parent: Path, scope: DarwinShardScope) -> bool:
    deadline = darwin_cleanup_deadline()
    clean = True
    for directory in parent.glob("factory-test-shards-*"):
        try:
            if not recover_darwin_job(directory, scope, deadline):
                clean = False
        except FileNotFoundError:
            if directory.exists():
                raise  # only a peer removing the entire directory is benign
    return clean


def supervise_mutant(directory: Path) -> int:
    command, env, cwd, deadline, grace, parent_coalition = json.loads(
        (directory / "request.json").read_text()
    )
    linux = sys.platform == "linux"
    if linux:
        import ctypes

        # Only this mutant belongs to the supervisor. If the coordinator dies,
        # even session leaders reparent here, not into the worker's other jobs.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
    else:
        scope = DarwinShardScope().coalition(os.getpid())
        if not scope or scope == parent_coalition:
            raise OSError("launchd did not create a private mutation coalition")
        path = directory / "coalition"
        candidate = path.with_suffix(".tmp")
        candidate.write_text(str(scope))
        try:
            os.link(candidate, path)
        except FileExistsError:
            return INCOMPLETE  # the reaper sealed the launch before we could publish
        darwin_scope_link(scope).symlink_to(directory)

    with tempfile.TemporaryFile(dir=directory) as control, (directory / "output").open("wb") as log:
        fd = control.fileno()
        env[SHARD_CONTROL_ENV] = f"{fd}:{directory}"
        proc = subprocess.Popen(command, env=env, cwd=cwd, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(fd,))

        def wait(timeout: float) -> None:
            if linux:
                wait_linux_shard(proc, timeout)
            else:
                proc.wait(timeout=timeout)

        timed_out = stalled = False
        try:
            try:
                wait(max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                if os.pread(fd, 1, 0):
                    proc.send_signal(signal.SIGUSR1)
                else:
                    proc.kill()
                try:
                    wait(grace)
                except subprocess.TimeoutExpired:
                    stalled = True
        finally:
            if proc.returncode is None:
                proc.kill()
            clean = not linux or reap_linux_shard_descendants(time.monotonic() + grace)
        result = [proc.returncode, os.pread(fd, 1, 0).decode(), timed_out, stalled, clean]

    path = directory / "result.json"
    path.with_suffix(".tmp").write_text(json.dumps(result))
    path.with_suffix(".tmp").replace(path)
    return 0


def darwin_job_target(directory: Path) -> str:
    return f"gui/{os.getuid()}/factory.mutation.{directory.name}"


def tidy_darwin_job(directory: Path, scope: DarwinShardScope, deadline: float) -> bool:
    receipt = directory / "clean"
    if receipt.exists():
        return True
    if time.monotonic() >= deadline:
        return False

    # Withdraw the bootstrap input but keep a durable record that it may have loaded.
    retired = directory / "retired.plist"
    try:
        (directory / "job.plist").rename(retired)
    except FileNotFoundError:
        if not retired.exists():
            return True  # never registered

    # Either the supervisor published its identity before spawning tests, or we
    # install an empty receipt first and it cannot spawn anything.
    identity = directory / "coalition"
    with suppress(FileExistsError):
        identity.touch(exist_ok=False)
    coalition = int(value) if (value := identity.read_text()) else None

    unloaded = False
    if (remaining := deadline - time.monotonic()) > 0:
        with suppress(OSError, subprocess.SubprocessError):
            job = subprocess.run(["/bin/launchctl", "bootout", darwin_job_target(directory)],
                                 check=False, timeout=remaining, stderr=subprocess.PIPE)
            unloaded = job.returncode in (0, errno.ESRCH)  # Already booted out.
    if coalition is not None:
        try:
            if not scope.drain(coalition, deadline):
                return False
        except OSError:
            return False

    # With no live coalition members, no new nested jobs can register here.
    clean = unloaded
    for child in directory.glob("factory-test-shards-*"):
        if not tidy_darwin_job(child, scope, deadline):
            clean = False
    if not clean:
        return False  # preserve both the durable job record and the coalition link
    if coalition is not None:
        darwin_scope_link(coalition).unlink(missing_ok=True)
    receipt.touch()
    return True


def run_darwin_supervisor(launch: list[str], directory: Path, deadline: float,
                          scope: DarwinShardScope, lease: int) -> bool:
    # launchd assigns the resource coalition before the first instruction of
    # the supervisor. It is not a process group and survives even job exit.
    domain, label = darwin_job_target(directory).rsplit("/", 1)
    job = directory / "job.plist"
    job.write_bytes(plistlib.dumps({
        "Label": label, "ProgramArguments": launch, "RunAtLoad": True,
        "StandardErrorPath": str(directory / "supervisor.log"),
    }))
    try:
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(job)], check=True,
                       timeout=SHARD_CLEANUP_GRACE, stderr=subprocess.PIPE, pass_fds=(lease,))
        result = directory / "result.json"
        while not result.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        clean = tidy_darwin_job(directory, scope, darwin_cleanup_deadline())
    return clean


def mutant_tests(command: str, timeout: float, *, shards: int | None = None):
    """Score only once the supervisor has verified the mutant's whole scope exited."""
    from cosmic_ray.work_item import TestOutcome

    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if shards is not None:
        env[SHARDS_ENV] = str(shards)
    try:
        with ExitStack() as scratch:
            scope = DarwinShardScope() if sys.platform == "darwin" else None
            parent_coalition = None
            if scope is not None:
                parent_coalition, parent = darwin_job_parent(scope)
                if not sweep_darwin_jobs(parent, scope):
                    raise OSError("could not verify cleanup of abandoned mutation jobs")
                directory, lease = scratch.enter_context(register_darwin_job(parent, parent_coalition))
            else:
                directory = Path(scratch.enter_context(
                    tempfile.TemporaryDirectory(prefix="factory-test-shards-"))).resolve()
            deadline = time.monotonic() + timeout
            (directory / "request.json").write_text(json.dumps([
                shlex.split(command), env, os.getcwd(), deadline, SHARD_CLEANUP_GRACE,
                parent_coalition,
            ]))
            launch = [sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()),
                      "--supervise-mutant", str(directory)]
            if scope is not None:
                clean = run_darwin_supervisor(launch, directory, deadline + SHARD_CLEANUP_GRACE,
                                              scope, lease)
                if clean:
                    clean = sweep_darwin_jobs(parent, scope)
            elif sys.platform == "linux":
                with (directory / "supervisor.log").open("wb") as log:
                    proc = subprocess.Popen(launch, stdout=log, stderr=subprocess.STDOUT)
                    try:
                        proc.wait(timeout=max(0, deadline - time.monotonic())
                                  + 2 * SHARD_CLEANUP_GRACE)
                    except subprocess.TimeoutExpired:
                        return (TestOutcome.INCOMPETENT,
                                "incomplete test shards: supervisor did not finish cleanup")
                    finally:
                        if proc.returncode is None:
                            proc.kill()
                            with suppress(subprocess.TimeoutExpired):
                                proc.wait(timeout=SHARD_CLEANUP_GRACE)
                clean = proc.returncode == 0
            else:
                raise OSError(f"no mutation process ownership on {sys.platform}")
            result = directory / "result.json"
            if not clean or not result.exists():
                log = directory / "supervisor.log"
                reason = ("timeout cleanup stalled" if clean else
                          "could not verify descendants exited")
                return (TestOutcome.INCOMPETENT, f"incomplete test shards: {reason}\n"
                        + (log.read_text() if log.exists() else ""))
            code, receipt, timed_out, stalled, drained = json.loads(result.read_text())
            if not drained or stalled:
                return TestOutcome.INCOMPETENT, "incomplete test shards: timeout cleanup stalled"
            output = (directory / "output").read_text()
            receipt = receipt.encode()
            if timed_out and receipt in (b"", SHARD_DONE, SHARD_TIMEOUT):
                return TestOutcome.KILLED, "timeout"
            if (receipt in (SHARD_RUNNING, SHARD_BROKEN, SHARD_TIMEOUT)
                    or code < 0 or code in (INCOMPLETE, 137, 143)):
                return (TestOutcome.INCOMPETENT,
                        f"test process terminated with return code {code}\n" + output)
            return (TestOutcome.KILLED if code else TestOutcome.SURVIVED, output)
    except (AttributeError, OSError, subprocess.SubprocessError, ValueError):
        return TestOutcome.INCOMPETENT, traceback.format_exc()


def main(argv: list[str] | None = None) -> int:
    # Popped before any work: baseline, mutant and --test-module children inherit
    # os.environ, and must never learn where the completion record goes or its base.
    proof_path = os.environ.pop(PROOF_ENV, None)
    proof_base = os.environ.pop(PROOF_BASE_ENV, None)
    outcome: dict = {}
    code = _main(argv, outcome, proof_base if proof_path else BASE, proof=bool(proof_path))
    if proof_path and "status" in outcome:
        write_proof(proof_path, proof_record(exit_code=code, **outcome))
    return code


def _main(argv: list[str] | None, outcome: dict, base: str | None, *, proof: bool = False) -> int:
    """Baseline `main`; `outcome` receives the completion status of each return path.

    A path that raises or returns without a status writes no record (the gate fails closed).
    `base` is origin/main without a record path; with one, only the gate's resolved caller
    base commit, and None (not named) is an error record."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--blocking", action="store_true")
    parser.add_argument("--equivalents", metavar="FILE", help="reviewed equivalent-mutants JSON file")
    parser.add_argument("--check-equivalents", action="store_true",
                        help="validate reviewed source/context without selecting or running mutants")
    parser.add_argument("--test-module", default=None)
    parser.add_argument("--test-shard", default=None)
    parser.add_argument("--shard-result", default=None)
    parser.add_argument("--duration", type=total_duration, default=None, metavar="SECONDS",
                        help="explicit total: the deadline is SECONDS - RESERVE after the anchor, "
                        "instead of max(1, [gate].timeout - RESERVE)")
    args = parser.parse_args(argv)
    if args.test_shard is not None:
        if args.shard_result is None:
            return INCOMPLETE
        return run_test_module(args.test_shard, args.shard_result)
    if args.test_module is not None:
        return run_tests(args.test_module)
    outcome["mode"] = "blocking" if args.blocking else "report-only"
    if base is None:
        print("mutation proof requested without a base commit")
        outcome.update(status="error", reason="missing-base")
        return 1
    try:
        reviewed = load_equivalents(args.equivalents)
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as exc:
        print(f"invalid equivalents: {exc}")
        outcome.update(status="error", reason="invalid-equivalents")
        return 1
    if stale_equivalents(reviewed, set()):
        outcome.update(status="error", reason="stale-equivalents")
        return 1
    if args.check_equivalents:
        print(f"equivalents: {len(reviewed)} validated")
        outcome.update(status="complete", reason="equivalents-validated")
        return 0
    computed: list = []
    lines = scope_lines(base, computed) if proof else changed_lines()
    # The exact scope the lines below came from (absent only when scope_lines is replaced).
    scope = computed[0] if computed else None
    outcome["scope"] = scope.receipt() if scope else None
    if not lines:
        print("no mutable files")
        # The shared rule found no added/modified factory/*.py destination lines.
        outcome.update(status="skip", reason="no-applicable-files")
        return 0
    outcome["files"] = sorted(lines)

    def drifted(reason: str, *directories: Path, rescope: bool = False) -> bool:
        """Proof runs: True (an error outcome) unless every tracked execution input under
        `directories` is the pinned head's bytes and, with `rescope`, base/head/scope
        still resolve to the recorded Scope."""
        if not proof:
            return False
        drift = pinned_drift(scope, *directories)
        if rescope and not drift:
            again: list = []
            scope_lines(base, again)
            if again[0] != scope:
                drift = [f"scope changed: {again[0].receipt()}"]
        if drift:
            print(f"tracked inputs differ from HEAD {scope.head} ({reason}): {', '.join(drift[:20])}")
            outcome.update(status="error", reason=reason)
        return bool(drift)

    def exclude(*copies: Path) -> None:
        """Proof runs: each prepared copy keeps only paths the pinned head lists; anything
        else (untracked, ignored or staged-new in the checkout, or written by the baseline)
        is removed from the copy, never from the checkout, and disclosed."""
        if not proof:
            return
        removed = exclude_non_head(scope, *copies)
        if removed:
            print(f"{len(removed)} paths excluded from prepared copies (absent from HEAD "
                  f"{scope.head}): {', '.join(removed[:20])}")

    from attrs import evolve
    from cosmic_ray.mutating import mutate_and_test
    from cosmic_ray.work_item import TestOutcome
    window = max(1, gate_timeout() - RESERVE) if args.duration is None else args.duration - RESERVE
    deadline = time.monotonic() + window
    root = Path.cwd()
    started = time.monotonic()
    if sys.platform == "darwin":
        try:
            darwin = DarwinShardScope()
            _, parent = darwin_job_parent(darwin)
            if not sweep_darwin_jobs(parent, darwin):
                raise OSError("could not verify cleanup of abandoned mutation jobs")
        except OSError as exc:
            print(f"incomplete: {exc}")
            outcome.update(status="incomplete", reason="abandoned-mutation-jobs")
            return 1
    # Enumeration reads the checkout: its tracked bytes must be the pinned head's, before
    # and after (the fingerprint names committed blobs, never worktree bytes).
    if drifted("dirty-tracked-inputs", root):
        return 1
    with tempfile.TemporaryDirectory(prefix="factory-mutation-") as tmp:
        scratch = Path(tmp)
        mutations, hot = sample(lines, scratch)
        outcome["hot"] = hot
        print(f"{hot} changed-line mutants")
        if drifted("dirty-tracked-inputs", root):
            return 1
        if args.blocking:
            mutations = mutations[:hot]

        def baseline_timed_out() -> int:
            print(f"baseline suite did not finish before the {deadline - started:.0f}s deadline")
            print(f"incomplete: {len(mutations)} mutants not started and 0 cut short by the "
                  f"{deadline - started:.0f}s deadline")
            outcome.update(status="incomplete", reason="baseline-deadline",
                           planned=len(mutations), not_started=len(mutations))
            return 1

        workers = WORKERS
        worker_source = f"os.cpu_count() or 1 = {WORKERS}"
        cap = os.environ.get("FACTORY_MUTATION_MAX_WORKERS")
        if cap is not None:
            worker_source += f"; FACTORY_MUTATION_MAX_WORKERS={cap!r}"
            try:
                workers = min(workers, max(1, int(cap)))
            except ValueError:
                worker_source += " invalid/empty, using cpu_count"
        shards = test_shard_workers(WORKERS)
        workers = max(1, min(workers, WORKERS // shards, len(mutations)))
        print(f"workers: {workers} (source: {worker_source}; mutants: {len(mutations)}) "
              f"test shards: {shards}")
        copies = [scratch / f"copy{i}" for i in range(workers)]
        for copy in copies:
            # Isolate Git metadata, but overlay current files rather than checking out HEAD:
            # unopted baselines include uncommitted edits/deletions and untracked files too
            # (proof runs then keep only the pinned head's paths, below).
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return baseline_timed_out()
            subprocess.run(
                ["git", "clone", "--quiet", "--shared", "--no-checkout", str(root), str(copy)],
                check=True, timeout=remaining,
            )
            shutil.copytree(root, copy, ignore=COPY_IGNORE, dirs_exist_ok=True)
            # Each prepared child, before any use: only the pinned head's paths, holding
            # exactly its tracked bytes.
            exclude(copy)
            if drifted("prepared-copy-mismatch", copy):
                return 1
        print(f"files: {', '.join(lines)}")
        print(f"mutants: {len(mutations)} sampled (seed {SEED}, cap {CAP}), "
              f"{min(hot, len(mutations))} on changed lines first, {workers} workers")

        # Baseline once, unmutated, in the first copy: proves the suite passes under this
        # harness and sizes the per-mutant timeout. unittest reports on stderr, so merge it.
        baseline_started = time.monotonic()

        remaining = deadline - baseline_started
        if remaining <= 0:
            return baseline_timed_out()
        with subprocess.Popen(
            shlex.split(test_command(copies[0])), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True,
            env=dict(os.environ, **{SHARDS_ENV: str(shards)}),
        ) as proc:
            try:
                stdout, _ = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (AttributeError, OSError):
                    proc.kill()
                proc.communicate()
                return baseline_timed_out()
        baseline_output = stdout.decode("utf-8")
        baseline_finished = time.monotonic()
        if baseline_finished >= deadline:
            return baseline_timed_out()
        baseline = baseline_finished - baseline_started
        if proc.returncode:
            print(f"baseline suite failed:\n{baseline_output[-3000:]}")
            outcome.update(status="error", reason="baseline-failed", planned=len(mutations))
            return 1
        # Again after the baseline and before any mutation: every copy back to the pinned
        # head's paths, no tracked input of the checkout or of any copy changed, and
        # base/head/scope still resolve the same.
        exclude(*copies)
        if drifted("baseline-changed-inputs", root, *copies, rescope=True):
            return 1
        remaining = deadline - baseline_finished
        baseline_limited = remaining < baseline
        timeout = min(max(60.0, 3 * baseline), max(baseline, remaining / 4))
        print(f"baseline: {baseline:.0f}s, per-mutant timeout {timeout:.0f}s, "
              f"{remaining:.0f}s left before the deadline")
        if baseline_limited and mutations:
            print("incomplete: remaining budget cannot afford one baseline-sized mutant allowance")

        queue = collections.deque(mutations)  # popleft is atomic under the GIL
        results = []
        cut = []  # budget-limited runs: neither killed nor survived

        def worker(copy: Path) -> None:
            nonlocal baseline_limited
            while (left := deadline - time.monotonic()) > 0:
                # Do not dequeue work whose suite cannot finish within the deadline.
                if left < baseline:
                    if queue and not baseline_limited:
                        baseline_limited = True
                        print("incomplete: remaining budget cannot afford one baseline-sized mutant allowance")
                    return
                try:
                    mutation = queue.popleft()
                except IndexError:
                    return
                local = evolve(mutation, module_path=copy / mutation.module_path)
                result = mutate_and_test(
                    [local], test_command(copy, str(mutation.module_path)), min(timeout, left),
                )
                if result.output == "timeout" and (
                    timeout <= baseline or left < timeout or time.monotonic() >= deadline
                ):
                    cut.append(mutation)
                    # A baseline-clamped timeout is not evidence of non-termination.
                    # Keep draining while another baseline-sized run still fits.
                    if timeout > baseline:
                        return
                else:
                    results.append((mutation, result))

        # Cosmic Ray 8.7 otherwise discards signal return codes as ordinary kills.
        # Install once around the worker pool, never per worker (shared module state).
        from unittest.mock import patch
        if not baseline_limited:
            test_runner = partial(mutant_tests, shards=shards)
            with patch("cosmic_ray.mutating.run_tests", test_runner, create=True), \
                    ThreadPoolExecutor(workers) as pool:
                list(pool.map(worker, copies))

    survivors = [(m, r) for m, r in results if r.test_outcome == TestOutcome.SURVIVED]
    accepted = {mutation_key(m, r) for m, r in survivors} & reviewed.keys()
    hot_survivors = [
        (mutation, result) for mutation, result in survivors
        if on_changed_line(mutation, lines) and mutation_key(mutation, result) not in accepted
    ]
    timeout_mutants = sorted(
        f"{m.module_path}:{m.start_pos[0]}: {m.operator_name}"
        for m, result in results if result.output == "timeout"
    )
    timeouts = len(timeout_mutants)
    for identity in timeout_mutants:
        print(f"timeout: {identity}")
    for mutation, result in sorted(survivors, key=lambda mr: (str(mr[0].module_path), mr[0].start_pos)):
        print(f"{mutation.module_path}:{mutation.start_pos[0]}: {mutation.operator_name} "
              f"{describe(result.diff or '')}")
        if (key := mutation_key(mutation, result)) in accepted:
            entry = reviewed[key]
            print(f"  accepted equivalent: {entry['argument']} (reviewer: {entry['reviewer']})")
    counts: dict[str, int] = {}
    for _, result in results:
        name = (result.test_outcome or result.worker_outcome).value
        counts[name] = counts.get(name, 0) + 1
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none"
    print(f"ran {len(results)} of {len(mutations)} mutants in {time.monotonic() - started:.0f}s: "
          f"{timeouts} timeouts (included in killed); {summary}; {len(survivors)} survived")
    print(f"{hot} changed-line mutants")
    if queue or cut:
        print(f"incomplete: {len(queue)} mutants not started and {len(cut)} cut short by the "
              f"{deadline - started:.0f}s deadline")
    elif len(results) < hot:
        print(f"incomplete: ran {len(results)} of {hot} changed-line mutants")
    disproven = {
        mutation_key(m, r) for m, r in results if r.test_outcome == TestOutcome.KILLED
    }
    if hot <= len(mutations) and not queue and not cut and all(
        r.test_outcome in (TestOutcome.KILLED, TestOutcome.SURVIVED) for _, r in results
    ):
        # All changed-line candidates were sampled and tested. Enumeration also
        # proves absence on changed lines that generated no candidates.
        disproven.update(
            key for key in reviewed
            if key[1] in lines.get(key[0], ()) and key not in accepted
        )
    stale = stale_equivalents(reviewed, disproven)
    killed = sum(r.test_outcome == TestOutcome.KILLED for _, r in results)
    tally = {
        "planned": len(mutations), "ran": len(results), "killed": killed,
        "survived": len(survivors), "timeouts": timeouts,
        "blocking_survivors": len(hot_survivors), "not_started": len(queue),
        "cut_short": len(cut), "broken": len(results) - killed - len(survivors),
    }
    # Timeout-scored mutants stay "killed" here exactly as in the summary line above.
    status, reason = (
        ("incomplete", f"deadline; {tally['broken']} tool-broken" if tally["broken"] else "deadline")
        if cut else
        ("error", "tool-broken") if tally["broken"]
        else ("incomplete", "baseline-budget" if baseline_limited else "deadline") if queue
        else ("incomplete", "hot-not-run") if len(results) < hot
        else ("error", "stale-equivalents") if stale
        else ("complete", "blocking-survivors" if args.blocking and hot_survivors
              # Applicable lines exist but enumerated no candidate: complete, never a skip.
              else "no-mutation-candidates" if not mutations
              else "no-blocking-survivors")
    )
    outcome.update(status=status, reason=reason, timeout_mutants=timeout_mutants, **tally)
    # cosmic-ray swallows its own failures (a mutation it could not write, a test command it
    # could not launch) into INCOMPETENT results. NO_TEST also leaves the sampled
    # mutation untested; neither is evidence of a killed or surviving mutant.
    broken = [
        (m, r) for m, r in results
        if r.test_outcome is None or r.test_outcome == TestOutcome.INCOMPETENT
    ]
    if broken:
        mutation, result = broken[0]
        print(f"mutation check broke on {len(broken)} mutants; first at "
              f"{mutation.module_path}:{mutation.start_pos[0]}:\n{(result.output or '')[-3000:]}")
        return 1
    if stale or (args.blocking and hot_survivors) or (baseline_limited and queue):
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--supervise-mutant":
        sys.exit(supervise_mutant(Path(sys.argv[2])))
    sys.exit(main())
