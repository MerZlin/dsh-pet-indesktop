# -*- coding: utf-8 -*-
"""跨屏尺寸策略（4.5 小项）：``保持大小`` / ``跟随缩放`` 的几何语义。

## 语义（用户 2026-11-10 拍板）

- **保持大小**（新装默认）：跨屏前后**实际显示的物理像素尺寸**不变。物理像素 =
  ``CANVAS × scale × dpr``，所以跨到 DPR 更高的屏时 scale 按 ``旧DPR/新DPR`` 压小，
  跨到更低的屏时按比例放大；``body_box`` / 碰撞圆 / 命中图都从缩放后的实际结果重算
  （走 `_invalidate_frames`，不新增第二套几何）。
- **跟随缩放**（升级用户缺键的迁移值）：scale 不动，物理尺寸随目标屏 DPR 变——
  与 4.5.0 之前逐位相同。

## 本机约束

**没有真实双屏**：这里全部用假屏（``FakeScreen(dpr=…)``）+ 真实 `OverlayShell`
路径；OS 边界（原生窗口矩形 / 窗 DPR）按需接管。真实双屏上的可见/可点仍未实测，
报告里明确标注。

纪律：同步直调，不起真实定时器、不 sleep。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF

pytestmark = pytest.mark.usefixtures("non_macos_overlay_topology")

import tests.test_overlay_hosts_multiscreen as H
import tests.test_screen_host_mixed_cross_screen as MX
from pet import catalog


def _shell(tmp_path, monkeypatch, *, mode, screens, values=None, home=None):
    merged = {"allow_cross_screen": True,
              "allow_cross_screen_mixed_dpr": True,
              "cross_screen_size_mode": mode}
    merged.update(values or {})
    home = home or screens[0]
    H._install_screens(monkeypatch, home, *[s for s in screens if s is not home])
    shell = H._make_shell(tmp_path, home, merged)
    # 混合 DPI 跨屏要求"每屏一窗 + 拿得到原生窗口原点/窗 DPR"（契约 §2）：这两个
    # 都是 OS 边界，这里按假屏布局接管（与 test_screen_host_mixed_cross_screen 同一手法）。
    home_dpr = float(home.devicePixelRatio() or 1.0)
    origins = {}
    scales = {}
    x = 0.0
    for screen in screens:
        origin = screen.geometry()
        origins[screen.name()] = (origin.x() * home_dpr, origin.y() * home_dpr)
        scales[screen.name()] = float(screen.devicePixelRatio() or 1.0)
        x += origin.width()
    MX._frames(shell, monkeypatch, origins=origins, scales=scales)
    return shell


def _two_screens(home_dpr=1.0, away_dpr=1.5):
    home = H.FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), dpr=home_dpr, name="A")
    away = H.FakeScreen((1920, 0, 1920, 1080), (1920, 0, 1920, 1040),
                        dpr=away_dpr, name="B")
    return home, away


def _physical(sprite) -> float:
    """实际显示的物理像素宽度（= CANVAS × scale × dpr，与 `_scaled_size` 同式）。"""
    w, _h = sprite._scaled_size()
    return float(w)


def _expect_keep(sprite, before_physical: float) -> None:
    """保持大小：物理宽度不随跨屏改变（允许 1 px 的取整差）。"""
    assert abs(_physical(sprite) - before_physical) <= 1.5, (
        f"保持大小失效：跨屏前 {before_physical} px，跨屏后 {_physical(sprite)} px")


# ---------------------------------------------------------------- 1. 保持大小
@pytest.mark.parametrize(("home_dpr", "away_dpr"), [
    (1.0, 1.5), (1.5, 1.0),          # 100 ↔ 150 双向
    (1.0, 2.0), (2.0, 1.0),          # 100 ↔ 200 双向
])
def test_keep_size_preserves_physical_pixels(tmp_path, monkeypatch,
                                             home_dpr, away_dpr):
    home, away = _two_screens(home_dpr, away_dpr)
    shell = _shell(tmp_path, monkeypatch, mode="keep", screens=[home, away])
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(400.0, 300.0))
        shell._sync_sprite_screens()
        before_scale = float(sprite.scale)
        before_physical = _physical(sprite)
        assert abs(float(sprite.dpr) - home_dpr) < 1e-9

        assert shell.move_sprite_to_screen(sprite, away) is True
        shell._sync_sprite_screens()

        assert abs(float(sprite.dpr) - away_dpr) < 1e-9, "跨屏后 DPR 必须跟上目标屏"
        _expect_keep(sprite, before_physical)
        assert abs(float(sprite.scale) - before_scale * home_dpr / away_dpr) < 1e-6

        # 回去也必须还原（双向）
        assert shell.move_sprite_to_screen(sprite, home) is True
        shell._sync_sprite_screens()
        assert abs(float(sprite.scale) - before_scale) < 1e-6
        _expect_keep(sprite, before_physical)
    finally:
        shell._delete_runtime_marker()


# ---------------------------------------------------------------- 2. 跟随缩放
@pytest.mark.parametrize(("home_dpr", "away_dpr"), [
    (1.0, 1.5), (1.5, 1.0), (1.0, 2.0), (2.0, 1.0),
])
def test_follow_scale_keeps_scale_unchanged(tmp_path, monkeypatch,
                                            home_dpr, away_dpr):
    home, away = _two_screens(home_dpr, away_dpr)
    shell = _shell(tmp_path, monkeypatch, mode="follow", screens=[home, away])
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(400.0, 300.0))
        shell._sync_sprite_screens()
        before_scale = float(sprite.scale)

        assert shell.move_sprite_to_screen(sprite, away) is True
        shell._sync_sprite_screens()

        assert abs(float(sprite.scale) - before_scale) < 1e-9, "跟随缩放不得改 scale"
        assert abs(float(sprite.dpr) - away_dpr) < 1e-9
    finally:
        shell._delete_runtime_marker()


# ---------------------------------------------------------------- 3. 拖拽/抛掷同一条缝
def test_keep_size_applies_on_explicit_global_pos_move(tmp_path, monkeypatch):
    """拖拽落定走 `global_pos` 分支：同样换算，且落点就是给的全局点。"""
    home, away = _two_screens(1.0, 2.0)
    shell = _shell(tmp_path, monkeypatch, mode="keep", screens=[home, away])
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(300.0, 300.0))
        shell._sync_sprite_screens()
        before_physical = _physical(sprite)

        assert shell.move_sprite_to_screen(
            sprite, away, global_pos=QPointF(2000.0, 200.0)) is True
        shell._sync_sprite_screens()
        _expect_keep(sprite, before_physical)
        assert abs(float(sprite.dpr) - 2.0) < 1e-9
    finally:
        shell._delete_runtime_marker()


def test_keep_size_applies_when_screen_sync_detects_new_screen(tmp_path, monkeypatch):
    """抛掷/拔屏这类"位置先到、归属后对齐"的路径：`_sync_sprite_screens` 也要换算。"""
    home, away = _two_screens(1.0, 1.5)
    shell = _shell(tmp_path, monkeypatch, mode="keep", screens=[home, away])
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(400.0, 300.0))
        shell._sync_sprite_screens()
        before_physical = _physical(sprite)

        # 直接把这只"搬到"副屏那块区域（抛掷过缝后的形状：位置先到）
        sprite.set_pos(QPointF(2400.0, 300.0))
        monkeypatch.setattr(shell, "_screen_of_sprite", lambda _s: away)
        # DPR 的喂入面（窗口自己的解析器）也必须认这块屏，否则 `_feed_dpr` 会把
        # dpr 又按家那块屏写回去——真实路径上两者同源（同一个 `_screen_of_sprite`）。
        for host in shell.hosts():
            monkeypatch.setattr(host.overlay, "_sprite_screen", lambda _s: away)
        shell._sync_sprite_screens()

        assert abs(float(sprite.dpr) - 1.5) < 1e-9
        _expect_keep(sprite, before_physical)
    finally:
        shell._delete_runtime_marker()


# ---------------------------------------------------------------- 4. body_box / 碰撞同源
def test_body_box_and_collision_follow_the_actual_scale(tmp_path, monkeypatch):
    """保持大小之后：身体框/碰撞圆/命中图都必须按**缩放后**的尺寸重算。"""
    home, away = _two_screens(1.0, 2.0)
    shell = _shell(tmp_path, monkeypatch, mode="keep", screens=[home, away])
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(400.0, 300.0))
        shell._sync_sprite_screens()
        assert shell.move_sprite_to_screen(sprite, away) is True
        shell._sync_sprite_screens()

        scale = float(sprite.scale)
        body = sprite.body_rect()
        expect_w = catalog.CANVAS_W * scale
        assert abs(body.width() - expect_w) <= 2.0, (
            f"身体框宽度 {body.width()} 与 scale {scale} 不同源")
        physical_w, _physical_h = sprite._scaled_size()
        assert abs(physical_w - catalog.CANVAS_W * scale * float(sprite.dpr)) <= 2
        circles = sprite.collision_circles() if hasattr(sprite, "collision_circles") else None
        if circles:
            assert abs(circles[0][2] * 2 - body.height()) <= 2.0, "碰撞圆与身体框不同源"
    finally:
        shell._delete_runtime_marker()


# ---------------------------------------------------------------- 5. 幂等
def test_size_mode_is_idempotent_across_ticks(tmp_path, monkeypatch):
    """同一 DPR 上反复跑几何同步：scale 只换算一次（不会越跨越小）。"""
    home, away = _two_screens(1.0, 2.0)
    shell = _shell(tmp_path, monkeypatch, mode="keep", screens=[home, away])
    try:
        sprite = shell.sprite
        sprite.set_pos(QPointF(400.0, 300.0))
        shell._sync_sprite_screens()
        assert shell.move_sprite_to_screen(sprite, away) is True
        shell._sync_sprite_screens()
        scale_once = float(sprite.scale)
        for _ in range(5):
            shell._sync_sprite_screens()
        assert abs(float(sprite.scale) - scale_once) < 1e-9, "重复同步把 scale 越改越小"
    finally:
        shell._delete_runtime_marker()
