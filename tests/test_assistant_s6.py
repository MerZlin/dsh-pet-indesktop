# -*- coding: utf-8 -*-
"""助手线的收口（S6）：任务记录、记忆写入、关闭时的在途收口。

三块：
1. **任务记录抽屉**：只展示 `character="assistant"` 的条目（两侧都验），空态安静；
2. **记忆写入**：「记住：…」指令与「钉为记忆」都写**助手自己的** memory.json，
   绝不把角色记忆导进来；
3. **关闭收口**：在飞回合被放弃时向执行协调器发布回合失效（迟到的执行请求按
   `turn_superseded` 硬拒），并且**已落盘的消息不丢**。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

app = QApplication.instance() or QApplication([])

from pet.assistant import notes as asst_notes  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402


def _pump() -> None:
    for _ in range(3):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _Worker(QObject):
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.running = False

    def isRunning(self):  # noqa: N802
        return self.running

    def wait(self, _ms=0):
        return True


class _Service(QObject):
    started = Signal(str)
    delta = Signal(str, str)
    finished = Signal(str, str)
    error = Signal(str, str)
    stopped = Signal(str)
    activity = Signal(str, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.provider = object()          # 与 ChatService 同面：压缩要用它发请求
        self.sent = []
        self.worker = _Worker()
        self._workers = [self.worker]

    def send(self, messages, config, request_id=None):
        self.sent.append((list(messages), config, request_id))
        return request_id

    def stop(self):
        pass

    def detach(self):
        pass

    def has_running_workers(self):
        return self.worker.isRunning()

    def shutdown(self):
        return True


def _cfg(tmp_path):
    return Config(base=tmp_path)


# ------------------------------------------------------------------ 任务记录
def _write_audit(config_dir: Path, rows: list[dict]) -> Path:
    path = Path(config_dir) / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")
    return path


def _row(kind: str, turn: str, session: str, ts: str) -> dict:
    return {"ts": ts, "character": kind, "tool": "fs_list", "args": {},
            "ok": True, "code": "", "result_chars": 1, "duration_ms": 5.0,
            "turn": turn, "session": session}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def test_task_log_lists_only_assistant_tasks(tmp_path):
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [ChatMessage("user", "整理下载里的截图", message_id="t-assistant")]
    store.save(session)
    store.flush()

    role_store = asst_session.store(cfg)
    role_session = role_store.create("shenshen", "p", "角色人设")
    role_session.messages = [ChatMessage("user", "角色的任务", message_id="t-role")]
    role_store.save(role_session)
    role_store.flush()

    _write_audit(Path(cfg.dir), [
        _row("assistant", "t-assistant", session.session_id, _now_iso()),
        _row("shenshen", "t-role", role_session.session_id, _now_iso()),
    ])

    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        labels = drawer.labels()
        assert len(labels) == 1
        assert "整理下载里的截图" in labels[0]
        assert all("角色的任务" not in text for text in labels)
    finally:
        drawer.deleteLater()


def test_task_log_empty_state_is_quiet(tmp_path):
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        assert drawer.task_count() == 0
        assert drawer.empty_hint_visible()
        # 空态是安静的两行：一句"没有记录" + 一句去哪看（复审 P2 补的引导）
        text = drawer.empty_label.text()
        assert text.startswith("还没有任务记录")
        assert "这里会留下记录" in text
        assert drawer.day_headers() == []
        assert drawer.error_label.isHidden(), "空态不该显示错误提示"
    finally:
        drawer.deleteLater()


def test_task_log_groups_its_rows_by_day(tmp_path):
    """任务行按日期分组：组头是「今天 / 昨天」，失败行带非颜色的 ✗ 标记。

    `load_day` 平时只回一天，分组是**呈现契约**（它不该假设"永远只有今天"）；
    这里直接给它两天的任务，钉住组头与不合并的行为。
    """
    from datetime import datetime, timedelta

    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer
    from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool

    cfg = _cfg(tmp_path)
    now = datetime.now().astimezone()
    tasks = (
        TimelineTask(
            kind="turn", started=now, title="今天整理下载",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=3.0),)),
        TimelineTask(
            kind="turn", started=now - timedelta(days=1), title="昨天跑测试",
            tools=(TimelineTool(name="exec", ok=False, duration_ms=9.0,
                                code="exec_denied_by_user"),)),
    )
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(day=now.date(), tasks=tasks)
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh(now=now)
        assert drawer.day_headers() == ["今天", "昨天"]
        labels = drawer.labels()
        assert len(labels) == 2
        assert "今天整理下载" in labels[0]
        assert "昨天跑测试" in labels[1]
        # 拒绝不是故障：记号是 ⊘ 而不是 ✗（§3 任务记录）
        assert "⊘" in labels[1] and "你拒绝了" in labels[1]
        assert not drawer.empty_hint_visible()
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


def test_task_log_does_not_inherit_anonymous_rows(tmp_path):
    """助手时间线用**严格归属**：没有 character 的老行属于角色历史，不属于助手。

    `load_day` 的默认口径是"匿名行属于所有人"（升级不许丢历史，对角色是对的）。
    助手照抄这一口径就会把角色早期那些匿名行全部继承下来，任务记录里出现别人的
    工具记录。所以助手这一侧必须走严格策略。
    """
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    anonymous = _row("assistant", "", "", _now_iso())
    anonymous.pop("character")
    _write_audit(Path(cfg.dir), [anonymous])

    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        assert drawer.task_count() == 0, drawer.labels()
        assert drawer.empty_hint_visible()
    finally:
        drawer.deleteLater()


def test_task_log_shows_the_failure_reason_verbatim(tmp_path):
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [ChatMessage("user", "跑一下测试", message_id="t-fail")]
    store.save(session)
    store.flush()
    row = _row("assistant", "t-fail", session.session_id, _now_iso())
    row.update(ok=False, code="exec_denied_by_user")
    _write_audit(Path(cfg.dir), [row])

    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "跑一下测试" in text
        assert "已拒绝" in text or "拒绝" in text
    finally:
        drawer.deleteLater()


# ------------------------------------------------------------------ 记忆写入
def test_remember_command_writes_the_assistant_memory(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.set_input_text("记住：我的报告都放桌面/周报")
        panel.send_message()
        app.processEvents()

        entries = asst_session.memory(cfg).load()
        assert any("桌面/周报" in e["text"] for e in entries)
        # 不发给模型（「记住：」是本地指令，与 AI 对话同一口径）
        assert service.sent == []
        # 回执要看得见
        assert "记住" in panel.state_text() or "记住" in panel._bubbles[-1].text()
        # 角色记忆一条都不许被导入
        from pet.chat.memory import ChatMemory, memory_path

        assert ChatMemory(memory_path(cfg.dir, cfg.instance_id, "shenshen")).load() == []
    finally:
        panel.deleteLater()
        _pump()


def test_pin_writes_the_reply_text_into_the_assistant_memory(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.set_input_text("帮我记住结论")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.finished.emit(rid, "结论：周五下午三点交报告")
        app.processEvents()

        assert panel.pin_last_reply() is True
        entries = asst_session.memory(cfg).load()
        assert any("周五下午三点" in e["text"] for e in entries)
    finally:
        panel.deleteLater()
        _pump()


def test_remember_rejects_credentials_without_writing(tmp_path):
    memory = asst_session.memory(_cfg(tmp_path))
    reply = asst_notes.remember(memory, "我的 key 是 sk-abcdefghijklmnopqrstuvwxyz012345")
    assert memory.load() == []
    assert "凭据" in reply or "没存" in reply


# ------------------------------------------------------------------ 关闭收口
class _Coordinator:
    """只实现**原子**入口：关窗时撤销本窗口自己的回合，不许去切换别人的当前回合。"""

    def __init__(self):
        self.cancelled: list[tuple[str, str]] = []
        self.superseded: list[str] = []

    def cancel_turn(self, turn_uid, origin="user", *, reason="cancelled"):
        self.cancelled.append((str(turn_uid), str(origin)))
        return ()

    def request_turn_supersede(self, turn_uid, **_kwargs):
        self.superseded.append(str(turn_uid))
        return ()


class _Runtime:
    def __init__(self, coordinator, turn_uid="t-close"):
        self.exec_coordinator = coordinator
        self.turn_uid = turn_uid


def test_close_supersedes_the_in_flight_turn(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    coordinator = _Coordinator()
    try:
        panel.set_input_text("跑个长任务")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.worker.running = True
        panel._active_runtime = _Runtime(coordinator)

        panel.close()
        _pump()

        assert coordinator.cancelled == [("t-close", "user")], (
            f"关闭时必须撤销**本窗口这一回合**的执行（迟到的提交要能被硬拒）：{coordinator.cancelled}")
        assert coordinator.superseded == [], (
            f"关窗不许切换 user 来源的当前回合（那会把别的窗口的回合一起作废）："
            f"{coordinator.superseded}")
    finally:
        if service.worker.running:
            service.worker.running = False
            service.worker.finished.emit()
        _pump()


def test_close_keeps_the_already_persisted_user_message(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    session_id = panel.session.session_id
    try:
        panel.set_input_text("这条必须留下来")
        panel.send_message()
        panel.close()
        _pump()

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(session_id, asst_session.character_id())
        assert session is not None, "关窗前已落盘的会话不许丢"
        assert [m.content for m in session.messages] == ["这条必须留下来"]
    finally:
        if service.worker.running:
            service.worker.running = False
            service.worker.finished.emit()
        _pump()


# ------------------------------------------------------------------ 摘要/压缩
def test_compaction_is_scheduled_without_roleplay(tmp_path, monkeypatch):
    """助手摘要按 chat 同一条纪律调度：`roleplay_active=False`、不传场景锚点。"""
    from pet.assistant import panel as panel_mod
    from pet.assistant.panel import AssistantPanel
    from pet.chat import compaction as compaction_mod

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    calls: list[dict] = []

    def _fake_schedule(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(compaction_mod, "schedule_compaction", _fake_schedule)
    try:
        panel.set_input_text("继续干活")
        panel.send_message()
        app.processEvents()
        assert calls, "发送后应安排一次滚动摘要"
        kwargs = calls[-1]
        assert kwargs["roleplay_active"] is False
        assert kwargs["character_id"] == asst_session.character_id()
        assert kwargs["scene_anchor"] == "" if "scene_anchor" in kwargs else True
        assert kwargs["provider_config"] is service.sent[-1][1]
    finally:
        panel.deleteLater()
        _pump()


def test_compaction_failure_does_not_break_the_turn(tmp_path, monkeypatch):
    from pet.assistant.panel import AssistantPanel
    from pet.chat import compaction as compaction_mod

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    monkeypatch.setattr(compaction_mod, "schedule_compaction",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        panel.set_input_text("还会发出去吗")
        panel.send_message()
        app.processEvents()
        assert service.sent, "摘要调度失败不许拦住请求"
    finally:
        panel.deleteLater()
        _pump()


def test_compaction_result_refreshes_the_in_memory_snapshot(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.set_input_text("第一轮")
        panel.send_message()
        rid = service.sent[-1][2]
        service.finished.emit(rid, "好")
        app.processEvents()

        summary = {"text": "摘要：聊过第一轮", "covered": []}
        panel.session.summary = {}          # 盘上那份是后台写的，内存先模拟为旧
        store = asst_session.store(cfg)
        disk_session = store.load(panel.session.session_id, asst_session.character_id())
        disk_session.summary = summary
        store.save(disk_session)
        store.flush()

        panel._on_compaction_applied(panel.session.session_id, summary, "")
        assert panel.session.summary.get("text") == "摘要：聊过第一轮"
    finally:
        panel.deleteLater()
        _pump()


def test_task_log_speaks_plain_language_and_newest_first(tmp_path):
    """任务记录说人话：工具名/结果码映射成用户动作，统一时间倒序（最新在上）。"""
    from datetime import datetime

    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer
    from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool

    cfg = _cfg(tmp_path)
    now = datetime.now().astimezone()
    early = now.replace(hour=9, minute=5, second=0, microsecond=0)
    late = now.replace(hour=15, minute=40, second=0, microsecond=0)
    tasks = (
        TimelineTask(kind="turn", started=early, title="整理下载",
                     tools=(TimelineTool(name="fs_list", ok=True, duration_ms=3.0),
                            TimelineTool(name="fs_write", ok=True, duration_ms=4.0))),
        TimelineTask(kind="turn", started=late, title="跑一次命令",
                     tools=(TimelineTool(name="exec_shell", ok=False, duration_ms=9.0,
                                         code="exec_denied_by_user"),)),
    )
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(day=now.date(), tasks=tasks)
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh(now=now)
        rows = drawer.row_widgets()
        assert len(rows) == 2
        # 时间倒序：15:40 的那条在上面
        assert "跑一次命令" in rows[0].row_text()
        assert "整理下载" in rows[1].row_text()
        # 工具名与结果码都说人话
        assert "执行命令" in rows[0].row_text()
        assert "你拒绝了" in rows[0].row_text()
        assert "exec_shell" not in rows[0].row_text()
        assert "exec_denied_by_user" not in rows[0].row_text()
        assert "列目录" in rows[1].row_text() and "写文件" in rows[1].row_text()
        # 行不可点（没有跳转能力就不做可点暗示）
        assert rows[0].property("clickable") in (None, False)
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


# --------------------------------------------------------- B6 任务记录视觉
def _timeline_day(tasks, now):
    from pet.chat.agent_timeline import TimelineDay

    return TimelineDay(day=now.date(), tasks=tasks)


def _drawer_with(tmp_path, tasks, now):
    """按给定的 TimelineTask 列表造一个已刷新的任务记录抽屉。"""
    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer

    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: _timeline_day(tasks, now)
    drawer = TaskLogDrawer(_cfg(tmp_path))
    drawer.refresh(now=now)
    task_log_mod.load_day = original
    return drawer


def test_b6_rows_are_forty_four_tall_with_a_mono_time_on_the_right(tmp_path):
    """§3 任务记录：行高 44、时间 12 等宽**右对齐**、标题 13/600。"""
    from datetime import datetime

    from pet.assistant import theme
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (
        TimelineTask(kind="turn", started=now.replace(hour=9, minute=12, second=0),
                     title="整理下载文件夹里的截图",
                     tools=(TimelineTool(name="fs_list", ok=True, duration_ms=12.0),)),
    ), now)
    try:
        row = drawer.row_widgets()[0]
        # 抽屉平时活在面板里（样式表挂在外层窗口上）：单独量字号时把同一份样式挂上
        from pet.assistant import theme as asst_theme

        drawer.setStyleSheet(asst_theme.stylesheet(None))
        drawer.resize(380, 420)
        drawer.show()
        app.processEvents()
        assert row.minimumHeight() == 44, row.minimumHeight()
        assert 44 <= row.height() <= 60, row.height()

        clock = row.findChild(QLabel, "assistantTaskLogTime")
        assert clock is not None and clock.text() == "09:12"
        assert clock.font().family() == theme.mono_family(), clock.font().family()
        assert clock.alignment() & Qt.AlignmentFlag.AlignRight, "时间列右对齐"
        assert clock.font().pixelSize() == 12

        title = row.findChild(QLabel, "assistantTaskLogTitle")
        title.ensurePolished()
        assert title.font().pixelSize() == 13, title.font().pixelSize()
        assert title.font().weight() == title.font().Weight.DemiBold
    finally:
        drawer.deleteLater()


def test_b6_the_denied_marker_is_not_red_and_rows_have_no_tile(tmp_path):
    """你拒绝的那条用 `⊘ 你拒绝了`（不红）；行底不再是一块浅色瓦片。"""
    from datetime import datetime

    from pet.assistant import theme
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (
        TimelineTask(kind="turn", started=now.replace(hour=10, minute=3, second=0),
                     title="跑一次 pytest",
                     tools=(TimelineTool(name="exec_shell", ok=False, duration_ms=9.0,
                                         code="exec_denied_by_user"),)),
    ), now)
    try:
        row = drawer.row_widgets()[0]
        detail = row.findChild(QLabel, "assistantTaskLogDetail")
        assert detail is not None
        assert "⊘" in detail.text(), detail.text()
        assert "你拒绝了" in detail.text() or "已拒绝" in detail.text()
        assert "✗" not in detail.text(), "拒绝不是故障，不用叉"
        # 颜色来自样式表令牌：拒绝行是 WARN_TEXT，不是 FAIL_TEXT
        sheet = row.styleSheet()
        assert sheet == "" or theme.FAIL_TEXT not in sheet
        assert row.property("denied") is True
    finally:
        drawer.deleteLater()


def test_b6_the_date_header_sticks_to_the_top_while_scrolling(tmp_path):
    """组头吸附：往下滚过组头之后，当前那一组的标题要停在她上方（不是跟着滚走）。"""
    from datetime import datetime, timedelta

    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    tasks = []
    for day in (0, 0, 0, 1, 1, 1):
        tasks.append(TimelineTask(
            kind="turn",
            started=(now - timedelta(days=day)).replace(hour=10, minute=3, second=0),
            title=f"任务 {day}-{len(tasks)}",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=5.0),)))
    drawer = _drawer_with(tmp_path, tuple(tasks), now)
    try:
        drawer.resize(380, 320)
        drawer.show()
        app.processEvents()
        assert drawer.day_headers() == ["今天", "昨天"]
        bar = drawer.scroll.verticalScrollBar()
        bar.setValue(bar.maximum() // 2)
        app.processEvents()
        sticky = drawer.sticky_header()
        assert sticky is not None, "要有那条停住的组头"
        assert not sticky.isHidden()
        assert sticky.text() in drawer.day_headers()
        assert drawer.scroll.viewport().mapTo(drawer, sticky.mapTo(drawer, sticky.rect().topLeft())) is not None
        top = sticky.mapTo(drawer.scroll.viewport(), sticky.rect().topLeft()).y()
        assert top <= 2, f"组头要贴住视口顶：{top}"
    finally:
        drawer.deleteLater()


def test_b6_empty_state_is_vertically_centred(tmp_path):
    """空态垂直居中（不是贴在列表最上面一行）。"""
    from datetime import datetime

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (), now)
    try:
        drawer.resize(380, 480)
        drawer.show()
        app.processEvents()
        assert drawer.empty_hint_visible()
        centre_gap = abs(
            drawer.empty_label.mapTo(drawer, drawer.empty_label.rect().center()).y()
            - drawer.height() // 2)
        assert centre_gap <= drawer.height() // 6, centre_gap
    finally:
        drawer.deleteLater()


def test_b6_hover_reveals_a_menu_with_copy_summary(tmp_path):
    """悬停出 `⋯`；它只有「复制摘要」（没有跳转后端，不做 ↗ 假跳转）。"""
    from datetime import datetime

    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (
        TimelineTask(kind="turn", started=now.replace(hour=9, minute=12, second=0),
                     title="整理下载文件夹里的截图",
                     tools=(TimelineTool(name="fs_list", ok=True, duration_ms=12.0),)),
    ), now)
    try:
        row = drawer.row_widgets()[0]
        assert row.menu_button is not None
        assert row.menu_button.isHidden(), "默认不收悬停不显示"
        row.set_hovered(True)
        app.processEvents()
        assert not row.menu_button.isHidden()
        menu = row.build_menu()
        try:
            labels = [action.text() for action in menu.actions() if not action.isSeparator()]
            assert labels == ["复制摘要"], labels
            menu.actions()[0].trigger()
        finally:
            menu.deleteLater()
        clipboard = QGuiApplication.clipboard()
        assert "整理下载文件夹里的截图" in clipboard.text()
        row.set_hovered(False)
        app.processEvents()
        assert row.menu_button.isHidden()
    finally:
        drawer.deleteLater()
