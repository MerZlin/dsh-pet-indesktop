# -*- coding: utf-8 -*-
"""跨屏坐标链专项回归（诊断记录：``.scratch/xscreen-diag/``）。

坐标链五环：窗口矩形 → 活动区矩形集合 → sprite 钳制 → 控制器单矩形边界 →
跨窗 DPR 桥。本文件钉 2026-10-23 查出断掉的三环：

1. **环5 跨窗基准**（issue #354，macOS 双 2x）：``_window_frame`` 的两种基准必须
   同源——物理基准（原生原点 + 窗 DPR）或逻辑基准（逻辑原点 + k=1）。老实现在
   非 Windows 退回逻辑原点却仍乘 DPR，双 2x 屏上原点被放大一倍：副屏半边被判
   进主屏（瞬移）、拖拽放宽域缩到 2880（半边拖不到）。
2. **环2 过缝通行域**（``window_placement.corridor_bounds``）：左右按并集外接
   （可横向穿缝），上下按身体 x 带的屏带。拖拽路径此前用纯并集外接，矮屏上向下
   拖会把身体放到副屏底边以下、松手再吸回来（「运动时沉到屏幕下面、静止又浮
   上来」）。
3. **环3 控制器单矩形边界**：行为控制器按**这只自己那块屏**算漫游目标。整桌面
   并集把屏间空洞也算成可站立区，异高屏上目标落进没有显示器的带里，宠顶在边界
   不动（「像有堵墙 / 黏住又弹回」）。

布局建模用用户实机：主屏 2560×1440（右，avail 1392）+ 副屏 1920×1080（左，
avail 1032），顶对齐——副屏下方 y∈[1032,1392) 是没有显示器的空洞。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF
from PySide6.QtWidgets import QApplication

import tests.test_overlay_hosts_multiscreen as H
from pet.sprite_behavior import _SpriteState
import sys

app = QApplication.instance() or QApplication([])

MAIN_GEO = (0, 0, 2560, 1440)
MAIN_AVAIL = (0, 0, 2560, 1392)
SEC_GEO = (-1920, 0, 1920, 1080)
SEC_AVAIL = (-1920, 0, 1920, 1032)
SEC_BOTTOM = 1031   # 副屏可用区下缘（窗局部，含端点）


def _stacked_shell(tmp_path, monkeypatch):
    """用户实机布局的双屏壳（同为 1:1 缩放 → 单合成窗）。"""
    main = H.FakeScreen(MAIN_GEO, MAIN_AVAIL, name="MAIN")
    sec = H.FakeScreen(SEC_GEO, SEC_AVAIL, name="SEC")
    H._install_screens(monkeypatch, main, sec)
    return H._make_shell(tmp_path, main, {"allow_cross_screen": True}), main, sec


def _drag(shell, sprite, steps):
    """真鼠标事件拖拽（每步一个真 tick）。

    返回 ``(overlay, 窗局部光标, 全局光标, 每步之后的 body 矩形)``。
    """
    host = shell.host_for_sprite(sprite)
    overlay = host.overlay
    origin = QPointF(overlay.geometry().topLeft())
    H._hittable(sprite)
    hit = QPointF(sprite.rect().center())
    cursor = origin + hit
    overlay.mousePressEvent(H._press(hit, cursor))
    trail = []
    for dx, dy in steps:
        cursor = QPointF(cursor.x() + dx, cursor.y() + dy)
        overlay.mouseMoveEvent(H._move(cursor - origin, cursor))
        H._tick(shell)
        trail.append(QRect(sprite.body_rect()))
    return overlay, cursor - origin, cursor, trail


# ---------------------------------------------------------------- 环5：跨窗基准
def _dual_2x_shell(tmp_path, monkeypatch):
    """macOS 双 2x：两屏 DPR=2 → 每屏一窗；真机拿不到原生矩形（走逻辑基准）。"""
    main = H.FakeScreen((0, 0, 1920, 1080), (0, 25, 1920, 1055),
                        dpr=2.0, name="MAIN")
    sec = H.FakeScreen((-1920, 0, 1920, 1080), (-1920, 25, 1920, 1055),
                       dpr=2.0, name="SEC")
    H._install_screens(monkeypatch, main, sec)
    shell = H._make_shell(tmp_path, main, {"allow_cross_screen": True})
    host_main = shell.host_for_screen(main)
    host_sec = shell.host_for_screen(sec)
    assert host_main is not None and host_sec is not None, "前提：每屏一窗"
    # 真机双 2x：两张窗的 DPR 读数都是 2（offscreen 下真实读数恒 1）。
    # 原生矩形**不**接管：offscreen 没有原生窗，产品行为恰好与 macOS 一致
    # （``_window_physical_origin`` 拿不到物理基准）。
    _stub_window_dpr(monkeypatch, host_main, 2.0, host_sec, 2.0)
    return shell, main, sec, host_main, host_sec


def _stub_window_dpr(monkeypatch, host_a, dpr_a, host_b, dpr_b):
    """接管两张窗的 DPR 读数（实例属性遮蔽 shiboken 的非数据描述符，实测有效）。"""
    monkeypatch.setattr(host_a.overlay, "devicePixelRatioF", lambda: dpr_a)
    monkeypatch.setattr(host_b.overlay, "devicePixelRatioF", lambda: dpr_b)


def test_macos_dual_2x_pos_mapping_is_a_plain_translation(tmp_path, monkeypatch):
    """没有原生矩形时跨窗换算 = 纯平移：局部坐标不许再乘窗口 DPR。

    乘了就是 #354 那条错链：副屏局部 1500 被算成主屏局部 540（应 −420），落点
    判定随即把宠交到主屏窗，实机看到的是「瞬移」。
    """
    shell, main, sec, host_main, host_sec = _dual_2x_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1500, 500))
        mapped = shell._sprite_pos_in(sprite, host_sec.overlay, host_main.overlay)
        # 副屏局部 → 主屏局部 = 纯平移（两窗逻辑原点相差 −1920）
        assert mapped.x() == pytest.approx(1500.0 - 1920.0, abs=1.0)
        assert mapped.y() == pytest.approx(500.0, abs=1.0)

        origin, k = shell._window_frame(host_sec.overlay)
        assert k == pytest.approx(1.0), "逻辑基准下不许再乘窗口 DPR"
        assert origin == QPointF(host_sec.overlay.geometry().topLeft())
    finally:
        H._cleanup(shell)


def test_macos_dual_2x_pet_on_the_secondary_is_never_handed_to_the_primary(
        tmp_path, monkeypatch):
    """副屏上任意位置的宠都不许被判到主屏的窗（#354「被判到主屏」）。"""
    shell, main, sec, host_main, host_sec = _dual_2x_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        assert shell.move_sprite_to_screen(
            sprite, sec, global_pos=QPointF(-1800, 400)) is True
        assert shell.host_for_sprite(sprite) is host_sec, "前提：这只在副屏窗里"
        for local_x in (60, 500, 900, 1500):
            sprite.set_pos(QPointF(local_x, 400))
            assert shell._place_sprite_in_physical_screen(sprite, host_sec) is False, (
                f"副屏局部 x={local_x} 被误判到主屏")
            assert shell.host_for_sprite(sprite) is host_sec
            assert shell._screen_of_sprite(sprite) is sec
    finally:
        H._cleanup(shell)


