# -*- coding: utf-8 -*-
"""K9A3：任务账本"按条件重锚"（不再机械每步注入）。

本文件钉住两件事，缺一即视为没接线：

1. **判定纯函数**（`plan.anchor_decision`）：入参只有上次记录/当前指纹/回合序号/
   是否 steered / 是否 recovered，理由优先级固定为
   `recovered > steered > first > changed > stale > 不注入`；
2. **装配口**（`turn.prepare_turn`）：真的跑出来的"第 N 回合注入了/没注入"，
   不是只测纯函数——反例矩阵 1/3/4/5/7/9 全部走真实 `prepare_turn`。

判据一律是**出站 system 段里有没有 `plan.PLAN_HEAD`**（模型真正看到的东西），
不读内部标志位。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

import pytest

from pet.assistant import plan as asst_plan
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat import compaction
from pet.config import Config

#: 账本里放哨兵，便于检查"理由事实里不含账本正文"。
LEDGER_TEXT = "修 add() 的减号"
LEDGER_TEXT_2 = "跑一遍 pytest"


# ------------------------------------------------------------------ 夹具/工具
def _config(tmp_path) -> Config:
    cfg = Config(base=tmp_path)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    return cfg


def _session(cfg, character_id: str = ""):
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="")
    if character_id:
        session.character_id = character_id
    return session


def _write_ledger(cfg, session_id, texts, status="pending"):
    asst_plan.write_items(
        cfg, session_id, [{"text": text, "status": status} for text in texts])


def _system(turn_plan) -> str:
    assert turn_plan.messages[0]["role"] == "system"
    return turn_plan.messages[0]["content"]


def _injected(turn_plan) -> bool:
    return asst_plan.PLAN_HEAD in _system(turn_plan)


def _turn(cfg, session, *, user_text="继续", **kwargs):
    return asst_turn.prepare_turn(cfg, user_text=user_text, session=session, **kwargs)


def _plan_chars(turn_plan) -> int:
    """本回合 system 段里账本块的字符数（没有注入 = 0）。"""
    system = _system(turn_plan)
    start = system.find(asst_plan.PLAN_HEAD)
    if start < 0:
        return 0
    return len(system) - start


def _reset_anchor_state():
    """测试隔离：清掉进程内重锚记录（与 compaction 测试直接清 `_states` 同款）。

    表还没实现时（本片之前）什么都不做——反例矩阵要跑出**行为**上的 FAILED，
    而不是一堆 AttributeError。
    """
    lock = getattr(asst_plan, "_ANCHOR_LOCK", None)
    if lock is None:
        return
    with lock:
        asst_plan._ANCHOR_RECORDS.clear()
        asst_plan._STEERING_WATCH.clear()


@pytest.fixture(autouse=True)
def _clean_state():
    _reset_anchor_state()
    yield
    _reset_anchor_state()


# ================================================================== 1. 纯函数
def test_anchor_decision_priority_is_fixed():
    """优先级：recovered > steered > first > changed > stale > 不注入（合同 A2.2）。"""
    previous = asst_plan.AnchorRecord(fingerprint="fp-a", inject_seq=1, turn_seq=1)
    # recovered 赢过一切（即使指纹没变、也没到 stale）
    assert asst_plan.anchor_decision(
        previous, "fp-a", 2, steered=True, recovered=True
    ) == asst_plan.AnchorDecision(True, asst_plan.REASON_RECOVERED)
    # steered 赢过 first/changed/stale
    assert asst_plan.anchor_decision(
        previous, "fp-b", 2, steered=True
    ) == asst_plan.AnchorDecision(True, asst_plan.REASON_STEERED)
    # 没有记录 → first（即使指纹"变了"也谈不上变）
    assert asst_plan.anchor_decision(
        None, "fp-a", 1
    ) == asst_plan.AnchorDecision(True, asst_plan.REASON_FIRST)
    # 指纹变了 → changed（优先于 stale）
    assert asst_plan.anchor_decision(
        previous, "fp-b", 99
    ) == asst_plan.AnchorDecision(True, asst_plan.REASON_CHANGED)
    # 都没变、没到上限 → 不注入
    assert asst_plan.anchor_decision(
        previous, "fp-a", 2
    ) == asst_plan.AnchorDecision(False, "")
    # 到上限 → stale
    assert asst_plan.anchor_decision(
        previous, "fp-a", 1 + asst_plan.ANCHOR_STALE_TURNS
    ) == asst_plan.AnchorDecision(True, asst_plan.REASON_STALE)


def test_anchor_decision_is_pure_and_time_free():
    """纯函数：同样的入参永远同样的结果，不读全局状态/磁盘/时间。"""
    previous = asst_plan.AnchorRecord(fingerprint="fp-a", inject_seq=3, turn_seq=5)
    first = asst_plan.anchor_decision(previous, "fp-a", 6)
    for _ in range(5):
        assert asst_plan.anchor_decision(previous, "fp-a", 6) == first
    # 不传记录、不传 steered/recovered 时也能调用（默认值让旧调用点逐调用不变）
    assert asst_plan.anchor_decision(None, "fp", 1).inject is True


def test_stale_boundary_is_exactly_the_constant():
    """stale 的边界就是 `ANCHOR_STALE_TURNS`：差一回合都不许触发。"""
    previous = asst_plan.AnchorRecord(fingerprint="fp", inject_seq=1, turn_seq=1)
    edge = 1 + asst_plan.ANCHOR_STALE_TURNS
    assert asst_plan.anchor_decision(previous, "fp", edge - 1).inject is False
    assert asst_plan.anchor_decision(previous, "fp", edge).reason == asst_plan.REASON_STALE


def test_empty_ledger_never_injects_even_when_recovered():
    """空账本**一律**不注入（A2.3）：连恢复/插话理由都不成立，也不写记录。"""
    for kwargs in ({}, {"steered": True}, {"recovered": True}):
        decision = asst_plan.anchor_decision(None, "", 1, **kwargs)
        assert decision.inject is False and decision.reason == "", kwargs
        decision = asst_plan.anchor_decision(
            asst_plan.AnchorRecord(fingerprint="fp", inject_seq=1, turn_seq=9),
            "", 10, **kwargs)
        assert decision.inject is False and decision.reason == "", kwargs


def test_fingerprint_ignores_dict_key_order_and_done_items():
    """内容指纹：键序无关、与完成项无关、未完成项变化就变。"""
    a = [{"text": "甲", "status": "pending"}, {"text": "乙", "status": "done"}]
    b = [{"status": "pending", "text": "甲"}, {"status": "done", "text": "乙"}]
    assert asst_plan.fingerprint_items(a) == asst_plan.fingerprint_items(b)
    assert asst_plan.fingerprint_items(a) != asst_plan.fingerprint_items(
        [{"text": "甲", "status": "in_progress"}, {"text": "乙", "status": "done"}])
    # 只有完成项时等同于空账本（注入块本身也是空串）
    assert asst_plan.fingerprint_items(
        [{"text": "乙", "status": "done"}]) == ""
    assert asst_plan.fingerprint_items([]) == ""
    assert asst_plan.fingerprint_items(None) == ""


def test_fingerprint_is_a_stable_hash_not_the_ledger_body():
    """指纹是哈希，不是正文（审计事实里不许出现账本正文）。"""
    digest = asst_plan.fingerprint_items([{"text": LEDGER_TEXT, "status": "pending"}])
    assert digest and LEDGER_TEXT not in digest
    assert digest == asst_plan.fingerprint_items(
        [{"text": LEDGER_TEXT, "status": "pending"}])  # 跨调用稳定


# ======================================================= 2. 装配口：反例矩阵
def test_mechanical_injection_is_gone(tmp_path):
    """矩阵 1：账本 3 项、连续 10 个真实回合、账本不变 → 只有 first + stale。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT, LEDGER_TEXT_2, "写测试"])

    injected, reasons = [], []
    for index in range(10):
        turn_plan = _turn(cfg, session, user_text=f"第 {index + 1} 回合")
        injected.append(_injected(turn_plan))
        reasons.append(asst_plan.anchor_state(session.session_id).last_reason)

    stale_count = reasons.count(asst_plan.REASON_STALE)
    assert injected[0] is True and reasons[0] == asst_plan.REASON_FIRST
    assert sum(injected) == 1 + stale_count, (injected, reasons)
    assert sum(injected) <= 3, (injected, reasons)
    assert stale_count >= 1
    # 今天会是 10 次：这里必须显著更少
    assert sum(injected) < 10


