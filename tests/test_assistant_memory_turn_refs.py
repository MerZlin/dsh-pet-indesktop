# -*- coding: utf-8 -*-
"""M2 的另一半："这一轮到底给了模型哪几条记忆"——只读既有审计，精确匹配，读不到就说原因。

现场（§16.2 的 M2，Sol 裁决 A）：机器事实早就存在（`pet-loop` 每回合写一行
`kind='memory_injected'` 的审计，`detail={turnId, sessionId, refs, omitted, scopes}`），
但**没有任何读口**，页面也就无从显示。本组用例钉住五件事：

1. **精确匹配 `sessionId` + `turnId`**，**不取最近一条**：另一轮（甚至更新的那一轮）的
   记录不许被摆成"这一轮用过这些"。
2. **查不到 ≠ 零注入**：空注入时 Harness 直接不写审计（`record_injection` 第一行
   `return`），写审计失败只发 warning；所以查不到只能说「暂无可核验记录」。
3. **只给历史版本引用**：`refs` 是 `id@revision`，审计里**没有正文**；页面逐行说清
   「本轮用的是第 N 版（现在是第 M 版）」，不拿现在的正文冒充当时那一版。
4. **降级要可读**：缺库 / 旧库缺表 / 锁 / 文件不是 SQLite / 坏 JSON 各有各的话，而且
   **一句都不许读成"没有注入"**。
5. **没有上下文就只有"没有位置"**：会话/回合不在页面手上时不许猜（`STATE_UNBOUND`）。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from pet.assistant import memory_turn_refs as refs


def _store(tmp_path, rows, *, create_table=True):
    database = tmp_path / "harness.sqlite3"
    connection = sqlite3.connect(database)
    try:
        if create_table:
            connection.execute(
                "CREATE TABLE recovery_audit (audit_id INTEGER PRIMARY KEY, at TEXT, "
                "kind TEXT, detail TEXT)")
        for at, kind, detail in rows:
            connection.execute(
                "INSERT INTO recovery_audit (at, kind, detail) VALUES (?,?,?)",
                (at, kind, detail))
        connection.commit()
    finally:
        connection.close()
    return tmp_path


def _detail(turn="t1", session="s1", refs_=("mem:1@2",), omitted=0, scopes=("user",)):
    return json.dumps({
        "turnId": turn, "sessionId": session, "refs": list(refs_),
        "omitted": omitted, "scopes": list(scopes),
    })


# ---------------------------------------------------------------------------
# 1. 精确匹配：不是最近一条
# ---------------------------------------------------------------------------


def test_the_snapshot_matches_session_and_turn_exactly(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T09:00:00.000Z", "memory_injected",
         _detail(turn="t-old", refs_=["mem:old@1"])),
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(turn="t1", refs_=["mem:1@2", "mem:2@5"], omitted=3,
                 scopes=("user", "workspace"))),
        ("2026-11-18T12:00:00.000Z", "memory_injected",
         _detail(turn="t-newer", refs_=["mem:newer@1"])),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")

    assert injected.state == refs.STATE_FOUND, injected.describe()
    assert [ref.raw for ref in injected.refs] == ["mem:1@2", "mem:2@5"], injected.refs
    assert injected.omitted == 3
    assert injected.scopes == ("user", "workspace")
    assert "本轮注入了 2 条" in injected.describe(), injected.describe()


def test_a_later_turn_in_the_same_session_is_not_this_turn(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected", _detail(turn="t1")),
        ("2026-11-18T13:00:00.000Z", "memory_injected",
         _detail(turn="t2", refs_=["mem:later@9"])),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert [ref.raw for ref in injected.refs] == ["mem:1@2"], "拿最近一条顶替了这一轮"


def test_the_same_turn_in_another_session_is_not_this_turn(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(turn="t1", session="s-other", refs_=["mem:other@1"])),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_ABSENT, injected.describe()
    assert injected.refs == ()


def test_other_audit_kinds_are_not_mistaken_for_injections(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "recovery_started", _detail()),
        ("2026-11-18T11:00:01.000Z", "memory_injected", _detail()),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_FOUND, injected.describe()


# ---------------------------------------------------------------------------
# 2. 查不到 ≠ 零注入
# ---------------------------------------------------------------------------


def test_absent_is_never_reported_as_zero_injection(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected", _detail(turn="t-other")),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_ABSENT
    assert "暂无可核验记录" in injected.describe(), injected.describe()
    assert "不等于本轮" in injected.describe(), injected.describe()


def test_without_a_turn_context_there_is_nothing_to_look_at(tmp_path):
    injected = refs.read_injected(str(tmp_path), session_id="", turn_id="")
    assert injected.state == refs.STATE_UNBOUND
    assert "还没有可核对的位置" in injected.describe(), injected.describe()


def test_only_a_turn_without_a_session_is_also_unbound(tmp_path):
    injected = refs.read_injected(str(tmp_path), session_id="", turn_id="t1")
    assert injected.state == refs.STATE_UNBOUND


# ---------------------------------------------------------------------------
# 3. 逐行只给引用
# ---------------------------------------------------------------------------


def test_a_row_note_names_the_revision_that_was_used(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(refs_=["mem:same@2", "mem:moved@3"])),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.row_note("mem:same", 2) == "本轮用过（第 2 版）"
    assert injected.row_note("mem:moved", 9) == "本轮用的是第 3 版（现在是第 9 版）"
    assert injected.row_note("mem:absent", 1) == ""


def test_refs_that_are_not_in_the_page_are_reported_as_references_only(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(refs_=["mem:1@2", "mem:9@4"])),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    unlisted = injected.unlisted(["mem:1"])
    assert [ref.raw for ref in unlisted] == ["mem:9@4"], unlisted


def test_a_malformed_ref_is_counted_not_guessed(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         json.dumps({"turnId": "t1", "sessionId": "s1",
                     "refs": ["mem:1@2", "no-revision-here"], "omitted": 0,
                     "scopes": ["user"]})),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert [ref.raw for ref in injected.refs] == ["mem:1@2"]
    assert injected.unparsed >= 1


# ---------------------------------------------------------------------------
# 4. 五种降级，每一种都说清
# ---------------------------------------------------------------------------


def test_no_store_root_says_so(tmp_path):
    injected = refs.read_injected("", session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_UNAVAILABLE
    assert "store 根" in injected.describe(), injected.describe()


def test_a_missing_database_is_not_an_empty_answer(tmp_path):
    empty = tmp_path / "nothing"
    empty.mkdir()
    injected = refs.read_injected(str(empty), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_UNAVAILABLE
    assert "harness.sqlite3" in injected.describe(), injected.describe()


def test_an_old_database_without_the_table_degrades_readably(tmp_path):
    _store(tmp_path, [], create_table=False)
    connection = sqlite3.connect(tmp_path / "harness.sqlite3")
    connection.execute("CREATE TABLE other (id INTEGER)")
    connection.commit()
    connection.close()

    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_UNAVAILABLE
    assert "recovery_audit" in injected.describe(), injected.describe()


def test_a_file_that_is_not_sqlite_degrades_readably(tmp_path):
    (tmp_path / "harness.sqlite3").write_bytes(b"definitely not a database" * 8)
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_UNAVAILABLE, injected.describe()
    assert injected.describe(), "读不到时一句话都没有"


def test_bad_json_rows_never_become_a_conclusion(tmp_path):
    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected", "{not json"),
        ("2026-11-18T11:00:01.000Z", "memory_injected", "[]"),
    ])
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert injected.state == refs.STATE_ABSENT
    assert "解析不了" in injected.describe(), injected.describe()
    assert "不等于本轮" in injected.describe(), injected.describe()


def test_the_reader_never_writes_to_the_store(tmp_path):
    _store(tmp_path, [("2026-11-18T11:00:00.000Z", "memory_injected", _detail())])
    database = tmp_path / "harness.sqlite3"
    before = database.read_bytes()
    refs.read_injected(str(tmp_path), session_id="s1", turn_id="t1")
    assert database.read_bytes() == before, "只读适配器把库改了"


def test_the_scan_is_bounded(tmp_path):
    rows = [("2026-11-18T10:00:00.000Z", "memory_injected", _detail(turn="t-a"))] * 5
    _store(tmp_path, rows)
    injected = refs.read_injected(str(tmp_path), session_id="s1", turn_id="t-none", limit=3)
    assert injected.state == refs.STATE_ABSENT
    assert injected.scanned == 3, injected.scanned
    assert "最多回看" in injected.describe(), injected.describe()


# ---------------------------------------------------------------------------
# 5. 客户端解析 reviewReason（旧对象仍然是空串）
# ---------------------------------------------------------------------------


def test_the_client_parses_review_reason_and_tolerates_old_payloads():
    from pet.chat.memory_client import MemoryRecord

    fresh = MemoryRecord.from_wire({"id": "mem:1", "review": "stale",
                                    "reviewReason": "source-changed"})
    assert fresh.review_reason == "source-changed"
    assert fresh.needs_review is True

    older = MemoryRecord.from_wire({"id": "mem:2", "review": "fresh"})
    assert older.review_reason == "", "旧对象（没有这个键）不该被当成有原因"


def test_the_reason_code_is_translated_without_claiming_more_than_it_says():
    text = refs.review_reason_text("source-changed")
    assert "来源文件与记录时不同" in text, text
    assert "分不清" in text, text
    assert refs.review_reason_text("") == ""
    assert "some-new-code" in refs.review_reason_text("some-new-code"), (
        "不认识的码要原样念出来，不能编一句人话")


@pytest.mark.parametrize("state", [
    refs.STATE_FOUND, refs.STATE_ABSENT, refs.STATE_UNAVAILABLE, refs.STATE_UNBOUND,
])
def test_every_state_has_a_sentence(state):
    value = refs.InjectedRefs(state=state, note="")
    assert isinstance(value.describe(), str)


# ---------------------------------------------------------------------------
# 6. 页面那一侧的薄接口：接上就逐行说，没接上就不猜
# ---------------------------------------------------------------------------


class _PageConnection:
    """记忆页要的最小连接面（`memory.query` + `runtime.describe`）。"""

    def __init__(self, entries):
        self.entries = [dict(entry) for entry in entries]
        self.calls: list[tuple[str, dict]] = []
        self.instance_facts = None

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceId": "ws:one",
                    "workspaceRoot": "D:/fake/ws"}
        if method == "memory.query":
            scope = payload.get("scope")
            rows = [entry for entry in self.entries if entry["scope"] == scope]
            return {"kind": "memoryQuery", "entries": rows, "truncated": 0,
                    "scopes": [scope]}
        raise AssertionError(f"记忆页不该发 {method}")


def _page_entry(revision=2):
    return {
        "id": "mem:1", "scope": "user", "scopeId": "profile:one", "kind": "fact",
        "text": "这个仓库用 pytest", "status": "active", "review": "fresh",
        "revision": revision, "origin": "explicit_user", "pinned": False,
        "sourceRefs": [{"engine": "harness"}],
    }


def test_the_page_does_not_guess_a_turn_before_it_is_told(tmp_path):
    from pet.assistant import memory_page

    _store(tmp_path, [("2026-11-18T11:00:00.000Z", "memory_injected", _detail())])
    page = memory_page.MemoryPage(_PageConnection([_page_entry()]), store_root=str(tmp_path))
    page.load()

    assert page.injected().state == refs.STATE_UNBOUND
    assert page.turn_note(page.rows()[0]) == "", "没接上下文却说了本轮用过"
    assert "还没有可核对的位置" in page.describe(), page.describe()


def test_after_the_context_is_set_every_row_says_which_revision_was_used(tmp_path):
    from pet.assistant import memory_page

    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(turn="turn:1", session="session:1", refs_=["mem:1@2", "mem:9@4"])),
    ])
    page = memory_page.MemoryPage(_PageConnection([_page_entry(revision=2)]),
                                  store_root=str(tmp_path))
    page.load()
    page.set_turn_context("session:1", "turn:1")

    assert page.turn_note(page.rows()[0]) == "本轮用过（第 2 版）"
    assert "本轮注入了 2 条" in page.injection_text(), page.injection_text()
    unlisted = page.unlisted_text()
    assert "mem:9@4" in unlisted, unlisted
    assert "不拿现在的正文冒充" in unlisted, unlisted


def test_a_newer_revision_in_the_page_does_not_rewrite_the_snapshot(tmp_path):
    """页面读到的是第 7 版，而这一轮注入的是第 2 版：说清两件事，不合并成一句。"""
    from pet.assistant import memory_page

    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(turn="turn:1", session="session:1", refs_=["mem:1@2"])),
    ])
    page = memory_page.MemoryPage(_PageConnection([_page_entry(revision=7)]),
                                  store_root=str(tmp_path))
    page.load()
    page.set_turn_context("session:1", "turn:1")
    assert page.turn_note(page.rows()[0]) == "本轮用的是第 2 版（现在是第 7 版）"


def test_the_store_root_comes_from_the_connection_facts_when_not_given(tmp_path):
    """`hello.instance_facts.storeRoot` 是产品里唯一的来源（不给就自己问连接）。"""
    from pet.assistant import memory_page
    from pet.harness_client.instance_facts import InstanceFacts

    connection = _PageConnection([_page_entry()])
    connection.instance_facts = InstanceFacts(
        profile_id="p", store_root=str(tmp_path), workspace_root="D:/fake/ws",
        workspace_id="ws:one", backend_id="b", connection_id=None, server_pid=1,
        server_started_at="")
    page = memory_page.MemoryPage(connection)
    assert page.store_root() == str(tmp_path)

    _store(tmp_path, [
        ("2026-11-18T11:00:00.000Z", "memory_injected",
         _detail(turn="turn:1", session="session:1", refs_=["mem:1@2"])),
    ])
    page.load()
    page.set_turn_context("session:1", "turn:1")
    assert page.injected().state == refs.STATE_FOUND, page.injected().describe()
