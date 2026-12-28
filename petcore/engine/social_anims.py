"""多宠互动与神秘仪式的语义动画选择（零 Qt，纯逻辑）。

根据角色目录 ``GraphCatalog`` 中的真实素材名按语义匹配最合适的动画，严格遵守
``AnimationPolicy.manual_allowed``（绝不绕过 ``anim_blocked``）；自定义角色缺少对应
中文素材名时优雅降级到点击/说话/动作/待机池。
"""

from __future__ import annotations

import random
from typing import Sequence

from ..contracts.content import AnimationSpec
from .animation_policy import AnimationPolicy
from .catalog import GraphCatalog
from .enums import GraphType

EAT_KEYWORDS: tuple[str, ...] = (
    "吃",
    "涮火锅",
    "火锅",
    "零食",
    "月饼",
    "汤圆",
    "饺子",
    "粽子",
    "糖葫芦",
    "大闸蟹",
    "西瓜",
    "冰淇淋",
    "年糕",
    "青团",
    "腊八粥",
    "重阳糕",
    "长寿面",
    "eat",
    "food",
    "snack",
    "drink",
)
#: 名字里虽含「吃」字但语义是「讨论吃什么」而非真的在吃，留给聊天池。
EAT_EXCLUDE: tuple[str, ...] = ("吃什么",)

GIGGLE_KEYWORDS: tuple[str, ...] = (
    "挠痒咯咯笑",
    "捂嘴笑",
    "咯咯笑",
    "害羞惊讶",
    "开心跃动",
    "笑",
    "giggle",
    "laugh",
    "happy",
)

GREET_KEYWORDS: tuple[str, ...] = (
    "元气挥手",
    "女仆屈膝礼仪",
    "挥手",
    "打招呼",
    "开心跃动",
    "wave",
    "greet",
)

CHAT_KEYWORDS: tuple[str, ...] = (
    "碎碎念",
    "是啊，吃什么",
    "挠痒咯咯笑",
    "元气挥手",
    "开心跃动",
    "害羞惊讶",
    "悠闲哼歌",
    "鲸鱼吐泡泡",
    "动物环绕",
    "凭空生花",
    "女仆屈膝礼仪",
    "talk",
    "chat",
    "say",
)

SLAM_KEYWORDS: tuple[str, ...] = (
    "敲击桌面",
    "拍打地面",
    "锤桌",
    "拍桌",
    "敲桌",
    "slam",
    "pound",
    "knock",
    "bang",
)
SLAM_SECONDARY_KEYWORDS: tuple[str, ...] = ("气急败坏", "跳跃", "生气")


def _allowed_specs(catalog: GraphCatalog, policy: AnimationPolicy | None) -> list[AnimationSpec]:
    seen: set[str] = set()
    specs: list[AnimationSpec] = []
    for spec in catalog.animations:
        if spec.graph in (GraphType.RAISED_STATIC, GraphType.RAISED_DYNAMIC, GraphType.EVENT):
            continue
        if spec.name in seen:
            continue
        if policy is not None and not policy.manual_allowed(spec):
            continue
        seen.add(spec.name)
        specs.append(spec)
    return specs


def _match_by_keywords(
    specs: Sequence[AnimationSpec],
    keywords: Sequence[str],
    *,
    exclude_substrings: Sequence[str] = (),
) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for spec in specs:
        low = spec.name.lower()
        if any(ex.lower() in low for ex in exclude_substrings):
            continue
        if any(kw.lower() in low for kw in keywords):
            if spec.name not in seen:
                seen.add(spec.name)
                found.append(spec.name)
    return found


def eat_animation_names(
    catalog: GraphCatalog, policy: AnimationPolicy | None = None
) -> tuple[str, ...]:
    """返回该角色全部合法的吃东西相关动画名（排除「是啊，吃什么」等纯提问句）。"""
    specs = _allowed_specs(catalog, policy)
    return tuple(_match_by_keywords(specs, EAT_KEYWORDS, exclude_substrings=EAT_EXCLUDE))


def slam_animation_names(
    catalog: GraphCatalog, policy: AnimationPolicy | None = None
) -> tuple[str, ...]:
    """返回该角色锤桌面/拍地面相关动画名；缺失时尝试次选高能动作。"""
    specs = _allowed_specs(catalog, policy)
    primary = _match_by_keywords(specs, SLAM_KEYWORDS)
    if primary:
        return tuple(primary)
    secondary = _match_by_keywords(specs, SLAM_SECONDARY_KEYWORDS)
    return tuple(secondary)


def _fallback_names(specs: Sequence[AnimationSpec]) -> list[str]:
    for graph in (GraphType.TOUCH_BODY, GraphType.SAY, GraphType.DEFAULT, GraphType.IDEL):
        names = [spec.name for spec in specs if spec.graph is graph]
        if names:
            return names
    return [spec.name for spec in specs]


def pick_social_animation(
    catalog: GraphCatalog,
    policy: AnimationPolicy | None,
    tag: str,
    *,
    rng: random.Random | None = None,
    exclude: Sequence[str] = (),
) -> str | None:
    """按语义标签（``eat``/``giggle``/``greet``/``chat``/``slam``/``idle``）挑一个合法动画。"""
    randomizer = rng or random
    specs = _allowed_specs(catalog, policy)
    if not specs:
        return None
    kind = str(tag or "chat").strip().lower()
    excluded = set(exclude or ())

    pool: list[str] = []
    if kind == "idle":
        pool = [spec.name for spec in specs if spec.graph is GraphType.IDEL]
    elif kind == "eat":
        pool = list(eat_animation_names(catalog, policy))
    elif kind == "giggle":
        pool = _match_by_keywords(specs, GIGGLE_KEYWORDS)
    elif kind == "greet":
        pool = _match_by_keywords(specs, GREET_KEYWORDS)
    elif kind == "slam":
        pool = list(slam_animation_names(catalog, policy))
    else:
        pool = _match_by_keywords(specs, CHAT_KEYWORDS)

    if not pool:
        pool = _fallback_names(specs)
    if not pool:
        return None
    filtered = [name for name in pool if name not in excluded]
    return randomizer.choice(filtered or pool)


def pick_ritual_animations(
    participants: Sequence[tuple[GraphCatalog, AnimationPolicy | None]],
    mode: str,
    *,
    rng: random.Random | None = None,
) -> list[str | None]:
    """为参与神秘仪式的每只桌宠分配动画。

    ``eat`` 模式尽量给每只宠挑不同的吃东西动画（百花齐放），池子用完后再复用；
    ``slam`` 模式优先挑锤桌面/拍地面动画。
    """
    randomizer = rng or random
    kind = "slam" if str(mode or "").strip().lower() == "slam" else "eat"
    used: list[str] = []
    chosen: list[str | None] = []
    for catalog, policy in participants:
        name = pick_social_animation(
            catalog,
            policy,
            kind,
            rng=randomizer,
            exclude=used if kind == "eat" else (),
        )
        if name is not None:
            used.append(name)
        chosen.append(name)
    return chosen
