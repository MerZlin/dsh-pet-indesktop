# -*- coding: utf-8 -*-
"""P1-1：计划模式对**执行侧工具**的闸门（在 `ToolRegistry` 那一层）。

要证明的四件事：

1. `planning` / `awaiting_approval` 态下写盘工具**真的没落盘**，而且拒绝理由是
   **一句读得懂的话 + 稳定原因码**，不是弹窗、不是异常、不是"未知工具"；
2. 只读工具在计划模式下**照常可用**（计划模式是只调研，不是什么都干不了）；
3. **未批准不执行、批准之后才执行**（同一条路径两次调用，只有中间那一次 approve
   改变结果）；
4. 闸门自己出错时**向可用侧倒**（fail-open）：计划模式是引导，不是安全边界——
   这条是**意图**，所以写成用例钉住，免得以后被"顺手加固"成拦死用户的硬闸。

另外两条纪律性用例：审计行记下 `plan_mode_readonly` 原因码；计划模式自己的
`submit_plan` 工具**不受**这道闸影响（否则就再也提交不了计划）。
"""

from __future__ import annotations

import pytest

from pet.assistant import plan as asst_plan
from pet.assistant import plan_mode as pm
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat import agent_tools as at
from pet.chat.models import ChatMessage
from pet.config import Config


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


def _session(cfg):
    session = asst_session.new_session(cfg, provider_id="p1", system_prompt="")
    session.messages = [ChatMessage("user", "先别动手"), ChatMessage("assistant", "好。")]
    return session


def _plan(cfg, session):
    return asst_turn.prepare_turn(cfg, user_text="继续", session=session)


def _run(plan, name, args):
    return at.agent_registry(plan.runtime).run(name, args)


def _write(plan, path="notes.txt", content="写进去了"):
    return _run(plan, "fs_write", {"path": path, "content": content})


# ------------------------------------------------------------------ 1. 写被拦住
def test_write_is_blocked_while_planning_and_says_why(tmp_path):
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id, goal="先出方案")
    plan = _plan(cfg, session)

    outcome = _write(plan)

    assert outcome.ok is False
    assert outcome.code == pm.CODE_READONLY
    # 一句话、读得懂、指出下一步；不是英文码、不是异常、不是弹窗
    assert isinstance(outcome, at.ToolOutcome)
    assert "计划模式" in outcome.text
    assert "没有执行" in outcome.text
    assert "批准" in outcome.text
    assert "fs_write" in outcome.text
    # 真的没落盘
    assert not (workspace / "notes.txt").exists()


def test_write_is_blocked_while_waiting_for_approval(tmp_path):
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, ("改一下标题",))
    plan = _plan(cfg, session)

    outcome = _write(plan)
    assert outcome.ok is False
    assert outcome.code == pm.CODE_READONLY
    assert "批准" in outcome.text
    assert not (workspace / "notes.txt").exists()


def test_approval_is_what_unlocks_the_write(tmp_path):
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, ("改一下标题",))

    before = _plan(cfg, session)
    assert _write(before).ok is False
    assert not (workspace / "notes.txt").exists()

    pm.approve(cfg, session.session_id)
    after = _plan(cfg, session)          # 批准之后的新回合
    outcome = _write(after)
    assert outcome.ok is True, outcome.text
    assert (workspace / "notes.txt").exists()


def test_void_returns_to_the_old_behaviour_and_keeps_the_verdict(tmp_path):
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    pm.submit(cfg, session.session_id, ("改一下标题",))
    pm.approve(cfg, session.session_id)
    pm.void(cfg, session.session_id)

    plan = _plan(cfg, session)
    # 作废 = 退出计划模式：闸门不在了，写能力回到用户原本的开关（这里开着）
    assert plan.runtime.plan_mode_gate is None
    assert _write(plan).ok is True
    # 但"这份计划作废了"这个结论不会因为退出模式而消失
    assert pm.snapshot(cfg, session.session_id).status == pm.STATUS_VOIDED
    assert pm.may_execute(pm.PlanSnapshot(
        state=pm.STATE_EXECUTING, status=pm.STATUS_VOIDED)) is False


def test_a_draft_executing_snapshot_is_treated_as_unapproved(tmp_path):
    # 自相矛盾的文件（state=executing 但 status=draft）按"没批准"处理
    import json

    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    pm.submit(cfg, sid, ("改一下标题",))
    path = pm.plan_mode_path(cfg, sid)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["state"] = pm.STATE_EXECUTING          # 手改成"在执行"
    data["status"] = pm.STATUS_DRAFT            # 但从来没批准
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    plan = _plan(cfg, session)
    assert pm.snapshot(cfg, sid).state == pm.STATE_EXECUTING
    outcome = _write(plan)
    assert outcome.ok is False
    assert not (workspace / "notes.txt").exists()


