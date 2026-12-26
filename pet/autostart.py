# -*- coding: utf-8 -*-
"""
开机自启动管理（跨平台）。

- Windows：HKCU Run 注册表键（无需管理员权限）；
- macOS：LaunchAgents plist（~/Library/LaunchAgents/）；
- Linux：XDG autostart .desktop（~/.config/autostart/）。

设计原则：**系统自启配置是唯一真相**。菜单勾选状态直接查它们，不与 config.json
冗余存储，避免两处状态不同步。

命令按运行形态自适应：
- PyInstaller 打包（sys.frozen）：Windows 自启动先用 `start /D` 切到 exe 所在目录再启动 exe；
  macOS/Linux 指向 .app 内二进制自身 / onedir 内二进制自身；
- 源码运行：Windows 用 `pythonw -m pet`，macOS/Linux 用 `python -m pet`（带工作目录）。

删除（关闭自启 / 卸载清理）之前必须先判定值数据指向**本次安装目录**：值名取自
`APP_DIR_NAME`，与"谁装的"无关，同一台机器上可能是另一个安装写的同名值。判不出
归属的一律保留——宁可留一个自启项，也不误删别人的（判定在 `run_value_verdict`，
唯一的删除原语是 `_delete_run_value`）。
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import sys
from pathlib import Path

from . import platform_facts
from .config import APP_DIR_NAME

# macOS LaunchAgent 按变体隔离（plist 文件名/Label），避免多版本互覆盖
_APP_BASE_ID = "com.merzlin.dsh-pet-standalone"
PLIST_LABEL = (
    _APP_BASE_ID
    if APP_DIR_NAME == "dsh-pet-standalone"
    else f"{_APP_BASE_ID}.{APP_DIR_NAME}"
)
# Windows 自启注册表值名按变体隔离（如 dsh-pet-standalone-webm-chat）。
# 每个变体只管理自己的值，避免“关无 Chat 版把 Chat 版也关了”。
VALUE_NAME = APP_DIR_NAME
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 历史/各变体可能写入过的值名；仅用于启动时清理“指向已不存在路径”的失效项，
# 不影响其他仍有效的变体自启。
KNOWN_VALUE_NAMES = (
    "dsh-pet-standalone",
    "dsh-pet-standalone-webm",
    "dsh-pet-standalone-webm-chat",
    "dsh-pet-standalone-gif",
    "dsh-pet-standalone-gif-chat",
)

# 自启值归属：值名取自 ``APP_DIR_NAME``，与"谁装的"无关——同一台机器上可以是
# **另一个安装**写下的同名值。因此删除前必须看值数据指向哪个目录，而不是看值名。
OWN = "own"              # 数据指向本次安装目录
FOREIGN = "foreign"      # 数据指向另一个安装目录
ABSENT = "absent"        # 值不存在
UNPARSED = "unparsed"    # 数据解析不出可信路径（fail-safe：保留）

if platform_facts.is_windows():
    import winreg


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{PLIST_LABEL}.plist"


def _desktop_path() -> Path:
    """Linux XDG autostart 目录（兼容无 XDG_CONFIG_HOME 的环境）。"""
    base = Path.home() / ".config"
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg:
        base = Path(xdg)
    return base / "autostart" / f"{PLIST_LABEL}.desktop"


def _linux_desktop_content() -> str:
    """Linux 自启 .desktop 内容；源码运行经 sh 切工作目录，打包运行直接指向二进制。"""
    if getattr(sys, "frozen", False):
        command = f"{shlex.quote(str(Path(sys.executable).resolve()))} --slot 0"
    else:
        root_quoted = shlex.quote(str(_project_root()))
        exe_quoted = shlex.quote(str(sys.executable))
        inner_cmd = f"cd {root_quoted} && exec {exe_quoted} -m pet --slot 0"
        command = f"/bin/sh -c {shlex.quote(inner_cmd)}"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name=dsh-pet ({APP_DIR_NAME})\n"
        f"Exec={command}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        "Comment=Desktop pet companion\n"
    )


def _pythonw_path() -> str:
    """Windows 源码运行时，取与 python.exe 同目录的 pythonw.exe（无控制台窗口）。"""
    exe = sys.executable
    if platform_facts.is_windows() and exe.lower().endswith("python.exe"):
        return exe[: -len("python.exe")] + "pythonw.exe"
    return exe


def _win_command_is_current(command: str) -> bool:
    """判断 Windows 自启命令是否已是“先切工作目录再启动”的新格式。"""
    return "cmd /c start" in command.lower()


def _iter_known_win_values() -> list[tuple[str, str]]:
    """读取注册表里所有已知 dsh-pet 自启值，返回 [(name, command), ...]。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            found = []
            for name in KNOWN_VALUE_NAMES:
                try:
                    command, _ = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    continue
                found.append((name, str(command or "")))
            return found
    except OSError:
        return []


