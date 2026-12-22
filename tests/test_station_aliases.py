# -*- coding: utf-8 -*-
import datetime
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import yaml

from app import App as DesktopApp, _build_target
from domain import (
    MODE_BUY, OUTCOME_ORDERED, TRAIN_TYPE_CODES, RunOutcome, RunnerJob, RuntimePolicy,
    TripTarget,
)
from engine import AccountRunner, CommitGate, CriticalTracker
from errors import ConfigError
from query import candidate_report, ticket_matches_route
from settings import load_config, resolve_station_codes
from station_rules import (
    StationAliasRules, parse_station_aliases, station_choices,
)
from state import OrderJournal


STATIONS = {
    "长沙": "CSQ",
    "长沙南": "CWQ",
    "长沙西": "RXQ",
    "邵阳": "SYQ",
    "邵阳北": "OVQ",
}


class DummyNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, text):
        self.messages.append((title, text))
        return True


class SimpleSession:
    pass


def _target(from_station, to_station, *, trains=(), passengers=("张三",)):
    return TripTarget(
        from_station, to_station, "", "", "2099-01-02",
        trains=tuple(trains), seats=("二等座",), passengers=tuple(passengers),
        max_retry=1,
    )


def _ticket(code, from_code, to_code, *, seats=("二等座",)):
    return {
        "train_code": code, "train_no": "T" + code, "secret_str": "secret-" + code,
        "from_code": from_code, "to_code": to_code, "start_time": "09:00",
        "arrive_time": "13:00", "duration": "04:00", "can_buy": "Y",
        "seats": {seat: 5 for seat in seats},
    }


class StationRulesTest(unittest.TestCase):
    def test_builtin_allowlist_is_explicit_and_endpoint_aware(self):
        rules = StationAliasRules.default()
        self.assertEqual(rules.aliases_for("departure", "长沙"), ("长沙南",))
        self.assertEqual(rules.aliases_for("arrival", "长沙"), ("长沙南",))
        self.assertEqual(rules.aliases_for("departure", "邵阳"), ())
        self.assertEqual(rules.aliases_for("arrival", "邵阳"), ())
        self.assertNotIn("邵阳北", str(rules))

    def test_custom_rule_can_disable_or_add_one_endpoint_only(self):
        rules = parse_station_aliases({"长沙": {"departure": []}})
        self.assertEqual(rules.aliases_for("departure", "长沙"), ())
        self.assertEqual(rules.aliases_for("arrival", "长沙"), ("长沙南",))
        rules = parse_station_aliases({"武汉": {"departure": ["武汉东"]}})
        self.assertEqual(rules.aliases_for("departure", "长沙"), ("长沙南",))
        self.assertEqual(rules.aliases_for("departure", "武汉"), ("武汉东",))
        self.assertEqual(rules.aliases_for("arrival", "武汉"), ())

    def test_invalid_alias_config_is_rejected(self):
        for raw in (
            {"长沙": {"departure": "长沙南"}},
            {"长沙": {"depature": ["长沙南"]}},
            {"长沙": {"departure": ["长沙"]}},
            {"长沙": {}},
        ):
            with self.assertRaises(ValueError):
                parse_station_aliases(raw)

    def test_station_choices_keep_primary_first(self):
        choices = station_choices(
            "长沙", "departure", StationAliasRules.default(), lambda name: STATIONS[name]
        )
        self.assertEqual(choices, (("长沙", "CSQ"), ("长沙南", "CWQ")))

    def test_multiple_station_names_are_merged_without_duplicate_codes(self):
        stations = {"广州南": "IZQ", "广州": "GZQ", "长沙": "CSQ", "长沙南": "CWQ"}
        choices = station_choices(
            "广州南, 广州", "departure", StationAliasRules.default(), stations.__getitem__
        )
        self.assertEqual(choices, (("广州南", "IZQ"), ("广州", "GZQ")))
        # “和/或”仅在整串不是合法站名时作为分隔符；呼和浩特不会被误拆。
        self.assertEqual(
            station_choices("广州南和广州", "departure", StationAliasRules.default(), stations.__getitem__),
            (("广州南", "IZQ"), ("广州", "GZQ")),
        )
        self.assertEqual(
            station_choices("呼和浩特", "departure", StationAliasRules.default(),
                            lambda name: {"呼和浩特": "HOH"}[name]),
            (("呼和浩特", "HOH"),),
        )

    def test_from_and_to_multi_station_options_form_cross_product(self):
        stations = {"广州南": "IZQ", "广州": "GZQ", "长沙": "CSQ", "长沙南": "CWQ"}
        target = resolve_station_codes(_target("广州南，广州", "长沙，长沙南"), stations)
        self.assertEqual(
            [item.label for item in target.route_options()],
            ["广州南→长沙", "广州南→长沙南", "广州→长沙", "广州→长沙南"],
        )


