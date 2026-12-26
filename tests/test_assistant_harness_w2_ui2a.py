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
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_projection as projection_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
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


def test_the_lane_does_not_claim_sent_when_the_declaration_is_false():
    """面板这条链：明确声明不支持时，通知里一个"已"都不许有。"""
    provider = _Provider(same=False, vision_model="qwen-vl-max",
                         vision_base_url="https://dashscope.aliyuncs.com/v1",
                         vision_api_key="sk-vision")
    panel = _NoticePanel(_Config(provider))
    lane = lane_mod.HarnessLane(panel)
    context = context_mod.HarnessContext(
        structured={"attachmentImages": [
            {"kind": "image", "path": "a.png", "bytes": 4, "sha256": "sha256:" + "a" * 64},
        ]})
    lane._report_image_transport(context, assistant=None)
    assert panel.notices, "图片这一轮必须当面说一句"
    first = panel.notices[0]
    assert "已" not in first
    assert "没有" in first


def test_the_lane_says_planned_first_and_actual_after_submit():
    """两段式：提交前只说计划，提交结果回来才改口（H0-F04 的"通知在提交之前"）。"""
    provider = _Provider(same=True)
    panel = _NoticePanel(_Config(provider))
    lane = lane_mod.HarnessLane(panel)
    context = context_mod.HarnessContext(
        structured={"attachmentImages": [
            {"kind": "image", "path": "a.png", "bytes": 4, "sha256": "sha256:" + "a" * 64},
        ]})
    lane._report_image_transport(context, assistant=None)
    assert len(panel.notices) == 1
    assert "计划" in panel.notices[0]
    assert "已" not in panel.notices[0]

    lane._note_image_outcome(submitted=True)
    assert "已随本次请求提交" in panel.notices[-1]

    lane._note_image_outcome(submitted=False)
    assert "没有" in panel.notices[-1] and "提交成功" in panel.notices[-1]


def test_the_real_panel_notice_never_claims_sent_for_a_false_declaration(tmp_path):
    """真面板控件上的那一句：声明不支持时不许出现"已"。"""
    provider = _Provider(same=False, vision_model="qwen-vl-max",
                         vision_base_url="https://dashscope.aliyuncs.com/v1",
                         vision_api_key="sk-vision")
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        panel.config.chat_settings = lambda: _ChatSettings(provider)
        context = context_mod.HarnessContext(
            structured={"attachmentImages": [
                {"kind": "image", "path": "a.png", "bytes": 4,
                 "sha256": "sha256:" + "a" * 64},
            ]})
        lane._report_image_transport(context, assistant=None)
        shown = panel.attachment_notice.text()
        assert shown, "图片这一轮必须当面说一句"
        assert "已" not in shown, shown
        assert "没有" in shown and "视觉路由" in shown
    finally:
        _release(panel)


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


def _lane_panel(tmp_path: Path) -> asst_panel.AssistantPanel:
    from pet.config import Config

    base = tmp_path / "config-root"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_PIPE)
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    return asst_panel.AssistantPanel(config, service=_FakeService())


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def test_the_panel_shows_the_unconfirmed_fault_instead_of_staying_busy(tmp_path):
    """面板这一侧：断链后不再假忙，说"连接中断，执行结果尚未确认"，并给核对入口。"""
    from pet.harness_client import HarnessTransportClosed
    from pet.assistant.harness_lane import PROBLEM_FAULT

    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        panel._set_busy(True)
        lane.on_fault(session_mod.TurnFault(
            session_mod.FAULT_TRANSPORT, HarnessTransportClosed("pipe closed")))
        assert panel._busy is False, "断链之后不许继续显示「正在处理」"
        assert "未确认" in panel.state_text()
        assert "连接中断" in panel.state_text()
        assert PROBLEM_FAULT in panel._problems, "故障必须是常显的问题行，不是 5 秒提示"
        assert lane.can_reconnect() is True
        # 不许伪造终态：没有 last_view，任务记录也没被结算成失败。
        assert lane.last_view is None
        # 顶部那条带子里必须有一个真的"重新连接"动作（不是只有一句提示）。
        bar = lane.need_confirm_bar()
        assert bar is not None and not bar.reconnect_button.isHidden()
        fired = []
        bar.reconnect_requested.connect(lambda: fired.append(True))
        bar.reconnect_button.click()
        assert fired, "「重新连接」必须真的发信号"
    finally:
        _release(panel)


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


