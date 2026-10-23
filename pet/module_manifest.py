# -*- coding: utf-8 -*-
"""目录包自带的模块声明（``<包>/module.toml``）：注册机制的雏形。

4.4.0 的 16 个内置模块登记在 ``pet/features.py`` 的静态清单里。本模块把登记面
往外挪一层：**一个功能包自己带 ``module.toml``**，声明它的 id、显示名、分组、
依赖、入口和配置键；``pet/features.py`` 扫描包目录把声明读成 :class:`FeatureSpec`。
验证的是「目录放进来就能跑」的装载路径，为将来的真插件体系打地基。

三条边界（B-2 的收口口径）：

- **只服务内置模块**。没有外部插件加载面：没有插件目录、没有用户可写的搜索
  路径，扫描根就是 ``pet/`` 自己；权限模型随 agent v2 再说。
- **零 Qt、零第三方依赖**。``pet/features.py`` 在启动早期（任何可选服务构造之前）
  就要 import，解析器只许用 stdlib（``tomllib``，Py3.11+ 标准库）——把 Qt 或者
  yaml-style 三方库拖进来，「未激活零活动」就不再是清单的承诺。本模块也因此
  **不 import 任何包内模块**（``FeatureSpec`` 在函数内延迟 import，避免环）。
- **入口只验存在，绝不 import**。``entry`` 指向的模块名今天还没人执行（执行层
  仍走手写 import），这里只做文件存在性检查：既能抓住「包搬走了、声明忘了改」，
  又不会在启动早期把 Qt 模块拉进进程。

schema（``schema_version = 1``，顶层只许这两个键）::

    schema_version = 1

    [module]
    id = "divination"          # 必填，小写字母/数字/下划线，且必须等于包目录名
    name = "抽签"               # 必填，用户看到的名字
    desc = "每天抽一支签……"      # 必填，一句话
    category = "生活"           # 必填，features.CATEGORY_ORDER 里的分组
    batch = 1                  # 必填，实施批次（features.BATCH_*）
    entry = "pet.divination"   # 必填，入口模块（点号路径，必须真实存在）
    search_aliases = ["抽签"]    # 可选，设置搜索别名
    requires = []              # 可选，硬依赖（缺一个模块就不可运行）
    optional_deps = ["voice"]  # 可选，可选增强（缺了只是少一块能力）
    menu_action_ids = ["divination_draw"]   # 可选，右键菜单动作 id
    config_keys = ["divination_enabled"]    # 可选，该模块拥有的配置键
    needs_network = false      # 可选，运行期发网络请求
    needs_paid = false         # 可选，主路径要自备付费凭据
    needs_external_process = false          # 可选，拉起子进程/外部程序
    entry_names = ["「抽支签」"]  # 可选，用户能认出来的入口名

**未知键一律报错**（不是忽略）：拼错的 ``requires``（例如写成 ``require``）如果
被静默丢掉，声明就变成"看起来写了、实际没生效"，而依赖缺失的表现是模块点了没
反应——比装载期直接报错难查得多。同理，一个文件里的多处问题一次性报全
（:attr:`ModuleManifestError.problems`），不要改一条跑一遍。

**打包面**：onedir 把 ``pet/`` 的 ``.py`` 打进 PYZ 归档，磁盘上没有这些目录——
``module.toml`` 必须由构建脚本 ``--add-data`` 一起带上，否则产物里扫不到声明、
自动回退到静态清单（行为一致，但声明层等于没跑）。三端构建脚本的数据行由
``tests/test_module_manifest.py`` 守着。
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Iterable

#: 声明的文件名（每个功能包目录下放一份）。
MANIFEST_NAME = "module.toml"

#: 本解析器认识的 schema 版本；不认识的高版本按损坏处理（不猜）。
SCHEMA_VERSION = 1

#: 顶层只允许的键：版本号 + 唯一的 ``[module]`` 表。
_TOP_KEYS = frozenset({"schema_version", "module"})

#: ``[module]`` 表里必填的键。
_REQUIRED_KEYS = ("id", "name", "desc", "category", "batch", "entry")

#: 标量键 → 期望类型（``bool`` 单独判，``True`` 是 ``int`` 的子类）。
_STR_KEYS = ("id", "name", "desc", "category", "entry")
_INT_KEYS = ("batch",)
_BOOL_KEYS = ("needs_network", "needs_paid", "needs_external_process")

#: 字符串数组键（顺序有意义：菜单动作/配置键的声明顺序会被下游沿用）。
_SEQ_KEYS = (
    "search_aliases",
    "requires",
    "optional_deps",
    "menu_action_ids",
    "config_keys",
    "entry_names",
)

#: ``[module]`` 表允许出现的全部键（任何其它键都算拼错）。
ALLOWED_KEYS = frozenset(_REQUIRED_KEYS + _BOOL_KEYS + _SEQ_KEYS)

#: id 的形状：小写字母开头，只含小写字母/数字/下划线（与 ``config.json`` 里的
#: ``feature_activation.enabled`` 元素、目录名共用同一套字符，避免大小写歧义）。
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


class ModuleManifestError(ValueError):
    """声明层不可用：形状不认识 / 缺字段 / 未知键 / 重复 id / 入口不存在 / 与静态清单不一致。

    :attr:`path` 指向出问题的文件（多文件聚合时指向包根），:attr:`problems`
    是逐条原因——一个文件里的多处问题一次性报全，避免「改一条跑一遍」。
    """

    def __init__(self, path: str | Path, problems: Iterable[str]) -> None:
        self.path = Path(path)
        self.problems = tuple(problems)
        detail = "；".join(self.problems) if self.problems else "声明不可用"
        super().__init__(f"{self.path}: {detail}")


@dataclass(frozen=True)
class ModuleManifest:
    """一份 ``module.toml`` 的解析结果（形状层，不含与静态清单的一致性判断）。

    字段与 :class:`pet.features.FeatureSpec` 一一对应，只有 ``entry`` / ``path``
    两个是声明层独有的：``entry`` 是入口模块的点号路径（校验存在性，今天不执行），
    ``path`` 是这份声明的来源文件（报错与诊断用，合成用例可为 ``None``）。
    """

    id: str
    name: str
    desc: str
    category: str
    batch: int
    entry: str
    search_aliases: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    optional_deps: tuple[str, ...] = ()
    menu_action_ids: tuple[str, ...] = ()
    config_keys: tuple[str, ...] = ()
    needs_network: bool = False
    needs_paid: bool = False
    needs_external_process: bool = False
    entry_names: tuple[str, ...] = ()
    path: Path | None = None


# ---------------------------------------------------------------- 形状校验
def _manifest_from_document(
    document: Any, path: Path, expected_id: str | None
) -> ModuleManifest:
    """把 ``tomllib`` 的解析结果校验成 :class:`ModuleManifest`；有问题聚合抛错。"""
    if not isinstance(document, dict):
        raise ModuleManifestError(path, ["顶层必须是 TOML 表"])
    problems: list[str] = []

    unknown_top = sorted(set(document) - _TOP_KEYS)
    if unknown_top:
        problems.append(f"顶层不认识的键 {unknown_top}（只允许 {sorted(_TOP_KEYS)}）")

    version = document.get("schema_version")
    if version is None:
        problems.append("缺 schema_version（当前只认 1）")
    elif isinstance(version, bool) or not isinstance(version, int):
        problems.append(f"schema_version 必须是整数，实际 {type(version).__name__}")
    elif version != SCHEMA_VERSION:
        problems.append(f"不认识的 schema_version {version}（当前只认 {SCHEMA_VERSION}）")

    table = document.get("module")
    if table is None:
        problems.append("缺 [module] 表")
        raise ModuleManifestError(path, problems)
    if not isinstance(table, dict):
        problems.append("[module] 必须是表")
        raise ModuleManifestError(path, problems)

    unknown = sorted(set(table) - ALLOWED_KEYS)
    if unknown:
        problems.append(f"[module] 不认识的键 {unknown}（拼写错误会被静默忽略，所以这里直接报错）")
    missing = [key for key in _REQUIRED_KEYS if key not in table]
    if missing:
        problems.append(f"[module] 缺必填键 {missing}")

    values: dict[str, Any] = {}
    for key in _STR_KEYS:
        if key not in table:
            continue
        value = table[key]
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{key} 必须是非空字符串，实际 {type(value).__name__}")
            continue
        if "\n" in value or "\r" in value:
            problems.append(f"{key} 不能含换行（气泡/设置页都是单行文案）")
            continue
        values[key] = value.strip()
    for key in _INT_KEYS:
        if key not in table:
            continue
        value = table[key]
        if isinstance(value, bool) or not isinstance(value, int):
            problems.append(f"{key} 必须是整数，实际 {type(value).__name__}")
            continue
        values[key] = value
    for key in _BOOL_KEYS:
        if key not in table:
            continue
        value = table[key]
        if not isinstance(value, bool):
            problems.append(f"{key} 必须是 true/false，实际 {type(value).__name__}")
            continue
        values[key] = value
    for key in _SEQ_KEYS:
        if key not in table:
            continue
        value = table[key]
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            problems.append(f"{key} 必须是非空字符串数组")
            continue
        values[key] = tuple(item.strip() for item in value)

    feature_id = values.get("id")
    if isinstance(feature_id, str):
        if feature_id[0] not in _ID_CHARS or set(feature_id) - _ID_CHARS:
            problems.append(f"id {feature_id!r} 只允许小写字母/数字/下划线，且以字母开头")
        elif expected_id is not None and feature_id != expected_id:
            problems.append(
                f"id {feature_id!r} 与所在目录名 {expected_id!r} 不一致"
                "（多半是从别的包复制过来忘了改）"
            )

    entry = values.get("entry")
    if isinstance(entry, str):
        parts = entry.split(".")
        if len(parts) < 2 or any(not part for part in parts):
            problems.append(f"entry {entry!r} 必须是点号模块路径（如 pet.weather）")

    if problems:
        raise ModuleManifestError(path, problems)
    return ModuleManifest(path=path, **values)


def parse_manifest(path: str | Path, *, expected_id: str | None = None) -> ModuleManifest:
    """读一个 ``module.toml`` 并校验形状（不做入口存在性校验，见 :func:`discover`）。

    ``expected_id`` 是所在目录名：给了就要求声明里的 ``id`` 与它相同——目录名与
    id 漂移会让「目录放进来就能跑」变成一个猜谜游戏。
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ModuleManifestError(path, [f"读不到声明文件：{exc}"]) from exc
    except UnicodeDecodeError as exc:
        raise ModuleManifestError(path, [f"声明文件不是 UTF-8：{exc}"]) from exc
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ModuleManifestError(path, [f"不是合法 TOML：{exc}"]) from exc
    return _manifest_from_document(document, path, expected_id)


