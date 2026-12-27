# -*- coding: utf-8 -*-
"""#370 经典聊天窗读角色别名（``character_aliases``）。

现象：modern 窗（``pet/chat/widgets.py::_apply_character_theme``）读
``config.character_alias(character_id)``，classic 窗（``pet/chat/legacy_widgets.py``）
一个字都不读 —— 用户把角色改叫「深深的」之后，现代窗顶栏写着「深深的 AI」，经典窗
顶栏与头像仍是目录名（``shenshen`` / ``S``）。两套名字同屏出现，用户以为改名没生效。

本文件钉住四件事：
1. 有别名时，**头像缩写与显示名同时**用别名（不是只改一处）；
2. 没有别名时，与今天的输出**逐字一致**（头像 ``S``、标题 ``shenshen · AI 对话``）；
3. 空别名 / 空白别名 / 别的角色的别名都不许把头像变成空串或串台；
4. 窗口标题（``setWindowTitle``）仍是「AI 对话」——不引入第二套命名规则；
   改名后由**既有**刷新入口 ``refresh_settings()`` 重跑该段（不新造信号）。

modern 窗一侧只做**同源对照**（它本来就对）：断言两个窗算出来的显示名相同，
因此这不是"两套规则各改一半"，而是同一份取法。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

ALIAS = "深深的"
CHARACTER = "shenshen"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _legacy(tmp_path, character_id: str = CHARACTER, alias: str | None = None):
    from pet.chat.legacy_widgets import ChatWindow
    from pet.config import Config

    config = Config(base=tmp_path)
    if alias is not None:
        config.set_character_alias(character_id, alias)
    _qapp()
    return ChatWindow(config, character_id)


def _modern(tmp_path, character_id: str = CHARACTER, alias: str | None = None):
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    config = Config(base=tmp_path)
    if alias is not None:
        config.set_character_alias(character_id, alias)
    _qapp()
    return ChatWindow(config, character_id)


def test_classic_avatar_and_title_use_the_alias(tmp_path):
    """有别名：头像缩写是「深」而不是目录名首字母「S」，显示名也换成别名。"""
    from pet.chat.legacy_widgets import _initial

    window = _legacy(tmp_path, alias=ALIAS)
    try:
        assert window.avatar_label.text() == "深"
        assert window.avatar_label.text() != _initial(CHARACTER)
        assert window.character_name == ALIAS
        assert window.title_label.text() == f"{ALIAS} · AI 对话"
        # 不引入第二套命名规则：窗口标题仍是固定的「AI 对话」。
        assert window.windowTitle() == "AI 对话"
    finally:
        window.close()
        _qapp().processEvents()


def test_classic_without_alias_matches_todays_output(tmp_path):
    """没有别名：与本改动之前逐字一致（头像 S、标题 shenshen · AI 对话）。"""
    window = _legacy(tmp_path)
    try:
        assert window.avatar_label.text() == "S"
        assert window.character_name == CHARACTER
        assert window.title_label.text() == f"{CHARACTER} · AI 对话"
        assert window.windowTitle() == "AI 对话"
    finally:
        window.close()
        _qapp().processEvents()


@pytest.mark.parametrize("alias", ["", "   ", "\t\n"])
def test_blank_alias_never_empties_the_avatar(tmp_path, alias):
    """空/空白别名：回落到今天的显示名，头像不许变成空串（更不许只留空格）。"""
    window = _legacy(tmp_path, alias=alias)
    try:
        assert window.avatar_label.text() == "S"
        assert window.avatar_label.text().strip() != ""
        assert window.title_label.text() == f"{CHARACTER} · AI 对话"
    finally:
        window.close()
        _qapp().processEvents()


def test_alias_of_another_character_does_not_leak(tmp_path):
    """别名按角色隔离：别的角色被改名叫「深深的」不影响本窗。"""
    from pet.config import Config
    from pet.chat.legacy_widgets import ChatWindow

    config = Config(base=tmp_path)
    config.set_character_alias("nobodyelse", ALIAS)
    _qapp()
    window = ChatWindow(config, CHARACTER)
    try:
        assert window.avatar_label.text() == "S"
        assert window.character_name == CHARACTER
    finally:
        window.close()
        _qapp().processEvents()


def test_character_message_avatar_uses_the_alias_and_user_side_is_untouched(tmp_path):
    """消息气泡：角色侧头像同样取别名首字；用户侧仍是「你」（不变的既有口径）。"""
    window = _legacy(tmp_path, alias=ALIAS)
    try:
        assistant_row = window._add("assistant", "在的。")
        user_row = window._add("user", "你好。")
        assert assistant_row.avatar.text() == "深"
        assert user_row.avatar.text() == "你"
    finally:
        window.close()
        _qapp().processEvents()


def test_same_naming_rule_as_the_modern_window(tmp_path):
    """与 modern 窗同源：两个窗对同一份配置算出同一个显示名（它不是第二套规则）。"""
    legacy = _legacy(tmp_path, alias=ALIAS)
    modern = _modern(tmp_path, alias=ALIAS)
    try:
        assert legacy.character_name == modern.character_name == ALIAS
        assert modern.brand_label.text() == f"{ALIAS} AI"
        assert legacy.title_label.text() == f"{modern.character_name} · AI 对话"
    finally:
        legacy.close()
        modern.close()
        _qapp().processEvents()


def test_rename_updates_bubbles_already_on_screen(tmp_path):
    """改名时屏上已有的角色气泡也跟上（否则顶栏换了名字、底下还顶着旧首字母）。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    _qapp()
    from pet.chat.legacy_widgets import ChatWindow

    window = ChatWindow(config, CHARACTER)
    try:
        assistant_row = window._add("assistant", "在的。")
        user_row = window._add("user", "你好。")
        assert assistant_row.avatar.text() == "S"
        config.set_character_alias(CHARACTER, ALIAS)
        window.refresh_settings()
        assert assistant_row.avatar.text() == "深"
        assert user_row.avatar.text() == "你"      # 用户侧不动
    finally:
        window.close()
        _qapp().processEvents()


