# -*- coding: utf-8 -*-
"""M2：记忆页能**新增**与**行内改**，走 `memory.mutate` 而不是旧 `ChatMemory`。

现场（`FEIYU-T0-AGENT-DESIGN.md` §16.2 的 M2，Sol 裁决）：页面上只有 forget/restore
两档，用户没法记一条、也没法改错别字。本组用例钉住七件事：

1. **正常**：新增发的是 `memory.mutate{operation:"add", draft}`；编辑发的是
   `{operation:"revise", entryId, expectedRevision, draft}`，写成功之后**回读**（状态/版本
   来自服务端那一份，不是本地涂改）。
2. **作用域与隔离**：`workspace` 档点的是服务端自己报的 `workspaceId`；`user` 档
   **不发** `scopeId`（服务端在写事务里用 store 自己的 profile id 覆写，
   `crates/pet-store/src/memory.rs::bind_user_scope`）；`persona` / `session` 两档这一页
   **一个帧都不发**并说清为什么——隔离不是"界面上没有按钮"，是判据层拒绝。
3. **版本冲突**：编辑带 `expectedRevision`；服务端回 `conflict` 时页面**不算成功**、
   把**用户改的那一版留在行上**（输入不丢）、并说清现在是第几版。
4. **坏输入**：空正文、超长正文、不认识的种类、来源路径上穿/不存在、`user` 档记来源文件
   ——全部**零帧**且把原因写在页面上。
5. **输入不丢**：传输失败时正文/种类/作用域/来源都留着，重试用**同一个** `mutationId`
   （服务端按 id 复读，不会写第二条）。
6. **原有两档一位不变**：`forget` / `restore` 的帧键集合仍然只有那四个键。
7. **只读行不开口子**：外部来源与回收站里的行不能就地改（`editable_reason` 非空、
   单元格也没有 `ItemIsEditable`）。

页面依赖的是一条带 `call(method, params)` 的连接（`HarnessMemoryService` 要的正是它），
所以这里的替身**真出帧**，断言直接看帧与回读结果。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

_APP: list = []


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP.append(app)
    return app


def _module():
    from pet.assistant import memory_page

    return memory_page


def _entry(entry_id: str = "mem:1", **overrides) -> dict:
    entry = {
        "id": entry_id,
        "scope": "user",
        "scopeId": "profile:one",
        "kind": "fact",
        "text": "这个仓库用 pytest -q 就够",
        "status": "active",
        "review": "fresh",
        "revision": 2,
        "origin": "explicit_user",
        "pinned": False,
        "sourceRefs": [{"engine": "harness", "sessionId": "s1"}],
        "observedAt": "2026-11-16T08:00:00.000Z",
    }
    entry.update(overrides)
    return entry


class _FakeMemoryStore:
    """假服务端：按 `pet-store` 的语义改状态，并记下每一帧（真出帧，不猜参数）。"""

    def __init__(self, entries=None, *, workspace_id: str = "ws:one",
                 workspace_root: str = "", refuse: str = "", explode: str = "",
                 conflict: bool = False, merge: bool = False):
        self.entries = {entry["id"]: dict(entry) for entry in (entries or [])}
        self.calls: list[tuple[str, dict]] = []
        self.workspace_id = workspace_id
        self.workspace_root = workspace_root
        self.refuse = refuse
        self.explode = explode
        self.conflict = conflict
        self.merge = merge
        self.instance_facts = None

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceId": self.workspace_id,
                    "workspaceRoot": self.workspace_root}
        if method == "memory.query":
            return self._query(payload)
        if method == "memory.mutate":
            return self._mutate(payload)
        if method == "memory.observeFiles":
            return {"kind": "memoryObserve", "marked": 0, "entries": []}
        raise AssertionError(f"记忆页不该发 {method}")

    def _query(self, params):
        scope = params.get("scope")
        if scope == "workspace" and params.get("workspaceId") != self.workspace_id:
            return {"kind": "memoryQuery", "entries": [], "truncated": 0, "scopes": []}
        rows = [dict(entry) for entry in self.entries.values() if entry["scope"] == scope]
        return {"kind": "memoryQuery", "entries": rows, "truncated": 0, "scopes": [scope]}

    def _mutate(self, params):
        if self.explode:
            raise ConnectionError(self.explode)
        if self.refuse:
            return {"kind": "memoryMutation", "outcome": "refused",
                    "reason": self.refuse, "detail": "credential_pattern"}
        if self.conflict:
            return {"kind": "memoryMutation", "outcome": "conflict",
                    "currentRevision": 7, "entry": None}
        operation = params["operation"]
        if operation == "add":
            draft = dict(params["draft"])
            if self.merge:
                existing = next(iter(self.entries.values()))
                existing["revision"] += 1
                return {"kind": "memoryMutation", "outcome": "merged",
                        "entry": dict(existing), "addedSource": True}
            new_id = f"mem:new{len(self.entries) + 1}"
            entry = _entry(
                new_id,
                scope=draft["scope"],
                scopeId=draft["scopeId"] or "profile:one",
                kind=draft["kind"],
                text=draft["text"],
                revision=1,
                origin=draft["origin"],
                sourceRefs=draft.get("sourceRefs") or [],
                sourcePath=draft.get("sourcePath"),
                sourceDigest=draft.get("sourceDigest"),
                observedAt=draft.get("observedAt"),
            )
            self.entries[new_id] = entry
            return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}
        entry = self.entries[params["entryId"]]
        expected = params.get("expectedRevision")
        if expected is not None and int(expected) != int(entry["revision"]):
            return {"kind": "memoryMutation", "outcome": "conflict",
                    "currentRevision": entry["revision"], "entry": dict(entry)}
        draft = params.get("draft") or {}
        if operation == "revise":
            entry["text"] = draft["text"]
            entry["kind"] = draft["kind"]
            if draft.get("sourcePath"):
                entry["sourcePath"] = draft["sourcePath"]
                entry["sourceDigest"] = draft["sourceDigest"]
                entry["observedAt"] = draft["observedAt"]
        elif operation == "forget":
            entry["status"] = "archived"
            entry["retainUntil"] = "2026-12-18T00:00:00.000Z"
        elif operation == "restore":
            entry["status"] = "active"
            entry.pop("retainUntil", None)
        else:
            raise AssertionError(f"记忆页发了不该发的动作 {operation}")
        entry["revision"] = int(entry["revision"]) + 1
        return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}


def _wait(widget, budget: float = 5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(store, **kwargs):
    _qapp()
    module = _module()
    widget = module.MemoryWidget(module.MemoryPage(store, **kwargs))
    _wait(widget)
    return widget


def _edit_row(widget, text: str, *, index: int = 0):
    """就地改一行：双击主行 → 行内变输入框 → 提交（与用户的双击同一条路）。

    B5 之前这里直接 `QTableWidgetItem.setText()`；行结构没有 item，所以替身也必须走产品
    真实的入口——`begin_edit()` 就是双击处理函数里那一步，`commit_edit()` 是回车那一步。
    """
    row = widget.rows_list.row_widget(index)
    assert row is not None, "没有这一行"
    assert row.editable(), f"这一行不该能被就地改：{row._reason}"
    assert row.editor is None
    assert row.begin_edit(), "可改的行双击之后没有进编辑态"
    assert row.editor is not None and row.editor.isVisibleTo(widget.widget)
    row.editor.setText(text)
    row.commit_edit()
    _wait(widget)
    return row


def _frames(store) -> list[dict]:
    return [params for method, params in store.calls if method == "memory.mutate"]


def _row(store_or_widget, entry_id: str = "mem:1"):
    page = store_or_widget.page if hasattr(store_or_widget, "page") else store_or_widget
    return next(row for row in page.rows() if row.id == entry_id)


# ---------------------------------------------------------------------------
# 1. 正常：新增与行内改都走 memory.mutate，写成功之后回读
# ---------------------------------------------------------------------------


def test_remembering_sends_the_add_contract_frame_and_reads_back():
    store = _FakeMemoryStore([])
    widget = _widget(store, now=lambda: datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc))
    widget.new_text.setText("这个项目的测试命令是 pytest -q")
    widget.new_kind.setCurrentIndex(widget.new_kind.findData("lesson"))
    widget.new_scope.setCurrentIndex(widget.new_scope.findData("user"))
    widget.remember.click()
    _wait(widget)

    frames = _frames(store)
    assert len(frames) == 1, store.calls
    frame = frames[0]
    assert frame["operation"] == "add", frame
    assert frame.get("entryId") is None, "新增不该带 entryId"
    draft = frame["draft"]
    assert draft["text"] == "这个项目的测试命令是 pytest -q", draft
    assert draft["kind"] == "lesson", draft
    assert draft["scope"] == "user", draft
    assert draft["origin"] == "explicit_user", draft
    assert draft["scopeId"] == "", "user 档不发 scopeId（服务端在写事务里覆写它）"
    assert isinstance(frame["mutationId"], str) and frame["mutationId"].startswith("mem:")

    # 回读：新那一条来自服务端，不是本地拼的
    assert [row.text for row in widget.page.rows()] == ["这个项目的测试命令是 pytest -q"]
    assert widget.new_text.text() == "", "写成功之后输入该清"
    assert "已记下" in widget.note.text(), widget.note.text()


def test_editing_a_cell_sends_revise_with_cas_and_reads_back():
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store)

    _edit_row(widget, "这个仓库用 pytest 跑测试（已更新）")

    frames = _frames(store)
    assert len(frames) == 1, store.calls
    frame = frames[0]
    assert frame["operation"] == "revise", frame
    assert frame["entryId"] == "mem:1", frame
    assert frame["expectedRevision"] == 2, "改的版本必须是我读到的那一版（CAS）"
    assert frame["draft"]["text"] == "这个仓库用 pytest 跑测试（已更新）"
    assert widget.rows_list.texts() == ["这个仓库用 pytest 跑测试（已更新）"]
    assert _row(widget).revision == 3, "版本来自回读（服务端 +1）"


def test_editing_does_not_touch_the_recorded_source_file():
    """改个错别字不该顺手把来源摘掉，也不该把"待复核"洗成 fresh。"""
    store = _FakeMemoryStore([_entry(
        "mem:src", scope="workspace", scopeId="ws:one", text="记错了",
        sourcePath="AGENTS.md", sourceDigest="sha256:" + "a" * 64)])
    widget = _widget(store)
    _edit_row(widget, "改对了")

    draft = _frames(store)[0]["draft"]
    assert not draft.get("sourcePath"), f"编辑不该重发来源路径：{draft}"
    assert not draft.get("sourceDigest"), f"编辑不该重算摘要：{draft}"
    assert not draft.get("observedAt"), f"编辑不该改观察时间：{draft}"


# ---------------------------------------------------------------------------
# 2. 三作用域与隔离
# ---------------------------------------------------------------------------


def test_the_workspace_scope_names_the_id_the_server_reported():
    store = _FakeMemoryStore([], workspace_id="ws:reported")
    widget = _widget(store)
    widget.new_text.setText("这个工作区的约定")
    widget.new_scope.setCurrentIndex(widget.new_scope.findData("workspace"))
    widget.remember.click()
    _wait(widget)

    draft = _frames(store)[0]["draft"]
    assert draft["scope"] == "workspace"
    assert draft["scopeId"] == "ws:reported", draft


def test_persona_and_session_scopes_refuse_without_a_frame():
    module = _module()
    for scope in ("persona", "session"):
        store = _FakeMemoryStore([])
        page = module.MemoryPage(store)
        page.load()
        assert scope not in page.available_scopes(), page.available_scopes()
        assert page.scope_reason(scope), f"{scope} 该说清为什么不能写"
        assert page.add("别的角色的事", scope=scope) is False
        assert _frames(store) == [], f"{scope} 档偷偷发了帧"
        assert "没有记下" in page.action_message(), page.action_message()


def test_a_workspace_write_is_refused_when_no_workspace_id_is_reported():
    """报不出工作区 id 时只剩「个人」一档，工作区那一档要说清原因（不猜一个 id）。"""
    store = _FakeMemoryStore([], workspace_id="")
    page = _module().MemoryPage(store)
    page.load()
    assert page.available_scopes() == ("user",), page.available_scopes()
    assert "工作区 id" in page.scope_reason("workspace"), page.scope_reason("workspace")
    assert page.add("写进工作区", scope="workspace") is False
    assert _frames(store) == []


def test_a_row_cannot_be_edited_into_another_scope():
    """编辑只改正文：作用域与作用域身份照抄那一行（不许拿一行的动作换域）。"""
    store = _FakeMemoryStore([_entry("mem:w", scope="workspace", scopeId="ws:one")])
    widget = _widget(store)
    _edit_row(widget, "改一下正文")

    draft = _frames(store)[0]["draft"]
    assert draft["scope"] == "workspace", draft
    assert draft["scopeId"] == "ws:one", draft


# ---------------------------------------------------------------------------
# 3. 版本冲突：用户改的那一版不丢
# ---------------------------------------------------------------------------


def test_a_conflict_keeps_the_users_version_and_says_which_revision_is_now():
    store = _FakeMemoryStore([_entry()], conflict=True)
    page = _module().MemoryPage(store)
    page.load()
    row = page.rows()[0]

    assert page.revise(row, "我改的那一版") is False
    assert page.action_message(), "冲突了什么都没说"
    assert "第 7 版" in page.action_message(), page.action_message()
    assert page.draft_text(page.rows()[0]) == "我改的那一版", "用户改的那一版被丢了"

    # 重画之后那一行上仍然是用户写的那一版（输入不丢），版本仍是服务端那一版
    _qapp()
    widget = _module().MemoryWidget(page)
    _wait(widget)
    row = widget.rows_list.row_widget(0)
    assert row.text_label.text() == "我改的那一版"
    assert "服务端还没有接受" in row.toolTip(), row.toolTip()
    assert not widget.note.isHidden()
    assert "现在是第 7 版" in widget.note.text()
    assert page.rows()[0].revision == 2, "冲突之后版本不该被本地加一"
    assert _frames(store)[0]["expectedRevision"] == 2


def test_a_conflict_on_a_deleted_entry_says_it_is_gone_not_that_it_changed():
    class _Gone(_FakeMemoryStore):
        def _mutate(self, params):
            return {"kind": "memoryMutation", "outcome": "conflict",
                    "currentRevision": 0, "entry": None}

    store = _Gone([_entry()])
    page = _module().MemoryPage(store)
    page.load()
    assert page.revise(page.rows()[0], "改一下") is False
    assert "不在了" in page.action_message(), page.action_message()


# ---------------------------------------------------------------------------
# 4. 坏输入：零帧 + 说清原因
# ---------------------------------------------------------------------------


def test_empty_and_too_long_text_send_nothing():
    module = _module()
    store = _FakeMemoryStore([])
    page = module.MemoryPage(store)
    page.load()
    assert page.add("   ") is False
    assert "空" in page.action_message(), page.action_message()
    assert page.add("x" * (module.MAX_TEXT_CHARS + 1), scope="user") is False
    assert str(module.MAX_TEXT_CHARS) in page.action_message(), page.action_message()
    assert _frames(store) == []


def test_an_unknown_kind_sends_nothing():
    module = _module()
    store = _FakeMemoryStore([])
    page = module.MemoryPage(store)
    page.load()
    assert page.add("写点什么", kind="grant") is False
    assert _frames(store) == []
    assert "种类" in page.action_message(), page.action_message()


def test_a_source_path_that_leaves_the_workspace_is_refused(tmp_path):
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    store = _FakeMemoryStore([], workspace_root=str(tmp_path))
    page = _module().MemoryPage(store, workspace_root=str(tmp_path))
    page.load()

    assert page.add("x", scope="workspace", source_path="../outside.md") is False
    assert "相对路径" in page.action_message(), page.action_message()
    assert page.add("x", scope="workspace", source_path="D:/elsewhere.md") is False
    assert page.add("x", scope="workspace", source_path="nope.md") is False
    assert "读不到" in page.action_message(), page.action_message()
    assert _frames(store) == [], "被拒的来源路径也偷偷发了帧"


def test_a_source_file_can_only_be_recorded_on_the_workspace_scope(tmp_path):
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    store = _FakeMemoryStore([], workspace_root=str(tmp_path))
    page = _module().MemoryPage(store, workspace_root=str(tmp_path))
    page.load()
    assert page.add("x", scope="user", source_path="AGENTS.md") is False
    assert "工作区" in page.action_message(), page.action_message()
    assert _frames(store) == []


# ---------------------------------------------------------------------------
# 5. 输入不丢：传输失败留着，重试用同一个 mutationId
# ---------------------------------------------------------------------------


def test_a_transport_failure_keeps_the_input_and_reuses_the_mutation_id():
    _qapp()
    module = _module()
    store = _FakeMemoryStore([], explode="connection reset by peer")
    page = module.MemoryPage(store)
    widget = module.MemoryWidget(page)
    _wait(widget)
    widget.new_text.setText("会被打断的一条")
    widget.remember.click()
    _wait(widget)

    assert widget.new_text.text() == "会被打断的一条", "失败之后输入被清了"
    assert "没有记下" in widget.note.text(), widget.note.text()
    assert "connection reset by peer" in widget.note.text(), widget.note.text()
    assert page.pending_input().get("text") == "会被打断的一条"
    first = page.pending_input().get("mutationId")
    assert first, page.pending_input()

    store.explode = ""
    widget.remember.click()
    _wait(widget)
    frames = _frames(store)
    assert [frame["mutationId"] for frame in frames] == [first, first], (
        "同内容重试必须是同一次修改（服务端按 mutationId 复读），否则会写两条")


def test_a_refused_write_is_visible_and_keeps_the_input():
    _qapp()
    module = _module()
    store = _FakeMemoryStore([], refuse="credential")
    page = module.MemoryPage(store)
    widget = module.MemoryWidget(page)
    _wait(widget)
    widget.new_text.setText("sk-abcdefghijklmnop")
    widget.remember.click()
    _wait(widget)

    note = widget.note.text()
    assert "没有记下" in note, note
    assert "credential" in note, note
    assert "credential_pattern" in note, f"detail（模式名）丢了：{note}"
    assert widget.new_text.text() == "sk-abcdefghijklmnop", "被拒之后输入被清了"


def test_merged_is_its_own_sentence_not_an_ordinary_success():
    _qapp()
    module = _module()
    store = _FakeMemoryStore([_entry()], merge=True)
    page = module.MemoryPage(store)
    widget = module.MemoryWidget(page)
    _wait(widget)
    widget.new_text.setText("这个仓库用 pytest -q 就够")
    widget.remember.click()
    _wait(widget)
    note = widget.note.text()
    assert "本来就有" in note and "没有多出一行" in note, note


# ---------------------------------------------------------------------------
# 6. 原有两档一位不变
# ---------------------------------------------------------------------------


def test_forget_and_restore_still_send_exactly_four_keys():
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store)
    button = widget.rows_list.action_button(0)
    assert button is not None and button.text() == "移入回收站"
    button.click()
    _wait(widget)
    frame = _frames(store)[0]
    assert set(frame) == {"mutationId", "operation", "entryId", "expectedRevision"}, frame
    assert frame["operation"] == "forget"
    assert "已移入回收站" in widget.note.text(), widget.note.text()


# ---------------------------------------------------------------------------
# 7. 只读行不开口子
# ---------------------------------------------------------------------------


def test_an_external_row_is_not_editable_in_place():
    store = _FakeMemoryStore([_entry(origin="external_agent")])
    widget = _widget(store)
    row = widget.rows_list.row_widget(0)
    assert not row.editable(), "外部来源的行被做成了可编辑"
    assert not row.begin_edit(), "只读行居然能进编辑态"
    assert row.editor is None, "只读行不许建出输入框"
    assert row.readonly_label is not None and row.readonly_label.text() == "只读"
    assert "外部来源" in row.readonly_label.toolTip(), row.readonly_label.toolTip()
    assert widget.page.revise(_row(widget), "改一下") is False
    assert _frames(store) == []


def test_a_recycled_row_is_not_editable_in_place():
    store = _FakeMemoryStore([_entry(status="archived", retainUntil="2026-12-18T00:00:00.000Z")])
    widget = _widget(store)
    reason = widget.page.editable_reason(_row(widget))
    assert "回收站" in reason, reason
    assert widget.page.revise(_row(widget), "改一下") is False
    assert _frames(store) == []


def test_a_vanished_row_is_read_only():
    store = _FakeMemoryStore([_entry(status="deleted", text="")])
    widget = _widget(store)
    assert "彻底删除" in widget.page.editable_reason(_row(widget))