# ---------------------------------------------------------------- 入口与发现
def entry_problems(manifest: ModuleManifest, root: str | Path) -> tuple[str, ...]:
    """校验 ``entry`` 指向的模块真实存在（文件级检查，**绝不 import**）。

    ``root`` 是包根（``pet/``），``entry`` 必须是它下面的点号路径：``pet.weather``
    对应 ``<root>/weather/__init__.py`` 或 ``<root>/weather.py``。
    """
    root = Path(root)
    parts = manifest.entry.split(".")
    if parts[0] != root.name:
        return [f"entry {manifest.entry!r} 不在 {root.name} 包下（必须以 {root.name}. 开头）"]
    package = root.joinpath(*parts[1:])
    if (package / "__init__.py").is_file() or package.with_suffix(".py").is_file():
        return []
    return [f"entry {manifest.entry!r} 找不到对应模块（{package} 既不是包也不是模块文件）"]


def discover(root: str | Path) -> tuple[ModuleManifest, ...]:
    """扫描 ``<root>/<包>/module.toml``，返回声明表（按目录名排序，顺序确定）。

    两件事：形状校验（:func:`parse_manifest`）与入口存在性
    （:func:`entry_problems`）。任何问题聚合进一个 :class:`ModuleManifestError`
    抛出——装载期宁可启动失败，也不要让一份写坏的声明变成运行期的「点了没反应」。

    **id 唯一性不需要单独检测**：``parse_manifest`` 要求 ``id`` 等于所在目录名，
    同一根目录下不可能有两个同名目录，所以 id 撞车只能来自「id 与目录名不一致」，
    那条已经被挡住了。

    ``root`` 不存在或没有任何声明时返回空元组（``pet/features.py`` 因此能退回到
    纯静态清单：打包产物没带上 ``module.toml`` 时行为与今天完全一致）。
    """
    root = Path(root)
    if not root.is_dir():
        return ()
    problems: list[str] = []
    by_id: dict[str, ModuleManifest] = {}
    for path in sorted(root.glob(f"*/{MANIFEST_NAME}")):
        expected_id = path.parent.name
        try:
            manifest = parse_manifest(path, expected_id=expected_id)
        except ModuleManifestError as exc:
            problems.extend(f"{path.parent.name}/{MANIFEST_NAME}: {problem}"
                            for problem in exc.problems)
            continue
        problems.extend(f"{expected_id}/{MANIFEST_NAME}: {problem}"
                        for problem in entry_problems(manifest, root))
        by_id[manifest.id] = manifest
    if problems:
        raise ModuleManifestError(root, problems)
    return tuple(by_id.values())


