"""多宠靠近互聊、聚众神秘仪式、追鼠标与速度分级碰撞互动的纯逻辑规划（零 Qt）。"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Mapping, Sequence

from .geometry import Rect

CHAT_GAP_PX = 28.0
DEFAULT_PROXIMITY_MIN_PX = 240.0
RITUAL_MARGIN_PX = 16.0

# 偶尔追逐鼠标默认值
CURSOR_CHASE_SPREAD_PX = 42.0
CURSOR_CHASE_DURATION_MIN_S = 3.5
CURSOR_CHASE_DURATION_MAX_S = 6.0
CURSOR_CHASE_TICK_MS = 260
CURSOR_CHASE_ARRIVE_TOL_PX = 18.0

# 碰撞速度分级贴贴 / 斗嘴默认值（impact_j 与 PairImpulse.j 同量纲，px/s 冲量）
COLLISION_BICKER_LOW_J = 120.0
COLLISION_BICKER_HIGH_J = 1200.0
COLLISION_BICKER_LOW_PROB = 0.15
COLLISION_BICKER_HIGH_PROB = 0.85
COLLISION_BICKER_CHASE_PROB = 1.0
COLLISION_SOCIAL_COOLDOWN_S = 2.5
COLLISION_SOCIAL_MIN_J = 25.0
COLLISION_REPLY_DELAY_MS = 900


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


@dataclass(frozen=True)
class ChaseTarget:
    slot: int
    target_body_x: float
    target_body_y: float
    final_facing: str


@dataclass(frozen=True)
class CollisionSocialReaction:
    mood: str  # "cuddle" | "bicker"
    pool: str  # "cuddle" | "bicker" | "cursor_chase"
    line_a: str
    line_b: str
    anim_a: str
    anim_b: str


_CUDDLE_EXCHANGES: tuple[tuple[str, str], ...] = (
    ("贴贴一下，把今天的坏心情都撞走～", "那我可要多贴一会儿，把好运都蹭给你。"),
    ("哎呀，不是故意撞上来的，就是想过来蹭蹭你。", "勉强信你一次……那就轻轻蹭一下哦。"),
    ("你身上暖乎乎的，靠着你歇一会儿可以吗？", "可以是可以，但只许安静地靠一会儿～"),
    ("嘿，撞个满怀正好，把今天的抱抱额度分你一半～", "才不缺抱抱呢……不过挤过来还挺暖和的。"),
    ("轻一点轻一点，我只是想贴贴充电五分钟！", "申请通过，顺便一起充个电……不许乱动，痒。"),
    ("刚才那一下撞得不疼吧？给你吹吹，呼——呼——", "没事啦，你这么小心我都不好意思生气了。"),
    ("撞到一起就是缘分，请你吃一口刚出炉的小饼干～", "算你有良心，收下了，分你一半当回礼。"),
    ("并排待一会儿吧，尾巴碰着尾巴就算贴贴成功啦。", "谁要碰尾巴呀……好吧，就碰一下下。"),
)

_BICKER_EXCHANGES: tuple[tuple[str, str], ...] = (
    ("哎呀！你走路不看路的吗，踩着我啦！", "明明是你在我的领地里横冲直撞，还怪我？"),
    ("让让让让，急着去干饭呢！", "干饭？你刚才那一下差点把我撞飞，赔零食！"),
    ("哇，你这撞击力道，是不是偷偷又长胖了一圈？", "是毛蓬松！你自己先稳住脚步再说话！"),
    ("喂喂，这是碰瓷吧，怎么直接朝我飞过来了！", "谁碰瓷了，明明是你挡在航线正中间！"),
    ("你这一撞，把我脑子里的摸鱼计划都撞散啦！", "哦？说来听听，我考虑要不要一起摸。"),
    ("咚！好痛……下次起飞前能不能先打个转向灯？", "你先别在桌面正中央发呆再说我！"),
    ("哈？哪来的陨石从旁边砸过来！", "谁是陨石啊，是你自己没躲开好不好！"),
    ("再撞一下我可要反击敲桌子了哦！", "来呀，看谁先把桌面敲出节奏来！"),
)

_CURSOR_CHASE_EXCHANGES: tuple[tuple[str, str], ...] = (
    ("让开让开，你挡住我追鼠标了！", "什么叫我挡路，是你在光标前面挤来挤去！"),
    ("那个光标是我先盯上的，别跟我抢！", "先到先得，谁手快光标归谁！"),
    ("喂！追鼠标怎么追着追着撞到我头上来了！", "光标拐弯太急，刹车失灵了啦！"),
    ("我们这样撞来撞去，追鼠标追成了斗鸡场！", "谁让你老往我这边靠，光标都跑远了！"),
    ("快让道，差一点就抓到那个小箭头了！", "明明是我离光标更近一步，别挤！"),
    ("别撞别撞，光标被你吓跑啦！", "分明是你脚步声太大把它吓飞的！"),
)

_COLLISION_EXCHANGE_POOLS: dict[str, tuple[tuple[str, str], ...]] = {
    "cuddle": _CUDDLE_EXCHANGES,
    "bicker": _BICKER_EXCHANGES,
    "cursor_chase": _CURSOR_CHASE_EXCHANGES,
}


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


# ---------------------------------------------------------------- 追鼠标纯几何规划


def cursor_chase_offsets(
    count: int,
    *,
    spread_px: float = CURSOR_CHASE_SPREAD_PX,
) -> list[float]:
    """多宠在光标左右轻微错开，两只刚好汇聚并自然互碰。"""
    n = int(count)
    if n <= 0:
        return []
    if n == 1:
        return [0.0]
    spread = max(0.0, float(spread_px))
    if n == 2:
        return [-spread, spread]
    span = spread * 2.0
    step = span / float(n - 1)
    return [-spread + step * i for i in range(n)]


def _point_in_bounds(x: float, y: float, bounds: Rect) -> bool:
    left, top, width, height = (float(v) for v in bounds)
    return left <= x <= left + width and top <= y <= top + height


def plan_cursor_chase(
    snapshots: Sequence[PetSnapshot],
    cursor_xy: tuple[float, float],
    *,
    spread_px: float = CURSOR_CHASE_SPREAD_PX,
    margin: float = 8.0,
) -> dict[int, ChaseTarget]:
    """为与光标同屏的空闲可移动桌宠规划追逐目标点（按 cx 排序避免路径交叉）。"""
    cx_target, cy_target = float(cursor_xy[0]), float(cursor_xy[1])
    candidates = [
        p
        for p in snapshots
        if p.eligible and p.can_move and _point_in_bounds(cx_target, cy_target, p.screen_bounds)
    ]
    if not candidates:
        return {}
    ordered = sorted(candidates, key=lambda p: (p.cx, int(p.slot)))
    offsets = cursor_chase_offsets(len(ordered), spread_px=spread_px)
    result: dict[int, ChaseTarget] = {}
    for pet, offset_x in zip(ordered, offsets):
        bw, bh = float(pet.body_rect[2]), float(pet.body_rect[3])
        raw_x = cx_target + offset_x - bw / 2.0
        raw_y = cy_target - bh / 2.0
        tx, ty = _clamp_body_point(raw_x, raw_y, bw, bh, pet.screen_bounds, margin=margin)
        final_cx = tx + bw / 2.0
        if abs(cx_target - final_cx) > 1.0:
            facing = "right" if cx_target >= final_cx else "left"
        else:
            facing = "right" if cx_target >= pet.cx else "left"
        result[int(pet.slot)] = ChaseTarget(
            slot=int(pet.slot),
            target_body_x=tx,
            target_body_y=ty,
            final_facing=facing,
        )
    return result


# ---------------------------------------------------------------- 速度分级碰撞贴贴 / 斗嘴


def _clamp_probability(value: float, default: float) -> float:
    try:
        prob = float(value)
    except (TypeError, ValueError):
        return max(0.0, min(1.0, float(default)))
    if not math.isfinite(prob):
        return max(0.0, min(1.0, float(default)))
    return max(0.0, min(1.0, prob))


def _normalize_collision_context(context: str) -> str:
    text = str(context or "normal").strip().lower()
    return "cursor_chase" if text == "cursor_chase" else "normal"


def bicker_probability(
    impact_j: float,
    *,
    context: str = "normal",
    low_prob: float = COLLISION_BICKER_LOW_PROB,
    high_prob: float = COLLISION_BICKER_HIGH_PROB,
    chase_prob: float = COLLISION_BICKER_CHASE_PROB,
) -> float:
    """按碰撞冲量/上下文返回出「斗嘴」的概率（其余概率走「贴贴」）。

    - ``context="cursor_chase"``：返回钳制后的 ``chase_prob``（默认 1.0）；
    - ``context="normal"``：``impact_j <= COLLISION_BICKER_LOW_J`` 返回 ``low_prob``，
      ``impact_j >= COLLISION_BICKER_HIGH_J`` 返回 ``high_prob``，中间线性平滑过渡。
    """
    if _normalize_collision_context(context) == "cursor_chase":
        return _clamp_probability(chase_prob, COLLISION_BICKER_CHASE_PROB)

    lo_p = _clamp_probability(low_prob, COLLISION_BICKER_LOW_PROB)
    hi_p = _clamp_probability(high_prob, COLLISION_BICKER_HIGH_PROB)
    try:
        speed = float(impact_j)
    except (TypeError, ValueError):
        return lo_p
    if not math.isfinite(speed) or speed <= COLLISION_BICKER_LOW_J:
        return lo_p
    if speed >= COLLISION_BICKER_HIGH_J:
        return hi_p
    span = COLLISION_BICKER_HIGH_J - COLLISION_BICKER_LOW_J
    ratio = (speed - COLLISION_BICKER_LOW_J) / span
    return lo_p + (hi_p - lo_p) * ratio


def choose_collision_mood(
    impact_j: float,
    *,
    context: str = "normal",
    low_prob: float = COLLISION_BICKER_LOW_PROB,
    high_prob: float = COLLISION_BICKER_HIGH_PROB,
    chase_prob: float = COLLISION_BICKER_CHASE_PROB,
    rng: random.Random | None = None,
) -> str:
    """抽一次碰撞语气：返回 ``"bicker"`` 或 ``"cuddle"``。

    概率为 0 或 1 时短路返回且不消耗随机数。
    """
    prob = bicker_probability(
        impact_j,
        context=context,
        low_prob=low_prob,
        high_prob=high_prob,
        chase_prob=chase_prob,
    )
    if prob <= 0.0:
        return "cuddle"
    if prob >= 1.0:
        return "bicker"
    draw = rng.random() if rng is not None else random.random()
    return "bicker" if draw < prob else "cuddle"


def pick_collision_reaction(
    impact_j: float,
    *,
    context: str = "normal",
    low_prob: float = COLLISION_BICKER_LOW_PROB,
    high_prob: float = COLLISION_BICKER_HIGH_PROB,
    chase_prob: float = COLLISION_BICKER_CHASE_PROB,
    recent_lines: Sequence[str] = (),
    rng: random.Random | None = None,
) -> CollisionSocialReaction:
    """根据碰撞冲量与上下文抽取双宠贴贴/斗嘴台词与语义动画标签。"""
    ctx = _normalize_collision_context(context)
    mood = choose_collision_mood(
        impact_j,
        context=ctx,
        low_prob=low_prob,
        high_prob=high_prob,
        chase_prob=chase_prob,
        rng=rng,
    )
    if ctx == "cursor_chase":
        pool_name = "cursor_chase" if mood == "bicker" else "cuddle"
    else:
        pool_name = mood

    pool = _COLLISION_EXCHANGE_POOLS[pool_name]
    recent_set = set(recent_lines)
    fresh = [pair for pair in pool if pair[0] not in recent_set]
    source = fresh or list(pool)
    chosen = rng.choice(source) if rng is not None else random.choice(source)
    if mood == "cuddle":
        anim_a, anim_b = "greet", "giggle"
    else:
        anim_a, anim_b = "slam", "chat"
    return CollisionSocialReaction(
        mood=mood,
        pool=pool_name,
        line_a=chosen[0],
        line_b=chosen[1],
        anim_a=anim_a,
        anim_b=anim_b,
    )
