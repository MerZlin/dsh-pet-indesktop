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

from pet.agent_exec import confirm as confirm_module
from pet.chat import exec_runtime as exec_runtime_module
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


def test_the_exec_switch_has_no_settings_row_but_still_rules_the_legacy_engine(
        qt_app, tmp_path):
    """B3 改写（规格 §2.5 #22）：`chat_agent_exec` 从用户面移除，能力与键一个字节没动。

    原用例钉"设置页有一个开关、点了能落盘"。控件撤掉之后，判据换成三件事：
    ① 设置页**没有**那一行（连控件都没有）；② 键仍有出厂默认、运行时照旧读它
    （`exec_runtime.exec_enabled` 仍按它+工具总闸判）；③ 它的当前值在「高级 › 诊断」里
    以只读事实说得出来（能力不静默消失）。
    """
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.turn import capability_facts

    cfg = _config(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert "chat_agent_exec" not in drawer.rows
        assert drawer.findChild(object, "settingRow_chat_agent_exec") is None
        assert cfg.get("chat_agent_exec") is True, "出厂仍是开"
        assert exec_runtime_module.exec_enabled(cfg) is True
        cfg.set("chat_agent_exec", False)
        assert exec_runtime_module.exec_enabled(cfg) is False, "运行时照旧读它"
        texts = [label.text() for label in drawer.fact_labels]
        assert "允许写文件：开 / 允许执行命令：开" in texts or any(
            "允许执行命令" in text for text in texts), texts
        assert capability_facts(cfg).exec is False
    finally:
        drawer.deleteLater()
        qt_app.processEvents()


def test_status_row_copy_derives_the_recipe_count(qt_app, tmp_path):
    """「旧引擎配方」入口的条数从配方表**派生**：加一条配方不用改文案也不用改这里。

    B3 改写：行标题与文案换成 `settings_copy` 的逐字版（`旧引擎配方` / `只读：{K} 条内置
    配方，以及它们现在是否被禁用。`），"条数必须派生、不许手抄"这条判据一个字没松；
    措辞里同样不出现引擎内部名词。
    """
    from pet.agent_exec.recipes import RECIPES
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.settings_copy import ADVANCED_RECIPES_DESC
    from pet.assistant.settings_rows import SettingsRow

    cfg = _config(tmp_path)
    page = AssistantSettingsDrawer(cfg)
    try:
        assert ADVANCED_RECIPES_DESC.format(K=len(RECIPES)) == (
            f"只读：{len(RECIPES)} 条内置配方，以及它们现在是否被禁用。"), (
            "条数必须由配方表派生：手抄的数字会跟着配方表一起过期"
        )
        row = page.findChild(SettingsRow, "settingRow_chat_agent_exec_status")
        assert row is not None
        assert ADVANCED_RECIPES_DESC.format(K=len(RECIPES)) == row.desc_label.text()
        assert row.title_text == "旧引擎配方"
        assert "Harness" not in row.desc_label.text()
        assert row.isVisibleTo(page), "它在「工具」组里常显（诊断组才是默认收起的那一组）"
    finally:
        page.deleteLater()
        qt_app.processEvents()


#: §1.13 的配方清单闭集（顺序即设置页只读表的顺序）。Harness P0 新增 `py_module`
#: （`python -m pytest|ruff|mypy|compileall` 的逐模块白名单）⇒ 8 → 9。
_EXPECTED_RECIPE_IDS = (
    "py_version",
    "node_version",
    "uv_version",
    "git_status",
    "git_diff_stat",
    "git_log_oneline",
    "py_run_file",
    "py_pytest",
    "py_module",
)
