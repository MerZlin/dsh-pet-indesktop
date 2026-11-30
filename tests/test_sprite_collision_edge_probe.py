from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPointF, QRect

from pet.pet_sprite import INTERACTION_THROWN, PetSprite
from pet.sprite_collision import SpriteCollisionWorld
from pet.sprite_edge_probe import OFF, PEEKING, STRAIGHTENED, SpriteEdgeProbeWorld
from pet.sprite_physics import ThrowPhysicsController
from pet.sprite_throw_egg import create_throw_egg_world
from pet.window_effects import rotated_region_bounds

BOUNDS = QRect(0, 0, 1200, 900)
DT = 1 / 60
ASSETS = Path(__file__).resolve().parents[1] / "assets" / "characters"


def _place_body(sprite, x, y):
    offset = sprite.body_rect().topLeft() - sprite.rect().topLeft()
    sprite.set_pos(QPointF(x - offset.x(), y - offset.y()))


def _visible_body(sprite, bounds):
    return rotated_region_bounds(sprite.body_rect(), sprite.rect(), sprite.probe_angle).intersected(bounds)


class _School:
    def __init__(self, side, *, bounds=BOUNDS, main=None, host=None, advance_screen_sync=None,
                 body_y=None):
        self.now = 0.0
        self.side = side
        self.bounds = bounds
        self.advance_screen_sync = advance_screen_sync
        self.probe = host.probe if host else SpriteEdgeProbeWorld({"edge_probe_enabled": True}, bounds, clock=lambda: self.now)
        self.collision = host.collision if host else SpriteCollisionWorld(clock=lambda: self.now)
        self.physics = host.physics if host else ThrowPhysicsController(bounds)
        if host is None:
            self.collision.on_probe_separation = self.probe.on_collision_separation
        self.hits = []
        self.collision.add_collision_listener(self.hits.append)
        self.main = main if main is not None else self.new_sprite()
        body = self.main.body_rect()
        x = bounds.left() if side == "left" else bounds.right() + 1 - body.width()
        y = bounds.center().y() - body.height() // 2 if body_y is None else body_y
        _place_body(self.main, x, y)
        for _ in range(52):
            self.tick()
        assert self.probe.mode_of(self.main) == PEEKING
        self.entry_width = _visible_body(self.main, bounds).width()
        assert self.entry_width > 0

    def new_sprite(self):
        library = SimpleNamespace(character_id="shenshen", geometry_root=ASSETS / "shenshen" / "videos")
        sprite = PetSprite(library, scale=0.72)
        sprite.set_bounds(self.bounds)
        return sprite

    def tick(self, children=()):
        self.now += DT
        sprites = [self.main, *children]
        results = self.collision.tick(sprites, DT)
        self.physics.tick(sprites, DT)
        self.probe.tick(sprites, DT)
        for sprite in sprites:
            sprite.advance(DT)
        if self.advance_screen_sync is not None:
            self.advance_screen_sync(DT)
        return results

    def straighten(self):
        assert self.probe.on_sprite_clicked(self.main)
        for _ in range(20):
            self.tick()
        assert self.probe.mode_of(self.main) == STRAIGHTENED
        assert self.main.probe_active

    def pressure(self, children):
        visible_widths = []
        separated = False
        for frame in range(66):
            for index, child in enumerate(children):
                gap = 1 + index * 2 + frame % 2
                anchor = self.main.body_rect()
                _place_body(child, anchor.x() + (gap if self.side == "left" else -gap), anchor.y() + index)
            results = self.tick(children)
            assert all(result.j == 0 for result in results)
            separated |= any(result.sep > 0 for result in results)
            visible_widths.append(_visible_body(self.main, self.bounds).width())
        assert separated
        assert not self.hits
        for _ in range(30):
            self.tick()
            visible_widths.append(_visible_body(self.main, self.bounds).width())
        return visible_widths


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize(("pose", "count"), [(PEEKING, 3), (PEEKING, 16), (STRAIGHTENED, 3)])
def test_edge_pose_exits_before_school_pressure_can_push_the_body_offscreen(side, pose, count):
    school = _School(side)
    if pose == STRAIGHTENED:
        school.straighten()
    children = [school.new_sprite() for _ in range(count)]
    for index, sprite in enumerate([school.main, *children]):
        sprite._collision_id = f"slot-{index:02d}"

    widths = school.pressure(children)

    assert widths[-31] > 0, "body projection vanished while still under pressure"
    assert min(widths) > 0, "body projection vanished before or after release"
    assert BOUNDS.contains(school.main.body_rect()), "body escaped after release"
    assert school.probe.mode_of(school.main) == OFF
    assert school.main.probe_exposure == 1.0


