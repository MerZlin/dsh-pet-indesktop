# -*- coding: utf-8 -*-
"""多宠叠叠乐协调器（挂在 ``PetManager.stack``）。

纯物理与状态机在 :mod:`petcore.engine.stack`；这里只负责 Qt 窗口桥接：

* 独立于 ``CharacterSpec`` 定义读取 ``stack_box`` / ``stack_mass``（安全回退）；
* 把塔内成员位置同步为世界布局，**稳态下目标坐标不变就不调用 ``move``**；
* z-order 只在塔成员顺序变化时 ``raise_``；
* 事件：落背/落顶/晃动/轻戳/抽积木/翻倒散架 → 音效 + 节制气泡；
* 音效复用 :class:`petcore.media.sound.SoundPlayer`，设备路由来自
  ``host.audio_output.route``，静音路由/免打扰/``sound_enabled`` 一律不出声。
"""

from __future__ import annotations

import logging
import math
import random
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import QObject

from .. import paths
from ..engine.stack import (
    DEFAULT_STACK_PHRASES,
    INTERACTION_DRAG,
    INTERACTION_NORMAL,
    INTERACTION_STACKED,
    INTERACTION_THROWN,
    Rect,
    StackCandidate,
    StackEvent,
    StackWorld,
    THETA_MAX,
)
from ..engine.stack_anims import (
    STACK_COLLAPSE,
    STACK_LAND,
    STACK_POKE,
    STACK_PULL_OUT,
    STACK_TIRED_LEAVE,
    STACK_WOBBLE,
    pick_stack_animation,
    pick_tower_role_animations,
    stack_role_for,
)
from ..media.sound import SoundPlayer

logger = logging.getLogger("petcore.ui.stack")

#: 5 个堆堆乐音效事件 → 仓库根 ``assets/sounds/stack/<name>.wav``。
STACK_SOUND_NAMES: tuple[str, ...] = ("land", "wobble", "pull", "collapse", "poke")
#: 事件级节流：防止 16ms 碰撞拍把同一种声音连播成噪音。
_SOUND_COOLDOWNS: dict[str, float] = {
    "land": 0.12,
    "wobble": 0.35,
    "pull": 0.20,
    "collapse": 0.45,
    "poke": 0.15,
}
#: 气泡节流：每只宠 1.6s 一条；同一类台词 2.5s 内不重复。
_BUBBLE_PER_PET_COOLDOWN = 1.6
_BUBBLE_PER_KIND_COOLDOWN = 2.5
_BUBBLE_DURATION_MS = 2200
#: 外部撞击转成塔角冲量的灵敏度与上限（世界 omega 单位，~ poke 0.55）。
_EXTERNAL_IMPACT_MIN_SPEED = 40.0
_EXTERNAL_IMPACT_OMEGA_PER_SPEED = 0.0016
_EXTERNAL_IMPACT_MAX_OMEGA = 1.2
#: 把塔角速度归一到与 THETA_MAX 可比的晃动强度（外部撞击上限量级）。
_WOBBLE_OMEGA_REFERENCE = _EXTERNAL_IMPACT_MAX_OMEGA
#: 单次叠叠乐事件动画的保护窗，避免下一拍 16ms 稳态循环把它顶掉。
_ANIM_EVENT_HOLD_SECONDS: dict[str, float] = {
    STACK_LAND: 1.2,
    STACK_WOBBLE: 1.4,
    STACK_POKE: 1.3,
    STACK_PULL_OUT: 1.5,
    STACK_COLLAPSE: 1.8,
    STACK_TIRED_LEAVE: 1.8,
}
_EVENT_ANIM_TAG_BY_KIND: dict[str, str] = {
    "landed": STACK_LAND,
    "wobble": STACK_WOBBLE,
    "poke": STACK_POKE,
    "pull_out": STACK_PULL_OUT,
    "collapse": STACK_COLLAPSE,
    "tired_leave": STACK_TIRED_LEAVE,
}
#: 质量合法区间。
STACK_MASS_MIN = 0.2
STACK_MASS_MAX = 5.0
STACK_MASS_DEFAULT = 1.0


# --------------------------------------------------------------------------- 音效资源解析
def _sound_candidates(name: str) -> list[Path]:
    filename = f"{name}.wav"
    candidates: list[Path] = []
    try:
        candidates.append(paths.legacy_asset_root() / "sounds" / "stack" / filename)
    except Exception:  # noqa: BLE001
        pass
    try:
        candidates.append(paths.repo_root() / "assets" / "sounds" / "stack" / filename)
    except Exception:  # noqa: BLE001
        pass
    here = Path(__file__).resolve()
    candidates.append(here.parents[2] / "assets" / "sounds" / "stack" / filename)
    candidates.append(here.parents[1] / "assets" / "sounds" / "stack" / filename)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / "sounds" / "stack" / filename)
    try:
        candidates.append(paths.install_root() / "assets" / "sounds" / "stack" / filename)
    except Exception:  # noqa: BLE001
        pass
    seen: set[Path] = set()
    unique: list[Path] = []
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        unique.append(candidate)
    return unique


