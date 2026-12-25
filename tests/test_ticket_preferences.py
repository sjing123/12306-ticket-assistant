# -*- coding: utf-8 -*-
import datetime
import os
import tempfile
import unittest

from app import (
    _exact_window, _split_train_codes, load_ui_preferences, save_ui_preferences,
)
from errors import ConfigError
from query import list_candidates, pick, train_type_key
from settings import load_config


def ticket(code, start, arrive, duration, seats, can_buy="Y"):
    return {
        "train_code": code, "train_no": "T" + code, "secret_str": "secret-" + code,
        "start_time": start, "arrive_time": arrive, "duration": duration,
        "can_buy": can_buy, "seats": dict(seats),
    }


class TicketPreferenceTest(unittest.TestCase):
    def setUp(self):
        self.tickets = [
            ticket("G1", "06:30", "11:00", "04:30", {"二等座": 5, "一等座": 2}),
            ticket("D701", "08:00", "12:00", "04:00", {"二等座": 8}),
            ticket("K101", "09:00", "20:00", "11:00", {"硬座": 9}),
            ticket("G3", "15:00", "19:10", "04:10", {"二等座": 4, "一等座": 1}),
            ticket("G5", "23:00", "23:55", "00:55", {"商务座": 3}),
        ]

    def test_train_type_classification(self):
        self.assertEqual(train_type_key("G1"), "GC")
        self.assertEqual(train_type_key("C200"), "GC")
        self.assertEqual(train_type_key("D701"), "D")
        self.assertEqual(train_type_key("K101"), "OTHER")
        self.assertEqual(train_type_key("Z5"), "OTHER")

    def test_time_type_and_exclude_filters_combine(self):
        matches = list_candidates(
            self.tickets, [], ["二等座"], train_types=("GC",),
            exclude_trains=("G3",), depart_from="07:00", depart_to="22:00",
            arrive_from="10:00", arrive_to="18:00",
        )
        self.assertEqual([item[0]["train_code"] for item in matches], [])
        matches = list_candidates(
            self.tickets, [], ["二等座"], train_types=("GC", "D"),
            exclude_trains=("G3",), depart_from="07:00", depart_to="22:00",
            arrive_from="10:00", arrive_to="18:00", sort_by="departure_asc",
        )
        self.assertEqual([item[0]["train_code"] for item in matches], ["D701"])
        matches = list_candidates(
            self.tickets, [], ["硬座"], train_types=("OTHER",),
            depart_from="08:30", depart_to="09:30",
        )
        self.assertEqual([item[0]["train_code"] for item in matches], ["K101"])

    def test_sorting_without_whitelist(self):
        candidates = [
            ticket("G1", "06:30", "11:00", "04:30", {"二等座": 5}),
            ticket("D701", "08:00", "12:00", "04:00", {"二等座": 5}),
            ticket("G3", "15:00", "19:10", "04:10", {"二等座": 5}),
            ticket("G5", "23:00", "23:55", "00:55", {"二等座": 5}),
        ]

        def first_code(sort_by):
            result = list_candidates(
                candidates, [], ["二等座"], sort_by=sort_by
            )
            return result[0][0]["train_code"]

        self.assertEqual(first_code("departure_asc"), "G1")
        self.assertEqual(first_code("departure_desc"), "G5")
        self.assertEqual(first_code("arrival_asc"), "G1")
        self.assertEqual(first_code("duration_asc"), "G5")

    def test_whitelist_order_is_priority_over_sort(self):
        hit, seat = pick(
            self.tickets, ["G3", "G1"], ["二等座"], sort_by="departure_asc"
        )
        self.assertEqual((hit["train_code"], seat), ("G3", "二等座"))
        hit, seat = pick(
            self.tickets, [], ["二等座"], sort_by="departure_desc"
        )
        self.assertEqual((hit["train_code"], seat), ("G3", "二等座"))

    def test_multiple_seats_listed_in_priority_and_party_size(self):
        result = list_candidates(
            self.tickets, ["G1"], ["二等座", "一等座"], passenger_count=2
        )
        self.assertEqual([seat for _, seat in result], ["二等座", "一等座"])
        result = list_candidates(
            self.tickets, ["G1"], ["二等座", "一等座"], passenger_count=3
        )
        self.assertEqual([seat for _, seat in result], ["二等座"])
        result = list_candidates(
            self.tickets, ["G1"], ["二等座", "一等座"], passenger_count=6
        )
        self.assertEqual([seat for _, seat in result], [])

    def test_train_codes_split_supports_commas_and_spaces(self):
        self.assertEqual(
            _split_train_codes("g1，G3 g5;G1"),
            ["G1", "G3", "G5"],
        )

    def test_exact_target_time_converts_to_tolerance_window(self):
        self.assertEqual(
            _exact_window("07:00", 15), ("06:45", "07:15")
        )
        self.assertEqual(
            _exact_window("08:00", 15), ("07:45", "08:15")
        )
        self.assertEqual(_exact_window("08:00", 0), ("08:00", "08:00"))
        self.assertEqual(_exact_window("00:05", 15), ("00:00", "00:20"))
        self.assertEqual(_exact_window("23:50", 15), ("23:35", "23:59"))

    def test_exact_seven_to_eight_preference_selects_matching_trains(self):
        depart_from, depart_to = _exact_window("07:00", 10)
        arrive_from, arrive_to = _exact_window("08:00", 10)
        tickets = [
            ticket("G1", "06:50", "08:05", "01:15", {"二等座": 5}),
            ticket("G2", "07:20", "08:10", "00:50", {"二等座": 5}),
            ticket("G3", "07:00", "08:00", "01:00", {"二等座": 5}),
        ]
        matches = list_candidates(
            tickets, [], ["二等座"], depart_from=depart_from, depart_to=depart_to,
            arrive_from=arrive_from, arrive_to=arrive_to, sort_by="departure_asc",
        )
        self.assertEqual(
            [item[0]["train_code"] for item in matches], ["G1", "G3"]
        )
        exact_depart = _exact_window("07:00", 0)
        exact_arrive = _exact_window("08:00", 0)
        matches = list_candidates(
            tickets, [], ["二等座"], depart_from=exact_depart[0], depart_to=exact_depart[1],
            arrive_from=exact_arrive[0], arrive_to=exact_arrive[1],
        )
        self.assertEqual([item[0]["train_code"] for item in matches], ["G3"])