def test_token_really_drops_on_the_same_scenario(tmp_path):
    """矩阵 2：同一场景账本块总字符数必须显著下降（给出真实前后数字）。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT, LEDGER_TEXT_2, "写测试"])

    per_turn = []
    for index in range(10):
        turn_plan = _turn(cfg, session, user_text=f"第 {index + 1} 回合")
        per_turn.append(_plan_chars(turn_plan))

    after = sum(per_turn)
    # 改动前：每一回合都注入同一块 → 总量 = 10 × 单块
    block = max(per_turn)
    before = block * 10
    assert block > 0 and after > 0
    print(f"\n[9A3 A/B] before={before} after={after} "
          f"drop={(before - after) / before:.1%}")
    assert after * 2 <= before, f"before={before} after={after}"
    assert after == block * sum(1 for value in per_turn if value)


def test_changed_ledger_reanchors_on_the_next_turn(tmp_path):
    """矩阵 3：第 3 回合改一条状态 → 第 4 回合必须注入，理由 changed。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT, LEDGER_TEXT_2])

    assert _injected(_turn(cfg, session, user_text="1"))
    assert not _injected(_turn(cfg, session, user_text="2"))
    assert not _injected(_turn(cfg, session, user_text="3"))
    # 第 3 回合之后，模型把一条改成 done（真实 todo_write 的落盘形状）
    asst_plan.write_items(cfg, session.session_id, [
        {"text": LEDGER_TEXT, "status": "done"},
        {"text": LEDGER_TEXT_2, "status": "in_progress"},
    ])
    fourth = _turn(cfg, session, user_text="4")
    assert _injected(fourth) is True
    assert asst_plan.anchor_state(session.session_id).last_reason == asst_plan.REASON_CHANGED
    # 带的是**新内容**（不是缓存下来的旧块）
    assert LEDGER_TEXT_2 in _system(fourth)


