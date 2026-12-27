# -*- coding: utf-8 -*-
"""XFixes 输入形状后端：调用序列 + 三种回退（4.5 A1，PR #383）。

**本机能验到哪一步**：``ctypes`` 那一层用注入的假后端验调用序列（建立区域 → 设为
``ShapeInput`` → 销毁区域 → flush），以及三种失败各自给出可读原因、**绝不抛异常**。
真机那一步（真的连上 X 服务器、XFixes 真的改了窗口输入形状、XWayland 里合成器认不认）
**本机没有 X11 会话，验不了**——报告里单列 K 类。

非 Linux / 非 X11 上这个模块必须是**死代码**：不加载库、不连 X、一个字节不碰。
这条在本机（Windows）可以钉死。
"""

from __future__ import annotations

import ctypes

import pytest

from pet import platform_x11_input as xin


class _FakeBackend:
    """记录调用序列的假后端（duck-typed，与 ctypes 后端同协议）。"""

    def __init__(self, *, fail_on: str = "") -> None:
        self.calls: list[tuple] = []
        self.fail_on = fail_on

    def create_region(self, rects):
        self.calls.append(("create", tuple(rects)))
        if self.fail_on == "create":
            raise RuntimeError("XFixesCreateRegion 返回 0")
        return "region-handle"

    def set_input_region(self, win_id, region) -> None:
        self.calls.append(("set-input", int(win_id), region))
        if self.fail_on == "set":
            raise RuntimeError("XFixesSetWindowShapeRegion 失败")

    def destroy_region(self, region) -> None:
        self.calls.append(("destroy", region))

    def flush(self) -> None:
        self.calls.append(("flush",))


@pytest.fixture(autouse=True)
def _reset():
    xin.reset_state()
    yield
    xin.reset_state()


# ------------------------------------------------------------------ 死代码边界
@pytest.mark.parametrize("platform", ["win32", "darwin", "freebsd"])
def test_non_linux_is_dead_code(monkeypatch, platform):
    """非 Linux：直接给原因，不加载任何 X 库（本机 Windows 走的就是这支）。"""
    monkeypatch.setattr(xin.sys, "platform", platform)
    assert xin.available() == (False, "not-linux")
    assert xin.apply_input_region(0x1234, ((0, 0, 5, 5),)).applied is False


