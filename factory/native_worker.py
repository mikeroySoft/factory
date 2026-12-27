"""Factory worker for trusted Chat Completions endpoints or a Codex subscription."""

import argparse
import base64
import json
import os
import signal
import subprocess
import sys
from contextlib import closing, suppress
from http.client import HTTPException, HTTPSConnection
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


def _result(function: dict) -> str:
    try:
        result = _execute(function)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return f"tool error: {exc}"
    if len(result) > OUTPUT_LIMIT:
        return result[:OUTPUT_LIMIT] + "\n[truncated]"
    return result


def _chat_turn(args: argparse.Namespace, messages: list[dict]) -> bool:
    url = os.environ.get("FACTORY_LLM_URL", DEFAULT_LLM_URL)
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
        return True
    if not isinstance(calls, list):
        raise TypeError("expected a list of tool calls")
    messages.append(message)
    for call in calls:
        messages.append({"role": "tool", "tool_call_id": call["id"],
                         "content": _result(call["function"])})
    return False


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


def _codex_output(stream) -> list[dict]:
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
            if streamed:
                print()
            else:
                text = "".join(part["text"] for item in output if item["type"] == "message"
                               for part in item["content"] if part["type"] == "output_text")
                if text.strip():
                    print(text)
                elif not any(item["type"] == "function_call" for item in output):
                    raise ValueError("Codex returned no answer or tool calls")
            return output
    raise ValueError("Codex stream ended before completion")


def _codex_turn(args: argparse.Namespace, history: list[dict], headers: dict) -> bool:
    body = {
        "model": args.model.removeprefix("openai-codex/"),
        "instructions": "Work on the Factory ticket in the supplied worktree using the provided tools.",
        "input": history, "stream": True, "store": False,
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
            output = _codex_output(response)
    calls = [item for item in output if item["type"] == "function_call"]
    if not calls:
        return True
    ids = [call["call_id"] for call in calls]
    if not all(isinstance(key, str) and key for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("Codex returned invalid or duplicate call IDs")
    history.extend(output)
    for call in calls:
        history.append({"type": "function_call_output", "call_id": call["call_id"],
                        "output": _result(call)})
    return False


def _run(args: argparse.Namespace) -> None:
    os.chdir(args.cwd)
    messages = [{"role": "user", "content": args.prompt.read_text(encoding="utf-8")}]
    headers = _codex_headers() if args.codex else None
    for _ in range(args.max_turns):
        done = (_codex_turn(args, messages, headers) if headers is not None
                else _chat_turn(args, messages))
        if done:
            return
    raise SystemExit("native worker: turn limit reached")


def _stop(signum: int, frame) -> None:
    raise SystemExit("native worker: wall-clock limit reached" if signum == signal.SIGALRM
                     else "native worker: terminated")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--codex", action="store_true",
                        help="use the Codex Responses API with OMP's subscription login")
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
