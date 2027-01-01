"""HMAC-authenticated PBKDF2 local operator credential record."""
from __future__ import annotations

from contextlib import contextmanager
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
from threading import RLock
from typing import Iterator, Optional


_SCHEMA = "elite-trader-operator-credential-v1"
_MIN_ITERATIONS = 600_000
_MAX_ITERATIONS = 2_000_000


class OperatorCredentialStoreError(ValueError):
    """Credential record is invalid, unavailable, or cannot be safely changed."""


class OperatorCredentialStore:
    """Store a PBKDF2 password verifier authenticated by a DPAPI-protected key.

    The password is never persisted. The HMAC key must come from protected host
    storage (normally WindowsDPAPIKeyStore); a record copied without that key
    cannot be modified to create a new valid principal or password verifier.
    """

    def __init__(
        self, path: str | os.PathLike[str], integrity_key: bytes, *, iterations: int = _MIN_ITERATIONS
    ) -> None:
        if not isinstance(integrity_key, bytes) or len(integrity_key) < 32:
            raise ValueError("credential integrity key must contain at least 32 bytes")
        if isinstance(iterations, bool) or not isinstance(iterations, int) or not _MIN_ITERATIONS <= iterations <= _MAX_ITERATIONS:
            raise ValueError("PBKDF2 iterations are outside the allowed range")
        self.path = Path(path).expanduser().absolute()
        if self.path.exists() and self.path.is_symlink():
            raise OperatorCredentialStoreError("credential path must not be a symbolic link")
        self._key = hmac.new(bytes(integrity_key), b"EliteTraderV10.CredentialRecordHMAC.v1", hashlib.sha256).digest()
        self._iterations = iterations
        self._lock = RLock()

    @staticmethod
    def _username(value: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > 128:
            raise OperatorCredentialStoreError("username is invalid")
        return value.strip().casefold()

    @staticmethod
    def _principal(value: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise OperatorCredentialStoreError("principal ID is invalid")
        return value.strip()

    @staticmethod
    def _password(value: str) -> bytes:
        if not isinstance(value, str) or len(value) < 12 or len(value) > 4096:
            raise OperatorCredentialStoreError("password must contain 12..4096 characters")
        return value.encode("utf-8")

    @staticmethod
    def _canonical(payload: dict) -> bytes:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        lock_path = self.path.with_name(self.path.name + ".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if lock_path.exists() and lock_path.is_symlink():
            raise OperatorCredentialStoreError("credential lock path must not be a symbolic link")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, "r+b", buffering=0) as lock_file:
            if os.name == "nt":
                import msvcrt
                if os.fstat(lock_file.fileno()).st_size == 0:
                    lock_file.write(b"0")
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _build_record(self, username: str, principal_id: str, password: str, now_ms: int) -> dict:
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise OperatorCredentialStoreError("credential timestamp must be a positive integer")
        salt = secrets.token_bytes(16)
        verifier = hashlib.pbkdf2_hmac(
            "sha256", self._password(password), salt, self._iterations, dklen=32
        )
        payload = {
            "schema": _SCHEMA,
            "username": self._username(username),
            "principal_id": self._principal(principal_id),
            "salt": base64.b64encode(salt).decode("ascii"),
            "iterations": self._iterations,
            "password_verifier": base64.b64encode(verifier).decode("ascii"),
            "created_at_ms": now_ms,
        }
        payload["record_hmac"] = hmac.new(self._key, self._canonical(payload), hashlib.sha256).hexdigest()
        return payload

    def _write_atomic(self, record: dict, *, create_only: bool) -> None:
        encoded = self._canonical(record)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            if create_only:
                # Hard-link creation is atomic and refuses to replace an existing record.
                os.link(temporary_name, self.path)
                os.unlink(temporary_name)
            else:
                os.replace(temporary_name, self.path)
        except Exception:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
            raise

    def initialize(self, username: str, password: str, principal_id: str, *, now_ms: int) -> None:
        record = self._build_record(username, principal_id, password, now_ms)
        with self._lock, self._exclusive_lock():
            if self.path.exists():
                raise OperatorCredentialStoreError("operator credentials are already initialized")
            try:
                self._write_atomic(record, create_only=True)
            except FileExistsError as exc:
                raise OperatorCredentialStoreError("operator credentials are already initialized") from exc
            except OSError as exc:
                raise OperatorCredentialStoreError("operator credentials could not be initialized") from exc

    def _read_record(self) -> Optional[dict]:
        if not self.path.exists():
            return None
        if self.path.is_symlink() or not self.path.is_file():
            raise OperatorCredentialStoreError("credential path is not a regular file")
        try:
            raw = self.path.read_bytes()
            if not raw or len(raw) > 16_384:
                raise ValueError("invalid size")
            record = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise OperatorCredentialStoreError("operator credential record is unreadable") from exc
        expected_fields = {
            "schema", "username", "principal_id", "salt", "iterations",
            "password_verifier", "created_at_ms", "record_hmac",
        }
        if not isinstance(record, dict) or set(record) != expected_fields or record.get("schema") != _SCHEMA:
            raise OperatorCredentialStoreError("operator credential record schema is invalid")
        supplied_hmac = record.get("record_hmac")
        payload = {key: value for key, value in record.items() if key != "record_hmac"}
        expected_hmac = hmac.new(self._key, self._canonical(payload), hashlib.sha256).hexdigest()
        if not isinstance(supplied_hmac, str) or not hmac.compare_digest(supplied_hmac, expected_hmac):
            raise OperatorCredentialStoreError("operator credential record integrity check failed")
        iterations = record.get("iterations")
        created = record.get("created_at_ms")
        if (
            isinstance(iterations, bool) or not isinstance(iterations, int)
            or not _MIN_ITERATIONS <= iterations <= _MAX_ITERATIONS
            or isinstance(created, bool) or not isinstance(created, int) or created <= 0
        ):
            raise OperatorCredentialStoreError("operator credential parameters are invalid")
        try:
            salt = base64.b64decode(record["salt"], validate=True)
            verifier = base64.b64decode(record["password_verifier"], validate=True)
        except Exception as exc:
            raise OperatorCredentialStoreError("operator credential encoding is invalid") from exc
        if len(salt) != 16 or len(verifier) != 32:
            raise OperatorCredentialStoreError("operator credential material has an invalid length")
        self._username(record["username"])
        self._principal(record["principal_id"])
        return record

    def _verify_record(self, record: Optional[dict], username: str, password: str) -> Optional[str]:
        if record is None:
            return None
        try:
            supplied_password = self._password(password)
            salt = base64.b64decode(record["salt"], validate=True)
            expected = base64.b64decode(record["password_verifier"], validate=True)
            actual = hashlib.pbkdf2_hmac("sha256", supplied_password, salt, record["iterations"], dklen=32)
            username_matches = hmac.compare_digest(self._username(username), record["username"])
            password_matches = hmac.compare_digest(actual, expected)
        except Exception:
            return None
        return record["principal_id"] if username_matches and password_matches else None

    def verify(self, username: str, password: str) -> Optional[str]:
        try:
            return self._verify_record(self._read_record(), username, password)
        except OperatorCredentialStoreError:
            return None

    def replace_password(
        self, username: str, current_password: str, new_password: str, *, now_ms: int
    ) -> None:
        with self._lock, self._exclusive_lock():
            record = self._read_record()
            principal = self._verify_record(record, username, current_password)
            if principal is None:
                raise OperatorCredentialStoreError("current operator credentials are invalid")
            updated = self._build_record(username, principal, new_password, now_ms)
            try:
                self._write_atomic(updated, create_only=False)
            except OSError as exc:
                raise OperatorCredentialStoreError("operator credentials could not be replaced") from exc

    def validate_integrity(self) -> bool:
        """Validate an existing credential record; missing record means first run."""
        return self._read_record() is not None

    @property
    def initialized(self) -> bool:
        return self.path.exists() and self.path.is_file() and not self.path.is_symlink()
