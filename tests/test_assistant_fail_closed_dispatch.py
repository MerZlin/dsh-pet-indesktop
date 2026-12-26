# -*- coding: utf-8 -*-
"""备援批次：**派发侧**那条执行安全断链的守卫（FAIL-CLOSED-DISPATCH-FIX ②）。

断链长这样：`HarnessLane` 构造抛异常 → 被吞成 ``None`` → 面板把"引擎开着但接不上"读成
"用户选了旧引擎" → 同一句话交给旧 `ChatService` 执行。会话、工具授权、审计全换了一套，
而界面上看不出换了。

本文件钉住四件事：

1. 构造异常时这一轮**不派发**（旧引擎一个字节都收不到）并有一句可见失败；
2. 只有引擎**明确关着**（`assistant_harness_engine=off`）才允许落回旧引擎；
3. `lane_for` 的宽容契约（`None` = 不可用）照旧，但**发送**必须走 `send_lane`
   那种把三种结果分开的判据；
4. 批准一份计划：**只派发一次**；拿不到接线时**一次都不派发**（不双发、也不换引擎）。

计划产物读不懂那条（①）要真的落盘、真的被拒，用例在
`tests/test_assistant_plan_mode.py` 与 `tests/test_agent_tools_plan_mode.py`。
"""

from __future__ import annotations

import types
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from pet.assistant import harness_lane as lane_mod
from pet.assistant import plan_approval as approval_mod
from pet.assistant import plan_mode as pm
from pet.assistant import harness_session as session_mod
from pet.harness_client import SessionIdentity
from pet.harness_client.errors import HarnessRpcError
from tests.test_assistant_panel import _pump_deferred, _panel

app = QApplication.instance() or QApplication([])


def _harness_panel(tmp_path):
    """一个引擎**显式开着**的真实面板（聊天服务是替身，不连 pet-harness）。"""
    panel, service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", session_mod.ENGINE_PIPE)
    assert session_mod.engine_mode(cfg) == session_mod.ENGINE_PIPE
    return panel, service, cfg


def _release(panel) -> None:
    panel.deleteLater()
    _pump_deferred()


def _explode(*_args, **_kwargs):
    raise RuntimeError("HarnessLane 构造在这里炸掉（用例注入）")


class _PlanClient:
    """`HarnessClient` 的最小面：lane 只在这里订阅提问、读历史记忆。

    这不是 lane 的替身——`HarnessLane` 是真的，只是它连的那条传输换成了这只对象。
    """

    instance_id = "instance:plan-dispatch"
    instance_epoch = 1
    failure = None

    def __init__(self) -> None:
        self.routes: list = []
        self.sessions: set = set()

    def subscribe(self, callback):
        self.routes.append(callback)

        def unsubscribe():
            if callback in self.routes:
                self.routes.remove(callback)

        return unsubscribe

    def call(self, method, params):
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": []}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    def list_all_sessions(self, **_kwargs):
        return []


class _PlanTurn:
    """`HarnessTurn` 的最小面：这一条只关心"受理了几轮、正文是什么"。"""

    def __init__(self, text, kwargs, client):
        self.text = str(text)
        self.kwargs = dict(kwargs)
        self.context = kwargs.get("context")
        self.identity = SimpleNamespace(
            profile_id=_PlanAssistant.profile_id, backend_id=_PlanAssistant.backend_id,
            session_id=session_mod.session_token(kwargs["session_id"]),
            branch_id=session_mod.BRANCH_DEFAULT)
        self.harness_turn_id = f'turn:{kwargs["turn_id"]}'
        self.client = client
        self.submitted = False
        self.started = False

    def submit(self):
        self.client.sessions.add(self.identity.session_id)
        self.submitted = True

    def start(self):
        self.started = True

    def close(self):
        pass

    def cancel(self):
        pass

    def pending_approvals(self):
        return ()

    def approve(self, *_args, **_kwargs):
        return None


class _PlanAssistant:
    """假 client/假传输：第一次提交抛一个明确的 RPC 拒绝（可回滚），之后正常受理。"""

    profile_id = "profile:plan"
    backend_id = "backend:plan"

    def __init__(self, workspace):
        self.workspace = str(workspace)
        self.model_limits = {}
        #: 故意不叫 `_client`：`goal_connection` 只认那个私有名，这里不希望目标条
        #: 顺手把 `goal.list` 打到这只只服务"派发"的替身上。
        self.client_obj = _PlanClient()
        self.attempts: list = []
        self.turns: list = []
        self.refuse_next = True

    def client(self):
        return self.client_obj

    def identity(self, session_id):
        return SessionIdentity(self.profile_id, self.backend_id,
                               session_mod.session_token(session_id),
                               session_mod.BRANCH_DEFAULT)

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        self.attempts.append((str(text), dict(kwargs)))
        if self.refuse_next:
            self.refuse_next = False
            raise HarnessRpcError(-32000, "plan_refused", "引擎拒绝这一轮（用例注入）")
        turn = _PlanTurn(text, kwargs, self.client_obj)
        self.turns.append(turn)
        return turn

    def close(self):
        pass

    def detach_all(self):
        return 0


