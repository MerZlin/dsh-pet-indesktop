"""多宠靠近互聊与聚众神秘仪式的纯几何规划（零 Qt）。"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Mapping, Sequence

from .geometry import Rect

CHAT_GAP_PX = 28.0
DEFAULT_PROXIMITY_MIN_PX = 240.0
RITUAL_MARGIN_PX = 16.0


@dataclass(frozen=True)
class PetSnapshot:
    slot: int
    body_rect: Rect
    screen_bounds: Rect
    can_move: bool = True
    eligible: bool = True

    @property
    def cx(self) -> float:
        return self.body_rect[0] + self.body_rect[2] / 2.0

    @property
    def cy(self) -> float:
        return self.body_rect[1] + self.body_rect[3] / 2.0


@dataclass(frozen=True)
class ChatPlan:
    slot_a: int
    slot_b: int
    target_a: tuple[float, float]
    facing_a: str
    target_b: tuple[float, float]
    facing_b: str


@dataclass(frozen=True)
class RitualSlot:
    slot: int
    target_body_x: float
    target_body_y: float
    final_facing: str


def _rect_edge_distance(a: Rect, b: Rect) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    dx = max(0.0, max(bx - (ax + aw), ax - (bx + bw)))
    dy = max(0.0, max(by - (ay + ah), ay - (by + bh)))
    return math.hypot(dx, dy)


def find_chat_candidate(
    snapshots: Sequence[PetSnapshot],
    cooldowns: Mapping[int, float],
    now: float,
    *,
    proximity_px: float | None = None,
    rng: random.Random | None = None,
) -> tuple[int, int] | None:
    """寻找同屏且靠得较近的一对空闲桌宠。"""
    eligible = [
        item
        for item in snapshots
        if item.eligible and float(cooldowns.get(int(item.slot), 0.0)) <= float(now)
    ]
    if len(eligible) < 2:
        return None

    candidates: list[tuple[float, int, int]] = []
    for i, a in enumerate(eligible):
        for b in eligible[i + 1 :]:
            if a.screen_bounds != b.screen_bounds:
                continue
            avg_w = (a.body_rect[2] + b.body_rect[2]) / 2.0
            limit = (
                float(proximity_px)
                if proximity_px is not None
                else max(DEFAULT_PROXIMITY_MIN_PX, avg_w * 2.0)
            )
            dist = _rect_edge_distance(a.body_rect, b.body_rect)
            if dist <= limit:
                candidates.append((dist, int(a.slot), int(b.slot)))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    if len(candidates) == 1 or rng is None:
        return candidates[0][1], candidates[0][2]
    # 在最近的前 3 对里偏向更近的一对随机挑，既有自然感又避免远端配对。
    top = candidates[:3]
    weights = [1.0 / (1.0 + item[0] / 80.0) for item in top]
    picked = rng.choices(top, weights=weights, k=1)[0]
    return picked[1], picked[2]


def _clamp_body_point(x: float, y: float, bw: float, bh: float, bounds: Rect, margin: float = 8.0) -> tuple[float, float]:
    left, top, width, height = bounds
    lo_x = float(left) + margin
    hi_x = max(lo_x, float(left + width) - bw - margin)
    lo_y = float(top) + margin
    hi_y = max(lo_y, float(top + height) - bh - margin)
    return max(lo_x, min(hi_x, float(x))), max(lo_y, min(hi_y, float(y)))


def plan_chat_positions(
    a: PetSnapshot,
    b: PetSnapshot,
    *,
    gap_px: float = CHAT_GAP_PX,
) -> ChatPlan:
    """规划双宠面对面聊天站位：保持左右相对顺序不交叉，体框留安全间距防碰撞顶飞。"""
    bounds = a.screen_bounds
    swapped = a.cx > b.cx
    left_pet, right_pet = (b, a) if swapped else (a, b)
    lw, lh = float(left_pet.body_rect[2]), float(left_pet.body_rect[3])
    rw, rh = float(right_pet.body_rect[2]), float(right_pet.body_rect[3])
    gap = max(12.0, float(gap_px))

    if left_pet.can_move and right_pet.can_move:
        mid_x = (left_pet.cx + right_pet.cx) / 2.0
        mid_y = (left_pet.cy + right_pet.cy) / 2.0
        total_w = lw + gap + rw
        # 若中点太贴边导致放不下两只，先把中点往屏内收。
        min_mid_x = bounds[0] + 12.0 + total_w / 2.0
        max_mid_x = bounds[0] + bounds[2] - 12.0 - total_w / 2.0
        if max_mid_x >= min_mid_x:
            mid_x = max(min_mid_x, min(max_mid_x, mid_x))
        lx, ly = _clamp_body_point(mid_x - total_w / 2.0, mid_y - lh / 2.0, lw, lh, bounds)
        rx, ry = _clamp_body_point(lx + lw + gap, mid_y - rh / 2.0, rw, rh, bounds)
        # 若右边被墙挤回来，再把左边微调保证不重叠。
        if rx < lx + lw + gap * 0.5:
            lx, ly = _clamp_body_point(rx - gap - lw, ly, lw, lh, bounds)
    elif left_pet.can_move and not right_pet.can_move:
        rx, ry = float(right_pet.body_rect[0]), float(right_pet.body_rect[1])
        # 优先站在静止宠左侧，左侧不够放则绕到右侧。
        if rx - gap - lw >= bounds[0] + 8.0:
            lx, ly = _clamp_body_point(rx - gap - lw, ry + (rh - lh) / 2.0, lw, lh, bounds)
        else:
            lx, ly = _clamp_body_point(rx + rw + gap, ry + (rh - lh) / 2.0, lw, lh, bounds)
    elif not left_pet.can_move and right_pet.can_move:
        lx, ly = float(left_pet.body_rect[0]), float(left_pet.body_rect[1])
        if lx + lw + gap + rw <= bounds[0] + bounds[2] - 8.0:
            rx, ry = _clamp_body_point(lx + lw + gap, ly + (lh - rh) / 2.0, rw, rh, bounds)
        else:
            rx, ry = _clamp_body_point(lx - gap - rw, ly + (lh - rh) / 2.0, rw, rh, bounds)
    else:
        lx, ly = float(left_pet.body_rect[0]), float(left_pet.body_rect[1])
        rx, ry = float(right_pet.body_rect[0]), float(right_pet.body_rect[1])

    left_cx = lx + lw / 2.0
    right_cx = rx + rw / 2.0
    left_facing = "right" if left_cx <= right_cx else "left"
    right_facing = "left" if left_cx <= right_cx else "right"

    if swapped:
        return ChatPlan(
            slot_a=int(a.slot),
            slot_b=int(b.slot),
            target_a=(rx, ry),
            facing_a=right_facing,
            target_b=(lx, ly),
            facing_b=left_facing,
        )
    return ChatPlan(
        slot_a=int(a.slot),
        slot_b=int(b.slot),
        target_a=(lx, ly),
        facing_a=left_facing,
        target_b=(rx, ry),
        facing_b=right_facing,
    )


def plan_ritual_circle(
    snapshots: Sequence[PetSnapshot],
    screen_bounds: Rect,
    *,
    anchor_center: tuple[float, float] | None = None,
    margin: float = RITUAL_MARGIN_PX,
) -> dict[int, RitualSlot]:
    """为 2..N 只桌宠规划屏内圆环围圈站位，按极角排序保证零路径交叉且全员面朝圆心。"""
    items = list(snapshots)
    count = len(items)
    if count == 0:
        return {}
    left, top, width, height = (float(v) for v in screen_bounds)
    avg_bw = sum(float(p.body_rect[2]) for p in items) / count
    avg_bh = sum(float(p.body_rect[3]) for p in items) / count
    max_bw = max(float(p.body_rect[2]) for p in items)
    max_bh = max(float(p.body_rect[3]) for p in items)

    if count == 1:
        p = items[0]
        tx, ty = _clamp_body_point(
            p.body_rect[0], p.body_rect[1], p.body_rect[2], p.body_rect[3], screen_bounds, margin
        )
        return {int(p.slot): RitualSlot(int(p.slot), tx, ty, "left")}

    # 可用圆心范围先算最大允许半径
    avail_rx = max(20.0, (width - 2.0 * margin - max_bw) / 2.0)
    avail_ry = max(20.0, (height - 2.0 * margin - max_bh) / 2.0)

    if count == 2:
        rx = min(avail_rx, max(avg_bw * 0.72, 95.0))
        ry = 0.0
    else:
        sin_half = max(0.05, math.sin(math.pi / count))
        desired_rx = max(105.0, (avg_bw * 1.15) / (2.0 * sin_half))
        desired_ry = max(90.0, (avg_bh * 1.05) / (2.0 * sin_half))
        rx = min(avail_rx, desired_rx)
        ry = min(avail_ry, desired_ry)

    if anchor_center is not None:
        cx, cy = float(anchor_center[0]), float(anchor_center[1])
    else:
        cx = sum(p.cx for p in items) / count
        cy = sum(p.cy for p in items) / count

    min_cx = left + margin + max_bw / 2.0 + rx
    max_cx = left + width - margin - max_bw / 2.0 - rx
    min_cy = top + margin + max_bh / 2.0 + ry
    max_cy = top + height - margin - max_bh / 2.0 - ry
    cx = (left + width / 2.0) if max_cx < min_cx else max(min_cx, min(max_cx, cx))
    cy = (top + height / 2.0) if max_cy < min_cy else max(min_cy, min(max_cy, cy))

    if count == 2:
        ordered = sorted(items, key=lambda p: (p.cx, int(p.slot)))
        targets = [(cx - rx, cy), (cx + rx, cy)]
        result: dict[int, RitualSlot] = {}
        for idx, pet in enumerate(ordered):
            bw, bh = float(pet.body_rect[2]), float(pet.body_rect[3])
            tx, ty = _clamp_body_point(
                targets[idx][0] - bw / 2.0, targets[idx][1] - bh / 2.0, bw, bh, screen_bounds, margin
            )
            facing = "right" if idx == 0 else "left"
            result[int(pet.slot)] = RitualSlot(int(pet.slot), tx, ty, facing)
        return result

    # 按相对圆心的极角排序，映射到等间隔目标角，数学上保证不交叉。
    with_angles = sorted(
        items,
        key=lambda p: (math.atan2(p.cy - cy, p.cx - cx), int(p.slot)),
    )
    base_angle = math.atan2(with_angles[0].cy - cy, with_angles[0].cx - cx)
    step = (2.0 * math.pi) / count

    result = {}
    for idx, pet in enumerate(with_angles):
        angle = base_angle + idx * step
        pet_cx = cx + rx * math.cos(angle)
        pet_cy = cy + ry * math.sin(angle)
        bw, bh = float(pet.body_rect[2]), float(pet.body_rect[3])
        tx, ty = _clamp_body_point(
            pet_cx - bw / 2.0, pet_cy - bh / 2.0, bw, bh, screen_bounds, margin
        )
        final_cx = tx + bw / 2.0
        if abs(final_cx - cx) < 1.0:
            facing = "right" if idx % 2 == 0 else "left"
        else:
            facing = "right" if final_cx < cx else "left"
        result[int(pet.slot)] = RitualSlot(int(pet.slot), tx, ty, facing)
    return result
