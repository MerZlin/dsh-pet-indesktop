# -*- coding: utf-8 -*-
"""助手回合装配（S3）。

一个"回合"= 会话 + provider + 助手 system + 记忆/摘要 + agent 运行环境。
本文件只测**装配**（`prepare_turn`，无网络、无 QThread），面板侧的流式/落盘在
`tests/test_assistant_panel.py`。

钉住的六件事：
1. 人设：空 → 内置简版；非空 → 自定义（走配置键 `assistant_persona`）；
2. 助手 payload **不读**角色人设 / 场景卡 / 扮演状态（把人设与场景设成哨兵，一个字节都不许进）；
3. 时间块必须是 system 最后一段；
4. agent 运行环境用保留命名空间（`character_id="assistant"`，记忆指向助手目录）；
5. 审计**继续共用** `chat-agent-audit.jsonl`（靠 character 字段区分，不新开文件）；
6. 摘要与历史来自助手会话（`covered` 覆盖的消息不再发给模型）。
"""

from __future__ import annotations

import json

import pytest

from pet.assistant import persona as asst_persona
from pet.assistant import prompt as asst_prompt
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat.models import ChatMessage, ChatSession
from pet.config import Config

CHAT_DEFAULT = "SENTINEL-CHAT-DEFAULT-PERSONA"
ROLEPLAY_SCENE = "SENTINEL-SCENE-海底咖啡馆"
ROLEPLAY_CAST = "SENTINEL-CAST-店员阿澈"


def _config(tmp_path):
    cfg = Config(base=tmp_path)
    # 把角色侧的一切设成哨兵：助手 payload 里一个字节都不许出现
    cfg.data["chat"]["default_system_prompt"] = CHAT_DEFAULT
    cfg.set("roleplay_enabled", True)
    cfg.set("roleplay_scene", ROLEPLAY_SCENE)
    cfg.set("roleplay_cast", ROLEPLAY_CAST)
    return cfg


def _system(plan) -> str:
    assert plan.messages[0]["role"] == "system"
    return plan.messages[0]["content"]