def _win_command_target_exists(command: str) -> bool:
    """判断 Windows 自启命令引用的路径是否仍然存在。

    命令格式形如：
      cmd /c start "" /D "C:\\path\\to\\dir" "C:\\path\\to\\app.exe"
    只要任一被引用的非空路径已不存在，就视为失效自启项。
    """
    if not isinstance(command, str) or not command.strip():
        return False
    quoted = re.findall(r'"([^"]*)"', command)
    paths = [item for item in quoted if item.strip()]
    if not paths:
        return True
    return all(Path(item).exists() for item in paths)


def _canonical(path_text) -> str | None:
    """把路径规范化成可等价比较的文本；判不出返回 None。

    覆盖注册表里真实出现过的差异：引号包裹、正/反斜杠、大小写、末尾分隔符、
    8.3 短名与长名（``realpath`` 在 Windows 上走 GetFinalPathNameByHandle，
    真有这个路径时才解析得到长名）。
    """
    if isinstance(path_text, Path):
        text = str(path_text)
    elif isinstance(path_text, str):
        text = path_text
    else:
        return None
    text = text.strip().strip('"').strip()
    if not text:
        return None
    is_win_style = bool(re.match(r"^[A-Za-z]:[\\/]", text)) or text.startswith("\\\\")
    if not is_win_style and (not text.startswith("/") or re.fullmatch(r"/[A-Za-z0-9]", text)):
        return None
    import ntpath
    import posixpath

    mod = ntpath if is_win_style else posixpath
    text = mod.expandvars(text)
    if not mod.isabs(text):
        return None
    try:
        if is_win_style:
            text = ntpath.realpath(text) if (platform_facts.is_windows() and os.path.exists(text)) else ntpath.normpath(text)
        else:
            text = posixpath.realpath(text)
    except (OSError, RuntimeError, ValueError):
        return None
    return text.replace("\\", "/").rstrip("/").lower()


def install_dir() -> Path | None:
    """本次运行的安装目录——自启归属判定的基准。

    打包运行 = exe 所在目录；源码运行 = 仓库根（``_win_command`` 写进 ``/D``
    的那一个）。判不出返回 ``None``：调用方据此按"无法判定"处理，绝不据此删除。
    """
    if getattr(sys, "frozen", False):
        exe = str(getattr(sys, "executable", "") or "").strip()
        if not exe:
            return None
        try:
            return Path(exe).resolve().parent
        except (OSError, RuntimeError, ValueError):
            return None
    return _project_root()


def autostart_targets(command) -> tuple[str, ...]:
    """自启命令里被引用的路径原文（引号形态优先，无引号时取整串与逐 token）。"""
    if not isinstance(command, str):
        return ()
    text = command.strip()
    if not text:
        return ()
    quoted = [item.strip() for item in re.findall(r'"([^"]*)"', text) if item.strip()]
    if quoted:
        return tuple(quoted)
    return tuple(part for part in [text, *text.split()] if part.strip())


def _value_owner(command, install) -> tuple[str, str]:
    """值数据归谁：返回 ``(OWN/FOREIGN/UNPARSED, 诊断用的原文)``。

    只要**任一**被引用的路径落在本次安装目录（它自己或它的直接子项）就算本次安装的；
    其余情况一律保守：解析不出可信路径 → ``UNPARSED``，解析出来但都不是本目录
    → ``FOREIGN``。两者都不许删（见 :func:`disable`）。
    """
    if not isinstance(command, str):
        return UNPARSED, repr(command)[:200]
    targets = autostart_targets(command)
    base = _canonical(install)
    if base is None or not targets:
        return UNPARSED, command.strip()[:200]
    other = ""
    resolved = False
    for target in targets:
        canonical = _canonical(target)
        if canonical is None:
            continue
        resolved = True
        if canonical == base or canonical.rsplit("/", 1)[0] == base:
            return OWN, ""
        if not other:
            other = target[:200]
    if not resolved:
        return UNPARSED, targets[0][:200]
    return FOREIGN, other


def run_value_verdict(name: str, install=None) -> tuple[str, str]:
    """读 HKCU Run 里 ``name`` 的数据并判定归属，返回 ``(verdict, detail)``。

    ``detail`` 只用于诊断（另一个安装的路径 / 判不出的原文），不参与判定。
    注册表打不开抛 ``OSError``，由调用方决定怎么报（:func:`disable` 按失败处理）。
    """
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        try:
            data, _kind = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            return ABSENT, ""
    return _value_owner(data, install_dir() if install is None else install)


def _delete_run_value(name: str) -> bool:
    """删除 HKCU Run 里的一个值——**唯一**的删除原语：只负责删，判定在调用方。

    返回是否真的删掉了（值本来就不存在 → ``False``，供需要计数的调用方使用）。
    """
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        try:
            winreg.DeleteValue(key, name)
        except FileNotFoundError:
            return False
    return True


