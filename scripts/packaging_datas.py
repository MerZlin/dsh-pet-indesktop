# -*- coding: utf-8 -*-
"""三端共用的「声明型数据」清单：PyInstaller ``--add-data`` 的唯一真相源。

**为什么会有这个文件（2026-11-29，old-debt-adjudication #6「声明层漏发行清单」）**：
onedir 把 ``pet/`` 的 ``.py`` 打进 PYZ，磁盘上没有这些目录，所以每份
``module.toml`` 与包目录里的数据（样式表、``harness_contracts``、``bundled_data``）
都必须由 ``--add-data`` 带进产物。漏一条**不报错**：产物里扫不到声明就静默回退静态
清单（行为一致，声明层等于没跑），少一份样式表就静默退化成默认观感。

原来的写法是三个脚本各自手写 15–18 行 ``--add-data … module.toml``。三份手抄 = 三份
会漂移的真相源：新增一个模块要在三个脚本里各补一行，漏一处不报错，只在某个平台的
产物里静默回退。现在改成**从声明层派生**：

* 名册 = ``pet/module_manifest.discover(pet_root)``——扫 ``pet/*/module.toml`` 的
  同一份实现，装载期与打包期共用。**本文件不带任何模块 id 列表**：多一份名册就是多
  一处会漂的地方（AGENTS §18 单一事实来源）。
* 随包载荷 = ``pet/<目录>`` 里除 ``.py`` 之外的一切（声明自身、样式表、
  ``harness_contracts`` 这类数据子目录、以及没有声明的 ``menu_templates`` /
  ``model_catalog`` / ``persona_presets``）。这条规则是派生的，不是清单：**PyInstaller
  看不见的、被丢在磁盘上的东西，就是必须走 ``--add-data`` 的东西**。``.py`` 一律不带
  （带上等于在产物里留第二份可导入的代码，和 PYZ 里那份抢 import）。
* 包目录**之外**由某个模块拥有的数据根，写在那个模块自己的 ``module.toml`` 的
  ``bundled_data`` 里（今天只有助手的 ``assets/skills``）。事实跟着它的主人走，
  而不是在构建脚本里再记一条「助手还需要 assets/skills」。

**变体归属不是第二份判断**：no-chat 变体 ``--exclude-module pet.chat pet.assistant``
之后，那两个包的声明**不能**进产物——``--add-data`` 会把 ``pet/chat/`` 目录建出来，
里面只有 ``module.toml``、没有 ``__init__.py``，那是 PEP 420 命名空间包而不是模块，
``features.load_declared`` 会把这份声明判成坏声明，主进程与 ``--settings`` 都起不来
（2026-10-24 的构建阻断）。所以「哪些包在 no-chat 里被排掉」这一条事实**只从**
``scripts/dynamic_hidden_imports.py`` 的 ``EXCLUDED_IN_NO_CHAT`` 读，不在这里抄第二份；
「打了会死的声明」与「排掉的包」因此是同一个判据的两个投影，不可能对不上。

**范围边界**（谁不在这里）：``assets/characters``（按变体选 gif/webm 那种）、
``assets/sounds`` / ``assets/chat`` / ``assets/icon.ico`` / ``assets/big_blue_fat_fish``、
``integrations``、``LICENSE`` / ``THIRD_PARTY_NOTICES.md``、``resources/rapidocr_models``、
harness 二进制目录——它们是产品核心资产或第三方二进制，不属于任何声明，三端布局也各
有各的判据（各自由自己的守卫盯着），改了只会平添风险。

**本文件必须保持 stdlib-only**（与 ``dynamic_hidden_imports.py`` 同一纪律）：它在任何
构建环境里都要能跑。唯一的产品 import 是 ``pet.module_manifest``——那份模块头写明
「零 Qt、零三方依赖、不 import 任何包内模块」，正是为了让启动早期与构建期都能读它。

出口（构建脚本按行读 stdout、原样拼进 PyInstaller 的参数向量）：

* ``--variant <名字> --platform <windows|linux|macos>``：输出该变体该平台的
  ``--add-data`` 参数（一行一个，``--add-data`` 与 ``源<分隔符>目标`` 交替）。
  **未知变体一律报错**——猜错方向就是「no-chat 产物里带上了 chat 的声明」。
* ``--check`` / ``--list``：自检与排查（打印派生结果 + 自洽性问题）。

**这里不判**的部分：三个构建脚本是不是真的从这里取参数、no-chat 的
``--exclude-module`` 与 ``EXCLUDED_IN_NO_CHAT`` 是否一致、产物里那份声明能否装载，
都归 ``tests/test_module_manifest.py`` 的打包守卫（构建期只需要知道清单本身没错）。
"""
from __future__ import annotations

