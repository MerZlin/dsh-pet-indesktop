# -*- coding: utf-8 -*-
"""K6A 忙时插话（steering）：队列机制 + provider 真实接线。

这一族盯的是"接上了没有"，不是"字段存在"：

- 队列是上限与状态的唯一权威：`offer / drain / take_followup / cancel` 四个迁移
  原子化，绑定 `expectedTurnId`（旧回合、错误会话不能 offer/drain）；
- 注入只发生在**完整 step 边界**——绝不插进 assistant `tool_calls` 与其 tool result
  之间；每条补充至多注入一次，同时进入 planner 与最终回答的工作副本；
- 停止优先：已 drain 的事实留下（final 事件照样交付），未 drain 的永不再注入，
  也不再发 planner/final/后续请求；
- 没有 steering 字段的普通 AI/角色对话：事件与请求逐字节不变；
- 图片在 planner 走文本形态，最终请求沿用既有多模态形状。

provider 侧的用例走**真实的** `OpenAICompatibleProvider.stream`（只替换网络两处：
`_complete_json` 与 `_stream_answer`），真实 `prepare_turn` 与真实工具注册表。
"""

from __future__ import annotations

import copy
import json
import threading

import pytest

from pet.assistant import turn as turn_mod
from pet.chat.agent_tools import ToolOutcome, ToolRegistry, ToolSpec
from pet.chat.models import ProviderConfig
from pet.chat.providers import OpenAICompatibleProvider, StreamEvent


