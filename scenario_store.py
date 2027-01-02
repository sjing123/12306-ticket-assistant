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

from domain import STANDARD_SALE_MIN_INTERVAL
from runtime_paths import app_dir
from profile_config import IS_PUBLIC
from server_clock import estimate_sale_date, parse_china_datetime

SCENARIO_FILE = os.path.join(app_dir(), "cache", "scenarios.json")
PRESET_NAMES = ("回家", "返校", "假期")
AUTO_MODES = ("sale", "observe")
# 场景快照结构版本：v2 = 极速开售默认关闭（标准间隔 3 秒、开售冲刺窗口 30 秒）。
SNAPSHOT_VERSION = 2
LEGACY_TURBO_SALE_MAX_INTERVAL = STANDARD_SALE_MIN_INTERVAL
DEFAULT_SALE_WINDOW_SECONDS = 30.0


def default_scenario_path() -> str:
    return os.environ.get("TICKET12306_SCENARIO_FILE") or SCENARIO_FILE


def _clean_snapshot(snapshot) -> dict:
    if not isinstance(snapshot, dict):
        return {}
    return json.loads(json.dumps(snapshot, ensure_ascii=False))


def _snapshot_version(snapshot: dict) -> int:
    raw = snapshot.get("snapshot_version")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0


def _is_legacy_turbo_snapshot(snapshot: dict) -> bool:
    """旧版默认组合：极速开售开启且间隔低于标准下限（旧默认 0.15/0.3 秒）。"""
    if snapshot.get("turbo_sale") is not True:
        return False
    raw_interval = snapshot.get("sale_interval")
    if isinstance(raw_interval, bool):
        return False
    try:
        interval = float(raw_interval)
    except (TypeError, ValueError):
        return True
    return interval < LEGACY_TURBO_SALE_MAX_INTERVAL


def migrate_legacy_snapshot(snapshot) -> tuple[dict, bool]:
    """把快照升级到当前结构版本；返回 (新快照副本, 是否按新默认迁移)。

    仅当快照没有 snapshot_version 且仍是旧默认组合（极速开售开启 + 极速间隔 < 3 秒）时，
    才一次性迁移为标准节奏（极速关闭 / 间隔 3 秒 / 冲刺窗口 30 秒）。
    带 snapshot_version 的新方案（含用户显式保存的极速选择）原样保留。
    """
    clean = _clean_snapshot(snapshot)
    migrated = False
    if _snapshot_version(clean) < SNAPSHOT_VERSION and _is_legacy_turbo_snapshot(clean):
        clean["turbo_sale"] = False
        clean["sale_interval"] = STANDARD_SALE_MIN_INTERVAL
        clean["sale_window_seconds"] = DEFAULT_SALE_WINDOW_SECONDS
        migrated = True
    clean["snapshot_version"] = SNAPSHOT_VERSION
    return clean, migrated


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
    clean["snapshot_version"] = SNAPSHOT_VERSION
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


def load_scenarios_report(path: str | None = None) -> tuple[dict[str, dict], list[str]]:
    """读取方案库并把旧快照迁移到当前结构。

    返回 (方案字典, 本次发生迁移的方案名列表)。迁移过的记录带 ``snapshot_migrated=True``，
    直到用户重新保存该方案（重新编辑保存会生成不带该标记的新记录）。
    """
    path = path or default_scenario_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}, []
    if not isinstance(raw, dict):
        return {}, []
    result: dict[str, dict] = {}
    migrated_names: list[str] = []
    for name, item in raw.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(item, dict):
            continue
        raw_snapshot = item.get("snapshot")
        if not isinstance(raw_snapshot, dict):
            continue
        snapshot, migrated = migrate_legacy_snapshot(raw_snapshot)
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
        for key in ("last_triggered_at", "last_result_at", "last_result_outcome", "last_result_message"):
            if isinstance(item.get(key), str) and item.get(key):
                record[key] = item[key]
        if migrated or item.get("snapshot_migrated") is True:
            record["snapshot_migrated"] = True
        if migrated:
            migrated_names.append(record["name"])
        result[record["name"]] = record
    return result, migrated_names


def load_scenarios(path: str | None = None) -> dict[str, dict]:
    return load_scenarios_report(path)[0]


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


SCENARIO_EXPORT_NOTE = "只含行程偏好与方案设置，不含账号 Cookie / 令牌 / 账号绑定"


def export_scenarios(scenarios: dict) -> dict:
    """导出方案（纯数据、JSON 安全）：去掉 account_targets 等账号绑定，不包含任何 Cookie/令牌。"""
    exported: dict[str, dict] = {}
    for name, record in (scenarios or {}).items():
        if not isinstance(name, str) or not isinstance(record, dict):
            continue
        clean = _clean_snapshot(record)
        clean.pop("account_targets", None)
        snapshot = clean.get("snapshot")
        if isinstance(snapshot, dict):
            snapshot.pop("account_targets", None)
        exported[name] = clean
    return exported


def export_scenarios_to_file(scenarios: dict, path: str) -> str:
    """把方案写成可分享的 JSON 文件（只含方案设置，不含账号/凭据）。"""
    payload = {
        "schema": 1,
        "note": SCENARIO_EXPORT_NOTE,
        "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "scenarios": export_scenarios(scenarios),
    }
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".scenarios-export-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
    return path


def parse_imported_scenarios(raw) -> tuple[dict[str, dict], list[str]]:
    """解析导入的方案 JSON（{方案名: 记录} 或 {"scenarios": {...}}），返回 (方案字典, 错误列表)。"""
    if isinstance(raw, dict) and isinstance(raw.get("scenarios"), dict):
        raw = raw["scenarios"]
    if not isinstance(raw, dict):
        raise ValueError('方案文件格式无效：应为 {方案名: 方案记录} 或 {"scenarios": {...}}')
    imported: dict[str, dict] = {}
    errors: list[str] = []
    for name, item in raw.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(item, dict):
            errors.append("跳过无效条目：%r" % (name,))
            continue
        raw_snapshot = item.get("snapshot")
        if not isinstance(raw_snapshot, dict):
            errors.append("方案「%s」无效：缺少 snapshot" % name)
            continue
        snapshot, migrated = migrate_legacy_snapshot(raw_snapshot)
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
        except (ValueError, TypeError) as exc:
            errors.append("方案「%s」无效：%s" % (name, exc))
            continue
        if isinstance(item.get("saved_at"), str):
            record["saved_at"] = item["saved_at"]
        for key in ("last_triggered_at", "last_result_at", "last_result_outcome", "last_result_message"):
            if isinstance(item.get(key), str) and item.get(key):
                record[key] = item[key]
        if migrated or item.get("snapshot_migrated") is True:
            record["snapshot_migrated"] = True
        imported[record["name"]] = record
    return imported, errors


def import_scenarios_from_file(path: str) -> tuple[dict[str, dict], list[str]]:
    """读取方案 JSON 文件并校验，返回 (方案字典, 错误列表)。文件不可读/格式错误抛 ValueError。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError("读取方案文件失败：%s" % exc) from exc
    return parse_imported_scenarios(raw)
