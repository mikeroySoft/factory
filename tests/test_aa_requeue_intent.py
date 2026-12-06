"""Fast shared-intent trust and replay boundaries; the cross-host suite owns real-git proof."""
import json
import unittest
from unittest import mock

from factory import config, dispatch, generation, lifecycle
from tests import test_cross_host_requeue as cross_host


class SharedIntentBoundaryTest(unittest.TestCase):
    setUp = cross_host.CrossHostRequeueTest.setUp
    events = cross_host.CrossHostRequeueTest.events
    publish = cross_host.CrossHostRequeueTest.publish
    provider = cross_host.CrossHostRequeueTest.provider
    observe = cross_host.CrossHostRequeueTest.observe

    def test_shared_receipt_is_bound_to_repository_ticket_actor_and_intent(self):
        self.publish()
        original = json.loads(self.comments[0]["body"][len(generation.SHARED_PREFIX):])
        for field, value in (("repository", "other/repo"), ("ticket", 10), ("actor", "other"),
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
                comments = [{"body": "ordinary comment"}, {"body": None}, *self.comments]
                timeline = [{"event": "assigned"}, {"event": "commented", "id": 999}, *self.timeline]
                decision = generation.shared_requeue(json.loads(json.dumps(comments)),
                                                     json.loads(json.dumps(timeline)), self.cfg.repo, 9)
                self.assertEqual((decision["decision"], decision["intent"]),
                                 (self.preview["proposal_id"], "fresh"))

    def test_new_release_opens_next_generation_but_other_tickets_cannot_consume_it(self):
        self.publish()
        # Large, separately decoded ticket IDs exercise provider value equality.
        number = int("1145")
        value = json.loads(self.comments[0]["body"][len(generation.SHARED_PREFIX):])
        value["ticket"] = number
        self.comments[0]["body"] = generation.SHARED_PREFIX + json.dumps(value)
        lifecycle.append(dispatch.EVENTS, {"event": "generation", "ticket": number,
                                          "generation": 1, "intent": "resume", "decision": "older"})
        lifecycle.append(dispatch.EVENTS, {"event": "generation", "ticket": number + 1,
                                          "generation": 8, "intent": "fresh", "decision": value["decision"]})
        # A non-generation event with this decision must not count as consumption either.
        lifecycle.append(dispatch.EVENTS, {"event": "human-decision", "ticket": number,
                                          "decision": value["decision"]})
        with mock.patch.multiple(dispatch, gh_json=self.provider, run=self.github.run):
            self.assertTrue(dispatch.observe_owner_requeue(number, self.github.issue()))
            self.assertTrue(dispatch.observe_owner_requeue(int("1145"), self.github.issue()))
        rows = [row for row in self.events("generation") if row["ticket"] == number]
        self.assertEqual([(row["generation"], row["intent"]) for row in rows], [(1, "resume"), (2, "fresh")])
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
                provider = self.provider
                def malformed(args, pages=pages, provider=provider):
                    if any(arg.endswith("/timeline") for arg in args):
                        return pages
                    return provider(args)
                with mock.patch.multiple(dispatch, gh_json=malformed, run=self.github.run):
                    self.assertFalse(dispatch.observe_owner_requeue(9, self.github.issue()))
                self.assertEqual(self.events("generation"), [])
                self.assertEqual(self.events("claimed"), [])
                self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)


if __name__ == "__main__":
    unittest.main()
