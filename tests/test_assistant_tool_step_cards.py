# -*- coding: utf-8 -*-
"""H0-F09 / H0-F10：工具行的**身份**与**展开/耗时**（`pet.assistant.cards` + 投影）。

缺陷原文（`evidence/45/H0-A3-MATRIX-AUDIT-2026-11-15.md`）：

* F09 —— 工具行按拼接字符串去重、丢 operationId、丢 summary/error_class，步骤数取
  **显示行数**；`cards.step_kind` 不认 `started/succeeded/failed/outcome_unknown`，
  四种语义全落成 `note`（一条"已完成"和一条"结果未知"在屏上长得一模一样）。
* F10 —— 运行中工具详情默认展开、toggle 被隐藏（`expand()` 里又藏一次）⇒ 用户没有
  可靠的收起入口；`elapsed_text()` 只在终态返回值，运行中返回空且不占卡头。

这里钉两条判断：

1. **一张卡 = 一个 (turnId, operationId)**。同一次调用的"开始→结果"是同一张卡原地
   推进，不同调用即使工具名与目标逐字相同也必须是两张卡（合并就是伪造调用次数）。
2. **摘要常显、详情默认折叠、toggle 双向可用、耗时是真实值**。重开的卡没有本轮
   观察窗口，就不许把"重建到收尾的那几毫秒"说成这一轮跑了多久。
"""

from __future__ import annotations

import pytest

from pet.assistant import cards as asst_cards
from pet.assistant import harness_projection as proj

from PySide6.QtCore import QObject, QEventLoop, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}


def _durable(category, payload, sequence):
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": dict(IDENTITY),
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def _tool_call(sequence, operation_id, name="fs.read", target="/tmp/a.txt"):
    return _durable("tool_call", {
        "operationId": operation_id,
        "toolName": name,
        "toolImplementationVersion": "1.0.0",
        "argumentsDigest": "sha256:" + "a" * 64,
        "effectClass": "read",
        "target": {"targetKind": "file", "normalizedTarget": target},
    }, sequence)


def _transition(sequence, operation_id, to_state):
    return _durable("operation_transition", {
        "operationId": operation_id,
        "fromState": "none",
        "toState": to_state,
    }, sequence)


def _tool_result(sequence, operation_id, outcome, **over):
    payload = {"operationId": operation_id, "outcome": outcome, "pairState": "paired"}
    payload.update(over)
    return _durable("tool_result", payload, sequence)


def _cells(view) -> list[dict]:
    """投影给界面的工具行（面板视图里那一份，不是内部对象）。"""
    return list(view.panel_view()["tools"])


# ---------------------------------------------------------------- F09：语义
@pytest.mark.parametrize("line,expected", [
    ("fs.read · intent · a.txt", asst_cards.STEP_RUNNING),
    ("fs.read · authorized · a.txt", asst_cards.STEP_RUNNING),
    ("fs.read · started · a.txt", asst_cards.STEP_RUNNING),
    ("fs.read · succeeded · a.txt", asst_cards.STEP_OK),
    ("exec.run · failed · python", asst_cards.STEP_FAILED),
    # 结果未知既不是成功也不是失败：节点必须停在"没有结论"这一档。
    ("fs.write · outcome_unknown · a.txt", asst_cards.STEP_NOTE),
])
def test_a_tool_line_state_is_read_instead_of_all_falling_into_note(line, expected):
    """`step_kind` 要认投影行的状态段（F09：四种语义过去全落 `note`）。"""
    assert asst_cards.step_kind(line) == expected, line


def test_the_two_outcomes_that_matter_most_do_not_look_alike():
    """一条"做完了"和一条"结果未知"在屏上必须不同（同一枚节点就是同一句话）。"""
    assert asst_cards.step_kind("fs.read · succeeded · a.txt") != asst_cards.step_kind(
        "fs.write · outcome_unknown · a.txt")


