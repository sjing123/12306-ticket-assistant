# -*- coding: utf-8 -*-
"""实验标签自动生成与最近标签读取。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from app import build_experiment_tag, recent_experiment_tags
from domain import TripTarget


class ExperimentTagHelperTest(unittest.TestCase):
    def test_auto_tag_format_real_and_observe(self):
        target = TripTarget(
            "张家界西", "长沙南", "JXA", "CWQ", "2027-01-03",
            seats=("特等座",),
        )
        self.assertEqual(
            build_experiment_tag(target, "2026-12-20", "16:30", False),
            "1220-1630-张家界西-特等座-真实",
        )
        self.assertEqual(
            build_experiment_tag(target, "2026-12-20", "16:30", True),
            "1220-1630-张家界西-特等座-观测",
        )

    def test_multiple_seats_are_summarized_and_length_capped(self):
        target = TripTarget(
            "北京南", "上海虹桥", "VNP", "AOH", "2027-01-03",
            seats=("二等座", "一等座", "无座"),
        )
        tag = build_experiment_tag(target, "2026-12-20", "12:45", True)
        self.assertEqual(tag, "1220-1245-北京南-二等座+一等座等-观测")
        self.assertLessEqual(len(tag), 60)

    def test_recent_tags_filters_legacy_single_letter_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "runs.jsonl")
            rows = [
                {"experiment_tag": "B"},
                {"experiment_tag": "1220-1630-张家界西-特等座-真实"},
                {"experiment_tag": "1220-1630-张家界西-特等座-真实"},
                {"experiment_tag": "1220-1515-郑州-硬座-观测"},
                {"experiment_tag": ""},
            ]
            with open(path, "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            tags = recent_experiment_tags(path=path)
        self.assertEqual(tags, [
            "1220-1515-郑州-硬座-观测",
            "1220-1630-张家界西-特等座-真实",
        ])


if __name__ == "__main__":
    unittest.main()
