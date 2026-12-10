"""``petcore todo``：按宠 slot 管理 v2 待办与定时提醒（零 Qt、零网络）。"""

from __future__ import annotations

import argparse
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import paths
from ..storage.config_lock import config_write_lock
from ..storage.todos import (
    TodoStore,
    new_item,
    next_reminder,
    peek_state,
    todo_file_path,
    validate,
)
from . import common

TODO_OWNER = "reminder.todo"


def _todo_dir(root: Path) -> Path:
    return paths.feature_data_dir(root, TODO_OWNER)


def _validate_slot(args: argparse.Namespace) -> tuple[bool, int, str]:
    raw = getattr(args, "slot", 0)
    try:
        slot = int(0 if raw is None else raw)
    except (TypeError, ValueError):
        return False, 0, f"无效的宠物编号：{raw}"
    if not 0 <= slot <= 128:
        return False, 0, "宠物编号必须在 0–128 之间"
    return True, slot, ""


def _legacy_items(root: Path, slot: int) -> list[str]:
    cfg = common.load_config(root, slot, persist=False)
    raw = cfg.get("todo_items")
    return [str(x) for x in raw if isinstance(x, str)] if isinstance(raw, list) else []


def _read_optional_doc(args: argparse.Namespace) -> tuple[bool, dict[str, Any], str]:
    file_path = getattr(args, "file", None)
    payload = getattr(args, "payload", None)
    if not file_path and payload is None:
        return True, {}, ""
    ok, raw, err = common.read_json_input(file_path=file_path, inline_json=payload)
    if not ok:
        return False, {}, err
    if not isinstance(raw, dict):
        return False, {}, "待办 JSON 必须是对象"
    return True, raw, ""


def _normalize_schedule(
    kind: str, date_str: str, time_str: str
) -> tuple[str, str, str]:
    clean_kind = str(kind or "none").strip().lower()
    clean_date = str(date_str or "").strip()
    clean_time = str(time_str or "").strip()
    if clean_kind == "none":
        return "none", "", ""
    if clean_kind == "daily":
        return "daily", "", clean_time
    return clean_kind, clean_date, clean_time


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    tdir = _todo_dir(root)
    try:
        state, persisted = peek_state(tdir, slot, legacy=_legacy_items(root, slot))
    except (OSError, ValueError, TypeError) as exc:
        return common.fail(str(exc), args)

    items = list(state["items"])
    if not bool(getattr(args, "include_archived", False)):
        items = [item for item in items if not item.get("archived")]
    if bool(getattr(args, "enabled_only", False)):
        items = [item for item in items if item.get("enabled")]

    pet_cfg = common.load_config(root, slot, persist=False)
    lead = int(pet_cfg.get("todo_reminder_lead_minutes", 5) or 5)
    upcoming = next_reminder(state, datetime.now(), lead_minutes=lead)

    return common.emit(
        {
            "ok": True,
            "slot": slot,
            "path": str(todo_file_path(tdir, slot)),
            "v2_exists": persisted,
            "reminder_enabled": bool(pet_cfg.get("todo_reminder_enabled", True)),
            "lead_minutes": lead,
            "total": len(state["items"]),
            "count": len(items),
            "next_reminder": upcoming,
            "items": items,
        },
        args,
    )


