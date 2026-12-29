"""Factory worker for trusted Chat Completions endpoints or a Codex subscription.

The harness owns the workflow steps: the model's shell is sandboxed and its file changes are
reverted, and the harness commits, runs the gate and writes the result and handoff."""

import argparse
import base64
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import uuid
from contextlib import closing, suppress
from datetime import UTC, datetime
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.request import Request, urlopen

from factory import __version__, config, native_sandbox

OUTPUT_LIMIT = 32_768
READ_LIMIT = OUTPUT_LIMIT - 128  # Leaves room for the line that says what `read_file` showed.
# The dispatcher's watchdog (`exit_grace`) stops a worker whose log stays quiet after a commit.
GATE_PROGRESS = 30
PROVIDER_ERRORS = (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError)
SECTION = re.compile(r"(?m)^## (.+) (?:failure|failing tests|proof|test evidence|output)$")
INSTRUCTIONS = """\
You are working on a Factory ticket in a git worktree. These rules replace what the ticket \
text says about `git commit`, running the gate and writing the handoff:
- Change files only with `write_file`, `edit` and `delete_file`. Files changed by shell commands \
are reverted.
- The shell has no network and cannot write to git.
- Commit with `commit`. On a bug ticket, commit the reproducing test first, then the fix in a \
separate commit.
- Do not run the gate or write the handoff; the harness does both.
- `check` runs a single repository check quickly; `finish` runs the whole gate.
- Call `finish` when done: it runs the gate and returns failures for you to fix. Call `blocked` \
when the ticket cannot be done as scoped."""
REMINDER = ("Call `finish` when the work is done, or `blocked` when the ticket cannot be done "
            "as scoped.")
RUN = str(uuid.uuid4())  # One process is one run; requests sharing it reuse the prompt cache.
LONG = ("Your reply was cut off at the output limit, so nothing in it was used. Reply again "
        "with smaller tool calls: change an existing file with `edit` instead of rewriting it "
        "with `write_file`, and keep any text short.")
CUT = ("\n[cut to fit the context window: ask again with a line range (`read_file`) or a "
       "narrower command]")
DROPPED = ("The earlier conversation was dropped at the context limit. Nothing read or run "
           "before is available: read a file again before changing it. What the harness "
           "observed:")


class Stop(Exception):
    """Ends the run; args are (disposition, detail)."""


def _tool(name: str, description: str, *fields: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {
            "type": "object", "required": fields, "additionalProperties": False,
            "properties": {key: {"type": "string"} for key in fields},
        },
    }}


TOOLS = [
    _tool("shell", "Run a shell command in the worktree, sandboxed: no network, read-only git, "
          "and files it changes are reverted. Returns exit code and output.", "command"),
    _tool("read_file", "Read a UTF-8 file in the worktree. `start` and `end`: 1-based inclusive "
          'line numbers, "" for the beginning / the end. Each line is shown as its number, a '
          "tab, then the line. The number and tab are not part of the file: leave them out of "
          "`edit`'s `old`.", "path", "start", "end"),
    _tool("write_file", "Create or replace a UTF-8 file in the worktree.", "path", "content"),
    _tool("edit", "Replace `old`, which must occur exactly once in the file, with `new`.",
          "path", "old", "new"),
    _tool("delete_file", "Delete a file in the worktree. A rename is `write_file` of the new "
          "path, then `delete_file` of the old one.", "path"),
    _tool("commit", "Commit the files changed with write_file, edit and delete_file.", "message"),
    _tool("check", "Run one of the repository's gate checks by `name` (its lint or test check, "
          "for example) on the files as they are now, committed or not. Returns its status and, "
          "when it fails, its output. An unknown name lists the names.", "name"),
    _tool("finish", "Declare the work done. The harness commits, runs the gate and returns its "
          'failures to fix. `unverified`: what is still unverified, "" for nothing. '
          '`repro_test`: the reproducing test\'s ID on a bug ticket, otherwise "".',
          "summary", "unverified", "repro_test"),
    _tool("blocked", "Stop: the ticket cannot be done as scoped. `detail`: why.", "detail"),
]


def _shell(argv: list[str]) -> str:
    with subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, process_group=0,
    ) as proc:
        try:
            output = proc.stdout.read(OUTPUT_LIMIT + 1)
            while proc.stdout.read(65536):  # Drain verbose commands without buffering the rest.
                pass
            code = proc.wait()
        finally:
            # On deadline or dispatcher termination, stop the shell's children too.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    return f"exit {code}\n{output.decode('utf-8', errors='replace')}"


