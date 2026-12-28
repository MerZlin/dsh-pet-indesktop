"""运行期右键菜单目录快照 ``<data_root>/menu-catalog.json`` 读写（零 Qt）。

运行期 ``CoreHost.reload_menu()`` 在已注册菜单项集合变化时原子写出快照
（含核心项与全部已加载扩展动态注册的 ``owner:id`` 菜单项）；无头 CLI 读取
该快照并与 ``CORE_MENU_ITEMS`` 及已保存布局合并，既零 Qt、又不执行任何
第三方扩展源码。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..engine.menu_catalog import CORE_MENU_ITEM_MAP, CORE_MENU_ITEMS

FILENAME = "menu-catalog.json"
SCHEMA_VERSION = 1

logger = logging.getLogger("petcore.storage.menu_catalog")

_LAST_DIGEST_LOCK = threading.Lock()
_LAST_DIGESTS: dict[str, str] = {}


def menu_catalog_path(root: Path | str) -> Path:
    return Path(root) / FILENAME


def _canonical_entries(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        item_id = str(raw.get("id") or "").strip()
        if not item_id:
            continue
        owner = str(raw.get("owner") or "core").strip() or "core"
        normalized.append(
            {
                "id": item_id,
                "label": str(raw.get("label") or item_id).strip(),
                "owner": owner,
                "owner_label": str(raw.get("owner_label") or ("核心" if owner == "core" else owner)).strip(),
                "icon": str(raw.get("icon") or "").strip(),
                "order": int(raw.get("order") or 100),
                "checkable": bool(raw.get("checkable", False)),
                "has_submenu": bool(raw.get("has_submenu", False)),
                "available": bool(raw.get("available", True)),
                "system_protected": bool(
                    raw.get("system_protected")
                    or (item_id in CORE_MENU_ITEM_MAP and CORE_MENU_ITEM_MAP[item_id].system_protected)
                ),
                "source": "core" if owner == "core" else "mod",
            }
        )
    normalized.sort(key=lambda item: (0 if item["owner"] == "core" else 1, item["order"], item["id"]))
    return normalized


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def write_menu_catalog_snapshot(
    root: Path | str,
    entries: Sequence[Mapping[str, Any]],
) -> bool:
    """仅当已注册菜单目录真正变化时原子写出快照；未变时 0 磁盘 I/O。"""
    path = menu_catalog_path(root)
    canonical = _canonical_entries(entries)
    digest_body = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(digest_body.encode("utf-8")).hexdigest()
    try:
        cache_key = str(path.resolve())
    except OSError:
        cache_key = str(path)

    with _LAST_DIGEST_LOCK:
        if _LAST_DIGESTS.get(cache_key) == digest and path.is_file():
            return False

    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "count": len(canonical),
        "items": canonical,
    }
    try:
        _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        logger.debug("failed to write menu-catalog.json", exc_info=True)
        return False

    with _LAST_DIGEST_LOCK:
        _LAST_DIGESTS[cache_key] = digest
    return True


def read_menu_catalog_snapshot(root: Path | str) -> tuple[list[dict[str, Any]], str]:
    """读取运行期快照；缺失或损坏时返回空列表。"""
    path = menu_catalog_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return [], ""
    updated_at = str(raw.get("updated_at") or "")
    return _canonical_entries(raw["items"]), updated_at


def _layout_action_ids(layout: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(layout, Mapping):
        return []
    found: list[str] = []

    def walk(nodes) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            if node.get("type") == "action":
                aid = str(node.get("id") or "").strip()
                if aid and aid not in found:
                    found.append(aid)
            elif node.get("type") == "submenu":
                walk(node.get("children"))

    walk(layout.get("nodes"))
    return found


def load_effective_menu_catalog(
    root: Path | str,
    *,
    saved_layout: Mapping[str, Any] | None = None,
    default_layout: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """合并核心真值 + 运行期快照 + 模板/已保存布局中的菜单项。"""
    by_id: dict[str, dict[str, Any]] = {}
    for meta in CORE_MENU_ITEMS:
        entry = meta.as_dict()
        entry["available"] = True
        by_id[meta.id] = entry

    snapshot_items, updated_at = read_menu_catalog_snapshot(root)
    snapshot_present = bool(snapshot_items)
    for item in snapshot_items:
        item_id = item["id"]
        merged = dict(by_id.get(item_id, {}))
        merged.update(item)
        merged["source"] = "core" if item_id in CORE_MENU_ITEM_MAP else "runtime-snapshot"
        by_id[item_id] = merged

    for source_name, layout in (("template", default_layout), ("layout", saved_layout)):
        for action_id in _layout_action_ids(layout):
            if action_id in by_id:
                continue
            owner = action_id.split(":", 1)[0] if ":" in action_id else "unknown"
            by_id[action_id] = {
                "id": action_id,
                "label": action_id,
                "owner": owner,
                "owner_label": owner,
                "icon": "",
                "order": 200,
                "checkable": False,
                "has_submenu": False,
                "available": False,
                "system_protected": False,
                "source": source_name,
            }

    items = sorted(
        by_id.values(),
        key=lambda item: (0 if item["owner"] == "core" else 1, int(item.get("order", 100)), item["id"]),
    )
    meta = {
        "snapshot_present": snapshot_present,
        "snapshot_path": str(menu_catalog_path(root)),
        "snapshot_updated_at": updated_at,
        "core_count": sum(1 for item in items if item["owner"] == "core"),
        "mod_count": sum(1 for item in items if item["owner"] != "core"),
    }
    return items, meta


__all__ = [
    "FILENAME",
    "SCHEMA_VERSION",
    "load_effective_menu_catalog",
    "menu_catalog_path",
    "read_menu_catalog_snapshot",
    "write_menu_catalog_snapshot",
]
