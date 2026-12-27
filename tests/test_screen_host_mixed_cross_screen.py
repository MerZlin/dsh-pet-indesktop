# -*- coding: utf-8 -*-
"""混合 DPI 跨屏（issue #360/#361）：契约的执行切片（纯逻辑，不需要真双屏）。

契约正文见 ``docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md``。本文件钉住其中
可机器判定的部分：

1. **全 1 倍多屏**：能力恒开也与今天逐位一致（这张窗覆盖整个虚拟桌面，
   跨屏本来就没有障碍，新能力没有对象）；
2. **1x + 2x、副屏在右**：能力生效时需要多出「副屏换算到本窗」的那块矩形，
   人话就是抛出去能过缝、交接后落点连续；
3. **1x + 1.25x、副屏在左（负原点屏）**：负号与换算后的宽高都要对（#310 的
   混合坐标系就是在这里出错的）；
4. **2x + 1.5x（两块屏都不是 1 倍）**：两端各用自己的窗 DPR 换算；
5. **换算所需的量缺失**（非 macOS 拿不到原生窗口矩形）：立刻回退成今天的
   「只留启动屏」并留一条说清原因的提示，**不许静默把宠放到错位置**；
6. **用户报告的那台机器的布局**（issue #361：主 2560×1440@150% + 副 1920×1080@100%，
   中间 1280px 空洞）：抛掷要**飞过空洞**落到副屏、落进空洞要被吸回显示器、
   缝上静止不许来回移交；换算基准不可信时同一布局必须还是那堵墙（红/绿两条一起钉）。
   同一组还钉住范围边界：自主移动（溜达）在任何拓扑下都**不**过缝——可达域仍是
   ``PetSprite.standing_rect()``，跨屏只属于用户动作（拖拽/抛掷）；
7. **探头边界**（``_probe_bounds``）只许走同一套基准：它是「整张虚拟桌面换算到
   本窗局部」的并集（逐屏 ``_host_rects_in_frame``）。拿逻辑并集减逻辑原点算出来
   的那一块在混合 DPI 下会把邻屏**中间**当成屏幕边缘——宠在副屏正中就开始探头。

**本机没有混合缩放的物理双屏**：这里全部是假屏 + 只有 OS 边界（原生窗口矩形、
窗 DPR）被接管，产品代码走的是真路径。真实可见/可点仍待用户在双屏上实测
（契约 §9）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import logging
import random

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF

pytestmark = pytest.mark.usefixtures("non_macos_overlay_topology")

import tests.test_overlay_hosts_multiscreen as H
from pet.pet_sprite import INTERACTION_NORMAL, INTERACTION_THROWN
from pet.sprite_edge_probe import edge_side_at_rest

TICK_S = 1 / 60.0


# ---------------------------------------------------------------- 装配与取证
def _shell(tmp_path, screen, monkeypatch, *, screens=(), values=None):
    """建壳：假屏枚举 + 真 OverlayShell（``allow_cross_screen`` 恒开）。

    能力是否生效不再有开关：只看父开关 + 换算基准可信（契约 §6）。要造"没生效"
    的世界，就让基准不可信（不接管原生窗矩形），见 ``trustworthy=False`` 的布局构造器。
    """
    H._install_screens(monkeypatch, screen, *screens)
    merged = {"allow_cross_screen": True}
    merged.update(values or {})
    return H._make_shell(tmp_path, screen, merged)


def _frames(shell, monkeypatch, origins, scales):
    """接管两张 OS 边界读数：原生（物理）窗口左上角与该窗 DPR。

    只接 OS 边界——这是契约 §2 里"物理基准"的两个输入，产品代码的换算、
    活动区、交接全部走真路径。``origins`` / ``scales`` 按屏名给。
    """
    by_overlay = {host.overlay: QPoint(*origins[host.screen.name()])
                  for host in shell.hosts()}
    for host in shell.hosts():
        dpr = scales[host.screen.name()]
        monkeypatch.setattr(host.overlay, "devicePixelRatioF", lambda dpr=dpr: dpr)
    monkeypatch.setattr(shell, "_window_physical_origin",
                        lambda overlay: by_overlay.get(overlay))
    # 建壳期这些读数是真 OS 读数（offscreen = 没有原生窗）。接管之后重算一次几何
    # ——真实机器上原生窗一直存在，`_settle_mixed_cross_screen` 在建壳时就拿到了。
    shell._sync_host_geometry()


def _qrect(rect) -> QRect:
    """矩形归一化成整数 QRect（QRectF 向外取整：宁可多半个像素，不削邻屏边缘）。"""
    return QRect(QRectF(rect).toAlignedRect())


def _activity_of(shell, host) -> list:
    return [(screen.name(), _qrect(rect)) for screen, rect in host.activity]


def _snapshot(shell) -> dict:
    """几何层可逐位比较的公开结果（能力生效 / 回退两态对照用）。"""
    return {
        "hosts": len(shell.hosts()),
        "window": QRect(shell.overlay.geometry()),
        "desktop": QRect(shell._desktop_bounds()),
        "activity_rects": [(screen.name(), _qrect(rect))
                           for screen, rect in shell._activity_rects()],
        "host_activity": [(host.screen.name(), _activity_of(shell, host))
                          for host in shell.hosts()],
    }


def _global_of(shell, sprite) -> QPointF:
    """sprite 左上角在**物理全局**坐标里的位置（契约 §2 的唯一换算）。"""
    host = shell.host_for_sprite(sprite)
    origin, k = shell._window_frame(host.overlay)
    return QPointF(origin.x() + sprite.pos.x() * k,
                   origin.y() + sprite.pos.y() * k)


def _global_body_center(shell, sprite) -> QPointF:
    """身体框中心在**物理全局**坐标里的位置（交接判据用的就是它）。"""
    host = shell.host_for_sprite(sprite)
    origin, k = shell._window_frame(host.overlay)
    body = sprite.body_rect()
    return QPointF(origin.x() + (body.x() + body.width() / 2.0) * k,
                   origin.y() + (body.y() + body.height() / 2.0) * k)


def _throw(shell, sprite, velocity, *, ticks=240, until_screen=None):
    """给这只一个初速并让它自己飞，返回逐拍的物理全局位置轨迹。

    ``until_screen``：落到这块屏就停。甩过缝之后它会继续在两屏之间来回弹，
    "最后一帧停在哪"取决于奇偶拍，不能用来判"过没过缝"——判据取交接那一刻。
    """
    sprite.set_velocity(QPointF(*velocity))
    sprite.interaction_state = INTERACTION_THROWN
    trail = []
    for _ in range(ticks):
        H._tick(shell)
        trail.append(_global_of(shell, sprite))
        if until_screen is not None and shell.host_for_sprite(sprite).screen is until_screen:
            break
        if sprite.interaction_state != INTERACTION_THROWN:
            break
    return trail


# ---------------------------------------------------------------- (a) 全 1 倍双屏
def test_unit_dpr_multi_screen_has_no_object_for_the_capability(
        tmp_path, monkeypatch):
    """全 1 倍双屏：能力没有对象（同窗内本来就自由移动），几何逐位不变。

    这张机器上一张合成窗就铺满整个虚拟桌面，跨屏本来就是同窗内移动——混合 DPI
    的能力在这里没有对象，恒开也**不许**产生任何差别（单窗、可站立域仍是两块屏）。
    """
    a, b = H._two_screens()
    H._install_screens(monkeypatch, a, b)
    shell = H._make_shell(tmp_path / "unit", a, {"allow_cross_screen": True})
    try:
        assert shell._mixed_dpr() is False, "前提：两屏 DPR 相同"
        assert shell._mixed_cross_screen_live() is False, (
            "不是混合 DPR 就没有这条能力")
        shot = _snapshot(shell)
        assert shot["hosts"] == 1, "全 1 倍多屏仍是一张合成窗"
        assert [name for name, _r in shot["activity_rects"]] == ["A", "B"]
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (b) 1x + 2x，副屏在右
def _mixed_right(tmp_path, monkeypatch, *, trustworthy=True):
    """主屏 A 1920×1080@100%（原点 0,0）+ 副屏 B 1920×1080@200%（原点原生 1920,0）。

    ``trustworthy=False``：不接管两张 OS 边界读数（原生窗矩形 / 窗 DPR）——offscreen
    下产品如实报 ``None``，于是换算基准不可信、能力自动回退（契约 §6 第 5 条）。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    shell = _shell(tmp_path, a, monkeypatch, screens=(b,))
    if trustworthy:
        _frames(shell, monkeypatch,
                origins={"A": (0, 0), "B": (1920, 0)},
                scales={"A": 1.0, "B": 2.0})
    return shell, a, b


