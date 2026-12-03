"""Pass-local journal reads avoid reparsing an unchanged journal."""
from __future__ import annotations

import contextvars
import gzip
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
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

    def test_actual_review_intake_matches_uncached_across_mid_pass_appends(self) -> None:
        def run(cached: bool) -> tuple[list[dict], list[str], int]:
            with tempfile.TemporaryDirectory() as d:
                cfg = Config(root=Path(d), repo="acme/widgets")
                events = cfg.factory / "events.jsonl"
                initial = [
                    {"event": "claimed", "pr": 1, "ticket": 1, "details": {"holds": ["host"]}},
                    {"event": "review-result", "pr": 1, "head": "head-1", "verdict": "APPROVE"},
                    {"event": "escalate", "pr": 2, "head": "head-2"},
                    {"event": "review-result", "pr": 3, "head": "head-3", "verdict": "REQUEST_CHANGES"},
                ]
                for row in initial:
                    lifecycle.append(events, row)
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
                    for n in range(1, 4)
                ]
                messages = []

                def readiness(n: int, head: str, _history: list[dict]) -> None:
                    lifecycle.append(events, {
                        "event": "review-readiness", "pr": n, "head": head,
                        "state": "ready", "details": {"holds": []},
                    })

                cache = lifecycle.event_cache() if cached else nullcontext()
                with patch.multiple(
                    dispatch,
                    create=True,
                    cfg=cfg,
                    ROOT=cfg.root,
                    REPO=cfg.repo,
                    FACTORY=cfg.factory,
                    EVENTS=events,
                ), patch.object(dispatch, "gh_json", return_value=prs), patch.object(
                    dispatch, "review_readiness", side_effect=readiness
                ), patch.object(dispatch, "log", side_effect=messages.append), patch.object(
                    lifecycle, "_read_events", wraps=lifecycle._read_events
                ) as physical_reads, cache:
                    dispatch.review_intake_pass(dry_run=False)
                count = physical_reads.call_count
                return lifecycle._read_events(events), messages, count

        uncached, uncached_messages, uncached_reads = run(False)
        cached, cached_messages, cached_reads = run(True)
        self.assertEqual((cached, cached_messages), (uncached, uncached_messages))
        self.assertGreater(uncached_reads, 1)
        self.assertEqual(cached_reads, 1)

    def test_cached_results_remain_nested_independent(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            expected = [{"event": "claimed", "details": {"holds": ["host"]}}]
            lifecycle.append(events, expected[0])

            with patch.object(
                lifecycle, "_read_events", wraps=lifecycle._read_events
            ) as physical_reads, lifecycle.event_cache():
                first = lifecycle.read_events(events)
                first[0]["details"]["holds"].append("mutated")
                first.append({"event": "escalate"})
                appended = {"event": "escalate", "details": {"holds": []}}
                lifecycle.append(events, appended)
                second = lifecycle.read_events(events)
                second[-1]["details"]["holds"].append("mutated")
                third = lifecycle.read_events(events)

            self.assertEqual(second[:-1], expected)
            self.assertEqual(third, [*expected, appended])
            self.assertEqual(physical_reads.call_count, 1)

    def test_live_and_archive_identity_changes_invalidate(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            lifecycle.append(events, {"event": "live"})
            archive = events.with_name(events.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(lifecycle._dump([{"event": "archived"}]))

            with patch.object(
                lifecycle, "_read_events", wraps=lifecycle._read_events
            ) as physical_reads, lifecycle.event_cache():
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)],
                    ["archived", "live"],
                )
                lifecycle.read_events(events)
                with gzip.open(archive.with_suffix(".tmp"), "wb"):
                    pass
                os.replace(archive.with_suffix(".tmp"), archive)
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)], ["live"]
                )
                archive.unlink()
                lifecycle.read_events(events)
                with gzip.open(archive, "wb"):
                    pass
                lifecycle.read_events(events)
                replacement = events.with_name("replacement.jsonl")
                replacement.write_bytes(lifecycle._dump([{"event": "replaced"}]))
                os.replace(replacement, events)
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)], ["replaced"]
                )
                with patch.object(lifecycle, "MAX_BYTES", 1):
                    lifecycle.append(events, {"event": "rotated", "payload": "x"})
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)],
                    ["replaced", "rotated"],
                )

            self.assertEqual(physical_reads.call_count, 6)

    def test_local_append_does_not_mask_external_archive_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            lifecycle.append(events, {"event": "live"})
            archive = events.with_name(events.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(lifecycle._dump([{"event": "old-archive"}]))

            with patch.object(
                lifecycle, "_read_events", wraps=lifecycle._read_events
            ) as physical_reads, lifecycle.event_cache():
                lifecycle.read_events(events)
                with gzip.open(archive.with_suffix(".tmp"), "wb") as handle:
                    handle.write(lifecycle._dump([{"event": "new-archive"}]))
                os.replace(archive.with_suffix(".tmp"), archive)
                lifecycle.append(events, {"event": "appended"})
                rows = lifecycle.read_events(events)

            self.assertEqual(
                [row["event"] for row in rows],
                ["new-archive", "live", "appended"],
            )
            self.assertEqual(physical_reads.call_count, 2)

    def test_archive_replaced_during_local_append_is_not_cached_under_new_key(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            lifecycle.append(events, {"event": "live"})
            archive = events.with_name(events.name + ".1.gz")
            dump = lifecycle._dump
            with gzip.open(archive, "wb") as handle:
                handle.write(dump([{"event": "old-archive"}]))

            def replace_archive(rows):
                temporary = archive.with_suffix(".tmp")
                with gzip.open(temporary, "wb") as handle:
                    handle.write(dump([{"event": "new-archive"}]))
                os.replace(temporary, archive)
                return dump(rows)

            with lifecycle.event_cache():
                lifecycle.read_events(events)
                with patch.object(lifecycle, "_dump", side_effect=replace_archive):
                    lifecycle.append(events, {"event": "appended"})
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)],
                    ["new-archive", "live", "appended"],
                )

    def test_claims_and_holds_match_uncached_after_external_escalation(self) -> None:
        def run(cached: bool) -> tuple[tuple[bool, str | None], tuple[bool, str | None], int]:
            with tempfile.TemporaryDirectory() as d:
                cfg = Config(root=Path(d), repo="acme/widgets", host_name="tank")
                events = cfg.factory / "events.jsonl"
                nonce = "00000000-0000-4000-8000-000000000007"
                execution = "execution-7"
                lifecycle.append(events, {
                    "event": "claimed", "ticket": 7, "claim_nonce": nonce,
                    "execution_id": execution,
                })
                old = datetime.now(UTC) - timedelta(days=1)
                claim = {
                    "id": 7, "host": "tank", "nonce": nonce, "login": "bot",
                    "heartbeat": old, "created": old,
                }
                issue = {
                    "labels": [{"name": "host:tank"}],
                    "assignees": [{"login": "bot"}],
                }
                scope = lifecycle.event_cache() if cached else nullcontext()
                with patch.multiple(
                    dispatch,
                    create=True,
                    cfg=cfg,
                    ROOT=cfg.root,
                    REPO=cfg.repo,
                    FACTORY=cfg.factory,
                    EVENTS=events,
                ), patch.object(
                    dispatch, "host_claim_login", return_value="bot"
                ), patch.object(
                    dispatch, "gh_json", return_value=[{"number": 17}]
                ), patch.object(
                    lifecycle, "_read_events", wraps=lifecycle._read_events
                ) as physical_reads, scope:
                    before = (
                        dispatch.interrupted_host_claim(7, [claim]) is not None,
                        dispatch.host_claim_hold(7, issue, [claim]),
                    )
                    contextvars.Context().run(
                        lifecycle.append,
                        events,
                        {"event": "escalate", "ticket": 7, "execution_id": execution},
                    )
                    after = (
                        dispatch.interrupted_host_claim(7, [claim]) is not None,
                        dispatch.host_claim_hold(7, issue, [claim]),
                    )
                return before, after, physical_reads.call_count

        uncached_before, uncached_after, uncached_reads = run(False)
        cached_before, cached_after, cached_reads = run(True)
        self.assertEqual(
            (cached_before, cached_after),
            (uncached_before, uncached_after),
        )
        self.assertEqual((cached_before, cached_after), ((True, None), (False, "open PR")))
        self.assertGreater(uncached_reads, cached_reads)
        self.assertEqual(cached_reads, 2)

    def test_append_during_physical_read_never_publishes_stale_rows(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            lifecycle.append(events, {"event": "before"})
            parsed = threading.Event()
            appended = threading.Event()
            physical = lifecycle._read_events

            def delayed_read(path: Path) -> list[dict]:
                rows = physical(path)
                parsed.set()
                self.assertTrue(appended.wait(5))
                return rows

            def append_between_read_and_publish() -> None:
                self.assertTrue(parsed.wait(5))
                lifecycle.append(events, {"event": "after"})
                appended.set()

            writer_context = contextvars.Context()
            writer = threading.Thread(
                target=writer_context.run,
                args=(append_between_read_and_publish,),
            )
            with patch.object(lifecycle, "_read_events", side_effect=delayed_read) as reads, \
                    lifecycle.event_cache():
                writer.start()
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)], ["before"]
                )
                writer.join(5)
                self.assertFalse(writer.is_alive())
                self.assertEqual(
                    [row["event"] for row in lifecycle.read_events(events)],
                    ["before", "after"],
                )

            self.assertEqual(reads.call_count, 2)


if __name__ == "__main__":
    unittest.main()
