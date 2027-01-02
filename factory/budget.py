"""One ticket's dispatch wall clock (#564): a working-time floor, extended by the time its gates
and reviews were measured to take, under a hard cap.

Each pass over a ticket gets `[dispatch].budget_min` of working time. Time spent in the inputs
below extends it, so slower gates never use it up. `[dispatch].budget_cap_min` bounds everything,
gates included, over all passes of the ticket's generation: a pass starts from the totals in the
generation's last `dispatch-budget` row, never from zero.

Only a worker, a gate and a review are ever cut at the cap, with every process they started.
Escalation, claim release and the git and GitHub commands around them run without a limit, and
the dispatcher turns the budget off before it ends a ticket, so an expired one cannot strand it.
"""
from __future__ import annotations

import contextvars
import subprocess
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from factory import lifecycle

# Seconds measured, each counted once: `worker_gate` is a worker running `factory gate` itself,
# and `pr_gate` excludes the `mutation` check it runs.
INPUTS = ("worker_gate", "attempt_gate", "pr_gate", "mutation", "review")
CURRENT = contextvars.ContextVar("dispatch_budget", default=None)


class BudgetExceeded(Exception):
    """`budget_cap_min` ran out. Its text is the cap in minutes."""


def minutes(seconds: float) -> str:
    return f"{round(seconds / 60, 1):g}"


def latest(rows: list[dict]) -> dict | None:
    return next((row for row in reversed(rows) if row.get("event") == "dispatch-budget"), None)


def effective_minutes(rows: list[dict]) -> str:
    """The budget an escalation names, from the ticket's last row; rows older than #564 have none."""
    row = latest(rows)
    return minutes(row["effective_seconds"]) if row else "unknown"


def _mark(journal: Path) -> tuple:
    """Where and when `_gate_seconds` starts counting."""
    return lifecycle.journal_mark(journal), time.time()


def _gate_seconds(journal: Path, mark: tuple, wanted: Callable[[dict], bool]) -> float:
    """Wall time since `mark` during which an execution with a `wanted` row ran; one still
    running counts up to now, and time several share counts once."""
    position, since = mark
    rows = [row for row in lifecycle.rows_since(journal, position) if row.get("event") == "lifecycle"]
    ids = {row["execution_id"] for row in rows if wanted(row)}
    started, ended = (
        {row["execution_id"]: datetime.fromisoformat(row["at"]).timestamp()
         for row in rows if row["kind"] == kind}
        for kind in ("enter", "exit")
    )
    now = time.time()
    seconds, covered = 0.0, since
    for start, end in sorted((started[execution], ended.get(execution, now))
                             for execution in ids & started.keys() if started[execution] >= since):
        seconds += max(0, end - max(start, covered))
        covered = max(covered, end)
    return seconds


class Budget:
    def __init__(self, ticket: int, floor_min: float, cap_min: float, journal: Path,
                 record: Callable[..., None], rows: list[dict]):
        """`rows`: the ticket's journal rows in its current generation."""
        earlier = latest(rows) or {"elapsed_seconds": 0.0, "measured_seconds": {}}
        self.ticket = ticket
        self.attempt = None
        self.floor = floor_min * 60
        self.cap = cap_min * 60
        self.journal = journal
        self.record = record
        self.measured = {**dict.fromkeys(INPUTS, 0.0), **earlier["measured_seconds"]}
        self.spent = earlier["elapsed_seconds"]
        # Working time earlier passes used: this pass gets its own floor on top of it.
        self.earlier_work = self.spent - sum(self.measured.values())
        self.started = time.monotonic()
        self._worker = None  # set by `worker`, read by `credit_worker`

    def elapsed(self) -> float:
        return self.spent + time.monotonic() - self.started

    def effective(self) -> float:
        return min(self.cap, self.floor + self.earlier_work + sum(self.measured.values()))

    def deadline(self) -> float:
        return self.started + self.effective() - self.spent

    def remaining(self) -> float:
        """Seconds left under the cap; raises once there are none."""
        left = self.cap - self.elapsed()
        if left <= 0:
            raise BudgetExceeded(minutes(self.cap))
        return left

    def write(self) -> None:
        self.record(
            "dispatch-budget", ticket=self.ticket, attempt=self.attempt,
            effective_seconds=self.effective(), cap_seconds=self.cap, floor_seconds=self.floor,
            earlier_work_seconds=self.earlier_work, measured_seconds=dict(self.measured),
            elapsed_seconds=self.elapsed(),
        )

    def begin_attempt(self, attempt: int) -> None:
        self.remaining()
        self.attempt = attempt
        self.write()

    @contextmanager
    def worker(self, execution_id: str):
        """Around one worker process; `credit_worker` measures the gates it runs."""
        self._worker = execution_id, _mark(self.journal), time.monotonic(), self.measured["worker_gate"]
        try:
            yield
        finally:
            self.credit_worker()
            self.write()

    def credit_worker(self) -> float:
        """Count the running worker's own gates so far; returns the deadline they move."""
        execution_id, mark, started, before = self._worker
        seconds = _gate_seconds(self.journal, mark, lambda row: (
            (row["stage"], row["parent_execution_id"]) == ("gate", execution_id)))
        # Journal times are wall clock: a clock step must not buy the worker time.
        self.measured["worker_gate"] = before + min(seconds, time.monotonic() - started)
        return self.deadline()


@contextmanager
def measured(stage: str, timeout: float | None = None):
    """Count the block as `stage` time and yield its time limit: `timeout`, cut to what is left
    under the cap. Outside a ticket's budget it only passes `timeout` through."""
    budget = CURRENT.get()
    if budget is None:
        yield timeout
        return
    left = budget.remaining()
    started, mark = time.monotonic(), _mark(budget.journal)
    try:
        yield left if timeout is None else min(timeout, left)
        budget.remaining()
    except subprocess.TimeoutExpired:
        budget.remaining()  # the cap cut it short, unless the caller's own timeout did
        raise
    finally:
        seconds = time.monotonic() - started
        if stage == "pr_gate":
            mutation = min(seconds, _gate_seconds(budget.journal, mark, lambda row: (
                (row["ticket"], row["kind"], row.get("check")) == (budget.ticket, "check", "mutation"))))
            budget.measured["mutation"] += mutation
            seconds -= mutation
        budget.measured[stage] += seconds
        budget.write()


@contextmanager
def active(budget: Budget):
    token = CURRENT.set(budget)
    try:
        yield budget
    finally:
        CURRENT.reset(token)


def describe(floor_min: float, cap_min: float, events: list[dict]) -> str:
    """`factory doctor`: the last journaled effective budget, or the floor before any attempt."""
    row = latest(events)
    limits = f"floor {floor_min:g} min (budget_min); hard cap {cap_min:g} min (budget_cap_min)"
    if row is None:
        return f"effective {floor_min:g} min, no attempt measured yet; {limits}"
    inputs = ", ".join(f"{name} {minutes(row['measured_seconds'][name])}" for name in INPUTS)
    # An upstream sync's staged candidate reaches review without an attempt.
    attempt = f" attempt {row['attempt']}" if row["attempt"] else ""
    return (
        f"effective {minutes(row['effective_seconds'])} min for #{row['ticket']}{attempt} "
        f"(measured min: {inputs}; earlier passes' work {minutes(row['earlier_work_seconds'])}); {limits}"
    )
