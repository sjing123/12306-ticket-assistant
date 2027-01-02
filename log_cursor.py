# -*- coding: utf-8 -*-
"""日志增量读取游标（分析侧）：记录最后读取到的字节偏移，文件轮转/变小或路径变化时自动重置。

用法：
    python -B log_cursor.py                 # 打印自上次游标以来新增的完整日志行
    python -B log_cursor.py --reset         # 清除游标（下次从头读取）
    python -B log_cursor.py --log PATH --cursor PATH
游标 JSON 字段：schema / path / offset / size / updated_at。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

CURSOR_SCHEMA = 1


def default_log_path() -> str:
    from runtime_paths import app_dir
    return os.path.join(app_dir(), "cache", "logs", "ticket12306.log")


def default_cursor_path() -> str:
    from runtime_paths import app_dir
    return os.path.join(app_dir(), "work", "log_cursor.json")


def _load_cursor(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _atomic_write_json(path: str, data: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".log-cursor-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def load_cursor(cursor_path: str) -> dict:
    return _load_cursor(cursor_path)


def save_cursor(cursor_path: str, log_path: str, offset: int) -> dict:
    try:
        size = os.path.getsize(log_path)
    except OSError:
        size = 0
    record = {
        "schema": CURSOR_SCHEMA,
        "path": os.path.abspath(log_path),
        "offset": int(offset),
        "size": int(size),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _atomic_write_json(cursor_path, record)
    return record


def read_new_lines(log_path: str | None = None, cursor_path: str | None = None, *,
                   max_bytes: int = 2 * 1024 * 1024) -> list[str]:
    """返回自上次游标以来的新增完整行，并推进游标；不完整的末尾半行留到下次。"""
    log_path = os.path.abspath(log_path or default_log_path())
    cursor_path = cursor_path or default_cursor_path()
    try:
        size = os.path.getsize(log_path)
    except OSError:
        return []
    cursor = _load_cursor(cursor_path)
    offset = 0
    if (
        cursor.get("path") == log_path
        and isinstance(cursor.get("offset"), int)
        and not isinstance(cursor.get("offset"), bool)
        and 0 <= cursor["offset"] <= size
    ):
        offset = cursor["offset"]
    if offset >= size:
        # 没有新内容也刷新 size/updated_at（保持游标时间可信），不改变 offset。
        save_cursor(cursor_path, log_path, offset)
        return []
    with open(log_path, "rb") as fh:
        fh.seek(offset)
        chunk = fh.read(max(1, int(max_bytes)))
    newline_at = chunk.rfind(b"\n")
    if newline_at < 0:
        # 只有半行（尚未写完）：不消费、不返回，等下次有新行再读。
        return []
    complete = chunk[:newline_at + 1]
    lines = complete.decode("utf-8", errors="replace").splitlines()
    new_offset = offset + newline_at + 1
    save_cursor(cursor_path, log_path, new_offset)
    return lines


def reset_cursor(cursor_path: str | None = None) -> bool:
    path = cursor_path or default_cursor_path()
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按持久游标增量读取 ticket12306.log")
    parser.add_argument("--log", default="", help="日志文件路径（默认 personal app_dir/cache/logs/ticket12306.log）")
    parser.add_argument("--cursor", default="", help="游标 JSON 路径（默认 personal app_dir/work/log_cursor.json）")
    parser.add_argument("--reset", action="store_true", help="删除游标后退出（下次从头读取）")
    parser.add_argument("--max-bytes", type=int, default=2 * 1024 * 1024)
    args = parser.parse_args(argv)
    cursor_path = args.cursor or default_cursor_path()
    if args.reset:
        removed = reset_cursor(cursor_path)
        print("游标已清除" if removed else "游标不存在（无需清除）")
        return 0
    lines = read_new_lines(args.log or None, cursor_path, max_bytes=args.max_bytes)
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
