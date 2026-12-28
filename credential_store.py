"""Store optional CourseGY login credentials in the current Windows user vault."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Optional, Tuple


TARGET_NAME = "CourseGY/JNU/CAS"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def _credential_api():
    if os.name != "nt":
        raise RuntimeError("账号密码保存功能需要 Windows 凭据管理器")
    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    advapi.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    advapi.CredWriteW.restype = wintypes.BOOL
    advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi.CredDeleteW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    advapi.CredFree.restype = None
    return advapi


def read_login_credentials() -> Optional[Tuple[str, str]]:
    advapi = _credential_api()
    entry = ctypes.POINTER(_CREDENTIALW)()
    if not advapi.CredReadW(TARGET_NAME, CRED_TYPE_GENERIC, 0, ctypes.byref(entry)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise OSError(error, "读取 Windows 凭据管理器失败")
    try:
        item = entry.contents
        raw = ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize)
        username = item.UserName or ""
        password = raw.decode("utf-8")
        return (username, password) if username and password else None
    finally:
        advapi.CredFree(entry)


def save_login_credentials(username: str, password: str) -> None:
    username = username.strip()
    if not username or not password:
        raise ValueError("账号和密码都不能为空")
    raw = password.encode("utf-8")
    if len(raw) > 2560:
        raise ValueError("密码长度超出 Windows 凭据管理器限制")

    buffer = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    credential = _CREDENTIALW()
    credential.Type = CRED_TYPE_GENERIC
    credential.TargetName = TARGET_NAME
    credential.Comment = "CourseGY 暨南大学统一身份认证"
    credential.CredentialBlobSize = len(raw)
    credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    credential.Persist = CRED_PERSIST_LOCAL_MACHINE
    credential.UserName = username
    advapi = _credential_api()
    if not advapi.CredWriteW(ctypes.byref(credential), 0):
        error = ctypes.get_last_error()
        raise OSError(error, "写入 Windows 凭据管理器失败")


def delete_login_credentials() -> None:
    advapi = _credential_api()
    if not advapi.CredDeleteW(TARGET_NAME, CRED_TYPE_GENERIC, 0):
        error = ctypes.get_last_error()
        if error != ERROR_NOT_FOUND:
            raise OSError(error, "删除 Windows 凭据管理器记录失败")


def credential_status() -> dict:
    advapi = _credential_api()
    entry = ctypes.POINTER(_CREDENTIALW)()
    if not advapi.CredReadW(TARGET_NAME, CRED_TYPE_GENERIC, 0, ctypes.byref(entry)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return {"configured": False, "username": ""}
        raise OSError(error, "读取 Windows 凭据管理器失败")
    try:
        username = entry.contents.UserName or ""
        return {"configured": bool(username), "username": username}
    finally:
        advapi.CredFree(entry)


def read_secret(target_name: str) -> Optional[str]:
    advapi = _credential_api()
    entry = ctypes.POINTER(_CREDENTIALW)()
    if not advapi.CredReadW(target_name, CRED_TYPE_GENERIC, 0, ctypes.byref(entry)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise OSError(error, "读取 Windows 凭据管理器失败")
    try:
        item = entry.contents
        return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-8")
    finally:
        advapi.CredFree(entry)


def save_secret(target_name: str, secret: str) -> None:
    if not target_name or not secret:
        raise ValueError("凭据名称和内容都不能为空")
    raw = secret.encode("utf-8")
    if len(raw) > 2560:
        raise ValueError("凭据长度超出 Windows 凭据管理器限制")
    buffer = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    credential = _CREDENTIALW()
    credential.Type = CRED_TYPE_GENERIC
    credential.TargetName = target_name
    credential.Comment = "CourseGY SSH 登录凭据"
    credential.CredentialBlobSize = len(raw)
    credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    credential.Persist = CRED_PERSIST_LOCAL_MACHINE
    credential.UserName = "CourseGY"
    if not _credential_api().CredWriteW(ctypes.byref(credential), 0):
        error = ctypes.get_last_error()
        raise OSError(error, "写入 Windows 凭据管理器失败")


def delete_secret(target_name: str) -> None:
    if not _credential_api().CredDeleteW(target_name, CRED_TYPE_GENERIC, 0):
        error = ctypes.get_last_error()
        if error != ERROR_NOT_FOUND:
            raise OSError(error, "删除 Windows 凭据管理器记录失败")
