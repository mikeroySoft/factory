"""The built-in second reviewer upgrades without replacing host choices."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from factory import config, dispatch
from tests import test_risk_merge as risk_suite


class SecondReviewerDefaultTest(unittest.TestCase):
    def test_default_model_and_argv(self) -> None:
        cfg = config.Config(Path("."), "acme/widgets")
        self.assertEqual(config.command_model(cfg.second_reviewer), "openai-codex/gpt-6.3-astra")
        self.assertEqual(cfg.second_reviewer, [
            "omp", "-p", "--no-session", "--model", "openai-codex/gpt-6.3-astra", "{prompt}",
        ])

    def test_host_second_command_override_wins(self) -> None:
        command = ["omp", "-p", "--no-session", "--model", "host/custom-astra", "{prompt}"]
        for host in (
            {"defaults": {"review": {"second_command": command}}},
            {"defaults": {"review": {"second_command": ["other-reviewer"]}},
             "repo": {"acme/widgets": {"review": {"second_command": command}}}},
        ):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / config.CONFIG_NAME).write_text('[repo]\nslug = "acme/widgets"\n')
                with mock.patch.object(config, "repo_root", return_value=root), \
                        mock.patch.object(config, "host_config", return_value=host):
                    cfg = config.load(root)
                self.assertEqual(cfg.second_reviewer, command)
                self.assertEqual(config.command_model(cfg.second_reviewer), "host/custom-astra")


class SecondReviewerCommentTest(unittest.TestCase):
    def setUp(self) -> None:
        risk_suite.isolate_journal(self)
        risk_suite.WorkerModelProvenanceTest.setUp(self)

    patched = risk_suite.WorkerModelProvenanceTest.patched
    prepare = risk_suite.WorkerModelProvenanceTest.prepare
    work = risk_suite.WorkerModelProvenanceTest.work
    review = risk_suite.WorkerModelProvenanceTest.review

    def test_high_risk_comment_uses_default_second_model(self) -> None:
        self.prepare()
        self.cfg.second_reviewer = config.Config(self.root, "acme/widgets").second_reviewer
        with mock.patch.object(dispatch, "pr_comment", wraps=dispatch.pr_comment) as comment:
            dispatch.process_ticket(self.github.issue(), 30, False, forced=True)
        provenance = "second=openai-codex/gpt-6.3-astra"
        self.assertTrue(any(provenance in call.args[1] for call in comment.call_args_list))
        self.assertTrue(any(cmd[1:3] == ["pr", "comment"] for cmd in self.github.calls))
        for prompt in self.prompts:
            self.assertIn(provenance, prompt)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
