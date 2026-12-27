# -*- coding: utf-8 -*-
"""K6B2 关窗续跑：busy close = hide，重开复用同一 panel/service/worker。

这一族盯的是**真实生命周期**（真 QThread + 真 `ChatService` + 真 provider 编排 +
真工具注册表 + 真 entry 槽位），不是 helper：

1. busy 关闭**不**取消模型流/工具/执行，重开后是同一个 request/session/worker，
   delta/activity/terminal 只交付一次；
2. 隐藏期间完成：回复、work_record、journal、audit 全部落盘；没有
   "QThread: Destroyed while running"；彻底终态后的延迟释放在重开时取消；
3. busy 关闭→重开→停止只停本 turn；反复关闭/重开不重复释放；
4. idle 关闭照旧销毁；多 panel 不串会话；K6A 迟到 follow-up 不被隐藏/释放竞争重复启动；
5. 反复开关线程与内存回落；GUI 不同步等盘（关闭调用本身不同步等 worker）。
"""

from __future__ import annotations

import gc
import json
import os
import threading
import time
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import entry as asst_entry  # noqa: E402
from pet.assistant import live_panels  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import work_record as work_record_mod  # noqa: E402
from pet.chat import lifecycle as lifecycle_mod  # noqa: E402
from pet.chat.agent_tools import AUDIT_FILE_NAME  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402
from tests.test_assistant_steering_panel import (  # noqa: E402
    _Scripted,
    _pump_until,
    _real_panel,
)

app = QApplication.instance() or QApplication([])

ROLE_USER = asst_cards.ROLE_USER
ROLE_ASSISTANT = asst_cards.ROLE_ASSISTANT


# ---------------------------------------------------------------- 小工具


def _tool_call(call_id, path, content="hi"):
    return {"id": call_id, "type": "function",
            "function": {"name": "fs_write",
                         "arguments": json.dumps({"path": path, "content": content},
                                                 ensure_ascii=False)}}


class _TailThread(QThread):
    """真实 QThread 收尾窗口：终态已交付，但线程稍后才开始退出。"""

    def run(self) -> None:
        time.sleep(0.2)


def _put_away(panel) -> None:
    """把面板**收起来但不动回合**（K6B2 那条"忙时隐藏"的生命周期）。

    2026-11-18 W66-B1 之后，可见面板上点关闭会先在页内问一句（「停并关闭」= 停 + 关，
    「不关」= 什么都不动）：台账 §B ① 要的正是这两条。于是"隐藏但回合继续跑"不再是
    关闭手势的默认结果，而是 **Esc / `reject()`** 这一条——`panel.done()` 忙时的分支
    就是原来的 `_hide_while_busy()`，字节不变。本族所有生命周期断言都从这条路进。
    """
    panel.reject()


def _close_real(panel, service) -> None:
    """测试收尾：把 gate 放掉、先收起再关窗、等 worker 退出（断言失败时也不留悬挂线程）。

    先 `reject()` 再 `close()`：可见面板上的关窗现在会先问一句，收尾不该被那张条拦住。
    """
    provider = getattr(service, "provider", None)
    for attr in ("answer_release", "planner_gate"):
        gate = getattr(provider, attr, None)
        if gate is not None:
            gate.set()
    try:
        _put_away(panel)
    except RuntimeError:
        pass
    try:
        panel.close()
    except RuntimeError:
        pass
    try:
        service.shutdown()
    except RuntimeError:
        pass
    _pump_deferred()


def _workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _session_contents(cfg, session_id):
    """按磁盘读会话正文（面板可能已被延迟释放，断言不许依赖它还活着）。"""
    store = asst_session.store(cfg)
    store.flush()
    session = store.load(session_id, asst_session.character_id())
    return [message.content for message in session.messages] if session else []


