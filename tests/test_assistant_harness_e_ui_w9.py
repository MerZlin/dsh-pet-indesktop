# -*- coding: utf-8 -*-
"""W9-UX：工作状态呈现（E-UI 12 条）+ 输入框队列化（E-Q）。

规格：`D:/dsh-pet-4.5/docs/plans/UX-TARGET-KIMICODE-WORKBUDDY-2026-11-15.md`。

这一批的共同病根不是"界面丑"，而是**界面比事实说得更满或更少**：

* 工具正在跑时状态行写「正在写回答」——用户看到的是另一种状态（§3.3）；
* 工具行没有自己的耗时，只有整轮一个数字（§3.3）；
* 「没人判过」被画成红色失败（§3.10，Astra 裁决 6：交付与核验分开）；
* 长路径被截成文件名，完整路径在界面上再也找不到（§3.3 / E-UI 12）；
* 回合进行中提交的消息**打断**这一轮（K6A 插话）而不是排队——用户要的是 Kimi Code
  那种队列（§3.13 / §4）。

前四条用**真实投影**（canonical 折叠）驱动真实控件；队列那一组用真实面板 + 假 service
（`ChatService` 的信号面替身），被测的投影/状态机一行都不替换。
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_projection as projection_mod  # noqa: E402
from pet.assistant import terminal_report as report_mod  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.harness_client import projection as canonical  # noqa: E402

from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _panel, _pump_deferred  # noqa: E402
from tests.test_harness_projection import (  # noqa: E402
    IDENTITY,
    durable,
    terminal,
    text_message,
    tool_call,
    tool_result,
    transition,
)

app = QApplication.instance() or QApplication([])

ROLE_USER = "user"


# ---------------------------------------------------------------- 工具
def harness_view(messages, *, turn_id="turn:t1", reasoning_expanded=False, identity=None):
    """一串线缆消息 → 生产同一条 canonical 折叠出来的投影视图。

    `identity` ＝ 这一窗的 (sessionId, branchId)：真实帧**每一条**都带这两格
    （`Projection.session_id` / `branch_id`），迟到帧守卫（`_view_belongs_elsewhere`）
    拿它与 lane 的规范 session token 逐维比。feed 给 lane 的视图走 `_lane_view`，
    身份从 lane 取；只在本文件里读投影、不经过 lane 的那些不必给。
    """
    harness = projection_mod.HarnessProjection(
        canonical.SessionProjection(), turn_id=turn_id,
        reasoning_expanded=reasoning_expanded)
    for index, message in enumerate(messages, start=1):
        renumbered = dict(message)
        if "sequence" in renumbered:
            renumbered["sequence"] = index
        harness.apply(_stamped(renumbered, identity))
    return harness.snapshot()


def _lane_view(lane, messages, **kwargs):
    """一份**带着这一窗真实会话身份**的视图（身份与 lane 同源，不是另编一个）。"""
    return harness_view(messages, identity=_lane_identity(lane), **kwargs)


def _lane_identity(lane):
    """lane 眼里这一窗的**规范身份**（规范 session token + 此刻该用的分支）。

    分支取"登记表里那条，没有就是默认分支"——与 `HarnessAssistant.identity()` 同一条
    口径；空串不是"随便哪个分支"，canonical 也不收（identity 里的 branchId 必须是
    namespaced id），所以这里必须落成 `BRANCH_DEFAULT`。
    """
    from pet.assistant import harness_session as session_mod

    return (lane.harness_session_id(),
            lane._current_recall_branch() or session_mod.BRANCH_DEFAULT)


def _stamped(message, identity):
    """把线缆消息的身份换成这一窗的（`identity` 为空 ⇒ 原样返回）。"""
    if not identity:
        return message
    session_id, branch_id = identity
    stamped = dict(message)
    stamped["identity"] = _identity_block(stamped.get("identity"), session_id, branch_id)
    params = stamped.get("params")
    if isinstance(params, dict) and isinstance(params.get("identity"), dict):
        stamped["params"] = dict(params, identity=_identity_block(
            params["identity"], session_id, branch_id))
    return stamped


def _identity_block(block, session_id, branch_id):
    return dict(block or {}, sessionId=session_id, branchId=branch_id)


def _bubble(panel):
    return panel._active_bubble()


# ================================================================ E-UI 1
def test_eui_01_read_edit_exec_are_three_cards_and_the_row_names_the_running_action():
    """读→编辑→执行：三张**身份不同**的卡；工具在跑时状态行点名当前动作。

    §3.3：工具运行期状态行必须写「正在调用工具 · <动作> <目标>」，不许写「正在写回答」
    ——后者是另一种状态（模型在写正文），用户按它判断"还要不要等"。
    """
    view = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, "op:read", name="read_file", effect="read", target="/w/a.py"),
        transition(3, "op:read", "started"),
        tool_result(4, "op:read", "committed", summary="read 120 lines"),
        tool_call(5, "op:edit", name="edit_file", effect="write", target="/w/a.py"),
        transition(6, "op:edit", "started"),
        tool_result(7, "op:edit", "committed", summary="1 hunk applied"),
        tool_call(8, "op:exec", name="exec", effect="exec", target="pytest -q"),
        transition(9, "op:exec", "started"),
    ])
    rows = {row.operation_id for row in view.tools}
    assert rows == {"op:read", "op:edit", "op:exec"}, "三次调用必须是三张卡"

    running = [row for row in view.tools if row.running]
    assert [row.operation_id for row in running] == ["op:exec"]
    assert "正在调用工具" in view.note, view.note
    assert "执行命令" in view.note or "exec" in view.note, view.note
    assert "正在写回答" not in view.note, (
        "工具在跑时状态行不许写「正在写回答」——那不是这一刻的事实")


def test_eui_01b_a_running_tool_row_carries_its_own_elapsed():
    """§3.3：运行中那一行要有**自己的**秒数（不是整轮一个数）。

    起止都用同一个可注入时钟：卡第一次看到这个 operation 的时刻就是这一行的起点。
    """
    from pet.assistant import cards as cards_mod

    now = {"t": 100.0}
    bubble = cards_mod.AssistantBubble(
        cards_mod.ROLE_ASSISTANT, "", clock=lambda: now["t"])
    try:
        view = harness_view([
            tool_call(1, "op:exec", name="exec", effect="exec", target="pytest -q"),
            transition(2, "op:exec", "started"),
        ])
        row = view.tools[0]
        bubble.upsert_tool(row)
        label = bubble.step_text_for(("turn:t1", "op:exec"))
        assert label is not None
        assert "秒" not in label, f"刚看到这一行时不该已经写出秒数：{label}"

        now["t"] += 3.0
        bubble.tick_elapsed()
        label = bubble.step_text_for(("turn:t1", "op:exec"))
        assert "3 秒" in label, f"运行中的工具行要显示自己的真实耗时：{label}"

        # 结果回来之后秒数**钉住**（运行中才是"到现在为止"）
        now["t"] += 100.0
        view2 = harness_view([
            tool_call(1, "op:exec", name="exec", effect="exec", target="pytest -q"),
            transition(2, "op:exec", "started"),
            tool_result(3, "op:exec", "committed", summary="ok"),
        ])
        bubble.upsert_tool(view2.tools[0])
        bubble.tick_elapsed()
        label = bubble.step_text_for(("turn:t1", "op:exec"))
        assert "3 秒" in label, f"终态之后秒数不许再涨：{label}"
    finally:
        bubble.deleteLater()
        _pump_deferred()


# ================================================================ E-UI 3
def test_eui_03_verification_verdicts_are_three_distinct_sentences():
    """验证三档（通过 / 没通过 / 没人判过）必须是三句不同的话。

    §3.4：没跑过就不许说"正在验证"，跑完没结论不许说"通过"。
    """
    passed = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        text_message(2, "改好了。"),
        terminal(3, "completed", [{"code": "completed_verified"}],
                 verificationId="verification:v1"),
    ])
    judged = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        text_message(2, "改好了。"),
        terminal(3, "failed", [{"code": "verification_failed"}],
                 verificationId="verification:v1"),
    ])
    nobody = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        text_message(2, "改好了。"),
        terminal(3, "failed", [{"code": "verification_inconclusive"}]),
    ])
    texts = [passed.summary, judged.summary, nobody.summary]
    assert len(set(texts)) == 3, texts
    # 判过、不成立 = 关于工作的结论（没做成）；没人判过 = 结果待确认（用户话术）
    assert judged.recovery_kind == "failed"
    assert nobody.verification_status == "unverified"
    assert "结果待确认" in nobody.summary
    assert "结果待确认" not in judged.summary


# ================================================================ E-UI 6 / 7
def test_eui_06_a_completed_turn_offers_no_failure_card():
    """§3.9 / F05：成功的一轮不许出现"没做成"的卡。"""
    view = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        text_message(2, "改好了。"),
        terminal(3, "completed", [{"code": "completed_verified"}],
                 verificationId="verification:v1"),
    ])
    assert view.recovery_kind == "", view.recovery_offer()
    assert view.recovery_offer().show is False
    assert view.summary == "完成"


def test_eui_07_inconclusive_reads_as_delivered_unverified_not_as_failure():
    """§3.10 / 裁决 6：「没人判过」不是「没做成」。

    主状态必须是**交付**口径（已交付 / 已回复 + 结果待确认），配色不得是失败红；
    运行四态保持不变（仍是 failed）——只在呈现层分开。
    """
    view = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, "op:write", name="write_file", effect="write", target="/w/r.md"),
        transition(3, "op:write", "started"),
        tool_result(4, "op:write", "committed", summary="written"),
        text_message(5, "报告写好了。"),
        terminal(6, "failed", [{"code": "verification_inconclusive"}],
                 pendingItems=["缺一条可执行的检查命令"]),
    ])
    assert view.terminal_state == "failed", "运行四态不新造第五态"
    assert view.delivery_status == "delivered"
    assert view.verification_status == "unverified"
    assert "结果待确认" in view.summary, view.summary
    assert "没做成" not in view.summary, view.summary
    assert view.summary_kind != "failed", "「没人判过」不许画成失败红"
    assert report_mod.is_inconclusive(view.outcome_code)


def test_eui_07b_a_pure_chat_answer_says_replied_not_delivered():
    """没有动过东西的一轮说「已回复」，动过东西的说「已交付」——两句话都不冒充做成。"""
    view = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        text_message(2, "答案是 42。"),
        terminal(3, "failed", [{"code": "verification_inconclusive"}]),
    ])
    assert view.delivery_status == "answered"
    assert "已回复" in view.summary, view.summary


# ================================================================ E-UI 8
def test_eui_08_a_failed_turn_keeps_its_pending_items_and_retry_entry():
    """§3.11 / F13：失败轮的未完成项逐条上屏，重试入口在状态行。"""
    view = harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, "op:x", name="exec", effect="exec", target="pytest"),
        transition(3, "op:x", "started"),
        tool_result(4, "op:x", "failed", errorClass="timeout"),
        terminal(5, "failed", [{"code": "provider_error"}],
                 pendingItems=["tests/test_a.py 没跑", "报告没写"]),
    ])
    assert view.recovery_kind == "failed"
    offer = view.recovery_offer()
    assert "tests/test_a.py 没跑" in offer.detail
    assert "报告没写" in offer.detail
    assert view.summary_kind == "failed"


# ================================================================ E-UI 10
def test_eui_10_a_tool_storm_keeps_the_true_total_and_the_unknown_items():
    """§3.3 / F07：129 次调用之后计数不缩水，未知项不消失。"""
    messages = [durable("user_intent", {"submissionId": "submission:s1"}, 1)]
    sequence = 2
    for index in range(129):
        operation = f"op:{index}"
        messages.append(tool_call(sequence, operation, name="read_file",
                                  effect="read", target=f"/w/f{index}.txt"))
        sequence += 1
        messages.append(transition(sequence, operation, "started"))
        sequence += 1
        outcome = "outcome_unknown" if index == 0 else "committed"
        messages.append(tool_result(sequence, operation, outcome))
        sequence += 1
    view = harness_view(messages)
    assert view.tools_total == 129
    assert view.tools_shown == projection_mod.MAX_TOOL_ROWS
    assert view.tools_window_note == f"共 129 条，展示最近 {projection_mod.MAX_TOOL_ROWS} 条"
    assert "op:0" in view.unknown_facts, "第 1 条未知操作被裁出窗口后事实仍要保留"


# ================================================================ E-UI 12
def test_eui_12_a_long_path_is_elided_on_the_row_and_kept_in_the_tooltip():
    """§3.3 / E-UI 12：长路径在行内要短，但**完整值仍能在界面里读到**。"""
    from pet.assistant import cards as cards_mod

    deep = "/very/deep/" + "d" * 120 + "/target_file.py"
    view = harness_view([
        tool_call(1, "op:read", name="read_file", effect="read", target=deep),
        transition(2, "op:read", "started"),
    ])
    row = view.tools[0]
    assert len(row.step_line) <= 80, row.step_line
    assert deep in row.detail_text, "完整路径必须能在明细/tooltip 里读到"
    card = cards_mod.tool_card(row.as_dict())
    assert card is not None
    assert deep in card["detail"]


# ================================================================ E-Q 队列
def _sent_text(service, index: int) -> str:
    """`service.sent[-1]` 那一份请求正文（`_FakeService` 收的是消息 dict 列表）。"""
    messages = service.sent[index][0]
    return "\n".join(str(dict(message).get("content") or "") for message in messages)


def _busy_panel(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    panel.set_input_text("长任务")
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    assert panel._busy is True
    return panel, service


def test_eq_1_a_busy_send_is_queued_instead_of_interrupting_the_turn(tmp_path):
    """§3.13 / §4：回合进行中提交 → 入队（不打断、不丢弃、不新派回合）。"""
    panel, service = _busy_panel(tmp_path)
    try:
        assert panel.queue_count() == 0
        panel.set_input_text("顺便把日志也看一眼")
        panel.send_message()
        app.processEvents()
        assert len(service.sent) == 1, "忙时提交不许立刻派发新回合"
        assert panel.queue_count() == 1, "这句话应该进队列"
        assert panel.queued_items() == ("顺便把日志也看一眼",)
        assert panel.input_text() == "", "入队之后输入区清空"
        assert panel.queue_strip.isVisibleTo(panel), "队列条必须出现"
        assert "排队" in panel.queue_strip.summary_text()
        # 不许悄悄插进正在跑的这一轮（steering 只有显式 Ctrl+Enter 才做）
        assert "顺便把日志也看一眼" not in _sent_text(service, -1)
        assert panel.send_button.accessibleName() == "发送"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_2_the_queue_is_dispatched_one_turn_at_a_time_in_order(tmp_path):
    """§3.13：一条 = 一个回合，按提交顺序；终态之后自动派发下一条。"""
    panel, service = _busy_panel(tmp_path)
    try:
        for text in ("第二件", "第三件"):
            panel.set_input_text(text)
            panel.send_message()
            app.processEvents()
        assert panel.queue_count() == 2
        assert len(service.sent) == 1

        service.finished.emit(service.sent[-1][2], "答 0")
        app.processEvents()
        assert len(service.sent) == 2, "第一个回合结束之后应该派发队列里的第一条"
        assert "第二件" in _sent_text(service, -1)
        assert panel.queue_count() == 1, "派出去的那一条要从队列里摘掉"

        rid = service.sent[-1][2]
        service.started.emit(rid)
        app.processEvents()
        service.finished.emit(rid, "答 1")
        app.processEvents()
        assert len(service.sent) == 3
        assert "第三件" in _sent_text(service, -1)
        assert panel.queue_count() == 0
        assert panel.queue_strip.isVisibleTo(panel) is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_3_stop_wins_and_keeps_the_queue_without_auto_dispatch(tmp_path):
    """§3.13 / 裁决：停止优先于队列——队列保留，但绝不自动发。"""
    panel, service = _busy_panel(tmp_path)
    try:
        panel.set_input_text("排队的一件")
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1
        panel.stop_button.click()
        app.processEvents()
        rid = service.sent[-1][2]
        service.stopped.emit(rid)
        app.processEvents()
        assert len(service.sent) == 1, "用户按了停止，队列里的那条不许自动发出"
        assert panel.queue_count() == 1, "队列必须保留（用户的消息不许丢）"
        assert panel.queue_strip.isVisibleTo(panel)
        assert "停止" in panel.queue_strip.summary_text() or "手动" in (
            panel.queue_strip.summary_text()), panel.queue_strip.summary_text()
        # 用户自己点「发出」才发
        panel.queue_strip.send_now_button.click()
        app.processEvents()
        assert len(service.sent) == 2
        assert panel.queue_count() == 0
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_4_a_full_queue_rejects_the_new_one_and_keeps_the_input(tmp_path):
    """§3.13：满队列拒收新的一条，**输入区原样保留**，已排队的条目不丢。"""
    panel, service = _busy_panel(tmp_path)
    try:
        for index in range(panel.queue_limit()):
            panel.set_input_text(f"第 {index} 件")
            panel.send_message()
            app.processEvents()
        assert panel.queue_count() == panel.queue_limit()
        panel.set_input_text("第九件")
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == panel.queue_limit(), "满队列不许丢已排队的"
        assert panel.input_text() == "第九件", "被拒的那一条必须留在输入区"
        assert "满" in panel.attachment_notice_text() or "上限" in (
            panel.attachment_notice_text())
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_5_undo_only_touches_the_queue(tmp_path):
    """§3.13 + R0：单条 ✕ 是**撤回并编辑**（正文回到输入区），「全部取消」只动队列。

    2026-11-22 R0 改了单条那一步的契约：以前它只是"从队列里删掉"，用户的字就再也
    找不回来；现在它把那一句还给输入区（`tests/test_assistant_queue_recall.py` 是
    这条契约的详细守卫）。「全部取消」仍是明确的丢弃——只动队列，不碰输入区。
    """
    panel, service = _busy_panel(tmp_path)
    try:
        for text in ("甲", "乙"):
            panel.set_input_text(text)
            panel.send_message()
            app.processEvents()
        assert panel.queued_items() == ("甲", "乙")
        panel.queue_strip.remove_at(0)
        app.processEvents()
        assert panel.queued_items() == ("乙",)
        assert panel.input_text() == "甲", "撤回的这一条要回到输入区（不是消失）"
        assert len(service.sent) == 1, "撤回不许产生新回合"
        panel.set_input_text("")  # 用户自己把撤回的那句删掉了
        panel.queue_strip.clear_button.click()
        app.processEvents()
        assert panel.queue_count() == 0
        assert len(service.sent) == 1
        assert panel.input_text() == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_6_explicit_steering_still_injects_into_the_running_turn(tmp_path):
    """§4：`Ctrl+Enter` 的插话能力仍在（K6A 没有被队列替代）。"""
    panel, service = _busy_panel(tmp_path)
    try:
        panel.set_input_text("顺便看一眼日志")
        panel.send_message(steer=True)
        app.processEvents()
        queue = service.sent[-1][1].steering
        assert queue is not None and queue.pending_count == 1, "显式插话要进这一轮的补充队列"
        assert panel.queue_count() == 0, "插话不进回合队列"
        assert len(service.sent) == 1
        assert panel.input_text() == ""
        # 显式插话必须有真的键盘入口（§4）：`Ctrl+Enter` 挂在面板上，焦点在输入框里也生效。
        from PySide6.QtGui import QKeySequence

        shortcut = getattr(panel, "_steer_send_shortcut", None)
        assert shortcut is not None, "没有 Ctrl+Enter 入口 = 插话能力实际上拿不到"
        assert shortcut.key() == QKeySequence("Ctrl+Return")
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ E-UI 2 / 11
def _approval_request():
    """一条真实的 `approval.request` 线缆消息 + 它前面的权限判定（生产同一条折叠）。"""
    return [
        tool_call(1, "operation:o1", name="write_file", effect="write"),
        transition(2, "operation:o1", "authorized", from_state="intent"),
        durable("permission_decision", {
            "requestId": "request:perm1",
            "decision": "ask",
            "decisionReason": "config_ask",
            "ruleSource": "policy_config",
            "permissionRevision": 3,
            "hardGuard": {"evaluated": True, "verdict": "ask", "ruleIds": []},
            "targetBinding": {"normalizedTarget": "/tmp/a.txt",
                              "toolImplementationVersion": "1.0.0",
                              "operationId": "operation:o1"},
        }, 3),
        {"jsonrpc": "2.0", "method": "approval.request", "params": {
            "identity": dict(IDENTITY), "requestId": "request:perm1",
            "approvalRevision": 1, "expiresAt": "2026-02-01T10:05:00Z",
            "targetDigest": "sha256:" + "c" * 64,
            "summary": "写文件 /tmp/a.txt", "options": ["allow", "deny"],
            "notificationId": "notification:n1"}},
    ]


def _lane_panel(tmp_path):
    """真实面板 + 真实接线层（投影一行都不替换）。"""
    from pet.assistant import harness_session as session_mod
    from pet.assistant import panel as asst_panel
    from pet.config import Config

    base = tmp_path / "config-root"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_PIPE)
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    return asst_panel.AssistantPanel(config, service=_FakeService())


def test_eui_02_an_approval_shows_the_bar_and_never_yanks_the_reader(tmp_path, monkeypatch):
    """行内审批不重复挂横幅，不抢滚动，点按钮后才把回复交给当前回合。"""
    from types import SimpleNamespace

    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        panel.show()
        panel._add_bubble(ROLE_USER, "写入这份文件", follow=False)
        _pump_deferred()
        panel._stick_to_bottom = False          # 用户已经上翻在读历史
        lane.on_view(_lane_view(lane, _approval_request()))
        _pump_deferred()
        assert panel._stick_to_bottom is False, "审批不许强制恢复跟随"
        bar = lane.need_confirm_bar()
        assert bar is None or bar.isHidden(), "内联审批不应重复挂横幅"
        card = lane._approval_card
        assert card is not None
        # 审批卡的真实挂载点是**输入栏上方那一格**（`_approval_panel_container`），
        # 不是消息流：塞进消息流就等于每来一条审批把正文顶掉一截。
        assert panel._approval_panel_container.isAncestorOf(card), (
            "审批卡挂在输入栏上方的审批槽里", card.parent())
        assert panel._approval_panel_layout.indexOf(card) >= 0, "卡是这一格的布局项"
        assert not panel.conversation_body.isAncestorOf(card), "审批不再塞进消息流"
        bottom_layout = panel.composer.parentWidget().layout()
        assert (bottom_layout.indexOf(panel._approval_panel_container)
                < bottom_layout.indexOf(panel.composer)), "审批槽在输入栏上方"
        assert "写文件 /tmp/a.txt" in card.question_label.text()
        for button in (card.allow_button, card.deny_button):
            assert button.isVisibleTo(panel) and button.isEnabled()
        assert "已允许" not in card.question_label.text()
        assert "已允许" not in card.info_label.text()
        assert panel.state_text() in ("",) or "确认" in panel.state_text(), panel.state_text()
        replies = []
        with monkeypatch.context() as patch:
            patch.setattr(lane, "turn", SimpleNamespace(approve=lambda *args: replies.append(args)))
            card.allow_button.click()
            assert wait_for_qt(card.is_resolved, 5), "审批回执没有落卡"
        assert replies == [("request:perm1", "allow")]
        # 服务端确认之后卡才记下"已允许"，按钮才点不动
        assert card.is_resolved()
        assert "已允许" in card._resolved, card._resolved
        assert not card.allow_button.isEnabled() and not card.deny_button.isEnabled()
        assert card.question_label.text() == "允许肥鱼写文件 /tmp/a.txt吗？"
        # 回执**落在卡上**（那条只读事实行），卡不当场销毁：同一个 tick 里
        # `deleteLater()` 掉的控件一次都没被画出来过，审批成功就等于零回执。
        # 它留在坞里当证据，直到这一轮结束 / 来了下一条审批 / 面板收口。
        assert lane._approval_card is card
        assert card.hint_label.isVisibleTo(card) and "已允许" in card.hint_text(), (
            card.hint_text())
        assert panel._approval_panel_container.isVisibleTo(panel)
        assert panel._stick_to_bottom is False
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


# ================================================================ E-UI 5
def test_eui_05_cancel_says_stopping_not_stopped_and_holds_the_queue(tmp_path):
    """§3.8：回执 ≠ 终态（`正在停止…` ≠ `已停下`）；停下之后队列保留、不自动发。"""
    panel, service = _busy_panel(tmp_path)
    try:
        panel.set_input_text("排队的一件")
        panel.send_message()
        app.processEvents()
        assert panel.queue_count() == 1

        panel.stop_button.click()               # 停止入口
        app.processEvents()
        assert "停止" in panel.state_text(), panel.state_text()
        assert panel.state_text() != "已停下", "按下停止不是终态"

        service.stopped.emit(service.sent[-1][2])
        app.processEvents()
        assert "已停下" in panel.state_text(), panel.state_text()
        assert panel.queue_count() == 1, "停下不丢队列"
        assert panel.queue_held() is True, "停下之后队列不许自动派发"
        assert len(service.sent) == 1, "停下之后零新请求"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ E-UI 9
def test_eui_09_a_link_fault_never_keeps_the_panel_fake_busy(tmp_path):
    """§3.12 / F06：断链之后不许继续转圈；常显带给「重新连接」。"""
    from pet.harness_client import HarnessTransportClosed
    from pet.assistant import harness_session as session_mod

    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        panel._set_busy(True)
        lane.on_fault(session_mod.TurnFault(
            session_mod.FAULT_TRANSPORT, HarnessTransportClosed("pipe closed")))
        assert panel._busy is False, "断链之后不许继续显示「正在处理」"
        assert "未确认" in panel.state_text()
        # 断网是**自己一档**，不是 failed：failed 在状态行右端摆「重试」，而重发一条
        # 副作用未知的回合正是这一档明令禁止的事。动作位只留「重新连接」。
        assert panel.state_label.property("state") == lane_mod.STATE_UNCONFIRMED, (
            panel.state_label.property("state"))
        assert panel.state_action.isHidden(), "断网档不许给「重试」"
        bar = lane.need_confirm_bar()
        assert bar is not None and not bar.reconnect_button.isHidden()
        assert bar.jump_button.isHidden(), (
            "断网档只有「重新连接」一个动作：这时通常一张卡都没有，跳过去只会把带子清掉")
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


# ================================================================ E-UI 12（小窗）
def test_eui_12b_a_small_window_keeps_stop_send_and_queue_reachable(tmp_path):
    """§3.13 / E-UI 12：360×520 下停止键、发送键、队列条仍可见且可点。"""
    panel, service = _busy_panel(tmp_path)
    try:
        panel.resize(360, 520)
        panel.set_input_text("排队的一件")
        panel.send_message()
        app.processEvents()
        assert panel.queue_strip.isVisibleTo(panel)
        # 输入区空着时「发送」本来就不该亮（没有内容可发）；打一个字之后再核它的命中框。
        panel.set_input_text("再来一件")
        app.processEvents()
        for widget, name in ((panel.stop_button, "停止"),
                             (panel.send_button, "发送"),
                             (panel.queue_strip.clear_button, "全部取消")):
            assert widget.isVisibleTo(panel), f"{name}在小窗里必须可见"
            assert widget.isEnabled(), f"{name}在小窗里必须可点"
            assert widget.width() > 0 and widget.height() > 0, f"{name}的命中框为零"
        assert len(service.sent) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_7_a_queue_from_another_session_is_never_auto_sent(tmp_path):
    """§3.13：换了会话之后，上一个会话排的消息**不许自动发**（也不许丢）。

    串台的后果是"你在 A 会话排的话被发进 B 会话"，而 B 的上下文完全不同——那比丢了
    更难查。所以自动派发这一条路在会话不匹配时一律停手，队列条如实写"属于上一个会话"，
    只有用户自己按「发出」才发。
    """
    panel, service = _busy_panel(tmp_path)
    try:
        # 直接把这句放进队列并标成**别条会话**的（走的就是面板真正用的那个队列对象与
        # 自动派发判据；这里不新造一条旁路）。
        offered = panel._turn_queue.offer(
            "A 会话里排的一句话", session_id="session:another")
        assert offered.accepted
        panel._sync_queue_strip()
        assert panel.queue_count() == 1
        assert "上一个会话" in panel.queue_strip.summary_text(), (
            panel.queue_strip.summary_text())

        before = len(service.sent)
        service.finished.emit(service.sent[-1][2], "答")
        app.processEvents()
        assert len(service.sent) == before, "跨会话的排队消息不许自动发出"
        assert panel.queue_count() == 1, "跨会话也不许丢"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_eq_8_closing_the_window_moves_the_queue_back_into_the_input(tmp_path):
    """§3.13 兜底：关窗时队列里没发的话不许消失——搬回输入区并落成草稿。

    队列只活在窗口对象里；窗口一销毁，没发出去的那几句就再也找不回来了，而那是用户
    **自己打的字**。所以在关窗这一条路上把它们搬回输入区（多条按原顺序连起来），再走
    既有的草稿落盘，下次打开这条会话原样还在。
    """
    panel, service = _busy_panel(tmp_path)
    try:
        for text in ("第一件", "第二件"):
            panel.set_input_text(text)
            panel.send_message()
            app.processEvents()
        assert panel.queue_count() == 2

        moved = panel.flush_queue_to_input()
        assert moved == 2
        assert panel.queue_count() == 0, "搬回输入区之后队列要清空（不许两处都留着）"
        box = panel.input_text()
        assert "第一件" in box and "第二件" in box, box
        assert box.index("第一件") < box.index("第二件"), "顺序必须是用户提交的顺序"
        assert len(service.sent) == 1, "搬回输入区不是\"发出去\""
        # 重复调用是安全的（没有队列时什么都不做）
        assert panel.flush_queue_to_input() == 0
        assert panel.input_text() == box
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ P1-3 缺口 1
def test_p13_the_running_action_reaches_the_panel_state_row(tmp_path):
    """P1-3 缺口 1：投影算出的动作要进**主界面状态行**，不是只进任务记录抽屉。

    修前 `on_view` 只把 `view.note` 交给 `_note_turn_job`，主界面整个回合停在
    「正在处理… · Harness」——用户看不到它现在在读哪个文件、跑哪条命令，得去抽屉里翻。

    三条一起钉：动作名真的出现在 `panel.state_text()`；动作变了状态行跟着变；
    工具结束之后旧动作不残留（换成了投影那一刻的真话，而不是原来那句）。
    """
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None

        lane.on_view(_lane_view(lane, [
            durable("user_intent", {"submissionId": "submission:s1"}, 1),
            tool_call(2, "op:exec", name="exec.run", effect="exec", target="pytest -q"),
            transition(3, "op:exec", "started"),
        ]))
        state = panel.state_text()
        assert "正在调用工具" in state, f"状态行没有说它在调工具：{state!r}"
        assert "pytest" in state, f"状态行没有点名在跑哪条命令：{state!r}"
        assert state != lane_mod.BUSY_STATE_TEXT, "有具体动作时不许还停在那句兜底"

        # 动作变了 → 状态行跟着变（不是只在开始时写一次）
        lane.on_view(_lane_view(lane, [
            durable("user_intent", {"submissionId": "submission:s1"}, 1),
            tool_call(2, "op:exec", name="exec.run", effect="exec", target="pytest -q"),
            transition(3, "op:exec", "started"),
            tool_result(4, "op:exec", "committed", summary="ok"),
            tool_call(5, "op:read", name="fs.read", effect="read", target="/w/a.py"),
            transition(6, "op:read", "started"),
        ]))
        state = panel.state_text()
        assert "读取文件" in state, f"新的动作没有盖上旧的：{state!r}"
        assert "pytest" not in state, f"上一个动作还留在状态行上：{state!r}"

        # 工具结束（这一轮还在跑）→ 旧动作不残留，换成投影这一刻的那一句
        lane.on_view(_lane_view(lane, [
            durable("user_intent", {"submissionId": "submission:s1"}, 1),
            tool_call(2, "op:exec", name="exec.run", effect="exec", target="pytest -q"),
            transition(3, "op:exec", "started"),
            tool_result(4, "op:exec", "committed", summary="ok"),
        ]))
        state = panel.state_text()
        assert "正在调用工具" not in state, f"工具已经结束，状态行还在说在调：{state!r}"
        assert "pytest" not in state, f"工具已经结束，旧动作还挂着：{state!r}"
        assert state, "这一轮还在跑：状态行不许被清成空白"

        # 长一点的 note 也不许把状态行撑开（口径与账本/底部状态行同一条：截断 + 全文进 tooltip）
        deep = "/very/deep/" + "d" * 120 + "/target_file.py"
        lane.on_view(_lane_view(lane, [
            durable("user_intent", {"submissionId": "submission:s1"}, 1),
            tool_call(2, "op:a", name="exec.run", effect="exec", target="pytest -q"),
            transition(3, "op:a", "started"),
            tool_call(4, "op:b", name="fs.read", effect="read", target=deep),
            transition(5, "op:b", "started"),
        ]))
        state = panel.state_text()
        assert "读取文件" in state, state
        assert len(state) <= 30, f"状态行被撑开了：{state!r}"
        assert "已截断" in state, f"截断了就要看得出来（别留半条路径）：{state!r}"
        assert "target_file.py" in panel.state_label.toolTip(), "截断了就把全文放进 tooltip"

        # 下一轮**逐字相同**的动作：去重按回合算，新一轮第一次动作必须重新写一次
        writes = []
        original = panel._set_state

        def _spy(text, **kwargs):
            writes.append(text)
            return original(text, **kwargs)

        panel._set_state = _spy
        try:
            lane.on_view(_lane_view(lane, [
                durable("user_intent", {"submissionId": "submission:s1"}, 1),
                tool_call(2, "op:a", name="exec.run", effect="exec", target="pytest -q"),
                transition(3, "op:a", "started"),
                tool_call(4, "op:b", name="fs.read", effect="read", target=deep),
                transition(5, "op:b", "started"),
            ], turn_id="turn:t2"))
        finally:
            panel._set_state = original
        assert writes and "读取文件" in writes[-1], (
            f"新一轮同一个动作被上一轮的去重吞掉了（状态行一次都没重写）：{writes!r}")
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


# ================================================================ P1-3 缺口 1b（W76）
class _Question:
    """`harness_client.QuestionRequest` 的最小替身（接线层只读原帧与路由身份）。"""

    def __init__(self, raw):
        self.raw = raw

    @property
    def route_identity(self):
        class _Route:
            session_id = "session:s1"
            branch_id = "branch:b1"

        return _Route()


def _question_raw(seconds: float = 30.0) -> dict:
    import datetime as _dt

    deadline = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=seconds)
    return {
        "identity": {"sessionId": "session:s1", "branchId": "branch:b1",
                     "turnId": "turn:t1", "operationId": "operation:o1",
                     "requestId": "request:q1"},
        "questionId": "question:q1",
        "questionRevision": 1,
        "question": "你想给这个项目起个什么名字？",
        "options": ["选项甲", "选项乙"],
        "defaultAnswer": "按我的理解先做，名字用「肥鱼」",
        "expiresAt": deadline.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "operationId": "operation:o1",
        "requestId": "request:q1",
    }


def _asking_view(identity=None):
    """模型调了 `user.ask`，工具正在跑（= 人在被问）。

    `identity` 走 `harness_view` 的同一条口径：喂给 lane 时用它给的两格。
    """
    return harness_view([
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, "op:ask", name="user.ask", effect="read",
                  target="你想给这个项目起个什么名字？"),
        transition(3, "op:ask", "started"),
    ], identity=identity)


def _release_harness(panel) -> None:
    """把这一例自己起的 Harness 服务关掉（面板析构**不会**收它）。

    `AssistantPanel.__init__` → `refresh_sessions()` → `lane.session_metas()` →
    `assistant.client()` 会真起一个 `pet-harness serve`（`--profile profile:local`），而这个
    supervisor 不在 `supervisor._SHARED` 注册表里，所以 `conftest` 的
    `_drain_shared_harness_supervisors` 够不到它——不显式关就留一个孤儿管道占着
    `profile:local`（W75 §3.5 的那口坑）。
    """
    lane = getattr(panel, "_harness_lane", None)
    assistant = getattr(lane, "_assistant", None) if lane is not None else None
    if assistant is None:
        return
    try:
        assistant.close()
    except Exception:  # noqa: BLE001 - 收口失败不该把用例变成错误
        pass


def test_p13b_waiting_for_the_human_is_never_reported_as_a_tool_call():
    """`user.ask` 在跑 ≠ "正在调用工具"：那一刻的事实是**在等你**（W75-G5 第 5 项）。

    真机：提问卡已经上屏、停止键亮着，状态行写的是
    `正在调用工具 · user.ask…（已截断）`——用户看不出"它在等我"，只看出"它在调工具"。
    投影知道这是哪一件工具，所以"这一问在等谁"必须由投影说清楚。
    """
    view = _asking_view()
    assert view.note == "正在等你的回答", (
        f"问人的那一刻状态行必须说在等回答，而不是在调工具：{view.note!r}")


def test_p13c_the_question_owns_the_state_row_until_it_is_answered(tmp_path):
    """等待只由提问行表达；截止时间在卡提示里，不在输入区上方重复一行。"""
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        lane.on_question(_Question(_question_raw(30.0)))
        _pump_deferred()
        assert panel.state_text() == ""
        card = lane.pending_question()
        assert card is not None and not card.isHidden()
        tip = card.toolTip()
        assert "最多" in tip and "秒" in tip, tip

        lane.on_view(_asking_view(_lane_identity(lane)))
        _pump_deferred()
        assert panel.state_text() == ""
        assert lane.pending_question() is card
    finally:
        _release_harness(panel)
        panel.deleteLater()
        _pump_deferred()


def test_p13d_nothing_observed_is_reported_as_waiting_for_the_model():
    """一条流、一件工具都还没来：那一刻的事实是"在等模型"，不是"在思考"。

    "正在思考"是一个**阶段名**：模型还没吐任何字节时写它，等于替用户编了一个进度。
    """
    view = harness_view([durable("user_intent", {"submissionId": "submission:s1"}, 1)])
    assert view.note == "正在等模型", f"没有观测到任何动作时不许编阶段名：{view.note!r}"


def test_p13e_a_question_past_its_deadline_stops_claiming_we_are_waiting(tmp_path):
    """过点了就不再自称"在等你"：那一问的截止时间是它自己声明的。

    留下的卡还挂着（收口是服务端的事），但状态行不许再写一个已经过去的截止时间——
    "最多 0 秒"比不说更糟。
    """
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        lane.on_question(_Question(_question_raw(-5.0)))
        _pump_deferred()
        state = panel.state_text()
        assert "等你回答" not in state, f"这一问早就过点了，还自称在等：{state!r}"
        assert lane.pending_question() is None, "过点的提问不算「还在等」"
    finally:
        _release_harness(panel)
        panel.deleteLater()
        _pump_deferred()


def test_p13f_a_question_without_a_deadline_does_not_invent_seconds(tmp_path):
    """没声明截止时间：提问行仍在，但不写「最多 0 秒」，也不新增状态行。"""
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        raw = _question_raw(30.0)
        raw.pop("expiresAt")
        lane.on_question(_Question(raw))
        _pump_deferred()
        assert panel.state_text() == ""
        card = lane.pending_question()
        assert card is not None, "没写截止时间仍然是「在等你」"
        assert "最多 0 秒" not in card.toolTip()
    finally:
        _release_harness(panel)
        panel.deleteLater()
        _pump_deferred()


def test_p13g_the_activity_note_takes_over_once_the_question_is_answered(tmp_path):
    """答完之后让位结束：真实动作重新上状态行（等待那一格不是永久占位）。"""
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        lane.on_question(_Question(_question_raw(30.0)))
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None
        card.conclude("answered", "选项甲")
        _pump_deferred()
        assert lane.pending_question() is None, "答过的那一问不再算「还在等」"

        lane.on_view(_lane_view(lane, [
            durable("user_intent", {"submissionId": "submission:s1"}, 1),
            tool_call(2, "op:exec", name="exec.run", effect="exec", target="pytest -q"),
            transition(3, "op:exec", "started"),
        ]))
        _pump_deferred()
        state = panel.state_text()
        assert "正在调用工具" in state and "pytest" in state, (
            f"问题答完之后活动播报要接回来：{state!r}")
    finally:
        _release_harness(panel)
        panel.deleteLater()
        _pump_deferred()