class RouteOptionTest(unittest.TestCase):
    def test_changsha_to_shaoyang_allows_changshanan_origin_but_not_shaoyangbei(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        options = target.route_options()
        self.assertEqual([item.label for item in options], ["长沙→邵阳", "长沙南→邵阳"])
        self.assertEqual([item.from_code for item in options], ["CSQ", "CWQ"])
        self.assertTrue(all(item.to_station == "邵阳" for item in options))
        self.assertTrue(all(item.to_code == "SYQ" for item in options))
        self.assertNotIn("邵阳北", [item.to_station for item in options])
        self.assertNotIn("OVQ", [item.to_code for item in options])

    def test_shaoyang_to_changsha_never_rewrites_origin_to_shaoyangbei(self):
        target = resolve_station_codes(_target("邵阳", "长沙"), STATIONS)
        options = target.route_options()
        self.assertEqual([item.label for item in options], ["邵阳→长沙", "邵阳→长沙南"])
        self.assertTrue(all(item.from_station == "邵阳" for item in options))
        self.assertTrue(all(item.from_code == "SYQ" for item in options))
        self.assertNotIn("邵阳北", [item.from_station for item in options])
        self.assertNotIn("OVQ", [item.from_code for item in options])

    def test_no_alias_is_inferred_for_unlisted_station(self):
        target = resolve_station_codes(_target("邵阳北", "长沙"), STATIONS)
        options = target.route_options()
        self.assertEqual([item.label for item in options], ["邵阳北→长沙", "邵阳北→长沙南"])
        self.assertTrue(all(item.from_code == "OVQ" for item in options))

    def test_ticket_row_codes_must_match_the_actual_route(self):
        self.assertTrue(ticket_matches_route({"from_code": "CWQ", "to_code": "SYQ"}, "CWQ", "SYQ"))
        self.assertFalse(ticket_matches_route({"from_code": "CSQ", "to_code": "OVQ"}, "CSQ", "SYQ"))
        self.assertFalse(ticket_matches_route({"from_code": "CWQ", "to_code": "OVQ"}, "CWQ", "SYQ"))
        self.assertFalse(ticket_matches_route({"from_code": "CWQ"}, "CWQ", "SYQ"))
        self.assertFalse(ticket_matches_route({}, "CWQ", "SYQ"))

    def test_desktop_target_builder_uses_same_whitelist(self):
        def snapshot(origin, destination):
            return {
                "from_station": origin, "to_station": destination,
                "train_date": (datetime.date.today() + datetime.timedelta(days=3)).strftime("%Y-%m-%d"),
                "trains": "", "exclude_trains": "", "seats": ["二等座"],
                "time_mode": "exact", "depart_enabled": False, "arrive_enabled": False,
                "selected_passengers": ["张三"], "passenger_ticket_labels": {},
                "train_types": list(TRAIN_TYPE_CODES),
                "interval": "4", "max_orders": 0,
            }

        forward, _ = _build_target(snapshot("长沙", "邵阳"), STATIONS, MODE_BUY)
        reverse, _ = _build_target(snapshot("邵阳", "长沙"), STATIONS, MODE_BUY)
        self.assertEqual(
            [item.label for item in forward.route_options()], ["长沙→邵阳", "长沙南→邵阳"]
        )
        self.assertEqual(
            [item.label for item in reverse.route_options()], ["邵阳→长沙", "邵阳→长沙南"]
        )


class AliasConfigTest(unittest.TestCase):
    def _cfg(self, station_aliases):
        raw = {
            "accounts": [],
            "targets": [{
                "from_station": "长沙", "to_station": "邵阳",
                "train_date": "2099-01-02",
            }],
            "runtime": {"poll_interval": 4.0},
            "station_aliases": station_aliases,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.yaml")
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump(raw, fh, allow_unicode=True)
            return load_config(path, today=datetime.date(2026, 1, 1))

    def test_station_aliases_are_loaded_and_merged(self):
        cfg = self._cfg({"长沙": {"departure": []}})
        self.assertEqual(cfg.station_aliases.aliases_for("departure", "长沙"), ())
        self.assertEqual(cfg.station_aliases.aliases_for("arrival", "长沙"), ("长沙南",))

    def test_invalid_station_aliases_raise_config_error(self):
        with self.assertRaises(ConfigError):
            self._cfg({"长沙": {"unknown": ["长沙南"]}})


class EngineAliasRoutingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = OrderJournal(os.path.join(self.tmp.name, "orders.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def _runner(self, target, notifier=None):
        job = RunnerJob("测试账号", "cookie", target, MODE_BUY)
        return AccountRunner(
            job,
            RuntimePolicy(poll_interval=3.0, order_wait_timeout=1.0),
            notifier or DummyNotifier(),
            self.journal, CommitGate(True), CriticalTracker(), threading.Event(),
            session_factory=lambda cookie: SimpleSession(),
        )

    def _run_loop(self, target, query_side_effect):
        runner = self._runner(target)
        runner._execute_order = MagicMock(return_value=RunOutcome(
            OUTCOME_ORDERED, order_ids=("E1",), run_id=1,
        ))
        query_mock = MagicMock(side_effect=query_side_effect)
        with patch.multiple(
            "engine",
            discover_query_path=MagicMock(return_value="https://example.invalid/query"),
            query=query_mock,
        ):
            outcome = runner._poll_loop(SimpleSession())
        return runner, query_mock, outcome

    def test_forward_rogue_shaoyangbei_row_is_dropped_then_changshanan_fallback_used(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        rogue = _ticket("G99", "CSQ", "OVQ")       # 声称长沙→邵阳北：必须丢弃
        valid = _ticket("G2", "CWQ", "SYQ")        # 白名单允许的长沙南→邵阳
        runner, query_mock, outcome = self._run_loop(
            target, [([rogue], ""), ([valid], "")]
        )
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        codes = [
            (call.args[2], call.args[3]) for call in query_mock.call_args_list
        ]
        self.assertEqual(codes, [("CSQ", "SYQ"), ("CWQ", "SYQ")])
        route = runner._execute_order.call_args.kwargs["route"]
        self.assertEqual(route.label, "长沙南→邵阳")
        hit = runner._execute_order.call_args.args[1]
        self.assertEqual(hit["train_code"], "G2")

    def test_reverse_shaoyangbei_origin_is_dropped_and_origin_stays_shaoyang(self):
        target = resolve_station_codes(_target("邵阳", "长沙"), STATIONS)
        rogue = _ticket("G99", "OVQ", "CSQ")       # 邵阳北→长沙：必须丢弃
        valid = _ticket("G3", "SYQ", "CWQ")        # 白名单允许的邵阳→长沙南
        runner, query_mock, outcome = self._run_loop(
            target, [([rogue], ""), ([valid], "")]
        )
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        codes = [
            (call.args[2], call.args[3]) for call in query_mock.call_args_list
        ]
        self.assertEqual(codes, [("SYQ", "CSQ"), ("SYQ", "CWQ")])
        self.assertNotIn("OVQ", [code for pair in codes for code in pair])
        route = runner._execute_order.call_args.kwargs["route"]
        self.assertEqual(route.label, "邵阳→长沙南")
        self.assertEqual(route.from_code, "SYQ")

    def test_all_allowed_station_pairs_are_aggregated_without_duplicates(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        # 12306 按城市组合返回时，同一次查询里可能同时出现多个实际站点组合。
        mixed = [
            _ticket("T6247", "CWQ", "SYQ"),
            _ticket("T6293", "CWQ", "SYQ"),
            _ticket("G600", "CSQ", "SYQ"),
            _ticket("G99", "CWQ", "OVQ"),
        ]
        mixed[0]["start_time"], mixed[0]["arrive_time"] = "06:55", "08:13"
        mixed[1]["start_time"], mixed[1]["arrive_time"] = "06:50", "08:20"
        mixed[2]["start_time"], mixed[2]["arrive_time"] = "09:00", "10:30"
        mixed[3]["start_time"], mixed[3]["arrive_time"] = "07:07", "08:00"
        runner, query_mock, outcome = self._run_loop(
            target, [([dict(t) for t in mixed], ""), ([dict(t) for t in mixed], "")]
        )
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        self.assertEqual(query_mock.call_count, 2)
        route = runner._execute_order.call_args.kwargs["route"]
        self.assertEqual(route.label, "长沙南→邵阳")
        hit = runner._execute_order.call_args.args[1]
        self.assertEqual(hit["train_code"], "T6293")  # 06:50 是允许站点中最早的可购车次

    def test_earlier_fallback_station_candidate_is_not_ignored_when_primary_also_has_one(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        primary = _ticket("G600", "CSQ", "SYQ")
        primary["start_time"] = "09:00"
        fallback = _ticket("G2", "CWQ", "SYQ")
        fallback["start_time"] = "07:00"
        runner, query_mock, outcome = self._run_loop(
            target, [([primary], ""), ([fallback], "")]
        )
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        hit = runner._execute_order.call_args.args[1]
        self.assertEqual(hit["train_code"], "G2")
        self.assertEqual(runner._execute_order.call_args.kwargs["route"].label, "长沙南→邵阳")

    def test_duplicate_rows_with_different_secret_use_the_matching_query_copy(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        primary_copy = _ticket("T6247", "CWQ", "SYQ")
        primary_copy["secret_str"] = "secret-from-changsha-query"
        exact_copy = _ticket("T6247", "CWQ", "SYQ")
        exact_copy["secret_str"] = "secret-from-changshanan-query"
        runner, query_mock, outcome = self._run_loop(
            target, [([primary_copy], ""), ([exact_copy], "")]
        )
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        hit = runner._execute_order.call_args.args[1]
        self.assertEqual(hit["secret_str"], "secret-from-changshanan-query")
        self.assertEqual(runner._execute_order.call_args.kwargs["route"].label, "长沙南→邵阳")

    def test_order_submit_and_notifications_use_actual_whitelisted_stations(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        notifier = DummyNotifier()
        runner = self._runner(target, notifier)
        route = target.route_options()[1]
        self.assertEqual(route.label, "长沙南→邵阳")
        patches = {
            "query_unfinished_ids": MagicMock(return_value={"OLD"}),
            "submit_request": MagicMock(return_value={"status": True}),
            "init_dc": MagicMock(return_value={
                "token": "TOKEN", "key_check_isChange": "K",
                "leftTicketStr": "L", "train_location": "H", "ypInfoDetail": "Y",
            }),
            "list_passengers": MagicMock(return_value=[{"passenger_name": "张三"}]),
            "match_passengers": MagicMock(return_value=[{"passenger_name": "张三"}]),
            "build_passenger_strings": MagicMock(return_value=("ticket", "old")),
            "check_order": MagicMock(return_value={"isCheckOrderInfo": "Y"}),
            "queue_count": MagicMock(return_value={"countT": "0"}),
            "confirm": MagicMock(return_value=True),
            "wait_order": MagicMock(return_value="E900"),
        }
        hit = _ticket("G2", "CWQ", "SYQ")
        with patch.multiple("engine", **patches):
            outcome = runner._execute_order(SimpleSession(), hit, "二等座", route=route)
        self.assertEqual(outcome.kind, OUTCOME_ORDERED)
        submit_args = patches["submit_request"].call_args.args
        self.assertEqual(submit_args[3], "长沙南")
        self.assertEqual(submit_args[4], "邵阳")
        self.assertIn("长沙南→邵阳", notifier.messages[0][1])


class CandidateDiagnosticsTest(unittest.TestCase):
    def test_type_filter_explains_why_t_trains_are_missing(self):
        ticket = _ticket("T6247", "CWQ", "SYQ")
        ticket["start_time"], ticket["arrive_time"] = "06:55", "08:13"
        found, report = candidate_report(
            [ticket], train_types=("GC", "D"), passenger_count=1,
            depart_from="06:55", depart_to="06:55",
            arrive_from="08:13", arrive_to="08:13",
        )
        self.assertEqual(found, [])
        self.assertEqual(report["removed"]["train_type"], 1)
        self.assertEqual(report["examples"]["train_type"], [
            {"train_code": "T6247", "train_type": "OTHER"},
        ])
        found, report = candidate_report(
            [ticket], train_types=("GC", "D", "OTHER"), passenger_count=1,
            depart_from="06:55", depart_to="06:55",
            arrive_from="08:13", arrive_to="08:13",
        )
        self.assertEqual([(item["train_code"], seat) for item, seat in found], [("T6247", "二等座")])
        self.assertEqual(report["removed"]["train_type"], 0)

    def test_time_and_seat_filters_are_reported(self):
        late = _ticket("G1", "CSQ", "SYQ")
        late["start_time"], late["arrive_time"] = "23:30", "23:59"
        short = _ticket("G2", "CSQ", "SYQ")
        short["seats"] = {"二等座": 1}
        found, report = candidate_report(
            [late, short], seats=["二等座"], passenger_count=2,
            train_types=("GC", "D", "OTHER"),
            depart_from="00:00", depart_to="23:00",
            arrive_from="00:00", arrive_to="23:59",
        )
        self.assertEqual(found, [])
        self.assertEqual(report["removed"]["depart_time"], 1)
        self.assertEqual(report["removed"]["seat_or_inventory"], 1)

    def test_empty_preview_message_names_trains_and_time_mode(self):
        target = resolve_station_codes(_target("长沙", "邵阳"), STATIONS)
        report = {
            "time_mode": "exact", "total": 2, "unique_rows": 3,
            "station_ignored": 1, "route_labels": ["长沙→邵阳", "长沙南→邵阳"],
            "allowed_types": ["D", "GC"],
            "examples": {"train_type": [{"train_code": "T6247", "train_type": "OTHER"}]},
            "removed": {"train_type": 2},
            "time_windows": {
                "depart_from": "06:55", "depart_to": "06:55",
                "arrive_from": "08:13", "arrive_to": "08:13",
            },
        }
        text = DesktopApp._preview_empty_detail(target, report)
        self.assertIn("T6247（普速/其他）", text)
        self.assertIn("当前未勾选：普速/其他", text)
        self.assertIn("具体时刻", text)
        self.assertIn("不是出发时段的起止边界", text)
        self.assertIn("不代表 12306 上全天没有票", text)


if __name__ == "__main__":
    unittest.main()