# ---------------------------------------------------------------- 测试替身：只替换网络


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：planner 请求与最终回答都由脚本给，编排/工具/事件全是生产代码。"""

    def __init__(self, rounds=(), answer="完成"):
        self.rounds = list(rounds)
        self.answer = answer
        self.planner_payloads: list = []
        self.answer_messages = None
        self.before_planner = None      # callable(round_no)
        self.on_answer = None           # callable(messages)

    def _complete_json(self, payload, config, response_holder, on_submit=None):
        # K6A-FIX：真实提交点先跑（判负会抛 `_SteeringAborted`），**之后**才记录
        # "这次请求发生过"——顺序反了就等于把没发出去的请求算成已发出。
        if on_submit is not None:
            on_submit()
        self.planner_payloads.append(copy.deepcopy(payload["messages"]))
        if self.before_planner is not None:
            self.before_planner(len(self.planner_payloads) - 1)
        if not self.rounds:
            return {"content": "", "tool_calls": []}
        return self.rounds.pop(0)

    def _stream_answer(self, messages, config, cancel_event, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = copy.deepcopy(messages)
        if self.on_answer is not None:
            self.on_answer(messages)
        yield self.answer
        return True

    def _open(self, payload, config, accept, on_submit=None):   # pragma: no cover
        raise AssertionError("这一族测试不许真的发请求")


def _drain(generator):
    """把生成器跑到头，返回 (事件列表, return 值)。"""
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return events, stop.value


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def _probe_registry(handler=None, *, cancel_mode=None):
    from pet.chat import tool_execution as tx

    return ToolRegistry([ToolSpec(
        "probe", "测试用探针", {"type": "object", "properties": {"n": {"type": "integer"}}},
        handler or (lambda args: ToolOutcome("探针完成")),
        cancel=cancel_mode or tx.CANCEL_COOPERATIVE, timeout_s=30.0, idempotent=True)])


def _use_probe_registry(monkeypatch, handler=None):
    """把"按 config 装配注册表"这一步换成受控探针（编排/工具执行仍是生产代码）。"""
    registry = _probe_registry(handler)
    from pet.chat import agent_tools as agent_tools_mod

    monkeypatch.setattr(agent_tools_mod, "build_registry", lambda config: registry)
    return registry


# ---------------------------------------------------------------- 队列机制（纯）


def _queue(**kwargs):
    from pet.chat.steering import SteeringQueue

    return SteeringQueue("turn-1", session_id="sess-1", **kwargs)


def _offer(queue, text, **kwargs):
    return queue.offer(display_text=text, request_text=text, **kwargs)


def test_offer_then_a_committed_claim_returns_each_supplement_exactly_once_in_order():
    queue = _queue()
    first = _offer(queue, "先看 A")
    second = _offer(queue, "再看 B")
    assert first.accepted and second.accepted
    assert first.message_id and first.message_id != second.message_id
    assert queue.pending_count == 2

    claim_id, claimed = queue.claim()
    assert [item.display_text for item in claimed] == ["先看 A", "再看 B"]
    assert queue.injected() == (), "占用不是已发出"
    assert queue.commit(claim_id) is True
    assert [item.message_id for item in queue.injected()] == [
        first.message_id, second.message_id]
    assert queue.pending_count == 0
    # 第二个边界（重复占用）什么都不给：同一条补充不许发出两次
    assert queue.claim() == ("", ())
    assert len(queue.injected()) == 2


def test_a_second_claim_is_empty_and_does_not_touch_the_sent_fact():
    """第二个边界只是空操作；`injected()` 仍是这一回合已经发出过的全部。"""
    queue = _queue()
    one = _offer(queue, "第一条")
    claim_id, _items = queue.claim()
    assert queue.commit(claim_id) is True
    assert queue.claim() == ("", ())
    assert [item.message_id for item in queue.injected()] == [one.message_id]


def test_the_ninth_supplement_is_rejected_without_disturbing_the_accepted_ones():
    from pet.chat.steering import CODE_FULL, MAX_ITEMS

    queue = _queue()
    accepted = [_offer(queue, f"第 {index} 条") for index in range(MAX_ITEMS)]
    assert all(result.accepted for result in accepted)
    rejected = _offer(queue, "第九条")
    assert rejected.accepted is False
    assert rejected.code == CODE_FULL
    assert rejected.reason and str(MAX_ITEMS) in rejected.reason
    # 被拒的那条没有占位：已接受的 8 条仍然原样在队列里
    assert queue.pending_count == MAX_ITEMS
    _claim_id, claimed = queue.claim()
    assert [item.display_text for item in claimed] == [
        f"第 {index} 条" for index in range(MAX_ITEMS)]


def test_a_single_supplement_over_the_item_budget_is_rejected_with_a_reason():
    from pet.chat.steering import CODE_ITEM_TOO_LONG, MAX_ITEM_CHARS

    queue = _queue()
    too_long = _offer(queue, "字" * (MAX_ITEM_CHARS + 1))
    assert too_long.accepted is False
    assert too_long.code == CODE_ITEM_TOO_LONG
    assert "12000" in too_long.reason
    assert queue.pending_count == 0
    # 正好等于上限的那条可以通过（边界含在内）
    assert _offer(queue, "字" * MAX_ITEM_CHARS).accepted is True


def test_the_total_budget_rejects_the_item_that_would_overflow_it():
    from pet.chat.steering import CODE_TOTAL_TOO_LONG, MAX_TOTAL_CHARS

    queue = _queue()
    chunk = "字" * (MAX_TOTAL_CHARS // 2)
    assert _offer(queue, chunk).accepted is True
    assert _offer(queue, chunk).accepted is True
    overflow = _offer(queue, "再补一点")
    assert overflow.accepted is False
    assert overflow.code == CODE_TOTAL_TOO_LONG
    assert queue.pending_count == 2


def test_rejection_does_not_consume_the_character_budget():
    """被拒的条目一个字节都不占预算：之后的合法补充仍然按原额度通过。"""
    from pet.chat.steering import MAX_ITEM_CHARS, MAX_TOTAL_CHARS

    queue = _queue()
    assert _offer(queue, "字" * (MAX_ITEM_CHARS + 5)).accepted is False
    chunk = "字" * MAX_ITEM_CHARS
    assert _offer(queue, chunk).accepted is True
    assert _offer(queue, chunk).accepted is True
    assert queue.total_chars == MAX_TOTAL_CHARS
    # 合计额度用完之后，下一条被拒；再换一条短的也仍被拒（额度只增不减）
    assert _offer(queue, "再来一点").accepted is False


def test_an_empty_supplement_is_rejected_before_it_can_be_shown():
    from pet.chat.steering import CODE_EMPTY

    queue = _queue()
    for blank in ("", "   ", "\n\n"):
        result = queue.offer(display_text=blank, request_text=blank)
        assert result.accepted is False
        assert result.code == CODE_EMPTY
    assert queue.pending_count == 0


def test_a_queue_bound_to_another_turn_or_session_refuses_offer_and_drain():
    """绑定 expectedTurnId：旧回合 / 错误会话来 offer 或 drain 都不许生效。"""
    from pet.chat.steering import CODE_STALE

    queue = _queue()
    stale_offer = queue.offer(display_text="旧窗口的话", request_text="旧窗口的话",
                              turn_id="turn-0", session_id="sess-1")
    assert stale_offer.accepted is False
    assert stale_offer.code == CODE_STALE
    wrong_session = queue.offer(display_text="别的会话", request_text="别的会话",
                                turn_id="turn-1", session_id="sess-2")
    assert wrong_session.accepted is False
    assert wrong_session.code == CODE_STALE
    assert queue.pending_count == 0

    good = _offer(queue, "本轮的话", turn_id="turn-1", session_id="sess-1")
    assert good.accepted is True
    # 错误回合来占用：什么都不取走（那条补充仍留给真正的回合）
    assert queue.claim(turn_id="turn-0") == ("", ())
    assert queue.pending_count == 1
    _claim_id, claimed = queue.claim(turn_id="turn-1")
    assert claimed[0].message_id == good.message_id


def test_a_duplicate_message_id_is_rejected_instead_of_replacing_the_first_one():
    from pet.chat.steering import CODE_DUPLICATE

    queue = _queue()
    assert _offer(queue, "第一次", message_id="m1").accepted is True
    again = _offer(queue, "同一条又来一次", message_id="m1")
    assert again.accepted is False
    assert again.code == CODE_DUPLICATE
    assert [item.display_text for item in queue.claim()[1]] == ["第一次"]


def test_cancel_before_any_claim_hands_back_what_was_kept_and_never_sends():
    from pet.chat.steering import CODE_CLOSED

    queue = _queue()
    saved = _offer(queue, "还没被看到的话")
    kept = queue.cancel()
    assert [item.message_id for item in kept] == [saved.message_id], (
        "取消要把没发出去的补充交回调用方，界面据此保留（不静默丢）")
    assert queue.claim() == ("", ()), "停止之后占用不许再让任何补充生效"
    assert queue.injected() == ()
    assert queue.take_followup() == (), "停止之后不许自动开后续回合"
    late = _offer(queue, "停下来之后又打的字")
    assert late.accepted is False and late.code == CODE_CLOSED
    assert queue.pending_count == 0


def test_commit_before_cancel_keeps_the_sent_fact_and_never_retains_it():
    """两种交错顺序的另一半：先提交后停止，已发出的事实不丢、也不会被算成没生效。"""
    queue = _queue()
    injected = _offer(queue, "赶在停止之前")
    claim_id, _items = queue.claim()
    assert queue.commit(claim_id) is True
    kept = queue.cancel()
    assert [item.message_id for item in queue.injected()] == [injected.message_id]
    assert kept == (), "已经发出过的补充不许同时算 retained"
    assert queue.claim() == ("", ())
    assert queue.take_followup() == ()


def test_take_followup_merges_the_pending_batch_and_closes_the_queue():
    from pet.chat.steering import CODE_CLOSED

    queue = _queue()
    one = _offer(queue, "迟到一")
    two = _offer(queue, "迟到二")
    batch = queue.take_followup()
    assert [item.message_id for item in batch] == [one.message_id, two.message_id]
    assert queue.pending_count == 0
    # 后续回合只开一次：再取就空了，之后的 offer 也不许挤进已经关掉的回合
    assert queue.take_followup() == ()
    assert queue.claim() == ("", ())
    assert _offer(queue, "又一条").code == CODE_CLOSED


def test_followup_does_not_swallow_the_already_injected_ones():
    queue = _queue()
    injected = _offer(queue, "规划阶段就进去了")
    claim_id, _items = queue.claim()
    assert queue.commit(claim_id) is True
    late = _offer(queue, "回答中途才到")
    batch = queue.take_followup()
    assert [item.message_id for item in batch] == [late.message_id]
    assert [item.message_id for item in queue.injected()] == [injected.message_id]


def test_planner_message_is_text_only_while_the_answer_keeps_the_multimodal_shape():
    queue = _queue()
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    _offer(queue, "看这张图", images=(image,))
    assert queue.commit(queue.claim()[0]) is True
    item = queue.injected()[0]

    planner_message = item.planner_message()
    assert planner_message["role"] == "user"
    assert isinstance(planner_message["content"], str), (
        "planner 是纯文本请求：绝不能把 image_url 段发给它")
    assert "看这张图" in planner_message["content"]
    assert "1 张" in planner_message["content"]

    answer_message = item.answer_message()
    segments = answer_message["content"]
    assert isinstance(segments, list) and segments[0]["type"] == "text"
    assert segments[0]["text"] == "看这张图"
    assert segments[1] == image


def test_concurrent_offers_never_exceed_the_caps_or_lose_an_accepted_item():
    """队列是线程安全的：8 个线程同时抢，容量与字数上限都不许被冲过去。"""
    from pet.chat.steering import MAX_ITEMS, MAX_ITEM_CHARS, MAX_TOTAL_CHARS

    queue = _queue()
    results: list = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(index):
        barrier.wait()
        chunk = "字" * (MAX_ITEM_CHARS // 2)
        result = queue.offer(display_text=f"T{index}", request_text=chunk)
        with lock:
            results.append(result)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10.0)

    accepted = [result for result in results if result.accepted]
    assert len(accepted) <= MAX_ITEMS
    assert queue.total_chars <= MAX_TOTAL_CHARS
    assert len({result.message_id for result in accepted}) == len(accepted)
    # 并发也不许把占用当成已发出：提交之前 injected 必须是空的
    assert queue.injected() == ()
    claim_id, claimed = queue.claim()
    assert len(claimed) == len(accepted)
    assert queue.commit(claim_id) is True
    assert len(queue.injected()) == len(accepted)


# ---------------------------------------------------------------- provider 真实接线


def test_supplement_offered_during_planning_reaches_the_next_planner_request_and_the_answer(monkeypatch):
    """工具第二轮之前插话：planner 与最终回答**都**看得到同一条补充，且各一次。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
        {"content": "", "tool_calls": []},
    ])

    seen_offer: list = []

    def offer_during_first_planner(round_no):
        if round_no == 0 and not seen_offer:
            seen_offer.append(queue.offer(display_text="补充：只改第 6 行",
                                          request_text="补充：只改第 6 行"))

    provider.before_planner = offer_during_first_planner
    events, _result = _drain(provider.stream(messages, config, threading.Event()))

    steering_events = [event for event in events
                       if isinstance(event, StreamEvent) and event.kind == "steering"]
    assert [event.text for event in steering_events] == [seen_offer[0].message_id], (
        "drain 过就要发一条只带 id 的结构化事实（不带正文）")
    assert all(event.final for event in steering_events), (
        "已注入是已发生的事实：停止之后也必须能交付")

    # 第二轮 planner 请求里能看到补充，而且它排在 assistant/tool 配对之后
    second_planner = provider.planner_payloads[-1]
    assert second_planner[-1]["role"] == "user"
    assert "只改第 6 行" in second_planner[-1]["content"]
    assert second_planner[-2]["role"] == "tool"
    assert second_planner[-3]["role"] == "assistant" and second_planner[-3]["tool_calls"]

    # 最终回答也看得到同一条，但只出现一次
    final_text = json.dumps(provider.answer_messages, ensure_ascii=False)
    assert final_text.count("只改第 6 行") == 1
    assert provider.answer_messages[-1]["role"] == "user"


