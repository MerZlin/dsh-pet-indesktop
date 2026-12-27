# -*- coding: utf-8 -*-
"""「继续这条」：任务行上的显式续跑（`task.resume`），相位判据、失败可见、不双跑。

H 侧的边界（本机 `D:/dsh-pet-4.5/worktrees/harness-4.5`，只读，产品侧不改它）：

* `crates/pet-harness/src/tasks/service.rs:2164` `resume_child`：续的是**同一条** child
  （同 `childSessionId` / `childBranchId` / 角色与预算账户），`prompt` 是这一轮的新指令；
* `crates/pet-harness/tests/fish_school_batch.rs:2264-2279`：非终态一律拒绝（"一个活不许跑
  两次"），`unknown` 也拒绝（副作用的归处证不出来）；`:1953-1990` 是在跑的那一条；
* 同文件 `:1803-1860` 续跑保留 session/branch/brief，`:2058-2100` 空槽时排队、不绕 cap，
  `:2180-2245` 重启后只剩记录不可续；`:2566`（`fish_school_continuous.rs`）池里没额度是**拒绝**
  而不是排队；
* `crates/pet-harness/tests/fish_school_provider.rs:2569-2585` 只有**带角色**的 child 行带完整
  执行快照——普通子任务的续跑由服务端明确拒绝（P 侧照原话展示，不许假装成功）；
* `crates/pet-harness/tests/task_list_rpc.rs:530` 线上拒绝是 `-32602 data.reason=not_resumable`
  （带 `taskId` + `detail`），不是 `-32603`。

四条判据（与任务单一一对应）：

1. 合法相位的行才有「继续这条」：`settled` 家族（phase=settled 的产品侧拼写
   `settled/committed/failed/conflict/cancelled`）+ 父回合还开着；在跑 / 排队 / 结果未知 /
   未回报 / 父回合已结束的行都没有这枚按钮；
2. 成功路径真的打到 `task.resume`（方法名、`identity.turnId`、`taskId`、`prompt` 逐个断言）；
3. 失败按服务端信封原样上抛，行内留一句中文原因，且**不**画成续跑成功；
4. 同一个 child 不会被并发续跑两次（视图单飞 + 接线层单飞）。
"""
from __future__ import annotations

import json
import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from pet.harness_client import client as client_mod  # noqa: E402
from pet.harness_client.errors import HarnessRpcError, HarnessTimeout  # noqa: E402

from tests.test_harness_client_support import make_identity  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402

PROFILE = "profile:local"
SESSION = "session:w79-resume"
TURN = "turn:w79"
TASK = "task:7-0001"

_APP: list = []


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP.append(app)
    return app


def _tree():
    from pet.assistant import task_tree

    return task_tree


def _resume_mod():
    from pet.assistant import task_resume

    return task_resume


def _view():
    from pet.assistant import task_tree_view

    return task_tree_view


def _row(status, task_id=TASK, *, role="executor", detail_key="op-1",
         result_revision=0):
    return _tree().ChildRow(
        task_id=task_id,
        status=status,
        role_id=role,
        role_name="力工肥鱼" if role else "",
        role_kind="executor" if role else "",
        detail_key=detail_key,
        result_revision=result_revision,
    )


# --------------------------------------------------------------- 线上替身
class _WireTransport:
    """替身 transport：抓写出的字节，并当场回一帧（结果或错误信封）。"""

    kind = "fake"
    started = True

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.respond = None

    def start(self) -> None:
        return None

    def read_available(self, size: int) -> bytes:
        return b""

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))
        if self.respond is not None:
            frame = json.loads(bytes(data).decode("utf-8").strip().splitlines()[-1])
            self.respond(frame)

    def close(self) -> None:
        return None

    def sent(self) -> dict:
        assert self.written, "一个字节都没写出去"
        return json.loads(self.written[-1].decode("utf-8").strip().splitlines()[-1])


_HELLO = {
    "kind": "hello",
    "protocolVersion": "ipc/1",
    "minProtocolVersion": "ipc/1",
    "maxProtocolVersion": "ipc/1",
    "instanceId": "instance:w79",
    "instanceEpoch": 1,
    "profileId": PROFILE,
    "featuresAccepted": [],
    "featuresRejected": [],
    "limits": {},
}


