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
from datetime import datetime

import pytest
from PySide6.QtWidgets import QApplication

from tests.helpers.chat_transport import record_requests, send_and_wait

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
    thread_fragments,
    turns_since,
)

SCENE_A = "雨夜的便利店，灯管忽明忽暗。"
CAST_A = "店员阿澈：总在擦同一个杯子。"
THREAD = "座钟停在三点十七分"
NAME = "格雷"


def _qapp():
    return QApplication.instance() or QApplication([])


def _auto_confirm_clear(monkeypatch, chat_widgets):
    """替用户点「清空该对话」：`clear_session` 现在先弹确认框。

    本文件测的是**清空之后的状态机**（锚点重绑、压缩恢复），不是确认面本身——确认面
    由 `tests/test_chat_clear_confirm.py` 用真按钮真模态框钉住。与 #447 给
    `test_legacy_delete_current_session_calls_reset` 打的同一个桩：只替用户作答，
    断言一行没改。
    """
    from PySide6.QtWidgets import QDialog

    monkeypatch.setattr(
        chat_widgets.DeleteConversationDialog, "exec",
        lambda _dialog: QDialog.DialogCode.Accepted,
    )


def _state(scene=SCENE_A, cast=CAST_A, anchor="m1") -> dict:
    return next_state(None, scene=scene, cast=cast, anchor=anchor)


def _scene_identity(state) -> dict:
    """状态里"是哪一版场景卡 + 锚点在哪"的部分（去掉 `started_at` 这类时钟字段）。

    用例里比较 `_state()` **全等**会跨秒失败：`started_at` 写的是"现在"，而盘上那份是
    上一秒写的——那是时钟边界抖动，不是产品行为。身份字段的比较才是这些用例的本意。
    """
    keys = ("v", "scene_rev", "scene", "source")
    current = state if isinstance(state, dict) else {}
    return {key: current[key] for key in keys if key in current}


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


def test_guard_fragments_carry_the_v2_cast_names_and_threads():
    """人物姓名进严格档、未收束线索进宽松档；v1（无 v2 字段）两档都为空。"""
    assert guard_fragments(_state()) == () and thread_fragments(_state()) == ()
    assert guard_fragments(None) == () and thread_fragments(None) == ()
    assert guard_fragments(_v2_state()) == (NAME,)
    assert thread_fragments(_v2_state()) == (THREAD,)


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
    assert _scene_identity(reloaded.roleplay) == _scene_identity(_state())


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
#: 本文件所有 `_system()` 构建共用的**一个**时刻。
#: `pet/chat/prompt.py::build_messages` 里是 `now=(now or datetime.now().astimezone())`，时间块分辨率
#: `%H:%M`（`:86`）⇒ "没有状态时输出逐字节不变"这类断言会被跨分钟边界搅成假红
#: （实测：污染下 1 条 baseline + 6 条对照，任意一次跨分钟即红）。
NOW = datetime(2026, 10, 31, 12, 0, tzinfo=datetime.now().astimezone().tzinfo)


def _system(**kwargs) -> str:
    kwargs.setdefault("role_prompt", "你是测试角色。")
    kwargs.setdefault("roleplay_enabled", True)
    kwargs.setdefault("roleplay_scene", SCENE_A)
    kwargs.setdefault("roleplay_cast", CAST_A)
    kwargs.setdefault("now", NOW)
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
def _runtime_fields(runtime) -> dict:
    """把 AgentRuntime 的字段摊成文本（**不用 `dataclasses.asdict`**）。

    4.5.0 起执行开关默认开，`AgentRuntime.exec_coordinator` 会挂上一个真实的协调器：
    `asdict` 会深拷贝它（`copy.deepcopy` 撞上带锁的对象直接 TypeError）。这里要的只是
    "字段值里有没有出现状态正文"，按字段逐个 `str()` 就够，也不改动产品代码。
    """
    from dataclasses import fields

    return {field.name: str(getattr(runtime, field.name)) for field in fields(runtime)}


def test_state_never_reaches_the_planner_or_the_tool_surface(tmp_path):
    """状态与场景卡正文不进 AgentRuntime、planner prompt、工具 schema/结果。"""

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
            "runtime": _runtime_fields(runtime),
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
    # 线索同样是私密剧情：走**宽松**档，整串命中不看长度（缺陷 6 的裁决）
    loose = thread_fragments(_v2_state())
    assert loose == (THREAD,)
    assert validate_public_status(f"顺手提了一句{THREAD}", guard=loose) == ""
    # 严格档不接线索：它是句子，拆出的通用短词会把正常播报一起杀光
    assert validate_public_status(f"顺手提了一句{THREAD}", guard_strict=strict) != ""
    # 松档（场景卡那 4 字阈值）对**多段人物卡里的短姓名**是失效的：整串匹配不到、
    # 拆开的 2 字片段又不够长——这正是严格档存在的理由
    card = (f"{NAME}，小满",)
    leaked = f"{NAME}把杯子擦得更用力了"
    assert validate_public_status(leaked, guard=card) == leaked, "松档放行 = 真名上播报"
    assert validate_public_status(leaked, guard_strict=card) == ""
    assert validate_public_status(
        "正在读文件", guard_strict=strict) == "正在读文件"
    assert validate_public_status(
        "杯子擦得挺认真", guard_strict=strict) == "杯子擦得挺认真", "不许把正常播报一起杀掉"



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


def _run_compaction(cfg, store, session, reply, captured: dict, *, during=None,
                    scene_anchor="", messages=None, prev_summary="", covered_ids=(),
                    prev_summary_dropped=False, roleplay_active=True, expect_identity=("", "")):
    import threading

    from pet.chat.compaction import schedule_compaction

    done = threading.Event()

    class _Provider:
        def _complete_json(self, payload, provider_config, response_holder):
            captured.setdefault("requests", []).append(payload)
            if during is not None:
                # 模拟“压缩请求在途时另一个写者动了盘上的状态”（换卡 / 另一前端清空）
                during()
            return {"content": reply}

    def _on_summary(session_id, summary, session_updated_at):
        captured["summary"] = summary
        captured["session_updated_at"] = session_updated_at
        done.set()

    scheduled = schedule_compaction(
        config=cfg, store=store, session_id=session.session_id,
        character_id="shenshen",
        messages=session.messages if messages is None else messages,
        covered_ids=covered_ids,
        prev_summary=prev_summary, provider=_Provider(),
        provider_config=cfg.chat_settings().active_config, on_summary=_on_summary,
        scene_anchor=scene_anchor,
        prev_summary_dropped=prev_summary_dropped,
        roleplay_active=roleplay_active,
        expect_identity=expect_identity,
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
        # 字段缺失 / 解析失败 ≠ 字段显式为空的语义在下面
        # `test_compaction_with_explicit_empty_fields_clears_the_old_state` 单独钉住。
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
    assert _scene_identity(fresh.roleplay) == _scene_identity(_state()), "畸形状态块必须保留旧状态"
    assert "cast" not in fresh.roleplay and "threads" not in fresh.roleplay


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
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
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
        send_and_wait(window, window.send_message)
        again = window.store.load(window.session.session_id, "shenshen")
        assert again.roleplay["started_at"] == reloaded.roleplay["started_at"]

        # 改卡：旧场景不进 prompt、状态就地重建
        config.set("roleplay_scene", "天台，风很大。")
        window.input.setPlainText("换个地方")
        send_and_wait(window, window.send_message)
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
    seen: list = []

    def fake_send(messages, provider_config):
        seen.append(provider_config)

    record_requests(monkeypatch, window, fake_send)
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert seen
        assert window.store.flush(timeout=10)
        # 压缩产出 v2（与真实状态同一场：锚点就是本场第一条消息）。第三轮缺陷 B 之后
        # 锚点不在会话消息里的状态会被当成新的一场重建，所以这里不能再手塞一个假锚点。
        live = window.store.load(window.session.session_id, "shenshen")
        assert live.roleplay.get("anchor") == window.session.messages[-1].message_id
        live.roleplay = merge_extraction(live.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert window.store.save(live) and window.store.flush(timeout=10)

        window.input.setPlainText("第二句")
        send_and_wait(window, window.send_message)
        assert len(seen) == 2
        # 4.5.0 助手分离：AI 对话不再构造 AgentRuntime（现实工具搬到肥鱼助手），
        # 于是**没有播报面**，场景卡/人物卡的"禁播片段"也无处可传。
        # 不变量从"姓名进严格 guard"变成"运行环境整个不存在"：
        assert seen[1].agent is None
        assert getattr(seen[1], "agent_status_guard_strict", ()) == ()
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
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert STATE_HEADER in sent[0][0][0]["content"]
        assert window.store.flush(timeout=10)
        stored = window.store.load(window.session.session_id, "shenshen").roleplay
        assert stored

        config.set("roleplay_enabled", False)
        window.input.setPlainText("先不演了")
        send_and_wait(window, window.send_message)
        assert STATE_HEADER not in sent[1][0][0]["content"]
        assert window.store.flush(timeout=10)
        assert window.store.load(
            window.session.session_id, "shenshen").roleplay == stored, "关掉扮演不许清状态"

        config.set("roleplay_enabled", True)
        window.input.setPlainText("接着来")
        send_and_wait(window, window.send_message)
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

    def fake_send(messages, provider_config):
        sent.append(messages)
        seen.append(provider_config)

    record_requests(monkeypatch, window, fake_send)
    try:
        send_and_wait(window, lambda: window._begin_generation("你好"))
        assert STATE_HEADER in sent[0][0]["content"]
        assert window.store.flush(timeout=10)
        reloaded = window.store.load(window.session.session_id, "shenshen")
        assert reloaded.roleplay["scene_rev"] == scene_revision(SCENE_A, CAST_A)

        # 严格 guard 与状态同名人物（状态来自压缩 ⇒ 盘上与内存都是 v2）
        window.session.roleplay = _v2_state()
        assert window.store.save(window.session) and window.store.flush(timeout=10)
        send_and_wait(window, lambda: window._begin_generation("再来"))
        # 4.5.0：对话面不再有 agent 运行环境 ⇒ 没有播报档可传（见现代窗同款说明）
        assert seen[-1].agent is None
        assert getattr(seen[-1], "agent_status_guard_strict", ()) == ()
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
    record_requests(monkeypatch, bubble, lambda messages, provider_config: sent.append((messages, provider_config)),
    )
    try:
        bubble.input.setText("你好")
        send_and_wait(bubble, bubble._send)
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


# ---------------------------------------------------------------- 9. 复核缺陷回归
# 三路盲审确认的六条缺陷，每条一个（或一组）用例；每条都先红后绿。

# ---- 缺陷 1：压缩结果重试后被旧状态覆盖 --------------------------------
def test_save_absorbing_keeps_a_fresher_state_written_by_compaction(tmp_path):
    """压缩刚落盘的 v2 不许被「本窗手里的旧快照」整份保存冲回 v1。

    复现路径（盲审缺陷 1）：现代窗持 v1 → 后台压缩成功写入 v2（cast/threads）
    → 回答失败/被停止 → 重试走 ``_begin_generation``：``sync_session`` 保留旧 v1，
    随后 ``save_absorbing`` 只吸收消息、不回读 roleplay，整份 save 把盘上 v2 冲掉。
    """
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "第一条", message_id="m1"))
    session.roleplay = _state()
    assert store.save(session) and store.flush(timeout=20)

    # 另一个写者（后台压缩线程）在同一场戏里把状态推进到 v2 并与摘要一次落盘
    fresh = store.load(session.session_id, "shenshen")
    fresh.summary = {"text": "压缩摘要", "covered": [], "updated_at": "2026-10-24T00:00:00+00:00"}
    fresh.roleplay = merge_extraction(fresh.roleplay, {
        "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
    assert store.save(fresh) and store.flush(timeout=20)

    # 本窗手里的快照还是压缩前的 v1：这次整会话保存不许把它盖回去
    assert session.roleplay.get("v") == 1
    accepted, _absorbed = store.save_absorbing(session)
    assert accepted and store.flush(timeout=20)

    after = store.load(session.session_id, "shenshen")
    assert after.roleplay.get("cast") == [{"name": NAME, "note": "总在擦杯子"}]
    assert after.roleplay.get("threads") == [THREAD]
    assert after.roleplay.get("v") == 2
    assert session.roleplay.get("threads") == [THREAD], "合并结果也要回到内存"


def test_save_absorbing_keeps_the_locally_switched_scene(tmp_path):
    """反方向：本窗刚换卡（新 scene_rev）时，旧盘上状态不许覆盖新场景。"""
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "第一条", message_id="m1"))
    session.roleplay = _state()
    assert store.save(session) and store.flush(timeout=20)

    # 本窗这一轮换了卡、就地重建了状态（还只在内存）
    session.roleplay = next_state(
        session.roleplay, scene="天台，风很大。", cast="", anchor="m2")
    accepted, _absorbed = store.save_absorbing(session)
    assert accepted and store.flush(timeout=20)

    after = store.load(session.session_id, "shenshen")
    assert after.roleplay.get("scene") == "天台，风很大。"
    assert after.roleplay.get("scene_rev") == session.roleplay["scene_rev"]