def test_recovery_text_forces_an_anchor(tmp_path):
    """矩阵 4：recovery_text 非空 → 必须注入，理由 recovered（指纹没变也一样）。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT])

    assert _injected(_turn(cfg, session, user_text="1"))
    assert not _injected(_turn(cfg, session, user_text="2"))
    recovered = _turn(cfg, session, user_text="继续", recovery_text="【上一回合未完成】工具结果未知")
    assert _injected(recovered) is True
    assert asst_plan.anchor_state(session.session_id).last_reason == asst_plan.REASON_RECOVERED


def test_real_steering_drain_forces_an_anchor(tmp_path):
    """矩阵 5：上一回合 steering 真的 drain 出 ≥1 条 → 下一回合必须注入 steered。

    只认 `SteeringQueue.injected()`（= 真实 commit 成功的那批）；只 `offer` 不算。
    """
    _reset_anchor_state()
    cfg = _config(tmp_path)

    # (a) 只入队、没有 drain：下一回合**不许**认这条理由
    queued = _session(cfg)
    _write_ledger(cfg, queued.session_id, [LEDGER_TEXT])
    first = _turn(cfg, queued, user_text="1")
    assert _injected(first) is True
    assert first.steering is not None
    assert first.steering.offer(
        display_text="顺便看下日志", request_text="顺便看下日志").accepted
    assert not _injected(_turn(cfg, queued, user_text="2"))
    assert asst_plan.anchor_state(queued.session_id).last_reason == ""

    # (b) 真实的 drain + commit（provider 在请求发出前的安全边界做的事）
    drained = _session(cfg)
    _write_ledger(cfg, drained.session_id, [LEDGER_TEXT])
    first = _turn(cfg, drained, user_text="1")
    assert _injected(first) is True
    queue = first.steering
    assert queue.offer(display_text="顺便看下日志", request_text="顺便看下日志").accepted
    claim_id, items = queue.claim()
    assert items and queue.commit(claim_id) is True
    assert len(queue.injected()) == 1

    second = _turn(cfg, drained, user_text="2")
    assert _injected(second) is True
    assert asst_plan.anchor_state(drained.session_id).last_reason == asst_plan.REASON_STEERED


def test_stale_backstop_still_reanchors(tmp_path):
    """矩阵 6：账本不变连跑 ANCHOR_STALE_TURNS + 2 个回合 → 一定出现一次 stale。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT])

    reasons = []
    for index in range(asst_plan.ANCHOR_STALE_TURNS + 2):
        _turn(cfg, session, user_text=f"第 {index + 1} 回合")
        reasons.append(asst_plan.anchor_state(session.session_id).last_reason)
    assert asst_plan.REASON_STALE in reasons, reasons


