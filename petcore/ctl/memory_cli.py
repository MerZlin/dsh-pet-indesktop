"""``petcore memory``：AI 长期记忆条目的检索、增改删、恢复与整理（零 Qt、零网络）。"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from ..interop.memory import (
    MAX_TEXT,
    SCOPES,
    MemoryStore,
    _SECRET_RE,
    _correction_matches,
    _entry_score,
    _is_correction,
    _safe_name,
    _terms,
    _visible_scopes,
    normalize_text,
    redact,
    score_memory,
)
from ..storage.config_lock import config_write_lock
from . import common


def memory_root(root: Path) -> Path:
    return Path(root) / "interop" / "memory"


def _resolve_character_id(root: Path, args: argparse.Namespace) -> tuple[str, int]:
    explicit = str(getattr(args, "character", None) or "").strip()
    slot = common.resolve_slot(args)
    if explicit:
        return _safe_name(explicit), slot
    cfg = common.load_config(root, slot, persist=False)
    active = str(cfg.get("character") or "").strip()
    return _safe_name(active or "default"), slot


def _store(root: Path, args: argparse.Namespace) -> tuple[MemoryStore, str]:
    char_id, _slot = _resolve_character_id(root, args)
    global_cfg = common.load_config(root, 0, persist=False)
    max_entries = int(global_cfg.get("ai_memory_max_entries", 500) or 500)
    return MemoryStore(memory_root(root), char_id, max_entries=max_entries), char_id


def _read_text_arg(args: argparse.Namespace, *, required: bool) -> tuple[bool, str | None, str]:
    text_file = getattr(args, "text_file", None)
    inline = getattr(args, "text", None)
    if text_file and inline is not None:
        return False, None, "文本参数与 --text-file 只能二选一"
    if text_file:
        try:
            raw = Path(str(text_file)).read_text(encoding="utf-8")
        except OSError as exc:
            return False, None, f"无法读取文本文件：{type(exc).__name__}"
        return True, raw, ""
    if inline is None:
        if required:
            return False, None, "请提供记忆内容或 --text-file <路径>"
        return True, None, ""
    return True, str(inline), ""


def _reject_if_secret(raw_text: str) -> str | None:
    if _SECRET_RE.search(str(raw_text or "")):
        return "记忆内容疑似包含 API Key、Token 或长十六进制密钥，已拒绝写入"
    return None


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    store, char_id = _store(root, args)
    scope = str(getattr(args, "scope", "") or "").strip()
    if scope and scope not in SCOPES:
        return common.fail(f"无效 scope：{scope}（可选：{', '.join(SCOPES)}）", args)
    limit = max(0, int(getattr(args, "limit", 0) or 0))
    items = store.entries(
        scope=scope,
        limit=limit,
        include_superseded=bool(getattr(args, "include_superseded", False)),
        include_replies=bool(getattr(args, "include_replies", False)),
    )
    return common.emit(
        {
            "ok": True,
            "character": char_id,
            "path": str(store.card_path),
            "count": len(items),
            "entries": [item.as_dict() for item in items],
        },
        args,
    )


def _cmd_search(args: argparse.Namespace, root: Path) -> int:
    store, char_id = _store(root, args)
    query = str(args.query or "").strip()
    if not query:
        return common.fail("查询关键词不能为空", args)
    scope = str(getattr(args, "scope", "pet") or "pet").strip()
    if scope not in SCOPES:
        return common.fail(f"无效 scope：{scope}（可选：{', '.join(SCOPES)}）", args)
    limit = max(1, min(100, int(getattr(args, "limit", 10) or 10)))
    global_cfg = common.load_config(root, 0, persist=False)
    share_channels = bool(global_cfg.get("ai_memory_share_channels", True))
    allowed = _visible_scopes(scope, share_channels=share_channels)

    card = store.load_card()
    now = time.time()
    terms = _terms(query)
    scored = []
    for item in card.entries:
        if item.scope not in allowed or item.superseded_by or item.kind == "reply":
            continue
        score = _entry_score(item, terms, query, now)
        if any(term in item.text.lower() for term in terms) or query.lower() in item.text.lower():
            scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    matched = [
        {"score": round(score, 4), **item.as_dict()}
        for score, item in scored[:limit]
    ]
    return common.emit(
        {
            "ok": True,
            "character": char_id,
            "query": query,
            "scope": scope,
            "count": len(matched),
            "entries": matched,
        },
        args,
    )


def _cmd_add(args: argparse.Namespace, root: Path) -> int:
    ok_t, raw_text, err = _read_text_arg(args, required=True)
    if not ok_t:
        return common.fail(err, args)
    secret_err = _reject_if_secret(raw_text or "")
    if secret_err:
        return common.fail(secret_err, args)

    text = redact(raw_text or "")
    if not text:
        return common.fail("记忆内容不能为空", args)
    if len(str(raw_text or "").strip()) > MAX_TEXT:
        truncated = True
    else:
        truncated = False

    scope = str(getattr(args, "scope", "pet") or "pet").strip()
    if scope not in SCOPES:
        return common.fail(f"无效 scope：{scope}（可选：{', '.join(SCOPES)}）", args)

    pinned = False
    if getattr(args, "pinned", None) is not None:
        valid_b, parsed_b = common.parse_bool_flag(args.pinned)
        if not valid_b:
            return common.fail(f"无效布尔值 --pinned={args.pinned}", args)
        pinned = parsed_b

    importance: int | None = None
    if getattr(args, "importance", None) is not None:
        importance = max(1, min(100, int(args.importance)))

    kind = str(getattr(args, "kind", "explicit") or "explicit").strip()[:24] or "explicit"
    store, char_id = _store(root, args)
    dry_run = bool(getattr(args, "dry_run", False))

    if dry_run:
        calc_score, reasons, first = score_memory(
            text, is_owner=True, direct=True, platform=scope if scope in {"pet", "dsh", "qq"} else "pet"
        )
        return common.emit(
            {
                "ok": True,
                "dry_run": True,
                "written": False,
                "character": char_id,
                "path": str(store.card_path),
                "truncated": truncated,
                "preview": {
                    "text": text,
                    "scope": scope,
                    "kind": "first" if first else kind,
                    "importance": 80 if importance is None else importance,
                    "auto_score": calc_score,
                    "score_reasons": reasons,
                    "pinned": bool(pinned or first),
                },
            },
            args,
        )

    with config_write_lock(root):
        store.append_inbox(
            {
                "at": time.time(),
                "platform": scope if scope in {"pet", "dsh", "qq"} else "pet",
                "kind": kind,
                "sender": "主人",
                "sender_id": "owner",
                "text": text,
                "is_owner": True,
                "is_self": False,
                "direct": True,
                "source": "cli",
                "importance": 80 if importance is None else importance,
                "pinned": pinned,
                "scope": scope,
            }
        )
        added = store.ingest()
        norm = normalize_text(text)
        found = next(
            (
                item
                for item in reversed(store.load_card().entries)
                if not item.superseded_by and normalize_text(item.text) == norm
            ),
            None,
        )

    return common.emit(
        {
            "ok": True,
            "dry_run": False,
            "written": True,
            "added": added,
            "deduplicated": added == 0,
            "truncated": truncated,
            "character": char_id,
            "path": str(store.card_path),
            "entry": found.as_dict() if found is not None else None,
        },
        args,
    )


def _cmd_update(args: argparse.Namespace, root: Path) -> int:
    entry_id = str(args.entry_id or "").strip()
    ok_t, raw_text, err = _read_text_arg(args, required=False)
    if not ok_t:
        return common.fail(err, args)
    if raw_text is not None:
        secret_err = _reject_if_secret(raw_text)
        if secret_err:
            return common.fail(secret_err, args)
        if not redact(raw_text):
            return common.fail("记忆内容不能为空", args)

    scope: str | None = None
    if getattr(args, "scope", None) is not None:
        scope = str(args.scope).strip()
        if scope not in SCOPES:
            return common.fail(f"无效 scope：{scope}（可选：{', '.join(SCOPES)}）", args)

    pinned: bool | None = None
    if getattr(args, "pinned", None) is not None:
        valid_b, parsed_b = common.parse_bool_flag(args.pinned)
        if not valid_b:
            return common.fail(f"无效布尔值 --pinned={args.pinned}", args)
        pinned = parsed_b

    importance: int | None = None
    if getattr(args, "importance", None) is not None:
        importance = max(1, min(100, int(args.importance)))

    if raw_text is None and scope is None and pinned is None and importance is None:
        return common.fail("请至少提供一个要修改的字段（--text/--importance/--pinned/--scope）", args)

    store, char_id = _store(root, args)
    existing = store.find_entry(entry_id)
    if existing is None:
        return common.fail(f"未找到记忆条目：{entry_id}", args)
    if existing.origin:
        return common.fail(
            f"条目 '{entry_id}' 来自外部只读镜像（{existing.origin}），不支持直接编辑；如需屏蔽请使用 petcore memory delete {entry_id}",
            args,
        )

    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        preview = existing.as_dict()
        if raw_text is not None:
            preview["text"] = redact(raw_text)
            preview["title"] = preview["text"][:80]
        if importance is not None:
            preview["importance"] = importance
        if pinned is not None:
            preview["pinned"] = pinned
        if scope is not None:
            preview["scope"] = scope
        return common.emit(
            {
                "ok": True,
                "dry_run": True,
                "written": False,
                "character": char_id,
                "entry": preview,
            },
            args,
        )

    with config_write_lock(root):
        ok = store.update_entry(
            entry_id,
            text=raw_text,
            importance=importance,
            pinned=pinned,
            scope=scope,
        )
        updated = store.find_entry(entry_id)
    if not ok:
        return common.fail(f"更新记忆条目失败：{entry_id}", args)
    return common.emit(
        {
            "ok": True,
            "dry_run": False,
            "written": True,
            "character": char_id,
            "entry": updated.as_dict() if updated is not None else None,
        },
        args,
    )


def _cmd_delete(args: argparse.Namespace, root: Path) -> int:
    entry_id = str(args.entry_id or "").strip()
    store, char_id = _store(root, args)
    existing = store.find_entry(entry_id)
    if existing is None:
        return common.fail(f"未找到记忆条目：{entry_id}", args)
    is_external = bool(existing.origin)
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        with config_write_lock(root):
            ok = store.mute_external(entry_id) if is_external else store.delete_entry(entry_id)
        if not ok:
            return common.fail(f"删除记忆条目失败：{entry_id}", args)
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": not dry_run,
            "character": char_id,
            "id": entry_id,
            "action": "muted_external" if is_external else "superseded_deleted",
            "restorable": not is_external,
        },
        args,
    )


def _cmd_restore(args: argparse.Namespace, root: Path) -> int:
    entry_id = str(args.entry_id or "").strip()
    store, char_id = _store(root, args)
    existing = store.find_entry(entry_id)
    if existing is None:
        return common.fail(f"未找到记忆条目：{entry_id}", args)
    if existing.origin:
        return common.fail("外部镜像条目不可通过 restore 恢复", args)
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        with config_write_lock(root):
            ok = store.restore_entry(entry_id)
            restored = store.find_entry(entry_id)
        if not ok:
            return common.fail(f"恢复记忆条目失败：{entry_id}", args)
    else:
        restored = existing
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": not dry_run,
            "character": char_id,
            "entry": restored.as_dict() if restored is not None else None,
        },
        args,
    )


def _preview_tidy(store: MemoryStore) -> dict[str, int]:
    card = store.load_card()
    active = []
    for item in card.entries:
        if item.superseded_by or item.kind == "reply" or item.origin:
            continue
        norm = normalize_text(item.text)
        if norm:
            active.append((item, norm))
    active.sort(key=lambda pair: (float(pair[0].created_at), float(pair[0].updated_at)))
    marked: set[str] = set()
    merged = 0
    superseded = 0
    for index, (new, new_norm) in enumerate(active):
        if new.id in marked:
            continue
        for old, old_norm in active[:index]:
            if old.id in marked or old.id == new.id:
                continue
            if old_norm == new_norm or (len(old_norm) >= 10 and old_norm in new_norm):
                marked.add(old.id)
                merged += 1
            elif _is_correction(new.text) and _correction_matches(old.text, new.text):
                marked.add(old.id)
                superseded += 1
    return {"merged": merged, "superseded": superseded, "entries": len(card.entries)}


def _cmd_tidy(args: argparse.Namespace, root: Path) -> int:
    store, char_id = _store(root, args)
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        result = _preview_tidy(store)
    else:
        with config_write_lock(root):
            result = store.tidy()
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": (not dry_run) and bool(result["merged"] or result["superseded"]),
            "character": char_id,
            **result,
        },
        args,
    )


def _cmd_stats(args: argparse.Namespace, root: Path) -> int:
    store, char_id = _store(root, args)
    stats = store.stats()
    ext = store.external_status()
    return common.emit(
        {
            "ok": True,
            "character": char_id,
            "stats": stats,
            "external": ext,
        },
        args,
    )


def _cmd_export(args: argparse.Namespace, root: Path) -> int:
    store, char_id = _store(root, args)
    card = store.load_card()
    return common.emit(
        {
            "ok": True,
            "character": char_id,
            "path": str(store.card_path),
            "card": card.as_dict(),
        },
        args,
    )


def _add_char_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--character", default=None)
    parser.add_argument("--slot", type=int, default=0)


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore memory",
        description="管理 AI 长期记忆条目（严格拒收密钥，软删除可恢复）。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出角色长期记忆条目", parents=[base])
    _add_char_args(p_list)
    p_list.add_argument("--scope", default="")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--include-superseded", action="store_true")
    p_list.add_argument("--include-replies", action="store_true")

    p_search = sub.add_parser("search", help="按关键词只读检索记忆", parents=[base])
    p_search.add_argument("query")
    _add_char_args(p_search)
    p_search.add_argument("--scope", default="pet")
    p_search.add_argument("--limit", type=int, default=10)

    p_add = sub.add_parser("add", help="新增一条长期记忆", parents=[base])
    p_add.add_argument("text", nargs="?", default=None)
    p_add.add_argument("--text-file", default=None)
    p_add.add_argument("--scope", default="pet")
    p_add.add_argument("--importance", type=int, default=None)
    p_add.add_argument("--pinned", default=None)
    p_add.add_argument("--kind", default="explicit")
    _add_char_args(p_add)
    p_add.add_argument("--dry-run", action="store_true")

    p_upd = sub.add_parser("update", help="编辑本地记忆条目", parents=[base])
    p_upd.add_argument("entry_id")
    p_upd.add_argument("--text", default=None)
    p_upd.add_argument("--text-file", default=None)
    p_upd.add_argument("--importance", type=int, default=None)
    p_upd.add_argument("--pinned", default=None)
    p_upd.add_argument("--scope", default=None)
    _add_char_args(p_upd)
    p_upd.add_argument("--dry-run", action="store_true")

    p_del = sub.add_parser("delete", help="软删除本地条目或屏蔽外部镜像条目", parents=[base])
    p_del.add_argument("entry_id")
    _add_char_args(p_del)
    p_del.add_argument("--dry-run", action="store_true")

    p_res = sub.add_parser("restore", help="恢复被删除或被覆盖的本地条目", parents=[base])
    p_res.add_argument("entry_id")
    _add_char_args(p_res)
    p_res.add_argument("--dry-run", action="store_true")

    p_tidy = sub.add_parser("tidy", help="保守整理：去重与更正归档（不硬删）", parents=[base])
    _add_char_args(p_tidy)
    p_tidy.add_argument("--dry-run", action="store_true")

    p_stats = sub.add_parser("stats", help="查看记忆统计与外部源状态", parents=[base])
    _add_char_args(p_stats)

    p_exp = sub.add_parser("export", help="导出完整记忆卡 JSON", parents=[base])
    _add_char_args(p_exp)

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
        "search": _cmd_search,
        "add": _cmd_add,
        "update": _cmd_update,
        "delete": _cmd_delete,
        "restore": _cmd_restore,
        "tidy": _cmd_tidy,
        "stats": _cmd_stats,
        "export": _cmd_export,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main", "memory_root"]
