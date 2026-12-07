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
            (root / "unrelated").mkdir()
            (root / "99999999").mkdir()  # exited before its descriptors were read
            (process / "fd" / "8").touch()  # another inode
            (process / "fd" / "9").symlink_to(root / "closed")
            (process / "fd" / "10").hardlink_to(lock)  # closed before fdinfo read
            (process / "fd" / "11").hardlink_to(lock)
            (process / "fdinfo" / "11").write_text(
                f"lock:\t1: FLOCK ADVISORY WRITE 999 {os.major(device):02x}:"
                f"{os.minor(device):02x}:{inode + 1} 0 EOF\n"  # descriptor reused
            )
            (process / "fd" / "12").hardlink_to(lock)
            (process / "fdinfo" / "12").write_text("lock:\t1: FLOCK ADVISORY WRITE bad invalid 0 EOF\n")
            read_text, iterdir = Path.read_text, Path.iterdir

            def read(path, *args, **kwargs):
                if path == Path("/proc/locks"):
                    # seq_file resumes by list position between pages. Removing
                    # unrelated locks can move this still-held lock behind it.
                    return ""
                return read_text(path, *args, **kwargs)

            def directories(path):
                if path == Path("/proc"):
                    return iter([root / "unrelated", root / "99999999", process])
                return iterdir(path)

            with patch.object(platform_identity, "darwin", return_value=False), \
                    patch.object(Path, "read_text", read), \
                    patch.object(Path, "iterdir", directories):
                self.assertEqual(lifecycle._lock_holders(identity), [os.getpid()])

    def test_fdinfo_parser_keeps_only_matching_flock_owners(self) -> None:
        lock = {"device": os.makedev(8, 1), "inode": 123}
        lines = [
            "pos:\t0",
            "1: POSIX ADVISORY WRITE 99 08:01:123 0 EOF",
            "2: -> FLOCK ADVISORY WRITE 98 08:01:123 0 EOF",
            "lock:\t3: FLOCK ADVISORY WRITE 97 08:02:123 0 EOF",
            "lock:\t4: FLOCK ADVISORY WRITE 96 09:01:123 0 EOF",
            "lock:\t5: FLOCK ADVISORY WRITE 95 08:01:124 0 EOF",
            "lock:\t6: FLOCK ADVISORY WRITE 20 08:01:123 0 EOF",
            "lock:\t7: FLOCK ADVISORY READ 10 08:01:123 0 EOF",
            "lock:\t8: FLOCK ADVISORY READ 10 08:01:123 0 EOF",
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