def _client(answer):
    """一个握过手的客户端：替身 transport 当场回帧，方法名与参数就是真写出的字节。"""
    transport = _WireTransport()

    def reply(frame: dict) -> None:
        payload = _HELLO if frame.get("method") == "hello" else answer
        if callable(payload):
            payload = payload(frame)
        pending = client._pending.get(str(frame["id"]))  # noqa: SLF001
        if pending is None:
            return
        if isinstance(payload, dict) and "error" in payload:
            from pet.harness_client.errors import rpc_error_from_payload

            pending.error = rpc_error_from_payload(dict(payload["error"]))
        else:
            pending.result = payload
        pending.event.set()

    transport.respond = reply
    client = client_mod.HarnessClient(
        transport, profile_id=PROFILE, heartbeat_interval=None)
    client.hello = client._handshake(expect_instance=None)  # noqa: SLF001
    transport.written.clear()
    return client, transport


def _identity():
    return make_identity(SESSION)


def _resume_receipt(**overrides) -> dict:
    payload = {
        "kind": "taskResume",
        "taskId": TASK,
        "parentTurnId": TURN,
        "childSessionId": "session:parent::child",
        "status": "running",
        "queued": False,
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# ① 合法相位才有这枚按钮（相位判据来自 H 的 resume_child）
# ---------------------------------------------------------------------------

def test_a_settled_family_row_is_resumable_and_live_phases_are_not():
    resume = _resume_mod()
    for status in ("settled", "committed", "failed", "conflict", "cancelled"):
        verdict = resume.verdict(_row(status), parent_turn_live=True)
        assert verdict.allowed, (status, verdict)

    running = resume.verdict(_row("running"), parent_turn_live=True)
    assert not running.allowed and "还在跑" in running.reason, running
    queued = resume.verdict(_row("queued"), parent_turn_live=True)
    assert not queued.allowed and "排队" in queued.reason, queued
    unknown = resume.verdict(_row("unknown"), parent_turn_live=True)
    assert not unknown.allowed and "未知" in unknown.reason, unknown
    unreported = resume.verdict(_row("unreported"), parent_turn_live=True)
    assert not unreported.allowed and "未回报" in unreported.reason, unreported
    refused = resume.verdict(_row("refused", task_id=""), parent_turn_live=True)
    assert not refused.allowed and "没有 task id" in refused.reason, refused


def test_a_row_whose_parent_turn_ended_cannot_be_resumed():
    resume = _resume_mod()
    verdict = resume.verdict(_row("committed"), parent_turn_live=False)
    assert not verdict.allowed, verdict
    assert "父回合" in verdict.reason and "结束" in verdict.reason, verdict


def test_a_child_without_a_role_is_warned_about_before_the_server_refuses_it():
    """没有角色的行**仍可点**（服务端才是判官），但提示里要先说清这条已知限制。"""
    resume = _resume_mod()
    verdict = resume.verdict(_row("committed", role=""), parent_turn_live=True)
    assert verdict.allowed, verdict
    assert "角色" in verdict.caveat and "快照" in verdict.caveat, verdict


def test_only_a_resumable_row_carries_the_action_in_the_view():
    _qapp()
    resume = _resume_mod()
    rows = [
        _row("committed", "task:ok"),
        _row("running", "task:live"),
        _row("queued", "task:queued"),
        _row("unknown", "task:unknown"),
        _row("unreported", "task:unreported"),
    ]
    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows(rows, refs={}, parent_terminal=False)
    panel.header.click()
    widgets = {widget.task_id(): widget for widget in panel.row_widgets()}
    assert widgets["task:ok"].resume_button.isVisibleTo(panel), "已收尾的行要能继续"
    for task_id in ("task:live", "task:queued", "task:unknown", "task:unreported"):
        assert not widgets[task_id].resume_button.isVisibleTo(panel), task_id
    tip = widgets["task:ok"].resume_button.toolTip()
    assert "继续" in tip and "同一个子任务" in tip, tip


def test_a_settled_row_of_an_ended_parent_turn_keeps_the_entry_and_explains_itself():
    """父回合结束后**不可续**（H：`service.rs:2285-2291` 一律拒绝），但入口不许凭空消失。

    原来这里断言"按钮不可见"——那正是审查抓到的那处：服务端的规则没变，可用户看到的是
    "这一行什么时候能继续"这个问题被吞掉了。现在入口留着，点一下把不可续的原因写在行上，
    而且**一个字节都不发**（`run()` 在 `parent_turn != live_turn` 就先拒）。
    """
    _qapp()
    resume = _resume_mod()
    calls: list = []

    class _BombClient:
        def resume_child(self, identity, task_id, *, prompt, turn_id=""):
            calls.append(task_id)
            raise AssertionError("父回合已经结束：这一次不该发到线上")

    def resumer(task_id):
        return resume.run(task_id, identity="identity:1", parent_turn=TURN,
                          live_turn="turn:next-one", client=_BombClient(),
                          flight=resume.SingleFlight())

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=False))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=True)
    panel.header.click()
    widget = panel.row_widgets()[0]
    assert widget.resume_button.isVisibleTo(panel), "父回合结束不等于入口可以消失"
    assert widget.resume_button.isEnabled(), "入口要能点：点了才给得出不可续的原因"
    assert "父回合" in widget.resume_button.toolTip(), widget.resume_button.toolTip()

    widget.resume_button.click()
    outcome = _wait_resume(widget)
    assert not outcome.accepted, outcome
    assert calls == [], "不可续的一行不许把请求发到线上"
    assert outcome.note == resume.NO_LIVE_TURN_TEXT, outcome.note
    assert "父回合" in widget.state_text() and "结束" in widget.state_text(), \
        widget.state_text()
    assert "续不了" in widget.resume_button.text(), widget.resume_button.text()


