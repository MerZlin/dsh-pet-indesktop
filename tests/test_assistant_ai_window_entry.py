# -*- coding: utf-8 -*-
"""「AI 与助手」产品入口只在页内：左栏有四类，不额外弹窗。

页内宿主和独立的工具／自测窗口共用 `ai_settings_entry.assemble()`，但页面结构不同：
页内把技能与 MCP 合入「能力与工具」、不装配后台目标；工具窗仍保留六页。
连不上配置服务时页面照常装配，状态行要说清原因；连得上时用真 `pet-harness` 子进程
和脚本 provider 验证保存后同一台 serve 的下一回合按新文档执行。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

REPO_ROOT = Path(__file__).resolve().parent.parent

TOOL_PAGE_TITLES = ["模型与连接", "对话偏好", "记忆", "技能", "MCP", "后台目标"]
#: 页内宿主的页签顺序 = 装配顺序；「鱼群」是 2026-11-22（F1 Task 3）加进来的第五页，
#: 由 `settings_host._attach_fish_page` **最后** `addTab` 进同一扇窗，所以它排在末尾。
#: 这一份必须跟住真实装配：`_pages(window)` 读的是窗口自己的 `tabText`，不是这里猜的。
EMBEDDED_PAGE_TITLES = ["模型与连接", "对话偏好", "记忆", "能力与工具", "鱼群"]
#: 左列分类顺序 = `settings_host.CATEGORIES`（`models / exec / memory / fish / drawer`）。
#: 「鱼群」同样是 2026-11-22 起的第五个分类，位置在「记忆」与「高级」之间；导航按钮的
#: `(category_key, text())` 就是按这一份逐项对账的。
PRODUCT_CATEGORIES = (
    ("models", "模型"),
    ("exec", "对话偏好"),
    ("memory", "记忆"),
    ("fish", "鱼群"),
    # 2026-11-25 用户裁定「后台目标接线」：这一项此前只活在工具面，产品里零入口。
    ("goal", "后台目标"),
    ("drawer", "高级"),
)

#: 记忆页那条用例的前置数据：跨项目（user）域的一条事实，写进去之后页面必须看得见它。
MEMORY_TEXT = "用户偏好：报告先给结论，再给过程"


def _cfg(tmp_path) -> Config:
    return Config(base=tmp_path / "config-root")


# ---------------------------------------------------------------------------
# 替身：只会 `call(method, params)` 的连接（与 `test_ai_settings_client` 同一形状）
# ---------------------------------------------------------------------------


class FakeConnection:
    def __init__(self, handler=None):
        self.calls: list[tuple[str, dict]] = []
        self.handler = handler or self._default

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        return self.handler(method, payload)

    @staticmethod
    def _default(method, params):
        if method == "config.schema":
            return {
                "schemaVersion": "pet-config-v1",
                "protocols": ["openai_chat"],
                "namespaces": [
                    {"id": "harness.connections", "title": "模型与连接", "fields": []},
                    {"id": "harness.execution", "title": "工作区与执行", "fields": []},
                ],
            }
        if method == "config.get":
            if params.get("namespace") == "harness.connections":
                return {
                    "kind": "config.get",
                    "namespace": "harness.connections",
                    "present": True,
                    "revision": 3,
                    "document": {
                        "connections": [
                            {
                                "connectionId": "conn:one",
                                "protocol": "openai_chat",
                                "baseUrl": "https://api.example.invalid/v1",
                                "models": [{"id": "exact-model-a", "facts": {}}],
                            }
                        ],
                        "assistantModelRef": {
                            "connectionId": "conn:one",
                            "modelId": "exact-model-a",
                        },
                    },
                }
            return {
                "kind": "config.get",
                "namespace": "harness.execution",
                "present": True,
                "revision": 4,
                "document": {
                    "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/ws"},
                    "execTier": "workspace",
                    "approvalMode": "ask",
                },
            }
        if method == "runtime.describe":
            return {
                "kind": "runtime.describe",
                "workspaceRoot": "D:/fake/ws",
                "workspaceId": "ws:one",
                "approvalMode": "ask",
                "interpreterGrant": "workspace",
                "modelId": "exact-model-a",
                "modelAgreesWithConfiguration": True,
            }
        if method == "memory.query":
            # 真后端的语义（本仓量过）：不带 scope 只回跨项目那一段；工作区那一段要点名
            # workspaceId 才看得见。替身照这个语义回答，否则页面会被"一条查询当全库"蒙过去。
            scope = params.get("scope")
            if scope == "workspace":
                if params.get("workspaceId") != "ws:one":
                    return {"kind": "memoryQuery", "entries": [], "truncated": 0, "scopes": []}
                return {
                    "kind": "memoryQuery",
                    "entries": [
                        {
                            "id": "mem:2",
                            "scope": "workspace",
                            "scopeId": "ws:one",
                            "kind": "lesson",
                            "text": "这个工作区里 pytest -q 就够",
                            "status": "active",
                            "review": "fresh",
                            "revision": 1,
                            "origin": "observed_tool",
                            "pinned": False,
                            "observedAt": "2026-11-16T07:10:00.000Z",
                            "sourceRefs": [{"engine": "harness", "turnId": "t-9"}],
                        }
                    ],
                    "truncated": 0,
                    "scopes": ["workspace"],
                }
            return {
                "kind": "memoryQuery",
                "entries": [
                    {
                        "id": "mem:1",
                        "scope": "user",
                        "scopeId": "profile:one",
                        "kind": "fact",
                        "text": "这个仓库用 pytest 跑测试",
                        "status": "active",
                        "review": "fresh",
                        "revision": 2,
                        "origin": "explicit_user",
                        "pinned": False,
                        "observedAt": "2026-11-16T07:00:00.000Z",
                        "sourceRefs": [{"engine": "harness", "sessionId": "s-1"}],
                    }
                ],
                "truncated": 0,
                "scopes": ["user"],
            }
        raise AssertionError(f"unexpected method {method}")


class _Host(QWidget):
    """最小的"面板"：只提供 `_config_link()` 这条既有缝（`ModeChipMixin` 的同名方法）。

    `current_session_id()` 与面板上那个只读方法同名：人工核对的身份里有一维是**当前会话**，
    而这一维只有宿主知道。
    """

    def __init__(self, link=None, parent=None, session_id=""):
        super().__init__(parent)
        self.config = None
        self._link = link
        self.session_id = str(session_id or "")

    def _config_link(self):
        return self._link

    def current_session_id(self) -> str:
        return self.session_id


def _drawer(tmp_path, *, link=None, parent=None, session_id=""):
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = _cfg(tmp_path)
    host = _Host(link=link, parent=parent, session_id=session_id)
    drawer = AssistantSettingsDrawer(cfg, host)
    drawer.host = host
    return cfg, drawer, host


def _pages(window) -> list[str]:
    return [window.tabs.tabText(index) for index in range(window.tabs.count())]


def _assembled_window(drawer):
    """六页装配面（**不是**产品入口）：`ai_settings_entry.open_window` 在 W63 之后只剩
    工具/自测在用，产品路径是面板设置页里的页内宿主。这里用它，是因为本文件有一半用例
    钉的是"装配出来的六页长什么样"，与"用户从哪儿点进去"是两件事（后者由上一条用例钉住）。
    """
    from pet.assistant import ai_settings_entry

    window = ai_settings_entry.open_window(drawer, config=drawer.config)
    app.processEvents()
    return window


def _close_window(drawer) -> None:
    """收掉那份装配（幂等）。"""
    from pet.assistant import ai_settings_entry

    ai_settings_entry.close_window(drawer)


def _texts(widget) -> list[str]:
    return [
        str(child.text())
        for child in widget.findChildren(object)
        if child.metaObject().className() in {"QLabel", "QPushButton", "QTableWidgetItem"}
    ]


def add_model(window, model_id: str) -> str:
    """按**真实用户路径**给列表加一个模型：点「添加模型」→ 填 ID → 回车。

    B4 把模型页从"可编辑单下拉"换成列表之后，这里就是那个"手填兜底"入口；测试共用
    这一份，避免每个用例各自拼一遍控件路径（拼错一次就是一种假绿）。
    """
    window.model_list.reveal_add()
    window.model_list.add_edit.setText(str(model_id))
    window.model_list.add_edit.returnPressed.emit()
    return str(model_id)


# ---------------------------------------------------------------------------
# 0. 页内宿主（W63）：设置不许再额外弹窗
# ---------------------------------------------------------------------------


def _real_panel(tmp_path):
    """真面板（假 service，不联网）：这一条要量的是**面板这一页里**有什么。"""
    from pet.assistant import panel as panel_mod
    from tests.test_assistant_panel import _FakeService

    return panel_mod.AssistantPanel(_cfg(tmp_path), service=_FakeService())


def test_opening_settings_shows_every_category_in_the_panel_and_opens_no_window(
        tmp_path, monkeypatch):
    """点「设置」只进入页内宿主：四类导航对应页内正文，不再开窗。"""
    from pet.assistant import ai_settings_entry

    opened: list = []
    monkeypatch.setattr(ai_settings_entry, "open_window",
                        lambda *a, **kw: opened.append((a, kw)) or None)
    panel = _real_panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        panel.open_settings()
        for _ in range(4):
            app.processEvents()
        host = getattr(panel, "settings_host", None)
        assert host is not None, "设置页里没有页内设置宿主"
        assert panel.settings_page.isAncestorOf(host), "宿主不在设置页里"
        buttons = host.nav.findChildren(QPushButton, "assistant-settings-nav-item")
        # 这一份字面量是**许愿单**（不是从产品里读出来的），所以再加一条对账：产品真加了/
        # 删了分类，失败信息直接指向 `settings_host.CATEGORIES`，不用再猜是哪一处过期。
        from pet.assistant import settings_host as host_mod

        assert list(PRODUCT_CATEGORIES) == [
            (category.key, category.title) for category in host_mod.CATEGORIES], (
            "左列分类改了：同步 `PRODUCT_CATEGORIES`（这一份是期望，不是产品的回声）")
        assert [(button.category_key, button.text()) for button in buttons] == list(PRODUCT_CATEGORIES)
        assert all(button.isVisibleTo(panel) for button in buttons)
        window = host.ai_window()
        assert window is not None, "宿主没有装配页内正文"
        assert host.isAncestorOf(window) and not window.isWindow(), "正文不应是独立窗口"
        assert _pages(window) == EMBEDDED_PAGE_TITLES
        assert window.goal_widget is None
        assert window.tabs.tabBar().isHidden(), "页内宿主还留着正文自己的页签栏"
        assert opened == [], f"点设置仍然去开了独立窗口：{opened}"
    finally:
        panel.deleteLater()
        app.processEvents()


#: 页内右列在两档窗宽下真正拿到的宽度（W69 实测：940 → 474、860 → 394）。
TIER_SIZES = ((940, 680), (860, 580))

def test_the_five_categories_never_need_a_horizontal_scrollbar_in_the_panel_column(tmp_path):
    """两档窗宽 × 五个分类（含 2026-11-22 加的「鱼群」）：右列**一次**都不许出现横向滚动范围。

    缺陷现场（W63 之后到 W69 之前）：六页的自然最小宽被几条不换行的事实撑到 677px，
    而这一列在 940 窗下只有 482（实测 viewport 474），于是那一层挂了一条**按需**的横
    向滚动条——用户要横着拖才能读到右列。那只是权宜：一句话读不全不是"给条滚动条"
    能算完成的。W69 修的是根因（只读句换行、路径行省略、下拉不再按内容撑），判据因此
    回到最硬的一条：`horizontalScrollBar().maximum() == 0`，且策略是**关**。
    """
    from PySide6.QtCore import Qt

    panel = _real_panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        panel.open_settings()
        for _ in range(6):
            app.processEvents()
        host = panel.settings_host
        assert host is not None
        scroll = panel._aux_chrome["settings"]["scroll"]
        buttons = host.nav.findChildren(QPushButton, "assistant-settings-nav-item")
        assert [(button.category_key, button.text()) for button in buttons] == list(PRODUCT_CATEGORIES)
        seen: list[tuple] = []
        for width, height in TIER_SIZES:
            panel.resize(width, height)
            for _ in range(4):
                app.processEvents()
            for button in buttons:
                button.click()
                key = button.category_key
                assert host.current_category() == key
                for _ in range(3):
                    app.processEvents()
                bar = scroll.horizontalScrollBar()
                seen.append((width, key, bar.maximum(), scroll.viewport().width()))
                assert bar.maximum() == 0, (
                    f"{width}×{height} 的「{key}」页要横着拖才能读全："
                    f"range={bar.maximum()}，这一列只有 {scroll.viewport().width()}px，"
                    f"内容最小宽 {scroll.widget().minimumSizeHint().width()}px"
                    f"（逐档实测 {seen}）")
            assert scroll.horizontalScrollBarPolicy() == (
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff), (
                f"{width}px：那一列还挂着按需横滚（{scroll.horizontalScrollBarPolicy()}）")
    finally:
        panel.deleteLater()
        app.processEvents()


# ---------------------------------------------------------------------------
# 1. 入口（抽屉「高级」一层那一行）
# ---------------------------------------------------------------------------


def test_the_drawer_has_one_entry_to_the_embedded_model_settings(tmp_path):
    """入口是「工具」组里的一枚真按钮，通向页内「工具管理」二级页。

    B3 改写（原文钉"行说明为空 + `settingRow_assistant_ai_settings` 的 hint_label"）：
    规格 §1.5 给这一行配了逐字说明（`技能 N 个已启用、外部工具 M 台。进去逐条开关。`），
    所以判据从"说明为空"换成"说明就是那一句、计数从真表派生、按钮就是那两个既有定位点"。
    """
    from pet.assistant.settings_copy import ADVANCED_MANAGE_ACTION, ADVANCED_MANAGE_TITLE
    from pet.assistant.settings_rows import SettingsRow

    _cfg_only, drawer, _host = _drawer(tmp_path)
    try:
        button = drawer.findChild(object, "assistantAiSettingsBtn")
        assert button is not None, "助手设置里没有「工具管理」入口按钮"
        assert button.text() == ADVANCED_MANAGE_ACTION
        row = drawer.rows["assistant_ai_settings"]
        assert row is not None
        setting_row = drawer.findChild(SettingsRow, "settingRow_assistant_ai_settings")
        assert setting_row is not None
        assert setting_row.title_text == ADVANCED_MANAGE_TITLE
        assert "个已启用" in setting_row.desc_label.text()
        # 它在「工具」组里，且排在「旧引擎配方」之前
        assert drawer.groups[1].rows[0] is setting_row
    finally:
        drawer.deleteLater()


def test_the_entry_sits_in_the_advanced_page_next_to_the_other_open_entries(tmp_path):
    """B3 改写：高级已经是**一级页**，页内不再套一层折叠（§2.6 #33 删掉「更多」）。

    两条一次性入口（工具管理、旧数据迁移）仍在同一页里：前者在「工具」组常显，后者在
    「诊断与数据」组（整组默认收起，用户展开才看得见）。
    """
    _cfg_only, drawer, _host = _drawer(tmp_path)
    try:
        assert drawer.findChild(object, "assistantAdvancedToggle") is None, "「更多」折叠层已删除"
        assert drawer.rows["assistant_ai_settings"].isVisibleTo(drawer) is True
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer) is False
        drawer.groups[2].set_detail_open(True)
        app.processEvents()
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer) is True
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------------------
# 2. 点开之后：六页齐全、顺序是设计那一份（装配面；产品入口已是页内宿主）
# ---------------------------------------------------------------------------


def test_the_drawer_entry_switches_category_instead_of_opening_a_window(tmp_path, monkeypatch):
    """W63：入口那一枚按钮**只发一个信号**，一个窗口都不开。

    改前它接的是 `AssistantSettingsDrawer.open_ai_settings` → `open_window`，所以这条
    用例在改前必红（既没有 `ai_pages_requested` 这个信号，`open_window` 也真被调了一次）。
    现在面板把同一个信号接到页内宿主的「模型与连接」那一类：用户在**同一页**里换分类。
    """
    from pet.assistant import ai_settings_entry

    opened: list = []
    monkeypatch.setattr(ai_settings_entry, "open_window",
                        lambda *a, **kw: opened.append((a, kw)) or None)
    _cfg_only, drawer, _host = _drawer(tmp_path)
    seen: list = []
    drawer.ai_pages_requested.connect(lambda: seen.append("models"))
    try:
        drawer.findChild(object, "assistantAiSettingsBtn").click()
        app.processEvents()
        assert seen == ["models"], "点一次入口应恰好请求一次页内模型设置"
        assert opened == [], f"点了入口仍然开了独立窗口：{opened}"
    finally:
        drawer.deleteLater()


def test_the_six_page_assembly_still_carries_all_six_pages_in_order(tmp_path):
    """装配面还在（页内宿主与工具共用 `assemble`）：六页、顺序、窗名逐条不变。"""
    _cfg_only, drawer, host = _drawer(tmp_path, link=None)
    host._link = FakeConnection()
    try:
        window = _assembled_window(drawer)
        assert window.objectName() == "ai-settings-window"
        assert window.windowTitle() == "AI 与助手"
        assert _pages(window) == TOOL_PAGE_TITLES, _pages(window)
    finally:
        _close_window(drawer)
        drawer.deleteLater()


def test_the_window_assembly_is_reused_instead_of_stacked(tmp_path):
    """同一只宿主上装配两次拿到同一个对象（不建第二份六页）。"""
    _cfg_only, drawer, host = _drawer(tmp_path, link=None)
    host._link = FakeConnection()
    try:
        first = _assembled_window(drawer)
        assert first is not None
        assert _assembled_window(drawer) is first, "第二次装配又建了一份六页"
    finally:
        _close_window(drawer)
        drawer.deleteLater()


def test_without_a_live_connection_the_assembly_still_says_why(tmp_path):
    """引擎关着 / 没有接线时六页照常装配：六页都在，状态行说清"读不到设置"的原因。"""
    _cfg_only, drawer, _host = _drawer(tmp_path, link=None)
    try:
        window = _assembled_window(drawer)
        assert window is not None
        assert _pages(window) == TOOL_PAGE_TITLES
        status = window.status.text()
        assert status.strip(), "读不到设置时状态行是空的（那就是假装读到了）"
        assert "读不到设置" in status or "连不上" in status, status
    finally:
        _close_window(drawer)
        drawer.deleteLater()


# ---------------------------------------------------------------------------
# 3. 每页都看得见事实：来源 / 版本 / 启用状态 / 失败原因 / 当前模式（只读）
# ---------------------------------------------------------------------------


def test_the_pages_show_model_and_memory_without_internal_fields(tmp_path):
    _cfg_only, drawer, host = _drawer(tmp_path, link=None)
    host._link = FakeConnection()
    try:
        drawer.findChild(object, "assistantAiSettingsBtn").click()
        app.processEvents()
        window = _assembled_window(drawer)

        # 模型与连接：预设服务商不显示自定义协议；自定义才显示。
        window.provider_combo.setCurrentText("Gemini")
        assert not window.protocol_combo.isVisibleTo(window)
        window.provider_combo.setCurrentText("自定义")
        assert window.protocol_combo.isVisibleTo(window)
        # B4：模型清单改读列表行（页面上必须真的列着那一条连接里的模型）
        assert "exact-model-a" in window.model_list.models()
        assert not hasattr(window, "tier_label")

        # B5：记忆页是列表行（主行正文 + 次行 作用域·来源·时间），没有表头、没有列
        memory = window.memory_widget
        assert memory.rows_list.count() == 2, memory.rows_list.texts()
        metas = [row.meta_label.text() for row in memory.rows_list.rows]
        user_row = next(row for row in memory.rows_list.rows if "pytest" in row.text_label.text())
        assert "个人" in user_row.meta_label.text()
        workspace_row = next(
            row for row in memory.rows_list.rows if "pytest -q" in row.text_label.text())
        assert "这个工作区" in workspace_row.meta_label.text(), workspace_row.meta_label.text()
        assert all(text for text in metas), metas

        # 技能 / MCP：B6 起也是列表行（名称 + 次行 来源·版本·状态），不再有表头。
        # 判据：两页都用行结构、**一页都不再有 QTableWidget**，且每一条画出来的行都
        # 真的带着事实（次行或悬停，不会是只有一个名字的壳）。
        from PySide6.QtWidgets import QTableWidget

        for page_widget, label in ((window.skills_widget, "技能"), (window.mcp_widget, "MCP")):
            assert page_widget.list_rows.widget.objectName() == "assistant-capability-list"
            assert not page_widget.widget.findChildren(QTableWidget), f"{label}页还在用表格"
            for row in page_widget.list_rows.rows:
                assert row.title_label.text()
                assert row.meta_label.text() or row.widget.toolTip(),                     f"{label}页有一行只有名字、没有任何事实"
    finally:
        _close_window(drawer)
        drawer.deleteLater()


def test_the_memory_page_reports_a_missing_service_instead_of_an_empty_table(tmp_path):
    """"这个后端没有记忆"与"记忆是空的"不许长得一样（§16.2 的读侧口径）。"""
    from pet.assistant.memory_page import MemoryPage

    class NoMemory:
        def call(self, method, params=None):
            raise RuntimeError("-32601 method_not_found: this backend does not serve memory")

    page = MemoryPage(NoMemory())
    page.load()
    assert page.rows() == []
    problem = page.problem()
    assert problem, "读不到记忆时一行说明都没有"
    assert "记忆" in problem, problem


def test_a_memory_row_carries_its_source_status_and_revision():
    from pet.assistant.memory_page import MemoryPage

    page = MemoryPage(FakeConnection())
    page.load()
    assert page.problem() == ""
    by_id = {row.id: row for row in page.rows()}
    row = by_id["mem:1"]
    assert row.text.startswith("这个仓库")
    assert row.scope == "user"
    assert row.origin == "explicit_user"
    assert row.status == "active"
    assert row.revision == 2
    assert row.observed_at.startswith("2026-11-16")
    assert row.source_text() and "harness" in row.source_text()
    # 工作区那一段也读到了（要按服务端报的 id 点名才看得见）
    assert by_id["mem:2"].scope == "workspace"
    assert page.workspace_note() == ""


def test_the_page_names_the_workspace_it_could_not_list():
    """服务端报不出工作区 id 时：**说明这一段没有列**，而不是假装看过了。"""
    from pet.assistant.memory_page import MemoryPage

    class NoWorkspaceId(FakeConnection):
        @staticmethod
        def _default(method, params):
            if method == "runtime.describe":
                return {"kind": "runtime.describe", "workspaceRoot": "D:/fake/ws",
                        "workspaceId": "", "interpreterGrant": "workspace"}
            return FakeConnection._default(method, params)

    page = MemoryPage(NoWorkspaceId())
    page.load()
    assert page.problem() == ""
    assert [row.id for row in page.rows()] == ["mem:1"], "跨项目那一段照旧要看得到"
    note = page.workspace_note()
    assert note and "工作区" in note, note
    assert note in page.describe(), page.describe()


def test_one_query_without_a_scope_is_not_the_whole_library():
    """真后端语义：不带 scope 的查询只回跨项目那一段——本条钉"页面没有拿它冒充全库"。"""
    from pet.assistant.memory_page import MemoryPage

    connection = FakeConnection()
    page = MemoryPage(connection)
    page.load()
    scopes = [params.get("scope") for method, params in connection.calls
              if method == "memory.query"]
    assert scopes == ["user", "workspace"], scopes
    assert len(page.rows()) == 2


# ---------------------------------------------------------------------------
# 3b. 后台目标的人工核对：窗口这一侧真的把身份注入进去了
# ---------------------------------------------------------------------------

#: `pet_kernel::canonical::is_digest` 认的形状。
WORLD_DIGEST = "sha256:" + "a" * 64

#: 判据行自带的回合（`goals/rpc.rs::uncovered_facts` 把 `last_turn_id` 与 `attempt` 成对折进去）。
JUDGED_TURN = "turn:judged-2"

#: 人工判据的 id 形状与 `goal_page.GoalPage.create` 造出来的一致。
MANUAL_ID = "manual:acceptance-1"


#: 「没给这个参数」的哨兵：`hello=None` 是**有意义**的一格（还没握过手）。
_UNSET = object()


class _Hello:
    """`HarnessClient.hello` 里身份那一半（`HelloResult` 的 `profileId`/`instanceId`/epoch）。"""

    def __init__(self, *, profile_id="profile:local", instance_id="instance:one",
                 instance_epoch=3):
        self.profile_id = profile_id
        self.instance_id = instance_id
        self.instance_epoch = instance_epoch


class _IdentityClient:
    """只会报 `hello` 的那个客户端：身份三件事在它身上，别的都在连接上。

    `hello=None` = 还没握过手（`HarnessClient.hello` 在 `start()` 之前就是 None）。
    """

    def __init__(self, hello=_UNSET):
        self.hello = _Hello() if hello is _UNSET else hello


class AttestConnection(FakeConnection):
    """一条既能读配置、又服务 `goal.*`、还报 `hello` 的连接（`HarnessConfigLink` 的形状）。"""

    def __init__(self, *, goals=(), client=None, hello=_UNSET):
        super().__init__()
        self.goals = list(goals)
        self._client = client if client is not None else _IdentityClient(hello)

    def client(self):
        return self._client

    def call(self, method, params=None):
        if method == "goal.list":
            self.calls.append((method, dict(params or {})))
            return {"kind": "goal.list", "goals": list(self.goals)}
        if method == "goal.attestManual":
            self.calls.append((method, dict(params or {})))
            return {"kind": "goal.attestManual", "accepted": True,
                    "status": "waiting_user", "revision": 3}
        return super().call(method, params)


def goal_card():
    """一张带人工判据的目标卡：四个事实都在判据行上（引擎已经折好了）。"""
    criterion = {
        "id": MANUAL_ID,
        "statement": "报告第 3 节的数字与源表一致",
        "required": True,
        "kind": "manual",
        "evidence": {},
        "independence": "user_attested",
        "attempt": 2,
        "turnId": JUDGED_TURN,
        "workspaceDigest": WORLD_DIGEST,
    }
    return {
        "goalId": "goal:attest",
        "revision": 2,
        "objective": "把报告写完",
        "status": "waiting_user",
        "decision": "ask_user",
        "nextAction": "ask_user",
        "uncovered": [MANUAL_ID],
        "completionProposals": 0,
        "budgetSpent": {"continuations": 0, "workRequests": 1, "activeMs": 1000},
        "budget": {"maxContinuations": 20, "maxWorkRequests": 100,
                   "maxActiveMs": 1_800_000},
        "workspaceDigest": WORLD_DIGEST,
        "uncoveredFacts": [{"criterionId": MANUAL_ID, "attempt": 2,
                            "turnId": JUDGED_TURN, "workspaceDigest": WORLD_DIGEST}],
        "evidence": [],
        "acceptance": {"mode": "all", "criteria": [criterion]},
    }


def _open_window(drawer):
    drawer.findChild(object, "assistantAiSettingsBtn").click()
    app.processEvents()
    return _assembled_window(drawer)


def _attest_rows(window):
    """窗口里那条判据的行：说明框、按钮、参数那一行。"""
    from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

    from pet.assistant import goal_page

    note = window.goal_widget.widget.findChildren(
        QLineEdit, goal_page.ATTEST_NOTE_OBJECT_NAME)
    button = window.goal_widget.widget.findChildren(
        QPushButton, goal_page.ATTEST_BUTTON_OBJECT_NAME)
    params = window.goal_widget.widget.findChildren(
        QLabel, goal_page.ATTEST_PARAMS_OBJECT_NAME)
    return note, button, params


def test_the_window_hands_the_goal_page_the_identity_it_reads_off_the_connection(tmp_path):
    """四个事实 + 一条活连接 ⇒ 窗口里按下去必须真的发出**一次** `goal.attestManual`。

    这条钉的正是原来断掉的那一格：判据层的判定与措辞早都写好了（`goal_attest`），
    卡片也把 `attempt`/`turnId`/`workspaceDigest` 折在判据行上，可是产品那一处
    `ai_settings_entry.extra_pages` 构造 `GoalPage(connection)` 时没给身份来源，于是
    「我已核对」永远只会说"现在还不能核对"。身份只能从**这条连接**读：`hello` 报的
    profile / instance / epoch，加上产品唯一的线上后端与当前会话。
    """
    from pet.assistant import harness_session as session_mod

    _cfg_only, drawer, host = _drawer(tmp_path, session_id="sess-abc")
    host._link = AttestConnection(goals=[goal_card()])
    try:
        window = _open_window(drawer)
        note, button, params = _attest_rows(window)
        assert len(note) == 1 and len(button) == 1, "卡片上要有那条核对入口"
        assert note[0].isEnabled() is True, params[0].text()
        note[0].setText("报告第 3 节和源表逐行核过")
        assert button[0].isEnabled() is True, "四个事实齐了、身份也齐了，就该能按"
        button[0].click()
        app.processEvents()

        sent = [payload for method, payload in host._link.calls
                if method == "goal.attestManual"]
        assert len(sent) == 1, f"按下去必须真的发一次（发了 {len(sent)} 次）"
        identity = sent[0]["identity"]
        assert identity["profileId"] == "profile:local"
        assert identity["instanceId"] == "instance:one"
        assert identity["instanceEpoch"] == 3
        assert identity["backendId"] == "backend:local-harness", "产品唯一的线上后端"
        assert identity["turnId"] == JUDGED_TURN, "回合取判据行那一个，不是「现在这一轮」"
        assert sent[0]["workspaceDigest"] == WORLD_DIGEST
        assert sent[0]["attempt"] == 2
        assert identity["sessionId"] == session_mod.session_token("sess-abc"), (
            "会话那一维是当前会话的线上写法："
            f"{identity['sessionId']!r}"
        )
        assert identity["branchId"] == session_mod.BRANCH_DEFAULT

        # 措辞：记下来的是这个人的话，不是机器验证。
        reason = window.goal_widget.page.last_reason()
        assert "user_attested" in reason, reason
        for claim in ("已验证", "已完成", "验证通过"):
            assert claim not in reason, reason
        for text in _texts(window.goal_widget.widget):
            for claim in ("已验证", "已完成"):
                assert claim not in text, f"界面不许说「{claim}」：{text!r}"
    finally:
        _close_window(drawer)
        drawer.deleteLater()


def test_without_the_current_session_the_row_names_sessionid_and_sends_nothing(tmp_path):
    """缺那一维就点名它、并且一个字节都不发：不拿空串散列出一个看着合法的会话。"""
    _cfg_only, drawer, host = _drawer(tmp_path, session_id="")
    host._link = AttestConnection(goals=[goal_card()])
    try:
        window = _open_window(drawer)
        note, button, params = _attest_rows(window)
        text = params[0].text()
        assert "现在还不能核对" in text, text
        assert "缺 identity 里的 sessionId" in text, text
        assert note[0].isEnabled() is False
        assert button[0].isEnabled() is False
        assert [m for m, _p in host._link.calls if m == "goal.attestManual"] == []
    finally:
        _close_window(drawer)
        drawer.deleteLater()


def test_a_connection_without_a_hello_names_the_instance_facts_it_cannot_read(tmp_path):
    """连接还没握过手（`hello` 为空）：profile / instance / epoch 三维一起点名，不许编。"""
    _cfg_only, drawer, host = _drawer(tmp_path, session_id="sess-abc")
    host._link = AttestConnection(goals=[goal_card()], client=_IdentityClient(hello=None))
    try:
        window = _open_window(drawer)
        _note, button, params = _attest_rows(window)
        text = params[0].text()
        for gap in ("profileId", "instanceId", "instanceEpoch"):
            assert gap in text, f"{gap} 读不到就要点名：{text!r}"
        assert button[0].isEnabled() is False
        assert [m for m, _p in host._link.calls if m == "goal.attestManual"] == []
    finally:
        _close_window(drawer)
        drawer.deleteLater()


# ---------------------------------------------------------------------------
# 4. 真链路：打开窗口 → 改配置 → 保存 → 下一回合生效
# ---------------------------------------------------------------------------

from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    drain_until,
    harness_binary,
    isolated,
    write_script,
)

requires_harness = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness is not built on this machine"
)


def _one_turn(panel, text: str):
    """在面板这条真接线上跑一个回合，返回这一轮的投影读数（`lane.last_view`）。"""
    import time as _time

    from pet.assistant import harness_lane as lane_mod

    lane = lane_mod.lane_for(panel)
    assert lane is not None, "面板没有建出 Harness 接线"
    panel.set_input_text(text)
    panel.send_message()
    started = _time.monotonic()
    while panel._busy and _time.monotonic() - started < 240.0:
        app.processEvents()
        _time.sleep(0.02)
    assert not panel._busy, f"回合没有收口：{panel.state_text()}"
    view = lane.last_view
    assert view is not None, "这一轮没有留下投影（终态没到）"
    return view


def _remember_memory(link) -> str:
    """经**这条真连接**写一条跨项目记忆；返回 **"" = 真的写进去了**，否则是没写进去的原因。

    记忆页的用例需要一条既有记忆才谈得上"看见了什么"，可是新 store 里一条都没有。
    有一条合法情形会返回原因：**这台构建不服务记忆**（老 release 答 -32601）——那时页面
    该由 `problem()` 说出原因，用例按那条断言。别的失败一律照抛：把"写失败"悄悄当成
    "这个后端没有记忆"就是把一条真故障读成一句版本说明。
    """
    from pet.chat.memory_client import (
        HarnessMemoryService,
        MemoryDraft,
        MemoryServiceUnavailable,
    )

    try:
        reply = HarnessMemoryService(link).mutate(
            operation="add",
            draft=MemoryDraft(
                scope="user", scope_id="user-profile", kind="fact",
                text=MEMORY_TEXT, origin="explicit_user"))
    except MemoryServiceUnavailable as error:
        return str(error)
    assert reply.outcome in ("applied", "merged", "replayed"), reply
    return ""


@requires_harness
def test_a_save_from_the_settings_page_changes_the_next_turn(tmp_path):
    """设置页里的一次保存 → 同一台 serve 的下一回合按新文档跑（不重启、不重发）。

    链条：助手设置抽屉的入口 → **同一页**里的「模型与连接」分类（真 RPC 连接，W63 起
    不再开独立窗口）→ 保存 `harness.execution`
    → 下一回合的 dispatch 读同一份文档。对照是**同一个 serve、同一个脚本**：
    保存前那一轮 `exec.run` 真的跑，保存后那一轮被文档里的 `disabledTools` 拦下。
    这里直接编辑文档草稿，验证保存能把界面尚未提供编辑器的 `disabledTools` 送到执行层。
    """
    from pet.assistant import ai_settings_entry
    from pet.assistant import harness_session as session_mod
    from pet.assistant import panel as asst_panel

    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        marker = workspace / "ran.txt"
        python_body = f"open({str(marker)!r}, 'w').write('ran')"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "exec.run",
                            "arguments": {"program": "python",
                                          "args": ["-c", python_body]}}],
             "finishReason": "tool_use"},
            {"text": "done", "finishReason": "stop"},
        ])
        cfg = Config(base=tmp_path / "config-root")
        cfg.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        cfg.set("assistant_harness_script", str(script))
        cfg.set("assistant_harness_approval", "allow")
        cfg.set("assistant_harness_root", str(tmp_path / "harness-store"))
        cfg.set("chat_agent_write_root", str(workspace))
        cfg.set("assistant_harness_verify", "off")
        cfg.set(session_mod.EXEC_TIER_CONFIG_KEY, "workspace")
        assert cfg.save() is True

        class _FakeService:
            def __init__(self):
                self.sent = []

            def send(self, *args, **kwargs):  # pragma: no cover - Harness 开着时不该走这里
                self.sent.append((args, kwargs))
                raise AssertionError("Harness 引擎开着时不该走进程内 provider")

        panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
        try:
            panel.show()
            app.processEvents()

            # ① 保存前：这一轮真的跑了命令（工作区协作档，解释器可用）
            before = _one_turn(panel, "run the check")
            assert marker.exists(), f"第一个回合没跑起来：{before.terminal_state}"
            assert marker.read_text(encoding="utf-8") == "ran"
            marker.unlink()

            # ② 从抽屉入口切到页内模型分类（真 RPC 连接，来自面板既有接线）
            panel.open_settings()
            app.processEvents()
            drawer = panel.settings_drawer
            app.processEvents()

            # ②a 先造前置数据：这条作业的 store 是新的，里面本来一条记忆都没有。
            #     而"读成功且真的没有条目"不是产品缺陷——那是空态，`describe()` 会说清
            #     「记忆还没有」；留着它只会让 ②b 变成一句空话。所以这里经**同一条真
            #     连接**写一条跨项目记忆（链路与记忆页读的那条完全相同：抽屉那份接线）。
            link = ai_settings_entry.link_for(drawer)
            assert link is not None, "抽屉拿不到面板那条真连接"
            not_written = _remember_memory(link)

            # 直接切换到模型分类，不经过点击按钮
            panel.settings_host.select('models')
            app.processEvents()
            assert panel.settings_host.current_category() == "models", (
                panel.settings_host.current_category())
            window = panel.settings_host.ai_window()
            assert window is not None, "宿主没有装配页内正文"
            assert _pages(window) == EMBEDDED_PAGE_TITLES, _pages(window)

            # ②b 记忆页对着**真后端**要么给出条目、要么给出原因——不许静默空表。
            #     （这台机器上的 release 二进制可能早于记忆 RPC；两种情况都必须是"说实话"。）
            panel.settings_host.select("memory")
            app.processEvents()
            assert window.tabs.tabText(window.tabs.currentIndex()) == "记忆"
            memory_page = window.memory_widget.page
            assert memory_page.loaded(), "记忆页打开时没有读一次"
            assert memory_page.rows() or memory_page.problem(), (
                "记忆页既没有条目也没有原因：这就是画了一份空白当默认")
            if not_written:
                # 这条真后端不服务记忆：那它必须把这件事说成一句人话，而不是空表。
                assert memory_page.problem().strip(), (
                    f"这一侧写不进记忆（{not_written}），页面却既没有条目也没给原因")
            else:
                assert any(row.text == MEMORY_TEXT for row in memory_page.rows()), (
                    "刚写进去的那一条没出现在页面上："
                    + repr([row.text for row in memory_page.rows()]))
            assert memory_page.describe().strip()

            # ③ 直接改文档草稿；下一步验证禁用项是否到达 dispatch。
            panel.settings_host.select("exec")
            assert window.tabs.tabText(window.tabs.currentIndex()) == "对话偏好"
            draft = window._drafts["harness.execution"]
            draft.document = dict(draft.document)
            draft.document["disabledTools"] = ["exec.run"]
            draft.document["approvalMode"] = "allow"
            window._on_save("harness.execution")
            app.processEvents()
            status = window.status.text()
            assert "已保存" in status, f"保存没有回执：{status}"
            assert "生效" in status, f"保存成功但没说什么时候生效：{status}"

            # ④ 保存落到服务端：同一台 serve 的 runtime.describe 立刻读到，而且
            #    文档里的禁用名真的进了这一轮的声明表（`withheldTools` 带 layer-A 规则码）。
            link = ai_settings_entry.link_for(drawer)
            assert link is not None
            described = link.describe()
            assert described["approvalMode"] == "allow", described
            document, revision = link.execution()
            assert document.get("disabledTools") == ["exec.run"], document
            assert revision >= 1
            withheld = [row for row in described.get("withheldTools") or []
                        if row.get("name") == "exec.run"]
            assert withheld, (
                "文档里的禁用名没有到达声明表："
                + json.dumps(described, ensure_ascii=False)[:600])
            assert str(withheld[0].get("reason", "")).startswith("HG-U-"), withheld[0]
            assert "exec.run" not in (described.get("offeredTools") or [])

            # ⑤ 下一回合：同一台 serve、同一个脚本，`exec.run` 这次被文档拦下
            after = _one_turn(panel, "run the check again")
            assert not marker.exists(), (
                "保存后的下一回合仍然跑了命令（文档没到达 dispatch）："
                + f"terminal={after.terminal_state}")
        finally:
            try:
                _close_window(drawer)
            except Exception:  # noqa: BLE001 - 收尾不许掩盖真红
                pass
            from pet.assistant import harness_lane as lane_mod

            lane_mod.close_lane(panel)
            panel.deleteLater()
            app.processEvents()