def stack_sound_path(name: str) -> Path | None:
    """按项目根/frozen 规则解析堆堆乐音效；不存在时返回 None。"""
    key = str(name or "").strip().lower()
    if key not in STACK_SOUND_NAMES:
        return None
    for candidate in _sound_candidates(key):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------- 安全元数据读取
def sanitize_stack_box(box, scale: float) -> tuple[float, float, float, float] | None:
    """``stack_box`` → 缩放后的本地矩形；非法/缺失返回 None。"""
    if box is None or isinstance(box, (str, bytes, bytearray)):
        return None
    try:
        if len(box) != 4:
            return None
        x, y, w, h = (float(value) for value in box)
    except (TypeError, ValueError, OverflowError):
        return None
    try:
        factor = float(scale)
    except (TypeError, ValueError):
        factor = 1.0
    if not math.isfinite(factor) or factor <= 0.0:
        factor = 1.0
    if not all(math.isfinite(value) for value in (x, y, w, h)):
        return None
    if w <= 0.0 or h <= 0.0:
        return None
    return (x * factor, y * factor, w * factor, h * factor)


def sanitize_stack_mass(raw) -> float:
    """``stack_mass`` → 合法质量；缺省/非法/非有限回退 1.0，并钳位 [0.2, 5.0]。"""
    if raw is None or isinstance(raw, bool):
        return STACK_MASS_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return STACK_MASS_DEFAULT
    if not math.isfinite(value):
        return STACK_MASS_DEFAULT
    return max(STACK_MASS_MIN, min(STACK_MASS_MAX, value))


def _rect_from_window_local(window, local) -> tuple[float, float, float, float]:
    lx, ly, lw, lh = local
    return (
        float(getattr(window, "x", lambda: 0)()) + float(lx),
        float(getattr(window, "y", lambda: 0)()) + float(ly),
        float(lw),
        float(lh),
    )


def resolve_stack_local_rect(window) -> tuple[float, float, float, float]:
    """读取窗口的堆叠本地矩形：``stack_box`` → ``body_local_rect`` → ``body_rect`` → 整窗。"""
    character = getattr(window, "character", None)
    state = getattr(window, "state", None)
    scale = float(getattr(state, "scale", 1.0) or 1.0)
    box = getattr(character, "stack_box", None)
    local = sanitize_stack_box(box, scale)
    if local is not None:
        return local

    body_local = getattr(window, "body_local_rect", None)
    if callable(body_local):
        try:
            raw = body_local()
        except Exception:  # noqa: BLE001
            raw = None
        if raw is not None and not isinstance(raw, (str, bytes, bytearray)):
            try:
                if len(raw) == 4:
                    bx, by, bw, bh = (float(value) for value in raw)
                    if (
                        all(math.isfinite(v) for v in (bx, by, bw, bh))
                        and bw > 0.0
                        and bh > 0.0
                    ):
                        return (bx, by, bw, bh)
            except (TypeError, ValueError):
                pass

    body_rect = getattr(window, "body_rect", None)
    if callable(body_rect):
        try:
            raw = body_rect()
        except Exception:  # noqa: BLE001
            raw = None
        if raw is not None and not isinstance(raw, (str, bytes, bytearray)):
            try:
                if len(raw) == 4:
                    gx, gy, gw, gh = (float(value) for value in raw)
                    if (
                        all(math.isfinite(v) for v in (gx, gy, gw, gh))
                        and gw > 0.0
                        and gh > 0.0
                    ):
                        wx = float(getattr(window, "x", lambda: 0)())
                        wy = float(getattr(window, "y", lambda: 0)())
                        return (gx - wx, gy - wy, gw, gh)
            except (TypeError, ValueError):
                pass

    try:
        w = float(window.width())
        h = float(window.height())
    except Exception:  # noqa: BLE001
        w, h = 0.0, 0.0
    if not math.isfinite(w) or w <= 0.0:
        w = 1.0
    if not math.isfinite(h) or h <= 0.0:
        h = 1.0
    return (0.0, 0.0, w, h)


def resolve_stack_mass(window) -> float:
    character = getattr(window, "character", None)
    raw = getattr(character, "stack_mass", None)
    if raw is None:
        # 兼容直接定义在窗口上的测试替身 / 适配层。
        raw = getattr(window, "stack_mass", None)
    return sanitize_stack_mass(raw)


def _slot_of(sprite_id) -> int | None:
    try:
        return int(str(sprite_id))
    except (TypeError, ValueError):
        return None


