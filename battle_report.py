# -*- coding: utf-8 -*-
"""本轮战报：用大白话解释为什么没抢到，并给出一键放宽建议。

输入是 (job, outcome) 列表；outcome.battle_report 是引擎遥测 run_summary 的本地副本
（HTTP 健康度、轮询漏斗、边界探测、候补数量等）。没有遥测时退化为仅根据 outcome 解释。
"""
from __future__ import annotations

from domain import (
    MODE_BUY, MODE_OBSERVE, MODE_SALE, MODE_VALIDATE, MODE_WATCH,
    OUTCOME_AUTH, OUTCOME_ERROR, OUTCOME_EXHAUSTED, OUTCOME_ORDERED, OUTCOME_STOPPED,
    OUTCOME_UNCERTAIN, OUTCOME_VALIDATED, SEAT_CHOICES,
)

MODE_LABELS = {
    MODE_BUY: "抢票", MODE_SALE: "开售抢票", MODE_WATCH: "监控",
    MODE_OBSERVE: "只读观测", MODE_VALIDATE: "验证",
}

REMOVED_REASON_LABELS = {
    "not_whitelisted": "不在优先车次白名单",
    "excluded_trains": "命中排除车次",
    "train_type": "车型不符",
    "depart_time": "出发时间窗排除",
    "arrive_time": "到达时间窗排除",
    "seat_or_inventory": "席别/余票不足",
    "not_bookable": "暂不可订/无票",
    "missing_secret": "缺少下单凭证",
}

RELAX_LABELS = {
    "clear_trains": "取消优先车次限制",
    "add_seats": "补充可选席别",
    "clear_time_windows": "时间窗改为全天",
}


def _seat_text(target) -> str:
    return "/".join(str(seat) for seat in (getattr(target, "seats", ()) or ()) if str(seat)) or "所选席别"


def _train_text(target) -> str:
    trains = [str(code) for code in (getattr(target, "trains", ()) or ()) if str(code)]
    return "、".join(trains) if trains else "自动选车"


def _route_text(target) -> str:
    return "%s→%s %s" % (
        getattr(target, "from_station", ""), getattr(target, "to_station", ""),
        getattr(target, "train_date", ""),
    )


