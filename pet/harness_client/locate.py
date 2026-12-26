# -*- coding: utf-8 -*-
"""`pet-harness` 可执行文件的开发/打包定位接口（Qt-free）。

两种形态各有一套位置，缺一个都必须**可见地失败**（`HarnessBinaryMissing` 带
完整搜索清单），绝不回落到"用 Python 再造一个 provider"或"静默单机模式"——
那正是 R2 要消灭的第二份真相。

开发树：`PET_HARNESS_BIN` 环境变量优先；否则从本文件向上找祖先目录里的
harness 工作树 `*/harness-4.5/target/package/{release,debug}`（打包专用构建槽）、
`*/harness-4.5/target/{release,debug}` 与 `PET_HARNESS_DEV_TARGETS` 列出的目录（CI 用）。
开发树里**打包槽压过普通 `target/`**（前者是要随包发的那一份，后者是随手
`cargo build` 出来的），同槽内取 `mtime` 最新。只认**已构建**的二进制。

打包：`sys._MEIPASS/bin`（onedir/onefile 的 datas）、可执行文件同级的
`bin/` 与 `resources/bin/`。两种形态都最后才查 PATH。

**随包的"那一份"还要能被证明**（R6）：构建脚本把二进制连同
`pet-harness.manifest.json`（版本 / 目标 / sha256 / 动态依赖 / 许可清单）一起放进
`<meipass>/bin/`，`read_manifest()` / `verify_packaged_binary()` 读它。清单是
构建期事实，不在运行期重算——`verify_packaged_binary()` 只做"实物与清单是否同一份"
的比对，失败方向保守（抛错，不降级）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from .. import platform_facts
from .errors import HarnessBinaryMissing, HarnessClientError

#: 覆盖入口：一个可执行文件路径，或一个包含它的目录。
ENV_BIN = "PET_HARNESS_BIN"
#: 追加的开发目标目录（`os.pathsep` 分隔），用于 CI 或自定义构建树。
ENV_DEV_TARGETS = "PET_HARNESS_DEV_TARGETS"

#: 打包形态里二进制的落点目录（相对 `sys._MEIPASS` / 可执行文件目录）。
#: 构建脚本（`scripts/build_harness_bundle.py`）从这里取目标目录，不写第二份。
PACKAGE_BIN_DIR = "bin"
#: 随包的版本/哈希清单、第三方声明、许可全文与校验回执（都在 `PACKAGE_BIN_DIR` 里）。
MANIFEST_NAME = "pet-harness.manifest.json"
NOTICE_NAME = "pet-harness.NOTICE.md"
LICENSES_NAME = "pet-harness.LICENSES.txt"
VERIFY_RECEIPT_NAME = "pet-harness.verify.json"
#: 源清单（`scripts/source_manifest.py` 生成）：逐文件 sha256 + 树摘要 + 工具链版本。
#: 它回答「这个包出自哪份源码」——本树没有 git 提交，清单也不声称提交或工作树干净。
SOURCE_MANIFEST_NAME = "pet-harness.source-manifest.json"

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parents[1]

#: 打包专用构建槽：`CARGO_TARGET_DIR=<harness>/target/package`（`scripts/build_harness_bundle.py`
#: 的 `PACKAGE_TARGET_SUBDIR`，`+crt-static` 的发布构建就落在这儿）。这一槽里的产物是要随包发
#: 的那一份，与随手 `cargo build` 出来的 `target/{release,debug}` 不是一回事。
PACKAGE_TARGET_SLOT = "package"

#: 开发树候选的构建槽优先级：打包槽 > 普通 `target/`。跨槽按这个比，同槽内再比 `mtime`。
#: 只比 `mtime` 是不够的——2026-11-24 实测：包构建成功、`target/package/release` 是最新那份，
#: 但定位器压根没扫这一槽，产品测试于是选中了一天前的 `target/debug`（无 lane 修复），
#: shard 1/3 的真后台事件写库全红。
SLOT_PRIORITY_PACKAGE = 2
SLOT_PRIORITY_DEV = 1


def binary_name() -> str:
    return "pet-harness.exe" if platform_facts.is_windows() else "pet-harness"


def _mtime(path: Path) -> float:
    """文件的 mtime；读不到时间就当成最旧（别让它把选择抢走）。"""
    try:
        return path.stat().st_mtime
    except OSError:
        return float("-inf")


class HarnessBinaryMismatch(HarnessClientError):
    """产物里的二进制与随包的版本清单不是同一份（被替换/清单过期）。"""


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def packaged_candidates() -> list[Path]:
    """打包后的位置（PyInstaller onefile / onedir 与随包二进制目录）。"""
    name = binary_name()
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if _frozen():
        roots.append(Path(sys.executable).resolve().parent)
    candidates: list[Path] = []
    for root in roots:
        candidates.extend([
            root / PACKAGE_BIN_DIR / name,
            root / name,
            root / "resources" / PACKAGE_BIN_DIR / name,
        ])
    return candidates


def dev_candidates_ranked() -> list[tuple[Path, int]]:
    """开发树候选与各自的构建槽优先级：`(路径, 优先级)`，数字大者优先。"""
    name = binary_name()
    extras = [
        Path(item).expanduser()
        for item in str(os.environ.get(ENV_DEV_TARGETS) or "").split(os.pathsep)
        if item.strip()
    ]
    ranked: list[tuple[Path, int]] = []
    for base in extras:
        ranked.extend([
            (base / name, SLOT_PRIORITY_DEV),
            (base / "target" / "release" / name, SLOT_PRIORITY_DEV),
            (base / "target" / "debug" / name, SLOT_PRIORITY_DEV),
            (base / "target" / PACKAGE_TARGET_SLOT / "release" / name, SLOT_PRIORITY_PACKAGE),
            (base / "target" / PACKAGE_TARGET_SLOT / "debug" / name, SLOT_PRIORITY_PACKAGE),
        ])
    seen: set[Path] = set()
    # An explicit target list is an isolation boundary (CI/tests and custom builds).
    # Do not leak unrelated binaries from ancestor worktrees into that search.
    ancestors = [] if extras or os.environ.get(ENV_BIN) else [REPO_ROOT, *REPO_ROOT.parents]
    for ancestor in ancestors:
        if ancestor in seen:
            continue
        seen.add(ancestor)
        for relative in (
            Path("dsh-pet-4.5") / "worktrees" / "harness-4.5" / "target",
            Path("harness-4.5") / "target",
            Path("harness") / "target",
            Path("dsh-pet-harness") / "target",
            Path("target"),
        ):
            target = ancestor / relative
            ranked.extend([
                (target / "release" / name, SLOT_PRIORITY_DEV),
                (target / "debug" / name, SLOT_PRIORITY_DEV),
                (target / PACKAGE_TARGET_SLOT / "release" / name, SLOT_PRIORITY_PACKAGE),
                (target / PACKAGE_TARGET_SLOT / "debug" / name, SLOT_PRIORITY_PACKAGE),
            ])
    return ranked


def dev_candidates() -> list[Path]:
    """开发树候选路径（搜索序；优先级见 `dev_candidates_ranked()`）。"""
    return [path for path, _ in dev_candidates_ranked()]


def packaged_patterns() -> list[str]:
    """打包形态的布局（无论当前是否 frozen 都是这份清单）。"""
    name = binary_name()
    return [
        f"<meipass>/{PACKAGE_BIN_DIR}/{name}",
        f"<meipass>/{name}",
        f"<meipass>/resources/{PACKAGE_BIN_DIR}/{name}",
        f"<executable-dir>/{PACKAGE_BIN_DIR}/{name}",
        f"<executable-dir>/{name}",
        f"<executable-dir>/resources/{PACKAGE_BIN_DIR}/{name}",
    ]


def description() -> dict:
    """定位规则的机器可读说明（报告与 doctor 用，不参与判定）。"""
    return {
        "environmentOverride": ENV_BIN,
        "environmentDevTargets": ENV_DEV_TARGETS,
        "packagedPatterns": packaged_patterns(),
        "packaged": [str(path) for path in packaged_candidates()],
        "dev": [str(path) for path in dev_candidates()],
        # 搜索序不等于优先级：数字大者优先（打包槽 2 > 普通 target/ 1），同槽内比 mtime。
        "devPriority": [[str(path), priority] for path, priority in dev_candidates_ranked()],
        "pathLookup": binary_name(),
        "repoRoot": str(REPO_ROOT),
        "frozen": _frozen(),
    }


def locate_pet_harness(explicit: str | Path | None = None) -> Path:
    """返回可执行文件路径；找不到就抛 `HarnessBinaryMissing`（带搜索清单）。"""
    searched: list[str] = []

    def check(path: Path, *, require_exec: bool = True) -> Path | None:
        candidate = Path(path)
        searched.append(str(candidate))
        if not candidate.is_file():
            return None
        if require_exec and not platform_facts.is_windows() and not os.access(candidate, os.X_OK):
            return None
        return candidate

    if explicit:
        found = check(Path(explicit))
        if found is not None:
            return found
        raise HarnessBinaryMissing(
            f"PET_HARNESS_BIN/explicit path does not exist: {explicit}", tuple(searched)
        )

    override = str(os.environ.get(ENV_BIN) or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_dir():
            found = check(path / binary_name())
            if found is not None:
                return found
        else:
            found = check(path)
            if found is not None:
                return found
        # 覆盖值优先，但不吞掉"还有哪些地方找过"：失败信息要能直接告诉人怎么修。
        searched.extend(str(path) for path in packaged_candidates())
        searched.extend(str(path) for path in dev_candidates())
        raise HarnessBinaryMissing(
            f"{ENV_BIN}={override!r} does not point at a {binary_name()} file; "
            f"remove the override to fall back to {len(searched) - 1} build/packaged locations",
            tuple(searched),
        )

    for candidate in packaged_candidates():
        found = check(candidate)
        if found is not None:
            return found

    # 开发树里同时有打包槽与普通构建、或两份同名构建时，**先看构建槽、再取更新的那一份**。
    #
    # 找最新的那一份是 2026-11-18 踩出来的：本机留着一份旧 release，而刚 `cargo build`
    # 出来的 debug 就在旁边没人用，于是开发测试悄悄跑的是旧二进制（旧 release 里没有
    # `rewind.*`，11 条真 stdio 用例全红，换成新 debug 全绿）。"我用最新代码验过"必须由
    # 这份选择保证，不能靠人记得设 `PET_HARNESS_BIN`。
    #
    # 光看 mtime 又不够（2026-11-24 踩到）：打包流水线把发布件放进 `target/package/release`，
    # 而一天前随手 build 的 `target/debug` 就躺在隔壁。两者都在时，"最新"会随谁最后被
    # `cargo build` 碰到而漂移；产品测试该用的是**要随包发的那一份**。所以先比构建槽
    # （打包槽 > 普通 target/），同槽内再比 mtime。
    dev_found: list[tuple[int, float, Path]] = []
    for candidate, priority in dev_candidates_ranked():
        found = check(candidate)
        if found is not None:
            dev_found.append((priority, _mtime(found), found))
    if dev_found:
        # `max` 在并列时返回**第一个**，搜索序靠前的候选赢——结果不随目录列举顺序漂。
        return max(dev_found, key=lambda item: (item[0], item[1]))[2]

    on_path = shutil.which(binary_name())
    if on_path:
        found = check(Path(on_path))
        if found is not None:
            return found

    raise HarnessBinaryMissing(
        "pet-harness executable not found; build the harness worktree "
        "(`cargo build -p pet-harness`) or set PET_HARNESS_BIN",
        tuple(searched),
    )


def packaged_binary() -> Path | None:
    """打包形态里现成的那一份（不含开发树与 PATH；没有就 ``None``）。"""
    for candidate in packaged_candidates():
        if candidate.is_file() and (platform_facts.is_windows() or os.access(candidate, os.X_OK)):
            return candidate
    return None


def manifest_path() -> Path | None:
    """随包版本清单的路径（与现成的二进制同目录，缺失返回 ``None``）。"""
    binary = packaged_binary()
    if binary is None:
        return None
    return binary.parent / MANIFEST_NAME


def read_manifest() -> dict | None:
    """读随包的版本/哈希清单；没有清单（开发树）返回 ``None``，坏清单直接抛错。"""
    path = manifest_path()
    if path is None or not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HarnessBinaryMismatch(f"{path} is not a readable manifest: {error}") from error
    if not isinstance(manifest, dict):
        raise HarnessBinaryMismatch(f"{path} does not hold a JSON object")
    return manifest


def verify_packaged_binary() -> dict:
    """证明产物里的二进制就是清单里那一份（诊断/验收用，不在每次定位时跑）。

    返回清单字典；任何不一致都抛 `HarnessBinaryMismatch`——**不降级**：
    二进制被换过、清单过期、许可缺失，都要让人看见，而不是"照常启动"。
    """
    binary = packaged_binary()
    if binary is None:
        raise HarnessBinaryMissing(
            "no packaged pet-harness in this build; searched", tuple(str(p) for p in packaged_candidates())
        )
    manifest = read_manifest()
    if manifest is None:
        raise HarnessBinaryMismatch(
            f"{binary} has no {MANIFEST_NAME} beside it: it was not placed by the packaging "
            "stage, so nothing proves which build it is"
        )
    expected = str(manifest.get("sha256") or "")
    if not expected:
        raise HarnessBinaryMismatch(f"{MANIFEST_NAME} has no sha256: {manifest}")
    digest = hashlib.sha256()
    with binary.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected:
        raise HarnessBinaryMismatch(
            f"{binary} does not match {MANIFEST_NAME}: sha256 {actual} != {expected}"
        )
    expected_size = manifest.get("size")
    if isinstance(expected_size, int) and expected_size != binary.stat().st_size:
        raise HarnessBinaryMismatch(
            f"{binary} size {binary.stat().st_size} != manifest {expected_size}"
        )
    return manifest
