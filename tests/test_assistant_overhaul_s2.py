# -*- coding: utf-8 -*-
"""UI 专项 S2：对话偏好页按结果说明、先列不可用条件、公共文案逐消费者核对。

判据分五组：

1. 联网：开关先说效果再说依赖（「允许助手动手」），来源行按可用状态先列条件；
   `chat.web_search.enabled` 出厂仍为 False，开/关只写同一份 `chat.web_search` 段；
2. 关闭窗口后：两个选项文案与既有键/默认不变；旧执行方式下先说明「继续跑完」不生效；
3. 定时任务：与关窗不是同一条链，关闭窗口不等于退出应用；没有宿主时先说明条件；
4. 目标续作：先说自动续作结果，再说明单轮预算口径；旧执行方式下条件在前、开关锁住；
5. 人设：结果在前，留空默认不变；失焦/停手落盘，重开面板按磁盘读回；长说明在三档
   窗口宽度下不裁字。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import settings_copy  # noqa: E402
from pet.assistant.execution_page import ExecutionPage  # noqa: E402
from pet.assistant.harness_session import ENGINE_OFF, ENGINE_PIPE  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))


def _settle() -> None:
    for _ in range(4):
        app.processEvents()


def _config(root, *, engine=ENGINE_PIPE, web=False, tools=True, keep=False, goal=True):
    cfg = Config(base=root)
    cfg.set("assistant_harness_engine", engine)
    cfg.set("chat_agent_tools", tools)
    cfg.set("assistant_keep_running_on_close", keep)
    cfg.set("assistant_goal_autocontinue", goal)
    chat = dict(cfg.get("chat") or {})
    section = dict(chat.get("web_search") or {})
    section.update({"enabled": web, "engine": "baidu"})
    chat["web_search"] = section
    cfg.set("chat", chat)
    assert cfg.save() is True
    return cfg


def _page(cfg, **kwargs):
    page = ExecutionPage(cfg, **kwargs)
    page.resize(720, 680)
    page.show()
    _settle()
    return page


def _row(page, index):
    return page.groups[1].rows[index]


# ============================================================ 1. 联网与来源
def test_web_copy_leads_with_effect_then_dependency_and_source_condition_first(tmp_path):
    cfg = _config(tmp_path / "cfg", web=False, tools=True)
    page = _page(cfg)
    try:
        web_row, source_row = page.groups[0].rows
        desc = web_row.desc_label.text()
        assert desc == settings_copy.EXEC_WEB_DESC, desc
        assert desc.index("开启后") < desc.index("允许助手动手") < desc.index("默认关")
        assert source_row.desc_label.text().startswith(settings_copy.EXEC_SEARCH_SOURCE_DISABLED)
        assert settings_copy.EXEC_SEARCH_SOURCE_DISABLED in source_row.desc_label.text()
        assert not page.web_search._web_search_engine.isEnabled()
        assert page.web_search._web_search_enabled.isEnabled()

        # 依赖关掉：条件先列，效果说明在后；不改变控件仍可预配置的既有写入语义
        cfg.set("chat_agent_tools", False)
        page.refresh()
        _settle()
        unavailable = web_row.desc_label.text()
        assert unavailable.startswith(settings_copy.EXEC_WEB_UNAVAILABLE)
        assert settings_copy.EXEC_WEB_DESC in unavailable
        assert unavailable.index(settings_copy.EXEC_WEB_UNAVAILABLE) < unavailable.index(
            settings_copy.EXEC_WEB_DESC)
        assert page.web_search._web_search_enabled.isEnabled()
    finally:
        page.deleteLater()


def test_web_toggle_and_source_update_copy_without_touching_other_keys(tmp_path):
    cfg = _config(tmp_path / "cfg", web=False, tools=True)
    page = _page(cfg)
    try:
        web_row, source_row = page.groups[0].rows
        assert page.web_search._web_search_engine.currentData() == "baidu"
        page.web_search._web_search_enabled.click()
        _settle()
        assert page.web_search._web_search_engine.isEnabled()
        assert source_row.desc_label.text() == settings_copy.EXEC_SEARCH_SOURCE_DESC
        from pet.assistant.search_enable import web_search_config

        after = web_search_config(Config(base=tmp_path / "cfg"))
        assert after["enabled"] is True
        assert after["engine"] == "baidu", "开搜索不许改写引擎"
        page.web_search._web_search_enabled.click()
        _settle()
        assert source_row.desc_label.text().startswith(settings_copy.EXEC_SEARCH_SOURCE_DISABLED)
        assert not page.web_search._web_search_engine.isEnabled()
        assert web_search_config(Config(base=tmp_path / "cfg"))["enabled"] is False
        # 来源行仍按契约保留原值
        assert web_row.desc_label.text() == settings_copy.EXEC_WEB_DESC
    finally:
        page.deleteLater()


def test_functional_keys_and_defaults_are_unchanged(tmp_path):
    cfg = Config(base=tmp_path / "defaults")
    assert cfg.get("assistant_keep_running_on_close") is False
    assert cfg.get("assistant_goal_autocontinue") is True
    assert cfg.get("assistant_persona") == ""
    web = cfg.get("chat", {}).get("web_search", {})
    assert web.get("enabled") is False
    assert web.get("engine") == "baidu"
    page = _page(cfg)
    try:
        assert page.close_combo.count() == 2
        assert page.close_combo.currentData() is False
        assert page.goal_autocontinue_toggle.isChecked() is True
        assert page.web_search._web_search_enabled.isChecked() is False
        assert [page.web_search._web_search_engine.itemText(i)
                for i in range(page.web_search._web_search_engine.count())] == list(
            settings_copy.EXEC_SEARCH_SOURCE_ITEMS)
    finally:
        page.close()
        page.deleteLater()


def test_failed_web_write_restores_copy_and_control_state(tmp_path):
    cfg = _config(tmp_path / "cfg", web=False, tools=True)
    page = _page(cfg)
    try:
        cfg.save = lambda: False
        failures: list[str] = []
        page.web_search.save_failed.connect(failures.append)
        page.web_search._web_search_enabled.click()
        _settle()
        assert failures and "未生效" in failures[-1]
        assert page.web_search._web_search_enabled.isChecked() is False
        source_row = page.groups[0].rows[1]
        assert source_row.desc_label.text().startswith(settings_copy.EXEC_SEARCH_SOURCE_DISABLED)
        assert not page.web_search._web_search_engine.isEnabled()
        assert page.note.isVisible() and page.note.text() == failures[-1]
    finally:
        page.close()
        page.deleteLater()


# ============================================================ 2. 关闭窗口后的当前任务
def test_close_copy_keeps_contract_and_lists_legacy_condition_first(tmp_path):
    default_cfg = _config(tmp_path / "default", engine=ENGINE_PIPE, keep=False)
    assert default_cfg.get("assistant_keep_running_on_close") is False
    page = _page(default_cfg)
    try:
        close_row = _row(page, 0)
        assert close_row.desc_label.text() == settings_copy.EXEC_CLOSE_DESC
        assert [page.close_combo.itemText(i) for i in range(page.close_combo.count())] == list(
            settings_copy.EXEC_CLOSE_ITEMS)
        assert page.close_combo.currentData() is False
    finally:
        page.deleteLater()

    legacy_cfg = _config(tmp_path / "legacy", engine=ENGINE_OFF, keep=False)
    page = _page(legacy_cfg)
    try:
        close_row = _row(page, 0)
        desc = close_row.desc_label.text()
        assert desc.startswith(settings_copy.EXEC_CLOSE_LEGACY_UNAVAILABLE)
        assert settings_copy.EXEC_CLOSE_DESC in desc
        assert desc.index(settings_copy.EXEC_CLOSE_LEGACY_UNAVAILABLE) < desc.index(
            settings_copy.EXEC_CLOSE_DESC)
        # 功能键和默认不变：旧引擎下仍可切换并落盘，切回默认引擎后条件说明消失
        page.close_combo.setCurrentIndex(1)
        page.close_combo.activated.emit(1)
        _settle()
        assert Config(base=tmp_path / "legacy").get("assistant_keep_running_on_close") is True
        legacy_cfg.set("assistant_harness_engine", ENGINE_PIPE)
        page.refresh()
        _settle()
        assert close_row.desc_label.text() == settings_copy.EXEC_CLOSE_DESC
    finally:
        page.deleteLater()


# ============================================================ 3. 定时任务
def test_scheduler_copy_separates_the_chain_and_unavailable_entry_lists_condition(tmp_path):
    opened: list[int] = []
    cfg = _config(tmp_path / "cfg")
    page = _page(cfg, on_open_scheduler=lambda: opened.append(1))
    try:
        fact = _row(page, 1)
        desc = fact.desc_label.text()
        assert desc == settings_copy.EXEC_SCHEDULER_DESC
        assert desc.startswith("开关、增删与暂停都在「定时任务」面板里")
        assert "关闭窗口不等于退出应用" in desc
        assert "不受「关闭助手窗口后」这一项影响" in desc
        assert "上一行" not in desc
        button = page.findChild(type(fact.action), "assistantOpenScheduler")
        assert button is not None and button.isEnabled()
        button.click()
        assert opened == [1]
    finally:
        page.deleteLater()

    page = _page(_config(tmp_path / "no-host"))
    try:
        fact = _row(page, 1)
        button = page.findChild(type(fact.action), "assistantOpenScheduler")
        assert button is not None and not button.isEnabled()
        assert button.toolTip() == settings_copy.EXEC_SCHEDULER_UNAVAILABLE
        assert "这个窗口" in button.toolTip() or "接不上" in button.toolTip()
    finally:
        page.deleteLater()


# ============================================================ 4. 目标续作与预算影响
def test_goal_copy_leads_with_outcome_then_budget_and_locks_legacy_first(tmp_path):
    cfg = _config(tmp_path / "default", engine=ENGINE_PIPE, goal=True)
    page = _page(cfg)
    try:
        row = _row(page, 2)
        desc = row.desc_label.text()
        assert desc == settings_copy.EXEC_AUTO_GOAL_DESC
        assert desc.index("自动接着做") < desc.index("预算")
        assert all(word in desc for word in ("预算", "检查点", "资源预算"))
        assert page.goal_autocontinue_toggle.isEnabled()
        assert page.goal_autocontinue_toggle.isChecked() is True
        saved: list[int] = []
        resumed: list[int] = []
        page.saved.connect(lambda: saved.append(1))
        page.goal_autocontinue_resumed.connect(lambda: resumed.append(1))
        page.goal_autocontinue_toggle.click()
        _settle()
        assert Config(base=tmp_path / "default").get("assistant_goal_autocontinue") is False
        assert saved == [1] and resumed == []
        page.goal_autocontinue_toggle.click()
        _settle()
        assert Config(base=tmp_path / "default").get("assistant_goal_autocontinue") is True
        assert resumed == [1]
        assert row.desc_label.text() == settings_copy.EXEC_AUTO_GOAL_DESC
    finally:
        page.deleteLater()

    legacy_cfg = _config(tmp_path / "legacy", engine=ENGINE_OFF, goal=True)
    page = _page(legacy_cfg)
    try:
        row = _row(page, 2)
        desc = row.desc_label.text()
        assert desc.startswith(settings_copy.EXEC_AUTO_GOAL_UNSUPPORTED)
        assert desc.index(settings_copy.EXEC_AUTO_GOAL_UNSUPPORTED) < desc.index(
            settings_copy.EXEC_AUTO_GOAL_DESC)
        assert page.goal_autocontinue_toggle.isEnabled() is False
        assert page.goal_autocontinue_toggle.toolTip() == settings_copy.EXEC_AUTO_GOAL_UNSUPPORTED
        saved = []
        page.saved.connect(lambda: saved.append(1))
        page.goal_autocontinue_toggle.click()
        _settle()
        assert saved == []
        assert Config(base=tmp_path / "legacy").get("assistant_goal_autocontinue") is True
    finally:
        page.deleteLater()


# ============================================================ 5. 人设
def test_persona_copy_is_outcome_first_and_reads_back_after_commit_and_reopen(tmp_path):
    root = tmp_path / "cfg"
    cfg = _config(root)
    assert cfg.get("assistant_persona") == ""
    page = _page(cfg)
    try:
        row = page.groups[2].rows[0]
        desc = row.desc_label.text()
        assert desc == settings_copy.EXEC_PERSONA_DESC
        assert desc.index("只改它说话的方式") < desc.index("留空")
        assert "留空" in desc and "内置简版" in desc

        page.persona_edit.setPlainText("  说话简短一点  ")
        assert page.commit_persona() is True
        assert Config(base=root).get("assistant_persona") == "说话简短一点"
    finally:
        page.close()
        page.deleteLater()
        _settle()

    reopened = _page(Config(base=root))
    try:
        assert reopened.persona_edit.toPlainText() == "说话简短一点"
        # 正在编辑的那一份不因 refresh 被磁盘旧值覆盖
        reopened.activateWindow()
        reopened.persona_edit.setFocus()
        _settle()
        reopened.persona_edit.setPlainText("  正在写的新人设  ")
        reopened.refresh()
        assert reopened.persona_edit.toPlainText() == "  正在写的新人设  "
        # 失焦提交：立即落盘，不等 600ms 定时器
        reopened.close_combo.setFocus()
        _settle()
        assert Config(base=root).get("assistant_persona") == "正在写的新人设"
    finally:
        reopened.close()
        reopened.deleteLater()
        _settle()

    final = _page(Config(base=root))
    try:
        assert final.persona_edit.toPlainText() == "正在写的新人设"
    finally:
        final.close()
        final.deleteLater()
        _settle()


# ============================================================ 6. 文案登记与消费者
def test_new_copy_is_registered_and_the_shared_row_consumer_uses_the_same_constants(tmp_path):
    for name in (
        "EXEC_WEB_DESC", "EXEC_WEB_UNAVAILABLE",
        "EXEC_SEARCH_SOURCE_DESC", "EXEC_SEARCH_SOURCE_DISABLED",
        "EXEC_CLOSE_LEGACY_UNAVAILABLE",
        "EXEC_SCHEDULER_DESC", "EXEC_SCHEDULER_UNAVAILABLE",
        "EXEC_AUTO_GOAL_DESC", "EXEC_AUTO_GOAL_UNSUPPORTED",
        "EXEC_PERSONA_DESC",
    ):
        value = getattr(settings_copy, name)
        assert value and value in settings_copy.ALL_COPY, name
        for word in ("按次", "计费", "需 API Key"):
            assert word not in value, f"{name} 出现禁用词 {word}"
    from pet.assistant.settings_sections import WebSearchSettings

    cfg = _config(tmp_path / "consumer")
    consumer = WebSearchSettings(cfg)
    try:
        rows = consumer.rows()
        assert rows[0].desc_label.text() == settings_copy.EXEC_WEB_DESC
        assert rows[1].desc_label.text() == settings_copy.EXEC_SEARCH_SOURCE_DESC
    finally:
        consumer.deleteLater()


# ============================================================ 7. 三档宽度长说明不裁字
def test_long_copy_does_not_clip_at_three_sizes(tmp_path):
    from PySide6.QtWidgets import QScrollArea

    for width, height in SIZES:
        cfg = _config(tmp_path / f"{width}x{height}", engine=ENGINE_OFF,
                      web=True, tools=False)
        page = ExecutionPage(cfg)
        holder = QScrollArea()
        holder.setWidgetResizable(True)
        holder.resize(min(720, width - 176), height - 150)
        holder.setWidget(page)
        holder.show()
        _settle()
        try:
            rows = [row for group in page.groups for row in group.rows]
            assert len(rows) == 6
            for row in rows:
                if not row.isVisible():
                    continue
                label = row.desc_label
                assert label.wordWrap() is True
                needed = label.heightForWidth(label.width())
                assert label.height() >= needed - 1, (
                    width, row.title_text, label.height(), needed,
                    label.text())
                # 同行并排的控件/动作不压到说明文字；整宽控件在文字下面
                copy_rect = label.rect().translated(label.mapTo(row, QPoint(0, 0)))
                for control in (row.control, row.action):
                    if control is None or control.isHidden():
                        continue
                    rect = control.rect().translated(control.mapTo(row, QPoint(0, 0)))
                    overlap = rect.intersected(copy_rect)
                    assert overlap.isEmpty() or overlap.height() <= 1, (
                        width, row.title_text, copy_rect.getRect(), rect.getRect())
            # 切换状态后（来源行文案变化）同样不裁字
            page.web_search._web_search_enabled.click()
            _settle()
            source_row = page.groups[0].rows[1]
            label = source_row.desc_label
            assert label.height() >= label.heightForWidth(label.width()) - 1
        finally:
            holder.close()
            holder.deleteLater()
            _settle()


# ============================================================ 8. 忙时关窗按所选停止
def test_busy_close_default_asks_before_stopping_and_copy_matches(tmp_path):
    from pet.assistant import close_confirm
    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_panel import _FakeService, _pump_deferred, _send

    cfg = _config(tmp_path / "busy", engine=ENGINE_OFF, keep=False)
    service = _FakeService()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.resize(940, 680)
        panel.show()
        _settle()
        _send(panel, service, "长任务")
        assert panel.has_live_work()
        panel.close()
        _settle()
        assert panel.isVisible(), "忙时关窗先问，不直接收口"
        strip = panel.close_confirm
        assert strip.isVisible()
        assert strip.text_label.text() == close_confirm.TEXT
        assert "停" in strip.confirm_button.text()
        strip.cancel_button.click()
        _settle()
        assert panel.isVisible() and panel.has_live_work()
        assert service.stopped_calls == 0
    finally:
        panel.deleteLater()
        _pump_deferred()
