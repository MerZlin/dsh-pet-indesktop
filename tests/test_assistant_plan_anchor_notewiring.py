# -*- coding: utf-8 -*-
"""9A3 收尾：planner 侧的 `todo_write` 提示必须走**同一个**重锚判定。

为什么单独一个文件：DS 交这一批时明确留了一条"没做"——`_prompt_note` 仍然每回合
把账本塞进 planner 请求（它当时被禁止改 `agent_tools.py`）。但 planner 请求一轮
里会发好几次（每个工具轮一次），那才是 token 真正贵的一侧；只省回答侧等于没解决
"机械每步注入"。这里在 `plan.py` 内部收口（不改 `agent_tools.py`），并用**真实
`prepare_turn` 回合**钉住，不只测纯函数——前两批各栽过一次"单元绿、接线漏"。
"""

from __future__ import annotations

import pytest

from pet.assistant import plan as asst_plan
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.config import Config

LEDGER_TEXTS = ("准备发布说明", "跑一遍回归", "写验收记录")


def _config(tmp_path) -> Config:
    cfg = Config(base=tmp_path)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    return cfg


def _session(cfg):
    return asst_session.new_session(cfg, provider_id="p", system_prompt="")


def _write_ledger(cfg, session_id, texts=LEDGER_TEXTS):
    asst_plan.write_items(
        cfg, session_id, [{"text": text, "status": "pending"} for text in texts])


@pytest.fixture(autouse=True)
def _clean_state():
    """隔离进程内重锚表（与 `tests/test_assistant_plan_anchor.py` 同款清法）。"""
    def reset():
        lock = getattr(asst_plan, "_ANCHOR_LOCK", None)
        if lock is None:
            return
        with lock:
            asst_plan._ANCHOR_RECORDS.clear()
            asst_plan._STEERING_WATCH.clear()

    reset()
    yield
    reset()


def _planner_note(cfg, session_id) -> str:
    """真实的 `todo_write.prompt_note()`——planner 请求就是读它。"""
    tool = asst_plan.make_todo_tool(cfg, session_id)
    assert tool is not None
    return tool.prompt_note()


def test_the_planner_note_is_gated_by_the_same_decision(tmp_path):
    """同一个账本，跟着重锚判定走：注入的回合才有提示，其余回合是空串。"""
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id)

    # 还没跑过任何回合（判定没发生）→ 不许把账本塞进 planner
    assert _planner_note(cfg, session.session_id) == "", "没重锚就不该有 planner 提示"

    total = 0
    one_block = 0
    reasons: list[str] = []
    for _ in range(8):
        decision = asst_plan.anchor_for_turn(
            session.session_id, asst_plan.load_items(cfg, session.session_id))
        note = _planner_note(cfg, session.session_id)
        total += len(note)
        reasons.append(decision.reason)
        if decision.inject:
            assert note, "判定要注入，planner 提示却是空串"
            assert LEDGER_TEXTS[0] in note
            one_block = len(note)
        else:
            assert note == "", f"判定不注入（{decision.reason!r}）却给了 planner 提示"

    # 8 个回合只该在 first / stale 时注入（第 1 回合 + 每 ANCHOR_STALE_TURNS 回合一次）
    injected = [reason for reason in reasons if reason]
    assert injected == [asst_plan.REASON_FIRST, asst_plan.REASON_STALE], injected
    # token 真降：8 回合的实际总字符数 == 注入次数 × 单块长度（其余回合是 0）
    assert one_block > 0
    assert total == one_block * len(injected), (total, one_block, injected)
    assert total < one_block * 8, "8 个回合都塞的话会是 8 倍单块"


def test_a_zero_turn_does_not_leak_the_ledger_into_the_planner(tmp_path):
    """判定记录被清掉（新进程/删会话）后，planner 侧也必须回到空串。"""
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id)
    asst_plan.anchor_for_turn(
        session.session_id, asst_plan.load_items(cfg, session.session_id))
    assert _planner_note(cfg, session.session_id), "第一回合应该注入"

    asst_plan.forget_anchor(session.session_id)
    assert _planner_note(cfg, session.session_id) == ""


def test_real_turn_keeps_answer_and_planner_sides_in_step(tmp_path):
    """真实 `prepare_turn`：回答侧注入了，本回合的 planner 提示才跟着有。"""
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id)

    first = asst_turn.prepare_turn(cfg, user_text="开始", session=session)
    assert asst_plan.PLAN_HEAD in first.messages[0]["content"], "第一回合回答侧应注入"
    assert _planner_note(cfg, session.session_id), "第一回合 planner 侧应同步注入"

    second = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    assert asst_plan.PLAN_HEAD not in second.messages[0]["content"], "第二回合账本没变，不该注入"
    assert _planner_note(cfg, session.session_id) == "", "planner 侧也必须同步不注入"
