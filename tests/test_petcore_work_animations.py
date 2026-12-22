# -*- coding: utf-8 -*-
"""工作状态动画锁：working 只播 work 组，无素材回退待机，结束恢复行为链。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from petcore.config import Config
from petcore.contracts.content import AnimationSpec, CharacterSpec
from petcore.engine.enums import AnimatType, GraphType, ModeType
from petcore.ui.menu_model import MenuModel
from petcore.ui.pet_window import PetWindow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class _Host:
    def __init__(self, characters) -> None:
        self._characters = characters
        self.menu_model = MenuModel()

    def characters(self):
        return list(self._characters)

    def build_menu(self, parent=None):
        return self.menu_model.build(parent)

    def open_settings(self):
        return None

    def reload_mods(self):
        return None

    def open_data_dir(self):
        return None

    def show_about(self):
        return None

    def quit_app(self):
        return None


def _spec(name: str, graph: GraphType) -> AnimationSpec:
    return AnimationSpec(
        name=name,
        graph=graph,
        animat=AnimatType.B_LOOP,
        mode=ModeType.NOMAL,
        path=None,
        locate="ground",
        loop=True,
    )


def _character(*, with_work: bool) -> CharacterSpec:
    animations = [_spec("idle-loop", GraphType.IDEL)]
    if with_work:
        animations.append(_spec("work-loop", GraphType.WORK))
    return CharacterSpec(
        id="work-test",
        name="Work Test",
        root=Path("."),
        media_kind="none",
        animations=tuple(animations),
    )


def _window(tmp_path: Path, *, with_work: bool) -> PetWindow:
    character = _character(with_work=with_work)
    config = Config(tmp_path)
    config.set("character", character.id)
    window = PetWindow(config, tmp_path, _Host([character]))
    window.start(character)
    window._idle_fps_timer.stop()  # noqa: SLF001 - 测试不跑后台节拍
    window._stop_clip()  # noqa: SLF001
    window.dragging = False
    return window


def test_working_locks_to_the_work_clip(app, tmp_path: Path) -> None:
    window = _window(tmp_path, with_work=True)
    calls: list[tuple[str, str]] = []
    window._play_spec = lambda spec, kind: calls.append((spec.name, kind))  # type: ignore[method-assign]
    try:
        assert window._work_lock_active() is False  # noqa: SLF001
        window.set_work_state("working")
        assert window._work_state == "working"  # noqa: SLF001
        assert window._work_lock_active() is True  # noqa: SLF001
        assert calls == [("work-loop", "work")]

        calls.clear()
        window._roll_next()  # noqa: SLF001
        assert calls == [("work-loop", "work")], "工作期间随机动作必须被 work 组替换"
    finally:
        window.shutdown()


def test_working_without_work_clips_keeps_idle(app, tmp_path: Path) -> None:
    window = _window(tmp_path, with_work=False)
    idle_calls: list[bool] = []
    window._play_idle = lambda: idle_calls.append(True)  # type: ignore[method-assign]
    try:
        window._action_kind = "move"  # noqa: SLF001
        window.set_work_state("working")
        assert idle_calls == [True], "没有 work 素材时不能伪造工作动画"
        assert window._work_lock_active() is True  # noqa: SLF001

        idle_calls.clear()
        window._roll_next()  # noqa: SLF001
        assert idle_calls == [True]
    finally:
        window.shutdown()


def test_work_lock_can_be_disabled_and_released(app, tmp_path: Path) -> None:
    window = _window(tmp_path, with_work=True)
    window.config.set("work_animations_only", False)
    calls: list[tuple[str, str]] = []
    window._play_spec = lambda spec, kind: calls.append((spec.name, kind))  # type: ignore[method-assign]
    try:
        window.set_work_state("working")
        assert window._work_lock_active() is False  # noqa: SLF001
        assert calls == [], "关掉开关后 working 不改变当前动画"

        window.config.set("work_animations_only", True)
        window.set_work_state("done")
        assert window._work_state == "done"  # noqa: SLF001
        assert window._work_lock_active() is False  # noqa: SLF001
    finally:
        window.shutdown()


def test_work_lock_does_not_override_drag_or_probe(app, tmp_path: Path) -> None:
    window = _window(tmp_path, with_work=True)
    try:
        window.set_work_state("working")
        window.dragging = True
        assert window._work_lock_active() is False  # noqa: SLF001
        window.dragging = False
        window._edge_probe._mode = "PEEKING"  # noqa: SLF001 - 进入探头接管态
        assert window._work_lock_active() is False  # noqa: SLF001
    finally:
        window.shutdown()


@pytest.fixture
def live_pet(app, tmp_path):
    from dataclasses import replace
    from PySide6.QtGui import QImage

    # 干净检出不含构建生成的 frameseq。用微型 WebP 跑同一真实解码器和 Qt 信号。
    image = QImage(8, 8, QImage.Format.Format_ARGB32)
    image.fill(0xFF336699)
    animations = []
    for name, graph, stamp in (
        ("idle", GraphType.IDEL, "idle"),
        ("原地小憩沉眠", GraphType.DEFAULT, "原地小憩沉眠.g31d4a6b36a29"),
        ("吃午餐", GraphType.DEFAULT, "吃午餐.ge48a70e61d93"),
        ("原地跳跃抓碎头顶物品", GraphType.DEFAULT, "原地跳跃抓碎头顶物品.gccb906c677c7"),
        ("写代码", GraphType.DEFAULT, "写代码.g0441287737cd"),
        ("被鼠标拖拽悬空反馈", GraphType.RAISED_STATIC, "被鼠标拖拽悬空反馈.g31373a860266"),
    ):
        frames = tmp_path / stamp
        frames.mkdir()
        (frames / "meta.json").write_text('{"frames":241,"fps":24}', encoding="utf-8")
        assert image.save(str(frames / "f_0001.webp"))
        data = (frames / "f_0001.webp").read_bytes()
        for index in (35, 36, 42, 112, 126, 127, 156, 165, 166, 188, 189, 190, 191, 204, 206, 223, 241):
            (frames / f"f_{index:04d}.webp").write_bytes(data)
        idle = graph is GraphType.IDEL
        animations.append(AnimationSpec(
            name, graph, AnimatType.B_LOOP if idle else AnimatType.SINGLE,
            frameseq_dir=frames, loop=idle,
        ))
    character = replace(_character(with_work=False), animations=tuple(animations))
    config = Config(tmp_path)
    config.set("edge_probe_enabled", False)
    config.set("click_sound", False)
    window = PetWindow(config, tmp_path, _Host([character]))
    window.start(character)
    try:
        yield window
    finally:
        window.shutdown()


def test_typing_wraps_without_closing_laptop_then_releases(live_pet):
    w = live_pet
    w.set_work_state("working")
    assert w.state.current.name == "写代码"
    clip = w._clip
    assert clip.jump_to_frame(187)
    assert clip.current_frame_number() == 187
    assert clip.jump_to_frame(189)  # 低帧率可越过边界
    assert clip.current_frame_number() == 41
    w.set_work_state("done")
    assert w._clip is clip
    assert clip.current_frame_number() == 188
    assert clip.jump_to_frame(222)
    assert clip.current_frame_number() == 222
    assert clip.jump_to_frame(240)
    _until(lambda: w._clip is not clip)


def _until(predicate):
    from PySide6.QtCore import QDeadlineTimer, QEventLoop

    deadline = QDeadlineTimer(5000)
    while not predicate() and not deadline.hasExpired():
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
    assert predicate()


def test_short_work_finishes_intro_and_can_resume(live_pet):
    w = live_pet
    w.set_work_state("working")
    clip = w._clip
    w.set_work_state("idle")
    assert w._clip is clip
    assert clip.jump_to_frame(41)
    assert clip.current_frame_number() == 188
    w.set_work_state("working")
    assert w._clip is clip
    assert clip.current_frame_number() == 41


def test_throw_wraps_until_physics_stop_then_lands(live_pet):
    w = live_pet
    w.motion.begin_throw(500, -900)
    clip = w._clip
    assert clip.jump_to_frame(188)
    assert clip.current_frame_number() == 34
    w.motion.stop()
    assert w._clip is clip
    assert clip.current_frame_number() == 203
    assert clip.jump_to_frame(240)
    _until(lambda: w._clip is not clip)
    assert w._action_kind == "idle"


def test_throw_rotation_survives_contact_and_eases_back(live_pet):
    w = live_pet
    now = 0.0
    w.effects._clock = lambda: now
    w.effects.arm_throw_egg()
    w.motion.begin_throw(900, 0)
    w.effects.update_throw_egg(900, 0, False)
    w.effects.update_throw_egg(50, 0, True)
    assert w._rotation_angle() == pytest.approx(90)
    w.motion.stop()
    assert not w.effects.throw_egg_active
    assert w._rotation_angle() > 80
    now = 0.18
    assert w._rotation_angle() == pytest.approx(45)
    now = 0.36
    assert w._rotation_angle() == 0


def test_manual_typing_is_single_and_blocked_typing_is_not_auto_selected(live_pet):
    w = live_pet
    assert w.play_animation("写代码")
    assert w._clip.jump_to_frame(205)
    assert w._clip.current_frame_number() == 205
    w.config.set("anim_blocked", ["写代码"])
    w.set_work_state("working")
    assert w.state.current.name != "写代码"


@pytest.mark.parametrize(("name", "stop", "start", "tail"), [
    ("写代码", 78, 36, 78), ("被鼠标拖拽悬空反馈", 90, 34, 90), ("工作加班", 180, 52, 316),
])
def test_sheet_loop_cuts_and_unrecognized_grid(name, stop, start, tail):
    from dataclasses import replace
    from petcore.contracts.content import SheetSpec
    from petcore.engine.action_loop import action_loop

    rows = 45 if name == "工作加班" else 15
    sheet = SheetSpec(Path("sheet.webp"), 640, 360, 8, rows, 8 * rows, 12)
    spec = replace(_spec(name, GraphType.WORK), sheet=sheet)
    loop = action_loop(spec)
    assert loop is not None
    assert loop.target(stop - 1, False) is None
    assert loop.target(stop, False) == start
    assert loop.target(start, True) == tail
    assert action_loop(replace(spec, sheet=replace(sheet, fps=24))) is None


def _controls(window):
    from petcore.ui.menu_actions import install_core_menu
    from petcore.ui.menu_layout import resolve

    model = MenuModel()
    registered, available = install_core_menu(model, window)
    nodes = resolve(None, registered=registered, available=available).nodes
    model.apply_layout([n for n in nodes if n.get("id") == "pet_controls"])
    root = model.build(window)
    return root.actions()[0].menu()


def test_state_menu_takes_over_work_and_returns_to_live_ai(live_pet):
    w = live_pet
    w.set_work_state("working")
    assert w.bubble_state_key == "work"
    controls = _controls(w)
    assert controls.actions()[0].text() == "设置状态"
    menu = controls.actions()[0].menu()
    actions = {a.text(): a for a in menu.actions()}
    assert actions["恢复自动"].isChecked()
    actions["睡觉"].trigger()
    _until(lambda: w.state.current.name == "原地小憩沉眠")
    assert w._clip.jump_to_frame(165)
    assert w._clip.current_frame_number() == 111
    w.set_work_state("idle")
    w.set_work_state("working")
    assert w.state.current.name == "原地小憩沉眠"
    assert w.bubble_state_key == "sleep"
    again = _controls(w).actions()[0].menu()
    assert [a.text() for a in again.actions() if a.isChecked()] == ["睡觉"]
    again.actions()[0].trigger()
    _until(lambda: w._clip.current_frame_number() == 165)
    w._clip.jump_to_frame(240)
    _until(lambda: w.state.current.name == "写代码")
    assert w.bubble_state_key == "work"


def test_state_retains_choice_across_flight_and_filters_blocked(live_pet):
    w = live_pet
    assert w.set_pet_state("吃午餐")
    w._clip.jump_to_frame(190)
    assert w._clip.current_frame_number() == 35
    w.motion.begin_throw(500, -900)
    assert w._action_kind == "throw"
    w.motion.stop()
    w._clip.jump_to_frame(240)
    _until(lambda: w.state.current.name == "吃午餐")
    w.config.set("anim_blocked", ["原地小憩沉眠"])
    assert not w.set_pet_state("原地小憩沉眠")
    assert w.pet_state == "吃午餐"
    assert "原地小憩沉眠" not in dict(w.pet_state_options())
    assert w.set_pet_state("原地跳跃抓碎头顶物品")
    w._clip.jump_to_frame(155)
    assert w._clip.current_frame_number() == 126
    assert w.set_pet_state("")
    assert w._clip.current_frame_number() == 155


def test_controls_grouping_keeps_custom_labels_and_no_fourth_level(live_pet):
    controls = _controls(live_pet)
    grouped = {a.text(): a.menu() for a in controls.actions() if a.menu()}
    assert {"设置状态", "移动与位置", "窗口与显示", "系统与扩展", "黄金回旋"} <= grouped.keys()
    assert all(not a.menu() for m in grouped.values() for a in m.actions())
    assert "控制移动" in [a.text() for a in grouped["移动与位置"].actions()]
    assert "拖动物理" not in [a.text() for a in controls.actions()]


def test_state_picker_tracks_menu_and_pauses_edge_probe(live_pet):
    from petcore.ui.settings.page_interaction import InteractionPage

    w = live_pet
    w.host.window = w
    w.host.config = w.config
    page = InteractionPage(w.host)
    try:
        w.set_edge_probe_enabled(True, persist=False)
        assert w.set_pet_state("原地小憩沉眠")
        assert page.state_picker.currentText() == "睡觉"
        w._edge_probe.maybe_enter()
        assert not w._edge_probe._rest_timer.isActive()
        page.state_picker.activated.emit(page.state_picker.findText("吃饭"))
        assert w.pet_state == "吃午餐"
        assert not page.dirty()
        w.set_visible(False)
        w.set_visible(True)
        assert w.state.current.name == "吃午餐"
        w.set_character(w.character.id, persist=False)
        assert not w.pet_state
        assert page.state_picker.currentText() == "恢复自动"
    finally:
        page.close()


def test_state_menu_preserves_alias_visibility_and_saved_layout(live_pet):
    from petcore.ui.menu_actions import install_core_menu
    from petcore.ui.menu_layout import load_default, resolve

    w = live_pet
    model = MenuModel()
    registered, available = install_core_menu(model, w)
    raw = load_default()
    original = next(n for n in raw["nodes"] if n["id"] == "pet_controls")["children"]
    original[:] = [n for n in original if n["id"] != "pet_state"]
    next(n for n in original if n["id"] == "keyboard_move")["alias"] = "键盘移动"
    next(n for n in original if n["id"] == "edge_probe")["visible"] = False
    resolved = resolve(raw, registered=registered, available=available)
    model.apply_layout([n for n in resolved.nodes if n.get("id") == "pet_controls"])
    root = model.build(w)
    controls = root.actions()[0].menu()
    assert controls.actions()[0].text() == "设置状态"
    movement = next(a.menu() for a in controls.actions() if a.text() == "移动与位置")
    labels = [a.text() for a in movement.actions()]
    assert "键盘移动" in labels and "边缘探头" not in labels
    assert all(n["type"] != "submenu" for n in original)


def test_click_keeps_live_animation_and_feedback(live_pet):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    w = live_pet
    assert w.set_pet_state("原地小憩沉眠")
    clip = w._clip
    assert clip.jump_to_frame(111)
    w.config.set("click_keep_animation", True)
    w.config.set("golden_spin_on_click", True)
    w.config.set("click_show_balance", False)
    w.config.set("click_squash_enabled", True)
    seen = []
    w.add_click_listener(seen.append)
    QTest.mouseClick(w, Qt.MouseButton.LeftButton)
    assert seen == [w]
    assert w._clip is clip and clip.current_frame_number() == 111
    assert w.effects.squash_active
    assert w.effects.spin_active and not w.effects.spin_pending
