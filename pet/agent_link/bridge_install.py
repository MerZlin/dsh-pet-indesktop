# -*- coding: utf-8 -*-
"""DSH 桥接插件的离线安装链：本地复制 + 校验，用户侧不需要 node / pnpm / registry。

为什么存在
==========
桥插件本身零运行时依赖（``integrations/dsh-pet-bridge``，只 import ``node:`` 内置
模块），它随桌宠一起打包。旧安装链却跑 ``pnpm add <目录>``（pnpm 缺失时还会
``npm install -g pnpm``）——普通用户为此被迫自备 Node、连 registry，离线机器上
直接失败。而 dsh 的加载契约根本不需要这一整套下载链（``@deepseek-ai/dsh-app-boot``
的 ``resolveBundleDir``）：profile 的 ``dsh.profile.bundles`` 里列了包名，加载器就以
``<profile>/package.json`` 为锚点按 Node 的 node_modules 查找顺序读
``<profile>/node_modules/<包名>/package.json``，再按它的 ``dsh.bundle.patch``
挂补丁层。没有 lockfile 要求，也没有 pnpm 要求。所以安装只有三步：

1. 把随包的插件目录复制到 ``<profile>/node_modules/@dsh-pet/bridge``；
2. 在 profile 清单里登记依赖条目（来源）与 bundles 层（加载入口）；
3. 装前装后各校验一遍（结构 + 摘要），保证「装进去的就是随包的那一份」。

为什么是复制而不是链接
======================
Windows 上建符号链接要管理员或开发者模式，junction 只能靠 ``cmd /c mklink /J``
（又回到空格/中文路径的引号地狱）。插件只有几个小文件，复制没有权限门槛、不起
子进程，原子替换的语义和链接一样清楚。profile 清单里仍写 ``link:<随包目录>``
作为来源（与旧 pnpm 安装产物逐字一致），升级/换构建目录后由启动自检按**内容
摘要**判断并刷新副本；旧 pnpm 装出来的 junction/符号链接本身也算「需要迁移」——
它指向 profile 之外，且可能被 Windows 判成不受信任的装入点（见
``_detach_link``），自检会把它们换成本地副本。

崩溃安全的边界
==============
真正的「半安装」只有两种：暂存目录 ``.dsh-pet-bridge-stage-*`` 还在，或旧副本
已被挪走（``.dsh-pet-bridge-old-*``）而新副本还没就位。前一种在下次安装时清掉；
后一种在下次安装时先认领回来（有旧副本总比什么都没有好），再照常替换。
正式目录本身只会出现「旧的完整副本」或「新的完整副本」——两次 rename 之间没有
第三种状态，替换失败会回滚。

并发边界（按 profile 的跨进程事务锁）
====================================
上面那套「暂存/旧副本都靠名字认」的清扫有个前提：**同一时刻只有一个写者**。
暂存与旧副本都是随机名，谁也认不出哪个是别人**在途**的——两个安装重叠时，
先跑 sweep 的那个会把对方正在复制的暂存目录当崩溃残留删掉，对方随即
``os.replace`` 失败；反过来，另一个 sweep 看到「trash 在、正式目录不在」这个
替换窗口，会把对方正要换掉的旧副本认领回正式目录。

所以安装/自检刷新/卸载的**整段**（sweep → 复制 → 校验 → 替换 → 清单读改写，
或 清单读改写 → 删除）都在同一把 ``<profile>/.config-write.lock`` 上跑——复用
``pet/config_write_lock.py`` 的目录写锁（跨进程、同线程可重入、抢不到就有界失败，
绝不降级成无锁写入）。锁文件是 0 字节的状态载体，dsh 侧不读它。

顺序仍是契约：**装 = 先副本后清单，卸 = 先清单后副本**。锁保证这两步之间不会
插进另一个写者，顺序保证中途失败最坏只留下一个没人引用的目录。
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .. import config_write_lock as cwl

log = logging.getLogger("dsh-pet-standalone")

#: 插件包名：dsh 的 ``dsh.profile.bundles`` 与 profile 依赖条目都写这一个字符串。
PLUGIN_NAME = "@dsh-pet/bridge"
PLUGIN_SCOPE, PLUGIN_BASENAME = PLUGIN_NAME.split("/", 1)

#: 构建期生成的摘要清单（源码树不带；见 ``scripts/fix_bridge_bundle.py``）。
DIGEST_FILE = "bundle-digests.json"

#: 复制清单的最小构成（``package.json`` 的 ``files`` 与 patch 目标会再追加进来）。
REQUIRED_FILES = ("package.json", "index.js")

#: 暂存/旧副本前缀：崩溃遗留物靠名字识别与清理。
STAGE_PREFIX = ".dsh-pet-bridge-stage-"
TRASH_PREFIX = ".dsh-pet-bridge-old-"

#: 声明运行时依赖就不叫「零依赖随包」了——离线安装装不了它们。
_DEP_FIELDS = ("dependencies", "peerDependencies", "optionalDependencies")

#: Windows 上的替换常被占用（杀毒扫描 / 别的进程正在读）打断，退避重试几次。
_RETRY_ATTEMPTS = 3
_RETRY_DELAY_SECONDS = 0.12

#: 等 profile 锁的上限（秒）。安装/刷新/卸载都是短事务（几个小文件），5 s 足够
#: 骑过对方一次临界区；抢不到就是**失败**，绝不无锁硬干。
LOCK_TIMEOUT_S = cwl.DEFAULT_TIMEOUT_S

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")

#: Windows「不受信任的装入点」：``ERROR_UNTRUSTED_MOUNT_POINT``（448）与相邻的
#: ``ERROR_CANT_ACCESS_FILE``/``ERROR_CANT_RESOLVE_FILENAME``——都表示「途经这个
#: 重解析点的操作被系统拒绝」。真机事故（2026-11-02）就是旧 pnpm 的 junction 上
#: 报 448，三个 profile 的自检全红、dsh 起不来。
_UNTRUSTED_MOUNT_WINERRORS = frozenset({448, 4390, 1921})


def locked_profile(profile_dir: Path | str, *, timeout: float | None = None):
    """持有某个 dsh profile 的**跨进程**写锁（``<profile>/.config-write.lock``）。

    一次安装/卸载同时改 ``<profile>/node_modules/@dsh-pet/**`` 与
    ``<profile>/package.json``，两者必须落在同一个串行点里（见模块 docstring
    「并发边界」）。锁实现与配置目录写锁是同一份（``pet/config_write_lock.py``）：
    同线程可重入（所以内层函数与调用方各自加锁不会自锁），跨线程/跨进程互斥，
    抢不到抛 :class:`pet.config_write_lock.WriteLockTimeout`，绝不降级成无锁写入。

    ``timeout`` 缺省取模块常量 :data:`LOCK_TIMEOUT_S`（调用时才读，测试可改）。
    """
    return cwl.config_write_lock(
        Path(profile_dir),
        timeout=LOCK_TIMEOUT_S if timeout is None else timeout,
    )


def lock_busy_reason(where: Path | str) -> str:
    """抢不到 profile 锁时给用户的一句话（与「没有写入权限」必须能区分开）。"""
    return (
        f"另一个进程正在改这个 dsh profile（{where}）："
        "安装/卸载/启动自检正在进行，稍后重试即可；"
        "本次没有改动 profile 里的任何文件"
    )


def lock_error_reason(exc: Exception, where: Path | str) -> str:
    """把任何一种「锁不上」翻成人话：抢不到与锁本身坏掉要分开说。"""
    if isinstance(exc, cwl.WriteLockTimeout):
        return lock_busy_reason(where)
    return (
        f"无法在这个 dsh profile 上加锁（{where}）：{exc}；"
        "本次没有改动 profile 里的任何文件"
    )


@dataclass(frozen=True)
class BundleVerdict:
    """一次完整性校验的结论；``problems`` 直接进用户可见文案。"""

    ok: bool
    problems: tuple[str, ...] = ()
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class InstallResult:
    """一次安装/刷新的结论。

    ``status``：``installed``（首次装入）/ ``refreshed``（换掉旧副本）/
    ``unchanged``（已经是当前副本，一个字节都没动）/ ``failed``（``reason`` 是人话）。
    """

    status: str
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status != "failed"


# --------------------------------------------------------------------- 定位
def locate_bundle() -> Path | None:
    """随包桥插件目录：打包版在 ``sys._MEIPASS``，源码运行在仓库 ``integrations/``。"""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "integrations" / "dsh-pet-bridge")
    candidates.append(
        Path(__file__).resolve().parent.parent.parent / "integrations" / "dsh-pet-bridge"
    )
    for candidate in candidates:
        if (candidate / "package.json").is_file():
            return candidate
    return None


def plugin_dir(profile_dir: Path) -> Path:
    """profile 里的插件安装位置（dsh 的 node 解析要能找到的那个目录）。"""
    return Path(profile_dir) / "node_modules" / PLUGIN_SCOPE / PLUGIN_BASENAME


# --------------------------------------------------------------------- 校验
def read_manifest(bundle_dir: Path) -> dict | None:
    try:
        data = json.loads((Path(bundle_dir) / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _normalized_rel(name: str | None) -> str | None:
    """把清单里声明的相对路径规范化；越界/绝对路径一律返回 None。"""
    raw = str(name or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or _DRIVE_PREFIX.match(raw):
        return None
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _declared_patch(manifest: dict) -> tuple[str | None, str]:
    """返回 (规范化的 patch 相对路径 或 None, 原始声明)。"""
    dsh = manifest.get("dsh")
    bundle = dsh.get("bundle") if isinstance(dsh, dict) else None
    raw = bundle.get("patch") if isinstance(bundle, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None, ""
    return _normalized_rel(raw), raw.strip()


def manifest_files(bundle_dir: Path) -> tuple[str, ...]:
    """这套插件由哪些文件构成（复制与摘要共用同一份清单）。"""
    bundle_dir = Path(bundle_dir)
    names: list[str] = list(REQUIRED_FILES)
    manifest = read_manifest(bundle_dir)
    if manifest is not None:
        declared = manifest.get("files")
        if isinstance(declared, list) and declared:
            for item in declared:
                normalized = _normalized_rel(item)
                if normalized:
                    names.append(normalized)
        patch, _raw = _declared_patch(manifest)
        if patch:
            names.append(patch)
    ordered: list[str] = []
    for name in names:
        if name not in ordered:
            ordered.append(name)
    return tuple(ordered)


def file_digests(bundle_dir: Path, names: tuple[str, ...] | None = None) -> dict[str, str]:
    """逐文件 sha256；读不到的文件不出现在结果里（由校验器报「缺失」）。"""
    bundle_dir = Path(bundle_dir)
    targets = tuple(names) if names is not None else manifest_files(bundle_dir)
    digests: dict[str, str] = {}
    for name in targets:
        digest = hashlib.sha256()
        try:
            with (bundle_dir / name).open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
        except OSError:
            continue
        digests[name] = digest.hexdigest()
    return digests


def _read_digest_manifest(path: Path) -> dict[str, str] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pairs = {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    return pairs or None


def _digest_problems(bundle_dir: Path, files: tuple[str, ...]) -> list[str]:
    digest_path = Path(bundle_dir) / DIGEST_FILE
    if not digest_path.is_file():
        return []
    recorded = _read_digest_manifest(digest_path)
    if recorded is None:
        return [f"{DIGEST_FILE} 不可用（构建产物损坏）"]
    problems: list[str] = []
    actual = file_digests(bundle_dir, tuple(recorded))
    for name, expected in sorted(recorded.items()):
        got = actual.get(name)
        if got is None:
            problems.append(f"摘要清单里的文件缺失：{name}")
        elif got != expected:
            problems.append(f"文件与构建时的摘要不符：{name}（被改动或复制不完整）")
    uncovered = [name for name in files if name not in recorded]
    if uncovered:
        problems.append("摘要清单未覆盖：" + "、".join(uncovered))
    return problems


def verify_bundle(bundle_dir: Path) -> BundleVerdict:
    """校验插件目录是否「可离线装入」：结构齐全、零运行时依赖、摘要一致。"""
    bundle_dir = Path(bundle_dir)
    if not bundle_dir.is_dir():
        return BundleVerdict(False, (f"插件目录不存在：{bundle_dir}",))
    manifest = read_manifest(bundle_dir)
    if manifest is None:
        return BundleVerdict(False, ("package.json 缺失或不是合法 JSON",))
    problems: list[str] = []
    if manifest.get("name") != PLUGIN_NAME:
        problems.append(f"package.json 里的 name 不是 {PLUGIN_NAME}")
    version = manifest.get("version")
    if not isinstance(version, str) or not version.strip():
        problems.append("package.json 没有可用的 version")
    for field in _DEP_FIELDS:
        declared = manifest.get(field)
        if isinstance(declared, dict) and declared:
            problems.append(
                f"声明了运行时依赖（{field}）：" + "、".join(sorted(declared))
            )
    patch, raw_patch = _declared_patch(manifest)
    if not raw_patch:
        problems.append("未声明 dsh.bundle.patch（dsh 不会把它当 bundle 加载）")
    elif patch is None:
        problems.append(f"dsh.bundle.patch 越出插件目录：{raw_patch}")
    files = manifest_files(bundle_dir)
    for name in files:
        path = bundle_dir / name
        try:
            size = path.stat().st_size
        except OSError:
            problems.append(f"缺少文件：{name}")
            continue
        if not path.is_file() or size == 0:
            problems.append(f"缺少文件（或内容为空）：{name}")
    problems.extend(_digest_problems(bundle_dir, files))
    return BundleVerdict(not problems, tuple(problems), files)


# ------------------------------------------------------------------ 落盘状态
def _lstat(path: Path):
    try:
        return os.lstat(path)
    except OSError:
        return None


def _exists(path: Path) -> bool:
    return _lstat(path) is not None


def _is_link(path: Path) -> bool:
    """符号链接与 Windows junction 都算链接（后者不是 ``S_ISLNK``）。"""
    info = _lstat(path)
    if info is None:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def inspect_install(profile_dir: Path, bundle_dir: Path) -> str:
    """装好的东西现在是什么状态：absent / current / outdated / linked / stale / broken。

    ``linked`` 是**旧安装留下的链接**（pnpm 时代的 junction 或符号链接）：内容也许
    正是当前随包的那一份，但「装的是副本」这条契约不成立——链接指向 profile 之外的
    程序目录，桌宠改名/卸载/换构建目录后 profile 里的 ``dsh.profile.bundles`` 立刻
    指向解析不到的包（2026-09 事故同型），而 2026-11-02 的事故更直接：那样的链接被
    Windows 判成「不受信任的装入点」，dsh 连读都读不进去（WinError 448）。所以链接
    一律算**需要迁移**，哪怕 ``resolve()`` 与随包目录相等。

    链接的判据只看 ``lstat``（重解析点），不 ``resolve()``、不遍历目标——一个不可信
    的装入点连遍历都会失败，靠遍历得出的结论既不可靠也不必要。
    """
    target = plugin_dir(profile_dir)
    bundle_dir = Path(bundle_dir)
    info = _lstat(target)
    if info is None:
        return "absent"
    if _is_link(target):
        return "linked"
    if not target.is_dir():
        return "broken"
    if not verify_bundle(target).ok:
        return "broken"
    if file_digests(target) != file_digests(bundle_dir):
        return "outdated"
    return "current"


# ------------------------------------------------------------------ 人话文案
def human_os_error(action: str, exc: OSError, where: Path) -> str:
    """把 OS 异常翻成用户能照着做的一句话（不出现 traceback/异常类名）。"""
    code = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    if winerror in _UNTRUSTED_MOUNT_WINERRORS:
        # Windows 把某些重解析点（旧 pnpm 装的 junction / 卷不在可信列表里的装入点）
        # 判成不可信：途经它的创建与移动一律失败，原文「无法遍历该路径，因为它包含
        # 不受信任的装入点」对用户等于没说。这里只讲事实与下一步。
        return (
            f"{action}失败：这个位置的旧版桥接链接被 Windows 判为「不受信任的装入点」"
            f"（{where}）。桌宠只摘链接本身，不会跟进去删它指向的目标；"
            "删掉那个 bridge 链接文件夹后重试，或在安全软件/组策略里放开该目录"
        )
    if winerror in (32, 33) or code in (errno.EBUSY, errno.EAGAIN):
        return (
            f"{action}失败：文件正被别的程序占着（{where}）。"
            "多半是杀毒软件在扫描同一批文件，或 DSH 正在读旧副本；稍后重试即可"
        )
    if code in (errno.EACCES, errno.EPERM) or isinstance(exc, PermissionError):
        return (
            f"{action}失败：没有写入权限（{where}）。"
            "请用有写权限的账户运行桌宠，或检查该目录及其上级目录的权限/只读属性；"
            "本次没有改动 profile 里已有的桥接插件"
        )
    if code == errno.EROFS:
        return f"{action}失败：目标所在磁盘是只读的（{where}）"
    if code == errno.ENOSPC:
        return f"{action}失败：磁盘空间不足（{where}）"
    if code == errno.ENOENT:
        return f"{action}失败：路径不存在（{where}）"
    detail = getattr(exc, "strerror", "") or str(exc) or "未知原因"
    return f"{action}失败（{where}）：{detail}"


def _transient(exc: OSError) -> bool:
    return (
        getattr(exc, "winerror", None) in (32, 33)
        or getattr(exc, "errno", None) in (errno.EACCES, errno.EBUSY, errno.EAGAIN)
    )


def _retry(action):
    """对「被占用/共享冲突」这类瞬时错误退避重试；其它错误立刻上抛。"""
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            return action()
        except OSError as exc:
            if attempt == _RETRY_ATTEMPTS - 1 or not _transient(exc):
                raise
            time.sleep(_RETRY_DELAY_SECONDS)
    return None  # pragma: no cover - 循环最后一轮要么返回要么上抛


def _rmtree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _unlink_link(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        # junction 是目录型重解析点：删它只能用 rmdir（不会递归进目标）
        os.rmdir(path)


def _discard(path: Path) -> None:
    """删掉一个安装产物：链接只摘重解析点，绝不递归进链接目标。

    为什么必须分开：``shutil.rmtree`` 在 Windows 上对 junction 的处理是**跟进去**
    （旧 pnpm 安装留下的就是 junction），真按目录删会把桌宠自己的
    ``_internal/integrations/dsh-pet-bridge`` 一起清空——那是程序文件，不是副本。
    """
    if _is_link(path):
        try:
            _unlink_link(path)
        except OSError:
            log.warning("摘除桥接插件链接失败: %s", path, exc_info=True)
        return
    _rmtree(path)


def _detach_link(path: Path) -> bool:
    """只摘掉链接本身（重解析点），绝不途经它指向的目标。返回是否已摘掉。

    为什么这条要单独存在：``os.replace(链接, trash)`` 虽然通常能挪走重解析点，但
    对**不受信任的装入点**（WinError 448）会被系统直接拒绝——那个 profile 于是永远
    停在旧链接上，自检每次都失败、dsh 也起不来。``RemoveDirectoryW``/``os.unlink``
    作用在重解析点自身，不进入目标，是唯一能在这种卷上完成的一步。
    """
    try:
        _unlink_link(path)
    except OSError:
        log.warning("摘除桥接插件旧链接失败: %s", path, exc_info=True)
        return False
    return not _exists(path)


def _copy_files(bundle_dir: Path, stage: Path, files: tuple[str, ...]) -> None:
    """把插件文件复制进暂存目录；不复制元数据（只读源文件的属性会拖累后续替换）。"""
    stage.mkdir(parents=True, exist_ok=False)
    for name in files:
        source = Path(bundle_dir) / name
        destination = stage / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    digest_path = Path(bundle_dir) / DIGEST_FILE
    if digest_path.is_file():
        shutil.copyfile(digest_path, stage / DIGEST_FILE)


def sweep(profile_dir: Path, *, timeout: float | None = None) -> list[str]:
    """清理上一次安装的崩溃遗留；返回被处理掉的目录名。

    **必须在 profile 锁内跑**：暂存与旧副本都是随机名，sweep 认不出「哪个是别人
    在途的」，只能靠「同一时刻只有一个写者」这个前提（``locked_profile``）。
    """
    with locked_profile(profile_dir, timeout=timeout):
        return _sweep_locked(profile_dir)


def _sweep_locked(profile_dir: Path) -> list[str]:
    scope = plugin_dir(profile_dir).parent
    if not scope.is_dir():
        return []
    handled: list[str] = []
    for stage in sorted(scope.glob(STAGE_PREFIX + "*")):
        _discard(stage)
        handled.append(stage.name)
    trashes = sorted(scope.glob(TRASH_PREFIX + "*"))
    target = scope / PLUGIN_BASENAME
    if trashes and not _exists(target):
        # 上一轮在「旧副本已挪走、新副本还没就位」之间崩了：先认领回来，
        # 至少让 profile 保持可用，随后照常替换。
        latest = trashes.pop()
        try:
            os.replace(latest, target)
            handled.append(latest.name)
            log.warning("桥接插件安装曾中断，已恢复上一份副本: %s", target)
        except OSError:
            log.warning("恢复中断的桥接插件副本失败: %s", latest, exc_info=True)
    for trash in trashes:
        _discard(trash)
        handled.append(trash.name)
    return handled


def install(profile_dir: Path, bundle_dir: Path, *,
            timeout: float | None = None) -> InstallResult:
    """把随包插件装进 profile（幂等：已是最新则一个字节都不动）。

    **整段在 profile 锁里**（sweep → 复制 → 校验 → 替换）：并发的另一个安装/卸载
    因此不会把我们在途的暂存目录当残留清掉，也不会在我们「旧副本已挪走」的窗口里
    抢先认领。抢不到锁返回 ``failed`` + 人话，什么都不动。
    """
    bundle_dir = Path(bundle_dir)
    verdict = verify_bundle(bundle_dir)
    if not verdict.ok:
        return InstallResult(
            "failed", "内置桥接插件不完整：" + "；".join(verdict.problems)
        )
    try:
        with locked_profile(profile_dir, timeout=timeout):
            return _install_locked(profile_dir, bundle_dir, verdict)
    except cwl.ConfigWriteError as exc:
        # 锁不上（被别人占着、或这台机器的锁原语不可用）＝失败，绝不无锁硬干。
        return InstallResult("failed", lock_error_reason(exc, profile_dir))


def _install_locked(profile_dir: Path, bundle_dir: Path,
                    verdict: BundleVerdict) -> InstallResult:
    try:
        _sweep_locked(profile_dir)
    except OSError:  # 清扫是卫生工作，失败不该挡住安装
        log.warning("清理桥接插件安装残留失败: %s", profile_dir, exc_info=True)
    state = inspect_install(profile_dir, bundle_dir)
    if state == "current":
        return InstallResult("unchanged", "")
    target = plugin_dir(profile_dir)
    scope = target.parent
    try:
        scope.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return InstallResult("failed", human_os_error("创建插件目录", exc, scope))
    stage = scope / f"{STAGE_PREFIX}{uuid.uuid4().hex[:12]}"
    try:
        _copy_files(bundle_dir, stage, verdict.files)
    except OSError as exc:
        _rmtree(stage)
        return InstallResult("failed", human_os_error("复制桥接插件", exc, profile_dir))
    staged = verify_bundle(stage)
    if not staged.ok:
        _rmtree(stage)
        return InstallResult(
            "failed", "复制后的桥接插件校验失败：" + "；".join(staged.problems)
        )
    trash: Path | None = None
    if _exists(target):
        trash = scope / f"{TRASH_PREFIX}{uuid.uuid4().hex[:12]}"
        try:
            _retry(lambda: os.replace(target, trash))
        except OSError as exc:
            # 旧 pnpm 装的链接可能被系统判成「不受信任的装入点」：连**移动它**都会
            # 失败（WinError 448）。这时只摘重解析点——不途经链接目标，也不搬走什么
            # ——然后照常把已校验的副本放到正式位置。宁可走一条没有回滚的窄路，也
            # 不能让那个 profile 永远停在坏链接上（自检每次都红、dsh 起不来）。
            if not (_is_link(target) and _detach_link(target)):
                _rmtree(stage)
                return InstallResult("failed", human_os_error("替换旧副本", exc, target))
            log.warning(
                "桥接插件旧链接无法移动（%s），已只摘链接本体后改为就地替换: %s",
                getattr(exc, "winerror", None) or exc, target,
            )
            trash = None
    try:
        _retry(lambda: os.replace(stage, target))
    except OSError as exc:
        if trash is not None:  # 回滚：宁可留着旧的完整副本
            try:
                _retry(lambda: os.replace(trash, target))
            except OSError:
                log.exception("桥接插件替换失败后回滚未完成: %s", target)
        elif _exists(target) is False and state == "linked":
            # 走过「摘链接 → 就地替换」那条窄路且最终没换上去：旧链接已经摘掉，
            # 没有可回滚的副本。如实记下来——用户下次装/自检会从这里继续，
            # 而清单里的登记还在（`_set_plugin_record` 在 install 之后才写）。
            log.error(
                "桥接插件旧链接已摘除但副本未能就位，profile 里暂时没有插件: %s",
                target,
            )
        _rmtree(stage)
        return InstallResult("failed", human_os_error("安装桥接插件", exc, target))
    if trash is not None:
        _discard(trash)  # 旧副本可能是 pnpm 留下的 junction：只摘点，不跟进去
    return InstallResult("installed" if state == "absent" else "refreshed", "")


def has_install(profile_dir: Path) -> bool:
    """该 profile 里有没有桥接插件的落点（链接或目录都算，悬空链接也算）。"""
    return _exists(plugin_dir(profile_dir))


def remove(profile_dir: Path, *, timeout: float | None = None) -> tuple[bool, str]:
    """删掉 profile 里的插件副本（链接与真实目录都认）；不存在视为成功。

    与 :func:`install` 同一把 profile 锁：卸载的「删清单 → 删副本」两步必须独占，
    否则另一个安装可能在我们两步之间把副本又装回去（留下清单已注销的孤儿副本）。
    """
    try:
        with locked_profile(profile_dir, timeout=timeout):
            return _remove_locked(profile_dir)
    except cwl.ConfigWriteError as exc:
        return False, lock_error_reason(exc, profile_dir)


def _remove_locked(profile_dir: Path) -> tuple[bool, str]:
    target = plugin_dir(profile_dir)
    if not _exists(target):
        return True, ""
    try:
        if _is_link(target):
            _unlink_link(target)
        else:
            shutil.rmtree(target)
    except OSError as exc:
        return False, human_os_error("删除桥接插件副本", exc, target)
    return True, ""