def test_retry_after_compaction_injects_the_fresh_state_and_keeps_it_on_disk(tmp_path, monkeypatch):
    """现代窗真装配：压缩写盘 → 重试 → 提示词与 guard 用新状态，盘上不被冲回。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []

    def fake_send(messages, provider_config=None):
        sent.append((messages, provider_config))

    record_requests(monkeypatch, window, fake_send)
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert len(sent) == 1
        assert NAME not in sent[0][0][0]["content"], "压缩前不会有 v2 人物"
        assert window.store.flush(timeout=20)
        before = window.store.load(window.session.session_id, "shenshen")
        assert before.roleplay.get("v") == 1

        # 后台压缩成功：摘要与 v2 状态同一次 save 落盘，然后回调进本窗内存
        compacted = window.store.load(window.session.session_id, "shenshen")
        compacted.summary = {
            "text": "本场摘要", "covered": [], "updated_at": "2026-10-24T00:00:00+00:00"}
        compacted.roleplay = merge_extraction(compacted.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert window.store.save(compacted) and window.store.flush(timeout=20)
        window._on_compaction_applied(
            window.session.session_id, compacted.summary, compacted.updated_at)

        # 回答失败 → 重试（重试不经过 append_message，手里就是压缩前的旧快照）
        send_and_wait(window, window.retry_last)
        assert len(sent) == 2
        system = sent[1][0][0]["content"]
        assert NAME in system and THREAD in system, "重试这一轮就该用上压缩产出的状态"
        # 4.5.0：对话侧不再有 agent 运行环境（因此也没有播报 guard）——
        # 这条不变量从"姓名/线索进两档 guard"改成"运行环境整个不存在"。
        assert sent[1][1].agent is None

        after = window.store.load(window.session.session_id, "shenshen")
        assert after.roleplay.get("threads") == [THREAD], "重试不许把盘上 v2 冲回 v1"
        assert after.roleplay.get("v") == 2
        assert window.session.roleplay.get("threads") == [THREAD], "内存也要同步到 v2"
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---- 缺陷 2：压缩状态未绑定场景 ----------------------------------------
def test_compaction_discards_the_extraction_when_the_card_changed_in_flight(tmp_path):
    """换卡为 B 后压缩仍总结 A：抽取结果不许挂到 B 的 scene_rev 上；摘要照常写。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.roleplay = _state()
    assert store.save(session) and store.flush(timeout=20)

    def switch_card():
        live = store.load(session.session_id, "shenshen")
        live.roleplay = next_state(
            live.roleplay, scene="天台，风很大。", cast="", anchor="m22")
        assert store.save(live) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            "本场摘要正文\n【状态】\n"
            f"在场人物：{NAME}：总在擦杯子\n"
            f"未收束线索：{THREAD}",
            captured, during=switch_card,
        )
    finally:
        store.flush(timeout=20)

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "本场摘要正文", "摘要与状态无关，照常写"
    assert fresh.roleplay.get("scene") == "天台，风很大。"
    assert fresh.roleplay.get("scene_rev") == next_state(
        None, scene="天台，风很大。", cast="")["scene_rev"]
    dumped = json.dumps(fresh.roleplay, ensure_ascii=False)
    assert NAME not in dumped and THREAD not in dumped, "A 的 cast/threads 挂到了 B 上"
    assert "cast" not in fresh.roleplay and "threads" not in fresh.roleplay


def test_compaction_does_not_resurrect_a_state_a_concurrent_window_cleared(tmp_path):
    """并发窗口把状态清空（关掉扮演/换到空卡）：迟到的压缩结果不许把它复活。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.roleplay = _state()
    assert store.save(session) and store.flush(timeout=20)

    def clear_state():
        live = store.load(session.session_id, "shenshen")
        live.roleplay = {}
        assert store.save(live) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            f"本场摘要正文\n【状态】\n在场人物：{NAME}：总在擦杯子\n未收束线索：{THREAD}",
            captured, during=clear_state,
        )
    finally:
        store.flush(timeout=20)

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "本场摘要正文"
    assert fresh.roleplay == {}, "迟到的抽取把别人清掉的状态写回来了"


# ---- 缺陷 3：合法空字段不能清除旧值 ------------------------------------
def test_split_summary_response_tells_missing_fields_from_explicitly_empty_ones():
    """字段缺失 → 不带这个键（保留旧值）；字段显式为空 → 带空列表（清空旧值）。"""
    from pet.chat.roleplay_state import split_summary_response

    summary, fields = split_summary_response(
        "摘要正文\n【状态】\n在场人物：\n未收束线索：")
    assert summary == "摘要正文"
    assert fields == {"cast": [], "threads": []}

    _summary, only_cast = split_summary_response(
        "摘要正文\n【状态】\n在场人物：小满：转笔")
    assert only_cast == {"cast": [{"name": "小满", "note": "转笔"}]}, "缺失的线索键不许凭空出现"

    assert split_summary_response("摘要正文")[1] == {}, "没有状态段 = 字段全缺失"
    assert split_summary_response("摘要正文\n【状态】\n这行不是状态格式")[1] == {}


def test_merge_extraction_clears_old_values_for_explicitly_empty_fields():
    """显式空字段清空对应的旧值；字段缺失仍然保留旧值。"""
    base = _v2_state()
    assert base["cast"] and base["threads"]

    cast_cleared = merge_extraction(base, {"cast": []})
    assert "cast" not in cast_cleared and cast_cleared["threads"] == [THREAD]
    threads_cleared = merge_extraction(base, {"threads": []})
    assert "threads" not in threads_cleared and threads_cleared["cast"] == base["cast"]
    both = merge_extraction(base, {"cast": [], "threads": []})
    assert "cast" not in both and "threads" not in both
    assert both["scene_rev"] == base["scene_rev"] and both["v"] == 2

    # 字段缺失（空 dict / None 值）仍然保留旧状态
    assert merge_extraction(base, {}) == {}
    assert merge_extraction(base, {"cast": None, "threads": None}) == {}


def test_compaction_with_explicit_empty_fields_clears_the_old_state(tmp_path):
    """模型按契约给了空字段：旧人物/线索被清掉（不是「保留旧值」）。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.roleplay = _v2_state()
    assert store.save(session) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            "本场摘要正文\n【状态】\n在场人物：\n未收束线索：", captured)
    finally:
        store.flush(timeout=20)

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "本场摘要正文"
    assert "cast" not in fresh.roleplay and "threads" not in fresh.roleplay
    assert fresh.roleplay.get("scene_rev") == _v2_state()["scene_rev"]


# ---- 缺陷 4：轮数少一轮 ------------------------------------------------
def test_turns_count_the_pending_user_message():
    """按真实装配口径：history 不含本轮待答消息，所以它要额外算一轮。"""
    first = _state(anchor="u1")
    # 首轮：锚点就是本轮待答消息（它还在 history 之外）
    assert turns_since(first, [], current_turn_id="u1") == 1
    # 第二轮：history 里只有 u1（和一条回复），本轮是 u2
    history = [
        ChatMessage("user", "一", message_id="u1"),
        ChatMessage("assistant", "回复一", message_id="a1"),
    ]
    assert turns_since(first, history, current_turn_id="u2") == 2
    history.append(ChatMessage("user", "二", message_id="u2"))
    assert turns_since(first, history, current_turn_id="u3") == 3
    # 锚点被裁掉/被摘要覆盖：不报假数字（宁可少说一句）
    assert turns_since(_state(anchor="gone"), history, current_turn_id="u9") is None
    assert turns_since(first, history) == 2, "不给待答 id 时行为不变（数窗口里的轮次）"


def test_build_messages_numbers_the_first_and_the_second_turn():
    """真 `build_messages`：首轮 U1 = 第 1 轮，U2 = 第 2 轮。"""
    first = _state(anchor="u1")
    assert "本场第 1 轮" in _system(roleplay_state=first, roleplay_turn_id="u1")
    history = [
        ChatMessage("user", "一", message_id="u1"),
        ChatMessage("assistant", "回复一", message_id="a1"),
    ]
    second = _system(
        roleplay_state=first, roleplay_turn_id="u2", history=history)
    assert "本场第 2 轮" in second
    assert "本场第 1 轮" not in second


