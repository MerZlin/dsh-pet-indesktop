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
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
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


def test_p13d_nothing_observed_is_reported_as_waiting_for_the_model():
    """一条流、一件工具都还没来：那一刻的事实是"在等模型"，不是"在思考"。

    "正在思考"是一个**阶段名**：模型还没吐任何字节时写它，等于替用户编了一个进度。
    """
    view = harness_view([durable("user_intent", {"submissionId": "submission:s1"}, 1)])
    assert view.note == "正在等模型", f"没有观测到任何动作时不许编阶段名：{view.note!r}"
