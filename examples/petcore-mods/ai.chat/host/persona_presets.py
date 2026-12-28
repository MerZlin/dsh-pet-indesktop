"""AI 人设预设：包内只读 + 用户人格卡（data-over-code）。

包内预设放在 ``examples/petcore-mods/ai.chat/persona_presets/*.json``，安装后
只读；用户保存的人格卡落在 ``<data_root>/feature-data/ai.chat/personas/``。
同 id 的用户文件覆盖包内预设（可重命名/改提示词），新 id 追加。坏文件跳过，
不影响其它卡；旧调用 ``load_presets()`` 仍只读包内目录。
"""

from __future__ import annotations

from pathlib import Path

from petcore.storage.personas import (
    CUSTOM_PERSONA,
    DEFAULT_PERSONA,
    MAX_DESCRIPTION,
    MAX_NAME,
    MAX_PRESETS,
    MAX_PROMPT,
    PersonaPreset,
    PersonaStore as _BasePersonaStore,
    _USER_ID,
    new_user_id,
    read_persona_directory as _read_directory,
    validate_preset,
)

from .prompts import DEFAULT_PROMPT, with_capability_boundary

PRESET_DIR = Path(__file__).resolve().parent.parent / "persona_presets"


def load_presets(
    directory: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> tuple[PersonaPreset, ...]:
    if user_dir is not None:
        return PersonaStore(user_dir).load_all()
    base = Path(directory) if directory is not None else PRESET_DIR
    presets = _read_directory(base, builtin=True)
    if not presets:
        presets.append(
            PersonaPreset(
                DEFAULT_PERSONA, "鲸鱼娘女仆", "默认人设", DEFAULT_PROMPT, True
            )
        )
    return tuple(presets)


def preset_for(
    persona_id: str, presets: tuple[PersonaPreset, ...] | None = None
) -> PersonaPreset | None:
    pool = presets if presets is not None else load_presets()
    return next((item for item in pool if item.id == str(persona_id)), None)


def resolve_prompt(
    persona_id: object,
    custom_prompt: object,
    character_name: str,
    presets: tuple[PersonaPreset, ...] | None = None,
) -> str:
    """按「显式选择 → 自定义提示词 → 默认预设」解析最终 system prompt。"""
    pool = presets if presets is not None else load_presets()
    chosen = str(persona_id or "").strip()
    custom = str(custom_prompt or "").strip()
    if not chosen:
        chosen = CUSTOM_PERSONA if custom else DEFAULT_PERSONA
    if chosen == CUSTOM_PERSONA:
        if not custom:
            return with_capability_boundary(DEFAULT_PROMPT.format(name=character_name))
        return with_capability_boundary(_format_prompt(custom, character_name))
    preset = preset_for(chosen, pool) or (pool[0] if pool else None)
    if preset is None:
        return with_capability_boundary(DEFAULT_PROMPT.format(name=character_name))
    return with_capability_boundary(_format_prompt(preset.prompt, character_name))


def _format_prompt(text: str, character_name: str) -> str:
    try:
        return text.format(name=character_name)
    except (KeyError, IndexError, ValueError):
        # 自定义提示词里可能有 JSON 花括号；原样保留比抛错更安全。
        return text


class PersonaStore(_BasePersonaStore):
    """用户人格卡目录；默认绑定随包 ``PRESET_DIR`` 与 ``DEFAULT_PROMPT``。"""

    def __init__(self, user_dir: Path | str, *, lock_root: Path | str | None = None) -> None:
        super().__init__(
            user_dir,
            bundled_dir=PRESET_DIR,
            fallback_prompt=DEFAULT_PROMPT,
            lock_root=lock_root,
        )

    @staticmethod
    def for_data_root(data_root: Path | str) -> "PersonaStore":
        root = Path(data_root)
        return PersonaStore(
            root / "feature-data" / "ai.chat" / "personas",
            lock_root=root,
        )


__all__ = [
    "CUSTOM_PERSONA",
    "DEFAULT_PERSONA",
    "MAX_DESCRIPTION",
    "MAX_NAME",
    "MAX_PRESETS",
    "MAX_PROMPT",
    "PRESET_DIR",
    "PersonaPreset",
    "PersonaStore",
    "_USER_ID",
    "load_presets",
    "new_user_id",
    "preset_for",
    "resolve_prompt",
    "validate_preset",
]
