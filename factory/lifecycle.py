"""Versioned execution evidence in the existing, flock-serialized events journal.

Only newline-terminated JSON objects are records. Legacy objects remain unchanged;
an interrupted tail is invalidated before the next append. Reconciliation uses
process identities and existing lock evidence, never timestamps or artifact age.
"""
from __future__ import annotations

import contextvars
import fcntl
import gzip
import json
import os
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import takewhile
from pathlib import Path

from factory import darwin_observer, journal_alarm, platform_identity

CONTEXT_ENV = "FACTORY_LIFECYCLE_CONTEXT"
_CURRENT = contextvars.ContextVar("factory_execution", default=None)
_READ_SESSION = contextvars.ContextVar("factory_journal_reader", default=None)
_UNKNOWN_HOST = str(uuid.uuid4())
_IDENTITY_FIELDS = (
    "dispatcher_run_id", "root_execution_id", "execution_id", "parent_execution_id",
    "ticket", "attempt", "review_round", "stage",
)
# Live journal bound and number of gzip segments kept (events.jsonl.N.gz).
# Defaults; `config.load` applies `[journal] max_mb` / `retention` from .factory.toml.
MAX_BYTES = 64 * 1024 * 1024
RETENTION = 8
PASS_STAGES = ("triage", "dispatch", "watch")
STAGE_SUCCESS_NAME = "stage-success.json"


def _empty_stage_success() -> dict[str, str | None]:
    return dict.fromkeys(PASS_STAGES)


def parse_stage_success(text: str) -> dict[str, str | None]:
    try:
        value = json.loads(text)
        stages = value["stages"]
        if value.get("schema_version") != 1 or set(value) != {"schema_version", "stages"}:
            raise ValueError
        if not isinstance(stages, dict) or set(stages) != set(PASS_STAGES):
            raise ValueError
        for timestamp in stages.values():
            if timestamp is not None:
                if not isinstance(timestamp, str):
                    raise ValueError
                datetime.fromisoformat(timestamp)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid stage-success projection") from exc
    return {stage: stages[stage] for stage in PASS_STAGES}


def last_successful_passes(journal: Path) -> dict[str, str | None]:
    path = Path(journal).with_name(STAGE_SUCCESS_NAME)
    try:
        return parse_stage_success(path.read_text())
    except FileNotFoundError:
        return _empty_stage_success()


def record_stage_success(journal: Path, stage: str) -> None:
    if stage not in PASS_STAGES:
        raise ValueError(f"unknown pass stage: {stage}")
    journal = Path(journal)
    journal.parent.mkdir(parents=True, exist_ok=True)
    target = journal.with_name(STAGE_SUCCESS_NAME)
    temporary = target.with_name(target.name + ".tmp")
    with journal.open("a+b") as handle, _journal_lock(handle, fcntl.LOCK_EX):
        try:
            stages = last_successful_passes(journal)
        except (OSError, ValueError):
            stages = _empty_stage_success()
        stages[stage] = _now()
        try:
            with temporary.open("w") as output:
                json.dump({"schema_version": 1, "stages": stages}, output, separators=(",", ":"))
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _rows(handle, start: int = 0) -> list[dict]:
    return [row for row, _ in _sized_rows(handle, start)]


def _sized_rows(handle, start: int = 0):
    handle.seek(start)
    for line in handle:
        if not line.endswith(b"\n"):
            handle.seek(-len(line), os.SEEK_CUR)
            break
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict):
            yield row, len(line)


def _rotation_threshold(path: Path, handle) -> int:
    checkpoint = path.with_name(path.name + ".rotation")
    stat = os.fstat(handle.fileno())
    try:
        device, inode, retained = json.loads(checkpoint.read_text())
        if not all(type(value) is int and value >= 0 for value in (device, inode, retained)):
            raise ValueError("invalid rotation checkpoint")
    except (OSError, ValueError, TypeError, RecursionError):
        device, inode, retained = None, None, 0
    if (device, inode) != (stat.st_dev, stat.st_ino) or stat.st_size < retained:
        retained = 0
    return max(MAX_BYTES, retained + MAX_BYTES // 2)


def _write(handle, row: dict, *, rotate: bool = True) -> None:
    payload = _dump([row])
    handle.seek(0, os.SEEK_END)
    if handle.tell():
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) != b"\n":
            # Never promote a syntactically complete but uncommitted tail to a record.
            handle.write(b"\x00\n")
    handle.write(payload)
    handle.flush()
    os.fsync(handle.fileno())
    if rotate and handle.tell() > MAX_BYTES:
        path = Path(handle.name)
        if handle.tell() > _rotation_threshold(path, handle):
            _rotate(path, handle)


def _dump(rows: list[dict]) -> bytes:
    return b"".join(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
                    + b"\n" for row in rows)


def _segment(path: Path, n: int) -> Path:
    return path.with_name(f"{path.name}.{n}.gz")


def _segments(path: Path) -> list[int]:
    pattern = re.compile(re.escape(path.name) + r"\.([1-9][0-9]*)\.gz\Z")
    return sorted((int(match[1]) for entry in path.parent.glob(f"{path.name}.*.gz")
                   if (match := pattern.fullmatch(entry.name))), reverse=True)


def _segment_rows(path: Path, segments: list[int] | None = None) -> list[dict]:
    """Archived rows, oldest segment first. Caller holds the live journal flock."""
    rows = []
    for n in _segments(path) if segments is None else segments:
        with gzip.open(_segment(path, n), "rb") as handle:
            rows += _rows(handle)
    return rows


def _replace(target: Path, rows: list[dict]) -> None:
    tmp = target.with_name(target.name + ".tmp")
    with gzip.open(tmp, "wb") as handle:
        handle.write(_dump(rows))
    os.replace(tmp, target)


