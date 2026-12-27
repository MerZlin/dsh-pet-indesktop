# -*- coding: utf-8 -*-
"""助手侧的**六个发布点**（P2：把桌宠镜像接上）。

上一批交付了镜像内核（`pet/agent_link/assistant_mirror.py`）+ Qt 半边
（`assistant_mirror_link.py`）+ 管理器入口（`AgentLinkManager.publish_assistant_state`），
但**全仓 0 处调用** ⇒ 用户今天完全看不到变化。本文件钉的是接线本身：

1. **一个完整回合的状态序列正确**：`working` 在真派发之前发出，终态只有一条；
2. **不该发的时刻一条都不发**：忙时插话不是新回合（不重发 `working`）、计划态没变
   不重发 `awaiting_plan`、不是「等批准」的计划态变化一条都不发；
3. **管理器拿不到就静默降级**：没有宿主 / legacy 宿主没有管理器 / overlay 宿主的
   壳里也没有 / 发布抛异常——四种都不许把异常穿进助手回合，也不许弹窗；
4. **发布非阻塞**：桌宠侧一次调用 300 ms 时，回合本身不许等它（排队到 GUI 线程）；
5. **词汇只有一套**：面板用的六个状态名必须都在镜像内核的 `MIRROR_STATES` 里，
   且每个都有 `ACTION_TABLE` 条目（谁想加第七个状态，必须先在那边回答"桌宠怎么表现"）。

两条已知语义**不在本文件断言范围内**（写进报告，不许当已解决）：
真角色包每段「工作状态-*」动作 10.04 s，接缝「一次性动作播放中不打断」，所以
**状态切换实测要等 10.05–10.08 s**；`awaiting_answer` 在动作播完之前只是排队。
"""

from __future__ import annotations

import time

import pytest

from PySide6.QtWidgets import QApplication

from pet.agent_link.assistant_mirror import (
    ACTION_TABLE,
    MIRROR_STATES,
    STATE_AWAITING_ANSWER,
    STATE_AWAITING_PLAN,
    STATE_DONE,
    STATE_FAILED,
    STATE_STOPPED,
    STATE_WORKING,
)
from pet.assistant import panel as asst_panel
from pet.assistant import turn_journal as journal_mod
from pet.assistant import plan_mode as pm
from pet.chat.agent_ask import AskQuestion, AskTicket
from tests.test_assistant_panel import (  # noqa: F401 - _panel 是共用支架
    _FakePet,
    _panel,
    _pump_deferred,
    _pump_until,
    _send,
)

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 测试替身
class _Recorder:
    """`AgentLinkManager.publish_assistant_state` 的替身（只记调用序）。"""

    def __init__(self, log=None, *, boom: bool = False) -> None:
        self.calls: list[str] = []
        self.log: list[tuple] = log if log is not None else []
        self.boom = boom

    def publish_assistant_state(self, state) -> bool:
        if self.boom:
            raise RuntimeError("镜像坏了（用例刻意让它抛）")
        self.calls.append(str(state))
        self.log.append(("publish", str(state)))
        return True


class _Host(_FakePet):
    """legacy 形状的桌宠宿主：管理器挂在 `agent_link_manager` 上（`PetWindow` 同形）。"""

    def __init__(self, manager=None) -> None:
        super().__init__()
        self.agent_link_manager = manager


class _OverlayShellLike:
    """`OverlayShell` 的最小同形替身（管理器在壳上，不在宿主上）。"""

    def __init__(self, manager) -> None:
        self.agent_link_manager = manager


class _OverlayHost:
    """overlay 形状的宿主：`app._OverlayChatHost` 只有 `_shell` 一个槽。"""

    __slots__ = ("_shell",)

    def __init__(self, shell) -> None:
        self._shell = shell


class _BareHost(_FakePet):
    """没有 `agent_link_manager` 属性的宿主（独立进程 / 别的宿主实现）。"""


def _with(tmp_path, host):
    """面板 + 假 service + 配置（宿主按两条拓扑的任一形状给）。"""
    return _panel(tmp_path, pet_window=host)


