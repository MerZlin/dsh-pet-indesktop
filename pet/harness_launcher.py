# -*- coding: utf-8 -*-
"""一键启动 DeepSeek Harness（dsh web 默认端口 38080；或桌面端应用）。

双目标（2026-10）：``launch_harness(..., target=)`` 接受 ``"auto" | "service" |
"web" | "desktop"``——auto 与 service 都是「只拉起 dsh 服务」（不开浏览器、不开
界面），web/desktop 是显式要界面的选择。auto 曾经按「检测到桌面端安装就走桌面端」
解析，那会让每次桌宠自启都把整个桌面端 GUI 拉起来；自启的本意只是拉起服务，
故（2026-10 产品口径）auto 恒等于 service，不再做任何桌面端探测。桌面端探测与
自动拉起**目前仅 Windows**：显式 desktop 在非 Windows 上报 ``unsupported``
（不 Popen 目录、也不静默改开网页）。桌面端是用户的主力 GUI 应用：由桌宠拉起
只登记不杀（退出收口只覆盖 web 服务进程）。


启动命令解析按可靠性级联（适配不同安装方式/不同 PATH 的电脑）：

1. PATH 上的 `dsh`（npm/pnpm/yarn/bun 全局安装、或用户自建软链）；
2. `node` + npm 全局包内的 `@deepseek-ai/dsh/lib/bin.js`；
3. 官方推荐的 `npx --yes @deepseek-ai/dsh web`（未安装时自动拉取，
   见 https://github.com/deepseek-ai/DeepSeek-Harness 运行文档）。

macOS：Finder 启动的 .app 环境 PATH 极简，本模块会额外探测 Homebrew、
nvm、volta、bun、pnpm 等常见安装目录后回退 npx；需要机器装有 Node.js。
Windows：Explorer / 开机自启的进程环境块是登录时的旧值，除增强 PATH 外还会
探测 nvm-windows（`%NVM_HOME%\v*`）等全局包目录。

行为：探测端口 —— 已在运行则直接打开浏览器；未运行则后台拉起
（Windows 隐藏窗口脱离进程 / POSIX 新会话），就绪后自动打开浏览器。
"""
from __future__ import annotations

import http.client
import json
import locale
import logging
import os
import re
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path

from . import platform_facts
from .node_runtime import augmented_path as _augmented_path
from .node_runtime import global_node_modules_roots
from .node_runtime import static_node_modules_roots
from .node_runtime import which as _which

# 3080 会落入 Windows winnat/Hyper-V 动态保留段（EACCES），默认改用 38080；
# 与环境变量 DSH_PORT 保持一致（dsh-launcher 三件套也读它）。
DEFAULT_PORT_FALLBACK = 38080


def _default_port() -> int:
    """默认端口：合法 DSH_PORT 优先，坏值回落 38080 并留一条警告。

    为什么不能写成 ``int(os.environ.get("DSH_PORT") or 38080)``：那一行在**模块
    作用域**执行，用户把 DSH_PORT 写成非数字（手滑写了字母、被别的工具塞了别名、
    多打了个小数点）时 ``import pet.app`` 当场 ValueError——桌宠连窗口都出不来，
    用户也拿不到任何关于 DSH_PORT 的线索。坏配置的正确处置是「回落默认 + 警告」。
    """
    raw = str(os.environ.get("DSH_PORT") or "").strip()
    if not raw:
        return DEFAULT_PORT_FALLBACK
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if 0 < port <= 65535:
        return port
    logging.warning(
        "环境变量 DSH_PORT=%r 不是合法端口（1~65535），本次按默认 %d 处理",
        raw[:32], DEFAULT_PORT_FALLBACK)
    return DEFAULT_PORT_FALLBACK


DEFAULT_PORT = _default_port()

# npx 首次拉取 @deepseek-ai/dsh 可能较慢，预留 90 秒就绪窗口。
# 实测（2026-10-31，本机，11 个样本）：dsh 全局安装的冷启动到端口就绪 6.91~8.04 s
# （当日首次 25.48 s，Defender 扫新装模块），npx 温缓存 13.82~19.70 s。最大观测值只占
# 90 s 的 28%，没有样本逼近它，因此本版**不动**这个窗口；唯一没测到的是 npx 首次下载，
# 而它超时的代价只是"这次不自动开页面"（再点一次菜单走复用分支），不是错误。
# 数据与取舍见 docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md
_READY_TIMEOUT_SECONDS = 90.0
# 端口就绪 ≠ token 公告就位：dsh 在 bind 之后才打印带 token 的认证链接（重载机器
# 上能滞后一分钟）。旧代码端口一通就开裸地址，浏览器没有有效 cookie 时必 401
# （issue #381）。宽限这么久等 token 行，仍等不到才回退裸地址（真·老版 dsh）。
_TOKEN_GRACE_SECONDS = 60.0
# dsh web 就绪时向 stdout 公告带 token 的完整链接（"dsh web: http://…/?token=…"）
# ——`--no-open` 下它不自己开页面，这是官方给跨进程宿主的唯一 token 通道。
_TOKEN_URL_RE = re.compile(r"https?://[^\s'\"<>]*\?token=[^\s'\"<>]+")
# 401 预探的超时：只读首个状态码，读不到就当「未知」（维持旧行为）
_AUTH_PROBE_TIMEOUT_SECONDS = 2.0
# 等就绪的两档轮询。端口没通时 token 不可能存在（dsh 在 bind 之后才打印认证链接），
# 这段按 0.5 s 慢慢看；一旦确认 401（要等 token）切到 50 ms——它同时就是**磁盘上那段
# 认证链接的暴露窗口**（只有扫到那一拍才会擦掉），从 500 ms 压到 50 ms。
# 成本：一次 ``scan()`` 常态约 0.1 ms，快档 = 2 ms/s（约 0.2% 的一条后台线程）。
# 数值与实测见 docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md
_POLL_PORT_SECONDS = 0.5
_POLL_TOKEN_SECONDS = 0.05

def is_running(port: int = DEFAULT_PORT) -> bool:
    """探测 127.0.0.1:port 是否有服务监听。"""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def _candidate_ports(port: int = DEFAULT_PORT) -> list[int]:
    """复用已有实例的候选端口：配置端口优先，其次官方默认 3080。

    用户可能已自行跑着一个 dsh web（比如官方默认 3080——3080 只是
    Windows 上不宜**绑定**，作为客户端去连接没有问题）。先复用再新起，
    避免用户机器上同时跑两个 dsh web 互相不认识。"""
    ports: list[int] = []
    for p in (int(port), 3080):
        if p not in ports:
            ports.append(p)
    return ports



# ------------------------------------------------------------------ 桌面端
LAUNCH_TARGETS = ("auto", "service", "web", "desktop")
DESKTOP_APP_NAME = "DeepSeek Harness"
_DESKTOP_EXE_NAME = "DeepSeek Harness.exe"
# 桌面端自动拉起**本轮只支持 Windows**：macOS 的 .app 是目录（Popen 不了），
# Linux 无官方包。非 Windows 一律按「不支持」处理——自动目标（auto/service）本就
# 只起服务、与平台无关，显式 desktop 明确回报 unsupported；绝不让占位路径把默认
# 拐到 desktop。在线判定用的 19387 端口候选在 pet/agent_link/dsh_state.py（那边是纯逻辑，
# 不在这里重复）。
#
# 这是**产品能力**（「能不能自动拉起桌面端」）而不是平台事实本身：值来自
# ``pet.platform_facts``（全仓唯一平台判据），但这个名字是它自己的打桩点
# ——``tests/test_harness_launcher.py`` 等 4 个文件按 ``DESKTOP_SUPPORTED`` 造
# 「非 Windows 宿主也能测桌面路径」的世界，所以保留为模块级能力快照（F5 白名单）。
DESKTOP_SUPPORTED = platform_facts.is_windows()

# 注册表卸载项路径（NSIS per-user 安装写 HKCU）
_UNINSTALL_KEY = "Software" + chr(92) + "Microsoft" + chr(92) + "Windows" + chr(92) + "CurrentVersion" + chr(92) + "Uninstall"


def _desktop_default_exe() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(
        Path.home() / "AppData" / "Local")
    return Path(base) / "Programs" / DESKTOP_APP_NAME / _DESKTOP_EXE_NAME


def _display_name_matches(name) -> bool:
    """卸载项 DisplayName 是否指桌面端。

    实测值带版本后缀（``DeepSeek Harness 0.2.0-rc.2``）。只比全名会让
    **自定义安装位**（默认位不存在时的唯一一路）永远探测不到；**受约束**放宽为
    「全名 + 空格 + 数字开头的版本号」，避免把 ``… Helper`` 之类认成桌面端。
    """
    n = str(name or "").strip()
    if n == DESKTOP_APP_NAME:
        return True
    if not n.startswith(DESKTOP_APP_NAME):
        return False
    suffix = n[len(DESKTOP_APP_NAME):]
    return suffix.startswith(" ") and suffix.strip()[:1].isdigit()


def _strip_icon_index(value) -> str:
    """剥掉 DisplayIcon 尾部的图标索引并去引号。

    实测值形如 ``"C:\\...\\DeepSeek Harness.exe",0``；不剥索引会拼出带 ``,0``
    的路径，``is_file()`` 永远为假。``,`` 后面不是纯数字时原样保留（文件名
    本身也可能含逗号，如 ``a,0.exe``）。
    """
    v = str(value or "").strip()
    head, sep, tail = v.rpartition(",")
    if sep and tail.strip().lstrip("-").isdigit():
        return head.strip().strip('"')
    return v.strip('"')


def _desktop_exe_from_registry() -> Path | None:
    """注册表卸载项兜底：兼容用户自定义安装位。"""
    if not DESKTOP_SUPPORTED:
        return None
    import winreg

    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, _UNINSTALL_KEY) as key:
                count = winreg.QueryInfoKey(key)[0]
                for i in range(count):
                    try:
                        sub = winreg.EnumKey(key, i)
                        with winreg.OpenKey(key, sub) as sk:
                            def _val(name):
                                try:
                                    return str(winreg.QueryValueEx(sk, name)[0])
                                except OSError:
                                    return ""
                            if not _display_name_matches(_val("DisplayName")):
                                continue
                            location = _val("InstallLocation").strip()
                            if location:
                                cand = Path(location) / _DESKTOP_EXE_NAME
                                if cand.is_file():
                                    return cand
                            icon = _strip_icon_index(_val("DisplayIcon"))
                            if icon:
                                cand = Path(icon)
                                if cand.is_file() and cand.name.lower() == _DESKTOP_EXE_NAME.lower():
                                    return cand
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def desktop_install_path() -> Path | None:
    """桌面端安装路径（未安装或平台不支持返回 None）。

    非 Windows 直接 None——不返回 macOS ``.app``（那是目录，Popen 不了）；
    显式 desktop 由上层的 ``unsupported`` 兜住（自动目标 auto/service 与平台
    无关，本来就只起服务）。
    """
    if not DESKTOP_SUPPORTED:
        return None
    default = _desktop_default_exe()
    if default.is_file():
        return default
    return _desktop_exe_from_registry()


