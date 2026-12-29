"""多宠靠近互聊、聚众神秘仪式、偶尔追鼠标与速度分级碰撞互动协调器（挂在 ``PetManager.social``）。

- 靠近互聊在单宠时 2s 轮询表完全停掉（零稳态开销）；
- 偶尔追鼠标由独立低频单次排程驱动，追逐期间 260ms 温和引导空闲桌宠朝光标靠拢，
  多宠在光标左右略微错开，自然汇聚相撞并触发抢鼠标斗嘴；
- 碰撞互动按真实冲量 ``PairImpulse.j`` 线性分级：轻碰偏向温柔贴贴，猛撞偏向炸毛斗嘴，
  追鼠标期间相撞走专属抢鼠标斗嘴概率与词库；
- 全部表现尊重 ``pet_social_enabled``、免打扰、设置窗打开、工作锁与 ``presentation_gate``；
- 神秘仪式按极角无交叉围圈，到齐（或 7s 超时）后全员同步播吃相关动画或锤桌面动画，
  15s 后自然散场，支持中途菜单取消与单只拖走退出。
"""

from __future__ import annotations

import logging
import math
import random
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication

from ..engine.pet_social import (
    CHAT_GAP_PX,
    COLLISION_BICKER_CHASE_PROB,
    COLLISION_BICKER_HIGH_PROB,
    COLLISION_BICKER_LOW_PROB,
    COLLISION_REPLY_DELAY_MS,
    COLLISION_SOCIAL_COOLDOWN_S,
    CURSOR_CHASE_ARRIVE_TOL_PX,
    CURSOR_CHASE_DURATION_MAX_S,
    CURSOR_CHASE_DURATION_MIN_S,
    CURSOR_CHASE_TICK_MS,
    CollisionSocialReaction,
    PetSnapshot,
    RitualSlot,
    find_chat_candidate,
    pick_collision_reaction,
    plan_chat_positions,
    plan_cursor_chase,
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
        cursor_pos_provider=None,
        poll_interval_ms: int = 2000,
        approach_timeout_ms: int = 6000,
        gather_timeout_ms: int = 7000,
        ritual_duration_ms: int = 15000,
        pet_cooldown_seconds: float = 45.0,
        global_cooldown_seconds: float = 25.0,
        trigger_chance: float = 0.45,
        collision_cooldown_seconds: float = COLLISION_SOCIAL_COOLDOWN_S,
        collision_reply_delay_ms: int = COLLISION_REPLY_DELAY_MS,
        chase_tick_ms: int = CURSOR_CHASE_TICK_MS,
        chase_duration_range: tuple[float, float] = (
            CURSOR_CHASE_DURATION_MIN_S,
            CURSOR_CHASE_DURATION_MAX_S,
        ),
    ) -> None:
        super().__init__(manager if isinstance(manager, QObject) else None)
        self.manager = manager
        self._clock = clock if callable(clock) else time.monotonic
        self._rng = rng or random.Random()
        self._cursor_pos_provider = cursor_pos_provider
        self.approach_timeout_ms = max(500, int(approach_timeout_ms))
        self.gather_timeout_ms = max(500, int(gather_timeout_ms))
        self.ritual_duration_ms = max(1000, int(ritual_duration_ms))
        self.pet_cooldown_seconds = float(pet_cooldown_seconds)
        self.global_cooldown_seconds = float(global_cooldown_seconds)
        self.trigger_chance = max(0.0, min(1.0, float(trigger_chance)))
        self.collision_cooldown_seconds = max(0.0, float(collision_cooldown_seconds))
        self.collision_reply_delay_ms = max(0, int(collision_reply_delay_ms))
        lo_dur, hi_dur = float(chase_duration_range[0]), float(chase_duration_range[1])
        self._chase_duration_range = (min(lo_dur, hi_dur), max(lo_dur, hi_dur))

        self._chat: _ChatSession | None = None
        self._ritual: _RitualSession | None = None
        self._pet_cooldowns: dict[int, float] = {}
        self._global_cooldown_until: float = 0.0
        self._recent_script_ids: list[str] = []
        self._collision_pair_cooldowns: dict[tuple[int, int], float] = {}
        self._recent_collision_lines: list[str] = []
        self._chase_active: bool = False
        self._chase_until: float = 0.0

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

        self._chase_schedule_timer = QTimer(self)
        self._chase_schedule_timer.setSingleShot(True)
        self._chase_schedule_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._chase_schedule_timer.timeout.connect(self._on_chase_schedule_timeout)

        self._chase_tick_timer = QTimer(self)
        self._chase_tick_timer.setInterval(max(60, int(chase_tick_ms)))
        self._chase_tick_timer.timeout.connect(self._on_chase_tick)

        self._stagger_timers: list[QTimer] = []

    # ---------------------------------------------------------------- 状态查询
    @property
    def chat_active(self) -> bool:
        return self._chat is not None

    @property
    def ritual_active(self) -> bool:
        return self._ritual is not None

    @property
    def cursor_chase_active(self) -> bool:
        return self._chase_active

    def _cursor_chase_enabled(self) -> bool:
        return bool(self.manager.config.get("cursor_chase_enabled", True))

    def _cursor_chase_intervals(self) -> tuple[float, float]:
        try:
            lo = float(self.manager.config.get("cursor_chase_min_interval", 25.0))
        except (TypeError, ValueError):
            lo = 25.0
        try:
            hi = float(self.manager.config.get("cursor_chase_max_interval", 45.0))
        except (TypeError, ValueError):
            hi = 45.0
        lo = max(5.0, min(600.0, lo))
        hi = max(5.0, min(600.0, hi))
        return (min(lo, hi), max(lo, hi))

    def _collision_probs(self) -> tuple[float, float, float]:
        def _read_pct(key: str, default: float) -> float:
            raw = self.manager.config.get(key)
            if raw is None:
                return default
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return default
            if not math.isfinite(val):
                return default
            return max(0.0, min(1.0, val / 100.0))

        return (
            _read_pct("collision_low_bicker_prob", COLLISION_BICKER_LOW_PROB),
            _read_pct("collision_high_bicker_prob", COLLISION_BICKER_HIGH_PROB),
            _read_pct("collision_chase_bicker_prob", COLLISION_BICKER_CHASE_PROB),
        )

    def sync_timer(self) -> None:
        count = len(self.manager.windows)
        should_poll = count >= 2
        if should_poll and not self._poll_timer.isActive():
            self._poll_timer.start()
        elif not should_poll and self._poll_timer.isActive():
            self._poll_timer.stop()

        if count >= 1 and self._cursor_chase_enabled():
            if not self._chase_active and not self._chase_schedule_timer.isActive():
                self._schedule_next_cursor_chase()
        else:
            self.stop_cursor_chase(reschedule=False)

    def on_config_changed(self) -> None:
        """热更新追鼠标开关与间隔；关闭时立即温和收尾，开启时重新排程。"""
        if not self._cursor_chase_enabled() or not self.manager.windows:
            self.stop_cursor_chase(reschedule=False)
            return
        if not self._chase_active:
            self._schedule_next_cursor_chase()

    def pause(self) -> None:
        self._poll_timer.stop()
        self.stop_cursor_chase(reschedule=False)
        self.abort_chat(record_cooldown=False)
        self.stop_ritual(completed=False, silent=True)

    def resume(self) -> None:
        self.sync_timer()

    def shutdown(self) -> None:
        self._poll_timer.stop()
        self.stop_cursor_chase(reschedule=False)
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

    # ---------------------------------------------------------------- 偶尔追逐鼠标
    def _current_cursor_xy(self) -> tuple[float, float] | None:
        if callable(self._cursor_pos_provider):
            pos = self._cursor_pos_provider()
            if pos is None:
                return None
            return float(pos[0]), float(pos[1])
        pt = QCursor.pos()
        return float(pt.x()), float(pt.y())

    def _schedule_next_cursor_chase(self) -> None:
        if not self._cursor_chase_enabled() or not self.manager.windows:
            self._chase_schedule_timer.stop()
            return
        lo, hi = self._cursor_chase_intervals()
        delay_s = self._rng.uniform(lo, hi) if hi > lo else lo
        self._chase_schedule_timer.start(max(50, int(round(delay_s * 1000.0))))

    def stop_cursor_chase(self, *, reschedule: bool = False) -> None:
        """温和收尾追鼠标：停表，不粗暴打断正在走完的步伐。"""
        self._chase_active = False
        self._chase_until = 0.0
        self._chase_tick_timer.stop()
        self._chase_schedule_timer.stop()
        if reschedule and self._cursor_chase_enabled() and self.manager.windows:
            self._schedule_next_cursor_chase()

    def _chase_blocked(self) -> bool:
        if self._chat is not None or self._ritual is not None:
            return True
        if self._quiet_active() or self._settings_open():
            return True
        if not presentation_gate.allows(SOCIAL_GATE_OWNER):
            return True
        return False

    def trigger_cursor_chase(self, *, duration_s: float | None = None) -> bool:
        """启动一次短暂的追鼠标小游戏（默认 3.5–6.0s），返回是否成功启动。"""
        if not self._cursor_chase_enabled() or self._chase_blocked():
            return False
        windows = [
            w for w in self.manager.each() if w.isVisible() and w.character is not None
        ]
        if not windows:
            return False
        cursor_xy = self._current_cursor_xy()
        if cursor_xy is None:
            return False
        snaps = [self._snapshot(w, check_eligible=True) for w in windows]
        targets = plan_cursor_chase(snaps, cursor_xy)
        if not targets:
            return False

        self._chase_schedule_timer.stop()
        self._chase_active = True
        if duration_s is None:
            lo_d, hi_d = self._chase_duration_range
            dur = self._rng.uniform(lo_d, hi_d) if hi_d > lo_d else lo_d
        else:
            dur = max(0.2, float(duration_s))
        self._chase_until = float(self._clock()) + dur
        self._chase_tick_timer.start()
        self._apply_chase_targets(targets)
        return True

    def _on_chase_schedule_timeout(self) -> None:
        if not self._cursor_chase_enabled() or not self.manager.windows:
            self.stop_cursor_chase(reschedule=False)
            return
        if self._chase_active:
            self.stop_cursor_chase(reschedule=True)
            return
        if not self.trigger_cursor_chase():
            self._schedule_next_cursor_chase()

    def _on_chase_tick(self) -> None:
        if not self._chase_active:
            self._chase_tick_timer.stop()
            return
        if not self._cursor_chase_enabled() or self._chase_blocked():
            self.stop_cursor_chase(reschedule=True)
            return
        if float(self._clock()) >= self._chase_until:
            self.stop_cursor_chase(reschedule=True)
            return
        # 用户正按住鼠标按钮或拖拽任意宠时，本拍跳过不打断交互。
        if any(w.dragging for w in self.manager.each()):
            return
        if self._cursor_pos_provider is None and QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            return
        cursor_xy = self._current_cursor_xy()
        if cursor_xy is None:
            self.stop_cursor_chase(reschedule=True)
            return
        windows = [
            w for w in self.manager.each() if w.isVisible() and w.character is not None
        ]
        snaps = [self._snapshot(w, check_eligible=True) for w in windows]
        targets = plan_cursor_chase(snaps, cursor_xy)
        if not targets:
            return
        self._apply_chase_targets(targets)

    def _apply_chase_targets(self, targets) -> None:
        for slot, target in targets.items():
            win = self.manager.window_for_slot(slot)
            if win is None or not win.isVisible() or win.dragging or win.motion.thrown:
                continue
            bx, by, _bw, _bh = win.body_rect()
            if (
                math.hypot(target.target_body_x - float(bx), target.target_body_y - float(by))
                <= CURSOR_CHASE_ARRIVE_TOL_PX
            ):
                continue
            win.walk_to(
                target.target_body_x,
                target.target_body_y,
                final_facing=target.final_facing,
                allow_when_no_move=False,
            )

    # ---------------------------------------------------------------- 碰撞速度分级贴贴 / 斗嘴
    def on_collision(
        self,
        slot_a: int,
        slot_b: int,
        impact_j: float,
    ) -> CollisionSocialReaction | None:
        """双宠相撞时按真实冲量与追鼠标上下文触发贴贴或斗嘴气泡。"""
        if not bool(self.manager.config.get("pet_social_enabled", True)):
            return None
        if self._ritual is not None:
            return None
        if self._quiet_active() or self._settings_open():
            return None
        if not presentation_gate.allows(SOCIAL_GATE_OWNER):
            return None

        sa, sb = int(slot_a), int(slot_b)
        if sa == sb:
            return None
        wa = self.manager.window_for_slot(sa)
        wb = self.manager.window_for_slot(sb)
        if wa is None or wb is None or not (wa.isVisible() and wb.isVisible()):
            return None
        if wa.character is None or wb.character is None:
            return None

        now = float(self._clock())
        pair_key = (min(sa, sb), max(sa, sb))
        if now < float(self._collision_pair_cooldowns.get(pair_key, 0.0)):
            return None

        low_prob, high_prob, chase_prob = self._collision_probs()
        context = "cursor_chase" if self._chase_active else "normal"
        reaction = pick_collision_reaction(
            impact_j,
            context=context,
            low_prob=low_prob,
            high_prob=high_prob,
            chase_prob=chase_prob,
            recent_lines=self._recent_collision_lines[-8:],
            rng=self._rng,
        )
        self._collision_pair_cooldowns[pair_key] = now + self.collision_cooldown_seconds
        self._recent_collision_lines.append(reaction.line_a)
        if len(self._recent_collision_lines) > 20:
            self._recent_collision_lines = self._recent_collision_lines[-20:]

        wa.say(reaction.line_a, 3400)
        if not wa.dragging and not wa.motion.thrown:
            anim_a = pick_social_animation(
                wa.catalog, wa._animation_policy(), reaction.anim_a, rng=self._rng
            )
            if anim_a is not None:
                wa.play_animation(anim_a, loop=False)

        def _deliver_reply(win=wb, line=reaction.line_b, anim_tag=reaction.anim_b) -> None:
            if not win.isVisible() or win.character is None:
                return
            if self._quiet_active() or self._settings_open():
                return
            win.say(line, 3400)
            if not win.dragging and not win.motion.thrown:
                anim_b = pick_social_animation(
                    win.catalog, win._animation_policy(), anim_tag, rng=self._rng
                )
                if anim_b is not None:
                    win.play_animation(anim_b, loop=False)

        if self.collision_reply_delay_ms <= 0:
            _deliver_reply()
        else:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(self.collision_reply_delay_ms)
            timer.timeout.connect(_deliver_reply)
            timer.start()
            self._stagger_timers.append(timer)
        return reaction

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
        for key in [k for k in self._collision_pair_cooldowns if s in k]:
            self._collision_pair_cooldowns.pop(key, None)
        self.on_pet_interrupted(s, "closed")
        if not self.manager.windows:
            self.stop_cursor_chase(reschedule=False)
