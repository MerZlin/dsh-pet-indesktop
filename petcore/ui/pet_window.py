from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QContextMenuEvent, QCursor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from .. import paths
from ..config import ANIM_FACING_GROUPS, Config
from ..contracts.content import AnimationSpec, CharacterSpec
from ..engine.action_loop import STATE_LABELS, ActionLoop, action_loop
from ..engine.animation import AnimationPlayer
from ..engine.behavior import (
    BehaviorDirector,
    KIND_MOVE,
    KIND_TURN,
    normalize_weights,
)
from ..engine.catalog import GraphCatalog
from ..engine.animation_policy import AnimationPolicy, policy_from_values
from ..engine.enums import AnimatType, GraphType, ModeType
from ..engine.head_pat import (
    HEAD_PAT_DEFAULT_MODE,
    HeadPatTracker,
    choose_head_pat_spec,
    head_pat_specs,
)
from ..engine.geometry import (
    CORNER_MARGIN,
    DRAG_THRESHOLD,
    MOVE_MARGIN,
    MOVE_MAX_PX,
    MOVE_MIN_PX,
    SCALE_STEPS,
    body_local_rect,
    body_position_ratio,
    content_size,
)
from ..engine.keyboard_drive import (
    build_drive_plan,
    drive_position_at_frame,
    move_segments,
)
from ..engine.motion import (
    choose_move_direction,
    clamp_to_screen,
    clamp_to_screens,
    move_position_at_frame,
    quantize_move,
    stride_for,
)
from ..engine.pet_state import PetState
from ..engine.pointer import (
    POINTER_DRAG_HOLD_MS,
    POINTER_MENU_HOLD_MS,
    PointerAction,
    PointerArbiter,
)
from ..media.click_sound import ClickSoundPair, choose_click_sound, resolve_click_sound_candidates
from ..media.images import screen_dpr
from ..media.library import ClipLibrary
from ..media.sound import SoundPlayer
from ..platform import screens as screen_mod
from ..platform import window_policy
from ..platform.input_region import ALPHA_HIT_THRESHOLD, create_controller
from ..platform.win import (
    PerPixelInputController,
    apply_click_through,
    apply_stream_window,
    apply_tool_window,
    forward_left_click,
    set_topmost,
)
from .bubble import SpeechBubble
from .easter_egg import DEFAULT_EASTER_EGG_TITLE, EasterEggController
from .edge_probe import EdgeProbeController
from .effects import EffectController
from .feeding import FeedingController
from .menu import menu_open, show_context_menu
from .motion import MotionController
from .renderer import frame_pixmap
from .rename_dialog import alias_bubble_text, prompt_alias
from .slingshot import SlingshotController
from .pet_surface import PetSurface

logger = logging.getLogger("petcore.ui.window")

#: 闲置降帧：连续无交互多少秒后生效（固定阈值，不新增配置键）。
IDLE_LOW_FPS_THRESHOLD = 30.0
#: 隔帧除数：2 = 24fps→12fps（用户 2x 播放时 48→24fps）。
IDLE_LOW_FPS_DIVISOR = 2
#: 静息成本统计：只在 ``PET_PETCORE_COST_STATS=1`` 时每 60s 打一行 INFO。
#: 未设环境变量时所有计数分支都是死的，不新增常驻开销。
COST_STATS_ENABLED = os.environ.get("PET_PETCORE_COST_STATS") == "1"
COST_STATS_INTERVAL_S = 60.0


@dataclass
class ScreenState:
    screen_name: str | None = None
    rx: float | None = None
    ry: float | None = None
    body_rx: float | None = None
    body_ry: float | None = None
    pos_x: float | None = None
    pos_y: float | None = None


