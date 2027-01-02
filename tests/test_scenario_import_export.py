# -*- coding: utf-8 -*-
"""P2-5：场景方案导出/导入（不含账号 Cookie/绑定）+ 上次触发结果/时间回写。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scenario_store import (
    export_scenarios, export_scenarios_to_file, import_scenarios_from_file,
    load_scenarios_report, make_scenario, parse_imported_scenarios, save_scenarios,
)


def _record(name="回家"):
    snapshot = {
        "from_station": "长沙", "to_station": "邵阳", "train_date": "2027-01-07",
        "seats": ["二等座"], "turbo_sale": False, "sale_interval": 3.0,
        "sale_window_seconds": 30.0,
    }
    record = make_scenario(
        name, snapshot, sale_date="2027-01-06", sale_time="15:45",
        auto_start=True, auto_mode="sale",
    )
    record["last_triggered_at"] = "2027-01-06 15:42:00"
    record["last_result_at"] = "2027-01-06 15:45:35"
    record["last_result_outcome"] = "已下单"
    record["last_result_message"] = "账号 1：E1"
    return record


class ScenarioImportExportTest(unittest.TestCase):
    def test_export_strips_account_targets_and_roundtrips_with_result_fields(self):
        record = _record()
        record["account_targets"] = {"acc": {"cookie": "SECRET"}}
        record["snapshot"]["account_targets"] = {"acc": {"cookie": "SECRET"}}
        scenarios = {"回家": record}
        exported = export_scenarios(scenarios)
        self.assertNotIn("account_targets", exported["回家"])
        self.assertNotIn("account_targets", exported["回家"]["snapshot"])
        self.assertNotIn("SECRET", json.dumps(exported, ensure_ascii=False))

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scenarios.json")
            export_scenarios_to_file(scenarios, path)
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
            self.assertNotIn("SECRET", raw)
            imported, errors = import_scenarios_from_file(path)
            self.assertEqual(errors, [])
            record2 = imported["回家"]
            self.assertEqual(record2["sale_time"], "15:45")
            self.assertEqual(record2["last_triggered_at"], "2027-01-06 15:42:00")
            self.assertEqual(record2["last_result_outcome"], "已下单")
            self.assertEqual(record2["last_result_message"], "账号 1：E1")

    def test_import_reports_invalid_entries(self):
        imported, errors = parse_imported_scenarios({
            "好方案": {"snapshot": {"from_station": "A"}, "sale_time": "10:00"},
            "坏方案": {"snapshot": "not-a-dict"},
            "": {"snapshot": {}},
        })
        self.assertIn("好方案", imported)
        self.assertEqual(len(errors), 2)
        with self.assertRaises(ValueError):
            parse_imported_scenarios([1, 2, 3])

    def test_load_preserves_result_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scenarios.json")
            save_scenarios({"回家": _record()}, path)
            loaded, migrated = load_scenarios_report(path)
        self.assertEqual(migrated, [])
        record = loaded["回家"]
        self.assertEqual(record["last_result_outcome"], "已下单")
        self.assertEqual(record["last_result_at"], "2027-01-06 15:45:35")
        self.assertEqual(record["last_triggered_at"], "2027-01-06 15:42:00")

    def test_app_records_scenario_result_after_run_finishes(self):
        from app import App as DesktopApp
        from domain import OUTCOME_ORDERED, RunOutcome

        record = _record()
        record["last_result_outcome"] = ""
        fake = SimpleNamespace(
            _active_scenario_name="回家", scenarios={"回家": record},
            _outcomes=[(SimpleNamespace(account_name="1"),
                        RunOutcome(OUTCOME_ORDERED, order_ids=("E1",)))],
        )
        with patch("app.save_scenarios") as save:
            DesktopApp._record_scenario_run_result(fake, [fake._outcomes[0][1]])
        self.assertEqual(record["last_result_outcome"], "已下单")
        self.assertIn("E1", record["last_result_message"])
        self.assertTrue(record.get("last_result_at"))
        self.assertNotIn("_active_scenario_name", fake.__dict__)
        save.assert_called_once()

    def test_scenario_summary_shows_last_trigger_and_result(self):
        from scenario_dialog import ScenarioDialog
        fake = SimpleNamespace(
            observe_available=False,
            app=SimpleNamespace(scenarios={"回家": _record()}),
        )
        text = ScenarioDialog._summary(fake, "回家")
        self.assertIn("上次触发：2027-01-06 15:42:00", text)
        self.assertIn("上次结果：已下单（2027-01-06 15:45:35）：账号 1：E1", text)


if __name__ == "__main__":
    unittest.main()
