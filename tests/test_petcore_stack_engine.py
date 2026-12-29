# -*- coding: utf-8 -*-
"""堆堆乐纯 Python 物理与状态机内核测试（不依赖 Qt）。"""

from __future__ import annotations

import ast
import math
import random
import sys
from pathlib import Path

import pytest

from petcore.engine import stack as ss
from petcore.engine.stack import (
    PetTower,
    Rect,
    StackCandidate,
    StackEvent,
    StackMember,
    StackWorld,
)


class SequenceRandom:
    """可注入确定性随机源：按顺序吐值，耗尽后重复最后一个。"""

    def __init__(self, values: list[float]) -> None:
        self.values = list(values)
        self.calls = 0

    def random(self) -> float:
        index = min(self.calls, len(self.values) - 1)
        self.calls += 1
        return self.values[index]


def make_candidate(
    sprite_id: str,
    *,
    cx: float = 200.0,
    top: float = 300.0,
    w: float = 100.0,
    h: float = 30.0,
    state: str = ss.INTERACTION_NORMAL,
    mass: float = 1.0,
    scale: float = 1.0,
) -> StackCandidate:
    return StackCandidate(
        sprite_id=sprite_id,
        character_id=sprite_id,
        scale=scale,
        stack_mass=mass,
        rect=Rect(cx - w / 2.0, top, w, h),
        interaction_state=state,
    )


def make_member(
    sprite_id: str,
    *,
    mass: float = 1.0,
    scale: float = 1.0,
    w: float = 80.0,
    h: float = 30.0,
    rel_dx: float = 0.0,
    state: str = "lie",
    fall_offset_y: float = 0.0,
) -> StackMember:
    return StackMember(
        sprite_id=sprite_id,
        character_id=sprite_id,
        scale=scale,
        stack_mass=mass,
        stack_w=w,
        stack_h=h,
        rel_dx=rel_dx,
        state=state,
        fall_offset_y=fall_offset_y,
    )


def stack_first(
    world: StackWorld,
    base_id: str = "p0",
    pet_id: str = "p1",
    *,
    base_cx: float = 200.0,
    base_top: float = 300.0,
    base_w: float = 100.0,
    base_h: float = 30.0,
    base_mass: float = 1.0,
    base_scale: float = 1.0,
    w: float = 80.0,
    h: float = 30.0,
    dx: float = 0.0,
    gap: float = 0.0,
    mass: float = 1.0,
    scale: float = 1.0,
    now: float = 0.0,
    release: tuple[float, float] = (0.0, 0.0),
) -> tuple[list[StackEvent], StackCandidate, StackCandidate]:
    base = make_candidate(
        base_id,
        cx=base_cx,
        top=base_top,
        w=base_w,
        h=base_h,
        mass=base_mass,
        scale=base_scale,
    )
    drag = make_candidate(
        pet_id,
        cx=base_cx + dx,
        top=base_top - gap - h,
        w=w,
        h=h,
        state=ss.INTERACTION_DRAG,
        mass=mass,
        scale=scale,
    )
    events = world.try_stack_drop(
        drag,
        release[0],
        release[1],
        [base, drag],
        now=now,
    )
    return events, base, drag


def add_to_tower(
    world: StackWorld,
    tower: PetTower,
    pet_id: str,
    *,
    dx: float = 0.0,
    w: float = 80.0,
    h: float = 30.0,
    mass: float = 1.0,
    scale: float = 1.0,
    gap: float = 0.0,
    now: float = 0.0,
) -> tuple[list[StackEvent], StackCandidate]:
    layout = world.member_layout(tower)
    top = tower.members[-1]
    top_cx = layout[-1][1]
    top_y = layout[-1][2] - math.cos(tower.theta) * top.stack_h
    drag = make_candidate(
        pet_id,
        cx=top_cx + dx,
        top=top_y - gap - h,
        w=w,
        h=h,
        state=ss.INTERACTION_DRAG,
        mass=mass,
        scale=scale,
    )
    events = world.try_stack_drop(drag, 0.0, 0.0, [drag], now=now)
    return events, drag


def make_default_tower(
    world: StackWorld,
    count: int = 2,
    *,
    base_mass: float = 1.0,
    top_mass: float = 1.0,
    base_scale: float = 1.0,
    top_scale: float = 1.0,
    base_w: float = 100.0,
    top_w: float = 80.0,
    base_h: float = 30.0,
    top_h: float = 30.0,
    now: float = 0.0,
    settle: bool = True,
) -> PetTower:
    stack_first(
        world,
        "p0",
        "p1",
        base_w=base_w,
        base_h=base_h,
        base_mass=base_mass,
        base_scale=base_scale,
        w=top_w,
        h=top_h,
        mass=top_mass,
        scale=top_scale,
        now=now,
    )
    for index in range(2, count):
        tower = world.tower_of("p0")
        assert tower is not None
        add_to_tower(
            world,
            tower,
            f"p{index}",
            w=top_w,
            h=top_h,
            mass=top_mass,
            scale=top_scale,
            now=now,
        )
    tower = world.towers()[0]
    if settle:
        for _ in range(60):
            world.tick(0.025, now=now)
    return tower


# ---- 常量、零 Qt、数据模型 ----


