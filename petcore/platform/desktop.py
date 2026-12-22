"""Desktop capabilities and pre-QApplication setup; safe in headless diagnostics."""
from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

CAPABILITY_LABELS = {
    "global_hotkeys": "全局快捷键", "fullscreen_detection": "全屏自动隐藏",
    "foreground_window": "前台窗口识别", "microphone": "系统麦克风",
    "system_speech": "系统语音合成", "system_media": "系统媒体识别",
    "gpu": "GPU 监控", "game_fps": "游戏帧率", "autostart": "登录自启",
    "desktop_input": "桌宠定位与输入",
    "screen_capture": "截图",
}


@dataclass(frozen=True)
class DesktopCapability:
    supported: bool
    available: bool
    reason: str = ""


_WINDOWS_QPA = frozenset({"windows", "direct2d", "minimal", "offscreen"})
_DEFAULT_QPA_BY_PLATFORM = {"win32": "windows", "darwin": "cocoa", "linux": "xcb"}


def _same_path(left: str | Path, right: str | Path, *, platform: str) -> bool:
    try:
        if platform == "win32":
            return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
                os.path.abspath(str(right))
            )
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return str(left) == str(right)


def _resolve_pyside_plugin_dir(platform: str) -> Path | None:
    if platform == "win32":
        candidates: list[Path] = []
        if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
            meipass = Path(sys._MEIPASS)
            candidates.extend((meipass / "PySide6" / "plugins", meipass / "PySide6" / "Qt" / "plugins"))
        spec = importlib.util.find_spec("PySide6")
        if spec and spec.origin:
            parent = Path(spec.origin).parent
            candidates.extend((parent / "plugins", parent / "Qt" / "plugins"))
        for candidate in candidates:
            if candidate.is_dir():
                return candidate
        return candidates[0] if candidates else None
    if platform == "linux":
        spec = importlib.util.find_spec("PySide6")
        if spec and spec.origin:
            return Path(spec.origin).parent / "Qt" / "plugins"
    return None


def prepare_environment(environ=None, *, platform=None, plugin_dir=None) -> None:
    env = os.environ if environ is None else environ
    platform = platform or sys.platform
    if platform == "win32":
        raw_qpa = str(env.get("QT_QPA_PLATFORM") or "").strip()
        if raw_qpa:
            base_qpa = raw_qpa.split(":")[0].split(";")[0].strip().lower()
            if base_qpa not in _WINDOWS_QPA:
                env.pop("QT_QPA_PLATFORM", None)
        target_dir = Path(plugin_dir) if plugin_dir is not None else _resolve_pyside_plugin_dir("win32")
        if target_dir is not None:
            # 防止外部 Qt/Conda 环境变量劫持 PySide6 私有平台插件（引发 ABI 冲突）。
            env["QT_PLUGIN_PATH"] = str(target_dir)
            external = env.get("QT_QPA_PLATFORM_PLUGIN_PATH")
            if external and not _same_path(external, target_dir / "platforms", platform="win32"):
                env.pop("QT_QPA_PLATFORM_PLUGIN_PATH", None)
        return
    if platform != "linux":
        return
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        # Bundled Ubuntu 22.04 GLib cannot load newer host GVfs extensions.
        # Keep local GIO implementations; never mix incompatible module/library versions.
        env["GIO_MODULE_DIR"] = str(Path(sys._MEIPASS) / "gio-modules")
        env.pop("GIO_EXTRA_MODULES", None)
    if env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        env.setdefault("QT_QPA_PLATFORM", "xcb")
    if "fcitx" in env.get("XMODIFIERS", "").lower():
        env.setdefault("QT_IM_MODULE", "fcitx")
    if plugin_dir is None:
        plugin_dir = _resolve_pyside_plugin_dir("linux")
    if plugin_dir is not None:
        # PySide's private Qt ABI must not load system Qt/fcitx plugins (#71).
        env["QT_PLUGIN_PATH"] = str(plugin_dir)
        external = env.get("QT_QPA_PLATFORM_PLUGIN_PATH")
        if external and not _same_path(external, Path(plugin_dir) / "platforms", platform="linux"):
            env.pop("QT_QPA_PLATFORM_PLUGIN_PATH", None)


def capabilities(*, platform=None, qpa=None, environ=None) -> dict[str, DesktopCapability]:
    platform = platform or sys.platform
    env = os.environ if environ is None else environ
    qpa = (qpa or env.get("QT_QPA_PLATFORM", "")).split(":")[0].split(";")[0].lower()
    desktop = platform in ("win32", "darwin", "linux")
    windows = platform == "win32"
    ready = DesktopCapability(True, True)
    win_only = DesktopCapability(windows, windows, "" if windows else "此能力目前仅支持 Windows。")
    result = {name: win_only for name in (
        "global_hotkeys", "fullscreen_detection", "foreground_window", "microphone",
        "system_speech", "system_media", "gpu", "game_fps",
    )}
    result["autostart"] = DesktopCapability(desktop, desktop, "" if desktop else "当前平台没有自启后端。")
    if platform in ("linux", "darwin"):
        result["system_media"] = ready
        result["fullscreen_detection"] = ready
    result["desktop_input"] = ready
    result["screen_capture"] = DesktopCapability(desktop, desktop)
    if platform == "darwin" and sys.platform == "darwin" and qpa not in ("offscreen", "minimal"):
        from . import macos
        try:
            granted = macos.screen_capture_preflight()
        except (OSError, AttributeError):
            result["screen_capture"] = DesktopCapability(True, False, "无法检查系统录屏权限，请在桌面会话中重新运行诊断。")
        else:
            if not granted:
                result["screen_capture"] = DesktopCapability(True, False, "需要在系统设置的屏幕录制权限中允许此应用；点击截图入口可请求授权。")
    if platform == "linux":
        if qpa.startswith("wayland"):
            result["desktop_input"] = DesktopCapability(False, False, "原生 Wayland 暂不支持桌宠定位；请安装 XWayland 并使用 QT_QPA_PLATFORM=xcb。")
        elif not env.get("DISPLAY") and qpa not in ("offscreen", "minimal"):
            result["desktop_input"] = DesktopCapability(True, False, "没有 X11 DISPLAY；请在桌面会话安装并启用 XWayland/xcb。")
    elif not desktop:
        result["desktop_input"] = DesktopCapability(False, False, "当前桌面平台尚未适配。")
    return result


