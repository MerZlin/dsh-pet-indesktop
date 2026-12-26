# -*- coding: utf-8 -*-
"""目录包自带的模块声明（``<包>/module.toml``）：注册机制的雏形。

4.4.0 时登记着 16 个内置模块，4.5 起是 17 个——都在 ``pet/features.py`` 的静态清单里。
本模块把登记面往外挪一层：**一个功能包自己带 ``module.toml``**，声明它的 id、显示名、
分组、依赖、入口和配置键；``pet/features.py`` 扫描包目录把声明读成 :class:`FeatureSpec`。
验证的是「目录放进来就能跑」的装载路径，为将来的真插件体系打地基。

三条边界（B-2 的收口口径）：

- **只服务内置模块**。没有外部插件加载面：没有插件目录、没有用户可写的搜索
  路径，扫描根就是 ``pet/`` 自己；权限模型随 agent v2 再说。
- **零 Qt、零第三方依赖**。``pet/features.py`` 在启动早期（任何可选服务构造之前）
  就要 import，解析器只许用 stdlib（``tomllib``，Py3.11+ 标准库）——把 Qt 或者
  yaml-style 三方库拖进来，「未激活零活动」就不再是清单的承诺。本模块也因此
  **不 import 任何包内模块**（``FeatureSpec`` 在函数内延迟 import，避免环）。
- **入口只验存在，绝不 import**。``entry`` 指向的模块名今天还没人执行（执行层
  仍走手写 import），这里只做存在性检查：既能抓住「包搬走了、声明忘了改」，又不会
  在启动早期把 Qt 模块拉进进程。冻结产物（PyInstaller onedir）里 ``.py`` 进了 PYZ
  归档、磁盘上没有对应文件，存在性改查**冻结模块表**（``find_spec``，同样不执行）。
  这条承诺只在 ``entry`` **恰好两段**时成立：``find_spec("pet.weather.child")``
  发现父包没加载就先 ``__import__("pet.weather")``，把父包 ``__init__`` 执行掉
  （真实 PyInstaller 产物里复现过）。所以入口只能是 ``pet.`` 的**直接子模块**
  （``pet.<模块名>``），声明不描述包内子模块、也不描述嵌套包。

**只放 ``module.toml`` 的声明目录是有意形态，不是半成品包**。有的功能实现没有以 id
命名的包（单文件的 ``pet/vision.py``，或散在既有包里的 ``pet/island/`` /
``pet/context_menus/`` / ``pet/overlay_shell.py`` 等），它们的 ``pet/<id>/`` 目录里就
只有这一份声明，``entry`` 指向真正实现的那支模块。这类目录**永远不许出现
``__init__.py``**：``FileFinder`` 解析包目录优先于同名 ``.py``，一个空的
``pet/vision/__init__.py`` 会把 ``pet.vision`` 静默换成空包——模块被藏起来，没有任何
报错。谁是可声明目录（名册）与「每条 ``entry`` 解析到哪支真模块」这两件事由
``tests/test_module_manifest.py`` 守着（``DECLARATION_ONLY`` + 入口落点用例，两个
方向都红：名册外的只声明目录、名册内长出 ``__init__.py`` 的目录）。

schema（``schema_version = 1``，顶层只许这两个键）::

    schema_version = 1

    [module]
    id = "divination"          # 必填，小写字母/数字/下划线，且必须等于包目录名
    name = "抽签"               # 必填，用户看到的名字
    desc = "每天抽一支签……"      # 必填，一句话
    category = "生活"           # 必填，features.CATEGORY_ORDER 里的分组
    batch = 1                  # 必填，实施批次（features.BATCH_*）
    entry = "pet.divination"   # 必填，入口模块（点号路径，恰好两段 pet.<包名>，必须真实存在）
    search_aliases = ["抽签"]    # 可选，设置搜索别名
    requires = []              # 可选，硬依赖（缺一个模块就不可运行）
    optional_deps = ["voice"]  # 可选，可选增强（缺了只是少一块能力）
    menu_action_ids = ["divination_draw"]   # 可选，右键菜单动作 id
    config_keys = ["divination_enabled"]    # 可选，该模块拥有的**活**配置键
    # 可选，配置兼容键：零运行时读点、只为不丢旧用户的值而保留（见下）
    legacy_config_keys = ["festival_birthday"]
    needs_network = false      # 可选，运行期发网络请求
    needs_paid = false         # 可选，主路径要自备付费凭据
    needs_external_process = false          # 可选，拉起子进程/外部程序
    entry_names = ["「抽支签」"]  # 可选，用户能认出来的入口名
    # 可选，包目录**之外**、由本模块拥有的随包数据根（仓根相对路径，见下）
    bundled_data = ["assets/skills"]

``bundled_data`` 是**打包面**的声明：模块的载荷默认就是它自己目录里除 ``.py``
之外的一切（声明自身、样式表、``harness_contracts`` 这类数据子目录），那条规则由
``scripts/packaging_datas.py`` 从磁盘派生，不需要在这里写。只有「数据不在包目录里、
但确实属于这个模块」时才需要这一项——今天只有助手：它读的随包技能树在
``assets/skills``（``pet/assistant/harness_session.py``），而不在 ``pet/assistant/``
下面。写在声明里的好处是**归属与闸门一起走**：助手在 no-chat 变体里被整包排除，
这份数据也就自动不随那个变体走，不需要构建脚本再记一条同条件的行。

路径形状在装载期就校验（仓根相对、POSIX 分隔符、不许 ``..``/绝对路径/反斜杠）；
**存在性不在这里查**——干净克隆上 ``assets/`` 本来就不全，那会让产品起不来，而
「产物里缺了它」由 ``scripts/packaging_datas.py`` 的构建期告警与打包守卫盯着。

``config_keys`` 与 ``legacy_config_keys`` 是**两个桶，一个键只进一个**：

- ``config_keys``：模块拥有的**活**配置键——有运行时读点（或至少有一个配置层之外
  的消费点：设置行、声明式字段表、归一化写点）。这些键代表模块当前的配置面。
- ``legacy_config_keys``：**配置兼容键**。历史上是"有控件、零读点"的死开关，按
  ``docs/SETTINGS-CHANGE-GATES.md`` 的死开关纪律撤掉了可见承诺，**键与默认值都
  留着**（旧用户盘上的值原样保留、不丢不清）。它们没有任何消费者，所以不该冒充
  模块的配置面——但删掉就是丢用户数据，也不行。这个桶就是给这种情况的。

判据由 ``tests/test_feature_config_key_liveness.py`` 守着：``config_keys`` 的每个键
必须在配置层（``pet/config.py`` 的出厂默认表与读回白名单）**之外**至少出现一次；
``legacy_config_keys`` 不受这条约束，但必须仍然带出厂默认值（否则旧值读不回来）。

**未知键一律报错**（不是忽略）：拼错的 ``requires``（例如写成 ``require``）如果
被静默丢掉，声明就变成"看起来写了、实际没生效"，而依赖缺失的表现是模块点了没
反应——比装载期直接报错难查得多。同理，一个文件里的多处问题一次性报全
（:attr:`ModuleManifestError.problems`），不要改一条跑一遍。

**打包面**：onedir 把 ``pet/`` 的 ``.py`` 打进 PYZ 归档，磁盘上没有这些目录——
``module.toml`` 必须由构建脚本 ``--add-data`` 一起带上，否则产物里扫不到声明、
自动回退到静态清单（行为一致，但声明层等于没跑）。带上之后入口校验走冻结产物
自己的模块表（``sys.frozen`` + ``find_spec``），**不**再要求磁盘上存在 ``.py``：
否则每份声明都会在 import 期被判成「入口不存在」，应用直接起不来。

那份 ``--add-data`` 清单**由声明层派生**，不再在三个构建脚本里各抄一份：
``scripts/packaging_datas.py`` 用 :func:`discover` 拿名册、按「包目录里除 ``.py``
之外的一切 + 本文件的 ``bundled_data``」生成参数，no-chat 变体的闸门直接复用
``scripts/dynamic_hidden_imports.py`` 的 ``EXCLUDED_IN_NO_CHAT``（同一个判据的两个
投影，不可能对不上）。守卫在 ``tests/test_module_manifest.py``（缺声明 / 漂移 /
no-chat / 三端布局）；构建脚本里手写的 ``module.toml`` 数据行已经归零。
"""
from __future__ import annotations

