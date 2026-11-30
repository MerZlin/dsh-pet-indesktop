# -*- coding: utf-8 -*-
"""动作专属音效（issue #344）契约的回归测试。

覆盖：素材扫描 / 同名映射 / manifest 显式映射 / 自定义覆盖优先级 / 空态 /
坏清单降级 / 安装侧 ``character.json`` 的 ``sounds`` 清单 / 开关与音量 /
与语音报时·歌词·点击音的优先级与相互打断 / 播放出口复用
``click_sound.play_sound``（不新造播放器）。

**素材口径**：仓库里没有官方 shenshen 音效素材，本文件的 ``_wav`` 只在临时
目录里写最小合法 WAV 头（44 字节 RIFF + 0 帧），用于验证"契约把文件找到并交给
播放出口"，不构成任何随包音效素材，也不做试听。
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest


def _wav(path: Path, frames: int = 0) -> Path:
    """写一个最小合法 PCM16 WAV（默认 0 帧，只用于存在性/路径验证）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    path.write_bytes(header + data)
    return path


def _pack_dir(tmp_path: Path) -> Path:
    d = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------- 扫描/映射
def test_scan_same_name_wav(tmp_path):
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    _wav(pack / "sounds" / "待机呼吸休闲.wav")
    index = a.load_sound_index(pack)
    assert index.path_for("涮火锅") == pack / "sounds" / "涮火锅.wav"
    assert index.path_for("待机呼吸休闲") == pack / "sounds" / "待机呼吸休闲.wav"
    assert index.path_for("不存在的动作") is None
    assert all(e.source == "pack" for e in index.entries.values())


def test_manifest_mapping_wins_over_same_name_in_pack(tmp_path):
    """``sounds/manifest.json`` 的显式映射优先于同名文件（同名只是兜底）。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "随便起的名字.wav")
    _wav(pack / "sounds" / "涮火锅.wav")
    (pack / "sounds" / a.MANIFEST_NAME).write_text(json.dumps({
        "schema": 1,
        "mappings": {"涮火锅": "随便起的名字.wav"},
    }, ensure_ascii=False), encoding="utf-8")
    index = a.load_sound_index(pack)
    assert index.path_for("涮火锅") == pack / "sounds" / "随便起的名字.wav"
    # 未被 manifest 覆盖的同名文件仍然可用（两个来源合并，不互相吞掉）
    assert index.path_for("随便起的名字") == pack / "sounds" / "随便起的名字.wav"


def test_custom_override_wins(tmp_path):
    """用户自定义覆盖优先：``<数据目录>/sounds/actions/`` 盖过包内同名。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    data_dir = tmp_path / "data"
    _wav(data_dir / "sounds" / "actions" / "涮火锅.wav")

    index = a.load_sound_index(pack, data_dir)
    entry = index.entries["涮火锅"]
    assert entry.source == "custom"
    assert entry.path == data_dir / "sounds" / "actions" / "涮火锅.wav"
    # 没有覆盖的动作仍然来自包
    assert index.path_for("待机呼吸休闲") is None


def test_custom_only_works_without_pack_material(tmp_path):
    """包里不给素材也能用自定义音效（空态下用户自己补）。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    data_dir = tmp_path / "data"
    _wav(data_dir / "sounds" / "actions" / "待机呼吸休闲.wav")

    index = a.load_sound_index(pack, data_dir)
    assert index.path_for("待机呼吸休闲") == data_dir / "sounds" / "actions" / "待机呼吸休闲.wav"


def test_missing_material_is_empty_state_with_reason(tmp_path):
    """没有素材 = 空索引 + 可显示原因（不报错、不伪造）。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    index = a.load_sound_index(pack)
    assert len(index) == 0
    assert not index
    assert index.path_for("涮火锅") is None
    assert index.problems, "空态必须给出可显示的原因"


def test_broken_manifest_degrades_to_same_name(tmp_path):
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    (pack / "sounds" / a.MANIFEST_NAME).write_text("{ 坏 json", encoding="utf-8")
    index = a.load_sound_index(pack)
    assert index.path_for("涮火锅") == pack / "sounds" / "涮火锅.wav"
    assert any("manifest" in p for p in index.problems)


