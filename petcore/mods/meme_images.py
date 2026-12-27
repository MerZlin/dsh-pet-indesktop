"""彩蛋图片目录 → AI 表情包候选（纯标准库，Qt-free）。

目录口径与 `petcore.ui.easter_egg.EasterEggController.image_dir()` 一致：
`easter_egg_image_dir` 非空就用用户改后的路径，空则用随包
``assets/big_blue_fat_fish``。内置清单放在 ``petcore/assets``，用户目录里的可选 ``meme-manifest.json`` 给每张图补
caption/tags/keywords；没有 manifest 时文件名 stem 就是 caption。

取图永远只在**目录清单内**匹配：模型给的标记不会被当成文件路径。
"""

from __future__ import annotations

import json
import os
import random
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import paths
from ..storage.config_lock import config_write_lock

DEFAULT_DIR = "big_blue_fat_fish"
MANIFEST_NAME = "meme-manifest.json"
OVERRIDES_NAME = "meme-overrides.json"
OVERRIDES_SCHEMA_VERSION = 1
BUILTIN_OVERRIDE_KEY = "__builtin__"
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"})
DEFAULT_LIMIT = 60
MAX_CAPTION = 80
MAX_TAG = 24
MAX_KEYWORDS = 8
MAX_MARKER = 80

_MARKER = re.compile(r"[\[【]\s*表情\s*[:：]\s*([^\]】\n]{1,80})[\]】]")


@dataclass(frozen=True)
class MemeImage:
    path: Path
    name: str
    caption: str
    tags: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class MemeCatalog:
    directory: Path
    items: tuple[MemeImage, ...]
    total: int


def directory(raw) -> Path:
    """彩蛋图片目录；空值回退随包内置目录（与彩蛋菜单同口径）。"""
    text = str(raw or "").strip()
    if text:
        return Path(text).expanduser()
    return paths.legacy_asset_root() / DEFAULT_DIR


def _norm_path(path: Path) -> str:
    try:
        return os.path.normcase(os.path.abspath(str(path.expanduser())))
    except OSError:
        return str(path)


def _builtin_metadata_dir(folder: Path) -> Path | None:
    """只有默认图集从 PetCore 的资源目录取清单。同名的用户目录仍然自带清单。"""
    assets = paths.legacy_asset_root()
    if _norm_path(folder) == _norm_path(assets / DEFAULT_DIR):
        return assets.parent / "petcore" / "assets" / DEFAULT_DIR
    return None


def is_bundled_dir(folder: Path | str) -> bool:
    """是否为随包只读彩蛋图目录（绝不原地写入 meme-manifest.json）。"""
    target = Path(folder).expanduser()
    if _builtin_metadata_dir(target) is not None:
        return True
    try:
        return paths.is_read_only_bundle_path(target)
    except OSError:
        return False


def overrides_path(data_root: Path | str) -> Path:
    return Path(data_root) / OVERRIDES_NAME


def override_key_for(folder: Path | str) -> str:
    if is_bundled_dir(folder):
        return BUILTIN_OVERRIDE_KEY
    return _norm_path(Path(folder))


def metadata_target(folder: Path | str, data_root: Path | str) -> tuple[Path, bool]:
    """返回 ``(实际写入路径, 是否走侧边覆盖文件)``。"""
    target = Path(folder).expanduser()
    if is_bundled_dir(target):
        return overrides_path(data_root), True
    return target / MANIFEST_NAME, False


def _replace_with_retry(source: str, target: Path, *, attempts: int = 5) -> None:
    if os.name != "nt":
        os.replace(source, target)
        return
    for attempt in range(max(1, attempts)):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.01 * (attempt + 1))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    handle, tmp_name = tempfile.mkstemp(
        prefix=f"{path.stem}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        _replace_with_retry(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _manifest_items(folder: Path) -> dict[str, dict]:
    folder = _builtin_metadata_dir(folder) or folder
    try:
        data = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = data.get("items") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return {}
    result: dict[str, dict] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("file") or item.get("name"), 200)
        if not name:
            continue
        result[Path(name).name.casefold()] = item
    return result