def _read(path: Path, start: str, end: str) -> str:
    first, last = int(start or 1), int(end or sys.maxsize)
    if not 1 <= first <= last:
        raise ValueError("`start` and `end` must be line numbers, 1 <= start <= end")
    shown, size, total, cut = [], 0, 0, False
    with path.open(encoding="utf-8") as stream:
        for total, line in enumerate(stream, 1):  # Counts every line; keeps only the shown ones.
            if cut or not first <= total <= last:
                continue
            entry = f"{total}\t{line}"
            # ponytail: a first line longer than the limit is cut by `result`, trailer and all.
            cut = bool(shown) and size + len(entry) > READ_LIMIT
            if not cut:
                shown.append(entry)
                size += len(entry)
    text = "".join(shown)
    if cut or start or end:
        if text and not text.endswith("\n"):
            text += "\n"
        span = f"lines {first}-{first + len(shown) - 1}" if shown else "no lines"
        text += f"[shown: {span}; the file has {total} lines]"
    return text


def _git(*args: str) -> subprocess.CompletedProcess:
    # Paths are file names, never patterns: `a*` must not also select `ab`.
    return subprocess.run(["git", "--literal-pathspecs", *args], stdin=subprocess.DEVNULL,
                          capture_output=True, check=False)


def _deliverable(path: str) -> bool:
    return path != ".factory-prompt.md" and not path.startswith(".factory/")


def _status() -> dict[str, str]:
    """Deliverable paths that differ from HEAD, with their two-letter status."""
    out = _git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").stdout
    entries = (os.fsdecode(entry) for entry in out.split(b"\0") if entry)
    return {entry[3:]: entry[:2] for entry in entries if _deliverable(entry[3:])}


def _ignored() -> set[str]:
    """Untracked files that ignore rules keep out of `git status`."""
    listed = [{os.fsdecode(path) for path in _git("ls-files", "--others", "-z", *rules)
               .stdout.split(b"\0") if path} for rules in ((), ("--exclude-standard",))]
    return {path for path in listed[0] - listed[1] if _deliverable(path)}


def _factory_dir() -> Path:
    target = Path(".factory")
    if target.is_symlink():  # The shell may have pointed it outside the worktree.
        target.unlink()
    target.mkdir(exist_ok=True)
    return target


def _remove(target: Path) -> None:
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)


def _quote(text: str) -> str:
    # Model text is quoted so it cannot add a `Repro test:` line or an `## Unverified` heading.
    return "\n".join(f"> {line}" for line in text.splitlines())


