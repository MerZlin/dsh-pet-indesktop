# -*- coding: utf-8 -*-
"""全局记忆 v2c：索引源（原文/第一人称）+ 纯本地 BM25 + 动作触发 lesson 红线。

能力代号 v2c（`肥鱼Agent-4.5.0规划.md` §A 补），两条硬口径：

1. **语义融合**：按需命中的检索增强。索引永远是条目的**原文/第一人称** ``text``
   ——dsh-memory-semantic 的 64 题基准实测同一套检索下「第三人称纪要建索引」
   Recall@1 **6.3%** vs「原文」**32.8%**，检索质量的差距远大于换算法，所以这条
   写成代码约束（``index_text`` / ``SUMMARY_INDEX_FIELDS``）而不是文档约定；
   默认**纯本地 BM25**，检索全程零网络（隐私红线）。
2. **动作触发红线**：agent 执行动作类工具（写文件 / 受控执行）时按「工具 + 动作
   词汇 + 参数」现算 BM25，命中的 lesson 以**约束块**注入，且该块在不可信标记
   **之外**、必须先于 handler 求值；静态手册（manual 钉的 lesson）进 planner
   system；工具约束永远压过扮演（``prompt.ROLEPLAY_GUIDE`` ⑨）。

测试口径：断言判据（``index_text`` / ``lesson_hits``）与结果（注入文本、审计行）
两层都钉，避免「判据对但注入错」与「注入对但判据错」混为一谈。
"""

from __future__ import annotations

import ast
import json
import socket
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat.memory import ChatMemory
from pet.chat.memory_recall import (
    ACTION_LESSON_TOP_K,
    LESSON_CONSTRAINT_HEAD,
    SUMMARY_INDEX_FIELDS,
    index_text,
    lesson_hits,
    recall,
    render_lesson_block,
    static_lessons,
)
from pet.chat.prompt import ROLEPLAY_GUIDE, roleplay_context

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)
_MODULES = Path(__file__).resolve().parents[1] / "pet" / "chat"


def _entry(entry_id, text, *, layer="lesson", source="auto", **extra):
    entry = {
        "id": entry_id,
        "text": text,
        "layer": layer,
        "source": source,
        "keywords": [],
        "created_at": (NOW - timedelta(days=1)).isoformat(),
        "updated_at": (NOW - timedelta(days=1)).isoformat(),
        "hits": 0,
    }
    entry.update(extra)
    return entry


# ---------------------------------------------------------------- 索引源（原文/第一人称）

def test_index_text_is_the_raw_first_person_text_even_with_a_summary_field():
    """索引源永远是 ``text``（原文/第一人称）；纪要字段只作缺失兜底。"""
    entry = _entry("a", "我不吃辣，别给我放辣椒", text_summary="用户饮食口味偏清淡，忌辛辣")
    assert index_text(entry) == "我不吃辣，别给我放辣椒"
    assert "text" not in SUMMARY_INDEX_FIELDS
    # text 为空才退到纪要字段（降级路径，不是推荐路径）。
    degraded = _entry("b", "", text_summary="用户饮食口味偏清淡")
    assert index_text(degraded) == "用户饮食口味偏清淡"


def test_first_person_text_out_hits_third_person_digest_for_a_colloquial_query():
    """同一件事的两种文本形式：原文命中、第三人称纪要漏掉（6.3% vs 32.8% 的机制）。

    这不是「换检索算法」的差异，而是**索引文本形式**的差异：用户的口语查询
    「辣椒」与原文共享字面 bigram，与正式的第三人称纪要一个都不共享。
    """
    raw = _entry("raw", "我不吃辣，别给我放辣椒")
    digest = _entry("digest", "用户饮食口味偏清淡，忌辛辣刺激")
    assert [e["id"] for e in lesson_hits([raw], "辣椒", now=NOW)] == ["raw"]
    assert [e["id"] for e in lesson_hits([digest], "辣椒", now=NOW)] == []


