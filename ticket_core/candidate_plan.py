# -*- coding: utf-8 -*-
"""智能候选组合与开售前条件体检（纯逻辑，不访问网络、不读取凭据）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


SPEED_SEATS = frozenset(("硬座", "软座", "硬卧", "软卧", "无座"))


@dataclass(frozen=True)
class CandidateCombo:
    date: str
    from_station: str
    to_station: str
    from_code: str
    to_code: str
    seat: str
    route_rank: int
    seat_rank: int

    @property
    def label(self) -> str:
        return "%s→%s · %s · %s" % (
            self.from_station, self.to_station, self.seat, self.date,
        )

    @property
    def score(self) -> int:
        # 先按用户排列的站对优先级，再按席别优先级；数值越小越优先。
        return self.route_rank * 100 + self.seat_rank


@dataclass(frozen=True)
class CheckIssue:
    level: str  # error / warn / info
    code: str
    title: str
    detail: str = ""


@dataclass(frozen=True)
class CandidatePlan:
    combos: tuple[CandidateCombo, ...]
    issues: tuple[CheckIssue, ...]
    route_count: int
    from_count: int
    to_count: int
    seat_count: int

    @property
    def errors(self) -> tuple[CheckIssue, ...]:
        return tuple(i for i in self.issues if i.level == "error")

    @property
    def warnings(self) -> tuple[CheckIssue, ...]:
        return tuple(i for i in self.issues if i.level == "warn")

    @property
    def infos(self) -> tuple[CheckIssue, ...]:
        return tuple(i for i in self.issues if i.level == "info")

    @property
    def ok(self) -> bool:
        return not self.errors and bool(self.combos)


def _minutes(value: str) -> int | None:
    try:
        hour, minute = str(value).split(":", 1)
        h, m = int(hour), int(minute)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except (TypeError, ValueError):
        pass
    return None


def _window_width(start: str, end: str) -> int | None:
    a, b = _minutes(start), _minutes(end)
    if a is None or b is None or b < a:
        return None
    return b - a


def build_candidate_plan(
    target,
    *,
    now: datetime | None = None,
    sale_date: str = "",
    sale_time: str = "",
    presale_days: int | None = None,
) -> CandidatePlan:
    """把 TripTarget 的站对 × 席别展开为有序候选，并做离线条件体检。"""
    routes = tuple(target.route_options())
    seats = tuple(target.seats or ())
    combos: list[CandidateCombo] = []
    for route_index, route in enumerate(routes):
        for seat_index, seat in enumerate(seats):
            combos.append(CandidateCombo(
                date=str(target.train_date), from_station=route.from_station,
                to_station=route.to_station, from_code=route.from_code,
                to_code=route.to_code, seat=str(seat),
                route_rank=route_index, seat_rank=seat_index,
            ))
    combos.sort(key=lambda item: (item.route_rank, item.seat_rank))
    issues: list[CheckIssue] = []

    from_options = tuple(target.from_options or ((target.from_station, target.from_code),))
    to_options = tuple(target.to_options or ((target.to_station, target.to_code),))
    if not seats:
        issues.append(CheckIssue("error", "NO_SEATS", "没有选择任何席别", "至少选择一个可接受席别后再开始。"))
    if not routes or not combos:
        issues.append(CheckIssue("error", "NO_ROUTES", "没有可用的站对组合", "请检查出发站、到达站是否有效且不相同。"))
    if len(from_options) > 1 or len(to_options) > 1:
        issues.append(CheckIssue(
            "info", "MULTI_STATION", "多站名组合已启用",
            "出发候选 %d 个 × 到达候选 %d 个 → %d 个站对；将按用户顺序优先尝试。"
            % (len(from_options), len(to_options), len(routes)),
        ))
    if len(routes) == 1 and len(seats) <= 1:
        issues.append(CheckIssue(
            "warn", "NARROW_CANDIDATES", "候选组合过窄",
            "当前只有 %d 个站对 × %d 个席别；建议增加可接受的相邻站、席别或放宽时间窗。"
            % (len(routes), len(seats)),
        ))
    if len(routes) <= 1:
        issues.append(CheckIssue(
            "warn", "ONE_ROUTE", "只有 1 个站对",
            "如果该站对没有票额，将没有同程备选；可填写多个相似站名做两两组合。",
        ))

    depart_w = _window_width(getattr(target, "depart_from", ""), getattr(target, "depart_to", ""))
    if getattr(target, "depart_from", "") == getattr(target, "depart_to", ""):
        issues.append(CheckIssue(
            "warn", "NARROW_DEPART_WINDOW", "出发时间窗只锁定一个时刻",
            "当前出发窗 %s；除非只接受这一趟车，建议至少保留 1～2 小时弹性。"
            % getattr(target, "depart_from", ""),
        ))
    elif depart_w is not None and depart_w <= 60:
        issues.append(CheckIssue(
            "warn", "NARROW_DEPART_WINDOW", "出发时间窗较窄",
            "当前出发窗宽度 %d 分钟；放宽时间窗能显著增加命中候选。" % depart_w,
        ))
    arrive_w = _window_width(getattr(target, "arrive_from", ""), getattr(target, "arrive_to", ""))
    if arrive_w is not None and arrive_w <= 60:
        issues.append(CheckIssue(
            "warn", "NARROW_ARRIVE_WINDOW", "到达时间窗较窄",
            "当前到达窗宽度 %d 分钟；如果行程时间可以弹性，建议放宽。" % arrive_w,
        ))
    if getattr(target, "arrive_from", "") == getattr(target, "arrive_to", ""):
        issues.append(CheckIssue(
            "warn", "NARROW_ARRIVE_WINDOW", "到达时间窗只锁定一个时刻",
            "当前到达窗 %s；目的地到达时间完全锁死时，候选会被大量过滤。"
            % getattr(target, "arrive_from", ""),
        ))

    train_types = tuple(getattr(target, "train_types", ()) or ())
    if not train_types:
        issues.append(CheckIssue("error", "NO_TRAIN_TYPES", "没有选择车型", "至少选择高铁/动车/普速之一。"))
    elif "OTHER" not in train_types and seats and all(seat in SPEED_SEATS for seat in seats):
        issues.append(CheckIssue(
            "warn", "SEAT_TRAIN_TYPE_MISMATCH", "席别与车型筛选可能不匹配",
            "你只选了普速类席别（%s），但车型筛选未包含 OTHER；请确认是否要包含普速/其他列车。"
            % "、".join(seats),
        ))

    passengers = tuple(getattr(target, "passengers", ()) or ())
    if not passengers:
        issues.append(CheckIssue(
            "warn", "NO_PASSENGERS", "尚未选择乘车人", "真实下单前需要在账号联系人中选择乘车人。",
        ))
    try:
        date_obj = datetime.strptime(str(getattr(target, "train_date", "")), "%Y-%m-%d").date()
        if now is not None and date_obj < now.date():
            issues.append(CheckIssue("error", "PAST_DATE", "乘车日期已过去", str(date_obj)))
    except ValueError:
        issues.append(CheckIssue("error", "BAD_DATE", "乘车日期格式无效", "应为 YYYY-MM-DD"))

    if sale_time and sale_date:
        try:
            clock = str(sale_time).strip()
            if len(clock) == 5:
                clock += ":00"
            sale_dt = datetime.strptime("%s %s" % (sale_date, clock), "%Y-%m-%d %H:%M:%S")
            if now is not None:
                remaining = (sale_dt - now).total_seconds()
                if remaining < 0:
                    issues.append(CheckIssue("warn", "SALE_TIME_PAST", "开售时间已过", "将不会执行完整开售前预热/到点冲刺。"))
                elif remaining < 90:
                    issues.append(CheckIssue("warn", "SALE_SOON", "距开售不足 90 秒", "可能来不及完成精确校时和边界预热，建议至少提前 2～3 分钟启动。"))
                else:
                    issues.append(CheckIssue("info", "SALE_TIME_OK", "开售时间在未来", "距开售约 %d 秒。" % int(remaining)))
        except ValueError:
            issues.append(CheckIssue("warn", "BAD_SALE_TIME", "开售时间格式无法解析", "%s %s" % (sale_date, sale_time)))
    else:
        issues.append(CheckIssue("info", "NO_SALE_TIME", "未设置开售时间", "开售抢票需要填写 sale_date/sale_time；否则仅适合常规监控。"))

    return CandidatePlan(
        combos=tuple(combos), issues=tuple(issues), route_count=len(routes),
        from_count=len(from_options), to_count=len(to_options), seat_count=len(seats),
    )


def summarize_plan(plan: CandidatePlan) -> str:
    lines = [
        "候选组合：%d 个（站对 %d × 席别 %d；出发候选 %d × 到达候选 %d）"
        % (len(plan.combos), plan.route_count, plan.seat_count, plan.from_count, plan.to_count)
    ]
    for issue in plan.issues:
        prefix = {"error": "[必须调整]", "warn": "[建议调整]", "info": "[提示]"}.get(issue.level, "[信息]")
        lines.append("%s %s：%s" % (prefix, issue.title, issue.detail))
    return "\n".join(lines)
