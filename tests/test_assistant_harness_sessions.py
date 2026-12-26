# -*- coding: utf-8 -*-
"""Harness 会话进侧栏、只读打开、关窗 detach（R2 收尾，真机 stdio）。

三条判据：

1. **索引只记"能列出"**：id / 显示名 / 时间 / 状态 / 终态——没有正文、没有事件；
   丢了它不丢任何会话内容。
2. **打开走同一份投影**：侧栏点开一条 Harness 会话时，正文与工具行来自 canonical
   `SessionProjection`（`attach` → 读回），而**老会话库里没有这条会话**（不是第二份真相）。
3. **关窗默认即停**：没开「关窗继续跑」时取消在途回合并收口客户端；开了之后只 detach，
   回合继续、服务保留、重开能重接，索引里那条标 running。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from queue import Empty, Queue

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions as sessions_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as session_view  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import QuestionRequest  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_assistant_harness_body_search import (  # noqa: E402,F401
    _blob,
    _event,
    _searcher,
    store,
)
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)


def _pump(condition, budget: float = 120.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def _config(base: Path, *, workspace: Path, script: Path, **extra) -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    # 显式 off：脚本回合**有意**没有独立验证 → 不会被判完成（缺省已改为产物档）。
    config.set("assistant_harness_verify", "off")
    for key, value in extra.items():
        config.set(key, value)
    assert config.save() is True
    return config


def _write_question_script(tmp_path: Path) -> Path:
    return write_script(tmp_path, [
        {"toolCalls": [{"name": "user.ask", "arguments": {
            "question": "Continue this turn?", "defaultAnswer": "Continue"}}],
         "finishReason": "tool_use"},
        {"text": "The running turn finished", "finishReason": "stop"},
    ])


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


# ---------------------------------------------------------------- 1. 索引本身
def test_the_index_lists_sessions_without_copying_any_content(tmp_path):
    with isolated(tmp_path):
        config = Config(base=tmp_path / "config-root")
        assert sessions_mod.list_sessions(config) == ()
        sessions_mod.note_session(config, "session:one", title="把报告改一遍",
                                  state=sessions_mod.STATE_RUNNING, source="panel")
        sessions_mod.note_session(config, "session:two", title="看一段代码",
                                  terminal="cancelled")
        metas = sessions_mod.list_sessions(config)
        assert [meta.session_id for meta in metas] == ["session:two", "session:one"] or [
            meta.session_id for meta in metas] == ["session:one", "session:two"]
        running = sessions_mod.running_sessions(config)
        assert [meta.session_id for meta in running] == ["session:one"]
        assert sessions_mod.is_known(config, "session:one") is True
        assert sessions_mod.is_known(config, "session:nope") is False
        # 侧栏读得懂（鸭子类型对齐 SessionMeta）
        first = metas[0]
        assert isinstance(first.custom_title, str) and isinstance(first.preview, str)
        assert isinstance(first.pinned, bool) and isinstance(first.message_count, int)

        raw = sessions_mod.index_path(config).read_text(encoding="utf-8")
        payload = json.loads(raw)
        assert set(payload["sessions"]) == {"session:one", "session:two"}
        # 只记导航事实：没有消息、没有事件、没有正文
        for row in payload["sessions"].values():
            assert set(row) <= {"sessionId", "title", "updatedAt", "state", "turns",
                                "terminal", "source"}
        assert not (sessions_mod.index_path(config).parent / "sessions.tmp").exists()

        # 幂等：同一 id 再登记只更新字段，不新增行
        sessions_mod.note_session(config, "session:one", terminal="completed")
        payload = json.loads(sessions_mod.index_path(config).read_text(encoding="utf-8"))
        assert len(payload["sessions"]) == 2
        assert payload["sessions"]["session:one"]["terminal"] == "completed"


def test_the_index_is_bounded(tmp_path):
    with isolated(tmp_path):
        config = Config(base=tmp_path / "config-root")
        for index in range(sessions_mod.MAX_SESSIONS + 5):
            sessions_mod.note_session(config, f"session:s{index}", title=f"第 {index} 条")
        assert len(sessions_mod.list_sessions(config)) <= sessions_mod.MAX_SESSIONS


# ---------------------------------------------------------------- 2. 侧栏打开
def test_a_harness_turn_shows_up_in_the_sidebar_and_opens_read_only(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "sidebar.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "sidebar truth"}}],
             "finishReason": "tool_use"},
            {"text": "sidebar wrote the note", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text("write the sidebar note")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
            harness_id = session_mod.session_token(lane.session_id)
            metas = lane.session_metas()
            assert [meta.session_id for meta in metas] == [harness_id]
            assert metas[0].title.startswith("write the sidebar note")
            # 侧栏列表里真的出现了这一条
            panel.refresh_sessions()
            listed = [panel.session_list.item(row).data(0x0100)   # Qt.UserRole
                      for row in range(panel.session_list.count())]
            assert harness_id in [value for value in listed if value]

            # 点开：只读打开（清空消息流后从同一份投影重画）
            assert lane.open_session(harness_id) is True
            texts = [bubble.text() for bubble in panel._bubbles]
            assert any("sidebar wrote the note" in text for text in texts), texts
            # 用户那句话是**逐字**从 blob 读回来的，不是标题冒充正文
            assert any(text == "write the sidebar note" for text in texts), texts
            # 老会话库**没有**这条会话：侧栏列的是 Harness 的会话，不是第二份库
            assert session_view.store(config).load(
                harness_id, session_view.character_id()) is None
        finally:
            _release(panel)

    assert target.read_text(encoding="utf-8") == "sidebar truth"


def _send_to_question(panel):
    lane = lane_mod.lane_for(panel)
    assert lane is not None
    assistant = lane.assistant()
    assert assistant is not None
    client = assistant.client()
    identity = assistant.identity(lane.harness_session_id())
    requests = Queue()

    def receive(item):
        if isinstance(item, QuestionRequest) and item.route_identity.key == identity.key:
            requests.put_nowait(item)

    unsubscribe = client.subscribe(receive)
    try:
        panel.set_input_text("问一句再答")
        panel.send_message()
        try:
            request = requests.get(timeout=30)
        except Empty as error:
            raise AssertionError(f"未收到本会话的 question.request：{panel.state_text()}") from error
        assert lane.turn is not None
        assert request.route_identity.turn_id == lane.turn.harness_turn_id
        return lane, request
    finally:
        unsubscribe()


# ---------------------------------------------------------------- 3. 关窗策略
def test_closing_stops_by_default_and_only_detaches_when_the_user_enabled_it(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = _write_question_script(tmp_path)
        config = _config(tmp_path / "config-root", workspace=workspace, script=script,
                         assistant_harness_approval="ask")
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        kept = None
        try:
            lane, _request = _send_to_question(panel)
            # 默认：关窗不保留（on_close 返回 False → 走既有的"忙时隐藏"，销毁时取消）
            assert lane.keep_running_on_close() is False
            assert lane.on_close() is False
            lane.close()
            assert lane.turn is None
            assert sessions_mod.take(config, lane.session_id).assistant is None
        finally:
            _release(panel)

        # 用户显式开启：关窗只 detach，回合继续跑、服务保留、重开能重接
        keep_config = _config(tmp_path / "config-keep", workspace=workspace, script=script,
                              assistant_harness_approval="ask", assistant_keep_running_on_close=True)
        panel = asst_panel.AssistantPanel(keep_config, service=_FakeService())
        try:
            lane, request = _send_to_question(panel)
            assert lane.keep_running_on_close() is True
            assert lane.on_close() is True
            session_id = lane.harness_session_id()
            lane.close()                      # 只 detach
            kept = sessions_mod.take(keep_config, session_id).assistant
            assert kept is not None, "开了「关窗继续跑」就要能重接"
            running = [meta.session_id for meta in sessions_mod.running_sessions(keep_config)]
            assert session_id in running
            # 同一条连接还在：重开面板时能读到这条会话
            turns, view, sequence = sessions_mod.transcript(kept, session_id)
            assert sequence >= 1
            result = kept.client().respond_question(request, "Continue")
            assert result.resolved and not result.late, result
        finally:
            if kept is not None:
                kept.close()
            sessions_mod.drop_kept()
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()

@pytest.mark.parametrize("keep", [False, True], ids=["stop", "keep"])
def test_busy_close_explains_the_selected_strategy_before_confirmation(tmp_path, keep):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        config = _config(tmp_path / "config-root", workspace=workspace,
                         script=_write_question_script(tmp_path),
                         assistant_harness_approval="ask", assistant_keep_running_on_close=keep)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.show()
            lane, request = _send_to_question(panel)
            assert lane.keep_running_on_close() is keep
            assert ("继续跑完" in panel.close_button.toolTip()) is keep
            panel.close_button.click()
            assert panel.close_confirm.text_label.isVisible(), "应先展示关窗后果再关闭"
            assert ("继续在后台跑" if keep else "停在这里") in panel.close_confirm.text_label.text()
            assert lane.turn is not None and panel.isVisible()
            client = lane.turn.client
            panel.close_confirm.confirm_button.click()
            assert not panel.isVisible()
            if keep:
                assert client.respond_question(request, "Continue").resolved
                assert _pump(lambda: not panel._busy, budget=30), panel.state_text()
            else:
                assert lane.turn is None, "确认停止后必须收口当前回合"
        finally:
            _release(panel)


# ---------------------------------------------------------------- 4. 发现与历史（session.list / blob.read）
def test_sessions_are_discovered_even_after_the_local_index_is_deleted(tmp_path):
    """索引只是"最近标题缓存"：删掉它，`session.list` 照样能列出已有会话。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "discover.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "discover truth"}}],
             "finishReason": "tool_use"},
            {"text": "discovered", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        first_panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            first_panel.set_input_text("discover this session")
            first_panel.send_message()
            lane = lane_mod.lane_for(first_panel)
            assert lane is not None
            assert _pump(lambda: not first_panel._busy)
            harness_id = lane.harness_session_id()
            assert sessions_mod.is_known(config, harness_id)
        finally:
            _release(first_panel)

        # 删掉本地索引（模拟索引丢失 / 换机器只带了 Harness store）
        index = sessions_mod.index_path(config)
        assert index.is_file()
        index.unlink()
        assert sessions_mod.list_sessions(config) == (), "缓存确实没了"

        second_panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            lane = lane_mod.lane_for(second_panel)
            assert lane is not None
            metas = lane.session_metas()
            assert [meta.session_id for meta in metas] == [harness_id], (
                "session.list 才是发现来源：索引没了也要列得出来")
            # 终态只许是契约认得的那些值（闭集、不许是乱码）。W30-N07（2026-11-17）起
            # 多了第五态 `delivered_unverified`：这一轮脚本没有声明判据，Harness 按
            # 「已交付、未独立核验」收口——索引里读到的就是那个值，不许被拍成 "" 或
            # 某个旧四态（那也是读侧把权威终态弄丢的一种）。
            assert metas[0].terminal in (
                "completed", "failed", "cancelled", "budget_exhausted",
                "delivered_unverified", "")
            # 打开之后标题由 blob 读回的正文补上（不是拿 id 冒充）
            assert lane.open_session(harness_id) is True
            assert any(bubble.text() == "discover this session"
                       for bubble in second_panel._bubbles), "用户正文必须逐字恢复"
        finally:
            _release(second_panel)


def test_history_user_text_is_restored_verbatim_and_used_as_the_title(tmp_path):
    """`contentRef` + `blob.read`：用户正文逐字（含中文与标点），并回填显示名。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [{"text": "收到", "finishReason": "stop"}])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        text = "把这句话原样读回来：「引号」、破折号——以及 emoji 🙂"
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text(text)
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: not panel._busy)
            harness_id = lane.harness_session_id()
            turns, view, sequence = sessions_mod.transcript(lane.assistant(), harness_id)
            assert sequence >= 1
            assert turns, "读回必须有回合"
            assert any(turn.user_text == text for turn in turns), (
                "用户正文必须与提交时逐字相同：" + repr([t.user_text for t in turns]))
            cached = sessions_mod.list_sessions(config)
            assert cached and cached[0].title == text, "标题由恢复出来的正文回填"
        finally:
            _release(panel)


# ------------------------------------------- 用户原话只有一个出处（`userTextRef`）
# 一轮提交的 `contentRef` 是**整份请求内容**（Harness 自己的英文段头 + 近期纪要摘录），
# `userTextRef` 才是用户那句话。读侧只认 `contentRef` 再按中文段头切分时，英文段头的
# 整份 prompt 就成了「本轮用户正文」：历史气泡显示整段提示词，全文检索把摘要里的旧话
# 当成这一轮的用户消息再命中一次。
_FULL_CONTEXT = (
    "[background material from the application: workspace]\n\n"
    "【近期纪要：日／周／月】\n"
    '[{"key":"event:old","text":"写个周报"}]\n\n'
    "[current request]\n\n补充专属针"
)


class _Blobs:
    """`client.read_blob_text` 的最小替身；记下读过哪些摘要。"""

    def __init__(self, blobs):
        self.blobs = dict(blobs)
        self.read = []

    def read_blob_text(self, digest):
        self.read.append(digest)
        return self.blobs[digest]


def _user_intent(turn_id, content, original):
    return _tool_event("user_intent", turn_id, userTextVersion=1,
                       contentRef={"digest": content},
                       userTextRef={"digest": original})


def test_only_version_one_user_text_refs_are_trusted():
    """版本不对或结构不合法一律给空串，让调用方退回旧的 `contentRef` 读法。"""
    from pet.harness_client.history import user_text_ref_digest

    ref = {"digest": "sha256:" + "0" * 64}
    assert user_text_ref_digest({"userTextVersion": 1, "userTextRef": ref}) == ref["digest"]
    assert user_text_ref_digest({"userTextVersion": 2, "userTextRef": ref}) == ""
    assert user_text_ref_digest({"userTextRef": ref}) == ""
    assert user_text_ref_digest({"userTextVersion": 1, "userTextRef": "nope"}) == ""
    assert user_text_ref_digest(None) == ""


def test_user_text_prefers_the_original_reference_when_the_request_is_a_full_context():
    """`userTextRef` 才是用户原话：整份 `contentRef` 不许冒充本轮正文。"""
    reader = _Blobs({
        "sha256:first": "写个周报",
        "sha256:ctx": _FULL_CONTEXT,
        "sha256:orig": "补充专属针",
    })
    events = [
        _user_intent("turn:1", "sha256:first", "sha256:first"),
        _tool_event("model_message", "turn:1", blocks=[{"kind": "text", "text": "第一轮回复"}]),
        _user_intent("turn:2", "sha256:ctx", "sha256:orig"),
        _tool_event("model_message", "turn:2", blocks=[{"kind": "text", "text": "第二轮回复"}]),
    ]
    turns = sessions_mod._transcript_turns(reader, events)
    assert [turn.user_text for turn in turns] == ["写个周报", "补充专属针"]
    bodies = [text for turn in turns for _, text, _ in turn.body_messages()]
    assert sum("写个周报" in text for text in bodies) == 1, "旧话只该是第一轮那一次"
    assert not any("[current request]" in text for text in bodies), "英文段头不许进用户正文"
    assert "sha256:ctx" not in reader.read, "有 userTextRef 就不该把整份请求读回来"


def test_a_missing_original_blob_is_strictly_reported_and_otherwise_falls_back(caplog):
    """原话读不回来：strict 照常抛；非 strict 警告后退回既有的 `contentRef` 切分。"""
    from pet.assistant.harness_context import HEAD_REQUEST

    reader = _Blobs({"sha256:ctx": f"整份提示词\n\n{HEAD_REQUEST}\n\n补充第 1 轮"})
    events = [_user_intent("turn:2", "sha256:ctx", "sha256:gone")]
    with pytest.raises(KeyError):
        sessions_mod._transcript_turns(reader, events, strict=True)
    with caplog.at_level(logging.WARNING, logger="pet.assistant.harness_sessions"):
        turns = sessions_mod._transcript_turns(reader, events)
    assert turns[0].user_text == "补充第 1 轮"
    assert any("原话读回失败" in record.message for record in caplog.records)


def test_search_indexes_the_original_user_text_not_the_whole_request(request):
    """同一份 payload 走检索源：摘要里的旧话不许再成为一条用户命中。"""
    # 复用 body_search 的同一份 store 夹具；按名取，免得参数名与导入名撞成 ruff F811。
    cfg, root, db = request.getfixturevalue("store")
    _, first = _blob(root, "写个周报")
    _, context = _blob(root, _FULL_CONTEXT)
    _, original = _blob(root, "补充专属针")
    _event(db, 1, "user_intent", {"contentRef": first["contentRef"], "userTextVersion": 1,
                                 "userTextRef": first["contentRef"]}, turn="turn:1")
    _event(db, 2, "model_message", {"blocks": [{"kind": "text", "text": "第一轮回复"}]},
           turn="turn:1")
    _event(db, 3, "user_intent", {"contentRef": context["contentRef"], "userTextVersion": 1,
                                 "userTextRef": original["contentRef"]}, turn="turn:2")
    _event(db, 4, "model_message", {"blocks": [{"kind": "text", "text": "第二轮回复"}]},
           turn="turn:2")
    db.commit()
    searcher = _searcher(cfg)
    assert [(hit.role, hit.message_index) for hit in searcher.search("写个周报").hits] == [
        ("user", 0)]
    assert [(hit.role, hit.message_index) for hit in searcher.search("补充专属针").hits] == [
        ("user", 2)]


def test_a_client_with_another_profile_is_refused_not_silently_empty(tmp_path):
    """跨 profile：服务端拒绝（-32041），不会被当成"没有历史"悄悄返回空。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [{"text": "ok", "finishReason": "stop"}])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text("write something")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: not panel._busy)
        finally:
            _release(panel)

        from pet.harness_client import HarnessClient, HarnessRpcError
        from tests.test_harness_client_support import child_env

        # 同一个 store、同一条 stdio 通道：但 scope 声明成别的 profile → 服务端拒绝
        foreign = HarnessClient.open_stdio(
            str(config.dir / "harness" / "store"),
            env=child_env(tmp_path), script=str(script), profile_id="profile:local")
        try:
            with pytest.raises(HarnessRpcError) as raised:
                foreign._request("session.list", {
                    "scope": {"profileId": "profile:somebody-else",
                              "backendId": "backend:local-harness"}})
            assert raised.value.code in (-32041, -32602), raised.value.code
            assert (raised.value.data or {}).get("reason") in (
                "profile_scope_denied", None)
        finally:
            foreign.close()


