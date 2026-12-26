# -*- coding: utf-8 -*-
"""SPEC-v2c-dream §16 G 族 + §17 整合门禁：注入行为验收。

G6 是本文件的核心：Q4 的冲突短提示必须从**真实** ``memory_payload()`` 入口进，
且**两个不同的 key 分别裁决**（一个 key 只管一对）——手工组装 payload 会绕开
``memory_payload()`` 里"先读裁决再渲染"的那条链，v5 的写法正是这样假绿的。

G3/G4/G5 是 dream 改动 ``is_archived`` 之后必须回归的三项注入行为：
首轮不召回、命中回写、fact 封存过滤。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from pet.chat.memory import ChatMemory, memory_payload, render_injection
from pet.chat.memory_recall import (
    CONFLICT_HINT,
    RECALL_CHAR_LIMIT,
    USER_CHAR_LIMIT,
    conflict_key,
    recall,
    render_user_snapshot,
    text_digest,
)
from pet.chat.models import ChatMessage
from pet.chat.prompt import PromptBuilder

NOW = datetime(2026, 10, 23, 3, 0, tzinfo=timezone.utc)
#: 差异信号必须是规格里的三类之一（数字/否定/极性词）：中文数字不进数字 token，
#: 所以这两对用阿拉伯数字（§7.5.1-4）。
USER_A = "我每天晚上10点整就上床睡觉休息"
USER_B = "我每天晚上11点整就上床睡觉休息"
FACT_A = "我一直以来都住在城东第1号院的老小区"
FACT_B = "我一直以来都住在城西第2号院的老小区"


def _entry(entry_id, text, *, layer="fact", source="manual", hits=1,
           created_at="2026-10-20T00:00:00+00:00",
           updated_at="2026-10-20T00:00:00+00:00", archived=False, **extra):
    entry = {"id": entry_id, "text": text, "source": source, "layer": layer,
             "hits": hits, "created_at": created_at, "updated_at": updated_at,
             "archived": archived}
    entry.update(extra)
    return entry


def _seed(mem, entries):
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(json.dumps({"version": 1, "entries": entries},
                                   ensure_ascii=False), encoding="utf-8")


def _settings():
    from pet.chat.models import ChatSettings

    settings = ChatSettings()
    settings.history_message_limit = 50
    settings.history_char_limit = 100_000
    return settings


def _history():
    return [
        ChatMessage("user", "今天下班好累", NOW - timedelta(minutes=5), "m1"),
        ChatMessage("assistant", "辛苦了，先歇会儿", NOW - timedelta(minutes=4), "m2"),
    ]


# ---------------------------------------------------------------- G1 基线
def test_g1_baseline_contains_v440():
    """基线锁定：v4.4.0（59c8bda3）必须是 HEAD 的祖先。"""
    import subprocess

    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "59c8bda3", "HEAD"],
        cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]),
        capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


#: 名字里带 ``memory_text`` 尾巴、但**不是** G2 管的那个参数的白名单。凡是要放宽，
#: 必须在这里署名并写清它属于哪个模块的哪套契约——不署名就是 G2 回归。
_OTHER_MEMORY_TEXT_PARAMS = {
    # pet/assistant/prompt.py::build_assistant_messages 的形参：它收的是**已经渲染好的
    # 记忆段落文本**，与 chat 侧 PromptBuilder.memory_text 不是同一条路（assistant
    # 有自己的 memory_payload 管线）。只是名字里恰好含 memory_text。
    "related_memory_text",
}

#: 署过名的形参**允许出现的地方**：定义处一个，以及它的调用方。
#:
#: 2026-12-01：原来这里写死"只许出现在 `pet/assistant/prompt.py`"，而
#: `pet/assistant/harness_context.py` 是这个函数的**正式调用方**（Harness 那一轮的
#: prompt facts 就在那里装配，`related_memory_text=_related_memory(...)`），于是守卫
#: 把正常调用点判成违规。守卫的本意是"名字里带 memory_text 的新路径必须署名"——那条
#: 继续由 `_OTHER_MEMORY_TEXT_PARAMS` 守；出现地点放宽到「定义处 + 已知调用方」，
#: 第三个地方出现仍要红。
_MEMORY_TEXT_PARAM_HOMES = frozenset({
    "pet/assistant/prompt.py",          # 定义
    "pet/assistant/harness_context.py",  # Harness 那一轮的调用方
})


def _git_grep(pattern: str, root) -> list[str]:
    import subprocess

    result = subprocess.run(
        ["git", "grep", "-n", "-E", pattern, "--", "pet/"],
        cwd=str(root), capture_output=True, text=True)
    return [line for line in result.stdout.splitlines() if line.strip()]


def test_g2_only_payload_entry_is_used():
    """G2-②：不得有调用方传 ``memory_text=``（只有 prompt.py 内部那几行）。

    判据按**标识符边界**取，而不是裸子串：裸 ``memory_text=`` 会被
    ``related_memory_text=``（pet/assistant/prompt.py 的另一个形参，另一套契约）
    误命中，于是这条守卫变成"名字里带 memory_text 就不许存在"。两段一起查：
    ① 精确的 ``memory_text=`` 只许出现在 pet/chat/prompt.py；② 任何 ``xxx_memory_text=``
    的标识符都必须在 ``_OTHER_MEMORY_TEXT_PARAMS`` 里署过名。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]

    exact = _git_grep(r"(^|[^A-Za-z0-9_])memory_text=", root)
    for line in exact:
        assert "pet/chat/prompt.py" in line.replace("\\", "/"), line

    suffixed = _git_grep(r"[A-Za-z0-9_]memory_text=", root)
    for line in suffixed:
        path, _lineno, text = line.split(":", 2)
        name = text.split("memory_text=", 1)[0].rsplit(" ", 1)[-1]
        identifier = f"{name}memory_text"
        assert identifier in _OTHER_MEMORY_TEXT_PARAMS, (
            f"未署名的 memory_text 系参数 {identifier}：{line}")
        assert path.replace("\\", "/") in _MEMORY_TEXT_PARAM_HOMES, (
            f"{identifier} 只属于 assistant 那一套契约（定义处 + 已知调用方），"
            f"出现在第三个地方就要重新论证：{line}")


