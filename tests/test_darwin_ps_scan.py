"""Unsupported Darwin ABIs still attribute tagged, reparented descendants."""
import json
import os
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import darwin_observer, darwin_ps, lifecycle, platform_identity
from tests.test_darwin_ps import BOOT, START, TICKS


def procargs(context):
    return (struct.pack("<i", 2) + b"/usr/bin/python\0\0python\0-c\0"
            + lifecycle.CONTEXT_ENV.encode() + b"=" + json.dumps(context).encode() + b"\0")


class DarwinPsScanTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(platform_identity.sys, "platform", "darwin"))
        self.enterContext(patch.object(darwin_observer, "installed", return_value=None))
        self.enterContext(patch.object(darwin_observer.platform, "machine", return_value="arm64"))
        self.enterContext(patch.object(darwin_observer.platform, "mac_ver", return_value=("26.7.2", (), "")))
        self.enterContext(patch.object(platform_identity, "boot_id", return_value=BOOT))
        self.enterContext(patch.object(platform_identity, "host_id", return_value="host"))
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(patch.object(darwin_observer, "_resume", {}))
        self.enterContext(patch.object(darwin_observer, "_lib", side_effect=AssertionError("unmeasured ABI")))
        self.reply = subprocess.CompletedProcess([], 0, f"{START} 1 {os.getuid()} S\n", "")
        self.probe = self.enterContext(patch("subprocess.run", return_value=self.reply))

    def pair(self, path):
        dispatcher = lifecycle.Execution(path, "dispatcher", dispatcher=True)
        dispatcher.process = {**dispatcher.process, "pid": 424242}
        dispatcher.emit("enter")
        token = lifecycle._CURRENT.set(dispatcher)
        try:
            worker = lifecycle.Execution(path, "worker")
        finally:
            lifecycle._CURRENT.reset(token)
        worker.process = {**worker.process, "pid": 424243}
        worker.emit("enter")
        worker.emit("child_start", child_process={**worker.process, "pid": 424244})
        worker.emit("child_exit", child_process={**worker.process, "pid": 424244})
        return dispatcher, worker

    def observe(self, context):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            dispatcher, worker = self.pair(path)
            tag = context(dispatcher, worker)
            output = f"424245 {START} 1 {os.getuid()} S\n"
            def probe(argv, **kwargs):
                if "-axo" in argv:
                    return subprocess.CompletedProcess(argv, 0, output, "")
                if argv[-1] in {"424242", "424243"}:
                    return subprocess.CompletedProcess(argv, 1, "", "")
                return self.reply
            self.probe.side_effect = probe
            # Public sysctl context reads do not depend on proc_bsdinfo layout.
            with patch.object(darwin_observer, "_sysctl_lib", return_value=object(), create=True), \
                    patch.object(darwin_observer, "_argmax", return_value=4096), \
                    patch.object(darwin_observer, "_procargs", return_value=tag):
                return lifecycle.observe(path)

    def test_macos_26_7_2_tagged_grandchild_keeps_dead_ancestors_active(self):
        observed = self.observe(lambda dispatcher, worker: procargs({
            "schema_version": 1, "execution_ids": worker.execution_ids}))
        self.assertEqual({row["stage"]: row["state"] for row in observed},
                         {"dispatcher": "active", "worker": "active"})
        for row in observed:
            self.assertEqual([p["pid"] for p in row["evidence"]["descendants"]], [424245])
            self.assertEqual(row["evidence"]["descendants"][0]["start_ticks"], TICKS)

    def test_unrelated_or_unreadable_context_never_proves_activity(self):
        for blob in (None, b"truncated", procargs({"schema_version": 1, "execution_ids": ["unrelated"]})):
            with self.subTest(blob=blob):
                observed = self.observe(lambda dispatcher, worker, blob=blob: blob)
                self.assertEqual({row["state"] for row in observed}, {"unknown"})
                self.assertTrue(all(not row["evidence"]["descendants"] for row in observed))

    def test_unknown_abi_scan_probe_failure_is_incomplete_not_empty_success(self):
        self.probe.side_effect = PermissionError("ps unavailable")
        self.assertEqual(darwin_observer.scan(lifecycle.CONTEXT_ENV, {os.getuid()}, []),
                         ({}, {}, set(), False))

    def test_reused_pid_during_context_read_does_not_attribute_a_tag(self):
        original = darwin_ps.process
        def changed(pid, boot):
            return {**original(pid, boot), "start_ticks": TICKS + 1}
        with patch.object(darwin_ps, "process", side_effect=changed):
            observed = self.observe(lambda dispatcher, worker: procargs({
                "schema_version": 1, "execution_ids": worker.execution_ids}))
        self.assertEqual({row["state"] for row in observed}, {"unknown"})
        self.assertTrue(all(not row["evidence"]["descendants"] for row in observed))

    def test_missing_boot_or_invalid_uid_does_not_spawn(self):
        for uids, boot in (({os.getuid()}, None), ({True, -1, "501"}, BOOT)):
            with self.subTest(uids=uids, boot=boot), \
                    patch.object(platform_identity, "boot_id", return_value=boot):
                self.assertEqual(darwin_observer.scan(lifecycle.CONTEXT_ENV, uids),
                                 ({}, {}, set(), False))
        self.probe.assert_not_called()

    def test_failed_table_or_sysctl_probe_cannot_claim_complete_scan(self):
        for reply in (
            subprocess.CompletedProcess([], 1, "", ""),
            subprocess.CompletedProcess([], 0, "", "warning"),
        ):
            with self.subTest(reply=reply):
                self.probe.return_value = reply
                self.assertEqual(darwin_observer.scan(lifecycle.CONTEXT_ENV, {os.getuid()}),
                                 ({}, {}, set(), False))
        self.probe.return_value = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(darwin_observer, "_sysctl_lib", return_value=object()), \
                patch.object(darwin_observer, "_argmax", return_value=None):
            self.assertEqual(darwin_observer.scan(lifecycle.CONTEXT_ENV, {os.getuid()}),
                             ({}, {}, set(), False))

    def test_unmeasured_context_parser_rejects_argv_and_duplicate_tags(self):
        tag = {"schema_version": 1, "execution_ids": ["worker"]}
        prefix = lifecycle.CONTEXT_ENV.encode() + b"="
        payload = prefix + json.dumps(tag).encode() + b"\0"
        for body in (
            struct.pack("<i", 1) + b"/python\0\0" + payload + b"HOME=/tmp\0",
            procargs(tag) + payload,
            procargs({"schema_version": 1, "execution_ids": [42]}),
            procargs(tag)[:-1],
        ):
            with self.subTest(body=body):
                kind, context = darwin_observer.classify_procargs(
                    body, capacity=4096, context_env=lifecycle.CONTEXT_ENV, aligned=False)
                self.assertNotEqual(kind, "tagged")
                self.assertIsNone(context)

    def scan_table(self, output, *, status=0, tagged=True):
        def probe(argv, **kwargs):
            if "-axo" in argv:
                return subprocess.CompletedProcess(argv, status, output, "")
            row = next(line.split(maxsplit=1)[1] for line in output.splitlines()
                       if line.split()[0] == argv[-1])
            return subprocess.CompletedProcess(argv, 0, row, "")
        self.probe.side_effect = probe
        blob = procargs({"schema_version": 1, "execution_ids": ["worker"]})
        if not tagged:
            blob = blob.replace(lifecycle.CONTEXT_ENV.encode(), b"OTHER")
        with patch.object(darwin_observer, "_sysctl_lib", return_value=object()), \
                patch.object(darwin_observer, "_argmax", return_value=4096), \
                patch.object(darwin_observer, "_procargs", return_value=blob):
            return darwin_observer.scan(lifecycle.CONTEXT_ENV, {0})

    def test_scan_accepts_epoch_root_and_zero_parent(self):
        processes, contexts, unknown, complete = self.scan_table(
            "42 Thu Jan  1 00:00:00 1970 0 0 S\n")
        self.assertEqual(processes, {42: {
            "pid": 42, "boot_id": BOOT, "start_ticks": 0, "pid_namespace": "darwin",
            "ppid": 0, "uid": 0, "state": "S"}})
        self.assertEqual(contexts, {42: {"schema_version": 1, "execution_ids": ["worker"]}})
        self.assertEqual(unknown, set())
        self.assertTrue(complete)

    def test_malformed_table_rows_preserve_later_positive_evidence_but_not_completeness(self):
        valid = f"42 {START} 1 0 S\n"
        for invalid in (
            f"0 {START} 1 0 S\n",
            f"41 {START} -1 0 S\n",
            f"41 {START} 1 -1 S\n",
            "41 Wed Dec 31 23:59:59 1969 1 0 S\n",
            f"41 {START} 1 0 ?\n",
            f"41 {START} 1 0 S extra\n",
            f"41 {START} 1 0\n",
        ):
            with self.subTest(row=invalid):
                processes, contexts, unknown, complete = self.scan_table(invalid + valid, tagged=False)
                self.assertEqual(set(processes), {42})
                self.assertEqual(contexts, {})
                self.assertEqual(unknown, set())
                self.assertFalse(complete)

    def test_scan_identity_limit_preserves_positive_but_partial_evidence(self):
        with patch.object(darwin_observer, "SCAN_IDENTITY_LIMIT", 1):
            processes, contexts, _, complete = self.scan_table(
                f"42 {START} 1 0 S\n43 {START} 1 0 S\n")
        self.assertEqual(set(processes), {42})
        self.assertEqual(set(contexts), {42})
        self.assertFalse(complete)

    def test_scan_deadline_expires_during_table_or_context_reads(self):
        for ticks, retained in (
            ([100, 103], set()),
            ([100, 100, 100, 103], {42, 43}),
        ):
            with self.subTest(ticks=ticks), \
                    patch.object(darwin_ps.time, "monotonic", side_effect=ticks):
                processes, contexts, unknown, complete = self.scan_table(
                    f"42 {START} 1 0 S\n43 {START} 1 0 S\n")
                self.assertEqual(set(processes), retained)
                self.assertEqual(contexts, {})
                self.assertEqual(unknown, set())
                self.assertFalse(complete)

    def test_scan_context_budget_continues_to_previously_unread_process(self):
        with patch.object(darwin_observer, "SCAN_CONTEXT_LIMIT", 1), \
                patch.object(darwin_observer, "SCAN_CONTINUATION_RESERVE", 0):
            first = self.scan_table(f"42 {START} 1 0 S\n43 {START} 1 0 S\n")
            second = self.scan_table(f"42 {START} 1 0 S\n43 {START} 1 0 S\n")
        self.assertEqual(set(first[1]), {43})
        self.assertEqual(set(second[1]), {42})
        self.assertFalse(first[3])
        self.assertFalse(second[3])

    def test_signal_killed_table_probe_cannot_supply_positive_evidence(self):
        self.assertEqual(self.scan_table(f"42 {START} 1 0 S\n", status=-9),
                         ({}, {}, set(), False))

    def test_zombie_or_changed_parent_or_uid_cannot_revalidate_tagged_descendant(self):
        original = darwin_ps.process
        for changed in ({"state": "Z"}, {"ppid": 2}, {"uid": 1}):
            with self.subTest(changed=changed), \
                    patch.object(darwin_ps, "process", side_effect=lambda pid, boot, changed=changed: {
                        **original(pid, boot), **changed}):
                processes, contexts, _, complete = self.scan_table(f"42 {START} 1 0 S\n")
                self.assertEqual(processes, {})
                self.assertEqual(contexts, {})
                self.assertFalse(complete)

    def test_scan_limit_above_small_integer_cache_still_bounds_evidence(self):
        output = "".join(f"{pid} {START} 1 0 S\n" for pid in range(1, 4098))
        with patch.object(darwin_observer, "SCAN_IDENTITY_LIMIT", 4096):
            processes, contexts, unknown, complete = self.scan_table(output, tagged=False)
        self.assertEqual(set(processes), set(range(1, 4097)))
        self.assertEqual(contexts, {})
        self.assertEqual(unknown, set())
        self.assertFalse(complete)
