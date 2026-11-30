# -*- coding: utf-8 -*-
"""旧引擎撤回 B3+B4+B5：嵌套、运行中撤回（先停+有界等真实终态）、搜索/列表读侧。

**先写反例**（本文件第一版是红的）。装配复用 `tests/test_assistant_panel._FakeService`
（不跑线程、不联网、**零模型调用**）。

钉住的七件事：

1. 运行中的回合**不许**在没停下时 fork（`REFUSED` + 零 fork 记录 + 输入区不动）；
2. 停下并等到**真实终态**之后才 fork（真实事件循环 + 排队信号）；
3. 已经结束的回合**直接** fork（一次 `stop` 都不发）；
4. fork 之后正文 / 附件 / 草稿一起回来（复用 R2a 的那条归还路径）；
5. 重复点击单飞（等待期间再点一次 → `BUSY`），跨会话拒绝（`FOREIGN`）；
6. 文件改动**不自动回滚**，只作为事实说出来；
7. 读侧跟着分支走：搜索索引与列表 preview 不再出现被撤回那条，旧会话缓存一个字节不变。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import attachment_store as attachment_store_mod  # noqa: E402
from pet.assistant import draft_store as draft_store_mod  # noqa: E402
from pet.assistant import message_recall as recall  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import session_branches as branch_mod  # noqa: E402
from pet.assistant import session_search as search_mod  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.test_assistant_panel import _FakeService, _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

RECALLED = "要撤回的这条"
RECALLED_ANSWER = "这一轮的回答"


# ------------------------------------------------------------------ 辅助
def _finish(service, panel, text: str) -> str:
    rid = service.sent[-1][2]
    service.finished.emit(rid, text)
    _pump_deferred()
    asst_session.store(panel.config).flush()
    return rid


def _send(panel, service, text: str) -> str:
    panel.set_input_text(text)
    panel.send_message()
    app.processEvents()
    return service.sent[-1][2]


def _two_turns(panel, service) -> str:
    """一轮收口 → 第二轮发出去（还在飞）。返回第二轮的 request_id。"""
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    return _send(panel, service, RECALLED)


def _path(panel) -> object:
    return asst_session.session_path(panel.config, panel._current_session_id())


def _visible(panel) -> list:
    return [m.content for m in asst_session.visible_messages(panel.config, panel.session)]


def _flat_ids(panel) -> dict:
    return {m.content: m.message_id for m in panel.session.messages}


# ================================================================ 1. 未静止 ⇒ 零 fork
def test_a_running_turn_is_never_forked_before_it_really_stops(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    _two_turns(panel, service)
    out = recall.recall_old_engine(panel, window_s=0.05)

    assert out.status == recall.STATUS_REFUSED, out.reason
    assert "还没被证明停下来" in out.reason
    assert service.stopped_calls >= 1, "必须先走既有的停止入口"
    assert branch_mod.forks(_path(panel)) == (), "未静止 ⇒ 一条 fork 记录都不许写"
    assert panel.input_text() == "", "被拒时输入区一个字都不动"
    assert RECALLED in _visible(panel)


# ================================================================ 2. 等到真实终态
def test_the_recall_waits_for_the_real_terminal_state_then_forks(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    rid = _two_turns(panel, service)
    # 停止之后的**真实终态**：是排队信号，只有事件循环转起来才会到。
    QTimer.singleShot(0, lambda: service.stopped.emit(rid))
    out = recall.recall_old_engine(panel, window_s=5.0)

    assert out.status in (recall.STATUS_OK, recall.STATUS_RESTORED_UNSAVED), out.reason
    assert any("先被停下" in fact for fact in out.facts), out.facts   # 真的走了"停+等"
    assert branch_mod.active_branch(_path(panel)) == out.branch_id
    assert _visible(panel) == ["第一条", "回答一"]
    assert panel.input_text() == RECALLED
    # 被停下的那一轮落盘的"半截回答"留在**原分支**上（缺键 = main），新分支看不见它。
    stopped_reply = panel.session.messages[-1]
    assert str(getattr(stopped_reply, "branch_id", "") or "") == "", stopped_reply.content
    on_main = branch_mod.visible_messages(
        _path(panel), list(panel.session.messages), branch_id=branch_mod.DEFAULT_BRANCH)
    assert [m.content for m in on_main][:3] == ["第一条", "回答一", RECALLED], [
        m.content for m in on_main]
    assert "未完成" in on_main[-1].content, "被停下的那一轮只留下'没做完'这一句，且留在原分支"


# ================================================================ 3. 结束态直接 fork
def test_a_completed_turn_is_recalled_without_asking_for_a_stop(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)          # 这一轮已经结束
    stops = service.stopped_calls

    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_OK, out.reason
    assert service.stopped_calls == stops, "结束态不该再发 stop"
    assert out.text == RECALLED
    assert out.branch_id and branch_mod.active_branch(_path(panel)) == out.branch_id
    assert _visible(panel) == ["第一条", "回答一"]
    assert panel.input_text() == RECALLED


# ================================================================ 4. 附件 / 草稿 / 光标
def test_the_recalled_turn_comes_back_with_text_attachments_and_draft(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)

    source = tmp_path / "需求.txt"
    source.write_text("附件正文", encoding="utf-8")
    session_id = panel._current_session_id()
    turn_id = _flat_ids(panel)[RECALLED]
    ledger = attachment_store_mod.AttachmentLedger(cfg, session_id)
    record = ledger.record(turn_id=turn_id, text=RECALLED, display_text=RECALLED,
                           paths=[str(source)])
    assert record.accepted, record.reason

    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_OK, out.reason
    assert [Path(str(item)) for item in out.attachments] == [source], out.missing
    assert [Path(str(item)) for item in panel.attachment_paths] == [source]
    assert out.cursor == len(RECALLED)
    read = draft_store_mod.DraftStore(cfg, session_id).read()
    assert read.ok and read.draft is not None
    assert read.draft.text == RECALLED, "正文已经落成本会话草稿"


# ================================================================ 5. 单飞 / 跨会话
def test_a_second_recall_while_the_first_is_waiting_is_refused(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    _two_turns(panel, service)                        # 在飞 ⇒ 第一次会进等待
    second = {}

    def _wait(probe, window_s):
        second["outcome"] = recall.recall_old_engine(panel, window_s=0.0)
        return False                                  # 这一轮始终没静止

    out = recall.recall_old_engine(panel, wait=_wait, window_s=0.1)
    assert out.status == recall.STATUS_REFUSED
    assert second["outcome"].status == recall.STATUS_BUSY, second["outcome"].reason
    assert branch_mod.forks(_path(panel)) == ()


def test_a_message_from_another_session_is_refused(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    foreign = panel.session.messages[0].message_id
    # 换一条会话：同一条消息 id 不再是"这一条会话的当前分支上的"
    panel.session.messages.append(ChatMessage("user", "别处的"))
    out = recall.recall_old_engine(panel, turn_id="不存在的回合")
    assert out.status == recall.STATUS_FOREIGN
    assert branch_mod.forks(_path(panel)) == ()

    out2 = recall.recall_old_engine(panel, turn_id=foreign)
    assert out2.status == recall.STATUS_OK, out2.reason   # 同一会话里仍然可以撤回


# ================================================================ 6. 文件不自动回滚
def test_an_assistant_answer_cannot_be_recalled(tmp_path):
    """只能撤回用户自己发出去的那一条（助手回答拿回输入框 = 替模型重说一遍）。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    answer_id = next(m.message_id for m in panel.session.messages if m.role == "assistant")

    out = recall.recall_old_engine(panel, turn_id=answer_id)
    assert out.status == recall.STATUS_FOREIGN, out.reason
    assert branch_mod.forks(_path(panel)) == ()
    assert panel.input_text() == ""


