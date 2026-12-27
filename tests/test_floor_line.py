import random
from random import Random
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from pet import catalog, settings_search
from pet.config import Config
from pet.modern_settings_dialog import ModernSettingsDialog
from pet.movement import wander_target_y
from pet.pet_sprite import INTERACTION_NORMAL, PetSprite
from pet.screen_host.host import ScreenHost
from pet.settings_widgets import SettingRow
from pet.window import PetWindow
from tests.test_input_controller_drag import _move, _press, _release
from tests.test_move_sync import MOVE, _make_win
from tests.test_move_sync import FakeLibrary as WindowLibrary
from tests.test_settings_domain_split import _domain_tabs
from tests.test_sprite_behavior import FakeLibrary as SpriteLibrary

KEY = "floor_line_enabled"
WORK_AREA = QRect(0, 10, 1800, 1000)


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _overlay(cfg, bounds=WORK_AREA, start_y=100):
    library = SpriteLibrary(idles=["idle"], turns=[], moves=["walk"], clicks=[])
    sprite = PetSprite(library, pos=QPointF(500, start_y), scale=0.5)
    overlay = SimpleNamespace(sprites=[sprite])
    host = ScreenHost(None, overlay, bounds)
    host.set_activity([(None, bounds)])
    host.behavior.config = cfg
    host.behavior.predict_enabled = False
    return host, sprite


def _targets(host, sprite, start_y, count=200):
    host.behavior.rng = Random(38)
    targets = []
    for _ in range(count):
        sprite.set_pos(QPointF(500, start_y))
        assert host.behavior.play_move_once(sprite, "walk")
        targets.append(host.behavior._states[sprite].move_target.y())
        start_y = targets[-1]
    return targets


def _expected_bounds(bounds, height, margin):
    """这条开关开着时纵向只有一个值：地面线（不是一条带）。

    口径来自用户 2026-12-01："去掉 y 轴就行"——所以这里 lo == hi，随机不出任何上下摆动。
    """
    line = int(max(bounds.top() + margin, bounds.bottom() - height - margin))
    return (line, line)


def test_enabled_targets_stay_on_screen_floor_line(app, tmp_path):
    cfg = Config(base=tmp_path)
    cfg.set(KEY, True)
    areas = [WORK_AREA, QRect(1800, 220, 1600, 740)]
    for area in areas:
        host, sprite = _overlay(cfg, area.translated(-area.x(), 0))
        height = sprite.rect().height()
        lo, hi = _expected_bounds(area, height, host.behavior.margin)
        targets = _targets(host, sprite, area.top() + 100)
        print(f"work={area.top()}..{area.bottom()} body={height} line={lo}..{hi} n=200 y={min(targets)}..{max(targets)}")
        assert lo <= min(targets) <= max(targets) <= hi


def test_disabled_targets_match_old_algorithm_value_for_value(app, tmp_path):
    cfg = Config(base=tmp_path)
    host, sprite = _overlay(cfg)
    y = 300
    actual = _targets(host, sprite, y)
    rng = Random(38)
    expected = []
    for _ in actual:
        rng.choice([-1, 1])
        rng.randint(host.behavior.min_distance, host.behavior.max_distance)
        y = wander_target_y(y, WORK_AREA.top(), WORK_AREA.bottom(), sprite.rect().height(),
                            host.behavior.margin, rng)
        expected.append(y)
    assert actual == expected
    print(f"off: {len(actual)}/{len(expected)} identical")


@pytest.mark.parametrize("enabled", [True, False])
def test_classic_wander_targets(app, tmp_path, monkeypatch, enabled):
    win = _make_win(tmp_path, monkeypatch, WindowLibrary(move_frames=10))
    win.cfg.set(KEY, enabled)
    state = random.getstate()
    random.seed(38)
    try:
        sp = win._move_space()
        y = sp.vp.y() + sp.sbr.y()
        height = sp.sbr.height()
        margin = catalog.MOVE_MARGIN
        rng = Random(38)
        actual, expected = [], []
        for _ in range(200):
            assert win._try_move(MOVE)
            actual.append(win._move_plan["target_y"] + sp.sbr.y())
            win._cancel_move()
            rng.choice([-1, 1])
            rng.randint(catalog.MOVE_MIN_PX, catalog.MOVE_MAX_PX)
            expected.append(wander_target_y(y, sp.avail.top(), sp.avail.bottom(), height, margin, rng))
        if enabled:
            lo, hi = _expected_bounds(sp.avail, height, margin)
            print(f"classic on: line={lo}..{hi} n=200 y={min(actual)}..{max(actual)}")
            assert lo <= min(actual) <= max(actual) <= hi
        else:
            assert actual == expected
            print(f"classic off: {len(actual)}/{len(expected)} identical")
    finally:
        random.setstate(state)
        win.close()


