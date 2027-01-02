# -*- coding: utf-8 -*-
"""领域常量与不可变数据模型。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional

SEAT_CODE = {
    "商务座": "9",
    "特等座": "P",
    "一等座": "M",
    "二等座": "O",
    "高级软卧": "6",
    "软卧": "4",
    "动卧": "F",
    "硬卧": "3",
    "软座": "2",
    "硬座": "1",
    "无座": "1",
}
SEAT_CHOICES = list(SEAT_CODE)
TICKET_TYPES = {"成人票": "1", "学生票": "3"}
TICKET_LABELS = {v: k for k, v in TICKET_TYPES.items()}
VALID_TICKET_CODES = frozenset(TICKET_TYPES.values())

TRAIN_TYPE_LABELS = {
    "GC": "高铁/城际",
    "D": "动车",
    "OTHER": "普速/其他",
}
TRAIN_TYPE_CODES = tuple(TRAIN_TYPE_LABELS)

TRAIN_SORT_LABELS = {
    "departure_asc": "出发时间最早",
    "departure_desc": "出发时间最晚",
    "arrival_asc": "到达时间最早",
    "duration_asc": "历时最短",
}
TRAIN_SORT_CODES = tuple(TRAIN_SORT_LABELS)

MODE_WATCH = "watch"
MODE_BUY = "buy"
MODE_VALIDATE = "validate"
MODE_SALE = "sale"
MODE_OBSERVE = "observe"  # 只读观测（dry-run）：按开售节奏查票，命中只记录 would_hit，永不进入下单链路

OUTCOME_ORDERED = "ordered"
OUTCOME_UNCERTAIN = "uncertain"
OUTCOME_VALIDATED = "validated"
OUTCOME_STOPPED = "stopped"
OUTCOME_EXHAUSTED = "exhausted"
OUTCOME_AUTH = "auth_expired"
OUTCOME_ERROR = "error"
OUTCOME_RETRYABLE = "retryable"

SUCCESS_STOP_GROUP = "group"
SUCCESS_STOP_ALL = "all"
SUCCESS_STOP_NONE = "none"
SUCCESS_STOP_POLICIES = (SUCCESS_STOP_GROUP, SUCCESS_STOP_ALL, SUCCESS_STOP_NONE)

# 开售冲刺节奏：标准模式保持保守下限；极速开售（无限制模式）只放宽开售窗口内的下限。
STANDARD_SALE_MIN_INTERVAL = 3.0
TURBO_SALE_MIN_INTERVAL = 0.1
TURBO_SALE_DEFAULT_INTERVAL = 0.3
TURBO_SALE_MIN_TRANSACTION_GAP = 0.03
TURBO_SALE_DEFAULT_TRANSACTION_GAP = 0.05


def mask_name(name: str) -> str:
    """日志里只保留姓氏，避免输出完整乘车人姓名。"""
    text = str(name or "").strip()
    if not text:
        return "***"
    return text[0] + ("*" if len(text) == 1 else "*" * (len(text) - 1))


def passenger_key(passenger: dict) -> str:
    """生成不暴露证件号的稳定键；同名同证件只对应同一人。"""
    id_type = str(passenger.get("passenger_id_type_code") or "")
    id_no = str(passenger.get("passenger_id_no") or "").strip()
    if id_no and "*" not in id_no:
        raw = ("id:%s:%s" % (id_type, id_no)).encode("utf-8")
    else:
        raw = ("name:%s" % passenger.get("passenger_name", "")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class RouteOption:
    """实际可查询/下单的一组到发站；可能来自显式站点替换白名单。"""

    from_station: str
    to_station: str
    from_code: str
    to_code: str

    @property
    def label(self) -> str:
        return "%s→%s" % (self.from_station, self.to_station)


@dataclass(frozen=True)
class TripTarget:
    from_station: str
    to_station: str
    from_code: str
    to_code: str
    train_date: str
    from_options: tuple[tuple[str, str], ...] = ()
    to_options: tuple[tuple[str, str], ...] = ()
    trains: tuple[str, ...] = ()
    seats: tuple[str, ...] = ("二等座",)
    passengers: tuple[str, ...] = ()
    ticket_type: Optional[str] = None
    passenger_ticket_types: tuple[tuple[str, str], ...] = ()
    max_retry: int = 10 ** 9
    exclude_trains: tuple[str, ...] = ()
    train_types: tuple[str, ...] = TRAIN_TYPE_CODES
    sort_by: str = "departure_asc"
    depart_from: str = "00:00"
    depart_to: str = "23:59"
    arrive_from: str = "00:00"
    arrive_to: str = "23:59"
    sale_date: str = ""
    sale_time: str = ""
    presale_days: int = 15

    @property
    def key(self) -> str:
        """用于状态库的行程指纹；乘客只保存摘要，不含原文。"""
        payload = {
            "from": self.from_code,
            "to": self.to_code,
            "date": self.train_date,
            "trains": self.trains,
            "seats": self.seats,
            "passengers": tuple(
                hashlib.sha256(str(p).encode("utf-8")).hexdigest()[:12]
                for p in self.passengers
            ),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def route_options(self) -> tuple[RouteOption, ...]:
        """按优先级返回实际到发站组合：精确目标优先，其次单端放宽，最后双端放宽。"""
        froms = self.from_options or ((self.from_station, self.from_code),)
        tos = self.to_options or ((self.to_station, self.to_code),)
        candidates = []
        seen = set()
        for from_index, (from_name, from_code) in enumerate(froms):
            for to_index, (to_name, to_code) in enumerate(tos):
                from_code = str(from_code or "").strip().upper()
                to_code = str(to_code or "").strip().upper()
                if from_code == to_code:
                    continue
                key = (from_code, to_code)
                if key in seen:
                    continue
                seen.add(key)
                candidates.append((
                    from_index + to_index,
                    from_index,
                    to_index,
                    RouteOption(from_name, to_name, from_code, to_code),
                ))
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        if candidates:
            return tuple(item[3] for item in candidates)
        # 防御性回退：保持旧的手工构造目标（即使代码不完整）可用。
        return (
            RouteOption(
                self.from_station, self.to_station,
                str(self.from_code or ""), str(self.to_code or ""),
            ),
        )

    @property
    def scope_key(self) -> str:
        """账号级防重范围：同一出发地、目的地、乘车日期共用一把锁。"""
        payload = {
            "from": self.from_code,
            "to": self.to_code,
            "date": self.train_date,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def ticket_type_for(self, token: str, passenger: dict) -> Optional[str]:
        overrides = dict(self.passenger_ticket_types)
        if token in overrides:
            return overrides[token]
        name = str(passenger.get("passenger_name") or "")
        if name in overrides:
            return overrides[name]
        if self.ticket_type:
            return self.ticket_type
        return None


@dataclass(frozen=True)
class NotifyConfig:
    wecom_webhook: str = field(default="", repr=False)
    serverchan_key: str = field(default="", repr=False)
    bark_url: str = field(default="", repr=False)
    feishu_webhook: str = field(default="", repr=False)
    dingtalk_webhook: str = field(default="", repr=False)
    custom_webhook: str = field(default="", repr=False)

    @property
    def enabled(self) -> bool:
        return bool(
            self.wecom_webhook or self.serverchan_key or self.bark_url
            or self.feishu_webhook or self.dingtalk_webhook or self.custom_webhook
        )


@dataclass(frozen=True)
class RuntimePolicy:
    poll_interval: float = 4.0
    jitter: float = 0.8
    transaction_gap: float = 0.3
    order_deadline: float = 45.0
    order_wait_timeout: float = 120.0
    max_backoff: float = 120.0
    hit_notice_interval: float = 30.0
    sale_interval: float = 3.0
    sale_lead_seconds: float = 20.0
    sale_window_seconds: float = 30.0
    # 开售后「捡漏缓速档」（可选、默认关）：冲刺窗口结束后的一段时间内使用较快间隔。
    post_window_fast_seconds: float = 0.0
    post_window_interval: float = 2.0
    success_policy: str = SUCCESS_STOP_GROUP
    max_orders: int = 0
    # 极速开售（无限制模式）：仅 MODE_SALE 生效；默认关闭以保持旧调用方的标准节奏。
    turbo_sale: bool = False
    turbo_transaction_gap: float = TURBO_SALE_DEFAULT_TRANSACTION_GAP


@dataclass(frozen=True)
class AccountConfig:
    name: str
    cookie: str = field(default="", repr=False)


@dataclass(frozen=True)
class RunnerJob:
    account_name: str
    cookie: str = field(repr=False)
    target: TripTarget = field(default_factory=lambda: TripTarget("", "", "", "", ""))
    mode: str = MODE_BUY
    # 仅用于遥测分组（本地保存、最长 60 字符），不参与下单逻辑。
    experiment_tag: str = ""

    @property
    def job_id(self) -> str:
        raw = "%s|%s|%s" % (self.account_name, self.target.key, self.mode)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class RunOutcome:
    kind: str
    order_ids: tuple[str, ...] = ()
    message: str = ""
    run_id: Optional[int] = None
    reconciled: bool = False
    # 只读观测：命中次数与最近一次命中摘要（不产生订单）。
    observed_hits: int = 0
    observed_train: str = ""
    observed_seat: str = ""
    # 实际命中/下单车次的行程时段摘要（用于同行人重复购票联动停止；可为空）。
    train_code: str = ""
    travel_date: str = ""
    depart_time: str = ""
    arrive_time: str = ""
    duration: str = ""
    # 等待分配阶段的耗时与超时阈值（秒）；仅在到达确认占座/等待分配阶段后填充。
    wait_order_seconds: Optional[float] = None
    wait_timeout_seconds: Optional[float] = None
    # 本轮战报原始摘要（遥测 record 的本地副本）；无遥测或旧构造为 None。
    battle_report: Optional[dict] = field(default=None, repr=False)

    @property
    def order_id(self) -> str:
        return self.order_ids[0] if self.order_ids else ""