def _rotate(path: Path, handle) -> None:
    """Roll the live journal into events.jsonl.1.gz under the caller's exclusive flock.

    The live inode is rewritten in place (never renamed), so writers blocked on the
    flock append to the same file afterwards. Lifecycle rows of open executions stay
    live for observe(); everything else is archived. An empty archive batch only updates
    the rotation checkpoint, never renumbers or expires existing segments. Segments past
    RETENTION drop only closed-execution lifecycle rows: their record() rows move into
    the next-oldest segment.
    """
    rows = _rows(handle)
    closed = {row.get("execution_id") for row in rows
              if row.get("event") == "lifecycle" and row.get("kind") == "exit"}
    live = [row for row in rows if row.get("event") == "lifecycle" and row.get("execution_id") not in closed]
    archived = [row for row in rows if not (row.get("event") == "lifecycle" and row.get("execution_id") not in closed)]
    if not archived:
        _rotation_checkpoint(path, handle)
        return
    for n in _segments(path):
        os.replace(_segment(path, n), _segment(path, n + 1))
    _replace(_segment(path, 1), archived)
    expired = [n for n in _segments(path) if n > RETENTION]
    carried = []
    for n in expired:
        with gzip.open(_segment(path, n), "rb") as old:
            carried.extend(row for row in _rows(old) if row.get("event") != "lifecycle")
    if carried:
        keeper = _segment(path, RETENTION)
        kept = []
        if keeper.exists():
            with gzip.open(keeper, "rb") as old:
                kept = _rows(old)
        _replace(keeper, carried + kept)
    for n in expired:
        _segment(path, n).unlink()
    handle.seek(0)
    handle.truncate()
    handle.write(_dump(live))
    handle.flush()
    os.fsync(handle.fileno())
    _rotation_checkpoint(path, handle)


def _rotation_checkpoint(path: Path, handle) -> None:
    """Retry only after another budget of bytes, even across writer processes."""
    stat = os.fstat(handle.fileno())
    checkpoint = path.with_name(path.name + ".rotation")
    temporary = checkpoint.with_name(checkpoint.name + ".tmp")
    try:
        temporary.write_text(json.dumps([stat.st_dev, stat.st_ino, stat.st_size]))
        os.replace(temporary, checkpoint)
    except OSError:
        # The journal is already durable; its rotation hint is best effort.
        pass


@contextmanager
def _journal_lock(handle, operation):
    with journal_alarm.watch_lock(handle.name) as watch:
        fcntl.flock(handle, operation)
        try:
            watch.acquired()
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def append(path: Path, row: dict) -> None:
    """Append a legacy or versioned row without interleaving concurrent writers."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle, _journal_lock(handle, fcntl.LOCK_EX):
        _write(handle, row)


class _JournalReader:
    """A pass-local cursor; only committed append tails are decoded again."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None
        self.rows = []
        self.segments = None
        self.archives = {}

    def read(self) -> list[dict]:
        if self.handle is None:
            try:
                self.handle = self.path.open("rb")
            except FileNotFoundError:
                return []
        handle = self.handle
        with _journal_lock(handle, fcntl.LOCK_SH):
            segments = []
            for n in _segments(self.path):
                path = _segment(self.path, n)
                stat = path.stat()
                segments.append((path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)))
            # Rotation rewrites the live inode. Rebuild the ordered view, reusing
            # immutable gzip contents even when rotation renumbers their paths.
            signature = tuple(key for _, key in segments)
            size = handle.seek(0, os.SEEK_END)  # Discard buffered bytes before observing writers.
            if signature != self.segments or size < self.offset:
                archives = {}
                rows = []
                for path, key in segments:
                    if key in self.archives:
                        archived = self.archives[key]
                    else:
                        with gzip.open(path, "rb") as archive:
                            archived = _rows(archive)
                    archives[key] = archived
                    rows.extend(archived)
                self.archives = archives
                self.rows = rows
                self.offset = 0
                self.segments = signature
            self.rows.extend(_rows(handle, start=self.offset))
            self.offset = handle.tell()
            return self.rows.copy()  # Preserve read_events' independent snapshot for each caller.


@contextmanager
def journal_read_session(path: Path):
    """Reuse history within a synchronous pass, refreshing tails under each read's flock.

    Unlike journal_snapshot, no journal lock is held across caller actions.
    Missing journals remain missing; sessions open lazily and never escape the pass.
    """
    path = Path(path)
    current = _READ_SESSION.get()
    if current is not None and current.path == path:
        yield
        return
    reader = _JournalReader(path)
    token = _READ_SESSION.set(reader)
    try:
        yield
    finally:
        _READ_SESSION.reset(token)
        if reader.handle is not None:
            reader.handle.close()


def read_events(path: Path) -> list[dict]:
    """Read committed JSON objects from gzip segments and the live journal, oldest first."""
    reader = _READ_SESSION.get()
    if reader is not None and reader.path == Path(path):
        return reader.read()
    try:
        with Path(path).open("rb") as handle, _journal_lock(handle, fcntl.LOCK_SH):
            return _segment_rows(Path(path)) + _rows(handle)
    except FileNotFoundError:
        return []


def _segment_identity(path: Path, n: int) -> tuple[int, int]:
    stat = _segment(path, n).stat()
    return stat.st_ino, stat.st_mtime_ns


def journal_mark(path: Path) -> tuple[int, tuple[int, int] | None]:
    """The journal's current end, for `rows_since`: its size and newest archived segment."""
    path = Path(path)
    try:
        with path.open("rb") as handle, _journal_lock(handle, fcntl.LOCK_SH):
            return (os.fstat(handle.fileno()).st_size,
                    _segment_identity(path, 1) if _segment(path, 1).exists() else None)
    except FileNotFoundError:
        return 0, None


def rows_since(path: Path, mark: tuple[int, tuple[int, int] | None]) -> list[dict]:
    """Every row appended since `mark`, including those rotation archived meanwhile. After a
    rotation the result also holds older rows: the caller must tell them apart."""
    path = Path(path)
    size, newest = mark
    try:
        with path.open("rb") as handle, _journal_lock(handle, fcntl.LOCK_SH):
            rotated = list(takewhile(lambda n: _segment_identity(path, n) != newest, reversed(_segments(path))))
            return _segment_rows(path, rotated[::-1]) + _rows(handle, start=0 if rotated else size)
    except FileNotFoundError:
        return []


