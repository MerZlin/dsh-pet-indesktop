# -*- coding: utf-8 -*-
"""D3 接线：任务中心（`pet/assistant/jobs.py`）真正接到用户入口。

内核上一批已经交付（注册表 / 属主隔离 / 终态不可变 / 侧车持久化），但它对界面**零引用**
——用户看不到"这一轮在跑什么"，也没有一个能停的入口。本文件盯的是**接线**：

1. **真登记**：助手回合在 `JobRegistry` 里注册、推进、结算；注册发生在**真正派发之前**，
   终态只结算一次；
2. **看得见**：「任务记录」页的活动任务区块给出状态、开始时间、进度、停止入口；
   没有活动任务时整块**完全隐藏**（不是空占位）；
3. **停得住**：区块里的停止走**既有** `stop_message`（不绕过执行器、不开第二套取消）；
4. **关窗可回看**：关窗继续跑的回合重开之后读得回来；载入的孤儿 running 显示成
   「已中断 / 已取消」，绝不永远转圈；
5. **属主隔离**：只显示、只允许取消当前会话当前属主的任务；
6. **不重复通知**：B4 的后台交付通知仍然是这一轮唯一的一条（jobs 侧不许补第二条）；
7. **不加线程、不加轮询**：活动区是事件驱动的（`on_change` + 面板自有信号），没有
   常驻 QTimer，也没有第二个 worker。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import jobs as job_mod  # noqa: E402
from pet.assistant import jobs_ui  # noqa: E402
from pet.assistant import notify as notify_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import task_log as task_log_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _pump_deferred,
    _pump_until,
    _seed_sessions,
)

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 夹具
class _HookService(_FakeService):
    """`send()` 时钩一次（"派发这一刻，注册表里已经有没有这一条"只能在这里读）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.on_send = None

    def send(self, messages, config, request_id=None):
        if callable(self.on_send):
            self.on_send()
        return super().send(messages, config, request_id)


def _panel(tmp_path, **kwargs):
    cfg = Config(base=tmp_path)
    service = _HookService()
    panel = asst_panel.AssistantPanel(cfg, service=service, **kwargs)
    return panel, service, cfg


def _start_turn(panel, service, text="把这 20 个文件里的日期都改一下"):
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    # 真实 provider 在生成线程的 finally 里写下生成终态；假 service 不会。
    # 交付判定（`journal.derive_delivery`）要读这一笔，没有它的一轮不能算做成。
    if panel._journal is not None:
        panel._journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
    app.processEvents()
    return rid


def _rows(strip) -> list[str]:
    return [row["text"] for row in strip.rows()]


def _settle_barrier(panel, budget: float = 20.0) -> None:
    """等交付屏障结算：任务终态在**写盘确认之后**才落地（`_busy` 比它早一步）。"""
    assert _pump_until(lambda: not panel._delivery_barriers, budget), (
        f"写盘屏障没有走完：{panel.state_text()}")


