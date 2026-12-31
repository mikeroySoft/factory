"""Git transport regressions for bug-ticket test discovery and protection."""

import os
import subprocess
import unittest
from unittest import mock

from factory import gate
from tests.test_bug_gate import run_gate
from tests.test_swift_bug_gate import PACKAGE, git, repository, snapshot


class BatchBugGateTests(unittest.TestCase):
    def test_binary_timeout_preserves_output_and_reports_timeout_on_stderr(self):
        cmd = ["git", "cat-file", "--batch"]
        child = mock.Mock(pid=123)
        child.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd, 1),
            (b"\xffstdout", b"\xfestderr"),
        ]
        with (
            mock.patch.object(gate.subprocess, "Popen", return_value=child),
            mock.patch.object(gate.os, "killpg") as kill,
        ):
            result = gate.timed(cmd, binary=True, input_data=b"object\n", timeout=1)

        self.assertEqual(result.returncode, 124)
        self.assertEqual(result.stdout, b"\xffstdout")
        self.assertEqual(result.stderr, b"\xfestderr\ncheck timed out after 1s")
        self.assertEqual(child.communicate.call_args_list, [
            mock.call(b"object\n", timeout=1), mock.call(),
        ])
        kill.assert_called_once_with(child.pid, gate.signal.SIGKILL)

    def test_discovery_and_protection_use_bounded_git_calls(self):
        for suffix, source in (
            ("py", "def test_kept():\n    assert True\n"),
            ("rs", "#[test]\nfn test_kept() {}\n"),
            ("swift", "@Test func test_kept() {}\n"),
        ):
            with self.subTest(language=suffix), repository() as (repo, _):
                counts = []
                directory = repo / PACKAGE if suffix == "swift" else repo
                for size in (1, 40):
                    for i in range(size):
                        (directory / f"test_{i}.{suffix}").write_text(source)
                    snapshot(repo, "tests")
                    base = git(repo, "rev-parse", "HEAD")
                    for i in range(size):
                        path = directory / f"test_{i}.{suffix}"
                        path.write_text(path.read_text().replace("test_kept", "test_changed"))
                    snapshot(repo, "change tests")
                    with mock.patch.object(gate, "timed", wraps=gate.timed) as timed:
                        found, error = gate._tests_at(base)
                        self.assertEqual(error, "")
                        self.assertEqual(len(found), size)
                        passed, detail = gate.check_existing_tests(base)
                        self.assertFalse(passed)
                        self.assertIn("test_0", detail)
                        counts.append(timed.call_count)
                self.assertEqual(counts[0], counts[1])
                self.assertLessEqual(counts[1], 10)

    def test_byte_framing_and_text_normalization_match_git_show(self):
        with repository() as (repo, _):
            names = ["test_é\n\r\t.py", "test_empty.py", "test_link.py"]
            source = b"# \xc3\xa9 and \xff\r\ndef test_ok():\r    assert True\r\n"
            for name, data in zip(names[:2], (source, b"")):
                (repo / name).write_bytes(data)
            (repo / names[2]).symlink_to("def test_link():\r    assert True")
            snapshot(repo, "unusual blobs")
            expected = {}
            for name in names:
                blob = gate.timed(["git", "show", f"HEAD:{name}"])
                self.assertEqual(blob.returncode, 0)
                expected.update(gate._python_tests(name, blob.stdout))
            self.assertEqual(len(expected), 2)
            self.assertEqual(gate._tests_at("HEAD"), (expected, ""))

    def test_non_utf8_index_path_is_not_dropped(self):
        with repository() as (repo, _):
            (repo / "test_source.py").write_text("def test_kept():\n    assert True\n")
            oid = git(repo, "hash-object", "-w", "test_source.py")
            raw_name = b"test_\xff.py"
            subprocess.run(
                ["git", "update-index", "-z", "--index-info"], check=True,
                input=b"100644 " + oid.encode() + b"\t" + raw_name + b"\0",
            )
            git(repo, "commit", "-qm", "index-only filename")
            found, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual([record["path"] for record in found.values()], [os.fsdecode(raw_name)])
            base = git(repo, "rev-parse", "HEAD")
            git(repo, "update-index", "--force-remove", os.fsdecode(raw_name))
            git(repo, "commit", "-qm", "delete existing test")
            code, report = run_gate(repo, "--bug", "--base", base, "--no-repro-test", "fixture")
            self.assertEqual(code, 1)
            self.assertIn("protected-tests: FAIL", report)
            self.assertIn(r"test_\udcff.py", report)

    def test_present_gitlinks_still_use_git_show_content(self):
        with repository() as (repo, _):
            for i in range(2):
                git(repo, "commit", "--allow-empty", "-qm", f"import Testing {i}")
                oid = git(repo, "rev-parse", "HEAD")
                git(repo, "update-index", "--add", "--cacheinfo", f"160000,{oid},Test{i}.swift")
                git(repo, "commit", "-qm", "gitlink")
            base = git(repo, "rev-parse", "HEAD")
            git(repo, "update-index", "--force-remove", "Test0.swift", "Test1.swift")
            git(repo, "commit", "-qm", "remove gitlinks")
            passed, detail = gate._check_swift_existing_tests(base, frozenset())
            self.assertFalse(passed)
            for i in range(2):
                self.assertIn(f"Test{i}.swift: existing Swift test files are immutable", detail)

    def test_missing_submodule_object_fails_closed(self):
        with repository() as (repo, _):
            git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},test_link.py")
            git(repo, "commit", "-qm", "gitlink whose object is not in the superproject")
            found, error = gate._tests_at("HEAD")
            self.assertEqual(found, {})
            self.assertIn("test_link.py", error)

    def test_malformed_batch_never_returns_partial_discovery(self):
        with repository() as (repo, _):
            for name in ("test_first.py", "test_second.py"):
                (repo / name).write_text(f"def {name[:-3]}():\n    assert True\n")
            snapshot(repo, "tests")
            timed = gate.timed
            for damage in (
                lambda data: data[:-1],
                lambda data: data + b"extra",
                lambda data: data.replace(b" blob ", b" tree ", 1),
                lambda data: data.replace(b" blob ", b" blob +", 1),
                lambda data: b"0" + data,
                lambda data: data.split(b" ", 1)[0] + b" missing\n",
            ):
                def corrupted(command, damage=damage, **kwargs):
                    result = timed(command, **kwargs)
                    if command[1] == "cat-file":
                        return subprocess.CompletedProcess(command, 0, damage(result.stdout), b"")
                    return result

                with mock.patch.object(gate, "timed", side_effect=corrupted):
                    found, error = gate._tests_at("HEAD")
                    self.assertEqual(found, {})
                    self.assertIn("cat-file", error)

    def test_missing_blob_fails_discovery_and_protection(self):
        with repository() as (repo, _):
            path = f"{PACKAGE}/OutsideTests.swift"
            (repo / path).write_text("@Test func uniqueMissingBlob() {}\n")
            snapshot(repo, "original Swift test")
            base = git(repo, "rev-parse", "HEAD")
            oid = git(repo, "rev-parse", f"HEAD:{path}")
            (repo / path).write_text("@Test func changedTest() {}\n")
            snapshot(repo, "changed Swift test")
            (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
            found, error = gate._tests_at(base)
            self.assertEqual(found, {})
            self.assertIn(f"{path}: git cat-file object {oid} is missing", error)
            self.assertEqual(gate._check_swift_existing_tests(base, frozenset()), (False, error))

    def test_unqualified_id_does_not_list_packages(self):
        with mock.patch.object(gate, "timed") as timed:
            self.assertEqual(gate._names_swift_package("test_name", "base"), (False, ""))
            timed.assert_not_called()
