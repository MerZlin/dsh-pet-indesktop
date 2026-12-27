# -*- coding: utf-8 -*-
"""`ask_user` **接上界面**：问题卡 / 等待态 / 停止 / 原因码人话。

内核（`pet/chat/agent_ask.py`）与工具（`agent_tools.ask_tool`）由上一批交付，但界面
上一片空白：没有任何装配点注入呈现器，所以工具永远返回 `ask_no_surface`。本文件钉的
是接线之后的五条红线（对应任务书「红线」五条）：

1. **有回调**：问题上屏 → 点一个选项 → 工具拿到回答 → 回合继续（并且**不是**新回合）；
2. **点停止**：等待被中断，工具返回取消语义（`tool_cancelled`），**不挂死**；
3. **超时**：明说「没等到回答」，不是沉默；
4. **没有回调的装配点**（调度器 / 角色扮演）：仍然 `ask_no_surface`，不弹卡、不挂死
   （`turn.prepare_turn` 不给就不注入，默认值一个字都没变）；
5. **等待期间界面文案不是「正在执行」**，而且**原因码不上屏**——九个原因码每一个都
   有一句中文，真实链路（旁白行 → `_on_activity` → 步骤行）里查不到 `ask_` 前缀。

另外两条纪律：不影响既有 12 条斜杠命令（`/stop` 恰恰在最该用的时候被测到）与计划卡
（两张卡同时在消息流里时不互相顶掉、位置顺序稳定）。

三条「不挂死」的证明都靠**带硬超时的等待**：工具在预算内没返回就是用例失败，而不是
让整跑挂住。
"""

from __future__ import annotations

import http.server
import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import activity_lines  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import plan_mode as pm  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant import turn as asst_turn  # noqa: E402
from pet.chat import agent_ask  # noqa: E402
from pet.chat import agent_progress as ap  # noqa: E402
from pet.chat import agent_tools as at  # noqa: E402
from pet.chat.models import ProviderConfig, WebSearchSettings  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _send,
)

app = QApplication.instance() or QApplication([])

QUESTION = "这套素材叫哪个名字？"
OPTIONS = ("肥鱼", "小飞鱼")


# ------------------------------------------------------------------ 支架
def _pump_until(predicate, budget: float = 10.0) -> bool:
    """跑 GUI 事件循环直到条件成立（排队信号只在这段时间里被投递）。"""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return bool(predicate())


def _in_thread(fn):
    """在独立线程里跑（工具线程的替身），返回 ``(线程, 结果箱)``。"""
    box: dict = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 原样带回用例线程
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True, name="ask-ui-test")
    thread.start()
    return thread, box


