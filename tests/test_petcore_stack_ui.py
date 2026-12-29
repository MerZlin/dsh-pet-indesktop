# -*- coding: utf-8 -*-
"""堆堆乐 UI 桥接单测（轻量、确定性、不依赖真实 GUI 定时器）。

只验证桥接契约：元数据兼容读取、落背/接落、稳态零冗余 move、同塔免碰撞、
热开关解散、音效资源/路由与 PetsPage 的 dirty/discard 闭环。
"""

from __future__ import annotations

import math
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from petcore.media import audio_output
from petcore.media.audio_output import AudioOutputRouter
from petcore.media.sound import SoundPlayer
from petcore.ui.pet_manager import PetManager
from petcore.ui.pet_stack import (
    STACK_SOUND_NAMES,
    PetStackCoordinator,
    resolve_stack_local_rect,
    resolve_stack_mass,
    sanitize_stack_box,
    sanitize_stack_mass,
    stack_sound_path,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------- 测试替身
class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value) -> None:
        self.values[key] = value


class FakeMotion:
    def __init__(self, window) -> None:
        self.window = window
        self.mode = "normal"
        self._vx = 0.0
        self._vy = 0.0
        self.impulses: list[tuple[float, float]] = []
        self.velocities: list[tuple[float, float]] = []
        self.stop_calls = 0

    @property
    def dragging(self) -> bool:
        return self.mode == "drag"

    @property
    def thrown(self) -> bool:
        return self.mode == "thrown"

    def velocity(self) -> tuple[float, float]:
        return self._vx, self._vy

    def begin_drag(self, x=None, y=None) -> None:
        self.mode = "drag"
        self._vx = self._vy = 0.0

    def sync_position(self, x, y) -> None:
        pass

    def set_velocity(self, vx, vy) -> None:
        self._vx, self._vy = float(vx), float(vy)
        self.velocities.append((float(vx), float(vy)))
        if self.mode == "normal" and (
            abs(self._vx) > 1.0 or abs(self._vy) > 1.0
        ):
            self.mode = "thrown"

    def apply_impulse(self, dvx, dvy, **kwargs) -> bool:
        self.impulses.append((float(dvx), float(dvy)))
        self._vx += float(dvx)
        self._vy += float(dvy)
        if self.mode == "normal" and (
            abs(self._vx) > 1.0 or abs(self._vy) > 1.0
        ):
            self.mode = "thrown"
        return True

    def stop(self) -> None:
        self.stop_calls += 1
        self.mode = "normal"
        self._vx = self._vy = 0.0


class FakeState:
    def __init__(self, scale: float = 1.0) -> None:
        self.scale = float(scale)


class FakeCharacter:
    def __init__(self, cid: str = "c", *, stack_box=None, stack_mass=None) -> None:
        self.id = cid
        if stack_box is not None:
            self.stack_box = stack_box
        if stack_mass is not None:
            self.stack_mass = stack_mass


class FakeEffects:
    def __init__(self) -> None:
        self.squashes = 0

    def start_squash(self, *_args, **_kwargs) -> None:
        self.squashes += 1

    def arm_throw_egg(self) -> None:
        pass

    def end_throw_egg(self) -> None:
        pass


