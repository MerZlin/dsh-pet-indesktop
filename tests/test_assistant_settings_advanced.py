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


@pytest.fixture
def panel(tmp_path, monkeypatch):
    """真实面板 + 页内设置宿主：宿主那条 `saved → SaveNotice` 的线也要一起验。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import PAGE_SETTINGS, AssistantPanel
    from pet.config import Config
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    config = Config(base=tmp_path / "panel")
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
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


def test_a_stored_rounds_value_is_never_rewritten_by_any_settings_write(tmp_path):
    """替 `RoundsPicker` 族的守卫：值越界也**原样留在盘上**，没有任何写入端改它。

    规格 §2.3：控件整类删除之后，「配置里手改的旧值继续生效、不被任何保存改写」这条语义
    必须原样保留——所以这里故意存一个越界值（99），跑一遍"改开关 / 开合诊断组 / 重画"，
    断言磁盘上仍是 99（运行时按 16 执行，由诊断行如实说出来）。
    """
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    base = tmp_path / "outofrange"
    config = Config(base=base)
    config.set("chat_agent_tool_rounds", 99)
    assert config.save() is True

    panel = AssistantPanel(config, service=_FakeService())
    try:
        panel.resize(1000, 760)
        panel.show()
        panel.open_settings()
        app.processEvents()
        panel.settings_host.select("drawer")
        app.processEvents()
        drawer = panel.settings_drawer

        drawer.rows["chat_agent_tools"].click()          # 改开关
        drawer.rows["chat_agent_tools"].click()
        drawer.groups[2].set_detail_open(True)           # 开合诊断组
        drawer.groups[2].set_detail_open(False)
        drawer.refresh()

        on_disk = Config(base=base)
        on_disk.reload()
        assert on_disk.get("chat_agent_tool_rounds") == 99, (
            "设置页把没动过的轮数上限改写了")
        texts = [label.text() for label in drawer.fact_labels]
        assert "工具轮数上限：16（内置上限 16；这一版不提供修改）" in texts, (
            "越界存量值要按运行时真正用的数（16）如实说出来")
    finally:
        panel.close()
        _pump_deferred()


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


# =============================================================== 5. 即时写入
def test_each_control_writes_its_key_to_disk_immediately(panel):
    """改一个控件 = 一次落盘 + 一次 `SaveNotice`（没有"先攒着再保存"）。"""
    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer
    base = panel.config.dir.parent
    notice = host.save_notice
    notice.clear()
    written = []
    drawer.settings_saved.connect(lambda: written.append(1))

    drawer.rows["chat_agent_tools"].click()
    assert _loaded(base).get("chat_agent_tools") is False
    assert written == [1] and notice.text() == "已保存"

    written.clear()
    notice.clear()
    drawer._write_trust.buttons()["confirm"].click()
    assert _loaded(base).get("chat_agent_write_trust_mode") == "confirm"
    assert written == [1] and notice.text() == "已保存"

    written.clear()
    notice.clear()
    drawer.rows["chat_agent_write_root"].setText("D:/工作区备份")
    drawer._save_write_root()
    assert _loaded(base).get("chat_agent_write_root") == "D:/工作区备份"
    assert written == [1] and notice.text() == "已保存"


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


def test_a_failed_write_stays_visible_across_page_switches(panel, monkeypatch):
    """切走这一页再切回来，"没写成"那句话还在（不许被一次普通重画抹掉）。"""
    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer
    monkeypatch.setattr(panel.config, "save", lambda: False)
    drawer.rows["chat_agent_tools"].click()
    assert drawer.note.isHidden() is False

    host.select("models")
    app.processEvents()
    host.select("drawer")
    app.processEvents()
    assert drawer.note.isHidden() is False, "切页回来失败说明不见了"
    assert drawer.note.text()


def test_a_written_value_survives_closing_and_reopening_the_panel(tmp_path):
    """即时写入之后，关窗重开读到的是**盘上那一份**（没有草稿要交接）。"""
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    config = Config(base=tmp_path / "reopen")
    panel = AssistantPanel(config, service=_FakeService())
    try:
        panel.open_settings()
        app.processEvents()
        drawer = panel.settings_drawer
        drawer.rows["chat_agent_write_root"].setText("D:/换过的目录")
        drawer._save_write_root()
    finally:
        panel.close()
        _pump_deferred()

    second = AssistantPanel(Config(base=tmp_path / "reopen"), service=_FakeService())
    try:
        second.open_settings()
        app.processEvents()
        assert second.settings_drawer.rows["chat_agent_write_root"].text() == "D:/换过的目录"
        assert second.settings_drawer.is_dirty() is False
    finally:
        second.close()
        _pump_deferred()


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


# =============================================================== 6. 入口与文案
def test_the_two_tool_entries_carry_their_counts_and_signals(panel):
    """「工具管理」与「旧引擎配方」：计数从真表派生，按钮各发既有信号。"""
    from pet.agent_exec.recipes import RECIPES

    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer

    manage_row = drawer.findChild(SettingsRow, "settingRow_assistant_ai_settings")
    recipes_row = drawer.findChild(SettingsRow, "settingRow_chat_agent_exec_status")
    assert f"{len(RECIPES)} 条内置配方" in recipes_row.desc_label.text()
    assert "个已启用" in manage_row.desc_label.text()
    assert "台" in manage_row.desc_label.text()

    fired = []
    drawer.ai_pages_requested.connect(lambda: fired.append("tools"))
    drawer.exec_status_requested.connect(lambda: fired.append("recipes"))
    drawer.findChild(QAbstractButton, "assistantAiSettingsBtn").click()
    drawer.findChild(QAbstractButton, "assistantExecStatusBtn").click()
    assert fired == ["tools", "recipes"]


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


def test_the_rendered_page_shows_no_engine_internals(panel):
    """§5 B3 / §7.2：整页可见文字里不出现内部名词（`Harness` 等）。"""
    host = panel.settings_host
    host.select("drawer")
    panel.settings_drawer.groups[2].set_detail_open(True)
    app.processEvents()
    texts = []
    for widget in [panel.settings_drawer, *panel.settings_drawer.findChildren(QWidget)]:
        if not widget.isVisible():
            continue
        if isinstance(widget, (QLabel, QAbstractButton)):
            texts.append(widget.text())
        if isinstance(widget, QComboBox):
            texts.extend(widget.itemText(index) for index in range(widget.count()))
        if isinstance(widget, QLineEdit):
            texts.append(widget.displayText() or widget.placeholderText())
    assert texts
    for word in ("Harness", "pet-harness", "进程内引擎"):
        assert not [text for text in texts if word in text], word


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


@pytest.mark.parametrize("width,height", [(940, 680), (860, 580)])
def test_the_advanced_page_fits_both_window_tiers_without_a_horizontal_scroll(
        panel, width, height):
    """两档窗宽 × 收起/展开诊断组：右列一次都不出现横向滚动范围，也不撑高窗口。"""
    panel.resize(width, height)
    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer
    # B7c：四页正文各自住一个滚动容器（「高级」页那个叫 `ai-settings-page-drawer`），
    # 外层 `assistant-page-scroll` 因此不再滚动——横向判据量页里那一层，竖向范围也量它。
    from PySide6.QtWidgets import QScrollArea

    scroll = panel.settings_page.findChild(QScrollArea, "ai-settings-page-drawer")
    assert scroll is not None, "「高级」页正文必须包在自己的滚动区里"
    for open_ in (False, True):
        drawer.groups[2].set_detail_open(open_)
        app.processEvents()
        viewport = scroll.viewport()
        content = scroll.widget()
        assert content.width() <= viewport.width(), (
            width, open_, content.width(), viewport.width())
        assert scroll.horizontalScrollBar().maximum() == 0, (width, open_)
        assert host._body.horizontalScrollBar().maximum() == 0, (width, open_)
        for group in drawer.groups:
            assert group.width() <= drawer.width()
    assert scroll.verticalScrollBar().maximum() > 0, (
        "内容比可视区高时应当可以滚动（不是把窗口撑大）")
    assert host._body.verticalScrollBar().maximum() == 0, "外层不该再套一层滚动"
    assert panel.height() == height


def test_the_write_root_restart_note_gives_the_row_height_back(panel):
    """「旧引擎写入目录」那一行：提示收回去之后，行高必须**精确**回到基准。

    这一行与「执行引擎」那一行是同一个缺陷的第二个出处：提示住在行的 `copy` 列里，行的
    纵向策略是 `Fixed`，父布局把上一次算出的 `sizeHint` 当成这一格的最大高缓存着。于是
    `setVisible(False)` 只让行**自己**重排，行停在"带提示"的那个高上（实测 75 → 97 → 仍是
    97），要等用户拽窗口或换页才收回去——那句提示没了，它占的那一截空白还在。

    口径收在行原语（`settings_rows.SettingsRow.sync_height`）：页里只负责"改完显隐叫一次"，
    判据（基准 / 基准 + 提示）也只按行长出来量，不掺页里的算术。
    """
    panel.settings_host.select("drawer")         # 「高级」页要真上屏，隐藏的控件量不出高
    app.processEvents()
    drawer = panel.settings_drawer
    drawer.groups[2].set_detail_open(True)      # 写入目录那一行住在诊断组的折叠区里
    app.processEvents()
    row = drawer._rows_by_key["chat_agent_write_root"]
    note = drawer.write_root_restart_note
    edit = drawer._write_root
    original = edit.text()

    assert not note.isVisible(), "没改动时不许有这句提示"
    base = row.height()
    assert base >= theme.SETTINGS_ROW_MIN_H, base

    edit.setText("D:/换一个写入目录")
    app.processEvents()
    assert note.isVisible(), "与已保存值不同就要提示"
    # 行长的就是那一句提示（外加文案列里"标题 → 提示"的那一道行内间距）
    assert row.height() == base + note.height() + row.copy.layout().spacing(), (
        "提示出现时行没长高", base, row.height(), note.height())

    edit.setText(original)                      # 改回原值 = 提示消失
    app.processEvents()
    assert not note.isVisible()
    assert row.height() == base, (
        "提示收回去之后行高必须精确回到基准，不许留着那一截空白"
        f"（基准 {base}，实测 {row.height()}）")

    # 反方向再来一遍：不是"第一次碰巧对了"，而是这一行每一轮都收得回去
    edit.setText("D:/再换一个目录")
    app.processEvents()
    assert row.height() == base + note.height() + row.copy.layout().spacing()
    edit.setText(original)
    app.processEvents()
    assert not note.isVisible()
    assert row.height() == base, (base, row.height())

# ============================================== 8. 外部工具超时的显示（整数秒，尾零不摆）
def test_the_tool_timeout_reads_as_whole_seconds_and_keeps_its_precision(panel):
    """「外部工具超时」按秒显示：整数配置是「10 秒」，不是「10.000 秒」。

    精度与写盘一个字节都没动（`decimals()` 仍是 3 = 毫秒位，提交时仍是
    `round(value * 1000)` 的整数毫秒），改的只有显示（`SettingsSpinBox.trim_whole_decimals`，
    与 `settings_widgets.BrowserDoubleSpinBox` 同一支笔）。判据四条：

    ① 整数 10000 ms → 「10 秒」且不含 `.000`；
    ② 非整数值 12500 ms → 「12.5 秒」（如实显示，不四舍五入骗人）；
    ③ 读 → 显示 → 写回"没有改动"的值：磁盘上的那一份一个字节都不变；
    ④ 小数位仍是 3、写盘仍是毫秒（12.5 秒 → 12500）。
    """
    from pet.assistant.mcp_settings import McpSettings
    from pet.assistant.settings_sections import mcp_settings_of

    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    timing = panel.settings_drawer.timing
    settings = mcp_settings_of(timing.mcp)
    server = {"serverId": "local", "transport": {"kind": "stdio", "command": ["local"]},
              "limits": {"timeoutMs": 10000, "maxOutputBytes": 5000}}
    assert settings.upsert(server) is None
    panel.settings_drawer.refresh()
    spin = timing.timeout
    assert spin.isVisible()
    assert spin.decimals() == 3, spin.decimals()
    assert spin.text() == "10 秒", spin.text()
    assert ".000" not in spin.lineEdit().text(), spin.lineEdit().text()

    # 非整数值如实显示（旧值 12.5 秒不许被四舍五入成 12 或 13）
    assert settings.upsert({**server, "limits": {"timeoutMs": 12500,
                                                 "maxOutputBytes": 5000}}) is None
    panel.settings_drawer.refresh()
    assert spin.text() == "12.5 秒", spin.text()

    # 读 → 显示 → 写回：这一趟本来就是"没有改动"，磁盘因此一个字都不许变
    before = McpSettings(settings.store_path).server("local")
    spin.editingFinished.emit()
    after = McpSettings(settings.store_path).server("local")
    assert after == before, (before, after)
    assert after["limits"] == {"timeoutMs": 12500, "maxOutputBytes": 5000}, after["limits"]

    # 真的改了值：写回仍是毫秒（12.5 秒 → 12500），不是整数秒
    spin.setValue(20.25)
    assert spin.text() == "20.25 秒", spin.text()
    spin.editingFinished.emit()
    assert McpSettings(settings.store_path).server("local")["limits"]["timeoutMs"] == 20250