def test_the_recall_never_rewinds_files_but_says_so(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)

    change = rewind_mod.FileChange(path="C:/tmp/a.txt", kind="write", restorable=True)
    monkeypatch.setattr(rewind_mod, "list_changes", lambda *a, **k: (change,))
    calls: list = []
    monkeypatch.setattr(rewind_mod, "restore_turn",
                        lambda *a, **k: calls.append(a) or None)

    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_OK, out.reason
    assert calls == [], "消息撤回**不许**自动回滚文件"
    assert any("回滚" in fact for fact in out.facts), out.facts


# ================================================================ 6b. 分支记录写盘失败
def _break_branch_save(monkeypatch):
    """让分支记录**写不进盘**（`_save` 走它的 OSError 分支）；返回真的那个，供显式还原。

    **不要用 `monkeypatch.undo()` 还原**：`monkeypatch` 是函数级共享实例，`undo()` 会把
    conftest 那几条 autouse 的补丁（含 `DSH_PET_ASSISTANT_ENGINE=off`）一起撤掉，于是下一
    轮会跑去 Harness 通道——测出来的东西跟被测行为无关。
    """
    real = branch_mod._save
    monkeypatch.setattr(branch_mod, "_save", lambda *args, **kwargs: False)
    return real


def _restore_branch_save(monkeypatch, real) -> None:
    monkeypatch.setattr(branch_mod, "_save", real)


