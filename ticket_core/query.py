# -*- coding: utf-8 -*-
"""余票查询、单行容错解析与车次/席别选择。"""
from __future__ import annotations

import logging
import re
import urllib.parse
from urllib.parse import urljoin

from domain import SEAT_CODE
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
    "exchange_train_flag": 36,
    "houbu_train_flag": 37,
    "houbu_seat_limit": 38,
}

WAITLIST_EMPTY_SEAT_STATES = frozenset(("", "无", "--", "0", "*"))


class RowFormatError(ValueError):
    pass


def resolve_query_url(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(text)
        host = (parsed.hostname or "").lower()
        # 查询地址来自 12306 初始化页；只允许官方 HTTPS 域名，防止响应被劫持后把带凭据的
        # 查询请求引向第三方（Cookie 已绑定 .12306.cn 域，这里再加一层显式白名单）。
        if parsed.scheme != "https" or not (host == "12306.cn" or host.endswith(".12306.cn")):
            raise ProtocolChanged("查询地址不在 12306 官方 HTTPS 白名单内，已拒绝使用")
        return text
    resolved = urljoin(QUERY_BASE, text.lstrip("/"))
    parsed = urllib.parse.urlsplit(resolved)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "12306.cn" or host.endswith(".12306.cn")):
        raise ProtocolChanged("查询地址不在 12306 官方 HTTPS 白名单内，已拒绝使用")
    return resolved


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
        "button_text": get("button_text"),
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
        "exchange_train_flag": get("exchange_train_flag"),
        "houbu_train_flag": get("houbu_train_flag"),
        "houbu_seat_limit": get("houbu_seat_limit"),
        "seats": {},
        "seat_status": {},
    }
    for name, index in SEAT_FIELDS.items():
        raw = fields[index] if index < len(fields) else ""
        item["seat_status"][name] = raw
        item["seats"][name] = _to_int(raw)
    return item


def seat_waitlist_available(ticket: dict, seat: str) -> bool:
    """判断某车次席别是否可由 12306 候补，仅做识别，不提交任何候补请求。

    兼容两种线上返回：席别原值直接为“候补”，或 `houbu_train_flag=1` 且该席别
    当前无票、仍属于车次席别类型且不在 `houbu_seat_limit`（候补已满席别）中。
    """
    button = str(ticket.get("button_text") or "")
    if any(marker in button for marker in ("停运", "暂停", "维护")):
        return False
    raw_status = str((ticket.get("seat_status") or {}).get(seat, "")).strip()
    if raw_status == "候补":
        return True
    if raw_status not in WAITLIST_EMPTY_SEAT_STATES:
        return False
    if str(ticket.get("houbu_train_flag") or "").strip() != "1":
        return False
    code = str(SEAT_CODE.get(seat) or "").strip()
    if not code:
        return False
    seat_types = str(ticket.get("seat_types") or "")
    if not seat_types or code not in seat_types:
        return False
    limit = str(ticket.get("houbu_seat_limit") or "")
    if code in limit:
        return False
    return True


def sale_time_text(ticket: dict) -> str:
    """从 12306 button_text 提取官方起售时间，返回 HH:MM；解析失败返回空串。"""
    text = str(ticket.get("button_text") or "").strip()
    if not text:
        return ""
    match = re.search(r"(\d{1,2})\s*[点:：]\s*(\d{1,2})\s*分?\s*起售", text)
    if not match:
        match = re.search(r"(\d{1,2})\s*[点:：]\s*(\d{1,2})\s*分", text)
    if not match:
        return ""
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return "%02d:%02d" % (hour, minute)


def is_presale_ticket(ticket: dict) -> bool:
    """是否为已排班但尚未到出发站起售时间的车次（未起售）。"""
    if str(ticket.get("can_buy") or "").strip().upper() == "IS_TIME_NOT_BUY":
        return True
    text = str(ticket.get("button_text") or "")
    return "起售" in text and ("点" in text or ":" in text or "：" in text)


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


