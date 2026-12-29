# -*- coding: utf-8 -*-
"""叠叠乐多层语义动画：纯引擎、10 角色全矩阵与 UI 协调器联动测试。

不启动真实 GUI 定时器；纯引擎部分直接基于真实角色动画名构造 GraphCatalog。
"""

from __future__ import annotations

import ast
import json
import os
import random
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from petcore.contracts.content import AnimationSpec
from petcore.engine.animation_policy import AnimationPolicy
from petcore.engine.catalog import GraphCatalog
from petcore.engine.enums import AnimatType, GraphType, ModeType
from petcore.engine.stack import StackEvent
from petcore.engine.stack_anims import (
    STACK_ANIM_TAGS,
    STACK_BASE_HEAVY,
    STACK_BASE_LIGHT,
    STACK_COLLAPSE,
    STACK_LAND,
    STACK_MIDDLE,
    STACK_POKE,
    STACK_PULL_OUT,
    STACK_TIRED_LEAVE,
    STACK_TOP,
    STACK_WOBBLE,
    WOBBLE_ANIM_THRESHOLD,
    pick_stack_animation,
    pick_tower_role_animations,
    stack_animation_candidates,
    stack_role_for,
)

ROLES: tuple[str, ...] = (
    "shenshen",
    "claude",
    "dsh",
    "dsh1",
    "gemini",
    "glm",
    "gpt",
    "grok",
    "kimi",
    "qwen",
)
ANIMS_JSON = Path(
    os.environ.get(
        "PET_STACK_ANIMS_JSON",
        r"C:\Users\admin\.gemini\antigravity\brain"
        r"\374084ea-0b4a-4018-8b0b-db7e21c3432c\scratch\all_character_anims.json",
    )
)
MODULE_PATH = Path(__file__).resolve().parents[1] / "petcore" / "engine" / "stack_anims.py"

SEMANTIC_MARKERS: dict[str, tuple[str, ...]] = {
    STACK_BASE_LIGHT: (
        "待机呼吸休闲",
        "悠闲哼歌",
        "轻快摇摆舞",
        "轻快记录",
        "东张西望",
        "摇扇纳凉",
        "漂浮踏步",
        "服务生托盘",
        "单脚闭眼平衡",
        "瑜伽树式",
    ),
    STACK_BASE_HEAVY: ("蹲", "杠铃", "哑铃", "平板支撑"),
    STACK_MIDDLE: (
        "漂浮踏步",
        "东张西望",
        "平衡",
        "托盘",
        "高跷",
        "太极拳",
        "瑜伽树式",
    ),
    STACK_TOP: ("东张西望", "观星", "得意", "超大伸懒腰"),
    STACK_LAND: ("蹲", "叠叠乐"),
    STACK_WOBBLE: ("摇摆", "摇扇", "摇沙", "抖", "甩", "呼啦圈", "晃"),
    STACK_POKE: (
        "被吓一跳",
        "戳",
        "害羞",
        "傲娇生气",
        "生气",
        "惊讶",
        "鼓腮",
        "无语扶额",
        "尴尬",
    ),
    STACK_PULL_OUT: ("拖拽", "悬空", "被风吹跑", "抽", "拔"),
    STACK_COLLAPSE: ("被落叶淹没", "踩到香蕉皮", "打滚", "倒地", "塌", "散架"),
    STACK_TIRED_LEAVE: (
        "哈欠",
        "伸懒腰",
        "打瞌睡",
        "小憩",
        "垂头叹气",
        "脚麻",
        "加班",
    ),
}


def _load_character_names() -> dict[str, list[str]]:
    if ANIMS_JSON.is_file():
        data = json.loads(ANIMS_JSON.read_text(encoding="utf-8"))
        return {role: list(data[role]) for role in ROLES}
    # 外部快照不可用时退回仓库真实角色素材，仍保证 10 角色完整。
    from petcore.content.legacy import load_character

    names: dict[str, list[str]] = {}
    for role in ROLES:
        character = load_character(role, frameseq_mode="off")
        assert character is not None, f"缺少角色素材: {role}"
        names[role] = list(dict.fromkeys(spec.name for spec in character.animations))
    return names