# ---------------------------------------------------------------- 1. 真登记
def test_the_turn_is_registered_before_it_is_really_dispatched(tmp_path):
    """注册必须早于 `service.send()`：晚一步就等于"跑到一半才有记录"。"""
    panel, service, cfg = _panel(tmp_path)
    seen = {}

    def _look() -> None:
        registry = panel.job_registry()
        session_id = panel.current_session_id()
        seen["session"] = session_id
        seen["jobs"] = registry.jobs(session_id) if registry is not None else ()

    service.on_send = _look
    try:
        rid = _start_turn(panel, service)
        assert seen["jobs"], "派发那一刻注册表里必须已经有这一条"
        job = seen["jobs"][0]
        assert job.status == job_mod.STATUS_RUNNING
        assert job.session_id == seen["session"]
        assert "日期" in job.title, f"任务的标题就是用户那句话：{job.title!r}"
        assert job.turn_id, "属主/回合要登记（取消与隔离都按它认）"
        assert job.started_at is not None
        assert panel.current_turn_job() is not None
        assert panel.current_turn_job().job_id == job.job_id
        service.finished.emit(rid, "改完了")
        _pump_until(lambda: not panel._busy)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_activity_updates_the_note_and_the_finish_settles_exactly_once(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _start_turn(panel, service)
        job = panel.current_turn_job()
        service.activity.emit(rid, "status", "📁 正在查看目录：下载")
        app.processEvents()
        live = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert live.note, "步骤播报要落到任务的进度说明上（否则用户只看到一条开始时间）"
        assert "正在查看目录" in live.note

        service.finished.emit(rid, "改完了")
        assert _pump_until(lambda: not panel._busy)
        _settle_barrier(panel)
        done = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert done.status == job_mod.STATUS_DONE
        assert done.ended_at is not None and done.ended_at >= done.started_at
        ended_at = done.ended_at
        # 终态只结算一次：迟到的第二次结算不许改写任何东西
        assert panel.job_registry().finish(job.session_id, job.job_id, ok=False) is False
        again = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert (again.status, again.ended_at) == (job_mod.STATUS_DONE, ended_at)
        assert panel.current_turn_job() is None, "回合结束就不能再顶着一条在跑的任务"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failed_turn_settles_as_failed_with_the_reason(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _start_turn(panel, service)
        job = panel.current_turn_job()
        service.error.emit(rid, "provider 返回 429：额度不足")
        assert _pump_until(lambda: not panel._busy)
        failed = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert failed.status == job_mod.STATUS_FAILED
        assert "429" in failed.error
        assert jobs_ui.status_text(failed) == "失败"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_stopping_the_turn_shows_stopping_then_settles_as_cancelled(tmp_path):
    """按停止**不是**终态：先在活动区显示「正在停止」，终态由 `stopped` 信号结算。

    旧实现按下那一刻就把任务写成不可变的 `cancelled`：等真正完成的 `finished` 到达时，
    注册表已经不允许改写，于是"任务已取消 + 桌宠庆祝"同时挂在屏上。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _start_turn(panel, service)
        job = panel.current_turn_job()
        panel.stop_message()
        app.processEvents()
        stopping = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert stopping.status == job_mod.STATUS_RUNNING, (
            f"按下停止还没到终态：不许提前写死（{stopping.status}）")
        assert "正在停止" in stopping.note, stopping.note
        service.stopped.emit(rid)
        assert _pump_until(lambda: not panel._busy)
        still = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert still.status == job_mod.STATUS_CANCELLED, (
            "真的停下之后必须当场结算成已取消")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_dispatch_that_explodes_leaves_no_running_job_behind(tmp_path):
    """`service.send()` 抛异常（没有 worker 接手）：任务必须当场结算，不许永远转圈。"""
    panel, service, cfg = _panel(tmp_path)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("worker 起不来")

    service.send = _boom
    try:
        panel.set_input_text("跑一下")
        panel.send_message()
        _pump_until(lambda: not panel._busy)
        registry = panel.job_registry()
        session_id = panel.current_session_id()
        listed = registry.jobs(session_id)
        assert listed, "派发失败也要留下记录（否则用户不知道这一轮没起来）"
        assert all(job.status in job_mod.TERMINAL_STATUSES for job in listed), (
            f"派发失败之后不许留下运行中的记录：{[(j.status, j.error) for j in listed]}")
        assert panel.current_turn_job() is None
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 2. 看得见
def _open_task_log(panel):
    panel.open_task_log()
    app.processEvents()
    drawer = panel.task_log_drawer
    assert drawer is not None
    return drawer, drawer.job_strip


def test_the_task_log_page_shows_the_running_turn_and_hides_when_idle(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        # 空态：整块隐藏（不是"暂无任务"的空占位）
        drawer, strip = _open_task_log(panel)
        assert strip.isHidden() and strip.is_empty()
        assert not drawer.jobs_visible()

        rid = _start_turn(panel, service)
        service.activity.emit(rid, "status", "📁 正在查看目录：下载")
        app.processEvents()
        _open_task_log(panel)
        assert drawer.jobs_visible(), "在跑的时候活动任务必须看得见"
        rows = strip.rows()
        assert len(rows) == 1
        row = rows[0]
        assert row["status"] == "进行中"
        assert row["started"], "开始时间要看得见"
        assert "正在查看目录" in row["text"]
        assert row["can_stop"] is True

        service.finished.emit(rid, "改完了")
        assert _pump_until(lambda: not panel._busy)
        _settle_barrier(panel)
        _open_task_log(panel)
        assert strip.isHidden() and strip.is_empty(), "终态之后活动区清空并收起"
        assert not drawer.jobs_visible()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_active_block_disappears_and_the_history_refreshes_on_the_terminal_event(tmp_path):
    """终态那一刻：活动区消失 + 既有历史**刷新一次**（同一条既有刷新路径）。"""
    panel, service, cfg = _panel(tmp_path)
    calls = []
    original = task_log_mod.load_day

    def _counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    try:
        panel.show()
        rid = _start_turn(panel, service)
        _open_task_log(panel)
        assert panel.task_log_drawer.jobs_visible()
        calls.clear()

        task_log_mod.load_day = _counting
        service.finished.emit(rid, "改完了")
        _settle_barrier(panel)
        assert _pump_until(lambda: not panel.task_log_drawer.jobs_visible())
        assert _pump_until(lambda: bool(calls)), (
            "终态之后要按既有历史刷新一次（否则记录页停在旧内容）")
    finally:
        task_log_mod.load_day = original
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 3. 停得住
def test_the_stop_button_goes_through_the_one_existing_stop_entry(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        rid = _start_turn(panel, service)
        job = panel.current_turn_job()
        _drawer, strip = _open_task_log(panel)
        assert strip.stop(0) is True
        app.processEvents()
        assert service.stopped_calls == 1, "停止按钮要走既有 stop_message（service.stop 恰好一次）"
        stopping = panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)
        assert stopping.status == job_mod.STATUS_RUNNING and "正在停止" in stopping.note, (
            f"按下停止先显示「正在停止」：{stopping.status} {stopping.note!r}")
        service.stopped.emit(rid)
        assert _pump_until(lambda: not panel._busy)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_stop_button_asks_for_a_second_click_like_the_other_stop_controls(tmp_path):
    """三处「停止」同一份确认节奏：第一下只进确认态，3 秒内第二下才真的停。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        rid = _start_turn(panel, service)
        _drawer, strip = _open_task_log(panel)
        row = strip._rows[0]
        button = row.stop_button
        assert button.text() == jobs_ui.STOP_TEXT
        assert "3 秒" in button.toolTip()
        button.click()
        app.processEvents()
        assert service.stopped_calls == 0, "第一下只是进入确认态"
        assert button.text() == f"确认{jobs_ui.STOP_TEXT}"
        button.click()
        app.processEvents()
        assert service.stopped_calls == 1, "第二下才走既有 stop_message"
        service.stopped.emit(rid)
        assert _pump_until(lambda: not panel._busy)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_progress_refresh_keeps_the_armed_stop_confirm(tmp_path):
    """进度说明每变一次就重推一份快照；这次刷新不许把已按下的「确认停止」清回原样。

    真实轮次里活动每一步都可能改进度行——旧实现每次 `apply` 都藏行重挂，3 秒确认态被
    自己的刷新清掉，第二下永远落空。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        rid = _start_turn(panel, service)
        _drawer, strip = _open_task_log(panel)
        row = strip._rows[0]
        button = row.stop_button
        button.click()
        app.processEvents()
        assert button.text() == f"确认{jobs_ui.STOP_TEXT}"

        service.activity.emit(rid, "status", "📁 正在查看目录：下载")
        app.processEvents()
        assert row.job_id() == panel.current_turn_job().job_id
        assert button.text() == f"确认{jobs_ui.STOP_TEXT}", "进度刷新不该清掉确认态"

        button.click()
        app.processEvents()
        assert service.stopped_calls == 1, "刷新之后第二下仍要真的停"
        service.stopped.emit(rid)
        assert _pump_until(lambda: not panel._busy)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_armed_stop_confirm_does_not_follow_the_row_to_another_job():
    """行被另一条任务复用时确认态必须清掉——否则「确认停止」停的是别人。"""
    from types import SimpleNamespace

    stopped: list[str] = []
    strip = jobs_ui.JobsStrip(stop=lambda job_id: stopped.append(job_id) or True)
    try:
        def job(job_id, note=""):
            return SimpleNamespace(job_id=job_id, title=f"任务 {job_id}",
                                   status=job_mod.STATUS_RUNNING, started_at=0.0, note=note)

        strip.apply((job("a"),))
        button = strip._rows[0].stop_button
        button.click()
        assert button.text() == f"确认{jobs_ui.STOP_TEXT}"

        strip.apply((job("b"),))
        assert strip._rows[0].job_id() == "b"
        assert button.text() == jobs_ui.STOP_TEXT, "换了任务，确认态不许跟着走"
        button.click()
        assert stopped == [], "B 的第一下只进确认态"
        button.click()
        assert stopped == ["b"]
    finally:
        strip.deleteLater()
        _pump_deferred()


def test_a_job_of_another_session_or_owner_is_neither_shown_nor_stoppable(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        rid = _start_turn(panel, service)
        registry = panel.job_registry()
        mine = panel.current_turn_job()

        foreign_session = registry.register("someone-else", "turn-x", "turn", title="别人的会话")
        foreign_owner = registry.register(
            mine.session_id, "another-turn", "turn", title="同一会话的另一个回合")
        assert foreign_session is not None and foreign_owner is not None

        _drawer, strip = _open_task_log(panel)
        shown = [row["job_id"] for row in strip.rows()]
        assert shown == [mine.job_id], f"只显示当前会话当前属主：{shown}"

        # 直接点名别人的 job 也不许停
        assert strip.stop_job(foreign_owner.job_id) is False
        assert strip.stop_job(foreign_session.job_id) is False
        assert service.stopped_calls == 0
        assert registry.get("someone-else", foreign_session.job_id).status == (
            job_mod.STATUS_RUNNING), "别人的任务一条都不许被这里改动"

        service.finished.emit(rid, "改完了")
        _pump_until(lambda: not panel._busy)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 4. 关窗可回看
def test_a_hidden_turn_keeps_running_and_the_record_survives_a_reopen(tmp_path):
    """收起来（忙时 Esc / reject）之后：这一轮继续跑，记录不许被结算掉；
    真跑完之后，**新面板 = 新注册表**也能按磁盘读回那一条（终态落盘）。

    2026-11-18 W66-B1：可见面板上点**关闭**现在会先在页内问一句（「停并关闭」= 停 + 关，
    「不关」= 什么都不动），"隐藏但回合继续跑"这条手势改由 `reject()` 承载。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        rid = _start_turn(panel, service)
        session_id = panel.current_session_id()
        job = panel.current_turn_job()
        panel.reject()                     # 收起（忙时关闭会先问一句），这一轮继续跑
        app.processEvents()
        assert panel.isHidden()
        assert panel.active_jobs(), "关窗不许把还在跑的回合结算成终态"

        service.finished.emit(rid, "改完了")
        assert _pump_until(lambda: not panel._busy)
        _settle_barrier(panel)

        # 重开：新面板 + 新注册表，按磁盘读回（内核只在终态落盘，所以这里必须是终态）
        reopened, _service2, _cfg = _panel(tmp_path)
        try:
            listed = reopened.job_registry().jobs(session_id)
            assert [item.job_id for item in listed] == [job.job_id], (
                "新注册表（重开面板）要读得回磁盘上那条记录")
            assert listed[0].status == job_mod.STATUS_DONE
            assert reopened.job_registry().jobs(session_id, owner=job.owner), "属主也读得回来"
        finally:
            reopened.deleteLater()
            _pump_deferred()
    finally:
        # 忙时关窗 + 终态之后面板会被**延迟释放**（K6B2 的既有行为）：那种情况下
        # C++ 对象已经没了，这里只收掉还在的那一份。
        try:
            panel.deleteLater()
        except RuntimeError:
            pass
        _pump_deferred()


def test_an_orphaned_running_record_reads_back_as_interrupted_not_spinning(tmp_path):
    """进程崩了留下的 `running`：载入即结算成「已中断」，界面一个转圈都不许有。"""
    cfg = Config(base=tmp_path)
    root = job_mod.jobs_root(cfg)
    assert root is not None
    root.mkdir(parents=True, exist_ok=True)
    session_id = "crashed-session"
    (root / f"{session_id}.json").write_text(json.dumps({
        "version": job_mod.VERSION,
        "session": session_id,
        "jobs": [{
            "id": "j-orphan", "owner": "turn-1", "turn_id": "turn-1", "kind": "turn",
            "title": "崩掉之前那一轮", "status": job_mod.STATUS_RUNNING,
            "progress": None, "note": "正在读文件",
            "created": 1.0, "started": 1.0, "ended": None,
            "summary": "", "error": "", "cancel_reason": "",
        }],
    }, ensure_ascii=False), encoding="utf-8")

    result = job_mod.registry_for(cfg)
    assert result is not None
    loaded = result.jobs(session_id)
    assert len(loaded) == 1
    orphan = loaded[0]
    assert orphan.status == job_mod.STATUS_CANCELLED, "孤儿 running 载入即结算（绝不停在运行中）"
    assert orphan.is_terminal is True
    assert orphan.error == job_mod.INTERRUPTED
    assert jobs_ui.status_text(orphan) == "已中断", "用户看到的字必须是『已中断』"
    assert "中断" in jobs_ui.outcome_text(orphan)

    # 面板侧：这样的记录不进活动区（活动区只看 queued/running），因此不会转圈
    panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
    try:
        panel.refresh_sessions()
        _drawer, strip = _open_task_log(panel)
        assert strip.is_empty() and strip.isHidden(), "已中断的记录不许出现在活动区"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 5. 通知不重复
def test_the_completion_is_announced_exactly_once_across_both_paths(tmp_path):
    """B4 已经是这一轮唯一的通知；jobs 侧不许再补一条（用户会被打扰两次）。"""
    calls = []
    panel, service, cfg = _panel(tmp_path, notifier=lambda title, message, **kw: calls.append(
        (title, message)))
    try:
        panel.show()
        panel.hide()
        rid = _start_turn(panel, service)
        service.finished.emit(rid, "改完了")
        assert _pump_until(lambda: len(calls) == 1, 20.0), calls
        _pump_until(lambda: not panel._busy)
        _pump_deferred()
        assert len(calls) == 1, f"完成通知只许一条，实际 {calls}"
        assert calls[0][0] == notify_mod.TITLE
    finally:
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 6. 静态钉子
def test_the_jobs_view_adds_no_thread_no_timer_and_no_preference_key():
    import ast

    path = Path(__file__).resolve().parents[1] / "pet" / "assistant" / "jobs_ui.py"
    text = path.read_text(encoding="utf-8")
    assert "QTimer" not in text, "活动区是事件驱动的，不许有常驻轮询"
    assert "threading.Thread" not in text, "任务中心不许自带 worker"
    assert "config.set(" not in text, "不许新增偏好键"
    tree = ast.parse(text)
    assert tree is not None

    # 面板这一侧也不许新增轮询：活动区靠注册表的 `on_change` 推快照，
    # 这里只钉"接线真的存在"（名字写错就等于没接）。
    panel_src = (Path(__file__).resolve().parents[1] / "pet" / "assistant" / "panel.py"
                 ).read_text(encoding="utf-8")
    assert "_register_turn_job" in panel_src and "_refresh_jobs_ui" in panel_src
    assert "jobs_ui_mod" in panel_src


def test_the_strip_uses_only_pinned_visual_tokens():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    qss = (root / "pet" / "assistant" / "assistant_styles.qss").read_text(encoding="utf-8")
    module = (root / "pet" / "assistant" / "jobs_ui.py").read_text(encoding="utf-8")
    for name in jobs_ui.QSS_OBJECTS:
        assert f"#{name}" in qss, f"QSS 里缺 `#{name}`"
    import re

    assert not re.search(r"#[0-9A-Fa-f]{6}\b", module), "Python 侧不许新造色值"


# ---------------------------------------------------------------- 7. 终态等交付屏障
def test_an_automatic_followup_does_not_take_over_the_previous_turn_job(tmp_path):
    """迟到补充自动开后续回合：上一轮由**它自己的**裁决收口，新回合的 job 照旧在跑。

    终态不再在 `_on_finished` 里当场落地（要等写盘确认），所以"上一轮的句柄还挂着"
    成了正常中间态：`_register_turn_job` 的孤儿清理若照旧无条件取消，就会把还在等
    屏障的那一轮判成"已取消"（终态不可变，再也改不回完成）。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _start_turn(panel, service)
        first = panel.current_turn_job()
        assert first is not None
        # 忙时按发送键 = 补充；最终回答之后才到 → 自动开一个后续回合
        panel.set_input_text("迟到的补充")
        panel.send_message()
        app.processEvents()
        service.finished.emit(rid, "好了")
        assert _pump_until(lambda: len(service.sent) == 2), "迟到补充要开一个后续回合"

        follow = panel.current_turn_job()
        assert follow is not None and follow.job_id != first.job_id, (
            f"后续回合要有自己的 job：{follow}")
        _settle_barrier(panel)

        settled = panel.job_registry().get(
            first.session_id, first.job_id, owner=first.owner)
        assert settled.status == job_mod.STATUS_DONE, (
            f"上一轮做完了：不许被后续回合的登记取消（{settled.status}）")
        live = panel.job_registry().get(
            follow.session_id, follow.job_id, owner=follow.owner)
        assert live.status == job_mod.STATUS_RUNNING, "后续回合还在跑：不许被上一轮的结算顶掉"
    finally:
        panel.deleteLater()
        _pump_deferred()
