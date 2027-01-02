"""Restart-safe, confirmed human decisions for one configured repository."""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from factory import config, dispatch, generation, lifecycle
from factory.claims import _valid_claim
from factory.config import (
    LABEL_AGENT,
    LABEL_APPROVED,
    LABEL_HUMAN,
    LABEL_INFO,
    LABEL_TRIAGE,
    Config,
)

PREPARE_SECONDS = 30
APPLY_SECONDS = 150
COMMAND_SECONDS = 120
PROPOSAL_SECONDS = 300
OUTPUT_CAP = 8_000
READ_CAP = 256 * 1024
REQUEST_CAP = 64 * 1024
MAX_REQUESTS = 16
COMMENT_CAP = 20_000
SUMMARY_CAP = 4_000

ACT_LABELS = frozenset({
    LABEL_TRIAGE,
    LABEL_INFO,
    LABEL_AGENT,
    LABEL_HUMAN,
    "wontfix",
    LABEL_APPROVED,
})
CLOSE_REASONS = frozenset({"completed", "not planned"})
CALLERS = frozenset({"dashboard", "mcp"})
_OUTCOME_KEYS = frozenset({
    "op", "number", "kind", "source_revision", "evidence_url", "summary",
})
_AGENT_BRANCH = re.compile(r"agent/([1-9][0-9]*)\Z")
_ID = re.compile(r"[0-9a-f]{32}\Z")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
_SHA = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\Z")
_SECRET = re.compile(
    r"(?:\b(?:sk-|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{12,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{12,})",
    re.IGNORECASE,
)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_LOCK_FLAGS = os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_LOCK_OPEN_ATTEMPTS = 3
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def _rename_noreplace(libc):
    for name, flag in (("renameat2", 1), ("renameatx_np", 0x4)):
        rename = getattr(libc, name, None)
        if rename is not None:
            rename.argtypes = [
                ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
            ]
            rename.restype = ctypes.c_int
            return rename, flag
    return None, None


_RENAME_NOREPLACE, _NOREPLACE_FLAG = _rename_noreplace(ctypes.CDLL(None, use_errno=True))


class DecisionError(ValueError):
    """A closed, safe-to-return decision error."""

    def __init__(self, message: str, code: str = "invalid_request"):
        super().__init__(message)
        self.code = code


class _AmbiguousCommand(Exception):
    pass


class _FailedStep(Exception):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _json(value: object) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise DecisionError("request is not bounded JSON", "invalid_request") from exc


def _open_dir(parent: int, name: str) -> int:
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise DecisionError("decision storage contains an unsafe path", "unsafe_storage") from exc
        raise
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode):
        os.close(fd)
        raise DecisionError("decision storage is not owned by the service user", "unsafe_storage")
    return fd


def _mkdir_open(parent: int, name: str, mode: int = 0o700) -> int:
    try:
        os.mkdir(name, mode, dir_fd=parent)
        os.fsync(parent)
    except FileExistsError:
        pass
    return _open_dir(parent, name)


def _state_dir(cfg: Config, child: str, *, create: bool) -> int:
    root = factory = directory = None
    try:
        root = os.open(Path(cfg.root), _DIR_FLAGS)
        if os.fstat(root).st_uid != os.geteuid():
            raise DecisionError("repository root is not owned by the service user", "unsafe_storage")
        factory = _mkdir_open(root, ".factory") if create else _open_dir(root, ".factory")
        directory = _mkdir_open(factory, child) if create else _open_dir(factory, child)
        if os.fstat(directory).st_mode & 0o022:
            raise DecisionError("decision coordination directory is writable by another user", "unsafe_storage")
        result, directory = directory, None
        return result
    except FileNotFoundError as exc:
        raise DecisionError("decision storage is unavailable", "storage_unavailable") from exc
    except OSError as exc:
        raise DecisionError("decision storage is unavailable", "storage_unavailable") from exc
    finally:
        if directory is not None:
            os.close(directory)
        if factory is not None:
            os.close(factory)
        if root is not None:
            os.close(root)


def _read_artifact(directory: int, name: str, *, missing: bool = False) -> dict | None:
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        if missing:
            return None
        raise DecisionError("decision artifact was not found", "not_found") from None
    except OSError as exc:
        raise DecisionError("decision artifact is unsafe", "unsafe_storage") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o222
            or info.st_size > READ_CAP
        ):
            raise DecisionError("decision artifact is unsafe", "unsafe_storage")
        if info.st_nlink == 2:
            prefix = f".tmp-{name}-"
            try:
                for temporary in os.listdir(directory):
                    if not temporary.startswith(prefix) or _ID.fullmatch(temporary[len(prefix):]) is None:
                        continue
                    try:
                        sibling = os.stat(temporary, dir_fd=directory, follow_symlinks=False)
                        if (sibling.st_dev, sibling.st_ino) == (info.st_dev, info.st_ino):
                            os.unlink(temporary, dir_fd=directory)
                            os.fsync(directory)
                            break
                    except FileNotFoundError:
                        # The publisher or another reader may already have cleaned it.
                        pass
            except OSError as exc:
                raise DecisionError("decision artifact could not be recovered", "storage_unavailable") from exc
            info = os.fstat(fd)
        if info.st_nlink != 1:
            raise DecisionError("decision artifact is unsafe", "unsafe_storage")
        data = bytearray()
        while len(data) <= READ_CAP:
            chunk = os.read(fd, min(65_536, READ_CAP + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > READ_CAP:
            raise DecisionError("decision artifact is too large", "unsafe_storage")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise TypeError
        return value
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise DecisionError("decision artifact is invalid", "unsafe_storage") from exc
    finally:
        os.close(fd)


def _store_artifact(directory: int, name: str, value: dict) -> None:
    payload = _json(value)
    if len(payload) > READ_CAP:
        raise DecisionError("decision artifact is too large", "storage_unavailable")
    temporary = f".tmp-{name}-{secrets.token_hex(16)}"
    try:
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                0o400,
                dir_fd=directory,
            )
        except OSError as exc:
            raise DecisionError("decision artifact could not be persisted", "storage_unavailable") from exc
        try:
            view = memoryview(payload)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise OSError("short write")
                view = view[count:]
            os.fsync(fd)
        except OSError as exc:
            raise DecisionError("decision artifact could not be persisted", "storage_unavailable") from exc
        finally:
            os.close(fd)
        try:
            if _RENAME_NOREPLACE is None:
                # A crash can leave two links; readers recover the matching temporary.
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                try:
                    os.unlink(temporary, dir_fd=directory)
                except OSError:
                    # Publication succeeded; finally retries cleanup, then readers recover.
                    pass
                else:
                    temporary = ""
            elif _RENAME_NOREPLACE(
                directory, os.fsencode(temporary), directory, os.fsencode(name), _NOREPLACE_FLAG,
            ):
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error), name)
            else:
                temporary = ""
        except FileExistsError as exc:
            # Only the fallback is idempotent for an identical, safely read artifact.
            if _RENAME_NOREPLACE is not None or _json(_read_artifact(directory, name)) != payload:
                raise DecisionError("immutable decision artifact already exists", "conflict") from exc
        except OSError as exc:
            raise DecisionError("decision artifact could not be published", "storage_unavailable") from exc
        try:
            os.fsync(directory)
        except OSError as exc:
            raise DecisionError("decision artifact directory could not be persisted", "storage_unavailable") from exc
    finally:
        if temporary:
            try:
                os.unlink(temporary, dir_fd=directory)
            except OSError:
                pass


def _artifact_name(kind: str, proposal_id: str) -> str:
    if not isinstance(proposal_id, str) or _ID.fullmatch(proposal_id) is None:
        raise DecisionError("proposal_id is invalid", "invalid_proposal")
    return f"{kind}-{proposal_id}.json"


def _environment(cfg: Config) -> dict[str, str]:
    return {
        **config.dashboard_env(cfg),
        "GH_PROMPT_DISABLED": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GH_PAGER": "cat",
    }