def _wait_until(predicate, budget: float = 25.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001 - 轮询期间的瞬时错误不算结论
            pass
        time.sleep(0.01)
    return predicate()


def _panel_with_workspace(tmp_path, provider, *, tag="cfg"):
    workspace = _workspace(tmp_path)
    panel, service, cfg = _real_panel(tmp_path / tag, provider, workspace=workspace)
    return panel, service, cfg, workspace


def _session_file(cfg, session_id):
    store = asst_session.store(cfg)
    store.flush()
    return store.load(session_id, asst_session.character_id())


def _journal_fold(cfg, session_id):
    # 目录里还有 .index.json 索引文件：未排序 glob + [-1] 在 APFS 哈希序下会挑到索引而非回合文件
    paths = [p for p in journal_mod.journal_dir(cfg, session_id).glob("*.json")
             if not p.name.startswith(".")]
    turns = sorted(p.stem for p in paths)
    assert turns, "这一轮必须有事件流水"
    return journal_mod.load_turn(cfg, session_id, turns[-1])


def _audit_rows(cfg):
    path = cfg.dir / AUDIT_FILE_NAME
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class _Instance:
    """`PetInstance` 的最小替身：只提供 `entry.open_panel` 真正用到的那几个面。"""

    def __init__(self, cfg):
        import shiboken6

        self.config = cfg
        self.enable_chat = True
        self.assistant_panel = None
        self.presented: list = []
        self._valid = staticmethod(lambda window: window is not None
                                   and shiboken6.isValid(window))

    def _chat_window_usable(self, window):
        return _valid_window(window)

    def _present_dialog(self, window, before_present=None, attempt=0):
        self.presented.append(window)
        window.show()
        window.raise_()


def _valid_window(window) -> bool:
    import shiboken6

    return window is not None and shiboken6.isValid(window)


# ---------------------------------------------------------------- 1. busy close = hide


def test_a_busy_close_asks_first_and_a_put_away_keeps_the_stream(tmp_path):
    """忙时点关闭**先问一句**；「不关」什么都不动，"收起来但回合继续跑"走 Esc。

    改前这一条叫 `test_a_busy_close_hides_without_stopping_the_stream`，钉的是"忙时关窗
    = 只隐藏"。2026-11-18 用户口径（台账 §B ①）把关闭手势改成了先问一句：
    「停并关闭」= 停 + 关（`_release()`），「不关」= 什么都不动。于是隐藏这条生命周期
    改由 Esc / `reject()` 承载（`panel.done()` 忙时分支就是原来的 `_hide_while_busy()`）。
    本用例两半都钉：关窗只把确认条摆出来、一个回合动作都不做；收起来之后 worker 照跑、
    request/worker 不变、不 stop、终态只交付一次。
    """
    provider = _Scripted(answer="慢慢答完")
    provider.answer_gate = True
    panel, service, cfg, _workspace_dir = _panel_with_workspace(tmp_path, provider)
    stop_calls: list = []
    real_stop = service.stop

    def counting_stop():
        stop_calls.append(1)
        return real_stop()

    service.stop = counting_stop
    try:
        panel.show()
        panel.set_input_text("写个文件")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set), "最终回答没开始"
        rid = panel._active_request_id
        worker = service._worker
        assert rid and worker is not None

        before_close = len(stop_calls)
        panel.close()
        app.processEvents()
        assert panel.close_confirm.is_open(), "忙时点关闭必须先问一句"
        assert panel.isVisible(), "问法是页内确认条，不是把窗口关掉"
        assert len(stop_calls) == before_close, "还没回答就 stop = 把正在跑的回合打断"
        assert panel._active_request_id == rid
        panel.close_confirm.cancel_button.click()
        app.processEvents()
        assert not panel.close_confirm.is_open(), "「不关」只把条收起来"
        assert panel.isVisible() and panel.has_live_work(), "「不关」什么都不动"

        before_close = len(stop_calls)
        _put_away(panel)
        app.processEvents()

        assert panel.isHidden(), "收起来（Esc / reject）必须只是隐藏"
        assert not panel._release_scheduled, "忙时不许排删除"
        assert len(stop_calls) == before_close, "忙时收起不许 stop 回合"
        assert service._detached is False, "不许摘线（摘线会丢掉后续终态）"
        assert panel._active_request_id == rid, "同一个 request"
        assert service._worker is worker, "同一个 worker"
        assert service.has_running_workers() is True, "模型流必须还在跑"

        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text().startswith("完成")), panel.state_text()
        _pump_until(lambda: not service.has_running_workers())

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        replies = [m.content for m in session.messages if m.role == ROLE_ASSISTANT]
        assert replies == ["慢慢答完"], f"终态只交付一次：{replies}"
    finally:
        _close_real(panel, service)