def test_persisted_summary_keywords_never_replace_the_raw_text_index():
    """带纪要字段的条目，持久化 keywords 可能是按纪要算的——一律回到原文重算。

    这是 v2c 的代码约束：索引源由 ``index_text`` 决定，不由盘上 keywords 决定。
    （反向断言的对照：若照旧信任持久化 keywords，``辣椒`` 这条查询会漏掉它。）
    """
    entry = _entry(
        "a", "我不吃辣，别给我放辣椒",
        text_summary="用户饮食口味偏清淡，忌辛辣",
        keywords=["用户", "饮食", "口味", "辛辣"],
    )
    assert [e["id"] for e in lesson_hits([entry], "辣椒", now=NOW)] == ["a"]
    # 反向对照：把同一份持久化 keywords 当成索引源就查不到（v2c 之前的失败模式）。
    stale = dict(entry)
    stale.pop("text")
    assert lesson_hits([stale], "辣椒", now=NOW) == ()


def test_recall_path_also_indexes_from_raw_text(tmp_path):
    """按需命中（``recall``）与动作检索共用同一个索引源。"""
    entry = _entry(
        "a", "我不吃辣，别给我放辣椒", layer="fact",
        text_summary="用户饮食口味偏清淡，忌辛辣",
        keywords=["用户", "饮食", "口味", "辛辣"],
    )
    result = recall([entry], "辣椒", now=NOW, turn_index=2)
    assert "别给我放辣椒" in result.text


# ---------------------------------------------------------------- 纯本地（隐私红线）

def test_retrieval_never_touches_the_network(monkeypatch):
    """默认零外发：检索与红线网关全程不建 socket、不调 urlopen。"""
    calls: list[str] = []

    def _boom(*args, **kwargs):
        calls.append("network")
        raise AssertionError("v2c 检索不允许发起任何网络调用")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", _boom)

    lessons = [_entry("l1", "写文件前先确认路径在肥鱼工作区里", source="manual")]
    assert lesson_hits(lessons, "写文件 路径", now=NOW)
    assert static_lessons(lessons, now=NOW)
    assert recall([_entry("f1", "我住在杭州", layer="fact")], "杭州", now=NOW,
                  turn_index=2).text
    registry = at.ToolRegistry(
        [at.ToolSpec("fs_write", "写文件",
                     {"type": "object", "properties": {"path": {"type": "string"}},
                      "required": ["path"]},
                     lambda args: at.ToolOutcome("已写入"))],
        lesson_source=lambda: lessons,
    )
    assert registry.run("fs_write", {"path": "C:/工作区/纪要.txt"}).ok
    assert at.planner_prompt(registry)
    assert calls == []