def test_manifest_rejects_path_escape(tmp_path):
    """manifest 里的相对路径不许上跳/绝对路径（与包内索引同一把尺）。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    (pack / "sounds").mkdir(parents=True, exist_ok=True)
    (pack / "outside.wav").write_bytes(b"RIFF")
    (pack / "sounds" / a.MANIFEST_NAME).write_text(json.dumps({
        "schema": 1, "mappings": {"坏的": "../outside.wav"},
    }, ensure_ascii=False), encoding="utf-8")
    index = a.load_sound_index(pack)
    assert index.path_for("坏的") is None
    assert any("路径" in p for p in index.problems)


def test_installed_index_sounds_list_is_used_and_verified(tmp_path):
    """安装侧把 ``sounds`` 并进 character.json：扫描按它取，摘要不符即拒。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    wav = _wav(pack / "sounds" / "涮火锅.wav")
    sha = a.file_sha256(wav)
    (pack / "character.json").write_text(json.dumps({
        "schema": 1, "id": "shenshen", "sounds": [
            {"name": "涮火锅", "file": "sounds/涮火锅.wav", "sha256": sha, "bytes": wav.stat().st_size},
            {"name": "缺文件", "file": "sounds/缺文件.wav", "sha256": sha, "bytes": 1},
        ]}, ensure_ascii=False), encoding="utf-8")
    index = a.load_sound_index(pack)
    assert index.path_for("涮火锅") == wav
    assert index.path_for("缺文件") is None, "清单里有、盘上没有 → 不算可用"
    assert any("缺文件" in p for p in index.problems)

    wav.write_bytes(b"RIFFxxxx")      # 内容被改：摘要不符必须拒
    index = a.load_sound_index(pack)
    assert index.path_for("涮火锅") is None
    assert any("涮火锅" in p for p in index.problems)


# ------------------------------------------------------------------ 开关/优先级
def _decide(**kwargs):
    from pet import action_sound as a

    base = dict(now=100.0, clip="涮火锅", enabled=True, volume=0.7)
    base.update(kwargs)
    return a.decide(**base)


def test_decision_gate_off_plays_nothing():
    d = _decide(enabled=False)
    assert d.play is False
    assert d.reason == "disabled"


def test_decision_quiet_mode_blocks():
    """免打扰期间不出声（与点击音共用的既有口径）。"""
    d = _decide(quiet=True)
    assert d.play is False and d.reason == "quiet"


def test_decision_yields_to_speech_channel():
    """语音报时/台词在念时动作音效让路（不排队、不打断）。"""
    d = _decide(speech_busy=True)
    assert d.play is False and d.reason == "speech"


def test_decision_yields_to_lyrics():
    d = _decide(music_busy=True)
    assert d.play is False and d.reason == "lyrics"


def test_decision_yields_to_click_sound():
    """点击音的交互反馈不被环境音效打断。"""
    d = _decide(click_busy=True)
    assert d.play is False and d.reason == "click"


def test_decision_min_gap_and_clip_cooldown():
    from pet import action_sound as a

    d = _decide(last_play_at=100.0 - (a.MIN_GAP_S / 2))
    assert d.play is False and d.reason == "min-gap"
    d = _decide(last_play_at=None, clip_played_at=100.0 - (a.CLIP_COOLDOWN_S / 2))
    assert d.play is False and d.reason == "clip-cooldown"
    # 都过了冷却 → 放行，音量来自配置
    d = _decide(last_play_at=100.0 - a.MIN_GAP_S - 0.01,
                clip_played_at=100.0 - a.CLIP_COOLDOWN_S - 0.01, volume=0.42)
    assert d.play is True and d.reason == "play"
    assert d.volume == pytest.approx(0.42)


def test_volume_clamped():
    assert _decide(volume=3.0).volume == pytest.approx(1.0)
    assert _decide(volume=-1.0).volume == pytest.approx(0.0)


