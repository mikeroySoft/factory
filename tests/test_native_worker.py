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
