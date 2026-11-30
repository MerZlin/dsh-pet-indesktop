from PySide6.QtWidgets import QAbstractButton, QComboBox, QLabel, QLineEdit, QTableWidget, QWidget

from pet.assistant.panel import PAGE_SETTINGS, AssistantPanel
from pet.assistant.settings_host import CATEGORY_MODELS
from pet.config import Config
from tests.test_assistant_ai_window_entry import FakeConnection
from tests.test_assistant_panel import _FakeService, _pump_deferred, app

import pytest


@pytest.fixture
def panel(tmp_path, monkeypatch):
    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    from pet.assistant.harness_config import HarnessConfigLink

    connection = FakeConnection()
    monkeypatch.setattr(panel, "_config_link", lambda: HarnessConfigLink(lambda: connection))
    panel.resize(1440, 900)
    panel.show()
    panel.open_settings()
    app.processEvents()
    assert panel.current_page() == PAGE_SETTINGS
    try:
        yield panel
    finally:
        panel.close()
        _pump_deferred()


def _visible_text(root):
    for widget in root.findChildren(QWidget):
        if not widget.isVisible():
            continue
        if isinstance(widget, (QAbstractButton, QLabel)):
            yield widget.text()
        if isinstance(widget, QLineEdit):
            yield widget.displayText() or widget.placeholderText()
        if isinstance(widget, QComboBox):
            yield from (widget.itemText(i) for i in range(widget.count()))
        if isinstance(widget, QTableWidget):
            for column in range(widget.columnCount()):
                if widget.isColumnHidden(column):
                    continue
                yield widget.horizontalHeaderItem(column).text()
                for row in range(widget.rowCount()):
                    item = widget.item(row, column)
                    if item is not None and not widget.isRowHidden(row):
                        yield item.text()


def test_rendered_settings_do_not_show_internal_terms(panel):
    host = panel.settings_host
    # B3：高级页没有「更多」折叠层可展开了，三组常显；诊断组整组默认收起，先展开它，
    # 让这一条扫描真的覆盖到那一组的事实行（否则"不写内部名词"只验了半个页面）。
    panel.settings_host.select("drawer")
    panel.settings_drawer.groups[2].set_detail_open(True)
    app.processEvents()
    forbidden = ("Harness", "pet-harness", "进程内引擎", "Alt+M", "sessionId", "turnId",
                 "openai_chat", "未声明")
    leaks = {}
    for key, button in host._buttons.items():
        button.click()
        app.processEvents()
        assert host.current_category() == key
        texts = list(_visible_text(host))
        hits = [text for text in texts if any(term.casefold() in text.casefold() for term in forbidden)]
        if hits:
            leaks[key] = hits
    assert not leaks, leaks


def test_model_rows_and_redundant_navigation_do_not_exist(panel):
    host = panel.settings_host
    host._buttons[CATEGORY_MODELS].click()
    app.processEvents()
    # B4：模型页现在是列表（那一条单一下拉已删除），"这一页画出来了"改由列表自己证明
    assert host.ai_window().model_list.isVisible()
    texts = list(_visible_text(host.ai_window()))
    labels = ("能看图吗", "能调工具吗", "能思考吗", "视频输入", "能力来源")
    assert not [label for label in labels if any(label in text for text in texts)]
    assert host.ai_window().findChild(QWidget, "ai-settings-input-video") is None
    titles = set(_visible_text(host.nav))
    # 2026-11-25 用户裁定「后台目标接线」：这一项**必须**在导航里（此前它只活在工具面，
    # 产品里零入口）。其余四个仍是旧黑话，不许回来。
    assert "后台目标" in titles
    assert not titles.intersection({"任务", "助手设置", "连接", "本机"})
    assert "高级" in titles


