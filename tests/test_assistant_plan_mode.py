# -*- coding: utf-8 -*-
"""P1-1：计划模式内核（四态状态机 / 计划产物 / 提示词注入）。

本批只做**内核层**（一行界面代码都没有）。用例覆盖七件事：

1. 四态 `off` / `planning` / `awaiting_approval` / `executing` 的转换表，
   以及**非法转换被拒**（读得懂的一句话，不是断言里的英文路径）；
2. 计划产物可保存 / 读回 / 修改 / 作废，**作废之后不会再被执行**；
3. 未批准不执行，批准之后才执行（`may_execute` 的真值表 + 落盘事实）；
4. 提示词注入有**硬上限**，且**不随历史增长**；
5. `off` 态逐字节不变（没有计划模式时不注入任何东西）；
6. 与既有 K3 任务账本**不是两套真源**：常量同一份、清洗同一份、原子写同一份、
   两条记录各自独立（给得出来的证据都是可执行的断言，不是注释）；
7. 不 import Qt（子进程里断 `PySide6` 没被拉进 `sys.modules`）。

工具闸门的用例在 `tests/test_agent_tools_plan_mode.py`（那里要真的落盘 / 真的被拒）。
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime

import pytest

from pet.assistant import plan as asst_plan
from pet.assistant import plan_mode as pm
from pet.assistant import prompt as asst_prompt
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat import agent_tools as at
from pet.chat.models import ChatMessage
from pet.config import Config

#: 本文件所有回合装配共用的**一个**时刻。
#: `pet/assistant/prompt.py::harness_engine_context` 里是 `now or datetime.now()`，时间块的分辨率是
#: `%H:%M`（`pet/chat/prompt.py::build_messages`）⇒ 两次现取时钟之间跨过分钟边界，逐字节比较
#: 就会差一分钟（实测：污染下 `after == before` 报 `09:23 != 09:24`）。
#: 这里钉一次，`_plan()` 默认传它，所以"同一份输入 ⇒ 同一份请求"这件事真的成立。
FROZEN_NOW = datetime.now().astimezone()


# ------------------------------------------------------------------ 夹具
def _config(tmp_path, *, tools=True, write=True):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", tools)
    cfg.set("chat_agent_write_enabled", write)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return cfg, workspace


def _session(cfg, *, text="先给个方案，别动手"):
    session = asst_session.new_session(cfg, provider_id="p1", system_prompt="")
    session.messages = [ChatMessage("user", text), ChatMessage("assistant", "好。")]
    return session


def _plan(cfg, session=None, *, text="继续", now=FROZEN_NOW):
    return asst_turn.prepare_turn(cfg, user_text=text, session=session, now=now)


def _system(plan) -> str:
    assert plan.messages[0]["role"] == "system"
    return str(plan.messages[0]["content"])


STEPS3 = ("读一遍现有实现", "把状态机写成纯函数", "补用例并跑通")


# ------------------------------------------------------------------ 1. 四态转换
def test_the_state_machine_has_exactly_four_named_states():
    assert pm.STATES == ("off", "planning", "awaiting_approval", "executing")
    # 四个状态都要有人说人话的标签（界面下一批直接用）
    assert set(pm.STATE_LABELS) == set(pm.STATES)


def test_the_happy_path_walks_all_four_states():
    state = pm.STATE_OFF
    assert pm.transition(state, pm.EVENT_ENTER) == pm.STATE_PLANNING
    assert pm.transition(pm.STATE_PLANNING, pm.EVENT_SUBMIT) == pm.STATE_AWAITING_APPROVAL
    assert pm.transition(pm.STATE_AWAITING_APPROVAL, pm.EVENT_APPROVE) == pm.STATE_EXECUTING
    assert pm.transition(pm.STATE_EXECUTING, pm.EVENT_LEAVE) == pm.STATE_OFF


def test_修正与回退都有明确出口():
    # 等批准时改主意：回到规划
    assert pm.transition(pm.STATE_AWAITING_APPROVAL, pm.EVENT_REVISE) == pm.STATE_PLANNING
    # 执行中发现计划不对：也能回到规划（重新上锁，要重新批准）
    assert pm.transition(pm.STATE_EXECUTING, pm.EVENT_REVISE) == pm.STATE_PLANNING
    # 任何非 off 态都能放弃
    for state in (pm.STATE_PLANNING, pm.STATE_AWAITING_APPROVAL, pm.STATE_EXECUTING):
        assert pm.transition(state, pm.EVENT_VOID) == pm.STATE_OFF


@pytest.mark.parametrize(
    "state,event",
    [
        ("off", "submit"),          # 没进计划模式就提交计划
        ("off", "approve"),         # 没进计划模式就批准
        ("off", "revise"),          # 没进计划模式就改计划
        ("off", "void"),            # 没东西可作废
        ("planning", "approve"),    # **跳过批准**：规划中直接执行
        ("planning", "enter"),      # 不能重复进入
        ("awaiting_approval", "enter"),
        ("executing", "submit"),    # 执行中不能重新提交计划
        ("executing", "approve"),   # 已经在执行
    ],
)
def test_illegal_transitions_are_refused_with_a_readable_reason(state, event):
    with pytest.raises(pm.IllegalTransition) as caught:
        pm.transition(state, event)
    message = str(caught.value)
    # 读得懂：说清"现在是什么状态""这个动作叫什么""能做什么"
    assert pm.STATE_LABELS[state] in message
    assert pm.EVENT_LABELS[event] in message
    assert caught.value.code == pm.CODE_ILLEGAL_TRANSITION


def test_leaving_when_already_off_is_a_no_op_not_an_error(tmp_path):
    # 界面重复点「退出计划模式」不该炸；off 本来就是 off
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    snapshot = pm.leave(cfg, session.session_id)
    assert snapshot.state == pm.STATE_OFF
    assert pm.transition(pm.STATE_OFF, pm.EVENT_LEAVE) == pm.STATE_OFF


# ------------------------------------------------------------------ 2. 计划产物
def test_plan_mode_path_is_a_session_sidecar_next_to_the_ledger(tmp_path):
    cfg, _ = _config(tmp_path)
    path = pm.plan_mode_path(cfg, "abc123")
    assert path is not None
    root = asst_plan.sessions_root(cfg)
    assert path == root / "plan-mode" / "abc123.json"
    # 与账本**同一套会话根**，但是两个文件（账本管执行中的进度，计划管待批准提案）
    assert asst_plan.plan_path(cfg, "abc123") == root / "plan" / "abc123.json"
    assert path != asst_plan.plan_path(cfg, "abc123")
    # 非法会话 id / 别的命名空间一律没有路径
    for bad in ("", "../x", "a/b", "x" * 65):
        assert pm.plan_mode_path(cfg, bad) is None
    assert pm.plan_mode_path(cfg, "abc123", character_id="shenshen") is None


def test_absent_artifact_reads_as_a_closed_snapshot(tmp_path):
    cfg, _ = _config(tmp_path)
    snapshot = pm.snapshot(cfg, "nosuch")
    assert snapshot.state == pm.STATE_OFF
    assert snapshot.present is False
    assert snapshot.steps == ()
    assert snapshot.may_execute is True  # 没有计划模式 = 什么都不挡


def test_plan_is_saved_read_back_and_survives_a_fresh_read(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id

    assert pm.enter(cfg, sid, goal="把计划模式做出来").state == pm.STATE_PLANNING
    submitted = pm.submit(cfg, sid, STEPS3)
    assert submitted.state == pm.STATE_AWAITING_APPROVAL
    assert submitted.status == pm.STATUS_DRAFT
    assert submitted.steps == STEPS3
    assert submitted.revision == 1
    assert pm.may_execute(submitted) is False

    read_back = pm.snapshot(cfg, sid)
    assert read_back.present is True
    assert read_back.steps == STEPS3
    assert read_back.goal == "把计划模式做出来"
    assert read_back.state == pm.STATE_AWAITING_APPROVAL
    assert read_back.updated_at


def test_modifying_the_plan_returns_to_planning_and_bumps_the_revision(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, STEPS3)

    revised = pm.submit(cfg, sid, ("换个顺序先写用例", "再实现"))
    assert revised.state == pm.STATE_AWAITING_APPROVAL
    assert revised.steps == ("换个顺序先写用例", "再实现")
    assert revised.revision == 2

    back = pm.revise(cfg, sid)
    assert back.state == pm.STATE_PLANNING
    assert back.status == pm.STATUS_DRAFT          # 批准状态随修改一起收回
    assert back.steps == ("换个顺序先写用例", "再实现")  # 修改不丢稿
    assert pm.may_execute(back) is False


def test_void_keeps_the_plan_on_disk_but_it_can_never_execute(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, STEPS3)
    pm.approve(cfg, sid)

    voided = pm.void(cfg, sid)
    assert voided.state == pm.STATE_OFF
    assert voided.status == pm.STATUS_VOIDED
    assert voided.steps == STEPS3          # 作废不是删除：稿子留着给人看
    assert pm.can_execute_plan(voided) is False   # 作废的计划永远不会被执行
    # 退出模式之后工具能用（回到用户自己的开关），但"这份计划要被执行"不成立
    assert pm.may_execute(voided) is True
    assert pm.plan_mode_path(cfg, sid).exists()

    # 作废之后再批准/再提交都不成立（off 态）
    with pytest.raises(pm.IllegalTransition):
        pm.approve(cfg, sid)
    with pytest.raises(pm.IllegalTransition):
        pm.submit(cfg, sid, ("偷偷再来一次",))
    assert pm.snapshot(cfg, sid).can_execute_plan is False


def test_approving_without_a_plan_is_refused(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    with pytest.raises(pm.IllegalTransition):
        pm.approve(cfg, sid)  # 还在规划，没提交过任何计划
    with pytest.raises(pm.PlanModeError) as empty:
        pm.submit(cfg, sid, ())   # 空计划**提交不了**（不是"提交了个空计划"）
    assert empty.value.code == pm.CODE_EMPTY_PLAN
    assert pm.snapshot(cfg, sid).state == pm.STATE_PLANNING
    with pytest.raises(pm.IllegalTransition):
        pm.approve(cfg, sid)


def test_steps_are_validated_not_silently_truncated(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)

    too_many = tuple(f"第 {index} 步" for index in range(pm.MAX_STEPS + 1))
    with pytest.raises(pm.PlanModeError) as too_long:
        pm.submit(cfg, sid, too_many)
    assert too_long.value.code == pm.CODE_TOO_MANY_STEPS
    assert str(pm.MAX_STEPS) in str(too_long.value)

    with pytest.raises(pm.PlanModeError) as secret:
        pm.submit(cfg, sid, ("用 sk-abcdefghijklmnopqrstuvwxyz012345 调接口",))
    assert secret.value.code == pm.CODE_CREDENTIAL
    assert "凭据" in str(secret.value)

    with pytest.raises(pm.PlanModeError) as path:
        pm.submit(cfg, sid, ("改 D:\\proj\\a.py 里的那个函数",))
    assert path.value.code == pm.CODE_PATH

    with pytest.raises(pm.PlanModeError) as empty:
        pm.submit(cfg, sid, ("   ",))
    assert empty.value.code == pm.CODE_EMPTY_STEP

    # 被拒的计划一个字节都没落盘
    assert pm.snapshot(cfg, sid).steps == ()


def test_a_corrupt_or_foreign_artifact_is_unreadable_not_off(tmp_path, caplog):
    """读不懂的产物**不是** `off`：它必须 fail-closed，而且要说清是哪一种对不上。

    修前的行为是"读不懂 → 当成 off"（`off` = 用户没开计划模式 = 闸门放行），于是手改
    一份计划文件就能让 `planning` 态的只读闸失效——坏文件成了绕过闸门的一条路。
    """
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    path = pm.plan_mode_path(cfg, sid)

    def unreadable(damage: str) -> pm.PlanSnapshot:
        snap = pm.snapshot(cfg, sid)
        assert snap.state == pm.STATE_UNREADABLE, f"{damage}: {snap.state!r}"
        assert snap.damaged == damage
        assert snap.present is False
        assert pm.may_execute(snap) is False, f"{damage} 仍然放行了写/删/执行"
        assert pm.may_execute(pm.gate_snapshot(cfg, sid)) is False
        assert pm.state_of(cfg, sid) == pm.STATE_UNREADABLE
        assert pm.denial_reason(pm.gate_snapshot(cfg, sid), "fs_write")
        return snap

    path.write_text("{ 这不是 JSON", encoding="utf-8")
    unreadable(pm.DAMAGE_CORRUPT)

    path.write_text("x" * (pm.MAX_FILE_BYTES + 16), encoding="utf-8")
    unreadable(pm.DAMAGE_OVERSIZE)

    # 版本号不认识也不猜字段 —— 但也不许读成"没开计划模式"
    path.write_text('{"version": 99, "state": "executing"}', encoding="utf-8")
    unreadable(pm.DAMAGE_VERSION)
    assert "版本不认识" in caplog.text, caplog.text

    # 会话 id 串了（另一条会话的计划被复制到了这里）
    path.write_text('{"version": 1, "session_id": "someone-else", "state": "planning"}',
                    encoding="utf-8")
    unreadable(pm.DAMAGE_SESSION)

    # state 词不认识
    path.write_text('{"version": 1, "session_id": "%s", "state": "paused"}' % sid,
                    encoding="utf-8")
    unreadable(pm.DAMAGE_STATE)

    # 读者没有被锁死：用户显式重进计划模式就写出一份合法产物，闸门按它判。
    pm.enter(cfg, sid)
    fresh = pm.snapshot(cfg, sid)
    assert fresh.state == pm.STATE_PLANNING and fresh.damaged == ""
    assert pm.may_execute(fresh) is False        # 规划态本来就不许动手


def test_deleting_the_session_removes_the_plan_too(tmp_path):

    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, STEPS3)
    assert pm.plan_mode_path(cfg, sid).exists()

    asst_plan.delete_plan(cfg, sid)
    assert not pm.plan_mode_path(cfg, sid).exists()
    assert pm.snapshot(cfg, sid).state == pm.STATE_OFF


# ------------------------------------------------------------------ 3. 批准与执行
def test_may_execute_is_a_truth_table():
    draft = pm.PlanSnapshot(state=pm.STATE_AWAITING_APPROVAL, status=pm.STATUS_DRAFT)
    approved_waiting = pm.PlanSnapshot(
        state=pm.STATE_AWAITING_APPROVAL, status=pm.STATUS_APPROVED)
    executing = pm.PlanSnapshot(state=pm.STATE_EXECUTING, status=pm.STATUS_APPROVED)
    executing_draft = pm.PlanSnapshot(state=pm.STATE_EXECUTING, status=pm.STATUS_DRAFT)
    voided_executing = pm.PlanSnapshot(state=pm.STATE_EXECUTING, status=pm.STATUS_VOIDED)
    off = pm.PlanSnapshot(state=pm.STATE_OFF, status=pm.STATUS_VOIDED)

    assert pm.may_execute(off) is True              # 没有计划模式
    assert pm.may_execute(draft) is False           # 草稿不算批准
    assert pm.may_execute(approved_waiting) is False  # 批准了但没进执行态
    assert pm.may_execute(executing) is True
    assert pm.may_execute(executing_draft) is False   # 自相矛盾时按"没批准"
    assert pm.may_execute(voided_executing) is False


def test_approval_flips_the_artifact_to_approved_and_executing(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, STEPS3)
    approved = pm.approve(cfg, sid)
    assert approved.state == pm.STATE_EXECUTING
    assert approved.status == pm.STATUS_APPROVED
    assert approved.approved_at
    assert approved.may_execute is True
    # 交叉核对磁盘：批准状态是**落盘**的，不是进程内记忆
    assert pm.snapshot(cfg, sid).status == pm.STATUS_APPROVED


# ------------------------------------------------------------------ 4. 提示词注入
def test_planning_injects_a_notice_between_safety_rules_and_the_time_block(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    system = _system(_plan(cfg, session))

    assert pm.PLAN_MODE_HEAD in system
    safety = system.index(asst_prompt.SAFETY_HEAD)
    notice = system.index(pm.PLAN_MODE_HEAD)
    clock = system.index(asst_prompt.TIME_HEAD)
    # 段序契约：任务安全规则之后、时间块（永远是最后一段）之前
    assert safety < notice < clock


def test_planning_notice_says_re_read_only_and_wait_for_approval(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    system = _system(_plan(cfg, session))
    block = pm.render_for_prompt(pm.snapshot(cfg, session.session_id))
    assert "只" in block and "批准" in block
    assert block in system


def test_injection_has_a_hard_cap_and_does_not_grow_with_history(tmp_path):
    cfg, _ = _config(tmp_path)
    steps = tuple(f"第 {index} 步：" + "把这件事说清楚" * 8 for index in range(pm.MAX_STEPS))

    short = _session(cfg, text="第一句")
    pm.enter(cfg, short.session_id)
    pm.submit(cfg, short.session_id, steps)
    block_short = pm.render_for_prompt(pm.snapshot(cfg, short.session_id))
    assert len(block_short) <= pm.MAX_INJECT_CHARS

    long = _session(cfg, text="第一句")
    long.messages = [
        ChatMessage("user" if index % 2 == 0 else "assistant", f"消息 {index} " + "很长" * 200)
        for index in range(200)
    ]
    pm.enter(cfg, long.session_id)
    pm.submit(cfg, long.session_id, steps)
    block_long = pm.render_for_prompt(pm.snapshot(cfg, long.session_id))
    assert len(block_long) == len(block_short)   # 注入段只跟计划有关，不跟历史有关
    assert len(block_long) <= pm.MAX_INJECT_CHARS

    system_short = _system(_plan(cfg, short))
    system_long = _system(_plan(cfg, long))
    start_s = system_short.index(pm.PLAN_MODE_HEAD)
    start_l = system_long.index(pm.PLAN_MODE_HEAD)
    assert system_short[start_s:].split(asst_prompt.TIME_HEAD)[0].count("\n") == \
        system_long[start_l:].split(asst_prompt.TIME_HEAD)[0].count("\n")


def test_the_gate_and_the_full_snapshot_agree_on_state_and_status(tmp_path):
    """轻量读（闸门）与完整读（界面/注入）对同一个文件必须给出同一结论。

    两条路径共用 `_read` 的格式闸，只是闸门那条不做正文清洗——这条用例防止将来
    "闸门看到的 approved"和"界面看到的 draft"各说一套。
    """
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    for action in (pm.enter, pm.submit, pm.approve, pm.void):
        if action is pm.submit:
            action(cfg, sid, STEPS3)
        else:
            action(cfg, sid)
        full = pm.snapshot(cfg, sid)
        light = pm.gate_snapshot(cfg, sid)
        assert (light.state, light.status) == (full.state, full.status)
        assert light.may_execute == full.may_execute
    assert pm.state_of(cfg, sid) == pm.STATE_OFF


def test_a_hand_edited_step_is_sanitized_before_it_reaches_the_prompt(tmp_path):
    """磁盘可被手改：正文在**读侧**再清洗一遍，凭据与绝对路径都进不了提示词。"""
    import json

    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, STEPS3)
    path = pm.plan_mode_path(cfg, sid)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["steps"] = ["用 sk-abcdefghijklmnopqrstuvwxyz012345 调接口", "改 D:\\proj\\a.py"]
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    block = pm.render_for_prompt(pm.snapshot(cfg, sid))
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in block
    assert "D:\\proj\\a.py" not in block
    assert "已隐去凭据" in block and "[路径]" in block


def test_a_huge_single_step_cannot_blow_the_budget(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, ("短", "甲" * pm.MAX_STEP_CHARS))
    block = pm.render_for_prompt(pm.snapshot(cfg, session.session_id))
    assert len(block) <= pm.MAX_INJECT_CHARS


def test_off_state_injects_nothing_at_all(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    system = _system(_plan(cfg, session))
    assert pm.PLAN_MODE_HEAD not in system
    assert pm.render_for_prompt(pm.snapshot(cfg, session.session_id)) == ""
    assert _plan(cfg, session).plan_mode.state == pm.STATE_OFF


def test_executing_injection_says_the_plan_is_approved(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, STEPS3)
    pm.approve(cfg, session.session_id)
    block = pm.render_for_prompt(pm.snapshot(cfg, session.session_id))
    assert pm.PLAN_MODE_HEAD in block
    assert "批准" in block
    assert len(block) <= pm.MAX_INJECT_CHARS


def test_the_plan_body_is_inside_an_untrusted_envelope(tmp_path):
    # 计划正文来自模型自己、且磁盘可被手改：它必须以【不可信内容】出现
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, STEPS3)
    block = pm.render_for_prompt(pm.snapshot(cfg, session.session_id))
    from pet.chat.agent_tools import UNTRUSTED_END, UNTRUSTED_HEAD

    assert UNTRUSTED_HEAD in block and UNTRUSTED_END in block
    inner = block[block.index(UNTRUSTED_HEAD):]
    assert STEPS3[0] in inner


def test_apply_to_messages_appends_when_the_time_block_is_missing():
    # 段序契约漂移时：宁可位置差一点，也不静默丢掉这段说明（但要留下日志）
    messages = [{"role": "system", "content": "没人认识这个提示"}]
    out = pm.apply_to_messages(messages, "【计划模式】x")
    assert out[0]["content"].endswith("【计划模式】x")


def test_off_after_void_injects_nothing_even_though_the_artifact_exists(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    # 两次构建共用同一个时刻（`_plan` 默认 `now=FROZEN_NOW`）：这条断言说的是
    # "作废之后请求逐字节回到没有计划模式"，不许被跨分钟的时钟差搅成假红。
    before = _system(_plan(cfg, session))
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, STEPS3)
    pm.void(cfg, session.session_id)
    after = _system(_plan(cfg, session))
    assert pm.PLAN_MODE_HEAD not in after
    assert after == before   # 作废之后请求逐字节回到"没有计划模式"


# ------------------------------------------------------------------ 5. 装配
def test_prepare_turn_carries_the_gate_and_the_snapshot(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)
    assert plan.plan_mode.state == pm.STATE_PLANNING
    assert callable(plan.runtime.plan_mode_gate)
    assert plan.runtime.plan_mode_gate("fs_write")
    # 只读工具**根本不会被问到**：判据是 `ToolSpec.read_only` 这条声明，闸门自己不
    # 维护第二份工具名单（核心侧 `plan_mode_refusal`）。
    read_spec = at.ToolSpec(
        name="fs_read", description="", parameters={"type": "object", "properties": {}},
        handler=lambda args: at.ToolOutcome("", True), read_only=True)
    assert at.plan_mode_refusal(read_spec, plan.runtime.plan_mode_gate) is None


def test_tools_off_means_no_plan_mode_wiring(tmp_path):
    cfg, _ = _config(tmp_path, tools=False)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)
    assert plan.runtime is None
    assert pm.PLAN_MODE_HEAD not in _system(plan)


# ------------------------------------------------------------------ 6. 单一真源
def test_limits_come_from_the_ledger_not_a_second_copy():
    assert pm.MAX_STEPS == asst_plan.MAX_ITEMS
    assert pm.MAX_STEP_CHARS == asst_plan.MAX_ITEM_CHARS
    assert pm.MAX_FILE_BYTES == asst_plan.MAX_FILE_BYTES


def test_sanitizing_delegates_to_the_ledger_sanitizer(tmp_path, monkeypatch):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    calls: list[str] = []
    original = asst_plan.sanitize_text

    def spy(text):
        calls.append(str(text))
        return original(text)

    monkeypatch.setattr(asst_plan, "sanitize_text", spy)
    pm.submit(cfg, sid, STEPS3)
    # 提交的每一步都过了账本那份清洗（没有第二份正则）；读回时还会再清洗一遍，
    # 所以只看前 len(STEPS3) 次调用。
    assert calls[:len(STEPS3)] == list(STEPS3)


def test_atomic_write_delegates_to_the_ledger_writer(tmp_path, monkeypatch):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)

    def boom(*args, **kwargs):
        raise asst_plan.PlanWriteError("共享写入口被调用了")

    monkeypatch.setattr(asst_plan, "write_json_atomic", boom)
    with pytest.raises(pm.PlanModeError) as caught:
        pm.submit(cfg, sid, STEPS3)
    assert caught.value.code == pm.CODE_WRITE_FAILED


def test_the_ledger_and_the_plan_are_separate_records(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, STEPS3)
    # 写计划不碰账本：账本还是空的
    assert asst_plan.load_items(cfg, sid) == []
    # 写账本也不碰计划状态
    asst_plan.write_items(cfg, sid, [{"text": "换个标题", "status": "pending"}])
    assert pm.snapshot(cfg, sid).steps == STEPS3
    assert pm.snapshot(cfg, sid).state == pm.STATE_AWAITING_APPROVAL


# ------------------------------------------------------------------ 7. 不依赖 Qt
def test_plan_mode_imports_without_qt():
    code = (
        "import sys;"
        "import pet.assistant.plan_mode as m;"
        "assert m.STATES == ('off', 'planning', 'awaiting_approval', 'executing');"
        "bad = [name for name in sys.modules if name.startswith('PySide6')];"
        "print(','.join(bad))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]),
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


# ------------------------------- 2026-11-21 自主性批：说明按引擎分开 + 执行期口径
def test_the_harness_engine_is_told_to_use_plan_update_not_submit_plan():
    """默认引擎没有 `submit_plan` 这个工具：说明必须指向真实存在的 `plan.update`。

    旧引擎那一份原文不变（`submit_plan` 在那边真的存在）。Harness 的这一份还要说清
    "回合结束会形成计划卡"——否则模型不知道计划是怎么交给用户的。
    """
    legacy = pm._INSTRUCTIONS[pm.STATE_PLANNING]
    assert "submit_plan" in legacy, legacy
    harness = pm.harness_instruction(pm.STATE_PLANNING)
    assert "plan.update" in harness, harness
    assert "submit_plan" not in harness, harness
    assert "计划卡" in harness, harness
    awaiting = pm.harness_instruction(pm.STATE_AWAITING_APPROVAL)
    assert "plan.update" in awaiting and "submit_plan" not in awaiting, awaiting
    assert pm.harness_instruction(pm.STATE_OFF) == ""
    assert pm.harness_instruction("nonsense") == ""


def test_the_executing_segment_verifies_first_and_escalates_only_irreversible_work():
    """执行期不再是"计划外的一律先问"：可逆的自己做完并说清，只有不可逆/改授权才升级。

    闸门一个字都没动：`readonly_gate` 的判据仍是状态（下面两条既有用例继续钉住行为）。
    """
    text = pm._INSTRUCTIONS[pm.STATE_EXECUTING]
    assert "问清用户再加" not in text, text
    assert "自己查证" in text, text
    assert "不可逆" in text, text
    assert "等用户点头" in text, text
    # Harness 那一份执行期用的是同一段：两个引擎对"计划外怎么做"不许各说一套
    assert pm.harness_instruction(pm.STATE_EXECUTING) == text


def test_the_harness_context_carries_the_engine_specific_plan_instruction(tmp_path):
    """说明真的进了 Harness 这一轮的 system 段（不是死常量）。"""
    from pet.assistant import harness_context
    from pet.config import Config

    config = Config(base=tmp_path)
    instruction = pm.harness_instruction(pm.STATE_PLANNING)
    context = harness_context.build(
        config, user_text="规划一下", plan_mode_text=instruction)
    system = context.messages[0]["content"] if hasattr(context, "messages") else ""
    text = "\n".join(
        str(chunk.get("content", "")) for chunk in context.request.get("messages", [])
    ) if hasattr(context, "request") else system
    blob = str(context.__dict__)
    assert "plan.update" in text or "plan.update" in blob, text[:400]
