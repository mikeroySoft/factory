"""Escalated unpublished branches route once without repeating failed PR lookups."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import dispatch, handoff, lifecycle


class MissingPrHandoff(unittest.TestCase):
    def test_multiple_unpublished_tickets_and_later_pr(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            events = root / 'events.jsonl'
            cfg = SimpleNamespace(factory=root, repo='acme/widgets', manager=None)
            tickets = (888, 815, 801)
            prs = {}
            lookups = []
            comments = []
            for n in tickets:
                lifecycle.append(events, {'event': 'escalate', 'ticket': n, 'round': 1,
                                         'packet': str(root / f'{n}.md'), 'reason': 'gate failed'})

            def gh(args):
                if args[:2] == ['issue', 'list']:
                    return [{'number': n} for n in tickets]
                if args[:2] == ['pr', 'list']:
                    n = int(args[args.index('--head') + 1].split('/')[1])
                    return [prs[n]] if n in prs else []
                if args[:2] == ['pr', 'view']:
                    n = int(args[2].split('/')[1])
                    lookups.append(n)
                    if n not in prs:
                        raise subprocess.CalledProcessError(1, args, stderr='no pull requests found for branch')
                    return prs[n]
                raise AssertionError(args)

            def route(reader, n, reason, paths):
                reader.result['route'] = {'status': 'unassigned', 'owner': None, 'candidates': [],
                                          'source': 'none', 'reason': 'no owner', 'provenance': []}

            def run(args, **kwargs):
                comments.append(args)
                return subprocess.CompletedProcess(args, 0, f'https://github.com/acme/widgets/issues/{args[3]}#issuecomment-{len(comments)}\n')

            from factory import plan
            with patch.multiple(dispatch, cfg=cfg, EVENTS=events, FACTORY=root, create=True), \
                 patch.object(dispatch, 'gh_json', side_effect=gh), \
                 patch.object(dispatch, 'initiative_kind', return_value=False), \
                 patch.object(dispatch, 'run', side_effect=run), \
                 patch.object(plan.Reader, 'route', route):
                for _ in range(3):
                    handoff.handoff_pass()
                self.assertEqual(len(comments), len(tickets))
                self.assertEqual(lookups, list(tickets))
                prs[888] = {'url': 'https://github.com/acme/widgets/pull/999', 'files': []}
                handoff.handoff_pass()
                self.assertEqual(lookups, [*tickets, 888])
                self.assertEqual(len(comments), len(tickets))
                rows = lifecycle.read_events(events)
                self.assertEqual([e['ticket'] for e in rows if e.get('event') == 'handoff'], list(tickets))
