# -*- coding: utf-8 -*-
"""检查 GitHub 公开仓库最新版本（只读请求，失败不影响主流程）。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

REPO = "sjing123/12306-ticket-assistant"
API_LATEST_RELEASE = "https://api.github.com/repos/%s/releases/latest" % REPO
API_TAGS = "https://api.github.com/repos/%s/tags?per_page=1" % REPO
RELEASES_URL = "https://github.com/%s/releases" % REPO


def parse_version(text: str) -> tuple:
    match = re.search(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(text or ""))
    if not match:
        return ()
    return tuple(int(part or 0) for part in match.groups())


def is_newer(candidate: str, current: str) -> bool:
    left, right = parse_version(candidate), parse_version(current)
    return bool(left and right and left > right)


def _get_json(url: str, timeout: float = 6.0):
    request = urllib.request.Request(
        url, headers={
            "User-Agent": "ticket12306-update-check",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(200000).decode("utf-8", errors="replace")
    return json.loads(raw)


def fetch_latest_version(timeout: float = 6.0) -> dict | None:
    """返回 {'tag': 'v1.5.0', 'url': ...} 或 None（无 release/tag 或网络失败）。"""
    try:
        data = _get_json(API_LATEST_RELEASE, timeout=timeout)
        if isinstance(data, dict) and (data.get("tag_name") or data.get("name")):
            tag = str(data.get("tag_name") or data.get("name"))
            return {
                "tag": tag,
                "url": str(data.get("html_url") or RELEASES_URL),
                "name": str(data.get("name") or tag),
            }
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 404):
            return None
    except Exception:
        return None
    try:
        data = _get_json(API_TAGS, timeout=timeout)
        if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("name"):
            tag = str(data[0]["name"])
            return {"tag": tag, "url": RELEASES_URL, "name": tag}
    except Exception:
        return None
    return None


def build_update_message(info: dict | None, current_version: str, *, is_public: bool) -> str:
    current = str(current_version or "").strip() or "unknown"
    if not isinstance(info, dict) or not info.get("tag"):
        return (
            "检查新版本失败：暂时无法连接 GitHub（或仓库尚未发布 Release/Tag）。\n"
            "当前版本：v%s\n可手动查看：%s" % (current, RELEASES_URL)
        )
    tag = str(info.get("tag") or "")
    url = str(info.get("url") or RELEASES_URL)
    if is_public:
        if is_newer(tag, current):
            return (
                "发现公开版新版本：%s（当前 v%s）\n更新说明/下载：%s\n"
                "下载新版后退出本程序（可从托盘退出），解压/覆盖后重新启动即可。" % (tag, current, url)
            )
        return "当前公开版已是最新：v%s（GitHub 最新：%s）\n发布页：%s" % (current, tag, url)
    return (
        "个人版当前版本：v%s\nGitHub 公开仓库最新版本：%s（个人版与公开版版本号各自独立）\n发布页：%s"
        % (current, tag, url)
    )