import importlib.util
import sys
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Iterable

#: 声明的文件名（每个功能包目录下放一份）。
MANIFEST_NAME = "module.toml"

#: 本解析器认识的 schema 版本；不认识的高版本按损坏处理（不猜）。
SCHEMA_VERSION = 1

#: 单份声明的字节上限。声明只放 id/文案/依赖/键名，几十行 TOML；上限定在这里是
#: 为了「一份几 MB 的文件在启动早期被整个读进内存并递归解析」不再可能——装载跑在
#: 任何可选服务构造之前，它慢一秒都是可见的白屏。
MAX_MANIFEST_BYTES = 64 * 1024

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
    "legacy_config_keys",
    "entry_names",
    "bundled_data",
)

#: ``[module]`` 表允许出现的全部键（任何其它键都算拼错）。
ALLOWED_KEYS = frozenset(_REQUIRED_KEYS + _BOOL_KEYS + _SEQ_KEYS)

#: ``bundled_data`` 每项的形状：仓根相对的 POSIX 路径。反斜杠在这里被拒——同一份
#: 声明要供三端构建使用，写死某一种平台分隔符必然在另外两端读成文件名的一部分。
_PATH_SEPARATOR = "/"

#: id 的形状：小写字母开头，只含小写字母/数字/下划线（与 ``config.json`` 里的
#: ``feature_activation.enabled`` 元素、目录名共用同一套字符，避免大小写歧义）。
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")

