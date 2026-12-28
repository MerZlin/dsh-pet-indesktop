"""``<data_root>/animation-groups.json`` 的持久化读写（零 Qt）。

特点：
- 按 ``character_id`` 全局保存，同角色多只桌宠共享同一套分组与显示别名；
- 读取使用 ``(mtime_ns, size)`` 惰性签名缓存，稳态 0 轮询、0 重复解析，
  外部 AI 通过 CLI 改完后下次右键展开「播放动画」立即生效；
- 写入全部经 ``config_write_lock`` + 临时文件 + Windows 退避 ``os.replace``；
- 损坏文件一次性隔离为 ``animation-groups.json.bak``（不覆盖已有备份），退回默认行为。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping

from ..engine.animation_groups import (
    ANIMATION_GROUPS_SCHEMA_VERSION,
    is_empty_plan,
    normalize_document,
    plan_summary,
    validate_character_plan,
)
from .config_lock import config_write_lock

FILENAME = "animation-groups.json"
logger = logging.getLogger("petcore.storage.animation_groups")

_STORE_CACHE_LOCK = threading.Lock()
_STORE_CACHE: dict[str, "AnimationGroupStore"] = {}


def animation_groups_path(root: Path | str) -> Path:
    return Path(root) / FILENAME


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    handle, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        last: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                last = None
                break
            except PermissionError as exc:
                last = exc
                time.sleep(0.05 * (attempt + 1))
        if last is not None:
            raise last
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class AnimationGroupStore:
    """带惰性文件签名缓存与跨进程目录锁的素材分组存储。"""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.path = self.root / FILENAME
        self.backup_path = self.root / f"{FILENAME}.bak"
        self._lock = threading.RLock()
        self._cached_sig: tuple[int, int] | None = None
        self._cached_doc: dict[str, Any] = {
            "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
            "characters": {},
        }
        self._corrupt_backup: str = ""

    @property
    def corrupt_backup(self) -> str:
        return self._corrupt_backup

    def _signature(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return (int(stat.st_mtime_ns), int(stat.st_size))

    def _quarantine(self) -> None:
        logger.warning("animation-groups.json 无法解析，退回默认分组：%s", self.path)
        if self.backup_path.exists():
            self._corrupt_backup = str(self.backup_path)
            return
        try:
            self.backup_path.write_bytes(self.path.read_bytes())
            self._corrupt_backup = str(self.backup_path)
        except OSError:
            logger.warning("animation-groups.json 备份失败：%s", self.backup_path)

    def _read_disk(self) -> dict[str, Any]:
        empty = {
            "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
            "characters": {},
        }
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return empty
        try:
            raw = json.loads(text)
        except ValueError:
            self._quarantine()
            return empty
        if not isinstance(raw, dict) or not isinstance(raw.get("characters", {}), dict):
            self._quarantine()
            return empty
        return normalize_document(raw)

    def load(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            sig = self._signature()
            if not force and sig == self._cached_sig:
                return deepcopy(self._cached_doc)
            if sig is None:
                self._cached_doc = {
                    "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
                    "characters": {},
                }
                self._cached_sig = None
                return deepcopy(self._cached_doc)
            doc = self._read_disk()
            self._cached_doc = doc
            self._cached_sig = sig
            return deepcopy(doc)

    def plan_for(self, character_id: str) -> dict[str, Any] | None:
        cid = str(character_id or "").strip()
        if not cid:
            return None
        doc = self.load()
        plan = doc.get("characters", {}).get(cid)
        if not isinstance(plan, dict) or is_empty_plan(plan):
            return None
        return deepcopy(plan)

    def summary_for(self, character_id: str) -> dict[str, Any]:
        return plan_summary(self.plan_for(character_id))

    def customized_characters(self) -> list[str]:
        doc = self.load()
        return sorted(doc.get("characters", {}).keys())

    def save_character(
        self,
        character_id: str,
        plan: Mapping[str, Any],
    ) -> dict[str, Any]:
        cid = str(character_id or "").strip()
        if not cid:
            raise ValueError("character_id 不能为空")
        validation = validate_character_plan(plan)
        if not validation.ok:
            raise ValueError("；".join(validation.errors))
        cleaned = validation.normalized

        with self._lock:
            with config_write_lock(self.root):
                doc = self._read_disk()
                characters = dict(doc.get("characters") or {})
                if is_empty_plan(cleaned):
                    characters.pop(cid, None)
                else:
                    characters[cid] = cleaned
                new_doc = {
                    "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
                    "characters": dict(sorted(characters.items())),
                }
                _atomic_write_json(self.path, new_doc)
                self._cached_doc = deepcopy(new_doc)
                self._cached_sig = self._signature()
        return deepcopy(cleaned)

    def reset_character(self, character_id: str) -> bool:
        cid = str(character_id or "").strip()
        if not cid:
            return False
        with self._lock:
            with config_write_lock(self.root):
                doc = self._read_disk()
                characters = dict(doc.get("characters") or {})
                if cid not in characters:
                    return False
                characters.pop(cid, None)
                new_doc = {
                    "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
                    "characters": dict(sorted(characters.items())),
                }
                _atomic_write_json(self.path, new_doc)
                self._cached_doc = deepcopy(new_doc)
                self._cached_sig = self._signature()
                return True

    def reset_all(self) -> int:
        with self._lock:
            with config_write_lock(self.root):
                doc = self._read_disk()
                count = len(doc.get("characters") or {})
                if count == 0 and not self.path.exists():
                    return 0
                new_doc = {
                    "schema_version": ANIMATION_GROUPS_SCHEMA_VERSION,
                    "characters": {},
                }
                _atomic_write_json(self.path, new_doc)
                self._cached_doc = deepcopy(new_doc)
                self._cached_sig = self._signature()
                return count


def store_for(root: Path | str) -> AnimationGroupStore:
    """进程内按数据根复用的存储实例（共享 mtime 缓存，避免每次右键新建）。"""
    try:
        key = str(Path(root).resolve())
    except OSError:
        key = str(Path(root))
    with _STORE_CACHE_LOCK:
        existing = _STORE_CACHE.get(key)
        if existing is None:
            existing = AnimationGroupStore(Path(root))
            _STORE_CACHE[key] = existing
        return existing


__all__ = [
    "AnimationGroupStore",
    "FILENAME",
    "animation_groups_path",
    "store_for",
]