def _run(
    argv: list[str], *, env: dict[str, str], cwd: Path | None, timeout: float, cap: int,
) -> subprocess.CompletedProcess[str]:
    """Run fixed argv with bounded time and pipes; clipping is an ambiguous mutation result."""
    if timeout <= 0:
        raise _AmbiguousCommand("command deadline expired")
    process = None
    output, diagnostic = bytearray(), bytearray()
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, output)
            selector.register(process.stderr, selectors.EVENT_READ, diagnostic)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not (ready := selector.select(remaining)):
                    raise _AmbiguousCommand("command timed out")
                for key, _ in ready:
                    target = key.data
                    chunk = os.read(key.fd, min(65_536, cap + 1 - len(target)))
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        target.extend(chunk)
                        if len(target) > cap:
                            raise _AmbiguousCommand("command output exceeded its bound")
        status = process.wait(timeout=max(0.001, deadline - time.monotonic()))
        return subprocess.CompletedProcess(
            argv,
            status,
            output.decode(errors="replace"),
            diagnostic.decode(errors="replace"),
        )
    except subprocess.TimeoutExpired:
        raise _AmbiguousCommand("command timed out") from None
    except OSError as exc:
        if process is None:
            raise DecisionError("required command is unavailable", "command_unavailable") from exc
        raise _AmbiguousCommand("command transport failed") from exc
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            process.stdout.close()
            process.stderr.close()


def _timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DecisionError("decision deadline exceeded", "deadline_exceeded")
    return min(COMMAND_SECONDS, remaining)


def _checked(
    cfg: Config, argv: list[str], deadline: float, *, cwd: Path | None = None, cap: int = READ_CAP,
) -> subprocess.CompletedProcess[str]:
    try:
        result = _run(
            argv, env=_environment(cfg), cwd=cwd, timeout=_timeout(deadline), cap=cap,
        )
    except _AmbiguousCommand as exc:
        raise DecisionError("provider read did not complete", "provider_unavailable") from exc
    if result.returncode:
        raise DecisionError("provider read failed", "provider_unavailable")
    return result


def _read_json(
    cfg: Config, argv: list[str], deadline: float, *, cwd: Path | None = None,
) -> object:
    result = _checked(cfg, argv, deadline, cwd=cwd)
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError, RecursionError) as exc:
        raise DecisionError("provider returned invalid JSON", "provider_unavailable") from exc


def _actor(cfg: Config, deadline: float) -> str:
    result = _checked(
        cfg,
        ["gh", "api", "--hostname", "github.com", "--method", "GET", "user", "--jq", ".login"],
        deadline,
        cap=1_024,
    )
    actor = result.stdout.strip()
    if not actor or len(actor) > 39 or _LOGIN.fullmatch(actor) is None:
        raise DecisionError("authenticated GitHub actor is unavailable", "actor_unavailable")
    return actor


def _number(value: object) -> int:
    if type(value) is not int or not 0 < value < 2**31:
        raise DecisionError("number must be a positive integer")
    return value


def _labels(value: object, key: str) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(label, str) or label not in ACT_LABELS for label in value
    ):
        raise DecisionError(f"{key} must be a list of supported labels")
    if len(value) != len(set(value)):
        raise DecisionError(f"{key} contains duplicate labels")
    return list(value)


def _comment(value: object) -> str:
    if not isinstance(value, str) or len(value) > COMMENT_CAP or "\x00" in value:
        raise DecisionError(f"comment must be a string of at most {COMMENT_CAP} characters without NUL")
    return value


def _normalize_request(raw: object, *, lift: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise DecisionError("each request must be a JSON object")
    op = raw.get("op")
    number = _number(raw.get("number"))
    if op == "outcome":
        if set(raw) != _OUTCOME_KEYS:
            raise DecisionError("outcome request fields are closed")
        details = dict(raw)
        if not isinstance(details["kind"], str):
            raise DecisionError("outcome kind must be a string")
        if not isinstance(details["source_revision"], str):
            raise DecisionError("outcome source_revision must be a string")
        if not isinstance(details["evidence_url"], str):
            raise DecisionError("outcome evidence_url must be a string")
        if not isinstance(details["summary"], str) or len(details["summary"]) > SUMMARY_CAP:
            raise DecisionError(f"outcome summary must be a string of at most {SUMMARY_CAP} characters")
        return details
    allowed = {
        "issue": {"op", "number", "comment", "add", "remove", "assign", "unassign", "close"},
        "pr": {"op", "number", "comment", "add", "remove"},
        "triage": {"op", "number"},
        "cleanup": {"op", "number"},
    }.get(op)
    if allowed is None:
        raise DecisionError(f"unsupported decision operation {op!r}")
    if not set(raw) <= allowed:
        raise DecisionError(f"{op} request fields are closed")
    if op in {"triage", "cleanup"}:
        if set(raw) != allowed:
            raise DecisionError(f"{op} requires exactly op and number")
        return {"op": op, "number": number}
    request = {"op": op, "number": number}
    if "comment" in raw:
        request["comment"] = _comment(raw["comment"])
    add = _labels(raw.get("add", []), "add")
    remove = _labels(raw.get("remove", []), "remove")
    if set(add) & set(remove):
        raise DecisionError("the same label cannot be added and removed")
    if add:
        request["add"] = add
    if remove:
        request["remove"] = remove
    if op == "issue":
        for key in ("assign", "unassign"):
            if key in raw:
                if type(raw[key]) is not bool:
                    raise DecisionError(f"{key} must be boolean")
                request[key] = raw[key]
        if request.get("assign") and request.get("unassign"):
            raise DecisionError("assign and unassign cannot both be true")
        if "close" in raw:
            if not isinstance(raw["close"], str) or raw["close"] not in CLOSE_REASONS:
                raise DecisionError(f"close must be one of {sorted(CLOSE_REASONS)}")
            request["close"] = raw["close"]
    if not (
        (lift and op == "pr")
        or request.get("comment", "").strip()
        or request.get("add")
        or request.get("remove")
        or request.get("assign")
        or request.get("unassign")
        or request.get("close")
    ):
        raise DecisionError("request has no supported effect")
    return request


def _normalize_requests(requests: object, *, lift: bool = False) -> list[dict]:
    if not isinstance(requests, list) or not 0 < len(requests) <= MAX_REQUESTS:
        raise DecisionError(f"requests must contain between 1 and {MAX_REQUESTS} actions")
    normalized = [_normalize_request(request, lift=lift) for request in requests]
    if len(_json(normalized)) > REQUEST_CAP:
        raise DecisionError("requests exceed the decision input bound")
    return normalized


def _target_labels(value: object) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str) for label in value
    ):
        raise DecisionError("provider returned invalid labels", "provider_unavailable")
    return sorted({label["name"] for label in value})


def _issue_target(cfg: Config, number: int, deadline: float) -> tuple[dict, dict]:
    fields = "number,title,body,state,labels,assignees,updatedAt,url"
    raw = _read_json(
        cfg,
        ["gh", "issue", "view", str(number), "--repo", cfg.repo, "--json", fields],
        deadline,
    )
    if (
        not isinstance(raw, dict)
        or raw.get("number") != number
        or not isinstance(raw.get("title"), str)
        or not isinstance(raw.get("body"), str)
        or raw.get("state") not in {"OPEN", "CLOSED"}
        or not isinstance(raw.get("updatedAt"), str)
        or not isinstance(raw.get("assignees"), list)
        or any(not isinstance(a, dict) or not isinstance(a.get("login"), str) for a in raw["assignees"])
        or not isinstance(raw.get("url"), str)
        or raw["url"].casefold() != f"https://github.com/{cfg.repo}/issues/{number}".casefold()
    ):
        raise DecisionError("provider returned an incomplete issue", "provider_unavailable")
    target = {
        "kind": "issue",
        "number": number,
        "title": raw["title"],
        "state": raw["state"],
        "labels": _target_labels(raw.get("labels")),
        "assignees": sorted({a["login"] for a in raw["assignees"]}),
        "updated_at": raw["updatedAt"],
        "body_sha256": hashlib.sha256(raw["body"].encode()).hexdigest(),
    }
    raw["html_url"] = raw["url"]
    return target, raw


