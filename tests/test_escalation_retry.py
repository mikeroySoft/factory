"""A failed escalation must survive a GitHub outage and the next dispatcher pass."""
import copy
import subprocess
import unittest
from unittest import mock

from tests import test_host_claims


class EscalationRetryTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_double_gh_failure_finishes_pass_and_retries_claim(self):
        module = self.dispatcher("tank")
        issue = copy.deepcopy(self.github.issue)
        other = {**issue, "number": 8, "title": "Other ticket"}
        completed = []
        failures = []
        original_json = module.gh_json
        original_process = module.process_ticket

        def gh_json(args):
            if args[:2] == ["issue", "view"] and args[-1] in (
                "title,body,comments", "labels,assignees",
            ):
                failures.append(args[-1])
                raise subprocess.CalledProcessError(
                    1, ["gh", *args], stderr="GraphQL: API rate limit already exceeded",
                )
            return original_json(args)

        def worker(*args, **kwargs):
            module.gh_json(["issue", "view", "7", "--json", "title,body,comments"])

        def process(row, *args):
            if row["number"] == 8:
                completed.append(8)
                return
            return original_process(row, *args)

        with mock.patch.object(module, "frontier", return_value=[issue, other]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "gh_json", side_effect=gh_json), \
                mock.patch.object(module, "worker_round", side_effect=worker), \
                mock.patch.object(module, "process_ticket", side_effect=process):
            module.ticket_pass(1, False)
            completed.append("land")
        self.assertEqual(failures, ["title,body,comments", "labels,assignees"])
        self.assertEqual(completed, [8, "land"])
        self.assertFalse(module.active_tickets())
        self.assertFalse(module._HOST_CLAIMS)
        self.assertTrue(self.github.comments)  # Durable ownership retained during outage.

        # A new pass must retry even if the failed issue is absent from the frontier.
        with mock.patch.object(module, "frontier", return_value=[]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "run", wraps=module.run) as run:
            original_run = module.run._mock_wraps

            def post(cmd, *args, **kwargs):
                if cmd[:3] == ["gh", "issue", "comment"]:
                    return subprocess.CompletedProcess(cmd, 0, "https://github.com/local/claims/issues/7#issuecomment-99", "")
                return original_run(cmd, *args, **kwargs)

            run.side_effect = post
            module.ticket_pass(1, False)
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(self.github.issue["labels"], [{"name": "ready-for-human"}])
        self.assertEqual(self.github.comments, [])

    def test_dispatch_main_finishes_landing_and_other_ticket_after_outage(self):
        module = self.dispatcher("tank")
        issue = copy.deepcopy(self.github.issue)
        original_json = module.gh_json
        calls = []

        def github(args):
            if args[:2] == ["issue", "view"] and args[-1] in (
                "title,body,comments", "labels,assignees",
            ):
                raise subprocess.CalledProcessError(1, ["gh", *args])
            return original_json(args)

        def worker(*args, **kwargs):
            module.gh_json(["issue", "view", "7", "--json", "title,body,comments"])

        with mock.patch.object(module, "pin_root", return_value=[]), \
                mock.patch.object(module, "configure"), \
                mock.patch("factory.config.load", return_value=module.cfg), \
                mock.patch("factory.config.engine_commit", return_value=None), \
                mock.patch("factory.config.engine_target", return_value=None), \
                mock.patch.object(module, "github_preflight", return_value=None), \
                mock.patch.object(module, "_sweep_stale_factory_tempdirs"), \
                mock.patch.object(module, "worker_health_pass"), \
                mock.patch("factory.results.prune", return_value={"status": "complete"}), \
                mock.patch.object(module, "sync_pass", side_effect=lambda _: calls.append("sync")), \
                mock.patch.object(module, "merge_pass_locked", side_effect=lambda _: calls.append("land")), \
                mock.patch.object(module, "review_intake_pass"), \
                mock.patch("factory.manage.manage_pass"), \
                mock.patch("factory.learn.learn_pass", side_effect=lambda _: calls.append("learn")), \
                mock.patch.object(module, "frontier", return_value=[issue]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "gh_json", side_effect=github), \
                mock.patch.object(module, "worker_round", side_effect=worker):
            self.assertEqual(module.main([]), 0)
        self.assertEqual(calls, ["sync", "land", "learn"])

    def test_pending_retry_never_releases_a_replacement_owner(self):
        module = self.dispatcher("tank")
        pending = module.FACTORY / "pending-escalations" / "7.json"
        pending.parent.mkdir(parents=True)
        payload = {"ticket": 7, "body": "Old escalation", "round": 1, "nonce": "old"}
        payload["labels"] = ["--remove-label", "ready-for-agent", "--add-label", "ready-for-human"]
        pending.write_text("{}")
        self.github.add_claim("ultron", module.datetime.now(module.UTC))
        before = copy.deepcopy(self.github.issue)
        module._publish_escalation(pending, payload)
        self.assertEqual(self.github.issue, before)
        self.assertFalse(pending.exists())

    def test_comment_failure_retains_nonce_until_retry_succeeds(self):
        module = self.dispatcher("tank")
        self.github.add_claim("tank", module.datetime.now(module.UTC))
        pending = module.FACTORY / "pending-escalations" / "7.json"
        pending.parent.mkdir(parents=True)
        payload = {"ticket": 7, "body": "Escalation\nEvidence", "round": 1, "nonce": None}
        payload["labels"] = ["--remove-label", "ready-for-agent", "--add-label", "ready-for-human"]
        pending.write_text("{}")
        original_run = module.run
        comments = []

        def run(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                comments.append(cmd[-1])
                if len(comments) == 1:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(module, "run", side_effect=run):
            module._publish_escalation(pending, payload)
            self.assertTrue(pending.exists())
            module._publish_escalation(pending, module.json.loads(pending.read_text()))
        self.assertFalse(pending.exists())
        self.assertEqual(comments[0], comments[1])
        self.assertIn("Factory requeue: nonce=", comments[1])

    def test_preclaim_github_failure_retries_without_escalation(self):
        module = self.dispatcher("tank")
        issue = copy.deepcopy(self.github.issue)
        original_json = module.gh_json

        def gh_json(args):
            if args[:2] == ["issue", "view"]:
                raise subprocess.CalledProcessError(1, ["gh", *args])
            return original_json(args)

        with mock.patch.object(module, "frontier", return_value=[issue]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "gh_json", side_effect=gh_json):
            module.ticket_pass(1, False)
        self.assertEqual(self.github.issue["labels"], issue["labels"])
        self.assertEqual(self.github.comments, [])
        self.assertFalse(list((module.FACTORY / "pending-escalations").glob("*.json")))
        self.assertFalse((module.FACTORY / "escalations" / "7.md").exists())
        with mock.patch.object(module, "frontier", return_value=[issue]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "process_ticket") as process:
            module.ticket_pass(1, False)
        process.assert_called_once()

    def test_dry_run_github_failure_never_persists_or_publishes(self):
        module = self.dispatcher("tank")
        issue = copy.deepcopy(self.github.issue)
        before = copy.deepcopy(self.github.issue)
        with mock.patch.object(module, "frontier", return_value=[issue]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "initiative_kind", side_effect=
                                  subprocess.CalledProcessError(1, ["gh", "issue", "view"])):
            module.ticket_pass(1, True)
        self.assertEqual(self.github.issue, before)
        self.assertEqual(self.github.comments, [])
        self.assertFalse(list((module.FACTORY / "pending-escalations").glob("*.json")))
        self.assertFalse((module.FACTORY / "escalations" / "7.md").exists())

    def test_comment_only_retry_preserves_owner_requeue(self):
        module = self.dispatcher("tank")
        pending = module.FACTORY / "pending-escalations" / "7.json"
        pending.parent.mkdir(parents=True)
        payload = {"ticket": 7, "body": "Escalation", "round": 1, "nonce": None,
                   "labels": ["--remove-label", "ready-for-agent",
                              "--add-label", "ready-for-human"]}
        pending.write_text(module.json.dumps(payload))
        original_run = module.run
        comments = []

        def run(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "comment"]:
                comments.append(cmd[-1])
                if len(comments) == 1:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(module, "run", side_effect=run):
            module._publish_escalation(pending, payload)
            self.assertTrue(pending.exists())
            self.github.issue["labels"] = [{"name": "ready-for-agent"}]
            module._publish_escalation(pending, module.json.loads(pending.read_text()))
        self.assertEqual(self.github.issue["labels"], [{"name": "ready-for-agent"}])
        self.assertEqual(len(comments), 2)
        self.assertFalse(pending.exists())
