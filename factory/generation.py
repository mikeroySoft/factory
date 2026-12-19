"""Ticket generations: the span of journal rows a ticket's budgets count over.

An owner requeue (a human releasing an escalated ticket back to `ready-for-agent`) opens a
generation with a `generation` row. Attempts, escalations, manager rounds and the
dispatcher's round counters recorded after that row belong to it; earlier rows stay
history. A ticket with no `generation` row is in the legacy generation 0, which spans its
whole journal, so budgets count exactly as they did before generations existed.

A factory requeue never opens a generation. The factory journals each of its own releases
before it relabels the ticket, so an escalation followed by none of those rows was
released by a human. A worktree belongs to the generation's attempts; whether work starts
fresh is the generation's `intent`, never whether a worktree or branch survived.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

INTENTS = ("resume", "fresh")
SHARED_PREFIX = "Factory requeue decision: "
CONFLICT_ROUND_PREFIX = "Factory conflict round:"
CONFLICT_CONTEXT = re.compile(r"## Refresh conflict, round ([1-9][0-9]*)\n")
MANAGER_RELEASE_PREFIX = "Factory manager:\nRelease decision: "
_REQUEUE_RECEIPT = re.compile(
    rf"(?:Factory requeue: nonce=\S+(?:\n|$)|{CONFLICT_ROUND_PREFIX}\n{CONFLICT_CONTEXT.pattern})"
)
# `manage.apply` relabels the ticket ready-for-agent after these decisions; their `manage`
# row is journaled before the edit.
RELEASING_DECISIONS = frozenset({"RETRY", "REWRITE", "AUTHORIZE", "ROUTE"})
# The dispatcher journals these immediately before it relabels the ticket ready-for-agent.
REQUEUE_EVENTS = frozenset({"conflict-requeue", "gate-requeue", "risk-requeue", "mutation-proof-wait"})
# Statuses of a guarded `requeue_agent` decision whose label edit may have happened.
_APPLIED = frozenset({"success", "partial", "uncertain"})


@dataclass(frozen=True)
class Generation:
    number: int  # 0: the legacy generation, before any owner requeue
    intent: str
    rows: list[dict]  # this ticket's journal rows from the generation's start

    @property
    def claimed(self) -> bool:
        return any(row.get("event") == "claimed" for row in self.rows)

    @property
    def restart(self) -> dict | None:
        """The `generation-restart` receipt of a fresh generation's recut branch, once journaled."""
        return next((row for row in reversed(self.rows) if row.get("event") == "generation-restart"), None)

    @property
    def awaiting_attempt(self) -> bool:
        """An owner requeue with no worker attempt yet: everything observed so far predates it."""
        return self.number > 0 and not any(row.get("event") == "attempt" for row in self.rows)


def current(events: list[dict], n: int) -> Generation:
    rows = [row for row in events if row.get("ticket") == n]
    start = next(
        (index for index in range(len(rows) - 1, -1, -1) if rows[index].get("event") == "generation"),
        None,
    )
    if start is None:
        return Generation(0, "resume", rows)
    row = rows[start]
    return Generation(row["generation"], row["intent"], rows[start:])


def _factory_release(row: dict) -> bool:
    kind = row.get("event")
    return (
        kind in REQUEUE_EVENTS
        or (kind == "review-rework" and row.get("deferred") is True)
        or (kind == "manage" and not row.get("pr") and row.get("decision") in RELEASING_DECISIONS)
    )


def _owner_decision(row: dict) -> bool:
    action = row.get("action")
    return (
        row.get("event") == "human-decision"
        and isinstance(action, dict)
        and action.get("name") == "requeue_agent"
        and row.get("status") in _APPLIED
    )


def owner_requeue(events: list[dict], n: int) -> dict | None:
    """Fields of the `generation` row a human release of the latest escalation opens, else None.

    The caller has observed the ticket back in `ready-for-agent`. The last release after the
    escalation decides: a factory release or an already-open generation means none is due. A
    guarded `requeue_agent` decision supplies its actor and intent; a plain relabel resumes.
    """
    now = current(events, n)
    rows = [row for row in events if row.get("ticket") == n]
    escalation = next(
        (index for index in range(len(rows) - 1, -1, -1)
         if rows[index].get("event") == "escalate" and rows[index].get("reason") != "manager_failed"),
        None,
    )
    if escalation is None:
        return None
    release = None
    for row in rows[escalation + 1:]:
        if row.get("event") == "generation" or _factory_release(row) or _owner_decision(row):
            release = row
    if release is not None and not _owner_decision(release):
        return None
    args = (release or {}).get("action", {}).get("args") or {}
    intent = args.get("intent", "resume")
    return {
        "generation": now.number + 1,
        "intent": intent if intent in INTENTS else "resume",
        "source": "requeue_agent" if release else "label",
        "actor": release.get("actor") if release else None,
        "decision": release.get("proposal_id") if release else None,
        "escalation_at": rows[escalation].get("at"),
    }


