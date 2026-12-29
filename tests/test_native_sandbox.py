"""The native worker's sandbox, exercised with the real mechanism on real git repositories."""

import os
import pwd
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import native_sandbox

CONNECT = (
    "python3 -c 'import socket, sys\n"
    "try: socket.create_connection((\"127.0.0.1\", int(sys.argv[1])), 5)\n"
    "except OSError as exc: sys.exit(f\"blocked: {exc}\")' "
)


class Repositories(unittest.TestCase):
    """A plain clone, a linked worktree of it, and an unrelated sibling directory."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.clone, self.linked, self.other = root / "clone", root / "linked", root / "other"
        self.clone.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.clone / "tracked.txt").write_text("original\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-q", "-m", "initial")
        self.git("worktree", "add", "-q", "-b", "linked", str(self.linked))
        self.other.mkdir()
        (self.other / "secret.txt").write_text("other-worktree-secret\n")

    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.run(["git", *args], cwd=self.clone, env=env, check=True,
                              capture_output=True, text=True, timeout=30).stdout

    def git_state(self) -> dict[str, bytes]:
        git_dir = self.clone / ".git"
        return {str(path.relative_to(git_dir)): path.read_bytes()
                for path in sorted(git_dir.rglob("*")) if path.is_file()}


class SandboxTest(Repositories):
    def setUp(self) -> None:
        super().setUp()
        try:
            native_sandbox.argv(self.clone)
        except native_sandbox.Unavailable as exc:
            self.skipTest(str(exc))

    def run_in(self, worktree: Path, command: str) -> subprocess.CompletedProcess:
        # cwd is deliberately elsewhere: the prefix itself must enter the worktree.
        return subprocess.run(
            native_sandbox.argv(worktree) + ["/bin/sh", "-c", command], cwd="/", check=False,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )

    def each_layout(self, check) -> None:
        for worktree in (self.clone, self.linked):
            with self.subTest(layout=worktree.name):
                check(worktree)

    def test_worktree_is_writable_and_git_is_read_only(self) -> None:
        def check(worktree: Path) -> None:
            before = self.git_state()
            done = self.run_in(worktree, "pwd && echo change >> tracked.txt && echo new > new.txt")
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, f"{worktree}\n", ""))
            self.assertEqual((worktree / "tracked.txt").read_text(), "original\nchange\n")
            self.assertEqual((worktree / "new.txt").read_text(), "new\n")
            for command, expected in (
                ("git status --porcelain", " M tracked.txt\n?? new.txt\n"),
                ("git log --format=%s", "initial\n"),
                ("git diff", "+change\n"),
            ):
                done = self.run_in(worktree, command)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                self.assertTrue(done.stdout.endswith(expected), done.stdout)
            for command in (
                "git commit -q -a -m sandboxed",
                "git stash",
                "git checkout -q -b escaped",
                "git reset -q --hard HEAD",
                'echo poke > "$(git rev-parse --absolute-git-dir)/poke"',
                'echo poke > "$(git rev-parse --git-common-dir)/poke"',
                "rm -rf .git",
                "mv .git moved-git",
                'ln "$(git rev-parse --absolute-git-dir)/HEAD" hard && echo poke >> hard',
            ):
                done = self.run_in(worktree, command)
                self.assertNotEqual(done.returncode, 0, command)
                self.assertEqual(self.git_state(), before, command)
                self.assertEqual((worktree / "tracked.txt").read_text(), "original\nchange\n")
                self.assertTrue((worktree / ".git").exists(), command)
                self.assertFalse((worktree / "moved-git").exists(), command)

        self.each_layout(check)

    def test_shared_clone_reads_its_borrowed_objects(self) -> None:
        # Factory's replays work in `git clone --shared` checkouts.
        shared = self.clone.parent / "shared"
        self.git("clone", "-q", "--shared", str(self.clone), str(shared))
        done = self.run_in(shared, "git log --format=%s && git status --porcelain")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "initial\n", ""))
        before = self.git_state()
        done = self.run_in(shared, f"echo poke > {self.clone}/.git/objects/poke")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.git_state(), before)

    def test_loopback_connection_fails(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(5)
            command = CONNECT + str(listener.getsockname()[1])
            subprocess.run(command, shell=True, check=True, timeout=30)
            listener.accept()[0].close()  # The same command reaches the listener unsandboxed.
            listener.setblocking(False)

            def check(worktree: Path) -> None:
                done = self.run_in(worktree, command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("blocked: ", done.stderr)
                with self.assertRaises(BlockingIOError):
                    listener.accept()

            self.each_layout(check)

    def test_outside_processes_cannot_be_signalled(self) -> None:
        with subprocess.Popen(["sleep", "60"]) as outside:
            try:
                def check(worktree: Path) -> None:
                    done = self.run_in(worktree, f"sleep 60 & kill $! && kill -9 {outside.pid}")
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIsNone(outside.poll())

                self.each_layout(check)
            finally:
                outside.kill()

    def test_files_outside_the_worktree_are_neither_readable_nor_writable(self) -> None:
        home_secret = Path.home() / "native-sandbox-secret.txt"
        home_secret.write_text("home-secret\n")
        self.addCleanup(home_secret.unlink)
        # The linked worktree needs the clone's git directory, never the clone's files.
        outside = (self.other / "secret.txt", home_secret, self.clone / "tracked.txt")

        def check(worktree: Path) -> None:
            for path in outside[:3 if worktree == self.linked else 2]:
                before = path.read_bytes()
                done = self.run_in(worktree, f'cat "{path}"')
                self.assertNotEqual(done.returncode, 0, path)
                self.assertEqual(done.stdout, "", path)
                # bwrap may accept the write into its private root; the host must not see it.
                self.run_in(worktree, f'echo poke >> "{path}"; echo poke > "{path.parent}/made"')
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse((path.parent / "made").exists())
            # The real home shows at most the directories that lead to the worktree.
            done = self.run_in(worktree, f'ls -A "{pwd.getpwuid(os.getuid()).pw_dir}"')
            self.assertLessEqual(set(done.stdout.split()), set(worktree.parts))

        self.each_layout(check)

    def test_environment_is_clean_with_private_home_and_temp(self) -> None:
        leaked = {"FACTORY_FAKE_TOKEN": "ghp_marker", "SSH_AUTH_SOCK": "/tmp/marker.sock"}
        with patch.dict(os.environ, leaked), tempfile.NamedTemporaryFile() as shared:

            def check(worktree: Path) -> None:
                done = self.run_in(worktree, "env")
                self.assertEqual(done.returncode, 0, done.stderr)
                inside = dict(line.split("=", 1) for line in done.stdout.splitlines())
                self.assertLessEqual(
                    set(inside) - {"PWD", "OLDPWD", "SHLVL", "_"},
                    {"PATH", "HOME", "LANG", "TMPDIR"},
                )
                self.assertEqual(inside["LANG"], "C.UTF-8")
                self.assertNotIn(inside["HOME"], (str(Path.home()), os.environ["HOME"]))
                done = self.run_in(worktree, (
                    'test -z "$(ls -A "$HOME")" || exit 1; for dir in "$HOME" "${TMPDIR:-/tmp}";'
                    ' do echo kept > "$dir/file" && cat "$dir/file" || exit 1; done;'
                    f' ls -A "${{TMPDIR:-/tmp}}"; ! cat "{shared.name}"'
                ))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith("kept\nkept\n"), done.stdout)
                self.assertNotIn(Path(shared.name).name, done.stdout)

            self.each_layout(check)


class UnavailableTest(Repositories):
    def test_missing_mechanism_raises_unavailable(self) -> None:
        missing = str(self.other / "missing")
        with patch.multiple(native_sandbox, BWRAP=missing, SANDBOX_EXEC=missing), \
                self.assertRaises(native_sandbox.Unavailable) as raised:
            native_sandbox.argv(self.clone)
        self.assertIn("missing", str(raised.exception))
        self.assertNotIn("\n", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
