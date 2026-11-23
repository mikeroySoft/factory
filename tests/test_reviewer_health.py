"""#898: missing reviewer credentials defer a pass, never individual tickets."""
from __future__ import annotations

import socket
import sys
import unittest

from factory import lifecycle
from tests import test_dispatch_lifecycle as fixture

AUTH_ERROR = (
    "error: No API key found for anthropic.\n"
    "Use /login, set an API key environment variable, or create /home/mike/.omp/agent/agent.db"
)
APPROVE = '```json\n{"verdict":"APPROVE","findings":[]}\n```\nVERDICT: APPROVE'

# Two opted-in revisions. All writes are logged, so deferral must leave this log absent.
TWO_PRS = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
prs = [{"number": n, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
        "headRefName": f"feature/{n}", "headRefOid": f"head-{n}", "baseRefOid": "base",
        "baseRefName": "main", "labels": [{"name": "needs-review"}],
        "reviewDecision": "", "reviewRequests": [], "author": {"login": "author"}}
       for n in (7, 8)]
if a == ["api", "rate_limit"]:
    value = {"resources": {k: {"remaining": 5000} for k in ("core", "graphql")}}
elif a[:3] == ["api", "--paginate", "--slurp"]:
    value = [[]]
elif a[:2] == ["pr", "list"]:
    value = prs
elif a[:2] == ["pr", "checks"]:
    value = [{"name": "ci", "bucket": "pending"}]
elif a[:2] == ["pr", "view"]:
    value = next(p for p in prs if p["number"] == int(a[2]))
elif a[:2] == ["api", "user"]:
    value = {"login": "reviewer"}
elif a[:2] == ["api", "--method"]:
    with Path(os.environ["SMOKE_STATE"]).with_suffix(".writes").open("a") as out:
        out.write(json.dumps(a) + "\\n")
    value = {}
elif a[0] == "api" and "/compare/" in a[1]:
    print("diff --git a/file.py b/file.py\\n@@ -1 +1 @@\\n-old\\n+new")
    sys.exit(0)
elif a[:2] == ["issue", "list"]:
    value = []
else:
    raise SystemExit("Unexpected operation: " + repr(a))
print(json.dumps(value))
'''


class ReviewerHealthTest(unittest.TestCase):
    setUp = fixture.LocalCLI.setUp
    git = fixture.LocalCLI.git
    write_config = fixture.LocalCLI.write_config
    commit_config = fixture.LocalCLI.commit_config
    cli = fixture.LocalCLI.cli

    def reviewer_output(self, output, code=0):
        self.reviewer.write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "p = Path(os.environ['SMOKE_STATE']).with_suffix('.calls')\n"
            "with p.open('a') as out: out.write('reviewer\\n')\n"
            f"print({output!r}, file=sys.stderr if {code} else sys.stdout)\n"
            f"raise SystemExit({code})\n"
        )

    def calls(self):
        path = self.state.with_suffix('.calls')
        return len(path.read_text().splitlines()) if path.exists() else 0

    def test_auth_missing_blocks_two_reviews_without_state_or_budget_changes(self):
        self.reviewer_output(AUTH_ERROR, 1)
        (self.bin / 'gh').write_text(TWO_PRS)
        self.write_config(reviewer=[sys.executable, str(self.reviewer), '--model',
                                    'anthropic/claude-opus-5-5', '{prompt}'])
        self.commit_config()
        # Existing budget evidence must remain intact, not reset on deferral.
        self.events.parent.mkdir(parents=True, exist_ok=True)
        for n in (7, 8):
            lifecycle.append(self.events, {'event': 'attempt', 'ticket': n, 'attempt': 1, 'gate': 'PASS'})
        before = lifecycle.read_events(self.events)
        result = self.cli('dispatch')
        rows = lifecycle.read_events(self.events)
        self.assertEqual(self.calls(), 1, result.stdout)
        self.assertEqual([r for r in rows if r.get('ticket') in (7, 8)], before)
        self.assertFalse(any(r.get('event') in {'review-intake', 'review', 'review-rework', 'escalate'} for r in rows))
        gates = [r for r in rows if r.get('kind') == 'wait'
                 and r.get('wait', {}).get('reason') == 'reviewer_auth_missing']
        self.assertEqual(len(gates), 1, rows)
        gate = gates[0]
        self.assertIsNone(gate['ticket'])
        self.assertEqual(gate['wait']['details']['host'], socket.gethostname())
        self.assertEqual(gate['wait']['details']['model'], 'anthropic/claude-opus-5-5')
        self.assertIn('reviewer_auth_missing', result.stdout)
        self.assertFalse(self.state.with_suffix('.writes').exists())
        # A fresh pass re-probes and admits both unchanged heads once login works.
        self.reviewer_output(APPROVE)
        self.cli('dispatch')
        rows = lifecycle.read_events(self.events)
        self.assertEqual({r['pr'] for r in rows if r.get('event') == 'review-result'}, {7, 8})
        self.assertEqual(self.calls(), 4)  # failed probe, recovered probe, two reviews

    def test_passing_probe_preserves_ticket_review(self):
        self.reviewer_output(APPROVE)
        self.cli('dispatch', '--ticket', '7')
        rows = lifecycle.read_events(self.events)
        self.assertEqual(self.calls(), 2)
        self.assertEqual([r['verdict'] for r in rows if r.get('event') == 'review'], ['APPROVE'])
        self.assertEqual(len([r for r in rows if r.get('event') == 'approved']), 1)
        self.assertFalse(any(r.get('event') == 'escalate' for r in rows))

    def test_unknown_probe_failure_preserves_three_ticket_retries(self):
        self.reviewer_output('temporary provider failure retry-after-ms=0', 1)
        self.cli('dispatch', '--ticket', '7')
        rows = lifecycle.read_events(self.events)
        self.assertEqual(self.calls(), 4)  # one probe, three ordinary tooling retries
        self.assertEqual([r['code'] for r in rows if r.get('event') == 'escalate'], ['reviewer_unavailable'])
        self.assertFalse(any(r.get('event') == 'review-rework' for r in rows))

    def test_dry_run_does_not_probe(self):
        self.reviewer_output(AUTH_ERROR, 1)
        self.cli('dispatch', '--dry-run')
        self.assertEqual(self.calls(), 0)
        self.assertFalse(self.events.exists())
