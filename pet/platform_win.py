# -*- coding: utf-8 -*-
"""
Win32 平台层 —— 从 pet/window.py 剥离（结构优化批 6-3）。

纯搬移：逐行搬移不改逻辑；ctypes 调用约定、argtypes 声明与搬移前逐字符一致。
这些是直接触碰原生 API 的代码，任何一处改动都可能造成真实崩溃。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint
from PySide6.QtGui import QCursor

from . import desktop_facts, platform_facts
from .per_pixel_input import PerPixelInputController

if TYPE_CHECKING:
    from .window import PetWindow


# ---- Win32：全屏判定用常量/结构 ----
GWL_STYLE = -16             # GetWindowLongW：取窗口样式
GWL_EXSTYLE = -20           # GetWindowLongW：取扩展样式
_WS_CAPTION = 0x00C00000    # WS_BORDER | WS_DLGFRAME（带标题栏）
_WS_EX_TOPMOST = 0x00000008  # 置顶：真全屏游戏/视频几乎必带，普通最大化窗口不带
_WS_EX_TRANSPARENT = 0x00000020
# 不接收激活：鼠标点击不夺前台（issue #98）。工具窗口（Tool）不带该位时，
# 点击桌宠会把它变成前台窗口，用户随后的键盘输入全部落到桌宠上，而桌宠不处理
# Ctrl+C/Ctrl+V —— 观感就是"整机复制粘贴失效"，点回原窗口或退出桌宠才恢复。
_WS_EX_NOACTIVATE = 0x08000000

# ---- Win32：置顶重申（SetWindowPos）用常量 ----
_HWND_TOPMOST = -1      # 插到 topmost 带最上（每次调用都重排，不只是置样式位）
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010

# ---- Win32：Shell「不是全屏应用」豁免用属性名 ----
_NON_RUDE_PROP = "NonRudeHWND"


class _WinRect(ctypes.Structure):
    _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                ('right', ctypes.c_long), ('bottom', ctypes.c_long)]


class _WinMonitorInfo(ctypes.Structure):
    """GetMonitorInfoW 的 MONITORINFO（只读 rcMonitor：显示器完整几何，物理像素）。"""
    _fields_ = [('cbSize', ctypes.c_ulong), ('rcMonitor', _WinRect),
                ('rcWork', _WinRect), ('dwFlags', ctypes.c_ulong)]


def _set_windows_click_through(hwnd: int, enabled: bool, user32=None) -> bool:
    """切换 layered HWND 的输入穿透扩展样式。"""
    user32 = user32 or ctypes.windll.user32
    style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
    updated = style | _WS_EX_TRANSPARENT if enabled else style & ~_WS_EX_TRANSPARENT
    if updated == style:
        return False
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, updated)
    return True


def _set_windows_no_activate(hwnd: int, user32=None) -> bool:
    """置位 WS_EX_NOACTIVATE：鼠标点击桌宠不再夺走前台/键盘焦点（issue #98）。

    只影响"激活"：窗口照样收到鼠标与键盘消息（点击、拖拽、逐像素穿透判定都不
    受影响，实测点击仍能进 mousePressEvent），但不会成为前台窗口，因此用户正在
    编辑的应用保持前台与输入焦点——Ctrl+C/Ctrl+V 不会再落到桌宠上。

    与改 flags 不同，这里只改扩展样式位，不重建原生窗口。
    返回 True 表示本次真的改了样式。
    """
    user32 = user32 or ctypes.windll.user32
    style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
    updated = style | _WS_EX_NOACTIVATE
    if updated == style:
        return False
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, updated)
    return True


def _set_windows_topmost(hwnd: int, on: bool, user32=None) -> bool:
    """原生重设置顶：``SetWindowPos(HWND_TOPMOST / HWND_NOTOPMOST)``。

    与 Qt ``WindowStaysOnTopHint`` 的差别正是这里存在的理由：Qt 只在 flags
    **变化**时写一次 ``WS_EX_TOPMOST``，此后窗口只是"身在 topmost 带里"，而带内
    先后仍由"谁最近被激活/显示"决定；带 ``WindowDoesNotAcceptFocus`` 的窗口
    （灵动岛、桌宠）从不激活，一旦被别的 topmost 窗（本进程聊天窗/设置窗/气泡、
    第三方置顶工具）盖住就再也不会自己回来。本函数**每次调用都重排 z 序**，
    把窗口重新插到 topmost 带最上。

    ``SWP_NOACTIVATE``：只改 z 序、不夺用户键盘焦点（与 issue #98 同口径）；
    ``SWP_NOMOVE``/``SWP_NOSIZE``：不动几何，不产生重排/重绘。
    ``user32=None`` 时取真实 user32 并声明 argtypes——64 位下 HWND 是指针，
    不声明会被 ctypes 默认 int32 截断成无效句柄（口径同 6ebfd2b 的
    ``platform_win.py::_set_windows_topmost``）。返回 API 是否成功。
    """
    if user32 is None:
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
    return bool(user32.SetWindowPos(
        hwnd,
        _HWND_TOPMOST if on else _HWND_NOTOPMOST,
        0, 0, 0, 0,
        _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE,
    ))


def _set_windows_non_rude_hwnd(hwnd: int, user32=None) -> bool:
    """告诉 Shell「本窗不是全屏应用」：任务栏不再被压到 z 序底部。

    背景（issue #296）：Shell 的 "rude window manager" 按几何判定全屏应用——
    铺满整块显示器的窗口会让任务栏移到 z 序底部，用户观感是「任务栏被所有
    悬浮窗挡住」。overlay 合成窗铺满 ``screen.geometry()``（含任务栏），
    4.3.0 默认 overlay 后高概率复现；4.2.1 的 legacy 小窗不受影响。

    MS 文档（``ITaskbarList2::MarkFullscreenWindow`` Remarks）：自 Windows 7
    起，``SetProp(hwnd, L"NonRudeHWND", HANDLE(TRUE))`` 可豁免该判定；它与
    ``MarkFullscreenWindow(FALSE)`` 的差别是 Shell **不会**回落到自动检测。

    **必须在窗口显示之前调用**（本机探针：Qt ``showEvent`` 时原生窗
    ``IsWindowVisible=False``，满足前置条件）。属性挂在 HWND 上：
    ``setWindowFlag`` 重建原生窗后丢失，靠下一次 ``showEvent`` 重放。

    ``user32=None`` 时取真实 user32 并声明 argtypes——64 位下 HWND/HANDLE 是
    指针，不声明会被 ctypes 默认 int32 截断成无效句柄（同
    ``_set_windows_topmost`` 的 6ebfd2b 口径）。返回 API 是否成功。
    """
    if user32 is None:
        user32 = ctypes.windll.user32
        user32.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
        user32.SetPropW.restype = wintypes.BOOL
    return bool(user32.SetPropW(hwnd, _NON_RUDE_PROP, ctypes.c_void_p(1)))


class WindowsPerPixelInputController(PerPixelInputController):
    """根据光标所在像素动态切换 layered window 的输入穿透。

    HTTRANSPARENT 只能继续命中当前线程的窗口，无法穿透到其他应用。
    WS_EX_TRANSPARENT 会让 Windows 在命中时跳过 layered 桌宠窗口；独立
    定时器在窗口不再收到鼠标消息时仍能检测光标并恢复角色区域交互。

    判定 / 定档 / 拖拽 / 轮询表生命周期在 ``pet/per_pixel_input.py``（两个平台
    唯一一份）；本类只留 Win32 落点：读光标、写扩展样式位、样式缓存与低频校正。
    """

    #: 穿透态缓存不设过期时间，但每 N 次 refresh 无条件重读一次窗口样式
    #: （低频校正）：旧实现每 10ms 读一次样式，任何外部改写都会在一个 tick
    #: 内被纠正（``platform_win.py::WindowsPerPixelInputController._apply_through`` 的收敛契约就建立在这上面）；缓存后仍需
    #: 兜住「不知道是谁改了样式」的情况，代价是 10ms 档 1 次读/秒。
    RECHECK_EVERY_N_REFRESHES = 100

    _LOG_NAME = "Windows"

    # 类级默认值：既有测试用 object.__new__ 绕过 __init__ 拼控制器，
    # 读这些字段必须是安全的（未初始化 = 缓存无效，必然重放一次样式）。
    _applied_through: bool | None = None
    _applied_hwnd: int | None = None
    _applied_mouse_through: bool | None = None
    _refreshes_since_read: int = 0

    # ---------------------------------------------------------------- Win32 落点
    def __init__(self, window: "PetWindow") -> None:
        super().__init__(window)

    def _cursor_pos(self) -> QPoint:
        """当前光标位置（真 ``QCursor`` 读取点：测试 patch 的就是本模块的它）。"""
        return QCursor.pos()

    def _apply_through(self, enabled: bool) -> None:
        """把目标穿透态写进窗口样式；状态未变时不再读样式（O2）。

        跳过条件（四个条件同时成立才跳过）：
        1. 句柄未变——``setWindowFlags`` 之类的原生窗口重建会让样式归零，
           句柄变了必须重放；
        2. 目标态未变——逐像素命中的结论与上次相同；
        3. ``window.mouse_through`` 未变——仓库内唯一的外部样式写入口
           （``window.py::PetWindow._apply_effective_mouse_through``）必定先改这个标志
           再写样式，标志变了即说明样式可能已被改写，缓存立即作废；
        4. 未到低频校正窗口——每 ``RECHECK_EVERY_N_REFRESHES`` 次 refresh
           无条件重读一次，兜住未知的外部改写（见该类常量注释）。

        为什么可以跳过 Win32 读：``_set_windows_click_through`` 的唯一作用就是
        把样式收敛到目标态，它自己的早退判断（读到的样式 == 目标）正是我们要
        省掉的那次读；缓存失效的四个入口覆盖了窗口重建/外部改写/停表恢复。
        """
        win = self._window
        hwnd = int(win.winId())
        mouse_through = bool(getattr(win, "mouse_through", False))
        self._refreshes_since_read += 1
        cache_valid = (
            self._applied_through == enabled
            and self._applied_hwnd == hwnd
            and self._applied_mouse_through == mouse_through
            and self._refreshes_since_read < self.RECHECK_EVERY_N_REFRESHES
        )
        if cache_valid:
            return
        _set_windows_click_through(hwnd, enabled)
        self._applied_through = enabled
        self._applied_hwnd = hwnd
        self._applied_mouse_through = mouse_through
        self._refreshes_since_read = 0

    def _invalidate_through_cache(self) -> None:
        """缓存作废（停表/恢复时调用）：下次 refresh 必然重读样式。

        低频校正计数一并归零：作废之后的第一拍必定真读一次（缓存无效路径），
        校正窗口从那一拍重新起算。
        """
        self._applied_through = None
        self._applied_hwnd = None
        self._applied_mouse_through = None
        self._refreshes_since_read = 0


_FS_SKIP_CLASSES = {
    'Progman', 'WorkerW', 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd',
    'Windows.UI.Core.CoreWindow',  # 开始菜单/通知中心全屏层
}

# 已知覆盖层工具进程（截图/取色工具的全屏监听层不是"全屏应用"）：
# 实测 PixPin（pixpin.exe）打字时热键监听闪现全屏覆盖层曾致桌宠误隐藏频闪
_FS_SKIP_PROCS = {'pixpin.exe', 'snipaste.exe'}


def _fullscreen_geometry_hit(l: float, t: float, r: float, b: float,
                             geom, has_caption: bool, topmost: bool = False) -> bool:
    """覆盖整屏几何，且（无标题栏 或 置顶）= 真全屏。

    判据组合的原因：
    - 带标题栏的普通/最大化窗口（含 Windows 自动隐藏任务栏场景）不置顶 → 排除；
    - 真全屏游戏/视频：多数去掉标题栏（无标题栏直接命中）；Unity/UE 系游戏
      （如绝区零）全屏时保留 WS_CAPTION 样式位但几乎必带 WS_EX_TOPMOST，用
      置顶位兜住；
    - 已最大化后按 F11 的窗口（IsZoomed 仍为真、标题栏被清掉）也正常命中。

    geom 兼容 QRect（方法访问）与 win32 RECT（属性访问）。
    """
    if has_caption and not topmost:
        return False
    gl = geom.left() if callable(getattr(geom, "left", None)) else geom.left
    gt = geom.top() if callable(getattr(geom, "top", None)) else geom.top
    gr = geom.right() if callable(getattr(geom, "right", None)) else geom.right
    gb = geom.bottom() if callable(getattr(geom, "bottom", None)) else geom.bottom
    return l <= gl and t <= gt and r >= gr and b >= gb


def _fs_user_busy_state() -> tuple[bool, int]:
    """SHQueryUserNotificationState：Windows 自报的全屏/演示忙状态。

    与几何判定互补——几何判定在 DPI 虚拟化、跨屏、DWM 边界差异下可能漏判，
    而这个 API 是 Windows 自己（Focus Assist/通知静默）判定"用户正在
    全屏"的依据，游戏和全屏视频都会触发。返回 (是否全屏忙, 原始状态值)。
    """
    if not platform_facts.is_windows():
        return False, -1
    try:
        state = ctypes.c_int(0)
        hr = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr != 0:  # S_OK
            return False, -1
        # 3=QUNS_RUNNING_D3D_FULL_SCREEN 4=QUNS_PRESENTATION_MODE——只认这两个
        # 无歧义「真全屏应用」信号。QUNS_BUSY(2) 不收：Win11 下它对任意全屏
        # 置顶窗（包括本进程自己的 overlay 合成窗）都会报 BUSY——overlay 可见
        # → BUSY=2 → 判全屏 → 隐藏 → BUSY 消退 → 显示 → BUSY=2……实机抓到
        # 1Hz 自激频闪（2026-09-23，soak 日志逐秒翻转 64 次）。真全屏游戏/
        # 视频仍由 QUNS=3 或几何判定（覆盖整屏+无标题栏/置顶）覆盖，不损失。
        return state.value in (3, 4), state.value
    except Exception:
        return False, -1


def _fg_fullscreen_probe() -> tuple[bool, str]:
    """前台窗口全屏探测，返回 (是否全屏, 诊断描述)。

    可在任意线程调用——不触碰 Qt 对象。判定链：
    1. desktop_facts.foreground_window_info()：排除不可见/最小化/cloaked
       窗口，取 DWM 框架边界（物理像素，与本进程 DPI awareness 一致）；
    2. 排除本进程、已知覆盖层工具进程（_FS_SKIP_PROCS）与 shell 窗口；
    3. 排除 WS_EX_TOOLWINDOW 工具窗口（截图覆盖层/输入法候选框/悬浮面板）；
    4. 几何判定：窗口覆盖所在显示器完整几何（含任务栏），且无标题栏或置顶；
    5. 兜底判定：Windows SHQueryUserNotificationState 报告全屏忙状态。
    """
    if not platform_facts.is_windows():
        return False, "非 Windows"
    u32 = ctypes.windll.user32
    # 句柄是 64 位指针：显式声明签名，避免 ctypes 默认 int32 截断
    u32.MonitorFromWindow.restype = wintypes.HANDLE
    u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetClassNameW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
    info = desktop_facts.foreground_window_info()
    if not info:
        return False, "无可判定前台窗口(不可见/最小化/cloaked)"
    hwnd = info['hwnd']
    # 排除本进程与其他变体/多开的桌宠进程（置顶小窗，几何不会误判，
    # 但 SHQueryUserNotificationState 兜底需要进程名兜底排除）
    proc = info.get('process', '')
    if info.get('pid') == os.getpid() or proc.lower().startswith('dsh-pet-'):
        return False, f"前台是桌宠自身 {proc}"
    # 已知覆盖层工具进程永不视为全屏（实测：PixPin 截屏覆盖层全屏无边框置顶，
    # 用户打字时其热键监听闪现覆盖层 → 误命中全屏 → 桌宠频闪）。
    if proc.lower() in _FS_SKIP_PROCS:
        return False, f"覆盖层工具进程 {proc}"
    # 排除桌面/任务栏等 shell 窗口
    buf = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, buf, 256)
    cls = buf.value
    if cls in _FS_SKIP_CLASSES:
        return False, f"shell 窗口 {cls}"

    style = u32.GetWindowLongW(hwnd, GWL_STYLE)
    has_caption = bool(style & _WS_CAPTION)
    exstyle = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    topmost = bool(exstyle & _WS_EX_TOPMOST)
    # 工具窗口（WS_EX_TOOLWINDOW：截图覆盖层/输入法候选框/悬浮面板）永不视为
    # 全屏——实测 PixPin 截屏覆盖层（全屏、无标题栏、置顶）曾触发桌宠误隐藏
    # 频闪（用户打字时 PixPin 覆盖层闪现 → 几何覆盖误判全屏）。
    if exstyle & 0x00000080:  # WS_EX_TOOLWINDOW
        return False, f"工具窗口 cls={cls} proc={info.get('process', '')}"
    x, y, w, h = info['rect']
    # 窗口所在显示器的完整几何（与 GetWindowRect/DWM 边界同为
    # 本进程 DPI awareness 下的坐标，天然一致）
    mon = u32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    mi = _WinMonitorInfo()
    mi.cbSize = ctypes.sizeof(_WinMonitorInfo)
    if not u32.GetMonitorInfoW(mon, ctypes.byref(mi)):
        return False, f"GetMonitorInfoW 失败 cls={cls}"
    if _fullscreen_geometry_hit(
            x, y, x + w, y + h, mi.rcMonitor, has_caption, topmost):
        return True, f"几何覆盖 cls={cls} proc={info.get('process', '')}"
    busy, bstate = _fs_user_busy_state()
    if busy:
        return True, (f"SHQueryUserNotificationState={bstate} "
                      f"cls={cls} proc={info.get('process', '')}")
    detail = (f"未命中 cls={cls} proc={info.get('process', '')} "
              f"caption={has_caption} topmost={topmost} "
              f"rect=({x},{y},{x + w},{y + h}) "
              f"monitor=({mi.rcMonitor.left},{mi.rcMonitor.top},"
              f"{mi.rcMonitor.right},{mi.rcMonitor.bottom}) busy={bstate}")
    return False, detail


def _fg_fullscreen_win32() -> bool:
    """前台窗口是否真全屏。仅返回布尔值，诊断细节见 _fg_fullscreen_probe。"""
    try:
        return _fg_fullscreen_probe()[0]
    except Exception:
        return False


def _register_windows_hotkey(hotkey_id: int, modifiers: int, vk: int,
                             hwnd: int = 0, user32=None) -> bool:
    """注册一个**系统级**热键：``RegisterHotKey(hwnd, id, modifiers, vk)``。

    ``hwnd=0`` 表示绑到本线程的消息队列——本进程的 Qt 消息循环会把它转成
    ``WM_HOTKEY`` 送给原生事件过滤器（见 ``pet/hotkeys.py``）。

    为什么必须走 Win32：桌宠的合成窗是「不接受焦点」的置顶窗，Qt 的
    ``QShortcut``/``QKeySequence`` 只在窗口有焦点时有效，对桌宠等于永远不触发。
    返回 API 是否成功：``False`` 绝大多数情况是**这个组合已被别的程序占用**
    （Windows 的全局热键表是独占的），要如实报给用户，不能静默。

    ``user32=None`` 时取真实 user32 并声明 argtypes——口径同
    :func:`_set_windows_topmost`（64 位下 HWND 不声明会被截断）。
    """
    if user32 is None:
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [
            wintypes.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
        ]
        user32.RegisterHotKey.restype = wintypes.BOOL
    return bool(user32.RegisterHotKey(hwnd, int(hotkey_id), int(modifiers), int(vk)))


def _unregister_windows_hotkey(hotkey_id: int, hwnd: int = 0, user32=None) -> bool:
    """注销热键：``UnregisterHotKey(hwnd, id)``（幂等，未注册时返回 False）。"""
    if user32 is None:
        user32 = ctypes.windll.user32
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
    return bool(user32.UnregisterHotKey(hwnd, int(hotkey_id)))