def test_an_expired_approval_is_not_shown_as_allowed():
    """审批回执是"过期"时，卡上不许出现"已允许"。"""
    from pet.harness_client import HarnessRpcError
    from pet.harness_client.errors import RpcCode

    panel = type("_P", (), {})()
    panel._set_state = lambda *a, **k: None
    # 真面板一定有这一格：`answer_detail` 的「这一轮已结束后还去撤」分支要读它
    # （L2 撤销批次加的）。假面板缺它就会在审批回执路径上抛 AttributeError。
    panel._undo_job = None
    lane = lane_mod.HarnessLane(panel)
    lane.turn = _ApprovalTurn(HarnessRpcError(int(RpcCode.APPROVAL_EXPIRED),
                                             "approval_expired", "gone"))
    verdict = lane.answer_detail("request:r1", "allow")
    assert verdict.state == session_mod.APPROVAL_ACK_EXPIRED
    assert "已允许" not in verdict.note("allow")


def test_a_unknown_receipt_says_unconfirmed():
    """回执认不出来（断链/超时/未知码）→ "未确认是否受理"，不说已允许也不说过期。"""
    from pet.harness_client import HarnessTimeout

    panel = type("_P", (), {})()
    panel._set_state = lambda *a, **k: None
    # 真面板一定有这一格：`answer_detail` 的「这一轮已结束后还去撤」分支要读它
    # （L2 撤销批次加的）。假面板缺它就会在审批回执路径上抛 AttributeError。
    panel._undo_job = None
    lane = lane_mod.HarnessLane(panel)

    lane.turn = _ApprovalTurn(HarnessTimeout("no answer"))
    disconnected = lane.answer_detail("request:r1", "deny")
    assert disconnected.state == session_mod.APPROVAL_ACK_DISCONNECTED
    assert "未确认" in disconnected.note("deny")

    lane.turn = _ApprovalTurn(RuntimeError("???"))
    unknown = lane.answer_detail("request:r1", "deny")
    assert unknown.state == session_mod.APPROVAL_ACK_UNCONFIRMED
    assert "未确认" in unknown.note("deny")


def test_an_identity_mismatch_is_its_own_branch():
    """身份不匹配（`-32042 not_attached`）与过期、断链各说各的。"""
    from pet.harness_client import HarnessRpcError
    from pet.harness_client.errors import RpcCode

    panel = type("_P", (), {})()
    panel._set_state = lambda *a, **k: None
    # 真面板一定有这一格：`answer_detail` 的「这一轮已结束后还去撤」分支要读它
    # （L2 撤销批次加的）。假面板缺它就会在审批回执路径上抛 AttributeError。
    panel._undo_job = None
    lane = lane_mod.HarnessLane(panel)
    lane.turn = _ApprovalTurn(HarnessRpcError(int(RpcCode.NOT_ATTACHED),
                                             "not_attached", "wrong identity"))
    verdict = lane.answer_detail("request:r1", "allow")
    assert verdict.state == session_mod.APPROVAL_ACK_IDENTITY