def test_macos_dual_2x_drag_domain_spans_both_screens(tmp_path, monkeypatch):
    """拖拽放宽域覆盖整张桌面：副屏在桌面最左 → 从 0 起、宽 = 两屏之和。

    老实现域宽只有 2880（应 3840），实机就是「副屏（半边）拖不到/不可用」。
    """
    shell, main, sec, host_main, host_sec = _dual_2x_shell(tmp_path, monkeypatch)
    try:
        domain = shell._drag_domain_local(host_sec)
        assert domain is not None
        # 源窗局部坐标：副屏自己那块屏从 0 起，主屏接着排到 +1920..3840
        assert domain.left() == pytest.approx(0.0, abs=1.0)
        assert domain.width() == pytest.approx(3840.0, abs=2.0), (
            "两屏各 1920 逻辑宽，域宽必须是 3840 而不是 2880")
    finally:
        H._cleanup(shell)


def test_windows_physical_basis_still_scales_local_by_window_dpr(
        tmp_path, monkeypatch):
    """有原生矩形时走物理基准：局部 × 源窗 DPR，落回目标窗物理原点再除目标 DPR。

    这是 Windows 混合 DPI 的既有语义（4K@150% → 1080p@100% 的换窗不能位移），
    修逻辑基准时不许把它一起改掉。
    """
    shell, main, sec, host_main, host_sec = _dual_2x_shell(tmp_path, monkeypatch)
    try:
        # 真机形态：副屏物理原点 (-3840,0) @2x；主屏 (0,0) @1x
        monkeypatch.setattr(
            shell, "_window_physical_origin",
            lambda overlay: QPoint(-3840, 0) if overlay is host_sec.overlay
            else QPoint(0, 0))
        scale = {id(host_sec.overlay): 2.0, id(host_main.overlay): 1.0}
        monkeypatch.setattr(shell, "_window_scale", lambda overlay: scale[id(overlay)])

        origin, k = shell._window_frame(host_sec.overlay)
        assert k == pytest.approx(2.0)
        assert origin == QPointF(-3840, 0)

        sprite = shell.sprite
        sprite.set_pos(QPointF(500, 200))
        mapped = shell._sprite_pos_in(sprite, host_sec.overlay, host_main.overlay)
        # 物理 = −3840 + 500×2 = −2840；主屏局部（DPR 1）= −2840
        assert mapped.x() == pytest.approx(-2840.0, abs=1.0)
        assert mapped.y() == pytest.approx(400.0, abs=1.0)
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 环2：过缝通行域
def test_corridor_bounds_opens_sideways_but_not_downward():
    """纯函数口径：左右 = 并集外接（可穿缝），上下 = 身体 x 带的屏带。"""
    from pet.window_placement import corridor_bounds

    screens = (QRectF(1920, 0, 2560, 1392), QRectF(0, 0, 1920, 1032))

    # 空洞里、x 带只压到副屏 → 底收回副屏；左右仍是并集外接（能继续横向穿缝）
    in_hole = corridor_bounds(screens, QRect(600, 1150, 320, 180))
    assert in_hole.left() == 0 and in_hole.right() == 4479
    assert in_hole.bottom() == SEC_BOTTOM

    # 主屏底部带：x 带只压到主屏 → 底 = 主屏的底（主屏上照样能站到底）
    in_main = corridor_bounds(screens, QRect(2200, 1150, 320, 180))
    assert in_main.bottom() == 1391

    # 单矩形域恒等（单屏 / 未开跨屏：行为逐位不变）
    single = corridor_bounds((QRectF(0, 0, 1920, 1032),), QRect(100, 100, 320, 180))
    assert single == QRect(0, 0, 1920, 1032)

    # 没有可用域 → 空矩形（调用方按"没有域"处理，不拿它当钳制）
    assert corridor_bounds((), QRect(0, 0, 10, 10)).isEmpty()


