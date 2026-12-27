# -*- coding: utf-8 -*-
"""「窗口形状 → 输入区域」的真值表（4.5 A1，PR #383 的 XFixes 输入区域判定）。

**为什么这一层必须零 Qt**：X11/XWayland 下点击该落到桌宠还是桌面，由 X 服务器按
窗口的**输入形状**做命中测试决定。形状是几何 + 一份 alpha 阈值，两样都能在没有窗口
的进程里穷举。把这一段做成纯函数，本机（Windows，无 X11 会话）才能验到判据本身；
真机那一步（XFixes 真写进 X 服务器、合成器认不认）单列 K 类。

**这一层要钉死的三件事**：

1. 四种形状族的换算：全透明 / 部分透明 / 全不透明 / 空形状；
2. **只有一份阈值**：``pet.input_region.ALPHA_HIT_THRESHOLD`` 是唯一来源，
   ``overlay_window`` 与 legacy ``window.py`` 都读它（不许各留一个字面量）；
3. 区域语义与既有 ``passthrough_decision`` **逐格一致**——同一张真值表换一种
   表述，不是第二套判据。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pet import input_region as ir
from pet.platform_passthrough import passthrough_decision

REPO_ROOT = Path(__file__).resolve().parents[1]


def _shape(width: int, height: int, opaque: set[tuple[int, int]]) -> ir.Shape:
    """按像素集合造形状：集合内 = 不透明（阈值值），集合外 = 全透明。"""
    alpha = bytearray(width * height)
    for x, y in opaque:
        alpha[y * width + x] = ir.ALPHA_HIT_THRESHOLD
    return ir.Shape(width=width, height=height, alpha=bytes(alpha))


# ------------------------------------------------------------------ 单一阈值
def test_the_threshold_has_exactly_one_definition():
    """阈值只许有一处定义：``overlay_window`` 与 legacy ``window.py`` 都读它。"""
    import pet.overlay_window as overlay_window

    assert overlay_window.ALPHA_HIT_THRESHOLD == ir.ALPHA_HIT_THRESHOLD

    window_src = (REPO_ROOT / "pet" / "window.py").read_text(encoding="utf-8")
    assert ".alpha() < 16" not in window_src, (
        "pet/window.py 仍把命中阈值写成字面量 16：Linux 输入区域与 legacy 命中判定"
        "会变成两套阈值，必须读 pet.input_region.ALPHA_HIT_THRESHOLD"
    )


def test_transparency_predicate_matches_the_legacy_alpha_rule():
    """透明判据与 legacy 逐字同义：``alpha < 阈值`` = 透明。"""
    for alpha in (0, 1, 15, 16, 17, 128, 255):
        shape = ir.Shape(width=1, height=1, alpha=bytes([alpha]))
        assert ir.shape_is_transparent(shape, 0, 0) is (alpha < ir.ALPHA_HIT_THRESHOLD)


# ------------------------------------------------------------------ 四种形状族
def test_fully_transparent_shape_yields_no_input_region():
    """全透明：一个可点像素都没有 ⇒ 空区域（整个窗口穿透到桌面）。"""
    assert ir.input_region(_shape(8, 8, set())) == ()


def test_fully_opaque_shape_yields_the_whole_rect():
    """全不透明：整块窗口都是输入区（合成一个矩形，不吐 64 个 1×1）。"""
    assert ir.input_region(_shape(8, 8, {(x, y) for x in range(8) for y in range(8)})) == (
        (0, 0, 8, 8),
    )


def test_partially_transparent_shape_keeps_only_opaque_pixels():
    """部分透明：只有不透明像素进区域；同列相邻行要竖着并起来。"""
    # 3×3，只有中间一列（x=1）三行不透明。
    shape = _shape(3, 3, {(1, 0), (1, 1), (1, 2)})
    assert ir.input_region(shape) == ((1, 0, 1, 3),)


def test_partially_transparent_shape_splits_runs_on_the_same_row():
    """同一行两段不透明之间夹透明像素 ⇒ 必须切成两段，中间那段要能穿过去。"""
    shape = _shape(5, 1, {(0, 0), (1, 0), (3, 0), (4, 0)})
    assert ir.input_region(shape) == ((0, 0, 2, 1), (3, 0, 2, 1))


def test_empty_shape_yields_no_input_region():
    """空形状（宽或高为 0）：没有像素就没有输入区，且绝不抛异常。"""
    assert ir.input_region(ir.Shape(width=0, height=0, alpha=b"")) == ()
    assert ir.input_region(ir.Shape(width=0, height=7, alpha=b"")) == ()
    assert ir.input_region(ir.Shape(width=7, height=0, alpha=b"")) == ()


def test_shape_rejects_inconsistent_alpha_length():
    """形状自带自检：alpha 字节数与宽高对不上就报错，不许静默按 0 读。"""
    with pytest.raises(ValueError):
        ir.Shape(width=2, height=2, alpha=b"\x00\x00\x00")


def test_region_contains_agrees_with_the_shape():
    """``region_contains`` 与 ``input_region`` 必须互相自洽（区域外恒 False）。"""
    shape = _shape(4, 4, {(0, 3), (3, 0)})
    region = ir.input_region(shape)
    for y in range(5):
        for x in range(5):
            assert ir.region_contains(region, x, y) is ((x, y) in {(0, 3), (3, 0)})


# -------------------------------------------------- 与既有穿透判据逐格一致
@pytest.mark.parametrize("mouse_through", [False, True])
@pytest.mark.parametrize("press_active", [False, True])
@pytest.mark.parametrize("visible", [False, True])
def test_compose_matches_the_existing_passthrough_truth_table(
    mouse_through: bool, press_active: bool, visible: bool
):
    """区域语义 == ``passthrough_decision`` 同一张真值表（不是第二套判据）。

    对窗口内每个像素，两条路径都必须给出同一个答案：
    「该像素在输入区域内」 ≡ 「该像素不穿透」。
    """
    opaque = {(1, 1), (2, 1), (1, 2)}
    shape = _shape(4, 4, opaque)
    region = ir.compose_input_region(
        mouse_through=mouse_through, press_active=press_active, visible=visible,
        width=4, height=4, shape_region=ir.input_region(shape))

    for y in range(4):
        for x in range(4):
            transparent = ir.shape_is_transparent(shape, x, y)
            decided_passthrough = passthrough_decision(
                mouse_through=mouse_through, press_active=press_active,
                visible=visible, inside_bounds=True, transparent_pixel=transparent)
            assert ir.region_contains(region, x, y) is (not decided_passthrough), (
                f"({x},{y}) mouse_through={mouse_through} press_active={press_active} "
                f"visible={visible}：区域说可点={ir.region_contains(region, x, y)}，"
                f"既有判据说穿透={decided_passthrough}"
            )


def test_manual_through_empties_the_region_even_when_opaque():
    """用户手动穿透开关：区域恒空（与 ``passthrough_decision`` 第 1 条同义）。"""
    shape = _shape(4, 4, {(x, y) for x in range(4) for y in range(4)})
    region = ir.compose_input_region(
        mouse_through=True, press_active=False, visible=True,
        width=4, height=4, shape_region=ir.input_region(shape))
    assert region == ()


def test_press_keeps_the_whole_window_interactive():
    """拖拽中必须整窗收事件（松手要靠 mouseMove/Release），区域退回整窗。"""
    shape = _shape(4, 4, set())
    region = ir.compose_input_region(
        mouse_through=False, press_active=True, visible=True,
        width=4, height=4, shape_region=ir.input_region(shape))
    assert region == ((0, 0, 4, 4),)


# -------------------------------------------------- 精灵 → 形状（粗采样，纯函数）
def test_sprite_shape_samples_the_source_rect_at_the_stride():
    """精灵形状按 stride 粗采样：格点在源矩形内的 alpha 决定该格是否可点。"""
    samples: list[tuple[int, int]] = []

    def alpha_at(x: int, y: int) -> int:
        samples.append((x, y))
        return 255 if x < 4 else 0

    shape = ir.sprite_shape(alpha_at, x=0, y=0, width=8, height=8, stride=4)
    assert (shape.width, shape.height) == (2, 2)
    # 左半（格点 x=0）不透明，右半（格点 x=4）透明。
    assert shape.alpha_at(0, 0) == 255
    assert shape.alpha_at(1, 0) == 0
    assert samples == [(0, 0), (4, 0), (0, 4), (4, 4)]


def test_sprite_shape_is_empty_for_a_degenerate_rect():
    """空矩形（未布局 / 零尺寸）不占格点，也不抛异常。"""
    shape = ir.sprite_shape(lambda x, y: 255, x=0, y=0, width=0, height=0, stride=4)
    assert shape.width == 0 and shape.height == 0


def test_scaled_region_maps_grid_coords_back_to_window_coords():
    """区域从格点坐标换回窗口坐标：乘 stride 再加原点。"""
    assert ir.scaled_region(((1, 0, 1, 2),), stride=4, dx=100, dy=50) == (
        (104, 50, 4, 8),
    )