# ---------------------------------------------------------------------------
# ② 成功路径真的打到 `task.resume`
# ---------------------------------------------------------------------------

def test_resume_child_writes_task_resume_with_the_parent_turn_and_the_prompt():
    client, transport = _client(_resume_receipt())
    result = client.resume_child(
        _identity(), TASK, prompt="接着上次的进展继续", turn_id=TURN)
    frame = transport.sent()
    assert frame["method"] == "task.resume", frame
    params = frame["params"]
    assert params["taskId"] == TASK, params
    assert params["prompt"] == "接着上次的进展继续", params
    assert params["identity"]["turnId"] == TURN, (
        "父回合 id 是所有权凭据，必须随请求发出去", params["identity"])
    assert params["identity"]["sessionId"] == SESSION
    assert set(params) == {"identity", "taskId", "prompt"}, (
        "resume 的参数是闭集（H 的 schema 拒收没声明的字段）", sorted(params))
    assert result.status == "running" and not result.queued
    assert result.child_session_id == "session:parent::child"


def test_a_resume_without_a_parent_turn_or_prompt_is_refused_before_it_is_sent():
    client, transport = _client(_resume_receipt())
    with pytest.raises(Exception) as caught:
        client.resume_child(_identity(), TASK, prompt="继续")
    assert "parent turn" in str(caught.value), caught.value
    with pytest.raises(Exception) as caught:
        client.resume_child(_identity(), TASK, prompt="  ", turn_id=TURN)
    assert "prompt" in str(caught.value), caught.value
    assert transport.written == [], "没有回合 id / 没有新指令就不许把请求发出去"


def test_a_queued_receipt_is_not_running():
    client, _transport = _client(_resume_receipt(status="queued", queued=True))
    result = client.resume_child(_identity(), TASK, prompt="继续", turn_id=TURN)
    assert result.status == "queued" and result.queued, result


def test_an_answer_of_the_wrong_kind_is_not_read_as_started():
    from pet.harness_client.errors import HarnessProtocolError

    client, _transport = _client({"kind": "taskRead", "taskId": TASK})
    with pytest.raises(HarnessProtocolError) as caught:
        client.resume_child(_identity(), TASK, prompt="继续", turn_id=TURN)
    assert "taskResume" in str(caught.value), caught.value

    client, transport = _client(_resume_receipt())
    with pytest.raises(HarnessProtocolError):
        client.resume_child(_identity(), "  ", prompt="继续", turn_id=TURN)
    assert transport.written == [], "空 task id 不许发出去"


def test_the_lane_resume_hook_reaches_the_client_with_the_live_turn():
    _qapp()
    resume = _resume_mod()
    panel = _FakePanel()
    lane = _lane(panel)
    calls: list = []

    class _Client:
        def resume_child(self, identity, task_id, *, prompt, turn_id=""):
            calls.append((identity, task_id, prompt, turn_id))
            return _resume_mod_receipt()

    lane.turn = _Turn(TURN, "id1")
    lane.assistant = lambda: _Assistant(_Client())
    outcome = lane._on_child_resume(TASK)
    assert calls == [("id1", TASK, resume.DEFAULT_PROMPT, TURN)], calls
    assert outcome.accepted and outcome.status == "running", outcome
    assert "已继续" in outcome.note, outcome.note


# ---------------------------------------------------------------------------
# ③ 失败：信封原样上抛 + 行内一句中文原因 + 不画成成功
# ---------------------------------------------------------------------------

