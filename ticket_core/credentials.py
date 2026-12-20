# -*- coding: utf-8 -*-
"""本地账号 Cookie 读写：原子写入、Windows DPAPI 加密、旧明文兼容读取。"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import logging
import os
import tempfile
import time

from runtime_paths import app_dir

HERE = app_dir()
CACHE_DIR = os.path.join(HERE, "cache")
ACCOUNTS_DIR = os.path.join(CACHE_DIR, "accounts")
LEGACY_COOKIE = os.path.join(CACHE_DIR, "cookie.txt")
DPAPI_PREFIX = "dpapi:v1:"
IDENTITY_VERSION = 1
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


def identity_path(name: str) -> str:
    return os.path.join(ACCOUNTS_DIR, safe_account_name(name) + ".identity.json")


def make_account_identity(user_id: str) -> dict:
    """用 12306 用户 ID 生成单向指纹；本地元数据不保存原始用户 ID 或 Cookie。"""
    value = str(user_id or "").strip()
    if not value:
        raise ValueError("12306 账号唯一标识为空")
    digest = hashlib.sha256(("12306-user-id:" + value).encode("utf-8")).hexdigest()
    return {"version": IDENTITY_VERSION, "account_key": digest}


def normalize_account_identity(identity) -> dict | None:
    if not isinstance(identity, dict):
        return None
    key = str(identity.get("account_key") or "").strip().lower()
    if len(key) != 64 or any(ch not in "0123456789abcdef" for ch in key):
        return None
    return {"version": IDENTITY_VERSION, "account_key": key}


def read_account_identity(name: str) -> dict | None:
    path = identity_path(name)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError):
        logger.warning("账号身份元数据读取失败：%s", os.path.basename(path))
        return None
    normalized = normalize_account_identity(raw)
    if normalized is None:
        logger.warning("账号身份元数据格式异常：%s", os.path.basename(path))
    return normalized


def save_account_identity(name: str, identity: dict) -> str:
    normalized = normalize_account_identity(identity)
    if normalized is None:
        raise ValueError("账号身份标识无效")
    os.makedirs(ACCOUNTS_DIR, exist_ok=True)
    path = identity_path(name)
    fd, tmp_path = tempfile.mkstemp(prefix=".identity-", suffix=".tmp", dir=ACCOUNTS_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(normalized, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return path


def save_account_cookie(name: str, cookie: str, *, identity: dict | None = None) -> str:
    normalized = normalize_account_identity(identity) if identity is not None else None
    if identity is not None and normalized is None:
        raise ValueError("账号身份标识无效")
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
    if normalized is not None:
        save_account_identity(name, normalized)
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


def account_source_path(name: str) -> str:
    """返回账号缓存的实际路径；旧版 cookie.txt 的显示名为「默认」。"""
    path = account_path(name)
    if os.path.exists(path):
        return path
    if safe_account_name(name) == "默认" and os.path.exists(LEGACY_COOKIE):
        return LEGACY_COOKIE
    return path


def archive_account(name: str, reason: str = "duplicate") -> str | None:
    """把不再作为独立账号使用的缓存和元数据移入备份目录，不直接删除。"""
    canonical = safe_account_name(name)
    sources: list[tuple[str, str]] = []
    cookie_src = account_source_path(canonical)
    if os.path.isfile(cookie_src):
        sources.append((cookie_src, canonical + ".txt"))
    meta_src = identity_path(canonical)
    if os.path.isfile(meta_src):
        sources.append((meta_src, canonical + ".identity.json"))
    if not sources:
        return None
    backup_root = os.path.join(ACCOUNTS_DIR, "_archived")
    safe_reason = safe_account_name(reason)
    base_name = "%s_%s" % (time.strftime("%Y%m%d-%H%M%S"), safe_reason)
    backup_dir = os.path.join(backup_root, base_name)
    suffix = 1
    while os.path.exists(backup_dir):
        suffix += 1
        backup_dir = os.path.join(backup_root, "%s_%d" % (base_name, suffix))
    os.makedirs(backup_dir, exist_ok=False)
    for src, filename in sources:
        dest = os.path.join(backup_dir, filename)
        if os.path.exists(dest):
            stem, ext = os.path.splitext(filename)
            dest = os.path.join(backup_dir, "%s_%d%s" % (stem, suffix, ext))
        os.replace(src, dest)
    return backup_dir


def quarantine_duplicate_accounts(valid_names=None) -> list[tuple[str, str, str]]:
    """同一 12306 账号指纹只保留一个本地账号，其余归档并返回 (重复名, 保留名, 备份目录)。"""
    accounts = list_accounts()
    groups: dict[str, list[str]] = {}
    for name, _ in accounts:
        identity = read_account_identity(name)
        if identity:
            groups.setdefault(identity["account_key"], []).append(name)
    valid = set(valid_names or [])

    def keep_rank(name: str):
        try:
            mtime = os.path.getmtime(account_source_path(name))
        except OSError:
            mtime = 0.0
        return (0 if name in valid else 1, -mtime, name)

    archived: list[tuple[str, str, str]] = []
    for names in groups.values():
        if len(names) < 2:
            continue
        keep = min(names, key=keep_rank)
        for other in names:
            if other == keep:
                continue
            backup = archive_account(other, reason="duplicate")
            if backup:
                logger.warning("同一 12306 账号存在多个本地缓存：保留 %s，重复项 %s 已归档到 %s", keep, other, backup)
                archived.append((other, keep, backup))
    return archived