@pytest.fixture(scope="module")
def real_names() -> dict[str, list[str]]:
    return _load_character_names()


def _spec(
    name: str,
    *,
    graph: GraphType = GraphType.DEFAULT,
    animat: AnimatType = AnimatType.B_LOOP,
) -> AnimationSpec:
    return AnimationSpec(
        name=name,
        graph=graph,
        animat=animat,
        mode=ModeType.NOMAL,
        loop=True,
    )


def _catalog_for_role(names: list[str]) -> GraphCatalog:
    specs = []
    for name in names:
        graph = (
            GraphType.RAISED_DYNAMIC
            if name == "被鼠标拖拽悬空反馈"
            else GraphType.DEFAULT
        )
        specs.append(_spec(name, graph=graph))
    return GraphCatalog(specs)


def _catalog(names: list[str]) -> GraphCatalog:
    return GraphCatalog([_spec(name) for name in names])


def _is_semantic(tag: str, name: str) -> bool:
    return any(marker in name for marker in SEMANTIC_MARKERS[tag])


# ---------------------------------------------------------------- 纯引擎守卫
def test_stack_anims_module_is_qt_free() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    forbidden: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(("PySide6", "PyQt")):
                    forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            ("PySide6", "PyQt")
        ):
            forbidden.append(node.module or "")
    assert forbidden == []


# ---------------------------------------------------------------- 10 角色 × 10 标签
def test_ten_roles_cover_all_ten_semantic_tags(real_names) -> None:
    assert len(ROLES) == 10
    assert len(STACK_ANIM_TAGS) == 10
    policy = AnimationPolicy()
    for role in ROLES:
        assert role in real_names and real_names[role]
        catalog = _catalog_for_role(real_names[role])
        for tag in STACK_ANIM_TAGS:
            candidates = stack_animation_candidates(catalog, policy, tag)
            assert candidates, f"{role} / {tag} 无语义候选"
            picked = pick_stack_animation(
                catalog, policy, tag, rng=random.Random(11)
            )
            assert picked in candidates
            assert _is_semantic(tag, picked), (
                f"{role} / {tag} 命中泛化兜底：{picked}"
            )


# ---------------------------------------------------------------- 分层与多层塔
def test_stack_role_for_levels_and_wobble_threshold() -> None:
    assert WOBBLE_ANIM_THRESHOLD == pytest.approx(0.35)
    assert stack_role_for(0, 1) == "idle"
    assert stack_role_for(0, 2) == STACK_BASE_LIGHT
    assert stack_role_for(1, 2) == STACK_TOP
    assert stack_role_for(0, 3) == STACK_BASE_HEAVY
    assert stack_role_for(1, 3) == STACK_MIDDLE
    assert stack_role_for(2, 3) == STACK_TOP
    assert stack_role_for(0, 5) == STACK_BASE_HEAVY
    assert stack_role_for(1, 5) == STACK_MIDDLE
    assert stack_role_for(3, 5) == STACK_MIDDLE
    assert stack_role_for(4, 5) == STACK_TOP
    # 两层塔剧烈摇晃时底层也只能 wobble；三层及以上底层维持重压姿态。
    assert stack_role_for(0, 2, wobble_intensity=0.36) == STACK_WOBBLE
    assert stack_role_for(1, 2, wobble_intensity=0.36) == STACK_WOBBLE
    assert stack_role_for(0, 3, wobble_intensity=0.36) == STACK_BASE_HEAVY
    assert stack_role_for(1, 3, wobble_intensity=0.36) == STACK_WOBBLE
    assert stack_role_for(2, 3, wobble_intensity=0.36) == STACK_WOBBLE
    assert stack_role_for(0, 3, wobble_intensity=0.34) == STACK_BASE_HEAVY
    assert stack_role_for(1, 3, wobble_intensity=0.34) == STACK_MIDDLE