def test_injection_never_splits_an_assistant_tool_call_from_its_tool_result(monkeypatch):
    """协议配对：每一轮 planner 请求里 tool_calls 与 tool 响应必须严格相邻。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1}),
                                       _tool_call("c2", "probe", {"n": 2})]},
        {"content": "", "tool_calls": [_tool_call("c3", "probe", {"n": 3})]},
        {"content": "", "tool_calls": []},
    ])
    calls = {"n": 0}

    def offer_every_planner(round_no):
        calls["n"] += 1
        queue.offer(display_text=f"补充 {round_no}", request_text=f"补充 {round_no}")

    provider.before_planner = offer_every_planner
    _drain(provider.stream(messages, config, threading.Event()))

    for payload in provider.planner_payloads:
        pending = []
        for message in payload:
            if message["role"] == "assistant" and message.get("tool_calls"):
                pending = [call["id"] for call in message["tool_calls"]]
                continue
            if message["role"] == "tool":
                assert pending and message["tool_call_id"] == pending[0], (
                    "tool 响应必须紧跟在它自己的 tool_calls 之后")
                pending.pop(0)
                continue
            assert not pending, "补充被插进了 assistant tool_calls 与 tool result 之间"
        assert not pending


def test_no_supplement_keeps_the_request_and_the_event_stream_byte_identical(monkeypatch):
    """没有插话时：请求与事件序列与"完全没有 steering 字段"逐字一致。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)

    messages = [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "跑件事"}]

    def run(config):
        provider = _Scripted(rounds=[
            {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
            {"content": "", "tool_calls": []},
        ])
        events, _ = _drain(provider.stream(messages, config, threading.Event(),
                                           ))
        return (provider.planner_payloads, provider.answer_messages,
                [(event.kind, event.text, event.final) if isinstance(event, StreamEvent)
                 else event for event in events])

    plain = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    with_queue = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    with_queue.steering = SteeringQueue("turn-1", session_id="sess-1")

    assert run(plain) == run(with_queue)


def test_a_config_without_any_steering_field_is_untouched():
    """普通 AI / 角色扮演 / 网页对话：没有 steering 字段时 provider 一行都不多想。"""
    messages = [{"role": "user", "content": "你好"}]
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    assert not hasattr(config, "steering")
    provider = _Scripted(answer="你好呀")
    events, _ = _drain(provider.stream(messages, config, threading.Event()))
    assert [event for event in events if isinstance(event, StreamEvent)] == []
    assert provider.answer_messages == messages


def test_supplement_with_tools_off_is_still_injected_before_the_final_answer():
    """工具关闭时也要能在最终回答前 steering：队列不能只挂在可为 None 的 runtime 上。"""
    from pet.chat.steering import SteeringQueue

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    assert getattr(config, "agent", None) is None
    messages = [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "写一段话"}]
    provider = _Scripted(answer="写好了")
    offered = queue.offer(display_text="顺便改成三行", request_text="顺便改成三行")
    assert offered.accepted

    events, _ = _drain(provider.stream(messages, config, threading.Event()))

    assert [event.text for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == [
        offered.message_id]
    assert provider.answer_messages[-1]["role"] == "user"
    assert "顺便改成三行" in provider.answer_messages[-1]["content"]
    assert provider.planner_payloads == [], "工具关闭时不许凭空发出规划请求"


def test_a_supplement_arriving_during_the_final_stream_is_left_for_the_followup():
    from pet.chat.steering import SteeringQueue

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "写一段话"}]
    provider = _Scripted(answer="写好了")
    late: list = []

    def offer_inside_the_stream(seen_messages):
        late.append(queue.offer(display_text="回答已经开始后才到",
                                request_text="回答已经开始后才到"))

    provider.on_answer = offer_inside_the_stream
    events, _ = _drain(provider.stream(messages, config, threading.Event()))

    assert late[0].accepted is True
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == [], (
        "最终流式期间到达的补充不许塞进旧请求")
    assert "回答已经开始后才到" not in json.dumps(provider.answer_messages, ensure_ascii=False)
    assert [item.message_id for item in queue.take_followup()] == [late[0].message_id]