def test_a_refused_resume_keeps_the_envelope_intact_for_the_caller():
    refusal = {
        "error": {
            "code": -32602,
            "errorName": "invalid_params",
            "message": "`task:7-0001` cannot be resumed: its execution snapshot is "
                       "incomplete (no protocol, endpoint or limits on record), and "
                       "rebuilding it from today's configuration would change what this "
                       "child runs as. Nothing was started",
            "data": {"reason": "not_resumable", "taskId": TASK,
                     "detail": "its execution snapshot is incomplete"},
        }
    }
    client, _transport = _client(refusal)
    with pytest.raises(HarnessRpcError) as caught:
        client.resume_child(_identity(), TASK, prompt="继续", turn_id=TURN)
    error = caught.value
    assert error.code == -32602, error
    assert error.data["reason"] == "not_resumable", error.data
    assert error.data["taskId"] == TASK
    assert "incomplete" in error.message, "服务端原话不许被产品侧改写"


def test_each_refusal_becomes_its_own_chinese_sentence():
    resume = _resume_mod()

    incomplete = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "its execution snapshot is incomplete (no protocol, endpoint or limits)"}))
    assert not incomplete.accepted, incomplete
    assert "完整" in incomplete.note and "快照" in incomplete.note, incomplete.note

    restart = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "it is `settled` in the durable record with a usable execution "
                   "snapshot, but this process does not hold it"}))
    assert "重启" in restart.note, restart.note

    pool = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "the resumed run could not be started: the budget pool has no room"}))
    assert "名额" in pool.note or "预算" in pool.note, pool.note

    foreign = resume.outcome_from_error(TASK, HarnessRpcError(
        -32042, "not_attached", "belongs to another turn",
        {"reason": "not_your_child"}))
    assert "不属于" in foreign.note, foreign.note

    gone = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "no such task", {"reason": "unknown_task"}))
    assert "不认识" in gone.note, gone.note

    silent = resume.outcome_from_error(TASK, HarnessTimeout("task.resume did not answer"))
    assert "不知道" in silent.note, silent.note


def test_a_missing_live_slot_is_said_as_the_parent_turn_ending_not_a_restart():
    """真机 e2e 那一句：父回合刚结束，服务端说「does not hold it … live slot」。

    它说的是**那个活着的槽位没了**（父回合结束，`service.rs` 的终态行分支），不是"引擎
    重启过"——按错误码或按 `does not hold it` 一个短语猜重启，会把回合刚结束的用户骗一遍。
    """
    resume = _resume_mod()
    spoken = ("`task:7-0001` cannot be resumed: it is `settled` in the durable record with a "
              "usable execution snapshot, but this process does not hold it: a resume "
              "continues the live slot it was accepted with (parent turn, queue, pinned "
              "plan, budget pool), and that state is not rebuilt from the row. Nothing was "
              "started")
    outcome = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", spoken,
        {"reason": "not_resumable", "taskId": TASK,
         "detail": "it is `settled` in the durable record with a usable execution snapshot, "
                   "but this process does not hold it: a resume continues the live slot it "
                   "was accepted with"}))
    assert not outcome.accepted, outcome
    assert "父回合" in outcome.note and "结束" in outcome.note, outcome.note
    assert "重启" not in outcome.note, outcome.note
    assert outcome.detail == spoken, "服务端原话必须原样留在 detail"

    # detail 与 message 说法不一致时以 detail 为准：message 里那半句重启不许改掉结论。
    conflicting = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "the engine restarted and lost its slots",
        {"reason": "not_resumable",
         "detail": "this process does not hold it: a resume continues the live slot"}))
    assert "父回合" in conflicting.note and "重启" not in conflicting.note, conflicting.note

    # 同一族里另一条分支（记录里还写着在跑）：说成「回合结束」就自相矛盾。
    elsewhere = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "its row still says `running` and this process does not hold it, so the "
                   "work may still be in flight somewhere else — one job must not run twice"}))
    assert "在跑" in elsewhere.note and "结束" not in elsewhere.note, elsewhere.note


def test_a_sentence_that_says_the_engine_restarted_is_said_as_a_restart():
    """服务端 detail 自己写了重启（`restart` / `previous process`）才说重启，且优先级最高。"""
    resume = _resume_mod()
    restarted = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "the engine restarted: this process does not hold the live slot it was "
                   "accepted with (the previous process was killed)"}))
    assert not restarted.accepted, restarted
    assert "重启" in restarted.note, restarted.note

    killed = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "this process does not hold it: the previous process was killed"}))
    assert "重启" in killed.note, killed.note


def test_a_refusal_without_any_detail_states_no_cause():
    """detail 缺失（也认不出 message）时只剩中性措辞：不许替服务端断言重启或回合结束。"""
    resume = _resume_mod()
    outcome = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed", {"reason": "not_resumable"}))
    assert not outcome.accepted, outcome
    assert "服务端拒绝" in outcome.note, outcome.note
    assert "重启" not in outcome.note, outcome.note
    assert "结束" not in outcome.note, outcome.note
    assert "槽位" not in outcome.note, f"没有 detail 就不许说槽位没了：{outcome.note}"