def _pr_target(cfg: Config, number: int, deadline: float) -> tuple[dict, dict]:
    fields = "number,title,state,isDraft,headRefName,headRefOid,baseRefName,labels,reviewDecision,updatedAt"
    raw = _read_json(
        cfg,
        ["gh", "pr", "view", str(number), "--repo", cfg.repo, "--json", fields],
        deadline,
    )
    branch = raw.get("headRefName") if isinstance(raw, dict) else None
    match = _AGENT_BRANCH.fullmatch(branch or "")
    if (
        not isinstance(raw, dict)
        or raw.get("number") != number
        or not isinstance(raw.get("title"), str)
        or raw.get("state") not in {"OPEN", "CLOSED", "MERGED"}
        or type(raw.get("isDraft")) is not bool
        or not isinstance(branch, str)
        or not isinstance(raw.get("headRefOid"), str)
        or not isinstance(raw.get("baseRefName"), str)
        or not isinstance(raw.get("updatedAt"), str)
        or raw.get("reviewDecision") not in {None, "", "APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"}
    ):
        raise DecisionError("provider returned an incomplete pull request", "provider_unavailable")
    target = {
        "kind": "pr",
        "number": number,
        "title": raw["title"],
        "state": raw["state"],
        "draft": raw["isDraft"],
        "head_branch": branch,
        "head": raw["headRefOid"],
        "base": raw["baseRefName"],
        "labels": _target_labels(raw.get("labels")),
        "review_decision": raw.get("reviewDecision") or "",
        "updated_at": raw["updatedAt"],
        "ticket": int(match[1]) if match else None,
    }
    return target, raw


def _local_cleanup_target(cfg: Config, number: int, deadline: float) -> dict:
    worktree = cfg.factory / f"wt-{number}"
    branch_name = f"agent/{number}"
    try:
        info = worktree.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (not stat.S_ISDIR(info.st_mode) or worktree.is_symlink()):
        raise DecisionError("cleanup worktree is unsafe", "unsafe_target")
    branch = _checked(
        cfg,
        [
            "git", "-C", str(cfg.root), "branch", "--format=%(objectname)",
            "--list", branch_name,
        ],
        deadline,
        cap=4_000,
    ).stdout.strip()
    if branch and _SHA.fullmatch(branch) is None:
        raise DecisionError("cleanup branch revision is unsafe", "unsafe_target")
    local = None
    if info is not None:
        lines = _checked(
            cfg,
            [
                "git", "-C", str(worktree), "status", "--porcelain=v2",
                "--branch", "--untracked-files=all",
            ],
            deadline,
            cap=READ_CAP,
        ).stdout.splitlines()
        oid = next((line.removeprefix("# branch.oid ") for line in lines if line.startswith("# branch.oid ")), "")
        head = next((line.removeprefix("# branch.head ") for line in lines if line.startswith("# branch.head ")), "")
        if _SHA.fullmatch(oid) is None or head != branch_name or oid != branch:
            raise DecisionError("cleanup worktree revision is unsafe", "unsafe_target")
        if any(line and not line.startswith("# ") for line in lines):
            raise DecisionError("cleanup worktree has unreviewed changes", "target_busy")
        local = {
            "path": str(worktree), "device": info.st_dev, "inode": info.st_ino, "head": oid,
        }
    target = {
        "kind": "cleanup",
        "number": number,
        "worktree": local,
        "branch": branch or None,
    }
    if target["worktree"] is None and target["branch"] is None:
        raise DecisionError("cleanup target no longer exists", "stale_target")
    return target


def _approval_policy(cfg: Config, target: dict) -> None:
    ticket, head = target.get("ticket"), target.get("head")
    if (
        type(ticket) is not int
        or not isinstance(head, str)
        or _SHA.fullmatch(head) is None
        or target.get("state") != "OPEN"
        or target.get("draft") or "factory-held" in target.get("labels", [])
        or target.get("base") != cfg.main
        or target.get("review_decision") == "CHANGES_REQUESTED"
    ):
        raise DecisionError("PR is outside Factory's exact-head approval scope", "approval_scope")
    events = lifecycle.read_events(cfg.factory / "events.jsonl")
    if not dispatch._head_evidence_matches(events, ticket, head):
        raise DecisionError("exact-head gate and independent review evidence is missing", "approval_evidence")
    if cfg.manager and cfg.manager_review == "all" and not dispatch.manager_approval(events, ticket, head):
        raise DecisionError("exact-head manager approval evidence is missing", "approval_evidence")


def _sync_routing(request: dict, issue: dict) -> None:
    if LABEL_AGENT not in request.get("add", []):
        return
    labels = {label["name"] for label in issue.get("labels", []) if isinstance(label, dict)}
    if issue.get("title", "").startswith(dispatch.SYNC_TITLE):
        raise DecisionError("upstream-sync issues cannot enter ordinary agent routing", "routing_refused")
    if config.LABEL_INITIATIVE in labels:
        raise DecisionError("initiative records cannot enter ordinary agent routing", "routing_refused")


def _effect(request: dict, actor: str, target: dict) -> dict:
    changes = []
    if request.get("comment", "").strip():
        changes.append("post the exact stored comment")
    if request.get("ready") and target["draft"]:
        changes.append("mark pull request ready for review")
    if request.get("resume_recovery"):
        changes.append("confirm the pending resume decision by restoring ready-for-agent")
    elif request.get("resume_election"):
        changes.append("publish a resume decision for the expired election and cycle ready-for-agent")
    changes.extend(f"add label {label}" for label in request.get("add", []))
    changes.extend(f"remove label {label}" for label in request.get("remove", []))
    if request.get("assign"):
        changes.append(f"assign authenticated actor @{actor}")
    if request.get("unassign"):
        changes.append(f"unassign authenticated actor @{actor}")
    if request.get("close"):
        changes.append(f"close issue as {request['close']}")
    if request["op"] == "triage":
        changes.append("run the configured bounded triage command")
    if request["op"] == "cleanup":
        changes.append("remove the fixed local worktree and agent branch; retain lock evidence")
    if request["op"] == "outcome":
        changes.append("post one canonical owner attestation; no release or install is run")
    if LABEL_APPROVED in request.get("add", []):
        changes.append("require exact-head gate and independent review evidence before approval")
    return {
        "target": {"kind": target["kind"], "number": target["number"]},
        "changes": changes,
    }


def _command_step(action: str, argv: list[str], *, cwd: Path | None = None) -> dict:
    return {"kind": "command", "action": action, "argv": argv, "cwd": str(cwd) if cwd else None}


