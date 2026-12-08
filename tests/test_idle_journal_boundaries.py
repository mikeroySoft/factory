"""Journal cache and rotation boundaries preserve committed consumer events."""
from __future__ import annotations

import gzip
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import lifecycle


class IdleJournalBoundariesTest(unittest.TestCase):
    def test_exact_max_bytes_stays_live_until_next_append(self) -> None:
        first = {"event": "at-limit"}
        second = {"event": "over-limit"}
        payload = lifecycle._dump([first])
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            archive = events.with_name(events.name + ".1.gz")
            with patch.object(lifecycle, "MAX_BYTES", len(payload)):
                lifecycle.append(events, first)
                self.assertEqual(events.read_bytes(), payload)
                self.assertFalse(archive.exists())
                self.assertEqual(lifecycle.read_events(events), [first])

                lifecycle.append(events, second)
                self.assertEqual(events.read_bytes(), b"")
                with gzip.open(archive, "rb") as handle:
                    self.assertEqual(handle.read(), lifecycle._dump([first, second]))
                self.assertEqual(lifecycle.read_events(events), [first, second])

    def test_equal_archive_keys_reuse_cached_rows_after_local_append(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            archived = {"event": "archived"}
            live = {"event": "live"}
            appended = {"event": "appended"}
            lifecycle.append(events, live)
            archive = events.with_name(events.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(lifecycle._dump([archived]))

            with lifecycle.event_cache(), patch.object(
                lifecycle, "_read_events", wraps=lifecycle._read_events
            ) as physical_reads:
                self.assertEqual(lifecycle.read_events(events), [archived, live])
                lifecycle.append(events, appended)
                self.assertEqual(
                    lifecycle.read_events(events), [archived, live, appended]
                )
                self.assertEqual(physical_reads.call_count, 1)

    def test_archive_changes_on_either_side_of_key_order_invalidate_append(self) -> None:
        for old_number, new_number in ((1, 2), (2, 1)):
            with self.subTest(old_number=old_number, new_number=new_number), \
                    tempfile.TemporaryDirectory() as d:
                events = Path(d) / "events.jsonl"
                lifecycle.append(events, {"event": "live"})
                old_archive = events.with_name(f"{events.name}.{old_number}.gz")
                new_archive = events.with_name(f"{events.name}.{new_number}.gz")
                dump = lifecycle._dump
                with gzip.open(old_archive, "wb") as handle:
                    handle.write(dump([{"event": "old-archive"}]))

                def replace_archive(rows, old_archive=old_archive, new_archive=new_archive, dump=dump):
                    # Segment number sorts before inode and timestamp fields in the key.
                    old_archive.unlink()
                    with gzip.open(new_archive, "wb") as handle:
                        handle.write(dump([{"event": "new-archive"}]))
                    return dump(rows)

                with lifecycle.event_cache(), patch.object(
                    lifecycle, "_read_events", wraps=lifecycle._read_events
                ) as physical_reads:
                    self.assertEqual(
                        lifecycle.read_events(events),
                        [{"event": "old-archive"}, {"event": "live"}],
                    )
                    with patch.object(lifecycle, "_dump", side_effect=replace_archive):
                        lifecycle.append(events, {"event": "appended"})
                    self.assertEqual(
                        lifecycle.read_events(events),
                        [{"event": "new-archive"}, {"event": "live"},
                         {"event": "appended"}],
                    )
                    self.assertEqual(physical_reads.call_count, 2)

    def test_archive_disappearing_between_listing_and_stat_invalidates_cache(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            lifecycle.append(events, {"event": "live"})
            archive = events.with_name(events.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(lifecycle._dump([{"event": "archived"}]))
            segments = lifecycle._segments

            def remove_listed_archive(path):
                listed = segments(path)
                archive.unlink(missing_ok=True)
                return listed

            with lifecycle.event_cache(), patch.object(
                lifecycle, "_read_events", wraps=lifecycle._read_events
            ) as physical_reads:
                self.assertEqual(
                    lifecycle.read_events(events),
                    [{"event": "archived"}, {"event": "live"}],
                )
                with patch.object(lifecycle, "_segments", side_effect=remove_listed_archive):
                    self.assertEqual(lifecycle.read_events(events), [{"event": "live"}])
                self.assertEqual(lifecycle.read_events(events), [{"event": "live"}])
                self.assertEqual(physical_reads.call_count, 3)
                self.assertEqual(lifecycle.read_events(events), [{"event": "live"}])
                self.assertEqual(physical_reads.call_count, 3)

    def test_archive_stat_permission_error_is_not_treated_as_disappearance(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            events = Path(d) / "events.jsonl"
            lifecycle.append(events, {"event": "live"})
            archive = events.with_name(events.name + ".1.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(lifecycle._dump([{"event": "archived"}]))
            stat = Path.stat

            def denied_archive_stat(path, *args, **kwargs):
                if path == archive:
                    raise PermissionError("archive stat denied")
                return stat(path, *args, **kwargs)

            with lifecycle.event_cache():
                self.assertEqual(
                    lifecycle.read_events(events),
                    [{"event": "archived"}, {"event": "live"}],
                )
                with patch.object(Path, "stat", new=denied_archive_stat), \
                        self.assertRaises(PermissionError):
                    lifecycle.read_events(events)


if __name__ == "__main__":
    unittest.main()
