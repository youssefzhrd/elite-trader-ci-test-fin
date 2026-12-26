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

    @staticmethod
    def _open_lock_file_no_follow(path: Path) -> int:
        """Open a regular lock file without following reparse points.

        FILE_FLAG_OPEN_REPARSE_POINT makes CreateFileW open the link itself;
        FILE_SHARE_READ|FILE_SHARE_WRITE deliberately omits FILE_SHARE_DELETE
        so the validated object cannot be renamed/replaced while this handle
        is alive. Attributes are inspected on that same handle, not by path.
        """
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
            _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

        invalid = ctypes.c_void_p(-1).value
        handle = create_file(
            str(path), 0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
            0x1 | 0x2,  # FILE_SHARE_READ | FILE_SHARE_WRITE; no delete sharing
            None, 4,  # OPEN_ALWAYS
            0x00200000 | 0x80,  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle == invalid:
            raise WindowsDPAPIKeyStoreError(
                ctypes.get_last_error(), "could not safely open signing-key lock"
            )
        try:
            info = _FILE_ATTRIBUTE_TAG_INFO()
            if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise WindowsDPAPIKeyStoreError(
                    ctypes.get_last_error(), "could not validate signing-key lock handle"
                )
            if info.FileAttributes & (0x400 | 0x10):  # REPARSE_POINT or DIRECTORY
                raise WindowsDPAPIKeyStoreError("signing-key lock must be a regular non-reparse file")
            return msvcrt.open_osfhandle(handle, os.O_RDWR)
        except Exception:
            close_handle(handle)
            raise

    @staticmethod
    def _read_key_file_no_follow(path: Path) -> bytes:
        """Read a bounded regular key blob from the exact validated Win32 handle."""
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        get_size = kernel.GetFileSizeEx
        get_size.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
        get_size.restype = wintypes.BOOL
        read_file = kernel.ReadFile
        read_file.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        read_file.restype = wintypes.BOOL
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
            _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

        invalid = ctypes.c_void_p(-1).value
        handle = create_file(
            str(path), 0x80000000,  # GENERIC_READ
            0x1 | 0x2,  # FILE_SHARE_READ | FILE_SHARE_WRITE; deny delete/rename
            None, 3,  # OPEN_EXISTING
            0x00200000 | 0x80,  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle == invalid:
            raise WindowsDPAPIKeyStoreError(
                ctypes.get_last_error(), "could not safely open protected signing key"
            )
        try:
            info = _FILE_ATTRIBUTE_TAG_INFO()
            if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise WindowsDPAPIKeyStoreError(
                    ctypes.get_last_error(), "could not validate protected signing-key handle"
                )
            if info.FileAttributes & (0x400 | 0x10):
                raise WindowsDPAPIKeyStoreError(
                    "protected signing key must be a regular non-reparse file"
                )

            size = ctypes.c_longlong()
            if not get_size(handle, ctypes.byref(size)):
                raise WindowsDPAPIKeyStoreError(
                    ctypes.get_last_error(), "could not inspect protected signing-key size"
                )
            if size.value <= 0 or size.value > 16_384:
                raise WindowsDPAPIKeyStoreError(
                    "protected signing-key blob has an invalid size"
                )

            buffer = ctypes.create_string_buffer(size.value)
            received = wintypes.DWORD()
            if not read_file(handle, buffer, size.value, ctypes.byref(received), None):
                raise WindowsDPAPIKeyStoreError(
                    ctypes.get_last_error(), "could not read protected signing key"
                )
            if received.value != size.value:
                raise WindowsDPAPIKeyStoreError("protected signing-key read was incomplete")
            return buffer.raw[:received.value]
        finally:
            close_handle(handle)

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        import msvcrt

        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        descriptor = self._open_lock_file_no_follow(lock_path)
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
                protected = self._read_key_file_no_follow(self.path)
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
