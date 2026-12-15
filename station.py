# -*- coding: utf-8 -*-
"""站点名称 -> 电报码；7 天缓存、原子写入、下载失败时回退过期缓存。"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time

import requests

from session import UA
from runtime_paths import app_dir

logger = logging.getLogger("ticket12306.station")
HERE = app_dir()
CACHE_DIR = os.path.join(HERE, "cache")
CACHE_FILE = os.path.join(CACHE_DIR, "stations.json")
STATION_URL = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"


def _parse_station_js(body: str) -> dict:
    if "@" not in body or "=" not in body:
        raise RuntimeError("station_name.js 格式异常，可能被风控拦截")
    payload = body.split("=", 1)[1].strip().strip("';\"")
    mapping: dict[str, str] = {}
    for chunk in payload.split("@"):
        if not chunk:
            continue
        parts = chunk.split("|")
        if len(parts) < 3 or not parts[1] or not parts[2]:
            continue
        cn_name, telecode = parts[1], parts[2]
        mapping[cn_name] = telecode
        mapping[cn_name.replace(" ", "")] = telecode
        if len(parts) >= 5 and parts[4]:
            mapping[parts[4]] = telecode
    if not mapping:
        raise RuntimeError("站名表解析结果为空")
    return mapping


def _download() -> dict:
    resp = requests.get(STATION_URL, headers={"User-Agent": UA}, timeout=15)
    resp.raise_for_status()
    return _parse_station_js(resp.text)


def _read_cache(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) and data else None
    except (OSError, ValueError, TypeError):
        return None


def _atomic_write(path: str, mapping: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".stations-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(mapping, fh, ensure_ascii=False)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def load_stations(force: bool = False) -> dict:
    cached = _read_cache(CACHE_FILE)
    fresh = False
    if cached is not None and not force:
        try:
            fresh = time.time() - os.path.getmtime(CACHE_FILE) < 7 * 86400
        except OSError:
            fresh = False
    if fresh:
        return cached

    try:
        mapping = _download()
        _atomic_write(CACHE_FILE, mapping)
        return mapping
    except Exception as exc:
        if cached is not None:
            logger.warning("站名表更新失败，暂用过期缓存：%s", exc.__class__.__name__)
            return cached
        raise RuntimeError("站名表下载失败且本地无可用缓存") from exc


def code_of(name: str, mapping: dict | None = None) -> str:
    mapping = mapping if mapping is not None else load_stations()
    key = str(name or "").strip().replace(" ", "")
    if key not in mapping:
        raise KeyError("未知站名: %s（请确认是标准中文站名）" % name)
    return mapping[key]


if __name__ == "__main__":
    data = load_stations(force=True)
    print("站点条目数:", len(data))
    for sample in ("北京南", "上海虹桥", "广州南", "深圳北", "杭州东", "成都东"):
        try:
            print("  %s -> %s" % (sample, code_of(sample, data)))
        except KeyError as exc:
            print("  %s" % exc)