# ------------------------------------------------------------------ 1. 构造失败
def test_a_broken_lane_aborts_the_send_and_says_so(tmp_path, monkeypatch, caplog):
    panel, service, _cfg = _harness_panel(tmp_path)
    monkeypatch.setattr(lane_mod, "HarnessLane", _explode)
    try:
        panel.set_input_text("这句话不该被另一个引擎执行")
        panel.send_message()

        assert service.sent == [], "构造失败时旧引擎仍然收到了这一次发送"
        assert panel.state_text() == lane_mod.LANE_UNAVAILABLE_TEXT
        assert panel.state_label.property("state") == "failed"
        # 没发出去的这一句留在输入框（草稿不许被一次失败吃掉）
        assert panel.input_text() == "这句话不该被另一个引擎执行"
        # 一个按钮都不许按到"已发出"那一侧：没有用户气泡
        assert [bubble for bubble in panel._bubbles if bubble.role == "user"] == []
        # 失败要留证据，不是只在屏上闪一下
        assert "建不起来" in caplog.text
    finally:
        _release(panel)


def test_lane_for_keeps_its_tolerant_contract_while_send_lane_reports_why(tmp_path,
                                                                        monkeypatch):
    """**"没有 lane"有两种意思**：别的调用方只需要"有没有"，发送需要"为什么没有"。"""
    panel, _service, _cfg = _harness_panel(tmp_path)
    monkeypatch.setattr(lane_mod, "HarnessLane", _explode)
    try:
        assert lane_mod.lane_for(panel) is None          # 宽容契约（删会话/清空读它）
        assert lane_mod.send_lane(panel) == (None, lane_mod.LANE_UNAVAILABLE_TEXT)
        lane, refusal = lane_mod.send_lane(panel)
        assert lane is None
        assert refusal == lane_mod.LANE_UNAVAILABLE_TEXT
    finally:
        _release(panel)


# ------------------------------------------------------------------ 2. 明确关闭
def test_the_old_engine_is_only_used_when_it_is_explicitly_selected(tmp_path):
    panel, service, cfg = _panel(tmp_path)      # conftest 的覆盖就是 off
    cfg.set("assistant_harness_engine", session_mod.ENGINE_OFF)
    try:
        assert lane_mod.send_lane(panel) == (None, "")
        panel.set_input_text("走旧引擎")
        panel.send_message()
        assert service.sent, "引擎明确关着时旧引擎没接到这一句"
        assert panel.state_text() != lane_mod.LANE_UNAVAILABLE_TEXT
    finally:
        _release(panel)


# ------------------------------------------------------------------ 3. 批准后执行
def _plan_awaiting_approval(panel, cfg) -> tuple[str, object]:
    """在面板当前会话上落一份**等批准**的计划，返回 (sid, 快照)。"""
    panel.new_session()
    session_id = panel._current_session_id()
    assert session_id
    pm.enter(cfg, session_id)
    pm.submit(cfg, session_id, ("读一遍现有实现", "改标题", "跑用例"))
    return session_id, pm.snapshot(cfg, session_id)


