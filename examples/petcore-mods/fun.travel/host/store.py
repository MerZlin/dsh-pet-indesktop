"""旅行肥鱼原子持久化存储（零 Qt、零网络）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Mapping

from . import home_engine
from .catalog import TravelCatalog
from .engine import DEFAULT_PREFERENCES, normalize_preferences

ALLOWED_COVER_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_NON_FAVORITE_POSTCARDS = 60
_DEST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _default_state() -> dict[str, Any]:
    return {
        "schema": 2,
        "trips": {},
        "stamps": {},
        "souvenirs": {},
        "recent_dest_ids": [],
        "custom_covers": {},
        "home": {},
    }


def _default_postcards() -> dict[str, Any]:
    return {"schema": 1, "items": []}


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(encoded, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json_safe(path: Path, default_factory) -> dict[str, Any]:
    if not path.exists():
        return default_factory()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except (OSError, ValueError, TypeError):
        pass
    backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
    try:
        if not backup.exists():
            os.replace(path, backup)
    except OSError:
        pass
    return default_factory()


class TravelStore:
    """将全部状态隔离存放在 `<data_root>/feature-data/fun.travel/`。"""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.prefs_path = self.root / "preferences.json"
        self.state_path = self.root / "state.json"
        self.postcards_path = self.root / "postcards.json"
        self.covers_dir = self.root / "covers"

    # ---------------------------------------------------------------- 偏好

    def preferences(self) -> dict[str, Any]:
        raw = _read_json_safe(self.prefs_path, lambda: dict(DEFAULT_PREFERENCES))
        return normalize_preferences(raw)

    def save_preferences(self, prefs: Mapping[str, Any]) -> dict[str, Any]:
        normalized = normalize_preferences(prefs)
        _atomic_write_json(self.prefs_path, normalized)
        return normalized

    # ---------------------------------------------------------------- 状态与行程

    def state(self) -> dict[str, Any]:
        raw = _read_json_safe(self.state_path, _default_state)
        base = _default_state()
        for key in ("trips", "stamps", "souvenirs", "custom_covers", "home"):
            val = raw.get(key)
            if isinstance(val, dict):
                base[key] = dict(val)
        recent = raw.get("recent_dest_ids")
        if isinstance(recent, list):
            base["recent_dest_ids"] = [
                str(item) for item in recent if str(item or "").strip()
            ][-24:]
        return base

    def save_state(self, state: Mapping[str, Any]) -> None:
        payload = dict(state)
        payload["schema"] = 2
        _atomic_write_json(self.state_path, payload)

    def home_state(self, catalog: TravelCatalog, now_ts: float = 0.0) -> dict[str, Any]:
        data = self.state()
        return home_engine.normalize_home_state(
            data.get("home"),
            catalog,
            legacy_souvenirs=data.get("souvenirs"),
            legacy_stamps=data.get("stamps"),
            now_ts=now_ts,
        )

    def save_home_state(
        self, home: Mapping[str, Any], *, stamps: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        data = self.state()
        data["home"] = dict(home)
        if stamps is not None:
            data["stamps"] = dict(stamps)
        self.save_state(data)
        return data

    def active_trip(self, slot: int) -> dict[str, Any] | None:
        trips = self.state()["trips"]
        entry = trips.get(str(int(slot)))
        return dict(entry) if isinstance(entry, dict) else None

    def all_active_trips(self) -> dict[int, dict[str, Any]]:
        trips = self.state()["trips"]
        result: dict[int, dict[str, Any]] = {}
        for key, value in trips.items():
            if not isinstance(value, dict):
                continue
            try:
                slot = int(key)
            except (TypeError, ValueError):
                continue
            result[slot] = dict(value)
        return result

    def set_active_trip(self, slot: int, trip: Mapping[str, Any]) -> None:
        data = self.state()
        data["trips"][str(int(slot))] = dict(trip)
        self.save_state(data)

    def clear_active_trip(self, slot: int) -> None:
        data = self.state()
        if str(int(slot)) in data["trips"]:
            data["trips"].pop(str(int(slot)), None)
            self.save_state(data)

    def record_trip_completion(
        self,
        dest_id: str,
        souvenir_id: str,
        now_iso: str,
        *,
        slot: int | None = None,
        clovers_earned: int = 0,
        tickets_earned: int = 0,
        duration_sec: int = 0,
        catalog: TravelCatalog | None = None,
        now_ts: float = 0.0,
    ) -> dict[str, Any]:
        data = self.state()
        if slot is not None:
            data["trips"].pop(str(int(slot)), None)

        home: dict[str, Any] | None = None
        if catalog is not None:
            home = home_engine.normalize_home_state(
                data.get("home"),
                catalog,
                legacy_souvenirs=data.get("souvenirs"),
                legacy_stamps=data.get("stamps"),
                now_ts=now_ts,
            )

        stamps = data["stamps"]
        stamp_entry = stamps.get(dest_id)
        if not isinstance(stamp_entry, dict):
            stamp_entry = {"count": 0, "first_at": now_iso, "last_at": now_iso}
        stamp_entry["count"] = int(stamp_entry.get("count", 0) or 0) + 1
        stamp_entry.setdefault("first_at", now_iso)
        stamp_entry["last_at"] = now_iso
        stamps[dest_id] = stamp_entry

        if souvenir_id:
            souvenirs = data["souvenirs"]
            s_entry = souvenirs.get(souvenir_id)
            if not isinstance(s_entry, dict):
                s_entry = {"count": 0, "first_at": now_iso, "last_at": now_iso}
            s_entry["count"] = int(s_entry.get("count", 0) or 0) + 1
            s_entry.setdefault("first_at", now_iso)
            s_entry["last_at"] = now_iso
            souvenirs[souvenir_id] = s_entry

        recent = list(data.get("recent_dest_ids") or [])
        recent.append(str(dest_id))
        data["recent_dest_ids"] = recent[-24:]

        if catalog is not None and home is not None:
            home["clovers"] = int(home.get("clovers", 0) or 0) + max(0, int(clovers_earned))
            home["tickets"] = int(home.get("tickets", 0) or 0) + max(0, int(tickets_earned))
            if souvenir_id:
                pantry = home.setdefault("pantry", {})
                pantry[souvenir_id] = int(pantry.get(souvenir_id, 0) or 0) + 1
            stats = home.setdefault("stats", {})
            stats["total_trips"] = int(stats.get("total_trips", 0) or 0) + 1
            if 0 < int(duration_sec) <= 900:
                stats["short_trips"] = int(stats.get("short_trips", 0) or 0) + 1
            if int(duration_sec) >= 7200:
                stats["long_trips"] = int(stats.get("long_trips", 0) or 0) + 1
            data["home"] = home
            home["titles_unlocked"] = home_engine.evaluate_titles(catalog, data)
            data["home"] = home

        self.save_state(data)
        return data

    # ---------------------------------------------------------------- 明信片

    def postcards(self) -> list[dict[str, Any]]:
        raw = _read_json_safe(self.postcards_path, _default_postcards)
        items = raw.get("items")
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, dict) and item.get("id")]

    def _save_postcards(self, items: list[dict[str, Any]]) -> None:
        _atomic_write_json(self.postcards_path, {"schema": 1, "items": items})

    def add_postcard(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        item = dict(entry)
        items = self.postcards()
        items.insert(0, item)

        kept: list[dict[str, Any]] = []
        non_fav_count = 0
        for card in items:
            if bool(card.get("favorite", False)):
                kept.append(card)
            elif non_fav_count < MAX_NON_FAVORITE_POSTCARDS:
                kept.append(card)
                non_fav_count += 1
        self._save_postcards(kept)
        return item

    def toggle_favorite(self, postcard_id: str) -> bool | None:
        target = str(postcard_id or "")
        items = self.postcards()
        for card in items:
            if str(card.get("id", "")) == target:
                new_val = not bool(card.get("favorite", False))
                card["favorite"] = new_val
                self._save_postcards(items)
                return new_val
        return None

    def delete_postcard(self, postcard_id: str) -> bool:
        target = str(postcard_id or "")
        items = self.postcards()
        filtered = [card for card in items if str(card.get("id", "")) != target]
        if len(filtered) == len(items):
            return False
        self._save_postcards(filtered)
        return True

    # ---------------------------------------------------------------- 自定义封面

    def _safe_cover_path(self, rel_path: str) -> Path | None:
        rel = str(rel_path or "").strip().replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            return None
        covers_root = self.covers_dir.resolve()
        candidate = (self.root / rel).resolve()
        try:
            if not candidate.is_relative_to(covers_root):
                return None
        except AttributeError:
            if covers_root not in candidate.parents:
                return None
        return candidate if candidate.is_file() else None

    def save_custom_cover(self, dest_id: str, source_path: Path | str) -> str:
        key = str(dest_id or "").strip()
        if not _DEST_ID_RE.match(key):
            raise ValueError(f"invalid destination id: {dest_id!r}")
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"cover image not found: {src}")
        suffix = src.suffix.lower()
        if suffix not in ALLOWED_COVER_SUFFIXES:
            raise ValueError(f"unsupported cover format: {suffix}")
        size = src.stat().st_size
        if size <= 0 or size > MAX_COVER_BYTES:
            raise ValueError(f"cover image size out of bounds: {size}")

        self.covers_dir.mkdir(parents=True, exist_ok=True)
        for existing in self.covers_dir.glob(f"{key}.*"):
            if existing.is_file():
                try:
                    existing.unlink()
                except OSError:
                    pass
        dest_file = self.covers_dir / f"{key}{suffix}"
        shutil.copy2(src, dest_file)
        rel = f"covers/{key}{suffix}"
        data = self.state()
        data["custom_covers"][key] = rel
        self.save_state(data)
        return rel

    def clear_custom_cover(self, dest_id: str) -> bool:
        key = str(dest_id or "").strip()
        data = self.state()
        rel = data["custom_covers"].pop(key, None)
        if rel is None:
            return False
        existing = self._safe_cover_path(rel)
        if existing is not None:
            try:
                existing.unlink()
            except OSError:
                pass
        self.save_state(data)
        return True

    def has_custom_cover(self, dest_id: str) -> bool:
        key = str(dest_id or "").strip()
        rel = self.state()["custom_covers"].get(key)
        return bool(rel and self._safe_cover_path(rel) is not None)

    def resolve_cover_path(
        self, dest_id: str, bundled_path: Path | None
    ) -> Path | None:
        key = str(dest_id or "").strip()
        rel = self.state()["custom_covers"].get(key)
        if rel:
            custom = self._safe_cover_path(rel)
            if custom is not None:
                return custom
        if bundled_path is not None and bundled_path.is_file():
            return bundled_path
        return None