def test_the_card_only_says_allowed_after_the_server_confirms(tmp_path):
    """卡面这一侧：服务端没确认就不许把卡收成"已允许"。"""
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        request = projection_mod.PendingApproval(
            notification_id="notification:n1", request_id="request:r1",
            summary="fs.write a.txt", options=("allow", "deny"))
        lane._sync_approval_card(type("V", (), {"pending_approvals": (request,),
                                                "tools": ()})())
        card = lane._approval_card
        assert card is not None
        lane.turn = _ApprovalTurn(RuntimeError("boom"))
        card.allow_button.click()
        assert wait_for_qt(card.is_resolved, 5), "审批回执没有落卡"
        # 服务端没确认：卡面（问句 + 来源行）一个字都不许写成"已允许"，
        # 卡上只留一句"未确认"，同一句也上状态行——这才是不替用户重复批准。
        assert "已允许" not in card.question_label.text()
        assert "已允许" not in card.info_label.text()
        assert "已允许" not in card._resolved, card._resolved
        assert "未确认" in card._resolved, card._resolved
        assert "已允许" not in panel.state_text(), panel.state_text()
        assert "未确认" in panel.state_text(), panel.state_text()
        # 卡留着，但它写的是一句诚实的回执（"还没确认受理"），不是"已允许"：
        # 同一 tick 里删掉它等于用户点完什么都没看到（见 `_on_approval_answered`）。
        assert lane._approval_card is card
        assert card.is_resolved() and "已允许" not in card.hint_text(), card.hint_text()
        assert card.hint_text() == card._resolved, card.hint_text()
        assert card.allow_button.isHidden() and card.deny_button.isHidden(), (
            "按钮收掉：既不许再点一次，也不许让人以为批完了")
    finally:
        _release(panel)


@pytest.mark.parametrize("error", [None, RuntimeError("no receipt")], ids=["confirmed", "failed"])
def test_consecutive_approval_answers_keep_the_receipt_and_retire_the_old_card(
        tmp_path, error):
    """连续三条审批：答完的那张留成回执卡，下一条来了才把旧的换下去。

    改前这里断言"答完当场 `deleteLater()`"（`layout.count() == baseline`、卡对象已失效）。
    那条断言钉的正是零回执：回执控件在同一个 tick 里被删掉，一次都没被画出来过。
    现在的契约是：回执留在卡上 → 下一条审批来的时候才摘旧卡（摘掉之后才允许失效），
    快捷键**立刻**撤（这条已经答过，Esc 不许再往服务端发一次）。
    """
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    panel = _lane_panel(tmp_path)
    lane = lane_mod.lane_for(panel)
    try:
        layout = panel._approval_panel_layout
        baseline = layout.count()
        turn = _ApprovalTurn(error)
        lane.turn = turn
        retired = []
        card = None
        for index in range(3):
            request_id = f"request:r{index}"
            request = projection_mod.PendingApproval(
                notification_id=f"notification:n{index}", request_id=request_id,
                summary="fs.write a.txt", options=("allow", "deny"))
            lane._sync_approval_card(type("V", (), {"pending_approvals": (request,)})())
            card = lane._approval_card
            shortcut = lane._approval_shortcut
            assert layout.count() == baseline + 1
            card.allow_button.click()
            # 快捷键立刻撤：这一条已经答过，Esc 不许再发一次
            assert lane._approval_shortcut is None and not shortcut.isEnabled()
            assert wait_for_qt(
                lambda: len(turn.calls) == index + 1 and card.is_resolved(), 5), (
                "审批回执没有落卡")
            assert turn.calls[-1] == (request_id, "allow")
            # 回执卡还在原位（同一格里只有一张：旧的被换掉了）
            assert layout.count() == baseline + 1
            assert lane._approval_card is card and card.is_resolved()
            assert card.hint_text(), "回执必须落成卡上那一句只读事实"
            assert lane._approval_shortcut is None
            retired.append((card, shortcut))
        assert len(turn.calls) == 3
        # 三次之后只剩最后一张卡在册；前两张在下一条审批到来时被摘掉并销毁
        assert lane._approval_card is retired[-1][0]
        for widget, _shortcut in retired[:-1]:
            if isValid(widget):
                QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
            assert not isValid(widget), "换卡之后旧卡必须收干净"
    finally:
        lane.turn = None
        _release(panel)


# ================================================================ F12
def test_an_approval_does_not_yank_the_reader_to_the_bottom(tmp_path):
    """用户正往上读历史时，来一条审批不许把他拽回底部。"""
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        panel._stick_to_bottom = False      # 用户已经上翻
        request = projection_mod.PendingApproval(
            notification_id="notification:n1", request_id="request:r1",
            summary="fs.write a.txt", options=("allow", "deny"))
        lane._sync_approval_card(type("V", (), {"pending_approvals": (request,),
                                                "tools": ()})())
        assert panel._stick_to_bottom is False, "审批不许强制恢复跟随"
        assert lane._approval_card is not None
        bar = lane.need_confirm_bar()
        assert bar is not None and bar.isHidden(), "审批只在消息流中显示，不重复挂横幅"
    finally:
        _release(panel)