# ---------------------------------------------------------------------- 播放器
@pytest.fixture(scope="module")
def qapp():
    """真实 ``QApplication``：播放器在**有事件循环时**把播放推迟到下一轮
    （``QTimer.singleShot(0, ...)``，与 SpriteSoundPlayer 同纪律）。本文件因此
    必须泵事件——否则"单跑绿、并跑红"（别的文件先建过 QApplication）。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    return app


def _flush(qapp) -> None:
    qapp.processEvents()


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _player(tmp_path, *, enabled=True, volume=0.7, index=None):
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    played: list[tuple[Path, float]] = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": enabled, "action_sound_volume": volume},
        index_for=lambda _sprite=None: index if index is not None else a.load_sound_index(pack),
        play=lambda path, vol: (played.append((path, vol)) or True),
        clock=_FakeClock(),
    )
    return player, played


def test_player_plays_mapped_sound_once_per_cooldown(tmp_path, qapp):
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    wav = _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)
    assert player.on_clip_started(None, "涮火锅") is True
    _flush(qapp)
    assert played == [(wav, pytest.approx(0.7))]
    # 同一个动作连续播（idle 循环）不许音效轰炸
    assert player.on_clip_started(None, "涮火锅") is False
    player._clock.now += a.CLIP_COOLDOWN_S + 0.01
    assert player.on_clip_started(None, "涮火锅") is True
    _flush(qapp)
    assert len(played) == 2


def test_player_empty_state_never_plays(tmp_path):
    """没有素材 → 不发声（不伪造、不报错），空态原因可读。"""
    player, played = _player(tmp_path)
    assert player.on_clip_started(None, "涮火锅") is False
    assert played == []
    assert player.last_reason == "no-material"


def test_player_keeps_the_empty_state_diagnosis(tmp_path):
    """空态不是"什么都没有"：扫描给出的原因必须活着到 ``status()``。

    早先写法是 ``self._index_for(sprite) or SoundIndex()``——``SoundIndex.__bool__``
    按"有没有条目"取真值，于是**空索引一律被换成裸 SoundIndex()**，``problems``
    全部丢失（"角色包没有音效素材""音效摘要与安装清单不符，重装该分件"这一类
    可执行提示）。``status()`` 是设置页/报告唯一的诊断面，空了等于让用户自己猜。
    """
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: a.load_sound_index(pack),
        play=lambda path, volume: True,
        clock=_FakeClock())
    assert player.on_clip_started(None, "涮火锅") is False
    status = player.status()
    assert status["count"] == 0
    assert status["problems"], "空态原因不许被缓存层吃掉"
    assert "没有动作音效" in status["problems"][0]


def test_player_respects_switch_off(tmp_path):
    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path, enabled=False)
    assert player.on_clip_started(None, "涮火锅") is False
    assert played == [] and player.last_reason == "disabled"


def test_player_does_not_cut_click_sound(tmp_path):
    """点击音刚响 → 动作音效让路；点击音保护窗过了才允许响。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)
    player.click_busy = lambda: True
    assert player.on_clip_started(None, "涮火锅") is False
    assert player.last_reason == "click"
    player.click_busy = lambda: False
    player._clock.now += a.MIN_GAP_S + 0.01
    assert player.on_clip_started(None, "涮火锅") is True


def test_player_yields_to_speech_then_plays_after(tmp_path, qapp):
    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)
    player.speech_busy = lambda: True
    assert player.on_clip_started(None, "涮火锅") is False
    assert player.last_reason == "speech"
    player.speech_busy = lambda: False
    player._clock.now += 1.0
    assert player.on_clip_started(None, "涮火锅") is True
    _flush(qapp)
    assert len(played) == 1, "语音结束后第一段动作音效必须能响（不是永久拉黑）"


def test_player_survives_provider_exceptions(tmp_path):
    """任一占用判据抛错都只当"没占用"，绝不掀掉动画链路。"""
    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)

    def boom():
        raise RuntimeError("boom")

    player.speech_busy = boom
    player.music_busy = boom
    player.click_busy = boom
    player.quiet = boom
    assert player.on_clip_started(None, "涮火锅") is True


def test_player_uses_click_sound_play_sound_by_default(tmp_path, monkeypatch, qapp):
    """默认播放出口就是既有唯一音效通道（不新造播放器）。"""
    from pet import action_sound as a
    from pet import click_sound

    pack = _pack_dir(tmp_path)
    wav = _wav(pack / "sounds" / "涮火锅.wav")
    calls: list[tuple[Path, float]] = []
    monkeypatch.setattr(click_sound, "play_sound",
                        lambda path, volume=1.0: (calls.append((Path(path), volume)) or True))
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.5},
        index_for=lambda _sprite=None: a.load_sound_index(pack),
        clock=_FakeClock())
    assert player.on_clip_started(None, "涮火锅") is True
    _flush(qapp)
    assert calls == [(wav, pytest.approx(0.5))]