def _settle(thread, box, budget: float = 15.0):
    """等工具线程返回；没在预算内返回就是**挂死**（用例失败）。"""
    assert _pump_until(lambda: not thread.is_alive(), budget), (
        f"工具挂死了：{budget:.0f} 秒内没有返回")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _tools_ready(tmp_path, cfg):
    """工具面打开（否则 `build_agent_runtime` 返回 None，测得就是"未知工具"）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return workspace


def _dispatch_registry(cfg, session_id, presenter):
    """**真实派发装配点**（`build_registry`）：聊天窗 / 助手 / 角色扮演的同一条路径。"""
    config = ProviderConfig("ask-ui", base_url="http://127.0.0.1:1", model="m")
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = at.build_agent_runtime(
        cfg, "", turn="ask-ui", session=session_id, ask_user=presenter)
    assert config.agent is not None, "工具没挂上：先看 `_tools_ready` 的键"
    return at.build_registry(config)


def _ask(registry, question=QUESTION, options=OPTIONS, **kw):
    args = {"question": question}
    if options is not None:
        args["options"] = list(options)
    args.update(kw)
    return registry.run("ask_user", args)


@pytest.fixture(autouse=True)
def _no_dangling_asks():
    """用例之后关掉可能残留的挂起提问（与内核用例同一条纪律）。"""
    yield
    for ticket in agent_ask.pending_tickets():
        ticket.close("test_teardown")


def _open_panel(tmp_path, *, tools: bool = True):
    panel, service, cfg = _panel(tmp_path)
    if tools:
        _tools_ready(tmp_path, cfg)
    return panel, service, cfg


def _start_pending_ask(panel, service, cfg, *, presenter=None, **kw):
    """开一个回合 + 在**工具线程**上问一句；返回 ``(线程, 结果箱, 呈现器)``。

    呈现器**不从面板的字段里拿**：这里读的是面板真正交给派发的那一个运行环境
    （`panel._active_runtime`）——如果面板没有把呈现器注入回合，`runtime.ask_user`
    就是 None，工具会返回 `ask_no_surface`，这条用例当场红（而不是"测试自己塞了一个
    呈现器，于是生产上没接线也照样绿"）。
    """
    _send(panel, service, "给素材起个名字")
    if presenter is None:
        runtime = getattr(panel, "_active_runtime", None)
        assert runtime is not None, "这一回合没有装配出运行环境（前置不成立）"
        presenter = getattr(runtime, "ask_user", None)
        assert presenter is not None, (
            "面板没有把呈现器注入运行环境：工具会永远返回 ask_no_surface")
    registry = at.ToolRegistry([at.ask_tool(
        _runtime_for(presenter, cfg, panel.current_session_id()))],
        require_args_keys=True)
    thread, box = _in_thread(lambda: _ask(registry, **kw))
    assert _pump_until(lambda: panel.ask_card() is not None), "问题卡没有上屏"
    return thread, box, presenter


def _runtime_for(presenter, cfg, session_id):
    """一个只装了 `ask_user` 的运行环境（工具本身是真的，呈现器是给定的那一个）。"""
    return at.build_agent_runtime(
        cfg, "", turn="ask-ui", session=session_id, ask_user=presenter)


# ------------------------------------------------------------------ 1. 有人接
def test_a_question_reaches_the_screen_and_the_chosen_option_goes_back(tmp_path):
    """问题上屏 → 点一个选项 → 工具拿到那句回答（红线 1 的前半段）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)

        card = panel.ask_card()
        assert card is not None and not card.isHidden(), "等回答时问题卡要在消息流里"
        text = card.text()
        assert QUESTION in text, f"卡上没有正文：{text!r}"
        for option in OPTIONS:
            assert option in text, f"卡上漏了选项「{option}」：{text!r}"
        assert [button.text() for button in card.option_buttons] == list(OPTIONS)

        card.option_buttons[1].click()
        outcome = _settle(thread, box)

        assert outcome.ok is True, outcome
        assert "用户回答：小飞鱼" in outcome.text, outcome.text
        assert at.UNTRUSTED_NOTE in outcome.text, "工具结果一律按不可信输入标记"
        assert agent_ask.pending_count() == 0, "回答之后不许留下悬挂的等待对象"
        # 卡上留着用户答了什么（它是这一回合的现场，不是一条要落盘的消息）
        assert _pump_until(
            lambda: panel.ask_card() is not None and "你答：小飞鱼" in panel.ask_card().text())
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_answering_in_the_composer_is_not_a_new_turn(tmp_path):
    """也可以自己打字回答：那句话**交给工具**，不是一个新回合（红线 1 的另一半）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)
        sent_before = len(service.sent)

        panel.set_input_text("都不是，我要绿色")
        panel.send_message()
        outcome = _settle(thread, box)

        assert outcome.ok is True, outcome
        assert "用户回答：都不是，我要绿色" in outcome.text, outcome.text
        assert len(service.sent) == sent_before, "回答不是新回合：一句都不许再发给模型"
        assert panel.input_text() == "", "交出去的那句话要从输入区清掉"
        assert agent_ask.pending_count() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_real_turn_keeps_going_after_the_answer(tmp_path):
    """**真回合**：真 `ChatService` → 真 provider → 真工具循环，答完模型继续说完。

    这是红线 1 的端到端证据：脚本化端点只有在第二次规划请求里真的读到
    「用户回答：红」时才放行，否则这一轮会带着 `blocked_reason` 停下。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    with _AskEndpoint() as endpoint:
        panel, service, cfg = _real_panel(tmp_path, endpoint.url)
        try:
            panel.set_input_text("帮这套素材起名")
            panel.send_message()
            assert _pump_until(lambda: panel.ask_card() is not None, budget=30.0), (
                f"问题卡没有上屏（端点数 {len(endpoint.requests)}，"
                f"阻塞原因 {endpoint.blocked_reason!r}）")
            assert QUESTION in panel.ask_card().text()

            panel.ask_card().option_buttons[0].click()
            assert _pump_until(lambda: not panel._busy, budget=60.0), (
                f"答完之后回合没有结束（端点数 {len(endpoint.requests)}，"
                f"阻塞原因 {endpoint.blocked_reason!r}）")

            assert endpoint.blocked_reason == "", endpoint.blocked_reason
            assert endpoint.answer_seen == "红", endpoint.answer_seen
            reply = panel._bubbles[-1].text()
            assert "就叫「红」" in reply, reply
            assert "收到回答" in panel._bubbles[-1].steps_text(), (
                f"成功那一问的播报行没有上屏：{panel._bubbles[-1].steps_text()!r}")
            assert agent_ask.pending_count() == 0
            assert panel.ask_card() is None, "回合结束后不许留一张已经无效的卡"
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()
            service.shutdown()
            _pump_deferred()