def test_empty_ledger_injects_nothing_and_keeps_the_record(tmp_path):
    """矩阵 7：账本清空后连跑 5 个回合 → 零注入，且记录**保持不变**。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT, LEDGER_TEXT_2])
    assert _injected(_turn(cfg, session, user_text="1"))
    before = asst_plan.anchor_state(session.session_id)
    assert before.present is True

    _write_ledger(cfg, session.session_id, [])
    for index in range(5):
        turn_plan = _turn(cfg, session, user_text=f"空 {index}")
        assert _injected(turn_plan) is False
        assert asst_plan.anchor_state(session.session_id) == before, index
    # 清空账本期间不许新建记录（从来没有账本的会话更不许有）
    naked = _session(cfg)
    for index in range(3):
        assert _injected(_turn(cfg, naked, user_text=f"无 {index}")) is False
    assert asst_plan.anchor_state(naked.session_id).present is False


def test_state_table_is_bounded_and_delete_only_clears_its_own(tmp_path):
    """矩阵 8：写 600 个会话 → 表 ≤512；删除 A 会话只清 A。"""
    _reset_anchor_state()
    assert asst_plan.MAX_TRACKED_ANCHORS == compaction._MAX_TRACKED_STATES
    one = [{"text": LEDGER_TEXT, "status": "pending"}]
    for index in range(600):
        asst_plan.anchor_for_turn(f"anchor-{index}", one)
    with asst_plan._ANCHOR_LOCK:
        assert len(asst_plan._ANCHOR_RECORDS) <= asst_plan.MAX_TRACKED_ANCHORS
    # 淘汰的是最早写入的那条，最新那条还在
    assert asst_plan.anchor_state("anchor-0").present is False
    assert asst_plan.anchor_state("anchor-599").present is True

    cfg = _config(tmp_path)
    keep = _session(cfg)
    drop = _session(cfg)
    _write_ledger(cfg, keep.session_id, [LEDGER_TEXT])
    _write_ledger(cfg, drop.session_id, [LEDGER_TEXT])
    assert _injected(_turn(cfg, keep))
    assert _injected(_turn(cfg, drop))
    assert asst_plan.delete_plan(cfg, drop.session_id) is True
    assert asst_plan.anchor_state(drop.session_id).present is False
    assert asst_plan.anchor_state(keep.session_id).present is True


def test_not_injecting_is_byte_identical_to_having_no_ledger(tmp_path):
    """A2.4：不注入的回合与"根本没有账本"的输出**逐字节相同**（`plan_text=None`）。"""
    from pet.assistant import prompt as asst_prompt

    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT])
    fixed_now = datetime(2026, 10, 26, 9, 0)
    assert _injected(_turn(cfg, session, user_text="1", now=fixed_now))

    with_ledger = _turn(cfg, session, user_text="2", now=fixed_now)
    assert asst_plan.PLAN_HEAD not in _system(with_ledger)

    path = asst_plan.plan_path(cfg, session.session_id)
    hidden = path.with_suffix(".hidden")
    path.rename(hidden)
    try:
        without_ledger = _turn(cfg, session, user_text="2", now=fixed_now)
    finally:
        hidden.rename(path)
    assert json.dumps(without_ledger.messages, ensure_ascii=False, sort_keys=True) == (
        json.dumps(with_ledger.messages, ensure_ascii=False, sort_keys=True))
    # 时间块仍是最后一段（账本不改变这个契约）
    assert _system(without_ledger).split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


def test_roleplay_session_leaves_no_footprint(tmp_path):
    """矩阵 9：角色扮演会话 10 个回合 → 零注入、零状态记录。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg, character_id="shenshen")
    # 同一条会话 id 在**助手**命名空间里放一份账本：角色会话一个字节都不许读到它
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT, LEDGER_TEXT_2])

    for index in range(10):
        turn_plan = _turn(cfg, session, user_text=f"角色 {index}")
        assert asst_plan.PLAN_HEAD not in _system(turn_plan)
        assert turn_plan.plan_path is None
        assert asst_plan.anchor_state(session.session_id).present is False
    with asst_plan._ANCHOR_LOCK:
        assert session.session_id not in asst_plan._STEERING_WATCH