def test_saving_an_unrelated_field_ignores_removed_controls_and_old_drafts(panel):
    """B3 改写（原文走 `persona_edit` 草稿 + `save_btn`）。

    即时写入之后没有"一次保存会顺手带上别的键"这回事：高级页改一个控件就只写那一个键，
    `assistant_harness_*` 那四个已存值在磁盘上一个字节都不许动。判据强度不变——原来钉的
    是"无关保存不覆盖已存设置"，这里钉的是"无关写入不覆盖"，路径换成真实的那一条。
    """
    config = panel.config
    stored = {
        "assistant_harness_engine": "off",
        "assistant_harness_verify": ["cmd", "/c", "exit", "0"],
        "assistant_harness_approval": "deny",
        "assistant_harness_exec_tier": "read-only",
    }
    for key, value in stored.items():
        config.set(key, value)
    assert config.save()

    panel.settings_host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer
    before = {key: config.persisted_get(key) for key in stored}
    drawer.rows["chat_agent_tools"].click()          # 只改能力总闸
    drawer.rows["chat_agent_tools"].click()
    assert {key: config.persisted_get(key) for key in stored} == before, (
        "无关的即时写入把别的已存设置改了")
    assert before == stored



def test_five_settings_categories_are_reachable(panel):
    host = panel.settings_host
    # 2026-11-22（F1 Task 3）：鱼群是第五类，排在「记忆」与「高级」之间。
    assert [button.text() for button in host._buttons.values()] == [
        "模型", "对话偏好", "记忆", "鱼群", "后台目标", "高级",
    ]
    for key, button in host._buttons.items():
        button.click()
        app.processEvents()
        assert host.current_category() == key
        assert button.isChecked()
        if key != "drawer":
            assert host.ai_window().tabs.currentWidget().isVisible()


def test_custom_protocol_is_visible_only_for_custom_provider(panel):
    panel.settings_host.select(CATEGORY_MODELS)
    window = panel.settings_host.ai_window()
    combo = window.findChild(QComboBox, "ai-settings-protocol")
    assert combo is not None and combo.isVisible()
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "OpenAI 兼容", "Anthropic", "Gemini", "OpenAI Responses",
    ]
    window.provider_combo.setCurrentText("Anthropic")
    assert not combo.isVisible()


def test_model_capabilities_have_exactly_one_disclosure_layer(panel):
    """能力与窗口那一块只有**一层**折叠：组标题右端那枚箭头（B7 裁定）。

    改前是两层：组级折叠 + 编辑器自带的「更多」。2026-11-23（AUTO-MODEL Task B）之后
    那一块里**只剩**窗口覆盖这一行（三态能力与最大输出都不再由用户填），所以这条守卫
    改钉三件事：组折叠是唯一那层、编辑器不再造「更多」、那一块里没有任何三态下拉。
    """
    panel.settings_host.select(CATEGORY_MODELS)
    app.processEvents()
    window = panel.settings_host.ai_window()
    group = window._models_group
    assert group.disclosure is not None and group.detail_open() is False

    assert window.findChild(QAbstractButton, "ai-settings-model-more") is None, (
        "编辑器自带的「更多」壳还在——这一块又变成两层折叠了")
    assert window.model_facts.more is None
    for key in ("imageInput", "toolCalling", "thinking"):
        assert window.findChild(QComboBox, f"ai-settings-fact-{key}") is None, (
            f"{key} 的三态下拉还在：能力不该是用户的作业")

    group.set_detail_open(True)
    app.processEvents()
    # 展开之后看见的是「窗口覆盖」那一行（自动链失败才有；fixture 的模型没有窗口）
    field = window.findChild(QLineEdit, "ai-settings-fact-contextWindow")
    assert field is not None and field.isVisible()