def test_tower_role_assignments_cover_2_3_5_layers_and_clone_dedupe(real_names) -> None:
    catalog = _catalog_for_role(real_names["shenshen"])
    policy = AnimationPolicy()

    def pick(height: int, *, wobble: float = 0.0, seed: int = 3):
        return pick_tower_role_animations(
            [(catalog, policy)] * height,
            wobble_intensity=wobble,
            rng=random.Random(seed),
        )

    for height in (2, 3, 5):
        roles = [stack_role_for(level, height) for level in range(height)]
        assert roles[0] in (STACK_BASE_LIGHT, STACK_BASE_HEAVY)
        assert roles[-1] == STACK_TOP
        names = pick(height)
        assert len(names) == height
        assert all(name is not None for name in names)
        assert len(set(names)) == height, f"{height} 层同角色克隆未去重: {names}"

    wobble_names = pick(3, wobble=0.8, seed=5)
    assert len(wobble_names) == 3
    assert all(name is not None for name in wobble_names)
    assert len(set(wobble_names)) == 3


# ---------------------------------------------------------------- 专属优先与策略
def test_custom_stack_names_have_priority_over_semantic_pool() -> None:
    custom_by_tag = {
        STACK_BASE_LIGHT: "叠叠乐-轻压",
        STACK_BASE_HEAVY: "stack_base_heavy",
        STACK_MIDDLE: "叠叠乐-中层",
        STACK_TOP: "stack_top",
        STACK_LAND: "stack_land",
        STACK_WOBBLE: "stack_wobble",
        STACK_POKE: "stack_poke",
        STACK_PULL_OUT: "stack_pull",
        STACK_COLLAPSE: "stack_collapse",
        STACK_TIRED_LEAVE: "stack_tired",
    }
    policy = AnimationPolicy()
    for tag, custom in custom_by_tag.items():
        catalog = _catalog([custom, "待机呼吸休闲", "东张西望", "被落叶淹没"])
        candidates = stack_animation_candidates(catalog, policy, tag)
        assert candidates[0] == custom
        assert pick_stack_animation(
            catalog, policy, tag, rng=random.Random(0)
        ) == custom

    base_catalog = _catalog(["stack_base", "待机呼吸休闲"])
    assert stack_animation_candidates(
        base_catalog, policy, STACK_BASE_LIGHT
    ) == ("stack_base",)
    assert stack_animation_candidates(
        base_catalog, policy, STACK_BASE_HEAVY
    ) == ("stack_base",)


def test_animation_policy_blocks_custom_and_falls_back_safely() -> None:
    catalog = _catalog(["stack_top", "东张西望"])
    blocked = AnimationPolicy(blocked=frozenset({"stack_top"}))
    assert stack_animation_candidates(catalog, blocked, STACK_TOP) == (
        "东张西望",
    )
    assert pick_stack_animation(
        catalog, blocked, STACK_TOP, rng=random.Random(2)
    ) == "东张西望"

    # EVENT / RAISED_STATIC / RAISED_DYNAMIC 默认排除；最终兜底只走图池。
    fallback_catalog = GraphCatalog(
        [
            _spec("东张西望", graph=GraphType.EVENT),
            _spec("被鼠标拖拽悬空反馈", graph=GraphType.RAISED_DYNAMIC),
            _spec("点一下", graph=GraphType.TOUCH_BODY, animat=AnimatType.SINGLE),
        ]
    )
    policy = AnimationPolicy()
    assert stack_animation_candidates(
        fallback_catalog, policy, STACK_TOP
    ) == ("点一下",)
    # pull_out 允许在常规主池未命中时读取 policy 放行的 RAISED_DYNAMIC。
    assert stack_animation_candidates(
        fallback_catalog, policy, STACK_PULL_OUT
    ) == ("被鼠标拖拽悬空反馈",)
    blocked_drag = AnimationPolicy(
        blocked=frozenset({"被鼠标拖拽悬空反馈"})
    )
    assert pick_stack_animation(
        fallback_catalog,
        blocked_drag,
        STACK_PULL_OUT,
        rng=random.Random(1),
    ) == "点一下"