@contextmanager
def journal_snapshot(
    path: Path, *, rows: list[dict] | None = None, handle=None, create: bool = True,
):
    """Hold one coherent, committed journal view across related projections."""
    if (rows is None) != (handle is None):
        raise ValueError("rows and handle must be supplied together")
    if rows is not None:
        yield rows, handle
        return
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        owned = path.open("a+b" if create else "r+b")
    except FileNotFoundError:
        if create:
            raise
        yield [], None
        return
    with owned, _journal_lock(owned, fcntl.LOCK_EX):
        yield _segment_rows(path) + _rows(owned), owned



def _boot_id() -> str | None:
    if platform_identity.darwin():
        return platform_identity.boot_id()
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _process(pid: int) -> dict:
    """Read Linux identity; /proc stat starttime is field 22, not process age."""
    if platform_identity.darwin():
        return platform_identity.process(pid)
    directory = Path("/proc") / str(pid)
    text = (directory / "stat").read_text()
    fields = text[text.rfind(")") + 2:].split()
    return {
        "pid": pid, "boot_id": _boot_id(), "start_ticks": int(fields[19]),
        "pid_namespace": os.readlink(directory / "ns/pid"),
        "uid": directory.stat().st_uid, "state": fields[0], "ppid": int(fields[1]),
    }


def _identity(pid: int) -> dict:
    try:
        return _process(pid)
    except (OSError, ValueError, IndexError):
        return {"pid": pid, "boot_id": _boot_id(), "start_ticks": None,
                "pid_namespace": None, "uid": None, "state": None, "ppid": None}


def _process_state(identity: dict | None) -> str:
    if platform_identity.darwin():
        return platform_identity.process_state(identity)
    if not isinstance(identity, dict):
        return "unknown"
    if (type(identity.get("pid")) is not int or identity["pid"] <= 0
            or type(identity.get("start_ticks")) is not int or identity["start_ticks"] < 0
            or not isinstance(identity.get("boot_id"), str) or not identity["boot_id"]
            or not isinstance(identity.get("pid_namespace"), str) or not identity["pid_namespace"]):
        return "unknown"
    boot = _boot_id()
    if boot is None:
        return "unknown"
    if boot != identity["boot_id"]:
        return "dead"
    try:
        if os.readlink("/proc/self/ns/pid") != identity["pid_namespace"]:
            return "unknown"
        process = _process(identity["pid"])
    except FileNotFoundError:
        # A readable proc mount in our recorded PID namespace makes absence meaningful.
        try:
            mounts = Path("/proc/mounts").read_text()
            if any("hidepid=" in line and "hidepid=0" not in line for line in mounts.splitlines() if " /proc " in line):
                return "unknown"
            _process(os.getpid())
        except (OSError, ValueError, IndexError):
            return "unknown"
        return "dead"
    except (OSError, ValueError, IndexError, TypeError):
        return "unknown"
    if process["boot_id"] != identity["boot_id"]:
        return "unknown"  # The boot changed during observation.
    if process["start_ticks"] != identity["start_ticks"] or process["state"] in {"Z", "X"}:
        return "dead"
    return "alive"


def process_is_alive(identity: dict) -> bool:
    """True only when the recorded process identity still resolves to a live process."""
    return _process_state(identity) == "alive"


def unreaped_gate_children(path: Path, mark: tuple, execution_id: str) -> list[dict]:
    """Registered gate children below this launch that did not record a reap."""
    descendants = set()
    children = {}
    for row in rows_since(path, mark):
        if row.get("event") != "lifecycle":
            continue
        current, parent = row["execution_id"], row["parent_execution_id"]
        if row["kind"] == "enter" and (
            parent in descendants or (parent == execution_id and row["stage"] == "gate")
        ):
            descendants.add(current)
        if current in descendants and row["kind"] in {"child_start", "child_exit"}:
            child = row["child_process"]
            key = current, child["pid"]
            if row["kind"] == "child_start":
                children[key] = child
            else:
                children.pop(key, None)
    return list(children.values())


def _lock(path: str | Path) -> dict:
    path = Path(path).absolute()
    try:
        stat = path.stat()
        return {"path": str(path), "device": stat.st_dev, "inode": stat.st_ino}
    except OSError:
        return {"path": str(path), "device": None, "inode": None}


def _lock_state(lock: dict) -> str:
    if lock.get("device") is None or lock.get("inode") is None:
        return "unknown"
    try:
        with Path(lock["path"]).open("rb") as handle:
            stat = os.fstat(handle.fileno())
            if (stat.st_dev, stat.st_ino) != (lock["device"], lock["inode"]):
                return "unknown"  # The old inode could still be locked after unlink.
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "held"
            fcntl.flock(handle, fcntl.LOCK_UN)
            return "free"
    except (OSError, KeyError, TypeError):
        return "unknown"


def _host_id() -> str | None:
    if platform_identity.darwin():
        return platform_identity.host_id()
    try:
        machine = Path("/etc/machine-id").read_text().strip()
    except OSError:
        machine = ""
    # Without a machine ID, identity is deliberately limited to this boot.
    value = machine or _boot_id()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "factory:host:" + value)) if value else None


def _resource_id(host: str, repository: str | None, path: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "factory:resource:" + json.dumps([host, repository, path])))


def _resource(journal: Path, path: str | Path, scope: str) -> dict:
    if scope not in {"repository", "host"}:
        raise ValueError("resource scope must be repository or host")
    canonical = str(Path(path).resolve())
    repository = str(Path(journal).resolve().parent) if scope == "repository" else None
    host = _host_id() or _UNKNOWN_HOST
    return {"id": _resource_id(host, repository, canonical), "scope": scope,
            "host_id": host, "repository": repository, "lock": _lock(canonical)}


