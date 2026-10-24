# -*- coding: utf-8 -*-
"""设置面归属（S5-2）：六项工具权限从 AI 对话搬家到助手自己的设置抽屉。

三条口径：
1. **搬干净**：AI 设置页不再构造这六项（连同两个入口按钮），AI 自己的联网/记忆/
   扮演设置一条都不许动；搬走后不许留下"待分类（开发期）"的行。
2. **搬到助手**：助手设置抽屉里六项都在，且 `assistant_persona` 一行写明
   "留空 = 内置简版大肥鱼助手"。
3. **作用域与默认值写清楚**：每行都有说明文字，默认值与 `Config` 出厂默认一致
   （`docs/SETTINGS-CHANGE-GATES.md` 的准入要求）。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

AGENT_ROWS = (
    "chat_agent_tools",
    "chat_agent_tool_rounds",
    "chat_agent_fs_roots",
    "chat_agent_write_enabled",
    "chat_agent_write_root",
    "chat_agent_exec",
    # 授权档位（2026-10-25）：与上一行不是一回事（一个管"能不能"，一个管"问不问"）
    "chat_agent_exec_trust_mode",
    "chat_agent_exec_status",
    "chat_agent_timeline",
)


def _cfg(tmp_path):
    return Config(base=tmp_path)


# ------------------------------------------------------------------ 搬干净
def test_ai_settings_page_no_longer_builds_the_agent_rows(tmp_path):
    from pet.chat.ai_settings_page import _AiSettingsPage

    page = _AiSettingsPage(_cfg(tmp_path))
    try:
        for key in AGENT_ROWS:
            assert page.findChild(object, f"settingRow_{key}") is None, (
                f"AI 设置页仍挂着 {key}（本版应搬到助手设置）")
    finally:
        page.deleteLater()


def test_ai_domain_no_longer_claims_the_agent_rows():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "pet" / "settings_domains" / "ai.py").read_text(
        encoding="utf-8")
    for key in AGENT_ROWS:
        assert key not in text, f"settings_domains/ai.py 仍在 claim {key}"


def test_ai_settings_keeps_its_own_rows(tmp_path):
    """搬家不能顺手带走 AI 自己的东西：联网、记忆、扮演、对话历史都还在。"""
    from pet.chat.ai_settings_page import _AiSettingsPage

    page = _AiSettingsPage(_cfg(tmp_path))
    try:
        for key in ("web_search_enabled", "chat_memory_enabled", "roleplay_enabled",
                    "chat_auto_compact"):
            assert page.findChild(object, f"settingRow_{key}") is not None, key
    finally:
        page.deleteLater()


def test_settings_dialog_has_no_uncategorized_rows(tmp_path):
    """搬走后不许有行掉进「待分类（开发期）」。"""
    import pet.modern_settings_dialog as dlg_mod

    dialog = dlg_mod.ModernSettingsDialog(_cfg(tmp_path))
    try:
        text = dialog.findChild(object, "settingsDomain_uncategorized")
        assert text is None
        labels = [child.text() for child in dialog.findChildren(object)
                  if hasattr(child, "text") and callable(getattr(child, "text"))]
        assert not any("待分类" in str(label) for label in labels)
    finally:
        dialog.deleteLater()


# ------------------------------------------------------------------ 搬到助手
def test_assistant_settings_drawer_has_all_permission_rows(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        for key in AGENT_ROWS:
            assert key in drawer.rows, f"助手设置缺 {key}"
    finally:
        drawer.deleteLater()


def test_assistant_persona_row_explains_the_empty_fallback(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert "assistant_persona" in drawer.rows
        hint = drawer.hint_for("assistant_persona")
        assert "留空" in hint and "内置简版" in hint
    finally:
        drawer.deleteLater()


def test_rows_carry_defaults_matching_the_config(tmp_path):
    """六项权限都是真实配置键（有出厂默认值可比）——SETTINGS-CHANGE-GATES 的准入要求。"""
    from pet.assistant.settings import PERMISSION_KEYS, AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        for key in PERMISSION_KEYS:
            assert key in cfg.data, f"{key} 没有出厂默认值"
        # assistant_persona 也是配置键（默认空 = 内置简版）
        assert "assistant_persona" in cfg.data
        assert cfg.get("assistant_persona") == ""
    finally:
        drawer.deleteLater()


def test_drawer_saves_values_into_the_config(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        drawer.rows["chat_agent_write_enabled"].setChecked(True)
        drawer.rows["chat_agent_write_root"].setText(str(tmp_path / "ws"))
        drawer.rows["chat_agent_tool_rounds"].setValue(3)
        drawer.persona_edit.setPlainText("  你是我的助理  ")
        assert drawer.save() is True
        assert cfg.get("chat_agent_write_enabled") is True
        assert cfg.get("chat_agent_write_root").endswith("ws")
        assert cfg.get("chat_agent_tool_rounds") == 3
        assert cfg.get("assistant_persona") == "你是我的助理"

        reloaded = Config(base=tmp_path)
        reloaded.reload()
        assert reloaded.get("assistant_persona") == "你是我的助理"
    finally:
        drawer.deleteLater()


def test_drawer_has_the_two_entry_buttons(tmp_path):
    """「可用配方与执行状态」「任务记录」两个入口跟着工具权限一起搬。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert drawer.rows["chat_agent_exec_status"] is not None
        assert drawer.rows["chat_agent_timeline"] is not None
    finally:
        drawer.deleteLater()