def test_queued_play_is_dropped_when_switched_off(tmp_path, qapp):
    """已经排到下一轮事件循环的那一声，若期间总开关被关掉，必须不发声。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    played: list[Path] = []
    cfg = {"action_sound_enabled": True, "action_sound_volume": 0.7}
    player = a.ActionSoundPlayer(
        config=cfg, index_for=lambda _sprite=None: a.load_sound_index(pack),
        play=lambda path, vol: (played.append(path) or True), clock=_FakeClock())
    assert player.on_clip_started(None, "涮火锅") is True
    cfg["action_sound_enabled"] = False       # 排队期间被关
    _flush(qapp)
    assert played == [], "关掉之后不许补播排队中的那一声"


def test_queued_play_uses_the_rechecked_volume(tmp_path, qapp):
    """排队期间音量被改（含改成 0）：真正发声用的是复核那一刻的音量。

    提交时把音量一起塞进 ``QTimer`` 的回调就等于"用户在这几毫秒里静音了，下一声
    仍按排队时的旧音量响一次"——音量与开关/免打扰/占用同属复核面，必须取复核
    回报的 ``Decision.volume``，而不是排队时那一份。
    """
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    wav = _wav(pack / "sounds" / "涮火锅.wav")
    played: list[tuple[Path, float]] = []
    cfg = {"action_sound_enabled": True, "action_sound_volume": 0.7}
    player = a.ActionSoundPlayer(
        config=cfg, index_for=lambda _sprite=None: a.load_sound_index(pack),
        play=lambda path, vol: (played.append((path, vol)) or True), clock=_FakeClock())
    assert player.on_clip_started(None, "涮火锅") is True
    cfg["action_sound_volume"] = 0.0          # 排队期间被调成静音
    _flush(qapp)
    assert played == [(wav, pytest.approx(0.0))], (
        "静音之后不许按排队时的旧音量补响一声")

    # 反向也要取复核值：排队期间音量被调大，照新音量响
    player._clock.now += max(a.MIN_GAP_S, a.CLIP_COOLDOWN_S) + 0.01
    played.clear()
    cfg["action_sound_volume"] = 0.25
    assert player.on_clip_started(None, "涮火锅") is True
    cfg["action_sound_volume"] = 0.9
    _flush(qapp)
    assert played == [(wav, pytest.approx(0.9))]


@pytest.mark.parametrize("gate,attr,reason", [
    ("quiet", "quiet", "quiet"),
    ("speech", "speech_busy", "speech"),
    ("music", "music_busy", "lyrics"),
    ("click", "click_busy", "click"),
])
def test_queued_play_is_rechecked_against_each_gate(tmp_path, qapp, gate, attr, reason):
    """排到下一轮事件循环的那一声，**发声前**必须重查全部优先级门。

    提交只隔一轮事件循环，但那一轮里用户可能开了免打扰、语音可能开始念：提交时
    的结论不能当成"现在还能响"。复核覆盖面 = ``decide`` 的四个占用门（开关另有
    下面那条既有用例）。
    """
    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)
    flag = {"on": False}
    setattr(player, attr, lambda: flag["on"])
    assert player.on_clip_started(None, "涮火锅") is True, "提交时四个门都没关"
    flag["on"] = True                         # 排队期间这一门翻了起来
    _flush(qapp)
    assert played == [], f"排队期间进入 {gate} 状态后不许出声"
    assert player.last_reason == reason, "被挡下的原因必须可诊断（与 decide 同一套词）"


def test_queued_recheck_reports_the_design_priority(tmp_path, qapp):
    """复核次序与 ``decide`` 同一份：免打扰 > 语音 > 歌词 > 点击。"""
    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)
    state = {"quiet": False, "speech": False, "music": False, "click": False}
    player.quiet = lambda: state["quiet"]
    player.speech_busy = lambda: state["speech"]
    player.music_busy = lambda: state["music"]
    player.click_busy = lambda: state["click"]
    assert player.on_clip_started(None, "涮火锅") is True
    state.update(quiet=True, speech=True, music=True, click=True)
    _flush(qapp)
    assert played == []
    assert player.last_reason == "quiet", "多门同时翻起时报优先级最高的那一条"


def test_blocked_queued_play_does_not_eat_the_next_slot(tmp_path, qapp):
    """没响过的那一声不许占着节流额度（复核不能反向污染正常冷却语义）。"""
    pack = _pack_dir(tmp_path)
    _wav(pack / "sounds" / "涮火锅.wav")
    player, played = _player(tmp_path)
    flag = {"on": False}
    player.speech_busy = lambda: flag["on"]
    assert player.on_clip_started(None, "涮火锅") is True, "提交时语音通道还空闲"
    flag["on"] = True                         # 排队期间语音开始念
    _flush(qapp)
    assert played == []
    # 同一段动作、假钟一格没走：额度归还了才能立刻再提交（否则被 min-gap /
    # clip-cooldown 挡住——那等于"这一段因为一次没响而 8 秒不许响"）
    flag["on"] = False
    assert player.on_clip_started(None, "涮火锅") is True
    _flush(qapp)
    assert [path.name for path, _volume in played] == ["涮火锅.wav"]


def test_switch_off_never_resolves_the_index(tmp_path):
    """开关关着：预热与起播都不解析素材索引（默认关的机器一次盘都不扫）。"""
    from pet import action_sound as a

    calls: list = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": False, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: (calls.append(sprite) or a.SoundIndex()),
        clock=_FakeClock())
    player.warm()
    assert calls == [], "关着的时候预热不许扫盘"
    assert player.on_clip_started(None, "涮火锅") is False
    assert player.last_reason == "disabled"
    assert calls == [], "关着的时候起播连索引都不解析"


def test_player_caches_index_until_refresh(tmp_path):
    """索引缓存：同一目录不重复扫盘；显式 refresh 后能看到新素材。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    player, played = _player(tmp_path)
    assert player.on_clip_started(None, "涮火锅") is False
    _wav(pack / "sounds" / "涮火锅.wav")
    assert player.on_clip_started(None, "涮火锅") is False, "缓存内不该突然看见新文件"
    player.refresh()
    player._clock.now += 1.0
    assert player.on_clip_started(None, "涮火锅") is True


