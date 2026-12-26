# -*- coding: utf-8 -*-
"""`recall-branches.json` 是撤回分支登记表，不是会话：会话扫描不能把它隔离改名。

回归背景：`message_recall` 把登记表写在 `<配置目录>/sessions[-实例]/assistant/recall-branches.json`，
与会话 JSON 同目录。`SessionStore._scan_sessions_dir` 以前只豁免 `memory.json`，其余
`*.json` 一律进会话列表；刷新 `list()` / `list_meta()` 时登记表解析不成 `ChatSession`，
被当成损坏会话改名成 `recall-branches.corrupt-<ts>.json`，撤回后的分支登记随之消失。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pet.assistant import message_recall as recall_mod
from pet.chat import session_store as ss
from pet.chat.models import ChatMessage
from pet.config import Config

CHARACTER = "assistant"


@pytest.fixture(autouse=True)
def _clean_state():
    recall_mod.reset_memory()
    recall_mod.reset_in_flight()
    yield
    recall_mod.reset_memory()
    recall_mod.reset_in_flight()
    ss.close_all_writers()


def _seed_session(store, session_id="sess-keep"):
    session = store.create(CHARACTER, "", "")
    session.session_id = session_id
    session.messages.append(ChatMessage("user", "开场白"))
    assert store.save(session) is True
    assert store.flush() is True
    return session


@pytest.mark.parametrize("refresh", ["list_meta", "list"])
def test_recall_branches_file_is_not_a_session_and_survives_refresh(tmp_path, refresh):
    """真实写登记表 → 刷新列表：登记表不被改名、不进列表、重启后登记仍在。"""
    config = Config(base=tmp_path)
    store = ss.SessionStore(str(config.dir), "")
    _seed_session(store)

    assert recall_mod.remember_branch(config, "sess-one", "branch:recall-abc") is True
    registry = Path(str(recall_mod._branches_path(config)))
    folder = registry.parent
    assert registry.is_file()
    original = registry.read_bytes()

    rows = getattr(store, refresh)(CHARACTER)
    store.flush()
    assert {row.session_id for row in rows} == {"sess-keep"}

    corrupt = sorted(path.name for path in folder.glob("recall-branches.corrupt-*.json"))
    assert registry.is_file(), f"登记表被会话扫描隔离改名了：{corrupt}"
    assert registry.read_bytes() == original
    assert not corrupt

    recall_mod.reset_memory()  # 模拟重启：内存没有，只能看盘
    assert recall_mod.current_branch(config, "sess-one") == "branch:recall-abc"
    assert recall_mod.branch_record_state(config, "sess-one") == "saved"


def test_reserved_files_do_not_enter_the_session_namespace(tmp_path):
    """保留文件不参与会话命名空间：按同名会话读写删都碰不到登记表与记忆文件。"""
    config = Config(base=tmp_path)
    store = ss.SessionStore(str(config.dir), "")
    _seed_session(store)
    assert recall_mod.remember_branch(config, "sess-one", "branch:recall-abc") is True

    folder = Path(str(recall_mod._branches_path(config))).parent
    registry = folder / recall_mod.BRANCHES_FILE
    memory = folder / "memory.json"
    memory.write_text('{"version": 1, "entries": []}', encoding="utf-8")
    original = registry.read_bytes()
    original_memory = memory.read_bytes()

    assert store.load("recall-branches", CHARACTER) is None
    assert store.load("memory", CHARACTER) is None
    assert registry.read_bytes() == original
    assert memory.read_bytes() == original_memory

    ghost = store.create(CHARACTER, "", "")
    ghost.session_id = "recall-branches"
    assert store.save(ghost) is False
    assert store.delete(ghost) is False
    store.flush()
    assert registry.read_bytes() == original
    assert registry.is_file()
    assert not list(folder.glob("*.corrupt-*"))


def test_corrupt_session_still_isolated_with_reserved_files_present(tmp_path):
    """保留文件被豁免的同时，真实损坏会话仍按原规矩隔离；memory 与旧 sidecar 迁移照旧。"""
    config = Config(base=tmp_path)
    store = ss.SessionStore(str(config.dir), "")
    _seed_session(store)
    _seed_session(store, "migrated")
    assert recall_mod.remember_branch(config, "sess-one", "branch:recall-abc") is True
    folder = Path(str(recall_mod._branches_path(config))).parent
    registry = folder / recall_mod.BRANCHES_FILE
    original = registry.read_bytes()
    memory = folder / "memory.json"
    memory.write_text(json.dumps({"version": 1, "entries": []}), encoding="utf-8")

    bad = folder / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    legacy = folder / "migrated.meta.json"
    migrated_meta = folder / "migrated.meta"
    migrated_meta.rename(legacy)

    metas = store.list_meta(CHARACTER)
    store.flush()

    assert {meta.session_id for meta in metas} == {"sess-keep", "migrated"}
    assert not bad.is_file()
    assert list(folder.glob("bad.corrupt-*.json"))
    assert registry.read_bytes() == original
    assert memory.is_file()
    assert legacy.is_file() is False
    assert migrated_meta.is_file()


def test_single_reserved_filename_criterion_covers_recall_registry():
    """保留文件名判据只有一处，且覆盖 message_recall 的登记文件名。"""
    assert ss._is_reserved_session_file(recall_mod.BRANCHES_FILE)
    assert ss._is_reserved_session_file("MEMORY.JSON")
    assert not ss._is_reserved_session_file("sess-keep.json")
