# -*- coding: utf-8 -*-
"""受控执行 v2：可信可执行文件解析与身份（SPEC §2.1「exe 解析 / exe 身份 / 支持布局」）。

三条硬约束，逐条落在代码结构上：

1. **绝不查 PATH、绝不在工作区内查找**（§1.1）。每个 `exe_ref` 只有一张**固定候选
   顺序**的表（`_CANDIDATES`），解析函数只按那张表走，没有 `shutil.which` 的位置。
2. **身份四元组每次执行都重查**（§2.1）。启用执行功能时解析一次并算全文 SHA-256，
   之后每次 `require()` 都用 `identity.file_quad` 重读四元组；**任何一项变化即
   `exe_changed` 并阻断**——不自动重算、不自动信任更新后的文件，只有用户重新启用
   执行功能才重建基线。
3. **布局不支持就拒绝执行**（§2.1 的「支持的运行时布局与信任前提」）。Python 只认
   官方 python.org 标准安装布局（`python.exe` + 同目录 `python3*.dll` + `Lib/os.py`
   三者同时存在），Node 只认官方 MSI 布局（同目录有 `node_modules` 或 ICU DLL）。
   其它发行版（Store/嵌入式/MSYS/Conda）不承诺行为，直接 `layout_unsupported`。

`python3X.dll` / `vcruntime140.dll` / `DLLs/*.pyd` 的完整性是**信任前提**，不做逐个
摘要，也不得宣称被校验（§0.11）——所以这里只对 exe 自身算摘要。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .identity import FileIdentity, IdentityError, content_digest, file_quad

__all__ = [
    "EXE_GIT",
    "EXE_NODE",
    "EXE_PYTHON",
    "EXE_UV",
    "EXE_REFS",
    "ExeError",
    "ExeRegistry",
    "ResolvedExe",
]

EXE_PYTHON = "python"
EXE_NODE = "node"
EXE_UV = "uv"
EXE_GIT = "git"
EXE_REFS: tuple[str, ...] = (EXE_PYTHON, EXE_NODE, EXE_UV, EXE_GIT)

#: 解析失败 / 身份变化 / 布局不支持的原因码（§2.7.4 的 `recipe_unavailable` 家族）。
_UNAVAILABLE_CODES = frozenset({"recipe_not_found", "layout_unsupported", "exe_changed"})


class ExeError(RuntimeError):
    """配方不可用（§2.7.4 的 `recipe_unavailable` 族）。`code` 直接进拒绝路径。"""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in _UNAVAILABLE_CODES:
            raise ValueError(f"未知的配方不可用码：{code}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ResolvedExe:
    """一条基线：可信绝对路径 + 启用时的身份快照 + 全文摘要（§2.1）。"""

    exe_ref: str
    path: str
    quad: FileIdentity
    digest: str

    @property
    def directory(self) -> str:
        return os.path.dirname(self.path)

    def as_pairs(self) -> tuple[tuple[str, object], ...]:
        return ((f"{self.exe_ref}.digest", self.digest),) + tuple(
            (f"{self.exe_ref}.{key}", value) for key, value in self.quad.as_pairs()
        )


def _env_path(name: str) -> str:
    """读一个目录类环境变量（只用于**解析候选路径**，不进子进程环境）。"""
    return str(os.environ.get(name) or "")


def _registry_python_dirs() -> list[str]:
    """`HKLM\\SOFTWARE\\Python\\PythonCore\\*\\InstallPath`（64/32 视图各一次，取最高版本）。"""
    directories: list[str] = []
    try:
        import winreg
    except ImportError:  # 非 Windows：注册表不存在，直接走下一档候选
        return directories
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Python\PythonCore", 0,
                winreg.KEY_READ | view,
            ) as core:
                versions = []
                index = 0
                while True:
                    try:
                        versions.append(winreg.EnumKey(core, index))
                    except OSError:
                        break
                    index += 1
        except OSError:
            continue
        for version in sorted(versions, reverse=True):
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Python\PythonCore\{version}\InstallPath",
                    0, winreg.KEY_READ | view,
                ) as install:
                    value, _kind = winreg.QueryValueEx(install, "")
            except OSError:
                continue
            if value:
                directories.append(str(value))
    return directories


def _registry_node_dirs() -> list[str]:
    try:
        import winreg
    except ImportError:
        return []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Node.js", 0, winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, "InstallPath")
    except OSError:
        return []
    return [str(value)] if value else []


def _glob_python_dirs() -> list[str]:
    """`%ProgramFiles%\\Python3*` 与 `%LOCALAPPDATA%\\Programs\\Python\\Python3*`（名字倒序）。

    **申报偏离（对 §2.1 的固定候选顺序做了一处扩充）**：§2.1 只列了
    `%ProgramFiles%\\Python3*`。但 python.org 安装器在**非管理员**（默认）安装时把解释器
    装到 `%LOCALAPPDATA%\\Programs\\Python\\Python3XX`，本机（Windows 11 + 3.13 用户安装）
    的机器级 `HKLM\\...\\PythonCore\\*\\InstallPath` 只有一个指向已删除目录的残留项，
    严格按原表会得到 `recipe_not_found`——三条 python 配方在最常见的非管理员布局上
    直接不可用。这里把它作为**最后一档**候选：身份四元组、全文摘要、支持布局三项检查
    一条不少，威胁模型不变（§2.1 已经接受用户可写目录里的 exe：uv 就在 `%USERPROFILE%`）。
    """
    roots = [
        _env_path("ProgramFiles"),
        os.path.join(_env_path("LOCALAPPDATA"), "Programs", "Python") if _env_path("LOCALAPPDATA") else "",
    ]
    directories: list[str] = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            names = [
                name for name in os.listdir(root)
                if name.lower().startswith("python3") and os.path.isdir(os.path.join(root, name))
            ]
        except OSError:
            continue
        directories.extend(os.path.join(root, name) for name in sorted(names, reverse=True))
    return directories


def _first_file(candidates) -> str | None:
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return os.path.realpath(candidate)
    return None


def resolve_python(*, app_dir: str | None = None) -> str | None:
    """§2.1 的固定候选顺序（自带 runtime → 机器级注册表 → `%ProgramFiles%\\Python3*`）。"""
    candidates = []
    if app_dir:
        candidates.append(os.path.join(app_dir, "runtime", "python.exe"))
    candidates.extend(os.path.join(directory, "python.exe") for directory in _registry_python_dirs())
    candidates.extend(os.path.join(directory, "python.exe") for directory in _glob_python_dirs())
    return _first_file(candidates)


def resolve_node() -> str | None:
    candidates = [os.path.join(_env_path("ProgramFiles"), "nodejs", "node.exe")]
    candidates.extend(os.path.join(directory, "node.exe") for directory in _registry_node_dirs())
    return _first_file(candidates)


def resolve_uv() -> str | None:
    home = _env_path("USERPROFILE") or os.path.expanduser("~")
    return _first_file([os.path.join(home, ".local", "bin", "uv.exe")])


def resolve_git() -> str | None:
    """只用**原生件**：`Git\\cmd\\git.exe` 是给 shell 用的包装，不入配方（§2.1）。"""
    program_files = _env_path("ProgramFiles")
    return _first_file([
        os.path.join(program_files, "Git", "bin", "git.exe"),
        os.path.join(program_files, "Git", "mingw64", "bin", "git.exe"),
    ])


_RESOLVERS = {
    EXE_PYTHON: resolve_python,
    EXE_NODE: resolve_node,
    EXE_UV: resolve_uv,
    EXE_GIT: resolve_git,
}


def _python_layout_ok(path: str) -> bool:
    directory = os.path.dirname(path)
    has_dll = any(
        name.lower().startswith("python3") and name.lower().endswith(".dll")
        for name in _listdir(directory)
    )
    return has_dll and os.path.isfile(os.path.join(directory, "Lib", "os.py"))


def _node_layout_ok(path: str) -> bool:
    directory = os.path.dirname(path)
    if os.path.isdir(os.path.join(directory, "node_modules")):
        return True
    return any(name.lower().startswith("icu") and name.lower().endswith(".dll") for name in _listdir(directory))


def _listdir(directory: str) -> tuple[str, ...]:
    try:
        return tuple(os.listdir(directory))
    except OSError:
        return ()


_LAYOUT_CHECKS = {EXE_PYTHON: _python_layout_ok, EXE_NODE: _node_layout_ok}


@dataclass
class ExeRegistry:
    """启用执行功能时建立的基线（§2.1：解析一次、摘要一次，之后每次执行重查四元组）。"""

    items: dict[str, ResolvedExe] = field(default_factory=dict)
    unavailable: dict[str, str] = field(default_factory=dict)

    # ---- 启用期 ----------------------------------------------------------

    @classmethod
    def build(cls, *, app_dir: str | None = None, exe_refs=EXE_REFS) -> "ExeRegistry":
        registry = cls()
        for exe_ref in exe_refs:
            resolver = _RESOLVERS.get(exe_ref)
            if resolver is None:
                registry.unavailable[exe_ref] = "recipe_not_found"
                continue
            try:
                path = resolver(app_dir=app_dir) if exe_ref == EXE_PYTHON else resolver()
            except (OSError, IdentityError):  # noqa: BLE001 - 解析失败一律「不可用」
                path = None
            if not path:
                registry.unavailable[exe_ref] = "recipe_not_found"
                continue
            check = _LAYOUT_CHECKS.get(exe_ref)
            if check is not None and not check(path):
                registry.unavailable[exe_ref] = "layout_unsupported"
                continue
            try:
                quad = file_quad(path)
                digest = content_digest(path)
            except (OSError, IdentityError):
                registry.unavailable[exe_ref] = "recipe_not_found"
                continue
            registry.items[exe_ref] = ResolvedExe(exe_ref=exe_ref, path=path, quad=quad, digest=digest)
        return registry

    # ---- 请求期 ----------------------------------------------------------

    def code_for(self, exe_ref: str) -> str | None:
        """该 `exe_ref` 不可用时的原因码（可用返回 None）。"""
        return self.unavailable.get(exe_ref)

    def require(self, exe_ref: str) -> ResolvedExe:
        """取基线并**重查四元组**；不一致 → `exe_changed`（不自动重算、不自动信任）。"""
        code = self.unavailable.get(exe_ref)
        if code is not None:
            raise ExeError(code, f"{exe_ref} 在启用时解析不可用")
        baseline = self.items.get(exe_ref)
        if baseline is None:
            raise ExeError("recipe_not_found", f"{exe_ref} 未在启用时解析")
        try:
            current = file_quad(baseline.path)
        except IdentityError as exc:
            raise ExeError("recipe_not_found", str(exc)) from exc
        except OSError as exc:
            raise ExeError("recipe_not_found", str(exc)) from exc
        if current != baseline.quad:
            raise ExeError("exe_changed", f"{exe_ref} 的四元组与启用时不一致：{baseline.path}")
        return baseline

    def trusted_dirs(self) -> tuple[str, ...]:
        """可信 exe 所在目录（构造 PATH 用，§2.6.2）。按 ref 顺序去重。"""
        seen: list[str] = []
        for exe_ref in EXE_REFS:
            item = self.items.get(exe_ref)
            if item is None:
                continue
            directory = item.directory
            if directory not in seen:
                seen.append(directory)
        return tuple(seen)

    def available(self) -> tuple[str, ...]:
        return tuple(exe_ref for exe_ref in EXE_REFS if exe_ref in self.items)
