from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import math
import random
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from petcore.config import Config
from petcore.content.legacy import load_character
from petcore.contracts.content import AnimationSpec, CharacterSpec
from petcore.engine.animation_policy import AnimationPolicy
from petcore.engine.catalog import GraphCatalog
from petcore.engine.enums import AnimatType, GraphType, ModeType


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 语义动画匹配


def test_social_anims_matches_shenshen_semantics_and_respects_blocked() -> None:
    from petcore.engine.social_anims import (
        eat_animation_names,
        pick_ritual_animations,
        pick_social_animation,
    )

    character = load_character("shenshen", frameseq_mode="off")
    assert character is not None
    catalog = GraphCatalog(character.animations)
    policy = AnimationPolicy()

    eat_pool = eat_animation_names(catalog, policy)
    assert len(eat_pool) >= 20
    assert "吃Token" in eat_pool
    assert "涮火锅" in eat_pool
    assert "大口吃零食" in eat_pool
    assert "是啊，吃什么" not in eat_pool

    giggle = pick_social_animation(catalog, policy, "giggle", rng=random.Random(1))
    assert giggle is not None
    assert any(tok in giggle for tok in ("咯咯笑", "害羞惊讶", "开心跃动"))

    greet = pick_social_animation(catalog, policy, "greet", rng=random.Random(2))
    assert greet is not None
    assert any(tok in greet for tok in ("挥手", "礼仪", "跃动"))

    slam = pick_social_animation(catalog, policy, "slam", rng=random.Random(3))
    assert slam in ("原地敲击桌面互动", "用鲸鱼尾巴拍打地面")

    chat = pick_social_animation(catalog, policy, "chat", rng=random.Random(4))
    assert chat is not None

    # anim_blocked 必须严格生效
    blocked_policy = AnimationPolicy(
        blocked=frozenset({"原地敲击桌面互动", "用鲸鱼尾巴拍打地面"})
    )
    slam_fallback = pick_social_animation(catalog, blocked_policy, "slam", rng=random.Random(5))
    assert slam_fallback not in ("原地敲击桌面互动", "用鲸鱼尾巴拍打地面")

    # 干饭祭典多只宠尽量分配不同的吃动画
    choices = pick_ritual_animations(
        [(catalog, policy)] * 4, "eat", rng=random.Random(7)
    )
    assert len(choices) == 4
    assert len(set(choices)) == 4
    assert all(name in eat_pool for name in choices)


def test_social_anims_gracefully_falls_back_on_minimal_character() -> None:
    from petcore.engine.social_anims import pick_social_animation

    minimal = GraphCatalog(
        [
            AnimationSpec(
                name="idle_only",
                graph=GraphType.IDEL,
                animat=AnimatType.B_LOOP,
                mode=ModeType.NOMAL,
                loop=True,
            ),
            AnimationSpec(
                name="poke_react",
                graph=GraphType.TOUCH_BODY,
                animat=AnimatType.SINGLE,
                mode=ModeType.NOMAL,
                loop=False,
            ),
        ]
    )
    policy = AnimationPolicy()
    for tag in ("eat", "giggle", "greet", "chat", "slam"):
        picked = pick_social_animation(minimal, policy, tag, rng=random.Random(0))
        assert picked in ("poke_react", "idle_only")


# ---------------------------------------------------------------- 预制词库与解析


def test_builtin_social_scripts_library_quality() -> None:
    from petcore.storage.social_scripts import VALID_ANIMS, load_builtin_scripts

    scripts = load_builtin_scripts()
    assert len(scripts) >= 150, f"内置多轮脚本至少 150 组，实际 {len(scripts)}"
    ids = [s.id for s in scripts]
    assert len(set(ids)) == len(ids), "脚本 id 不允许重复"
    fingerprints = {tuple(t.text for t in s.turns) for s in scripts}
    assert len(fingerprints) == len(scripts), "脚本内容不允许重复"
    themes = {s.theme for s in scripts}
    assert {"eat", "giggle", "chat", "greet"}.issubset(themes)
    for script in scripts:
        assert 2 <= len(script.turns) <= 4, script.id
        for turn in script.turns:
            assert turn.speaker in (0, 1)
            assert 1 <= len(turn.text) <= 60
            assert turn.anim in VALID_ANIMS
            assert 2000 <= turn.duration_ms <= 6000