def test_corridor_bounds_keeps_vertical_crossing_for_stacked_screens():
    """上下堆叠布局：纵向过缝照旧（重叠带内可继续往下），非重叠带收在自己那块屏。

    布局 = 上屏 2560×1392（0,0）+ 下屏 1920×1032（0,1392）左对齐。
    """
    from pet.window_placement import corridor_bounds

    screens = (QRectF(0, 0, 2560, 1392), QRectF(0, 1392, 1920, 1032))

    # x 带同时压到两块屏：底 = 下屏的底（可以继续往下穿缝）
    crossing = corridor_bounds(screens, QRect(600, 1300, 320, 180))
    assert crossing.bottom() == 1392 + 1031, "重叠 x 带内纵向穿缝不该有墙"

    # x 只压到上屏（下屏右侧那段没有显示器）：底收回上屏
    right_of_lower = corridor_bounds(screens, QRect(2200, 1300, 320, 180))
    assert right_of_lower.bottom() == 1391
    # 左右仍是并集外接
    assert right_of_lower.left() == 0 and right_of_lower.right() == 2559


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 等 DPR 单合成窗拓扑基线差异")
def test_drag_cannot_sink_below_the_short_screen(tmp_path, monkeypatch):
    """在副屏上向下拖：身体框不许越过副屏底边（症状 3 的实机形态）。

    修复前放宽域 = 整窗并集外接（底 1391），拖到第 9 步身体下缘已到 1159——人眼
    看到的就是「沉到屏幕底边以下」，松手再被吸附拉回 852（「静止又浮上来」）。
    """
    shell, main, sec = _stacked_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(300, 500))
        H._tick(shell)
        assert shell._screen_of_sprite(sprite) is sec, "前提：这只在副屏上"
        overlay, local, cursor, trail = _drag(shell, sprite, [(0, 40)] * 12)
        assert trail, "前提：拖拽真的发生了"
        deepest = max(body.bottom() for body in trail)
        assert deepest <= SEC_BOTTOM, (
            f"拖拽期身体下缘最深 {deepest}，越过副屏底边 {SEC_BOTTOM}")
        overlay.mouseReleaseEvent(H._release(local, cursor))
        H._tick(shell)
        assert sprite.body_rect().bottom() <= SEC_BOTTOM
    finally:
        H._cleanup(shell)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 等 DPR 单合成窗拓扑基线差异")
