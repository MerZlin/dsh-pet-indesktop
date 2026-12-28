"""用户主动从旧版 JSON 导入偏好。与启动时只补缺的七域迁移相互独立。"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config, ScopedConfig, _looks_like_secret, _map_legacy_data
from .settings_schema import SETTINGS
from .storage.config_lock import config_write_lock

# 身份、执行程序、扩展授权和自动启动不能从配置文件继承。
_KEEP_CURRENT = {
    "character", "allow_feature_mods", "quick_launch_apps", "music_player_paths",
    "ai_agent_custom_agents", "ai_agent_command_enabled",
    "local_llm_runtime_path", "local_llm_autostart", "local_llm_active_model_id",
}
_PROFILE = re.compile(r"config-(?:slot|pet)-\d+\.json", re.IGNORECASE)


@dataclass(frozen=True)
class ImportPlan:
    sources: tuple[Path, ...]
    changes: dict[str, Any]
    skipped: int
    unchanged: int


def _read(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path.name} 不是有效的 JSON 配置。") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name} 的顶层必须是 JSON 对象。")
    return raw


def _preferences(raw: dict, *, profile: bool) -> dict:
    # 保留新版同名键，并且只认已有迁移表中明确的旧名。新旧并存时新名优先。
    values = {**_map_legacy_data(raw), **raw}
    # 旧壳带独立的 pitch，语速是百分比偏移，音量是百分比。缺少旧格式标记时不猜单位。
    if "schema" not in raw and "voice_chime_pitch" in raw:
        for key, offset in (("voice_chime_rate", 100), ("voice_chime_volume", 0)):
            percent = values.get(key)
            if type(percent) in (int, float) and -offset <= percent <= 100:
                values[key] = (percent + offset) / 100
    result = {}
    for key, value in values.items():
        spec = SETTINGS.get(key)
        if not spec or spec.kind != "preference" or spec.sensitive or key in _KEEP_CURRENT:
            continue
        if profile and spec.scope != "pet":
            continue
        if spec.type in {"float", "int"}:
            if type(value) not in (int, float):
                continue
        elif type(value) is not type(spec.default):
            continue
        if spec.choices and value not in spec.choices:
            continue
        try:
            if _looks_like_secret(value):
                continue
            # 与保存时的 UTF-8 编码一致，逐项拒绝孤立代理字符和嵌套的 NaN/Infinity。
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            continue
        result[key] = value
    return result


def preview_import(config: ScopedConfig, source: Path) -> ImportPlan:
    """只读预览。旧壳主宠的独立档案比全局文件里残留的每宠值优先。"""
    sources = [source]
    profile = source.with_name("config-slot-0.json")
    if source.name.lower() == "config.json" and profile.is_file():
        sources.append(profile)
    values = {}
    total = 0
    for path in sources:
        raw = _read(path)
        total += len(raw)
        values.update(_preferences(raw, profile=bool(_PROFILE.fullmatch(path.name))))

    # 只取源文件提供、且现版归一化后仍然有效的偏好。失效值不能用默认值冲掉现值。
    current = config.snapshot()
    normalized = Config(config.root, {**current, **values})
    valid = {k: v for k, v in values.items() if normalized.get(k) == v}
    if valid.get("stream_capture_keycolor") and not valid.get("stream_capture_mode", current["stream_capture_mode"]):
        del valid["stream_capture_keycolor"]  # 不隐式开启源文件没提供的直播模式
    changes = {k: v for k, v in valid.items() if current[k] != v}
    return ImportPlan(tuple(sources), changes, total - len(valid), len(valid) - len(changes))


def apply_import(config: ScopedConfig, plan: ImportPlan, *, opened: dict | None = None) -> Path:
    """保存确认过的值。分文件备份，子宠写入失败时还原已提交的全局文件。"""
    # 只写用户在本窗口改过的字段及预览确认的差异，单宠导入不重写全局文件。
    edits = {}
    if opened is not None:
        edits = {k: v for k, v in config.snapshot().items() if opened.get(k) != v}
    updates = {config.global_config: {}, config.pet_config: {}}
    for key, value in {**edits, **plan.changes}.items():
        updates[config._config(key)][key] = value
    targets = [target for target, fields in updates.items() if fields]
    with config_write_lock(config.root):
        snapshots = {target: target.snapshot() for target in targets}
        backup = Path(tempfile.mkdtemp(prefix="config-import-backup-", dir=config.root))
        for target in targets:
            if target.path.exists():
                shutil.copyfile(target.path, backup / target.path.name)
        saved = []
        try:
            for target in targets:
                # 在锁内从刚备份的磁盘版本合并，保留预览期间 CLI 的其他写入。
                # 同批归一化，避免逐个 set 使色键覆盖同批的直播模式。
                original = backup / target.path.name
                latest = _read(original) if original.exists() else snapshots[target]
                target.restore({**latest, **updates[target]})
                target.save()
                saved.append(target)
        except (OSError, ValueError, TypeError):
            for target, snapshot in snapshots.items():
                target.restore(snapshot)
            for target in saved:
                original = backup / target.path.name
                if original.exists():
                    os.replace(original, target.path)
                else:
                    target.path.unlink(missing_ok=True)
            raise
    return backup
