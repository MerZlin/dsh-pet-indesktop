"""叠叠乐多层姿态与事件动画的语义选择（零 Qt，纯逻辑）。

按角色目录 ``GraphCatalog`` 的真实动画名匹配叠叠乐语义。优先级固定为：
专属自定义命名（``stack_*`` / ``叠叠乐-*``）→ 主语义关键词 → 次选语义关键词
→ ``TOUCH_BODY`` → ``SAY`` → ``DEFAULT`` → ``IDEL`` 兜底。所有候选都必须经过
``AnimationPolicy.manual_allowed``，且默认排除 ``RAISED_STATIC`` /
``RAISED_DYNAMIC`` / ``EVENT``；仅 ``pull_out`` 在主池未命中时兼容
``RAISED_DYNAMIC``（仍需 policy 允许）。
"""

from __future__ import annotations

import math
import random
from typing import Sequence

from ..contracts.content import AnimationSpec
from .animation_policy import AnimationPolicy
from .catalog import GraphCatalog
from .enums import GraphType

#: 塔晃动强度达到该值后，稳态层位切换为 wobble / base_heavy 姿态。
WOBBLE_ANIM_THRESHOLD = 0.35

STACK_BASE_LIGHT = "base_light"
STACK_BASE_HEAVY = "base_heavy"
STACK_MIDDLE = "middle"
STACK_TOP = "top"
STACK_LAND = "land"
STACK_WOBBLE = "wobble"
STACK_POKE = "poke"
STACK_PULL_OUT = "pull_out"
STACK_COLLAPSE = "collapse"
STACK_TIRED_LEAVE = "tired_leave"

STACK_ANIM_TAGS: tuple[str, ...] = (
    STACK_BASE_LIGHT,
    STACK_BASE_HEAVY,
    STACK_MIDDLE,
    STACK_TOP,
    STACK_LAND,
    STACK_WOBBLE,
    STACK_POKE,
    STACK_PULL_OUT,
    STACK_COLLAPSE,
    STACK_TIRED_LEAVE,
)

# 专属命名先于普通语义池匹配；普通池会跳过这些名字，避免跨标签串味。
_CUSTOM_KEYWORDS: dict[str, tuple[str, ...]] = {
    STACK_BASE_LIGHT: ("stack_base_light", "叠叠乐-轻压", "叠叠乐-底座"),
    STACK_BASE_HEAVY: (
        "stack_base_heavy",
        "叠叠乐-重压",
        "叠叠乐-底层重压",
        "叠叠乐-底层",
    ),
    STACK_MIDDLE: ("stack_middle", "stack_mid", "叠叠乐-中层", "叠叠乐-夹心"),
    STACK_TOP: ("stack_top", "叠叠乐-顶层", "叠叠乐-塔顶"),
    STACK_LAND: ("stack_land", "stack_landing", "叠叠乐-落地", "叠叠乐-落顶"),
    STACK_WOBBLE: (
        "stack_wobble",
        "stack_shake",
        "叠叠乐-摇晃",
        "叠叠乐-晃动",
        "叠叠乐-摇摆",
    ),
    STACK_POKE: ("stack_poke", "stack_poked", "叠叠乐-戳", "叠叠乐-轻戳"),
    STACK_PULL_OUT: (
        "stack_pull_out",
        "stack_pullout",
        "stack_pull",
        "叠叠乐-抽出",
        "叠叠乐-拔出",
        "叠叠乐-离塔",
    ),
    STACK_COLLAPSE: (
        "stack_collapse",
        "stack_scatter",
        "stack_fall",
        "叠叠乐-倒塌",
        "叠叠乐-散架",
        "叠叠乐-翻倒",
    ),
    STACK_TIRED_LEAVE: (
        "stack_tired_leave",
        "stack_tired",
        "stack_leave",
        "叠叠乐-疲倦",
        "叠叠乐-疲惫",
        "叠叠乐-离塔",
    ),
}