@pytest.mark.parametrize("side", ["left", "right"])
def test_peek_without_pressure_remains_in_place(side):
    school = _School(side)
    initial = QPointF(school.main.pos)
    for _ in range(96):
        school.tick()
    assert school.probe.mode_of(school.main) == PEEKING
    assert school.main.pos == initial
    assert _visible_body(school.main, BOUNDS).width() == school.entry_width


@pytest.mark.parametrize("side", ["left", "right"])
def test_real_impact_still_cancels_the_peek(side):
    school = _School(side)
    child = school.new_sprite()
    body = school.main.body_rect()
    outward = -1 if side == "left" else 1
    _place_body(child, body.x() - outward * 80, body.y())
    child.set_velocity(QPointF(outward * 1600, 0))
    from pet.overlay_shell import OverlayShell

    host = SimpleNamespace(probe=school.probe, overlay=SimpleNamespace(sprites=[school.main, child]),
                           throw_egg=create_throw_egg_world(BOUNDS, probe=school.probe))
    shell = SimpleNamespace(_host_for_collision=lambda _event: host)
    school.collision.add_collision_listener(lambda event: OverlayShell._on_collision_probe(shell, event))

    school.tick([child])

    assert len(school.hits) == 1
    assert school.hits[0].probe_exits == (school.main.collision_id,)
    assert host.throw_egg.is_active(school.main)
    assert school.probe.mode_of(school.main) == OFF
    assert school.main.probe_exposure == 1.0
    assert abs(school.main.velocity.x()) >= school.collision.hit_min_dv
    assert not _visible_body(school.main, school.bounds).isEmpty()


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("top_margin", [0, 48])
def test_same_tick_impact_keeps_edge_pose_on_its_screen(side, top_margin, monkeypatch):
    short = QRect(0 if side == "left" else BOUNDS.width(), 300, BOUNDS.width(), BOUNDS.height())
    tall = QRect(BOUNDS.width() if side == "left" else 0, 0, BOUNDS.width(), 1400)
    school = _School(side, bounds=short, body_y=short.top() + top_margin)
    main = school.main
    main.set_clamp_rects((short, tall))
    child = school.new_sprite()
    child.set_clamp_rects((short, tall))
    before = QPointF(main.pos)
    body = main.body_rect()
    offset = body.topLeft() - main.rect().topLeft()
    outward = -1 if side == "left" else 1
    _place_body(child, body.x() - outward * 80, body.y() + 80)
    child.set_velocity(QPointF(outward * 1600, -600))
    writes = []
    set_pos = main.set_pos

    def record_position(request):
        set_pos(request)
        writes.append((main.probe_exposure, main.interaction_state, QPointF(request), QPointF(main.pos)))

    monkeypatch.setattr(main, "set_pos", record_position)
    results = school.tick([child])

    assert len(school.hits) == 1
    assert school.hits[0].probe_exits == (main.collision_id,)
    assert len(results) == 1
    result, = results
    dx, dy = ((result.sep_dx_a, result.sep_dy_a) if result.a == main.collision_id
              else (result.sep_dx_b, result.sep_dy_b))
    assert dx * outward > 0 and dy < 0
    edge_x = short.left() if side == "left" else short.right() + 1 - body.width()
    edge = QPointF(edge_x - offset.x(), before.y())
    candidate = edge + QPointF(dx, dy)
    expected = QPointF(edge.x(), max(short.top() - offset.y(), candidate.y()))
    assert writes[:2] == [(1.0, INTERACTION_THROWN, before, edge),
                          (1.0, INTERACTION_THROWN, candidate, expected)]
    assert school.probe.mode_of(main) == OFF
    assert main.standing_rect() == short
    assert short.contains(main.body_rect())
    assert not tall.intersects(main.body_rect())