import argparse
import importlib
import sys
from dataclasses import dataclass
from pathlib import Path

#: 三端。分隔符与路径风格是**平台布局的一部分**，所以要显式给而不是按构建机猜：
#: Windows 用 ``;`` + 反斜杠，POSIX 用 ``:`` + 正斜杠（与三端脚本改动前的写法一致）。
SEPARATORS = {"windows": ";", "linux": ":", "macos": ":"}

#: 打不进 PYZ、因此**不该**由 ``--add-data`` 带走的扩展名（.py 进 PYZ；.pyc 是缓存）。
_CODE_SUFFIXES = (".py", ".pyc")

#: 缓存目录：不是数据，任何平台都不带。
_SKIP_DIRS = ("__pycache__",)

#: 声明文件名。与 ``pet.module_manifest.MANIFEST_NAME`` 是同一份事实；这里不 import
#: 产品就能读到它，而「两处不一致」会被派生的条目数当场看出来（少一份声明）。
MANIFEST_NAME = "module.toml"


def repo_root() -> Path:
    """仓库根（本文件在 ``<root>/scripts/`` 下）。"""
    return Path(__file__).resolve().parents[1]


def _sibling(name: str):
    """按路径取 ``scripts/`` 里的兄弟模块（``scripts/`` 不是包，import 不进来）。

    ``sys.path`` 只接受字符串：塞 ``Path`` 进去在 3.13 起会被路径查找器静默跳过
    （``sys.path`` 里的非 str 条目已不受支持），下面的 ``str()`` 不是风格问题。
    """
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    module = sys.modules.get(name)
    if module is not None:
        return module
    return importlib.import_module(name)


def module_manifest():
    """``pet.module_manifest``（声明层的唯一实现；零 Qt、零三方依赖，见其模块头）。"""
    root = str(repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)
    from pet import module_manifest as loaded  # 只在这一处延迟取：见模块头的 stdlib-only 纪律

    return loaded


# ---------------------------------------------------------------- 派生


@dataclass(frozen=True)
class DataEntry:
    """一条 ``--add-data``。

    :param source: 仓根相对的源路径（内部一律 POSIX 分隔符，输出时再按平台转）。
    :param destination: 产物里落到的相对路径（POSIX）。
    :param owner: 拥有它的模块 id；不属于任何模块的产品数据为空串。
    :param gated: 是否只随 chat 变体走（真 = no-chat 变体不许带）。
    """

    source: str
    destination: str
    owner: str
    gated: bool

    def as_arg(self, platform: str) -> str:
        """该平台的 ``源<分隔符>目标``（Windows 转反斜杠，POSIX 保持正斜杠）。"""
        separator = SEPARATORS[platform]
        if platform == "windows":
            return (self.source.replace("/", "\\") + separator
                    + self.destination.replace("/", "\\"))
        return self.source + separator + self.destination


def _relative(path: Path, root: Path) -> str:
    """``path`` 相对 ``root`` 的 POSIX 路径（三端共用一种写法，输出时才按平台转）。"""
    return path.relative_to(root).as_posix()


def _has_data(path: Path) -> bool:
    """``path`` 子树里有没有非代码文件（纯 ``.py`` 的目录不是载荷）。"""
    for child in path.iterdir():
        if child.is_dir():
            if child.name in _SKIP_DIRS:
                continue
            if _has_data(child):
                return True
        elif child.suffix not in _CODE_SUFFIXES:
            return True
    return False


def _payload(directory: Path) -> list[Path]:
    """``directory`` 里必须随包走的条目（非 ``.py`` 文件、含数据的子目录），按名字排序。"""
    return [
        child for child in sorted(directory.iterdir())
        if child.is_dir() and child.name not in _SKIP_DIRS and _has_data(child)
        or child.is_file() and child.suffix not in _CODE_SUFFIXES
    ]


