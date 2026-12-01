"""Pass-local journal reads avoid reparsing an unchanged journal."""
from __future__ import annotations

import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from factory import dispatch, lifecycle
from factory.config import Config


class IdleJournalCacheTest(unittest.TestCase):
    def test_review_intake_prs_parse_journal_once(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(root=Path(d), repo="acme/widgets")
            events = cfg.factory / "events.jsonl"
            lifecycle.append(events, {"event": "seed"})
            prs = [
                {
                    "number": n,
                    "state": "OPEN",
                    "isDraft": False,
                    "isCrossRepository": False,
                    "headRefName": f"agent/{n}",
                    "headRefOid": f"head-{n}",
                    "baseRefOid": "base",
                    "labels": [{"name": dispatch.LABEL_REVIEW}],
                    "reviewRequests": [],
                }
                for n in range(1, 6)
            ]
            cache = getattr(lifecycle, "event_cache", nullcontext)
            with patch.multiple(
                dispatch,
                create=True,
                cfg=cfg,
                ROOT=cfg.root,
                REPO=cfg.repo,
                FACTORY=cfg.factory,
                EVENTS=events,
            ), patch.object(dispatch, "gh_json", return_value=prs), patch.object(
                lifecycle, "_rows", wraps=lifecycle._rows
            ) as physical_reads, cache():
                dispatch.review_intake_pass(dry_run=True)

            self.assertEqual(physical_reads.call_count, 1)


if __name__ == "__main__":
    unittest.main()