def _flock_holders(lock: dict, lines) -> list[int]:
    holders = set()
    for line in lines:
        fields = line.removeprefix("lock:").split()
        if len(fields) != 8 or fields[1] != "FLOCK":
            continue  # Blocked lines have "->" here; POSIX locks are not our flock.
        major, minor, inode = fields[5].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == (
                os.major(lock["device"]), os.minor(lock["device"]), lock["inode"]):
            holders.add(int(fields[4]))
    return sorted(holders)


def _lock_holders(lock: dict) -> list[int] | None:
    """Kernel FLOCK owners, not waiters; None means attribution unavailable."""
    if lock["device"] is None or lock["inode"] is None:
        return None
    if platform_identity.darwin():
        return platform_identity.lock_holders(lock)
    try:
        holders = _flock_holders(lock, Path("/proc/locks").read_text().splitlines())
    except (OSError, ValueError):
        return None
    if holders:
        return holders
    # /proc/locks resumes by list position between seq_file pages. Unrelated
    # unlocks can move a stable holder behind that cursor. Per-fd records do not
    # traverse the global table; consult them once, not by retrying that table.
    holders = set()
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            for descriptor in (process / "fdinfo").iterdir():
                try:
                    holders.update(_flock_holders(lock, descriptor.read_text().splitlines()))
                except (OSError, ValueError):
                    continue  # A descriptor can close or be reused while inspecting it.
        except OSError:
            continue  # An exiting or inaccessible process has no readable fd evidence.
    return sorted(holders)


def _owner(event: dict) -> dict:
    return {**{key: event[key] for key in _IDENTITY_FIELDS}, "process": event["process"],
            "acquisition_id": event["acquisition_id"], "acquired_at": event["at"]}


def _inherited() -> dict:
    try:
        value = json.loads(os.environ.get(CONTEXT_ENV, "null"))
        if isinstance(value, dict) and value.get("schema_version") == 1 and isinstance(value.get("path"), str):
            return value
    except (ValueError, TypeError):
        pass
    return {}


def current():
    return _CURRENT.get()


