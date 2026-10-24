# -*- coding: utf-8 -*-
"""受控执行 v2：总开关与设置页（阶段三b，SPEC §1.15 / §3 设置 UI / §2.5.6）。

按 `docs/SETTINGS-CHANGE-GATES.md` 的准出清单，覆盖：默认值、布尔归一（手写 `"false"`
不许被误开）、持久化 round trip、依赖（`chat_agent_tools`）、设置页行存在且保存会写盘、
只读状态页的文案（配方表 + latch 恢复条件 + 诚实边界）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat import exec_runtime as exec_runtime_module
from pet.chat import exec_status_dialog
from pet.config import Config


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _config(tmp_path) -> Config:
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    return cfg


def test_switch_defaults_to_on_but_still_needs_a_confirmation(tmp_path):
    """4.5.0 UX 返工：受控执行默认**开**（用户反馈"安全划太死"）。

    默认开的是能力，不是授权——每次执行仍过一次确认框（那条在
    `tests/test_agent_exec_runtime.py` / `test_assistant_defaults.py` 里钉住）。
    """
    cfg = Config(base=tmp_path / "cfg")
    assert cfg.get("chat_agent_exec") is True
    assert exec_runtime_module.exec_enabled(cfg) is True
    # 依赖仍在：工具总开关关掉，执行也不可用。
    cfg.set("chat_agent_tools", False)
    assert exec_runtime_module.exec_enabled(cfg) is False


def test_string_false_is_not_read_as_enabled(tmp_path):
    """配置手写成 `"false"` 不许被 `bool("false") is True` 误开。"""
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_exec", "false")
    assert cfg.get("chat_agent_exec") is False
    assert exec_runtime_module.exec_enabled(cfg) is False
    cfg.set("chat_agent_exec", "on")
    assert cfg.get("chat_agent_exec") is True


def test_persistence_round_trip(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_exec", True)
    cfg.save()
    reloaded = Config(base=tmp_path / "cfg")
    assert reloaded.get("chat_agent_exec") is True
    reloaded.set("chat_agent_exec", False)
    reloaded.save()
    assert Config(base=tmp_path / "cfg").get("chat_agent_exec") is False


def test_execution_requires_the_tools_switch(tmp_path):
    """§1.15 的依赖：工具总开关关着时，执行开关开着也不可用。"""
    cfg = _config(tmp_path)
    cfg.set("chat_agent_exec", True)
    assert exec_runtime_module.exec_enabled(cfg) is True
    cfg.set("chat_agent_tools", False)
    assert exec_runtime_module.exec_enabled(cfg) is False


def test_settings_page_has_the_switch_and_saves_it(qt_app, tmp_path):
    """4.5.0 起开关在**助手设置抽屉**（AI 对话不再是执行功能的使用者）。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _config(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert drawer.rows["chat_agent_exec"].isChecked() is True  # 默认开
        drawer.rows["chat_agent_exec"].setChecked(False)
        assert drawer.save() is True
        assert cfg.get("chat_agent_exec") is False  # 内存态
        assert Config(base=tmp_path / "cfg").get("chat_agent_exec") is False  # 落盘 round trip
    finally:
        drawer.deleteLater()
        qt_app.processEvents()


def test_settings_row_wording_covers_the_required_traits(qt_app, tmp_path):
    """§3 设置 UI 的必备文案（4.5.0 缩短后仍必须在）：默认开 + 真实风险 + 每次确认
    + 120 秒口径，一句废话都不留。"""
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.settings_widgets import SettingRow

    cfg = _config(tmp_path)
    page = AssistantSettingsDrawer(cfg)
    try:
        row = page.findChild(SettingRow, "settingRow_chat_agent_exec")
        assert row is not None
        # 复审 P1-3：说明压成一行人话，细则收进「了解更多」——断言读**全文**
        # （收起态 + 展开态），关键词一个没丢，只是搬到了展开区。
        text = page.hint_for("chat_agent_exec")
        assert page.short_hint_for("chat_agent_exec") in row.hint_label.text()
        assert page.detail_for("chat_agent_exec"), "细则必须还在（只是收起来了）"
        assert len(page.short_hint_for("chat_agent_exec")) <= 26, "收起态要是一行人话"
        assert "当前的用户权限" in text and "不是沙箱" in text
        assert "每次执行都会弹一次确认框" in text
        assert "120 秒" in text
        assert "默认开启" in text
        # 2 句话以内：缩短文案不许把副作用藏在长段落里
        assert len([part for part in text.split("。") if part.strip()]) <= 3, text
    finally:
        page.deleteLater()
        qt_app.processEvents()


def test_status_text_reports_the_switch_and_the_latch_recovery_rule(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_exec", False)
    text = exec_status_dialog.status_text(cfg)
    assert "受控执行总开关：关" in text
    exec_runtime_module.reset_exec_runtime()
    cfg.set("chat_agent_exec", True)
    runtime = exec_runtime_module.exec_runtime_for(cfg, enablement=lambda: None) or None
    try:
        text = exec_status_dialog.status_text(cfg)
        if runtime is not None:
            assert "已解析的可执行文件" in text
            assert "本回合已用" in text
    finally:
        if runtime is not None:
            runtime.coordinator.latch_up("audit_blocked", str(tmp_path / "cfg"))
            latched = exec_status_dialog.status_text(cfg)
            assert "禁用状态：已禁用" in latched
            assert "重启应用" in latched
            assert "拨开关、改配置、等一段时间都不会清除" in latched
        exec_runtime_module.reset_exec_runtime()


def test_recipes_text_lists_the_eight_builtins_and_the_honest_edges():
    text = exec_status_dialog.recipes_text()
    for recipe_id in (
        "py_version",
        "node_version",
        "uv_version",
        "git_status",
        "git_diff_stat",
        "git_log_oneline",
        "py_run_file",
        "py_pytest",
    ):
        assert recipe_id in text
    assert "[L2]" in text and "[L3]" in text
    assert "Git 会读取仓库配置" in text
    honest = "\n".join(exec_status_dialog._HONEST_LINES)
    assert "不是沙箱" in honest
    assert "不受控" in honest
