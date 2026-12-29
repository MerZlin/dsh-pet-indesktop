"""角色包台词与互动台词加载器（零 Qt，有界缓存，防路径穿越）。

消费 ``CharacterSpec.phrases_path`` 与 ``CharacterSpec.interaction_phrases_path``：
- 仅读取常规文件且限制单文件上限（512 KB）；
- 指定 ``allowed_root`` 时校验 ``resolve()`` 严格位于包根内，拦截符号链接逃逸；
- 按 ``(resolved_path, mtime_ns, size)`` 做有界缓存，稳态零磁盘 IO；
- 缺失、损坏或非法结构的 JSON 一律返回空结构，绝不抛异常打断主流程。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Mapping

MAX_PHRASES_FILE_BYTES = 512 * 1024
MAX_PHRASE_ITEMS = 500
MAX_PHRASE_CHARS = 300


@dataclass(frozen=True, slots=True)
class CharacterPhrases:
    """单个角色包随附的台词集合。"""

    daily: tuple[str, ...] = ()
    states: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    click: tuple[str, ...] = ()


EMPTY_CHARACTER_PHRASES = CharacterPhrases()


def _clean_lines(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_PHRASE_CHARS:
            text = text[:MAX_PHRASE_CHARS]
        if text not in seen:
            seen.add(text)
            result.append(text)
            if len(result) >= MAX_PHRASE_ITEMS:
                break
    return tuple(result)


def _merge_lines(*groups: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for text in group:
            if text not in seen:
                seen.add(text)
                result.append(text)
                if len(result) >= MAX_PHRASE_ITEMS:
                    return tuple(result)
    return tuple(result)


def _resolve_bounded_file(
    path: Path | str | None, allowed_root: Path | str | None
) -> tuple[Path, int, int] | None:
    if path is None or not str(path).strip():
        return None
    try:
        resolved = Path(path).resolve()
        if allowed_root is not None and str(allowed_root).strip():
            root_resolved = Path(allowed_root).resolve()
            resolved.relative_to(root_resolved)
        stat = resolved.stat()
    except (OSError, ValueError):
        return None
    if not resolved.is_file() or stat.st_size <= 0 or stat.st_size > MAX_PHRASES_FILE_BYTES:
        return None
    return resolved, int(stat.st_mtime_ns), int(stat.st_size)


@lru_cache(maxsize=64)
def _load_character_phrases_cached(
    resolved_str: str, _mtime_ns: int, _size: int
) -> CharacterPhrases:
    try:
        raw = json.loads(Path(resolved_str).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return EMPTY_CHARACTER_PHRASES

    if isinstance(raw, list):
        return CharacterPhrases(daily=_clean_lines(raw))
    if not isinstance(raw, dict):
        return EMPTY_CHARACTER_PHRASES

    daily = _merge_lines(
        _clean_lines(raw.get("daily")),
        _clean_lines(raw.get("self_talk")),
        _clean_lines(raw.get("lines")),
    )
    click = _clean_lines(raw.get("click"))
    states_raw = raw.get("states")
    states: dict[str, tuple[str, ...]] = {}
    if isinstance(states_raw, dict):
        for raw_key, raw_lines in states_raw.items():
            key = str(raw_key or "").strip()
            if not key:
                continue
            cleaned = _clean_lines(raw_lines)
            if cleaned:
                states[key] = cleaned
    return CharacterPhrases(daily=daily, states=states, click=click)


def load_character_phrases(
    path: Path | str | None, *, allowed_root: Path | str | None = None
) -> CharacterPhrases:
    """读取角色包 ``phrases.json``；越界、缺失或损坏均返回空集合。"""
    resolved = _resolve_bounded_file(path, allowed_root)
    if resolved is None:
        return EMPTY_CHARACTER_PHRASES
    target, mtime_ns, size = resolved
    return _load_character_phrases_cached(str(target), mtime_ns, size)


@lru_cache(maxsize=64)
def _load_interaction_phrases_cached(
    resolved_str: str, _mtime_ns: int, _size: int
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    try:
        raw = json.loads(Path(resolved_str).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return ()
    if not isinstance(raw, dict):
        return ()
    items: list[tuple[str, tuple[str, ...]]] = []
    for raw_key, raw_lines in raw.items():
        key = str(raw_key or "").strip()
        if not key:
            continue
        cleaned = _clean_lines(raw_lines)
        if cleaned:
            items.append((key, cleaned))
    return tuple(items)


def load_interaction_phrases(
    path: Path | str | None, *, allowed_root: Path | str | None = None
) -> dict[str, tuple[str, ...]]:
    """读取角色包 ``interaction_phrases.json``；越界、缺失或损坏均返回空字典。"""
    resolved = _resolve_bounded_file(path, allowed_root)
    if resolved is None:
        return {}
    target, mtime_ns, size = resolved
    return dict(_load_interaction_phrases_cached(str(target), mtime_ns, size))


def clear_phrases_cache() -> None:
    """清空台词文件缓存（重载角色包或测试用）。"""
    _load_character_phrases_cached.cache_clear()
    _load_interaction_phrases_cached.cache_clear()
