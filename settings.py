# -*- coding: utf-8 -*-
"""YAML 配置的严格校验与解析。未知字段直接报错，避免配置静默失效。"""
from __future__ import annotations

import datetime as _dt
import os
import tempfile
from dataclasses import dataclass, replace
from typing import Optional
from urllib.parse import urlsplit

import yaml

from credentials import protect_cookie_text, unprotect_cookie_text
from domain import (
    AccountConfig, NotifyConfig, RuntimePolicy, SEAT_CODE, TripTarget,
    STANDARD_SALE_MIN_INTERVAL, SUCCESS_STOP_POLICIES, TRAIN_SORT_CODES,
    TRAIN_TYPE_CODES, TURBO_SALE_DEFAULT_INTERVAL, TURBO_SALE_DEFAULT_TRANSACTION_GAP,
    TURBO_SALE_MIN_INTERVAL, TURBO_SALE_MIN_TRANSACTION_GAP, VALID_TICKET_CODES,
)
from errors import ConfigError
from station_rules import StationAliasRules, parse_station_aliases, station_choices


@dataclass(frozen=True)
class AppConfig:
    accounts: tuple[AccountConfig, ...]
    targets: tuple[TripTarget, ...]
    runtime: RuntimePolicy
    notify: NotifyConfig = NotifyConfig()
    target_accounts: tuple[tuple[str, ...], ...] = ()
    station_aliases: StationAliasRules = StationAliasRules()

    @property
    def has_account_assignments(self) -> bool:
        return any(self.target_accounts)