#: 首字符只许小写字母：``1demo``/``_demo`` 这类 id 能过 TOML、能当目录名，但
#: 不是一个合法的 Python 标识符前缀，下游（诊断、日志、配置键拼接）会踩到。
_ID_START = frozenset("abcdefghijklmnopqrstuvwxyz")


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

    字段与 :class:`pet.features.FeatureSpec` 一一对应，只有 ``entry`` / ``path`` /
    ``bundled_data`` 三个是声明层独有的：``entry`` 是入口模块的点号路径（校验存在性，
    今天不执行），``path`` 是这份声明的来源文件（报错与诊断用，合成用例可为
    ``None``），``bundled_data`` 是包目录之外、由该模块拥有的随包数据根（只供打包面
    读，见模块头的 schema 说明）。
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
    legacy_config_keys: tuple[str, ...] = ()
    needs_network: bool = False
    needs_paid: bool = False
    needs_external_process: bool = False
    entry_names: tuple[str, ...] = ()
    bundled_data: tuple[str, ...] = ()
    path: Path | None = None


# ---------------------------------------------------------------- 形状校验
def _bundled_data_shape_problems(roots: Iterable[str]) -> list[str]:
    """``bundled_data`` 每项必须是**仓根相对的 POSIX 路径**。

    三条都拒绝：绝对路径（``D:/x`` 换成别人的机器就不存在）、反斜杠（同一份声明要供
    三端构建读，写死一种平台分隔符会让另外两端把它当成文件名的一部分）、``..``
    （能走出仓根，等于让声明决定去打仓外的目录）。存在性不在这里查，理由见模块头。
    """
    problems: list[str] = []
    for root in roots:
        if "\\" in root:
            problems.append(
                f"bundled_data 的 {root!r} 用了反斜杠：三端共用同一条声明，"
                f"只认 POSIX 分隔符 {_PATH_SEPARATOR!r}")
        elif root.startswith(_PATH_SEPARATOR) or ":" in root.split(_PATH_SEPARATOR)[0]:
            problems.append(f"bundled_data 的 {root!r} 是绝对路径：必须是仓根相对路径")
        elif ".." in root.split(_PATH_SEPARATOR):
            problems.append(f"bundled_data 的 {root!r} 含 '..'：数据根不许走出仓根")
    return problems


def _entry_shape_problems(entry: str) -> list[str]:
    """``entry`` 必须是 ``pet.<包名>``：点号路径、每段合法标识符、**恰好两段**。

    拒掉的形态里最要紧的是绝对路径（``pet.D:/x/y``）：它会被
    ``root.joinpath(*parts[1:])`` 当成绝对路径直接吞掉包根，于是「入口在 pet/ 下」
    这条边界形同虚设。``..``/``~``/路径分隔符同样不是标识符，一起挡在形状层。

    多级路径（``pet.weather.child``）在这里也直接拒掉，理由与安全无关而是**副作用**：
    冻结产物里的存在性检查走 ``importlib.util.find_spec``，它对未加载的父包先
    ``__import__``——``find_spec("pet.weather.child")`` 会执行 ``pet/weather/__init__.py``，
    「入口只验存在、绝不 import」当场失效（复核探针在真实 PyInstaller 产物里
    复现了父包哨兵被执行）。逐级 ``find_spec`` 也能避开副作用，但那要在装载期
    自己维护包链查找、把「查表」扩成一段会随打包格式变化的逻辑；为一条存在性
    检查不值得。限死两段之后父包只有 ``pet``，而装载器本身就在 ``pet`` 包里、
    ``pet`` 必然已在 ``sys.modules``——查表不会再执行任何功能代码。
    """
    parts = entry.split(".")
    if len(parts) < 2 or any(not part.isidentifier() for part in parts):
        return [f"entry {entry!r} 必须是点号模块路径（每段是合法标识符，如 pet.weather）"]
    if len(parts) != 2:
        return [
            f"entry {entry!r} 必须是包根的直接子模块（恰好两段，如 pet.weather）："
            "多级路径的存在性检查会先导入父包、执行它的 __init__，"
            "而入口检查的承诺是只验存在、绝不执行任何功能代码"
        ]
    return []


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
        if feature_id[0] not in _ID_START or set(feature_id) - _ID_CHARS:
            problems.append(
                f"id {feature_id!r} 只允许小写字母/数字/下划线，且必须以字母开头"
            )
        elif expected_id is not None and feature_id != expected_id:
            problems.append(
                f"id {feature_id!r} 与所在目录名 {expected_id!r} 不一致"
                "（多半是从别的包复制过来忘了改）"
            )

    entry = values.get("entry")
    if isinstance(entry, str):
        problems.extend(_entry_shape_problems(entry))

    problems.extend(_bundled_data_shape_problems(values.get("bundled_data", ())))

    if problems:
        raise ModuleManifestError(path, problems)
    return ModuleManifest(path=path, **values)