class PetWindow(PetSurface):
    #: 桌宠移动后发出（拖动、抛掷、漫游、碰撞分离都会走 ``moveEvent``）；
    #: 聊天窗用它做「跟随桌宠」的合并定位。
    pet_moved = Signal()
    pet_state_changed = Signal()
    #: 点击反馈被余额接管时，等余额气泡收起的兜底时限：结果一直不来、免打扰把气泡
    #: 拦掉、窗口被隐藏时，到点仍要把点击台词放出来（不许永久憋住）。
    CLICK_TALK_FALLBACK_MS = 9000

    def __init__(self, config: Config, root: Path, host, *, slot: int = 0):
        super().__init__(None)
        self.config = config
        self.root = Path(root)
        self.host = host
        self.slot = int(slot)
        self.is_primary = self.slot == 0
        self.click_through = bool(config.get("click_through"))
        self.always_on_top = bool(config.get("always_on_top"))
        self.stream_capture_mode = bool(config.get("stream_capture_mode"))
        self.stream_capture_keycolor = bool(config.get("stream_capture_keycolor"))
        self.stream_key_color = QColor(str(config.get("stream_key_color") or "#00FF00"))
        self.dragging = False
        self._suppress_context_menu = False
        self.state = PetState(scale=float(config.get("scale") or 0.72))
        self.character: CharacterSpec | None = None
        self._body_local = body_local_rect(None, self.state.scale)
        self._head_local = self._body_local
        self._probe_angle = 0.0
        self._probe_exposure = 1.0
        self._edge_probe = EdgeProbeController(self)
        self.effects = EffectController(self)
        self.easter = EasterEggController(self)
        self.motion = MotionController(self)
        self.slingshot = SlingshotController(self)
        self.feeding = FeedingController(self)
        self.library = ClipLibrary(str(config.get("frameseq") or "auto"))
        route_provider = getattr(getattr(host, "audio_output", None), "route", None)
        self.sound = SoundPlayer(
            float(config.get("volume") or 0.8), route_provider=route_provider
        )
        self._click_sound_pair = ClickSoundPair(self.sound.play)
        self._click_sound_token: int | None = None
        # 从属窗口（owned window）：气泡的层级跟着桌宠走——桌宠置顶它才置顶。但
        # `show()/raise_()` 会把整条 owner 链一起抬到普通窗口层最上面，所以「非置顶时
        # 不抢前台」与「菜单会话期间不压菜单」都由 `SpeechBubble._present()` 收口。
        self.bubble = SpeechBubble(self)
        self.bubble.clicked.connect(self._on_bubble_clicked)
        self.bubble.set_text_scale(self._text_scale_factor())
        self.bubble.set_style(self._bubble_style_id())
        self.bubble.set_stream_mode(
            self.stream_capture_mode,
            keycolor=self.stream_capture_keycolor,
            key_color=self.stream_key_color.name(),
        )
        self._clip = None
        self._image = None
        self._pixmap = None
        self._action_kind: str | None = None
        self._pet_state: AnimationSpec | None = None
        self._segment: ActionLoop | None = None
        self._releasing = False
        self._pending_flip = False
        self._loop_active = False
        self._drag_kept_animation = False
        self._behavior_hold_owner: str | None = None
        self._probe_drag_throw = False
        self._move_plan: dict | None = None
        self._move_loop = 0
        self._move_last_frame = -1
        self._press_global: QPoint | None = None
        self._press_pos: QPoint | None = None
        self._last_cursor_local: QPointF | None = None
        self._head_pat_tracker = HeadPatTracker()
        self._head_pat_last_name: str | None = None
        self._head_pat_no_spec_logged = False
        self._click_listeners: list = []
        self._drop_listeners: list = []
        # 点击反馈排队：开「点击查看余额」时余额气泡先冒，点击台词等它收起。
        self._click_talk_pending = False
        self._click_talk_waiting_close = False
        #: 余额结果「已经展示过」的序号：缓存命中时它是**同步**发生的，可能早于
        #: 排队建立（`request()` 内部先发缓存），靠序号判断这次点击已经有过余额气泡。
        self._click_balance_serial = 0
        self._click_talk_timer = QTimer(self)
        self._click_talk_timer.setSingleShot(True)
        self._click_talk_timer.timeout.connect(self._flush_click_talk)
        self.bubble.closed.connect(self._on_bubble_closed)
        self._bubble_follow_pending = False
        # 多气泡序列（自言自语彩蛋）：单次定时器推进，新的 say/show_image/隐藏都会取消。
        self._say_sequence_items: deque = deque()
        self._say_sequence_on_show = None
        self._say_sequence_timer = QTimer(self)
        self._say_sequence_timer.setSingleShot(True)
        self._say_sequence_timer.timeout.connect(self._advance_say_sequence)
        self._gap_until = 0.0
        self._move_timer = QTimer(self)
        self._move_timer.setInterval(16)
        self._move_timer.timeout.connect(self._tick_move)
        self._input_controller: PerPixelInputController | None = None
        # 穿透模式（click_through=True）的鼠标状态机与两个长按计时。
        self._pointer = PointerArbiter()
        self._left_press_active = False
        self._left_drag_armed = False
        self._right_press_active = False
        self._right_menu_shown = False
        self._right_menu_armed = False
        self._through_hold_until = 0.0
        self._paused_for_session = False
        # 工作状态由 CoreHost.notify_agent_state 扇出；working 时只播 work 组。
        self._work_state = "idle"
        # 键盘控制移动：按住循环中段、松手播收尾；位置走同一套帧号插值。
        self._drive_active = False
        self._drive_holding = False
        self._drive_releasing = False
        self._drive_jumping = False
        self._drive_spec = None
        self._drive_segments = None
        self._drive_curve = None
        self._drive_plan: dict = {}
        self._drive_frames = 0
        self._drive_direction = (0.0, 0.0)
        self._left_hold_timer = QTimer(self)
        self._left_hold_timer.setSingleShot(True)
        self._left_hold_timer.setInterval(POINTER_DRAG_HOLD_MS)
        self._left_hold_timer.timeout.connect(self._on_left_hold)
        self._right_hold_timer = QTimer(self)
        self._right_hold_timer.setSingleShot(True)
        self._right_hold_timer.setInterval(POINTER_MENU_HOLD_MS)
        self._right_hold_timer.timeout.connect(self._on_right_hold)
        # 闲置降帧：30 秒无交互后空闲/自播动画隔帧（24→12fps），任何点击/拖动
        # 立即恢复。1Hz 检查一次；键盘移动、循环动作（唱歌）与漫游全速，拖拽/
        # 甩飞也全速。divisor 只下发给真正支持隔帧的后端（帧序列/精灵表）。
        self._last_activity = time.monotonic()
        self._idle_low_fps_active = False
        #: 已下发给当前 clip 的 divisor；0 = 新 clip 尚未同步，强制再下发一次。
        self._idle_divisor_value = 0
        # 成本统计（仅 PET_PETCORE_COST_STATS=1 时有意义）
        self._cost_frames = 0
        self._cost_paint_ns = 0
        self._cost_paint_n = 0
        self._cost_last_log = time.monotonic()
        self._idle_fps_timer = QTimer(self)
        self._idle_fps_timer.setInterval(1000)
        self._idle_fps_timer.timeout.connect(self._tick_idle_fps)
        self._layout = None
        self._apply_flags(initial=True)
        # 色键直播窗必须是不透明窗口：OBS 色度键需要一个真正有像素的底色；
        # 分层窗口（WA_TranslucentBackground）在 BitBlt/WGC 下常读回全黑。
        # _apply_flags(initial=True) 不创建原生窗口，这里设完再 show 仍生效。
        self.setAttribute(
            Qt.WidgetAttribute.WA_TranslucentBackground,
            not (self.stream_capture_mode and self.stream_capture_keycolor),
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        window_policy.install(self)

    def available_characters(self) -> list[CharacterSpec]:
        return list(self.host.characters())

    @property
    def character_id(self) -> str:
        return self.character.id if self.character is not None else ""

    def _update_body_local(self) -> None:
        box = self.character.body_box if self.character is not None else None
        canvas = self.character.canvas if self.character is not None else None
        head = self.character.head_box if self.character is not None else None
        if canvas is None:
            self._body_local = body_local_rect(box, self.state.scale)
            self._head_local = (
                body_local_rect(head, self.state.scale) if head is not None else self._body_local
            )
        else:
            self._body_local = body_local_rect(box, self.state.scale, canvas)
            self._head_local = (
                body_local_rect(head, self.state.scale, canvas)
                if head is not None
                else self._body_local
            )

    def body_local_rect(self) -> tuple[int, int, int, int]:
        return self._body_local

    def body_rect(self) -> tuple[int, int, int, int]:
        bx, by, bw, bh = self._body_local
        return self.x() + bx, self.y() + by, bw, bh

    @property
    def probe_active(self) -> bool:
        return self._edge_probe.active

    def probe_angle(self) -> float:
        return self._probe_angle

    def probe_exposure(self) -> float:
        return self._probe_exposure

    def set_probe_pose(self, angle: float, exposure: float) -> None:
        self._probe_angle = float(angle)
        self._probe_exposure = max(0.0, min(1.0, float(exposure)))
        self.update()

    def move_probe_to(self, x: float) -> None:
        self.move(int(round(x)), self.y())

    def probe_bounds(self) -> tuple[int, int, int, int] | None:
        layout = self._layout or screen_mod.snapshot_from_qt()
        screen = screen_mod.screen_for_rect(
            self.body_rect(), layout
        )
        return screen.rect if screen is not None else None

    def stop_for_probe(self) -> None:
        self._cancel_move_plan()
        self.state.dragging = False
        if self._action_kind not in (None, "idle"):
            self._play_idle()

    def remember_probe_geometry(self) -> None:
        self._remember_geometry()

    def set_edge_probe_enabled(self, enabled: bool, *, persist: bool = True) -> None:
        self._edge_probe.set_enabled(bool(enabled))
        self.config.set("edge_probe_enabled", bool(enabled))
        if persist:
            self.config.save()

    def toggle_edge_probe(self) -> None:
        self.set_edge_probe_enabled(
            not bool(self.config.get("edge_probe_enabled"))
        )

    def start(self, character: CharacterSpec | None = None) -> None:
        character = character or (self.available_characters()[0] if self.available_characters() else None)
        if character is None:
            logger.error("no character available")
            return
        self._activate(character)
        self._restore_geometry()
        self.show()
        if self.stream_capture_mode:
            apply_stream_window(int(self.winId()), keycolor=self.stream_capture_keycolor)
        else:
            apply_tool_window(int(self.winId()))
        self._play_idle()
        self._last_activity = time.monotonic()
        self._idle_fps_timer.start()
        click_spec = self.catalog.find_for(GraphType.TOUCH_BODY, AnimatType.SINGLE)
        if click_spec is not None:
            QTimer.singleShot(800, lambda spec=click_spec: self.library.warm_first_frame(spec))
        QTimer.singleShot(200, self._warm_interaction_assets)
        self._head_pat_tracker.reset()
        if os.name == "nt":
            self._input_controller = PerPixelInputController(self, self.is_transparent_at)
        else:
            self._input_controller = create_controller(self)
            if self._input_controller is not None:
                self._input_controller.resume()
        if self.click_through:
            self._apply_click_through()
        if bool(self.config.get("edge_probe_enabled")):
            QTimer.singleShot(800, self._edge_probe.maybe_enter)

    #: 音效预热上限：folder 包最多 128 个候选，全量预热会在首帧后一次建满播放器。
    _WARM_SOUND_LIMIT = 8

    def _warm_interaction_assets(self) -> None:
        """预热点击素材与音效：第一次点击不该卡在解码/音频后端初始化上。"""
        if self.character is None:
            return
        for spec in self.catalog.specs_for(GraphType.TOUCH_BODY):
            if spec.animat is AnimatType.SINGLE:
                try:
                    self.library.warm_first_frame(spec)
                except Exception:
                    logger.debug("warm click clip failed: %s", spec.name, exc_info=True)
        if not bool(self.config.get("click_sound")):
            return
        self.sound.prepare(paths.legacy_asset_root() / "sounds" / "click.wav")
        for candidate in self._click_sound_candidates()[: self._WARM_SOUND_LIMIT]:
            try:
                self.sound.prepare(candidate)
            except Exception:
                logger.debug("warm click sound failed: %s", candidate, exc_info=True)

    def _click_sound_candidates(self):
        try:
            return resolve_click_sound_candidates(
                self.config.get("click_sound_pack"),
                paths.legacy_asset_root(),
            )
        except Exception:
            return [paths.legacy_asset_root() / "sounds" / "click.wav"]

    def _activate(self, character: CharacterSpec) -> None:
        self._pet_state = None
        self._stop_clip()
        self.library.close_all()
        self.library = ClipLibrary(str(self.config.get("frameseq") or "auto"))
        self.character = character
        self.catalog = GraphCatalog(character.animations)
        self.player = AnimationPlayer(self.catalog)
        self.director = BehaviorDirector(
            self.catalog,
            weights_provider=self._behavior_weights,
            policy_provider=self._animation_policy,
        )
        self.state.current = None
        self.state.dragging = False
        self.dragging = False
        self._drag_kept_animation = False
        self._behavior_hold_owner = None
        self._action_kind = None
        self._pending_flip = False
        self._move_timer.stop()
        self._move_plan = None
        self._move_loop = 0
        self._move_last_frame = -1
        self.motion.mode = "normal"
        self.motion._timer.stop()
        self._gap_until = 0.0
        self.effects.reset()
        self.slingshot.aiming = False
        width, height = content_size(self.state.scale)
        self.setFixedSize(width, height)
        self._update_body_local()
        self._head_pat_tracker.reset()
        self._head_pat_last_name = None
        self._head_pat_no_spec_logged = False
        self._cancel_pointer_holds()
        self.pet_state_changed.emit()

    def set_character(self, character_id: str, *, persist: bool = True) -> None:
        self._edge_probe.cancel("character", restore=True)
        for character in self.available_characters():
            if character.id == character_id:
                self.config.set("character", character_id)
                if persist:
                    self.config.save()
                previous = self.pos()
                self._activate(character)
                self.move(previous)
                self._restore_geometry(persist=persist)
                self._play_idle()
                self.update()
                return

    def rename_character(self) -> None:
        """右键「切换角色 → 重命名当前角色…」：写别名（空 = 恢复默认）并冒泡确认。

        别名是**全局**偏好（同一角色 id 在所有宠上同名），所以优先经 host 写主
        配置并立即落盘；host 没提供这套接口时才退回自己的 config。取消输入
        （含 Esc/关窗）什么都不改。
        """
        character_id = self.character_id
        if not character_id:
            return
        host = getattr(self, "host", None)
        read = getattr(host, "character_alias", None)
        alias = (
            str(read(character_id) or "")
            if callable(read)
            else self.config.character_alias(character_id)
        )
        lookup = getattr(host, "character_default_name", None)
        default_name = (
            str(lookup(character_id) or character_id)
            if callable(lookup)
            else character_id
        )
        result = prompt_alias(
            self, default_name=default_name, current=alias or default_name
        )
        if not result.accepted:
            return
        write = getattr(host, "set_character_alias", None)
        if callable(write):
            write(character_id, result.name)
        else:
            self.config.set_character_alias(character_id, result.name)
            try:
                self.config.save()
            except OSError:
                logger.warning("failed to persist character alias", exc_info=True)
        refresh = getattr(host, "refresh_character_names", None)
        if callable(refresh):
            refresh()
        self.say(alias_bubble_text(result, default_name), 5000)

    def _apply_flags(self, *, initial: bool = False) -> None:
        if self.stream_capture_mode:
            # 直播捕获：普通顶层窗口（不进 Tool 分支），OBS/直播姬才能枚举到。
            flags = (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        else:
            flags = (
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        if self.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        flags = window_policy.passive_flags(flags)
        was_visible = self.isVisible()
        position = self.pos() if not initial else None
        self.setWindowFlags(flags)
        self.setWindowTitle(
            f"dsh-pet core #{self.slot}" if self.stream_capture_mode else ""
        )
        if position is not None:
            self.move(position)
        if was_visible and not initial:
            self.show()
        # setWindowFlags 会重建 HWND 并重新加回 WS_EX_NOACTIVATE；直播模式必须
        # 在每次改旗标后重新清一遍，否则 OBS 又枚举不到/拿不到激活态。
        # 初次构造时窗口还没 show（start() 会在 show 后补），提前 winId() 会让
        # 原生窗口带 2px 边框，把后续 move(400,400) 变成 (402,402)。
        if not initial:
            self._apply_native_style()
        # 气泡与桌宠必须是同一图层：置顶跟着走，否则图片气泡会被盖住。
        self.bubble.set_host_on_top(self.always_on_top)

    def _apply_native_style(self) -> None:
        if os.name != "nt":
            window_policy.apply(self)
            controller = getattr(self, "_input_controller", None)
            if controller is not None:
                controller.native_handle_changed()
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if self.stream_capture_mode:
            apply_stream_window(hwnd, keycolor=self.stream_capture_keycolor)
        else:
            apply_tool_window(hwnd)

    def _recreate_native_window(self) -> None:
        """强制重建 HWND：WA_TranslucentBackground 的变化只在重建时生效。"""
        was_visible = self.isVisible()
        position = self.pos()
        size = self.size()
        handle = self.windowHandle()
        if handle is not None:
            handle.destroy()
        if was_visible:
            self.show()
            self.move(position)
            self.resize(size)
        self._apply_native_style()

    def _play_idle(self) -> None:
        if self._resume_pet_state():
            return
        spec = self.player.play(GraphType.IDEL, animat=AnimatType.B_LOOP)
        if spec is not None and not self._animation_policy().auto_allowed(spec):
            spec = None
        if spec is None:
            action = self.director.idle() or self.director.choose()
            spec = action.spec if action is not None else None
        if spec is None:
            self._start_fallback()
            return
        self._play_spec(spec, "idle")

    def _play_spec(self, spec: AnimationSpec, kind: str) -> None:
        if self._paused_for_session and kind != "idle":
            # 锁屏期间外部事件（DSH/点击台词）不许把动画重新拉起；
            # 待机由 resume/set_visible 在解锁后重新收敛。
            return
        if self._drive_active and kind != "drive":
            self._cancel_keyboard_drive()
        self._loop_active = False
        if self._work_lock_active() and kind not in ("work", "idle", "click", "head_pat", "drive"):
            work = self._work_spec()
            if work is not None:
                spec, kind = work, "work"
            else:
                idle = self.catalog.find_for(GraphType.IDEL, AnimatType.B_LOOP)
                if idle is None:
                    return
                spec, kind = idle, "idle"
        if self._effects_lock_active() and not self._spec_allowed_while_locked(spec):
            # 主分支 _effects_filter_switch：探头/彩蛋接管期间只允许待机与转向，
            # 其它素材（act/click/手动播放）一律降级待机。
            idle = self.catalog.find_for(GraphType.IDEL, AnimatType.B_LOOP)
            if idle is None:
                return
            spec, kind = idle, "idle"
        clip = self.library.clip_for(spec)
        if clip is None:
            logger.warning("no clip backend for %s", spec.name)
            self._start_fallback()
            return
        self._cancel_move_plan()
        if self._clip is clip and self.state.current is spec and kind == self._action_kind:
            if self._segment and self._releasing:
                self._releasing = False
                self._advance_segment(clip.current_frame_number())
                return
            # 同一 clip 续圈：WebMClip 圈末驻留等 re-arm，硬停会换代并丢末帧；
            # 帧序列在跑时则不要重开（会把 10s 的段拉回第 0 帧）。
            rearm = getattr(clip, "rearm_same", None)
            if callable(rearm):
                rearm()
            else:
                clip.start()
            return
        self._stop_clip()
        self._clip = clip
        self._idle_divisor_value = 0  # 新 clip 可能带着缓存里的旧 divisor，强制同步
        clip.clear_callbacks()
        clip.on_frame(self._on_frame)
        clip.on_finished(self._on_finished)
        clip.on_error(self._on_error)
        self.player.current = spec
        self.state.current = spec
        self._action_kind = kind
        segment = action_loop(spec) if kind in ("work", "throw", "state") else None
        if segment and kind in (segment.kind, "state") and clip.frame_count == segment.frames:
            self._segment = segment
        self._pending_flip = kind == KIND_TURN and not self._effects_lock_active()
        speed = float(self.config.get("playback_speed") or 1.0)
        # 1.0 也要下发：从 2x 改回 1x 时缓存里的 clip 仍可能停在 2x。
        clip.set_playback_speed(speed)
        clip.start()
        self._apply_idle_divisor(self._idle_low_fps_allowed())
        if clip.current_image() is not None:
            self._on_frame(clip.current_frame_number())
        if kind == KIND_MOVE:
            self._begin_move(spec, clip.duration_seconds)

    def apply_playback_speed(self, speed: float) -> None:
        """设置页改「播放速率」立即作用到当前动画（含缓存 reuse 的 clip）。"""
        clip = self._clip
        if clip is not None:
            try:
                clip.set_playback_speed(max(0.1, float(speed)))
            except Exception:  # noqa: BLE001 - 变速失败不能影响播放
                logger.debug("apply playback speed failed", exc_info=True)

    def _start_fallback(self) -> None:
        clip = self.library.fallback()
        self._stop_clip()
        self._clip = clip
        clip.clear_callbacks()
        clip.on_frame(self._on_frame)
        clip.on_finished(self._on_finished)
        clip.on_error(self._on_error)
        clip.start()

    def _stop_clip(self) -> None:
        self._segment = None
        self._releasing = False
        if self._clip is not None:
            # 旧 clip 可能还带着 divisor=2：它会被 LRU 复用，先复位再放手。
            self._set_clip_divisor(self._clip, 1)
            self._clip.stop()
            self._clip.clear_callbacks()
            self._clip = None
        self._idle_low_fps_active = False
        self._idle_divisor_value = 1

    # ---------------------------------------------------------------- 闲置降帧
    def _note_activity(self) -> None:
        """任何用户交互都立刻回到全速（不必等下一次 1Hz 检查）。"""
        self._last_activity = time.monotonic()
        if self._idle_low_fps_active:
            self._apply_idle_divisor(False)

    def _idle_low_fps_allowed(self) -> bool:
        if not bool(self.config.get("idle_low_fps_enabled", True)):
            return False
        if not self.isVisible() or self._paused_for_session:
            return False
        if self._clip is None:
            return False
        if self.dragging or self.motion.thrown:
            return False
        # 探头（贴边 45° 只露头）与击飞接管只是锁**动画选择**，不是"还在交互"：
        # 探头 PEEKING 是静息态，可能停几个小时。以前这里把 `_effects_lock_active()`
        # 也当成满速条件，结果贴边停放时闲置降帧永远不生效（实测单核 40%+ 不下降）。
        if (
            getattr(self, "_drive_active", False)
            or getattr(self, "_loop_active", False)
            or getattr(self, "_move_plan", None) is not None
        ):
            # 用户正在移动 / 唱歌循环 / 漫游：这些不是静息态，降帧会变成半速。
            return False
        return (time.monotonic() - self._last_activity) >= IDLE_LOW_FPS_THRESHOLD

    @staticmethod
    def _set_clip_divisor(clip, divisor: int) -> bool:
        """只给真正支持隔帧的后端下发 divisor；失败不影响播放。"""
        if not bool(getattr(clip, "supports_frame_divisor", True)):
            return False
        setter = getattr(clip, "set_frame_divisor", None)
        if not callable(setter):
            return False
        try:
            setter(int(divisor))
        except Exception:  # noqa: BLE001 - 降帧失败不能影响播放
            logger.debug("idle frame divisor failed", exc_info=True)
            return False
        return True

    def _apply_idle_divisor(self, active: bool) -> None:
        active = bool(active)
        clip = self._clip
        if clip is None:
            self._idle_low_fps_active = False
            self._idle_divisor_value = 1
            return
        if not bool(getattr(clip, "supports_frame_divisor", True)):
            # WebM/单文件 WebP 的「降速」会真的把时长拉长；宁可不降帧。
            self._idle_low_fps_active = False
            self._idle_divisor_value = 1
            return
        desired = IDLE_LOW_FPS_DIVISOR if active else 1
        if desired == self._idle_divisor_value:
            self._idle_low_fps_active = active
            return
        if not self._set_clip_divisor(clip, desired):
            self._idle_low_fps_active = False
            self._idle_divisor_value = 1
            return
        self._idle_divisor_value = desired
        self._idle_low_fps_active = active

    def _tick_idle_fps(self) -> None:
        self._apply_idle_divisor(self._idle_low_fps_allowed())
        if COST_STATS_ENABLED:
            self._log_cost_stats()

    def _log_cost_stats(self) -> None:
        """静息成本的一行真实读数（clip / 除数 / 到帧率 / 绘制耗时 / 线程数）。"""
        now = time.monotonic()
        elapsed = now - self._cost_last_log
        if elapsed < COST_STATS_INTERVAL_S:
            return
        paint_ms = (
            self._cost_paint_ns / self._cost_paint_n / 1_000_000.0
            if self._cost_paint_n
            else 0.0
        )
        current = self.state.current
        logger.info(
            "cost stats window=%.1fs clip=%s divisor=%s fps=%.1f paint_ms=%.2f threads=%d",
            elapsed,
            getattr(current, "name", "-"),
            2 if self._idle_low_fps_active else 1,
            self._cost_frames / elapsed if elapsed else 0.0,
            paint_ms,
            threading.active_count(),
        )
        self._cost_frames = 0
        self._cost_paint_ns = 0
        self._cost_paint_n = 0
        self._cost_last_log = now

    def _advance_segment(self, frame: int) -> bool:
        segment = self._segment
        if segment is None or self._clip is None:
            return False
        if frame >= segment.loop_stop and not self._releasing:
            # 状态事件负责及时收尾，圈末再确认一次（如工作锁被用户关掉）。
            if self._action_kind == "state":
                holding = self._pet_state is self.state.current and self._state_allowed()
                if not holding and self._pet_state is not None:
                    self._pet_state = None
                    self.pet_state_changed.emit()
            else:
                holding = self.motion.thrown if segment.kind == "throw" else self._work_lock_active()
            self._releasing = not holding
        target = segment.target(frame, self._releasing)
        if target is None:
            return False
        # 两种已校准后端都会同步发 frameChanged，目标帧在嵌套回调中绘制。
        return self._clip.jump_to_frame(target)

    def _release_segment(self, kind: str) -> bool:
        if self._segment is None or self._segment.kind != kind:
            return False
        self._releasing = True
        self._advance_segment(self._clip.current_frame_number())
        return True

    def _on_frame(self, _number: int) -> None:
        if self._clip is None:
            return
        if self._segment and self._advance_segment(_number):
            return
        if self._drive_active:
            # 越界帧先拉回循环段再取图：否则 24fps 下会闪一帧「趴地」。
            # 跳帧时 jump_to_frame 会同步再进一次 _on_frame，这一次已经渲染好了。
            if self._advance_keyboard_drive():
                return
        if COST_STATS_ENABLED:
            self._cost_frames += 1
        image = self._clip.current_image()
        self._image = image
        if image is not None:
            # 只做 QImage→QPixmap；缩放/镜像在 paintEvent 按当前目标矩形做。
            self._pixmap = frame_pixmap(image)
        if not self._drive_active:
            self._advance_move_from_frame()
        self.update()

    def _facing_group(self) -> str:
        """当前素材属于哪个「动画组」（朝向设置的粒度）。

        `_action_kind` 是实际播放语义（drag/throw/head_pat 这类不来自 GraphType），
        优先用它；缺省再从 `GraphType` 推（`_kind_for_spec` 与行为链同一口径）。
        """
        kind = self._action_kind
        if kind == KIND_TURN:
            return "turn"
        if kind in ("drag", "throw"):
            return "drag"
        if kind in ("click", "head_pat"):
            return "click"
        if kind == KIND_MOVE:
            return "move"
        if kind == "idle":
            return "idle"
        if kind == "act":
            return "act"
        current = self.state.current
        if current is None:
            return "act"
        derived = self._kind_for_spec(current)
        return derived if derived in ANIM_FACING_GROUPS else "act"

    def _native_facing(self, group: str) -> str:
        """该组素材的原生朝向：组覆盖 → 全局默认 → left（主分支素材约定）。"""
        groups = self.config.get("anim_facing_groups") or {}
        side = groups.get(group) if isinstance(groups, dict) else None
        if side in ("left", "right"):
            return side
        default = str(self.config.get("anim_facing_default") or "left").strip().lower()
        return default if default in ("left", "right") else "left"

    def _mirrored(self) -> bool:
        """``facing`` 与「本组素材原生朝向」相反时水平镜像。

        素材默认原生朝左（``facing == "right"`` 才翻，同主分支）；生成出来就朝右
        的自定义角色把 ``anim_facing_default``（或某一组）改成 right 即可，渲染
        只改镜像，不改 ``state.facing`` 与移动/转向数学。含可读文字的素材
        （``text_clips``）永远不翻。
        """
        if self.character is None:
            return False
        current = self.state.current
        if current is not None and current.name in self.character.text_clips:
            return False
        return self.state.facing != self._native_facing(self._facing_group())

    def _on_finished(self) -> None:
        if not self.isVisible():
            return
        if self._drive_active:
            if self._drive_holding and self._clip is not None:
                # 后端不支持跳帧时（WebP）整段会播完：按住期间重新起播，
                # 不许掉回随机动作。能跳帧的回到循环段起点，不再补播前摇。
                self._clip.start()
                segments = self._drive_segments
                if (
                    segments is not None
                    and self._clip.current_frame_number() != segments.loop_start
                ):
                    # start() 没同步发首帧的后端：补跳一次，但不让跳帧再计一帧位移。
                    self._drive_jumping = True
                    try:
                        self._clip.jump_to_frame(segments.loop_start)
                    finally:
                        self._drive_jumping = False
                return
            self._finish_keyboard_drive()
            return
        if self._segment and self._releasing:
            # 收尾只播一次，不能让 WORK 的 B_LOOP 经 player.advance() 重开前摇。
            landed = self._segment.kind == "throw"
            if self._work_lock_active():
                self._enter_work_animation()
            else:
                self._play_idle()
            if (landed or self._action_kind == "idle") and not self.dragging:
                self._edge_probe.maybe_enter()
            return
        if self._loop_active:
            # 循环接缝（唱歌/报时/仪式）：被探头、击飞或常规拖拽接管时立即解除；
            # 开启「拖动时不中断当前动画」时，拖拽保留循环标志。
            if (
                self._effects_lock_active()
                or (self.dragging and not self._drag_kept_animation)
                or self.motion.thrown
            ):
                self._loop_active = False
            else:
                if self._clip is not None:
                    self._clip.start()
                return
        if self._move_plan is not None:
            loops = int(self._move_plan.get("loops") or 1)
            if self._clip is not None and self._move_loop + 1 < loops:
                self._move_loop += 1
                self._move_last_frame = -1
                self._clip.start()
                return
            self._finish_move()
        if self.dragging:
            if not self._drag_kept_animation:
                if self._clip is not None:
                    self._clip.start()
                return
            kind = self._action_kind
            if self._is_idle_dwell(kind):
                self._play_idle()
                return
            nxt = self.player.advance()
            if nxt is not None:
                self._play_spec(nxt, kind or "idle")
                return
            self._play_idle()
            return
        if self.motion.thrown:
            # 飞行/弹跳属于接管态：不掷骰、不切动作，等落地稳定后由
            # _on_motion_stopped() 接回行为链（主分支 THROWN 语义）。
            if self._clip is not None:
                self._clip.start()
            return
        if self._pending_flip:
            self.state.flip()
            self._pending_flip = False
        kind = self._action_kind
        if self._is_idle_dwell(kind):
            # 待机一圈结束就是掷骰时机（主分支 STATE_IDLE 到点 → _roll_next）。
            # 绝不能走 player.advance()：IDEL 是 B_LOOP + loop=True，advance 会
            # 原样返回同一个 idle spec，桌宠就永远停在待机。
            if self._gap_active() or self._behavior_hold_owner is not None:
                self._play_idle()
                return
            self._roll_next()
            return
        nxt = self.player.advance()
        if nxt is not None:
            self._play_spec(nxt, kind or "idle")
            return
        self.effects.consume_click_finished()
        if self._behavior_hold_owner is not None:
            self._play_idle()
            return
        self._finish_action(kind)

    def _is_idle_dwell(self, kind: str | None) -> bool:
        current = self.state.current
        return bool(
            kind == "idle"
            and current is not None
            and current.graph is GraphType.IDEL
            and current.animat is AnimatType.B_LOOP
            and current.loop
        )

    def _finish_action(self, kind: str | None) -> None:
        """动作播完：先播 gap 氛围步（待机），到点再掷骰。"""
        gap = float(self.config.get("animation_gap_seconds") or 0.0)
        if gap > 0.0 and kind not in ("click", "drag", "throw", "idle", "head_pat"):
            self._gap_until = time.monotonic() + gap
            self._play_idle()
            return
        self._roll_next()

    def _roll_next(self) -> None:
        self._gap_until = 0.0
        if self._behavior_hold_owner is not None or self._pet_state is not None:
            self._play_idle()
            return
        if self._work_lock_active():
            work = self._work_spec()
            if work is not None:
                self._play_spec(work, "work")
            else:
                self._play_idle()
            return
        action = self.director.choose()
        if action is None:
            self._play_idle()
            return
        self._play_spec(action.spec, action.kind)

    def _effects_lock_active(self) -> bool:
        """探头会话或击飞彩蛋接管：位置/素材都受限制。"""
        return bool(self.probe_active or self.effects.throw_egg_active)

    @staticmethod
    def _spec_allowed_while_locked(spec: AnimationSpec) -> bool:
        if spec.graph is GraphType.IDEL:
            return True
        return spec.graph is GraphType.MOVE and spec.locate == "in_place"

    def _behavior_weights(self) -> tuple[float, float, float, float]:
        config = self.config
        return normalize_weights(
            config.get("anim_weight_idle"),
            config.get("anim_weight_turn"),
            config.get("anim_weight_act"),
            config.get("anim_weight_move"),
        )

    def _animation_policy(self) -> AnimationPolicy:
        config = self.config
        return policy_from_values(
            auto_off=config.get("anim_auto_off") or (),
            blocked=config.get("anim_blocked") or (),
            random_auto=config.get("anim_random_auto", True),
        )

    def _pick_manual(self, graph: GraphType, animat: AnimatType) -> AnimationSpec | None:
        """按「允许播放」策略挑一个手动入口素材（点击/拖拽/抛掷/摸头）。"""
        policy = self._animation_policy()
        specs = [
            spec
            for spec in self.catalog.specs_for(graph)
            if spec.animat is animat and policy.manual_allowed(spec)
        ]
        if not specs:
            return None
        normal = [spec for spec in specs if spec.mode is ModeType.NOMAL]
        return self.director.rng.choice(normal or specs)

    def _gap_active(self) -> bool:
        return self._gap_until > 0.0 and time.monotonic() < self._gap_until

    def _cancel_animation_gap(self) -> None:
        self._gap_until = 0.0

    def _on_error(self, message: str) -> None:
        logger.warning("clip error: %s", message)

    @property
    def behavior_hold_owner(self) -> str | None:
        return self._behavior_hold_owner

    def set_behavior_hold(self, owner: str | None) -> None:
        """互聊/神秘仪式期间暂锁自主漫游与随机切动作。"""
        self._behavior_hold_owner = str(owner) if owner else None

    def _notify_social_interrupted(self, reason: str) -> None:
        social = getattr(getattr(self.host, "pets", None), "social", None)
        notify = getattr(social, "on_pet_interrupted", None)
        if callable(notify):
            notify(self.slot, reason)

    def _notify_stack(self, method_name: str, *args):
        """堆叠乐限定回调：宿主没有多宠管理器/协调器时静默跳过。"""
        stack = getattr(getattr(self.host, "pets", None), "stack", None)
        handler = getattr(stack, method_name, None)
        if not callable(handler):
            return None
        try:
            return handler(self.slot, *args)
        except Exception:  # noqa: BLE001 - 叠塔失败不能破坏拖拽/点击主流程
            logger.debug("stack hook %s failed", method_name, exc_info=True)
            return None

    def walk_to(
        self,
        body_x: float,
        body_y: float,
        *,
        final_facing: str | None = None,
        on_arrived=None,
        on_cancelled=None,
        allow_when_no_move: bool = False,
    ) -> bool:
        """按目标身体框左上角发起 2D 引导走位（供双宠靠近互聊与神秘仪式围圈使用）。"""
        if not self.isVisible() or self.character is None:
            return False
        if self.dragging or self.motion.thrown or bool(self.config.get("lock_position")):
            return False
        if not allow_when_no_move and bool(self.config.get("no_move")):
            return False
        self._cancel_animation_gap()
        self._cancel_keyboard_drive()
        self._cancel_move_plan()
        bx, by, _bw, _bh = self.body_local_rect()
        raw_x = int(round(float(body_x) - bx))
        raw_y = int(round(float(body_y) - by))
        tx, ty = self._clamp_position(raw_x, raw_y, settle=False)
        start_x, start_y = float(self.x()), float(self.y())
        dx = float(tx) - start_x
        dy = float(ty) - start_y
        dist = math.hypot(dx, dy)
        if dist <= 8.0:
            if final_facing in ("left", "right"):
                self.state.facing = str(final_facing)
                self.update()
            if callable(on_arrived):
                on_arrived()
            return True

        policy = self._animation_policy()
        move_specs = [
            spec
            for spec in self.catalog.specs_for(GraphType.MOVE)
            if spec.locate != "in_place" and policy.manual_allowed(spec)
        ]
        spec = self.director.rng.choice(move_specs) if move_specs else None

        if dx > 1.0:
            self.state.facing = "right"
        elif dx < -1.0:
            self.state.facing = "left"
        self._pending_flip = False

        if spec is not None:
            self._play_spec(spec, "act")
            clip = self._clip
            curve = (self.character.move_curves or {}).get(spec.name)
            stride_px = max(24.0, stride_for(spec, self.character.move_strides) * self.state.scale)
            loops = max(1, int(round(dist / stride_px)))
            loop_dur = max(0.25, float(clip.duration_seconds if clip is not None else 1.0))
            frames_per_loop = (
                len(curve)
                if curve
                else max(1, int(clip.frame_count if clip is not None else 1))
            )
            use_wall_clock = clip is None or frames_per_loop <= 1
            duration = max(0.35, loops * loop_dur) if not use_wall_clock else max(0.35, dist / 180.0)
            self._move_plan = {
                "spec": spec.name,
                "start_x": start_x,
                "start_y": start_y,
                "target_x": float(tx),
                "target_y": float(ty),
                "last_x": start_x,
                "last_y": start_y,
                "loops": loops,
                "frames_per_loop": frames_per_loop,
                "total_frames": frames_per_loop * loops,
                "curve": curve,
                "duration": float(duration),
                "started_at": time.monotonic(),
                "blocked_since": None,
                "guided": True,
                "wall_clock": use_wall_clock,
                "final_facing": final_facing,
                "on_arrived": on_arrived,
                "on_cancelled": on_cancelled,
            }
        else:
            # 自定义角色无 move 素材：平滑墙钟走位回退。
            duration = max(0.35, min(3.0, dist / 180.0))
            self._move_plan = {
                "spec": "guided_walk",
                "start_x": start_x,
                "start_y": start_y,
                "target_x": float(tx),
                "target_y": float(ty),
                "last_x": start_x,
                "last_y": start_y,
                "loops": 1,
                "frames_per_loop": 1,
                "total_frames": 1,
                "curve": None,
                "duration": float(duration),
                "started_at": time.monotonic(),
                "blocked_since": None,
                "guided": True,
                "wall_clock": True,
                "final_facing": final_facing,
                "on_arrived": on_arrived,
                "on_cancelled": on_cancelled,
            }
        self._move_loop = 0
        self._move_last_frame = -1
        self._move_timer.start()
        self._apply_idle_divisor(self._idle_low_fps_allowed())
        return True

    def _begin_move(self, spec: AnimationSpec, duration: float) -> None:
        self._cancel_move_plan()
        if bool(self.config.get("no_move")) or self.probe_active or self.dragging:
            self._play_idle()
            return
        bounds = self.probe_bounds()
        if bounds is None or self.character is None:
            self._play_idle()
            return
        body_x, _body_y, body_w, _body_h = self.body_rect()
        left, _top, width, _height = bounds
        center_x = body_x + body_w / 2.0
        left_bound = left + MOVE_MARGIN + body_w / 2.0
        right_bound = left + width - MOVE_MARGIN - body_w / 2.0
        direction = choose_move_direction(
            center_x, left_bound, right_bound, MOVE_MIN_PX, rng=self.director.rng
        )
        if direction is None:
            self._play_idle()
            return
        room = (center_x - left_bound) if direction < 0 else (right_bound - center_x)
        if room < MOVE_MIN_PX:
            self._play_idle()
            return
        distance = self.director.rng.randint(MOVE_MIN_PX, min(MOVE_MAX_PX, int(room)))
        stride_px = stride_for(spec, self.character.move_strides) * self.state.scale
        loops, distance_px, move_duration = quantize_move(
            distance, stride_px, room, max(0.001, float(duration or 0.0))
        )
        if loops <= 0 or distance_px <= 0.0 or move_duration <= 0.0:
            self._play_idle()
            return

        # 朝向先于首帧：否则第一帧仍按旧朝向镜像，看起来和位移相反。
        self.state.facing = "right" if direction > 0 else "left"
        self._pending_flip = False
        self._on_frame(0)

        clip = self._clip
        curve = (self.character.move_curves or {}).get(spec.name)
        frames_per_loop = len(curve) if curve else max(1, int(clip.frame_count if clip is not None else 1))
        start_x = float(self.x())
        start_y = float(self.y())
        target_x = start_x + direction * distance_px
        target_y = start_y
        target_x = float(
            self._clamp_position(int(round(target_x)), int(round(target_y)), settle=False)[0]
        )
        self._move_plan = {
            "spec": spec.name,
            "start_x": start_x,
            "start_y": start_y,
            "target_x": target_x,
            "target_y": target_y,
            "last_x": start_x,
            "last_y": start_y,
            "loops": loops,
            "frames_per_loop": frames_per_loop,
            "total_frames": frames_per_loop * loops,
            "curve": curve,
            "duration": float(move_duration),
            "started_at": time.monotonic(),
            "blocked_since": None,
        }
        self._move_loop = 0
        self._move_last_frame = -1
        self._move_timer.start()
        # 漫游是活跃动画：从静息态直接起走时立刻回到全速（不等 1Hz 检查）。
        self._apply_idle_divisor(self._idle_low_fps_allowed())

    def _step_walk_delta(self, step_dx: float, step_dy: float) -> tuple[float, float, bool]:
        """增量步进位置：多宠且开启碰撞时走 ``PetManager.resolve_walk_step`` 减速推动。"""
        if abs(step_dx) < 1e-9 and abs(step_dy) < 1e-9:
            return 0.0, 0.0, False
        manager = getattr(self.host, "pets", None)
        if (
            manager is not None
            and callable(getattr(manager, "resolve_walk_step", None))
            and bool(self.config.get("collision_enabled", True))
            and len(getattr(manager, "windows", ())) >= 2
        ):
            return manager.resolve_walk_step(self, step_dx, step_dy)
        rem = getattr(self, "_walk_local_residual", None)
        if rem is None:
            rem = [0.0, 0.0]
            self._walk_local_residual = rem
        tx = rem[0] + float(step_dx)
        ty = rem[1] + float(step_dy)
        ix = int(round(tx))
        iy = int(round(ty))
        rem[0] = tx - ix
        rem[1] = ty - iy
        if ix == 0 and iy == 0:
            return 0.0, 0.0, False
        bx, by = self.x(), self.y()
        nx, ny = self._clamp_position(bx + ix, by + iy)
        adx, ady = nx - bx, ny - by
        if (nx, ny) != (bx, by):
            self.move(nx, ny)
        blocked = (ix != 0 and adx == 0) or (iy != 0 and ady == 0)
        return float(adx), float(ady), blocked

    def _handle_walk_progress(self, plan: dict, adx: float, ady: float, blocked: bool) -> None:
        if blocked and abs(adx) < 0.5 and abs(ady) < 0.5:
            now = time.monotonic()
            since = plan.get("blocked_since")
            if since is None:
                plan["blocked_since"] = now
            elif now - float(since) >= 0.45 and not plan.get("guided"):
                # 连续受阻（顶住锁定宠/屏边/迎面重宠）：自然收口回待机，绝不卡死。
                self.abort_move_plan()
        else:
            plan["blocked_since"] = None

    def _tick_move(self) -> None:
        plan = self._move_plan
        if plan is None or not self.isVisible():
            self._move_timer.stop()
            return
        if self._clip is None and not plan.get("wall_clock"):
            self._move_timer.stop()
            return
        duration = float(plan.get("duration") or 0.0)
        started = float(plan.get("started_at") or 0.0)
        if duration <= 0.0 or started <= 0.0:
            return
        elapsed = time.monotonic() - started
        if plan.get("wall_clock") and elapsed >= duration:
            self._finish_move()
            return
        if elapsed > duration * 2.0 + 1.0:
            # 帧回调断流（解码停摆/队列空转）：别让宠物永久停在走动姿态，
            # 也别让 `maybe_enter()` 再也不被调用（审计 AUD-33）。
            self._finish_move()
            return
        if not plan.get("wall_clock") and int(plan.get("frames_per_loop") or 1) > 1:
            return
        # 冷 meta / 无 move 素材回退：按墙钟增量推进。
        progress = min(1.0, max(0.0, elapsed / duration))
        start_x = float(plan.get("start_x") or 0.0)
        start_y = float(plan.get("start_y") or 0.0)
        target_x = float(plan.get("target_x") or start_x)
        target_y = float(plan.get("target_y") or start_y)
        x = start_x + (target_x - start_x) * progress
        y = start_y + (target_y - start_y) * progress
        if "last_x" not in plan:
            step_dx = x - float(self.x())
            step_dy = y - float(self.y())
        else:
            step_dx = x - float(plan["last_x"])
            step_dy = y - float(plan["last_y"])
        plan["last_x"], plan["last_y"] = x, y
        adx, ady, blocked = self._step_walk_delta(step_dx, step_dy)
        self._handle_walk_progress(plan, adx, ady, blocked)

    def _cancel_move_plan(self) -> None:
        plan = self._move_plan
        self._move_timer.stop()
        self._move_plan = None
        self._move_loop = 0
        self._move_last_frame = -1
        if plan is not None:
            on_cancelled = plan.get("on_cancelled")
            if callable(on_cancelled):
                plan["on_cancelled"] = None
                on_cancelled()

    def shift_move_plan(self, dx: float, dy: float) -> None:
        """碰撞分离把宠物推开后，把移动计划整体平移，继续走而不是被拉回原位。"""
        plan = self._move_plan
        if plan is None:
            return
        if not dx and not dy:
            return
        plan["start_x"] = float(plan.get("start_x") or 0.0) + dx
        plan["start_y"] = float(plan.get("start_y") or 0.0) + dy
        plan["target_x"] = float(plan.get("target_x") or 0.0) + dx
        plan["target_y"] = float(plan.get("target_y") or 0.0) + dy
        if "last_x" in plan:
            plan["last_x"] = float(plan["last_x"]) + dx
        if "last_y" in plan:
            plan["last_y"] = float(plan["last_y"]) + dy

    def abort_move_plan(self) -> None:
        """撞上探头宠物等「不能再往前走」的场合：清计划并回待机。"""
        self._cancel_move_plan()
        if self._action_kind == KIND_MOVE:
            self._play_idle()

    def _advance_move_from_frame(self) -> None:
        plan = self._move_plan
        clip = self._clip
        if plan is None or clip is None or plan.get("wall_clock"):
            return
        frame = clip.current_frame_number()
        per_loop = max(1, int(plan.get("frames_per_loop") or 1))
        if frame < self._move_last_frame:
            self._move_loop += 1
        self._move_last_frame = frame
        if self._move_loop >= int(plan.get("loops") or 1):
            self._finish_move()
            return
        frames_elapsed = self._move_loop * per_loop + frame
        x, y = move_position_at_frame(plan, frames_elapsed)
        last_x = float(plan.get("last_x", plan.get("start_x") or self.x()))
        last_y = float(plan.get("last_y", plan.get("start_y") or self.y()))
        plan["last_x"], plan["last_y"] = x, y
        adx, ady, blocked = self._step_walk_delta(x - last_x, y - last_y)
        if self._move_plan is plan:
            self._handle_walk_progress(plan, adx, ady, blocked)

    def _finish_move(self) -> None:
        plan = self._move_plan
        if plan is None:
            return
        # 不再无条件瞬移到旧 target_x（会被穿模）；仅在未受阻时补完末帧小余量。
        if plan.get("blocked_since") is None:
            last_x = float(plan.get("last_x", self.x()))
            last_y = float(plan.get("last_y", self.y()))
            rem_x = float(plan.get("target_x", last_x)) - last_x
            rem_y = float(plan.get("target_y", last_y)) - last_y
            if abs(rem_x) <= 24.0 and abs(rem_y) <= 24.0:
                self._step_walk_delta(rem_x, rem_y)
        final_facing = plan.get("final_facing")
        on_arrived = plan.get("on_arrived")
        # 正常到达不触发 on_cancelled。
        plan["on_cancelled"] = None
        self._cancel_move_plan()
        if final_facing in ("left", "right"):
            self.state.facing = str(final_facing)
            self.update()
        if callable(on_arrived):
            on_arrived()
        else:
            self._edge_probe.maybe_enter()

    def _clamp_position(self, x: int, y: int, *, settle: bool = True) -> tuple[int, int]:
        """位置出口：先屏幕钳制，再岛墙钳制。

        岛墙（``host.island_field``）挂在这里而不是 tick 里：拖拽/漫游/碰撞分离/
        缩放/换屏全都经过它，和屏幕边界同语义——没有采样间隙就没有「钻进→被弹→
        再钻回」的抽搐。宿主没装灵动岛时是一个 ``getattr`` 的距离，行为逐像素不变。

        ``settle=False`` 只算几何、不结算（不算接近速度、不写速度、不清移动计划）：
        发起漫游时先钳一次 60–240px 外的**目标点**，那不是「桌宠移动到这里」。
        """
        x, y = self._clamp_to_screen(x, y)
        field = getattr(self.host, "island_field", None)
        if field is not None:
            x, y = field.clamp(self, x, y, settle=settle)
        return x, y

    def _clamp_to_screen(self, x: int, y: int) -> tuple[int, int]:
        if self._layout is None:
            return x, y
        width, height = self.width(), self.height()
        if bool(self.config.get("multi_screen")):
            return clamp_to_screens(
                x, y, width, height, self._layout.rects(), self._body_local
            )
        name = self.config.get("screen_name")
        screen = self._layout.by_name(name) if name else None
        if screen is None:
            screen = self._layout.by_name(self._layout.primary)
        if screen is None and self._layout.screens:
            # 某些平台/离屏后端的屏幕名为空串，by_name 永远命中不到；退回第一块屏。
            screen = screen_mod.screen_for_rect(
                (x, y, width, height), self._layout
            ) or self._layout.screens[0]
        if screen is None:
            return x, y
        return clamp_to_screen(x, y, screen.rect, self._body_local)

    def _restore_geometry(self, *, persist: bool = True) -> None:
        self._layout = screen_mod.snapshot_from_qt()
        saved = (self.config.get("positions") or {}).get(self.character_id) or {}
        state = ScreenState(
            screen_name=saved.get("screen_name") or self.config.get("screen_name"),
            rx=saved.get("rx") if saved.get("rx") is not None else self.config.get("rx"),
            ry=saved.get("ry") if saved.get("ry") is not None else self.config.get("ry"),
            body_rx=saved.get("body_rx")
            if saved.get("body_rx") is not None
            else self.config.get("body_rx"),
            body_ry=saved.get("body_ry")
            if saved.get("body_ry") is not None
            else self.config.get("body_ry"),
            pos_x=saved.get("pos_x") if saved.get("pos_x") is not None else self.config.get("pos_x"),
            pos_y=saved.get("pos_y") if saved.get("pos_y") is not None else self.config.get("pos_y"),
        )
        x, y, name = screen_mod.restore_position(
            state,
            self._layout,
            self.width(),
            self.height(),
            body_local=self._body_local,
        )
        self.move(x, y)
        self._remember_geometry(name, persist=persist)

    def _remember_geometry(self, screen_name: str | None = None, *, persist: bool = True) -> None:
        if self._layout is None:
            return
        self._layout = screen_mod.snapshot_from_qt()
        name = screen_name or self.config.get("screen_name")
        screen = self._layout.by_name(name) if name else None
        if screen is None:
            screen = screen_mod.screen_for_rect(self.body_rect(), self._layout)
        if screen is None:
            return
        rx, ry = screen_mod.position_ratio(
            self.x(), self.y(), self.width(), self.height(), screen
        )
        body_rx, body_ry = body_position_ratio(
            self.x(),
            self.y(),
            self.width(),
            self.height(),
            screen.rect,
            self._body_local,
        )
        entry = {
            "screen_name": screen.name,
            "rx": rx,
            "ry": ry,
            "body_rx": body_rx,
            "body_ry": body_ry,
            "pos_x": self.x(),
            "pos_y": self.y(),
        }
        positions = dict(self.config.get("positions") or {})
        if self.character_id:
            positions[self.character_id] = dict(entry)
        self.config.data.update(entry)
        self.config.data["positions"] = positions
        if persist:
            self.config.save()

    def handle_screens_changed(self) -> None:
        self._edge_probe.cancel("screens", restore=True)
        if self._layout is None:
            return
        current = screen_mod.snapshot_from_qt()
        state = ScreenState(
            screen_name=self.config.get("screen_name"),
            rx=self.config.get("rx"),
            ry=self.config.get("ry"),
            body_rx=self.config.get("body_rx"),
            body_ry=self.config.get("body_ry"),
            pos_x=self.x(),
            pos_y=self.y(),
        )
        migrated = screen_mod.migrate_layout(
            self._layout,
            current,
            state,
            self.width(),
            self.height(),
            body_local=self._body_local,
        )
        self._layout = current
        if migrated is not None:
            x, y, name = migrated
            self.move(x, y)
            self._remember_geometry(name)
            self.say("显示器布局改变了，我把位置重新放到可见区域了。")
        else:
            x, y = self._clamp_position(self.x(), self.y())
            self.move(x, y)
            self._remember_geometry()

    def set_scale(self, scale: float, *, persist: bool = True) -> None:
        self._edge_probe.cancel("scale", restore=True)
        self._cancel_move_plan()
        self.slingshot.cancel()
        self.effects.reset()
        center = self.frameGeometry().center()
        self.state.set_scale(scale)
        self._update_body_local()
        width, height = content_size(self.state.scale)
        self.setFixedSize(width, height)
        self.move(center.x() - width // 2, center.y() - height // 2)
        x, y = self._clamp_position(self.x(), self.y())
        self.move(x, y)
        self.config.set("scale", self.state.scale)
        if persist:
            self.config.save()
        self._remember_geometry(persist=persist)
        self._on_frame(0)
        if self.bubble.isVisible():
            self.bubble.reposition(self.bubble_anchor_rect())

    def set_click_through(self, value: bool, *, persist: bool = True) -> None:
        self._head_pat_tracker.reset()
        self.click_through = bool(value)
        self.config.set("click_through", self.click_through)
        if persist:
            self.config.save()
        self._apply_click_through()

    def toggle_click_through(self) -> None:
        self.set_click_through(not self.click_through)

    def _apply_click_through(self) -> None:
        self._cancel_pointer_holds()
        if sys.platform != "win32":
            controller = self._input_controller
            if controller is not None and getattr(controller, "available", True):
                controller.refresh()
            else:
                # setWindowFlag hides native widgets: preserve visibility for
                # the rectangular fallback and its tray-based recovery path.
                visible = self.isVisible()
                self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, self.click_through)
                if visible:
                    self.show()
            return
        # Windows：穿透模式也不再整窗挂 WS_EX_TRANSPARENT，否则右键会被一起放走。
        # 逐像素轮询保留，只由「透明像素」决定是否穿透。
        apply_click_through(self, False)
        if os.name == "nt" and self._input_controller is None:
            self._input_controller = PerPixelInputController(self, self.is_transparent_at)

    def set_always_on_top(self, value: bool, *, persist: bool = True) -> None:
        self.always_on_top = bool(value)
        self.config.set("always_on_top", self.always_on_top)
        if persist:
            self.config.save()
        if self.stream_capture_mode and os.name == "nt":
            # 直播窗只改 Z 序：setWindowFlags 会重建 HWND，OBS 窗口源会掉。
            try:
                set_topmost(int(self.winId()), self.always_on_top)
            except Exception:
                self._apply_flags()
            self.bubble.set_host_on_top(self.always_on_top)
            return
        self._apply_flags()

    def toggle_always_on_top(self) -> None:
        self.set_always_on_top(not self.always_on_top)

    def set_stream_capture_mode(
        self, value: bool, *, keycolor: bool | None = None, persist: bool = True
    ) -> None:
        """直播捕获兼容：普通顶层窗口 / 色键窗口，气泡同步跟随。"""
        old_keycolor = self.stream_capture_keycolor
        self.stream_capture_mode = bool(value)
        if keycolor is not None:
            self.stream_capture_keycolor = bool(keycolor)
        if self.stream_capture_keycolor:
            self.stream_capture_mode = True
        self.config.set("stream_capture_keycolor", self.stream_capture_keycolor)
        self.config.set("stream_capture_mode", self.stream_capture_mode)
        if persist:
            self.config.save()
        # 分层/不透明属性只能在原生窗口重建时可靠切换。**同 flags 的
        # setWindowFlags 不会重建 HWND**（Qt 会复用），必须显式 destroy。
        keycolor_changed = old_keycolor != self.stream_capture_keycolor
        self.setAttribute(
            Qt.WidgetAttribute.WA_TranslucentBackground,
            not (self.stream_capture_mode and self.stream_capture_keycolor),
        )
        self._apply_flags()
        if keycolor_changed:
            self._recreate_native_window()
        self._apply_native_style()
        self.bubble.set_stream_mode(
            self.stream_capture_mode,
            keycolor=self.stream_capture_keycolor,
            key_color=self.stream_key_color.name(),
        )
        if self.isVisible():
            self.show()
            self.update()
        if (
            self.stream_capture_keycolor
            and not old_keycolor
            and self.stream_capture_mode
        ):
            self.say("直播色键已开启；OBS 需要重新选一次窗口源。", 5000)

    def set_stream_key_color(self, value: str, *, persist: bool = True) -> None:
        color = QColor(str(value or "").strip())
        if not color.isValid():
            color = QColor("#00FF00")
        self.stream_key_color = color
        self.config.set("stream_key_color", color.name().upper())
        if persist:
            self.config.save()
        if self.stream_capture_mode and self.stream_capture_keycolor:
            self.update()
        self.bubble.set_stream_mode(
            self.stream_capture_mode,
            keycolor=self.stream_capture_keycolor,
            key_color=self.stream_key_color.name(),
        )

    def toggle_hidden(self) -> None:
        self.set_visible(not self.isVisible())

    def set_visible(self, visible: bool) -> None:
        if bool(visible) == self.isVisible():
            return
        if not visible:
            self._head_pat_tracker.reset()
            self._cancel_keyboard_drive()
            self._cancel_pointer_holds()
            self._notify_social_interrupted("hidden")
            if self._input_controller is not None:
                self._input_controller.stop()
            self._edge_probe.pause()
            self._stop_clip()
            self._cancel_say_sequence()
            self.bubble.hide()
            self.hide()
            self._sync_host_pet_visibility()
            return
        self.show()
        self._note_activity()
        if self._input_controller is not None and not self._paused_for_session:
            self._input_controller.resume()
        if not self._paused_for_session:
            self._edge_probe.resume()
        # 右键菜单开着的时候不许把桌宠抬到菜单上面（菜单会话期间层级归菜单）。
        if not menu_open():
            window_policy.raise_passive(self)
        if self._paused_for_session:
            return
        if self._action_kind is not None and self._clip is not None:
            self._clip.start()
        else:
            self._play_idle()
        self._sync_host_pet_visibility()

    def pause_animation(self) -> None:
        """锁屏/睡眠：停播放节拍与位移动画（保留当前帧），解锁后原地续播。"""
        self._cancel_keyboard_drive()
        self._paused_for_session = True
        self._cancel_pointer_holds()
        self._move_timer.stop()
        if self._input_controller is not None:
            self._input_controller.stop()
        self._edge_probe.pause()
        if self._clip is not None:
            self._clip.pause()

    def resume_animation(self) -> None:
        """锁屏/睡眠结束：续播当前帧，不回到第 0 帧。"""
        self._paused_for_session = False
        if not self.isVisible():
            return
        if self._clip is not None:
            self._clip.resume()
        if self._input_controller is not None:
            self._input_controller.resume()
        self._edge_probe.resume()
        if self._move_plan is not None and not self._move_timer.isActive():
            self._move_timer.start()

    @property
    def pet_state(self) -> str:
        return self._pet_state.name if self._pet_state else ""

    @property
    def bubble_state_key(self) -> str:
        """手动状态在短暂交互期间保留。自动工作只跟随真实的工作动画。"""
        if self._pet_state is not None:
            segment = action_loop(self._pet_state)
            if segment is not None:
                return segment.kind
        if self._action_kind == "work" and self._work_lock_active() and not self._releasing:
            return "work"
        return ""

    def pet_state_options(self) -> list[tuple[str, str]]:
        """只列本角色已校准且允许手动播放的动作，菜单与设置共用。"""
        policy = self._animation_policy()
        choices = {}
        for spec in self.catalog.animations:
            segment = action_loop(spec)
            if segment and segment.kind in STATE_LABELS and policy.manual_allowed(spec):
                choices.setdefault(segment.kind, spec.name)
        return [(choices[k], label) for k, label in STATE_LABELS.items() if k in choices]

    def _state_allowed(self) -> bool:
        return self._pet_state is not None and self._animation_policy().manual_allowed(self._pet_state)

    def _resume_pet_state(self) -> bool:
        if self._pet_state is None or self._paused_for_session or self.dragging or self.motion.thrown:
            return False
        if self._effects_lock_active() or self._behavior_hold_owner is not None:
            return False
        if not self._state_allowed():
            self._pet_state = None
            self.pet_state_changed.emit()
            return False
        if self._action_kind != "state" or self.state.current is not self._pet_state or self._clip is None:
            self._play_spec(self._pet_state, "state")
        return True

    def set_pet_state(self, name: str) -> bool:
        """本次会话按宠锁定。空名称解除，收尾后再判断 AI 是否仍在工作。"""
        if not name:
            if self._pet_state is None:
                return True
            self._pet_state = None
            self.pet_state_changed.emit()
            if self._action_kind == "state" and self._segment:
                self._release_segment(self._segment.kind)
            return True
        if name not in dict(self.pet_state_options()):
            return False
        spec = next(s for s in self.catalog.animations if s.name == name and action_loop(s))
        if self._paused_for_session or self.dragging or self.motion.thrown or not self.isVisible():
            return False
        clip = self.library.clip_for(spec)
        if clip is None or clip.frame_count != action_loop(spec).frames:
            return False
        self._notify_social_interrupted("state")
        self._cancel_animation_gap()
        self._edge_probe.cancel("state", restore=True)
        self._note_activity()
        if self._pet_state is spec and self._action_kind == "state" and self._clip is clip:
            return True
        self._pet_state = spec
        if self.state.current is spec and self._segment and self._action_kind == "work":
            # AI 自动工作转为手动工作，沿用正在显示的帧。
            self._action_kind = "state"
            self._releasing = False
            self._advance_segment(clip.current_frame_number())
        else:
            self._play_spec(spec, "state")
        self.pet_state_changed.emit()
        return True

    def set_work_state(self, state: str) -> None:
        """AI/DSH 工作状态；working 时锁到 work 组，结束/出错后恢复行为链。"""
        state = str(state or "idle").strip().lower()
        if state not in {"working", "done", "error", "idle", "attention", "waiting"}:
            state = "idle"
        if state == self._work_state:
            return
        was_locked = self._work_lock_active()
        self._work_state = state
        locked = self._work_lock_active()
        if locked and not was_locked:
            self._notify_social_interrupted("work")
            self._enter_work_animation()
        elif was_locked and not locked:
            self._leave_work_animation()

    def _work_lock_active(self) -> bool:
        if not bool(self.config.get("work_animations_only", True)):
            return False
        if self._pet_state is not None or self._work_state != "working":
            return False
        return not (
            self._paused_for_session
            or self.dragging
            or self.motion.thrown
            or self._effects_lock_active()
        )

    def _work_spec(self):
        policy = self._animation_policy()
        specs = policy.filter_auto(self.catalog.specs_for(GraphType.WORK))
        for spec in specs:
            if action_loop(spec) is not None:
                return spec
        if specs:
            loops = [spec for spec in specs if spec.animat is AnimatType.B_LOOP]
            return self.director.rng.choice(loops or specs)
        # 随包「写代码」仍保留原随机/手动分类，只在工作锁下借用其已校准帧序列。
        typing = self.catalog.find("写代码", AnimatType.SINGLE)
        if typing and action_loop(typing) and policy.manual_allowed(typing):
            if not {"work", "random", typing.name} & (policy.auto_off | policy.blocked):
                return typing
        return None

    def _enter_work_animation(self) -> None:
        spec = self._work_spec()
        if spec is None:
            # 没有可用素材时保持待机。
            if self._action_kind not in (None, "idle", "work"):
                self._play_idle()
            logger.info("work animation lock: character has no work clips")
            return
        self._play_spec(spec, "work")

    def _leave_work_animation(self) -> None:
        if self._release_segment("work"):
            return
        if self._action_kind in (None, "idle", "work"):
            self._roll_next()

    @property
    def keyboard_drive_active(self) -> bool:
        host = getattr(self, "host", None)
        return getattr(host, "keyboard_drive_target", None) is self

    def toggle_keyboard_drive(self) -> None:
        toggle = getattr(self.host, "toggle_keyboard_drive", None)
        if callable(toggle):
            toggle(self)

    def drive_keyboard(self, directions) -> None:
        # UI 16ms 表每拍调用；空集合 = 松手。
        keys = set(directions or ())
        if not keys:
            if self._drive_active and self._drive_holding:
                self._release_keyboard_drive()
            return
        if (
            not self.isVisible()
            or self._paused_for_session
            or self.dragging
            or self.motion.thrown
        ):
            if self._drive_active:
                self._cancel_keyboard_drive()
            return
        # 按住方向键是用户交互：重置 30s 闲置计时，松手后的待机不会立刻掉到半速。
        self._note_activity()
        dx = (1.0 if "right" in keys else 0.0) - (1.0 if "left" in keys else 0.0)
        dy = (1.0 if "down" in keys else 0.0) - (1.0 if "up" in keys else 0.0)
        if dx == 0.0 and dy == 0.0:
            return
        if (
            not self._drive_active
            or self._drive_releasing
            or (dx, dy) != self._drive_direction
        ):
            # 收尾段里再按同方向也要重新起跑：只置 _drive_holding 会卡在
            # 「趴地播完 → 整套重播 → 原地不动」。
            self._start_keyboard_drive(dx, dy)
        if self._drive_active:
            self._drive_holding = True

    def _start_keyboard_drive(self, dx: float, dy: float) -> None:
        spec = self._keyboard_move_spec()
        if spec is None or self.character is None:
            return
        self._cancel_animation_gap()
        self._cancel_move_plan()
        if self.probe_active:
            self._edge_probe.cancel("keyboard_drive", restore=True)
        if dx > 0.0:
            self.state.facing = "right"
        elif dx < 0.0:
            self.state.facing = "left"
        self._pending_flip = False
        self._cancel_keyboard_drive(play_idle=False)
        self._play_spec(spec, "drive")
        clip = self._clip
        if clip is None or self._action_kind != "drive":
            # 工作锁等闸门把生态位抢走时，不能假装键盘驱动还在走。
            self._cancel_keyboard_drive()
            return
        curve = (self.character.move_curves or {}).get(spec.name)
        override = (self.character.move_segments or {}).get(spec.name)
        segments = move_segments(curve, clip.frame_count, override)
        jump_ok = clip.jump_to_frame(segments.loop_start) if segments.loop_start else True
        if not jump_ok:
            # 该后端不支持随机跳帧：退回整段循环，不假装能跳过前摇。
            segments = move_segments(None, max(1, clip.frame_count))
            curve = None
        stride_px = stride_for(spec, self.character.move_strides) * self.state.scale
        plan = build_drive_plan(
            segments=segments,
            curve=curve,
            direction=(dx, dy),
            stride=stride_px,
            start_x=float(self.x()),
            start_y=float(self.y()),
        )
        if not plan:
            self._cancel_keyboard_drive()
            return
        self._drive_spec = spec
        self._drive_segments = segments
        self._drive_curve = curve
        self._drive_plan = plan
        self._drive_frames = 0
        self._drive_direction = (dx, dy)
        self._drive_active = True
        self._drive_releasing = False
        self._drive_holding = True
        # 键盘移动是活跃动画：静息 30 秒后起走也要立刻回全速。
        self._apply_idle_divisor(self._idle_low_fps_allowed())
        self.update()

    def _advance_keyboard_drive(self) -> bool:
        """推进一帧；返回 True 表示这一拍已跳回 loop_start（由嵌套回调渲染）。

        圈末帧（``loop_end``）必须先画出来再回绕：在它之前的这一拍只推进位置，
        下一拍读到 ``loop_end + 1`` 时才跳回 ``loop_start``。否则循环段最后一帧
        永远看不到，接缝还会把 ``loop_start`` 连画两次。
        """
        if self._drive_jumping:
            return False
        if not self._drive_active or self._drive_releasing:
            return False
        clip = self._clip
        segments = self._drive_segments
        if clip is None or segments is None or not self._drive_plan:
            return False
        frame = clip.current_frame_number()
        if frame < segments.loop_start:
            # 前摇/重新起播：不推进位移，只把画面拉回循环段起点。
            self._drive_jumping = True
            try:
                clip.jump_to_frame(segments.loop_start)
            finally:
                self._drive_jumping = False
            return True
        # 圈末之后的这一拍就是下一圈的第 0 帧（jump 会同步渲染 loop_start），
        # 所以先计数/推进再回绕；否则每圈少走 1 帧（48/49 ≈ 1.7% 的脚底打滑）。
        self._drive_frames += 1
        prev_x, prev_y = drive_position_at_frame(self._drive_plan, self._drive_frames - 1)
        x, y = drive_position_at_frame(self._drive_plan, self._drive_frames)
        manager = getattr(self.host, "pets", None)
        if (
            manager is not None
            and callable(getattr(manager, "resolve_walk_step", None))
            and bool(self.config.get("collision_enabled", True))
            and len(getattr(manager, "windows", ())) >= 2
        ):
            manager.resolve_walk_step(self, x - prev_x, y - prev_y)
        else:
            cx, cy = self._clamp_position(int(round(x)), int(round(y)), settle=False)
            if (cx, cy) != (self.x(), self.y()):
                # 贴边按住方向键时坐标不变；重复 SetWindowPos 只会整窗重绘。
                self.move(cx, cy)
        if frame > segments.loop_end:
            self._drive_jumping = True
            try:
                clip.jump_to_frame(segments.loop_start)
            finally:
                self._drive_jumping = False
            return True
        return False

    def _release_keyboard_drive(self) -> None:
        self._drive_holding = False
        if not self._drive_active:
            return
        self._drive_releasing = True
        clip = self._clip
        segments = self._drive_segments
        if clip is not None and segments is not None and segments.has_recovery:
            if clip.jump_to_frame(segments.loop_end + 1):
                return
        self._finish_keyboard_drive()

    def _finish_keyboard_drive(self) -> None:
        self._cancel_keyboard_drive(play_idle=False)
        self._play_idle()

    def _cancel_keyboard_drive(self, *, play_idle: bool = False) -> None:
        was_active = self._drive_active
        self._drive_active = False
        self._drive_holding = False
        self._drive_releasing = False
        self._drive_spec = None
        self._drive_segments = None
        self._drive_curve = None
        self._drive_plan = {}
        self._drive_frames = 0
        self._drive_direction = (0.0, 0.0)
        if was_active and play_idle:
            self._play_idle()

    def _keyboard_move_spec(self):
        specs = [
            spec
            for spec in self.catalog.specs_for(GraphType.MOVE)
            if spec.locate != "in_place" and spec.animat is AnimatType.B_LOOP
        ]
        if specs:
            return specs[0]
        specs = [
            spec
            for spec in self.catalog.specs_for(GraphType.MOVE)
            if spec.locate != "in_place"
        ]
        return specs[0] if specs else None

    def _sync_host_pet_visibility(self) -> None:
        """显隐是四条路（快捷键/托盘全部/托盘逐宠/右键隐藏）共用的收口点。

        灵动岛的「隐藏」态由宠物可见性派生，任何一个入口改了可见性都要通知它；
        host 没有这个钩子（测试替身）时静默。
        """
        sync = getattr(self.host, "_sync_island_pet_visible", None)
        if not callable(sync):
            return
        try:
            sync()
        except Exception:  # noqa: BLE001 - 状态点坏了不许挡住显隐
            logger.debug("island pet visibility failed", exc_info=True)

    def _rotation_angle(self) -> float:
        """画面旋转的唯一出处：探头 + 特效（击飞/黄金回旋）+ 拖动倾斜**相加**。

        paint、命中逆变换与输入修订都只读这里，任何新旋转通道都必须加进这一处
        （AGENTS：旋转不许互相覆盖）。
        """
        return (
            float(self._probe_angle)
            + float(self.effects.effect_angle())
            + self.effects.recovery_angle()
            + float(self.motion.lean_angle())
        )

    def _unrotated_point(self, local: QPoint) -> QPoint:
        angle = self._rotation_angle()
        if abs(angle) < 1e-6:
            return local
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        radians = math.radians(-angle)
        dx = local.x() - cx
        dy = local.y() - cy
        return QPoint(
            int(round(cx + dx * math.cos(radians) - dy * math.sin(radians))),
            int(round(cy + dx * math.sin(radians) + dy * math.cos(radians))),
        )

    def _unsquash_point(self, local: QPoint) -> QPoint | None:
        if not self.effects.squash_active:
            return local
        x, y, width, height = self.effects.squash_rect()
        if width <= 0 or height <= 0:
            return None
        if not (x <= local.x() < x + width and y <= local.y() < y + height):
            return None
        return QPoint(
            int((local.x() - x) * self.width() / width),
            int((local.y() - y) * self.height() / height),
        )

    def is_transparent_at(self, local: QPoint) -> bool:
        image = self._image
        if image is None or image.isNull():
            return True
        if self.width() <= 0 or self.height() <= 0:
            return True
        # paintEvent 的合成是 R∘S（先旋转坐标系、再把整帧压进 Q 弹矩形），
        # 逆变换必须是 S⁻¹∘R⁻¹：先反旋转，再在**未旋转**的坐标系里反 Q 弹。
        # 顺序反了会让 Q 弹+旋转同时生效时点击偏移 5–20px（审计 AUD-34）。
        local = self._unrotated_point(local)
        unsquashed = self._unsquash_point(local)
        if unsquashed is None:
            return True
        local = unsquashed
        target = self._frame_base_rect()
        if target.width() <= 0 or target.height() <= 0 or not target.contains(local):
            return True
        x = local.x()
        if self._mirrored():
            # paintEvent 在 target 内做了水平翻转（朝右）；命中不跟着翻会把
            # 可见的身体判成透明 → 整窗被设成 WS_EX_TRANSPARENT，点击落到下层窗口。
            x = 2 * target.x() + target.width() - 1 - x
        ix = int((x - target.x()) * image.width() / target.width())
        iy = int((local.y() - target.y()) * image.height() / target.height())
        if not (0 <= ix < image.width() and 0 <= iy < image.height()):
            return True
        return image.pixelColor(ix, iy).alpha() < ALPHA_HIT_THRESHOLD

    def _frame_base_rect(self) -> QRect:
        """未应用 Q 弹时角色帧在窗口里的绘制矩形（命中测试的基准）。

        旧实现先 ``scaled(..., KeepAspectRatio)`` 再画到 (0,0)：宽高比与画布一致
        时就是整窗；不一致时保持比例、左上留白。这里用目标矩形复现同一语义，
        但不再每帧分配中间 pixmap。
        """
        width, height = self.width(), self.height()
        pixmap = self._pixmap
        if pixmap is None or pixmap.width() <= 0 or pixmap.height() <= 0:
            return QRect(0, 0, width, height)
        scale = min(width / pixmap.width(), height / pixmap.height())
        target_width = max(1, int(round(pixmap.width() * scale)))
        target_height = max(1, int(round(pixmap.height() * scale)))
        return QRect(0, 0, target_width, target_height)

    def _frame_target_rect(self) -> QRect:
        """角色帧的绘制矩形：Q 弹用 squash rect，否则用基准矩形。"""
        if self.effects.squash_active:
            x, y, width, height = self.effects.squash_rect()
            return QRect(x, y, width, height)
        return self._frame_base_rect()

    def paintEvent(self, _event) -> None:
        started = time.perf_counter_ns() if COST_STATS_ENABLED else 0
        painter = QPainter(self)
        # Explicitly clear the native surface on XWayland; never set a visual mask.
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(QWidget.rect(self), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.translate(self._draw_offset)
        self._paint_content(painter)
        painter.end()
        if COST_STATS_ENABLED and started:
            self._cost_paint_ns += time.perf_counter_ns() - started
            self._cost_paint_n += 1
        if os.name != "nt" and self._input_controller is not None:
            self._input_controller.refresh()

    def input_revision(self):
        image = self._image
        return (
            image.cacheKey() if image is not None else 0,
            self.width(), self.height(), QWidget.width(self), QWidget.height(self),
            self._draw_offset.x(), self._draw_offset.y(), float(self.devicePixelRatioF()),
            round(self._rotation_angle(), 1),
            self.effects.squash_rect() if self.effects.squash_active else None,
            self._mirrored(), self.click_through, self.dragging, self._press_global is not None,
            self.stream_capture_mode, self.stream_capture_keycolor,
        )

    def input_image(self):
        dpr = float(self.devicePixelRatioF()) or 1.0
        image = QImage(max(1, round(QWidget.width(self) * dpr)), max(1, round(QWidget.height(self) * dpr)), QImage.Format.Format_Alpha8)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.scale(dpr, dpr)
        painter.translate(self._draw_offset)
        self._paint_content(painter, input_only=True)
        painter.end()
        return image

    def _paint_content(self, painter, *, input_only=False) -> None:
        if self.stream_capture_mode and self.stream_capture_keycolor:
            painter.fillRect(self.rect(), self.stream_key_color)
        if self._pixmap is None:
            return
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        angle = self._rotation_angle()
        if abs(angle) >= 1e-6:
            center = QPointF(self.width() / 2.0, self.height() / 2.0)
            painter.translate(center)
            painter.rotate(angle)
            painter.translate(-center)
        # 镜像只作用于角色帧（旧实现是在 pixmap 上翻，现在改成绘制变换）；
        # 弹弓轨迹等叠加层保持旧语义：随旋转、不随镜像。
        target = self._frame_target_rect()
        painter.save()
        if self._mirrored():
            painter.translate(2 * target.x() + target.width(), 0)
            painter.scale(-1, 1)
        painter.drawPixmap(target, self._pixmap)
        painter.restore()
        if not input_only:
            self.effects.paint_impact(painter)
            self.slingshot.paint(painter)

    def _head_pat_is_busy(self) -> bool:
        return bool(
            not self.isVisible()
            or self.click_through
            or self.dragging
            or self.slingshot.aiming
            or self.motion.thrown
            or self._effects_lock_active()
            or self._action_kind not in (None, "idle")
        )

    def _head_pat_hit(self, local: QPoint) -> tuple[float, float, bool]:
        unsquashed = self._unsquash_point(local)
        if unsquashed is None:
            return float(local.x()), float(local.y()), False
        logical = self._unrotated_point(unsquashed)
        x, y, width, height = self._head_local or self._body_local
        inside = x <= logical.x() < x + width and y <= logical.y() < y + height
        if inside and self._image is not None and self.is_transparent_at(local):
            inside = False
        return float(logical.x()), float(logical.y()), inside

    def _head_pat_candidates(self):
        mode = str(self.config.get("head_pat_animation_mode") or HEAD_PAT_DEFAULT_MODE)
        names = self.config.get("head_pat_animation_names") or ()
        return head_pat_specs(
            getattr(self, "catalog", None), mode=mode, names=names
        )

    def _maybe_head_pat(self, position: QPointF) -> None:
        local = position.toPoint()
        x, y, inside = self._head_pat_hit(local)
        busy = self._head_pat_is_busy()
        policy = self._animation_policy()
        candidates = (
            ()
            if busy
            else tuple(
                spec
                for spec in self._head_pat_candidates()
                if policy.manual_allowed(spec)
            )
        )
        if not candidates and not busy:
            self._head_pat_tracker.reset()
            if not self._head_pat_no_spec_logged:
                logger.debug("head pat has no eligible animation for character %s", self.character_id)
                self._head_pat_no_spec_logged = True
            return
        self._head_pat_no_spec_logged = False
        triggered = self._head_pat_tracker.update(
            (x, y),
            inside_head=inside,
            now=time.monotonic(),
            eligible=bool(self.config.get("head_pat_enabled", True)) and not busy,
        )
        if not triggered:
            return
        chosen = choose_head_pat_spec(
            candidates,
            rng=self.director.rng,
            previous_name=self._head_pat_last_name,
        )
        if chosen is None:
            return
        self._head_pat_last_name = chosen.name
        self._cancel_animation_gap()
        self._cancel_move_plan()
        self._play_spec(chosen, "head_pat")

    def leaveEvent(self, event) -> None:
        self._head_pat_tracker.reset()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        event = self.logical_mouse_event(event)
        if event.button() == Qt.MouseButton.RightButton:
            self._right_context_delivered = False
        self._note_activity()
        self._head_pat_tracker.reset()
        self._last_cursor_local = event.position()
        if self.click_through:
            self._pass_through_press(event)
            return
        self._classic_press(event)

    def _classic_press(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._click_sound_pair.cancel(self._click_sound_token)
            self._click_sound_token = None
            if self.slingshot.maybe_enter(event.position(), event.position()):
                self._suppress_context_menu = True
                self._press_global = None
                self._press_pos = None
                event.accept()
                return
            return
        if event.button() == Qt.MouseButton.LeftButton:
            # 左键（弹弓发射/普通点击）之后紧跟的右键不再是「进瞄准那一下」。
            self._suppress_context_menu = False
            self._press_global = event.globalPosition().toPoint()
            self._press_pos = self.pos()
            self.dragging = False
            self._click_sound_pair.cancel(self._click_sound_token)
            self._click_sound_token = (
                self._click_sound_pair.begin()
                if bool(self.config.get("click_sound"))
                else None
            )

    def _pass_through_press(self, event) -> None:
        """穿透模式：左键等长按拖动，右键单击/长按菜单（只放走左键）。"""
        if event.button() == Qt.MouseButton.RightButton:
            self._click_sound_pair.cancel(self._click_sound_token)
            self._click_sound_token = None
            if self.slingshot.aiming:
                return
            action = self._pointer.right_press(dragging=self.dragging)
            if action is PointerAction.SLINGSHOT:
                if self.slingshot.maybe_enter(event.position(), event.position()):
                    self._suppress_context_menu = True
                    event.accept()
                return
            if action is PointerAction.PENDING:
                self._right_press_active = True
                self._right_menu_shown = False
                self._right_hold_timer.start()
                event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._suppress_context_menu = False
            self._press_global = event.globalPosition().toPoint()
            self._press_pos = self.pos()
            self.dragging = False
            self._left_press_active = True
            self._left_drag_armed = False
            self._click_sound_pair.cancel(self._click_sound_token)
            self._click_sound_token = None
            self._pointer.left_press()
            self._left_hold_timer.start()
            event.accept()

    def _drag_threshold(self) -> int:
        """拖拽阈值：不低于引擎常量，并跟随系统 ``SM_CXDRAG``（手抖的点击不算拖拽）。"""
        try:
            return max(int(DRAG_THRESHOLD), int(QApplication.startDragDistance()))
        except Exception:  # noqa: BLE001 - 无 QApplication 的测试替身退回常量
            return int(DRAG_THRESHOLD)

    def mouseMoveEvent(self, event) -> None:
        event = self.logical_mouse_event(event)
        self._last_cursor_local = event.position()
        if event.buttons():
            # 拖动/按住也算交互：按住不放时不该降帧。
            self._note_activity()
        if self.slingshot.aiming:
            self._head_pat_tracker.reset()
            self.slingshot.update(event.position())
            return
        self._maybe_head_pat(event.position())
        if self.click_through:
            if (
                self._left_press_active
                and self._left_drag_armed
                and self._press_global is not None
                and self._press_pos is not None
            ):
                delta = event.globalPosition().toPoint() - self._press_global
                x, y = self._clamp_position(
                    self._press_pos.x() + delta.x(), self._press_pos.y() + delta.y()
                )
                self.motion.drag_to(x, y)
                self._notify_stack("on_drag_move")
            return
        if self._press_global is None or self._press_pos is None:
            return
        delta = event.globalPosition().toPoint() - self._press_global
        if not self.dragging and delta.manhattanLength() < self._drag_threshold():
            return
        if not self.dragging:
            if bool(self.config.get("lock_position")):
                return
            if bool(self.config.get("shift_drag")) and not (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            ):
                return
            self._enter_drag()
        x, y = self._clamp_position(
            self._press_pos.x() + delta.x(), self._press_pos.y() + delta.y()
        )
        self.motion.drag_to(x, y)
        self._notify_stack("on_drag_move")

    def _enter_drag(self) -> None:
        """进入鼠标拖动状态；开启 ``drag_keep_animation`` 时不打断当前动画。"""
        self._head_pat_tracker.reset()
        self._cancel_keyboard_drive()
        self._notify_social_interrupted("drag")
        self.dragging = True
        self.state.dragging = True
        self._probe_drag_throw = self._edge_probe.on_drag_started()
        self._cancel_animation_gap()
        self._cancel_move_plan()
        self.motion.begin_drag(self.x(), self.y())
        self._notify_stack("on_drag_start")
        keep = bool(self.config.get("drag_keep_animation")) and not self._effects_lock_active()
        if keep and self._clip is not None:
            self._drag_kept_animation = True
            self._apply_idle_divisor(self._idle_low_fps_allowed())
            return
        self._drag_kept_animation = False
        spec = self._pick_manual(GraphType.RAISED_STATIC, AnimatType.SINGLE)
        if spec is not None:
            self._play_spec(spec, "drag")

    def _on_left_hold(self) -> None:
        """穿透模式的左键长按：越过阈值才开始拖动。"""
        if not self.click_through or not self._left_press_active:
            return
        if not (QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            self._cancel_left_press()
            return
        if bool(self.config.get("lock_position")):
            return
        if bool(self.config.get("shift_drag")) and not (
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            return
        if self._pointer.left_hold() is not PointerAction.DRAG:
            return
        self._left_drag_armed = True
        self._enter_drag()

    def _on_right_hold(self) -> None:
        """穿透模式的右键长按：弹出右键菜单，松手不再触发单击反馈。"""
        if not self.click_through or not self._right_press_active:
            return
        if not (QApplication.mouseButtons() & Qt.MouseButton.RightButton):
            self._cancel_right_press()
            return
        if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._cancel_right_press()
            return
        if self._pointer.right_hold() is not PointerAction.MENU:
            return
        # 菜单等松手再弹：右键仍按着时 exec() 会让菜单把这一次 release 当成
        # 选中/关闭动作（标准右键菜单也是松手才弹）。
        self._right_menu_armed = True
        self._right_hold_timer.stop()

    def _show_context_menu_at_cursor(self) -> None:
        menu = self.host.build_menu(self)
        if menu is None:
            self._right_menu_shown = False
            return
        self._suppress_context_menu = True
        try:
            show_context_menu(menu, QCursor.pos(), topmost=self.always_on_top)
        finally:
            self._right_menu_shown = False
            QTimer.singleShot(350, self, self._clear_suppress_context_menu)

    def _clear_suppress_context_menu(self) -> None:
        if not self.slingshot.suppresses_context_menu():
            self._suppress_context_menu = False

    def _right_click(self) -> None:
        if self.motion.thrown or self.effects.throw_egg_active:
            return
        if self._edge_probe.on_clicked():
            return
        self._on_click()

    def _cancel_left_press(self) -> None:
        self._left_hold_timer.stop()
        self._left_press_active = False
        self._left_drag_armed = False
        self._press_global = None
        self._press_pos = None
        self._pointer.left_release()

    def _cancel_right_press(self) -> None:
        self._right_hold_timer.stop()
        self._right_press_active = False
        self._right_menu_shown = False
        self._right_menu_armed = False
        self._pointer.right_cancel()

    def _cancel_pointer_holds(self) -> None:
        self._left_hold_timer.stop()
        self._right_hold_timer.stop()
        self._left_press_active = False
        self._left_drag_armed = False
        self._right_press_active = False
        self._right_menu_shown = False
        self._right_menu_armed = False
        self.dragging = False
        self.state.dragging = False
        self._drag_kept_animation = False
        self._press_global = None
        self._press_pos = None
        self._pointer.reset()

    def mouseReleaseEvent(self, event) -> None:
        self._head_pat_tracker.reset()
        if event.button() == Qt.MouseButton.RightButton:
            self._release_right_button()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self.click_through:
            self._release_pass_through_left()
            return
        probe_throw = self._probe_drag_throw
        self._probe_drag_throw = False
        if self.slingshot.aiming:
            self._launch_slingshot(probe_throw=probe_throw)
            return
        dragged = self.dragging
        self.dragging = False
        self.state.dragging = False
        self._press_global = None
        self._press_pos = None
        if dragged:
            self._finish_drag_release(probe_throw=probe_throw)
        elif self._edge_probe.on_clicked():
            self._click_sound_pair.cancel(self._click_sound_token)
            self._click_sound_token = None
            return
        else:
            token, self._click_sound_token = self._click_sound_token, None
            try:
                # 音效只是反馈：候选解析/播放失败都不许挡住 Q 弹、动画与气泡。
                self._click_sound_pair.cancel(token)
            except Exception:  # noqa: BLE001
                logger.debug("click sound token cancel failed", exc_info=True)
            self._on_click()

    def _release_right_button(self) -> None:
        if self.slingshot.aiming:
            self.slingshot.cancel()
            self._pointer.right_cancel()
            return
        if not self.click_through:
            if (sys.platform == "darwin" and not self._suppress_context_menu
                    and not getattr(self, "_right_context_delivered", False)):
                self._right_context_delivered = True
                self._show_context_menu_at_cursor()
            return
        self._right_hold_timer.stop()
        armed = self._right_menu_armed
        action = self._pointer.right_release()
        self._right_press_active = False
        self._right_menu_shown = False
        self._right_menu_armed = False
        if armed:
            if self.rect().contains(self.mapFromGlobal(QCursor.pos())):
                self._show_context_menu_at_cursor()
            return
        if action is PointerAction.CLICK:
            self._right_click()

    def _release_pass_through_left(self) -> None:
        self._left_hold_timer.stop()
        armed = self._left_drag_armed
        action = self._pointer.left_release()
        self._left_press_active = False
        self._left_drag_armed = False
        probe_throw = self._probe_drag_throw
        self._probe_drag_throw = False
        if self.slingshot.aiming:
            self._launch_slingshot(probe_throw=probe_throw)
            return
        if armed or self.dragging:
            self._finish_drag_release(probe_throw=probe_throw)
            return
        self.dragging = False
        self.state.dragging = False
        self._press_global = None
        self._press_pos = None
        self._click_sound_pair.cancel(self._click_sound_token)
        self._click_sound_token = None
        if action is PointerAction.FORWARD_CLICK:
            forward_left_click(self)

    def _launch_slingshot(self, *, probe_throw: bool) -> None:
        kept = self._drag_kept_animation
        launched = self.slingshot.launch()
        self.dragging = False
        self.state.dragging = False
        self._drag_kept_animation = False
        self._press_global = None
        self._press_pos = None
        self._remember_geometry()
        self._edge_probe.on_release(True)
        self._click_sound_pair.cancel(self._click_sound_token)
        self._click_sound_token = None
        if launched:
            if probe_throw:
                self.effects.arm_throw_egg()
            self._play_throw_animation()
        elif not kept:
            self._play_idle()

    def _finish_drag_release(self, *, probe_throw: bool) -> None:
        kept = self._drag_kept_animation
        self.dragging = False
        self.state.dragging = False
        self._press_global = None
        self._press_pos = None
        self._click_sound_pair.cancel(self._click_sound_token)
        self._click_sound_token = None
        if self._notify_stack("try_stack_drop"):
            # 落背/落顶成功：由 StackWorld 接管姿态，跳过松手自由落体/投掷。
            stop = getattr(self.motion, "stop", None)
            if callable(stop):
                stop()
            self._drag_kept_animation = False
            if not kept and not callable(stop):
                self._play_idle()
            self._remember_geometry()
            self._edge_probe.on_release(True)
            return
        # release() 会同步经 _begin_settle() -> _on_motion_stopped()：
        # 此时仍保留 _drag_kept_animation，让 _on_motion_stopped 不误切 idle。
        self.motion.release()
        self._drag_kept_animation = False
        if self.motion.thrown:
            if probe_throw:
                # 从探头姿态拖出去甩飞：同样开启头部跟随速度的旋转。
                self.effects.arm_throw_egg()
        elif not kept:
            self._play_idle()
        self._remember_geometry()
        self._edge_probe.on_release(True)

    def _play_throw_animation(self) -> None:
        spec = self._pick_manual(GraphType.RAISED_DYNAMIC, AnimatType.B_LOOP)
        if spec is None:
            spec = self._pick_manual(GraphType.RAISED_DYNAMIC, AnimatType.SINGLE)
        if spec is None:
            # 主分支回退到 drag 悬空素材；没有才回 idle。
            spec = self._pick_manual(GraphType.RAISED_STATIC, AnimatType.SINGLE)
        if spec is not None:
            flight = spec.graph is GraphType.RAISED_DYNAMIC or action_loop(spec) is not None
            self._play_spec(spec, "throw" if flight else "drag")
        else:
            self._play_idle()

    def _on_thrown(self) -> None:
        """进入抛掷接管态：停 gap/移动计划，绑定飞行（或拖拽）动画。"""
        self._drag_kept_animation = False
        self.effects.cancel_impact()
        self._notify_social_interrupted("thrown")
        self._cancel_animation_gap()
        self._cancel_move_plan()
        # 抛掷与 45° 探头是两套旋转：飞行期间必须退出探头，否则窗口斜着继续反弹。
        if self.probe_active:
            self._edge_probe.cancel("thrown", restore=False)
        self._play_throw_animation()

    def _on_click(self, *, sound_already_played: bool = False) -> None:
        self._note_activity()
        if self._notify_stack("on_pet_clicked"):
            return
        self._notify_social_interrupted("click")
        if self.motion.thrown or self.effects.throw_egg_active:
            # 主分支 on_sprite_clicked：非 normal 状态不消费点击。飞行中换素材
            # 会与 16ms 位移叠加成「两个位置的桌宠在闪」。
            logger.debug(
                "click ignored: thrown=%s throw_egg=%s",
                self.motion.thrown,
                self.effects.throw_egg_active,
            )
            return
        keep = bool(self.config.get("click_keep_animation")) and self._clip is not None
        if not keep:
            self._cancel_animation_gap()
            self._cancel_move_plan()
        if bool(self.config.get("golden_spin_on_click")):
            if bool(self.config.get("golden_spin_direct")):
                self.effects.start_spin(direct=True)
                serial = self._click_balance_serial
                if self._maybe_request_click_balance():
                    self._begin_click_talk_wait(
                        already_presented=self._click_balance_serial != serial
                    )
                else:
                    self._notify_click()
                return
            if keep:
                # 没有点击片段可等待，回旋作为叠加效果立即开始。
                self.effects.start_spin(direct=True)
            else:
                self.effects.arm_spin_after_click()
        if not bool(self.config.get("click_squash_enabled", True)):
            logger.debug("click squash disabled by click_squash_enabled")
        spec = None if keep else self._pick_manual(GraphType.TOUCH_BODY, AnimatType.SINGLE)
        if spec is not None:
            try:
                self._play_spec(spec, "click")
            except Exception:  # noqa: BLE001 - 素材后端失败不许吃掉 Q 弹
                logger.debug("click clip failed; keeping squash", exc_info=True)
        # 点击素材可能同步解码；Q 弹在切换之后再起表，保证 220ms 真的可见。
        # 起点在第一次绘制时才锚定（EffectController），点击台词/气泡再慢也抹不掉。
        self.effects.start_squash(int(self.config.get("click_squash_ms") or 220))
        if bool(self.config.get("click_sound")) and not sound_already_played:
            QTimer.singleShot(0, self._play_click_sound)
        serial = self._click_balance_serial
        if self._maybe_request_click_balance():
            # 余额气泡先冒；点击台词（点击监听者）等它收起后再通知。
            self._begin_click_talk_wait(
                already_presented=self._click_balance_serial != serial
            )
        else:
            self._notify_click()

    def _maybe_request_click_balance(self) -> bool:
        """按宠物配置异步请求余额；点击线程只提交请求，不执行网络 I/O。

        返回真表示「这次点击的反馈归余额气泡」——调用方据此把 ``_notify_click()``
        排到余额气泡收起之后（否则点击台词先闪一下、再被余额盖掉）。
        """
        if not bool(self.config.get("click_show_balance")):
            return False
        request = getattr(self.host, "request_balance", None)
        if not callable(request):
            # 宿主没有余额回调（子壳 / 测试替身）：点击台词照常立刻冒，与主分支
            # `callable(on_show_balance)` 的回落口径一致。
            return False
        try:
            request(self.slot, force=True)
        except Exception:  # noqa: BLE001 - 余额提示不能破坏点击动画
            logger.debug("click balance request failed", exc_info=True)
            return False
        return True

    def _begin_click_talk_wait(self, *, already_presented: bool = False) -> None:
        """排一次点击反馈：等余额气泡收起；连点只保留一条（跟着最后一次点击）。

        ``already_presented`` 用于缓存命中：余额气泡在 ``request()`` 里同步冒出来了
        （``presented`` 回调早于这里），此时直接进入「等它收起」。
        """
        self._click_talk_pending = True
        self._click_talk_waiting_close = bool(already_presented) and self.bubble.isVisible()
        self._click_talk_timer.start(int(self.CLICK_TALK_FALLBACK_MS))
        if already_presented and not self.bubble.isVisible():
            # 缓存路径但气泡被免打扰/隐藏拦掉了：没有可等的气泡，立刻放台词。
            self._flush_click_talk()

    def notify_click_balance_presented(self) -> None:
        """宿主把余额气泡（含失败原因那条）冒出来之后调用，接续点击台词。"""
        self._click_balance_serial += 1
        if not self._click_talk_pending:
            return
        if self.bubble.isVisible():
            # 等这一条收起：`SpeechBubble.closed` 由 hideEvent 发。
            self._click_talk_waiting_close = True
            return
        # 免打扰 / 窗口隐藏把气泡拦掉了：没有可等的气泡，立刻放台词。
        self._flush_click_talk()

    def _on_bubble_closed(self) -> None:
        if self._click_talk_pending and self._click_talk_waiting_close:
            self._flush_click_talk()

    def _flush_click_talk(self) -> None:
        if not self._click_talk_pending:
            return
        self._click_talk_pending = False
        self._click_talk_waiting_close = False
        self._click_talk_timer.stop()
        self._notify_click()

    def _play_click_sound(self) -> None:
        candidates = self._click_sound_candidates()
        chosen = choose_click_sound(candidates, rng=self.director.rng)
        if chosen is None:
            return
        self.sound.play(chosen)

    def show_easter_egg(self) -> bool:
        """彩蛋入口：默认用气泡显示图片，``easter_egg_display="window"`` 用弹窗。"""
        mode = str(self.config.get("easter_egg_display") or "bubble").strip().lower()
        if mode == "window":
            if self.easter.show():
                return True
            return self._show_easter_egg_in_bubble()
        if self._show_easter_egg_in_bubble():
            return True
        # 气泡失败（关掉了/目录为空/图片坏了）时交给弹窗路径报告原因。
        return bool(self.easter.show())

    def _show_easter_egg_in_bubble(self) -> bool:
        if not bool(self.config.get("easter_egg_enabled", True)):
            return False
        images = self.easter.images()
        if not images:
            return False
        image_path = self.easter.selected_image(images)
        if image_path is None:
            return False
        title = str(self.config.get("easter_egg_title") or DEFAULT_EASTER_EGG_TITLE)
        # 气泡已有点击关闭行为；hint 只用于独立彩蛋窗口，保持旧气泡文案契约。
        caption = title
        return self.show_image(
            image_path,
            caption,
            image_scale=self._image_scale_factor("easter_egg_image_scale"),
        )

    def _notify_click(self) -> None:
        for listener in tuple(self._click_listeners):
            try:
                listener(self)
            except Exception:
                logger.debug("click listener failed", exc_info=True)

    def add_click_listener(self, listener) -> None:
        if listener not in self._click_listeners:
            self._click_listeners.append(listener)

    def remove_click_listener(self, listener) -> None:
        if listener in self._click_listeners:
            self._click_listeners.remove(listener)

    def add_drop_listener(self, listener) -> None:
        if listener not in self._drop_listeners:
            self._drop_listeners.append(listener)

    def remove_drop_listener(self, listener) -> None:
        if listener in self._drop_listeners:
            self._drop_listeners.remove(listener)

    def _notify_drop(self, paths) -> None:
        for listener in tuple(self._drop_listeners):
            try:
                listener(paths)
            except Exception:
                logger.debug("drop listener failed", exc_info=True)

    def _on_motion_bounce(self) -> None:
        self.effects.start_squash(int(self.config.get("click_squash_ms") or 220))
        if bool(self.config.get("collision_sound")):
            self._play_click_sound()

    def squash(
        self,
        duration_ms: int = 0,
        bounces: int = 0,
        strength: float = 0.0,
    ) -> bool:
        """外部（音乐扩展「朋友的酒模式」）触发的压缩回弹。

        独立于 `click_squash_enabled`（用户关掉点击 Q 弹不代表关掉这个模式），
        但仍沿用 `click_squash_*` 的时长/次数/强度；接管态（拖拽/抛掷/探头/
        击飞）不叠加第二套形变。
        """
        if self.dragging or self.motion.thrown or self.probe_active:
            return False
        if bool(getattr(self.effects, "throw_egg_active", False)):
            return False
        self.effects.start_squash(
            int(duration_ms) or None,
            force=True,
            bounces=int(bounces) or None,
            strength=float(strength) or None,
        )
        return True

    def island_hit_feedback(self) -> None:
        """撞岛反馈（挤压 + 碰撞音效）。

        节流由碰撞层统一持有（``IslandField.notify_hit``，0.25s）：非抛掷撞岛与
        抛掷撞墙两条链共用一个闸，各留一份就会「先响一声、追着又响一声」。
        """
        self.effects.start_squash(int(self.config.get("click_squash_ms") or 220))
        if bool(self.config.get("collision_sound")):
            self._play_click_sound()

    def _on_motion_stopped(self) -> None:
        self.effects.finish_impact()
        if not self.dragging:
            if self._release_segment("throw"):
                return
            if not self._drag_kept_animation:
                self._play_idle()
            self._edge_probe.maybe_enter()

    def contextMenuEvent(self, event) -> None:
        self._note_activity()
        if sys.platform == "darwin" and event.reason() == QContextMenuEvent.Reason.Mouse:
            if getattr(self, "_right_context_delivered", False):
                event.accept()
                return
            self._right_context_delivered = True
        if self.click_through:
            # 穿透模式的菜单只由右键长按计时弹出，原生右键事件一律吞掉。
            event.accept()
            return
        if (
            self.slingshot.suppresses_context_menu()
            or self._suppress_context_menu
        ):
            if self.slingshot.aiming:
                # 保留「瞄准时右键取消」的手感，但不再弹出菜单。
                self.slingshot.cancel()
            self._suppress_context_menu = False
            event.accept()
            return
        menu = self.host.build_menu(self)
        show_context_menu(menu, event.globalPos(), topmost=self.always_on_top)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.slingshot.aiming:
            self.slingshot.cancel()
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event) -> None:
        self.feeding.handle_drag_enter(event)

    def dragMoveEvent(self, event) -> None:
        if self.feeding.accepts(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        if not self.feeding.accepts(event):
            event.ignore()
            return
        paths = self.feeding._paths(event.mimeData())
        self._notify_drop(paths)
        self.feeding.handle_drop(event)

    def wheelEvent(self, event) -> None:
        self._note_activity()
        steps = list(SCALE_STEPS)
        current = min(steps, key=lambda item: abs(item - self.state.scale))
        index = steps.index(current)
        index += 1 if event.angleDelta().y() > 0 else -1
        index = max(0, min(len(steps) - 1, index))
        self.set_scale(steps[index])
        event.accept()

    def say(self, text: str, duration_ms: int = 4000, *, subtitle: str = "") -> bool:
        self._cancel_say_sequence()
        if not self.isVisible():
            # 隐藏的桌宠不该继续冒泡；隐藏时 set_visible(False) 也会收起气泡。
            return False
        # 设置页只写配置，这里在每次新气泡前同步一次字号（未变时是空操作）。
        self.bubble.set_text_scale(self._text_scale_factor())
        self.bubble.set_style(self._bubble_style_id())
        self.bubble.show_text(
            text, self.bubble_anchor_rect(), duration_ms, subtitle=subtitle
        )
        return self.bubble.isVisible()

    def hide_bubble(self) -> None:
        """立即收起气泡（展示会话结束用：音乐暂停不该让最后一句再挂几秒）。"""
        self._cancel_say_sequence()
        if self.bubble.isVisible():
            self.bubble.hide()

    def say_sequence(
        self,
        items,
        *,
        gap_ms: int = 200,
        on_show=None,
    ) -> bool:
        """依次显示多条气泡（``(text, subtitle, duration_ms)``）。

        单实例气泡一次只能显示一条，序列由本方法用单次定时器推进；任何新的
        ``say()`` / ``show_image()`` / 隐藏 / 关闭都会取消剩余条目。
        """
        self._cancel_say_sequence()
        if not self.isVisible():
            return False
        lines = []
        for item in items or ():
            if not item:
                continue
            text = str(item[0] or "").strip()
            if not text:
                continue
            subtitle = str(item[1] or "").strip() if len(item) > 1 else ""
            duration = int(item[2]) if len(item) > 2 else 4000
            lines.append((text, subtitle, max(800, duration)))
        if not lines:
            return False
        self._say_sequence_items = deque(lines)
        self._say_sequence_on_show = on_show
        self._say_sequence_gap_ms = max(0, int(gap_ms))
        self._advance_say_sequence()
        return True

    def _advance_say_sequence(self) -> None:
        if not self._say_sequence_items:
            self._say_sequence_on_show = None
            return
        text, subtitle, duration = self._say_sequence_items.popleft()
        self.bubble.set_text_scale(self._text_scale_factor())
        self.bubble.set_style(self._bubble_style_id())
        self.bubble.show_text(
            text, self.bubble_anchor_rect(), duration, subtitle=subtitle
        )
        if self._say_sequence_on_show is not None and self.bubble.isVisible():
            try:
                self._say_sequence_on_show(text)
            except Exception:  # noqa: BLE001 - 通知失败不影响后续气泡
                logger.debug("say_sequence on_show failed", exc_info=True)
        if self._say_sequence_items:
            gap = getattr(self, "_say_sequence_gap_ms", 200)
            self._say_sequence_timer.start(int(duration) + int(gap))

    def _cancel_say_sequence(self) -> None:
        self._say_sequence_timer.stop()
        self._say_sequence_items.clear()
        self._say_sequence_on_show = None

    def _on_bubble_clicked(self) -> None:
        """点气泡 = 打开快速对话（主分支同一条入口）。"""
        opener = getattr(self.host, "open_quick_chat", None)
        if callable(opener):
            opener(self.slot)

    def _text_scale_factor(self) -> float:
        try:
            percent = float(self.config.get("bubble_text_scale") or 100)
        except (TypeError, ValueError):
            percent = 100.0
        return percent / 100.0

    def _bubble_style_id(self) -> str:
        return str(self.config.get("self_talk_bubble_style") or "classic_top")

    def set_text_scale(self, percent: int, *, persist: bool = True) -> None:
        """设置气泡文字缩放（百分比 50–300），已显示的气泡立即重排。"""
        try:
            value = int(round(float(percent)))
        except (TypeError, ValueError, OverflowError):
            value = 100
        value = max(50, min(300, value))
        self.config.set("bubble_text_scale", value)
        if persist:
            self.config.save()
        self.bubble.set_text_scale(value / 100.0)

    def _image_scale_factor(self, key: str) -> float:
        try:
            percent = float(self.config.get(key) or 100)
        except (TypeError, ValueError):
            percent = 100.0
        return percent / 100.0

    def show_image(
        self,
        path,
        caption: str = "",
        duration_ms: int = 4000,
        image_scale: float | None = None,
    ) -> bool:
        """在气泡里显示一张图；``image_scale`` 缺省用彩蛋图片大小设置。"""
        self._cancel_say_sequence()
        if not self.isVisible():
            return False
        if image_scale is None:
            image_scale = self._image_scale_factor("easter_egg_image_scale")
        self.bubble.set_text_scale(self._text_scale_factor())
        self.bubble.set_style(self._bubble_style_id())
        try:
            shown = self.bubble.show_image(
                path,
                self.bubble_anchor_rect(),
                caption,
                duration_ms,
                image_scale=image_scale,
                dpr=screen_dpr(self),
            )
        except (OSError, ValueError):
            logger.debug("bubble image failed", exc_info=True)
            return False
        if shown and not self.bubble.isVisible():
            logger.warning("bubble image shown but window is not visible: %s", path)
            return False
        return bool(shown)

    def bubble_anchor_rect(self) -> QRect:
        """气泡锚点：角色头部框（回退身体框/整窗），同主分支的可见轮廓锚点。"""
        x, y, width, height = self._head_local or self._body_local
        return QRect(self.x() + x, self.y() + y, width, height)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._schedule_bubble_follow()
        self.pet_moved.emit()

    def _schedule_bubble_follow(self) -> None:
        """同一帧内多次 move 只排一次重排（拖拽/抛掷每 16ms 都在动）。"""
        if self._bubble_follow_pending:
            return
        self._bubble_follow_pending = True
        QTimer.singleShot(0, self._follow_bubble)

    def _follow_bubble(self) -> None:
        self._bubble_follow_pending = False
        try:
            if not self.bubble.isVisible():
                return
            self.bubble.reposition(self.bubble_anchor_rect())
        except RuntimeError:
            # 窗口已销毁（关闭/退出）时 singleShot 仍可能落地。
            return

    def play_animation(self, name: str, *, loop: bool = False) -> bool:
        if loop and self._pet_state is not None:
            return False
        self._note_activity()
        self._cancel_animation_gap()
        spec = (
            self.catalog.find(name, AnimatType.SINGLE)
            or self.catalog.find(name, AnimatType.B_LOOP)
            or self.catalog.find(name, AnimatType.A_START)
        )
        if spec is None:
            return False
        if not self._animation_policy().manual_allowed(spec):
            return False
        self._play_spec(spec, self._kind_for_spec(spec))
        self._loop_active = bool(loop)
        # 循环动作（唱歌）属于活跃动画，不能按静息态降帧。
        self._apply_idle_divisor(self._idle_low_fps_allowed())
        return True

    def release_loop(self) -> bool:
        """解除 ``play_animation(loop=True)``；当前这圈播完就回行为链。"""
        was = bool(getattr(self, "_loop_active", False))
        self._loop_active = False
        return was

    @staticmethod
    def _kind_for_spec(spec: AnimationSpec) -> str:
        if spec.graph is GraphType.IDEL:
            return "idle"
        if spec.graph is GraphType.MOVE:
            return "turn" if spec.locate == "in_place" else "move"
        if spec.graph is GraphType.TOUCH_BODY:
            return "click"
        return "act"

    def play_event(self, group: str, variant: str | int | None = None) -> bool:
        """播放 ``events/<group>/`` 下的语义事件动画（余额档位等）。

        事件动画不进随机动作池；``variant`` 支持名字（可带 ``folder/`` 前缀）
        或按名字排序的索引，留空随机。
        """
        specs = list(self.catalog.specs_for_event(group))
        if not specs:
            return False
        spec: AnimationSpec | None = None
        if isinstance(variant, str) and variant:
            spec = next((item for item in specs if item.name == variant), None)
            if spec is None:
                tail = variant.rsplit("/", 1)[-1]
                spec = next(
                    (
                        item
                        for item in specs
                        if item.name == tail or item.name.endswith(variant)
                    ),
                    None,
                )
        elif isinstance(variant, int) and not isinstance(variant, bool):
            ordered = sorted(specs, key=lambda item: item.name)
            if 0 <= variant < len(ordered):
                spec = ordered[variant]
        policy = self._animation_policy()
        if spec is None:
            allowed = [item for item in specs if policy.manual_allowed(item)]
            if not allowed:
                return False
            spec = self.director.rng.choice(allowed)
        if not policy.manual_allowed(spec):
            return False
        self._cancel_animation_gap()
        self._play_spec(spec, "act")
        return True

    def _corner_position(self, screen) -> tuple[int, int]:
        bx, by, bw, bh = self._body_local
        if (bw, bh) == (self.width(), self.height()):
            x = screen.x + screen.width - self.width() - CORNER_MARGIN
            y = screen.y + screen.height - self.height() - CORNER_MARGIN
        else:
            x = screen.x + screen.width - CORNER_MARGIN - bx - bw
            y = screen.y + screen.height - by - bh
        return clamp_to_screen(x, y, screen.rect, self._body_local)

    def recenter(self) -> bool:
        """Recover the visible body even if the old monitor is still attached."""
        layout = screen_mod.snapshot_from_qt()
        if not layout.screens:
            return False
        primary = layout.by_name(layout.primary) or layout.screens[0]
        self._notify_social_interrupted("recenter")
        self._cancel_pointer_holds()
        self._cancel_keyboard_drive()
        self.slingshot.cancel()
        self._cancel_move_plan()
        self.motion.stop()
        self._edge_probe.cancel("recenter", restore=False)
        self._layout = layout
        self.set_visible(True)
        self._note_activity()
        bx, by, bw, bh = self.body_local_rect()
        cx, cy = primary.center
        # Bypass the old screen lock for this explicit user relocation.
        self.move(cx - bx - bw // 2, cy - by - bh // 2)
        self._remember_geometry(primary.name, persist=False)
        return True

    def move_to_primary(self) -> None:
        self._layout = screen_mod.snapshot_from_qt()
        primary = self._layout.by_name(self._layout.primary)
        if primary is None:
            return
        x, y = self._clamp_position(*self._corner_position(primary))
        self.move(x, y)
        self._remember_geometry(primary.name)

    def return_corner(self) -> None:
        self._layout = screen_mod.snapshot_from_qt()
        name = self.config.get("screen_name")
        screen = self._layout.by_name(name) if name else None
        if screen is None:
            screen = self._layout.by_name(self._layout.primary)
        if screen is None:
            return
        x, y = self._clamp_position(*self._corner_position(screen))
        self.move(x, y)
        self._remember_geometry(screen.name)

    def reset_position(self) -> None:
        self.move_to_primary()
        self.set_scale(float(self.config.get("scale") or 0.72))

    def set_config_flag(self, key: str, value, *, persist: bool = True) -> None:
        self.config.set(key, value)
        if persist:
            self.config.save()

    def toggle_config_flag(self, key: str) -> None:
        self.set_config_flag(key, not bool(self.config.get(key)))

    def set_playback_speed(self, speed: float, *, persist: bool = True) -> None:
        self.set_config_flag("playback_speed", max(0.5, min(2.0, float(speed))), persist=persist)
        if self._clip is not None:
            self._clip.set_playback_speed(float(self.config.get("playback_speed") or 1.0))

    def trigger_golden_spin(self) -> None:
        self.effects.start_spin(direct=True)

    def spawn_pet(self) -> None:
        if self.host.pets is not None:
            self.host.pets.spawn()

    def clear_spawned_pets(self) -> None:
        if self.host.pets is not None:
            self.host.pets.close_secondary()

    def start_mysterious_ritual(self, mode: str = "random") -> bool:
        social = getattr(getattr(self.host, "pets", None), "social", None)
        start = getattr(social, "start_ritual", None)
        if callable(start):
            return bool(start(mode, anchor_window=self))
        return False

    def stop_mysterious_ritual(self) -> bool:
        social = getattr(getattr(self.host, "pets", None), "social", None)
        stop = getattr(social, "stop_ritual", None)
        if callable(stop):
            return bool(stop(completed=False))
        return False

    def ritual_active(self) -> bool:
        social = getattr(getattr(self.host, "pets", None), "social", None)
        return bool(getattr(social, "ritual_active", False))

    def open_settings(self, initial_page: str | None = None) -> None:
        self.host.open_settings(initial_page, window=self)

    def toggle_dynamic_island(self) -> None:
        toggler = getattr(self.host, "toggle_dynamic_island", None)
        if callable(toggler):
            toggler()

    def reload_mods(self) -> None:
        self.host.reload_mods()

    def open_data_dir(self) -> None:
        self.host.open_data_dir()

    def quit_app(self) -> None:
        self.host.quit_app()

    def run_ai_command(self, command_id: str) -> bool:
        """菜单/热键共用的 AI 入口；扩展缺失时由 core 负责提示。"""
        runner = getattr(self.host, "run_feature_command", None)
        if callable(runner):
            return bool(runner("ai.chat", command_id, slot=self.slot))
        self.say("AI 扩展未安装：可在「资源与 DLC」下载安装")
        return False

    def quit_from_menu(self) -> None:
        """右键「退出」：主宠退整个应用，子宠只收回自己。"""
        if self.slot == 0:
            self.host.quit_app()
            return
        manager = getattr(self.host, "pets", None)
        if manager is None:
            logger.debug("no pet manager for slot %s; closing window only", self.slot)
            self.close()
            return
        if not manager.close_slot(self.slot):
            return
        primary = getattr(manager, "primary", None)
        if primary is not None and primary is not self:
            primary.say("已收回这只子宠。")
        tray = getattr(self.host, "tray", None)
        refresh = getattr(tray, "refresh", None)
        if callable(refresh):
            QTimer.singleShot(0, refresh)

    def closeEvent(self, event) -> None:
        self._head_pat_tracker.reset()
        self._cancel_pointer_holds()
        self._click_sound_pair.cancel_all()
        self._click_sound_token = None
        self._cancel_say_sequence()
        self.sound.stop_all()
        self._stop_clip()
        self.library.close_all()
        if self._input_controller is not None:
            getattr(self._input_controller, "close", self._input_controller.stop)()
        super().closeEvent(event)

    def reload_characters(self, character: CharacterSpec) -> None:
        self._activate(character)
        self._restore_geometry()
        self.show()
        self._play_idle()

    def shutdown(self) -> None:
        self._head_pat_tracker.reset()
        self._cancel_pointer_holds()
        self._click_sound_pair.cancel_all()
        self._click_sound_token = None
        self._click_talk_timer.stop()
        self._click_talk_pending = False
        self._cancel_say_sequence()
        self.sound.stop_all()
        self._edge_probe.shutdown()
        self.motion.shutdown()
        self.effects.shutdown()
        self.easter.close_all()
        self._cancel_animation_gap()
        self._move_timer.stop()
        self._idle_fps_timer.stop()
        self._stop_clip()
        self.library.close_all()
        if self._input_controller is not None:
            getattr(self._input_controller, "close", self._input_controller.stop)()
        try:
            self.bubble.closed.disconnect(self._on_bubble_closed)
        except (RuntimeError, TypeError):
            pass
        self.bubble.close()