def _override_items(folder: Path, override_file: Path | None) -> dict[str, dict]:
    if override_file is None:
        return {}
    try:
        data = json.loads(Path(override_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    directories = data.get("directories")
    if not isinstance(directories, dict):
        return {}
    key = override_key_for(folder)
    bucket = directories.get(key)
    if not isinstance(bucket, dict):
        return {}
    entries = bucket.get("items")
    if not isinstance(entries, list):
        return {}
    result: dict[str, dict] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("file") or item.get("name"), 200)
        if not name:
            continue
        result[Path(name).name.casefold()] = item
    return result


def read_metadata_map(
    folder: Path | str,
    *,
    override_path: Path | None = None,
) -> dict[str, dict]:
    """合并读取 ``meme-manifest.json`` 与侧边覆盖 ``meme-overrides.json``。"""
    root = Path(folder).expanduser()
    merged = _manifest_items(root)
    overrides = _override_items(root, override_path)
    merged.update(overrides)
    return merged


def normalize_meta_entry(raw: Any) -> tuple[dict[str, Any] | None, str]:
    """规范化并校验单条表情包元数据；禁止路径穿越。"""
    if not isinstance(raw, dict):
        return None, "元数据条目必须是 JSON 对象"
    raw_file = str(raw.get("file") or raw.get("name") or "").strip()
    if not raw_file:
        return None, "缺少文件名字段 file"
    if any(sep in raw_file for sep in ("/", "\\", "\x00")) or raw_file in {".", ".."}:
        return None, f"非法文件名（禁止路径分隔符）：{raw_file}"
    if Path(raw_file).suffix.lower() not in IMAGE_SUFFIXES:
        return None, f"不支持的图片格式：{raw_file}"
    caption = _clean(raw.get("caption"), MAX_CAPTION)
    tags = list(_tags(raw))
    keywords = list(_keywords(raw))
    entry: dict[str, Any] = {"file": raw_file}
    if caption:
        entry["caption"] = caption
    if tags:
        entry["tags"] = tags
    if keywords:
        entry["keywords"] = keywords
    return entry, ""


def save_metadata_map(
    folder: Path | str,
    data_root: Path | str,
    items_by_key: dict[str, dict[str, Any]],
) -> tuple[Path, bool]:
    """原子保存表情包元数据：内置目录一律写侧边覆盖文件，自定义目录写 ``meme-manifest.json``。"""
    target, uses_override = metadata_target(folder, data_root)
    ordered_items = [
        items_by_key[key]
        for key in sorted(items_by_key)
        if isinstance(items_by_key[key], dict) and items_by_key[key].get("file")
    ]
    with config_write_lock(Path(data_root)):
        if uses_override:
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
            if not isinstance(existing, dict):
                existing = {}
            directories = existing.get("directories")
            if not isinstance(directories, dict):
                directories = {}
            key = override_key_for(folder)
            if ordered_items:
                directories[key] = {"items": ordered_items}
            else:
                directories.pop(key, None)
            payload = {
                "schema_version": OVERRIDES_SCHEMA_VERSION,
                "directories": directories,
            }
            _atomic_write_json(target, payload)
        else:
            payload = {
                "version": 1,
                "items": ordered_items,
            }
            _atomic_write_json(target, payload)
    return target, uses_override


def scan_image_files(folder: Path | str) -> list[Path]:
    """扫描目录下的全部支持图片文件（按路径排序，绝不修改任何图片）。"""
    root = Path(folder).expanduser()
    files: list[Path] = []
    try:
        # `os.scandir` 在 Windows 上直接读目录项属性，避免每个文件再 stat 一次
        # （1000 张实测比 `Path.iterdir() + is_file()` 快约 30%）。
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                if Path(entry.name).suffix.lower() in IMAGE_SUFFIXES:
                    files.append(Path(entry.path))
    except OSError:
        files = []
    files.sort()
    return files


def _tags(meta: dict) -> tuple[str, ...]:
    raw = meta.get("tags")
    if isinstance(raw, str):
        raw = re.split(r"[,，/\s]+", raw)
    if not isinstance(raw, list):
        return ()
    values: list[str] = []
    for tag in raw:
        text = _clean(tag, MAX_TAG)
        if text and text not in values:
            values.append(text)
    return tuple(values)


def _keywords(meta: dict) -> tuple[str, ...]:
    raw = meta.get("keywords")
    if isinstance(raw, str):
        raw = re.split(r"[,，/\s]+", raw)
    if not isinstance(raw, list):
        return ()
    values: list[str] = []
    for keyword in raw:
        text = _clean(keyword, MAX_TAG)
        if text and text not in values:
            values.append(text)
        if len(values) >= MAX_KEYWORDS:
            break
    return tuple(values)


def catalog(
    folder: Path | str,
    limit: int = DEFAULT_LIMIT,
    *,
    override_path: Path | None = None,
) -> MemeCatalog:
    """扫描目录并按上限等距抽样；``total`` 是抽样前的真实张数。"""
    root = Path(folder).expanduser()
    files = scan_image_files(root)
    manifest = read_metadata_map(root, override_path=override_path)
    items: list[MemeImage] = []
    for file in files:
        meta = manifest.get(file.name.casefold(), {})
        caption = _clean(meta.get("caption"), MAX_CAPTION) or file.stem
        items.append(
            MemeImage(
                path=file,
                name=file.name,
                caption=caption,
                tags=_tags(meta),
                keywords=_keywords(meta),
            )
        )
    total = len(items)
    capped = max(1, int(limit))
    if total > capped:
        if capped == 1:
            items = items[:1]
        else:
            indices = sorted(
                {
                    round(index * (total - 1) / (capped - 1))
                    for index in range(capped)
                }
            )
            items = [items[index] for index in indices]
    return MemeCatalog(directory=root, items=tuple(items), total=total)


def _haystack(item: MemeImage) -> str:
    return " ".join(
        (item.name, item.path.stem, item.caption, *item.tags, *item.keywords)
    ).casefold()


def _matches(marker: str, result: MemeCatalog) -> list[MemeImage]:
    text = _clean(marker, MAX_MARKER).strip().strip("[]【】").strip()
    if not text:
        return []
    folded = text.casefold()
    exact = [
        item
        for item in result.items
        if item.name.casefold() == folded or item.path.stem.casefold() == folded
    ]
    if exact:
        return exact
    tagged = [
        item
        for item in result.items
        if any(tag.casefold() == folded for tag in item.tags)
    ]
    if tagged:
        return tagged
    return [item for item in result.items if folded in _haystack(item)]


def resolve(marker: str, result: MemeCatalog) -> MemeImage | None:
    """按文件名/stem/tag/caption 在清单内解析；绝不接受目录外路径。"""
    matches = _matches(marker, result)
    return matches[0] if matches else None


def _fallback(text: str, result: MemeCatalog, picker) -> MemeImage:
    folded = str(text or "").casefold()
    scored: list[tuple[int, MemeImage]] = []
    for item in result.items:
        score = 0
        for token in (item.path.stem, item.caption, *item.tags, *item.keywords):
            value = str(token or "").strip().casefold()
            if len(value) >= 2 and value in folded:
                score += 1
        scored.append((score, item))
    best = max((score for score, _item in scored), default=0)
    if best > 0:
        return picker.choice([item for score, item in scored if score == best])
    return picker.choice(list(result.items))


def apply_meme(
    text: str,
    result: MemeCatalog,
    rng: random.Random | None = None,
) -> tuple[str, MemeImage | None]:
    """消费 ``[表情: …]`` 标记；标记缺失/非法时本地兜底挑一张。

    返回 ``(去掉标记的正文, 选中的图)``。目录为空时原样返回正文、不配图。
    """
    picker = rng if rng is not None else random
    source = str(text or "")
    marker = _MARKER.search(source)
    cleaned = _MARKER.sub("", source) if marker else source
    cleaned = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", cleaned).strip()
    if not result.items:
        return cleaned, None
    if marker is not None:
        matches = _matches(marker.group(1), result)
        if matches:
            return cleaned, picker.choice(matches)
    return cleaned, _fallback(cleaned, result, picker)


def prompt_listing(result: MemeCatalog) -> str:
    """给模型的紧凑清单（最多 ``len(items)`` 行，目录大时只列抽样）。"""
    lines = [
        f"可用表情包（共 {result.total} 张，下面列出 {len(result.items)} 张）："
    ]
    for item in result.items:
        extras: list[str] = []
        if item.caption and item.caption != item.path.stem:
            extras.append(item.caption)
        if item.tags:
            extras.append("/".join(item.tags))
        suffix = f"（{'；'.join(extras)}）" if extras else ""
        lines.append(f"- {item.name}{suffix}")
    return "\n".join(lines)
