"""多宠碰撞的纯几何/冲量求解（无 Qt）。

几何口径对齐全项目主分支 `pet/collision.py`：
- 碰撞体是**内切三圆链**（`circles_from_rect`），不是整框椭圆——椭圆在四角不判撞，
  看起来就是穿模；
- 位置分离按「0.5px slop + 每次最多修正 60% 重叠 + 单次 1..12px」，
  同一对连续 `FORCE_FULL_TICKS` 个 tick 仍重叠时强制完整分离（上限 4×12px）；
- 重合方向用对 (slot_a, slot_b) 的稳定哈希，禁止随机抖动。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Sequence, Set

RESTITUTION = 0.82
FRICTION = 0.08
IMPULSE_CAP = 9000.0
IMPULSE_MIN_APPROACH_SPEED = 80.0
HIT_FEEDBACK_MIN_SPEED = 300.0
HIT_MIN_DV = 300.0
CONTACT_DV_FLOOR = 50.0
DRAG_VELOCITY_CAP = 3000.0
SEPARATION_DEBOUNCE_SECS = 0.24
MAX_SEPARATION_ITERATIONS = 4

WALK_PUSH_MIN_FACTOR = 0.25
WALK_PUSH_MAX_FACTOR = 0.65

OVERLAP_RATIO = 0.6
MIN_SEPARATION = 1.0
MAX_SEPARATION = 12.0
SLOP = 0.5
FORCE_FULL_TICKS = 3
FORCE_FULL_FACTOR = 4.0

BASE_MASS_SCALE = 0.72
MIN_DEPTH = 1e-6

Circle = tuple[float, float, float]


def circles_from_rect(rect: tuple[float, float, float, float]) -> tuple[Circle, ...]:
    """可见内容矩形的内切三圆（沿长边排），同主分支 ``circles_from_rect``。"""
    left, top, width, height = (float(value) for value in rect)
    width = max(0.0, width)
    height = max(0.0, height)
    radius = min(width, height) / 2.0
    if radius <= 0.0:
        return ()
    cx = left + width / 2.0
    cy = top + height / 2.0
    if width >= height:
        return (
            (left + radius, cy, radius),
            (cx, cy, radius),
            (left + width - radius, cy, radius),
        )
    return (
        (cx, top + radius, radius),
        (cx, cy, radius),
        (cx, top + height - radius, radius),
    )


def stable_tie_break(slot_a: int, slot_b: int) -> tuple[float, float]:
    """完全同心时的稳定分离方向（同一对宠物永远同一个方向）。"""
    low, high = sorted((int(slot_a), int(slot_b)))
    angle = math.radians((low * 37 + high * 61) % 360)
    return math.cos(angle), math.sin(angle)


#: 轴对齐粗筛的容差：内切圆链只可能在矩形内/相切处相交，留 1px 抵消浮点与 SLOP。
MAY_TOUCH_MARGIN = 1.0


def rects_may_touch(
    rect_a: tuple[float, float, float, float],
    rect_b: tuple[float, float, float, float],
    *,
    margin: float = MAY_TOUCH_MARGIN,
) -> bool:
    """两矩形是否可能接触（**必要**条件，不是判定结果）。

    碰撞几何是矩形**内切**的三圆链（:func:`circles_from_rect`），圆只会在矩形内部或
    相切处相交，所以「矩形分离」⇒「圆链不可能重叠」。多宠数量上去以后这条粗筛把
    n² 对里的绝大多数（彼此离得远的）压到几次比较，真正的圆链数学只跑相邻的那几对；
    相交的矩形仍照旧交给 :func:`deepest_overlap`，判定结果一个都没改。
    """
    ax, ay, aw, ah = rect_a
    bx, by, bw, bh = rect_b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return False
    reach = float(margin)
    return (
        ax - reach < bx + bw
        and bx - reach < ax + aw
        and ay - reach < by + bh
        and by - reach < ay + ah
    )


@dataclass(frozen=True)
class CollisionBody:
    x: float
    y: float
    width: float
    height: float
    vx: float = 0.0
    vy: float = 0.0
    dragging: bool = False
    static: bool = False
    scale: float = BASE_MASS_SCALE
    slot: int = 0

    @property
    def cx(self) -> float:
        return self.x + self.width / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.height / 2.0

    @property
    def circles(self) -> tuple[Circle, ...]:
        return circles_from_rect((self.x, self.y, self.width, self.height))

    @property
    def mass(self) -> float:
        if self.dragging or self.static:
            return math.inf
        area = max(1.0, self.width * self.height)
        reference = max(1.0, (640.0 * self.scale) * (360.0 * self.scale))
        return max(0.5, min(2.5, area / reference))


@dataclass(frozen=True)
class CollisionResult:
    ax: float
    ay: float
    bx: float
    by: float
    avx: float
    avy: float
    bvx: float
    bvy: float
    nx: float
    ny: float
    depth: float
    impact_speed: float
    separation: float = 0.0
    force_full: bool = False


def deepest_overlap(
    circles_a: tuple[Circle, ...],
    circles_b: tuple[Circle, ...],
    *,
    tie_break: tuple[float, float] = (1.0, 0.0),
) -> tuple[float, float, float] | None:
    """两圆链的最深重叠：返回 (depth, nx, ny)，n 由 A 指向 B。"""
    best: tuple[float, float, float] | None = None
    for ax, ay, ar in circles_a:
        for bx, by, br in circles_b:
            dx = bx - ax
            dy = by - ay
            limit = ar + br
            distance = math.hypot(dx, dy)
            if distance >= limit:
                continue
            depth = limit - distance
            if best is not None and depth <= best[0]:
                continue
            if distance <= 1e-9:
                nx, ny = tie_break
            else:
                nx, ny = dx / distance, dy / distance
            best = (depth, nx, ny)
    return best


def separation_distance(depth: float, *, force_full: bool = False) -> float:
    """单 tick 分离距离：60% 重叠、1..12px；强制分离走 100% 且上限 4×12px。"""
    if force_full:
        return min(float(depth), MAX_SEPARATION * FORCE_FULL_FACTOR)
    effective = max(0.0, float(depth) - SLOP)
    if effective <= 0.0:
        return 0.0
    return max(MIN_SEPARATION, min(MAX_SEPARATION, effective * OVERLAP_RATIO))


def collide(
    a: CollisionBody,
    b: CollisionBody,
    *,
    force_full: bool = False,
    tie_break: tuple[float, float] | None = None,
) -> CollisionResult | None:
    """求解一对碰撞。``force_full`` 时一次完全分离，否则按 60% 规则逐步推。"""
    # 粗筛放在这里（而不是只放在调用方）：圆链在矩形内切，矩形分离时圆链必不重叠，
    # 直接省掉 9 对圆心距离计算；对相交矩形没有任何影响。
    if not rects_may_touch(
        (a.x, a.y, a.width, a.height), (b.x, b.y, b.width, b.height)
    ):
        return None
    direction = tie_break or stable_tie_break(a.slot, b.slot)
    overlap = deepest_overlap(a.circles, b.circles, tie_break=direction)
    if overlap is None:
        return None
    depth, nx, ny = overlap
    if depth <= MIN_DEPTH:
        return None

    sep = separation_distance(depth, force_full=force_full)
    if sep <= 0.0:
        return None

    mass_a = a.mass
    mass_b = b.mass
    if not math.isfinite(mass_a) and not math.isfinite(mass_b):
        return None
    if not math.isfinite(mass_a):
        share_a, share_b = 0.0, 1.0
    elif not math.isfinite(mass_b):
        share_a, share_b = 1.0, 0.0
    else:
        total = mass_a + mass_b
        share_a, share_b = mass_b / total, mass_a / total

    ax = a.x - nx * sep * share_a
    ay = a.y - ny * sep * share_a
    bx = b.x + nx * sep * share_b
    by = b.y + ny * sep * share_b

    rvx = b.vx - a.vx
    rvy = b.vy - a.vy
    approach = rvx * nx + rvy * ny
    avx, avy, bvx, bvy = a.vx, a.vy, b.vx, b.vy
    if approach < -IMPULSE_MIN_APPROACH_SPEED:
        inv_a = 0.0 if not math.isfinite(mass_a) else 1.0 / mass_a
        inv_b = 0.0 if not math.isfinite(mass_b) else 1.0 / mass_b
        inv_sum = inv_a + inv_b
        if inv_sum > 0.0:
            impulse = -(1.0 + RESTITUTION) * approach / inv_sum
            avx -= impulse * inv_a * nx
            avy -= impulse * inv_a * ny
            bvx += impulse * inv_b * nx
            bvy += impulse * inv_b * ny
            tx, ty = -ny, nx
            tangent = (b.vx - a.vx) * tx + (b.vy - a.vy) * ty
            friction_impulse = max(
                -FRICTION * abs(impulse), min(FRICTION * abs(impulse), -tangent / inv_sum)
            )
            avx -= friction_impulse * inv_a * tx
            avy -= friction_impulse * inv_a * ty
            bvx += friction_impulse * inv_b * tx
            bvy += friction_impulse * inv_b * ty

    return CollisionResult(
        ax=ax,
        ay=ay,
        bx=bx,
        by=by,
        avx=avx,
        avy=avy,
        bvx=bvx,
        bvy=bvy,
        nx=nx,
        ny=ny,
        depth=depth,
        impact_speed=abs(approach),
        separation=sep,
        force_full=bool(force_full),
    )


@dataclass(frozen=True)
class PairImpulse:
    """多体碰撞求解的单对结果（对齐主分支 ``pet/collision.py::ImpulseResult``）。"""

    slot_a: int
    slot_b: int
    nx: float
    ny: float
    j: float
    depth: float
    separation: float
    dvx_a: float
    dvy_a: float
    dvx_b: float
    dvy_b: float
    sep_dx_a: float
    sep_dy_a: float
    sep_dx_b: float
    sep_dy_b: float
    swept: bool = False
    force_full: bool = False

    @property
    def pair_key(self) -> tuple[int, int]:
        return (min(self.slot_a, self.slot_b), max(self.slot_a, self.slot_b))


def _circles_bounds(circles: Sequence[Circle]) -> tuple[float, float, float, float] | None:
    if not circles:
        return None
    cx0, cy0, r0 = circles[0]
    min_x = cx0 - r0
    min_y = cy0 - r0
    max_x = cx0 + r0
    max_y = cy0 + r0
    for cx, cy, r in circles[1:]:
        lx = cx - r
        ly = cy - r
        hx = cx + r
        hy = cy + r
        if lx < min_x:
            min_x = lx
        if ly < min_y:
            min_y = ly
        if hx > max_x:
            max_x = hx
        if hy > max_y:
            max_y = hy
    return min_x, min_y, max_x, max_y


def _swept_bounds_may_touch(
    a_prev: Sequence[Circle],
    a_curr: Sequence[Circle],
    b_prev: Sequence[Circle],
    b_curr: Sequence[Circle],
) -> bool:
    ba0 = _circles_bounds(a_prev)
    ba1 = _circles_bounds(a_curr)
    bb0 = _circles_bounds(b_prev)
    bb1 = _circles_bounds(b_curr)
    if ba0 is None or ba1 is None or bb0 is None or bb1 is None:
        return False
    ax0 = ba0[0] if ba0[0] < ba1[0] else ba1[0]
    ay0 = ba0[1] if ba0[1] < ba1[1] else ba1[1]
    ax1 = ba0[2] if ba0[2] > ba1[2] else ba1[2]
    ay1 = ba0[3] if ba0[3] > ba1[3] else ba1[3]
    bx0 = bb0[0] if bb0[0] < bb1[0] else bb1[0]
    by0 = bb0[1] if bb0[1] < bb1[1] else bb1[1]
    bx1 = bb0[2] if bb0[2] > bb1[2] else bb1[2]
    by1 = bb0[3] if bb0[3] > bb1[3] else bb1[3]
    return ax0 <= bx1 and bx0 <= ax1 and ay0 <= by1 and by0 <= ay1


def swept_circle_chain_collision(
    a_prev: Sequence[Circle],
    a_curr: Sequence[Circle],
    b_prev: Sequence[Circle],
    b_curr: Sequence[Circle],
    *,
    _bounds_checked: bool = False,
) -> tuple[bool, float, float, float, float, float, float]:
    """帧间圆链扫掠碰撞（TOI 二次方程），移植自主分支 ``pet/collision.py``。

    返回 ``(collided, t, nx, ny, overlap, contact_x, contact_y)``：
    ``t ∈ [0, 1]`` 为首次接触时刻，``(nx, ny)`` 由 A 指向 B。
    """
    if not _bounds_checked and not _swept_bounds_may_touch(a_prev, a_curr, b_prev, b_curr):
        return False, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    best: tuple[float, float, float, float, float] | None = None
    for (ax0, ay0, _ar0), (ax1, ay1, ar1) in zip(a_prev, a_curr):
        r1 = max(1e-4, float(ar1))
        for (bx0, by0, _br0), (bx1, by1, br1) in zip(b_prev, b_curr):
            r2 = max(1e-4, float(br1))
            start_x = float(ax0) - float(bx0)
            start_y = float(ay0) - float(by0)
            delta_x = (float(ax1) - float(ax0)) - (float(bx1) - float(bx0))
            delta_y = (float(ay1) - float(ay0)) - (float(by1) - float(by0))
            radius_sum = r1 + r2
            a_coef = delta_x * delta_x + delta_y * delta_y
            if a_coef <= 1e-12:
                continue
            b_coef = 2.0 * (start_x * delta_x + start_y * delta_y)
            c_coef = start_x * start_x + start_y * start_y - radius_sum * radius_sum
            if c_coef <= 0.0:
                continue
            disc = b_coef * b_coef - 4.0 * a_coef * c_coef
            if disc < 0.0:
                continue
            t = (-b_coef - math.sqrt(disc)) / (2.0 * a_coef)
            if t < 0.0 or t > 1.0:
                continue
            rel_x = start_x + delta_x * t
            rel_y = start_y + delta_y * t
            dist = math.hypot(rel_x, rel_y)
            if dist > 1e-6:
                nx, ny = -rel_x / dist, -rel_y / dist
            else:
                delta_len = math.sqrt(a_coef)
                nx, ny = delta_x / delta_len, delta_y / delta_len
            contact_x = float(ax0) + (float(ax1) - float(ax0)) * t
            contact_y = float(ay0) + (float(ay1) - float(ay0)) * t
            if best is None or t < best[0]:
                best = (t, nx, ny, contact_x, contact_y)
    if best is None:
        return False, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    t, nx, ny, contact_x, contact_y = best
    return True, t, nx, ny, MIN_SEPARATION, contact_x, contact_y


def _solve_pair_impulse(
    a: CollisionBody,
    b: CollisionBody,
    nx: float,
    ny: float,
    *,
    restitution: float = RESTITUTION,
    friction: float = FRICTION,
    impulse_cap: float = IMPULSE_CAP,
) -> tuple[float, float, float, float, float]:
    """主分支冲量口径：拖拽/静态无限质量取 ``e=0``，低速接触取 ``e=0``，高速弹性 + 摩擦。"""
    inv_a = 0.0 if not math.isfinite(a.mass) or a.mass <= 0.0 else 1.0 / a.mass
    inv_b = 0.0 if not math.isfinite(b.mass) or b.mass <= 0.0 else 1.0 / b.mass
    inv_sum = inv_a + inv_b
    if inv_sum <= 0.0:
        return 0.0, 0.0, 0.0, 0.0, 0.0

    vrx = b.vx - a.vx
    vry = b.vy - a.vy
    vn = vrx * nx + vry * ny
    if vn >= 0.0:
        return 0.0, 0.0, 0.0, 0.0, 0.0

    e = max(0.0, min(1.0, float(restitution)))
    if inv_a == 0.0 or inv_b == 0.0:
        # 拖拽/锁定无限质量体吸能 e=0：把真实拖拽速度直接传给动态方，不造超弹蹦床。
        e = 0.0
    if vn >= -IMPULSE_MIN_APPROACH_SPEED:
        e = 0.0

    jn = -(1.0 + e) * vn / inv_sum
    max_inv = max(inv_a, inv_b)
    if max_inv > 0.0 and impulse_cap > 0.0:
        jn = min(jn, float(impulse_cap) / max_inv)

    tx, ty = -ny, nx
    vt = vrx * tx + vry * ty
    jt = 0.0
    if abs(vt) > 1e-6 and friction > 0.0:
        jt_ideal = -vt / inv_sum
        mu_max = float(friction) * abs(jn)
        jt = max(-mu_max, min(mu_max, jt_ideal))

    jx = jn * nx + jt * tx
    jy = jn * ny + jt * ty
    return jn, -jx * inv_a, -jy * inv_a, jx * inv_b, jy * inv_b


def _shifted_circles(circles: tuple[Circle, ...], dx: float, dy: float) -> tuple[Circle, ...]:
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        return circles
    return tuple((cx + dx, cy + dy, r) for cx, cy, r in circles)


def solve_multi_body(
    bodies: Sequence[CollisionBody],
    *,
    prev_circles: Mapping[int, tuple[Circle, ...]] | None = None,
    prev_positions: Mapping[int, tuple[float, float]] | None = None,
    overlap_history: Mapping[tuple[int, int], int] | None = None,
    ignored_pairs: Set[tuple[int, int]] | None = None,
    restitution: float = RESTITUTION,
    friction: float = FRICTION,
    impulse_cap: float = IMPULSE_CAP,
    max_iterations: int = MAX_SEPARATION_ITERATIONS,
) -> tuple[list[PairImpulse], dict[int, tuple[float, float, float, float]], dict[tuple[int, int], int]]:
    """多体碰撞求解（扫掠 TOI + 4 轮最深重叠优先迭代分离 + 合并写回）。

    返回 ``(pair_impulses, combined_by_slot, updated_overlap_history)``，
    其中 ``combined_by_slot[slot] = (dvx, dvy, total_dx, total_dy)``。
    """
    ordered = sorted(bodies, key=lambda item: int(item.slot))
    n = len(ordered)
    history = overlap_history or {}
    new_history: dict[tuple[int, int], int] = {}
    slots = [int(b.slot) for b in ordered]
    circles_list = [b.circles for b in ordered]
    circles_by_slot = {slots[i]: circles_list[i] for i in range(n)}
    body_by_slot = {slots[i]: ordered[i] for i in range(n)}
    finite_mass = [math.isfinite(b.mass) for b in ordered]
    rects = [(b.x, b.y, b.x + b.width, b.y + b.height) for b in ordered]

    # O(N) 预计算每个桌宠的帧间扫掠包围盒与位移标记，避免 O(N^2) 热循环内重复算 4 次圆链极值。
    prev_circles_list: list[tuple[Circle, ...] | None] = [None] * n
    swept_bounds: list[tuple[float, float, float, float] | None] = [None] * n
    moved_flags: list[bool] = [False] * n
    if prev_circles is not None:
        for i in range(n):
            prev_c = prev_circles.get(slots[i])
            if not prev_c:
                continue
            curr_c = circles_list[i]
            prev_circles_list[i] = prev_c
            b0 = _circles_bounds(prev_c)
            b1 = _circles_bounds(curr_c)
            if b0 is not None and b1 is not None:
                swept_bounds[i] = (
                    b0[0] if b0[0] < b1[0] else b1[0],
                    b0[1] if b0[1] < b1[1] else b1[1],
                    b0[2] if b0[2] > b1[2] else b1[2],
                    b0[3] if b0[3] > b1[3] else b1[3],
                )
            moved_flags[i] = prev_c != curr_c

    pairs_data: list[dict] = []

    for i in range(n):
        a = ordered[i]
        slot_a = slots[i]
        ax0, ay0, ax1, ay1 = rects[i]
        circles_a = circles_list[i]
        fin_a = finite_mass[i]
        prev_a = prev_circles_list[i]
        sb_a = swept_bounds[i]
        moved_a = moved_flags[i]
        for j in range(i + 1, n):
            if not fin_a and not finite_mass[j]:
                continue
            slot_b = slots[j]
            pair_key = (slot_a, slot_b)
            if ignored_pairs and pair_key in ignored_pairs:
                continue
            b = ordered[j]
            bx0, by0, bx1, by1 = rects[j]
            circles_b = circles_list[j]
            overlap_hit = None
            if ax0 <= bx1 and bx0 <= ax1 and ay0 <= by1 and by0 <= ay1:
                overlap_hit = deepest_overlap(
                    circles_a, circles_b, tie_break=stable_tie_break(slot_a, slot_b)
                )
            was_swept = False
            swept_t = 1.0
            if overlap_hit is not None and overlap_hit[0] > MIN_DEPTH:
                depth, nx, ny = overlap_hit
            elif (
                prev_a is not None
                and prev_circles_list[j] is not None
                and (moved_a or moved_flags[j])
                and sb_a is not None
                and swept_bounds[j] is not None
            ):
                sb_b = swept_bounds[j]
                if not (
                    sb_a[0] <= sb_b[2]
                    and sb_b[0] <= sb_a[2]
                    and sb_a[1] <= sb_b[3]
                    and sb_b[1] <= sb_a[3]
                ):
                    continue
                hit, t, snx, sny, sov, _cx, _cy = swept_circle_chain_collision(
                    prev_a,
                    circles_a,
                    prev_circles_list[j],
                    circles_b,
                    _bounds_checked=True,
                )
                if not hit:
                    continue
                depth, nx, ny = sov, snx, sny
                was_swept = True
                swept_t = t
            else:
                continue

            consecutive = history.get(pair_key, 0) + 1
            new_history[pair_key] = consecutive
            jn, dvx_a, dvy_a, dvx_b, dvy_b = _solve_pair_impulse(
                a,
                b,
                nx,
                ny,
                restitution=restitution,
                friction=friction,
                impulse_cap=impulse_cap,
            )
            if consecutive >= FORCE_FULL_TICKS:
                inv_a = 0.0 if not math.isfinite(a.mass) else 1.0 / a.mass
                inv_b = 0.0 if not math.isfinite(b.mass) else 1.0 / b.mass
                inv_sum = inv_a + inv_b
                vn = (b.vx - a.vx) * nx + (b.vy - a.vy) * ny
                if inv_sum > 0.0 and vn < -IMPULSE_MIN_APPROACH_SPEED:
                    jn = -vn / inv_sum
                    dvx_a, dvy_a = -jn * nx * inv_a, -jn * ny * inv_a
                    dvx_b, dvy_b = jn * nx * inv_b, jn * ny * inv_b

            pairs_data.append(
                {
                    "pair": pair_key,
                    "a": a,
                    "b": b,
                    "nx": nx,
                    "ny": ny,
                    "depth": depth,
                    "jn": jn,
                    "dvx_a": dvx_a,
                    "dvy_a": dvy_a,
                    "dvx_b": dvx_b,
                    "dvy_b": dvy_b,
                    "consecutive": consecutive,
                    "swept": was_swept,
                    "swept_t": swept_t,
                }
            )

    pos_map = {int(b.slot): [float(b.x), float(b.y)] for b in ordered}
    total_pos_deltas = {int(b.slot): [0.0, 0.0] for b in ordered}
    pair_pos_totals: dict[tuple[int, int], list[float]] = {}
    pair_sep_dist: dict[tuple[int, int], float] = {}
    force_full_pairs: set[tuple[int, int]] = set()

    # 扫掠命中：把动态体回拉到 TOI 接触面再沿法线微分离，避免在对方背面反弹穿模。
    for p in pairs_data:
        if not p["swept"]:
            continue
        a: CollisionBody = p["a"]
        b: CollisionBody = p["b"]
        slot_a, slot_b = int(a.slot), int(b.slot)
        inv_a = 0.0 if not math.isfinite(a.mass) else 1.0 / a.mass
        inv_b = 0.0 if not math.isfinite(b.mass) else 1.0 / b.mass
        inv_sum = inv_a + inv_b
        if inv_sum <= 0.0:
            continue
        frac_a = inv_a / inv_sum
        frac_b = inv_b / inv_sum
        nx, ny = p["nx"], p["ny"]
        t = p["swept_t"]
        dxa = dya = dxb = dyb = 0.0
        if prev_positions is not None:
            pa = prev_positions.get(slot_a)
            pb = prev_positions.get(slot_b)
            if pa is not None and inv_a > 0.0:
                dxa += (pa[0] + (a.x - pa[0]) * t) - a.x
                dya += (pa[1] + (a.y - pa[1]) * t) - a.y
            if pb is not None and inv_b > 0.0:
                dxb += (pb[0] + (b.x - pb[0]) * t) - b.x
                dyb += (pb[1] + (b.y - pb[1]) * t) - b.y
        sep = MIN_SEPARATION
        dxa -= nx * sep * frac_a
        dya -= ny * sep * frac_a
        dxb += nx * sep * frac_b
        dyb += ny * sep * frac_b

        pos_map[slot_a][0] += dxa
        pos_map[slot_a][1] += dya
        pos_map[slot_b][0] += dxb
        pos_map[slot_b][1] += dyb
        total_pos_deltas[slot_a][0] += dxa
        total_pos_deltas[slot_a][1] += dya
        total_pos_deltas[slot_b][0] += dxb
        total_pos_deltas[slot_b][1] += dyb
        pair_pos_totals[p["pair"]] = [dxa, dya, dxb, dyb]
        pair_sep_dist[p["pair"]] = max(sep, math.hypot(dxa, dya) + math.hypot(dxb, dyb))

    # 重叠命中：最多 4 轮迭代分离，最深重叠优先。
    for _ in range(max(1, int(max_iterations))):
        current_overlaps: list[tuple[float, tuple[int, int], int, int, float, float, int]] = []
        for p in pairs_data:
            if p["swept"]:
                continue
            a = p["a"]
            b = p["b"]
            slot_a, slot_b = int(a.slot), int(b.slot)
            ax, ay = pos_map[slot_a]
            bx, by = pos_map[slot_b]
            if not rects_may_touch((ax, ay, a.width, a.height), (bx, by, b.width, b.height)):
                continue
            ca = _shifted_circles(circles_by_slot[slot_a], ax - a.x, ay - a.y)
            cb = _shifted_circles(circles_by_slot[slot_b], bx - b.x, by - b.y)
            ov = deepest_overlap(ca, cb, tie_break=stable_tie_break(slot_a, slot_b))
            if ov is not None and ov[0] > SLOP:
                current_overlaps.append(
                    (ov[0], p["pair"], slot_a, slot_b, ov[1], ov[2], p["consecutive"])
                )
        if not current_overlaps:
            break
        current_overlaps.sort(key=lambda item: (-item[0], item[1]))
        for cur_depth, pair_k, slot_a, slot_b, cur_nx, cur_ny, consecutive in current_overlaps:
            ma = body_by_slot[slot_a].mass
            mb = body_by_slot[slot_b].mass
            inv_a = 0.0 if not math.isfinite(ma) else 1.0 / ma
            inv_b = 0.0 if not math.isfinite(mb) else 1.0 / mb
            inv_sum = inv_a + inv_b
            if inv_sum <= 0.0:
                continue
            force_full = consecutive >= FORCE_FULL_TICKS
            sep = separation_distance(cur_depth, force_full=force_full)
            if sep <= 0.0:
                continue
            if force_full:
                force_full_pairs.add(pair_k)
            frac_a = inv_a / inv_sum
            frac_b = inv_b / inv_sum
            dxa = -cur_nx * sep * frac_a
            dya = -cur_ny * sep * frac_a
            dxb = cur_nx * sep * frac_b
            dyb = cur_ny * sep * frac_b

            pos_map[slot_a][0] += dxa
            pos_map[slot_a][1] += dya
            pos_map[slot_b][0] += dxb
            pos_map[slot_b][1] += dyb
            total_pos_deltas[slot_a][0] += dxa
            total_pos_deltas[slot_a][1] += dya
            total_pos_deltas[slot_b][0] += dxb
            total_pos_deltas[slot_b][1] += dyb
            acc = pair_pos_totals.setdefault(pair_k, [0.0, 0.0, 0.0, 0.0])
            acc[0] += dxa
            acc[1] += dya
            acc[2] += dxb
            acc[3] += dyb
            pair_sep_dist[pair_k] = pair_sep_dist.get(pair_k, 0.0) + sep

    acc_dv = {int(b.slot): [0.0, 0.0] for b in ordered}
    results: list[PairImpulse] = []
    for p in pairs_data:
        pair_k = p["pair"]
        slot_a, slot_b = pair_k
        sep_dxa, sep_dya, sep_dxb, sep_dyb = pair_pos_totals.get(pair_k, [0.0, 0.0, 0.0, 0.0])
        results.append(
            PairImpulse(
                slot_a=slot_a,
                slot_b=slot_b,
                nx=p["nx"],
                ny=p["ny"],
                j=p["jn"],
                depth=p["depth"],
                separation=pair_sep_dist.get(pair_k, 0.0),
                dvx_a=p["dvx_a"],
                dvy_a=p["dvy_a"],
                dvx_b=p["dvx_b"],
                dvy_b=p["dvy_b"],
                sep_dx_a=sep_dxa,
                sep_dy_a=sep_dya,
                sep_dx_b=sep_dxb,
                sep_dy_b=sep_dyb,
                swept=bool(p["swept"]),
                force_full=pair_k in force_full_pairs,
            )
        )
        acc_dv[slot_a][0] += p["dvx_a"]
        acc_dv[slot_a][1] += p["dvy_a"]
        acc_dv[slot_b][0] += p["dvx_b"]
        acc_dv[slot_b][1] += p["dvy_b"]

    combined = {
        int(b.slot): (
            acc_dv[int(b.slot)][0],
            acc_dv[int(b.slot)][1],
            total_pos_deltas[int(b.slot)][0],
            total_pos_deltas[int(b.slot)][1],
        )
        for b in ordered
    }
    for pair_k in force_full_pairs:
        new_history[pair_k] = 0
    return results, combined, new_history


def walk_push_speed_factor(mover_mass: float, pushed_masses: Sequence[float]) -> float:
    """走路推动其他桌宠时的速度折算系数（恒小于 1.0）。

    推动者与被推动者均按该系数减速前进：等重双宠为 0.50，大推小封顶 0.65，
    小推大或链式推多只保底 0.25。
    """
    m_mover = max(0.1, float(mover_mass))
    total_pushed = sum(max(0.1, float(m)) for m in pushed_masses)
    if total_pushed <= 0.0:
        return 1.0
    raw = m_mover / (m_mover + total_pushed)
    return max(WALK_PUSH_MIN_FACTOR, min(WALK_PUSH_MAX_FACTOR, raw))
