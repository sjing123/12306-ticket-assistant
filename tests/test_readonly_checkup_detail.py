# -*- coding: utf-8 -*-
"""只读查询体检：矩阵与车次明细必须给出具体车次/余票/排除原因与可调整建议。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from ticket_core.candidate_checkup import (
    REASON_LABELS, _build_matrix, _build_suggestion_actions, _build_suggestions,
    _build_train_rows,
)
from candidate_plan_dialog import CandidatePlanDialog
from domain import TripTarget
from query import candidate_and_waitlist_report


def _ticket(code, *, start="11:09", arrive="12:25", from_code="CWQ", to_code="SYQ",
            seats=None, seat_status=None, seat_types="OM9", can_buy="Y", secret="x",
            train_no=None, houbu_flag="0", button_text="预订", duration="01:16",
            houbu_seat_limit=""):
    seat_counts = {"二等座": 0, "一等座": 0, "特等座": 0}
    status = {"二等座": "无", "一等座": "无", "特等座": "无"}
    if seats:
        seat_counts.update(seats)
    if seat_status:
        status.update(seat_status)
    return {
        "train_no": train_no or ("5l000" + code),
        "train_code": code, "from_code": from_code, "to_code": to_code,
        "start_time": start, "arrive_time": arrive, "duration": duration,
        "can_buy": can_buy, "secret_str": secret, "button_text": button_text,
        "seats": seat_counts, "seat_status": status, "seat_types": seat_types,
        "houbu_train_flag": houbu_flag, "houbu_seat_limit": houbu_seat_limit,
    }


class _FakeBox:
    def __init__(self):
        self.text = ""
        self.state = "normal"

    def configure(self, **kwargs):
        if "state" in kwargs:
            self.state = kwargs["state"]

    def delete(self, *_args):
        self.text = ""

    def insert(self, _index, text):
        self.text += text


class ReadonlyCheckupDetailTest(unittest.TestCase):
    def _target(self, trains=("T3591",)):
        return TripTarget(
            "长沙", "邵阳", "CWQ", "SYQ", "2027-01-07",
            trains=trains, seats=("二等座", "一等座"), passengers=("张三",),
            depart_from="10:00", depart_to="12:59",
        )

    def _run(self, tickets, target=None):
        target = target or self._target()
        found, waitlist, report = candidate_and_waitlist_report(
            tickets, target.trains, target.seats,
            passenger_count=len(target.passengers), exclude_trains=target.exclude_trains,
            train_types=target.train_types,
            depart_from=target.depart_from, depart_to=target.depart_to,
            arrive_from=target.arrive_from, arrive_to=target.arrive_to,
            sort_by=target.sort_by,
        )
        presale = report.get("presale") or []
        matrix = _build_matrix(target, tickets, found, waitlist, presale, report)
        rows = _build_train_rows(target, tickets, found, waitlist, presale, report)
        suggestions = _build_suggestions(target, report)
        return found, waitlist, report, matrix, rows, suggestions

    def test_matrix_and_train_rows_include_concrete_train_count_and_reason(self):
        direct = _ticket("T3591", seats={"二等座": 16, "一等座": 0},
                         seat_status={"二等座": "有", "一等座": "无"})
        early = _ticket("K123", start="07:30", arrive="09:00",
                        seats={"二等座": 5}, seat_status={"二等座": "有"})
        late = _ticket("K456", start="13:30", arrive="15:00",
                       seats={"二等座": 9}, seat_status={"二等座": "有"})
        other = _ticket("T6291", start="11:30", arrive="12:50",
                        seats={"二等座": 0}, seat_status={"二等座": "候补"},
                        can_buy="N", secret="", houbu_flag="1")
        target = self._target(trains=("T3591", "K123", "K456"))
        found, waitlist, report, matrix, rows, suggestions = self._run(
            [direct, early, late, other], target
        )
        self.assertEqual(len(found), 1)
        cell = matrix[0]["seats"]["二等座"]
        self.assertIn("可购", cell)
        self.assertIn("T3591", cell)
        self.assertIn("余16张", cell)
        self.assertEqual(matrix[0]["seats"]["一等座"], "无票")
        self.assertEqual(matrix[0]["train_count"], 4)
        self.assertEqual(matrix[0]["matched_count"], 1)

        by_code = {row["train_code"]: row for row in rows}
        self.assertEqual(by_code["T3591"]["outcome"], "direct")
        self.assertEqual(by_code["T3591"]["verdict"], "可购命中")
        self.assertEqual(by_code["T3591"]["seats"]["二等座"], "可购·余16张")
        self.assertEqual(by_code["T3591"]["seats"]["一等座"], "无票")
        self.assertEqual(by_code["K123"]["outcome"], "removed")
        self.assertEqual(by_code["K123"]["reason"], "depart_time")
        self.assertIn("出发时间不在时间窗", by_code["K123"]["verdict"])
        self.assertEqual(by_code["K123"]["seats"]["二等座"], "余5张")
        self.assertEqual(by_code["T6291"]["reason"], "not_whitelisted")
        self.assertIn("不在优先车次列表", by_code["T6291"]["verdict"])
        self.assertEqual(by_code["T6291"]["seats"]["二等座"], "候补")

        self.assertEqual(by_code["T3591"], rows[0])  # 命中的车次排在最前
        joined = "\n".join(suggestions)
        self.assertIn("优先车次", joined)
        self.assertIn("限制排除了 1 趟", joined)
        self.assertIn("出发时间窗 10:00–12:59", joined)
        self.assertIn("K123 07:30", joined)

    def test_waitlist_train_shows_concrete_waitlist_cell(self):
        wait = _ticket("T6291", start="11:30", arrive="12:50",
                       seats={"二等座": 0}, seat_status={"二等座": "候补"},
                       can_buy="N", secret="", houbu_flag="1", seat_types="O")
        target = self._target(trains=("T6291",))
        found, waitlist, report, matrix, rows, suggestions = self._run([wait], target)
        self.assertEqual(len(found), 0)
        self.assertEqual(len(waitlist), 1)
        self.assertIn("候补", matrix[0]["seats"]["二等座"])
        self.assertIn("T6291", matrix[0]["seats"]["二等座"])
        self.assertEqual(rows[0]["outcome"], "waitlist")
        self.assertIn("可候补", rows[0]["verdict"])
        self.assertEqual(rows[0]["seats"]["二等座"], "候补")

    def test_dialog_conclusion_and_detail_text_are_actionable(self):
        direct = _ticket("T3591", seats={"二等座": 16}, seat_status={"二等座": "有"})
        other = _ticket("T6291", start="11:30", arrive="12:50",
                        seats={"二等座": 0}, seat_status={"二等座": "候补"},
                        can_buy="N", secret="", houbu_flag="1")
        found, waitlist, report, matrix, rows, suggestions = self._run([direct, other])
        result = {
            "train_rows": rows, "suggestions": suggestions,
            "waitlist_matches": len(waitlist), "presale_count": 0,
            "removed": report["removed"], "removed_labels": REASON_LABELS,
        }
        fake = SimpleNamespace(
            combos_box=_FakeBox(), target=self._target(),
            _plan_lines=["01. 候选组合示例"], list_title_var=SimpleNamespace(set=lambda value: None),
            _render_suggestion_actions=lambda actions: None,
        )
        conclusion = CandidatePlanDialog._conclusion_text(fake, result)
        self.assertIn("现在可购", conclusion)
        self.assertIn("T3591", conclusion)
        CandidatePlanDialog._render_detail(fake, result)
        text = fake.combos_box.text
        self.assertIn("只读查询车次明细", text)
        self.assertIn("T3591", text)
        self.assertIn("可购命中", text)
        self.assertIn("不在优先车次列表", text)
        self.assertIn("可调整项", text)
        self.assertIn("优先尝试的候选", text)

    def test_suggestion_actions_expose_applicable_kinds(self):
        direct = _ticket("T3591", seats={"二等座": 16}, seat_status={"二等座": "有"})
        early = _ticket("K123", start="07:30", arrive="09:00",
                        seats={"二等座": 5}, seat_status={"二等座": "有"})
        other = _ticket("T6291", start="11:30", arrive="12:50",
                        seats={"二等座": 0}, seat_status={"二等座": "候补"},
                        can_buy="N", secret="", houbu_flag="1")
        target = self._target(trains=("T3591", "K123"))
        _found, _waitlist, report, _matrix, _rows, _suggestions = self._run(
            [direct, early, other], target
        )
        actions = _build_suggestion_actions(target, report)
        self.assertEqual([a["kind"] for a in actions], ["clear_trains", "clear_depart"])
        self.assertTrue(all(a["label"].endswith("并重新体检") for a in actions))

    def test_apply_suggestion_updates_target_and_ui_and_rechecks(self):
        from unittest.mock import MagicMock

        class FakeVar:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        target = self._target(trains=("T3591", "K123"))
        logs = []
        app = SimpleNamespace(
            trains_var=FakeVar("T3591,K123"),
            time_mode_var=FakeVar("range"),
            depart_from_var=FakeVar("10:00"), depart_to_var=FakeVar("12:59"),
            arrive_from_var=FakeVar("11:00"), arrive_to_var=FakeVar("14:59"),
            train_type_vars={code: FakeVar(False) for code in ("GC", "D", "OTHER")},
            log=lambda message: logs.append(message),
            start_candidate_checkup=MagicMock(),
        )
        dialog = SimpleNamespace(app=app, target=target)
        CandidatePlanDialog._apply_suggestion(dialog, {"kind": "clear_trains"})
        self.assertEqual(dialog.target.trains, ())
        self.assertEqual(app.trains_var.get(), "")
        app.start_candidate_checkup.assert_called_once_with(dialog)

        CandidatePlanDialog._apply_suggestion(dialog, {"kind": "clear_depart"})
        self.assertEqual((dialog.target.depart_from, dialog.target.depart_to), ("00:00", "23:59"))
        self.assertEqual(app.depart_from_var.get(), "00:00")
        self.assertEqual(app.depart_to_var.get(), "23:59")

        CandidatePlanDialog._apply_suggestion(dialog, {"kind": "clear_arrive"})
        self.assertEqual((dialog.target.arrive_from, dialog.target.arrive_to), ("00:00", "23:59"))
        self.assertEqual(app.arrive_from_var.get(), "00:00")

        CandidatePlanDialog._apply_suggestion(dialog, {"kind": "enable_all_types"})
        from domain import TRAIN_TYPE_CODES
        self.assertEqual(dialog.target.train_types, tuple(TRAIN_TYPE_CODES))
        self.assertTrue(all(app.train_type_vars[c].get() for c in ("GC", "D", "OTHER")))
        self.assertEqual(app.start_candidate_checkup.call_count, 4)
        self.assertTrue(any("已按体检建议调整条件" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