def test_drawer_copy_does_not_leak_markdown_emphasis(tmp_path):
    """QLabel 不渲染 Markdown：用户可见文案里不允许出现 ``**`` 这种源码记号。"""
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.task_log import TaskLogDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    task_log = TaskLogDrawer(_cfg(tmp_path))
    try:
        rows = drawer.findChildren(object)
        texts = [
            getattr(child, "text", lambda: "")()
            for child in rows
            if child.metaObject().className() in {"QLabel", "QPushButton", "QLineEdit"}
        ]
        texts.append(drawer.memory_note.text())
        texts.append(task_log.subtitle.text())
        offenders = [text for text in texts if "**" in text]
        assert not offenders, "用户可见文案里出现了 Markdown 强调记号：\n" + "\n".join(offenders)
    finally:
        drawer.deleteLater()
        task_log.deleteLater()


def test_drawer_does_not_duplicate_the_model_summary(tmp_path):
    """模型 · 工作区只在细头里出现一次：抽屉顶部不再重复一条同样的摘要（复审 P1）。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert not hasattr(drawer, "summary_label")
        assert not hasattr(drawer, "summary_text")
        labels = [child.text() for child in drawer.findChildren(object)
                  if child.metaObject().className() == "QLabel"]
        model = cfg.chat_settings().active_config.model
        assert not [text for text in labels if model and model in text], (
            "抽屉里不该再出现模型名")
    finally:
        drawer.deleteLater()


def test_drawer_groups_its_rows_into_four_white_cards(tmp_path):
    """抽屉按阅读顺序分组、**细线分区**，不是三张一样的卡片。

    视觉第二版改的是分区方式：行贴着同一条左基线，组头是一枚小字 + 一条发丝线；
    `settingsCard` 那种白底盒子在这一版里一个都不该有。
    """
    from pet.assistant.settings import GROUP_TITLES, AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert drawer.section_titles() == list(GROUP_TITLES)
        # 第三版的阅读顺序：能力 → 位置 → 人设 → 记忆（四张白卡）
        assert drawer.section_titles() == ["能力", "位置", "人设", "记忆"]
        assert len(drawer.sections) == 4
        for card in drawer.sections:
            # 每张卡是白底圆角卡（objectName 见 QSS），组标题是 12px 主蓝小字
            assert card.objectName() == "assistant-settings-card"
            assert card.title_label.objectName() == "assistant-card-title"
        # 六项权限键 + 两个只读入口都还在这三组里（一个都没丢）
        for key in AGENT_ROWS:
            assert key in drawer.rows, key
    finally:
        drawer.deleteLater()


def test_drawer_copy_is_short_and_names_the_defaults(tmp_path):
    """每行 1–2 句、写清默认值；不再有「全局设置 / 不随角色变化」的大字墙。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        labels = [child.text() for child in drawer.findChildren(object)
                  if child.metaObject().className() == "QLabel"
                  and callable(getattr(child, "text", None))]
        assert not [text for text in labels if "不随角色变化" in text], "重复的作用域大字墙要删掉"
        assert not [text for text in labels if "全局设置" in text]

        write_root = drawer.hint_for("chat_agent_write_root")
        assert "默认就是桌面" in write_root
        assert "可以换成别的文件夹" in write_root, "可自选这件事要写出来"
        assert "每次执行都会弹一次确认框" in drawer.hint_for("chat_agent_exec")

        for key in AGENT_ROWS:
            hint = drawer.hint_for(key)
            assert hint, f"{key} 缺少说明"
            assert len(hint) <= 130, f"{key} 的说明太长（{len(hint)} 字）：{hint}"
    finally:
        drawer.deleteLater()


