# -*- coding: utf-8 -*-
"""4.5.0 P0-3：计划卡上的「开始执行」必须**真的开一个执行回合**。

**缺陷原状**：`panel.approve_plan` 只调 `plan_mode.approve`（解除写闸）并把状态行写成
"现在按计划执行"，**没有任何回合被派发**——模型永远收不到"开始执行"这件事。用户看到的
是一句承诺，盘上什么都没发生。

**现在的口径**：批准成功且闸门放行之后，立刻派发一个后续回合，它的用户消息是一条
看得见的指令（`panel.APPROVED_PLAN_INSTRUCTION` =「按已批准计划开始执行。」）。不伪造
助手回答：助手气泡照旧是流式态，正文等真正的模型回复。

本文件的用例走**真实产品路径**：真 `AssistantPanel` → 卡上的按钮 → 真 `ChatService`
→ 假 provider（只替换网络）。断言的是"provider 真的收到了新请求"与"请求里带着已批准
计划"，而不是面板内部某个标志。
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import plan_mode as pm  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

STEPS = ("读一遍现有实现", "把状态机写成纯函数", "补用例并跑通")


class _RecordingProvider:
    """假 provider：只替换网络；记录每一次请求的 messages。"""

    def __init__(self, answer: str = "开始按计划做。") -> None:
        self.answer = answer
        self.requests: list = []

    def stream(self, messages, config, cancel):
        self.requests.append([dict(message) for message in messages])
        yield self.answer


class _RecordingService(ChatService):
    """真 `ChatService` + 一份"发过哪些回合"的账（`send` 记一笔再交给真实现）。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.sent: list = []

    def send(self, messages, config, request_id=None):
        self.sent.append((list(messages), config, request_id))
        return super().send(messages, config, request_id=request_id)


def _pump_until(predicate, budget: float = 8.0) -> bool:
    import time

    loop = QEventLoop()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        loop.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
        if predicate():
            return True
    return predicate()


def _panel(tmp_path, provider):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", False)
    # 提炼/压缩都是旁路：关掉它们，这条用例只量"批准有没有派发回合"。
    cfg.set("chat_memory_auto_extract", False)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    service = _RecordingService(provider=provider)
    panel = asst_panel.AssistantPanel(cfg, service=service)
    return panel, service, cfg


def _awaiting(panel, cfg, steps=STEPS):
    """把状态机推到 `awaiting_approval`（= 模型刚 `submit_plan` 完的那一刻）。"""
    session_id = panel.current_session_id()
    pm.enter(cfg, session_id, goal="把笔记整理成一份清单")
    pm.submit(cfg, session_id, steps)
    panel._refresh_plan_ui()
    return session_id


def _user_text(request) -> str:
    content = request[-1]["content"]
    if isinstance(content, str):
        return content
    return "".join(
        str(part.get("text") or "") for part in content if isinstance(part, dict))


def _retire(panel, service) -> None:
    try:
        service.detach()
    except Exception:  # noqa: BLE001 - 收尾路径不许影响断言
        pass
    panel.close()
    panel.deleteLater()
    app.processEvents()


# ------------------------------------------------------------------ 1. 批准即执行
def test_approving_the_plan_dispatches_a_real_execution_turn(tmp_path):
    """点「开始执行」：provider 真的收到一次新请求，而且请求里带着已批准的计划。"""
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        session_id = _awaiting(panel, cfg)
        assert pm.snapshot(cfg, session_id).state == pm.STATE_AWAITING_APPROVAL
        assert provider.requests == [], "批准之前一个请求都不许发"

        panel.plan_card().approve_button.click()

        # 批准本身是同步落盘的；派发也是同步进 service（与手打发送同一条路径）
        assert pm.snapshot(cfg, session_id).state == pm.STATE_EXECUTING
        assert pm.snapshot(cfg, session_id).status == pm.STATUS_APPROVED
        assert len(service.sent) == 1, "批准之后必须真的派发一个回合"
        instruction = asst_panel.APPROVED_PLAN_INSTRUCTION
        assert _user_text(service.sent[-1][0]) == instruction
        # 落成**用户消息**（看得见、可追溯）：派发那一刻会话最后一条就是它
        assert panel.session.messages[-1].role == "user"
        assert panel.session.messages[-1].content == instruction
        assert panel._answer_bubble().text() == "", "不许伪造助手回答"

        assert _pump_until(lambda: provider.requests), "provider 一次请求都没收到"
        assert len(provider.requests) == 1
        assert _user_text(provider.requests[-1]) == instruction

        # 新回合的 system 里带着"已批准、按计划执行"这一段（闸门与计划都在提示里）
        system = str(provider.requests[-1][0]["content"])
        assert "计划已获用户批准" in system, "执行段没有进提示：模型不知道可以动手了"
        for index, step in enumerate(STEPS, start=1):
            assert step in system, f"提示里缺了第 {index} 步，模型照不了计划做"

        # 回答是**真回复**（`U0,A0` 顺序），不是把指令抄成助手正文
        assert _pump_until(lambda: len(panel.session.messages) >= 2)
        user_message, reply = panel.session.messages[-2], panel.session.messages[-1]
        assert user_message.role == "user" and user_message.content == instruction
        assert reply.role == "assistant" and reply.content != instruction
    finally:
        _retire(panel, service)


