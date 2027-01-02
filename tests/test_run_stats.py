# -*- coding: utf-8 -*-
"""个人版运行统计：runs.jsonl 只读聚合、文本摘要与 CSV/Markdown 导出。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

import run_stats


def _summary(**overrides):
    base = {
        "record_type": "run_summary",
        "ended_at": "2027-01-01T15:45:35+08:00", "mode": "sale",
        "outcome": "ordered", "ordered": True,
        "first_bookable_sale_offset_ms": 992.0,
        "total_requests": 145, "risk_events": 0,
        "poll": {"rate_limited": 0, "auth_failures": 0, "other_errors": 0, "challenges": 0},
        "order": {
            "ordered": True, "outcome": "ordered", "attempts": 1,
            "hit_at_sale_offset_ms": 1200.0, "confirm_ms": 125.0,
            "wait_order_ms": 33500.0, "hit_train": "T3591", "hit_seat": "二等座",
        },
        "version": "1.39.0",
    }
    base.update(overrides)
    return base


class RunStatsTest(unittest.TestCase):
    def test_load_runs_filters_bad_lines_and_non_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "runs.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"record_type": "event", "event": "x"}) + "\n")
                fh.write("not json\n")
                fh.write(json.dumps(_summary()) + "\n")
                fh.write(json.dumps(_summary(
                    outcome="error", ordered=False, mode="watch",
                    order={"attempts": 0},
                )) + "\n")
            records = run_stats.load_runs(path)
            self.assertEqual(len(records), 2)
            self.assertEqual(run_stats.load_runs(os.path.join(tmp, "missing")), [])

    def test_aggregate_and_format(self):
        recs = [
            _summary(),
            _summary(
                outcome="error", ordered=False, mode="watch", total_requests=10,
                poll={"rate_limited": 2, "auth_failures": 1, "other_errors": 1, "challenges": 0},
                order={"attempts": 2, "hit_at_sale_offset_ms": 1500.0,
                       "wait_order_ms": None, "confirm_ms": None},
            ),
        ]
        summary = run_stats.aggregate_runs(recs)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["outcomes"], {"ordered": 1, "error": 1})
        self.assertEqual(summary["ordered"], 1)
        self.assertEqual(summary["order_attempts"], 3)
        self.assertEqual(summary["rate_limited"], 2)
        self.assertEqual(summary["auth_failures"], 1)
        self.assertEqual(summary["total_requests"], 155)
        self.assertEqual(summary["wait_order_ms"]["count"], 1)
        self.assertEqual(summary["hit_offset_ms"]["count"], 2)
        text = run_stats.format_summary(summary)
        self.assertIn("已下单：1 轮", text)
        self.assertIn("异常：1 轮", text)
        self.assertIn("等待分配耗时", text)
        self.assertIn("限流 2 次", text)
        table = run_stats.format_recent_table(recs)
        self.assertIn("watch", table)
        self.assertIn("暂无运行记录", run_stats.format_recent_table([]))
        self.assertIn("还没有可统计的运行记录", run_stats.format_summary(run_stats.aggregate_runs([])))

    def test_exports(self):
        recs = [_summary()]
        summary = run_stats.aggregate_runs(recs)
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "stats.csv")
            md_path = os.path.join(tmp, "stats.md")
            run_stats.export_runs_csv(recs, csv_path)
            run_stats.export_summary_markdown(summary, recs, md_path)
            with open(csv_path, encoding="utf-8-sig") as fh:
                csv_text = fh.read()
            with open(md_path, encoding="utf-8") as fh:
                md_text = fh.read()
        self.assertIn("T3591", csv_text)
        self.assertIn("wait_order_ms", csv_text)
        self.assertIn("最近 1 轮运行统计", md_text)
        self.assertIn("T3591", md_text)


if __name__ == "__main__":
    unittest.main()
