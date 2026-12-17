# -*- coding: utf-8 -*-
"""任务运行期间尽力阻止 Windows 因空闲自动睡眠；不改变系统电源计划。"""
from __future__ import annotations

import ctypes
import os
from contextlib import contextmanager

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_thread_execution_state(flags: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    func = kernel32.SetThreadExecutionState
    func.argtypes = [ctypes.c_uint]
    func.restype = ctypes.c_uint
    ctypes.set_last_error(0)
    result = func(flags)
    return bool(result) or ctypes.get_last_error() == 0


@contextmanager
def keep_system_awake(enabled: bool = True):
    """返回一个上下文；yield 的布尔值表示本次是否成功请求保持唤醒。"""
    requested = False
    active = False
    if enabled and os.name == "nt":
        try:
            active = _set_thread_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            requested = True
        except Exception:
            active = False
    try:
        yield active
    finally:
        if requested:
            try:
                _set_thread_execution_state(ES_CONTINUOUS)
            except Exception:
                pass