def test_player_picks_up_new_material_without_restart(tmp_path, qapp):
    """issue #344 要求「热加载生效、无需重启」：用户往目录里放 wav 之后不许要求重启。

    素材目录的内容变化**没有通知链**（用户自己往 ``sounds/actions/`` 拖文件，
    应用侧没有任何事件可挂），所以缓存必须自己保鲜：过了 ``INDEX_TTL_S`` 就重扫
    一遍。``refresh()`` 只留给"要立刻生效"的主动失效（切角色/装完新素材）。
    """
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    player, played = _player(tmp_path)
    assert player.on_clip_started(None, "涮火锅") is False
    assert player.last_reason == "no-material"
    _wav(pack / "sounds" / "涮火锅.wav")
    player._clock.now += a.INDEX_TTL_S + 0.01
    assert player.on_clip_started(None, "涮火锅") is True, (
        "放进去即生效：不许要求重启（缓存过期后必须自己重扫）")
    _flush(qapp)
    assert [path.name for path, _volume in played] == ["涮火锅.wav"]


def test_player_does_not_rescan_within_the_ttl(tmp_path):
    """保鲜期之内不重扫：起播路径在毫秒链上，缓存不许每一拍都去扫盘。"""
    from pet import action_sound as a

    scans: list = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: (scans.append(sprite) or a.SoundIndex()),
        play=lambda path, volume: True,
        clock=_FakeClock())
    for _ in range(5):
        player.on_clip_started(None, "涮火锅")
    assert len(scans) == 1, "同一份缓存内五段动画只扫一次盘"
    player._clock.now += a.INDEX_TTL_S + 0.01
    player.on_clip_started(None, "涮火锅")
    assert len(scans) == 2, "过了保鲜期重扫一次（热加载的唯一自动出口）"


def test_expired_ttl_only_rescans_when_the_material_actually_changed(tmp_path):
    """保鲜期过期 ≠ 重扫：先比变更戳（4 次 stat），目录没变就只续期。

    整份重扫在 106 段规模上 ≈ 22ms（实测，见 fix-344 报告），落在起播路径上就是
    掉帧；用户改素材是低频动作，不能为它让每 5 秒抖一次。
    """
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    scans: list = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: (scans.append(sprite) or a.load_sound_index(pack)),
        play=lambda path, volume: True,
        clock=_FakeClock())
    player.on_clip_started(None, "涮火锅")
    assert len(scans) == 1
    player._clock.now += a.INDEX_TTL_S + 0.01
    player.on_clip_started(None, "待机呼吸")
    assert len(scans) == 1, "目录一个字节都没变：不许重扫"
    _wav(pack / "sounds" / "待机呼吸.wav")        # 目录真的变了
    player._clock.now += a.INDEX_TTL_S + 0.01
    assert player.on_clip_started(None, "待机呼吸") is True
    assert len(scans) == 2, "变更戳翻了才重扫，且这一扫就把新素材看见了"