def test_the_three_unstarted_causes_get_three_different_sentences():
    """`the resumed run could not be started` 是**一族**：名额 / 快照 / 停止先到。

    H 只把排队后没开成的子任务结果摘要拼进 `{reason}`（`service.rs:2507-2521`），没有结构化
    kind，所以 P 按摘要自己的措辞分流。三条共用一个开头，谁都不许被翻成"预算池满了"。
    """
    resume = _resume_mod()

    def refused(detail):
        return resume.outcome_from_error(TASK, HarnessRpcError(
            -32602, "invalid_params", "cannot be resumed",
            {"reason": "not_resumable", "detail": detail}))

    pool = refused(
        "the resumed run could not be started: this child was queued and could not "
        "start: the turn's request pool had no room for its 2 request(s) (0 left). "
        "It is settled and can be resumed again")
    assert "名额" in pool.note and "预算" in pool.note, pool.note
    assert "快照" not in pool.note and "停止" not in pool.note, pool.note

    snapshot = refused(
        "the resumed run could not be started: this child was queued and its snapshot "
        "could not be taken: access denied. It is settled and can be resumed again")
    assert "快照" in snapshot.note, snapshot.note
    assert "名额" not in snapshot.note and "预算" not in snapshot.note, snapshot.note
    assert "停止" not in snapshot.note, snapshot.note

    stopped = refused(
        "the resumed run could not be started: this child had not started yet (it was "
        "queued for a slot): nothing ran and no request was spent. It is settled and "
        "can be resumed again")
    assert "停止" in stopped.note and "还没开始" in stopped.note, stopped.note
    assert "名额" not in stopped.note and "预算" not in stopped.note, stopped.note
    assert "快照" not in stopped.note, stopped.note


def test_an_unstarted_resume_with_an_unknown_cause_keeps_the_server_reason_neutral():
    """三条摘要都不像时不许挑一条断言：只说"没能重新排进去"+ 服务端给的原原因。"""
    resume = _resume_mod()
    outcome = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "the resumed run could not be started: the store refused the write. "
                   "It is settled and can be resumed again"}))
    assert not outcome.accepted, outcome
    assert "没能重新排进去" in outcome.note, outcome.note
    assert "the store refused the write" in outcome.note, outcome.note
    for guess in ("名额", "预算", "快照", "停止"):
        assert guess not in outcome.note, f"认不出成因就不许猜「{guess}」：{outcome.note}"


def test_a_resume_reason_stays_readable_on_a_collapsed_row():
    """未展开的行也能读到完整续跑原因：那一格是单行右省略，全文在悬停提示里。"""
    _qapp()
    resume = _resume_mod()
    spoken = ("the resumed run could not be started: this child was queued and its "
              "snapshot could not be taken: access denied. It is settled and can be "
              "resumed again")

    def resumer(task_id):
        return resume.outcome_from_error(task_id, HarnessRpcError(
            -32602, "invalid_params", "cannot be resumed",
            {"reason": "not_resumable", "detail": spoken}))

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.resume_button.click()
    outcome = _wait_resume(widget)
    assert not outcome.accepted, outcome
    assert not widget.is_expanded(), "这一行没展开：全文仍要读得到"

    reason = widget.resume_text()
    assert "快照" in reason, reason
    assert widget.state_label.text() == reason, "行上那一格仍是那一句"
    assert "\n" not in widget.state_label.text(), "单行视觉不变"
    assert reason in widget.state_label.toolTip(), widget.state_label.toolTip()
    assert reason in widget.expand_button.toolTip(), widget.expand_button.toolTip()


def test_a_resume_that_lost_the_race_says_it_is_running_now():
    """`service.rs:2429`：「it is `X` now … nothing was resumed」——另一次续跑抢先开了。

    这句既不是"还在跑，等它收尾"（那是 spawn 之后的 `still` 分支），也不是中性措辞：
    它说的是**这一次没有续上**，而那一条此刻在跑。认不出就退回"服务端拒绝了"，等于把
    引擎说清的那件事丢了。
    """
    resume = _resume_mod()
    outcome = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "it is `running` now, and one job must not run twice — nothing was "
                   "resumed"}))
    assert not outcome.accepted, outcome
    assert "在跑" in outcome.note, outcome.note
    assert "没有续上" in outcome.note, outcome.note
    assert "服务端拒绝" not in outcome.note, f"认出分支就不许退回中性措辞：{outcome.note}"
    assert "已继续" not in outcome.note, outcome.note


