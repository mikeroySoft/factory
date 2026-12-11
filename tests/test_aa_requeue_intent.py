"""Fast shared-intent trust and replay boundaries; the cross-host suite owns real-git proof."""
import copy
import json
import subprocess
import unittest
from datetime import UTC, datetime
from unittest import mock

from factory import config, dispatch, generation, lifecycle
from tests import test_cross_host_requeue as cross_host
from tests import test_frontier as frontier
from tests import test_host_claims as host_claims
from tests import test_refresh_conflict as refresh


class SharedIntentBoundaryTest(unittest.TestCase):
    setUp = cross_host.CrossHostRequeueTest.setUp
    events = cross_host.CrossHostRequeueTest.events
    publish = cross_host.CrossHostRequeueTest.publish
    provider = cross_host.CrossHostRequeueTest.provider
    observe = cross_host.CrossHostRequeueTest.observe

    def test_shared_receipt_is_bound_to_repository_ticket_actor_and_intent(self):
        self.publish()
        original = json.loads(self.comments[0]["body"][len(generation.SHARED_PREFIX):])
        for field, value in (("repository", "aaa/repo"), ("repository", "zzz/repo"),
                             ("ticket", 8), ("ticket", 10), ("actor", "aaa"), ("actor", "zzz"),
                             ("intent", "restart"), ("decision", "not-a-proposal")):
            with self.subTest(field=field):
                self.comments[0]["body"] = generation.SHARED_PREFIX + json.dumps({**original, field: value})
                with self.assertRaises(ValueError):
                    generation.shared_requeue(self.comments, self.timeline, self.cfg.repo, 9)

    def test_trusted_roles_and_provider_pages_keep_intent(self):
        self.publish()
        for role in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(role=role):
                self.comments[0]["author_association"] = role
                outsider = {**self.comments[0], "id": 888, "author_association": "NONE"}
                comments = [{"body": "ordinary comment"}, {"body": None}, outsider, *self.comments]
                timeline = [{"event": "assigned"}, {"event": "commented", "id": 999}, *self.timeline]
                decision = generation.shared_requeue(json.loads(json.dumps(comments)),
                                                     json.loads(json.dumps(timeline)), self.cfg.repo, 9)
                self.assertEqual((decision["decision"], decision["intent"]),
                                 (self.preview["proposal_id"], "fresh"))

    def test_new_release_opens_next_generation_but_other_tickets_cannot_consume_it(self):
        self.publish()
        for number, old in ((int("1145"), "0" * 32), (int("1150"), "f" * 32)):
            with self.subTest(number=number):
                value = json.loads(self.comments[0]["body"][len(generation.SHARED_PREFIX):])
                value["ticket"] = number
                self.comments[0]["body"] = generation.SHARED_PREFIX + json.dumps(value)
                lifecycle.append(dispatch.EVENTS, {"event": "generation", "ticket": number,
                                                  "generation": 1, "intent": "resume", "decision": old})
                for other in (number - 1, number + 1):
                    lifecycle.append(dispatch.EVENTS, {"event": "generation", "ticket": other,
                                                      "generation": 8, "intent": "fresh", "decision": value["decision"]})
                for event in ("attempt", "human-decision"):
                    lifecycle.append(dispatch.EVENTS, {"event": event, "ticket": number,
                                                      "decision": value["decision"]})
                with mock.patch.multiple(dispatch, gh_json=self.provider, run=self.github.run):
                    self.assertTrue(dispatch.observe_owner_requeue(number, self.github.issue()))
                    self.assertTrue(dispatch.observe_owner_requeue(int(str(number)), self.github.issue()))
                rows = [row for row in self.events("generation") if row["ticket"] == number]
                self.assertEqual([(row["generation"], row["intent"]) for row in rows],
                                 [(1, "resume"), (2, "fresh")])
                self.assertEqual(rows[-1]["decision"], value["decision"])

    def test_missing_or_wrong_author_transition_does_not_release_intent(self):
        self.publish()
        comment, release = self.timeline
        for timeline in ([comment], [release], [comment, {**release, "actor": {"login": "other"}}],
                         [comment, {"event": "labeled", "label": {"name": config.LABEL_HUMAN}}, release],
                         [comment, release, release]):
            with self.subTest(timeline=timeline):
                self.assertIsNone(generation.shared_requeue(self.comments, timeline, self.cfg.repo, 9))

    def test_untrusted_decision_does_not_override_an_owner_label_release(self):
        self.publish()
        self.comments[0]["author_association"] = "NONE"
        dispatch.record("escalate", ticket=9, code="gate_failed", reason="prior")
        self.assertTrue(self.observe())
        [opened] = self.events("generation")
        self.assertEqual((opened["intent"], opened["source"]), ("resume", "label"))

    def test_partial_pages_and_invalid_timeline_refuse_before_claim(self):
        for pages in ({}, [None], [[None]]):
            with self.subTest(pages=pages):
                self.publish()
                dispatch.configure(self.cfg)
                before = set(self.github.issue_labels)
                self.github.calls.clear()
                provider = self.provider
                def malformed(args, pages=pages, provider=provider):
                    if any(arg.endswith("/timeline") for arg in args):
                        return pages
                    return provider(args)
                with mock.patch.multiple(dispatch, gh_json=malformed, run=self.github.run):
                    self.assertFalse(dispatch.observe_owner_requeue(9, self.github.issue()))
                self.assertEqual(self.events("generation"), [])
                self.assertEqual(self.events("claimed"), [])
                self.assertEqual(self.github.issue_labels, before)
                self.assertEqual(self.github.calls, [])
                self.assertEqual(self.events("escalate"), [])

    def test_nonrelease_and_still_assigned_issues_do_not_open_generations(self):
        self.publish()
        self.github.issue_labels = {config.LABEL_HUMAN, "host:ultron"}
        self.assertTrue(self.observe())
        self.github.issue_labels = {config.LABEL_AGENT, "host:ultron"}
        self.github.assignees = ["alice"]
        self.assertTrue(self.observe())
        self.assertEqual(self.events("generation"), [])

    def test_unrelated_timeline_events_and_labels_never_consume_pending_intent(self):
        self.publish()
        for label in ("bug", "z-priority"):
            comment, release = self.timeline
            timeline = [comment, {"event": "labeled", "label": {"name": label},
                                  "actor": {"login": "alice"}}, release]
            self.assertEqual(generation.shared_requeue(self.comments, timeline, self.cfg.repo, 9)["intent"], "fresh")
        for event in ("assigned", "unlabeled"):
            timeline = [{**self.timeline[0], "event": event}, self.timeline[-1]]
            self.assertIsNone(generation.shared_requeue(self.comments, timeline, self.cfg.repo, 9))
            timeline = [self.timeline[0], {**self.timeline[-1], "event": event}]
            self.assertIsNone(generation.shared_requeue(self.comments, timeline, self.cfg.repo, 9))
        for actor in ("aaa", "zzz"):
            timeline = [self.timeline[0], {**self.timeline[-1], "actor": {"login": actor}}]
            self.assertIsNone(generation.shared_requeue(self.comments, timeline, self.cfg.repo, 9))

    def test_unrelated_named_actions_and_unpinned_requeues_do_not_publish_shared_intent(self):
        self.publish()
        self.github.issue_labels = {config.LABEL_HUMAN, "host:ultron"}
        from factory import actions, decisions
        def transport(argv, **kwargs):
            if argv[:3] == ["gh", "issue", "close"]:
                return subprocess.CompletedProcess(argv, 0, "", "")
            if any(arg.endswith("/events") for arg in argv):
                return subprocess.CompletedProcess(argv, 0, "[]", "")
            return self.transport(argv, **kwargs)
        for name, args in (("resolve_and_close", {"number": 9, "reason": "completed"}),
                           ("add_needs_triage", {"number": 9}), ("requeue_agent", {"number": 9})):
            self.github.issue_labels = set() if name == "add_needs_triage" else {config.LABEL_HUMAN}
            if name != "requeue_agent":
                self.github.issue_labels.add("host:ultron")
            before = len(self.comments)
            with mock.patch.object(decisions, "_run", side_effect=transport):
                preview = actions.prepare(self.owner, name, args, caller="mcp")
                self.assertEqual(decisions.apply(self.owner, preview["proposal_id"], preview["confirmation"])["status"],
                                 "success")
            self.assertEqual(len(self.comments), before)

    def test_refresh_refuses_unreadable_intent_in_conflict_and_clean_paths(self):
        self.publish()
        provider = self.provider
        def unreadable(args):
            if any(arg.endswith("/timeline") for arg in args):
                raise ValueError("timeline unreadable")
            return provider(args)
        before = set(self.github.issue_labels)
        self.github.calls.clear()
        with mock.patch.multiple(dispatch, gh_json=unreadable, run=self.github.run), \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        gate.assert_not_called()
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.github.issue_labels, before)
        self.assertFalse(any(cmd[:2] == ["gh", "issue"] for cmd in self.github.calls))
        # Equal content lets a merge refresh reach the second admission boundary.
        refresh.git(self.origin, "checkout", "-q", "agent/9")
        (self.origin / "shared.txt").write_text("main version\n")
        (self.origin / "feature.txt").write_text("kept feature\n")
        refresh.git(self.origin, "add", ".")
        refresh.git(self.origin, "commit", "-qm", "resolve shared content")
        refresh.git(self.origin, "checkout", "-q", "main")
        dispatch.configure(self.cfg)
        self.github.issue_labels = {config.LABEL_AGENT, "host:ultron"}
        self.github.calls.clear()
        with mock.patch.multiple(dispatch, gh_json=unreadable, run=self.github.run), \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, True))
        gate.assert_not_called()
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual(self.github.issue_labels, {config.LABEL_AGENT, "host:ultron"})
        self.assertFalse(any(cmd[:2] == ["gh", "issue"] for cmd in self.github.calls))
        self.assertEqual(self.events("attempt"), [])