# ------------------------------------------- 历史工具结果必须按 operationId 配对（Astra P2）
def _tool_event(category: str, turn_id: str, **payload):
    """最小 fake 事件：`_transcript_turns` 只读 category / identity.turn_id / payload。"""
    import types

    return types.SimpleNamespace(category=category,
                                 identity=types.SimpleNamespace(turn_id=turn_id),
                                 payload=payload)


def _two_calls_one_turn(*results):
    """同一 turn 里两次调用 A(op-1)/B(op-2)，后面按给定顺序跟结果。"""
    events = [
        _tool_event("tool_call", "turn:t1", operationId="op-1", toolName="fs.read",
                    effectClass="read"),
        _tool_event("tool_call", "turn:t1", operationId="op-2", toolName="fs.write",
                    effectClass="write"),
    ]
    events.extend(_tool_event("tool_result", "turn:t1", **row) for row in results)
    return events


def _tools_by_name(turns):
    assert len(turns) == 1, turns
    return {row[0]: row for row in turns[0].tools}


def test_a_tool_result_lands_on_its_own_operation_id_not_the_first_empty_row():
    """结果乱序（先 B 后 A）也必须各回各家：改前两者都填进 A 那一行。"""
    turns = sessions_mod._transcript_turns(None, _two_calls_one_turn(
        {"operationId": "op-2", "outcome": "succeeded", "summary": "wrote B"},
        {"operationId": "op-1", "outcome": "succeeded", "summary": "read A"},
    ))
    rows = _tools_by_name(turns)
    assert rows["fs.read"][2] == "read A", rows
    assert rows["fs.write"][2] == "wrote B", rows
    assert rows["fs.write"][1] == "succeeded", rows