def cleanup_stale_entries() -> int:
    """清理指向已不存在路径的失效开机自启项（Windows）。

    用户“更新后直接删除旧目录但忘了关自启”时，HKCU Run 里会残留指向
    已删除路径的命令，导致每次开机弹终端报“找不到文件夹”。这里只删除
    路径已失效的已知 dsh-pet 项，不影响其他仍有效的变体自启。
    """
    if not platform_facts.is_windows():
        return 0
    removed = 0
    try:
        for name, command in _iter_known_win_values():
            if _win_command_target_exists(command):
                continue
            try:
                if _delete_run_value(name):
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def is_enabled() -> bool:
    """当前变体是否已注册开机自启（只查当前变体自己的注册表值）。"""
    if platform_facts.is_windows():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                command, _ = winreg.QueryValueEx(key, VALUE_NAME)
                # 兼容旧版：已开启但仍是旧命令（直接指向 exe，未切工作目录）时，
                # 自动升级为新命令，避免开机自启因 CWD 不可写而解压失败。
                if (
                    getattr(sys, "frozen", False)
                    and isinstance(command, str)
                    and not _win_command_is_current(command)
                ):
                    try:
                        with winreg.OpenKey(
                            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
                        ) as write_key:
                            winreg.SetValueEx(
                                write_key, VALUE_NAME, 0, winreg.REG_SZ, _win_command()
                            )
                    except OSError:
                        # 只读场景（如权限异常）不强求升级，仍视为已启用
                        pass
                return True
        except FileNotFoundError:
            # 只认当前变体自己的值；其他变体的自启状态互不影响。
            return False
    if platform_facts.is_macos():
        return _plist_path().exists()
    if platform_facts.is_linux():
        path = _desktop_path()
        # 兼容手动删除或 DE 禁用：文件存在即视为已开启（与 macOS 同策略）
        return path.exists()
    return False


def _win_command() -> str:
    if getattr(sys, "frozen", False):
        # onefile 的 runtime_tmpdir="." 是相对“当前工作目录”解析的；
        # 开机自启（HKCU Run）默认工作目录可能是 System32 等不可写目录。
        # 用 start 先切到 exe 所在目录再启动 exe，既保证解压目录在 exe 同目录，
        # 又不会让 cmd 窗口一直等待桌宠退出。开机自启固定指定 --slot 0。
        exe = Path(sys.executable).resolve()
        return f'cmd /c start "" /D "{exe.parent}" "{exe}" --slot 0'
    return f'cmd /c start "" /D "{_project_root()}" "{_pythonw_path()}" -m pet --slot 0'


def _mac_program_args() -> list[str]:
    if getattr(sys, "frozen", False):
        # .app 内二进制路径，直接作为 LaunchAgent 程序运行
        return [str(sys.executable), "--slot", "0"]
    return [sys.executable, "-m", "pet", "--slot", "0"]


def enable() -> bool:
    """开启自启；返回是否写入成功（Windows 回读注册表验证，macOS 验证 plist 存在，Linux 验证 .desktop 存在）。"""
    if platform_facts.is_windows():
        try:
            # 只写当前变体自己的值，不影响其他 Chat/无 Chat 变体的自启状态。
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, _win_command())
            # 回读验证，防止写入被安全软件/策略静默拦截
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _ = winreg.QueryValueEx(key, VALUE_NAME)
            return bool(value)
        except OSError:
            return False
    elif platform_facts.is_macos():
        import plistlib

        try:
            _plist_path().parent.mkdir(parents=True, exist_ok=True)
            plist: dict = {
                "Label": PLIST_LABEL,
                "ProgramArguments": _mac_program_args(),
                "RunAtLoad": True,
            }
            if not getattr(sys, "frozen", False):
                plist["WorkingDirectory"] = str(_project_root())
            with _plist_path().open("wb") as f:
                plistlib.dump(plist, f)
            return _plist_path().exists()
        except OSError:
            return False
    elif platform_facts.is_linux():
        try:
            path = _desktop_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_linux_desktop_content(), encoding="utf-8")
            return path.exists()
        except OSError:
            return False
    return False


def disable() -> bool:
    """关闭自启；返回是否已清除。

    Windows 上删除前必须先判定值数据指向**本次安装目录**：值名取自
    ``APP_DIR_NAME``，与安装身份无关，同一台机器上可能是另一个安装写的同名值。
    指向别处（``FOREIGN``）或判不出（``UNPARSED``）一律保留，只记一条可诊断
    日志——宁可留一个自启项，也不误删别人的。
    """
    if platform_facts.is_windows():
        try:
            verdict, detail = run_value_verdict(VALUE_NAME)
        except OSError:
            return False
        if verdict == OWN:
            try:
                _delete_run_value(VALUE_NAME)
            except OSError:
                return False
            return True
        if verdict == ABSENT:
            return True     # 幂等：本来就没有这一项
        logging.getLogger(__name__).warning(
            "自启值 %s %s，保留不删：%s",
            VALUE_NAME,
            "属于另一个安装" if verdict == FOREIGN else "的数据无法解析",
            detail or "<空>",
        )
        return True
    elif platform_facts.is_macos():
        try:
            _plist_path().unlink(missing_ok=True)
            return True
        except OSError:
            return False
    elif platform_facts.is_linux():
        try:
            _desktop_path().unlink(missing_ok=True)
            return True
        except OSError:
            return False
    return True


def set_enabled(on: bool) -> bool:
    return enable() if on else disable()
