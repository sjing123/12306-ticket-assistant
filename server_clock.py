# -*- coding: utf-8 -*-
"""北京时间与服务器时钟校准，供开售模式计算待命/冲刺时刻。"""
from __future__ import annotations

import math
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

CST = timezone(timedelta(hours=8), name="Asia/Shanghai")
CLOCK_SYNC_URL = "https://kyfw.12306.cn/otn/leftTicket/init"


def _wait_until_wall(target_epoch: float) -> None:
    """墙钟毫秒级等待：远距离 sleep，最后约 10ms 忙等以规避 Windows 定时器粒度。"""
    while True:
        remaining = target_epoch - time.time()
        if remaining <= 0:
            return
        if remaining > 0.012:
            time.sleep(remaining - 0.010)
        else:
            while time.time() < target_epoch:
                pass
            return


def estimate_date_edge_offset(records, target_second: float):
    """从秒翻转（Date=D → Date=D+1）两侧的样本估算本机相对服务器的时钟偏差。

    records 为 (sent_wall, recv_wall, date_epoch) 或同名字段字典。响应生成时刻
    取发送/接收中点；取翻转前最后一个中点与翻转后第一个中点，边界取二者中点。
    """
    old = []
    new = []
    rtts = []
    for item in records or ():
        if isinstance(item, dict):
            sent = float(item["sent"])
            recv = float(item["recv"])
            date_epoch = float(item["date_epoch"])
        else:
            sent, recv, date_epoch = (float(item[0]), float(item[1]), float(item[2]))
        rtt = max(0.0, recv - sent)
        if date_epoch == float(target_second) - 1.0:
            old.append((sent, recv))
            rtts.append(rtt)
        elif date_epoch == float(target_second):
            new.append((sent, recv))
            rtts.append(rtt)
    if not old or not new or not rtts:
        return None
    old_max = max((sent + recv) / 2.0 for sent, recv in old)
    new_min = min((sent + recv) / 2.0 for sent, recv in new)
    rtt = float(statistics.median(rtts))
    method = "midpoint"
    if new_min >= old_max:
        gap = new_min - old_max
        boundary = (old_max + new_min) / 2.0
        uncertainty = gap / 2.0 + rtt / 2.0
    else:
        # 高延迟/抖动时，慢响应的中点可能晚于快响应，导致中点顺序交叉。
        # 此时改用严格保守边界：旧 Date（target-1）样本的发送时刻一定早于翻转，
        # 新 Date（target）样本的接收时刻一定晚于翻转；用 [max(旧sent), min(新recv)] 夹住边界。
        lower = max(sent for sent, _recv in old)
        upper = min(recv for _sent, recv in new)
        if upper <= lower:
            return None
        gap = upper - lower
        boundary = (lower + upper) / 2.0
        uncertainty = gap / 2.0
        method = "conservative_bracket"
    return {
        "offset": float(target_second) - boundary,
        "gap": gap,
        "rtt": rtt,
        "uncertainty": uncertainty,
        "samples": len(old) + len(new),
        "old_samples": len(old),
        "new_samples": len(new),
        "method": method,
    }


