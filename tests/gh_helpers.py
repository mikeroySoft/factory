"""Default read-only owner-state responses for legacy GitHub fixtures."""
from __future__ import annotations

import json
import re
import sys

_UNSET = object()


def owner_state_default(args, existing=NotImplemented):
    if (len(args) == 7 and args[:2] == ["issue", "view"] and args[2].isdigit()
            and args[3] == "--repo" and args[5:] == ["--json", "labels"]):
        if existing is NotImplemented:
            return {"labels": []}
        if isinstance(existing, dict) and "labels" not in existing:
            return {**existing, "labels": []}
    if (existing is NotImplemented and len(args) == 4 and args[0] == "api"
            and args[2:] == ["--paginate", "--slurp"]
            and re.fullmatch(r"repos/[^/]+/[^/]+/issues/\d+/timeline", args[1])):
        return [[]]
    return NotImplemented


def owner_state_json(*, return_value=_UNSET, side_effect=None):
    """Keep owner probes out of a legacy mock's response sequence."""
    from unittest import mock

    provider = mock.Mock(side_effect=side_effect)
    if return_value is not _UNSET:
        provider.return_value = return_value

    def query(args):
        response = owner_state_default(args)
        if isinstance(response, dict) and isinstance(return_value, dict):
            response = owner_state_default(args, return_value)
        return provider(args) if response is NotImplemented else response

    return query


if __name__ == "__main__":
    response = owner_state_default(sys.argv[1:])
    if response is NotImplemented:
        raise SystemExit(1)
    text = sys.stdin.read()
    if text:
        try:
            response = owner_state_default(sys.argv[1:], json.loads(text))
        except ValueError:
            raise SystemExit(1)
        if response is NotImplemented:
            raise SystemExit(1)
    print(json.dumps(response))