def test_a_record_whose_run_moved_on_says_it_is_not_the_run_this_process_settled():
    """`service.rs:2454`：「its record is not the settled run … ; nothing was resumed」。

    记录的状态或轮次在排队期间被改过：这一次没有续，服务端也不假装收下。它与上面那条
    "这次没排上"的收尾分支不同（那里是 `could not be started` + 可以再续一次），所以
    文案不许写成"可以再续一次"。
    """
    resume = _resume_mod()
    outcome = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "its record is not the settled run this process holds any more (its "
                   "state or generation moved); nothing was resumed — retry once its "
                   "record is readable"}))
    assert not outcome.accepted, outcome
    assert "轮次" in outcome.note or "状态" in outcome.note, outcome.note
    assert "没有续" in outcome.note, outcome.note
    assert "服务端拒绝" not in outcome.note, f"认出分支就不许退回中性措辞：{outcome.note}"


def test_a_process_without_a_child_provider_says_the_snapshot_cannot_be_rebuilt():
    """`tasks/runner.rs` 的 `snapshot_plan` 拒绝：「no provider configured for child tasks」。

    这不是"这一行没有执行快照"（那是 `no execution snapshot`），也不是"快照不完整"：
    快照在，是这个进程没有可用模型服务把它重建成一次运行。
    """
    resume = _resume_mod()
    outcome = resume.outcome_from_error(TASK, HarnessRpcError(
        -32602, "invalid_params", "cannot be resumed",
        {"reason": "not_resumable",
         "detail": "this process has no provider configured for child tasks, so the "
                   "snapshot cannot be rebuilt"}))
    assert not outcome.accepted, outcome
    assert "模型服务" in outcome.note, outcome.note
    assert "快照" in outcome.note, outcome.note
    assert "服务端拒绝" not in outcome.note, f"认出分支就不许退回中性措辞：{outcome.note}"
    assert "没有留下执行快照" not in outcome.note, (
        f"快照在，缺的是 provider：{outcome.note}")


def test_a_failed_resume_leaves_the_reason_on_the_row_and_never_looks_started():
    _qapp()
    resume = _resume_mod()

    def resumer(task_id):
        return resume.outcome_from_error(task_id, HarnessRpcError(
            -32602, "invalid_params", "cannot be resumed",
            {"reason": "not_resumable",
             "detail": "its execution snapshot is incomplete (no protocol, endpoint)"}))

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.toggle()                      # 展开才建明细；那一格是给要追问的人
    widget.resume_button.click()
    outcome = _wait_resume(widget)
    assert not outcome.accepted, outcome
    assert "快照" in widget.state_text(), widget.state_text()
    assert "已继续" not in widget.state_text(), widget.state_text()
    assert widget.glyph_state() != "running", "被拒的续跑不许画成在跑"
    assert "续不了" in widget.resume_button.text(), widget.resume_button.text()
    assert "完整" in widget.detail_text(), widget.detail_text()


def test_a_resumer_that_raises_still_reports_a_reason():
    _qapp()
    resume = _resume_mod()

    def resumer(task_id):
        raise HarnessRpcError(-32042, "not_attached", "not your child",
                              {"reason": "not_your_child"})

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.request_resume()
    outcome = _wait_resume(widget)
    assert not outcome.accepted, outcome
    assert "不属于" in widget.state_text(), widget.state_text()


def test_a_queued_resume_is_drawn_as_waiting_not_running():
    _qapp()
    resume = _resume_mod()

    def resumer(task_id):
        return resume.outcome_from_receipt(task_id, _resume_mod_receipt(queued=True))

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.request_resume()
    outcome = _wait_resume(widget)
    assert outcome.accepted and outcome.queued, outcome
    assert widget.glyph_state() == "pending", widget.glyph_state()
    assert "排队" in widget.state_text(), widget.state_text()


