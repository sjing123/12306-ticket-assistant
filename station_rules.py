# -*- coding: utf-8 -*-
"""受控站点替换规则：只使用显式白名单，不做同城/前缀/方位词/相似度推断。

规则结构按端点独立维护：
    station_aliases:
      长沙:
        departure: ["长沙南"]
        arrival: ["长沙南"]

内置白名单只包含用户明确确认的“长沙 <-> 长沙南”。邵阳不配置任何替换，
因此“邵阳北”绝不会因名称相近而被当作“邵阳”的同城站。
"""
from __future__ import annotations

from dataclasses import dataclass

ENDPOINTS = ("departure", "arrival")
ENDPOINT_LABELS = {"departure": "出发", "arrival": "到达"}

# 显式维护的初始白名单。这里的“双向”是同城站点本身的可替代关系，
# 每一端是否启用仍由 departure / arrival 分别控制。
BUILTIN_STATION_ALIASES = {
    "长沙": {
        "departure": ["长沙南"],
        "arrival": ["长沙南"],
    },
}


def _clean_station(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s 应为非空站名" % label)
    return value.strip()


@dataclass(frozen=True)
class StationAliasRules:
    """每个端点独立的替换白名单；值不包含原站名。"""

    departure: tuple[tuple[str, tuple[str, ...]], ...] = ()
    arrival: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @classmethod
    def default(cls) -> "StationAliasRules":
        return parse_station_aliases()

    def endpoint_map(self, endpoint: str) -> dict[str, tuple[str, ...]]:
        if endpoint == "departure":
            return dict(self.departure)
        if endpoint == "arrival":
            return dict(self.arrival)
        raise ValueError("未知站点端点: %s" % endpoint)

    def aliases_for(self, endpoint: str, station: str) -> tuple[str, ...]:
        key = str(station or "").strip()
        return self.endpoint_map(endpoint).get(key, ())


def parse_station_aliases(raw=None, *, include_defaults: bool = True) -> StationAliasRules:
    """解析并合并站点替换配置；同一站点同一端点后写覆盖前写。"""
    merged = {"departure": {}, "arrival": {}}
    sources = []
    if include_defaults:
        sources.append(BUILTIN_STATION_ALIASES)
    if raw is not None:
        sources.append(raw)
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("station_aliases 应为映射对象")
        for raw_station, scopes in source.items():
            station = _clean_station(raw_station, "station_aliases 的站点")
            if not isinstance(scopes, dict):
                raise ValueError("station_aliases.%s 应为映射对象" % station)
            unknown = sorted(set(scopes) - set(ENDPOINTS))
            if unknown:
                raise ValueError(
                    "station_aliases.%s 含未知端点: %s"
                    % (station, ", ".join(str(item) for item in unknown))
                )
            if not scopes:
                raise ValueError("station_aliases.%s 至少需要配置 departure 或 arrival" % station)
            for endpoint, values in scopes.items():
                if not isinstance(values, list):
                    raise ValueError("station_aliases.%s.%s 应为列表" % (station, endpoint))
                cleaned: list[str] = []
                for index, item in enumerate(values):
                    alias = _clean_station(
                        item, "station_aliases.%s.%s[%d]" % (station, endpoint, index)
                    )
                    if alias == station:
                        raise ValueError(
                            "station_aliases.%s.%s 不能包含原站名自身" % (station, endpoint)
                        )
                    if alias not in cleaned:
                        cleaned.append(alias)
                # 空列表是显式关闭：覆盖内置默认值。
                merged[endpoint][station] = tuple(cleaned)
    return StationAliasRules(
        departure=tuple(sorted(merged["departure"].items(), key=lambda item: item[0])),
        arrival=tuple(sorted(merged["arrival"].items(), key=lambda item: item[0])),
    )


def station_choices(station: str, endpoint: str, rules: StationAliasRules, code_lookup):
    """返回 [(站名, 电报码), ...]，目标站永远排第一，仅附加该端点白名单中的站。"""
    if endpoint not in ENDPOINTS:
        raise ValueError("未知站点端点: %s" % endpoint)
    primary = _clean_station(station, ENDPOINT_LABELS[endpoint] + "站")
    choices = [(primary, code_lookup(primary))]
    seen_codes = {str(choices[0][1]).upper()}
    for alias in rules.aliases_for(endpoint, primary):
        code = code_lookup(alias)
        key = str(code).upper()
        if key in seen_codes:
            continue
        choices.append((alias, code))
        seen_codes.add(key)
    return tuple(choices)
