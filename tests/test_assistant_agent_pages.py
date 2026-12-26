# -*- coding: utf-8 -*-
"""W15-D4 · 两页产品面的入口：技能页与 MCP 页真的被装出来了，而且默认什么都不声明。

这一层只钉三件事：

1. **页面装得出来，且不需要 Harness 在跑。** 技能目录与服务器清单是本地文件；只有
   「测试连接」才会去连一次。
2. **默认一个字节都不加。** 没有记录时 `host_tools_declaration(config)` 里没有 `skills`
   也没有 `mcp` 两个键——子进程环境与接线之前逐字节一致。
3. **两个页面能进「AI 与助手」窗口。** `AiSettingsWindow(extra_pages=...)` 是那条缝：
   窗口原来两页不动，多出来的页按顺序接上（`panel.py` 一行都没动）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pet.assistant import agent_pages, harness_session, mcp_settings, skill_catalog
from pet.config import Config


def _cfg(tmp_path) -> Config:
    return Config(base=tmp_path / "config-root")


class _FakeLink:
    """一条答得出空设置的服务端连接：窗口要能装起来，就够了。"""

    def call(self, method, params):  # noqa: ANN001 - 与 AiSettingsClient 的接缝同形
        if method == "config.schema":
            return {
                "protocols": ["openai_chat"],
                "namespaces": [
                    {"id": "harness.connections", "fields": []},
                    {"id": "harness.execution", "fields": []},
                ],
                "execTiers": ["read-only", "workspace", "host-auto"],
                "approvalModes": ["ask", "allow", "deny"],
                "activationValues": ["applied", "next_turn", "restart_required"],
            }
        if method == "config.get":
            return {"kind": "config.get", "present": False, "revision": 0}
        if method == "runtime.describe":
            return {"workspaceRoot": "", "offeredTools": []}
        raise AssertionError(f"the window asked for {method}, which this fake does not answer")


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


# --------------------------------------------------------------- 声明
def test_the_default_declaration_adds_nothing(tmp_path):
    config = _cfg(tmp_path)
    declaration = harness_session.host_tools_declaration(config)
    assert "mcp" not in declaration
    if "skills" in declaration:
        assert [s["kind"] for s in declaration["skills"]["sources"]] == ["bundled"]
        assert declaration["skills"]["disabled"] == []


def test_a_user_skill_and_a_disabled_one_reach_the_declaration(tmp_path):
    config = _cfg(tmp_path)
    catalog = agent_pages.catalog_for(config)
    user_root = agent_pages.state_dir(config) / "skills"
    folder = user_root / "mine"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: mine\ndescription: 我自己装的\n---\n正文\n", encoding="utf-8"
    )
    assert catalog.set_enabled("mine", False) is None
    declaration = harness_session.host_tools_declaration(config)
    assert declaration["skills"]["disabled"] == ["mine"]
    kinds = [source["kind"] for source in declaration["skills"]["sources"]]
    assert "user" in kinds, declaration["skills"]


def test_the_page_and_the_harness_share_one_switch_file(tmp_path):
    """一处真源（W45-SKILLS-LANE）：页面写的文件就是交给 Harness 的 `stateFile`。

    这条钉的是"同一份状态"，不是"两份状态各说各话"：页面关掉一个技能 → 同一个文件变了 →
    声明里带着那个文件与那份列表；反过来，那份文件被改了（模型侧 `skill.update` 就是写它），
    页面下一次扫描读到的也是改后的答案。`FEIYU-T0-AGENT-DESIGN.md` §15.6 #11 要求技能启停
    只有一处真源，这条就是那个要求的机器判据。
    """
    config = _cfg(tmp_path)
    catalog = agent_pages.catalog_for(config)
    folder = agent_pages.state_dir(config) / "skills" / "mine"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: mine\ndescription: 我自己装的\n---\n正文\n", encoding="utf-8"
    )
    store = agent_pages.state_dir(config) / "skills.json"
    assert catalog.set_enabled("mine", False) is None
    declaration = harness_session.host_tools_declaration(config)
    assert declaration["skills"]["stateFile"] == str(store), declaration["skills"]
    assert declaration["skills"]["disabled"] == ["mine"], declaration["skills"]
    assert json.loads(store.read_text(encoding="utf-8"))["disabled"] == ["mine"]
    # 另一边（Rust 的 skill.update，写同一个文件）改完之后，页面重扫看到的是同一个答案。
    store.write_text(
        json.dumps({"version": 1, "disabled": []}, ensure_ascii=False), encoding="utf-8"
    )
    assert catalog.disabled() == [], "页面必须读那一份文件，而不是自己另记一份"
    assert agent_pages.catalog_for(config).rows()[0].status == "ready"


def test_a_workspace_only_skill_uses_the_shared_file_before_the_first_toggle(tmp_path, monkeypatch):
    config = _cfg(tmp_path)
    monkeypatch.setattr(harness_session, "__file__", str(tmp_path / "pet/assistant/harness_session.py"))
    workspace = tmp_path / "workspace"
    (workspace / ".agents" / "skills").mkdir(parents=True)
    env = harness_session.host_tools_env(config, workspace=workspace)
    skills = json.loads(env[harness_session.HOST_TOOLS_ENV])["skills"]
    assert skills == {"sources": [], "disabled": [], "stateFile": str(agent_pages.catalog_for(config).store_path)}


def test_a_corrupt_skill_state_reaches_the_harness_as_a_file_not_an_empty_list(tmp_path):
    config = _cfg(tmp_path)
    store = agent_pages.catalog_for(config).store_path
    store.parent.mkdir(parents=True)
    store.write_bytes(b"\xff")
    skills = harness_session.host_tools_declaration(config)["skills"]
    assert skills["stateFile"] == str(store)
    assert "disabled" not in skills


def test_declared_servers_reach_the_declaration_and_stay_off_by_default(tmp_path):
    config = _cfg(tmp_path)
    settings = agent_pages.settings_for(config)
    assert settings.upsert(mcp_settings.new_record(
        "fix", "Fix", {"kind": "stdio", "command": ["python", "server.py"]}
    )) is None
    declaration = harness_session.host_tools_declaration(config)
    assert declaration["mcp"]["servers"][0]["serverId"] == "fix"
    assert declaration["mcp"]["servers"][0]["enabled"] is False


# --------------------------------------------------------------- 页面
def test_the_two_pages_are_assembled(tmp_path, qapp):
    config = _cfg(tmp_path)
    pages = dict(agent_pages.extra_pages(config))
    assert set(pages) == {agent_pages.SKILLS_TAB_TITLE, agent_pages.MCP_TAB_TITLE}
    skills = pages[agent_pages.SKILLS_TAB_TITLE]
    assert isinstance(skills.page, skill_catalog.SkillsPage)
    mcp = pages[agent_pages.MCP_TAB_TITLE]
    assert isinstance(mcp.page, mcp_settings.McpPage)
    # 两个控件都真的装起来了（不是 None 占位）。
    assert skills.widget is not None and mcp.widget is not None


def test_a_catalog_with_a_skill_renders_a_row(tmp_path, qapp):
    config = _cfg(tmp_path)
    folder = agent_pages.state_dir(config) / "skills" / "mine"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: mine\ndescription: 我的技能\nversion: 3.0\n---\n正文\n",
        encoding="utf-8",
    )
    widgets = dict(agent_pages.extra_pages(config))
    skills = widgets[agent_pages.SKILLS_TAB_TITLE]
    # B6：一行一个 widget（名称 + 次行 来源·版本·状态），没有表格
    texts = skills.list_rows.texts()
    assert "mine" in texts
    mine_row = skills.list_rows.rows[texts.index("mine")]
    meta = mine_row.meta_label.text() or mine_row.widget.toolTip()
    assert "user" in meta and "3.0" in meta, meta


def test_the_window_takes_the_pages_from_the_seam(tmp_path, qapp):
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient

    config = _cfg(tmp_path)
    # A client with no live connection: this test is about the seam the pages come in
    # through, not about reading a document.
    client = AiSettingsClient(connection=_FakeLink())
    pages = agent_pages.extra_pages(config)
    window = AiSettingsWindow(client, extra_pages=pages)
    window.show()
    titles = [window.tabs.tabText(index) for index in range(window.tabs.count())]
    assert titles[:2] == ["模型与连接", "对话偏好"]
    assert titles[2:] == [agent_pages.SKILLS_TAB_TITLE, agent_pages.MCP_TAB_TITLE]
    for index, (_, widget) in enumerate(pages, start=2):
        window.tabs.setCurrentIndex(index)
        assert window.tabs.currentWidget() is widget.widget
        assert widget.widget.isVisibleTo(window)
    window.close()


def test_the_window_without_extra_pages_is_what_it_was(tmp_path, qapp):
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient

    config = _cfg(tmp_path)
    window = AiSettingsWindow(AiSettingsClient(connection=_FakeLink()))
    assert window.tabs.count() == 2
    assert window.extra_pages == []
    window.close()