# ------------------------------------------------ 显式映射目标的变更戳（P2-02）
def _mapped_pack(tmp_path: Path, mappings: dict[str, str]) -> Path:
    """带 ``sounds/manifest.json`` 显式映射的角色包目录（``sounds/`` 一定存在）。"""
    from pet import action_sound as a

    pack = _pack_dir(tmp_path)
    sounds = pack / "sounds"
    sounds.mkdir(parents=True, exist_ok=True)
    (sounds / a.MANIFEST_NAME).write_text(
        json.dumps({"schema": 1, "mappings": mappings}, ensure_ascii=False),
        encoding="utf-8")
    return pack


def test_explicit_mapping_target_added_into_existing_subdir_is_picked_up(tmp_path, qapp):
    """显式映射指向**子目录**里的文件：起初缺失、之后被补进那个**已有**子目录。

    ``sounds/`` 顶层的 ``mtime`` 不会因子目录里多一个文件而变，``manifest.json`` 也
    没变——变更戳必须把「显式映射的目标 + 它的父目录」纳入，否则那份空索引会被
    一直续期：用户把文件放进去了，到重启前一声不响（P2-02）。
    """
    from pet import action_sound as a

    pack = _mapped_pack(tmp_path, {"涮火锅": "huoguo/涮火锅.wav"})
    sounds = pack / "sounds"
    sub = sounds / "huoguo"
    sub.mkdir(parents=True)                 # 子目录**先就存在**（包作者建的）

    scans: list = []
    played: list[tuple[Path, float]] = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: (scans.append(sprite) or a.load_sound_index(pack)),
        play=lambda path, vol: (played.append((path, vol)) or True),
        clock=_FakeClock())

    before = player.index(None)
    assert before.path_for("涮火锅") is None
    assert before.problems, "缺文件必须如实记进 problems（诊断面）"

    wav = _wav(sub / "涮火锅.wav")           # 只动了已有子目录，顶层 mtime 不变
    player._clock.now += a.INDEX_TTL_S + 0.01
    assert player.on_clip_started(None, "涮火锅") is True, (
        "映射目标补进**已有子目录**也必须被看见：空索引不许被一直续期")
    _flush(qapp)
    assert [path for path, _volume in played] == [wav], "而且真的交给了播放出口"

    after = player.index(None)
    assert after.path_for("涮火锅") == wav
    assert after.problems == (), "文件到位后那条 problems 必须消失"
    assert len(scans) >= 2, "变化靠一次重扫落地"


def test_mapping_targets_keep_the_ttl_cheap_when_nothing_changed(tmp_path):
    """纳入映射目标之后，什么都没变仍然**不整扫**（0.374ms/5s 的承诺不许退化）。"""
    from pet import action_sound as a

    pack = _mapped_pack(tmp_path, {"涮火锅": "huoguo/涮火锅.wav"})
    (pack / "sounds" / "huoguo").mkdir(parents=True)
    _wav(pack / "sounds" / "别的动作.wav")

    scans: list = []
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: (scans.append(sprite) or a.load_sound_index(pack)),
        play=lambda path, volume: True,
        clock=_FakeClock())
    player.index(None)
    assert len(scans) == 1
    for _ in range(5):                       # 保鲜期内：连变更戳都不算
        player.index(None)
    assert len(scans) == 1, "保鲜期内不许重扫"
    for _ in range(3):                       # 过期三次、盘上什么都没变：只 stat
        player._clock.now += a.INDEX_TTL_S + 0.01
        player.index(None)
    assert len(scans) == 1, "什么都没变时不许整扫"


def test_ttl_fast_path_does_no_filesystem_probe(tmp_path, monkeypatch):
    """保鲜期内的 ``index()`` 一次 ``stat`` 都不做。

    防的是"把变更戳改成每次 ``index()`` 都重算"这种退化——扫描计数探针看不见它，
    但它会让毫秒级起播路径每拍碰盘。
    """
    from pet import action_sound as a

    pack = _mapped_pack(tmp_path, {"涮火锅": "huoguo/涮火锅.wav"})
    (pack / "sounds" / "huoguo").mkdir(parents=True)
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: a.load_sound_index(pack),
        play=lambda path, volume: True,
        clock=_FakeClock())
    player.index(None)                       # 首次解析：该 stat 就 stat

    hits = {"n": 0}
    real_stat = Path.stat

    def counting_stat(self, *args, **kwargs):
        hits["n"] += 1
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counting_stat)
    for _ in range(5):
        player.index(None)
    assert hits["n"] == 0, "保鲜期内不许碰盘（变更戳只在过期后算）"