def test_the_caller_messages_list_is_never_mutated_by_injection(monkeypatch):
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "写一段话"}]
    snapshot = copy.deepcopy(messages)
    provider = _Scripted(answer="写好了", rounds=[{"content": "", "tool_calls": []}])
    queue.offer(display_text="补充一句", request_text="补充一句")

    _drain(provider.stream(messages, config, threading.Event()))

    assert messages == snapshot, "注入只能改工作副本，调用方的 messages 一个字节都不许动"


def test_stop_before_the_boundary_sends_no_planner_and_no_final_request():
    from pet.chat.steering import SteeringQueue

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted()
    cancel = threading.Event()
    offered = queue.offer(display_text="还没来得及说", request_text="还没来得及说")

    def stop_then_answer(seen_messages):
        raise AssertionError("停止之后不许再发最终请求")

    queue.cancel()
    cancel.set()
    events, _ = _drain(provider.stream(messages, config, cancel))

    assert provider.planner_payloads == []
    assert provider.answer_messages is None
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert [item.message_id for item in queue.injected()] == []
    assert offered.accepted is True, "停止之前已经入队的那条仍在（尚未注入）"


def test_a_real_tool_step_keeps_the_supplement_out_of_the_tool_pairing(tmp_path):
    """真实工具：写文件那一步完成后，补充才被 drain（不是在它和 tool 结果之间）。"""
    from pet.chat.steering import SteeringQueue

    from pet.config import Config

    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    plan = turn_mod.prepare_turn(cfg, user_text="写个文件")
    queue = plan.steering
    assert isinstance(queue, SteeringQueue)
    assert plan.provider_config.steering is queue

    target = workspace / "note.txt"
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call(
            "c1", "fs_write", {"path": str(target), "content": "hi"})]},
        {"content": "", "tool_calls": []},
    ])
    provider.before_planner = lambda round_no: queue.offer(
        display_text="补充：再写一行", request_text="补充：再写一行")
    _drain(provider.stream(plan.messages, plan.provider_config, threading.Event()))

    assert target.read_text(encoding="utf-8") == "hi"
    assert "再写一行" in json.dumps(provider.planner_payloads[-1], ensure_ascii=False)
    assert "再写一行" in json.dumps(provider.answer_messages, ensure_ascii=False)
    assert [item.message_id for item in queue.injected()]


