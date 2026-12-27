# -*- coding: utf-8 -*-
"""会话落盘工作区与侧栏按工作区分区回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QListWidgetItem  # noqa: E402

from pet.assistant import chrome as chrome_mod  # noqa: E402
from pet.assistant import harness_sessions as hs_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import sidebar as sidebar_mod  # noqa: E402
from pet.chat.models import ChatMessage, ChatSession  # noqa: E402
from pet.chat.session_store import SessionMeta, SessionStore  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_chat_session_and_sidecar_roundtrip_workspace(tmp_path):
    store = SessionStore(str(tmp_path))
    ws = str(tmp_path / "proj-alpha")
    s = asst_session.new_session(Config(base=tmp_path), workspace=ws)
    s.messages.append(ChatMessage("user", "hello"))
    assert store.save(s) is True
    assert store.flush(timeout=5.0) is True

    loaded = store.load(s.session_id, asst_session.character_id())
    assert loaded is not None
    assert loaded.workspace == ws

    metas = store.list_meta(asst_session.character_id())
    assert len(metas) == 1
    assert metas[0].workspace == ws


def test_legacy_session_and_sidecar_without_workspace_stay_valid(tmp_path):
    store = SessionStore(str(tmp_path))
    s = ChatSession.create(asst_session.character_id(), "", "")
    s.messages.append(ChatMessage("user", "legacy"))
    assert store.save(s) is True
    assert store.flush(timeout=5.0) is True

    raw = (tmp_path / "sessions" / asst_session.character_id() / f"{s.session_id}.json").read_text(encoding="utf-8")
    assert "workspace" not in json.loads(raw)

    metas = store.list_meta(asst_session.character_id())
    assert len(metas) == 1
    assert metas[0].workspace == ""


def test_harness_session_index_persists_workspace(tmp_path):
    cfg = Config(base=tmp_path)
    ws = str(tmp_path / "repo-beta")
    hs_mod.note_session(cfg, "session:w1", title="重构侧栏", workspace=ws)
    metas = hs_mod.list_sessions(cfg)
    assert len(metas) == 1
    assert metas[0].workspace == ws
    assert metas[0].as_dict()["workspace"] == ws


def test_group_sessions_for_rail_partitions_by_workspace_and_disambiguates(tmp_path):
    ws_desktop = str(tmp_path / "Desktop")
    ws_a = str(tmp_path / "team-a" / "app")
    ws_b = str(tmp_path / "team-b" / "app")
    metas = [
        SessionMeta("s1", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T05:00:00Z", preview="b", workspace=ws_b),
        SessionMeta("s2", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T04:00:00Z", preview="desk", workspace=ws_desktop),
        SessionMeta("s3", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T03:00:00Z", preview="a", workspace=ws_a),
        SessionMeta("s4", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T02:00:00Z", preview="old", workspace=""),
    ]
    groups = sidebar_mod.group_sessions_for_rail(metas, current_workspace=ws_desktop)
    names = [name for name, _ in groups]
    assert names == ["桌面", "team-b/app", "team-a/app", "其他对话"]
    assert [m.session_id for m in groups[0][1]] == ["s2"]
    assert [m.session_id for m in groups[3][1]] == ["s4"]


def test_panel_new_session_and_rail_render_workspace_groups(tmp_path):
    ws_one = tmp_path / "proj-one"
    ws_two = tmp_path / "proj-two"
    ws_one.mkdir()
    ws_two.mkdir()
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_root", str(ws_one))
        cfg.save()
        panel.new_session()
        assert Path(panel.session.workspace) == ws_one

        panel._session_metas = [
            SessionMeta("s2", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T05:00:00Z", preview="two", workspace=str(ws_two)),
            SessionMeta("s1", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T04:00:00Z", preview="one", workspace=str(ws_one)),
        ]
        panel._rebuild_session_rows()
        _pump_deferred()
        groups = [
            str(panel.session_list.item(r).data(chrome_mod.GROUP_ROLE) or "")
            for r in range(panel.session_list.count())
            if panel.session_list.item(r).data(chrome_mod.GROUP_ROLE)
        ]
        assert groups == ["proj-one", "proj-two"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_single_workspace_group_keeps_a_visible_header(tmp_path):
    """即便只有一个工作区，会话也应显示归属组头。"""
    ws_one = tmp_path / "proj-one"
    ws_one.mkdir()
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel._session_metas = [
            SessionMeta("s1", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T05:00:00Z",
                        preview="one", workspace=str(ws_one)),
            SessionMeta("s2", "assistant", "2026-11-25T01:00:00Z", "2026-11-25T04:00:00Z",
                        preview="one-b", workspace=str(ws_one)),
        ]
        panel._rebuild_session_rows()
        _pump_deferred()
        rows = [panel.session_list.item(r) for r in range(panel.session_list.count())]
        assert len(rows) == 3, "工作区标签加两条会话"
        assert rows[0].data(chrome_mod.GROUP_ROLE) == "proj-one"
        assert rows[0].text() == "proj-one"
        assert [rows[i].data(chrome_mod.GROUP_ROLE) for i in (1, 2)] == [None, None]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_clicking_a_group_header_reports_that_group():
    """组头可点：侧栏只把这一下转成信号（切工作区归面板，侧栏不造第二条导航）。

    组头行与面板插进去的那一行同构（`GROUP_ROLE` 有值 + `NoItemFlags`）：不可选中、
    不挂行内按钮，但 Qt 照样为它发 `itemClicked`——所以这条转义是活的，不是死代码。
    """
    sidebar = sidebar_mod.AssistantSidebar()
    try:
        header = QListWidgetItem("proj-one")
        header.setData(chrome_mod.GROUP_ROLE, "proj-one")
        # 2026-11-25：信号报的是**路径**（`GROUP_PATH_ROLE`），不是组名——组名会被消歧改写、
        # 空工作区会并成「其他对话」，只有成员身上那一格能拿去切工作区。
        header.setData(chrome_mod.GROUP_PATH_ROLE, "C:/proj-one")
        header.setFlags(Qt.ItemFlag.NoItemFlags)
        sidebar.session_list.addItem(header)
        session = QListWidgetItem("一条会话")
        sidebar.session_list.addItem(session)
        sidebar.show()
        _pump_deferred()

        seen: list[str] = []
        sidebar.workspace_group_activated.connect(seen.append)
        click = Qt.MouseButton.LeftButton
        QTest.mouseClick(sidebar.session_list.viewport(), click,
                         Qt.KeyboardModifier.NoModifier,
                         sidebar.session_list.visualItemRect(session).center())
        app.processEvents()
        assert seen == [], "会话行不是组头，点它不许报工作区"

        QTest.mouseClick(sidebar.session_list.viewport(), click,
                         Qt.KeyboardModifier.NoModifier,
                         sidebar.session_list.visualItemRect(header).center())
        app.processEvents()
        assert seen == ["C:/proj-one"], seen

        # 没有路径的组头（老数据 / 空工作区那一组）不发信号：面板拿不到目标就不该动。
        seen.clear()
        bare = QListWidgetItem("其他对话")
        bare.setData(chrome_mod.GROUP_ROLE, "其他对话")
        bare.setFlags(Qt.ItemFlag.NoItemFlags)
        sidebar.session_list.addItem(bare)
        _pump_deferred()
        QTest.mouseClick(sidebar.session_list.viewport(), click,
                         Qt.KeyboardModifier.NoModifier,
                         sidebar.session_list.visualItemRect(bare).center())
        app.processEvents()
        assert seen == [], "组头没有路径时不许报工作区"
    finally:
        sidebar.deleteLater()
        _pump_deferred()
