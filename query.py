# -*- coding: utf-8 -*-
"""余票查询、单行容错解析与车次/席别选择。"""
from __future__ import annotations

import logging
import re
import urllib.parse
from urllib.parse import urljoin

from errors import AuthExpired, ProtocolChanged, RateLimited
from session import RailSession, looks_like_login, read_json, read_html

logger = logging.getLogger("ticket12306.query")

QUERY_BASE = "https://kyfw.12306.cn/otn/"
QUERY_URL = QUERY_BASE + "leftTicket/query"
INIT_URL = QUERY_BASE + "leftTicket/init"

SEAT_FIELDS = {
    "高级软卧": 21,
    "软卧": 23,
    "动卧": 33,
    "硬卧": 28,
    "软座": 24,
    "硬座": 29,
    "无座": 26,
    "特等座": 25,
    "二等座": 30,
    "一等座": 31,
    "商务座": 32,
}

IDX = {
    "secret_str": 0,
    "button_text": 1,
    "train_no": 2,
    "train_code": 3,
    "from_code": 6,
    "to_code": 7,
    "start_time": 8,
    "arrive_time": 9,
    "duration": 10,
    "can_buy": 11,
    "train_date": 13,
    "location_code": 15,
    "from_no": 16,
    "to_no": 17,
    "seat_types": 35,
}


class RowFormatError(ValueError):
    pass


