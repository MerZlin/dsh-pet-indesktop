"""旅行青蛙纯逻辑引擎（零 Qt、零网络）。"""

from __future__ import annotations

import random
import re
import uuid
from typing import Any, Mapping, Sequence

from .catalog import BagItem, Destination, TravelCatalog

DEFAULT_PREFERENCES: dict[str, Any] = {
    "enabled": True,
    "hide_pet_while_traveling": False,
    "auto_travel_enabled": False,
    "auto_travel_interval_min": 180,
    "use_llm": True,
    "write_memory": True,
    "friend_visit_enabled": True,
    "speak_postcard": False,
    "default_duration_min": 15,
}

MIN_DURATION_MIN = 1
MAX_DURATION_MIN = 1440
MIN_AUTO_INTERVAL_MIN = 30
MAX_AUTO_INTERVAL_MIN = 720
MID_GLIMPSE_MIN_SEC = 600
MID_GLIMPSE_PROGRESS = 0.45

KIND_META: dict[str, tuple[str, str, str]] = {
    "visit": ("单人串门", "AI 娘串门", "前往串门"),
    "party": ("聚会组合", "多人聚会", "参加聚会"),
    "anecdote": ("圈内趣事", "AI 圈趣事", "前往围观"),
    "witness": ("方舟见证", "方舟见证", "前往旁观见证"),
}


def kind_label(kind: str) -> str:
    return KIND_META.get(str(kind or ""), KIND_META["visit"])[0]


def kind_badge(kind: str) -> str:
    return KIND_META.get(str(kind or ""), KIND_META["visit"])[1]


def kind_verb(kind: str) -> str:
    return KIND_META.get(str(kind or ""), KIND_META["visit"])[2]