def test_modern_window_numbers_turns_in_the_real_assembly(tmp_path, monkeypatch):
    """现代窗真装配：第一条气泡第 1 轮，第二条第 2 轮。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda messages, provider_config=None: sent.append(messages))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert "本场第 1 轮" in sent[0][0]["content"]
        window.input.setPlainText("继续")
        send_and_wait(window, window.send_message)
        assert "本场第 2 轮" in sent[1][0]["content"]
        assert "本场第 1 轮" not in sent[1][0]["content"]
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_classic_window_numbers_turns_in_the_real_assembly(tmp_path, monkeypatch):
    """经典窗真装配：同一条口径（不许出现第二套行为）。"""
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = LegacyChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda messages, provider_config=None: sent.append(messages))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert "本场第 1 轮" in sent[0][0]["content"]
        window.input.setPlainText("继续")
        send_and_wait(window, window.send_message)
        assert "本场第 2 轮" in sent[1][0]["content"]
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_quick_chat_numbers_turns_in_the_real_assembly(tmp_path, monkeypatch):
    """快捷气泡真装配：同一条口径。"""
    from pet.config import Config
    from pet.quick_chat import QuickChatBubble

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    bubble = QuickChatBubble(config)
    sent: list = []
    record_requests(monkeypatch, bubble, lambda messages, provider_config=None: sent.append(messages))
    try:
        bubble.input.setText("你好")
        send_and_wait(bubble, bubble._send)
        assert "本场第 1 轮" in sent[0][0]["content"]
        bubble.input.setText("继续")
        send_and_wait(bubble, bubble._send)
        assert "本场第 2 轮" in sent[1][0]["content"]
    finally:
        bubble.close()
        _qapp().processEvents()


# ---- 缺陷 5：文档口径（runtime 里确实有 guard 形态）----------------------
def test_the_runtime_only_holds_the_guard_not_the_roleplay_state(tmp_path):
    """`AgentRuntime.status_guard` **确实**持有场景卡/人物卡原文——但只作禁播片段。

    这是把「绝不进 AgentRuntime」改成准确表述之后的机器化口径：guard 之外的
    runtime 字段、planner prompt、工具 schema、最近对话里都不许出现状态内容。
    """
    from pet.chat.agent_tools import agent_registry, build_agent_runtime, planner_prompt
    from pet.chat.providers import _recent_dialogue
    from pet.config import Config

    state = _v2_state()
    messages = PromptBuilder().build_messages(
        ChatSettings(), "test-character", [], "你好",
        role_prompt="你是测试角色。", roleplay_enabled=True,
        roleplay_scene=SCENE_A, roleplay_cast=CAST_A, roleplay_state=state,
    )
    config = Config(tmp_path)
    runtime = build_agent_runtime(config, "shenshen", status_guard=(SCENE_A, CAST_A))
    assert runtime is not None
    # ① guard 形态：场景卡/人物卡原文只在这一档里
    assert runtime.status_guard == (SCENE_A, CAST_A)
    dumped = _runtime_fields(runtime)
    assert SCENE_A in dumped["status_guard"] and CAST_A in dumped["status_guard"]
    others = {k: v for k, v in dumped.items() if k != "status_guard"}
    for text in (SCENE_A, CAST_A, NAME, THREAD, STATE_HEADER):
        assert all(text not in value for value in others.values()), (text, others)
    # ② 状态块的一个字节都不进工具面
    registry = agent_registry(runtime)
    surface = json.dumps(
        {"planner": planner_prompt(registry), "schemas": registry.schemas(),
         "dialogue": _recent_dialogue(messages)},
        ensure_ascii=False, default=str)
    for marker in (STATE_HEADER, NAME, THREAD, "本场第", "在场：", "线索："):
        assert marker not in surface, marker


def test_the_window_never_hands_the_card_to_an_agent_runtime(tmp_path, monkeypatch):
    """真装配：4.5.0 起**根本没有 agent 运行环境**可传（AI 对话不再是工具消费者）。

    原始不变量是"场景卡/人物卡只作为禁播片段进 runtime，扮演状态块一个字节都不进"。
    工具面搬到肥鱼助手之后，那条路径在对话里不存在了；这个用例改钉新的、可证伪的
    不变量：**对话一侧既不构造运行环境，也不写播报 guard**，而扮演状态照样在
    system 里（说明取舍没有把对话侧的扮演能力一起带走）。
    """
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    seen: list = []
    record_requests(monkeypatch, window, lambda messages, provider_config=None: seen.append(
            (messages, provider_config)) or "r")
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        messages, provider_config = seen[0]
        assert provider_config.agent is None, "AI 对话不再构造 AgentRuntime"
        assert getattr(provider_config, "agent_status_guard_strict", ()) == ()
        system = messages[0]["content"]
        assert STATE_HEADER in system, "扮演状态仍然注入（对话侧扮演能力不变）"
        assert SCENE_A in system and CAST_A in system, "场景卡/人物卡仍然进 system"
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---- 缺陷 6：threads 也进严格 guard（私密线索不许被播报复述）-----------
def test_threads_enter_the_loose_guard_but_one_character_ones_do_not():
    """决定：线索进**宽松** guard（姓名仍在严格档）；1 字线索不进制。"""
    from pet.chat.agent_progress import validate_public_status

    with_short = clean_state({
        "v": 2, "scene_rev": "0123456789ab", "scene": SCENE_A,
        "cast": [{"name": NAME}], "threads": [THREAD, "药"],
    })
    threads = thread_fragments(with_short)
    assert THREAD in threads and "药" not in threads, "1 字线索整串命中会误杀含该字的播报"
    assert guard_fragments(with_short) == (NAME,), "严格档仍然只收姓名"
    assert validate_public_status("刚收拾好桌面", guard=threads) == "刚收拾好桌面"
    # 2 字线索被原样复述照样拦（宽松档整串永远命中，不看长度）
    short = clean_state({
        "v": 2, "scene_rev": "0123456789ab", "scene": SCENE_A, "threads": ["钥匙"]})
    assert validate_public_status("他把钥匙收好了", guard=thread_fragments(short)) == ""
    # 线索拆出来的通用短词不误杀：<4 字的片段在宽松档不算命中
    split = clean_state({
        "v": 2, "scene_rev": "0123456789ab", "scene": SCENE_A,
        "threads": ["读 文件"]})
    assert validate_public_status("正在读文件", guard=thread_fragments(split)) != "",         "宽松档把 1-3 字片段放行，通用词不许杀正常播报"


# ---------------------------------------------------------------- 10. 第二轮复核缺陷 A
# 用户把场景卡与人物卡都清空（扮演仍开）之后，旧状态不许从盘上复活；三个聊天面一致。
def test_merge_with_disk_tells_an_explicit_clear_from_a_missing_snapshot():
    """内存里"空"有两种，方向相反：显式清空要删盘上状态，没有快照才按盘上补。"""
    from pet.chat.roleplay_state import merge_with_disk

    old = _v2_state()
    assert merge_with_disk({}, old) == old, "手里没有状态 = 没有配对信息，按盘上补齐"
    assert merge_with_disk({}, old, cleared=True) == {}, "显式清空必须删掉盘上旧状态"
    assert merge_with_disk(_state(), old, cleared=True) == {}
    # 清空不改变反方向：换卡的那一份仍然以内存为准
    switched = next_state(old, scene="天台，风很大。", cast="", anchor="m9")
    assert merge_with_disk(switched, old) == switched


def test_save_absorbing_deletes_the_disk_state_when_the_cards_were_cleared(tmp_path):
    """`save_absorbing(roleplay_cleared=True)`：盘上那份 roleplay 必须被删掉，不是被补齐。"""
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "第一条", message_id="m1"))
    session.roleplay = _v2_state()
    assert store.save(session) and store.flush(timeout=20)

    # 本窗这一轮：扮演开着、两张卡都空 → 内存同步成空；保存时告诉 store 这是显式清空
    session.roleplay = {}
    accepted, _absorbed = store.save_absorbing(session, roleplay_cleared=True)
    assert accepted and store.flush(timeout=20)

    after = store.load(session.session_id, "shenshen")
    assert after.roleplay == {}, "显式清空之后盘上不许再有状态"
    raw = json.loads(
        (store.root / "shenshen" / f"{session.session_id}.json").read_text("utf-8"))
    assert "roleplay" not in raw, "盘上文件里连这个键都不该留"
    assert session.roleplay == {}


def test_clearing_both_cards_deletes_the_state_on_disk_and_stops_injecting(tmp_path, monkeypatch):
    """现代窗真装配：清空两张卡（扮演仍开）→ 旧场景/人物/线索不再注入，盘上状态被删。

    复现链：会话有 v2 状态 → 用户清空两张卡 → `next_state` 返回空、`sync_session`
    清内存 → `save_absorbing` 把「内存空」当成需要补齐，把盘上旧状态写回来 → 旧场景
    重新注入并落盘。快捷气泡因为直接 `save_roleplay({})` 反而能清掉，三面不一致。
    """
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert STATE_HEADER in sent[0][0][0]["content"]
        assert window.store.flush(timeout=20)

        # 后台压缩把 cast/threads 写进盘上（本窗内存仍是压缩前的 v1）
        compacted = window.store.load(window.session.session_id, "shenshen")
        compacted.roleplay = merge_extraction(compacted.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert window.store.save(compacted) and window.store.flush(timeout=20)

        # 用户在设置里把两张卡都清空，扮演仍然开着
        config.set("roleplay_scene", "")
        config.set("roleplay_cast", "")
        window.input.setPlainText("清空之后第一句")
        send_and_wait(window, window.send_message)

        system = sent[1][0][0]["content"]
        assert STATE_HEADER not in system, "清空之后不许再注入旧状态"
        for text in (SCENE_A, NAME, THREAD):
            assert text not in system, f"旧状态片段漏进了 system: {text}"
        assert window.store.flush(timeout=20)
        after = window.store.load(window.session.session_id, "shenshen")
        assert after.roleplay == {}, "显式清空必须删掉盘上状态（不许复活）"
        assert window.session.roleplay == {}, "内存也要跟着清空"

        # 下一轮仍然干净：清空不是一次性特效
        window.input.setPlainText("再下一句")
        send_and_wait(window, window.send_message)
        assert STATE_HEADER not in sent[2][0][0]["content"]
        assert window.store.flush(timeout=20)
        assert window.store.load(window.session.session_id, "shenshen").roleplay == {}
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_classic_window_clears_the_state_when_both_cards_are_cleared(tmp_path, monkeypatch):
    """经典窗：同一个契约（不许出现"现代窗复活、经典窗清掉"的第二套行为）。"""
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = LegacyChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda messages, provider_config=None: sent.append(messages))
    try:
        send_and_wait(window, lambda: window._begin_generation("你好"))
        assert STATE_HEADER in sent[0][0]["content"]
        assert window.store.flush(timeout=20)
        seeded = window.store.load(window.session.session_id, "shenshen")
        seeded.roleplay = merge_extraction(seeded.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert window.store.save(seeded) and window.store.flush(timeout=20)

        config.set("roleplay_scene", "")
        config.set("roleplay_cast", "")
        send_and_wait(window, lambda: window._begin_generation("清空之后第一句"))

        system = sent[1][0]["content"]
        assert STATE_HEADER not in system
        for text in (SCENE_A, NAME, THREAD):
            assert text not in system, f"旧状态片段漏进了 system: {text}"
        assert window.store.flush(timeout=20)
        assert window.store.load(window.session.session_id, "shenshen").roleplay == {}
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_quick_chat_clears_the_state_when_both_cards_are_cleared(tmp_path, monkeypatch):
    """快捷气泡：它本来就清得掉（`save_roleplay({})`）——这条用例钉住三面一致。"""
    from pet.config import Config
    from pet.quick_chat import QuickChatBubble

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    bubble = QuickChatBubble(config)
    sent: list = []
    record_requests(monkeypatch, bubble, lambda messages, provider_config: sent.append((messages, provider_config)))
    try:
        bubble.input.setText("你好")
        send_and_wait(bubble, bubble._send)
        assert STATE_HEADER in sent[0][0][0]["content"]
        assert bubble.store.flush(timeout=20)
        seeded = bubble.store.load(bubble.session.session_id, "shenshen")
        seeded.roleplay = merge_extraction(seeded.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert bubble.store.save(seeded) and bubble.store.flush(timeout=20)

        config.set("roleplay_scene", "")
        config.set("roleplay_cast", "")
        bubble.input.setText("清空之后第一句")
        send_and_wait(bubble, bubble._send)

        system = sent[1][0][0]["content"]
        assert STATE_HEADER not in system
        for text in (SCENE_A, NAME, THREAD):
            assert text not in system, f"旧状态片段漏进了 system: {text}"
        assert bubble.store.flush(timeout=20)
        assert bubble.store.load(bubble.session.session_id, "shenshen").roleplay == {}
    finally:
        bubble.close()
        _qapp().processEvents()


def test_clearing_the_cards_while_roleplay_is_off_keeps_the_state(tmp_path, monkeypatch):
    """扮演**关着**时清空两张卡不算显式清空：按设计保留旧状态（关掉再开接着演）。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        seeded = window.store.load(window.session.session_id, "shenshen")
        seeded.roleplay = merge_extraction(seeded.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert window.store.save(seeded) and window.store.flush(timeout=20)

        config.set("roleplay_enabled", False)
        config.set("roleplay_scene", "")
        config.set("roleplay_cast", "")
        window.input.setPlainText("先不演了")
        send_and_wait(window, window.send_message)
        assert STATE_HEADER not in sent[1][0][0]["content"]
        assert window.store.flush(timeout=20)
        kept = window.store.load(window.session.session_id, "shenshen").roleplay
        assert _scene_identity(kept) == _scene_identity(_v2_state()), "关掉扮演不许清状态"
        assert kept.get("cast") and kept.get("threads")

        # 重新打开同一张卡：还是原来那一场
        _enable_roleplay(config)
        window.input.setPlainText("接着来")
        send_and_wait(window, window.send_message)
        assert STATE_HEADER in sent[2][0][0]["content"]
        assert window.store.flush(timeout=20)
        resumed = window.store.load(window.session.session_id, "shenshen").roleplay
        assert resumed.get("started_at") == kept.get("started_at")
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---------------------------------------------------------------- 11. 第二轮复核缺陷 B
# 压缩任务必须绑定**被摘要历史的场景边界**（anchor），不能只绑定读取时的卡指纹。
SCENE_B = "天台，风很大。"
NAME_B = "天台上的阿岚"


def _scene_messages(prefix: str, start: int, count: int) -> list[ChatMessage]:
    """带场景标记的历史消息：正文里能直接看出它属于 A 场还是 B 场。"""
    return [
        ChatMessage("user" if (start + i) % 2 else "assistant",
                    f"{prefix}第{start + i}条", message_id=f"m{start + i}")
        for i in range(count)
    ]


def test_plan_compaction_never_reaches_before_the_scene_anchor():
    """待摘要消息只能取 anchor（含）之后的部分：上一场的一条都不许进这一批。"""
    from pet.chat.compaction import plan_compaction

    messages = _scene_messages("A场景", 1, 6)
    plan = plan_compaction(messages, (), keep_recent=2, scene_anchor="m4")
    assert [m.message_id for m in plan.to_summarize] == ["m4"]
    assert plan.covered_ids == ("m4",)
    assert [m.message_id for m in plan.keep] == ["m1", "m2", "m3", "m5", "m6"]
    # anchor 就是尾部保留区/窗口之外 → 这一轮一条都不摘要（宁可不动，不许拿上一场凑数）
    assert plan_compaction(messages, (), keep_recent=2, scene_anchor="m6").to_summarize == []
    outside = plan_compaction(messages, ("m2",), keep_recent=2, scene_anchor="m99")
    assert outside.to_summarize == []
    assert outside.covered_ids == ("m2",), "没摘要的 id 不许进 covered"
    # 没有边界（非扮演会话）时与旧行为逐字相同
    assert ([m.message_id for m in plan_compaction(messages, (), keep_recent=2).to_summarize]
            == ["m1", "m2", "m3", "m4"])


def test_a_card_switch_stops_the_old_scene_from_being_summarized(tmp_path):
    """A→B 第一轮：A 的历史达到阈值也不许被摘要，一个请求都不发。"""
    from pet.chat.compaction import schedule_compaction
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)  # trigger 20 / keep 4
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    session.roleplay = _state(anchor="m1")
    assert store.save(session) and store.flush(timeout=20)

    # 换卡为 B：新消息 m23 就是这一场的入场锚点
    session.messages.append(ChatMessage("user", f"{SCENE_B}B场景第23条", message_id="m23"))
    session.roleplay = next_state(session.roleplay, scene=SCENE_B, cast="", anchor="m23")
    assert store.save(session) and store.flush(timeout=20)

    calls: list = []

    class _Provider:
        def _complete_json(self, payload, provider_config, response_holder):
            calls.append(payload)
            return {"content": f"摘要\n【状态】\n在场人物：{NAME}：乱入\n未收束线索：{THREAD}"}

    scheduled = schedule_compaction(
        config=cfg, store=store, session_id=session.session_id,
        character_id="shenshen",
        messages=session.messages[:-1],  # 装配口就是这样传的：待答消息不在里面
        covered_ids=(), prev_summary="", provider=_Provider(),
        provider_config=cfg.chat_settings().active_config,
        scene_anchor="m23",
    )
    assert scheduled is False, "换卡第一轮没有本场可摘要的历史 → 一个请求都不该发"
    store.flush(timeout=20)
    assert calls == []
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary == {}, "没有请求就不该有摘要"
    assert fresh.roleplay.get("scene") == SCENE_B
    assert "cast" not in fresh.roleplay and "threads" not in fresh.roleplay


