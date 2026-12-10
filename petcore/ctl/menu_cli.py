"""``petcore menu``：右键菜单自定义编排与目录发现接口（零 Qt）。"""

from __future__ import annotations

import argparse
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from ..engine import menu_catalog as mc
from ..storage.config_lock import config_write_lock
from ..storage.menu_catalog import load_effective_menu_catalog
from ..ui import menu_layout
from . import common


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore menu",
        description="查询可用右键菜单项/图标，以及校验与安全修改右键菜单布局。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    items_p = sub.add_parser("items", help="列出全部可用菜单项与内置图标", parents=[base])
    items_p.add_argument("--owner", default=None)
    items_p.add_argument("--query", default="")

    get_p = sub.add_parser("get", help="读取当前右键菜单布局", parents=[base])
    get_p.add_argument("--resolved", action="store_true", help="输出按当前已注册项解析后的最终菜单")
    get_p.add_argument("--include-hidden", action="store_true")

    val_p = sub.add_parser("validate", help="校验右键菜单布局 JSON", parents=[base])
    val_p.add_argument("--file", default=None)
    val_p.add_argument("--json-data", dest="inline_json", default=None)
    val_p.add_argument("--payload", dest="inline_json_alt", default=None)
    val_p.add_argument("--allow-hide-system", action="store_true")

    set_p = sub.add_parser("set", help="校验并替换整个右键菜单布局", parents=[base])
    set_p.add_argument("--file", default=None)
    set_p.add_argument("--json-data", dest="inline_json", default=None)
    set_p.add_argument("--payload", dest="inline_json_alt", default=None)
    set_p.add_argument("--allow-hide-system", action="store_true")
    set_p.add_argument("--dry-run", action="store_true")

    vis_p = sub.add_parser("set-visible", help="显示或隐藏菜单项/子菜单", parents=[base])
    vis_p.add_argument("node_id")
    vis_p.add_argument("visible")
    vis_p.add_argument("--allow-hide-system", action="store_true")
    vis_p.add_argument("--dry-run", action="store_true")

    ren_p = sub.add_parser("rename", help="为菜单项/子菜单设置别名（空串恢复原名）", parents=[base])
    ren_p.add_argument("node_id")
    ren_p.add_argument("alias")
    ren_p.add_argument("--dry-run", action="store_true")

    ico_p = sub.add_parser("set-icon", help="为菜单项/子菜单设置内置图标或图片路径（空串恢复默认）", parents=[base])
    ico_p.add_argument("node_id")
    ico_p.add_argument("icon_spec")
    ico_p.add_argument("--dry-run", action="store_true")

    add_sub = sub.add_parser("add-submenu", help="新建顶层子菜单", parents=[base])
    add_sub.add_argument("label")
    add_sub.add_argument("--id", dest="submenu_id", default=None)
    add_sub.add_argument("--icon", default="")
    add_sub.add_argument("--after", default=None)
    add_sub.add_argument("--dry-run", action="store_true")

    add_sep = sub.add_parser("add-separator", help="插入分割线", parents=[base])
    add_sep.add_argument("--parent", default="root")
    add_sep.add_argument("--after", default=None)
    add_sep.add_argument("--dry-run", action="store_true")

    rm_p = sub.add_parser("remove-node", help="删除自定义子菜单或分割线", parents=[base])
    rm_p.add_argument("node_id")
    rm_p.add_argument("--no-evacuate", action="store_true", help="删子菜单时不把子动作放回顶层")
    rm_p.add_argument("--dry-run", action="store_true")

    mv_p = sub.add_parser("move", help="移动菜单项/子菜单/分割线到新位置或子菜单内", parents=[base])
    mv_p.add_argument("node_id")
    mv_p.add_argument("--parent", default=None)
    mv_p.add_argument("--index", type=int, default=None)
    mv_p.add_argument("--before", default=None)
    mv_p.add_argument("--after", default=None)
    mv_p.add_argument("--dry-run", action="store_true")

    rst_p = sub.add_parser("reset", help="清空自定义菜单，恢复出厂默认布局", parents=[base])
    rst_p.add_argument("--dry-run", action="store_true")
    return parser


def _inline_json_arg(args: argparse.Namespace) -> str | None:
    return getattr(args, "inline_json", None) or getattr(args, "inline_json_alt", None)


