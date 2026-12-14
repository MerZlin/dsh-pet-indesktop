from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from petcore.config import Config
from petcore.contracts.content import CharacterSpec
from petcore.engine import collision as col
from petcore.ui.pet_manager import PetManager


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _FakeHost:
    def __init__(self, characters):
        self._characters = characters
        self.pets = None
        self.tray = None

    def characters(self):
        return list(self._characters)

    def character_for(self, character_id):
        for character in self._characters:
            if character.id == character_id:
                return character
        return self._characters[0]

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


def _fallback() -> CharacterSpec:
    return CharacterSpec(
        id="fallback",
        name="Fallback",
        root=Path("."),
        media_kind="none",
        animations=(),
    )


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 纯引擎测试


def test_swept_circle_chain_detects_fast_tunneling() -> None:
    # A jumps cleanly past B in one tick (prev at x=0, curr at x=300; B static at x=120).
    a_prev = col.circles_from_rect((0.0, 100.0, 80.0, 80.0))
    a_curr = col.circles_from_rect((300.0, 100.0, 80.0, 80.0))
    b_rect = col.circles_from_rect((120.0, 100.0, 80.0, 80.0))
    hit, t, nx, ny, _ov, _cx, _cy = col.swept_circle_chain_collision(
        a_prev, a_curr, b_rect, b_rect
    )
    assert hit is True
    assert 0.0 < t < 1.0
    assert nx > 0.9
    assert abs(ny) < 0.1

    # Far pair on different Y must be rejected quickly.
    far_b = col.circles_from_rect((120.0, 500.0, 80.0, 80.0))
    assert col.swept_circle_chain_collision(a_prev, a_curr, far_b, far_b)[0] is False


def test_solve_multi_body_pulls_back_swept_tunnel_and_reflects() -> None:
    a_prev_rect = (0.0, 100.0, 80.0, 80.0)
    b_rect = (120.0, 100.0, 80.0, 80.0)
    a_curr = col.CollisionBody(300.0, 100.0, 80.0, 80.0, vx=2000.0, vy=0.0, slot=0)
    b_curr = col.CollisionBody(120.0, 100.0, 80.0, 80.0, vx=0.0, vy=0.0, slot=1)

    pairs, combined, _hist = col.solve_multi_body(
        [a_curr, b_curr],
        prev_circles={
            0: col.circles_from_rect(a_prev_rect),
            1: col.circles_from_rect(b_rect),
        },
        prev_positions={0: (0.0, 100.0), 1: (120.0, 100.0)},
    )
    assert len(pairs) == 1
    assert pairs[0].swept is True
    dvx_a, _dvy_a, dx_a, _dy_a = combined[0]
    dvx_b, _dvy_b, _dx_b, _dy_b = combined[1]
    assert dvx_a < -500.0, "高速穿透方必须反向减速/反弹"
    assert dvx_b > 500.0, "被撞方必须获得正向冲量"
    # Pulled back to left of B rather than staying behind B at x=300.
    assert a_curr.x + dx_a < b_curr.x


def test_solve_multi_body_dragged_body_infinite_mass_and_inelastic() -> None:
    drag = col.CollisionBody(100.0, 100.0, 80.0, 80.0, vx=600.0, vy=0.0, dragging=True, slot=0)
    other = col.CollisionBody(150.0, 100.0, 80.0, 80.0, vx=0.0, vy=0.0, slot=1)
    pairs, combined, _hist = col.solve_multi_body([drag, other])
    assert len(pairs) == 1
    assert combined[0] == pytest.approx((0.0, 0.0, 0.0, 0.0))
    dvx_b, _dvy_b, dx_b, _dy_b = combined[1]
    assert dx_b > 0.0
    # e=0 inelastic transfer -> dvx_b == 600.0 (not 1.82 * 600).
    assert dvx_b == pytest.approx(600.0, abs=1.0)


