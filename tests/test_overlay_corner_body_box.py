# -*- coding: utf-8 -*-
"""overlay 默认右下角必须按**身体框**落位（右下角定位漏算 body_box 的回归）。

现象（修复前）：``OverlayShell._default_corner_pos`` 量的是整张画布，画布含素材
自身的透明边距 ⇒ 用户看到的"没贴到角上"。shenshen 默认档实测身体右缘距可用区
右缘 177px、脚底 23px，而 ``CORNER_MARGIN`` 的意图只有 24px。legacy 路径
``window_placement._default_corner_pos`` 早已按 manifest 的 body_box 修过，overlay
这条没跟上——同一个角色在两种拓扑下落到两个不同位置。

判据（四个调用点各一条，全部走真 ``PetSprite`` + 真 body_box×scale）：
首次启动落位、新子宠错开越过右缘后的回落、托盘/菜单「回到右下角」、无档案兜底。
每条都断言**身体**右缘距可用区右缘 ``CORNER_MARGIN``、**身体**脚底贴可用区底。
另有一条反证：没有 body_box（画布即身体）时落位与旧算式**逐位**一致——旧假
sprite 与未声明 body_box 的角色包不许被这条改动挪动一个像素。

平台口径：本用例只跑 offscreen 逻辑坐标（算式与平台无关），**不**声称 mac 实机
已验；Dock/availableGeometry 的语义不在本用例范围内。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF, QRect

import pet.catalog as catalog
import tests.test_sprite_menu_facade as fac
from pet.overlay_shell import OverlayShell

# shenshen manifest 声明的身体框（源像素，640×360 画布，已镜像对称化）：
# 与 tests/test_edge_reachability.py 的 BOX 同一份素材数据。
BOX = (212, 60, 428, 330)


@pytest.fixture
def body_box(monkeypatch):
    """把 manifest 的 body_box 钉成 shenshen 那份（合成器是 OS 边界，manifest 不是）。

    走的是产品自己的读点 ``catalog.character_body_box``（``PetSprite._body_local_rect``
    与 legacy ``stable_body_local_rect`` 都从这里取数），所以 scale 换算仍由产品算。
    """
    monkeypatch.setattr(catalog, "character_body_box", lambda cid, *a, **k: BOX)
    return BOX


def _assert_body_at_corner(shell, sprite) -> None:
    """身体右缘距可用区右缘 CORNER_MARGIN、脚底贴可用区底（QRect 含端点口径）。"""
    body = sprite.body_rect()
    bounds = QRect(shell._bounds)
    assert body.width() < bounds.width(), "前置：身体必须窄于可用区（否则贴边无从谈起）"
    assert body.right() == bounds.right() - catalog.CORNER_MARGIN, (
        f"身体右缘必须距可用区右缘 {catalog.CORNER_MARGIN}px：body={body} bounds={bounds}")
    assert body.bottom() == bounds.bottom(), (
        f"身体脚底必须贴可用区底：body={body} bounds={bounds}")


def _assert_canvas_at_corner(shell, sprite) -> None:
    """旧算式（量整张画布）逐位一致的反证判据。"""
    rect = sprite.rect()
    bounds = QRect(shell._bounds)
    expected = QPointF(bounds.right() - rect.width() - catalog.CORNER_MARGIN,
                       bounds.bottom() - rect.height())
    assert sprite.pos == expected, f"无 body_box 必须逐位不变：pos={sprite.pos} expected={expected}"


def test_first_launch_corner_uses_body_box(body_box, tmp_path):
    """首次启动（``_spawn_sprite_pos`` 无主宠参照分支）按身体框落位。"""
    shell, _lib = fac._make_shell(tmp_path)
    try:
        assert shell.sprite is not None
        _assert_body_at_corner(shell, shell.sprite)
    finally:
        shell._delete_runtime_marker()


def test_go_default_corner_uses_body_box(body_box, tmp_path):
    """「回到右下角」（``_go_default_corner``）按身体框落位。"""
    shell, _lib = fac._make_shell(tmp_path)
    try:
        shell.sprite.set_pos(QPointF(120.0, 200.0))
        assert shell.sprite.pos == QPointF(120.0, 200.0), "前置：先挪开"
        shell._go_default_corner(shell.sprite)
        _assert_body_at_corner(shell, shell.sprite)
    finally:
        shell._delete_runtime_marker()


def test_restore_position_fallback_uses_body_box(body_box, tmp_path):
    """无 rx/ry 档案时的兜底落位（``_restore_position``）按身体框落位。"""
    shell, _lib = fac._make_shell(tmp_path)
    try:
        assert shell._config.get("rx") is None and shell._config.get("ry") is None, \
            "前置：这条兜底只在没有比例档案时生效"
        shell.sprite.set_pos(QPointF(300.0, 300.0))
        shell._restore_position()
        _assert_body_at_corner(shell, shell.sprite)
    finally:
        shell._delete_runtime_marker()


def test_new_child_overflow_falls_to_body_corner(body_box, tmp_path):
    """新子宠"向右错开"越过右缘后的回落（``_spawn_sprite_pos`` 溢出分支）按身体框落位。"""
    shell, _lib = fac._make_shell(tmp_path)
    try:
        bounds = QRect(shell._bounds)
        # 主宠身体先贴死可用区右缘：子宠的默认错开位必然越过这块屏的右缘
        main_body = shell.sprite.body_rect()
        shell.sprite.set_pos(QPointF(float(bounds.left() + bounds.width()),
                                     float(main_body.y())))
        assert shell.sprite.body_rect().right() == bounds.right(), "前置：主宠身体已贴右缘"
        shell.spawn_pet()
        assert shell._spawned, "前置：spawn_pet 未产出子宠"
        _assert_body_at_corner(shell, shell._spawned[0])
    finally:
        shell.clear_spawned_pets()
        shell._delete_runtime_marker()


def test_no_body_box_keeps_canvas_formula(monkeypatch, tmp_path):
    """没有 body_box 的角色包/旧路径：落位与旧算式逐位一致（一个像素都不许动）。"""
    monkeypatch.setattr(catalog, "character_body_box", lambda cid, *a, **k: None)
    shell, _lib = fac._make_shell(tmp_path)
    try:
        sprite = shell.sprite
        assert sprite.body_rect() == sprite.rect(), "前置：无 body_box 时身体=整张画布"
        _assert_canvas_at_corner(shell, sprite)
        shell.sprite.set_pos(QPointF(200.0, 240.0))
        shell._go_default_corner(shell.sprite)
        _assert_canvas_at_corner(shell, sprite)
    finally:
        shell._delete_runtime_marker()


@pytest.mark.parametrize("sprite_kind", ["no_arg", "no_body_rect", "canvas_body_rect"])
def test_corner_formula_is_canvas_identical_without_body(sprite_kind):
    """纯算式口径：不传/不实现/画布等价的身体框都退回旧算式（逐位不变）。"""
    bounds = QRect(0, 0, 1920, 1040)
    rect = QRect(0, 0, 320, 180)
    expected = QPointF(bounds.right() - rect.width() - catalog.CORNER_MARGIN,
                       bounds.bottom() - rect.height())

    class _NoBodyRect:
        """没有 body_rect 的旧假 sprite 形态（鸭式调用必须安全）。"""

    class _CanvasBodyRect:
        def body_rect(self):
            return QRect(rect)

    if sprite_kind == "no_arg":
        assert OverlayShell._default_corner_pos(bounds, rect) == expected
        return
    sprite = _NoBodyRect() if sprite_kind == "no_body_rect" else _CanvasBodyRect()
    assert OverlayShell._default_corner_pos(bounds, rect, sprite) == expected