def test_compaction_after_a_card_switch_summarizes_only_the_new_scene(tmp_path):
    """B 攒够自己的历史之后：请求里只有 B 的消息，A 的正文/人物/线索一条都不进。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)  # trigger 20 / keep 4
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    session.roleplay = _state(anchor="m1")
    assert store.save(session) and store.flush(timeout=20)

    session.messages.append(ChatMessage("user", f"{SCENE_B}B场景第23条", message_id="m23"))
    session.messages.extend(_scene_messages("B场景", 24, 7))  # m24..m30
    session.roleplay = next_state(session.roleplay, scene=SCENE_B, cast="", anchor="m23")
    assert store.save(session) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            f"B家摘要\n【状态】\n在场人物：{NAME_B}：管着天台的门\n未收束线索：{THREAD}",
            captured, scene_anchor="m23", messages=session.messages[:-1],
        )
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert "A场景" not in body, "上一场的正文进了这一场的压缩请求"
    assert SCENE_A not in body and NAME not in body
    assert "B场景第23条" in body
    assert captured["summary"]["covered"] == ["m23", "m24", "m25"], "只覆盖本场 anchor 之后"
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.roleplay["scene"] == SCENE_B
    assert fresh.roleplay["anchor"] == "m23", "锚点不许被摘要改写"
    assert fresh.roleplay["cast"] == [{"name": NAME_B, "note": "管着天台的门"}]
    dumped = json.dumps(fresh.roleplay, ensure_ascii=False)
    assert NAME not in dumped and SCENE_A not in dumped, "A 的人物/场景挂到了 B 上"


def test_a_late_compaction_cannot_overwrite_the_new_anchor_after_a_b_a(tmp_path):
    """A→B→A：迟到的压缩结果不许覆盖第二次进 A 的新锚点（指纹相同也不行）。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    session.roleplay = _state(anchor="m1")
    assert store.save(session) and store.flush(timeout=20)

    def switch_away_and_back():
        live = store.load(session.session_id, "shenshen")
        live.roleplay = next_state(live.roleplay, scene=SCENE_B, cast="", anchor="m22")
        assert store.save(live) and store.flush(timeout=20)
        back = store.load(session.session_id, "shenshen")
        back.roleplay = next_state(back.roleplay, scene=SCENE_A, cast=CAST_A, anchor="m22")
        assert store.save(back) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            f"第一场的摘要\n【状态】\n在场人物：{NAME}：总在擦杯子\n未收束线索：{THREAD}",
            captured, scene_anchor="m1", during=switch_away_and_back,
        )
    finally:
        store.flush(timeout=20)

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "第一场的摘要", "摘要与场景身份无关，照常写"
    assert fresh.roleplay["anchor"] == "m22", "迟到压缩把新锚点盖回了旧锚点"
    assert fresh.roleplay["scene_rev"] == _state()["scene_rev"]
    assert "cast" not in fresh.roleplay and "threads" not in fresh.roleplay, \
        "第二次进 A 之后，第一场的 cast/threads 已经过期"


def test_modern_window_binds_compaction_to_the_scene_anchor(tmp_path, monkeypatch):
    """真装配：边界取**会话真实状态**——关掉扮演也还有边界，真没状态才是空边界。"""
    from pet.chat import widgets as chat_widgets
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction", lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda *_args: None)
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert calls, "自动压缩开着就该尝试排一次"
        assert calls[0]["scene_anchor"] == window.session.roleplay["anchor"]
        assert calls[0]["scene_anchor"] == window.session.messages[-1].message_id
        assert calls[0]["roleplay_active"] is True

        # 关掉扮演：状态按设计保留 ⇒ 边界还在（只是不再抽取），这是第五轮缺陷 A 的契约
        config.set("roleplay_enabled", False)
        window.input.setPlainText("不演了")
        send_and_wait(window, window.send_message)
        assert calls[1]["scene_anchor"] == window.session.roleplay["anchor"] != ""
        assert calls[1]["roleplay_active"] is False

        # 真的没有状态（非扮演会话）：空边界，压缩行为与旧版本逐字相同
        window.session.roleplay = {}
        assert window.store.save(window.session) and window.store.flush(timeout=10)
        window.input.setPlainText("本来就没演")
        send_and_wait(window, window.send_message)
        assert calls[2]["scene_anchor"] == ""
        assert calls[2]["roleplay_active"] is False
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---------------------------------------------------------------- 12. 第三轮复核缺陷 A
# 上一场的摘要正文不许作为这一场的 v2 抽取输入：摘要自带场景身份，身份不符就不进请求。
A_SUMMARY = "A场摘要：格雷在便利店擦杯子，座钟停在三点十七分。"


def _summary_block(text, state=None, covered=()) -> dict:
    """压缩产出的摘要块；`state` 给了就带上写出它时的场景身份（老摘要没有这一段）。"""
    block = {"text": text, "covered": list(covered),
             "updated_at": "2026-10-24T12:00:00+00:00"}
    if state is not None:
        block["scene_rev"] = str(state.get("scene_rev") or "")
        block["scene_anchor"] = str(state.get("anchor") or "")
    return block


