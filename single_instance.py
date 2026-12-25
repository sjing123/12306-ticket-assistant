# -*- coding: utf-8 -*-
"""桌面端单实例锁：防止双击启动多个抢票进程；重复启动时唤起已有窗口后退出。

Windows 使用命名互斥体（同一用户会话 Local\\ 命名空间）；非 Windows 退化为
临时目录文件锁（msvcrt / fcntl）。锁获取失败时采用 fail-open，避免因为
系统 API 异常导致工具无法启动。
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import sys
import tempfile
from typing import Optional

try:
    from profile_config import IS_PUBLIC as _IS_PUBLIC
except Exception:  # 独立使用该模块（如测试/脚本）时默认个人版。
    _IS_PUBLIC = False

if _IS_PUBLIC:
    DEFAULT_MUTEX_NAME = "Local\\12306TicketAssistant.Public.Desktop.SingleInstance"
    WINDOW_TITLE = "12306 选票助手（公开版）"
else:
    DEFAULT_MUTEX_NAME = "Local\\12306TicketAssistant.Desktop.SingleInstance"
    WINDOW_TITLE = "12306 选票助手"
ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9


class SingleInstanceLock:
    """持有进程级单实例锁；release() 幂等。"""

    def __init__(self, name: str = DEFAULT_MUTEX_NAME):
        self.name = str(name)
        self._handle = None
        self._file = None
        self.acquired = False
        self.last_error = ""

    def acquire(self) -> bool:
        if self.acquired:
            return True
        if sys.platform.startswith("win"):
            return self._acquire_windows()
        return self._acquire_file()

    def _acquire_windows(self) -> bool:
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p,
            ]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            handle = kernel32.CreateMutexW(None, False, self.name)
        except Exception as exc:  # pragma: no cover - 仅极端系统环境
            self.last_error = "CreateMutexW failed: %r" % (exc,)
            return True  # fail-open：锁 API 不可用不应阻止正常使用
        if not handle:
            self.last_error = "CreateMutexW returned NULL (err=%s)" % ctypes.get_last_error()
            return True
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
            return False
        self._handle = handle
        self.acquired = True
        return True

    def _acquire_file(self) -> bool:  # pragma: no cover - 非 Windows 兜底
        handle = None
        try:
            path = os.path.join(tempfile.gettempdir(), "ticket12306_desktop.lock")
            handle = open(path, "a+b")
            handle.seek(0)
            try:
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except ImportError:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as exc:
            self.last_error = str(exc)
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            return False
        self._file = handle
        self.acquired = True
        return True

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_bool
                kernel32.CloseHandle(handle)
            except Exception:
                pass
        file_handle = self._file
        self._file = None
        if file_handle is not None:
            try:
                file_handle.close()
            except Exception:
                pass
        self.acquired = False


_ACTIVATION_EVENTS: dict = {}


def _activation_event_name(title: str) -> str:
    digest = hashlib.sha1(str(title or WINDOW_TITLE).encode("utf-8")).hexdigest()[:16]
    return "Local\\Ticket12306Activate_" + digest


def _kernel32_activation():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p,
    ]
    kernel32.CreateEventW.restype = ctypes.c_void_p
    kernel32.OpenEventW.argtypes = [ctypes.c_uint, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.OpenEventW.restype = ctypes.c_void_p
    kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    kernel32.SetEvent.restype = ctypes.c_bool
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    return kernel32


def consume_activation_request(title: str = WINDOW_TITLE) -> bool:
    """在本进程检查是否有新启动实例请求唤起窗口（带自动复位的命名事件）。"""
    if not sys.platform.startswith("win"):
        return False
    try:
        name = _activation_event_name(title)
        handle = _ACTIVATION_EVENTS.get(name)
        kernel32 = _kernel32_activation()
        if not handle:
            handle = kernel32.CreateEventW(None, False, False, name)
            if not handle:
                return False
            _ACTIVATION_EVENTS[name] = handle
        return kernel32.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0
    except Exception:
        return False


def signal_activation(title: str = WINDOW_TITLE) -> bool:
    """向已有实例发出「请显示窗口」信号；事件不存在（没有实例）返回 False。"""
    if not sys.platform.startswith("win"):
        return False
    handle = None
    try:
        kernel32 = _kernel32_activation()
        handle = kernel32.OpenEventW(0x0002, False, _activation_event_name(title))  # EVENT_MODIFY_STATE
        if not handle:
            return False
        return bool(kernel32.SetEvent(handle))
    except Exception:
        return False
    finally:
        if handle:
            try:
                _kernel32_activation().CloseHandle(handle)
            except Exception:
                pass


def activate_existing_window(title: str = WINDOW_TITLE) -> bool:
    """尝试找回并前置已有主窗口；失败返回 False（不抛异常）。"""
    if not sys.platform.startswith("win"):
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # 主窗口标题可能带版本号（vX.Y.Z），按既有标题前缀查找：
        # 精确匹配兼容旧窗口；仅匹配“<title> v...”避免个人版/公开版互相误唤。
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        user32.EnumWindows.argtypes = [enum_proc, ctypes.c_void_p]
        user32.EnumWindows.restype = ctypes.c_bool
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        matched = []

        def _visit(hwnd, _lparam):
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            text = buf.value or ""
            if text == title or text.startswith(title + " v"):
                matched.append(hwnd)
                return False
            return True

        user32.EnumWindows(enum_proc(_visit), None)
        hwnd = matched[0] if matched else None
        if not hwnd:
            return signal_activation(title)
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = ctypes.c_bool
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_bool
        # 最小化用 SW_RESTORE；隐藏到托盘则先 SW_SHOW，随后由进程内事件再 deiconify。
        user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else 5)
        try:
            user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
            user32.BringWindowToTop.restype = ctypes.c_bool
            user32.BringWindowToTop(hwnd)
        except Exception:
            pass
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_bool
        user32.SetForegroundWindow(hwnd)
        # 关键：通知已有进程在自己的 Tk 线程里 deiconify/lift，处理最小化、隐藏托盘、
        # 或模态弹窗阻塞时仅靠跨进程 ShowWindow 无法恢复窗口的问题。
        signal_activation(title)
        return True
    except Exception:
        try:
            return signal_activation(title)
        except Exception:
            return False
