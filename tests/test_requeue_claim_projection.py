"""Bounded retained-claim reads filter by authenticated dispatcher identity."""
import copy
import json
import shutil
import subprocess
import sys
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import mock

from factory import config, decisions
from tests.test_requeue_claim_identity import RequeueClaimIdentityTest as ClaimHarness


class RequeueClaimProjectionTest(unittest.TestCase):
    harness_set_up = ClaimHarness.harness_set_up
    base_setUp = ClaimHarness.base_setUp
    action_transport = ClaimHarness.action_transport
    base_transport = ClaimHarness.base_transport
    via_mcp = ClaimHarness.via_mcp
    apply_mcp = ClaimHarness.apply_mcp
    transport = ClaimHarness.transport
    reset_action = ClaimHarness.reset_action
    claim = staticmethod(ClaimHarness.claim)

    def setUp(self):
        ClaimHarness.setUp(self)
    setUp = ClaimHarness.setUp


    def local_comments(self, pages):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                page = int(self.path.partition("?")[0].rsplit("/", 1)[-1])
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if page + 1 < len(pages):
                    self.send_header(
                        "Link", f'<http://127.0.0.1:{self.server.server_port}/{page + 1}>; rel="next"',
                    )
                self.end_headers()
                self.wfile.write(json.dumps(pages[page]).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def transport(argv, **kwargs):
            if argv[:2] == ["gh", "api"] and any("/comments" in arg for arg in argv):
                argv = [
                    f"http://127.0.0.1:{server.server_port}/0" if "/comments" in arg else arg
                    for arg in argv
                ]
                return owner.provider_run(argv, **{
                    **kwargs, "env": {**kwargs["env"], "GH_TOKEN": "local-fixture"},
                })
            return owner.transport(argv, **kwargs)

        return mock.patch.object(decisions, "_run", side_effect=transport)

    @unittest.skipUnless(shutil.which("gh"), "requires the GitHub CLI")
    def test_oversize_outsider_claim_prefixes_do_not_block_prepare_or_apply(self):
        outsider = {
            "body": "Factory claim: " + "x" * 60_000,
            "user": {"login": "outsider"},
            "created_at": "2020-01-01T00:00:00Z",
        }
        pages = [[]]
        with self.local_comments(pages):
            for stage in ("prepare", "apply"):
                with self.subTest(stage=stage):
                    self.reset_action()
                    pages[:] = [[]]
                    if stage == "apply":
                        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"})
                        self.assertNotIn("error", preview, preview)
                    pages[:] = [[outsider] * 5, []]
                    result = (self.apply_mcp(preview) if stage == "apply" else
                              self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}))
                    self.assertNotIn("error", result, result)
                    if stage == "prepare":
                        result = self.apply_mcp(result)
                    self.assertEqual(result["status"], "success")
                    self.assertEqual({row["name"] for row in self.issue["labels"]},
                                     {config.LABEL_AGENT, "host:tank"})

    @unittest.skipUnless(shutil.which("gh"), "requires the GitHub CLI")
    def test_authenticated_later_page_claim_refuses_prepare_and_apply(self):
        outsider = {
            "body": "Factory claim: " + "x" * 60_000,
            "user": {"login": "outsider"},
            "created_at": "2020-01-01T00:00:00Z",
        }
        pages = [[]]
        with self.local_comments(pages):
            for stage in ("prepare", "apply"):
                with self.subTest(stage=stage):
                    self.reset_action()
                    pages[:] = [[]]
                    if stage == "apply":
                        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"})
                        self.assertNotIn("error", preview, preview)
                    pages[:] = [[outsider] * 5, [self.claim("FACTORY-BOT")]]
                    before = copy.deepcopy(self.issue)
                    result = (self.apply_mcp(preview) if stage == "apply" else
                              self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}))
                    self.assertEqual(result.get("error", {}).get("code"), "target_busy", result)
                    self.assertEqual(self.issue, before)
                    self.assertEqual(self.mutations, [])

    def test_claim_appearing_during_apply_blocks_readiness_publication(self):
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"})
        transport = self.transport

        claim = self.claim("FACTORY-BOT")

        def race(argv, **kwargs):
            result = transport(argv, **kwargs)
            if argv[:3] == ["gh", "issue", "edit"] and "--remove-assignee" in argv:
                self.comment_pages = [[claim]]
            return result

        with mock.patch.object(decisions, "_run", side_effect=race):
            receipt = self.apply_mcp(preview)

        self.assertNotEqual(receipt["status"], "success")
        self.assertNotIn({"name": config.LABEL_AGENT}, self.issue["labels"])
        self.assertEqual(self.comment_pages, [[claim]])

    def test_claim_released_before_recheck_allows_pinned_readiness(self):
        preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"})
        transport = self.transport
        claim = self.claim("FACTORY-BOT")

        def race(argv, **kwargs):
            result = transport(argv, **kwargs)
            if argv[:3] == ["gh", "issue", "edit"]:
                if "--remove-label" in argv and config.LABEL_AGENT in argv:
                    self.comment_pages = [[claim]]
                elif "--remove-assignee" in argv:
                    self.comment_pages = [[]]
            return result

        with mock.patch.object(decisions, "_run", side_effect=race):
            receipt = self.apply_mcp(preview)

        self.assertEqual(receipt["status"], "success")
        self.assertEqual(
            {row["name"] for row in self.issue["labels"]},
            {config.LABEL_AGENT, "host:tank"},
        )
        self.assertEqual(self.comment_pages, [[]])

    def test_malformed_projected_page_schema_fails_closed(self):
        malformed = {
            "outer": "{}\n",
            "page": "[{}]\n",
            "comment": "[[[]]]\n",
            "body": '[[{"body":7,"user":{"login":"factory-bot"}}]]\n',
            "user": '[[{"body":"Factory claim: x","user":7}]]\n',
            "login": '[[{"body":"Factory claim: x","user":{"login":7}}]]\n',
        }
        for field, stdout in malformed.items():
            with self.subTest(field=field):
                self.assert_malformed_projection_fails_closed(stdout)

    def test_projected_json_decoder_recursion_error_fails_closed(self):
        projected = '[[{"body":"decoder-recursion-sentinel"}]]'
        loads = json.loads

        def recurse(value, *args, **kwargs):
            if value == projected:
                raise RecursionError
            return loads(value, *args, **kwargs)

        with mock.patch.object(json, "loads", side_effect=recurse):
            self.assert_malformed_projection_fails_closed(projected + "\n")

    def assert_malformed_projection_fails_closed(self, stdout):
        for stage in ("prepare", "apply"):
            with self.subTest(stage=stage):
                self.reset_action()
                if stage == "apply":
                    preview = self.via_mcp("requeue_agent", {"number": 7, "host": "tank"})
                    self.assertNotIn("error", preview, preview)
                before = copy.deepcopy(self.issue)

                def transport(argv, **kwargs):
                    if argv[:2] == ["gh", "api"] and any("/comments" in arg for arg in argv):
                        return subprocess.CompletedProcess(argv, 0, stdout, "")
                    return self.transport(argv, **kwargs)

                with mock.patch.object(decisions, "_run", side_effect=transport):
                    result = (self.apply_mcp(preview) if stage == "apply" else
                              self.via_mcp("requeue_agent", {"number": 7, "host": "tank"}))
                self.assertEqual(result.get("error", {}).get("code"), "provider_unavailable", result)
                self.assertEqual(self.issue, before)
                self.assertEqual(self.mutations, [])

    def test_noniterable_projected_json_type_error_fails_closed(self):
        self.assert_malformed_projection_fails_closed("null\n")

    def test_recursive_projected_json_fails_closed(self):
        depth = sys.getrecursionlimit() + 100
        self.assert_malformed_projection_fails_closed("[" * depth + "]" * depth + "\n")


del ClaimHarness


if __name__ == "__main__":
    unittest.main()
