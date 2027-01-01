"""A changing global /proc/locks traversal must not hide a stable FLOCK."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import lifecycle, platform_identity
from tests import test_resources


class ResourceAttributionTest(unittest.TestCase):
    def test_omitted_global_lock_still_identifies_the_holder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root / "exclusive.lock"
            lock.touch()
            identity = lifecycle._lock(lock)
            process = root / str(os.getpid())
            (process / "fd").mkdir(parents=True)
            (process / "fdinfo").mkdir()
            (process / "fd" / "7").hardlink_to(lock)
            device, inode = identity["device"], identity["inode"]
            (process / "fdinfo" / "7").write_text(
                f"pos:\t0\nlock:\t1: FLOCK ADVISORY WRITE {os.getpid()} "
                f"{os.major(device):02x}:{os.minor(device):02x}:{inode} 0 EOF\n"
            )
            read_text, iterdir = Path.read_text, Path.iterdir

            def read(path, *args, **kwargs):
                if path == Path("/proc/locks"):
                    # seq_file resumes by list position between pages. Removing
                    # unrelated locks can move this still-held lock behind it.
                    return ""
                return read_text(path, *args, **kwargs)

            def directories(path):
                return iter([process]) if path == Path("/proc") else iterdir(path)

            with patch.object(platform_identity, "darwin", return_value=False), \
                    patch.object(Path, "read_text", read), \
                    patch.object(Path, "iterdir", directories):
                self.assertEqual(lifecycle._lock_holders(identity), [os.getpid()])

    def test_fdinfo_parser_keeps_only_matching_flock_owners(self) -> None:
        lock = {"device": os.makedev(0xab, 0xcd), "inode": 123}
        lines = [
            "pos:\t0",
            "11: DELEG ACTIVE WRITE 92 ab:cd:123 0 EOF",
            "1: POSIX ADVISORY WRITE 99 ab:cd:123 0 EOF",
            "2: -> FLOCK ADVISORY WRITE 98 ab:cd:123 0 EOF",
            "lock:\t3: FLOCK ADVISORY WRITE 97 ab:ce:123 0 EOF",
            "lock:\t4: FLOCK ADVISORY WRITE 96 ac:cd:123 0 EOF",
            "lock:\t5: FLOCK ADVISORY WRITE 95 ab:cd:124 0 EOF",
            "lock:\t6: FLOCK ADVISORY WRITE 20 ab:cd:123 0 EOF",
            "lock:\t7: FLOCK ADVISORY READ 10 ab:cd:123 0 EOF",
            "lock:\t8: FLOCK ADVISORY READ 10 ab:cd:123 0 EOF",
            "lock:\t9: FLOCK ADVISORY WRITE 94 ab:cd:123 0",
            "lock:\t10: FLOCK ADVISORY WRITE 93 ab:cd:123 0 EOF extra",
        ]
        self.assertEqual(lifecycle._flock_holders(lock, lines), [10, 20])

    def test_release_gap_survives_an_omitted_global_lock(self) -> None:
        case = test_resources.ResourcesTest(
            "test_live_old_holder_cannot_own_external_replacement_during_release_gap"
        )
        self.addCleanup(case.doCleanups)
        case.setUp()
        read_text = Path.read_text
        reads = 0

        def read(path, *args, **kwargs):
            nonlocal reads
            if path == Path("/proc/locks"):
                reads += 1
                if reads == 2:
                    return ""  # stable external replacement omitted during traversal
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            case.test_live_old_holder_cannot_own_external_replacement_during_release_gap()

    def test_unreadable_or_malformed_global_table_is_unattributed(self) -> None:
        lock = {"device": os.makedev(8, 1), "inode": 123}
        with patch.object(platform_identity, "darwin", return_value=False):
            with patch.object(Path, "read_text", side_effect=PermissionError("restricted")):
                self.assertIsNone(lifecycle._lock_holders(lock))
            with patch.object(Path, "read_text", return_value="1: FLOCK ADVISORY WRITE 7 zz:01:123 0 EOF"):
                self.assertIsNone(lifecycle._lock_holders(lock))

    def test_closed_descriptor_does_not_hide_another_holder(self) -> None:
        lock = {"device": os.makedev(8, 1), "inode": 123}
        process = Path("/proc/123")
        info = process / "fdinfo"
        directories = {
            Path("/proc"): [Path("/proc/self"), Path("/proc/99999999"), process],
            info: [info / "closed", info / "reused", info / "held"],
        }

        def iterdir(path):
            if path not in directories:
                raise FileNotFoundError(path)  # a process exited during the scan
            return iter(directories[path])

        def read(path, *args, **kwargs):
            if path == Path("/proc/locks"):
                return ""
            if path.name == "closed":
                raise FileNotFoundError(path)
            if path.name == "reused":
                return "lock:\t1: FLOCK ADVISORY WRITE bad invalid 0 EOF"
            return "lock:\t1: FLOCK ADVISORY WRITE 123 08:01:123 0 EOF"

        with patch.object(platform_identity, "darwin", return_value=False), \
                patch.object(Path, "iterdir", iterdir), patch.object(Path, "read_text", read):
            self.assertEqual(lifecycle._lock_holders(lock), [123])
