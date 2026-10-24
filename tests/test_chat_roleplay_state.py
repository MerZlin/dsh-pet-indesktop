# -*- coding: utf-8 -*-
"""扮演状态 v1+v2（4.5.0 P2-1）——设计稿 `docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md`。

钉住这些事：

- 纯函数层（`pet/chat/roleplay_state.py`）零 Qt / 零磁盘：指纹、清洗、推进、渲染；
- `ChatSession.roleplay` 与会话 JSON 的 `summary` 平级：空不落盘、未知键忽略、
  畸形/未知版本/超限/凭据形态一律降级为空，旧会话（没有这个键）照旧读得出来；
- `PromptBuilder.build_messages` 的注入位置：场景卡之后、记忆之前，时间块仍最后；
  无状态时输出与旧行为**逐字节**相同；
- 现代窗 / 经典窗 / 快捷气泡三个装配口统一接同一个 seam，随既有一条消息的
  保存落盘（不新增写盘通道）；
- 状态里的在场人物姓名进播报**严格** guard；
- 硬红线：状态与场景卡正文绝不进 `AgentRuntime`、planner prompt、工具 schema/结果；
- v2：复用既有压缩请求产出结构化状态块，在压缩同一把锁内与 summary 一次 save，
  解析失败/越界保留旧状态、不写盘，且不新增 LLM 调用；
- 删会话即删状态，零残留。
"""

from __future__ import annotations

import json

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat.compaction import SUMMARY_PROMPT, build_summary_request
from pet.chat.models import ChatMessage, ChatSession, ChatSettings
from pet.chat.prompt import PromptBuilder
from pet.chat.roleplay_state import (
    STATE_HEADER,
    V1_RENDER_CAP,
    V2_RENDER_CAP,
    clean_state,
    guard_fragments,
    merge_extraction,
    next_state,
    render_state,
    scene_revision,
    sync_session,
    turns_since,
)

SCENE_A = "雨夜的便利店，灯管忽明忽暗。"
CAST_A = "店员阿澈：总在擦同一个杯子。"
THREAD = "座钟停在三点十七分"
NAME = "格雷"


def _qapp():
    return QApplication.instance() or QApplication([])


def _state(scene=SCENE_A, cast=CAST_A, anchor="m1") -> dict:
    return next_state(None, scene=scene, cast=cast, anchor=anchor)