def test_reopening_after_a_busy_close_presents_the_same_panel(tmp_path):
    """重开走 entry：同一个面板对象、同一个 service，不新建、不重发。"""
    provider = _Scripted(answer="答完了")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    instance = _Instance(cfg)
    instance.assistant_panel = panel
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        app.processEvents()
        assert panel.isHidden()

        asst_entry.open_panel(instance)
        app.processEvents()
        assert instance.assistant_panel is panel, "重开必须复用同一个面板"
        assert panel.isVisible(), "重开要把它重新呈现"
        assert panel._hidden_while_busy is False, "重开后不许再挂着「隐藏待释放」"
        assert len(instance.presented) == 1

        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text().startswith("完成"))
        _pump_until(lambda: not service.has_running_workers())
        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        assert [m.content for m in session.messages if m.role == ROLE_ASSISTANT] == ["答完了"]
    finally:
        _close_real(panel, service)


# ---------------------------------------------------------------- 2. 隐藏期间完成全落盘


def test_a_hidden_turn_still_persists_reply_work_record_journal_and_audit(tmp_path):
    """隐藏期间完成：会话正文、work_record、journal、audit 一个都不少。"""
    workspace = _workspace(tmp_path)
    target = workspace / "note.txt"
    provider = _Scripted(rounds=[{"content": "", "tool_calls": [
        _tool_call("c1", str(target))]}], answer="写好了")
    provider.answer_gate = True
    panel, service, cfg = _real_panel(tmp_path / "cfg", provider, workspace=workspace)
    session_id = panel.session.session_id
    try:
        panel.show()
        panel.set_input_text("写个文件")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set), "工具轮之后的最终回答没开始"
        assert target.is_file() and target.read_text(encoding="utf-8") == "hi", (
            "工具必须真的执行过（忙时关窗不许打断工具）")
        _put_away(panel)
        app.processEvents()
        assert panel.isHidden()

        provider.answer_release.set()
        assert _wait_until(lambda: len(_session_contents(cfg, session_id)) == 2), (
            _session_contents(cfg, session_id))
        _pump_until(lambda: not service.has_running_workers())
        _pump_until(lambda: not _valid_window(panel), 10.0)
        _pump_deferred()

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(session_id, asst_session.character_id())
        assert session is not None, "会话必须落盘"

        assert [m.role for m in session.messages] == ["user", "assistant"], (
            f"正文没落全：{[m.content for m in session.messages]}")
        assert "写好了" in session.messages[-1].content

        records = work_record_mod.load_records(cfg, session_id)
        tools = [entry["tool"] for turn in records for entry in turn["entries"]]
        assert tools == ["fs_write"], f"work_record 没落盘：{tools}"

        folded = _journal_fold(cfg, session_id)
        assert folded.terminal == journal_mod.OUTCOME_COMPLETED, folded.terminal
        assert folded.completed_tools == 1 and folded.open_calls == ()

        rows = [row for row in _audit_rows(cfg) if row.get("character") == "assistant"]
        assert rows, "audit 没落盘（执行细节真源）"
    finally:
        _close_real(panel, service)


def test_reopening_before_the_deferred_release_cancels_it(tmp_path):
    """彻底终态后的延迟释放，在用户重开时取消（真实 worker 生命周期）。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    releases: list = []
    real_release = lifecycle_mod._release_now

    def counting_release(window, svc):
        releases.append(window)
        return real_release(window, svc)

    lifecycle_mod._release_now = counting_release
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        app.processEvents()
        assert panel.isHidden()

        # 终态到达（仍在隐藏），worker 收尾期间把窗口重新打开
        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text().startswith("完成"))
        panel.show()
        app.processEvents()
        _pump_until(lambda: not service.has_running_workers())
        _pump_deferred()

        assert releases == [], "重开之后不许再删这个窗口"
        assert _valid_window(panel)
        assert panel._release_scheduled is False
    finally:
        lifecycle_mod._release_now = real_release
        _close_real(panel, service)


def test_reopening_after_release_was_scheduled_keeps_service_links(tmp_path, monkeypatch):
    """释放已排队但尚未执行时重开：取消删除，也不能提前摘掉记忆提炼 hook。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    releases: list = []
    monkeypatch.setattr(lifecycle_mod, "_release_now",
                        lambda window, svc: releases.append(window))
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        expected_hook = service.memory_extract_hook
        assert expected_hook is not None
        _put_away(panel)
        provider.answer_release.set()
        assert _pump_until(lambda: bool(releases)), "延迟释放没有真正排到执行点"

        panel.show()
        app.processEvents()

        assert panel._release_scheduled is False
        assert service.memory_extract_hook == expected_hook, (
            "只是取消删除就不得提前断掉后续回合仍要用的 service 链接")
    finally:
        _close_real(panel, service)