def _plan_request(
    cfg: Config, request: dict, actor: str, target: dict, raw: dict | None,
) -> list[dict]:
    number, op = request["number"], request["op"]
    steps = []
    if op in {"issue", "pr"}:
        if request.get("comment", "").strip():
            steps.append(_command_step(
                f"{op}_comment",
                ["gh", op, "comment", str(number), "--repo", cfg.repo, "--body", request["comment"]],
            ))
        if request.get("ready") and target["draft"]:
            steps.append(_command_step("pr_ready", ["gh", "pr", "ready", str(number), "--repo", cfg.repo]))
        add = [label for label in request.get("add", []) if label != LABEL_APPROVED]
        remove = request.get("remove", [])
        edit = []
        for label in add:
            edit += ["--add-label", label]
        for label in remove:
            edit += ["--remove-label", label]
        if request.get("unassign"):
            edit += ["--remove-assignee", actor]
        if request.get("assign"):
            edit += ["--add-assignee", actor]
        if edit:
            steps.append(_command_step(
                f"{op}_edit", ["gh", op, "edit", str(number), "--repo", cfg.repo, *edit],
            ))
        if LABEL_APPROVED in request.get("add", []):
            _approval_policy(cfg, target)
            steps.append({"kind": "approve", "action": "pr_approve", "target": target})
        if request.get("close"):
            steps.append(_command_step(
                "issue_close",
                ["gh", "issue", "close", str(number), "--repo", cfg.repo, "--reason", request["close"]],
            ))
    elif op == "triage":
        if raw is not None and raw.get("title", "").startswith(dispatch.SYNC_TITLE):
            raise DecisionError("upstream-sync issues cannot enter ordinary triage routing", "routing_refused")
        steps.append(_command_step(
            "triage",
            [sys.executable, "-P", "-B", "-m", "factory", "triage", "--issue", str(number)],
            cwd=cfg.root,
        ))
    elif op == "cleanup":
        worktree = target.get("worktree")
        if worktree:
            steps.append(_command_step(
                "cleanup_worktree",
                ["git", "-C", str(cfg.root), "worktree", "remove", worktree["path"]],
                cwd=cfg.root,
            ))
        if target.get("branch"):
            steps.append(_command_step(
                "cleanup_branch",
                ["git", "-C", str(cfg.root), "update-ref", "-d", f"refs/heads/agent/{number}", target["branch"]],
                cwd=cfg.root,
            ))
    elif op == "outcome":
        from factory import outcomes

        try:
            body = outcomes.format_comment(cfg, raw, actor, request)
        except outcomes.OutcomeError as exc:
            raise DecisionError(str(exc), exc.code) from exc
        steps.append(_command_step(
            "outcome_comment",
            ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", body],
        ))
    return steps


def _requeue_rows(cfg: Config, number: int, endpoint: str, deadline: float) -> list[dict]:
    pages = _read_json(cfg, [
        "gh", "api", "--hostname", "github.com", "--paginate", "--slurp",
        f"repos/{cfg.repo}/issues/{number}/{endpoint}",
    ], deadline)
    try:
        return dispatch.shared_requeue_rows(pages, endpoint)
    except ValueError as exc:
        raise DecisionError(f"provider returned invalid issue {endpoint}", "provider_unavailable") from exc


def _requeue_election(cfg: Config, number: int, assignees: list[str], deadline: float) -> str | None:
    return _resume_election(cfg, number, assignees, deadline, expired_only=False)[0]


def _resume_election(
    cfg: Config, number: int, assignees: list[str], deadline: float, *, expired_only: bool,
) -> tuple[str | None, str | None]:
    # Host claims require host configuration. The author of a claim that cleared its
    # own assignment supplies the candidate login, else the sole assignee whose claim
    # could survive the release; admission independently checks the receipt against
    # its own authenticated factory account.
    comments = _requeue_rows(cfg, number, "comments", deadline)
    if not cfg.host_name:
        return None, dispatch.host_setup_problem(None, "", [], comments)
    logins = {
        comment["user"]["login"] for comment in comments
        if comment.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
        and _valid_claim(comment)
        and dispatch.RELEASED_ASSIGNMENT in comment["body"].splitlines()
    }
    if len(logins) > 1:
        return None, "linked issue has ambiguous released-claim authors"
    logins = logins or set(assignees)
    if len(logins) != 1:
        return None, "linked issue does not have exactly one assignee"
    assignee, = logins
    try:
        claims, _ = dispatch.parse_host_claims(comments, assignee)
        ttl = cfg.claim_ttl_seconds
        if expired_only:
            now = datetime.now(UTC)
            if any(dispatch._claim_live(claim, now, ttl) for claim in claims):
                return None, "linked issue has a live claim"
        elected = dispatch.elect_host_claim(claims, ttl)
    except ValueError as exc:
        raise DecisionError("provider returned invalid claim comments", "provider_unavailable") from exc
    return (elected["nonce"], None) if elected else (None, "linked issue has no elected claim")


def _resume_timeline(cfg: Config, number: int, deadline: float) -> list[dict]:
    # Project before capture so READ_CAP bounds each page, not the raw history.
    events = []
    page = 1
    while True:
        rows = _read_json(cfg, [
            "gh", "api", "--hostname", "github.com", "--method", "GET",
            f"repos/{cfg.repo}/issues/{number}/timeline",
            "-f", "per_page=100", "-f", f"page={page}",
            "--jq", ('if type == "array" and all(.[]; type == "object" and '
                     '(.label == null or (.label.name | type == "string")) and '
                     '(.actor == null or (.actor | type == "object"))) '
                     'then map({event, id, label: (.label | if . == null then null else {name} end), '
                     'actor: (.actor | if . == null then null else {login} end)}) '
                     'else error("invalid issue timeline") end'),
        ], deadline)
        if not isinstance(rows, list):
            raise DecisionError("provider returned invalid issue timeline", "provider_unavailable")
        if not rows:
            return events
        events.extend(rows)
        page += 1


def _shared_resume_state(cfg: Config, number: int, deadline: float) -> tuple[dict | None, dict | None]:
    try:
        return generation.shared_requeue_state(
            _requeue_rows(cfg, number, "comments", deadline),
            _resume_timeline(cfg, number, deadline), cfg.repo, number,
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise DecisionError("provider returned invalid shared requeue history", "provider_unavailable") from exc


def _pending_resume(cfg: Config, number: int, deadline: float) -> dict | None:
    _, pending = _shared_resume_state(cfg, number, deadline)
    return pending if pending and pending["intent"] == "resume" else None


def _requeue_pr(cfg: Config, number: int, deadline: float) -> int | None:
    branch = f"agent/{number}"
    prs = _read_json(cfg, [
        "gh", "pr", "list", "--repo", cfg.repo, "--state", "open", "--head", branch,
        "--json", "number,headRefName,isCrossRepository",
    ], deadline)
    if not isinstance(prs, list) or any(not isinstance(row, dict) for row in prs):
        raise DecisionError("provider returned invalid open PRs", "provider_unavailable")
    matches = [row["number"] for row in prs if row.get("headRefName") == branch and not row.get("isCrossRepository")]
    return matches[0] if len(matches) == 1 else None


def _requeue_intent(
    cfg: Config, number: int, actor: str, proposal_id: str, intent: str, election: str | None,
    *, pr: int | None = None,
) -> dict:
    shared = {
        "repository": cfg.repo, "ticket": number, "actor": actor,
        "decision": proposal_id, "intent": intent,
    }
    if election:
        shared["election"] = election
    if pr is not None:
        shared["pr"] = pr
    return _command_step(
        "requeue_intent",
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body",
         generation.SHARED_PREFIX + json.dumps(shared)],
    )


def _lift_pr_hold(
    cfg: Config, request: dict, target: dict, actor: str, deadline: float,
) -> tuple[dict, dict] | str:
    if (target["state"] != "OPEN" or target["ticket"] is None or target["base"] != cfg.main
            or not (target["draft"] or "factory-held" in target["labels"])):
        raise DecisionError(
            "lift requires an open agent/<n> PR targeting main that is draft or factory-held",
            "precondition_failed",
        )
    request["ready"] = True
    if "factory-held" in target["labels"]:
        request["remove"] = ["factory-held"]
    issue, raw = _issue_target(cfg, target["ticket"], deadline)
    if issue["state"] != "OPEN":
        return "linked issue is closed"
    if LABEL_HUMAN in issue["labels"]:
        return "linked issue is ready-for-human"
    number = issue["number"]
    resume = {"op": "issue", "number": number, "add": [LABEL_AGENT]}
    pending = None
    if LABEL_AGENT not in issue["labels"]:
        pending = _pending_resume(cfg, number, deadline)
        if not pending:
            return "linked issue lacks ready-for-agent and has no pending resume"
        if pending["actor"].casefold() != actor.casefold():
            raise DecisionError(
                f"pending resume must be completed by @{pending['actor']}", "precondition_failed",
            )
    if not cfg.host_name and any(label.startswith("host:") for label in issue["labels"]):
        return "host configuration is missing"
    election, skipped = _resume_election(cfg, number, issue["assignees"], deadline, expired_only=True)
    if skipped:
        return skipped
    if pending:
        if pending.get("election") != election or pending.get("pr") != target["number"]:
            return "pending resume election does not match the current expired election"
        resume["resume_recovery"] = pending["decision"]
    else:
        _resume_timeline(cfg, number, deadline)
    resume["resume_election"] = election
    resume["resume_pr"] = target["number"]
    _sync_routing(resume, raw)
    return issue, resume


