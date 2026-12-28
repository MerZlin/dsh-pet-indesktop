# -*- coding: utf-8 -*-
"""「高级」页（设置页重构 B3）的机器判据。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §1.5（三组、逐字
文案）、§2.3–§2.6（逐条控件处置）、§5 B3（判据清单）。

三条口径贯穿本文件：

1. **三组、九行**：`执行引擎` / `工具` / `诊断与数据`，组内行序 = 规格表格的阅读顺序。
2. **权限与引擎参数从用户面消失，但不静默**：`chat_agent_exec_trust_mode` /
   `chat_agent_write_enabled` / `chat_agent_exec` 三个键**没有一个控件**、也不因任何一次
   页面操作被改写；「诊断与数据」把它们（连同轮数上限、额外目录、搜索来源、审批档、
   验证档）以只读事实说出来。
3. **改完即写**：每一次控件操作立刻走既有写盘路径（`Config.set` + 落盘 + 失败回滚写意图），
   成功由宿主那枚 `SaveNotice` 给一次回执；失败不报成功、且值退回原样。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QLabel,
    QLineEdit,
    QWidget,
)

from pet.assistant import settings_copy, theme  # noqa: E402
from pet.assistant.settings_rows import SettingsRow  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 规格 §1.5 的组标题、组内行标题与顺序（逐字）。诊断组整组默认收起，它那九块内容
#: （七行事实 + 写入目录 + 迁移）都在组级折叠区里，所以 `rows` 是空的——顺序见
#: `DIAGNOSTIC_BLOCK`。
#: 2026-11-30（设置瘦身第一批）：「用内置引擎运行」那一行删除（默认内置引擎、读取保留），
#: 组内行序因此少一条——其余行与顺序一个字没动。
ADVANCED_LAYOUT = (
    ("执行引擎", ("允许助手动手", "写文件前问我", "外部工具超时")),
    ("工具", ("工具管理", "旧引擎配方")),
    ("诊断与数据", ()),
)

#: 诊断组展开后的内容顺序（7 行只读事实 → 写入目录 → 旧数据迁移）
DIAGNOSTIC_BLOCK = (
    "执行引擎：", "审批：", "验证：", "工具轮数上限：", "额外可读目录：",
    "搜索来源：", "允许写文件：",
    "旧引擎写入目录", "旧数据迁移",
)

#: 从用户面移除、但键与运行时都还在的三个权限键（§2.5 #21/#22/#23）
REMOVED_CONTROLS = (
    "chat_agent_exec_trust_mode",
    "chat_agent_write_enabled",
    "chat_agent_exec",
)

#: 用户面一格都不给的引擎参数（§2.3/§2.4）
#: 2026-11-23（P2 附项 A-②）：「额外可读目录」不再是"只能改配置文件"的只读事实——
#: 页内给了目录选择器（同一条 `chat_agent_fs_roots` 键、同一个 writer），所以它从这个
#: "不许有控件"的名单里移出；轮数仍然只读（产品明确不提供修改）。
NO_WRITE_SURFACE = ("chat_agent_tool_rounds",)


def _drawer(base, config=None):
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.config import Config

    return AssistantSettingsDrawer(config if config is not None else Config(base=base))


def _loaded(base):
    """按磁盘那一份新造一个 Config（`__init__` 里就会 `reload()`）。"""
    from pet.config import Config

    return Config(base=base)


def _owning_group(widget):
    """最近的 `SettingsGroup` 祖先（诊断组的线在折叠区里，隔了两层容器）。"""
    from pet.assistant.settings_rows import SettingsGroup

    node = widget.parentWidget()
    while node is not None:
        if isinstance(node, SettingsGroup):
            return node
        node = node.parentWidget()
    return None


def _block_order(block: QWidget) -> list[str]:
    """折叠区里那九块的顺序（事实行读标签文字，两行读行标题）。"""
    order: list[str] = []
    layout = block.layout()
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if isinstance(widget, QLabel):
            order.append(widget.text())
        elif isinstance(widget, SettingsRow):
            order.append(widget.title_text)
    return order


# =============================================================== 1. 三组与行序
def test_the_advanced_page_is_three_groups_in_the_spec_order(tmp_path):
    """§1.5：`执行引擎` / `工具` / `诊断与数据`，组内行标题与顺序逐条相等。"""
    drawer = _drawer(tmp_path)
    try:
        assert len(drawer.groups) == 3
        assert [group.title_text for group in drawer.groups] == [
            title for title, _rows in ADVANCED_LAYOUT]
        for group, (title, expected) in zip(drawer.groups, ADVANCED_LAYOUT, strict=True):
            assert [row.title_text for row in group.rows] == list(expected), title
            own = [line for line in group.findChildren(QFrame, "settings-row-separator")
                   if line.parentWidget().parentWidget() is group]
            assert len(own) == max(0, len(group.rows) - 1), title
    finally:
        drawer.deleteLater()


def test_the_diagnostics_block_keeps_the_spec_order(tmp_path):
    """诊断组展开顺序：七行事实 → 旧引擎写入目录 → 旧数据迁移（§1.5 组 3）。"""
    drawer = _drawer(tmp_path)
    try:
        block = drawer.findChild(QWidget, "assistant-settings-diagnostics")
        assert block is not None, "诊断组的内容块没建出来"
        order = _block_order(block)
        assert len(order) == len(DIAGNOSTIC_BLOCK), order
        for text, prefix in zip(order, DIAGNOSTIC_BLOCK, strict=True):
            assert text.startswith(prefix), (text, prefix)
    finally:
        drawer.deleteLater()


# =============================================================== 2. 删掉的三个
def test_the_page_has_no_control_for_the_removed_permission_keys(tmp_path):
    """三个键**一个控件都没有**（按 `rows` 键与整棵控件树双向断言）。

    §2.5 #21/#22/#23 的裁决：能力/授权从用户面移除，权限档只活在顶栏。
    """
    drawer = _drawer(tmp_path)
    try:
        for key in REMOVED_CONTROLS:
            assert key not in drawer.rows, f"{key} 不该有行"
            assert drawer.findChild(QWidget, f"settingRow_{key}") is None, key
            assert drawer.findChild(QWidget, key) is None, key
        assert not [
            child for child in drawer.findChildren(QWidget)
            if child.objectName() in {
                "assistantChatAgentWrite", "assistantChatAgentExec",
                "assistantChatAgentExecTrust"}
        ], "三个开关一个都不许以「无行但有控件」的形式残留"
    finally:
        drawer.deleteLater()


def test_no_page_operation_rewrites_the_removed_permission_keys(tmp_path):
    """任意一次页面操作都不许改写这三个键在 `Config.data` 里的值（操作前后快照比对）。"""
    from pet.config import Config

    base = tmp_path / "frozen"
    config = Config(base=base)
    # 故意写成非出厂值：页面若"顺手回写默认"，快照立刻不相等
    config.data["chat_agent_write_enabled"] = False
    config.data["chat_agent_exec"] = False
    config.data["chat_agent_exec_trust_mode"] = "always"
    before = {key: config.data.get(key) for key in REMOVED_CONTROLS}

    drawer = _drawer(base, config=config)
    try:
        drawer.rows["chat_agent_tools"].click()
        drawer.rows["chat_agent_tools"].click()
        drawer.groups[2].set_detail_open(True)
        drawer.groups[2].set_detail_open(False)
        drawer.refresh()
        drawer.rows["chat_agent_write_root"].setText(str(base / "ws"))
        drawer._save_write_root()
        assert {key: config.data.get(key) for key in REMOVED_CONTROLS} == before, (
            "页面操作改写了已从用户面移除的权限键")
        assert {key: _loaded(base).data.get(key) for key in REMOVED_CONTROLS} == before, (
            "盘上那份也被改了")
    finally:
        drawer.deleteLater()


# =============================================================== 3. 诊断只读事实
def test_the_diagnostic_facts_follow_the_configuration(tmp_path):
    """七行事实随配置变（两组不同配置各渲染一次）：引擎/审批/轮数/目录数/两个能力。"""
    from pet.assistant import settings_diagnostics
    from pet.config import Config

    def facts_of(name, values):
        # 用 `set` + `save` 而不是改 `data`：审批档读的是**已提交**快照
        # （`harness_session._get_persisted_or_get`），内存里改一下它看不见。
        config = Config(base=tmp_path / name)
        for key, value in values.items():
            config.set(key, value)
        assert config.save() is True
        return settings_diagnostics.facts(config)

    first = facts_of("a", {
        "assistant_harness_engine": "off",
        "assistant_harness_approval": "deny",
        "chat_agent_write_enabled": False,
        "chat_agent_exec": False,
        "chat_agent_tool_rounds": 12,
        "chat_agent_fs_roots": "D:/one;D:/two\nD:/three",
    })
    second = facts_of("b", {
        "assistant_harness_engine": "pipe",
        "assistant_harness_approval": "allow",
        "chat_agent_write_enabled": True,
        "chat_agent_exec": True,
        "chat_agent_tool_rounds": 10,
        "chat_agent_fs_roots": "",
    })
    assert len(first) == 7 and len(second) == 7
    assert first[0] == "执行引擎：旧引擎"
    assert first[1] == "审批：一律拒绝"
    assert first[3] == "工具轮数上限：12（内置上限 16；这一版不提供修改）"
    assert first[4] == "额外可读目录：3 个（在下面「添加文件夹…」里加/删；只读，不改写入范围）"
    assert first[6] == "允许写文件：关 / 允许执行命令：关"
    assert second[0] == "执行引擎：内置"
    assert second[1] == "审批：预先批准"
    assert second[3] == "工具轮数上限：10（内置上限 16；这一版不提供修改）"
    assert second[4] == "额外可读目录：0 个（在下面「添加文件夹…」里加/删；只读，不改写入范围）"
    assert second[6] == "允许写文件：开 / 允许执行命令：开"
    assert first != second


def test_the_page_never_offers_a_control_for_rounds_or_extra_directories(tmp_path):
    """`.rows` 里没有轮数（也不许有），额外目录则有了**页内**编辑器，两者都如实说当前值。"""
    from pet.config import Config

    base = tmp_path / "rounds"
    config = Config(base=base)
    config.set("chat_agent_tool_rounds", 12)
    config.set("chat_agent_fs_roots", "D:/keep-reading")
    assert config.save() is True

    drawer = _drawer(base, config=config)
    try:
        for key in NO_WRITE_SURFACE:
            assert key not in drawer.rows, f"{key} 不该有控件"
            assert drawer.findChild(QWidget, f"settingRow_{key}") is None, key
        texts = [label.text() for label in drawer.fact_labels]
        assert "工具轮数上限：12（内置上限 16；这一版不提供修改）" in texts
        assert "额外可读目录：1 个（在下面「添加文件夹…」里加/删；只读，不改写入范围）" in texts
        # 页内编辑器就是那条既有键的唯一入口（没有新键、没有新设置骨架）
        assert drawer.findChild(QWidget, "assistantExtraReadDirsEditor") is not None
        assert not [text for text in texts if "chat_agent" in text], (
            "诊断行不许把配置键名写在用户面上")
    finally:
        drawer.deleteLater()


def test_the_approval_labels_match_the_runtime_modes():
    """诊断行的三档词 = `settings.APPROVAL_CHOICES`（同序同文，两处不许漂）。"""
    from pet.assistant import settings as settings_mod
    from pet.assistant.settings_diagnostics import APPROVAL_MODES

    assert tuple(mode for mode, _label in settings_mod.APPROVAL_CHOICES) == APPROVAL_MODES
    assert tuple(label for _mode, label in settings_mod.APPROVAL_CHOICES) == (
        settings_copy.ADVANCED_DIAG_APPROVAL_LABELS)


# =============================================================== 4. 折叠态
def test_only_the_diagnostics_group_starts_collapsed(tmp_path):
    """§1.5 组 3：整组默认收起，用户主动展开才显示；前两组一直展开。"""
    drawer = _drawer(tmp_path)
    drawer.resize(720, 900)
    drawer.show()
    app.processEvents()
    try:
        engine, tools, diag = drawer.groups
        assert engine.disclosure is None, "执行引擎组没有折叠区"
        assert tools.disclosure is None, "工具组没有折叠区"
        assert diag.disclosure is not None, "诊断组必须有组级折叠箭头"
        assert diag.detail_open() is False, "默认收起"
        block = drawer.findChild(QWidget, "assistant-settings-diagnostics")
        assert block.isVisibleTo(drawer) is False

        diag.set_detail_open(True)
        app.processEvents()
        assert diag.detail_open() is True
        assert block.isVisibleTo(drawer) is True
        assert diag.disclosure.chevron.angle() == 270

        diag.set_detail_open(False)
        app.processEvents()
        assert block.isVisibleTo(drawer) is False
        assert diag.disclosure.chevron.angle() == 90
    finally:
        drawer.close()
        drawer.deleteLater()


def test_write_trust_row_discloses_legacy_scope_on_default_harness(tmp_path, monkeypatch):
    from pet.assistant.harness_session import ENGINE_DEFAULT, ENGINE_ENV, engine_mode
    from pet.config import Config

    monkeypatch.delenv(ENGINE_ENV, raising=False)
    config = Config(base=tmp_path)
    assert engine_mode(config) == ENGINE_DEFAULT == "pipe"
    drawer = _drawer(tmp_path, config=config)
    try:
        row = drawer.findChild(SettingsRow, "settingRow_chat_agent_write_trust_mode")
        desc = row.desc_label.text()
        assert "只对旧引擎生效" in desc and "不影响内置引擎" in desc, desc
    finally:
        drawer.deleteLater()


def test_a_refused_write_keeps_the_old_value_and_reports_no_success(tmp_path, monkeypatch):
    """落盘失败：值退回原样、不显示「已保存」、失败原因写在页脚。"""
    from pet.config import Config

    base = tmp_path / "refused"
    config = Config(base=base)
    drawer = _drawer(base, config=config)
    emitted = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        assert config.get("chat_agent_tools") is True
        monkeypatch.setattr(config, "save", lambda: False)
        drawer.rows["chat_agent_tools"].click()

        assert emitted == [], "写盘失败不许发成功回执"
        assert config.get("chat_agent_tools") is True, "失败要退回原值"
        assert drawer.note.isHidden() is False
        assert drawer.note.text(), "失败必须有话说"
        assert drawer.rows["chat_agent_tools"].isChecked() is True, "控件也要退回"
    finally:
        drawer.deleteLater()


def test_a_write_that_raises_is_reported_with_the_exception(tmp_path, monkeypatch):
    """抛异常版本：异常不许穿到 UI 上，原因具体到异常类型，且**不发**成功回执。

    `save_local_values` 只把 `OSError` 翻成人话（"没有写入设置：<原因>"）；其余异常它会
    往外抛——页面必须自己接住，并把类型名说出来（只写"失败"等于什么都没说）。
    """
    from pet.config import Config

    base = tmp_path / "boom"
    config = Config(base=base)
    drawer = _drawer(base, config=config)
    emitted = []
    drawer.settings_saved.connect(lambda: emitted.append(1))

    def _boom():
        raise RuntimeError("磁盘已满")

    try:
        monkeypatch.setattr(config, "save", _boom)
        drawer.rows["chat_agent_tools"].click()
        assert emitted == []
        assert drawer.note.isHidden() is False
        assert "RuntimeError" in drawer.note.text(), drawer.note.text()
        assert config.get("chat_agent_tools") is True
    finally:
        drawer.deleteLater()


def test_activate_is_idempotent_and_carries_no_dirty_state(tmp_path):
    """`activate()` 仍是面板的调用点（`pet/assistant/panel.py`），但它没有草稿语义了。"""
    drawer = _drawer(tmp_path)
    try:
        assert drawer.is_dirty() is False
        drawer.activate()
        drawer.activate()
        assert drawer.is_dirty() is False
        drawer.sync_pending()
        drawer.stash_pending()
        assert drawer.is_dirty() is False
        # `settings_host.py::SettingsHost.__init__` 里还在调它，所以它必须存在且不改变布局
        before = [group for group in drawer.groups]
        drawer.use_inline_layout()
        assert [group for group in drawer.groups] == before
    finally:
        drawer.deleteLater()


def test_the_page_keeps_the_existing_object_names(tmp_path):
    """既有定位点（测试 / 截图脚本 / 迁移入口都按它们找）一个都不许改名。"""
    drawer = _drawer(tmp_path)
    try:
        for name in ("assistantAiSettingsBtn", "assistantExecStatusBtn",
                     "assistantMigrationBtn", "assistantChatAgentWriteRoot",
                     "assistantChatAgentTools"):
            assert drawer.findChild(QWidget, name) is not None, name
        assert drawer.findChild(QWidget, "assistantMigrationBtn").text() == (
            settings_copy.ADVANCED_MIGRATION_ACTION)
        assert drawer.findChild(QWidget, "assistantAiSettingsBtn").text() == (
            settings_copy.ADVANCED_MANAGE_ACTION)
        assert drawer.findChild(QWidget, "assistantExecStatusBtn").text() == (
            settings_copy.ADVANCED_RECIPES_ACTION)
    finally:
        drawer.deleteLater()


def test_the_page_carries_no_pricing_or_internal_parameter_copy(tmp_path):
    """三组里没有任何"工程参数"文案（`按次` / `计费` / 需 API Key / 配置键名）。"""
    drawer = _drawer(tmp_path)
    try:
        texts = [label.text() for label in drawer.findChildren(QLabel)]
        texts.extend(button.text() for button in drawer.findChildren(QAbstractButton))
        blob = "\n".join(texts)
        for word in ("按次", "计费", "需 API Key", "chat_agent", "assistant_harness"):
            assert word not in blob, f"{word!r} 出现在用户可见文案里"
    finally:
        drawer.deleteLater()


# =============================================================== 7. 几何
def test_every_group_is_a_white_face_with_hairlines_only_inside(tmp_path):
    """组面是白的、组内 N-1 条 1px 发丝线（左右内缩 16）、组与组之间零条线。"""
    from pet.assistant.settings_rows import ROW_SEPARATOR_INSET

    drawer = _drawer(tmp_path)
    drawer.resize(760, 900)
    drawer.show()
    app.processEvents()
    try:
        for group in drawer.groups:
            assert group.objectName() == "settings-group"
            own = [line for line in group.findChildren(QFrame, "settings-row-separator")
                   if line.parentWidget().parentWidget() is group]
            assert len(own) == max(0, len(group.rows) - 1), group.title_text
            for line in own:
                assert line.height() <= 1
                margins = line.parentWidget().layout().contentsMargins()
                assert (margins.left(), margins.right()) == (
                    ROW_SEPARATOR_INSET, ROW_SEPARATOR_INSET)
        orphans = [line for line in drawer.findChildren(QFrame, "settings-row-separator")
                   if _owning_group(line) is None]
        assert orphans == [], "组与组之间不许画线"
        assert drawer.column.spacing() == theme.SETTINGS_GROUP_GAP
        # 三档字号各就各位（整页"不出现第五种字号"由宿主里那条可见文字扫描守：
        # `test_assistant_settings_visual_spec.py::test_other_pages_visible_settings_fit_control_and_type_scale`
        # control_and_type_scale[drawer]`——离屏单独造页时，无文字的容器控件会停在应用
        # 默认字号上，扫它们只会扫出与上屏无关的值）
        for group in drawer.groups:
            assert group.title_label.font().pixelSize() == theme.BRAND_PX == 16
            for row in group.rows:
                assert row.title_label.font().pixelSize() == 14
                assert row.desc_label.font().pixelSize() == theme.AUX_PX == 13
    finally:
        drawer.close()
        drawer.deleteLater()


def test_the_row_geometry_comes_from_the_theme_tokens(tmp_path):
    """行最小高 48、行内距 8、组间距 24、内容列封顶 720：全部来自令牌，不写死。

    **页边距这一项本页不吃**：这一页住在页内宿主里，宿主已经给了 (32, 0, 32, 20) 的列
    边距（`pet/assistant/settings_host.py`），再叠一份 `pet/assistant/theme.py::SETTINGS_PAGE_PAD` 会把内容列的最小宽顶到
    376 —— 860×580 那一档右列只有 406（减列边距 342），整页就得横着拖（见本文件最后一条
    用例与 `test_assistant_ai_window_entry.py` 那条"四类页面都不许横滚"）。
    """
    drawer = _drawer(tmp_path)
    try:
        for group in drawer.groups:
            for row in group.rows:
                assert row.minimumHeight() == theme.SETTINGS_ROW_MIN_H == 56
                margins = row.root.contentsMargins()
                assert (margins.top(), margins.bottom()) == (
                    theme.SETTINGS_ROW_PAD_Y, theme.SETTINGS_ROW_PAD_Y)
        drawer.resize(720, 800)
        app.processEvents()
        page_margins = drawer.outer.contentsMargins()
        assert (page_margins.top(), page_margins.bottom()) == (0, 0), (
            "页边距由宿主给，这一页不许再加一份")
        assert drawer.column_widget.maximumWidth() == 720
        for value in (theme.SETTINGS_ROW_MIN_H, theme.SETTINGS_ROW_PAD_Y,
                      theme.SETTINGS_GROUP_GAP, 720):
            assert value % 4 == 0, value
    finally:
        drawer.deleteLater()
