"""右键菜单核心项元数据、内置图标集与布局校验/原子操作引擎（纯标准库，零 Qt、零 IO）。

供 CLI（``petcore menu``）、菜单编辑器与结构守卫共用，确保无头环境下也能
安全查询核心菜单项与校验/修改 ``menu_layout``。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Collection, Mapping

#: 允许在菜单节点 ``icon`` 字段中使用的内置矢量图标名（与 ``petcore/ui/icons.py`` 同步）。
BUILTIN_ICON_NAMES: tuple[str, ...] = (
    "character",
    "size",
    "hide",
    "pin",
    "pointer",
    "autostart",
    "corner",
    "screen",
    "refresh",
    "folder",
    "application",
    "settings",
    "info",
    "quit",
    "chat",
    "voice",
    "play",
    "speed",
    "physics",
    "spawn",
    "clear",
    "pause",
    "network",
    "agent",
    "weather",
    "pet",
    "tools",
    "web",
    "todo",
    "download",
    "capture",
    "eye",
    "sparkles",
)
BUILTIN_ICON_SET: frozenset[str] = frozenset(BUILTIN_ICON_NAMES)

#: 默认受保护的系统菜单项：防误操作把用户锁死在菜单外。
SYSTEM_PROTECTED_IDS: frozenset[str] = frozenset({"modern_settings", "quit"})
ALLOWED_NODE_TYPES: frozenset[str] = frozenset({"action", "submenu", "separator"})
ALLOWED_NODE_FIELDS: frozenset[str] = frozenset(
    {"type", "id", "visible", "label", "alias", "icon", "section", "children"}
)
MAX_MENU_TEXT_LEN = 40
MAX_MENU_NODES = 300


@dataclass(frozen=True, slots=True)
class CoreMenuItemMeta:
    id: str
    label: str
    icon: str
    order: int
    checkable: bool = False
    has_submenu: bool = False
    system_protected: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "owner": "core",
            "owner_label": "核心",
            "icon": self.icon,
            "order": self.order,
            "checkable": self.checkable,
            "has_submenu": self.has_submenu,
            "system_protected": self.system_protected,
            "source": "core",
        }


#: 核心菜单项静态真值（由单测保证与 ``petcore/ui/menu_actions.py::core_items`` 键集一致）。
CORE_MENU_ITEMS: tuple[CoreMenuItemMeta, ...] = (
    CoreMenuItemMeta("animations_hub", "播放动画", "play", 5, has_submenu=True),
    CoreMenuItemMeta("character", "切换角色", "character", 10, has_submenu=True),
    CoreMenuItemMeta("playback_speed", "播放速率", "speed", 15, has_submenu=True),
    CoreMenuItemMeta("size", "大小", "size", 20, has_submenu=True),
    CoreMenuItemMeta("pet_state", "设置状态", "sparkles", 24, has_submenu=True),
    CoreMenuItemMeta("drag_physics", "拖动物理", "physics", 25, checkable=True),
    CoreMenuItemMeta("dynamic_island", "灵动岛", "pin", 27, checkable=True),
    CoreMenuItemMeta("no_move", "不自动移动", "pause", 28, checkable=True),
    CoreMenuItemMeta("keyboard_move", "控制移动", "pointer", 29, checkable=True),
    CoreMenuItemMeta("hide_pet", "隐藏桌宠", "hide", 30),
    CoreMenuItemMeta("on_top", "窗口置顶", "pin", 40, checkable=True),
    CoreMenuItemMeta("edge_probe", "边缘探头", "pointer", 55, checkable=True),
    CoreMenuItemMeta("autostart", "开机自启", "autostart", 60, checkable=True),
    CoreMenuItemMeta("return_corner", "回到右下角", "corner", 70),
    CoreMenuItemMeta("spawn_pet", "生小肥鱼", "spawn", 72),
    CoreMenuItemMeta("clear_spawned_pets", "退出子肥鱼", "clear", 74),
    CoreMenuItemMeta("mysterious_ritual", "神秘仪式", "sparkles", 75, has_submenu=True),
    CoreMenuItemMeta("golden_spin", "黄金回旋", "play", 76, has_submenu=True),
    CoreMenuItemMeta("move_to_primary", "移到主屏", "screen", 80),
    CoreMenuItemMeta("reload_mods", "重新加载扩展", "refresh", 90),
    CoreMenuItemMeta("api_settings", "API 与账户", "network", 95),
    CoreMenuItemMeta("easter_egg", "彩蛋图片", "play", 96),
    CoreMenuItemMeta("show_balance", "显示余额", "network", 97),
    CoreMenuItemMeta("check_update", "检查更新", "refresh", 98),
    CoreMenuItemMeta("open_data", "打开数据目录", "folder", 100),
    CoreMenuItemMeta("extensions_hub", "扩展", "application", 110, has_submenu=True),
    CoreMenuItemMeta(
        "modern_settings", "桌宠设置", "settings", 120, system_protected=True
    ),
    CoreMenuItemMeta("quit", "退出", "quit", 140, system_protected=True),
)
CORE_MENU_ITEM_MAP: dict[str, CoreMenuItemMeta] = {
    item.id: item for item in CORE_MENU_ITEMS
}


@dataclass(frozen=True, slots=True)
class MenuValidationResult:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    normalized: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "normalized": self.normalized,
        }


def _clean_node_fields(node: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key in ALLOWED_NODE_FIELDS:
        if key not in node or node[key] is None:
            continue
        value = node[key]
        if key in {"label", "alias"}:
            text = str(value).strip()[:MAX_MENU_TEXT_LEN]
            if text:
                cleaned[key] = text
        elif key == "icon":
            text = str(value).strip()
            if text:
                cleaned[key] = text
        elif key == "visible":
            cleaned[key] = bool(value)
        elif key == "id":
            cleaned[key] = str(value).strip()
        elif key == "type":
            cleaned[key] = str(value).strip()
        elif key == "section":
            text = str(value).strip()
            if text:
                cleaned[key] = text
    return cleaned


def validate_menu_layout(
    raw: Any,
    *,
    known_ids: Collection[str] | None = None,
    allow_hide_system: bool = False,
) -> MenuValidationResult:
    """校验菜单布局 JSON；符合 ``menu_layout.py`` 的全部不变量。"""
    if not isinstance(raw, Mapping):
        return MenuValidationResult(False, ("menu_layout 必须是 JSON 对象",))
    if raw.get("schema_version") != 1:
        return MenuValidationResult(
            False, (f"schema_version 必须为 1，收到：{raw.get('schema_version')!r}",)
        )
    raw_nodes = raw.get("nodes")
    if not isinstance(raw_nodes, list):
        return MenuValidationResult(False, ("nodes 必须是数组",))

    errors: list[str] = []
    warnings: list[str] = []
    known_set = set(known_ids) if known_ids is not None else None
    seen_actions: set[str] = set()
    seen_ids: set[str] = set()
    visible_actions: set[str] = set()
    total_nodes = 0

    def walk(nodes: list[Any], depth: int, parent_visible: bool) -> list[dict[str, Any]]:
        nonlocal total_nodes
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(nodes):
            total_nodes += 1
            if total_nodes > MAX_MENU_NODES:
                errors.append(f"节点总数超过上限 {MAX_MENU_NODES}")
                break
            if not isinstance(item, Mapping):
                errors.append(f"nodes[{idx}]（depth={depth}）必须是对象")
                continue
            node_type = str(item.get("type") or "").strip()
            if node_type not in ALLOWED_NODE_TYPES:
                errors.append(f"不支持的节点类型：{node_type!r}")
                continue
            node_id = str(item.get("id") or "").strip()
            if not node_id:
                errors.append(f"{node_type} 节点缺少 id")
                continue

            cleaned = _clean_node_fields(item)
            cleaned["type"] = node_type
            cleaned["id"] = node_id
            cleaned["visible"] = True if node_type == "separator" else bool(item.get("visible", True))

            icon_spec = str(cleaned.get("icon") or "")
            if icon_spec and icon_spec not in BUILTIN_ICON_SET and not icon_spec.startswith("file:"):
                if "/" not in icon_spec and "\\" not in icon_spec:
                    warnings.append(f"节点 {node_id} 使用了未知图标名：{icon_spec}")

            if node_type == "action":
                if node_id in seen_actions:
                    errors.append(f"重复的 action id：{node_id}")
                seen_actions.add(node_id)
                if known_set is not None and node_id not in known_set:
                    warnings.append(f"动作 id 当前未注册（若属未安装扩展可忽略）：{node_id}")
                if parent_visible and cleaned["visible"]:
                    visible_actions.add(node_id)
            elif node_type == "submenu":
                if depth >= 1:
                    errors.append(f"子菜单嵌套超过 1 层上限：{node_id}")
                    continue
                if node_id in seen_ids:
                    errors.append(f"重复的子菜单 id：{node_id}")
                seen_ids.add(node_id)
                if not cleaned.get("label") and not cleaned.get("alias"):
                    errors.append(f"子菜单 {node_id} 缺少 label")
                children = item.get("children", [])
                if children is None:
                    children = []
                if not isinstance(children, list):
                    errors.append(f"子菜单 {node_id}.children 必须是数组")
                    continue
                cleaned["children"] = walk(
                    children,
                    depth + 1,
                    parent_visible and cleaned["visible"],
                )
            elif node_type == "separator":
                if node_id in seen_ids:
                    warnings.append(f"重复的分割线 id：{node_id}")
                seen_ids.add(node_id)
            out.append(cleaned)
        return out

    normalized_nodes = walk(raw_nodes, 0, True)

    if not allow_hide_system:
        for protected in sorted(SYSTEM_PROTECTED_IDS):
            if protected not in visible_actions:
                errors.append(
                    f"受保护系统项「{protected}」不可被删除或隐藏"
                    "（如确需修改请显式传 --allow-hide-system）"
                )

    layout_id = str(raw.get("layout_id") or "petcore-default-v1").strip() or "petcore-default-v1"
    normalized = {
        "schema_version": 1,
        "layout_id": layout_id,
        "nodes": normalized_nodes,
    }
    return MenuValidationResult(
        ok=not errors,
        errors=tuple(errors),
        warnings=tuple(warnings),
        normalized=normalized if not errors else None,
    )


# ---------------------------------------------------------------- 原子编辑纯函数


def _find_node(
    nodes: list[dict[str, Any]], node_id: str
) -> tuple[list[dict[str, Any]], int, dict[str, Any]] | None:
    for idx, node in enumerate(nodes):
        if str(node.get("id") or "") == node_id:
            return nodes, idx, node
        if node.get("type") == "submenu" and isinstance(node.get("children"), list):
            found = _find_node(node["children"], node_id)
            if found is not None:
                return found
    return None


def _all_ids(nodes: list[dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for node in nodes:
        nid = str(node.get("id") or "")
        if nid:
            ids.add(nid)
        if node.get("type") == "submenu" and isinstance(node.get("children"), list):
            ids.update(_all_ids(node["children"]))
    return ids


def _container_for_parent(
    nodes: list[dict[str, Any]], parent: str | None
) -> list[dict[str, Any]]:
    if not parent or parent == "root":
        return nodes
    found = _find_node(nodes, parent)
    if found is None or found[2].get("type") != "submenu":
        raise ValueError(f"未找到目标子菜单：{parent!r}")
    children = found[2].setdefault("children", [])
    if not isinstance(children, list):
        children = []
        found[2]["children"] = children
    return children


def set_node_visible(
    layout: Mapping[str, Any],
    node_id: str,
    visible: bool,
    *,
    allow_hide_system: bool = False,
) -> dict[str, Any]:
    working = deepcopy(dict(layout))
    nodes = working.setdefault("nodes", [])
    found = _find_node(nodes, node_id)
    if found is None:
        raise ValueError(f"未找到节点：{node_id}")
    _container, _idx, node = found
    if node.get("type") == "separator":
        raise ValueError("分割线不支持隐藏；请使用 remove-node 删除")
    if not visible and not allow_hide_system and node_id in SYSTEM_PROTECTED_IDS:
        raise ValueError(f"受保护系统项「{node_id}」默认不允许隐藏（需 --allow-hide-system）")
    node["visible"] = bool(visible)
    return working


def rename_node(
    layout: Mapping[str, Any],
    node_id: str,
    alias: str,
) -> dict[str, Any]:
    working = deepcopy(dict(layout))
    nodes = working.setdefault("nodes", [])
    found = _find_node(nodes, node_id)
    if found is None:
        raise ValueError(f"未找到节点：{node_id}")
    _container, _idx, node = found
    if node.get("type") not in {"action", "submenu"}:
        raise ValueError("只有动作与子菜单支持重命名")
    cleaned = str(alias or "").strip()[:MAX_MENU_TEXT_LEN]
    if cleaned:
        node["alias"] = cleaned
    else:
        node.pop("alias", None)
    return working


def set_node_icon(
    layout: Mapping[str, Any],
    node_id: str,
    icon_spec: str,
) -> dict[str, Any]:
    working = deepcopy(dict(layout))
    nodes = working.setdefault("nodes", [])
    found = _find_node(nodes, node_id)
    if found is None:
        raise ValueError(f"未找到节点：{node_id}")
    _container, _idx, node = found
    if node.get("type") not in {"action", "submenu"}:
        raise ValueError("只有动作与子菜单支持设置图标")
    cleaned = str(icon_spec or "").strip()
    if cleaned:
        node["icon"] = cleaned
    else:
        node.pop("icon", None)
    return working


def add_submenu(
    layout: Mapping[str, Any],
    label: str,
    *,
    submenu_id: str | None = None,
    icon: str = "",
    after: str | None = None,
) -> tuple[dict[str, Any], str]:
    working = deepcopy(dict(layout))
    nodes: list[dict[str, Any]] = working.setdefault("nodes", [])
    clean_label = str(label or "").strip()[:MAX_MENU_TEXT_LEN]
    if not clean_label:
        raise ValueError("子菜单名称不能为空")
    existing = _all_ids(nodes)
    if submenu_id:
        sid = str(submenu_id).strip()
        if not sid:
            raise ValueError("submenu_id 不能为空")
        if sid in existing:
            raise ValueError(f"节点 id 已存在：{sid}")
    else:
        number = 1
        while f"user.submenu-{number}" in existing:
            number += 1
        sid = f"user.submenu-{number}"

    node: dict[str, Any] = {
        "type": "submenu",
        "id": sid,
        "label": clean_label,
        "visible": True,
        "children": [],
    }
    if str(icon or "").strip():
        node["icon"] = str(icon).strip()

    if after:
        top_idx = next((i for i, n in enumerate(nodes) if str(n.get("id") or "") == after), None)
        if top_idx is None:
            raise ValueError(f"未找到顶层定位节点：{after}")
        nodes.insert(top_idx + 1, node)
    else:
        nodes.append(node)
    return working, sid


def add_separator(
    layout: Mapping[str, Any],
    *,
    parent: str = "root",
    after: str | None = None,
    separator_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    working = deepcopy(dict(layout))
    nodes: list[dict[str, Any]] = working.setdefault("nodes", [])
    container = _container_for_parent(nodes, parent)
    existing = _all_ids(nodes)
    if separator_id:
        sid = str(separator_id).strip()
        if not sid or sid in existing:
            raise ValueError(f"分割线 id 无效或重复：{sid!r}")
    else:
        number = 1
        while f"user.separator-{number}" in existing:
            number += 1
        sid = f"user.separator-{number}"
    node = {"type": "separator", "id": sid, "visible": True}
    if after:
        idx = next((i for i, n in enumerate(container) if str(n.get("id") or "") == after), None)
        if idx is None:
            raise ValueError(f"未找到目标位置节点：{after}")
        container.insert(idx + 1, node)
    else:
        container.append(node)
    return working, sid


def remove_node(
    layout: Mapping[str, Any],
    node_id: str,
    *,
    evacuate: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    working = deepcopy(dict(layout))
    nodes: list[dict[str, Any]] = working.setdefault("nodes", [])
    found = _find_node(nodes, node_id)
    if found is None:
        raise ValueError(f"未找到节点：{node_id}")
    container, idx, node = found
    node_type = node.get("type")
    if node_type not in {"separator", "submenu"}:
        raise ValueError("动作节点不可删除；请使用 set-visible <id> false 隐藏")
    container.pop(idx)
    evacuated: list[str] = []
    if node_type == "submenu" and evacuate:
        children = [
            child
            for child in (node.get("children") or [])
            if isinstance(child, dict) and child.get("type") == "action"
        ]
        for offset, child in enumerate(children):
            container.insert(idx + offset, child)
            evacuated.append(str(child.get("id") or ""))
    return working, evacuated


def move_node(
    layout: Mapping[str, Any],
    node_id: str,
    *,
    parent: str | None = None,
    index: int | None = None,
    before: str | None = None,
    after: str | None = None,
) -> dict[str, Any]:
    working = deepcopy(dict(layout))
    nodes: list[dict[str, Any]] = working.setdefault("nodes", [])
    found = _find_node(nodes, node_id)
    if found is None:
        raise ValueError(f"未找到节点：{node_id}")
    src_container, src_idx, node = found
    if node.get("type") == "submenu" and parent and parent != "root":
        raise ValueError("子菜单最多一层，不能把子菜单移入另一个子菜单")
    if parent == node_id:
        raise ValueError("节点不能移入自身")

    # 未显式指定 parent 但指定了 before/after 时，自动跟随定位节点所在容器。
    target_container: list[dict[str, Any]]
    anchor_id = before or after
    if parent is not None:
        target_container = _container_for_parent(nodes, parent)
    elif anchor_id:
        anchor_found = _find_node(nodes, anchor_id)
        if anchor_found is None:
            raise ValueError(f"未找到定位节点：{anchor_id}")
        target_container = anchor_found[0]
        if node.get("type") == "submenu" and target_container is not nodes:
            raise ValueError("子菜单最多一层，不能移动到子菜单内部")
    else:
        target_container = src_container

    if anchor_id and anchor_id == node_id:
        return working

    taken = src_container.pop(src_idx)

    if before is not None:
        pos = next((i for i, n in enumerate(target_container) if str(n.get("id") or "") == before), None)
        if pos is None:
            raise ValueError(f"目标容器内未找到节点：{before}")
        target_container.insert(pos, taken)
    elif after is not None:
        pos = next((i for i, n in enumerate(target_container) if str(n.get("id") or "") == after), None)
        if pos is None:
            raise ValueError(f"目标容器内未找到节点：{after}")
        target_container.insert(pos + 1, taken)
    elif index is not None:
        clamped = max(0, min(len(target_container), int(index)))
        target_container.insert(clamped, taken)
    else:
        target_container.append(taken)
    return working


__all__ = [
    "ALLOWED_NODE_FIELDS",
    "ALLOWED_NODE_TYPES",
    "BUILTIN_ICON_NAMES",
    "BUILTIN_ICON_SET",
    "CORE_MENU_ITEMS",
    "CORE_MENU_ITEM_MAP",
    "CoreMenuItemMeta",
    "MAX_MENU_NODES",
    "MAX_MENU_TEXT_LEN",
    "MenuValidationResult",
    "SYSTEM_PROTECTED_IDS",
    "add_separator",
    "add_submenu",
    "move_node",
    "remove_node",
    "rename_node",
    "set_node_icon",
    "set_node_visible",
    "validate_menu_layout",
]