def test_a_failed_branch_save_still_switches_the_next_turn_to_the_new_branch(tmp_path, monkeypatch):
    """写盘失败之后**下一轮绝不能写回旧分支**（内存先赢，与 R2a 同语义）。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    session_id = panel._current_session_id()
    path = _path(panel)

    real_save = _break_branch_save(monkeypatch)
    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_RESTORED_UNSAVED, out.status
    assert out.branch_record == "memory_only", out.branch_record
    assert branch_mod.branch_record_state(path) == "memory_only"
    assert not branch_mod.sidecar_path(path).exists(), "这一轮确实没写进盘"
    assert branch_mod.active_branch(path) == out.branch_id, "内存里已经切过去了"
    _restore_branch_save(monkeypatch, real_save)

    # 紧接着发下一轮：它必须盖**新**分支，请求体里不许有被撤回那条。
    _send(panel, service, "下一轮")
    body = "\n".join(str(item["content"]) for item in service.sent[-1][0])
    assert RECALLED not in body
    _finish(service, panel, "回答三")

    stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
    stamped = next(m for m in stored.messages if m.content == "下一轮")
    assert stamped.branch_id == out.branch_id, "写盘失败之后仍然只写新分支"
    assert [m.content for m in asst_session.visible_messages(cfg, stored)] == [
        "第一条", "回答一", "下一轮", "回答三"]


def test_the_search_index_follows_an_unsaved_branch_switch(tmp_path, monkeypatch):
    """搜索的缓存判据要含**内存里的记录代次**：写盘失败时 sidecar 文件没变，缓存不能骗人。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)

    searcher = search_mod.SessionSearcher.for_config(cfg)
    assert searcher.search(RECALLED).hits, "撤回之前搜得到（顺手把缓存建起来）"

    real_save = _break_branch_save(monkeypatch)
    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_RESTORED_UNSAVED
    _restore_branch_save(monkeypatch, real_save)

    assert searcher.search(RECALLED).hits == (), "内存里已经切到新分支，搜索不许再给旧分支的内容"
    assert searcher.search("第一条").hits


def test_a_pending_branch_record_is_flushed_on_the_next_turn(tmp_path, monkeypatch):
    """补写：下一次提问时把内存里那条记录写进盘，之后重启也还在。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    session_id = panel._current_session_id()
    path = _path(panel)

    real_save = _break_branch_save(monkeypatch)
    out = recall.recall_old_engine(panel)
    assert branch_mod.branch_record_state(path) == "memory_only"
    _restore_branch_save(monkeypatch, real_save)

    _send(panel, service, "再问一句")          # prepare_turn 顺手补写
    _finish(service, panel, "回答三")
    assert branch_mod.branch_record_state(path) == "saved"
    assert branch_mod.sidecar_path(path).is_file()
    assert [item.branch_id for item in branch_mod.forks(path)] == [out.branch_id]

    # 重启（内存丢）之后仍然在新分支上，可见历史不变
    branch_mod.reset_memory()
    assert branch_mod.active_branch(path) == out.branch_id
    stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
    assert [m.content for m in asst_session.visible_messages(cfg, stored)] == [
        "第一条", "回答一", "再问一句", "回答三"]


def test_the_list_preview_follows_an_unsaved_branch_switch(tmp_path, monkeypatch):
    """写盘失败时 sidecar 文件不存在：列表 preview 也必须按**内存里的记录**算。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text(RECALLED)                    # 第一条用户消息就是要撤回的那条
    panel.send_message()
    _finish(service, panel, RECALLED_ANSWER)
    session_id = panel._current_session_id()

    real_save = _break_branch_save(monkeypatch)
    out = recall.recall_old_engine(panel)
    assert out.branch_record == "memory_only"
    listed = {meta.session_id: meta for meta in asst_session.list_meta(cfg)}
    stored = {meta.session_id: meta for meta in
              asst_session.store(cfg).list_meta(asst_session.character_id())}
    assert listed[session_id].preview == "", listed[session_id].preview
    assert stored[session_id].preview == RECALLED, "store 的 .meta 仍是全量口径"
    _restore_branch_save(monkeypatch, real_save)


