# -*- coding: utf-8 -*-
"""场景方案库：把常用行程 + 开售时间 + 预约启动设置持久化到本机 JSON。

不保存账号 Cookie；只保存行程偏好快照（出发/到达、日期、车次、席别、乘车人、票种、
时间窗、节奏与开售节奏等界面可恢复字段）。
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile

from runtime_paths import app_dir
from profile_config import IS_PUBLIC
from server_clock import estimate_sale_date, parse_china_datetime

SCENARIO_FILE = os.path.join(app_dir(), "cache", "scenarios.json")
PRESET_NAMES = ("回家", "返校", "假期")
AUTO_MODES = ("sale", "observe")


def default_scenario_path() -> str:
    return os.environ.get("TICKET12306_SCENARIO_FILE") or SCENARIO_FILE


def _clean_snapshot(snapshot) -> dict:
    if not isinstance(snapshot, dict):
        return {}
    return json.loads(json.dumps(snapshot, ensure_ascii=False))


def validate_schedule(sale_date: str, sale_time: str, lead_minutes) -> tuple[str, str, int]:
    date_text = str(sale_date or "").strip()
    if date_text:
        try:
            datetime.datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("开售日期应为 YYYY-MM-DD（留空表示按预售期自动估算）") from exc
    time_text = str(sale_time or "").strip()
    if time_text.count(":") == 1:
        time_text += ":00"
    try:
        datetime.datetime.strptime(time_text, "%H:%M:%S")
    except ValueError as exc:
        raise ValueError("开售时间应为 HH:MM") from exc
    try:
        lead = int(float(lead_minutes))
    except (TypeError, ValueError) as exc:
        raise ValueError("提前分钟数应为 1 到 60 的整数") from exc
    if not (1 <= lead <= 60):
        raise ValueError("提前分钟数应为 1 到 60 的整数")
    return date_text, time_text[:5], lead


def make_scenario(
    name: str, snapshot: dict, *, sale_date: str = "", sale_time: str = "08:00",
    presale_days: int = 15, auto_start: bool = False, lead_minutes: int = 3,
    auto_mode: str = "sale", last_triggered_sale_at: str = "",
) -> dict:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("方案名称不能为空")
    date_text, time_text, lead = validate_schedule(sale_date, sale_time, lead_minutes)
    mode = str(auto_mode or "sale")
    if mode not in AUTO_MODES:
        raise ValueError("自动启动模式只能是 sale（真实开售抢票）或 observe（只读观测）")
    if mode == "observe" and IS_PUBLIC:
        raise ValueError("公开版不提供只读观测模式")
    try:
        presale = int(presale_days)
    except (TypeError, ValueError) as exc:
        raise ValueError("预售期提前天数应为整数") from exc
    clean = _clean_snapshot(snapshot)
    clean.pop("account_targets", None)
    clean["sale_date"] = date_text
    clean["sale_time"] = time_text
    clean["presale_days"] = presale
    return {
        "name": clean_name,
        "snapshot": clean,
        "sale_date": date_text,
        "sale_time": time_text,
        "presale_days": presale,
        "auto_start": bool(auto_start),
        "lead_minutes": lead,
        "auto_mode": mode,
        "last_triggered_sale_at": str(last_triggered_sale_at or ""),
        "saved_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def scenario_sale_datetime(scenario: dict) -> datetime.datetime:
    """计算方案的开售时刻（中国时区 aware datetime）；数据无效抛 ValueError。"""
    sale_time = str(scenario.get("sale_time") or "").strip()
    if not sale_time:
        raise ValueError("方案未设置开售时间")
    date_text = str(scenario.get("sale_date") or "").strip()
    if not date_text:
        snapshot = scenario.get("snapshot") or {}
        travel_text = str(snapshot.get("train_date") or "").strip()
        try:
            travel = datetime.datetime.strptime(travel_text, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError("方案缺少有效的乘车日期，无法推算开售日期") from exc
        try:
            days = int(scenario.get("presale_days", snapshot.get("presale_days", 15)) or 15)
        except (TypeError, ValueError) as exc:
            raise ValueError("方案预售期天数无效") from exc
        date_text = estimate_sale_date(travel, days).strftime("%Y-%m-%d")
    return parse_china_datetime(date_text, sale_time)


def scenario_sale_key(scenario: dict) -> str:
    return scenario_sale_datetime(scenario).strftime("%Y-%m-%d %H:%M:%S")


def load_scenarios(path: str | None = None) -> dict[str, dict]:
    path = path or default_scenario_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict] = {}
    for name, item in raw.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(item, dict):
            continue
        snapshot = item.get("snapshot")
        if not isinstance(snapshot, dict):
            continue
        try:
            record = make_scenario(
                name,
                snapshot,
                sale_date=item.get("sale_date", ""),
                sale_time=item.get("sale_time", snapshot.get("sale_time", "08:00")),
                presale_days=item.get("presale_days", snapshot.get("presale_days", 15)),
                auto_start=bool(item.get("auto_start", False)),
                lead_minutes=item.get("lead_minutes", 3),
                auto_mode=item.get("auto_mode", "sale"),
                last_triggered_sale_at=item.get("last_triggered_sale_at", ""),
            )
        except (ValueError, TypeError):
            continue
        if isinstance(item.get("saved_at"), str):
            record["saved_at"] = item["saved_at"]
        result[record["name"]] = record
    return result


def save_scenarios(scenarios: dict, path: str | None = None) -> None:
    path = path or default_scenario_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".scenarios-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(scenarios or {}, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
