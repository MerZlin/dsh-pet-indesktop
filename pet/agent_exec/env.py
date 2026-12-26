# -*- coding: utf-8 -*-
"""受控执行 v2 的环境构造器（SPEC §2.6）：从**空环境**起手，绝不 `os.environ.copy()`。

求值顺序（§2.6.1，顺序本身就是安全属性）：

1. 从空开始（`CreateProcessW` 显式传 `lpEnvironment` 环境块，`CREATE_UNICODE_ENVIRONMENT`）；
2. 应用禁止集合（§2.6.3）——配方**不可覆盖**，命中即加载期硬错误；
3. 应用平台必需项（§2.6.2，可信宿主构造的值，不从进程环境继承）；
4. 最后应用配方声明项；配方若声明了禁止名或平台保留名 → `EnvContractError`（fail fast，
   **不静默丢弃、不「以配方为准」**）。

Windows 环境键**大小写不敏感去重**（以 `key.upper()` 为唯一键）：构造过程中出现仅
大小写不同的两个键 → 配方声明冲突 → 硬错误（§2.6.1 末条）。

替身目录（§2.6.4）由执行器按 request 创建，本模块只负责**算出布局**与**建/删目录**：
`<config.dir>/exec-sandbox/<request_id>/` 下的 `home/`、`appdata/`、`localappdata/`、
`temp/`、`cwd/`；`XDG_*` 与两个 git 空文件也在替身根内（角色见 `policy.SANDBOX_ROLE_BY_ENV_KEY`）。
替身里**不预置任何配置文件**——两个 git 空文件是「让 Git 读不到真实全局配置」的空壳。

本模块零 ctypes、零子进程、零网络：调用方把 `system_root`（`job.system_root()` 的结果）
与可信 exe 目录传进来，因此环境构造能在没有 Windows 内核调用的地方被直接测。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from types import MappingProxyType
from typing import Iterable, Mapping, Sequence

__all__ = [
    "ENV_BLOCK_MAX_CHARS",
    "EnvContractError",
    "EXECUTOR_ENV_KEYS",
    "PLATFORM_ENV_KEYS",
    "SandboxError",
    "SandboxLayout",
    "build_environment",
    "create_sandbox",
    "dispose_sandbox",
    "environment_block",
    "is_forbidden_name",
    "is_reserved_name",
    "sandbox_layout",
]

#: Windows 环境块上限（UTF-16 字符数）：超过就是 `CreateProcessW` 失败，提前硬拒绝。
ENV_BLOCK_MAX_CHARS = 32767

#: 执行器自己注入的 `GIT_*` / `UV_*` 项（§2.6.2 末组）：`GIT_*`/`UV_*` 整体属禁止族，
#: 这四个是唯一例外，且**配方仍然不能声明它们**（它们是平台保留名）。
EXECUTOR_ENV_KEYS = frozenset(
    {
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_TERMINAL_PROMPT",
        "UV_NO_CONFIG",
    }
)

#: §2.6.2 平台必需项全集（配方不可声明；同时是「空环境里到底有什么」的唯一清单）。
PLATFORM_ENV_KEYS = frozenset(
    {
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PATH",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_TERMINAL_PROMPT",
        "UV_NO_CONFIG",
        "PYTHONIOENCODING",
    }
)

#: §2.6.3 凭据类：**任何包含**这些子串的键。
_FORBIDDEN_SUBSTRINGS = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
    "ASKPASS",
)

#: §2.6.3 逐项列出的键（代理变量另按 `*_PROXY` 后缀覆盖，`HTTP_PROXY` 等在此重复列出）。
_FORBIDDEN_EXACT = frozenset(
    {
        # 网络代理
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        # 加载/搜索路径
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONEXECUTABLE",
        "PYTHONLEGACYWINDOWSSTDIO",
        "NODE_OPTIONS",
        "NODE_PATH",
        "NODE_REPL_EXTERNAL_MODULE",
        "NODE_EXTRA_CA_CERTS",
        # 启动配置
        "BASH_ENV",
        "ENV",
        "SHELL",
        "PROMPT_COMMAND",
    }
)

#: §2.6.3 按前缀整族禁止（`LD_*` / `DYLD_*`、身份与云、工具配置）。
_FORBIDDEN_PREFIXES = (
    "LD_",
    "DYLD_",
    "SSH_",
    "AWS_",
    "AZURE_",
    "GOOGLE_",
    "KUBE",
    "DOCKER_",
    "GH_",
    "GIT_",
    "UV_",
)

#: 替身根下由执行器创建的一级目录（§2.6.4，顺序即创建顺序）。
SANDBOX_SUBDIRS = ("home", "appdata", "localappdata", "temp", "cwd")

#: `request_id` 只许这些字符进目录名（fail closed：它由可信端产生，但路径拼接不接受猜测）。
_REQUEST_ID_ALLOWED = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class EnvContractError(ValueError):
    """环境契约被违反（配方声明了禁止名/保留名、键冲突、值非法）。加载期硬错误。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class SandboxError(RuntimeError):
    """替身目录建不起来 / cwd 不是空目录。`code` 用 §2.7.4 的原因码。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# 禁止集合 / 平台保留名
# --------------------------------------------------------------------------


def is_forbidden_name(key: str) -> bool:
    """§2.6.3 禁止集合（键大小写不敏感）。执行器自设的四个 `GIT_*`/`UV_*` 项是例外。"""
    upper = key.upper()
    if upper in EXECUTOR_ENV_KEYS:
        return False
    if upper in _FORBIDDEN_EXACT:
        return True
    if upper.endswith("_PROXY"):
        return True
    if any(marker in upper for marker in _FORBIDDEN_SUBSTRINGS):
        return True
    return any(upper.startswith(prefix) for prefix in _FORBIDDEN_PREFIXES)


def is_reserved_name(key: str) -> bool:
    """§2.6.2 平台保留名（配方不可声明）。"""
    return key.upper() in PLATFORM_ENV_KEYS


# --------------------------------------------------------------------------
# 替身目录（§2.6.4）
# --------------------------------------------------------------------------


def _require_absolute(path: str, field_name: str) -> str:
    if type(path) is not str or not path:
        raise EnvContractError("invalid_env", f"{field_name} 必须是非空 str")
    if "\x00" in path:
        raise EnvContractError("invalid_env", f"{field_name} 含 NUL")
    if not os.path.isabs(path):
        raise EnvContractError("invalid_env", f"{field_name} 必须是绝对路径：{path!r}")
    return path


@dataclass(frozen=True, slots=True)
class SandboxLayout:
    """一次执行的替身目录布局（纯路径计算，不碰文件系统）。"""

    request_id: str
    root: str
    home: str
    appdata: str
    localappdata: str
    temp: str
    cwd: str
    xdg_config: str
    xdg_cache: str
    xdg_data: str
    gitconfig_global: str
    gitconfig_system: str

    def all_dirs(self) -> tuple[str, ...]:
        return (
            self.root,
            self.home,
            self.appdata,
            self.localappdata,
            self.temp,
            self.cwd,
            self.xdg_config,
            self.xdg_cache,
            self.xdg_data,
        )


def sandbox_layout(config_dir: str, request_id: str) -> SandboxLayout:
    """`<config.dir>/exec-sandbox/<request_id>/` 的布局（§2.6.4）。"""
    config_dir = _require_absolute(config_dir, "config_dir")
    if type(request_id) is not str or not request_id:
        raise EnvContractError("invalid_env", "request_id 必须是非空 str")
    if len(request_id) > 128 or any(char not in _REQUEST_ID_ALLOWED for char in request_id):
        raise EnvContractError("invalid_env", f"request_id 含非法字符：{request_id!r}")
    if request_id.strip(".") == "":
        raise EnvContractError("invalid_env", f"request_id 不能是点号：{request_id!r}")
    root = os.path.join(config_dir, "exec-sandbox", request_id)
    return SandboxLayout(
        request_id=request_id,
        root=root,
        home=os.path.join(root, "home"),
        appdata=os.path.join(root, "appdata"),
        localappdata=os.path.join(root, "localappdata"),
        temp=os.path.join(root, "temp"),
        cwd=os.path.join(root, "cwd"),
        # XDG_* 必须落在替身根之内（§2.6.4 只有五个一级目录）。
        xdg_config=os.path.join(root, "appdata", "xdg-config"),
        xdg_cache=os.path.join(root, "localappdata", "xdg-cache"),
        xdg_data=os.path.join(root, "localappdata", "xdg-data"),
        gitconfig_global=os.path.join(root, "home", "gitconfig"),
        gitconfig_system=os.path.join(root, "home", "gitconfig-system"),
    )


def create_sandbox(layout: SandboxLayout) -> None:
    """按布局建目录与两个空 git 文件。任一失败 → `SandboxError`（不降级、不继承真实环境）。

    `cwd/` 必须是**空目录**（§2.6.4）：已存在但非空 → `cwd_missing`（§2.7.4 的码）。
    """
    try:
        for directory in layout.all_dirs():
            os.makedirs(directory, exist_ok=True)
        for path in (layout.gitconfig_global, layout.gitconfig_system):
            with open(path, "wb"):
                pass
    except OSError as exc:
        raise SandboxError("cwd_missing", f"替身目录创建失败：{exc}") from exc
    try:
        entries = os.listdir(layout.cwd)
    except OSError as exc:
        raise SandboxError("cwd_missing", f"替身 cwd 不可读：{exc}") from exc
    if entries:
        raise SandboxError("cwd_missing", "替身 cwd 必须存在且为空目录")


def dispose_sandbox(layout: SandboxLayout) -> bool:
    """删替身目录（收尾第 ④ 步）。失败返回 False → 调用方记 `sandbox_cleanup_failed`
    警告级（不改写终态、不置 latch，§2.4.3 J14）。

    「目录已经不在」算成功：这一步要证明的是「替身不在了」，不是「我们删过它」。
    """
    if not os.path.exists(layout.root):
        return True
    try:
        shutil.rmtree(layout.root)
    except OSError:
        return not os.path.exists(layout.root)
    return True


# --------------------------------------------------------------------------
# 环境构造（§2.6.1 的四步）
# --------------------------------------------------------------------------


def _check_usable_value(key: str, value: object) -> str:
    if type(value) is not str:
        raise EnvContractError("invalid_env", f"{key} 的值必须是 str")
    if "\x00" in value:
        raise EnvContractError("invalid_env", f"{key} 的值含 NUL")
    return value


def _trusted_path_dirs(trusted_exe_dirs: Iterable[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for directory in trusted_exe_dirs:
        directory = _require_absolute(directory, "trusted_exe_dirs")
        if any(char in directory for char in (";", "\r", "\n", '"')):
            raise EnvContractError("invalid_env", f"可信 exe 目录含 PATH 分隔符/引号：{directory!r}")
        if directory not in seen:
            seen.append(directory)
    return tuple(seen)


def build_environment(
    layout: SandboxLayout,
    *,
    system_root: str,
    trusted_exe_dirs: Sequence[str] = (),
    declared: Mapping[str, str] | Sequence[tuple[str, str]] = (),
) -> Mapping[str, str]:
    """§2.6.1：空环境 → 禁止集合 → 平台必需项 → 配方声明项。

    `declared` 是配方声明的项（首版产品配方一条都不声明，机制由测试专用配方验证）。
    声明命中禁止集合或平台保留名 → `EnvContractError`；与已有键仅大小写不同 → 同样冲突。
    """
    system_root = _require_absolute(system_root, "system_root").rstrip("\\/")
    if not system_root:
        raise EnvContractError("invalid_env", "system_root 不能是盘符根")
    system32 = os.path.join(system_root, "System32")
    path_parts = [system32, system_root, os.path.join(system32, "Wbem")]
    path_parts.extend(_trusted_path_dirs(trusted_exe_dirs))

    baseline: tuple[tuple[str, str], ...] = (
        ("SystemRoot", system_root),
        ("SystemDrive", os.path.splitdrive(system_root)[0]),
        ("windir", system_root),
        ("COMSPEC", os.path.join(system32, "cmd.exe")),
        ("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        # 不含用户任何路径、不含工作区（§2.6.2）；空段会退化成 cwd，故不做尾随分隔符。
        ("PATH", ";".join(part for part in path_parts if part)),
        ("TEMP", layout.temp),
        ("TMP", layout.temp),
        ("HOME", layout.home),
        ("USERPROFILE", layout.home),
        ("APPDATA", layout.appdata),
        ("LOCALAPPDATA", layout.localappdata),
        ("XDG_CONFIG_HOME", layout.xdg_config),
        ("XDG_CACHE_HOME", layout.xdg_cache),
        ("XDG_DATA_HOME", layout.xdg_data),
        ("GIT_CONFIG_GLOBAL", layout.gitconfig_global),
        ("GIT_CONFIG_SYSTEM", layout.gitconfig_system),
        ("GIT_TERMINAL_PROMPT", "0"),
        ("UV_NO_CONFIG", "1"),
        ("PYTHONIOENCODING", "utf-8"),
        # 故意**不设** PYTHONNOUSERSITE / USERNAME / USERDOMAIN / COMPUTERNAME（§2.6.2）：
        # user site 这个隐式入口必须留着，干净来自「APPDATA 指向空替身」，不是把门拆了。
    )

    env: dict[str, str] = {}
    for key, value in baseline:
        upper = key.upper()
        if upper in env:  # 防御：平台必需项自身大小写冲突
            raise EnvContractError("env_conflict", f"平台必需项键冲突：{upper}")
        if is_forbidden_name(key):
            raise EnvContractError("env_forbidden", f"平台必需项落在禁止集合里：{key}")
        env[upper] = _check_usable_value(key, value)

    items: Iterable[tuple[str, str]] = (
        tuple(declared.items()) if isinstance(declared, Mapping) else tuple(declared)
    )
    for key, value in items:
        if type(key) is not str or not key:
            raise EnvContractError("invalid_env", f"配方声明的环境键非法：{key!r}")
        if "=" in key or "\x00" in key:
            raise EnvContractError("invalid_env", f"配方声明的环境键含 '=' 或 NUL：{key!r}")
        if is_forbidden_name(key):
            raise EnvContractError("env_forbidden", f"配方不得声明禁止项：{key}")
        if is_reserved_name(key):
            raise EnvContractError("env_reserved", f"配方不得声明平台保留名：{key}")
        upper = key.upper()
        if upper in env:
            # 大小写不敏感去重（§2.6.1 末条）：仅大小写不同也算冲突声明。
            raise EnvContractError("env_conflict", f"环境键仅大小写不同，属冲突声明：{upper}")
        env[upper] = _check_usable_value(key, value)

    return MappingProxyType(env)


def environment_block(env: Mapping[str, str]) -> str:
    """`CreateProcessW` 的环境块（UTF-16，`K=V\\0` 串接，末尾再一个 `\\0`）。

    按大写键排序：Windows 期望块内有序，排序也让「同一份映射」必然产出逐字节相同的块。
    """
    if not env:
        raise EnvContractError("invalid_env", "环境块不得为空")
    parts: list[str] = []
    seen: set[str] = set()
    for key in sorted(env, key=lambda item: item.upper()):
        upper = key.upper()
        if upper in seen:
            raise EnvContractError("env_conflict", f"环境键仅大小写不同，属冲突声明：{upper}")
        seen.add(upper)
        value = _check_usable_value(key, env[key])
        if "=" in key:
            raise EnvContractError("invalid_env", f"环境键含 '='：{key!r}")
        parts.append(f"{key}={value}\x00")
    block = "".join(parts) + "\x00"
    if len(block) > ENV_BLOCK_MAX_CHARS:
        raise EnvContractError(
            "env_too_large", f"环境块 {len(block)} 字符超过 {ENV_BLOCK_MAX_CHARS} 上限",
        )
    return block
