import unittest
from unittest.mock import patch

from scripts import mutation


class MutationResourcesTest(unittest.TestCase):
    def sizing(self, cores, copies, mutants=100, cap=None):
        with patch.object(mutation, "usable_cores", return_value=(cores, "injected cores")), \
                patch.object(mutation, "available_memory", return_value=(
                    None if copies is None else copies * 4 * 1024**3, "injected memory")), \
                patch.dict(mutation.os.environ, {} if cap is None else {
                    "FACTORY_MUTATION_MAX_WORKERS": cap}, clear=True):
            return mutation.worker_count(mutants)

    def test_memory_limits_twenty_cores_to_six_copies(self):
        workers, detail = self.sizing(20, 6)
        self.assertEqual(workers, 6)
        self.assertIn("memory", detail)
        self.assertIn("bound: memory", detail)

    def test_ample_memory_preserves_thirty_two_cores(self):
        workers, detail = self.sizing(32, 64)
        self.assertEqual(workers, 32)
        self.assertIn("bound: cores", detail)

    def test_cap_mutants_floor_and_invalid_cap(self):
        for cores, copies, mutants, cap, expected in [
            (20, 6, 100, "3", 3), (20, 6, 2, None, 2),
            (20, 0, 100, None, 1), (20, 6, 100, "0", 1),
            (20, 6, 100, "bad", 6), (20, 6, 100, "", 6),
            (20, 6, 0, None, 1), (20, None, 100, None, 20),
        ]:
            with self.subTest(cores=cores, copies=copies, mutants=mutants, cap=cap):
                self.assertEqual(self.sizing(cores, copies, mutants, cap)[0], expected)

    def test_linux_memory_uses_available_not_free(self):
        with patch.object(mutation.sys, "platform", "linux"), \
                patch.object(mutation.Path, "read_text", return_value=(
                    "MemFree: 1 kB\nMemAvailable: 25165824 kB\n")):
            self.assertEqual(mutation.available_memory()[0], 24 * 1024**3)

    def test_darwin_available_pages_exclude_compressed_and_wired(self):
        output = ('Mach Virtual Memory Statistics: (page size of 16384 bytes)\n'
                  'Pages free: 10.\nPages inactive: 20.\nPages speculative: 3.\n'
                  'Pages wired down: 99.\nPages occupied by compressor: 99.\n')
        with patch.object(mutation.sys, "platform", "darwin"), \
                patch.object(mutation.subprocess, "check_output", return_value=output):
            self.assertEqual(mutation.available_memory()[0], 33 * 16384)

    def test_unreadable_memory_reports_fallback(self):
        with patch.object(mutation.sys, "platform", "linux"), \
                patch.object(mutation.Path, "read_text", side_effect=OSError("unreadable")):
            value, detail = mutation.available_memory()
        self.assertIsNone(value)
        self.assertIn("fallback", detail)
