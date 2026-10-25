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


# ------------------------------------------------------------------ P1-3 未保存草稿
# 复审 P1-3：收起/切页之后重开抽屉，面板会再走一次 `refresh()`——它按配置重填控件，
# 于是"改人设 → 收起 → 重开"的草稿当场蒸发，**没有任何提示**（普通行是点「保存」才
# 提交的，用户没点过，磁盘上什么都没写，界面却回到了旧值）。
# 契约：草稿归控件；只有「保存」成功或「撤销改动」才回读配置覆盖控件。

PERSONA_DRAFT = "你是我的助理，说话短一点"


def test_p1_3_a_plain_edit_is_unsaved_and_says_so(tmp_path):
    """改一行 = 有未保存的改动：状态行要一直说得出来（不只在保存失败时）。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert drawer.is_dirty() is False, "刚打开的抽屉没有未保存的改动"
        assert drawer.save_status.isHidden()

        drawer.persona_edit.setPlainText(PERSONA_DRAFT)
        assert drawer.is_dirty() is True
        assert not drawer.save_status.isHidden(), "有草稿就要看得见"
        assert "未保存" in drawer.save_status.text()

        # 改回原样 = 没有改动（不拿"碰过控件"当脏）
        drawer.persona_edit.setPlainText("")
        assert drawer.is_dirty() is False
        assert drawer.save_status.isHidden()
    finally:
        drawer.deleteLater()


def test_p1_3_the_draft_survives_reopening_the_drawer(tmp_path):
    """`activate()`（面板打开抽屉走这里）不重填控件：草稿是用户的，抽屉无权替他撤销。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        drawer.persona_edit.setPlainText(PERSONA_DRAFT)
        drawer.rows["chat_agent_write_root"].setText(str(tmp_path / "ws"))
        drawer.rows["chat_agent_tool_rounds"].setValue(3)

        drawer.activate()          # 收起 → 重开（面板在打开时调这一条）

        assert drawer.persona_edit.toPlainText() == PERSONA_DRAFT, "重开把草稿吞了"
        assert drawer.rows["chat_agent_write_root"].text().endswith("ws")
        assert drawer.rows["chat_agent_tool_rounds"].value() == 3
        assert "未保存" in drawer.save_status.text()
        assert cfg.get("assistant_persona") == "", "草稿不许悄悄写进配置"
    finally:
        drawer.deleteLater()


