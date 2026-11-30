# -*- coding: utf-8 -*-
"""K7 压缩可见性：开始 / 成功 / 失败与**省略量**都要看得见，失败不许静默。

真源只有一个：`pet.chat.compaction` 的进程内状态（`compaction_state`）。本批只是把
它已有的 `idle/inflight/failed` 扩展成"带省略量与结果码"，面板读同一份状态——
**不新增第二真源**、不重做压缩机制、不动后台线程模型。

归属纪律：压缩状态按 `session_id` 索引，助手面板只读**自己那个会话**的状态；
角色/普通 AI 会话的压缩绝不显示在助手窗口里。
"""

from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.chat.compaction import (  # noqa: E402
    compaction_state,
    schedule_compaction,
)
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.session_store import SessionStore  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _send  # noqa: E402

app = QApplication.instance() or QApplication([])

ROLEPLAY = "shenshen"


def _pump_until(predicate, budget: float = 20.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _messages(count: int = 40) -> list[ChatMessage]:
    return [ChatMessage("user", f"内容{index}", message_id=f"m{index}")
            for index in range(1, count + 1)]


def _session(store: SessionStore, character: str = ROLEPLAY):
    session = store.create(character, "openai-main", "prompt")
    session.messages = _messages()
    store.save(session)
    return session


def _wait_terminal(session_id: str, budget: float = 20.0):
    deadline = time.monotonic() + budget
    state = compaction_state(session_id)
    while state.state == "inflight" and time.monotonic() < deadline:
        time.sleep(0.01)
        state = compaction_state(session_id)
    return state


# ---------------------------------------------------------------- 1. 状态层（无 Qt）


def test_the_planned_omitted_amount_is_visible_while_inflight(tmp_path):
    """一开始就该知道"这一批要省略多少条/多少字"。"""
    cfg = Config(base=tmp_path)
    store = SessionStore(cfg.dir)
    session = _session(store)
    started = threading.Event()
    release = threading.Event()

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(10)
            return {"content": "模型摘要"}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=ROLEPLAY, messages=session.messages,
            provider=_Blocking(), provider_config=cfg.chat_settings().active_config,
        ) is True
        assert started.wait(10)
        state = compaction_state(session.session_id)
        assert state.state == "inflight"
        assert state.omitted_messages > 0, state
        assert state.omitted_chars > 0, state
    finally:
        release.set()
        store.flush(timeout=20)


def test_success_records_ok_with_the_omitted_amount(tmp_path):
    cfg = Config(base=tmp_path)
    store = SessionStore(cfg.dir)
    session = _session(store)

    class _Ok:
        def _complete_json(self, payload, provider_config, response_holder):
            return {"content": "模型摘要"}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=ROLEPLAY, messages=session.messages,
            provider=_Ok(), provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_terminal(session.session_id)
        assert state.state == "idle", state
        assert state.outcome == "ok", state
        assert state.omitted_messages > 0
        assert state.omitted_chars > 0
    finally:
        store.flush(timeout=20)


def test_failure_is_recorded_with_a_reason(tmp_path):
    cfg = Config(base=tmp_path)
    store = SessionStore(cfg.dir)
    session = _session(store)

    class _Boom:
        def _complete_json(self, payload, provider_config, response_holder):
            raise RuntimeError("provider down")

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=ROLEPLAY, messages=session.messages,
            provider=_Boom(), provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_terminal(session.session_id)
        assert state.state == "failed"
        assert "RuntimeError" in state.failure
        assert state.outcome == "failed"
    finally:
        store.flush(timeout=20)


def test_an_empty_summary_is_not_reported_as_success(tmp_path):
    """模型回了空摘要 = 这一批没压成：不许记成 ok（那会让用户以为历史被省掉了）。"""
    cfg = Config(base=tmp_path)
    store = SessionStore(cfg.dir)
    session = _session(store)

    class _Empty:
        def _complete_json(self, payload, provider_config, response_holder):
            return {"content": "   "}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=ROLEPLAY, messages=session.messages,
            provider=_Empty(), provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_terminal(session.session_id)
        assert state.state != "failed", "空摘要不是异常，别把状态从 idle 改坏"
        assert state.outcome != "ok", state
    finally:
        store.flush(timeout=20)


# ---------------------------------------------------------------- 2. 面板可见性


def _grow_session(panel, count: int = 40) -> None:
    panel.session.messages = list(panel.session.messages) + _messages(count)


def _arm_compaction(panel, service, provider) -> None:
    """把"这一轮会触发后台压缩"装好：真实 schedule + 真实后台线程。"""
    service.provider = provider
    panel.config.set("chat_auto_compact", True)
    # 触发阈值压到最低：40 条消息一定会触发
    panel.config.set("chat_compact_trigger_messages", 4)
    _grow_session(panel)