def test_recovery_still_has_the_confirmation_jump(tmp_path):
    """审批不再挂顶部横幅；恢复仍可使用原有跳转入口。"""
    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        lane._show_need_confirm("有调用的结果还没核对")
        bar = lane.need_confirm_bar()
        assert bar is not None and not bar.isHidden()
        jumped = []
        bar.jump_requested.connect(lambda: jumped.append(True))
        bar.jump_button.click()
        assert jumped, "跳转按钮必须真的发信号"
        lane._clear_need_confirm()
        assert bar.isHidden()
    finally:
        _release(panel)


# ================================================================ F13
def test_every_partial_terminal_shows_its_pending_items(tmp_path):
    """预算耗尽/验证失败的未完成项也要上屏，不只 inconclusive 那一档。"""
    from pet.assistant.problem_notice import PROBLEM_VERIFICATION

    view = view_of(terminal(5, "budget_exhausted", [{"code": "budget_tokens"}],
                            pendingItems=["finish section 3"]))
    assert view.pending_items == ("finish section 3",)
    assert view.recovery_offer().detail, "恢复卡必须把未完成项摆出来"

    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        lane._note_pending_items(view)
        assert PROBLEM_VERIFICATION in panel._problems, "所有 partial 终态的未完成项都要常显"
        assert "finish section 3" in panel._problems[PROBLEM_VERIFICATION][1]
    finally:
        _release(panel)


def test_a_completed_turn_clears_the_pending_notice(tmp_path):
    """反面守卫：没有未完成项的终态不许留着上一条的问题行。"""
    from pet.assistant.problem_notice import PROBLEM_VERIFICATION

    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        panel._set_problem(PROBLEM_VERIFICATION, "上一轮留下的")
        completed = view_of(terminal(5, "completed", [{"code": "completed_verified"}],
                                     verificationId="verification:v1"))
        lane._note_pending_items(completed)
        assert PROBLEM_VERIFICATION not in panel._problems
    finally:
        _release(panel)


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


def test_tool_rows_are_identified_by_operation_not_by_text():
    """同一工具同目标的不同 operation 不许合并；同一次调用的推进只有一张卡。"""
    view = view_of(
        tool_call(1, "operation:o1", name="fs.read", target="/tmp/a.txt"),
        tool_call(2, "operation:o2", name="fs.read", target="/tmp/a.txt"),
        transition(3, "operation:o1", "committed", from_state="started"),
        tool_result(4, "operation:o1", "succeeded", summary="read ok"),
    )
    assert len(view.tools) == 2, "两次真调用必须是两行"
    panel = type("_P", (), {})()
    panel._undo_job = None   # 真面板有这一格（`answer_detail` 的收口分支读它）
    # 真面板有这一格（`harness_session_id()` = `session_token(_current_session_id())`）。
    # 这里的帧身份是 `view_of` 造出来的那一套（`session:s1`，已是 namespaced token），
    # 所以面板这一格必须回同一个值——否则替身缺会话身份，迟到帧守卫会（正确地）把
    # 这一帧当别人家的丢掉，用例就变成"什么都没测到"。
    panel._current_session_id = lambda: IDENTITY_OBJ.session_id
    # 守卫的第二维（分支）读的是撤回登记表，入口是 `panel.config`：替身给一份空配置，
    # 于是"没有撤回记录 ⇒ 默认分支"这条真判据照常跑，而不是靠 AttributeError 被吞。
    panel.config = {}
    bubble = _RecordingBubble()
    panel._active_bubble = lambda: bubble
    panel._scroll_to_bottom = lambda **k: None
    panel._note_turn_job = lambda text: None
    panel._sync_empty_state = lambda: None
    panel._sync_header_title = lambda: None
    # 生产链路在同步活动行时也会把当前动作写进状态行（`_sync_activity` → `_set_state`）；
    # 这个替身只关心卡片身份，所以给一个吸收调用，不等于那条路径不跑。
    panel._set_state = lambda *a, **k: None
    lane = lane_mod.HarnessLane(panel)
    lane._sync_approval_card = lambda view: None
    lane.on_view(view)
    assert bubble.steps == [], "生产链路上不许再走字符串去重（F09 身份化要上屏）"
    assert ("turn:t1", "operation:o1") in bubble.cards
    assert ("turn:t1", "operation:o2") in bubble.cards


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