def test_a_legacy_card_cannot_approve_a_revision_it_has_not_rendered(tmp_path):
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        session_id = _awaiting(panel, cfg)
        card = panel.plan_card()
        assert "第 1 版" in card.text()
        changed_steps = ("重新核对目录",)
        with ThreadPoolExecutor(max_workers=1) as worker:
            updated = worker.submit(pm.submit, cfg, session_id, changed_steps).result(timeout=10)
        assert updated.revision == 2
        assert "第 1 版" in card.text()

        card.approve_button.click()

        snap = pm.snapshot(cfg, session_id)
        assert (snap.state, snap.status, snap.revision, snap.steps) == (
            pm.STATE_AWAITING_APPROVAL, pm.STATUS_DRAFT, 2, changed_steps,
        )
        assert not service.sent
        assert "第 2 版" in panel.state_text()
        assert "第 2 版" in panel.plan_card().text()

        panel.plan_card().approve_button.click()
        assert len(service.sent) == 1
        assert _pump_until(lambda: len(provider.requests) == 1)
        assert changed_steps[0] in str(provider.requests[0][0]["content"])
    finally:
        _retire(panel, service)


# ------------------------------------------------------------------ 2. 只执行一次
def test_approving_twice_only_runs_one_turn(tmp_path):
    """重复点击 / 迟到重复信号：只执行一次。"""
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        _awaiting(panel, cfg)
        card = panel.plan_card()
        card.approve_button.click()
        # 同一个信号再来一次（按钮已经禁用，这里直接打信号——模拟迟到重复投递）
        card.approve_requested.emit(1)
        assert len(service.sent) == 1, "重复点击派发了第二个回合"

        # 等这一轮真的收口，再点一次「开始执行」（状态机已进入 executing）
        assert _pump_until(lambda: panel._busy is False), "这一轮没有收口"
        said = panel.approve_plan()
        assert "不能" in said, said
        assert len(service.sent) == 1, "收口之后再批准一次又派发了一个回合"
        assert len(provider.requests) == 1
    finally:
        _retire(panel, service)


def test_a_duplicate_approval_signal_for_the_same_plan_dispatches_once(tmp_path):
    """同一个「开始执行」信号连投两次（同一个版本）：一次回合，一句用户消息。"""
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        session_id = _awaiting(panel, cfg)
        snapshot = pm.snapshot(cfg, session_id)
        first, reason = panel._start_approved_plan(snapshot)
        assert first is False and "没有被批准" in reason, (
            "还没批准就派发了一个回合（批准失败必须零派发）")

        pm.approve(cfg, session_id)
        approved = pm.snapshot(cfg, session_id)
        assert panel._start_approved_plan(approved)[0] is True
        assert panel._start_approved_plan(approved)[0] is False, "同一份计划执行了两次"
        assert len(service.sent) == 1
    finally:
        _retire(panel, service)


# ------------------------------------------------------------------ 3. 不派发的两种情形
def test_approving_without_a_plan_dispatches_nothing(tmp_path):
    """没有可批准的计划（关闭态 / 只进了规划但没提交）：批准失败，零派发。"""
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        said = panel.approve_plan()
        assert said, "批准失败必须给一句人话原因"
        assert "不能" in said or "没有可批准" in said, said
        assert service.sent == [], "批准失败还是派发了回合"

        # 只进了规划、还没提交计划：同样不许批准、更不许派发
        session_id = panel.current_session_id()
        pm.enter(cfg, session_id)
        said = panel.approve_plan()
        assert pm.snapshot(cfg, session_id).state == pm.STATE_PLANNING
        assert service.sent == [], "规划态批准失败之后还是派发了回合"
        assert provider.requests == []
        assert said
    finally:
        _retire(panel, service)


