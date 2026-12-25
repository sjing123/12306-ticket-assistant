# -*- coding: utf-8 -*-
"""最近几轮「本轮战报」本地历史 + 脱敏诊断摘要（不含账号、Cookie、乘车人、订单号）。"""
from __future__ import annotations

import json
import os
import tempfile
import time

from error_guidance import suggest_next_step
from logging_utils import redact_text
from profile_config import IS_PUBLIC
from runtime_paths import app_dir

MAX_ENTRIES = 8
_SAFE_SUMMARY_KEYS = (
    "mode", "sale_at", "poll", "boundary_burst", "precise_clock_records",
    "session_requests", "extra_probe_requests", "total_requests",
    "last_eligible", "last_waitlist", "last_removed", "order",
    "first_bookable_sale_offset_ms", "risk_events",
)


def default_history_path() -> str:
    explicit = os.environ.get("TICKET12306_RUN_HISTORY_FILE", "").strip()
    if explicit:
        return explicit
    log_dir = os.environ.get("TICKET12306_LOG_DIR", "").strip()
    if log_dir:
        return os.path.join(os.path.dirname(os.path.abspath(log_dir)), "run_history.json")
    return os.path.join(app_dir(), "cache", "run_history.json")


def _version() -> str:
    try:
        with open(os.path.join(app_dir(), "VERSION"), "r", encoding="utf-8") as fh:
            return fh.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _sanitize_value(value, depth=0):
    """只保留 JSON 安全标量/列表/字典，限制深度与长度，防误存敏感大对象。"""
    if depth > 4:
        return None
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value)[:300]
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth + 1) for item in list(value)[:50]]
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:80]:
            key_text = str(key)
            if any(part in key_text.lower() for part in (
                "account", "passenger", "cookie", "token", "order_id", "order_no", "username", "姓名",
            )):
                continue
            result[key_text] = _sanitize_value(item, depth + 1)
        return result
    return None


def load_history(path: str | None = None) -> list[dict]:
    target = path or default_history_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)][-MAX_ENTRIES:]
    except (OSError, ValueError, TypeError):
        return []


def save_history(entries, path: str | None = None) -> bool:
    target = path or default_history_path()
    folder = os.path.dirname(os.path.abspath(target))
    try:
        os.makedirs(folder, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".run-history-", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(list(entries)[-MAX_ENTRIES:], fh, ensure_ascii=False, indent=2)
            os.replace(temp_path, target)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
        return True
    except Exception:
        return False


def record_outcome(outcome, summary=None, *, path: str | None = None) -> bool:
    """把一次运行结果写入最近历史；任何异常都不影响主流程。"""
    if outcome is None:
        return False
    flag = str(os.environ.get("TICKET12306_RUN_HISTORY", "1")).strip().lower()
    if flag in ("0", "false", "off", "no"):
        return False
    try:
        record = summary if isinstance(summary, dict) else {}
        entry = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "profile": "public" if IS_PUBLIC else "personal",
            "version": _version(),
            "outcome": str(getattr(outcome, "kind", "") or ""),
            "reason": suggest_next_step(
                str(getattr(outcome, "message", "") or ""), str(getattr(outcome, "kind", "") or ""),
            ),
            "poll": _sanitize_value(record.get("poll") or {}),
            "order": _sanitize_value(record.get("order") or {}),
        }
        for key in _SAFE_SUMMARY_KEYS:
            if key in ("poll", "order"):
                continue
            if key in record:
                entry[key] = _sanitize_value(record.get(key))
        entries = load_history(path)
        entries.append(entry)
        return save_history(entries[-MAX_ENTRIES:], path)
    except Exception:
        return False


_MODE_LABELS = {
    "sale": "开售抢票", "watch": "监控", "buy": "抢票", "validate": "验证", "observe": "只读观测",
}
_OUTCOME_LABELS = {
    "ordered": "已下单", "uncertain": "待核对", "auth": "登录失效", "exhausted": "监控次数用完",
    "stopped": "已停止", "error": "异常", "retryable": "可重试", "validated": "验证通过",
}