class FakeWindow:
    def __init__(
        self,
        slot: int,
        *,
        x: float = 0.0,
        y: float = 0.0,
        w: float = 60.0,
        h: float = 50.0,
        scale: float = 1.0,
        character=None,
        config: dict | None = None,
        visible: bool = True,
    ) -> None:
        self.slot = int(slot)
        self._x = float(x)
        self._y = float(y)
        self._w = float(w)
        self._h = float(h)
        self.state = FakeState(scale)
        self.character = character
        self.config = config if config is not None else {}
        self._visible = bool(visible)
        self.dragging = False
        self.motion = FakeMotion(self)
        self.effects = FakeEffects()
        self.moves: list[tuple[int, int]] = []
        self.raised = 0
        self.said: list[str] = []
        self.probe_active = False
        self._drive_active = False
        self._move_plan = None
        self._body_local_override = None
        self._body_rect_override = None
        self.is_primary = self.slot == 0

    def x(self) -> int:
        return int(round(self._x))

    def y(self) -> int:
        return int(round(self._y))

    def width(self) -> int:
        return int(self._w)

    def height(self) -> int:
        return int(self._h)

    def move(self, x, y) -> None:
        x, y = int(x), int(y)
        self.moves.append((x, y))
        self._x, self._y = float(x), float(y)

    def isVisible(self) -> bool:
        return self._visible

    def raise_(self) -> None:
        self.raised += 1

    def say(self, text, duration_ms=4000, **_kwargs) -> bool:
        self.said.append(text)
        return True

    def body_local_rect(self):
        if self._body_local_override is not None:
            return self._body_local_override
        return (0, 0, int(self._w), int(self._h))

    def body_rect(self):
        if self._body_rect_override is not None:
            return self._body_rect_override(self)
        return (self.x(), self.y(), int(self._w), int(self._h))

    def probe_bounds(self):
        return None

    def content_size(self):
        return (int(self._w), int(self._h))

    def _clamp_position(self, x, y):
        return int(x), int(y)

    def shift_move_plan(self, dx, dy) -> None:
        pass

    def abort_move_plan(self) -> None:
        pass

    def _play_click_sound(self) -> None:
        pass

    def _remember_geometry(self) -> None:
        pass


class FakeHost:
    def __init__(self, *, audio_output=None, quiet=None) -> None:
        self.audio_output = audio_output
        self.quiet = quiet
        self.pets = None
        self.features = None
        self.settings_dialog = None


class FakeManager:
    def __init__(self, *, config: FakeConfig | None = None, host=None) -> None:
        self.config = config or FakeConfig({"sound_enabled": False})
        self.host = host or FakeHost()
        self.windows: dict[int, FakeWindow] = {}
        self._rect_cache: dict = {}

    def each(self):
        return [self.windows[slot] for slot in sorted(self.windows)]

    def window_for_slot(self, slot):
        return self.windows.get(int(slot))


STACK_BOX = (10, 10, 80, 40)


def add_pair(manager, *, x0: float = 300.0, y0: float = 400.0) -> tuple[FakeWindow, FakeWindow]:
    """两只宠：base 在 (x0, y0)，top 正好压在指尖上方（gap=0，水平居中）。"""
    base = FakeWindow(
        1,
        x=x0,
        y=y0,
        character=FakeCharacter("base", stack_box=STACK_BOX),
    )
    top = FakeWindow(
        2,
        x=x0,
        y=y0 - 40.0,
        character=FakeCharacter("top", stack_box=STACK_BOX),
    )
    manager.windows = {1: base, 2: top}
    manager._rect_cache = {}
    return base, top


def zero_tower(coordinator: PetStackCoordinator) -> None:
    for tower in coordinator._world.towers():
        tower.theta = 0.0
        tower.omega = 0.0
        tower.wobble_warned = False
        for member in tower.members:
            member.fall_offset_y = 0.0
            member.fall_vy = 0.0
            member.anim_timer = 0.0