def test_prepare_turn_attaches_a_queue_even_when_tools_are_disabled(tmp_path):
    from pet.chat.steering import SteeringQueue
    from pet.config import Config

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", False)
    plan = turn_mod.prepare_turn(cfg, user_text="你好")
    assert plan.runtime is None
    assert isinstance(plan.steering, SteeringQueue)
    assert plan.provider_config.steering is plan.steering
    assert plan.steering.turn_id == plan.user_message.message_id


def test_prepare_turn_reuses_an_existing_user_message_identity(tmp_path):
    """后续回合用**既有**用户消息身份：不伪造新输入、不重复 append。"""
    from pet.config import Config
    from pet.chat.models import ChatMessage

    cfg = Config(base=tmp_path / "cfg")
    existing = ChatMessage("user", "迟到的那句话")
    plan = turn_mod.prepare_turn(cfg, user_text="迟到的那句话", user_message=existing)
    assert plan.user_message is existing
    assert plan.messages[-1]["role"] == "user"
    assert "迟到的那句话" in plan.messages[-1]["content"]
    assert plan.steering.turn_id == existing.message_id


def test_two_turns_never_share_a_queue_or_a_provider_config(tmp_path):
    """每个回合都拿到**新**的 provider 配置与队列（否则两个窗口会互相 drain）。"""
    from pet.chat.steering import SteeringQueue
    from pet.config import Config

    cfg = Config(base=tmp_path / "cfg")
    first = turn_mod.prepare_turn(cfg, user_text="第一件事")
    second = turn_mod.prepare_turn(cfg, user_text="第二件事")
    assert first.provider_config is not second.provider_config
    assert isinstance(first.steering, SteeringQueue) and isinstance(second.steering, SteeringQueue)
    assert first.steering is not second.steering
    assert first.steering.turn_id != second.steering.turn_id

    first.steering.offer(display_text="给第一回合", request_text="给第一回合")
    assert second.steering.claim() == ("", ())
    assert second.steering.pending_count == 0
    assert [item.display_text for item in first.steering.claim()[1]] == ["给第一回合"]


