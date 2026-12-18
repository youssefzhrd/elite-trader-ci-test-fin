"""Windows per-user DPAPI storage for the operator-approval signing key."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import secrets
import tempfile
from typing import Iterator


_PURPOSE = b"EliteTraderV10.OperatorApprovalKey.v1"
_KEY_BYTES = 32
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class WindowsDPAPIKeyStoreError(OSError):
    """Protected signing-key storage could not be safely read or written."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


class WindowsDPAPIKeyStore:
    """Create/load a random key protected to the current Windows user by DPAPI.

    The encrypted blob is not a portable backup: Windows DPAPI current-user
    protection ties decryption to the Windows user profile that created it.
    No machine-scope flag, plaintext key file, or repository secret is used.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        if os.name != "nt":
            raise OSError("Windows DPAPI key storage is available only on Windows")
        self.path = Path(path).expanduser().absolute()
        if self.path.exists() and self.path.is_symlink():
            raise WindowsDPAPIKeyStoreError("signing-key path must not be a symbolic link")

    @staticmethod
    def _blob(data: bytes):
        buffer = ctypes.create_string_buffer(data)
        blob = _DATA_BLOB(
            len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))
        )
        return blob, buffer

    @staticmethod
    def _api():
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        crypt.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
        ]
        crypt.CryptProtectData.restype = wintypes.BOOL
        crypt.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
        ]
        crypt.CryptUnprotectData.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        return crypt, kernel

    @classmethod
    def _protect(cls, key: bytes) -> bytes:
        crypt, kernel = cls._api()
        source, source_buffer = cls._blob(key)
        entropy, entropy_buffer = cls._blob(_PURPOSE)
        output = _DATA_BLOB()
        if not crypt.CryptProtectData(
            ctypes.byref(source), "Elite Trader v10 operator approval key",
            ctypes.byref(entropy), None, None, _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(output),
        ):
            raise WindowsDPAPIKeyStoreError(
                ctypes.get_last_error(), "Windows DPAPI could not protect the signing key"
            )
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            kernel.LocalFree(output.pbData)
            del source_buffer, entropy_buffer

    @classmethod
    def _unprotect(cls, protected: bytes) -> bytes:
        crypt, kernel = cls._api()
        source, source_buffer = cls._blob(protected)
        entropy, entropy_buffer = cls._blob(_PURPOSE)
        output = _DATA_BLOB()
        if not crypt.CryptUnprotectData(
            ctypes.byref(source), None, ctypes.byref(entropy), None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
        ):
            raise WindowsDPAPIKeyStoreError(
                ctypes.get_last_error(), "Windows DPAPI could not unprotect the signing key"
            )
        try:
            key = ctypes.string_at(output.pbData, output.cbData)
        finally:
            kernel.LocalFree(output.pbData)
            del source_buffer, entropy_buffer
        if len(key) != _KEY_BYTES:
            raise WindowsDPAPIKeyStoreError("protected signing key has an invalid length")
        return key

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        import msvcrt

        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, "r+b", buffering=0) as lock_file:
            if os.fstat(lock_file.fileno()).st_size == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)

    def load_or_create(self) -> bytes:
        with self._exclusive_lock():
            if self.path.exists():
                if self.path.is_symlink() or not self.path.is_file():
                    raise WindowsDPAPIKeyStoreError("signing-key path is not a regular file")
                try:
                    protected = self.path.read_bytes()
                except OSError as exc:
                    raise WindowsDPAPIKeyStoreError("protected signing key could not be read") from exc
                if not protected or len(protected) > 16_384:
                    raise WindowsDPAPIKeyStoreError("protected signing-key blob has an invalid size")
                return self._unprotect(protected)

            key = secrets.token_bytes(_KEY_BYTES)
            protected = self._protect(key)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent
            )
            try:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(protected)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary_name, self.path)
            except Exception:
                try:
                    os.unlink(temporary_name)
                except OSError:
                    pass
                raise
            return key
