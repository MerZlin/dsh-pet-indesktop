"""官方 DLC 本地状态持久化（``<data_root>/dlc-state.json``，零 Qt、零网络）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .model import (
    KIND_CHARACTER_PACK,
    KIND_CONTENT_MOD,
    KIND_FEATURE_MOD,
    KIND_LOCAL_LLM_MODEL,
    KIND_LOCAL_LLM_RUNTIME,
    KIND_STANDALONE_DLC,
)

STATE_FILE = "dlc-state.json"
STATE_SCHEMA = 1


def state_path(root: Path) -> Path:
    return Path(root) / STATE_FILE


@dataclass
class DlcLocalState:
    schema: int = STATE_SCHEMA
    installed: dict[str, dict[str, Any]] = field(default_factory=dict)
    seen_ids: list[str] = field(default_factory=list)
    local_models: dict[str, dict[str, Any]] = field(default_factory=dict)

    def seen_set(self) -> set[str]:
        return set(self.seen_ids)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state(root: Path) -> DlcLocalState:
    path = state_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DlcLocalState()
    if not isinstance(raw, dict):
        return DlcLocalState()
    installed: dict[str, dict[str, Any]] = {}
    if isinstance(raw.get("installed"), dict):
        for key, value in raw["installed"].items():
            if isinstance(key, str) and isinstance(value, dict):
                installed[key] = dict(value)
    seen_ids: list[str] = []
    if isinstance(raw.get("seen_ids"), list):
        seen_ids = list(
            dict.fromkeys(str(item) for item in raw["seen_ids"] if isinstance(item, str) and item)
        )
    local_models: dict[str, dict[str, Any]] = {}
    if isinstance(raw.get("local_models"), dict):
        for key, value in raw["local_models"].items():
            if isinstance(key, str) and isinstance(value, dict):
                local_models[key] = dict(value)
    return DlcLocalState(
        schema=STATE_SCHEMA,
        installed=installed,
        seen_ids=seen_ids,
        local_models=local_models,
    )


def save_state(root: Path, state: DlcLocalState) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": STATE_SCHEMA,
        "installed": state.installed,
        "seen_ids": list(dict.fromkeys(state.seen_ids)),
        "local_models": state.local_models,
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(body, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def record_installed(
    root: Path,
    *,
    item_id: str,
    kind: str,
    version: str,
    sha256: str = "",
    install_dir: str = "",
    mod_id: str = "",
    source: str = "dlc",
    meta: dict[str, Any] | None = None,
    files: list[str] | tuple[str, ...] = (),
) -> DlcLocalState:
    state = load_state(root)
    state.installed[item_id] = {
        "id": item_id,
        "kind": kind,
        "version": version,
        "sha256": sha256,
        "install_dir": install_dir,
        "mod_id": mod_id,
        "source": source,
        "installed_at": _now_iso(),
        "files": list(files),
        "meta": dict(meta or {}),
    }
    if item_id not in state.seen_ids:
        state.seen_ids.append(item_id)
    save_state(root, state)
    return state


def remove_installed(root: Path, item_id: str) -> DlcLocalState:
    state = load_state(root)
    state.installed.pop(str(item_id), None)
    save_state(root, state)
    return state


def mark_seen(root: Path, item_ids: Iterable[str]) -> DlcLocalState:
    state = load_state(root)
    existing = set(state.seen_ids)
    changed = False
    for item_id in item_ids:
        text = str(item_id or "").strip()
        if text and text not in existing:
            state.seen_ids.append(text)
            existing.add(text)
            changed = True
    if changed:
        save_state(root, state)
    return state


def add_local_model(
    root: Path,
    *,
    model_id: str,
    name: str,
    gguf_path: str,
    alias: str,
    mmproj_path: str = "",
    context_size: int = 8192,
    reasoning_off: bool = True,
) -> DlcLocalState:
    state = load_state(root)
    state.local_models[model_id] = {
        "id": model_id,
        "name": name,
        "source": "local_file",
        "external_path": str(gguf_path),
        "mmproj_path": str(mmproj_path or ""),
        "alias": str(alias or model_id),
        "context_size": int(context_size or 8192),
        "reasoning_off": bool(reasoning_off),
        "added_at": _now_iso(),
    }
    save_state(root, state)
    return state


def remove_local_model(root: Path, model_id: str) -> DlcLocalState:
    state = load_state(root)
    state.local_models.pop(str(model_id), None)
    save_state(root, state)
    return state


def _mod_exists(root: Path, mod_id: str, install_dir: Path | None = None) -> bool:
    if install_dir is not None:
        return (install_dir / "mod.json").is_file()
    if not mod_id:
        return False
    return (Path(root) / "mods" / mod_id / "mod.json").is_file()


def registered_mod_dirs(root: Path) -> tuple[Path, ...]:
    """返回 ``dlc-state.json`` 里登记在自定义目录（非 ``<root>/mods``）的 mod 父目录。"""
    root = Path(root)
    try:
        default_mods = (root / "mods").resolve()
    except OSError:
        default_mods = root / "mods"
    state = load_state(root)
    dirs: list[Path] = []
    seen: set[Path] = set()
    for record in state.installed.values():
        if str(record.get("kind") or "") not in (
            KIND_CHARACTER_PACK,
            KIND_CONTENT_MOD,
            KIND_FEATURE_MOD,
        ):
            continue
        raw_dir = str(record.get("install_dir") or "").strip()
        if not raw_dir:
            continue
        mod_dir = Path(raw_dir)
        if not (mod_dir / "mod.json").is_file():
            continue
        try:
            parent = mod_dir.parent.resolve()
        except OSError:
            continue
        if parent == default_mods or parent in seen:
            continue
        seen.add(parent)
        dirs.append(mod_dir.parent)
    return tuple(dirs)


def registered_feature_mod_paths(root: Path) -> frozenset[Path]:
    """返回 ``dlc-state.json`` 里登记且实际存在的 ``feature_mod`` 精确路径集合。"""
    root = Path(root)
    state = load_state(root)
    paths_set: set[Path] = set()
    for record in state.installed.values():
        if str(record.get("kind") or "") != KIND_FEATURE_MOD:
            continue
        raw_dir = str(record.get("install_dir") or "").strip()
        if not raw_dir:
            continue
        mod_dir = Path(raw_dir)
        if not (mod_dir / "mod.json").is_file():
            continue
        try:
            paths_set.add(mod_dir.resolve())
        except OSError:
            continue
    return frozenset(paths_set)


def sync_with_disk(root: Path, state: DlcLocalState | None = None) -> DlcLocalState:
    """用磁盘真实文件状态核对 ``dlc-state.json``；外部手动删包时自动退回未安装。"""
    root = Path(root)
    current = state or load_state(root)
    stale_ids: list[str] = []
    for item_id, record in current.installed.items():
        kind = str(record.get("kind") or "")
        install_dir = Path(str(record.get("install_dir") or "")) if record.get("install_dir") else None
        mod_id = str(record.get("mod_id") or "")
        if kind in (KIND_CHARACTER_PACK, KIND_FEATURE_MOD, KIND_CONTENT_MOD):
            if not _mod_exists(root, mod_id, install_dir):
                stale_ids.append(item_id)
        elif kind == KIND_STANDALONE_DLC:
            if install_dir is None or not install_dir.is_dir():
                stale_ids.append(item_id)
        elif kind == KIND_LOCAL_LLM_RUNTIME:
            meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
            binary = str(meta.get("binary") or "llama-server.exe")
            if install_dir is None or not (install_dir / binary).is_file():
                stale_ids.append(item_id)
        elif kind == KIND_LOCAL_LLM_MODEL:
            meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
            entry = str(meta.get("entry_file") or "")
            if install_dir is None or not install_dir.is_dir():
                stale_ids.append(item_id)
            elif entry and not (install_dir / entry).is_file():
                stale_ids.append(item_id)
    if stale_ids:
        for item_id in stale_ids:
            current.installed.pop(item_id, None)
        save_state(root, current)
    return current
