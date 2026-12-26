# -*- coding: utf-8 -*-
"""设置页「识别诊断」：一行按钮 + 后台采样 + 可复制的诊断文本（4.5 D4.5-B1）。

为什么需要这一行：用户报"不唱歌 / 歌词不对"时，此前只知道"不唱了"——四层证据
（系统媒体会话 / 端点峰值 / 逐进程音频会话 / 播放器窗口标题）各自看到了什么、
判定为什么这么下，全在代码里。作者线把这一块做成"设置页按钮 + 命令行探针共用
一份格式"，本批移植。

三条产品契约：

1. **仅 Windows**（三层系统接口都是 Windows 专属）：非 Windows 不建控件、不出行；
2. **不在 GUI 线程采样**：底层有 5 处同步 COM 调用，卡住时按钮不许永久停在
   "采样中…"——后台采、定时轮询、超时也收尾（与「自动检测播放器」同一套写法）；
3. **文本可复制**：诊断的用途就是贴给别人看，模态框里必须能选中/复制。
"""

from __future__ import annotations

import sys
import time

import pytest

from pet.music import diagnostics as music_diagnostics
from pet.music import settings as settings_music

pytest.importorskip("PySide6")


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _InfoBox:
    """捕获诊断框的正文与详细文本（不弹真窗口）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, parent, title, text, detailed=""):
        self.calls.append((str(title), str(text), str(detailed)))


@pytest.fixture
def dialog(tmp_path, monkeypatch):
    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(Config(tmp_path), include_ai=True)


@pytest.mark.skipif(sys.platform != "win32", reason="音乐识别诊断行仅在 Windows 设置页构造")
def test_diagnostics_row_is_offered_on_windows(dialog):
    rows = settings_music.diagnostics_rows(dialog)
    assert [row.objectName() for row in rows] == ["settingRow_music_diagnostics"]
    row = rows[0]
    assert row.label.text() == "识别诊断"
    assert row.control is getattr(dialog, "music_diagnostics_btn", None)


def test_diagnostics_row_is_absent_off_windows(dialog, monkeypatch):
    """非 Windows：三层系统接口都没有，不建控件也不出行（不留死按钮）。"""
    monkeypatch.setattr(sys, "platform", "linux")
    assert settings_music.diagnostics_rows(dialog) == []


@pytest.mark.skipif(sys.platform != "win32", reason="音乐识别诊断行仅在 Windows 设置页构造")
def test_run_diagnostics_shows_the_rendered_text(dialog, monkeypatch):
    box = _InfoBox()
    monkeypatch.setattr(settings_music, "_show_diagnostics_box", box)
    monkeypatch.setattr(
        settings_music.diagnostics,
        "collect",
        lambda **kwargs: music_diagnostics.Report(
            status="playing", audio_state="audible", session_state="playing",
            reasons=("系统在出声。",), peak=0.4, peak_available=True,
            audio_rows=(), audio_available=True, window_reason="没有检测到已知播放器进程。",
        ),
    )

    settings_music.run_diagnostics(dialog)
    assert settings_music.poll_diagnostics(dialog) is True

    assert box.calls, "点了按钮却没有出诊断"
    _title, text, detailed = box.calls[0]
    assert "判定" in detailed and "在播" in detailed
    assert dialog.music_diagnostics_btn.isEnabled() is True
    assert dialog.music_diagnostics_btn.text() == settings_music.DIAGNOSTICS_BUTTON_LABEL


@pytest.mark.skipif(sys.platform != "win32", reason="音乐识别诊断行仅在 Windows 设置页构造")
def test_run_diagnostics_times_out_without_leaving_the_button_stuck(dialog, monkeypatch):
    """采样线程不返回时，轮询到期限就收尾并说明"没采到"，不许永久 disabled。"""
    box = _InfoBox()
    monkeypatch.setattr(settings_music, "_show_diagnostics_box", box)

    def never_finishes(**kwargs):
        time.sleep(2.0)
        return music_diagnostics.Report()

    monkeypatch.setattr(settings_music.diagnostics, "collect", never_finishes)
    monkeypatch.setattr(settings_music, "DIAGNOSTICS_TIMEOUT_SECONDS", 0.1)

    settings_music.run_diagnostics(dialog)
    assert dialog.music_diagnostics_btn.isEnabled() is False
    dialog._music_diag_deadline = time.monotonic() - 1.0  # 期限已到
    assert settings_music.poll_diagnostics(dialog) is True

    _title, text, detailed = box.calls[0]
    assert "超时" in (text + detailed)
    assert dialog.music_diagnostics_btn.isEnabled() is True


@pytest.mark.skipif(sys.platform != "win32", reason="音乐识别诊断行仅在 Windows 设置页构造")
def test_collect_is_called_off_the_gui_thread(dialog, monkeypatch):
    """采样必须在别的线程上跑：GUI 线程同步碰 COM 会把窗口冻住（#339 的教训）。"""
    import threading

    seen: list[str] = []

    def fake_collect(**kwargs):
        seen.append(threading.current_thread().name)
        return music_diagnostics.Report()

    monkeypatch.setattr(settings_music.diagnostics, "collect", fake_collect)
    monkeypatch.setattr(settings_music, "_show_diagnostics_box", _InfoBox())

    settings_music.run_diagnostics(dialog)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not seen:
        time.sleep(0.01)
    assert seen, "没有发起采样"
    assert seen[0] != threading.current_thread().name
