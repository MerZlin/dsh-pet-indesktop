from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from petcore.config import DEFAULTS, GLOBAL_CONFIG_KEYS, Config
from petcore.contracts.content import AnimationSpec, CharacterSpec
from petcore.engine.enums import AnimatType, GraphType, ModeType
from petcore.settings_schema import spec_for
from petcore.ui.pet_window import PetWindow
from petcore.ui.settings.dialog import SettingsDialog


class _StubClip:
    def __init__(self, name: str, frames: int = 8) -> None:
        self.name = name
        self.frame_count = frames
        self.duration_seconds = 1.0
        self.starts = 0
        self.stops = 0
        self._frame = 0
        self._on_finished = None

    def clear_callbacks(self) -> None:
        self._on_finished = None

    def on_frame(self, cb) -> None:
        return None

    def on_finished(self, cb) -> None:
        self._on_finished = cb

    def on_error(self, cb) -> None:
        return None

    def set_playback_speed(self, speed: float) -> None:
        return None

    def start(self) -> None:
        self.starts += 1

    def stop(self) -> None:
        self.stops += 1

    def current_image(self):
        return None

    def current_frame_number(self) -> int:
        return self._frame


class _FakeLibrary:
    def __init__(self) -> None:
        self.clips: dict[str, _StubClip] = {}

    def clip_for(self, spec: AnimationSpec) -> _StubClip:
        clip = self.clips.get(spec.name)
        if clip is None:
            clip = _StubClip(spec.name)
            self.clips[spec.name] = clip
        return clip

    def close_all(self) -> None:
        self.clips.clear()


class _FakeHost:
    def __init__(self, character: CharacterSpec) -> None:
        self._character = character
        self.pets = None
        self.tray = None

    def characters(self):
        return [self._character]

    def character_for(self, character_id):
        return self._character

    def build_menu(self, parent=None):
        return None

    def open_settings(self, initial_page=None, *, window=None):
        return None

    def reload_mods(self):
        return None

    def open_data_dir(self):
        return None

    def quit_app(self):
        return None


def _character() -> CharacterSpec:
    animations = (
        AnimationSpec(
            name="idle_breathe",
            graph=GraphType.IDEL,
            animat=AnimatType.B_LOOP,
            mode=ModeType.NOMAL,
            loop=True,
        ),
        AnimationSpec(
            name="eat_snack",
            graph=GraphType.DEFAULT,
            animat=AnimatType.SINGLE,
            mode=ModeType.NOMAL,
            loop=False,
        ),
        AnimationSpec(
            name="drag_hang",
            graph=GraphType.RAISED_STATIC,
            animat=AnimatType.SINGLE,
            mode=ModeType.NOMAL,
            loop=False,
        ),
        AnimationSpec(
            name="throw_fly",
            graph=GraphType.RAISED_DYNAMIC,
            animat=AnimatType.B_LOOP,
            mode=ModeType.NOMAL,
            loop=True,
        ),
    )
    return CharacterSpec(
        id="test_fish",
        name="TestFish",
        root=Path("."),
        media_kind="none",
        animations=animations,
    )


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def pet_window(app, tmp_path: Path):
    character = _character()
    config = Config(tmp_path, {"character": "test_fish", "no_move": True})
    host = _FakeHost(character)
    window = PetWindow(config, tmp_path, host)
    window.start(character)
    window.library = _FakeLibrary()
    window._play_idle()
    yield window
    window.shutdown()


def _mouse_event(event_type, local: QPointF, global_pt: QPointF, button, buttons):
    return QMouseEvent(
        event_type,
        local,
        global_pt,
        button,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )


def test_drag_keep_animation_config_and_schema(tmp_path: Path) -> None:
    assert DEFAULTS["drag_keep_animation"] is False
    assert "drag_keep_animation" not in GLOBAL_CONFIG_KEYS
    cfg_true = Config(tmp_path, {"drag_keep_animation": True})
    assert cfg_true.get("drag_keep_animation") is True
    cfg_bad = Config(tmp_path, {"drag_keep_animation": "yes"})
    assert cfg_bad.get("drag_keep_animation") is False
    assert spec_for("drag_keep_animation").scope == "pet"
    assert spec_for("drag_keep_animation").group == "互动与物理"


def test_default_drag_still_switches_to_drag_and_returns_idle(pet_window: PetWindow) -> None:
    pet_window.config.set("drag_keep_animation", False)
    assert pet_window.play_animation("eat_snack") is True
    assert pet_window.state.current is not None
    assert pet_window.state.current.name == "eat_snack"

    pet_window._press_global = QPoint(100, 100)
    pet_window._press_pos = pet_window.pos()
    move_evt = _mouse_event(
        QMouseEvent.Type.MouseMove,
        QPointF(20, 20),
        QPointF(160, 120),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
    )
    pet_window.mouseMoveEvent(move_evt)
    assert pet_window.dragging is True
    assert pet_window.state.current.name == "drag_hang"

    rel_evt = _mouse_event(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(20, 20),
        QPointF(160, 120),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
    )
    pet_window.mouseReleaseEvent(rel_evt)
    assert pet_window.dragging is False
    assert pet_window.state.current.name == "idle_breathe"