def test_solve_multi_body_three_body_pileup_converges() -> None:
    bodies = [
        col.CollisionBody(100.0, 100.0, 80.0, 80.0, slot=0),
        col.CollisionBody(120.0, 100.0, 80.0, 80.0, slot=1),
        col.CollisionBody(140.0, 100.0, 80.0, 80.0, slot=2),
    ]
    pairs, combined, _hist = col.solve_multi_body(bodies)
    assert len(pairs) >= 2
    assert combined[0][2] < 0.0
    assert combined[2][2] > 0.0


def test_walk_push_speed_factor_is_strictly_slower_than_normal() -> None:
    equal = col.walk_push_speed_factor(1.0, [1.0])
    assert equal == pytest.approx(0.5)
    heavy = col.walk_push_speed_factor(2.5, [0.5])
    assert col.WALK_PUSH_MIN_FACTOR <= heavy <= col.WALK_PUSH_MAX_FACTOR < 1.0
    light = col.walk_push_speed_factor(0.5, [2.5])
    assert col.WALK_PUSH_MIN_FACTOR <= light < equal
    chain = col.walk_push_speed_factor(1.0, [1.0, 1.0])
    assert col.WALK_PUSH_MIN_FACTOR <= chain < equal


# ---------------------------------------------------------------- Qt 集成测试


def _make_manager(tmp_path: Path, *, scale: float = 0.4, clock=None):
    config = Config(tmp_path)
    config.set("character", "fallback")
    config.set("collision_sound", False)
    config.set("scale", scale)
    config.set("no_move", True)
    host = _FakeHost([_fallback()])
    manager = PetManager(host, tmp_path, config, clock=clock)
    host.pets = manager
    primary = manager.create_primary(_fallback())
    child = manager.spawn()
    assert child is not None
    return manager, host, primary, child


def test_already_thrown_pet_bounces_and_syncs_motion_position(app, tmp_path: Path) -> None:
    clock = _FakeClock()
    manager, _host, primary, child = _make_manager(tmp_path, clock=clock)
    try:
        primary.move(100, 300)
        child.move(320, 300)
        primary.motion.set_velocity(800.0, 0.0)
        assert primary.motion.thrown is True

        # Tick collision: primary (already thrown) hits child.
        manager._tick_collision()
        vx_a, _vy_a = primary.motion.velocity()
        vx_b, _vy_b = child.motion.velocity()
        assert vx_a < 200.0, "已抛掷桌宠撞击后速度必须被反射/衰减，不可原速穿模"
        assert vx_b > 300.0, "被撞桌宠必须进入抛掷反弹"
        assert child.motion.thrown is True
        assert primary.motion._x == pytest.approx(float(primary.x()), abs=1.5)
        assert primary.motion._y == pytest.approx(float(primary.y()), abs=1.5)
    finally:
        manager.shutdown()


def test_fast_thrown_pet_swept_caught_and_never_tunnels(app, tmp_path: Path) -> None:
    clock = _FakeClock()
    manager, _host, primary, child = _make_manager(tmp_path, clock=clock)
    try:
        # Tick 1: primary to the left of child (no overlap yet).
        primary.move(40, 300)
        child.move(360, 300)
        manager._tick_collision()

        # Tick 2: simulate a huge single-tick jump past child at high speed.
        clock.advance(0.016)
        primary.motion.set_velocity(2400.0, 0.0)
        primary.move(660, 300)
        primary.motion.sync_position(660.0, 300.0)
        manager._tick_collision()

        assert primary.x() < child.x(), "高速扫掠命中后应回拉至接触侧，不得穿到对方身后"
        assert primary.motion.velocity()[0] < 400.0
        assert child.motion.thrown is True
        assert child.motion.velocity()[0] > 500.0
    finally:
        manager.shutdown()