# ---------------------------------------------------------------- G3 首轮不召回
def test_g3_first_turn_has_no_recall_section(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("u1", "我喜欢喝乌龙茶", layer="user"),
                _entry("f1", "我在城东上班", layer="fact")])
    payload = memory_payload(mem, True)
    builder = PromptBuilder()
    messages = builder.build_messages(_settings(), "cat", [], "我在城东上班怎么样",
                                      now=NOW, memory_payload=payload)
    system = messages[0]["content"]
    assert "【关于用户的记忆】" in system
    assert "【相关记忆】" not in system          # 首轮不召回


# ---------------------------------------------------------------- G4 命中回写
def test_g4_recall_hits_are_written_back(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("f1", "用户不吃香菜因为过敏", layer="fact", source="auto", hits=1)])
    payload = memory_payload(mem, True)
    PromptBuilder().build_messages(_settings(), "cat", _history(), "香菜过敏怎么办",
                                   now=NOW, memory_payload=payload)
    assert mem.flush_hits(5.0) is True
    stored = {entry["id"]: entry for entry in
              json.loads(mem.path.read_text(encoding="utf-8"))["entries"]}
    assert stored["f1"]["hits"] == 2
    assert "last_hit_at" in stored["f1"]          # P5 之后所有层都有


# ---------------------------------------------------------------- G5 fact 封存过滤
def test_g5_archived_fact_is_filtered_everywhere(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [
        _entry("f1", "我住在城东的老小区", layer="fact", archived=True),
        _entry("f2", "我住在城西的新小区", layer="fact"),
        _entry("u1", "我喜欢喝乌龙茶", layer="user"),
    ])
    entries = mem.load()
    assert "我住在城东的老小区" not in render_injection(entries)
    assert "f1" not in [entry["id"] for entry in recall(
        entries, "住在城东的老小区", now=NOW).entries]
    # user 层不会被封存：样例断言过滤条件按层正确
    snapshot = render_user_snapshot(entries, now=NOW)
    assert "我喜欢喝乌龙茶" in snapshot