def _fmt_ms(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number >= 1000.0:
        return "%.1fs" % (number / 1000.0)
    return "%dms" % int(round(number))


def _fmt_seconds(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "未知"
    if number >= 10.0:
        return "%.1f 秒" % number
    return "%.2f 秒" % number


def http_health(record: dict | None) -> dict:
    """从遥测 record 提取 HTTP/接口健康度（所有字段均可能缺失）。"""
    record = record or {}
    poll = record.get("poll") or {}
    session = poll.get("session") or {}
    burst = record.get("boundary_burst") or {}
    total_requests = record.get("total_requests")
    if total_requests is None:
        total_requests = session.get("total")
    status = {
        "200": int(session.get("status_200", 0) or 0),
        "401": int(session.get("status_401", 0) or 0),
        "403": int(session.get("status_403", 0) or 0),
        "429": int(session.get("status_429", 0) or 0),
        "5xx": int(session.get("status_5xx", 0) or 0),
        "other": int(session.get("status_other", 0) or 0),
    }
    network_errors = int(session.get("errors", 0) or 0)
    rate_limited = int(poll.get("rate_limited", 0) or 0)
    auth_failures = int(poll.get("auth_failures", 0) or 0)
    other_errors = int(poll.get("other_errors", 0) or 0)
    challenges = int(poll.get("challenges", 0) or 0)
    risk_events = int(record.get("risk_events", 0) or 0)
    has_data = bool(record) and (
        total_requests is not None or session.get("total") is not None or poll
    )
    abnormal = (
        status["401"] > 0 or status["403"] > 0 or status["429"] > 0
        or status["5xx"] > 0 or status["other"] > 0 or network_errors > 0
        or rate_limited > 0 or auth_failures > 0 or other_errors > 0 or challenges > 0
    )
    return {
        "has_data": has_data,
        "total_requests": total_requests,
        "extra_probe_requests": int(record.get("extra_probe_requests", 0) or 0),
        "precise_clock_records": int(record.get("precise_clock_records", 0) or 0),
        "status": status,
        "network_errors": network_errors,
        "rate_limited": rate_limited,
        "auth_failures": auth_failures,
        "other_errors": other_errors,
        "challenges": challenges,
        "risk_events": risk_events,
        "rtt_avg_ms": session.get("rtt_avg_ms"),
        "rtt_p95_ms": session.get("rtt_p95_ms"),
        "burst": burst,
        "healthy": bool(has_data) and not abnormal,
    }


def health_lines(record: dict | None) -> list[str]:
    record = record or {}
    health = http_health(record)
    if not health["has_data"]:
        return ["HTTP 健康度：本轮没有可用的遥测摘要（可能遥测已关闭），无法判断接口健康度。"]
    status = health["status"]
    total = health["total_requests"]
    parts = [
        "HTTP 健康度：总请求 %s 次；主会话 HTTP 200 %d 次，401 %d、403 %d、429 %d、5xx %d，其他 %d，网络错误 %d 次。"
        % (
            total if total is not None else "?", status["200"], status["401"],
            status["403"], status["429"], status["5xx"], status["other"],
            health["network_errors"],
        )
    ]
    extra = []
    if health["extra_probe_requests"]:
        extra.append("边界探测 %d 次" % health["extra_probe_requests"])
    if health["precise_clock_records"]:
        extra.append("校时记录 %d 次" % health["precise_clock_records"])
    if extra:
        parts.append("（其中%s）" % "、".join(extra))
    if health["rtt_avg_ms"] is not None:
        rtt = "平均响应 %s" % _fmt_ms(health["rtt_avg_ms"])
        if health["rtt_p95_ms"] is not None:
            rtt += " / P95 %s" % _fmt_ms(health["rtt_p95_ms"])
        parts.append(rtt + "。")
    if health["healthy"]:
        parts.append("没有发现 401/403/429/5xx、限流或网络错误，本轮程序/网络工作正常。")
    else:
        problems = []
        for key, label in (
            ("401", "401 登录失效"), ("403", "403 被拒绝"), ("429", "429 限流"),
            ("5xx", "5xx 服务端异常"), ("other", "其他非 200"),
        ):
            if status[key]:
                problems.append("%s %d 次" % (label, status[key]))
        if health["network_errors"]:
            problems.append("网络错误 %d 次" % health["network_errors"])
        if health["rate_limited"]:
            problems.append("限流退避 %d 次" % health["rate_limited"])
        if health["auth_failures"]:
            problems.append("登录失效 %d 次" % health["auth_failures"])
        if health["other_errors"]:
            problems.append("其他错误 %d 次" % health["other_errors"])
        if health["challenges"]:
            problems.append("疑似风控/验证页 %d 次" % health["challenges"])
        parts.append("发现异常：%s；不能把本轮简单归为‘只是没票’。" % "、".join(problems))
    burst = health["burst"]
    if burst.get("enabled") or int(burst.get("probes_started", 0) or 0) > 0:
        probes = int(burst.get("probes_started", 0) or 0)
        errors = int(burst.get("errors", 0) or 0)
        hit = bool(burst.get("hit"))
        parts.append("开售边界探测：发出 %d 次、错误 %d 次、%s。" % (
            probes, errors, "命中" if hit else "未命中",
        ))
    return ["".join(parts)]


def funnel_lines(job, outcome, record: dict | None) -> list[str]:
    record = record or {}
    target = getattr(job, "target", None)
    poll = record.get("poll") or {}
    rounds = poll.get("rounds")
    queries = poll.get("queries")
    eligible = record.get("last_eligible")
    waitlist = record.get("last_waitlist")
    removed = record.get("last_removed") or {}
    lines = []
    if rounds is not None or queries is not None:
        lines.append(
            "查询漏斗：共 %s 轮 / %s 次站对查询；最后一轮通过全部筛选（可直接购买）%s 个，候补 %s 个。"
            % (
                rounds if rounds is not None else "?",
                queries if queries is not None else "?",
                eligible if eligible is not None else "?",
                waitlist if waitlist is not None else "?",
            )
        )
    elif eligible is not None or waitlist is not None:
        lines.append("查询漏斗：最后一轮可直接购买 %s 个，候补 %s 个。" % (
            eligible if eligible is not None else "?", waitlist if waitlist is not None else "?",
        ))
    if removed:
        parts = []
        for key, count in sorted(removed.items(), key=lambda item: -int(item[1] or 0)):
            if not count:
                continue
            parts.append("%s %d 个" % (REMOVED_REASON_LABELS.get(key, key), int(count)))
        if parts:
            lines.append("最后一轮被筛掉：" + "；".join(parts) + "。")
    order = record.get("order") or {}
    first_offset = record.get("first_bookable_sale_offset_ms")
    if first_offset is not None:
        lines.append("首次看到可直接购买的时间点：开售后 %s。" % _fmt_ms(first_offset))
    if outcome is not None and getattr(outcome, "observed_hits", 0):
        lines.append(
            "只读观测命中 %d 次：%s %s（不会下单、不会占座）。"
            % (outcome.observed_hits, getattr(outcome, "observed_train", "") or "见日志",
               getattr(outcome, "observed_seat", "") or "")
        )
    if not lines:
        if target is not None:
            lines.append("查询漏斗：目标 %s，优先车次 %s，席别 %s；本轮未记录更细的遥测。" % (
                _route_text(target), _train_text(target), _seat_text(target),
            ))
        else:
            lines.append("查询漏斗：本轮没有可用的遥测数据。")
    return lines


def _single_diagnosis(job, outcome, stop_requested=False) -> dict:
    target = job.target
    record = getattr(outcome, "battle_report", None) or None
    health = http_health(record)
    target_label = _train_text(target)
    seats = _seat_text(target)
    kind = getattr(outcome, "kind", "")
    eligible = record.get("last_eligible") if record else None
    waitlist = record.get("last_waitlist") if record else None
    mode = getattr(job, "mode", "") or (record or {}).get("mode") or ""
    is_sale_like = mode in (MODE_SALE, MODE_OBSERVE) or bool((record or {}).get("sale_at"))
    only_waitlist = bool(
        record and eligible == 0 and int(waitlist or 0) > 0
        and not int(getattr(outcome, "observed_hits", 0) or 0)
    )
    lines = ["账号「%s」：%s · 优先车次 %s · 席别 %s" % (
        job.account_name, _route_text(target), target_label, seats,
    )]
    if kind == OUTCOME_ORDERED:
        title, tone, can_retry = "本轮已抢到票", "success", False
        lines.append("已锁定订单：%s（请在 30 分钟内完成支付）。" % (
            ", ".join(getattr(outcome, "order_ids", ()) or ()) or "见 12306",
        ))
    elif kind == OUTCOME_UNCERTAIN:
        title, tone, can_retry = "订单结果待核对", "warn", False
        lines.append("记录 #%s：%s" % (getattr(outcome, "run_id", "?"), getattr(outcome, "message", "")))
    elif kind == OUTCOME_VALIDATED:
        title, tone, can_retry = "链路验证通过（未锁定席位）", "neutral", False
        lines.append("已走到确认占座前，本次没有锁定席位。")
    elif kind == OUTCOME_AUTH:
        title, tone, can_retry = "登录态失效，需要重新登录", "warn", False
        lines.append(getattr(outcome, "message", "") or "需要重新扫码登录。")
    elif only_waitlist and health["healthy"]:
        title = "%s：%s无%s直接库存，只返回候补；不是程序故障" % (
            target_label, "首波" if is_sale_like else "", seats,
        )
        tone, can_retry = "warn", True
        lines.append(
            "直接可购 %s 个、候补候选 %s 个：12306 当前没有给出可直接下单的%s库存，只返回候补。"
            "程序按规则没有自动提交候补。" % (eligible, waitlist, seats)
        )
    elif record and not health["healthy"]:
        title, tone, can_retry = "本轮受到网络/接口异常影响，不只是没票", "warn", True
        lines.append("本轮出现 HTTP 异常/限流或风控迹象，详见下方 HTTP 健康度；建议稍后重试或降低频率。")
    elif record and eligible == 0 and int(waitlist or 0) == 0:
        title, tone, can_retry = "本轮没有可购库存，也没有候补候选", "warn", True
        lines.append("最后一轮没有可直接购买的库存，也没有识别到候补候选；属于确实没票/不符合条件，不是程序报错。")
    elif record and eligible and int(eligible) > 0 and kind in (OUTCOME_STOPPED, OUTCOME_EXHAUSTED):
        title, tone, can_retry = "最后一轮看到可购候选，但本轮未完成下单", "warn", True
        lines.append("可能是你手动停止得较早，或候选在下单前已变化；可继续蹲守或放宽后重查。")
    elif kind == OUTCOME_ERROR:
        title, tone, can_retry = "任务异常结束", "error", True
        lines.append(getattr(outcome, "message", "") or "未知异常，请查看运行日志。")
    elif kind == OUTCOME_EXHAUSTED:
        title, tone, can_retry = "本轮达到轮询上限，未抢到票", "warn", True
        lines.append("轮询次数用尽；可放宽条件或继续蹲守。")
    else:
        title, tone = ("已停止" if stop_requested or kind == OUTCOME_STOPPED else "本轮结束"), "neutral"
        can_retry = True
        if getattr(outcome, "message", ""):
            lines.append(str(outcome.message))
    if stop_requested and can_retry:
        lines.append("本轮是你手动停止的；若开售时间不长，退票/未支付回流仍可能出现，可点「继续蹲守」。")
    wait_seconds = getattr(outcome, "wait_order_seconds", None)
    if wait_seconds is not None:
        wait_text = "等待分配：耗时 %s" % _fmt_seconds(wait_seconds)
        wait_limit = getattr(outcome, "wait_timeout_seconds", None)
        if wait_limit is not None:
            wait_text += "（超时阈值 %g 秒）" % float(wait_limit)
        if (
            kind == OUTCOME_UNCERTAIN
            and wait_limit is not None
            and float(wait_seconds) >= float(wait_limit) - 0.05
        ):
            wait_text += (
                "；已到阈值，可考虑把 order_wait_timeout 调低（如 45–60 秒）"
                "以更快切换候选车次，但可能更早放弃本可分配的席位"
            )
        lines.append(wait_text + "。")
    if record:
        lines.extend(funnel_lines(job, outcome, record))
        lines.extend(health_lines(record))
    else:
        lines.append("本轮没有可用的遥测摘要；仅根据任务结果判断。")
    actions = []
    if can_retry:
        if only_waitlist:
            actions.append("官方候补只做提示、不会自动提交：点「打开官方候补页」到 12306 手动办理。")
        actions.append("点「放宽条件重查」自动放宽席别/时间窗/优先车次后重新查询（不会下单）。")
        actions.append("点「继续蹲守」转入 10 分钟常规监控，等待退票回流。")
    return {
        "title": title, "tone": tone, "lines": lines, "actions": actions,
        "can_retry": can_retry, "only_waitlist": only_waitlist,
        "record": record, "target": target,
    }


def build_battle_report(pairs, *, stop_requested=False) -> dict:
    pairs = list(pairs or [])
    if not pairs:
        return {
            "title": "本轮结束", "tone": "neutral", "lines": ["没有可汇总的任务结果。"],
            "actions": [], "can_retry": False,
            "relax_target": None, "relax_report": None,
        }
    diagnoses = [_single_diagnosis(job, outcome, stop_requested) for job, outcome in pairs]
    primary = diagnoses[0]
    for diag in diagnoses:
        if diag["can_retry"]:
            primary = diag
            break
    # 标题优先级：已下单 / 待核对 / 登录失效 / 可重试失败
    ordered = [d for d in diagnoses if d["tone"] == "success"]
    uncertain = [d for d in diagnoses if d["tone"] == "warn" and "待核对" in d["title"]]
    if any(getattr(o, "kind", "") == OUTCOME_ORDERED for _, o in pairs):
        title, tone = "本轮已抢到票", "success"
    elif any(getattr(o, "kind", "") == OUTCOME_UNCERTAIN for _, o in pairs):
        title, tone = "订单结果待核对", "warn"
    elif len(pairs) == 1:
        title, tone = primary["title"], primary["tone"]
    else:
        retry_count = sum(1 for d in diagnoses if d["can_retry"])
        if retry_count:
            title, tone = "本轮未抢到票（%d 个账号）；详见各账号战报" % len(pairs), "warn"
        else:
            title, tone = diagnoses[0]["title"], diagnoses[0]["tone"]
    lines = []
    for diag in diagnoses:
        lines.extend(diag["lines"])
        lines.append("")
    if lines and lines[-1] == "":
        lines.pop()
    actions = []
    for diag in diagnoses:
        for action in diag["actions"]:
            if action not in actions:
                actions.append(action)
    can_retry = any(d["can_retry"] for d in diagnoses)
    buttons = ["继续蹲守", "放宽条件重查", "打开官方候补页"] if can_retry else []
    return {
        "title": title, "tone": tone, "lines": lines, "actions": actions,
        "can_retry": can_retry, "buttons": buttons,
        "relax_target": primary["target"], "relax_report": primary["record"],
        "diagnoses": diagnoses,
    }


def suggest_relaxations(target, report: dict | None = None) -> list[dict]:
    """返回可一键应用的放宽动作（key + 人话说明）；没有可放宽项时返回空列表。"""
    if target is None:
        return []
    removed = (report or {}).get("last_removed") or {}
    suggestions = []
    trains = [str(code) for code in (getattr(target, "trains", ()) or ()) if str(code)]
    if trains:
        suggestions.append({
            "key": "clear_trains",
            "label": "取消优先车次限制（当前：%s）" % "、".join(trains),
        })
    seats = [str(seat) for seat in (getattr(target, "seats", ()) or ())]
    missing = [seat for seat in SEAT_CHOICES if seat not in seats]
    if missing:
        suggestions.append({
            "key": "add_seats",
            "label": "放宽席别：补充 %s" % "、".join(missing),
        })
    full_day = (
        getattr(target, "depart_from", "") == "00:00"
        and getattr(target, "depart_to", "") == "23:59"
        and getattr(target, "arrive_from", "") == "00:00"
        and getattr(target, "arrive_to", "") == "23:59"
    )
    if not full_day:
        suggestions.append({
            "key": "clear_time_windows",
            "label": "取消出发/到达时间窗限制（改为全天 00:00–23:59）",
        })
    priority = {"clear_trains": 10, "add_seats": 11, "clear_time_windows": 12}
    if removed.get("not_whitelisted"):
        priority["clear_trains"] = 1
    if removed.get("seat_or_inventory"):
        priority["add_seats"] = 0
    if removed.get("depart_time") or removed.get("arrive_time"):
        priority["clear_time_windows"] = 1
    suggestions.sort(key=lambda item: priority.get(item["key"], 99))
    return suggestions