def _v2_state(**kwargs) -> dict:
    base = _state(**kwargs)
    return merge_extraction(
        base,
        {"cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]},
    )


# ---------------------------------------------------------------- 1. 纯函数层
def test_scene_revision_is_stable_and_card_sensitive():
    """指纹 = sha1(scene\\0cast)[:12]：同卡稳定、任一字段变则变、空卡无指纹。"""
    first = scene_revision(SCENE_A, CAST_A)
    assert first == scene_revision(SCENE_A, CAST_A)
    assert len(first) == 12 and first.isalnum()
    assert first != scene_revision(SCENE_A, "另一个角色")
    assert first != scene_revision("另一个场景", CAST_A)
    assert first != scene_revision(CAST_A, SCENE_A)  # 字段错位不能撞同一指纹
    assert scene_revision("", "") == ""
    assert scene_revision("   ", "\n\t") == ""


def test_next_state_needs_a_scene_card_and_keeps_the_same_state_for_the_same_card():
    """没有场景卡 = 没有状态；同一张卡重复推进是幂等的（起点/轮次锚点不漂）。"""
    assert next_state(None, scene="", cast="") == {}
    first = _state()
    assert first["v"] == 1
    assert first["scene_rev"] == scene_revision(SCENE_A, CAST_A)
    assert first["scene"] == SCENE_A
    assert first["anchor"] == "m1"
    assert first["source"] == "scene_switch"
    assert first["started_at"]

    later = next_state(first, scene=SCENE_A, cast=CAST_A, anchor="m9")
    assert later == first, "同一张卡不许重写起点/锚点（会丢掉真实的场景起点）"


def test_next_state_rebuilds_on_card_change_and_drops_the_old_scene():
    """改卡：旧场景一个字都不许留在新状态里，起点与锚点重置。"""
    old = _state()
    rotated = next_state(old, scene="天台，风很大。", cast="", anchor="m7")
    assert rotated["scene_rev"] != old["scene_rev"]
    assert rotated["scene"] == "天台，风很大。"
    assert rotated["anchor"] == "m7"
    assert SCENE_A not in json.dumps(rotated, ensure_ascii=False)
    assert "阿澈" not in json.dumps(rotated, ensure_ascii=False)


def test_clean_state_rejects_malformed_unknown_version_and_oversized():
    """畸形 / 未知版本 / 超限 → 空状态（不截断后假装成功）。"""
    good = _state()
    assert clean_state(good) == good
    for bad in (
        None,
        "字符串",
        ["v", 1],
        {},
        {"v": 3, **{k: v for k, v in good.items() if k != "v"}},
        {"v": True, **{k: v for k, v in good.items() if k != "v"}},
        {"v": 1},  # 没有指纹：认不出是哪一版场景卡
        {**good, "scene_rev": "zzzzzzzzzzzz"},
        {**good, "scene_rev": "x" * 13},
    ):
        assert clean_state(bad) == {}, bad
    # 未知键忽略而不是整块丢弃
    assert clean_state({**good, "whatever": 1}) == good
    # 超限：整块拒绝（v2 ≤600 字符）。字段各自在上限内也可能撞上整块上限——
    # 那时宁可退回旧状态，也不写一份被悄悄截断的"看起来成功"的状态。
    maximal = {
        "v": 2,
        "scene_rev": "0123456789ab",
        "scene": "场" * 60,
        "started_at": "2026-10-24T00:00:00+00:00",
        "anchor": "m" * 32,
        "source": "compact",
        "cast": [{"name": str(i) + "名" * 11, "note": "注" * 20} for i in range(5)],
        "threads": [str(i) + "线" * 39 for i in range(3)],
    }
    assert len(json.dumps(maximal, ensure_ascii=False, sort_keys=True)) > 600
    assert clean_state(maximal) == {}



def test_clean_state_rejects_credential_shaped_text():
    """凭据形态整块丢弃：状态会进 system 并落盘，闸口与记忆闸同源。"""
    good = _state()
    assert clean_state({**good, "scene": "密码是 hunter2hunter2"}) == {}
    v2 = _v2_state()
    leaked = {**v2, "cast": [{"name": "sk-" + "a1B2c3D4e5F6g7H8", "note": ""}]}
    assert clean_state(leaked) == {}
    assert clean_state(good) and clean_state(v2), "普通文本不许被凭据闸误杀"



def test_render_is_bounded_per_version():
    """注入量有界：v1 ≤80 字、v2 ≤400 字（设计稿 §6）。"""
    v1 = render_state(_state(), turns=1)
    assert v1.startswith(STATE_HEADER)
    assert SCENE_A in v1
    assert len(v1) <= V1_RENDER_CAP

    # 满字段 v1（场景卡首行到顶）+ 大轮数：追加段被预算截断，硬上限仍成立
    max_v1 = render_state(
        next_state(None, scene="场" * 200, cast="人" * 200, anchor="m1"), turns=100000)
    assert len(max_v1) <= V1_RENDER_CAP
    assert max_v1.endswith("…")

    v2 = _v2_state()
    text = render_state(v2, turns=2)
    assert NAME in text and THREAD in text
    assert len(text) <= V2_RENDER_CAP
    fat = clean_state({
        "v": 2,
        "scene_rev": "0123456789ab",
        "scene": "场" * 60,
        "cast": [{"name": str(i) + "名" * 11, "note": "注" * 20} for i in range(3)],
        "threads": [str(i) + "线" * 39 for i in range(2)],
    })
    assert fat, "这份内容各字段都在上限内、整块也在 600 字符内，必须被接受"
    assert len(render_state(fat, turns=9999)) <= V2_RENDER_CAP



def test_render_state_empty_state_renders_nothing():
    """空/畸形 → 空串（调用方据此逐字节回旧行为）。"""
    assert render_state(None) == ""
    assert render_state({}) == ""
    assert render_state({"v": 9}) == ""


def test_turns_come_from_the_anchor_not_storage():
    """轮数由 anchor 之后的用户消息现算；锚点不在窗口里 → 不显示轮数。"""
    state = _state(anchor="m1")
    messages = [
        ChatMessage("user", "一", message_id="m1"),
        ChatMessage("assistant", "回复一", message_id="m2"),
        ChatMessage("user", "二", message_id="m3"),
    ]
    assert turns_since(state, messages) == 2, "锚点那条是第一轮，之后每多一条用户消息 +1"
    assert turns_since(_state(anchor="gone"), messages) is None
    assert turns_since(_state(anchor=""), messages) is None
    assert turns_since(state, []) is None


def test_guard_fragments_carry_the_v2_cast_names():
    """状态里的在场人物姓名进严格 guard；v1（无人物）为空。"""
    assert guard_fragments(_state()) == ()
    assert guard_fragments(None) == ()
    assert guard_fragments(_v2_state()) == (NAME,)


def test_merge_extraction_keeps_the_scene_identity_and_rejects_junk():
    """v2 只加 cast/threads：场景身份/起点/锚点原样保留；畸形 → 空（保留旧状态）。"""
    base = _state()
    merged = _v2_state()
    assert merged["v"] == 2
    for key in ("scene_rev", "scene", "started_at", "anchor"):
        assert merged[key] == base[key], key
    assert merged["cast"] == [{"name": NAME, "note": "总在擦杯子"}]
    assert merged["threads"] == [THREAD]
    assert merged["source"] == "compact"

    assert merge_extraction(base, {}) == {}
    assert merge_extraction(base, None) == {}
    assert merge_extraction({}, {"cast": [{"name": NAME, "note": ""}]}) == {}
    # 越界：整块拒绝（不写半截）
    huge = merge_extraction(
        next_state(None, scene="场" * 200, cast="", anchor="m1"),
        {
            "cast": [{"name": f"名{i}" + "字" * 40, "note": "注" * 40} for i in range(9)],
            "threads": ["线" * 200 for _ in range(9)],
        },
    )
    assert huge == {}


# ---------------------------------------------------------------- 2. 会话存储
def test_session_round_trips_roleplay_and_omits_it_when_empty():
    """`roleplay` 与 `summary` 平级：空不落盘，非空原样往返。"""
    session = ChatSession.create("c", "p", "system")
    assert "roleplay" not in session.to_dict()
    session.roleplay = _state()
    payload = session.to_dict()
    assert payload["roleplay"] == _state()
    assert ChatSession.from_dict(payload).roleplay == _state()


def test_legacy_session_file_without_roleplay_key_loads(tmp_path):
    """旧会话（4.5.0 之前写下的 JSON）照旧读得出来，roleplay 为空。"""
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "老消息"))
    assert store.save(session) and store.flush()
    path = store._path("shenshen", session.session_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("roleplay", None)
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    loaded = store.load(session.session_id, "shenshen")
    assert loaded is not None
    assert loaded.roleplay == {}
    assert [m.content for m in loaded.messages] == ["老消息"]


@pytest.mark.parametrize(
    "payload",
    [
        "字符串",
        {"v": 99, "scene_rev": "0123456789ab"},
        {"v": 1},
        {"v": 1, "scene_rev": "0123456789ab", "scene": "sk-" + "a1B2c3D4e5F6g7H8"},
    ],
)
def test_malformed_roleplay_in_the_file_loads_as_empty(tmp_path, payload):
    """文件里被手改成畸形/未知版本/凭据形态：降级为空，绝不抛。"""
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    assert store.save(session) and store.flush()
    path = store._path("shenshen", session.session_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["roleplay"] = payload
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    loaded = store.load(session.session_id, "shenshen")
    assert loaded is not None and loaded.roleplay == {}


def test_save_roleplay_only_touches_the_roleplay_key(tmp_path):
    """只写 `roleplay` 一个键：别人刚落盘的摘要与消息不被本窗的旧快照覆盖。"""
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "第一条", message_id="m1"))
    assert store.save(session) and store.flush()

    # 盘上先有一份"外部"摘要与一条"外部"消息（模拟后台压缩 + 另一前端追加）
    fresh = store.load(session.session_id, "shenshen")
    fresh.summary = {"text": "外部摘要", "covered": [], "updated_at": "2026-10-24T00:00:00+00:00"}
    fresh.messages.append(ChatMessage("assistant", "外部回复", message_id="m2"))
    assert store.save(fresh) and store.flush()

    # 本窗手里的旧快照（只有 m1、没有摘要）只更新扮演状态
    assert store.save_roleplay(session, _state())
    assert store.flush()
    reloaded = store.load(session.session_id, "shenshen")
    assert reloaded.summary["text"] == "外部摘要"
    assert [m.message_id for m in reloaded.messages] == ["m1", "m2"]
    assert reloaded.roleplay == _state()


