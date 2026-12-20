# -*- coding: utf-8 -*-
"""Cookie 体检：字段完整性 + 真实登录态探活。

明确传入 --file 时只读该文件且缺失即报错；默认优先配置文件内 Cookie，
其次读取与配置账号同名的已保存账号，最后才使用唯一的本地账号。
"""
from __future__ import annotations

import argparse
import os
import sys

import yaml

from credentials import list_accounts, read_cookie_file
from domain import mask_name
from errors import ConfigError, TicketError
from login_qr import verify_cookie
from logging_utils import redact_text
from runtime_paths import app_dir
from session import (
    RECOMMENDED_COOKIES, REQUIRED_COOKIES, TOKEN_COOKIES, missing_from_jar,
)

HERE = app_dir()
DEFAULT_CONFIG = os.path.join(HERE, "config.yaml")


def parse_cookie(cookie: str) -> dict:
    jar = {}
    for pair in (cookie or "").split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        key = key.strip()
        if key and not key.startswith("$"):
            jar[key] = value.strip()
    return jar


def mask(value: str) -> str:
    if len(value) <= 6:
        return "*" * len(value)
    return value[:2] + "..." + value[-2:]


def _read_config_accounts(path: str) -> list[dict]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    except OSError:
        return []
    except yaml.YAMLError as exc:
        raise ConfigError("配置 YAML 解析失败") from exc
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(accounts, list):
        return []
    return [item for item in accounts if isinstance(item, dict)]


def load_cookie(args) -> tuple[str, str]:
    """返回 (cookie, 来源描述)。来源描述不含 Cookie 值。"""
    if args.file:
        if not os.path.isfile(args.file):
            raise ConfigError("指定的 Cookie 文件不存在: %s" % args.file)
        return read_cookie_file(args.file), "指定文件"
    if args.stdin:
        return sys.stdin.read().strip(), "标准输入"

    stored = list_accounts()
    stored_map = dict(stored)
    if args.account:
        if args.account not in stored_map:
            raise ConfigError("本地账号缓存中未找到: %s" % args.account)
        return stored_map[args.account], "账号缓存 %s" % args.account

    configured = _read_config_accounts(args.config)
    for item in configured:
        cookie = str(item.get("cookie") or "").strip()
        if cookie:
            return cookie, "配置文件内联 Cookie"
    if configured:
        name = str(configured[0].get("name") or "").strip()
        if name and name in stored_map:
            return stored_map[name], "配置账号对应的本地缓存 %s" % name
    if "默认" in stored_map:
        return stored_map["默认"], "本地默认账号"
    if len(stored) == 1:
        return stored[0][1], "本地账号 %s" % stored[0][0]
    if stored:
        raise ConfigError("本地存在多个账号，请用 --account 指定，或显式传入 --file")
    raise ConfigError("没有可用 Cookie：先扫码登录，或使用 --file / --stdin 提供")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="12306 Cookie 体检")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    parser.add_argument("--file", default="", help="显式读取 Cookie 文件；文件缺失时直接报错")
    parser.add_argument("--account", default="", help="读取 cache/accounts 中保存的账号")
    parser.add_argument("--stdin", action="store_true", help="从标准输入读取 Cookie，避免进入命令历史")
    args = parser.parse_args(argv)

    try:
        cookie, source = load_cookie(args)
    except ConfigError as exc:
        print("[fail] %s" % exc)
        return 2
    if not cookie:
        print("[fail] Cookie 内容为空（来源：%s）" % source)
        return 2

    jar = parse_cookie(cookie)
    print("[info] 来源: %s；Cookie 字段数: %d" % (source, len(jar)))
    missing = missing_from_jar(jar)
    for key in REQUIRED_COOKIES:
        if key in jar:
            print("  [ok]   %-16s %s" % (key, mask(jar[key])))
        else:
            print("  [miss] %-16s" % key)

    token = next((key for key in TOKEN_COOKIES if key in jar), None)
    if token:
        print("  [ok]   %-16s %s" % (token, mask(jar[token])))
    else:
        print("  [miss] %-16s" % "tk/uamtk")

    for key in RECOMMENDED_COOKIES:
        if key in jar:
            print("  [ok]   %-16s %s" % (key, mask(jar[key])))
        else:
            print("  [warn] %-16s 缺失（风控增强字段）" % key)

    extras = [
        key for key in jar
        if key.startswith("BIGipServer") or key in ("RAIL_CM", "_passport_session")
    ]
    if extras:
        print("  [extra] %s" % ", ".join(extras))

    print("[probe] 登录态探活 ...")
    try:
        logged, names = verify_cookie(cookie)
    except TicketError as exc:
        print("  请求失败：%s" % redact_text(exc))
        print("\n[FAIL] 探活未完成，未取得登录结论")
        return 1
    if not logged:
        print("\n[FAIL] 登录态无效或业务接口返回未登录，请重新登录")
        return 1
    print("  passengers/query: 已登录，常用联系人 %d 人" % len(names))
    for name in names[:10]:
        print("     - %s" % mask_name(name))

    print("")
    if not missing:
        print("[PASS] 登录态有效")
        return 0
    print("[WARN] 登录态有效，但缺少关键 Cookie 字段: %s" % ", ".join(missing))
    return 1


if __name__ == "__main__":
    sys.exit(main())