# --------------------------------------------------------------------------- 元数据兼容读取
def test_stack_box_and_mass_safe_metadata_reading() -> None:
    # 有效 stack_box 按 scale 缩放为本地矩形
    assert sanitize_stack_box((10, 20, 80, 40), 0.5) == (5.0, 10.0, 40.0, 20.0)
    # 缺失 / 长度不对 / 非有限 / 非正宽高 / 字符串 一律判非法
    for bad in (
        None,
        (1, 2, 3),
        (1, 2, 0, 4),
        (1, 2, -8, 4),
        (1, 2, float("inf"), 4),
        (1, 2, float("nan"), 4),
        "abcd",
        (1, 2, "x", 4),
    ):
        assert sanitize_stack_box(bad, 1.0) is None

    # stack_mass：缺省/非法/非有限回退 1.0；越界钳位 [0.2, 5.0]
    assert sanitize_stack_mass(None) == 1.0
    assert sanitize_stack_mass("abc") == 1.0
    assert sanitize_stack_mass(float("nan")) == 1.0
    assert sanitize_stack_mass(float("inf")) == 1.0
    assert sanitize_stack_mass(True) == 1.0
    assert sanitize_stack_mass(10.0) == 5.0
    assert sanitize_stack_mass(0.01) == 0.2
    assert sanitize_stack_mass(-2.0) == 0.2
    assert sanitize_stack_mass("2.5") == 2.5

    # 窗口级读取：缺省 stack_box → 回退 body_local_rect；非法 → 同样回退
    window = FakeWindow(
        1,
        x=100,
        y=200,
        scale=0.5,
        character=FakeCharacter("plain"),
    )
    window._body_local_override = (4, 6, 50, 30)
    assert resolve_stack_local_rect(window) == (4.0, 6.0, 50.0, 30.0)
    window.character = FakeCharacter("bad_box", stack_box=(1, 2, 0, 4))
    assert resolve_stack_local_rect(window) == (4.0, 6.0, 50.0, 30.0)
    window.character = FakeCharacter(
        "good_box", stack_box=(10, 20, 80, 40), stack_mass=10.0
    )
    assert resolve_stack_local_rect(window) == (5.0, 10.0, 40.0, 20.0)
    assert resolve_stack_mass(window) == 5.0

    # body_local 非法/缺失时回退到 body_rect（再换算回窗口本地坐标）
    window.character = FakeCharacter("no_body_box")
    window._body_local_override = (0, 0, 0, 0)
    window._body_rect_override = lambda w: (w.x() + 3, w.y() + 5, 44, 33)
    assert resolve_stack_local_rect(window) == (3.0, 5.0, 44.0, 33.0)

    # stack_mass 缺省 / 非法 / 非有限 → 1.0
    window.character = FakeCharacter("no_mass")
    assert resolve_stack_mass(window) == 1.0
    window.character = FakeCharacter("bad_mass", stack_mass="heavy")
    assert resolve_stack_mass(window) == 1.0
    window.character = FakeCharacter("nan_mass", stack_mass=float("nan"))
    assert resolve_stack_mass(window) == 1.0


# --------------------------------------------------------------------------- 落背成塔 / 抛飞接管
def test_drag_drop_and_thrown_catch_take_over_stack() -> None:
    clock = [10.0]
    manager = FakeManager(host=FakeHost())
    coordinator = PetStackCoordinator(manager, clock=lambda: clock[0])
    try:
        # 1) 拖拽松手落背成塔
        base, top = add_pair(manager)
        assert coordinator.try_stack_drop(2) is True
        assert coordinator.is_stacked(1) is True
        assert coordinator.is_stacked(2) is True
        assert coordinator.same_tower(1, 2) is True
        assert coordinator.same_tower(2, 1) is True
        assert coordinator.same_tower(1, 99) is False
        assert coordinator.tower_member_slots() == {1, 2}
        assert coordinator.has_active_towers is True

    finally:
        coordinator.shutdown()

    # 2) 抛飞竖直下落（vy>0）落到背上自动接管并停止投掷态
    clock = [20.0]
    manager2 = FakeManager(host=FakeHost())
    coordinator2 = PetStackCoordinator(manager2, clock=lambda: clock[0])
    try:
        base2, top2 = add_pair(manager2)
        top2.motion.mode = "thrown"
        top2.motion._vx = 0.0
        top2.motion._vy = 320.0
        coordinator2.tick(0.016)
        assert coordinator2.is_stacked(2) is True
        assert coordinator2.is_stacked(1) is True
        assert top2.motion.thrown is False
        assert top2.motion.stop_calls >= 1
        # 只能接住「竖直向下」的抛飞：向上飞过时不会建塔
        clock[0] += 0.05
        coordinator2.set_enabled(False)
        manager3 = FakeManager(host=FakeHost())
        coordinator3 = PetStackCoordinator(manager3, clock=lambda: clock[0])
        try:
            base3, top3 = add_pair(manager3)
            top3.motion.mode = "thrown"
            top3.motion._vx = 0.0
            top3.motion._vy = -320.0
            coordinator3.tick(0.016)
            assert coordinator3.is_stacked(2) is False
            assert top3.motion.thrown is True
        finally:
            coordinator3.shutdown()
    finally:
        coordinator2.shutdown()