# ------------------------------------------------------------------ 人设
def test_empty_persona_injects_no_builtin_persona(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    system = _system(plan)
    assert asst_persona.BUILTIN_ASSISTANT_PERSONA not in system
    assert "贱兮兮" not in system and "白饭" not in system
    assert system.startswith(asst_prompt.SAFETY_HEAD)


def test_custom_persona_comes_from_the_config_key(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("assistant_persona", "  你是我的助理，说话简短。  ")
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert _system(plan).startswith("你是我的助理，说话简短。")


def test_persona_key_is_read_from_config_not_from_settings(tmp_path):
    """`chat.default_system_prompt` 里的人设不许冒充助手人设。"""
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert CHAT_DEFAULT not in _system(plan)


# ------------------------------------------------------------------ 不读角色/场景
def test_payload_never_contains_roleplay_or_character_material(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="继续")
    system = _system(plan)
    for sentinel in (ROLEPLAY_SCENE, ROLEPLAY_CAST, CHAT_DEFAULT):
        assert sentinel not in system
    for marker in ("你在和用户进行场景扮演", "【场景卡】", "在场人物", "扮演状态"):
        assert marker not in system


def test_time_block_is_the_last_system_segment(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert _system(plan).split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


def test_safety_block_comes_after_the_persona(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("assistant_persona", "人设标记-XY")
    plan = asst_turn.prepare_turn(cfg, user_text="清空下载目录")
    system = _system(plan)
    assert system.index("人设标记-XY") < system.index(asst_prompt.SAFETY_HEAD)


# ------------------------------------------------------------------ 运行环境
def test_runtime_uses_the_assistant_namespace(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="看看我的下载")
    runtime = plan.runtime
    assert runtime is not None
    assert runtime.character_id == asst_session.character_id()
    assert runtime.memory_path == asst_session.memory_path_for(cfg)
    assert runtime.session_id == plan.session.session_id
    assert runtime.turn_uid == plan.user_message.message_id


def test_audit_keeps_the_shared_file(tmp_path):
    """S3 的决定：审计继续共用 `chat-agent-audit.jsonl`，靠 character 字段区分。"""
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    from pathlib import Path

    assert plan.runtime.audit.path == Path(cfg.dir) / "chat-agent-audit.jsonl"


def test_tools_switch_off_disables_the_runtime(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_tools", False)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    assert plan.runtime is None
    assert plan.provider_config.agent is None


def test_provider_config_is_the_active_chat_provider(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    settings = cfg.chat_settings()
    assert plan.provider_config.model == settings.active_config.model
    assert plan.provider_config.agent is plan.runtime


# ------------------------------------------------------------------ 会话与历史
def test_user_message_is_appended_with_a_turn_id(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="  帮我把截图删掉  ")
    assert plan.user_message.role == "user"
    assert plan.user_message.content == "帮我把截图删掉"
    assert plan.messages[-1] == {"role": "user", "content": "帮我把截图删掉"}


def test_display_text_keeps_attachment_names_out_of_the_model_prompt(tmp_path):
    """落盘/上屏那句与喂给模型那段可以是两句话（附件就是这么分工的）。"""
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(
        cfg,
        user_text="看下这个\n\n附件：a.txt（text/plain）\n```\nAAA\n```",
        display_text="看下这个\n\n附件：a.txt",
    )
    assert plan.user_message.content == "看下这个\n\n附件：a.txt"
    assert "AAA" in plan.messages[-1]["content"]
    # 没有图时仍是纯字符串（不把 content 变成段列表）
    assert isinstance(plan.messages[-1]["content"], str)


def test_image_payloads_become_the_existing_multi_part_content(tmp_path):
    """图片走 AI 对话同一条形状：文本段 + image_url 段（vision 既有通道）。"""
    cfg = _config(tmp_path)
    payload = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
    plan = asst_turn.prepare_turn(
        cfg, user_text="这张图里是什么", image_payloads=[payload])
    content = plan.messages[-1]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "这张图里是什么"}
    assert content[1] is payload
    # 上屏那句不带 base64（不把图塞进会话气泡/落盘会话）
    assert plan.user_message.content == "这张图里是什么"


def test_existing_history_is_sent_with_time_stamps(tmp_path):
    cfg = _config(tmp_path)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [
        ChatMessage("user", "上一轮问题"),
        ChatMessage("assistant", "上一轮回答"),
    ]
    plan = asst_turn.prepare_turn(cfg, user_text="这一轮", session=session)
    contents = [m["content"] for m in plan.messages[1:]]
    assert contents[0].startswith("[") and contents[0].endswith("上一轮问题")
    assert contents[1] == "上一轮回答"
    assert contents[2] == "这一轮"


def test_summary_is_injected_and_covered_messages_are_dropped(tmp_path):
    cfg = _config(tmp_path)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    old = ChatMessage("user", "很久以前的旧问题")
    session.messages = [old, ChatMessage("assistant", "旧回答")]
    session.summary = {"text": "摘要：早前聊过删截图", "covered": [old.message_id]}
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    system = _system(plan)
    assert "摘要：早前聊过删截图" in system
    joined = json.dumps(plan.messages, ensure_ascii=False)
    assert "很久以前的旧问题" not in joined


def test_auto_compact_off_drops_the_summary_block(tmp_path):
    cfg = _config(tmp_path)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.summary = {"text": "摘要：不该出现", "covered": []}
    cfg.set("chat_auto_compact", False)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    assert "摘要：不该出现" not in _system(plan)


def test_prepare_creates_an_assistant_session_of_the_namespace(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    assert plan.session.character_id == asst_session.character_id()
    assert plan.session.system_prompt != CHAT_DEFAULT


# ------------------------------------------------------------------ 权限摘要
@pytest.mark.parametrize(
    "write,exec_,expected",
    [
        (False, False, "只读"),
        (True, False, "可写"),
        (True, True, "可写 · 可执行"),
        # 只开执行 = **可执行**：摘要按事实报，不许把"能跑命令"说成"只读"
        # （终审发现的显示错：write=False 时直接落到"只读"）。
        (False, True, "可执行"),
    ],
)
def test_permission_summary_reflects_the_config(tmp_path, write, exec_, expected):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", write)
    cfg.set("chat_agent_exec", exec_)
    assert asst_turn.permission_summary(cfg) == expected


def test_permission_summary_says_tools_are_off(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_tools", False)
    assert asst_turn.permission_summary(cfg) == "工具已关闭"


def test_workspace_summary_shows_the_write_root_or_readonly(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", False)
    assert asst_turn.workspace_summary(cfg) == "只读（不可写）"
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(tmp_path / "ws"))
    assert asst_turn.workspace_summary(cfg).endswith("ws")


# ------------------------------------------------------------------ K2 压缩竞态
def _race_config(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_tools", False)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", True)
    return cfg


def _race_session(cfg, count=81):
    store = asst_session.store(cfg)
    session = store.create(asst_session.character_id(), "k2", "")
    session.messages = [
        ChatMessage("user" if index % 2 == 0 else "assistant",
                    f"竞态历史-{index:03d}", message_id=f"race-{index:03d}",
                    created_at="")
        for index in range(count)
    ]
    assert store.save(session) is True
    return store, session


def _wait_state(session_id, wanted, timeout=10.0):
    import time

    from pet.chat import compaction

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if compaction.compaction_state(session_id).state == wanted:
            return compaction.compaction_state(session_id)
        time.sleep(0.01)
    return compaction.compaction_state(session_id)


def test_prepare_turn_does_not_drop_history_while_compaction_is_inflight(tmp_path, monkeypatch):
    """后台摘要没回来时，下一次装配也必须覆盖被裁消息；不许同步等网络。"""
    import threading
    import time

    from pet.chat import compaction

    cfg = _race_config(tmp_path)
    store, session = _race_session(cfg, 81)
    started = threading.Event()
    release = threading.Event()
    calls: list[dict] = []

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            calls.append(payload)
            started.set()
            release.wait(10)
            return {"content": "模型摘要：早前聊过竞态"}

    try:
        assert compaction.schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=asst_session.character_id(), messages=session.messages,
            provider=_Blocking(),
            provider_config=cfg.chat_settings().active_config,
        ) is True
        assert started.wait(5)

        threads_before = threading.active_count()
        began = time.monotonic()
        plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
        elapsed = time.monotonic() - began
        assert elapsed < 5.0, "装配口不得同步等待后台压缩"
        assert threading.active_count() <= threads_before, "装配口不得新增常驻线程"
        assert len(calls) == 1, "装配口不得新增 planner/回答请求"

        system = _system(plan)
        assert "历史降级摘要" in system
        assert "尚未完成" in system
        assert "竞态历史-000" in system, "第 41 条起不许既被 trim 又没有覆盖"
        assert "模型摘要：" not in system, "还没落盘的模型摘要不许冒充已注入"
    finally:
        release.set()
        store.flush(timeout=10)

    state = _wait_state(session.session_id, "idle")
    assert state.state == "idle"
    fresh = store.load(session.session_id, asst_session.character_id())
    assert fresh is not None and fresh.summary.get("text") == "模型摘要：早前聊过竞态"
    fresh.messages = session.messages
    recovered = asst_turn.prepare_turn(cfg, user_text="继续", session=fresh)
    system = _system(recovered)
    assert "模型摘要：早前聊过竞态" in system
    assert "历史降级摘要" not in system, "模型摘要覆盖后应回到正常路径"
    assert len(recovered.messages[1:-1]) == 12


def test_prepare_turn_preserves_a_compaction_failure_fact_without_waiting(tmp_path):
    """摘要失败：下一次装配仍要逐条覆盖被裁历史，并明确保留失败事实。"""
    import time

    from pet.chat import compaction

    cfg = _race_config(tmp_path)
    store, session = _race_session(cfg, 81)

    class _Failing:
        def _complete_json(self, payload, provider_config, response_holder):
            raise RuntimeError("provider down")

    try:
        assert compaction.schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=asst_session.character_id(), messages=session.messages,
            provider=_Failing(),
            provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_state(session.session_id, "failed")
        assert state.state == "failed"
        assert "RuntimeError" in state.failure

        began = time.monotonic()
        plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
        assert time.monotonic() - began < 5.0
        system = _system(plan)
        assert "历史降级摘要" in system
        assert "失败" in system and "RuntimeError" in system
        assert "竞态历史-000" in system
    finally:
        store.flush(timeout=10)


def test_auto_compact_off_does_not_inject_degraded_or_failure_text(tmp_path):
    from pet.chat import compaction

    cfg = _race_config(tmp_path)
    cfg.set("chat_auto_compact", False)
    store, session = _race_session(cfg, 81)
    # 即使进程里留着失败状态，关掉总开关也不许注入摘要/降级段。
    with compaction._inflight_lock:
        compaction._states[session.session_id] = compaction.CompactionState("failed", "RuntimeError")
    try:
        plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
        system = _system(plan)
        assert "历史降级摘要" not in system
        assert "RuntimeError" not in system
        assert len(plan.messages[1:-1]) == 40
    finally:
        with compaction._inflight_lock:
            compaction._states.pop(session.session_id, None)
        store.flush(timeout=10)


# ------------------------------------------------- 已有摘要 + 本批未覆盖降级状态
def _summarized_session(cfg, *, covered_count=40, total=121):
    """已有落盘摘要、且**只覆盖前 covered_count 条**：后面那批就是本批未覆盖历史。"""
    store = asst_session.store(cfg)
    session = store.create(asst_session.character_id(), "k2", "")
    session.messages = [
        ChatMessage("user" if index % 2 == 0 else "assistant",
                    f"未覆盖历史-{index:03d}", message_id=f"cover-{index:03d}",
                    created_at="")
        for index in range(total)
    ]
    session.summary = {
        "text": "前情：只覆盖了最早的四十条。",
        "covered": [f"cover-{index:03d}" for index in range(covered_count)],
    }
    assert store.save(session) is True
    return store, session


@pytest.mark.parametrize(
    "state, failure, markers",
    [
        ("inflight", "", ("尚未完成", "没有同步等待")),
        ("failed", "RuntimeError", ("失败", "RuntimeError", "没有重试")),
    ],
)
def test_existing_summary_does_not_hide_the_current_compaction_state(
        tmp_path, state, failure, markers):
    """已有旧摘要时，本批未覆盖历史的降级覆盖仍必须带**本次**压缩状态。

    旧实现把状态读取挂在 `not summary_block` 上：只要有旧摘要落盘，新一批未覆盖
    历史（第 41 条之后）的降级段就永远只说"没有被模型摘要覆盖"，而这次压缩正在
    在途或刚刚失败——用户/模型都看不出本批摘要为什么还没上来。
    """
    from pet.chat import compaction

    cfg = _race_config(tmp_path)
    cfg.set("chat_agent_tools", False)
    store, session = _summarized_session(cfg)
    with compaction._inflight_lock:
        compaction._states[session.session_id] = compaction.CompactionState(state, failure)
    try:
        plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
        system = _system(plan)
        # 旧摘要照旧注入（不是被降级段顶掉）。
        assert f"{compaction.SUMMARY_HEADER}\n前情：只覆盖了最早的四十条。" in system
        assert "历史降级摘要" in system
        # 本批未覆盖历史仍然逐条覆盖。
        assert "未覆盖历史-040" in system
        for marker in markers:
            assert marker in system, f"本次压缩状态 {state} 被旧摘要挡住了：缺 {marker}"
        assert len(plan.messages[1:-1]) <= 40
        # 装配口不许因此新增请求/等待：纯进程内状态读取。
        assert plan.summary_text
        assert plan.covered == frozenset(f"cover-{index:03d}" for index in range(40))
    finally:
        with compaction._inflight_lock:
            compaction._states.pop(session.session_id, None)
        store.flush(timeout=10)


def test_compaction_state_is_not_sprayed_when_nothing_is_degraded(tmp_path):
    """全部历史都被摘要覆盖时没有降级段，也就不许凭空冒出"压缩在途/失败"字样。"""
    from pet.chat import compaction

    cfg = _race_config(tmp_path)
    cfg.set("chat_agent_tools", False)
    store, session = _summarized_session(cfg, covered_count=121)
    with compaction._inflight_lock:
        compaction._states[session.session_id] = compaction.CompactionState(
            "failed", "RuntimeError")
    try:
        plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
        system = _system(plan)
        assert "历史降级摘要" not in system
        assert "尚未完成" not in system
        assert "RuntimeError" not in system
    finally:
        with compaction._inflight_lock:
            compaction._states.pop(session.session_id, None)
        store.flush(timeout=10)


def test_auto_compact_off_hides_the_state_even_with_an_old_summary(tmp_path):
    """auto_compact=False 行为不变：连旧摘要都不注入，更不许冒出压缩状态。"""
    from pet.chat import compaction

    cfg = _race_config(tmp_path)
    cfg.set("chat_auto_compact", False)
    store, session = _summarized_session(cfg)
    with compaction._inflight_lock:
        compaction._states[session.session_id] = compaction.CompactionState(
            "inflight", "")
    try:
        plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
        system = _system(plan)
        assert "前情：只覆盖了最早的四十条。" not in system
        assert "历史降级摘要" not in system
        assert "尚未完成" not in system
        assert len(plan.messages[1:-1]) == 40
    finally:
        with compaction._inflight_lock:
            compaction._states.pop(session.session_id, None)
        store.flush(timeout=10)


# ------------------------------------------------------------------ K3 任务账本装配
def test_k3_assistant_turn_exposes_the_session_ledger_path_and_tool(tmp_path):
    """K3：助手回合才提供账本落点与工具；角色会话/工具关闭时逐调用不变。"""
    from pet.assistant import plan as asst_plan
    from pet.chat import agent_tools as at

    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="列三步")
    session = plan.session
    assert plan.plan_path == asst_plan.plan_path(cfg, session.session_id)
    assert plan.plan_path is not None and plan.plan_path.name == f"{session.session_id}.json"
    assert plan.runtime.plan_path == plan.plan_path
    # 9A2a：助手回合的 plan_tools 现在有两件——K3 的任务账本 + 大结果回查工具。
    # 顺序固定（账本在前），所以这里按名字核对集合与顺序。
    names_in_plan = [tool.name for tool in plan.runtime.plan_tools]
    assert names_in_plan == [asst_plan.TOOL_NAME, "context_lookup"], names_in_plan
    names = [tool.name for tool in at.agent_registry(plan.runtime).tools]
    assert asst_plan.TOOL_NAME in names

    # 角色会话（同一条 prepare_turn 入口）不提供路径，也不挂工具
    role = asst_session.new_session(cfg, provider_id="p", system_prompt="")
    role.character_id = "shenshen"
    role_plan = asst_turn.prepare_turn(cfg, user_text="x", session=role)
    assert role_plan.plan_path is None
    assert role_plan.runtime.plan_tools == ()

    # 工具总开关关掉：运行环境与账本一起不挂，注入侧逐字节回到旧行为
    cfg.set("chat_agent_tools", False)
    off = asst_turn.prepare_turn(cfg, user_text="x", session=session)
    assert off.runtime is None
    assert off.plan_path is None
    assert _system(off).split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)
    assert asst_plan.PLAN_HEAD not in _system(off)


def test_k3_unfinished_items_are_injected_inside_the_untrusted_envelope(tmp_path):
    from pet.assistant import plan as asst_plan
    from pet.chat import agent_tools as at

    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    plan = asst_turn.prepare_turn(cfg, user_text="列三步")
    session = plan.session
    registry = at.agent_registry(plan.runtime)
    assert registry.run(asst_plan.TOOL_NAME, {"items": [
        {"text": "读 build.py", "status": "done"},
        {"text": "修 add() 的减号", "status": "in_progress"},
    ]}).ok is True

    nxt = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    system = _system(nxt)
    assert system.index(at.UNTRUSTED_HEAD) < system.index(asst_plan.PLAN_HEAD)
    assert asst_plan.PLAN_HEAD in system and "修 add() 的减号" in system
    assert "读 build.py" not in system
    assert system.split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


# ------------------------------------------------------------------ P1 授权与工作区说明
def test_real_turn_injects_the_persisted_tiers_and_workspace_instructions(tmp_path):
    """生产装配：档位来自**已落盘**值，AGENTS.md 以不可信信封注入且段序固定。"""
    from pet.chat import agent_tools as at

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text(
        "AGENTS-WORKSPACE-SENTINEL\n按这个仓库的规范改。", encoding="utf-8")
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_write_trust_mode", "workspace")
    cfg.set("chat_agent_exec_trust_mode", "always")
    assert cfg.save() is True

    plan = asst_turn.prepare_turn(cfg, user_text="改一下这个仓库")
    system = _system(plan)
    assert asst_prompt.SECURITY_HEAD in system
    assert asst_prompt.WORKSPACE_CONTEXT_HEAD in system
    assert "workspace" in system and "always" in system
    assert "AGENTS-WORKSPACE-SENTINEL" in system
    assert at.UNTRUSTED_HEAD in system
    order = [
        system.index(asst_prompt.SAFETY_HEAD),
        system.index(asst_prompt.SECURITY_HEAD),
        system.index(asst_prompt.WORKSPACE_CONTEXT_HEAD),
        system.index(at.UNTRUSTED_HEAD),
        system.index(asst_prompt.TIME_HEAD),
    ]
    assert order == sorted(order)
    assert system.split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


def test_real_turn_without_workspace_files_has_no_workspace_block(tmp_path):
    workspace = tmp_path / "empty-workspace"
    workspace.mkdir()
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_write_trust_mode", "confirm")
    cfg.set("chat_agent_exec_trust_mode", "confirm")
    assert cfg.save() is True

    system = _system(asst_turn.prepare_turn(cfg, user_text="在吗"))
    assert asst_prompt.SECURITY_HEAD in system
    assert asst_prompt.WORKSPACE_CONTEXT_HEAD not in system
    assert "AGENTS-WORKSPACE-SENTINEL" not in system


# ------------------------------------------------------------------ P1 A 工作区保存与 restart_pending
def test_resolve_write_root_uses_committed_workspace_when_harness_not_off(tmp_path, monkeypatch):
    """A1: 当 harness 非 off 时，_resolve_write_root 应从 startup_workspace（committed_workspace）读。"""
    from pet.assistant import turn as asst_turn

    # 设置 engine_mode 返回 "pipe"（即非 off）
    monkeypatch.setattr("pet.assistant.harness_session.engine_mode", lambda config: "pipe")

    # 设置 startup_workspace 返回特定路径
    expected_path = str(tmp_path / "committed_ws")
    monkeypatch.setattr("pet.assistant.harness_session.startup_workspace", lambda config, *args, **kwargs: expected_path)

    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    # 旧键设置一个不同的路径，应该被忽略
    cfg.set("chat_agent_write_root", str(tmp_path / "old_ws"))

    result = asst_turn._resolve_write_root(cfg)
    assert result == expected_path


def test_workspace_facts_restart_pending_after_save(tmp_path, monkeypatch):
    """A1: 保存工作区后，restart_pending 应为True，因为执行器还在旧根。"""
    from pet.assistant import turn as asst_turn

    # 模拟：exec_root 是旧路径，write_root 是新路径
    old_exec = str(tmp_path / "old_exec")
    new_write = str(tmp_path / "new_write")

    def mock_resolve_exec_root(config):
        return old_exec

    def mock_resolve_write_root(config):
        return new_write

    # Patch the functions
    monkeypatch.setattr(asst_turn, "_resolve_exec_root", mock_resolve_exec_root)
    monkeypatch.setattr(asst_turn, "_resolve_write_root", mock_resolve_write_root)

    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)

    facts = asst_turn.workspace_facts(cfg)
    assert facts.restart_pending is True
    assert facts.write_root == new_write
    assert facts.exec_root == old_exec


def test_workspace_facts_overrides_legacy_exec_root_with_harness_workspace(tmp_path, monkeypatch):
    """Harness 开启且已有实例时，workspace_facts 用传入的 harness_workspace 覆盖旧 Chat exec_root。"""
    old_chat_exec = tmp_path / "legacy-chat-exec"
    harness_old = tmp_path / "harness-old"
    committed_new = tmp_path / "committed-new"
    for folder in (old_chat_exec, harness_old, committed_new):
        folder.mkdir()

    monkeypatch.setattr("pet.assistant.harness_session.engine_mode", lambda _cfg: "pipe")
    monkeypatch.setattr("pet.assistant.harness_session.startup_workspace",
                        lambda _cfg, *a, **kw: str(committed_new))
    monkeypatch.setattr(asst_turn, "_resolve_exec_root", lambda _cfg: str(old_chat_exec))

    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", True)

    # 传入当前 Harness 实例工作区（仍在 harness_old）→ 覆盖旧 Chat exec_root，且判出重启生效
    facts_pending = asst_turn.workspace_facts(cfg, harness_workspace=str(harness_old))
    assert facts_pending.exec_root == str(harness_old)
    assert facts_pending.restart_pending is True

    # Harness 实例已经在新目录上 → 不再受旧 Chat exec_root 污染而误报待重启
    facts_aligned = asst_turn.workspace_facts(cfg, harness_workspace=str(committed_new))
    assert facts_aligned.exec_root == str(committed_new)
    assert facts_aligned.restart_pending is False


def test_save_workspace_and_refresh_status_use_existing_harness_assistant_workspace(
        tmp_path, monkeypatch):
    """panel.refresh_status 与 save_workspace 用既有 lane._assistant.workspace（不新建服务）判断重启生效。"""
    import os
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from pet.assistant import panel as asst_panel
    from pet.assistant import workspace_menu
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])

    old_chat_exec = tmp_path / "legacy-exec"
    live_harness_ws = tmp_path / "live-harness-ws"
    next_ws = tmp_path / "next-ws"
    for folder in (old_chat_exec, live_harness_ws, next_ws):
        folder.mkdir()

    cfg = _config(tmp_path)
    cfg.set("assistant_harness_engine", "pipe")
    cfg.set("chat_agent_write_enabled", True)
    assert cfg.save() is True

    monkeypatch.setattr(asst_turn, "_resolve_exec_root", lambda _c: str(old_chat_exec))
    stored = FakeConnection._default("config.get", {"namespace": "harness.execution"})
    stored["document"] = {
        "workspace": {"workspaceId": "ws:live", "canonicalPath": str(live_harness_ws).replace("\\", "/")},
        "execTier": "workspace",
        "approvalMode": "ask",
    }
    monkeypatch.setattr(
        "pet.assistant.harness_session.committed_workspace",
        lambda _c, _r=None: str(stored["document"]["workspace"]["canonicalPath"]),
    )

    def handler(method, params):
        if params.get("namespace") == "harness.execution":
            if method == "config.get":
                return stored
            if method == "config.patch":
                stored.update(document=dict(stored["document"], **params["patch"]),
                              revision=stored["revision"] + 1)
                return {**stored, "kind": "config.patch.committed"}
        return FakeConnection._default(method, params)

    connection = FakeConnection(handler)
    # 这条用例不需要真服务：面板构造期会 `refresh_sessions → discover → client()`，那是
    # 一次真实的 `pet-harness serve` 拉起（而且带的是本机真实 provider 配置）。把发现那一步
    # 换成"没有会话"，这条用例就只测它自己要测的东西：**不新建**服务。
    monkeypatch.setattr(
        "pet.assistant.harness_sessions.discover", lambda *_args, **_kwargs: [])
    panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
    assistant_created = []

    def forbid_new_assistant():
        assistant_created.append(True)
        raise AssertionError("refresh_status / save_workspace 不得新建 Harness 服务")

    try:
        panel._harness_lane = SimpleNamespace(
            _assistant=SimpleNamespace(workspace=str(live_harness_ws)),
            assistant=forbid_new_assistant,
            plan_items=lambda: None,
            session_metas=lambda: [],
            owns_session=lambda _sid: False,
            clear_history_pager=lambda: None,
            on_close=lambda: False,
            close=lambda: None,
        )
        monkeypatch.setattr(panel, "_config_link", lambda: connection)

        # 1) Harness 实例工作区与当前提交根一致：覆盖掉旧 Chat exec_root，不误报待重启
        panel.refresh_status()
        assert "legacy-exec" not in panel.workspace_fact_text()
        assert "重启后生效" not in panel.workspace_fact_text()

        # 2) 保存到新目录，而既有 Harness 实例仍在 live_harness_ws：必须报「重启后生效」，不得说「已切换」
        assert workspace_menu.save_workspace(panel, str(next_ws)) is True
        assert "重启后生效" in panel.state_text()
        assert "已切换" not in panel.state_text()
        assert "重启后生效" in panel.workspace_fact_text()
        assert assistant_created == []
    finally:
        panel._harness_lane = None
        panel.deleteLater()
        _pump_deferred()
