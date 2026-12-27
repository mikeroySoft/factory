import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class NativeWorkerTest(unittest.TestCase):
    def test_chat_completions(self):
        def call(name, **args):
            return {"id": f"call-{name}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}

        calls = [call("write_file", path="out/file", content="one"),
                 call("shell", command="printf two >> out/file; printf done; exit 7"),
                 call("read_file", path="out/file")]
        replies = iter([
            {"tool_calls": calls}, {"content": "finished"},
            {"tool_calls": [call("shell", command="true")]},
            {"tool_calls": [call("shell", command="sleep 30")]},
        ])
        requests = []

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                reply = next(replies, None)
                if reply is None:
                    self.send_error(503)
                    return
                self.send_response(200)
                self.end_headers()
                message = {"role": "assistant", **reply}
                self.wfile.write(json.dumps({"choices": [{"message": message}]}).encode())

            def log_message(self, *args):
                pass

        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Endpoint))
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (work / "prompt").write_text("edit the file")

        def run(*options):
            return subprocess.run(
                [sys.executable, "-m", "factory.native_worker", "--model", "test-model",
                 "--cwd", str(work), *options, "prompt"],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                timeout=8, check=False,
                env={**os.environ, "FACTORY_LLM_URL": url, "no_proxy": "127.0.0.1"},
            )

        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "finished")
        self.assertEqual((work / "out/file").read_text(), "onetwo")
        self.assertEqual(requests[0]["model"], "test-model")
        self.assertEqual(requests[0]["messages"], [{"role": "user", "content": "edit the file"}])
        self.assertEqual({t["function"]["name"] for t in requests[0]["tools"]},
                         {"read_file", "write_file", "shell"})
        messages = requests[1]["messages"]
        self.assertEqual(messages[1]["tool_calls"], calls)
        self.assertEqual(messages[2:], [
            {"role": "tool", "tool_call_id": "call-write_file", "content": "written"},
            {"role": "tool", "tool_call_id": "call-shell", "content": "exit 7\ndone"},
            {"role": "tool", "tool_call_id": "call-read_file", "content": "onetwo"},
        ])
        for options, error in [(("--max-turns", "1"), "turn limit"),
                               (("--timeout", "1"), "wall-clock limit"), ((), "503")]:
            with self.subTest(error=error):
                result = run(*options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)


class CodexWorkerTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.work / "prompt").write_text("edit the file")
        claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "test-account"}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        self.token = f"fixture.{payload}.signature"
        self.helper = self.work / "omp"
        self.helper.write_text(
            '#!/bin/sh\n[ "$*" = "token openai-codex" ] || exit 2\n'
            f"echo {self.token}\n"
        )
        self.helper.chmod(0o700)
        self.requests = []
        self.replies = []
        requests, replies = self.requests, self.replies

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers, body))
                reply = replies.pop(0) if replies else 500
                if isinstance(reply, int):
                    self.send_error(reply)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for event in reply:
                    self.wfile.write(f": keepalive\r\ndata: {json.dumps(event)}\r\n\r\n".encode())

            def log_message(self, *args):
                pass

        self.server = self.enterContext(HTTPServer(("127.0.0.1", 0), Endpoint))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def worker(self):
        # Redirect only the test process's HTTPS transport. No credential-bearing URL override.
        launch = """
import sys
from http.client import HTTPConnection
from factory import native_worker

port = int(sys.argv.pop(1))
def connect(host, timeout):
    assert host == 'chatgpt.com'
    return HTTPConnection('127.0.0.1', port, timeout=timeout)
native_worker.HTTPSConnection = connect
sys.exit(native_worker.main())
"""
        result = subprocess.run(
            [sys.executable, "-S", "-c", launch, str(self.server.server_port),
             "--codex", "--model", "openai-codex/gpt-6.2-sol", "--cwd", str(self.work), "prompt"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
            env={**os.environ, "HOME": str(self.work), "PATH": str(self.work),
                 "FACTORY_LLM_URL": "http://example.invalid/"},
            timeout=8, check=False,
        )
        self.assertNotIn(self.token, result.stdout + result.stderr)
        return result

    def test_stream_and_continue_with_tool_results(self):
        items = [
            {"type": "reasoning", "encrypted_content": "opaque", "summary": []},
            {"type": "function_call", "call_id": "a", "id": "fc_1", "name": "write_file",
             "arguments": json.dumps({"path": "result", "content": "saved"})},
            {"type": "function_call", "call_id": "b", "id": "fc_2", "name": "read_file",
             "arguments": json.dumps({"path": "result"})},
        ]
        answer = {"type": "message", "role": "assistant",
                  "content": [{"type": "output_text", "text": "all done"}]}
        self.replies.extend([
            [{"type": "response.function_call_arguments.delta", "delta": '{"path":'},
             *({"type": "response.output_item.done", "item": item} for item in items),
             {"type": "response.completed", "response": {"status": "completed", "output": items}}],
            [{"type": "response.output_text.delta", "delta": "all "},
             {"type": "response.output_text.delta", "delta": "done"},
             {"type": "response.completed", "response": {"output": [answer]}}],
        ])
        result = self.worker()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "all done\n")
        self.assertEqual((self.work / "result").read_text(), "saved")
        for path, headers, body in self.requests:
            self.assertEqual(path, "/backend-api/codex/responses")
            self.assertEqual(headers["Authorization"], f"Bearer {self.token}")
            self.assertEqual(headers["ChatGPT-Account-Id"], "test-account")
            self.assertEqual(body["model"], "gpt-6.2-sol")
            self.assertTrue(body["stream"])
            self.assertFalse(body["store"])
            self.assertEqual({t["name"] for t in body["tools"]}, {"shell", "read_file", "write_file"})
        self.assertEqual(self.requests[1][2]["input"], [
            {"role": "user", "content": "edit the file"}, *items,
            {"type": "function_call_output", "call_id": "a", "output": "written"},
            {"type": "function_call_output", "call_id": "b", "output": "saved"},
        ])

    def test_unfinished_stream_never_executes_tools(self):
        call = {"type": "function_call", "call_id": "a", "name": "write_file",
                "arguments": json.dumps({"path": "result", "content": "premature"})}
        for ending in ([], [{"type": "response.failed"}], [{"type": "response.incomplete"}],
                       [{"type": "error"}]):
            with self.subTest(ending=ending):
                self.replies.append([{"type": "response.output_item.done", "item": call}, *ending])
                result = self.worker()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Codex stream", result.stderr)
                self.assertFalse((self.work / "result").exists())

    def test_auth_failure_does_not_leak_or_fall_back(self):
        self.replies.append(401)
        result = self.worker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("authentication failed", result.stderr)
        self.helper.write_text(f"#!/bin/sh\necho {self.token} >&2\nexit 1\n")
        result = self.worker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("authentication failed", result.stderr)
        self.assertEqual(len(self.requests), 1)