def test_llm_script_parser_and_custom_storage_roundtrip(tmp_path: Path) -> None:
    from petcore.storage.social_scripts import (
        append_custom_scripts,
        build_llm_batch_prompt,
        clear_custom_scripts,
        load_custom_scripts,
        parse_llm_scripts_response,
    )

    msgs = build_llm_batch_prompt(count=6, theme_hint="火锅")
    assert len(msgs) >= 2
    assert "JSON" in msgs[0]["content"] or "JSON" in msgs[-1]["content"]

    raw = (
        "好的，下面是为你生成的双宠互动台词：\n```json\n"
        '{"scripts": [\n'
        '  {"theme": "eat", "turns": [\n'
        '    {"speaker": 0, "text": "今晚涮番茄锅还是麻辣锅？", "anim": "chat", "duration_ms": 3200},\n'
        '    {"speaker": 1, "text": "小孩子才做选择，肥鱼要鸳鸯锅！", "anim": "eat", "duration_ms": 99999}\n'
        "  ]},\n"
        '  {"theme": "bad", "turns": [{"speaker": 0, "text": "只有一句不合规"}]},\n'
        '  {"theme": "giggle", "turns": [\n'
        '    {"speaker": 0, "text": "你看他敲键盘的手速。", "anim": "chat"},\n'
        '    {"speaker": 1, "text": "噗嗤，像在弹钢琴一样！", "anim": "giggle"}\n'
        "  ]}\n"
        "]}\n```\n祝玩得开心！"
    )
    parsed, skipped = parse_llm_scripts_response(raw)
    assert len(parsed) == 2
    assert skipped == 1
    assert parsed[0].turns[1].duration_ms == 5500  # clamped
    assert parsed[1].turns[1].anim == "giggle"

    added, total = append_custom_scripts(tmp_path, parsed)
    assert added == 2 and total == 2
    # Duplicate append must dedupe.
    added2, total2 = append_custom_scripts(tmp_path, parsed)
    assert added2 == 0 and total2 == 2
    assert len(load_custom_scripts(tmp_path)) == 2

    clear_custom_scripts(tmp_path)
    assert load_custom_scripts(tmp_path) == ()

    # Corrupt file degrades cleanly.
    (tmp_path / "pet-social-scripts.json").write_text("{broken json", encoding="utf-8")
    assert load_custom_scripts(tmp_path) == ()


# ---------------------------------------------------------------- 纯几何靠近与围圈


def test_chat_proximity_and_positions() -> None:
    from petcore.engine.pet_social import (
        PetSnapshot,
        find_chat_candidate,
        plan_chat_positions,
    )

    bounds = (0, 0, 1920, 1080)
    a = PetSnapshot(slot=0, body_rect=(200, 400, 120, 120), screen_bounds=bounds, can_move=True, eligible=True)
    b = PetSnapshot(slot=1, body_rect=(420, 420, 120, 120), screen_bounds=bounds, can_move=True, eligible=True)
    far = PetSnapshot(slot=2, body_rect=(1500, 400, 120, 120), screen_bounds=bounds, can_move=True, eligible=True)

    pair = find_chat_candidate([a, b, far], cooldowns={}, now=100.0, rng=random.Random(1))
    assert pair == (0, 1)

    # Cooldown suppresses recent chatter.
    assert find_chat_candidate([a, b], cooldowns={0: 120.0}, now=100.0, rng=random.Random(1)) is None

    plan = plan_chat_positions(a, b, gap_px=28.0)
    assert plan.target_a[0] + a.body_rect[2] <= plan.target_b[0] - 20.0
    assert plan.facing_a == "right"
    assert plan.facing_b == "left"

    # One-sided no_move keeps immobile pet fixed.
    a_fixed = PetSnapshot(slot=0, body_rect=(200, 400, 120, 120), screen_bounds=bounds, can_move=False, eligible=True)
    plan_fixed = plan_chat_positions(a_fixed, b, gap_px=28.0)
    assert plan_fixed.target_a == (200.0, 400.0)
    assert plan_fixed.target_b[0] >= 200.0 + 120.0 + 20.0