def test_deleting_a_session_leaves_no_roleplay_residue(tmp_path):
    """状态随会话 JSON 一起消失：没有 sidecar、没有孤儿。"""

    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "你好"))
    session.roleplay = _state()
    assert store.save(session) and store.flush()
    folder = store.root / "shenshen"
    assert {p.name for p in folder.iterdir()} == {
        f"{session.session_id}.json", f"{session.session_id}.meta"}

    assert store.delete(session) and store.flush()
    assert store.load(session.session_id, "shenshen") is None
    assert list(folder.iterdir()) == []


# ---------------------------------------------------------------- 3. prompt 注入
def _system(**kwargs) -> str:
    kwargs.setdefault("role_prompt", "你是测试角色。")
    kwargs.setdefault("roleplay_enabled", True)
    kwargs.setdefault("roleplay_scene", SCENE_A)
    kwargs.setdefault("roleplay_cast", CAST_A)
    history = kwargs.pop("history", [])
    return PromptBuilder().build_messages(
        ChatSettings(), "test-character", history, "你好", **kwargs
    )[0]["content"]


def test_no_state_output_is_byte_identical_to_the_baseline():
    """无状态 / 空状态 / 畸形状态：system 与旧行为逐字节相同。"""
    baseline = _system()
    for state in (None, {}, {"v": 9}, "垃圾", {"v": 1, "scene_rev": "0123456789ab"}):
        assert _system(roleplay_state=state) == baseline, state
    # 扮演关闭时状态也不注入（逐字节等于关闭态的旧输出）
    off = _system(roleplay_enabled=False, roleplay_scene="", roleplay_cast="")
    assert _system(
        roleplay_enabled=False, roleplay_scene="", roleplay_cast="",
        roleplay_state=_state(),
    ) == off


