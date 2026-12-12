"""Shared AUTHORIZE policy and attributed, cross-host line-scope receipts."""
from __future__ import annotations

import json
from datetime import datetime

PREFIX = "Factory add-only authorization: "


def parse_scope(scope: object) -> list[tuple[str, str, int]]:
    """Plain selectors cite HEAD lines; base:SELECTOR:LINE cites only removed lines."""
    if not isinstance(scope, list) or not 0 < len(scope) <= 1000:
        raise ValueError("authorization scope must contain 1 to 1000 line entries")
    result = []
    for entry in scope:
        if not isinstance(entry, str) or len(entry) > 500:
            raise ValueError("authorization scope entries must be selector:line strings")
        selector, colon, line = entry.rpartition(":")
        side = "head"
        if selector.startswith("base:") and not selector.startswith("base::"):
            side, selector = "base", selector[len("base:"):]
        if (not colon or not selector or not line.isascii() or not line.isdecimal()
                or not 0 < int(line) < 2**31 or "\\" in selector
                or any(ord(char) < 32 or ord(char) == 127 for char in entry)
                or any(part in {"", ".", ".."} for part in selector.split("/"))):
            raise ValueError(f"invalid authorization scope entry: {entry!r}")
        result.append((side, selector, int(line)))
    if len(set(result)) != len(result):
        raise ValueError("authorization scope contains duplicate entries")
    return result


def check_authorization(data: dict) -> None:
    """The manager's AUTHORIZE policy: justified add-only edits, never protected paths.

    Scope is optional only for legacy manager decisions. A scoped grant always names
    a ruling and explicit lines; the gate still enforces file and structural policy.
    """
    if not isinstance(data, dict) or any(
        not isinstance(data.get(key), str) or not data[key].strip()
        for key in ("justification", "guidance")
    ):
        raise ValueError("authorization needs justification and guidance")
    if "scope" in data or "ruling_id" in data:
        ruling = data.get("ruling_id")
        if (not isinstance(ruling, str) or not ruling.strip() or len(ruling) > 200
                or any(ord(char) < 32 or ord(char) == 127 for char in ruling)):
            raise ValueError("scoped authorization needs a ruling_id")
        parse_scope(data.get("scope"))


def action_data(args: dict) -> dict:
    data = {
        "justification": args.get("comment", "").strip() or f"PM ruling {args.get('ruling_id', '')}",
        "guidance": "Authorize only the explicitly cited lines",
        "ruling_id": args.get("ruling_id"),
        "scope": args.get("scope"),
    }
    check_authorization(data)
    return data


def receipt(repo: str, number: int, actor: str, data: dict, at: str) -> str:
    check_authorization(data)
    return PREFIX + json.dumps({
        "schema_version": 1, "repository": repo, "ticket": number,
        "actor": actor, "at": at, "ruling_id": data["ruling_id"], "scope": data["scope"],
        "justification": data["justification"], "guidance": data["guidance"],
    }, sort_keys=True)


def read_scope(comments: list[dict], repo: str, number: int) -> list[str] | None:
    """Latest unedited collaborator receipt wins; malformed trusted grants fail closed.

    REST comments are read completely by the dispatcher, in provider creation order.
    The label without a scoped receipt retains the legacy manager's authority.
    """
    for comment in reversed(comments):
        body = comment.get("body") or ""
        if (not body.startswith(PREFIX)
                or comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}):
            continue
        try:
            data = json.loads(body[len(PREFIX):])
            if (not isinstance(data, dict) or data.get("schema_version") != 1
                    or data.get("repository") != repo or data.get("ticket") != number
                    or not isinstance(data.get("actor"), str)
                    or data["actor"].casefold() != comment["user"]["login"].casefold()
                    or comment["updated_at"] != comment["created_at"]
                    or datetime.fromisoformat(data["at"]).utcoffset() is None):
                raise ValueError("receipt identity or timestamp changed")
            # Revalidate audit fields before passing the exact scope to the gate.
            check_authorization({"justification": "recorded ruling", "guidance": "recorded scope",
                                 "ruling_id": data.get("ruling_id"), "scope": data.get("scope")})
            return data["scope"]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"invalid scoped add-only authorization: {exc}") from exc
    return None
