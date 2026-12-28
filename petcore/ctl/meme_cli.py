"""``petcore meme``：彩蛋/表情包清单元数据打标接口（零 Qt、零网络）。

安全红线：
- 永不创建、重命名、移动或删除任何图片文件；
- 随包只读目录（如 ``assets/big_blue_fat_fish``）绝不原地写 ``meme-manifest.json``，
  统一落盘到用户数据目录下的侧边覆盖文件 ``<data_root>/meme-overrides.json``；
- 用户自定义目录（``easter_egg_image_dir``）则写目录内的 ``meme-manifest.json``。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from ..mods import meme_images
from . import common


def _resolve_folder(root: Path, args: argparse.Namespace) -> Path:
    explicit = getattr(args, "dir", None)
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip()).expanduser()
    cfg = common.load_config(root, 0, persist=False)
    return meme_images.directory(cfg.get("easter_egg_image_dir", ""))


def _scan_map(folder: Path) -> tuple[list[Path], dict[str, Path]]:
    files = meme_images.scan_image_files(folder)
    by_key = {path.name.casefold(): path for path in files}
    return files, by_key


def _parse_list_opt(raw: str | None) -> tuple[bool, list[str] | None, str]:
    if raw is None:
        return True, None, ""
    return common.parse_name_list(raw)


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    folder = _resolve_folder(root, args)
    override_file = meme_images.overrides_path(root)
    target_path, uses_override = meme_images.metadata_target(folder, root)
    files, _by_key = _scan_map(folder)
    meta_map = meme_images.read_metadata_map(folder, override_path=override_file)

    query = str(getattr(args, "query", "") or "").strip().casefold()
    untagged_only = bool(getattr(args, "untagged_only", False))
    limit = max(0, int(getattr(args, "limit", 0) or 0))

    items: list[dict[str, Any]] = []
    tagged_count = 0
    for path in files:
        key = path.name.casefold()
        meta = meta_map.get(key)
        has_meta = bool(
            meta
            and (
                str(meta.get("caption") or "").strip()
                or meme_images._tags(meta)
                or meme_images._keywords(meta)
            )
        )
        if has_meta:
            tagged_count += 1
        if untagged_only and has_meta:
            continue
        caption = (
            str(meta.get("caption") or "").strip()[: meme_images.MAX_CAPTION]
            if meta
            else ""
        ) or path.stem
        tags = list(meme_images._tags(meta)) if meta else []
        keywords = list(meme_images._keywords(meta)) if meta else []
        if query:
            hay = " ".join([path.name, path.stem, caption, *tags, *keywords]).casefold()
            if query not in hay:
                continue
        items.append(
            {
                "file": path.name,
                "caption": caption,
                "tags": tags,
                "keywords": keywords,
                "has_custom_meta": has_meta,
            }
        )

    total_matched = len(items)
    if limit > 0:
        items = items[:limit]

    return common.emit(
        {
            "ok": True,
            "directory": str(folder),
            "exists": folder.is_dir(),
            "is_bundled": meme_images.is_bundled_dir(folder),
            "metadata_target": str(target_path),
            "uses_override_file": uses_override,
            "total_images": len(files),
            "tagged_images": tagged_count,
            "matched": total_matched,
            "count": len(items),
            "items": items,
        },
        args,
    )


def _current_writable_map(folder: Path, root: Path) -> dict[str, dict[str, Any]]:
    """读取当前写入目标对应的元数据表（内置目录读侧边覆盖，自定义目录读 manifest）。"""
    override_file = meme_images.overrides_path(root)
    if meme_images.is_bundled_dir(folder):
        raw = meme_images._override_items(folder, override_file)
    else:
        raw = meme_images._manifest_items(folder)
    cleaned: dict[str, dict[str, Any]] = {}
    for key, item in raw.items():
        norm, err = meme_images.normalize_meta_entry(item)
        if norm is not None and not err:
            cleaned[key] = norm
    return cleaned


def _cmd_set_meta(args: argparse.Namespace, root: Path) -> int:
    folder = _resolve_folder(root, args)
    if not folder.is_dir():
        return common.fail(f"表情包目录不存在：{folder}", args)
    _files, by_key = _scan_map(folder)

    raw_file = str(args.file or "").strip()
    if any(sep in raw_file for sep in ("/", "\\", "\x00")) or raw_file in {".", ".."}:
        return common.fail(f"非法文件名（禁止路径分隔符）：{raw_file}", args)
    matched_path = by_key.get(raw_file.casefold())
    if matched_path is None:
        return common.fail(f"目录中不存在图片文件：{raw_file}", args)

    ok_t, parsed_tags, err = _parse_list_opt(getattr(args, "tags", None))
    if not ok_t:
        return common.fail(err, args)
    ok_k, parsed_keywords, err = _parse_list_opt(getattr(args, "keywords", None))
    if not ok_k:
        return common.fail(err, args)

    caption_arg = getattr(args, "caption", None)
    if caption_arg is None and parsed_tags is None and parsed_keywords is None:
        return common.fail("请至少提供 --caption、--tags 或 --keywords 之一", args)

    override_file = meme_images.overrides_path(root)
    effective_existing = meme_images.read_metadata_map(
        folder, override_path=override_file
    ).get(matched_path.name.casefold(), {})

    candidate_raw = {
        "file": matched_path.name,
        "caption": (
            caption_arg
            if caption_arg is not None
            else effective_existing.get("caption", "")
        ),
        "tags": (
            parsed_tags
            if parsed_tags is not None
            else list(meme_images._tags(effective_existing))
        ),
        "keywords": (
            parsed_keywords
            if parsed_keywords is not None
            else list(meme_images._keywords(effective_existing))
        ),
    }
    entry, err = meme_images.normalize_meta_entry(candidate_raw)
    if err or entry is None:
        return common.fail(err or "无效元数据", args)

    writable = _current_writable_map(folder, root)
    writable[matched_path.name.casefold()] = entry

    dry_run = bool(getattr(args, "dry_run", False))
    target_path, uses_override = meme_images.metadata_target(folder, root)
    if not dry_run:
        target_path, uses_override = meme_images.save_metadata_map(folder, root, writable)

    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": not dry_run,
            "directory": str(folder),
            "metadata_target": str(target_path),
            "uses_override_file": uses_override,
            "entry": entry,
        },
        args,
    )


def _parse_batch_entries(
    raw: Any,
    by_key: dict[str, Path],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    if isinstance(raw, dict):
        items_raw = raw.get("items")
    elif isinstance(raw, list):
        items_raw = raw
    else:
        return [], ["批量输入必须是 JSON 数组或含 items 数组的对象"], []
    if not isinstance(items_raw, list):
        return [], ["items 字段必须是 JSON 数组"], []

    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(items_raw):
        norm, err = meme_images.normalize_meta_entry(item)
        if err or norm is None:
            errors.append(f"第 {index + 1} 项：{err}")
            continue
        key = norm["file"].casefold()
        if key in seen:
            warnings.append(f"重复文件条目（以最后一项为准）：{norm['file']}")
        seen.add(key)
        matched = by_key.get(key)
        if matched is None:
            errors.append(f"第 {index + 1} 项：目录中不存在图片 {norm['file']}")
            continue
        norm["file"] = matched.name
        entries.append(norm)
    return entries, errors, warnings


def _cmd_batch_meta(args: argparse.Namespace, root: Path) -> int:
    folder = _resolve_folder(root, args)
    if not folder.is_dir():
        return common.fail(f"表情包目录不存在：{folder}", args)
    ok_j, raw, err = common.read_json_input(
        file_path=getattr(args, "file", None),
        inline_json=getattr(args, "payload", None),
    )
    if not ok_j:
        return common.fail(err, args)
    _files, by_key = _scan_map(folder)
    entries, errors, warnings = _parse_batch_entries(raw, by_key)
    if errors:
        return common.fail(
            "批量表情包元数据校验失败",
            args,
            errors=errors,
            warnings=warnings,
        )

    writable = {} if bool(getattr(args, "replace", False)) else _current_writable_map(folder, root)
    for entry in entries:
        writable[entry["file"].casefold()] = entry

    dry_run = bool(getattr(args, "dry_run", False))
    target_path, uses_override = meme_images.metadata_target(folder, root)
    if not dry_run:
        target_path, uses_override = meme_images.save_metadata_map(folder, root, writable)

    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": not dry_run,
            "replace": bool(getattr(args, "replace", False)),
            "directory": str(folder),
            "metadata_target": str(target_path),
            "uses_override_file": uses_override,
            "applied_count": len(entries),
            "total_custom_entries": len(writable),
            "warnings": warnings,
        },
        args,
    )


def _cmd_remove_meta(args: argparse.Namespace, root: Path) -> int:
    folder = _resolve_folder(root, args)
    raw_file = str(args.file or "").strip()
    if any(sep in raw_file for sep in ("/", "\\", "\x00")) or raw_file in {".", ".."}:
        return common.fail(f"非法文件名（禁止路径分隔符）：{raw_file}", args)
    writable = _current_writable_map(folder, root)
    key = raw_file.casefold()
    existed = key in writable
    if existed:
        del writable[key]
    dry_run = bool(getattr(args, "dry_run", False))
    target_path, uses_override = meme_images.metadata_target(folder, root)
    if existed and not dry_run:
        target_path, uses_override = meme_images.save_metadata_map(folder, root, writable)
    return common.emit(
        {
            "ok": True,
            "dry_run": dry_run,
            "written": existed and not dry_run,
            "removed": existed,
            "file": raw_file,
            "metadata_target": str(target_path),
            "uses_override_file": uses_override,
        },
        args,
    )


def _cmd_validate(args: argparse.Namespace, root: Path) -> int:
    folder = _resolve_folder(root, args)
    _files, by_key = _scan_map(folder)
    file_path = getattr(args, "file", None)
    payload = getattr(args, "payload", None)
    if file_path or payload is not None:
        ok_j, raw, err = common.read_json_input(file_path=file_path, inline_json=payload)
        if not ok_j:
            return common.fail(err, args)
        entries, errors, warnings = _parse_batch_entries(raw, by_key)
        return common.emit(
            {
                "ok": len(errors) == 0,
                "valid": len(errors) == 0,
                "directory": str(folder),
                "checked_count": len(entries),
                "errors": errors,
                "warnings": warnings,
            },
            args,
            exit_code=0 if not errors else 1,
        )

    override_file = meme_images.overrides_path(root)
    meta_map = meme_images.read_metadata_map(folder, override_path=override_file)
    orphan = [
        str(item.get("file") or key)
        for key, item in sorted(meta_map.items())
        if key not in by_key
    ]
    return common.emit(
        {
            "ok": True,
            "valid": True,
            "directory": str(folder),
            "exists": folder.is_dir(),
            "total_images": len(by_key),
            "metadata_entries": len(meta_map),
            "orphan_entries": orphan,
        },
        args,
    )


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore meme",
        description="管理彩蛋/表情包图库的 caption/tags/keywords 元数据（永不修改图片文件与随包目录）。",
        parents=[base],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出目录图片与当前元数据", parents=[base])
    p_list.add_argument("--dir", default=None)
    p_list.add_argument("--query", default="")
    p_list.add_argument("--untagged-only", action="store_true")
    p_list.add_argument("--limit", type=int, default=0)

    p_set = sub.add_parser("set-meta", help="设置单张表情包的说明/标签/关键词", parents=[base])
    p_set.add_argument("file")
    p_set.add_argument("--caption", default=None)
    p_set.add_argument("--tags", default=None)
    p_set.add_argument("--keywords", default=None)
    p_set.add_argument("--dir", default=None)
    p_set.add_argument("--dry-run", action="store_true")

    p_batch = sub.add_parser("batch-meta", help="从 JSON 批量写入表情包元数据", parents=[base])
    p_batch.add_argument("--file", default=None)
    p_batch.add_argument("--payload", default=None)
    p_batch.add_argument("--dir", default=None)
    p_batch.add_argument("--replace", action="store_true")
    p_batch.add_argument("--dry-run", action="store_true")

    p_rm = sub.add_parser("remove-meta", help="清除单张图片的自定义元数据", parents=[base])
    p_rm.add_argument("file")
    p_rm.add_argument("--dir", default=None)
    p_rm.add_argument("--dry-run", action="store_true")

    p_val = sub.add_parser("validate", help="校验当前清单或待导入的 JSON", parents=[base])
    p_val.add_argument("--file", default=None)
    p_val.add_argument("--payload", default=None)
    p_val.add_argument("--dir", default=None)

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
        "set-meta": _cmd_set_meta,
        "batch-meta": _cmd_batch_meta,
        "remove-meta": _cmd_remove_meta,
        "validate": _cmd_validate,
    }
    handler = handlers.get(str(args.command))
    if handler is None:
        return 2
    return handler(args, root)


__all__ = ["main"]