# --------------------------------------------------------------------------- 静止零抖动
def test_static_tower_tick_has_zero_redundant_moves() -> None:
    clock = [30.0]
    manager = FakeManager(host=FakeHost())
    coordinator = PetStackCoordinator(manager, clock=lambda: clock[0])
    try:
        base, top = add_pair(manager)
        assert coordinator.try_stack_drop(2) is True
        zero_tower(coordinator)
        # 第一拍完成 z-order 与坐标对齐（此例落点已在目标坐标上）
        coordinator.tick(0.016)
        base_moves = len(base.moves)
        top_moves = len(top.moves)
        raised_after_first = (base.raised, top.raised)
        assert raised_after_first == (1, 1)

        for _ in range(12):
            clock[0] += 0.016
            coordinator.tick(0.016)

        assert len(base.moves) == base_moves, "稳态下底座不应被重复 move"
        assert len(top.moves) == top_moves, "稳态下上层不应被重复 move"
        assert (base.raised, top.raised) == raised_after_first, "z-order 顺序未变不应重复 raise_"
    finally:
        coordinator.shutdown()


# --------------------------------------------------------------------------- 同塔免碰撞
def test_same_tower_members_exempt_from_collision_in_manager_tick(app) -> None:
    app = QApplication.instance()
    assert app is not None
    clock = [100.0]
    config = FakeConfig(
        {
            "collision_enabled": True,
            "pet_stacking_enabled": True,
            "sound_enabled": False,
            "volume": 0.8,
        }
    )
    host = FakeHost()
    manager = PetManager(host, __import__("pathlib").Path("."), config, clock=lambda: clock[0])
    host.pets = manager
    # PetManager 需要 host.root 等属性（测试中不使用 spawn/close）
    base, top = add_pair(manager, x0=200.0, y0=300.0)
    try:
        assert manager.stack.try_stack_drop(2) is True
        zero_tower(manager.stack)
        assert manager.stack.same_tower(1, 2) is True
        # 让两只宠的身体框大面积重叠：若无豁免，碰撞求解一定会推开/给冲量
        base._body_rect_override = lambda w: (w.x(), w.y(), 140, 140)
        top._body_rect_override = lambda w: (w.x(), w.y(), 140, 140)
        ignored = manager._stack_ignored_pairs([base, top])
        assert ignored == {(1, 2)}
        assert manager._stack_ignored_pairs([base]) == set()

        for _ in range(6):
            clock[0] += 0.016
            manager._tick_collision()

        assert base.motion.impulses == [], "同塔底座不应吃碰撞冲量"
        assert top.motion.impulses == [], "同塔上层不应吃碰撞冲量"
        assert base.moves == [], "同塔成员不应被碰撞分离推开"
        assert top.moves == [], "同塔成员不应被碰撞分离推开"
        assert manager.stack.is_stacked(1) is True
        assert manager.stack.is_stacked(2) is True
    finally:
        manager._collision_timer.stop()
        manager.shutdown()


