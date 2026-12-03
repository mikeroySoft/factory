import json
import sys
import tempfile
import unittest
from pathlib import Path

from factory import dispatch


class ReviewerLaunchTest(unittest.TestCase):
    def _probe(self, root, name, source):
        probe = root / name
        probe.write_text(f'#!{sys.executable}\n{source}')
        probe.chmod(0o700)
        return probe

    def test_non_omp_reviewers_keep_prompt_on_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('amp', 'zmp'):
                with self.subTest(name=name):
                    probe = self._probe(
                        root,
                        name,
                        'import json, sys\nprint(json.dumps(sys.argv[1:]))\n',
                    )
                    result = dispatch._run_reviewer(
                        [str(probe), '--prompt', 'review'], prompt='review',
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), ['--prompt', 'review'])

    def test_omp_without_prompt_keeps_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = self._probe(
                root,
                'omp',
                'import json, sys\nprint(json.dumps(sys.argv[1:]))\n',
            )
            result = dispatch._run_reviewer(
                [str(probe), '--prompt', 'review'], prompt=None,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), ['--prompt', 'review'])

    def test_omp_moves_all_prompt_arguments_to_private_stdin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = self._probe(
                root,
                'omp',
                'import json, os, stat, sys\n'
                'from pathlib import Path\n'
                'print(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read(), '
                '"mode": stat.S_IMODE(os.fstat(0).st_mode), '
                '"path": next(str(p) for p in Path.cwd().glob("prompt-*") '
                'if p.stat().st_ino == os.fstat(0).st_ino)}))\n',
            )
            result = dispatch._run_reviewer(
                [
                    str(probe),
                    'omp',
                    '--keep',
                    'wrapped-omp-value',
                    '--flag',
                    'second-omp',
                ],
                prompt='omp',
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            received = json.loads(result.stdout)
            self.assertEqual(received['stdin'], 'omp\nwrapped-omp-value\nsecond-omp')
            self.assertEqual(received['argv'], ['--keep', '--flag'])
            self.assertEqual(received['mode'], 0o600)
            self.assertFalse(Path(received['path']).exists())

    def test_nonzero_omp_exit_is_returned_with_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = self._probe(
                root,
                'omp',
                'import sys\n'
                'print("review-output")\n'
                'print("review-error", file=sys.stderr)\n'
                'raise SystemExit(7)\n',
            )
            result = dispatch._run_reviewer(
                [str(probe), 'review'], prompt='review',
            )
            self.assertEqual(result.returncode, 7)
            self.assertEqual(result.stdout, 'review-output\n')
            self.assertEqual(result.stderr, 'review-error\n')
