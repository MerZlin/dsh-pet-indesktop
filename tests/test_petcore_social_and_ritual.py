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


# ---------------------------------------------------------------- P4: 追鼠标与速度分级贴贴/斗嘴


def test_cursor_chase_offsets_and_planning() -> None:
    from petcore.engine.pet_social import (
        PetSnapshot,
        cursor_chase_offsets,
        plan_cursor_chase,
    )

    assert cursor_chase_offsets(0) == []
    assert cursor_chase_offsets(1) == [0.0]
    assert cursor_chase_offsets(2, spread_px=40.0) == [-40.0, 40.0]
    assert cursor_chase_offsets(3, spread_px=40.0) == [-40.0, 0.0, 40.0]

    bounds = (0, 0, 1280, 720)
    other_bounds = (1280, 0, 1280, 720)
    left_pet = PetSnapshot(slot=1, body_rect=(120, 300, 100, 100), screen_bounds=bounds, can_move=True, eligible=True)
    right_pet = PetSnapshot(slot=0, body_rect=(620, 300, 100, 100), screen_bounds=bounds, can_move=True, eligible=True)
    fixed_pet = PetSnapshot(slot=2, body_rect=(300, 300, 100, 100), screen_bounds=bounds, can_move=False, eligible=True)
    remote_pet = PetSnapshot(slot=3, body_rect=(1500, 300, 100, 100), screen_bounds=other_bounds, can_move=True, eligible=True)

    targets = plan_cursor_chase(
        [right_pet, left_pet, fixed_pet, remote_pet],
        (500.0, 360.0),
        spread_px=42.0,
    )
    assert set(targets) == {0, 1}
    # 按 cx 排序保持左右不交叉：left_pet(slot=1) 在左，right_pet(slot=0) 在右
    assert targets[1].target_body_x < targets[0].target_body_x
    assert targets[1].final_facing == "right"
    assert targets[0].final_facing == "left"

    # 光标贴近左上角时目标点仍在屏幕边界内
    corner = plan_cursor_chase([left_pet], (2.0, 2.0))
    assert corner[1].target_body_x >= 8.0
    assert corner[1].target_body_y >= 8.0


def test_collision_bicker_probability_and_mood_selection() -> None:
    from petcore.engine.pet_social import (
        COLLISION_BICKER_HIGH_J,
        COLLISION_BICKER_LOW_J,
        bicker_probability,
        choose_collision_mood,
        pick_collision_reaction,
    )

    assert bicker_probability(0.0) == pytest.approx(0.15)
    assert bicker_probability(COLLISION_BICKER_LOW_J) == pytest.approx(0.15)
    assert bicker_probability(COLLISION_BICKER_HIGH_J) == pytest.approx(0.85)
    assert bicker_probability(9999.0) == pytest.approx(0.85)
    mid_j = (COLLISION_BICKER_LOW_J + COLLISION_BICKER_HIGH_J) / 2.0
    assert bicker_probability(mid_j) == pytest.approx(0.50)
    assert bicker_probability(float("nan")) == pytest.approx(0.15)

    # 追鼠标上下文默认 100% 斗嘴，且 0/1 概率短路不消耗 RNG
    assert bicker_probability(50.0, context="cursor_chase") == pytest.approx(1.0)
    assert bicker_probability(50.0, context="cursor_chase", chase_prob=0.4) == pytest.approx(0.4)

    class _BoomRng:
        def random(self):
            raise AssertionError("0/1 概率短路不应调用 rng.random()")

    assert choose_collision_mood(50.0, context="cursor_chase", chase_prob=1.0, rng=_BoomRng()) == "bicker"
    assert choose_collision_mood(50.0, low_prob=0.0, rng=_BoomRng()) == "cuddle"

    # 追鼠标且斗嘴走 cursor_chase 词库；低速调成 0% 斗嘴走 cuddle 词库
    chase_react = pick_collision_reaction(80.0, context="cursor_chase", chase_prob=1.0, rng=random.Random(1))
    assert chase_react.mood == "bicker"
    assert chase_react.pool == "cursor_chase"
    assert chase_react.line_a and chase_react.line_b

    cuddle_react = pick_collision_reaction(80.0, low_prob=0.0, rng=random.Random(1))
    assert cuddle_react.mood == "cuddle"
    assert cuddle_react.pool == "cuddle"
    assert cuddle_react.anim_a == "greet"

    bicker_react = pick_collision_reaction(1500.0, high_prob=1.0, rng=random.Random(1))
    assert bicker_react.mood == "bicker"
    assert bicker_react.pool == "bicker"
    assert bicker_react.anim_a == "slam"


