# -*- coding: utf-8 -*-
"""计划模式在默认引擎上的**产品侧**三件事（H0-W76 缺陷 1）。

真机缺陷（`H0-W75-G5-LEGACY-14` §3.1）：药丸说「计划模式 · 规划中」，`fs_write` 却直接
把文件写出来了。闸门在 Rust 进程里不存在，所以产品必须做三件它能做的事，而且每件都只有
一处实现——本文件钉住这三处：

1. **说出来**：计划模式的「只读两态」下，提交载荷带 `planMode: true`；`off` /
   `executing` 一个键都不带（没有计划模式的回合，载荷与之前逐字节相同）。
2. **说清楚**：默认引擎拒绝时给的理由码 `HG-PLAN-READONLY` 被换成**同一句**人话
   （旧引擎那句「计划模式里批准前不动手」），不因为工具在哪个进程里跑而换说法。
3. **摆上屏**：那一行的事实里真的带着这句话（`ToolRow.step_detail`），"没执行"不再是
   一个没有理由的状态。

执行侧的真的拒绝由 Rust 侧证（`crates/pet-harness/tests/plan_mode_gate.rs`）与真进程用例
`tests/test_assistant_harness_plan_mode_e2e.py` 证；这里只证产品说的话与它一致。
"""
from __future__ import annotations

import types

from pet.assistant import harness_lane as lane_mod
from pet.assistant import harness_projection as proj
from pet.assistant import plan_mode


class _Panel:
    """`_payload_extra` 只问面板一件事：这个会话此刻在计划模式的哪一态。"""

    def __init__(self, state=""):
        self._state = state
        self.config = types.SimpleNamespace(dir="")
        self.session = types.SimpleNamespace(character_id="assistant")

    def plan_state(self):
        return self._state


def _extra(state, budget=None):
    lane = lane_mod.HarnessLane(_Panel(state))
    return lane._payload_extra(budget)


# ---------------------------------------------------------------------------
# ① 说出来：只在只读两态声明
# ---------------------------------------------------------------------------

def test_the_payload_declares_plan_mode_in_the_two_read_only_states():
    for state in (plan_mode.STATE_PLANNING, plan_mode.STATE_AWAITING_APPROVAL):
        extra = _extra(state)
        # 载荷里现在有三个房客（`budgetTopUp` / `planMode` / `sourceKind`，后者是 P1-1 的
        # 来路声明），所以这里断言的是「planMode 这一位说了什么」，不是「载荷只有它」。
        assert (extra or {}).get("planMode") is True, (state, extra)


def test_the_payload_says_nothing_outside_those_two_states():
    # `off`（没开）与 `executing`（已经批准）都必须一个键都不带：前者是旧行为逐字节
    # 不变，后者是"批准之后闸门必须打开"——写成 True 会让用户批准了也动不了手。
    for state in (plan_mode.STATE_OFF, plan_mode.STATE_EXECUTING, "", "unknown-state"):
        assert "planMode" not in (_extra(state) or {}), (state, _extra(state))


def test_the_extra_really_lands_in_the_submitted_payload():
    """第二个半环：`payload_extra` 经 `harness_context.payload_for` 真的进载荷。

    只断言 `_payload_extra` 的返回值不够——提交链是"lane 给 extra → payload_for 合并"，
    断在中间就会漏掉"给了没用"的一类缺陷。
    """
    from pet.assistant import harness_context as context_mod

    context = context_mod.HarnessContext(text="write the note")
    payload = context_mod.payload_for(context, extra=_extra(plan_mode.STATE_PLANNING))
    assert payload["planMode"] is True
    off = context_mod.payload_for(context, extra=_extra(plan_mode.STATE_OFF))
    assert "planMode" not in off


def test_the_budget_top_up_still_rides_the_same_extra():
    extra = _extra(plan_mode.STATE_PLANNING, {"requests": 4})
    # 三个房客各带自己的键，互不覆盖：追加预算、计划模式、来路。
    assert extra == {
        "budgetTopUp": {"requests": 4},
        "planMode": True,
        "sourceKind": "ui",
    }, extra
    assert _extra(plan_mode.STATE_OFF, {"requests": 4}) == {
        "budgetTopUp": {"requests": 4},
        "sourceKind": "ui",
    }


def test_an_unreadable_state_does_not_claim_plan_mode():
    class Broken(_Panel):
        def plan_state(self):
            raise RuntimeError("磁盘读不出来")

    lane = lane_mod.HarnessLane(Broken())
    assert "planMode" not in (lane._payload_extra(None) or {})


# ---------------------------------------------------------------------------
# ② 说清楚：两个引擎的理由码换成同一句话
# ---------------------------------------------------------------------------

def test_both_engines_say_the_same_sentence():
    legacy = plan_mode.readable_step("写文件 a.txt · plan_mode_readonly 拒绝")
    harness = plan_mode.readable_step("写文件 a.txt · HG-PLAN-READONLY 拒绝")
    assert plan_mode.READONLY_STEP_TEXT in legacy
    assert plan_mode.READONLY_STEP_TEXT in harness
    assert "plan_mode_readonly" not in legacy
    assert plan_mode.HARNESS_READONLY_CODE not in harness


def test_a_line_without_the_code_is_returned_untouched():
    text = "读文件 a.txt · 完成"
    assert plan_mode.readable_step(text) == text


# ---------------------------------------------------------------------------
# ③ 摆上屏：那一行带着"为什么不开始"
# ---------------------------------------------------------------------------

def _row(**kwargs):
    defaults = dict(operation_id="operation:o1", tool_name="fs.write", turn_id="turn:t1")
    defaults.update(kwargs)
    return proj.ToolRow(**defaults)


def test_a_plan_mode_refusal_shows_why_on_the_row():
    row = _row(
        outcome="not_started",
        summary=("plan mode refused this call: nothing is written and no process is "
                 "started until the plan is approved (HG-PLAN-READONLY); no side effect "
                 "was started"),
    )
    detail = row.step_detail
    assert plan_mode.READONLY_STEP_TEXT in detail, detail
    assert "没执行" in detail, detail


def test_an_ordinary_refusal_does_not_borrow_the_plan_sentence():
    # 别的拒绝（比如没被提供、策略 deny）不许冒用计划模式那句：那会让用户去改一个与
    # 这次拒绝无关的设置。
    row = _row(outcome="not_started", summary="Deny by policy (HardGuardDeny)")
    assert plan_mode.READONLY_STEP_TEXT not in row.step_detail
    assert row.step_detail == "没执行"