def test_a_hidden_idle_panel_is_released_after_the_turn_ends(tmp_path):
    """隐藏到底（用户没回来）：终态落盘之后按原释放路径销毁，不留常驻窗口。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        app.processEvents()
        provider.answer_release.set()
        assert _pump_until(lambda: not _valid_window(panel), 15.0), "隐藏到底没有释放窗口"
        _pump_deferred()
        store = asst_session.store(cfg)
        store.flush()
        sessions = [meta.session_id for meta in store.list_meta(asst_session.character_id())]
        session = store.load(sessions[0], asst_session.character_id())
        assert [m.role for m in session.messages] == ["user", "assistant"]
    finally:
        _close_real(panel, service)


# ---------------------------------------------------------------- 3. 停止只停本 turn


def test_busy_close_then_reopen_then_stop_stops_only_this_turn(tmp_path):
    """两个面板各跑一轮：停 A 只停 A，B 的流与终态不受影响。"""
    provider_a = _Scripted(answer="A 答完")
    provider_a.answer_gate = True
    provider_b = _Scripted(answer="B 答完")
    provider_b.answer_gate = True
    panel_a, service_a, cfg_a, _wa = _panel_with_workspace(tmp_path / "a", provider_a,
                                                          tag="cfg")
    panel_b, service_b, cfg_b, _wb = _panel_with_workspace(tmp_path / "b", provider_b,
                                                          tag="cfg")
    try:
        for panel, provider in ((panel_a, provider_a), (panel_b, provider_b)):
            panel.show()
            panel.set_input_text("做件事")
            panel.send_message()
            assert _pump_until(provider.answer_started.is_set)

        _put_away(panel_a)
        app.processEvents()
        assert panel_a.isHidden()
        panel_a.show()
        app.processEvents()

        panel_a.stop_message()
        provider_a.answer_release.set()      # 放掉测试闸门，让真实的取消路径走完
        assert _pump_until(lambda: "停下" in panel_a.state_text()), panel_a.state_text()
        _pump_until(lambda: not service_a.has_running_workers())

        assert service_b.has_running_workers() is True, "停 A 不许影响 B 的线程"
        assert panel_b._busy is True, "B 仍在跑"
        assert panel_b._active_request_id is not None
        fold_b = journal_mod.load_open_turns(cfg_b, panel_b.session.session_id)
        assert [item.turn_id for item in fold_b], "B 的流水不该有终态"

        provider_b.answer_release.set()
        assert _pump_until(lambda: panel_b.state_text().startswith("完成"))
        assert provider_b.answer_count == 1
    finally:
        _close_real(panel_a, service_a)
        _close_real(panel_b, service_b)


# ---------------------------------------------------------------- 4. idle / 多 panel


def test_an_idle_close_still_releases_the_window(tmp_path):
    """空闲关窗照旧销毁（与改动前逐位一致）：detach + 排队删除。"""
    provider = _Scripted(answer="答完")
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    try:
        panel.show()
        app.processEvents()
        assert not panel.has_live_work()
        panel.close()
        app.processEvents()
        assert panel._release_scheduled is True, "空闲关窗必须走原释放路径"
        assert service._detached is True
        _pump_until(lambda: not _valid_window(panel), 10.0)
        assert not _valid_window(panel)
    finally:
        _close_real(panel, service)


def test_repeated_close_and_reopen_releases_only_once(tmp_path):
    """反复关闭/重开：忙时只隐藏、不重复排删除；最后空闲关窗只销毁一次。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    releases: list = []
    real_release = lifecycle_mod._release_now

    def counting_release(window, svc):
        releases.append(window)
        return real_release(window, svc)

    lifecycle_mod._release_now = counting_release
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        for _ in range(3):
            _put_away(panel)
            app.processEvents()
            assert panel.isHidden()
            assert not panel._release_scheduled
            panel.show()
            app.processEvents()
        assert releases == []

        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text().startswith("完成"))
        _pump_until(lambda: not service.has_running_workers())
        panel.close()                     # 现在空闲 → 走原释放路径
        _pump_until(lambda: len(releases) == 1, 10.0)
        _pump_deferred()
        assert not _valid_window(panel), "空闲关窗必须真的销毁"
        assert len(releases) == 1, f"重复释放：{len(releases)}"
    finally:
        lifecycle_mod._release_now = real_release
        _close_real(panel, service)


