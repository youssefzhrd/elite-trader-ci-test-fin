"""Tests for the Windows per-user DPAPI signing-key store."""
import os
import tempfile
import unittest
from pathlib import Path

from elite_trader_v10.operator_key_store import (
    WindowsDPAPIKeyStore, WindowsDPAPIKeyStoreError,
)


# Must be module-level so Windows' spawn-based process pool can import it.
def _load_dpapi_key_in_worker(path: str) -> bytes:
    return WindowsDPAPIKeyStore(path).load_or_create()


class WindowsDPAPIKeyStoreTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows DPAPI is available only on Windows")
    def test_key_is_created_protected_and_reloaded_for_same_user(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operator-approval.dpapi"
            first = WindowsDPAPIKeyStore(path).load_or_create()
            second = WindowsDPAPIKeyStore(path).load_or_create()
            self.assertEqual(len(first), 32)
            self.assertEqual(first, second)
            self.assertNotEqual(path.read_bytes(), first)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI is available only on Windows")
    def test_tampered_protected_blob_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operator-approval.dpapi"
            WindowsDPAPIKeyStore(path).load_or_create()
            blob = bytearray(path.read_bytes())
            blob[-1] ^= 0x01
            path.write_bytes(blob)
            with self.assertRaises(WindowsDPAPIKeyStoreError):
                WindowsDPAPIKeyStore(path).load_or_create()

    @unittest.skipUnless(os.name != "nt", "This test requires a non-Windows host")
    def test_non_windows_platform_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(OSError, "only on Windows"):
                WindowsDPAPIKeyStore(Path(directory) / "operator-approval.dpapi")


    @unittest.skipUnless(os.name == "nt", "Windows DPAPI is available only on Windows")
    def test_concurrent_first_run_processes_share_one_key(self):
        from concurrent.futures import ProcessPoolExecutor

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "operator-approval.dpapi")
            # Separate processes exercise the on-disk lock, not merely the
            # per-instance or per-process Python synchronization primitives.
            with ProcessPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(_load_dpapi_key_in_worker, path) for _ in range(6)]
                keys = [future.result(timeout=30) for future in futures]
            self.assertEqual(len(keys), 6)
            self.assertTrue(all(len(key) == 32 for key in keys))
            self.assertTrue(all(key == keys[0] for key in keys[1:]))
            self.assertEqual(WindowsDPAPIKeyStore(path).load_or_create(), keys[0])


if __name__ == "__main__":
    unittest.main()