_PRIMARY_KEYWORDS: dict[str, tuple[str, ...]] = {
    STACK_BASE_LIGHT: (
        "原地重力下蹲压缩",
        "憋气鼓腮",
        "深蹲举杠铃",
        "服务生托盘",
        "待机呼吸休闲",
        "悠闲哼歌",
        "瑜伽树式",
        "单脚闭眼平衡",
        "carry",
        "hold",
    ),
    STACK_BASE_HEAVY: (
        "垂头叹气冒汗",
        "脚麻了",
        "原地重力下蹲压缩",
        "深蹲举杠铃",
        "平板支撑",
        "憋气鼓腮",
        "举哑铃弯举",
        "生气鼓腮跺脚",
        "被落叶淹没",
        "负重",
        "承重",
        "重压",
        "heavy",
        "strain",
    ),
    STACK_MIDDLE: (
        "单脚闭眼平衡",
        "瑜伽树式",
        "踩高跷",
        "漂浮踏步",
        "憋气鼓腮",
        "原地重力下蹲压缩",
        "服务生托盘",
        "害羞惊讶",
        "平衡",
        "夹心",
        "balance",
    ),
    STACK_TOP: (
        "雀跃庆祝",
        "得意炫耀转圈",
        "开心跃动",
        "狂喜原地跳",
        "观星指认",
        "元气挥手",
        "挠痒咯咯笑",
        "轻快摇摆舞",
        "悠闲哼歌",
        "超大伸懒腰",
        "cheer",
        "happy",
    ),
    STACK_LAND: (
        "原地重力下蹲压缩",
        "深蹲举杠铃",
        "单脚闭眼平衡",
        "开心跃动",
        "狂喜原地跳",
        "雀跃庆祝",
        "落地",
        "缓冲",
        "land",
    ),
    STACK_WOBBLE: (
        "紧张搓手抖",
        "单脚闭眼平衡",
        "漂浮踏步",
        "踩高跷",
        "被风吹乱发型",
        "被风吹跑帽子",
        "害羞惊讶",
        "被吓一跳",
        "惊讶下巴掉",
        "摇晃",
        "晃动",
        "wobble",
        "shake",
    ),
    STACK_POKE: (
        "被吓一跳",
        "惊讶下巴掉",
        "害羞惊讶",
        "害羞捂脸偷看",
        "傲娇生气",
        "生气鼓腮跺脚",
        "戳泡泡纸",
        "无语扶额",
        "poke",
        "startle",
    ),
    STACK_PULL_OUT: (
        "被鼠标拖拽悬空反馈",
        "被风吹跑帽子",
        "被吓一跳",
        "打瞌睡被惊醒",
        "惊讶下巴掉",
        "害羞惊讶",
        "拖出",
        "抽出",
        "拔出",
        "悬空",
        "pull",
    ),
    STACK_COLLAPSE: (
        "踩到香蕉皮",
        "玩游戏气急败坏",
        "被落叶淹没",
        "打滚-原地",
        "生气鼓腮跺脚",
        "被吓一跳",
        "打瞌睡被惊醒",
        "被雨淋",
        "倒地",
        "倒塌",
        "散架",
        "collapse",
        "fall",
    ),
    STACK_TIRED_LEAVE: (
        "垂头叹气冒汗",
        "脚麻了",
        "站着晃神打瞌睡",
        "沙发打瞌睡",
        "哈欠连天",
        "超大伸懒腰",
        "原地小憩沉眠",
        "无语扶额",
        "工作加班",
        "tired",
        "yawn",
    ),
}

_SECONDARY_KEYWORDS: dict[str, tuple[str, ...]] = {
    STACK_BASE_LIGHT: (
        "轻松",
        "悠闲",
        "轻快",
        "呼吸",
        "小憩",
        "休闲",
        "摇曳",
        "微微",
        "乘凉",
        "纳凉",
        "树式",
        "托盘",
    ),
    STACK_BASE_HEAVY: (
        "下蹲",
        "深蹲",
        "蹲下",
        "杠铃",
        "哑铃",
        "平板支撑",
        "压腿",
        "负重",
        "沉",
        "压",
    ),
    STACK_MIDDLE: (
        "踱步",
        "摇摆",
        "平衡",
        "托盘",
        "高跷",
        "太极",
        "踏",
        "摇扇",
        "纳凉",
        "小憩",
        "东张西望",
    ),
    STACK_TOP: (
        "眺望",
        "仰",
        "高处",
        "炫耀",
        "得意",
        "伸懒腰",
        "东张西望",
        "望",
    ),
    STACK_LAND: (
        "蹲",
        "坐",
        "落地",
        "缓冲",
        "叠叠乐",
        "托盘",
        "脚",
    ),
    STACK_WOBBLE: ("晃", "抖", "甩", "摇", "翻", "晕", "晃神"),
    STACK_POKE: (
        "点击回应",
        "挠痒",
        "害羞",
        "生气",
        "惊",
        "怕",
        "戳",
        "捂脸",
        "跺脚",
    ),
    STACK_PULL_OUT: (
        "拖拽",
        "悬空",
        "拔",
        "抽",
        "离开",
        "溜走",
        "跑了",
        "松手",
        "风吹跑",
        "举高",
    ),
    STACK_COLLAPSE: (
        "淹没",
        "香蕉皮",
        "打滚",
        "躺倒",
        "倒地",
        "全倒",
        "散架",
        "崩溃",
        "哗啦",
    ),
    STACK_TIRED_LEAVE: (
        "哈欠",
        "伸懒腰",
        "睡",
        "困",
        "累",
        "叹气",
        "脚麻",
        "加班",
        "垂头",
        "休息",
        "歇",
    ),
}