def test_diagnostics_switches_write_to_disk(panel):
    controls = panel.settings_drawer.rows
    keys = ("assistant_harness_engine",)
    assert panel.settings_host.current_category() == CATEGORY_MODELS
    assert all(not controls[key].isVisible() for key in keys)
    assert "assistant_harness_verify" not in controls
    panel.settings_host.select("drawer")
    for key, expected in zip(keys, ("pipe",), strict=True):
        control = controls[key]
        assert control.isVisible()
        control.click()
        assert Config(base=panel.config.dir.parent).get(key) == expected
        control.click()
        assert Config(base=panel.config.dir.parent).get(key) == "off"


def test_scope_switches_both_keys_on_disk(panel, monkeypatch):
    """执行页不暴露范围控件，通过 ModeChipMixin.choose_mode 更新配置。"""
    from PySide6.QtWidgets import QComboBox

    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_harness_config_wire import FakeConfigService, _connection

    # 执行页不应有 `ai-settings-action-scope` 控件
    panel.settings_host.select("exec")
    combo = panel.settings_host.ai_window().findChild(QComboBox, "ai-settings-action-scope")
    assert combo is None, "执行页不应有动作范围选择器"
    # 通过 choose_mode 切换配置（Harness 路径；旧引擎映射另有专项契约）
    panel.config.set("assistant_harness_engine", "pipe")
    connection = _connection(FakeConfigService())
    monkeypatch.setattr(panel, "_config_link", lambda: HarnessConfigLink(lambda: connection))
    assert panel.choose_mode("host-auto", confirmed=True)
    assert Config(base=panel.config.dir.parent).get("assistant_harness_exec_tier") == "host-auto"
    assert Config(base=panel.config.dir.parent).get("assistant_harness_approval") == "allow"
    panel.choose_mode("read-only")
    assert Config(base=panel.config.dir.parent).get("assistant_harness_exec_tier") == "read-only"
    assert Config(base=panel.config.dir.parent).get("assistant_harness_approval") == "ask"



def test_tools_share_a_row_layout_and_save_both_timings(panel):
    host = panel.settings_host
    host.select("skills")
    window = host.ai_window()
    # B6：两页共用同一套列表行（名称 + 次行 + 右侧动作），字符串那一层不再有表头，
    # 所以判据从"列数/列头"换成"两页都是同一种行结构、都在二级页里"。
    assert host.subpage() == "skills"
    assert window.skills_widget.list_rows.widget.isVisible()
    assert window.mcp_widget.list_rows.widget.isVisible()
    assert (window.skills_widget.list_rows.widget.objectName()
            == window.mcp_widget.list_rows.widget.objectName()
            == "assistant-capability-list")
    # B3 改写：这两项（单回合最长 / 外部工具超时）已经搬进「高级 › 执行引擎」，
    # 所以判据从 `capabilities_widget.timing` 换成设置抽屉里那份（同一批控件、同一条
    # 写盘路径，见 `pet/assistant/settings_sections.py::ToolTimingSettings.rows`）。
    host.select("drawer")
    app.processEvents()
    timing = panel.settings_drawer.timing
    assert timing.turn.isVisible()
    settings = window.mcp_widget.page.settings
    assert settings.upsert({"serverId": "local", "transport": {"kind": "stdio", "command": ["local"]},
                            "limits": {"timeoutMs": 10000, "maxOutputBytes": 5000}}) is None
    # 高级页那份计时控件读的是同一份 MCP 存储在**上一次 refresh 时**的快照（页面回来时
    # `showEvent → refresh()` 会重读，产品路径就是这样），所以这里也走那一条：
    panel.settings_drawer.refresh()
    assert timing.turn.currentText() == "30 分钟"
    timing.turn.setCurrentIndex(2)
    timing.turn.activated.emit(2)
    assert Config(base=panel.config.dir.parent).get("assistant_harness_timeout") == 3600
    timing.timeout.setValue(12.5)
    timing.timeout.editingFinished.emit()
    from pet.assistant.mcp_settings import McpSettings

    disk = McpSettings(settings.store_path).server("local")
    assert disk["limits"] == {"timeoutMs": 12500, "maxOutputBytes": 5000}