class _GatedStore:
    """写盘屏障的闸门：`pending` 由用例放行（护栏里 `has_pending_writes` 恒真时不 flush）。"""

    def __init__(self, real) -> None:
        self._real = real
        self.pending = True

    def __getattr__(self, name):
        return getattr(self._real, name)

    def has_pending_writes(self) -> bool:
        return self.pending

    def delivery_ticket(self):
        return None   # 闸门用例逼的是 pending/flush 那条老口径（票据由真实 writer 给）

    def flush(self, timeout: float = 10.0) -> bool:
        return True


def _finish(panel, service, rid, text="做完了"):
    # 真实 provider 在生成线程的 finally 里写下生成终态；假 service 不会（交付判定要读它）。
    if getattr(panel, "_journal", None) is not None:
        panel._journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
    service.finished.emit(rid, text)
    app.processEvents()
    # 终态镜像与任务终态都等 `_confirm_delivery` 的写盘屏障结算（真实写盘是异步的），
    # 所以这里必须等屏障走完：只 processEvents 一次只会看到 working。
    assert _pump_until(lambda: not panel._delivery_barriers, 20.0), panel.state_text()


# ============================================================================
# 1. 一个完整回合：working → done，且 working 在真派发之前
# ============================================================================
def test_a_full_turn_publishes_working_before_dispatch_and_done_at_the_end(tmp_path):
    log: list[tuple] = []
    rec = _Recorder(log)
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    real_send = service.send

    def _send_and_log(messages, config, request_id=None):
        log.append(("service.send", str(request_id)))
        return real_send(messages, config, request_id=request_id)

    service.send = _send_and_log
    try:
        panel.set_input_text("帮我改三个文件")
        panel.send_message()
        rid = service.sent[-1][2]

        assert rec.calls == [STATE_WORKING], (
            "真派发之前就该有一条 working，且只一条：%r" % (rec.calls,))
        verbs = [kind for kind, _ in log]
        assert verbs[0] == "publish", "working 必须排在 service.send 之前：%r" % (log,)

        _finish(panel, service, rid)
        assert rec.calls == [STATE_WORKING, STATE_DONE], rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failed_turn_publishes_failed(tmp_path):
    rec = _Recorder()
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    try:
        rid = _send(panel, service, "跑一下")
        assert rec.calls == [STATE_WORKING]
        service.error.emit(rid, "模型返回 500")
        app.processEvents()
        assert rec.calls == [STATE_WORKING, STATE_FAILED], rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_stopped_turn_publishes_stopped(tmp_path):
    rec = _Recorder()
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    try:
        rid = _send(panel, service, "跑很久")
        assert rec.calls == [STATE_WORKING]
        panel.stop_message()
        # 停止入口本身不发终态（`stop_message` 只说"正在停止"，终态由协调器线程产生）
        assert rec.calls == [STATE_WORKING], "按下停止不是终态：%r" % (rec.calls,)
        service.stopped.emit(rid)
        app.processEvents()
        assert rec.calls == [STATE_WORKING, STATE_STOPPED], rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


