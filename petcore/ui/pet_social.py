"""多宠靠近互聊与聚众神秘仪式协调器（挂在 ``PetManager.social``）。

- 单宠时 2s 轮询表完全停掉（零稳态开销）；
- 互聊尊重 ``pet_social_enabled``、免打扰、设置窗打开、工作锁与 ``presentation_gate``；
- 互聊只冒气泡不抢单声道 TTS，按语义挑选动画（含捂嘴笑/吃东西/挥手/碎碎念）；
- 神秘仪式按极角无交叉围圈，到齐（或 7s 超时）后全员同步播吃相关动画或锤桌面动画，
  15s 后自然散场，支持中途菜单取消与单只拖走退出。
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, QTimer, Qt

from ..engine.pet_social import (
    CHAT_GAP_PX,
    PetSnapshot,
    RitualSlot,
    find_chat_candidate,
    plan_chat_positions,
    plan_ritual_circle,
)
from ..engine.social_anims import pick_ritual_animations, pick_social_animation
from ..storage.social_scripts import SocialScript, load_all_scripts
from . import presentation_gate

logger = logging.getLogger("petcore.ui.social")

SOCIAL_HOLD_OWNER = "pet_social"
RITUAL_HOLD_OWNER = "pet_ritual"
SOCIAL_GATE_OWNER = "pet.social"

_RITUAL_EAT_BUBBLES: tuple[str, ...] = (
    "干饭祭典开始！",
    "献祭今日份热量！",
    "Token 管饱，开炫！",
    "大口干饭仪式启动！",
    "唔姆唔姆——开动啦！",
    "全员炫饭，能量满格！",
)
_RITUAL_SLAM_BUBBLES: tuple[str, ...] = (
    "咚咚咚！神秘召唤中……",
    "敲桌面呼唤大肥鱼之神！",
    "结阵！咚咚咚！",
    "仪式能量充能中！",
    "咚咚咚——好运降临！",
    "神秘拍桌法阵已启动！",
)


@dataclass
class _ChatSession:
    slot_a: int
    slot_b: int
    script: SocialScript
    phase: str = "approaching"  # approaching | chatting
    pending_arrivals: set[int] = field(default_factory=set)
    facings: dict[int, str] = field(default_factory=dict)
    turn_index: int = 0


@dataclass
class _RitualSession:
    mode: str  # eat | slam
    anchor_slot: int
    participants: set[int] = field(default_factory=set)
    pending_arrivals: set[int] = field(default_factory=set)
    slots: dict[int, RitualSlot] = field(default_factory=dict)
    phase: str = "gathering"  # gathering | performing


class PetSocialCoordinator(QObject):
    def __init__(
        self,
        manager,
        *,
        clock=None,
        rng: random.Random | None = None,
        poll_interval_ms: int = 2000,
        approach_timeout_ms: int = 6000,
        gather_timeout_ms: int = 7000,
        ritual_duration_ms: int = 15000,
        pet_cooldown_seconds: float = 45.0,
        global_cooldown_seconds: float = 25.0,
        trigger_chance: float = 0.45,
    ) -> None:
        super().__init__(manager if isinstance(manager, QObject) else None)
        self.manager = manager
        self._clock = clock if callable(clock) else time.monotonic
        self._rng = rng or random.Random()
        self.approach_timeout_ms = max(500, int(approach_timeout_ms))
        self.gather_timeout_ms = max(500, int(gather_timeout_ms))
        self.ritual_duration_ms = max(1000, int(ritual_duration_ms))
        self.pet_cooldown_seconds = float(pet_cooldown_seconds)
        self.global_cooldown_seconds = float(global_cooldown_seconds)
        self.trigger_chance = max(0.0, min(1.0, float(trigger_chance)))

        self._chat: _ChatSession | None = None
        self._ritual: _RitualSession | None = None
        self._pet_cooldowns: dict[int, float] = {}
        self._global_cooldown_until: float = 0.0
        self._recent_script_ids: list[str] = []

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(max(200, int(poll_interval_ms)))
        self._poll_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._poll_timer.timeout.connect(self._poll_proximity)

        self._chat_timer = QTimer(self)
        self._chat_timer.setSingleShot(True)
        self._chat_timer.timeout.connect(self._on_chat_timer)

        self._ritual_timer = QTimer(self)
        self._ritual_timer.setSingleShot(True)
        self._ritual_timer.timeout.connect(self._on_ritual_timer)

        self._ritual_rotate_timer = QTimer(self)
        self._ritual_rotate_timer.setInterval(5500)
        self._ritual_rotate_timer.timeout.connect(self._rotate_eat_ritual_anims)

        self._stagger_timers: list[QTimer] = []

    # ---------------------------------------------------------------- 状态查询
    @property
    def chat_active(self) -> bool:
        return self._chat is not None

    @property
    def ritual_active(self) -> bool:
        return self._ritual is not None

    def sync_timer(self) -> None:
        should_run = len(self.manager.windows) >= 2
        if should_run and not self._poll_timer.isActive():
            self._poll_timer.start()
        elif not should_run and self._poll_timer.isActive():
            self._poll_timer.stop()

    def pause(self) -> None:
        self._poll_timer.stop()
        self.abort_chat(record_cooldown=False)
        self.stop_ritual(completed=False, silent=True)

    def resume(self) -> None:
        self.sync_timer()

    def shutdown(self) -> None:
        self._poll_timer.stop()
        self.abort_chat(record_cooldown=False)
        self.stop_ritual(completed=False, silent=True)
        self._clear_stagger_timers()

    # ---------------------------------------------------------------- 闸门与快照
    def _quiet_active(self) -> bool:
        quiet = getattr(getattr(self.manager, "host", None), "quiet", None)
        fn = getattr(quiet, "quiet_active", None)
        return bool(callable(fn) and fn())

    def _settings_open(self) -> bool:
        dlg = getattr(getattr(self.manager, "host", None), "settings_dialog", None)
        return bool(dlg is not None and dlg.isVisible())

    def _screen_bounds(self, window) -> tuple[int, int, int, int]:
        bounds = window.probe_bounds()
        if bounds is not None:
            return tuple(int(v) for v in bounds)
        return (0, 0, 1920, 1080)

    def _snapshot(self, window, *, check_eligible: bool = True) -> PetSnapshot:
        eligible = True
        if check_eligible:
            eligible = bool(
                window.isVisible()
                and window.character is not None
                and not window.dragging
                and not window.motion.thrown
                and not window.probe_active
                and not window._drive_active
                and not getattr(window, "pet_state", "")
                and not window._work_lock_active()
                and window.behavior_hold_owner is None
            )
        can_move = not bool(window.config.get("no_move")) and not bool(
            window.config.get("lock_position")
        )
        return PetSnapshot(
            slot=int(window.slot),
            body_rect=window.body_rect(),
            screen_bounds=self._screen_bounds(window),
            can_move=can_move,
            eligible=eligible,
        )

    def _pick_script(self) -> SocialScript | None:
        scripts = load_all_scripts(self.manager.root)
        if not scripts:
            return None
        recent = set(self._recent_script_ids[-20:])
        fresh = [s for s in scripts if s.id not in recent]
        chosen = self._rng.choice(fresh or list(scripts))
        self._recent_script_ids.append(chosen.id)
        if len(self._recent_script_ids) > 40:
            self._recent_script_ids = self._recent_script_ids[-40:]
        return chosen

    def _clear_stagger_timers(self) -> None:
        for timer in self._stagger_timers:
            try:
                timer.stop()
                timer.deleteLater()
            except RuntimeError:
                pass
        self._stagger_timers.clear()

    # ---------------------------------------------------------------- 靠近互聊
    def _poll_proximity(self) -> None:
        if not bool(self.manager.config.get("pet_social_enabled", True)):
            return
        if self._chat is not None or self._ritual is not None:
            return
        if self._quiet_active() or self._settings_open():
            return
        if not presentation_gate.allows(SOCIAL_GATE_OWNER):
            return
        now = float(self._clock())
        if now < self._global_cooldown_until:
            return
        windows = [
            w for w in self.manager.each() if w.isVisible() and w.character is not None
        ]
        if len(windows) < 2:
            return
        snaps = [self._snapshot(w) for w in windows]
        pair = find_chat_candidate(
            snaps, self._pet_cooldowns, now, rng=self._rng
        )
        if pair is None:
            return
        if self._rng.random() > self.trigger_chance:
            return
        self.start_chat_between(pair[0], pair[1])

    def start_chat_between(
        self, slot_a: int, slot_b: int, *, script: SocialScript | None = None
    ) -> bool:
        if self._ritual is not None:
            return False
        wa = self.manager.window_for_slot(int(slot_a))
        wb = self.manager.window_for_slot(int(slot_b))
        if wa is None or wb is None or wa is wb:
            return False
        if not (wa.isVisible() and wb.isVisible()):
            return False
        if wa.character is None or wb.character is None:
            return False
        chosen = script or self._pick_script()
        if chosen is None:
            return False
        self.abort_chat(record_cooldown=False)

        snap_a = self._snapshot(wa, check_eligible=False)
        snap_b = self._snapshot(wb, check_eligible=False)
        plan = plan_chat_positions(snap_a, snap_b, gap_px=CHAT_GAP_PX)

        session = _ChatSession(
            slot_a=int(wa.slot),
            slot_b=int(wb.slot),
            script=chosen,
            phase="approaching",
            facings={int(wa.slot): plan.facing_a, int(wb.slot): plan.facing_b},
        )
        self._chat = session
        wa.set_behavior_hold(SOCIAL_HOLD_OWNER)
        wb.set_behavior_hold(SOCIAL_HOLD_OWNER)

        for win, target, facing, movable in (
            (wa, plan.target_a, plan.facing_a, snap_a.can_move),
            (wb, plan.target_b, plan.facing_b, snap_b.can_move),
        ):
            slot = int(win.slot)
            if not movable:
                win.state.facing = facing
                win.update()
                continue
            session.pending_arrivals.add(slot)
            started = win.walk_to(
                target[0],
                target[1],
                final_facing=facing,
                on_arrived=lambda s=slot: self._on_chat_arrived(s),
                on_cancelled=lambda s=slot: self._on_chat_walk_cancelled(s),
                allow_when_no_move=False,
            )
            if not started:
                session.pending_arrivals.discard(slot)
                win.state.facing = facing
                win.update()

        if not session.pending_arrivals:
            self._enter_chat_turns()
        else:
            self._chat_timer.start(self.approach_timeout_ms)
        return True

    def _on_chat_arrived(self, slot: int) -> None:
        session = self._chat
        if session is None or session.phase != "approaching":
            return
        session.pending_arrivals.discard(int(slot))
        if not session.pending_arrivals:
            self._chat_timer.stop()
            self._enter_chat_turns()

    def _on_chat_walk_cancelled(self, slot: int) -> None:
        session = self._chat
        if session is None or session.phase != "approaching":
            return
        if int(slot) in (session.slot_a, session.slot_b):
            self.abort_chat(record_cooldown=True)

    def _enter_chat_turns(self) -> None:
        session = self._chat
        if session is None:
            return
        self._chat_timer.stop()
        wa = self.manager.window_for_slot(session.slot_a)
        wb = self.manager.window_for_slot(session.slot_b)
        if wa is None or wb is None or not (wa.isVisible() and wb.isVisible()):
            self.abort_chat(record_cooldown=False)
            return
        for win in (wa, wb):
            win._cancel_move_plan()
            win.set_behavior_hold(SOCIAL_HOLD_OWNER)
            facing = session.facings.get(int(win.slot))
            if facing in ("left", "right"):
                win.state.facing = facing
                win.update()
        session.phase = "chatting"
        session.turn_index = 0
        self._play_next_chat_turn()

    def _play_next_chat_turn(self) -> None:
        session = self._chat
        if session is None or session.phase != "chatting":
            return
        if self._quiet_active() or self._settings_open() or not presentation_gate.allows(SOCIAL_GATE_OWNER):
            self.abort_chat(record_cooldown=True)
            return
        wa = self.manager.window_for_slot(session.slot_a)
        wb = self.manager.window_for_slot(session.slot_b)
        if wa is None or wb is None or not (wa.isVisible() and wb.isVisible()):
            self.abort_chat(record_cooldown=False)
            return
        if session.turn_index >= len(session.script.turns):
            self.abort_chat(record_cooldown=True)
            return

        turn = session.script.turns[session.turn_index]
        speaker = wa if turn.speaker == 0 else wb
        listener = wb if turn.speaker == 0 else wa
        is_last = session.turn_index == len(session.script.turns) - 1
        session.turn_index += 1

        speaker.say(turn.text, turn.duration_ms)
        anim = pick_social_animation(
            speaker.catalog, speaker._animation_policy(), turn.anim, rng=self._rng
        )
        if anim is not None:
            speaker.play_animation(anim, loop=False)

        # 尾轮吃东西或捂嘴笑时，让倾听方也顺势给一个契合语义的回应动作，双宠更有互动感。
        if is_last and turn.anim in ("eat", "giggle", "greet"):
            reply_anim = pick_social_animation(
                listener.catalog,
                listener._animation_policy(),
                turn.anim,
                rng=self._rng,
                exclude=(anim,) if anim else (),
            )
            if reply_anim is not None:
                listener.play_animation(reply_anim, loop=False)

        self._chat_timer.start(int(turn.duration_ms) + 280)

    def _on_chat_timer(self) -> None:
        session = self._chat
        if session is None:
            return
        if session.phase == "approaching":
            self._enter_chat_turns()
        elif session.phase == "chatting":
            self._play_next_chat_turn()

    def abort_chat(self, *, record_cooldown: bool = True) -> None:
        session = self._chat
        self._chat_timer.stop()
        if session is None:
            return
        self._chat = None
        now = float(self._clock())
        if record_cooldown:
            self._pet_cooldowns[session.slot_a] = now + self.pet_cooldown_seconds
            self._pet_cooldowns[session.slot_b] = now + self.pet_cooldown_seconds
            self._global_cooldown_until = now + self.global_cooldown_seconds
        for slot in (session.slot_a, session.slot_b):
            win = self.manager.window_for_slot(slot)
            if win is None:
                continue
            if win.behavior_hold_owner == SOCIAL_HOLD_OWNER:
                win.set_behavior_hold(None)
            if win._move_plan is not None and win._move_plan.get("guided"):
                win._move_plan["on_cancelled"] = None
                win._cancel_move_plan()

    # ---------------------------------------------------------------- 聚众神秘仪式
    def start_ritual(self, mode: str = "random", *, anchor_window=None) -> bool:
        chosen_mode = str(mode or "random").strip().lower()
        if chosen_mode not in ("eat", "slam"):
            chosen_mode = self._rng.choice(["eat", "slam"])

        anchor = anchor_window or self.manager.primary
        if anchor is None:
            windows_all = self.manager.each()
            anchor = windows_all[0] if windows_all else None
        if anchor is None:
            return False

        candidates = [
            w
            for w in self.manager.each()
            if w.isVisible()
            and w.character is not None
            and not bool(w.config.get("lock_position"))
            and not w.dragging
            and not w.motion.thrown
        ]
        if len(candidates) < 2:
            anchor.say("至少需要 2 只桌宠才能聚众举行神秘仪式哦～（先「生小肥鱼」吧！）", 4200)
            return False

        self.abort_chat(record_cooldown=False)
        self.stop_ritual(completed=False, silent=True)

        bounds = self._screen_bounds(anchor)
        snaps = [self._snapshot(w, check_eligible=False) for w in candidates]
        ax, ay, aw, ah = anchor.body_rect()
        circle = plan_ritual_circle(
            snaps,
            bounds,
            anchor_center=(ax + aw / 2.0, ay + ah / 2.0),
        )
        if len(circle) < 2:
            return False

        session = _RitualSession(
            mode=chosen_mode,
            anchor_slot=int(anchor.slot),
            participants={int(w.slot) for w in candidates},
            slots=circle,
            phase="gathering",
        )
        self._ritual = session

        if not self._quiet_active():
            label = "全员干饭祭典" if chosen_mode == "eat" else "全员敲桌召唤"
            anchor.say(f"召集大家！围成一圈准备「{label}」……", 2600)

        for win in candidates:
            slot = int(win.slot)
            if win.probe_active:
                win._edge_probe.cancel("ritual", restore=True)
            win.set_behavior_hold(RITUAL_HOLD_OWNER)
            target_slot = circle[slot]
            session.pending_arrivals.add(slot)
            started = win.walk_to(
                target_slot.target_body_x,
                target_slot.target_body_y,
                final_facing=target_slot.final_facing,
                on_arrived=lambda s=slot: self._on_ritual_arrived(s),
                on_cancelled=lambda s=slot: self._on_ritual_walk_cancelled(s),
                allow_when_no_move=True,
            )
            if not started:
                session.pending_arrivals.discard(slot)
                win.state.facing = target_slot.final_facing
                win.update()

        if not session.pending_arrivals:
            self._begin_ritual_performance()
        else:
            self._ritual_timer.start(self.gather_timeout_ms)
        return True

    def _on_ritual_arrived(self, slot: int) -> None:
        session = self._ritual
        if session is None or session.phase != "gathering":
            return
        session.pending_arrivals.discard(int(slot))
        if not session.pending_arrivals:
            self._ritual_timer.stop()
            self._begin_ritual_performance()

    def _on_ritual_walk_cancelled(self, slot: int) -> None:
        session = self._ritual
        if session is None or session.phase != "gathering":
            return
        self._remove_ritual_participant(int(slot))

    def _begin_ritual_performance(self) -> None:
        session = self._ritual
        if session is None:
            return
        self._ritual_timer.stop()
        self._clear_stagger_timers()
        active_windows = [
            w
            for slot in sorted(session.participants)
            if (w := self.manager.window_for_slot(slot)) is not None
            and w.isVisible()
            and w.character is not None
        ]
        if len(active_windows) < 2:
            self.stop_ritual(completed=False, silent=True)
            return

        session.phase = "performing"
        session.pending_arrivals.clear()
        pairs = [(w.catalog, w._animation_policy()) for w in active_windows]
        chosen_anims = pick_ritual_animations(pairs, session.mode, rng=self._rng)
        bubbles = _RITUAL_EAT_BUBBLES if session.mode == "eat" else _RITUAL_SLAM_BUBBLES

        for idx, (win, anim_name) in enumerate(zip(active_windows, chosen_anims)):
            slot = int(win.slot)
            if win._move_plan is not None:
                win._move_plan["on_cancelled"] = None
                win._cancel_move_plan()
            win.set_behavior_hold(RITUAL_HOLD_OWNER)
            rslot = session.slots.get(slot)
            if rslot is not None:
                win.state.facing = rslot.final_facing
                win.update()
            if anim_name is not None:
                win.play_animation(anim_name, loop=True)
            if not self._quiet_active():
                line = bubbles[idx % len(bubbles)]
                delay = idx * 180
                if delay == 0:
                    win.say(line, 3200)
                else:
                    timer = QTimer(self)
                    timer.setSingleShot(True)
                    timer.setInterval(delay)
                    timer.timeout.connect(
                        lambda w=win, text=line: w.say(text, 3200)
                        if self._ritual is session and w.isVisible()
                        else None
                    )
                    timer.start()
                    self._stagger_timers.append(timer)

        if session.mode == "eat":
            self._ritual_rotate_timer.start()
        self._ritual_timer.start(self.ritual_duration_ms)

    def _rotate_eat_ritual_anims(self) -> None:
        session = self._ritual
        if session is None or session.phase != "performing" or session.mode != "eat":
            self._ritual_rotate_timer.stop()
            return
        active_windows = [
            w
            for slot in sorted(session.participants)
            if (w := self.manager.window_for_slot(slot)) is not None
            and w.isVisible()
            and w.character is not None
        ]
        if len(active_windows) < 2:
            self.stop_ritual(completed=False, silent=True)
            return
        pairs = [(w.catalog, w._animation_policy()) for w in active_windows]
        chosen = pick_ritual_animations(pairs, "eat", rng=self._rng)
        for win, anim_name in zip(active_windows, chosen):
            if anim_name is not None:
                win.play_animation(anim_name, loop=True)

    def _on_ritual_timer(self) -> None:
        session = self._ritual
        if session is None:
            return
        if session.phase == "gathering":
            self._begin_ritual_performance()
        else:
            self.stop_ritual(completed=True, silent=False)

    def _remove_ritual_participant(self, slot: int) -> None:
        session = self._ritual
        if session is None or slot not in session.participants:
            return
        session.participants.discard(slot)
        session.pending_arrivals.discard(slot)
        win = self.manager.window_for_slot(slot)
        if win is not None:
            if win.behavior_hold_owner == RITUAL_HOLD_OWNER:
                win.set_behavior_hold(None)
            win.release_loop()
        if len(session.participants) < 2:
            self.stop_ritual(completed=False, silent=True)
        elif session.phase == "gathering" and not session.pending_arrivals:
            self._ritual_timer.stop()
            self._begin_ritual_performance()

    def stop_ritual(self, *, completed: bool = False, silent: bool = False) -> bool:
        session = self._ritual
        self._ritual_timer.stop()
        self._ritual_rotate_timer.stop()
        self._clear_stagger_timers()
        if session is None:
            return False
        self._ritual = None
        for slot in list(session.participants):
            win = self.manager.window_for_slot(slot)
            if win is None:
                continue
            if win._move_plan is not None and win._move_plan.get("guided"):
                win._move_plan["on_cancelled"] = None
                win._cancel_move_plan()
            if win.behavior_hold_owner == RITUAL_HOLD_OWNER:
                win.set_behavior_hold(None)
            win.release_loop()
            if not win.dragging and not win.motion.thrown:
                win._play_idle()
        if completed and not silent and not self._quiet_active():
            anchor = (
                self.manager.window_for_slot(session.anchor_slot)
                or self.manager.primary
            )
            if anchor is not None and anchor.isVisible():
                anchor.say("神秘仪式圆满结束～", 2600)
        return True

    # ---------------------------------------------------------------- 中断事件
    def on_pet_interrupted(self, slot: int, reason: str) -> None:
        s = int(slot)
        if self._chat is not None and s in (self._chat.slot_a, self._chat.slot_b):
            self.abort_chat(record_cooldown=True)
        if self._ritual is not None and s in self._ritual.participants:
            # 仪式中允许点击（如逗趣）不打断，但拖拽/抛掷/隐藏/关闭/工作锁会将该宠移出仪式。
            if reason != "click":
                self._remove_ritual_participant(s)

    def on_pet_removed(self, slot: int) -> None:
        s = int(slot)
        self._pet_cooldowns.pop(s, None)
        self.on_pet_interrupted(s, "closed")