# ---------------------------------------------------------------- 与静态清单对接
def spec_from_manifest(manifest: ModuleManifest):
    """声明 → :class:`pet.features.FeatureSpec`（延迟 import，避免循环依赖）。

    ``entry`` 不进 ``FeatureSpec``：执行层今天仍走手写 import，入口在这里的作用
    是「这条声明指向的东西真的在」（:func:`entry_problems`）。
    """
    from .features import FeatureSpec

    return FeatureSpec(
        id=manifest.id,
        name=manifest.name,
        desc=manifest.desc,
        category=manifest.category,
        search_aliases=manifest.search_aliases,
        requires=manifest.requires,
        optional_deps=manifest.optional_deps,
        menu_action_ids=manifest.menu_action_ids,
        config_keys=manifest.config_keys,
        needs_network=manifest.needs_network,
        needs_paid=manifest.needs_paid,
        needs_external_process=manifest.needs_external_process,
        batch=manifest.batch,
        entry_names=manifest.entry_names,
    )


def spec_differences(static_spec, declared_spec) -> tuple[str, ...]:
    """逐字段比较两份 :class:`FeatureSpec`，返回人类可读的差异（无差异为空元组）。

    过渡期「声明 + 静态清单并存」的判据：同一模块两处都写时必须逐字段一致，
    否则哪一份是真值就成了悬案。
    """
    diffs: list[str] = []
    for field in fields(static_spec):
        name = field.name
        static_value = getattr(static_spec, name)
        declared_value = getattr(declared_spec, name)
        if static_value != declared_value:
            diffs.append(f"{name}: 静态 {static_value!r} / 声明 {declared_value!r}")
    return tuple(diffs)
