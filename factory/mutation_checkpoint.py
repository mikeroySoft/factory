"""Authenticated mutation results; untrusted descendants see no host checkpoint store.

The host key is created before launching agents/tests, never copied into their trees
or environments. OS isolation, not same-user file modes, protects it from those
processes. Deleting the key invalidates old results; unsigned caches are never proof.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path


def cache_root() -> Path:
    return (Path.home() / ".cache/factory/mutation-resume").resolve()


def isolate(command: list[str], *, readonly: tuple[Path, ...] = ()) -> list[str]:
    """Hide the store from an agent/check and all its descendants, or fail closed."""
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True)
    if sys.platform == "linux":
        binary = shutil.which("bwrap", path=os.defpath)
        if binary is None:
            raise OSError("mutation checkpoint isolation requires bubblewrap (bwrap)")
        # A private procfs also prevents /proc/<host-pid>/{root,fd,mem} bypasses.
        mounts = [arg for path in readonly for arg in ("--ro-bind", str(path), str(path))]
        return [binary, "--die-with-parent", "--unshare-user", "--unshare-pid",
                "--bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", str(root),
                *mounts, "--", *command]
    if sys.platform == "darwin":
        profile = ('(version 1)(allow default)(deny file-read* file-write* (subpath '
                   + json.dumps(str(root)) + '))')
        profile += "".join('(deny file-write* (subpath ' + json.dumps(str(path)) + '))'
                           for path in readonly)
        return ["/usr/bin/sandbox-exec", "-p", profile, *command]
    raise OSError(f"mutation checkpoint isolation unsupported on {sys.platform}")


class Checkpoint:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        path = directory.parent / "key"
        # Atomic creation before any untrusted process starts; concurrent gates share it.
        candidate = os.urandom(32)
        with tempfile.NamedTemporaryFile(dir=directory.parent) as stream:
            stream.write(candidate)
            stream.flush()
            try:
                os.link(stream.name, path)
            except FileExistsError:
                pass
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("mutation checkpoint key is not a regular file")
            self.key = os.read(fd, 33)
        finally:
            os.close(fd)
        if len(self.key) != 32:
            raise ValueError("invalid mutation checkpoint key")

    def _mac(self, index: int, result: dict) -> str:
        payload = json.dumps(["mutation-checkpoint-v1", self.directory.name, index, result],
                             sort_keys=True, separators=(",", ":")).encode()
        return hmac.new(self.key, payload, hashlib.sha256).hexdigest()

    def read(self, index: int) -> dict:
        record = json.loads((self.directory / f"{index}.json").read_text())
        if not hmac.compare_digest(record["mac"], self._mac(index, record["result"])):
            raise ValueError("unauthenticated mutation checkpoint")
        return record["result"]

    def write(self, index: int, result: dict) -> None:
        with tempfile.NamedTemporaryFile(mode="w", dir=self.directory, delete=False) as stream:
            json.dump({"result": result, "mac": self._mac(index, result)}, stream)
        os.replace(stream.name, self.directory / f"{index}.json")