def test_mixed_dpr_secondary_on_the_right_gets_the_converted_neighbour_rect(
        tmp_path, monkeypatch):
    """副屏在右、1x + 2x：本窗活动区里多出副屏那块矩形，换算按 §3 的算式。

    ``R(B, A) = ((o_B - o_A)/k_A, 宽 w_B*k_B/k_A, 高 h_B*k_B/k_A)``
    = ((1920-0)/1, 1920*2/1, 1040*2/1) = (1920, 0, 3840, 2080)。
    """
    shell, a, b = _mixed_right(tmp_path, monkeypatch)
    try:
        assert shell._mixed_cross_screen_live() is True, "父开关开 + 基准可信 = 能力生效"
        assert [screen.name() for screen, _r in shell._activity_rects()] == ["A", "B"]

        rects = dict((screen.name(), _qrect(rect))
                     for screen, rect in shell._host_rects_in_frame(shell._main_host))
        assert rects["A"] == QRect(0, 0, 1920, 1040), "自己那块屏恒为 (0,0,bounds)"
        assert rects["B"] == QRect(1920, 0, 3840, 2080), (
            "副屏矩形必须经物理基准换算（宽 1920 逻辑 ×2 才是物理宽）")

        host_a = shell.host_for_screen(a)
        assert _activity_of(shell, host_a) == [
            ("A", QRect(0, 0, 1920, 1040)),
            ("B", QRect(1920, 0, 3840, 2080)),
        ], "可站立域要含副屏，否则抛出去只是画到窗外（看不见）"

        assert shell._screen_at_global(QPointF(1500, 500)) is a
        assert shell._screen_at_global(QPointF(2500, 500)) is b, (
            "副屏物理范围内（>1920）必须判给副屏")
    finally:
        H._cleanup(shell)