def test_three_supplements_across_boundaries_each_reach_the_final_request_once(monkeypatch):
    """三条补充分别落在三个边界：最终回答里每条**各一次**，planner 单调累积。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
        {"content": "", "tool_calls": [_tool_call("c2", "probe", {"n": 2})]},
        {"content": "", "tool_calls": []},
    ])
    provider.before_planner = lambda round_no: queue.offer(
        display_text=f"补充 {round_no}", request_text=f"补充 {round_no}")

    _drain(provider.stream(messages, config, threading.Event()))

    final_text = json.dumps(provider.answer_messages, ensure_ascii=False)
    for round_no in range(3):
        assert final_text.count(f"补充 {round_no}") == 1, final_text
    # 第二轮 planner 看得到第一条，第三轮看得到前两条（每条只加一次）
    assert "补充 0" in json.dumps(provider.planner_payloads[1], ensure_ascii=False)
    assert "补充 1" not in json.dumps(provider.planner_payloads[1], ensure_ascii=False)
    third = json.dumps(provider.planner_payloads[2], ensure_ascii=False)
    assert third.count("补充 0") == 1 and third.count("补充 1") == 1
    assert "补充 2" not in third
    assert [item.display_text for item in queue.injected()] == [
        "补充 0", "补充 1", "补充 2"]


# ---------------------------------------------------------------- K6A-FIX：两阶段提交（claim/ack/nack）
#
# P1-1：`drain()` 把补充直接搬进"已注入"，而 provider 在**请求之前**就发事件，随后仍会
# 进入 `_complete_json` / `_stream_answer`。这里把契约改成两阶段：
#   claim  = 占用给一次即将发出的请求（**不是**已发出）
#   commit = 与 cancel 的原子仲裁；成功才算 `sent`（已随请求发出），失败则退回 pending
#   nack   = 显式退回（不发送）
# 并且**事件必须晚于它所描述的那次请求**。

def _two_phase(queue):
    from pet.chat.steering import SteeringQueue  # noqa: F401 - 确认模块可用

    return queue


def test_claim_is_not_sent_and_only_commit_makes_it_sent():
    """claim 只是"占用"，`injected()`（= 已随请求发出）必须还是空的。"""
    queue = _queue()
    offered = _offer(queue, "先占住")
    claim_id, items = queue.claim()
    assert claim_id and [item.message_id for item in items] == [offered.message_id]
    assert queue.injected() == (), "claim 不许被当成已发出"
    assert queue.state_of(offered.message_id) == "claimed"
    assert queue.commit(claim_id) is True
    assert [item.message_id for item in queue.injected()] == [offered.message_id]
    assert queue.state_of(offered.message_id) == "sent"


def test_commit_after_cancel_is_refused_and_the_item_is_never_sent():
    """取消先于提交：仲裁落败 → 退回 retained，既不 sent 也不丢。"""
    queue = _queue()
    offered = _offer(queue, "还没来得及发出")
    claim_id, items = queue.claim()
    assert items
    kept = queue.cancel()
    assert [item.message_id for item in kept] == [offered.message_id]
    assert queue.commit(claim_id) is False
    assert queue.injected() == ()
    assert queue.state_of(offered.message_id) == "retained"


def test_commit_with_a_cancelled_flag_nacks_instead_of_sending():
    """provider 会把 `cancel_event` 一起交给仲裁点：取消已经置位就不许记成 sent。"""
    queue = _queue()
    offered = _offer(queue, "停止已经按下了")
    claim_id, _items = queue.claim()
    assert queue.commit(claim_id, cancelled=True) is False
    assert queue.injected() == ()
    assert queue.pending_ids == (offered.message_id,), "退回 pending，等终态保留"
    assert queue.state_of(offered.message_id) == "pending"


def test_nack_returns_the_batch_to_pending_for_the_terminal_to_keep():
    queue = _queue()
    offered = _offer(queue, "这次不发")
    claim_id, items = queue.claim()
    assert [item.message_id for item in queue.nack(claim_id)] == [offered.message_id]
    assert queue.injected() == ()
    assert queue.pending_ids == (offered.message_id,)
    assert queue.commit(claim_id) is False, "退回过就不能再提交"
    assert [item.message_id for item in queue.cancel()] == [offered.message_id]


def test_a_sent_item_is_never_also_kept_as_retained():
    """`sent` 与 `retained` 必须互斥：停止时不许把已经发出过的那条再算成"没生效"。"""
    queue = _queue()
    first = _offer(queue, "已经发出去的那条")
    claim_id, _ = queue.claim()
    assert queue.commit(claim_id) is True
    second = _offer(queue, "还没发出去的那条")

    kept = queue.cancel()
    assert [item.message_id for item in kept] == [second.message_id]
    assert [item.message_id for item in queue.injected()] == [first.message_id]
    assert queue.state_of(first.message_id) == "sent"
    assert queue.state_of(second.message_id) == "retained"


def test_committing_the_same_claim_twice_only_sends_once():
    queue = _queue()
    offered = _offer(queue, "只算一次")
    claim_id, _ = queue.claim()
    assert queue.commit(claim_id) is True
    assert queue.commit(claim_id) is False
    assert [item.message_id for item in queue.injected()] == [offered.message_id]


def test_take_followup_also_collects_a_dangling_claim():
    """claim 之后生成器被关掉（没有 commit）：那条补充仍要能进后续回合，不能悬空。"""
    queue = _queue()
    offered = _offer(queue, "占用着没发出去")
    queue.claim()
    batch = queue.take_followup()
    assert [item.message_id for item in batch] == [offered.message_id]
    assert queue.injected() == ()
    assert queue.state_of(offered.message_id) == "followup"


# ---------------------------------------------------------------- 主线 stop-window 反例


def _cancel_at_claim(monkeypatch, cancel, *, times=1):
    """在 claim 返回之后立刻置位 cancel：模拟"停止正好落在占用与提交之间"。"""
    from pet.chat.steering import SteeringQueue

    real_claim = SteeringQueue.claim
    state = {"left": times}

    def claim_then_cancel(self, **kwargs):
        result = real_claim(self, **kwargs)
        if state["left"] > 0 and result[0]:
            state["left"] -= 1
            cancel.set()
        return result

    monkeypatch.setattr(SteeringQueue, "claim", claim_then_cancel)


def test_a_cancel_between_claim_and_commit_sends_no_planner_request(monkeypatch):
    """主线 stop-window：占用之后、提交之前按停止 → 一次 planner 都不许发。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
        {"content": "", "tool_calls": []},
    ])
    cancel = threading.Event()
    offered = queue.offer(display_text="补充一句", request_text="补充一句")
    _cancel_at_claim(monkeypatch, cancel)

    events, _ = _drain(provider.stream(messages, config, cancel))

    assert provider.planner_payloads == [], "停止落在占用与提交之间，一次规划请求都不许发"
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert queue.injected() == (), "没有发出去的补充不许记成已发出"
    assert queue.state_of(offered.message_id) in ("pending", "retained")


def test_a_cancel_between_claim_and_commit_sends_no_final_request(monkeypatch):
    """同一条纪律在最终回答路径上（工具关闭时也要守）。"""
    from pet.chat.steering import SteeringQueue

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "写一段话"}]
    provider = _Scripted(answer="不该发出的回答")
    cancel = threading.Event()
    offered = queue.offer(display_text="补充一句", request_text="补充一句")
    _cancel_at_claim(monkeypatch, cancel)

    events, _ = _drain(provider.stream(messages, config, cancel))

    assert provider.answer_messages is None, "停止落在占用与提交之间，最终请求也不许发"
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert queue.injected() == ()
    assert offered.accepted


def test_the_steering_event_always_arrives_after_the_request_it_describes(monkeypatch):
    """事件是"这次请求已经带上它"的事实，所以必须晚于那次请求本身。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
        {"content": "", "tool_calls": []},
    ])
    provider.before_planner = lambda round_no: queue.offer(
        display_text=f"补充 {round_no}", request_text=f"补充 {round_no}")

    seen: list = []
    for event in provider.stream(messages, config, threading.Event()):
        if isinstance(event, StreamEvent) and event.kind == "steering":
            # 事件说"这次请求已经带上它"，那么这次请求**必须已经进入过**，
            # 而且最近一次规划请求里就要看得到这句补充。
            last = provider.planner_payloads[-1] if provider.planner_payloads else []
            body = json.dumps(last, ensure_ascii=False)
            seen.append((event.text, body.count("补充 ")))

    assert seen, "至少有一条补充被发出并报告"
    assert all(count >= 1 for _mid, count in seen), (
        f"事件在它描述的请求之前就发出了（最近一次规划请求里还没有这条补充）：{seen}")


def test_a_cancelled_turn_never_reports_a_supplement_as_retained_after_it_was_sent(monkeypatch):
    """已经随请求发出的那条，取消之后不能又被算成 retained（P1-1 的重复记账）。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
        {"content": "", "tool_calls": []},
    ])
    cancel = threading.Event()
    provider.before_planner = lambda round_no: queue.offer(
        display_text=f"补充 {round_no}", request_text=f"补充 {round_no}")

    sent_ids = []
    for event in provider.stream(messages, config, cancel):
        if isinstance(event, StreamEvent) and event.kind == "steering":
            sent_ids.append(event.text)
            cancel.set()          # 事件到了才按停止

    assert sent_ids
    kept = queue.cancel()
    assert {item.message_id for item in queue.injected()} & {item.message_id for item in kept} == set(), (
        "同一条补充不许同时算 sent 和 retained")