def _resume_unlabel(cfg: Config, number: int) -> dict:
    return _command_step("resume_unlabel", [
        "gh", "issue", "edit", str(number), "--repo", cfg.repo, "--remove-label", LABEL_AGENT,
    ])


def prepare(
    cfg: Config, requests: object, *, caller: str = "dashboard", action: dict | None = None, guard=None,
) -> dict:
    """Resolve and durably store one exact, expiring human-decision preview.

    `caller` is journaled on every event and receipt; `action` records the named
    action that compiled `requests`; `guard(target)` runs each action's
    preconditions against the exact target the proposal binds to.
    """
    if caller not in CALLERS:
        raise DecisionError(f"caller must be one of {sorted(CALLERS)}")
    lift = bool(action and action.get("name") == "lift_pr_hold")
    normalized = _normalize_requests(requests, lift=lift)
    deadline = time.monotonic() + PREPARE_SECONDS
    actor = _actor(cfg, deadline)
    proposal_id = secrets.token_hex(16)
    targets: list[dict] = []
    target_by_key: dict[tuple[str, int], tuple[dict, dict | None]] = {}
    locks: set[tuple[str, int | None]] = set()
    merge_lock = False
    steps: list[dict] = []
    effects: list[dict] = []
    resume = None
    skip_resume = None

    for index, request in enumerate(normalized):
        op, number = request["op"], request["number"]
        kind = "pr" if op == "pr" else "cleanup" if op == "cleanup" else "issue"
        key = (kind, number)
        if key not in target_by_key:
            if kind == "pr":
                target, raw = _pr_target(cfg, number, deadline)
            elif kind == "cleanup":
                issue, _ = _issue_target(cfg, number, deadline)
                if issue["assignees"] or (issue["state"] == "OPEN" and LABEL_AGENT in issue["labels"]):
                    raise DecisionError("cleanup target has live ownership or routing", "target_busy")
                target = {**_local_cleanup_target(cfg, number, deadline), "issue": issue}
                raw = None
            else:
                target, raw = _issue_target(cfg, number, deadline)
            target_by_key[key] = target, raw
            targets.append(target)
        target, raw = target_by_key[key]
        _prepare_action_request(
            cfg, request, target, action=action, guard=guard, deadline=deadline)
        if kind == "pr":
            if lift:
                lift_resume = _lift_pr_hold(cfg, request, target, actor, deadline)
                if isinstance(lift_resume, str):
                    skip_resume = lift_resume
                else:
                    resume = lift_resume
                merge_lock = True
            ticket = target.get("ticket") or number
            locks.add(("ticket", ticket))
            if LABEL_APPROVED in request.get("add", []) or LABEL_APPROVED in request.get("remove", []):
                merge_lock = True
        else:
            locks.add(("ticket", number))
            if op == "cleanup":
                merge_lock = True
        if op == "issue":
            _sync_routing(request, raw)
        planned = _plan_request(cfg, request, actor, target, raw)
        if action and action.get("name") == "requeue_agent":
            remaining = [login for login in target["assignees"] if login.casefold() != actor.casefold()]
            intent = action["args"].get("intent", "resume")
            pr = _requeue_pr(cfg, number, deadline)
            election = (_requeue_election(cfg, number, remaining or target["assignees"], deadline)
                        if cfg.host_name and (pr or intent == "resume") else None)
            if pr:
                request["requeue_pr"] = pr
            if pr or election or remaining or any(
                label.startswith("host:") for label in request.get("add", []) + target["labels"]
            ):
                steps.append({
                    **_requeue_intent(cfg, number, actor, proposal_id, intent, election, pr=pr),
                    "request": index,
                })
        steps.extend({**step, "request": index} for step in planned)
        effects.append({"request": index, **_effect(request, actor, target)})
        if kind == "pr" and skip_resume:
            effects[-1]["changes"].append(f"Skip issue resume: {skip_resume}")

    if resume:
        issue, request = resume
        index = len(normalized)
        targets.append(issue)
        normalized.append(request)
        effects.append({"request": index, **_effect(request, actor, issue)})
        number = issue["number"]
        # GitHub does not emit a new labeled event for an already-present label.
        # Keep the PR held until the label cycle has run.
        release = _plan_request(cfg, request, actor, issue, None)
        if not request.get("resume_recovery"):
            release[:0] = [
                _requeue_intent(cfg, number, actor, proposal_id, "resume", request["resume_election"],
                                pr=request["resume_pr"]),
                _resume_unlabel(cfg, number),
            ]
        steps[:0] = [{**step, "request": index} for step in release]

    if merge_lock:
        locks.add(("merge", None))
    confirmation = secrets.token_urlsafe(24)
    now = _now()
    preview = {
        "proposal_id": proposal_id,
        "confirmation": confirmation,
        "actor": actor,
        "caller": caller,
        **({"action": action} if action is not None else {}),
        "targets": targets,
        "requests": normalized,
        "effects": effects,
        "expires_at": _format_time(now + timedelta(seconds=PROPOSAL_SECONDS)),
    }
    document = {
        "schema_version": 1,
        "repository": cfg.repo,
        "prepared_at": _format_time(now),
        "preview": preview,
        "steps": steps,
        "locks": [
            {"kind": kind, **({"number": number} if number is not None else {})}
            for kind, number in sorted(locks, key=lambda item: (item[0] != "merge", item[1] or 0))
        ],
    }
    directory = _state_dir(cfg, "decisions", create=True)
    try:
        # Refuse a target already known to be live; apply takes the same locks again.
        with _coordination_locks(cfg, document["locks"]):
            _store_artifact(directory, _artifact_name("proposal", proposal_id), document)
    finally:
        os.close(directory)
    try:
        _journal(cfg, document, "prepared")
    except OSError:
        pass
    return preview


def _load_proposal(directory: int, proposal_id: str) -> dict:
    document = _read_artifact(directory, _artifact_name("proposal", proposal_id))
    preview = document.get("preview") if isinstance(document, dict) else None
    if (
        document.get("schema_version") != 1
        or not isinstance(document.get("repository"), str)
        or not isinstance(preview, dict)
        or preview.get("proposal_id") != proposal_id
        or not isinstance(preview.get("confirmation"), str)
        or not isinstance(preview.get("actor"), str)
        or not isinstance(preview.get("targets"), list)
        or not isinstance(preview.get("requests"), list)
        or not isinstance(preview.get("effects"), list)
        or _parse_time(preview.get("expires_at")) is None
        or not isinstance(document.get("steps"), list)
        or not isinstance(document.get("locks"), list)
    ):
        raise DecisionError("stored proposal is invalid", "unsafe_storage")
    return document


def _lock_file(directory: int, name: str) -> int:
    try:
        for _ in range(_LOCK_OPEN_ATTEMPTS):
            try:
                # Not plain O_CREAT: on Darwin the loser of two concurrent O_CREAT opens
                # of one new name was observed to get ENOENT; with O_EXCL it gets EEXIST.
                fd = os.open(name, _LOCK_FLAGS | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                break
            except FileExistsError:
                pass
            try:
                fd = os.open(name, _LOCK_FLAGS, dir_fd=directory)
                break
            except FileNotFoundError as exc:
                vanished = exc  # Removed after EEXIST: create it again, a bounded number of times.
        else:
            raise vanished
    except OSError as exc:
        raise DecisionError("decision lock is unavailable", "storage_unavailable") from exc
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o022
    ):
        os.close(fd)
        raise DecisionError("decision lock is unsafe", "unsafe_storage")
    return fd


