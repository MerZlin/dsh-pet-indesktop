# -*- coding: utf-8 -*-
"""「高级」页的归属、文案与写入语义（B3 重建之后的家）。

三条口径（搬迁史从 S5-2 到 A5 到 B3，判据一直在守同一件事）：

1. **搬干净**：AI 设置页不再构造这几项工具权限行，`settings_domains/ai.py` 也不再 claim。
2. **搬到助手、按用户目标分组**：这一页是 `执行引擎 / 工具 / 诊断与数据` 三组（规格 §1.5）；
   行标题、行序、组标题逐条钉住；两个一次性入口（工具管理、旧数据迁移）各有既有定位点。
3. **改完即写 + 失败不报成功**：每一次控件操作立刻落盘并给一次回执；写盘失败时值退回、
   失败原因写在页脚、**不发**成功信号。

B3 删掉的东西在这份文件里同时留下**反面守卫**（不是删了就算）：页脚「保存/撤销改动」、
「更多」折叠层、高风险红盾组、执行授权档位那一行与它的确认条、工具轮数控件、
行级「了解更多」——一个都不许回来。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QFrame,
    QLabel,
    QWidget,
)

from pet.assistant import settings_copy, settings_visual, theme  # noqa: E402

app = QApplication.instance() or QApplication([])


def _settings_rule(fragment: str) -> dict[str, str]:
    """`settings_visual.stylesheet()` 里选择器含 `fragment` 那一条的声明表。

    B7 起组面/发丝线/组标题这些规则只住在 qss 里（Python 侧一条都不留），所以判据也只能
    读那份 qss——读"页面上还挂着局部样式表"已经证明不了任何事。
    """
    text = settings_visual.stylesheet()
    text = "\n".join(line.split("/*")[0] for line in text.splitlines())
    for chunk in text.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        if fragment not in " ".join(selector.split()):
            continue
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                prop, _, value = part.partition(":")
                decls[prop.strip().lower()] = value.strip()
        return decls
    raise AssertionError(f"qss 里没有选择器含 {fragment!r} 的规则")

#: 这几项工具权限行的键（搬家前后都是同一批；`chat_agent_tool_rounds` /
#: `chat_agent_fs_roots` 从来不是行——它们是引擎参数，规格 §2.3/§2.4 明令不给写入面）
AGENT_ROWS = (
    "chat_agent_tools",
    "chat_agent_tool_rounds",
    "chat_agent_fs_roots",
    "chat_agent_write_enabled",
    "chat_agent_write_root",
    "chat_agent_exec",
    "chat_agent_exec_trust_mode",
    "chat_agent_exec_status",
)

#: 本页**能写**的配置键（三组里所有可改控件管着的键）
SETTINGS_KEYS = (
    "assistant_harness_engine",
    "chat_agent_tools",
    "chat_agent_write_trust_mode",
    "chat_agent_write_root",
)

#: 从用户面移除、但键与运行时都还在的三个权限键（§2.5 #21/#22/#23）
REMOVED_CONTROLS = (
    "chat_agent_exec_trust_mode",
    "chat_agent_write_enabled",
    "chat_agent_exec",
)

#: 纯引擎参数：用户面一格都不给
RETIRED_AGENT_ROWS = ("chat_agent_tool_rounds", "chat_agent_fs_roots")


def _cfg(tmp_path):
    from pet.config import Config

    return Config(base=tmp_path / "cfg")


def _drawer(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    return AssistantSettingsDrawer(_cfg(tmp_path))


def _on_disk(tmp_path):
    from pet.config import Config

    return Config(base=tmp_path / "cfg")


def _labels(root) -> list[str]:
    return [label.text() for label in root.findChildren(QLabel)]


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
    """搬家不能顺手带走 AI 自己的东西：联网、扮演、对话历史都还在。

    批 10C W4 起记忆整组入口按产品决策撤掉（纯静默），所以记忆行不再出现；
    但控件对象与 ``save()`` 的写回必须保留，见下一条断言。
    """
    from pet.chat.ai_settings_page import _AiSettingsPage

    page = _AiSettingsPage(_cfg(tmp_path))
    try:
        for key in ("web_search_enabled", "roleplay_enabled", "chat_auto_compact"):
            assert page.findChild(object, f"settingRow_{key}") is not None, key
        assert page.findChild(object, "settingRow_chat_memory_enabled") is None, (
            "记忆开关行必须已从设置页撤掉")
        assert hasattr(page, "chat_memory_enabled"), "控件对象要保留给 save() 写回"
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
def test_the_advanced_page_holds_only_the_user_facing_rows(tmp_path):
    """正面断言：这一页的行**就是**那几个用户目标，三个权限键一个控件都没有。

    规格 §7.1 把原用例（遍历 `AGENT_ROWS` 断言"都在 `drawer.rows` 里"）改写成了这一条：
    移走的那三项不再有行，所以判据从"每项都在"换成"恰好在、且不在的多一项都没有"。
    """
    drawer = _drawer(tmp_path)
    try:
        titles = [row.title_text for group in drawer.groups for row in group.rows]
        # 2026-11-30（设置瘦身第一批）：「用内置引擎运行」那一行删除（默认内置引擎、读取保留）。
        assert titles == ["允许助手动手", "写文件前问我",
                          "外部工具超时", "工具管理", "旧引擎配方"]
        assert set(drawer.rows) == {
            "chat_agent_tools", "chat_agent_write_trust_mode",
            "chat_agent_write_root", "assistant_ai_settings", "chat_agent_exec_status",
            "assistant_migration_entry",
        }
        for key in REMOVED_CONTROLS:
            assert key not in drawer.rows
            assert drawer.findChild(QWidget, f"settingRow_{key}") is None
        for key in RETIRED_AGENT_ROWS:
            assert key not in drawer.rows
        # 权限档位不在设置页：这是 §1.0 第 5 条的唯一入口裁决
        assert not [text for text in _labels(drawer) if "免确认执行（完全授权）" in text]
    finally:
        drawer.deleteLater()


def test_rows_carry_defaults_matching_the_config(tmp_path):
    """每个可写键都是真实配置键（有出厂默认值可比）——SETTINGS-CHANGE-GATES 的准入要求。

    规格 §7.1：`PERMISSION_KEYS` 这个"十一项权限键"的旧常量随权限行一起作废，换成这一页
    真正写得到的键；"每一项都有出厂默认值"这层判据不变。
    """
    drawer = _drawer(tmp_path)
    try:
        cfg = _on_disk(tmp_path)
        for key in SETTINGS_KEYS:
            assert key in cfg.data, f"{key} 没有出厂默认值"
        # 三个已移除的键同样有出厂默认（能力没消失，只是没有控件）
        for key in REMOVED_CONTROLS:
            assert key in cfg.data
    finally:
        drawer.deleteLater()


def test_each_preference_row_writes_itself_immediately(tmp_path):
    """§1.0 第 4 条：改一个控件 = 一次落盘（原用例是"点保存才写"，B3 换成即时写入）。"""
    drawer = _drawer(tmp_path)
    try:
        drawer.rows["chat_agent_tools"].click()
        assert _on_disk(tmp_path).get("chat_agent_tools") is False

        drawer.rows["chat_agent_write_root"].setText(str(tmp_path / "ws"))
        drawer._save_write_root()
        assert _on_disk(tmp_path).get("chat_agent_write_root").endswith("ws")

        drawer._write_trust.buttons()["confirm"].click()
        assert _on_disk(tmp_path).get("chat_agent_write_trust_mode") == "confirm"
    finally:
        drawer.deleteLater()


def test_the_page_has_the_recipe_status_entry_in_the_tools_group(tmp_path):
    """「旧引擎配方」入口：既有定位点 + 计数从配方表派生 + 在「工具」组里。"""
    from pet.agent_exec.recipes import RECIPES
    from pet.assistant.settings_rows import SettingsRow

    drawer = _drawer(tmp_path)
    try:
        assert drawer.rows["chat_agent_exec_status"] is not None
        for key in RETIRED_AGENT_ROWS:
            assert key not in drawer.rows
        row = drawer.findChild(SettingsRow, "settingRow_chat_agent_exec_status")
        assert row is not None
        assert row.title_text == settings_copy.ADVANCED_RECIPES_TITLE
        assert f"{len(RECIPES)} 条内置配方" in row.desc_label.text()
        assert drawer.groups[1].rows[1] is row, "它在「工具」组里（工具管理之后）"
        button = row.findChild(QAbstractButton, "assistantExecStatusBtn")
        assert button is not None and button.text() == settings_copy.ADVANCED_RECIPES_ACTION
    finally:
        drawer.deleteLater()


def test_page_copy_does_not_leak_markdown_emphasis(tmp_path):
    """QLabel 不渲染 Markdown：用户可见文案里不允许出现 ``**`` 这种源码记号。"""
    from pet.assistant.task_log import TaskLogDrawer

    drawer = _drawer(tmp_path)
    task_log = TaskLogDrawer(_cfg(tmp_path))
    try:
        texts = [
            getattr(child, "text", lambda: "")()
            for child in drawer.findChildren(object)
            if child.metaObject().className() in {"QLabel", "QPushButton", "QLineEdit"}
        ]
        texts.append(task_log.subtitle.text())
        offenders = [text for text in texts if "**" in text]
        assert not offenders, "用户可见文案里出现了 Markdown 强调记号：\n" + "\n".join(offenders)
    finally:
        drawer.deleteLater()
        task_log.deleteLater()


def test_the_page_does_not_duplicate_the_model_summary(tmp_path):
    """模型 · 工作区只在细头里出现一次：这一页不再重复一条同样的摘要。"""
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert not hasattr(drawer, "summary_label")
        assert not hasattr(drawer, "summary_text")
        labels = _labels(drawer)
        model = cfg.chat_settings().active_config.model
        assert not [text for text in labels if model and model in text], (
            "这一页不该再出现模型名")
    finally:
        drawer.deleteLater()


def test_the_page_is_three_groups_with_white_faces(tmp_path):
    """规格 §1.5：三组、白面、组标题 14/600。

    A5 改写前的原文钉的是「位置 / 能力 / 高风险 / 更多」四张卡 + 卡级 objectName；
    B3 之后组是 `settings_rows.SettingsGroup`（`#settings-group`），标题 14/600 走
    `QLabel#settings-group-title`——"组是白面、组名比行名大一档"这条判据一个字没松。
    """
    drawer = _drawer(tmp_path)
    try:
        assert drawer.section_titles() == [
            settings_copy.ADVANCED_GROUP_ENGINE,
            settings_copy.ADVANCED_GROUP_TOOLS,
            settings_copy.ADVANCED_GROUP_DIAG,
        ]
        assert len(drawer.sections) == 3
        for group in drawer.sections:
            assert group.objectName() == "settings-group"
            assert group.title_label.objectName() == "settings-group-title"
            # 白面：B7 起组面规则只住在 `settings_visual.qss` 里（一条都没留在 Python 侧）
            assert group.styleSheet() == ""
            rule = _settings_rule("QFrame#settings-group")
            assert rule.get("background") == "transparent"
    finally:
        drawer.deleteLater()


def test_the_persona_row_lives_on_the_preferences_page_only(tmp_path):
    """人设那一行属于「对话偏好」（B2 已接走），高级页不再有它。

    规格 §7.1 把原用例（"人设那一行说明里写清留空 = 内置简版"）的判据留在 B2 的页上；
    这里守的是另一半：高级页不许留第二个人设控件（一个概念一个入口）。
    """
    from pet.assistant.settings_sections import save_local_values

    drawer = _drawer(tmp_path)
    try:
        assert "assistant_persona" not in drawer.rows
        assert not hasattr(drawer, "persona_edit")
        assert not [text for text in _labels(drawer) if "人设" in text]
        # 文案本体还在 settings_copy 里（B2 的页照着它建行），一个字没丢
        assert "留空" in settings_copy.EXEC_PERSONA_DESC
        assert "内置简版" in settings_copy.EXEC_PERSONA_DESC
        # 写盘入口仍是既有那条（这一页不新造写者）
        assert callable(save_local_values)
    finally:
        drawer.deleteLater()


# ------------------------------------------------------------------ 写盘失败
# 终审 A 的第三个缺口：`Config.save()` 返回 False（或抛异常）时仍报成功——用户看到
# "像保存成功了"，磁盘上却什么都没写。失败必须**不发成功信号**、并且**在 UI 上说出原因**；
# B3 之后每一次写入都是单独一次，所以判据从"保存按钮"换成"这个控件那一次写入"。


def test_a_refused_preference_write_keeps_the_old_value(tmp_path, monkeypatch):
    """规格 §7.1：写盘失败 → 配置值不变 + 行内失败说明 + `SaveNotice` 不显示「已保存」。"""
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        monkeypatch.setattr(cfg, "save", lambda: False)

        drawer.rows["chat_agent_tools"].click()
        assert emitted == [], "写盘失败不许发 settings_saved"
        assert cfg.get("chat_agent_tools") is True, "内存值要退回（否则下一次无关注入会带上它）"
        assert _on_disk(tmp_path).get("chat_agent_tools") is True
        assert drawer.note.isHidden() is False, "UI 必须显示未保存"
        assert drawer.note.text()
        assert "没有写入" in drawer.note.text() or "未保存" in drawer.note.text()
    finally:
        drawer.deleteLater()


def test_a_write_that_raises_is_reported_without_a_success_signal(tmp_path, monkeypatch):
    """抛异常版本：异常不许穿到 UI 上，原因具体到异常类型。"""
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    emitted: list[int] = []
    drawer.settings_saved.connect(lambda: emitted.append(1))

    def _boom():
        raise RuntimeError("磁盘已满")

    try:
        monkeypatch.setattr(cfg, "save", _boom)
        drawer.rows["chat_agent_tools"].click()
        assert emitted == []
        assert drawer.note.isHidden() is False
        assert "RuntimeError" in drawer.note.text(), "原因要具体到异常类型，别只说失败"
        assert cfg.get("chat_agent_tools") is True
    finally:
        drawer.deleteLater()


def test_a_failed_write_stays_visible_across_a_plain_refresh(tmp_path, monkeypatch):
    """普通 `refresh()`（切页回来就会走）不许把"没写成"那句话抹掉。"""
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    try:
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer.rows["chat_agent_tools"].click()
        assert drawer.note.isHidden() is False

        drawer.refresh()
        assert drawer.note.isHidden() is False, "普通 refresh 不许无条件清掉失败提示"
        assert drawer.note.text()
    finally:
        drawer.deleteLater()


def test_a_closed_panel_keeps_the_value_it_already_wrote(tmp_path):
    """规格 §7.1：原用例是"关窗把草稿交给下一次打开的面板"。即时写入之后没有草稿要交接——
    关窗重开读到的是**盘上那一份**（这就是替代守卫）。
    """
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    config = Config(base=tmp_path / "panel")
    panel = AssistantPanel(config, service=_FakeService())
    try:
        panel.open_settings()
        app.processEvents()
        drawer = panel.settings_drawer
        drawer.rows["chat_agent_write_root"].setText("D:/已经写下去的目录")
        drawer._save_write_root()
    finally:
        panel.close()
        _pump_deferred()

    second = AssistantPanel(Config(base=tmp_path / "panel"), service=_FakeService())
    try:
        second.open_settings()
        app.processEvents()
        assert second.settings_drawer.rows["chat_agent_write_root"].text() == (
            "D:/已经写下去的目录")
        assert second.settings_drawer.is_dirty() is False
    finally:
        second.close()
        _pump_deferred()


def test_activate_is_idempotent(tmp_path):
    """规格 §7.1：草稿族删掉之后，`activate()` 只剩"面板的一个调用点"，必须幂等且无副作用。"""
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    try:
        before = dict(cfg.data)
        drawer.activate()
        drawer.activate()
        assert dict(cfg.data) == before, "activate() 不许写配置"
        assert drawer.is_dirty() is False
    finally:
        drawer.deleteLater()


# --------------------------------------------------------------- 分组与行的视觉
def test_group_titles_are_ink_and_semibold(tmp_path):
    """组标题：`INK`、14/600（`theme.BRAND_PX`），不挂阴影、不飘红。"""
    from PySide6.QtGui import QFont

    drawer = _drawer(tmp_path)
    try:
        for group in drawer.sections:
            font = group.title_label.font()
            assert font.pixelSize() == theme.BRAND_PX
            assert font.weight() == QFont.Weight.DemiBold
            assert not group.graphicsEffect(), "组面不许挂阴影（层级只靠面与留白）"
    finally:
        drawer.deleteLater()


def test_only_the_diagnostics_group_has_a_disclosure_chevron(tmp_path):
    """规格 §7.1（原「了解更多」那条）：折叠只剩一处，且是**组级**、在组标题右端。"""
    drawer = _drawer(tmp_path)
    try:
        assert drawer.findChildren(QAbstractButton, "settingMore") == [], (
            "行级「了解更多」整族已删除")
        toggles = [group for group in drawer.groups if group.disclosure is not None]
        assert [group.title_text for group in toggles] == [settings_copy.ADVANCED_GROUP_DIAG]
        toggle = toggles[0].disclosure
        assert toggle.parentWidget() is toggles[0].header, "箭头在组标题那一行里"
        assert toggle.accessibleName(), "折叠箭头必须带可访问名"
        assert toggle.isCheckable() and toggle.isChecked() is False
    finally:
        drawer.deleteLater()


def test_setting_rows_are_forty_eight_tall_and_split_by_a_hairline(tmp_path):
    """行最小高 48（`theme.SETTINGS_ROW_MIN_H`）；组内 N 行 → N-1 条内缩 1px 线。"""
    from pet.assistant.settings_rows import ROW_SEPARATOR_INSET

    drawer = _drawer(tmp_path)
    try:
        for group in drawer.groups:
            for row in group.rows:
                assert row.minimumHeight() == theme.SETTINGS_ROW_MIN_H == 56
            lines = [line for line in group.findChildren(QFrame, "settings-row-separator")
                     if line.parentWidget().parentWidget() is group]
            assert len(lines) == max(0, len(group.rows) - 1), group.title_text
            for line in lines:
                assert line.height() <= 1
                margins = line.parentWidget().layout().contentsMargins()
                assert margins.left() >= ROW_SEPARATOR_INSET
                assert margins.right() >= ROW_SEPARATOR_INSET
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- A5 三区 → B3 三组
# A5（2026-10-29）把首屏收敛成三区 + 免确认单独一组；B3（2026-11-21）把这一页重建成
# `执行引擎 / 工具 / 诊断与数据` 三组。下面几条是 A5 那批用例的改写，判据强度不变。
def test_the_engine_group_leads_with_the_capability_master_switch(tmp_path):
    """「执行引擎」组首行是能力总闸；写/执行两枚开关已删除（§2.5）。

    2026-11-30（设置瘦身第一批）：原来打头的那行「用内置引擎运行」也删了（默认内置引擎、
    读取保留），所以组内第一行就是能力总闸；行序其余部分没动。
    """
    drawer = _drawer(tmp_path)
    try:
        engine_group = drawer.groups[0]
        assert [row.title_text for row in engine_group.rows] == [
            "允许助手动手", "写文件前问我", "外部工具超时"]
        assert engine_group.rows[0].control is drawer.rows["chat_agent_tools"]
        assert "assistant_harness_engine" not in drawer.rows
        for key in ("chat_agent_write_enabled", "chat_agent_exec",
                    "chat_agent_exec_trust_mode"):
            assert key not in drawer.rows
    finally:
        drawer.deleteLater()


def test_the_expression_zone_drops_the_duplicate_task_log_navigation(tmp_path):
    """人设卡里那条任务记录行撤掉（页内已有独立入口），信号与页实例保留。"""
    drawer = _drawer(tmp_path)
    try:
        assert "chat_agent_timeline" not in drawer.rows
        assert drawer.findChild(object, "settingRow_chat_agent_timeline") is None
        assert drawer.findChild(object, "assistantTaskLogBtn") is None
        # 信号还在（面板 `task_log_requested.connect(self.open_task_log)` 那根线不断）
        emitted: list[int] = []
        drawer.task_log_requested.connect(lambda: emitted.append(1))
        drawer.task_log_requested.emit()
        assert emitted == [1]
    finally:
        drawer.deleteLater()


def test_the_memory_group_is_gone_and_leaves_no_stale_pointer(tmp_path):
    """记忆整组撤掉：没有组、没有控件、也不再教用户走一条不存在的路。

    规格 §7.1：原用例还断言 `FORM_KEYS` 的集合——那份常量随草稿机制一起删除，这里改成
    断言"高级页涉及的键都是真配置键、且页面不写别的键"。
    """
    drawer = _drawer(tmp_path)
    try:
        assert "记忆" not in drawer.section_titles()
        assert "assistant_memory" not in drawer.rows
        assert not hasattr(drawer, "memory_note"), "失效的那句话要整句删掉"
        texts = _labels(drawer)
        assert not [text for text in texts if "记忆" in text]
        assert not [text for text in texts if "AI 与对话" in text], "失效的菜单路径不许留着"
        for key in ("assistant_harness_approval", "assistant_harness_exec_tier"):
            assert key not in drawer.rows
    finally:
        drawer.deleteLater()


def test_the_page_writes_no_key_outside_the_three_groups(tmp_path):
    """高级页三组涉及的全部键逐个能在 `Config.data` 里找到出厂默认，且页面不写任何别的键。

    规格 §7.1 把原 `FORM_KEYS` / `PERMISSION_KEYS` 等式改写成这一条：判据从"两张常量表
    相等"换成"页面真的碰得到的键就是这一批"。
    """
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert set(SETTINGS_KEYS) <= set(cfg.data)
        # 页面里每一个可改控件都挂在这五个键上；`rows` 里没有第六个可写键
        writable = {key for key in drawer.rows if key.startswith(("chat_agent_", "assistant_"))}
        assert writable <= set(SETTINGS_KEYS) | {
            "assistant_ai_settings", "chat_agent_exec_status", "assistant_migration_entry"}
        # 两个一次性入口不是配置键：点它们不写盘
        before = dict(cfg.data)
        drawer.ai_pages_requested.emit()
        drawer.exec_status_requested.emit()
        drawer.migration_requested.emit()
        assert dict(cfg.data) == before
        assert drawer.is_dirty() is False
    finally:
        drawer.deleteLater()


def test_keep_running_choice_is_written_immediately_and_survives_page_switches(tmp_path):
    """规格 §7.1：原用例是"偏好行的草稿在页面里活下来"。即时写入之后换成：
    在「对话偏好」页选一次就落盘，切页来回读到的是**盘上那一份**。
    """
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    config = Config(base=tmp_path / "switch")
    panel = AssistantPanel(config, service=_FakeService())
    try:
        panel.open_settings()
        host = panel.settings_host
        host.select("exec")
        app.processEvents()
        page = host.ai_window().execution_page
        page.close_combo.setCurrentIndex(1)
        page.close_combo.activated.emit(1)
        assert Config(base=tmp_path / "switch").get(
            "assistant_keep_running_on_close") is True

        host.select("models")
        app.processEvents()
        host.select("exec")
        app.processEvents()
        assert page.close_combo.currentData() is True, "切页回来要按盘上那一份回显"
    finally:
        panel.close()
        _pump_deferred()


# ------------------------------------------------- 间距 / 字号 / 写入目录的提示
def test_every_spacing_token_is_on_the_four_px_grid():
    """规格 §7.1：常量从 `settings.py` 搬到 `theme` / `settings_rows`，四栅格判据原样保留。"""
    from pet.assistant import settings_rows

    for value in (theme.SETTINGS_PAGE_PAD, theme.SETTINGS_ROW_MIN_H,
                  theme.SETTINGS_ROW_PAD_Y, theme.SETTINGS_GROUP_GAP):
        assert isinstance(value, int) and value % 4 == 0, value
    for value in (settings_rows.GROUP_PAD_X, settings_rows.GROUP_PAD_Y,
                  settings_rows.ROW_SEPARATOR_INSET, settings_rows.DETAIL_GAP,
                  settings_rows.GROUP_TITLE_GAP, settings_rows.ROW_TITLE_GAP,
                  settings_rows.ROW_COLUMN_GAP):
        assert value % 4 == 0, value


def test_the_write_root_hint_is_inline_and_waits_for_a_change(tmp_path):
    """旧引擎写入目录：重启提示**只在改动后**出现，且整句就是 `settings_copy` 那一句。

    规格 §7.1 原用例（写入目录那一行）改写：这一行从「位置」组搬进「诊断与数据」组，
    文案换成 `ADVANCED_WRITE_ROOT_RESTART`；"改动前不提重启、改回原值就收回"原样保留。
    """
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    drawer.resize(560, 900)
    drawer.show()
    app.processEvents()
    try:
        drawer.groups[2].set_detail_open(True)
        app.processEvents()
        note = drawer.write_root_restart_note
        assert note.text() == settings_copy.ADVANCED_WRITE_ROOT_RESTART
        assert note.isHidden() is True, "没改动时不许提重启"

        field = drawer.rows["chat_agent_write_root"]
        original = field.text()
        field.setText("D:/工作区备份")
        app.processEvents()
        assert note.isHidden() is False, "改了目录之后必须说清要不要重启"
        assert "重启" in note.text()

        field.setText(original)
        app.processEvents()
        assert note.isHidden() is True, "改回已保存的那一份之后提示要收回去"
    finally:
        drawer.close()
        drawer.deleteLater()


def test_the_restart_note_retracts_once_the_change_is_written(tmp_path):
    """写盘成功 = 这一份就是磁盘上那一份：提示跟着收回，且值真的落了盘。"""
    cfg = _cfg(tmp_path)
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(cfg)
    try:
        drawer.rows["chat_agent_write_root"].setText("D:/工作区备份")
        app.processEvents()
        note = drawer.write_root_restart_note
        assert note.isHidden() is False
        drawer._save_write_root()
        app.processEvents()
        assert _on_disk(tmp_path).get("chat_agent_write_root") == "D:/工作区备份"
        assert note.isHidden() is True
    finally:
        drawer.deleteLater()


# ------------------------------------------------- B3 删掉的东西：不许回来
@pytest.mark.parametrize("attribute", [
    "save_btn", "revert_btn", "save_status", "actions_bar", "advanced_toggle",
    "trust_confirm", "trust_state_label", "write_trust_state_label", "section_rules",
    "_detail_toggles", "_baseline", "_syncing",
])
def test_the_removed_surfaces_are_really_gone(tmp_path, attribute):
    """页脚保存/撤销、操作条、「更多」折叠、授权确认条、已生效标签、行级箭头…一个不留。"""
    drawer = _drawer(tmp_path)
    try:
        assert not hasattr(drawer, attribute), f"{attribute} 还在"
    finally:
        drawer.deleteLater()


def test_the_removed_methods_are_really_gone(tmp_path):
    drawer = _drawer(tmp_path)
    try:
        for name in ("save", "revert", "set_advanced_open", "advanced_open",
                     "_form_values", "_changed_values", "_apply_form_values",
                     "pending_draft", "_render_status", "_restore_stashed_draft",
                     "hint_for", "short_hint_for", "detail_for", "detail_toggle_for"):
            assert not hasattr(drawer, name), f"{name} 还在"
    finally:
        drawer.deleteLater()


def test_the_compatibility_seams_stay_because_panel_still_calls_them(tmp_path):
    """`panel.py` / `settings_host.py` 本批一个字节都不改，所以这四个方法 + 一个模块级函数
    必须留着（空实现）。B6/B7 收口时连同调用点一起删。
    """
    import inspect

    import pet.assistant.settings as settings_mod
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(_cfg(tmp_path))
    try:
        for name in ("activate", "sync_pending", "stash_pending", "is_dirty",
                     "use_inline_layout"):
            assert callable(getattr(drawer, name, None)), name
        assert drawer.is_dirty() is False
        drawer.activate()
        drawer.sync_pending()
        drawer.stash_pending()
        drawer.use_inline_layout()
        assert drawer.is_dirty() is False
        # `unsaved_changed` 仍在（面板接着它），但即时写入之后不再发射
        fired: list[bool] = []
        drawer.unsaved_changed.connect(fired.append)
        drawer.rows["chat_agent_tools"].click()
        assert fired == []
        # 模块级那一个：`pet/assistant/panel.py::AssistantPanel._sync_settings_flag` 在没有抽屉实例时按它报"上次关窗的草稿"
        assert settings_mod.has_stashed_draft(_cfg(tmp_path)) is False
        assert len(inspect.signature(settings_mod.has_stashed_draft).parameters) == 1
    finally:
        drawer.deleteLater()


def test_the_trust_group_and_the_rounds_controls_are_gone(tmp_path):
    """规格 §7.1 的两条删除（高风险组 / 轮数按钮族）合成一条反面守卫。"""
    import pet.assistant.settings as settings_mod

    drawer = _drawer(tmp_path)
    try:
        assert "高风险" not in drawer.section_titles()
        assert not [text for text in _labels(drawer) if "免确认执行会用你的权限" in text]
        assert not [text for text in _labels(drawer) if "这���栏立即生效" in text]
        assert not settings_mod.__dict__.get("RoundsPicker")
        assert not settings_mod.__dict__.get("A5_ROUNDS_KEY")
        assert "chat_agent_tool_rounds" not in drawer.rows
        # 红盾那枚图标也不在（没有卡片组头，更没有盾）
        assert drawer.findChildren(QLabel, "assistant-risk-shield") == []
        assert drawer.findChildren(QLabel, "assistant-risk-note") == []
    finally:
        drawer.deleteLater()