def build_diagnostic_summary(entries=None, *, generated_at: str | None = None) -> str:
    """生成可一键复制给他人排查的纯文本摘要（已脱敏）。"""
    items = list(entries) if entries is not None else load_history()
    lines = [
        "# 12306 选票助手 · 脱敏诊断摘要",
        "生成时间：%s" % (generated_at or time.strftime("%Y-%m-%d %H:%M:%S")),
        "版本：%s（%s）" % (_version(), "公开版" if IS_PUBLIC else "个人版"),
        "历史保留：最近 %d 轮（最多 %d 条，无账号/乘车人/Cookie/订单号）" % (len(items), MAX_ENTRIES),
        "",
    ]
    if not items:
        lines.append("暂无历史运行记录。")
        return "\n".join(lines) + "\n"
    for index, entry in enumerate(reversed(items[-MAX_ENTRIES:]), 1):
        mode = str(entry.get("mode") or "?")
        kind = str(entry.get("outcome") or "?")
        lines.append("## 第 %d 条 · %s · %s · %s" % (
            index, entry.get("time") or "?", _MODE_LABELS.get(mode, mode),
            _OUTCOME_LABELS.get(kind, kind),
        ))
        if entry.get("sale_at"):
            lines.append("- 开售时间：%s" % entry.get("sale_at"))
        poll = entry.get("poll") if isinstance(entry.get("poll"), dict) else {}
        session = poll.get("session") if isinstance(poll.get("session"), dict) else {}
        lines.append(
            "- 轮询：%s 轮 / %s 次查询；限流 %s，登录失效 %s，其他错误 %s，风控 %s" % (
                poll.get("rounds", "?"), poll.get("queries", "?"),
                poll.get("rate_limited", 0), poll.get("auth_failures", 0),
                poll.get("other_errors", 0), poll.get("challenges", 0),
            )
        )
        if session:
            lines.append(
                "- HTTP：总 %s，200=%s，401=%s，403=%s，429=%s，5xx=%s，其他=%s，错误=%s，平均 %s ms / P95 %s ms" % (
                    session.get("total", "?"), session.get("status_200", 0),
                    session.get("status_401", 0), session.get("status_403", 0),
                    session.get("status_429", 0), session.get("status_5xx", 0),
                    session.get("status_other", 0), session.get("errors", 0),
                    session.get("rtt_avg_ms", "?"), session.get("rtt_p95_ms", "?"),
                )
            )
        lines.append(
            "- 漏斗：末轮可购 %s，末轮候补 %s，首轮可购开售偏移 %s ms；总请求 %s（探测 %s）" % (
                entry.get("last_eligible", "?"), entry.get("last_waitlist", "?"),
                entry.get("first_bookable_sale_offset_ms", "?"),
                entry.get("total_requests", "?"), entry.get("extra_probe_requests", 0),
            )
        )
        removed = entry.get("last_removed")
        if isinstance(removed, dict) and any(removed.values()):
            parts = ["%s=%s" % (key, value) for key, value in removed.items() if value]
            lines.append("- 末轮过滤原因：%s" % "，".join(parts))
        order = entry.get("order") if isinstance(entry.get("order"), dict) else {}
        if order:
            lines.append(
                "- 下单：命中=%s，余票可购=%s，尝试=%s，结果=%s，确认=%s ms，等待分配=%s ms" % (
                    order.get("hit_train") or "无", order.get("would_hit"),
                    order.get("attempts"), order.get("outcome") or "?",
                    order.get("confirm_ms", "?"), order.get("wait_order_ms", "?"),
                )
            )
        reason = entry.get("reason")
        if reason:
            lines.append("- 下一步建议：%s" % reason)
        lines.append("")
    lines.append("隐私：本摘要只含模式/统计/车次结果数值，不含账号名、Cookie、乘车人姓名、证件或订单号。")
    return "\n".join(lines) + "\n"
