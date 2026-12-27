"""把随包 DSH 插件安装到 ``~/.dsh``（仅用户显式点击时执行）。

只做三件事：拷插件、改 ``profiles/desktop/package.json`` 的 dependencies/bundles、
在 profile 的 ``node_modules`` 建目录联接。``cordis.patch.yml`` 由插件自己的
``dsh.bundle.patch`` 提供，不手改 profile 的 cordis 配置。

所有写操作先备份 ``package.json``；失败原因用稳定字符串返回，不抛到 UI 外。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

PLUGINS: tuple[tuple[str, str], ...] = (
    ("dsh-pet-bridge", "@dsh-pet/bridge"),
)
#: v2 起聊天通道合并进 bridge；升级时从 profile 摘掉旧包，目录保留不删。
LEGACY_PACKAGES: tuple[str, ...] = ("dsh-pet-channel",)
PLUGIN_NAMES = tuple(directory for directory, _package in PLUGINS)


@dataclass(frozen=True)
class InstallResult:
    ok: bool
    reason: str = ""
    profile: str = ""
    plugins: tuple[str, ...] = ()
    backup: str = ""


def plugin_root() -> Path | None:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", ".")) / "petcore" / "integrations"
    else:
        base = Path(__file__).resolve().parents[1] / "integrations"
    return base if base.is_dir() else None


def profile_dir(home: Path | None = None) -> Path:
    root = Path(home) if home is not None else Path.home()
    return root / ".dsh" / "profiles" / "desktop"


def status(home: Path | None = None) -> dict:
    profile = profile_dir(home)
    package = profile / "package.json"
    result = {
        "profile": str(profile),
        "profile_exists": package.is_file(),
        "installed": False,
        "bundles": [],
        "plugins": [],
    }
    if not package.is_file():
        return result
    try:
        doc = json.loads(package.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if not isinstance(doc, dict):
        return result
    bundles = (doc.get("dsh") or {}).get("profile", {}).get("bundles")
    if isinstance(bundles, list):
        result["bundles"] = [str(item) for item in bundles]
    deps = doc.get("dependencies")
    if isinstance(deps, dict):
        result["plugins"] = [
            package for _directory, package in PLUGINS if package in deps
        ]
    result["installed"] = all(
        package in result["bundles"] for _directory, package in PLUGINS
    )
    return result


def _write_package(path: Path, doc: dict) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(temp, path)


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    predicate = getattr(path, "is_junction", None)
    try:
        if predicate is not None:
            return predicate()
        # Python 3.11 没有 Path.is_junction。只认挂载点标签，不能把
        # 普通目录或任意重解析点当作可摘除的目录链接。
        return (os.name == "nt"
                and path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT)
    except OSError:
        return False


def _remove_link(path: Path) -> None:
    """只摘重解析点；真实目录一律不递归删除（那是用户/其它插件的东西）。"""
    if path.is_symlink():
        path.unlink()
    elif _is_link(path):
        os.rmdir(path)


def _link_plugin(link: Path, target: Path, runner) -> bool:
    # 升级路径：v1 装好的 node_modules 链接可能指向另一个构建目录（旧程序
    # 目录/旧仓库），只在链接已存在时早退会把新版插件永远挡在门外。
    if link.exists() or _is_link(link):
        if _is_link(link):
            try:
                if Path(link).resolve() == Path(target).resolve():
                    return True
            except OSError:
                return True
            try:
                _remove_link(link)
            except OSError:
                return True
        else:
            # pnpm 复制出来的真实目录：保守不动。
            return True
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        try:
            completed = runner(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if int(getattr(completed, "returncode", 1) or 0) == 0:
                return True
        except Exception:  # noqa: BLE001 - 退回 symlink
            pass
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return True
    except OSError:
        return False


_PATCH_NAME_RE = re.compile(
    r"^\s*name:\s*(?P<quote>['\"]?)(?P<name>[^'\"\s#]+)(?P=quote)\s*(?:#.*)?$"
)


def _declares_any(line: str, names: set[str]) -> bool:
    match = _PATCH_NAME_RE.match(line)
    return bool(match and match.group("name") in names)


def _prune_insert(block: list[str], names: set[str]) -> tuple[list[str], bool]:
    """只摘 ``insert:`` 列表里声明了旧包名的那几项，其它项与注释原样保留。"""
    starts = [
        index
        for index, line in enumerate(block)
        if index > 0 and line[:1] in " \t" and line.lstrip().startswith("- ")
    ]
    if not starts:
        return block, False
    indent = min(len(block[index]) - len(block[index].lstrip()) for index in starts)
    heads = [
        index
        for index in starts
        if len(block[index]) - len(block[index].lstrip()) == indent
    ]
    header = block[: heads[0]]
    items = [
        block[start : heads[n + 1] if n + 1 < len(heads) else len(block)]
        for n, start in enumerate(heads)
    ]
    kept = [
        item for item in items if not any(_declares_any(line, names) for line in item)
    ]
    if len(kept) == len(items):
        return block, False
    if not kept:
        return [], True
    return header + [line for item in kept for line in item], True


def _strip_legacy_patch_entries(path: Path, names: tuple[str, ...]) -> bool:
    """从 profile 的 ``cordis.patch.yml`` 摘除旧包的 loader 条目。

    v1 的聊天通道曾以显式 ``insert`` 条目写进用户 patch；只从
    bundles/dependencies 摘掉包，DSH 仍会按这条 insert 去加载旧目录，
    旧通道和新 bridge 会抢同一个端口。这里只删声明了旧包名的列表项，
    其余字节（含注释与缩进）原样保留。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    lines = text.splitlines(keepends=True)
    legacy = set(names)
    out: list[str] = []
    changed = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.startswith("- "):
            out.append(line)
            index += 1
            continue
        end = index + 1
        while end < len(lines) and not lines[end].startswith("- "):
            end += 1
        block = lines[index:end]
        if block[0].startswith("- insert:"):
            pruned, touched = _prune_insert(block, legacy)
            out.extend(pruned)
            changed = changed or touched
        elif any(_declares_any(item, legacy) for item in block):
            changed = True
        else:
            out.extend(block)
        index = end
    if not changed:
        return False
    try:
        path.write_text("".join(out), encoding="utf-8")
    except OSError:
        return False
    return True