@pytest.mark.parametrize("name", ["memory_recall.py"])
def test_retrieval_module_imports_no_network_stack(name):
    """静态守卫：检索层连网络模块都不许 import（比运行时守卫更早失败）。"""
    tree = ast.parse((_MODULES / name).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint({"socket", "ssl", "http", "urllib", "requests", "aiohttp"})


# ---------------------------------------------------------------- 动作触发 lesson 红线

def _write_registry(lessons, *, calls=None):
    def handler(args):
        if calls is not None:
            calls.append("handler")
        return at.ToolOutcome(f'已写入：{args.get("path", "")}')

    def source():
        if calls is not None:
            calls.append("gate")
        return lessons

    return at.ToolRegistry([
        at.ToolSpec(
            "fs_write", "把文本写进工作区文件",
            {"type": "object",
             "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
             "required": ["path"]},
            handler,
        ),
        at.ToolSpec(
            "fs_read", "读一个文件", {"type": "object",
                                   "properties": {"path": {"type": "string"}},
                                   "required": ["path"]},
            lambda args: at.ToolOutcome("文件内容"),
        ),
    ], lesson_source=source)


def test_lesson_gate_is_evaluated_before_the_action_handler_runs():
    """红线命中发生在动作工具**执行之前**：gate 的输入已被求值，handler 才跑。"""
    calls: list[str] = []
    registry = _write_registry(
        [_entry("l1", "写文件前先确认目标路径在肥鱼工作区里，否则会写到桌面")],
        calls=calls,
    )
    outcome = registry.run("fs_write", {"path": "C:/工作区/纪要.txt", "text": "下周三评审"})
    assert calls == ["gate", "handler"]
    assert outcome.ok
    assert outcome.text.startswith(LESSON_CONSTRAINT_HEAD)
    assert "写文件前先确认目标路径" in outcome.text


def test_constraint_block_sits_outside_the_untrusted_envelope():
    """约束块不能被「不可信内容」包住——否则红线自降等级成资料。"""
    registry = _write_registry([_entry("l1", "写文件前先确认目标路径在肥鱼工作区里")])
    text = registry.run("fs_write", {"path": "C:/工作区/纪要.txt"}).text
    assert text.index(LESSON_CONSTRAINT_HEAD) < text.index(at.UNTRUSTED_HEAD)


def test_only_action_tools_are_gated():
    """只读工具不带红线：写文件/受控执行之外的调用逐字节不变。"""
    registry = _write_registry([_entry("l1", "写文件前先确认目标路径在肥鱼工作区里")])
    read = registry.run("fs_read", {"path": "C:/工作区/纪要.txt"})
    assert read.text.startswith(at.UNTRUSTED_HEAD)
    assert LESSON_CONSTRAINT_HEAD not in read.text


def test_unrelated_action_gets_no_constraint():
    """不相关的 lesson 不许被硬塞进约束块（相对门槛 + 关键词重叠双闸）。"""
    lessons = [
        _entry("l1", "写文件前先确认目标路径在肥鱼工作区里"),
        _entry("l2", "不要在聊天里贴 api key 或密钥"),
    ]
    registry = _write_registry(lessons)
    text = registry.run(
        "fs_write", {"path": "C:/工作区/会议纪要.txt", "text": "下周三评审流程"}).text
    assert "写文件前先确认目标路径" in text
    assert "api key" not in text


def test_action_query_is_bounded_and_never_echoed_into_the_constraint():
    """隐私口径：写入正文只用于**本地**匹配，绝不回显进注入文本。"""
    registry = _write_registry([_entry("l1", "写文件前先确认目标路径在肥鱼工作区里")])
    secret = "PRIVATE-CANARY-9f3c 写文件"
    text = registry.run("fs_write", {"path": "C:/工作区/a.txt", "text": secret}).text
    assert "写文件前先确认目标路径" in text
    assert "PRIVATE-CANARY-9f3c" not in text


def test_lesson_gate_is_read_only_for_the_memory_file(tmp_path):
    """红线网关纯读：一次带约束的动作调用不写盘（memory.json 字节不变）。"""
    store = ChatMemory(tmp_path / "memory.json")
    assert store.add("记住教训：写文件前先确认目标路径在肥鱼工作区里", source="manual")
    before = (tmp_path / "memory.json").read_bytes()
    registry = at.ToolRegistry(
        [at.ToolSpec("fs_write", "写文件",
                     {"type": "object",
                      "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
                      "required": ["path"]},
                     lambda args: at.ToolOutcome("已写入"))],
        lesson_source=lambda: ChatMemory(tmp_path / "memory.json").load(),
    )
    outcome = registry.run("fs_write", {"path": "C:/工作区/纪要.txt", "text": "写文件"})
    assert "写文件前先确认目标路径" in outcome.text
    assert (tmp_path / "memory.json").read_bytes() == before


def test_lesson_gate_writes_an_audit_line_without_the_body(tmp_path):
    """模型可见 ⟺ 已记录：注入一次红线就写一行 ``lesson_gate``，正文不进审计。"""
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    registry = at.ToolRegistry(
        [at.ToolSpec("fs_write", "写文件",
                     {"type": "object",
                      "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
                      "required": ["path"]},
                     lambda args: at.ToolOutcome("已写入"))],
        audit=audit,
        lesson_source=lambda: [_entry("l1", "写文件前先确认目标路径在肥鱼工作区里")],
    )
    registry.run("fs_write", {"path": "C:/工作区/纪要.txt", "text": "PRIVATE-CANARY-9f3c 写文件"})
    lines = [line for line in (tmp_path / "audit.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]
    gate_rows = [json.loads(line) for line in lines
                 if '"lesson_gate"' in line]
    assert len(gate_rows) == 1
    assert gate_rows[0]["args"]["lesson_ids"] == ["l1"]
    assert gate_rows[0]["args"]["gated_tool"] == "fs_write"
    assert "PRIVATE-CANARY-9f3c" not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


def test_lesson_source_failure_never_breaks_the_tool_call():
    """读不到记忆 = 没有红线，工具照常可用（失败方向取可用，不取阻断）。"""
    def broken():
        raise OSError("memory.json 读不了")

    registry = at.ToolRegistry(
        [at.ToolSpec("fs_write", "写文件",
                     {"type": "object", "properties": {"path": {"type": "string"}},
                      "required": ["path"]},
                     lambda args: at.ToolOutcome("已写入"))],
        lesson_source=broken,
    )
    outcome = registry.run("fs_write", {"path": "C:/工作区/a.txt"})
    assert outcome.ok
    assert LESSON_CONSTRAINT_HEAD not in outcome.text


# ---------------------------------------------------------------- 静态手册进 system

def test_static_lessons_are_manual_pinned_and_skip_archived():
    entries = [
        _entry("m1", "绝不把用户隐私写进日志", source="manual"),
        _entry("a1", "写文件前先确认目标路径", source="auto"),
        _entry("m2", "已封存的红线", source="manual", archived=True),
    ]
    assert [e["id"] for e in static_lessons(entries, now=NOW)] == ["m1"]


def test_planner_prompt_carries_static_red_lines_and_precedence():
    """静态手册（manual lesson）进 planner system；动态 lesson 不进。"""
    lessons = [
        _entry("m1", "绝不把用户隐私写进日志", source="manual"),
        _entry("a1", "写文件前先确认目标路径", source="auto"),
    ]
    registry = _write_registry(lessons)
    prompt = at.planner_prompt(registry)
    assert "绝不把用户隐私写进日志" in prompt
    assert "写文件前先确认目标路径" not in prompt
    assert "压过扮演" in prompt
    assert prompt.index("压过扮演") < prompt.index("绝不把用户隐私写进日志")


def test_planner_prompt_without_lessons_is_unchanged():
    """没有红线时 planner 提示词逐字不变（老调用方零成本）。"""
    registry = at.ToolRegistry([
        at.ToolSpec("fs_read", "读文件", {"type": "object",
                                       "properties": {"path": {"type": "string"}}},
                    lambda args: at.ToolOutcome("x")),
    ])
    assert registry.red_lines == ""
    assert LESSON_CONSTRAINT_HEAD not in at.planner_prompt(registry)


def test_render_lesson_block_budgets_and_labels():
    lessons = [_entry("l1", "短红线甲"), _entry("l2", "长" * 500)]
    block = render_lesson_block(lessons)
    assert block.startswith(LESSON_CONSTRAINT_HEAD)
    assert "短红线甲" in block
    assert "长" * 500 not in block          # 超预算的整条丢弃，不截断正文
    assert render_lesson_block([]) == ""


# ---------------------------------------------------------------- 工具约束压过扮演

def test_roleplay_guide_states_that_tool_constraints_win():
    assert "压过扮演" in ROLEPLAY_GUIDE
    assert "压过扮演" in roleplay_context("", "")


def test_controlled_exec_tool_is_gated_too():
    """受控执行（``exec_shell``）与写文件同一道闸：跑命令前也要看到红线。"""
    calls: list[str] = []

    def handler(args):
        calls.append("handler")
        return at.ToolOutcome("测试通过")

    registry = at.ToolRegistry(
        [at.ToolSpec(
            "exec_shell", "按配方执行一条命令",
            {"type": "object", "properties": {"recipe": {"type": "string"}},
             "required": ["recipe"]},
            handler,
        )],
        lesson_source=lambda: [_entry("l1", "跑测试前先确认当前分支不是 main")],
    )
    outcome = registry.run("exec_shell", {"recipe": "pytest"})
    assert outcome.ok
    assert outcome.text.startswith(LESSON_CONSTRAINT_HEAD)
    assert "跑测试前先确认当前分支不是 main" in outcome.text
    assert "exec_shell" in at._ACTION_TOOL_NAMES
    assert "fs_write" in at._ACTION_TOOL_NAMES


def _memory_registry(lessons, *, tool="memory_remember", calls=None):
    """记忆写入类工具的动作闸用例壳子（handler 只记录被调用，不写真文件）。"""
    def handler(args):
        if calls is not None:
            calls.append("handler")
        return at.ToolOutcome(f'已记住：{args.get("text", "")}')

    def source():
        if calls is not None:
            calls.append("gate")
        return lessons

    return at.ToolRegistry([
        at.ToolSpec(
            tool,
            "把一条事实写进跨会话记忆 / 按原文删掉一条",
            {"type": "object",
             "properties": {"text": {"type": "string", "description": "一句话事实"}},
             "required": ["text"]},
            handler,
        ),
    ], lesson_source=source)


@pytest.mark.parametrize("tool", ["memory_remember", "memory_forget"])
def test_memory_tools_are_action_tools(tool):
    """写记忆也是写操作（2026-10-23 主线裁定）：两条记忆工具都在动作集合里。

    `fs_move` 在 4.5.0 加入动作集合：它会**真删掉源文件**，属于不可逆落盘动作。

    这份清单是**显式**的（不跟着实现自动推导），改动作面就必须同步改这里：
    K3 的 `todo_write`、K4B 的五个目录工具、K4C 的两个 Office/PDF 写工具都在
    动作集合里，红线闸与审计才能覆盖到它们。
    """
    assert tool in at._ACTION_TOOL_NAMES
    assert set(at._ACTION_TOOL_NAMES) == {
        "fs_write", "fs_edit", "fs_undo", "fs_move",
        "fs_mkdir", "fs_copy", "fs_delete", "fs_restore", "fs_batch",
        "fs_office_edit", "fs_pdf_create",
        "memory_remember", "memory_forget",
        "exec_shell", "todo_write",
    }


def test_memory_remember_hits_a_class_level_red_line_before_the_handler():
    """「不要记录密钥或密码到记忆里」这类**类级**红线：求值先于 handler、贴在信封外。

    类级红线的语义是「这条规矩讲的就是写记忆这件事」，所以它在该类动作上恒命中
    （失败方向取多贴一次，见 ``_ACTION_VOCAB`` 的注释）；这里同时钉住顺序与位置。
    """
    calls: list[str] = []
    registry = _memory_registry(
        [_entry("m1", "不要记录密钥或密码到记忆里", source="manual")], calls=calls)
    outcome = registry.run("memory_remember", {"text": "我的密码是 hunter2"})
    assert calls == ["gate", "handler"]
    assert outcome.ok
    assert outcome.text.startswith(LESSON_CONSTRAINT_HEAD)
    assert "不要记录密钥或密码到记忆里" in outcome.text
    assert outcome.text.index(LESSON_CONSTRAINT_HEAD) < outcome.text.index(at.UNTRUSTED_HEAD)


def test_memory_remember_hits_a_content_red_line_only_when_the_text_matches():
    """**内容级**红线按正文判别：写到密钥才提醒，写行程不提醒（闸不是无脑注入）。"""
    lessons = [_entry("m1", "我的密码不能外传，任何地方都不许存", source="manual")]
    registry = _memory_registry(lessons)
    hit = registry.run("memory_remember", {"text": "我的密码是 hunter2"})
    assert "我的密码不能外传" in hit.text
    clean = registry.run("memory_remember", {"text": "我下周三去杭州"})
    assert LESSON_CONSTRAINT_HEAD not in clean.text


@pytest.mark.parametrize("tool", ["memory_remember", "memory_forget"])
def test_other_domain_lessons_do_not_ride_along_on_memory_tools(tool):
    """记忆工具不是万能注入器：别的领域的 lesson（git / 桌面）不许跟过来。"""
    lessons = [
        _entry("l1", "跑测试前先确认当前分支不是 main"),
        _entry("l2", "不要在桌面建临时文件"),
    ]
    outcome = _memory_registry(lessons, tool=tool).run(tool, {"text": "我下周三去杭州"})
    assert LESSON_CONSTRAINT_HEAD not in outcome.text


def test_memory_forget_is_gated_before_the_handler():
    """删除记忆不可逆：``memory_forget`` 同样先过闸再动 ``memory.json``。"""
    calls: list[str] = []
    registry = _memory_registry(
        [_entry("m1", "删记忆前先跟用户确认一遍，这个动作不可逆", source="manual")],
        tool="memory_forget", calls=calls)
    outcome = registry.run("memory_forget", {"text": "我对海鲜过敏"})
    assert calls == ["gate", "handler"]
    assert outcome.text.startswith(LESSON_CONSTRAINT_HEAD)
    assert "删记忆前先跟用户确认一遍" in outcome.text


def test_lesson_layer_hits_are_capped():
    lessons = [_entry(f"l{index}", f"写文件红线第 {index} 条：先确认目标路径") for index in range(9)]
    hits = lesson_hits(lessons, "写文件 路径", now=NOW)
    assert 0 < len(hits) <= ACTION_LESSON_TOP_K
