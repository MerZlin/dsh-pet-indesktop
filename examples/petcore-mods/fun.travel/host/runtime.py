"""旅行肥鱼运行时（零顶层 Qt、零网络库导入；所有定时与展示回宿主线程）。"""

from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from petcore.mods.workers import try_start_worker

try:
    from petcore.contracts.speech import SpeechRequest
except ImportError:
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class SpeechRequest:  # type: ignore[no-redef]
        text: str
        slot: int = 0
        owner: str = ""
        force: bool = False
        priority: int = 0
        duration_ms: int = 4000
        subtitle: str = ""

from . import catalog as catalog_mod
from . import engine
from . import home_engine
from . import llm as llm_mod
from .store import TravelStore

OWNER = "fun.travel"
HIDE_DELAY_MS = 2200
MAINTENANCE_INTERVAL_MS = 60_000
LLM_PREFETCH_LEAD_SEC = 35.0
FRIEND_VISIT_COOLDOWN_SEC = 1800.0
FRIEND_VISIT_CHANCE_PER_TICK = 0.08
log = logging.getLogger(OWNER)


class TravelRuntime:
    def __init__(
        self,
        context: Any,
        *,
        now: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self.context = context
        self.ports = context.ports
        self.now = now
        self.rng = rng or random.Random()
        self.commands = {"open": self.open_panel}

        self._active = False
        self._generation = 0
        self._store: TravelStore | None = None
        self._catalog: catalog_mod.TravelCatalog | None = None
        self._prefs_override: dict[str, Any] | None = None

        self._panels: dict[int, Any] = {}
        self._trip_timers: dict[int, set[str]] = {}
        self._timer_epochs: dict[int, int] = {}
        self._maintenance_timer: str | None = None
        self._hidden_by_travel: set[int] = set()
        self._draft_jobs: dict[int, tuple[threading.Event, threading.Thread | None]] = {}
        self._listeners: set[Callable[[], None]] = set()
        self._last_friend_visit_ts: float = 0.0
        self._last_auto_travel_ts: float = 0.0
        self._unread_postcards: int = 0

    # ---------------------------------------------------------------- 基础访问

    def catalog(self) -> catalog_mod.TravelCatalog:
        if self._catalog is None:
            self._catalog = catalog_mod.load_catalog()
        return self._catalog

    def store(self) -> TravelStore:
        if self._store is None:
            if not self.ports.storage:
                raise ValueError("storage unavailable")
            self._store = TravelStore(self.ports.storage.data_dir(OWNER))
        return self._store

    def data_root(self) -> Path | None:
        storage = getattr(self.ports, "storage", None)
        if storage is None:
            return None
        getter = getattr(storage, "data_root", None)
        return Path(getter()) if callable(getter) else None

    def preferences(self) -> dict[str, Any]:
        if self._prefs_override is not None:
            return dict(self._prefs_override)
        return self.store().preferences()

    def apply_preferences(
        self, prefs: Mapping[str, Any], *, persist: bool = False
    ) -> dict[str, Any]:
        normalized = engine.normalize_preferences(prefs)
        if persist:
            self._prefs_override = None
            normalized = self.store().save_preferences(normalized)
        else:
            self._prefs_override = dict(normalized)
        self._notify_listeners()
        return normalized

    def clear_preferences_override(self) -> None:
        self._prefs_override = None
        self._notify_listeners()

    def pets(self) -> tuple[Any, ...]:
        return self.ports.pets.pets() if self.ports.pets else ()

    def pet(self, slot: int | None) -> Any | None:
        if slot is None:
            if self.ports.pets:
                return self.ports.pets.active() or self.ports.pets.primary()
            return None
        target = int(slot)
        return next((item for item in self.pets() if int(item.slot) == target), None)

    def pet_name(self, slot: int) -> str:
        pet = self.pet(slot)
        if pet is None:
            return "小肥鱼" if slot == 0 else f"桌宠 {slot}"
        return llm_mod._pet_display_name(pet)

    def quiet(self) -> bool:
        return bool(self.ports.quiet and self.ports.quiet.quiet_active())

    def target_presentation(self, slot: int) -> Any | None:
        if not self.ports.presentation:
            return None
        return self.ports.presentation.for_slot(int(slot))

    def unread_postcards(self) -> int:
        return self._unread_postcards

    def mark_postcards_read(self) -> None:
        if self._unread_postcards:
            self._unread_postcards = 0
            self._notify_listeners()

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(callback)
        return lambda: self._listeners.discard(callback)

    def _notify_listeners(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:
                log.debug("travel listener failed", exc_info=True)

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        if self._active:
            return
        self._active = True
        self._generation += 1
        now_ts = float(self.now())
        self._last_friend_visit_ts = now_ts
        self._last_auto_travel_ts = now_ts
        try:
            self.catalog()
            trips = self.store().all_active_trips()
        except Exception as exc:
            log.warning("travel startup load failed: %s", type(exc).__name__)
            return

        for slot, trip in trips.items():
            if engine.is_trip_due(trip, now_ts):
                self._schedule_slot(slot, 500, lambda s=slot: self.complete_trip(s))
            else:
                if bool(trip.get("hide_pet", False)):
                    self._hidden_by_travel.add(slot)
                    pet = self.pet(slot)
                    if pet is not None:
                        try:
                            pet.hide()
                        except Exception:
                            pass
                self._arm_trip_timers(slot, trip, now_ts)

        if self.ports.scheduler:
            self._maintenance_timer = self.ports.scheduler.call_every(
                MAINTENANCE_INTERVAL_MS, self._maintenance_tick
            )

    def stop(self) -> None:
        if not self._active:
            return
        self._active = False
        self._generation += 1
        if self._maintenance_timer and self.ports.scheduler:
            self.ports.scheduler.cancel(self._maintenance_timer)
        self._maintenance_timer = None

        for slot in list(self._trip_timers):
            self._cancel_slot_timers(slot)
        for slot in list(self._draft_jobs):
            self._cancel_draft(slot)
        self._restore_all_hidden_pets()
        for panel in list(self._panels.values()):
            try:
                panel.close()
            except Exception:
                pass
        self._panels.clear()

    def close(self) -> None:
        self.stop()

    def pet_added(self, _window: Any) -> None:
        self._notify_listeners()

    def pet_removed(self, window: Any) -> None:
        slot = getattr(window, "slot", None)
        if slot is not None:
            self._cancel_slot_timers(int(slot))
            self._cancel_draft(int(slot))
            self._hidden_by_travel.discard(int(slot))
        self._notify_listeners()

    def _restore_hidden_pet(self, slot: int) -> None:
        if slot not in self._hidden_by_travel:
            return
        self._hidden_by_travel.discard(slot)
        pet = self.pet(slot)
        if pet is not None:
            try:
                pet.show()
            except Exception:
                log.debug("restore pet visibility failed", exc_info=True)

    def _restore_all_hidden_pets(self) -> None:
        for slot in list(self._hidden_by_travel):
            self._restore_hidden_pet(slot)

    # ---------------------------------------------------------------- 定时器与后台草稿

    def _schedule_slot(
        self, slot: int, delay_ms: int, callback: Callable[[], None]
    ) -> str | None:
        scheduler = self.ports.scheduler
        gen = self._generation
        epoch = self._timer_epochs.get(slot, 0)
        if not scheduler:
            if self._active and self._generation == gen:
                callback()
            return None
        handle_box: list[str] = []

        def _run() -> None:
            if handle_box:
                self._trip_timers.get(slot, set()).discard(handle_box[0])
            if (self._active and self._generation == gen
                    and self._timer_epochs.get(slot, 0) == epoch):
                callback()

        handle = scheduler.call_later(max(0, int(delay_ms)), _run)
        handle_box.append(handle)
        self._trip_timers.setdefault(slot, set()).add(handle)
        return handle

    def _cancel_slot_timers(self, slot: int) -> None:
        slot = int(slot)
        self._timer_epochs[slot] = self._timer_epochs.get(slot, 0) + 1
        handles = self._trip_timers.pop(slot, set())
        scheduler = self.ports.scheduler
        if scheduler:
            for handle in handles:
                try:
                    scheduler.cancel(handle)
                except Exception:
                    pass

    def _cancel_draft(self, slot: int) -> None:
        pair = self._draft_jobs.pop(int(slot), None)
        if pair is not None:
            cancel_event, _thread = pair
            cancel_event.set()

    def _start_draft_worker(self, slot, cancel, target, *, name) -> bool:
        self._draft_jobs[slot] = (cancel, None)
        try:
            thread = try_start_worker(f"{OWNER}:{slot}", target, name=name)
        except RuntimeError:
            thread = None
        current = self._draft_jobs.get(slot)
        if current is not None and current[0] is cancel:
            if thread is None:
                self._draft_jobs.pop(slot, None)
            else:
                self._draft_jobs[slot] = (cancel, thread)
        return thread is not None

    def _arm_trip_timers(
        self, slot: int, trip: Mapping[str, Any], now_ts: float
    ) -> None:
        self._cancel_slot_timers(slot)
        rem_sec = max(0.0, float(trip.get("return_at", now_ts)) - now_ts)
        self._schedule_slot(
            slot, int(round(rem_sec * 1000)), lambda s=slot: self.complete_trip(s)
        )

        duration = float(trip.get("duration_sec", 0.0))
        if (
            duration >= engine.MID_GLIMPSE_MIN_SEC
            and not bool(trip.get("mid_sent", False))
        ):
            mid_at = float(trip.get("departed_at", now_ts)) + duration * engine.MID_GLIMPSE_PROGRESS
            mid_delay = max(0.0, mid_at - now_ts)
            if mid_delay < rem_sec:
                self._schedule_slot(
                    slot,
                    int(round(mid_delay * 1000)),
                    lambda s=slot: self._send_mid_glimpse(s),
                )

        prefs = self.preferences()
        if prefs["use_llm"] and not str(trip.get("draft_text", "")).strip():
            lead = min(LLM_PREFETCH_LEAD_SEC, max(5.0, rem_sec * 0.35))
            prefetch_delay = max(0.0, rem_sec - lead)
            if rem_sec >= 20.0:
                self._schedule_slot(
                    slot,
                    int(round(prefetch_delay * 1000)),
                    lambda s=slot, tid=str(trip.get("trip_id", "")): self._prefetch_llm_draft(s, tid),
                )

    def _prefetch_llm_draft(self, slot: int, trip_id: str) -> None:
        if not self._active or not self.preferences()["use_llm"]:
            return
        if slot in self._draft_jobs:
            return
        trip = self.store().active_trip(slot)
        if not trip or str(trip.get("trip_id", "")) != trip_id:
            return
        if str(trip.get("draft_text", "")).strip():
            return
        dest = self.catalog().destination_by_id(str(trip.get("dest_id", "")))
        pet = self.pet(slot)
        if dest is None or pet is None:
            return
        bag_items = engine.resolve_bag_items(self.catalog(), trip.get("bag_ids") or ())
        cancel = threading.Event()
        gen = self._generation
        root = self.data_root()

        def _worker() -> None:
            text = llm_mod.draft_postcard_text(
                self.ports,
                pet,
                dest,
                bag_items,
                data_root=root,
                cancel=cancel,
            )

            def _apply() -> None:
                current = self._draft_jobs.get(slot)
                if current is None or current[0] is not cancel:
                    return
                self._draft_jobs.pop(slot, None)
                if not self._active or self._generation != gen or cancel.is_set():
                    return
                if not text:
                    return
                live = self.store().active_trip(slot)
                if not live or str(live.get("trip_id", "")) != trip_id:
                    return
                live["draft_text"] = text
                live["draft_source"] = "llm"
                try:
                    self.store().set_active_trip(slot, live)
                except OSError:
                    pass

            if self.ports.scheduler:
                self.ports.scheduler.call_later(0, _apply)
            else:
                _apply()

        self._start_draft_worker(slot, cancel, _worker, name=f"fun-travel-draft-{slot}")

    # ---------------------------------------------------------------- 出发 / 召回 / 结算

    def _play_depart_animation(self, pet: Any) -> None:
        try:
            names = tuple(pet.animations() or ())
        except Exception:
            return
        for keyword in ("挥手", "元气", "散步", "开心"):
            match = next((name for name in names if keyword in name), None)
            if match:
                try:
                    pet.play_animation(match)
                except Exception:
                    pass
                return

    def depart(
        self,
        slot: int | None = None,
        *,
        target_id: str = "",
        bag_ids: Sequence[str] = (),
        duration_minutes: int | None = None,
        hide_pet: bool | None = None,
    ) -> tuple[bool, str]:
        prefs = self.preferences()
        if not prefs["enabled"]:
            return False, "旅行肥鱼当前已停用，请先在设置页启用。"
        pet = self.pet(slot)
        resolved_slot = int(pet.slot) if pet is not None else int(slot or 0)
        if self.store().active_trip(resolved_slot) is not None:
            return False, "这只桌宠正在旅途中，请先等待归来或提前召回。"

        state = self.store().state()
        cat = self.catalog()
        now_ts = float(self.now())
        home = home_engine.normalize_home_state(
            state.get("home"),
            cat,
            legacy_souvenirs=state.get("souvenirs"),
            legacy_stamps=state.get("stamps"),
            now_ts=now_ts,
        )
        for raw_id in bag_ids:
            item = cat.bag_item_by_id(str(raw_id or ""))
            if item is not None and not home_engine.bag_item_available(home, item):
                return False, f"「{item.name}」库存不足，请先前往杂货铺购买或更换行囊。"

        visited_ids = [
            dest_id
            for dest_id, entry in (state.get("stamps") or {}).items()
            if isinstance(entry, Mapping) and int(entry.get("count", 0) or 0) > 0
        ]
        bonus_key = home_engine.equipped_title_bonus(cat, home)
        mystery = not bool(str(target_id or "").strip())
        dest = engine.pick_destination(
            cat,
            bag_ids,
            target_id=target_id,
            recent_ids=state.get("recent_dest_ids") or (),
            visited_ids=visited_ids,
            bonus_key=bonus_key,
            rng=self.rng,
        )
        mins = (
            int(duration_minutes)
            if duration_minutes is not None
            else int(prefs["default_duration_min"])
        )
        should_hide = (
            bool(hide_pet)
            if hide_pet is not None
            else bool(prefs["hide_pet_while_traveling"])
        )
        trip = engine.create_trip(
            resolved_slot,
            dest,
            bag_ids,
            mins,
            now_ts=now_ts,
            hide_pet=should_hide,
            mystery_target=mystery,
        )
        consumed = home_engine.consume_bag_items(home, cat, trip["bag_ids"])
        try:
            self.store().set_active_trip(resolved_slot, trip)
            if consumed:
                self.store().save_home_state(home)
        except OSError as exc:
            log.warning("depart save failed: %s", type(exc).__name__)
            return False, "保存行程失败，请检查数据目录是否可写。"

        if pet is not None:
            self._play_depart_animation(pet)
        bag_items = engine.resolve_bag_items(self.catalog(), trip["bag_ids"])
        bag_label = "、".join(item.name for item in bag_items) if bag_items else "轻装"
        where_hint = "四处逛逛" if mystery else f"去「{dest.name}」看看"
        bye_msg = f"背上{bag_label}出发{where_hint}啦～大约 {mins} 分钟后寄明信片回来！"
        target = self.target_presentation(resolved_slot)
        if target and not self.quiet():
            target.say(bye_msg, duration_ms=4200, force=True, owner=OWNER)

        self._arm_trip_timers(resolved_slot, trip, now_ts)

        if should_hide and pet is not None:
            def _do_hide(s: int = resolved_slot, tid: str = trip["trip_id"]) -> None:
                live = self.store().active_trip(s)
                if not live or str(live.get("trip_id", "")) != tid:
                    return
                live_pet = self.pet(s)
                if live_pet is not None:
                    self._hidden_by_travel.add(s)
                    try:
                        live_pet.hide()
                    except Exception:
                        pass

            self._schedule_slot(resolved_slot, HIDE_DELAY_MS, _do_hide)

        self._notify_listeners()
        return True, bye_msg

    def _send_mid_glimpse(self, slot: int) -> None:
        trip = self.store().active_trip(slot)
        if not trip or bool(trip.get("mid_sent", False)):
            return
        dest = self.catalog().destination_by_id(str(trip.get("dest_id", "")))
        if dest is None:
            return
        trip["mid_sent"] = True
        try:
            self.store().set_active_trip(slot, trip)
        except OSError:
            pass
        if self.quiet():
            return
        glimpse = engine.pick_mid_glimpse(dest, rng=self.rng)
        target = self.target_presentation(slot)
        if target:
            if not target.say(glimpse, duration_ms=5000, force=False, owner=OWNER):
                target.notify("旅途小动态", glimpse, force=False)

    def recall(self, slot: int | None = None) -> tuple[bool, str]:
        pet = self.pet(slot)
        resolved_slot = int(pet.slot) if pet is not None else int(slot or 0)
        trip = self.store().active_trip(resolved_slot)
        if trip is None:
            return False, "当前没有正在进行的行程。"

        prefs = self.preferences()
        has_draft = bool(str(trip.get("draft_text", "")).strip())
        service_id, _ = (
            llm_mod.pick_api_service_id(self.ports, pet)
            if (prefs["use_llm"] and pet is not None)
            else ("", "")
        )
        if not has_draft and service_id and self.ports.scheduler:
            # 异步现写一封再结算（不阻塞 GUI 线程）；失败/超时自动退回离线库
            self._cancel_slot_timers(resolved_slot)
            self._cancel_draft(resolved_slot)
            dest = self.catalog().destination_by_id(str(trip.get("dest_id", "")))
            if dest is None:
                return self.complete_trip(resolved_slot, recalled=True)
            bag_items = engine.resolve_bag_items(self.catalog(), trip.get("bag_ids") or ())
            cancel = threading.Event()
            gen = self._generation
            trip_id = str(trip.get("trip_id", ""))
            root = self.data_root()

            def _worker() -> None:
                text = llm_mod.draft_postcard_text(
                    self.ports,
                    pet,
                    dest,
                    bag_items,
                    data_root=root,
                    cancel=cancel,
                    timeout=18.0,
                )

                def _finish() -> None:
                    current = self._draft_jobs.get(resolved_slot)
                    if current is None or current[0] is not cancel:
                        return
                    self._draft_jobs.pop(resolved_slot, None)
                    if not self._active or self._generation != gen or cancel.is_set():
                        return
                    live = self.store().active_trip(resolved_slot)
                    if not live or str(live.get("trip_id", "")) != trip_id:
                        return
                    if text:
                        live["draft_text"] = text
                        live["draft_source"] = "llm"
                        try:
                            self.store().set_active_trip(resolved_slot, live)
                        except OSError:
                            pass
                    self.complete_trip(resolved_slot, recalled=True)

                self.ports.scheduler.call_later(0, _finish)

            if self._start_draft_worker(resolved_slot, cancel, _worker, name=f"fun-travel-recall-{resolved_slot}"):
                return True, "正在拆开旅途来信，稍候片刻…"
            # Previous request is still running; return via offline content instead
            # of starting another network thread or leaving the trip without timers.
            return self.complete_trip(resolved_slot, recalled=True)

        return self.complete_trip(resolved_slot, recalled=True)

    def cancel_trip(self, slot: int | None = None) -> tuple[bool, str]:
        pet = self.pet(slot)
        resolved_slot = int(pet.slot) if pet is not None else int(slot or 0)
        trip = self.store().active_trip(resolved_slot)
        if trip is None:
            return False, "当前没有可取消的行程。"
        self._cancel_slot_timers(resolved_slot)
        self._cancel_draft(resolved_slot)
        self.store().clear_active_trip(resolved_slot)
        self._restore_hidden_pet(resolved_slot)
        target = self.target_presentation(resolved_slot)
        if target and not self.quiet():
            target.say("好呀，先不远行啦，回家陪你！", duration_ms=3500, force=True, owner=OWNER)
        self._notify_listeners()
        return True, "已取消本次行程。"

    def complete_trip(
        self, slot: int, *, recalled: bool = False
    ) -> tuple[bool, str]:
        resolved_slot = int(slot)
        self._cancel_slot_timers(resolved_slot)
        self._cancel_draft(resolved_slot)
        trip = self.store().active_trip(resolved_slot)
        if trip is None:
            return False, "行程已结束。"

        dest = self.catalog().destination_by_id(str(trip.get("dest_id", "")))
        if dest is None:
            self.store().clear_active_trip(resolved_slot)
            self._restore_hidden_pet(resolved_slot)
            self._notify_listeners()
            return False, "目的地数据已变更，已清理旧行程。"

        self._restore_hidden_pet(resolved_slot)

        draft_text = str(trip.get("draft_text", "") or "").strip()
        if draft_text:
            body = draft_text
            source = str(trip.get("draft_source", "llm") or "llm")
        else:
            recent_bodies = [
                str(card.get("body", ""))
                for card in self.store().postcards()[:12]
                if card.get("target_id") == dest.id
            ]
            body = engine.pick_offline_letter(dest, recent_bodies, rng=self.rng)
            source = "offline"

        now_ts = float(self.now())
        now_dt = datetime.fromtimestamp(now_ts)
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        pet_display = self.pet_name(resolved_slot)
        prev_stamps = self.store().state().get("stamps") or {}
        first_visit = int((prev_stamps.get(dest.id) or {}).get("count", 0) or 0) <= 0
        clovers_earned, tickets_earned = engine.compute_trip_rewards(
            dest,
            trip.get("bag_ids") or (),
            first_visit=first_visit,
            rng=self.rng,
        )

        postcard = {
            "id": uuid.uuid4().hex[:12],
            "slot": resolved_slot,
            "pet_name": pet_display,
            "kind": dest.kind,
            "target_id": dest.id,
            "target_name": dest.name,
            "place": dest.place,
            "stamp_title": dest.stamp_title,
            "body": body,
            "souvenir_id": dest.souvenir.id,
            "souvenir_name": dest.souvenir.name,
            "souvenir_note": dest.souvenir.note,
            "bag_ids": list(trip.get("bag_ids") or []),
            "image_rel": dest.image_rel,
            "created_at": now_iso,
            "favorite": False,
            "source": source,
            "recalled": bool(recalled),
            "clovers_earned": clovers_earned,
            "tickets_earned": tickets_earned,
        }
        self.store().record_trip_completion(
            dest.id,
            dest.souvenir.id,
            now_iso,
            slot=resolved_slot,
            clovers_earned=clovers_earned,
            tickets_earned=tickets_earned,
            duration_sec=int(trip.get("duration_sec", 0) or 0),
            catalog=self.catalog(),
            now_ts=now_ts,
        )
        self.store().add_postcard(postcard)
        self._unread_postcards += 1

        prefs = self.preferences()
        if prefs["write_memory"] and self.ports.memory is not None:
            try:
                self.ports.memory.remember(
                    engine.build_memory_line(dest, pet_display),
                    scope="pet",
                    source=OWNER,
                    kind="travel",
                    pet_slot=resolved_slot,
                )
            except Exception as exc:
                log.debug("travel memory write failed: %s", type(exc).__name__)

        self._deliver_postcard_celebration(resolved_slot, dest, postcard)
        self._notify_listeners()
        return True, f"收到来自「{dest.name}」的明信片！"

    def resolve_resource_image(self, rel_path: str) -> Path | None:
        return catalog_mod.resolve_bundled_image(self.catalog().resources_dir, rel_path)

    def character_frameseq_root(self, slot: int | None = None) -> Path | None:
        resources = getattr(self.ports, "resources", None)
        if resources is None:
            return None
        char_id = "shenshen"
        pet = self.pet(slot)
        if pet is not None and getattr(pet, "config", None) is not None:
            try:
                raw = str(pet.config.get("character", "") or "").strip()
                if raw:
                    char_id = raw
            except Exception:
                pass
        for candidate in (char_id, "shenshen"):
            try:
                path = Path(resources.bundle_path("assets", "characters", candidate, "frameseq"))
                if path.is_dir():
                    return path
            except Exception:
                continue
        return None

    # ---------------------------------------------------------------- 小屋大厅状态与交互

    def home_state(self) -> dict[str, Any]:
        cat = self.catalog()
        now_ts = float(self.now())
        state = self.store().state()
        raw_home = state.get("home")
        home = home_engine.normalize_home_state(
            raw_home,
            cat,
            legacy_souvenirs=state.get("souvenirs"),
            legacy_stamps=state.get("stamps"),
            now_ts=now_ts,
        )
        changed = not isinstance(raw_home, Mapping) or not bool(raw_home.get("initialized"))
        bonus = home_engine.equipped_title_bonus(cat, home)
        if home_engine.sync_clover_patch(home, now_ts, bonus_key=bonus, rng=self.rng) > 0:
            changed = True
        if home_engine.expire_room_visitor(home, now_ts):
            changed = True
        state["home"] = home
        unlocked = home_engine.evaluate_titles(cat, state)
        if unlocked != list(home.get("titles_unlocked") or []):
            home["titles_unlocked"] = unlocked
            changed = True
        if changed:
            try:
                self.store().save_home_state(home)
            except OSError:
                pass
        return home

    def _commit_home(
        self, home: dict[str, Any], *, stamps: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        cat = self.catalog()
        state = self.store().state()
        state["home"] = home
        if stamps is not None:
            state["stamps"] = dict(stamps)
        home["titles_unlocked"] = home_engine.evaluate_titles(cat, state)
        self.store().save_home_state(home, stamps=stamps)
        self._notify_listeners()
        return home

    def harvest_clover(self, slot_idx: int) -> dict[str, Any]:
        home = self.home_state()
        res = home_engine.harvest_clover(home, slot_idx, float(self.now()))
        if res["harvested"] > 0:
            self._commit_home(home)
        return res

    def harvest_all_clovers(self) -> dict[str, Any]:
        home = self.home_state()
        res = home_engine.harvest_all_clovers(home, float(self.now()))
        if res["harvested"] > 0:
            self._commit_home(home)
        return res

    def buy_furniture(self, item_id: str) -> tuple[bool, str]:
        home = self.home_state()
        ok, msg = home_engine.buy_furniture(home, self.catalog(), item_id)
        if ok:
            self._commit_home(home)
        return ok, msg

    def equip_furniture(self, slot: str, item_id: str) -> tuple[bool, str]:
        home = self.home_state()
        ok, msg = home_engine.equip_furniture(home, self.catalog(), slot, item_id)
        if ok:
            self._commit_home(home)
        return ok, msg

    def unequip_furniture(self, slot: str) -> tuple[bool, str]:
        home = self.home_state()
        ok, msg = home_engine.unequip_furniture(home, slot)
        if ok:
            self._commit_home(home)
        return ok, msg

    def set_wall_postcard(self, postcard_id: str) -> tuple[bool, str]:
        home = self.home_state()
        pid = str(postcard_id or "").strip()
        if pid:
            exists = any(str(c.get("id", "")) == pid for c in self.store().postcards())
            if not exists:
                return False, "未找到这张明信片。"
        home["wall_postcard_id"] = pid
        self._commit_home(home)
        return True, "已将这张明信片挂到小屋墙面相框！" if pid else "已恢复自动展示最新明信片。"

    def buy_bag_item(self, item_id: str) -> tuple[bool, str]:
        home = self.home_state()
        ok, msg = home_engine.buy_bag_item(home, self.catalog(), item_id)
        if ok:
            self._commit_home(home)
        return ok, msg

    def spin_lottery(self) -> tuple[bool, str, dict[str, Any] | None]:
        home = self.home_state()
        ok, msg, outcome = home_engine.spin_lottery(home, self.catalog(), rng=self.rng)
        if ok:
            self._commit_home(home)
        return ok, msg, outcome

    def save_table_bento(
        self,
        *,
        enabled: bool,
        snack_id: str,
        charm_id: str,
        duration_min: int,
    ) -> tuple[bool, str]:
        home = self.home_state()
        ok, msg = home_engine.configure_table_bento(
            home,
            self.catalog(),
            enabled=enabled,
            snack_id=snack_id,
            charm_id=charm_id,
            duration_min=duration_min,
            now_ts=float(self.now()),
        )
        if ok:
            self._commit_home(home)
        return ok, msg

    def invite_room_visitor(
        self, friend_id: str | None = None
    ) -> tuple[bool, str, dict[str, Any] | None]:
        home = self.home_state()
        stamps = self.store().state().get("stamps") or {}
        visitor = home_engine.spawn_room_visitor(
            home,
            self.catalog(),
            stamps,
            float(self.now()),
            friend_id=friend_id,
            rng=self.rng,
        )
        if visitor is None:
            return False, "暂时没有可邀请的伙伴。", None
        self._commit_home(home)
        profile = self.catalog().visitor_by_id(visitor["friend_id"])
        name = profile.name if profile is not None else visitor["friend_id"]
        return True, f"{name}来小屋门口的软垫上做客啦！", visitor

    def feed_room_visitor(
        self, souvenir_id: str
    ) -> tuple[bool, str, dict[str, Any] | None]:
        home = self.home_state()
        stamps = dict(self.store().state().get("stamps") or {})
        now_ts = float(self.now())
        now_iso = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
        bonus = home_engine.equipped_title_bonus(self.catalog(), home)
        ok, msg, detail = home_engine.feed_room_visitor(
            home,
            self.catalog(),
            stamps,
            souvenir_id,
            now_ts,
            now_iso,
            bonus_key=bonus,
            rng=self.rng,
        )
        if ok:
            self._commit_home(home, stamps=stamps)
        return ok, msg, detail

    def equip_title(self, title_id: str) -> tuple[bool, str]:
        home = self.home_state()
        ok, msg = home_engine.equip_title(home, self.catalog(), title_id)
        if ok:
            self._commit_home(home)
        return ok, msg

    def resolve_destination_image(self, dest_id: str) -> Path | None:
        dest = self.catalog().destination_by_id(dest_id)
        bundled = (
            catalog_mod.resolve_bundled_image(self.catalog().resources_dir, dest.image_rel)
            if dest is not None
            else None
        )
        return self.store().resolve_cover_path(dest_id, bundled)

    def _deliver_postcard_celebration(
        self,
        slot: int,
        dest: catalog_mod.Destination,
        postcard: Mapping[str, Any],
    ) -> None:
        if self.quiet():
            return
        target = self.target_presentation(slot)
        if target is None:
            return
        short_body = str(postcard.get("body", ""))
        if len(short_body) > 58:
            short_body = short_body[:56].rstrip("，、； ") + "…"
        reward_suffix = ""
        c_gain = int(postcard.get("clovers_earned", 0) or 0)
        t_gain = int(postcard.get("tickets_earned", 0) or 0)
        if c_gain or t_gain:
            parts = []
            if c_gain:
                parts.append(f"+{c_gain}🍀")
            if t_gain:
                parts.append(f"+{t_gain}🎟️")
            reward_suffix = " · " + " ".join(parts)
        caption = f"【旅行明信片 · {dest.name}】{short_body}（带回：{dest.souvenir.name}{reward_suffix}）"
        img_path = self.resolve_destination_image(dest.id)

        shown = False
        if img_path is not None and img_path.is_file():
            try:
                shown = bool(
                    target.show_image(
                        img_path,
                        caption,
                        duration_ms=7000,
                        scale=1.0,
                        force=True,
                        owner=OWNER,
                    )
                )
            except Exception:
                shown = False
        if not shown:
            if not target.say(caption, duration_ms=7000, force=True, owner=OWNER):
                target.notify(
                    f"收到新明信片 · {dest.name}",
                    short_body,
                    force=True,
                    on_click=lambda s=slot: self.open_panel(s, tab=3),
                )

        if self.preferences()["speak_postcard"] and self.ports.speech is not None:
            try:
                self.ports.speech.speak(
                    SpeechRequest(text=str(postcard.get("body", ""))),
                    owner=OWNER,
                    slot=slot,
                    on_error=lambda err: log.info("travel speech failed: %s", err),
                )
            except Exception as exc:
                log.info("travel speech error: %s", type(exc).__name__)

    def replay_postcard_bubble(self, postcard: Mapping[str, Any], slot: int | None = None) -> bool:
        if self.quiet():
            return False
        resolved_slot = int(slot) if slot is not None else int(postcard.get("slot", 0) or 0)
        target = self.target_presentation(resolved_slot)
        if target is None:
            return False
        dest_id = str(postcard.get("target_id", ""))
        title = str(postcard.get("target_name", "旅途"))
        body = str(postcard.get("body", ""))
        caption = f"【{title}】{body[:76]}{'…' if len(body) > 76 else ''}"
        img_path = self.resolve_destination_image(dest_id)
        if img_path is not None and img_path.is_file():
            if target.show_image(img_path, caption, duration_ms=7000, force=True, owner=OWNER):
                return True
        return bool(target.say(caption, duration_ms=7000, force=True, owner=OWNER))

    # ---------------------------------------------------------------- 好友回访与自主出门

    def trigger_friend_visit(
        self,
        friend_id: str | None = None,
        slot: int | None = None,
        *,
        manual: bool = False,
    ) -> bool:
        if not self._active and not manual:
            return False
        if self.quiet():
            return False
        pet = self.pet(slot)
        resolved_slot = int(pet.slot) if pet is not None else int(slot or 0)
        target = self.target_presentation(resolved_slot)
        if target is None:
            return False

        candidates = self.catalog().return_visit_candidates()
        if friend_id:
            chosen = self.catalog().destination_by_id(friend_id)
            if (
                chosen is None
                or chosen.kind not in ("visit", "party")
                or not chosen.return_visit_lines
            ):
                return False
        else:
            stamps = self.store().state().get("stamps") or {}
            visited = [
                f
                for f in candidates
                if int((stamps.get(f.id) or {}).get("count", 0) or 0) > 0
            ]
            if not visited:
                return False
            chosen = self.rng.choice(visited)

        line = engine.pick_return_visit_line(chosen, rng=self.rng)
        img_path = self.resolve_destination_image(chosen.id)
        shown = False
        if img_path is not None and img_path.is_file():
            shown = bool(
                target.show_image(
                    img_path,
                    line,
                    duration_ms=6500,
                    scale=0.95,
                    force=manual,
                    owner=OWNER,
                )
            )
        if not shown:
            shown = bool(
                target.say(line, duration_ms=6500, force=manual, owner=OWNER)
            )
        if shown:
            self._last_friend_visit_ts = float(self.now())
        return shown

    def _maintenance_tick(self) -> None:
        if not self._active:
            return
        prefs = self.preferences()
        if not prefs["enabled"]:
            return
        now_ts = float(self.now())

        # 检查是否存在遗漏到期的行程（如休眠唤醒）
        for slot, trip in list(self.store().all_active_trips().items()):
            if engine.is_trip_due(trip, now_ts):
                self.complete_trip(slot)
            elif engine.should_send_mid_glimpse(trip, now_ts):
                self._send_mid_glimpse(slot)

        # 同步窗台三叶草生长与室内访客过期
        home = self.home_state()

        # 餐桌留粮自主出行（优先级高于旧随机自主出门）
        bento = home.get("table_bento") or {}
        if bool(bento.get("enabled", False)):
            primary = self.pet(0)
            bento_interval = min(
                int(prefs["auto_travel_interval_min"]),
                home_engine.TABLE_BENTO_DEFAULT_MIN,
            )
            if (
                primary is not None
                and self.store().active_trip(int(primary.slot)) is None
                and home_engine.is_table_bento_ready(home, now_ts, bento_interval)
            ):
                bag_ids = [
                    x
                    for x in (
                        str(bento.get("snack_id", "") or ""),
                        str(bento.get("charm_id", "") or ""),
                    )
                    if x
                ]
                ok, _msg = self.depart(
                    int(primary.slot),
                    target_id="",
                    bag_ids=bag_ids,
                    duration_minutes=int(bento.get("duration_min", prefs["default_duration_min"]) or 15),
                )
                if ok:
                    latest_home = self.home_state()
                    latest_home["table_bento"]["enabled"] = False
                    latest_home["table_bento"]["ready_since_ts"] = 0.0
                    self._commit_home(latest_home)
                    self._last_auto_travel_ts = now_ts
                    return

        # 旧版自主偶尔出门（默认关闭）
        if prefs["auto_travel_enabled"]:
            interval_sec = float(prefs["auto_travel_interval_min"]) * 60.0
            if now_ts - self._last_auto_travel_ts >= interval_sec:
                primary = self.pet(0)
                if primary is not None and self.store().active_trip(int(primary.slot)) is None:
                    self._last_auto_travel_ts = now_ts
                    free_snacks = [s for s in self.catalog().snacks() if s.free_default]
                    free_charms = [c for c in self.catalog().charms() if c.free_default]
                    auto_bag = []
                    if free_snacks:
                        auto_bag.append(self.rng.choice(free_snacks).id)
                    if free_charms and self.rng.random() < 0.6:
                        auto_bag.append(self.rng.choice(free_charms).id)
                    self.depart(
                        int(primary.slot),
                        target_id="",
                        bag_ids=auto_bag,
                        duration_minutes=int(prefs["default_duration_min"]),
                    )
                    return

        # 已拜访好友偶尔来小屋门口软垫做客或桌面回访冒泡
        if prefs["friend_visit_enabled"] and not self.quiet():
            if now_ts - self._last_friend_visit_ts >= FRIEND_VISIT_COOLDOWN_SEC:
                if self.rng.random() < FRIEND_VISIT_CHANCE_PER_TICK:
                    if home.get("visitor") is None:
                        self.invite_room_visitor()
                    self.trigger_friend_visit(manual=False)

    # ---------------------------------------------------------------- 手账弹窗

    def open_panel(self, slot: int | None = None, *, tab: int = 0) -> Any:
        pet = self.pet(slot)
        resolved_slot = int(pet.slot) if pet is not None else int(slot or 0)
        panel = self._panels.get(0)
        if panel is not None:
            try:
                panel.select_slot(resolved_slot)
                panel.switch_tab(tab)
                panel.refresh()
                panel.show()
                panel.raise_()
                panel.activateWindow()
                return panel
            except RuntimeError:
                self._panels.pop(0, None)

        from .panel import TravelJournalDialog

        panel = TravelJournalDialog(self, initial_slot=resolved_slot, initial_tab=tab)
        self._panels[0] = panel
        panel.finished.connect(
            lambda _res, p=panel: self._panels.pop(0, None)
            if self._panels.get(0) is p
            else None
        )
        panel.show()
        panel.raise_()
        panel.activateWindow()
        return panel