def _shared_decisions(comments: list[dict], repo: str | None, n: int | None) -> dict:
    decisions = {}
    for comment in comments:
        body = comment.get("body") or ""
        if not body.startswith(SHARED_PREFIX):
            continue
        if comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}:
            continue
        decision = json.loads(body[len(SHARED_PREFIX):])
        actor = comment["user"]["login"]
        if (
            (repo is not None and decision["repository"] != repo)
            or (n is not None and decision["ticket"] != n)
            or decision["actor"] != actor or decision["intent"] not in INTENTS
            or not re.fullmatch(r"[0-9a-f]{32}", decision["decision"])
        ):
            raise ValueError("invalid shared requeue decision")
        decisions[comment["id"]] = decision
    return decisions


def shared_requeue(comments: list[dict], timeline: list[dict], repo: str, n: int) -> dict | None:
    """Resolve a trusted decision against its provider-ordered ready-for-agent release."""
    decisions = _shared_decisions(comments, repo, n)
    pending = released = None
    for event in timeline:
        match event.get("event"), (event.get("label") or {}).get("name"):
            case "commented", _:
                if event.get("id") in decisions:
                    pending = decisions[event["id"]]
            case "labeled", "ready-for-human":
                pending = released = None
            case "labeled", "ready-for-agent":
                released = pending if pending and (
                    event.get("actor") or {}
                ).get("login") == pending["actor"] else None
                pending = None
    return released


def shared_conflict_rounds(
    comments: list[dict], timeline: list[dict], login: str,
    *, repo: str | None = None, n: int | None = None, local_events: list[dict] | None = None,
) -> int:
    """Highest authenticated conflict round in the provider-visible owner generation.

    Factory releases preserve budgets; an applied guarded owner decision or a non-factory
    release after ready-for-human restarts them. Provider timeline order places boundaries;
    local receipts dated before the latest boundary are discarded, not later local work.
    Repeated receipts never spend a round twice.
    """
    decisions = _shared_decisions(comments, repo, n)
    by_id = {comment["id"]: comment for comment in comments}
    login = login.casefold()
    factory_receipts = {
        comment_id for comment_id, comment in by_id.items()
        if (comment.get("user") or {}).get("login", "").casefold() == login
        and (
            _REQUEUE_RECEIPT.match(body := comment.get("body") or "")
            or (
                body.startswith(MANAGER_RELEASE_PREFIX)
                and body[len(MANAGER_RELEASE_PREFIX):].partition("\n")[0] in RELEASING_DECISIONS
            )
        )
    }
    seen = set()
    rounds = 0
    escalated = released = False
    released_at = None
    owner = None
    for event in timeline:
        match event.get("event"), (event.get("label") or {}).get("name"):
            case "commented", _:
                comment = by_id.get(event.get("id"))
                if comment is None:
                    continue
                seen.add(event["id"])
                body = comment.get("body") or ""
                if event["id"] in factory_receipts:
                    owner = None
                    if body.startswith(MANAGER_RELEASE_PREFIX):
                        # The release receipt must be followed by the manager's own relabel.
                        if escalated:
                            escalated = login
                    else:
                        escalated = False
                        if match := CONFLICT_CONTEXT.match(body.partition("\n")[2]):
                            rounds = max(rounds, int(match[1]))
                if event.get("id") in decisions:
                    owner = decisions[event["id"]]["actor"]
            case "labeled", "ready-for-human":
                escalated, owner = True, None
            case "labeled", "ready-for-agent":
                actor = (event.get("actor") or {}).get("login")
                if (
                    owner is not None and actor == owner
                    or escalated and actor and (
                        escalated is True or actor.casefold() != escalated
                    )
                ):
                    rounds = 0
                    released = True
                    released_at = (
                        datetime.fromisoformat(event["created_at"])
                        if event.get("created_at") else None
                    )
                escalated, owner = False, None
    for comment_id in by_id:
        if comment_id not in seen and (comment_id in decisions or comment_id in factory_receipts):
            raise ValueError("shared requeue receipt missing from provider timeline")
    # A host may only observe a guarded release after it has already recorded newer
    # rounds. The late local generation marker must not hide those receipts.
    local = local_events or []
    if not released:
        local = current(local, n).rows
    for row in local:
        if (
            row.get("ticket") == n and row.get("event") == "conflict-requeue"
            and (not released or (
                released_at is not None and datetime.fromisoformat(row["at"]) >= released_at
            ))
        ):
            rounds = max(rounds, row["round"])
    return rounds