# ---------------------------------------------------------------- G6 Q4 全链路
def _g6_library(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json")
    entries = [
        _entry("u1", USER_A, layer="user"),
        _entry("u2", USER_B, layer="user"),
        _entry("f1", FACT_A, layer="fact"),
        _entry("f2", FACT_B, layer="fact"),
    ]
    _seed(mem, entries)
    key_user = conflict_key(entries[0], entries[1])
    key_fact = conflict_key(entries[2], entries[3])
    assert key_user != key_fact
    return mem, entries, key_user, key_fact


def _pair(entry_a, entry_b):
    return {"a": entry_a["id"], "b": entry_b["id"],
            "a_digest": text_digest(entry_a["text"]),
            "b_digest": text_digest(entry_b["text"])}


def _sections(system: str) -> tuple[str, str]:
    """把 system 切成 (user 段, 命中段)：两段各自数提示，避免互相顶替。"""
    user_marker = "【关于用户的记忆】"
    recall_marker = "【相关记忆】"
    user_part = ""
    recall_part = ""
    if user_marker in system:
        tail = system.split(user_marker, 1)[1]
        user_part = user_marker + tail.split(recall_marker, 1)[0]
    if recall_marker in system:
        recall_part = recall_marker + system.split(recall_marker, 1)[1]
    return user_part, recall_part


def _system_text(mem, query="我晚上几点睡比较好"):
    payload = memory_payload(mem, True)
    messages = PromptBuilder().build_messages(
        _settings(), "cat", _history(), query, now=NOW, memory_payload=payload)
    return payload, messages[0]["content"]


def test_g6_conflict_hint_goes_through_real_payload_and_two_keys(tmp_path):
    mem, entries, key_user, key_fact = _g6_library(tmp_path)

    # ③ 基线：两段都带提示（从真实 memory_payload() 入口进）
    payload, system = _system_text(mem, "我住在城东还是城西好")
    user_part, recall_part = _sections(system)
    assert CONFLICT_HINT in payload.text            # user 段（两条都在注入里）
    assert user_part.count(CONFLICT_HINT) == 2
    assert recall_part.count(CONFLICT_HINT) == 2    # 命中段两条都在（top-3 内）
    assert payload.dismissed == frozenset()

    # ④ 只裁决 user 那一对 → user 段的提示消失、命中段的 fact 提示仍在
    assert mem.record_decision("dismissed", key_user,
                               pair=_pair(entries[0], entries[1]), now=NOW) is True
    payload, system = _system_text(mem, "我住在城东还是城西好")
    user_part, recall_part = _sections(system)
    assert CONFLICT_HINT not in payload.text
    assert user_part.count(CONFLICT_HINT) == 0
    assert recall_part.count(CONFLICT_HINT) == 2    # 一个 key 只管一对
    assert payload.dismissed == frozenset({key_user})

    # 再裁决 fact 那一对 → 两段都消失
    assert mem.record_decision("dismissed", key_fact,
                               pair=_pair(entries[2], entries[3]), now=NOW) is True
    payload, system = _system_text(mem, "我住在城东还是城西好")
    assert CONFLICT_HINT not in payload.text
    assert CONFLICT_HINT not in system
    assert payload.dismissed == frozenset({key_user, key_fact})

    # ⑤ 删掉裁决文件 → 两段提示都回来（防"两段都空"的假绿）
    (mem.dream_dir / "dream-decisions.json").unlink()
    payload, system = _system_text(mem, "我住在城东还是城西好")
    user_part, recall_part = _sections(system)
    assert user_part.count(CONFLICT_HINT) == 2
    assert recall_part.count(CONFLICT_HINT) == 2


def test_g6_budget_and_break_behaviour(tmp_path):
    """⑥ 提示占用既有预算：加提示后放不下的那条整条丢弃，段长仍 ≤ 上限。"""
    mem = ChatMemory(tmp_path / "memory.json")
    filler = []
    # 用长 user 条目把预算吃到临界，再放一对冲突
    for index in range(12):
        filler.append(_entry(f"u{index}", "我" + ("很在意这件事" * 3) + f"第{index}条",
                             layer="user"))
    filler.append(_entry("c1", USER_A, layer="user"))
    filler.append(_entry("c2", USER_B, layer="user"))
    _seed(mem, filler)
    text = render_user_snapshot(mem.load(), now=NOW)
    assert len(text) <= USER_CHAR_LIMIT
    # 加提示不会让段变长（它是"先拼提示再判上限"，放不下就整条丢）
    text_hint = render_user_snapshot(mem.load(), now=NOW, dismissed=frozenset())
    assert len(text_hint) <= USER_CHAR_LIMIT
    recall_text = recall(mem.load(), "我在意的事", now=NOW, turn_index=2).text
    assert len(recall_text) <= RECALL_CHAR_LIMIT


def test_g6_side_gone_or_archived_removes_hint(tmp_path):
    """⑦ 反证：对侧被封存 → 提示消失，且该条目本身按 is_archived 被排除。"""
    mem, entries, _key_user, _key_fact = _g6_library(tmp_path)
    payload, system = _system_text(mem, "我住在城东还是城西好")
    _user_part, recall_part = _sections(system)
    assert recall_part.count(CONFLICT_HINT) == 2
    mem.set_archived("f2", True)
    payload, system = _system_text(mem, "我住在城东还是城西好")
    user_part, recall_part = _sections(system)
    assert FACT_B not in system
    assert recall_part.count(CONFLICT_HINT) == 0    # 封存 = 用户已裁决，不再提示
    assert user_part.count(CONFLICT_HINT) == 2      # user 那一对不受影响
    # 对侧被删 → 提示同样消失
    mem.remove("u2")
    payload, system = _system_text(mem, "我晚上几点睡比较好")
    assert CONFLICT_HINT not in system


# ---------------------------------------------------------------- D 族（隐私）
def test_d1_no_provider_and_no_network(tmp_path, monkeypatch):
    import socket

    def boom(*args, **kwargs):
        raise AssertionError("dream 不许联网")

    monkeypatch.setattr(socket, "socket", boom)
    from pet.chat.memory_dream import run_once

    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", "同一句很长的重复内容甲", source="auto"),
                _entry("a2", "同一句很长的重复内容甲 ", source="auto")])
    result = run_once(mem, config={}, now=NOW)
    assert result.ok is True