@pytest.mark.parametrize("count", [2, 3, 5, 8])
def test_ritual_circle_fits_screen_faces_inward_and_has_no_crossings(count: int) -> None:
    from petcore.engine.pet_social import PetSnapshot, plan_ritual_circle

    bounds = (0, 0, 1280, 720)
    rng = random.Random(count * 17)
    snaps = [
        PetSnapshot(
            slot=i,
            body_rect=(rng.randint(80, 1080), rng.randint(80, 520), 110, 110),
            screen_bounds=bounds,
            can_move=True,
            eligible=True,
        )
        for i in range(count)
    ]
    slots = plan_ritual_circle(snaps, bounds)
    assert set(slots) == set(range(count))

    cx = sum(slots[i].target_body_x + 55.0 for i in range(count)) / count
    cy = sum(slots[i].target_body_y + 55.0 for i in range(count)) / count
    for i, slot in slots.items():
        assert slot.target_body_x >= bounds[0]
        assert slot.target_body_y >= bounds[1]
        assert slot.target_body_x + 110 <= bounds[0] + bounds[2] + 1.0
        assert slot.target_body_y + 110 <= bounds[1] + bounds[3] + 1.0
        pet_cx = slot.target_body_x + 55.0
        if pet_cx < cx - 1.0:
            assert slot.final_facing == "right"
        elif pet_cx > cx + 1.0:
            assert slot.final_facing == "left"

    if count >= 3:
        # Polar angle order around center matches between start and target (zero crossings).
        start_angles = sorted(
            range(count),
            key=lambda i: math.atan2(
                snaps[i].body_rect[1] + 55.0 - cy, snaps[i].body_rect[0] + 55.0 - cx
            ),
        )
        target_angles = [
            math.atan2(slots[i].target_body_y + 55.0 - cy, slots[i].target_body_x + 55.0 - cx)
            for i in start_angles
        ]
        # Consecutive angular steps (mod 2pi) are all positive and sum to ~2pi.
        steps = [
            (target_angles[(idx + 1) % count] - target_angles[idx]) % (2.0 * math.pi)
            for idx in range(count)
        ]
        assert sum(steps) == pytest.approx(2.0 * math.pi, abs=1e-3)


# ---------------------------------------------------------------- Qt 协调器测试


class _FakeHost:
    def __init__(self, characters):
        self._characters = characters
        self.pets = None
        self.tray = None
        self.quiet = None
        self.settings_dialog = None

    def characters(self):
        return list(self._characters)

    def character_for(self, character_id):
        for c in self._characters:
            if c.id == character_id:
                return c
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


def _make_social_manager(tmp_path: Path, count: int = 3):
    from petcore.ui.pet_manager import PetManager

    character = load_character("shenshen", frameseq_mode="off")
    assert character is not None
    config = Config(tmp_path, {"character": "shenshen", "scale": 0.4, "no_move": True})
    host = _FakeHost([character])
    manager = PetManager(host, tmp_path, config)
    host.pets = manager
    pets = [manager.create_primary(character)]
    for _ in range(count - 1):
        child = manager.spawn()
        assert child is not None
        pets.append(child)
    return manager, host, pets


def test_social_coordinator_chat_lifecycle_and_drag_abort(app, tmp_path: Path) -> None:
    manager, _host, pets = _make_social_manager(tmp_path, count=2)
    try:
        a, b = pets
        a.move(150, 300)
        b.move(310, 300)
        started = manager.social.start_chat_between(a.slot, b.slot)
        assert started is True
        assert manager.social.chat_active is True

        # Arrive immediately to enter chatting phase.
        manager.social._enter_chat_turns()
        assert a.behavior_hold_owner == "pet_social"
        assert b.behavior_hold_owner == "pet_social"
        assert a.bubble.isVisible() or b.bubble.isVisible()

        # Dragging one pet aborts cleanly and releases both holds.
        manager.social.on_pet_interrupted(a.slot, "drag")
        assert manager.social.chat_active is False
        assert a.behavior_hold_owner is None
        assert b.behavior_hold_owner is None
    finally:
        manager.shutdown()


def test_ritual_lifecycle_eat_slam_single_pet_guard_and_drag_exit(app, tmp_path: Path) -> None:
    # Single pet shows prompt and returns False.
    manager1, _host1, pets1 = _make_social_manager(tmp_path / "one", count=1)
    try:
        assert manager1.social.start_ritual("eat", anchor_window=pets1[0]) is False
        assert "至少需要 2 只" in pets1[0].bubble.label.text()
    finally:
        manager1.shutdown()

    # Three pets gather and perform eat ritual, then one pet leaves cleanly.
    manager3, _host3, pets3 = _make_social_manager(tmp_path / "three", count=3)
    try:
        pets3[0].move(120, 260)
        pets3[1].move(360, 260)
        pets3[2].move(240, 420)
        assert manager3.social.start_ritual("eat", anchor_window=pets3[0]) is True
        assert manager3.social.ritual_active is True

        # Force transition into performing phase.
        manager3.social._begin_ritual_performance()
        for pet in pets3:
            assert pet.behavior_hold_owner == "pet_ritual"
            assert pet._loop_active is True

        # Dragging one pet removes only that pet; ritual continues for remaining 2.
        manager3.social.on_pet_interrupted(pets3[2].slot, "drag")
        assert pets3[2].behavior_hold_owner is None
        assert manager3.social.ritual_active is True
        assert pets3[0].behavior_hold_owner == "pet_ritual"
        assert pets3[1].behavior_hold_owner == "pet_ritual"

        # Stop ritual cleans up everyone.
        assert manager3.social.stop_ritual() is True
        assert manager3.social.ritual_active is False
        assert all(p.behavior_hold_owner is None for p in pets3)
        assert all(p._loop_active is False for p in pets3)

        # Slam ritual mode plays desk-slamming / ground-pounding animation.
        assert manager3.social.start_ritual("slam", anchor_window=pets3[0]) is True
        manager3.social._begin_ritual_performance()
        for pet in pets3:
            assert pet.state.current is not None
            assert pet.state.current.name in ("原地敲击桌面互动", "用鲸鱼尾巴拍打地面")
        manager3.social.stop_ritual()
    finally:
        manager3.shutdown()