def _migrate_legacy(profile: Path, stamp: int) -> None:
    """把 v1 残留（patch 插入条目 + node_modules 旧链接）摘干净；尽力而为。"""
    patch = profile / "cordis.patch.yml"
    try:
        text = patch.read_text(encoding="utf-8")
    except OSError:
        text = ""
    legacy = set(LEGACY_PACKAGES)
    if text and any(_declares_any(line, legacy) for line in text.splitlines()):
        try:
            shutil.copy2(
                patch, patch.with_name(f"cordis.patch.yml.dsh-pet-backup-{stamp}")
            )
        except OSError:
            pass
        _strip_legacy_patch_entries(patch, LEGACY_PACKAGES)
    node_modules = profile / "node_modules"
    for legacy_name in LEGACY_PACKAGES:
        link = node_modules / legacy_name
        if not _is_link(link):
            continue
        try:
            _remove_link(link)
        except OSError:
            pass


def install(
    home: Path | None = None,
    *,
    plugin_root_dir: Path | None = None,
    runner=None,
) -> InstallResult:
    root = plugin_root_dir or plugin_root()
    if root is None:
        return InstallResult(False, "plugins_missing")
    profile = profile_dir(home)
    package = profile / "package.json"
    if not package.is_file():
        return InstallResult(False, "no_profile", str(profile))
    try:
        doc = json.loads(package.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return InstallResult(False, "bad_profile", str(profile))
    if not isinstance(doc, dict):
        return InstallResult(False, "bad_profile", str(profile))
    local_root = (Path(home) if home is not None else Path.home()) / ".dsh" / "local-plugins"
    try:
        local_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return InstallResult(False, "write_failed", str(profile))
    copied: list[str] = []
    for directory, _package in PLUGINS:
        source = root / directory
        if not source.is_dir():
            return InstallResult(False, f"missing_{directory}", str(profile))
        target = local_root / directory
        try:
            shutil.copytree(
                source,
                target,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.pyc"),
            )
        except OSError:
            return InstallResult(False, f"copy_{directory}", str(profile))
        copied.append(directory)
    backup = package.with_name(f"package.json.dsh-pet-backup-{int(time.time())}")
    try:
        shutil.copy2(package, backup)
    except OSError:
        return InstallResult(False, "backup_failed", str(profile))
    dependencies = doc.get("dependencies")
    if not isinstance(dependencies, dict):
        dependencies = {}
        doc["dependencies"] = dependencies
    bundles = ((doc.get("dsh") or {}).get("profile") or {}).get("bundles")
    if not isinstance(bundles, list):
        dsh = doc.setdefault("dsh", {})
        profile_doc = dsh.setdefault("profile", {})
        bundles = []
        profile_doc["bundles"] = bundles
    for directory, package_name in PLUGINS:
        target = local_root / directory
        dependencies[package_name] = f"file:{target.as_posix()}"
        if package_name not in bundles:
            bundles.append(package_name)
    # v2 迁移：旧聊天通道包已合并进 bridge，从 profile 摘掉（旧目录保留）。
    for legacy in LEGACY_PACKAGES:
        dependencies.pop(legacy, None)
        while legacy in bundles:
            bundles.remove(legacy)
    try:
        _write_package(package, doc)
    except OSError:
        return InstallResult(False, "write_failed", str(profile))
    linked: list[str] = []
    run = runner or subprocess.run
    for directory, package_name in PLUGINS:
        if _link_plugin(
            profile / "node_modules" / package_name, local_root / directory, run
        ):
            linked.append(directory)
    if len(linked) != len(PLUGINS):
        # 目录联接失败时把 profile 恢复到安装前；否则 DSH 下次启动会找
        # 一个 node_modules 里并不存在的包。本地插件目录保留（可手动清理）。
        try:
            shutil.copy2(backup, package)
        except OSError:
            pass
        return InstallResult(
            False, "link_failed", str(profile), tuple(copied), str(backup)
        )
    _migrate_legacy(profile, int(time.time()))
    return InstallResult(True, "", str(profile), tuple(copied), str(backup))
