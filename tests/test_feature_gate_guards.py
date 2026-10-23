# -*- coding: utf-8 -*-
"""门控守卫两格（4.5.0 B 线尾巴）：逐模块三方对账 + 每 fid 至少一个门控落点。

本文件只读代码、不改门控语义，是两件事的机器化守卫：

**一格：三方对账（全部 16 个模块）。** 原先只有 music 一份
（`test_feature_modules_gating.test_music_menu_action_ids_match_registry_and_template`）
把「features 清单 ↔ 声明 ↔ 实际装配点」对起来，这里把它覆盖到每个模块。三方指：

- **声明层（磁盘原始）**：`pet/<id>/module.toml`，本文件用 ``tomllib`` 直读，
  不经过 `pet.module_manifest`——否则解析器自己的 bug 会同时骗过声明和校验；
- **features 清单（运行期真源）**：`pet.features.FEATURES`（静态回退层
  `STATIC_FEATURES` 必须与它逐字段相同）；
- **实际代码装配点**：`menu_action_ids` → 注册表 `MENU_ACTIONS.ids` + 默认布局
  模板的动作叶子；`config_keys` → 非声明层代码里的字符串字面量；`entry` →
  磁盘上真实存在的模块。

**二格：每 fid 至少一个门控落点。** 遍历 `pet/` 的 AST，按 import 别名解出
「这行真的在调 `pet.feature_activation.is_active`」的调用点（注释/docstring 里
的提及不算），要求每个 feature id 至少有一个字面量落点。落点按层分：``settings``
（设置页投影）与 ``seam``（菜单/服务/窗口/外壳等执行接缝）。非字面量调用只放行
「经 `feature_for_action` 反查模块」那一种（菜单投影），来路不明的变量正是拼错
id 时门控静默失效的样子。

两个口径值得单独说，避免把守卫读成它没保证的事：

- ``config_keys`` 只证明「这个键在代码里有个真的读写点」，**不**证明它有活的
  消费者（死开关另走 AGENTS §15 的 ablation 审计）。
- 点号键（``agent_link.dsh``）在代码里是按字典分段访问的，所以判据是
  「根段与叶段都作为字面量出现过」，不是整串精确匹配；``<id>`` 这类占位符同理
  只影响中间段。

新加一个模块时：它进 `FEATURES` 的那一刻，本文件两格的参数化用例都多一份
实例——没写 module.toml、菜单动作没注册、配置键写错、或者忘了接
`is_active`，任何一格当场红。这正是「新加模块忘了接门控」的现场拦截。
"""
from __future__ import annotations

import ast
import functools
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from pet import module_manifest
from pet.features import (
    BATCH_FIRST,
    BATCH_SECOND,
    BATCH_THIRD,
    BATCH_TOOLS,
    CATEGORY_ORDER,
    DECLARED_FEATURES,
    FEATURES,
    MANIFESTS,
    MENU_LESS_FEATURES,
    STATIC_FEATURES,
    FeatureSpec,
    feature_for_action,
)

#: 仓库根与包根（本文件在 ``tests/`` 下）。
REPO_ROOT = Path(__file__).resolve().parent.parent
PET_ROOT = REPO_ROOT / "pet"
DEFAULT_MENU_TEMPLATE = PET_ROOT / "menu_templates" / "modern-default-v1.json"

#: 声明层自身：它们**写**模块清单，不能同时充当「装配点」的证据——否则一个
#: 只在 features.py 里抄了一遍的配置键会自己证明自己。
_DECLARATION_FILES = frozenset({"pet/features.py", "pet/module_manifest.py"})

#: `pet.feature_activation` 的点号路径（AST 别名解析的锚点）。
_ACTIVATION_MODULE = "pet.feature_activation"

#: 默认布局模板里被当作「模块菜单落点」的节点类型。
_TEMPLATE_ACTION = "action"