def test_p1_3_only_saving_or_reverting_reads_the_config_back(tmp_path):
    """回读配置只有两个合法入口：保存成功、或用户点「撤销改动」。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        drawer.persona_edit.setPlainText(PERSONA_DRAFT)
        assert drawer.save() is True
        assert drawer.is_dirty() is False, "保存成功之后不再是草稿"
        assert drawer.save_status.isHidden()
        assert cfg.get("assistant_persona") == PERSONA_DRAFT

        drawer.persona_edit.setPlainText("第二版草稿")
        assert drawer.is_dirty() is True
        drawer.revert_btn.click()
        assert drawer.persona_edit.toPlainText() == PERSONA_DRAFT, "撤销要回读配置/快照"
        assert drawer.is_dirty() is False
        assert drawer.save_status.isHidden()
    finally:
        drawer.deleteLater()


def test_p1_3_a_failed_save_keeps_both_the_draft_and_the_reason(tmp_path):
    """写盘失败：控件保留草稿，状态行说原因是"没存成"，而不是"改回原样"。"""
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        cfg.save = lambda: False
        drawer.persona_edit.setPlainText(PERSONA_DRAFT)
        assert drawer.save() is False

        drawer.activate()
        assert drawer.persona_edit.toPlainText() == PERSONA_DRAFT
        assert drawer.is_dirty() is True
        assert "未保存" in drawer.save_status.text()
        assert "磁盘" in drawer.save_status.text() or "权限" in drawer.save_status.text()
    finally:
        drawer.deleteLater()


def test_p1_3_a_closed_panel_hands_the_draft_to_the_next_one(tmp_path):
    """关窗口也不许静默丢：草稿交给下一次打开的抽屉（本次运行内保留）。

    面板关闭时抽屉随窗口一起销毁，控件里的草稿留不住——所以关闭前先把"还没保存的
    控件值"交出去；下一次打开的抽屉把它填回控件并继续显示「未保存」。
    """
    from pet.assistant.settings import AssistantSettingsDrawer, clear_draft

    cfg = _cfg(tmp_path)
    try:
        first = AssistantSettingsDrawer(cfg)
        try:
            first.persona_edit.setPlainText(PERSONA_DRAFT)
            first.stash_pending()
        finally:
            first.deleteLater()

        second = AssistantSettingsDrawer(_cfg(tmp_path))
        try:
            assert second.persona_edit.toPlainText() == PERSONA_DRAFT, "关窗把草稿静默丢了"
            assert second.is_dirty() is True
            assert not second.save_status.isHidden()
            assert "未保存" in second.save_status.text()
            second.stash_pending()          # 用户又把它关了一次
        finally:
            second.deleteLater()

        # 保存成功（或撤销改动）之后，暂存也要跟着作废：下一次打开的抽屉不该复活它
        third = AssistantSettingsDrawer(_cfg(tmp_path))
        try:
            assert third.persona_edit.toPlainText() == PERSONA_DRAFT
            assert third.save() is True
        finally:
            third.deleteLater()

        fourth = AssistantSettingsDrawer(_cfg(tmp_path))
        try:
            assert fourth.persona_edit.toPlainText() == PERSONA_DRAFT  # 已经落盘
            assert fourth.is_dirty() is False, "保存成功之后暂存还在（会复活成草稿）"
            assert fourth.save_status.isHidden()
        finally:
            fourth.deleteLater()
    finally:
        clear_draft(_cfg(tmp_path))


def test_p1_3_a_restored_draft_does_not_resurrect_fields_the_user_never_touched(tmp_path):
    """复审 P1-3 第二轮（astra）：草稿是**字段级**的，不是整份表单。

    场景：用户只改人设 → 收起/关窗；另一个入口把「允许执行命令」关掉、顺手换了写入目录
    并落盘；重开恢复草稿 → 旧表单把 `chat_agent_exec=True` 一起带回来 → 用户保存人设，
    顺手把执行能力又打开了。契约：草稿只覆盖用户改过的字段，保存也只提交这些字段。
    """
    from pet.assistant.settings import AssistantSettingsDrawer, clear_draft

    cfg = _cfg(tmp_path)
    try:
        first = AssistantSettingsDrawer(cfg)
        try:
            assert first.rows["chat_agent_exec"].isChecked() is True, "用例前提：出厂是开着的"
            first.persona_edit.setPlainText(PERSONA_DRAFT)      # 用户只改了人设
            first.stash_pending()
        finally:
            first.deleteLater()

        external_root = str(tmp_path / "external-ws")
        other = Config(base=tmp_path)                            # 另一个入口
        other.set("chat_agent_exec", False)
        other.set("chat_agent_write_root", external_root)
        assert other.save() is True

        second = AssistantSettingsDrawer(Config(base=tmp_path))
        try:
            assert second.persona_edit.toPlainText() == PERSONA_DRAFT, "关窗把草稿静默丢了"
            assert second.rows["chat_agent_exec"].isChecked() is False, (
                "恢复草稿把外部关掉的「允许执行命令」又带回来了（整份表单覆盖）")
            assert second.rows["chat_agent_write_root"].text() == external_root, (
                "没改过的行要跟随当前配置，而不是旧表单里的旧值")
            assert second.is_dirty() is True
            assert second.save() is True
        finally:
            second.deleteLater()

        on_disk = Config(base=tmp_path)
        assert on_disk.get("assistant_persona") == PERSONA_DRAFT, "人设没有写进去"
        assert on_disk.get("chat_agent_exec") is False, (
            "保存把用户没碰过的行一起写盘，顶掉了外部刚写的值")
        assert on_disk.get("chat_agent_write_root") == external_root
    finally:
        clear_draft(_cfg(tmp_path))


def test_p1_3_saving_a_draft_does_not_write_back_rows_the_user_never_touched(tmp_path):
    """只提交用户改过的字段：没碰过的行不许按抽屉里的旧值回写。

    抽屉有草稿时不重填控件（`activate()` 只对齐授权行），所以配置被别人更新之后
    （`cfg.reload()` 就是面板那条发布路径），控件里躺着的仍是旧值。整份提交会把它们当成
    用户的改动写盘——用户只改了人设，却把别人刚关掉的执行开关又打开了。
    """
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        drawer.persona_edit.setPlainText(PERSONA_DRAFT)      # 用户只改了人设，没点保存
        assert drawer.is_dirty() is True

        other = Config(base=tmp_path)                        # 外部入口关掉执行并落盘
        other.set("chat_agent_exec", False)
        assert other.save() is True
        cfg.reload()                                          # 本进程收到一次发布
        assert cfg.get("chat_agent_exec") is False
        assert drawer.rows["chat_agent_exec"].isChecked() is True, (
            "用例前提：有草稿时抽屉不重填控件，这一行仍是旧值")

        assert drawer.save() is True

        on_disk = Config(base=tmp_path)
        assert on_disk.get("assistant_persona") == PERSONA_DRAFT
        assert on_disk.get("chat_agent_exec") is False, (
            "保存把用户没碰过的行按旧值写回去了（别人刚关掉的执行开关又被打开）")
    finally:
        drawer.deleteLater()


def test_p1_3_a_draft_carries_every_field_the_user_really_changed(tmp_path):
    """消融方向：字段级不是"只存人设"——用户同时改了开关，两项都要按用户值保存。"""
    from pet.assistant.settings import AssistantSettingsDrawer, clear_draft

    cfg = _cfg(tmp_path)
    try:
        first = AssistantSettingsDrawer(cfg)
        try:
            first.persona_edit.setPlainText(PERSONA_DRAFT)
            first.rows["chat_agent_exec"].setChecked(False)      # 用户也关了执行
            assert first.is_dirty() is True
            first.stash_pending()
        finally:
            first.deleteLater()

        second = AssistantSettingsDrawer(Config(base=tmp_path))
        try:
            assert second.persona_edit.toPlainText() == PERSONA_DRAFT
            assert second.rows["chat_agent_exec"].isChecked() is False
            assert second.is_dirty() is True
            assert second.save() is True
        finally:
            second.deleteLater()

        on_disk = Config(base=tmp_path)
        assert on_disk.get("assistant_persona") == PERSONA_DRAFT
        assert on_disk.get("chat_agent_exec") is False
    finally:
        clear_draft(_cfg(tmp_path))


def test_p1_3_the_draft_set_matches_the_batch_save_set(tmp_path):
    """草稿集合的机器对账：新增一行却忘了纳入 Dirty 追踪 = 又一次无声丢草稿。"""
    from pet.assistant.settings import (
        FORM_KEYS,
        PERMISSION_KEYS,
        TRUST_ROW_KEY,
        AssistantSettingsDrawer,
    )

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        assert set(drawer._form_values()) == set(FORM_KEYS), (
            "`_form_values()` 与 FORM_KEYS 对不上（Dirty 判定会漏掉或多出一行）")
        assert set(FORM_KEYS) | {TRUST_ROW_KEY} == set(PERMISSION_KEYS) | {"assistant_persona"}
        assert TRUST_ROW_KEY not in FORM_KEYS, "授权档位即时写盘，不该被当成草稿"
    finally:
        drawer.deleteLater()


# --------------------------------------------------------------- B6 抽屉视觉
def test_b6_group_titles_are_ink_thirteen_semibold(tmp_path):
    """§3 设置抽屉：组标题去蓝（`INK` 13/600），不再是主蓝小字。"""
    from pet.assistant import theme
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        for card in drawer.sections:
            font = card.title_label.font()
            assert font.pixelSize() == 13, font.pixelSize()
            assert font.weight() == font.Weight.DemiBold
            assert not card.graphicsEffect(), "卡片不许挂阴影（层级只靠描边与底色）"
    finally:
        drawer.deleteLater()


def test_b6_more_is_a_chevron_button_at_the_right_end_of_the_row(tmp_path):
    """「了解更多」改成行右端的 `⌄` 图标按钮（objectName 保留，细节仍在展开区）。"""
    from PySide6.QtWidgets import QPushButton

    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        toggle, label = drawer.detail_toggle_for("chat_agent_exec")
        assert isinstance(toggle, QPushButton)
        assert toggle.objectName() == "settingMore"
        assert toggle.text() == "⌄", "行内不再是一段蓝字链接"
        assert toggle.toolTip() == "了解更多"
        assert toggle.accessibleName(), "图标按钮必须带可访问名"
        assert toggle.maximumWidth() <= 24, "图标按钮只占一枚图标的位置"
        # 它在行的**最右端**（不再紧跟标题）：右缘离行右缘不超过一个内边距
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QWidget as _QWidget

        row = drawer.findChild(_QWidget, "settingRow_chat_agent_exec")
        assert row is not None
        drawer.resize(380, 640)
        drawer.show()
        app.processEvents()
        control = drawer.rows["chat_agent_exec"]
        toggle_right = toggle.mapTo(row, QPoint(0, 0)).x() + toggle.width()
        control_left = control.mapTo(row, QPoint(0, 0)).x()
        assert toggle_right <= control_left + 1, "图标按钮在文字列右端、控件左边"
        # 文字列与控件列之间本来就有 16px 的呼吸，图标不该把这段吃掉
        assert control_left - toggle_right <= 20, (toggle_right, control_left)
        # 行里不再有「了解更多」这四个字（它只剩提示词与可访问名）
        visible = [child.text() for child in row.findChildren(object)
                   if callable(getattr(child, "text", None))]
        assert "了解更多" not in visible, visible
        # 展开态：图标换向，细节还在（文案没丢）
        toggle.click()
        app.processEvents()
        assert toggle.text() == "⌃"
        assert toggle.toolTip() == "收起"
        assert not label.isHidden()
        assert "每次执行都会弹一次确认框" in label.text()
    finally:
        drawer.deleteLater()


def test_b6_setting_rows_are_fifty_two_tall_and_split_by_a_hairline(tmp_path):
    """§3：行最小高 52；组内行之间一条 1px `BORDER_SOFT`，左右各内缩 14。"""
    from PySide6.QtWidgets import QFrame, QWidget

    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        for card in drawer.sections:
            rows = [child for child in card.findChildren(QWidget)
                    if child.objectName().startswith("settingRow_")]
            assert rows, card.title()
            for row in rows:
                assert row.minimumHeight() == 52, (row.objectName(), row.minimumHeight())
            separators = [child for child in card.findChildren(QFrame)
                          if child.objectName() == "assistant-setting-sep"]
            assert len(separators) == max(0, len(rows) - 1), card.title()
            for separator in separators:
                assert separator.height() <= 1
                margins = separator.parentWidget().layout().contentsMargins()
                assert margins.left() >= 14 and margins.right() >= 14
    finally:
        drawer.deleteLater()


def test_b6_the_footer_puts_the_unsaved_note_above_the_buttons(tmp_path):
    """§3：页脚粘底——未保存提示在上、按钮行在下、两者间距 10。"""
    from PySide6.QtWidgets import QVBoxLayout

    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        bar = drawer.actions_bar
        assert bar is not None
        layout = bar.layout()
        assert isinstance(layout, QVBoxLayout)
        assert layout.spacing() == 10
        order = [layout.itemAt(index).widget() for index in range(layout.count())]
        assert order[0] is drawer.save_status, "未保存提示在最上面"
        assert order[-1] is None or order[-1] is not drawer.save_status
        assert drawer.save_status.isHidden(), "没有未保存内容时这一行不占位"
    finally:
        drawer.deleteLater()
