# -*- coding: utf-8 -*-
"""X11 桌面兼容层（4.5 A13，PR #245 的 ``platform_linux``）。

**这个文件存在的理由只有三条**，每一条都是 Linux 上"窗口看起来在那儿、行为不对"
的具体成因：

1. **工作区（虚拟桌面）跟随**。桌宠是常驻窗口，用户切工作区时它应该跟着出现在每个
   工作区；X11 上这件事由 EWMH 的 ``_NET_WM_DESKTOP`` 属性表达（``0xFFFFFFFF`` =
   所有桌面）。窗口管理器不会替我们做，只能自己写这个属性。
2. **合成窗（frameless + translucent）的真实全局原点**。``QWidget.mapToGlobal`` 给
   的是 **client** 原点；窗口被 WM 加上装饰或重新居中之后，client 原点与用户看到的
   那个矩形不是同一个点。EWMH 的 ``_NET_FRAME_EXTENTS`` 给出「frame 到 client」的
   四边距离，补偿之后才是**真实的全局原点**。气泡定位按全局矩形算，差几像素就是
   "气泡飘在桌宠旁边"。
3. **透明脏区必须显式作废**。X11 没有 Windows 的逐像素 alpha 合成语义：搬动一个
   半透明窗口之后，旧位置那一片不一定会被父窗口重画，于是留下"鬼影"。把「旧矩形 ∪
   新矩形」显式作废（:func:`translucent_dirty_rect`）是能落地的做法。

**本机（Windows）无法验证**：本仓库的开发机是 Windows，没有 X11 会话。所以这个文件
被切成两层，验收也只到第一层——

- **纯逻辑层**（本模块的大部分）：会话种类判定、frame extents 补偿、脏区并集、
  要写的属性三元组。它们全是纯函数，在 Windows 上照样能跑真值表
  （``tests/test_platform_linux_x11.py``）——这层没有"猜"的成分，几何与协议值都是
  EWMH 规范原文。
- **执行层**（:func:`apply_all_workspaces` / :func:`query_frame_extents`）：``ctypes``
  调 ``libxcb.so.1``，**只在 ``sys.platform == "linux"`` 且确有 X11 时**才会被走到。
  它靠"失败就返回一句人话原因"来保证不把桌宠拖下水（缺 libxcb、X 连不上、原子不认，
  三种都有单独的原因），但**真机上写属性成没成、WM 认不认，本机验不了**（K 类，
  见报告）。

Qt 依赖**刻意不进来**：本模块只吃整数与字符串，所有 Qt 对象留在 ``speech_bubble`` /
``overlay_window`` 那一侧。这样几何真值表不需要建窗口就能跑，也避免"为了测一个原点
计算去起 QApplication"。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import sys
import time

log = logging.getLogger(__name__)

#: EWMH「所有工作区」的哨兵值（``_NET_WM_DESKTOP`` 的取值）。
ALL_DESKTOPS = 0xFFFFFFFF

#: 要写的属性名与它的类型名（EWMH 规定 ``_NET_WM_DESKTOP`` 是 ``CARDINAL``）。
DESKTOP_ATOM_NAME = "_NET_WM_DESKTOP"
CARDINAL_TYPE_NAME = "CARDINAL"

#: frame extents 的读取缓存时长（秒）。WM 改装饰（最大化/切主题）不频繁，
#: 每次气泡落位都去问一遍 X 不值得。
FRAME_EXTENTS_TTL_SECONDS = 2.0


def session_kind() -> str:
    """当前图形会话的类型：``"x11"`` / ``"wayland"`` / ``"other"``。

    判定顺序是刻意的：**``WAYLAND_DISPLAY`` 优先于 ``DISPLAY``**。Wayland 会话里
    ``DISPLAY`` 通常**也存在**（XWayland 兼容层），先看 ``DISPLAY`` 会把每个 Wayland
    会话都误判成 X11，于是我们去写一个 XWayland 代理窗口的 EWMH 属性——那条路在
    Wayland 合成器眼里没有意义（它不读 EWMH 的虚拟桌面），纯粹白做。
    """
    if sys.platform != "linux":
        return "other"
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "other"


def enabled() -> bool:
    """本平台是否该走这条兼容层（**只有真 X11**）。

    非 Linux、无显示器、Wayland 一律 ``False``——调用点据此**一个字节都不改**原来的
    行为（Windows 上这条链路的输出必须与引入之前逐位一致）。
    """
    return session_kind() == "x11"


def desktop_property_request() -> tuple[str, str, int, tuple[int, ...]]:
    """要写的属性：``(属性名, 类型名, 格式, 数据)``。

    单独抽成函数是为了让它能被真值表钉住——EWMH 的 ``_NET_WM_DESKTOP`` 必须是
    ``CARDINAL`` / 32 位 / 一个 ``0xFFFFFFFF``。写成 ``STRING`` 或 64 位，WM 会静默
    忽略（不报错，属性就在那儿但没人读），那是最难查的一类失败。
    """
    return (DESKTOP_ATOM_NAME, CARDINAL_TYPE_NAME, 32, (ALL_DESKTOPS,))


def corrected_origin(
    point: tuple[int, int],
    extents: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> tuple[int, int]:
    """把 Qt 报的 **client** 全局原点补偿成用户看到的那个矩形的原点。

    ``extents`` 是 EWMH ``_NET_FRAME_EXTENTS`` 的 ``(left, right, top, bottom)``：
    frame 比 client 每边多出多少像素。补偿量就是左上两个值——**只加不减**，因为
    client 永远在 frame 之内（``left`` / ``top`` 非负）。下界按 0 夹取：脏数据（某个
    WM 把 extents 报成负数）不许把窗口推出屏幕。
    """
    left, _right, top, _bottom = (int(value) for value in extents)
    x, y = point
    return (int(x) + max(0, left), int(y) + max(0, top))


def translucent_dirty_rect(
    old: tuple[int, int, int, int] | None,
    new: tuple[int, int, int, int] | None,
) -> tuple[int, int, int, int] | None:
    """搬动一个半透明窗口后必须重画的那块区域：``旧 ∪ 新``（``(x, y, w, h)``）。

    两边都为空（第一次落位且没有旧位置）时返回 ``None``——没有要作废的东西。只有一边
    时返回那一边：首次落位要重画新位置，销毁/隐藏要重画旧位置。
    """
    if old is None:
        return new
    if new is None:
        return old
    ox, oy, ow, oh = (int(v) for v in old)
    nx, ny, nw, nh = (int(v) for v in new)
    left = min(ox, nx)
    top = min(oy, ny)
    right = max(ox + ow, nx + nw)
    bottom = max(oy + oh, ny + nh)
    return (left, top, max(0, right - left), max(0, bottom - top))


# ---------------------------------------------------------------- 执行层（仅 X11）
_frame_cache: tuple[float, tuple[int, int, int, int]] | None = None
_lib_cache: object | None = None
_lib_failed = False


def _load_xcb():
    """拿 ``libxcb.so.1`` 的函数表；拿不到返回 ``None``（并只记一次）。

    只登记本模块真正用到的四个函数（``connect`` / ``disconnect`` / ``intern_atom`` /
    ``change_property`` / ``get_property``）。**不设 ``argtypes`` 到共享的
    ``ctypes.CDLL`` 实例上**——曾经有一批 bug 是"两个模块给同一个全局函数设了不同
    签名"，所以这里用私有的 ``CDLL`` 实例（与 ``platform_win`` 的私有绑定同一纪律）。
    """
    global _lib_cache, _lib_failed
    if _lib_cache is not None or _lib_failed:
        return _lib_cache
    if not enabled():
        _lib_failed = True
        return None
    try:
        name = ctypes.util.find_library("xcb") or "libxcb.so.1"
        lib = ctypes.CDLL(name)
        lib.xcb_connect.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        lib.xcb_connect.restype = ctypes.c_void_p
        lib.xcb_connection_has_error.argtypes = [ctypes.c_void_p]
        lib.xcb_connection_has_error.restype = ctypes.c_int
        lib.xcb_disconnect.argtypes = [ctypes.c_void_p]
        lib.xcb_disconnect.restype = None
        lib.xcb_intern_atom.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint16, ctypes.c_char_p,
        ]
        lib.xcb_intern_atom.restype = ctypes.c_void_p
        lib.xcb_intern_atom_reply.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                              ctypes.c_void_p]
        lib.xcb_intern_atom_reply.restype = ctypes.c_void_p
        lib.xcb_change_property.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_void_p,
        ]
        lib.xcb_change_property.restype = ctypes.c_int
        lib.xcb_flush.argtypes = [ctypes.c_void_p]
        lib.xcb_flush.restype = ctypes.c_int
        lib.xcb_get_property.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ]
        lib.xcb_get_property.restype = ctypes.c_void_p
        lib.xcb_get_property_reply.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                               ctypes.c_void_p]
        lib.xcb_get_property_reply.restype = ctypes.c_void_p
        lib.xcb_get_property_value.argtypes = [ctypes.c_void_p]
        lib.xcb_get_property_value.restype = ctypes.POINTER(ctypes.c_uint32)
        lib.xcb_get_property_value_length.argtypes = [ctypes.c_void_p]
        lib.xcb_get_property_value_length.restype = ctypes.c_int
        lib.free.argtypes = [ctypes.c_void_p]
        lib.free.restype = None
    except Exception:
        log.debug("libxcb 不可用（X11 兼容层关闭）", exc_info=True)
        _lib_failed = True
        return None
    _lib_cache = lib
    return lib


def _with_connection(callback):
    """开一个一次性 X 连接跑 ``callback(conn, lib, root)``，无论成败都断开。

    返回 ``(结果, 原因)``：原因为空串表示这一趟没有问题。**一次一个连接**是有意的：
    桌宠是常驻进程，长期挂一个 X 连接意味着 X 重启/合成器重启之后所有后续调用都对着
    一个死连接失败，而"每次开、每次关"最多多花几百微秒，且天然自愈。
    """
    lib = _load_xcb()
    if lib is None:
        return None, "本机没有可用的 libxcb（X11 兼容层不生效）"
    error = ctypes.c_int(0)
    conn = lib.xcb_connect(None, ctypes.byref(error))
    if not conn or lib.xcb_connection_has_error(conn):
        if conn:
            lib.xcb_disconnect(conn)
        return None, "连不上 X 服务器（DISPLAY 无效或已断开）"
    try:
        setup_root = 0  # 0 = 让 X 自己解析 root（xcb 的 RootWindow 常量）
        return callback(conn, lib, setup_root), ""
    except Exception as exc:
        log.debug("X11 兼容层调用失败", exc_info=True)
        return None, f"X11 调用失败（{exc.__class__.__name__}）"
    finally:
        lib.xcb_disconnect(conn)


def _intern(conn, lib, name: str) -> int:
    cookie = lib.xcb_intern_atom(conn, 0, len(name), name.encode("utf-8"))
    reply = lib.xcb_intern_atom_reply(conn, cookie, None)
    if not reply:
        raise RuntimeError(f"intern_atom({name}) 无应答")
    # xcb_intern_atom_reply_t: response_type(u8) pad(u8) sequence(u16) length(u32) atom(u32)
    atom = ctypes.cast(reply, ctypes.POINTER(ctypes.c_uint32))
    value = int(atom[3])
    lib.free(reply)
    return value


def apply_all_workspaces(window_id: int) -> str:
    """把窗口钉到**所有工作区**（EWMH ``_NET_WM_DESKTOP = 0xFFFFFFFF``）。

    返回空串 = 已下发；非空 = 人话原因（**不抛**：桌宠不能因为"工作区跟随没生效"
    就起不来）。``window_id`` 是 ``QWindow.winId()`` 的整数形态（X11 上就是 XID）。
    """
    if not enabled():
        return "不是 X11 会话（Wayland 不读 EWMH 的虚拟桌面）"
    if not window_id:
        return "窗口还没有原生句柄（先 show 再调用）"
    name, type_name, fmt, data = desktop_property_request()

    def _run(conn, lib, root) -> bool:
        atom = _intern(conn, lib, name)
        type_atom = _intern(conn, lib, type_name)
        payload = (ctypes.c_uint32 * len(data))(*data)
        lib.xcb_change_property(
            conn, 0,  # 0 = PROP_MODE_REPLACE
            ctypes.c_uint32(window_id), ctypes.c_uint32(atom), ctypes.c_uint32(type_atom),
            fmt, len(data), ctypes.cast(payload, ctypes.c_void_p),
        )
        lib.xcb_flush(conn)
        return True

    _result, reason = _with_connection(_run)
    if reason:
        return reason
    # **不解读返回值**：``xcb_change_property`` 是 void 请求，错误只能靠
    # ``xcb_request_check`` 取，而"属性写进去了"与"窗口管理器采纳了"是两件事
    # （EWMH 只规定客户端怎么表达意图）。这里如实说"已下发"——是否真的在每个
    # 工作区可见，只能在真机上用 xprop / 切工作区确认（本机无 X11，未验）。
    return ""


def query_frame_extents(window_id: int) -> tuple[int, int, int, int]:
    """读窗口的 ``_NET_FRAME_EXTENTS``；读不到一律 ``(0, 0, 0, 0)``（带 TTL 缓存）。

    ``(0, 0, 0, 0)`` 是**安全默认**：没有装饰信息时"client 原点就是用户看到的原点"，
    与引入本补偿之前的行为一致。读不到不是错误——很多 WM 对无边框窗口根本不设这个
    属性，那正是"不需要补偿"的形状。
    """
    global _frame_cache
    zero = (0, 0, 0, 0)
    if not enabled():
        return zero
    now = time.monotonic()
    if _frame_cache is not None and now - _frame_cache[0] < FRAME_EXTENTS_TTL_SECONDS:
        return _frame_cache[1]
    if not window_id:
        return zero

    def _run(conn, lib, root) -> tuple[int, int, int, int]:
        atom = _intern(conn, lib, "_NET_FRAME_EXTENTS")
        cookie = lib.xcb_get_property(
            conn, 0, ctypes.c_uint32(window_id), ctypes.c_uint32(atom),
            ctypes.c_uint32(0),  # 0 = ANY type
            0, 4,               # offset, length（四个 CARDINAL）
        )
        reply = lib.xcb_get_property_reply(conn, cookie, None)
        if not reply:
            return zero
        try:
            length = int(lib.xcb_get_property_value_length(reply) or 0)
            if length < 4:
                return zero
            values = lib.xcb_get_property_value(reply)
            return tuple(int(values[index]) for index in range(4))
        finally:
            lib.free(reply)

    result, reason = _with_connection(_run)
    if reason:
        log.debug("读 frame extents 失败：%s", reason)
        result = zero
    _frame_cache = (now, result)
    return result


def reset_state() -> None:
    """清掉 frame extents 缓存（测试与"刚换过窗口装饰"时用）。"""
    global _frame_cache
    _frame_cache = None