def desktop_processes() -> list[int]:
    """正在运行的桌面端进程 pid 列表（只读枚举；平台不支持/读不到返回 []）。"""
    if not DESKTOP_SUPPORTED:
        return []
    try:
        import ctypes
        from ctypes import wintypes

        arr = (wintypes.DWORD * 4096)()
        needed = wintypes.DWORD(0)
        if not ctypes.windll.psapi.EnumProcesses(
            ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(needed),
        ):
            return []
        pids: list[int] = []
        for pid in arr[: needed.value // 4]:
            if not pid:
                continue
            image = _pid_image_path(int(pid))
            if image and Path(image).name.lower() == _DESKTOP_EXE_NAME.lower():
                pids.append(int(pid))
        return pids
    except Exception:
        logging.debug("桌面端进程枚举失败", exc_info=True)
        return []


def desktop_process_running() -> bool:
    """桌面端进程是否在跑（端口探测全 miss 时的 online 旁路判定）。"""
    return bool(desktop_processes())


# issue #359：判「已在运行」只按镜像名比进程，分不清「窗口在」和「主窗口已关、
# 进程还没退」（实测有约 8 秒窗口期）。过去这两种处境共用一个静默的 already
# 分支——不唤窗口、不写日志，用户视角就是「点了没反应」。现在 already 必须带上
# 窗口判定结论，三种结局都不 spawn、不杀进程，只是各自给出不同反馈。
DESKTOP_ALREADY_WINDOW = "desktop-window"             # 找到可见窗口并已唤起
DESKTOP_ALREADY_UNRAISED = "desktop-window-unraised"  # 有窗口但系统拒绝前置
DESKTOP_ALREADY_NO_WINDOW = "desktop-no-window"       # 有进程但没有任何可见窗口
DESKTOP_ALREADY_INFOS = frozenset({
    DESKTOP_ALREADY_WINDOW, DESKTOP_ALREADY_UNRAISED, DESKTOP_ALREADY_NO_WINDOW,
})

_SW_SHOW = 5
_SW_RESTORE = 9
_GW_OWNER = 4


@dataclass(frozen=True)
class DesktopWindow:
    """桌面端进程的一个可见顶层窗口（唤起与诊断的最小信息）。"""
    hwnd: int
    pid: int
    title: str


def _user32():
    """载入 user32 并声明用到的签名（默认 restype 会在 64 位下截断 HWND）。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.EnumWindows.restype = wintypes.BOOL
    return user32


def _visible_desktop_windows(pids=None) -> list[DesktopWindow]:
    """桌面端进程的可见顶层窗口（只读枚举；读不到/平台不支持返回 []）。

    「有进程」不等于「有界面」——issue #359 场景 B 就是这个空档。判据必须真的
    是「用户能看见的窗口」：可见、有标题、有面积，且不是从属窗口
    （``GW_OWNER != 0`` 的模态框/工具窗不算主界面）。
    """
    if not DESKTOP_SUPPORTED:
        return []
    if pids is None:
        pids = desktop_processes()
    wanted = {int(pid) for pid in pids if int(pid) > 0}
    if not wanted:
        return []
    found: list[DesktopWindow] = []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = _user32()
        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd, _lparam):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) not in wanted:
                return True
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindow(hwnd, _GW_OWNER):
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = str(buffer.value or "").strip()
            if not title:
                return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            if rect.right - rect.left <= 0 or rect.bottom - rect.top <= 0:
                return True
            found.append(DesktopWindow(
                hwnd=int(hwnd), pid=int(pid.value), title=title))
            return True

        user32.EnumWindows(callback(_visit), 0)
    except Exception:
        logging.debug("枚举桌面端窗口失败", exc_info=True)
        return []
    return found


def _focus_desktop_window(window: DesktopWindow) -> bool:
    """还原并前置一个已有窗口；系统拒绝前置时返回 False（不谎报成功）。

    Windows 的前台锁会让 ``SetForegroundWindow`` 静默失败，所以必须看返回值：
    「已唤起」是我们对用户的承诺，抢不到前台就得如实回报、由上层告诉用户自己
    用 Alt+Tab 切过去。
    """
    if not DESKTOP_SUPPORTED:
        return False
    try:
        user32 = _user32()
        hwnd = int(window.hwnd)
        user32.ShowWindow(hwnd, _SW_RESTORE if user32.IsIconic(hwnd) else _SW_SHOW)
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        logging.debug("前置桌面端窗口失败 hwnd=%s", window.hwnd, exc_info=True)
        return False


def wake_desktop_window() -> str:
    """桌面端已被判定在运行：尽力唤起已有窗口，返回可诊断的 info 取值。

    - ``DESKTOP_ALREADY_WINDOW``    窗口在，已还原/前置（场景 A 的正解）
    - ``DESKTOP_ALREADY_UNRAISED``  窗口在，但系统不允许桌宠抢前台 → 用户自己切
    - ``DESKTOP_ALREADY_NO_WINDOW`` 有进程但没有任何可见窗口（场景 B）→ **不重复
      spawn**：Electron 单实例会把请求转给那个正在退出的进程，界面照样不出现，
      只会让用户以为这次总算拉起了。由上层给出可操作的恢复指引。

    三种结局都写日志——这条分支过去在日志里完全静默，用户和开发者都无法判断
    发生了什么（issue #359 的排障前提）。
    """
    pids = desktop_processes()
    windows = _visible_desktop_windows(pids)
    if windows:
        window = windows[0]
        if _focus_desktop_window(window):
            logging.info(
                "桌面端已在运行（pid=%s），已唤起已有窗口：%r",
                window.pid, window.title)
            return DESKTOP_ALREADY_WINDOW
        logging.warning(
            "桌面端已在运行（pid=%s），窗口存在但系统没有允许自动前置：%r",
            window.pid, window.title)
        return DESKTOP_ALREADY_UNRAISED
    logging.info(
        "桌面端已在运行（pid=%s），但没有可显示的窗口（可能正在启动或正在退出），"
        "未重复拉起；桌面端路径=%s",
        pids or "未知", desktop_install_path() or "未探测到")
    return DESKTOP_ALREADY_NO_WINDOW


def resolve_launch_target(target: str = "auto") -> str:
    """auto → service（只拉起 dsh 服务，不开界面）；显式 service/web/desktop 直通。

    auto 曾经是「检测到桌面端安装就走桌面端」——那让每次桌宠自启都把整个桌面端
    GUI 拉起来。产品口径（2026-10）：自启只负责把 dsh 服务拉起来，web/desktop
    界面必须是用户显式选择，所以 auto 不再做任何桌面端探测（安装位/注册表/进程
    一律不看），恒等于 service。非法值照旧回落 auto（即 service）。
    """
    t = str(target or "auto").strip().lower()
    if t not in LAUNCH_TARGETS:
        t = "auto"
    if t == "auto":
        return "service"
    return t


def _wrap_cmd(command: list[str]) -> list[str]:
    """Windows 上 .cmd/.bat shim 必须经 cmd 启动。

    Popen 本身就是异步的，不需要 start /b 让 cmd 立即返回；相反
    start /b + DETACHED_PROCESS 的组合会让控制台窗口可见地弹出
    （实测复现：dsh 日志打进一个可见 cmd 窗口，用户关掉窗口即杀掉
    整棵进程树）。"""
    if platform_facts.is_windows() and command[0].lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", *command]
    return command


# 按基础命令缓存 `web --help` 是否包含 --no-open，避免每次点击菜单都探测
_NO_OPEN_CACHE: dict[tuple[str, ...], bool] = {}

# Windows 探测子进程必须隐藏窗口：桌宠是无控制台的 GUI 进程，console 类子进程
# （cmd/node）不隐藏就会弹出可见终端窗口（开机自启场景实测复现：空终端窗口
# 挂十几秒后消失）。
_HIDDEN_KWARGS: dict = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if platform_facts.is_windows() else {}
)

# 本模块的文本模式子进程分两档，编码由**子进程**决定、不由我们的区域设置决定
# （issue #410：不声明时 Python 按 locale.getpreferredencoding 解码，中文 Windows
# 上是 GBK，读线程抛 UnicodeDecodeError 后调用方只拿到 stdout=None，"读不到输出"
# 就被当成"没有输出"）：
#
# - Node 系（node / npm / dsh）：恒写 UTF-8 ⇒ ``encoding="utf-8"``；
# - 控制台工具（powershell.exe / taskkill）：写的是**控制台代码页**（中文 Windows
#   = 936，与 locale.getpreferredencoding 同值）⇒ 显式写出原先隐式生效的那一个，
#   中文 Windows 的解析口径一分不变。
# 两边都带 ``errors="replace"``：把"读线程炸掉、调用方拿到 None"换成可诊断的替换
# 字符（结果里有 U+FFFD 比"什么都没读到"好定位）。


def _probe_cache_path() -> Path:
    """--no-open 探测结果的落盘缓存路径（桌宠数据目录下）。"""
    try:
        from . import config as _config_mod
        app_dir = str(getattr(_config_mod, "APP_DIR_NAME", "dsh-pet-standalone"))
    except Exception:
        app_dir = "dsh-pet-standalone"
    if platform_facts.is_windows():
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return base / app_dir / "harness_probe_cache.json"


def _dsh_version(base_command: list[str]) -> str | None:
    """快速取 dsh 版本（--version 不加载插件栈，秒回；失败返回 None）。"""
    try:
        result = subprocess.run(
            [*base_command, "--version"],
            capture_output=True, text=True, timeout=8,
            encoding="utf-8", errors="replace",
            cwd=str(Path.home()),
            env={**os.environ, "PATH": _augmented_path()},
            **_HIDDEN_KWARGS,
        )
        return (result.stdout or "").strip() or (result.stderr or "").strip() or None
    except Exception:
        return None


def _no_open_disk_cache_read(base_command: list[str], *, allow_stale: bool = False) -> bool | None:
    """读落盘缓存：默认仅当缓存的命令行与当前 dsh 版本都匹配才命中；
    allow_stale=True 时跳过版本校验（仅作探测失败时的兜底）；否则 None。"""
    try:
        cache = json.loads(_probe_cache_path().read_text(encoding="utf-8"))
        if cache.get("cmd") != [str(part) for part in base_command]:
            return None
        if not allow_stale:
            version = _dsh_version(base_command)
            if version is None or version != cache.get("version"):
                return None
        return bool(cache.get("no_open"))
    except Exception:
        return None


def _no_open_disk_cache_write(base_command: list[str], supported: bool) -> None:
    """慢探测成功后写落盘缓存（失败探测不写，避免把超时误判固化）。"""
    try:
        version = _dsh_version(base_command)
        if version is None:
            return
        path = _probe_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "cmd": [str(part) for part in base_command],
            "version": version,
            "no_open": bool(supported),
        }), encoding="utf-8")
    except Exception:
        pass


def _probe_no_open(base_command: list[str]) -> tuple[bool, bool]:
    """慢探测 `web --help`：返回 (supported, probe_ok)。

    超时/异常时 probe_ok=False——这是「不知道」，不是「不支持」，不得写缓存。
    """
    try:
        result = subprocess.run(
            [*base_command, "web", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8", errors="replace",
            timeout=30,
            cwd=str(Path.home()),
            env={**os.environ, "PATH": _augmented_path()},
            **_HIDDEN_KWARGS,
        )
        supported = "--no-open" in (result.stdout or "") or "--no-open" in (result.stderr or "")
        return supported, True
    except Exception:
        return False, False


def _supports_no_open(base_command: list[str]) -> bool:
    """探测 `web --help` 是否支持 --no-open。

    三级缓存：进程内 dict → 落盘缓存（按 `dsh --version` 匹配——慢探测要初始
    化插件栈，热机 ~9s，开机高负载 30s 也会超时；缓存使命中后零探测）→
    慢探测。旧版 dsh（如 0.1.0-rc.3）没有该选项，强行传参会启动失败；探测
    失败/超时默认 False，宁可少传参数也不能让启动命令报 unknown option。
    """
    key = tuple(str(part) for part in base_command)
    if key in _NO_OPEN_CACHE:
        return _NO_OPEN_CACHE[key]
    supported = _no_open_disk_cache_read(base_command)
    if supported is None:
        supported, probe_ok = _probe_no_open(base_command)
        if probe_ok:
            _no_open_disk_cache_write(base_command, supported)
        else:
            # 慢探测失败（开机高负载超时）：用旧版本缓存兜底——命令行匹配说明
            # 是同一个 dsh 安装，dsh 跨版本移除 CLI 参数的概率远低于探测超时
            stale = _no_open_disk_cache_read(base_command, allow_stale=True)
            if stale is not None:
                supported = stale
    _NO_OPEN_CACHE[key] = supported
    return supported


def _npm_global_roots() -> list[Path]:
    """候选的 npm 全局 node_modules 根目录。

    静态候选（~/.npm-global、%APPDATA%\\npm 等）不要求存在——没有就跳过；
    再加 node_runtime 探测到的各版本管理器真实目录：Windows 上 nvm-windows
    的全局包在 `%NVM_HOME%\\v*\\node_modules`，nvm 在 `~/.nvm/.../lib/node_modules`，
    只认 %APPDATA%\\npm 会漏掉整台机器的 dsh 安装。
    """
    roots: list[Path] = list(static_node_modules_roots())
    roots.extend(global_node_modules_roots())
    # 只在 PATH（增强后）确实存在 npm 时才探测，避免菜单里点击卡住 15 秒。
    # 使用绝对路径并传入增强环境，Finder 启动时 npm 的 env-node shebang
    # 才能继续找到 Homebrew Node（Issue #67）。
    npm = _which("npm")
    if npm is not None:
        try:
            result = subprocess.run(
                [npm, "root", "-g"], capture_output=True, text=True, timeout=15,
                encoding="utf-8", errors="replace",
                env={**os.environ, "PATH": _augmented_path()},
                **_HIDDEN_KWARGS,
            )
            if result.returncode == 0 and result.stdout.strip():
                roots.append(Path(result.stdout.strip()))
        except Exception:
            pass
    deduped: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            deduped.append(root)
    return deduped


def _find_launch_command(port: int = DEFAULT_PORT) -> list[str] | None:
    """级联解析 dsh 启动命令；找不到返回 None。

    尾部参数先固定 web/host/port；只有探测到 `web --help` 支持
    `--no-open` 时才追加该选项，否则不传（由 dsh 自己开浏览器）。
    """
    port = int(port)
    tail = ["web", "--host", "127.0.0.1", "--port", str(port)]

    def _finish(base_command: list[str]) -> list[str]:
        if _supports_no_open(base_command):
            tail.append("--no-open")
        return _wrap_cmd([*base_command, *tail])

    # 1) PATH 上的 dsh（各包管理器全局安装）
    dsh = _which("dsh")
    if dsh:
        return _finish([dsh])

    # 2) node + npm 全局包内的 bin.js
    node = _which("node")
    for root in _npm_global_roots():
        bin_js = root / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
        if bin_js.is_file():
            if node:
                return _finish([node, str(bin_js)])
            # POSIX：bin.js 有 shebang 可直跑；Windows 上必须经 node
            if not platform_facts.is_windows():
                return _finish([str(bin_js)])

    # 3) 官方推荐：npx --yes @deepseek-ai/dsh web（首次会自动拉取）
    npx = _which("npx")
    if npx:
        return _finish([npx, "--yes", "@deepseek-ai/dsh"])
    if node:
        npx_side = Path(node).with_name("npx")  # npx 随 Node 一起分发
        if npx_side.is_file():
            return _finish([str(npx_side), "--yes", "@deepseek-ai/dsh"])
    return None


# 模块加载时捕获真实 Popen 类型（测试会整体替换 subprocess.Popen，
# 登记判断须用真实类型；fake 返回的对象不入登记表）。
_POPEN_TYPE = subprocess.Popen

# 已启动的子进程句柄登记：poll() 回收已退出进程（POSIX 防僵尸，
# Windows 防句柄泄漏），不持有引用则子进程退出后无人 waitpid。
_LAUNCHED_CHILDREN: list[subprocess.Popen] = []

# 本进程**自拉起**的 harness pid 登记（退出收口 / 联动关闭收口的唯一依据）。
# 为什么必须有：Windows 上子进程用 CREATE_NO_WINDOW 起，不带 DETACHED_PROCESS
# 也不会随父进程退出而被杀（实机确认桌宠退出后 node.exe 仍活着）——「谁拉的谁
# 收尾」只能靠这里记下的身份。存 pid 而不是 Popen 对象：收口时要用**当下**的
# 命令行复核身份（防 pid 复用），句柄回收则由 _LAUNCHED_CHILDREN 负责。
_SELF_LAUNCHED_PIDS: list[int] = []

# 自拉起 pid → 目标类型（"web" / "desktop"）。desktop 是用户的主力 GUI 应用：
# 登记只为「是谁拉的」可考，退出/联动关闭收口**绝不终止** desktop（只收 web
# 这种纯后台服务进程）——用户自己开着的应用不该被桌宠关掉。
_SELF_LAUNCHED_KIND: dict[int, str] = {}

# 登记表与子进程列表的互斥锁（G2 并发补丁）：联动关闭的收口在 daemon 线程、
# 自动拉起在 worker 线程、正常退出在主线程——三方可能并发读写这两个列表。
# 粒度纪律：锁只护**列表读写瞬间**（record/forget/reap/child_for/快照/spawn 登记），
# 慢操作（存活探测、命令行反查、taskkill、终止后等待）一律在锁外——
# 拿锁做秒级系统调用等于把 G2 治好的阻塞换个地方复发。
# 用 RLock：``_spawn`` 的两条登记需要在同一临界区完成，而
# ``_record_self_launched`` 自身也进这把锁（同线程重入不许死锁）。
_OWNERSHIP_LOCK = threading.RLock()


def _reap_children() -> None:
    with _OWNERSHIP_LOCK:
        for proc in list(_LAUNCHED_CHILDREN):
            if proc.poll() is not None:
                _LAUNCHED_CHILDREN.remove(proc)


def _record_self_launched(pid, kind: str = "web") -> None:
    """登记一个自拉起的 harness pid（非正整数一律忽略：宁缺勿滥）。"""
    if not isinstance(pid, int) or pid <= 0:
        return
    with _OWNERSHIP_LOCK:
        if pid not in _SELF_LAUNCHED_PIDS:
            _SELF_LAUNCHED_PIDS.append(pid)
        _SELF_LAUNCHED_KIND[pid] = kind


def _forget_self_launched(pid: int) -> None:
    with _OWNERSHIP_LOCK:
        try:
            _SELF_LAUNCHED_PIDS.remove(int(pid))
        except ValueError:
            pass
        _SELF_LAUNCHED_KIND.pop(int(pid), None)


def _child_for(pid: int):
    """登记表 pid 对应的自拉起 Popen 句柄（无活体句柄 = 身份不可考，见收口 docstring）。"""
    with _OWNERSHIP_LOCK:
        for proc in list(_LAUNCHED_CHILDREN):
            if getattr(proc, "pid", None) == pid:
                return proc
    return None


def _stdout_log_path() -> Path:
    """dsh web 子进程 stdout 的落盘文件（桌宠数据目录下），每次 spawn 截断重建。

    为什么不把 stdout 接成管道（那样 token 连磁盘都不碰）：读端会随桌宠退出而关闭，
    之后子进程下一次写 stdout 直接 EPIPE 崩掉——本机实测 node v22.23.2 抛
    ``Error: EPIPE: broken pipe`` 并以退出码 1 结束（探针脚本见
    ``.scratch/45-release/fragments/inv-381.md``）。而 dsh 按设计要活过桌宠
    （退出收口只认自拉起登记，用户关掉桌宠后服务仍常驻），所以 stdout 必须落在一个
    **桌宠退出也不失效**的 sink 上。文件满足这一点，管道不满足。

    代价是认证链接会短暂落在磁盘上，因此 ``_StdoutCapture`` 抓到它之后立刻把整行
    就地擦掉（见该类 docstring），等待收尾再擦一遍（``final_scrub``）。文件权限：
    Windows 落在 ``%APPDATA%\\dsh-pet-standalone\\`` 内，实测 ACL 只有
    ``<当前用户>(F) / SYSTEM(F) / Administrators(F)``，没有 ``Users``，即与用户配置
    同权限域；POSIX 由 ``_restrict_log_permissions`` 收成 0600。
    """
    return _probe_cache_path().with_name("harness-web-stdout.log")


def _restrict_log_permissions(path: Path) -> None:
    """把 stdout 日志收紧到"只有本用户可读写"；做不到就保持原样。

    Windows 上 ``os.chmod`` 只有只读位，ACL 由父目录（用户配置目录）继承，实测已经是
    ``<当前用户>/SYSTEM/Administrators``；POSIX 上默认 umask 可能留出组/其他可读，
    而文件里会出现认证链接，故显式 0600。任何失败都不影响拉起（丢权限收紧 ≠ 拉不起来）。
    """
    if platform_facts.is_windows():
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        return


class _StdoutCapture:
    """dsh web 子进程 stdout 的增量扫描器：取出带 token 的认证链接，其余不关心。

    ``--no-open`` 下 dsh 不自己开页面，认证链接只打印在 stdout 里；不接住它就只能
    开裸地址，而裸地址在浏览器没有有效 cookie 时恒 401（issue #381）。

    两条纪律：

    1. **只消费完整行**（半行留在缓冲里等下一轮），写了一半的 URL 不会被当成链接；
       同一批里有多条公告时取最后一条（前一条可能是上一次 announce）。
    2. **命中即擦除**：认证链接能换 30 天浏览器 cookie，不该长期留在数据目录的日志
       里。抓到后把含 ``token=`` 的那几行字节就地替换成等长的 ``x``（文件长度不变，
       子进程持有的写偏移也就不受影响），腾出的信息量为零。
    """

    # 半行缓冲的上界：dsh 输出都是行，但无换行的畸形输出不许把内存吃光
    _MAX_PARTIAL_BYTES = 64 * 1024

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._offset = 0
        self._partial = b""
        self._token_url: str | None = None
        self._path: Path | None = None

    def attach(self, path: Path) -> None:
        """绑定本次 spawn 的 stdout 日志（``_spawn`` 真的建出文件后才调用）。

        没绑定时 ``scan`` 一律返回 None：数据目录不可写而回落 DEVNULL 的场景下，
        磁盘上可能还留着**上一次**实例的旧 token，读它等于把用户带去一个死链接。
        """
        with self._lock:
            self._path = Path(path)
            self._offset = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            data = self._partial + chunk
            cut = data.rfind(b"\n")
            if cut < 0:
                self._partial = data[-self._MAX_PARTIAL_BYTES:]
                return
            self._partial = data[cut + 1:]
            found = _TOKEN_URL_RE.findall(data[: cut + 1].decode("utf-8", "replace"))
            if found:
                self._token_url = found[-1]

    def token_url(self) -> str | None:
        with self._lock:
            return self._token_url

    def log_path(self) -> Path | None:
        """本次 spawn 真正绑上的日志（没绑上返回 None：别去读上一次留下的旧文件）。"""
        with self._lock:
            return self._path

    def scan(self) -> str | None:
        """从上次读到的字节位置增量扫一遍 stdout 日志，返回已捕获的链接。

        文件不存在/读失败都只是「这轮没新东西」：调用方会在宽限期满后回退裸地址。

        **命中之后仍要继续读**：旧实现在 ``_token_url`` 有值时就整段提前返回，于是
        其后追加的任何内容既读不到也擦不掉（dsh 会在同一份 stdout 里多次公告链接，
        而第二份凭据和第一份信息量相同）；更糟的是「先到一条别家 authority 的链接」
        会把通道锁死——本端口的链接永远读不到，用户等到宽限期满也没有认证页。
        """
        with self._lock:
            path = self._path
            if path is None:
                # 没绑定日志（数据目录不可写 → 回落 DEVNULL）：只认 feed 直喂的字节
                return self._token_url
            try:
                with open(path, "rb") as fh:
                    # 日志被外部截断/轮转（不是 ``_spawn`` 换代）时，旧读位置会
                    # 越过新文件尾，``seek(offset)`` 永远只读到 EOF——之后写进去的
                    # 凭据既不擦也认不出。读位置失效就从 0 重扫，半行缓冲一并丢弃。
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() < self._offset:
                        self._offset = 0
                        self._partial = b""
                    fh.seek(self._offset)
                    data = fh.read()
            except OSError:
                return self._token_url
            cut = data.rfind(b"\n")
            if cut < 0:
                return self._token_url
            chunk = data[: cut + 1]
            base = self._offset
            self._offset += len(chunk)
            self.feed(chunk)
            if b"token=" in chunk:
                # 只在这一批真的带凭据时再开一次写句柄（常态轮询不写）
                self._scrub(base, chunk)
            return self._token_url

    def _scrub(self, base: int, chunk: bytes) -> None:
        """把含 ``token=`` 的整行就地擦成等长 ``x``（文件长度不变）。"""
        path = self._path
        if path is None:
            return
        try:
            with open(path, "r+b") as fh:
                self._scrub_lines(fh, base, chunk, include_partial=False)
        except OSError:
            # 擦不掉不该影响「把链接交给浏览器」这个主目标
            return

    @staticmethod
    def _scrub_lines(fh, base: int, chunk: bytes, *, include_partial: bool) -> int:
        """擦掉 ``chunk`` 里含 ``token=`` 的行，返回擦掉的字节数（等长写入）。

        ``include_partial=False`` 时只擦**完整行**（``scan`` 的常态路径）；收尾那一遍
        传 True，把没有换行的半行也擦掉——进程恰在两次扫描之间退出时，那半行是磁盘上
        唯一留下的凭据残片。
        """
        scrubbed = 0
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            last = end < 0
            stop = len(chunk) if last else end + 1
            if b"token=" in chunk[start:stop] and (include_partial or not last):
                fh.seek(base + start)
                fh.write(b"x" * (stop - start))
                scrubbed += stop - start
            if last:
                break
            start = stop
        return scrubbed

    def final_scrub(self) -> None:
        """等待收尾：把上次读到 EOF 之间的**剩余尾巴**也擦掉，包括半行。

        ``scan`` 只消费完整行（写了一半的 URL 不算链接），所以「链接还没打完 dsh 就退出
        了 / 桌面这一侧不再扫了」这条路径只能在这里补：整段尾巴无论有没有换行都擦掉。

        **但只把「最后一个换行之前」算已消费**：子进程还活着时那半行会被它接着写完，
        若这里把消费位置一路推到 EOF，后半截 URL 就丢了 ``token=`` 前缀——扫描器永远
        认不出来，token 值永久留在磁盘上（``?to`` + ``ken=abc`` 拼出的正是凭据）。
        幂等，可重复调用。
        """
        with self._lock:
            path = self._path
            if path is None:
                return
            try:
                with open(path, "r+b") as fh:
                    fh.seek(self._offset)
                    tail = fh.read()
                    if not tail:
                        return
                    self._scrub_lines(fh, self._offset, tail, include_partial=True)
                    cut = tail.rfind(b"\n")
                    if cut >= 0:
                        self._offset += cut + 1
            except OSError:
                # 擦不掉只影响「日志里少一段凭据」，不影响已经交给浏览器的链接
                return


# 页面决策一结束，等待线程就收工了，而 dsh 会在**同一份 stdout**里继续公告认证
# 链接（重复打印 / 重启内部服务 / 第二次拉起）。三条退出路径——首条 token 到达、
# 401 宽限期满、裸页宽限期满——都把「擦除」绑在了「等待线程活着」上，后到的凭据
# 落盘后再也没人扫（Astra 终审反例）。擦除因此改成跟着**子进程**走：独立后台线程，
# 子进程退出即收手；**不设时间上限**——dsh 按设计活过桌宠，可能连着跑好几天，
# 到点收工就等于把之后每次重新认证的凭据都留在数据目录里。
# 有界指的是资源：一条 daemon 线程、一次只读增量、半行缓冲上限 64 KiB，子进程退出
# 或日志换代即交还；成本一次 scan() 常态约 0.1 ms，0.5 s 档 ≈ 0.2 ms/s。
_SCRUB_INTERVAL_SECONDS = 0.5
_TOKEN_SCRUBBER_THREAD_NAME = "dsh-token-scrubber"

# 每次 spawn 截断重建 stdout 日志就 +1：那份文件从此归新实例，旧擦除线程立刻交还。
# 没有它，连续两次点「启动」（第一次的 dsh 还没 bind）时，旧线程会把新实例写下的
# 认证链接抢先擦掉——链接没被等待线程读到，页面就开不出来（只擦掉、没漏，但体验是坏的）。
_STDOUT_LOG_GENERATION = 0


def _bump_stdout_log_generation() -> None:
    """记下「日志又换了一代」（``_spawn`` 真的截断重建出文件后才调用）。"""
    global _STDOUT_LOG_GENERATION
    _STDOUT_LOG_GENERATION += 1


class _TokenScrubber:
    """子进程 stdout 日志的常驻擦除器：只扫、只擦、只记内存，**绝不开页面**。

    为什么独立成线程：``_wait_and_open`` 的三条退出路径都以「页面决策完成」为终点
    （首条 token 一到就开页返回、401 宽限期满返回、裸页宽限期满返回），而子进程之后
    仍会往同一份 stdout 写认证链接。把擦除挂在等待线程的寿命上，等于后到的凭据永远
    留在数据目录里。这里改成「跟着子进程走」：子进程活着就一直扫，退出即收手并补擦
    半行（``final_scrub``）。

    为什么不许开页面：开页（含裸地址回 404 时只补开一次）是等待线程的职责，后台线程
    重复开页会绕过那个闸门，用户会被反复弹认证页。抓到链接只做两件事——等长擦掉、
    记进内存（``_RECENT_TOKEN_URLS``，下一次点菜单的复用桥依赖它）。

    ``daemon=True``：桌宠退出不等它；没有时间上限：只要子进程还活着就一直扫，
    否则 dsh 跑过「兜底时长」之后每次重新认证的凭据都会留在磁盘上。
    """

    def __init__(self, capture: "_StdoutCapture", proc, url: str) -> None:
        self._capture = capture
        self._proc = proc
        self._url = url
        self._generation = _STDOUT_LOG_GENERATION

    def start(self) -> None:
        threading.Thread(
            target=self._run, name=_TOKEN_SCRUBBER_THREAD_NAME, daemon=True).start()

    def _child_gone(self) -> bool:
        poll = getattr(self._proc, "poll", None)
        if not callable(poll):
            return False  # 没有活体句柄可判：按还活着处理，等日志换代/句柄关闭
        try:
            return poll() is not None
        except Exception:  # noqa: BLE001 - 判活失败不该把线程打死在半路
            logging.debug("后台擦除判活失败，按子进程已退出收手", exc_info=True)
            return True

    def _scan_once(self) -> None:
        """扫一拍：同 authority 的链接记内存；擦除由 ``_StdoutCapture.scan`` 完成。"""
        token_url = self._capture.scan()
        if token_url and _same_authority(token_url, self._url):
            _remember_token_url(token_url)

    def _run(self) -> None:
        superseded = False
        try:
            while self._capture.log_path() is not None and not self._child_gone():
                if _STDOUT_LOG_GENERATION != self._generation:
                    # 日志已经被新一次 spawn 截断重建：凭据归新实例的擦除线程，别动
                    superseded = True
                    return
                self._scan_once()
                time.sleep(_SCRUB_INTERVAL_SECONDS)
        finally:
            if not superseded and _STDOUT_LOG_GENERATION == self._generation:
                # 子进程之后不会再写这份日志：先补扫一次，把退出前最后一条完整
                # 公告也记进内存；再把尾巴（含没有换行的半行）擦干净。
                # 换代后整份文件已归新实例，绝不在这里碰。
                self._scan_once()
                self._capture.final_scrub()



def _same_authority(left: str, right: str) -> bool:
    """两个 URL 是否同一个 host:port（token 只认自己那个实例的 authority）。"""
    try:
        return (urllib.parse.urlparse(left).netloc != ""
                and urllib.parse.urlparse(left).netloc
                == urllib.parse.urlparse(right).netloc)
    except ValueError:
        return False


def _first_status(url: str) -> int | None:
    """对 url 发一个裸 GET，返回**首个**响应的状态码；任何失败返回 None。

    不跟随重定向、不读响应体、不保存 cookie：判定只需要「服不服」这一个事实，
    凭据的生成与持有全部留在浏览器和 dsh 进程内部。
    """
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if parsed.scheme != "http" or not hostname or not parsed.netloc or parsed.netloc.endswith(":"):
        return None
    conn = None
    try:
        conn = http.client.HTTPConnection(
            hostname, port or 80, timeout=_AUTH_PROBE_TIMEOUT_SECONDS)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn.request("GET", path)
        return conn.getresponse().status
    except (OSError, TypeError, ValueError, UnicodeError,
            http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            conn.close()


def _bare_entry_status(url: str) -> int | None:
    """裸地址 ``/`` 的首个状态码；``None`` = 连不上 / 判不出来（按旧行为处理）。

    等待线程要的不只是「是不是 401」这一个事实：已经打开的那张裸地址如果回的是
    4xx/5xx，它本身就是一张死页，随后到达的认证链接该再补开一次。
    """
    return _first_status(url)


def _web_auth_required(url: str) -> bool:
    """这个 dsh web 实例是否在要求浏览器重新认证（HTTP 401）。

    只认 dsh 认证页那一个明确的 401：403/5xx/连不上/URL 非法都返回 False，维持
    旧行为。把别人的 403 当成"要重新认证"会凭空拿掉一条本来能用的路径。
    """
    return _bare_entry_status(url) == 401


# 本进程最近一次抓到的认证链接（按 authority 记）——**只在内存**，进程退出即消失。
# 唯一用途：本进程拉起过的实例如果又要求重新认证（cookie 过期/被清），可以直接把
# 它当初打印的链接再递给浏览器，省掉一次「重启服务」（那会打断用户跑着的 dsh 会话）。
# token 与实例同龄，实例重启后即失效，所以命中前必须用 ``_first_status`` 复核。
# 只做 setitem/getitem，CPython 下原子，无需额外加锁。
_RECENT_TOKEN_URLS: dict[str, str] = {}


def _remember_token_url(token_url: str) -> None:
    try:
        netloc = urllib.parse.urlparse(token_url).netloc
    except ValueError:
        return
    if netloc:
        _RECENT_TOKEN_URLS[netloc] = token_url


def _cached_token_url(url: str) -> str | None:
    """本进程里这个 authority 的认证链接还能不能用（不能用返回 None）。"""
    try:
        netloc = urllib.parse.urlparse(url).netloc
    except ValueError:
        return None
    cached = _RECENT_TOKEN_URLS.get(netloc)
    if not cached or not _same_authority(cached, url):
        return None
    status = _first_status(cached)
    if status is None or status >= 400:
        return None
    return cached


# 认证链接的最小暴露口径（本模块唯一的凭据处理规则）：
# token 只用于拼出交给浏览器的认证 URL，**任何日志/异常/诊断/回报文本里都不出现原文**。
# 这不是洁癖：Windows 上 ``webbrowser.open`` 走 ``os.startfile``，失败时抛的 OSError
# 会把 URL 当 filename 写进消息（本机实测 ``[WinError 2] 系统找不到指定的文件。:
# '<path>'``），而调用方 ``launch_harness_gui`` 把 ``str(exc)`` 原样放进
# ``QMessageBox.critical("操作失败：{info}")``——用户截一张图发 issue 就等于公开凭据。
# 口径与事实表见 docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md
_TOKEN_VALUE_RE = re.compile(r"(?i)token=[^\s'\"&#]+")


def _redact(text: str) -> str:
    """抹掉文本里 ``token=`` 的值，保留能定位问题的其余部分（地址、参数名）。

    也用于擦 OSError 消息：``os.startfile`` 会把整条 URL 塞进异常文本，地址本身无害，
    值才是凭据。
    """
    return _TOKEN_VALUE_RE.sub("token=***", str(text))


def _open_url(url: str) -> bool:
    """把 URL 交给系统浏览器；只有抛异常才算失败，且绝不把 URL 抛给上层。

    异常里可能带着整条认证链接（见上面的 ``_TOKEN_VALUE_RE`` 注释），所以这里只记
    异常类型与脱敏后的地址：``launch_harness`` 的返回值会被塞进错误框，等待线程的
    异常会被 ``threading.excepthook`` 打到 stderr——两条都不能带 token。

    ``webbrowser.open`` 的返回值在"没有可用浏览器"时也是假值，与异常无法区分，而调用方
    需要知道的只是「有没有抛」，故不看返回值。
    """
    try:
        webbrowser.open(url)
    except Exception as exc:  # noqa: BLE001 - 打不开浏览器永远不该阻断启动器
        logging.warning(
            "打开浏览器失败（%s）：%s errno=%s",
            _redact(url), type(exc).__name__, getattr(exc, "errno", None))
        return False
    return True


# 起跑窗口：dsh 起不来（参数不认识 / node 缺失 / 端口被占）时子进程几百毫秒内就
# 退出；本机实测正常冷启动到端口就绪 6.91~8.04 s（见 _READY_TIMEOUT_SECONDS 注释），
# 因此这段窗口内正常实例绝不会退。Popen 成功只说明 spawn 成功，不说明服务起得来。
# 取 1 s 而不是更长：它是点击「启动」到气泡回话之间的等待（worker 线程内，界面不卡），
# 而真实失败实测都在 0.2~0.4 s 内落定。
_STARTUP_GRACE_SECONDS = 1.0


def _startup_exit_code(proc, *, grace: float = _STARTUP_GRACE_SECONDS) -> int | None:
    """起跑窗口内子进程是否已经退出（返回退出码；仍在跑/无句柄可判返回 None）。

    判据只认「真的 wait 到退出」：无 ``wait`` 的替身（测试桩）一律当未知，绝不
    凭 poll 的一次采样就宣布失败。
    """
    wait = getattr(proc, "wait", None)
    if not callable(wait):
        return None
    try:
        return wait(timeout=grace)
    except subprocess.TimeoutExpired:
        return None
    except Exception:
        logging.debug("起跑窗口判活失败", exc_info=True)
        return None


_ERROR_LINE_HINTS = ("ERR_", "error", "Error", "ERROR")


def _error_hint(path: Path | None) -> str:
    """从落盘日志尾部取一行可操作错误（脱敏、压成一行）；没有就返回空串。

    只读尾部 4 KB：失败输出可能很长，真正那句错误通常在最末。``_redact`` 与
    ``_StdoutCapture`` 同一口径——**诊断文本里绝不出现凭据原文**（失败行本身也
    可能带着认证链接）。

    选取顺序：先取**顶格**的命中行，再退回第一条命中行。为什么看缩进：Node 崩溃与
    Python traceback 都是「顶格 ``Error: …`` + 缩进栈帧」，而 traceback 还会把源码
    按 4 空格缩进回显——源码行里恰好带 ``Error:`` 字样时，按「第一行命中」取到的
    就是半截源码（本机复跑实测），真正的报错行被漏掉。
    """
    if path is None:
        return ""
    try:
        with open(path, "rb") as fh:
            try:
                fh.seek(-4096, os.SEEK_END)
            except OSError:
                fh.seek(0)
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    raw_lines = [line for line in tail.splitlines() if line.strip()]
    lines = [line.strip() for line in raw_lines]
    matching = [
        (raw, text) for raw, text in zip(raw_lines, lines)
        if any(hint in text for hint in _ERROR_LINE_HINTS)
    ]
    chosen = next((text for raw, text in matching if not raw[:1].isspace()), "")
    if not chosen and matching:
        chosen = matching[0][1]
    return _redact(chosen or (lines[-1] if lines else ""))[:160]


def _startup_failure_message(code: int, log_path: Path | None) -> str:
    """子进程立刻退出时的用户可见说明（含脱敏后的最后一行错误）。

    这是「Popen 成功 ≠ 服务起得来」的补丁：旧实现只要 spawn 成功就报 started，
    参数错/缺 node/端口被占全部表现为子进程一秒内无声退出，用户对着「正在后台
    启动…」干等 90 秒。
    """
    hint = _error_hint(log_path)
    head = f"dsh 启动后立刻退出（退出码 {code}），本次没有服务在运行。"
    if hint:
        return f"{head}\n错误输出：{hint}"
    return (
        f"{head}\n没有拿到错误输出（只起服务时不写盘）；"
        "可在终端手动运行一次 dsh web 看具体报错。"
    )


def _spawn(command: list[str], *, capture: "_StdoutCapture | None" = None) -> subprocess.Popen | None:
    """后台拉起进程：Windows 隐藏控制台窗口；POSIX 新会话脱离终端。

    Windows 只用 CREATE_NO_WINDOW（隐藏窗口但保留隐藏控制台，子进程的
    npm/node 输出有处可去且不可见）——不要再叠加 DETACHED_PROCESS：
    两者组合的语义冲突实测会弹出可见 cmd 窗口，用户关窗即杀整树。
    隐藏控制台的子进程不随父进程退出而被杀，无需 DETACHED 脱离。

    macOS 上 Finder 启动的 .app 环境 PATH 极简：dsh/npx 是带 shebang
    （/usr/bin/env node）的 shell 脚本，执行时用的是**子进程环境**的 PATH，
    而非 _which 用的增强 PATH——不注入增强 PATH 会静默失败
    （env: node: No such file or directory，45 秒后无反应）。

    起成功后把 pid 记进自拉起登记表：桌宠退出不会带走这个子进程，收口
    （``stop_self_launched_harness``）只认这里记下的身份。

    ``capture`` 给出时 stdout 重定向到 ``_stdout_log_path()``（每次 spawn 截断重建），
    父侧句柄在 Popen 后立即关闭：子进程拿着自己的复制，服务活过桌宠也不受影响。
    只有「要开 web 界面」的路径传它——只起服务（自启）的路径照旧 DEVNULL，不写盘。
    日志创建失败回落 DEVNULL：丢日志可接受，拉不起来不可接受。

    stderr **并进同一份日志**（``STDOUT``）：有 sink 时失败原因才拿得到（dsh 起不来
    的原因几乎全在 stderr），而且那条 sink 已经被 ``_StdoutCapture`` 扫描擦除了凭据
    ——另开一个不受扫描器管辖的文件反而会多出一处凭据落点。没有 sink 时 stderr 与
    stdout 一样丢弃（"只起服务不写盘"的纪律不变）。
    """
    log_handle = None
    if capture is not None:
        try:
            log_path = _stdout_log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(log_path, "wb")
            _restrict_log_permissions(log_path)
            capture.attach(log_path)
            _bump_stdout_log_generation()
        except OSError:
            log_handle = None
    kwargs: dict = {
        "cwd": str(Path.home()),  # dsh 以调用目录为默认工作区，用家目录保持中性
        "close_fds": True,
        "stdout": log_handle if log_handle is not None else subprocess.DEVNULL,
        "stderr": subprocess.STDOUT if log_handle is not None else subprocess.DEVNULL,
        "env": {**os.environ, "PATH": _augmented_path()},
    }
    if platform_facts.is_windows():
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    _reap_children()
    try:
        proc = subprocess.Popen(command, **kwargs)
    finally:
        if log_handle is not None:
            # 子进程已持有自己的复制；父侧不关会一直占着这个文件
            log_handle.close()
    if isinstance(proc, _POPEN_TYPE):
        # 两条登记同进同出（R2 修复）：「pid 有登记 ⇒ 句柄有登记」的不变量
        # 是 G3 身份门槛的前提，任何替身/补丁环境下都不许拆开。
        # 且两条登记在同一临界区完成（RLock 重入），杜绝「pid 登了句柄没登」
        # 与「句柄登了 pid 没登」两个半登记窗口（ds/sol R3）。
        with _OWNERSHIP_LOCK:
            _LAUNCHED_CHILDREN.append(proc)
            _record_self_launched(getattr(proc, "pid", None))
    return proc


def _spawn_desktop(exe: Path) -> None:
    """拉起桌面端 GUI 应用（不隐藏窗口、不接管输出——它是用户的主力应用）。

    登记 pid 但 kind=desktop：退出收口只读不收（见 _SELF_LAUNCHED_KIND）。
    """
    _reap_children()
    proc = subprocess.Popen(
        [str(exe)], cwd=str(exe.parent), close_fds=True,
        env={**os.environ, "PATH": _augmented_path()},
    )
    if isinstance(proc, _POPEN_TYPE):
        with _OWNERSHIP_LOCK:
            _LAUNCHED_CHILDREN.append(proc)
            _record_self_launched(getattr(proc, "pid", None), kind="desktop")


def launch_harness(port: int = DEFAULT_PORT, *, open_browser: bool = True,
                   cancel_check=None, target: str = "auto") -> tuple[str, str]:
    """启动 harness；open_browser=True 时确保浏览器被打开。

    target（解析后）决定拉起什么：

    - ``service``（含 auto）：**只拉起 dsh 服务**——走 web 启动路径，但
      ``open_browser`` 一律按 False 处理（调用方传 True 也不开浏览器、不派生
      等就绪开页面的线程）。遗留限制（与 ``open_browser=False`` 同源）：旧版
      dsh 不支持 ``--no-open`` 时它会自己开浏览器，service 目标无法阻止
      （启动前无法可靠探测）。
    - ``web``：显式要界面——``open_browser=True`` 时复用已有实例会先探一次
      ``/``：要求重新认证（401）就报 ``needs-auth`` 而不打开那张死页；否则照旧
      打开裸地址。新起实例（命令带 ``--no-open``）由桌宠接住 stdout 里的认证链接
      打开认证页，捕获不到则宽限期满回退裸地址。
    - ``desktop``：显式要界面——拉起桌面端 exe（见下）。

    open_browser=False（随桌宠自启动场景）：只起服务不开浏览器——已有实例
    直接返回，新起实例不等就绪、不开页面。

    ``cancel_check``（可选）：无参可调用对象，返回 True 表示「放弃拉起」。
    在慢命令解析（``_find_launch_command``，npm 探测最长 15s）**之后**、
    ``_spawn`` **之前**评估一次——自动拉起路径的退出/会话结束标记可能在
    慢探测期间落地，没有这道闸就会在关机窗口里照样派生进程（astra 终审 P1）。
    菜单手动启动不传（用户明示动作永远可用）。

    返回 (status, url)：
    - already   已有实例在运行（配置端口或官方默认 3080）；service 目标不开浏览器，
                其余 open_browser=True 时已打开浏览器。桌面端目标的 info 是
                ``DESKTOP_ALREADY_*`` 三者之一（有窗口已唤起/拒绝前置/没有窗口）
    - needs-auth 已有实例在运行但要求浏览器重新认证（``/`` 回 401）：**没有**打开
                浏览器，由上层给出「重启服务」的可操作提示（issue #381）。若这个
                实例是本进程拉起的（内存里还留着它的认证链接且服务端仍认账），则不出
                这个状态，直接复用链接报 already
    - started   已后台启动；open_browser 且命令带 --no-open 时由桌宠等待就绪后
                打开浏览器，否则由 dsh 自己开浏览器（桌宠不重复打开）
    - aborted   cancel_check 命中：慢探测后放弃拉起（未 spawn）
    - not-found 未找到 dsh 命令 / 未检测到桌面端安装（显式 target="desktop"）
    - unsupported 平台不支持桌面端（非 Windows；info="desktop"）
    - error     启动异常，或子进程在起跑窗口内就退出（info 为脱敏后的原因与退出码）

    target="desktop"（必须是显式选择；auto 不再解析成 desktop）时走桌面端：桌面端
    进程已在跑时返回 already，但**先分清有没有界面**（``wake_desktop_window``）——
    窗口在就唤起它；主窗口已关、进程还没退则不重复拉起（Electron 单实例会把请求
    转给那个正在退出的进程，界面照样不出现），改为上报 ``desktop-no-window`` 让
    上层给出可操作的恢复指引。进程不在时启动 exe，不开浏览器、不就绪等待（desktop
    host 自报 19387，联动读方探活自会发现）。桌面端只登记不杀——pet 退出/联动关闭
    都不会动它。非 Windows 上桌面端报 unsupported（不静默回落，也不去 Popen 一个
    目录）。
    """
    resolved = resolve_launch_target(target)
    if resolved == "desktop":
        if not DESKTOP_SUPPORTED:
            logging.warning(
                "本平台不支持自动拉起 DeepSeek Harness 桌面端（仅 Windows），未拉起")
            return "unsupported", "desktop"
        if desktop_process_running():
            return "already", wake_desktop_window()
        exe = desktop_install_path()
        if exe is None:
            logging.warning("桌面端目标未检测到安装，且显式指定 desktop，不回落 web")
            return "not-found", "desktop"
        if cancel_check is not None and cancel_check():
            return "aborted", "desktop"
        try:
            _spawn_desktop(exe)
        except OSError as exc:
            return "error", _redact(str(exc))
        logging.info("已拉起 DeepSeek Harness 桌面端：%s", exe)
        return "started", "desktop"
    if resolved == "service":
        # service（含 auto）：只拉起服务本身，强制 headless——调用方传
        # open_browser=True 也不开浏览器。置 False 后下面的等待线程分支
        # （`if not open_browser` 提前返回）就不可能到达。
        # 遗留限制：旧版 dsh 不支持 --no-open 时会自己开浏览器，service
        # 目标无法阻止（与 open_browser=False 的同一处限制，见 docstring）。
        open_browser = False
    for candidate in _candidate_ports(port):
        if is_running(candidate):
            url = f"http://127.0.0.1:{candidate}"
            if not open_browser:
                return "already", url
            if cancel_check is not None and cancel_check():
                # 取消闸在这条**无需拉起**的分支上同样有效：自动拉起（随桌宠启动）
                # 撞上关机/会话结束标记时，旧实现照样把页面推到用户面前——取消对
                # 「没有 spawn 目标」的这条路径完全失效。只挡打开动作：服务本来
                # 就在跑，不碰它。
                return "aborted", url
            if _web_auth_required(url):
                # 本进程拉起过这个实例：用它当初打印的链接再认一次，不必重启服务
                cached = _cached_token_url(url)
                if cached is not None:
                    if _open_url(cached):
                        return "already", url
                    # 打不开浏览器时 token 一个字符都不回传（异常消息里可能带着整条
                    # 认证链接，见 _TOKEN_VALUE_RE 注释），只报可操作的下一步。
                    return "error", (
                        f"浏览器没能打开 dsh web 的认证页；服务仍在 {url} 运行，"
                        "可在浏览器里手动打开这个地址（需要重新认证时再点一次"
                        "「启动 dsh web 界面」）"
                    )
                # 拿不到可用 token（实例由别处启动 / token 已随重启失效）：裸地址过去
                # 只是一行 401 死页（issue #381），用户既进不去也不知道入口在哪。
                # 如实上报，由 GUI 给出「重启服务」的可操作说明。
                logging.warning(
                    "dsh web 端口 %s 要求浏览器重新认证（HTTP 401），本次不打开裸地址",
                    candidate)
                return "needs-auth", url
            if not _open_url(url):
                return "error", (
                    f"浏览器没能打开 {url}；dsh web 服务本身在运行，可手动访问该地址")
            return "already", url
    url = f"http://127.0.0.1:{int(port)}"
    command = _find_launch_command(port)
    if command is None:
        return "not-found", url
    if cancel_check is not None and cancel_check():
        return "aborted", url
    # 只有在「命令带 --no-open（dsh 不自己开页面）且要开页面」时才需要接住 stdout
    # 里的认证链接；其余路径（含自启只起服务）保持 DEVNULL：不写盘、不碰凭据。
    capture = (
        _StdoutCapture() if ("--no-open" in command and open_browser) else None
    )
    try:
        proc = _spawn(command, capture=capture)
    except OSError as exc:
        return "error", _redact(str(exc))
    exit_code = _startup_exit_code(proc)
    if exit_code is not None:
        # 起了就死 ≠ 起得来：先把这次残留的凭据擦干净（子进程可能已经打过认证
        # 链接），再如实报错误码与脱敏后的原因，绝不返回 started。
        if capture is not None:
            capture.scan()
            capture.final_scrub()
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int):
            _forget_self_launched(pid)
        log_path = capture.log_path() if capture is not None else None
        message = _startup_failure_message(exit_code, log_path)
        # 自启路径没有界面可回话（调用方只调度、不读返回值）：日志是唯一留痕
        logging.warning("dsh web 未能启动：%s", message.replace("\n", " "))
        return "error", message

    if "--no-open" not in command:
        # 未传 --no-open：dsh 会自己打开浏览器，桌宠不再重复打开
        return "started", url

    if not open_browser:
        return "started", url  # 只起服务：不等就绪、不开页面

    def _wait_and_open() -> None:
        """等就绪后打开**认证页**：stdout 出现同 authority 的 token 链接就开它
        （浏览器拿它与 dsh 换 30 天持久 cookie）。

        端口一通**不无脑**开裸地址：那正是 issue #381 的 401 死页。先探一次裸地址——
        还能进（浏览器 cookie 仍有效，或这版 dsh 根本不要求认证）就照旧立刻打开，
        不引入任何等待；确实 401 才继续等 token，宽限期满仍等不到就什么都不开
        （下次点菜单会走「已有实例 → 需要重新认证」的可操作提示）。端口始终不通
        同样什么都不开（旧行为）。

        轮询分两档（见 ``_POLL_PORT_SECONDS`` / ``_POLL_TOKEN_SECONDS``）：端口没通时
        token 不可能存在，慢慢看；确认 401 后切快档，把「认证链接躺在磁盘上还没被擦」
        的窗口从 500 ms 压到 50 ms。退出时无论走哪条分支都补一遍 ``final_scrub``
        （半行 token 只在收尾这一遍能被擦掉）。

        **已经打开裸地址之后仍然盯一个宽限期**：本机实测 dsh 在端口就绪后 6.7~7.3 秒
        才打印认证链接，而就绪那一刻裸地址回的并不是 401（实测 404），于是页面早就
        开好、线程一走了之——那一行落进日志就再也没人擦。现在这段继续扫，抓到就记进
        内存（下次点菜单可直接复用）并擦掉；**再要不要开页取决于那张已开的页面死活**：
        回的是 2xx（页面活的）就只擦不开，回的是 >= 400（实测 404，死页）就把这条认证
        链接补开一次——否则用户手里一张有效页面都没有。补开一辈子只发生一次，同一条
        链接的重复公告不再开页。

        **子进程死了就收手**：起跑窗口只覆盖「立刻退出」，等就绪期间才死的（端口被
        占、插件栈初始化抛错）旧实现会一路静默到 90 秒。这里每拍看一眼句柄，退出
        即落一条警告返回（不再开页面——服务已经不在，开了也是死页）。
        """
        deadline = time.monotonic() + _READY_TIMEOUT_SECONDS
        running_since: float | None = None
        # 已经开过页面后的「只擦不开」截止时刻（None = 还没开过页面）
        scrub_until: float | None = None
        # 打开裸地址那一次它回的状态码（None = 还没开过，或状态探不出来）
        bare_status: int | None = None
        # 「迟到的认证链接补开一次」的闸：这辈子只补一次
        reopened = False
        try:
            while True:
                poll = getattr(proc, "poll", None)
                if callable(poll):
                    try:
                        died = poll()
                    except Exception:
                        died = None
                    if died is not None:
                        logging.warning(
                            "dsh web 子进程已退出（退出码 %s），停止等待就绪："
                            "本次没有打开页面", died)
                        return
                token_url = capture.scan() if capture is not None else None
                if token_url and _same_authority(token_url, url):
                    _remember_token_url(token_url)
                    if scrub_until is None:
                        _open_url(token_url)  # 打不开也已记下警告，不外抛
                        return
                    if (not reopened and bare_status is not None
                            and bare_status >= 400):
                        # 已经开出去的那张裸地址明确是死页（实测就绪时回 404），而能进的
                        # 认证链接现在才到：补开这一次，否则用户手里没有任何有效入口。
                        # ``reopened`` 保证一辈子只补一次，同一条链接的重复公告不再开页。
                        reopened = True
                        logging.info(
                            "dsh web 裸地址返回 HTTP %d，迟到的认证链接已交给浏览器"
                            "（只补开这一次）", bare_status)
                        _open_url(token_url)
                now = time.monotonic()
                interval = _POLL_PORT_SECONDS
                if is_running(port):
                    if running_since is None:
                        running_since = now
                        bare_status = _bare_entry_status(url)
                        if bare_status != 401:
                            _open_url(url)
                            if capture is None:
                                return  # 没有 stdout 通道：不可能有 token 要擦
                            scrub_until = now + _TOKEN_GRACE_SECONDS
                    elif scrub_until is not None:
                        if now >= scrub_until:
                            return
                    elif now - running_since >= _TOKEN_GRACE_SECONDS:
                        logging.warning(
                            "dsh web 端口 %s 已就绪，但 %d 秒内没有捕获到认证链接，"
                            "而裸地址要求重新认证（HTTP 401）：本次不打开那张打不开的页面",
                            port, int(_TOKEN_GRACE_SECONDS))
                        return
                    interval = _POLL_TOKEN_SECONDS
                elif now >= deadline:
                    return
                time.sleep(interval)
        finally:
            if capture is not None:
                capture.final_scrub()

    # 擦除跟着子进程走，不跟页面决策走：等待线程三条路径都会在「页面决策完成」时
    # 收工，而 dsh 之后仍会往同一份 stdout 公告认证链接（见 _TokenScrubber）。
    _TokenScrubber(capture, proc, url).start()
    threading.Thread(target=_wait_and_open, daemon=True).start()
    return "started", url


# ------------------------------------------------------------------ 生命周期
# 「停止 / 重启」的取证与终止。为什么要按端口反查进程：桌宠既可能自己拉起
# dsh（子进程脱离父进程存活，见 _spawn 的说明），也可能复用你手动跑着的实例
# ——两条路径都没有可用的句柄，唯一可靠的共同事实是「谁在监听那个端口」。
#
# dsh CLI 自身没有 stop/exit 子命令（lib/bin.js 只有 web / plugin / dump-config），
# 所以只能由宿主（桌宠）完成收尾；--no-open 让服务静默常驻之后，这是用户
# 关闭它的唯一入口——以前关掉那个可见控制台窗口就等于关服务，现在窗口不存在了。

# 命令行必须命中的特征：dsh 的包名/可执行名 + web 子命令。这是防「pid 复用
# 误杀」的身份核验（实机教训：杀前必须核对命令行/可执行路径，不能只看 pid）。
_HARNESS_CMDLINE_TOKENS = ("dsh", "web")

# 镜像提示（按端口反查路径）：持有监听 socket 的是 node（或 dsh 本体）。
_HARNESS_IMAGE_HINTS = ("node", "dsh")
# 自拉起收口专用的镜像提示（比上面多认 cmd）：Windows 上 dsh 是 npm 生成的
# `.cmd` shim，``_wrap_cmd`` 会把它包成 ``cmd.exe /c <...>\dsh.CMD web``——
# 于是**直接子进程**（我们记下 pid 的那个）镜像是 cmd.exe，真正监听端口的是它
# 的 node 子进程（本机实测 ``which("dsh")`` == %APPDATA%\npm\dsh.CMD）。
# 只对自拉起登记表放宽：那条路径另有更强的一重证据（pid 是本进程亲手 spawn 的，
# 且登记表为空时一次 terminate 都不会发）；按端口反查面对的是任意监听者，仍只认
# node/dsh 镜像，宁可不杀。
_SELF_LAUNCHED_IMAGE_HINTS = ("node", "dsh", "cmd")


@dataclass(frozen=True)
class HarnessProcess:
    """一个正在监听 dsh web 端口的进程（已通过命令行核验身份）。"""

    port: int
    pid: int
    command_line: str = ""


def _parse_windows_tcp_table(buffer: bytes, offset: int) -> list[tuple[str, int, int]]:
    """解析 GetExtendedTcpTable 结果 → [(local_addr, local_port, pid), ...]。

    MIB_TCPROW_OWNER_PID 是 6 个 DWORD（state / local addr / local port /
    remote addr / remote port / pid）。表头是 4 字节的 dwNumEntries，行数据从
    offset+4 开始；行内的 state 是第一个 DWORD，所以真正要读的
    local addr / local port / pid 落在 row_start+4/+8/+20。端口与 IPv4 地址按
    **网络字节序**存放，读出来要自己转回主机序。
    """
    if len(buffer) < 4:
        return []
    count = struct.unpack_from("<I", buffer, 0)[0]
    row_size = 24
    rows: list[tuple[str, int, int]] = []
    for index in range(count):
        row_start = offset + 4 + index * row_size
        if row_start + row_size > len(buffer):
            break
        local_addr, local_port = struct.unpack_from("<II", buffer, row_start + 4)
        pid = struct.unpack_from("<I", buffer, row_start + 20)[0]
        port = ((local_port & 0xFF) << 8) | ((local_port >> 8) & 0xFF)
        addr = ".".join(str((local_addr >> shift) & 0xFF) for shift in (0, 8, 16, 24))
        rows.append((addr, port, pid))
    return rows


def _windows_listener_pids(port: int) -> list[int]:
    """Windows 按端口反查监听进程（iphlpapi GetExtendedTcpTable，只读）。

    必须显式声明 restype/argtypes：ctypes 默认把返回值当 32 位 int、把指针参数
    当 c_int，64 位进程里会把缓冲区地址**截断成低 32 位**，函数返回非 0 而表是
    空的——本地实测就是这样拿到空列表的（探针脚本 probe-listener-pid.py 复现）。
    """
    import ctypes

    size = ctypes.c_ulong(0)
    iphlpapi = ctypes.windll.iphlpapi
    get_table = iphlpapi.GetExtendedTcpTable
    get_table.restype = ctypes.c_uint
    get_table.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    # AF_INET=2, TCP_TABLE_OWNER_PID_LISTENER=3；先问所需缓冲区大小再取表
    get_table(None, ctypes.byref(size), False, 2, 3, 0)
    buffer = ctypes.create_string_buffer(size.value or 1)
    if get_table(buffer, ctypes.byref(size), False, 2, 3, 0) != 0:
        return []
    pids: list[int] = []
    for _addr, row_port, pid in _parse_windows_tcp_table(buffer.raw, 0):
        if row_port == int(port) and pid > 0 and pid not in pids:
            pids.append(pid)
    return pids


def _parse_proc_net_tcp(text: str) -> dict[int, int]:
    """解析 /proc/net/tcp → {local_port: inode}（POSIX 反查用）。"""
    ports: dict[int, int] = {}
    for line in str(text or "").splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10:
            continue
        try:
            local = fields[1]
            state = fields[3]
            inode = int(fields[9])
        except (ValueError, IndexError):
            continue
        if state != "0A":  # TCP_LISTEN
            continue
        try:
            port = int(local.rsplit(":", 1)[1], 16)
        except (ValueError, IndexError):
            continue
        ports[port] = inode
    return ports


def _posix_listener_pids(port: int) -> list[int]:
    """POSIX 监听进程反查：/proc/net/tcp 拿 inode → /proc/*/fd 找属主。

    Linux 上纯 stdlib 可完成；macOS 没有 /proc，这里返回空列表（找不到 =
    回到 ``not-running`` 的安全分支，绝不猜 PID 去杀）。macOS 上的停止/重启
    因此不可用，这一点写在 README 里而不是猜一个进程。
    """
    try:
        table = Path("/proc/net/tcp").read_text(encoding="utf-8")
    except OSError:
        return []
    inode = _parse_proc_net_tcp(table).get(int(port))
    if inode is None:
        return []
    wanted = f"socket:[{inode}]"
    pids: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            for fd in (entry / "fd").iterdir():
                if os.readlink(fd) == wanted:
                    pid = int(entry.name)
                    if pid not in pids:
                        pids.append(pid)
                    break
        except OSError:
            continue
    return pids


def listener_pids(port: int) -> list[int]:
    """监听指定 TCP 端口的进程 PID 列表（只读；查询失败返回空列表）。"""
    try:
        if platform_facts.is_windows():
            return _windows_listener_pids(port)
        return _posix_listener_pids(port)
    except Exception:
        logging.debug("按端口反查监听进程失败 port=%s", port, exc_info=True)
        return []


def _powershell_exe() -> str:
    """找 powershell.exe：PATH 上找不到就退回系统目录的绝对路径。

    为什么需要退路：桌宠是 GUI 进程，从 Finder/Explorer/开机自启拿到的 PATH 往往
    残缺（同一个理由让本模块有 ``_augmented_path``），而 ``process_command_line``
    是**自拉起收口**的身份核验：它一失败，收口就按「读不到命令行 → 宁可不杀」放过，
    用户关掉桌宠后 dsh 仍然常驻、端口仍被占——「取消」看起来毫无效果。绝对路径是
    系统自带的稳定位置，不依赖 PATH。
    """
    found = _which("powershell")
    if found:
        return found
    system_root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate)


def process_command_line(pid: int) -> str | None:
    """读取进程命令行（身份核验用）。读不到返回 None（不猜、不杀）。"""
    if pid <= 0:
        return None
    try:
        if platform_facts.is_windows():
            result = subprocess.run(
                [
                    _powershell_exe(), "-NoProfile", "-NonInteractive", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}')"
                    ".CommandLine",
                ],
                capture_output=True, text=True, timeout=10,
                # 控制台子进程（powershell）写控制台代码页：命令行里含中文路径时
                # 按 UTF-8 解会失败，按区域编码（= 原先隐式值）解才对（issue #410）。
                encoding=locale.getpreferredencoding(False), errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode != 0:
                return None
            return (result.stdout or "").strip() or None
        return Path(f"/proc/{int(pid)}/cmdline").read_bytes().replace(
            b"\x00", b" "
        ).decode("utf-8", "replace").strip() or None
    except Exception:
        logging.debug("读取进程命令行失败 pid=%s", pid, exc_info=True)
        return None


def _pid_image_path(pid: int) -> str | None:
    """进程可执行文件路径（第二重身份核验；读不到返回 None）。"""
    if pid <= 0:
        return None
    try:
        if platform_facts.is_windows():
            import ctypes
            from ctypes import wintypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(1024)
                ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(size)
                )
                return buf.value if ok else None
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        return os.readlink(f"/proc/{int(pid)}/exe")
    except Exception:
        return None


def _looks_like_harness(pid: int, command_line: str | None,
                        *, image_hints: tuple[str, ...] = _HARNESS_IMAGE_HINTS) -> bool:
    """进程是否确为 dsh web（命令行两个特征都命中，且镜像是期待的宿主之一）。

    宁可放过（返回 False → 用户看到「端口被别的程序占用」）也不误杀：杀错
    进程的代价远高于多点一次启动。

    ``image_hints`` 由调用方按证据强度选择：按端口反查用默认的 node/dsh；自拉起
    收口传 ``_SELF_LAUNCHED_IMAGE_HINTS``（多认 cmd，理由见该常量）。
    """
    lowered = str(command_line or "").lower()
    if not lowered or not all(token in lowered for token in _HARNESS_CMDLINE_TOKENS):
        return False
    image = (_pid_image_path(pid) or "").lower()
    if not image:
        # 读不到镜像路径（权限/受保护进程）：命令行已带 dsh + web，按可信处理
        return True
    return any(hint in image for hint in image_hints)


def find_harness_process(port: int = DEFAULT_PORT) -> HarnessProcess | None:
    """找出本机正在运行的 dsh web（配置端口优先，其次官方默认 3080）。"""
    for candidate in _candidate_ports(port):
        if not is_running(candidate):
            continue
        for pid in listener_pids(candidate):
            command_line = process_command_line(pid)
            if _looks_like_harness(pid, command_line):
                return HarnessProcess(port=candidate, pid=pid, command_line=command_line or "")
    return None


def describe_harness_process(port: int = DEFAULT_PORT) -> HarnessProcess | None:
    """确认框/诊断用的现状描述（只读）。"""
    return find_harness_process(port)


def _terminate_process_tree(pid: int, proc=None) -> bool:
    """终止进程及其子进程树，返回终止命令是否成功（Windows taskkill /T /F；POSIX 按进程组先 TERM 后 KILL）。

    Windows 上的 .cmd shim
    会让 dsh 以「cmd → node」两层形态存在，/T 才能收干净；CREATE_NO_WINDOW
    防止 GUI 进程里凭空弹一个空白控制台窗口（实机反馈）。
    POSIX 上 dsh 常为「npx → node」两层：只 kill 顶层 pid 会留下 node 子进程，
    故按进程组终止（桌宠自拉实例 spawn 时 start_new_session=True，进程组即
    dsh 自己的组）。**仅当目标是自己进程组的组长（pgid == pid）才 killpg**：
    交互 shell 的前台作业与 start_new_session 的子进程都是组长；而脚本里
    `dsh web &` 这类后台启动的 dsh 属于脚本的组，killpg 会把整个脚本组连带
    终止——该场景回退单 pid kill（爆炸半径宁小勿大）。目标组恰为本进程组
    时同样回退单 pid kill，绝不向自己的组发信号。

    返回值的语义（G1 修复）：Windows 取 taskkill 返回码——非零且目标仍存活
    才算失败（非零但进程已不存在，如 128/查无此进程，说明它先死了，不算失败），
    调用方**不得**把失败记成已终止；POSIX 以信号是否实际送达为返回值，
    调用方的存活复核兜底（见 ``stop_self_launched_harness`` 的终止后复查）。

    ``proc``（可选）：目标的 Popen 句柄。给出时 POSIX 的 TERM 后等待用
    ``proc.poll()`` 判活——``is_running_pid`` 对未回收的僵尸返回存活，
    会让 TERM 成功的常规路径白等 3s 再补一发对僵尸无效的 SIGKILL
    （ds/sol R3）；poll 顺带完成回收，僵尸消失。且给出 ``proc`` 时**发信号前**
    先查它：句柄已死说明「我们的子进程已被终止（可能由并发收口完成）」，
    直接返回成功而**不向数字 pid 发任何信号**——数字 pid 此刻可能已被系统
    复用给别的进程，信号会打错目标（astra 终审 P1 的过期身份绑定）。
    """
    if proc is not None and proc.poll() is not None:
        return True  # 我们的子进程已被终止（并发收口先完成）：身份绑定，不再发信号
    if platform_facts.is_windows():
        result = subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            capture_output=True, text=True, timeout=15,
            # taskkill 是控制台程序：错误文案按控制台代码页写（中文 Windows 上是
            # GBK），这行输出只进日志，但读线程抛异常会把 rc 之外的诊断丢掉（#410）。
            encoding=locale.getpreferredencoding(False), errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode != 0:
            if not is_running_pid(pid):
                # 非零但目标已不存在（128/查无此进程）：它先死了，不算失败
                return True
            logging.warning(
                "停止 dsh：taskkill pid=%d 返回码 %s: %s%s",
                pid, result.returncode,
                (result.stdout or "").strip(), (result.stderr or "").strip(),
            )
            return False
        return True

    def _group_kill(sig) -> bool:
        try:
            pgid = os.getpgid(int(pid))
        except (OSError, ProcessLookupError):
            pgid = None
        # 只杀目标自己领导的组；本进程组与非目标领导的组都回退单 pid
        if pgid is not None and pgid == int(pid) and pgid != os.getpgrp():
            try:
                os.killpg(pgid, sig)
                return True
            except (OSError, ProcessLookupError):
                pass
        try:
            os.kill(int(pid), sig)
            return True
        except OSError:
            return False

    delivered = _group_kill(signal.SIGTERM)
    deadline = time.monotonic() + 3.0

    def _still_alive() -> bool:
        if proc is not None:
            return proc.poll() is None  # 句柄判活顺带 reap（僵尸消失）
        return is_running_pid(pid)

    while time.monotonic() < deadline and _still_alive():
        time.sleep(0.05)
    if _still_alive():
        delivered = _group_kill(signal.SIGKILL) or delivered
    if not delivered and not is_running_pid(pid):
        # 信号未送达但目标已不存在：它先死了，与 nt 的 128 豁免对称（ds R3）
        return True
    return delivered


# 收口单飞标记（终审修复）：并发收口合并为一个执行体，见
# ``stop_self_launched_harness`` docstring 的「单飞」节。
_STOP_INFLIGHT = False


def is_running_pid(pid: int) -> bool:
    """进程是否仍存活（供停止后确认用）。

    Windows 用 GetExitCodeProcess==STILL_ACTIVE：OpenProcess 能打开并不代表
    进程活着（父进程持有句柄时，已死的子进程仍可被打开）——实机教训，
    故这里以退出码判定而非"能否打开句柄"。
    """
    if pid <= 0:
        return False
    try:
        if platform_facts.is_windows():
            return _windows_pid_alive(pid)
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def _windows_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def stop_harness(port: int = DEFAULT_PORT) -> tuple[str, str]:
    """停止本机运行的 dsh web；返回 (status, info)。

    status：
    - ``stopped``      已确认终止（端口不再监听，或进程已退出）；
    - ``not-running``  没有在跑的实例（含端口没监听）；
    - ``not-ours``     端口被非 dsh 进程占用 —— **不做任何终止**，把 PID 与
                       命令行原样回报给用户，避免误杀；
    - ``error``        终止过程异常。
    """
    for candidate in _candidate_ports(port):
        if not is_running(candidate):
            continue
        pids = listener_pids(candidate)
        if not pids:
            # 端口在监听但反查不到属主：不知道是谁，绝不猜 PID
            return "error", f"端口 {candidate} 正在监听，但读不到持有它的进程（权限不足？）"
        # 先把所有持有者核验完再动手：中途返回 not-ours 时不许已经杀了一半
        targets: list[int] = []
        for pid in pids:
            command_line = process_command_line(pid)
            if not _looks_like_harness(pid, command_line):
                return "not-ours", (
                    f"端口 {candidate} 由 PID {pid} 占用，命令行不是 dsh web："
                    f"{command_line or '（读不到）'}"
                )
            targets.append(pid)
        for pid in targets:
            try:
                ok = _terminate_process_tree(pid)
            except Exception as exc:
                logging.exception("停止 dsh 失败 pid=%s", pid)
                return "error", f"终止 PID {pid} 失败：{exc}"
            if not ok:
                return "error", f"终止 PID {pid} 失败（终止命令未成功，详见日志）"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and is_running(candidate):
                time.sleep(0.05)
            if is_running(candidate):
                return "error", f"已发送终止命令，但端口 {candidate} 仍在监听（PID {pid}）"
            return "stopped", f"已停止 DeepSeek Harness（PID {pid}，端口 {candidate}）。"
    return "not-running", "本机没有在运行的 DeepSeek Harness 服务。"


def stop_self_launched_harness() -> list[int]:
    """停掉**本进程自拉起**的 dsh web，返回真正终止的 pid 列表。

    与 ``stop_harness`` 的区别：后者按端口反查「谁在监听」，会终止包括用户
    自己在终端跑着的实例（所以它必须先弹确认框）；本函数是**无确认的收口**路径
    （桌宠正常退出 / DSH 联动被关掉），因此只能动自己有把握的进程——三重条件
    缺一不可，任何一条不成立就放过：

    1. pid 在自拉起登记表里（``_spawn`` 记的）——用户手动起的实例永不在表中；
    2. 进程仍存活（早已退出 / pid 复用给别的进程都不必动手）；
    3. 终止前**重新读取**当下命令行并经 ``_looks_like_harness`` 复核（dsh + web
       双特征 + 镜像是 node/dsh/cmd）。登记的是几分钟前记下的 pid，中间可能已被
       系统复用；读不到命令行（PowerShell 超时/权限）同样放过——宁可不杀。

    复核不过的 pid 保留在登记表里（下次收口再判）；已死或已终止的移出。

    身份门槛（G3 修复）：登记表只记 pid 是不够的——原子进程死亡后 pid 可能被
    系统复用给**用户自己的** dsh 实例，命令行复核会通过 → 误杀。所以收口只认
    「登记表 pid + **仍活着的自拉起 Popen 句柄**」；原进程已退出（或句柄已被
    回收）的 pid 一律只销登记不下刀——误杀用户实例的方向一次都不许发生。

    终止确认（G1 修复）：``_terminate_process_tree`` 现在返回成败；失败或
    终止后仍存活的 pid 保留登记（下次收口再试），**绝不**记成已终止。

    已知边界（R2 评审提出）：直接子进程（cmd.exe）先死而 node 子树存活时，
    登记 pid 按「原进程已退出」销记后，孤儿子树的身份不再可考——按「非我所有
    不杀」放过；端口仍被占时可走 ``stop_harness`` 的端口反查路径（有用户确认
    与命令行复核），无确认路径上绝不追杀孤儿。

    单飞（终审修复）：并发收口（联动关闭线程 / 退出主线程 / 自动拉起补偿）
    由 ``_STOP_INFLIGHT`` 合并——后到者直接返回空表。没有它，两条收口会共享
    一份过期快照：一方已终止并回收，另一方仍凭旧检查结果向**数字 pid** 发信号
    （POSIX 下 pid 可能已被复用 → 误杀，astra 终审 P1）。
    """
    global _STOP_INFLIGHT
    with _OWNERSHIP_LOCK:
        if _STOP_INFLIGHT:
            logging.info("已有收口在进行，本次合并跳过（单飞）")
            return []
        _STOP_INFLIGHT = True
    try:
        return _stop_self_launched_harness_inner()
    finally:
        with _OWNERSHIP_LOCK:
            _STOP_INFLIGHT = False


def _stop_self_launched_harness_inner() -> list[int]:
    terminated: list[int] = []
    with _OWNERSHIP_LOCK:
        registry_snapshot = list(_SELF_LAUNCHED_PIDS)
    for pid in registry_snapshot:
        _reap_children()
        child = _child_for(pid)
        if child is None or child.poll() is not None:
            logging.info(
                "自拉起登记 PID %s 的原进程已退出（pid 或已复用），仅销登记不终止",
                pid,
            )
            _forget_self_launched(pid)
            continue
        if _SELF_LAUNCHED_KIND.get(pid) == "desktop":
            # 桌面端是用户的主力应用：登记只为可考，收口绝不终止。
            # 位置在「按句柄判死」**之后**：活着的 desktop 跳过终止，但用户
            # 已经关掉的那条登记必须销掉，否则每次退出都留一条永不消费的死 pid。
            continue
        if not is_running_pid(pid):
            _forget_self_launched(pid)
            continue
        command_line = process_command_line(pid)
        if not _looks_like_harness(
            pid, command_line, image_hints=_SELF_LAUNCHED_IMAGE_HINTS,
        ):
            logging.info(
                "跳过自拉起登记中的 PID %s：命令行复核未通过（%s）",
                pid, command_line or "读不到命令行",
            )
            continue
        try:
            ok = _terminate_process_tree(pid, proc=child)
        except Exception:
            logging.exception("停止自拉起的 dsh 失败 pid=%s", pid)
            continue
        if not ok:
            logging.warning(
                "停止自拉起的 dsh：终止命令未成功 pid=%s（保留登记，下次收口再试）", pid)
            continue
        deadline = time.monotonic() + 2.0
        # 用子进程句柄确认死亡（R2 修复）：POSIX 下 ``is_running_pid`` 对未回收的
        # 僵尸返回存活（kill(pid,0) 成功），会白等 2s 再误判「没杀掉」；``poll()``
        # 顺带完成回收（僵尸消失），Windows 上同样精确且更便宜。
        while time.monotonic() < deadline and child.poll() is None:
            time.sleep(0.05)
        if child.poll() is None:
            logging.warning(
                "已发终止命令但 PID %s 仍存活（保留登记，下次收口再试）", pid)
            continue
        _forget_self_launched(pid)
        terminated.append(pid)
    if terminated:
        logging.info("已停止自拉起的 dsh web：PID %s", terminated)
    return terminated


def restart_harness(port: int = DEFAULT_PORT, *, open_browser: bool = True) -> tuple[str, str]:
    """重启 dsh web：先停后起。stop 的 ``not-ours`` 会原样上报且**不启动新实例**。"""
    status, info = stop_harness(port)
    if status not in ("stopped", "not-running"):
        return status, info
    # 同 GUI 的「重启服务」：重启的是 web 服务进程，不跟随 harness_launch_target
    # （跟随会让装了桌面端的机器重启出桌面端，或直接报「桌面端已在运行」）。
    return launch_harness(port, open_browser=open_browser, target="web")


# 「已在运行但没有界面」的两种文案：状态说明（text）+ 恢复步骤（informative）。
# 两者缺一不可——只说「已在运行」等于什么都没说（issue #359 的原症状）。
_DESKTOP_ALREADY_NOTICES = {
    DESKTOP_ALREADY_UNRAISED: (
        "DeepSeek Harness 桌面端窗口已经存在，但系统没有允许桌宠把它切到前台。",
        "请用 Alt+Tab 或任务栏切换到「DeepSeek Harness」窗口。\n\n"
        "（桌面端进程仍在运行，本次没有重新启动，避免开出第二个实例。）",
    ),
    DESKTOP_ALREADY_NO_WINDOW: (
        "DeepSeek Harness 已有后台进程，但没有可显示的窗口。",
        "常见于桌面端正在启动，或主窗口已关闭但进程仍驻留（可能驻留很久）。\n\n"
        "可以这样恢复：\n"
        "1. 等 5~10 秒后再点一次「启动桌面端界面」；\n"
        "2. 也可以从开始菜单或桌面快捷方式手动打开 DeepSeek Harness；\n"
        "3. 若窗口一直不回来，可在任务管理器里结束「DeepSeek Harness」后再点一次"
        "（桌宠不会替你结束它）。\n\n"
        "（为避免开出第二个实例，本次没有重新启动桌面端。）",
    ),
}


def _notify_desktop_already(parent, info: str) -> None:
    """「已在运行但没能唤起窗口」的可操作提示（模态框，不会一闪而过）。

    issue #359：这两种处境过去共用一句 6 秒气泡「桌面端已在运行。」——用户既
    看不懂发生了什么，也没有任何可做的动作。文案必须同时回答「现在是什么状态」
    与「我该怎么办」，并且说明本次没有重复启动（避免用户误以为在等冷启动）。
    """
    from PySide6.QtWidgets import QMessageBox

    text, body = _DESKTOP_ALREADY_NOTICES.get(
        info, _DESKTOP_ALREADY_NOTICES[DESKTOP_ALREADY_NO_WINDOW])
    box = QMessageBox(parent)
    box.setWindowTitle("DeepSeek Harness 桌面端")
    box.setIcon(QMessageBox.Icon.Information)
    box.setText(text)
    box.setInformativeText(body)
    box.exec()


# 「已有实例在跑，但要求浏览器重新认证」的提示（issue #381）。
# 为什么不能只开裸地址：那个页面就是一行 `dsh web authentication required`，
# 没有入口也没有解释；用户能做的只有「重启服务 → 拿新认证链接」这一条路，而它
# 已经在 Harness 子菜单里（重启带终止确认，破坏性动作不该被藏进一个 401 分支里
# 自动执行）。所以这里只把状态与入口讲清楚，不替用户做破坏性决定。
_WEB_NEEDS_AUTH_NOTICE = (
    "这个 dsh web 实例要求重新认证，本次没有打开页面。",
    "服务本身在正常运行，但浏览器里没有有效的认证 Cookie（全新安装、换过浏览器、"
    "清过 Cookie，或距上次认证已超过 30 天都会这样）。\n\n"
    "此时打开裸地址只会看到一行「dsh web authentication required」，"
    "没有可用入口，所以桌宠没有替你开页面。\n\n"
    "可以这样恢复：\n"
    "1. 右键桌宠 →「DeepSeek Harness」→「重启服务」（会先告诉你要终止哪个进程）；\n"
    "2. 重启后桌宠会直接打开带认证的页面，认一次即可，之后 30 天内裸地址也能直接进。",
)


def _notify_web_needs_auth(parent) -> None:
    """「该实例要求重新认证」的模态说明（issue #381，见上面的文案注释）。"""
    from PySide6.QtWidgets import QMessageBox

    text, body = _WEB_NEEDS_AUTH_NOTICE
    box = QMessageBox(parent)
    box.setWindowTitle("DeepSeek Harness")
    box.setIcon(QMessageBox.Icon.Information)
    box.setText(text)
    box.setInformativeText(body)
    box.exec()


def launch_harness_gui(parent=None, action: str = "start", target: str = "auto") -> None:
    """GUI 菜单入口：探测/确认/启动/停止全部离开 GUI 线程，结果回 GUI 线程提示。

    ``target``（仅 action="start" 有意义）："auto" / "service"（只起服务，不开
    浏览器）/ "web" / "desktop"（后两者是显式要界面）；重启/停止只作用于 web
    服务进程（desktop 是用户的主力应用，桌宠绝不终止它）。

    命令解析可能同步执行 `npm root -g`（最长 15 秒）、进程反查在 Windows 上
    跑 PowerShell `Get-CimInstance`（最长 10 秒），放在 GUI 线程会卡住界面；
    确认框经 ``QTimer.singleShot`` 回 GUI 线程弹出（worker 用 Event 等答复），
    且菜单项已 close_on_trigger（回调延迟到菜单关闭后）——macOS 原生菜单跟踪
    会话中弹模态框会被 AppKit 抑制，与设置对话框首次点击无反应同源。

    桌面端「已在运行」不再是静默的一句气泡（issue #359）：窗口被唤起时气泡说明
    「已切到前台、没有重复启动」，唤起不了时弹出带恢复步骤的模态框。

    ``action``：
    - ``start``   启动/复用本机实例并打开页面（旧行为，唯一不弹确认框的动作）；
    - ``restart`` 先停止再启动（带确认框，列出将终止的 PID/端口）；
    - ``stop``    只停止（带确认框）。

    停止/重启为什么必须有确认框：按端口找到的进程可能是用户自己在终端里
    跑着的 dsh，静默 kill 会打断他手上的会话——这是破坏性动作，必须先讲清楚
    「要终止谁」再动手。
    """
    from PySide6.QtCore import QObject, QTimer
    from PySide6.QtWidgets import QMessageBox

    result: dict = {}
    # 创建于 GUI 线程，作为 singleShot 的 context：保证回调回到 GUI 线程。
    # 必须经闭包链持活到 _show 投递完成（worker 结束后若 bridge 被 GC，
    # 已排队的回调会随 C++ 对象销毁被静默丢弃）。
    bridge = QObject()
    holders = [bridge]

    def _bubble(text: str, duration: int = 6000) -> None:
        show = getattr(parent, "show_bubble", None)
        if callable(show):
            show(text, duration)

    def _show() -> None:
        holders.clear()  # 已投递：解除持活，bridge 随闭包链断开回收
        status = result.get("status")
        info = result.get("info", "")
        if status in ("already", "started"):
            if info in DESKTOP_ALREADY_INFOS or info == "desktop":
                if status == "started":
                    _bubble("正在启动 DeepSeek Harness 桌面端……")
                elif info == DESKTOP_ALREADY_WINDOW:
                    # 场景 A：窗口真的到前台了，效果本身可见；气泡只补一句「没重开」
                    _bubble("DeepSeek Harness 桌面端窗口在运行中，已为你切到前台（没有重复启动）。", 8000)
                else:
                    # 场景 B / 抢前台失败：一闪而过的气泡说不清，必须给出恢复步骤
                    _notify_desktop_already(parent, info)
                return
            if status == "started":
                # 首次运行 npx 拉包 + dsh 自举可能要几分钟，不给反馈用户会以为没反应
                _bubble("正在后台启动 dsh web（首次运行需下载组件，可能要几分钟），就绪后会自动打开浏览器……")
            return
        if status == "needs-auth":
            # 已有实例要求重新认证：不开那张 401 页面，给出可操作入口（issue #381）
            _notify_web_needs_auth(parent)
            return
        if status == "stopped":
            _bubble(info or "已停止 DeepSeek Harness 服务。")
            return
        if status == "not-running":
            _bubble("本机没有在运行的 DeepSeek Harness 服务。")
            return
        if status == "not-ours":
            QMessageBox.warning(
                parent,
                "停止 DeepSeek Harness",
                "端口被一个不是 dsh 的进程占用，为避免误杀已放弃操作。\n\n" + info,
            )
            return
        if status == "unsupported":
            QMessageBox.warning(
                parent,
                "启动 DeepSeek Harness",
                "当前系统暂不支持自动拉起桌面端界面（本版本仅 Windows 支持）。\n"
                "请改用「启动 dsh web 界面」。",
            )
            return
        if status == "not-found":
            if info == "desktop":
                QMessageBox.warning(
                    parent,
                    "启动 DeepSeek Harness",
                    "未检测到 DeepSeek Harness 桌面端安装。\n"
                    "可先装桌面端，或改用「启动 dsh web 界面」。",
                )
                return
            QMessageBox.warning(
                parent,
                "启动 DeepSeek Harness",
                "未找到 dsh 命令。请先安装 Node.js 后执行：\n"
                "npm install -g @deepseek-ai/dsh\n"
                "或直接使用：npx @deepseek-ai/dsh web",
            )
        elif status == "error":
            QMessageBox.critical(parent, "DeepSeek Harness", f"操作失败：{info}")

    def worker() -> None:
        if action in ("restart", "stop"):
            # 反查（PowerShell 最长 10s）在 worker 线程跑；确认框经
            # singleShot 回 GUI 线程弹出，worker 用 Event 等答复——
            # GUI 全程不被阻塞。
            # 局部名必须避开参数 ``target``（拉起目标）：同名会让 start 分支
            # 里的 ``target=target`` 读到未绑定的局部变量（UnboundLocalError
            # 被下方 except 吞成 error，所有「启动」入口静默失败）。
            try:
                found = describe_harness_process()
            except Exception as exc:
                result["status"], result["info"] = "error", _redact(str(exc))
                QTimer.singleShot(0, bridge, _show)
                return
            confirmed: dict = {}
            proceed = threading.Event()

            def _ask() -> None:
                try:
                    confirmed["ok"] = _confirm_harness_stop(
                        parent, found, restart=(action == "restart"))
                except Exception as exc:  # 父窗口销毁/对话框构造失败
                    confirmed["error"] = exc
                finally:
                    proceed.set()  # 任何结局都必须放行 worker，否则永久挂起零反馈

            QTimer.singleShot(0, bridge, _ask)
            proceed.wait()
            if "error" in confirmed:
                result["status"] = "error"
                result["info"] = _redact(str(confirmed["error"]))
                QTimer.singleShot(0, bridge, _show)
                return
            if not confirmed.get("ok"):
                return
        try:
            if action == "stop":
                status, info = stop_harness()
            elif action == "restart":
                status, info = stop_harness()
                if status in ("stopped", "not-running"):
                    # 重启的是**服务**（web 进程），与 target 无关：否则机器上装了
                    # 桌面端时，「重启服务」会去起桌面端（或在桌面端已运行时直接
                    # 报「已在运行」），服务再也起不来。
                    status, info = launch_harness(target="web")
                elif status == "not-ours":
                    pass  # 端口被别人占着：不启动第二个实例，把原因报给用户
            else:
                status, info = launch_harness(target=target)
        except Exception as exc:  # 线程内任何异常都要反馈，不能静默
            status, info = "error", _redact(str(exc))
        result["status"], result["info"] = status, info
        QTimer.singleShot(0, bridge, _show)

    threading.Thread(target=worker, daemon=True, name="pet-harness-launch").start()


def _confirm_harness_stop(parent, target: "HarnessProcess | None", *, restart: bool) -> bool:
    from PySide6.QtWidgets import QMessageBox

    verb = "重启" if restart else "停止"
    if target is None:
        body = "当前没有检测到正在运行的 DeepSeek Harness 服务。"
        if restart:
            body += "\n仍要继续吗？将继续直接启动一个新的服务。"
        else:
            body += "\n无需停止。"
    else:
        body = (
            f"将要终止 dsh web 服务：\n"
            f"  端口 {target.port}　进程 PID {target.pid}\n"
            f"  {target.command_line or '（读不到命令行，已按端口与进程核验）'}\n\n"
            "若这是你自己在终端里跑着的实例，也会一并结束。"
        )
    box = QMessageBox(parent)
    box.setWindowTitle(f"{verb} DeepSeek Harness")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setText(f"确认{verb} DeepSeek Harness 服务？")
    box.setInformativeText(body)
    confirm = box.addButton(f"确认{verb}", QMessageBox.ButtonRole.AcceptRole)
    box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(confirm)
    box.exec()
    return box.clickedButton() is confirm