def _cmd_next(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    tdir = _todo_dir(root)
    try:
        state, persisted = peek_state(tdir, slot, legacy=_legacy_items(root, slot))
    except (OSError, ValueError, TypeError) as exc:
        return common.fail(str(exc), args)
    pet_cfg = common.load_config(root, slot, persist=False)
    lead_arg = getattr(args, "lead_minutes", None)
    lead = (
        int(lead_arg)
        if lead_arg is not None
        else int(pet_cfg.get("todo_reminder_lead_minutes", 5) or 5)
    )
    upcoming = next_reminder(state, datetime.now(), lead_minutes=lead)
    return common.emit(
        {
            "ok": True,
            "slot": slot,
            "v2_exists": persisted,
            "reminder_enabled": bool(pet_cfg.get("todo_reminder_enabled", True)),
            "lead_minutes": max(0, min(60, lead)),
            "next_reminder": upcoming,
        },
        args,
    )


def _mutate(
    root: Path,
    slot: int,
    *,
    dry_run: bool,
    mutator,
) -> tuple[bool, dict[str, Any], str]:
    tdir = _todo_dir(root)
    legacy = _legacy_items(root, slot)
    if dry_run:
        try:
            state, persisted = peek_state(tdir, slot, legacy=legacy)
            updated, meta = mutator(deepcopy(state))
            validate(updated)
        except (OSError, ValueError, TypeError) as exc:
            return False, {}, str(exc)
        return (
            True,
            {
                "ok": True,
                "slot": slot,
                "dry_run": True,
                "written": False,
                "v2_exists": persisted,
                "path": str(todo_file_path(tdir, slot)),
                **meta,
                "total": len(updated["items"]),
            },
            "",
        )

    with config_write_lock(root):
        try:
            store = TodoStore(tdir, slot, legacy=legacy, lock_root=None)
            updated, meta = mutator(deepcopy(store.state))
            validate(updated)
            store.save(updated)
        except (OSError, ValueError, TypeError) as exc:
            return False, {}, str(exc)
    return (
        True,
        {
            "ok": True,
            "slot": slot,
            "dry_run": False,
            "written": True,
            "v2_exists": True,
            "path": str(todo_file_path(tdir, slot)),
            **meta,
            "total": len(updated["items"]),
        },
        "",
    )


def _cmd_add(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    ok_doc, doc, err = _read_optional_doc(args)
    if not ok_doc:
        return common.fail(err, args)

    title = args.title if args.title is not None else doc.get("title", "")
    clean_title = str(title or "").strip()
    if not clean_title:
        return common.fail("请输入待办内容（title 不能为空）", args)

    raw_kind = args.kind if args.kind is not None else doc.get("kind", "none")
    raw_date = args.date if args.date is not None else doc.get("date", "")
    raw_time = args.time if args.time is not None else doc.get("time", "")
    kind, date_str, time_str = _normalize_schedule(
        str(raw_kind or "none"), str(raw_date or ""), str(raw_time or "")
    )
    enabled = not bool(getattr(args, "disabled", False))
    if "enabled" in doc and not getattr(args, "disabled", False):
        enabled = bool(doc["enabled"])

    entry = new_item(clean_title, kind=kind, date=date_str, time=time_str)
    entry["enabled"] = enabled

    def apply(state: dict) -> tuple[dict, dict]:
        state["items"].append(entry)
        return state, {"item": entry}

    ok_m, payload, err = _mutate(
        root, slot, dry_run=bool(getattr(args, "dry_run", False)), mutator=apply
    )
    if not ok_m:
        return common.fail(err, args)
    return common.emit(payload, args)


def _cmd_update(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    ok_doc, doc, err = _read_optional_doc(args)
    if not ok_doc:
        return common.fail(err, args)

    target_id = str(args.id or "").strip()
    enabled_opt: bool | None = None
    if args.enabled is not None:
        valid_b, parsed_b = common.parse_bool_flag(args.enabled)
        if not valid_b:
            return common.fail(f"无效布尔值 --enabled={args.enabled}", args)
        enabled_opt = parsed_b
    elif "enabled" in doc:
        enabled_opt = bool(doc["enabled"])

    archived_opt: bool | None = None
    if args.archived is not None:
        valid_b, parsed_b = common.parse_bool_flag(args.archived)
        if not valid_b:
            return common.fail(f"无效布尔值 --archived={args.archived}", args)
        archived_opt = parsed_b
    elif "archived" in doc:
        archived_opt = bool(doc["archived"])

    def apply(state: dict) -> tuple[dict, dict]:
        entry = next((x for x in state["items"] if x["id"] == target_id), None)
        if entry is None:
            raise ValueError(f"未找到待办条目：{target_id}")

        new_title = (
            args.title
            if args.title is not None
            else (doc["title"] if "title" in doc else entry["title"])
        )
        if not str(new_title or "").strip():
            raise ValueError("待办内容不能为空")

        raw_kind = (
            args.kind
            if args.kind is not None
            else (doc["kind"] if "kind" in doc else entry["kind"])
        )
        raw_date = (
            args.date
            if args.date is not None
            else (doc["date"] if "date" in doc else entry["date"])
        )
        raw_time = (
            args.time
            if args.time is not None
            else (doc["time"] if "time" in doc else entry["time"])
        )
        kind, date_str, time_str = _normalize_schedule(
            str(raw_kind or "none"), str(raw_date or ""), str(raw_time or "")
        )
        schedule_changed = (kind, date_str, time_str) != (
            entry["kind"],
            entry["date"],
            entry["time"],
        )
        entry["title"] = str(new_title).strip()
        entry["kind"] = kind
        entry["date"] = date_str
        entry["time"] = time_str
        if schedule_changed:
            entry["marks"] = {}
            if archived_opt is None:
                entry["archived"] = False
        if enabled_opt is not None:
            entry["enabled"] = enabled_opt
        if archived_opt is not None:
            entry["archived"] = archived_opt
        return state, {"item": deepcopy(entry), "schedule_changed": schedule_changed}

    ok_m, payload, err = _mutate(
        root, slot, dry_run=bool(getattr(args, "dry_run", False)), mutator=apply
    )
    if not ok_m:
        return common.fail(err, args)
    return common.emit(payload, args)


def _cmd_toggle(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    target_id = str(args.id or "").strip()
    explicit: bool | None = None
    if args.enabled is not None:
        valid_b, parsed_b = common.parse_bool_flag(args.enabled)
        if not valid_b:
            return common.fail(f"无效布尔值 --enabled={args.enabled}", args)
        explicit = parsed_b

    def apply(state: dict) -> tuple[dict, dict]:
        entry = next((x for x in state["items"] if x["id"] == target_id), None)
        if entry is None:
            raise ValueError(f"未找到待办条目：{target_id}")
        entry["enabled"] = (not bool(entry["enabled"])) if explicit is None else explicit
        return state, {"item": deepcopy(entry)}

    ok_m, payload, err = _mutate(
        root, slot, dry_run=bool(getattr(args, "dry_run", False)), mutator=apply
    )
    if not ok_m:
        return common.fail(err, args)
    return common.emit(payload, args)


def _cmd_archive(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    target_id = str(args.id or "").strip()
    unarchive = bool(getattr(args, "unarchive", False))

    def apply(state: dict) -> tuple[dict, dict]:
        entry = next((x for x in state["items"] if x["id"] == target_id), None)
        if entry is None:
            raise ValueError(f"未找到待办条目：{target_id}")
        entry["archived"] = not unarchive
        return state, {"item": deepcopy(entry)}

    ok_m, payload, err = _mutate(
        root, slot, dry_run=bool(getattr(args, "dry_run", False)), mutator=apply
    )
    if not ok_m:
        return common.fail(err, args)
    return common.emit(payload, args)


def _cmd_delete(args: argparse.Namespace, root: Path) -> int:
    ok, slot, err = _validate_slot(args)
    if not ok:
        return common.fail(err, args)
    target_id = str(args.id or "").strip()

    def apply(state: dict) -> tuple[dict, dict]:
        removed = next((x for x in state["items"] if x["id"] == target_id), None)
        if removed is None:
            raise ValueError(f"未找到待办条目：{target_id}")
        state["items"] = [x for x in state["items"] if x["id"] != target_id]
        return state, {"removed": deepcopy(removed)}

    ok_m, payload, err = _mutate(
        root, slot, dry_run=bool(getattr(args, "dry_run", False)), mutator=apply
    )
    if not ok_m:
        return common.fail(err, args)
    return common.emit(payload, args)


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore todo",
        description="按宠 slot 管理 v2 待办事项与定时提醒。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出指定宠物的待办事项", parents=[base])
    p_list.add_argument("--slot", type=int, default=0)
    p_list.add_argument("--include-archived", action="store_true")
    p_list.add_argument("--enabled-only", action="store_true")

    p_add = sub.add_parser("add", help="新增一条待办事项", parents=[base])
    p_add.add_argument("title", nargs="?", default=None)
    p_add.add_argument("--kind", choices=("none", "once", "daily"), default=None)
    p_add.add_argument("--date", default=None, help="一次性提醒日期 YYYY-MM-DD")
    p_add.add_argument("--time", default=None, help="提醒时间 HH:MM")
    p_add.add_argument("--disabled", action="store_true")
    p_add.add_argument("--file", default=None)
    p_add.add_argument("--payload", default=None)
    p_add.add_argument("--slot", type=int, default=0)
    p_add.add_argument("--dry-run", action="store_true")

    p_upd = sub.add_parser("update", help="编辑待办标题/定时/开关", parents=[base])
    p_upd.add_argument("id")
    p_upd.add_argument("--title", default=None)
    p_upd.add_argument("--kind", choices=("none", "once", "daily"), default=None)
    p_upd.add_argument("--date", default=None)
    p_upd.add_argument("--time", default=None)
    p_upd.add_argument("--enabled", default=None)
    p_upd.add_argument("--archived", default=None)
    p_upd.add_argument("--file", default=None)
    p_upd.add_argument("--payload", default=None)
    p_upd.add_argument("--slot", type=int, default=0)
    p_upd.add_argument("--dry-run", action="store_true")

    p_tog = sub.add_parser("toggle", help="切换待办启用状态", parents=[base])
    p_tog.add_argument("id")
    p_tog.add_argument("--enabled", default=None)
    p_tog.add_argument("--slot", type=int, default=0)
    p_tog.add_argument("--dry-run", action="store_true")

    p_arch = sub.add_parser("archive", help="归档或取消归档待办", parents=[base])
    p_arch.add_argument("id")
    p_arch.add_argument("--unarchive", action="store_true")
    p_arch.add_argument("--slot", type=int, default=0)
    p_arch.add_argument("--dry-run", action="store_true")

    p_del = sub.add_parser("delete", help="删除指定待办", parents=[base])
    p_del.add_argument("id")
    p_del.add_argument("--slot", type=int, default=0)
    p_del.add_argument("--dry-run", action="store_true")

    p_next = sub.add_parser("next", help="查看下一次即将触发的提醒", parents=[base])
    p_next.add_argument("--slot", type=int, default=0)
    p_next.add_argument("--lead-minutes", type=int, default=None)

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
        "add": _cmd_add,
        "update": _cmd_update,
        "toggle": _cmd_toggle,
        "archive": _cmd_archive,
        "delete": _cmd_delete,
        "next": _cmd_next,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
