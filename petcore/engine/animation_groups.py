"""素材/动画菜单分组与显示别名引擎（纯标准库 + contracts，零 Qt、零 IO）。

只负责「播放动画」菜单的组织与展示映射，**永不修改**原始素材文件名、
``GraphType`` 语义或自动行为策略；``AnimationPolicy.manual_allowed`` 始终
先于分组执行，禁用动画绝不会被自定义分组重新暴露。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..contracts.content import AnimationSpec
from ..contracts.enums import GraphType
from .animation_policy import AnimationPolicy
from .catalog import GraphCatalog

ANIMATION_GROUPS_SCHEMA_VERSION = 1

#: 默认前缀分组参数：与原有 ``menu_actions.py`` 逐位一致。
DEFAULT_PREFIX_THRESHOLD = 20
DEFAULT_PREFIX_MIN_ITEMS = 4
DEFAULT_PREFIX_MIN_LEN = 2
DEFAULT_PREFIX_MAX_LEN = 6

MAX_ALIAS_LEN = 40
MAX_LABEL_LEN = 40
MAX_GROUP_ID_LEN = 64
MAX_GROUPS_PER_CATEGORY = 64
MAX_PINNED_GROUPS = 32
MAX_ITEMS_PER_GROUP = 500
MAX_RULES_PER_GROUP = 64

VALID_CATEGORY_MODES = ("auto", "flat", "prefix", "custom")
VALID_UNGROUPED_MODES = ("other", "flat", "auto_prefix", "hide")

#: 标准播放动画分类（顺序与现有右键菜单完全一致）。
STANDARD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("idle", "待机"),
    ("turn", "转向"),
    ("move", "移动"),
    ("click", "点击回应"),
    ("drag", "拖拽/悬起"),
    ("touch_head", "摸头"),
    ("say", "说话"),
    ("sleep", "睡觉"),
    ("startup", "启动"),
    ("work", "工作"),
    ("raised_dynamic", "悬空/抛掷"),
    ("random", "随机动作"),
)

STANDARD_CATEGORY_LABELS: dict[str, str] = dict(STANDARD_CATEGORIES)
STANDARD_CATEGORY_IDS: frozenset[str] = frozenset(STANDARD_CATEGORY_LABELS)
EVENT_GROUP_LABELS: dict[str, str] = {"balance": "余额"}


@dataclass(frozen=True, slots=True)
class ValidationResult:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    normalized: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "normalized": self.normalized,
        }


@dataclass(frozen=True, slots=True)
class ResolvedActionEntry:
    name: str
    label: str

    def as_dict(self) -> dict[str, Any]:
        return {"type": "action", "name": self.name, "label": self.label}


@dataclass(frozen=True, slots=True)
class ResolvedSubgroupEntry:
    id: str
    label: str
    items: tuple[ResolvedActionEntry, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "type": "subgroup",
            "id": self.id,
            "label": self.label,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True, slots=True)
class ResolvedMenuSection:
    id: str
    kind: str  # "pinned" | "category" | "event"
    label: str
    entries: tuple[ResolvedActionEntry | ResolvedSubgroupEntry, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "entries": [entry.as_dict() for entry in self.entries],
        }


@dataclass(frozen=True, slots=True)
class ResolvedAnimationMenu:
    sections: tuple[ResolvedMenuSection, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"sections": [section.as_dict() for section in self.sections]}

    def effective_paths(self) -> dict[str, list[str]]:
        """每个动画名在「播放动画」菜单里的所有实际路径。"""
        paths: dict[str, list[str]] = {}
        for section in self.sections:
            for entry in section.entries:
                if isinstance(entry, ResolvedSubgroupEntry):
                    for item in entry.items:
                        paths.setdefault(item.name, []).append(
                            f"{section.label} / {entry.label} / {item.label}"
                        )
                else:
                    paths.setdefault(entry.name, []).append(
                        f"{section.label} / {entry.label}"
                    )
        return paths


def _unique_names(names: Iterable[object]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in names or ():
        name = str(raw or "").strip()
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def _clean_text(value: object, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _clamp_int(value: object, default: int, low: int, high: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def name_prefix(
    name: str,
    *,
    prefix_min: int = DEFAULT_PREFIX_MIN_LEN,
    prefix_max: int = DEFAULT_PREFIX_MAX_LEN,
) -> str | None:
    """取第一个 ``-``/``_``/空格前的 2–6 字前缀；没有分隔符就不分组。"""
    text = str(name or "")
    end = len(text)
    for separator in ("-", "_", " "):
        index = text.find(separator)
        if index > 0:
            end = min(end, index)
    if end == len(text) or not prefix_min <= end <= prefix_max:
        return None
    return text[:end]


def group_names_by_prefix(
    names: Sequence[str],
    *,
    min_items: int = DEFAULT_PREFIX_MIN_ITEMS,
    prefix_min: int = DEFAULT_PREFIX_MIN_LEN,
    prefix_max: int = DEFAULT_PREFIX_MAX_LEN,
) -> list[tuple[str, list[str] | None]]:
    """按前缀分组；凑不够数量或前缀不合规的项保持平铺。"""
    buckets: dict[str, list[str]] = {}
    for name in names:
        prefix = name_prefix(name, prefix_min=prefix_min, prefix_max=prefix_max)
        if prefix is not None:
            buckets.setdefault(prefix, []).append(name)
    grouped = {
        prefix: items for prefix, items in buckets.items() if len(items) >= min_items
    }
    ordered: list[tuple[str, list[str] | None]] = []
    emitted: set[str] = set()
    for name in names:
        prefix = name_prefix(name, prefix_min=prefix_min, prefix_max=prefix_max)
        if prefix in grouped:
            if prefix in emitted:
                continue
            emitted.add(prefix)
            ordered.append((prefix, grouped[prefix]))
            continue
        ordered.append((name, None))
    return ordered


def default_prefix_group(
    names: Sequence[str],
    *,
    threshold: int = DEFAULT_PREFIX_THRESHOLD,
    min_items: int = DEFAULT_PREFIX_MIN_ITEMS,
    prefix_min: int = DEFAULT_PREFIX_MIN_LEN,
    prefix_max: int = DEFAULT_PREFIX_MAX_LEN,
) -> list[tuple[str, list[str] | None]]:
    unique = _unique_names(names)
    if len(unique) > threshold:
        return group_names_by_prefix(
            unique,
            min_items=min_items,
            prefix_min=prefix_min,
            prefix_max=prefix_max,
        )
    return [(name, None) for name in unique]


def empty_character_plan() -> dict[str, Any]:
    return {
        "aliases": {},
        "category_order": [],
        "category_labels": {},
        "hidden_categories": [],
        "pinned_groups": [],
        "categories": {},
    }


def is_empty_plan(plan: Mapping[str, Any] | None) -> bool:
    if not isinstance(plan, Mapping):
        return True
    return not any(
        bool(plan.get(key))
        for key in (
            "aliases",
            "category_order",
            "category_labels",
            "hidden_categories",
            "pinned_groups",
            "categories",
        )
    )


def _valid_category_id(category_id: str) -> bool:
    if category_id in STANDARD_CATEGORY_IDS:
        return True
    return category_id.startswith("event:") and len(category_id) > len("event:")


def _normalize_group(
    raw: Any,
    *,
    context: str,
    errors: list[str],
    warnings: list[str],
    seen_ids: set[str],
    available_names: set[str] | None,
    allow_rules: bool,
) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{context} 必须是对象")
        return None
    group_id = _clean_text(raw.get("id"), MAX_GROUP_ID_LEN)
    if not group_id:
        errors.append(f"{context}.id 不能为空")
        return None
    if group_id in seen_ids:
        errors.append(f"{context}.id 重复：{group_id}")
        return None
    seen_ids.add(group_id)

    label = _clean_text(raw.get("label"), MAX_LABEL_LEN)
    if not label:
        errors.append(f"{context}({group_id}).label 不能为空")
        return None

    raw_items = raw.get("items", [])
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        errors.append(f"{context}({group_id}).items 必须是数组")
        return None
    items = _unique_names(raw_items)[:MAX_ITEMS_PER_GROUP]
    if available_names is not None:
        for item_name in items:
            if item_name not in available_names:
                warnings.append(f"{context}({group_id}) 引用了当前角色不存在的动画：{item_name}")

    result: dict[str, Any] = {"id": group_id, "label": label, "items": items}
    if allow_rules:
        for rule_key in ("match_prefixes", "match_keywords"):
            raw_rule = raw.get(rule_key, [])
            if raw_rule is None:
                raw_rule = []
            if not isinstance(raw_rule, list):
                errors.append(f"{context}({group_id}).{rule_key} 必须是数组")
                return None
            cleaned_rules = _unique_names(raw_rule)[:MAX_RULES_PER_GROUP]
            if cleaned_rules:
                result[rule_key] = cleaned_rules
    return result


def validate_character_plan(
    raw: Any,
    *,
    available_names: Iterable[str] | None = None,
    known_categories: Iterable[str] | None = None,
) -> ValidationResult:
    """校验并规范化单角色的自定义素材分组方案。"""
    if raw is None:
        return ValidationResult(True, (), (), empty_character_plan())
    if not isinstance(raw, Mapping):
        return ValidationResult(False, ("角色分组配置必须是 JSON 对象",), (), empty_character_plan())

    errors: list[str] = []
    warnings: list[str] = []
    avail_set = set(available_names) if available_names is not None else None
    cat_set = set(known_categories) if known_categories is not None else None

    known_top_keys = {
        "aliases",
        "category_order",
        "category_labels",
        "hidden_categories",
        "pinned_groups",
        "categories",
    }
    for key in raw:
        if str(key) not in known_top_keys:
            warnings.append(f"忽略未知字段：{key}")

    # aliases
    aliases: dict[str, str] = {}
    raw_aliases = raw.get("aliases", {})
    if raw_aliases is None:
        raw_aliases = {}
    if not isinstance(raw_aliases, Mapping):
        errors.append("aliases 必须是对象（动画名 -> 显示别名）")
    else:
        for key, value in raw_aliases.items():
            anim_name = str(key or "").strip()
            alias = _clean_text(value, MAX_ALIAS_LEN)
            if not anim_name or not alias:
                continue
            aliases[anim_name] = alias
            if avail_set is not None and anim_name not in avail_set:
                warnings.append(f"aliases 引用了当前角色不存在的动画：{anim_name}")

    # category_order
    category_order: list[str] = []
    raw_order = raw.get("category_order", [])
    if raw_order is None:
        raw_order = []
    if not isinstance(raw_order, list):
        errors.append("category_order 必须是字符串数组")
    else:
        for item in _unique_names(raw_order):
            if not _valid_category_id(item):
                warnings.append(f"category_order 含未知分类：{item}")
                continue
            if cat_set is not None and item not in cat_set:
                warnings.append(f"category_order 中的分类在当前角色下暂无素材：{item}")
            category_order.append(item)

    # category_labels
    category_labels: dict[str, str] = {}
    raw_labels = raw.get("category_labels", {})
    if raw_labels is None:
        raw_labels = {}
    if not isinstance(raw_labels, Mapping):
        errors.append("category_labels 必须是对象（分类 id -> 显示名）")
    else:
        for key, value in raw_labels.items():
            cat_id = str(key or "").strip()
            label = _clean_text(value, MAX_LABEL_LEN)
            if not cat_id or not label:
                continue
            if not _valid_category_id(cat_id):
                warnings.append(f"category_labels 含未知分类：{cat_id}")
                continue
            category_labels[cat_id] = label

    # hidden_categories
    hidden_categories: list[str] = []
    raw_hidden = raw.get("hidden_categories", [])
    if raw_hidden is None:
        raw_hidden = []
    if not isinstance(raw_hidden, list):
        errors.append("hidden_categories 必须是字符串数组")
    else:
        for item in _unique_names(raw_hidden):
            if not _valid_category_id(item):
                warnings.append(f"hidden_categories 含未知分类：{item}")
                continue
            hidden_categories.append(item)

    # pinned_groups
    pinned_groups: list[dict[str, Any]] = []
    raw_pinned = raw.get("pinned_groups", [])
    if raw_pinned is None:
        raw_pinned = []
    if not isinstance(raw_pinned, list):
        errors.append("pinned_groups 必须是数组")
    else:
        seen_pinned: set[str] = set()
        for index, entry in enumerate(raw_pinned[:MAX_PINNED_GROUPS]):
            normalized_group = _normalize_group(
                entry,
                context=f"pinned_groups[{index}]",
                errors=errors,
                warnings=warnings,
                seen_ids=seen_pinned,
                available_names=avail_set,
                allow_rules=False,
            )
            if normalized_group is not None:
                pinned_groups.append(normalized_group)
        if len(raw_pinned) > MAX_PINNED_GROUPS:
            warnings.append(f"pinned_groups 超过上限 {MAX_PINNED_GROUPS}，已截断")

    # categories
    categories: dict[str, dict[str, Any]] = {}
    raw_categories = raw.get("categories", {})
    if raw_categories is None:
        raw_categories = {}
    if not isinstance(raw_categories, Mapping):
        errors.append("categories 必须是对象")
    else:
        for key, rule in raw_categories.items():
            cat_id = str(key or "").strip()
            if not _valid_category_id(cat_id):
                errors.append(f"未知分类 id：{cat_id!r}")
                continue
            if not isinstance(rule, Mapping):
                errors.append(f"categories.{cat_id} 必须是对象")
                continue
            mode = str(rule.get("mode") or "auto").strip().lower()
            if mode not in VALID_CATEGORY_MODES:
                errors.append(
                    f"categories.{cat_id}.mode 无效：{mode!r}（可选：{', '.join(VALID_CATEGORY_MODES)}）"
                )
                continue
            ungrouped = str(rule.get("ungrouped") or "other").strip().lower()
            if ungrouped not in VALID_UNGROUPED_MODES:
                errors.append(
                    f"categories.{cat_id}.ungrouped 无效：{ungrouped!r}"
                    f"（可选：{', '.join(VALID_UNGROUPED_MODES)}）"
                )
                continue
            ungrouped_label = _clean_text(rule.get("ungrouped_label") or "其他", MAX_LABEL_LEN) or "其他"
            entry: dict[str, Any] = {"mode": mode}
            if mode == "prefix":
                entry["threshold"] = _clamp_int(rule.get("threshold"), DEFAULT_PREFIX_THRESHOLD, 0, 500)
                entry["min_items"] = _clamp_int(rule.get("min_items"), DEFAULT_PREFIX_MIN_ITEMS, 2, 50)
                entry["prefix_min"] = _clamp_int(rule.get("prefix_min"), DEFAULT_PREFIX_MIN_LEN, 1, 16)
                entry["prefix_max"] = _clamp_int(
                    rule.get("prefix_max"),
                    DEFAULT_PREFIX_MAX_LEN,
                    entry["prefix_min"],
                    24,
                )
            elif mode == "custom":
                entry["ungrouped"] = ungrouped
                entry["ungrouped_label"] = ungrouped_label
                raw_groups = rule.get("groups", [])
                if raw_groups is None:
                    raw_groups = []
                if not isinstance(raw_groups, list):
                    errors.append(f"categories.{cat_id}.groups 必须是数组")
                    continue
                seen_groups: set[str] = set()
                seen_assigned: set[str] = set()
                cleaned_groups: list[dict[str, Any]] = []
                for idx, group_raw in enumerate(raw_groups[:MAX_GROUPS_PER_CATEGORY]):
                    normalized_group = _normalize_group(
                        group_raw,
                        context=f"categories.{cat_id}.groups[{idx}]",
                        errors=errors,
                        warnings=warnings,
                        seen_ids=seen_groups,
                        available_names=avail_set,
                        allow_rules=True,
                    )
                    if normalized_group is None:
                        continue
                    for item_name in normalized_group["items"]:
                        if item_name in seen_assigned:
                            warnings.append(
                                f"categories.{cat_id} 中动画「{item_name}」出现在多个分组，将归入首个分组"
                            )
                        else:
                            seen_assigned.add(item_name)
                    cleaned_groups.append(normalized_group)
                if len(raw_groups) > MAX_GROUPS_PER_CATEGORY:
                    warnings.append(
                        f"categories.{cat_id}.groups 超过上限 {MAX_GROUPS_PER_CATEGORY}，已截断"
                    )
                entry["groups"] = cleaned_groups
            categories[cat_id] = entry

    normalized = {
        "aliases": aliases,
        "category_order": category_order,
        "category_labels": category_labels,
        "hidden_categories": hidden_categories,
        "pinned_groups": pinned_groups,
        "categories": categories,
    }
    return ValidationResult(
        ok=not errors,
        errors=tuple(errors),
        warnings=tuple(warnings),
        normalized=normalized,
    )


def normalize_character_plan(raw: Any) -> dict[str, Any]:
    """容错归一化：坏字段被丢弃，永远返回可安全消费的结构。"""
    result = validate_character_plan(raw)
    return result.normalized


def normalize_document(raw: Any) -> dict[str, Any]:
    """归一化完整的 ``animation-groups.json`` 文档。"""
    characters: dict[str, dict[str, Any]] = {}
    if isinstance(raw, Mapping) and isinstance(raw.get("characters"), Mapping):
        for char_id, plan in raw["characters"].items():
            clean_id = str(char_id or "").strip()
            if not clean_id:
                continue
            normalized = normalize_character_plan(plan)
            if not is_empty_plan(normalized):
                characters[clean_id] = normalized
    return {
        "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
        "characters": characters,
    }


def _visible_names_map(
    catalog: GraphCatalog, policy: AnimationPolicy
) -> tuple[dict[str, list[AnimationSpec]], set[str]]:
    by_name: dict[str, list[AnimationSpec]] = {}
    for spec in getattr(catalog, "animations", ()) or ():
        by_name.setdefault(spec.name, []).append(spec)
    allowed = {
        name
        for name, specs in by_name.items()
        if any(policy.manual_allowed(spec) for spec in specs)
    }
    return by_name, allowed


def raw_category_buckets(catalog: GraphCatalog) -> list[tuple[str, str, list[str]]]:
    """按与旧右键菜单完全一致的语义抽取当前角色的全部动画分类桶。"""
    buckets: list[tuple[str, str, list[str]]] = [
        ("idle", "待机", _unique_names(catalog.names_for(GraphType.IDEL))),
        (
            "turn",
            "转向",
            _unique_names(
                spec.name
                for spec in catalog.specs_for(GraphType.MOVE)
                if spec.locate == "in_place"
            ),
        ),
        (
            "move",
            "移动",
            _unique_names(
                spec.name
                for spec in catalog.specs_for(GraphType.MOVE)
                if spec.locate != "in_place"
            ),
        ),
        ("click", "点击回应", _unique_names(catalog.names_for(GraphType.TOUCH_BODY))),
        (
            "drag",
            "拖拽/悬起",
            _unique_names(
                list(catalog.names_for(GraphType.RAISED_STATIC))
                + list(catalog.names_for(GraphType.RAISED_DYNAMIC))
            ),
        ),
    ]
    for cat_id, graph, label in (
        ("touch_head", GraphType.TOUCH_HEAD, "摸头"),
        ("say", GraphType.SAY, "说话"),
        ("sleep", GraphType.SLEEP, "睡觉"),
        ("startup", GraphType.STARTUP, "启动"),
        ("work", GraphType.WORK, "工作"),
        ("raised_dynamic", GraphType.RAISED_DYNAMIC, "悬空/抛掷"),
    ):
        buckets.append((cat_id, label, _unique_names(catalog.names_for(graph))))
    buckets.append(("random", "随机动作", _unique_names(catalog.names_for(GraphType.DEFAULT))))
    for group in catalog.event_groups():
        buckets.append(
            (
                f"event:{group}",
                f"事件·{EVENT_GROUP_LABELS.get(group, group)}",
                _unique_names(catalog.event_names(group)),
            )
        )
    return buckets


def _action_entry(name: str, aliases: Mapping[str, str]) -> ResolvedActionEntry:
    return ResolvedActionEntry(name=name, label=str(aliases.get(name) or name))


def _resolve_prefix_entries(
    names: Sequence[str],
    aliases: Mapping[str, str],
    *,
    threshold: int = DEFAULT_PREFIX_THRESHOLD,
    min_items: int = DEFAULT_PREFIX_MIN_ITEMS,
    prefix_min: int = DEFAULT_PREFIX_MIN_LEN,
    prefix_max: int = DEFAULT_PREFIX_MAX_LEN,
) -> tuple[ResolvedActionEntry | ResolvedSubgroupEntry, ...]:
    grouped = default_prefix_group(
        names,
        threshold=threshold,
        min_items=min_items,
        prefix_min=prefix_min,
        prefix_max=prefix_max,
    )
    entries: list[ResolvedActionEntry | ResolvedSubgroupEntry] = []
    for label, members in grouped:
        if members is None:
            entries.append(_action_entry(label, aliases))
        else:
            entries.append(
                ResolvedSubgroupEntry(
                    id=f"prefix:{label}",
                    label=label,
                    items=tuple(_action_entry(member, aliases) for member in members),
                )
            )
    return tuple(entries)


def _resolve_custom_entries(
    names: Sequence[str],
    aliases: Mapping[str, str],
    rule: Mapping[str, Any],
) -> tuple[ResolvedActionEntry | ResolvedSubgroupEntry, ...]:
    available = list(names)
    available_set = set(available)
    groups = rule.get("groups") if isinstance(rule.get("groups"), list) else []

    assigned: set[str] = set()
    members_by_group: list[tuple[str, str, list[str]]] = []

    # 第一轮：显式 items 精确归组，保持用户指定的精确顺序。
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        group_id = str(group.get("id") or "")
        label = str(group.get("label") or group_id)
        picked: list[str] = []
        for item_name in group.get("items") or ():
            if item_name in available_set and item_name not in assigned:
                picked.append(item_name)
                assigned.add(item_name)
        members_by_group.append((group_id, label, picked))

    # 第二轮：按 match_prefixes / match_keywords 吸收剩余可见项。
    for index, group in enumerate(groups):
        if not isinstance(group, Mapping) or index >= len(members_by_group):
            continue
        prefixes = tuple(str(p) for p in (group.get("match_prefixes") or ()) if p)
        keywords = tuple(str(k).casefold() for k in (group.get("match_keywords") or ()) if k)
        if not prefixes and not keywords:
            continue
        picked = members_by_group[index][2]
        for item_name in available:
            if item_name in assigned:
                continue
            folded = item_name.casefold()
            hit_prefix = any(item_name.startswith(prefix) for prefix in prefixes)
            hit_keyword = any(keyword in folded for keyword in keywords)
            if hit_prefix or hit_keyword:
                picked.append(item_name)
                assigned.add(item_name)

    entries: list[ResolvedActionEntry | ResolvedSubgroupEntry] = []
    for group_id, label, picked in members_by_group:
        if not picked:
            continue
        entries.append(
            ResolvedSubgroupEntry(
                id=group_id,
                label=label,
                items=tuple(_action_entry(member, aliases) for member in picked),
            )
        )

    remaining = [item_name for item_name in available if item_name not in assigned]
    if not remaining:
        return tuple(entries)

    ungrouped_mode = str(rule.get("ungrouped") or "other")
    ungrouped_label = str(rule.get("ungrouped_label") or "其他")
    if ungrouped_mode == "hide":
        return tuple(entries)
    if ungrouped_mode == "flat":
        entries.extend(_action_entry(name, aliases) for name in remaining)
        return tuple(entries)
    if ungrouped_mode == "auto_prefix":
        entries.extend(_resolve_prefix_entries(remaining, aliases))
        return tuple(entries)
    # default: "other"
    entries.append(
        ResolvedSubgroupEntry(
            id="ungrouped",
            label=ungrouped_label,
            items=tuple(_action_entry(name, aliases) for name in remaining),
        )
    )
    return tuple(entries)


def resolve_animation_menu(
    catalog: GraphCatalog,
    policy: AnimationPolicy | None = None,
    plan: Mapping[str, Any] | None = None,
) -> ResolvedAnimationMenu:
    """解析「播放动画」菜单的最终树结构（与右键菜单、CLI 预览、设置页预览唯一同源）。"""
    effective_policy = policy if policy is not None else AnimationPolicy()
    normalized = normalize_character_plan(plan) if plan else empty_character_plan()
    aliases: Mapping[str, str] = normalized["aliases"]
    hidden_set = set(normalized["hidden_categories"])
    category_labels: Mapping[str, str] = normalized["category_labels"]
    category_rules: Mapping[str, Mapping[str, Any]] = normalized["categories"]
    custom_order: list[str] = list(normalized["category_order"])

    _by_name, allowed = _visible_names_map(catalog, effective_policy)
    sections: list[ResolvedMenuSection] = []

    # 1. 置顶自定义分组（跨分类收藏夹，不影响原分类归属）。
    for pinned in normalized["pinned_groups"]:
        visible_items = [name for name in pinned.get("items") or () if name in allowed]
        if not visible_items:
            continue
        sections.append(
            ResolvedMenuSection(
                id=f"pinned:{pinned['id']}",
                kind="pinned",
                label=str(pinned["label"]),
                entries=tuple(_action_entry(name, aliases) for name in visible_items),
            )
        )

    # 2. 标准分类 + 事件分类，按 category_order 重排（未列出的保持默认相对顺序）。
    raw_buckets = raw_category_buckets(catalog)
    order_rank = {cat_id: idx for idx, cat_id in enumerate(custom_order)}
    indexed_buckets = list(enumerate(raw_buckets))
    indexed_buckets.sort(
        key=lambda pair: (
            0 if pair[1][0] in order_rank else 1,
            order_rank.get(pair[1][0], pair[0]),
        )
    )

    for _orig_idx, (cat_id, default_label, raw_names) in indexed_buckets:
        if cat_id in hidden_set:
            continue
        visible = [name for name in raw_names if name in allowed]
        if not visible:
            continue
        label = str(category_labels.get(cat_id) or default_label)
        rule = category_rules.get(cat_id)
        mode = str(rule.get("mode") or "auto") if isinstance(rule, Mapping) else "auto"

        if mode == "flat":
            entries: tuple[ResolvedActionEntry | ResolvedSubgroupEntry, ...] = tuple(
                _action_entry(name, aliases) for name in visible
            )
        elif mode == "prefix":
            entries = _resolve_prefix_entries(
                visible,
                aliases,
                threshold=int(rule.get("threshold", DEFAULT_PREFIX_THRESHOLD)),
                min_items=int(rule.get("min_items", DEFAULT_PREFIX_MIN_ITEMS)),
                prefix_min=int(rule.get("prefix_min", DEFAULT_PREFIX_MIN_LEN)),
                prefix_max=int(rule.get("prefix_max", DEFAULT_PREFIX_MAX_LEN)),
            )
        elif mode == "custom" and isinstance(rule, Mapping):
            entries = _resolve_custom_entries(visible, aliases, rule)
        else:
            # auto：与既有行为完全一致——只有 random 做默认前缀分组，其余平铺。
            if cat_id == "random":
                entries = _resolve_prefix_entries(visible, aliases)
            else:
                entries = tuple(_action_entry(name, aliases) for name in visible)

        if not entries:
            continue
        sections.append(
            ResolvedMenuSection(
                id=cat_id,
                kind="event" if cat_id.startswith("event:") else "category",
                label=label,
                entries=entries,
            )
        )

    return ResolvedAnimationMenu(sections=tuple(sections))


# ---------------------------------------------------------------- 原子编辑纯函数


def set_category_rule(
    plan: Mapping[str, Any] | None,
    category: str,
    *,
    mode: str,
    ungrouped: str | None = None,
    ungrouped_label: str | None = None,
    threshold: int | None = None,
    min_items: int | None = None,
    prefix_min: int | None = None,
    prefix_max: int | None = None,
) -> dict[str, Any]:
    working = deepcopy(normalize_character_plan(plan))
    cat_id = str(category or "").strip()
    if not _valid_category_id(cat_id):
        raise ValueError(f"未知分类 id：{cat_id!r}")
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in VALID_CATEGORY_MODES:
        raise ValueError(f"无效模式：{clean_mode!r}（可选：{', '.join(VALID_CATEGORY_MODES)}）")
    if clean_mode == "auto":
        working["categories"].pop(cat_id, None)
        return working
    existing = dict(working["categories"].get(cat_id) or {})
    existing["mode"] = clean_mode
    if clean_mode == "custom":
        if ungrouped is not None:
            existing["ungrouped"] = str(ungrouped).strip().lower()
        else:
            existing.setdefault("ungrouped", "other")
        if ungrouped_label is not None:
            existing["ungrouped_label"] = _clean_text(ungrouped_label, MAX_LABEL_LEN) or "其他"
        else:
            existing.setdefault("ungrouped_label", "其他")
        existing.setdefault("groups", [])
    elif clean_mode == "prefix":
        if threshold is not None:
            existing["threshold"] = threshold
        if min_items is not None:
            existing["min_items"] = min_items
        if prefix_min is not None:
            existing["prefix_min"] = prefix_min
        if prefix_max is not None:
            existing["prefix_max"] = prefix_max
        existing.pop("groups", None)
    else:
        existing = {"mode": "flat"}
    working["categories"][cat_id] = existing
    result = validate_character_plan(working)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    return result.normalized


def upsert_group(
    plan: Mapping[str, Any] | None,
    category: str,
    group_id: str,
    *,
    label: str,
    items: Sequence[str] | None = None,
    match_prefixes: Sequence[str] | None = None,
    match_keywords: Sequence[str] | None = None,
    position: int | None = None,
) -> dict[str, Any]:
    working = deepcopy(normalize_character_plan(plan))
    cat_id = str(category or "").strip()
    if not _valid_category_id(cat_id):
        raise ValueError(f"未知分类 id：{cat_id!r}")
    gid = _clean_text(group_id, MAX_GROUP_ID_LEN)
    if not gid:
        raise ValueError("group_id 不能为空")
    clean_label = _clean_text(label, MAX_LABEL_LEN)
    if not clean_label:
        raise ValueError("分组名称 label 不能为空")

    rule = dict(working["categories"].get(cat_id) or {})
    rule["mode"] = "custom"
    rule.setdefault("ungrouped", "other")
    rule.setdefault("ungrouped_label", "其他")
    groups: list[dict[str, Any]] = list(rule.get("groups") or [])

    existing_idx = next((i for i, item in enumerate(groups) if item.get("id") == gid), None)
    base = dict(groups[existing_idx]) if existing_idx is not None else {"id": gid, "items": []}
    base["id"] = gid
    base["label"] = clean_label
    if items is not None:
        base["items"] = _unique_names(items)
    if match_prefixes is not None:
        cleaned = _unique_names(match_prefixes)
        if cleaned:
            base["match_prefixes"] = cleaned
        else:
            base.pop("match_prefixes", None)
    if match_keywords is not None:
        cleaned = _unique_names(match_keywords)
        if cleaned:
            base["match_keywords"] = cleaned
        else:
            base.pop("match_keywords", None)

    if existing_idx is not None:
        groups.pop(existing_idx)
        target = existing_idx if position is None else max(0, min(len(groups), int(position)))
        groups.insert(target, base)
    else:
        target = len(groups) if position is None else max(0, min(len(groups), int(position)))
        groups.insert(target, base)

    rule["groups"] = groups
    working["categories"][cat_id] = rule
    result = validate_character_plan(working)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    return result.normalized


def remove_group(
    plan: Mapping[str, Any] | None,
    category: str,
    group_id: str,
) -> tuple[dict[str, Any], bool]:
    working = deepcopy(normalize_character_plan(plan))
    cat_id = str(category or "").strip()
    rule = working["categories"].get(cat_id)
    if not isinstance(rule, dict):
        return working, False
    groups = list(rule.get("groups") or [])
    new_groups = [item for item in groups if item.get("id") != group_id]
    if len(new_groups) == len(groups):
        return working, False
    rule["groups"] = new_groups
    return validate_character_plan(working).normalized, True


def set_alias(
    plan: Mapping[str, Any] | None,
    anim_name: str,
    display_label: str,
) -> dict[str, Any]:
    working = deepcopy(normalize_character_plan(plan))
    key = str(anim_name or "").strip()
    if not key:
        raise ValueError("动画名不能为空")
    cleaned = _clean_text(display_label, MAX_ALIAS_LEN)
    if cleaned:
        working["aliases"][key] = cleaned
    else:
        working["aliases"].pop(key, None)
    return validate_character_plan(working).normalized


def upsert_pinned_group(
    plan: Mapping[str, Any] | None,
    group_id: str,
    *,
    label: str,
    items: Sequence[str],
    position: int | None = None,
) -> dict[str, Any]:
    working = deepcopy(normalize_character_plan(plan))
    gid = _clean_text(group_id, MAX_GROUP_ID_LEN)
    if not gid:
        raise ValueError("group_id 不能为空")
    clean_label = _clean_text(label, MAX_LABEL_LEN)
    if not clean_label:
        raise ValueError("分组名称 label 不能为空")
    pinned: list[dict[str, Any]] = list(working["pinned_groups"])
    entry = {"id": gid, "label": clean_label, "items": _unique_names(items)}
    existing_idx = next((i for i, item in enumerate(pinned) if item.get("id") == gid), None)
    if existing_idx is not None:
        pinned.pop(existing_idx)
        target = existing_idx if position is None else max(0, min(len(pinned), int(position)))
        pinned.insert(target, entry)
    else:
        target = len(pinned) if position is None else max(0, min(len(pinned), int(position)))
        pinned.insert(target, entry)
    working["pinned_groups"] = pinned
    result = validate_character_plan(working)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    return result.normalized


def remove_pinned_group(
    plan: Mapping[str, Any] | None,
    group_id: str,
) -> tuple[dict[str, Any], bool]:
    working = deepcopy(normalize_character_plan(plan))
    pinned = list(working["pinned_groups"])
    filtered = [item for item in pinned if item.get("id") != group_id]
    if len(filtered) == len(pinned):
        return working, False
    working["pinned_groups"] = filtered
    return validate_character_plan(working).normalized, True


def set_category_meta(
    plan: Mapping[str, Any] | None,
    category: str,
    *,
    label: str | None = None,
    hidden: bool | None = None,
) -> dict[str, Any]:
    working = deepcopy(normalize_character_plan(plan))
    cat_id = str(category or "").strip()
    if not _valid_category_id(cat_id):
        raise ValueError(f"未知分类 id：{cat_id!r}")
    if label is not None:
        cleaned = _clean_text(label, MAX_LABEL_LEN)
        if cleaned:
            working["category_labels"][cat_id] = cleaned
        else:
            working["category_labels"].pop(cat_id, None)
    if hidden is not None:
        current = [item for item in working["hidden_categories"] if item != cat_id]
        if hidden:
            current.append(cat_id)
        working["hidden_categories"] = current
    result = validate_character_plan(working)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    return result.normalized


def set_category_order(
    plan: Mapping[str, Any] | None,
    order: Sequence[str],
) -> dict[str, Any]:
    working = deepcopy(normalize_character_plan(plan))
    cleaned: list[str] = []
    for item in _unique_names(order):
        if not _valid_category_id(item):
            raise ValueError(f"未知分类 id：{item!r}")
        cleaned.append(item)
    working["category_order"] = cleaned
    return validate_character_plan(working).normalized


def plan_summary(plan: Mapping[str, Any] | None) -> dict[str, Any]:
    normalized = normalize_character_plan(plan)
    group_count = sum(
        len(rule.get("groups") or ())
        for rule in normalized["categories"].values()
        if isinstance(rule, Mapping)
    )
    return {
        "customized": not is_empty_plan(normalized),
        "group_count": group_count,
        "category_rules_count": len(normalized["categories"]),
        "pinned_count": len(normalized["pinned_groups"]),
        "alias_count": len(normalized["aliases"]),
        "hidden_categories": list(normalized["hidden_categories"]),
        "custom_order": bool(normalized["category_order"]),
    }


__all__ = [
    "ANIMATION_GROUPS_SCHEMA_VERSION",
    "DEFAULT_PREFIX_MAX_LEN",
    "DEFAULT_PREFIX_MIN_ITEMS",
    "DEFAULT_PREFIX_MIN_LEN",
    "DEFAULT_PREFIX_THRESHOLD",
    "EVENT_GROUP_LABELS",
    "ResolvedActionEntry",
    "ResolvedAnimationMenu",
    "ResolvedMenuSection",
    "ResolvedSubgroupEntry",
    "STANDARD_CATEGORIES",
    "STANDARD_CATEGORY_IDS",
    "STANDARD_CATEGORY_LABELS",
    "VALID_CATEGORY_MODES",
    "VALID_UNGROUPED_MODES",
    "ValidationResult",
    "default_prefix_group",
    "empty_character_plan",
    "group_names_by_prefix",
    "is_empty_plan",
    "name_prefix",
    "normalize_character_plan",
    "normalize_document",
    "plan_summary",
    "raw_category_buckets",
    "remove_group",
    "remove_pinned_group",
    "resolve_animation_menu",
    "set_alias",
    "set_category_meta",
    "set_category_order",
    "set_category_rule",
    "upsert_group",
    "upsert_pinned_group",
    "validate_character_plan",
]