def test_watch_paths_cover_mapping_targets_and_nearest_existing_ancestor(tmp_path):
    """变更戳的路径集：映射目标本身 + 父目录；父目录链不存在就给最近的存在祖先。"""
    from pet import action_sound as a

    pack = _mapped_pack(tmp_path, {
        "涮火锅": "huoguo/涮火锅.wav",       # 父目录存在
        "待机呼吸": "late/2026/待机呼吸.wav",  # 整条链路都不存在
    })
    sounds = pack / "sounds"
    (sounds / "huoguo").mkdir(parents=True)
    data_dir = tmp_path / "data"
    custom = data_dir / "sounds" / "actions"
    custom.mkdir(parents=True)
    (custom / a.MANIFEST_NAME).write_text(json.dumps({
        "schema": 1, "mappings": {"点击回应": "mine/点击回应.wav"},
    }, ensure_ascii=False), encoding="utf-8")

    sources = list(a.load_sound_index(pack, data_dir).sources)
    assert sounds / "huoguo" / "涮火锅.wav" in sources, "映射目标本身要盯（从无到有）"
    assert sounds / "huoguo" in sources, "它的父目录也要盯"
    assert sounds / "late" / "2026" / "待机呼吸.wav" in sources, "缺失的目标也列着"
    assert sounds in sources, "父目录链不存在时退到最近的存在祖先"
    assert custom / "mine" / "点击回应.wav" in sources, "自定义覆盖那一层也要盯"
    assert len(sources) == len(set(sources)), "路径集去重（同一条不许 stat 两遍）"


# ------------------------------------------------------------------ 模块边界
def test_action_sound_is_qt_and_chat_free():
    """no-chat 变体 / 无 Qt 环境都能导入：**模块顶层**不导入 Qt、不依赖 chat。

    函数内的惰性 import（``QTimer``/``click_sound``）是刻意的：解析层要被无 Qt
    环境与 no-chat 变体共用，只有真正提交播放时才碰 Qt。
    """
    import ast

    from pet import action_sound as a

    source = Path(a.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names: list[str] = []
    for node in tree.body:                  # 只看模块顶层语句
        if isinstance(node, ast.ImportFrom):
            mod = "." * (node.level or 0) + (node.module or "")
            names.append(mod)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    joined = " ".join(names)
    assert "PySide6" not in joined, "动作音效解析层不许在顶层依赖 Qt"
    assert "chat" not in joined, "动作音效是核心能力，不许依赖 chat 模块"
    assert a.AUDIO_SUFFIX == ".wav"


# ------------------------------------------------------------------ 行为层接线
def test_behavior_controller_registers_and_releases_clip_started_hook():
    """`_ensure_hooks` 把起播出口挂到 sprite；detach 时归还（跨屏移交不串味）。"""
    from PySide6.QtCore import QRect

    from pet.sprite_behavior import BehaviorController

    class _Sprite:
        interaction_state = "normal"

    controller = BehaviorController(QRect(0, 0, 800, 600))
    sprite = _Sprite()
    seen: list[tuple[object, str]] = []
    controller.on_clip_started = lambda s, name: seen.append((s, name))

    controller._ensure_hooks(sprite)
    assert callable(sprite._clip_started_cb)
    sprite._clip_started_cb(sprite, "涮火锅")
    assert seen == [(sprite, "涮火锅")]

    controller.forget(sprite)
    assert sprite._clip_started_cb is None, "移交后旧控制器不许再收到起播"


def test_behavior_controller_without_hook_is_noop():
    from PySide6.QtCore import QRect

    from pet.sprite_behavior import BehaviorController

    class _Sprite:
        interaction_state = "normal"

    controller = BehaviorController(QRect(0, 0, 800, 600))
    sprite = _Sprite()
    controller._ensure_hooks(sprite)
    sprite._clip_started_cb(sprite, "待机")      # 未接线 = 无声、不抛
