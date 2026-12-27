# -*- coding: utf-8 -*-
"""碰撞宽相位：扫掠前按**两段位移的并集外接框**早退，跳过本拍不可能接触的 pair。

## 为什么（R3 真机实测，`evidence/45/r3-desktop-report.md` §6.12）

8 宠稳态里 `ScreenHost.tick` = **1.02 ms/拍**（62 拍/秒 ⇒ 63 ms/s），是 GUI 线程剩下的
最大单项，其中主体是 `SpriteCollisionWorld._swept_collisions` 的 O(n²) 扫掠。独立探针
统计 45 s：扫掠调用 **110,341** 次，其中 **85.1%** 的两只宠连"本拍可能接触"都算不上——
它们的位移并集外接框根本不相交，扫掠求解只在算一个必然为空的结果。

## 契约（每条一个用例）

1. **远对跳过**：两段位移的并集外接框不相交 ⇒ 不调用 `swept_circle_chain_collision`，
   结果字典里没有该 pair；
2. **等价性**：同一场景里"远 + 近"混排时，宽相位后的 swept 字典与不早退的全量计算结果
   **逐项相等**（近对的 TOI/法线/深度一字不差）；
3. **高速 crossing 不丢**：一只宠一拍照 500 px 穿过另一只——并集外接框覆盖整段轨迹，
   必须照样命中（不能只按当前位置判）；
4. **边界**：两个外接框恰好相切（间距 0）时仍进入窄相位；
5. **静态成员（灵动岛）**：宠从远处冲向岛，外接框相交后仍进窄相位并命中；
6. **拖拽/抛掷**：拖拽中（位置由鼠标驱动、prev 与 cur 差异大）同样按扫掠框判，不漏。

纪律：断言走真实 `SpriteCollisionWorld` + 真实 circle 链（不用几何替身），
「不调用」用 monkeypatch 计数器观察，不靠 sleep。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF, QRect

from pet import collision as coll
from pet import sprite_collision as sc

# 半径 40 的圆链（三圆横排），与 collision.circles_from_rect 同口径
def _chain(cx: float, cy: float, r: float = 40.0):
    return [[cx - r, cy, r], [cx, cy, r], [cx + r, cy, r]]


class _Member:
    """MemberState 的最小替身：宽相位只读 runtime_id / circles。"""

    def __init__(self, runtime_id, circles):
        self.runtime_id = runtime_id
        self.circles = circles
        self.x = circles[1][0]
        self.y = circles[1][1]


def _world_with(prev_pairs):
    world = sc.SpriteCollisionWorld()
    world._prev_circles = dict(prev_pairs)
    return world


def _count_calls(monkeypatch):
    calls = {"n": 0}
    real = coll.swept_circle_chain_collision

    def wrapper(a_prev, a_curr, b_prev, b_curr):
        calls["n"] += 1
        return real(a_prev, a_curr, b_prev, b_curr)

    monkeypatch.setattr(coll, "swept_circle_chain_collision", wrapper)
    return calls


# ---------------------------------------------------------------- 1. 远对跳过
def test_far_pair_is_not_swept(monkeypatch):
    """两只宠相距 2000 px 且本拍不动：宽相位直接不调扫掠。"""
    a_prev = _chain(100, 100)
    b_prev = _chain(2100, 100)
    world = _world_with({"a": a_prev, "b": b_prev})
    calls = _count_calls(monkeypatch)

    swept = world._swept_collisions([_Member("a", _chain(100, 100)),
                                     _Member("b", _chain(2100, 100))])

    assert swept == {}, "远对不得产出扫掠结果"
    assert calls["n"] == 0, f"远对不该进窄相位，实际调了 {calls['n']} 次"


# ---------------------------------------------------------------- 2. 等价性
def test_broad_phase_matches_full_sweep(monkeypatch):
    """近对结果与全量计算逐项相等（早退只跳过不可能接触的 pair）。"""
    members = [
        _Member("a", _chain(100, 100)),
        _Member("b", _chain(150, 110)),        # 与 a 重叠 → 近对
        _Member("c", _chain(3000, 3000)),      # 远
    ]
    prev = {
        "a": _chain(60, 100),
        "b": _chain(150, 110),
        "c": _chain(3000, 3000),
    }
    world = _world_with(prev)
    got = world._swept_collisions(members)

    # 全量参考：不经宽相位，直接对全部 pair 调窄相位
    expected = {}
    ordered = sorted(members, key=lambda m: m.runtime_id)
    for i, a in enumerate(ordered):
        for b in ordered[i + 1:]:
            hit = coll.swept_circle_chain_collision(
                prev[a.runtime_id], a.circles, prev[b.runtime_id], b.circles)
            if hit[0]:
                expected[f"{a.runtime_id}|{b.runtime_id}"] = hit

    assert set(got) == set(expected), f"近对集合不一致：{set(got)} vs {set(expected)}"
    for key in expected:
        assert got[key] == pytest.approx(expected[key]), f"{key} 的窄相位结果被改了"


# ---------------------------------------------------------------- 3. 高速 crossing
def test_high_speed_crossing_is_still_detected(monkeypatch):
    """一拍照 500 px 穿过对方：并集外接框覆盖整段轨迹，必须命中。"""
    prev_a = _chain(100, 100)
    cur_a = _chain(600, 100)          # 本拍向右跑 500 px
    prev_b = _chain(400, 100)         # 站的宠正好在途中
    cur_b = _chain(400, 100)
    world = _world_with({"fast": prev_a, "still": prev_b})
    calls = _count_calls(monkeypatch)

    swept = world._swept_collisions([_Member("fast", cur_a), _Member("still", cur_b)])

    assert calls["n"] >= 1, "高速 crossing 不能被宽相位跳过"
    assert "fast|still" in swept, f"高速穿越必须命中，实际 {list(swept)}"
    assert swept["fast|still"][0] is True


# ---------------------------------------------------------------- 4. 边界相切
def test_touching_bounds_are_still_swept(monkeypatch):
    """两个外接框恰好相切（间距 0）：仍在窄相位里（不因边界丢接触）。"""
    # a 的框右边界 = 150 + 40 + 40 = 230；b 的框左边界 = 230 → 相切
    prev_a = _chain(150, 100)
    prev_b = _chain(310, 100)
    world = _world_with({"a": prev_a, "b": prev_b})
    calls = _count_calls(monkeypatch)

    world._swept_collisions([_Member("a", _chain(150, 100)),
                             _Member("b", _chain(310, 100))])

    assert calls["n"] == 1, "相切的边界必须进窄相位"


# ---------------------------------------------------------------- 5. 静态成员（岛）
def test_static_member_still_blocks_when_reached(monkeypatch):
    """宠从远处冲向岛：位移并集框与岛相接后仍进窄相位。"""
    island_prev = [[0, 0, 120.0], [120, 0, 120.0], [240, 0, 120.0]]
    prev_pet = _chain(120, 900)
    cur_pet = _chain(120, 120)        # 本拍冲上来
    world = _world_with({"pet": prev_pet, "island": island_prev})
    calls = _count_calls(monkeypatch)

    swept = world._swept_collisions([_Member("pet", cur_pet),
                                     _Member("island", island_prev)])

    assert calls["n"] >= 1, "冲到岛上的那一拍必须进窄相位"
    assert "island|pet" in swept or "pet|island" in swept, list(swept)


# ---------------------------------------------------------------- 6. 拖拽
def test_drag_large_jump_is_swept(monkeypatch):
    """拖拽（位置由鼠标驱动、帧间跳动大）按扫掠框判，不漏接触。"""
    prev_pet = _chain(100, 100)
    cur_pet = _chain(1200, 100)       # 鼠标一带 1100 px
    other = _chain(700, 100)
    world = _world_with({"drag": prev_pet, "other": other})
    calls = _count_calls(monkeypatch)

    swept = world._swept_collisions([_Member("drag", cur_pet),
                                     _Member("other", other)])

    assert calls["n"] >= 1
    assert "drag|other" in swept, f"拖拽扫过对方必须命中，实际 {list(swept)}"


# ---------------------------------------------------------------- 7. 宽相位自身开销
def test_bounds_are_computed_once_per_member(monkeypatch):
    """每个成员的本拍外接框只算一次（不是每对重算）。"""
    calls = {"n": 0}
    real = sc._swept_bounds

    def counting(circles, prev):
        calls["n"] += 1
        return real(circles, prev)

    monkeypatch.setattr(sc, "_swept_bounds", counting)
    members = [_Member(name, _chain(100 * i, 100)) for i, name in enumerate("abcd")]
    prev = {m.runtime_id: _chain(100 * i, 100) for i, m in enumerate(members)}
    world = _world_with(prev)

    world._swept_collisions(members)

    assert calls["n"] == len(members), (
        f"每成员只应算一次外接框，实际 {calls['n']} 次（成员 {len(members)}）")
