# -*- coding: utf-8 -*-
"""SPEC-v2c-dream §3 前置修复 P1–P5 的回归用例（F1–F6）。

这五条是 v2a/v2a-fix 留下的既有缺陷，dream 的「manual 永不当 loser」「lesson
永不封存」两条红线建立在它们之上：

- P1：``add()`` 重钉已有 auto 文本要升 ``source="manual"``；
- P2：``is_archived`` / ``archive_stale_topics`` 不排除 manual（手动钉的 topic
  不能因为 14 天没被召回就自己消失）；
- P3：``_enforce_limits`` 的淘汰键要带「受保护」前置分量（manual / lesson 优先
  保留，全库只剩受保护条目时才淘汰并告警）；
- P4：无 layer 的手动重钉要解除 fact 的软封存；
- P5：``_apply_hit_batch`` 与 ``load()`` 的 ``last_hit_at`` 扩到所有层
  （fact 封存的活跃时间来源）。

每条用例在改前都是红的（P1/P4 红在 source 与 archived，P2 红在 is_archived，
P3 红在淘汰集合，P5 红在 last_hit_at 键不存在）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from pet.chat.memory import ChatMemory
from pet.chat.memory_recall import (
    TOPIC_ARCHIVE_DAYS,
    archive_stale_topics,
    is_archived,
)

_START = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _clock(start=_START):
    state = {"now": start}

    def tick():
        value = state["now"]
        state["now"] = value + timedelta(minutes=1)
        return value

    return tick


def _raw(path):
    return json.loads(path.read_text(encoding="utf-8"))["entries"]


# ---------------------------------------------------------------- F1（P1）
def test_f1_add_bumps_existing_auto_entry_to_manual(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    assert mem.apply_ops([{"op": "ADD", "text": "我不吃辣", "layer": "fact"}]) is True
    before = _raw(mem.path)[0]
    assert before["source"] == "auto"
    assert before["hits"] == 1

    result = mem.add("我不吃辣")
    assert result is not None
    entry, created = result
    assert created is False
    assert entry["source"] == "manual"
    assert entry["hits"] == 2
    assert entry["text"] == "我不吃辣"
    # 盘上同源
    after = _raw(mem.path)[0]
    assert after["source"] == "manual"
    assert after["hits"] == 2


# ---------------------------------------------------------------- F2（P2）
def test_f2_manual_topic_survives_implicit_staleness(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    mem.add("下周面试", layer="topic")
    entries = _raw(mem.path)
    stale = datetime.now(timezone.utc) - timedelta(days=TOPIC_ARCHIVE_DAYS + 16)
    entries[0]["last_hit_at"] = stale.isoformat()
    entries[0]["created_at"] = stale.isoformat()
    entries[0]["updated_at"] = stale.isoformat()
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")

    loaded = mem.load()
    assert loaded[0]["source"] == "manual"
    assert is_archived(loaded[0]) is False
    assert archive_stale_topics(loaded) is False
    assert "archived" not in loaded[0]


def test_f2_auto_topic_still_archives(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    mem.apply_ops([{"op": "ADD", "text": "下周面试", "layer": "topic"}])
    entries = _raw(mem.path)
    stale = datetime.now(timezone.utc) - timedelta(days=TOPIC_ARCHIVE_DAYS + 16)
    entries[0]["last_hit_at"] = stale.isoformat()
    entries[0]["created_at"] = stale.isoformat()
    entries[0]["updated_at"] = stale.isoformat()
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")

    loaded = mem.load()
    assert loaded[0]["source"] == "auto"
    assert is_archived(loaded[0]) is True
    # 用盘上原始条目（load() 的副本已把超期 topic 标成 archived）
    raw = _raw(mem.path)
    assert archive_stale_topics(raw) is True
    assert raw[0]["archived"] is True


def test_f2_explicit_archived_still_respected_for_manual(tmp_path):
    """存量数据口径：盘上显式 ``archived=true`` 的 manual topic 仍算归档。"""
    entry = {"id": "a1", "text": "下周面试", "source": "manual",
             "layer": "topic", "archived": True, "hits": 1}
    assert is_archived(entry) is True


# ---------------------------------------------------------------- F3（P3）
def test_f3_mixed_library_evicts_only_auto_entries(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    # 200 条 auto 直接预置在盘上（一次性写入，避开 apply_ops 把整批新增放进
    # protected 的基线缺口——§18.3-6 登记为不在本轮修的行为）。
    seeded = [
        {"id": f"auto{index:03d}", "text": f"自动记忆第{index}号内容", "source": "auto",
         "layer": "fact", "keywords": [], "created_at": _START.isoformat(),
         "updated_at": _START.isoformat(), "hits": 1}
        for index in range(200)
    ]
    mem.path.write_text(json.dumps({"version": 1, "entries": seeded}), encoding="utf-8")
    # 3 条 manual（低 hits、最老）：每次 add 都触发一次限额淘汰。
    for index in range(3):
        mem.add(f"手钉的记忆{index}", layer="fact")
    entries = mem.load()
    manual_ids = {e["id"] for e in entries if e["source"] == "manual"}
    assert len(manual_ids) == 3
    assert len(entries) == mem.max_entries
    # 3 条 manual 全部存活（淘汰的是 auto）
    assert manual_ids <= {e["id"] for e in entries}
    assert all(e["source"] == "auto" for e in entries if e["id"] not in manual_ids)


def test_f3_all_protected_still_evicts_and_warns(tmp_path, caplog):
    """P3 是「优先保留」，不是「永不删除」：全库只剩受保护条目时照样淘汰。"""
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock(), max_entries=5)
    for index in range(8):
        mem.add(f"手钉第{index}条", layer="lesson")
    entries = mem.load()
    assert len(entries) == 5
    assert all(e["layer"] == "lesson" for e in entries)
    assert any("受保护" in record.message for record in caplog.records)


# ---------------------------------------------------------------- F4（F4 基线不回归）
def test_f4_existing_cap_cases_still_apply(tmp_path):
    """既有两条上限用例的形态（全 manual）在 P3 之后仍成立。"""
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock(), max_entries=10)
    for index in range(5):
        mem.add(f"短条目{index}")
    long_text = "长" * 300
    for index in range(6):
        mem.add(f"{long_text}{index}")
    entries = mem.load()
    assert len(entries) <= 10
    total = sum(len(e["text"]) for e in entries)
    assert total <= mem.max_total_chars or all(
        e["source"] == "manual" for e in entries)


# ---------------------------------------------------------------- F5（P5）
def test_f5_fact_recall_writes_last_hit_at(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    mem.add("我住在城东", layer="fact")
    entry_id = _raw(mem.path)[0]["id"]
    # add() 是手动通道：last_hit_at 只对 topic 写（断言键不存在，§3-P5 的"不改的地方"）
    assert "last_hit_at" not in _raw(mem.path)[0]

    moment = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
    mem.note_recalled([entry_id], now=moment)
    assert mem.flush_hits() is True
    stored = _raw(mem.path)[0]
    assert stored["hits"] == 2
    assert stored["last_hit_at"] == moment.isoformat()


def test_f5_topic_behaviour_unchanged(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    mem.add("下周面试", layer="topic")
    assert "last_hit_at" in _raw(mem.path)[0]


# ---------------------------------------------------------------- F6（P4）
def test_f6_manual_repin_without_layer_unseals_fact(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    mem.apply_ops([{"op": "ADD", "text": "我不吃辣", "layer": "fact"}])
    entries = _raw(mem.path)
    entries[0]["archived"] = True
    entries[0]["archived_at"] = _START.isoformat()
    entries[0]["archived_reason"] = "stale_fact"
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")

    result = mem.add("我不吃辣")          # 不传 layer
    assert result is not None
    entry, created = result
    assert created is False
    assert entry["source"] == "manual"
    assert "archived" not in entry
    assert "archived_at" not in entry
    assert "archived_reason" not in entry
    assert entry["hits"] == 2
    assert entry["text"] == "我不吃辣"

    stored = _raw(mem.path)[0]
    assert "archived" not in stored
    assert is_archived(stored) is False


def test_f6_manual_repin_with_layer_behaves_the_same(tmp_path):
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock())
    mem.apply_ops([{"op": "ADD", "text": "我不吃辣", "layer": "fact"}])
    entries = _raw(mem.path)
    entries[0]["archived"] = True
    mem.path.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")

    result = mem.add("我不吃辣", layer="fact")
    assert result is not None
    assert "archived" not in _raw(mem.path)[0]


# ---------------------------------------------------------------- 淘汰警告
def test_enforce_limits_protects_manual_over_auto_only(tmp_path):
    """受保护条目的前置分量生效：mixed 库里被淘汰的一定是 auto。"""
    mem = ChatMemory(tmp_path / "memory.json", clock=_clock(), max_entries=4)
    seeded = [
        {"id": f"auto{index:02d}", "text": f"自动{index}", "source": "auto",
         "layer": "fact", "keywords": [], "created_at": _START.isoformat(),
         "updated_at": _START.isoformat(), "hits": 1}
        for index in range(6)
    ]
    mem.path.write_text(json.dumps({"version": 1, "entries": seeded}), encoding="utf-8")
    mem.add("手钉一", layer="fact")
    mem.add("手钉二", layer="fact")
    entries = mem.load()
    assert len(entries) == 4
    manual = [e for e in entries if e["source"] == "manual"]
    assert len(manual) == 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