def test_a_summary_only_feeds_the_request_of_its_own_scene():
    """真值表：只有"身份完全一致"的摘要在扮演会话里可以复用；无状态会话逐字不变。"""
    from pet.chat.compaction import previous_summary

    scene_a = _state(anchor="m1")
    scene_b = next_state(None, scene=SCENE_B, cast="", anchor="m23")
    own = _summary_block("本场摘要", scene_a)
    other = _summary_block(A_SUMMARY, scene_b)

    assert previous_summary(own, scene_a) == ("本场摘要", False)
    assert previous_summary(other, scene_a) == ("", True), "上一场的摘要不许进这一场的请求"
    # 同一张卡演第二场（A→B→A）：指纹一样、锚点不同 —— 仍然不是本场
    again = next_state(None, scene=SCENE_A, cast=CAST_A, anchor="m40")
    assert previous_summary(own, again) == ("", True)
    # 没有场景身份的旧摘要：判不清就当"不是本场"，summary 从本场重新开始
    assert previous_summary({"text": A_SUMMARY, "covered": []}, scene_a) == ("", True)
    assert previous_summary({"text": A_SUMMARY, "scene_rev": "0123456789ab"}, scene_a) == ("", True)
    # 非扮演/无状态会话：一个字都不变（旧行为）
    assert previous_summary({"text": A_SUMMARY, "covered": []}, {}) == (A_SUMMARY, False)
    assert previous_summary({"text": A_SUMMARY}, None) == (A_SUMMARY, False)
    # 还没有摘要正文：没有东西可退役（covered 也不该被动）
    assert previous_summary({}, scene_a) == ("", False)
    assert previous_summary({"covered": ["m1"]}, scene_a) == ("", False)


def test_a_previous_scene_summary_never_reaches_the_extraction_request(tmp_path):
    """A 有摘要 → 换 B → B 压缩：请求里 A 的摘要正文 0 处，摘要从本场重新开始。"""
    from pet.chat.compaction import previous_summary
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)  # trigger 20 / keep 4
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    state_a = _state(anchor="m1")
    session.roleplay = state_a
    session.summary = _summary_block(A_SUMMARY, state_a, covered=[f"m{i}" for i in range(1, 19)])
    assert store.save(session) and store.flush(timeout=20)

    session.messages.append(ChatMessage("user", f"{SCENE_B}B场景第23条", message_id="m23"))
    session.messages.extend(_scene_messages("B场景", 24, 23))  # m24..m46
    session.roleplay = next_state(session.roleplay, scene=SCENE_B, cast="", anchor="m23")
    assert store.save(session) and store.flush(timeout=20)

    text, dropped = previous_summary(session.summary, session.roleplay)
    assert (text, dropped) == ("", True), "上一场的摘要必须被判成不能复用"
    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session,
            f"B家摘要\n【状态】\n在场人物：{NAME_B}：管着天台的门\n未收束线索：{THREAD}",
            captured, scene_anchor="m23", messages=session.messages[:-1],
            prev_summary=text, prev_summary_dropped=dropped,
            covered_ids=tuple(session.summary["covered"]),
        )
    finally:
        store.flush(timeout=20)

    request = captured["requests"][0]["messages"]
    assert A_SUMMARY not in request[1]["content"], "上一场的摘要正文进了这一场的抽取请求"
    assert "【已有摘要】" not in request[1]["content"]
    assert "B场景第23条" in request[1]["content"]
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "B家摘要", "摘要从本场重新开始"
    assert fresh.summary["scene_rev"] == session.roleplay["scene_rev"], "摘要要记住是哪一场写的"
    assert fresh.summary["scene_anchor"] == "m23"
    assert "cast" in fresh.roleplay and fresh.roleplay["cast"] == [
        {"name": NAME_B, "note": "管着天台的门"}]


def test_a_summary_without_scene_identity_restarts_in_a_roleplay_scene(tmp_path):
    """老摘要（本字段之前写下、没有场景身份）：安全降级——不送进请求，摘要重启。"""
    from pet.chat.compaction import previous_summary
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.roleplay = _state(anchor="m1")
    session.summary = _summary_block(A_SUMMARY, covered=["m1"])  # 没有 scene_rev
    assert store.save(session) and store.flush(timeout=20)

    text, dropped = previous_summary(session.summary, session.roleplay)
    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "新摘要", captured,
                        scene_anchor="m1", messages=session.messages,
                        prev_summary=text, prev_summary_dropped=dropped,
                        covered_ids=tuple(session.summary["covered"]))
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert A_SUMMARY not in body
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "新摘要"
    assert fresh.summary["scene_rev"] == _state()["scene_rev"]


def test_a_summary_of_the_same_scene_still_carries_over(tmp_path):
    """同一场戏的第二次压缩：摘要正常接续，且被重新盖上这一次的场景身份。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    state_a = _state(anchor="m1")
    session.roleplay = state_a
    session.summary = _summary_block(A_SUMMARY, state_a, covered=["m1", "m2"])
    assert store.save(session) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "接续摘要", captured,
                        scene_anchor="m1", messages=session.messages,
                        prev_summary=A_SUMMARY)
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert "【已有摘要】" in body and A_SUMMARY in body, "同一场戏的摘要必须接续"
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "接续摘要"
    assert fresh.summary["scene_rev"] == state_a["scene_rev"]
    assert fresh.summary["scene_anchor"] == "m1"


def test_a_non_roleplay_session_keeps_the_old_request_and_summary_shape(tmp_path):
    """非扮演会话：请求与摘要形状逐字节等于旧行为（不新增任何键）。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.summary = _summary_block(A_SUMMARY, covered=["m1"])
    assert store.save(session) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "普通摘要", captured,
                        messages=session.messages, prev_summary=A_SUMMARY)
    finally:
        store.flush(timeout=20)

    request = captured["requests"][0]["messages"]
    assert request[0]["content"] == SUMMARY_PROMPT, "没有状态就该是旧请求"
    assert "【已有摘要】" in request[1]["content"] and A_SUMMARY in request[1]["content"]
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "普通摘要"
    assert set(fresh.summary) == {"text", "covered", "updated_at"}, \
        "没有扮演状态时摘要块不许长出新的字段"


# ---------------------------------------------------------------- 13. 第三轮复核缺陷 B
# 清空聊天记录后旧锚点已删：同卡也要重绑到本场第一条消息，否则自动压缩永久停摆。
DEAD_START = "2026-10-01T00:00:00+00:00"


