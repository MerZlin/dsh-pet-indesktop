# -*- coding: utf-8 -*-
"""动作音效**逐段试听**的回归（issue #344b）。

三条口径，都是"不许"句式，缺一条这个功能就会伤到别的东西：

1. **只走唯一播放出口**：试听与动作音效、点击音效共用 ``click_sound.play_sound``
   （Windows 下 winmm 直放）。不新造第二条播放链——本仓已经为"第二套播放器"
   付过 40MB 常驻 ffmpeg 的代价；
2. **不写任何持久状态**：``ActionSoundAudition`` 的构造面里**没有 config、没有
   player**，它无从写配置，也无从碰 ``ActionSoundPlayer`` 的节流账；
3. **不触发节流/冷却记账**：试听一声之后，同一段动作**紧接着**真起播仍然要出声
   （修前若把试听接进 ``on_clip_started``，这一声会吃掉 ``CLIP_COOLDOWN_S`` 8 秒，
   用户听到的是"试听之后桌宠就不响了"）。

另外钉住"停止"：停止也只调那条链自己的 ``click_sound.stop_all``，不建第二套设备。
"""
from __future__ import annotations

import inspect
import struct
from pathlib import Path


def _wav(path: Path, frames: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    path.write_bytes(header + data)
    return path


def _player(tmp_path, *, play=None, enabled=True):
    """真 ``ActionSoundPlayer``（判据/记账都是产品那一份，不是替身）。"""
    from pet import action_sound as a

    pack = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    _wav(pack / "sounds" / "涮火锅.wav")
    return a.ActionSoundPlayer(
        config={"action_sound_enabled": enabled, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: a.load_sound_index(pack),
        play=play or (lambda path, volume: True),
    ), pack


# ------------------------------------------------------------------ 结构面
def test_audition_has_no_persistent_state_surface():
    """构造面里没有 config / player：写配置或记账它够不着（结构而不是自觉）。"""
    from pet import action_sound_audition as sa

    params = set(inspect.signature(sa.ActionSoundAudition.__init__).parameters) - {"self"}
    assert params == {"play", "stop", "volume"}, params


# ------------------------------------------------------------------ 唯一出口
def test_audition_plays_through_the_single_exit(tmp_path, monkeypatch):
    """试听走 ``click_sound.play_sound``（与点击音/动作音效同一个出口）。"""
    from pet import action_sound_audition as sa
    from pet import click_sound

    calls = []
    monkeypatch.setattr(click_sound, "play_sound", lambda path, volume=1.0: calls.append(
        (Path(path), volume)) or True)
    path = _wav(tmp_path / "sounds" / "actions" / "涮火锅.wav")

    outcome = sa.ActionSoundAudition(volume=0.42).play("涮火锅", path)

    assert outcome.played is True
    assert outcome.reason == "play"
    assert calls == [(path, 0.42)]


def test_audition_stop_uses_the_same_chain(tmp_path, monkeypatch):
    """停止也只调那条链的 ``stop_all``，不新建设备/播放器。"""
    from pet import action_sound_audition as sa
    from pet import click_sound

    stops = []
    monkeypatch.setattr(click_sound, "stop_all", lambda: stops.append(True) or True)
    audition = sa.ActionSoundAudition()
    _wav(tmp_path / "x.wav")

    assert audition.stop() is True
    assert stops == [True]


def test_audition_reports_missing_file_without_calling_the_exit(tmp_path, monkeypatch):
    """文件不在：如实返回 ``no-material``，不惊动播放出口。"""
    from pet import action_sound_audition as sa
    from pet import click_sound

    calls = []
    monkeypatch.setattr(click_sound, "play_sound", lambda path, volume=1.0: calls.append(path))
    outcome = sa.ActionSoundAudition().play("涮火锅", tmp_path / "没有这个文件.wav")

    assert outcome.played is False
    assert outcome.reason == "no-material"
    assert calls == []


def test_audition_reports_when_the_exit_refuses(tmp_path, monkeypatch):
    """出口自己拒了（无音频设备等）：``exit-refused``，不谎报已播。"""
    from pet import action_sound_audition as sa
    from pet import click_sound

    monkeypatch.setattr(click_sound, "play_sound", lambda path, volume=1.0: False)
    path = _wav(tmp_path / "涮火锅.wav")

    outcome = sa.ActionSoundAudition().play("涮火锅", path)

    assert outcome.played is False
    assert outcome.reason == "exit-refused"


# ------------------------------------------------------------------ 不记账
def test_audition_does_not_touch_action_sound_accounting(tmp_path, monkeypatch):
    """试听之后 ``ActionSoundPlayer`` 的账一位都没动（节流/冷却/诊断面）。"""
    from pet import action_sound_audition as sa
    from pet import click_sound

    played = []
    monkeypatch.setattr(click_sound, "play_sound", lambda path, volume=1.0: played.append(path) or True)
    player, pack = _player(tmp_path)
    path = pack / "sounds" / "涮火锅.wav"

    sa.ActionSoundAudition().play("涮火锅", path)

    assert played == [path]
    assert player._last_play_at is None
    assert player._clip_played == {}
    assert player.last_reason == ""
    assert player.status()["last_reason"] == ""
    assert player.queued_blocked == 0


def test_preview_does_not_eat_the_next_real_play(tmp_path, monkeypatch):
    """**关键**：试听一声之后，同一段动作紧接着真起播仍然出声。

    修前（把试听接进 ``on_clip_started``）会留下 ``CLIP_COOLDOWN_S = 8s`` 的冷却，
    表现为"试听完再让它动，桌宠就不响了"——用户不可能把这两件事联系起来。
    """
    from pet import action_sound_audition as sa
    from pet import click_sound

    played = []
    monkeypatch.setattr(click_sound, "play_sound", lambda path, volume=1.0: played.append(path) or True)
    player, pack = _player(tmp_path)
    clock = {"now": 1000.0}
    player._clock = lambda: clock["now"]
    # 提交那一步推到下一轮事件循环（有无 QApplication 结果不同）：本用例只关心
    # 判据与记账，改成同步发声，断言才不受事件循环影响。
    player._submit = lambda path, clip="", reserved_at=None: player._safe_play(
        path, clip, reserved_at)

    sa.ActionSoundAudition().play("涮火锅", pack / "sounds" / "涮火锅.wav")
    submitted = player.on_clip_started(object(), "涮火锅")

    assert submitted is True
    assert player.last_reason == "play"
    assert len(played) == 1        # 试听那一声不经过 player，play 只有真起播这一次