def test_state_sits_between_the_scene_card_and_the_memory_and_the_time_block_stays_last():
    """段序：人设 → 引导/场景卡 → **状态** → 记忆 → 摘要 → 时间块（最后）。"""
    state = _v2_state()
    history = [ChatMessage("user", "上一句", message_id="m0")]
    system = _system(
        roleplay_state=state,
        memory_text="【关于用户的记忆】\n我不吃辣",
        summary_text="【前情提要】\n前情",
        history=history,
    )
    card = system.index("【场景卡】")
    block = system.index(STATE_HEADER)
    memory = system.index("【关于用户的记忆】")
    summary = system.index("【前情提要】")
    clock = system.index("【时间信息】")
    assert card < block < memory < summary < clock
    # 时间块必须仍是最后一段（它是每分钟都变的前缀缓存分界）
    assert system.rindex("【时间信息】") == clock
    assert system[clock:].count("\n\n") == 0
    assert NAME in system and THREAD in system


def test_scene_change_never_leaks_the_old_scene_into_the_prompt():
    """改卡后旧场景不泄露：状态段只写当前这一版。"""
    system = _system(
        roleplay_scene="天台，风很大。", roleplay_cast="",
        roleplay_state=next_state(None, scene="天台，风很大。", cast=""),
    )
    assert "天台，风很大。" in system
    assert SCENE_A not in system and "阿澈" not in system


# ---------------------------------------------------------------- 4. 硬红线
def test_state_never_reaches_the_planner_or_the_tool_surface(tmp_path):
    """状态与场景卡正文不进 AgentRuntime、planner prompt、工具 schema/结果。"""
    from dataclasses import asdict

    from pet.chat.agent_tools import agent_registry, build_agent_runtime, planner_prompt
    from pet.chat.providers import _recent_dialogue
    from pet.config import Config

    state = _v2_state()
    messages = PromptBuilder().build_messages(
        ChatSettings(), "test-character", [], "你好",
        role_prompt="你是测试角色。", roleplay_enabled=True,
        roleplay_scene=SCENE_A, roleplay_cast=CAST_A, roleplay_state=state,
    )
    assert STATE_HEADER in messages[0]["content"]

    config = Config(tmp_path)
    config.set("chat_agent_fs_roots", str(tmp_path))
    runtime = build_agent_runtime(
        config, "shenshen", status_guard=(SCENE_A, CAST_A))
    assert runtime is not None
    registry = agent_registry(runtime)
    planner = planner_prompt(registry)
    dialogue = _recent_dialogue(messages)

    surface = json.dumps(
        {
            "runtime": {k: str(v) for k, v in asdict(runtime).items()},
            "planner": planner,
            "dialogue": dialogue,
            "schemas": registry.schemas(),
        },
        ensure_ascii=False,
        default=str,
    )
    for marker in (STATE_HEADER, THREAD, "在场人物：", "未收束线索", "本场第"):
        assert marker not in surface, marker
    # planner 只取最近 user/assistant 正文：system（含状态）一个字都不进
    assert [m["role"] for m in dialogue] == ["user"]
    assert all("【" not in m["content"] for m in dialogue)