class SharedIntentManagerBoundaryTest(unittest.TestCase):
    setUp = frontier.FrontierTest.setUp
    read, gh_json, fake_run = frontier.FrontierTest.read, frontier.FrontierTest.gh_json, frontier.FrontierTest.fake_run
    events, escalations = frontier.FrontierTest.events, frontier.FrontierTest.escalations

    def test_refused_ticket_does_not_block_later_manager_tickets_and_dry_run_stays_read_only(self):
        from factory import manage
        self.issue_labels.append("host:ultron")
        read = dispatch.gh_json
        dispatch.record("claimed", ticket=79)
        dispatch.record("claimed", ticket=81)
        unreadable = set()
        def provider(args):
            if args[:2] == ["pr", "list"]:
                return [self.pr, {**self.pr, "headRefName": "agent/81", "number": 82}]
            if any(arg.endswith("/comments") for arg in args):
                number = int(args[-1].split("/")[-2])
                value = {"repository": self.cfg.repo, "ticket": number, "actor": "alice",
                         "decision": "a" * 32, "intent": "fresh"}
                return [[{"id": 1, "body": generation.SHARED_PREFIX + json.dumps(value),
                          "user": {"login": "alice"}, "author_association": "OWNER"}]]
            if any(arg.endswith("/timeline") for arg in args):
                endpoint = next(arg for arg in args if arg.startswith("repos/"))
                if endpoint not in unreadable:
                    unreadable.add(endpoint)
                    raise ValueError("unreadable shared intent")
                return [[]]
            return read(args)
        with mock.patch.object(dispatch, "gh_json", side_effect=provider):
            manage.frontier_pass()
            self.assertEqual([row["ticket"] for row in self.escalations()], [79, 81])
            self.assertTrue(all(row["code"] == "dispatcher_error" for row in self.escalations()))
            before = list(self.mutations)
            self.linked = False
            dispatch.configure(self.cfg)
            unreadable.clear()
            manage.frontier_pass(dry_run=True)
            self.assertEqual(self.mutations, before)