def parse_manifest(path: str | Path, *, expected_id: str | None = None) -> ModuleManifest:
    """读一个 ``module.toml`` 并校验形状（不做入口存在性校验，见 :func:`discover`）。

    ``expected_id`` 是所在目录名：给了就要求声明里的 ``id`` 与它相同——目录名与
    id 漂移会让「目录放进来就能跑」变成一个猜谜游戏。

    读盘有字节上限（:data:`MAX_MANIFEST_BYTES`），解析里的递归超限（恶意或手滑的
    深度嵌套）也在这里收成 :class:`ModuleManifestError`：装载期只抛这一种错误，
    :func:`discover` 才能把它和其他包的问题一起聚合报出来，而不是让一个
    ``RecursionError`` 从 ``import pet.features`` 冒出去（那会绕过全部其它诊断）。
    """
    path = Path(path)
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ModuleManifestError(path, [f"读不到声明文件：{exc}"]) from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ModuleManifestError(
            path,
            [f"声明文件超过 {MAX_MANIFEST_BYTES // 1024}KB 上限"
             "（声明只放 id/文案/依赖/键名）"],
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ModuleManifestError(path, [f"声明文件不是 UTF-8：{exc}"]) from exc
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ModuleManifestError(path, [f"不是合法 TOML：{exc}"]) from exc
    except RecursionError as exc:
        raise ModuleManifestError(
            path, ["不是合法 TOML：结构嵌套过深（超过解析器的递归上限）"]
        ) from exc
    except ValueError as exc:
        raise ModuleManifestError(path, [f"不是合法 TOML：{exc}"]) from exc
    return _manifest_from_document(document, path, expected_id)


# ---------------------------------------------------------------- 入口与发现
#: ``importlib.util.find_spec`` 的间接引用：冻结环境里它是查 PYZ 归档模块表的唯一
#: 稳定入口，测试用它换掉「冻结导入器」这一层（真正冻结的那次由 PyInstaller 冒烟
#: 构建验证，见 ``tests/test_module_manifest.py``）。
_FIND_SPEC = importlib.util.find_spec


def _is_frozen_bundle() -> bool:
    """是否跑在冻结产物里（PyInstaller 等把 ``.py`` 打进归档，磁盘上没有）。"""
    return bool(getattr(sys, "frozen", False))


def module_present(name: str) -> bool:
    """``find_spec(name)`` 是否指向一个**真实存在**的模块（查表，不 import、不执行）。

    ``spec`` 不是 None **不等于**模块存在：``--add-data`` 会把 ``pet/<包>/`` 目录
    建出来，于是 PEP 420 命名空间包也会返回一个 spec——``origin`` 与 ``loader``
    都是 None，``submodule_search_locations`` 指向那个目录，里面根本没有模块代码。
    按「spec 不是 None 就算存在」判，两种判断都会恒真：冻结产物里的入口检查对
    每一份带声明的包都放过（等于没查），可用性探测则把「只剩一份 ``module.toml``
    的目录」当成真模块（no-chat 产物里就是这样）。

    真实模块/包的 spec 一定带 ``origin``（源码路径，或 PYZ 里的冻结路径），命名
    空间包的 ``origin`` 恒为 None——所以判据是「有 spec 且有 origin」。这一处是
    该判据的唯一定义，调用方见 :func:`entry_problems`（冻结产物入口检查）与
    ``pet/__main__._chat_available``（设置进程的 ``include_ai``）。

    冻结产物里它查的是 PYZ 模块表：``entry`` 已被形状层限死为 ``pet.<包名>``
    （见 :func:`_entry_shape_problems`），父包只有 ``pet``，而装载器自己就住在
    ``pet`` 包里——``pet`` 必然已在 ``sys.modules``，于是 ``find_spec`` 不会为了
    查这个点号路径去导入任何东西。
    """
    try:
        spec = _FIND_SPEC(name)
    except (ImportError, ValueError, AttributeError):
        return False
    return spec is not None and spec.origin is not None


def entry_problems(manifest: ModuleManifest, root: str | Path) -> tuple[str, ...]:
    """校验 ``entry`` 指向的模块真实存在（**绝不 import**）。

    ``root`` 是包根（``pet/``），``entry`` 必须是它下面的**直接子模块**：
    ``pet.weather`` 对应 ``<root>/weather/__init__.py`` 或 ``<root>/weather.py``。
    多级路径（``pet.weather.child``）在形状层就被拒——冻结环境查表用的
    ``find_spec`` 会先导入中间父包、执行它的 ``__init__``，「绝不 import」的承诺
    在那种形态下无法兑现（见 :func:`_entry_shape_problems`）。

    冻结产物里 ``pet/weather/__init__.py`` 只存在于 PYZ 归档，磁盘上最多有
    ``--add-data`` 带进来的 ``module.toml``——这时候查磁盘会把每一份声明都判成坏
    声明，``import pet.features`` 直接抛错、应用起不来。所以冻结环境改查冻结模块表。
    """
    root = Path(root)
    shape = _entry_shape_problems(manifest.entry)
    if shape:  # 手工构造的 manifest 也走这条：``pet.D:/x/y`` 不能绕到包根之外
        return tuple(shape)
    parts = manifest.entry.split(".")
    if parts[0] != root.name:
        return (f"entry {manifest.entry!r} 不在 {root.name} 包下（必须以 {root.name}. 开头）",)
    if _is_frozen_bundle():
        if module_present(manifest.entry):
            return ()
        return (
            f"entry {manifest.entry!r} 不在冻结产物的模块表里"
            f"（构建脚本漏了 {manifest.entry.rsplit('.', 1)[-1]} 这个模块，或没有任何代码引用它）",
        )
    package = root.joinpath(*parts[1:])
    if (package / "__init__.py").is_file() or package.with_suffix(".py").is_file():
        return ()
    return (f"entry {manifest.entry!r} 找不到对应模块（{package} 既不是包也不是模块文件）",)


def discover(root: str | Path) -> tuple[ModuleManifest, ...]:
    """扫描 ``<root>/<包>/module.toml``，返回声明表（按目录名排序，顺序确定）。

    两件事：形状校验（:func:`parse_manifest`）与入口存在性
    （:func:`entry_problems`）。任何问题聚合进一个 :class:`ModuleManifestError`
    抛出——装载期宁可启动失败，也不要让一份写坏的声明变成运行期的「点了没反应」。

    **扫描根不可逃逸**：每个候选文件的真实路径（``resolve()``）必须还在 ``root``
    里面。``glob`` 会穿过 junction/符号链接，``pet/<包>`` 指向外面时读到的就是
    ``pet/`` 之外的声明——「没有外部插件搜索路径」这条边界靠它守住。

    **id 唯一性不需要单独检测**：``parse_manifest`` 要求 ``id`` 等于所在目录名，
    同一根目录下不可能有两个同名目录，所以 id 撞车只能来自「id 与目录名不一致」，
    那条已经被挡住了。

    ``root`` 不存在或没有任何声明时返回空元组（``pet/features.py`` 因此能退回到
    纯静态清单：打包产物没带上 ``module.toml`` 时行为与今天完全一致）。
    """
    root = Path(root)
    if not root.is_dir():
        return ()
    resolved_root = root.resolve()
    problems: list[str] = []
    by_id: dict[str, ModuleManifest] = {}
    for path in sorted(root.glob(f"*/{MANIFEST_NAME}")):
        expected_id = path.parent.name
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if not resolved.is_relative_to(resolved_root):
            problems.append(
                f"{expected_id}/{MANIFEST_NAME}: 真实位置 {resolved} 在扫描根 "
                f"{resolved_root} 之外（junction/符号链接把 pet/ 外的声明带了进来，"
                "装载面不认外部声明）"
            )
            continue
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
        legacy_config_keys=manifest.legacy_config_keys,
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
