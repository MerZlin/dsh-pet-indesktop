"""目标卡：原话与模型归纳各占一行，同一句不摆两遍（引擎 2026-12-11 改口）。

引擎把 `goal.create` 的**事实源**改成用户原话：`objective` 恒等于 `basis`，模型自己拟的
那一句搬进新字段 `objectiveLabel`（`goals/model_tools.rs`，卡片在 `rpc.rs::card` 里多带
一个 `objectiveLabel`，`null` = 没有独立标签）。产品侧因此有四件事要钉住：

1. 原话只在主标题上出现一次（`objective` 就是原话，卡片不再另摆一行「用户原话：」，
   也不再拿同一句当「模型拟定目标」摆第二遍）；
2. 有独立标签时，它作为副标题「模型归纳：…」上屏；标签与 `objective` 相同或为空则
   不显示（同一句摆两遍比没有标签更糟）；
3. 旧记录（没有 `objectiveLabel`）的显示不变：那时 `objective` 本身就是模型改写，
   原话与它分列仍然是两个不同的事实；
4. `missing_from_quote` 只在有**独立模型标签**时才判：同源文本（原话 == objective）
   不再被当成"模型丢了词"，而真丢了词的标签照旧点名缺哪个词。
"""

import json
import sqlite3
from contextlib import closing

import pytest
from PySide6.QtWidgets import QApplication

from pet.assistant.goal_conversation_card import _GoalRow
from tests.test_assistant_goal_conversation import GoalConnection, Owner, _model, _texts

#: 用户原话（矩阵 `goal` journey 的那一句，两个交付物：文件名 + 「季度报告」）。
QUOTE = ("请持续把季度报告补完，直到工作区的 quarter-report.md 有概况、风险、下一步三个章节，"
         "我来验收。")
#: 模型自己拟的那一句：换了个说法，两个交付物都还在。
LABEL = "把 quarter-report.md 补成含概况、风险、下一步三章的报告（季度报告）"
#: 旧记录里真的跑偏的那一句：交付物「季度报告」被换成了文件名。
DRIFTED = "把工作区的 quarter-report.md 补成含概况、风险、下一步三章的报告。"


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _record(tmp_path, *, objective, basis=QUOTE, label=None):
    """一份和引擎同形的记录：`basis` 是原话，`objective` 与 `objectiveLabel` 由场景给。

    `label=None` 表示这条记录**没有**那个字段——旧记录与"模型那句就是原话"都是这个形状
    （引擎 `skip_serializing_if` 直接不写，卡片读到的是 null）。
    """
    connection = GoalConnection()
    connection.store_root = tmp_path
    goal = connection.goals[0]
    goal.update(objective=objective, goalId="goal:model-quote", consumedTurns=0,
                budgetSpent={"continuations": 1})
    if label is not None:
        goal["objectiveLabel"] = label
    with closing(sqlite3.connect(tmp_path / "harness.sqlite3")) as db, db:
        db.execute("DROP TABLE IF EXISTS harness_goal")
        db.execute("CREATE TABLE harness_goal (goal_id TEXT, revision INTEGER, document TEXT)")
        db.execute("INSERT INTO harness_goal VALUES (?, ?, ?)",
                   ("goal:model-quote", 2, json.dumps({"basis": basis})))
    return connection


def _row(goal):
    row = _GoalRow(goal, lambda *_: None)
    row.show()
    return row


def test_the_same_sentence_is_shown_exactly_once(app, tmp_path):
    """① 原话 == `objective`：主标题已经说了，卡片不再摆第二行。"""
    connection = _record(tmp_path, objective=QUOTE)
    goal = _model(connection, Owner()).load().cards()[0]
    assert goal.source_quote == QUOTE and goal.objective == QUOTE
    assert goal.missing_from_quote == ()
    row = _row(goal)
    try:
        texts = _texts(row)
        assert sum(text.count(QUOTE) for text in texts) == 1, texts
        assert not any(text.startswith("用户原话：") for text in texts), texts
        assert not any(text.startswith("模型拟定目标：") for text in texts), texts
        assert not any(text.startswith("模型归纳：") for text in texts), texts
    finally:
        row.close()


def test_an_independent_label_becomes_the_subtitle(app, tmp_path):
    """② 有独立标签：主标题是原话，模型那句作为副标题出现。"""
    connection = _record(tmp_path, objective=QUOTE, label=LABEL)
    goal = _model(connection, Owner()).load().cards()[0]
    assert goal.objective == QUOTE
    assert goal.objective_label == LABEL
    row = _row(goal)
    try:
        texts = _texts(row)
        assert any(text == f"模型归纳：{LABEL}" for text in texts), texts
        assert any(text == f"等你核对：{QUOTE}" for text in texts), texts
        assert sum(text.count(QUOTE) for text in texts) == 1, texts
        assert not any(text.startswith("用户原话：") for text in texts), texts
    finally:
        row.close()


def test_a_label_equal_to_the_quote_is_not_a_subtitle(app, tmp_path):
    """标签和原话一字不差 = 同一句：既不上屏也不告警（摆两遍才是缺陷）。"""
    connection = _record(tmp_path, objective=QUOTE, label=QUOTE)
    goal = _model(connection, Owner()).load().cards()[0]
    assert goal.objective_label == ""
    assert goal.missing_from_quote == ()
    row = _row(goal)
    try:
        texts = _texts(row)
        assert not any(text.startswith("模型归纳：") for text in texts), texts
        assert sum(text.count(QUOTE) for text in texts) == 1, texts
    finally:
        row.close()


def test_a_record_without_the_label_keeps_the_old_two_lines(app, tmp_path):
    """③ 旧记录（没有 `objectiveLabel`）：原话与模型改写仍是两件事，照旧分列。"""
    connection = _record(tmp_path, objective=DRIFTED)
    goal = _model(connection, Owner()).load().cards()[0]
    assert goal.source_quote == QUOTE and goal.objective == DRIFTED
    assert goal.objective_label == ""
    row = _row(goal)
    try:
        texts = _texts(row)
        assert f"用户原话：{QUOTE}" in texts, texts
        assert f"模型拟定目标：{DRIFTED}" in texts, texts
        assert not any(text.startswith("模型归纳：") for text in texts), texts
        assert any("没引用你原话里的「季度报告」" in text for text in texts), texts
    finally:
        row.close()


def test_drift_is_judged_against_the_label_and_never_against_the_quote_itself(
        app, tmp_path):
    """④ 同源文本不再误报；真丢词的**标签**照旧点名缺哪个词。"""
    same = _record(tmp_path, objective=QUOTE)
    goal = _model(same, Owner()).load().cards()[0]
    assert goal.missing_from_quote == (), "原话与 objective 同源，不该判成模型丢了词"
    row = _row(goal)
    try:
        assert not any("没引用你原话" in text for text in _texts(row))
    finally:
        row.close()

    drifted = _record(tmp_path, objective=QUOTE, label=DRIFTED)
    goal = _model(drifted, Owner()).load().cards()[0]
    assert goal.missing_from_quote == ("季度报告",)
    row = _row(goal)
    try:
        texts = _texts(row)
        assert any("没引用你原话里的「季度报告」" in text for text in texts), texts
        assert any(text == f"模型归纳：{DRIFTED}" for text in texts), texts
    finally:
        row.close()
