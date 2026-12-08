"""Low-overhead timing for the independently scheduled idle pass stages."""
from __future__ import annotations

import json
import os
import resource
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext

_DETAIL_ENV = "FACTORY_PASS_PROFILE"
_CHILD_ENV = "FACTORY_PASS_PROFILE_OPERATIONS"
# ponytail: one stage owns a CLI process; use a recorder registry if stages are ever embedded concurrently.
_ACTIVE: _Recorder | None = None
_LAST: dict | None = None
_STATE_LOCK = threading.Lock()


def _cpu(who: int) -> float:
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


class _Recorder:
    def __init__(self, stage: str, detailed: bool) -> None:
        self.stage = stage
        self.detailed = detailed
        self.wall = time.perf_counter()
        self.self_cpu = _cpu(resource.RUSAGE_SELF)
        self.child_cpu = _cpu(resource.RUSAGE_CHILDREN)
        self.metrics: dict[str, dict[str, float | int]] = {}
        self.lock = threading.Lock()

    def add(self, name: str, wall: float, self_cpu: float, child_cpu: float) -> None:
        with self.lock:
            metric = self.metrics.setdefault(name, {
                "count": 0,
                "wall_seconds": 0.0,
                "self_cpu_seconds": 0.0,
                "child_cpu_seconds": 0.0,
            })
            metric["count"] += 1
            metric["wall_seconds"] += wall
            metric["self_cpu_seconds"] += self_cpu
            metric["child_cpu_seconds"] += child_cpu

    def summary(self) -> dict:
        self_cpu = _cpu(resource.RUSAGE_SELF) - self.self_cpu
        child_cpu = _cpu(resource.RUSAGE_CHILDREN) - self.child_cpu
        result = {
            "stage": self.stage,
            "wall_seconds": time.perf_counter() - self.wall,
            "self_cpu_seconds": self_cpu,
            "child_cpu_seconds": child_cpu,
            "total_cpu_seconds": self_cpu + child_cpu,
        }
        if self.detailed:
            result.update({
                name: {
                    **values,
                    "total_cpu_seconds":
                        values["self_cpu_seconds"] + values["child_cpu_seconds"],
                }
                for name, values in self.metrics.items()
            })
            for name in ("gh", "journal"):
                result.setdefault(name, {
                    "count": 0,
                    "wall_seconds": 0.0,
                    "self_cpu_seconds": 0.0,
                    "child_cpu_seconds": 0.0,
                    "total_cpu_seconds": 0.0,
                })
        return result

@contextmanager
def stage(name: str, *, detailed: bool | None = None, emit: bool = True):
    """Measure one CLI stage, always including failures and child CPU."""
    if detailed is None:
        detailed = os.environ.get(_DETAIL_ENV, "").lower() not in ("", "0", "false", "no")
    recorder = _Recorder(name, detailed)
    global _ACTIVE
    with _STATE_LOCK:
        previous, _ACTIVE = _ACTIVE, recorder
    with (tempfile.NamedTemporaryFile(mode="r+", prefix="factory-pass-profile-")
          if detailed else nullcontext()) as child_metrics:
        previous_sink = os.environ.get(_CHILD_ENV)
        if child_metrics is not None:
            os.environ[_CHILD_ENV] = child_metrics.name
        try:
            yield recorder
        finally:
            if child_metrics is not None:
                if previous_sink is None:
                    os.environ.pop(_CHILD_ENV, None)
                else:
                    os.environ[_CHILD_ENV] = previous_sink
                for line in child_metrics:
                    name, wall, self_cpu, child_cpu = json.loads(line)
                    recorder.add(name, wall, 0.0, self_cpu + child_cpu)
            summary = recorder.summary()
            global _LAST
            with _STATE_LOCK:
                _ACTIVE = previous
                _LAST = summary
            if emit:
                print("[pass-profile] " + json.dumps(summary, separators=(",", ":")), file=sys.stderr)


@contextmanager
def _measure(name: str):
    with _STATE_LOCK:
        recorder = _ACTIVE
    sink = os.environ.get(_CHILD_ENV) if recorder is None else None
    if (recorder is None and sink is None) or (recorder is not None and not recorder.detailed):
        yield
        return
    wall = time.perf_counter()
    self_cpu = _cpu(resource.RUSAGE_SELF)
    child_cpu = _cpu(resource.RUSAGE_CHILDREN)
    try:
        yield
    finally:
        values = (
            name,
            time.perf_counter() - wall,
            _cpu(resource.RUSAGE_SELF) - self_cpu,
            _cpu(resource.RUSAGE_CHILDREN) - child_cpu,
        )
        if recorder is not None:
            recorder.add(*values)
        else:
            # One append per operation keeps concurrent child reports separate.
            fd = os.open(sink, os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, (json.dumps(values) + "\n").encode())
            finally:
                os.close(fd)


def gh_call():
    """Context for one physical ``gh`` child invocation."""
    return _measure("gh")




def journal_read():
    """Context for one physical journal read, full or bounded (not a cache hit)."""
    return _measure("journal")


def take_last() -> dict | None:
    """Return and clear the last completed stage summary (profiling harness API)."""
    global _LAST
    with _STATE_LOCK:
        summary, _LAST = _LAST, None
    return summary