class RouteTicketCollector:
    """一轮多站点查询的合并、去重与请求去重器。

    12306 会按城市组合一次返回多个实际到发站行。只读模式（``dedupe_queries=True``，
    用于监控和预览）下，如果高优先级站点组合的响应已经包含某个白名单组合的实际行，
    本轮就不再重复请求同一城市对；购买/校验/开售模式关闭请求级去重，逐组合查询以
    取得匹配该实际到发站组合的 ``secretStr``。黑名单外实际站点行始终丢弃。
    """

    def __init__(self, route_options, *, dedupe_queries: bool = True):
        self.route_options = tuple(route_options)
        self.dedupe_queries = bool(dedupe_queries)
        self.allowed_routes = {
            (option.from_code.upper(), option.to_code.upper()): option
            for option in self.route_options
        }
        self.collected: dict[tuple, tuple[dict, bool]] = {}
        self.seen_rows: set[tuple] = set()
        self.covered_routes: set[tuple[str, str]] = set()
        self.queried_routes: list[tuple[str, str]] = []
        self.ignored_count = 0
        self.duplicate_rows = 0

    @staticmethod
    def _pair(option_or_ticket) -> tuple[str, str]:
        if hasattr(option_or_ticket, "from_code"):
            left, right = option_or_ticket.from_code, option_or_ticket.to_code
        else:
            left, right = option_or_ticket.get("from_code"), option_or_ticket.get("to_code")
        return str(left or "").strip().upper(), str(right or "").strip().upper()

    def pending_routes(self):
        """按优先级返回本轮尚未查询、也未被前序响应覆盖的组合。"""
        return [
            option for option in self.route_options
            if not (self.dedupe_queries and self._pair(option) in self.covered_routes)
            and self._pair(option) not in self.queried_routes
        ]

    def add(self, queried_route, tickets):
        queried_pair = self._pair(queried_route)
        self.queried_routes.append(queried_pair)
        for ticket in tickets:
            actual_pair = self._pair(ticket)
            identity = ticket_row_key(ticket)
            first_seen = identity not in self.seen_rows
            if not first_seen:
                self.duplicate_rows += 1
            self.seen_rows.add(identity)
            if actual_pair not in self.allowed_routes:
                if first_seen:
                    self.ignored_count += 1
                continue
            # 查询级覆盖只用于不产生订单的只读模式：购买/校验模式下，备用站点的
            # secretStr 必须来自匹配该实际到发站组合的查询副本，不能省略该请求。
            if self.dedupe_queries:
                self.covered_routes.add(actual_pair)
            prefer_this_row = queried_pair == actual_pair
            existing = self.collected.get(identity)
            if existing is None or (prefer_this_row and not existing[1]):
                self.collected[identity] = (ticket, prefer_this_row)

    def skipped_routes(self):
        """被前序响应覆盖而无需重复请求的组合（不含已查询的自身）。"""
        if not self.dedupe_queries:
            return []
        return [
            option for option in self.route_options
            if self._pair(option) in self.covered_routes
            and self._pair(option) not in self.queried_routes
        ]

    def tickets(self) -> list[dict]:
        return [ticket for ticket, _preferred in self.collected.values()]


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
    """按用户偏好筛选直接可购票，并附带只读的官方候补识别结果。"""
    results, _waitlist, report = candidate_and_waitlist_report(
        tickets, trains, seats, passenger_count,
        exclude_trains=exclude_trains, train_types=train_types,
        depart_from=depart_from, depart_to=depart_to,
        arrive_from=arrive_from, arrive_to=arrive_to, sort_by=sort_by,
    )
    return results, report


