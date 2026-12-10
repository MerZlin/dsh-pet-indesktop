"""``petcore catalog``：角色、动画目录与「播放动画」菜单预览的只读查询（零 Qt）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from ..engine.animation_groups import (
    STANDARD_CATEGORY_LABELS,
    resolve_animation_menu,
)
from ..engine.animation_policy import CATEGORY_LABELS, category_of
from ..engine.catalog import GraphCatalog
from ..storage.animation_groups import store_for
from . import common


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore catalog",
        description="只读查询桌宠角色、动画清单、播放策略与播放动画菜单预览。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("characters", help="列出全部可用角色", parents=[base])

    anims = sub.add_parser("animations", help="列出指定角色的动画清单", parents=[base])
    anims.add_argument("--character", default=None)
    anims.add_argument("--slot", type=int, default=0)
    anims.add_argument("--category", default=None)
    anims.add_argument("--query", default="")

    preview = sub.add_parser("menu-preview", help="预览「播放动画」菜单最终结构", parents=[base])
    preview.add_argument("--character", default=None)
    preview.add_argument("--slot", type=int, default=0)
    return parser


def _cmd_characters(args: argparse.Namespace, root: Path) -> int:
    global_cfg = common.load_config(root, 0, persist=False)
    specs, diagnostics = common.load_all_characters(
        root, global_cfg, common.extra_mod_dirs(args)
    )
    slot_chars = common.active_slots_and_characters(root, global_cfg)
    slots_by_char: dict[str, list[int]] = {}
    for slot, cid in slot_chars.items():
        slots_by_char.setdefault(cid, []).append(slot)
    group_store = store_for(root)

    items: list[dict[str, Any]] = []
    for spec in specs:
        alias = global_cfg.character_alias(spec.id)
        summary = group_store.summary_for(spec.id)
        unique_anim_names = {anim.name for anim in spec.animations}
        items.append(
            {
                "id": spec.id,
                "name": str(spec.name or spec.id),
                "alias": alias,
                "display_name": alias or str(spec.name or spec.id),
                "owner": spec.owner,
                "media_kind": spec.media_kind,
                "animation_count": len(unique_anim_names),
                "clip_count": len(spec.animations),
                "has_body_box": spec.body_box is not None,
                "has_head_box": spec.head_box is not None,
                "active_slots": sorted(slots_by_char.get(spec.id, ())),
                "animation_groups": summary,
            }
        )
    return common.emit(
        {
            "ok": True,
            "count": len(items),
            "characters": items,
            "diagnostics": list(diagnostics[:20]),
        },
        args,
    )


def _cmd_animations(args: argparse.Namespace, root: Path) -> int:
    spec, char_id, global_cfg, pet_cfg, err = common.resolve_character_spec(root, args)
    if spec is None:
        return common.fail(err, args)
    catalog = GraphCatalog(spec.animations)
    policy = common.policy_for_config(pet_cfg)
    plan = store_for(root).plan_for(spec.id)
    resolved = resolve_animation_menu(catalog, policy, plan)
    effective_paths = resolved.effective_paths()
    aliases = (plan or {}).get("aliases") or {}

    category_filter = str(getattr(args, "category", None) or "").strip().lower()
    query = str(getattr(args, "query", "") or "").strip().casefold()

    grouped_specs: dict[str, list] = {}
    for anim in spec.animations:
        grouped_specs.setdefault(anim.name, []).append(anim)

    rows: list[dict[str, Any]] = []
    for name, anim_specs in grouped_specs.items():
        first = anim_specs[0]
        cat = category_of(first)
        menu_cat = f"event:{first.event_group}" if first.event_group else cat
        display_label = str(aliases.get(name) or name)
        auto_allowed = any(policy.auto_allowed(item) for item in anim_specs)
        manual_allowed = any(policy.manual_allowed(item) for item in anim_specs)
        menu_paths = effective_paths.get(name, [])

        if category_filter and category_filter not in {cat.lower(), menu_cat.lower()}:
            continue
        if query:
            haystack = " ".join((name, display_label, cat, menu_cat, *menu_paths)).casefold()
            if query not in haystack:
                continue

        rows.append(
            {
                "name": name,
                "display_label": display_label,
                "graph": first.graph.name,
                "category": cat,
                "menu_category": menu_cat,
                "category_label": STANDARD_CATEGORY_LABELS.get(cat) or CATEGORY_LABELS.get(cat, cat),
                "event_group": first.event_group,
                "locate": first.locate,
                "loop": bool(first.loop),
                "variants": len(anim_specs),
                "auto_allowed": auto_allowed,
                "manual_allowed": manual_allowed,
                "effective_menu_paths": menu_paths,
            }
        )

    return common.emit(
        {
            "ok": True,
            "character": {
                "id": spec.id,
                "name": str(spec.name or spec.id),
                "alias": global_cfg.character_alias(spec.id),
                "slot": common.resolve_slot(args),
            },
            "count": len(rows),
            "animations": rows,
        },
        args,
    )


def _cmd_menu_preview(args: argparse.Namespace, root: Path) -> int:
    spec, _char_id, global_cfg, pet_cfg, err = common.resolve_character_spec(root, args)
    if spec is None:
        return common.fail(err, args)
    catalog = GraphCatalog(spec.animations)
    policy = common.policy_for_config(pet_cfg)
    group_store = store_for(root)
    plan = group_store.plan_for(spec.id)
    resolved = resolve_animation_menu(catalog, policy, plan)
    return common.emit(
        {
            "ok": True,
            "character": {
                "id": spec.id,
                "name": str(spec.name or spec.id),
                "alias": global_cfg.character_alias(spec.id),
                "slot": common.resolve_slot(args),
            },
            "summary": group_store.summary_for(spec.id),
            "menu": resolved.as_dict(),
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
        "characters": _cmd_characters,
        "animations": _cmd_animations,
        "menu-preview": _cmd_menu_preview,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