def test_tools_off_leaves_no_footprint(tmp_path):
    """A5.1：工具关闭 → 零注入、零状态记录（连插话监视都不建）。"""
    _reset_anchor_state()
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT])
    cfg.set("chat_agent_tools", False)
    for index in range(5):
        turn_plan = _turn(cfg, session, user_text=f"关 {index}")
        assert asst_plan.PLAN_HEAD not in _system(turn_plan)
    assert asst_plan.anchor_state(session.session_id).present is False
    with asst_plan._ANCHOR_LOCK:
        assert session.session_id not in asst_plan._STEERING_WATCH


def test_audit_fact_carries_the_reason_code_and_no_ledger_body(tmp_path, caplog):
    """矩阵 10：理由码是真实事实，且审计事实里不含账本正文。

    合同原本要求写进 turn journal；`turn_journal.py` 本批**不许改**，而它的事件闭集
    （`EVENT_KINDS` + `_valid_event`）不接受新事件、写入侧还会把未知事件过滤掉，
    所以这一批的审计事实落在两处仍然可核的地方：进程内快照
    `plan.anchor_state()` 的 `last_reason`，以及每个回合一条结构化日志
    （会话/是否注入/理由码/两个输入信号）。报告的「没做」一节写明了要接进 journal
    所需的 10 行改动。
    """
    _reset_anchor_state()
    caplog.set_level(logging.INFO, logger=asst_turn.log.name)
    caplog.set_level(logging.INFO, logger=asst_plan.log.name)
    cfg = _config(tmp_path)
    session = _session(cfg)
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT])

    seen = []

    def one_turn(text, **kwargs):
        _turn(cfg, session, user_text=text, **kwargs)
        state = asst_plan.anchor_state(session.session_id)
        seen.append(state.last_reason)

    one_turn("1")                                    # first
    one_turn("2")                                    # 不注入
    _write_ledger(cfg, session.session_id, [LEDGER_TEXT, LEDGER_TEXT_2])
    one_turn("3")                                    # changed
    one_turn("4", recovery_text="【上一回合未完成】结果未知")  # recovered

    reasons = [asst_plan.REASON_FIRST, "", asst_plan.REASON_CHANGED,
               asst_plan.REASON_RECOVERED]
    assert seen == reasons, seen
    # steered / stale 也在同一处出现（另两条用例已单独钉住判定，这里只要真实出现过）
    assert {asst_plan.REASON_FIRST, asst_plan.REASON_CHANGED,
            asst_plan.REASON_RECOVERED}.issubset(set(seen))

    messages = [record.getMessage() for record in caplog.records]
    anchor_lines = [text for text in messages if "任务账本重锚" in text]
    assert len(anchor_lines) == 4, anchor_lines
    joined = "\n".join(messages)
    for reason in (asst_plan.REASON_FIRST, asst_plan.REASON_CHANGED,
                   asst_plan.REASON_RECOVERED):
        assert reason in joined, reason
    # 只记事实：账本正文一个字节都不许出现在审计事实里
    assert LEDGER_TEXT not in joined
    assert LEDGER_TEXT_2 not in joined
    assert LEDGER_TEXT not in repr(asst_plan.anchor_state(session.session_id))