def test_d3_audit_never_contains_dialogue_text(tmp_path):
    from pet.chat.memory_dream import run_once

    marker = "MARKER_XYZ_ONLY_IN_DIALOGUE"
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("a1", "同一句很长的重复内容甲", source="auto"),
                _entry("a2", "同一句很长的重复内容甲 ", source="auto")])
    run_once(mem, config={}, now=NOW)
    audit = (mem.dream_dir / "dream-audit.jsonl").read_text(encoding="utf-8")
    assert marker not in audit


def test_d4_audit_and_state_texts_are_truncated(tmp_path):
    from pet.chat.memory_dream import run_once

    mem = ChatMemory(tmp_path / "memory.json")
    long_text = "同一句非常长的重复内容" * 12
    _seed(mem, [_entry("a1", long_text, source="auto"),
                _entry("a2", long_text + " ", source="auto")])
    run_once(mem, config={}, now=NOW)
    for line in (mem.dream_dir / "dream-audit.jsonl").read_text(
            encoding="utf-8").splitlines():
        event = json.loads(line)
        if "text" in event:
            assert len(event["text"]) <= 40
    state = json.loads((mem.dream_dir / "dream-state.json").read_text(encoding="utf-8"))
    for row in state["suggestions"]:
        assert len(row["text_a"]) <= 40 and len(row["text_b"]) <= 40


def test_d5_dream_dir_sits_next_to_memory_json(tmp_path):
    from pet.chat.memory_dream import run_once

    mem = ChatMemory(tmp_path / "sessions" / "cat" / "memory.json")
    _seed(mem, [_entry("a1", "同一句很长的重复内容甲", source="auto"),
                _entry("a2", "同一句很长的重复内容甲 ", source="auto")])
    run_once(mem, config={}, now=NOW)
    assert mem.dream_dir == mem.path.parent / ".dream"
    assert mem.dream_dir.parent == mem.path.parent
