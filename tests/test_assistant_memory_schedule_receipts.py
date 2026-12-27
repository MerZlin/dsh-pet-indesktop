# -*- coding: utf-8 -*-
"""定时任务写进来的那条记忆：**看得见就自己出现**，来源还说人话（E3）。

三条判据：

1. 写入本身早就是真的（`pet/scheduler/harness_memory_action.py` 走 `memory.mutate add`，
   `scope=workspace`），缺的是这一页**什么时候再读一次**：调度器的
   `receipt_status_changed` 已经存在，这里不新增第二个事件源、也不新增轮询器，只把它
   接到记忆控件上——页面**看得见**才重读（`read()`），看不见什么都不做（切回来时
   `settings_host` 本来就会读一次）；
2. 不切页、不重开，也能看到新写的那条 workspace 事实；
3. 来源词说人话：定时写入是「定时任务写入的」，行文案与悬停都不许把
   `schedule-user-confirmed` / `sessionId=` / `turnId=` 这些机器原文漏上屏。

判据 1/2 走的是**真调度器**，不是信号桩：一条到点的 `harness_memory` 任务进
`SchedulerService.replan_now()` → 派发 → `HarnessMemoryAction` 经租约发
`scheduleHost.publishReceipt` + `memory.mutate` → 结局回到 GUI 线程
（`_finish_occurrence` → `_record_end` → `publish_receipts`）→
`receipt_status_changed` → `MemoryWidget.bind_schedule_receipts` 接上的那一页 →
可见页在工作线程重读。被替换的只有跨进程 RPC 那一层（假引擎）与记忆权威那一层
（`tests/test_assistant_memory_page_mutation._FakeMemoryStore`）；调度器与它的临时
`SchedulerStore` 都是真的，不连 provider、不连网络。

计数口径：**一轮重读 = 两段 `memory.query`**（`user` + `workspace`，见
`MemoryPage._read_facts`）。所以"只读一次"钉在**重读轮次**上（`== 1`），另一边把一轮
的确定成本也钉住（`== QUERIES_PER_READ`）——任何第二趟重读都会变成 4 次 query。
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QTimer  # noqa: E402

from pet.catalog import DEFAULT_CHARACTER  # noqa: E402
from pet.scheduler import model  # noqa: E402
from pet.scheduler.harness_memory_action import digest  # noqa: E402
from tests.scheduler_harness import Harness  # noqa: E402
from tests.test_assistant_memory_page_mutation import (  # noqa: E402
    _FakeMemoryStore,
    _entry,
)

_APP: list = []

#: 定时记忆的宿主身份（与 `host_operations._propose` 落在 task 上的那几组键同名同义）。
PROFILE_ID = "profile:local"
WORKSPACE_ID = "ws:one"
#: 一轮重读的确定成本：`MemoryPage._read_facts` 读 `user` 与 `workspace` 两段各一次。
QUERIES_PER_READ = 2


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP.append(app)
    return _APP[0]


def _scheduled_entry(entry_id="mem:sched-1", text="这个仓库的发版日是每周三"):
    """定时任务按用户确认过的那条事实写进来的形状（与 Rust 草稿逐键一致）。"""
    return _entry(
        entry_id,
        scope="workspace",
        scopeId=WORKSPACE_ID,
        text=text,
        origin="extracted",
        sourceRefs=[{
            "engine": "schedule-user-confirmed",
            "sessionId": "session:9",
            "turnId": "turn:4",
            "eventId": "op:2",
            "sourceDigest": "d" * 64,
        }],
    )


class _ScheduledMemoryEngine:
    """假引擎：只做跨进程 RPC 那一层的两件事（回执应答 / 落一条 workspace 事实）。

    调度器这一侧全是真代码（`HarnessMemoryAction.dispatch` → `scheduleHost.publishReceipt`
    → `memory.mutate` → `ActionReport`）。替身按 `pet-store` 的语义把那帧草稿落成条目：
    `draft` 决定 `scope` / `scopeId` / `kind` / `text` / `origin` / `observedAt` / `sourceRefs`，
    落进去的正是**这一页正在读的**那份库——所以"回执 → 重读"看到的是真写入，不是预置答案。
    """

    def __init__(self, store):
        self.store = store
        self.calls: list[str] = []

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append(str(method))
        if method == "scheduleHost.publishReceipt":
            return {"kind": "scheduleReceipt", "outcome": "accepted"}
        if method != "memory.mutate":
            raise AssertionError(f"定时记忆不该发 {method}（{payload.keys()}）")
        draft = dict(payload["draft"])
        entry = {
            "id": _mutated_entry_id(draft["text"]),
            "scope": draft["scope"],
            "scopeId": draft["scopeId"],
            "kind": draft["kind"],
            "text": draft["text"],
            "status": "active",
            "review": "fresh",
            "revision": 1,
            "origin": draft["origin"],
            "observedAt": draft["observedAt"],
            "sourceRefs": [dict(row) for row in draft["sourceRefs"]],
            "userProfileId": PROFILE_ID,
        }
        self.store.entries[entry["id"]] = entry
        return {"kind": "memoryMutation", "outcome": "applied", "entry": entry}


def _mutated_entry_id(text: str) -> str:
    return "mem:sched-" + digest(text)[:8]


def _chain(tmp_path):
    """真调度器 + 真临时 `SchedulerStore` + 假引擎（记忆权威那一层是假服务端）。

    只装内存租约。回执投递（`receipt_lease`）是另一条通路：它在**投递结算**时还会再发
    一次 `receipt_status_changed`——那是"回执送到引擎了"，与"这条记忆写进去了"不是
    同一个事实。本文件数的是后者，所以不装投递器；装了它一个 occurrence 会读两趟
    （实测），那是另一条判据，不能混进"一次回执读一趟"。
    """
    store = _FakeMemoryStore()
    engine = _ScheduledMemoryEngine(store)

    @contextmanager
    def lease(_task):
        yield engine

    harness = Harness(tmp_path, memory_lease=lease, spawn="threads")
    return harness, store, engine


def _due_memory_task(harness, *, text, store_root):
    """一条到点的「记一句话」宿主任务（`build_task` 过 schema，宿主键按创建路径补上）。"""
    return harness.add_task(
        title="到点记一句",
        character=DEFAULT_CHARACTER,
        harness_memory=True,
        action={"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace",
                "kind": "fact", "text": text},
        host={
            "host_owner": {"character": DEFAULT_CHARACTER, "profile_id": PROFILE_ID,
                           "backend_id": "backend:local", "product_id": "product:pet",
                           "store_id": str(store_root), "workspace_id": WORKSPACE_ID},
            "host_source": {"session_id": "session:9", "branch_id": "branch:1",
                            "turn_id": "turn:4", "operation_id": "op:2",
                            "text_digest": digest(text)},
            "host_receipt_token": "token:" + digest(text)[:8],
            "memory_binding_event": {"sourceEventId": "created:" + digest(text)[:8]},
        },
    )


def _widget(store, **kwargs):
    _qapp()
    from pet.assistant import memory_page

    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store), **kwargs)
    widget.widget.show()
    _qapp().processEvents()
    assert widget.wait_for_idle(5.0), widget.pending_text()
    return widget


def _query_count(store) -> int:
    return sum(1 for method, _params in store.calls if method == "memory.query")


def _count_reads(widget) -> list:
    """钉住**重读轮次**：`on_schedule_receipt` 落地一次就是一次 `page.read()`。"""
    reads: list = []
    original = widget.page.read

    def read():
        reads.append(1)
        return original()

    widget.page.read = read
    return reads


def _pump_until(condition, timeout_s: float = 10.0) -> bool:
    """泵 GUI 事件直到条件成立（跨线程那一段靠它推进，不用固定 sleep）。"""
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        _qapp().processEvents()
        if condition():
            return True
        time.sleep(0.01)
    _qapp().processEvents()
    return bool(condition())


def _settled(harness, task) -> bool:
    return bool(harness.service.runtime_of(task["task_id"]).get("last_end"))


def _fire(harness, task) -> None:
    """把那条任务推到点并等它真的收尾（结局落进 runtime 才算数）。"""
    harness.clock.advance(60)
    harness.service.replan_now()
    assert _pump_until(lambda: _settled(harness, task)), (
        "到点的那条记忆任务没有收尾", harness.service.snapshot())


def test_a_real_scheduled_write_reaches_the_visible_page_and_is_read_once(tmp_path):
    """真链：到点 → 写进库 → 一次回执 → 可见页重读**一趟**（同一个调度器接两遍也一样）。"""
    harness, store, engine = _chain(tmp_path)
    try:
        task = _due_memory_task(harness, text="这个仓库的发版日是每周三", store_root=tmp_path)
        harness.service.start()
        widget = _widget(store)
        try:
            reads = _count_reads(widget)
            # 重复绑定同一个**真实**调度器：幂等，不许变成"一次信号读两趟库"。
            widget.bind_schedule_receipts(harness.service)
            widget.bind_schedule_receipts(harness.service)
            assert widget._receipts_source is harness.service
            emitted: list = []
            harness.service.receipt_status_changed.connect(lambda: emitted.append(1))
            before = _query_count(store)
            assert before > 0, "这一页开页时就没读过库，用例前提不成立"

            _fire(harness, task)
            assert _pump_until(
                lambda: any("发版日" in text for text in widget.rows_list.texts())), \
                widget.rows_list.texts()

            assert len(emitted) == 1, f"一次回执发了 {len(emitted)} 次信号"
            assert len(reads) == 1, f"一次回执重读了 {len(reads)} 趟"
            assert _query_count(store) - before == QUERIES_PER_READ, (
                f"多读了一趟：{(store.calls[before:])}")
            assert engine.calls == ["scheduleHost.publishReceipt", "memory.mutate"], engine.calls
            last_end = harness.service.runtime_of(task["task_id"])["last_end"]
            assert (last_end["status"], last_end["code"]) == ("executed", "ok"), last_end
            # 写进来的那一行说的是人话：来源词上屏，机器原文不上屏。
            row = next(row for row in widget.rows_list.rows
                       if "发版日" in row.text_label.text())
            assert "定时任务写入的" in row.meta_label.text(), row.meta_label.text()
            assert "schedule-user-confirmed" not in row.meta_label.text()
        finally:
            widget.widget.deleteLater()
    finally:
        harness.stop()


def test_a_real_scheduled_write_is_not_read_while_the_page_is_hidden(tmp_path):
    """真链 + 看不见的页：写入照样发生、信号也到了这一页，但这一页一次都不读。"""
    harness, store, engine = _chain(tmp_path)
    try:
        task = _due_memory_task(harness, text="另一条定时写入的事实", store_root=tmp_path)
        harness.service.start()
        widget = _widget(store)
        try:
            reads = _count_reads(widget)
            # 回执真的到了这一页（回调被叫到）——"不读"才是这一页的选择，不是接线没接上。
            arrived: list = []
            original = widget.on_schedule_receipt

            def receipt():
                arrived.append(1)
                return original()

            widget.on_schedule_receipt = receipt
            widget.bind_schedule_receipts(harness.service)
            emitted: list = []
            harness.service.receipt_status_changed.connect(lambda: emitted.append(1))
            widget.widget.hide()
            _qapp().processEvents()
            assert not widget.widget.isVisible(), "这一页没藏起来，用例前提不成立"
            quiet = _query_count(store)

            _fire(harness, task)

            assert len(emitted) == 1, f"一次回执发了 {len(emitted)} 次信号"
            assert arrived == [1], "回执没到这一页的注入点，用例前提不成立"
            assert reads == [], f"看不见的那一页读库了：{reads}"
            assert _query_count(store) == quiet, "看不见的那一页不该为了回执读一次库"
            assert engine.calls == ["scheduleHost.publishReceipt", "memory.mutate"], engine.calls
            assert _mutated_entry_id("另一条定时写入的事实") in store.entries, "写入本身没发生"
        finally:
            widget.widget.deleteLater()
    finally:
        harness.stop()


def test_a_real_receipt_reads_the_authority_off_the_gui_thread(tmp_path):
    """真链下信号到达时 GUI 线程不许被占住：RPC 在工作线程上，心跳照旧跳。

    原来 `on_schedule_receipt` 直接 `reload()`：`memory.query` 是 RPC、来源核对还要读盘，
    全在信号发射者的调用栈里（那是 GUI 线程）——一次慢读就是一帧卡死。判据三条：
    ① 读卡在工作线程上时，`_finish_occurrence`/`_record_end` 那条 GUI 线程的路径已经走完
    （结局写进 runtime），说明它没有等这次读；② 事件循环照旧在跳（心跳 ≥ 1 拍）；
    ③ `memory.query` 的调用线程不是 GUI 线程；放行之后那一行自己出现在页面上。
    """
    harness, store, _engine = _chain(tmp_path)
    try:
        task = _due_memory_task(harness, text="这个仓库的发版日是每周三", store_root=tmp_path)
        harness.service.start()
        widget = _widget(store)
        gui = threading.get_ident()
        original = store.call
        idents: list = []
        entered = threading.Event()
        release = threading.Event()

        def call(method, params=None):
            if method == "memory.query":
                idents.append(threading.get_ident())
                entered.set()
                release.wait(10.0)
            return original(method, params)

        store.call = call
        ticks: list = []
        heartbeat = QTimer()
        heartbeat.setInterval(10)
        heartbeat.timeout.connect(lambda: ticks.append(1))
        heartbeat.start()
        try:
            widget.bind_schedule_receipts(harness.service)
            harness.clock.advance(60)
            harness.service.replan_now()
            assert _pump_until(entered.is_set), "工作线程没有开始读"
            # 读还卡在工作线程上：GUI 线程必须已经把这次回执的收尾走完了。
            assert _settled(harness, task), harness.service.snapshot()
            assert not release.is_set()
            # 事件同步已经成立（读就卡在 entered 上）：这一段窗口只证明事件循环还在跳。
            _pump_until(lambda: False, 0.25)
            assert ticks, "读在飞的时候事件循环没有被推进：GUI 线程被占住了"
            assert idents and all(worker != gui for worker in idents), idents
            release.set()
            assert _pump_until(
                lambda: any("发版日" in text for text in widget.rows_list.texts())), \
                widget.rows_list.texts()
        finally:
            release.set()
            heartbeat.stop()
            widget.widget.deleteLater()
    finally:
        harness.stop()


def test_the_page_finds_the_running_scheduler_and_reads_on_its_signal(tmp_path, monkeypatch):
    """生产接线：`config` 一起交给这一页，读路径上真的把本进程的调度器找出来接上。

    `settings_host` 打开设置时重建页面、调度器又可能是之后才打开的，所以"找源"这一步挂在
    `reload()` 上（幂等）；这里钉住的是它真的接上了**那一个**服务实例，而且那一个实例
    真的把一个到点的记忆写进来了。
    """
    from pet.services import scheduler as scheduler_mod

    harness, store, _engine = _chain(tmp_path)
    try:
        task = _due_memory_task(harness, text="这个仓库的发版日是每周三", store_root=tmp_path)
        harness.service.start()
        config = SimpleNamespace(dir=str(tmp_path))
        app = SimpleNamespace(config=config, scheduler_service=harness.service)
        monkeypatch.setattr(scheduler_mod, "_scheduler_app", lambda: app)

        widget = _widget(store, config=config)
        try:
            assert widget._receipts_source is harness.service, (
                "页面没有把本进程的调度器接上", widget._receipts_source)
            reads = _count_reads(widget)
            before = _query_count(store)
            _fire(harness, task)
            assert _pump_until(
                lambda: any("发版日" in text for text in widget.rows_list.texts())), \
                widget.rows_list.texts()
            assert len(reads) == 1, f"接上的那一次重读了 {len(reads)} 趟"
            assert _query_count(store) - before == QUERIES_PER_READ
        finally:
            widget.widget.deleteLater()
    finally:
        harness.stop()


def test_a_scheduled_fact_names_its_origin_in_chinese_and_hides_the_wire_words():
    """行文案说「定时任务写入的」，不说「自动提炼的 · schedule-user-confirmed …」。"""
    from pet.assistant.memory_list import meta_text
    from pet.assistant.memory_page import MemoryRow

    row = MemoryRow(
        id="mem:sched-1", text="这个仓库的发版日是每周三", scope="workspace",
        scope_id=WORKSPACE_ID, kind="fact", origin="extracted", status="active",
        review="fresh", revision=1,
        observed_at="2026-12-10T08:00:00.000Z",
        source_refs=(_scheduled_entry()["sourceRefs"][0],))
    meta = meta_text(row)
    assert "定时任务写入的" in meta, meta
    assert "自动提炼的" not in meta, meta
    for wire in ("schedule-user-confirmed", "sessionId", "turnId", "op:2"):
        assert wire not in meta, meta

    tip = row.source_text()
    for wire in ("schedule-user-confirmed", "sessionId=", "turnId="):
        assert wire not in tip, tip


def test_the_row_on_screen_carries_the_chinese_origin_and_no_engine_name():
    """屏上那一行本身：次行写中文来源，行与悬停都不漏引擎名。"""
    store = _FakeMemoryStore([_scheduled_entry()])
    widget = _widget(store)
    try:
        metas = [row_widget.meta_label.text() for row_widget in widget.rows_list.rows]
        assert metas, "工作区那条没有被画出来"
        joined = "\n".join(metas) + "\n" + "\n".join(
            row_widget.toolTip() for row_widget in widget.rows_list.rows)
        assert "定时任务写入的" in joined, joined
        assert "schedule-user-confirmed" not in joined, joined
    finally:
        widget.widget.deleteLater()
