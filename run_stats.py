# -*- coding: utf-8 -*-
"""个人版运行统计：读取本机 cache/telemetry/runs.jsonl 的 run_summary 做聚合与导出。

只读生产数据，不新增采集、不写生产文件（导出仅在用户选择的路径写文件）。
公开版强制关闭遥测，不提供本面板。
"""
from __future__ import annotations

import csv
import json
import os
from collections import Counter

OUTCOME_LABELS = {
    "ordered": "已下单",
    "uncertain": "待核对",
    "auth": "登录失效",
    "auth_expired": "登录失效",
    "exhausted": "监控次数用完",
    "stopped": "已停止",
    "error": "异常",
    "validated": "验证通过",
    "retryable": "可重试",
}


def default_runs_path() -> str:
    from runtime_paths import app_dir
    return os.path.join(app_dir(), "cache", "telemetry", "runs.jsonl")


def load_runs(path: str | None = None, *, limit: int = 2000) -> list[dict]:
    """读取最近 limit 条 run_summary；忽略坏行与非汇总事件。"""
    path = path or default_runs_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    records: list[dict] = []
    for line in lines[-max(1, int(limit)):]:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("record_type") == "run_summary":
            records.append(record)
    return records


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _stats(values) -> dict:
    values = sorted(v for v in values if v is not None)
    if not values:
        return {"count": 0, "min": None, "p50": None, "p95": None, "max": None, "avg": None}

    def pct(p):
        idx = min(len(values) - 1, max(0, int(round((len(values) - 1) * p))))
        return values[idx]

    return {
        "count": len(values),
        "min": values[0],
        "p50": pct(0.50),
        "p95": pct(0.95),
        "max": values[-1],
        "avg": round(sum(values) / len(values), 1),
    }


def _fmt_ms(stats: dict | None) -> str:
    if not stats or not stats.get("count"):
        return "无数据"

    def one(value):
        return "%.0f ms" % value if value < 1000 else "%.2f s" % (value / 1000.0)

    return "P50 %s / P95 %s（n=%d）" % (one(stats["p50"]), one(stats["p95"]), stats["count"])


def aggregate_runs(records, *, limit: int = 200) -> dict:
    """聚合最近 limit 条运行汇总：结果分布、关键时刻分布、错误与限流计数。"""
    recs = [r for r in (records or []) if isinstance(r, dict)][-max(1, int(limit)):]
    outcomes: Counter = Counter()
    ordered = 0
    attempts_total = 0
    hit_offsets, first_bookable, waits, confirms = [], [], [], []
    rate_limited = auth_failures = other_errors = challenges = risk_events = total_requests = 0
    for rec in recs:
        outcome = str(rec.get("outcome") or rec.get("result") or "unknown")
        outcomes[outcome] += 1
        order = rec.get("order") if isinstance(rec.get("order"), dict) else {}
        if outcome == "ordered" or order.get("ordered") or order.get("outcome") == "ordered":
            ordered += 1
        attempts_total += int(_number(order.get("attempts")) or 0)
        hit_offsets.append(_number(order.get("hit_at_sale_offset_ms")))
        first_bookable.append(_number(rec.get("first_bookable_sale_offset_ms")))
        waits.append(_number(order.get("wait_order_ms")))
        confirms.append(_number(order.get("confirm_ms")))
        poll = rec.get("poll") if isinstance(rec.get("poll"), dict) else {}
        rate_limited += int(_number(poll.get("rate_limited")) or 0)
        auth_failures += int(_number(poll.get("auth_failures")) or 0)
        other_errors += int(_number(poll.get("other_errors")) or 0)
        challenges += int(_number(poll.get("challenges")) or 0)
        risk_events += int(_number(rec.get("risk_events")) or 0)
        total_requests += int(_number(rec.get("total_requests")) or 0)
    return {
        "total": len(recs),
        "outcomes": dict(outcomes),
        "ordered": ordered,
        "order_attempts": attempts_total,
        "hit_offset_ms": _stats(hit_offsets),
        "first_bookable_offset_ms": _stats(first_bookable),
        "wait_order_ms": _stats(waits),
        "confirm_ms": _stats(confirms),
        "rate_limited": rate_limited,
        "auth_failures": auth_failures,
        "other_errors": other_errors,
        "challenges": challenges,
        "risk_events": risk_events,
        "total_requests": total_requests,
        "latest_ts": str(recs[-1].get("ended_at") or recs[-1].get("ts") or "") if recs else "",
    }


