# -*- coding: utf-8 -*-
"""助手设置抽屉：免确认执行（完全授权）那一行（2026-10-25）。

这一行与同卡其它行**语义不同**：它是**即时写盘**的，而且开启方向要二次确认。
两条硬要求各自对应一个真实故障：

1. **开启必须过一次二次确认**（默认按钮与焦点都是「暂时不用」，Esc 同）：这是把
   「每条都问」改成「不问」的那一下，误触的默认方向必须是不放开。
2. **确认后当场落盘**（`set` + `save`）：若跟着抽屉底部的「保存」走，就会出现
   「抽屉显示开、磁盘是关、徽标不亮」这种自相矛盾的界面。
"""

from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import settings as settings_module  # noqa: E402
from pet.assistant.settings import AssistantSettingsDrawer  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEY = "chat_agent_exec_trust_mode"
CONFIG_FILE = "config.json"


def _cfg(tmp_path) -> Config:
    return Config(base=tmp_path)


def _drawer(tmp_path) -> AssistantSettingsDrawer:
    return AssistantSettingsDrawer(_cfg(tmp_path))


def _disk_values(tmp_path) -> dict:
    """盘上那份 config.json（路径来自 `pet.config`，不猜目录名）。"""
    from pet.config import APP_DIR_NAME

    path = tmp_path / APP_DIR_NAME / CONFIG_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 行本身


def test_the_row_exists_with_a_matching_default_and_short_copy(tmp_path):
    drawer = _drawer(tmp_path)
    try:
        toggle = drawer.rows[ROW_KEY]
        assert toggle.objectName() == "assistantChatAgentExecTrust"
        assert toggle.isChecked() is False, "默认是逐条确认：开关必须关着"
        assert ROW_KEY in settings_module.PERMISSION_KEYS

        hint = drawer.hint_for(ROW_KEY)
        assert hint and len(hint) <= 130, f"说明太长（{len(hint)} 字）：{hint}"
        assert "**" not in hint
        for fragment in ("不再问你", "内置配方", "不是沙箱", "免打扰期间也会执行",
                         "记录可查", "默认关"):
            assert fragment in hint, fragment
    finally:
        drawer.deleteLater()


def test_the_row_title_is_the_full_授权_wording(tmp_path):
    from pet.settings_widgets import SettingRow

    drawer = _drawer(tmp_path)
    try:
        row = drawer.findChild(SettingRow, f"settingRow_{ROW_KEY}")
        assert row is not None
        assert row.label.text() == "免确认执行（完全授权）"
        # 说明里必须如实告知「免打扰期间也会执行」（用户可见的知情面）。
        # 复审 P1-3 之后它收在「了解更多」里，读全文断言同一个事实。
        assert "免打扰" in drawer.hint_for(ROW_KEY)
        assert "免打扰" in drawer.detail_for(ROW_KEY)
        # 收起态虽然只有一行，也必须看得懂"开了会怎样"
        short = drawer.short_hint_for(ROW_KEY)
        assert "不再问" in short and "内置配方" in short, short
    finally:
        drawer.deleteLater()


def test_the_exec_row_copy_points_at_the_trust_row_below(tmp_path):
    """同卡上一行（`chat_agent_exec`）要把两件事说清：完全授权在哪、预算多少秒。"""
    drawer = _drawer(tmp_path)
    try:
        hint = drawer.hint_for("chat_agent_exec")
        assert "完全授权模式（下一行）下不再弹框" in hint
        assert "120 秒" in hint
        assert len(hint) <= 130, f"说明太长（{len(hint)} 字）：{hint}"
    finally:
        drawer.deleteLater()


def test_the_toggle_follows_the_disk_value(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert drawer.rows[ROW_KEY].isChecked() is True
        # refresh 不许触发二次确认（只挂 clicked，不挂 toggled）
        drawer.refresh()
        assert drawer.rows[ROW_KEY].isChecked() is True
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 开启方向


def test_cancelling_the_enable_writes_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    asked: list[int] = []
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm",
                            lambda: (asked.append(1), False)[1])
        drawer.rows[ROW_KEY].click()
        assert asked == [1], "开启方向必须问一次"
        assert drawer.rows[ROW_KEY].isChecked() is False, "取消 → 开关回关"
        assert cfg.get(ROW_KEY) == "confirm"
        assert _disk_values(tmp_path).get(ROW_KEY) in (None, "confirm")
    finally:
        drawer.deleteLater()