def test_module_imports_are_stdlib_only_and_no_qt():
    source = Path(ss.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in sys.stdlib_module_names
                assert not root.startswith(("PySide", "PyQt", "shiboken", "qt"))
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            root = (node.module or "").split(".")[0]
            assert root == "__future__" or root in sys.stdlib_module_names
            assert not root.startswith(("PySide", "PyQt", "shiboken", "qt"))


def test_engine_ast_imports_no_pyside_or_pyqt():
    source = Path(ss.__file__).read_text(encoding="utf-8")
    imported = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    forbidden = ("PySide6", "PySide2", "PyQt6", "PyQt5")
    assert not [
        name
        for name in imported
        if name.split(".", 1)[0] in forbidden
    ], f"engine must not import Qt bindings: {imported}"


def test_constants_and_default_phrase_pool():
    assert ss.INTERACTION_STACKED == "stacked"
    assert ss.HOVER_DX_RATIO == 0.80
    assert ss.HOVER_GAP_MIN == -80.0
    assert ss.HOVER_GAP_MAX == 180.0
    assert ss.HOVER_MAX_RELEASE_SPEED == 420.0
    assert ss.GRAVITY == 1400.0
    assert ss.COLLAPSE_DURATION == 0.3
    assert ss.FATIGUE_GRACE_SEC == 180.0
    assert ss.FATIGUE_ROLL_INTERVAL_SEC == 30.0
    assert ss.TIRED_LEAVE_DURATION == 1.0
    expected_keys = {
        "base_hit",
        "landed",
        "top_chill",
        "wobble",
        "pull_out",
        "collapse",
        "tired_leave",
        "poke",
    }
    assert set(ss.DEFAULT_STACK_PHRASES) == expected_keys
    for pool in ss.DEFAULT_STACK_PHRASES.values():
        assert pool
        assert all(isinstance(phrase, str) and phrase for phrase in pool)


def test_rect_properties_and_dataclass_defaults():
    rect = Rect(10.0, 20.0, 100.0, 30.0)
    assert rect.left == 10.0
    assert rect.top == 20.0
    assert rect.right == 110.0
    assert rect.bottom == 50.0
    assert rect.center_x == 60.0
    assert rect.center_y == 35.0

    candidate = StackCandidate("a", "a", 1.0, 1.0, rect)
    assert candidate.interaction_state == ss.INTERACTION_NORMAL

    member = make_member("m", w=90.0, h=40.0)
    assert member.stack_w == 90.0
    assert member.stack_h == 40.0
    assert member.fall_offset_y == 0.0
    assert member.fall_vy == 0.0
    assert member.anim_timer == 0.0

    tower = PetTower("t", 200.0, 330.0, [member])
    assert tower.theta == 0.0
    assert tower.omega == 0.0
    assert tower.formed_at == 0.0
    assert tower.last_fatigue_roll_at == 0.0
    assert tower.collapsing_timer == 0.0
    assert tower.collapse_start_idx == 0
    assert tower.tired_timer == 0.0
    assert tower.wobble_warned is False
    assert tower.bounds_top == 0.0

    first = StackEvent("poke", "t")
    second = StackEvent("poke", "t")
    first.velocities["x"] = (1.0, 2.0)
    assert second.velocities == {}
    assert second.member_ids == ()
    assert second.reason == ""

    world = StackWorld()
    assert isinstance(world.rng, random.Random)
    assert world.bounds_top == 0.0


def test_member_layout_handles_arc_offset_and_fall_offset():
    members = [
        make_member("a", w=100.0, h=30.0, state="lie"),
        make_member("b", w=80.0, h=25.0, rel_dx=10.0, state="lie"),
        make_member(
            "c",
            w=60.0,
            h=20.0,
            rel_dx=-4.0,
            state="top",
            fall_offset_y=5.0,
        ),
    ]
    tower = PetTower("t", 200.0, 330.0, members)
    layout = ss.member_layout(tower)
    assert layout[0][0] == "a"
    assert layout[0][1] == pytest.approx(200.0)
    assert layout[0][2] == pytest.approx(330.0)
    assert layout[0][3] == 0.0
    assert layout[1][1] == pytest.approx(210.0)
    assert layout[1][2] == pytest.approx(300.0)
    assert layout[2][1] == pytest.approx(206.0)
    assert layout[2][2] == pytest.approx(270.0)
    assert layout[2][3] == 0.0

    tower.theta = 0.2
    sin_t = math.sin(0.2)
    cos_t = math.cos(0.2)
    tilted = ss.member_layout(tower)
    assert tilted[0][1] == pytest.approx(200.0)
    assert tilted[0][2] == pytest.approx(330.0)
    assert tilted[1][1] == pytest.approx(200.0 + 10.0 + sin_t * 30.0)
    assert tilted[1][2] == pytest.approx(330.0 - cos_t * 30.0)
    assert tilted[2][1] == pytest.approx(200.0 + 10.0 - 4.0 + sin_t * 55.0)
    assert tilted[2][2] == pytest.approx(330.0 - cos_t * 55.0 - 5.0)
    assert tilted[2][3] == pytest.approx(math.degrees(0.2))
    assert StackWorld().member_layout(tower) == tilted


# ---- 悬停判定 / 高速抛掷不拦截 ----


@pytest.mark.parametrize(
    ("dx", "gap", "expected"),
    [
        (80.0, 0.0, ("sprite", "base")),
        (80.01, 0.0, None),
        (0.0, -80.0, ("sprite", "base")),
        (0.0, 180.0, ("sprite", "base")),
        (0.0, -80.01, None),
        (0.0, 180.01, None),
    ],
)
def test_hover_horizontal_and_vertical_threshold_boundaries(dx, gap, expected):
    world = StackWorld()
    base = make_candidate("base", cx=200.0, top=300.0, w=100.0, h=30.0)
    drag = make_candidate(
        "drag",
        cx=200.0 + dx,
        top=300.0 - gap - 30.0,
        w=60.0,
        h=30.0,
        state=ss.INTERACTION_DRAG,
    )
    assert world.find_hover_target(drag, [base, drag]) == expected


def test_hover_requires_drag_state_and_skips_stacked_or_invalid_candidates():
    world = StackWorld()
    base = make_candidate("base")
    normal_drag = make_candidate("drag", top=270.0, w=60.0)
    assert world.find_hover_target(normal_drag, [base, normal_drag]) is None
    assert world.try_stack_drop(normal_drag, 0.0, 0.0, [base], now=0.0) == []

    drag = make_candidate(
        "drag",
        top=270.0,
        w=60.0,
        state=ss.INTERACTION_DRAG,
    )
    busy = make_candidate("busy", state="drag")
    assert world.find_hover_target(drag, [busy, drag]) is None

    stack_first(world, "base", "top")
    probe = make_candidate(
        "probe",
        cx=200.0,
        top=360.0,
        w=60.0,
        state=ss.INTERACTION_DRAG,
    )
    assert world.find_hover_target(probe, [base, probe]) is None


def test_hover_picks_nearest_legal_candidate():
    world = StackWorld()
    far = make_candidate("far", cx=200.0, top=300.0, w=100.0)
    near = make_candidate("near", cx=270.0, top=300.0, w=120.0)
    drag = make_candidate(
        "drag",
        cx=240.0,
        top=270.0,
        w=60.0,
        state=ss.INTERACTION_DRAG,
    )
    assert world.find_hover_target(drag, [far, near, drag]) == ("sprite", "near")


def test_hover_on_tower_uses_top_geometry_and_rejects_collapsing_tower():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    top = tower.members[-1]
    layout = world.member_layout(tower)
    top_y = layout[-1][2] - math.cos(tower.theta) * top.stack_h
    drag = make_candidate(
        "new",
        cx=layout[-1][1],
        top=top_y - 30.0,
        w=60.0,
        state=ss.INTERACTION_DRAG,
    )
    assert world.find_hover_target(drag, [drag]) == ("tower", tower.tower_id)

    tower.collapsing_timer = ss.COLLAPSE_DURATION
    assert world.find_hover_target(drag, [drag]) is None


def test_release_speed_at_or_above_limit_is_never_intercepted():
    world = StackWorld()
    _, base, drag = stack_first(world, gap=0.0)
    # 清空，仅验证高速判定。
    world.disband_tower(world.towers()[0].tower_id)
    assert world.try_stack_drop(drag, 420.0, 0.0, [base, drag], now=0.0) == []
    assert world.try_stack_drop(drag, 252.0, 336.0, [base, drag], now=0.0) == []
    assert world.try_stack_drop(drag, 600.0, 0.0, [base, drag], now=0.0) == []
    assert world.towers() == []
    assert not world.is_stacked("p0")

    events = world.try_stack_drop(drag, 251.0, 336.0, [base, drag], now=0.0)
    assert events
    assert world.towers()


def test_hover_and_drop_do_not_intercept_when_no_legal_target():
    world = StackWorld()
    base = make_candidate("base", cx=200.0, top=300.0, w=100.0)
    far = make_candidate(
        "drag",
        cx=500.0,
        top=270.0,
        w=60.0,
        state=ss.INTERACTION_DRAG,
    )
    assert world.find_hover_target(far, [base, far]) is None
    assert world.try_stack_drop(far, 0.0, 0.0, [base, far], now=0.0) == []
    assert world.towers() == []


# ---- 底座急刹 / 新塔 / 追加 / 短距落地 ----


def test_drop_on_normal_builds_tower_with_base_brake_and_hover_fall_offset():
    world = StackWorld()
    events, base, drag = stack_first(
        world,
        base_id="p0",
        pet_id="p1",
        base_top=300.0,
        base_w=100.0,
        base_h=30.0,
        w=80.0,
        h=30.0,
        dx=20.0,
        gap=30.0,
        mass=1.2,
        scale=1.5,
        now=4.0,
    )
    kinds = [event.kind for event in events]
    assert kinds == ["base_brake", "stacked"]
    brake = events[0]
    assert brake.phrase_kind == "base_hit"
    assert brake.anim == "stack_lie_down"
    assert brake.sprite_id == "p0"
    assert brake.member_ids == ("p0", "p1")
    assert events[1].anim == "stack_top"
    assert events[1].sprite_id == "p1"

    tower = world.towers()[0]
    assert len(world.towers()) == 1
    assert tower.tower_id == brake.tower_id
    assert tower.formed_at == 4.0
    assert tower.last_fatigue_roll_at == 4.0
    assert tower.base_x == pytest.approx(base.rect.center_x)
    assert tower.base_bottom_y == pytest.approx(base.rect.bottom)
    assert tower.theta == 0.0
    assert tower.omega == 0.0
    assert not world.is_stacked("other")
    assert world.tower_of("missing") is None

    base_member, top_member = tower.members
    assert base_member.sprite_id == "p0"
    assert base_member.rel_dx == 0.0
    assert base_member.stack_w == 100.0
    assert base_member.stack_h == 30.0
    assert base_member.state == "lie_down"
    assert base_member.anim_timer == pytest.approx(ss.LIE_DOWN_DURATION)
    assert top_member.sprite_id == "p1"
    assert top_member.rel_dx == pytest.approx(20.0)
    assert top_member.stack_w == 80.0
    assert top_member.stack_h == 30.0
    assert top_member.stack_mass == pytest.approx(1.2)
    assert top_member.scale == pytest.approx(1.5)
    assert top_member.state == "top"
    assert top_member.fall_offset_y == pytest.approx(30.0)
    assert top_member.fall_vy == 0.0

    assert world.is_stacked("p0") and world.is_stacked("p1")
    assert world.tower_of("p0") is tower
    assert world.tower_of("p1") is tower
    layout = world.member_layout(tower)
    assert layout[0][1] == pytest.approx(base.rect.center_x)
    assert layout[0][2] == pytest.approx(base.rect.bottom)
    assert layout[1][1] == pytest.approx(drag.rect.center_x)
    assert layout[1][2] == pytest.approx(drag.rect.bottom)


def test_zero_gap_drop_settles_immediately_with_squish_and_impulse():
    world = StackWorld()
    events, _, _ = stack_first(world, gap=0.0)
    tower = world.towers()[0]
    landed = next(event for event in events if event.kind == "landed")
    assert landed.phrase_kind == "landed"
    assert landed.anim == "stack_squish"
    assert landed.sprite_id == "p1"
    assert landed.member_ids == ("p0", "p1")
    assert tower.members[1].fall_offset_y == 0.0
    assert tower.members[0].state == "squish"
    assert tower.members[0].anim_timer == pytest.approx(ss.SQUISH_DURATION)
    assert tower.members[1].state == "top"
    assert abs(tower.omega) > 0.0


def test_short_fall_advances_by_gravity_then_lands_squishes_and_impulses():
    world = StackWorld()
    stack_first(world, gap=30.0, dx=20.0, now=0.0)
    tower = world.towers()[0]
    base, top = tower.members

    assert world.tick(0.05, now=0.05) == []
    assert top.fall_offset_y == pytest.approx(28.25)
    assert top.fall_vy == pytest.approx(70.0)
    assert base.state == "lie_down"
    assert tower.omega == 0.0

    events = world.tick(0.2, now=0.25)
    landed = next(event for event in events if event.kind == "landed")
    assert landed.phrase_kind == "landed"
    assert landed.anim == "stack_squish"
    assert landed.reason == "drop"
    assert base.state == "squish"
    assert base.anim_timer == pytest.approx(ss.SQUISH_DURATION)
    assert top.state == "top"
    assert top.fall_offset_y == 0.0
    assert top.fall_vy == 0.0
    assert tower.omega > 0.0

    world.tick(0.5, now=0.75)
    assert base.state == "lie"
    assert top.state == "top"


def test_lie_down_timer_transitions_to_lie_while_top_is_falling():
    world = StackWorld()
    stack_first(world, gap=30.0)
    tower = world.towers()[0]
    tower.members[0].anim_timer = 0.04
    world.tick(0.05, now=0.05)
    assert tower.members[1].fall_offset_y > 0.0
    assert tower.members[0].state == "lie"


def test_append_to_existing_tower_lands_on_old_top_with_squish():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    tower_id = tower.tower_id
    formed_at = tower.formed_at
    omega_before = tower.omega

    events, _ = add_to_tower(
        world,
        tower,
        "p2",
        dx=15.0,
        w=70.0,
        h=25.0,
        gap=20.0,
        now=5.0,
    )
    stacked = next(event for event in events if event.kind == "stacked")
    assert stacked.member_ids == ("p0", "p1", "p2")
    assert stacked.anim == "stack_top"
    assert tower.tower_id == tower_id
    assert tower.formed_at == formed_at
    assert [m.sprite_id for m in tower.members] == ["p0", "p1", "p2"]
    assert tower.members[1].state == "lie"
    assert tower.members[2].state == "top"
    assert tower.members[2].fall_offset_y == pytest.approx(20.0)
    assert tower.members[2].rel_dx == pytest.approx(15.0, abs=0.05)
    assert tower.members[2].stack_w == 70.0
    assert tower.members[2].stack_h == 25.0

    world.tick(0.1, now=5.1)
    assert tower.members[2].fall_offset_y == pytest.approx(13.0)
    assert tower.members[2].fall_vy == pytest.approx(140.0)

    land_events = world.tick(0.2, now=5.3)
    landed = next(event for event in land_events if event.kind == "landed")
    assert landed.phrase_kind == "landed"
    assert landed.sprite_id == "p2"
    assert landed.member_ids == ("p0", "p1", "p2")
    assert tower.members[0].state == "lie"
    assert tower.members[1].state == "squish"
    assert tower.members[2].state == "top"
    assert tower.members[2].fall_offset_y == 0.0
    assert tower.omega != omega_before


# ---- 撞顶直接塌方 ----


def test_ceiling_triggers_immediate_collapse_bounce_and_scatter():
    world = StackWorld()
    world.set_bounds_top(300.0)
    events, _, _ = stack_first(world, gap=0.0)
    tower = world.towers()[0]
    assert tower.bounds_top == 300.0
    collapse = next(event for event in events if event.kind == "collapse")
    assert collapse.reason == "ceiling"
    assert collapse.phrase_kind == "collapse"
    assert collapse.anim == "stack_collapse"
    assert collapse.member_ids == ("p0", "p1")
    assert set(collapse.velocities) == {"p1"}
    bounce_vx, bounce_vy = collapse.velocities["p1"]
    assert bounce_vx != 0.0
    assert bounce_vy > 0.0
    assert tower.collapsing_timer == pytest.approx(ss.COLLAPSE_DURATION)
    assert all(member.state == "collapsing" for member in tower.members)

    probe = make_candidate(
        "probe",
        cx=tower.base_x,
        top=240.0,
        w=60.0,
        state=ss.INTERACTION_DRAG,
    )
    assert world.find_hover_target(probe, [probe]) is None

    assert world.tick(0.299, now=0.1) == []
    assert tower in world.towers()
    assert tower.collapsing_timer == pytest.approx(0.001)
    scatter_events = world.tick(0.001, now=0.101)
    scatter = next(event for event in scatter_events if event.kind == "scatter")
    assert scatter.reason == "ceiling"
    assert scatter.anim == "stack_scatter"
    assert scatter.member_ids == ("p0", "p1")
    assert scatter.velocities["p1"] == (bounce_vx, bounce_vy)
    assert set(scatter.velocities) == {"p0", "p1"}
    for vx, vy in scatter.velocities.values():
        assert math.isfinite(vx) and math.isfinite(vy)
    assert world.towers() == []
    assert not world.is_stacked("p0")
    assert not world.is_stacked("p1")


def test_ceiling_check_on_append_and_bounds_update_existing_tower():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    assert tower.bounds_top == 0.0
    world.set_bounds_top(280.0)
    assert world.bounds_top == 280.0
    assert tower.bounds_top == 280.0
    events, _ = add_to_tower(world, tower, "p2", gap=0.0)
    collapse = next(event for event in events if event.kind == "collapse")
    assert collapse.reason == "ceiling"
    assert len(tower.members) == 3
    assert all(member.state == "collapsing" for member in tower.members)


# ---- 抽顶 / 中 / 底积木与砸落冲量 ----


def test_pull_top_rebounds_then_single_remaining_disbands():
    world = StackWorld()
    tower = make_default_tower(world, 3, settle=True)
    omega_before = tower.omega
    events = world.pull_out("p2", now=10.0)
    pulled = events[0]
    assert pulled.kind == "pull_out"
    assert pulled.phrase_kind == "pull_out"
    assert pulled.sprite_id == "p2"
    assert pulled.member_ids == ("p0", "p1")
    assert pulled.reason == "top"
    assert not world.is_stacked("p2")
    assert world.towers() == [tower]
    assert [m.sprite_id for m in tower.members] == ["p0", "p1"]
    assert tower.members[-1].state == "top"
    assert abs(tower.omega - omega_before) == pytest.approx(
        ss.TOP_PULL_REBOUND_OMEGA,
        abs=1e-6,
    )

    second = world.pull_out("p1", now=11.0)
    kinds = [event.kind for event in second]
    assert kinds == ["pull_out", "disband"]
    disband = second[1]
    assert disband.reason == "top_pull"
    assert disband.member_ids == ("p0",)
    assert disband.sprite_id == "p0"
    assert world.towers() == []
    assert not world.is_stacked("p0")
    assert not world.is_stacked("p1")
    assert tower.members[0].state == "lie"
    assert world.pull_out("p1", now=12.0) == []


def test_pull_middle_preserves_upper_geometry_then_impacts_and_squishes_support():
    world = StackWorld()
    stack_first(world, "p0", "p1", base_w=100.0, base_h=30.0, w=80.0, h=30.0, dx=10.0)
    tower = world.tower_of("p0")
    assert tower is not None
    add_to_tower(world, tower, "p2", dx=-5.0, w=80.0, h=30.0)
    before_layout = world.member_layout(tower)
    c_center_before = before_layout[2][1]
    c_bottom_before = before_layout[2][2]
    middle_height = tower.members[1].stack_h

    events = world.pull_out("p1", now=1.0)
    assert events[0].kind == "pull_out"
    assert events[0].phrase_kind == "pull_out"
    assert events[0].reason == "middle"
    assert not world.is_stacked("p1")
    assert [m.sprite_id for m in tower.members] == ["p0", "p2"]
    c_member = tower.members[1]
    assert c_member.fall_offset_y == pytest.approx(middle_height)
    assert c_member.fall_vy == 0.0
    after_pull_layout = world.member_layout(tower)
    assert after_pull_layout[1][1] == pytest.approx(c_center_before)
    assert after_pull_layout[1][2] == pytest.approx(c_bottom_before)

    world.tick(0.05, now=1.05)
    assert c_member.fall_offset_y == pytest.approx(28.25)
    assert c_member.fall_vy == pytest.approx(70.0)
    omega_before_land = tower.omega

    land_events = world.tick(0.3, now=1.35)
    landed = next(event for event in land_events if event.kind == "landed")
    assert landed.phrase_kind is None
    assert landed.anim == "stack_squish"
    assert landed.reason == "pull_out_fall"
    assert landed.sprite_id == "p2"
    assert c_member.fall_offset_y == 0.0
    assert c_member.fall_vy == 0.0
    assert c_member.state == "top"
    assert tower.members[0].state == "squish"
    assert tower.members[0].anim_timer == pytest.approx(ss.SQUISH_DURATION)
    assert tower.omega != omega_before_land
    assert len(tower.members) == 2
    assert world.is_stacked("p2")

    world.tick(0.25, now=1.60)
    world.tick(0.25, now=1.85)
    assert tower.members[0].state == "lie"


def test_pull_base_relocates_new_base_and_keeps_upper_world_x_then_squishes():
    world = StackWorld()
    stack_first(world, "p0", "p1", w=80.0, dx=10.0)
    tower = world.tower_of("p0")
    assert tower is not None
    add_to_tower(world, tower, "p2", dx=-5.0, w=80.0)
    before_layout = world.member_layout(tower)
    old_p1_center = before_layout[1][1]
    old_p2_center = before_layout[2][1]
    old_p2_bottom = before_layout[2][2]
    old_base_bottom = tower.base_bottom_y
    base_height = tower.members[0].stack_h

    events = world.pull_out("p0", now=2.0)
    assert events[0].kind == "pull_out"
    assert events[0].reason == "base"
    assert not world.is_stacked("p0")
    assert [m.sprite_id for m in tower.members] == ["p1", "p2"]
    assert tower.base_bottom_y == pytest.approx(old_base_bottom)
    assert tower.base_x == pytest.approx(old_p1_center)
    assert tower.members[0].rel_dx == 0.0
    assert tower.members[1].rel_dx == pytest.approx(-5.0)
    assert tower.members[0].fall_offset_y == pytest.approx(base_height)
    assert tower.members[1].fall_offset_y == pytest.approx(base_height)
    assert tower.members[0].fall_vy == 0.0
    layout_after_pull = world.member_layout(tower)
    assert layout_after_pull[1][1] == pytest.approx(old_p2_center)
    assert layout_after_pull[1][2] == pytest.approx(old_p2_bottom)

    omega_before_land = tower.omega
    land_events = world.tick(0.6, now=2.6)
    landed = next(event for event in land_events if event.kind == "landed")
    assert landed.reason == "pull_out_fall"
    assert tower.members[0].state == "squish"
    assert tower.members[1].state == "top"
    assert tower.omega != omega_before_land
    assert len(tower.members) == 2

    world.tick(0.5, now=3.1)
    assert tower.members[0].state == "lie"
    assert world.towers() == [tower]


def test_pull_base_from_two_members_drops_last_pet_then_disbands_on_landing():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    fall_height = tower.members[0].stack_h
    events = world.pull_out("p0", now=1.0)
    assert events[0].kind == "pull_out"
    assert events[0].reason == "base"
    assert len(tower.members) == 1
    assert tower.members[0].fall_offset_y == pytest.approx(fall_height)
    assert world.is_stacked("p1")
    land_events = world.tick(0.3, now=1.3)
    kinds = [event.kind for event in land_events]
    assert kinds == ["landed", "disband"]
    assert land_events[0].phrase_kind is None
    assert land_events[0].anim == "stack_squish"
    assert land_events[1].reason == "pull_out_fall"
    assert land_events[1].member_ids == ("p1",)
    assert world.towers() == []
    assert not world.is_stacked("p0")
    assert not world.is_stacked("p1")
    assert tower.members[0].state == "lie"


def test_pull_middle_landing_can_trigger_eccentricity_collapse():
    world = StackWorld()
    stack_first(
        world,
        "a",
        "b",
        base_w=100.0,
        base_h=24.0,
        w=200.0,
        h=24.0,
        dx=10.0,
    )
    tower = world.tower_of("a")
    assert tower is not None
    add_to_tower(world, tower, "c", dx=40.0, w=60.0, h=24.0)
    assert tower.collapsing_timer == 0.0

    world.pull_out("b", now=0.0)
    assert [m.sprite_id for m in tower.members] == ["a", "c"]
    assert tower.members[1].fall_offset_y == pytest.approx(24.0)
    first_tick = world.tick(0.1, now=0.1)
    assert not any(event.kind == "collapse" for event in first_tick)
    assert tower.members[1].fall_offset_y > 0.0

    second_tick = world.tick(0.1, now=0.2)
    kinds = [event.kind for event in second_tick]
    assert "landed" in kinds
    assert "collapse" in kinds
    collapse = next(event for event in second_tick if event.kind == "collapse")
    assert collapse.reason == "instability"
    assert tower.collapsing_timer == pytest.approx(ss.COLLAPSE_DURATION)
    assert all(member.state == "collapsing" for member in tower.members)

    scatter_events = world.tick(ss.COLLAPSE_DURATION, now=0.5)
    scatter = next(event for event in scatter_events if event.kind == "scatter")
    assert scatter.reason == "instability"
    assert scatter.member_ids == ("a", "c")
    assert set(scatter.velocities) == {"a", "c"}
    assert world.towers() == []


# ---- 质量模型 / 偏心阈值 / 刚度 / 过冲与预警 ----


def test_eccentricity_warning_threshold_and_latch():
    world = StackWorld()
    events, _, _ = stack_first(world, dx=29.0, gap=0.0)
    tower = world.tower_of("p0")
    assert tower is not None
    assert not any(event.kind == "wobble" for event in events)
    assert tower.wobble_warned is False

    world_b = StackWorld()
    events_b, _, _ = stack_first(world_b, dx=30.0, gap=0.0)
    tower_b = world_b.tower_of("p0")
    assert tower_b is not None
    wobble = next(event for event in events_b if event.kind == "wobble")
    assert wobble.phrase_kind == "wobble"
    assert wobble.anim == "stack_wobble"
    assert wobble.member_ids == ("p0", "p1")
    assert tower_b.wobble_warned is True
    assert all(member.state == "wobble" for member in tower_b.members)

    later = []
    for _ in range(40):
        later.extend(world_b.tick(0.02, now=0.0))
    assert not any(event.kind == "wobble" for event in later)
    assert all(member.state == "wobble" for member in tower_b.members)


def test_top_heavy_mass_penalty_and_scale_squared():
    world_heavy_base = StackWorld()
    stack_first(
        world_heavy_base,
        base_mass=5.0,
        mass=1.0,
        scale=1.0,
        dx=25.0,
        gap=0.0,
    )
    heavy_events = []
    # stack_first above did not return its events in this call; rebuild cleanly.
    world_heavy_base = StackWorld()
    heavy_events, _, _ = stack_first(
        world_heavy_base,
        base_mass=5.0,
        mass=1.0,
        scale=1.0,
        dx=25.0,
        gap=0.0,
    )
    heavy_tower = world_heavy_base.tower_of("p0")
    assert heavy_tower is not None
    assert heavy_tower.collapsing_timer == 0.0
    assert not any(event.kind == "collapse" for event in heavy_events)
    assert not any(event.kind == "wobble" for event in heavy_events)

    world_scale = StackWorld()
    scale_events, _, _ = stack_first(
        world_scale,
        base_mass=0.5,
        mass=1.0,
        scale=2.0,
        dx=25.0,
        gap=0.0,
    )
    scale_tower = world_scale.tower_of("p0")
    assert scale_tower is not None
    collapse = next(event for event in scale_events if event.kind == "collapse")
    assert collapse.reason == "instability"
    assert scale_tower.collapsing_timer == pytest.approx(ss.COLLAPSE_DURATION)
    assert all(member.state == "collapsing" for member in scale_tower.members)


def test_collapse_start_idx_marks_first_unstable_layer_and_scatters_all():
    world = StackWorld()
    stack_first(
        world,
        "a",
        "b",
        base_w=400.0,
        base_h=24.0,
        w=50.0,
        h=24.0,
        gap=0.0,
    )
    tower = world.tower_of("a")
    assert tower is not None
    events, _ = add_to_tower(world, tower, "c", dx=30.0, w=60.0, h=24.0)
    collapse = next(event for event in events if event.kind == "collapse")
    assert collapse.reason == "instability"
    assert tower.collapse_start_idx == 1
    assert all(member.state == "collapsing" for member in tower.members)

    scatter_events = world.tick(ss.COLLAPSE_DURATION, now=0.0)
    scatter = next(event for event in scatter_events if event.kind == "scatter")
    assert scatter.member_ids == ("a", "b", "c")
    assert set(scatter.velocities) == {"a", "b", "c"}
    assert world.towers() == []


def test_angular_dynamics_underdamped_overshoot_and_decay():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    tower.theta = 0.0
    tower.omega = 0.0
    tower.wobble_warned = False
    world.poke("p1", impulse=1.5)
    max_theta = 0.0
    min_theta = 0.0
    for _ in range(200):
        world.tick(0.01, now=0.0)
        max_theta = max(max_theta, tower.theta)
        min_theta = min(min_theta, tower.theta)
    assert max_theta > 0.1
    assert min_theta < -0.02
    assert abs(tower.theta) < max_theta * 0.25


def test_equilibrium_tilt_follows_eccentricity_formula():
    world = StackWorld()
    stack_first(world, dx=20.0, gap=0.0)
    tower = world.towers()[0]
    tower.theta = 0.0
    tower.omega = 0.0
    tower.wobble_warned = False
    for _ in range(400):
        world.tick(0.01, now=0.0)
    eta = 20.0 / (ss.SUPPORT_HALF_WIDTH_RATIO * 100.0)
    expected = ss.C_THETA * eta
    assert tower.theta == pytest.approx(expected, abs=3e-3)
    assert tower.wobble_warned is False


def _peak_after_poke(
    world: StackWorld,
    top_id: str,
    *,
    impulse: float = 1.5,
    ticks: int = 150,
    dt: float = 0.01,
) -> float:
    tower = world.towers()[0]
    tower.theta = 0.0
    tower.omega = 0.0
    tower.wobble_warned = False
    world.poke(top_id, impulse=impulse)
    peak = 0.0
    for _ in range(ticks):
        world.tick(dt, now=0.0)
        peak = max(peak, abs(tower.theta))
    return peak


def test_stiffness_decreases_with_mass_ratio_and_height():
    world_heavy_base = StackWorld()
    make_default_tower(
        world_heavy_base,
        2,
        base_mass=5.0,
        top_mass=1.0,
        settle=True,
    )
    heavy_base_peak = _peak_after_poke(world_heavy_base, "p1")

    world_heavy_top = StackWorld()
    make_default_tower(
        world_heavy_top,
        2,
        base_mass=1.0,
        top_mass=5.0,
        settle=True,
    )
    heavy_top_peak = _peak_after_poke(world_heavy_top, "p1")
    assert heavy_top_peak > heavy_base_peak * 1.2

    world_short = StackWorld()
    make_default_tower(
        world_short,
        2,
        base_mass=1.0,
        top_mass=1.0,
        settle=True,
    )
    short_peak = _peak_after_poke(world_short, "p1")

    world_tall = StackWorld()
    make_default_tower(
        world_tall,
        4,
        base_mass=1.0,
        top_mass=1.0,
        settle=True,
    )
    tall_peak = _peak_after_poke(world_tall, "p3")
    assert tall_peak > short_peak * 1.1


def test_tilt_wobble_emits_once_and_restores_states_after_settling():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    tower.theta = 0.0
    tower.omega = 0.0
    tower.wobble_warned = False
    assert tower.members[0].state == "lie"
    assert tower.members[1].state == "top"
    poke_events = world.poke("p1", impulse=4.0)
    assert poke_events[0].kind == "poke"

    wobble_count = 0
    saw_wobble_states = False
    for _ in range(400):
        events = world.tick(0.01, now=0.0)
        if any(event.kind == "wobble" for event in events):
            wobble_count += 1
            saw_wobble_states = all(
                member.state == "wobble" for member in tower.members
            )
    assert wobble_count == 1
    assert saw_wobble_states
    assert tower.wobble_warned is False
    assert tower.members[0].state == "lie"
    assert tower.members[1].state == "top"


def test_poke_default_explicit_impulse_and_non_member_guard():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    assert world.poke("missing") == []
    tower.theta = 0.0
    tower.omega = 0.0
    default_events = world.poke("p1")
    assert len(default_events) == 1
    event = default_events[0]
    assert event.kind == "poke"
    assert event.phrase_kind == "poke"
    assert event.anim == "stack_wobble"
    assert event.sprite_id == "p1"
    assert event.member_ids == ("p0", "p1")
    assert tower.omega == pytest.approx(ss.DEFAULT_POKE_IMPULSE)

    tower.omega = 0.25
    explicit = world.poke("p0", impulse=0.42)
    assert explicit[0].sprite_id == "p0"
    assert tower.omega == pytest.approx(0.67)


def test_nudge_tower_injects_impulse_and_ignores_collapsing_tower():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    tower.omega = 0.0
    events = world.nudge_tower(tower.tower_id, 0.33)
    assert len(events) == 1
    nudge = events[0]
    assert nudge.kind == "nudge"
    assert nudge.anim == "stack_wobble"
    assert nudge.member_ids == ("p0", "p1")
    assert tower.omega == pytest.approx(0.33)
    assert world.nudge_tower("missing", 0.5) == []

    tower.collapsing_timer = ss.COLLAPSE_DURATION
    assert world.nudge_tower(tower.tower_id, 0.5) == []
    assert tower.omega == pytest.approx(0.33)


# ---- 失稳塌方演出与抛物线初速 ----


def test_instability_collapse_duration_and_parabolic_scatter_velocities():
    world = StackWorld()
    tower = make_default_tower(world, 3, settle=True)
    tower.theta = 0.0
    tower.omega = 0.0
    tower.wobble_warned = False
    world.poke("p2", impulse=8.0)

    collapse_event = None
    for _ in range(200):
        events = world.tick(0.01, now=0.0)
        collapse_event = next(
            (event for event in events if event.kind == "collapse"),
            None,
        )
        if collapse_event is not None:
            break
    assert collapse_event is not None
    assert collapse_event.kind == "collapse"
    assert collapse_event.phrase_kind == "collapse"
    assert collapse_event.anim == "stack_collapse"
    assert collapse_event.reason == "instability"
    assert collapse_event.member_ids == ("p0", "p1", "p2")
    assert 0.0 < tower.collapsing_timer <= ss.COLLAPSE_DURATION + 1e-9
    assert all(member.state == "collapsing" for member in tower.members)

    assert world.tick(0.1, now=0.0) == []
    assert world.towers() == [tower]
    assert tower.collapsing_timer == pytest.approx(ss.COLLAPSE_DURATION - 0.1)

    scatter_events = world.tick(0.2, now=0.0)
    scatter = next(event for event in scatter_events if event.kind == "scatter")
    assert scatter.kind == "scatter"
    assert scatter.anim == "stack_scatter"
    assert scatter.reason == "instability"
    assert scatter.member_ids == ("p0", "p1", "p2")
    assert set(scatter.velocities) == {"p0", "p1", "p2"}
    for vx, vy in scatter.velocities.values():
        assert math.isfinite(vx) and math.isfinite(vy)
    assert abs(scatter.velocities["p2"][0]) > abs(scatter.velocities["p0"][0])
    assert scatter.velocities["p2"][1] < scatter.velocities["p0"][1]
    assert scatter.velocities["p2"][1] < 0.0
    assert world.towers() == []
    assert not world.is_stacked("p0")
    assert not world.is_stacked("p2")


def test_tick_nonpositive_and_nonfinite_dt_is_noop():
    world = StackWorld()
    tower = make_default_tower(world, 2, settle=True)
    tower.theta = 0.1
    tower.omega = 0.2
    before = (tower.theta, tower.omega, tower.members[0].fall_offset_y)
    assert world.tick(0.0, now=10.0) == []
    assert world.tick(-0.1, now=10.0) == []
    assert world.tick(float("nan"), now=10.0) == []
    assert (tower.theta, tower.omega, tower.members[0].fall_offset_y) == before


# ---- 疲劳概率 / 安稳期 / 掷骰 / 1.0s 柔和散开 ----


def test_fatigue_probability_formula_grace_mass_height_and_cap():
    equal = PetTower(
        "t-equality",
        200.0,
        300.0,
        [
            make_member("a", mass=1.0, w=100.0),
            make_member("b", mass=1.0, w=80.0),
        ],
    )
    assert ss.fatigue_probability(equal, 0.0) == 0.0
    assert ss.fatigue_probability(equal, 180.0) == 0.0
    p210 = ss.fatigue_probability(equal, 210.0)
    assert p210 == pytest.approx(0.04 + 0.03 * 0.5)
    p240 = ss.fatigue_probability(equal, 240.0)
    assert p240 == pytest.approx(0.04 + 0.03 * 1.0)
    assert p240 > p210

    heavy_top = PetTower(
        "t-top",
        200.0,
        300.0,
        [
            make_member("a", mass=1.0, w=100.0),
            make_member("b", mass=5.0, w=80.0),
        ],
    )
    expected_heavy = 0.04 + 0.03 * 0.5 * max(1.0, 5.0 ** 0.35)
    assert ss.fatigue_probability(heavy_top, 210.0) == pytest.approx(
        expected_heavy
    )

    heavy_base = PetTower(
        "t-base",
        200.0,
        300.0,
        [
            make_member("a", mass=5.0, w=100.0),
            make_member("b", mass=1.0, w=80.0),
        ],
    )
    assert ss.fatigue_probability(heavy_base, 210.0) == pytest.approx(p210)

    tall = PetTower(
        "t-tall",
        200.0,
        300.0,
        [
            make_member("a", mass=1.0, w=100.0),
            make_member("b", mass=1.0, w=80.0),
            make_member("c", mass=1.0, w=80.0),
            make_member("d", mass=1.0, w=80.0),
        ],
    )
    expected_tall = (
        0.04
        + 0.03
        * 0.5
        * (1.0 + 0.25 * 2)
        * max(1.0, 3.0 ** 0.35)
    )
    assert ss.fatigue_probability(tall, 210.0) == pytest.approx(expected_tall)
    far_future = 180.0 + 30.0 + 60.0 * 100000.0
    assert ss.fatigue_probability(equal, far_future) == pytest.approx(0.65)


def test_fatigue_grace_roll_interval_probability_rise_and_tired_leave_cycle():
    rng = SequenceRandom([0.999, 0.0])
    world = StackWorld(rng=rng)
    tower = make_default_tower(world, 2, now=0.0, settle=True)
    assert tower.formed_at == 0.0
    assert tower.last_fatigue_roll_at == 0.0
    assert rng.calls == 0

    no_events = world.tick(0.01, now=180.0)
    assert not any(event.kind == "tired_leave" for event in no_events)
    assert rng.calls == 0

    world.tick(0.01, now=209.9)
    assert rng.calls == 0
    assert tower.tired_timer == 0.0

    miss_events = world.tick(0.01, now=210.0)
    assert rng.calls == 1
    assert tower.last_fatigue_roll_at == 210.0
    assert tower.tired_timer == 0.0
    assert not any(event.kind == "tired_leave" for event in miss_events)

    world.tick(0.01, now=239.9)
    assert rng.calls == 1

    omega_before = tower.omega
    hit_events = world.tick(0.01, now=240.0)
    assert rng.calls == 2
    assert tower.last_fatigue_roll_at == 240.0
    tired = next(event for event in hit_events if event.kind == "tired_leave")
    assert tired.phrase_kind == "tired_leave"
    assert tired.anim == "stack_wobble"
    assert tired.reason == "fatigue"
    assert tired.sprite_id == "p0"
    assert tired.member_ids == ("p0", "p1")
    assert tower.tired_timer == pytest.approx(ss.TIRED_LEAVE_DURATION)
    assert tower.members[0].state == "tired_leaving"
    assert tower.members[1].state == "wobble"
    assert abs(tower.omega - omega_before) > 0.3

    mid_events = world.tick(0.99, now=240.99)
    assert not any(event.kind == "scatter" for event in mid_events)
    assert tower.tired_timer > 0.0
    assert tower in world.towers()
    assert tower.members[0].state == "tired_leaving"

    scatter_events = world.tick(0.01, now=241.0)
    scatter = next(event for event in scatter_events if event.kind == "scatter")
    assert scatter.kind == "scatter"
    assert scatter.anim == "stack_scatter"
    assert scatter.reason == "tired_leave"
    assert scatter.member_ids == ("p0", "p1")
    assert set(scatter.velocities) == {"p0", "p1"}
    for vx, vy in scatter.velocities.values():
        assert math.isfinite(vx) and math.isfinite(vy)
        assert abs(vx) <= 60.0
        assert vy > 0.0
    assert world.towers() == []
    assert not world.is_stacked("p0")
    assert not world.is_stacked("p1")


# ---- 手动拆散 / forget ----


def test_disband_tower_manual_missing_and_new_tower_id():
    world = StackWorld()
    assert world.disband_tower("missing") == []
    tower = make_default_tower(world, 3, settle=True)
    old_id = tower.tower_id
    events = world.disband_tower(old_id, reason="manual")
    assert len(events) == 1
    event = events[0]
    assert event.kind == "disband"
    assert event.reason == "manual"
    assert event.sprite_id == "p0"
    assert event.member_ids == ("p0", "p1", "p2")
    assert world.towers() == []
    for sprite_id in ("p0", "p1", "p2"):
        assert not world.is_stacked(sprite_id)
    assert all(member.state == "lie" for member in tower.members)
    assert world.disband_tower(old_id) == []

    new_tower = make_default_tower(world, 2, settle=True)
    assert new_tower.tower_id != old_id


def test_forget_top_middle_base_and_non_member():
    world = StackWorld()
    assert world.forget("missing", now=0.0) == []
    tower = make_default_tower(world, 3, settle=True)
    omega_before = tower.omega
    events = world.forget("p2", now=0.0)
    assert len(events) == 1
    assert events[0].kind == "forget"
    assert events[0].phrase_kind is None
    assert events[0].reason == "forget"
    assert events[0].sprite_id == "p2"
    assert events[0].member_ids == ("p0", "p1")
    assert not world.is_stacked("p2")
    assert [m.sprite_id for m in tower.members] == ["p0", "p1"]
    assert tower.members[-1].state == "top"
    assert tower.omega != omega_before

    world_middle = StackWorld()
    tower_middle = make_default_tower(world_middle, 3, settle=True)
    middle_height = tower_middle.members[1].stack_h
    middle_events = world_middle.forget("p1", now=0.0)
    assert middle_events[0].kind == "forget"
    assert not world_middle.is_stacked("p1")
    assert [m.sprite_id for m in tower_middle.members] == ["p0", "p2"]
    assert tower_middle.members[1].fall_offset_y == pytest.approx(middle_height)
    land_events = world_middle.tick(0.3, now=0.3)
    assert any(event.kind == "landed" for event in land_events)
    assert tower_middle.members[0].state == "squish"
    assert len(tower_middle.members) == 2
    assert tower_middle.members[1].fall_offset_y == 0.0

    world_base = StackWorld()
    tower_base = make_default_tower(world_base, 2, settle=True)
    base_height = tower_base.members[0].stack_h
    base_events = world_base.forget("p0", now=0.0)
    assert base_events[0].kind == "forget"
    assert not world_base.is_stacked("p0")
    assert world_base.is_stacked("p1")
    assert tower_base.members[0].fall_offset_y == pytest.approx(base_height)
    base_land_events = world_base.tick(0.3, now=0.3)
    kinds = [event.kind for event in base_land_events]
    assert kinds == ["landed", "disband"]
    assert base_land_events[1].member_ids == ("p1",)
    assert world_base.towers() == []
    assert not world_base.is_stacked("p1")


def test_forget_during_collapsing_removes_only_that_member_safely():
    world = StackWorld()
    world.set_bounds_top(300.0)
    events, _, _ = stack_first(world, gap=0.0)
    tower = world.towers()[0]
    assert any(event.kind == "collapse" for event in events)
    assert world.is_stacked("p1")

    forget_events = world.forget("p1", now=0.0)
    assert forget_events[0].kind == "forget"
    assert forget_events[0].member_ids == ("p0",)
    assert not world.is_stacked("p1")
    assert world.is_stacked("p0")
    assert [m.sprite_id for m in tower.members] == ["p0"]
    assert tower.members[0].state == "collapsing"
    assert tower.collapsing_timer == pytest.approx(ss.COLLAPSE_DURATION)

    scatter_events = world.tick(ss.COLLAPSE_DURATION, now=0.3)
    scatter = next(event for event in scatter_events if event.kind == "scatter")
    assert scatter.member_ids == ("p0",)
    assert set(scatter.velocities) == {"p0"}
    assert world.towers() == []
    assert not world.is_stacked("p0")


def test_falling_pet_is_caught_on_back_and_respects_scatter_cooldown():
    world = StackWorld()
    base = make_candidate("base", cx=200.0, top=300.0, w=100.0, h=40.0)
    falling = make_candidate(
        "faller",
        cx=210.0,
        top=250.0,
        w=60.0,
        h=40.0,
        state=ss.INTERACTION_THROWN,
    )
    # 向上飞时不接管，横向高速甩出不接管
    assert world.try_catch_falling(falling, 0.0, -100.0, [base, falling], now=1.0) == []
    assert world.try_catch_falling(falling, 300.0, 120.0, [base, falling], now=1.0) == []

    # 向下落入背上区间时直接建塔接管
    events = world.try_catch_falling(falling, 20.0, 180.0, [base, falling], now=1.0)
    assert any(ev.kind == "stacked" for ev in events)
    assert world.is_stacked("base") and world.is_stacked("faller")

    # 强行触发塌方散开后，冷却期内不立刻粘回
    tower = world.towers()[0]
    world._trigger_collapse(tower, reason="instability")
    scatter_events = world.tick(ss.COLLAPSE_DURATION, now=2.0)
    assert any(ev.kind == "scatter" for ev in scatter_events)
    assert world.try_catch_falling(falling, 0.0, 120.0, [base, falling], now=2.3) == []
    assert world.try_catch_falling(falling, 0.0, 120.0, [base, falling], now=2.9)


def test_low_speed_thrown_base_can_still_accept_stack_drop():
    world = StackWorld()
    base = make_candidate("base", cx=200.0, top=300.0, w=100.0, h=40.0, state=ss.INTERACTION_THROWN)
    drag = make_candidate("drag", cx=200.0, top=260.0, w=60.0, h=40.0, state=ss.INTERACTION_DRAG)
    events = world.try_stack_drop(drag, 0.0, 0.0, [base, drag], now=0.0)
    assert any(ev.kind == "stacked" for ev in events)
    assert world.is_stacked("base") and world.is_stacked("drag")


def test_angular_dynamics_snaps_to_rest_without_endless_micro_jitter():
    world = StackWorld()
    stack_first(world, "base", "top", gap=0.0)
    tower = world.towers()[0]
    world.poke("top", impulse=0.15)
    for step in range(300):
        world.tick(1.0 / 60.0, now=step / 60.0)
    assert tower.omega == 0.0
    assert tower.theta == 0.0