def _plan_lane(panel, tmp_path):
    """真 `HarnessLane` + 假传输：`send_text` / `_dispatch` 全走产品自己的代码。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    panel.config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    panel.config.set("chat_agent_write_root", str(workspace))
    # 这一条只测"批准后派发与回滚"；长期记忆摘要是另一条路径，关掉免得它去问假
    # client 要 `history.memorySources` 的 authority。
    panel.config.set("chat_memory_enabled", False)
    lane = lane_mod.HarnessLane(panel)
    assistant = _PlanAssistant(workspace)
    lane._assistant = assistant
    panel._harness_lane = lane
    return lane, assistant


def test_an_approved_plan_dispatches_exactly_once(tmp_path):
    """批准 → 真 `HarnessLane.send_text` → 引擎拒绝 → 再点一次；成功那一次只派一次。

    旧用例只把 `_RecordingLane` 记的表长度当证据：`send_text` 有没有消费
    `approved_plan`、`same_approved_revision` 闸门有没有拦、失败有没有回滚，全都不在
    链上。这里换成真 lane（假 client/假传输）：第一次提交抛 RPC 拒绝，断言
    `_approved_plan_turn` 没被记账（可重试），第二次才真的受理，第三次被挡。
    """
    panel, service, cfg = _harness_panel(tmp_path)
    _lane, assistant = _plan_lane(panel, tmp_path)
    try:
        session_id, _draft = _plan_awaiting_approval(panel, cfg)

        said = panel.approve_plan()          # 用户点击：批准落盘，派发被引擎拒绝
        assert "这一轮没有启动" in said, said
        assert panel._approved_plan_turn is None, "失败的那一派被记成了已派发（不能重试）"
        assert getattr(panel, "_harness_submit_uncertain", False) is False, (
            "一次明确的 RPC 拒绝被写成了结果未知（后续发送会被永久挡住）")
        assert [text for text, _ in assistant.attempts] == [
            approval_mod.APPROVED_PLAN_INSTRUCTION]
        assert assistant.turns == [], "被拒绝的提交不该产生一个已受理的回合"
        assert service.sent == [], "派发失败不许把这一句交给旧引擎"

        snapshot = pm.snapshot(cfg, session_id)
        assert pm.can_execute_plan(snapshot) is True

        started, reason = panel._start_approved_plan(snapshot)   # 第二次点击
        assert started is True, reason
        assert panel._approved_plan_turn == (session_id, snapshot.revision)
        assert [text for text, _ in assistant.attempts] == [
            approval_mod.APPROVED_PLAN_INSTRUCTION] * 2
        assert len(assistant.turns) == 1
        turn = assistant.turns[0]
        assert turn.submitted and turn.started
        # `send_text` 真的消费了这份批准：计划正文进了这一轮上下文，而不是只把一个
        # 对象交给替身记下来。
        assert turn.context is not None and turn.context.structured["planChars"] > 0
        assert "读一遍现有实现" in turn.context.text

        # 同一份批准版本再派一次：不派发（也不许落回旧引擎重跑一遍）
        assert panel._start_approved_plan(snapshot) == (False, "这一份计划已经在执行了")
        assert len(assistant.attempts) == 2
        assert len(assistant.turns) == 1
        assert service.sent == []
    finally:
        lane_mod.close_lane(panel)
        _release(panel)


def test_an_approved_plan_is_not_dispatched_at_all_when_the_lane_cannot_be_built(
        tmp_path, monkeypatch):
    panel, service, cfg = _harness_panel(tmp_path)
    monkeypatch.setattr(lane_mod, "HarnessLane", _explode)
    try:
        session_id, _draft = _plan_awaiting_approval(panel, cfg)
        panel._harness_lane = None

        said = panel.approve_plan()          # 批准照常落盘，派发这一轮不许发生

        assert lane_mod.LANE_UNAVAILABLE_TEXT in said
        assert lane_mod.LANE_UNAVAILABLE_TEXT in panel.state_text()
        assert service.sent == [], "拿不到接线时把'按计划执行'交给了旧引擎"
        assert panel._approved_plan_turn is None, "没派出去的那一轮被记成了已派发"
        assert [bubble for bubble in panel._bubbles if bubble.role == "user"] == []
        # 批准这个事实本身是落了的（只读闸已经打开，用户再发一句就能继续）
        landed = pm.snapshot(cfg, session_id)
        assert (landed.state, landed.status) == (pm.STATE_EXECUTING, pm.STATUS_APPROVED)
    finally:
        _release(panel)


# ------------------------------------------------------------------ 4. 默认引擎的声明
def test_an_unreadable_plan_is_still_declared_readonly_to_the_engine(tmp_path):
    """读不懂的计划产物也要声明 `planMode`：不声明就等于按"没开"放行（层 A 的闸）。

    产品这边 `plan_mode_refusal` 到不了 Rust 进程，所以"声明"就是那条闸的全部。
    """
    panel, _service, cfg = _harness_panel(tmp_path)
    try:
        panel.new_session()
        session_id = panel._current_session_id()
        pm.enter(cfg, session_id)
        pm.submit(cfg, session_id, ("改标题",))
        pm.plan_mode_path(cfg, session_id).write_text("{ 这不是 JSON", encoding="utf-8")

        assert panel.plan_state() == pm.STATE_UNREADABLE
        host = types.SimpleNamespace(panel=panel, source="panel")
        extra = lane_mod.HarnessLane._payload_extra(host, None)
        assert extra and extra.get("planMode") is True
    finally:
        _release(panel)


# ------------------------------------------------------------------ 5. /plan 是修复路径
def test_slash_plan_repairs_an_unreadable_artifact(tmp_path):
    """坏产物必须有一条用户能按到的修复路径，而且按一下就好——不是"按两次才生效"。

    `leave` 在一份读不懂的产物上什么都不写（`_machine_state` 把它当 off），所以 `/plan`
    若按"不是 off 就退出"处理，用户会看到「退出计划模式」而后台仍然拦着不动手。
    """
    panel, _service, cfg = _harness_panel(tmp_path)
    try:
        panel.new_session()
        session_id = panel._current_session_id()
        pm.enter(cfg, session_id)
        pm.submit(cfg, session_id, ("改标题",))
        pm.plan_mode_path(cfg, session_id).write_text("{ 这不是 JSON", encoding="utf-8")
        assert panel.plan_state() == pm.STATE_UNREADABLE

        said = panel.toggle_plan_mode()

        assert "读不懂" in said
        repaired = pm.snapshot(cfg, session_id)
        assert (repaired.state, repaired.damaged) == (pm.STATE_PLANNING, "")
        assert panel.plan_state() == pm.STATE_PLANNING
    finally:
        _release(panel)
