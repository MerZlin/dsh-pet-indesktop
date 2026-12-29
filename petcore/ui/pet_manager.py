"""单进程多宠：身份、独立配置、生成/收回、重启恢复与碰撞。"""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Qt

from .. import paths
from ..config import MAX_PETS, Config
from ..engine.collision import (
    CONTACT_DV_FLOOR,
    DRAG_VELOCITY_CAP,
    FORCE_FULL_TICKS,
    HIT_FEEDBACK_MIN_SPEED,
    HIT_MIN_DV,
    SEPARATION_DEBOUNCE_SECS,
    Circle,
    CollisionBody,
    circles_from_rect,
    collide,
    deepest_overlap,
    rects_may_touch,
    solve_multi_body,
    stable_tie_break,
    walk_push_speed_factor,
)
from ..engine import spawn as spawn_mod
from ..platform import screens as screen_mod
from .pet_social import PetSocialCoordinator
from .pet_stack import PetStackCoordinator
from .pet_window import PetWindow

logger = logging.getLogger("petcore.ui.pets")

#: 播种子宠档案时不复制的键：位置/成员表/菜单布局是每宠独立的，`extra` 是全局的
#: （扩展偏好由共享运行时读取，复制进子宠只会造成「文件里有值、实际不生效」）。
SEED_EXCLUDED_KEYS = frozenset(
    {"active_pets", "positions", "menu_layout", "menu_order", "menu_hidden", "extra"}
)
SHARED_KEYS = (
    "click_through",
    "active_pets",
    "allow_feature_mods",
    "hotkey_toggle_pet",
    "last_settings_page",
    "menu_hidden",
    "menu_layout",
    "menu_order",
    "pet_social_enabled",
    "pet_stacking_enabled",
    "quick_launch_apps",
    "spawn_inherit_size",
    "spawn_scale",
    "stream_capture_mode",
    "stream_capture_keycolor",
    "stream_key_color",
    "ui_font_size",
)