def parse_china_datetime(date_text: str, time_text: str) -> datetime:
    date_part = str(date_text or "").strip()
    time_part = str(time_text or "").strip()
    if time_part.count(":") == 1:
        time_part += ":00"
    try:
        naive = datetime.strptime("%s %s" % (date_part, time_part), "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError("开售日期应为 YYYY-MM-DD，开售时间应为 HH:MM 或 HH:MM:SS") from exc
    return naive.replace(tzinfo=CST)


def estimate_sale_date(travel_date, presale_days: int = 15):
    """按 12306 常见的预售期“含当天”口径估算开售日期。

    例如预售期 15 天、乘车日期 2027-01-01：可售首日为 2026-12-18
    （12-18 到 01-01 含首尾共 15 天），即乘车日期往前推 days-1 天。
    """
    days = int(presale_days)
    if days < 1:
        raise ValueError("预售期提前天数至少为 1 天")
    return travel_date - timedelta(days=days - 1)


def sale_start_datetime(target) -> datetime:
    time_text = getattr(target, "sale_time", "") or ""
    if not time_text:
        raise ValueError("开售模式需要填写出发站起售时间")
    date_text = getattr(target, "sale_date", "") or ""
    if not date_text:
        travel = datetime.strptime(target.train_date, "%Y-%m-%d").date()
        days = int(getattr(target, "presale_days", 15) or 15)
        date_text = estimate_sale_date(travel, days).strftime("%Y-%m-%d")
    return parse_china_datetime(date_text, time_text)


def sale_start_epoch(target) -> float:
    return sale_start_datetime(target).timestamp()


def format_china_time(timestamp: float, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(timestamp, tz=CST).strftime(pattern)


class ServerClock:
    """在本机时钟上叠加 12306 HTTP Date 头测得的偏移。

    HTTP Date 只有整秒精度。把服务器时刻看作 ``Date + 0.5s`` 可以把误差中心化；
    多次采样时选用往返时延最低的样本，并记录估算不确定性供时间线日志使用。
    """

    def __init__(self, now_fn=time.time):
        self._now_fn = now_fn
        self.offset = 0.0
        self.synced = False
        self.roundtrip = 0.0
        self.uncertainty = 0.0
        self.samples = ()
        self.precise = False
        self.precise_info = {}

    def now(self) -> float:
        return float(self._now_fn()) + self.offset

    def _sample(self, sess) -> dict:
        t0 = float(self._now_fn())
        resp = sess.get(CLOCK_SYNC_URL, priority="background")
        t1 = float(self._now_fn())
        # RailSession 的本地节流可能在 get() 内先等待数秒；那段时间不属于网络往返。
        # 优先使用真正发包前的墙钟时刻，避免把节流等待误算成 RTT、把服务器时钟估快。
        sent_wall = getattr(sess, "last_send_wall", None)
        if isinstance(sent_wall, (int, float)) and t0 <= float(sent_wall) <= t1:
            t0 = float(sent_wall)
        status = int(getattr(resp, "status_code", 0) or 0)
        if status >= 400:
            raise RuntimeError("校准服务器时间失败：HTTP %s" % status)
        raw = (getattr(resp, "headers", {}) or {}).get("Date")
        if not raw:
            raise RuntimeError("校准服务器时间失败：响应缺少 Date 头")
        server_dt = parsedate_to_datetime(raw)
        if server_dt.tzinfo is None:
            server_dt = server_dt.replace(tzinfo=timezone.utc)
        server_epoch = server_dt.timestamp()
        rtt = max(0.0, t1 - t0)
        # Date 被截断到整秒，真实服务器时刻期望在 [Date, Date+1) 的中点。
        offset = server_epoch + 0.5 - (t0 + t1) / 2.0
        return {"offset": offset, "rtt": rtt, "date_epoch": server_epoch}

    def sync(self, sess, samples: int = 1) -> float:
        count = max(1, int(samples))
        measured = []
        first_error = None
        for _ in range(count):
            try:
                measured.append(self._sample(sess))
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                break
        if not measured:
            raise first_error or RuntimeError("校准服务器时间失败：没有有效样本")
        best = min(measured, key=lambda item: item["rtt"])
        self.offset = best["offset"]
        self.roundtrip = best["rtt"]
        # 往返不对称最多贡献 RTT/2，Date 整秒截断最多贡献 0.5 秒。
        self.uncertainty = self.roundtrip / 2.0 + 0.5
        self.samples = tuple(measured)
        self.synced = True
        return self.offset

    def sync_precise(
        self, sessions, *, half_window: float = 0.65, stagger: float = 0.025,
        join_grace: float = 3.0, max_attempts: int = 2,
        deadline_wall: float | None = None,
    ) -> float:
        """多连接错峰采样 HTTP Date 秒翻转边界，把偏差从 ±0.5s 级收敛到数十毫秒级。

        默认最多尝试两次：首次按粗校时预测翻转；若未捕捉到完整翻转（例如粗校时偏差
        使采样窗错过边界，或高抖动导致样本中点交叉），用本轮有效样本中 RTT 最小的一条
        重新估计偏差，并对下一个整秒翻转再采样一次。deadline_wall 为可选墙钟截止时间，
        只约束重试，避免临近开售时拖过开售。
        """
        sessions = [sess for sess in (sessions or ()) if hasattr(sess, "get")]
        if not sessions:
            raise RuntimeError("精确校时失败：没有可用会话")
        if not self.synced:
            raise RuntimeError("精确校时前需要先完成粗校时")
        n_sessions = len(sessions)
        attempts = 0
        total_records = 0
        total_errors = 0
        error_kinds = []
        estimate = None
        target_second = None
        offset_guess = float(self.offset)
        # 粗校时不确定性越大，首轮采样窗适当加宽；上限 1.0 秒，避免请求过多。
        half = max(float(half_window), min(1.0, float(self.uncertainty or 0.0) + 0.10))
        while attempts < max(1, int(max_attempts)):
            now_wall = time.time()
            target_second = float(math.floor(float(self._now_fn()) + offset_guess) + 2.0)
            predicted_boundary = target_second - offset_guess
            start = predicted_boundary - float(half)
            end = predicted_boundary + float(half)
            if start < now_wall + 0.02:
                target_second += 1.0
                predicted_boundary += 1.0
                start += 1.0
                end += 1.0
            if attempts >= 1 and deadline_wall is not None:
                if end + float(join_grace) > float(deadline_wall):
                    break
            attempts += 1
            if start > time.time():
                _wait_until_wall(start)
            records = []
            errors = []
            lock = threading.Lock()

            def _worker(slot: int, _start=start, _end=end, _records=records,
                        _errors=errors, _lock=lock) -> None:
                index = slot
                while True:
                    scheduled = _start + index * float(stagger)
                    if scheduled > _end + 0.001:
                        break
                    _wait_until_wall(scheduled)
                    if time.time() > _end + 0.20:
                        break
                    t0 = time.time()
                    try:
                        resp = sessions[slot].get(CLOCK_SYNC_URL, priority="background")
                    except Exception as exc:
                        with _lock:
                            _errors.append(exc.__class__.__name__)
                        index += n_sessions
                        continue
                    t1 = time.time()
                    status = int(getattr(resp, "status_code", 0) or 0)
                    raw = (getattr(resp, "headers", {}) or {}).get("Date")
                    if status >= 400 or not raw:
                        with _lock:
                            _errors.append("http_%s" % status)
                        index += n_sessions
                        continue
                    try:
                        server_dt = parsedate_to_datetime(raw)
                        if server_dt.tzinfo is None:
                            server_dt = server_dt.replace(tzinfo=timezone.utc)
                        date_epoch = float(server_dt.timestamp())
                    except Exception:
                        with _lock:
                            _errors.append("bad_date")
                        index += n_sessions
                        continue
                    sent_wall = getattr(sessions[slot], "last_send_wall", None)
                    if not isinstance(sent_wall, (int, float)) or not (t0 <= float(sent_wall) <= t1):
                        sent_wall = t0
                    with _lock:
                        _records.append({
                            "sent": float(sent_wall), "recv": float(t1),
                            "date_epoch": date_epoch,
                        })
                    index += n_sessions

            threads = [
                threading.Thread(target=_worker, args=(slot,), daemon=True)
                for slot in range(n_sessions)
            ]
            for thread in threads:
                thread.start()
            join_deadline = time.monotonic() + max(0.0, (end - time.time())) + float(join_grace)
            for thread in threads:
                thread.join(max(0.0, join_deadline - time.monotonic()))
            total_records += len(records)
            total_errors += len(errors)
            error_kinds.extend(errors)
            estimate = estimate_date_edge_offset(records, target_second)
            if estimate is not None:
                break
            # 用本轮最快响应的中点重新估计偏差，下一次采样对准下一个整秒翻转。
            if records:
                best = min(records, key=lambda item: max(0.0, item["recv"] - item["sent"]))
                best_rtt = max(0.0, best["recv"] - best["sent"])
                offset_guess = float(best["date_epoch"]) + 0.5 - (best["sent"] + best["recv"]) / 2.0
                half = max(float(half_window), min(1.0, 0.5 + best_rtt / 2.0 + 0.15))
            else:
                break
        if estimate is None:
            raise RuntimeError(
                "精确校时失败：未捕捉到完整秒翻转（尝试 %d 次，共记录 %d 条，错误 %s）"
                % (attempts, total_records, ",".join(sorted(set(error_kinds))[:5]) or "无")
            )
        self.offset = float(estimate["offset"])
        self.roundtrip = float(estimate["rtt"])
        self.uncertainty = float(estimate["uncertainty"])
        self.precise = True
        self.precise_info = dict(estimate)
        self.precise_info["target_second"] = target_second
        self.precise_info["total_records"] = total_records
        self.precise_info["errors"] = total_errors
        self.precise_info["attempts"] = attempts
        return self.offset


# 最近一次成功校时结果（进程内共享，仅供开售计划预览与诊断展示，不做业务决策）。
_LAST_SYNC_LOCK = threading.Lock()
_LAST_SYNC: dict = {}


def record_last_clock_sync(
    *, offset: float, uncertainty: float, roundtrip: float = 0.0,
    kind: str = "coarse", samples: int = 0, method: str = "",
) -> None:
    """记录最近一次成功校时的偏差与估算误差（进程内，覆盖旧值）。"""
    try:
        entry = {
            "offset": float(offset),
            "uncertainty": float(uncertainty),
            "roundtrip": float(roundtrip or 0.0),
            "kind": str(kind or "coarse"),
            "samples": int(samples or 0),
            "method": str(method or ""),
            "synced_at": time.time(),
        }
    except (TypeError, ValueError):
        return
    with _LAST_SYNC_LOCK:
        _LAST_SYNC.clear()
        _LAST_SYNC.update(entry)


def get_last_clock_sync():
    """返回最近一次校时记录副本；没有记录时返回 None。"""
    with _LAST_SYNC_LOCK:
        return dict(_LAST_SYNC) if _LAST_SYNC else None


def clear_last_clock_sync() -> None:
    """清空最近校时记录（测试/重置用）。"""
    with _LAST_SYNC_LOCK:
        _LAST_SYNC.clear()
