"""目标原话与 objective 的字面核对（矩阵缺陷 `goal-objective-quotes-the-request`）。

矩阵里模型把「请持续把季度报告补完…」写成了「把工作区的 quarter-report.md 补成…」——
请求点名的交付物「季度报告」没进 objective。这里钉三件事：

1. 原话从**事实源**读得回来（引擎 `GoalRecord.basis`），并且产品能说出 objective 丢了哪几个词；
2. 产品自己的 `goal.create`（RPC 没有 basis 字段）在发出去之前就拦住跑偏的 objective，
   拒因点名缺哪个词；
3. 没跑偏的目标不被误拒；请求里抽不出交付物时不做判断。
"""

import json
import sqlite3
from contextlib import closing

import pytest
from PySide6.QtWidgets import QApplication

from pet.assistant import goal_provenance
from pet.assistant.goal_conversation_card import _GoalRow
from pet.assistant.goal_page import GoalPage
from tests.test_assistant_goal_conversation import GoalConnection, Owner, _model, _texts

#: 矩阵 `goal` journey 的原话（矩阵驱动在仓库外；从原话抽交付物的产品判据见
#: `pet/assistant/goal_provenance.py::deliverable_terms`）。
REQUEST = ("请持续把季度报告补完，直到工作区的 quarter-report.md 有概况、风险、下一步三个章节，"
           "我来验收。没给的资料标【待补】，别问我。先列可更新的步骤，边做边更新。")
#: 矩阵里真的落盘的那一句（R1 的 objective）：交付物被换成了文件名。
DRIFTED = "把工作区的 quarter-report.md 补成含概况、风险、下一步三章的报告，缺资料处标【待补】。"
#: 同一份请求、没有丢词的目标。
KEPT = "把季度报告 quarter-report.md 补成含概况、风险、下一步三章，缺资料处标【待补】。"


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _recorded(tmp_path, *, objective):
    """一份和引擎同形的记录：文档里的 `basis` 是原话，卡上是模型改写的 objective。"""
    connection = GoalConnection()
    connection.store_root = tmp_path
    connection.goals[0].update(objective=objective, goalId="goal:model-quarters",
                               consumedTurns=0, budgetSpent={"continuations": 1})
    with closing(sqlite3.connect(tmp_path / "harness.sqlite3")) as db, db:
        db.execute("CREATE TABLE harness_goal (goal_id TEXT, revision INTEGER, document TEXT)")
        db.execute("INSERT INTO harness_goal VALUES (?, ?, ?)",
                   ("goal:model-quarters", 2, json.dumps({"basis": REQUEST})))
    return connection


def test_the_recorded_request_survives_and_the_drift_is_named(app, tmp_path):
    """事实源留住原话；卡片同时说出「模型拟定的目标」丢了哪个说法。"""
    connection = _recorded(tmp_path, objective=DRIFTED)
    goal = _model(connection, Owner()).load().cards()[0]
    assert "季度报告" in goal.source_quote
    assert goal.missing_from_quote == ("季度报告",)
    row = _GoalRow(goal, lambda *_: None)
    row.show()
    try:
        texts = _texts(row)
        assert f"用户原话：{REQUEST}" in texts
        assert f"模型拟定目标：{DRIFTED}" in texts
        assert any("没引用你原话里的「季度报告」" in text for text in texts), texts
    finally:
        row.close()


def test_a_kept_request_noun_is_not_reported_as_drift(app, tmp_path):
    connection = _recorded(tmp_path, objective=KEPT)
    goal = _model(connection, Owner()).load().cards()[0]
    assert goal.missing_from_quote == ()
    row = _GoalRow(goal, lambda *_: None)
    row.show()
    try:
        assert not any("没引用你原话" in text for text in _texts(row))
    finally:
        row.close()


def test_goal_create_refuses_an_objective_that_dropped_the_requests_noun():
    """RPC 没有 basis 字段：跑偏的 objective 在发出去之前就被拦，拒因点名缺的词。"""
    connection = GoalConnection()
    page = GoalPage(connection)
    assert page.create(DRIFTED, "python -V", source_quote=REQUEST) is False
    assert "季度报告" in page.last_reason()
    assert [method for method, _ in connection.calls] == [], connection.calls


def test_goal_create_accepts_an_objective_that_keeps_the_requests_noun():
    calls = []

    class Connection:
        def call(self, method, params):
            calls.append((method, params))
            if method == "goal.create":
                return {"accepted": True, "goalId": "goal:one"}
            if method == "goal.list":
                return {"goals": []}
            raise AssertionError(method)

    page = GoalPage(Connection())
    assert page.create(KEPT, "python -V", source_quote=REQUEST) is True
    assert [method for method, _ in calls] == ["goal.create", "goal.list"], calls


def test_a_request_without_a_deliverable_is_not_judged():
    """抽不出交付物就不判（没有事实，不做"大概相关"）；目标照建。"""
    calls = []

    class Connection:
        def call(self, method, params):
            calls.append((method, params))
            if method == "goal.create":
                return {"accepted": True, "goalId": "goal:one"}
            if method == "goal.list":
                return {"goals": []}
            raise AssertionError(method)

    page = GoalPage(Connection())
    assert goal_provenance.deliverable_terms("帮我整一整") == ()
    assert page.create("把桌面收拾好", source_quote="帮我整一整") is True
    assert [method for method, _ in calls] == ["goal.create", "goal.list"], calls


def test_only_high_confidence_phrases_count_as_deliverables():
    """只认文件名、引号里的说法、`把/将` 的宾语；泛指的"工作区/资料"不算。"""
    assert goal_provenance.deliverable_terms(REQUEST) == ("quarter-report.md", "季度报告")
    assert goal_provenance.deliverable_terms("把工作区的文件整理一下") == ()
    assert goal_provenance.deliverable_terms("把「财务简报」交给我") == ("财务简报",)
    assert goal_provenance.deliverable_terms("把 a.md 和 b.md 合并") == ("a.md", "b.md")