# --------------------------------------------------------------------------- 热开关
def test_hot_switch_off_disbands_tower_immediately() -> None:
    clock = [40.0]
    config = FakeConfig({"pet_stacking_enabled": True, "sound_enabled": False})
    manager = FakeManager(config=config, host=FakeHost())
    coordinator = PetStackCoordinator(manager, clock=lambda: clock[0])
    try:
        add_pair(manager)
        assert coordinator.try_stack_drop(2) is True
        assert coordinator.has_active_towers is True

        coordinator.set_enabled(False)
        assert coordinator.is_enabled() is False
        assert coordinator.has_active_towers is False
        assert coordinator.tower_member_slots() == set()
        assert coordinator.is_stacked(1) is False
        assert coordinator.is_stacked(2) is False

        # 配置热关闭（即使没走 set_enabled，tick 也会立即解散）
        coordinator.set_enabled(True)
        assert coordinator.is_enabled() is True
        add_pair(manager)
        assert coordinator.try_stack_drop(2) is True
        config.values["pet_stacking_enabled"] = False
        assert coordinator.is_enabled() is False
        coordinator.tick(0.016)
        assert coordinator.has_active_towers is False
        assert coordinator.is_stacked(1) is False
        assert coordinator.is_stacked(2) is False

        # 配置本身关闭时，set_enabled(True) 不能把塔重新点着
        coordinator.set_enabled(True)
        assert coordinator.is_enabled() is False
    finally:
        coordinator.shutdown()


# --------------------------------------------------------------------------- 音效资源与路由
class _Cfg:
    def __init__(self, **values) -> None:
        self.values = dict(values)

    def get(self, key: str, default=None):
        return self.values.get(key, default)


class _Device:
    def __init__(self, device_id: str, name: str) -> None:
        self._id = device_id
        self._name = name

    def id(self) -> bytes:
        return self._id.encode("utf-8")

    def description(self) -> str:
        return self._name

    def isNull(self) -> bool:
        return False


class _Signal:
    def __init__(self) -> None:
        self.slots = []

    def connect(self, callback) -> None:
        self.slots.append(callback)

    def disconnect(self, callback) -> None:
        if callback in self.slots:
            self.slots.remove(callback)


class _FakeMedia:
    devices: list = []
    default = None

    def __init__(self) -> None:
        self.audioOutputsChanged = _Signal()

    @classmethod
    def audioOutputs(cls):
        return list(cls.devices)

    @classmethod
    def defaultAudioOutput(cls):
        return cls.default


class _FakeEffect:
    def __init__(self) -> None:
        self.volume = None
        self.source = None
        self.played = 0
        self.stopped = 0

    def setVolume(self, value) -> None:
        self.volume = value

    def setSource(self, url) -> None:
        self.source = url

    def setAudioDevice(self, device) -> None:
        pass

    def play(self) -> None:
        self.played += 1

    def stop(self) -> None:
        self.stopped += 1


def test_five_stack_wav_files_resolve() -> None:
    assert STACK_SOUND_NAMES == ("land", "wobble", "pull", "collapse", "poke")
    for name in STACK_SOUND_NAMES:
        path = stack_sound_path(name)
        assert path is not None, f"缺少堆堆乐音效: {name}.wav"
        assert path.is_file()
        assert path.name == f"{name}.wav"
        assert path.parent.name == "stack"
    assert stack_sound_path("not-a-sound") is None


def test_sound_player_respects_route_and_mutes_without_fallback(monkeypatch) -> None:
    _FakeMedia.devices = [_Device("dev-a", "耳机 A")]
    _FakeMedia.default = _FakeMedia.devices[0]
    monkeypatch.setattr(audio_output, "_media_devices_class", lambda: _FakeMedia)

    # 手动设备丢失：audible=False，静音且绝不回落到默认设备
    muted_router = AudioOutputRouter(
        _Cfg(audio_output_device="dev-gone", audio_output_device_name="旧耳机")
    )
    muted_player = SoundPlayer(volume=0.5, route_provider=muted_router.route)
    try:
        route = muted_router.route()
        assert route.audible is False
        assert route.mode == "missing"
        monkeypatch.setattr(
            SoundPlayer,
            "_make",
            lambda self, source: (_ for _ in ()).throw(
                AssertionError("audible=False 不允许创建播放器（静音不回落）")
            ),
        )
        assert muted_player.play(stack_sound_path("land")) is False
        assert muted_player._cache == {}
        assert muted_player._route is not None
        assert muted_player._route.audible is False
    finally:
        muted_router.close()

    # 默认路由可用：WAV 播放走 SoundPlayer 缓存，音量来自配置
    audible_router = AudioOutputRouter(_Cfg())
    effect = _FakeEffect()
    monkeypatch.setattr(SoundPlayer, "_make", lambda self, source: effect)
    player = SoundPlayer(volume=0.4, route_provider=audible_router.route)
    try:
        route = audible_router.route()
        assert route.audible is True
        assert route.mode == "follow"
        assert player.play(stack_sound_path("poke")) is True
        assert effect.played == 1
        assert effect.volume == 0.4
        assert player._cache, "WAV 应进入 SoundPlayer 缓存"
    finally:
        audible_router.close()


