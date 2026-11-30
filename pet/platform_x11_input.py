# -*- coding: utf-8 -*-
"""XFixes 输入形状的实际落盘层（4.5 A1，PR #383）。

判据在 ``pet/input_region.py``（零 Qt 纯函数）；本模块只负责把那份矩形序列真的
写到 X 服务器上——``XFixesCreateRegion`` 建区域，``XFixesSetWindowShapeRegion``
以 ``ShapeInput`` 设为窗口的**输入**形状。区域外的点击由 X 服务器直接转给下层应用，
不再依赖 10ms 轮询去"猜光标在哪"。

**死代码边界（硬）**：``sys.platform != "linux"`` 一律 ``(False, "not-linux")``，
不加载任何库、不连任何 socket。Windows/macOS 上这个模块永远不会被执行到。
原生 Wayland 会话没有 ``DISPLAY``，同样不做任何事。

**回退（硬）**：拿不到库 / 打不开 display / XFixes 扩展不在 / 建区域失败 / 设形状
失败，五种情况都返回可读 ``reason`` 并**只记一行日志**，绝不抛异常。调用方
（``platform_passthrough``）据此退回今天的整窗开关行为——宁可退化，不可崩，也不可
出现"半开"（既没设区域、又把整窗开关关掉）那种全屏吞点击的状态。

**Xlib 的两条"会直接杀进程"的默认行为必须先拆掉**（这是本模块最容易漏的一处）：

- 协议错误默认走 ``Xlib`` 的 error handler，它**打印一句然后 exit(1)**——窗口消失、
  XID 过期都会踩到；
- 连接断开默认走 IO error handler，同样 exit。

所以 :class:`_CtypesBackend` 在打开 display 后立刻装两个无操作 handler，把错误记进
``last_error``，再用 ``XSync`` 把错误从异步变成同步可见。

**本机（Windows，无 X11 会话）没有真机证据**：调用序列在本机用注入的假后端验到
（``tests/test_platform_x11_input.py``），但"XFixes 真的改了窗口输入形状""XWayland
里合成器认不认""真实的 XRectangle 是否被接受"这三件只有在真 X11 会话里才有意义。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import sys
from dataclasses import dataclass

log = logging.getLogger("dsh-pet-standalone")

#: ``shapeconst.h``：``ShapeInput = 2``（0=Bounding、1=Clip、2=Input）。
SHAPE_INPUT = 2

#: X11 ``Bool`` 为真时的取值（本模块只需要 ``!= 0``）。
_TRUE = 1


@dataclass(frozen=True)
class Result:
    """一次落盘的结果：``applied`` 为假时 ``reason`` 一定是可读的稳定短词。"""

    applied: bool
    reason: str = ""


def _ok() -> Result:
    return Result(True, "")


def _fail(reason: str) -> Result:
    return Result(False, reason)


class _XRectangle(ctypes.Structure):
    """``XRectangle``：协议里就是四个 16 位字段（坐标有符号、宽高无符号）。"""

    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
    ]


class _XErrorEvent(ctypes.Structure):
    """``XErrorEvent`` 的前七个字段——本模块只读 ``error_code``。

    只声明前缀是安全的：Xlib 交给 handler 的永远是完整结构，我们按自己的布局读
    前面那一段（字段顺序与 Xlib.h 原文一致）。
    """

    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


class _CtypesBackend:
    """ctypes 后端：与假后端同协议（create / set_input / destroy / flush）。

    协议只有这四个动作，测试用假对象就能把调用顺序与三种失败全验一遍；真库只在
    真 X11 会话里才会被加载。
    """

    def __init__(self, x11, xfixes, display) -> None:
        self._x11 = x11
        self._xfixes = xfixes
        self._display = display
        #: 最近一次协议错误码（0 = 无错）。`XSync` 之后才可信。
        self.last_error = 0
        # 回调对象必须保住引用：ctypes 不持有它，被回收后 Xlib 会调进已释放的
        # 跳板（崩溃在别处，与本模块无关的位置）。
        self._error_handler = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(self._on_x_error)
        self._io_error_handler = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p)(self._on_x_io_error)
        self._x11.XSetErrorHandler(self._error_handler)
        self._x11.XSetIOErrorHandler(self._io_error_handler)

    # ------------------------------------------------------------ 错误入口
    def _on_x_error(self, display, event) -> int:
        """协议错误的**吞掉**入口：记码、返回 0。默认 handler 会 exit(1)。"""
        try:
            info = ctypes.cast(event, ctypes.POINTER(_XErrorEvent)).contents
            self.last_error = int(info.error_code) or 1
        except Exception:  # pragma: no cover - 读不出具体码也要能吞
            self.last_error = 1
        return 0

    def _on_x_io_error(self, display) -> int:
        """连接断开的吞掉入口。返回 0；调用方下一拍会拿到失败原因并回退。"""
        self.last_error = 2
        return 0

    # ------------------------------------------------------------ 后端协议
    def create_region(self, rects):
        array = (_XRectangle * max(1, len(rects)))()
        for index, (x, y, width, height) in enumerate(rects):
            array[index] = _XRectangle(x=int(x), y=int(y),
                                       width=int(width), height=int(height))
        region = self._xfixes.XFixesCreateRegion(
            self._display, array, ctypes.c_int(len(rects)))
        if not region:
            raise RuntimeError("XFixesCreateRegion 返回 0（扩展失效或内存不足）")
        return region

    def set_input_region(self, win_id, region) -> None:
        self.last_error = 0
        self._xfixes.XFixesSetWindowShapeRegion(
            self._display, ctypes.c_ulong(int(win_id)), ctypes.c_int(SHAPE_INPUT),
            ctypes.c_int(0), ctypes.c_int(0), region)
        # Xlib 的错误是异步的：不同步就永远看不到"窗口已不存在"这类失败，
        # 于是我们会一直以为自己设上了区域。
        self._x11.XSync(self._display, 0)
        if self.last_error:
            raise RuntimeError(f"XFixesSetWindowShapeRegion 协议错误 {self.last_error}")

    def destroy_region(self, region) -> None:
        if region:
            self._xfixes.XFixesDestroyRegion(self._display, region)

    def flush(self) -> None:
        self._x11.XFlush(self._display)

    def display_alive(self) -> bool:
        return bool(self._display)

    def close(self) -> None:
        try:
            self._x11.XCloseDisplay(self._display)
        except Exception:  # pragma: no cover - 关不上也不影响退出
            pass

    def window_exists(self, win_id: int) -> bool:
        """``XGetWindowAttributes`` 能不能拿到这个窗口（属性存在性）。

        ``XFixesSetWindowShapeRegion`` 对不存在的 XID 只会异步报错，所以先问一句
        更便宜：窗口没了就别建区域了，直接回退。
        """
        try:
            attrs = ctypes.create_string_buffer(512)
            return bool(self._x11.XGetWindowAttributes(
                self._display, ctypes.c_ulong(int(win_id)), attrs))
        except Exception:
            return False


# ---------------------------------------------------------------- 探测与缓存
_BACKEND = None
#: 探测结论：``None`` = 还没探过；``""`` = 可用；其他 = 不可用原因。
_PROBE_REASON: str | None = None
#: 回退日志只记一次：10ms 轮询下每次刷新都记一行会把日志刷满。
_LOGGED = False


def reset_state() -> None:
    """清空缓存（测试用；生产里只在进程退出时自然丢弃）。"""
    global _BACKEND, _PROBE_REASON, _LOGGED
    _BACKEND = None
    _PROBE_REASON = None
    _LOGGED = False


def _backend_cache():
    return _BACKEND


def set_backend_for_tests(backend) -> None:
    """注入后端（测试专用）：让调用层面不需要真的连 X。"""
    global _BACKEND, _PROBE_REASON
    _BACKEND = backend
    _PROBE_REASON = "" if backend is not None else "no-backend"


def drop_backend() -> None:
    """作废缓存：下一次 ``available()`` 会重新探测。

    失败后**必须**调用它。把坏后端记成好的会让回退变成"每拍失败一次"，而回退
    本该是终态（一次失败就换整窗开关，别在死路上反复试）。
    """
    global _BACKEND, _PROBE_REASON
    _BACKEND = None
    _PROBE_REASON = None


def _load(name: str):
    path = ctypes.util.find_library(name)
    if not path:
        raise OSError(f"找不到 {name}")
    return ctypes.CDLL(path)


def _bind_signatures(x11, xfixes) -> None:
    """按 Xlib / Xfixes 头文件钉死 ctypes 签名。

    **为什么必须显式写**：ctypes 默认 restype 是 ``int``，而 ``XserverRegion`` /
    ``Display*`` 在 LP64 上是 64 位。不声明就会把指针当 32 位整数接回来——在真机上
    表现为"区域句柄看着有值、设进去是垃圾"，而且只在 Linux 上出现（本机验不到）。
    签名逐条对应：

    - ``Display *XOpenDisplay(const char *)``
    - ``int XCloseDisplay(Display *)`` / ``int XFlush(Display *)``
    - ``int XSync(Display *, Bool)``
    - ``XErrorHandler XSetErrorHandler(XErrorHandler)``
    - ``Status XGetWindowAttributes(Display *, Window, XWindowAttributes *)``
    - ``Bool XFixesQueryExtension(Display *, int *, int *)``
    - ``XserverRegion XFixesCreateRegion(Display *, XRectangle *, int)``
    - ``void XFixesSetWindowShapeRegion(Display *, Window, int, int, int, XserverRegion)``
    - ``void XFixesDestroyRegion(Display *, XserverRegion)``
    """
    try:
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSetErrorHandler.restype = ctypes.c_void_p
        x11.XSetErrorHandler.argtypes = [ctypes.c_void_p]
        x11.XSetIOErrorHandler.restype = ctypes.c_void_p
        x11.XSetIOErrorHandler.argtypes = [ctypes.c_void_p]
        x11.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
        x11.XGetWindowAttributes.restype = ctypes.c_int

        xfixes.XFixesQueryExtension.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        xfixes.XFixesQueryExtension.restype = ctypes.c_int
        xfixes.XFixesCreateRegion.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_XRectangle), ctypes.c_int]
        xfixes.XFixesCreateRegion.restype = ctypes.c_ulong
        xfixes.XFixesSetWindowShapeRegion.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_ulong]
        xfixes.XFixesSetWindowShapeRegion.restype = None
        xfixes.XFixesDestroyRegion.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        xfixes.XFixesDestroyRegion.restype = None
    except AttributeError:
        # 老版本/裁剪过的 libXfixes 少了某个符号：留给探测层报 reason，不在这里抛。
        pass


def _probe_backend():
    """探测真后端：``(backend, "")`` 或 ``(None, reason)``。"""
    if sys.platform != "linux":
        return None, "not-linux"
    if not os.environ.get("DISPLAY"):
        return None, "no-display"
    try:
        x11 = _load("X11")
        xfixes = _load("Xfixes")
    except OSError:
        return None, "libxfixes-missing"

    _bind_signatures(x11, xfixes)

    try:
        display = x11.XOpenDisplay(None)
    except Exception:
        return None, "no-display-open"
    if not display:
        return None, "no-display-open"

    event_base = ctypes.c_int(0)
    error_base = ctypes.c_int(0)
    try:
        present = xfixes.XFixesQueryExtension(
            ctypes.c_void_p(display),
            ctypes.byref(event_base), ctypes.byref(error_base))
    except Exception:
        present = 0
    if not present:
        try:
            x11.XCloseDisplay(ctypes.c_void_p(display))
        except Exception:
            pass
        return None, "no-xfixes-extension"

    try:
        backend = _CtypesBackend(x11, xfixes, ctypes.c_void_p(display))
    except Exception:
        return None, "no-xfixes-backend"
    return backend, ""


def available() -> tuple[bool, str]:
    """本机能不能走 XFixes 输入区域：``(True, "")`` 或 ``(False, reason)``。

    结论缓存（5 种失败各自只探一次）。**回退日志只记一行**：这是"拿不到扩展就回退
    到今天的行为并记一行日志"那句话的落点。
    """
    global _BACKEND, _PROBE_REASON, _LOGGED
    if _PROBE_REASON is None:
        backend, reason = _probe_backend()
        _BACKEND = backend
        _PROBE_REASON = reason
        if reason and not _LOGGED:
            _LOGGED = True
            log.info("X11 输入区域不可用（%s）：退回整窗穿透开关", reason)
    return (_PROBE_REASON == "", _PROBE_REASON or "")


# ---------------------------------------------------------------- 落盘动作
def apply_with(backend, win_id: int, rects) -> Result:
    """把矩形序列设为窗口输入区域（后端注入 ⇒ 可离线验调用序列）。"""
    rects = tuple(tuple(int(v) for v in rect) for rect in rects)
    try:
        region = backend.create_region(rects)
    except Exception as exc:
        log.debug("建 XFixes 区域失败：%s", exc)
        return _fail("create-failed")

    failed = ""
    try:
        backend.set_input_region(int(win_id), region)
    except Exception as exc:
        log.debug("设 XFixes 输入形状失败：%s", exc)
        failed = "set-failed"
    finally:
        try:
            backend.destroy_region(region)
        except Exception:  # pragma: no cover - 销毁失败不影响结论
            pass
    if failed:
        return _fail(failed)

    try:
        backend.flush()
    except Exception:  # pragma: no cover - flush 失败下一拍会重设
        pass
    return _ok()


def clear_with(backend, win_id: int) -> Result:
    """显式清空：设**空区域**（整窗穿透），不是把窗口形状整个删掉。

    删掉输入形状会让服务器退回"按包围形状判"——那是整窗可点，与本意相反。
    """
    return apply_with(backend, win_id, ())


def _window_still_there(backend, win_id: int) -> bool:
    probe = getattr(backend, "window_exists", None)
    if not callable(probe):
        return True
    try:
        return bool(probe(win_id))
    except Exception:
        return False


def apply_input_region(win_id: int, rects) -> Result:
    """生产入口：探测（缓存）→ 落盘。任何失败都返回原因，绝不抛。"""
    applied, reason = available()
    if not applied:
        return _fail(reason)
    if not _window_still_there(_BACKEND, win_id):
        # 窗口已不在（XID 过期 / 平台重建中）：不是"回退到整窗开关"的理由，
        # 下一拍拿到新 XID 会重设。这里只如实返回，不动全局回退状态。
        return _fail("window-gone")
    result = apply_with(_BACKEND, win_id, rects)
    if not result.applied:
        # 一旦真失败就作废缓存：调用方据此退回整窗开关，不在死路上反复试。
        drop_backend()
        if not _LOGGED:
            log.info("X11 输入区域落盘失败（%s）：退回整窗穿透开关", result.reason)
    return result


def clear_input_region(win_id: int) -> Result:
    """生产入口：清空输入区域。"""
    applied, reason = available()
    if not applied:
        return _fail(reason)
    return clear_with(_BACKEND, win_id)