def test_alias_rename_is_picked_up_by_the_existing_refresh_entry(tmp_path):
    """改名后由既有 ``refresh_settings()``（聊天设置窗关闭时的扇出）重跑该段。

    刻意**不新造信号**：modern 窗走的就是这条刷新入口，classic 也接同一条。
    """
    from pet.config import Config

    config = Config(base=tmp_path)
    _qapp()
    from pet.chat.legacy_widgets import ChatWindow

    window = ChatWindow(config, CHARACTER)
    try:
        assert window.avatar_label.text() == "S"
        config.set_character_alias(CHARACTER, ALIAS)
        window.refresh_settings()
        assert window.character_name == ALIAS
        assert window.avatar_label.text() == "深"
        assert window.title_label.text() == f"{ALIAS} · AI 对话"
        # 恢复默认名后同样跟上（反向不留残影）。
        config.set_character_alias(CHARACTER, "")
        window.refresh_settings()
        assert window.avatar_label.text() == "S"
        assert window.title_label.text() == f"{CHARACTER} · AI 对话"
    finally:
        window.close()
        _qapp().processEvents()


def test_modern_hidden_pet_fallback_uses_the_alias_initial(tmp_path):
    """桌宠取不到画面时，modern 窗头像退回**显示名**首字，不是目录名首字母。

    issue #370 的 PR 评论承诺过「顺带修了现代窗在桌宠隐藏时也退回英文字母的同类
    小问题」，当时没落到这一行：``_update_header_avatar`` 的兜底原本用
    ``_initial(self.character_id)``，于是改名成「深深的」之后、桌宠隐藏时头像仍是
    ``S`` 而不是「深」。这里用"拿不到 pixmap"的普通对象充当 ``pet_link.pet_window``
    来走那条兜底路径（``icon_pixmap`` 在帧未就绪时本来就返回空 ``QPixmap``）。
    """
    from pet.chat.legacy_widgets import _initial

    modern = _modern(tmp_path, alias=ALIAS)
    try:
        class _NoFrame:
            @staticmethod
            def icon_pixmap(_size):
                from PySide6.QtGui import QPixmap

                return QPixmap()

        modern.pet_link.pet_window = _NoFrame()
        modern._update_header_avatar()
        assert modern.avatar_label.text() == _initial(ALIAS) == "深"
        assert modern.avatar_label.text() != _initial(CHARACTER)
    finally:
        modern.close()
        _qapp().processEvents()