def test_coordinator_respects_quiet_and_volume_config(monkeypatch) -> None:
    quiet = [True]
    host = FakeHost(quiet=SimpleNamespace(quiet_active=lambda: quiet[0]))
    config = FakeConfig(
        {"pet_stacking_enabled": True, "sound_enabled": True, "volume": 0.3}
    )
    manager = FakeManager(config=config, host=host)
    coordinator = PetStackCoordinator(manager, clock=lambda: 50.0)
    plays: list[tuple] = []
    try:
        monkeypatch.setattr(
            coordinator._sound,
            "set_volume",
            lambda value: plays.append(("volume", value)),
        )
        monkeypatch.setattr(
            coordinator._sound,
            "play",
            lambda path, volume=None: plays.append(("play", str(path))) or True,
        )
        add_pair(manager)
        assert coordinator.try_stack_drop(2) is True
        assert plays == [], "quiet_active 时不应播放音效"
        quiet[0] = False
        coordinator._last_sound_at.clear()
        coordinator._apply_events(
            [
                SimpleNamespace(
                    kind="poke",
                    tower_id="t",
                    sprite_id="2",
                    member_ids=("1", "2"),
                    phrase_kind="poke",
                    velocities={},
                )
            ]
        )
        assert ("volume", 0.3) in plays
        assert any(item[0] == "play" and item[1].endswith("poke.wav") for item in plays)
    finally:
        coordinator.shutdown()


# --------------------------------------------------------------------------- PetsPage
def test_pets_page_stacking_checkbox_dirty_discard_loop(app) -> None:
    from tests.test_petcore_settings import _host
    from petcore.ui.settings.page_pets import PetsPage

    # 用临时目录承载 host，避免污染仓库
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        host = _host(Path(tmp))
        manager = SimpleNamespace(
            config=host.config,
            host=host,
            windows={},
            each=lambda: [],
            window_for_slot=lambda slot: None,
            _rect_cache={},
        )
        coordinator = PetStackCoordinator(manager, clock=lambda: 60.0)
        host.pets = SimpleNamespace(stack=coordinator, each=lambda: [])
        page = PetsPage(host)
        try:
            assert page.stacking_enabled.isChecked() is True
            assert page.dirty() is False

            page.stacking_enabled.setChecked(False)
            assert host.config.get("pet_stacking_enabled") is False
            assert coordinator.is_enabled() is False
            assert page.dirty() is True

            page.discard_changes()
            assert page.stacking_enabled.isChecked() is True
            assert host.config.get("pet_stacking_enabled") is True
            assert coordinator.is_enabled() is True
            assert page.dirty() is False

            page.stacking_enabled.setChecked(False)
            page.confirm_save()
            assert host.config.get("pet_stacking_enabled") is False
            assert coordinator.is_enabled() is False
            assert page.dirty() is False

            page.stacking_enabled.setChecked(True)
            assert host.config.get("pet_stacking_enabled") is True
            assert coordinator.is_enabled() is True
            assert page.dirty() is True
            page.discard_changes()
            assert page.stacking_enabled.isChecked() is False
            assert host.config.get("pet_stacking_enabled") is False
            assert coordinator.is_enabled() is False
            assert page.dirty() is False
        finally:
            page.deleteLater()
            coordinator.shutdown()