def test_the_panel_shows_the_compaction_starting_and_finishing(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    started = threading.Event()
    release = threading.Event()

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(20)
            return {"content": "这一段历史的摘要"}

    try:
        _arm_compaction(panel, service, _Blocking())
        rid = _send(panel, service, "做件事")
        assert started.wait(20), "后台压缩没开始"
        assert _pump_until(lambda: "压缩" in panel.compaction_text()), panel.compaction_text()
        assert "正在" in panel.compaction_text(), panel.compaction_text()

        release.set()
        assert _pump_until(
            lambda: "已压缩" in panel.compaction_text()), panel.compaction_text()
        assert "条" in panel.compaction_text(), panel.compaction_text()
        # 清理这一轮
        service.finished.emit(rid, "好了")
        app.processEvents()
    finally:
        release.set()
        panel.store.flush(timeout=20)
        panel.deleteLater()
        _pump_deferred()


def test_the_panel_shows_a_compaction_failure_instead_of_staying_silent(tmp_path):
    panel, service, cfg = _panel(tmp_path)

    class _Boom:
        def _complete_json(self, payload, provider_config, response_holder):
            raise RuntimeError("provider down")

    try:
        _arm_compaction(panel, service, _Boom())
        rid = _send(panel, service, "做件事")
        assert _pump_until(
            lambda: "压缩失败" in panel.compaction_text()), panel.compaction_text()
        assert "RuntimeError" in panel.compaction_tooltip(), panel.compaction_tooltip()
        service.finished.emit(rid, "好了")
        app.processEvents()
    finally:
        panel.store.flush(timeout=20)
        panel.deleteLater()
        _pump_deferred()


def test_another_sessions_compaction_is_never_shown_in_the_assistant_panel(tmp_path):
    """角色会话的压缩状态在助手窗口里必须不可见（按 session 归属，不按进程全局）。"""
    panel, service, cfg = _panel(tmp_path)
    store = SessionStore(cfg.dir)
    role_session = _session(store)

    class _Ok:
        def _complete_json(self, payload, provider_config, response_holder):
            return {"content": "角色历史摘要"}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=role_session.session_id,
            character_id=ROLEPLAY, messages=role_session.messages,
            provider=_Ok(), provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_terminal(role_session.session_id)
        assert state.outcome == "ok"
        assert panel.session.session_id != role_session.session_id
        panel.refresh_compaction()
        assert panel.compaction_text() == "", panel.compaction_text()
    finally:
        store.flush(timeout=20)
        panel.deleteLater()
        _pump_deferred()


def test_no_compaction_yet_leaves_the_label_empty(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.refresh_compaction()
        assert panel.compaction_text() == ""
        assert panel.compaction_label.isHidden() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 3. K7 返工（P2-5 / P2-6）


def test_the_inflight_state_already_shows_the_known_omitted_amount(tmp_path):
    """P2-5：开始阶段就说清"这一批要省略多少"，不是一个没有数字的"正在压缩"。"""
    panel, service, cfg = _panel(tmp_path)
    started = threading.Event()
    release = threading.Event()

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(20)
            return {"content": "摘要"}

    try:
        _arm_compaction(panel, service, _Blocking())
        rid = _send(panel, service, "做件事")
        assert started.wait(20)
        assert _pump_until(lambda: "正在" in panel.compaction_text()), panel.compaction_text()
        tooltip = panel.compaction_tooltip()
        assert "省略" in tooltip and "条" in tooltip, tooltip
        release.set()
        assert _pump_until(lambda: "已压缩" in panel.compaction_text()), panel.compaction_text()
        service.finished.emit(rid, "好了")
        app.processEvents()
    finally:
        release.set()
        panel.store.flush(timeout=20)
        panel.deleteLater()
        _pump_deferred()


def test_switching_sessions_mid_compaction_resumes_the_poll(tmp_path):
    """P2-5：在途时切走再切回来，轮询要重新接上（不能永久停表）。"""
    panel, service, cfg = _panel(tmp_path)
    started = threading.Event()
    release = threading.Event()

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(20)
            return {"content": "摘要"}

    try:
        _arm_compaction(panel, service, _Blocking())
        rid = _send(panel, service, "做件事")
        assert started.wait(20)
        busy_session = panel.session

        # 切到另一个会话（原来的会话在途）→ 再切回来
        panel.session = asst_session.new_session(
            cfg, provider_id="p", system_prompt="")
        panel._load_session()
        assert panel.compaction_text() == ""
        panel.session = busy_session
        panel._load_session()
        assert _pump_until(lambda: "正在" in panel.compaction_text()), panel.compaction_text()

        release.set()
        assert _pump_until(
            lambda: "已压缩" in panel.compaction_text(), budget=30), panel.compaction_text()
        service.finished.emit(rid, "好了")
        app.processEvents()
    finally:
        release.set()
        panel.store.flush(timeout=20)
        panel.deleteLater()
        _pump_deferred()


def test_a_rebuilt_panel_picks_the_running_compaction_back_up(tmp_path):
    """P2-5：关掉面板再重开，在途的压缩仍会被盯到终态。"""
    panel, service, cfg = _panel(tmp_path)
    started = threading.Event()
    release = threading.Event()

    class _Blocking:
        def _complete_json(self, payload, provider_config, response_holder):
            started.set()
            release.wait(20)
            return {"content": "摘要"}

    try:
        _arm_compaction(panel, service, _Blocking())
        rid = _send(panel, service, "做件事")
        assert started.wait(20)
        busy_session = panel.session
        service.finished.emit(rid, "好了")
        app.processEvents()
        panel.close()
        _pump_deferred()

        fresh, fresh_service, _fresh_cfg = _panel(tmp_path)
        try:
            fresh.session = busy_session
            fresh._load_session()
            assert _pump_until(lambda: "正在" in fresh.compaction_text()), fresh.compaction_text()
            release.set()
            assert _pump_until(
                lambda: "已压缩" in fresh.compaction_text(), budget=30), fresh.compaction_text()
        finally:
            fresh.store.flush(timeout=20)
            fresh.deleteLater()
            _pump_deferred()
    finally:
        release.set()
        panel.store.flush(timeout=20)
        _pump_deferred()


def test_an_accepted_but_failed_write_is_not_reported_as_compressed(
        tmp_path, monkeypatch):
    """P2-6：`save` 只是被异步接受；写盘失败时必须报"未写入"，不许说已压缩。"""
    cfg = Config(base=tmp_path)
    store = SessionStore(cfg.dir)
    session = _session(store)
    before = store.load(session.session_id, ROLEPLAY)
    assert before is not None and not (before.summary or {}).get("text")

    class _Ok:
        def _complete_json(self, payload, provider_config, response_holder):
            return {"content": "模型摘要"}

    # 写盘屏障报失败（等价于"已接受但没写成"）
    monkeypatch.setattr(store, "flush", lambda timeout=10.0: False)
    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=ROLEPLAY, messages=session.messages,
            provider=_Ok(), provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_terminal(session.session_id)
        assert state.outcome == "commit_failed", state
        assert state.outcome != "ok"
    finally:
        store.flush(timeout=20)


def test_a_successful_compaction_is_reported_only_after_the_write_landed(tmp_path):
    """正面对照：真实写盘完成之后才是 `ok`，且摘要真的在盘上。"""
    cfg = Config(base=tmp_path)
    store = SessionStore(cfg.dir)
    session = _session(store)

    class _Ok:
        def _complete_json(self, payload, provider_config, response_holder):
            return {"content": "真的写进去了"}

    try:
        assert schedule_compaction(
            config=cfg, store=store, session_id=session.session_id,
            character_id=ROLEPLAY, messages=session.messages,
            provider=_Ok(), provider_config=cfg.chat_settings().active_config,
        ) is True
        state = _wait_terminal(session.session_id)
        assert state.outcome == "ok", state
        store.flush(timeout=20)
        on_disk = store.load(session.session_id, ROLEPLAY)
        assert on_disk is not None
        assert (on_disk.summary or {}).get("text") == "真的写进去了", on_disk.summary
    finally:
        store.flush(timeout=20)


def test_a_compaction_that_did_not_land_never_shows_as_compressed_in_the_panel(
        tmp_path, monkeypatch):
    """P2-6 的界面侧：写失败时面板显示"压缩未写入"，不能显示"已压缩"。"""
    panel, service, cfg = _panel(tmp_path)

    class _Ok:
        def _complete_json(self, payload, provider_config, response_holder):
            return {"content": "模型摘要"}

    try:
        _arm_compaction(panel, service, _Ok())
        monkeypatch.setattr(panel.store, "flush", lambda timeout=10.0: False)
        rid = _send(panel, service, "做件事")
        assert _pump_until(
            lambda: "压缩未写入" in panel.compaction_text(), budget=30), panel.compaction_text()
        assert "已压缩" not in panel.compaction_text(), panel.compaction_text()
        service.finished.emit(rid, "好了")
        app.processEvents()
    finally:
        panel.store.flush(timeout=20)
        panel.deleteLater()
        _pump_deferred()
