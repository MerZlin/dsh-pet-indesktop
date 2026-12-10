"""``petcore pets``：多宠 slot 只读视图与状态汇总（零 Qt、零网络）。"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

from .. import paths
from ..interop.memory import MemoryStore
from ..storage.animation_groups import store_for as anim_group_store_for
from ..storage.todos import peek_state as peek_todo_state
from . import common
from .memory_cli import memory_root

_PET_CONFIG_RE = re.compile(r"^config-pet-(\d+)\.json$")


def _discover_slots(root: Path, global_cfg) -> tuple[set[int], list[int]]:
    raw_active = global_cfg.get("active_pets") or [0]
    active: set[int] = {0}
    for item in raw_active:
        try:
            slot = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= slot <= 128:
            active.add(slot)
    known = set(active)
    try:
        for child in Path(root).iterdir():
            match = _PET_CONFIG_RE.match(child.name)
            if match:
                slot = int(match.group(1))
                if 0 <= slot <= 128:
                    known.add(slot)
    except OSError:
        pass
    return active, sorted(known)


def _todo_counts(root: Path, slot: int, pet_cfg) -> dict[str, int]:
    todo_dir = paths.feature_data_dir(root, "reminder.todo")
    legacy = pet_cfg.get("todo_items") or []
    try:
        state, _v2 = peek_todo_state(todo_dir, slot, legacy=legacy)
    except (OSError, ValueError, TypeError):
        return {"total": 0, "active": 0, "archived": 0}
    items = state.get("items") or []
    archived = sum(1 for x in items if x.get("archived"))
    return {
        "total": len(items),
        "active": len(items) - archived,
        "archived": archived,
    }


def _pet_entry(
    root: Path,
    slot: int,
    *,
    active: bool,
    global_cfg,
    char_names: dict[str, str],
    detailed: bool,
) -> dict[str, Any]:
    pet_cfg = global_cfg if slot == 0 else common.load_config(root, slot, persist=False)
    char_id = str(pet_cfg.get("character") or "").strip()
    alias = global_cfg.character_alias(char_id) if char_id else ""
    group_summary = anim_group_store_for(root).summary_for(char_id)
    todos = _todo_counts(root, slot, pet_cfg)
    entry: dict[str, Any] = {
        "slot": slot,
        "active": active,
        "character": char_id,
        "character_name": char_names.get(char_id, char_id),
        "character_alias": alias,
        "scale": pet_cfg.get("scale"),
        "no_move": bool(pet_cfg.get("no_move", False)),
        "lock_position": bool(pet_cfg.get("lock_position", False)),
        "screen_name": str(pet_cfg.get("screen_name") or ""),
        "ai_persona": str(global_cfg.get("ai_persona") or ""),
        "todo_active": todos["active"],
        "todo_total": todos["total"],
        "has_custom_anim_groups": bool(group_summary.get("customized")),
        "config_file": str(common.config_file_path(root, slot)),
    }
    if detailed:
        mem_stats = MemoryStore(memory_root(root), char_id or "default").stats()
        entry.update(
            {
                "animation_groups": group_summary,
                "animation_policy": {
                    "auto_off": list(pet_cfg.get("anim_auto_off") or []),
                    "blocked": list(pet_cfg.get("anim_blocked") or []),
                    "random_auto": bool(pet_cfg.get("anim_random_auto", True)),
                },
                "todos": todos,
                "memory": {
                    "entries": mem_stats["entries"],
                    "active": mem_stats["active"],
                    "pinned": mem_stats["pinned"],
                },
            }
        )
    return entry


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    global_cfg = common.load_config(root, 0, persist=False)
    specs, _diag = common.load_all_characters(root, global_cfg, common.extra_mod_dirs(args))
    char_names = {spec.id: spec.name for spec in specs}
    active_slots, all_slots = _discover_slots(root, global_cfg)
    include_inactive = bool(getattr(args, "include_inactive", False))
    slots = all_slots if include_inactive else sorted(active_slots)
    pets = [
        _pet_entry(
            root,
            slot,
            active=slot in active_slots,
            global_cfg=global_cfg,
            char_names=char_names,
            detailed=False,
        )
        for slot in slots
    ]
    return common.emit(
        {
            "ok": True,
            "data_root": str(root),
            "active_slots": sorted(active_slots),
            "count": len(pets),
            "pets": pets,
        },
        args,
    )


def _cmd_info(args: argparse.Namespace, root: Path) -> int:
    try:
        slot = int(getattr(args, "slot", 0) or 0)
    except (TypeError, ValueError):
        return common.fail(f"无效宠物编号：{args.slot}", args)
    if not 0 <= slot <= 128:
        return common.fail("宠物编号必须在 0–128 之间", args)
    global_cfg = common.load_config(root, 0, persist=False)
    active_slots, all_slots = _discover_slots(root, global_cfg)
    if slot not in all_slots:
        return common.fail(
            f"未找到宠物 slot={slot}（已有 slot：{', '.join(str(s) for s in all_slots)}）",
            args,
        )
    specs, _diag = common.load_all_characters(root, global_cfg, common.extra_mod_dirs(args))
    char_names = {spec.id: spec.name for spec in specs}
    return common.emit(
        {
            "ok": True,
            "pet": _pet_entry(
                root,
                slot,
                active=slot in active_slots,
                global_cfg=global_cfg,
                char_names=char_names,
                detailed=True,
            ),
        },
        args,
    )


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore pets",
        description="查询多宠 slot 的只读状态与配置映射（窗口增减仍由桌宠主程序控制）。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出活跃宠物（可选包含历史 slot）", parents=[base])
    p_list.add_argument("--include-inactive", action="store_true")

    p_info = sub.add_parser("info", help="查看单个宠物 slot 的完整只读摘要", parents=[base])
    p_info.add_argument("--slot", type=int, default=0)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code or 0)
    root = common.resolve_root(args)
    handlers = {
        "list": _cmd_list,
        "info": _cmd_info,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
