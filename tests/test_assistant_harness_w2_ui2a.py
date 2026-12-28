# -*- coding: utf-8 -*-
"""H0 W2 Lane UI2a：Agent 呈现与恢复的诚实性（F04/F05/F06/F11/F12/F13/X5/B19）。

这一批的共同病根是**界面比事实说得更满**：

* F04 图片没发却说"已发送"（`--capabilities` 里有这个参数就当支持，连
  `{"imageInput": false}` 也命中；通知还在真正提交之前）；
* F05 成功回合也弹「这一轮没有做成」的恢复卡（`can_continue` 对所有无 pending 的
  终态都成立，卡标题写死失败）；
* F06 消费线程异常只写 `self.error`，没有按回合送 GUI 的出口，断链之后界面一直假忙；
* F11 审批 RPC 失败也留下"已允许/已拒绝"（先拿 `ok` 再无条件 resolve）；
* F12 审批/恢复卡把正在读历史的用户拽到底部；
* F13 只有 `verification_inconclusive` 的 `pendingItems` 才上屏，预算耗尽/验证失败的
  未完成项被清掉；
* X5 工具行按拼接字符串去重（Lane PR 的 F09 身份化没接上生产）；
* B19 工具行没有受作用域保护的结果引用（`outputRef`）。

每条都是"先红后绿"：本文件在改实现之前必须是红的。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QToolButton  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import harness_context as context_mod  # noqa: E402
from pet.assistant import harness_projection as projection_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import terminal_report as report_mod  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.harness_client import SessionIdentity, projection as canonical  # noqa: E402

from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)
from tests.test_harness_projection import (  # noqa: E402
    IDENTITY,
    durable,
    terminal,
    tool_call,
    tool_result,
    transition,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()


# ---------------------------------------------------------------- 构造器
IDENTITY_OBJ = SessionIdentity(
    profile_id="profile:p1", backend_id="backend:local-harness",
    session_id="session:s1", branch_id="branch:b1",
)


def view_of(*messages):
    """一串线缆消息 → 投影视图（与生产同一条 canonical 折叠）。

    durable 序列必须从 1 连续（canonical 把洞当不可渲染状态），所以这里按到达顺序
    重编号——本文件只关心内容，不关心某条事件取第几个序号。
    """
    harness = projection_mod.HarnessProjection(canonical.SessionProjection(), turn_id="turn:t1")
    for index, message in enumerate(messages, start=1):
        renumbered = dict(message)
        if "sequence" in renumbered:
            renumbered["sequence"] = index
        harness.apply(renumbered)
    return harness.snapshot()


class _Provider:
    """`ProviderConfig` 的最小形状（只看视觉路由要用的那几个字段）。"""

    def __init__(self, *, same=True, vision_model="", model="kimi-k2",
                 base_url="https://api.moonshot.cn/v1", vision_base_url="",
                 vision_api_key="", max_tokens=2048):
        self.vision_same_as_chat = same
        self.vision_model = vision_model
        self.model = model
        self.base_url = base_url
        self.vision_base_url = vision_base_url
        self.vision_api_key = vision_api_key
        self.vision_api_key_ref = ""
        self.api_key = "sk-test"
        self.api_key_ref = ""
        self.max_tokens = max_tokens


class _ChatSettings:
    def __init__(self, provider):
        self.active_config = provider


class _Config:
    """只用 `get` / `chat_settings` 的配置替身。"""

    def __init__(self, provider=None, **values):
        self._values = dict(values)
        self._settings = _ChatSettings(provider) if provider is not None else None

    def get(self, key, default=None):
        return self._values.get(key, default)

    def chat_settings(self):
        if self._settings is None:
            raise RuntimeError("no settings")
        return self._settings


class _NoticePanel:
    """只够 `HarnessLane._report_image_transport` 用的面板替身。"""

    def __init__(self, config):
        self.config = config
        self.notices = []
        self.problems = []

    def _flash_attachment_notice(self, message):
        self.notices.append(str(message))

    def _show_attachment_problem(self, message, *, kind=""):
        self.problems.append(str(message))


# ================================================================ F04
def test_image_input_declaration_reads_the_json_truth_value():
    """`--capabilities` 里有这个参数 ≠ 支持：`{"imageInput": false}` 必须读成 False。

    修前的判据是 `"--capabilities" in " ".join(capability_args(provider))`：另一配
    视觉端点的那条路由返回的正是 `{"imageInput": false}`，于是**明确不支持**被读成
    "支持"，面板随后说"已发送"。
    """
    inline = _Provider(same=True)
    endpoint = _Provider(same=False, vision_model="qwen-vl-max",
                         vision_base_url="https://dashscope.aliyuncs.com/v1",
                         vision_api_key="sk-vision")
    unconfigured = _Provider(same=False, vision_model="qwen-vl-max")

    assert session_mod.image_input_declared(inline) is True
    assert session_mod.image_input_declared(endpoint) is False
    assert session_mod.image_input_declared(unconfigured) is None


def test_the_notice_before_submit_only_plans_the_send():
    """提交之前那句话只能说"计划"，说"已发送"就是替一个还没发生的动作作证。"""
    planned = context_mod.image_transport_notice(2, True)
    assert "计划" in planned or "将要" in planned
    assert "已按你的设置作为图片随请求发送" not in planned
    assert "已发送" not in planned


def test_the_six_image_transport_states_are_distinct():
    """支持/不支持/未知/坏图/超预算/提交失败六分支：状态与措辞都要分得开。"""
    states = {
        "planned": context_mod.image_transport_state(count=2, declared=True),
        "sent": context_mod.image_transport_state(count=2, declared=True, submitted=True),
        "unsupported": context_mod.image_transport_state(count=2, declared=False),
        "undeclared": context_mod.image_transport_state(count=2, declared=None),
        "bad_image": context_mod.image_transport_state(count=2, declared=True, refused=1),
        "over_budget": context_mod.image_transport_state(
            count=2, declared=True, over_budget=True),
        "submit_failed": context_mod.image_transport_state(
            count=2, declared=True, submitted=False),
    }
    assert states["planned"] == context_mod.IMAGE_SEND_PLANNED
    assert states["sent"] == context_mod.IMAGE_SEND_SENT
    assert states["unsupported"] == context_mod.IMAGE_SEND_UNSUPPORTED
    assert states["undeclared"] == context_mod.IMAGE_SEND_UNDECLARED
    assert states["bad_image"] == context_mod.IMAGE_SEND_BAD_IMAGE
    assert states["over_budget"] == context_mod.IMAGE_SEND_OVER_BUDGET
    assert states["submit_failed"] == context_mod.IMAGE_SEND_SUBMIT_FAILED
    assert len(set(states.values())) == 7

    texts = {
        state: context_mod.image_transport_text(2, state) for state in states.values()
    }
    assert len(set(texts.values())) == 7, "六个分支（加计划）必须各说各的"
    # 只有真正随请求提交出去的那一支才允许说"已"。
    assert "已" in texts[context_mod.IMAGE_SEND_SENT]
    for state, text in texts.items():
        if state == context_mod.IMAGE_SEND_SENT:
            continue
        assert "已发送" not in text and "已按你的设置作为图片随请求发送" not in text
    # 未发的每一支都要给出可操作下一步，而不是让用户以为模型看过。
    for state in (context_mod.IMAGE_SEND_UNSUPPORTED,
                  context_mod.IMAGE_SEND_UNDECLARED):
        assert "视觉路由" in texts[state]


# ================================================================ F05
def test_a_completed_turn_offers_no_failure_recovery_card():
    """成功回合不出失败恢复卡，`can_continue` 也不许对所有终态都成立。"""
    view = view_of(terminal(5, "completed", [{"code": "completed_verified"}],
                            verificationId="verification:v1"))
    assert view.terminal_state == "completed"
    assert view.can_continue is False
    offer = view.recovery_offer()
    assert offer.show is False


def test_each_terminal_kind_has_its_own_recovery_title():
    """cancelled / inconclusive / failed / budget 各说真实原因，标题逐条不同。"""
    cancelled = view_of(terminal(5, "cancelled", [{"code": "user_cancelled"}]))
    inconclusive = view_of(terminal(
        5, "failed", [{"code": "verification_inconclusive"}],
        partialResultsRef={"blobId": "blob:sha256:" + "a" * 64, "digest": "sha256:" + "a" * 64,
                           "totalBytes": 3, "durability": "fsynced"},
        pendingItems=["declare a verification command"]))
    failed = view_of(terminal(5, "failed", [{"code": "verification_failed"}]))
    budget = view_of(terminal(5, "budget_exhausted", [{"code": "budget_tokens"}]))

    offers = [view.recovery_offer() for view in (cancelled, inconclusive, failed, budget)]
    for offer in offers:
        assert offer.show is True
    titles = [offer.title for offer in offers]
    assert len(set(titles)) == 4, titles
    # 成功那一句不许出现在任何一个失败档的标题里。
    for title in titles:
        assert "做完了" not in title or "没" in title
    # 没人判过的那一档不许说"没做成"（D4.5-A8 的两件事不能合并）。
    assert "没做成" not in offers[1].title
    # 每个标题都要能在同一份投影的状态行里找到同一个结论依据。
    assert offers[1].title == projection_mod.RECOVERY_TITLE_INCONCLUSIVE
    for view, offer in zip((cancelled, failed, budget), (offers[0], offers[2], offers[3])):
        assert offer.detail


def test_the_state_line_and_recovery_card_do_not_contradict():
    """同一份终态：状态行、气泡结论、恢复卡标题不许互相否定。"""
    view = view_of(terminal(5, "failed", [{"code": "verification_inconclusive"}],
                            pendingItems=["declare a verification command"]))
    offer = view.recovery_offer()
    state_line = view.summary
    assert state_line, "状态行必须有话说"
    # 「没人判过」这一档：状态行说无法判定，恢复卡标题不许说"没做成"。
    assert report_mod.is_inconclusive(view.outcome_code)
    assert "没做成" not in state_line
    assert "没做成" not in offer.title


# ================================================================ F06
class _DeadClient:
    """一条"读不到事件"的连接：`next_event` 直接抛，模拟断链。"""

    def __init__(self, error):
        self._error = error
        self._projection = canonical.SessionProjection()

    def projection(self, identity):
        return self._projection

    def claim_consumer(self, owner):
        return True

    def release_consumer(self, owner):
        return None

    def next_event(self, timeout=None):
        raise self._error


def _fault_turn(error, **kwargs):
    turn = session_mod.HarnessTurn(
        _DeadClient(error), IDENTITY_OBJ, submission=None,
        terminal_timeout=kwargs.pop("terminal_timeout", 5.0), **kwargs)
    return turn


def test_a_consumer_fault_reaches_the_gui_without_a_fake_terminal():
    """真断管道：独立故障回调送到界面，且**不**伪造终态。"""
    from pet.harness_client import HarnessTransportClosed

    faults = []
    terminals = []
    turn = _fault_turn(HarnessTransportClosed("pipe closed"),
                       on_fault=faults.append, on_terminal=terminals.append)
    turn.start()
    turn.join(10.0)
    assert faults, "消费线程坏了必须有一条故障回调（修前只有 self.error 与日志）"
    fault = faults[0]
    assert fault.kind == session_mod.FAULT_TRANSPORT
    assert terminals == [], "断链不是 Harness 终态，不许伪造一条"
    assert fault.terminal_confirmed is False
    assert "未确认" in fault.text or "没有确认" in fault.text


def test_a_terminal_wait_timeout_is_its_own_fault_kind():
    """终态等待超时与真断管道分开验收。"""
    from pet.harness_client import HarnessTimeout

    faults = []
    terminals = []
    turn = _fault_turn(HarnessTimeout("no terminal"), terminal_timeout=0.15,
                       on_fault=faults.append, on_terminal=terminals.append)
    turn.start()
    turn.join(10.0)
    assert faults, "等不到终态也要有故障出口"
    assert faults[0].kind == session_mod.FAULT_TERMINAL_TIMEOUT
    assert terminals == []
    assert faults[0].kind != session_mod.FAULT_TRANSPORT


# ================================================================ F11
class _ApprovalTurn:
    """只够 `HarnessLane.answer` 用的回合替身：`approve` 直接抛。"""

    def __init__(self, error=None, result=None):
        self._error = error
        self._result = result
        self.calls = []

    def approve(self, request_id, decision):
        self.calls.append((request_id, decision))
        if self._error is not None:
            raise self._error
        return self._result

    def pending_approvals(self):
        return ()


def test_continuation_quotes_the_real_pending_items():
    """「继续」的载荷引用上一轮真实未完成项，不是一句通用"接着做"。"""
    view = view_of(terminal(5, "failed", [{"code": "verification_failed"}],
                            pendingItems=["run the acceptance suite",
                                          "write result.md"]))
    text = context_mod.continuation_text(view)
    assert "run the acceptance suite" in text
    assert "write result.md" in text


# ================================================================ X5
class _RecordingBubble:
    """只记录 `add_step` / `upsert_tool` 调用的气泡替身。"""

    def __init__(self):
        self.steps = []
        self.cards = {}

    def steps_text(self):
        return "\n".join(self.steps)

    def add_step(self, line):
        self.steps.append(str(line))

    def upsert_tool(self, cell, *, read_output=None):
        key = (str(getattr(cell, "turn_id", "") or ""),
               str(getattr(cell, "operation_id", "") or ""))
        self.cards[key] = cell


def test_the_real_bubble_accepts_the_production_tool_row_call():
    """真气泡必须接住生产那一句 `bubble.upsert_tool(row, read_output=...)`。

    Qt 排队信号的槽里抛异常只会打一行 traceback，用例本身还是绿的——所以这一条
    直接调真控件，把"签名接不上"这种事在测试里变成红的。
    """
    view = view_of(
        tool_call(1, "operation:o1", name="exec.run", target="/tmp/run.sh"),
        tool_result(2, "operation:o1", "succeeded", exitCode=0, outputRef=_blob_ref()),
    )
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT)
    try:
        bubble.upsert_tool(view.tools[0], read_output=lambda *a, **k: "page")
        assert bubble.steps.tool_call_count() == 1
        buttons = bubble.steps.findChildren(QToolButton, "assistant-step-output")
        assert buttons, "生产那一句接上之后，「详情」入口必须在真气泡里出现"
    finally:
        bubble.deleteLater()


# ================================================================ B19
def _blob_ref():
    return {"blobId": "blob:sha256:" + "b" * 64, "digest": "sha256:" + "b" * 64,
            "totalBytes": 9000, "durability": "fsynced", "reachable": True,
            "preview": "line 1"}


def test_tool_rows_carry_a_scoped_output_reference_and_exit_code():
    """`outputRef` 与退出码必须进工具行（修前两者都没有，用户只剩一句"失败"）。"""
    view = view_of(
        tool_call(1, "operation:o1", name="exec.run", target="/tmp/run.sh", effect="execute"),
        tool_result(2, "operation:o1", "failed", exitCode=124, errorClass="timeout",
                    truncated=True, outputRef=_blob_ref(), outputDigest="sha256:" + "b" * 64),
    )
    row = view.tools[0]
    assert row.exit_code == 124
    assert row.output_ref.get("digest") == "sha256:" + "b" * 64
    assert row.output_ref.get("total_bytes") == 9000
    card = row.card()
    assert card["exit_code"] == 124
    assert card["output_ref"]["digest"] == "sha256:" + "b" * 64
    # 默认摘要：卡上先给 short 版本，正文不复制一份结果进新事实库。
    assert "退出码：124" in card["detail"]


def test_the_detail_button_pages_the_real_output_on_click():
    """「详情」按钮真的按 `blob.read` 一页页往后读（B19 的"点击展开分页详情"）。"""
    view = view_of(
        tool_call(1, "operation:o1", name="exec.run", target="/tmp/run.sh"),
        tool_result(2, "operation:o1", "succeeded", outputRef=_blob_ref()),
    )
    row = view.tools[0]
    seen = []

    def read(digest, *, offset=0, max_bytes=0):
        seen.append(offset)
        return "" if offset >= 8 else f"page@{offset}"

    bar = cards_mod.StepBar()
    try:
        bar.upsert_tool(row, read_output=read)
        buttons = bar.findChildren(QToolButton, "assistant-step-output")
        assert buttons, "有受作用域引用的一行必须给「详情」入口"
        buttons[0].click()
        assert seen == [0], "第一次点击读第一页"
        assert "page@0" in bar.tool_output_text(("turn:t1", "operation:o1"))
        next_pages = bar.findChildren(QToolButton, "assistant-step-output-more")
        assert next_pages, "展开区必须能继续读后段，同时保留详情折叠入口"
        next_pages[0].click()
        assert seen == [0, 8192 * 2], "继续按钮往后读（一次两页），不从头再来"
    finally:
        bar.deleteLater()


def test_a_tool_row_without_a_reference_expands_summary_without_reading():
    """没有 `outputRef` 可以展开已有摘要，但绝不调用 blob 读口或提供后段分页。"""
    view = view_of(
        tool_call(1, "operation:o1", name="fs.read"),
        tool_result(2, "operation:o1", "succeeded", summary="ok"),
    )
    bar = cards_mod.StepBar()
    try:
        bar.upsert_tool(view.tools[0], read_output=lambda *a, **k: "x")
        buttons = bar.findChildren(QToolButton, "assistant-step-output")
        assert len(buttons) == 1
        buttons[0].click()
        assert ("turn:t1", "operation:o1") in bar._open_outputs
        assert bar.tool_output_text(("turn:t1", "operation:o1")) == ""
        assert bar.findChildren(QToolButton, "assistant-step-output-more") == []
    finally:
        bar.deleteLater()