# ============================================================================
# 2. 不该发的时刻一条都不发
# ============================================================================
def test_a_busy_interjection_is_not_a_new_turn_and_publishes_nothing(tmp_path):
    """忙时插话既不是新回合，也不是终态——这一轮还在跑，一条状态都不该发。"""
    rec = _Recorder()
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    try:
        rid = _send(panel, service, "先写代码")
        assert rec.calls == [STATE_WORKING]
        sent_before = len(service.sent)
        panel.set_input_text("顺便把文档也写了")
        # 忙时**显式插话**（W9-UX §4：默认 Enter 是排队，插话搬到 Ctrl+Enter）。
        panel.send_message(steer=True)
        app.processEvents()
        assert rec.calls == [STATE_WORKING], (
            "插话不是新回合，不许再发一条 working：%r" % (rec.calls,))
        assert len(service.sent) == sent_before, "插话不许当场再派一次"
        _finish(panel, service, rid)
        # 这一句补充把它变成了**后续回合**：旧回答收口，但这一轮还没结束
        assert len(service.sent) == sent_before + 1, "补充应当开出一个后续回合"
        assert rec.calls == [STATE_WORKING], (
            "后续回合是同一轮工作的延续，不许发 done，也不许重发 working：%r"
            % (rec.calls,))
        rid2 = service.sent[-1][2]
        _finish(panel, service, rid2)
        assert rec.calls == [STATE_WORKING, STATE_DONE], rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_awaiting_plan_is_published_only_when_the_state_changes(tmp_path):
    rec = _Recorder()
    panel, service, cfg = _with(tmp_path, _Host(rec))
    try:
        session_id = panel.current_session_id()
        assert session_id, "没有会话就测不出计划态"
        pm.enter(cfg, session_id)
        # 规划中不是"等你批准"：一条都不许发
        for _ in range(3):
            panel._refresh_plan_ui()
        assert rec.calls == [], "planning 不该发任何状态：%r" % (rec.calls,)

        pm.submit(cfg, session_id, ["读一遍现有实现", "补一条用例"])
        assert panel.plan_state() == pm.STATE_AWAITING_APPROVAL
        panel._refresh_plan_ui()
        assert rec.calls == [STATE_AWAITING_PLAN], rec.calls
        # 幂等：`_refresh_plan_ui` 每回合、每次配置发布都会被叫一次，状态没变就不许重发
        for _ in range(5):
            panel._refresh_plan_ui()
        assert rec.calls == [STATE_AWAITING_PLAN], (
            "状态没变却被重发（每帧一条会顶掉正在播的动作）：%r" % (rec.calls,))

        # 批准 → 执行中：不是"等批准"了，但这个变化本身不发状态（只更新闩）
        pm.approve(cfg, session_id)
        panel._refresh_plan_ui()
        assert rec.calls == [STATE_AWAITING_PLAN], rec.calls

        # 再退回规划并重新提交 → 状态**又变成**了等批准，这才该再发一条
        pm.revise(cfg, session_id)
        panel._refresh_plan_ui()
        assert rec.calls == [STATE_AWAITING_PLAN], rec.calls
        pm.submit(cfg, session_id, ["换个做法"])
        panel._refresh_plan_ui()
        assert rec.calls == [STATE_AWAITING_PLAN, STATE_AWAITING_PLAN], rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_turn_that_ends_with_a_plan_waiting_ends_on_awaiting_plan(tmp_path):
    """回合里交了计划：桌宠最后一帧必须是「等批准」，不是「庆祝」。

    交付屏障结算时若这一轮还压着一份等批准的计划，终态镜像**不发**（`_publish_turn_result`）：
    那一帧才是现场；而且内核每个状态各有一个限速窗口，A→B→A 的抖动会被压掉，
    "先庆祝再补发等批准"根本发不出去。
    """
    rec = _Recorder()
    panel, service, cfg = _with(tmp_path, _Host(rec))
    try:
        session_id = panel.current_session_id()
        pm.enter(cfg, session_id)
        rid = _send(panel, service, "先给方案")
        assert rec.calls == [STATE_WORKING]
        # 模型在回合中途用 submit_plan 交了计划（工具的真实落点）
        pm.submit(cfg, session_id, ["读一遍现有实现"])
        _finish(panel, service, rid, "方案在卡片里")
        assert rec.calls == [STATE_WORKING, STATE_AWAITING_PLAN], rec.calls
        assert rec.calls[-1] == STATE_AWAITING_PLAN, "最后一帧是等批准，不是庆祝"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ============================================================================
# 3. 等你回答（ask_user 上屏那一刻）
# ============================================================================
def test_a_question_on_screen_publishes_awaiting_answer(tmp_path):
    rec = _Recorder()
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    try:
        rid = _send(panel, service, "给素材起个名字")
        assert rec.calls == [STATE_WORKING]
        question = AskQuestion(request_id="ask-1", question="叫哪个名字？",
                               options=("肥鱼", "小飞鱼"), timeout_s=5.0)
        ticket = AskTicket(question)
        try:
            panel._on_ask_question(question, ticket)  # GUI 线程：排队信号的落点
            app.processEvents()
            assert rec.calls == [STATE_WORKING, STATE_AWAITING_ANSWER], rec.calls
        finally:
            ticket.close("用例收尾")
        _finish(panel, service, rid)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ============================================================================
