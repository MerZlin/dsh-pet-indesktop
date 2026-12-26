# -*- coding: utf-8 -*-
"""W15-D5A：旧 `memory.json` → 记忆服务（三张表）的三步迁移。

要证明的四件事，逐条对 `FEIYU-T0-AGENT-DESIGN.md` §16.2 迁移：

1. **只读导入，保留来源**：条目落 persona 域、`origin=legacy_import`、`importKey` 与
   source namespace 都在，`archived`/`pinned`/命中数按原样过去；旧角色事实**没有**
   被抬成全局用户事实。
2. **坏值只诊断**：结构坏的条目进 `diagnostics`（`entry_not_object` / `missing_text` /
   `unknown_layer` / `duplicate_id` / `credential`），且旧文件**一个字节都不改**。
3. **重跑增量 0**：同一份原文再跑一次是重放（`outcome=replayed`，行数不变）。
4. **读路径切换**：回执写出来之后 `legacy_read_stopped()` 为真，`ChatMemory` 的旧
   读路径停止；服务不可用时只诊断、**不写回执**（半成品回执会让下一轮以为迁完了）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.chat import memory_client as mc  # noqa: E402
from pet.chat import memory_migration as mm  # noqa: E402
from pet.chat.memory import ChatMemory  # noqa: E402
from tests.helpers.memory_service_fake import FakeMemoryService  # noqa: E402


def seed(config_dir: Path, character: str, entries, *, version: int = 1) -> Path:
    path = config_dir / "sessions" / character / "memory.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": version, "entries": entries}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


LEGACY_ENTRIES = [
    {
        "id": "legacy-1",
        "text": "我喜欢在雨天散步",
        "source": "manual",
        "layer": "fact",
        "keywords": ["雨天", "散步"],
        "created_at": "2026-10-01T00:00:00+08:00",
        "updated_at": "2026-10-02T00:00:00+08:00",
        "hits": 7,
        "pinned": True,
    },
    {
        "id": "legacy-2",
        "text": "旧的不重要的话题",
        "source": "auto",
        "layer": "topic",
        "created_at": "2026-09-01T00:00:00+08:00",
        "updated_at": "2026-09-02T00:00:00+08:00",
        "hits": 1,
        "archived": True,
        "archived_at": "2026-09-20T00:00:00+08:00",
        "archived_reason": "stale_topic",
    },
]


# ---------------------------------------------------------------------------
# ① 只读枚举与导入
# ---------------------------------------------------------------------------


def test_discovery_lists_every_legacy_file_read_only(tmp_path):
    seed(tmp_path, "cat", LEGACY_ENTRIES)
    seed(tmp_path, "dog", LEGACY_ENTRIES[:1])
    before = {path: path.read_bytes() for path in tmp_path.rglob("memory.json")}

    sources = mm.discover(tmp_path)
    assert sorted(source.persona_id for source in sources) == ["cat", "dog"]
    assert all(source.read_ok for source in sources)
    assert all(source.digest.startswith("sha256:") for source in sources)
    # 枚举本身不许动旧文件
    assert {path: path.read_bytes() for path in tmp_path.rglob("memory.json")} == before


def test_an_import_keeps_provenance_and_the_old_file_byte_for_byte(tmp_path):
    legacy = seed(tmp_path, "cat", LEGACY_ENTRIES)
    before = legacy.read_bytes()
    service = FakeMemoryService()

    report = mm.run_import(service, config_dir=tmp_path)
    assert report.problems == []
    assert report.receipt_written is True
    assert report.imported == 2

    rows = {row["text"]: row for row in service.rows.values()}
    assert set(rows) == {"我喜欢在雨天散步", "旧的不重要的话题"}
    pinned = rows["我喜欢在雨天散步"]
    assert pinned["scope"] == mc.SCOPE_PERSONA
    assert pinned["scopeId"] == "cat"
    assert pinned["origin"] == mc.ORIGIN_LEGACY_IMPORT
    assert pinned["pinned"] is True
    assert pinned["legacyHits"] == 7
    assert pinned["importKey"].startswith("chat-memory:sessions/cat/memory.json#legacy-1#")
    assert pinned["sourceRefs"][0]["engine"] == "chat-memory"
    archived = rows["旧的不重要的话题"]
    assert archived["status"] == "archived", "归档态原样过去，不复活"
    # 旧角色事实**没有**被抬成共享用户事实
    assert not any(row["scope"] == mc.SCOPE_USER for row in service.rows.values())
    assert legacy.read_bytes() == before, "旧文件一个字节都不许改"


def test_a_second_run_adds_nothing(tmp_path):
    seed(tmp_path, "cat", LEGACY_ENTRIES)
    service = FakeMemoryService()
    first = mm.run_import(service, config_dir=tmp_path)
    rows_after_first = len(service.rows)
    batch_id = first.sources[0]["batchId"]

    second = mm.run_import(service, config_dir=tmp_path)
    assert second.problems == []
    assert len(service.rows) == rows_after_first, "重跑增量必须是 0"
    assert second.sources[0]["outcome"] == "replayed"
    assert second.sources[0]["batchId"] == batch_id


def test_a_bad_value_is_diagnosed_not_repaired(tmp_path):
    broken = list(LEGACY_ENTRIES)
    broken.append("这根本不是一个对象")
    broken.append({"id": "legacy-3", "text": "   "})
    broken.append({"id": "legacy-4", "text": "一条奇怪层级的记忆", "layer": "unknown-layer"})
    broken.append(
        {"id": "legacy-1", "text": "重复 id 的第二条", "layer": "fact"}
    )
    broken.append(
        {"id": "legacy-5", "text": "令牌 sk-ant-abcdefghijklmnopqrstuvwxyz", "layer": "fact"}
    )
    legacy = seed(tmp_path, "cat", broken)
    before = legacy.read_bytes()

    source = mm.read_source(legacy, config_dir=tmp_path)
    reasons = {item["reason"] for item in source.diagnostics}
    assert mm.DIAG_NOT_OBJECT in reasons
    assert mm.DIAG_MISSING_TEXT in reasons
    assert mm.DIAG_UNKNOWN_LAYER in reasons
    assert mm.DIAG_DUPLICATE_ID in reasons
    assert mm.DIAG_CREDENTIAL in reasons
    # 未知层级按 fact 导入（并已诊断），不是丢掉
    assert any(entry["id"] == "legacy-4" for entry in source.entries)
    assert legacy.read_bytes() == before

    service = FakeMemoryService()
    report = mm.run_import(service, config_dir=tmp_path, sources=[source])
    assert report.problems == []
    receipt = mm.read_receipt(tmp_path)
    assert receipt is not None
    diagnostics = receipt["sources"][0]["diagnostics"]
    assert any(item["reason"] == mm.DIAG_UNKNOWN_LAYER for item in diagnostics)


def test_an_unreadable_file_is_a_problem_and_blocks_the_receipt(tmp_path):
    path = seed(tmp_path, "cat", [])
    path.write_bytes(b"{not json")
    service = FakeMemoryService()
    report = mm.run_import(service, config_dir=tmp_path)
    assert report.problems, "读不出来就必须说"
    assert report.receipt_written is False
    assert mm.read_receipt(tmp_path) is None, "半成品回执会让下一轮以为迁完了"
    assert service.rows == {}


def test_a_dead_service_writes_no_receipt(tmp_path):
    seed(tmp_path, "cat", LEGACY_ENTRIES)
    service = FakeMemoryService()
    service.offline = True
    report = mm.run_import(service, config_dir=tmp_path)
    assert report.problems
    assert report.receipt_written is False
    assert mm.legacy_read_stopped(tmp_path) is False


# ---------------------------------------------------------------------------
# ③ 读路径切换
# ---------------------------------------------------------------------------


def test_the_receipt_turns_the_legacy_read_path_off(tmp_path):
    legacy = seed(tmp_path, "cat", LEGACY_ENTRIES)
    assert mm.legacy_stopped_for(legacy) is False

    service = FakeMemoryService()
    mm.run_import(service, config_dir=tmp_path)
    assert mm.legacy_read_stopped(tmp_path) is True
    assert mm.legacy_stopped_for(legacy) is True

    before = legacy.read_bytes()
    memory = ChatMemory(legacy, legacy_stopped=mm.legacy_stopped_for(legacy))
    assert memory.load() == [], "旧读路径必须真的停下"
    assert memory.add("再记一条") is None
    assert legacy.read_bytes() == before

    # 切到服务之后，读的就是服务里的那两条
    served = ChatMemory(legacy, service=service, legacy_stopped=True)
    assert len(served.load()) == 2


# ---------------------------------------------------------------------------
# ② 共享候选 → 用户确认 → 提升到 user 域
# ---------------------------------------------------------------------------


def test_shared_candidates_skip_persona_only_material(tmp_path):
    seed(tmp_path, "cat", LEGACY_ENTRIES)
    service = FakeMemoryService()
    mm.run_import(service, config_dir=tmp_path)
    # 再加一条只属于这个角色的口癖（topic/lesson 不进共享候选）
    service.mutate(
        operation=mc.OP_ADD,
        draft=mc.MemoryDraft(
            scope=mc.SCOPE_PERSONA,
            scope_id="cat",
            kind=mc.KIND_TOPIC,
            text="喜欢用「呢」结尾",
        ),
    )
    candidates = mm.shared_candidates(service, persona_ids=["cat"])
    texts = {record.text for record in candidates}
    assert "我喜欢在雨天散步" in texts
    assert "喜欢用「呢」结尾" not in texts, "口癖/人设不许进共享候选"

    replies = mm.promote(service, candidates)
    assert replies and all(reply.committed for reply in replies)
    shared = [
        record
        for record in service.query(scope=mc.SCOPE_USER).entries
        if record.text == "我喜欢在雨天散步"
    ]
    assert shared, "用户确认过的才允许进 user 域"
    assert shared[0].origin == mc.ORIGIN_EXPLICIT_USER


def test_a_stale_workspace_fact_is_never_offered_as_a_shared_candidate(tmp_path):
    service = FakeMemoryService()
    service.mutate(
        operation=mc.OP_ADD,
        draft=mc.MemoryDraft(
            scope=mc.SCOPE_PERSONA,
            scope_id="cat",
            kind=mc.KIND_FACT,
            text="构建命令是 cargo build",
            source_digest="sha256:aaaa",
            source_path="Makefile",
            observed_at="2026-11-16T01:00:00.000Z",
        ),
    )
    before = mm.shared_candidates(service, persona_ids=["cat"])
    assert [record.text for record in before] == ["构建命令是 cargo build"]

    # persona 域的待复核由权威侧按观察标记（这里直接改行，等价于服务端标了 stale）
    for row in service.rows.values():
        row["review"] = mc.REVIEW_STALE
    after = mm.shared_candidates(service, persona_ids=["cat"])
    assert after == [], "待复核的事实不许被当成可共享的定论"
