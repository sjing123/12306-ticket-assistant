# -*- coding: utf-8 -*-
"""本地结构化遥测：JSONL 事件流 + 运行汇总，脱敏、限流、按天轮转。

设计约束：
- 仅本地落盘，不自动上传；
- 字段白名单式脱敏，禁止 Cookie/Token/姓名/证件/手机号/订单号；
- 事件走有界队列 + 后台批量写，关键路径只做 put_nowait；
- 任何遥测异常都不得影响抢票主流程。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import threading
import time
from datetime import datetime

from runtime_paths import app_dir

try:
    from profile_config import IS_PUBLIC as _IS_PUBLIC
except Exception:
    _IS_PUBLIC = False

SCHEMA = 1
DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_TOTAL_BYTES = 200 * 1024 * 1024
DEFAULT_SUMMARY_ROTATE_BYTES = 20 * 1024 * 1024
DEFAULT_QUEUE_SIZE = 1024

_SENSITIVE_KEY_PARTS = (
    "cookie", "token", "authorization", "password", "passwd", "secret",
    "webhook", "phone", "mobile", "id_card", "id_no", "passenger_name",
    "passenger_id", "order_id", "order_ids", "order_no", "jsessionid",
    "uamtk", "rail_deviceid", "bank", "card_no", "email", "sms_code",
)
_SENSITIVE_KEY_EXACT = frozenset(("tk", "pwd", "pass", "key", "apikey", "api_key"))
_STOP = object()
_ACTIVE: "Telemetry | None" = None
_ACTIVE_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def get_version() -> str:
    try:
        with open(os.path.join(app_dir(), "VERSION"), "r", encoding="utf-8") as fh:
            return fh.read().strip() or "unknown"
    except Exception:
        return "unknown"


def stable_config_hash(snapshot) -> str:
    try:
        raw = json.dumps(
            sanitize(snapshot), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
    except Exception:
        raw = str(snapshot)
    return "c_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]


def _is_sensitive_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if not low:
        return False
    if low in _SENSITIVE_KEY_EXACT:
        return True
    return any(part in low for part in _SENSITIVE_KEY_PARTS)


def sanitize(value, *, depth: int = 0):
    """递归清洗：丢弃敏感键、截断长文本、只保留 JSON 安全标量。"""
    if depth > 6:
        return "[truncated]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 4) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.replace("\r", " ").replace("\n", " ")
        try:
            from logging_utils import redact_text
            text = redact_text(text)
        except Exception:
            pass
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        return text[:240]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            text_key = str(key)
            if _is_sensitive_key(text_key):
                continue
            out[text_key] = sanitize(item, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize(item, depth=depth + 1) for item in list(value)[:120]]
    try:
        return sanitize(str(value), depth=depth + 1)
    except Exception:
        return None


def _compact_json(record) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)


class Telemetry:
    """本地遥测写入器：有界队列 + 后台批量追加 + 同步写 run_summary。"""

    def __init__(
        self,
        directory: str,
        *,
        enabled: bool = True,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        summary_rotate_bytes: int = DEFAULT_SUMMARY_ROTATE_BYTES,
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ):
        self.directory = os.path.abspath(str(directory))
        self.enabled = bool(enabled)
        self.retention_days = max(1, int(retention_days))
        self.max_total_bytes = max(1024 * 1024, int(max_total_bytes))
        self.summary_rotate_bytes = max(64 * 1024, int(summary_rotate_bytes))
        self._queue: queue.Queue = queue.Queue(maxsize=max(8, int(queue_size)))
        self._dropped = 0
        self._dropped_lock = threading.Lock()
        self._summary_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._closed = False
        self._worker = None
        self._last_cleanup = 0.0
        if not self.enabled:
            return
        os.makedirs(self.directory, exist_ok=True)
        os.makedirs(os.path.join(self.directory, "exports"), exist_ok=True)
        self._worker = threading.Thread(
            target=self._writer_loop, name="telemetry-writer", daemon=True,
        )
        self._worker.start()
        self.cleanup()

    # ---------------- public API ----------------

    @property
    def dropped(self) -> int:
        with self._dropped_lock:
            return int(self._dropped)

    def record_event(
        self,
        event: str,
        *,
        data=None,
        run_id=None,
        version=None,
        mode=None,
        config_hash=None,
        sale_offset_ms=None,
        elapsed_ms=None,
        ts=None,
        mono_ms=None,
    ) -> bool:
        if not self.enabled or self._closed:
            return False
        record = {
            "schema": SCHEMA,
            "ts": ts or _now_iso(),
            "mono_ms": int(mono_ms if mono_ms is not None else time.monotonic() * 1000.0),
            "run_id": run_id,
            "version": version or get_version(),
            "mode": mode,
            "config_hash": config_hash,
            "event": str(event),
            "sale_offset_ms": (
                round(float(sale_offset_ms), 1)
                if isinstance(sale_offset_ms, (int, float)) and math.isfinite(sale_offset_ms)
                else None
            ),
            "elapsed_ms": (
                round(float(elapsed_ms), 1)
                if isinstance(elapsed_ms, (int, float)) and math.isfinite(elapsed_ms)
                else None
            ),
            "data": sanitize(data or {}),
        }
        try:
            self._queue.put_nowait(record)
            return True
        except queue.Full:
            with self._dropped_lock:
                self._dropped += 1
            return False

    def record_timeline(
        self,
        record: dict,
        *,
        run_id=None,
        version=None,
        mode=None,
        config_hash=None,
    ) -> bool:
        elapsed = record.get("elapsed")
        sale_offset = record.get("sale_offset")
        return self.record_event(
            record.get("event", "timeline"),
            data=record.get("fields") or {},
            run_id=run_id,
            version=version,
            mode=mode,
            config_hash=config_hash,
            sale_offset_ms=(
                float(sale_offset) * 1000.0 if isinstance(sale_offset, (int, float)) else None
            ),
            elapsed_ms=(
                float(elapsed) * 1000.0 if isinstance(elapsed, (int, float)) else None
            ),
        )

    def summary(self, record: dict) -> bool:
        """同步写一条运行汇总；写失败不影响调用方。"""
        if not self.enabled or self._closed:
            return False
        payload = sanitize(dict(record or {}))
        payload.setdefault("schema", SCHEMA)
        payload.setdefault("record_type", "run_summary")
        payload.setdefault("ts", _now_iso())
        payload.setdefault("run_id", record.get("run_id") if isinstance(record, dict) else None)
        line = _compact_json(payload) + "\n"
        try:
            with self._summary_lock:
                os.makedirs(self.directory, exist_ok=True)
                path = os.path.join(self.directory, "runs.jsonl")
                self._rotate_summary_if_needed_locked(path)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
            return True
        except Exception:
            return False

    def flush(self, timeout: float = 2.0) -> bool:
        if not self.enabled or self._closed or self._worker is None or not self._worker.is_alive():
            return True
        marker = threading.Event()
        try:
            self._queue.put(marker, timeout=max(0.05, timeout))
        except queue.Full:
            return False
        return bool(marker.wait(timeout=max(0.05, timeout)))

    def close(self, timeout: float = 2.0) -> None:
        if not self.enabled or self._closed:
            return
        try:
            self.flush(timeout=timeout)
        except Exception:
            pass
        self._closed = True
        if self._worker is not None and self._worker.is_alive():
            try:
                self._queue.put(_STOP, timeout=0.2)
            except queue.Full:
                pass
            self._worker.join(timeout=max(0.1, timeout))

    def cleanup(self) -> int:
        """按保留天数与总大小清理旧 events / 归档 runs；返回删除文件数。"""
        if not self.enabled:
            return 0
        removed = 0
        now = time.time()
        cutoff = now - self.retention_days * 86400
        try:
            for name in os.listdir(self.directory):
                if not (name.startswith("events-") and name.endswith(".jsonl")):
                    continue
                path = os.path.join(self.directory, name)
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                if mtime < cutoff:
                    try:
                        os.remove(path)
                        removed += 1
                    except OSError:
                        pass
            # 总大小上限：包含 events 与 runs 归档，按最旧优先删除
            all_files = []
            for name in os.listdir(self.directory):
                if (name.startswith("events-") and name.endswith(".jsonl")) or (
                    name.startswith("runs") and name.endswith(".jsonl")
                ):
                    path = os.path.join(self.directory, name)
                    try:
                        all_files.append((os.path.getmtime(path), os.path.getsize(path), path))
                    except OSError:
                        continue
            total = sum(size for _m, size, _p in all_files)
            for mtime, size, path in sorted(all_files):
                if total <= self.max_total_bytes:
                    break
                # 不删除当前正在写入的 runs.jsonl（除非它是唯一文件）
                if os.path.basename(path) == "runs.jsonl" and len(all_files) > 1:
                    continue
                try:
                    os.remove(path)
                    total -= size
                    removed += 1
                except OSError:
                    pass
        except Exception:
            pass
        self._last_cleanup = now
        return removed

    # ---------------- internals ----------------

    def _events_path_for(self, ts: str) -> str:
        day = str(ts or _now_iso())[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            day = time.strftime("%Y-%m-%d")
        return os.path.join(self.directory, "events-%s.jsonl" % day)

    def _rotate_summary_if_needed_locked(self, path: str) -> None:
        try:
            if os.path.exists(path) and os.path.getsize(path) >= self.summary_rotate_bytes:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                target = os.path.join(self.directory, "runs-archive-%s.jsonl" % stamp)
                suffix = 1
                while os.path.exists(target):
                    target = os.path.join(self.directory, "runs-archive-%s-%d.jsonl" % (stamp, suffix))
                    suffix += 1
                os.replace(path, target)
        except Exception:
            pass

    def _writer_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                now = time.time()
                if now - self._last_cleanup >= 6 * 3600:
                    try:
                        self.cleanup()
                    except Exception:
                        pass
                continue
            if item is _STOP:
                self._queue.task_done()
                break
            if isinstance(item, threading.Event):
                item.set()
                self._queue.task_done()
                continue
            batch = [item]
            markers = []
            stop_after = False
            # 小批量合并，降低磁盘次数；最多 64 条或 50ms 内已排队的事件
            deadline = time.monotonic() + 0.05
            while len(batch) < 64:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.002)
                    continue
                if nxt is _STOP:
                    stop_after = True
                    self._queue.task_done()
                    break
                if isinstance(nxt, threading.Event):
                    markers.append(nxt)
                    self._queue.task_done()
                    continue
                batch.append(nxt)
            try:
                by_path = {}
                for rec in batch:
                    try:
                        path = self._events_path_for(str(rec.get("ts", "")))
                        by_path.setdefault(path, []).append(_compact_json(rec) + "\n")
                    except Exception:
                        continue
                with self._io_lock:
                    os.makedirs(self.directory, exist_ok=True)
                    for path, lines in by_path.items():
                        try:
                            with open(path, "a", encoding="utf-8") as fh:
                                fh.writelines(lines)
                        except Exception:
                            continue
            except Exception:
                pass
            finally:
                for _ in batch:
                    try:
                        self._queue.task_done()
                    except Exception:
                        pass
                for marker in markers:
                    try:
                        marker.set()
                    except Exception:
                        pass
            if stop_after:
                break


def configure_telemetry(directory=None, *, enabled: bool = True, **kwargs):
    """配置进程级遥测；传 directory=None 或 enabled=False 关闭。"""
    global _ACTIVE
    if _IS_PUBLIC:
        # 公开版构建强制关闭本地遥测：不创建目录、不写 runs/events。
        enabled = False
        directory = None
    with _ACTIVE_LOCK:
        old = _ACTIVE
        _ACTIVE = None
    if old is not None:
        try:
            old.close(timeout=1.0)
        except Exception:
            pass
    if not enabled or not directory:
        return None
    try:
        new = Telemetry(directory, enabled=True, **kwargs)
    except Exception:
        return None
    with _ACTIVE_LOCK:
        _ACTIVE = new
    return new


def get_telemetry():
    if _IS_PUBLIC:
        return None
    with _ACTIVE_LOCK:
        return _ACTIVE


def shutdown_telemetry() -> None:
    configure_telemetry(None)
