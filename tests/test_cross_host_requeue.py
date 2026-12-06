"""A guarded owner requeue travels through GitHub, not a host-local journal."""
import json
import subprocess
import unittest
from unittest import mock

from factory import actions, config, decisions, dispatch, generation, lifecycle
from tests import test_generation as generations
from tests import test_refresh_conflict as refresh


class CrossHostRequeueTest(unittest.TestCase):
    setUp = refresh.RefreshConflictTest.setUp
    events = refresh.RefreshConflictTest.events
    committing_worker = generations.RefreshGenerationTest.committing_worker

    def publish(self, intent="fresh"):
        self.comments, self.timeline = [], []
        self.github.issue_labels = {config.LABEL_HUMAN, "host:ultron"}
        self.github.assignees = []
        owner = config.Config(root=self.tmp / "tank", repo=self.cfg.repo)
        owner.root.mkdir()
        self.owner = owner

        def transport(argv, **kwargs):
            if argv[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(argv, 0, "alice\n", "")
            if argv[:3] == ["gh", "issue", "view"]:
                issue = {**self.github.issue(), "updatedAt": "2026-12-05T00:00:00Z",
                         "url": "https://github.com/acme/widgets/issues/9"}
                return subprocess.CompletedProcess(argv, 0, json.dumps(issue), "")
            if argv[:3] == ["gh", "issue", "comment"]:
                comment = {"id": len(self.comments) + 1, "event": "commented",
                           "body": argv[argv.index("--body") + 1],
                           "user": {"login": "alice"}, "author_association": "OWNER"}
                self.comments.append(comment)
                self.timeline.append(comment)
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv[:3] == ["gh", "issue", "edit"]:
                self.timeline.append({"event": "labeled", "label": {"name": config.LABEL_AGENT},
                                      "actor": {"login": "alice"}})
                self.github.issue_labels = {config.LABEL_AGENT, "host:ultron"}
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise AssertionError(argv)

        self.transport = transport
        with mock.patch.object(decisions, "_run", side_effect=transport):
            preview = actions.prepare(owner, "requeue_agent", {"number": 9, "intent": intent}, caller="mcp")
            result = decisions.apply(owner, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(result["status"], "success")
        self.preview = preview

    def provider(self, args):
        if args[0] == "api" and any(arg.endswith("/comments") for arg in args):
            return [self.comments]
        if args[0] == "api" and any(arg.endswith("/timeline") for arg in args):
            return [self.timeline]
        return self.github.gh_json(args)

    def process(self):
        self.cfg.host_name = "ultron"
        self.cfg.workers["default"] = self.committing_worker()
        claim = mock.Mock(comment={"id": 50, "nonce": "ultron-claim"})
        with mock.patch.multiple(dispatch, gh_json=self.provider, run=self.github.run), \
                mock.patch.object(dispatch, "host_claim_state", return_value=([], "")), \
                mock.patch.object(dispatch, "acquire_host_claim", return_value=claim), \
                mock.patch.object(dispatch, "release_stale_claims", side_effect=lambda n, issue, *a, **kw: issue), \
                mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")):
            dispatch.process_ticket(self.github.issue(), 30, False)

    def test_fresh_requeue_from_tank_recuts_ultron_worktree_at_current_main(self):
        stale = dispatch.ensure_worktree(9)
        old = refresh.git(stale, "rev-parse", "HEAD")
        main = refresh.git(self.origin, "rev-parse", "main")
        self.assertNotEqual(old, main)
        self.publish()
        self.github.pr_labels = set()
        self.process()
        [opened] = self.events("generation")
        self.assertEqual((opened["intent"], opened["source"], opened["decision"]),
                         ("fresh", "requeue_agent", self.preview["proposal_id"]))
        [claimed] = self.events("claimed")
        self.assertEqual(claimed["base"], main)
        self.assertEqual(refresh.git(self.origin, "rev-parse", "agent/9^"), main)
        self.assertEqual(generation.current(lifecycle.read_events(self.owner.factory / "events.jsonl"), 9).number, 0)

    def test_unreadable_shared_decision_escalates_without_starting(self):
        self.publish()
        provider = self.provider
        self.provider = lambda args: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, args, stderr="unavailable")
        ) if any(arg.endswith("/comments") for arg in args) else provider(args)
        self.process()
        self.assertEqual(self.events("claimed"), [])
        self.assertEqual(self.events("attempt"), [])
        self.assertIn("requeue", self.events("escalate")[-1]["reason"])


if __name__ == "__main__":
    unittest.main()