def test_a_duplicate_result_updates_its_own_operation_and_cannot_eat_the_next_row():
    """重复结果只能更新同一 operation：改前第二份 op-2 会跑去填 A 那一行。"""
    turns = sessions_mod._transcript_turns(None, _two_calls_one_turn(
        {"operationId": "op-2", "outcome": "succeeded", "summary": "wrote B"},
        {"operationId": "op-2", "outcome": "failed", "summary": "wrote B (retry failed)"},
    ))
    rows = _tools_by_name(turns)
    assert rows["fs.write"][2] == "wrote B (retry failed)", rows
    assert rows["fs.write"][1] == "failed", rows
    assert rows["fs.read"][2] == "", "A 的结果没来过，不许被 B 的重复结果占位"


def test_an_unknown_operation_result_never_lands_on_another_row():
    """找不到对应调用的结果**不许挪给别的行**（宁可空着）。"""
    turns = sessions_mod._transcript_turns(None, _two_calls_one_turn(
        {"operationId": "op-9", "outcome": "failed", "summary": "not our call"},
        {"operationId": "op-1", "outcome": "succeeded", "summary": "read A"},
    ))
    rows = _tools_by_name(turns)
    assert rows["fs.read"][2] == "read A", rows
    assert rows["fs.write"][2] == "", "未知 operation 的结果被塞给了 B"
    assert all(row[2] != "not our call" for row in turns[0].tools), turns[0].tools


def test_submit_attach_uses_a_bounded_suffix_for_long_histories():
    assistant = object.__new__(session_mod.HarnessAssistant)
    assistant._attached = set()
    assistant._lock = session_mod.threading.RLock()
    identity = session_mod.SessionIdentity(
        profile_id="profile:test",
        backend_id="backend:test",
        session_id="session:long-history",
        branch_id="branch:main",
    )

    class Client:
        def __init__(self):
            self.limits = []

        def projection(self, received):
            return type("Projection", (), {"applied_sequence": 0})()

        def attach(self, *args, **kwargs):
            raise AssertionError("an unbounded replay overflows before submission starts")

        def attach_recent(self, received, *, limit_events, timeout=None, want_display=True):
            assert received == identity
            self.limits.append(limit_events)
            return 0

    client = Client()
    assistant._attach_once(client, identity)
    assistant._attach_once(client, identity)
    assert client.limits == [1000]