def test_a_pending_branch_record_is_flushed_when_the_list_refreshes(tmp_path, monkeypatch):
    """补写：刷新会话列表（打开会话的那条路）也顺手补上。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    path = _path(panel)

    real_save = _break_branch_save(monkeypatch)
    asst_session.forget_preview_cache()
    out = recall.recall_old_engine(panel)
    assert branch_mod.branch_record_state(path) == "memory_only"
    _restore_branch_save(monkeypatch, real_save)

    asst_session.list_meta(cfg)
    assert branch_mod.branch_record_state(path) == "saved"


def test_after_a_restart_an_unsaved_recall_is_honestly_absent(tmp_path, monkeypatch):
    """重启之后那条没写进盘的记录**如实未知**：活动分支退回盘上的真相（默认分支）。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    session_id = panel._current_session_id()
    path = _path(panel)

    real_save = _break_branch_save(monkeypatch)
    out = recall.recall_old_engine(panel)
    assert out.branch_record == "memory_only"
    _restore_branch_save(monkeypatch, real_save)

    branch_mod.reset_memory()                  # 重启：内存里那一条没了
    assert branch_mod.branch_record_state(path) == "absent"
    assert branch_mod.active_branch(path) == branch_mod.DEFAULT_BRANCH
    stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
    assert [m.content for m in asst_session.visible_messages(cfg, stored)] == [
        "第一条", "回答一", RECALLED, RECALLED_ANSWER], "没有记录 = 看得到全部（旧行为）"