def resolve_query_url(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://")):
        return text
    return urljoin(QUERY_BASE, text.lstrip("/"))


def discover_query_path(sess: RailSession) -> str:
    resp = sess.get(INIT_URL, priority="background")
    html = read_html(resp, "余票初始化页")
    match = re.search(r"CLeftTicketUrl\s*=\s*['\"]([^'\"]+)['\"]", html)
    if not match:
        if looks_like_login(resp, html):
            raise AuthExpired("余票初始化页返回登录页面，登录态已失效")
        raise ProtocolChanged("初始化页未找到 CLeftTicketUrl，查询接口结构可能已变化")
    resolved = resolve_query_url(match.group(1))
    if not resolved:
        raise ProtocolChanged("初始化页返回了空的查询路径")
    return resolved


def _to_int(text: str) -> int:
    if not text:
        return 0
    if text in ("有", "充足"):
        return 999
    if text.isdigit():
        return int(text)
    return 0


def parse_row(row: str) -> dict:
    if not isinstance(row, str):
        raise RowFormatError("行类型不是字符串")
    fields = row.split("|")
    needed = max(IDX.values())
    if len(fields) <= needed:
        raise RowFormatError("字段数不足: %d < %d" % (len(fields), needed + 1))

    def get(name: str, default: str = "") -> str:
        index = IDX[name]
        return fields[index] if index < len(fields) else default

    if not get("train_code") or not get("train_no"):
        raise RowFormatError("缺少车次或车次编号")
    item = {
        "secret_str": urllib.parse.unquote(get("secret_str")),
        "train_no": get("train_no"),
        "train_code": get("train_code"),
        "from_code": get("from_code"),
        "to_code": get("to_code"),
        "start_time": get("start_time"),
        "arrive_time": get("arrive_time"),
        "duration": get("duration"),
        "can_buy": get("can_buy"),
        "location_code": get("location_code"),
        "from_no": get("from_no"),
        "to_no": get("to_no"),
        "seat_types": get("seat_types"),
        "seats": {},
    }
    for name, index in SEAT_FIELDS.items():
        item["seats"][name] = _to_int(fields[index]) if index < len(fields) else 0
    return item


def query(sess: RailSession, train_date: str, from_code: str, to_code: str,
          url: str | None = None):
    """返回 (tickets, c_url)。单行损坏只跳过该行；登录/限流异常继续上抛。"""
    target = resolve_query_url(url or QUERY_URL)
    params = {
        "leftTicketDTO.train_date": train_date,
        "leftTicketDTO.from_station": from_code,
        "leftTicketDTO.to_station": to_code,
        "purpose_codes": "ADULT",
    }
    resp = sess.get(target, params=params, priority="background")
    payload = read_json(resp, "余票查询")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RateLimited("余票查询没有返回有效数据，可能被限流或查询地址失效")
    raw_rows = data.get("result")
    if raw_rows is None:
        raise RateLimited("余票查询结果为空，可能被限流")
    if not isinstance(raw_rows, list):
        raise ProtocolChanged("余票查询的 result 字段不是列表")

    tickets = []
    bad_rows = 0
    for index, row in enumerate(raw_rows):
        if not row:
            continue
        try:
            tickets.append(parse_row(row))
        except RowFormatError as exc:
            bad_rows += 1
            logger.warning("余票结果第 %d 行格式异常，已跳过：%s", index + 1, exc)
    if raw_rows and not tickets and bad_rows:
        raise ProtocolChanged("余票结果全部解析失败，共 %d 行" % bad_rows)
    return tickets, str(data.get("c_url") or "")


def ticket_matches_route(ticket: dict, from_code: str, to_code: str) -> bool:
    """严格校验余票行的实际上/下车站电报码，缺失或不一致一律不进入候选。"""
    actual_from = str(ticket.get("from_code") or "").strip().upper()
    actual_to = str(ticket.get("to_code") or "").strip().upper()
    expected_from = str(from_code or "").strip().upper()
    expected_to = str(to_code or "").strip().upper()
    return bool(
        actual_from and actual_to and expected_from and expected_to
        and actual_from == expected_from and actual_to == expected_to
    )


def ticket_row_key(ticket: dict) -> tuple:
    """同一车次同一实际到发站行的去重键；不包含会随查询入口变化的 secret_str。"""
    return (
        str(ticket.get("train_no") or ""),
        str(ticket.get("train_code") or "").upper(),
        str(ticket.get("from_code") or "").upper(),
        str(ticket.get("to_code") or "").upper(),
        str(ticket.get("start_time") or ""),
        str(ticket.get("arrive_time") or ""),
        str(ticket.get("duration") or ""),
    )


def train_type_key(train_code: str) -> str:
    """把车次归类为高铁/城际、动车、普速/其他。"""
    initial = str(train_code or "").strip().upper()[:1]
    if initial in ("G", "C"):
        return "GC"
    if initial == "D":
        return "D"
    return "OTHER"


def _clock_minutes(value: str):
    try:
        text = str(value or "").strip()
        hour_text, minute_text = text.split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
        if hour < 0 or minute < 0 or minute > 59:
            return None
        return hour * 60 + minute
    except (TypeError, ValueError):
        return None


def _within_window(value: str, low: str, high: str) -> bool:
    current = _clock_minutes(value)
    start = _clock_minutes(low)
    end = _clock_minutes(high)
    if current is None or start is None or end is None:
        return False
    return start <= current <= end


def _ticket_sort_key(ticket: dict, sort_by: str):
    start = _clock_minutes(ticket.get("start_time"))
    arrive = _clock_minutes(ticket.get("arrive_time"))
    duration = _clock_minutes(ticket.get("duration"))
    large = 10 ** 9
    start = large if start is None else start
    arrive = large if arrive is None else arrive
    duration = large if duration is None else duration
    if sort_by == "departure_desc":
        return (large if start == large else -start,)
    if sort_by == "arrival_asc":
        return (arrive, start)
    if sort_by == "duration_asc":
        return (duration, start)
    return (start, arrive)


def candidate_report(
    tickets: list[dict],
    trains=None,
    seats=None,
    passenger_count: int = 1,
    *,
    exclude_trains=None,
    train_types=None,
    depart_from: str = "00:00",
    depart_to: str = "23:59",
    arrive_from: str = "00:00",
    arrive_to: str = "23:59",
    sort_by: str = "departure_asc",
):
    """按用户偏好筛选，并返回每个过滤环节淘汰的数量与少量样例。

    返回 (results, report)。results 与旧 list_candidates 完全一致；
    report 用于界面在“没有票”时说明是哪一层条件把车次过滤掉了。
    """
    whitelist = [str(code).upper() for code in (trains or [])]
    excluded = {str(code).upper() for code in (exclude_trains or [])}
    allowed_types = set(train_types) if train_types else None
    seat_order = list(seats or ["二等座"])
    required = max(1, int(passenger_count or 1))
    removed = {
        "not_whitelisted": 0,
        "excluded_trains": 0,
        "train_type": 0,
        "not_bookable": 0,
        "missing_secret": 0,
        "depart_time": 0,
        "arrive_time": 0,
        "seat_or_inventory": 0,
    }
    examples = {
        "train_type": [],
        "depart_time": [],
        "arrive_time": [],
        "seat_or_inventory": [],
    }

    def add_example(key: str, item: dict):
        bucket = examples[key]
        if any(existing.get("train_code") == item.get("train_code") for existing in bucket):
            return
        if len(bucket) < 3:
            bucket.append(item)

    if whitelist:
        by_code: dict[str, list[dict]] = {}
        for ticket in tickets:
            by_code.setdefault(str(ticket.get("train_code", "")).upper(), []).append(ticket)
        ordered = [ticket for code in whitelist for ticket in by_code.get(code, [])]
        removed["not_whitelisted"] = len(tickets) - len(ordered)
    else:
        ordered = sorted(tickets, key=lambda ticket: _ticket_sort_key(ticket, sort_by))

    results: list[tuple[dict, str]] = []
    for ticket in ordered:
        code = str(ticket.get("train_code", "")).upper()
        if code in excluded:
            removed["excluded_trains"] += 1
            continue
        type_key = train_type_key(code)
        if allowed_types is not None and type_key not in allowed_types:
            removed["train_type"] += 1
            add_example("train_type", {"train_code": code, "train_type": type_key})
            continue
        if str(ticket.get("can_buy", "")).lower() != "y":
            removed["not_bookable"] += 1
            continue
        if not ticket.get("secret_str"):
            removed["missing_secret"] += 1
            continue
        if (depart_from, depart_to) != ("00:00", "23:59"):
            if not _within_window(ticket.get("start_time", ""), depart_from, depart_to):
                removed["depart_time"] += 1
                add_example("depart_time", {
                    "train_code": code, "start_time": ticket.get("start_time", ""),
                })
                continue
        if (arrive_from, arrive_to) != ("00:00", "23:59"):
            if not _within_window(ticket.get("arrive_time", ""), arrive_from, arrive_to):
                removed["arrive_time"] += 1
                add_example("arrive_time", {
                    "train_code": code, "arrive_time": ticket.get("arrive_time", ""),
                })
                continue
        seat_counts = ticket.get("seats") or {}
        matched_seats = []
        for seat in seat_order:
            if int(seat_counts.get(seat, 0) or 0) >= required:
                matched_seats.append(seat)
        if not matched_seats:
            removed["seat_or_inventory"] += 1
            add_example("seat_or_inventory", {
                "train_code": code,
                "available": {
                    seat: int(seat_counts.get(seat, 0) or 0)
                    for seat in seat_order
                },
            })
            continue
        for seat in matched_seats:
            results.append((ticket, seat))
    report = {
        "total": len(tickets),
        "candidate_rows": len(results),
        "removed": removed,
        "examples": examples,
        "required_passengers": required,
        "seat_order": seat_order,
        "allowed_types": sorted(allowed_types) if allowed_types is not None else None,
        "time_windows": {
            "depart_from": depart_from, "depart_to": depart_to,
            "arrive_from": arrive_from, "arrive_to": arrive_to,
        },
    }
    return results, report


def list_candidates(
    tickets: list[dict],
    trains=None,
    seats=None,
    passenger_count: int = 1,
    **preferences,
):
    """按用户偏好返回所有可购的 (ticket, seat) 组合，顺序即优先级。"""
    return candidate_report(
        tickets, trains, seats, passenger_count=passenger_count, **preferences
    )[0]


def pick(
    tickets: list[dict],
    trains=None,
    seats=None,
    passenger_count: int = 1,
    **preferences,
):
    """按车次白名单顺序、席别优先序、时间/类型/排序偏好选择首个可购组合。"""
    matches = list_candidates(
        tickets, trains, seats, passenger_count=passenger_count, **preferences
    )
    return matches[0] if matches else (None, None)
