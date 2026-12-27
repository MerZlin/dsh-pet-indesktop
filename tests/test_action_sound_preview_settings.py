# -*- coding: utf-8 -*-
"""设置页「动作音效包」面板（导入 + 逐段试听）的聚焦回归（issue #344b）。

这个面板是 issue #344b 的用户面：用户在「互动 → 点击与音效 → 点击反馈」组里

1. 选一个**目录或 zip** 导入音效包，导入结果逐条列出来（装了什么 / 拒绝了什么）；
2. 导入后**一行一段**地试听 / 停止，不写任何持久状态；
3. 没素材时空态说人话（"0 段" + 为什么），不装"已就绪"。

四件事分开测：装配（行真的在互动域里）、导入（无对话框的程序化入口）、试听
（走唯一出口、不碰配置）、空态（没有素材时如实说）。**面板不另挂常显的审计大块**
（A12 精简）：核对面是导入后那一屏原文 + 状态行的段数。

面板本身住在 ``pet/settings_domains/sound_pack.py``：``modern_settings_dialog.py``
的行数余量是 0（2694/2694），所以这一整块职责只能落在域模块里。
"""
from __future__ import annotations

import struct
from pathlib import Path

import pytest

pytest.importorskip("PySide6")


def _wav(path: Path, frames: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    path.write_bytes(header + data)
    return path


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _SpyConfig:
    """只读配置面 + 写审计：面板**不许**写任何键（写入会被记下来）。"""

    def __init__(self, values=None):
        self.values = dict(values or {})
        self.writes: list[tuple[str, object]] = []

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.writes.append((key, value))


@pytest.fixture
def panel(tmp_path, monkeypatch):
    """独立面板（注入了 hermetically 的目录）+ 记录用的播放/停止替身。"""
    from pet import click_sound
    from pet.settings_domains.sound_pack import SoundPackPanel

    app = _qapp()
    played: list[tuple[Path, float]] = []
    stopped: list[bool] = []
    monkeypatch.setattr(click_sound, "play_sound",
                        lambda path, volume=1.0: played.append((Path(path), volume)) or True)
    monkeypatch.setattr(click_sound, "stop_all", lambda: stopped.append(True) or True)
    data_dir = tmp_path / "data"
    pack = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    config = _SpyConfig({"action_sound_enabled": False, "action_sound_volume": 0.5})
    widget = SoundPackPanel(data_dir=data_dir, asset_dir=pack, config=config)
    app.processEvents()
    yield widget, pack, data_dir, played, stopped, config
    widget.deleteLater()
    app.processEvents()


# ------------------------------------------------- 精简：不再挂常显的审计大块
def test_panel_has_no_always_on_audit_block(panel):
    """面板不再常显一整块索引导出（A12 精简：信息多不等于完善）。

    核对面只留"我刚导入的那一屏原文"（``ImportResult.report()``）+ 状态行的段数；
    没导入过就不该有第二块文本区一直占着版面。
    """
    from PySide6.QtWidgets import QPlainTextEdit

    widget, _pack, _data, _played, _stopped, _cfg = panel

    assert widget.findChild(QPlainTextEdit, "soundPackAudit") is None
    assert widget.findChildren(QPlainTextEdit) == []
    assert not hasattr(widget, "audit_text")


def test_import_then_audition_still_work_without_the_audit_block(panel, tmp_path):
    """精简之后导入 → 逐段出现 → 试听 → 停止这条闭环一位不少。"""
    widget, _pack, data_dir, played, stopped, _cfg = panel
    src = tmp_path / "src"
    _wav(src / "涮火锅.wav")

    result = widget.import_from(src)

    assert [s.clip for s in result.imported] == ["涮火锅"]
    assert set(widget.rows()) == {"涮火锅"}
    assert "1 段" in widget.status_text()
    assert "涮火锅" in widget.result_text()          # 导入结果原文仍在（这就是核对面）

    widget.play("涮火锅")
    assert played == [(data_dir / "sounds" / "actions" / "涮火锅.wav", 0.5)]
    widget.stop()
    assert stopped == [True]


def test_manifest_with_historical_pack_block_does_not_break_the_panel(panel):
    """旧文件里那份 ``pack{id,version}``（本版不写也不读）惰性忽略：不崩、不挡播放。"""
    import json

    widget, _pack, data_dir, played, _stopped, _cfg = panel
    custom = data_dir / "sounds" / "actions"
    _wav(custom / "涮火锅.wav")
    (custom / "manifest.json").write_text(json.dumps({
        "schema": 1,
        "mappings": {"涮火锅": "涮火锅.wav"},
        "pack": {"id": "demo-pack", "version": "1.2.0", "imported_at": 1_700_000_000.0},
    }, ensure_ascii=False), encoding="utf-8")

    widget.refresh()

    assert set(widget.rows()) == {"涮火锅"}
    assert "1 段" in widget.status_text()
    assert widget.hint_text() == ""                  # 没有"结构不符"之类的降级理由
    assert widget.play("涮火锅").played is True
    assert len(played) == 1


# ------------------------------------------------------------------ 装配
def test_panel_row_hangs_off_the_interaction_click_tab():
    """面板是「点击与音效」标签里的一行（不是新域、不是游离控件）。"""
    import tempfile

    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config
    from pet.settings_widgets import SettingsTabContainer

    monkeypatch_off = settings_mod.autostart_mod.is_enabled
    settings_mod.autostart_mod.is_enabled = lambda: False
    app = _qapp()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            dialog = settings_mod.ModernSettingsDialog(Config(Path(tmp)), include_ai=True)
            try:
                row = dialog.findChild(
                    settings_mod.SettingRow, "settingRow_action_sound_pack")
                assert row is not None, "「动作音效包」行没有建出来"
                container = row.parentWidget()
                while container is not None and not isinstance(
                        container, SettingsTabContainer):
                    container = container.parentWidget()
                assert container is not None, "行没有落在互动域的页内标签里"
                assert list(container.keys())[0] == "click"
            finally:
                dialog.close()
                app.processEvents()
    finally:
        settings_mod.autostart_mod.is_enabled = monkeypatch_off


# ------------------------------------------------------------------ 空态
def test_empty_state_says_zero_segments_and_why(panel):
    widget, _pack, _data, _played, _stopped, _cfg = panel
    widget.refresh()

    text = widget.status_text()
    assert "0 段" in text
    assert "没有动作音效" in widget.hint_text()
    assert widget.rows() == {}


# ------------------------------------------------------------------ 导入
def test_import_from_directory_then_lists_every_segment(panel, tmp_path):
    """导入一个目录：状态变 N 段，一行一段出现，结果原文点名装了哪些段。"""
    widget, _pack, data_dir, _played, _stopped, _cfg = panel
    src = tmp_path / "src"
    _wav(src / "涮火锅.wav")
    _wav(src / "待机呼吸休闲.wav")

    result = widget.import_from(src)

    assert result.imported and not result.rejected
    assert (data_dir / "sounds" / "actions" / "涮火锅.wav").is_file()
    assert set(widget.rows()) == {"涮火锅", "待机呼吸休闲"}
    assert "2 段" in widget.status_text()
    assert "涮火锅" in widget.result_text()
    assert "自定义覆盖" in widget.result_text()


def test_import_rejection_is_shown_verbatim_to_the_user(panel, tmp_path):
    """非法文件（mp3）必须在面板上看得见原因，不是"导入成功"了事。"""
    widget, _pack, _data, _played, _stopped, _cfg = panel
    src = tmp_path / "src"
    _wav(src / "涮火锅.wav")
    (src / "轻轻.mp3").write_bytes(b"\x00" * 64)

    result = widget.import_from(src)
    app = _qapp()
    app.processEvents()

    assert result.imported and result.rejected
    assert "轻轻.mp3" in widget.result_text()
    assert "只收 .wav" in widget.result_text()
    # 摘要行也点出条数：用户扫一眼就知道"不是全装进去了"
    assert "1 条不合格" in widget.hint_text()


def test_import_bad_source_is_refused_readably(panel, tmp_path):
    """来源不是目录也不是 zip：点名拒绝，不抛异常。"""
    widget, _pack, _data, _played, _stopped, _cfg = panel
    bogus = tmp_path / "不是包.txt"
    bogus.write_text("hi", encoding="utf-8")

    result = widget.import_from(bogus)

    assert not result.imported
    assert "来源不合格" in result.rejected[0].reason


# ------------------------------------------------------------------ 试听
def test_preview_plays_the_clicked_segment_through_the_single_exit(panel):
    """点「播放」= 该段 wav 走 ``click_sound.play_sound``，音量取配置值。"""
    widget, pack, _data, played, _stopped, _cfg = panel
    _wav(pack / "sounds" / "涮火锅.wav")
    widget.refresh()

    widget.play("涮火锅")

    assert played == [(pack / "sounds" / "涮火锅.wav", 0.5)]
    assert widget.playing() == "涮火锅"


def test_stop_button_stops_through_the_same_chain(panel):
    widget, pack, _data, _played, stopped, _cfg = panel
    _wav(pack / "sounds" / "涮火锅.wav")
    widget.refresh()
    widget.play("涮火锅")

    widget.stop()

    assert stopped == [True]
    assert widget.playing() is None


def test_preview_writes_no_config_key(panel):
    """试听是诊断动作：不写开关、不写音量、不写任何持久状态。"""
    widget, pack, _data, _played, _stopped, cfg = panel
    _wav(pack / "sounds" / "涮火锅.wav")
    widget.refresh()

    widget.play("涮火锅")
    widget.stop()

    assert cfg.writes == []


def test_preview_works_while_the_switch_is_off(panel):
    """``action_sound_enabled`` 出厂是关的——用户正是要在开之前先听一段。"""
    widget, pack, _data, played, _stopped, cfg = panel
    assert cfg.values["action_sound_enabled"] is False
    _wav(pack / "sounds" / "涮火锅.wav")
    widget.refresh()

    widget.play("涮火锅")

    assert len(played) == 1


def test_preview_of_a_vanished_file_says_no_material(panel):
    """文件在扫描之后被删：如实说"没有素材"，不谎报已播。"""
    widget, pack, _data, played, _stopped, _cfg = panel
    sound = _wav(pack / "sounds" / "涮火锅.wav")
    widget.refresh()
    sound.unlink()

    outcome = widget.play("涮火锅")

    assert outcome.played is False
    assert outcome.reason == "no-material"
    assert played == []
