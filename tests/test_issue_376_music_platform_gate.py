# -*- coding: utf-8 -*-
"""issue #376：非 Windows 上「音乐」整组不该出现（死按钮）。

用户报告（macOS）：右键「音乐」子菜单能打开，但暂停 / 上一首 / 下一首点了静默
无效。根因是菜单可用性只看了配置键 ``music_lyric_enabled``，没有平台判据——而
音乐的三块能力全都建在 Windows 系统媒体控制（SMTC）上：传输控制没有跨平台 API，
播放器定位 ``pet/music/players.py::_search_filesystem`` 在非 Windows 直接返回
``None``。

本测试钉的是**同一份判据**：菜单投影（``registry.available_ids``）、回调闸
（``context_menus.shared._music_gated``）与设置行（``music/settings.music_supported``）
必须一起说"本平台不支持"，不能出现"菜单有、点了没用"或"菜单没了、回调还能拉起
控制器"这两种偏差。

判据用 monkeypatch 替换 ``sys.platform``（而不是跳过非 Windows 的用例）：本机是
Windows，只有把平台翻过去才能证明非 Windows 分支真的生效。
"""

from __future__ import annotations

import sys

import pytest

from pet.context_menus import registry
from pet.music import settings as music_settings

MUSIC_ACTION_IDS = (
    "music_pause",
    "music_next",
    "music_prev",
    "music_quit",
    "music_lyric_align",
    "music_open_netease",
    "music_open_qqmusic",
    "music_open_kugou",
    "music_open_soda",
)


class _FakePet:
    """``available_ids`` 只需要 ``cfg.get`` 与回调存在性（``_callback_available``）。"""

    def __init__(self, *, lyrics_on: bool = True) -> None:
        self._cfg = {"music_lyric_enabled": lyrics_on}

    @property
    def cfg(self):
        return self

    def get(self, key, default=None):
        return self._cfg.get(key, default)


@pytest.fixture()
def _platform(monkeypatch):
    def set_platform(name: str) -> None:
        monkeypatch.setattr(sys, "platform", name)

    return set_platform


def test_music_supported_matches_the_execution_layer(_platform):
    """判据与执行层同源：播放器定位在非 Windows 本来就返回 None。"""
    _platform("win32")
    assert music_settings.music_supported() is True
    _platform("darwin")
    assert music_settings.music_supported() is False
    _platform("linux")
    assert music_settings.music_supported() is False


def test_browser_media_row_shares_the_same_platform_truth(_platform):
    """设置行不能和菜单说两套话：浏览器媒体会话也是 SMTC。"""
    _platform("darwin")
    assert music_settings.browser_media_supported() == music_settings.music_supported()


def test_music_actions_are_absent_on_macos(_platform):
    """非 Windows：九条音乐动作一条都不进可用集（布局解析会顺带丢掉空子菜单）。"""
    _platform("darwin")
    ids = registry.MENU_ACTIONS.available_ids(_FakePet(lyrics_on=True))
    assert [aid for aid in MUSIC_ACTION_IDS if aid in ids] == []
    # 消费统计与音乐无关，不该被平台门连带剔除。
    assert "agent_cost" in ids


def test_music_actions_are_present_on_windows(_platform):
    """Windows：歌词开着时九条都在（证明上一条的红不是"全都不可用"）。"""
    _platform("win32")
    ids = registry.MENU_ACTIONS.available_ids(_FakePet(lyrics_on=True))
    assert [aid for aid in MUSIC_ACTION_IDS if aid not in ids] == []


def test_lyrics_switch_still_gates_on_windows(_platform):
    """Windows 上的既有行为不变：歌词关着时传输控制与对齐不出现。"""
    _platform("win32")
    ids = registry.MENU_ACTIONS.available_ids(_FakePet(lyrics_on=False))
    for aid in ("music_pause", "music_next", "music_prev", "music_quit", "music_lyric_align"):
        assert aid not in ids
    # 「打开某播放器并播放」只受平台门，不受歌词开关影响（既有的口径）。
    assert "music_open_netease" in ids


def test_direct_builder_call_is_refused_off_windows(_platform):
    """回调闸：绕过菜单直调建造器（旧布局残留 / 用户编排陈旧节点）也建不出条目。"""
    from pet.context_menus import shared

    _platform("darwin")
    assert shared._music_gated() is True
    _platform("win32")
    assert shared._music_gated() is False