def _current_working_layout(
    root: Path,
    config,
) -> tuple[dict[str, Any], str, set[str], list[dict[str, Any]], dict[str, Any]]:
    default = menu_layout.load_default()
    saved = config.get("menu_layout")
    items, meta = load_effective_menu_catalog(
        root,
        saved_layout=saved if isinstance(saved, dict) else None,
        default_layout=default,
    )
    known_ids = {item["id"] for item in items}

    if isinstance(saved, dict):
        working = deepcopy(saved)
        menu_layout.migrate_p8_menu(working)
        menu_layout.migrate_p9_menu(working)
        menu_layout.migrate_p10_menu(working, default)
        menu_layout.migrate_p11_menu(working)
        menu_layout.migrate_p12_menu(working, default)
        working, _notes = menu_layout.merge_user_layout(
            working, registered=known_ids, default=default
        )
        source = "user"
    else:
        hidden = config.get("menu_hidden") or []
        order = config.get("menu_order") or []
        if hidden or order:
            working = menu_layout.migrate_legacy(hidden, order)
            working, _notes = menu_layout.merge_user_layout(
                working, registered=known_ids, default=default
            )
            source = "legacy"
        else:
            working, _notes = menu_layout.merge_user_layout(
                deepcopy(default), registered=known_ids, default=default
            )
            source = "default"
    return working, source, known_ids, items, meta


def _commit_layout(
    root: Path,
    args: argparse.Namespace,
    candidate: dict[str, Any],
    known_ids: set[str],
    *,
    allow_hide_system: bool = False,
    extra: dict[str, Any] | None = None,
) -> int:
    validation = mc.validate_menu_layout(
        candidate,
        known_ids=known_ids,
        allow_hide_system=allow_hide_system,
    )
    if not validation.ok or validation.normalized is None:
        return common.fail(
            "；".join(validation.errors),
            args,
            errors=list(validation.errors),
            warnings=list(validation.warnings),
        )
    dry_run = bool(getattr(args, "dry_run", False))
    normalized = validation.normalized
    target_file = common.config_file_path(root, 0)
    if not dry_run:
        try:
            with config_write_lock(root):
                cfg = common.load_config(root, 0, persist=True)
                cfg.set("menu_layout", normalized)
                cfg.save()
                applied = cfg.get("menu_layout")
        except (OSError, TimeoutError) as exc:
            return common.fail(f"保存菜单失败：{type(exc).__name__}", args)
    else:
        applied = normalized
    payload: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "file": str(target_file),
        "warnings": list(validation.warnings),
        "layout": applied,
    }
    if extra:
        payload.update(extra)
    return common.emit(payload, args)