@pytest.mark.skipif(HARNESS_BINARY is None, reason="pet-harness is not built on this machine")
def test_the_real_panel_shows_tool_cards_from_the_real_harness(tmp_path):
    """真面板 + 真 `pet-harness`：工具行走**身份化**卡片，不是字符串去重（X5 生产验收）。

    为什么非要真进程：`on_view` 是排队信号里的槽，槽里抛异常 Qt 只打一行 traceback，
    用例照样是绿的。这一条用真回合把"接线接上了"变成可断言的事实。
    """
    from pet.config import Config

    from tests.test_harness_client_support import isolated as _isolated
    from tests.test_harness_client_support import write_script as _write_script

    def _pump(condition, budget: float = 120.0) -> bool:
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            app.processEvents()
            if condition():
                return True
            time.sleep(0.02)
        app.processEvents()
        return condition()

    with _isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "w2-card.txt"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "w2 card"}}],
             "finishReason": "tool_use"},
            {"text": "wrote it", "finishReason": "stop"},
        ])
        base = tmp_path / "config-root"
        config = Config(base=base)
        config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(base / "harness-store"))
        config.set("chat_agent_write_root", str(workspace))
        config.set("assistant_harness_verify", "off")
        assert config.save() is True
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text("write the w2 card file")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
            bubble = panel._bubbles[-1]
            assert bubble.steps.tool_call_count() >= 1, "真回合必须有工具卡"
            assert bubble.steps.tool_cards(), "工具卡必须带身份（不是拼接串）"
            old_form = (" · started · ", " · committed · ", " · succeeded · ",
                        " · failed · ", " · unknown · ")
            leaked = [line for line in bubble.steps.lines()
                      if any(token in line for token in old_form)]
            assert leaked == [], f"身份化之后不许再塞拼接串行：{leaked}"
        finally:
            _release(panel)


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


def test_the_expanded_detail_reads_more_pages_through_the_scoped_reference():
    """展开详情走 `blob.read`（受作用域保护）分页读，而不是 UI 自己复制正文。"""
    view = view_of(
        tool_call(1, "operation:o1", name="exec.run", target="/tmp/run.sh"),
        tool_result(2, "operation:o1", "succeeded", outputRef=_blob_ref()),
    )
    row = view.tools[0]
    seen = []

    def read(digest, *, offset=0, max_bytes=0):
        seen.append((digest, offset, max_bytes))
        assert digest == "sha256:" + "b" * 64
        return f"page@{offset}"

    # 一次点击读"pages 页那么多字节"（`maxBytes` 就是 `blob.read` 的页大小）。
    text = lane_mod.tool_output_preview(row, reader=read, page_bytes=4, pages=2)
    assert seen == [("sha256:" + "b" * 64, 0, 8)]
    assert "page@0" in text
    # 分页入口只有一份实现：投影里的 `read_output_pages` 会推游标，界面据此往后读。
    again, next_offset = projection_mod.read_output_pages(
        row, read, offset=8, page_bytes=4, pages=2)
    assert seen[-1] == ("sha256:" + "b" * 64, 8, 8)
    assert "page@8" in again and next_offset == 16
    # 没有引用的行不给读取入口（不许凭摘要去猜别的内容）。
    bare = view_of(tool_call(3, "operation:o2", name="fs.read"))
    assert lane_mod.tool_output_preview(bare.tools[0], reader=read) == ""
    assert projection_mod.read_output_pages(bare.tools[0], read) == ("", 0)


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