def test_mixed_dpr_throw_crosses_the_seam_without_a_jump(tmp_path, monkeypatch):
    """副屏在右、1x + 2x：向右甩过缝 → 交给副屏的窗，且物理全局位置连续。

    交接走的是 §2 的物理基准（``_sprite_pos_in``）：逐拍位移不许超过这拍自己的
    行程（超过就是「瞬移」——#354 的实机表现）。
    """
    shell, a, b = _mixed_right(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        assert shell.host_for_sprite(sprite).screen is a

        trail = _throw(shell, sprite, (2400.0, 0.0), until_screen=b)
        assert shell.host_for_sprite(sprite).screen is b, (
            "甩过缝之后必须交给副屏的宿主窗（同一张窗里出不去）")
        assert shell._screen_of_sprite(sprite) is b
        assert _global_body_center(shell, sprite).x() > 1920.0, (
            "身体中心必须真的跨进副屏的物理范围（交接判据就是它）")

        # 逐拍连续：每拍物理位移 ≤ 初速 × dt × 1.5（含吸附容差）
        step_max = 2400.0 * TICK_S * 1.5
        for before, after in zip(trail, trail[1:]):
            assert abs(after.x() - before.x()) <= step_max, (
                f"过缝那一拍瞬移了：{before.x():.1f} → {after.x():.1f}")
            assert abs(after.y() - before.y()) <= step_max, (
                f"过缝那一拍纵向瞬移了：{before.y():.1f} → {after.y():.1f}")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (c) 1x + 1.25x，副屏在左
def test_mixed_dpr_secondary_on_the_left_keeps_the_negative_origin(
        tmp_path, monkeypatch):
    """副屏在左、1x + 1.25x：负原点与 1.25 的换算都要对（#310 的坑）。

    布局按 Windows 实机口径建模：左侧 1920×1080@125% 的屏原生原点 ``(-1920,0)``，
    Qt 报的逻辑宽高是 ``1536×864``（= 原生/1.25）；主屏 100% 的原点是 ``(0,0)``。
    ``R(B, A) = ((-1920-0)/1, 0, 1536*1.25/1, 864*1.25/1) = (-1920, 0, 1920, 1080)``
    ——只有走物理基准才会得到这块矩形；按逻辑矩形直接拼会短 384px（#310 的洞）。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((-1920, 0, 1536, 864), (-1920, 0, 1536, 864),
                     dpr=1.25, name="B")
    shell = _shell(tmp_path, a, monkeypatch, screens=(b,))
    try:
        _frames(shell, monkeypatch,
                origins={"A": (0, 0), "B": (-1920, 0)},
                scales={"A": 1.0, "B": 1.25})
        assert shell._mixed_cross_screen_live() is True

        rects = dict((screen.name(), _qrect(rect))
                     for screen, rect in shell._host_rects_in_frame(shell._main_host))
        assert rects["B"] == QRect(-1920, 0, 1920, 1080), (
            "负原点屏：x 保持负号，宽高按 k_B/k_A 换成物理口径")

        host_a = shell.host_for_screen(a)
        assert [(name, QRect(rect)) for name, rect in _activity_of(shell, host_a)] == [
            ("A", QRect(0, 0, 1920, 1040)),
            ("B", QRect(-1920, 0, 1920, 1080)),
        ]
        assert shell._screen_at_global(QPointF(-900, 400)) is b, (
            "负原点屏的物理范围（x<0）必须判给副屏")

        sprite = shell.sprite
        sprite.set_pos(QPointF(60.0, 400.0))
        H._hittable(sprite)
        _throw(shell, sprite, (-2400.0, 0.0), until_screen=b)
        assert shell.host_for_sprite(sprite).screen is b, (
            "向左甩过缝：负原点屏同样要能接住这只")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (d) 2x + 1.5x
def test_mixed_dpr_both_screens_scaled_convert_with_each_window_dpr(
        tmp_path, monkeypatch):
    """两块屏都不是 1 倍（2x + 1.5x）：两端各用自己的窗 DPR 换算。

    主屏 A：原生 3840×2160 @2x → 逻辑 1920×1080，原点 (0,0)；
    副屏 B：原生 2880×1620 @1.5x → 逻辑 1920×1080，原生原点 (3840,0)。
    ``R(B, A) = ((3840-0)/2, 0, 1920*1.5/2, 1040*1.5/2) = (1920, 0, 1440, 780)``
    ——分母是**源窗**的 DPR，不是 1、也不是目标屏的 DPR。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), dpr=2.0, name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=1.5, name="B")
    shell = _shell(tmp_path, a, monkeypatch, screens=(b,))
    try:
        _frames(shell, monkeypatch,
                origins={"A": (0, 0), "B": (3840, 0)},
                scales={"A": 2.0, "B": 1.5})
        assert shell._mixed_cross_screen_live() is True

        rects = dict((screen.name(), _qrect(rect))
                     for screen, rect in shell._host_rects_in_frame(shell._main_host))
        assert rects["B"] == QRect(1920, 0, 1440, 780)

        host_a = shell.host_for_screen(a)
        assert _activity_of(shell, host_a)[1] == ("B", QRect(1920, 0, 1440, 780))
        assert shell._screen_at_global(QPointF(2000, 400)) is b

        # 跨屏落点按"目标屏内同一相对位置"，且物理上真的落在副屏里
        sprite = shell.sprite
        sprite.set_pos(QPointF(1500.0, 400.0))
        H._hittable(sprite)
        before = shell._body_ratio(
            sprite, shell._screen_rect(shell._screen_of_sprite(sprite)))
        assert shell.move_sprite_to_screen(sprite, b) is True
        assert shell.host_for_sprite(sprite).screen is b
        after = shell._body_ratio(sprite, shell._screen_rect(b))
        assert after[0] == pytest.approx(before[0], abs=0.02)
        assert after[1] == pytest.approx(before[1], abs=0.02)
        physical = _global_of(shell, sprite)
        assert physical.x() > 3840.0, (
            f"落点必须在副屏的物理范围里（>3840），实际 {physical.x():.1f}")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (e) 换算量缺失 → 回退