class Execution:
    def __init__(self, path: Path, stage: str, *, ticket=None, attempt=None,
                 review_round=None, dispatcher=False, lock=None, lazy=False):
        parent = current()
        inherited = parent._context() if parent is not None else _inherited()
        self.path = Path(inherited.get("path", path)).absolute()
        self.execution_id = str(uuid.uuid4())
        self.dispatcher_run_id = str(uuid.uuid4()) if dispatcher else inherited.get("dispatcher_run_id")
        self.parent_execution_id = inherited.get("parent_execution_id")
        self.root_execution_id = inherited.get("root_execution_id") or self.execution_id
        self.ticket = inherited.get("ticket") if ticket is None else ticket
        self.attempt = inherited.get("attempt") if attempt is None else attempt
        self.review_round = inherited.get("review_round") if review_round is None else review_round
        self.stage = stage
        self.outcome = "completed"
        self.reason = None
        self.error = None
        self.process = _identity(os.getpid())
        self.locks = list(inherited.get("locks", []))
        if lock is not None:
            self.locks.append(_lock(lock))
        self.execution_ids = list(inherited.get("execution_ids", [])) + [self.execution_id]
        self._sequence = 0
        self._terminal = False
        self._handoffs = []
        self._children = {}
        self._resources = {}
        self._wait = None
        self._parent = parent
        # Lazy scopes buffer rows until something happens (wait, audit row, non-completed
        # outcome, commit()); an uneventful exit drops the buffer instead of journaling it.
        self._buffer = [] if lazy else None

    def _context(self) -> dict:
        return {
            "schema_version": 1, "path": str(self.path),
            "dispatcher_run_id": self.dispatcher_run_id,
            "root_execution_id": self.root_execution_id,
            "parent_execution_id": self.execution_id,
            "ticket": self.ticket, "attempt": self.attempt, "review_round": self.review_round,
            "execution_ids": self.execution_ids, "locks": self.locks,
        }

    def emit(self, kind: str, **fields) -> dict:
        if kind == "exit" and self.error is not None:
            fields["error"] = self.error
        if kind == "lock_acquired":
            self.locks.append(_lock(fields["lock"]))
        elif kind == "lock_released":
            path = str(Path(fields["lock"]).absolute())
            self.locks = [lock for lock in self.locks if lock["path"] != path]
        if kind == "exit" and self._children:
            fields["evidence"] = {
                "children": [{"process": child, "state": _process_state(child)}
                             for child in self._children.values()],
            }
            if self.outcome == "completed":
                self.outcome = "unknown"
                self.reason = "scope exited before its registered children were reaped"
        row = {
            **fields, **{key: getattr(self, key) for key in _IDENTITY_FIELDS},
            "event": "lifecycle", "schema_version": 1, "event_id": str(uuid.uuid4()),
            "kind": kind, "at": _now(), "outcome": self.outcome if kind == "exit" else None,
            "reason": self.reason if kind == "exit" else None,
            "process": self.process, "locks": list(self.locks),
        }
        if self._terminal:
            raise RuntimeError("execution already has a terminal lifecycle event")
        row["sequence"] = self._sequence + 1
        self._sequence = row["sequence"]
        self._terminal = kind == "exit"
        if self._buffer is not None:
            if kind != "exit":
                self._buffer.append(row)
                return row
            if self.outcome == "completed":
                self._buffer = None  # uneventful lazy scope: no trail
                return row
        self.commit()  # a written row needs its (lazy) ancestors' trail on disk first
        self._append([row])
        return row

    def commit(self) -> None:
        """Persist a lazy scope's buffered rows (ancestors first); later rows write through."""
        if self._parent is not None:
            self._parent.commit()
        rows, self._buffer = self._buffer, None
        if rows:
            self._append(rows)

    def _append(self, rows: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b") as handle, _journal_lock(handle, fcntl.LOCK_EX):
            for row in rows:
                _write(handle, row)

    def wait(self, reason: str, *, mode="blocking", resource=None, **details) -> dict:
        """Record an observed wait, separately from execution stage and outcome."""
        value = {"reason": reason, "mode": mode, "resource": resource, "details": details}
        if not _valid_wait(value):
            raise ValueError("invalid lifecycle wait")
        row = self.emit("wait", wait=value)
        self._wait = row["event_id"]
        self.commit()
        return row

    def wait_end(self) -> dict | None:
        if self._wait is None:
            return None
        row = self.emit("wait_end", wait_event_id=self._wait)
        self._wait = None
        return row

    def resource(self, kind: str, path: str | Path, *, scope: str, blocking=False) -> dict:
        """Observe existing flock operations; this method never acquires their lock."""
        if kind not in {"requested", "acquired", "released"} or type(blocking) is not bool:
            raise ValueError("invalid resource operation")
        resource = _resource(self.path, path, scope)
        acquisition = self._resources.get(resource["id"])
        if kind == "acquired":
            acquisition = {"resource": resource, "acquisition_id": str(uuid.uuid4())}
            self._resources[resource["id"]] = acquisition
        elif kind == "released" and acquisition:
            resource = acquisition["resource"]
            self._resources.pop(resource["id"])
        fields = {
            "resource": resource, "blocking": blocking,
            "acquisition_id": acquisition["acquisition_id"] if acquisition and kind != "requested" else None,
        }
        if kind != "requested":
            fields["lock"] = resource["lock"]["path"]
        return self.emit({"requested": "resource_requested", "acquired": "lock_acquired",
                          "released": "lock_released"}[kind], **fields)

    def env(self) -> dict[str, str]:
        """Persist launch intent before handing context to Popen; return a full env."""
        handoff_id = str(uuid.uuid4())
        self.emit("handoff", handoff_id=handoff_id)
        self._handoffs.append(handoff_id)
        context = {**self._context(), "handoff_id": handoff_id}
        return {**os.environ, CONTEXT_ENV: json.dumps(context, separators=(",", ":"))}

    def child(self, pid: int) -> None:
        identity = _identity(pid)
        handoff_id = self._handoffs.pop() if self._handoffs else None
        self._children[pid] = identity
        self.emit("child_start", child_process=identity, handoff_id=handoff_id)

    def child_done(self, pid: int) -> None:
        identity = self._children.pop(pid, {
            "pid": pid, "boot_id": None, "start_ticks": None,
            "pid_namespace": None, "uid": None, "state": None, "ppid": None,
        })
        self.emit("child_exit", child_process=identity)


@contextmanager
def scope(path: Path, stage: str, *, ticket=None, attempt=None, review_round=None,
          dispatcher=False, lock=None, lazy=False, **enter):
    execution = Execution(path, stage, ticket=ticket, attempt=attempt, review_round=review_round,
                          dispatcher=dispatcher, lock=lock, lazy=lazy)
    execution.emit("enter", **enter)
    token = _CURRENT.set(execution)
    try:
        yield execution
    except BaseException as error:
        if isinstance(error, (FileNotFoundError, PermissionError)):
            execution.outcome = "mechanism_failure"
            execution.reason = f"{type(error).__name__}: {error}"
        elif execution.outcome == "completed":
            execution.outcome = "unknown"
            execution.reason = f"{type(error).__name__}: {error}"
        try:
            execution.emit("exit")
        except Exception:  # noqa: BLE001, S110 — preserve the caller's original exception
            # Recording failure must not replace the caller's original exception.
            pass
        raise
    else:
        execution.emit("exit")
    finally:
        _CURRENT.reset(token)


def _valid_process(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict) or type(value.get("pid")) is not int or value["pid"] <= 0:
        return False
    return (all(key in value and (value[key] is None or isinstance(value[key], str))
                for key in ("boot_id", "pid_namespace", "state"))
            and all(key in value and (value[key] is None or type(value[key]) is int)
                    for key in ("start_ticks", "uid", "ppid")))


def _valid_lock(value) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("path"), str) and bool(value["path"])
            and all(key in value and (value[key] is None or type(value[key]) is int and value[key] >= 0)
                    for key in ("device", "inode")))


def _valid_resource(value) -> bool:
    return (isinstance(value, dict)
            and all(isinstance(value.get(key), str) and bool(value[key]) for key in ("id", "host_id"))
            and isinstance(value.get("scope"), str) and value["scope"] in {"repository", "host"}
            and (isinstance(value.get("repository"), str) and bool(value["repository"])
                 if value.get("scope") == "repository" else value.get("repository") is None)
            and _valid_lock(value.get("lock"))
            and value["id"] == _resource_id(value["host_id"], value.get("repository"), value["lock"]["path"]))


def _valid_wait(value) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("reason"), str) and bool(value["reason"])
            and isinstance(value.get("mode"), str)
            and value["mode"] in {"blocking", "retry_next_pass", "eligibility", "admission"}
            and "resource" in value and (value["resource"] is None or _valid_resource(value["resource"]))
            and isinstance(value.get("details"), dict))


