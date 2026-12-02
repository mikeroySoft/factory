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