def stack_role_for(
    level: int,
    height: int,
    *,
    wobble_intensity: float = 0.0,
) -> str:
    """按层位与晃动强度返回语义标签；单层或非法层高返回 ``"idle"``。"""
    try:
        height_i = int(height)
        level_i = int(level)
    except (TypeError, ValueError, OverflowError):
        return "idle"
    if height_i < 2:
        return "idle"
    level_i = max(0, min(level_i, height_i - 1))
    try:
        intensity = float(wobble_intensity)
    except (TypeError, ValueError, OverflowError):
        intensity = 0.0
    if not math.isfinite(intensity) or intensity < 0.0:
        intensity = 0.0
    if intensity >= WOBBLE_ANIM_THRESHOLD:
        if level_i >= 1:
            return STACK_WOBBLE
        if level_i == 0 and height_i >= 3:
            return STACK_BASE_HEAVY
        return STACK_WOBBLE
    if level_i == 0:
        return STACK_BASE_LIGHT if height_i == 2 else STACK_BASE_HEAVY
    if level_i == height_i - 1:
        return STACK_TOP
    return STACK_MIDDLE


def _is_custom_stack_name(name: str) -> bool:
    text = str(name or "").strip()
    return text.lower().startswith("stack_") or text.startswith("叠叠乐-")


def _allowed_specs(
    catalog: GraphCatalog | None,
    policy: AnimationPolicy | None,
    *,
    include_raised_dynamic: bool = False,
) -> list[AnimationSpec]:
    if catalog is None:
        return []
    seen: set[str] = set()
    specs: list[AnimationSpec] = []
    for spec in getattr(catalog, "animations", ()) or ():
        graph = spec.graph
        if graph is GraphType.EVENT or graph is GraphType.RAISED_STATIC:
            continue
        if graph is GraphType.RAISED_DYNAMIC and not include_raised_dynamic:
            continue
        if policy is not None and not policy.manual_allowed(spec):
            continue
        if spec.name in seen:
            continue
        seen.add(spec.name)
        specs.append(spec)
    return specs


def _match_by_keywords(
    specs: Sequence[AnimationSpec],
    keywords: Sequence[str],
    *,
    skip_custom: bool = True,
) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    # 按关键词优先级排序，确保最贴合语义的动作排在候选首位。
    for kw in keywords:
        needle = str(kw).lower()
        for spec in specs:
            name = spec.name
            if name in seen:
                continue
            if skip_custom and _is_custom_stack_name(name):
                continue
            if needle in name.lower():
                seen.add(name)
                found.append(name)
    return found


def _custom_names(specs: Sequence[AnimationSpec], tag: str) -> list[str]:
    keywords = _CUSTOM_KEYWORDS.get(tag, ())
    found: list[str] = []
    seen: set[str] = set()
    for spec in specs:
        name = spec.name
        if name in seen:
            continue
        low = name.lower()
        matched = any(kw.lower() in low for kw in keywords)
        if tag in (STACK_BASE_LIGHT, STACK_BASE_HEAVY) and low == "stack_base":
            matched = True
        if matched:
            seen.add(name)
            found.append(name)
    return found


def _fallback_names(specs: Sequence[AnimationSpec]) -> list[str]:
    for graph in (
        GraphType.TOUCH_BODY,
        GraphType.SAY,
        GraphType.DEFAULT,
        GraphType.IDEL,
    ):
        names = [spec.name for spec in specs if spec.graph is graph]
        if names:
            return list(dict.fromkeys(names))
    return []