def test_dragged_pet_slow_pushes_within_bounds_and_fast_smacks(app, tmp_path: Path) -> None:
    clock = _FakeClock()
    manager, _host, primary, child = _make_manager(tmp_path, clock=clock)
    try:
        # Slow drag pushes child smoothly without launching into thrown.
        primary.move(100, 300)
        child.move(360, 300)
        primary.dragging = True
        primary.state.dragging = True
        manager._tick_collision()

        clock.advance(0.05)
        primary.move(120, 300)  # overlaps child slightly at ~400? No, 0.4 scale w=256, 120+256=376 > 360
        # Ensure slow velocity: 20px / 0.2s = 100 px/s (< 300 HIT_MIN_DV).
        clock.advance(0.15)
        primary.move(125, 300)
        before_child_x = child.x()
        manager._tick_collision()
        assert primary.x() == 125, "拖拽中的桌宠不应被碰撞推走"
        assert child.x() > before_child_x, "慢拖应平滑推开另一只桌宠"
        assert child.motion.thrown is False

        # Fast drag smacks child into thrown!
        primary.move(100, 300)
        child.move(340, 300)
        clock.advance(0.016)
        manager._tick_collision()
        clock.advance(0.016)
        primary.move(130, 300)  # 30px / 0.016s = 1875 px/s -> fast smack!
        manager._tick_collision()
        assert child.motion.thrown is True
        assert child.motion.velocity()[0] > 300.0
    finally:
        manager.shutdown()


def test_walking_pet_pushes_standing_pet_slower_than_normal_without_tunneling(
    app, tmp_path: Path
) -> None:
    clock = _FakeClock()
    manager, _host, primary, child = _make_manager(tmp_path, clock=clock)
    try:
        # First measure unobstructed walk distance over 10 frames of +4px each.
        primary.move(60, 300)
        child.move(540, 300)  # far away
        start_free = primary.x()
        for _ in range(10):
            dx, _dy, blocked = manager.resolve_walk_step(primary, 4.0, 0.0)
            assert blocked is False
        normal_travel = primary.x() - start_free
        assert normal_travel == pytest.approx(40.0, abs=1.0)

        # Now place child right in front of primary (0.4 scale -> body width = 256).
        primary.move(100, 300)
        child.move(356, 300)  # flush contact
        start_a = primary.x()
        start_b = child.x()
        for _ in range(10):
            _dx, _dy, blocked = manager.resolve_walk_step(primary, 4.0, 0.0)
            assert blocked is False
            # Never overlap / tunnel through child!
            a_rect = primary.body_rect()
            b_rect = child.body_rect()
            assert a_rect[0] + a_rect[2] <= b_rect[0] + 2

        pushed_travel_a = primary.x() - start_a
        pushed_travel_b = child.x() - start_b
        assert 0 < pushed_travel_a < normal_travel, "推动者速度必须明显低于正常移动速度"
        assert 0 < pushed_travel_b < normal_travel, "被推动者速度必须明显低于正常移动速度"
        assert pushed_travel_a == pytest.approx(20.0, abs=2.0)
        assert pushed_travel_b == pytest.approx(20.0, abs=2.0)
    finally:
        manager.shutdown()


def test_walking_pet_blocked_by_locked_pet_aborts_cleanly_and_never_teleports(
    app, tmp_path: Path
) -> None:
    clock = _FakeClock()
    manager, _host, primary, child = _make_manager(tmp_path, clock=clock)
    try:
        primary.move(100, 300)
        child.move(356, 300)
        child.config.set("lock_position", True)

        # Install a walk plan heading through locked child to x=500.
        primary._move_plan = {
            "spec": "walk",
            "start_x": 100.0,
            "start_y": 300.0,
            "target_x": 500.0,
            "target_y": 300.0,
            "last_x": 100.0,
            "last_y": 300.0,
            "fx": 100.0,
            "fy": 300.0,
            "loops": 1,
            "frames_per_loop": 20,
            "total_frames": 20,
            "curve": None,
            "blocked_since": None,
        }
        primary._action_kind = "move"

        # Step repeatedly; child must not move and primary must not tunnel.
        for _ in range(5):
            _dx, _dy, blocked = manager.resolve_walk_step(primary, 8.0, 0.0)
            assert blocked is True
            assert child.x() == 356
            assert primary.x() <= 100 + 2

        # Finishing move must NOT teleport primary across child to target_x=500.
        primary._finish_move()
        assert primary.x() < child.x(), "_finish_move 不得瞬移穿过被挡住的桌宠"
    finally:
        manager.shutdown()
