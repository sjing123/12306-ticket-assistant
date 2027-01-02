# -*- coding: utf-8 -*-
"""一键导出脱敏诊断包：包含日志/摘要，不泄露 Cookie、通知密钥、完整订单号与本机用户名路径。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import zipfile

import yaml

import diagnostics


class DiagnosticBundleTest(unittest.TestCase):
    def test_bundle_is_sanitized_and_contains_expected_parts(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            os.makedirs(os.path.join(root, "cache", "logs"))
            os.makedirs(os.path.join(root, "cache", "telemetry"))
            with open(os.path.join(root, "VERSION"), "w", encoding="utf-8") as fh:
                fh.write("1.39.0")
            log_path = os.path.join(root, "cache", "logs", "ticket12306.log")
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "2027-01-01 15:45:02 WARNING [账号1] 下单成功，订单号 E359389847；"
                    "cookie: JSESSIONID=SECRET123; tk=TOK456; 路径 C:\\Users\\alice\\ticket；"
                    "webhook https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=WECOMSECRET\n"
                )
            with open(os.path.join(root, "cache", "run_history.json"), "w", encoding="utf-8") as fh:
                json.dump([{"outcome": "ordered", "order_id": "E359389847", "note": "ok"}], fh)
            with open(os.path.join(root, "config.yaml"), "w", encoding="utf-8") as fh:
                yaml.safe_dump({
                    "accounts": [{"name": "a", "cookie": "JSESSIONID=SECRET123"}],
                    "targets": [{"from_station": "北京南", "to_station": "上海虹桥"}],
                    "runtime": {"notify": {
                        "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=WECOMSECRET",
                        "serverchan_key": "SCTSECRET",
                        "bark_url": "https://api.day.app/BARKSECRET",
                    }},
                }, fh, allow_unicode=True)
            with open(os.path.join(root, "cache", "telemetry", "runs.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "record_type": "run_summary", "outcome": "ordered", "mode": "sale",
                    "order": {"ordered": True, "attempts": 1, "hit_at_sale_offset_ms": 1200.0,
                              "wait_order_ms": 33500.0, "confirm_ms": 125.0, "hit_train": "T3591"},
                    "poll": {"rate_limited": 0, "auth_failures": 0, "other_errors": 0, "challenges": 0},
                    "total_requests": 145, "version": "1.39.0",
                }) + "\n")

            zip_path = diagnostics.build_diagnostic_bundle(dest_dir=out, app_root=root)
            self.assertTrue(zip_path.endswith(".zip"))
            self.assertTrue(os.path.exists(zip_path))
            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                self.assertIn("info.txt", names)
                self.assertIn("config_summary.txt", names)
                self.assertIn("logs/ticket12306.log", names)
                self.assertIn("run_history.json", names)
                self.assertIn("telemetry_summary.txt", names)
                contents = {name: zf.read(name).decode("utf-8") for name in names}
            combined = "\n".join(contents.values())
            for secret in ("SECRET123", "TOK456", "WECOMSECRET", "SCTSECRET", "BARKSECRET",
                           "E359389847", "alice"):
                self.assertNotIn(secret, combined)
            self.assertIn("E35***847", contents["logs/ticket12306.log"])
            self.assertIn("C:\\Users\\***\\ticket", contents["logs/ticket12306.log"])
            self.assertIn("1.39.0", contents["info.txt"])
            self.assertIn("企业微信=已配置", contents["config_summary.txt"])
            self.assertIn("Server酱=已配置", contents["config_summary.txt"])
            self.assertIn("targets 数量：1", contents["config_summary.txt"])
            self.assertIn("E35***847", contents["run_history.json"])
            self.assertIn("已下单：1 轮", contents["telemetry_summary.txt"])

    def test_mask_order_numbers_keeps_train_numbers(self):
        text = diagnostics.mask_order_numbers("订单E359389847 车次T3591 版本v1.39.0")
        self.assertIn("E35***847", text)
        self.assertIn("T3591", text)
        self.assertIn("v1.39.0", text)


if __name__ == "__main__":
    unittest.main()