def _pool_tiers(
    catalog: GraphCatalog | None,
    policy: AnimationPolicy | None,
    tag: str,
) -> list[list[str]]:
    kind = str(tag or STACK_MIDDLE).strip().lower()
    specs = _allowed_specs(catalog, policy)
    if not specs:
        return []
    if kind == "idle":
        tiers: list[list[str]] = [
            [spec.name for spec in specs if spec.graph is GraphType.IDEL]
        ]
        fallback = _fallback_names(specs)
        if fallback:
            tiers.append(fallback)
        return [tier for tier in tiers if tier]

    tiers = [
        _custom_names(specs, kind),
        _match_by_keywords(specs, _PRIMARY_KEYWORDS.get(kind, ())),
        _match_by_keywords(specs, _SECONDARY_KEYWORDS.get(kind, ())),
    ]
    if kind == STACK_PULL_OUT:
        raised = _allowed_specs(
            catalog, policy, include_raised_dynamic=True
        )
        raised = [spec for spec in raised if spec.graph is GraphType.RAISED_DYNAMIC]
        tiers.extend(
            [
                _custom_names(raised, kind),
                _match_by_keywords(
                    raised, _PRIMARY_KEYWORDS.get(kind, ())
                ),
                _match_by_keywords(
                    raised, _SECONDARY_KEYWORDS.get(kind, ())
                ),
            ]
        )
    fallback = _fallback_names(specs)
    if kind == STACK_PULL_OUT:
        raised = _allowed_specs(
            catalog, policy, include_raised_dynamic=True
        )
        raised = [spec for spec in raised if spec.graph is GraphType.RAISED_DYNAMIC]
        raised_fallback = _fallback_names(raised)
        if raised_fallback:
            fallback = list(dict.fromkeys([*fallback, *raised_fallback]))
    if fallback:
        tiers.append(fallback)
    return [tier for tier in tiers if tier]


def stack_animation_candidates(
    catalog: GraphCatalog | None,
    policy: AnimationPolicy | None,
    tag: str,
) -> tuple[str, ...]:
    """返回当前标签最高优先级候选池（不含兜底，除非只有兜底可用）。"""
    tiers = _pool_tiers(catalog, policy, tag)
    if not tiers:
        return ()
    return tuple(tiers[0])


def pick_stack_animation(
    catalog: GraphCatalog | None,
    policy: AnimationPolicy | None,
    tag: str,
    *,
    rng: random.Random | None = None,
    exclude: Sequence[str] = (),
) -> str | None:
    """按优先级为某标签挑一个合法动画；候选耗尽时才允许忽略 exclude 复用。"""
    tiers = _pool_tiers(catalog, policy, tag)
    if not tiers:
        return None
    randomizer = rng or random
    excluded = set(exclude or ())
    for tier in tiers:
        filtered = [name for name in tier if name not in excluded]
        if filtered:
            return randomizer.choice(filtered)
    first = tiers[0]
    return randomizer.choice(first) if first else None


def pick_tower_role_animations(
    participants: Sequence[
        tuple[GraphCatalog | None, AnimationPolicy | None]
    ],
    *,
    wobble_intensity: float = 0.0,
    rng: random.Random | None = None,
) -> list[str | None]:
    """按自底向上的参与者顺序分配稳态多层动画，并做同塔动作去重。"""
    height = len(participants)
    randomizer = rng or random
    used: list[str] = []
    chosen: list[str | None] = []
    for level, (catalog, policy) in enumerate(participants):
        tag = stack_role_for(
            level,
            height,
            wobble_intensity=wobble_intensity,
        )
        name = pick_stack_animation(
            catalog,
            policy,
            tag,
            rng=randomizer,
            exclude=used,
        )
        if name is not None:
            used.append(name)
        chosen.append(name)
    return chosen


__all__ = [
    "WOBBLE_ANIM_THRESHOLD",
    "STACK_BASE_LIGHT",
    "STACK_BASE_HEAVY",
    "STACK_MIDDLE",
    "STACK_TOP",
    "STACK_LAND",
    "STACK_WOBBLE",
    "STACK_POKE",
    "STACK_PULL_OUT",
    "STACK_COLLAPSE",
    "STACK_TIRED_LEAVE",
    "STACK_ANIM_TAGS",
    "stack_role_for",
    "stack_animation_candidates",
    "pick_stack_animation",
    "pick_tower_role_animations",
]