def test_a_cancelled_call_is_not_a_failure():
    """「被取消」不是「出错」（Kimi Code 参考 §3.3：`.tl-status.cancelled` 用 faint 色）。

    投影里 `cancelled_quiescent` 的原文是「已停下」——用户自己按下停止换来的结果，
    在行尾画成红叉就是把它说成一次失败。它落 `STEP_STOPPED`（灰短横），与"这一轮被
    停下"同一档；真正的 `failed` 仍然在失败档。
    """
    assert asst_cards.tool_step_kind("", "cancelled_quiescent") == asst_cards.STEP_STOPPED
    assert asst_cards.tool_step_kind("", "cancelled") == asst_cards.STEP_STOPPED
    assert asst_cards.tool_step_kind("", "cancelled_quiescent") != asst_cards.STEP_FAILED
    assert asst_cards.step_kind("fs.read · cancelled_quiescent · a.txt") == (
        asst_cards.STEP_STOPPED)
    assert asst_cards.tool_step_kind("", "failed") == asst_cards.STEP_FAILED


def test_a_started_line_never_steals_another_targets_result():
    """机读行配对只按（工具, 目标）：a.txt 的结果不许写进 b.txt 那一行。

    这条是"按拼接字符串去重"的安全底线——配对可以欠（同工具同目标的两次调用会并成
    一行，那是老字符串路径的欠账），但**不许把成功安到别的目标头上**。
    """
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("fs.read · started · a.txt")
        bubble.add_step("fs.read · started · b.txt")
        bubble.add_step("fs.read · succeeded · a.txt")
        steps = bubble.steps.steps()
        assert [step["kind"] for step in steps] == [
            asst_cards.STEP_OK, asst_cards.STEP_RUNNING], steps
        assert steps[0]["text"].endswith("a.txt"), steps
        assert steps[1]["text"].endswith("b.txt"), steps
    finally:
        bubble.deleteLater()