def test_tiny_work_area_freezes_y(app, tmp_path):
    cfg = Config(base=tmp_path)
    cfg.set(KEY, True)
    host, sprite = _overlay(cfg, QRect(0, 70, 1800, 90))
    sprite.set_pos(sprite.pos)
    y = sprite.pos.y()
    assert _targets(host, sprite, y, 4) == [y] * 4
    host.tick(0.016)
    assert sprite.interaction_state == INTERACTION_NORMAL
    print(f"tiny: y={y} (4 targets + tick)")


@pytest.mark.parametrize("from_drag", [True, False], ids=["drag", "restore"])
def test_overlay_returns_without_teleporting(app, tmp_path, from_drag):
    cfg = Config(base=tmp_path)
    cfg.set(KEY, True)
    host, sprite = _overlay(cfg, start_y=650 if from_drag else 110)
    if from_drag:
        grab = sprite.pos + QPointF(10, 10)
        above = QPointF(grab.x(), 120)
        sprite.on_press(grab)
        sprite.begin_drag()
        host.behavior.on_drag_started(sprite)
        sprite.on_move(above)
        host.tick(0.016)
        assert sprite.pos.y() == 110
        sprite.on_release(above)
        host.behavior.on_drag_released(sprite)
    before = sprite.pos.y()
    lo, _ = _expected_bounds(WORK_AREA, sprite.rect().height(), host.behavior.margin)
    assert before < lo
    host.tick(0.016)
    first_frame = sprite.pos.y()
    for _ in range(250):
        host.tick(0.016)
        if sprite.interaction_state == INTERACTION_NORMAL:
            break
    print(f"overlay {from_drag=}: {before:.2f} -> {first_frame:.2f} -> {sprite.pos.y():.2f}")
    assert before < first_frame < lo <= sprite.pos.y()
    assert sprite.interaction_state == INTERACTION_NORMAL
    assert sprite.body_rect().bottom() <= WORK_AREA.bottom() + 1


@pytest.mark.parametrize("from_drag", [True, False], ids=["drag", "restore"])
def test_classic_returns_without_teleporting(app, tmp_path, monkeypatch, from_drag):
    cfg = Config(base=tmp_path)
    cfg.set(KEY, True)
    cfg.set("rx", 0.5)
    cfg.set("ry", 0.24)
    win = PetWindow(WindowLibrary(move_frames=10), cfg)
    monkeypatch.setattr(win, "_is_in_interactive_area", lambda _pos: True)
    try:
        if from_drag:
            local = QPointF(10, 10)
            press = QPointF(win.mapToGlobal(local.toPoint()))
            above = QPointF(press.x(), 50)
            win.mousePressEvent(_press(local, press))
            win.mouseMoveEvent(_move(local, above))
            win.mouseReleaseEvent(_release(local, above))
        sp = win._move_space()
        y_offset = sp.sbr.y()
        before = sp.vp.y() + y_offset
        lo, _ = _expected_bounds(sp.avail, sp.sbr.height(), catalog.MOVE_MARGIN)
        assert before < lo
        if not from_drag:
            win._pick_next()
        assert win._physics_mode == "throw"
        for _ in range(4):
            win._tick_throw_physics()
        first_frame = win._virtual_pos().y() + y_offset
        for _ in range(250):
            if win._physics_mode is None:
                break
            win._tick_throw_physics()
        after = win._virtual_pos().y() + y_offset
        print(f"classic {from_drag=}: {before} -> {first_frame} -> {after}")
        assert before < first_frame < lo <= after
        assert win._physics_mode is None
    finally:
        win.close()


def test_setting_in_desktop_motion_group_defaults_off_and_round_trips(app, tmp_path):
    cfg = Config(base=tmp_path)
    dialog = ModernSettingsDialog(cfg, include_ai=False)
    try:
        tabs = _domain_tabs(dialog, "桌宠")
        tabs.setCurrentKey("motion_collision")
        rows = tabs.stack.currentWidget().findChildren(SettingRow, f"settingRow_{KEY}")
        assert len(rows) == 1, "desktop motion setting missing or duplicated"
        row = rows[0]
        assert row in settings_search.find_matches([row], "屏幕底部")
        assert row.control.accessibleDescription() == row.hint_label.text() + row.scope_note.text()
        assert "松手它会自己走回去" in row.hint_label.text()
        assert cfg.get(KEY) is row.control.isChecked() is False
        QTest.keyClick(row.control, Qt.Key.Key_Space)
        assert row.control.isChecked()
        assert dialog._write_config()
        assert Config(base=tmp_path).get(KEY) is True
        print(f"settings: {row.label.text()} / default=False / saved=True / {row.hint_label.text()}")
    finally:
        dialog.close()