def test_the_action_comes_back_after_that_child_settles_again():
    """续跑之后它跑完又收尾了（结果 revision 变大）：同一行要能再续一次。"""
    _qapp()
    resume = _resume_mod()

    def resumer(task_id):
        return resume.outcome_from_receipt(task_id, _resume_mod_receipt())

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    before = _row("committed", result_revision=1)
    panel.show_rows([before], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.request_resume()
    assert _wait_resume(widget).accepted
    assert widget.resume_button.text() != resume.RESUME_TEXT

    # 真的走一遍：它被续起来（在跑）→ 又收尾（revision 变大）。
    panel.show_rows([_row("running", result_revision=1)], refs={}, parent_terminal=False)
    panel.show_rows([_row("committed", result_revision=2)], refs={}, parent_terminal=False)
    widget = panel.row_widgets()[0]
    assert widget.resume_outcome() is None, "上一轮那句「已继续」不许留住"
    assert widget.resume_button.isVisibleTo(panel)
    assert widget.resume_button.isEnabled(), "它又收尾了：这一行可以再续一次"
    assert widget.resume_button.text() == resume.RESUME_TEXT


def test_no_resume_channel_says_so_instead_of_doing_nothing():
    _qapp()
    resume = _resume_mod()
    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.request_resume()
    outcome = _wait_resume(widget)
    assert not outcome.accepted, outcome
    assert "通道" in widget.state_text(), widget.state_text()


# ---------------------------------------------------------------------------
# ④ 同一个 child 不许被并发续跑两次
# ---------------------------------------------------------------------------

def test_the_single_flight_claim_admits_exactly_one_runner():
    resume = _resume_mod()
    flight = resume.SingleFlight()
    wins: list = []
    barrier = threading.Barrier(8)

    def attempt() -> None:
        barrier.wait()
        wins.append(flight.claim(TASK))

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert wins.count(True) == 1, wins
    flight.release(TASK)
    assert flight.claim(TASK), "落地之后同一个 child 可以再续一次"


def test_two_rapid_clicks_resume_the_child_once():
    _qapp()
    resume = _resume_mod()
    calls: list = []
    # 第一次续跑由这里卡住不返回：第二次点击**确实**落在它跑完之前，而不是靠 0.2 s 猜。
    entered = threading.Event()
    release = threading.Event()

    def resumer(task_id):
        calls.append(task_id)
        entered.set()
        if not release.wait(10.0):
            raise RuntimeError("续跑没有被放行")
        return resume.outcome_from_receipt(task_id, _resume_mod_receipt())

    host = _panel_host()
    panel = _view().SubtaskPanel(
        host, on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    panel.show_rows([_row("committed")], refs={}, parent_terminal=False)
    panel.header.click()
    widget = panel.row_widgets()[0]
    widget.resume_button.click()
    assert entered.wait(10.0), "工作线程没有发出去"
    # 第一次还在跑：按钮已禁用，再点一下、再直接请求一次都不许再发。
    assert widget.resume_button.text() == resume.RESUME_PENDING_TEXT
    assert not widget.resume_button.isEnabled()
    widget.resume_button.click()
    widget.request_resume()
    assert calls == [TASK], calls
    release.set()
    outcome = _wait_resume(widget)
    assert calls == [TASK], calls
    assert outcome.accepted


def test_the_lane_does_not_resume_one_child_twice_at_once():
    _qapp()
    panel = _FakePanel()
    lane = _lane(panel)
    calls: list = []
    in_flight = threading.Event()
    release = threading.Event()

    class _Client:
        def resume_child(self, identity, task_id, *, prompt, turn_id=""):
            calls.append(task_id)
            in_flight.set()
            release.wait(2.0)
            return _resume_mod_receipt()

    lane.turn = _Turn(TURN, "id1")
    lane.assistant = lambda: _Assistant(_Client())
    first: list = []
    second: list = []
    one = threading.Thread(target=lambda: first.append(lane._on_child_resume(TASK)))
    two = threading.Thread(target=lambda: second.append(lane._on_child_resume(TASK)))
    one.start()
    assert in_flight.wait(2.0), "第一次续跑没发出去"
    two.start()
    two.join(2.0)
    release.set()
    one.join(2.0)
    assert calls == [TASK], calls
    assert len(first) == 1 and len(second) == 1, (first, second)
    assert first[0].accepted, first[0]
    assert not second[0].accepted, second[0]
    assert "已经在续跑" in second[0].note, second[0].note


def test_the_lane_refuses_a_child_whose_parent_turn_already_ended():
    _qapp()
    panel = _FakePanel()
    lane = _lane(panel)
    lane.turn = None
    outcome = lane._on_child_resume(TASK)
    assert not outcome.accepted, outcome
    assert "结束" in outcome.note or "回合" in outcome.note, outcome.note
    assert panel.states == [], "没有发出去的请求就不许编一句已经在续跑"


def test_the_tree_wiring_binds_the_resume_channel():
    _qapp()
    panel = _FakePanel()
    lane = _lane(panel)
    client = _ListClient(
        {TURN: [_info(phase="settled", result={"status": "committed",
                                               "resultRevision": 2})]},
        {TURN: "id1"}.get, calls=[])
    lane.turn = _Turn(TURN, "id1")
    lane.assistant = lambda: _Assistant(client)
    lane._sync_task_tree(_View(tools=(), turn_id=TURN, is_terminal=False))
    # 列表读取是后台的（帧里不再同步 RPC）：先等它落地、坞真的建出来，再取行。
    assert wait_for_qt(lambda: lane._task_tree is not None, 10), "后台列表读取没有把坞建出来"
    block = lane._task_tree
    assert block is not None
    block.header.click()
    widget = block.row_widgets()[0]
    assert widget.resume_button.isVisibleTo(block), "合法的行要接上续跑"
    widget.resume_button.click()
    outcome = _wait_resume(widget)
    assert outcome.accepted, outcome
    assert [call[0] for call in client.resumes] == [TASK], client.resumes


# --------------------------------------------------------------- 测试替身
def _panel_host():
    from PySide6.QtWidgets import QWidget

    return QWidget()


def _wait_resume(widget, *, timeout=10.0):
    """等这一行拿到续跑的结局：由 `resumeResolved` 唤醒的 Qt 事件循环，不轮询。

    结局是工作线程投回 GUI 线程的（`offthread.ResultPort`），所以这里必须真的转事件
    循环；`QTimer` 只是"等不到就红"的宽预算，不参与同步。
    """
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or _qapp()
    if widget.resume_outcome() is not None:
        return widget.resume_outcome()
    loop = QEventLoop()
    guard = QTimer(widget)
    guard.setSingleShot(True)

    def wake(*_ignored):
        loop.quit()

    widget.resumeResolved.connect(wake)
    guard.timeout.connect(wake)
    guard.start(int(timeout * 1000))
    try:
        loop.exec()
    finally:
        guard.stop()
        widget.resumeResolved.disconnect(wake)
    outcome = widget.resume_outcome()
    if outcome is None:
        raise AssertionError("这一行没有拿到续跑的结局")
    return outcome


def _resume_mod_receipt(**overrides):
    payload = _resume_receipt(**overrides)
    return client_mod.TaskResumeResult.from_wire(payload)


class _Turn:
    def __init__(self, turn_id, identity):
        self.turn_id = "4129a7e1c8b34f6d9a0e2c7b8d1f5a63"
        self.harness_turn_id = turn_id
        self.identity = identity


class _Assistant:
    def __init__(self, client):
        self._client = client

    def client(self):
        return self._client


class _View:
    def __init__(self, *, tools, turn_id, is_terminal):
        self.tools = tools
        self.tools_all = tools
        self.turn_id = turn_id
        self.is_terminal = is_terminal


def _info(*, phase="settled", result=None, task_id=TASK):
    from pet.harness_client.client import TaskInfo

    return TaskInfo.from_wire({
        "taskId": task_id,
        "parentTurnId": TURN,
        "childSessionId": "session:parent::child",
        "workspaceMode": "read_only",
        "phase": phase,
        "reservedRequests": 2,
        "lastProgress": None,
        "result": result,
        "role": {"roleId": "executor", "name": "力工肥鱼", "kind": "executor"},
        "detached": False,
    })


class _ListClient:
    """`task.list` + `task.resume` 的最小服务端（按父回合核对所有权）。"""

    def __init__(self, children, identity_of, *, calls):
        self.children = children
        self.identity_of = identity_of
        self.lists: list = []
        self.resumes: list = []

    def _owns(self, identity, turn_id):
        if self.identity_of(turn_id) != identity:
            raise RuntimeError("not_your_child（-32042）")

    def list_tasks(self, identity, *, turn_id=""):
        from types import SimpleNamespace

        self.lists.append((identity, turn_id))
        self._owns(identity, turn_id)
        return SimpleNamespace(children=tuple(self.children.get(turn_id, ())))

    def read_child(self, identity, task_id, *, turn_id=""):
        from types import SimpleNamespace

        self.reads = getattr(self, "reads", [])
        self.reads.append((identity, task_id, turn_id))
        self._owns(identity, turn_id)
        return SimpleNamespace(task_id=task_id, parent_turn_id=turn_id)

    def resume_child(self, identity, task_id, *, prompt, turn_id=""):
        self.resumes.append((task_id, prompt, turn_id, identity))
        self._owns(identity, turn_id)
        return _resume_mod_receipt()


class _FakePanel:
    """lane 用到的那几面：活动坞 + 一句话状态行。"""

    def __init__(self):
        from PySide6.QtWidgets import QVBoxLayout, QWidget

        from pet.assistant.activity_dock import ActivityDock

        self.widget = QWidget()
        body = QWidget()
        layout = QVBoxLayout(body)
        self.activity_dock = ActivityDock(self.widget)
        self.conversation_body = body
        self.conversation_layout = layout
        self.states: list = []
        self.config = None
        self._set_state = lambda text, **kwargs: self.states.append((text, kwargs))


def _lane(panel):
    from pet.assistant import harness_lane as lane_mod

    lane = lane_mod.HarnessLane(panel)
    lane._read_tool_output = lambda *args, **kwargs: ""
    return lane