def test_two_panels_keep_their_own_sessions_while_one_is_hidden(tmp_path):
    """多 panel 不串会话：隐藏 A 之后 A 只写自己的会话，B 完全不受影响。"""
    provider_a = _Scripted(answer="A 答完")
    provider_a.answer_gate = True
    provider_b = _Scripted(answer="B 答完")
    panel_a, service_a, cfg_a, _wa = _panel_with_workspace(tmp_path / "a", provider_a,
                                                          tag="cfg")
    panel_b, service_b, cfg_b, _wb = _panel_with_workspace(tmp_path / "b", provider_b)
    try:
        panel_a.show()
        panel_a.set_input_text("A 的问题")
        panel_a.send_message()
        assert _pump_until(provider_a.answer_started.is_set)
        _put_away(panel_a)
        app.processEvents()

        panel_b.show()
        panel_b.set_input_text("B 的问题")
        panel_b.send_message()
        assert _pump_until(lambda: panel_b.state_text().startswith("完成"))

        provider_a.answer_release.set()
        assert _pump_until(lambda: panel_a.state_text().startswith("完成"))
        for cfg, expected in ((cfg_a, "A 的问题"), (cfg_b, "B 的问题")):
            store = asst_session.store(cfg)
            store.flush()
            sessions = [meta.session_id for meta in
                        store.list_meta(asst_session.character_id())]
            assert len(sessions) == 1, sessions
            session = store.load(sessions[0], asst_session.character_id())
            assert [m.content for m in session.messages if m.role == ROLE_USER] == [expected]
    finally:
        _close_real(panel_a, service_a)
        _close_real(panel_b, service_b)


