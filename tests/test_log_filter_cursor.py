# -*- coding: utf-8 -*-
"""日志页过滤规则 + 分析侧日志读取持久游标。"""
from __future__ import annotations

import os
import tempfile
import unittest

import log_cursor
import log_filters


class LogFilterTest(unittest.TestCase):
    SAMPLE = [
        "12:00:01 INFO 命中 T3591（长沙南→邵阳）二等座 余票 16",
        "12:00:02 INFO submitOrderRequest",
        "12:00:03 ERROR 登录态失效：queryOrderWaitTime；任务已停止",
        "12:00:04 WARNING 占座被拒，进入车次冷却，退避重试",
        "12:00:05 INFO 登录保活正常：1/1 个账号有效",
        "12:00:06 INFO 已保存场景方案",
    ]

    def test_keyword_filter_is_case_insensitive(self):
        self.assertEqual(len(log_filters.filter_lines(self.SAMPLE, keyword="t3591")), 1)
        self.assertEqual(len(log_filters.filter_lines(self.SAMPLE, keyword="submitorder")), 1)
        self.assertEqual(log_filters.filter_lines(self.SAMPLE, keyword="不存在的词"), [])

    def test_category_filters(self):
        self.assertEqual(len(log_filters.filter_lines(self.SAMPLE, category="全部")), len(self.SAMPLE))
        hit = log_filters.filter_lines(self.SAMPLE, category="命中与下单")
        self.assertTrue(any("命中 T3591" in line for line in hit))
        self.assertTrue(any("submitOrderRequest" in line for line in hit))
        self.assertFalse(any("场景方案" in line for line in hit))
        errors = log_filters.filter_lines(self.SAMPLE, category="错误/失败")
        self.assertTrue(any("ERROR 登录态失效" in line for line in errors))
        warnings = log_filters.filter_lines(self.SAMPLE, category="告警/退避")
        self.assertTrue(any("WARNING 占座被拒" in line for line in warnings))
        accounts = log_filters.filter_lines(self.SAMPLE, category="账号/登录")
        self.assertTrue(any("登录保活正常" in line for line in accounts))
        self.assertTrue(log_filters.line_matches("12:00 COOKIE 已保存", category="账号/登录"))

    def test_keyword_and_category_combine(self):
        self.assertEqual(len(log_filters.filter_lines(self.SAMPLE, keyword="T3591", category="命中与下单")), 1)
        self.assertEqual(log_filters.filter_lines(self.SAMPLE, keyword="T3591", category="错误/失败"), [])


class LogCursorTest(unittest.TestCase):
    def test_incremental_read_and_partial_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "ticket.log")
            cursor_path = os.path.join(tmp, "cursor.json")
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("line1\nline2\n")
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), ["line1", "line2"])
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), [])
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write("line3\npart")
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), ["line3"])
            # 半行尚未换行：不消费；补全换行后才返回
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), [])
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write("ial\n")
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), ["partial"])
            cursor = log_cursor.load_cursor(cursor_path)
            self.assertEqual(cursor["path"], os.path.abspath(log_path))
            self.assertEqual(cursor["offset"], os.path.getsize(log_path))
            self.assertIn("updated_at", cursor)

    def test_rotation_or_truncation_resets_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "ticket.log")
            cursor_path = os.path.join(tmp, "cursor.json")
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("old line that is long enough\n")
            log_cursor.read_new_lines(log_path, cursor_path)
            # 日志轮转：文件变小（新文件）
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("new1\n")
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), ["new1"])

    def test_reset_cursor_and_missing_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            cursor_path = os.path.join(tmp, "cursor.json")
            log_path = os.path.join(tmp, "missing.log")
            self.assertEqual(log_cursor.read_new_lines(log_path, cursor_path), [])
            with open(cursor_path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            self.assertTrue(log_cursor.reset_cursor(cursor_path))
            self.assertFalse(log_cursor.reset_cursor(cursor_path))
            # CLI --reset 在游标不存在时也返回 0
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(log_cursor.main(["--cursor", cursor_path, "--reset"]), 0)


if __name__ == "__main__":
    unittest.main()