# ---------------------------------------------------------------- K6A-FIX 自审：五个新脆弱假设 + 反例
#
# 两阶段提交把"占用 / 发出"分开了，新的脆弱点也跟着换了地方。每一条都是"假设能被
# 打破"的尝试：假设一旦不成立，这些用例就该变红。

def test_w1_a_failed_request_still_counts_as_sent_and_is_never_resent(monkeypatch):
    """假设 1：请求失败时，已提交的补充仍要如实算"已随请求发出"（不是没发过）。

    反例：planner 请求**带着它**发出后抛 ProviderError——它确实发出去了，
    所以 `state_of == 'sent'`，事件也已经交付，不会被终态当成"未生效"再发一遍。
    """
    from pet.chat.providers import ProviderError
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted()

    def failing_json(payload, config, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()          # 真实提交点先过：这条请求确实"发出去了"
        provider.planner_payloads.append(copy.deepcopy(payload["messages"]))
        raise ProviderError("planner 挂了")

    monkeypatch.setattr(provider, "_complete_json", failing_json)
    offered = queue.offer(display_text="补充一句", request_text="补充一句")

    events, _ = _drain(provider.stream(messages, config, threading.Event()))

    assert provider.planner_payloads, "请求确实发出去过"
    assert "补充一句" in json.dumps(provider.planner_payloads[-1], ensure_ascii=False)
    assert [event.text for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == [
        offered.message_id]
    assert queue.state_of(offered.message_id) == "sent"
    assert queue.cancel() == (), "已经发出过的不许再被当成 retained"


def test_w4_take_followup_only_collects_the_uncommitted_ones():
    """假设 4：`take_followup` 只收编"没有发出"的，已经 `sent` 的绝不进后续回合。

    反例：先提交一条（sent），再占用一条但不提交（悬空），然后取后续批次——
    批次里只能有悬空那条，已发出那条仍在 `injected()` 里。
    """
    queue = _queue()
    sent = _offer(queue, "已经发出去的")
    claim_id, _items = queue.claim()
    assert queue.commit(claim_id) is True
    dangling = _offer(queue, "占用着没发的")
    queue.claim()

    batch = queue.take_followup()
    assert [item.message_id for item in batch] == [dangling.message_id]
    assert [item.message_id for item in queue.injected()] == [sent.message_id]
    assert queue.state_of(sent.message_id) == "sent"
    assert queue.state_of(dangling.message_id) == "followup"
    # 已经交出去的批次不会因为一次 cancel 又变成 retained
    assert queue.cancel() == ()


# ---------------------------------------------------------------- 真实提交线性化点（P1 同源，主线 commit-window）
#
# 上一轮把 commit 放在 `_complete_json/_stream_answer` **之前**：那仍然只是"准备发"，
# 不是"已提交"。取消落在 commit 之后、真正的 urlopen 之前时，请求照样发出去，sent=1、
# retained=0（`.scratch/assistant-45-completion/k6a-main-commit-window-baseline.log`）。
# 这一族要求：提交点 = 真实 `_open` 里 Request 构造完、urlopen **之前**的那一次仲裁。

class _FakeResponse:
    """`urlopen` 的最小替身（只够 `_complete_json` 读一次、`_stream_answer` 读若干块）。"""

    def __init__(self, body: bytes = b"") -> None:
        self._body = body
        self._pos = 0
        self.status = 200
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


def _cancel_at_entry(provider, cancel, attr):
    """把 `_complete_json` / `_stream_answer` 包一层：**进入请求入口那一刻**置位取消。

    这正是主线反例的时序（cancel_at_request_entry=true）：旧实现此时已经 commit 过，
    所以请求照样发；新实现里提交点在 `_open` 内部，这一次取消必须让它落败。
    """
    real = getattr(provider, attr)

    if attr == "_complete_json":
        def wrapper(payload, config, response_holder, **kwargs):
            cancel.set()
            return real(payload, config, response_holder, **kwargs)
    else:
        def wrapper(messages, config, cancel_event, response_holder, **kwargs):
            cancel.set()
            return real(messages, config, cancel_event, response_holder, **kwargs)

    setattr(provider, attr, wrapper)


def test_a_cancel_at_the_request_entry_sends_no_planner_request(monkeypatch):
    """主线 commit-window 反例（planner）：0 次请求、0 条 sent、补充 retained。"""
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    provider = _Scripted(rounds=[
        {"content": "", "tool_calls": [_tool_call("c1", "probe", {"n": 1})]},
        {"content": "", "tool_calls": []},
    ])
    cancel = threading.Event()
    offered = queue.offer(display_text="补充一句", request_text="补充一句")
    _cancel_at_entry(provider, cancel, "_complete_json")

    events, _ = _drain(provider.stream(messages, config, cancel))

    assert provider.planner_payloads == [], "取消落在请求入口，planner 请求一次都不许发"
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert queue.injected() == (), "没发出去的补充不许记成已发出"
    kept = queue.cancel()
    assert [item.message_id for item in kept] == [offered.message_id], "补充必须 retained"


def test_a_cancel_at_the_request_entry_sends_no_final_request(monkeypatch):
    """同一条纪律在最终回答路径上（工具关闭时也要守）。"""
    from pet.chat.steering import SteeringQueue

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "写一段话"}]
    provider = _Scripted(answer="不该发出")
    cancel = threading.Event()
    offered = queue.offer(display_text="补充一句", request_text="补充一句")
    _cancel_at_entry(provider, cancel, "_stream_answer")

    events, _ = _drain(provider.stream(messages, config, cancel))

    assert provider.answer_messages is None, "取消落在请求入口，最终请求也不许发"
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert queue.injected() == ()
    kept = queue.cancel()
    assert [item.message_id for item in kept] == [offered.message_id]