def test_pets_page_social_toggle_cancel_and_ai_batch_generator(app, tmp_path: Path) -> None:
    import time

    from petcore.storage.social_scripts import load_custom_scripts
    from petcore.ui.settings.dialog import SettingsDialog
    from tests.test_petcore_settings import _host

    class _FakeService:
        id = "deepseek"

    class _FakeApi:
        def __init__(self, payload: str, *, has_service: bool = True) -> None:
            self._payload = payload
            self._has_service = has_service

        def services(self):
            return (_FakeService(),) if self._has_service else ()

        def stream_chat(self, service_id, messages, **kwargs):
            on_delta = kwargs.get("on_delta")
            if callable(on_delta):
                on_delta(self._payload)
            return type("Res", (), {"text": self._payload})()

    host = _host(tmp_path)
    host.root = tmp_path
    host.ports = type(
        "Ports",
        (),
        {
            "api": _FakeApi(
                '```json\n{"scripts": [{"theme": "eat", "turns": ['
                '{"speaker": 0, "text": "夜宵点份章鱼烧吧！", "anim": "chat"},'
                '{"speaker": 1, "text": "多加柴鱼片和海苔碎！", "anim": "eat"}'
                "]}]}\n```"
            )
        },
    )()

    dialog = SettingsDialog(host)
    try:
        page = next(entry.page for entry in dialog._pages if entry.key == "pets")
        assert page.social_enabled.isChecked() is True
        page.social_enabled.setChecked(False)
        assert host.config.get("pet_social_enabled") is False
        assert page.dirty() is True
        page.discard_changes()
        assert host.config.get("pet_social_enabled") is True
        assert page.social_enabled.isChecked() is True

        # Trigger AI batch generation and wait for QThread completion via event loop.
        page._toggle_generate_social_scripts()
        deadline = time.monotonic() + 5.0
        while page._social_job is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert page._social_job is None
        custom = load_custom_scripts(tmp_path)
        assert len(custom) == 1
        assert "自定义 1 组" in page.social_pool_status.text()

        # Missing API service gives readable hint without crashing.
        host.ports = type("Ports", (), {"api": _FakeApi("", has_service=False)})()
        page._toggle_generate_social_scripts()
        deadline = time.monotonic() + 5.0
        while page._social_job is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert "尚未配置 API 服务" in page.social_pool_status.text()
    finally:
        dialog.close()


def test_mysterious_ritual_menu_populates_options_and_stop(app, tmp_path: Path) -> None:
    from PySide6.QtWidgets import QMenu

    from petcore.ui.menu_actions import core_items

    manager, _host, pets = _make_social_manager(tmp_path, count=2)
    try:
        items = core_items(pets[0])
        ritual_item = items["mysterious_ritual"]
        assert ritual_item.populate is not None

        menu_idle = QMenu()
        ritual_item.populate(menu_idle)
        labels_idle = [a.text() for a in menu_idle.actions() if not a.isSeparator()]
        assert labels_idle == [
            "随机神秘仪式",
            "全员干饭祭典（吃东西）",
            "全员敲桌召唤（锤桌面）",
        ]

        assert manager.social.start_ritual("eat", anchor_window=pets[0]) is True
        menu_active = QMenu()
        ritual_item.populate(menu_active)
        labels_active = [a.text() for a in menu_active.actions() if not a.isSeparator()]
        assert "结束神秘仪式" in labels_active
        manager.social.stop_ritual()
    finally:
        manager.shutdown()