def test_a_late_followup_is_started_once_while_the_panel_is_hidden(tmp_path):
    """K6A 迟到 follow-up：面板隐藏时也必须只开一个后续回合，顺序 U0,A0,S1,A1。"""
    provider = _Scripted(answer="第一轮答完")
    provider.answers = ["第一轮答完", "后续答完"]
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    session_id = panel.session.session_id
    try:
        panel.show()
        panel.set_input_text("第一件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)

        panel.set_input_text("迟到的那句话")
        panel.send_message(steer=True)   # 忙时插话（W9-UX §4：显式入口）
        app.processEvents()
        assert panel.steering_pending() == 1

        _put_away(panel)
        app.processEvents()
        assert panel.isHidden()

        provider.answer_release.set()
        expected = ["第一件事", "第一轮答完", "迟到的那句话", "后续答完"]
        assert _wait_until(lambda: _session_contents(cfg, session_id) == expected), (
            _session_contents(cfg, session_id))
        _pump_until(lambda: not service.has_running_workers(), 15.0)
        _pump_deferred()
        assert provider.answer_count == 2, "迟到补充只许开一个后续回合"
    finally:
        _close_real(panel, service)


# ---------------------------------------------------------------- 5. 反复开关与 GUI


def test_repeated_open_and_close_returns_threads_and_releases_memory(tmp_path):
    """反复开关：线程不涨、面板对象真的被回收（弱引用失效）。

    用**同一个配置根**反复开关（真实用户的形态）：`SessionStore` 的异步写盘线程按根
    共享，第一轮预热之后线程数必须持平。每轮都换根会各建一条写盘线程，那是既有设计
    （按根一个 writer），不是本批引入的常驻。
    """
    provider = _Scripted(answer="答完")
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    workspace = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    assert cfg.save()
    refs: list = []

    def one_round(index: int) -> None:
        service = ChatService(provider=_Scripted(answer=f"第 {index} 轮"))
        panel = asst_panel.AssistantPanel(cfg, service=service)
        refs.append(weakref.ref(panel))
        panel.show()
        panel.set_input_text(f"第 {index} 件事")
        panel.send_message()
        assert _pump_until(lambda: panel.state_text().startswith("完成")), panel.state_text()
        _pump_until(lambda: not service.has_running_workers())
        panel.close()
        _pump_until(lambda: not _valid_window(panel), 10.0)
        service.shutdown()
        _pump_deferred()

    one_round(0)                     # 预热：建出共享写盘线程并完成一次完整开关
    gc.collect()
    baseline = threading.active_count()
    for index in range(1, 4):
        one_round(index)
        gc.collect()
        assert threading.active_count() <= baseline, (
            f"线程没涨：{threading.active_count()} > {baseline}（第 {index} 轮）")
        _pump_deferred()
    gc.collect()
    assert all(ref() is None for ref in refs), "面板对象没有被回收（内存不回落）"


def test_closing_never_waits_for_the_worker_on_the_gui_thread(tmp_path):
    """GUI 不同步等盘/等线程：关窗调用本身必须立刻返回（远小于 worker 的等待预算）。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        started = time.perf_counter()
        _put_away(panel)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.5, f"关窗在 GUI 线程上等了 {elapsed * 1000:.0f}ms"
        assert panel.isHidden()
        assert service.has_running_workers() is True
    finally:
        _close_real(panel, service)


def test_a_hidden_panel_keeps_accepting_supplements_and_counts_them_once(tmp_path):
    """隐藏期间插话仍然生效且只结算一次（隐藏不等于停掉这一轮）。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    session_id = panel.session.session_id
    try:
        panel.show()
        panel.set_input_text("第一件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        app.processEvents()

        panel.set_input_text("隐藏时补一句")
        panel.send_message(steer=True)   # 忙时插话（W9-UX §4：显式入口）
        app.processEvents()
        assert panel.steering_pending() == 1, "隐藏之后插话必须仍然进队列"

        provider.answer_release.set()
        assert _wait_until(
            lambda: _session_contents(cfg, session_id).count("隐藏时补一句") == 1), (
            _session_contents(cfg, session_id))
        _pump_until(lambda: not service.has_running_workers(), 15.0)
        contents = _session_contents(cfg, session_id)
        assert contents.count("隐藏时补一句") == 1, contents
    finally:
        _close_real(panel, service)


# ---------------------------------------------------------------- Astra 收口反例


def test_entry_never_reopens_a_release_committed_detached_panel(tmp_path):
    """deleteLater 已提交、DeferredDelete 未消费时，entry 必须新建而不是复活旧窗口。"""
    provider = _Scripted(answer="答完")
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    instance = _Instance(cfg)
    instance.assistant_panel = panel
    old_service = service
    try:
        panel.show()
        lifecycle_mod._release_now(panel, service)
        assert old_service._detached is True

        asst_entry.open_panel(instance)
        app.processEvents()

        assert instance.assistant_panel is not panel
        assert instance.assistant_panel.isVisible()
        assert instance.assistant_panel.service is not old_service
    finally:
        _close_real(panel, service)
        replacement = instance.assistant_panel
        if replacement is not None and replacement is not panel:
            _close_real(replacement, replacement.service)


def test_hidden_auto_release_clears_entry_slot_and_collects_panel(tmp_path):
    """隐藏终态自动销毁也要清 entry 槽位，弱引用不能被槽位永久钉住。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    instance = _Instance(cfg)
    instance.assistant_panel = panel
    panel.finished.connect(lambda _result=0, w=panel: asst_entry._forget(instance, w))
    ref = weakref.ref(panel)
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        provider.answer_release.set()
        assert _pump_until(lambda: not _valid_window(panel), 15.0)
        _pump_deferred()

        assert instance.assistant_panel is None, "自动销毁没有发 finished，槽位还指着死对象"
        panel = None
        gc.collect()
        assert ref() is None, "entry 槽位不应让已销毁面板的 Python 对象常驻"
    finally:
        if panel is not None:
            _close_real(panel, service)
        else:
            service.shutdown()


def test_close_after_terminal_while_worker_is_still_running_also_releases(tmp_path, monkeypatch):
    """可见时已处理终态，随后仅剩真实 QThread 收尾才关窗：hide 后也要接上释放。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    releases = []
    real_release = lifecycle_mod._release_now
    monkeypatch.setattr(
        lifecycle_mod, "_release_now",
        lambda window, svc: (releases.append(window), real_release(window, svc)))
    tail = _TailThread()
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text().startswith("完成"))
        _pump_deferred()  # 可见时的单次检查已经返回

        service._workers.add(tail)
        service._worker = tail
        tail.start()
        assert tail.isRunning()
        _put_away(panel)
        app.processEvents()
        assert panel.isHidden()

        assert _pump_until(lambda: not _valid_window(panel), 15.0), (
            "仅剩 worker 收尾的 hide 路径漏排了释放")
        assert releases == [panel]
    finally:
        if tail.isRunning():
            tail.wait(2000)
        service._workers.discard(tail)
        _close_real(panel, service)


def test_deferred_release_waits_for_session_write_barrier(tmp_path, monkeypatch):
    """慢写期间不得删唯一内存副本；写屏障放行后才允许自动释放。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    pending = {"value": True}
    monkeypatch.setattr(panel.store, "has_pending_writes",
                        lambda: pending["value"], raising=False)
    monkeypatch.setattr(panel.store, "flush", lambda timeout=0.0: True)
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        provider.answer_release.set()
        assert _pump_until(lambda: panel.state_text().startswith("完成"))
        _pump_deferred()

        assert _valid_window(panel), "写盘仍在 pending 就销毁了窗口"
        assert not panel._release_scheduled
        pending["value"] = False
        assert _pump_until(lambda: not _valid_window(panel), 15.0)
    finally:
        pending["value"] = False
        _close_real(panel, service)


def test_write_failure_keeps_hidden_panel_and_delivery_unconfirmed(tmp_path, monkeypatch):
    """明确写失败：不得确认交付，也不得自动删除还拿着唯一回复的窗口。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    session_id = panel.session.session_id
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        turn_id = panel._steering_turn_id
        monkeypatch.setattr(panel.store, "save", lambda _session: False)
        monkeypatch.setattr(panel.store, "flush", lambda timeout=0.0: False)
        _put_away(panel)
        provider.answer_release.set()
        assert _pump_until(lambda: "失败" in panel.state_text() or "未确认" in panel.state_text())
        _pump_deferred()

        assert _valid_window(panel), "写失败后自动释放把唯一内存副本丢了"
        assert not panel._release_scheduled
        folded = journal_mod.load_turn(cfg, session_id, turn_id)
        assert folded is not None and folded.delivery_committed is False
        assert "保存" in panel.state_text() or "未确认" in panel.state_text()
    finally:
        _close_real(panel, service)


def test_hidden_auto_release_stashes_settings_draft(tmp_path, monkeypatch):
    """busy 隐藏后的自动释放与 idle close 一样，必须先交接未保存草稿。"""
    provider = _Scripted(answer="答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    stashed = []
    monkeypatch.setattr(panel, "_stash_settings_draft", lambda: stashed.append(1))
    try:
        panel.show()
        panel.set_input_text("做件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        provider.answer_release.set()
        assert _pump_until(lambda: not _valid_window(panel), 15.0)
        assert stashed == [1]
    finally:
        _close_real(panel, service)


def test_deferred_release_resumes_after_new_work_inside_the_grace_window(tmp_path, monkeypatch):
    """忙→闲宽限期内又变忙：隐藏释放意图不许丢，忙完只释放一次。"""
    provider = _Scripted(answer="第一轮答完")
    provider.answer_gate = True
    panel, service, cfg, _ws = _panel_with_workspace(tmp_path, provider)
    releases: list = []
    real_release = lifecycle_mod._release_now

    def counting_release(window, svc):
        releases.append(window)
        return real_release(window, svc)

    monkeypatch.setattr(lifecycle_mod, "_release_now", counting_release)
    try:
        panel.show()
        panel.set_input_text("第一件事")
        panel.send_message()
        assert _pump_until(provider.answer_started.is_set)
        _put_away(panel)
        app.processEvents()
        provider.answer_release.set()
        assert _pump_until(lambda: panel._deferred_release), "终态后没有排上延迟释放"
        assert panel._hidden_while_busy is False
        assert _valid_window(panel)

        # 宽限期内又来新工作（第二轮真实回合），并持续忙过 250ms 复核点。
        provider.answer_release.clear()
        panel.set_input_text("第二件事")
        panel.send_message()
        assert _pump_until(lambda: panel._busy and provider.answer_count >= 2), (
            "第二轮没有真正忙起来")
        QTimer.singleShot(400, provider.answer_release.set)
        assert _pump_until(lambda: not panel._busy, 20.0)

        assert _pump_until(lambda: not _valid_window(panel), 15.0), (
            "宽限期内再忙一次之后，隐藏释放意图丢了，窗口永不释放")
        assert releases == [panel], f"恢复空闲后只许释放一次：{len(releases)}"
    finally:
        provider.answer_release.set()
        _close_real(panel, service)