def test_clearing_the_chat_record_rebinds_the_scene_boundary():
    """`sync_session`：同卡但锚点那条消息已不在会话里 → 当成新的一场重建。"""
    old = next_state(None, scene=SCENE_A, cast=CAST_A, anchor="m1", now=DEAD_START)
    session = ChatSession("s1", "shenshen", "p", "sys",
                          messages=[ChatMessage("user", "第一句", message_id="m1")])
    session.roleplay = merge_extraction(
        old, {"cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
    assert session.roleplay.get("cast") and session.roleplay["started_at"] == DEAD_START

    # 用户清空聊天记录（messages 清空、roleplay 留着），然后继续说
    session.messages.clear()
    session.messages.append(ChatMessage("user", "清空之后第一句", message_id="n1"))
    state, changed = sync_session(session, scene=SCENE_A, cast=CAST_A, anchor="n1")

    assert changed is True
    assert state["anchor"] == "n1", "锚点必须指向本场已有的消息"
    assert state["started_at"] != DEAD_START, "新的一场要重置起点"
    assert "cast" not in state and "threads" not in state, \
        "旧场人物/线索属于已删的正文，不许当成这一场继续用"
    # 幂等：同一场第二句不再重建（轮数不会被永远归零）
    again, changed_again = sync_session(session, scene=SCENE_A, cast=CAST_A, anchor="n2")
    assert again == state and changed_again is False


def test_merge_with_disk_keeps_the_rebound_anchor_of_a_second_scene():
    """同一张卡、不同锚点 = 两场戏：本窗刚重绑的边界不许被盘上旧锚点盖回去。"""
    from pet.chat.roleplay_state import merge_with_disk

    old = next_state(None, scene=SCENE_A, cast=CAST_A, anchor="m1", now=DEAD_START)
    old = merge_extraction(
        old, {"cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
    rebound = next_state(None, scene=SCENE_A, cast=CAST_A, anchor="n1")

    assert merge_with_disk(rebound, old) == rebound, "清空聊天记录后盘上旧锚点不许复活"
    # 反方向不变：同一场戏（锚点相同）仍然以盘上那份更新为准
    fresher = merge_extraction(old, {"cast": [{"name": "阿岚", "note": "新人"}]})
    assert merge_with_disk(old, fresher) == fresher


def test_compaction_resumes_after_the_chat_record_was_cleared(tmp_path, monkeypatch):
    """真 store 清会话后继续聊：锚点重绑、旧状态不复活、超过阈值能再次压缩。"""
    from pet.chat import widgets as chat_widgets
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    _auto_confirm_clear(monkeypatch, chat_widgets)
    config = Config(tmp_path)
    _enable_roleplay(config)
    config.set("chat_compact_trigger_messages", 20)
    config.set("chat_compact_keep_recent", 4)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction",
                        lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda *_args: None)
    try:
        window.input.setPlainText("清空前唯一一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        dead_anchor = window.session.roleplay["anchor"]
        assert dead_anchor

        # 这一场已经产出过 v2（人物/线索）：它们属于即将被删掉的正文
        seeded = window.store.load(window.session.session_id, "shenshen")
        seeded.roleplay = merge_extraction(seeded.roleplay, {
            "cast": [{"name": NAME, "note": "总在擦杯子"}], "threads": [THREAD]})
        assert window.store.save(seeded) and window.store.flush(timeout=20)
        window.session.roleplay = seeded.roleplay

        window.clear_session()  # 清空聊天记录：messages 清空，roleplay 留着
        assert window.session.messages == []

        for index in range(22):  # 继续聊，攒够压缩阈值
            window.input.setPlainText(f"清空之后第{index}句")
            send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)

        anchor = window.session.roleplay.get("anchor")
        assert anchor and anchor != dead_anchor, "同卡但旧锚点已删，必须重绑到本场"
        assert any(m.message_id == anchor for m in window.session.messages), \
            "锚点必须是当前会话里的消息（否则 _scene_boundary 永远判不清边界）"
        assert "cast" not in window.session.roleplay and "threads" not in window.session.roleplay
        on_disk = window.store.load(window.session.session_id, "shenshen")
        assert on_disk.roleplay.get("anchor") == anchor
        assert "cast" not in on_disk.roleplay and "threads" not in on_disk.roleplay
        assert calls[-1]["scene_anchor"] == anchor, "压缩必须按重绑后的边界挑历史"

        # 用生产 kwargs 真跑一次压缩：停摆解除，摘要从本场重新开始
        captured: dict = {}
        try:
            _run_compaction(
                config, window.store, window.session, "清空之后的摘要", captured,
                scene_anchor=calls[-1]["scene_anchor"],
                messages=window.session.messages[:-1],
                prev_summary=calls[-1]["prev_summary"],
            )
        finally:
            window.store.flush(timeout=20)

        assert "清空之后第" in captured["requests"][0]["messages"][1]["content"]
        fresh = window.store.load(window.session.session_id, "shenshen")
        assert fresh.summary["text"] == "清空之后的摘要"
        assert fresh.summary["covered"], "本场的消息要被覆盖掉（否则压缩等于没做）"
        assert fresh.roleplay["anchor"] == anchor
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_clearing_one_session_leaves_the_other_sessions_state_alone(tmp_path):
    """不误删无关会话状态：清 s1 不影响 s2 的 roleplay。"""
    from pet.chat.session_store import SessionStore

    store = SessionStore(tmp_path)
    first = store.create("shenshen", "p", "system")
    first.messages.append(ChatMessage("user", "s1 第一句", message_id="m1"))
    first.roleplay = _v2_state(anchor="m1")
    second = store.create("shenshen", "p", "system")
    second.messages.append(ChatMessage("user", "s2 第一句", message_id="k1"))
    second.roleplay = _v2_state(anchor="k1")
    assert store.save(first) and store.save(second) and store.flush(timeout=20)

    store.clear(first)
    assert store.flush(timeout=20)

    survivor = store.load(second.session_id, "shenshen")
    assert survivor.roleplay.get("cast") == [{"name": NAME, "note": "总在擦杯子"}]
    assert survivor.roleplay.get("anchor") == "k1"
    assert [m.message_id for m in survivor.messages] == ["k1"]

# ---------------------------------------------------------------- 14. 第四轮复核缺陷 A
# 旧摘要正文被丢掉时，它的 covered 也必须跟着退役：否则那些消息既不在摘要里、也不在
# 请求里（被旧 covered 跳过），等于永久退出上下文。
def _caller_inputs(session) -> tuple[str, bool]:
    """装配口口径：从一次会话快照算出（可复用的旧摘要正文，是否被判成别的场）。"""
    from pet.chat.compaction import previous_summary
    return previous_summary(session.summary, session.roleplay)


def test_covered_for_scene_keeps_only_the_finished_scenes_ids():
    """真值表：只有"旧摘要被丢 + 有锚点 + 锚点在这一批里"才把 covered 收到旧场。"""
    from pet.chat.compaction import covered_for_scene

    messages = _scene_messages("本场", 1, 6)  # m1..m6
    assert covered_for_scene(
        messages, ["m1", "m2"], scene_anchor="m4", summary_dropped=True) == ("m1", "m2", "m3")
    # 旧摘要没被丢（同一场接续）：covered 原样，逐字节旧行为
    assert covered_for_scene(
        messages, ["m1", "m2"], scene_anchor="m4", summary_dropped=False) == ("m1", "m2")
    # 非扮演会话（没有锚点）：原样
    assert covered_for_scene(
        messages, ["m1", "m2"], scene_anchor="", summary_dropped=True) == ("m1", "m2")
    # 锚点不在这一批里：边界判不清 → 原样（这一轮本来就不压，见 plan_compaction）
    assert covered_for_scene(
        messages, ["m1", "m2"], scene_anchor="m99", summary_dropped=True) == ("m1", "m2")


def test_upgrading_a_scene_resummarizes_what_the_stale_covered_hid(tmp_path):
    """升级前写下的摘要（无身份）覆盖了本场前 18 条：这 18 条必须被重新摘要。

    修前：正文被丢掉、covered 还是那 18 条 → 请求里既没有旧摘要也没有这 18 条，
    新摘要却宣称覆盖它们；消息永久退出上下文，甚至这一轮连压缩都排不上。
    """
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)  # trigger 20 / keep 4
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("本场", 1, 22)
    session.roleplay = _state(anchor="m1")
    stale = [f"m{i}" for i in range(1, 19)]
    session.summary = _summary_block("升级前的旧摘要", covered=stale)  # 没有 scene_rev
    assert store.save(session) and store.flush(timeout=20)

    prev_text, dropped = _caller_inputs(session)
    assert (prev_text, dropped) == ("", True)
    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "重写摘要", captured,
                        scene_anchor="m1", messages=session.messages,
                        prev_summary=prev_text, prev_summary_dropped=dropped,
                        covered_ids=tuple(stale))
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert "【已有摘要】" not in body and "升级前的旧摘要" not in body
    for index in range(1, 19):
        assert f"本场第{index}条" in body, f"本场第{index}条被旧 covered 永久排除了"
    assert "本场第19条" not in body, "keep_recent 尾部仍按旧规则留在窗口里"
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "重写摘要"
    assert fresh.summary["covered"] == stale, "covered 与摘要语义一致：这 18 条这次真被摘要了"


def test_a_card_switch_keeps_the_old_scene_invisible_and_the_new_one_summarizable(tmp_path):
    """A→B：A 的摘要正文不进请求，A 的消息保持不可见，B 的消息不许被旧 covered 跳过。"""
    from pet.chat.compaction import uncovered_messages
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    state_a = _state(anchor="m1")
    session.roleplay = state_a
    stale = [f"m{i}" for i in range(1, 19)]
    session.summary = _summary_block(A_SUMMARY, state_a, covered=stale)
    assert store.save(session) and store.flush(timeout=20)

    session.messages.append(ChatMessage("user", f"{SCENE_B}B场景第23条", message_id="m23"))
    session.messages.extend(_scene_messages("B场景", 24, 23))  # m24..m46
    session.roleplay = next_state(session.roleplay, scene=SCENE_B, cast="", anchor="m23")
    assert store.save(session) and store.flush(timeout=20)

    prev_text, dropped = _caller_inputs(session)
    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "B家摘要", captured,
                        scene_anchor="m23", messages=session.messages[:-1],
                        prev_summary=prev_text, prev_summary_dropped=dropped,
                        covered_ids=tuple(stale))
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert A_SUMMARY not in body and "A场景" not in body, "上一场的内容进了本场请求"
    assert "B场景第23条" in body and "B场景第41条" in body
    assert "B场景第42条" not in body, "keep_recent 尾部不进摘要"

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "B家摘要"
    covered = fresh.summary["covered"]
    assert covered == [f"m{i}" for i in range(1, 23)] + [f"m{i}" for i in range(23, 42)], \
        "covered = 旧场（anchor 之前）+ 本场这次真的被摘要覆盖的消息"
    # 发送侧：旧场一条都不发，本场尾部（keep_recent）还在，本场被摘要的那几条按摘要算
    sent = [m.message_id for m in uncovered_messages(session.messages, covered)]
    assert sent == ["m42", "m43", "m44", "m45", "m46"]
    assert not any(token in sent for token in stale), "旧场消息仍会当成本场发送"


def test_a_b_a_does_not_reuse_the_first_scenes_summary_or_its_covered(tmp_path):
    """A→B→A：第二次进 A 是另一场，A 第一场的摘要与 covered 一起退役。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    state_a1 = _state(anchor="m1")
    session.roleplay = state_a1
    session.summary = _summary_block(A_SUMMARY, state_a1,
                                     covered=[f"m{i}" for i in range(1, 19)])
    assert store.save(session) and store.flush(timeout=20)

    session.messages.append(ChatMessage("user", f"{SCENE_B}B场景第23条", message_id="m23"))
    session.roleplay = next_state(session.roleplay, scene=SCENE_B, cast="", anchor="m23")
    session.messages.extend(_scene_messages("本场", 24, 23))  # m24..m46
    session.roleplay = next_state(session.roleplay, scene=SCENE_A, cast=CAST_A, anchor="m24")
    assert store.save(session) and store.flush(timeout=20)

    prev_text, dropped = _caller_inputs(session)
    assert (prev_text, dropped) == ("", True), "同一张卡的第二场也不许复用第一场的摘要"
    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "第二场摘要", captured,
                        scene_anchor="m24", messages=session.messages[:-1],
                        prev_summary=prev_text, prev_summary_dropped=dropped,
                        covered_ids=tuple(session.summary["covered"]))
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert A_SUMMARY not in body and "A场景" not in body
    assert "本场第24条" in body and "本场第41条" in body

    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "第二场摘要"
    assert fresh.summary["scene_anchor"] == "m24", "摘要记住的是第二场的身份"
    assert fresh.summary["covered"] == (
        [f"m{i}" for i in range(1, 24)] + [f"m{i}" for i in range(24, 42)])


def test_an_old_summary_covering_past_the_anchor_is_summarized_again(tmp_path):
    """旧摘要（无身份）的 covered 跨过了本场锚点：锚点之后那几条必须重新可摘要。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("本场", 1, 30)  # m1..m30
    session.roleplay = _state(anchor="m10")
    stale = [f"m{i}" for i in range(1, 19)]  # 跨过 anchor（m10）的旧覆盖
    session.summary = _summary_block("旧摘要", covered=stale)  # 没有 scene_rev
    assert store.save(session) and store.flush(timeout=20)

    prev_text, dropped = _caller_inputs(session)
    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "新摘要", captured,
                        scene_anchor="m10", messages=session.messages,
                        prev_summary=prev_text, prev_summary_dropped=dropped,
                        covered_ids=tuple(stale))
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    for index in range(10, 19):
        assert f"本场第{index}条" in body, f"本场第{index}条被跨 anchor 的旧 covered 藏掉了"
    for index in range(1, 10):
        assert f"本场第{index}条" not in body, "anchor 之前的旧场消息不许进本场请求"
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["covered"] == (
        [f"m{i}" for i in range(1, 10)] + [f"m{i}" for i in range(10, 27)])


def test_a_plain_session_keeps_its_covered_chain_verbatim(tmp_path):
    """非扮演会话：covered 链一步都不许动（逐字节旧行为，含 covered 的增删口径）。"""
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(40)
    stale = [f"m{i}" for i in range(1, 19)]
    session.summary = _summary_block(A_SUMMARY, covered=stale)
    assert store.save(session) and store.flush(timeout=20)

    prev_text, dropped = _caller_inputs(session)
    assert (prev_text, dropped) == (A_SUMMARY, False)
    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "普通摘要", captured,
                        messages=session.messages, prev_summary=prev_text,
                        prev_summary_dropped=dropped, covered_ids=tuple(stale))
    finally:
        store.flush(timeout=20)

    body = captured["requests"][0]["messages"][1]["content"]
    assert "【已有摘要】" in body and A_SUMMARY in body
    assert "第19条" in body and "第1条" not in body
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["covered"] == [f"m{i}" for i in range(1, 37)]
    assert set(fresh.summary) == {"text", "covered", "updated_at"}


