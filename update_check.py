# -*- coding: utf-8 -*-
"""检查 GitHub 公开仓库最新版本（只读请求，失败不影响主流程）。"""
from __future__ import annotations

import json
import base64
import re
import urllib.error
import urllib.request

REPO = "sjing123/12306-ticket-assistant"
PROJECT_URL = "https://github.com/%s" % REPO
RAW_VERSION_URL = "https://raw.githubusercontent.com/%s/main/VERSION" % REPO
CDN_VERSION_URL = "https://cdn.jsdelivr.net/gh/%s@main/VERSION" % REPO
API_CONTENTS_VERSION = "https://api.github.com/repos/%s/contents/VERSION?ref=main" % REPO
# 兼容旧变量名：现在指向仓库主页（Releases 页可能仍是旧版本，不再作为版本来源）。
RELEASES_URL = PROJECT_URL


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


def _get_text(url: str, timeout: float = 2.5) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": "ticket12306-update-check", "Accept": "*/*"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(4096).decode("utf-8", errors="replace")


def fetch_latest_version(timeout: float = 2.5) -> dict | None:
    """返回 {'tag': 'v1.6.2', 'url': ...} 或 None（网络失败）。

    版本号一律以公开仓库主分支 `main/VERSION` 为唯一来源：
    1) raw.githubusercontent.com（小文件，通常 <1s）；
    2) jsDelivr CDN 镜像；
    3) GitHub API contents?ref=main（base64 解码）。
    不再读取 releases/latest 或 tags（历史 Release 可能滞后，导致一会儿 1.3 一会儿 1.6）。
    """
    def _parse(raw: str, source: str):
        first_line = next((line.strip() for line in str(raw or "").splitlines() if line.strip()), "")
        if re.fullmatch(r"v?\d+(?:\.\d+){0,2}", first_line):
            tag = first_line if first_line.startswith("v") else "v" + first_line
            return {"tag": tag, "url": PROJECT_URL, "name": "main/VERSION", "source": source}
        return None

    raw_timeout = min(float(timeout), 2.5)
    try:
        result = _parse(_get_text(RAW_VERSION_URL, timeout=raw_timeout), "raw")
        if result:
            return result
    except Exception:
        pass
    try:
        result = _parse(_get_text(CDN_VERSION_URL, timeout=min(2.0, raw_timeout)), "cdn")
        if result:
            return result
    except Exception:
        pass
    try:
        data = _get_json(API_CONTENTS_VERSION, timeout=min(1.5, raw_timeout))
        if isinstance(data, dict) and isinstance(data.get("content"), str):
            raw = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
            result = _parse(raw, "github_api")
            if result:
                return result
    except Exception:
        pass
    return None


def build_update_message(info: dict | None, current_version: str, *, is_public: bool) -> str:
    current = str(current_version or "").strip() or "unknown"
    if not isinstance(info, dict) or not info.get("tag"):
        return (
            "检查新版本失败：暂时无法连接 GitHub 获取公开仓库 main/VERSION。\n"
            "当前版本：v%s\n可手动查看：%s" % (current, RELEASES_URL)
        )
    tag = str(info.get("tag") or "")
    url = str(info.get("url") or RELEASES_URL)
    if is_public:
        if is_newer(tag, current):
            message = (
                "发现公开版新版本：%s（当前 v%s）\n更新说明/下载：%s\n"
                "下载新版后退出本程序（可从托盘退出），解压/覆盖后重新启动即可。" % (tag, current, url)
            )
        else:
            message = "当前公开版已是最新：v%s（GitHub 最新：%s）\n发布页：%s" % (current, tag, url)
    else:
        message = (
            "个人版当前版本：v%s\nGitHub 公开仓库最新版本：%s（个人版与公开版版本号各自独立）\n发布页：%s"
            % (current, tag, url)
        )
    details = _release_detail_lines(info)
    if details:
        message += "\n\n" + "\n".join(details)
    return message


def _release_detail_lines(info: dict) -> list[str]:
    """Release 摘要与附件 SHA-256（Release API 里没有 digest 时提示以发布页为准）。"""
    lines: list[str] = []
    summary = str(info.get("release_summary") or "").strip()
    if summary:
        lines.append("更新摘要（Release 正文节选）：")
        lines.extend("  " + line for line in summary.splitlines()[:8] if line.strip())
    for asset in (info.get("assets") or [])[:3]:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        sha = str(asset.get("sha256") or "")
        if name:
            lines.append(
                "附件：%s%s" % (name, ("  SHA-256: " + sha) if sha else "（SHA-256 见发布页）")
            )
    return lines


def fetch_release_details(tag: str, timeout: float = 2.5) -> dict:
    """尽力读取 GitHub Release 详情：摘要 + 附件名/SHA-256；失败返回 {}（不影响版本检查）。"""
    tag_text = str(tag or "").strip()
    if not tag_text:
        return {}
    url = "https://api.github.com/repos/%s/releases/tags/%s" % (REPO, tag_text)
    data = _get_json(url, timeout=timeout)
    if not isinstance(data, dict):
        return {}
    body = str(data.get("body") or "").replace("\r\n", "\n").strip()
    summary = (body[:500] + "…") if len(body) > 500 else body
    body_hashes = re.findall(r"(?i)\b[0-9a-f]{64}\b", body)
    assets = []
    for item in data.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        digest = str(item.get("digest") or "").strip()
        sha = ""
        if digest.lower().startswith("sha256:"):
            sha = digest.split(":", 1)[1].strip()
        elif re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            sha = digest
        if not sha and len(body_hashes) == 1 and name.lower().endswith(".zip"):
            # 发布说明只写了一个 SHA-256 时，归到便携版 zip 附件（若有多个哈希则不猜）。
            sha = body_hashes[0].lower()
        assets.append({"name": name, "size": item.get("size"), "sha256": sha})
    return {
        "release_summary": summary,
        "assets": assets,
        "published_at": str(data.get("published_at") or ""),
    }