# ---------------------------------------------------------------- UI 联动
from tests.test_petcore_stack_ui import (  # noqa: E402
    STACK_BOX,
    FakeCharacter,
    FakeConfig,
    FakeHost,
    FakeManager,
    FakeWindow,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class AnimWindow(FakeWindow):
    def __init__(self, *args, anim_names: list[str], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.catalog = _catalog_for_role(anim_names)
        self._policy = AnimationPolicy()
        self.played: list[tuple[str, bool]] = []
        self.release_count = 0

    def _animation_policy(self):
        return self._policy

    def play_animation(self, name, *, loop=False):
        self.played.append((str(name), bool(loop)))
        return True

    def release_loop(self):
        self.release_count += 1
        return True


def _new_anim_manager():
    manager = FakeManager(
        config=FakeConfig(
            {
                "pet_stacking_enabled": True,
                "sound_enabled": False,
                "volume": 0.0,
            }
        ),
        host=FakeHost(),
    )
    return manager


def _add_anim_pet(manager, slot: int, *, x: float, y: float, anim_names: list[str]):
    window = AnimWindow(
        slot,
        x=x,
        y=y,
        character=FakeCharacter(f"pet-{slot}", stack_box=STACK_BOX),
        anim_names=anim_names,
    )
    manager.windows[int(slot)] = window
    manager._rect_cache = {}
    return window


def _build_steady_two(anim_names, *, clock: list[float]):
    from petcore.ui.pet_stack import PetStackCoordinator

    manager = _new_anim_manager()
    base = _add_anim_pet(manager, 1, x=300.0, y=400.0, anim_names=anim_names)
    top = _add_anim_pet(manager, 2, x=300.0, y=360.0, anim_names=anim_names)
    coordinator = PetStackCoordinator(manager, clock=lambda: clock[0])
    assert coordinator.try_stack_drop(2) is True
    # 落顶事件 hold 期间先让底层进入稳态循环。
    coordinator._sync_tower_geometry()
    assert coordinator._slot_anim_role[1][0] == STACK_BASE_LIGHT
    clock[0] += 2.0
    coordinator.tick(0.016)
    assert coordinator._slot_anim_role[1][0] == STACK_BASE_LIGHT
    assert coordinator._slot_anim_role[2][0] == STACK_TOP
    return coordinator, manager, base, top


def test_ui_two_to_three_layers_role_switch_and_event_hold(app, real_names) -> None:
    from petcore.ui.pet_stack import PetStackCoordinator

    anim_names = real_names["shenshen"]
    clock = [100.0]
    coordinator, manager, base, top = _build_steady_two(anim_names, clock=clock)
    try:
        third = _add_anim_pet(
            manager, 3, x=300.0, y=320.0, anim_names=anim_names
        )
        assert coordinator.try_stack_drop(3) is True
        # 若第 3 层带微小浮点落差（~1e-4 px），推进 1 帧落地触发 landed 事件。
        clock[0] += 0.016
        coordinator.tick(0.016)
        # 新成员落顶事件先播一次 land；其余两层立即切换稳态角色。
        assert third.played and third.played[-1][1] is False
        assert 3 in coordinator._anim_hold_until
        assert coordinator._slot_anim_role[1][0] == STACK_BASE_HEAVY
        assert coordinator._slot_anim_role[2][0] == STACK_MIDDLE
        assert base.played[-1][1] is True
        assert top.played[-1][1] is True

        # hold 过期后新顶进入 top 循环。
        clock[0] += 2.0
        coordinator.tick(0.016)
        assert coordinator._slot_anim_role[3][0] == STACK_TOP
        assert third.played[-1][1] is True

        # 单次 wobble 事件：hold 窗内 16ms tick 不得覆盖。
        tower_id = coordinator._world.towers()[0].tower_id
        coordinator._apply_events(
            [
                StackEvent(
                    kind="wobble",
                    tower_id=tower_id,
                    sprite_id="3",
                    member_ids=("1", "2", "3"),
                )
            ]
        )
        assert third.played[-1][1] is False
        assert coordinator._slot_anim_role[3][0] == STACK_WOBBLE
        hold_until = coordinator._anim_hold_until[3]
        assert hold_until > clock[0]
        before = len(third.played)
        clock[0] += 0.1
        coordinator.tick(0.016)
        assert len(third.played) == before
        assert coordinator._slot_anim_role[3][0] == STACK_WOBBLE

        clock[0] = hold_until + 0.01
        coordinator.tick(0.016)
        assert third.played[-1][1] is True
        assert coordinator._slot_anim_role[3][0] == STACK_TOP
    finally:
        coordinator.shutdown()


def test_ui_collapse_all_members_and_skip_loop_release(app, real_names) -> None:
    anim_names = real_names["shenshen"]
    clock = [200.0]
    coordinator, manager, base, top = _build_steady_two(anim_names, clock=clock)
    try:
        tower_id = coordinator._world.towers()[0].tower_id
        base.played.clear()
        top.played.clear()
        coordinator._apply_events(
            [
                StackEvent(
                    kind="collapse",
                    tower_id=tower_id,
                    sprite_id="1",
                    member_ids=("1", "2"),
                )
            ]
        )
        for slot in (1, 2):
            assert coordinator._slot_anim_role[slot][0] == STACK_COLLAPSE
            assert slot in coordinator._anim_hold_until
        assert base.played and base.played[-1][1] is False
        assert top.played and top.played[-1][1] is False

        coordinator._apply_events(
            [
                StackEvent(
                    kind="scatter",
                    tower_id=tower_id,
                    member_ids=("1", "2"),
                    velocities={},
                    reason="instability",
                )
            ]
        )
        assert coordinator._slot_anim_role == {}
        assert coordinator._anim_hold_until == {}
        # collapse 单次动作不该被 release_loop 立即切走。
        assert base.release_count == 0
        assert top.release_count == 0
    finally:
        coordinator.shutdown()


def test_ui_pull_out_disable_and_lightweight_mock_cleanup(app, real_names) -> None:
    from petcore.ui.pet_stack import PetStackCoordinator

    anim_names = real_names["shenshen"]

    # 1) 抽离顶层：播 pull_out 单次；下一拍清理该槽位缓存并解除旧循环。
    clock = [300.0]
    coordinator, manager, base, top = _build_steady_two(anim_names, clock=clock)
    try:
        top.played.clear()
        base.release_count = 0
        top.release_count = 0
        coordinator.on_drag_start(2)
        assert top.played and top.played[-1][1] is False
        assert coordinator._slot_anim_role[2][0] == STACK_PULL_OUT
        coordinator._sync_tower_geometry()
        assert base.release_count >= 1
        assert top.release_count >= 1
        assert coordinator._slot_anim_role == {}
        assert coordinator.is_stacked(1) is False
        assert coordinator.is_stacked(2) is False
    finally:
        coordinator.shutdown()

    # 2) 热关闭：清理 _slot_anim_role 并恢复所有稳态循环。
    clock = [400.0]
    coordinator2, manager2, base2, top2 = _build_steady_two(
        anim_names, clock=clock
    )
    try:
        base2.release_count = 0
        top2.release_count = 0
        coordinator2.set_enabled(False)
        assert coordinator2._slot_anim_role == {}
        assert coordinator2._anim_hold_until == {}
        assert base2.release_count >= 1
        assert top2.release_count >= 1
        assert coordinator2.has_active_towers is False
    finally:
        coordinator2.shutdown()

    # 3) 旧轻量 mock（无 catalog / play_animation）必须优雅跳过。
    clock = [500.0]
    manager3 = _new_anim_manager()
    plain_base = FakeWindow(
        1,
        x=300.0,
        y=400.0,
        character=FakeCharacter("base", stack_box=STACK_BOX),
    )
    plain_top = FakeWindow(
        2,
        x=300.0,
        y=360.0,
        character=FakeCharacter("top", stack_box=STACK_BOX),
    )
    manager3.windows = {1: plain_base, 2: plain_top}
    coordinator3 = PetStackCoordinator(manager3, clock=lambda: clock[0])
    try:
        assert coordinator3.try_stack_drop(2) is True
        coordinator3.tick(0.016)
        assert coordinator3._slot_anim_role == {}
        assert coordinator3._anim_hold_until == {}
    finally:
        coordinator3.shutdown()