def _text(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def _arguments(function: dict) -> dict:
    """A tool call's arguments as the session file shows them; {} when they are not an object."""
    try:
        arguments = json.loads(function["arguments"])
    except (KeyError, TypeError, ValueError):
        return {}
    return arguments if isinstance(arguments, dict) else {}


def _usage(usage: object, prompt: str, completion: str) -> dict | None:
    """One response's token counts; None, or no cached count, when the endpoint gave none."""
    if not isinstance(usage, dict) or not all(
            type(usage.get(key)) is int for key in (prompt, completion)):
        return None
    counts = {"prompt_tokens": usage[prompt], "completion_tokens": usage[completion]}
    details = usage.get(f"{prompt}_details")
    if isinstance(details, dict) and type(details.get("cached_tokens")) is int:
        counts["cached_tokens"] = details["cached_tokens"]
    return counts


def _failures(report: str) -> tuple[list[str], str]:
    """A gate report's failed check names, and its status list plus those checks' sections."""
    first = SECTION.search(report)
    head = report[:first.start()] if first else report
    statuses = re.findall(r"(?m)^- (.+?): (\S.*)$", head)
    failed = [name for name, status in statuses if status.startswith("FAIL")]
    parts, keep = [f"- {name}: {status}" for name, status in statuses], False
    for part in re.split(r"(?m)^(?=## )", report[len(head):]):
        heading = SECTION.match(part)
        keep = heading[1] in failed if heading else keep  # Check output may hold `## ` lines.
        if keep:
            parts.append(part.rstrip())
    return failed, "\n".join(parts)


class Harness:
    def __init__(self, args: argparse.Namespace, number: int, title: str, prompt: str) -> None:
        self.args, self.number, self.title, self.prompt = args, number, title, prompt
        self.root = Path.cwd()
        # Worktree path -> bytes a file tool last wrote; None when a file tool deleted it.
        self.written: dict[str, bytes | None] = {}
        self.reverted: list[str] = []  # Not yet reported to the model.
        self.commits: list[str] = []
        self.runs: list[dict] = []
        self.turns = self.bare = self.restarts = 0
        self.failure = ""  # What the latest `check` or gate run returned, when it failed.
        self.summary = self.unverified = self.repro = self.fork = ""
        self.sandbox: list[str] = []
        self.protected = self.add_only = ()
        self.checks: list[str] = []  # The attempt gate's configured checks.
        self.signoff = False
        self.kept: set[str] | None = None  # Ignored files the shell did not make; set by setup.
        self.usage = dict.fromkeys(
            ("prompt_tokens", "completion_tokens", "cached_tokens", "responses"), 0)
        self.session = None  # The open session file, with --session-dir.

    def setup(self) -> None:
        try:
            self.sandbox = native_sandbox.argv(self.root)
            cfg = config.load()
            if self.args.session_dir:
                # Named and shaped like an OMP session, which is what the dispatcher, `factory
                # score` and `factory learn` read.
                at, session = datetime.now(UTC).isoformat(timespec="milliseconds"), uuid.uuid4()
                self.args.session_dir.mkdir(parents=True, exist_ok=True)
                name = f"{at.replace('+00:00', 'Z').replace(':', '-').replace('.', '-')}_{session}"
                self.session = (self.args.session_dir / f"{name}.jsonl").open("w", encoding="utf-8")
                self.log(type="session", version=3, id=str(session), cwd=str(self.root))
        except (native_sandbox.Unavailable, config.ConfigError, OSError) as exc:
            raise Stop("environment_failure", str(exc)) from None
        self.signoff = cfg.signoff
        self.kept = _ignored()
        self.checks = [check.name for check in cfg.checks if check.when == "attempt"]
        base = f"origin/{cfg.main}"  # The gate's default --base; its globs come from that ref.
        # Unreadable base config: no globs here, and the gate refuses it.
        with suppress(ValueError, AttributeError):
            source = _git("show", f"{base}:{config.CONFIG_NAME}").stdout.decode()
            gate = tomllib.loads(source).get("gate", {})
            self.protected = gate.get("protected_paths", ())
            self.add_only = gate.get("add_only_paths", ())
        self.fork = _git("merge-base", base, "HEAD").stdout.decode().strip() or base

    def log(self, **row) -> None:
        """One flushed line of the session file, so a killed run leaves a readable file."""
        if self.session:
            at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            self.session.write(json.dumps({**row, "timestamp": at}) + "\n")
            self.session.flush()

    def message(self, role: str, **fields) -> None:
        self.log(type="message", message={"role": role, **fields,
                                          "timestamp": int(time.time() * 1000)})

    def guard(self, rel: str) -> bool:
        """Refuse a path the file tools may not change; whether an add_only_paths glob has it."""
        parts = rel.lower().split("/")
        if ".git" in parts or parts == [".factory-prompt.md"] or (
                parts[0] == ".factory" and not rel.startswith(".factory/plans/")):
            raise ValueError(f"{rel} belongs to git or the harness and cannot be changed")
        if any(fnmatch.fnmatchcase(rel, glob) for glob in self.protected):
            raise ValueError(f"{rel} matches a protected_paths glob and cannot be changed")
        return any(fnmatch.fnmatchcase(rel, glob) for glob in self.add_only)

    def write(self, path: Path, rel: str, content: str) -> str:
        data = content.encode()
        if self.guard(rel):
            base = _git("show", f"{self.fork}:{rel}")
            lines = iter(data.splitlines(keepends=True))
            if base.returncode == 0 and not all(
                    line in lines for line in base.stdout.splitlines(keepends=True)):
                raise ValueError(f"{rel} matches an add_only_paths glob: lines may be added, "
                                 "existing lines cannot be removed or changed")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if not rel.startswith(".factory/"):
            self.written[rel] = data
        return "written"

    def delete(self, path: Path, rel: str) -> str:
        if self.guard(rel) and _git("cat-file", "-e", f"{self.fork}:{rel}").returncode == 0:
            raise ValueError(f"{rel} matches an add_only_paths glob and exists on the base "
                             "branch: it cannot be deleted")
        if not path.is_file():
            raise ValueError(f"{rel} is not an existing file")
        path.unlink()
        if not rel.startswith(".factory/"):
            self.written[rel] = None
        return "deleted"

    def reconcile(self) -> None:
        """Undo every change the file tools did not make."""
        if self.kept is None:  # Stopped during setup: nothing ran, so nothing is undone.
            return
        status = {path: state for path, state in _status().items() if path not in self.written}
        # The shell can edit ignore rules, so they do not decide what it may leave behind.
        # ponytail: a changed file that was already ignored (a venv, a cache) is not noticed;
        # hash them if the gate must not run what the shell put there.
        hidden = _ignored() - self.kept - self.written.keys()
        for path in [*hidden, *(path for path, state in status.items() if state == "??")]:
            _remove(self.root / path)
        tracked = [path for path, state in status.items() if state != "??"]
        if tracked:
            _git("checkout", "HEAD", "--", *tracked)
        self.reverted += status
        for path, data in self.written.items():
            target = self.root / path
            if data is None:
                # A directory there holds other paths, each reconciled under its own name.
                if not target.is_symlink() and not target.is_file():
                    continue
            else:
                with suppress(OSError):  # Unreadable is changed: the shell can chmod.
                    if (not target.is_symlink() and target.is_file()
                            and target.read_bytes() == data):
                        continue
            self.reverted.append(path)
            _remove(target)
            # Ignored paths escape `git status`: never write through a symlink planted there.
            if data is not None and target.parent.resolve() == target.parent:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)

    def commit(self, message: str) -> str:
        """Reconcile, then commit the tool-written paths that differ from HEAD."""
        self.reconcile()
        paths = [path for path in _status() if path in self.written]
        if not paths:
            return ""
        _git("add", "--", *paths)
        done = _git("commit", "-q", *(["-s"] if self.signoff else []), "-m", message)
        if done.returncode:
            output = (done.stdout + done.stderr).decode(errors="replace").strip()
            raise ValueError(f"git commit failed: {output}")
        self.commits.append(_git("log", "-1", "--format=%h %s").stdout.decode().strip())
        return self.commits[-1]

    def leftovers(self) -> None:
        self.commit(f"agent/{self.number}: {self.title}")

    def run_gate(self, what: str, name: str, *options: str) -> tuple[int, str]:
        """`factory gate` as the dispatcher starts it: its exit status and `.factory/<name>`.

        OSError when it could not start or wrote no report."""
        report = _factory_dir() / name
        report.unlink(missing_ok=True)
        cmd = [sys.executable, "-P", "-E", "-m", "factory", "gate", "--report", str(report)]
        paused = signal.alarm(0)  # --timeout bounds the model; the gate has its own timeouts.
        try:
            with subprocess.Popen([*cmd, *options], stdin=subprocess.DEVNULL) as proc:
                try:
                    while proc.poll() is None:
                        with suppress(subprocess.TimeoutExpired):
                            proc.wait(GATE_PROGRESS)
                            break
                        print(f"native worker: {what} still running", flush=True)
                finally:
                    proc.terminate()  # A stopped worker must not leave its gate behind.
        except OSError as exc:
            raise OSError(f"gate could not start: {exc}") from None
        finally:
            signal.alarm(paused)
            self.kept = _ignored()  # What the checks left (a venv, caches) stays.
        if not report.is_file():
            raise OSError(f"gate exited {proc.returncode} without writing {report}")
        return proc.returncode, report.read_text(encoding="utf-8", errors="replace")

    def gate(self, run: int, runs: int) -> tuple[int, str]:
        print(f"native worker: gate run {run} of {runs}", flush=True)
        try:
            return self.run_gate("gate", f"gate-report-{self.number}.md",
                                 *(["--bug", "--repro-test", self.repro] if self.repro else []))
        except OSError as exc:
            raise Stop("environment_failure", str(exc)) from None

    def check(self, name: str) -> str:
        """One configured check, run by the gate with every other check skipped."""
        if name not in self.checks:
            raise ValueError(f"unknown check `{name}`; the configured checks are: "
                             + (", ".join(self.checks) or "none"))
        self.reconcile()
        others = ["conflict-markers", "mutation-equivalents", "leak-scan",
                  *(other for other in self.checks if other != name)]
        _, report = self.run_gate(f"check {name}", f"check-{self.number}.md",
                                  "--skip", ",".join(others))
        failed, feedback = _failures(report)
        result = f"check {name} (every other check skipped)\n{feedback}"
        self.failure = result if failed else ""
        return result

    def finish(self, summary: str, unverified: str, repro: str) -> str:
        repro = repro.strip()
        if "\n" in repro or repro.startswith("-"):
            raise ValueError("repro_test must be one test ID")
        unverified = unverified.strip()
        # The dispatcher reads these words as "nothing unverified"; quoted, it would not.
        if unverified.rstrip(".").casefold() in {"none", "nothing", "n/a"}:
            unverified = ""
        self.summary, self.unverified, self.repro = summary.strip(), unverified, repro
        self.leftovers()
        run, runs = len(self.runs) + 1, self.args.gate_rounds + 1
        code, report = self.gate(run, runs)
        failed, feedback = _failures(report)
        self.runs.append({"run": run, "passed": code == 0, "failed": failed})
        if code == 0:
            raise Stop("completed", f"gate passed (run {run} of {runs})")
        if run == runs:
            raise Stop("verification_failed",
                       f"gate failed (run {run} of {runs}): {', '.join(failed)}")
        self.failure = f"gate failed (run {run} of {runs})\n{feedback}"
        return self.failure

    def execute(self, function: dict) -> str:
        name = function["name"]
        args = json.loads(function["arguments"])
        if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
            raise ValueError("expected string arguments")
        if name == "shell":
            return _shell([*self.sandbox, "/bin/sh", "-c", args["command"]])
        if name == "commit":
            done = self.commit(args["message"])
            if not done:
                raise ValueError("nothing to commit")
            return done
        if name == "check":
            return self.check(args["name"])
        if name == "finish":
            return self.finish(args["summary"], args["unverified"], args["repro_test"])
        if name == "blocked":
            raise Stop("scope_conflict", args["detail"])
        path = Path(args["path"]).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("path outside worktree")
        rel = path.relative_to(self.root).as_posix()
        if name == "read_file":
            return _read(path, args["start"], args["end"])
        if name == "write_file":
            return self.write(path, rel, args["content"])
        if name == "delete_file":
            return self.delete(path, rel)
        if name == "edit":
            text = path.read_bytes().decode()
            count = text.count(args["old"])
            if count != 1:
                raise ValueError(f"`old` occurs {count} times in {rel}; it must occur once")
            return self.write(path, rel, text.replace(args["old"], args["new"]))
        raise ValueError(f"unknown tool: {name}")

    def result(self, function: dict, room: int = sys.maxsize) -> tuple[str, bool]:
        """What a tool call returns to the model, and whether that is a tool error.

        `room`: the characters the context window has left for it."""
        started, error = time.monotonic(), False
        try:
            result = self.execute(function)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            result, error = f"tool error: {exc}", True
        finally:  # Also for the `finish` or `blocked` that ends the run.
            print(f"native worker: {function.get('name')} {time.monotonic() - started:.1f}s "
                  + ("error" if error else "ok"), flush=True)
        if len(result) > OUTPUT_LIMIT:
            result = result[:OUTPUT_LIMIT] + "\n[truncated]"
        if self.reverted:
            result += "\nreverted (not changed by write_file or edit): " + ", ".join(self.reverted)
            self.reverted = []
        if len(result) > room:  # The call ran in full; only what the model sees is cut.
            result = result[:max(room - len(CUT), 0)] + CUT
        return result, error

    def state(self) -> str:
        """What a restarted conversation is told: observed state, nothing the model said."""
        with suppress(OSError):  # The shell's changes are not the branch's.
            self.reconcile()

        def listed(*args: str) -> str:
            return _git(*args).stdout.decode(errors="replace").rstrip() or "none"

        # ponytail: only the failure text is capped. A branch with hundreds of commits or
        # changed files makes a long block; the no-room stop ends that run.
        cap = min(6000, self.args.context_tokens // 10 * 3)
        return "\n".join([
            DROPPED,
            "Commits on this branch:",
            listed("log", "--reverse", "--format=%h %s", f"{self.fork}..HEAD"),
            "Files changed with write_file, edit or delete_file and not yet committed: "
            + (", ".join(path for path in _status() if path in self.written) or "none"),
            "Lines added, lines removed and path of each file changed since the branch started:",
            listed("diff", "--numstat", self.fork),
            f"Gate runs used: {len(self.runs)} of {self.args.gate_rounds + 1}.",
            *(["The latest check or gate run failed:", self.failure[:cap]
               + ("\n[cut]" if len(self.failure) > cap else "")] if self.failure else []),
        ])

    def response(self, text: str, calls: list, model: str, usage: dict | None) -> None:
        """Count one model response's usage; log it for `[workers.<name>].usage` and the session."""
        fields = {}
        if usage:
            # The dispatcher sums these lines through the profile's `usage` paths.
            print(json.dumps({"type": "native-usage", "model": model, **usage}), flush=True)
            for key, value in usage.items():
                self.usage[key] += value
            self.usage["responses"] += 1
            cached = usage.get("cached_tokens", 0)
            fields["usage"] = {  # OMP's counters: `input` excludes the cached tokens.
                "input": usage["prompt_tokens"] - cached, "output": usage["completion_tokens"],
                "cacheRead": cached, "cacheWrite": 0,
                "totalTokens": usage["prompt_tokens"] + usage["completion_tokens"],
            }
        if self.args.codex:
            fields["provider"] = "openai-codex"
        self.message("assistant", model=model, **fields, content=[
            *(_text(text) if text else []),
            *({"type": "toolCall", "id": call_id, "name": function.get("name"),
               "arguments": _arguments(function)} for call_id, function in calls),
        ])

    def loop(self) -> None:
        self.setup()

        def start(prompt: str) -> list[dict]:
            user = {"role": "user", "content": prompt}
            return [user] if self.args.codex else [{"role": "system", "content": INSTRUCTIONS}, user]

        history = start(self.prompt)
        self.message("user", content=_text(self.prompt))
        headers = None
        window = self.args.context_tokens
        fresh = True  # The next response is the first of its conversation.
        for _ in range(self.args.max_turns):
            try:
                if self.args.codex:
                    headers = headers or _codex_headers()
                    text, calls, model, usage = _codex_turn(self.args, history, headers)
                else:
                    text, calls, model, usage = _chat_turn(self.args, history)
            except PROVIDER_ERRORS as exc:
                raise Stop("provider_failure", str(exc)) from None
            self.turns += 1
            if calls is None:  # Cut at the output limit: say so instead of ending the run.
                print("native worker: reply cut at the output limit", flush=True)
                self.response("", [], model, usage)
                history.append({"role": "user", "content": LONG})
                self.message("user", content=_text(LONG))
                continue
            self.response(text, calls, model, usage)
            # The context in use is what the endpoint just counted; without a count (or a
            # window) nothing is bounded this turn.
            used = usage["prompt_tokens"] + usage["completion_tokens"] if window and usage else None
            # No request may carry more than 80% of the window; the rest is for the reply.
            left = None if used is None else window * 4 // 5 - used
            # With under a tenth of the window left, this turn's calls run and the
            # conversation is rebuilt: results cut in an earlier turn were sent once.
            restart = left is not None and left < window // 10
            if restart and fresh:
                raise Stop("budget_exhausted", "no room in the context window: the prompt and "
                           f"state with the first reply need {used} of {window} tokens")
            fresh = False
            # Measured on the target endpoint: 3.3 to 3.7 characters per token.
            room = sys.maxsize if left is None else max(left, 0) * 3
            sent = 0
            for call_id, function in calls:
                result, error = self.result(function, room - sent)
                sent += len(result)
                history.append(
                    {"type": "function_call_output", "call_id": call_id, "output": result}
                    if self.args.codex
                    else {"role": "tool", "tool_call_id": call_id, "content": result})
                self.message("toolResult", toolCallId=call_id, toolName=function.get("name"),
                             content=_text(result), isError=error)
            if not calls:
                self.bare += 1
                finish = {"name": "finish", "arguments": json.dumps(
                    {"summary": text, "unverified": "", "repro_test": ""})}
                reminder = REMINDER if self.bare == 1 else self.result(finish, room)[0]
                history.append({"role": "user", "content": reminder})
                self.message("user", content=_text(reminder))
            if restart:
                # Not a new attempt: turns, gate runs, the deadline and written files carry on.
                self.restarts += 1
                print(f"native worker: context restart {self.restarts} "
                      f"({used} of {window} tokens)", flush=True)
                state = self.state()
                history = start(f"{self.prompt}\n\n{state}")
                self.message("user", content=_text(state))
                fresh = True
        raise Stop("budget_exhausted", "turn limit reached")

    def close(self, disposition: str, detail: str) -> int:
        """Write the result and handoff; the exit status."""
        signal.alarm(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # Stopping has begun: finish writing.
        try:
            if disposition == "completed":
                self.reconcile()
            else:
                self.leftovers()
        except (OSError, ValueError) as exc:
            detail += f"; {exc}"
        if disposition != "completed":
            print(f"native worker: {disposition}: {detail}", file=sys.stderr)
        result = json.dumps({
            "disposition": disposition, "detail": detail,
            "head": _git("rev-parse", "--verify", "-q", "HEAD").stdout.decode().strip(),
            "gate": self.runs, "turns": self.turns, "restarts": self.restarts,
            "remaining_work": self.unverified, "usage": self.usage,
            "identity": {
                "factory": __version__, "route": "codex" if self.args.codex else "chat",
                "model": self.args.model,
                "endpoint": "chatgpt.com" if self.args.codex else _chat_url(),
                "tools": [tool["function"]["name"] for tool in TOOLS],
                "limits": {"max_turns": self.args.max_turns, "timeout": self.args.timeout,
                           "gate_rounds": self.args.gate_rounds,
                           "context_tokens": self.args.context_tokens},
                "instructions_sha256": sha256(INSTRUCTIONS.encode()).hexdigest(),
                "prompt_sha256": sha256(self.prompt.encode()).hexdigest(),
            },
        })
        why = "\n".join(filter(None, [disposition, _quote(detail)]))
        unverified = _quote(self.unverified)
        if disposition != "completed":
            unverified = "\n".join(filter(None, [why, unverified]))
        handoff = "\n".join([
            f"# Handoff for #{self.number}: {self.title}", "",
            *([f"Repro test: {self.repro}", ""] if self.repro else []),
            _quote(self.summary) or "(no summary)", "",
            "## Commits", *([f"- {line}" for line in self.commits] or ["none"]), "",
            "## Gate",
            *([f"- run {run['run']}: " + ("PASS" if run["passed"]
                                         else f"FAIL ({', '.join(run['failed'])})")
               for run in self.runs] or ["not run"]), "",
            "## Disposition", why, "",
            "## Unverified", unverified or "none", "",
        ])
        factory_dir = _factory_dir()
        for name, text in ((f"result-{self.number}.json", result + "\n"),
                           (f"handoff-{self.number}.md", handoff)):
            target = factory_dir / name
            target.unlink(missing_ok=True)  # The shell may have left a symlink here.
            target.write_text(text, encoding="utf-8")
        print(result, flush=True)
        return int(disposition != "completed")


def _chat_url() -> str:
    return os.environ.get("FACTORY_LLM_URL", config.DEFAULT_LLM_URL)


def _chat_turn(
    args: argparse.Namespace, messages: list[dict],
) -> tuple[str, list | None, str, dict | None]:
    """One response: its text, tool calls as (ID, function), the model it names, its usage.

    The calls are None when the reply was cut at the output limit."""
    body = {"model": args.model, "messages": messages, "tools": TOOLS}
    if args.context_tokens:
        # The reply may use the fifth of the window that requests leave, up to 8192 tokens:
        # a local model that loops otherwise generates for half an hour at a 262k window.
        body["max_tokens"] = min(8192, args.context_tokens - args.context_tokens * 4 // 5)
    request = Request(_chat_url(), data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=args.timeout) as response:
        body = json.load(response)
    choice = body["choices"][0]
    reported = (body.get("model") or args.model,
                _usage(body.get("usage"), "prompt_tokens", "completion_tokens"))
    message = choice["message"]
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ValueError("expected assistant message")
    reason = choice.get("finish_reason")
    if reason == "length":
        return "", None, *reported
    if reason not in (None, "stop", "tool_calls"):
        raise ValueError(f"incomplete response: {reason}")
    calls = message.get("tool_calls")
    content = message.get("content")
    if not calls:
        if reason == "tool_calls" or not isinstance(content, str) or not content.strip():
            raise ValueError("endpoint returned no answer or tool calls")
        print(content)
        messages.append(message)
        return content, [], *reported
    if not isinstance(calls, list) or not all(isinstance(call["function"], dict) for call in calls):
        raise TypeError("expected a list of function tool calls")
    replies = [(call["id"], call["function"]) for call in calls]
    messages.append(message)
    return content if isinstance(content, str) else "", replies, *reported


def _codex_headers() -> dict[str, str]:
    # OMP owns login and refresh. Never put its output in the log or shell environment.
    auth = subprocess.run(
        ["omp", "token", "openai-codex"], cwd=Path.home(), stdin=subprocess.DEVNULL,
        capture_output=True, check=False,
    )
    try:
        token = auth.stdout.strip().decode("ascii")
        if auth.returncode or not token.isprintable() or " " in token:
            raise ValueError
        _, payload, _ = token.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        account = claims["https://api.openai.com/auth"]["chatgpt_account_id"]
        if not isinstance(account, str) or not account or not account.isascii() or not account.isprintable():
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError("Codex authentication failed; run `omp login openai-codex`") from None
    return {
        "Authorization": f"Bearer {token}", "ChatGPT-Account-Id": account,
        "Content-Type": "application/json", "Accept": "text/event-stream",
        "originator": "factory",
    }


def _events(stream):
    data = []
    for line in stream:
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:].lstrip(b" "))
        elif not line and data:
            payload = b"\n".join(data)
            data.clear()
            if payload == b"[DONE]":
                break
            yield json.loads(payload)


def _codex_output(stream) -> tuple[str, list[dict], object, dict | None]:
    items = []
    streamed = False
    for event in _events(stream):
        kind = event["type"]
        if kind == "response.output_text.delta":
            print(event["delta"], end="", flush=True)
            streamed |= bool(event["delta"].strip())
        elif kind == "response.output_item.done":
            items.append(event["item"])
        elif kind in ("error", "response.failed", "response.incomplete", "response.cancelled"):
            raise ValueError(f"Codex stream: {kind}")
        elif kind in ("response.completed", "response.done"):
            response = event["response"]
            if response.get("status", "completed") != "completed":
                raise ValueError("Codex response did not complete")
            # Some streams deliver full items only in output_item.done. Never run
            # provisional tool arguments or replay both copies of the same call.
            output = response.get("output") or items
            text = "".join(part["text"] for item in output if item["type"] == "message"
                           for part in item["content"] if part["type"] == "output_text")
            if streamed:
                print()
            elif text.strip():
                print(text)
            elif not any(item["type"] == "function_call" for item in output):
                raise ValueError("Codex returned no answer or tool calls")
            return (text, output, response.get("model"),
                    _usage(response.get("usage"), "input_tokens", "output_tokens"))
    raise ValueError("Codex stream ended before completion")


def _codex_turn(args: argparse.Namespace, history: list[dict],
                headers: dict) -> tuple[str, list, str, dict | None]:
    body = {
        "model": args.model.removeprefix("openai-codex/"),
        "instructions": INSTRUCTIONS,
        "input": history, "stream": True, "store": False, "prompt_cache_key": RUN,
        "include": ["reasoning.encrypted_content"],
        "tools": [{"type": "function", **tool["function"]} for tool in TOOLS],
    }
    # Fixed HTTPS destination, no redirects or FACTORY_LLM_URL for bearer requests.
    with closing(HTTPSConnection("chatgpt.com", timeout=args.timeout)) as conn:
        conn.request("POST", "/backend-api/codex/responses", json.dumps(body).encode(), headers)
        with conn.getresponse() as response:
            if response.status == 401:
                raise ValueError("Codex authentication failed (401); run `omp login openai-codex`")
            if response.status != 200:
                raise ValueError(f"Codex HTTP {response.status}")
            text, output, model, usage = _codex_output(response)
    calls = [item for item in output if item["type"] == "function_call"]
    ids = [call["call_id"] for call in calls]
    if not all(isinstance(key, str) and key for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("Codex returned invalid or duplicate call IDs")
    history.extend(output)
    return text, [(call["call_id"], call) for call in calls], model or body["model"], usage


def _probe(args: argparse.Namespace) -> int:
    """`[workers.<name>].probe`: exit status 0 when the endpoint, or the Codex login, answers
    and, given `--cwd`, a sandboxed command runs in that checkout."""
    try:
        if args.cwd:
            native_sandbox.argv(args.cwd)
        if args.codex:
            _codex_headers()
        else:
            models = _chat_url().removesuffix("/chat/completions") + "/models"
            with urlopen(models, timeout=10) as response:
                json.load(response)
    except (*PROVIDER_ERRORS, native_sandbox.Unavailable) as exc:
        print(f"native worker probe: {exc}", file=sys.stderr)
        return 1
    return 0


def _stop(signum: int, frame) -> None:
    raise Stop("budget_exhausted", "wall-clock limit reached" if signum == signal.SIGALRM
               else "terminated")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--codex", action="store_true",
                        help="use the Codex Responses API with OMP's subscription login")
    parser.add_argument("--cwd", type=Path, help="the ticket's worktree")
    parser.add_argument("--session-dir", type=Path,
                        help="write the conversation there as an OMP-format session file")
    parser.add_argument("--probe", action="store_true",
                        help="only check that the endpoint (or the Codex login) answers")
    parser.add_argument("--max-turns", type=int, default=32)
    parser.add_argument("--timeout", type=int, default=900,
                        help="seconds of model working time; gate runs do not count")
    parser.add_argument("--gate-rounds", type=int, default=2,
                        help="feedback rounds after a failed gate")
    parser.add_argument("--context-tokens", type=int,
                        help="the endpoint's context size: tool results are cut so a request "
                             "stays under 80%% of it, and the conversation restarts once a "
                             "response reports over 70%% in use")
    parser.add_argument("prompt", type=Path, nargs="?")
    args = parser.parse_args()
    if args.probe:
        return _probe(args)
    if not args.cwd or not args.prompt:
        parser.error("--cwd and the prompt file are required")
    if (args.max_turns < 1 or args.timeout < 1 or args.gate_rounds < 0
            or args.context_tokens is not None and args.context_tokens < 1):
        parser.error("--max-turns, --timeout and --context-tokens must be positive, "
                     "--gate-rounds not negative")
    if args.session_dir:  # Relative to where the worker was started, not to the worktree.
        args.session_dir = args.session_dir.resolve()
    try:
        os.chdir(args.cwd)
        prompt = args.prompt.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    ticket = re.match(r"# Issue #(\d+): (.*)", prompt)
    if not ticket:
        parser.error("the prompt must start with `# Issue #<n>: <title>`")
    harness = Harness(args, int(ticket[1]), ticket[2].strip(), prompt)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGALRM, _stop)
    # One deadline across HTTP reads, file operations and commands; paused while the gate runs.
    signal.alarm(args.timeout)
    try:
        harness.loop()
    except Stop as stop:
        return harness.close(*stop.args)


if __name__ == "__main__":
    sys.exit(main())
