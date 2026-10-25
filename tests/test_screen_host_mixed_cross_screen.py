# -*- coding: utf-8 -*-
"""混合 DPI 跨屏（issue #360/#361）：契约的执行切片（纯逻辑，不需要真双屏）。

契约正文见 ``docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md``。本文件钉住其中
可机器判定的部分：

1. **全 1 倍多屏**：试验开关开着也与今天逐位一致（这张窗覆盖整个虚拟桌面，
   跨屏本来就没有障碍，新能力没有对象）；
2. **1x + 2x、副屏在右**：能力生效时需要多出「副屏换算到本窗」的那块矩形，
   人话就是抛出去能过缝、交接后落点连续；
3. **1x + 1.25x、副屏在左（负原点屏）**：负号与换算后的宽高都要对（#310 的
   混合坐标系就是在这里出错的）；
4. **2x + 1.5x（两块屏都不是 1 倍）**：两端各用自己的窗 DPR 换算；
5. **换算所需的量缺失**（非 macOS 拿不到原生窗口矩形）：立刻回退成今天的
   「只留启动屏」并留一条说清原因的提示，**不许静默把宠放到错位置**。

**本机没有混合缩放的物理双屏**：这里全部是假屏 + 只有 OS 边界（原生窗口矩形、
窗 DPR）被接管，产品代码走的是真路径。真实可见/可点仍待用户在双屏上实测
（契约 §9）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import logging

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF

pytestmark = pytest.mark.usefixtures("non_macos_overlay_topology")

import tests.test_overlay_hosts_multiscreen as H
from pet.pet_sprite import INTERACTION_THROWN

TICK_S = 1 / 60.0


# ---------------------------------------------------------------- 装配与取证
def _shell(tmp_path, screen, monkeypatch, *, experimental, screens=(), values=None):
    """建壳：假屏枚举 + 真 OverlayShell（``allow_cross_screen`` 恒开）。"""
    H._install_screens(monkeypatch, screen, *screens)
    merged = {"allow_cross_screen": True,
              "allow_cross_screen_mixed_dpr": experimental}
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
    """几何层可逐位比较的公开结果（开关两态对照用）。"""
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
def test_unit_dpr_multi_screen_is_bit_identical_with_the_experimental_switch_on(
        tmp_path, monkeypatch):
    """全 1 倍双屏：新开关两态**逐位一致**（活动区、窗矩形、宿主活动区全同）。

    这张机器上一张合成窗就铺满整个虚拟桌面，跨屏本来就是同窗内自由移动——
    混合 DPI 的能力在这里没有对象，开关不许产生任何差别。
    """
    shots = {}
    for flag in (False, True):
        a, b = H._two_screens()
        H._install_screens(monkeypatch, a, b)
        shell = H._make_shell(tmp_path / f"unit-{flag}", a, {
            "allow_cross_screen": True,
            "allow_cross_screen_mixed_dpr": flag,
        })
        try:
            assert shell._mixed_dpr() is False, "前提：两屏 DPR 相同"
            assert shell._mixed_cross_screen_live() is False, (
                "不是混合 DPR 就没有这条能力")
            shots[flag] = _snapshot(shell)
            assert shots[flag]["hosts"] == 1, "全 1 倍多屏仍是一张合成窗"
            assert [name for name, _r in shots[flag]["activity_rects"]] == ["A", "B"]
        finally:
            H._cleanup(shell)
    assert shots[False] == shots[True], "全 1 倍多屏的几何被新开关改动了"


# ---------------------------------------------------------------- (b) 1x + 2x，副屏在右
def _mixed_right(tmp_path, monkeypatch, *, experimental=True):
    """主屏 A 1920×1080@100%（原点 0,0）+ 副屏 B 1920×1080@200%（原点原生 1920,0）。"""
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    shell = _shell(tmp_path, a, monkeypatch, experimental=experimental, screens=(b,))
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
        assert shell._mixed_cross_screen_live() is True, "开关开 + 基准可信 = 能力生效"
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
    shell = _shell(tmp_path, a, monkeypatch, experimental=True, screens=(b,))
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
    shell = _shell(tmp_path, a, monkeypatch, experimental=True, screens=(b,))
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
    活动区必须与开关关着时逐位相同，而且甩不过缝（宠不会画到窗外看不见的地方）。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    H._install_screens(monkeypatch, a, b)
    # 不接管 `_window_physical_origin`：offscreen 下没有原生窗，产品如实报 None
    with caplog.at_level(logging.INFO):
        shell = H._make_shell(tmp_path, a, {
            "allow_cross_screen": True,
            "allow_cross_screen_mixed_dpr": True,
        })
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


def test_the_experimental_switch_is_off_by_default_and_keeps_todays_behaviour(
        tmp_path, monkeypatch, caplog):
    """开关缺省（老配置没有这个键）= 今天的行为，连日志都不许多一句。

    默认关是这次交付的核心安全边界：本机无法验证真实双屏混合缩放，所以不可验证
    的路径不许变成默认。升级用户读到的仍是既有那条「每块屏一张合成窗」的说明。
    """
    a = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), name="A")
    b = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                     dpr=2.0, name="B")
    H._install_screens(monkeypatch, a, b)
    with caplog.at_level(logging.INFO):
        shell = H._make_shell(tmp_path, a, {"allow_cross_screen": True})
    try:
        assert shell._mixed_cross_screen_experimental is False
        assert shell._mixed_cross_screen_live() is False
        host_a = shell.host_for_screen(a)
        assert _activity_of(shell, host_a) == [("A", QRect(0, 0, 1920, 1040))]
        texts = "\n".join(record.getMessage() for record in caplog.records)
        assert "试验" not in texts, "开关关着时不许冒出试验能力的说明"
        assert "每块屏一张合成窗" in texts, "既有那条说明照旧"
    finally:
        H._cleanup(shell)