class PetManager(QObject):
    def __init__(self, host, root: Path, config: Config, *, clock=None):
        super().__init__()
        self.host = host
        self.root = Path(root)
        self.config = config
        self._clock = clock if callable(clock) else time.monotonic
        self.primary: PetWindow | None = None
        self.windows: dict[int, PetWindow] = {}
        self.diagnostics: list[str] = []
        self._overlap_streak: dict[tuple[int, int], int] = {}
        #: 本拍的身体框缓存（`_tick_collision` 开头清空，移动即时失效）。
        self._rect_cache: dict[int, tuple[int, int, int, int]] = {}
        #: 上一拍圆链与位置快照，供帧间 TOI 扫掠防穿模。
        self._prev_circles: dict[int, tuple[Circle, ...]] = {}
        self._prev_positions: dict[int, tuple[float, float]] = {}
        #: 拖拽速度估计（位置差分 / dt，停顿超 0.12s 归零防幽灵速度）。
        self._prev_drag_sample: dict[int, tuple[float, float, float]] = {}
        self._drag_velocities: dict[int, tuple[float, float]] = {}
        #: 纯位置分离去抖（墙钟 0.24s，对齐主分支 SEPARATION_DEBOUNCE_SECS）。
        self._position_only_at: dict[tuple[int, int], float] = {}
        #: 亚像素分离/推动残差累加器（消灭 Python 银行家舍入丢 0.5px 步进）。
        self._sep_residual: dict[int, list[float]] = {}
        self._walk_residual: dict[int, list[float]] = {}
        #: 全静止豁免签名（对齐主分支 `_last_motion_sig`）。
        self._last_motion_sig: tuple | None = None
        self._last_hit_sound_at: float = -1.0
        self._last_stack_tick_at: float | None = None
        self._collision_timer = QTimer(self)
        self._collision_timer.setInterval(16)
        # 对齐主分支 TickDriver（16ms PreciseTimer），且单宠时整表停掉零开销。
        self._collision_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._collision_timer.timeout.connect(self._tick_collision)
        self.social = PetSocialCoordinator(self, clock=self._clock)
        self.stack = PetStackCoordinator(self, clock=self._clock)

    # ---------------------------------------------------------------- 创建/恢复
    def create_primary(self, character) -> PetWindow:
        window = PetWindow(self.config, self.root, self.host, slot=0)
        self.primary = window
        self.windows[0] = window
        window.start(character)
        self._sync_collision_timer()
        return window

    def _sync_collision_timer(self) -> None:
        """单宠不空转：碰撞结算只在至少两只宠时才有意义。

        ``collision_enabled`` 是设置页可实时切换的，不能在停表时据此判断
        （关掉后再打开就没有任何事件来重启表）；这里只看人数，配置门由
        ``_tick_collision`` 每拍早退。
        """
        should_run = len(self.windows) >= 2
        if should_run and not self._collision_timer.isActive():
            self._collision_timer.start()
        elif not should_run and self._collision_timer.isActive():
            self._collision_timer.stop()
        if hasattr(self, "social"):
            self.social.sync_timer()
        if hasattr(self, "stack"):
            self.stack.sync_timer()

    def seed_config(self, slot: int) -> Config:
        path = paths.pet_config_path(self.root, slot)
        if path.exists():
            return Config.load(self.root, filename=path.name)
        seed = {
            key: value
            for key, value in self.config.data.items()
            if key not in SEED_EXCLUDED_KEYS
        }
        if not bool(self.config.get("spawn_inherit_size", True)):
            seed["scale"] = float(self.config.get("spawn_scale") or 0.72)
        seed["autostart"] = False
        config = Config(self.root, seed, filename=path.name)
        try:
            config.save()
        except OSError:
            logger.warning("failed to seed pet config %s", path, exc_info=True)
        return config

    def spawn(self, *, slot: int | None = None, character_id: str | None = None) -> PetWindow | None:
        if len(self.windows) >= MAX_PETS:
            self._say(f"最多同时显示 {MAX_PETS} 只桌宠。")
            return None
        if slot is None:
            slot = next(
                (candidate for candidate in range(1, MAX_PETS) if candidate not in self.windows),
                None,
            )
        if slot is None or slot <= 0 or slot >= MAX_PETS or slot in self.windows:
            return None
        config = self.seed_config(slot)
        window = PetWindow(config, self.root, self.host, slot=slot)
        self.windows[slot] = window
        host = self.host
        character = host.character_for(character_id or str(config.get("character") or ""))
        window.start(character)
        self._attach_interaction(window)
        self._place_spawned(window, slot)
        self._sync_collision_timer()
        self.remember_active()
        return window

    def _attach_interaction(self, window: PetWindow) -> None:
        """新窗口必须补挂点击/投喂监听：内置特性只对启动时已存在的窗口挂过。"""
        features = getattr(self.host, "features", None)
        interaction = getattr(getattr(features, "ports", None), "interaction", None)
        attach = getattr(interaction, "attach_window", None)
        if not callable(attach):
            return
        try:
            attach(window)
        except Exception:
            logger.debug("failed to attach interaction listeners", exc_info=True)
        notify = getattr(features, "pet_added", None)
        if callable(notify):
            notify(window)

    def _detach_interaction(self, window: PetWindow) -> None:
        ports = getattr(self.host, "ports", None)
        for service in (getattr(ports, "speech", None), getattr(ports, "reminders", None)):
            cancel = getattr(service, "cancel_slot", None)
            if callable(cancel):
                cancel(window.slot)
        features = getattr(self.host, "features", None)
        interaction = getattr(getattr(features, "ports", None), "interaction", None)
        detach = getattr(interaction, "detach_window", None)
        if not callable(detach):
            return
        try:
            detach(window)
        except Exception:
            logger.debug("failed to detach interaction listeners", exc_info=True)
        notify = getattr(features, "pet_removed", None)
        if callable(notify):
            notify(window)

    def _place_spawned(self, window: PetWindow, slot: int) -> None:
        window._layout = screen_mod.snapshot_from_qt()
        bounds = window.probe_bounds()
        if bounds is None:
            return
        bx, by, bw, bh = window.body_local_rect()
        primary = self.primary
        anchor = primary.body_rect() if primary is not None else bounds
        occupied = [
            other.body_rect()
            for other in self.windows.values()
            if other is not window and other.isVisible()
        ]
        body_x, body_y = spawn_mod.choose_spawn_position(
            anchor, (bw, bh), bounds, occupied
        )
        window.move(int(body_x - bx), int(body_y - by))
        window._remember_geometry()

    def restore(self) -> None:
        slots = list(self.config.get("active_pets") or [0])
        restored: list[PetWindow] = []
        for slot in slots:
            if slot == 0 or slot in self.windows:
                continue
            try:
                if not paths.pet_config_path(self.root, slot).exists():
                    self.diagnostics.append(f"pet slot {slot}: missing config, skipped")
                    continue
                window = self.spawn(slot=slot)
                if window is not None:
                    restored.append(window)
            except Exception as exc:
                self.diagnostics.append(f"pet slot {slot}: {type(exc).__name__}: {exc}")
                logger.warning("failed to restore pet slot %s", slot, exc_info=True)
        for window in restored:
            self._attach_interaction(window)
        self.remember_active()

    # ---------------------------------------------------------------- 收回
    def close_slot(self, slot: int) -> bool:
        if slot <= 0:
            return False
        window = self.windows.pop(slot, None)
        if window is None:
            return False
        for key in [pair for pair in self._overlap_streak if slot in pair]:
            self._overlap_streak.pop(key, None)
        for key in [pair for pair in self._position_only_at if slot in pair]:
            self._position_only_at.pop(key, None)
        self._prev_circles.pop(slot, None)
        self._prev_positions.pop(slot, None)
        self._prev_drag_sample.pop(slot, None)
        self._drag_velocities.pop(slot, None)
        self._sep_residual.pop(slot, None)
        self._walk_residual.pop(slot, None)
        self._last_motion_sig = None
        if hasattr(self, "social"):
            self.social.on_pet_removed(slot)
        if hasattr(self, "stack"):
            self.stack.on_slot_removed(slot)
        self._sync_collision_timer()
        self._detach_interaction(window)
        try:
            window.shutdown()
            window.close()
            window.deleteLater()
        except Exception:
            logger.debug("failed to close pet slot %s", slot, exc_info=True)
        self.remember_active()
        return True

    def close_secondary(self) -> None:
        for slot in sorted(self.windows, reverse=True):
            if slot:
                self.close_slot(slot)

    # ---------------------------------------------------------------- 查询/设置
    def each(self) -> list[PetWindow]:
        return [self.windows[slot] for slot in sorted(self.windows)]

    def secondary(self) -> list[PetWindow]:
        return [window for slot, window in sorted(self.windows.items()) if slot]

    def active_slots(self) -> list[int]:
        return sorted(self.windows)

    def window_for_slot(self, slot: int) -> PetWindow | None:
        return self.windows.get(slot)

    def remember_active(self) -> None:
        self.config.set("active_pets", self.active_slots())
        try:
            self.config.save()
        except OSError:
            logger.warning("failed to save active pets", exc_info=True)

    def sync_shared_settings(self) -> None:
        for slot, window in self.windows.items():
            if slot == 0:
                continue
            for key in SHARED_KEYS:
                window.config.set(key, self.config.get(key))
            try:
                window.config.save()
            except OSError:
                logger.warning("failed to save pet config for slot %s", slot, exc_info=True)
            window.set_scale(float(window.config.get("scale") or 0.72), persist=False)
            window.set_always_on_top(bool(window.config.get("always_on_top")), persist=False)
            window.set_click_through(bool(window.config.get("click_through")), persist=False)
            window.set_edge_probe_enabled(bool(window.config.get("edge_probe_enabled")), persist=False)

    def set_visible_all(self, visible: bool) -> None:
        for window in self.each():
            window.set_visible(bool(visible))

    def handle_screens_changed(self) -> None:
        for window in self.each():
            window.handle_screens_changed()

    def pause_for_session(self) -> None:
        """锁屏/睡眠：停碰撞表与全部宠的播放节拍（保留当前帧）。"""
        self._collision_timer.stop()
        if hasattr(self, "social"):
            self.social.pause()
        if hasattr(self, "stack"):
            self.stack.pause()
        for window in self.each():
            pause = getattr(window, "pause_animation", None)
            if callable(pause):
                pause()

    def resume_after_session(self) -> None:
        """解锁/恢复：续播并只在多宠时重新启动碰撞表。"""
        for window in self.each():
            resume = getattr(window, "resume_animation", None)
            if callable(resume):
                resume()
        if hasattr(self, "stack"):
            self.stack.resume()
        self._sync_collision_timer()
        if hasattr(self, "social"):
            self.social.resume()

    def shutdown(self) -> None:
        self._collision_timer.stop()
        if hasattr(self, "social"):
            self.social.shutdown()
        if hasattr(self, "stack"):
            self.stack.shutdown()
        for slot in sorted(self.windows, reverse=True):
            window = self.windows.pop(slot, None)
            if window is None:
                continue
            try:
                window.shutdown()
            except Exception:
                logger.debug("pet shutdown failed for slot %s", slot, exc_info=True)

    # ---------------------------------------------------------------- 碰撞
    @staticmethod
    def _round_away_from_zero(value: float) -> int:
        if value >= 0.0:
            return int(math.floor(value + 0.5))
        return int(math.ceil(value - 0.5))

    def _consume_residual(
        self, store: dict[int, list[float]], slot: int, dx: float, dy: float
    ) -> tuple[int, int]:
        acc = store.setdefault(int(slot), [0.0, 0.0])
        tx = acc[0] + float(dx)
        ty = acc[1] + float(dy)
        ix = self._round_away_from_zero(tx)
        iy = self._round_away_from_zero(ty)
        acc[0] = tx - ix
        acc[1] = ty - iy
        return ix, iy

    def _motion_signature(self, windows: list[PetWindow]) -> tuple:
        items = []
        for w in windows:
            vx, vy = w.motion.velocity()
            items.append(
                (
                    int(w.slot),
                    w.x(),
                    w.y(),
                    round(vx, 2),
                    round(vy, 2),
                    bool(w.dragging),
                    bool(w.motion.thrown),
                    round(float(w.state.scale), 4),
                    bool(w.config.get("lock_position")),
                    bool(w.probe_active),
                )
            )
        return tuple(items)

    def _sample_drag_velocities(self, windows: list[PetWindow]) -> None:
        """按相邻拍位置差分估拖拽速度（对齐主分支 ``_sample_drag_velocities``）。"""
        now = float(self._clock())
        new_prev: dict[int, tuple[float, float, float]] = {}
        for window in windows:
            slot = int(window.slot)
            bx, by, _bw, _bh = self._body_rect(window)
            fx, fy = float(bx), float(by)
            prev = self._prev_drag_sample.get(slot)
            if window.dragging:
                if prev is not None:
                    dtw = now - prev[2]
                    if fx == prev[0] and fy == prev[1]:
                        if dtw > 0.12:
                            self._drag_velocities[slot] = (0.0, 0.0)
                        new_prev[slot] = prev
                    elif dtw > 1e-3:
                        vx = (fx - prev[0]) / dtw
                        vy = (fy - prev[1]) / dtw
                        speed = math.hypot(vx, vy)
                        if speed > DRAG_VELOCITY_CAP:
                            vx *= DRAG_VELOCITY_CAP / speed
                            vy *= DRAG_VELOCITY_CAP / speed
                        self._drag_velocities[slot] = (vx, vy)
                        new_prev[slot] = (fx, fy, now)
                    else:
                        new_prev[slot] = prev
                else:
                    self._drag_velocities[slot] = (0.0, 0.0)
                    new_prev[slot] = (fx, fy, now)
            else:
                self._drag_velocities.pop(slot, None)
                new_prev[slot] = (fx, fy, now)
        self._prev_drag_sample = new_prev

    def _tick_collision(self) -> None:
        now = float(self._clock())
        last_tick = self._last_stack_tick_at
        dt = 0.016 if last_tick is None else max(0.001, min(0.05, now - last_tick))
        self._last_stack_tick_at = now
        windows = [
            window
            for window in self.each()
            if window.isVisible() and window.character is not None
        ]
        stack = getattr(self, "stack", None)
        if len(windows) < 2:
            if stack is not None:
                try:
                    stack.tick(dt)
                except Exception:  # noqa: BLE001 - 堆叠失败不能拖垮多宠拍
                    logger.debug("pet stack tick failed", exc_info=True)
            self._last_motion_sig = None
            return
        stack_active = bool(
            stack is not None
            and (
                getattr(stack, "has_active_towers", False)
                or any(w.dragging or w.motion.thrown for w in windows)
            )
        )
        sig = self._motion_signature(windows)
        if (
            not stack_active
            and sig == self._last_motion_sig
            and not self._overlap_streak
            and not self._position_only_at
        ):
            return
        if stack is not None:
            try:
                stack.tick(dt)
            except Exception:  # noqa: BLE001
                logger.debug("pet stack tick failed", exc_info=True)
        self._rect_cache.clear()
        if not bool(self.config.get("collision_enabled", True)):
            self._last_motion_sig = self._motion_signature(windows)
            return
        self._sample_drag_velocities(windows)
        by_slot = {int(w.slot): w for w in windows}
        bodies = [self._body(w) for w in windows]
        ignored_pairs = self._stack_ignored_pairs(windows)

        pairs, combined, new_history = solve_multi_body(
            bodies,
            prev_circles=self._prev_circles,
            prev_positions=self._prev_positions,
            overlap_history=self._overlap_streak,
            ignored_pairs=ignored_pairs,
        )

        # 探头宠保护与击飞彩蛋（主分支口径）：低速接触按无限质量不退探头；
        # 高速撞击先 arm_throw_egg 再 cancel("collision", restore=True) 并强制分离。
        hit_probing: set[int] = set()
        static_probing: set[int] = set()
        abort_walkers: set[int] = set()
        for p in pairs:
            wa = by_slot.get(p.slot_a)
            wb = by_slot.get(p.slot_b)
            if wa is None or wb is None:
                continue
            if not (wa.probe_active or wb.probe_active):
                continue
            dv_a = math.hypot(p.dvx_a, p.dvy_a)
            dv_b = math.hypot(p.dvx_b, p.dvy_b)
            rel_approach = abs(
                (self._body(wb).vx - self._body(wa).vx) * p.nx
                + (self._body(wb).vy - self._body(wa).vy) * p.ny
            )
            is_hit = max(dv_a, dv_b, rel_approach) >= HIT_MIN_DV
            if is_hit:
                for win in (wa, wb):
                    if win.probe_active:
                        hit_probing.add(int(win.slot))
            else:
                if wa.probe_active and not wb.probe_active:
                    static_probing.add(int(wa.slot))
                    abort_walkers.add(int(wb.slot))
                elif wb.probe_active and not wa.probe_active:
                    static_probing.add(int(wb.slot))
                    abort_walkers.add(int(wa.slot))

        if static_probing:
            rebuilt = [
                replace(self._body(w), static=True)
                if int(w.slot) in static_probing
                else self._body(w)
                for w in windows
            ]
            pairs, combined, new_history = solve_multi_body(
                rebuilt,
                prev_circles=self._prev_circles,
                prev_positions=self._prev_positions,
                overlap_history=self._overlap_streak,
                ignored_pairs=ignored_pairs,
            )

        if stack is not None:
            pairs = [
                p for p in pairs if not stack.same_tower(p.slot_a, p.slot_b)
            ]

        for slot in hit_probing:
            win = by_slot[slot]
            win.effects.arm_throw_egg()
            win._edge_probe.cancel("collision", restore=True)
            self._rect_cache.pop(slot, None)

        self._overlap_streak = new_history
        now = float(self._clock())
        suppressed_by_slot: dict[int, list[float]] = {}
        dv_acc: dict[int, list[float]] = {}
        real_hit_pairs: list[tuple[PetWindow, PetWindow]] = []

        for p in pairs:
            wa = by_slot.get(p.slot_a)
            wb = by_slot.get(p.slot_b)
            if wa is None or wb is None:
                continue
            if stack is not None:
                if stack.same_tower(int(wa.slot), int(wb.slot)):
                    continue
                wa_member = stack.is_stacked(int(wa.slot))
                wb_member = stack.is_stacked(int(wb.slot))
                if wa_member != wb_member:
                    member = wa if wa_member else wb
                    m_dvx = p.dvx_a if wa_member else p.dvx_b
                    m_dvy = p.dvy_a if wa_member else p.dvy_b
                    rel_speed = abs(
                        (self._body(wb).vx - self._body(wa).vx) * p.nx
                        + (self._body(wb).vy - self._body(wa).vy) * p.ny
                    )
                    impact = max(math.hypot(m_dvx, m_dvy), rel_speed)
                    if impact >= HIT_MIN_DV:
                        try:
                            stack.on_external_impact(
                                int(member.slot), float(m_dvx), float(m_dvy)
                            )
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "stack external impact notify failed", exc_info=True
                            )
            active_motion = (
                wa.dragging
                or wb.dragging
                or wa._move_plan is not None
                or wb._move_plan is not None
                or wa._drive_active
                or wb._drive_active
            )
            if (
                p.j == 0.0
                and p.separation > 0.0
                and not active_motion
                and not p.force_full
                and p.depth <= 2.0
            ):
                last = self._position_only_at.get(p.pair_key)
                if last is not None and now - last < SEPARATION_DEBOUNCE_SECS:
                    for s_id, dx, dy in (
                        (p.slot_a, p.sep_dx_a, p.sep_dy_a),
                        (p.slot_b, p.sep_dx_b, p.sep_dy_b),
                    ):
                        cut = suppressed_by_slot.setdefault(s_id, [0.0, 0.0])
                        cut[0] += dx
                        cut[1] += dy
                    continue
                self._position_only_at[p.pair_key] = now

            pair_hit = False
            for win, dvx, dvy in ((wa, p.dvx_a, p.dvy_a), (wb, p.dvx_b, p.dvy_b)):
                if win.dragging:
                    continue
                if stack is not None and stack.is_stacked(int(win.slot)):
                    # 塔成员的速度由 StackWorld 角动力学接管，碰撞冲量只作用于外部宠。
                    continue
                hit_dv = math.hypot(dvx, dvy)
                is_real = hit_dv >= HIT_MIN_DV
                already_thrown = bool(win.motion.thrown)
                if is_real or (already_thrown and hit_dv >= CONTACT_DV_FLOOR):
                    acc = dv_acc.setdefault(int(win.slot), [0.0, 0.0])
                    acc[0] += dvx
                    acc[1] += dvy
                if is_real:
                    pair_hit = True
            if pair_hit:
                real_hit_pairs.append((wa, wb))

        # 位置一次写回（按亚像素残差累加器 + 身体框边界钳制 + 同步抛掷内部坐标）。
        for slot, (_dvx, _dvy, total_dx, total_dy) in combined.items():
            win = by_slot.get(slot)
            if win is None or win.dragging:
                continue
            if stack is not None and stack.is_stacked(slot):
                continue
            cut = suppressed_by_slot.get(slot)
            if cut is not None:
                total_dx -= cut[0]
                total_dy -= cut[1]
            if abs(total_dx) < 1e-6 and abs(total_dy) < 1e-6:
                continue
            ix, iy = self._consume_residual(self._sep_residual, slot, total_dx, total_dy)
            if ix == 0 and iy == 0:
                continue
            before_x, before_y = win.x(), win.y()
            new_x, new_y = win._clamp_position(before_x + ix, before_y + iy)
            if (new_x, new_y) != (before_x, before_y):
                win.move(new_x, new_y)
                win.motion.sync_position(float(new_x), float(new_y))
                win.shift_move_plan(new_x - before_x, new_y - before_y)
                self._rect_cache.pop(slot, None)

        # 速度冲量一次写回（普通宠进 thrown，已 thrown 宠继续反弹并软限速）。
        for slot, (dvx, dvy) in dv_acc.items():
            win = by_slot.get(slot)
            if win is None or win.dragging:
                continue
            if stack is not None and stack.is_stacked(slot):
                continue
            win.motion.apply_impulse(dvx, dvy)

        for slot in abort_walkers:
            win = by_slot.get(slot)
            if win is not None and not win.probe_active:
                win.abort_move_plan()

        for slot in hit_probing:
            win = by_slot.get(slot)
            if win is not None and not win.motion.thrown:
                win.effects.end_throw_egg()

        if real_hit_pairs:
            sound_played = False
            for wa, wb in real_hit_pairs:
                if not wa.dragging:
                    wa.effects.start_squash(int(wa.config.get("click_squash_ms") or 220))
                if not wb.dragging:
                    wb.effects.start_squash(int(wb.config.get("click_squash_ms") or 220))
                if (
                    not sound_played
                    and bool(wa.config.get("collision_sound"))
                    and now - self._last_hit_sound_at >= 0.12
                ):
                    wa._play_click_sound()
                    self._last_hit_sound_at = now
                    sound_played = True

        # 帧末快照：供下一拍帧间扫掠（按结算后的真实体框记录）。
        self._rect_cache.clear()
        new_prev_circles: dict[int, tuple[Circle, ...]] = {}
        new_prev_positions: dict[int, tuple[float, float]] = {}
        for w in windows:
            slot = int(w.slot)
            bx, by, bw, bh = self._body_rect(w)
            new_prev_circles[slot] = circles_from_rect((bx, by, bw, bh))
            new_prev_positions[slot] = (float(bx), float(by))
        self._prev_circles = new_prev_circles
        self._prev_positions = new_prev_positions

        # 清理过期的纯位置分离去抖条目。
        if self._position_only_at:
            present = set(by_slot)
            cutoff = now - SEPARATION_DEBOUNCE_SECS * 4.0
            stale = [
                k
                for k, ts in self._position_only_at.items()
                if ts < cutoff or k[0] not in present or k[1] not in present
            ]
            for k in stale:
                self._position_only_at.pop(k, None)

        self._last_motion_sig = self._motion_signature(windows)

    def _stack_ignored_pairs(self, windows: list[PetWindow]) -> set[tuple[int, int]]:
        """同塔成员对不参与多体碰撞（既不分离也不吃冲量）。"""
        stack = getattr(self, "stack", None)
        if stack is None:
            return set()
        try:
            members = sorted(int(slot) for slot in stack.tower_member_slots())
        except Exception:  # noqa: BLE001
            return set()
        present = {int(w.slot) for w in windows}
        present_members = [slot for slot in members if slot in present]
        pairs: set[tuple[int, int]] = set()
        for index, slot_a in enumerate(present_members):
            for slot_b in present_members[index + 1:]:
                if stack.same_tower(slot_a, slot_b):
                    pairs.add((slot_a, slot_b))
        return pairs

    def resolve_walk_step(
        self, mover: PetWindow, step_dx: float, step_dy: float
    ) -> tuple[float, float, bool]:
        """走路/键盘移动的增量推进 + 减速推动结算。

        返回 ``(actual_dx, actual_dy, blocked)``：
        - 前方无其他桌宠：全速推进；
        - 前方有可移动桌宠（支持最多 6 只链式推动）：按 ``walk_push_speed_factor``
          同步以更低速度推动对方并同步移动自己，推动者与被推动者速度均低于正常走速；
        - 前方被不可移动桌宠（锁定/拖拽/探头/顶边/迎面僵持）挡住：不穿模，返回 ``blocked=True``。
        """
        if abs(step_dx) < 1e-9 and abs(step_dy) < 1e-9:
            return 0.0, 0.0, False
        self._rect_cache.clear()
        windows = [
            w
            for w in self.each()
            if w.isVisible() and w.character is not None
        ]
        others = [w for w in windows if w is not mover]
        if not others or not bool(self.config.get("collision_enabled", True)):
            ix, iy = self._consume_residual(self._walk_residual, mover.slot, step_dx, step_dy)
            if ix == 0 and iy == 0:
                return 0.0, 0.0, False
            bx, by = mover.x(), mover.y()
            nx, ny = mover._clamp_position(bx + ix, by + iy)
            adx, ady = nx - bx, ny - by
            if (nx, ny) != (bx, by):
                mover.move(nx, ny)
                self._rect_cache.pop(int(mover.slot), None)
            blocked = (ix != 0 and adx == 0) or (iy != 0 and ady == 0)
            return float(adx), float(ady), blocked

        # BFS 收集推动方向上的接触链（最多 6 只，防环形阻塞）。
        pushed: list[PetWindow] = []
        visited = {int(mover.slot)}
        frontier: deque[PetWindow] = deque([mover])
        while frontier and len(pushed) < 6:
            current = frontier.popleft()
            cx, cy, cw, ch = self._body_rect(current)
            shifted_rect = (cx + step_dx, cy + step_dy, cw, ch)
            shifted_circles = circles_from_rect(shifted_rect)
            for candidate in others:
                slot = int(candidate.slot)
                if slot in visited:
                    continue
                cand_rect = self._body_rect(candidate)
                if not rects_may_touch(shifted_rect, cand_rect, margin=0.0):
                    continue
                ov = deepest_overlap(shifted_circles, circles_from_rect(cand_rect))
                if ov is None or ov[0] <= 0.0:
                    continue
                _depth, nx, ny = ov
                # 只把「挡在前进方向前方」的桌宠计入推动链，不牵扯侧面/身后。
                if step_dx * nx + step_dy * ny <= 0.0:
                    continue
                visited.add(slot)
                pushed.append(candidate)
                frontier.append(candidate)

        if not pushed:
            ix, iy = self._consume_residual(self._walk_residual, mover.slot, step_dx, step_dy)
            if ix == 0 and iy == 0:
                return 0.0, 0.0, False
            bx, by = mover.x(), mover.y()
            nx, ny = mover._clamp_position(bx + ix, by + iy)
            adx, ady = nx - bx, ny - by
            if (nx, ny) != (bx, by):
                mover.move(nx, ny)
                self._rect_cache.pop(int(mover.slot), None)
            blocked = (ix != 0 and adx == 0) or (iy != 0 and ady == 0)
            return float(adx), float(ady), blocked

        # 检查阻挡链中是否有不可推动体（锁定/拖拽/探头/迎面重宠）。
        mover_mass = self._body(mover).mass
        step_len = math.hypot(step_dx, step_dy)
        ux, uy = step_dx / max(1e-9, step_len), step_dy / max(1e-9, step_len)
        for p in pushed:
            if p.probe_active:
                if not (mover._move_plan and mover._move_plan.get("guided")):
                    mover.abort_move_plan()
                return 0.0, 0.0, True
            if p.dragging or bool(p.config.get("lock_position")):
                return 0.0, 0.0, True
            p_plan = p._move_plan
            if p_plan is not None:
                pdx = float(p_plan.get("target_x") or 0.0) - float(p_plan.get("start_x") or 0.0)
                pdy = float(p_plan.get("target_y") or 0.0) - float(p_plan.get("start_y") or 0.0)
                plen = math.hypot(pdx, pdy)
                if plen > 1e-3:
                    dot = (pdx / plen) * ux + (pdy / plen) * uy
                    if dot < -0.5 and self._body(p).mass >= mover_mass * 0.9:
                        return 0.0, 0.0, True

        pushed_masses = [self._body(p).mass for p in pushed]
        alpha = walk_push_speed_factor(mover_mass, pushed_masses)
        push_dx = step_dx * alpha
        push_dy = step_dy * alpha

        # 先从队尾（最前方）试算边界钳制，确认有移动空间再整队提交，杜绝挤压穿模。
        planned_moves: list[tuple[PetWindow, int, int, int, int, float, float]] = []
        min_ratio = 1.0
        for p in reversed(pushed):
            slot = int(p.slot)
            acc = self._walk_residual.get(slot, [0.0, 0.0])
            tx = acc[0] + push_dx
            ty = acc[1] + push_dy
            ix = self._round_away_from_zero(tx)
            iy = self._round_away_from_zero(ty)
            rem_x = tx - ix
            rem_y = ty - iy
            bx, by = p.x(), p.y()
            if ix == 0 and iy == 0:
                planned_moves.append((p, bx, by, 0, 0, rem_x, rem_y))
                continue
            cx, cy = p._clamp_position(bx + ix, by + iy)
            adx, ady = cx - bx, cy - by
            if (ix != 0 and adx == 0) or (iy != 0 and ady == 0):
                # 队前桌宠已顶住屏幕边界或灵动岛硬墙：整队受阻。
                return 0.0, 0.0, True
            req_mag = math.hypot(ix, iy)
            act_mag = math.hypot(adx, ady)
            if req_mag > 0.0:
                min_ratio = min(min_ratio, act_mag / req_mag)
            planned_moves.append((p, cx, cy, adx, ady, rem_x, rem_y))

        for p, cx, cy, adx, ady, rem_x, rem_y in planned_moves:
            slot = int(p.slot)
            self._walk_residual[slot] = [rem_x, rem_y]
            if adx != 0 or ady != 0:
                p.move(cx, cy)
                p.shift_move_plan(adx, ady)
                self._rect_cache.pop(slot, None)

        mover_dx = push_dx * min_ratio
        mover_dy = push_dy * min_ratio
        mix, miy = self._consume_residual(self._walk_residual, mover.slot, mover_dx, mover_dy)
        if mix == 0 and miy == 0:
            return 0.0, 0.0, False
        mbx, mby = mover.x(), mover.y()
        mnx, mny = mover._clamp_position(mbx + mix, mby + miy)
        madx, mady = mnx - mbx, mny - mby
        if (mnx, mny) != (mbx, mby):
            mover.move(mnx, mny)
            self._rect_cache.pop(int(mover.slot), None)
        return float(madx), float(mady), False

    def _collide_pair(self, first: PetWindow, second: PetWindow) -> bool:
        # 保留单对入口兼容既有测试；拖拽中按无限质量参与结算（不再跳过）。
        stack = getattr(self, "stack", None)
        if stack is not None and stack.same_tower(int(first.slot), int(second.slot)):
            return False
        if not rects_may_touch(self._body_rect(first), self._body_rect(second)):
            if self._overlap_streak:
                self._overlap_streak.pop(
                    (
                        min(int(first.slot), int(second.slot)),
                        max(int(first.slot), int(second.slot)),
                    ),
                    None,
                )
            return False
        a = self._body(first)
        b = self._body(second)
        key = (min(a.slot, b.slot), max(a.slot, b.slot))
        streak = self._overlap_streak.get(key, 0)
        result = collide(
            a,
            b,
            force_full=streak >= FORCE_FULL_TICKS,
            tie_break=stable_tie_break(*key),
        )
        if result is None:
            self._overlap_streak.pop(key, None)
            return False
        hit = result.impact_speed >= HIT_FEEDBACK_MIN_SPEED
        probing = [window for window in (first, second) if window.probe_active]
        if probing and not hit:
            static_first = first.probe_active and not second.probe_active
            static_second = second.probe_active and not first.probe_active
            if static_first or static_second:
                result = collide(
                    replace(a, static=True) if static_first else a,
                    replace(b, static=True) if static_second else b,
                    force_full=streak >= FORCE_FULL_TICKS,
                    tie_break=stable_tie_break(*key),
                )
                if result is None:
                    self._overlap_streak.pop(key, None)
                    return False
        elif probing:
            for window in probing:
                window.effects.arm_throw_egg()
            for window in probing:
                window._edge_probe.cancel("collision", restore=True)
            a = self._body(first)
            b = self._body(second)
            result = collide(
                a,
                b,
                force_full=True,
                tie_break=stable_tie_break(*key),
            )
            if result is None:
                self._overlap_streak.pop(key, None)
                return False
        self._overlap_streak[key] = streak + 1
        before_first = (first.x(), first.y())
        before_second = (second.x(), second.y())
        moved_a = self._apply_body(
            first,
            result.ax,
            result.ay,
            result.avx,
            result.avy,
            impact_speed=result.impact_speed,
        )
        moved_b = self._apply_body(
            second,
            result.bx,
            result.by,
            result.bvx,
            result.bvy,
            impact_speed=result.impact_speed,
        )
        first.shift_move_plan(first.x() - before_first[0], first.y() - before_first[1])
        second.shift_move_plan(second.x() - before_second[0], second.y() - before_second[1])
        if probing:
            if hit:
                for window in probing:
                    if not window.motion.thrown:
                        window.effects.end_throw_egg()
            else:
                for window in (first, second):
                    if not window.probe_active:
                        window.abort_move_plan()
        if hit:
            if not first.dragging:
                first.effects.start_squash(int(first.config.get("click_squash_ms") or 220))
            if not second.dragging:
                second.effects.start_squash(int(second.config.get("click_squash_ms") or 220))
            if bool(first.config.get("collision_sound")):
                first._play_click_sound()
        return moved_a or moved_b

    def _body(self, window: PetWindow) -> CollisionBody:
        x, y, width, height = self._body_rect(window)
        if window.dragging:
            vx, vy = self._drag_velocities.get(int(window.slot), (0.0, 0.0))
        else:
            vx, vy = window.motion.velocity()
        return CollisionBody(
            x=float(x),
            y=float(y),
            width=float(width),
            height=float(height),
            vx=vx,
            vy=vy,
            dragging=window.dragging,
            static=bool(window.config.get("lock_position")),
            scale=float(window.state.scale),
            slot=int(window.slot),
        )

    def _body_rect(self, window: PetWindow) -> tuple[int, int, int, int]:
        """本拍的身体框缓存：粗筛只要矩形，真可能接触的才去建 ``CollisionBody``。"""
        slot = int(window.slot)
        rect = self._rect_cache.get(slot)
        if rect is None:
            rect = window.body_rect()
            self._rect_cache[slot] = rect
        return rect

    def _apply_body(
        self,
        window: PetWindow,
        body_x: float,
        body_y: float,
        vx: float,
        vy: float,
        *,
        impact_speed: float = 0.0,
    ) -> bool:
        if window.dragging:
            return False
        bx, by, _bw, _bh = window.body_local_rect()
        new_x = self._round_away_from_zero(body_x - bx)
        new_y = self._round_away_from_zero(body_y - by)
        new_x, new_y = window._clamp_position(new_x, new_y)
        moved = (new_x, new_y) != (window.x(), window.y())
        if moved:
            window.move(new_x, new_y)
            sync = getattr(window.motion, "sync_position", None)
            if callable(sync):
                sync(float(new_x), float(new_y))
            slot = getattr(window, "slot", None)
            if slot is not None:
                self._rect_cache.pop(int(slot), None)
        if (
            not window.dragging
            and not window.motion.thrown
            and impact_speed >= HIT_FEEDBACK_MIN_SPEED
        ):
            window.motion.set_velocity(vx, vy)
        return moved

    def _say(self, text: str) -> None:
        if self.primary is not None:
            self.primary.say(text)
