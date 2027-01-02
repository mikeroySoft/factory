"""Ticket generations: the span of journal rows a ticket's budgets count over.

An owner requeue (a human releasing an escalated ticket back to `ready-for-agent`) opens a
generation with a `generation` row. Attempts, escalations, manager rounds and the
dispatcher's round counters recorded after that row belong to it; earlier rows stay
history. A ticket with no `generation` row is in the legacy generation 0, which spans its
whole journal, so budgets count exactly as they did before generations existed.

A factory requeue never opens a generation. The factory journals each of its own releases
before it relabels the ticket, so an escalation followed by none of those rows was
released by a human, unless a merge or the manager settled it. A worktree belongs to the
generation's attempts; whether work starts fresh is the generation's `intent`, never
whether a worktree or branch survived.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

INTENTS = ("resume", "fresh")
SHARED_PREFIX = "Factory requeue decision: "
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


def _settled(row: dict) -> bool:
    """The ticket merged, or the manager closed or resolved it: its earlier escalation is over.

    Triage journals its `wontfix-proposal` in the same stage, but that settles nothing.
    """
    return row.get("event") == "merged" or (
        row.get("event") == "decision" and row.get("stage") == "wontfix" and row.get("chosen") in {"CLOSE", "RESOLVE"}
    )


def owner_requeue(events: list[dict], n: int) -> dict | None:
    """Fields of the `generation` row a human release of the latest escalation opens, else None.

    The caller has observed the ticket back in `ready-for-agent`. The last release after the
    escalation decides: a factory release, a settled ticket or an already-open generation means
    none is due. A guarded `requeue_agent` decision supplies its actor and intent; a plain
    relabel resumes. `escalation_at` is null when a guarded decision follows such a release.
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
    release, escalation_at = None, rows[escalation].get("at")
    for row in rows[escalation + 1:]:
        if _owner_decision(row):
            release = row
        elif row.get("event") == "generation" or _factory_release(row) or _settled(row):
            release, escalation_at = row, None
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
        "escalation_at": escalation_at,
    }


def owner_decision(comment: dict) -> bool:
    """A shared requeue decision by someone who may release a ticket."""
    return ((comment.get("body") or "").startswith(SHARED_PREFIX)
            and comment.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR"))


def shared_requeue(comments: list[dict], timeline: list[dict], repo: str, n: int) -> dict | None:
    """Resolve a trusted decision against its provider-ordered ready-for-agent release."""
    return shared_requeue_state(comments, timeline, repo, n)[0]


def shared_requeue_state(
    comments: list[dict], timeline: list[dict], repo: str, n: int,
) -> tuple[dict | None, dict | None]:
    """Return the confirmed release and the still-pending decision, in that order."""
    decisions = shared_decisions(comments, repo, n)
    pending = released = None
    for event in timeline:
        label, actor = event.get("label"), event.get("actor")
        if (label is not None and (
            not isinstance(label, dict) or not isinstance(label.get("name"), str)
        ) or actor is not None and not isinstance(actor, dict)):
            raise ValueError("invalid shared requeue timeline event")
        match event.get("event"), (label or {}).get("name"):
            case "commented", _:
                if event.get("id") in decisions:
                    pending = decisions[event["id"]]
            case "labeled", "ready-for-human":
                pending = released = None
            case "labeled", "ready-for-agent":
                released = pending if pending and (actor or {}).get("login") == pending["actor"] else None
                pending = None
    return released, pending


class InvalidSharedDecision(ValueError):
    """A trusted receipt cannot establish owner requeue intent."""


def shared_decisions(comments: list[dict], repo: str, n: int) -> dict:
    """Validated owner decisions indexed by their provider comment ID."""
    decisions = {}
    seen = set()
    for comment in comments:
        if not owner_decision(comment):
            continue
        try:
            decision = json.loads(comment["body"][len(SHARED_PREFIX):])
        except (ValueError, RecursionError) as exc:
            raise InvalidSharedDecision("invalid shared requeue decision") from exc
        user = comment.get("user")
        actor = user.get("login") if isinstance(user, dict) else None
        if (
            not isinstance(actor, str) or not actor
            or not isinstance(decision, dict)
            or decision.get("repository") != repo or decision.get("ticket") != n
            or decision.get("actor") != actor or decision.get("intent") not in INTENTS
            or not isinstance(decision.get("decision"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", decision["decision"])
            or "election" in decision and not isinstance(decision["election"], str)
            or type(comment.get("id")) is not int
        ):
            raise InvalidSharedDecision("invalid shared requeue decision")
        if decision["decision"] not in seen:
            seen.add(decision["decision"])
            decisions[comment["id"]] = {**decision, "comment_id": comment["id"]}
    return decisions