def startup_problem(
    *,
    platform=None,
    qpa=None,
    environ=None,
    plugins_dir=None,
    plugin_loader=None,
) -> str:
    platform = platform or sys.platform
    env = os.environ if environ is None else environ
    default_qpa = _DEFAULT_QPA_BY_PLATFORM.get(platform, "")
    raw_qpa = qpa if qpa is not None else env.get("QT_QPA_PLATFORM", default_qpa)
    qpa = str(raw_qpa or default_qpa).split(":")[0].split(";")[0].strip().lower()
    capability = capabilities(platform=platform, qpa=qpa, environ=env)["desktop_input"]
    if not capability.available:
        return capability.reason
    if platform == "win32" and qpa == "windows":
        from PySide6.QtCore import QLibraryInfo, QPluginLoader

        if plugins_dir is not None:
            plugins = Path(plugins_dir)
        else:
            env_plugins = str(env.get("QT_PLUGIN_PATH") or "").strip()
            env_candidate = Path(env_plugins.split(os.pathsep)[0]) if env_plugins else None
            if env_candidate is not None and env_candidate.is_dir():
                plugins = env_candidate
            else:
                plugins = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
        dll = plugins / "platforms" / "qwindows.dll"
        if plugin_loader is None and not dll.is_file():
            return (
                f"找不到 Qt Windows 平台插件：{dll}\n"
                "请确认压缩包已完整解压（保留 _internal 目录且未只复制单个 exe），"
                "并检查杀毒软件是否误隔离了插件文件。"
            )
        loader = (plugin_loader or QPluginLoader)(str(dll))
        if not loader.load():
            detail = str(loader.errorString() or "").strip()
            return (
                f"Qt Windows 平台插件无法加载：{dll}\n"
                f"原因：{detail or '未知错误'}\n"
                "排查建议：\n"
                "1. 确认已完整解压包含 _internal 的全部目录；\n"
                "2. 确认系统为 64 位 Windows 10（1809 及以上）或 Windows 11；\n"
                "3. 检查是否被 Windows 智能应用控制（SAC）或杀毒软件拦截了 DLL；\n"
                "4. 若缺少运行库，请安装最新版 Microsoft Visual C++ Redistributable (x64)。"
            )
        try:
            loader.unload()
        except Exception:  # noqa: BLE001 - 预检卸载异常不影响启动
            pass
    if platform == "linux" and qpa == "xcb":
        # Loading the plugin without creating its platform integration reports
        # missing shared libraries before QApplication would abort the process.
        from PySide6.QtCore import QLibraryInfo, QPluginLoader
        plugins = (
            Path(plugins_dir)
            if plugins_dir is not None
            else Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
        )
        loader = (plugin_loader or QPluginLoader)(str(plugins / "platforms/libqxcb.so"))
        if not loader.load():
            return ("Qt xcb 无法加载。Ubuntu 请安装 libxcb-cursor0 libxcb-xfixes0 "
                    "libxkbcommon-x11-0 libegl1；Wayland 会话还需 xwayland。\n" + loader.errorString())
    return ""


def show_startup_error(
    message: str,
    *,
    title: str = "dsh-pet-core 启动失败",
    platform: str | None = None,
    environ=None,
) -> bool:
    """在 Windows 图形启动失败时弹出原生中文提示框，避免 `--windowed` 下静默退出。"""
    text = str(message or "").strip()
    if not text:
        return False
    target_platform = platform or sys.platform
    if target_platform != "win32":
        return False
    env = os.environ if environ is None else environ
    if "PYTEST_CURRENT_TEST" in env:
        return False
    qpa = str(env.get("QT_QPA_PLATFORM") or "").split(":")[0].split(";")[0].strip().lower()
    if qpa in ("offscreen", "minimal"):
        return False
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, str(title), 0x10)
        return True
    except Exception:  # noqa: BLE001 - 弹窗失败时仍已记录日志与 stderr
        return False


def diagnostic_report(*, qpa=None) -> dict:
    return {
        "platform": sys.platform,
        "qpa": qpa or os.environ.get("QT_QPA_PLATFORM", "auto"),
        "session": os.environ.get("XDG_SESSION_TYPE", ""),
        "capabilities": {key: asdict(value) for key, value in capabilities(qpa=qpa).items()},
    }