# 4. 管理器拿不到 = 静默降级（四种形状，一条异常都不许穿出去）
# ============================================================================
@pytest.mark.parametrize("host_factory", [
    lambda rec: None,                     # 没有宿主（独立进程 / 测试替身）
    lambda rec: _BareHost(),              # 宿主上没有这个属性
    lambda rec: _Host(None),              # legacy：管理器确实是 None（联动模块停用）
    lambda rec: _OverlayHost(_OverlayShellLike(None)),   # overlay：壳里也是 None
])
def test_a_missing_manager_degrades_silently(tmp_path, host_factory):
    panel, service, _cfg = _with(tmp_path, host_factory(None))
    try:
        panel.set_input_text("做件事")
        panel.send_message()          # 发布点：working
        rid = service.sent[-1][2]
        service.started.emit(rid)
        app.processEvents()
        assert panel._mirror_publish(STATE_AWAITING_PLAN) is False, (
            "拿不到管理器就该如实返回 False（调用方不必判空）")
        panel.stop_message()          # 发布点：只有 `_on_stopped` 才是终态
        service.stopped.emit(rid)
        app.processEvents()
        assert "停下" in panel.state_text(), (
            "面板状态行不受镜像影响（既有行为不变）：%r" % (panel.state_text(),))
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_overlay_host_shape_reaches_the_manager_through_its_shell(tmp_path):
    """overlay 拓扑：宿主只有 `_shell`，管理器在壳上——这条路必须通。"""
    rec = _Recorder()
    panel, service, _cfg = _with(tmp_path, _OverlayHost(_OverlayShellLike(rec)))
    try:
        rid = _send(panel, service, "跑一下")
        _finish(panel, service, rid)
        assert rec.calls == [STATE_WORKING, STATE_DONE], rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_manager_that_raises_does_not_break_the_turn(tmp_path):
    rec = _Recorder(boom=True)
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    try:
        panel.set_input_text("做件事")
        panel.send_message()   # 发布抛异常也不许把回合炸掉
        assert service.sent, "回合必须照常派发出去"
        rid = service.sent[-1][2]
        service.started.emit(rid)
        app.processEvents()
        _finish(panel, service, rid)
        assert not panel._busy, "终态照常收口"
        assert "完成" in panel.state_text(), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


# ============================================================================
# 5. 非阻塞：桌宠侧慢，回合不等它
# ============================================================================
class _SlowSink:
    """桌宠侧的最慢样子：一次投递 300 ms（与上一批的非阻塞用例同口径）。"""

    cats = {"acts": ["工作状态-忙碌点按", "工作状态-雀跃庆祝", "工作状态-思考冒泡",
                     "工作状态-原地踱步张望", "工作状态-垂头叹气冒汗"]}
    idles = ["待机呼吸"]

    def __init__(self) -> None:
        self.link_calls: list[tuple] = []

    def isVisible(self):  # noqa: N802 - Qt 命名
        return True

    def request_link_anim(self, name):
        time.sleep(0.3)
        self.link_calls.append(("anim", str(name)))

    def request_link_idle(self):
        time.sleep(0.3)
        self.link_calls.append(("idle", ""))


def test_the_turn_does_not_wait_for_a_slow_pet(tmp_path):
    """真管理器 + 真镜像（排队到 GUI 线程）：300 ms 的桌宠不许出现在回合耗时里。"""
    from pet.agent_link import AgentLinkManager
    from pet.config import Config

    sink = _SlowSink()
    manager = AgentLinkManager(sink, Config(base=tmp_path), min_interval=0.0)
    panel = None
    try:
        panel, service, _cfg = _with(tmp_path, _Host(manager))
        panel.set_input_text("做件事")
        t0 = time.perf_counter()
        panel.send_message()
        elapsed = (time.perf_counter() - t0) * 1000.0
        assert elapsed < 250.0, (
            "回合被桌宠拖住了：send_message 用了 %.0f ms（桌宠侧一次调用是 300 ms）"
            % elapsed)
        assert sink.link_calls == [], "投递排在 GUI 线程上，此刻还不该落下去"
        app.processEvents()
        assert sink.link_calls[-1] == ("anim", ACTION_TABLE[STATE_WORKING].name), (
            "排队之后必须真的落到桌宠的既有接缝上：%r" % (sink.link_calls,))
    finally:
        if panel is not None:
            panel.deleteLater()
            _pump_deferred()
        manager.shutdown()