def test_a_nested_recall_after_a_failed_save_flushes_both_records(tmp_path, monkeypatch):
    """嵌套 + 写盘失败：两条记录都在内存里，补写之后**父链完整**，重启仍正确。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    _send(panel, service, "第二问")
    _finish(service, panel, "回答二")
    session_id = panel._current_session_id()
    path = _path(panel)

    real_save = _break_branch_save(monkeypatch)
    first = recall.recall_old_engine(panel, turn_id=_flat_ids(panel)["第二问"])
    assert first.status == recall.STATUS_RESTORED_UNSAVED, first.reason
    second = recall.recall_old_engine(panel, turn_id=_flat_ids(panel)[RECALLED])
    assert second.status == recall.STATUS_RESTORED_UNSAVED, second.reason
    assert second.branch_id != first.branch_id
    _restore_branch_save(monkeypatch, real_save)

    # 补写（下一次提问）→ 两条记录一起落盘，父链完整
    _send(panel, service, "第三问")
    _finish(service, panel, "回答三")
    assert {item.branch_id for item in branch_mod.forks(path)} == {
        first.branch_id, second.branch_id}
    branch_mod.reset_memory()
    stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
    assert [m.content for m in asst_session.visible_messages(cfg, stored)] == [
        "第一条", "回答一", "第三问", "回答三"]


# ================================================================ 7. 读侧（搜索 / 列表 / 重启）
def test_the_search_index_skips_recalled_messages_and_follows_the_branch(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)

    searcher = search_mod.SessionSearcher.for_config(cfg)
    before = searcher.search(RECALLED)
    assert before.hits, "撤回之前它当然搜得到"

    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_OK, out.reason

    after = searcher.search(RECALLED)
    assert after.hits == (), "撤回之后搜索索引不许再给出那一轮"
    assert searcher.search("第一条").hits, "其它历史照旧搜得到"


def test_the_session_list_preview_skips_recalled_messages(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text(RECALLED)                    # 第一条用户消息就是要撤回的那条
    panel.send_message()
    _finish(service, panel, RECALLED_ANSWER)
    session_id = panel._current_session_id()

    metas = {meta.session_id: meta for meta in asst_session.list_meta(cfg)}
    assert metas[session_id].preview == RECALLED, "撤回之前 preview 就是它"

    out = recall.recall_old_engine(panel, turn_id=_flat_ids(panel)[RECALLED])
    assert out.status == recall.STATUS_OK, out.reason
    # 新分支上重新问一句：preview 必须是**这一条**，不是被撤回那句
    _send(panel, service, "重新问的一句")
    _finish(service, panel, "回答三")

    listed = {meta.session_id: meta for meta in asst_session.list_meta(cfg)}
    stored = {meta.session_id: meta for meta in
              asst_session.store(cfg).list_meta(asst_session.character_id())}
    assert listed[session_id].preview == "重新问的一句", listed[session_id].preview
    assert stored[session_id].preview == RECALLED, "store 的 .meta 仍是全量口径（不被改写）"

    # 分支变了 → 同一份缓存必须失效（再撤回一次，preview 跟着换）
    asst_session.forget_preview_cache()
    listed2 = {meta.session_id: meta for meta in asst_session.list_meta(cfg)}
    assert listed2[session_id].preview == "重新问的一句"


def test_an_old_session_is_indexed_and_cached_exactly_as_before(tmp_path):
    """旧会话（无分支记录）：搜索照旧搜得到全部消息，缓存判据也不变（签名尾巴是 (0,0)）。"""
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    assert not branch_mod.sidecar_path(_path(panel)).exists()

    searcher = search_mod.SessionSearcher.for_config(cfg)
    assert searcher.search("第一条").hits
    assert searcher.search(RECALLED).hits, "没 fork 过：全部都该搜得到"
    second = searcher.search("回答一")
    assert second.hits and second.cache_hits >= 1, "签名没变就必须命中缓存"


def test_an_old_session_keeps_its_stored_preview(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("老会话第一句")
    panel.send_message()
    _finish(service, panel, "老回答")
    session_id = panel._current_session_id()
    stored = {meta.session_id: meta for meta in
              asst_session.store(cfg).list_meta(asst_session.character_id())}
    listed = {meta.session_id: meta for meta in asst_session.list_meta(cfg)}
    assert listed[session_id].preview == stored[session_id].preview == "老会话第一句"
    assert not branch_mod.sidecar_path(_path(panel)).exists(), "读列表不许建分支记录"


def test_a_new_turn_after_a_restart_writes_on_the_surviving_branch(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.set_input_text("第一条")
    panel.send_message()
    _finish(service, panel, "回答一")
    _send(panel, service, RECALLED)
    _finish(service, panel, RECALLED_ANSWER)
    out = recall.recall_old_engine(panel)
    assert out.status == recall.STATUS_OK, out.reason
    branch = out.branch_id
    session_id = panel._current_session_id()

    branch_mod.forget_runs()          # 模拟重启：回合绑定与内存态一起丢
    asst_session.store(cfg).flush()
    panel.session = asst_session.store(cfg).load(session_id, asst_session.character_id())
    panel._load_session()
    app.processEvents()
    assert _visible(panel) == ["第一条", "回答一"]
    shown = "\n".join(bubble.text() for bubble in panel._bubbles)
    assert RECALLED not in shown and RECALLED_ANSWER not in shown

    _send(panel, service, "重启之后的一句")
    _finish(service, panel, "重开之后的回答")
    raw = asst_session.store(cfg).load(session_id, asst_session.character_id())
    stamped = next(m for m in raw.messages if m.content == "重启之后的一句")
    assert stamped.branch_id == branch, "重启之后仍按盘上的活动分支写"
    assert [m.content for m in asst_session.visible_messages(cfg, raw)] == [
        "第一条", "回答一", "重启之后的一句", "重开之后的回答"]
