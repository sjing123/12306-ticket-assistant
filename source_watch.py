# -*- coding: utf-8 -*-
"""源码更新检测：运行中比对根目录与 ticket_core 下 .py 的 mtime/size。

用于「源码已更新，请重启」提示：旧进程继续跑旧代码时提醒用户从托盘退出并重启。
只做 stat 对比，不读取文件内容；打包版（frozen）由调用方跳过。
"""
from __future__ import annotations

import os

SOURCE_CHECK_INTERVAL_SECONDS = 20.0
WATCH_SUBDIRS = ("", "ticket_core")


def snapshot_source_files(root: str) -> dict[str, tuple[int, int]] | None:
    """返回 {相对路径: (mtime_ns, size)}；目录不存在时返回 None。"""
    if not root or not os.path.isdir(root):
        return None
    snapshot: dict[str, tuple[int, int]] = {}
    for sub in WATCH_SUBDIRS:
        base = os.path.join(root, sub) if sub else root
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".py"):
                continue
            path = os.path.join(base, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            key = ("%s/%s" % (sub, name)) if sub else name
            snapshot[key] = (int(st.st_mtime_ns), int(st.st_size))
    return snapshot or None


def changed_source_files(before, after) -> list[str]:
    """返回 mtime/size 有变化（新增/删除/修改）的文件相对路径列表。"""
    if not before or not after:
        return []
    changed = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            changed.append(key)
    return changed