def _prepare_action_request(cfg, request, target, action, guard, deadline):
    if guard is not None:
        guard(target)
    if not action or action.get("name") not in {"requeue_agent"} or any(
        label.startswith("host:") for label in target["labels"]
    ):
        return
    # Shared provider history, not the MCP host's potentially older local journal.
    # Project before capture and cap each page, not the ticket's complete history.
    events = []
    page = 1
    while True:
        rows = _read_json(cfg, [
            "gh", "api", "--hostname", "github.com", "--method", "GET",
            f"repos/{cfg.repo}/issues/{request['number']}/events",
            "-f", "per_page=100", "-f", f"page={page}",
            "--jq", ('if type == "array" and all(.[]; type == "object") '
                     'then map({event, label: {name: .label.name}}) '
                     'else error("invalid issue events") end'),
        ], deadline)
        if not isinstance(rows, list):
            raise DecisionError("provider returned invalid issue events", "provider_unavailable")
        if not rows:
            break
        events.extend(rows)
        page += 1
    pins = set()
    for row in reversed(events):
        if not isinstance(row, dict):
            raise DecisionError("provider returned invalid issue event", "provider_unavailable")
        kind = row.get("event")
        if kind not in {"labeled", "unlabeled"}:
            continue
        label = row.get("label")
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            raise DecisionError("provider returned invalid label event", "provider_unavailable")
        name = label["name"]
        if (kind, name) == ("labeled", LABEL_HUMAN):
            # Named requeue alone may restore provider-observed host labels after
            # generic request normalization; the exact additions stay in the preview.
            request["add"].extend(sorted(pins))
            return
        if name.startswith("host:"):
            {
                "labeled": pins.discard,
                "unlabeled": pins.add,
            }.get(kind)(name)


@contextmanager
def _proposal_lock(directory: int, proposal_id: str, deadline: float):
    fd = _lock_file(directory, f"apply-{proposal_id}.lock")
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DecisionError("another apply is still running", "conflict") from None
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def _coordination_locks(cfg: Config, locks: list[dict]):
    directory = _state_dir(cfg, "locks", create=True)
    held = []
    try:
        for lock in locks:
            kind = lock.get("kind") if isinstance(lock, dict) else None
            number = lock.get("number") if isinstance(lock, dict) else None
            if kind == "merge" and set(lock) == {"kind"}:
                name = "merge.lock"
            elif kind == "ticket" and set(lock) == {"kind", "number"} and type(number) is int and number > 0:
                name = f"{number}.lock"
            else:
                raise DecisionError("stored coordination scope is invalid", "unsafe_storage")
            fd = _lock_file(directory, name)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                raise DecisionError("target has a live claim or merge operation", "target_busy") from exc
            held.append(fd)
        yield
    finally:
        for fd in reversed(held):
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        os.close(directory)


def _live_target(cfg: Config, target: dict, deadline: float) -> dict:
    kind, number = target.get("kind"), target.get("number")
    if kind == "issue":
        return _issue_target(cfg, number, deadline)[0]
    if kind == "pr":
        return _pr_target(cfg, number, deadline)[0]
    if kind == "cleanup":
        return {
            **_local_cleanup_target(cfg, number, deadline),
            "issue": _issue_target(cfg, number, deadline)[0],
        }
    raise DecisionError("stored target scope is invalid", "unsafe_storage")


def _journal(cfg: Config, document: dict, status: str, *, result: dict | None = None) -> None:
    preview = document["preview"]
    row = {
        "at": _format_time(_now()),
        "event": "human-decision",
        "schema_version": 1,
        "decision_id": preview["proposal_id"],
        "proposal_id": preview["proposal_id"],
        "repository": cfg.repo,
        "actor": preview["actor"],
        "caller": preview.get("caller"),
        **({"action": preview["action"]} if preview.get("action") else {}),
        "targets": preview["targets"],
        "request": preview["requests"][0] if len(preview["requests"]) == 1 else {"batch": preview["requests"]},
        "requests": preview["requests"],
        "status": status,
    }
    if result is not None:
        row["receipt"] = {
            "status": result["status"],
            "steps": result["steps"],
            **({"error": result["error"]} if result.get("error") else {}),
        }
    for target in preview["targets"]:
        key = "pr" if target["kind"] == "pr" else "ticket"
        lifecycle.append(cfg.factory / "events.jsonl", {**row, key: target["number"]})


def _sanitize_output(result: subprocess.CompletedProcess[str]) -> str:
    text = (result.stdout + result.stderr).strip()[-OUTPUT_CAP:]
    return _SECRET.sub("[credential withheld]", text)


def _mutation(cfg: Config, step: dict, deadline: float) -> dict:
    env = _environment(cfg)
    if step.get("action") == "triage":
        env = {key: value for key, value in env.items() if not key.startswith("PYTHON")}
        env.update({
            "PYTHONPATH": str(_PACKAGE_ROOT),
            "PYTHONSAFEPATH": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            # triage posts as the dispatcher; under the human identity its guard refuses
            **cfg.install.get("dispatch_env", {}),
        })
    try:
        result = _run(
            step["argv"],
            env=env,
            cwd=Path(step["cwd"]) if step.get("cwd") else None,
            timeout=_timeout(deadline),
            cap=OUTPUT_CAP,
        )
    except _AmbiguousCommand as exc:
        raise _AmbiguousCommand(str(exc)) from exc
    output = _sanitize_output(result)
    if result.returncode:
        raise _AmbiguousCommand(
            output or f"command exited {result.returncode} without proving whether its effect occurred",
        )
    return {
        "request": step["request"],
        "action": step["action"],
        "status": "applied",
        "ok": True,
        "output": output,
    }


def _resume_decision(request: dict, proposal_id: str) -> str | None:
    return request.get("resume_recovery") or (proposal_id if request.get("resume_pr") else None)


def _resume_confirmed(
    cfg: Config, request: dict, decision: str, actor: str, deadline: float,
) -> bool:
    shared, _ = _shared_resume_state(cfg, request["number"], deadline)
    return bool(
        shared and shared["decision"] == decision and shared["intent"] == "resume"
        and shared["actor"].casefold() == actor.casefold()
        and shared.get("election") == request.get("resume_election")
        and shared.get("pr") == request["resume_pr"]
    )


def _restore_resume_label(
    cfg: Config, step: dict, request: dict, decision: str, actor: str,
    deadline: float, results: list[dict], *, compensate: bool,
) -> None:
    try:
        results.append(_mutation(cfg, step, deadline))
    except _AmbiguousCommand as exc:
        if not compensate:
            raise
        results.append({
            "request": step["request"], "action": step["action"],
            "status": "uncertain", "ok": False, "output": str(exc),
        })
        step = {**step, "action": "resume_compensate"}
        try:
            if _actor(cfg, deadline).casefold() != actor.casefold():
                raise _AmbiguousCommand("authenticated actor changed before resume compensation")
            results.append(_mutation(cfg, step, deadline))
        except (DecisionError, _AmbiguousCommand) as retry:
            results.append({
                "request": step["request"], "action": step["action"],
                "status": "uncertain", "ok": False, "output": str(retry),
            })
            raise _AmbiguousCommand("compensating re-add did not establish that ready-for-agent was restored") from retry

    issue, _ = _issue_target(cfg, request["number"], deadline)
    if (issue["state"] != "OPEN" or LABEL_AGENT not in issue["labels"] or LABEL_HUMAN in issue["labels"]
            or not _resume_confirmed(cfg, request, decision, actor, deadline)):
        raise _AmbiguousCommand("ready-for-agent restoration was not confirmed by the resume timeline")


