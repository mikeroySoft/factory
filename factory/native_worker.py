"""Factory worker for trusted, tool-capable OpenAI chat completions endpoints."""

import argparse
import json
import os
import signal
import subprocess
import sys
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

from factory.config import DEFAULT_LLM_URL

OUTPUT_LIMIT = 32_768


def _tool(name: str, description: str, *fields: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {
            "type": "object", "required": fields, "additionalProperties": False,
            "properties": {key: {"type": "string"} for key in fields},
        },
    }}


TOOLS = [
    _tool("shell", "Run a shell command in the worktree. Returns exit code and output.", "command"),
    _tool("read_file", "Read a UTF-8 file in the worktree.", "path"),
    _tool("write_file", "Create or replace a UTF-8 file in the worktree.", "path", "content"),
]


def _shell(command: str) -> str:
    with subprocess.Popen(
        command, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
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


def _execute(function: dict) -> str:
    name = function["name"]
    args = json.loads(function["arguments"])
    if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
        raise ValueError("expected string arguments")
    if name == "shell":
        return _shell(args["command"])
    path = Path(args["path"]).resolve()
    if not path.is_relative_to(Path.cwd()):
        raise ValueError("path outside worktree")
    if name == "read_file":
        with path.open(encoding="utf-8") as stream:
            return stream.read(OUTPUT_LIMIT + 1)
    if name == "write_file":
        content = args["content"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return "written"
    raise ValueError(f"unknown tool: {name}")


def _run(args: argparse.Namespace) -> None:
    os.chdir(args.cwd)
    messages = [{"role": "user", "content": args.prompt.read_text(encoding="utf-8")}]
    url = os.environ.get("FACTORY_LLM_URL", DEFAULT_LLM_URL)
    for _ in range(args.max_turns):
        data = json.dumps({"model": args.model, "messages": messages, "tools": TOOLS}).encode()
        request = Request(url, data=data, headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=args.timeout) as response:
            choice = json.load(response)["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ValueError("expected assistant message")
        reason = choice.get("finish_reason")
        if reason not in (None, "stop", "tool_calls"):
            raise ValueError(f"incomplete response: {reason}")
        calls = message.get("tool_calls")
        if not calls:
            content = message.get("content")
            if reason == "tool_calls" or not isinstance(content, str) or not content.strip():
                raise ValueError("endpoint returned no answer or tool calls")
            print(content)
            return
        if not isinstance(calls, list):
            raise TypeError("expected a list of tool calls")
        messages.append(message)
        for call in calls:
            call_id = call["id"]
            function = call["function"]
            try:
                result = _execute(function)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                result = f"tool error: {exc}"
            if len(result) > OUTPUT_LIMIT:
                result = result[:OUTPUT_LIMIT] + "\n[truncated]"
            messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
    raise SystemExit("native worker: turn limit reached")


def _stop(signum: int, frame) -> None:
    raise SystemExit("native worker: wall-clock limit reached" if signum == signal.SIGALRM
                     else "native worker: terminated")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--cwd", required=True, type=Path)
    parser.add_argument("--max-turns", type=int, default=32)
    parser.add_argument("--timeout", type=int, default=900, help="wall-clock limit in seconds")
    parser.add_argument("prompt", type=Path)
    args = parser.parse_args()
    if args.max_turns < 1 or args.timeout < 1:
        parser.error("--max-turns and --timeout must be positive")
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGALRM, _stop)
    signal.alarm(args.timeout)  # One deadline across HTTP reads, file operations and commands.
    try:
        _run(args)
    except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"native worker: {exc}", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
