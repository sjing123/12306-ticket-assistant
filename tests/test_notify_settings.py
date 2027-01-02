# -*- coding: utf-8 -*-
import os
import tempfile
import unittest
from unittest.mock import patch

import yaml

from domain import NotifyConfig
from settings import parse_notify, read_notify_config, save_notify_config


class SaveNotifyConfigTest(unittest.TestCase):
    def test_save_updates_only_notify_and_preserves_other_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump({
                    "accounts": [],
                    "targets": [{"from_station": "北京南", "to_station": "上海虹桥"}],
                    "runtime": {"poll_interval": 4, "notify": {"bark_url": ""}},
                    "station_aliases": {"北京": {"departure": ["北京南"]}},
                }, fh, allow_unicode=True)
            cfg = parse_notify({
                "bark_url": "https://api.day.app/testkey",
                "serverchan_key": "SCTtest",
                "wecom_webhook": "",
            })
            save_notify_config(path, cfg)
            loaded = read_notify_config(path)
            self.assertEqual(loaded, cfg)
            with open(path, "r", encoding="utf-8") as fh:
                raw = yaml.safe_load(fh)
            self.assertEqual(raw["runtime"]["poll_interval"], 4)
            self.assertEqual(raw["station_aliases"]["北京"]["departure"], ["北京南"])
            self.assertEqual(raw["targets"][0]["from_station"], "北京南")
            stored = raw["runtime"]["notify"]
            if os.name == "nt":
                # 通知密钥与账号 Cookie 同级保护：落盘是 DPAPI 密文，不出现明文密钥。
                self.assertTrue(stored["bark_url"].startswith("dpapi:v1:"))
                self.assertTrue(stored["serverchan_key"].startswith("dpapi:v1:"))
                self.assertNotIn("testkey", stored["bark_url"])
                self.assertNotIn("SCTtest", stored["serverchan_key"])
            else:
                self.assertEqual(stored["bark_url"], "https://api.day.app/testkey")

    def test_parse_notify_rejects_invalid_webhook(self):
        with self.assertRaises(Exception):
            parse_notify({"wecom_webhook": "not-a-url"})

    def test_parse_notify_rejects_plain_http_except_localhost(self):
        from errors import ConfigError
        with self.assertRaises(ConfigError):
            parse_notify({"wecom_webhook": "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"})
        with self.assertRaises(ConfigError):
            parse_notify({"bark_url": "http://api.day.app/key"})
        # 本机调试地址允许 http。
        cfg = parse_notify({"bark_url": "http://127.0.0.1:8800/push"})
        self.assertEqual(cfg.bark_url, "http://127.0.0.1:8800/push")

    def test_legacy_plaintext_notify_config_still_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump({"runtime": {"notify": {
                    "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=old",
                    "bark_url": "https://api.day.app/old",
                }}}, fh, allow_unicode=True)
            loaded = read_notify_config(path)
            self.assertIn("key=old", loaded.wecom_webhook)
            self.assertEqual(loaded.bark_url, "https://api.day.app/old")

    def test_new_channels_roundtrip_and_https_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.yaml")
            cfg = parse_notify({
                "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=xyz",
                "custom_webhook": "https://example.test/hook",
            })
            self.assertTrue(cfg.enabled)
            save_notify_config(path, cfg)
            loaded = read_notify_config(path)
            self.assertEqual(loaded.feishu_webhook, cfg.feishu_webhook)
            self.assertEqual(loaded.dingtalk_webhook, cfg.dingtalk_webhook)
            self.assertEqual(loaded.custom_webhook, cfg.custom_webhook)
            with open(path, "r", encoding="utf-8") as fh:
                raw_text = fh.read()
            if os.name == "nt":
                self.assertNotIn("access_token=xyz", raw_text)
        with self.assertRaises(Exception):
            parse_notify({"feishu_webhook": "http://open.feishu.cn/x"})

    def test_new_channel_payload_formats(self):
        import ticket_core.notify as notify
        calls = []

        def fake_post(url, payload, timeout=6.0):
            calls.append((url, payload))
            return '{"code": 0, "errcode": 0}'

        with patch.object(notify, "_post_json", side_effect=fake_post):
            notify.feishu("https://open.feishu.cn/hook", "标题", "正文")
            notify.dingtalk("https://oapi.dingtalk.com/robot/send?access_token=x", "标题", "正文")
            notify.custom_webhook("https://example.test/hook", "标题", "正文")
        self.assertEqual(calls[0][1]["msg_type"], "text")
        self.assertIn("标题", calls[0][1]["content"]["text"])
        self.assertEqual(calls[1][1]["msgtype"], "text")
        self.assertIn("正文", calls[1][1]["text"]["content"])
        self.assertEqual(calls[2][1], {"title": "标题", "text": "正文"})


if __name__ == "__main__":
    unittest.main()