def test_the_real_open_calls_on_submit_immediately_before_urlopen(monkeypatch):
    """`on_submit` 必须是真实 `_open` 里 urlopen **之前**的最后一步（顺序可证）。"""
    from pet.chat import providers as providers_mod

    order: list = []
    body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")

    def fake_dial(request, timeout=None, context=None, cancelled=None):
        order.append("dial")
        return _FakeResponse(body)

    monkeypatch.setattr(providers_mod.http_util, "dial", fake_dial)
    provider = OpenAICompatibleProvider()
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")

    message = provider._complete_json(
        {"model": "m", "messages": []}, config, None,
        on_submit=lambda: order.append("on_submit"))

    assert order == ["on_submit", "dial"], (
        f"提交仲裁不是拨号前的最后一步：{order}")
    assert message["content"] == "ok"


def test_a_refused_submission_never_reaches_urlopen(monkeypatch):
    """提交点判负时：一个字节都不许发（异常要穿过 `_open` 抛给调用方）。"""
    from pet.chat import providers as providers_mod
    from pet.chat.providers import _SteeringAborted

    sent: list = []
    monkeypatch.setattr(providers_mod.http_util, "dial",
                        lambda *args, **kwargs: sent.append(1))
    provider = OpenAICompatibleProvider()
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")

    def refuse():
        raise _SteeringAborted()

    try:
        provider._complete_json({"model": "m", "messages": []}, config, None, on_submit=refuse)
    except _SteeringAborted:
        pass
    else:
        raise AssertionError("提交点判负时必须把 _SteeringAborted 抛给调用方")
    assert sent == [], "提交被判负之后绝不许进 urlopen"


def test_the_live_cancel_is_read_at_the_real_submit_point(monkeypatch):
    """`on_submit` 用的是**那一刻**的取消状态：在 `_open` 内部置位取消 → 不提交、不发请求。

    这里连 `_complete_json/_stream_answer` 都不用替身：真实 `_open` 构造完 Request、
    准备 urlopen 之前的那一次仲裁，必须看见"刚刚按下的停止"。
    """
    from pet.chat import providers as providers_mod
    from pet.chat.steering import SteeringQueue

    cancel = threading.Event()
    urlopen_calls: list = []
    monkeypatch.setattr(providers_mod.http_util, "dial",
                        lambda *args, **kwargs: urlopen_calls.append(1))

    real_headers = providers_mod.build_browser_headers

    def headers_then_cancel(extra=None):
        cancel.set()                     # 就在 _open 内部、on_submit 之前
        return real_headers(extra)

    monkeypatch.setattr(providers_mod, "build_browser_headers", headers_then_cancel)

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "写一段话"}]
    offered = queue.offer(display_text="补充一句", request_text="补充一句")
    provider = OpenAICompatibleProvider()

    events, _ = _drain(provider.stream(messages, config, cancel))

    assert urlopen_calls == [], "提交点已经看见取消，urlopen 不许发生"
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert queue.injected() == ()
    kept = queue.cancel()
    assert [item.message_id for item in kept] == [offered.message_id]


def test_the_real_submit_point_covers_the_planner_path_too(monkeypatch):
    """真实 `_open` + 真实 `_complete_json` 的 planner 路径：提交点判负 → 一次请求都不发。

    与上一条同源，只是走"工具阶段"那条路（主线反例里的 planner: request_count=1 就是它）。
    """
    from pet.chat import providers as providers_mod
    from pet.chat.steering import SteeringQueue

    _use_probe_registry(monkeypatch)
    cancel = threading.Event()
    urlopen_calls: list = []
    monkeypatch.setattr(providers_mod.http_util, "dial",
                        lambda *args, **kwargs: urlopen_calls.append(1))

    real_headers = providers_mod.build_browser_headers

    def headers_then_cancel(extra=None):
        cancel.set()                     # 就在 _open 内部、on_submit 之前
        return real_headers(extra)

    monkeypatch.setattr(providers_mod, "build_browser_headers", headers_then_cancel)

    queue = SteeringQueue("turn-1", session_id="sess-1")
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.steering = queue
    messages = [{"role": "user", "content": "跑件事"}]
    offered = queue.offer(display_text="补充一句", request_text="补充一句")
    provider = OpenAICompatibleProvider()

    events, _ = _drain(provider.stream(messages, config, cancel))

    assert urlopen_calls == [], "规划请求也不许在提交点判负之后发出去"
    assert [event for event in events
            if isinstance(event, StreamEvent) and event.kind == "steering"] == []
    assert queue.injected() == ()
    assert [item.message_id for item in queue.cancel()] == [offered.message_id]
