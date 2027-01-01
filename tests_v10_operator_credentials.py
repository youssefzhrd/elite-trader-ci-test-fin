"""Tests for the HMAC-authenticated local operator credential record."""
import json
import tempfile
import unittest
from pathlib import Path

from elite_trader_v10.operator_credentials import (
    OperatorCredentialStore, OperatorCredentialStoreError,
)


class OperatorCredentialStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "operator-credentials.json"
        self.key = b"credential-integrity-test-key-material-" * 2
        self.store = OperatorCredentialStore(self.path, self.key)
        self.now = 1_800_000_000_000

    def tearDown(self):
        self.temp.cleanup()

    def _initialize(self):
        self.store.initialize(
            "Operator", "correct horse battery staple", "local-operator-1",
            now_ms=self.now,
        )

    def test_initialize_verifies_password_and_never_persists_plaintext(self):
        self._initialize()
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("correct horse battery staple", raw)
        self.assertEqual(self.store.verify("operator", "correct horse battery staple"), "local-operator-1")
        self.assertIsNone(self.store.verify("operator", "wrong password value"))
        self.assertIsNone(self.store.verify("other", "correct horse battery staple"))

    def test_initialization_is_create_only(self):
        self._initialize()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(OperatorCredentialStoreError, "already initialized"):
            self._initialize()
        self.assertEqual(self.path.read_bytes(), before)

    def test_password_replacement_requires_current_password_and_revokes_old_password(self):
        self._initialize()
        with self.assertRaisesRegex(OperatorCredentialStoreError, "current operator credentials"):
            self.store.replace_password(
                "operator", "wrong password value", "a different secure passphrase",
                now_ms=self.now + 1,
            )
        self.store.replace_password(
            "operator", "correct horse battery staple", "a different secure passphrase",
            now_ms=self.now + 2,
        )
        self.assertIsNone(self.store.verify("operator", "correct horse battery staple"))
        self.assertEqual(self.store.verify("OPERATOR", "a different secure passphrase"), "local-operator-1")

    def test_tampered_record_fails_closed(self):
        self._initialize()
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["principal_id"] = "attacker-controlled-principal"
        self.path.write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(self.store.verify("operator", "correct horse battery staple"))

    def test_wrong_integrity_key_fails_closed(self):
        self._initialize()
        other = OperatorCredentialStore(self.path, b"different-integrity-key-material-" * 2)
        self.assertIsNone(other.verify("operator", "correct horse battery staple"))

    def test_short_password_and_short_integrity_key_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
            OperatorCredentialStore(self.path, b"short")
        with self.assertRaisesRegex(OperatorCredentialStoreError, "12..4096"):
            self.store.initialize("operator", "short", "local-operator-1", now_ms=self.now)

    def test_missing_credential_record_does_not_authenticate(self):
        self.assertFalse(self.store.initialized)
        self.assertIsNone(self.store.verify("operator", "correct horse battery staple"))


    def test_record_symlink_created_after_store_construction_fails_closed(self):
        target = Path(self.temp.name) / "outside-record.json"
        target.write_text('{"sentinel":"untouched"}', encoding="utf-8")
        # Construct before substitution to exercise the check/use window.
        store = OperatorCredentialStore(self.path, self.key)
        try:
            self.path.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")
        self.assertFalse(store.initialized)
        self.assertIsNone(store.verify("operator", "correct horse battery staple"))
        self.assertEqual(target.read_text(encoding="utf-8"), '{"sentinel":"untouched"}')
        with self.assertRaises(OperatorCredentialStoreError):
            store.validate_integrity()

    def test_lock_symlink_is_rejected_without_touching_target(self):
        target = Path(self.temp.name) / "outside-lock"
        target.write_bytes(b"sentinel")
        lock_path = self.path.with_name(self.path.name + ".lock")
        try:
            lock_path.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")
        with self.assertRaisesRegex(OperatorCredentialStoreError, "lock path"):
            with self.store._exclusive_lock():
                self.fail("lock symlink must never be opened")
        self.assertEqual(target.read_bytes(), b"sentinel")


if __name__ == "__main__":
    unittest.main()