# ------------------------------------------------------------------ 2. 等待态
def test_the_waiting_state_does_not_pretend_to_be_working(tmp_path):
    """等待期间文案是「等你回答」，不是「正在执行」（红线 5）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)
        try:
            text = panel.state_text()
            assert "等你回答" in text, f"状态行没有说在等回答：{text!r}"
            assert "正在执行" not in text and "正在处理" not in text, (
                f"等待期间不许写成在干活：{text!r}")
            assert "秒" in text, f"没有说最多等多久：{text!r}"
            # 停止按钮就是取消入口，等待期间必须还在
            assert not panel.stop_button.isHidden(), "等待期间停止键不许消失"
            assert panel.ask_pending() is True, "真源（票据）说没有人在等"
            # 卡上也说清了"也可以打一行字"
            assert "输入框" in panel.ask_card().text()
        finally:
            panel.stop_message()
            _settle(thread, box)
            assert panel.ask_pending() is False, "停止之后票据必须收掉"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_composer_while_a_question_waits_says_typing_is_an_answer(tmp_path):
    """P1-3 缺口 2：等回答时输入框提示要说清"打字就是回答"，答完/撤掉后回到原档。

    修前等待期间 placeholder 仍是忙时那句「排队：这一轮结束后自动发出」——用户看不出
    这时候打字**就是**答案（`_answer_ask` 会把这句话交给工具），要么去翻卡片，要么以为
    这一轮卡住了。三档（等回答 / 忙 / 空闲）都在这条用例里走一遍。
    """
    from pet.assistant import cards as cards_mod

    panel, service, cfg = _open_panel(tmp_path)
    try:
        assert panel.input.placeholderText() == cards_mod.COMPOSER_IDLE_HINT
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)
        rid = service.sent[-1][2]
        try:
            assert panel.ask_pending() is True, "前置不成立：没有一问在等"
            asking = panel.input.placeholderText()
            assert asking == cards_mod.COMPOSER_ASKING_HINT, (
                f"等回答时输入框提示还是原来那句：{asking!r}")
            assert "回答" in asking, asking
            assert "排队" not in asking, f"等回答时不许说这是排队：{asking!r}"

            # 回答（点卡上的选项）→ 这一轮还在跑，提示回到"忙时"那一档
            panel.ask_card().option_buttons[0].click()
            _settle(thread, box)
            assert panel.ask_pending() is False
            assert panel.input.placeholderText() == cards_mod.COMPOSER_BUSY_HINT, (
                f"答完之后「直接回答」还挂着：{panel.input.placeholderText()!r}")
        finally:
            if thread.is_alive():
                panel.stop_message()
                _settle(thread, box)

        # 回合收口（卡被摘掉）→ 回到空闲那句
        service.finished.emit(rid, "好了。")
        assert _pump_until(lambda: not panel._busy), panel.state_text()
        assert panel.ask_card() is None, "回合都结束了，卡还在"
        assert panel.input.placeholderText() == cards_mod.COMPOSER_IDLE_HINT, (
            f"空闲之后提示没有恢复：{panel.input.placeholderText()!r}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_question_still_waiting_when_the_turn_ends_leaves_no_answer_hint(tmp_path):
    """P1-3 缺口 2 的另一半：回合先收口、卡后摘掉，提示也必须回到空闲那一档。

    这一条单独钉，是因为**摘卡**发生在 `_set_busy(False)` 里、而忙态那次重算还看得见
    票据——只按"状态行改写"重算一次的话，屏上会留一句对着空气的「直接回答」。
    """
    from pet.assistant import cards as cards_mod

    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)
        rid = service.sent[-1][2]
        try:
            assert panel.input.placeholderText() == cards_mod.COMPOSER_ASKING_HINT
            # 不答也不撤：这一轮直接收口（票跟着回合走，卡一起摘掉）
            service.finished.emit(rid, "好了。")
            assert _pump_until(lambda: not panel._busy), panel.state_text()
            assert panel.ask_pending() is False, "终态到了，等回答的票据必须收掉"
            assert panel.ask_card() is None, "终态到了，屏上不许留一张对着死回合的卡"
            assert panel.input.placeholderText() == cards_mod.COMPOSER_IDLE_HINT, (
                f"卡都摘了，输入框还在邀请你回答：{panel.input.placeholderText()!r}")
        finally:
            if thread.is_alive():
                panel.stop_message()
                _settle(thread, box)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_waiting_is_one_deadline_timer_not_a_poll_loop(tmp_path):
    """等待不靠轮询：面板只有一个**单发**截止定时器，探针次数仍是内核那点量级。

    起点的次序是固定的：内核先建预算（`agent_ask._ask_guarded` 的 `Deadline(budget)`）
    再弹卡，面板的定时器在**呈现器里**才上弦（`_on_ask_question`）——所以"工具已经返回"
    总比"界面那一帧到点"早零点几到几十毫秒。直接断言 `isActive() is False` 等于拿调度
    抖动当判据（本机实测 5 次里 4 次为 True，全量日志同一处红）。这里等它到点，
    再钉住"到过点就不再上弦"（循环定时器会重新 active）。
    """
    from PySide6.QtCore import QTimer

    panel, service, cfg = _open_panel(tmp_path)
    try:
        probes_before = agent_ask.probe_count()
        thread, box, _presenter = _start_pending_ask(
            panel, service, cfg, timeout_s=1)
        timer = panel._ask_timer
        assert isinstance(timer, QTimer)
        assert timer.isSingleShot() is True, "截止定时器必须是单发（不是每 N 毫秒查一次）"
        assert timer.isActive() is True

        outcome = _settle(thread, box, budget=15.0)
        assert outcome.code == agent_ask.CODE_TIMEOUT
        assert _pump_until(lambda: not timer.isActive(), 5.0), "截止定时器一直没有到点"
        probes = agent_ask.probe_count() - probes_before

        assert probes <= 24, f"1 秒等待里探针 {probes} 次，退避失效（在忙等？）"
        assert panel.ask_pending() is False, "到点之后票据必须收掉"
        assert _pump_until(lambda: not timer.isActive(), 1.0)
        assert timer.isActive() is False, "超时之后不许还在走（不是循环定时器）"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 3. 停止
def test_the_stop_button_interrupts_the_wait_without_hanging(tmp_path):
    """点停止 → 等待被中断、工具返回取消语义、不挂死（红线 2）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)

        started = time.monotonic()
        panel.stop_message()
        outcome = _settle(thread, box, budget=5.0)
        elapsed = time.monotonic() - started

        assert outcome.ok is False
        assert outcome.code == "tool_cancelled", outcome.code
        assert agent_ask.pending_count() == 0
        # 0 延迟通道：实测远小于退避重检的上界（PROBE_MAX_S = 250ms）
        assert elapsed < agent_ask.PROBE_MAX_S, f"取消花掉 {elapsed * 1000:.0f}ms"
        # 界面：卡上明说这一轮停了，不再是等着你
        card = panel.ask_card()
        assert card is not None and card.is_resolved(), "停止之后卡还停在「等回答」"
        assert "停" in card.text(), card.text()
        print(f"\n[ask_user/停止] 从按下停止到工具返回：{elapsed * 1000:.2f} ms")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_stop_is_not_swallowed_as_an_answer(tmp_path):
    """等回答时 `/stop` 仍是**命令**（不是把 "/stop" 当回答交出去）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)

        panel.set_input_text("/stop")
        panel.send_message()
        outcome = _settle(thread, box, budget=5.0)

        assert outcome.ok is False
        assert outcome.code == "tool_cancelled", outcome.code
        assert "用户回答" not in outcome.text, "斜杠命令被当成回答送给了模型"
        assert agent_ask.pending_count() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_user_can_give_up_one_question_without_stopping_the_turn(tmp_path):
    """「算了」只撤这一问（`ask_surface_closed`）：回合继续，模型按理解往下做。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg)

        card = panel.ask_card()
        card.skip_button.click()
        outcome = _settle(thread, box, budget=5.0)

        assert outcome.ok is False
        assert outcome.code == agent_ask.CODE_SURFACE_CLOSED, outcome.code
        assert panel._busy is True, "撤掉一问不是停回合"
        assert "跳过" in card.text() or "撤" in card.text(), card.text()
        assert agent_ask.pending_count() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 4. 超时