# ------------------------------------------------------------------ 保存失败
# 终审 A 的第三个缺口：`Config.save()` 返回 False（或抛异常）时抽屉仍然 refresh +
# 发 `settings_saved`，面板据此刷新摘要——用户看到"像保存成功了"，磁盘上却什么都没写。
# 失败必须**不发成功信号**、并且**在 UI 上说出未保存的原因**。

def test_a_refused_save_does_not_report_success(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        cfg.save = lambda: False  # 落盘失败的确定注入面

        assert drawer.save() is False
        assert emitted == [], "保存失败不许发 settings_saved"
        assert not drawer.save_status.isHidden(), "UI 必须显示未保存"
        assert "未保存" in drawer.save_status.text()
        assert "磁盘" in drawer.save_status.text() or "权限" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


def test_a_save_that_raises_is_reported_without_a_success_signal(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))

    def _boom():
        raise OSError("磁盘已满")

    try:
        cfg.save = _boom  # 抛异常的确定注入面

        assert drawer.save() is False
        assert emitted == []
        assert not drawer.save_status.isHidden()
        assert "未保存" in drawer.save_status.text()
        assert "OSError" in drawer.save_status.text(), "原因要具体到异常类型，别只说失败"
    finally:
        drawer.deleteLater()


def test_a_failed_save_stays_visible_across_a_plain_refresh(tmp_path):
    """收起再打开（面板走的就是普通 refresh）不许把"未保存"抹掉。

    ``Config.set()`` 已经改过**内存** cfg、磁盘还是旧值：回读只是把控件对齐到那份
    草稿，所以"未保存"仍然成立。只有保存成功、或用户明确点「撤销改动」才清。
    """
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        cfg.save = lambda: False
        drawer.rows["chat_agent_write_enabled"].setChecked(True)
        assert drawer.save() is False
        assert not drawer.save_status.isHidden()

        drawer.refresh()          # 重开抽屉时面板做的正是这一件事
        assert not drawer.save_status.isHidden(), "普通 refresh 不许无条件清掉未保存提示"
        assert "未保存" in drawer.save_status.text()
        assert cfg.get("chat_agent_write_enabled") is True, "草稿还在内存里（磁盘没写）"
    finally:
        drawer.deleteLater()


def test_revert_clears_the_unsaved_note_from_the_disk_snapshot(tmp_path):
    """「撤销改动」= 放弃草稿并回读磁盘/配置快照：提示清掉，内存也不再留着草稿。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        cfg.save = lambda: False
        drawer.rows["chat_agent_write_enabled"].setChecked(False)
        assert drawer.save() is False
        assert not drawer.save_status.isHidden()

        drawer.revert_btn.click()
        assert drawer.save_status.isHidden(), "撤销之后提示必须消失"
        assert drawer.save_status.text() == ""
        assert cfg.get("chat_agent_write_enabled") is True, "撤销要退回磁盘/基线快照"
        assert drawer.rows["chat_agent_write_enabled"].isChecked() is True
    finally:
        drawer.deleteLater()


def test_a_successful_save_clears_the_unsaved_note(tmp_path):
    """消融方向：失败提示不能被钉住——下一次保存成功就要消失并重新发成功信号。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        cfg.save = lambda: False
        assert drawer.save() is False
        assert not drawer.save_status.isHidden()

        cfg.save = lambda: True
        assert drawer.save() is True
        assert emitted == [1]
        assert drawer.save_status.isHidden()
    finally:
        drawer.deleteLater()
