"""Tests for the Windows per-user DPAPI signing-key store."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI is available only on Windows")
    def test_failed_atomic_replace_removes_temporary_protected_blob(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operator-approval.dpapi"
            store = WindowsDPAPIKeyStore(path)
            with (
                patch.object(WindowsDPAPIKeyStore, "_protect", return_value=b"protected"),
                patch("elite_trader_v10.operator_key_store.secrets.token_bytes", return_value=b"k" * 32),
                patch("elite_trader_v10.operator_key_store.os.replace", side_effect=OSError("simulated replace failure")),
            ):
                with self.assertRaisesRegex(OSError, "simulated replace failure"):
                    store.load_or_create()

            self.assertFalse(path.exists())
            self.assertEqual(
                list(path.parent.glob(path.name + ".*.tmp")),
                [],
                "failed replacement must not leave a temporary protected-key blob",
            )


    @unittest.skipUnless(os.name == "nt", "Windows reparse-point semantics are required")
    def test_lock_symlink_is_rejected_without_touching_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "operator-approval.dpapi"
            lock_path = root / "operator-approval.dpapi.lock"
            target = root / "attacker-controlled.lock"
            target.write_bytes(b"sentinel")
            try:
                lock_path.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"creating a Windows file symlink is unavailable: {exc}")

            store = WindowsDPAPIKeyStore(path)
            with self.assertRaises(WindowsDPAPIKeyStoreError):
                with store._exclusive_lock():
                    self.fail("a reparse-point lock must never be acquired")
            self.assertEqual(target.read_bytes(), b"sentinel")


    @unittest.skipUnless(os.name == "nt", "Windows reparse-point semantics are required")
    def test_key_symlink_is_rejected_without_reading_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "operator-approval.dpapi"
            target = root / "attacker-controlled.dpapi"
            target.write_bytes(b"sentinel")
            try:
                path.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"creating a Windows file symlink is unavailable: {exc}")

            with self.assertRaises(WindowsDPAPIKeyStoreError):
                WindowsDPAPIKeyStore._read_key_file_no_follow(path)
            self.assertEqual(target.read_bytes(), b"sentinel")

    @unittest.skipUnless(os.name == "nt", "Windows handle validation is required")
    def test_key_handle_reader_enforces_size_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oversized.dpapi"
            path.write_bytes(b"x" * 16_385)
            with self.assertRaisesRegex(WindowsDPAPIKeyStoreError, "invalid size"):
                WindowsDPAPIKeyStore._read_key_file_no_follow(path)


if __name__ == "__main__":
    unittest.main()