def _is_gated(manifest) -> bool:
    """这条声明是否只许随 chat 变体走（判据来自 ``EXCLUDED_IN_NO_CHAT`` 单源）。

    比的是「等于该包」或「在它下面」，不是裸 ``startswith``：``pet.chat`` 不该顺带
    命中 ``pet.chat_something``——那种误判会让一个正常模块的数据在 no-chat 产物里
    静默缺失（而缺失的表现是「功能点了没反应」，最难查的一类）。
    """
    prefixes = tuple(_sibling("dynamic_hidden_imports").EXCLUDED_IN_NO_CHAT)
    entry = manifest.entry
    return any(entry == prefix or entry.startswith(prefix + ".") for prefix in prefixes)


def _module_manifests(pet_root: Path):
    """``{id: manifest}``。名册来自磁盘；坏声明在构建期就抛错（不静默回退静态清单）。"""
    return {
        manifest.id: manifest
        for manifest in module_manifest().discover(pet_root)
    }


def entries(pet_root: str | Path | None = None) -> tuple[DataEntry, ...]:
    """``pet/`` 下全部声明型数据的 ``--add-data``（**含** no-chat 变体不许带的那几条）。

    派生规则只有一条（见模块头）：逐个 ``pet/<目录>`` 取它下面除 ``.py`` 之外的一切。
    目录有 ``module.toml`` 时这些条目归该模块（并按 no-chat 排除判据决定闸门），
    目录没有声明时它们是产品数据（三端无条件带）。
    """
    root = Path(pet_root) if pet_root is not None else repo_root() / "pet"
    repo = root.parent
    manifests = _module_manifests(root)
    derived: list[DataEntry] = []
    for directory in sorted(path for path in root.iterdir() if path.is_dir()):
        if directory.name in _SKIP_DIRS:
            continue
        manifest = manifests.get(directory.name)
        owner = manifest.id if manifest is not None else ""
        gated = _is_gated(manifest) if manifest is not None else False
        for payload in _payload(directory):
            # 文件落进它所在的包目录；子目录整树落到同名相对路径（``harness_contracts``）。
            destination = _relative(directory, repo) if payload.is_file() \
                else _relative(payload, repo)
            derived.append(DataEntry(_relative(payload, repo), destination, owner, gated))
        if manifest is None:
            continue
        # 包目录之外、由这个模块拥有的数据根（今天只有助手的 assets/skills）。
        derived.extend(
            DataEntry(data_root, data_root, manifest.id, gated)
            for data_root in manifest.bundled_data
        )
    return tuple(derived)


def entries_for(variant: str, pet_root: str | Path | None = None) -> tuple[DataEntry, ...]:
    """该变体真正要带的条目：no-chat 变体去掉被排除包里的声明与载荷。"""
    hidden = _sibling("dynamic_hidden_imports")
    hidden.validate_variant(variant)
    derived = entries(pet_root)
    if hidden.is_chat_variant(variant):
        return derived
    return tuple(entry for entry in derived if not entry.gated)


def add_data_args(
    variant: str, platform: str, pet_root: str | Path | None = None
) -> tuple[str, ...]:
    """→ ``("--add-data", "pet/x/module.toml;pet/x", "--add-data", …)``。

    构建脚本按行读它、原样拼进 PyInstaller 的参数向量；**不允许**在脚本里再写一份
    ``module.toml`` 的 ``--add-data``（那正是三份手抄会漂的形态）。
    """
    if platform not in SEPARATORS:
        raise ValueError(
            f"未知平台 {platform!r}（可用：{', '.join(SEPARATORS)}）——"
            "分隔符与路径风格是平台布局的一部分，猜错会打出目标路径错误的包"
        )
    arguments: list[str] = []
    for entry in entries_for(variant, pet_root):
        arguments.extend(("--add-data", entry.as_arg(platform)))
    return tuple(arguments)


# ---------------------------------------------------------------- 自检


