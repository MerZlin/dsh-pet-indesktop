"""只读旅行词库加载器（零 Qt、零网络）。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

RESOURCES_DIR = Path(__file__).resolve().parent.parent / "resources"
DEFAULT_CATALOG_PATH = RESOURCES_DIR / "data" / "travel_catalog.json"
VALID_KINDS: tuple[str, ...] = ("visit", "party", "anecdote", "witness")
FURNITURE_SLOTS: tuple[tuple[str, str], ...] = (
    ("rug_toy", "地毯玩具"),
    ("table_food", "餐桌美食"),
    ("desk_corner", "书桌角"),
    ("bed_nook", "休息软窝"),
    ("wall_frame", "墙面挂画"),
    ("window_sill", "窗台摆件"),
    ("corner_decor", "角落大件"),
)
VALID_FURNITURE_SLOTS: frozenset[str] = frozenset(slot for slot, _ in FURNITURE_SLOTS)


def slot_label(slot: str) -> str:
    for key, label in FURNITURE_SLOTS:
        if key == slot:
            return label
    return slot


@dataclass(frozen=True, slots=True)
class BagItem:
    id: str
    slot_type: str  # "snack" | "charm"
    name: str
    hint: str
    weight_tags: tuple[str, ...] = ()
    price: int = 0
    consumable: bool = False
    free_default: bool = True
    lottery_only: bool = False
    direction_kind: str = ""
    image_rel: str = ""


@dataclass(frozen=True, slots=True)
class Souvenir:
    id: str
    name: str
    note: str


@dataclass(frozen=True, slots=True)
class Destination:
    id: str
    kind: str  # "visit" | "party" | "anecdote" | "witness"
    name: str
    place: str
    tagline: str
    stamp_title: str
    souvenir: Souvenir
    image_rel: str
    tags: tuple[str, ...] = ()
    llm_hint: str = ""
    mid_glimpses: tuple[str, ...] = ()
    offline_letters: tuple[str, ...] = ()
    return_visit_lines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FurnitureItem:
    id: str
    slot: str
    name: str
    description: str
    price: int = 0
    source: str = "shop"  # "starter" | "shop" | "lottery"
    image_rel: str = ""
    anim_keywords: tuple[str, ...] = ()
    pet_bubbles: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VisitorProfile:
    id: str
    name: str
    sprite_rel: str
    favorite_souvenir_ids: tuple[str, ...] = ()
    liked_tags: tuple[str, ...] = ()
    arrive_lines: tuple[str, ...] = ()
    fed_favorite_lines: tuple[str, ...] = ()
    fed_normal_lines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TitleDef:
    id: str
    name: str
    desc: str
    rule: str
    threshold: int = 1
    bonus_key: str = ""
    bonus_hint: str = ""


@dataclass(frozen=True, slots=True)
class TravelCatalog:
    schema: int
    bag_items: tuple[BagItem, ...]
    destinations: tuple[Destination, ...]
    resources_dir: Path
    furniture: tuple[FurnitureItem, ...] = ()
    visitors: tuple[VisitorProfile, ...] = ()
    titles: tuple[TitleDef, ...] = ()

    def destination_by_id(self, dest_id: str) -> Destination | None:
        key = str(dest_id or "").strip()
        return next((item for item in self.destinations if item.id == key), None)

    def bag_item_by_id(self, item_id: str) -> BagItem | None:
        key = str(item_id or "").strip()
        return next((item for item in self.bag_items if item.id == key), None)

    def bag_item_image_path(self, item: BagItem) -> Path | None:
        return resolve_bundled_image(self.resources_dir, item.image_rel)

    def friends(self) -> tuple[Destination, ...]:
        return tuple(item for item in self.destinations if item.kind == "visit")

    def parties(self) -> tuple[Destination, ...]:
        return tuple(item for item in self.destinations if item.kind == "party")

    def anecdotes(self) -> tuple[Destination, ...]:
        return tuple(item for item in self.destinations if item.kind == "anecdote")

    def witnesses(self) -> tuple[Destination, ...]:
        return tuple(item for item in self.destinations if item.kind == "witness")

    def by_kind(self, kind: str) -> tuple[Destination, ...]:
        key = str(kind or "").strip()
        return tuple(item for item in self.destinations if item.kind == key)

    def return_visit_candidates(self) -> tuple[Destination, ...]:
        return tuple(
            item
            for item in self.destinations
            if item.kind in ("visit", "party") and bool(item.return_visit_lines)
        )

    def snacks(self) -> tuple[BagItem, ...]:
        return tuple(item for item in self.bag_items if item.slot_type == "snack")

    def charms(self) -> tuple[BagItem, ...]:
        return tuple(item for item in self.bag_items if item.slot_type == "charm")

    def shop_bag_items(self) -> tuple[BagItem, ...]:
        return tuple(
            item
            for item in self.bag_items
            if item.price > 0 and not item.lottery_only
        )

    def souvenir_by_id(self, souvenir_id: str) -> tuple[Souvenir, Destination] | None:
        key = str(souvenir_id or "").strip()
        for dest in self.destinations:
            if dest.souvenir.id == key:
                return dest.souvenir, dest
        return None

    def furniture_by_id(self, item_id: str) -> FurnitureItem | None:
        key = str(item_id or "").strip()
        return next((item for item in self.furniture if item.id == key), None)

    def furniture_for_slot(self, slot: str) -> tuple[FurnitureItem, ...]:
        key = str(slot or "").strip()
        return tuple(item for item in self.furniture if item.slot == key)

    def starter_furniture_ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.furniture if item.source == "starter")

    def shop_furniture_items(self) -> tuple[FurnitureItem, ...]:
        return tuple(
            item for item in self.furniture if item.source == "shop" and item.price > 0
        )

    def lottery_furniture_items(self) -> tuple[FurnitureItem, ...]:
        return tuple(item for item in self.furniture if item.source == "lottery")

    def visitor_by_id(self, friend_id: str) -> VisitorProfile | None:
        key = str(friend_id or "").strip()
        return next((item for item in self.visitors if item.id == key), None)

    def title_by_id(self, title_id: str) -> TitleDef | None:
        key = str(title_id or "").strip()
        return next((item for item in self.titles if item.id == key), None)


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(item).strip() for item in raw if str(item or "").strip())


def resolve_bundled_image(resources_dir: Path, image_rel: str) -> Path | None:
    rel = str(image_rel or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return None
    root = resources_dir.resolve()
    candidate = (root / rel).resolve()
    try:
        if not candidate.is_relative_to(root):
            return None
    except AttributeError:
        if root not in candidate.parents and candidate != root:
            return None
    return candidate if candidate.is_file() else None


def _parse_catalog(data: dict[str, Any], resources_dir: Path) -> TravelCatalog:
    schema = int(data.get("schema", 1) or 1)
    bag_items: list[BagItem] = []
    for raw in data.get("bag_items", ()):
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("id", "")).strip()
        slot_type = str(raw.get("slot_type", "")).strip()
        name = str(raw.get("name", "")).strip()
        if not item_id or slot_type not in ("snack", "charm") or not name:
            continue
        direction_kind = str(raw.get("direction_kind", "")).strip()
        if direction_kind and direction_kind not in VALID_KINDS:
            direction_kind = ""
        bag_items.append(
            BagItem(
                id=item_id,
                slot_type=slot_type,
                name=name,
                hint=str(raw.get("hint", "")).strip(),
                weight_tags=_str_tuple(raw.get("weight_tags")),
                price=max(0, int(raw.get("price", 0) or 0)),
                consumable=bool(raw.get("consumable", False)),
                free_default=bool(raw.get("free_default", True)),
                lottery_only=bool(raw.get("lottery_only", False)),
                direction_kind=direction_kind,
                image_rel=str(raw.get("image_rel", "")).strip(),
            )
        )

    destinations: list[Destination] = []
    for raw in data.get("destinations", ()):
        if not isinstance(raw, dict):
            continue
        dest_id = str(raw.get("id", "")).strip()
        kind = str(raw.get("kind", "")).strip()
        name = str(raw.get("name", "")).strip()
        souvenir_raw = raw.get("souvenir")
        if (
            not dest_id
            or kind not in VALID_KINDS
            or not name
            or not isinstance(souvenir_raw, dict)
        ):
            continue
        souvenir = Souvenir(
            id=str(souvenir_raw.get("id", f"souvenir_{dest_id}")).strip(),
            name=str(souvenir_raw.get("name", "")).strip(),
            note=str(souvenir_raw.get("note", "")).strip(),
        )
        destinations.append(
            Destination(
                id=dest_id,
                kind=kind,
                name=name,
                place=str(raw.get("place", "")).strip(),
                tagline=str(raw.get("tagline", "")).strip(),
                stamp_title=str(raw.get("stamp_title", name)).strip(),
                souvenir=souvenir,
                image_rel=str(raw.get("image_rel", "")).strip(),
                tags=_str_tuple(raw.get("tags")),
                llm_hint=str(raw.get("llm_hint", "")).strip(),
                mid_glimpses=_str_tuple(raw.get("mid_glimpses")),
                offline_letters=_str_tuple(raw.get("offline_letters")),
                return_visit_lines=_str_tuple(raw.get("return_visit_lines")),
            )
        )

    furniture: list[FurnitureItem] = []
    for raw in data.get("furniture_items", ()):
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("id", "")).strip()
        slot = str(raw.get("slot", "")).strip()
        name = str(raw.get("name", "")).strip()
        source = str(raw.get("source", "shop")).strip()
        if not item_id or slot not in VALID_FURNITURE_SLOTS or not name:
            continue
        if source not in ("starter", "shop", "lottery"):
            source = "shop"
        furniture.append(
            FurnitureItem(
                id=item_id,
                slot=slot,
                name=name,
                description=str(raw.get("description", "")).strip(),
                price=max(0, int(raw.get("price", 0) or 0)),
                source=source,
                image_rel=str(raw.get("image_rel", "")).strip(),
                anim_keywords=_str_tuple(raw.get("anim_keywords")),
                pet_bubbles=_str_tuple(raw.get("pet_bubbles")),
            )
        )

    visitors: list[VisitorProfile] = []
    for raw in data.get("visitors", ()):
        if not isinstance(raw, dict):
            continue
        vid = str(raw.get("id", "")).strip()
        name = str(raw.get("name", "")).strip()
        if not vid or not name:
            continue
        visitors.append(
            VisitorProfile(
                id=vid,
                name=name,
                sprite_rel=str(raw.get("sprite_rel", "")).strip(),
                favorite_souvenir_ids=_str_tuple(raw.get("favorite_souvenir_ids")),
                liked_tags=_str_tuple(raw.get("liked_tags")),
                arrive_lines=_str_tuple(raw.get("arrive_lines")),
                fed_favorite_lines=_str_tuple(raw.get("fed_favorite_lines")),
                fed_normal_lines=_str_tuple(raw.get("fed_normal_lines")),
            )
        )

    titles: list[TitleDef] = []
    for raw in data.get("titles", ()):
        if not isinstance(raw, dict):
            continue
        tid = str(raw.get("id", "")).strip()
        name = str(raw.get("name", "")).strip()
        rule = str(raw.get("rule", "")).strip()
        if not tid or not name or not rule:
            continue
        titles.append(
            TitleDef(
                id=tid,
                name=name,
                desc=str(raw.get("desc", "")).strip(),
                rule=rule,
                threshold=max(1, int(raw.get("threshold", 1) or 1)),
                bonus_key=str(raw.get("bonus_key", "")).strip(),
                bonus_hint=str(raw.get("bonus_hint", "")).strip(),
            )
        )

    return TravelCatalog(
        schema=schema,
        bag_items=tuple(bag_items),
        destinations=tuple(destinations),
        resources_dir=resources_dir,
        furniture=tuple(furniture),
        visitors=tuple(visitors),
        titles=tuple(titles),
    )


@lru_cache(maxsize=4)
def _load_cached(resolved_path: str) -> TravelCatalog:
    path = Path(resolved_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("travel catalog root must be an object")
    resources_dir = path.parent.parent
    return _parse_catalog(raw, resources_dir)


def load_catalog(path: Path | str | None = None) -> TravelCatalog:
    target = Path(path) if path is not None else DEFAULT_CATALOG_PATH
    return _load_cached(str(target.resolve()))
