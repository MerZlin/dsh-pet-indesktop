# -*- coding: utf-8 -*-
"""overlay 拓扑「省电模式」降帧执行器（``pet/overlay_idle_fps.py``）聚焦测试。

背景（实测见 docs/PR-REPORT-CPU-IDLE-FPS-2026-10-30.md）：``idle_low_fps_enabled``
（设置页「省电模式」）此前只在 legacy ``pet/window.py`` 被消费，而 overlay 是默认
拓扑 → 用户勾了「省电」等于没勾（帧率一帧没降，只关了后台预热）。本模块是该键在
overlay 下的唯一消费点，本节锁住它的四条边界：

1. **默认档零变化**：开关默认关时一次 clip 都不碰（不枚举、不推送）；
2. 打开后要**过阈值**才降帧，真输入立刻恢复（legacy 同口径）；
3. clip 是每次换动画重新绑的 → 新 clip 必须在一个 tick 内回到省电档
   （审计实测：一次性推 fps 的消融"换动画后回到 24fps，只降到 18.1 帧/s"）；
4. 接线是真的：``OverlayShell`` 的 post-advance 链与真输入回调都经过它，且既有
   跨屏对齐动作仍在链上（不许把别人的钩子顶掉）。

纪律：offscreen；同步直调 + 假时钟，不 sleep 赌时序。
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet import window as window_mod
from pet.config import Config
from pet.overlay_idle_fps import (
    IDLE_LOW_FPS_DEFAULT_THRESHOLD,
    IDLE_LOW_FPS_DIVISOR,
    IdleFpsGovernor,
)


# ---------------------------------------------------------------- 替身
class _FakeClip:
    """播放器替身：只记账被推了什么（真实幂等由 frameseq/webm clip 自己保证）。"""

    def __init__(self) -> None:
        self.divisor = 1
        self.pushes: list[int] = []
        self.pace_external = False

    @property
    def decode_throttle_divisor(self) -> int:
        return self.divisor

    @property
    def decode_pace_external(self) -> bool:
        return self.pace_external

    def set_decode_throttle(self, divisor: int) -> None:
        self.divisor = max(1, int(divisor))
        self.pushes.append(self.divisor)


class _FakeLibrary:
    """素材库替身：只提供执行器复位时要用的 ``movies()``。

    真 ``MovieLibrary.movies()`` 返回"当前**已创建** clip 的映射"副本（懒加载的
    库，换过一次动画之后旧 clip 仍被缓存着、仍带着上一次推下去的除数），这里按
    同一接口给替身。
    """

    def __init__(self, *clips) -> None:
        self._movies = {f"clip{index}": clip for index, clip in enumerate(clips)}

    def movies(self) -> dict:
        return dict(self._movies)


class _FakeSprite:
    def __init__(self, clip=None, library=None) -> None:
        self._clip = clip
        self.library = library
        self.dragging = False
        self.interaction_state = "normal"


class _FakeDriver:
    def __init__(self, sprites) -> None:
        self.sprites = list(sprites)


class _FakeShell:
    """只看 governor 真正用到的两个面：主配置与 driver.sprites（与真壳同形）。"""

    def __init__(self, config, sprites) -> None:
        self._config = config
        self.driver = _FakeDriver(sprites)


def _governor(tmp_path, sprites, *, clock, after=None):
    """省电开 + 阈值 30s 的 governor（假时钟；Config 用真类，键名/默认值走产品）。"""
    config = Config(base=tmp_path)
    config.set("idle_low_fps_enabled", True)
    config.set("idle_low_fps_threshold", 30.0)
    shell = _FakeShell(config, sprites)
    return IdleFpsGovernor(shell, clock=clock, after=after), config


# ---------------------------------------------------------------- 1 默认档零变化
def test_default_off_never_touches_any_clip(tmp_path):
    """省电关（出厂默认）：一次推送都不发，档位逐位与接线前相同。"""
    clock = [0.0]
    config = Config(base=tmp_path)                 # 默认 idle_low_fps_enabled=False
    assert config.get("idle_low_fps_enabled") is False
    clip = _FakeClip()
    shell = _FakeShell(config, [_FakeSprite(clip)])
    gov = IdleFpsGovernor(shell, clock=lambda: clock[0])
    try:
        for _ in range(50):                        # 50 个 tick ≈ 2s
            clock[0] += 0.042
            gov.poll()
        assert clip.pushes == [], "默认档不许碰 clip"
        assert clip.divisor == 1
        assert gov.reduced is False
    finally:
        gov.close()


# ---------------------------------------------------------------- 2 阈值 / 恢复
def test_enabled_reduces_only_after_threshold_and_restores_on_input(tmp_path):
    """过阈值才降帧；真输入立刻回全帧率（不等下一拍，同 legacy）。"""
    clock = [0.0]
    clip = _FakeClip()
    gov, _cfg = _governor(tmp_path, [_FakeSprite(clip)], clock=lambda: clock[0])
    try:
        gov.poll()
        assert clip.pushes == [], "刚起来就是活跃态，不许立刻降帧"

        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD - 1.0
        gov.poll()
        assert clip.pushes == [], "未到阈值不许降帧"
        assert gov.reduced is False

        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD + 0.5
        gov.poll()
        assert gov.reduced is True
        assert clip.pushes == [IDLE_LOW_FPS_DIVISOR]

        # 稳态每 tick 复推（clip 侧幂等）：档位不变、不发新值
        clock[0] += 0.042
        gov.poll()
        assert set(clip.pushes) == {IDLE_LOW_FPS_DIVISOR}

        # 真输入 → 立刻推回 1（同一调用内落地，不等下一拍）
        gov.note_activity()
        assert clip.pushes[-1] == 1
        assert gov.reduced is False
        clock[0] += 0.042
        gov.poll()
        assert clip.pushes[-1] == 1, "回全帧率后不许又被降下来（活跃计时已重置）"
    finally:
        gov.close()


def test_threshold_comes_from_config(tmp_path):
    """阈值读 config（与 legacy 同键），不是写死的 30s。"""
    clock = [0.0]
    clip = _FakeClip()
    gov, config = _governor(tmp_path, [_FakeSprite(clip)], clock=lambda: clock[0])
    try:
        config.set("idle_low_fps_threshold", 5.0)
        clock[0] = 5.5
        gov.poll()
        assert gov.reduced is True
        assert clip.pushes == [IDLE_LOW_FPS_DIVISOR]
    finally:
        gov.close()


def test_switching_off_restores_immediately(tmp_path):
    """用户把开关关掉：下一拍就回全帧率（不能只在重启后生效）。"""
    clock = [0.0]
    clip = _FakeClip()
    gov, config = _governor(tmp_path, [_FakeSprite(clip)], clock=lambda: clock[0])
    try:
        clock[0] = 31.0
        gov.poll()
        assert clip.pushes == [IDLE_LOW_FPS_DIVISOR]
        config.set("idle_low_fps_enabled", False)
        gov.poll()
        assert clip.pushes[-1] == 1
        assert gov.reduced is False
    finally:
        gov.close()


def test_dragging_sprite_suppresses_reduction(tmp_path):
    """拖拽/交互进行中不算闲置（legacy 的按压/菜单同款判据）。"""
    clock = [0.0]
    clip = _FakeClip()
    sprite = _FakeSprite(clip)
    sprite.dragging = True
    gov, _cfg = _governor(tmp_path, [sprite], clock=lambda: clock[0])
    try:
        clock[0] = 100.0
        gov.poll()
        assert gov.reduced is False
        assert clip.pushes == []
        sprite.dragging = False
        gov.poll()
        assert gov.reduced is True
    finally:
        gov.close()


# ---------------------------------------------------------------- 3 新 clip 复推
def test_newly_bound_clip_is_throttled_on_the_next_poll(tmp_path):
    """换动画会重新 bind clip：新 clip 必须在一个 tick 内回到省电档。

    这是审计里"一次性推 fps"失败的那条路径（换动画后新建的 clip 回到 24fps）。
    """
    clock = [0.0]
    first = _FakeClip()
    sprite = _FakeSprite(first)
    gov, _cfg = _governor(tmp_path, [sprite], clock=lambda: clock[0])
    try:
        clock[0] = 31.0
        gov.poll()
        assert first.pushes == [IDLE_LOW_FPS_DIVISOR]

        fresh = _FakeClip()                        # 新 clip：刚起播就是全速
        sprite._clip = fresh
        clock[0] += 0.042
        gov.poll()
        assert fresh.pushes == [IDLE_LOW_FPS_DIVISOR], "新绑定的 clip 必须被复推"
        assert fresh.divisor == IDLE_LOW_FPS_DIVISOR

        sprite._clip = None                        # 换动画的空档：不炸
        gov.poll()
    finally:
        gov.close()


def test_clip_with_external_pace_is_left_alone(tmp_path):
    """``decode_pace_external`` 的 clip（共享解码链接管节拍）不由本模块推。"""
    clock = [0.0]
    clip = _FakeClip()
    clip.pace_external = True
    gov, _cfg = _governor(tmp_path, [_FakeSprite(clip)], clock=lambda: clock[0])
    try:
        clock[0] = 31.0
        gov.poll()
        assert clip.pushes == [], "外部 pacer 已接管：不许二次改写"
    finally:
        gov.close()


# ---------------------------------------------------------------- 3b 恢复要连库里的旧 clip
def _two_clip_governor(tmp_path):
    """两只 clip 都在同一个库里的装配（切换动画就是在这两只之间重绑）。"""
    clock = [0.0]
    first, second = _FakeClip(), _FakeClip()
    library = _FakeLibrary(first, second)
    sprite = _FakeSprite(first, library)
    gov, config = _governor(tmp_path, [sprite], clock=lambda: clock[0])
    return gov, config, clock, sprite, first, second


def _switch_hover(sprite, clock, gov, *clips):
    """把 sprite 依次重绑到这几只 clip 上并各跑一拍（每拍都复推当前档位）。"""
    for clip in clips:
        sprite._clip = clip
        clock[0] += 0.042
        gov.poll()


def test_restoring_input_also_returns_library_clips_to_full_speed(tmp_path):
    """恢复交互只推**当前**clip 不够：库里还留着旧 clip 的除数 2，重绑就掉档。

    实机回归（Astra 2026-11-01 审查反例）：待机降帧后 clip A 吃到除数 2 → 切到
    clip B（每 tick 复推，B 也变 2）→ 用户回来操作（或关掉省电）→ 恢复只把**当下
    绑着的** B 推回 1，A 仍停在 2 且此后 ``poll()`` 在活跃态直接早返回、永远不会
    再纠正 → 切回 A 的那一路动画**永久半帧**，直到重启进程。
    """
    gov, _config, clock, sprite, first, second = _two_clip_governor(tmp_path)
    try:
        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD + 1.0
        gov.poll()
        assert first.divisor == IDLE_LOW_FPS_DIVISOR, "前提：当前 clip 已降帧"
        _switch_hover(sprite, clock, gov, second)
        assert second.divisor == IDLE_LOW_FPS_DIVISOR, "前提：换过去的 clip 也吃到降帧档"
        assert first.divisor == IDLE_LOW_FPS_DIVISOR, "前提：库里那只旧 clip 仍是降帧档"

        gov.note_activity()                        # 用户真输入 → 恢复全帧率
        assert sprite._clip.divisor == 1, "前提：当前 clip 立刻恢复"
        assert first.divisor == 1, (
            "恢复必须连库里未绑定的旧 clip 一起推回 1：否则下一次重绑仍是半帧")

        _switch_hover(sprite, clock, gov, first)   # 重绑回旧 clip（活跃态）
        assert first.divisor == 1, (
            "恢复后重绑旧 clip 必须仍是全帧率（活跃态 poll 早返回，不会再有第二次纠正）")
    finally:
        gov.close()


def test_switching_the_feature_off_also_returns_library_clips(tmp_path):
    """关省电（不改动画）与真输入同一口径：库里所有 clip 都要回全速。"""
    gov, config, clock, sprite, first, second = _two_clip_governor(tmp_path)
    try:
        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD + 1.0
        gov.poll()
        _switch_hover(sprite, clock, gov, second)
        assert {first.divisor, second.divisor} == {IDLE_LOW_FPS_DIVISOR}

        config.set("idle_low_fps_enabled", False)
        clock[0] += 0.042
        gov.poll()
        assert sprite._clip.divisor == 1
        assert first.divisor == 1, "关省电后库里的旧 clip 也必须回 1（重绑不许掉档）"

        _switch_hover(sprite, clock, gov, first)
        assert first.divisor == 1
    finally:
        gov.close()


def test_a_library_clip_with_an_external_pace_is_not_reset(tmp_path):
    """库级复位同样尊重 ``decode_pace_external``：节拍另有归属的不许被改写。"""
    clock = [0.0]
    current = _FakeClip()
    shared = _FakeClip()
    shared.pace_external = True
    library = _FakeLibrary(current, shared)
    gov, _config = _governor(tmp_path, [_FakeSprite(current, library)],
                             clock=lambda: clock[0])
    try:
        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD + 1.0
        gov.poll()
        gov.note_activity()
        assert current.divisor == 1
        assert shared.pushes == [], "外部节拍的 clip 库级复位也不许碰"
    finally:
        gov.close()


def test_a_rebound_library_clip_reduces_again_when_idle_returns(tmp_path):
    """反向：库级复位不等于"从此不再降帧"——再次待机时重绑的 clip 仍要降。"""
    gov, _config, clock, sprite, first, second = _two_clip_governor(tmp_path)
    try:
        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD + 1.0
        gov.poll()
        _switch_hover(sprite, clock, gov, second)
        gov.note_activity()
        _switch_hover(sprite, clock, gov, first)
        assert first.divisor == 1

        clock[0] += IDLE_LOW_FPS_DEFAULT_THRESHOLD + 1.0     # 又一次真的待机
        gov.poll()
        assert gov.reduced is True
        assert first.divisor == IDLE_LOW_FPS_DIVISOR, "再待机必须重新降帧"
        _switch_hover(sprite, clock, gov, second)
        assert second.divisor == IDLE_LOW_FPS_DIVISOR, "换过去的 clip 也回到降帧档"
    finally:
        gov.close()


def test_a_broken_library_does_not_block_the_restore(tmp_path):
    """读库失败（半关的库/替身实现不全）：恢复照旧生效，绝不把异常抛进 tick。"""
    class _BrokenLibrary:
        def movies(self):
            raise RuntimeError("库已拆")

    clock = [0.0]
    clip = _FakeClip()
    sprite = _FakeSprite(clip, _BrokenLibrary())
    gov, _config = _governor(tmp_path, [sprite], clock=lambda: clock[0])
    try:
        clock[0] = IDLE_LOW_FPS_DEFAULT_THRESHOLD + 1.0
        gov.poll()
        assert clip.divisor == IDLE_LOW_FPS_DIVISOR
        gov.note_activity()                        # 不炸
        assert clip.divisor == 1, "库读不到也得把当前 clip 恢复"
        assert gov.reduced is False
    finally:
        gov.close()


def test_the_real_library_seam_is_movies():
    """库级复位读的是**真**接口 ``MovieLibrary.movies()``：改名要连带改这里。"""
    from pet.library import MovieLibrary

    assert callable(getattr(MovieLibrary, "movies", None)), (
        "复位走的就是 library.movies()；真接口改名会让复位静默变成空操作")


# ---------------------------------------------------------------- 4 韧性与接线
@pytest.mark.parametrize("enabled,threshold", [
    ("yes", "abc"), (1, "0"), (None, None), (True, "inf"),
])
def test_illegal_config_values_do_not_raise(tmp_path, enabled, threshold):
    """配置脏值（手工改坏 config.json）：不抛，按"能读多少用多少"降级。"""
    clock = [0.0]
    clip = _FakeClip()
    shell = _FakeShell(
        {"idle_low_fps_enabled": enabled, "idle_low_fps_threshold": threshold},
        [_FakeSprite(clip)])
    gov = IdleFpsGovernor(shell, clock=lambda: clock[0])
    try:
        clock[0] = 10_000.0
        gov.poll()                                  # 不炸即通过
    finally:
        gov.close()


def test_post_advance_keeps_the_existing_screen_sync_in_chain(tmp_path):
    """post-advance 钩子是壳里**唯一**的一格：既有跨屏对齐不许被顶掉。"""
    seen = []
    clock = [0.0]
    gov, _cfg = _governor(tmp_path, [_FakeSprite(_FakeClip())],
                          clock=lambda: clock[0],
                          after=lambda dt=None: seen.append(dt))
    try:
        gov.post_advance(0.042)
        assert seen == [0.042], "既有 post-advance 动作必须仍在链上"
    finally:
        gov.close()


def test_chain_user_input_notes_activity_then_runs_existing_callback(tmp_path):
    """真输入回调是组合体：先记活跃（省电恢复），再跑既有收敛动作。"""
    order = []
    clock = [0.0]
    gov, _cfg = _governor(tmp_path, [_FakeSprite(_FakeClip())], clock=lambda: clock[0])
    try:
        gov.note_activity()
        clock[0] = 50.0
        gov.poll()
        assert gov.reduced is True

        def _follow():                             # 既有 _converge_auto_cursor_hidden
            order.append(("follow", gov.reduced))

        clock[0] = 60.0
        gov.chain_user_input(_follow)()
        assert order == [("follow", False)], "既有动作要在活跃已记录之后跑"
        assert gov.reduced is False
    finally:
        gov.close()


def test_divisor_matches_legacy_constant():
    """两个拓扑各有一份除数常量：值必须相等（改一处必须改另一处）。"""
    assert IDLE_LOW_FPS_DIVISOR == window_mod.IDLE_LOW_FPS_DIVISOR == 2


# ---------------------------------------------------------------- 真壳接线
def test_overlay_shell_wires_governor(tmp_path):
    """真 ``OverlayShell``：post-advance 与真输入回调都经过 governor。"""
    from tests.test_overlay_app_hosts import _make_overlay_app, _teardown

    shell, _inst, overlay = _make_overlay_app(tmp_path)
    try:
        gov = overlay._idle_fps
        assert isinstance(gov, IdleFpsGovernor), "壳没建出 governor（接线缺失）"
        assert overlay.driver._post_advance == gov.post_advance, \
            "post-advance 必须挂到 governor（否则每 tick 的复推不会发生）"
        assert gov._after == overlay._advance_screen_sync, \
            "既有跨屏对齐动作必须仍在链上"
        cb = overlay.overlay._user_input_cb
        assert cb is not None and cb != overlay._converge_auto_cursor_hidden, \
            "真输入回调必须被组合（否则降帧后点不回全帧率）"

        clock = [0.0]
        gov._clock = lambda: clock[0]
        gov._last_activity = 0.0
        overlay._config.set("idle_low_fps_enabled", True)
        clock[0] = 31.0
        gov.poll()
        assert gov.reduced is True
        cb()                                       # 真输入到达
        assert gov.reduced is False
    finally:
        _teardown(overlay)


def test_mark_activity_does_not_touch_the_idle_clock(tmp_path):
    """``overlay.mark_activity()`` 是**空实现**（F8 行为冻结）：联动不算用户活跃。

    agent_link 的 ``request_link_anim`` 等事件走这条调用面。把它们计成"用户刚才
    碰过桌宠"会让省电降帧在联动繁忙时永不发生（每来一次事件就重置闲置计时），
    那是最终版本最不该有的行为变更。真实锚点只有一处：``_user_input_cb`` →
    ``IdleFpsGovernor.note_activity``（``_wire_host_overlay`` 里经
    ``chain_user_input`` 组合）。本用例钉住"不动"这一半；另一半（真输入必须动）
    由上一个用例的 ``cb()`` 断言负责。
    """
    from tests.test_overlay_app_hosts import _make_overlay_app, _teardown

    shell, _inst, overlay = _make_overlay_app(tmp_path)
    try:
        gov = overlay._idle_fps
        clock = [0.0]
        gov._clock = lambda: clock[0]
        gov._last_activity = 0.0
        overlay._config.set("idle_low_fps_enabled", True)
        clock[0] = 31.0
        gov.poll()
        assert gov.reduced is True

        overlay.mark_activity()                    # 联动事件到达（空实现）
        assert gov._last_activity == 0.0, "mark_activity() 动了活跃时刻＝行为变更"
        assert gov.reduced is True, "联动事件不许解除省电降帧"

        clock[0] = 40.0
        gov.poll()
        assert gov.reduced is True, "联动之后仍在闲置态（活跃计时没被重置）"
    finally:
        _teardown(overlay)