def test_one_calls_started_and_result_share_a_row_on_the_string_path():
    """同一次调用（同工具同目标）的"开始"与"结果"合成一行，不是两行两步。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("fs.read · started · a.txt")
        bubble.add_step("fs.read · succeeded · a.txt")
        assert bubble.steps.tool_call_count() == 1, bubble.steps.steps()
        assert [step["kind"] for step in bubble.steps.steps()] == [asst_cards.STEP_OK]
    finally:
        bubble.deleteLater()


# ---------------------------------------------------------------- F09：身份
def test_the_same_operation_updates_one_card_instead_of_appending_lines():
    """同一次调用：开始→成功是**同一张卡**推进，不是两行、也不是两步。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1"))
    p.apply(_transition(2, "operation:o1", "started"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")

    try:
        view = p.snapshot()
        assert len(_cells(view)) == 1
        bubble.upsert_tool(_cells(view)[0])
        assert len(bubble.steps.tool_cards()) == 1
        assert [step["kind"] for step in bubble.steps.steps()] == [asst_cards.STEP_RUNNING]

        p.apply(_tool_result(3, "operation:o1", "succeeded", summary="3 行"))
        view = p.snapshot()
        bubble.upsert_tool(_cells(view)[0])
        assert len(bubble.steps.tool_cards()) == 1, "同一次调用被追加成了第二张卡"
        assert bubble.steps.tool_call_count() == 1, "步骤数按显示行数算 ⇒ 这次会说 2 步"
        assert [step["kind"] for step in bubble.steps.steps()] == [asst_cards.STEP_OK]
        assert bubble.steps.summary_text() == "1 步 ›", bubble.steps.summary_text()
    finally:
        bubble.deleteLater()


def test_replaying_an_unchanged_tool_view_does_not_rebuild_the_qt_rows():
    """重复投影帧不能在 GUI 线程无条件重建工具行。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1"))
    p.apply(_transition(2, "operation:o1", "started"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")

    try:
        cell = _cells(p.snapshot())[0]
        rebuilds = []
        original = bubble.steps._rebuild
        bubble.steps._rebuild = lambda: (rebuilds.append(1), original())[1]
        bubble.upsert_tool(cell)
        rebuilds.clear()
        delivered = []

        class TerminalSignal(QObject):
            terminal = Signal()

        terminal = TerminalSignal()
        terminal.terminal.connect(lambda: delivered.append(True), Qt.ConnectionType.QueuedConnection)
        loop = QEventLoop()
        terminal.terminal.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
        terminal.terminal.emit()
        bubble.upsert_tool(cell)
        loop.exec()
        assert delivered == [True], "重复工具帧阻塞了 GUI 队列中的终态信号"
        assert rebuilds == [], "相同工具事实的重复帧不应重建 Qt 行树"
    finally:
        bubble.deleteLater()



def test_tool_rows_without_turn_identity_are_not_merged():
    """身份缺少 turn_id 时不能把不同回合归并到同一张卡。"""
    assert asst_cards.tool_card({
        "operation_id": "operation:o1",
        "text": "读取文件 a.txt",
    }) is None


def test_replaying_a_tool_row_with_a_new_reader_refreshes_the_reader():
    """相同投影改用新读口后必须刷新分页 reader，而不重建卡片。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1"))
    p.apply(_transition(2, "operation:o1", "started"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    def first_reader(*_args, **_kwargs):
        return "first"

    def next_reader(*_args, **_kwargs):
        return "next"
    try:
        cell = dict(_cells(p.snapshot())[0], output_ref={
            "digest": "sha256:" + "1" * 64, "total_bytes": 9})
        bubble.upsert_tool(cell, read_output=first_reader)
        original = bubble.steps._rebuild
        rebuilds = []
        bubble.steps._rebuild = lambda: (rebuilds.append(1), original())[1]
        bubble.upsert_tool(cell, read_output=next_reader)
        key = ("turn:t1", "operation:o1")
        assert bubble.steps._readers[key] is next_reader
        assert rebuilds == [], "同一投影更换等价 reader 不应重建行"
        bubble.upsert_tool(cell, read_output=None)
        assert bubble.steps._readers[key] is None, "读口消失后不能保留旧 reader"
        assert rebuilds, "reader 消失后，行上的读取入口必须撤掉"
    finally:
        bubble.deleteLater()


def test_unrendered_tool_projection_changes_refresh_the_card():
    """ToolRow 完整投影中影响行语义的变化不能被部分卡片字段比较漏掉。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1"))
    p.apply(_transition(2, "operation:o1", "started"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        row = proj.ToolRow(
            operation_id="operation:o1", turn_id="turn:t1", state="started",
            approval="pending", approval_summary="需要批准", target="a.txt",
            output_ref={"digest": "sha256:" + "1" * 64, "total_bytes": 9})
        bubble.upsert_tool(row)
        original = bubble.steps._rebuild
        rebuilds = []
        bubble.steps._rebuild = lambda: (rebuilds.append(1), original())[1]
        changed = proj.ToolRow(
            operation_id="operation:o1", turn_id="turn:t1", state="started",
            approval="approved", approval_summary="已批准", target="a.txt",
            output_ref={"digest": "sha256:" + "2" * 64, "total_bytes": 11})
        bubble.upsert_tool(changed)
        assert rebuilds, "ToolRow 投影变化被局部卡片字段比较吞掉"
        assert bubble.steps.tool_cards()[0]["projection"]["approval"] == "approved"
        assert bubble.steps.tool_cards()[0]["projection"]["output_ref"]["total_bytes"] == 11
    finally:
        bubble.deleteLater()


def test_two_calls_of_the_same_tool_on_the_same_target_stay_two_cards():
    """工具名与目标逐字相同、但是**两次调用**：两张卡、两步。

    这正是"按拼接字符串去重"会吃掉的那种情况。
    """
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1"))
    p.apply(_tool_result(2, "operation:o1", "succeeded"))
    p.apply(_tool_call(3, "operation:o2"))
    p.apply(_tool_result(4, "operation:o2", "succeeded"))
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")

    try:
        for cell in _cells(p.snapshot()):
            bubble.upsert_tool(cell)
        cards = bubble.steps.tool_cards()
        assert [card["operation_id"] for card in cards] == ["operation:o1", "operation:o2"]
        assert bubble.steps.tool_call_count() == 2, cards
        assert bubble.steps.summary_text() == "2 步 ›", bubble.steps.summary_text()
    finally:
        bubble.deleteLater()


def test_the_card_carries_the_operation_the_turn_and_the_result_facts():
    """卡片要留住 operationId / turnId / summary / errorClass / 退出码（F09 丢的四样）。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="exec.run", target="python"))
    p.apply(_tool_result(2, "operation:o1", "failed", summary="命令退出",
                         errorClass="timeout", exitCode=124))
    cell = _cells(p.snapshot())[0]
    assert cell["operation_id"] == "operation:o1"
    assert cell["turn_id"] == "turn:t1"
    assert cell["summary"] == "命令退出"
    assert cell["error_class"] == "timeout"
    assert cell["exit_code"] == 124

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool(cell)
        card = bubble.steps.tool_cards()[0]
        assert card["operation_id"] == "operation:o1"
        assert card["turn_id"] == "turn:t1"
        assert card["error_class"] == "timeout"
        assert card["exit_code"] == 124
        assert card["summary"] == "命令退出"
        # 那一行的悬停/可访问名挂着这份明细（展开就能读到，不必去翻原始事件）。
        from PySide6.QtWidgets import QLabel

        rows = list(bubble.steps._rows)
        assert rows, "卡片要有一行"
        text_labels = [label for label in rows[0].findChildren(QLabel)
                       if label.objectName() == "assistant-step-text"]
        assert text_labels and "超时" in text_labels[0].toolTip(), text_labels

        # 展开的详情里能读到"错误 + 退出码"，不必去翻原始事件。
        detail = bubble.steps.tool_detail_text()
        assert "超时" in detail, detail
        assert "124" in detail, detail
        assert "命令退出" in detail, detail
    finally:
        bubble.deleteLater()


def test_the_card_line_names_the_action_in_chinese_and_the_target():
    """行文是"中文动作 + 目标"，不是 `fs.read · started · /tmp/a.txt` 的机读串。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fs.read", target="/tmp/报告.md"))
    p.apply(_transition(2, "operation:o1", "started"))
    cell = _cells(p.snapshot())[0]
    assert cell["label"] == "读取文件", cell
    assert "报告.md" in cell["text"], cell
    assert "fs.read" not in cell["text"], "机读工具名不该当给人看的动作名"
    assert "started" not in cell["text"], "状态不写进正文（节点已经在说它）"


def test_an_unregistered_tool_is_named_as_it_is_instead_of_inventing_a_verb():
    """没登记过的工具不许编一个中文动词：原样写工具名。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fancy.new_tool", target="x"))
    cell = _cells(p.snapshot())[0]
    assert cell["label"] == "fancy.new_tool", cell
    assert "fancy.new_tool" in cell["text"]


def test_an_unknown_outcome_says_so_on_the_row():
    """结果未知的那一行要在行文里说出来（不能只靠节点颜色暗示）。"""
    p = proj.HarnessProjection()
    p.apply(_tool_call(1, "operation:o1", name="fs.write", target="/tmp/a.txt"))
    p.apply(_tool_result(2, "operation:o1", "outcome_unknown",
                         pairState="audit_only"))
    cell = _cells(p.snapshot())[0]
    # 投影给两段：稳定正文（动作+目标）与结果事实（"结果未知"）。
    assert cell["text"] == "写文件 a.txt", cell
    assert "结果未知" in cell["step_detail"], cell
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool(cell)
        card = bubble.steps.tool_cards()[0]
        assert card["kind"] == asst_cards.STEP_NOTE
        assert "结果未知" in card["text"], "屏上那一行必须说出结果未知"
    finally:
        bubble.deleteLater()


def test_a_cell_without_an_identity_is_refused_instead_of_merged():
    """没有 `operation_id` 的行不建卡（没有身份就没法原地更新，也不许猜着合并）。"""
    assert asst_cards.tool_card({}) is None
    assert asst_cards.tool_card(None) is None
    assert asst_cards.tool_card({"text": "读取文件 a.txt"}) is None

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool({})
        bubble.upsert_tool(None)
        assert bubble.steps.tool_cards() == []
        assert bubble.steps.lines() == []
        assert bubble.steps.toggle.isHidden() is True, "没东西可显示就不留一枚空摘要"
        assert bubble.head is None
        assert bubble.steps.toggle.parentWidget() is bubble.steps
    finally:
        bubble.deleteLater()


def test_a_cell_missing_optional_facts_still_makes_a_card():
    """只给身份与状态也要能出卡（缺目标/摘要/退出码就什么都不写，不编）。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool({"operation_id": "operation:o1", "turn_id": "turn:t1",
                            "state": "started", "text": "读取文件 a.txt"})
        card = bubble.steps.tool_cards()[0]
        assert card["kind"] == asst_cards.STEP_RUNNING
        assert card["detail"] == ""
        assert card["exit_code"] is None
        assert bubble.steps.summary_text() == "1 步 · 进行中 ›"
    finally:
        bubble.deleteLater()


# ---------------------------------------------------------------- F10：折叠与耗时
def _streaming_bubble(clock):
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "", clock=clock)
    bubble.set_state(asst_cards.STATE_STREAMING)
    return bubble


def test_the_tool_detail_starts_collapsed_with_the_summary_on_screen():
    """F10：运行中的工具详情**默认折叠**，步骤摘要（N 步 ›）常显。"""
    clock = _Clock()
    bubble = _streaming_bubble(clock)
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        assert bubble.steps.collapsed() is True, "运行中的详情默认摊开了"
        assert bubble.steps.toggle.isHidden() is False, "摘要必须常显"
        assert bubble.steps.summary_text() == "1 步 ›", bubble.steps.summary_text()
        assert bubble.head is None
        assert bubble.steps.toggle.parentWidget() is bubble.steps
        assert [row for row in bubble.steps._rows if not row.isHidden()] == []
    finally:
        bubble.deleteLater()


def test_the_toggle_works_in_both_directions_while_the_turn_is_running():
    """F10：展开/收起控制**一直可用**（展开之后 toggle 不许再消失）。"""
    clock = _Clock()
    bubble = _streaming_bubble(clock)
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.steps.toggle.click()
        assert bubble.steps.collapsed() is False
        assert len([r for r in bubble.steps._rows if not r.isHidden()]) == 1
        assert bubble.steps.toggle.isHidden() is False, "展开之后没有收起入口"
        assert bubble.steps.toggle.accessibleName() == "收起工具步骤"

        bubble.steps.toggle.click()
        assert bubble.steps.collapsed() is True
        assert bubble.steps.toggle.isHidden() is False
        assert bubble.steps.toggle.accessibleName() == "展开工具步骤"
    finally:
        bubble.deleteLater()


def test_the_summary_says_the_steps_are_still_running():
    """收起来之后，"还在跑"这件事不能一起被收走。"""
    clock = _Clock()
    bubble = _streaming_bubble(clock)
    try:
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        assert bubble.steps.collapsed() is True
        assert "进行中" in bubble.steps.summary_text(), bubble.steps.summary_text()
    finally:
        bubble.deleteLater()


def test_waiting_shows_real_elapsed_only_after_eight_seconds():
    """等待超过 8 秒才显示真实用时；终态保留数据但撤掉运行态尾注。"""
    clock = _Clock()
    bubble = _streaming_bubble(clock)
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        label = bubble.elapsed_label
        assert label is not None

        clock.now += 5.0
        bubble.add_step("✍️ 写完 归档清单.md")
        assert bubble.elapsed_text() == "5 秒", bubble.elapsed_text()
        assert label.isHidden() and not label.text()

        assert bubble._elapsed_timer.isActive(), "运行中要有刷新的节拍"
        clock.now += 4.0
        bubble._elapsed_timer.timeout.emit()
        assert not label.isHidden() and label.text() == "9 秒", label.text()

        bubble.finish("做完了")
        assert not bubble._elapsed_timer.isActive(), "终态之后停表"
        assert label.isHidden() and not label.text()
        clock.now += 100.0
        assert bubble.elapsed_text() == "9 秒", "终态之后用时是钉住的事实，不再变"
    finally:
        bubble.deleteLater()


def test_a_rebuilt_card_does_not_pass_off_the_observation_window_as_the_turn():
    """重开的卡：不许把"重建到现在"说成这一轮跑了多久（起点不是它）。"""
    clock = _Clock()
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "", clock=clock)
    try:
        clock.now += 100.0
        bubble.restore_steps(["📁 看完目录 下载（42 项）"])
        bubble.set_state(asst_cards.STATE_DONE)
        assert bubble.elapsed_basis() == "observation", bubble.elapsed_basis()
        assert bubble.elapsed_text() == "", (
            "重开的卡不该报出 100 秒：它只从重建那一刻开始看")
        assert bubble.elapsed_label is None or bubble.elapsed_label.isHidden()
    finally:
        bubble.deleteLater()


class _Clock:
    """可推进的时钟（用时是起止之差，不读墙上时间）。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


#: W21 的现场：8000×8000 PNG（2.96 MB）缩到 1568×1568 JPEG q85 再发（398 KB）。
_BIG_COPY_FACT = {
    "kind": "image",
    "source": "C:/ws/huge.png",
    "mime": "image/jpeg",
    "sha256": "sha256:" + "1" * 64,
    "bytes": 3_103_000,
    "wireSha256": "sha256:" + "2" * 64,
    "wireBytes": 407_552,
    "wireWidth": 1568,
    "wireHeight": 1568,
    "reencode": {
        "sourceMime": "image/png",
        "sourceBytes": 3_103_000,
        "sourceSha256": "sha256:" + "1" * 64,
        "sourceWidth": 8000,
        "sourceHeight": 8000,
        "sentWidth": 1568,
        "sentHeight": 1568,
        "jpegQuality": 85,
        "alphaFlattened": False,
    },
    "visionBasis": "native_image",
}

#: 没送出去的那张：`visionBasis: none`，模型只拿到点名路径的占位。
_NOT_SENT_FACT = {
    "kind": "image",
    "source": "C:/ws/huge.png",
    "mime": "image/png",
    "sha256": "sha256:" + "1" * 64,
    "bytes": 12_000_000,
    "visionBasis": "none",
    "reason": "the picture is 8000x8000, over the 2048 edge one image part may carry",
}


def _media_cell(p, operation_id="operation:o9", fact=None):
    p.apply(_tool_call(1, operation_id,
                       target="C:/ws/huge.png"))
    p.apply(_tool_result(2, operation_id, "succeeded",
                         media=[fact if fact is not None else _BIG_COPY_FACT]))
    return _cells(p.snapshot())[0]


def test_the_tool_card_shows_that_a_shrunk_copy_was_sent_instead():
    """N03 出口：被缩放重编码后发出去的是副本，工具卡上必须看得见（不是只在事件里）。"""
    cell = _media_cell(proj.HarnessProjection())
    card = asst_cards.tool_card(cell)
    assert card is not None
    # 用户不展开就能看见：原图尺寸 → 发送尺寸 + 人话字节。
    assert "8000×8000" in card["text"], card["text"]
    assert "1568×1568" in card["text"], card["text"]
    assert "398 KB" in card["text"], card["text"]
    assert "2.96 MB" in card["text"], card["text"]
    # 机器事实也在卡上：界面不必去解析那句中文。
    assert card["media"], card["media"]
    assert card["media"][0]["sent_width"] == 1568
    assert card["media"][0]["source_width"] == 8000
    assert card["media"][0]["vision_basis"] == "native_image"
    assert card["media_text"], card["media_text"]


def test_the_tool_card_does_not_call_a_picture_it_never_sent_a_copy():
    """`visionBasis: none` 的卡：说的是"没送进模型"，不是"副本"、更不是"没缩放"。"""
    cell = _media_cell(proj.HarnessProjection(), fact=_NOT_SENT_FACT)
    card = asst_cards.tool_card(cell)
    assert card is not None
    assert "没送进模型" in card["text"], card["text"]
    assert "副本" not in card["text"], card["text"]
    assert "缩放" not in card["text"], card["text"]
    assert card["media"][0]["vision_basis"] == "none"
    assert "2048" in card["detail"], card["detail"]