def test_confirming_the_enable_writes_it_immediately(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        drawer.rows[ROW_KEY].click()
        assert cfg.get(ROW_KEY) == "always"
        assert drawer.rows[ROW_KEY].isChecked() is True
        # 当场落盘：另一个 Config 实例（不经抽屉）读盘也必须是 always
        assert Config(base=tmp_path).get(ROW_KEY) == "always"
        assert emitted == [1], "面板要收到一次保存信号去刷新徽标"
        assert drawer.save_status.isHidden(), "成功时不该留未保存提示"
    finally:
        drawer.deleteLater()


def test_a_failed_write_rolls_the_switch_back(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        cfg.save = lambda: False  # 落盘失败的确定注入面
        drawer.rows[ROW_KEY].click()
        assert drawer.rows[ROW_KEY].isChecked() is False, "写不进去就不许显示成开"
        assert cfg.get(ROW_KEY) == "confirm", "内存也要回退（否则重启仍是逐条确认）"
        assert not drawer.save_status.isHidden()
        assert "未保存" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


def test_a_writing_error_is_reported_and_also_rolls_back(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)

        def _boom():
            raise OSError("磁盘已满")

        cfg.save = _boom
        drawer.rows[ROW_KEY].click()
        assert drawer.rows[ROW_KEY].isChecked() is False
        assert cfg.get(ROW_KEY) == "confirm"
        assert "未保存" in drawer.save_status.text()
        assert "OSError" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 关闭方向


def test_turning_it_off_needs_no_confirmation_and_writes_at_once(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg.set(ROW_KEY, "always")
    assert cfg.save() is True
    drawer = AssistantSettingsDrawer(cfg)
    try:
        def _never():
            raise AssertionError("关闭方向不该弹二次确认")

        monkeypatch.setattr(drawer, "_ask_trust_confirm", _never)
        assert drawer.rows[ROW_KEY].isChecked() is True
        drawer.rows[ROW_KEY].click()
        assert drawer.rows[ROW_KEY].isChecked() is False
        assert cfg.get(ROW_KEY) == "confirm"
        assert Config(base=tmp_path).get(ROW_KEY) == "confirm"
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 二次确认框


def test_the_confirm_dialog_defaults_to_not_now():
    dialog = settings_module.trust_confirm_dialog()
    try:
        assert dialog.objectName() == "assistantTrustConfirm"
        assert dialog.windowTitle() == "开启免确认执行？"
        assert dialog.default_button.text() == "暂时不用"
        assert dialog.isModal()
        # 默认按钮 = 焦点，Esc 与它同向（都是"不放开"）
        assert dialog.default_button.isDefault() is True
        assert dialog.enable_button.isDefault() is False
        assert dialog.focusWidget() is dialog.default_button
        body = dialog.findChild(QLabel, "assistantTrustConfirmBody")
        assert body is not None
        assert body.textFormat() == Qt.TextFormat.PlainText
        text = body.text()
        for fragment in ("内置配方", "不是沙箱", "免打扰", "记录", "随时", "逐条确认"):
            assert fragment in text, fragment
        assert "**" not in text
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- 保存往返


def test_a_plain_save_roundtrip_keeps_the_immediate_value(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(drawer, "_ask_trust_confirm", lambda: True)
        drawer.rows[ROW_KEY].click()
        assert cfg.get(ROW_KEY) == "always"

        drawer.rows["chat_agent_tool_rounds"].setValue(3)
        assert drawer.save() is True
        assert cfg.get(ROW_KEY) == "always", "普通保存不许把即时写盘的档位改回去"
        assert Config(base=tmp_path).get(ROW_KEY) == "always"
        assert drawer.rows[ROW_KEY].isChecked() is True
    finally:
        drawer.deleteLater()
