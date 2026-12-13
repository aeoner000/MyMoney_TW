"""從 Windows 認證管理員讀「一般認證」，讓帳密不必寫在檔案裡。只讀取，不顯示、不寫入。"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

_CRED_TYPE_GENERIC = 1


class _Credential(ctypes.Structure):
    """對應 Windows API 的 CREDENTIALW。"""

    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_credential(name: str) -> tuple[str, str]:
    """回傳（使用者名稱, 密碼）；找不到、或不是 Windows 時回傳兩個空字串。"""
    if sys.platform != "win32":
        return "", ""
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.POINTER(_Credential)
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pointer)]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    found = pointer()
    if not api.CredReadW(name, _CRED_TYPE_GENERIC, 0, ctypes.byref(found)):
        return "", ""
    try:
        item = found.contents
        blob = ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize) if item.CredentialBlobSize else b""
        return (item.UserName or "").strip(), blob.decode("utf-16-le")
    finally:
        api.CredFree(found)