# ---------------------------------------------------------------- 5. 播报 guard
def test_a_broadcast_line_with_a_state_name_is_dropped():
    """状态人物姓名进严格档：播报里出现即退回中性行。"""
    from pet.chat.agent_progress import validate_public_status

    strict = guard_fragments(_v2_state())
    assert strict == (NAME,)
    assert validate_public_status(f"{NAME}把杯子擦得更用力了", guard_strict=strict) == ""
    # 松档（场景卡那 4 字阈值）对**多段人物卡里的短姓名**是失效的：整串匹配不到、
    # 拆开的 2 字片段又不够长——这正是严格档存在的理由
    card = (f"{NAME}，小满",)
    leaked = f"{NAME}把杯子擦得更用力了"
    assert validate_public_status(leaked, guard=card) == leaked, "松档放行 = 真名上播报"
    assert validate_public_status(leaked, guard_strict=card) == ""
    assert validate_public_status(
        "正在读文件", guard_strict=strict) == "正在读文件"



# ---------------------------------------------------------------- 6. v2 压缩
def _messages(count: int) -> list[ChatMessage]:
    return [
        ChatMessage("user" if i % 2 else "assistant", f"第{i}条", message_id=f"m{i}")
        for i in range(1, count + 1)
    ]


def test_summary_request_asks_for_a_state_block_only_when_state_exists():
    """请求形状：没有状态时逐字节等于旧请求；有状态时只追加一段说明。"""
    to_summarize = _messages(4)
    plain = build_summary_request("旧摘要", to_summarize)
    assert plain[0]["content"] == SUMMARY_PROMPT
    assert build_summary_request("旧摘要", to_summarize, roleplay=False) == plain

    with_state = build_summary_request("旧摘要", to_summarize, roleplay=True)
    assert with_state[0]["content"].startswith(SUMMARY_PROMPT)
    assert with_state[0]["content"] != SUMMARY_PROMPT
    assert "【状态】" in with_state[0]["content"]
    assert with_state[1] == plain[1], "待摘要对话一个字都不许变"



def _compaction_config(tmp_path):
    from pet.config import Config

    cfg = Config(tmp_path)
    cfg.set("chat_compact_trigger_messages", 20)
    cfg.set("chat_compact_keep_recent", 4)
    return cfg


def _run_compaction(cfg, store, session, reply, captured: dict):
    import threading

    from pet.chat.compaction import schedule_compaction

    done = threading.Event()

    class _Provider:
        def _complete_json(self, payload, provider_config, response_holder):
            captured.setdefault("requests", []).append(payload)
            return {"content": reply}

    def _on_summary(session_id, summary, session_updated_at):
        captured["summary"] = summary
        captured["session_updated_at"] = session_updated_at
        done.set()

    scheduled = schedule_compaction(
        config=cfg, store=store, session_id=session.session_id,
        character_id="shenshen", messages=session.messages, covered_ids=(),
        prev_summary="", provider=_Provider(),
        provider_config=cfg.chat_settings().active_config, on_summary=_on_summary,
    )
    assert scheduled is True
    assert done.wait(20), "后台压缩未在时限内完成"