#: 已登记的核心菜单动作（**锁定的覆盖基线**，AGENTS §15：覆盖基数必须先锁死，
#: 再加断言）。这些动作不属于任何可停用模块，因此不受模块门控——登记在这里
#: 而不是从注册表现算，就是为了让「新增了一条动作却忘了挂到模块上」当场红：
#: 真值表从注册表推导的话，任何新动作都会自动变成「核心」，守卫就退化成恒真。
#:
#: 加一条**核心**动作 → 在这里补一行（刻意动作）；加一条**模块**动作 → 去
#: 该模块的 `menu_action_ids`（features.py 静态清单 + module.toml 两处）。
CORE_MENU_ACTIONS = frozenset({
    "animations_hub",
    "autostart",
    "character",
    "check_update",
    "clear_spawned_pets",
    "deepseek_web",
    "drag_physics",
    "edge_probe",
    "github_project",
    "golden_spin",
    "hide_pet",
    "modern_settings",
    "no_move",
    "ojingjing",
    "on_top",
    "playback_speed",
    "quark_download",
    "quiet_mode",
    "quit",
    "return_corner",
    "size",
    "spawn_pet",
})


# ---------------------------------------------------------------- 共享扫描（AST）
def _module_name(relative: Path) -> str:
    """``pet/chat/compaction.py`` → ``pet.chat.compaction``（包 ``__init__`` 去掉尾段）。"""
    parts = list(relative.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _pet_sources() -> tuple[Path, ...]:
    return tuple(sorted(PET_ROOT.rglob("*.py")))


@functools.lru_cache(maxsize=1)
def _parsed_sources() -> tuple[tuple[str, ast.Module], ...]:
    """``pet/`` 下每个 ``.py`` 的 ``(相对路径, AST)``（两格守卫共用一次解析）。"""
    parsed = []
    for path in _pet_sources():
        relative = path.relative_to(REPO_ROOT).as_posix()
        parsed.append((relative, ast.parse(path.read_text(encoding="utf-8"))))
    return tuple(parsed)


@functools.lru_cache(maxsize=1)
def _code_literals() -> frozenset[str]:
    """非声明层代码里的全部字符串字面量（AST 取的，注释与 docstring 的散文不算）。"""
    literals: set[str] = set()
    for relative, tree in _parsed_sources():
        if relative in _DECLARATION_FILES:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.add(node.value)
    return frozenset(literals)


def _resolve_import_base(node: ast.ImportFrom, module_name: str) -> str:
    """把 ``from .. import x`` 的相对层级解成绝对包路径（按文件自己的模块名）。"""
    package = module_name.split(".")[:-1]
    if node.level:
        drop = node.level - 1
        package = package[:-drop] if drop else package
        if drop > len(package):
            package = []
    base = list(package)
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _activation_bindings(tree: ast.Module, module_name: str) -> tuple[set[str], set[str]]:
    """该文件里「指向 ``pet.feature_activation``」的本地名：``(模块别名, 函数别名)``。

    只认真的指向门控模块的绑定：``pet/character_packs_page.py`` 自己有一个
    ``_is_active``，按名字匹配会把它误算成门控落点。
    """
    module_aliases: set[str] = set()
    function_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = _resolve_import_base(node, module_name)
            for alias in node.names:
                target = f"{base}.{alias.name}" if base else alias.name
                local = alias.asname or alias.name
                if target == _ACTIVATION_MODULE:
                    module_aliases.add(local)
                elif target == f"{_ACTIVATION_MODULE}.is_active":
                    function_aliases.add(local)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == _ACTIVATION_MODULE:
                    module_aliases.add(alias.asname or alias.name)
    return module_aliases, function_aliases


@dataclass(frozen=True)
class Landing:
    """一处门控落点：真的在代码里查 ``is_active(...)``。"""

    location: str
    feature_id: str
    layer: str
    #: 实参是不是字面量 id。非字面量（``is_active(feature_for_action(a) or "")``）
    #: 无法归属到某个模块，只能校验它走的是「按动作反查模块」那条路。
    literal: bool = True

    def __str__(self) -> str:  # 失败信息里直接可读
        fid = self.feature_id if self.literal else "<按动作反查>"
        return f"{self.location}（{self.layer}，{fid}）"


def _layer_of(relative: str) -> str:
    """落点分层：``settings`` = 设置页投影；``seam`` = 执行接缝（菜单/服务/窗口/外壳）。"""
    name = Path(relative).name
    if name == "modern_settings_dialog.py" or name == "settings.py" or name.startswith("settings_"):
        return "settings"
    return "seam"


def _calls_feature_for_action(node: ast.AST) -> bool:
    """实参子树里有没有 ``feature_for_action(...)``（动态门控的唯一合法来源）。"""
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == "feature_for_action":
                return True
    return False


@dataclass(frozen=True)
class GateScan:
    """两格守卫共用的门控扫描结果（一次 AST 遍历）。"""

    #: 字面量 id → 落点（**含**不存在的 id：那是「写了门控什么都没挡住」）。
    literal: dict[str, tuple[Landing, ...]]
    #: 非字面量调用点（按动作反查那条路）。
    dynamic: tuple[Landing, ...]


@functools.lru_cache(maxsize=1)
def _gate_scan() -> GateScan:
    """扫 ``pet/`` 里所有真的调 ``pet.feature_activation.is_active`` 的位置。

    归属规则：字面量实参按 id 记账；非字面量实参只收「走 ``feature_for_action``
    反查」的那些——``is_active(some_variable)`` 这种既无法归属、又可能是拼错的
    变量，门控静默失效时没有任何症状可查，所以不放行。
    """
    literal: dict[str, list[Landing]] = {}
    dynamic: list[Landing] = []
    for relative, tree in _parsed_sources():
        if relative in _DECLARATION_FILES:
            continue
        module_aliases, function_aliases = _activation_bindings(tree, _module_name(Path(relative)))
        if not module_aliases and not function_aliases:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                if func.id not in function_aliases:
                    continue
            elif isinstance(func, ast.Attribute):
                if func.attr != "is_active" or not isinstance(func.value, ast.Name):
                    continue
                if func.value.id not in module_aliases:
                    continue
            else:
                continue
            location = f"{relative}:{node.lineno}"
            argument = node.args[0] if node.args else None
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                literal.setdefault(argument.value, []).append(
                    Landing(location, argument.value, _layer_of(relative))
                )
            else:
                attributed = argument is not None and _calls_feature_for_action(argument)
                dynamic.append(
                    Landing(
                        location,
                        "" if attributed else "<unattributed>",
                        _layer_of(relative),
                        literal=False,
                    )
                )
    return GateScan(
        literal={fid: tuple(sites) for fid, sites in literal.items()},
        dynamic=tuple(dynamic),
    )


def _landings_for(feature_id: str) -> tuple[Landing, ...]:
    return _gate_scan().literal.get(feature_id, ())


# ---------------------------------------------------------------- 声明层（磁盘原始）
@dataclass(frozen=True)
class RawManifest:
    """一份 ``module.toml`` 的原始内容（``tomllib`` 直读，不经过产品解析器）。"""

    path: Path
    module: dict

    @property
    def feature_id(self) -> str:
        return self.module["id"]

    def spec_fields(self) -> dict:
        """按 :class:`FeatureSpec` 的字段名取出声明值（缺省键用 schema 默认）。"""
        return {
            "name": self.module["name"],
            "desc": self.module["desc"],
            "category": self.module["category"],
            "search_aliases": tuple(self.module.get("search_aliases", ())),
            "requires": tuple(self.module.get("requires", ())),
            "optional_deps": tuple(self.module.get("optional_deps", ())),
            "menu_action_ids": tuple(self.module.get("menu_action_ids", ())),
            "config_keys": tuple(self.module.get("config_keys", ())),
            "needs_network": self.module.get("needs_network", False),
            "needs_paid": self.module.get("needs_paid", False),
            "needs_external_process": self.module.get("needs_external_process", False),
            "batch": self.module["batch"],
            "entry_names": tuple(self.module.get("entry_names", ())),
        }

    def differences(self, spec: FeatureSpec) -> list[str]:
        """与 features 清单逐字段比对，返回人可读的差异（空 = 一致）。"""
        diffs = []
        for name, declared in self.spec_fields().items():
            actual = getattr(spec, name)
            if actual != declared:
                diffs.append(f"{name}: 声明 {declared!r} / 清单 {actual!r}")
        return diffs


@functools.lru_cache(maxsize=1)
def _raw_manifests() -> dict[str, RawManifest]:
    """``feature id → 原始声明``；一个 id 只允许一份（重复在下面用例里报）。"""
    found: dict[str, RawManifest] = {}
    for path in sorted(PET_ROOT.glob(f"*/{module_manifest.MANIFEST_NAME}")):
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        manifest = RawManifest(path=path, module=data["module"])
        found.setdefault(manifest.feature_id, manifest)
    return found


@functools.lru_cache(maxsize=1)
def _manifest_paths() -> tuple[Path, ...]:
    return tuple(sorted(PET_ROOT.glob(f"*/{module_manifest.MANIFEST_NAME}")))


@functools.lru_cache(maxsize=1)
def _default_menu_template() -> dict:
    return json.loads(DEFAULT_MENU_TEMPLATE.read_text(encoding="utf-8"))


def _template_action_ids(nodes=None) -> set[str]:
    nodes = _default_menu_template()["nodes"] if nodes is None else nodes
    found: set[str] = set()
    for node in nodes:
        if node.get("type") == _TEMPLATE_ACTION and node.get("id"):
            found.add(node["id"])
        found |= _template_action_ids(node.get("children", ()))
    return found


def _config_key_assembly_point(key: str, literals: frozenset[str]) -> bool:
    """该配置键在非声明层代码里有没有落点。

    点号键（``agent_link.dsh`` / ``chat.providers.<id>.vision_model``）在代码里
    是按字典分段访问的，整串不会作为字面量出现；判据退一步为「根段与叶段都
    作为字面量出现过」。占位符（``<id>``）只影响中间段，规则不变。
    """
    if key in literals:
        return True
    if "." not in key:
        return False
    segments = key.split(".")
    return segments[0] in literals and segments[-1] in literals


# ---------------------------------------------------------------- 一格：三方对账
def test_declaration_layer_covers_every_module_exactly_once():
    """声明层的覆盖基数：每个模块恰好一份 module.toml，目录名 = id。"""
    paths = _manifest_paths()
    assert len(paths) == len(FEATURES), (
        f"module.toml 份数 {len(paths)} 与模块数 {len(FEATURES)} 不一致："
        f"{[p.parent.name for p in paths]}"
    )
    for path in paths:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        assert data["module"]["id"] == path.parent.name, (
            f"{path}：声明 id 与所在目录名不一致（AGENTS「声明放在拥有它的包里」）"
        )
    assert set(_raw_manifests()) == set(FEATURES)


def test_product_loader_reads_the_same_declarations():
    """产品装载器的结果 == 磁盘原始声明（防止解析器自己吞键/填默认值）。"""
    raw = _raw_manifests()
    assert set(DECLARED_FEATURES) == set(raw)
    assert len(MANIFESTS) == len(raw)
    for feature_id, manifest in raw.items():
        declared = DECLARED_FEATURES[feature_id]
        assert manifest.differences(declared) == [], feature_id
    # 运行期真源就是声明层建出来的对象（静态层只做回退），与 music 那份对账同一口径
    for feature_id in raw:
        assert FEATURES[feature_id] is DECLARED_FEATURES[feature_id], feature_id


def test_static_table_is_a_pure_fallback_layer():
    """静态清单只剩回退角色：id 集合与字段都与声明层完全一致，不是「至少这些」。"""
    assert set(STATIC_FEATURES) == set(DECLARED_FEATURES) == set(FEATURES)
    for feature_id, static in STATIC_FEATURES.items():
        diffs = module_manifest.spec_differences(static, FEATURES[feature_id])
        assert not diffs, f"{feature_id}: 静态清单与运行期表不一致——{list(diffs)}"


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_declaration_matches_features_list_field_by_field(feature_id):
    """清单 ↔ 声明：逐字段一致（谁飘了都指名字段与两边取值）。"""
    raw = _raw_manifests()[feature_id]
    diffs = raw.differences(FEATURES[feature_id])
    assert diffs == [], f"{raw.path}: {diffs}"


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_menu_actions_are_declared_registered_and_laid_out(feature_id):
    """清单 ↔ 声明 ↔ 装配点：菜单动作三方一致。

    三处是：`FEATURES[id].menu_action_ids`（= 声明）、注册表
    `MENU_ACTIONS.ids`、默认布局模板的动作叶子。任何一处漂移都会让「模块停了
    但某条动作还在菜单里」或者反过来——菜单投影正是按 `feature_for_action`
    反查模块来过滤的，这里就是那份数据的对账。
    """
    from pet.context_menus.registry import MENU_ACTIONS

    declared = FEATURES[feature_id].menu_action_ids
    template_ids = _template_action_ids()
    for action_id in declared:
        assert action_id in MENU_ACTIONS.ids, f"{feature_id}: 动作 {action_id} 没在注册表里注册"
        assert feature_for_action(action_id) == feature_id, (
            f"{feature_id}: 动作 {action_id} 反查到了 {feature_for_action(action_id)!r}"
        )
        assert action_id in template_ids, f"{feature_id}: 动作 {action_id} 不在默认布局模板里"


def test_menuless_modules_are_a_declared_whitelist():
    """没有菜单动作的模块必须是 `MENU_LESS_FEATURES` 里点过名的那几个。

    这条防的是「新模块忘了登记菜单动作」被当成正常：动作清单为空时上面的
    三方对账会空转通过，只有白名单能让它显形。
    """
    actual = {feature_id for feature_id, spec in FEATURES.items() if not spec.menu_action_ids}
    assert actual == set(MENU_LESS_FEATURES), (
        f"无菜单动作的模块是 {sorted(actual)}，白名单登记的是 {sorted(MENU_LESS_FEATURES)}"
    )


def test_every_registered_menu_action_is_gated_or_core():
    """反向：每条注册动作要么挂在某个模块上（受门控），要么在核心基线里。

    漏挂的模块动作 = 模块停用后动作还在、点了没反应；漏登记的核心动作 = 有人
    新增动作时被迫做一次显式决定（补基线或补模块）。
    """
    from pet.context_menus.registry import MENU_ACTIONS

    claimed: dict[str, str] = {}
    duplicates: list[str] = []
    for spec in FEATURES.values():
        for action_id in spec.menu_action_ids:
            if action_id in claimed:
                duplicates.append(f"{action_id}: {claimed[action_id]} 与 {spec.id} 都声明了")
            claimed[action_id] = spec.id
    assert duplicates == []
    unclaimed = set(MENU_ACTIONS.ids) - set(claimed) - set(CORE_MENU_ACTIONS)
    assert unclaimed == set(), (
        f"注册表里这些动作既不属于任何模块、也不在核心基线里：{sorted(unclaimed)}"
        "（模块动作挂 menu_action_ids；核心动作补 CORE_MENU_ACTIONS）"
    )
    stale = set(CORE_MENU_ACTIONS) & set(claimed)
    assert stale == set(), f"核心基线里这些动作已经被模块认领了：{sorted(stale)}"
    gone = set(CORE_MENU_ACTIONS) - set(MENU_ACTIONS.ids)
    assert gone == set(), f"核心基线里这些动作已经不在注册表里：{sorted(gone)}"


def test_default_layout_has_no_orphan_actions():
    """默认布局模板里的动作叶子全部是注册表里的动作（没有写错的节点）。"""
    from pet.context_menus.registry import MENU_ACTIONS

    orphans = _template_action_ids() - set(MENU_ACTIONS.ids)
    assert orphans == set(), f"默认布局里有未注册的动作：{sorted(orphans)}"


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_config_keys_have_a_code_assembly_point(feature_id):
    """清单 ↔ 声明 ↔ 装配点：每个配置键在非声明层代码里有个真的读写点。

    保证的是「键存在且被代码碰过」，**不**保证它有活消费者（死开关另走
    AGENTS §15 的 ablation 审计）。点号键按根段+叶段判，见
    :func:`_config_key_assembly_point`。
    """
    literals = _code_literals()
    missing = [
        key
        for key in FEATURES[feature_id].config_keys
        if not _config_key_assembly_point(key, literals)
    ]
    assert missing == [], (
        f"{feature_id}: 这些配置键在代码里没有任何落点（清单里有、代码里没有）：{missing}"
    )


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_manifest_entry_points_at_a_real_module(feature_id):
    """装配点：``entry`` 是两段点号路径，且指向磁盘上真实存在的模块/包。"""
    raw = _raw_manifests()[feature_id]
    entry = raw.module["entry"]
    assert entry.count(".") == 1, (
        f"{feature_id}: entry {entry!r} 不是 pet.<包名> 两段路径"
        "（嵌套入口会先执行父包 __init__，见 pet/module_manifest.py 头）"
    )
    scope, package = entry.split(".")
    assert scope == "pet", f"{feature_id}: entry {entry!r} 不在 pet/ 下"
    package_dir = PET_ROOT / package
    assert (package_dir / "__init__.py").is_file() or (PET_ROOT / f"{package}.py").is_file(), (
        f"{feature_id}: entry {entry!r} 在磁盘上不存在"
    )


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_declaration_fields_are_in_registered_vocabulary(feature_id):
    """分组/批次/依赖都在册（拼错的分组会把卡片排到末尾，拼错的依赖会让模块不可用）。"""
    spec = FEATURES[feature_id]
    assert spec.category in CATEGORY_ORDER, f"{feature_id}: 未登记的分组 {spec.category!r}"
    assert spec.batch in (BATCH_FIRST, BATCH_SECOND, BATCH_THIRD, BATCH_TOOLS), (
        f"{feature_id}: 未知批次 {spec.batch!r}"
    )
    for dep in spec.requires + spec.optional_deps:
        assert dep in FEATURES, f"{feature_id}: 依赖不存在的模块 {dep!r}"
        assert dep != feature_id, f"{feature_id}: 依赖了自己"


# ---------------------------------------------------------------- 二格：门控落点
@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_every_feature_has_a_gate_landing(feature_id):
    """每个 feature id 至少有一个真实门控落点。

    新加模块忘了接门控 → 这里当场红：参数表来自 `FEATURES`，模块一进清单就
    多一份实例，而 `pet/` 里没有任何 `is_active("<它>")`。
    """
    landings = _landings_for(feature_id)
    assert landings, (
        f"{feature_id}: 代码里没有任何 is_active({feature_id!r}) 门控落点——"
        "模块可以被停用却仍然存在"
    )


def test_gate_landing_coverage_covers_every_feature():
    """覆盖基数锁死：被门控的 id 集合 == 模块清单（不多不少）。

    多出来的（`is_active("typo")`）今天不会报错也不会生效（未知 id 恒 True），
    属于最隐蔽的一类失效：写了门控、什么都没挡住。
    """
    gated = set(_gate_scan().literal)
    assert gated == set(FEATURES), (
        f"模块清单里有门控落点缺失的：{sorted(set(FEATURES) - gated)}；"
        f"代码里门控了不存在的 id：{sorted(gated - set(FEATURES))}"
    )


def test_gate_landings_never_name_an_unknown_feature():
    """任何字面量门控调用的 id 都必须是真模块（拼错的 id 是静默失效）。"""
    unknown = sorted(set(_gate_scan().literal) - set(FEATURES))
    assert unknown == [], f"这些 is_active 调用的 id 不在模块清单里（恒真、等于没接门控）：{unknown}"


def test_dynamic_gate_calls_go_through_the_menu_projection():
    """非字面量门控必须按动作反查模块，不能是来路不明的变量。

    ``is_active(feature_for_action(a) or "")``（注册表投影）是唯一合法的动态
    形态：它把「动作 → 模块」的归属交给清单，三方对账那格逐条验证这份归属。
    ``is_active(some_local)`` 既无法归属、拼错变量也没有症状——门控照样静默失效。
    """
    unattributed = [str(site) for site in _gate_scan().dynamic if site.feature_id != ""]
    assert unattributed == [], (
        f"这些 is_active 调用的实参无法归属到模块：{unattributed}"
        "（用字面量 id，或经 feature_for_action 反查）"
    )


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_gate_reaches_past_the_settings_projection(feature_id):
    """除设置页投影外，模块至少有一条执行接缝或菜单投影的落点。

    只有设置层落点的模块，停用后只影响「设置页不显示」，运行期照旧——那不是
    门控。菜单投影（`registry.available_ids` 按 `feature_for_action` 反查）算
    一条真实门控：声明了菜单动作的模块，动作在模块停用时整体从可用集里消失。
    """
    seam_landings = [site for site in _landings_for(feature_id) if site.layer == "seam"]
    if seam_landings:
        return
    assert FEATURES[feature_id].menu_action_ids, (
        f"{feature_id}: 只有设置页投影落点，且没有菜单动作——停用后没有执行层拦截"
    )
