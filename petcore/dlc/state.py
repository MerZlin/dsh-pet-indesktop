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


def _read_mod_identity(mod_dir: Path) -> tuple[str, str, str] | None:
    """轻量读取 ``mod.json`` 的 ``(id, version, kind)``，跳过内容包全树递归扫描。"""
    from ..mods.manifest import (
        KINDS,
        MOD_FILE,
        SCHEMA_VERSION,
        is_valid_id,
        parse_version,
        path_within,
    )

    try:
        pack = Path(mod_dir).resolve()
        mod_file = (pack / MOD_FILE).resolve()
    except OSError:
        return None
    if not path_within(pack, mod_file) or not mod_file.is_file():
        return None
    try:
        raw = json.loads(mod_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA_VERSION:
        return None
    mod_id = str(raw.get("id") or "").strip()
    kind = str(raw.get("kind") or "").strip()
    version = str(raw.get("version") or "").strip()
    if not is_valid_id(mod_id) or kind not in KINDS or parse_version(version) is None:
        return None
    return mod_id, version, kind


def discover_local_installed(
    root: Path,
    *,
    index_items: Iterable[Any] = (),
    extra_mod_dirs: Iterable[Path] = (),
) -> dict[str, dict[str, Any]]:
    """扫描 Setup 安装目录、用户 ``mods/`` 与自定义 DLC 目录，识别未记入 ``dlc-state.json`` 的已安装项。"""
    from .. import paths
    from ..mods import trust
    from ..mods.manifest import MOD_FILE, path_within

    root = Path(root)
    install_dir = paths.install_mods_dir()
    resolved_install: Path | None = None
    if install_dir is not None:
        try:
            resolved_install = install_dir.resolve()
        except OSError:
            resolved_install = install_dir

    # 按加载覆盖顺序扫描：安装目录在先，用户目录/自定义目录在后（后者覆盖前者）。
    candidate_bases: list[Path] = []
    if install_dir is not None:
        candidate_bases.append(install_dir)
    for base in paths.user_mods_dirs(root):
        candidate_bases.append(base)
    for base in registered_mod_dirs(root):
        candidate_bases.append(base)
    for base in extra_mod_dirs:
        candidate_bases.append(Path(base))

    seen_bases: set[Path] = set()
    ordered_bases: list[Path] = []
    for base in candidate_bases:
        try:
            resolved = base.resolve()
        except OSError:
            resolved = base
        if resolved in seen_bases:
            continue
        seen_bases.add(resolved)
        ordered_bases.append(base)

    found_mods: dict[str, tuple[str, str, Path, bool]] = {}
    for base in ordered_bases:
        if not base.is_dir():
            continue
        try:
            children = sorted(
                (child for child in base.iterdir() if child.is_dir() and not child.name.startswith(".")),
                key=lambda child: child.name,
            )
        except OSError:
            continue
        for child in children:
            if not (child / MOD_FILE).is_file():
                continue
            identity = _read_mod_identity(child)
            if identity is None:
                continue
            mod_id, version, _mod_kind = identity
            try:
                resolved_child = child.resolve()
            except OSError:
                resolved_child = child
            in_setup = bool(
                resolved_install is not None and path_within(resolved_install, resolved_child)
            )
            from_setup = in_setup or trust.is_trusted(child)
            found_mods[mod_id] = (mod_id, version, child, from_setup)

    discovered: dict[str, dict[str, Any]] = {}
    for item in index_items:
        item_id = str(getattr(item, "id", "") or "").strip()
        kind = str(getattr(item, "kind", "") or "").strip()
        meta = getattr(item, "meta", None) or {}
        if not item_id or kind not in (KIND_FEATURE_MOD, KIND_CONTENT_MOD, KIND_CHARACTER_PACK):
            continue
        matched: tuple[str, str, Path, bool] | None = None
        if kind in (KIND_FEATURE_MOD, KIND_CONTENT_MOD):
            expected_id = str(meta.get("mod_id") or item_id).strip()
            matched = found_mods.get(expected_id)
        elif kind == KIND_CHARACTER_PACK:
            char_id = str(meta.get("character") or item_id).strip()
            candidates = (
                (char_id, char_id.removeprefix("character."))
                if char_id.startswith("character.")
                else (f"character.{char_id}", char_id)
            )
            for candidate_id in candidates:
                if candidate_id in found_mods:
                    matched = found_mods[candidate_id]
                    break
        if matched is None:
            continue
        mod_id, version, mod_dir, from_setup = matched
        discovered[item_id] = {
            "id": item_id,
            "kind": kind,
            "version": version,
            "sha256": "",
            "install_dir": str(mod_dir),
            "mod_id": mod_id,
            "source": "setup" if from_setup else "local",
            "managed_by_setup": bool(from_setup),
            "files": [],
            "meta": dict(meta) if isinstance(meta, dict) else {},
        }
    return discovered


def effective_installed_map(
    root: Path,
    state: DlcLocalState | None = None,
    *,
    index_items: Iterable[Any] = (),
    extra_mod_dirs: Iterable[Path] = (),
) -> dict[str, dict[str, Any]]:
    """合并本地扫描（Setup/手动安装）与 ``dlc-state.json``，得到清单展示与角标用的有效已安装表。"""
    current = state if state is not None else sync_with_disk(root)
    merged = discover_local_installed(
        root, index_items=index_items, extra_mod_dirs=extra_mod_dirs
    )
    for item_id, record in current.installed.items():
        if isinstance(record, dict):
            merged[str(item_id)] = dict(record)
    return merged