def _lifecycle(row: dict) -> bool:
    required = {*_IDENTITY_FIELDS, "event", "schema_version", "event_id", "sequence",
                "kind", "at", "outcome", "reason", "process", "locks"}
    return (required <= row.keys()
            and row["event"] == "lifecycle" and type(row["schema_version"]) is int
            and row["schema_version"] == 1
            and all(isinstance(row[key], str) and bool(row[key])
                    for key in ("execution_id", "root_execution_id", "event_id", "stage", "kind", "at"))
            and type(row["sequence"]) is int and row["sequence"] > 0
            and all(row[key] is None or isinstance(row[key], str)
                    for key in ("dispatcher_run_id", "parent_execution_id", "outcome", "reason"))
            and all(row[key] is None or type(row[key]) is int
                    for key in ("ticket", "attempt", "review_round"))
            and _valid_process(row["process"])
            and isinstance(row["locks"], list)
            and all(isinstance(lock, dict) and isinstance(lock.get("path"), str)
                    and all(key in lock and (lock[key] is None or type(lock[key]) is int)
                            for key in ("device", "inode")) for lock in row["locks"])
            and ("child_process" not in row or
                 (isinstance(row["child_process"], dict) and _valid_process(row["child_process"])))
            and (row.get("handoff_id") is None or isinstance(row.get("handoff_id"), str))
            and ("resource" not in row or _valid_resource(row["resource"]))
            and (row["kind"] != "wait" or _valid_wait(row.get("wait")))
            and (row["kind"] != "wait_end" or isinstance(row.get("wait_event_id"), str))
            and (row["kind"] != "resource_requested" or
                 ("resource" in row and type(row.get("blocking")) is bool and row.get("acquisition_id") is None))
            and (row["kind"] not in {"lock_acquired", "lock_released"} or "resource" not in row or
                 (isinstance(row.get("lock"), str) and row["lock"] == row["resource"]["lock"]["path"]
                  and type(row.get("blocking")) is bool
                  and (isinstance(row.get("acquisition_id"), str) and bool(row["acquisition_id"])
                       or row["kind"] == "lock_released" and row.get("acquisition_id") is None))))


def _open_children(events: list[dict]) -> list[dict]:
    children = {}
    for event in events:
        child = event.get("child_process")
        if event["kind"] == "child_start" and isinstance(child, dict):
            children[child.get("pid")] = child
        elif event["kind"] == "child_exit":
            children.pop((child or {}).get("pid"), None)
    return [child for child in children.values() if isinstance(child, dict)]


def _descendants(executions: list[dict], recorded: dict | None = None) -> dict[str, dict]:
    """Find tagged/reparented children and ordinary live ancestry in one proc scan.

    Darwin membership is a context tag or a start-validated ancestor chain.
    Recorded children supplement that only when their context read is unknown.
    Same-uid processes that are neither tagged nor on that chain are ignored.
    """
    found = {entry["execution_id"]: {"processes": [], "complete": True} for entry in executions}
    if not executions:
        return found
    recorded = recorded or {}
    uids = {(entry.get("process") or {}).get("uid") for entry in executions}
    origins = []
    for entry in executions:
        process = entry.get("process") or {}
        origins.append({
            "execution_id": entry.get("execution_id"),
            "boot_id": process.get("boot_id"),
            "pid": process.get("pid"),
            "start_ticks": process.get("start_ticks"),
            "uid": process.get("uid"),
        })
    for entry in executions:
        if type((entry.get("process") or {}).get("uid")) is not int:
            found[entry["execution_id"]]["complete"] = False
    processes = {}
    contexts = {}
    unknown_context: set[int] = set()
    # Linux: enumerate /proc and extract CONTEXT_ENV from environ for tagged causality.
    if not platform_identity.darwin():
        try:
            directories = list(Path("/proc").iterdir())
        except OSError:
            for evidence in found.values():
                evidence["complete"] = False
            return found
        for directory in directories:
            if not directory.name.isdecimal():
                continue
            try:
                if directory.stat().st_uid not in uids:
                    continue
                process = _process(int(directory.name))
                if process["state"] in {"Z", "X"}:
                    continue
                processes[process["pid"]] = process
                data = (directory / "environ").read_bytes()
                prefix = CONTEXT_ENV.encode() + b"="
                for item in data.split(b"\x00"):
                    if item.startswith(prefix):
                        try:
                            context = json.loads(item[len(prefix):])
                            if isinstance(context, dict):
                                contexts[process["pid"]] = context
                        except (ValueError, UnicodeError, RecursionError):
                            pass
                        break
            except FileNotFoundError:
                continue  # A process disappearing during enumeration cannot still be live.
            except (OSError, ValueError, IndexError):
                for entry in executions:
                    found[entry["execution_id"]]["complete"] = False
    else:
        processes, contexts, unknown_context, complete = darwin_observer.scan(
            CONTEXT_ENV, uids, origins)
        if not complete:
            for evidence in found.values():
                evidence["complete"] = False
    for entry in executions:
        execution_id = entry["execution_id"]
        owner = entry.get("process") or {}
        included = []
        for pid, process in processes.items():
            if type(process.get("start_ticks")) is not int:
                found[execution_id]["complete"] = False
                continue
            context = contexts.get(pid, {})
            tagged = (context.get("schema_version") == 1
                      and isinstance(context.get("execution_ids"), list)
                      and execution_id in context.get("execution_ids", []))
            cursor = process
            seen = set()
            descendant = False
            while cursor is not None and cursor["pid"] not in seen and type(cursor.get("start_ticks")) is int:
                seen.add(cursor["pid"])
                if (cursor["pid"] == owner.get("pid")
                        and cursor["start_ticks"] == owner.get("start_ticks")
                        and cursor["boot_id"] == owner.get("boot_id")):
                    descendant = pid != owner["pid"]
                    break
                cursor = processes.get(cursor["ppid"])
            if tagged or descendant:
                included.append(process)
        for child in recorded.get(execution_id, []):
            pid = child.get("pid")
            process = processes.get(pid)
            if (process is None or pid not in unknown_context or process in included
                    or process.get("start_ticks") != child.get("start_ticks")
                    or process.get("boot_id") != child.get("boot_id")
                    or type(process.get("start_ticks")) is not int
                    or process.get("state") in {"Z", "X"}):
                continue
            included.append(process)
        found[execution_id]["processes"].extend(included)
    return found