def test_the_window_hands_the_compaction_the_filtered_summary_and_its_verdict(tmp_path, monkeypatch):
    """真装配：装配口把（可复用的正文，是否退役）一起交给压缩，不再自己拼字符串。"""
    from pet.chat import widgets as chat_widgets
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction",
                        lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda *_args: None)
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert calls[0]["prev_summary"] == "" and calls[0]["prev_summary_dropped"] is False, \
            "还没摘要时既没有正文也不该说退役"

        # 盘上/内存里来了一份上一场的摘要（身份与当前这一场不同）
        foreign = next_state(None, scene=SCENE_B, cast="", anchor="m1")
        window.session.summary = _summary_block(A_SUMMARY, foreign, covered=["m1"])
        assert window.store.save(window.session) and window.store.flush(timeout=10)
        window.input.setPlainText("再来一句")
        send_and_wait(window, window.send_message)
        assert calls[-1]["prev_summary"] == "", "上一场的正文不许交给压缩"
        assert calls[-1]["prev_summary_dropped"] is True, "退役声明必须传下来（covered 靠它退役）"

        # 同一场戏的摘要：正文照常接续，也不许说退役
        own = window.session.roleplay
        window.session.summary = _summary_block("本场摘要", own, covered=["m1"])
        assert window.store.save(window.session) and window.store.flush(timeout=10)
        window.input.setPlainText("第三句")
        send_and_wait(window, window.send_message)
        assert calls[-1]["prev_summary"] == "本场摘要"
        assert calls[-1]["prev_summary_dropped"] is False
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---------------------------------------------------------------- 15. 第五轮复核缺陷 A
# 关掉扮演之后：压缩仍要按**会话真实状态**隔离摘要，但既不发 STATE_PROMPT、也不动状态。
def test_compaction_with_roleplay_off_isolates_the_scene_and_stops_extraction(tmp_path):
    """A 有摘要 → 换 B → 关扮演 → 压缩：A 摘要 0 处、无 STATE_PROMPT、摘要盖 B 身份、状态不动。"""
    from pet.chat.compaction import SUMMARY_PROMPT, STATE_PROMPT, previous_summary
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)  # trigger 20 / keep 4
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    state_a = _state(anchor="m1")
    session.messages.append(ChatMessage("user", f"{SCENE_B}B场景第23条", message_id="m23"))
    session.messages.extend(_scene_messages("B场景", 24, 23))  # m24..m46
    state_b = next_state(state_a, scene=SCENE_B, cast="", anchor="m23")
    session.roleplay = state_b
    session.summary = _summary_block(A_SUMMARY, state_a, covered=[f"m{i}" for i in range(1, 19)])
    assert store.save(session) and store.flush(timeout=20)

    # 扮演关着：装配口手里没有局部状态，但**会话里的真实状态**还是 B
    prev_text, dropped = previous_summary(session.summary, session.roleplay)
    assert (prev_text, dropped) == ("", True), "关掉扮演不等于没有状态"
    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, session, "关掉扮演之后的摘要\n【状态】\n在场人物：不该出现的人物：x",
            captured, scene_anchor=state_b["anchor"], messages=session.messages[:-1],
            prev_summary=prev_text, prev_summary_dropped=dropped,
            covered_ids=tuple(session.summary["covered"]), roleplay_active=False)
    finally:
        store.flush(timeout=20)

    request = captured["requests"][0]["messages"]
    assert request[0]["content"] == SUMMARY_PROMPT, "关掉扮演时不许追加 STATE_PROMPT"
    assert STATE_PROMPT not in request[0]["content"]
    assert A_SUMMARY not in request[1]["content"], "上一场的摘要正文进了这一场的抽取请求"
    assert "A场景" not in request[1]["content"]
    fresh = store.load(session.session_id, "shenshen")
    assert fresh.summary["text"] == "关掉扮演之后的摘要"
    assert fresh.summary["scene_rev"] == state_b["scene_rev"], "摘要仍要盖当前场景身份"
    assert fresh.summary["scene_anchor"] == state_b["anchor"]
    assert fresh.roleplay == state_b, "关掉扮演时压缩一个字节都不许动状态"


def test_a_session_without_state_is_byte_identical_even_with_roleplay_off(tmp_path):
    """非扮演且没有状态：`roleplay_active=False` 不许改变请求与摘要形状（逐字节旧行为）。"""
    from pet.chat.compaction import SUMMARY_PROMPT
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _messages(22)
    session.summary = _summary_block(A_SUMMARY, covered=["m1"])
    assert store.save(session) and store.flush(timeout=20)

    captured: dict = {}
    try:
        _run_compaction(cfg, store, session, "普通摘要", captured,
                        messages=session.messages, prev_summary=A_SUMMARY,
                        covered_ids=("m1",), roleplay_active=False)
    finally:
        store.flush(timeout=20)

    request = captured["requests"][0]["messages"]
    assert request[0]["content"] == SUMMARY_PROMPT
    assert "【已有摘要】" in request[1]["content"] and A_SUMMARY in request[1]["content"]
    fresh = store.load(session.session_id, "shenshen")
    assert set(fresh.summary) == {"text", "covered", "updated_at"}
    assert fresh.roleplay == {}


