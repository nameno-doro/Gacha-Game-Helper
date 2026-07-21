"""Windows Credential Manager wrapper with an in-memory-safe fallback."""
from __future__ import annotations

import ctypes
from ctypes import wintypes

SERVICE_NAME = "mobile-scripts-control"


class CredentialStore:
    def __init__(self, service_name: str = SERVICE_NAME) -> None:
        self.service_name = service_name
        self._fallback: dict[str, str] = {}

    def set_secret(self, name: str, value: str) -> None:
        if not value:
            self.delete_secret(name)
            return
        try:
            self._write_windows(name, value)
        except Exception:
            self._fallback[name] = value

    def get_secret(self, name: str) -> str | None:
        try:
            return self._read_windows(name)
        except Exception:
            return self._fallback.get(name)

    def delete_secret(self, name: str) -> None:
        self._fallback.pop(name, None)
        try:
            ctypes.windll.advapi32.CredDeleteW(self._target(name), 1, 0)
        except Exception:
            pass

    def _target(self, name: str) -> str:
        return f"{self.service_name}/{name}"

    def _write_windows(self, name: str, value: str) -> None:
        class CREDENTIALW(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", ctypes.c_byte * 8), ("CredentialBlobSize", wintypes.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)), ("Persist", wintypes.DWORD),
                        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]
        blob = ctypes.create_unicode_buffer(value)
        credential = CREDENTIALW()
        credential.Type = 1
        credential.TargetName = self._target(name)
        credential.CredentialBlobSize = len(value.encode("utf-16-le"))
        credential.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_byte))
        credential.Persist = 2
        credential.UserName = self.service_name
        if not ctypes.windll.advapi32.CredWriteW(ctypes.byref(credential), 0):
            raise ctypes.WinError()

    def _read_windows(self, name: str) -> str | None:
        pointer = ctypes.c_void_p()
        if not ctypes.windll.advapi32.CredReadW(self._target(name), 1, 0, ctypes.byref(pointer)):
            return None
        try:
            class CREDENTIALW(ctypes.Structure):
                _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                            ("Comment", wintypes.LPWSTR), ("LastWritten", ctypes.c_byte * 8), ("CredentialBlobSize", wintypes.DWORD),
                            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)), ("Persist", wintypes.DWORD),
                            ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                            ("UserName", wintypes.LPWSTR)]
            credential = ctypes.cast(pointer, ctypes.POINTER(CREDENTIALW)).contents
            return ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize).decode("utf-16-le")
        finally:
            ctypes.windll.advapi32.CredFree(pointer)