class PreferenceSettingsAndPersistenceTest(unittest.TestCase):
    def _write(self, data):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "config.yaml")
        import yaml
        with open(path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, allow_unicode=True)
        return load_config(path, today=datetime.date(2026, 1, 1))

    def _raw(self):
        return {
            "accounts": [],
            "targets": [{
                "from_station": "北京南", "to_station": "上海虹桥",
                "train_date": "2099-01-02",
                "trains": ["G1", "G3"], "seats": ["二等座", "一等座"],
                "passengers": ["张三"],
                "exclude_trains": ["g5"],
                "train_types": ["GC", "D"],
                "sort_by": "duration_asc",
                "depart_from": "7:05", "depart_to": "22:00",
                "arrive_from": "08:00", "arrive_to": "23:30",
            }],
            "runtime": {"poll_interval": 4.0},
        }

    def test_custom_preferences_load_and_normalize(self):
        cfg = self._write(self._raw())
        target = cfg.targets[0]
        self.assertEqual(target.exclude_trains, ("G5",))
        self.assertEqual(target.train_types, ("GC", "D"))
        self.assertEqual(target.sort_by, "duration_asc")
        self.assertEqual(target.depart_from, "07:05")
        self.assertEqual(target.depart_to, "22:00")
        self.assertEqual(target.arrive_from, "08:00")
        self.assertEqual(target.arrive_to, "23:30")

    def test_invalid_preference_fields_are_rejected(self):
        cases = [
            ("depart_from", "25:00"),
            ("arrive_to", "9点"),
            ("sort_by", "cheapest"),
            ("train_types", ["GC", "UNKNOWN"]),
            ("train_types", []),
        ]
        for field, value in cases:
            raw = self._raw()
            raw["targets"][0][field] = value
            with self.assertRaises(ConfigError):
                self._write(raw)
        raw = self._raw()
        raw["targets"][0]["depart_from"] = "22:00"
        raw["targets"][0]["depart_to"] = "08:00"
        with self.assertRaises(ConfigError):
            self._write(raw)
        raw = self._raw()
        raw["targets"][0]["exclude_trains"] = ["G1"]
        with self.assertRaises(ConfigError):
            self._write(raw)

    def test_sale_mode_settings_load_and_validate(self):
        raw = self._raw()
        raw["targets"][0].update({
            "sale_time": "12:45", "sale_date": "2026-12-05", "presale_days": 15,
        })
        raw["runtime"].update({
            "turbo_sale": False,
            "sale_interval": 3.0, "sale_lead_seconds": 20,
            "sale_window_seconds": 180,
        })
        cfg = self._write(raw)
        target = cfg.targets[0]
        self.assertEqual((target.sale_time, target.sale_date, target.presale_days),
                         ("12:45", "2026-12-05", 15))
        self.assertEqual((cfg.runtime.sale_interval, cfg.runtime.sale_lead_seconds,
                          cfg.runtime.sale_window_seconds), (3.0, 20.0, 180.0))

        for section, field, value in (
            ("runtime", "sale_interval", 2.9),
            ("runtime", "sale_lead_seconds", 601),
            ("runtime", "sale_window_seconds", 9),
            ("target", "presale_days", 0),
            ("target", "presale_days", 61),
            ("target", "sale_time", "25:00"),
            ("target", "sale_date", "2026-13-40"),
        ):
            raw = self._raw()
            raw["runtime"].update({"turbo_sale": False,
                                   "sale_interval": 3, "sale_lead_seconds": 20,
                                   "sale_window_seconds": 180})
            raw["targets"][0].update({"sale_time": "12:45", "presale_days": 15})
            if section == "runtime":
                raw["runtime"][field] = value
            else:
                raw["targets"][0][field] = value
            with self.assertRaises(ConfigError):
                self._write(raw)

    def test_ui_preferences_roundtrip_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "prefs.json")
            save_ui_preferences({
                "from_station": "杭州东", "to_station": "南京南",
                "train_date": "2099-02-03", "trains": "g1,g3",
                "exclude_trains": "k1", "seats": ["一等座", "二等座", "不存在"],
                "depart_from": "8:00", "depart_to": "20:00",
                "arrive_from": "09:00", "arrive_to": "23:00",
                "train_types": ["GC", "BAD"], "sort_by": "arrival_asc",
                "interval": "5", "stop_on_success": False,
            }, path)
            prefs = load_ui_preferences(path)
            self.assertEqual(prefs["from_station"], "杭州东")
            self.assertEqual(prefs["seats"], ["一等座", "二等座"])
            self.assertEqual(prefs["depart_from"], "08:00")
            self.assertEqual(prefs["train_types"], ["GC"])
            self.assertEqual(prefs["sort_by"], "arrival_asc")
            self.assertFalse(prefs["stop_on_success"])

    def test_exact_time_preferences_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "prefs.json")
            save_ui_preferences({
                "time_mode": "exact", "depart_enabled": True,
                "arrive_enabled": True, "depart_at": "07:00",
                "arrive_at": "08:00", "depart_tolerance": 10,
                "arrive_tolerance": 15,
                "sale_time": "12:45", "presale_days": 14,
                "sale_lead_seconds": 30, "sale_window_seconds": 240,
                "turbo_sale": True,
                "sale_interval": 3.5,
            }, path)
            prefs = load_ui_preferences(path)
            self.assertEqual(prefs["time_mode"], "exact")
            self.assertTrue(prefs["depart_enabled"])
            self.assertEqual(prefs["depart_at"], "07:00")
            self.assertEqual(prefs["arrive_at"], "08:00")
            self.assertEqual(prefs["depart_tolerance"], 10)
            self.assertEqual(prefs["arrive_tolerance"], 15)
            self.assertEqual(prefs["sale_time"], "12:45")
            self.assertEqual(prefs["presale_days"], 14)
            self.assertEqual(prefs["sale_lead_seconds"], 30.0)
            self.assertEqual(prefs["sale_window_seconds"], 240.0)
            self.assertEqual(prefs["sale_interval"], 3.5)

    def test_legacy_saved_ranges_keep_range_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "prefs.json")
            save_ui_preferences({
                "depart_from": "07:00", "depart_to": "10:00",
                "arrive_from": "00:00", "arrive_to": "23:59",
            }, path)
            prefs = load_ui_preferences(path)
            self.assertEqual(prefs["time_mode"], "range")


if __name__ == "__main__":
    unittest.main()