def missing_sources(pet_root: str | Path | None = None) -> tuple[str, ...]:
    """声明里写了、磁盘上却不存在的源（只可能命中 ``bundled_data``）。

    模块目录里的载荷是按磁盘枚举出来的，必然存在；``bundled_data`` 指向的是包目录
    之外的仓根路径，干净克隆上可能还没有那份数据（``assets/*`` 只有少数几项入库）。
    这种情况**今天不失败**：PyInstaller 对「源不存在」一个错都不报，产物静默缺数据。
    这里把它显式说出来，让构建日志里留一行，而不是等用户发现助手没有技能。
    """
    root = Path(pet_root) if pet_root is not None else repo_root() / "pet"
    repo = root.parent
    return tuple(
        entry.source for entry in entries(root) if not (repo / entry.source).exists()
    )


def problems(variant: str, pet_root: str | Path | None = None) -> list[str]:
    """该变体派生的形状自检；空列表 = 可以拿来拼参数。

    只判**自洽性**：同一个产物路径被两条 ``--add-data`` 抢、条目的归属与它的来源
    对不上、no-chat 变体里漏进被排除包的条目。「三端脚本真的从这里取参数」不在这里
    判——那是 ``tests/test_module_manifest.py`` 的打包守卫。
    """
    hidden = _sibling("dynamic_hidden_imports")
    hidden.validate_variant(variant)
    root = Path(pet_root) if pet_root is not None else repo_root() / "pet"
    manifests = _module_manifests(root)
    chosen = entries_for(variant, root)
    issues: list[str] = []

    # 同一个**源**被列两次才是真问题（产物路径撞车是正常的：一个包目录里的若干文件
    # 本来就都落进同一个目的地）。
    sources = [entry.source for entry in chosen]
    doubled = sorted({source for source in sources if sources.count(source) > 1})
    if doubled:
        issues.append("同一个源被多条 --add-data 重复带上：" + ", ".join(doubled))

    for entry in chosen:
        if entry.owner:
            own_dir = f"{root.name}/{entry.owner}/"
            declared = manifests[entry.owner].bundled_data
            if not entry.source.startswith(own_dir) and entry.source not in declared:
                issues.append(
                    f"{entry.source} 归 {entry.owner}，却既不在它的包目录里、"
                    "也没写进它的 bundled_data"
                )
        if entry.gated and not hidden.is_chat_variant(variant):
            issues.append(f"{entry.source} 是 chat 专属数据，却出现在 {variant} 变体里")
    return issues


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="三端共用的声明型数据清单（PyInstaller --add-data 的唯一真相源）")
    parser.add_argument("--variant", default=None,
                        help="为某个变体输出参数（webm-chat / webm / gif-chat / gif）")
    parser.add_argument("--platform", default=None, choices=sorted(SEPARATORS),
                        help="目标平台（决定分隔符与路径风格）")
    parser.add_argument("--check", action="store_true", help="自检：派生结果是否自洽")
    parser.add_argument("--list", action="store_true", help="打印派生结果（排查用）")
    args = parser.parse_args(argv)

    if not (args.variant or args.check or args.list):
        parser.error("至少给一个：--variant / --platform / --check / --list")
    if args.variant and not args.platform:
        parser.error("--variant 必须配 --platform（分隔符与路径风格按平台不同）")

    status = 0
    if args.check or args.list:
        variants = [args.variant] if args.variant else \
            list(_sibling("dynamic_hidden_imports").KNOWN_VARIANTS)
        for variant in variants:
            if args.list:
                for entry in entries_for(variant):
                    gate = "chat-only" if entry.gated else "always"
                    print(f"{variant}\t{gate}\t{entry.owner or '-'}\t"
                          f"{entry.source} -> {entry.destination}")
            issues = problems(variant)
            if issues:
                status = 1
                sys.stderr.write(
                    f"FAIL: {variant} 的声明型数据清单不自洽——构建中止：\n  "
                    + "\n  ".join(issues)
                    + f"\n清单：{Path(__file__).resolve()}\n")
        if not status:
            print(f"OK: 声明型数据清单自洽（{len(entries())} 条）")

    if args.variant:
        absent = missing_sources()
        if absent:
            # 不是失败：干净克隆上 assets/ 本来就不全（见 missing_sources 的说明）。
            # 但必须留一行，否则「产物里没有技能」这种事只能靠用户报上来。
            sys.stderr.write(
                "WARN: 下面这些声明型数据在磁盘上不存在，产物里会静默缺它们："
                + ", ".join(absent) + "\n")
        for item in add_data_args(args.variant, args.platform):
            print(item)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