def _evidence(events: list[dict], descendants: dict) -> tuple[str, dict]:
    entry = events[0]
    process_state = _process_state(entry.get("process"))
    boot = _boot_id()
    origin_boot = (entry.get("process") or {}).get("boot_id")
    rebooted = bool(boot and origin_boot and boot != origin_boot and process_state == "dead")
    children = {}
    handoffs = set()
    for event in events:
        if event["kind"] == "handoff":
            handoffs.add(event.get("handoff_id"))
        elif event["kind"] == "child_start":
            child = event.get("child_process", {})
            children[child.get("pid")] = child
            handoffs.discard(event.get("handoff_id"))
        elif event["kind"] == "child_exit":
            children.pop(event.get("child_process", {}).get("pid"), None)
    child_states = [{"process": child, "state": _process_state(child)} for child in children.values()]
    locks = [{**lock, "state": _lock_state(lock)} for lock in events[-1].get("locks", [])]
    evidence = {"process": process_state, "children": child_states, "locks": locks,
                "descendants": descendants["processes"], "scan_complete": descendants["complete"],
                "descendant_absence_proven": rebooted or not descendants.get("launched", False),
                "pending_handoffs": sorted(value for value in handoffs if isinstance(value, str))}
    if rebooted:
        return "interrupted", evidence
    if process_state == "alive" or any(child["state"] == "alive" for child in child_states) or descendants["processes"]:
        return "active", evidence
    if (process_state == "unknown" or any(child["state"] == "unknown" for child in child_states)
            or any(lock["state"] != "free" for lock in locks)
            or not descendants["complete"] or handoffs or descendants.get("launched", False)):
        return "unknown", evidence
    return "interrupted", evidence


def observe(path: Path, *, rows: list[dict] | None = None, handle=None) -> list[dict]:
    """Project independent executions and persist each proven interruption once.

    Ordinary product outcomes (check failure, revision, escalation) are completed
    mechanisms, not runtime failures. Only mechanism_failure yields failed.
    """
    with journal_snapshot(path, rows=rows, handle=handle, create=False) as snapshot:
        rows, handle = snapshot
        groups = {}
        for row in rows:
            if _lifecycle(row):
                groups.setdefault(row["execution_id"], []).append(row)
        groups = {key: sorted(events, key=lambda row: row["sequence"])
                  for key, events in groups.items() if any(event["kind"] == "enter" for event in events)}
        open_groups = [events for events in groups.values() if not any(event["kind"] == "exit" for event in events)]
        # A nested stage's launch also makes its open ancestors responsible for descendants.
        launched_ids = set()
        for execution_id, events in groups.items():
            if not any(event["kind"] in {"handoff", "child_start"} for event in events):
                continue
            cursor = execution_id
            while cursor in groups and cursor not in launched_ids:
                launched_ids.add(cursor)
                cursor = groups[cursor][0].get("parent_execution_id")
        launched = [events[0] for events in open_groups if events[0]["execution_id"] in launched_ids]
        descendants = {events[0]["execution_id"]: {"processes": [], "complete": True}
                       for events in open_groups}
        recorded = {events[0]["execution_id"]: _open_children(events) for events in open_groups}
        descendants.update(_descendants(launched, recorded))
        for execution_id in launched_ids:
            if execution_id in descendants:
                # Reparented children may exec with a scrubbed environment; a proc scan
                # proves visible survivors, not the absence of every possible descendant.
                descendants[execution_id]["launched"] = True
        result = []
        reconciled = set()
        for execution_id, events in groups.items():
            entry = next(event for event in events if event["kind"] == "enter")
            terminal = next((event for event in events if event["kind"] == "exit"), None)
            evidence = None
            if terminal is None:
                state, evidence = _evidence(events, descendants[execution_id])
                if state == "interrupted":
                    terminal = {
                        **{key: events[-1].get(key) for key in _IDENTITY_FIELDS},
                        "event": "lifecycle", "schema_version": 1,
                        "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"factory:interrupted:{execution_id}")),
                        "sequence": events[-1]["sequence"] + 1, "kind": "exit", "at": _now(),
                        "outcome": "interrupted", "reason": "recorded execution ended according to process and lock evidence",
                        "process": entry.get("process"), "locks": events[-1].get("locks", []),
                        "reconciled": True, "observer_process": _identity(os.getpid()), "evidence": evidence,
                    }
                    _write(handle, terminal, rotate=False)
                    reconciled.add(execution_id)
                    rows.append(terminal)
                    events.append(terminal)
            if terminal is not None:
                outcome = terminal.get("outcome")
                state = {"interrupted": "interrupted", "mechanism_failure": "failed", "unknown": "unknown", None: "unknown"}.get(outcome, "completed")
                evidence = terminal.get("evidence", evidence)
            pending_wait = None
            if terminal is None and state == "active" and evidence["process"] == "alive":
                for event in events:
                    if event["kind"] == "wait":
                        pending_wait = {**event["wait"], "event_id": event["event_id"], "at": event["at"]}
                    elif (event["kind"] == "wait_end" and pending_wait is not None
                          and event["wait_event_id"] == pending_wait["event_id"]):
                        pending_wait = None
            result.append({
                **{key: events[-1].get(key) for key in _IDENTITY_FIELDS},
                "state": state, "entered_at": entry.get("at"),
                "ended_at": terminal.get("at") if terminal else None,
                "outcome": terminal.get("outcome") if terminal else None,
                "reason": terminal.get("reason") if terminal else None,
                "wait": pending_wait,
                "events": events, "evidence": evidence,
            })
        # Archive newly closed histories together, consuming at most one segment.
        if reconciled:
            path = Path(handle.name)
            if handle.tell() > _rotation_threshold(path, handle) or sum(
                size for row, size in _sized_rows(handle)
                if row.get("event") == "lifecycle"
                and isinstance(execution_id := row.get("execution_id"), str)
                and execution_id in reconciled
            ) >= MAX_BYTES // 2:
                _rotate(path, handle)
        return result


