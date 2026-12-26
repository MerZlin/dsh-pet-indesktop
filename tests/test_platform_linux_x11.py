# -*- coding: utf-8 -*-
"""X11 桌面兼容层的**纯逻辑层**真值表（4.5 A13，PR #245 的 ``platform_linux``）。

本机（Windows）没有 X11 会话，所以这里**只验能验的那一半**：

- 会话种类判定（``WAYLAND_DISPLAY`` 必须先于 ``DISPLAY``）；
- EWMH 属性的形状（``_NET_WM_DESKTOP`` = ``CARDINAL`` / 32 位 / ``0xFFFFFFFF``）；
- frame extents 的补偿算术与脏区并集（纯几何，与 X 无关）。

**不在这里假装验证的**：真正写属性、读 ``_NET_FRAME_EXTENTS``、以及窗口管理器认不认。
那三件事只有在真 X11 会话里才有意义（报告里单列为 K 类，见
``evidence/45/H0-W71-A13-pr-leftovers-2026-11-18.md``）。``apply_all_workspaces`` 在
非 X11 上必须**直接返回原因、一个字节不碰 X**——这一条在这台机器上可以钉死。
"""

from __future__ import annotations

import pytest

from pet import platform_linux


@pytest.fixture(autouse=True)
def _reset():
    platform_linux.reset_state()
    yield
    platform_linux.reset_state()


# ------------------------------------------------------------------ 会话种类
@pytest.mark.parametrize(
    "platform,wayland,display,expected",
    [
        # Wayland 会话里 DISPLAY 通常也存在（XWayland），必须先判 WAYLAND_DISPLAY。
        ("linux", "wayland-0", ":0", "wayland"),
        ("linux", "", ":0", "x11"),
        ("linux", "", "", "other"),
        ("linux", None, None, "other"),
        # 非 Linux 一律 other（Windows/macOS 各有自己的原生层）。
        ("win32", "wayland-0", ":0", "other"),
        ("darwin", "", ":0", "other"),
    ],
)
def test_session_kind_is_decided_wayland_first(
    monkeypatch, platform, wayland, display, expected
):
    monkeypatch.setattr(platform_linux.sys, "platform", platform)
    if wayland is None:
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    else:
        monkeypatch.setenv("WAYLAND_DISPLAY", wayland)
    if display is None:
        monkeypatch.delenv("DISPLAY", raising=False)
    else:
        monkeypatch.setenv("DISPLAY", display)

    assert platform_linux.session_kind() == expected


def test_the_layer_is_off_on_this_machine():
    """在 Windows 上这一层必须整个关闭（否则会改变既有行为的逐位结果）。"""
    assert platform_linux.enabled() is False


def test_applying_workspaces_is_a_named_no_op_off_x11():
    """非 X11：直接返回人话原因，不加载 libxcb、不连 X、不抛。"""
    reason = platform_linux.apply_all_workspaces(0x1234)
    assert reason, "关闭状态下也必须给出原因，而不是空串假装成功"
    assert "X11" in reason or "X 服务器" in reason


def test_frame_extents_are_zero_off_x11():
    assert platform_linux.query_frame_extents(0x1234) == (0, 0, 0, 0)


# ------------------------------------------------------------------ 属性形状
def test_the_desktop_property_matches_ewmh():
    """``_NET_WM_DESKTOP`` = ``CARDINAL`` / 32 位 / 一个 ``0xFFFFFFFF``。

    写成 ``STRING`` 或 64 位时 WM 会**静默忽略**（属性在，但没人读），那是最难查的
    一类失败，所以形状本身要钉死。
    """
    name, type_name, fmt, data = platform_linux.desktop_property_request()
    assert name == "_NET_WM_DESKTOP"
    assert type_name == "CARDINAL"
    assert fmt == 32
    assert data == (0xFFFFFFFF,)
    assert platform_linux.ALL_DESKTOPS == 0xFFFFFFFF


# ------------------------------------------------------------ frame extents 算术
@pytest.mark.parametrize(
    "point,extents,expected",
    [
        # 没有装饰信息：原样（与引入补偿之前的行为一致）。
        ((100, 200), (0, 0, 0, 0), (100, 200)),
        # 常见 WM：左边 1px 边框 + 上方 28px 标题栏。
        ((100, 200), (1, 1, 28, 1), (101, 228)),
        # 只有上方装饰（阴影/标题栏）。
        ((0, 0), (0, 0, 30, 0), (0, 30)),
        # 脏数据（负数）：下界夹到 0，不许把窗口推出屏幕左上角。
        ((100, 200), (-5, 0, -7, 0), (100, 200)),
        # 元组外的多余项被忽略（只取四边）。
        ((10, 10), (2, 3, 4, 5), (12, 14)),
    ],
)
def test_corrected_origin_truth_table(point, extents, expected):
    assert platform_linux.corrected_origin(point, extents) == expected


# ------------------------------------------------------------------ 脏区并集
@pytest.mark.parametrize(
    "old,new,expected",
    [
        # 首次落位：只有新位置要重画。
        (None, (10, 10, 100, 50), (10, 10, 100, 50)),
        # 隐藏/销毁：只有旧位置要重画。
        ((10, 10, 100, 50), None, (10, 10, 100, 50)),
        (None, None, None),
        # 平移：并集（两者同尺寸，宽 = 位移 + 宽）。
        ((0, 0, 100, 50), (30, 0, 100, 50), (0, 0, 130, 50)),
        # 完全重叠：并集就是那一个。
        ((10, 10, 100, 50), (10, 10, 100, 50), (10, 10, 100, 50)),
        # 对角位移：两个方向都取并集。
        ((0, 0, 10, 10), (90, 90, 10, 10), (0, 0, 100, 100)),
        # 新位置在旧位置左上：并集原点取新的。
        ((50, 50, 10, 10), (0, 0, 10, 10), (0, 0, 60, 60)),
    ],
)
def test_translucent_dirty_rect_truth_table(old, new, expected):
    assert platform_linux.translucent_dirty_rect(old, new) == expected


def test_dirty_rect_never_has_negative_extent():
    """退化输入（零尺寸）不许产出负宽高——那会让 X 的作废请求整块被忽略。"""
    rect = platform_linux.translucent_dirty_rect((0, 0, 0, 0), (0, 0, 0, 0))
    assert rect is not None
    _x, _y, width, height = rect
    assert width >= 0 and height >= 0
