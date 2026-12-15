# -*- coding: utf-8 -*-
"""本地账号 Cookie 读写：原子写入、Windows DPAPI 加密、旧明文兼容读取。"""
from __future__ import annotations

import base64
import ctypes
import logging
import os
import tempfile

from runtime_paths import app_dir

HERE = app_dir()
CACHE_DIR = os.path.join(HERE, "cache")
ACCOUNTS_DIR = os.path.join(CACHE_DIR, "accounts")
LEGACY_COOKIE = os.path.join(CACHE_DIR, "cookie.txt")
DPAPI_PREFIX = "dpapi:v1:"
logger = logging.getLogger("ticket12306.credentials")


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_ulong),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_call(data: bytes, *, protect: bool) -> bytes:
    """调用当前 Windows 用户的 DPAPI；密文绑定当前用户，换用户/机器需重新登录。"""
    buffer = ctypes.create_string_buffer(data)
    input_blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    function.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(_DataBlob),
    ]
    function.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not function(
        ctypes.byref(input_blob), None, None, None, None, 0,
        ctypes.byref(output_blob),
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))


def protect_cookie_text(cookie: str) -> str:
    text = str(cookie or "").strip()
    if os.name != "nt" or not text:
        return text
    if text.startswith(DPAPI_PREFIX):
        return text
    encrypted = _dpapi_call(text.encode("utf-8"), protect=True)
    return DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")


def unprotect_cookie_text(text: str) -> str:
    value = str(text or "").strip()
    if not value.startswith(DPAPI_PREFIX):
        return value
    if os.name != "nt":
        raise RuntimeError("该账号 Cookie 由 Windows DPAPI 加密，当前系统不具备解密条件")
    try:
        encrypted = base64.b64decode(value[len(DPAPI_PREFIX):].encode("ascii"), validate=True)
        return _dpapi_call(encrypted, protect=False).decode("utf-8")
    except Exception as exc:
        raise RuntimeError("账号 Cookie 解密失败，请重新扫码登录") from exc


def safe_account_name(name: str) -> str:
    text = str(name or "").strip()
    safe = "".join(c for c in text if c not in '\\/:*?"<>|' and ord(c) >= 32).strip()
    return safe or "account"


def account_path(name: str) -> str:
    return os.path.join(ACCOUNTS_DIR, safe_account_name(name) + ".txt")


def save_account_cookie(name: str, cookie: str) -> str:
    os.makedirs(ACCOUNTS_DIR, exist_ok=True)
    path = account_path(name)
    fd, tmp_path = tempfile.mkstemp(prefix=".cookie-", suffix=".tmp", dir=ACCOUNTS_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            protected = protect_cookie_text(cookie)
            if cookie and os.name == "nt" and not protected.startswith(DPAPI_PREFIX):
                raise RuntimeError("账号 Cookie 加密保存失败")
            fh.write(protected)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return path


def list_accounts() -> list[tuple[str, str]]:
    """按文件名排序读取 cache/accounts，并把旧 cookie.txt 视为「默认」。"""
    out: list[tuple[str, str]] = []
    if os.path.isdir(ACCOUNTS_DIR):
        for filename in sorted(os.listdir(ACCOUNTS_DIR)):
            if not filename.endswith(".txt"):
                continue
            path = os.path.join(ACCOUNTS_DIR, filename)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cookie = unprotect_cookie_text(fh.read())
            except (OSError, RuntimeError, UnicodeError):
                logger.warning("跳过读取或解密失败的账号文件：%s", filename)
                continue
            if cookie:
                out.append((filename[:-4], cookie))
    if os.path.exists(LEGACY_COOKIE):
        try:
            with open(LEGACY_COOKIE, "r", encoding="utf-8") as fh:
                cookie = unprotect_cookie_text(fh.read())
        except (OSError, RuntimeError, UnicodeError):
            logger.warning("旧版 cookie.txt 读取或解密失败，已跳过")
            cookie = ""
        if cookie and not any(existing == cookie for _, existing in out):
            out.append(("默认", cookie))
    return out


def read_cookie_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return unprotect_cookie_text(fh.read())
