"""A changing global /proc/locks traversal must not hide a stable FLOCK."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import lifecycle, platform_identity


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