def test_capability_falls_back_when_the_native_rect_is_unavailable(
        tmp_path, monkeypatch, caplog):
    """非 macOS 拿不到原生窗口矩形 → 立刻回退「只留启动屏」+ 一条说清原因的提示。

    Windows 的逻辑桌面是「屏的孤岛」（负原点屏的原生 x + 逻辑宽高，#310）：没有
    原生矩形就没有可信的跨窗换算，此时允许跨屏 = 静默把宠放到错位置。回退后的
    活动区必须与回退态逐位相同，而且甩不过缝（宠不会画到窗外看不见的地方）。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    H._install_screens(monkeypatch, a, b)
    # 不接管 `_window_physical_origin`：offscreen 下没有原生窗，产品如实报 None
    with caplog.at_level(logging.INFO):
        shell = H._make_shell(tmp_path, a, {"allow_cross_screen": True})
    try:
        assert shell._mixed_dpr() is True, "前提：缩放不一致"
        assert shell._active_multi() is True, "前提：每屏一窗（#307 的正解）"
        assert shell._mixed_cross_screen_live() is False, (
            "拿不到物理基准就必须回退")
        assert [screen.name() for screen, _r in shell._activity_rects()] == ["A"], (
            "回退 = 只留启动那块屏（与今天逐位一致）")
        host_a = shell.host_for_screen(a)
        assert _activity_of(shell, host_a) == [("A", QRect(0, 0, 1920, 1040))], (
            "宿主活动区不许含没把握换算的屏")

        texts = "\n".join(record.getMessage() for record in caplog.records)
        assert "暂不支持跨屏" in texts, f"必须有说清原因的提示：{texts!r}"
        assert "仍只留在启动那块屏" in texts

        sprite = shell.sprite
        sprite.set_pos(QPointF(1700.0, 400.0))
        H._hittable(sprite)
        _throw(shell, sprite, (2400.0, 0.0))
        assert shell.host_for_sprite(sprite).screen is a, (
            "回退态下甩不过缝：宠留在自己那块屏（不会画到窗外）")
        body = sprite.body_rect()
        assert QRect(host_a.bounds).contains(QRect(body)), "身体必须还在本屏活动区里"
    finally:
        H._cleanup(shell)


def test_a_leftover_false_in_an_old_config_no_longer_turns_the_capability_off(
        tmp_path, monkeypatch):
    """老配置里残留 ``allow_cross_screen_mixed_dpr: false`` 不再关掉这条能力。

    试验开关在 4.5 收口删除（2026-11-30）：键与默认值还留在配置 schema 里，只为
    不丢旧用户的值，但**零读点**。已装用户的盘上写着 false，如果它还能关掉能力，
    "改成常开"就等于对老用户没生效——所以这条钉的是"读它但不认它"。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    H._install_screens(monkeypatch, a, b)
    shell = H._make_shell(tmp_path, a, {
        "allow_cross_screen": True,
        "allow_cross_screen_mixed_dpr": False,   # 老配置的残留值
    })
    try:
        _frames(shell, monkeypatch,
                origins={"A": (0, 0), "B": (1920, 0)},
                scales={"A": 1.0, "B": 2.0})
        assert shell._mixed_dpr() is True, "前提：缩放不一致"
        assert shell._active_multi() is True, "前提：每屏一窗"
        assert shell._mixed_cross_screen_live() is True, (
            "残留的 false 不再有否决权：基准可信就该生效")
        host_a = shell.host_for_screen(a)
        assert _activity_of(shell, host_a) == [
            ("A", QRect(0, 0, 1920, 1040)),
            ("B", QRect(1920, 0, 3840, 2080)),
        ], "可站立域必须含副屏那块（与能力生效时逐位相同）"
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (e2) 一次性说明只打一次
def test_the_cross_screen_notice_is_logged_once_per_process(tmp_path, monkeypatch, caplog):
    """回落说明是**一次性**日志：建壳 + 反复重算几何 + 反复收口，都只许留一条记录。

    这不是"日志好不好看"，而是用户报障时要找的第一句话有没有被淹掉：
    ``_notice_mixed_cross_screen`` 靠 ``_mixed_cross_screen_logged`` 闩住自己，闩一旦
    失效，每次缩放变化/屏变化都会再灌一条「这台机器的缩放组合暂不支持跨屏」——真机上
    重复几十次就等于没有。同时钉住**记录里含回落原因**：只说"不支持"而不说"仍只留在
    启动那块屏"，这一次说清楚它为什么没生效。

    三个触发点都是产品真实路径：``pet/screen_host/hosts.py::ScreenHosts._settle_mixed_cross_screen``、
    ``pet/screen_host/geometry.py::ScreenGeometry._sync_host_geometry`` 的两个分支。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    H._install_screens(monkeypatch, a, b)
    # 不接管 `_window_physical_origin`：offscreen 下产品如实报 None ⇒ 走回落那一支，
    # 这样记录里才该带回落原因（生效那一支的文案不带"暂不支持"）。
    with caplog.at_level(logging.INFO):
        shell = H._make_shell(tmp_path, a, {"allow_cross_screen": True})
    try:
        def notices() -> list:
            return [record for record in caplog.records
                    if "暂不支持跨屏" in record.getMessage()]

        first = notices()
        assert len(first) == 1, (
            "建壳期只该留一条一次性说明，实际 "
            f"{len(first)} 条：{[r.getMessage() for r in first]}"
        )
        assert "仍只留在启动那块屏" in first[0].getMessage(), (
            f"回落记录必须含回落原因：{first[0].getMessage()!r}")
        assert first[0].levelno == logging.WARNING, "回落不是 info 级的正常态"

        # 真实重算路径跑三轮：几何同步（geometry.py 的两个调用点）+ 建壳收口 + 直调。
        for _ in range(3):
            shell._sync_host_geometry()
            shell._settle_mixed_cross_screen()
            shell._notice_mixed_cross_screen()
        assert shell._mixed_cross_screen_logged is True, "闩没置上 ⇒ 每次几何变化都会再打一条"
        again = notices()
        assert len(again) == 1, (
            f"同一进程内重复触发只许一条记录，实际 {len(again)} 条："
            f"{[r.getMessage() for r in again]}"
        )
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (f) 用户报告的真实布局（#361）
# 上面几例的副屏都紧贴本屏（缝宽 0）。issue #361 那台机器不是：主屏与副屏之间隔着
# **1280px 没有显示器的空洞**，用户的观感是「有一堵看不见的墙」。契约 §5 只承诺
# 「左右墙 = 并集外接（过缝通行）」——这一组把那句话在真实布局上钉成可执行的事实，
# 并划出本版**不**覆盖的那一半（溜达）。

MAIN_PHYS = QRect(0, 0, 2560, 1440)
SEC_PHYS = QRect(3840, 0, 1920, 1080)


def _reported_layout(tmp_path, monkeypatch, *, trustworthy=True):
    """issue #361 的现场：主 2560×1440@150%（原生原点 0,0）+ 副 1920×1080@100%
    （原生原点 3840,0）。Qt 逻辑宽高 = 物理 / 该屏 DPR，故主屏报 1706×960。

    ``trustworthy=False``：不接管原生窗矩形（换算基准不可信）⇒ 能力自动回退成
    「只留启动那块屏」，用来钉住那堵"看不见的墙"仍在（契约 §6 第 5 条、§7）。
    """
    a = H.FakeScreen((0, 0, 1706, 960), (0, 0, 1706, 920), dpr=1.5, name="MAIN")
    b = H.FakeScreen((3840, 0, 1920, 1080), (3840, 0, 1920, 1040), name="SEC")
    shell = _shell(tmp_path, a, monkeypatch, screens=(b,))
    if trustworthy:
        _frames(shell, monkeypatch,
                origins={"MAIN": (0, 0), "SEC": (3840, 0)},
                scales={"MAIN": 1.5, "SEC": 1.0})
    return shell, a, b


def _on_a_display(point) -> bool:
    """这个物理全局点落在真有显示器的范围内（屏间空洞与屏外都不算）。"""
    x, y = int(point.x()), int(point.y())
    return MAIN_PHYS.contains(x, y) or SEC_PHYS.contains(x, y)


def _throw_trail(shell, sprite, velocity, *, ticks=400, until_screen=None):
    """给一个初速让它自己飞，逐拍记 ``(宿主屏名, 身体中心物理坐标, 本地速度)``。

    判据取「落到这块屏就停」：过缝之后它还会在两屏之间来回弹，最后一拍停在哪
    取决于奇偶拍，不能拿来判「过没过缝」。
    """
    sprite.set_velocity(QPointF(*velocity))
    sprite.interaction_state = INTERACTION_THROWN
    rows = []
    for _ in range(ticks):
        H._tick(shell)
        rows.append((shell.host_for_sprite(sprite).screen.name(),
                     _global_body_center(shell, sprite),
                     QPointF(sprite.velocity)))
        if until_screen is not None and shell.host_for_sprite(sprite).screen is until_screen:
            break
        if sprite.interaction_state != INTERACTION_THROWN:
            break
    return rows


def test_reported_layout_throw_crosses_the_1280px_void(tmp_path, monkeypatch):
    """#361 的现场：向右甩必须飞过 1280px 空洞、落到副屏，且过缝那拍位置连续。

    可站立域里副屏那块是 ``R(SEC, MAIN) = ((3840-0)/1.5, 0, 1920*1.0/1.5, 1040/1.5)
    = (2560, 0, 1280, 693)``——它离本屏右缘（1706）还有 854px 的空洞。甩出去的身体
    只要能进这块矩形，``_place_sprite_in_physical_screen`` 就按同一基准把它交给副屏
    那张窗；没有这块矩形，抛掷只会在 1706 处反弹，那就是用户报的「看不见的墙」。
    """
    shell, a, b = _reported_layout(tmp_path, monkeypatch)
    try:
        assert shell._mixed_cross_screen_live() is True
        assert _activity_of(shell, shell.host_for_screen(a)) == [
            ("MAIN", QRect(0, 0, 1706, 920)),
            ("SEC", QRect(2560, 0, 1280, 694)),
        ], "可站立域必须横跨那块 854px 的屏间空洞"

        sprite = shell.sprite
        sprite.set_pos(QPointF(1200.0, 500.0))
        H._hittable(sprite)
        rows = _throw_trail(shell, sprite, (3600.0, 0.0), until_screen=b)
        assert shell.host_for_sprite(sprite).screen is b, (
            "甩过 1280px 空洞之后必须交给副屏的宿主窗（同一张窗里出不去）")

        seam = [i for i in range(1, len(rows)) if rows[i][0] != rows[i - 1][0]]
        assert seam, "整段飞行没有换过窗"
        i = seam[0]
        assert (rows[i - 1][0], rows[i][0]) == ("MAIN", "SEC"), (
            f"第一次换窗必须是主屏 → 副屏，实际 {rows[i - 1][0]} → {rows[i][0]}")
        center = rows[i][1]
        assert SEC_PHYS.contains(int(center.x()), int(center.y())), (
            "交接判据是身体中心的物理坐标，它必须真的落进副屏范围")

        # 逐拍连续：每拍物理位移 ≤ 初速 × 本窗 DPR × dt × 1.5（含吸附容差）
        step_max = 3600.0 * 1.5 * TICK_S * 1.5
        for before, after in zip(rows, rows[1:]):
            assert abs(after[1].x() - before[1].x()) <= step_max, (
                f"过缝那一拍横向瞬移了：{before[1].x():.1f} → {after[1].x():.1f}")
            assert abs(after[1].y() - before[1].y()) <= step_max, (
                f"过缝那一拍纵向瞬移了：{before[1].y():.1f} → {after[1].y():.1f}")

        # 速度口径：换窗**不**改本地速度（见下面那条契约说明）
        assert rows[i][2].x() == pytest.approx(rows[i - 1][2].x(), rel=0.05), (
            "换窗把本地速度改了：跨屏的物理速度按 k 比例变化是刻意的（逻辑像素"
            "是跨屏不变量），但换窗这一刻不许再额外缩放一次")
        assert rows[i][2].x() > 0, "前提：仍在向右飞"
    finally:
        H._cleanup(shell)


def test_reported_layout_without_a_trustworthy_basis_is_still_the_invisible_wall(
        tmp_path, monkeypatch):
    """换算基准不可信 = 4.4.0 的行为：同一布局甩过去撞墙（兜底一字未改）。

    这就是 issue #361 的现象本身，如今它只在回退态出现。它与上一条是同一份现场
    的两态：能力一旦退回「mixed 过滤照旧丢弃非家屏」，上一条红在这里（本条的断言
    即那条的反面）。兜底是硬约束——拿不到可信坐标就把宠收回启动屏，绝不放到看不见
    的地方。
    """
    shell, a, b = _reported_layout(tmp_path, monkeypatch, trustworthy=False)
    try:
        assert shell._mixed_cross_screen_live() is False
        assert [screen.name() for screen, _r in shell._activity_rects()] == ["MAIN"]
        host_a = shell.host_for_screen(a)
        assert _activity_of(shell, host_a) == [("MAIN", QRect(0, 0, 1706, 920))], (
            "回退时可站立域只有启动那块屏")

        sprite = shell.sprite
        sprite.set_pos(QPointF(1200.0, 500.0))
        H._hittable(sprite)
        rows = _throw_trail(shell, sprite, (3600.0, 0.0), ticks=240)
        assert {name for name, _center, _v in rows} == {"MAIN"}, (
            "回退态下一帧都不许跨到副屏的窗")
        assert shell.host_for_sprite(sprite).screen is a
        body = sprite.body_rect()
        assert QRect(host_a.bounds).contains(QRect(body)), (
            "甩不过去时身体仍在自家屏的活动区里（不会画到窗外）")
    finally:
        H._cleanup(shell)


def test_landing_inside_the_void_is_snapped_back_onto_a_display(tmp_path, monkeypatch):
    """落点落在两屏之间的空洞里 → 静止前被吸回真有显示器的屏。

    轻甩（140 逻辑 px/s）的身体会落在那 1280px 的空洞里；抛掷控制器的
    ``_snap_into_screen_if_needed`` 必须把它收回最近那块屏，否则用户看到的是
    「甩进两屏之间的空白就消失了」。
    """
    shell, a, b = _reported_layout(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(1690.0, 300.0))
        H._hittable(sprite)
        rows = _throw_trail(shell, sprite, (140.0, 0.0), ticks=900)
        assert sprite.interaction_state == INTERACTION_NORMAL, "900 拍内必须落地静止"
        center = rows[-1][1]
        assert _on_a_display(center), (
            f"落地后停在没显示器的地方（物理 {center.x():.0f},{center.y():.0f}）")
        host = shell.host_for_sprite(sprite)
        body_center = QPointF(sprite.body_rect().center())
        assert any(QRectF(rect).contains(body_center) for _screen, rect in host.activity), (
            "落地后身体中心必须在宿主的活动区矩形里")
    finally:
        H._cleanup(shell)


def test_resting_on_the_seam_does_not_ping_pong_between_hosts(tmp_path, monkeypatch):
    """身体中心刚过缝、宿主还是主屏：只许交出去一次，之后不许再来回移交。

    「每只每拍只判一次」是 AGENTS 里那条长期约束的直接推论：按宿主嵌套遍历会让
    刚交出去的那只在目标宿主里再判一次，身体骑缝时两拍一次 A→B→A，位置被
    ``add_sprite`` 之后的单矩形钳回窗边（用户看到的是过缝瞬移）。
    """
    shell, a, b = _reported_layout(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        H._hittable(sprite)
        body = sprite.body_rect()
        target_local_cx = (3840.0 + 3.0) / 1.5   # 物理：刚过缝 3px 对应的本地中心
        sprite.set_pos(QPointF(
            sprite.pos.x() + (target_local_cx - body.center().x()), sprite.pos.y()))
        assert shell.host_for_sprite(sprite).screen is a, "前提：身体过缝、宿主仍是主屏"
        assert _global_body_center(shell, sprite).x() > 3840.0, (
            "前提：身体中心真的落在副屏的物理范围里（可站立域已跨缝）")

        ticks = []
        real = shell._place_sprite_in_physical_screen

        def counting(target, host=None, **kwargs):
            ticks[-1].append(id(target))
            return real(target, host, **kwargs)

        monkeypatch.setattr(shell, "_place_sprite_in_physical_screen", counting)
        hosts = []
        for _ in range(30):
            ticks.append([])
            H._tick(shell)
            hosts.append(shell.host_for_sprite(sprite).screen.name())
        assert max(len(t) for t in ticks) == 1, (
            f"同一拍里这只被评估了多次（跨缝时会来回移交）：{[len(t) for t in ticks]}")

        flips = [i for i in range(1, len(hosts)) if hosts[i] != hosts[i - 1]]
        assert len(flips) <= 1, f"缝上静止却来回移交：{hosts}"
        if flips:
            assert (hosts[flips[0] - 1], hosts[flips[0]]) == ("MAIN", "SEC")
            assert set(hosts[flips[0]:]) == {"SEC"}, f"交出去又被抢回来：{hosts}"
    finally:
        H._cleanup(shell)


def _roam_targets(shell, sprite, count, *, seed=7):
    """让行为层真跑 ``count`` 次移动计划，返回每次的落点（窗口局部坐标）。

    直接驱动 ``_plan_move``（"目标生成"就是这一条），不赌状态机自己的掷骰：
    随机源注入定种子，40 次里每一次要过缝的概率都算得出来。
    """
    behavior = shell.host_for_sprite(sprite).behavior
    behavior.rng = random.Random(seed)
    behavior.tick([sprite], TICK_S)          # 建立状态表
    st = behavior._states[sprite]
    cats = behavior._categories(sprite.library)
    targets = []
    for _ in range(count):
        if not behavior._plan_move(sprite, st, cats):
            continue
        target = st.move_target
        if target is None and st.pending_move:
            target = st.pending_move["target"]
        if target is not None:
            targets.append(QPointF(target))
    return targets


def _body_center(behavior, sprite, target) -> QPointF:
    """计划落点对应的**身体中心**（窗口局部坐标）：判"落在哪块屏"用的是它。"""
    off_x, off_y, body_w, _body_h = behavior._body_geometry(sprite)
    return QPointF(target.x() + off_x + body_w / 2.0, target.y() + off_y)


def _place_body_center(sprite, behavior, center_x: float, top_y: float) -> None:
    """把这只的身体中心放到 ``center_x``（窗口局部坐标），其余不变。"""
    off_x, _off_y, body_w, _body_h = behavior._body_geometry(sprite)
    sprite.set_pos(QPointF(center_x - off_x - body_w / 2.0, top_y))


def test_idle_roaming_never_crosses_the_seam_in_any_topology(tmp_path, monkeypatch):
    """自主移动（溜达）**不**跨屏：任何多屏拓扑下都不过缝（#361② 的边界）。

    溜达的可达域 = ``ScreenHost.behavior.bounds_for`` → ``PetSprite.standing_rect()``
    （多矩形域里离身体最近的那一块）= **自己那块屏**。放开整桌面并集会让漫游目标
    落进没有显示器的带里，所以这一口径不许变。

    这条边界与跨屏方向**相反的那一半**：拖拽/抛掷是用户动作、必须过缝（本文件
    ``test_reported_layout_throw_crosses_the_1280px_void``、
    ``test_mixed_dpr_throw_crosses_the_seam_without_a_jump`` 钉住那一侧），自主移动
    不许过缝（本条 + 上面那些一起构成双向守卫）。这是原先就定下的范围边界
    （``.scratch/45-release/fragments/inv-361.md`` §「风险与未覆盖」②：溜达不跨屏
    不是 #361 的残留 bug），所以这一半保持"本版范围外"，不要被当成残留 bug 补回来。

    两种拓扑各钉一次：

    - issue #361 的现场（主副之间 854px 空洞）：运动域仍是自己那块 1706×920；
    - 全 1 倍并列双屏（单窗，缝宽 0）：运动域仍是自己那块 1920×1040。这一种最容易
      出事——一张窗就覆盖整个桌面，落点只要不由本屏矩形给出就会走到隔壁，所以把它
      钉成"身体贴到缝前连跑 40 次计划，一个落点都不许过缝"（总开关**开着**也一
      个都不许有，自主移动与那个开关无关）。
    """
    shell, a, b = _reported_layout(tmp_path, monkeypatch)
    try:
        sprite = shell.sprite
        host = shell.host_for_sprite(sprite)
        assert len(sprite._clamp_rects) == 2, "前提：可站立域已含邻屏那块"
        assert QRectF(sprite.standing_rect()) == QRectF(0, 0, 1706, 920)
        assert host.behavior._bounds_of(sprite) == QRect(
            0, 0, 1706, 920), "溜达的单矩形边界仍是自己那块屏"
        # 贴到缝前再规划：真能过缝的形态下也一个落点都不许过缝
        _place_body_center(sprite, host.behavior, 1600.0, 300.0)
        own = QRectF(host.behavior._bounds_of(sprite))
        targets = _roam_targets(shell, sprite, 40)
        assert targets, "前提：至少要有落点，否则这条断言是空转"
        centers = [_body_center(host.behavior, sprite, target) for target in targets]
        assert all(own.contains(center) for center in centers), (
            f"自主移动越过了缝：{[c for c in centers if not own.contains(c)]}")
    finally:
        H._cleanup(shell)

    unit_a, unit_b = H._two_screens()
    H._install_screens(monkeypatch, unit_a, unit_b)
    shell = H._make_shell(tmp_path / "unit", unit_a, {"allow_cross_screen": True})
    try:
        sprite = shell.sprite
        host = shell.host_for_sprite(sprite)
        assert len(sprite._clamp_rects) == 2, "对照：单窗多屏的可站立域同样两块"
        assert host.behavior._bounds_of(sprite) == QRect(
            0, 0, 1920, 1040), "单矩形边界不变"
        _place_body_center(sprite, host.behavior, 1900.0, 300.0)
        own = QRectF(host.behavior._bounds_of(sprite))
        targets = _roam_targets(shell, sprite, 40)
        assert targets, "前提：至少要有落点"
        centers = [_body_center(host.behavior, sprite, target) for target in targets]
        assert all(own.contains(center) for center in centers), (
            f"单窗多屏下自主移动越过了缝（总开关开着也不许）："
            f"{[c for c in centers if not own.contains(c)]}")
    finally:
        H._cleanup(shell)


# ---------------------------------------------------------------- (g) 探头边界 = 同一套换算基准
# 边缘探头世界吃的那块矩形（``_probe_bounds``）语义是「**整张虚拟桌面**换算到本窗
# 局部」：窗的左缘若落在缝上，那不是屏幕边缘，宠不该在那儿探头/贴边。它此前用
# ``_virtual_work_area()``（各屏 ``availableGeometry()`` 的**逻辑**并集）减本窗的
# 逻辑原点算出来 —— 混合 DPI 下这就是把"屏的孤岛"当连续平面（#310）：并集本身
# 不是一块平面，减完既没按本窗 DPR 收放，也和 ``_host_rects_in_frame`` 那套唯一
# 基准对不上。下面把「唯一基准」钉成可执行事实，并钉住它对用户可见的那一面。

def _probe_of(shell, host) -> QRect:
    return QRect(shell._probe_bounds(host))


def _converted_union(shell, host) -> QRect:
    """本窗局部坐标下的整张虚拟桌面 = 各屏按契约 §3 换算后取并集。"""
    rects = [_qrect(rect) for _screen, rect in shell._host_rects_in_frame(host)]
    assert rects, "前提：至少有一块屏"
    union = rects[0]
    for rect in rects[1:]:
        union = union.united(rect)
    return union


def _layout_mixed_left(tmp_path, monkeypatch):
    """1x + 1.25x、副屏在左（负原点屏）——与 (c) 同一布局，提成可参数化的构造器。"""
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((-1920, 0, 1536, 864), (-1920, 0, 1536, 864),
                     dpr=1.25, name="B")
    shell = _shell(tmp_path, a, monkeypatch, screens=(b,))
    _frames(shell, monkeypatch,
            origins={"A": (0, 0), "B": (-1920, 0)},
            scales={"A": 1.0, "B": 1.25})
    return shell, a, b


def _layout_both_scaled(tmp_path, monkeypatch):
    """2x + 1.5x（两块屏都不是 1 倍）——与 (d) 同一布局。"""
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), dpr=2.0, name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=1.5, name="B")
    shell = _shell(tmp_path, a, monkeypatch, screens=(b,))
    _frames(shell, monkeypatch,
            origins={"A": (0, 0), "B": (3840, 0)},
            scales={"A": 2.0, "B": 1.5})
    return shell, a, b


@pytest.mark.parametrize("layout", [_mixed_right, _layout_mixed_left,
                                    _layout_both_scaled, _reported_layout],
                         ids=["right-1x2x", "left-1x1.25x", "both-2x1.5x",
                              "reported-void"])
def test_probe_bounds_is_the_converted_desktop_union(layout, tmp_path, monkeypatch):
    """每张窗的探头域必须等于「各屏按 §3 换算到本窗局部」的并集（唯一基准）。

    旧算法（逻辑并集 − 逻辑原点）在 1x+2x 的副屏在右布局上实测把主屏的右缘算在
    ``3840``：那是副屏**正中**，不是任何屏的边缘；同一布局里副窗的左缘则被算到
    ``-1920``（真实值是主屏左缘的 ``-960``）。多出的/短掉的都是"无显示器"的地方，
    于是探头在屏中间就会触发。
    """
    shell, *_screens = layout(tmp_path, monkeypatch)
    try:
        assert len(shell.hosts()) >= 2, "前提：每屏一窗"
        for host in shell.hosts():
            want = _converted_union(shell, host)
            got = _probe_of(shell, host)
            assert got == want, (
                f"{host.screen.name()} 的探头域不是按换算基准算的："
                f"得到 {got.getRect()}，应为 {want.getRect()}")
    finally:
        H._cleanup(shell)


def test_a_pet_in_the_middle_of_the_neighbour_screen_is_not_at_an_edge(
        tmp_path, monkeypatch):
    """探头域的右缘必须落在整张桌面的外缘，不能落在邻屏中间。

    用户可见的那一面：宠被甩到副屏、停在副屏**正中**时，探头判 ``edge_side_at_rest``
    必须给 ``None``。旧算法（主屏右缘算在本地 3840）会让副屏正中那一段被当成"贴右
    缘"——它在屏中间就开始探头/拉直，而那里离真正的边缘还有半块屏。
    """
    shell, a, b = _mixed_right(tmp_path, monkeypatch)
    try:
        assert shell._mixed_cross_screen_live() is True, "前提：换算可信、能力生效"
        sprite = shell.sprite
        host_a = shell.host_for_screen(a)
        assert host_a is shell.host_for_sprite(sprite), "前提：这只归主屏那张窗"

        # 本地 3900 = 物理 3900：副屏占物理 1920..5760，这是它的正中
        sprite.set_pos(QPointF(3900.0, 400.0))
        center = _global_body_center(shell, sprite)
        assert 1920.0 < center.x() < 5760.0, (
            f"前提：身体中心落在副屏的物理范围里，实际 {center.x():.0f}")

        side = edge_side_at_rest(sprite, shell._probe_bounds(host_a))
        assert side is None, (
            f"身体在副屏正中却判成贴边（{side}）：探头域右缘 "
            f"{shell._probe_bounds(host_a).right()} 必须等于桌面外缘 "
            f"{_converted_union(shell, host_a).right()}")

        # 反证：真的贴到桌面外缘时照旧判得出来（不是"把边也算没了"）
        sprite.set_pos(QPointF(0.0, 400.0))
        assert edge_side_at_rest(sprite, shell._probe_bounds(host_a)) == "left", (
            "主屏左缘是桌面外缘，贴上去必须仍然判成 left")
    finally:
        H._cleanup(shell)


def test_single_window_probe_bounds_is_still_the_window_itself(tmp_path, monkeypatch):
    """单窗形态（全 1 倍多屏）逐位不变：探头域就是这张窗（铺满整个虚拟桌面）。"""
    a, b = H._two_screens()
    H._install_screens(monkeypatch, a, b)
    shell = H._make_shell(tmp_path, a, {"allow_cross_screen": True})
    try:
        assert shell._active_multi() is False, "前提：全 1 倍双屏仍是一张合成窗"
        host = shell.hosts()[0]
        assert _probe_of(shell, host) == QRect(host.bounds)
        assert sorted(screen.name() for screen, _r in host.activity) == ["A", "B"]
    finally:
        H._cleanup(shell)


def test_probe_bounds_in_the_fallback_state_keeps_the_outer_edges(
        tmp_path, monkeypatch):
    """换算基准不可信（回退态）：桌面外缘照旧判得出来，缝照旧**不**算边缘。

    这条是"兜底不走样"的可执行形式：宠真正走得到的范围（= 自己那块屏）里那两条
    判据一个都不许变——真正的桌面外缘仍然是边，与邻屏相接的缝仍然不是边（否则宠
    会在自己窗的右缘探头/被拉直）。探头域与能力是否生效无关，回退态也照样要完整。
    """
    shell, a, b = _mixed_right(tmp_path, monkeypatch, trustworthy=False)
    try:
        assert shell._mixed_cross_screen_live() is False, "前提：基准不可信、能力回退"
        host_a = shell.host_for_screen(a)
        probe = shell._probe_bounds(host_a)
        assert QRect(probe).contains(QRect(host_a.bounds)), (
            "探头域必须覆盖整张窗（自己那块屏的可站立域）")

        sprite = shell.sprite
        sprite.set_pos(QPointF(0.0, 400.0))
        assert edge_side_at_rest(sprite, probe) == "left", "桌面外缘（主屏左缘）仍是边"

        body = sprite.body_rect()
        sprite.set_pos(QPointF(float(host_a.bounds.right() - body.width() + 1), 400.0))
        assert sprite.body_rect().right() == host_a.bounds.right(), "前提：身体贴本窗右缘"
        assert edge_side_at_rest(sprite, probe) is None, (
            "本窗右缘是与邻屏相接的缝，不是屏幕边缘")
    finally:
        H._cleanup(shell)


def _frames_before_build(monkeypatch, *, origins, scales):
    """接管两张 OS 边界读数（``_frame_basis`` 的两个输入）在**建壳之前**。

    建壳期第一张宿主窗会比后面的窗早存在，探头域要能拿到与运行期同一套基准
    （真实机器上原生窗一直存在；offscreen 没有原生窗，只能接管）。
    """
    from pet.overlay_shell import OverlayShell

    monkeypatch.setattr(
        OverlayShell, "_window_physical_origin",
        staticmethod(lambda overlay: QPoint(*origins[overlay.screen.name()])))
    monkeypatch.setattr(
        OverlayShell, "_window_scale",
        staticmethod(lambda overlay: float(scales[overlay.screen.name()])))


def test_probe_bounds_are_complete_as_soon_as_the_last_host_exists(
        tmp_path, monkeypatch):
    """全部宿主就位那一刻，每张窗的探头域就得是完整的桌面并集。

    建第一张宿主（家屏）时别的窗还不存在——初始化只能看到已有宿主，探头域会短
    一块，而"前面那块屏的后半段"正是过缝通行区所在。单窗形态下不存在这个时间
    窗（一张窗就是整张桌面），所以这条只在每屏一窗时有对象。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    H._install_screens(monkeypatch, a, b)
    _frames_before_build(monkeypatch, origins={"A": (0, 0), "B": (1920, 0)},
                         scales={"A": 1.0, "B": 2.0})
    shell = H._make_shell(tmp_path, a, {"allow_cross_screen": True})
    try:
        assert len(shell.hosts()) == 2, "前提：每屏一窗"
        for host in shell.hosts():
            want = _converted_union(shell, host)
            got = _probe_of(shell, host)
            assert got == want, (
                f"{host.screen.name()} 的探头域在第一拍就不完整："
                f"得到 {got.getRect()}，应为 {want.getRect()}")
    finally:
        H._cleanup(shell)