def test_a_corrupt_artifact_blocks_the_write_instead_of_unlocking_it(tmp_path):
    """坏文件不许变成"没开计划模式"：闸门必须 fail-closed，且理由说清是哪一种对不上。

    修前的链路是：计划产物读不懂 → `snapshot` 读成 `off` → `denial_reason` 返回空串 →
    `plan_mode_refusal` 不拦 → 写真的落盘。一条手改/半截写入/别版本留下的文件就能把
    `planning` 态的只读闸整体关掉。
    """
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    sid = session.session_id
    pm.enter(cfg, sid)
    path = pm.plan_mode_path(cfg, sid)

    cases = {
        pm.DAMAGE_CORRUPT: "{ 这不是 JSON",
        pm.DAMAGE_VERSION: '{"version": 99, "session_id": "%s", "state": "planning"}' % sid,
        pm.DAMAGE_SESSION: '{"version": 1, "session_id": "someone-else", "state": "planning"}',
    }
    for damage, body in cases.items():
        path.write_text(body, encoding="utf-8")
        snapshot = pm.snapshot(cfg, sid)
        assert (snapshot.state, snapshot.damaged) == (pm.STATE_UNREADABLE, damage)

        plan = _plan(cfg, session)
        outcome = _write(plan)
        assert outcome.ok is False, f"{damage}: 坏文件放行了写"
        assert outcome.code == pm.CODE_READONLY
        assert "没有执行" in outcome.text and "取不出来" in outcome.text
        assert not (workspace / "notes.txt").exists()

        # 只读工具照常（闸门守的是"动手"，不是把人彻底断电）
        (workspace / "seed.txt").write_text("原有内容", encoding="utf-8")
        assert _run(plan, "fs_read", {"path": "seed.txt"}).ok is True

    # 用户显式重进计划模式：写侧修好那份产物，闸门按合法产物继续判（读照旧、写仍被拦）
    pm.enter(cfg, sid)
    assert pm.snapshot(cfg, sid).damaged == ""
    plan = _plan(cfg, session)
    assert _write(plan).ok is False
    assert not (workspace / "notes.txt").exists()


# ------------------------------------------------------------------ 2. 读照常
def test_read_tools_keep_working_while_planning(tmp_path):
    cfg, workspace = _config(tmp_path)
    (workspace / "seed.txt").write_text("原有内容", encoding="utf-8")
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)

    assert _run(plan, "fs_read", {"path": "seed.txt"}).ok is True
    assert _run(plan, "fs_list", {"path": "."}).ok is True


# ------------------------------------------------------------------ 3. 自己的工具不受闸
def test_submit_plan_tool_works_while_planning(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)

    outcome = _run(plan, pm.TOOL_NAME, {"steps": ["读一遍现有实现", "写状态机"]})
    assert outcome.ok is True, outcome.text
    snapshot = pm.snapshot(cfg, session.session_id)
    assert snapshot.state == pm.STATE_AWAITING_APPROVAL
    assert snapshot.steps == ("读一遍现有实现", "写状态机")


def test_submit_plan_tool_reports_validation_failures_as_failures(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)

    outcome = _run(plan, pm.TOOL_NAME, {"steps": []})
    assert outcome.ok is False
    assert outcome.code == pm.CODE_EMPTY_PLAN
    assert pm.snapshot(cfg, session.session_id).state == pm.STATE_PLANNING


def test_the_execution_ledger_is_also_locked_while_planning(tmp_path):
    """`todo_write`（执行中的进度表）在 planning 态同样被拒——批准前没有进度可记。

    这一阶段的产物是计划稿（`submit_plan`）。到了 `executing` 账本照常可用。
    """
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)

    outcome = _run(plan, asst_plan.TOOL_NAME, {"items": [{"text": "先写用例", "status": "pending"}]})
    assert outcome.ok is False
    assert outcome.code == pm.CODE_READONLY
    assert not asst_plan.plan_path(cfg, session.session_id).exists()

    pm.submit(cfg, session.session_id, ("先写用例",))
    pm.approve(cfg, session.session_id)
    unlocked = _plan(cfg, session)
    assert _run(unlocked, asst_plan.TOOL_NAME, {
        "items": [{"text": "先写用例", "status": "in_progress"}]}).ok is True


# ------------------------------------------------------------------ 4. 闸门方向
def test_a_broken_gate_fails_open(tmp_path):
    """计划模式是**引导**，闸门坏掉时宁可放行也不许把人卡死。"""
    cfg, workspace = _config(tmp_path)

    def boom(name):
        raise RuntimeError("闸门自己坏了")

    session = _session(cfg)
    runtime = at.build_agent_runtime(
        cfg, "", turn="t", session=session.session_id, plan_mode_gate=boom)
    outcome = at.agent_registry(runtime).run(
        "fs_write", {"path": "notes.txt", "content": "x"})
    assert outcome.ok is True, outcome.text
    assert (workspace / "notes.txt").exists()


def test_no_gate_means_old_behaviour(tmp_path):
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    plan = _plan(cfg, session)
    assert plan.runtime.plan_mode_gate is None   # off 态不挂闸
    assert _write(plan).ok is True


# ------------------------------------------------------------------ 审计
def test_the_chat_dispatch_registry_also_carries_the_gate(tmp_path):
    """真实派发走的是 `build_registry`（第二个 ToolRegistry 装配点），不是

    `agent_registry`。漏传这一句，闸门就只在测试里生效——这条用例是那次回归的钉子。
    """
    cfg, workspace = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    registry = at.build_registry(plan.provider_config)
    assert registry is not None
    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "x"})
    assert outcome.ok is False
    assert outcome.code == pm.CODE_READONLY
    assert not (workspace / "notes.txt").exists()


def test_the_denial_is_audited_with_a_stable_code(tmp_path):
    cfg, _ = _config(tmp_path)
    session = _session(cfg)
    pm.enter(cfg, session.session_id)
    plan = _plan(cfg, session)

    rows: list = []

    class _Audit:
        def record(self, *args, **kwargs):
            rows.append((args, kwargs))

    registry = at.ToolRegistry(
        list(at.agent_registry(plan.runtime).tools),
        audit=_Audit(),
        plan_mode_gate=plan.runtime.plan_mode_gate,
    )
    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "x"})
    assert outcome.ok is False
    assert rows, "被拒的调用必须留下审计行"
    blob = repr(rows)
    assert pm.CODE_READONLY in blob
