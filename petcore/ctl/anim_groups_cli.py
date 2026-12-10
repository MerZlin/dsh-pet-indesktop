"""``petcore anim-groups``：按角色自定义素材/动画菜单分组与别名（零 Qt）。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from ..engine import animation_groups as ag
from ..engine.catalog import GraphCatalog
from ..storage.animation_groups import animation_groups_path, store_for
from . import common


def _schema_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "schema_version": ag.ANIMATION_GROUPS_SCHEMA_VERSION,
        "storage_file": "animation-groups.json",
        "scope": "global_per_character",
        "standard_categories": [
            {"id": cid, "label": label} for cid, label in ag.STANDARD_CATEGORIES
        ],
        "event_category_pattern": "event:<event_group>",
        "category_modes": list(ag.VALID_CATEGORY_MODES),
        "ungrouped_modes": list(ag.VALID_UNGROUPED_MODES),
        "character_plan_schema": {
            "aliases": "dict[anim_name, display_label<=40]（仅改菜单显示名，不改原文件名）",
            "category_order": "list[category_id]（可选，未列出的保持默认相对顺序）",
            "category_labels": "dict[category_id, display_label<=40]（重命名顶层分类）",
            "hidden_categories": "list[category_id]（仅在播放动画菜单隐藏，不影响自动行为）",
            "pinned_groups": [
                {"id": "favorites", "label": "常用收藏", "items": ["anim_a", "anim_b"]}
            ],
            "categories": {
                "random": {
                    "mode": "custom | auto | flat | prefix",
                    "ungrouped": "other | flat | auto_prefix | hide",
                    "ungrouped_label": "其他",
                    "groups": [
                        {
                            "id": "eat",
                            "label": "干饭时刻",
                            "items": ["吃泡面"],
                            "match_prefixes": ["吃"],
                            "match_keywords": ["面"],
                        }
                    ],
                }
            },
        },
    }


def _target_char_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--character", default=None, help="目标角色 id（缺省取指定 slot 当前角色）")
    parser.add_argument("--slot", type=int, default=0, help="缺省角色来源的桌宠 slot（默认 0）")


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore anim-groups",
        description="按角色查看、校验、自定义与重置「播放动画」菜单分组和显示别名。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    get_p = sub.add_parser("get", help="查看当前角色的自定义素材分组", parents=[base])
    _target_char_args(get_p)
    get_p.add_argument("--with-preview", action="store_true")

    sub.add_parser("schema", help="输出素材分组 JSON Schema 与示例", parents=[base])

    val_p = sub.add_parser("validate", help="校验一份素材分组 JSON 并预览菜单效果", parents=[base])
    _target_char_args(val_p)
    val_p.add_argument("--file", default=None)
    val_p.add_argument("--json-data", dest="inline_json", default=None)
    val_p.add_argument("--payload", dest="inline_json_alt", default=None)

    set_p = sub.add_parser("set", help="整角色替换自定义素材分组", parents=[base])
    _target_char_args(set_p)
    set_p.add_argument("--file", default=None)
    set_p.add_argument("--json-data", dest="inline_json", default=None)
    set_p.add_argument("--payload", dest="inline_json_alt", default=None)
    set_p.add_argument("--dry-run", action="store_true")

    cat_p = sub.add_parser("set-category", help="设置指定分类的分组模式（auto/flat/prefix/custom）", parents=[base])
    _target_char_args(cat_p)
    cat_p.add_argument("category")
    cat_p.add_argument("--mode", required=True, choices=ag.VALID_CATEGORY_MODES)
    cat_p.add_argument("--ungrouped", choices=ag.VALID_UNGROUPED_MODES, default=None)
    cat_p.add_argument("--ungrouped-label", default=None)
    cat_p.add_argument("--threshold", type=int, default=None)
    cat_p.add_argument("--min-items", type=int, default=None)
    cat_p.add_argument("--prefix-min", type=int, default=None)
    cat_p.add_argument("--prefix-max", type=int, default=None)
    cat_p.add_argument("--dry-run", action="store_true")

    up_p = sub.add_parser("upsert-group", help="新建或更新分类内的一个自定义子分组", parents=[base])
    _target_char_args(up_p)
    up_p.add_argument("category")
    up_p.add_argument("group_id")
    up_p.add_argument("--label", required=True)
    up_p.add_argument("--items", default=None)
    up_p.add_argument("--items-file", default=None)
    up_p.add_argument("--prefixes", default=None)
    up_p.add_argument("--keywords", default=None)
    up_p.add_argument("--position", type=int, default=None)
    up_p.add_argument("--dry-run", action="store_true")

    rm_p = sub.add_parser("remove-group", help="删除分类内的一个自定义子分组", parents=[base])
    _target_char_args(rm_p)
    rm_p.add_argument("category")
    rm_p.add_argument("group_id")
    rm_p.add_argument("--dry-run", action="store_true")

    alias_p = sub.add_parser("set-alias", help="设置或清除单个动画的菜单显示别名（空串清除）", parents=[base])
    _target_char_args(alias_p)
    alias_p.add_argument("anim_name")
    alias_p.add_argument("display_label")
    alias_p.add_argument("--dry-run", action="store_true")

    pin_p = sub.add_parser("pin-group", help="新建或更新置顶自定义分组（跨分类收藏夹）", parents=[base])
    _target_char_args(pin_p)
    pin_p.add_argument("group_id")
    pin_p.add_argument("--label", required=True)
    pin_p.add_argument("--items", default=None)
    pin_p.add_argument("--items-file", default=None)
    pin_p.add_argument("--position", type=int, default=None)
    pin_p.add_argument("--dry-run", action="store_true")

    unpin_p = sub.add_parser("unpin-group", help="移除置顶自定义分组", parents=[base])
    _target_char_args(unpin_p)
    unpin_p.add_argument("group_id")
    unpin_p.add_argument("--dry-run", action="store_true")

    meta_p = sub.add_parser("set-category-meta", help="重命名或隐藏/显示顶层动画分类", parents=[base])
    _target_char_args(meta_p)
    meta_p.add_argument("category")
    meta_p.add_argument("--label", default=None)
    meta_p.add_argument("--hidden", default=None)
    meta_p.add_argument("--dry-run", action="store_true")

    ord_p = sub.add_parser("set-category-order", help="调整「播放动画」顶层分类顺序", parents=[base])
    _target_char_args(ord_p)
    ord_p.add_argument("order", help="逗号分隔或 JSON 数组的分类 id；空串恢复默认顺序")
    ord_p.add_argument("--dry-run", action="store_true")

    exp_p = sub.add_parser("export", help="导出当前角色的分组方案供备份或分享", parents=[base])
    _target_char_args(exp_p)
    exp_p.add_argument("path", nargs="?")

    imp_p = sub.add_parser("import", help="导入一份素材分组方案 JSON", parents=[base])
    _target_char_args(imp_p)
    imp_p.add_argument("--file", required=True)
    imp_p.add_argument("--dry-run", action="store_true")

    rst_p = sub.add_parser("reset", help="恢复默认自动分组", parents=[base])
    _target_char_args(rst_p)
    rst_p.add_argument("--all", action="store_true", help="清空全部角色的自定义分组")
    rst_p.add_argument("--dry-run", action="store_true")

    return parser


def _inline_json_arg(args: argparse.Namespace) -> str | None:
    return getattr(args, "inline_json", None) or getattr(args, "inline_json_alt", None)


def _extract_character_plan(raw: Any, char_id: str) -> Any:
    """兼容三种输入形态：单角色 plan / export 包装对象 / 整份 animation-groups.json。"""
    if isinstance(raw, dict):
        if "plan" in raw and isinstance(raw["plan"], dict):
            return raw["plan"]
        if "characters" in raw and isinstance(raw["characters"], dict):
            chars = raw["characters"]
            if char_id in chars:
                return chars[char_id]
            if len(chars) == 1:
                return next(iter(chars.values()))
    return raw


def _character_context(root: Path, args: argparse.Namespace):
    spec, char_id, global_cfg, pet_cfg, err = common.resolve_character_spec(root, args)
    if spec is None:
        return None, None, None, None, err
    catalog = GraphCatalog(spec.animations)
    policy = common.policy_for_config(pet_cfg)
    available_names = {anim.name for anim in spec.animations}
    known_categories = {cat_id for cat_id, _label, _names in ag.raw_category_buckets(catalog)}
    return spec, catalog, policy, (available_names, known_categories), ""


def _commit_plan(
    root: Path,
    args: argparse.Namespace,
    spec,
    catalog: GraphCatalog,
    policy,
    available_names: set[str],
    known_categories: set[str],
    new_plan: dict[str, Any],
    *,
    extra: dict[str, Any] | None = None,
) -> int:
    validation = ag.validate_character_plan(
        new_plan,
        available_names=available_names,
        known_categories=known_categories,
    )
    if not validation.ok:
        return common.fail(
            "；".join(validation.errors),
            args,
            errors=list(validation.errors),
            warnings=list(validation.warnings),
        )
    dry_run = bool(getattr(args, "dry_run", False))
    store = store_for(root)
    applied = validation.normalized
    if not dry_run:
        try:
            applied = store.save_character(spec.id, applied)
        except (OSError, TimeoutError, ValueError) as exc:
            return common.fail(f"保存失败：{exc}", args)
    resolved = ag.resolve_animation_menu(catalog, policy, applied)
    payload: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "character": spec.id,
        "file": str(animation_groups_path(root)),
        "warnings": list(validation.warnings),
        "summary": ag.plan_summary(applied),
        "plan": applied,
        "preview": resolved.as_dict(),
    }
    if extra:
        payload.update(extra)
    return common.emit(payload, args)


def _cmd_get(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, _ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    store = store_for(root)
    plan = store.plan_for(spec.id)
    payload: dict[str, Any] = {
        "ok": True,
        "character": spec.id,
        "file": str(animation_groups_path(root)),
        "summary": store.summary_for(spec.id),
        "plan": plan if plan is not None else ag.empty_character_plan(),
    }
    if bool(getattr(args, "with_preview", False)):
        payload["preview"] = ag.resolve_animation_menu(catalog, policy, plan).as_dict()
    return common.emit(payload, args)


def _cmd_schema(args: argparse.Namespace, root: Path) -> int:
    return common.emit(_schema_payload(), args)


def _cmd_validate(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    ok, raw, read_err = common.read_json_input(
        file_path=getattr(args, "file", None),
        inline_json=_inline_json_arg(args),
    )
    if not ok:
        return common.fail(read_err, args)
    available_names, known_categories = ctx
    candidate = _extract_character_plan(raw, spec.id)
    result = ag.validate_character_plan(
        candidate,
        available_names=available_names,
        known_categories=known_categories,
    )
    payload: dict[str, Any] = {
        "ok": result.ok,
        "character": spec.id,
        "errors": list(result.errors),
        "warnings": list(result.warnings),
        "summary": ag.plan_summary(result.normalized),
        "normalized": result.normalized,
    }
    if result.ok:
        payload["preview"] = ag.resolve_animation_menu(
            catalog, policy, result.normalized
        ).as_dict()
    return common.emit(payload, args, exit_code=0 if result.ok else 1)


def _cmd_set(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    ok, raw, read_err = common.read_json_input(
        file_path=getattr(args, "file", None),
        inline_json=_inline_json_arg(args),
    )
    if not ok:
        return common.fail(read_err, args)
    available_names, known_categories = ctx
    candidate = _extract_character_plan(raw, spec.id)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, candidate
    )


def _cmd_set_category(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    current = store_for(root).plan_for(spec.id)
    try:
        updated = ag.set_category_rule(
            current,
            args.category,
            mode=args.mode,
            ungrouped=args.ungrouped,
            ungrouped_label=args.ungrouped_label,
            threshold=args.threshold,
            min_items=args.min_items,
            prefix_min=args.prefix_min,
            prefix_max=args.prefix_max,
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, updated
    )


def _cmd_upsert_group(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx

    items = None
    if args.items is not None or args.items_file is not None:
        ok, parsed_items, parse_err = common.parse_name_list(
            args.items, file_path=args.items_file
        )
        if not ok:
            return common.fail(parse_err, args)
        items = parsed_items

    prefixes = None
    if args.prefixes is not None:
        ok, parsed_prefixes, parse_err = common.parse_name_list(args.prefixes)
        if not ok:
            return common.fail(parse_err, args)
        prefixes = parsed_prefixes

    keywords = None
    if args.keywords is not None:
        ok, parsed_keywords, parse_err = common.parse_name_list(args.keywords)
        if not ok:
            return common.fail(parse_err, args)
        keywords = parsed_keywords

    current = store_for(root).plan_for(spec.id)
    try:
        updated = ag.upsert_group(
            current,
            args.category,
            args.group_id,
            label=args.label,
            items=items,
            match_prefixes=prefixes,
            match_keywords=keywords,
            position=args.position,
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, updated
    )


def _cmd_remove_group(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    current = store_for(root).plan_for(spec.id)
    updated, removed = ag.remove_group(current, args.category, args.group_id)
    if not removed:
        return common.fail(
            f"在分类「{args.category}」中未找到分组：{args.group_id}", args
        )
    return _commit_plan(
        root,
        args,
        spec,
        catalog,
        policy,
        available_names,
        known_categories,
        updated,
        extra={"removed_group": args.group_id},
    )


def _cmd_set_alias(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    current = store_for(root).plan_for(spec.id)
    try:
        updated = ag.set_alias(current, args.anim_name, args.display_label)
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, updated
    )


def _cmd_pin_group(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    ok, items, parse_err = common.parse_name_list(
        args.items, file_path=args.items_file
    )
    if not ok:
        return common.fail(parse_err, args)
    current = store_for(root).plan_for(spec.id)
    try:
        updated = ag.upsert_pinned_group(
            current,
            args.group_id,
            label=args.label,
            items=items,
            position=args.position,
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, updated
    )


def _cmd_unpin_group(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    current = store_for(root).plan_for(spec.id)
    updated, removed = ag.remove_pinned_group(current, args.group_id)
    if not removed:
        return common.fail(f"未找到置顶分组：{args.group_id}", args)
    return _commit_plan(
        root,
        args,
        spec,
        catalog,
        policy,
        available_names,
        known_categories,
        updated,
        extra={"removed_pinned_group": args.group_id},
    )


def _cmd_set_category_meta(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    hidden = None
    if args.hidden is not None:
        ok, parsed = common.parse_bool_flag(args.hidden)
        if not ok:
            return common.fail("--hidden 需要 true/false", args)
        hidden = parsed
    if args.label is None and hidden is None:
        return common.fail("请至少提供 --label 或 --hidden 之一", args)
    current = store_for(root).plan_for(spec.id)
    try:
        updated = ag.set_category_meta(
            current, args.category, label=args.label, hidden=hidden
        )
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, updated
    )


def _cmd_set_category_order(args: argparse.Namespace, root: Path) -> int:
    spec, catalog, policy, ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    available_names, known_categories = ctx
    ok, items, parse_err = common.parse_name_list(args.order)
    if not ok:
        return common.fail(parse_err, args)
    current = store_for(root).plan_for(spec.id)
    try:
        updated = ag.set_category_order(current, items)
    except ValueError as exc:
        return common.fail(str(exc), args)
    return _commit_plan(
        root, args, spec, catalog, policy, available_names, known_categories, updated
    )


def _cmd_export(args: argparse.Namespace, root: Path) -> int:
    spec, _catalog, _policy, _ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    store = store_for(root)
    plan = store.plan_for(spec.id) or ag.empty_character_plan()
    doc = {
        "schema_version": ag.ANIMATION_GROUPS_SCHEMA_VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "character": spec.id,
        "plan": plan,
    }
    if args.path:
        target = Path(args.path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            return common.fail(f"导出失败：{type(exc).__name__}", args)
        return common.emit({"ok": True, "character": spec.id, "path": str(target)}, args)
    return common.emit({"ok": True, **doc}, args)


def _cmd_import(args: argparse.Namespace, root: Path) -> int:
    return _cmd_set(args, root)


def _cmd_reset(args: argparse.Namespace, root: Path) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    store = store_for(root)
    if bool(getattr(args, "all", False)):
        before = store.customized_characters()
        cleared = len(before) if dry_run else store.reset_all()
        return common.emit(
            {
                "ok": True,
                "dry_run": dry_run,
                "scope": "all",
                "cleared_count": cleared,
                "cleared_characters": before,
                "file": str(animation_groups_path(root)),
            },
            args,
        )
    spec, _catalog, _policy, _ctx, err = _character_context(root, args)
    if spec is None:
        return common.fail(err, args)
    had = store.plan_for(spec.id) is not None
    cleared = had if dry_run else store.reset_character(spec.id)
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "scope": "character",
            "character": spec.id,
            "cleared": bool(cleared),
            "file": str(animation_groups_path(root)),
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
        "get": _cmd_get,
        "schema": _cmd_schema,
        "validate": _cmd_validate,
        "set": _cmd_set,
        "set-category": _cmd_set_category,
        "upsert-group": _cmd_upsert_group,
        "remove-group": _cmd_remove_group,
        "set-alias": _cmd_set_alias,
        "pin-group": _cmd_pin_group,
        "unpin-group": _cmd_unpin_group,
        "set-category-meta": _cmd_set_category_meta,
        "set-category-order": _cmd_set_category_order,
        "export": _cmd_export,
        "import": _cmd_import,
        "reset": _cmd_reset,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