def test_a_timeout_is_shown_as_no_answer_rather_than_silence(tmp_path):
    """自己等超时 → 卡与状态行都明说「没等到回答」（红线 3）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        thread, box, _presenter = _start_pending_ask(panel, service, cfg, timeout_s=1)
        outcome = _settle(thread, box, budget=15.0)

        assert outcome.ok is False
        assert outcome.code == agent_ask.CODE_TIMEOUT
        assert "没等到回答" in outcome.text, outcome.text
        assert agent_ask.pending_count() == 0
        assert _pump_until(
            lambda: panel.ask_card() is not None
            and "没等到回答" in panel.ask_card().text()), (
            f"卡上没有说超时：{panel.ask_card().text() if panel.ask_card() else None!r}")
        assert "没等到回答" in panel.state_text(), panel.state_text()
        # 超时之后那一问已经不能点了
        card = panel.ask_card()
        assert all(not button.isEnabled() for button in card.option_buttons)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 5. 原因码人话
def test_every_reason_code_has_a_chinese_sentence():
    """十个原因码一个不落；英文码不许原样出现在要上屏的那句话里。"""
    from pet.assistant import ask_card as ask_card_mod

    codes = sorted(
        value for name, value in vars(agent_ask).items()
        if name.startswith("CODE_") and isinstance(value, str))
    assert len(codes) >= 10, codes
    for code in codes:
        assert code in ask_card_mod.CODE_TEXTS, f"{code} 没有中文说法（会原样上屏）"
        sentence = ask_card_mod.CODE_TEXTS[code]
        assert sentence and not sentence.isascii(), (code, sentence)
        rewritten = ask_card_mod.readable_step(f"🛠 调用工具没成功：{code}")
        assert code not in rewritten, rewritten
        assert sentence in rewritten, rewritten


def test_no_reason_code_reaches_the_conversation(tmp_path):
    """真实链路（旁白行 → `_on_activity` → 步骤行）里查不到 `ask_` 前缀。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        rid = _send(panel, service, "看一眼")
        codes = (agent_ask.CODE_NO_SURFACE, agent_ask.CODE_TIMEOUT,
                 agent_ask.CODE_SURFACE_CLOSED)
        for code in codes:
            line = ap.ProgressNarrator().narrate(
                ap.result_progress("ask_user", {"question": "x"}, ok=False,
                                   code=code))[0]
            # P1 播报名册补齐（2026-10-31）之后旁白行**自己**就带人话：英文码不再出现
            # 在行里，面板侧那道 `ask_card.readable_step` 对新行因此是 no-op（老会话
            # 落盘的行仍靠它兜底）。这里钉的是"核心表已经说人话"这个更强的事实。
            assert code not in line, f"原因码还在旁白行里：{line!r}"
            assert ap.ASK_REASON_TEXT[code] in line, f"旁白行没带人话：{line!r}"
            service.activity.emit(rid, "status", line)
            app.processEvents()

        visible = panel._bubbles[-1].steps_text()
        assert "ask_" not in visible, f"原因码原样上屏了：{visible!r}"
        assert "提问没成功" in visible, f"没有换成一句人话：{visible!r}"
        for sentence in ("没有能回答的地方", "没等到回答", "问题被撤下了"):
            assert sentence in visible, f"缺一句人话：{sentence!r} / {visible!r}"
        # 改写之后仍是**步骤行**（重开时回步骤条，不落进思考面板）
        steps, others = activity_lines.split(visible.splitlines())
        assert len(steps) == 3, (steps, others)
        assert others == [], others
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 6. 没人接
def test_without_a_presenter_it_still_refuses_and_no_card_appears(tmp_path):
    """调度器 / 角色扮演这类装配点：`ask_no_surface`、不弹卡、不挂死（红线 4）。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        _send(panel, service, "随便说一句")
        registry = _dispatch_registry(cfg, panel.current_session_id(), None)
        started = time.monotonic()
        thread, box = _in_thread(lambda: _ask(registry))
        outcome = _settle(thread, box, budget=5.0)
        elapsed = time.monotonic() - started

        assert outcome.ok is False
        assert outcome.code == agent_ask.CODE_NO_SURFACE
        assert elapsed < 1.0, f"没人接时不许等：实测 {elapsed:.2f}s"
        assert panel.ask_card() is None, "没人能回答时一张卡都不许弹"
        assert agent_ask.pending_count() == 0
        assert panel.state_text() == "" or "等你回答" not in panel.state_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_prepare_turn_injects_a_presenter_only_when_one_is_handed_in(tmp_path):
    """默认值一个字都没变：不传 `ask_user=` 就等于"这条路上没人能回答"。"""
    from pet.config import Config

    cfg = Config(base=tmp_path / "cfg")
    _tools_ready(tmp_path, cfg)
    plain = asst_turn.prepare_turn(cfg, user_text="问一句")
    assert plain.runtime is not None
    assert plain.runtime.ask_user is None, "聊天窗/角色扮演不许凭空拿到呈现器"

    seen: list = []

    def presenter(question, ticket):
        seen.append(question)
        ticket.answer("蓝")

    wired = asst_turn.prepare_turn(cfg, user_text="问一句", ask_user=presenter)
    assert wired.runtime.ask_user is presenter, "注入了就必须一路带到运行环境"
    outcome = at.build_registry(wired.provider_config).run(
        "ask_user", {"question": "用哪个颜色？"})
    assert outcome.ok is True and "用户回答：蓝" in outcome.text, outcome.text
    assert seen and seen[0].question == "用哪个颜色？"


# ------------------------------------------------------------------ 7. 不打扰既有面
def test_the_declared_slash_commands_are_untouched(tmp_path):
    """声明表里每一条都仍绑着（`/undo` `/plan` `/remember` `/workspace` 在内）——本批不改命令表。

    这里**不再写死条数**：2026-10-31 之前这条断言钉的是「恰好 12 条」，斜杠命令批加了
    `/remember` 与 `/workspace`（12→14）之后它就变成假红。真值只有 `BUILTIN_SPECS`
    一个来源，钉绝对值等于把第二份真源写进测试。改成「与声明表逐条对齐 + 全部绑着 +
    本批没塞命令」，既不会漂，也没有放宽：未绑定的命令、少一条、多一条都会照样红。
    """
    panel, _service, _cfg = _open_panel(tmp_path, tools=False)
    try:
        registry = panel.command_registry()
        specs = registry.commands()
        from pet.assistant import commands as commands_mod
        declared = commands_mod.BUILTIN_SPECS
        assert {spec.name for spec in specs} == {spec.name for spec in declared}
        assert "undo" in {spec.name for spec in specs}, "既有 `/undo` 不许被挤掉"
        assert registry.unbound() == (), registry.unbound()
        assert not hasattr(ask_card_module(), "COMMANDS"), "提问不许顺手加命令"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_pending_question_does_not_disturb_the_plan_card(tmp_path):
    """两张卡同时在消息流里：计划卡在上、问题卡在下，计划卡的按钮照样能点。"""
    panel, service, cfg = _open_panel(tmp_path)
    try:
        sid = panel.current_session_id()
        pm.enter(cfg, sid, goal="把笔记整理成清单")
        pm.submit(cfg, sid, ("读一遍", "整理成清单"))
        panel._refresh_plan_ui()
        plan_card = panel.plan_card()
        assert plan_card is not None, "计划卡没上屏（前置不成立）"

        thread, box, _presenter = _start_pending_ask(panel, service, cfg)
        ask_card = panel.ask_card()
        assert ask_card is not None
        # 2026-11-21：问题卡站在输入框上方的**决策宿主**里（不再冒充消息），
        # 于是它不可能盖住/顶掉消息流里的计划卡。
        assert ask_card.parentWidget() is panel.decision_dock.holder("ask")
        assert not panel.conversation_body.isAncestorOf(ask_card)
        # 位置关系看**底栏布局序**（这一条用例不依赖窗口是否已经结算过几何）：
        # 决策宿主排在输入框之前 = 在它上方。
        bottom = panel._bottom_layout
        assert 0 <= bottom.indexOf(panel.decision_dock) < bottom.indexOf(panel.composer)
        assert panel.conversation_layout.indexOf(ask_card) == -1

        plan_card.approve_button.click()
        app.processEvents()
        assert pm.snapshot(cfg, sid).state == pm.STATE_EXECUTING
        assert panel.plan_card() is plan_card, "问题卡把计划卡顶掉了"

        panel.ask_card().option_buttons[0].click()
        _settle(thread, box, budget=5.0)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def ask_card_module():
    from pet.assistant import ask_card as module

    return module


# ---------------------------------------------------------------- 真回合的端点
class _AskEndpoint:
    """脚本化 OpenAI 兼容端点：先调 `ask_user`，再要求看到回答，最后说一句结论。"""

    def __init__(self):
        self.requests: list = []
        self.planner_requests: list = []
        self.tool_messages: list = []
        self.blocked_reason = ""
        self.answer_seen = ""
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server 的接口
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw.decode("utf-8"))
                endpoint.requests.append(body)
                if "tools" in body:
                    endpoint.planner_requests.append(body)
                kind, payload = endpoint.respond(body)
                if kind == "json":
                    out = json.dumps({"choices": [{"message": payload}]}).encode()
                else:
                    out = (
                        b"".join(
                            b"data: " + json.dumps({"choices": [item]}).encode() + b"\n\n"
                            for item in payload)
                        + b"data: [DONE]\n\n")
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def respond(self, body):
        messages = body.get("messages") or []
        last = messages[-1] if messages else {}
        role = str(last.get("role") or "") if isinstance(last, dict) else ""
        if "tools" not in body:
            return "sse", [{"delta": {"content": "好，就叫「红」。"}, "finish_reason": "stop"}]
        if role == "tool":
            content = str(last.get("content") or "")
            self.tool_messages.append(content)
            marker = "用户回答："
            if marker not in content:
                self.blocked_reason = (
                    f"工具结果里没有用户的回答：{content[:400]!r}")
            else:
                self.answer_seen = content.split(marker, 1)[1].split("\n", 1)[0].strip()
            return "json", {"role": "assistant", "content": "无需工具"}
        return "json", {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "ask-1",
                "type": "function",
                "function": {
                    "name": "ask_user",
                    "arguments": json.dumps(
                        {"question": QUESTION, "options": ["红", "蓝"],
                         "timeout_s": 30},
                        ensure_ascii=False),
                },
            }],
        }


def _real_panel(tmp_path, endpoint_url):
    """面板 + **真** `ChatService`（真 provider / 真工具循环）。"""
    from pet.config import Config
    from pet.assistant import session as asst_session

    cfg = Config(base=tmp_path / "config")
    settings = cfg.chat_settings()
    provider = settings.active_config
    provider.base_url = endpoint_url
    provider.model = "ask-scripted"
    provider.timeout = 30.0
    provider.api_key = ""
    cfg.set_chat_settings(settings)
    _tools_ready(tmp_path, cfg)
    panel = asst_panel.AssistantPanel(
        cfg, service=ChatService(provider=OpenAICompatibleProvider()))
    app.processEvents()
    assert asst_session.store(cfg) is not None
    return panel, panel.service, cfg


# ------------------------------------------- 选项是「行式选项」，不是又一个输入框
#: ops5.5 复核 ④/⑩：旧 ask 卡的选项当时是"白底 + 1px 描边 + 8px 圆角 + 整宽"，和输入框
#: 同形；同一张卡的提示却写着「点一个选项」。下面这几条钉住"行式选项"的语言与它的可用性。
def _ask_card_with(options, seconds=60):
    from types import SimpleNamespace

    from pet.assistant.ask_card import AskUserCard

    card = AskUserCard()
    card.show_question(SimpleNamespace(request_id="ask:style", question="用哪个名字？",
                                       options=tuple(options), timeout_s=seconds))
    card.resize(760, 320)
    card.show()
    _pump_until(lambda: card.isVisibleTo(None) or True, 1.0)
    return card


def _sheet_blocks():
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    return table


def test_the_ask_options_read_as_rows_not_inputs():
    """选项是**暖底行**（SINK + 发丝线 + 左对齐 + hover 叠层），不是白底输入框。"""
    card = _ask_card_with(("归档清单", "项目笔记整理"))
    try:
        table = _sheet_blocks()
        base = table["QPushButton#assistant-ask-option"]
        assert base["background"].upper() == theme.SINK.upper(), base
        assert base["border"].upper().endswith(theme.LINE.upper()), base
        assert base["border-radius"] == f"{theme.RADIUS_FIELD}px", base
        assert base.get("text-align", "").lower() == "left", base
        # 三个状态都得有（焦点/悬停/不可点不是靠"看起来能点"猜出来的）
        assert table["QPushButton#assistant-ask-option:hover"]["background"].upper() == (
            theme.TOKENS["HOVER"].upper())
        assert table["QPushButton#assistant-ask-option:focus"]["border"].upper().endswith(
            theme.PRIMARY.upper())
        assert table["QPushButton#assistant-ask-option:disabled"]["color"].upper() == (
            theme.INK_MUTED.upper())
        for button in card.option_buttons:
            assert button.property("decisionAction") is True
            assert button.property("primary") in (None, False), "选项不是主操作"
            assert button.height() == 28, button.height()
    finally:
        card.deleteLater()
        _pump_deferred()


def test_a_long_option_keeps_its_full_text_and_still_answers_verbatim():
    """长中文：整宽、不裁字；点下去交回去的仍是**选项原文**（一个字都不改）。"""
    long_option = "按截止时间从近到远排列，并且把已经过期的条目单独放一份清单"
    card = _ask_card_with((long_option, "按优先级"))
    try:
        button = card.option_buttons[0]
        assert button.text() == long_option
        needed = button.fontMetrics().horizontalAdvance(long_option)
        assert button.width() >= needed + 16, (
            "长选项被裁了", button.width(), needed)
        delivered = []
        card.answered.connect(delivered.append)
        button.click()
        assert delivered == [long_option], delivered
    finally:
        card.deleteLater()
        _pump_deferred()


def test_the_waiting_hint_says_most_wait_n_seconds():
    """同一句话在两处必须同一套措辞：`最多等 N 秒`（不是「最多等你 N 秒」）。"""
    from pet.assistant import ask_card

    hint = ask_card.waiting_hint(60)
    assert "最多等你" not in hint, hint
    assert "最多等 60 秒" in hint, hint
    card = _ask_card_with(("甲", "乙"), seconds=60)
    try:
        assert "最多等 60 秒" in card.hint_label.text(), card.hint_label.text()
    finally:
        card.deleteLater()
        _pump_deferred()


def test_the_ask_skip_and_the_harness_skip_share_one_secondary_look():
    """旧 ask 的「算了」与 Harness 的「先不回答」是**同一枚 secondary**，不是两种长相。"""
    from pet.assistant.ask_card import SKIP_OBJECT
    from pet.chat.question_card import QuestionCard, QuestionPrompt

    table = _sheet_blocks()
    assert f"QPushButton#{SKIP_OBJECT}" not in table, (
        "「算了」又长回了专属样式规则，两边就不是同一枚按钮了")
    card = _ask_card_with(("甲", "乙"))
    try:
        skip = card.skip_button
        assert skip.property("decisionAction") is True
        assert skip.property("primary") in (None, False)
        assert skip.height() == 28, skip.height()
        prompt = QuestionPrompt(question_id="q:1", question_revision=1, identity={},
                                question="用哪个名字？", options=("甲", "乙"),
                                default_answer="甲", expires_at="")
        other = QuestionCard(prompt)
        try:
            assert other._skip.property("decisionAction") is True
            assert other._skip.property("primary") in (None, False)
            assert other._skip.height() == skip.height()
            assert other._skip.styleSheet() == "" and skip.styleSheet() == ""
        finally:
            other.deleteLater()
            _pump_deferred()
    finally:
        card.deleteLater()
        _pump_deferred()
