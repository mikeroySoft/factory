"""Exercise receipt projection with jq and gh, before the bounded reader captures it."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from _factory_test_environment import bin_dir
from factory import approval_evidence as evidence
from factory import decisions

# The real CLI is used only against the loopback HTTP fixture, never GitHub.
_LOCAL_GH = shutil.which("gh", path=os.pathsep.join(
    entry for entry in os.environ["PATH"].split(os.pathsep) if entry != str(bin_dir)
))


@unittest.skipUnless(shutil.which("jq"), "jq is required to exercise the provider filter")
class ApprovalReceiptPagingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(repo="acme/widgets")
        self.head = "a" * 40
        self.calls = []
        self.captures = []

    def receipt(self, *, host="remote", rule="medium:default", padding=""):
        value = {"schema_version": 1, "repository": self.cfg.repo, "ticket": 79,
                 "head": self.head, "host": host, "events": [
                     {"event": "risk", "ticket": 79, "head": self.head,
                      "tier": "Medium", "matched_rules": [rule]},
                     {"event": "attempt", "ticket": 79, "head": self.head,
                      "actual_head": self.head, "gate": "PASS", "worker_model": "worker"},
                     {"event": "review", "ticket": 79, "head": self.head,
                      "actual_head": self.head, "accepted": True, "verdict": "APPROVE",
                      "model": "reviewer"},
                 ]}
        return {"author_association": "COLLABORATOR", "body": padding + evidence.PREFIX
                + json.dumps(value, separators=(",", ":")) + "\n-->"}

    def project(self, raw, query):
        result = subprocess.run(["jq", "-c", query], input=json.dumps(raw),
                                capture_output=True, text=True, check=True, timeout=5)
        self.captures.append(result.stdout.encode())
        self.assertLess(len(self.captures[-1]), decisions.READ_CAP)
        return json.loads(result.stdout)

    def reader(self, comments):
        def read(args):
            self.calls.append(args)
            query = args[args.index("--jq") + 1]
            if args[0] == "pr":
                raw = {"comments": comments[:100]}
            else:
                params = parse_qs(urlsplit(args[1]).query)
                size, page = int(params["per_page"][0]), int(params["page"][0])
                raw = comments[(page - 1) * size:page * size]
            return self.project(raw, query)
        return read

    def load(self, comments):
        return evidence.load_receipt(self.cfg, 79, self.head, 257, self.reader(comments))

    def test_large_discussion_before_or_after_first_page_does_not_exhaust_capture(self):
        discussion = {"author_association": "MEMBER", "body": "discussion " * 6000}
        for position in (0, 120):
            with self.subTest(position=position):
                comments = [discussion] * 121
                comments.insert(position, self.receipt(padding="review " * 9000))
                self.assertGreater(len(json.dumps({"comments": comments[:100]})), decisions.READ_CAP)
                rows, host = self.load(comments)
                self.assertEqual(host, "remote")
                self.assertEqual(rows[-1]["verdict"], "APPROVE")
                self.assertEqual(len(self.calls), 3)
                self.calls.clear()

    def test_latest_receipt_across_pages_wins_without_borrowing_old_rows(self):
        comments = [self.receipt(host="old")] + [{"body": "discussion"}] * 100
        latest = self.receipt(host="new")
        payload = json.loads(latest["body"][len(evidence.PREFIX):-4])
        payload["events"][-1]["verdict"] = "REVISE"
        latest["body"] = evidence.PREFIX + json.dumps(payload) + "\n-->"
        rows, host = self.load(comments + [latest])
        self.assertEqual(host, "new")
        self.assertEqual(rows[-1]["verdict"], "REVISE")

    def test_dense_maximum_size_receipts_retry_smaller_pages_within_cap(self):
        comment = self.receipt(rule="")
        payload_size = len(comment["body"]) - len(evidence.PREFIX) - 4
        comment = self.receipt(rule="x" * (evidence.CAP - payload_size))
        self.assertEqual(len(comment["body"]) - len(evidence.PREFIX) - 4, evidence.CAP)
        rows, host = self.load([comment] * 24 + [self.receipt(host="latest")])
        self.assertEqual(host, "latest")
        self.assertEqual(rows[-1]["verdict"], "APPROVE")
        self.assertTrue(any("per_page=10" in args[1] for args in self.calls if args[0] == "api"))

    def test_untrusted_marker_and_earlier_marker_do_not_override_reserved_suffix(self):
        untrusted = {"author_association": "NONE", "body": evidence.PREFIX + "bad" * 100_000}
        trusted = self.receipt(padding=evidence.PREFIX + "obsolete malformed marker\n")
        self.assertEqual(self.load([untrusted, trusted])[1], "remote")

    def test_malformed_trusted_receipts_fail_closed_even_before_valid_latest(self):
        for suffix in ("{\n-->", "{}\n-->unexpected", "x" * (evidence.CAP + 5),
                       "{}\n-->" + " " * evidence.CAP + "unexpected"):
            with self.subTest(suffix=suffix[:20]):
                malformed = {"author_association": "MEMBER", "body": evidence.PREFIX + suffix}
                with self.assertRaises((ValueError, TypeError)):
                    self.load([malformed, self.receipt()])

    def test_malformed_provider_page_and_comment_are_not_filtered_away(self):
        for raw in ({"comments": None}, {"comments": [None]}, {"comments": "not a list"}):
            with self.subTest(raw=raw), self.assertRaises(subprocess.CalledProcessError):
                self.project(raw, evidence._RECEIPT_QUERY)

    @unittest.skipUnless(_LOCAL_GH, "gh is required to exercise its embedded jq")
    def test_gh_embedded_filter_projects_raw_http_page_before_capture(self):
        comments = [{"author_association": "MEMBER", "body": "discussion " * 6000}] * 99
        comments.append(self.receipt(padding="review " * 9000))
        raw = json.dumps(comments).encode()
        self.assertGreater(len(raw), decisions.READ_CAP)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [_LOCAL_GH, "api", f"http://127.0.0.1:{server.server_port}/comments", "--jq",
                 evidence._RECEIPT_QUERY], capture_output=True, text=True, check=False, timeout=5,
                env={**os.environ, "GH_TOKEN": "local-filter-test", "GH_HOST": "github.com"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(len(result.stdout.encode()), decisions.READ_CAP)
            page = json.loads(result.stdout)
            self.assertEqual(page["count"], 100)
            self.assertEqual(evidence.shared_receipt([page["comments"]], self.cfg, 79, self.head)[1], "remote")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