def test_a_revised_plan_is_not_executed(tmp_path):
    """「改一改」把批准收回：再点开始执行既不批准也不派发。"""
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        session_id = _awaiting(panel, cfg)
        panel.revise_plan()
        assert pm.snapshot(cfg, session_id).state == pm.STATE_PLANNING
        assert pm.snapshot(cfg, session_id).can_execute_plan is False

        said = panel.approve_plan()
        assert "不能" in said, said
        assert service.sent == [], "改回规划态之后还是派发了回合"
        assert provider.requests == []
        assert pm.snapshot(cfg, session_id).state == pm.STATE_PLANNING
    finally:
        _retire(panel, service)


def test_a_voided_plan_is_not_executed(tmp_path):
    """「放弃」之后这份计划永远不会被执行（再点也不派发）。"""
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        session_id = _awaiting(panel, cfg)
        panel.void_plan()
        assert pm.snapshot(cfg, session_id).can_execute_plan is False

        said = panel.approve_plan()
        assert "作废" in said or "不能" in said, said
        assert service.sent == []
        assert provider.requests == []
    finally:
        _retire(panel, service)


# ------------------------------------------------------------------ 4. 忙时不硬塞
def test_approving_while_a_turn_runs_executes_as_soon_as_it_ends(tmp_path):
    """忙时点「开始执行」：批准**当场落盘**，派发排在收口之后，而且只派一次。

    计划卡是在模型 `submit_plan` 之后上屏的，那一刻这一轮往往还在跑。抢正在跑的那一轮
    会把它的正文扔掉，所以这里记一个只有一个槽位的待办；这一轮收口之后自动兑现。
    """
    provider = _RecordingProvider()
    panel, service, cfg = _panel(tmp_path, provider)
    try:
        session_id = _awaiting(panel, cfg)
        panel.set_input_text("先随便说一句")
        panel.send_message()
        assert panel._busy is True
        assert len(service.sent) == 1

        said = panel.approve_plan()
        assert "还在跑" in said, said
        assert pm.snapshot(cfg, session_id).state == pm.STATE_EXECUTING, (
            "批准必须当场落盘：界面说的和闸门用的不能是两件事")
        assert len(service.sent) == 1, "忙时不许抢这一轮去派发"

        # 再点一次（状态机已进 executing）不许产生第二个待办、也不许当场派发
        panel.approve_plan()
        assert len(service.sent) == 1

        # 这一轮收口 → 待办自动兑现，执行回合真的开出去
        assert _pump_until(lambda: len(service.sent) == 2), "收口之后没有自动开始执行"
        assert _user_text(service.sent[-1][0]) == asst_panel.APPROVED_PLAN_INSTRUCTION
        assert _pump_until(lambda: len(provider.requests) == 2), "执行回合没有真的发请求"
        parsed = [request for request in provider.requests
                  if _user_text(request) == asst_panel.APPROVED_PLAN_INSTRUCTION]
        assert len(parsed) == 1, f"执行回合派发了 {len(parsed)} 次"
    finally:
        _retire(panel, service)


# ------------------------------------------------------------------ 5. 宽泛 except 的界线
def test_a_signature_type_error_is_named_instead_of_swallowed():
    """`send_text` 关键字漂移是接线缺陷：TypeError 原文与类型都必须留在可见原因里。

    这里不构造面板，只钉住那句可见原因的规则：宽泛 `except Exception` 允许，但
    `TypeError` 不许被写成一句没有原因的"派发失败"。
    """
    from pet.assistant.plan_approval import failure_text

    drift = TypeError("send_text() got an unexpected keyword argument 'approved_plan'")
    said = failure_text("派发失败", drift)
    assert "TypeError" in said and "approved_plan" in said, said
    assert "接线签名不一致" in said, said

    blank = failure_text("派发失败", RuntimeError())
    assert "RuntimeError" in blank, "空消息的异常也不能退化成没有原因"
    assert blank != "派发失败（）"