def test_turning_roleplay_off_isolates_the_summary_and_keeps_the_state_untouched(tmp_path, monkeypatch):
    """真装配：A 摘要 → 换 B → 关闭扮演 → 聊到阈值 → 压缩。

    修前：装配口手里只有 `roleplay_state={}`（扮演关着），于是 `previous_summary` 认为
    "没有状态"、把 A 的摘要正文原样传下去，`scene_anchor` 也是空串（不触发边界）；后台
    线程却读盘上的 B 状态、照样追加 STATE_PROMPT —— A 的摘要进了 B 的抽取，还被盖成 B 的
    身份。重新打开扮演之后，A 的人物/线索就挂在 B 上了。
    """
    from pet.chat import widgets as chat_widgets
    from pet.chat.compaction import SUMMARY_PROMPT
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)                       # A 场
    config.set("chat_compact_trigger_messages", 20)
    config.set("chat_compact_keep_recent", 4)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    sent: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction",
                        lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda messages, _config: sent.append(messages))
    try:
        window.input.setPlainText("A 场第一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        state_a = dict(window.session.roleplay)
        first_id = window.session.messages[0].message_id

        # A 场的压缩产出：摘要（带 A 的身份）+ 覆盖第一条
        window.session.summary = _summary_block(A_SUMMARY, state_a, covered=[first_id])
        assert window.store.save(window.session) and window.store.flush(timeout=20)

        # 换卡为 B（状态落盘）
        config.set("roleplay_scene", SCENE_B)
        config.set("roleplay_cast", "")
        window.input.setPlainText("B 场第一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        state_b = dict(window.session.roleplay)
        assert state_b["scene_rev"] != state_a["scene_rev"]

        # 用户关掉扮演，继续聊到阈值
        config.set("roleplay_enabled", False)
        for index in range(22):
            window.input.setPlainText(f"关掉扮演之后第{index}句")
            send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        assert STATE_HEADER not in sent[-1][0]["content"], "关掉扮演就不该注入状态"

        last = calls[-1]
        assert last["scene_anchor"] == state_b["anchor"], "边界必须按会话里的真实状态算"
        assert last["prev_summary"] == "" and last["prev_summary_dropped"] is True, \
            "关掉扮演不等于没有状态：上一场的摘要照样要退役"
        assert last["roleplay_active"] is False, "关掉扮演就不许抽取/更新状态"

        captured: dict = {}
        try:
            _run_compaction(
                config, window.store, window.session, "关掉扮演之后的摘要", captured,
                scene_anchor=last["scene_anchor"], messages=window.session.messages[:-1],
                prev_summary=last["prev_summary"],
                prev_summary_dropped=last["prev_summary_dropped"],
                covered_ids=tuple(last["covered_ids"]),
                roleplay_active=last["roleplay_active"])
        finally:
            window.store.flush(timeout=20)

        request = captured["requests"][0]["messages"]
        assert request[0]["content"] == SUMMARY_PROMPT, "关掉扮演时不许追加 STATE_PROMPT"
        assert A_SUMMARY not in request[1]["content"]
        fresh = window.store.load(window.session.session_id, "shenshen")
        assert fresh.summary["scene_rev"] == state_b["scene_rev"], "摘要要盖当前场景身份"
        assert fresh.summary["scene_anchor"] == state_b["anchor"]
        assert fresh.roleplay == state_b, "关掉扮演时压缩不许动状态"

        # 重新打开扮演：B 的状态里没有 A 的人物/线索
        _enable_roleplay(config, scene=SCENE_B, cast="")
        window.input.setPlainText("重新打开扮演")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        system = sent[-1][0]["content"]
        assert STATE_HEADER in system, "重新打开后状态要接着注入"
        for text in (NAME, THREAD, SCENE_A):
            assert text not in system, f"A 场的状态污染了 B：{text}"
        after = window.store.load(window.session.session_id, "shenshen")
        assert "cast" not in after.roleplay and "threads" not in after.roleplay
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---------------------------------------------------------------- 16. 第五轮 P3
def test_covered_for_scene_scales_and_keeps_the_message_order():
    """退役分支的规模用例：锚点靠尾（要扫几乎整段历史）+ 顺序/去重都不许变。"""
    from pet.chat.compaction import covered_for_scene

    messages = _messages(400)
    expected = tuple(f"m{i}" for i in range(1, 390))
    assert covered_for_scene(
        messages, ["m1"], scene_anchor="m390", summary_dropped=True) == expected
    # 原样返回分支（旧摘要保留 / 没有锚点）仍然一个字节都不动
    assert covered_for_scene(messages, ["m1"], scene_anchor="m390") == ("m1",)
    assert covered_for_scene(messages, ["m1"], summary_dropped=True) == ("m1",)


# ---------------------------------------------------------------- 17. 第六轮复核缺陷 A
# 关闭扮演态清空聊天记录之后，状态里的锚点永远找不到：边界要降级成"无边界"，不许停摆。
def test_live_anchor_degrades_when_the_anchor_message_is_gone():
    """压缩用的边界：锚点还在会话里才算数；找不到就空串（无边界 = 从头可摘要）。"""
    from pet.chat.roleplay_state import live_anchor

    session = ChatSession("s1", "shenshen", "p", "sys",
                          messages=[ChatMessage("user", "第一句", message_id="m1")])
    session.roleplay = _state(anchor="m1")
    assert live_anchor(session) == "m1"

    # 没有状态（非扮演会话）：空串，与旧行为一致
    assert live_anchor(ChatSession("s1", "shenshen", "p", "sys")) == ""

    # 清空聊天记录（只清 messages、状态留着）：锚点已经不是边界了
    session.messages.clear()
    assert live_anchor(session) == ""

    # 手工删掉锚点那条消息（极端情形）：同样降级，不许返回一条"找不到的边界"
    session.messages.append(ChatMessage("user", "第二句", message_id="m2"))
    assert live_anchor(session) == ""

    # 锚点还在（未被清空/未被删）：照旧返回它
    session.messages.insert(0, ChatMessage("user", "第零句", message_id="m0"))
    session.roleplay = _state(anchor="m0")
    assert live_anchor(session) == "m0"

    # 状态里没有锚点（只有场景卡信息）：空串
    session.roleplay = {key: value for key, value in _state(anchor="m0").items() if key != "anchor"}
    assert live_anchor(session) == ""


def test_clearing_the_chat_record_with_roleplay_off_still_compacts(tmp_path, monkeypatch):
    """真装配：扮演**关着**清空聊天记录 → 压缩必须照常排上并写摘要。

    修前：关闭态不调 `sync_session` ⇒ 失效锚点不重绑 ⇒ 压缩按 `session.roleplay` 传旧
    锚点 ⇒ `_scene_boundary` 永远找不到那条消息 ⇒ 计划为空 ⇒ 从此不再压缩（永久停摆）。
    """
    from pet.chat import widgets as chat_widgets
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    _auto_confirm_clear(monkeypatch, chat_widgets)
    config = Config(tmp_path)
    _enable_roleplay(config)
    config.set("chat_compact_trigger_messages", 20)
    config.set("chat_compact_keep_recent", 4)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction",
                        lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda *_args: None)
    try:
        window.input.setPlainText("清空前唯一一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        dead_anchor = window.session.roleplay["anchor"]
        assert dead_anchor

        config.set("roleplay_enabled", False)   # 关掉扮演（状态按设计保留）
        window.clear_session()                  # 清空聊天记录：只清 messages
        assert window.session.messages == []
        assert window.session.roleplay["anchor"] == dead_anchor

        for index in range(22):
            window.input.setPlainText(f"清空之后第{index}句")
            send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)

        last = calls[-1]
        assert last["roleplay_active"] is False
        assert last["scene_anchor"] == "", "失效锚点要降级成「无边界」，否则压缩永久停摆"

        captured: dict = {}
        try:
            _run_compaction(
                config, window.store, window.session, "关着扮演清空之后的摘要", captured,
                scene_anchor=last["scene_anchor"], messages=window.session.messages[:-1],
                prev_summary=last["prev_summary"],
                prev_summary_dropped=last["prev_summary_dropped"],
                covered_ids=tuple(last["covered_ids"]),
                roleplay_active=last["roleplay_active"],
                expect_identity=last["expect_identity"])
        finally:
            window.store.flush(timeout=20)

        body = captured["requests"][0]["messages"][1]["content"]
        assert "清空之后第0句" in body, "本场的消息必须进摘要请求"
        assert "清空前唯一一句" not in body, "已删掉的旧消息不许出现在请求里"
        assert dead_anchor not in body

        fresh = window.store.load(window.session.session_id, "shenshen")
        assert fresh.summary["text"] == "关着扮演清空之后的摘要"
        assert fresh.summary["covered"], "本场的消息要被这次摘要覆盖"
        assert dead_anchor not in fresh.summary["covered"], "死锚点的 id 不该再进 covered"
        assert fresh.summary["scene_anchor"] == dead_anchor, "摘要盖的仍是真实状态的场景身份"
        assert fresh.roleplay["anchor"] == dead_anchor, "关着扮演时压缩不许动状态"
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_clearing_the_chat_record_with_roleplay_on_still_rebinds_the_anchor(tmp_path, monkeypatch):
    """对照：扮演开着清空聊天记录，走的仍是 `sync_session` 重绑那条老路（不降级）。"""
    from pet.chat import widgets as chat_widgets
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    _auto_confirm_clear(monkeypatch, chat_widgets)
    config = Config(tmp_path)
    _enable_roleplay(config)
    config.set("chat_compact_trigger_messages", 20)
    config.set("chat_compact_keep_recent", 4)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction",
                        lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda *_args: None)
    try:
        window.input.setPlainText("清空前唯一一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        dead_anchor = window.session.roleplay["anchor"]

        window.clear_session()
        window.input.setPlainText("清空之后第一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)

        rebound = window.session.roleplay["anchor"]
        assert rebound != dead_anchor, "扮演开着时锚点必须重绑"
        assert any(m.message_id == rebound for m in window.session.messages)
        assert calls[-1]["scene_anchor"] == rebound, "重绑后的边界照旧交给压缩"
        assert calls[-1]["roleplay_active"] is True
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


# ---------------------------------------------------------------- 18. 第七轮复核缺陷 A
# 派发时的场景身份必须与"可用裁切边界"分开传：边界可以是空串，身份不能丢。
def _rebound_messages(count: int, prefix: str = "清空之后") -> list[ChatMessage]:
    """清空聊天记录之后重新聊出来的消息（id 用 n 前缀，与旧场不撞车）。"""
    return [
        ChatMessage("user" if index % 2 else "assistant",
                    f"{prefix}第{index}条", message_id=f"n{index}")
        for index in range(1, count + 1)
    ]


class _RecordingProvider:
    """只记请求、回放固定正文的压缩 provider（网络边界替身）。"""

    def __init__(self, reply: str = "摘要"):
        self.reply = reply
        self.requests: list[dict] = []

    def _complete_json(self, payload, provider_config, response_holder):
        self.requests.append(payload)
        return {"content": self.reply}


def test_dispatch_scene_separates_the_boundary_from_the_identity():
    """真值表：边界可能因为锚点失效而变空，**身份不许跟着丢**；没有状态则两者都空。"""
    from pet.chat.roleplay_state import dispatch_scene

    session = ChatSession("s1", "shenshen", "p", "sys",
                          messages=[ChatMessage("user", "第一句", message_id="m1")])
    state = _state(anchor="m1")
    session.roleplay = state
    assert dispatch_scene(session) == ("m1", (state["scene_rev"], "m1"))

    # 清空聊天记录（扮演关着、状态留着）：边界没了，身份还在 —— 后台要靠它判断"还是不是这一场"
    session.messages.clear()
    assert dispatch_scene(session) == ("", (state["scene_rev"], "m1"))

    # 没有状态（非扮演会话）：两者都空 ⇒ 后台不新增任何检查，逐字节旧行为
    assert dispatch_scene(ChatSession("s1", "shenshen", "p", "sys")) == ("", ("", ""))


class _StoreRebindingAtRead:
    """在后台**第一次读会话**时，先模拟"用户重开扮演并发了一条消息"（`sync_session` 重绑）。

    确定性钩子：不靠 sleep、不靠线程时序——`_run` 读到状态的那一刻正好在这份替身完成
    重绑之后。
    """

    def __init__(self, store, message_id: str = "n23"):
        self._store = store
        self._armed = True
        self._message_id = message_id
        self.rebound: dict = {}

    def load(self, session_id, character_id=None):
        if self._armed:
            self._armed = False
            fresh = self._store.load(session_id, character_id)
            fresh.messages.append(
                ChatMessage("user", "重新打开扮演", message_id=self._message_id))
            fresh.roleplay = sync_session(
                fresh, scene=SCENE_A, cast=CAST_A, anchor=self._message_id)[0]
            self.rebound = dict(fresh.roleplay)
            self._store.save(fresh)
            self._store.flush(timeout=20)
        return self._store.load(session_id, character_id)

    def save(self, session):
        return self._store.save(session)

    @property
    def root(self):
        return self._store.root


def test_a_dispatched_compaction_dies_when_the_scene_is_rebound_before_the_read(tmp_path):
    """关闭态清空（空边界）→ 派发 → 后台读状态前用户重开扮演：这一批作废。

    修前：派发只传了"可用裁切边界"= 空串，后台的身份闸（`bound and ...`）被跳过，
    于是把旧批消息的摘要盖成**新场**的身份；开启态的下一次压缩就会把旧内容抽进新场的
    `cast`/`threads`。修后：派发身份一起传下去，不一致就放弃（不写摘要、不写状态）。
    """
    from pet.chat.compaction import _run
    from pet.chat.roleplay_state import dispatch_scene, scene_identity
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    session.roleplay = _state(anchor="m1")
    assert store.save(session) and store.flush(timeout=20)

    # 扮演关着 + 清空聊天记录：状态留着（锚点 m1 已失效），消息换成清空之后那一批
    live = store.load(session.session_id, "shenshen")
    live.messages = _rebound_messages(22)
    assert store.save(live) and store.flush(timeout=20)

    dispatched = store.load(session.session_id, "shenshen")
    scene_anchor, expect_identity = dispatch_scene(dispatched)
    assert scene_anchor == "", "锚点已失效 → 没有裁切边界"
    assert expect_identity == (_state(anchor="m1")["scene_rev"], "m1"), "身份必须还在"

    hooked = _StoreRebindingAtRead(store)
    provider = _RecordingProvider("不该出现的摘要")
    _run(
        dispatched.session_id, "shenshen", dispatched.messages[:-4], (),
        "", provider, cfg.chat_settings().active_config, hooked, None,
        scene_anchor, roleplay_active=False, expect_identity=expect_identity,
    )

    assert provider.requests == [], "场景已经换了，一个请求都不该发"
    fresh = store.load(dispatched.session_id, "shenshen")
    assert fresh.summary == {}, "不许写摘要（否则旧批内容会被盖成新场身份）"
    assert scene_identity(fresh.roleplay) == scene_identity(hooked.rebound), \
        "状态必须是重绑后的那一场（本轮一个字节都不许动它）"
    assert "cast" not in fresh.roleplay and "threads" not in fresh.roleplay

    # 下一次（身份一致）照常压缩：摘要盖上重绑后的身份
    live = store.load(dispatched.session_id, "shenshen")
    live.messages.extend(_rebound_messages(31)[23:])  # n24..n31
    assert store.save(live) and store.flush(timeout=20)
    live = store.load(dispatched.session_id, "shenshen")
    current = scene_identity(live.roleplay)
    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, live, f"重建之后的摘要\n【状态】\n在场人物：{NAME_B}：管着天台的门",
            captured, scene_anchor=current[1], messages=live.messages[:-1],
            covered_ids=(), roleplay_active=True, expect_identity=current)
    finally:
        store.flush(timeout=20)
    after = store.load(dispatched.session_id, "shenshen")
    assert after.summary["text"] == "重建之后的摘要"
    assert after.summary["scene_anchor"] == current[1]
    assert after.summary["scene_rev"] == current[0]


def test_an_empty_boundary_with_a_matching_identity_still_compacts(tmp_path):
    """空边界 + 身份一致（关闭态清空后正常继续）→ 照常压缩，不算"场景变了"。"""
    from pet.chat.roleplay_state import dispatch_scene
    from pet.chat.session_store import SessionStore

    cfg = _compaction_config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "prompt")
    session.messages = _scene_messages("A场景", 1, 22)
    session.roleplay = _state(anchor="m1")
    assert store.save(session) and store.flush(timeout=20)
    live = store.load(session.session_id, "shenshen")
    live.messages = _rebound_messages(22)
    assert store.save(live) and store.flush(timeout=20)

    dispatched = store.load(session.session_id, "shenshen")
    scene_anchor, expect_identity = dispatch_scene(dispatched)
    captured: dict = {}
    try:
        _run_compaction(
            cfg, store, dispatched, "关着扮演清空之后的摘要", captured,
            scene_anchor=scene_anchor, messages=dispatched.messages[:-1],
            covered_ids=(), roleplay_active=False, expect_identity=expect_identity)
    finally:
        store.flush(timeout=20)

    assert scene_anchor == ""
    assert "清空之后第1条" in captured["requests"][0]["messages"][1]["content"]
    fresh = store.load(dispatched.session_id, "shenshen")
    assert fresh.summary["text"] == "关着扮演清空之后的摘要"
    assert fresh.summary["scene_anchor"] == expect_identity[1], "摘要盖的是真实状态的场景身份"


def test_the_window_dispatches_the_dispatch_time_identity(tmp_path, monkeypatch):
    """真装配：装配口把（裁切边界，派发身份）一起交出去——关闭态清空后边界为空、身份还在。"""
    from pet.chat import widgets as chat_widgets
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    _auto_confirm_clear(monkeypatch, chat_widgets)
    config = Config(tmp_path)
    _enable_roleplay(config)
    config.set("chat_compact_trigger_messages", 20)
    config.set("chat_compact_keep_recent", 4)
    window = ChatWindow(config, "shenshen")
    calls: list = []
    monkeypatch.setattr(chat_widgets, "schedule_compaction",
                        lambda **kw: calls.append(kw) or False)
    record_requests(monkeypatch, window, lambda *_args: None)
    try:
        window.input.setPlainText("清空前唯一一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)
        dead_anchor = window.session.roleplay["anchor"]
        dead_rev = window.session.roleplay["scene_rev"]

        config.set("roleplay_enabled", False)
        window.clear_session()
        window.input.setPlainText("清空之后第一句")
        send_and_wait(window, window.send_message)
        assert window.store.flush(timeout=20)

        last = calls[-1]
        assert last["scene_anchor"] == "", "锚点已失效 → 边界降级成空串"
        assert last["expect_identity"] == (dead_rev, dead_anchor), \
            "身份必须照旧传下去（否则后台无法判断场景有没有变）"
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()
