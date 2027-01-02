"""Escalated unpublished branches route once without repeating failed PR lookups."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import dispatch, handoff, lifecycle
from tests.gh_helpers import owner_state_default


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
                if (default := owner_state_default(args)) is not NotImplemented:
                    return default
                raise AssertionError(args)

            def route(reader, n, reason, paths):
                reader.result['route'] = {'status': 'unassigned', 'owner': None, 'candidates': [],
                                          'source': 'none', 'reason': 'no owner', 'provenance': []}

            def run(args, **kwargs):
                comments.append(args)
                return subprocess.CompletedProcess(args, 0, f'https://github.com/acme/widgets/issues/{args[3]}#issuecomment-{len(comments)}\n')

            from factory import plan
            with patch.multiple(dispatch, cfg=cfg, REPO=cfg.repo, EVENTS=events, FACTORY=root, create=True), \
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
                # The same escalation remains routed once even after its PR appears.
                handoff.handoff_pass()
                self.assertEqual(len(comments), len(tickets))
                lifecycle.append(events, {'event': 'generation', 'ticket': 815, 'generation': 1, 'intent': 'resume'})
                lifecycle.append(events, {'event': 'escalate', 'ticket': 815, 'round': 1,
                                         'packet': str(root / '815.md'), 'reason': 'gate failed again'})
                handoff.handoff_pass()
                self.assertEqual(len(comments), len(tickets) + 1)
                self.assertIn('815/g1/1', comments[-1][-1])
                # Upgrade an already-routed ticket whose old receipt has no no-PR observation.
                import json
                events.write_text(''.join(json.dumps(e) + '\n' for e in lifecycle.read_events(events)
                                          if e.get('event') != 'handoff-pr-missing'))
                before = len(comments)
                before_lookups = len(lookups)
                handoff.handoff_pass()
                after_upgrade = len(lookups)
                handoff.handoff_pass()
                self.assertEqual(after_upgrade - before_lookups, len(tickets))
                self.assertEqual(lookups[after_upgrade:], [888])
                self.assertEqual(len(comments), before)