def test_the_real_manager_turns_the_six_states_into_link_actions(tmp_path):
    """端到端：面板的发布点 → 管理器 → 镜像 → 桌宠的 `request_link_anim`。"""
    from pet.agent_link import AgentLinkManager
    from pet.config import Config

    sink = _SlowSink()
    manager = AgentLinkManager(sink, Config(base=tmp_path), min_interval=0.0)
    panel = None
    try:
        panel, service, _cfg = _with(tmp_path, _Host(manager))
        for state in (STATE_WORKING, STATE_AWAITING_ANSWER, STATE_AWAITING_PLAN,
                      STATE_FAILED, STATE_DONE):
            assert panel._mirror_publish(state) is True
            app.processEvents()
            assert sink.link_calls[-1] == ("anim", ACTION_TABLE[state].name), (
                "%s 没有落到桌宠上：%r" % (state, sink.link_calls))
            time.sleep(0.0)
        assert panel._mirror_publish(STATE_STOPPED) is True
        app.processEvents()
        assert sink.link_calls[-1] == ("idle", ""), "停止 = 回待机，不是庆祝"
        stats = manager.assistant_mirror_stats()
        assert stats["delivered"] >= 6, stats
    finally:
        if panel is not None:
            panel.deleteLater()
            _pump_deferred()
        manager.shutdown()


# ============================================================================
# 6. 词汇只有一套（防"助手侧再起一套单词"）
# ============================================================================
def test_the_panel_publishes_only_mirror_states_and_each_has_an_action():
    published = asst_panel.MIRROR_PUBLISHED_STATES
    assert published, "面板必须声明它到底会发哪些状态"
    assert set(published) <= set(MIRROR_STATES), (
        "面板发了镜像内核不认识的状态：%r" % (sorted(set(published) - set(MIRROR_STATES)),))
    assert set(published) == set(MIRROR_STATES), (
        "六个发布点必须覆盖镜像的全部状态（少一个就是用户看不到那件事）：%r"
        % (sorted(set(MIRROR_STATES) - set(published)),))
    for state in published:
        assert state in ACTION_TABLE, "每个状态都要回答「桌宠怎么表现」：%s" % state


def test_the_real_overlay_host_class_is_a_supported_shape():
    """真 `app._OverlayChatHost`（`__slots__` 只有 `_shell`）上必须能找回管理器。

    上一条用例用的是同形替身；这一条钉**真类**——`_chat_host()` 在 overlay 拓扑下
    返回的就是它，若哪天它改了槽位名，这里先红，而不是等用户发现桌宠没反应。
    """
    from pet.app import _OverlayChatHost

    rec = _Recorder()
    host = _OverlayChatHost(_OverlayShellLike(rec))
    assert asst_panel.assistant_mirror_manager(host) is rec
    assert asst_panel.assistant_mirror_manager(
        _OverlayChatHost(_OverlayShellLike(None))) is None


def test_an_old_turns_barrier_never_overrides_a_new_turns_working(tmp_path):
    """旧轮的交付屏障结算时用户已经手动开了新回合：镜像不许被旧轮的终态盖掉。

    发布闭包绑的是**那一轮**（代次）；不绑的话，一次慢写盘（10 ms 起）就能让"上一轮
    做完了"落在新回合的 `working` 之后，桌宠当场报一个假终态。
    """
    rec = _Recorder()
    panel, service, _cfg = _with(tmp_path, _Host(rec))
    try:
        rid = _send(panel, service, "第一件")
        assert rec.calls == [STATE_WORKING]
        panel.store = _GatedStore(panel.store)
        service.finished.emit(rid, "第一件答完了")
        app.processEvents()
        turn_id = next(iter(panel._delivery_barriers))

        # 用户没等屏障，直接开了新回合（第二轮已经在跑）
        second = _send(panel, service, "第二件")
        assert panel._active_request_id == second

        # 旧轮屏障此刻才结算
        panel.store.pending = False
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert STATE_DONE not in rec.calls, rec.calls
        assert STATE_FAILED not in rec.calls, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()
