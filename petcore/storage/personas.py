"""AI 人格卡共享存储（零 Qt、零网络）：包内只读预设 + 用户人格卡目录。

``examples/petcore-mods/ai.chat`` 与 ``petcore persona`` CLI 共用本模块作为唯一真值：
- 包内 ``persona_presets/*.json`` 永远只读；
- 用户新建或覆盖的人格卡统一写入 ``<data_root>/feature-data/ai.chat/personas/<id>.json``；
- 同 id 用户文件覆盖包内预设，删除用户文件即恢复包内默认。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .. import paths
from .config_lock import config_write_lock

DEFAULT_PERSONA = "whale_maid"
CUSTOM_PERSONA = "custom"

MAX_PRESETS = 64
MAX_NAME = 32
MAX_DESCRIPTION = 160
MAX_PROMPT = 20000
_USER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

FALLBACK_DEFAULT_PROMPT = (
    "你是「{name}」，一只住在主人桌面上的鲸鱼娘女仆。\n"
    "性格：温和、细心，会把主人当成需要照顾的人，但不越界、不替主人做决定。\n"
    "说话方式：自然的中文口语，少量语气词；不要每句都带颜文字。\n"
    "回答长度：默认三到六句话；主人问步骤、code 或排查问题时可以分点讲清楚，"
    "最多不超过八句，不刷屏。\n"
    "边界：不确定就直说，不编造事实；不假装看到了屏幕或文件，除非对话里真的提供了内容。"
)


@dataclass(frozen=True)
class PersonaPreset:
    id: str
    name: str
    description: str
    prompt: str
    builtin: bool = False

    def as_dict(self, *, include_prompt: bool = True) -> dict:
        payload = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "builtin": bool(self.builtin),
            "prompt_length": len(self.prompt),
        }
        if include_prompt:
            payload["prompt"] = self.prompt
        return payload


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


def read_persona_directory(directory: Path, *, builtin: bool) -> list[PersonaPreset]:
    presets: list[PersonaPreset] = []
    if not directory.is_dir():
        return presets
    for path in sorted(directory.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        persona_id = str(doc.get("id") or path.stem).strip()
        prompt = str(doc.get("prompt") or "").strip()
        if not persona_id or not prompt:
            continue
        presets.append(
            PersonaPreset(
                id=persona_id,
                name=str(doc.get("name") or persona_id).strip()[:MAX_NAME],
                description=str(doc.get("description") or "").strip()[:MAX_DESCRIPTION],
                prompt=prompt[:MAX_PROMPT],
                builtin=builtin,
            )
        )
    return presets


def discover_bundled_persona_dir(
    root: Path | None = None,
    extra_mod_dirs: Iterable[Path] = (),
) -> Path | None:
    """在不执行扩展 Python 源码的前提下，定位已安装或仓库内置的 ai.chat 人格预设目录。"""
    candidates: list[Path] = []
    if root is not None:
        for mod_root in paths.mods_dirs(Path(root), tuple(Path(p) for p in extra_mod_dirs)):
            candidates.append(mod_root / "ai.chat" / "persona_presets")
    else:
        install = paths.install_mods_dir()
        if install is not None:
            candidates.append(install / "ai.chat" / "persona_presets")
        candidates.append(paths.repo_root() / "mods" / "ai.chat" / "persona_presets")
        for extra in extra_mod_dirs:
            candidates.append(Path(extra) / "ai.chat" / "persona_presets")
    candidates.append(
        paths.repo_root() / "examples" / "petcore-mods" / "ai.chat" / "persona_presets"
    )
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_dir():
            return candidate
    return None


def new_user_id() -> str:
    return f"user-{uuid.uuid4().hex[:8]}"


def validate_preset(
    persona_id: str,
    name: str,
    description: str,
    prompt: str,
) -> tuple[str, str, str, str]:
    """规范化并校验人格卡；非法时抛 ``ValueError``（文案可直接给 UI/CLI）。"""
    clean_id = str(persona_id or "").strip()
    if not _USER_ID.fullmatch(clean_id):
        raise ValueError("人格卡 id 只能是小写字母、数字、- 和 _，长度 2–64")
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("人格名称不能为空")
    if len(clean_name) > MAX_NAME:
        raise ValueError(f"人格名称最多 {MAX_NAME} 个字")
    clean_description = str(description or "").strip()
    if len(clean_description) > MAX_DESCRIPTION:
        raise ValueError(f"人格说明最多 {MAX_DESCRIPTION} 个字")
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        raise ValueError("系统提示词不能为空")
    if len(clean_prompt) > MAX_PROMPT:
        raise ValueError(f"系统提示词最多 {MAX_PROMPT} 个字")
    return clean_id, clean_name, clean_description, clean_prompt


class PersonaStore:
    """用户人格卡目录；包内预设通过 ``load_all`` 合并进来，永不改写包内文件。"""

    def __init__(
        self,
        user_dir: Path | str,
        *,
        bundled_dir: Path | str | None = None,
        fallback_prompt: str = FALLBACK_DEFAULT_PROMPT,
        lock_root: Path | str | None = None,
    ) -> None:
        self.user_dir = Path(user_dir)
        self.bundled_dir = Path(bundled_dir) if bundled_dir is not None else None
        self.fallback_prompt = str(fallback_prompt or FALLBACK_DEFAULT_PROMPT)
        self.lock_root = Path(lock_root) if lock_root is not None else None

    @staticmethod
    def for_data_root(
        data_root: Path | str,
        *,
        bundled_dir: Path | str | None = None,
        extra_mod_dirs: Iterable[Path] = (),
        fallback_prompt: str = FALLBACK_DEFAULT_PROMPT,
    ) -> "PersonaStore":
        root = Path(data_root)
        resolved_bundled = (
            Path(bundled_dir)
            if bundled_dir is not None
            else discover_bundled_persona_dir(root, extra_mod_dirs)
        )
        return PersonaStore(
            root / "feature-data" / "ai.chat" / "personas",
            bundled_dir=resolved_bundled,
            fallback_prompt=fallback_prompt,
            lock_root=root,
        )

    def _lock(self):
        return config_write_lock(self.lock_root) if self.lock_root is not None else nullcontext()

    def bundled(self) -> tuple[PersonaPreset, ...]:
        directory = self.bundled_dir or discover_bundled_persona_dir(self.lock_root)
        presets = (
            read_persona_directory(directory, builtin=True)
            if directory is not None
            else []
        )
        if not presets:
            presets.append(
                PersonaPreset(
                    DEFAULT_PERSONA,
                    "鲸鱼娘女仆",
                    "默认人设",
                    self.fallback_prompt,
                    True,
                )
            )
        return tuple(presets)

    def bundled_ids(self) -> set[str]:
        return {item.id for item in self.bundled()}

    def user_presets(self) -> tuple[PersonaPreset, ...]:
        return tuple(read_persona_directory(self.user_dir, builtin=False))

    def load_all(self) -> tuple[PersonaPreset, ...]:
        bundled = self.bundled()
        user = self.user_presets()
        by_id = {item.id: item for item in bundled}
        for item in user:
            by_id[item.id] = item
        ordered = [by_id[item.id] for item in bundled]
        seen = {item.id for item in bundled}
        for item in user:
            if item.id in seen:
                continue
            seen.add(item.id)
            ordered.append(item)
        return tuple(ordered)

    def get(self, persona_id: str) -> PersonaPreset | None:
        target = str(persona_id or "").strip()
        if not target:
            return None
        return next((item for item in self.load_all() if item.id == target), None)

    def is_overridden(self, persona_id: str) -> bool:
        try:
            return self._path(str(persona_id)).is_file()
        except ValueError:
            return False

    def save(self, preset: PersonaPreset) -> PersonaPreset:
        clean_id, name, description, prompt = validate_preset(
            preset.id, preset.name, preset.description, preset.prompt
        )
        with self._lock():
            if len(self.user_presets()) >= MAX_PRESETS and not self.is_overridden(clean_id):
                raise ValueError(f"最多保存 {MAX_PRESETS} 张人格卡")
            self.user_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema": 1,
                "id": clean_id,
                "name": name,
                "description": description,
                "prompt": prompt,
            }
            raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            handle, temp_name = tempfile.mkstemp(
                prefix="persona.", suffix=".tmp", dir=str(self.user_dir)
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                    stream.write(raw)
                _replace_with_retry(temp_name, self._path(clean_id))
            except BaseException:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
        return PersonaPreset(clean_id, name, description, prompt, False)

    def delete(self, persona_id: str) -> bool:
        path = self._path(str(persona_id))
        with self._lock():
            try:
                path.unlink()
            except FileNotFoundError:
                return False
            return True

    def reset_builtin(self, persona_id: str) -> bool:
        return self.delete(persona_id)

    def _path(self, persona_id: str) -> Path:
        clean = str(persona_id or "").strip()
        if not _USER_ID.fullmatch(clean):
            raise ValueError("invalid persona id")
        return self.user_dir / f"{clean}.json"


__all__ = [
    "CUSTOM_PERSONA",
    "DEFAULT_PERSONA",
    "FALLBACK_DEFAULT_PROMPT",
    "MAX_DESCRIPTION",
    "MAX_NAME",
    "MAX_PRESETS",
    "MAX_PROMPT",
    "PersonaPreset",
    "PersonaStore",
    "discover_bundled_persona_dir",
    "new_user_id",
    "read_persona_directory",
    "validate_preset",
]