def _mapping(value, path: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError("%s 应为映射对象" % path)
    return value


def _check_unknown(obj: dict, allowed: set[str], path: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ConfigError("%s 含未知字段: %s" % (path, ", ".join(unknown)))


def _text(value, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ConfigError("%s 应为字符串" % path)
    text = value.strip()
    if not text and not allow_empty:
        raise ConfigError("%s 需填写内容" % path)
    return text


def _number(value, path: str, *, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s 应为数字" % path)
    number = float(value)
    if not (minimum <= number <= maximum):
        raise ConfigError("%s 应在 %.3g 到 %.3g 之间" % (path, minimum, maximum))
    return number


def _string_list(value, path: str, *, allow_empty: bool) -> list[str]:
    if value is None and allow_empty:
        return []
    if not isinstance(value, list):
        raise ConfigError("%s 应为列表" % path)
    out = [_text(item, "%s[%d]" % (path, i)) for i, item in enumerate(value)]
    if not allow_empty and not out:
        raise ConfigError("%s 至少需要一项" % path)
    return out


def _clock_text(value, path: str) -> str:
    text = _text(value, path)
    parts = text.split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise ConfigError("%s 应采用 HH:MM 格式" % path)
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ConfigError("%s 超出有效时间范围" % path)
    return "%02d:%02d" % (hour, minute)


def _decrypt_notify_secret(value: str) -> str:
    """通知渠道密钥在磁盘上用 DPAPI（dpapi:v1:）保存；旧明文值继续兼容读取。"""
    text = str(value or "").strip()
    if not text.startswith("dpapi:v1:"):
        return text
    try:
        return unprotect_cookie_text(text)
    except Exception as exc:
        raise ConfigError("通知配置中的密钥无法解密（换用户/换机器后需重新填写通知配置）") from exc


def _validate_notify_url(value: str, path: str) -> str:
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError("%s 需要是 http(s) 地址" % path)
    if parsed.scheme != "https":
        host = (parsed.hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1"):
            raise ConfigError("%s 仅支持 https:// 地址（本机调试可用 localhost）" % path)
    return value


def parse_notify(raw) -> NotifyConfig:
    raw = raw or {}
    raw = _mapping(raw, "runtime.notify")
    _check_unknown(
        raw,
        {"wecom_webhook", "serverchan_key", "bark_url",
         "feishu_webhook", "dingtalk_webhook", "custom_webhook"},
        "runtime.notify",
    )
    wecom = _decrypt_notify_secret(
        _text(raw.get("wecom_webhook", ""), "runtime.notify.wecom_webhook", allow_empty=True)
    )
    key = _decrypt_notify_secret(
        _text(raw.get("serverchan_key", ""), "runtime.notify.serverchan_key", allow_empty=True)
    )
    bark = _decrypt_notify_secret(
        _text(raw.get("bark_url", ""), "runtime.notify.bark_url", allow_empty=True)
    )
    feishu = _decrypt_notify_secret(
        _text(raw.get("feishu_webhook", ""), "runtime.notify.feishu_webhook", allow_empty=True)
    )
    dingtalk = _decrypt_notify_secret(
        _text(raw.get("dingtalk_webhook", ""), "runtime.notify.dingtalk_webhook", allow_empty=True)
    )
    custom = _decrypt_notify_secret(
        _text(raw.get("custom_webhook", ""), "runtime.notify.custom_webhook", allow_empty=True)
    )
    for value, name in (
        (wecom, "wecom_webhook"), (bark, "bark_url"),
        (feishu, "feishu_webhook"), (dingtalk, "dingtalk_webhook"), (custom, "custom_webhook"),
    ):
        if value:
            _validate_notify_url(value, "runtime.notify.%s" % name)
    if key and any(ch.isspace() for ch in key):
        raise ConfigError("runtime.notify.serverchan_key 不应包含空白字符")
    return NotifyConfig(wecom, key, bark, feishu, dingtalk, custom)


def parse_runtime(raw) -> tuple[RuntimePolicy, NotifyConfig]:
    raw = raw or {}
    raw = _mapping(raw, "runtime")
    allowed = {
        "poll_interval", "jitter", "notify", "transaction_gap",
        "order_deadline", "order_wait_timeout", "max_backoff",
        "sale_interval", "sale_lead_seconds", "sale_window_seconds",
        "post_window_fast_seconds", "post_window_interval",
        "success_policy", "max_orders", "turbo_sale", "turbo_transaction_gap",
    }
    _check_unknown(raw, allowed, "runtime")
    interval = _number(raw.get("poll_interval", 4.0), "runtime.poll_interval", minimum=3.0, maximum=3600.0)
    jitter = _number(raw.get("jitter", 0.8), "runtime.jitter", minimum=0.0, maximum=1.0)
    gap = _number(raw.get("transaction_gap", 0.3), "runtime.transaction_gap", minimum=0.1, maximum=3.0)
    deadline = _number(raw.get("order_deadline", 45.0), "runtime.order_deadline", minimum=10.0, maximum=60.0)
    wait = _number(raw.get("order_wait_timeout", 120.0), "runtime.order_wait_timeout", minimum=10.0, maximum=600.0)
    max_backoff = _number(raw.get("max_backoff", 120.0), "runtime.max_backoff", minimum=interval, maximum=3600.0)
    # 极速开售（无限制）默认关闭；需要时显式写 turbo_sale: true 开启。
    turbo_sale = raw.get("turbo_sale", False)
    if not isinstance(turbo_sale, bool):
        raise ConfigError("runtime.turbo_sale 应为 true 或 false")
    sale_min = TURBO_SALE_MIN_INTERVAL if turbo_sale else STANDARD_SALE_MIN_INTERVAL
    sale_default = TURBO_SALE_DEFAULT_INTERVAL if turbo_sale else STANDARD_SALE_MIN_INTERVAL
    sale_interval = _number(
        raw.get("sale_interval", sale_default), "runtime.sale_interval",
        minimum=sale_min, maximum=30.0,
    )
    turbo_transaction_gap = _number(
        raw.get("turbo_transaction_gap", TURBO_SALE_DEFAULT_TRANSACTION_GAP),
        "runtime.turbo_transaction_gap",
        minimum=TURBO_SALE_MIN_TRANSACTION_GAP, maximum=0.3,
    )
    sale_lead = _number(raw.get("sale_lead_seconds", 20.0), "runtime.sale_lead_seconds", minimum=0.0, maximum=600.0)
    sale_window = _number(raw.get("sale_window_seconds", 30.0), "runtime.sale_window_seconds", minimum=10.0, maximum=1800.0)
    post_window_fast_seconds = _number(
        raw.get("post_window_fast_seconds", 0.0), "runtime.post_window_fast_seconds",
        minimum=0.0, maximum=600.0,
    )
    post_window_interval = _number(
        raw.get("post_window_interval", 2.0), "runtime.post_window_interval",
        minimum=0.5, maximum=30.0,
    )
    success_policy = _text(raw.get("success_policy", "group"), "runtime.success_policy")
    if success_policy not in SUCCESS_STOP_POLICIES:
        raise ConfigError("runtime.success_policy 只允许 group / all / none")
    max_orders = raw.get("max_orders", 0)
    if isinstance(max_orders, bool) or not isinstance(max_orders, int) or not (0 <= max_orders <= 999):
        raise ConfigError("runtime.max_orders 应为 0 到 999 的整数（0 表示不限）")
    notify = parse_notify(raw.get("notify"))
    policy = RuntimePolicy(
        poll_interval=interval, jitter=jitter, transaction_gap=gap,
        order_deadline=deadline, order_wait_timeout=wait, max_backoff=max_backoff,
        sale_interval=sale_interval, sale_lead_seconds=sale_lead,
        sale_window_seconds=sale_window,
        post_window_fast_seconds=post_window_fast_seconds,
        post_window_interval=post_window_interval,
        success_policy=success_policy,
        max_orders=max_orders, turbo_sale=turbo_sale,
        turbo_transaction_gap=turbo_transaction_gap,
    )
    return policy, notify


def _parse_target(raw, index: int, today: _dt.date) -> TripTarget:
    path = "targets[%d]" % index
    raw = _mapping(raw, path)
    allowed = {
        "from_station", "to_station", "train_date", "trains", "seats",
        "passengers", "ticket_type", "passenger_ticket_types", "max_retry",
        "exclude_trains", "train_types", "sort_by",
        "depart_from", "depart_to", "arrive_from", "arrive_to",
        "sale_date", "sale_time", "presale_days",
        "accounts",
    }
    _check_unknown(raw, allowed, path)
    frm = _text(raw.get("from_station"), path + ".from_station")
    to = _text(raw.get("to_station"), path + ".to_station")
    if frm.replace(" ", "") == to.replace(" ", ""):
        raise ConfigError("%s 出发站与到达站相同" % path)
    date_text = _text(raw.get("train_date"), path + ".train_date")
    try:
        d = _dt.datetime.strptime(date_text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ConfigError("%s.train_date 格式应为 YYYY-MM-DD" % path) from exc
    if d < today:
        raise ConfigError("%s.train_date 早于今天: %s" % (path, date_text))

    trains_raw = raw.get("trains", [])
    if trains_raw is None:
        trains_raw = []
    trains = tuple(dict.fromkeys(t.upper() for t in _string_list(trains_raw, path + ".trains", allow_empty=True)))
    exclude_raw = raw.get("exclude_trains", [])
    if exclude_raw is None:
        exclude_raw = []
    exclude_trains = tuple(dict.fromkeys(
        t.upper() for t in _string_list(exclude_raw, path + ".exclude_trains", allow_empty=True)
    ))
    overlap = sorted(set(trains) & set(exclude_trains))
    if overlap:
        raise ConfigError("%s 车次同时出现在优先与排除列表: %s" % (path, ", ".join(overlap)))

    types_raw = raw.get("train_types")
    if types_raw is None:
        types_raw = list(TRAIN_TYPE_CODES)
    train_types = tuple(dict.fromkeys(
        _string_list(types_raw, path + ".train_types", allow_empty=False)
    ))
    invalid_types = [item for item in train_types if item not in TRAIN_TYPE_CODES]
    if invalid_types:
        raise ConfigError("%s.train_types 含未知类型: %s" % (path, ", ".join(invalid_types)))

    sort_by = _text(raw.get("sort_by", "departure_asc"), path + ".sort_by")
    if sort_by not in TRAIN_SORT_CODES:
        raise ConfigError("%s.sort_by 未知排序方式: %s" % (path, sort_by))

    depart_from = _clock_text(raw.get("depart_from", "00:00"), path + ".depart_from")
    depart_to = _clock_text(raw.get("depart_to", "23:59"), path + ".depart_to")
    arrive_from = _clock_text(raw.get("arrive_from", "00:00"), path + ".arrive_from")
    arrive_to = _clock_text(raw.get("arrive_to", "23:59"), path + ".arrive_to")
    if depart_from > depart_to:
        raise ConfigError("%s 出发时间下限晚于上限" % path)
    if arrive_from > arrive_to:
        raise ConfigError("%s 到达时间下限晚于上限" % path)
    seats_raw = raw.get("seats")
    if seats_raw is None:
        seats_raw = ["二等座"]
    seats = tuple(_string_list(seats_raw, path + ".seats", allow_empty=False))
    for i, seat in enumerate(seats):
        if seat not in SEAT_CODE:
            raise ConfigError("%s.seats[%d] 未知席别: %s" % (path, i, seat))
    if len(set(seats)) != len(seats):
        raise ConfigError("%s.seats 含重复席别" % path)

    passengers_raw = raw.get("passengers", [])
    if passengers_raw is None:
        passengers_raw = []
    passengers = tuple(_string_list(passengers_raw, path + ".passengers", allow_empty=True))
    ticket_type = raw.get("ticket_type")
    if ticket_type is not None:
        ticket_type = str(ticket_type).strip()
        if ticket_type not in VALID_TICKET_CODES:
            raise ConfigError("%s.ticket_type 只允许 1(成人) 或 3(学生)" % path)

    overrides_raw = raw.get("passenger_ticket_types") or {}
    overrides_raw = _mapping(overrides_raw, path + ".passenger_ticket_types")
    overrides: list[tuple[str, str]] = []
    for key, value in overrides_raw.items():
        who = _text(key, path + ".passenger_ticket_types 的键")
        code = str(value).strip()
        if code not in VALID_TICKET_CODES:
            raise ConfigError("%s.passenger_ticket_types[%s] 只允许 1 或 3" % (path, who))
        overrides.append((who, code))

    max_retry_raw = raw.get("max_retry", 500)
    if isinstance(max_retry_raw, bool) or not isinstance(max_retry_raw, int) or max_retry_raw < 1:
        raise ConfigError("%s.max_retry 应为正整数" % path)
    sale_date = _text(raw.get("sale_date", ""), path + ".sale_date", allow_empty=True)
    if sale_date:
        try:
            _dt.datetime.strptime(sale_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ConfigError("%s.sale_date 格式应为 YYYY-MM-DD" % path) from exc
    sale_time_raw = _text(raw.get("sale_time", ""), path + ".sale_time", allow_empty=True)
    sale_time = _clock_text(sale_time_raw, path + ".sale_time") if sale_time_raw else ""
    presale_days = raw.get("presale_days", 15)
    if isinstance(presale_days, bool) or not isinstance(presale_days, int) or not (1 <= presale_days <= 60):
        raise ConfigError("%s.presale_days 应为 1 到 60 的整数" % path)
    return TripTarget(
        from_station=frm, to_station=to, from_code="", to_code="",
        train_date=date_text, trains=trains, seats=seats, passengers=passengers,
        ticket_type=ticket_type, passenger_ticket_types=tuple(overrides),
        max_retry=max_retry_raw,
        exclude_trains=exclude_trains, train_types=train_types, sort_by=sort_by,
        depart_from=depart_from, depart_to=depart_to,
        arrive_from=arrive_from, arrive_to=arrive_to,
        sale_date=sale_date, sale_time=sale_time, presale_days=presale_days,
    )


def load_config(path: str, *, today: Optional[_dt.date] = None) -> AppConfig:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
    except OSError as exc:
        raise ConfigError("读取配置失败: %s" % path) from exc
    except yaml.YAMLError as exc:
        raise ConfigError("YAML 解析失败: %s" % exc) from exc
    raw = _mapping(raw or {}, "配置根")
    _check_unknown(raw, {"accounts", "targets", "runtime", "station_aliases"}, "配置根")

    accounts_raw = raw.get("accounts") or []
    if not isinstance(accounts_raw, list):
        raise ConfigError("accounts 应为列表")
    accounts: list[AccountConfig] = []
    seen_names: set[str] = set()
    for i, item in enumerate(accounts_raw):
        item = _mapping(item, "accounts[%d]" % i)
        _check_unknown(item, {"name", "cookie"}, "accounts[%d]" % i)
        name = _text(item.get("name", "账号%d" % (i + 1)), "accounts[%d].name" % i)
        if name in seen_names:
            raise ConfigError("accounts 账号名重复: %s" % name)
        seen_names.add(name)
        cookie = _text(item.get("cookie", ""), "accounts[%d].cookie" % i, allow_empty=True)
        accounts.append(AccountConfig(name=name, cookie=cookie))

    targets_raw = raw.get("targets")
    if not isinstance(targets_raw, list) or not targets_raw:
        raise ConfigError("targets 至少需要一个行程")
    today = today or _dt.date.today()
    targets_list: list[TripTarget] = []
    target_accounts: list[tuple[str, ...]] = []
    for i, item in enumerate(targets_raw):
        targets_list.append(_parse_target(item, i, today))
        if isinstance(item, dict) and "accounts" in item:
            names = tuple(_string_list(
                item.get("accounts"), "targets[%d].accounts" % i, allow_empty=False
            ))
            if len(set(names)) != len(names):
                raise ConfigError("targets[%d].accounts 含重复账号" % i)
            target_accounts.append(names)
        else:
            target_accounts.append(())
    if any(target_accounts):
        owner: dict[str, int] = {}
        for i, names in enumerate(target_accounts):
            if not names:
                raise ConfigError(
                    "已使用 targets[].accounts 分配行程时，targets[%d] 也需要填写 accounts" % i
                )
            for name in names:
                if name in owner:
                    raise ConfigError(
                        "账号「%s」被重复分配到 targets[%d] 和 targets[%d]；每个账号只能有一个任务"
                        % (name, owner[name], i)
                    )
                owner[name] = i
    targets = tuple(targets_list)
    runtime, notify = parse_runtime(raw.get("runtime"))
    try:
        station_aliases = parse_station_aliases(raw.get("station_aliases"))
    except ValueError as exc:
        raise ConfigError("station_aliases 配置无效: %s" % exc) from exc
    return AppConfig(
        tuple(accounts), targets, runtime, notify, tuple(target_accounts), station_aliases,
    )


def read_notify_config(path: str) -> NotifyConfig:
    """桌面版只关心通知设置；配置其他部分暂不合法时也尽量能加载。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        return parse_notify((raw.get("runtime") or {}).get("notify") or {})
    except Exception:
        return NotifyConfig()


def save_notify_config(path: str, notify: NotifyConfig) -> str:
    """只更新 runtime.notify 三个字段，保留 config.yaml 其他配置并原子写回。"""
    raw = {}
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                loaded = yaml.safe_load(fh) or {}
            if isinstance(loaded, dict):
                raw = loaded
    except Exception:
        raw = {}
    runtime = raw.get("runtime")
    if not isinstance(runtime, dict):
        runtime = {}
        raw["runtime"] = runtime
    runtime["notify"] = {
        # 与账号 Cookie 同级保护：Windows 上用当前用户 DPAPI 加密，不把 webhook/密钥明文落盘。
        "wecom_webhook": protect_cookie_text(str(notify.wecom_webhook or "")),
        "serverchan_key": protect_cookie_text(str(notify.serverchan_key or "")),
        "bark_url": protect_cookie_text(str(notify.bark_url or "")),
        "feishu_webhook": protect_cookie_text(str(getattr(notify, "feishu_webhook", "") or "")),
        "dingtalk_webhook": protect_cookie_text(str(getattr(notify, "dingtalk_webhook", "") or "")),
        "custom_webhook": protect_cookie_text(str(getattr(notify, "custom_webhook", "") or "")),
    }
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="config_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(raw, fh, allow_unicode=True, sort_keys=False)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return path


def read_station_aliases_config(path: str) -> StationAliasRules:
    """桌面端读取站点替换白名单；配置缺失或无效时回退内置默认规则。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            return StationAliasRules.default()
        return parse_station_aliases(raw.get("station_aliases"))
    except Exception:
        return StationAliasRules.default()


def resolve_station_codes(
    target: TripTarget,
    stations: dict,
    alias_rules: Optional[StationAliasRules] = None,
) -> TripTarget:
    from station import code_of

    rules = alias_rules or StationAliasRules.default()
    from_options = station_choices(
        target.from_station, "departure", rules, lambda name: code_of(name, stations)
    )
    to_options = station_choices(
        target.to_station, "arrival", rules, lambda name: code_of(name, stations)
    )
    return replace(
        target,
        from_code=from_options[0][1],
        to_code=to_options[0][1],
        from_options=from_options,
        to_options=to_options,
    )
