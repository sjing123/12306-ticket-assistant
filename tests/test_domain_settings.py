# -*- coding: utf-8 -*-
import datetime
import os
import tempfile
import unittest

from domain import (
    NotifyConfig, OUTCOME_ORDERED, RunOutcome, RuntimePolicy, TripTarget,
    mask_name, passenger_key,
)
from errors import ConfigError
from settings import load_config, parse_notify, parse_runtime


def _base_config(target_date="2099-01-02"):
    return {
        "accounts": [{"name": "主账号", "cookie": ""}],
        "targets": [{
            "from_station": "北京南",
            "to_station": "上海虹桥",
            "train_date": target_date,
            "trains": ["g1", "G3", "g1"],
            "seats": ["二等座", "一等座"],
            "passengers": ["张三"],
            "max_retry": 20,
        }],
        "runtime": {
            "poll_interval": 4.0,
            "jitter": 0.8,
            "notify": {"wecom_webhook": "", "serverchan_key": "", "bark_url": ""},
        },
    }


class SettingsTest(unittest.TestCase):
    def _write_and_load(self, data, today=datetime.date(2026, 1, 1)):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "config.yaml")
        import yaml
        with open(path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, allow_unicode=True)
        return load_config(path, today=today)

    def test_valid_config_is_normalized(self):
        cfg = self._write_and_load(_base_config())
        self.assertEqual(len(cfg.targets), 1)
        self.assertEqual(cfg.targets[0].trains, ("G1", "G3"))
        self.assertEqual(cfg.targets[0].seats, ("二等座", "一等座"))
        self.assertEqual(cfg.runtime.poll_interval, 4.0)

    def test_unknown_accept_waitlist_is_rejected(self):
        raw = _base_config()
        raw["targets"][0]["accept_waitlist"] = True
        with self.assertRaises(ConfigError):
            self._write_and_load(raw)

    def test_poll_interval_below_three_is_rejected(self):
        raw = _base_config()
        raw["runtime"]["poll_interval"] = 2.9
        with self.assertRaises(ConfigError):
            self._write_and_load(raw)

    def test_past_date_and_bad_ticket_type_are_rejected(self):
        with self.assertRaises(ConfigError):
            self._write_and_load(_base_config("2025-12-31"))
        raw = _base_config()
        raw["targets"][0]["ticket_type"] = "9"
        with self.assertRaises(ConfigError):
            self._write_and_load(raw)

    def test_student_override_and_each_type(self):
        raw = _base_config()
        raw["targets"][0]["passenger_ticket_types"] = {"张三": "1"}
        cfg = self._write_and_load(raw)
        self.assertEqual(cfg.targets[0].passenger_ticket_types, (("张三", "1"),))
        policy, _ = parse_runtime({"poll_interval": 3, "jitter": 0})
        self.assertEqual(policy.poll_interval, 3.0)

    def test_wrong_empty_string_types_are_rejected(self):
        for field in ("trains", "seats", "passengers"):
            raw = _base_config()
            raw["targets"][0][field] = ""
            with self.assertRaises(ConfigError):
                self._write_and_load(raw)

    def test_notify_validation_does_not_expose_secret(self):
        with self.assertRaises(ConfigError):
            parse_notify({"serverchan_key": "bad key"})
        cfg = parse_notify({"serverchan_key": "SCT_SECRET"})
        self.assertTrue(cfg.enabled)
        self.assertNotIn("SCT_SECRET", repr(cfg))


class DomainTest(unittest.TestCase):
    def test_mask_name(self):
        self.assertEqual(mask_name("张三"), "张*")
        self.assertEqual(mask_name(""), "***")

    def test_passenger_key_prefers_full_identity_but_is_not_identity(self):
        first = {"passenger_name": "同名", "passenger_id_type_code": "1",
                 "passenger_id_no": "110101199001011234"}
        second = {"passenger_name": "同名", "passenger_id_type_code": "1",
                  "passenger_id_no": "110101199001015678"}
        self.assertNotEqual(passenger_key(first), passenger_key(second))
        self.assertNotIn("110101", passenger_key(first))
        masked = {"passenger_name": "同名", "passenger_id_no": "1101**********1234"}
        self.assertEqual(passenger_key(masked), passenger_key({"passenger_name": "同名"}))

    def test_target_key_does_not_embed_passenger_name(self):
        target = TripTarget("北京南", "上海虹桥", "VNP", "AOH", "2099-01-02",
                            passengers=("张三",))
        self.assertEqual(len(target.key), 20)
        self.assertNotIn("张三", target.key)

    def test_run_outcome_property(self):
        outcome = RunOutcome(OUTCOME_ORDERED, order_ids=("E1", "E2"))
        self.assertEqual(outcome.order_id, "E1")
        self.assertEqual(RunOutcome("x").order_id, "")


if __name__ == "__main__":
    unittest.main()
