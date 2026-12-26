# -*- coding: utf-8 -*-
"""X7（A03 产品侧）：Harness 路径的系统提示不许再复述**旧引擎**的授权档位。

Harness 回合的真实约束来自三处，全都不是 `chat_agent_*`：
`assistant_harness_approval`（交给 `pet-harness serve --approval`）、用户三个能力开关
（经 `capability_policy_env` 写成执行策略），以及 Harness 自己那一段
`TurnSession::capability_snapshot()`（工具表/审批/执行/工作区，直接从活配置派生）。

而 `harness_context.build` 过去注入的是 `prompt.security_context(...)`——它读的是
`chat_agent_exec_trust_mode` / `chat_agent_write_trust_mode`，那是**旧引擎**的确认档位。
于是一个 `exec_trust=always` 的用户在 Harness `ask` 档下会被告知"不会再弹确认卡"：
模型照着说，产品照着错。这一批把那段话换成 Harness 自己的事实段。

反面守卫同样重要：旧引擎（`turn.py` / headless 的进程内路径）**仍然**要用
`security_context`——那是它真正读的两个键，不许连它一起删掉。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pet.assistant import harness_context as context_mod
from pet.assistant import prompt as asst_prompt
from pet.config import Config


def _cfg(tmp_path, **extra):
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    cfg = Config(base=tmp_path / "config-root")
    cfg.set("chat_agent_write_root", str(workspace))
    for key, value in extra.items():
        cfg.set(key, value)
    assert cfg.save() is True
    return cfg, workspace


def _system(cfg):
    return context_mod.build(cfg, session=None, user_text="整理一下桌面").system


# ------------------------------------------------------------------ 旧文案必须走
def test_the_harness_prompt_no_longer_repeats_the_old_executor_tiers(tmp_path):
    """旧引擎是 `always`、Harness 是 `ask`：提示必须说 ask，不许说"不会再弹确认卡"。"""
    cfg, _workspace = _cfg(
        tmp_path,
        chat_agent_exec_trust_mode="always",
        chat_agent_write_trust_mode="always",
        assistant_harness_approval="ask",
    )
    system = _system(cfg)
    assert asst_prompt.SECURITY_HEAD not in system, (
        "Harness 路径还在注入旧引擎的【当前授权档位】段")
    assert "执行档位 always" not in system, system
    assert "不会再弹确认" not in system, system
    assert "写文件档位 always" not in system, system
    # 真实档位必须出现
    assert "ask" in system, system
    assert asst_prompt.HARNESS_FACTS_HEAD in system


def test_the_harness_prompt_names_the_live_approval_tier(tmp_path):
    """ask / allow / deny 三档在三份提示里两两不同（不许合并成一句含糊话）。"""
    texts = {}
    for tier in ("ask", "allow", "deny"):
        cfg, _workspace = _cfg(tmp_path / tier, assistant_harness_approval=tier)
        texts[tier] = _system(cfg)
    assert len(set(texts.values())) == 3, "三个审批档说出了同一段话"
    assert "问了也不做" in texts["ask"] or "拒绝" in texts["ask"], texts["ask"]
    assert "yolo" in texts["allow"] or "预先批准" in texts["allow"], texts["allow"]
    assert "一律" in texts["deny"] or "不成" in texts["deny"], texts["deny"]


def test_the_harness_prompt_reports_the_denied_capabilities(tmp_path):
    """用户关掉的能力要说出"会被拒"，而不是留一句笼统的"按档位办"。"""
    cfg, _workspace = _cfg(tmp_path, chat_agent_tools=False, chat_agent_write_enabled=False)
    system = _system(cfg)
    assert "工具" in system and ("关闭" in system or "拒绝" in system), system
    assert "写文件" in system, system


def test_the_harness_prompt_defers_to_the_harness_snapshot(tmp_path):
    """两段事实并存时要说清谁算数：Harness 自己那段快照是权威。"""
    cfg, _workspace = _cfg(tmp_path)
    system = _system(cfg)
    assert "快照" in system, system
    assert "以 Harness" in system or "以它为准" in system or "以那段为准" in system, system


def test_the_harness_prompt_separates_the_artifact_scope_from_functional_checks(
        tmp_path, monkeypatch):
    """**显式**声明 artifacts 时，提示说的是"产物还在、字节对得上"，**没有做功能验证**。

    W30-N07 裁决 §4 之后产品不再有"缺省就补产物档"这条默认，所以这里把那一份显式
    spec 直接交给提示装配那一道缝（替换的是配置读取器，被测的仍是产物档那一段文案）。
    """
    from pet.assistant import harness_session as session_mod

    monkeypatch.setattr(
        session_mod, "verification_default",
        lambda config, workspace: {"mode": session_mod.VERIFY_MODE_ARTIFACTS})
    cfg, _workspace = _cfg(tmp_path)
    system = _system(cfg)
    assert "产物" in system, system
    assert "功能" in system, system
    # 产物档**不再是**默认（W30-N07，2026-11-17）：这一段里一个「默认」都不许有
    assert "默认" not in asst_prompt.HARNESS_VERIFY_ARTIFACTS, (
        asst_prompt.HARNESS_VERIFY_ARTIFACTS)
    assert "产物档（默认）" not in system, system


def test_the_harness_prompt_says_there_is_no_criterion_when_none_is_declared(tmp_path):
    """缺省（不声明判据）时提示必须如实说"这一轮没有独立判据"，而不是说产物档。

    这一句**每一轮普通问答都会带上**（用户没配判据就是缺省），所以它还必须卸掉模型的
    自责：缺判据是提交里的一个事实，不是"你做错了"。断言钉住这两件事——(1) 缺省不再
    声称产物档；(2) 说清答复照常交付、界面会写「已答复，未独立核验」，并明确不许道歉/
    自称没做完，否则模型会为一句正常答复道歉。
    """
    cfg, _workspace = _cfg(tmp_path)
    system = _system(cfg)
    assert "这一轮没有独立判据" in system, system
    # (1) 缺省不再声称产物档（旧口径「产物档（默认）」逐字排除）
    assert "产物档" not in system, system
    assert "默认" not in asst_prompt.HARNESS_VERIFY_NONE, (
        asst_prompt.HARNESS_VERIFY_NONE)
    # (2) 交付照旧，界面口径写出来；而且不许把"没有判据"讲成"我没做好"
    assert "已答复，未独立核验" not in system, system
    assert "界面会写" not in asst_prompt.HARNESS_VERIFY_NONE
    assert "做了哪些说哪些" in asst_prompt.HARNESS_VERIFY_NONE
    assert "独立验证通过" in asst_prompt.HARNESS_VERIFY_NONE


def test_the_harness_prompt_mentions_a_verification_command_when_one_is_set(tmp_path):
    cfg, _workspace = _cfg(
        tmp_path, assistant_harness_verify='["cmd", "/c", "echo", "ok"]')
    system = _system(cfg)
    assert "echo" in system, system


def test_the_harness_prompt_ignores_legacy_turn_budget(tmp_path):
    cfg, _workspace = _cfg(tmp_path, assistant_harness_timeout=600.0)
    system = _system(cfg)
    assert asst_prompt.HARNESS_FACTS_HEAD in system
    assert "单回合上限" not in system, system


# ------------------------------------------------------------- 旧引擎不许被一起删
def test_the_in_process_engine_still_uses_the_trust_context():
    """旧引擎（真读 `chat_agent_*`）的那一段文案一个字都不许丢。"""
    text = asst_prompt.security_context("confirm", "workspace", workspace="/ws")
    assert asst_prompt.SECURITY_HEAD in text
    assert "写文件档位 workspace" in text
    # 新函数**不接受**旧档位做入参：它的输入面里根本没有 `chat_agent_*` 的位置
    import inspect

    params = set(inspect.signature(asst_prompt.harness_engine_context).parameters)
    assert not any("trust" in name for name in params), params


def test_the_old_engine_messages_still_carry_the_security_block():
    """`build_assistant_messages(security_text=...)` 的拼装契约不变（段序与段头）。"""
    system = asst_prompt.build_assistant_messages(
        user_text="hi",
        security_text=asst_prompt.security_context("always", "always", workspace="/ws"),
    )[0]["content"]
    assert asst_prompt.SECURITY_HEAD in system
    assert system.index(asst_prompt.SAFETY_HEAD) < system.index(asst_prompt.SECURITY_HEAD)


def test_the_no_criterion_sentence_follows_acceptance_scope_and_stays_honest(tmp_path):
    """按本轮验收范围核对并照实说；终态仍是「已答复，未独立核验」。
    """
    text = asst_prompt.HARNESS_VERIFY_NONE
    assert "不要自己声明做完了" not in text, text
    assert "做了哪些说哪些" in text, text
    assert "不冒称独立验证通过" in text, text
    assert "独立验证" in text and "冒称" in text, text
    assert "已答复，未独立核验" not in text, text
    assert "界面会写" not in text
    assert "做了哪些说哪些，没做的写明没做" in text
    cfg, _ = _cfg(tmp_path)
    system = _system(cfg)
    assert system.count(text) == 1
    assert "跑得动就跑一次" not in text
    # 仍是"没有判据"这一档，且不再出现"默认"二字（既有口径保持）
    assert "默认" not in text, text
