# -*- coding: utf-8 -*-
"""改名后已打开的聊天窗即时跟随新别名（issue #370 / PR #372）。

PR #372 的「经典窗读别名」「头像口径」「显示名优先级链」已由主线覆盖
（``tests/test_chat_legacy_alias.py`` 钉的是**构造期**与 ``refresh_settings()``
这条既有扇出）。本文件只盯 #372 里当前树仍缺的那一半：**改名动作本身**要能
把已打开的 classic / modern 聊天窗刷成新别名，不必关窗重开。

两个改名入口（legacy ``PetWindow.rename_character`` / overlay
``SpriteMenuFacade.rename_character``）都收敛到 ``PetInstance`` 已有的
``_refresh_chat_windows`` 扇出——不新造信号、不新造第二个刷新实现。

红线：没有别名时逐字沿用今天的输出；改的是**别的**角色时本窗无变化。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

ALIAS = "深深的"
CHARACTER = "shenshen"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _LooseHost:
    """属性一律返回无副作用可调用者的宿主替身（窗口接线会挂几十个回调）。"""

    def __init__(self, **attrs):
        self.__dict__.update(attrs)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args, **kwargs: None


class _FakeRenameDialog:
    @staticmethod
    def getText(*args, **kwargs):
        return ALIAS, True


def _classic(config):
    from pet.chat.legacy_widgets import ChatWindow

    _qapp()
    return ChatWindow(config, CHARACTER)


def _modern(config):
    from pet.chat.widgets import ChatWindow

    _qapp()
    return ChatWindow(config, CHARACTER)


# ---------------------------------------------------------------- 两个改名入口
def test_legacy_rename_entry_notifies_after_writing_the_alias(tmp_path, monkeypatch):
    """legacy 改名入口：写盘之后必须通知（已打开聊天窗靠它刷新）。"""
    from pet.config import Config
    from tests.pet_window_fakes import make_pet_window

    _qapp()
    config = Config(base=tmp_path)
    config.set("character", CHARACTER)
    win = make_pet_window(tmp_path, config=config)
    calls: list[str] = []
    try:
        win.on_character_renamed = lambda: calls.append("renamed")
        monkeypatch.setattr("pet.window.QInputDialog", _FakeRenameDialog)
        win.rename_character()
        assert config.character_alias(CHARACTER) == ALIAS, "改名得先真写进配置"
        assert calls == ["renamed"], "改名后必须广播（供已打开的聊天窗刷新）"
    finally:
        win.close()
        win.deleteLater()
        _qapp().processEvents()


def test_overlay_rename_entry_refreshes_chat_windows(tmp_path, monkeypatch):
    """overlay 改名入口（sprite 右键）：与 legacy 入口同一条扇出。"""
    from pet.config import Config
    from pet.sprite_menu_facade import SpriteMenuFacade

    _qapp()
    config = Config(base=tmp_path)
    config.set("character", CHARACTER)
    calls: list[str] = []
    instance = SimpleNamespace(_refresh_chat_windows=lambda: calls.append("refresh"))
    shell = SimpleNamespace(_config=config, show_bubble=None, _instance=instance)
    facade = SpriteMenuFacade(shell)
    monkeypatch.setattr("pet.sprite_menu_facade.QInputDialog", _FakeRenameDialog)
    facade.rename_character()
    assert config.character_alias(CHARACTER) == ALIAS
    assert calls == ["refresh"], "overlay 改名后必须刷新已打开的聊天窗"


# ---------------------------------------------------------------- 接线与扇出
def test_wire_window_installs_the_rename_broadcast():
    """每窗接线要点上改名回调，且指向**既有**的聊天窗扇出。"""
    from pet.services.window_wiring import wire_window

    calls: list[str] = []

    class _Instance(_LooseHost):
        slot_id = None

        def _slot_wrap(self, fn):
            return fn

        def _refresh_chat_windows(self):
            calls.append("refresh")

    shell = _LooseHost(enable_chat=False, chat_build_capable=False, _instances=())
    instance = _Instance()
    instance.shell = shell
    win = _LooseHost()
    wire_window(instance, win, restore_fun_windows=lambda: None)
    assert callable(win.on_character_renamed), "接线必须注入 on_character_renamed"
    win.on_character_renamed()
    assert calls == ["refresh"]


def test_rename_reaches_both_open_chat_windows(tmp_path):
    """端到端：真 PetInstance + 真两个聊天窗 + 真接线，改名后不关窗就换名。"""
    from pet.app import PetInstance
    from pet.config import Config
    from pet.services.window_wiring import wire_window

    config = Config(base=tmp_path)
    config.set("character", CHARACTER)
    classic = _classic(config)
    modern = _modern(config)
    shell = _LooseHost(enable_chat=False, chat_build_capable=False, _instances=())
    instance = PetInstance(shell, config)
    instance.legacy_chat_window = classic
    instance.modern_chat_window = modern
    win = _LooseHost()
    wire_window(instance, win, restore_fun_windows=lambda: None)
    try:
        assert classic.title_label.text() == f"{CHARACTER} · AI 对话"
        assert modern.brand_label.text() == f"{CHARACTER} AI"

        config.set_character_alias(CHARACTER, ALIAS)
        win.on_character_renamed()      # 正是 PetWindow._rename_character 触发的那一个

        assert classic.title_label.text() == f"{ALIAS} · AI 对话"
        assert classic.character_name == ALIAS
        assert modern.brand_label.text() == f"{ALIAS} AI"
        assert modern.character_name == ALIAS
    finally:
        classic.close()
        modern.close()
        _qapp().processEvents()


# ---------------------------------------------------------------- 反向与隔离
def test_clearing_the_alias_restores_the_default_title(tmp_path):
    """清别名回退口径不变：刷完是今天的目录名/素材名，不是空串。"""
    from pet.app import PetInstance
    from pet.config import Config

    config = Config(base=tmp_path)
    config.set("character", CHARACTER)
    classic = _classic(config)
    shell = _LooseHost(enable_chat=False, chat_build_capable=False, _instances=())
    instance = PetInstance(shell, config)
    instance.legacy_chat_window = classic
    try:
        config.set_character_alias(CHARACTER, ALIAS)
        instance._refresh_chat_windows()
        assert classic.title_label.text() == f"{ALIAS} · AI 对话"
        config.set_character_alias(CHARACTER, "")
        instance._refresh_chat_windows()
        assert classic.title_label.text() == f"{CHARACTER} · AI 对话"
        assert classic.avatar_label.text() == "S"
    finally:
        classic.close()
        _qapp().processEvents()


def test_renaming_another_character_leaves_the_open_window_alone(tmp_path):
    """别名按角色隔离：改的是别的角色时已打开的本窗一次都不变。"""
    from pet.app import PetInstance
    from pet.config import Config

    config = Config(base=tmp_path)
    config.set("character", CHARACTER)
    classic = _classic(config)
    shell = _LooseHost(enable_chat=False, chat_build_capable=False, _instances=())
    instance = PetInstance(shell, config)
    instance.legacy_chat_window = classic
    try:
        config.set_character_alias("nobodyelse", ALIAS)
        instance._refresh_chat_windows()
        assert classic.character_name == CHARACTER
        assert classic.title_label.text() == f"{CHARACTER} · AI 对话"
        assert classic.avatar_label.text() == "S"
    finally:
        classic.close()
        _qapp().processEvents()