_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*|\s*```")


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def normalize_preferences(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    return {
        "enabled": bool(src.get("enabled", DEFAULT_PREFERENCES["enabled"])),
        "hide_pet_while_traveling": bool(
            src.get(
                "hide_pet_while_traveling",
                DEFAULT_PREFERENCES["hide_pet_while_traveling"],
            )
        ),
        "auto_travel_enabled": bool(
            src.get("auto_travel_enabled", DEFAULT_PREFERENCES["auto_travel_enabled"])
        ),
        "auto_travel_interval_min": _clamp_int(
            src.get(
                "auto_travel_interval_min",
                DEFAULT_PREFERENCES["auto_travel_interval_min"],
            ),
            int(DEFAULT_PREFERENCES["auto_travel_interval_min"]),
            MIN_AUTO_INTERVAL_MIN,
            MAX_AUTO_INTERVAL_MIN,
        ),
        "use_llm": bool(src.get("use_llm", DEFAULT_PREFERENCES["use_llm"])),
        "write_memory": bool(
            src.get("write_memory", DEFAULT_PREFERENCES["write_memory"])
        ),
        "friend_visit_enabled": bool(
            src.get("friend_visit_enabled", DEFAULT_PREFERENCES["friend_visit_enabled"])
        ),
        "speak_postcard": bool(
            src.get("speak_postcard", DEFAULT_PREFERENCES["speak_postcard"])
        ),
        "default_duration_min": _clamp_int(
            src.get(
                "default_duration_min",
                DEFAULT_PREFERENCES["default_duration_min"],
            ),
            int(DEFAULT_PREFERENCES["default_duration_min"]),
            MIN_DURATION_MIN,
            MAX_DURATION_MIN,
        ),
    }


def resolve_bag_items(
    catalog: TravelCatalog, bag_ids: Sequence[str]
) -> tuple[BagItem, ...]:
    items: list[BagItem] = []
    seen: set[str] = set()
    for raw_id in bag_ids:
        item = catalog.bag_item_by_id(str(raw_id or ""))
        if item is not None and item.id not in seen:
            seen.add(item.id)
            items.append(item)
    return tuple(items)


def destination_weights(
    catalog: TravelCatalog,
    bag_ids: Sequence[str] = (),
    *,
    recent_ids: Sequence[str] = (),
    visited_ids: Sequence[str] = (),
    bonus_key: str = "",
) -> dict[str, float]:
    bag_items = resolve_bag_items(catalog, bag_ids)
    tag_counts: dict[str, int] = {}
    direction_kinds: set[str] = set()
    for item in bag_items:
        for tag in item.weight_tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        if item.direction_kind:
            direction_kinds.add(item.direction_kind)

    recent_tail = set(str(x) for x in list(recent_ids)[-3:])
    visited_set = set(str(x) for x in visited_ids if str(x or "").strip())
    has_snow_candy = any(item.id == "snow_candy" for item in bag_items)
    has_big_orange = any(item.id == "big_orange" for item in bag_items)
    has_party_platter = any(item.id == "party_platter" for item in bag_items)
    has_melon_seeds = any(item.id == "longjing_melon_seeds" for item in bag_items)
    has_four_leaf = any(item.id == "golden_four_leaf" for item in bag_items)
    has_omurice = any(item.id == "starry_omurice" for item in bag_items)
    has_crab = any(item.id == "deluxe_crab_bento" for item in bag_items)

    weights: dict[str, float] = {}
    for dest in catalog.destinations:
        if direction_kinds and dest.kind not in direction_kinds:
            weights[dest.id] = 0.0
            continue
        weight = 1.0
        dest_tags = set(dest.tags) | {dest.kind, dest.id}
        for tag, count in tag_counts.items():
            if tag in dest_tags:
                weight += 2.2 * count
        if has_snow_candy and dest.kind == "witness":
            weight += 4.0
        if has_big_orange and dest.id in ("doro", "gugugaga", "party_orange_derby"):
            weight += 3.5
        if has_party_platter and dest.kind == "party":
            weight += 4.0
        if has_melon_seeds and dest.kind == "anecdote":
            weight += 4.5
        if has_crab and dest.kind in ("visit", "party"):
            weight += 3.2
        if dest.id not in visited_set:
            if has_four_leaf:
                weight += 6.0
            if has_omurice:
                weight += 3.5
            if bonus_key == "unvisited_boost":
                weight *= 1.15
        if bonus_key == "party_boost" and dest.kind == "party":
            weight *= 1.20
        if dest.id in recent_tail:
            weight *= 0.25
        weights[dest.id] = max(0.05, weight)
    return weights


def pick_destination(
    catalog: TravelCatalog,
    bag_ids: Sequence[str] = (),
    *,
    target_id: str = "",
    recent_ids: Sequence[str] = (),
    visited_ids: Sequence[str] = (),
    bonus_key: str = "",
    rng: random.Random | None = None,
) -> Destination:
    if not catalog.destinations:
        raise ValueError("travel catalog has no destinations")
    explicit = catalog.destination_by_id(target_id)
    if explicit is not None:
        return explicit

    chooser = rng or random
    weights_map = destination_weights(
        catalog,
        bag_ids,
        recent_ids=recent_ids,
        visited_ids=visited_ids,
        bonus_key=bonus_key,
    )
    weights = [weights_map[dest.id] for dest in catalog.destinations]
    if sum(weights) <= 0.0:
        weights = [1.0 for _ in catalog.destinations]
    return chooser.choices(catalog.destinations, weights=weights, k=1)[0]


def compute_trip_rewards(
    dest: Destination,
    bag_ids: Sequence[str] = (),
    *,
    first_visit: bool = False,
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """计算旅途归来带回的三叶草与抽奖券数量。"""
    chooser = rng or random
    bag_set = {str(x) for x in bag_ids}
    clovers = chooser.randint(14, 22)
    tickets = 1
    if dest.kind in ("party", "witness"):
        clovers += 4
    if first_visit:
        clovers += 8
        tickets += 1
    if "golden_four_leaf" in bag_set:
        clovers += 10
        tickets += 1
    if "deluxe_crab_bento" in bag_set:
        clovers += 8
        tickets += 1
    return clovers, tickets


def create_trip(
    slot: int,
    dest: Destination,
    bag_ids: Sequence[str],
    duration_minutes: int,
    *,
    now_ts: float,
    hide_pet: bool,
    mystery_target: bool = False,
) -> dict[str, Any]:
    minutes = _clamp_int(duration_minutes, 15, MIN_DURATION_MIN, MAX_DURATION_MIN)
    duration_sec = minutes * 60
    start_ts = float(now_ts)
    return {
        "trip_id": uuid.uuid4().hex[:12],
        "slot": int(slot),
        "dest_id": dest.id,
        "bag_ids": [str(item) for item in bag_ids if str(item or "").strip()],
        "departed_at": start_ts,
        "return_at": start_ts + duration_sec,
        "duration_sec": duration_sec,
        "hide_pet": bool(hide_pet),
        "mystery_target": bool(mystery_target),
        "mid_sent": False,
        "draft_text": "",
        "draft_source": "",
    }


def trip_remaining_seconds(trip: Mapping[str, Any], now_ts: float) -> int:
    try:
        return_at = float(trip.get("return_at", 0.0))
    except (TypeError, ValueError):
        return 0
    return max(0, int(round(return_at - float(now_ts))))


def trip_progress(trip: Mapping[str, Any], now_ts: float) -> float:
    try:
        departed = float(trip.get("departed_at", 0.0))
        duration = float(trip.get("duration_sec", 0.0))
    except (TypeError, ValueError):
        return 1.0
    if duration <= 0:
        return 1.0
    ratio = (float(now_ts) - departed) / duration
    return max(0.0, min(1.0, ratio))


def is_trip_due(trip: Mapping[str, Any], now_ts: float) -> bool:
    try:
        return_at = float(trip.get("return_at", 0.0))
    except (TypeError, ValueError):
        return True
    return float(now_ts) >= return_at


def should_send_mid_glimpse(trip: Mapping[str, Any], now_ts: float) -> bool:
    if bool(trip.get("mid_sent", False)):
        return False
    try:
        duration = float(trip.get("duration_sec", 0.0))
    except (TypeError, ValueError):
        return False
    if duration < MID_GLIMPSE_MIN_SEC:
        return False
    if is_trip_due(trip, now_ts):
        return False
    return trip_progress(trip, now_ts) >= MID_GLIMPSE_PROGRESS


def format_countdown(seconds: int) -> str:
    rem = max(0, int(seconds))
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def pick_offline_letter(
    dest: Destination,
    recent_texts: Sequence[str] = (),
    *,
    rng: random.Random | None = None,
) -> str:
    pool = dest.offline_letters
    if not pool:
        return f"我去过「{dest.place}」啦，给你寄回一张明信片，记得想我哦。"
    recent_set = {str(text).strip() for text in recent_texts if str(text or "").strip()}
    fresh = [text for text in pool if text.strip() not in recent_set]
    candidates = fresh or list(pool)
    chooser = rng or random
    return chooser.choice(candidates)


def pick_mid_glimpse(dest: Destination, *, rng: random.Random | None = None) -> str:
    if not dest.mid_glimpses:
        return f"正在去「{dest.place}」的路上，风景还不错～"
    chooser = rng or random
    return chooser.choice(dest.mid_glimpses)


def pick_return_visit_line(
    dest: Destination, *, rng: random.Random | None = None
) -> str:
    if not dest.return_visit_lines:
        return f"{dest.name}路过窗口朝你挥了挥手！"
    chooser = rng or random
    return chooser.choice(dest.return_visit_lines)


def build_llm_messages(
    dest: Destination,
    bag_items: Sequence[BagItem],
    *,
    pet_name: str,
    persona_prompt: str = "",
) -> list[dict[str, str]]:
    pet = str(pet_name or "小肥鱼").strip() or "小肥鱼"
    bag_names = "、".join(item.name for item in bag_items) if bag_items else "空手溜达"
    persona = str(persona_prompt or "").strip()

    if dest.kind == "witness":
        role_rule = (
            "这次旅程是一段《明日方舟》感人名场面的旁观见证。"
            "你只是安静温柔的旁观见证者，绝不介入剧情对话、不改变原著结局、不打破沉浸感；"
            "请用细腻克制、带着温度的第一人称小桌宠口吻，记录你静静看到的画面与此刻的心情。"
        )
    elif dest.kind == "anecdote":
        role_rule = (
            "这次旅程是一场轻松幽默的 AI 圈大佬与极客趣事旁观见闻。"
            "你只是蹲在角落嗑瓜子吃瓜的小旁观者，绝不恶意攻击，只用俏皮善意、玩梗自然、带点反差萌的"
            "第一人称小桌宠口吻，把亲眼看到的搞笑小趣事和段子分享给主人。"
        )
    elif dest.kind == "party":
        role_rule = (
            "这次旅程是和多位 AI 娘或梗伙伴（如两只小肥鱼、咕咕嘎嘎小企鹅、Doro 等）一起的热闹聚会。"
            "请用欢快鲜活的第一人称口吻，自然写出至少 2 到 3 位同场伙伴的标志性外貌、性格反差与互相接梗的有趣互动。"
        )
    else:
        role_rule = (
            "这次旅程是轻松可爱的旅行青蛙式串门。"
            "请用温暖活泼的第一人称口吻，自然融入对方标志性的外貌或梗点与一起相处的有趣小片段。"
        )

    system_lines = [
        f"你是桌面宠物「{pet}」，正在旅途中给主人寄回一张明信片。",
        role_rule,
        "输出硬性要求：只输出一段 85 到 150 字的中文明信片正文；不要标题、不要落款日期、不要 Markdown、不要引号包裹。",
    ]
    if persona:
        system_lines.append(f"你的说话人设参考（保持自然口癖即可，不必逐字复述）：\n{persona[:600]}")

    user_lines = [
        f"目的地：{dest.name}（{dest.place}）",
        f"场景与人物要点：{dest.llm_hint or dest.tagline}",
        f"本次携带行囊：{bag_names}",
        f"带回伴手礼：{dest.souvenir.name}（{dest.souvenir.note}）",
        "请写一张寄给主人的旅行明信片正文：",
    ]
    return [
        {"role": "system", "content": "\n".join(system_lines)},
        {"role": "user", "content": "\n".join(user_lines)},
    ]


def sanitize_llm_letter(raw: str) -> str | None:
    if not raw:
        return None
    text = _FENCE_RE.sub("", str(raw)).strip()
    text = re.sub(r"\s*\n+\s*", " ", text).strip()
    if len(text) >= 2 and text[0] in ("「", "『", '"', "“") and text[-1] in ("」", "』", '"', "”"):
        text = text[1:-1].strip()
    if len(text) < 12:
        return None
    if len(text) > 260:
        text = text[:257].rstrip("，、； ") + "…"
    return text


def affinity_tier(visits: int) -> tuple[str, int]:
    count = max(0, int(visits or 0))
    if count <= 0:
        return "未拜访", 0
    if count <= 2:
        return "初识", 1
    if count <= 5:
        return "常客", 2
    return "挚友", 3


def collection_summary(
    catalog: TravelCatalog, state: Mapping[str, Any]
) -> dict[str, int]:
    stamps = state.get("stamps") if isinstance(state, Mapping) else {}
    souvenirs = state.get("souvenirs") if isinstance(state, Mapping) else {}
    stamps_map = stamps if isinstance(stamps, Mapping) else {}
    souvenirs_map = souvenirs if isinstance(souvenirs, Mapping) else {}

    friends = catalog.friends()
    parties = catalog.parties()
    anecdotes = catalog.anecdotes()
    witnesses = catalog.witnesses()
    friends_visited = sum(
        1
        for dest in friends
        if int((stamps_map.get(dest.id) or {}).get("count", 0) or 0) > 0
    )
    parties_visited = sum(
        1
        for dest in parties
        if int((stamps_map.get(dest.id) or {}).get("count", 0) or 0) > 0
    )
    anecdotes_seen = sum(
        1
        for dest in anecdotes
        if int((stamps_map.get(dest.id) or {}).get("count", 0) or 0) > 0
    )
    witness_seen = sum(
        1
        for dest in witnesses
        if int((stamps_map.get(dest.id) or {}).get("count", 0) or 0) > 0
    )
    souvenirs_owned = sum(
        1
        for dest in catalog.destinations
        if int((souvenirs_map.get(dest.souvenir.id) or {}).get("count", 0) or 0) > 0
    )
    all_visited = friends_visited + parties_visited + anecdotes_seen + witness_seen
    all_total = len(friends) + len(parties) + len(anecdotes) + len(witnesses)
    home = state.get("home") if isinstance(state, Mapping) else {}
    home_map = home if isinstance(home, Mapping) else {}
    titles_unlocked = len(set(str(x) for x in (home_map.get("titles_unlocked") or []) if x))
    furniture_owned = len(set(str(x) for x in (home_map.get("owned_furniture") or []) if x))
    return {
        "friends_visited": friends_visited,
        "friends_total": len(friends),
        "parties_visited": parties_visited,
        "parties_total": len(parties),
        "anecdotes_seen": anecdotes_seen,
        "anecdotes_total": len(anecdotes),
        "witness_seen": witness_seen,
        "witness_total": len(witnesses),
        "all_visited": all_visited,
        "all_total": all_total,
        "souvenirs_owned": souvenirs_owned,
        "souvenirs_total": len(catalog.destinations),
        "titles_unlocked": titles_unlocked,
        "titles_total": len(catalog.titles),
        "furniture_owned": furniture_owned,
        "furniture_total": len(catalog.furniture),
    }


def build_memory_line(dest: Destination, pet_name: str = "") -> str:
    who = f"「{pet_name}」" if pet_name else ""
    if dest.kind == "witness":
        return (
            f"旅行见闻：{who}作为安静的旁观者去过「{dest.place}」，"
            f"见证了「{dest.name}」，带回了「{dest.souvenir.name}」。"
        )
    if dest.kind == "anecdote":
        return (
            f"旅行趣闻：{who}在「{dest.place}」吃瓜围观了「{dest.name}」，"
            f"带回了「{dest.souvenir.name}」。"
        )
    if dest.kind == "party":
        return (
            f"旅行聚会：{who}参加了「{dest.name}」（{dest.place}），"
            f"和小伙伴们玩得很开心，带回了「{dest.souvenir.name}」。"
        )
    return (
        f"旅行串门：{who}出门拜访了「{dest.name}」（{dest.place}），"
        f"带回了伴手礼「{dest.souvenir.name}」。"
    )
