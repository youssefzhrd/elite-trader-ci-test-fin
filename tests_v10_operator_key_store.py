"""Tests for the Windows per-user DPAPI signing-key store."""
import os
import tempfile
import unittest
from pathlib import Path

from elite_trader_v10.operator_key_store import (
    WindowsDPAPIKeyStore, WindowsDPAPIKeyStoreError,
)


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


if __name__ == "__main__":
    unittest.main()
