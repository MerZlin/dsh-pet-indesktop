"""多宠 Agent 联动路由（纯逻辑，零 Qt、零文件 IO）。

全局配置键 ``ai_agent_pet_routes`` 以 ``{"<slot>": "<source>"}`` 记录每只宠的联动绑定：

* 缺省或 ``"all"`` / ``"*"``：接收所有未被独占的来源；
* ``"none"`` / ``"off"``：该宠不参与 Agent 联动；
* 具体来源键（如 ``"dsh"``、``"agy"``、``"claude"``，也支持逗号分隔多个如 ``"dsh,claude"``）：
  显式绑定该来源。

未配置任何路由（清洗后为空字典）时返回 ``RouteDecision(use_default=True)``，
100% 沿用单宠 / 活跃宠默认行为。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Sequence

ROUTE_ALL = "all"
ROUTE_NONE = "none"

_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """单条事件的目标槽位裁决。"""

    use_default: bool
    slots: tuple[int, ...] = ()


def _parse_slot(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    try:
        slot = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return slot if slot >= 0 else None


def _normalize_binding(raw: object) -> str:
    text = str(raw if raw is not None else "").strip().lower()
    if not text or text in (ROUTE_ALL, "*"):
        return ROUTE_ALL
    if text in (ROUTE_NONE, "off", "disabled"):
        return ROUTE_NONE
    parts: list[str] = []
    seen: set[str] = set()
    for token in text.split(","):
        item = token.strip().lower()
        if not item:
            continue
        if item in (ROUTE_ALL, "*"):
            return ROUTE_ALL
        if item in (ROUTE_NONE, "off", "disabled"):
            continue
        if _KEY_RE.match(item) and item not in seen:
            seen.add(item)
            parts.append(item)
    if not parts:
        return ROUTE_ALL
    parts.sort()
    return ",".join(parts)


def normalize_pet_routes(raw: object) -> dict[str, str]:
    """清洗 ``ai_agent_pet_routes``；全默认或非法内容均归一为 ``{}``。"""
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, str] = {}
    for raw_slot, raw_target in raw.items():
        slot = _parse_slot(raw_slot)
        if slot is None:
            continue
        binding = _normalize_binding(raw_target)
        if binding == ROUTE_ALL:
            continue
        cleaned[str(slot)] = binding
    return dict(sorted(cleaned.items(), key=lambda item: int(item[0])))


def _binding_tokens(binding: str) -> frozenset[str]:
    if not binding or binding in (ROUTE_ALL, ROUTE_NONE):
        return frozenset()
    return frozenset(part for part in binding.split(",") if part)


def resolve_target_slots(
    agent: str,
    active_slots: Sequence[int],
    routes: Mapping[str, str] | None,
) -> RouteDecision:
    """按配置路由表决定 ``agent`` 事件应投递给哪些在线桌宠槽位。"""
    normalized = normalize_pet_routes(routes)
    if not normalized:
        return RouteDecision(use_default=True, slots=())

    slots = tuple(
        sorted({slot for raw in active_slots if (slot := _parse_slot(raw)) is not None})
    )
    if not slots:
        return RouteDecision(use_default=True, slots=())

    source = str(agent or "").strip().lower()
    if source:
        matched = [
            slot
            for slot in slots
            if source in _binding_tokens(normalized.get(str(slot), ROUTE_ALL))
        ]
        if matched:
            return RouteDecision(use_default=False, slots=tuple(matched))

    fallback = [
        slot
        for slot in slots
        if normalized.get(str(slot), ROUTE_ALL) == ROUTE_ALL
    ]
    if fallback:
        return RouteDecision(use_default=False, slots=(fallback[0],))

    return RouteDecision(use_default=False, slots=())