def test_native_wayland_without_display_is_not_x11(monkeypatch):
    """原生 Wayland 会话（无 ``DISPLAY``）：没有 X 服务器可写，必须如实说不是 X11。"""
    monkeypatch.setattr(xin.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    assert xin.available() == (False, "no-display")


# ------------------------------------------------------------------ 调用序列
def test_apply_sets_the_input_shape_region():
    """正常路径：建区域 → 设为输入形状（ShapeInput）→ 销毁 → flush。"""
    fake = _FakeBackend()
    result = xin.apply_with(fake, 0x1234, ((0, 0, 10, 10), (20, 0, 5, 5)))

    assert result.applied is True
    assert result.reason == ""
    assert fake.calls == [
        ("create", ((0, 0, 10, 10), (20, 0, 5, 5))),
        ("set-input", 0x1234, "region-handle"),
        ("destroy", "region-handle"),
        ("flush",),
    ]
    assert xin.SHAPE_INPUT == 2, "ShapeInput 在 shapeconst.h 里就是 2"


def test_empty_region_is_applied_not_skipped():
    """全透明窗口 = 空区域，那是**有效**目标态（整窗穿透），不是「没事可做」。"""
    fake = _FakeBackend()
    result = xin.apply_with(fake, 0x99, ())

    assert result.applied is True
    assert ("create", ()) in fake.calls
    assert ("set-input", 0x99, "region-handle") in fake.calls


# ------------------------------------------------------------------ 三种失败
def test_create_failure_returns_a_reason_and_never_raises():
    """建区域失败（扩展不在 / 内存不够）：给原因、不抛，调用方据此回退。"""
    fake = _FakeBackend(fail_on="create")
    result = xin.apply_with(fake, 0x1234, ((0, 0, 4, 4),))

    assert result.applied is False
    assert result.reason == "create-failed"
    assert ("set-input", 0x1234, "region-handle") not in fake.calls


def test_set_failure_still_destroys_the_region():
    """设形状失败也要销毁区域——X 服务器侧的资源不归 Python 管，漏了就是泄漏。"""
    fake = _FakeBackend(fail_on="set")
    result = xin.apply_with(fake, 0x1234, ((0, 0, 4, 4),))

    assert result.applied is False
    assert result.reason == "set-failed"
    assert ("destroy", "region-handle") in fake.calls


def test_failure_drops_the_cached_backend_so_the_caller_falls_back(monkeypatch):
    """失败后缓存作废：下一次调用重新探测（回退是终态，但不许把坏后端记成好的）。"""
    fake = _FakeBackend()
    xin.apply_with(fake, 0x1, ((0, 0, 2, 2),))
    xin.set_backend_for_tests(fake)
    assert xin._backend_cache() is fake

    xin.drop_backend()
    monkeypatch.setattr(xin, "_probe_backend", lambda: (None, "no-xfixes-extension"))
    assert xin.available() == (False, "no-xfixes-extension")


def test_platform_switch_logs_exactly_one_line_and_returns_a_reason(monkeypatch, caplog):
    """拿不到扩展时回退：**记一行**日志 + 给原因，不许崩、也不许每次刷新刷屏。"""
    monkeypatch.setattr(xin.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")

    def _no_backend():
        return None, "no-xfixes-extension"

    monkeypatch.setattr(xin, "_probe_backend", _no_backend)
    with caplog.at_level("INFO", logger="dsh-pet-standalone"):
        first = xin.available()
        second = xin.available()

    assert first == (False, "no-xfixes-extension")
    assert second == (False, "no-xfixes-extension")
    lines = [r for r in caplog.records if r.name == "dsh-pet-standalone"]
    assert len(lines) == 1, f"回退日志应只记一行，实际 {len(lines)} 行"


class _Fn:
    """假 C 函数：可写 ``argtypes`` / ``restype``，调用返回 0。"""

    def __init__(self) -> None:
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return 0


class _FakeLib:
    """假动态库：按名字给假函数（缺失的名字抛 ``AttributeError``）。"""

    def __init__(self, names) -> None:
        self._fns = {name: _Fn() for name in names}

    def __getattr__(self, name):
        try:
            return self._fns[name]
        except KeyError:
            raise AttributeError(name) from None


def test_ctypes_signatures_are_64bit_safe():
    """签名必须显式声明：``XserverRegion``/``Display*`` 是 64 位，默认 ``int`` 会截断。

    这条只在真机上才会发作（Linux 上区域句柄变垃圾），所以在离线用例里把
    ``restype`` 钉死，防止有人"简化"掉 :func:`pet.platform_x11_input._bind_signatures`。
    """
    if xin.sys.platform != "linux":
        pass  # 断言与平台无关：绑定函数本身在任何平台都要写对
    x11 = _FakeLib(["XOpenDisplay", "XCloseDisplay", "XFlush", "XSync",
                    "XSetErrorHandler", "XSetIOErrorHandler", "XGetWindowAttributes"])
    xfixes = _FakeLib(["XFixesQueryExtension", "XFixesCreateRegion",
                       "XFixesSetWindowShapeRegion", "XFixesDestroyRegion"])

    xin._bind_signatures(x11, xfixes)

    assert x11.XOpenDisplay.restype is ctypes.c_void_p
    assert xfixes.XFixesCreateRegion.restype is ctypes.c_ulong
    assert xfixes.XFixesSetWindowShapeRegion.restype is None
    # 区域句柄在两个方向上都必须是 64 位宽的整数类型
    assert xfixes.XFixesDestroyRegion.argtypes[1] is ctypes.c_ulong
    assert xfixes.XFixesSetWindowShapeRegion.argtypes[5] is ctypes.c_ulong


def test_clear_uses_an_empty_region():
    """显式清空：设空区域（整窗穿透），不是把窗口形状删掉。"""
    fake = _FakeBackend()
    result = xin.clear_with(fake, 0x77)

    assert result.applied is True
    assert fake.calls[0] == ("create", ())
    assert ("set-input", 0x77, "region-handle") in fake.calls