def test_drag_keep_animation_preserves_clip_on_drag_and_release(pet_window: PetWindow) -> None:
    pet_window.config.set("drag_keep_animation", True)
    pet_window.config.set("drag_physics_enabled", False)
    assert pet_window.play_animation("eat_snack") is True
    original_clip = pet_window._clip
    assert original_clip is not None

    pet_window._press_global = QPoint(100, 100)
    pet_window._press_pos = pet_window.pos()
    move_evt = _mouse_event(
        QMouseEvent.Type.MouseMove,
        QPointF(20, 20),
        QPointF(180, 140),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
    )
    pet_window.mouseMoveEvent(move_evt)
    assert pet_window.dragging is True
    assert pet_window.state.current is not None
    assert pet_window.state.current.name == "eat_snack"
    assert pet_window._clip is original_clip

    rel_evt = _mouse_event(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(20, 20),
        QPointF(180, 140),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
    )
    pet_window.mouseReleaseEvent(rel_evt)
    assert pet_window.dragging is False
    assert pet_window.state.current.name == "eat_snack"
    assert pet_window._clip is original_clip


def test_drag_keep_animation_preserves_loop_during_drag(pet_window: PetWindow) -> None:
    pet_window.config.set("drag_keep_animation", True)
    assert pet_window.play_animation("eat_snack", loop=True) is True
    clip = pet_window._clip
    assert clip is not None
    starts_before = clip.starts

    pet_window._enter_drag()
    assert pet_window.dragging is True
    assert pet_window._loop_active is True
    pet_window._on_finished()
    assert pet_window._loop_active is True
    assert pet_window.state.current.name == "eat_snack"
    assert clip.starts > starts_before

    pet_window._finish_drag_release(probe_throw=False)
    assert pet_window._loop_active is True
    assert pet_window.state.current.name == "eat_snack"


def test_drag_keep_animation_still_switches_on_fast_throw(pet_window: PetWindow) -> None:
    pet_window.config.set("drag_keep_animation", True)
    pet_window.config.set("drag_physics_enabled", True)
    assert pet_window.play_animation("eat_snack") is True

    pet_window._enter_drag()
    assert pet_window.state.current.name == "eat_snack"

    # Simulate a fast fling trail so release enters thrown physics.
    now = pet_window.motion._clock()
    pet_window.motion._trail = [
        (now - 0.06, 100.0, 100.0),
        (now - 0.03, 220.0, 80.0),
        (now, 360.0, 60.0),
    ]
    pet_window._finish_drag_release(probe_throw=False)
    assert pet_window.motion.thrown is True
    assert pet_window.state.current.name == "throw_fly"
    pet_window.motion.stop()


def test_drag_keep_animation_finite_clip_finishes_cleanly_mid_drag(pet_window: PetWindow) -> None:
    pet_window.config.set("drag_keep_animation", True)
    assert pet_window.play_animation("eat_snack", loop=False) is True
    pet_window._enter_drag()
    assert pet_window.state.current.name == "eat_snack"

    pet_window._on_finished()
    assert pet_window.dragging is True
    assert pet_window.state.current.name == "idle_breathe"
    assert pet_window._move_plan is None

    pet_window._finish_drag_release(probe_throw=False)


def test_drag_keep_animation_settings_row_live_and_cancelable(app, tmp_path: Path) -> None:
    from tests.test_petcore_settings import _host

    host = _host(tmp_path)
    dialog = SettingsDialog(host)
    try:
        page = next(entry.page for entry in dialog._pages if entry.key == "interaction")
        box = page._checks["drag_keep_animation"]
        assert box.isChecked() is False

        box.setChecked(True)
        assert host.config.get("drag_keep_animation") is True
        assert page.dirty() is True

        page.discard_changes()
        assert host.config.get("drag_keep_animation") is False
        assert box.isChecked() is False
    finally:
        dialog.close()


def test_click_and_drag_keep_search_and_save(app, tmp_path):
    from tests.test_petcore_settings import _host

    host = _host(tmp_path)
    dialog = SettingsDialog(host)
    try:
        page = next(e.page for e in dialog._pages if e.key == "interaction")
        for term in ("拖动时不打断动画", "拖动时不中断当前动画", "点击不打断当前动画", "点击保持动画"):
            dialog.search.setText("设置状态")
            app.processEvents()
            dialog.search.setText(term)
            app.processEvents()
            assert dialog.stack.currentWidget() is page
            assert page.tab_container.currentKey() == "click", term
        box = page._checks["click_keep_animation"]
        assert not box.isChecked()
        box.setChecked(True)
        assert host.config.get("click_keep_animation") is True
        page.discard_changes()
        assert not box.isChecked()
        box.setChecked(True)
        page.confirm_save()
        host.config.save()
        assert Config.load(tmp_path).get("click_keep_animation") is True
        assert spec_for("click_keep_animation").scope == "pet"
        assert Config(tmp_path / "bad", {"click_keep_animation": "yes"}).get("click_keep_animation") is False
    finally:
        dialog.close()


def test_menu_labels_reveal_real_settings_and_second_result(app, tmp_path):
    from petcore.engine.menu_catalog import CORE_MENU_ITEM_MAP
    from petcore.ui.settings.base import reveal_text
    from petcore.ui.settings.coverage import CORE_MENU_SETTINGS_COVERAGE
    from tests.test_petcore_settings import _host

    dialog = SettingsDialog(_host(tmp_path))
    try:
        pages = {e.key: e.page for e in dialog._pages}
        missing = [key for key, (page, _) in CORE_MENU_SETTINGS_COVERAGE.items()
                   if not reveal_text(pages[page], CORE_MENU_ITEM_MAP[key].label)]
        assert missing == []
        app.processEvents()
        dialog.search.setText("切换到动画")
        app.processEvents()
        assert pages["interaction"].tab_container.currentKey() == "animation"
        dialog.search.setText("灵动岛")
        app.processEvents()
        index = next(i for i, e in enumerate(dialog._pages) if e.key == "appearance")
        dialog.nav.setCurrentRow(index)
        app.processEvents()
        assert pages["appearance"].tab_container.currentKey() == "island"
    finally:
        dialog.close()