def _withdraw_approval(cfg: Config, target: dict, deadline: float) -> None:
    step = {
        "argv": [
            "gh", "pr", "edit", str(target["number"]), "--repo", cfg.repo,
            "--remove-label", LABEL_APPROVED,
        ],
        "cwd": None,
    }
    result = _run(
        step["argv"], env=_environment(cfg), cwd=None, timeout=_timeout(deadline), cap=OUTPUT_CAP,
    )
    if result.returncode:
        raise _AmbiguousCommand("stale approval could not be withdrawn")


def _approve(cfg: Config, step: dict, deadline: float) -> dict:
    target = step["target"]
    _approval_policy(cfg, target)
    add = {
        **step,
        "argv": [
            "gh", "pr", "edit", str(target["number"]), "--repo", cfg.repo,
            "--add-label", LABEL_APPROVED,
        ],
        "cwd": None,
    }
    receipt = _mutation(cfg, add, deadline)
    try:
        fresh = _pr_target(cfg, target["number"], deadline)[0]
    except DecisionError as exc:
        raise _AmbiguousCommand("approval result could not be revalidated") from exc
    try:
        _approval_policy(cfg, fresh)
        if (
            fresh.get("head") != target.get("head")
            or LABEL_APPROVED not in fresh.get("labels", [])
        ):
            raise DecisionError("PR changed while approval was applied", "stale_target")
    except (DecisionError, OSError) as exc:
        _withdraw_approval(cfg, target, deadline)
        raise _FailedStep("approval revalidation failed; approval label withdrawn") from exc
    try:
        lifecycle.append(cfg.factory / "events.jsonl", {
            "at": _format_time(_now()),
            "event": "approved",
            "ticket": target["ticket"],
            "pr": target["number"],
            "head": target["head"],
            "gate_head": target["head"],
            "review_head": target["head"],
            "actor": step.get("actor"),
            "source": {"mcp": "mcp"}.get(step.get("caller"), "human-decision"),
        })
    except OSError as exc:
        try:
            _withdraw_approval(cfg, target, deadline)
        except (DecisionError, _AmbiguousCommand):
            raise _AmbiguousCommand("approval audit failed and label withdrawal is uncertain") from exc
        raise _FailedStep("approval audit failed; approval label withdrawn") from exc
    try:
        from factory import results

        results.retain(
            cfg, target["ticket"], target["head"], lifecycle.read_events(cfg.factory / "events.jsonl"),
        )
    except (OSError, ValueError, TypeError):
        pass
    return receipt


def _receipt_value(document: dict, status: str, steps: list[dict], started_at: str, error: str | None = None) -> dict:
    preview = document["preview"]
    value = {
        "schema_version": 1,
        "proposal_id": preview["proposal_id"],
        "repository": document["repository"],
        "actor": preview["actor"],
        "caller": preview.get("caller"),
        **({"action": preview["action"]} if preview.get("action") else {}),
        "status": status,
        "ok": status == "success",
        "targets": preview["targets"],
        "requests": preview["requests"],
        "effects": preview["effects"],
        "started_at": started_at,
        "completed_at": _format_time(_now()),
        "steps": steps,
    }
    if error:
        value["error"] = error
    return value


def _uncertain_after_intent(document: dict, intent: dict) -> dict:
    return _receipt_value(
        document,
        "uncertain",
        [],
        intent.get("started_at") if isinstance(intent.get("started_at"), str) else _format_time(_now()),
        "A durable intent exists without a receipt. An external effect may have occurred; it was not retried.",
    )


def apply(cfg: Config, proposal_id: str, confirmation: object) -> dict:
    """Apply one stored proposal once; replay returns its immutable receipt."""
    directory = _state_dir(cfg, "decisions", create=False)
    deadline = time.monotonic() + APPLY_SECONDS
    try:
        # Validate existence and identifier before deriving a lock filename.
        _load_proposal(directory, proposal_id)
        with _proposal_lock(directory, proposal_id, deadline):
            document = _load_proposal(directory, proposal_id)
            preview = document["preview"]
            if document["repository"] != cfg.repo:
                raise DecisionError("proposal repository scope changed", "scope_changed")
            if not isinstance(confirmation, str) or not secrets.compare_digest(
                confirmation, preview["confirmation"],
            ):
                raise DecisionError("confirmation does not match the stored proposal", "confirmation_refused")
            stored = _read_artifact(
                directory, _artifact_name("receipt", proposal_id), missing=True,
            )
            if stored is not None:
                return stored
            intent = _read_artifact(
                directory, _artifact_name("intent", proposal_id), missing=True,
            )
            if intent is not None:
                result = _uncertain_after_intent(document, intent)
                _store_artifact(directory, _artifact_name("receipt", proposal_id), result)
                try:
                    _journal(cfg, document, "uncertain", result=result)
                except OSError:
                    pass
                return result
            expires = _parse_time(preview["expires_at"])
            if expires is None or _now() >= expires:
                raise DecisionError("proposal expired; prepare a fresh decision", "expired")

            with _coordination_locks(cfg, document["locks"]):
                actor = _actor(cfg, deadline)
                if actor.casefold() != preview["actor"].casefold():
                    raise DecisionError("authenticated actor changed after prepare", "stale_actor")
                for target in preview["targets"]:
                    if _live_target(cfg, target, deadline) != target:
                        raise DecisionError("target changed after prepare", "stale_target")
                if (preview.get("action", {}).get("name") == "lift_pr_hold"
                        and not any(_resume_decision(request, proposal_id) for request in preview["requests"])):
                    for target in preview["targets"]:
                        if target["kind"] != "pr":
                            continue
                        issue, _ = _issue_target(cfg, target["ticket"], deadline)
                        if LABEL_AGENT not in issue["labels"] and _pending_resume(cfg, issue["number"], deadline):
                            raise DecisionError("cannot apply a PR-only lift while the linked issue has a pending resume",
                                                "stale_target")
                for request in preview["requests"]:
                    recovery = request.get("resume_recovery")
                    election = request.get("resume_election")
                    if (pr := request.get("requeue_pr")) and _requeue_pr(cfg, request["number"], deadline) != pr:
                        raise DecisionError("open agent PR changed after prepare", "stale_target")
                    if not request.get("resume_pr"):
                        continue
                    issue = next(target for target in preview["targets"]
                                 if target["kind"] == "issue" and target["number"] == request["number"])
                    current, skipped = _resume_election(
                        cfg, issue["number"], issue["assignees"], deadline, expired_only=True,
                    )
                    if skipped or current != election:
                        raise DecisionError("host election changed after prepare", "stale_target")
                    if recovery:
                        pending = _pending_resume(cfg, request["number"], deadline)
                        if (not pending or pending["decision"] != recovery
                                or pending.get("election") != election
                                or pending.get("pr") != request["resume_pr"]
                                or pending["actor"].casefold() != actor.casefold()):
                            raise DecisionError("pending resume changed after prepare", "stale_target")
                    else:
                        _resume_timeline(cfg, issue["number"], deadline)
                for step in document["steps"]:
                    if step.get("kind") == "approve":
                        _approval_policy(cfg, step["target"])
                started_at = _format_time(_now())
                intent = {
                    "schema_version": 1,
                    "proposal_id": proposal_id,
                    "repository": cfg.repo,
                    "actor": actor,
                    "targets": preview["targets"],
                    "requests": preview["requests"],
                    "effects": preview["effects"],
                    "started_at": started_at,
                }
                _store_artifact(directory, _artifact_name("intent", proposal_id), intent)
                try:
                    _journal(cfg, document, "started")
                except OSError as exc:
                    result = _receipt_value(
                        document, "failure", [], started_at,
                        "Durable intent journal failed; no external effect was attempted.",
                    )
                    _store_artifact(directory, _artifact_name("receipt", proposal_id), result)
                    raise DecisionError(result["error"], "intent_unavailable") from exc

                step_results: list[dict] = []
                status, error = "success", None
                for step in document["steps"]:
                    try:
                        if step.get("kind") == "approve":
                            step = {**step, "actor": actor, "caller": preview.get("caller")}
                            step_results.append(_approve(cfg, step, deadline))
                        elif step.get("kind") == "command":
                            request = preview["requests"][step["request"]]
                            decision = _resume_decision(request, proposal_id)
                            if decision and step["action"] == "issue_edit":
                                compensate = bool(step_results and step_results[-1]["action"] == "resume_unlabel"
                                                  and step_results[-1]["ok"])
                                _restore_resume_label(
                                    cfg, step, request, decision, actor, deadline, step_results,
                                    compensate=compensate,
                                )
                            else:
                                step_results.append(_mutation(cfg, step, deadline))
                        else:
                            raise _FailedStep("stored action kind is invalid")
                    except _FailedStep as exc:
                        step_results.append({
                            "request": step.get("request"),
                            "action": step.get("action", "unknown"),
                            "status": "failed",
                            "ok": False,
                            "output": str(exc),
                        })
                        status = "partial" if any(item["ok"] for item in step_results) else "failure"
                        error = "Decision stopped at the first failed effect."
                        break
                    except (DecisionError, _AmbiguousCommand) as exc:
                        step_results.append({
                            "request": step.get("request"),
                            "action": step.get("action", "unknown"),
                            "status": "uncertain",
                            "ok": False,
                            "output": str(exc),
                        })
                        status = "uncertain"
                        error = ("Resume was not confirmed; the PR was not lifted."
                                 if step.get("action") == "issue_edit" and
                                 _resume_decision(preview["requests"][step["request"]], proposal_id)
                                 else "The last external effect is uncertain and was not retried.")
                        break
                result = _receipt_value(document, status, step_results, started_at, error)
                _store_artifact(directory, _artifact_name("receipt", proposal_id), result)
                try:
                    _journal(cfg, document, status, result=result)
                except OSError:
                    pass
                return result
    finally:
        os.close(directory)


