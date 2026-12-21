# -*- coding: utf-8 -*-
import os
import tempfile
import unittest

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
            self.assertEqual(raw["runtime"]["notify"]["bark_url"], "https://api.day.app/testkey")

    def test_parse_notify_rejects_invalid_webhook(self):
        with self.assertRaises(Exception):
            parse_notify({"wecom_webhook": "not-a-url"})


if __name__ == "__main__":
    unittest.main()