class SharedIntentHostBoundaryTest(unittest.TestCase):
    setUp = host_claims.HostClaimRaceTest.setUp
    dispatcher = host_claims.HostClaimRaceTest.dispatcher
    launch = host_claims.HostClaimRaceTest.launch

    def test_normal_escalation_releases_owned_claim_and_retains_nonce_context(self):
        module = self.dispatcher("ultron")
        claim = self.github.add_claim("ultron", datetime.now(UTC))
        run = module.run
        def post(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                self.github.comments.append({"body": cmd[cmd.index("--body") + 1]})
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return run(cmd, *args, **kwargs)
        with mock.patch.object(module, "run", side_effect=post):
            module.escalate(7, "gate failed", None, code="gate_failed")
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertNotIn(claim, self.github.comments)
        self.assertIn("Factory requeue: nonce=" + claim["body"].split("nonce=", 1)[1].split()[0],
                      self.github.comments[-1]["body"])

    def test_unreadable_shared_login_refuses_before_any_worker(self):
        module = self.dispatcher("ultron")
        claim = self.github.add_claim("ultron", datetime.now(UTC))
        claim.update(user={"login": "different-owner"}, author_association="OWNER")
        self.github.issue["assignees"] = []
        module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, [])
        self.assertEqual([argv for _, argv in self.github.calls if argv[:1] == ["gh"]], [])


if __name__ == "__main__":
    unittest.main()