def _pending_receipt(document: dict, status: str, error: str | None = None) -> dict:
    preview = document["preview"]
    result = {
        "schema_version": 1,
        "proposal_id": preview["proposal_id"],
        "repository": document["repository"],
        "actor": preview["actor"],
        "caller": preview.get("caller"),
        **({"action": preview["action"]} if preview.get("action") else {}),
        "status": status,
        "ok": False,
        "targets": preview["targets"],
        "requests": preview["requests"],
        "effects": preview["effects"],
        "steps": [],
    }
    if error:
        result["error"] = error
    return result


def _observed_target(cfg: Config, target: dict, deadline: float) -> dict:
    kind, number = target["kind"], target["number"]
    if kind == "cleanup":
        issue = _issue_target(cfg, number, deadline)[0]
        try:
            actual = _local_cleanup_target(cfg, number, deadline)
        except DecisionError as exc:
            if exc.code == "stale_target":
                return {
                    "kind": "cleanup",
                    "number": number,
                    "worktree": None,
                    "branch": False,
                    "issue": issue,
                }
            raise
        return {**actual, "issue": issue}
    return _live_target(cfg, target, deadline)


def _postcondition(request: dict, actor: str, actual: dict | None) -> dict:
    evidence: list[str] = []
    checks: list[bool] = []
    op = request["op"]
    if actual is None:
        return {"status": "unknown", "evidence": ["target observation unavailable"]}
    if op in {"issue", "pr"}:
        labels = set(actual.get("labels", []))
        if request.get("ready"):
            ready = not actual["draft"] and "factory-held" not in labels and actual["state"] == "OPEN"
            checks.append(ready)
            evidence.append("pull request is ready and unheld" if ready else "pull request is not ready or still held")
        for label in request.get("add", []):
            checks.append(label in labels)
            evidence.append(f"label {label} is {'present' if label in labels else 'absent'}")
        for label in request.get("remove", []):
            checks.append(label not in labels)
            evidence.append(f"label {label} is {'absent' if label not in labels else 'present'}")
        assignees = {login.casefold() for login in actual.get("assignees", [])}
        if request.get("assign"):
            checks.append(actor.casefold() in assignees)
            evidence.append(f"authenticated actor assignment is {'present' if actor.casefold() in assignees else 'absent'}")
        if request.get("unassign"):
            checks.append(actor.casefold() not in assignees)
            evidence.append(f"authenticated actor assignment is {'absent' if actor.casefold() not in assignees else 'present'}")
        if request.get("close"):
            checks.append(actual.get("state") == "CLOSED")
            evidence.append(f"issue state is {actual.get('state', 'unknown')}")
        if request.get("comment", "").strip():
            evidence.append("comment identity was not collected; comment postcondition is unknown")
    elif op == "cleanup":
        checks.append(actual.get("worktree") is None and not actual.get("branch"))
        evidence.append("fixed worktree and branch are absent" if checks[-1] else "fixed worktree or branch remains")
    elif op == "outcome":
        evidence.append("canonical comment identity was not collected; attestation postcondition is unknown")
    else:
        evidence.append("triage target state is observed, but its model-selected postcondition is not inferred")
    status = "unknown" if not checks else "satisfied" if all(checks) else "not_satisfied"
    if any("unknown" in item for item in evidence) and status == "satisfied":
        status = "partial"
    return {"status": status, "evidence": evidence}


def _observe(cfg: Config, document: dict) -> dict:
    deadline = time.monotonic() + PREPARE_SECONDS
    observed_at = _format_time(_now())
    actual: dict[tuple[str, int], dict | None] = {}
    targets, errors = [], []
    for target in document["preview"]["targets"]:
        key = (target["kind"], target["number"])
        try:
            value = _observed_target(cfg, target, deadline)
            actual[key] = value
            targets.append(value)
        except DecisionError as exc:
            actual[key] = None
            errors.append({"target": {"kind": key[0], "number": key[1]}, "code": exc.code})
    postconditions = []
    for index, request in enumerate(document["preview"]["requests"]):
        kind = "pr" if request["op"] == "pr" else "cleanup" if request["op"] == "cleanup" else "issue"
        number = request["number"]
        condition = _postcondition(request, document["preview"]["actor"], actual.get((kind, number)))
        if decision := _resume_decision(request, document["preview"]["proposal_id"]):
            try:
                confirmed = _resume_confirmed(cfg, request, decision, document["preview"]["actor"], deadline)
            except DecisionError:
                condition["status"] = "partial" if condition["status"] == "satisfied" else condition["status"]
                condition["evidence"].append("resume decision confirmation is unknown")
            else:
                if not confirmed:
                    condition["status"] = "not_satisfied"
                condition["evidence"].append(
                    "resume decision is timeline-confirmed" if confirmed else "resume decision is not timeline-confirmed"
                )
        postconditions.append({"request": index, **condition})
    return {
        "observed_at": observed_at,
        "targets": targets,
        "postconditions": postconditions,
        "errors": errors,
        "interpretation": (
            "Observed labels and assignments are target state only. They do not establish that a worker ran, "
            "a pull request merged, or an outcome was delivered."
        ),
    }


def receipt(cfg: Config, proposal_id: str, observe: bool = False) -> dict:
    """Retrieve a durable receipt, optionally with a fresh separate target observation."""
    if type(observe) is not bool:
        raise DecisionError("observe must be boolean")
    directory = _state_dir(cfg, "decisions", create=False)
    try:
        document = _load_proposal(directory, proposal_id)
        if document["repository"] != cfg.repo:
            raise DecisionError("proposal repository scope changed", "scope_changed")
        result = _read_artifact(
            directory, _artifact_name("receipt", proposal_id), missing=True,
        )
        if result is None:
            intent = _read_artifact(
                directory, _artifact_name("intent", proposal_id), missing=True,
            )
            result = (
                _uncertain_after_intent(document, intent)
                if intent is not None
                else _pending_receipt(document, "prepared")
            )
        if observe:
            result = {**result, "observation": _observe(cfg, document)}
        return result
    finally:
        os.close(directory)
