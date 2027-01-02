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
        owner.root.mkdir(exist_ok=True)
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
            preview = actions.prepare(owner, json.loads('"requeue_agent"'),
                                      {"number": 9, "intent": intent}, caller="mcp")
            result = decisions.apply(owner, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(result["status"], "success")
        self.preview = preview

    def provider(self, args):
        if args[0] == "api" and any(arg.endswith("/comments") for arg in args):
            return json.loads(json.dumps([self.comments]))
        if args[0] == "api" and any(arg.endswith("/timeline") for arg in args):
            return json.loads(json.dumps([self.timeline]))
        return self.github.gh_json(args)

    def process(self):
        self.cfg.host_name = "ultron"
        self.cfg.workers["default"] = self.committing_worker()
        claim = mock.Mock(comment={"id": 50, "nonce": "ultron-claim"})
        first_comments = True
        provider = self.provider

        def read(args):
            nonlocal first_comments
            if first_comments and any(arg.endswith("/comments") for arg in args):
                # The claim read succeeds; the simulated outage hits shared intent.
                first_comments = False
                return CrossHostRequeueTest.provider(self, args)
            return provider(args)

        self.enterContext(mock.patch.object(self, "provider", new=read))
        with mock.patch.multiple(dispatch, gh_json=self.provider, run=self.github.run), \
                mock.patch.object(dispatch, "host_claim_login", return_value="alice"), \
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

    def observe(self):
        with mock.patch.multiple(dispatch, gh_json=self.provider, run=self.github.run):
            return dispatch.observe_owner_requeue(9, self.github.issue())

    def test_resume_decision_also_crosses_hosts_and_is_consumed_once(self):
        self.publish("resume")
        self.assertTrue(self.observe())
        self.assertTrue(self.observe())
        [opened] = self.events("generation")
        self.assertEqual((opened["generation"], opened["intent"], opened["actor"]),
                         (1, "resume", "alice"))

    def test_local_escalation_uses_shared_fresh_instead_of_label_resume(self):
        self.publish()
        lifecycle.append(dispatch.EVENTS, {"event": "escalate", "ticket": 9, "code": "gate_failed",
                                          "reason": "gate failed", "at": "old"})
        self.assertTrue(self.observe())
        [opened] = self.events("generation")
        self.assertEqual((opened["intent"], opened["escalation_at"]), ("fresh", "old"))

    def test_later_plain_relabel_does_not_replay_fresh(self):
        self.publish()
        self.timeline += [
            {"event": "labeled", "label": {"name": config.LABEL_HUMAN}},
            {"event": "labeled", "label": {"name": config.LABEL_AGENT}, "actor": {"login": "alice"}},
        ]
        dispatch.record("escalate", ticket=9, code="gate_failed", reason="later")
        self.assertTrue(self.observe())
        self.assertEqual(self.events("generation")[0]["intent"], "resume")

    def test_later_factory_release_does_not_replay_fresh(self):
        self.publish()
        self.assertTrue(self.observe())
        self.timeline.append({"event": "labeled", "label": {"name": config.LABEL_AGENT},
                              "actor": {"login": "factory"}})
        dispatch.record("escalate", ticket=9, code="gate_failed", reason="later")
        dispatch.record("manage", ticket=9, decision="RETRY")
        self.assertTrue(self.observe())
        self.assertEqual(len(self.events("generation")), 1)

    def test_shared_read_failures_and_malformed_receipts_refuse_admission(self):
        for failure in ("comments", "timeline", "shape", "body", "scope", "actor", "intent", "id"):
            with self.subTest(failure=failure):
                self.publish()
                self.cfg.host_name = "ultron"
                provider = self.provider
                if failure in {"comments", "timeline", "shape"}:
                    def unavailable(args, failure=failure, provider=provider):
                        if any(arg.endswith("/" + failure) for arg in args):
                            raise subprocess.CalledProcessError(1, args)
                        if failure == "shape" and any(arg.endswith("/comments") for arg in args):
                            return [None]
                        return provider(args)
                    read = unavailable
                else:
                    body = self.comments[0]["body"]
                    value = json.loads(body[len(generation.SHARED_PREFIX):])
                    if failure == "body":
                        body = generation.SHARED_PREFIX + "{"
                    else:
                        key = {"scope": "repository", "id": "decision"}.get(failure, failure)
                        value[key] = "invalid"
                        body = generation.SHARED_PREFIX + json.dumps(value)
                    self.comments[0]["body"] = body
                    read = provider
                dispatch.configure(self.cfg)
                with mock.patch.multiple(dispatch, gh_json=read, run=self.github.run):
                    self.assertFalse(dispatch.observe_owner_requeue(9, self.github.issue()))
                self.assertEqual(self.events("generation"), [])
                self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")

    def test_untrusted_comment_and_another_actors_release_cannot_authorize_fresh(self):
        self.publish()
        self.comments[0]["author_association"] = "NONE"
        self.assertTrue(self.observe())
        self.assertEqual(self.events("generation"), [])
        self.comments[0]["author_association"] = "OWNER"
        self.timeline[-1]["actor"]["login"] = "someone-else"
        self.assertTrue(self.observe())
        self.assertEqual(self.events("generation"), [])

    def test_intent_publication_failure_never_releases_the_ticket(self):
        self.publish()
        self.github.issue_labels = {config.LABEL_HUMAN, "host:ultron"}
        transport = self.transport
        def fail_comment(argv, **kwargs):
            if argv[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(argv, 1, "", "publication failed")
            return transport(argv, **kwargs)
        with mock.patch.object(decisions, "_run", side_effect=fail_comment):
            preview = actions.prepare(self.owner, "requeue_agent", {"number": 9, "intent": "fresh"}, caller="mcp")
            result = decisions.apply(self.owner, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(self.github.issue_labels, {config.LABEL_HUMAN, "host:ultron"})


if __name__ == "__main__":
    unittest.main()
