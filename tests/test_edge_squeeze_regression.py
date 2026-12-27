# -*- coding: utf-8 -*-
"""边缘探头受挤后的可见性与档案恢复。"""
import pytest
from PySide6.QtCore import QPointF, QRect

from pet.overlay_shell import OverlayShell
from pet.sprite_edge_probe import (
    EDGE_IDLE_SECONDS, EDGE_REST_SECONDS, EDGE_STRAIGHTEN_MS,
    ENTERING, OFF, PEEKING, RETURNING, STRAIGHTENING,
)
from tests.test_sprite_edge_probe import (
    BOUNDS, _drive_to_peeking, _run, _sprite, _visible_ratio, _world,
)


@pytest.mark.parametrize("mode", [ENTERING, STRAIGHTENING, RETURNING])
def test_outward_separation_exits_partial_exposure_during_transition(mode):
    world, clock = _world()
    sprite = _sprite()
    if mode == ENTERING:
        _run(world, clock, [sprite], EDGE_REST_SECONDS + 0.1)
    else:
        _drive_to_peeking(world, clock, [sprite])
        assert world.on_sprite_clicked(sprite)
        if mode == RETURNING:
            _run(world, clock, [sprite], EDGE_STRAIGHTEN_MS / 1000 + EDGE_IDLE_SECONDS)
        _run(world, clock, [sprite], 0.1)
    assert world.mode_of(sprite) == mode
    assert sprite.probe_active

    dx = -BOUNDS.width()
    world.on_collision_separation(sprite, dx)
    sprite.set_pos(sprite.pos + QPointF(dx, 0))

    assert world.mode_of(sprite) == OFF
    assert BOUNDS.contains(sprite.body_rect())


def test_peeking_recovers_exposure_without_further_separation():
    world, clock = _world()
    sprite = _sprite()
    _drive_to_peeking(world, clock, [sprite])
    sprite.set_pos(sprite.pos - QPointF(BOUNDS.width(), 0))
    assert _visible_ratio(sprite) < 0.2

    _run(world, clock, [sprite], 1.2)

    assert world.mode_of(sprite) == PEEKING
    assert _visible_ratio(sprite) >= sprite.probe_exposure - 0.01


def test_sprite_geometry_skips_out_of_range_ratios():
    sprite = _sprite(bounds=False)
    sprite.set_pos(QPointF(-384, 620))

    geometry = OverlayShell._sprite_geometry(None, sprite, BOUNDS)

    assert geometry is None


def test_restore_out_of_range_ratios_clamps_body_to_work_area():
    bounds = QRect(-1280, 40, 1280, 720)
    sprite = _sprite(bounds=False)

    pos = OverlayShell._pos_from_ratios(None, -0.05, 1.05, sprite, bounds)
    sprite.set_pos(pos)
    body = sprite.body_rect()

    assert bounds.contains(body), body.getRect()
