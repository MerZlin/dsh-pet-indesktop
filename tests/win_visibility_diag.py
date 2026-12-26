# -*- coding: utf-8 -*-
"""桌宠合成窗可见性诊断（issue #392 取证用，只读，不碰桌宠进程）。

为什么需要它：issue #392 的现场证据里缺三项决定性判据——``IsWindowVisible``
的真实值、``WS_EX_TOPMOST`` 位与**真实 topmost 带位置**是否一致、窗口是否被
DWM 遮蔽（cloaked）。缺了这三项，"窗口藏了""窗口被挡住""窗口在画但排在普通窗
之后"三种截然不同的故障看起来都是"桌宠不见了"，而 ``PrintWindow`` 抓透明
分层窗拿到黑图是正常现象，不能当证据。

用法（桌宠复现时运行，不需要开发树以外的东西）：

    python tests/win_visibility_diag.py                # 自动找桌宠窗口
    python tests/win_visibility_diag.py 12345          # 指定 PID

判据与结论：

- ``IsWindowVisible=0`` → 真被隐藏（该查壳层的隐藏分支：全屏避让/托盘隐藏）；
- ``cloaked!=0`` → 被 DWM 遮蔽（虚拟桌面切换、挂起的 UWP 宿主等）；
- 位=1 但 z 序上方存在**非 topmost 可见窗** → issue #392 的特征串
  （"标志是 1，真实层级掉到普通窗之后"）；
- 三者都不成立 → 窗口在带内且可见，宠物本身没画出来（下一步查 sprite/素材）。
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

user32 = ctypes.windll.user32
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

WS_EX_TOPMOST = 0x00000008
GWL_EXSTYLE = -20
DWMWA_CLOAKED = 14

user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindowTextW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL


def _cloaked(hwnd: int) -> int:
    """DwmGetWindowAttribute(DWMWA_CLOAKED)：非 0 = DWM 遮蔽（=-1 表示读不到）。"""
    try:
        dwmapi = ctypes.windll.dwmapi
    except OSError:
        return -1
    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    value = ctypes.c_int(0)
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    return value.value if hr == 0 else -1


def _pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def _cls(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def _z_order() -> list[int]:
    """EnumWindows 自上而下的**全部**顶层窗（含隐藏窗，调用方自己筛）。"""
    out: list[int] = []

    def cb(hwnd, _lparam):
        out.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def describe(hwnd: int, order: list[int]) -> dict:
    idx = order.index(hwnd) if hwnd in order else None
    above = order[:idx] if idx is not None else []
    intruders = [w for w in above
                 if user32.IsWindowVisible(w)
                 and not (int(user32.GetWindowLongW(w, GWL_EXSTYLE)) & WS_EX_TOPMOST)]
    x, y, w, h = _rect(hwnd)
    return {
        "hwnd": hwnd,
        "pid": _pid(hwnd),
        "class": _cls(hwnd),
        "title": _title(hwnd),
        "rect": (x, y, w, h),
        "visible": bool(user32.IsWindowVisible(hwnd)),
        "iconic": bool(user32.IsIconic(hwnd)),
        "topmost": bool(int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & WS_EX_TOPMOST),
        "cloaked": _cloaked(hwnd),
        "z_rank": idx,
        "z_total": len(order),
        "non_topmost_above": [(_title(w) or _cls(w))[:32] for w in intruders[:3]],
    }


def verdict(rec: dict) -> str:
    if rec["cloaked"] > 0:
        return "被 DWM 遮蔽（虚拟桌面/挂起宿主），不是隐藏也不是层级问题"
    if not rec["visible"]:
        return "IsWindowVisible=0 → 真被隐藏（查壳层隐藏分支：全屏避让/托盘隐藏/屏迁移）"
    if rec["topmost"] and rec["non_topmost_above"]:
        return "位=1 但 z 序上方有非 topmost 窗 → issue #392 特征串（真实层级丢失）"
    if rec["topmost"]:
        return "在 topmost 带内且可见（层级正常）"
    return "非 topmost（用户关了置顶或窗口刚重建）"


def main(argv: list[str]) -> int:
    if sys.platform != "win32":
        print("本诊断仅支持 Windows")
        return 2
    pid = int(argv[1]) if len(argv) > 1 else None
    order = _z_order()
    targets = []
    for hwnd in order:
        rec = describe(hwnd, order)
        pet_like = "dsh-pet" in rec["title"] or "dsh-pet" in rec["class"]
        if pid is not None:
            if rec["pid"] != pid:
                continue
        elif not pet_like:
            continue
        targets.append(rec)
    if not targets:
        print("没找到桌宠窗口（桌宠没在跑，或用 PID 参数指定；"
               "自定义窗口标题不匹配时请传 PID）")
        return 1
    print(f"枚举 {len(order)} 个顶层窗，命中 {len(targets)} 个目标：")
    for rec in targets:
        x, y, w, h = rec["rect"]
        print(f"\nhwnd={rec['hwnd']:#x} pid={rec['pid']} class={rec['class']!r} "
              f"title={rec['title']!r}")
        print(f"  rect=({x},{y},{w}x{h}) visible={rec['visible']} "
              f"iconic={rec['iconic']} topmost={rec['topmost']} "
              f"cloaked={rec['cloaked']}")
        print(f"  z_rank={rec['z_rank']}/{rec['z_total']} "
              f"非 topmost 可见窗在其上方={rec['non_topmost_above']}")
        print(f"  判定：{verdict(rec)}")
    print("\n再补两条：① 该时间段日志里 grep '全屏状态变化' 与新增的 "
          "'合成窗隐藏/合成窗显示'；② 日志里的 tick 间隔 p50（帧心跳）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