def test_compaction_writes_summary_and_state_in_one_save(tmp_path):
    """v2：同一次压缩、同一把锁、**一次** save 同时写 summary 与 roleplay。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.roleplay = _state()
    assert store.save(session) and store.flush()

    saves: list[int] = []
    original = store.save

    def counting_save(target):
        saves.append(1)
        return original(target)

    store.save = counting_save
    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            "本场摘要正文\n【状态】\n"
            f"在场人物：{NAME}：总在擦杯子\n"
            f"未收束线索：{THREAD}",
            captured,
        )
    finally:
        store.save = original
        store.flush(timeout=20)

    assert len(saves) == 1, f"压缩写了 {len(saves)} 次（要求一次原子 save）"
    assert "【状态】" not in captured["summary"]["text"]
    assert captured["summary"]["text"] == "本场摘要正文"

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "本场摘要正文"
    state = fresh.roleplay
    assert state["v"] == 2
    assert state["scene_rev"] == _state()["scene_rev"], "场景身份不许被摘要改写"
    assert state["cast"] == [{"name": NAME, "note": "总在擦杯子"}]
    assert state["threads"] == [THREAD]
    assert len(render_state(state)) <= V2_RENDER_CAP


@pytest.mark.parametrize(
    "reply",
    [
        "只有摘要，没有状态段",
        "摘要\n【状态】\n在场人物：\n未收束线索：",
        "摘要\n【状态】\n这行不是状态格式",
    ],
)
def test_malformed_state_block_keeps_the_old_state(tmp_path, reply):
    """解析失败/空块：保留旧状态、不写盘（只有 summary 落盘）。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.roleplay = _state()
    assert store.save(session) and store.flush()

    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, reply, captured)
    finally:
        store.flush(timeout=20)

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"].startswith("摘要") or fresh.summary["text"]
    assert fresh.roleplay == _state(), "畸形状态块必须保留旧状态"


def test_compaction_without_a_roleplay_session_keeps_the_old_request(tmp_path):
    """没有扮演状态：请求逐字节等于旧行为，且不写 roleplay。"""
    from pet.chat.compaction import SUMMARY_PROMPT
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    assert store.save(session) and store.flush()

    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "摘要正文\n【状态】\n在场人物：A：b", captured)
    finally:
        store.flush(timeout=20)

    assert captured["requests"][0]["messages"][0]["content"] == SUMMARY_PROMPT
    fresh = store.load(session.session_id, "shenshen")
    # 请求没要状态段，但模型自己写了也照样切掉（摘要会被注入 system）
    assert fresh.summary["text"] == "摘要正文"
    assert fresh.roleplay == {}


# ---------------------------------------------------------------- 7. 三面接线
def _enable_roleplay(config, scene=SCENE_A, cast=CAST_A) -> None:
    config.set("roleplay_enabled", True)
    config.set("roleplay_scene", scene)
    config.set("roleplay_cast", cast)


