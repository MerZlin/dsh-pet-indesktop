"""``petcore persona``：AI 人格卡读写与切换接口（零 Qt、零网络）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from .. import paths
from ..config import Config
from ..storage.config_lock import config_write_lock
from ..storage.personas import (
    CUSTOM_PERSONA,
    MAX_PRESETS,
    PersonaPreset,
    PersonaStore,
    new_user_id,
    validate_preset,
)
from . import common


def _store(root: Path, args: argparse.Namespace) -> PersonaStore:
    return PersonaStore.for_data_root(root, extra_mod_dirs=common.extra_mod_dirs(args))


def _card_payload(
    preset: PersonaPreset,
    *,
    bundled_ids: set[str],
    overridden: bool,
    active_id: str,
    include_prompt: bool,
) -> dict[str, Any]:
    if preset.id in bundled_ids:
        source = "overridden" if overridden else "builtin"
    else:
        source = "user"
    item = preset.as_dict(include_prompt=include_prompt)
    item.update(
        {
            "source": source,
            "builtin": preset.id in bundled_ids,
            "overridden": overridden,
            "active": preset.id == active_id,
        }
    )
    return item


def _read_prompt_arg(args: argparse.Namespace) -> tuple[bool, str | None, str]:
    prompt_file = getattr(args, "prompt_file", None)
    inline = getattr(args, "prompt", None)
    if prompt_file and inline is not None:
        return False, None, "--prompt 与 --prompt-file 只能二选一"
    if prompt_file:
        try:
            text = Path(str(prompt_file)).read_text(encoding="utf-8")
        except OSError as exc:
            return False, None, f"无法读取提示词文件：{type(exc).__name__}"
        return True, text, ""
    return True, inline, ""


def _read_optional_json_doc(args: argparse.Namespace) -> tuple[bool, dict[str, Any], str]:
    file_path = getattr(args, "file", None)
    payload = getattr(args, "payload", None)
    if not file_path and payload is None:
        return True, {}, ""
    ok, raw, err = common.read_json_input(file_path=file_path, inline_json=payload)
    if not ok:
        return False, {}, err
    if not isinstance(raw, dict):
        return False, {}, "人格卡 JSON 必须是对象"
    return True, raw, ""


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    store = _store(root, args)
    cfg = common.load_config(root, 0, persist=False)
    active_id = str(cfg.get("ai_persona") or "").strip()
    bundled_ids = store.bundled_ids()
    source_filter = str(getattr(args, "source", "all") or "all").strip().lower()
    query = str(getattr(args, "query", "") or "").strip().lower()
    include_prompt = bool(getattr(args, "include_prompt", False))

    items: list[dict[str, Any]] = []
    for preset in store.load_all():
        overridden = store.is_overridden(preset.id)
        entry = _card_payload(
            preset,
            bundled_ids=bundled_ids,
            overridden=overridden,
            active_id=active_id,
            include_prompt=include_prompt,
        )
        if source_filter != "all" and entry["source"] != source_filter:
            continue
        if query:
            hay = f"{preset.id} {preset.name} {preset.description}".lower()
            if query not in hay:
                continue
        items.append(entry)

    return common.emit(
        {
            "ok": True,
            "active_persona": active_id,
            "custom_prompt_configured": bool(str(cfg.get("ai_system_prompt") or "").strip()),
            "user_dir": str(store.user_dir),
            "bundled_dir": str(store.bundled_dir) if store.bundled_dir else "",
            "user_count": len(store.user_presets()),
            "max_user_presets": MAX_PRESETS,
            "count": len(items),
            "personas": items,
        },
        args,
    )


def _cmd_get(args: argparse.Namespace, root: Path) -> int:
    persona_id = str(args.id or "").strip()
    cfg = common.load_config(root, 0, persist=False)
    active_id = str(cfg.get("ai_persona") or "").strip()
    if persona_id == CUSTOM_PERSONA:
        custom_prompt = str(cfg.get("ai_system_prompt") or "")
        return common.emit(
            {
                "ok": True,
                "persona": {
                    "id": CUSTOM_PERSONA,
                    "name": "自定义提示词",
                    "description": "对应 config.json 中的 ai_system_prompt",
                    "source": "config",
                    "builtin": False,
                    "overridden": False,
                    "active": active_id == CUSTOM_PERSONA,
                    "prompt_length": len(custom_prompt),
                    "prompt": custom_prompt,
                },
            },
            args,
        )
    store = _store(root, args)
    preset = store.get(persona_id)
    if preset is None:
        return common.fail(f"未找到人格卡：{persona_id}", args)
    return common.emit(
        {
            "ok": True,
            "persona": _card_payload(
                preset,
                bundled_ids=store.bundled_ids(),
                overridden=store.is_overridden(preset.id),
                active_id=active_id,
                include_prompt=True,
            ),
        },
        args,
    )


def _activate_persona(root: Path, persona_id: str, *, dry_run: bool) -> dict[str, Any]:
    with config_write_lock(root):
        cfg = Config.load(root, persist=False)
        previous = str(cfg.get("ai_persona") or "")
        if not dry_run:
            cfg.set("ai_persona", persona_id)
            cfg.save()
    return {
        "previous_persona": previous,
        "active_persona": persona_id,
        "config_path": str(paths.config_path(root)),
    }


def _cmd_create(args: argparse.Namespace, root: Path) -> int:
    ok_doc, doc, err = _read_optional_json_doc(args)
    if not ok_doc:
        return common.fail(err, args)
    ok_p, cli_prompt, err = _read_prompt_arg(args)
    if not ok_p:
        return common.fail(err, args)

    raw_id = getattr(args, "id", None) or doc.get("id") or new_user_id()
    persona_id = str(raw_id).strip()
    if persona_id == CUSTOM_PERSONA:
        return common.fail(
            "id 'custom' 为内置保留名（对应 ai_system_prompt），请换一个 id",
            args,
        )
    name = (
        getattr(args, "name", None)
        if getattr(args, "name", None) is not None
        else doc.get("name", "")
    )
    description = (
        getattr(args, "description", None)
        if getattr(args, "description", None) is not None
        else doc.get("description", "")
    )
    prompt = cli_prompt if cli_prompt is not None else doc.get("prompt", "")

    store = _store(root, args)
    if store.get(persona_id) is not None or store.is_overridden(persona_id):
        return common.fail(
            f"人格卡 '{persona_id}' 已存在；如需修改或覆盖内置预设，请使用 petcore persona update {persona_id}",
            args,
        )
    try:
        clean_id, clean_name, clean_desc, clean_prompt = validate_preset(
            persona_id, str(name or ""), str(description or ""), str(prompt or "")
        )
    except ValueError as exc:
        return common.fail(str(exc), args)

    if len(store.user_presets()) >= MAX_PRESETS:
        return common.fail(f"最多保存 {MAX_PRESETS} 张人格卡", args)

    dry_run = bool(getattr(args, "dry_run", False))
    candidate = PersonaPreset(clean_id, clean_name, clean_desc, clean_prompt, False)
    if not dry_run:
        try:
            candidate = store.save(candidate)
        except (OSError, ValueError) as exc:
            return common.fail(str(exc), args)

    activation: dict[str, Any] | None = None
    if bool(getattr(args, "activate", False)):
        activation = _activate_persona(root, candidate.id, dry_run=dry_run)

    payload: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "written": not dry_run,
        "path": str(store.user_dir / f"{candidate.id}.json"),
        "persona": _card_payload(
            candidate,
            bundled_ids=store.bundled_ids(),
            overridden=True,
            active_id=candidate.id if activation else "",
            include_prompt=True,
        ),
    }
    if activation is not None:
        payload["activation"] = activation
    return common.emit(payload, args)


def _cmd_update(args: argparse.Namespace, root: Path) -> int:
    persona_id = str(args.id or "").strip()
    if persona_id == CUSTOM_PERSONA:
        return common.fail(
            "id 'custom' 对应设置键 ai_system_prompt，请改用 petcore settings set ai_system_prompt",
            args,
        )
    ok_doc, doc, err = _read_optional_json_doc(args)
    if not ok_doc:
        return common.fail(err, args)
    ok_p, cli_prompt, err = _read_prompt_arg(args)
    if not ok_p:
        return common.fail(err, args)

    store = _store(root, args)
    existing = store.get(persona_id)
    if existing is None:
        return common.fail(
            f"未找到人格卡 '{persona_id}'；如需新建，请使用 petcore persona create --id {persona_id}",
            args,
        )

    name = (
        args.name
        if args.name is not None
        else (doc["name"] if "name" in doc else existing.name)
    )
    description = (
        args.description
        if args.description is not None
        else (doc["description"] if "description" in doc else existing.description)
    )
    prompt = (
        cli_prompt
        if cli_prompt is not None
        else (doc["prompt"] if "prompt" in doc else existing.prompt)
    )

    try:
        clean_id, clean_name, clean_desc, clean_prompt = validate_preset(
            persona_id, str(name or ""), str(description or ""), str(prompt or "")
        )
    except ValueError as exc:
        return common.fail(str(exc), args)

    bundled_ids = store.bundled_ids()
    if (
        len(store.user_presets()) >= MAX_PRESETS
        and not store.is_overridden(clean_id)
    ):
        return common.fail(f"最多保存 {MAX_PRESETS} 张人格卡", args)

    dry_run = bool(getattr(args, "dry_run", False))
    updated = PersonaPreset(clean_id, clean_name, clean_desc, clean_prompt, False)
    if not dry_run:
        try:
            updated = store.save(updated)
        except (OSError, ValueError) as exc:
            return common.fail(str(exc), args)

    cfg = common.load_config(root, 0, persist=False)
    active_id = str(cfg.get("ai_persona") or "").strip()
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": not dry_run,
            "overrides_builtin": clean_id in bundled_ids,
            "path": str(store.user_dir / f"{clean_id}.json"),
            "persona": _card_payload(
                updated,
                bundled_ids=bundled_ids,
                overridden=True,
                active_id=active_id,
                include_prompt=True,
            ),
        },
        args,
    )


def _cmd_delete(args: argparse.Namespace, root: Path) -> int:
    persona_id = str(args.id or "").strip()
    if persona_id == CUSTOM_PERSONA:
        return common.fail("内置保留项 'custom' 不可删除", args)
    store = _store(root, args)
    bundled_ids = store.bundled_ids()
    if not store.is_overridden(persona_id):
        if persona_id in bundled_ids:
            return common.fail(
                f"'{persona_id}' 是只读内置预设，不可直接删除（若曾自定义覆盖，请用 petcore persona reset {persona_id} 还原）",
                args,
            )
        return common.fail(f"未找到用户人格卡：{persona_id}", args)

    dry_run = bool(getattr(args, "dry_run", False))
    deleted = True
    if not dry_run:
        deleted = store.delete(persona_id)
    cfg = common.load_config(root, 0, persist=False)
    was_active = str(cfg.get("ai_persona") or "").strip() == persona_id
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "deleted": deleted and not dry_run,
            "id": persona_id,
            "restored_builtin": persona_id in bundled_ids,
            "was_active": was_active,
        },
        args,
    )


def _cmd_reset(args: argparse.Namespace, root: Path) -> int:
    persona_id = str(args.id or "").strip()
    store = _store(root, args)
    bundled_ids = store.bundled_ids()
    if persona_id not in bundled_ids:
        return common.fail(
            f"'{persona_id}' 不是内置预设；如需删除自定义人格卡，请用 petcore persona delete {persona_id}",
            args,
        )
    had_override = store.is_overridden(persona_id)
    dry_run = bool(getattr(args, "dry_run", False))
    if had_override and not dry_run:
        store.reset_builtin(persona_id)
    preset = store.get(persona_id)
    cfg = common.load_config(root, 0, persist=False)
    active_id = str(cfg.get("ai_persona") or "").strip()
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "had_override": had_override,
            "reset": had_override and not dry_run,
            "persona": (
                _card_payload(
                    preset,
                    bundled_ids=bundled_ids,
                    overridden=False if not dry_run else had_override,
                    active_id=active_id,
                    include_prompt=False,
                )
                if preset is not None
                else None
            ),
        },
        args,
    )


def _cmd_activate(args: argparse.Namespace, root: Path) -> int:
    persona_id = str(args.id or "").strip()
    store = _store(root, args)
    if persona_id != CUSTOM_PERSONA and store.get(persona_id) is None:
        return common.fail(f"未找到人格卡：{persona_id}", args)
    dry_run = bool(getattr(args, "dry_run", False))
    result = _activate_persona(root, persona_id, dry_run=dry_run)
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": not dry_run,
            **result,
        },
        args,
    )


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore persona",
        description="管理 AI 人格卡（只写用户目录，绝不修改随包内置预设）。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出全部可用人格卡", parents=[base])
    p_list.add_argument(
        "--source", choices=("all", "builtin", "user", "overridden"), default="all"
    )
    p_list.add_argument("--query", default="")
    p_list.add_argument("--include-prompt", action="store_true")

    p_get = sub.add_parser("get", help="查看单张人格卡完整内容", parents=[base])
    p_get.add_argument("id")

    p_create = sub.add_parser("create", help="新建用户人格卡", parents=[base])
    p_create.add_argument("--id", default=None)
    p_create.add_argument("--name", default=None)
    p_create.add_argument("--description", default=None)
    p_create.add_argument("--prompt", default=None)
    p_create.add_argument("--prompt-file", default=None)
    p_create.add_argument("--file", default=None)
    p_create.add_argument("--payload", default=None)
    p_create.add_argument("--activate", action="store_true")
    p_create.add_argument("--dry-run", action="store_true")

    p_update = sub.add_parser("update", help="编辑用户人格卡或覆盖内置预设", parents=[base])
    p_update.add_argument("id")
    p_update.add_argument("--name", default=None)
    p_update.add_argument("--description", default=None)
    p_update.add_argument("--prompt", default=None)
    p_update.add_argument("--prompt-file", default=None)
    p_update.add_argument("--file", default=None)
    p_update.add_argument("--payload", default=None)
    p_update.add_argument("--dry-run", action="store_true")

    p_del = sub.add_parser("delete", help="删除用户人格卡", parents=[base])
    p_del.add_argument("id")
    p_del.add_argument("--dry-run", action="store_true")

    p_reset = sub.add_parser("reset", help="将已覆盖的内置预设还原为默认", parents=[base])
    p_reset.add_argument("id")
    p_reset.add_argument("--dry-run", action="store_true")

    p_act = sub.add_parser("activate", help="将指定人格卡设为当前 ai_persona", parents=[base])
    p_act.add_argument("id")
    p_act.add_argument("--dry-run", action="store_true")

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
        "get": _cmd_get,
        "create": _cmd_create,
        "update": _cmd_update,
        "delete": _cmd_delete,
        "reset": _cmd_reset,
        "activate": _cmd_activate,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
