# -*- coding: utf-8 -*-
"""堆堆乐核心物理与状态机（纯 Python 标准库，零 Qt 依赖）。

本模块只描述塔的几何、质量分布、角动力学、碰撞塌方与疲劳状态，不操作
任何窗口或 QWidget。渲染/行为层消费返回的 :class:`StackEvent`：

* ``kind`` 是状态机动作名（``base_brake`` / ``stacked`` / ``landed`` /
  ``wobble`` / ``collapse`` / ``scatter`` / ``pull_out`` / ``disband`` /
  ``poke`` / ``nudge`` / ``tired_leave`` / ``forget``）。
* ``phrase_kind`` 对应角色台词池的键；集成层可回落到
  :data:`DEFAULT_STACK_PHRASES`。
* ``anim`` 是堆堆乐专属动作的逻辑名（``stack_lie_down`` 等）。
* ``velocities`` 在 ``scatter`` 事件中给出每只宠物交还抛掷物理时的
  初始速度 ``(vx, vy)``（屏幕坐标，y 向下为正）。

``fall_offset_y`` 的约定：**非负值表示成员离静止支撑面的悬空距离**，
因此 ``member_layout`` 中会从静止底边中减去它；自由落体时该值递减到 0。
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field

# ---- 交互状态 ----
INTERACTION_NORMAL = "normal"
INTERACTION_DRAG = "drag"
INTERACTION_STACKED = "stacked"
INTERACTION_THROWN = "thrown"

# ---- 悬停 / 松手阈值 ----
HOVER_DX_RATIO = 0.80
HOVER_GAP_MIN = -80.0
HOVER_GAP_MAX = 180.0
HOVER_MAX_RELEASE_SPEED = 420.0

# 自由落体落背自动接管窗口与塌方散开防粘回冷却
FALLING_CATCH_GAP_MIN = -48.0
FALLING_CATCH_GAP_MAX = 32.0
FALLING_CATCH_MAX_VX = 260.0
SCATTER_CATCH_COOLDOWN = 0.8

# 角动力学静止吸附死区（避免欠阻尼极小值无限震荡触发 60Hz 重绘）
ANGULAR_REST_THETA = 0.002
ANGULAR_REST_OMEGA = 0.01

# 兼容性的语义别名（方便集成层按含义引用）。
HOVER_MAX_CENTER_DX_RATIO = HOVER_DX_RATIO
HOVER_MIN_VERTICAL_GAP = HOVER_GAP_MIN
HOVER_MAX_VERTICAL_GAP = HOVER_GAP_MAX
RELEASE_SPEED_LIMIT = HOVER_MAX_RELEASE_SPEED

# ---- 常量 ----
GRAVITY = 1400.0  # px/s²，与 pet/physics.py 的抛掷重力一致
COLLAPSE_DURATION = 0.3
FATIGUE_GRACE_SEC = 180.0
FATIGUE_ROLL_INTERVAL_SEC = 30.0
TIRED_LEAVE_DURATION = 1.0

LIE_DOWN_DURATION = 0.5
SQUISH_DURATION = 0.45

# ---- 角动力学 ----
THETA_MAX = 0.40
THETA_WARN = 0.26
THETA_CRIT = 0.50
ETA_WARN = 0.65
ETA_CRIT = 1.0
C_THETA = 0.18

STIFFNESS_BASE = 75.0
STIFFNESS_MASS_PENALTY = 0.55
STIFFNESS_HEIGHT_PENALTY = 0.12
DAMPING_RATIO = 0.28  # 欠阻尼：带轻微过冲
MAX_DYNAMICS_SUBSTEP = 1.0 / 120.0

SUPPORT_HALF_WIDTH_RATIO = 0.45
SUPPORT_MASS_EXPONENT = 0.45

# ---- 冲量与演出参数 ----
TOP_PULL_REBOUND_OMEGA = 0.14
DEFAULT_POKE_IMPULSE = 0.55
TIRED_WOBBLE_IMPULSE = 0.45

DROP_IMPACT_OMEGA_PER_SPEED = 0.0018
DROP_IMPACT_BASE_FACTOR = 0.6
DROP_IMPACT_ETA_FACTOR = 0.9
DROP_MIN_SETTLE_IMPULSE = 0.08

PULL_IMPACT_OMEGA_PER_SPEED = 0.0024
PULL_IMPACT_BASE_FACTOR = 0.45
PULL_IMPACT_ETA_FACTOR = 1.0
PULL_MIN_SETTLE_IMPULSE = 0.04

CEILING_BOUNCE_SPEED = 380.0
CEILING_SIDE_SPEED = 220.0

# ---- 疲劳概率 ----
FATIGUE_BASE_PROBABILITY = 0.04
FATIGUE_TIME_RATE_PER_MIN = 0.03
FATIGUE_HEIGHT_BONUS = 0.25
FATIGUE_MASS_EXPONENT = 0.35
FATIGUE_MAX_PROBABILITY = 0.65

DEFAULT_STACK_PHRASES: dict[str, tuple[str, ...]] = {
    "base_hit": (
        "哇啊，突然压下来干嘛啦！",
        "轻、轻一点，腰要断啦！",
    ),
    "landed": (
        "稳稳落座，还挺软和～",
        "呼，差点滑下去。",
    ),
    "top_chill": (
        "站得高看得远～",
        "本鱼可是塔尖的装饰！",
    ),
    "wobble": (
        "喂喂，别晃啦要倒了！",
        "稳住稳住，屏住呼吸！",
    ),
    "pull_out": (
        "诶诶诶，我的底座被抽走了！",
        "别抽别抽，要散架啦！",
    ),
    "collapse": (
        "呜哇——全倒啦！",
        "都怪上面那只太重了！",
    ),
    "tired_leave": (
        "腿麻了，先起来歇一会儿……",
        "被压太久啦，本鱼要溜了！",
    ),
    "poke": (
        "别戳啦，真的要塌了！",
        "再戳人家就翻脸咯！",
    ),
}


@dataclass
class Rect:
    """轻量矩形（stack_box 坐标系，y 向下）。"""

    x: float
    y: float
    w: float
    h: float

    @property
    def left(self) -> float:
        return self.x

    @property
    def top(self) -> float:
        return self.y

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def center_x(self) -> float:
        return self.x + self.w / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.h / 2.0


@dataclass
class StackCandidate:
    sprite_id: str
    character_id: str
    scale: float
    stack_mass: float
    rect: Rect
    interaction_state: str = INTERACTION_NORMAL


@dataclass
class StackMember:
    """塔成员。``rel_dx`` 相对直接下层中心（底层恒为 0）。"""

    sprite_id: str
    character_id: str
    scale: float
    stack_mass: float
    stack_w: float
    stack_h: float
    rel_dx: float
    state: str
    fall_offset_y: float = 0.0
    fall_vy: float = 0.0
    anim_timer: float = 0.0


@dataclass
class PetTower:
    tower_id: str
    base_x: float
    base_bottom_y: float
    members: list[StackMember]
    theta: float = 0.0
    omega: float = 0.0
    formed_at: float = 0.0
    last_fatigue_roll_at: float = 0.0
    collapsing_timer: float = 0.0
    collapse_start_idx: int = 0
    tired_timer: float = 0.0
    wobble_warned: bool = False
    bounds_top: float = 0.0


@dataclass
class StackEvent:
    kind: str
    tower_id: str
    sprite_id: str | None = None
    member_ids: tuple[str, ...] = ()
    phrase_kind: str | None = None
    anim: str | None = None
    velocities: dict[str, tuple[float, float]] = field(default_factory=dict)
    reason: str = ""


def effective_mass(member: StackMember) -> float:
    """成员有效质量 m_i = stack_mass_i * scale_i²。"""
    value = float(member.stack_mass) * (float(member.scale) ** 2)
    return max(value, 1e-9)


def _member_offsets(tower: PetTower) -> list[float]:
    """各成员相对底层中心的静止累计水平偏移。"""
    members = tower.members
    if not members:
        return []
    offsets = [0.0]
    run = 0.0
    for member in members[1:]:
        run += float(member.rel_dx)
        offsets.append(run)
    return offsets


def _tower_metrics(tower: PetTower) -> tuple[float, int | None, float, float]:
    """返回 (最大偏心度 eta, 首个失稳层下标, 总重心带符号偏移, r0)。

    ``r0`` 是底层质量比 M_{>0}/m_0（单层为 0），供刚度与疲劳使用。
    """
    members = tower.members
    n = len(members)
    if n == 0:
        return 0.0, None, 0.0, 0.0
    offsets = _member_offsets(tower)
    masses = [effective_mass(member) for member in members]
    max_eta = 0.0
    first_unstable: int | None = None
    ratios: list[float] = [0.0] * n

    for k in range(n - 1):
        upper_mass = sum(masses[k + 1:])
        if upper_mass <= 0.0:
            continue
        mass_k = masses[k]
        ratio = upper_mass / mass_k
        ratios[k] = ratio
        x_bar = sum(
            masses[j] * (offsets[j] - offsets[k])
            for j in range(k + 1, n)
        ) / upper_mass
        width = max(0.0, float(members[k].stack_w))
        w_eff = (
            SUPPORT_HALF_WIDTH_RATIO * width
            / max(1.0, ratio ** SUPPORT_MASS_EXPONENT)
        )
        if w_eff <= 1e-9:
            eta = math.inf if abs(x_bar) > 1e-9 else 0.0
        else:
            eta = abs(x_bar) / w_eff
        if eta > max_eta:
            max_eta = eta
        if eta >= ETA_CRIT and first_unstable is None:
            first_unstable = k

    total_mass = sum(masses)
    signed_offset = (
        sum(masses[i] * offsets[i] for i in range(n)) / total_mass
        if total_mass > 0.0
        else 0.0
    )
    r0 = ratios[0] if n >= 2 else 0.0
    return max_eta, first_unstable, signed_offset, r0


def fatigue_probability(tower: PetTower, now: float) -> float:
    """SPEC §5.7 的疲劳散开概率（安稳期内为 0）。"""
    n = len(tower.members)
    if n < 2:
        return 0.0
    elapsed = float(now) - float(tower.formed_at) - FATIGUE_GRACE_SEC
    if elapsed <= 0.0:
        return 0.0
    dt_min = elapsed / 60.0
    _, _, _, r0 = _tower_metrics(tower)
    height_factor = 1.0 + FATIGUE_HEIGHT_BONUS * max(0, n - 2)
    mass_factor = max(1.0, r0 ** FATIGUE_MASS_EXPONENT)
    raw = (
        FATIGUE_BASE_PROBABILITY
        + FATIGUE_TIME_RATE_PER_MIN * dt_min * height_factor * mass_factor
    )
    return min(FATIGUE_MAX_PROBABILITY, raw)


def member_layout(tower: PetTower) -> list[tuple[str, float, float, float]]:
    """返回每个成员的 ``(sprite_id, center_x, bottom_y, angle_deg)``。

    倾斜绕底层底边中心旋转：水平按 ``sin(theta) * height_above_base``
    弧线偏移，垂直抬升按 ``cos(theta)`` 缩短；``fall_offset_y`` 再额外
    向上悬空。底层高度为 0，因此底边位置不因倾角漂移。
    """
    sin_t = math.sin(tower.theta)
    cos_t = math.cos(tower.theta)
    angle_deg = math.degrees(tower.theta)
    result: list[tuple[str, float, float, float]] = []
    prefix_dx = 0.0
    height = 0.0
    for index, member in enumerate(tower.members):
        if index > 0:
            prefix_dx += float(member.rel_dx)
        center_x = tower.base_x + prefix_dx + sin_t * height
        bottom_y = (
            tower.base_bottom_y
            - cos_t * height
            - float(member.fall_offset_y)
        )
        result.append((member.sprite_id, center_x, bottom_y, angle_deg))
        height += float(member.stack_h)
    return result


def _hover_geometry_ok(
    drag_rect: Rect,
    target_cx: float,
    target_top: float,
    target_w: float,
    *,
    gap_min: float = HOVER_GAP_MIN,
    gap_max: float = HOVER_GAP_MAX,
) -> bool:
    dx = abs(drag_rect.center_x - target_cx)
    if dx > HOVER_DX_RATIO * max(0.0, target_w):
        return False
    gap = target_top - drag_rect.bottom
    return gap_min <= gap <= gap_max


def _tower_top_info(tower: PetTower) -> tuple[float, float, float, float, float]:
    """返回塔顶 (cx, top_y, stack_w, 总高度, 顶层累计 rel_dx)。"""
    layout = member_layout(tower)
    top = tower.members[-1]
    top_cx = layout[-1][1]
    top_bottom = layout[-1][2]
    top_y = top_bottom - math.cos(tower.theta) * float(top.stack_h)
    total_h = sum(float(member.stack_h) for member in tower.members)
    prefix_top = sum(float(member.rel_dx) for member in tower.members[1:])
    return top_cx, top_y, float(top.stack_w), total_h, prefix_top


class StackWorld:
    """无 Qt 的堆堆乐世界：塔集合、事件输出与确定性可注入随机源。"""

    def __init__(
        self,
        rng: random.Random | None = None,
        *,
        bounds_top: float = 0.0,
    ) -> None:
        self.bounds_top = float(bounds_top)
        self.rng = rng if rng is not None else random.Random()
        self._towers: dict[str, PetTower] = {}
        self._member_tower: dict[str, str] = {}
        self._next_tower_seq = 1
        self._deform: dict[tuple[str, str], str] = {}
        self._pending_drops: set[str] = set()
        self._collapse_reasons: dict[str, str] = {}
        self._ceiling_velocities: dict[str, dict[str, tuple[float, float]]] = {}
        self._scatter_cooldown_until: dict[str, float] = {}

    # ---- 查询与边界 ----
    def set_bounds_top(self, top: float) -> None:
        self.bounds_top = float(top)
        for tower in self._towers.values():
            tower.bounds_top = self.bounds_top

    def tower_of(self, sprite_id: str) -> PetTower | None:
        tower_id = self._member_tower.get(sprite_id)
        if tower_id is None:
            return None
        return self._towers.get(tower_id)

    def is_stacked(self, sprite_id: str) -> bool:
        return self.tower_of(sprite_id) is not None

    def towers(self) -> list[PetTower]:
        return list(self._towers.values())

    def member_layout(self, tower: PetTower) -> list[tuple[str, float, float, float]]:
        return member_layout(tower)

    def _new_tower_id(self) -> str:
        tower_id = f"tower-{self._next_tower_seq}"
        self._next_tower_seq += 1
        return tower_id

    def _remove_tower(self, tower_id: str) -> None:
        tower = self._towers.pop(tower_id, None)
        if tower is not None:
            for member in tower.members:
                if self._member_tower.get(member.sprite_id) == tower_id:
                    self._member_tower.pop(member.sprite_id, None)
                self._pending_drops.discard(member.sprite_id)
        for key in [key for key in self._deform if key[0] == tower_id]:
            self._deform.pop(key, None)
        self._collapse_reasons.pop(tower_id, None)
        self._ceiling_velocities.pop(tower_id, None)

    def _set_deform(
        self,
        tower: PetTower,
        member: StackMember,
        state: str,
        duration: float,
    ) -> None:
        self._deform[(tower.tower_id, member.sprite_id)] = state
        member.state = state
        member.anim_timer = float(duration)

    def _tick_deform_timers(self, tower: PetTower, dt: float) -> None:
        for key, _state in list(self._deform.items()):
            if key[0] != tower.tower_id:
                continue
            member = next(
                (m for m in tower.members if m.sprite_id == key[1]),
                None,
            )
            if member is None:
                self._deform.pop(key, None)
                continue
            member.anim_timer = max(0.0, float(member.anim_timer) - dt)
            if member.anim_timer <= 1e-9:
                member.anim_timer = 0.0
                self._deform.pop(key, None)

    def _sync_member_states(self, tower: PetTower) -> None:
        members = tower.members
        n = len(members)
        if n == 0:
            return
        collapsing = tower.collapsing_timer > 0.0
        falling_any = any(abs(m.fall_offset_y) > 1e-6 for m in members)
        if not collapsing and not falling_any:
            eta, _, _, _ = _tower_metrics(tower)
            warning = (
                tower.tired_timer <= 0.0
                and (abs(tower.theta) >= THETA_WARN or eta >= ETA_WARN)
            )
        else:
            warning = False
        for index, member in enumerate(members):
            if collapsing:
                member.state = "collapsing"
            elif tower.tired_timer > 0.0:
                member.state = "tired_leaving" if index == 0 else "wobble"
            elif warning:
                member.state = "wobble"
            elif n == 1:
                member.state = "lie"
            elif index == n - 1:
                member.state = "top"
            else:
                deform = self._deform.get((tower.tower_id, member.sprite_id))
                member.state = deform if deform is not None else "lie"

    # ---- 悬停与落宠 ----
    def find_hover_target(
        self,
        drag: StackCandidate,
        candidates: Sequence[StackCandidate],
        *,
        gap_min: float = HOVER_GAP_MIN,
        gap_max: float = HOVER_GAP_MAX,
    ) -> tuple[str, str] | None:
        if drag.interaction_state != INTERACTION_DRAG:
            return None
        if self.is_stacked(drag.sprite_id):
            return None
        best_key: tuple[float, float, int, str] | None = None
        best: tuple[str, str] | None = None
        drag_cx = drag.rect.center_x
        drag_bottom = drag.rect.bottom

        for candidate in candidates:
            if candidate.sprite_id == drag.sprite_id:
                continue
            if candidate.interaction_state not in (INTERACTION_NORMAL, INTERACTION_THROWN):
                continue
            if self.is_stacked(candidate.sprite_id):
                continue
            target_cx = candidate.rect.center_x
            target_top = candidate.rect.top
            if not _hover_geometry_ok(
                drag.rect,
                target_cx,
                target_top,
                candidate.rect.w,
                gap_min=gap_min,
                gap_max=gap_max,
            ):
                continue
            dx = abs(drag_cx - target_cx)
            gap = target_top - drag_bottom
            key = (dx, abs(gap), 1, candidate.sprite_id)
            if best_key is None or key < best_key:
                best_key = key
                best = ("sprite", candidate.sprite_id)

        for tower in self._towers.values():
            if not tower.members:
                continue
            if tower.collapsing_timer > 0.0 or tower.tired_timer > 0.0:
                continue
            if any(member.fall_offset_y > 1e-9 for member in tower.members):
                continue
            target_cx, target_top, target_w, _, _ = _tower_top_info(tower)
            if not _hover_geometry_ok(
                drag.rect,
                target_cx,
                target_top,
                target_w,
                gap_min=gap_min,
                gap_max=gap_max,
            ):
                continue
            dx = abs(drag_cx - target_cx)
            gap = target_top - drag_bottom
            key = (dx, abs(gap), 0, tower.tower_id)
            if best_key is None or key < best_key:
                best_key = key
                best = ("tower", tower.tower_id)
        return best

    def try_catch_falling(
        self,
        falling: StackCandidate,
        vx: float,
        vy: float,
        candidates: Sequence[StackCandidate],
        *,
        now: float,
    ) -> list[StackEvent]:
        """自由落体落到另一只宠或塔顶背上时平滑接管建塔/叠顶。"""
        if falling.interaction_state != INTERACTION_THROWN:
            return []
        if self.is_stacked(falling.sprite_id):
            return []
        if not (math.isfinite(vx) and math.isfinite(vy)):
            return []
        if vy <= 0.0 or abs(vx) >= FALLING_CATCH_MAX_VX:
            return []
        if float(now) < self._scatter_cooldown_until.get(falling.sprite_id, 0.0):
            return []
        probe = StackCandidate(
            sprite_id=falling.sprite_id,
            character_id=falling.character_id,
            scale=falling.scale,
            stack_mass=falling.stack_mass,
            rect=falling.rect,
            interaction_state=INTERACTION_DRAG,
        )
        if self.find_hover_target(
            probe,
            candidates,
            gap_min=FALLING_CATCH_GAP_MIN,
            gap_max=FALLING_CATCH_GAP_MAX,
        ) is None:
            return []
        return self.try_stack_drop(probe, 0.0, 0.0, candidates, now=float(now))

    def try_stack_drop(
        self,
        drag: StackCandidate,
        release_vx: float,
        release_vy: float,
        candidates: Sequence[StackCandidate],
        *,
        now: float,
    ) -> list[StackEvent]:
        if drag.interaction_state != INTERACTION_DRAG:
            return []
        speed = math.hypot(float(release_vx), float(release_vy))
        if not math.isfinite(speed) or speed >= HOVER_MAX_RELEASE_SPEED:
            return []
        if self.is_stacked(drag.sprite_id):
            return []
        target = self.find_hover_target(drag, candidates)
        if target is None:
            return []
        target_kind, target_id = target
        events: list[StackEvent] = []

        if target_kind == "sprite":
            base_candidate = next(
                (c for c in candidates if c.sprite_id == target_id),
                None,
            )
            if base_candidate is None:
                return []
            tower_id = self._new_tower_id()
            tower = PetTower(
                tower_id=tower_id,
                base_x=base_candidate.rect.center_x,
                base_bottom_y=base_candidate.rect.bottom,
                members=[],
                formed_at=float(now),
                last_fatigue_roll_at=float(now),
                bounds_top=self.bounds_top,
            )
            base_member = StackMember(
                sprite_id=base_candidate.sprite_id,
                character_id=base_candidate.character_id,
                scale=float(base_candidate.scale),
                stack_mass=float(base_candidate.stack_mass),
                stack_w=float(base_candidate.rect.w),
                stack_h=float(base_candidate.rect.h),
                rel_dx=0.0,
                state="lie_down",
                anim_timer=LIE_DOWN_DURATION,
            )
            gap = base_candidate.rect.top - drag.rect.bottom
            drop_member = StackMember(
                sprite_id=drag.sprite_id,
                character_id=drag.character_id,
                scale=float(drag.scale),
                stack_mass=float(drag.stack_mass),
                stack_w=float(drag.rect.w),
                stack_h=float(drag.rect.h),
                rel_dx=drag.rect.center_x - base_candidate.rect.center_x,
                state="top",
                fall_offset_y=max(0.0, float(gap)),
                fall_vy=0.0,
                anim_timer=0.0,
            )
            tower.members = [base_member, drop_member]
            self._towers[tower_id] = tower
            self._member_tower[base_member.sprite_id] = tower_id
            self._member_tower[drop_member.sprite_id] = tower_id
            self._deform[(tower_id, base_member.sprite_id)] = "lie_down"
            self._pending_drops.add(drop_member.sprite_id)
            pair_ids = (base_member.sprite_id, drop_member.sprite_id)
            events.append(
                StackEvent(
                    kind="base_brake",
                    tower_id=tower_id,
                    sprite_id=base_member.sprite_id,
                    member_ids=pair_ids,
                    phrase_kind="base_hit",
                    anim="stack_lie_down",
                    reason="drop",
                )
            )
            events.append(
                StackEvent(
                    kind="stacked",
                    tower_id=tower_id,
                    sprite_id=drop_member.sprite_id,
                    member_ids=pair_ids,
                    anim="stack_top",
                    reason="drop",
                )
            )
        else:
            tower = self._towers.get(target_id)
            if tower is None or not tower.members:
                return []
            if (
                tower.collapsing_timer > 0.0
                or tower.tired_timer > 0.0
                or any(member.fall_offset_y > 1e-9 for member in tower.members)
            ):
                return []
            top_cx, target_top, _, total_h, prefix_top = _tower_top_info(tower)
            gap = target_top - drag.rect.bottom
            if len(tower.members) >= 1:
                desired_offset = (
                    drag.rect.center_x
                    - math.sin(tower.theta) * total_h
                    - tower.base_x
                )
                rel_dx = desired_offset - prefix_top
            else:
                rel_dx = drag.rect.center_x - top_cx
            drop_member = StackMember(
                sprite_id=drag.sprite_id,
                character_id=drag.character_id,
                scale=float(drag.scale),
                stack_mass=float(drag.stack_mass),
                stack_w=float(drag.rect.w),
                stack_h=float(drag.rect.h),
                rel_dx=rel_dx,
                state="top",
                fall_offset_y=max(0.0, float(gap)),
                fall_vy=0.0,
                anim_timer=0.0,
            )
            tower.members.append(drop_member)
            self._member_tower[drop_member.sprite_id] = tower.tower_id
            self._pending_drops.add(drop_member.sprite_id)
            events.append(
                StackEvent(
                    kind="stacked",
                    tower_id=tower.tower_id,
                    sprite_id=drop_member.sprite_id,
                    member_ids=tuple(m.sprite_id for m in tower.members),
                    anim="stack_top",
                    reason="drop",
                )
            )

        # 每次新增层立即检查屏幕顶沿（落宠尚未落定也按当前悬空高度算）。
        _, top_y, _, _, _ = _tower_top_info(tower)
        if top_y < self.bounds_top:
            events.extend(self._trigger_collapse(tower, reason="ceiling"))
            return events

        drop_member = tower.members[-1]
        if drop_member.fall_offset_y <= 1e-9:
            drop_member.fall_offset_y = 0.0
            events.extend(
                self._settle_landing(
                    tower,
                    len(tower.members) - 1,
                    0.0,
                )
            )
        else:
            self._sync_member_states(tower)
        return events

    # ---- 自由落体与落地 ----
    def _advance_freefall(
        self,
        tower: PetTower,
        dt: float,
    ) -> list[StackEvent]:
        events: list[StackEvent] = []
        members = tower.members
        index = 0
        while index < len(members):
            member = members[index]
            if member.fall_offset_y <= 0.0 and member.fall_vy <= 0.0:
                member.fall_offset_y = 0.0
                member.fall_vy = 0.0
                index += 1
                continue
            end = index
            while end < len(members) and (
                members[end].fall_offset_y > 0.0
                or members[end].fall_vy > 0.0
            ):
                end += 1
            group = members[index:end]
            leader = group[0]
            height = max(0.0, float(leader.fall_offset_y))
            speed = max(0.0, float(leader.fall_vy))
            new_offset = (
                height
                - speed * dt
                - 0.5 * GRAVITY * dt * dt
            )
            new_speed = speed + GRAVITY * dt
            if new_offset <= 0.0:
                impact_speed = math.sqrt(
                    max(0.0, speed * speed + 2.0 * GRAVITY * height)
                )
                for item in group:
                    item.fall_offset_y = 0.0
                    item.fall_vy = 0.0
                events.extend(
                    self._settle_landing(tower, index, impact_speed)
                )
                if (
                    self._towers.get(tower.tower_id) is not tower
                    or tower.collapsing_timer > 0.0
                ):
                    return events
                members = tower.members
                index = end
            else:
                for item in group:
                    item.fall_offset_y = new_offset
                    item.fall_vy = new_speed
                index = end
        return events

    def _settle_landing(
        self,
        tower: PetTower,
        index_land: int,
        impact_speed: float,
    ) -> list[StackEvent]:
        tower_id = tower.tower_id
        member = tower.members[index_land]
        is_drop = member.sprite_id in self._pending_drops
        if is_drop:
            self._pending_drops.discard(member.sprite_id)
        reason = "drop" if is_drop else "pull_out_fall"

        if len(tower.members) == 1:
            member.fall_offset_y = 0.0
            member.fall_vy = 0.0
            member.anim_timer = 0.0
            member.state = "lie"
            events = [
                StackEvent(
                    kind="landed",
                    tower_id=tower_id,
                    sprite_id=member.sprite_id,
                    member_ids=(member.sprite_id,),
                    phrase_kind="landed" if is_drop else None,
                    anim="stack_squish",
                    reason=reason,
                )
            ]
            self._remove_tower(tower_id)
            events.append(
                StackEvent(
                    kind="disband",
                    tower_id=tower_id,
                    sprite_id=member.sprite_id,
                    member_ids=(member.sprite_id,),
                    reason="pull_out_fall",
                )
            )
            return events

        support_idx = index_land - 1 if index_land > 0 else index_land
        support = tower.members[support_idx]
        self._set_deform(tower, support, "squish", SQUISH_DURATION)

        eta, _, signed_offset, _ = _tower_metrics(tower)
        if abs(signed_offset) > 1e-9:
            direction = 1.0 if signed_offset > 0.0 else -1.0
        elif abs(member.rel_dx) > 1e-9:
            direction = 1.0 if member.rel_dx > 0.0 else -1.0
        elif abs(tower.theta) > 1e-9:
            direction = 1.0 if tower.theta > 0.0 else -1.0
        elif abs(tower.omega) > 1e-9:
            direction = 1.0 if tower.omega > 0.0 else -1.0
        else:
            direction = 1.0

        speed = max(0.0, float(impact_speed))
        if is_drop:
            impulse = (
                DROP_MIN_SETTLE_IMPULSE
                + DROP_IMPACT_OMEGA_PER_SPEED
                * speed
                * (DROP_IMPACT_BASE_FACTOR + DROP_IMPACT_ETA_FACTOR * eta)
            )
        else:
            impulse = max(
                PULL_MIN_SETTLE_IMPULSE,
                PULL_IMPACT_OMEGA_PER_SPEED
                * speed
                * (PULL_IMPACT_BASE_FACTOR + PULL_IMPACT_ETA_FACTOR * eta),
            )
        tower.omega += direction * impulse

        events = [
            StackEvent(
                kind="landed",
                tower_id=tower_id,
                sprite_id=member.sprite_id,
                member_ids=tuple(m.sprite_id for m in tower.members),
                phrase_kind="landed" if is_drop else None,
                anim="stack_squish",
                reason=reason,
            )
        ]
        events.extend(self._evaluate_instability(tower))
        if tower.collapsing_timer <= 0.0:
            self._sync_member_states(tower)
        return events

    # ---- 移除 / 抽积木 ----
    def _detach_member(
        self,
        tower: PetTower,
        index: int,
        *,
        disband_reason: str,
    ) -> list[StackEvent]:
        events: list[StackEvent] = []
        tower_id = tower.tower_id
        old_members = list(tower.members)
        n = len(old_members)
        removed = old_members[index]
        self._member_tower.pop(removed.sprite_id, None)
        self._pending_drops.discard(removed.sprite_id)
        self._deform.pop((tower_id, removed.sprite_id), None)
        removed.fall_offset_y = 0.0
        removed.fall_vy = 0.0
        removed.anim_timer = 0.0
        tower.tired_timer = 0.0

        if n - 1 == 0:
            tower.members = []
            self._remove_tower(tower_id)
            return events

        prefix = [0.0] * n
        for i in range(1, n):
            prefix[i] = prefix[i - 1] + float(old_members[i].rel_dx)

        if index == n - 1:
            remaining = old_members[:-1]
            tower.members = remaining
            if len(remaining) == 1:
                only = remaining[0]
                only.state = "lie"
                only.fall_offset_y = 0.0
                only.fall_vy = 0.0
                only.anim_timer = 0.0
                self._remove_tower(tower_id)
                events.append(
                    StackEvent(
                        kind="disband",
                        tower_id=tower_id,
                        sprite_id=only.sprite_id,
                        member_ids=(only.sprite_id,),
                        reason=disband_reason,
                    )
                )
            else:
                _, _, signed_offset, _ = _tower_metrics(tower)
                if abs(tower.theta) > 1e-9:
                    direction = -1.0 if tower.theta > 0.0 else 1.0
                elif abs(tower.omega) > 1e-9:
                    direction = -1.0 if tower.omega > 0.0 else 1.0
                elif abs(signed_offset) > 1e-9:
                    direction = 1.0 if signed_offset > 0.0 else -1.0
                else:
                    direction = 1.0
                tower.omega += direction * TOP_PULL_REBOUND_OMEGA
                self._sync_member_states(tower)
            return events

        upper_first = old_members[index + 1]
        old_base_x = tower.base_x
        new_members = old_members[:index] + old_members[index + 1:]
        tower.members = new_members
        if index == 0:
            tower.base_x = old_base_x + prefix[1]
            upper_first.rel_dx = 0.0
        else:
            new_lower_x = old_base_x + prefix[index - 1]
            upper_first_world_x = old_base_x + prefix[index + 1]
            upper_first.rel_dx = upper_first_world_x - new_lower_x

        drop_height = float(removed.stack_h)
        for member in new_members[index:]:
            member.fall_offset_y = drop_height
            member.fall_vy = 0.0
            member.anim_timer = 0.0
            self._deform.pop((tower_id, member.sprite_id), None)
        self._sync_member_states(tower)
        return events

    def pull_out(self, sprite_id: str, *, now: float) -> list[StackEvent]:
        del now  # 由调用方时钟驱动；抽离本身按当前几何立即结算。
        tower = self.tower_of(sprite_id)
        if tower is None:
            return []
        index = next(
            i for i, member in enumerate(tower.members)
            if member.sprite_id == sprite_id
        )
        events = [
            StackEvent(
                kind="pull_out",
                tower_id=tower.tower_id,
                sprite_id=sprite_id,
                member_ids=tuple(
                    m.sprite_id for i, m in enumerate(tower.members)
                    if i != index
                ),
                phrase_kind="pull_out",
                reason="top" if index == len(tower.members) - 1 else (
                    "base" if index == 0 else "middle"
                ),
            )
        ]
        events.extend(
            self._detach_member(tower, index, disband_reason="top_pull")
        )
        return events

    def forget(self, sprite_id: str, *, now: float) -> list[StackEvent]:
        del now
        tower = self.tower_of(sprite_id)
        if tower is None:
            return []
        tower_id = tower.tower_id
        index = next(
            i for i, member in enumerate(tower.members)
            if member.sprite_id == sprite_id
        )
        events = [
            StackEvent(
                kind="forget",
                tower_id=tower_id,
                sprite_id=sprite_id,
                member_ids=tuple(
                    m.sprite_id for i, m in enumerate(tower.members)
                    if i != index
                ),
                reason="forget",
            )
        ]
        if tower.collapsing_timer > 0.0:
            removed = tower.members.pop(index)
            self._member_tower.pop(sprite_id, None)
            self._pending_drops.discard(sprite_id)
            self._deform.pop((tower_id, sprite_id), None)
            removed.fall_offset_y = 0.0
            removed.fall_vy = 0.0
            removed.anim_timer = 0.0
            if not tower.members:
                self._remove_tower(tower_id)
            else:
                self._sync_member_states(tower)
            return events
        events.extend(
            self._detach_member(tower, index, disband_reason="forget")
        )
        return events

    def disband_tower(
        self,
        tower_id: str,
        *,
        reason: str = "manual",
    ) -> list[StackEvent]:
        tower = self._towers.get(tower_id)
        if tower is None:
            return []
        member_ids = tuple(m.sprite_id for m in tower.members)
        for member in tower.members:
            member.state = "lie"
            member.fall_offset_y = 0.0
            member.fall_vy = 0.0
            member.anim_timer = 0.0
        event = StackEvent(
            kind="disband",
            tower_id=tower_id,
            sprite_id=member_ids[0] if member_ids else None,
            member_ids=member_ids,
            reason=reason,
        )
        self._remove_tower(tower_id)
        return [event]

    # ---- 轻戳 / 轻撞 ----
    def poke(
        self,
        sprite_id: str,
        *,
        impulse: float | None = None,
    ) -> list[StackEvent]:
        tower = self.tower_of(sprite_id)
        if tower is None or tower.collapsing_timer > 0.0:
            return []
        if impulse is None:
            if abs(tower.omega) > 1e-9:
                direction = 1.0 if tower.omega > 0.0 else -1.0
            elif abs(tower.theta) > 1e-9:
                direction = 1.0 if tower.theta > 0.0 else -1.0
            else:
                _, _, signed_offset, _ = _tower_metrics(tower)
                if abs(signed_offset) > 1e-9:
                    direction = 1.0 if signed_offset > 0.0 else -1.0
                else:
                    direction = 1.0
            applied = abs(DEFAULT_POKE_IMPULSE) * direction
        else:
            applied = float(impulse)
        tower.omega += applied
        return [
            StackEvent(
                kind="poke",
                tower_id=tower.tower_id,
                sprite_id=sprite_id,
                member_ids=tuple(m.sprite_id for m in tower.members),
                phrase_kind="poke",
                anim="stack_wobble",
                reason="poke",
            )
        ]

    def nudge_tower(
        self,
        tower_id: str,
        impulse_omega: float,
    ) -> list[StackEvent]:
        tower = self._towers.get(tower_id)
        if (
            tower is None
            or tower.collapsing_timer > 0.0
            or tower.tired_timer > 0.0
        ):
            return []
        tower.omega += float(impulse_omega)
        return [
            StackEvent(
                kind="nudge",
                tower_id=tower_id,
                sprite_id=tower.members[0].sprite_id if tower.members else None,
                member_ids=tuple(m.sprite_id for m in tower.members),
                anim="stack_wobble",
                reason="wander_bump",
            )
        ]

    # ---- 角动力学 / 预警 / 塌方 ----
    def _advance_angular(
        self,
        tower: PetTower,
        dt: float,
        *,
        allow_instability: bool,
    ) -> list[StackEvent]:
        events: list[StackEvent] = []
        if len(tower.members) < 2 or dt <= 0.0:
            return events
        steps = max(1, int(math.ceil(dt / MAX_DYNAMICS_SUBSTEP)))
        step_dt = dt / steps
        for _ in range(steps):
            eta, _, signed_offset, r0 = _tower_metrics(tower)
            n = len(tower.members)
            if abs(signed_offset) > 1e-9:
                sign = 1.0 if signed_offset > 0.0 else -1.0
            else:
                sign = 0.0
            theta_eq = sign * min(
                THETA_MAX,
                C_THETA * eta * (1.0 + 0.12 * max(0, n - 2)),
            )
            if abs(theta_eq) < ANGULAR_REST_THETA:
                theta_eq = 0.0
            stiffness = STIFFNESS_BASE / (
                (1.0 + STIFFNESS_MASS_PENALTY * r0)
                * (1.0 + STIFFNESS_HEIGHT_PENALTY * max(0, n - 2))
            )
            damping = DAMPING_RATIO * 2.0 * math.sqrt(stiffness)
            tower.omega += (
                stiffness * (theta_eq - tower.theta)
                - damping * tower.omega
            ) * step_dt
            tower.theta += tower.omega * step_dt
            if (
                abs(tower.theta - theta_eq) < ANGULAR_REST_THETA
                and abs(tower.omega) < ANGULAR_REST_OMEGA
            ):
                tower.theta = theta_eq
                tower.omega = 0.0
            if allow_instability:
                events.extend(self._evaluate_instability(tower))
                if (
                    tower.collapsing_timer > 0.0
                    or self._towers.get(tower.tower_id) is not tower
                ):
                    break
        return events

    def _evaluate_instability(self, tower: PetTower) -> list[StackEvent]:
        if tower.collapsing_timer > 0.0 or len(tower.members) < 2:
            return []
        eta, first_unstable, _, _ = _tower_metrics(tower)
        if abs(tower.theta) >= THETA_CRIT or eta >= ETA_CRIT:
            if first_unstable is not None:
                tower.collapse_start_idx = first_unstable
            return self._trigger_collapse(tower, reason="instability")

        events: list[StackEvent] = []
        warning = abs(tower.theta) >= THETA_WARN or eta >= ETA_WARN
        if warning:
            if not tower.wobble_warned:
                tower.wobble_warned = True
                top = tower.members[-1]
                events.append(
                    StackEvent(
                        kind="wobble",
                        tower_id=tower.tower_id,
                        sprite_id=top.sprite_id,
                        member_ids=tuple(m.sprite_id for m in tower.members),
                        phrase_kind="wobble",
                        anim="stack_wobble",
                        reason=(
                            "eccentricity"
                            if eta >= ETA_WARN
                            and abs(tower.theta) < THETA_WARN
                            else "tilt"
                        ),
                    )
                )
        elif (
            abs(tower.theta) < THETA_WARN * 0.8
            and eta < ETA_WARN * 0.85
        ):
            tower.wobble_warned = False
        return events

    def _trigger_collapse(
        self,
        tower: PetTower,
        *,
        reason: str,
    ) -> list[StackEvent]:
        if tower.collapsing_timer > 0.0:
            return []
        tower_id = tower.tower_id
        tower.collapsing_timer = COLLAPSE_DURATION
        tower.tired_timer = 0.0
        tower.wobble_warned = False
        self._collapse_reasons[tower_id] = reason
        velocities: dict[str, tuple[float, float]] = {}
        if reason == "ceiling" and tower.members:
            top = tower.members[-1]
            _, _, signed_offset, _ = _tower_metrics(tower)
            if abs(tower.theta) > 1e-9:
                direction = 1.0 if tower.theta > 0.0 else -1.0
            elif abs(signed_offset) > 1e-9:
                direction = 1.0 if signed_offset > 0.0 else -1.0
            elif abs(top.rel_dx) > 1e-9:
                direction = 1.0 if top.rel_dx > 0.0 else -1.0
            elif abs(tower.omega) > 1e-9:
                direction = 1.0 if tower.omega > 0.0 else -1.0
            else:
                direction = 1.0
            velocities[top.sprite_id] = (
                direction * CEILING_SIDE_SPEED,
                CEILING_BOUNCE_SPEED,
            )
            self._ceiling_velocities[tower_id] = dict(velocities)
        else:
            self._ceiling_velocities.pop(tower_id, None)
        self._sync_member_states(tower)
        base_id = tower.members[0].sprite_id if tower.members else None
        return [
            StackEvent(
                kind="collapse",
                tower_id=tower_id,
                sprite_id=base_id,
                member_ids=tuple(m.sprite_id for m in tower.members),
                phrase_kind="collapse",
                anim="stack_collapse",
                velocities=velocities,
                reason=reason,
            )
        ]

    def _finish_collapse(self, tower: PetTower) -> list[StackEvent]:
        tower_id = tower.tower_id
        reason = self._collapse_reasons.get(tower_id, "instability")
        stored = self._ceiling_velocities.get(tower_id, {})
        members = tower.members
        n = len(members)
        if tower.theta > 0.0:
            direction = 1.0
        elif tower.theta < 0.0:
            direction = -1.0
        else:
            direction = 1.0 if tower.omega >= 0.0 else -1.0
        omega_boost = min(180.0, abs(tower.omega) * 40.0)
        velocities: dict[str, tuple[float, float]] = {}
        for index, member in enumerate(members):
            if member.sprite_id in stored:
                velocities[member.sprite_id] = stored[member.sprite_id]
                continue
            frac = (index + 1) / max(1, n)
            velocities[member.sprite_id] = (
                direction * (110.0 + 150.0 * frac + omega_boost),
                -(130.0 + 170.0 * frac),
            )
        event = StackEvent(
            kind="scatter",
            tower_id=tower_id,
            member_ids=tuple(m.sprite_id for m in members),
            anim="stack_scatter",
            velocities=velocities,
            reason=reason,
        )
        self._remove_tower(tower_id)
        return [event]

    def _finish_tired(self, tower: PetTower) -> list[StackEvent]:
        tower_id = tower.tower_id
        members = tower.members
        n = len(members)
        if tower.theta >= 0.0:
            direction = 1.0
        else:
            direction = -1.0
        velocities: dict[str, tuple[float, float]] = {}
        for index, member in enumerate(members):
            frac = (index + 1) / max(1, n)
            velocities[member.sprite_id] = (
                direction * (18.0 + 28.0 * frac),
                50.0 + 35.0 * frac,
            )
        event = StackEvent(
            kind="scatter",
            tower_id=tower_id,
            member_ids=tuple(m.sprite_id for m in members),
            anim="stack_scatter",
            velocities=velocities,
            reason="tired_leave",
        )
        self._remove_tower(tower_id)
        return [event]

    # ---- 疲劳 ----
    def _maybe_roll_fatigue(
        self,
        tower: PetTower,
        now: float,
    ) -> list[StackEvent]:
        if len(tower.members) < 2:
            return []
        if tower.collapsing_timer > 0.0 or tower.tired_timer > 0.0:
            return []
        if any(member.fall_offset_y > 1e-9 for member in tower.members):
            return []
        if (
            float(now) - float(tower.formed_at) - FATIGUE_GRACE_SEC
            < FATIGUE_ROLL_INTERVAL_SEC - 1e-9
        ):
            return []
        if (
            float(now) - float(tower.last_fatigue_roll_at)
            < FATIGUE_ROLL_INTERVAL_SEC - 1e-9
        ):
            return []
        tower.last_fatigue_roll_at = float(now)
        probability = fatigue_probability(tower, now)
        if float(self.rng.random()) >= probability:
            return []
        tower.tired_timer = TIRED_LEAVE_DURATION
        direction = 1.0 if tower.theta >= 0.0 else -1.0
        tower.omega += direction * TIRED_WOBBLE_IMPULSE
        self._sync_member_states(tower)
        base = tower.members[0]
        return [
            StackEvent(
                kind="tired_leave",
                tower_id=tower.tower_id,
                sprite_id=base.sprite_id,
                member_ids=tuple(m.sprite_id for m in tower.members),
                phrase_kind="tired_leave",
                anim="stack_wobble",
                reason="fatigue",
            )
        ]

    # ---- 每帧推进 ----
    def tick(self, dt: float, *, now: float) -> list[StackEvent]:
        if not math.isfinite(float(dt)) or dt <= 0.0:
            return []
        events: list[StackEvent] = []
        for tower in list(self._towers.values()):
            if self._towers.get(tower.tower_id) is not tower:
                continue

            if tower.collapsing_timer > 0.0:
                tower.collapsing_timer -= dt
                if tower.collapsing_timer <= 1e-9:
                    tower.collapsing_timer = 0.0
                    events.extend(self._finish_collapse(tower))
                continue

            fell_events = self._advance_freefall(tower, dt)
            events.extend(fell_events)
            if self._towers.get(tower.tower_id) is not tower:
                continue
            if tower.collapsing_timer > 0.0:
                continue

            landed_this_tick = any(
                event.kind == "landed" for event in fell_events
            )
            if tower.tired_timer > 0.0:
                self._tick_deform_timers(tower, dt)
                events.extend(
                    self._advance_angular(
                        tower,
                        dt,
                        allow_instability=False,
                    )
                )
                if self._towers.get(tower.tower_id) is not tower:
                    continue
                tower.tired_timer -= dt
                if tower.tired_timer <= 1e-9:
                    tower.tired_timer = 0.0
                    events.extend(self._finish_tired(tower))
                else:
                    self._sync_member_states(tower)
                continue

            has_falling = any(
                member.fall_offset_y > 1e-9 for member in tower.members
            )
            if (
                not has_falling
                and not landed_this_tick
                and len(tower.members) >= 2
            ):
                events.extend(
                    self._advance_angular(
                        tower,
                        dt,
                        allow_instability=True,
                    )
                )
                if self._towers.get(tower.tower_id) is not tower:
                    continue
                if tower.collapsing_timer > 0.0:
                    continue

            if landed_this_tick:
                self._sync_member_states(tower)
                continue
            if has_falling:
                self._tick_deform_timers(tower, dt)
                self._sync_member_states(tower)
                continue

            events.extend(self._maybe_roll_fatigue(tower, now))
            if self._towers.get(tower.tower_id) is not tower:
                continue
            if tower.tired_timer > 0.0:
                self._sync_member_states(tower)
                continue

            self._tick_deform_timers(tower, dt)
            self._sync_member_states(tower)
        if events:
            until = float(now) + SCATTER_CATCH_COOLDOWN
            for ev in events:
                if ev.kind == "scatter":
                    for mid in ev.member_ids:
                        self._scatter_cooldown_until[mid] = until
        return events