def test_modern_window_syncs_the_state_and_persists_it_with_the_message(tmp_path, monkeypatch):
    """现代窗：装配口算指纹 → 状态随既有一条消息落盘 → 下一轮注入。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    monkeypatch.setattr(window.service, "send", lambda *a, **k: sent.append(a))
    try:
        window.input.setPlainText("你好")
        window.send_message()
        assert len(sent) == 1
        system = sent[0][0][0]["content"]
        assert STATE_HEADER in system and SCENE_A in system
        # 状态随这一轮既有的消息保存落盘（不新增写盘通道）
        assert window.store.flush(timeout=10)
        reloaded = window.store.load(window.session.session_id, "shenshen")
        assert reloaded.roleplay["scene_rev"] == scene_revision(SCENE_A, CAST_A)
        assert reloaded.roleplay["anchor"] == window.session.messages[-1].message_id

        # 同一张卡第二轮：状态不重写（起点/锚点不漂）
        window.input.setPlainText("继续")
        window.send_message()
        again = window.store.load(window.session.session_id, "shenshen")
        assert again.roleplay["started_at"] == reloaded.roleplay["started_at"]

        # 改卡：旧场景不进 prompt、状态就地重建
        config.set("roleplay_scene", "天台，风很大。")
        window.input.setPlainText("换个地方")
        window.send_message()
        third = sent[2][0][0]["content"]
        assert "天台，风很大。" in third
        assert SCENE_A not in third
        assert window.store.flush(timeout=10)
        rotated = window.store.load(window.session.session_id, "shenshen")
        assert rotated.roleplay["scene"] == "天台，风很大。"
        assert rotated.roleplay["scene_rev"] != reloaded.roleplay["scene_rev"]
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_modern_window_puts_state_names_into_the_strict_guard(tmp_path, monkeypatch):
    """播报严格 guard 接在同一个装配口：状态人物姓名一出现就退回中性播报。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config, cast="")
    window = ChatWindow(config, "shenshen")
    window.session.roleplay = _v2_state(scene=SCENE_A, cast="")
    assert window.store.save(window.session) and window.store.flush(timeout=10)
    seen: list = []

    def fake_send(messages, provider_config, request_id=None):
        seen.append(provider_config)
        return request_id or "r"

    monkeypatch.setattr(window.service, "send", fake_send)
    try:
        window.input.setPlainText("你好")
        window.send_message()
        assert seen
        assert NAME in seen[0].agent_status_guard_strict
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_turning_roleplay_off_freezes_the_state_and_stops_injecting(tmp_path, monkeypatch):
    """关掉扮演：不注入、不清状态——再打开同一张卡，故事接着演。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    monkeypatch.setattr(window.service, "send", lambda *a, **k: sent.append(a))
    try:
        window.input.setPlainText("你好")
        window.send_message()
        assert STATE_HEADER in sent[0][0][0]["content"]
        assert window.store.flush(timeout=10)
        stored = window.store.load(window.session.session_id, "shenshen").roleplay
        assert stored

        config.set("roleplay_enabled", False)
        window.input.setPlainText("先不演了")
        window.send_message()
        assert STATE_HEADER not in sent[1][0][0]["content"]
        assert window.store.flush(timeout=10)
        assert window.store.load(
            window.session.session_id, "shenshen").roleplay == stored, "关掉扮演不许清状态"

        config.set("roleplay_enabled", True)
        window.input.setPlainText("接着来")
        window.send_message()
        assert STATE_HEADER in sent[2][0][0]["content"]
        assert window.store.flush(timeout=10)
        resumed = window.store.load(window.session.session_id, "shenshen").roleplay
        assert resumed["started_at"] == stored["started_at"], "同一张卡不该重开一场"
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_classic_window_syncs_the_state_and_persists_it(tmp_path, monkeypatch):
    """经典窗：同一个 seam，状态落盘且注入（不许出现第二套行为）。"""
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = LegacyChatWindow(config, "shenshen")
    sent: list = []
    seen: list = []

    def fake_send(messages, provider_config, request_id=None):
        sent.append(messages)
        seen.append(provider_config)
        return request_id or "r"

    monkeypatch.setattr(window.service, "send", fake_send)
    try:
        window._begin_generation("你好")
        assert STATE_HEADER in sent[0][0]["content"]
        assert window.store.flush(timeout=10)
        reloaded = window.store.load(window.session.session_id, "shenshen")
        assert reloaded.roleplay["scene_rev"] == scene_revision(SCENE_A, CAST_A)

        # 严格 guard 与状态同名人物
        window.session.roleplay = _v2_state()
        window._begin_generation("再来")
        assert NAME in seen[-1].agent_status_guard_strict
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_quick_chat_syncs_the_state_and_persists_it(tmp_path, monkeypatch):
    """快捷气泡：按现有能力接（无 agent 运行环境 → 无播报档），状态照样落盘/注入。"""
    from pet.config import Config
    from pet.quick_chat import QuickChatBubble

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    bubble = QuickChatBubble(config)
    sent: list = []
    monkeypatch.setattr(
        bubble.service, "send",
        lambda messages, provider_config, **k: sent.append((messages, provider_config)),
    )
    try:
        bubble.input.setText("你好")
        bubble._send()
        assert STATE_HEADER in sent[0][0][0]["content"]
        assert bubble.store.flush(timeout=10)
        reloaded = bubble.store.load(bubble.session.session_id, "shenshen")
        assert reloaded.roleplay["scene_rev"] == scene_revision(SCENE_A, CAST_A)
        # 快捷气泡不装配 agent 运行环境（现状如此）⇒ 没有播报面可以泄
        assert getattr(sent[0][1], "agent", None) is None
    finally:
        bubble.close()
        _qapp().processEvents()


# ---------------------------------------------------------------- 8. seam 自身
def test_sync_session_reports_change_without_touching_disk():
    """`sync_session` 只改内存并如实报告变化（落盘由调用方既有的保存完成）。"""

    class _Session:
        roleplay: dict = {}

    session = _Session()
    state, changed = sync_session(session, scene=SCENE_A, cast=CAST_A, anchor="m1")
    assert changed is True and session.roleplay == state
    again, changed_again = sync_session(
        session, scene=SCENE_A, cast=CAST_A, anchor="m1")
    assert again == state and changed_again is False
    cleared, cleared_changed = sync_session(session, scene="", cast="")
    assert cleared == {} and cleared_changed is True and session.roleplay == {}


def test_build_summary_request_import_is_available():
    """（放在最后：`build_summary_request` 的公开签名仍可只用两个位置参数调用）"""
    request = build_summary_request("", [ChatMessage("user", "hi", message_id="m1")])
    assert len(request) == 2 and request[1]["role"] == "user"
