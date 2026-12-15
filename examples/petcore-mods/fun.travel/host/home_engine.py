"""小屋大厅纯逻辑引擎：三叶草花圃、杂货铺、福引摇奖、桌边留粮、AI 娘访客招待、称号与屋内行为 AI（零 Qt、零网络）。"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .catalog import BagItem, TravelCatalog, VALID_FURNITURE_SLOTS

MAX_CLOVER_SLOTS = 20
INITIAL_CLOVERS = 60
INITIAL_TICKETS = 5
INITIAL_GROWN_SPROUTS = 12
CLOVER_REGROWTH_SEC = 600.0
FOUR_LEAF_CHANCE = 0.08
CLOVER_NORMAL_REWARD = 3
CLOVER_FOUR_LEAF_BONUS = 5

LOTTERY_TICKET_COST = 5
LOTTERY_GOLD_PITY = 8

VISITOR_STAY_SEC = 2700.0
VISITOR_FED_LINGER_SEC = 300.0
TABLE_BENTO_DEFAULT_MIN = 90

# 经实图 qa_room_layout_grid.png + qa_room_layout_preview.png 标定的小屋归一化坐标 (x, y)
WALL_FRAME_RECT: tuple[float, float, float, float] = (0.51, 0.20, 0.70, 0.39)

# slot_id -> (anchor_x, anchor_y_bottom, height_ratio, z_layer, pet_anchor_x, pet_anchor_y)
ROOM_SLOT_LAYOUT: dict[str, tuple[float, float, float, str, float, float]] = {
    "window_sill": (0.14, 0.46, 0.13, "back", 0.47, 0.63),
    "wall_frame": (0.605, 0.39, 0.19, "wall", 0.60, 0.63),
    "bed_nook": (0.52, 0.60, 0.14, "back", 0.52, 0.64),
    "corner_decor": (0.87, 0.51, 0.19, "back", 0.76, 0.64),
    "table_food": (0.35, 0.63, 0.11, "back", 0.47, 0.67),
    "desk_corner": (0.94, 0.66, 0.115, "back", 0.78, 0.70),
    "rug_toy": (0.68, 0.82, 0.105, "mid", 0.54, 0.81),
}

# 窗下红陶花槽斜向 2 排 × 10 株三叶草点位
CLOVER_PLANTER_POSITIONS: tuple[tuple[float, float], ...] = tuple(
    (
        round(0.068 + (i % 10) / 9.0 * 0.138, 4),
        round(0.558 - (i % 10) / 9.0 * 0.044 + ((i // 10) - 0.5) * 0.018, 4),
    )
    for i in range(MAX_CLOVER_SLOTS)
)

# 左下门口草垫访客坐标 (bottom-center x, bottom y, height_ratio)
VISITOR_ANCHOR: tuple[float, float, float] = (0.21, 0.885, 0.24)

# 肥鱼在小屋中安全可走动区域 [x_min, x_max, y_min, y_max]
WALK_BOUNDS: tuple[float, float, float, float] = (0.46, 0.79, 0.62, 0.89)

PET_CLICK_BUBBLES: tuple[str, ...] = (
    "嘿嘿～在屋里也要摸摸头呀！",
    "主人在看我吗？我今天超乖的！",
    "等下要不要帮我收一下窗台的三叶草？",
    "嘻嘻，戳到痒痒肉啦～",
    "屋里暖烘烘的，随时都能出发去冒险！",
)

PET_IDLE_BUBBLES: tuple[str, ...] = (
    "在小屋里慢慢晃悠最舒服啦～",
    "嗯…下一站去哪位伙伴家串门好呢？",
    "闻闻窗外的微风，今天天气真好！",
    "摇摇尾巴，巡逻一下我的宝藏小屋！",
)

DIRECTION_TICKET_IDS: tuple[str, ...] = (
    "ticket_visit",
    "ticket_party",
    "ticket_anecdote",
    "ticket_witness",
)


def _starter_placed(catalog: TravelCatalog) -> dict[str, str]:
    placed: dict[str, str] = {}
    for item in catalog.furniture:
        if item.source == "starter" and item.slot not in placed:
            placed[item.slot] = item.id
    return placed


def _initial_clover_patch() -> list[dict[str, Any]]:
    patch: list[dict[str, Any]] = []
    for idx in range(MAX_CLOVER_SLOTS):
        grown = idx < INITIAL_GROWN_SPROUTS
        patch.append(
            {
                "slot": idx,
                "grown": grown,
                "four_leaf": idx == 3,  # 初次体验送 1 株显眼金闪闪四叶草
            }
        )
    return patch


def default_home_state(catalog: TravelCatalog, now_ts: float = 0.0) -> dict[str, Any]:
    starters = list(catalog.starter_furniture_ids())
    return {
        "initialized": True,
        "pantry_migrated": True,
        "clovers": INITIAL_CLOVERS,
        "tickets": INITIAL_TICKETS,
        "clover_patch": _initial_clover_patch(),
        "clover_last_ts": float(now_ts),
        "owned_furniture": starters,
        "placed_furniture": _starter_placed(catalog),
        "wall_postcard_id": "",
        "inventory": {},
        "pantry": {},
        "table_bento": {
            "enabled": False,
            "snack_id": "fish_biscuits",
            "charm_id": "clover_bookmark",
            "duration_min": 15,
            "ready_since_ts": 0.0,
        },
        "visitor": None,
        "titles_unlocked": [],
        "equipped_title": "",
        "stats": {
            "total_trips": 0,
            "short_trips": 0,
            "long_trips": 0,
            "lottery_spins": 0,
            "lottery_pity": 0,
            "visitors_hosted": 0,
            "clovers_harvested": 0,
        },
    }


def normalize_home_state(
    raw_home: Mapping[str, Any] | None,
    catalog: TravelCatalog,
    *,
    legacy_souvenirs: Mapping[str, Any] | None = None,
    legacy_stamps: Mapping[str, Any] | None = None,
    now_ts: float = 0.0,
) -> dict[str, Any]:
    """将磁盘旧版 v1.1 或新版 v2.0 状态无损归一化为完整的 home 字典。"""
    is_fresh = not isinstance(raw_home, Mapping) or not bool(raw_home.get("initialized"))
    base = default_home_state(catalog, now_ts=now_ts)
    if is_fresh:
        # 从 v1.1 升级时，一次性把已有纪念品回填进可投喂特产库，并累计旧行程次数
        if isinstance(legacy_souvenirs, Mapping):
            pantry: dict[str, int] = {}
            for sid, entry in legacy_souvenirs.items():
                cnt = int((entry or {}).get("count", 0) or 0) if isinstance(entry, Mapping) else 0
                if cnt > 0 and catalog.souvenir_by_id(str(sid)) is not None:
                    pantry[str(sid)] = cnt
            base["pantry"] = pantry
        if isinstance(legacy_stamps, Mapping):
            total = sum(
                int((entry or {}).get("count", 0) or 0)
                for entry in legacy_stamps.values()
                if isinstance(entry, Mapping)
            )
            base["stats"]["total_trips"] = max(0, total)
        return base

    src = raw_home
    base["clovers"] = max(0, int(src.get("clovers", INITIAL_CLOVERS) or 0))
    base["tickets"] = max(0, int(src.get("tickets", INITIAL_TICKETS) or 0))
    base["clover_last_ts"] = float(src.get("clover_last_ts", now_ts) or now_ts)

    # 三叶草槽位表（固定 20 槽）
    raw_patch = src.get("clover_patch")
    patch_by_slot: dict[int, dict[str, Any]] = {}
    if isinstance(raw_patch, list):
        for entry in raw_patch:
            if not isinstance(entry, Mapping):
                continue
            try:
                slot = int(entry.get("slot", -1))
            except (TypeError, ValueError):
                continue
            if 0 <= slot < MAX_CLOVER_SLOTS:
                grown = bool(entry.get("grown", False))
                patch_by_slot[slot] = {
                    "slot": slot,
                    "grown": grown,
                    "four_leaf": bool(entry.get("four_leaf", False)) and grown,
                }
    if patch_by_slot:
        base["clover_patch"] = [
            patch_by_slot.get(i, {"slot": i, "grown": False, "four_leaf": False})
            for i in range(MAX_CLOVER_SLOTS)
        ]

    # 家具所有权（永远确保 starter 免费拥有）
    valid_furn_ids = {item.id for item in catalog.furniture}
    owned: list[str] = []
    seen_owned: set[str] = set()
    for fid in list(catalog.starter_furniture_ids()) + list(src.get("owned_furniture") or []):
        key = str(fid or "").strip()
        if key in valid_furn_ids and key not in seen_owned:
            seen_owned.add(key)
            owned.append(key)
    base["owned_furniture"] = owned

    # 已摆放家具（允许用户主动收起槽位，仅校验合法性与拥有权）
    raw_placed = src.get("placed_furniture")
    if isinstance(raw_placed, Mapping):
        placed: dict[str, str] = {}
        for slot, fid in raw_placed.items():
            s_key = str(slot or "").strip()
            f_key = str(fid or "").strip()
            item = catalog.furniture_by_id(f_key)
            if (
                s_key in VALID_FURNITURE_SLOTS
                and item is not None
                and item.slot == s_key
                and f_key in seen_owned
            ):
                placed[s_key] = f_key
        base["placed_furniture"] = placed

    base["wall_postcard_id"] = str(src.get("wall_postcard_id", "") or "").strip()

    # 消耗品库存
    raw_inv = src.get("inventory")
    if isinstance(raw_inv, Mapping):
        inv: dict[str, int] = {}
        for item_id, count in raw_inv.items():
            key = str(item_id or "").strip()
            cnt = max(0, int(count or 0))
            if cnt > 0 and catalog.bag_item_by_id(key) is not None:
                inv[key] = cnt
        base["inventory"] = inv

    # 特产投喂库存
    raw_pantry = src.get("pantry")
    if isinstance(raw_pantry, Mapping):
        pantry = {}
        for sid, count in raw_pantry.items():
            key = str(sid or "").strip()
            cnt = max(0, int(count or 0))
            if cnt > 0 and catalog.souvenir_by_id(key) is not None:
                pantry[key] = cnt
        base["pantry"] = pantry
    base["pantry_migrated"] = bool(src.get("pantry_migrated", True))

    # 桌边留粮
    raw_bento = src.get("table_bento")
    if isinstance(raw_bento, Mapping):
        snack_id = str(raw_bento.get("snack_id", "fish_biscuits") or "").strip()
        charm_id = str(raw_bento.get("charm_id", "clover_bookmark") or "").strip()
        if snack_id and catalog.bag_item_by_id(snack_id) is None:
            snack_id = "fish_biscuits"
        if charm_id and catalog.bag_item_by_id(charm_id) is None:
            charm_id = ""
        dur = max(1, min(1440, int(raw_bento.get("duration_min", 15) or 15)))
        base["table_bento"] = {
            "enabled": bool(raw_bento.get("enabled", False)) and bool(snack_id),
            "snack_id": snack_id,
            "charm_id": charm_id,
            "duration_min": dur,
            "ready_since_ts": float(raw_bento.get("ready_since_ts", 0.0) or 0.0),
        }

    # 当前室内访客
    raw_visitor = src.get("visitor")
    if isinstance(raw_visitor, Mapping):
        fid = str(raw_visitor.get("friend_id", "") or "").strip()
        if catalog.visitor_by_id(fid) is not None:
            base["visitor"] = {
                "friend_id": fid,
                "arrived_at": float(raw_visitor.get("arrived_at", now_ts) or now_ts),
                "expires_at": float(raw_visitor.get("expires_at", now_ts) or now_ts),
                "fed": bool(raw_visitor.get("fed", False)),
                "arrive_line": str(raw_visitor.get("arrive_line", "") or "").strip(),
                "reaction_line": str(raw_visitor.get("reaction_line", "") or "").strip(),
                "reward_text": str(raw_visitor.get("reward_text", "") or "").strip(),
            }

    # 称号
    valid_titles = {t.id for t in catalog.titles}
    unlocked = [
        str(tid).strip()
        for tid in (src.get("titles_unlocked") or [])
        if str(tid or "").strip() in valid_titles
    ]
    base["titles_unlocked"] = list(dict.fromkeys(unlocked))
    equipped = str(src.get("equipped_title", "") or "").strip()
    base["equipped_title"] = equipped if equipped in base["titles_unlocked"] else ""

    # 统计
    raw_stats = src.get("stats")
    if isinstance(raw_stats, Mapping):
        for key in list(base["stats"]):
            base["stats"][key] = max(0, int(raw_stats.get(key, base["stats"][key]) or 0))

    return base


# ---------------------------------------------------------------- 三叶草花圃


def count_grown_clovers(home: Mapping[str, Any]) -> tuple[int, int]:
    """返回 (已长成总数, 其中金四叶草数)。"""
    patch = home.get("clover_patch") or []
    total = 0
    four_leaf = 0
    for entry in patch:
        if isinstance(entry, Mapping) and bool(entry.get("grown", False)):
            total += 1
            if bool(entry.get("four_leaf", False)):
                four_leaf += 1
    return total, four_leaf


def sync_clover_patch(
    home: dict[str, Any],
    now_ts: float,
    *,
    bonus_key: str = "",
    rng: random.Random | None = None,
) -> int:
    """按离线/在线时间惰性长出新三叶草，返回本次新长出数量。"""
    now = float(now_ts)
    last_ts = float(home.get("clover_last_ts", 0.0) or 0.0)
    if last_ts <= 0.0 or now < last_ts:
        home["clover_last_ts"] = now
        return 0

    interval = CLOVER_REGROWTH_SEC * (0.85 if bonus_key == "clover_rate" else 1.0)
    elapsed = now - last_ts
    steps = int(elapsed // interval)
    if steps <= 0:
        return 0

    patch = home.get("clover_patch")
    if not isinstance(patch, list) or len(patch) != MAX_CLOVER_SLOTS:
        patch = _initial_clover_patch()
        home["clover_patch"] = patch

    empty_slots = [entry for entry in patch if not bool(entry.get("grown", False))]
    if not empty_slots:
        home["clover_last_ts"] = now
        return 0

    chooser = rng or random
    to_grow = min(steps, len(empty_slots))
    chosen = chooser.sample(empty_slots, k=to_grow)
    for entry in chosen:
        entry["grown"] = True
        entry["four_leaf"] = chooser.random() < FOUR_LEAF_CHANCE

    home["clover_last_ts"] = last_ts + steps * interval
    return to_grow


def harvest_clover(home: dict[str, Any], slot_idx: int, now_ts: float) -> dict[str, Any]:
    """收割单株三叶草，返回收获详情。"""
    patch = home.get("clover_patch")
    if not isinstance(patch, list) or not (0 <= int(slot_idx) < len(patch)):
        return {"harvested": 0, "clovers": 0, "four_leaf": 0}
    entry = patch[int(slot_idx)]
    if not bool(entry.get("grown", False)):
        return {"harvested": 0, "clovers": 0, "four_leaf": 0}

    is_four = bool(entry.get("four_leaf", False))
    was_full = all(bool(item.get("grown", False)) for item in patch)
    entry["grown"] = False
    entry["four_leaf"] = False
    if was_full:
        home["clover_last_ts"] = float(now_ts)

    gain = CLOVER_FOUR_LEAF_BONUS if is_four else CLOVER_NORMAL_REWARD
    home["clovers"] = int(home.get("clovers", 0) or 0) + gain
    stats = home.setdefault("stats", {})
    stats["clovers_harvested"] = int(stats.get("clovers_harvested", 0) or 0) + 1
    if is_four:
        inv = home.setdefault("inventory", {})
        inv["golden_four_leaf"] = int(inv.get("golden_four_leaf", 0) or 0) + 1
    return {"harvested": 1, "clovers": gain, "four_leaf": 1 if is_four else 0}


def harvest_all_clovers(home: dict[str, Any], now_ts: float) -> dict[str, Any]:
    """一键收割窗台全部已成熟三叶草。"""
    patch = home.get("clover_patch")
    if not isinstance(patch, list):
        return {"harvested": 0, "clovers": 0, "four_leaf": 0}
    total_count = 0
    total_clovers = 0
    total_four = 0
    for idx in range(len(patch)):
        res = harvest_clover(home, idx, now_ts)
        total_count += res["harvested"]
        total_clovers += res["clovers"]
        total_four += res["four_leaf"]
    return {
        "harvested": total_count,
        "clovers": total_clovers,
        "four_leaf": total_four,
    }


# ---------------------------------------------------------------- 家具与杂货铺


def bag_item_count(home: Mapping[str, Any], item: BagItem) -> int | None:
    """返回行囊物品剩余数量；None 表示免费无限使用。"""
    if not item.consumable or item.free_default:
        return None
    inv = home.get("inventory")
    if not isinstance(inv, Mapping):
        return 0
    return max(0, int(inv.get(item.id, 0) or 0))


def bag_item_available(home: Mapping[str, Any], item: BagItem) -> bool:
    cnt = bag_item_count(home, item)
    return cnt is None or cnt > 0


def consume_bag_items(
    home: dict[str, Any], catalog: TravelCatalog, bag_ids: Sequence[str]
) -> list[str]:
    """出发时扣减消耗品行囊库存，返回实际消耗的 item_id 列表。"""
    inv = home.setdefault("inventory", {})
    consumed: list[str] = []
    for raw_id in bag_ids:
        item = catalog.bag_item_by_id(str(raw_id or ""))
        if item is None or not item.consumable or item.free_default:
            continue
        cur = max(0, int(inv.get(item.id, 0) or 0))
        if cur > 0:
            if cur == 1:
                inv.pop(item.id, None)
            else:
                inv[item.id] = cur - 1
            consumed.append(item.id)
    return consumed


def buy_furniture(
    home: dict[str, Any], catalog: TravelCatalog, item_id: str
) -> tuple[bool, str]:
    item = catalog.furniture_by_id(item_id)
    if item is None:
        return False, "未找到该家具。"
    owned = list(home.get("owned_furniture") or [])
    if item.id in owned:
        return False, f"已经拥有「{item.name}」啦。"
    if item.source == "lottery":
        return False, f"「{item.name}」是福引摇奖机金球限定家具哦！"
    clovers = int(home.get("clovers", 0) or 0)
    if clovers < item.price:
        return False, f"三叶草不足（需要 {item.price} 🍀，当前 {clovers} 🍀）。"

    home["clovers"] = clovers - item.price
    owned.append(item.id)
    home["owned_furniture"] = owned
    return True, f"已购入「{item.name}」，快去小屋摆出来看看吧！"


def equip_furniture(
    home: dict[str, Any], catalog: TravelCatalog, slot: str, item_id: str
) -> tuple[bool, str]:
    item = catalog.furniture_by_id(item_id)
    if item is None or item.slot != slot:
        return False, "家具与槽位不匹配。"
    owned = set(home.get("owned_furniture") or [])
    if item.id not in owned:
        return False, f"尚未拥有「{item.name}」，可前往杂货铺购买或摇奖获取。"
    placed = dict(home.get("placed_furniture") or {})
    placed[slot] = item.id
    home["placed_furniture"] = placed
    return True, f"已在小屋摆上「{item.name}」！"


def unequip_furniture(home: dict[str, Any], slot: str) -> tuple[bool, str]:
    if slot not in VALID_FURNITURE_SLOTS:
        return False, "无效的家具槽位。"
    placed = dict(home.get("placed_furniture") or {})
    if slot not in placed:
        return False, "该位置本来就空着哦。"
    placed.pop(slot, None)
    home["placed_furniture"] = placed
    return True, "已收起该位置摆件。"


def buy_bag_item(
    home: dict[str, Any], catalog: TravelCatalog, item_id: str
) -> tuple[bool, str]:
    item = catalog.bag_item_by_id(item_id)
    if item is None or item.price <= 0 or item.lottery_only:
        return False, "该物品当前不在杂货铺售卖。"
    clovers = int(home.get("clovers", 0) or 0)
    if clovers < item.price:
        return False, f"三叶草不足（需要 {item.price} 🍀，当前 {clovers} 🍀）。"
    home["clovers"] = clovers - item.price
    inv = home.setdefault("inventory", {})
    inv[item.id] = int(inv.get(item.id, 0) or 0) + 1
    return True, f"已购买「{item.name}」×1（当前库存 ×{inv[item.id]}）。"


# ---------------------------------------------------------------- 福引摇奖机


def spin_lottery(
    home: dict[str, Any],
    catalog: TravelCatalog,
    *,
    rng: random.Random | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """消耗 5 张抽奖券摇福引彩球，8 抽必出金球保底。"""
    tickets = int(home.get("tickets", 0) or 0)
    if tickets < LOTTERY_TICKET_COST:
        return (
            False,
            f"抽奖券不足（每次需要 {LOTTERY_TICKET_COST} 🎟️，当前 {tickets} 🎟️）。",
            None,
        )

    chooser = rng or random
    home["tickets"] = tickets - LOTTERY_TICKET_COST
    stats = home.setdefault("stats", {})
    stats["lottery_spins"] = int(stats.get("lottery_spins", 0) or 0) + 1
    pity = int(stats.get("lottery_pity", 0) or 0) + 1

    if pity >= LOTTERY_GOLD_PITY:
        tier = "gold"
    else:
        roll = chooser.random()
        if roll < 0.13:
            tier = "gold"
        elif roll < 0.35:
            tier = "green"
        elif roll < 0.65:
            tier = "blue"
        else:
            tier = "white"

    inv = home.setdefault("inventory", {})
    owned_furn = list(home.get("owned_furniture") or [])

    if tier == "gold":
        stats["lottery_pity"] = 0
        unowned_gold = [
            item
            for item in catalog.lottery_furniture_items()
            if item.id not in owned_furn
        ]
        if unowned_gold:
            won = chooser.choice(unowned_gold)
            owned_furn.append(won.id)
            home["owned_furniture"] = owned_furn
            outcome = {
                "tier": "gold",
                "ball_label": "金球 · 传说限定",
                "reward_text": f"抽中限定家具「{won.name}」！快去小屋摆出来吧！",
                "item_id": won.id,
                "is_new_furniture": True,
            }
        else:
            inv["golden_four_leaf"] = int(inv.get("golden_four_leaf", 0) or 0) + 2
            home["clovers"] = int(home.get("clovers", 0) or 0) + 80
            outcome = {
                "tier": "gold",
                "ball_label": "金球 · 满图鉴豪礼",
                "reward_text": "金球家具已全收集！获赠「金闪闪四叶草」×2 + 80 🍀！",
                "item_id": "golden_four_leaf",
                "is_new_furniture": False,
            }
    elif tier == "green":
        stats["lottery_pity"] = pity
        inv["golden_four_leaf"] = int(inv.get("golden_four_leaf", 0) or 0) + 1
        home["clovers"] = int(home.get("clovers", 0) or 0) + 15
        outcome = {
            "tier": "green",
            "ball_label": "绿球 · 幸运护符",
            "reward_text": "抽中「金闪闪四叶草」×1 + 15 🍀！",
            "item_id": "golden_four_leaf",
            "is_new_furniture": False,
        }
    elif tier == "blue":
        stats["lottery_pity"] = pity
        ticket_id = chooser.choice(DIRECTION_TICKET_IDS)
        item = catalog.bag_item_by_id(ticket_id)
        item_name = item.name if item is not None else ticket_id
        inv[ticket_id] = int(inv.get(ticket_id, 0) or 0) + 1
        outcome = {
            "tier": "blue",
            "ball_label": "蓝球 · 定向车票",
            "reward_text": f"抽中「{item_name}」×1！",
            "item_id": ticket_id,
            "is_new_furniture": False,
        }
    else:
        stats["lottery_pity"] = pity
        snack_id = chooser.choice(("starry_omurice", "deluxe_crab_bento"))
        snack = catalog.bag_item_by_id(snack_id)
        snack_name = snack.name if snack is not None else snack_id
        inv[snack_id] = int(inv.get(snack_id, 0) or 0) + 1
        home["clovers"] = int(home.get("clovers", 0) or 0) + 20
        outcome = {
            "tier": "white",
            "ball_label": "白球 · 补给礼包",
            "reward_text": f"抽中「{snack_name}」×1 + 20 🍀！",
            "item_id": snack_id,
            "is_new_furniture": False,
        }

    return True, outcome["reward_text"], outcome


# ---------------------------------------------------------------- 桌边留粮（自主出行）


def configure_table_bento(
    home: dict[str, Any],
    catalog: TravelCatalog,
    *,
    enabled: bool,
    snack_id: str,
    charm_id: str,
    duration_min: int,
    now_ts: float,
) -> tuple[bool, str]:
    if not enabled:
        home["table_bento"] = {
            "enabled": False,
            "snack_id": str(snack_id or "fish_biscuits"),
            "charm_id": str(charm_id or ""),
            "duration_min": max(1, min(1440, int(duration_min or 15))),
            "ready_since_ts": 0.0,
        }
        return True, "已清空餐桌留粮，小肥鱼会安心宅家陪你。"

    snack = catalog.bag_item_by_id(snack_id)
    if snack is None or snack.slot_type != "snack":
        return False, "请先选择一份便当零食再摆上餐桌。"
    if not bag_item_available(home, snack):
        return False, f"「{snack.name}」库存不足，请先购买或换其他零食。"

    charm_key = str(charm_id or "").strip()
    if charm_key:
        charm = catalog.bag_item_by_id(charm_key)
        if charm is None or charm.slot_type != "charm":
            return False, "随身护身符无效。"
        if not bag_item_available(home, charm):
            return False, f"「{charm.name}」库存不足。"

    dur = max(1, min(1440, int(duration_min or 15)))
    home["table_bento"] = {
        "enabled": True,
        "snack_id": snack.id,
        "charm_id": charm_key,
        "duration_min": dur,
        "ready_since_ts": float(now_ts),
    }
    charm_note = f" + {catalog.bag_item_by_id(charm_key).name}" if charm_key else ""
    return (
        True,
        f"已在小屋餐桌留好「{snack.name}{charm_note}」，小肥鱼逛够后会自己背着出发！",
    )


def is_table_bento_ready(
    home: Mapping[str, Any], now_ts: float, interval_min: int = TABLE_BENTO_DEFAULT_MIN
) -> bool:
    bento = home.get("table_bento")
    if not isinstance(bento, Mapping) or not bool(bento.get("enabled", False)):
        return False
    if not str(bento.get("snack_id", "") or "").strip():
        return False
    ready_since = float(bento.get("ready_since_ts", 0.0) or 0.0)
    wait_sec = max(60.0, float(interval_min or TABLE_BENTO_DEFAULT_MIN) * 60.0)
    return ready_since > 0.0 and (float(now_ts) - ready_since) >= wait_sec


# ---------------------------------------------------------------- 室内 AI 娘访客招待


def expire_room_visitor(home: dict[str, Any], now_ts: float) -> bool:
    visitor = home.get("visitor")
    if not isinstance(visitor, Mapping):
        return False
    expires_at = float(visitor.get("expires_at", 0.0) or 0.0)
    if expires_at > 0.0 and float(now_ts) >= expires_at:
        home["visitor"] = None
        return True
    return False


def spawn_room_visitor(
    home: dict[str, Any],
    catalog: TravelCatalog,
    stamps: Mapping[str, Any],
    now_ts: float,
    *,
    friend_id: str | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any] | None:
    if not catalog.visitors:
        return None
    chooser = rng or random
    profile = None
    if friend_id:
        profile = catalog.visitor_by_id(friend_id)
    if profile is None:
        visited = [
            v
            for v in catalog.visitors
            if int((stamps.get(v.id) or {}).get("count", 0) or 0) > 0
        ]
        pool = visited if visited else list(catalog.visitors)
        profile = chooser.choice(pool)

    arrive_line = (
        chooser.choice(profile.arrive_lines)
        if profile.arrive_lines
        else f"{profile.name}坐到门口软垫上打招呼啦！"
    )
    visitor = {
        "friend_id": profile.id,
        "arrived_at": float(now_ts),
        "expires_at": float(now_ts) + VISITOR_STAY_SEC,
        "fed": False,
        "arrive_line": arrive_line,
        "reaction_line": "",
        "reward_text": "",
    }
    home["visitor"] = visitor
    return visitor


def feed_room_visitor(
    home: dict[str, Any],
    catalog: TravelCatalog,
    stamps: dict[str, Any],
    souvenir_id: str,
    now_ts: float,
    now_iso: str,
    *,
    bonus_key: str = "",
    rng: random.Random | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    visitor = home.get("visitor")
    if not isinstance(visitor, dict):
        return False, "当前小屋里还没有来访的小伙伴哦。", None
    if bool(visitor.get("fed", False)):
        return False, "刚才已经招待过这位伙伴啦，让她歇会儿吧！", None

    profile = catalog.visitor_by_id(str(visitor.get("friend_id", "")))
    if profile is None:
        home["visitor"] = None
        return False, "访客信息已过期。", None

    pantry = home.setdefault("pantry", {})
    sid = str(souvenir_id or "").strip()
    stock = max(0, int(pantry.get(sid, 0) or 0))
    if stock <= 0:
        return False, "特产柜里没有这份特产了，先出门旅行带回一些吧！", None

    resolved = catalog.souvenir_by_id(sid)
    if resolved is None:
        return False, "未识别的特产。", None
    souvenir, dest = resolved

    if stock == 1:
        pantry.pop(sid, None)
    else:
        pantry[sid] = stock - 1

    chooser = rng or random
    if sid in profile.favorite_souvenir_ids:
        tier = "favorite"
        base_clovers = chooser.randint(24, 32)
        tickets_gain = chooser.choice((1, 2, 2))
        line = (
            chooser.choice(profile.fed_favorite_lines)
            if profile.fed_favorite_lines
            else f"{profile.name}开心极了！"
        )
    elif set(dest.tags) & set(profile.liked_tags):
        tier = "liked"
        base_clovers = chooser.randint(15, 22)
        tickets_gain = 1 if chooser.random() < 0.75 else 0
        line = (
            chooser.choice(profile.fed_normal_lines)
            if profile.fed_normal_lines
            else f"{profile.name}很喜欢这份特产！"
        )
    else:
        tier = "normal"
        base_clovers = chooser.randint(10, 15)
        tickets_gain = 1 if chooser.random() < 0.4 else 0
        line = (
            chooser.choice(profile.fed_normal_lines)
            if profile.fed_normal_lines
            else f"{profile.name}笑着收下了特产。"
        )

    if bonus_key == "visitor_reward":
        base_clovers = int(round(base_clovers * 1.2))

    home["clovers"] = int(home.get("clovers", 0) or 0) + base_clovers
    home["tickets"] = int(home.get("tickets", 0) or 0) + tickets_gain

    # 提升这位 AI 娘的好感度（stamps 计数 +1）
    s_entry = stamps.get(profile.id)
    if not isinstance(s_entry, dict):
        s_entry = {"count": 0, "first_at": now_iso, "last_at": now_iso}
    s_entry["count"] = int(s_entry.get("count", 0) or 0) + 1
    s_entry.setdefault("first_at", now_iso)
    s_entry["last_at"] = now_iso
    stamps[profile.id] = s_entry

    stats = home.setdefault("stats", {})
    stats["visitors_hosted"] = int(stats.get("visitors_hosted", 0) or 0) + 1

    ticket_str = f" + {tickets_gain} 🎟️" if tickets_gain > 0 else ""
    tier_tag = "超喜欢！" if tier == "favorite" else ("很合胃口！" if tier == "liked" else "开心收下")
    reward_text = f"招待了「{souvenir.name}」（{tier_tag}）→ 回礼 +{base_clovers} 🍀{ticket_str}"

    visitor["fed"] = True
    visitor["reaction_line"] = line
    visitor["reward_text"] = reward_text
    visitor["expires_at"] = min(
        float(visitor.get("expires_at", now_ts + VISITOR_FED_LINGER_SEC)),
        float(now_ts) + VISITOR_FED_LINGER_SEC,
    )
    return True, reward_text, {
        "tier": tier,
        "clovers": base_clovers,
        "tickets": tickets_gain,
        "reaction_line": line,
        "reward_text": reward_text,
    }


# ---------------------------------------------------------------- 称号系统


def title_progress(
    catalog: TravelCatalog, state: Mapping[str, Any], rule: str
) -> int:
    stamps = state.get("stamps") if isinstance(state, Mapping) else {}
    stamps_map = stamps if isinstance(stamps, Mapping) else {}
    home = state.get("home") if isinstance(state, Mapping) else {}
    home_map = home if isinstance(home, Mapping) else {}
    stats = home_map.get("stats") if isinstance(home_map, Mapping) else {}
    stats_map = stats if isinstance(stats, Mapping) else {}

    if rule == "total_trips":
        stamp_sum = sum(
            int((e or {}).get("count", 0) or 0)
            for e in stamps_map.values()
            if isinstance(e, Mapping)
        )
        return max(int(stats_map.get("total_trips", 0) or 0), stamp_sum)
    if rule in ("short_trips", "long_trips", "lottery_spins", "visitors_hosted"):
        return int(stats_map.get(rule, 0) or 0)
    if rule == "friends_visited":
        return sum(
            1
            for d in catalog.friends()
            if int((stamps_map.get(d.id) or {}).get("count", 0) or 0) > 0
        )
    if rule == "parties_visited":
        return sum(
            1
            for d in catalog.parties()
            if int((stamps_map.get(d.id) or {}).get("count", 0) or 0) > 0
        )
    if rule == "anecdotes_seen":
        return sum(
            1
            for d in catalog.anecdotes()
            if int((stamps_map.get(d.id) or {}).get("count", 0) or 0) > 0
        )
    if rule == "witness_seen":
        return sum(
            1
            for d in catalog.witnesses()
            if int((stamps_map.get(d.id) or {}).get("count", 0) or 0) > 0
        )
    if rule == "furniture_owned":
        owned = home_map.get("owned_furniture") or []
        return len(set(str(x) for x in owned if str(x or "").strip()))
    return 0


def evaluate_titles(catalog: TravelCatalog, state: Mapping[str, Any]) -> list[str]:
    home = state.get("home") if isinstance(state, Mapping) else {}
    existing = list((home or {}).get("titles_unlocked") or [])
    unlocked = list(dict.fromkeys(str(t) for t in existing if catalog.title_by_id(str(t))))
    for tdef in catalog.titles:
        if tdef.id not in unlocked:
            if title_progress(catalog, state, tdef.rule) >= tdef.threshold:
                unlocked.append(tdef.id)
    return unlocked


def equipped_title_bonus(catalog: TravelCatalog, home: Mapping[str, Any]) -> str:
    tid = str(home.get("equipped_title", "") or "").strip()
    if not tid:
        return ""
    tdef = catalog.title_by_id(tid)
    return tdef.bonus_key if tdef is not None else ""


def equip_title(
    home: dict[str, Any], catalog: TravelCatalog, title_id: str
) -> tuple[bool, str]:
    key = str(title_id or "").strip()
    if not key:
        home["equipped_title"] = ""
        return True, "已取下当前称号。"
    tdef = catalog.title_by_id(key)
    if tdef is None:
        return False, "未找到该称号。"
    unlocked = set(home.get("titles_unlocked") or [])
    if key not in unlocked:
        return False, f"尚未解锁称号「{tdef.name}」。"
    home["equipped_title"] = key
    return True, f"已佩戴称号「{tdef.name}」！"


# ---------------------------------------------------------------- 屋内自主行为状态机


@dataclass
class RoomPetAgent:
    """小屋内小肥鱼的纯逻辑行为机（零 Qt，支持单测驱动）。"""

    x: float = 0.58
    y: float = 0.78
    facing: int = 1  # -1 左, +1 右
    state: str = "idle"  # "away" | "idle" | "walk" | "interact" | "react"
    target_x: float = 0.58
    target_y: float = 0.78
    target_slot: str = ""
    active_item_id: str = ""
    anim_keywords: tuple[str, ...] = ("待机呼吸",)
    anim_category: str = "idle"
    bubble_text: str = ""
    bubble_remaining_s: float = 0.0
    state_remaining_s: float = 2.0
    walk_speed: float = 0.14  # 归一化坐标/秒

    def _clamp_walk(self, x: float, y: float) -> tuple[float, float]:
        x_min, x_max, y_min, y_max = WALK_BOUNDS
        return max(x_min, min(x_max, x)), max(y_min, min(y_max, y))

    def _set_bubble(self, text: str, duration: float = 4.6) -> None:
        self.bubble_text = str(text or "").strip()
        self.bubble_remaining_s = float(duration) if self.bubble_text else 0.0

    def on_pet_clicked(self, rng: random.Random | None = None) -> str:
        if self.state == "away":
            return ""
        chooser = rng or random
        self.state = "react"
        self.target_slot = ""
        self.state_remaining_s = 3.2
        self.anim_category = "click"
        self.anim_keywords = (
            chooser.choice(
                ("开心跃动", "元气挥手", "挠痒咯咯笑", "害羞惊讶")
            ),
        )
        msg = chooser.choice(PET_CLICK_BUBBLES)
        self._set_bubble(msg, 3.8)
        return msg

    def direct_to_slot(
        self,
        slot_id: str,
        placed_furniture: Mapping[str, str],
        catalog: TravelCatalog,
        rng: random.Random | None = None,
    ) -> bool:
        if self.state == "away":
            return False
        item_id = placed_furniture.get(slot_id, "")
        item = catalog.furniture_by_id(item_id) if item_id else None
        layout = ROOM_SLOT_LAYOUT.get(slot_id)
        if item is None or layout is None:
            return False
        tx, ty = self._clamp_walk(layout[4], layout[5])
        self.target_slot = slot_id
        self.active_item_id = item.id
        self.target_x = tx
        self.target_y = ty
        self.state = "walk"
        self.state_remaining_s = 12.0
        self.anim_category = "move"
        chooser = rng or random
        self.anim_keywords = (chooser.choice(("漂浮踏步", "左转奔跑", "螃蟹走路")),)
        if abs(tx - self.x) > 0.01:
            self.facing = 1 if tx >= self.x else -1
        return True

    def _begin_interact(
        self,
        placed_furniture: Mapping[str, str],
        catalog: TravelCatalog,
        rng: random.Random | None = None,
    ) -> None:
        chooser = rng or random
        item_id = placed_furniture.get(self.target_slot, "") or self.active_item_id
        item = catalog.furniture_by_id(item_id) if item_id else None
        if item is None:
            self._enter_idle(chooser)
            return
        self.state = "interact"
        self.active_item_id = item.id
        self.state_remaining_s = chooser.uniform(7.5, 12.5)
        self.anim_category = "random"
        self.anim_keywords = item.anim_keywords or ("待机呼吸",)
        if item.pet_bubbles:
            self._set_bubble(chooser.choice(item.pet_bubbles), 5.2)

    def _enter_idle(self, chooser: Any) -> None:
        self.state = "idle"
        self.target_slot = ""
        self.active_item_id = ""
        self.state_remaining_s = chooser.uniform(3.2, 6.2)
        self.anim_category = "idle"
        self.anim_keywords = (chooser.choice(("待机呼吸", "东张西望")),)
        if chooser.random() < 0.45:
            self._set_bubble(chooser.choice(PET_IDLE_BUBBLES), 4.0)

    def _pick_next_goal(
        self,
        placed_furniture: Mapping[str, str],
        catalog: TravelCatalog,
        rng: random.Random | None = None,
    ) -> None:
        chooser = rng or random
        interactive_slots = [
            slot
            for slot, fid in placed_furniture.items()
            if slot != "wall_frame"
            and slot in ROOM_SLOT_LAYOUT
            and catalog.furniture_by_id(fid) is not None
        ]
        roll = chooser.random()
        if interactive_slots and roll < 0.65:
            slot = chooser.choice(interactive_slots)
            self.direct_to_slot(slot, placed_furniture, catalog, rng=chooser)
            return
        if roll < 0.90:
            x_min, x_max, y_min, y_max = WALK_BOUNDS
            tx = chooser.uniform(x_min, x_max)
            ty = chooser.uniform(y_min, y_max)
            self.target_slot = ""
            self.active_item_id = ""
            self.target_x = tx
            self.target_y = ty
            self.state = "walk"
            self.state_remaining_s = 10.0
            self.anim_category = "move"
            self.anim_keywords = (chooser.choice(("漂浮踏步", "左转奔跑", "螃蟹走路")),)
            if abs(tx - self.x) > 0.01:
                self.facing = 1 if tx >= self.x else -1
            return
        self._enter_idle(chooser)

    def step(
        self,
        dt: float,
        placed_furniture: Mapping[str, str],
        catalog: TravelCatalog,
        *,
        is_traveling: bool = False,
        rng: random.Random | None = None,
    ) -> None:
        delta = max(0.0, min(0.5, float(dt)))
        chooser = rng or random

        if is_traveling:
            self.state = "away"
            self.bubble_text = ""
            self.bubble_remaining_s = 0.0
            return
        if self.state == "away":
            self._enter_idle(chooser)

        if self.bubble_remaining_s > 0.0:
            self.bubble_remaining_s = max(0.0, self.bubble_remaining_s - delta)
            if self.bubble_remaining_s <= 0.0:
                self.bubble_text = ""

        if self.state == "walk":
            dx = self.target_x - self.x
            dy = self.target_y - self.y
            dist = math.hypot(dx, dy)
            step_len = self.walk_speed * delta
            if abs(dx) > 0.005:
                self.facing = 1 if dx >= 0 else -1
            if dist <= max(0.015, step_len):
                self.x, self.y = self._clamp_walk(self.target_x, self.target_y)
                if self.target_slot:
                    self._begin_interact(placed_furniture, catalog, rng=chooser)
                else:
                    self._enter_idle(chooser)
            else:
                self.x, self.y = self._clamp_walk(
                    self.x + dx / dist * step_len,
                    self.y + dy / dist * step_len,
                )
                self.state_remaining_s -= delta
                if self.state_remaining_s <= 0.0:
                    self._enter_idle(chooser)
            return

        self.state_remaining_s -= delta
        if self.state_remaining_s <= 0.0:
            self._pick_next_goal(placed_furniture, catalog, rng=chooser)
