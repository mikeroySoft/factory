"""Authenticated mutation results, isolated from agents and test descendants."""
from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import platform
import shutil
import stat
import struct
import sys
import tempfile
from pathlib import Path

ISOLATION_VERSION = 1


def cache_root() -> Path:
    return (Path.home() / ".cache/factory/mutation-resume").resolve()


def _socket_filter(root: Path) -> Path:
    """Keep outbound IP, but deny host UNIX execution brokers (including abstract sockets)."""
    architecture, number, pair = {
        "x86_64": (0xC000003E, 41, 53), "aarch64": (0xC00000B7, 198, 199),
    }[platform.machine()]
    # seccomp_data: arch at 4, syscall number at 0, first argument at 16.
    # Reject foreign/x32 ABIs so their alternate socket syscalls cannot bypass this.
    instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, architecture), (0x06, 0, 0, 0x80000000),
                    (0x20, 0, 0, 0), (0x35, 0, 1, 0x40000000),
                    (0x06, 0, 0, 0x50000 | errno.ENOSYS),
                    (0x15, 0, 1, 425), (0x06, 0, 0, 0x50000 | errno.EACCES),
                    (0x15, 0, 3, number),
                    (0x20, 0, 0, 16), (0x15, 0, 6, 1),
                    (0x06, 0, 0, 0x50000 | errno.EACCES),
                    (0x15, 0, 4, pair), (0x20, 0, 0, 24), (0x54, 0, 0, 0xF),
                    (0x15, 1, 0, 1), (0x06, 0, 0, 0x50000 | errno.EACCES),
                    (0x06, 0, 0, 0x7FFF0000)]
    # io_uring_setup (425 on both ABIs) must also be denied: IORING_OP_SOCKET
    # otherwise creates UNIX sockets without passing through the socket syscall.
    # Connected stream pairs are needed by asyncio; datagram pairs could reconnect
    # to a host broker without a new socket() call, so only stream pairs are allowed.
    data = b"".join(struct.pack("HBBI", *instruction) for instruction in instructions)
    path = root / "sandbox.bpf"
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
        stream.write(data)
    os.replace(stream.name, path)
    return path


def isolate(command: list[str], *, readonly: tuple[Path, ...] = ()) -> list[str]:
    """Hide the store from an agent/check and all its descendants, or fail closed."""
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True)
    if sys.platform == "linux":
        binary = shutil.which("bwrap", path=os.defpath)
        if binary is None:
            raise OSError("mutation checkpoint isolation requires bubblewrap (bwrap)")
        # Every ancestor is a mountpoint: renaming a parent cannot move the mask
        # away and expose a newly created, attacker-controlled store at its old path.
        ancestors = [arg for path in reversed(root.parents) if path != Path("/")
                     for arg in ("--bind", str(path), str(path))]
        mounts = [arg for path in readonly for arg in ("--ro-bind", str(path), str(path))]
        args = [binary, "--die-with-parent", "--unshare-user", "--unshare-pid",
                "--bind", "/", "/", *ancestors, "--dev", "/dev", "--proc", "/proc",
                "--tmpfs", str(root), *mounts, "--seccomp", "3", "--", *command]
        # Open before entering the sandbox; the filter then lives under the hidden store.
        return ["/bin/sh", "-c", 'exec 3<"$1"; shift; exec "$@"', "factory-isolate",
                str(_socket_filter(root)), *args]
    if sys.platform == "darwin":
        profile = ('(version 1)(allow default)(deny file-read* file-write* (subpath '
                   + json.dumps(str(root)) + '))')
        profile += "".join('(deny file-write* (literal ' + json.dumps(str(path)) + '))'
                           for path in root.parents if path != Path("/"))
        profile += "(deny network-outbound (remote unix-socket))(deny mach-lookup)(deny job-creation)"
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