def test_drag_still_crosses_the_seam_sideways(tmp_path, monkeypatch):
    """主屏底部带向左拖仍然能过缝（症状 1 的回归钉）：横向不许变成墙。

    代价是过缝瞬间身体被抬到副屏地板线上（一次可见的上移），不再是"隐形地滑过
    空洞、松手再浮上来"。
    """
    shell, main, sec = _stacked_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(2200, 1150))
        H._tick(shell)
        overlay, local, cursor, trail = _drag(shell, sprite, [(-70, 0)] * 22)
        assert trail
        assert sprite.pos.x() < 1920, "主屏底部带向左拖必须能进入副屏 x 带"
        assert trail[0].bottom() == 1329, "主屏上（跨缝前）身体不该被压"
        assert trail[-1].bottom() <= SEC_BOTTOM, (
            f"过缝后身体下缘 {trail[-1].bottom()} 仍在空洞里")
        overlay.mouseReleaseEvent(H._release(local, cursor))
        H._tick(shell)
        assert shell._screen_of_sprite(sprite) is sec
        assert sprite.body_rect().bottom() <= SEC_BOTTOM
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- 环3：控制器边界
def _sprite_on_secondary(shell):
    sprite = shell.sprite
    sprite.set_pos(QPointF(900, 600))
    H._tick(shell)
    return sprite, shell.host_for_sprite(sprite)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 等 DPR 单合成窗拓扑基线差异")
def test_behavior_bounds_follow_the_pets_own_screen(tmp_path, monkeypatch):
    """行为控制器的单矩形边界 = 这只自己那块屏（不是整桌面并集）。"""
    shell, main, sec = _stacked_shell(tmp_path, monkeypatch)
    try:
        sprite, host = _sprite_on_secondary(shell)
        assert host.behavior._bounds_of(sprite) == QRect(0, 0, 1920, 1032), (
            "副屏上的宠只能按副屏算")
        assert host.behavior.bounds == QRect(0, 0, 4480, 1392), (
            "控制器自身 bounds 仍是宿主口径（未接线 / 拿不到逐只域时的回退）")

        sprite.set_pos(QPointF(2600, 600))
        H._tick(shell)
        assert host.behavior._bounds_of(sprite) == QRect(1920, 0, 2560, 1392)
    finally:
        H._cleanup(shell)