def candidate_and_waitlist_report(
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
    """返回 (可直接购买组合, 官方候补候选, 过滤报告)。

    候补候选只做识别和引导，不会进入自动下单；它沿用同一套车次/类型/时间窗
    过滤，但要求该席别当前没有足够余票且 12306 返回明确支持候补。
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
        "not_bookable": [],
    }
    decisions: list[dict] = []

    def note_decision(ticket: dict, outcome: str, reason: str = ""):
        decisions.append({
            "row_key": ticket_row_key(ticket),
            "train_code": str(ticket.get("train_code") or ""),
            "from_code": str(ticket.get("from_code") or "").upper(),
            "to_code": str(ticket.get("to_code") or "").upper(),
            "start_time": str(ticket.get("start_time") or ""),
            "arrive_time": str(ticket.get("arrive_time") or ""),
            "outcome": str(outcome),
            "reason": str(reason),
        })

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
        whitelist_codes = set(whitelist)
        for ticket in tickets:
            if str(ticket.get("train_code", "")).upper() not in whitelist_codes:
                note_decision(ticket, "removed", "not_whitelisted")
    else:
        ordered = sorted(tickets, key=lambda ticket: _ticket_sort_key(ticket, sort_by))

    results: list[tuple[dict, str]] = []
    waitlist_results: list[tuple[dict, str]] = []
    presale_results: list[dict] = []
    for ticket in ordered:
        code = str(ticket.get("train_code", "")).upper()
        if code in excluded:
            removed["excluded_trains"] += 1
            note_decision(ticket, "removed", "excluded_trains")
            continue
        type_key = train_type_key(code)
        if allowed_types is not None and type_key not in allowed_types:
            removed["train_type"] += 1
            add_example("train_type", {"train_code": code, "train_type": type_key})
            note_decision(ticket, "removed", "train_type")
            continue
        if (depart_from, depart_to) != ("00:00", "23:59"):
            if not _within_window(ticket.get("start_time", ""), depart_from, depart_to):
                removed["depart_time"] += 1
                add_example("depart_time", {
                    "train_code": code, "start_time": ticket.get("start_time", ""),
                })
                note_decision(ticket, "removed", "depart_time")
                continue
        if (arrive_from, arrive_to) != ("00:00", "23:59"):
            if not _within_window(ticket.get("arrive_time", ""), arrive_from, arrive_to):
                removed["arrive_time"] += 1
                add_example("arrive_time", {
                    "train_code": code, "arrive_time": ticket.get("arrive_time", ""),
                })
                note_decision(ticket, "removed", "arrive_time")
                continue
        if is_presale_ticket(ticket):
            raw_statuses = ticket.get("seat_status") or {}
            presale_seats = [
                seat for seat in seat_order
                if str(raw_statuses.get(seat, "")).strip() == "*"
            ]
            if presale_seats:
                presale_results.append({
                    "ticket": ticket,
                    "train_code": str(ticket.get("train_code") or ""),
                    "start_time": str(ticket.get("start_time") or ""),
                    "arrive_time": str(ticket.get("arrive_time") or ""),
                    "sale_time": sale_time_text(ticket),
                    "button_text": str(ticket.get("button_text") or ""),
                    "seats": presale_seats,
                    "from_code": str(ticket.get("from_code") or ""),
                    "to_code": str(ticket.get("to_code") or ""),
                })
                note_decision(ticket, "presale", "presale")
                continue
        seat_counts = ticket.get("seats") or {}
        raw_statuses = ticket.get("seat_status") or {}
        matched_seats = []
        waitlist_seats = []
        for seat in seat_order:
            direct_count = int(seat_counts.get(seat, 0) or 0)
            raw_status = str(raw_statuses.get(seat, "")).strip()
            if direct_count >= required:
                matched_seats.append(seat)
                continue
            # 只有明确无票/候补才提示候补；有余票但不够全部乘车人时情形不确定。
            if raw_status not in (WAITLIST_EMPTY_SEAT_STATES | {"候补"}):
                continue
            if seat_waitlist_available(ticket, seat):
                waitlist_seats.append(seat)
        for seat in waitlist_seats:
            waitlist_results.append((ticket, seat))
        bookable = str(ticket.get("can_buy", "")).lower() == "y"
        has_secret = bool(ticket.get("secret_str"))
        if not bookable:
            removed["not_bookable"] += 1
            add_example("not_bookable", {
                "train_code": code,
                "start_time": ticket.get("start_time", ""),
                "button_text": str(ticket.get("button_text", "") or "").strip(),
            })
            if waitlist_seats:
                note_decision(ticket, "waitlist", "")
            else:
                note_decision(ticket, "removed", "not_bookable")
        elif not has_secret:
            removed["missing_secret"] += 1
            if waitlist_seats:
                note_decision(ticket, "waitlist", "")
            else:
                note_decision(ticket, "removed", "missing_secret")
        elif not matched_seats:
            removed["seat_or_inventory"] += 1
            add_example("seat_or_inventory", {
                "train_code": code,
                "available": {
                    seat: int(seat_counts.get(seat, 0) or 0)
                    for seat in seat_order
                },
            })
            if waitlist_seats:
                note_decision(ticket, "waitlist", "")
            else:
                note_decision(ticket, "removed", "seat_or_inventory")
        else:
            for seat in matched_seats:
                results.append((ticket, seat))
            note_decision(ticket, "direct", "")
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
        "waitlist": {
            "candidates": len(waitlist_results),
            "trains": len({str(ticket.get("train_code", "")).upper() for ticket, _ in waitlist_results}),
        },
        "waitlist_examples": [
            {
                "train_code": ticket.get("train_code", ""),
                "start_time": ticket.get("start_time", ""),
                "seat": seat,
                "from_code": ticket.get("from_code", ""),
                "to_code": ticket.get("to_code", ""),
            }
            for ticket, seat in waitlist_results[:5]
        ],
        "presale": presale_results,
        "presale_count": len(presale_results),
        "decisions": decisions,
    }
    return results, waitlist_results, report


def waitlist_candidates(
    tickets: list[dict],
    trains=None,
    seats=None,
    passenger_count: int = 1,
    **preferences,
):
    """只返回官方候补候选 (ticket, seat) 列表，供只读引导与诊断使用。"""
    _results, waitlist, _report = candidate_and_waitlist_report(
        tickets, trains, seats, passenger_count, **preferences,
    )
    return waitlist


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
