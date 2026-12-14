"""Authenticated mutation results, isolated from agents and test descendants."""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
import hmac
import json
import os
import platform
import resource
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

ISOLATION_VERSION = 1
ISOLATED_ENV = "FACTORY_MUTATION_ISOLATED"


def cache_root() -> Path:
    return (Path.home() / ".cache/factory/mutation-resume").resolve()


def already_isolated() -> bool:
    """Nested tools inherit the primary boundary; Landlock forbids further mounts."""
    if sys.platform != "linux":
        return False
    namespace, _, store = os.environ.get(ISOLATED_ENV, "").partition(":")
    return (namespace == str(os.stat("/proc/self/ns/pid").st_ino)
            and bool(store) and Path(store).is_mount())


def require_executable(command: list[str], cwd: Path | None = None,
                       env: dict[str, str] | None = None) -> None:
    executable = command[0]
    if os.sep in executable and not os.path.isabs(executable):
        executable = str((cwd or Path.cwd()) / executable)
    if shutil.which(executable, path=(env or os.environ).get("PATH")) is None:
        raise FileNotFoundError(2, os.strerror(2), command[0])


def isolate(command: list[str], *, readonly: tuple[Path, ...] = (),
            validate: bool = False, cwd: Path | None = None,
            env: dict[str, str] | None = None) -> list[str]:
    """Hide the store and host execution brokers, preserving private local IPC."""
    if sys.platform not in ("linux", "darwin"):
        raise OSError(f"mutation checkpoint isolation unsupported on {sys.platform}")
    if sys.platform == "linux" and platform.machine() not in ("x86_64", "aarch64"):
        raise OSError(f"mutation checkpoint isolation unsupported on {platform.machine()}")
    if validate:
        require_executable(command, cwd, env)
    return [sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--sandbox",
            json.dumps([str(path) for path in readonly]), str(cache_root()), *command]


def _landlock(scratch: Path) -> None:
    """ABI 9 pathname UNIX restrictions plus scoped abstract sockets, inherited by exec.

    Unlike filtering socket(), this allows multiprocessing and private UNIX servers.
    Kernel mediation also covers io_uring connections; it cannot bypass this domain.
    """
    libc = ctypes.CDLL(None, use_errno=True)

    def syscall(number, *args):
        result = libc.syscall(number, *args)
        if result < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return result

    if syscall(444, None, 0, 1) < 9:  # landlock_create_ruleset(..., VERSION)
        raise OSError("mutation checkpoint isolation requires Landlock ABI 9")
    refer, resolve_unix = 1 << 13, 1 << 16
    attributes = ctypes.create_string_buffer(struct.pack("QQQ", refer | resolve_unix, 0, 1))
    ruleset = syscall(444, ctypes.byref(attributes), 24, 0)
    try:
        # Handling any filesystem right implicitly denies cross-directory rename;
        # grant REFER globally so unrelated filesystem behavior remains unchanged.
        for path, rights in ((Path("/"), refer), (scratch, refer | resolve_unix)):
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = ctypes.create_string_buffer(struct.pack("=Qi", rights, fd))
                syscall(445, ruleset, 1, ctypes.byref(rule), 0)
            finally:
                os.close(fd)
        if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        syscall(446, ruleset, 0)  # landlock_restrict_self
    finally:
        os.close(ruleset)


def _sandbox(command: list[str], readonly: tuple[Path, ...], root: Path) -> int:
    # This only reuses an inherited boundary, not evidence supplied by the command.
    # Its mount namespace and original host-store mask must still be present.
    if already_isolated():
        return subprocess.run(command, check=False).returncode
    root.mkdir(parents=True, exist_ok=True)
    # A fresh private socket hierarchy permits normal test IPC but contains no
    # host broker. The supervisor removes the empty host mountpoint after exit.
    with tempfile.TemporaryDirectory(prefix="factory-runner-private-ipc-") as directory, ExitStack() as cleanup:
        scratch = Path(directory).resolve()
        descriptor = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
        cleanup.callback(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if sys.platform == "linux":
            binary = shutil.which("bwrap", path=os.defpath)
            if binary is None:
                raise OSError("mutation checkpoint isolation requires bubblewrap (bwrap)")
            ancestors = [arg for path in reversed(root.parents) if path != Path("/")
                         for arg in ("--bind", str(path), str(path))]
            mounts = [arg for path in readonly for arg in ("--ro-bind", str(path), str(path))]
            args = [binary, "--die-with-parent", "--unshare-user", "--unshare-pid",
                    "--bind", "/", "/", *ancestors, "--dev-bind", "/dev", "/dev",
                    "--proc", "/proc", "--tmpfs", str(root), "--tmpfs", str(scratch), *mounts,
                    "--setenv", "TMPDIR", str(scratch), "--setenv", "TMP", str(scratch),
                    "--setenv", "TEMP", str(scratch),
                    "--", sys.executable, "-I", "-S", str(Path(__file__).resolve()),
                    "--landlock", str(scratch), str(root), *command]
        else:
            profile = ('(version 1)(allow default)(deny file-read* file-write* (subpath '
                       + json.dumps(str(root)) + '))')
            profile += "".join('(deny file-write* (literal ' + json.dumps(str(path)) + '))'
                               for path in root.parents if path != Path("/"))
            profile += "(deny network-outbound (remote unix-socket))(deny mach-lookup)(deny job-creation)"
            profile += '(allow network-outbound (subpath ' + json.dumps(str(scratch)) + '))'
            for service in ("com.apple.dnssd.service", "com.apple.system.opendirectoryd.libinfo",
                            "com.apple.trustd", "com.apple.trustd.agent",
                            "com.apple.SecurityServer", "com.apple.securityd"):
                profile += '(allow mach-lookup (global-name ' + json.dumps(service) + '))'
            profile += "".join('(deny file-write* (subpath ' + json.dumps(str(path)) + '))'
                               for path in readonly)
            args = ["/usr/bin/sandbox-exec", "-p", profile, *command]
        environment = dict(os.environ, TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch))
        return subprocess.run(args, env=environment, check=False).returncode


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


if __name__ == "__main__":
    if sys.argv[1] == "--landlock":
        _landlock(Path(sys.argv[2]))
        os.environ[ISOLATED_ENV] = f"{os.stat('/proc/self/ns/pid').st_ino}:{sys.argv[3]}"
        code = subprocess.run(sys.argv[4:], check=False).returncode
        # bwrap otherwise folds SIGSEGV into ordinary exit 139 (a false kill).
        # 137 is already an incomplete process result in the mutation protocol.
        raise SystemExit(137 if code < 0 else code)
    code = _sandbox(sys.argv[4:], tuple(Path(p) for p in json.loads(sys.argv[2])), Path(sys.argv[3]))
    if code < 0 or code in (137, 143):
        sig = -code if code < 0 else code - 128
        if sig not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(sig, signal.SIG_DFL)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # no duplicate supervisor core
        os.kill(os.getpid(), sig)
    raise SystemExit(code)
