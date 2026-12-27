# -*- coding: utf-8 -*-
"""鱼群展开用满大窗可用高度，不把四个成员压成只剩一个。

真实 `AssistantPanel` + `HarnessLane._sync_task_tree`（与产品同一条路径）：1440×900
展开第一行后四条成员行都落在视口内；860×580 仍不越过输入区上沿。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from pet.harness_client.client import ChildTaskView, TaskInfo  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _pump_deferred,
    _pump_until,
)

app = QApplication.instance() or QApplication([])
TURN_ID = "turn:fish-expansion"
IDENTITY = SessionIdentity(
    profile_id="profile:preview", backend_id="backend:local-harness",
    session_id="session:x", branch_id="branch:main",
)
ROLES = (
    ("executor", "力工肥鱼", "executor", "work-model"),
    ("planner", "策划肥鱼", "planner", "work-model"),
    ("reviewer", "审核肥鱼", "reviewer", "review-model"),
    ("polish", "中文润色", "custom", "work-model"),
)


class _ChildClient:
    def __init__(self, children, tools):
        self.children = tuple(children)
        self.tools = tuple(tools)

    def list_tasks(self, _identity, *, turn_id):
        return SimpleNamespace(
            parent_turn_id=turn_id, max_children=4, work_request_limit=40,
            pool_request_limit=44, children=self.children, ledger=None)

    def read_child(self, _identity, task_id, *, turn_id):
        return ChildTaskView.from_wire({
            "taskId": task_id, "parentTurnId": turn_id, "phase": "committed",
            "toolCallsKnown": True, "toolCalls": [],
            "result": {"summary": "已整理", "requestsUsed": 1},
        })


def _fish_child(index: int, *, phase: str = "running", progress: str = ""):
    role_id, name, kind, model = ROLES[index - 1]
    return TaskInfo.from_wire({
        "taskId": f"task:7-100{index}",
        "parentTurnId": TURN_ID,
        "childSessionId": f"session:child-{index}",
        "workspaceMode": "shared",
        "phase": phase,
        "reservedRequests": 0 if phase == "queued" else 3,
        "role": {"roleId": role_id, "name": name, "kind": kind,
                 "modelRef": {"connectionId": "conn:work", "modelId": model}},
        "identity": {"provider": "openai_chat", "connectionId": "conn:work",
                     "modelId": model, "protocol": "openai_chat", "configRevision": 3},
        "lastProgress": ({"note": progress, "atMs": 1763000000000, "spentByChild": 2}
                         if progress else None),
        "result": None,
    })


def _mount_expanded_fish(tmp_path, width: int, height: int):
    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", "off")
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    panel.refresh_status()
    panel._add_bubble("user", "让鱼群并行整理笔记、排计划、核截止时间。")
    lane = lane_mod.HarnessLane(panel)
    children = (
        _fish_child(1, progress="读完了 3 份材料"),
        _fish_child(2),
        _fish_child(3, phase="queued"),
        _fish_child(4, phase="queued"),
    )
    tools = [dict(tool_name="task.spawn", outcome="succeeded", turn_id=TURN_ID,
                  operation_id="op-spawn-batch",
                  summary="2 children are running and 2 are queued for a free slot")]
    client = _ChildClient(children, tools)
    lane.assistant = lambda: SimpleNamespace(client=lambda: client,
                                             identity=lambda _session: IDENTITY)
    lane.harness_session_id = lambda: IDENTITY.session_id
    lane._selected_branch = None
    lane.turn = SimpleNamespace(identity=IDENTITY, turn_id=TURN_ID,
                                harness_turn_id=TURN_ID)
    lane._sync_task_tree(SimpleNamespace(tools=tools, turn_id=TURN_ID))
    assert _pump_until(
        lambda: lane._task_tree is not None and len(lane._task_tree.row_widgets()) == 4, 5)
    block = lane._task_tree
    block.header.click()
    app.processEvents()
    row = block.row_widgets()[0]
    row.expand_button.click()
    assert _pump_until(lambda: row.child_view() is not None, 5)
    app.processEvents()
    return panel, lane, block


def test_the_expanded_fish_list_shows_all_members_in_a_large_window(tmp_path):
    panel, lane, block = _mount_expanded_fish(tmp_path, 1440, 900)
    try:
        viewport = block._list_scroll.viewport()
        assert block.header_title() == "鱼群"
        assert block._list_scroll.height() > 224, "大窗展开要突破旧的 224px 固定上限"
        assert block._list_scroll.verticalScrollBar().maximum() == 0, "四条成员一次看全，不留滚动"
        rows = block.row_widgets()
        assert len(rows) == 4
        for widget in rows:
            top = widget.mapTo(viewport, QPoint(0, 0)).y()
            assert top >= 0 and top + widget.height() <= viewport.height() + 1, (
                widget.text_label.text(), top, widget.height(), viewport.height())
        dock = panel.activity_dock
        composer_top = panel.composer.mapTo(panel, QPoint(0, 0)).y()
        assert dock.mapTo(panel, QPoint(0, 0)).y() >= 0
        assert dock.mapTo(panel, QPoint(0, 0)).y() + dock.height() <= composer_top
    finally:
        lane_mod.close_lane(panel)
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_expanded_fish_list_stays_above_the_composer_in_a_small_window(tmp_path):
    panel, lane, block = _mount_expanded_fish(tmp_path, 860, 580)
    try:
        dock = panel.activity_dock
        top = dock.mapTo(panel, QPoint(0, 0)).y()
        composer_top = panel.composer.mapTo(panel, QPoint(0, 0)).y()
        assert top >= 0
        assert top + dock.height() <= composer_top, "窄窗展开不许压到输入区"
        assert block._list_scroll.height() > 0
        assert panel.height() == 580, "鱼群展开不撑高窗口"
    finally:
        lane_mod.close_lane(panel)
        panel.close()
        panel.deleteLater()
        _pump_deferred()
