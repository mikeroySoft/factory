"""Private, bounded OMP prompt transport through the real exec boundary."""

import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch

PROBE = '''
import json, os, sys, time
from pathlib import Path
receipt = Path(os.environ['RECEIPT'])
receipt.write_text(json.dumps({'cwd': str(Path.cwd())}))
argument = sys.argv[-1]
prompt_file = Path(argument[1:]) if argument.startswith('@') else None
if os.environ.get('FAIL_READ'):
    prompt_file.unlink()
if os.environ.get('WAIT'):
    time.sleep(60)
prompt = prompt_file.read_text(encoding='utf-8') if prompt_file else argument
receipt.write_text(json.dumps({
    'cwd': str(Path.cwd()), 'prompt': prompt,
    'mode': prompt_file.stat().st_mode & 0o777 if prompt_file else None,
    'argv': sys.argv,
    'diff': Path('review.diff').read_text() if Path('review.diff').exists() else None,
    'snapshot': Path('snapshot/source.txt').read_text() if Path('snapshot').exists() else None,
}))
print('```json\\n{"verdict":"APPROVE","findings":[]}\\n```\\nVERDICT: APPROVE')
'''


class ReviewerPromptTransportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        (self.repo / 'source.txt').write_text('base\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.omp = self.root / 'omp'
        self.omp.write_text(f'#!{sys.executable}\n' + PROBE)
        self.omp.chmod(0o755)
        self.receipt = self.root / 'receipt.json'
        self.cfg = config.Config(
            root=self.repo, repo='example/repo', reviewer=[str(self.omp), '{prompt}'],
            reviewer_json_mode=False,
        )
        self.enterContext(mock.patch.object(dispatch, 'cfg', self.cfg, create=True))
        self.enterContext(mock.patch.dict(os.environ, {'RECEIPT': str(self.receipt)}))
        self.enterContext(mock.patch.object(dispatch, '_review_policy', return_value=('', 5)))
        self.enterContext(mock.patch.object(dispatch, '_review_retry_delay', return_value=0))

    def git(self, *args):
        return subprocess.check_output(
            ['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.com',
             '-c', 'commit.gpgsign=false', *args], cwd=self.repo, text=True,
        ).strip()

    def assert_receipt(self, prompt, diff=None):
        seen = json.loads(self.receipt.read_text())
        self.assertEqual(seen['prompt'], prompt)
        self.assertEqual(seen['diff'], diff)
        self.assertEqual(seen['mode'], stat.S_IRUSR | stat.S_IWUSR)
        self.assertLess(sum(len(arg.encode()) + 1 for arg in seen['argv']), 4096)
        self.assertFalse(Path(seen['cwd']).exists(), 'review sandbox leaked')
        return seen

    def test_oversized_prompt_and_multimegabyte_diff_reach_reviewer_intact(self):
        prompt = 'Review é\n' + 'p' * (128 * 1024 + 1)
        diff = 'diff --git a/source.txt b/source.txt\n' + '+full diff é\n' * 200_000
        self.assertGreater(len(diff.encode()), 2 * 1024 * 1024)
        result = dispatch._run_reviewer(
            [str(self.omp), prompt], self.repo, self.base, diff, prompt=prompt,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self.assert_receipt(prompt, diff)
        self.assertEqual(seen['snapshot'], 'base\n')

    def test_run_reviewer_transports_separate_repository_diff(self):
        source = 'changed é\n' * 220_000
        (self.repo / 'source.txt').write_text(source)
        self.git('add', '.')
        self.git('commit', '-qm', 'large diff')
        head = self.git('rev-parse', 'HEAD')
        diff = subprocess.check_output(
            ['git', 'diff', '--no-color', '--no-ext-diff', '--src-prefix=a/',
             '--dst-prefix=b/', f'{self.base}..{head}'], cwd=self.repo, text=True,
        )
        prompt = 'Full review packet\n' + 'é' * (128 * 1024)
        result = dispatch.run_reviewer(self.repo, prompt, head, base_ref=self.base)
        self.assertEqual((result['accepted'], result['verdict'], result['attempts']),
                         (True, 'APPROVE', 1), result['findings'])
        seen = self.assert_receipt(prompt, diff)
        self.assertEqual(seen['snapshot'], source)

    def test_prompt_arguments_preserve_prefix_suffix_and_empty_input(self):
        for prompt in ('packet é {prompt}', ''):
            with self.subTest(prompt=prompt):
                argument = f'prefix {prompt} suffix' if prompt else prompt
                command = [str(self.omp), '-p', '--mode', 'text', argument, prompt]
                result = dispatch._run_reviewer(command, prompt=prompt)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_receipt(f'{argument} {prompt}')

    def test_prompt_creation_failure_is_unavailable_with_errno(self):
        with mock.patch.object(
            dispatch.tempfile, 'mkstemp', side_effect=OSError(errno.ENOSPC, 'prompt disk full'),
        ):
            result = dispatch.run_reviewer(self.repo, 'review', self.base, base_ref=self.base)
        self.assertEqual(result['reason'], 'reviewer_unavailable')
        self.assertIsNone(result['verdict'])
        self.assertFalse(result['accepted'])
        self.assertIn('[Errno 28] prompt disk full', result['findings'])
        self.assertFalse(self.receipt.exists())

    def test_prompt_read_failure_is_unavailable_with_errno_and_cleanup(self):
        result = dispatch.run_reviewer(
            self.repo, 'review', self.base, base_ref=self.base, env={'FAIL_READ': '1'},
        )
        self.assertEqual(result['reason'], 'reviewer_unavailable')
        self.assertIsNone(result['verdict'])
        self.assertFalse(result['accepted'])
        self.assertIn('[Errno 2]', result['findings'])
        self.assertFalse(Path(json.loads(self.receipt.read_text())['cwd']).exists())

    def test_prompt_write_failure_is_unavailable_with_errno_and_cleanup(self):
        write_text = Path.write_text
        directories = []

        def fail_prompt_write(path, *args, **kwargs):
            if path.name == 'review-prompt.md':
                directories.append(path.parent)
                raise OSError(errno.ENOSPC, 'prompt write failed')
            return write_text(path, *args, **kwargs)

        with mock.patch.object(Path, 'write_text', fail_prompt_write):
            result = dispatch.run_reviewer(self.repo, 'review', self.base, base_ref=self.base)
        self.assertEqual(result['reason'], 'reviewer_unavailable')
        self.assertIsNone(result['verdict'])
        self.assertFalse(result['accepted'])
        self.assertIn('[Errno 28] prompt write failed', result['findings'])
        self.assertEqual(len(directories), 3)
        self.assertTrue(all(not directory.exists() for directory in directories))
        self.assertFalse(self.receipt.exists())

    def test_prompt_cleanup_on_timeout(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            dispatch._run_reviewer(
                [str(self.omp), 'review'], prompt='review', timeout=0.2,
                env_overrides={'WAIT': '1'},
            )
        self.assertFalse(Path(json.loads(self.receipt.read_text())['cwd']).exists())

    def test_transport_uses_executable_value_not_identity(self):
        class NonInternedPath(type(Path())):
            @property
            def name(self):
                return ''.join(list(super().name))

        self.assertEqual(NonInternedPath(self.omp).name, 'omp')
        self.assertIsNot(NonInternedPath(self.omp).name, 'omp')
        prompt = 'review packet ' + 'x' * (128 * 1024 + 1)
        with mock.patch.object(dispatch, 'Path', NonInternedPath):
            result = dispatch.run_reviewer(self.repo, prompt, self.base, base_ref=self.base)
        self.assertTrue(result['accepted'], result['findings'])
        self.assert_receipt(prompt, '')

    def test_non_omp_reviewers_keep_inline_prompt(self):
        for name in ('alpha-reviewer', 'zeta-reviewer'):
            with self.subTest(name=name):
                executable = self.root / name
                executable.write_text(self.omp.read_text())
                executable.chmod(0o755)
                result = dispatch.run_reviewer(
                    self.repo, 'review packet é', self.base, base_ref=self.base,
                    reviewer=[str(executable), '{prompt}'],
                )
                self.assertTrue(result['accepted'], result['findings'])
                seen = json.loads(self.receipt.read_text())
                self.assertEqual(seen['prompt'], 'review packet é')
                self.assertEqual(seen['argv'][-1], 'review packet é')
                self.assertIsNone(seen['mode'])
                self.assertFalse(Path(seen['cwd']).exists())

    def test_prompt_cleanup_on_exec_failure(self):
        mkstemp = tempfile.mkstemp
        directories = []

        def record_prompt(*args, **kwargs):
            directories.append(Path(kwargs['dir']))
            return mkstemp(*args, **kwargs)

        with mock.patch.object(dispatch.tempfile, 'mkstemp', side_effect=record_prompt):
            result = dispatch.run_reviewer(
                self.repo, 'review packet', self.base, base_ref=self.base,
                reviewer=[str(self.root / 'missing' / 'omp'), '{prompt}'],
            )
        self.assertEqual(result['reason'], 'reviewer_unavailable')
        self.assertIsNone(result['verdict'])
        self.assertFalse(result['accepted'])
        self.assertIn('[Errno 2]', result['findings'])
        self.assertEqual(len(directories), 3)
        self.assertTrue(all(not directory.exists() for directory in directories))
        self.assertFalse(self.receipt.exists())

    def test_omp_without_prompt_argument_keeps_command_intact(self):
        result = dispatch._run_reviewer([str(self.omp), 'fixed packet'], prompt='unused prompt')
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(self.receipt.read_text())
        self.assertEqual(seen['prompt'], 'fixed packet')
        self.assertIsNone(seen['mode'])
        self.assertFalse(Path(seen['cwd']).exists())