def _observation_row(path: Path, stage: str, key: str, previous: dict | None, at: str, **fields) -> dict:
    """Observation scopes have no enter/exit and never manufacture stage occupancy."""
    execution_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"factory:{stage}:{Path(path).resolve()}:{key}"))
    return {
        **dict.fromkeys(_IDENTITY_FIELDS), **fields,
        "execution_id": execution_id, "root_execution_id": execution_id, "stage": stage,
        "event": "lifecycle", "schema_version": 1, "event_id": str(uuid.uuid4()),
        "sequence": previous["sequence"] + 1 if previous else 1,
        "kind": stage.replace("-", "_"), "at": at, "outcome": None, "reason": None,
        "process": _identity(os.getpid()), "locks": [], "reconciled": True,
    }


def resources(path: Path, paths=(), *, rows: list[dict] | None = None, handle=None) -> list[dict]:
    """Reconcile resources under the existing journal lock, never infer an owner.

    `paths` contains (lock path, repository|host scope) pairs, so an external
    holder is observable even if no Factory acquisition has ever been recorded.
    Observation at is when a change was seen, not an inferred unlock/death time.
    """
    path = Path(path)
    supplied = [_resource(path, lock, scope) for lock, scope in paths]
    if rows is None and not path.exists() and not supplied:
        return []
    with journal_snapshot(path, rows=rows, handle=handle) as snapshot:
        rows, handle = snapshot
        journal_rows = rows
        rows = [row for row in rows if _lifecycle(row)]
        descriptors = {}
        acquisitions = {}
        requests = {}
        observations = {}
        terminal = {row["execution_id"] for row in rows if row["kind"] == "exit"}
        entered = {row["execution_id"] for row in rows if row["kind"] == "enter"}
        for row in rows:
            resource = row.get("resource")
            if resource is None:
                continue
            key = resource["id"]
            descriptors[key] = resource
            if row["kind"] == "resource_observation":
                observations[key] = row
                continue
            execution = row["execution_id"]
            if execution not in entered:
                continue
            if row["kind"] == "resource_requested":
                requests[(key, execution)] = row
            elif row["kind"] == "lock_acquired":
                acquisitions[(key, row["acquisition_id"])] = row
                requests.pop((key, execution), None)
            elif row["kind"] == "lock_released":
                acquisition = acquisitions.get((key, row["acquisition_id"]))
                if acquisition and acquisition["execution_id"] == execution:
                    acquisitions.pop((key, row["acquisition_id"]))
                requests.pop((key, execution), None)
        descriptors.update((value["id"], value) for value in supplied)
        result = []
        host = _host_id()
        for key, descriptor in descriptors.items():
            local = descriptor["host_id"] == host
            resource = {**descriptor, "lock": _lock(descriptor["lock"]["path"])} if local else descriptor
            lock_state = _lock_state(resource["lock"]) if local else "unknown"
            holders = _lock_holders(resource["lock"]) if local and lock_state == "held" else None
            owner = None
            # Reduce matching acquisition/release facts; journal append order is
            # not a causal order across executions. Kernel attribution is required.
            candidates = []
            for (resource_id, _), event in acquisitions.items():
                if (resource_id != key or lock_state != "held" or holders is None
                        or event["execution_id"] in terminal):
                    continue
                recorded = event["resource"]["lock"]
                identity = event["process"]
                if (isinstance(identity, dict) and holders == [identity["pid"]]
                        and recorded["device"] is not None and recorded["inode"] is not None
                        and (recorded["device"], recorded["inode"]) ==
                            (resource["lock"]["device"], resource["lock"]["inode"])
                        and _process_state(identity) == "alive"):
                    candidates.append(event)
            if len(candidates) == 1:
                owner = _owner(candidates[0])
            pending = [
                {**{field: event[field] for field in _IDENTITY_FIELDS},
                 "process": event["process"], "event_id": event["event_id"],
                 "requested_at": event["at"], "blocking": event["blocking"]}
                for (resource_id, execution), event in requests.items()
                if resource_id == key and execution not in terminal and _process_state(event["process"]) == "alive"
            ]
            state = {
                "resource": resource, "state": lock_state,
                "ownership": "confirmed" if owner else "none" if lock_state == "free" else "unknown",
                "owner": owner, "requests": pending,
                "evidence": {"lock_state": lock_state, "attribution": (
                    "lsof" if platform_identity.darwin() else "proc_locks") if holders is not None else "unavailable",
                             "holder_pids": holders},
            }
            previous = observations.get(key)
            observed_at = _now()
            if previous is None or any(previous.get(field) != value for field, value in state.items()):
                previous = _observation_row(path, "resource-observation", key, previous, observed_at, **state)
                _write(handle, previous)
                journal_rows.append(previous)
            result.append({**state, "event_id": previous["event_id"], "at": previous["at"],
                           "observed_at": observed_at})
        return result


def observe_schedule(path: Path, *, next_at: str | None, timer_active: bool | None,
                     service_active: bool | None, observed_at: str,
                     rows: list[dict] | None = None, handle=None) -> dict:
    """Persist only changes in an existing timer probe, without creating a run."""
    wait = None
    try:
        following = datetime.fromisoformat(next_at) if isinstance(next_at, str) else None
        observed = datetime.fromisoformat(observed_at)
        if (timer_active is True and service_active is False and following is not None
                and following.utcoffset() is not None and observed.utcoffset() is not None and following > observed):
            wait = {"reason": "scheduled_next_pass", "mode": "retry_next_pass",
                    "resource": None, "details": {"next_at": next_at}}
    except (ValueError, TypeError, OverflowError):
        pass
    state = {"wait": wait, "timer_active": timer_active if type(timer_active) is bool else None,
             "service_active": service_active if type(service_active) is bool else None}
    path = Path(path)
    with journal_snapshot(path, rows=rows, handle=handle) as snapshot:
        rows, handle = snapshot
        previous = next((row for row in reversed(rows)
                         if _lifecycle(row) and row["kind"] == "scheduling_observation"), None)
        if previous is None or any(previous.get(key) != value for key, value in state.items()):
            previous = _observation_row(path, "scheduling-observation", "timer", previous, observed_at, **state)
            _write(handle, previous)
            rows.append(previous)
        return {**state, "event_id": previous["event_id"], "at": previous["at"], "observed_at": observed_at}