def _window_visible(window) -> bool:
    fn = getattr(window, "isVisible", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001
            return False
    return True


class PetStackCoordinator(QObject):
    """堆堆乐世界 ↔ 多宠窗口桥接（无自有定时器，由 ``PetManager`` 16ms 拍驱动）。"""

    def __init__(self, manager, *, clock=None, rng: random.Random | None = None) -> None:
        super().__init__(manager if isinstance(manager, QObject) else None)
        self.manager = manager
        self._clock = clock if callable(clock) else time.monotonic
        self._rng = rng or random.Random()
        self._world = StackWorld()
        self._enabled = self._config_enabled()
        self._paused = False
        self._z_order: dict[str, tuple[str, ...]] = {}
        self._hover_targets: dict[int, tuple[str, str] | None] = {}
        self._last_sound_at: dict[str, float] = {}
        self._last_bubble_at: dict[int, float] = {}
        self._last_bubble_kind_at: dict[tuple[int, str], float] = {}
        self._slot_anim_role: dict[int, tuple[str, str]] = {}
        self._anim_hold_until: dict[int, float] = {}

        host = getattr(manager, "host", None)
        audio = getattr(host, "audio_output", None)
        route_provider = getattr(audio, "route", None) if audio is not None else None
        if not callable(route_provider):
            route_provider = None
        self._sound = SoundPlayer(volume=self._config_volume(), route_provider=route_provider)

    # ------------------------------------------------------------------ 配置/时钟
    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001
            return time.monotonic()

    def _config(self):
        return getattr(self.manager, "config", None)

    def _config_enabled(self) -> bool:
        config = self._config()
        if config is None:
            return True
        try:
            return bool(config.get("pet_stacking_enabled", True))
        except Exception:  # noqa: BLE001
            return True

    def _config_volume(self) -> float:
        config = self._config()
        if config is None:
            return 0.8
        try:
            return max(0.0, min(1.0, float(config.get("volume", 0.8) or 0.0)))
        except (TypeError, ValueError):
            return 0.8

    def _quiet_active(self) -> bool:
        host = getattr(self.manager, "host", None)
        quiet = getattr(host, "quiet", None)
        fn = getattr(quiet, "quiet_active", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:  # noqa: BLE001
                return False
        return False

    def _sound_enabled(self) -> bool:
        config = self._config()
        if config is None:
            return True
        try:
            return bool(config.get("sound_enabled", True))
        except Exception:  # noqa: BLE001
            return True

    def _window_for(self, slot: int):
        fn = getattr(self.manager, "window_for_slot", None)
        if callable(fn):
            return fn(int(slot))
        windows = getattr(self.manager, "windows", {}) or {}
        return windows.get(int(slot))

    def _visible_windows(self) -> list:
        fn = getattr(self.manager, "each", None)
        if callable(fn):
            try:
                items = list(fn())
            except Exception:  # noqa: BLE001
                items = list(getattr(self.manager, "windows", {}).values())
        else:
            items = list(getattr(self.manager, "windows", {}).values())
        return [
            window
            for window in items
            if _window_visible(window) and getattr(window, "character", None) is not None
        ]

    # ------------------------------------------------------------------ 开关/查询
    def is_enabled(self) -> bool:
        if not self._enabled:
            return False
        return self._config_enabled()

    def set_enabled(self, enabled: bool) -> None:
        value = bool(enabled)
        if value == self._enabled:
            if value:
                return
            if not self.has_active_towers and not self._z_order:
                return
        self._enabled = value
        if not value:
            events = self._disband_all("disabled")
            self._apply_events(events, allow_fx=False)
            self._clear_runtime_state()

    def _clear_runtime_state(self) -> None:
        for slot in list(self._slot_anim_role):
            self._forget_anim_slot(slot)
        self._slot_anim_role.clear()
        self._anim_hold_until.clear()
        self._z_order.clear()
        self._hover_targets.clear()
        self._last_bubble_at.clear()
        self._last_bubble_kind_at.clear()

    # ------------------------------------------------------------------ 动画桥接
    @staticmethod
    def _invoke_play(player, name: str, *, loop: bool):
        try:
            return player(name, loop=loop)
        except TypeError:
            return player(name)

    def _window_animation_policy(self, window):
        fn = getattr(window, "_animation_policy", None)
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return None

    def _release_stack_loop(self, slot: int) -> None:
        window = self._window_for(int(slot))
        if window is None:
            return
        release = getattr(window, "release_loop", None)
        if not callable(release):
            return
        try:
            release()
        except Exception:  # noqa: BLE001
            logger.debug("stack release_loop failed: slot=%s", slot, exc_info=True)

    def _forget_anim_slot(self, slot: int, *, release: bool = True) -> None:
        try:
            key = int(slot)
        except (TypeError, ValueError):
            return
        record = self._slot_anim_role.pop(key, None)
        self._anim_hold_until.pop(key, None)
        if not release:
            return
        # collapse/tired_leave 刚播的是单次动作，不要立即解除或切走它。
        if record is not None and record[0] in (
            STACK_COLLAPSE,
            STACK_TIRED_LEAVE,
        ):
            return
        self._release_stack_loop(key)

    def _clear_anim_slots(self, sprite_ids, *, release: bool = True) -> None:
        seen: set[int] = set()
        for sprite_id in sprite_ids or ():
            slot = _slot_of(sprite_id)
            if slot is None or slot in seen:
                continue
            seen.add(slot)
            self._forget_anim_slot(slot, release=release)

    @staticmethod
    def _tower_wobble_intensity(tower) -> float:
        try:
            theta = abs(float(getattr(tower, "theta", 0.0) or 0.0))
        except (TypeError, ValueError, OverflowError):
            theta = 0.0
        try:
            omega = abs(float(getattr(tower, "omega", 0.0) or 0.0))
        except (TypeError, ValueError, OverflowError):
            omega = 0.0
        if not math.isfinite(theta):
            theta = 0.0
        if not math.isfinite(omega):
            omega = 0.0
        theta_term = theta / max(1.0e-6, float(THETA_MAX))
        omega_term = omega / max(1.0e-6, float(_WOBBLE_OMEGA_REFERENCE))
        return max(0.0, min(1.0, max(theta_term, omega_term)))

    def _apply_event_animation(
        self,
        kind: str,
        event: StackEvent,
        *,
        allow_fx: bool,
        now: float,
    ) -> None:
        if not allow_fx:
            return
        tag = _EVENT_ANIM_TAG_BY_KIND.get(kind)
        if tag is None:
            return
        raw_ids = list(getattr(event, "member_ids", ()) or ())
        if kind == "collapse":
            sprite_id = getattr(event, "sprite_id", None)
            targets = raw_ids or ([sprite_id] if sprite_id is not None else [])
        else:
            sprite_id = getattr(event, "sprite_id", None)
            targets = (
                [sprite_id]
                if sprite_id is not None
                else raw_ids[:1]
            )
        hold = _ANIM_EVENT_HOLD_SECONDS.get(tag, 1.3)
        used: list[str] = []
        for raw_id in targets:
            slot = _slot_of(raw_id)
            if slot is None:
                continue
            window = self._window_for(slot)
            if window is None or not _window_visible(window):
                continue
            catalog = getattr(window, "catalog", None)
            player = getattr(window, "play_animation", None)
            if catalog is None or not callable(player):
                continue
            anim = pick_stack_animation(
                catalog,
                self._window_animation_policy(window),
                tag,
                rng=self._rng,
                exclude=used,
            )
            if anim is None:
                continue
            try:
                played = self._invoke_play(player, anim, loop=False)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "stack event animation failed: slot=%s anim=%s",
                    slot,
                    anim,
                    exc_info=True,
                )
                continue
            if played is False:
                continue
            used.append(anim)
            self._slot_anim_role[slot] = (tag, anim)
            self._anim_hold_until[slot] = now + hold

    def _sync_tower_animations(self, tower, layout) -> None:
        height = len(layout)
        if height < 2:
            return
        now = self._now()
        participants = []
        entries: list[tuple[int | None, object | None]] = []
        for sprite_id, _center_x, _bottom_y, _angle in layout:
            slot = _slot_of(sprite_id)
            window = self._window_for(slot) if slot is not None else None
            entries.append((slot, window))
            motion = getattr(window, "motion", None) if window is not None else None
            usable = (
                slot is not None
                and window is not None
                and _window_visible(window)
                and not getattr(window, "dragging", False)
                and not bool(getattr(motion, "thrown", False))
                and getattr(window, "catalog", None) is not None
            )
            if usable:
                participants.append(
                    (
                        window.catalog,
                        self._window_animation_policy(window),
                    )
                )
            else:
                participants.append((None, None))
        wobble = self._tower_wobble_intensity(tower)
        names = pick_tower_role_animations(
            participants,
            wobble_intensity=wobble,
            rng=self._rng,
        )
        for level, ((slot, window), name) in enumerate(zip(entries, names)):
            if slot is None or window is None:
                continue
            role = stack_role_for(level, height, wobble_intensity=wobble)
            hold = self._anim_hold_until.get(slot)
            if hold is not None and now < hold:
                continue
            resumed_after_event = False
            if hold is not None:
                self._anim_hold_until.pop(slot, None)
                resumed_after_event = True
            if role == "idle" or name is None:
                continue
            if (
                not resumed_after_event
                and self._slot_anim_role.get(slot) == (role, name)
            ):
                continue
            if getattr(window, "dragging", False):
                continue
            motion = getattr(window, "motion", None)
            if bool(getattr(motion, "thrown", False)):
                continue
            player = getattr(window, "play_animation", None)
            if not callable(player):
                continue
            try:
                played = self._invoke_play(player, name, loop=True)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "stack animation failed: slot=%s anim=%s",
                    slot,
                    name,
                    exc_info=True,
                )
                continue
            if played is False:
                continue
            self._slot_anim_role[slot] = (role, name)

    def sync_timer(self) -> None:
        """``PetManager._sync_collision_timer`` 联动：改写配置后的热关闭/人数不足解散。"""
        if not self._config_enabled() and self._enabled:
            self.set_enabled(False)
        if not self._enabled:
            return
        try:
            count = len(self.manager.windows)
        except Exception:  # noqa: BLE001
            count = len(self._visible_windows())
        if count < 2 and self.has_active_towers:
            events = self._disband_all("inactive")
            self._apply_events(events, allow_fx=False)
            self._z_order.clear()

    @property
    def has_active_towers(self) -> bool:
        return bool(self._world.towers())

    def is_stacked(self, slot: int) -> bool:
        return self._world.is_stacked(str(int(slot)))

    def same_tower(self, slot_a: int, slot_b: int) -> bool:
        try:
            a = self._world.tower_of(str(int(slot_a)))
            b = self._world.tower_of(str(int(slot_b)))
        except (TypeError, ValueError):
            return False
        return a is not None and b is not None and a.tower_id == b.tower_id

    def tower_member_slots(self) -> set[int]:
        members: set[int] = set()
        for tower in self._world.towers():
            for member in tower.members:
                slot = _slot_of(member.sprite_id)
                if slot is not None:
                    members.add(slot)
        return members

    def tower_slots(self) -> set[int]:
        """``tower_member_slots`` 的兼容别名。"""
        return self.tower_member_slots()

    # ------------------------------------------------------------------ 候选快照
    def _candidate_for(self, window, state: str | None = None) -> StackCandidate:
        local = resolve_stack_local_rect(window)
        gx, gy, gw, gh = _rect_from_window_local(window, local)
        character = getattr(window, "character", None)
        character_id = str(getattr(character, "id", "") or "")
        state_obj = getattr(window, "state", None)
        try:
            scale = float(getattr(state_obj, "scale", 1.0) or 1.0)
        except (TypeError, ValueError):
            scale = 1.0
        if state is None:
            slot = int(window.slot)
            motion = getattr(window, "motion", None)
            if getattr(window, "dragging", False):
                state = INTERACTION_DRAG
            elif bool(getattr(motion, "thrown", False)):
                state = INTERACTION_THROWN
            elif self._world.is_stacked(str(slot)):
                state = INTERACTION_STACKED
            else:
                state = INTERACTION_NORMAL
        return StackCandidate(
            sprite_id=str(int(window.slot)),
            character_id=character_id,
            scale=scale,
            stack_mass=resolve_stack_mass(window),
            rect=Rect(float(gx), float(gy), float(gw), float(gh)),
            interaction_state=state,
        )

    def _build_candidates(self, overrides: dict[int, str] | None = None) -> list[StackCandidate]:
        overrides = overrides or {}
        result: list[StackCandidate] = []
        for window in self._visible_windows():
            try:
                slot = int(window.slot)
            except (TypeError, ValueError):
                continue
            result.append(self._candidate_for(window, overrides.get(slot)))
        return result

    def _update_bounds_top(self, windows: list) -> None:
        top = 0.0
        if windows:
            probe = getattr(windows[0], "probe_bounds", None)
            if callable(probe):
                try:
                    bounds = probe()
                except Exception:  # noqa: BLE001
                    bounds = None
                if bounds is not None and len(bounds) >= 2:
                    try:
                        value = float(bounds[1])
                        if math.isfinite(value):
                            top = value
                    except (TypeError, ValueError):
                        pass
        try:
            self._world.set_bounds_top(top)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 主循环
    def tick(self, dt: float) -> None:
        if self._paused:
            return
        if not self.is_enabled():
            if self._enabled and not self._config_enabled():
                self.set_enabled(False)
            return
        try:
            step = float(dt)
        except (TypeError, ValueError):
            return
        if not math.isfinite(step) or step <= 0.0:
            return
        step = min(step, 0.05)
        windows = self._visible_windows()
        if len(windows) < 2:
            if self.has_active_towers:
                events = self._disband_all("inactive")
                self._apply_events(events, allow_fx=False)
                self._z_order.clear()
            return

        now = self._now()
        self._update_bounds_top(windows)
        candidates = [self._candidate_for(window) for window in windows]
        events: list[StackEvent] = []

        # 抛飞下落：竖直向下（vy > 0）落到另一只/塔顶时接管建塔，并停止其投掷态。
        for window in windows:
            motion = getattr(window, "motion", None)
            if motion is None or not bool(getattr(motion, "thrown", False)):
                continue
            if getattr(window, "dragging", False):
                continue
            try:
                vx, vy = motion.velocity()
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(vy, (int, float)) or not math.isfinite(float(vy)):
                continue
            if float(vy) <= 0.0:
                continue
            try:
                slot = int(window.slot)
            except (TypeError, ValueError):
                continue
            if self._world.is_stacked(str(slot)):
                continue
            falling = self._candidate_for(window, INTERACTION_THROWN)
            caught = self._world.try_catch_falling(
                falling, float(vx), float(vy), candidates, now=now
            )
            if not caught:
                continue
            stop = getattr(motion, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # noqa: BLE001
                    logger.debug("failed to stop throw state on stack catch", exc_info=True)
            events.extend(caught)

        events.extend(self._world.tick(step, now=now))
        self._apply_events(events)
        self._sync_tower_geometry()

    def _sync_tower_geometry(self) -> None:
        towers = self._world.towers()
        active_ids = {tower.tower_id for tower in towers}
        for tower_id in list(self._z_order):
            if tower_id not in active_ids:
                self._z_order.pop(tower_id, None)
        for tower in towers:
            layout = self._world.member_layout(tower)
            member_ids: list[str] = []
            for sprite_id, center_x, bottom_y, _angle in layout:
                member_ids.append(str(sprite_id))
                slot = _slot_of(sprite_id)
                if slot is None:
                    continue
                window = self._window_for(slot)
                if window is None or not _window_visible(window):
                    continue
                if getattr(window, "dragging", False):
                    continue
                motion = getattr(window, "motion", None)
                if bool(getattr(motion, "thrown", False)):
                    continue
                lx, ly, lw, lh = resolve_stack_local_rect(window)
                target_x = int(round(float(center_x) - float(lw) / 2.0 - float(lx)))
                target_y = int(round(float(bottom_y) - float(lh) - float(ly)))
                try:
                    current_x, current_y = int(window.x()), int(window.y())
                except Exception:  # noqa: BLE001
                    continue
                if (target_x, target_y) == (current_x, current_y):
                    continue
                try:
                    window.move(target_x, target_y)
                except Exception:  # noqa: BLE001
                    continue
                cache = getattr(self.manager, "_rect_cache", None)
                if isinstance(cache, dict):
                    cache.pop(slot, None)
                sync = getattr(motion, "sync_position", None)
                if callable(sync):
                    try:
                        sync(float(target_x), float(target_y))
                    except Exception:  # noqa: BLE001
                        pass
            order = tuple(member_ids)
            if self._z_order.get(tower.tower_id) != order:
                self._z_order[tower.tower_id] = order
                for sprite_id in order:
                    slot = _slot_of(sprite_id)
                    if slot is None:
                        continue
                    window = self._window_for(slot)
                    if window is None:
                        continue
                    raise_hook = getattr(window, "raise_", None)
                    if callable(raise_hook):
                        try:
                            raise_hook()
                        except Exception:  # noqa: BLE001
                            pass
            self._sync_tower_animations(tower, layout)
        active_slots: set[int] = set()
        for tower in towers:
            for member in tower.members:
                slot = _slot_of(member.sprite_id)
                if slot is not None:
                    active_slots.add(slot)
        for slot in list(self._slot_anim_role):
            if slot not in active_slots:
                self._forget_anim_slot(slot)
        for slot in list(self._anim_hold_until):
            if slot not in active_slots:
                self._anim_hold_until.pop(slot, None)

    # ------------------------------------------------------------------ 事件处理
    def _disband_all(self, reason: str) -> list[StackEvent]:
        events: list[StackEvent] = []
        disband_all = getattr(self._world, "disband_all", None)
        if callable(disband_all):
            try:
                return list(disband_all(reason) or [])
            except TypeError:
                try:
                    return list(disband_all(reason=reason) or [])
                except Exception:  # noqa: BLE001
                    logger.debug("world.disband_all failed", exc_info=True)
            except Exception:  # noqa: BLE001
                logger.debug("world.disband_all failed", exc_info=True)
        for tower in list(self._world.towers()):
            try:
                events.extend(
                    self._world.disband_tower(tower.tower_id, reason=reason)
                )
            except Exception:  # noqa: BLE001
                logger.debug("failed to disband tower %s", tower.tower_id, exc_info=True)
        return events

    def _apply_events(self, events: Sequence[StackEvent], *, allow_fx: bool = True) -> None:
        now = self._now()
        for event in events or ():
            kind = getattr(event, "kind", "")
            if kind == "disband":
                self._z_order.pop(getattr(event, "tower_id", ""), None)
                self._clear_anim_slots(
                    getattr(event, "member_ids", ())
                    or (getattr(event, "sprite_id", None),)
                )
                continue
            if kind == "forget":
                sprite_id = getattr(event, "sprite_id", None)
                self._clear_anim_slots(
                    (sprite_id,)
                    if sprite_id is not None
                    else getattr(event, "member_ids", ())
                )
                continue
            if kind == "scatter":
                self._apply_scatter(event)
                self._z_order.pop(getattr(event, "tower_id", ""), None)
                if allow_fx:
                    self._play_stack_sound("collapse")
                    self._bubble_for(event, "collapse")
                self._clear_anim_slots(
                    getattr(event, "member_ids", ())
                    or (getattr(event, "sprite_id", None),)
                )
                continue
            if kind == "collapse":
                if allow_fx:
                    self._play_stack_sound("collapse")
                    self._bubble_for(event, "collapse")
                    self._apply_event_animation(
                        kind,
                        event,
                        allow_fx=True,
                        now=now,
                    )
                continue
            mapping = {
                "base_brake": ("land", "base_hit"),
                "landed": ("land", "landed"),
                "wobble": ("wobble", "wobble"),
                "pull_out": ("pull", "pull_out"),
                "poke": ("poke", "poke"),
                "tired_leave": ("wobble", "tired_leave"),
            }
            pair = mapping.get(kind)
            if pair is None:
                continue
            sound_name, phrase_kind = pair
            if allow_fx:
                self._play_stack_sound(sound_name)
                self._bubble_for(event, phrase_kind)
                self._apply_event_animation(
                    kind,
                    event,
                    allow_fx=True,
                    now=now,
                )

    def _apply_scatter(self, event: StackEvent) -> None:
        velocities = getattr(event, "velocities", None) or {}
        for sprite_id in getattr(event, "member_ids", ()) or ():
            slot = _slot_of(sprite_id)
            if slot is None:
                continue
            window = self._window_for(slot)
            if window is None or getattr(window, "dragging", False):
                continue
            motion = getattr(window, "motion", None)
            if motion is None:
                continue
            vx, vy = velocities.get(sprite_id, velocities.get(str(slot), (0.0, 0.0)))
            try:
                vx, vy = float(vx), float(vy)
            except (TypeError, ValueError):
                vx, vy = 0.0, 0.0
            if not (math.isfinite(vx) and math.isfinite(vy)):
                vx, vy = 0.0, 0.0
            applied = False
            set_velocity = getattr(motion, "set_velocity", None)
            if callable(set_velocity):
                try:
                    set_velocity(vx, vy)
                    applied = True
                except Exception:  # noqa: BLE001
                    logger.debug("stack scatter set_velocity failed", exc_info=True)
            if not applied:
                impulse = getattr(motion, "apply_impulse", None)
                if callable(impulse):
                    try:
                        impulse(vx, vy)
                    except Exception:  # noqa: BLE001
                        logger.debug("stack scatter apply_impulse failed", exc_info=True)

    def _play_stack_sound(self, name: str) -> bool:
        if not self._sound_enabled() or self._quiet_active():
            return False
        now = self._now()
        cooldown = _SOUND_COOLDOWNS.get(name, 0.15)
        if now - self._last_sound_at.get(name, -1.0e9) < cooldown:
            return False
        path = stack_sound_path(name)
        if path is None:
            return False
        try:
            self._sound.set_volume(self._config_volume())
            played = bool(self._sound.play(path))
        except Exception:  # noqa: BLE001
            logger.debug("stack sound play failed: %s", name, exc_info=True)
            played = False
        if played:
            self._last_sound_at[name] = now
        return played

    def _bubble_for(self, event: StackEvent, phrase_kind: str) -> bool:
        if self._quiet_active():
            return False
        slot = _slot_of(getattr(event, "sprite_id", None))
        if slot is None:
            for member_id in getattr(event, "member_ids", ()) or ():
                slot = _slot_of(member_id)
                if slot is not None:
                    break
        if slot is None:
            return False
        window = self._window_for(slot)
        if window is None or not _window_visible(window):
            return False
        now = self._now()
        if now - self._last_bubble_at.get(slot, -1.0e9) < _BUBBLE_PER_PET_COOLDOWN:
            return False
        kind_key = (slot, phrase_kind)
        if now - self._last_bubble_kind_at.get(kind_key, -1.0e9) < _BUBBLE_PER_KIND_COOLDOWN:
            return False
        pool = DEFAULT_STACK_PHRASES.get(phrase_kind)
        if not pool:
            return False
        text = self._rng.choice(tuple(pool))
        say = getattr(window, "say", None)
        if not callable(say):
            say = getattr(window, "show_bubble", None)
        if not callable(say):
            return False
        try:
            try:
                shown = say(text, _BUBBLE_DURATION_MS)
            except TypeError:
                shown = say(text)
        except Exception:  # noqa: BLE001
            logger.debug("stack bubble failed", exc_info=True)
            return False
        if shown is False:
            return False
        self._last_bubble_at[slot] = now
        self._last_bubble_kind_at[kind_key] = now
        return True

    # ------------------------------------------------------------------ 交互钩子
    def on_drag_start(self, slot: int) -> None:
        if self._paused or not self.is_enabled():
            return
        try:
            s = int(slot)
        except (TypeError, ValueError):
            return
        if not self._world.is_stacked(str(s)):
            return
        events = self._world.pull_out(str(s), now=self._now())
        self._apply_events(events)

    def on_drag_move(self, slot: int):
        if self._paused or not self.is_enabled():
            return None
        try:
            s = int(slot)
        except (TypeError, ValueError):
            return None
        window = self._window_for(s)
        if window is None or not _window_visible(window):
            return None
        if getattr(window, "character", None) is None:
            return None
        if self._world.is_stacked(str(s)):
            self._hover_targets[s] = None
            return None
        candidates = self._build_candidates({s: INTERACTION_DRAG})
        drag = next((c for c in candidates if c.sprite_id == str(s)), None)
        if drag is None:
            return None
        try:
            target = self._world.find_hover_target(drag, candidates)
        except Exception:  # noqa: BLE001
            logger.debug("stack hover probe failed", exc_info=True)
            target = None
        self._hover_targets[s] = target
        return target

    def try_stack_drop(self, slot: int) -> bool:
        if self._paused or not self.is_enabled():
            return False
        try:
            s = int(slot)
        except (TypeError, ValueError):
            return False
        window = self._window_for(s)
        if window is None or not _window_visible(window):
            return False
        if getattr(window, "character", None) is None:
            return False
        if self._world.is_stacked(str(s)):
            return False
        candidates = self._build_candidates({s: INTERACTION_DRAG})
        drag = next((c for c in candidates if c.sprite_id == str(s)), None)
        if drag is None:
            return False
        self._update_bounds_top(self._visible_windows())
        events = self._world.try_stack_drop(
            drag, 0.0, 0.0, candidates, now=self._now()
        )
        if not events:
            return False
        self._hover_targets.pop(s, None)
        self._apply_events(events)
        return True

    def on_pet_clicked(self, slot: int) -> bool:
        if self._paused or not self.is_enabled():
            return False
        try:
            s = int(slot)
        except (TypeError, ValueError):
            return False
        if not self._world.is_stacked(str(s)):
            return False
        events = self._world.poke(str(s))
        if not events:
            return False
        self._apply_events(events)
        return True

    def on_external_impact(self, slot: int, dvx: float, dvy: float) -> None:
        if self._paused or not self.is_enabled():
            return
        try:
            s = int(slot)
            vx, vy = float(dvx), float(dvy)
        except (TypeError, ValueError):
            return
        tower = self._world.tower_of(str(s))
        if tower is None:
            return
        if not (math.isfinite(vx) and math.isfinite(vy)):
            return
        speed = math.hypot(vx, vy)
        if speed < _EXTERNAL_IMPACT_MIN_SPEED:
            return
        direction = 1.0 if vx >= 0.0 else -1.0
        omega = min(
            _EXTERNAL_IMPACT_MAX_OMEGA,
            _EXTERNAL_IMPACT_OMEGA_PER_SPEED * speed + 0.04,
        )
        events = self._world.nudge_tower(tower.tower_id, direction * omega)
        self._apply_events(events)

    def on_slot_removed(self, slot: int) -> None:
        try:
            s = int(slot)
        except (TypeError, ValueError):
            return
        if self._world.is_stacked(str(s)):
            events = self._world.forget(str(s), now=self._now())
            self._apply_events(events)
        if s in self._slot_anim_role or s in self._anim_hold_until:
            self._forget_anim_slot(s)
        self._hover_targets.pop(s, None)
        self._last_bubble_at.pop(s, None)
        for key in [key for key in self._last_bubble_kind_at if key[0] == s]:
            self._last_bubble_kind_at.pop(key, None)

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def shutdown(self) -> None:
        self._paused = True
        if self.has_active_towers:
            events = self._disband_all("shutdown")
            self._apply_events(events, allow_fx=False)
        self._clear_runtime_state()
        stop_all = getattr(self._sound, "stop_all", None)
        if callable(stop_all):
            try:
                stop_all()
            except Exception:  # noqa: BLE001
                logger.debug("stack sound stop_all failed", exc_info=True)