def format_summary(summary: dict) -> str:
    total = int(summary.get("total") or 0)
    if not total:
        return (
            "还没有可统计的运行记录（cache/telemetry/runs.jsonl 为空或不存在）。\n"
            "每次运行结束后会自动写入一条 run_summary；先跑几轮查票或开售抢票再回来看。"
        )
    lines = ["最近 %d 轮运行统计（来自本机 cache/telemetry/runs.jsonl 的只读聚合）" % total, ""]
    lines.append("一、结果分布")
    outcomes = summary.get("outcomes") or {}
    denominator = sum(outcomes.values()) or 1
    for key, count in sorted(outcomes.items(), key=lambda item: (-item[1], item[0])):
        lines.append("  · %s：%d 轮（%.0f%%）" % (
            OUTCOME_LABELS.get(key, key), count, count * 100.0 / denominator,
        ))
    lines.append("  · 已下单 %d 轮；订单尝试合计 %d 次" % (
        int(summary.get("ordered") or 0), int(summary.get("order_attempts") or 0),
    ))
    lines.append("")
    lines.append("二、关键时刻（相对开售时刻 / 订单耗时）")
    lines.append("  · 命中时相对开售：%s" % _fmt_ms(summary.get("hit_offset_ms")))
    lines.append("  · 首轮可购相对开售：%s" % _fmt_ms(summary.get("first_bookable_offset_ms")))
    lines.append("  · 等待分配耗时：%s" % _fmt_ms(summary.get("wait_order_ms")))
    lines.append("  · 占座确认耗时：%s" % _fmt_ms(summary.get("confirm_ms")))
    lines.append("")
    lines.append("三、健康度")
    lines.append("  · 限流 %d 次 / 登录失效 %d 次 / 其他错误 %d 次 / 风控或验证 %d 次 / risk_events %d" % (
        int(summary.get("rate_limited") or 0), int(summary.get("auth_failures") or 0),
        int(summary.get("other_errors") or 0), int(summary.get("challenges") or 0),
        int(summary.get("risk_events") or 0),
    ))
    lines.append("  · 总请求数合计 %d 次" % int(summary.get("total_requests") or 0))
    latest = str(summary.get("latest_ts") or "")
    if latest:
        lines.append("  · 最近一条记录时间：%s" % latest.replace("T", " ")[:19])
    return "\n".join(lines)


def format_recent_table(records, *, limit: int = 15) -> str:
    recs = [r for r in (records or []) if isinstance(r, dict)][-max(1, int(limit)):]
    if not recs:
        return "（暂无运行记录）"
    lines = ["最近 %d 轮明细（时间 | 模式 | 结果 | 命中车次 | 命中偏移 | 尝试 | 等待分配 | 请求数）" % len(recs)]
    for rec in reversed(recs):
        order = rec.get("order") if isinstance(rec.get("order"), dict) else {}
        stamp = str(rec.get("ended_at") or rec.get("started_at") or rec.get("ts") or "")
        stamp = stamp.replace("T", " ")[:19]
        outcome = OUTCOME_LABELS.get(str(rec.get("outcome") or ""), str(rec.get("outcome") or "-"))
        hit = _number(order.get("hit_at_sale_offset_ms"))
        hit_text = "—" if hit is None else ("%+.0f ms" % hit)
        wait = _number(order.get("wait_order_ms"))
        wait_text = "—" if wait is None else ("%.1f s" % (wait / 1000.0))
        hit_code = str(order.get("hit_train") or "") or "—"
        lines.append("%s | %s | %s | %s | %s | %s | %s | %s" % (
            stamp or "—", rec.get("mode") or "-", outcome, hit_code, hit_text,
            int(_number(order.get("attempts")) or 0), wait_text,
            int(_number(rec.get("total_requests")) or 0),
        ))
    return "\n".join(lines)


CSV_FIELDS = (
    "ended_at", "mode", "outcome", "ordered", "hit_train", "hit_seat",
    "hit_at_sale_offset_ms", "first_bookable_sale_offset_ms", "attempts",
    "confirm_ms", "wait_order_ms", "rate_limited", "auth_failures",
    "other_errors", "challenges", "risk_events", "total_requests", "version",
)


def export_runs_csv(records, path: str) -> str:
    """把逐轮明细导出为 CSV（仅本地用户选择路径）。"""
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(CSV_FIELDS))
        writer.writeheader()
        for rec in records or []:
            if not isinstance(rec, dict):
                continue
            order = rec.get("order") if isinstance(rec.get("order"), dict) else {}
            poll = rec.get("poll") if isinstance(rec.get("poll"), dict) else {}
            row = {
                "ended_at": str(rec.get("ended_at") or rec.get("ts") or ""),
                "mode": rec.get("mode", ""),
                "outcome": rec.get("outcome", ""),
                "ordered": bool(rec.get("ordered")) or bool(order.get("ordered")),
                "hit_train": order.get("hit_train", ""),
                "hit_seat": order.get("hit_seat", ""),
                "hit_at_sale_offset_ms": order.get("hit_at_sale_offset_ms", ""),
                "first_bookable_sale_offset_ms": rec.get("first_bookable_sale_offset_ms", ""),
                "attempts": order.get("attempts", ""),
                "confirm_ms": order.get("confirm_ms", ""),
                "wait_order_ms": order.get("wait_order_ms", ""),
                "rate_limited": poll.get("rate_limited", ""),
                "auth_failures": poll.get("auth_failures", ""),
                "other_errors": poll.get("other_errors", ""),
                "challenges": poll.get("challenges", ""),
                "risk_events": rec.get("risk_events", ""),
                "total_requests": rec.get("total_requests", ""),
                "version": rec.get("version", ""),
            }
            writer.writerow(row)
    return path


def export_summary_markdown(summary: dict, records, path: str) -> str:
    text = format_summary(summary) + "\n\n" + format_recent_table(records, limit=50) + "\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path