def _cmd_items(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    default = menu_layout.load_default()
    saved = cfg.get("menu_layout")
    items, meta = load_effective_menu_catalog(
        root,
        saved_layout=saved if isinstance(saved, dict) else None,
        default_layout=default,
    )
    owner_filter = str(getattr(args, "owner", None) or "").strip()
    query = str(getattr(args, "query", "") or "").strip().casefold()
    filtered = []
    for item in items:
        if owner_filter and item["owner"] != owner_filter:
            continue
        if query:
            haystack = " ".join(
                str(item.get(key) or "") for key in ("id", "label", "owner", "owner_label")
            ).casefold()
            if query not in haystack:
                continue
        filtered.append(item)
    return common.emit(
        {
            "ok": True,
            "count": len(filtered),
            "items": filtered,
            "builtin_icons": list(mc.BUILTIN_ICON_NAMES),
            "protected_ids": sorted(mc.SYSTEM_PROTECTED_IDS),
            "meta": meta,
        },
        args,
    )


def _cmd_get(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, source, known_ids, items, meta = _current_working_layout(root, cfg)
    available_ids = {item["id"] for item in items if item.get("available", True)}
    payload: dict[str, Any] = {
        "ok": True,
        "source": source,
        "customized": isinstance(cfg.get("menu_layout"), dict),
        "file": str(common.config_file_path(root, 0)),
        "meta": meta,
    }
    if bool(getattr(args, "resolved", False)):
        resolved = menu_layout.resolve(
            cfg.get("menu_layout") if isinstance(cfg.get("menu_layout"), dict) else None,
            registered=known_ids,
            available=available_ids,
            include_hidden=bool(getattr(args, "include_hidden", False)),
        )
        payload["resolved"] = {
            "source": resolved.source,
            "diagnostics": list(resolved.diagnostics),
            "nodes": list(resolved.nodes),
        }
    else:
        payload["layout"] = working
    return common.emit(payload, args)


def _cmd_validate(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    _working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    ok, raw, read_err = common.read_json_input(
        file_path=getattr(args, "file", None),
        inline_json=_inline_json_arg(args),
    )
    if not ok:
        return common.fail(read_err, args)
    result = mc.validate_menu_layout(
        raw,
        known_ids=known_ids,
        allow_hide_system=bool(getattr(args, "allow_hide_system", False)),
    )
    return common.emit(result.as_dict(), args, exit_code=0 if result.ok else 1)


def _cmd_set(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    _working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    ok, raw, read_err = common.read_json_input(
        file_path=getattr(args, "file", None),
        inline_json=_inline_json_arg(args),
    )
    if not ok:
        return common.fail(read_err, args)
    return _commit_layout(
        root,
        args,
        raw,
        known_ids,
        allow_hide_system=bool(getattr(args, "allow_hide_system", False)),
    )


def _cmd_set_visible(args: argparse.Namespace, root: Path) -> int:
    ok, visible = common.parse_bool_flag(args.visible)
    if not ok:
        return common.fail("visible 需要 true/false", args)
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    allow_hide = bool(getattr(args, "allow_hide_system", False))
    try:
        updated = mc.set_node_visible(
            working, args.node_id, visible, allow_hide_system=allow_hide
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        allow_hide_system=allow_hide,
        extra={"node_id": args.node_id, "visible": visible},
    )


def _cmd_rename(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    try:
        updated = mc.rename_node(working, args.node_id, args.alias)
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        extra={"node_id": args.node_id, "alias": str(args.alias or "").strip()},
    )


def _cmd_set_icon(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    try:
        updated = mc.set_node_icon(working, args.node_id, args.icon_spec)
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        extra={"node_id": args.node_id, "icon": str(args.icon_spec or "").strip()},
    )


def _cmd_add_submenu(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    try:
        updated, submenu_id = mc.add_submenu(
            working,
            args.label,
            submenu_id=args.submenu_id,
            icon=args.icon,
            after=args.after,
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        extra={"created_submenu_id": submenu_id},
    )


def _cmd_add_separator(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    try:
        updated, sep_id = mc.add_separator(
            working, parent=args.parent, after=args.after
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        extra={"created_separator_id": sep_id},
    )


def _cmd_remove_node(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    try:
        updated, evacuated = mc.remove_node(
            working, args.node_id, evacuate=not bool(args.no_evacuate)
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        extra={"removed_node": args.node_id, "evacuated_actions": evacuated},
    )


def _cmd_move(args: argparse.Namespace, root: Path) -> int:
    cfg = common.load_config(root, 0, persist=False)
    working, _source, known_ids, _items, _meta = _current_working_layout(root, cfg)
    try:
        updated = mc.move_node(
            working,
            args.node_id,
            parent=args.parent,
            index=args.index,
            before=args.before,
            after=args.after,
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_layout(
        root,
        args,
        updated,
        known_ids,
        extra={"moved_node": args.node_id},
    )


def _cmd_reset(args: argparse.Namespace, root: Path) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    target_file = common.config_file_path(root, 0)
    if not dry_run:
        try:
            with config_write_lock(root):
                cfg = common.load_config(root, 0, persist=True)
                cfg.set("menu_layout", None)
                cfg.set("menu_hidden", [])
                cfg.set("menu_order", [])
                cfg.save()
        except (OSError, TimeoutError) as exc:
            return common.fail(f"重置菜单失败：{type(exc).__name__}", args)
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "file": str(target_file),
            "layout": menu_layout.load_default(),
        },
        args,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code or 0)
    root = common.resolve_root(args)
    handlers = {
        "items": _cmd_items,
        "get": _cmd_get,
        "validate": _cmd_validate,
        "set": _cmd_set,
        "set-visible": _cmd_set_visible,
        "rename": _cmd_rename,
        "set-icon": _cmd_set_icon,
        "add-submenu": _cmd_add_submenu,
        "add-separator": _cmd_add_separator,
        "remove-node": _cmd_remove_node,
        "move": _cmd_move,
        "reset": _cmd_reset,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
