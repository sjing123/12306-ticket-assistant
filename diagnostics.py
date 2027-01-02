# -*- coding: utf-8 -*-
"""一键导出脱敏诊断包（zip）：只含日志/运行摘要/配置摘要，不含 Cookie、通知密钥与完整订单号。

供排障/求助使用；脱敏后再打包，默认输出到用户桌面（测试可指定 dest_dir）。
"""
from __future__ import annotations

import json
import os
import platform
import re
import sys
import time
import zipfile

from logging_utils import redact_text

_ORDER_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z])(\d{2})\d{3,}(\d{3})(?![A-Za-z0-9])")
_USER_PATH_RE = re.compile(r"(?i)([a-z]:\\Users\\)[^\\\s\"']+")


def mask_order_numbers(text: object) -> str:
    """把形如 E359389847 的 12306 订单号打码为 E35***847。"""
    return _ORDER_RE.sub(r"\1\2***\3", str(text or ""))


def sanitize_diagnostic_text(text: object) -> str:
    """日志/摘要脱敏：先去密钥参数与通知 URL 密钥，再打码订单号与本机用户名路径。"""
    value = redact_text(str(text or ""))
    value = mask_order_numbers(value)
    value = _USER_PATH_RE.sub(r"\1***", value)
    return value


def _sanitize_obj(value, depth: int = 0):
    if depth > 6:
        return "…"
    if isinstance(value, str):
        return sanitize_diagnostic_text(value)
    if isinstance(value, dict):
        return {str(k): _sanitize_obj(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_obj(v, depth + 1) for v in value[:200]]
    return value


def _read_version(app_root: str) -> str:
    try:
        with open(os.path.join(app_root, "VERSION"), "r", encoding="utf-8") as fh:
            return fh.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _config_summary(app_root: str) -> str:
    """只输出是否已配置的摘要，不输出任何密钥/URL/Cookie/行程内容。"""
    lines = ["配置摘要（不含 Cookie / 通知密钥 / 具体行程）"]
    path = os.path.join(app_root, "config.yaml")
    lines.append("config.yaml 存在：%s" % ("是" if os.path.exists(path) else "否"))
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raw = {}
        runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
        notify = runtime.get("notify") if isinstance(runtime.get("notify"), dict) else {}
        flags = []
        for key, label in (("wecom_webhook", "企业微信"), ("serverchan_key", "Server酱"), ("bark_url", "Bark")):
            flags.append("%s=%s" % (label, "已配置" if str(notify.get(key) or "").strip() else "未配置"))
        lines.append("通知渠道：" + "，".join(flags))
        lines.append("targets 数量：%s" % (len(raw.get("targets") or []) if isinstance(raw.get("targets"), list) else 0))
        lines.append("accounts 数量：%s" % (len(raw.get("accounts") or []) if isinstance(raw.get("accounts"), list) else 0))
        lines.append("station_aliases 存在：%s" % ("是" if raw.get("station_aliases") else "否"))
    except Exception as exc:
        lines.append("config.yaml 解析失败：%s" % exc.__class__.__name__)
    # 账号缓存只报文件数量，不读内容（也不调用 DPAPI 解密）。
    try:
        accounts_dir = os.path.join(app_root, "cache", "accounts")
        count = 0
        if os.path.isdir(accounts_dir):
            count = sum(1 for name in os.listdir(accounts_dir) if name.endswith(".txt"))
        lines.append("本地账号缓存文件数量：%d" % count)
    except OSError:
        lines.append("本地账号缓存文件数量：无法读取")
    return "\n".join(lines) + "\n"


def _tail_text(path: str, max_bytes: int) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                chunk = fh.read()
                # 从第一个换行后开始，避免截断半行
                newline = chunk.find(b"\n")
                if newline >= 0:
                    chunk = chunk[newline + 1:]
            else:
                chunk = fh.read()
        return chunk.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _history_text(app_root: str) -> str:
    path = os.path.join(app_root, "cache", "run_history.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            data = data[-50:]
        return json.dumps(_sanitize_obj(data), ensure_ascii=False, indent=2)
    except Exception:
        return "（无运行历史或读取失败）"


def _telemetry_summary(app_root: str) -> str:
    try:
        import run_stats
        runs_path = os.path.join(app_root, "cache", "telemetry", "runs.jsonl")
        if not os.path.exists(runs_path):
            return "（无本地遥测 runs.jsonl）\n"
        records = run_stats.load_runs(runs_path, limit=500)
        summary = run_stats.aggregate_runs(records, limit=200)
        return sanitize_diagnostic_text(run_stats.format_summary(summary)) + "\n"
    except Exception as exc:
        return "（遥测摘要读取失败：%s）\n" % exc.__class__.__name__


def build_diagnostic_bundle(dest_dir: str | None = None, *, app_root: str | None = None,
                            log_dir: str | None = None, max_log_bytes: int = 1_000_000) -> str:
    """生成脱敏诊断包 zip 并返回路径。默认 app_root=运行目录，dest_dir=桌面（不存在则 app_root）。"""
    if app_root is None:
        from runtime_paths import app_dir
        app_root = app_dir()
    app_root = os.path.abspath(app_root)
    if log_dir is None:
        log_dir = os.path.join(app_root, "cache", "logs")
    if dest_dir is None:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        dest_dir = desktop if os.path.isdir(desktop) else app_root
    os.makedirs(dest_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = "12306诊断包_%s" % stamp
    zip_path = os.path.join(dest_dir, base + ".zip")
    suffix = 1
    while os.path.exists(zip_path):
        suffix += 1
        zip_path = os.path.join(dest_dir, "%s_%d.zip" % (base, suffix))

    info_lines = [
        "12306 选票助手 脱敏诊断包",
        "生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "版本：v%s" % _read_version(app_root),
        "Python：%s" % platform.python_version(),
        "平台：%s" % platform.platform(),
        "运行形态：%s" % ("打包 exe" if getattr(sys, "frozen", False) else "源码运行"),
        "",
        "内容说明：",
        "  info.txt              本文件",
        "  config_summary.txt    配置是否已设置的摘要（不含 Cookie / 通知密钥 / 具体行程）",
        "  logs/ticket12306.log  最近日志尾部（密钥参数与通知 URL 已打码，订单号已打码，本机用户路径已隐藏）",
        "  run_history.json      最近 50 条运行历史（已同样脱敏）",
        "  telemetry_summary.txt 本地遥测聚合摘要（runs.jsonl，只读聚合）",
    ]
    log_text = sanitize_diagnostic_text(_tail_text(os.path.join(log_dir, "ticket12306.log"), max_log_bytes))

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("info.txt", "\n".join(info_lines) + "\n")
        zf.writestr("config_summary.txt", _config_summary(app_root))
        zf.writestr("logs/ticket12306.log", log_text)
        zf.writestr("run_history.json", _history_text(app_root))
        zf.writestr("telemetry_summary.txt", _telemetry_summary(app_root))
    return zip_path