def test_social_coordinator_cursor_chase_and_collision_tiers(app, tmp_path: Path) -> None:
    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    manager, _host, pets = _make_social_manager(tmp_path, count=2)
    try:
        a, b = pets
        # 允许移动以验证追鼠标走位
        for pet in (a, b):
            pet.config.set("no_move", False)
        a.move(100, 260)
        b.move(520, 260)

        social = manager.social
        social._clock = fake_clock
        social.collision_reply_delay_ms = 0
        social._cursor_pos_provider = lambda: (360.0, 320.0)

        # 1) 触发追鼠标：进入活跃态且至少为可移动桌宠下发引导走位
        assert social.trigger_cursor_chase(duration_s=4.0) is True
        assert social.cursor_chase_active is True
        assert a._move_plan is not None or b._move_plan is not None

        # 2) 追鼠标期间相撞：默认 100% 走 cursor_chase 抢鼠标斗嘴池，双宠均冒气泡
        react_chase = social.on_collision(a.slot, b.slot, 60.0)
        assert react_chase is not None
        assert react_chase.mood == "bicker"
        assert react_chase.pool == "cursor_chase"
        assert a.bubble.label.text() == react_chase.line_a
        assert b.bubble.label.text() == react_chase.line_b

        # 冷却期内重复相撞不刷屏
        assert social.on_collision(a.slot, b.slot, 1500.0) is None

        # 3) 追鼠标超时收尾
        now[0] += 5.0
        social._on_chase_tick()
        assert social.cursor_chase_active is False

        # 4) 普通低速轻碰（low=0% 确定性贴贴）
        manager.config.set("collision_low_bicker_prob", 0)
        manager.config.set("collision_high_bicker_prob", 100)
        now[0] += 5.0
        react_cuddle = social.on_collision(a.slot, b.slot, 80.0)
        assert react_cuddle is not None
        assert react_cuddle.mood == "cuddle"
        assert react_cuddle.pool == "cuddle"

        # 5) 普通高速猛撞（high=100% 确定性斗嘴）
        now[0] += 5.0
        react_bicker = social.on_collision(a.slot, b.slot, 1500.0)
        assert react_bicker is not None
        assert react_bicker.mood == "bicker"
        assert react_bicker.pool == "bicker"

        # 6) 关闭追鼠标开关热更新后，不能再触发追鼠标
        manager.config.set("cursor_chase_enabled", False)
        social.on_config_changed()
        assert social.trigger_cursor_chase() is False
    finally:
        manager.shutdown()


def test_config_normalization_and_pets_page_chase_bicker_roundtrip(app, tmp_path: Path) -> None:
    from petcore.ui.settings.dialog import SettingsDialog
    from tests.test_petcore_settings import _host

    # 归一化：区间自动排序与钳制，概率钳制到 0..100
    cfg = Config(
        tmp_path / "norm",
        {
            "cursor_chase_min_interval": 120.0,
            "cursor_chase_max_interval": 30.0,
            "collision_low_bicker_prob": -10,
            "collision_high_bicker_prob": 150,
            "collision_chase_bicker_prob": 60,
        },
    )
    assert cfg.get("cursor_chase_min_interval") == 30.0
    assert cfg.get("cursor_chase_max_interval") == 120.0
    assert cfg.get("collision_low_bicker_prob") == 0
    assert cfg.get("collision_high_bicker_prob") == 100
    assert cfg.get("collision_chase_bicker_prob") == 60

    host = _host(tmp_path / "ui")
    host.root = tmp_path / "ui"
    dialog = SettingsDialog(host)
    try:
        page = next(entry.page for entry in dialog._pages if entry.key == "pets")
        assert page.cursor_chase_enabled.isChecked() is True
        assert page.chase_min_spin.value() == 25
        assert page.chase_max_spin.value() == 45
        assert page.bicker_low_spin.value() == 15
        assert page.bicker_high_spin.value() == 85
        assert page.bicker_chase_spin.value() == 100

        page.cursor_chase_enabled.setChecked(False)
        page.chase_min_spin.setValue(60)  # 大于 max(45) 自动拉齐 max=60
        assert page.chase_max_spin.value() == 60
        page.bicker_low_spin.setValue(30)
        page.bicker_high_spin.setValue(90)
        page.bicker_chase_spin.setValue(75)

        assert host.config.get("cursor_chase_enabled") is False
        assert host.config.get("cursor_chase_min_interval") == 60.0
        assert host.config.get("cursor_chase_max_interval") == 60.0
        assert host.config.get("collision_low_bicker_prob") == 30
        assert host.config.get("collision_high_bicker_prob") == 90
        assert host.config.get("collision_chase_bicker_prob") == 75
        assert page.dirty() is True

        page.discard_changes()
        assert host.config.get("cursor_chase_enabled") is True
        assert host.config.get("cursor_chase_min_interval") == 25.0
        assert host.config.get("cursor_chase_max_interval") == 45.0
        assert host.config.get("collision_low_bicker_prob") == 15
        assert host.config.get("collision_high_bicker_prob") == 85
        assert host.config.get("collision_chase_bicker_prob") == 100
        assert page.cursor_chase_enabled.isChecked() is True
        assert page.bicker_low_spin.value() == 15
    finally:
        dialog.close()