def test_behavior_bounds_fall_back_when_provider_is_missing(tmp_path, monkeypatch):
    """未接线 / 替身没有 ``standing_rect``：逐只解析退回宿主 bounds（单屏零变化）。"""
    shell, main, sec = _stacked_shell(tmp_path, monkeypatch)
    try:
        sprite, host = _sprite_on_secondary(shell)
        host.behavior.bounds_for = None
        assert host.behavior._bounds_of(sprite) == host.behavior.bounds
        host.behavior.bounds_for = lambda sprite: None
        assert host.behavior._bounds_of(sprite) == host.behavior.bounds
        host.behavior.bounds_for = lambda sprite: QRect()
        assert host.behavior._bounds_of(sprite) == host.behavior.bounds, (
            "空矩形不许当边界用（会让漫游算出 NaN / 拒绝建立计划）")
    finally:
        H._cleanup(shell)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 等 DPR 单合成窗拓扑基线差异")
def test_behavior_plans_never_target_the_hole(tmp_path, monkeypatch):
    """漫游目标恒落在**这只那块屏**的可用区内（不会规划到副屏下方的空洞）。

    修复前 ``wander_target_y`` 的 bottom 是并集底 1391：副屏上的宠会被排定一个
    y≈1300 的目标，走不到、贴着底边磨完整个 clip，下一次规划再换方向——实机
    观感就是「黏住一下又弹回来」。
    """
    shell, main, sec = _stacked_shell(tmp_path, monkeypatch)
    try:
        sprite, host = _sprite_on_secondary(shell)
        st = host.behavior._states.setdefault(sprite, _SpriteState())
        cats = host.behavior._categories(sprite.library)
        body = sprite.body_rect()
        # 站在副屏底边上规划：并集口径下 ``wander_target_y`` 的 bottom 是主屏的
        # 1391，一个 -25% 的纵向漂移就能把目标排进副屏下方的空洞（实测 y≈1150）。
        edge_y = 1032 - body.height()
        targets = []
        for _ in range(40):
            sprite.set_pos(QPointF(900, edge_y))
            st.state = "idle"
            st.move_target = None
            if host.behavior._plan_move(sprite, st, cats):
                # 需要转向时计划先进 pending_move（turn 播完才起步），一并收下
                planned = st.move_target or (st.pending_move or {}).get("target")
                if planned is not None:
                    targets.append(QPointF(planned))
        assert targets, "前提：至少排定过一次移动计划"
        for target in targets:
            assert 0 <= target.y() and target.y() + body.height() <= 1032, (
                f"漫游目标 y={target.y()} 越出副屏（body 高 {body.height()}）")
            assert 0 <= target.x() and target.x() + body.width() <= 1920, (
                f"漫游目标 x={target.x()} 越出副屏（body 宽 {body.width()}）")
    finally:
        H._cleanup(shell)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 等 DPR 单合成窗拓扑基线差异")
def test_standing_rect_picks_the_screen_under_the_body(tmp_path, monkeypatch):
    """``PetSprite.standing_rect``：多矩形域里按身体中心取那块屏；无域退回 bounds。"""
    shell, main, sec = _stacked_shell(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        assert sprite._clamp_rects is not None and len(sprite._clamp_rects) == 2
        sprite.set_pos(QPointF(600, 400))
        assert QRectF(sprite.standing_rect()) == QRectF(0, 0, 1920, 1032)
        sprite.set_pos(QPointF(2600, 400))
        assert QRectF(sprite.standing_rect()) == QRectF(1920, 0, 2560, 1392)

        sprite.set_clamp_rects(None)
        assert QRectF(sprite.standing_rect()) == QRectF(sprite.bounds)
    finally:
        H._cleanup(shell)
